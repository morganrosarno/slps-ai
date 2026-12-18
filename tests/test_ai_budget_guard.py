from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
import os
from pathlib import Path
import shutil
import sqlite3
import stat

import pytest

from ai_budget_guard import (
    AIBudgetGuard,
    BudgetGuardError,
    BudgetProfile,
    RateCard,
    Reservation,
    SubrequestPlan,
    Usage,
)


RATES = RateCard(
    input_per_million=2_000_000,
    output_per_million=10_000_000,
    image_per_million=2_000_000,
    audio_per_minute=4_500,
    fixed_per_request=100,
)
PROFILE = BudgetProfile("synthetic-small", ceiling=50_000, max_subrequests=4, max_vision=3, max_transcription=1)


def digest(value="a"):
    return (value * 64)[:64]


def plan(kind="vision", ordinal=1, binding="a", usage=None):
    return SubrequestPlan(kind, ordinal, digest(binding), usage or Usage(input_units=1000, output_units=100, image_units=500))


def guard(tmp_path, profile=PROFILE, rates=RATES):
    return AIBudgetGuard(tmp_path / "private" / "budget.sqlite3", rates=rates, profile=profile, clock=lambda: 1000)


def test_integer_cost_components_round_up_without_float_drift():
    rates = RateCard(1, 1, 1, 1, 0)
    assert Usage(input_units=1, output_units=1, image_units=1, audio_milliseconds=1).cost(rates) == 4
    assert Usage().cost(rates) == 0


@pytest.mark.parametrize("value", [True, -1, 1.5, float("nan"), 10**13])
def test_usage_rejects_non_integer_unbounded_values(value):
    with pytest.raises(BudgetGuardError) as error:
        Usage(input_units=value)
    assert error.value.code == "budget_configuration_invalid"


def test_stable_subrequest_id_binds_job_kind_ordinal_and_request_digest():
    item = plan()
    assert item.stable_id("job-1") == item.stable_id("job-1")
    assert item.stable_id("job-1") != replace(item, ordinal=2).stable_id("job-1")
    assert item.stable_id("job-1") != replace(item, binding_digest=digest("b")).stable_id("job-1")
    assert item.stable_id("job-1") != item.stable_id("job-2")


def test_reservation_precedes_dispatch_and_holds_full_maximum(tmp_path):
    ledger = guard(tmp_path); before = ledger.start_job("photo-job")
    reservation = ledger.reserve("photo-job", plan())
    assert before.liability == 0
    assert ledger.subrequest_state(reservation.subrequest_id) == "reserved"
    assert ledger.snapshot("photo-job").liability == reservation.reserved_cost
    ledger.begin_dispatch(reservation)
    assert ledger.subrequest_state(reservation.subrequest_id) == "dispatched"


def test_settlement_reconciles_actual_usage_and_releases_difference(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("photo-job")
    reservation = ledger.reserve("photo-job", plan())
    maximum = reservation.reserved_cost
    ledger.begin_dispatch(reservation)
    actual = Usage(input_units=100, output_units=10, image_units=50)
    receipt = ledger.settle(reservation, "receipt-photo-1", actual)
    snapshot = ledger.snapshot("photo-job")
    assert snapshot.liability == actual.cost(RATES) < maximum
    assert snapshot.unresolved == 0
    assert ledger.subrequest_state(reservation.subrequest_id) == "settled"
    assert receipt == ledger.receipt(reservation.subrequest_id)


def test_identical_receipt_replay_after_restart_returns_persisted_outcome(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("photo-job")
    reservation = ledger.reserve("photo-job", plan()); ledger.begin_dispatch(reservation)
    usage = Usage(input_units=100, output_units=10, image_units=50)
    first = ledger.settle(reservation, "stable-receipt-1", usage)
    with sqlite3.connect(ledger.path) as connection:
        first_updated = connection.execute(
            "SELECT updated_at FROM budget_subrequests WHERE subrequest_id=?",
            (reservation.subrequest_id,),
        ).fetchone()[0]

    reopened = AIBudgetGuard(ledger.path, rates=RATES, profile=PROFILE, clock=lambda: 2000)
    replay = reopened.settle(reservation, "stable-receipt-1", usage)
    with sqlite3.connect(ledger.path) as connection:
        replay_updated = connection.execute(
            "SELECT updated_at FROM budget_subrequests WHERE subrequest_id=?",
            (reservation.subrequest_id,),
        ).fetchone()[0]
    assert replay == first == reopened.receipt(reservation.subrequest_id)
    assert replay_updated == first_updated


@pytest.mark.parametrize("same_job", [True, False])
@pytest.mark.parametrize("uncertain", [True, False])
@pytest.mark.parametrize("overage", [True, False])
def test_receipt_cannot_settle_another_subrequest_after_reopen(tmp_path, same_job, uncertain, overage):
    ledger = guard(tmp_path)
    ledger.start_job("job-1")
    ledger.start_job("job-2")
    first = ledger.reserve("job-1", plan())
    second = ledger.reserve("job-1" if same_job else "job-2", plan(ordinal=2))
    ledger.begin_dispatch(first)
    ledger.begin_dispatch(second)
    if uncertain:
        ledger.mark_uncertain(second, "timeout")
    first_usage = Usage(input_units=1001) if overage else Usage(input_units=1)
    accepted = ledger.settle(first, "shared-receipt", first_usage)
    reopened = guard(tmp_path)
    before = reopened.snapshot(second.job_id)
    with sqlite3.connect(ledger.path) as connection:
        rows_before = connection.execute("SELECT * FROM budget_subrequests ORDER BY subrequest_id").fetchall()
    operation = reopened.reconcile_uncertain if uncertain else reopened.settle
    with pytest.raises(BudgetGuardError) as error:
        operation(second, "shared-receipt", Usage(input_units=1))
    assert error.value.code == "budget_receipt_conflict"
    assert reopened.snapshot(second.job_id) == before
    assert reopened.subrequest_state(second.subrequest_id) == ("uncertain" if uncertain else "dispatched")
    assert reopened.receipt(first.subrequest_id) == accepted
    with sqlite3.connect(ledger.path) as connection:
        assert connection.execute("SELECT * FROM budget_subrequests ORDER BY subrequest_id").fetchall() == rows_before
    # A rejected receipt does not consume the reservation or its capability.
    result = operation(second, "fresh-receipt", Usage(input_units=1))
    assert result.state == "settled"
    assert operation(second, "fresh-receipt", Usage(input_units=1)) == result


def test_concurrent_settlements_claim_receipt_once_across_instances(tmp_path):
    first_ledger = guard(tmp_path)
    second_ledger = guard(tmp_path)
    reservations = []
    for job_id in ("job-1", "job-2"):
        first_ledger.start_job(job_id)
        reservation = first_ledger.reserve(job_id, plan())
        first_ledger.begin_dispatch(reservation)
        reservations.append(reservation)
    ready = Barrier(2)

    def settle(item):
        ledger, reservation = item
        ready.wait(timeout=5)
        try:
            ledger.settle(reservation, "racing-receipt", Usage(input_units=1))
            return "settled"
        except BudgetGuardError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(settle, zip((first_ledger, second_ledger), reservations)))
    assert sorted(results) == ["budget_receipt_conflict", "settled"]
    for reservation, result in zip(reservations, results):
        snapshot = first_ledger.snapshot(reservation.job_id)
        if result == "budget_receipt_conflict":
            assert snapshot.liability == reservation.reserved_cost
            assert snapshot.unresolved == 1
            assert first_ledger.subrequest_state(reservation.subrequest_id) == "dispatched"
        else:
            assert snapshot.liability == Usage(input_units=1).cost(RATES)
            assert snapshot.unresolved == 0


@pytest.mark.parametrize("overage", [True, False])
def test_legacy_duplicate_receipts_reject_identical_replay_without_mutation(tmp_path, overage):
    ledger = guard(tmp_path)
    reservations = []
    usage = Usage(input_units=1001) if overage else Usage(input_units=1)
    for ordinal in (1, 2):
        job_id = f"job-{ordinal}"
        ledger.start_job(job_id)
        reservation = ledger.reserve(job_id, plan())
        ledger.begin_dispatch(reservation)
        ledger.settle(reservation, f"receipt-{ordinal}", usage)
        reservations.append(reservation)
    # Simulate a ledger written by the vulnerable version: each receipt digest
    # remains bound to its own subrequest, but the receipt ID is reused.
    import ai_budget_guard as budget_module
    with sqlite3.connect(ledger.path) as connection:
        for reservation in reservations:
            connection.execute(
                "UPDATE budget_subrequests SET receipt_id_digest=?, receipt_digest=? WHERE subrequest_id=?",
                (budget_module._canonical_digest({"receipt_id": "legacy-receipt"}),
                 budget_module._canonical_digest({"receipt_id": "legacy-receipt",
                                                  "subrequest_id": reservation.subrequest_id,
                                                  "usage": usage.__dict__}),
                 reservation.subrequest_id),
            )
        rows_before = connection.execute("SELECT * FROM budget_subrequests ORDER BY subrequest_id").fetchall()
    reopened = guard(tmp_path)
    snapshots = [reopened.snapshot(item.job_id) for item in reservations]
    for reservation in reservations:
        with pytest.raises(BudgetGuardError) as error:
            reopened.settle(reservation, "legacy-receipt", usage)
        assert error.value.code == "budget_receipt_conflict"
    assert [reopened.snapshot(item.job_id) for item in reservations] == snapshots
    with sqlite3.connect(ledger.path) as connection:
        assert connection.execute("SELECT * FROM budget_subrequests ORDER BY subrequest_id").fetchall() == rows_before


def test_duplicate_receipt_check_does_not_bypass_capability_validation(tmp_path):
    ledger = guard(tmp_path)
    ledger.start_job("job-1")
    first = ledger.reserve("job-1", plan())
    second = ledger.reserve("job-1", plan(ordinal=2))
    ledger.begin_dispatch(first)
    ledger.begin_dispatch(second)
    ledger.settle(first, "claimed-receipt", Usage(input_units=1))
    before = ledger.snapshot("job-1")
    with pytest.raises(BudgetGuardError) as error:
        ledger.settle(replace(second, capability="forged"), "claimed-receipt", Usage(input_units=1))
    assert error.value.code == "budget_capability_invalid"
    assert ledger.snapshot("job-1") == before


@pytest.mark.parametrize(
    ("receipt_id", "usage"),
    [
        ("stable-receipt-1", Usage(input_units=101, output_units=10, image_units=50)),
        ("different-receipt-2", Usage(input_units=100, output_units=10, image_units=50)),
    ],
)
def test_different_receipt_replay_fails_without_mutation(tmp_path, receipt_id, usage):
    ledger = guard(tmp_path); ledger.start_job("photo-job")
    reservation = ledger.reserve("photo-job", plan()); ledger.begin_dispatch(reservation)
    accepted = ledger.settle(
        reservation, "stable-receipt-1", Usage(input_units=100, output_units=10, image_units=50)
    )
    before = ledger.snapshot("photo-job")
    with pytest.raises(BudgetGuardError) as error:
        ledger.settle(reservation, receipt_id, usage)
    assert error.value.code == "budget_receipt_conflict"
    assert ledger.receipt(reservation.subrequest_id) == accepted
    assert ledger.snapshot("photo-job") == before


def test_public_receipt_and_snapshot_expose_only_sanitized_metadata(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("photo-job")
    reservation = ledger.reserve("photo-job", plan()); ledger.begin_dispatch(reservation)
    raw_receipt_id = "private-adapter-receipt-1"
    metadata = ledger.settle(reservation, raw_receipt_id, Usage(input_units=1))
    assert raw_receipt_id not in repr(metadata)
    assert reservation.capability not in repr(metadata)
    assert set(metadata.__dict__) == {
        "subrequest_id", "state", "receipt_id_digest", "receipt_digest", "actual_cost"
    }
    assert set(ledger.snapshot("photo-job").__dict__) == {
        "job_id", "status", "ceiling", "liability", "remaining", "subrequests",
        "vision", "transcription", "unresolved",
    }
    assert raw_receipt_id.encode() not in ledger.path.read_bytes()


def test_timeout_is_potential_charge_until_usage_receipt_reconciles(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("video-job")
    reservation = ledger.reserve("video-job", plan())
    ledger.begin_dispatch(reservation); ledger.mark_uncertain(reservation, "timeout")
    uncertain = ledger.snapshot("video-job")
    assert uncertain.liability == reservation.reserved_cost and uncertain.unresolved == 1
    with pytest.raises(BudgetGuardError) as error:
        ledger.reserve("video-job", plan())
    assert error.value.code == "budget_subrequest_already_recorded"
    ledger.reconcile_uncertain(
        reservation, "receipt-video-1", Usage(input_units=100, output_units=10, image_units=50)
    )
    assert ledger.snapshot("video-job").unresolved == 0


def test_retry_requires_new_attempt_id_and_new_reservation(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("video-job")
    first = ledger.reserve("video-job", plan())
    ledger.begin_dispatch(first); ledger.mark_uncertain(first, "transport_error")
    second = ledger.reserve("video-job", plan(ordinal=2))
    assert second.subrequest_id != first.subrequest_id
    assert ledger.snapshot("video-job").liability == first.reserved_cost + second.reserved_cost


def test_release_is_only_possible_before_dispatch_and_does_not_refund_attempt_slot(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("photo-job")
    reservation = ledger.reserve("photo-job", plan())
    ledger.release_before_dispatch(reservation, "cancelled_before_dispatch")
    snapshot = ledger.snapshot("photo-job")
    assert snapshot.liability == 0 and snapshot.subrequests == 1
    with pytest.raises(BudgetGuardError) as error:
        ledger.begin_dispatch(reservation)
    assert error.value.code == "budget_state_conflict"


@pytest.mark.parametrize("operation", ["settle", "uncertain", "release"])
def test_capability_and_state_machine_block_forged_or_replayed_actions(tmp_path, operation):
    ledger = guard(tmp_path); ledger.start_job("job-1")
    reservation = ledger.reserve("job-1", plan())
    forged = replace(reservation, capability="forged")
    with pytest.raises(BudgetGuardError) as error:
        if operation == "settle": ledger.settle(forged, "receipt-1", Usage(input_units=1))
        if operation == "uncertain": ledger.mark_uncertain(forged, "timeout")
        if operation == "release": ledger.release_before_dispatch(forged, "cancelled_before_dispatch")
    assert error.value.code == "budget_capability_invalid"


def test_malformed_capability_fails_with_sanitized_guard_error(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("job-1")
    reservation = ledger.reserve("job-1", plan())
    malformed = replace(reservation, capability=None)
    with pytest.raises(BudgetGuardError) as error:
        ledger.begin_dispatch(malformed)
    assert error.value.code == "budget_capability_invalid"


def test_usage_over_reservation_is_durably_recorded_and_blocks_job(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("photo-job")
    reservation = ledger.reserve("photo-job", plan(usage=Usage(input_units=10)))
    ledger.begin_dispatch(reservation)
    receipt = ledger.settle(reservation, "receipt-overage-1", Usage(input_units=11))
    assert receipt.state == "overage"
    assert ledger.subrequest_state(reservation.subrequest_id) == "overage"
    assert ledger.snapshot("photo-job").status == "blocked"
    with pytest.raises(BudgetGuardError) as blocked:
        ledger.reserve("photo-job", plan(ordinal=2, binding="b"))
    assert blocked.value.code == "budget_job_blocked"

    reopened = AIBudgetGuard(ledger.path, rates=RATES, profile=PROFILE)
    replay = reopened.settle(reservation, "receipt-overage-1", Usage(input_units=11))
    assert replay == receipt == reopened.receipt(reservation.subrequest_id)


def test_budget_and_kind_call_limits_fail_before_dispatch(tmp_path):
    one = BudgetProfile("one-vision", ceiling=50_000, max_subrequests=1, max_vision=1, max_transcription=0)
    ledger = guard(tmp_path, profile=one); ledger.start_job("job-1")
    first = ledger.reserve("job-1", plan())
    ledger.release_before_dispatch(first, "cancelled_before_dispatch")
    with pytest.raises(BudgetGuardError) as error:
        ledger.reserve("job-1", plan(ordinal=2, binding="b"))
    assert error.value.code == "budget_call_limit_reached"

    small = BudgetProfile("small", ceiling=500, max_subrequests=2, max_vision=2, max_transcription=0)
    other = guard(tmp_path / "other", profile=small); other.start_job("job-2")
    with pytest.raises(BudgetGuardError) as ceiling:
        other.reserve("job-2", plan())
    assert ceiling.value.code == "budget_ceiling_exceeded"


def test_photo_and_video_profiles_enforce_distinct_subrequest_shapes(tmp_path):
    video = BudgetProfile("video-30s", ceiling=100_000, max_subrequests=9, max_vision=8, max_transcription=1)
    ledger = guard(tmp_path); ledger.start_job("video-job", profile=video)
    for ordinal in range(1, 9):
        ledger.reserve("video-job", plan(ordinal=ordinal, binding=hex(ordinal)[2:]))
    ledger.reserve("video-job", plan("transcription", 1, "f", Usage(audio_milliseconds=30_000)))
    assert ledger.snapshot("video-job").subrequests == 9
    with pytest.raises(BudgetGuardError) as error:
        ledger.reserve("video-job", plan("vision", 9, "e"))
    assert error.value.code == "budget_call_limit_reached"


def test_concurrent_reservations_cannot_oversubscribe_same_ordinal(tmp_path):
    path = tmp_path / "private" / "budget.sqlite3"
    first = AIBudgetGuard(path, rates=RATES, profile=PROFILE)
    second = AIBudgetGuard(path, rates=RATES, profile=PROFILE)
    first.start_job("job-1")

    def reserve(instance):
        try:
            return instance.reserve("job-1", plan()).subrequest_id
        except BudgetGuardError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, (first, second)))
    assert sum(value.startswith("srq_") for value in results) == 1
    assert set(results) & {"budget_subrequest_already_recorded", "budget_ordinal_conflict"}
    assert first.snapshot("job-1").subrequests == 1


def test_reopen_preserves_dispatch_liability_and_configuration_binding(tmp_path):
    path = tmp_path / "private" / "budget.sqlite3"
    ledger = AIBudgetGuard(path, rates=RATES, profile=PROFILE); ledger.start_job("job-1")
    reservation = ledger.reserve("job-1", plan()); ledger.begin_dispatch(reservation)
    reopened = AIBudgetGuard(path, rates=RATES, profile=PROFILE)
    assert reopened.snapshot("job-1").liability == reservation.reserved_cost
    with pytest.raises(BudgetGuardError) as rate_error:
        AIBudgetGuard(path, rates=replace(RATES, input_per_million=1), profile=PROFILE)
    assert rate_error.value.code == "budget_configuration_conflict"
    changed = AIBudgetGuard(path, rates=RATES, profile=replace(PROFILE, ceiling=49_999))
    with pytest.raises(BudgetGuardError) as profile_error:
        changed.start_job("job-1")
    assert profile_error.value.code == "budget_profile_conflict"


def test_one_ledger_supports_distinct_photo_and_video_job_ceilings(tmp_path):
    video = BudgetProfile("video-30s", ceiling=100_000, max_subrequests=9, max_vision=8, max_transcription=1)
    ledger = guard(tmp_path)
    photo = ledger.start_job("photo-job")
    movie = ledger.start_job("video-job", profile=video)
    assert photo.ceiling == PROFILE.ceiling and movie.ceiling == video.ceiling
    reopened = AIBudgetGuard(ledger.path, rates=RATES, profile=PROFILE)
    assert reopened.start_job("video-job", profile=video).ceiling == video.ceiling


def test_database_contains_digests_not_capability_or_payload(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("job-1")
    reservation = ledger.reserve("job-1", plan())
    raw = ledger.path.read_bytes()
    assert reservation.capability.encode() not in raw
    assert digest().encode() in raw  # caller-provided digest is public-safe metadata, never the payload


def test_invalid_reason_and_post_dispatch_release_fail_closed(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("job-1")
    reservation = ledger.reserve("job-1", plan()); ledger.begin_dispatch(reservation)
    with pytest.raises(BudgetGuardError) as invalid:
        ledger.mark_uncertain(reservation, "provider_said_free")
    assert invalid.value.code == "budget_reason_invalid"
    with pytest.raises(BudgetGuardError) as release:
        ledger.release_before_dispatch(reservation, "cancelled_before_dispatch")
    assert release.value.code == "budget_state_conflict"


def test_storage_is_created_with_private_directory_and_file_modes(tmp_path):
    ledger = guard(tmp_path)
    assert stat_mode(ledger.path.parent) == 0o700
    assert stat_mode(ledger.path) == 0o600
    assert ledger.path.stat().st_nlink == 1


def stat_mode(path):
    return path.stat().st_mode & 0o777


@pytest.mark.parametrize("kind", ["leaf_symlink", "ancestor_symlink", "hardlink"])
def test_symlink_and_hardlink_storage_are_rejected_with_sanitized_error(tmp_path, kind):
    private = tmp_path / "private"
    external = tmp_path / "external"
    external.mkdir(mode=0o700)
    path = private / "budget.sqlite3"
    if kind == "ancestor_symlink":
        private.symlink_to(external, target_is_directory=True)
    else:
        private.mkdir(mode=0o700)
        target = external / "target.sqlite3"
        target.touch(mode=0o600)
        if kind == "leaf_symlink":
            path.symlink_to(target)
        else:
            os.link(target, path)
    with pytest.raises(BudgetGuardError) as error:
        AIBudgetGuard(path, rates=RATES, profile=PROFILE)
    assert error.value.code == "budget_storage_unavailable"
    assert str(error.value) == "Registro budget non disponibile."


def test_unsafe_existing_or_changed_permissions_fail_closed(tmp_path):
    private = tmp_path / "public-parent"
    private.mkdir(mode=0o755)
    with pytest.raises(BudgetGuardError) as parent_error:
        AIBudgetGuard(private / "budget.sqlite3", rates=RATES, profile=PROFILE)
    assert parent_error.value.code == "budget_storage_unavailable"

    ledger = guard(tmp_path / "changed-file"); ledger.start_job("job-1")
    ledger.path.chmod(0o640)
    with pytest.raises(BudgetGuardError) as file_error:
        ledger.snapshot("job-1")
    assert file_error.value.code == "budget_storage_unavailable"

    other = guard(tmp_path / "changed-parent"); other.start_job("job-2")
    other.path.parent.chmod(0o750)
    with pytest.raises(BudgetGuardError) as changed_parent:
        other.snapshot("job-2")
    assert changed_parent.value.code == "budget_storage_unavailable"


def test_database_file_replacement_is_detected_before_next_connection(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("job-1")
    replacement = tmp_path / "replacement.sqlite3"
    shutil.copy2(ledger.path, replacement)
    replacement.chmod(0o600)
    os.replace(replacement, ledger.path)
    with pytest.raises(BudgetGuardError) as error:
        ledger.snapshot("job-1")
    assert error.value.code == "budget_storage_unavailable"


@pytest.mark.parametrize("phase", ["reserved", "dispatched", "uncertain"])
def test_recovery_after_process_exit_quarantines_without_resend(tmp_path, phase):
    import subprocess
    import sys
    database = tmp_path / "private" / "budget.sqlite3"
    script = '''
import os, sys
from pathlib import Path
from ai_budget_guard import AIBudgetGuard, RateCard, BudgetProfile, SubrequestPlan, Usage
ledger=AIBudgetGuard(Path(sys.argv[1]), rates=RateCard(2000000,10000000,2000000,4500,100), profile=BudgetProfile("synthetic-small",50000,4,3,1))
ledger.start_job("photo-job")
r=ledger.reserve("photo-job",SubrequestPlan("vision",1,"a"*64,Usage(1000,100,500)),persist_recovery=True)
if sys.argv[2] != "reserved": ledger.begin_dispatch(r)
if sys.argv[2] == "uncertain": ledger.mark_uncertain(r,"timeout")
os._exit(0)
'''
    result = subprocess.run([sys.executable, "-c", script, str(database), phase],
                            cwd=Path(sys.modules[AIBudgetGuard.__module__].__file__).resolve().parent,
                            capture_output=True)
    assert result.returncode == 0, result.stderr.decode()
    ledger = guard(tmp_path)
    sid = plan().stable_id("photo-job")
    held = ledger.snapshot("photo-job").liability
    recovered = ledger.recover_for_reconciliation(sid)
    assert recovered.capability not in repr(recovered)
    assert ledger.subrequest_state(sid) == "uncertain"
    assert ledger.snapshot("photo-job").liability == held == recovered.reserved_cost
    for action in (lambda: ledger.begin_dispatch(recovered),
                   lambda: ledger.release_before_dispatch(recovered, "cancelled_before_dispatch"),
                   lambda: ledger.settle(recovered, "receipt", Usage(input_units=1)),
                   lambda: ledger.reserve("photo-job", plan(), persist_recovery=True)):
        with pytest.raises(BudgetGuardError):
            action()
    again = guard(tmp_path).recover_for_reconciliation(sid)
    assert again == recovered
    assert ledger.snapshot("photo-job").liability == held
    seen = []
    def verifier(subrequest_id, receipt_id, usage):
        seen.append((subrequest_id, receipt_id, usage))
        assert ledger.snapshot("photo-job").liability == held
        return True
    actual = Usage(input_units=1)
    receipt = ledger.reconcile_uncertain(again, "receipt", actual, verify_receipt=verifier)
    assert seen == [(sid, "receipt", actual)]
    assert receipt.state == "settled"
    assert ledger.snapshot("photo-job").liability == actual.cost(RATES)
    assert ledger.reconcile_uncertain(again, "receipt", actual, verify_receipt=lambda *args: True) == receipt
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    assert stat.S_IMODE(database.parent.stat().st_mode) == 0o700


def test_recovery_requires_opt_in_and_strict_boolean(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("photo-job")
    for option in (1, "true", None):
        with pytest.raises(BudgetGuardError):
            ledger.reserve("photo-job", plan(), persist_recovery=option)
    original = ledger.reserve("photo-job", plan())
    with pytest.raises(BudgetGuardError) as error:
        guard(tmp_path).recover_for_reconciliation(original.subrequest_id)
    assert error.value.code == "budget_recovery_unavailable"
    assert original.capability.encode() not in ledger.path.read_bytes()
    assert ledger.subrequest_state(original.subrequest_id) == "reserved"


def test_recovered_receipt_proof_is_durable_and_failure_is_sanitized(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("photo-job")
    original = ledger.reserve("photo-job", plan(), persist_recovery=True)
    ledger.begin_dispatch(original)
    recovered = guard(tmp_path).recover_for_reconciliation(original.subrequest_id)
    def throwing(*args):
        raise RuntimeError(original.capability)
    for verifier in (None, lambda *args: False, lambda *args: 1,
                     lambda sid, rid, usage: rid == "other", throwing):
        with pytest.raises(BudgetGuardError) as error:
            # Even the old capability cannot skip durable proof enforcement.
            guard(tmp_path).reconcile_uncertain(original, "receipt", Usage(input_units=1), verify_receipt=verifier)
        assert error.value.code == "budget_receipt_unverified"
        assert original.capability not in str(error.value)
        assert error.value.__cause__ is None
        assert ledger.snapshot("photo-job").liability == original.reserved_cost
        assert ledger.subrequest_state(recovered.subrequest_id) == "uncertain"


def test_recovery_outbox_and_reservation_commit_atomically(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("photo-job")
    with sqlite3.connect(ledger.path) as connection:
        connection.execute("CREATE TRIGGER reject_recovery BEFORE INSERT ON budget_recovery BEGIN SELECT RAISE(ABORT, 'private'); END")
    with pytest.raises(BudgetGuardError) as error:
        ledger.reserve("photo-job", plan(), persist_recovery=True)
    assert error.value.code == "budget_storage_unavailable"
    assert ledger.snapshot("photo-job").subrequests == 0
    with sqlite3.connect(ledger.path) as connection:
        assert connection.execute("SELECT count(*) FROM budget_recovery").fetchone()[0] == 0


def test_recovered_bad_duplicate_receipt_and_overage_remain_fail_closed(tmp_path):
    ledger = guard(tmp_path); ledger.start_job("photo-job")
    first = ledger.reserve("photo-job", plan(), persist_recovery=True)
    second = ledger.reserve("photo-job", plan(ordinal=2, binding="b"), persist_recovery=True)
    first = ledger.recover_for_reconciliation(first.subrequest_id)
    second = ledger.recover_for_reconciliation(second.subrequest_id)
    verify = lambda *args: True
    with pytest.raises(BudgetGuardError):
        ledger.reconcile_uncertain(first, "invalid receipt", Usage(), verify_receipt=verify)
    receipt = ledger.reconcile_uncertain(first, "unique", Usage(input_units=1), verify_receipt=verify)
    with pytest.raises(BudgetGuardError) as error:
        ledger.reconcile_uncertain(second, "unique", Usage(input_units=1), verify_receipt=verify)
    assert error.value.code == "budget_receipt_conflict"
    assert ledger.subrequest_state(second.subrequest_id) == "uncertain"
    with pytest.raises(BudgetGuardError):
        ledger.reconcile_uncertain(first, "unique", Usage(input_units=2), verify_receipt=verify)
    assert ledger.receipt(first.subrequest_id) == receipt
    over = ledger.reconcile_uncertain(second, "overage", Usage(input_units=1001), verify_receipt=verify)
    assert over.state == "overage"
    assert ledger.snapshot("photo-job").status == "blocked"


@pytest.mark.parametrize("phase", ["reserved", "uncertain"])
def test_selective_outbox_loss_keeps_recovery_proof_required(tmp_path, phase):
    ledger = guard(tmp_path); ledger.start_job("photo-job")
    original = ledger.reserve("photo-job", plan(), persist_recovery=True)
    if phase == "uncertain":
        ledger.begin_dispatch(original)
        ledger.mark_uncertain(original, "timeout")
    ledger.recover_for_reconciliation(original.subrequest_id)
    with sqlite3.connect(ledger.path) as connection:
        connection.execute("DELETE FROM budget_recovery WHERE subrequest_id=?", (original.subrequest_id,))
    reopened = guard(tmp_path)
    with pytest.raises(BudgetGuardError) as error:
        reopened.reconcile_uncertain(original, "receipt", Usage(input_units=1))
    assert error.value.code == "budget_receipt_unverified"
    assert reopened.subrequest_state(original.subrequest_id) == "uncertain"
    assert reopened.snapshot("photo-job").liability == original.reserved_cost
    # A surviving private capability and explicit trusted evidence may reconcile.
    receipt = reopened.reconcile_uncertain(original, "receipt", Usage(input_units=1),
                                           verify_receipt=lambda *args: True)
    assert receipt.state == "settled"


@pytest.mark.parametrize("overage", [False, True])
@pytest.mark.parametrize("recover_after_settlement", [False, True])
def test_recovery_proof_survives_outbox_loss_and_final_receipt_replay(tmp_path, overage, recover_after_settlement):
    ledger = guard(tmp_path); ledger.start_job("photo-job")
    original = ledger.reserve("photo-job", plan(), persist_recovery=True)
    actual = Usage(input_units=1001 if overage else 1)
    verify = lambda *args: True
    if recover_after_settlement:
        ledger.begin_dispatch(original)
        receipt = ledger.settle(original, "receipt", actual)
        ledger.recover_for_reconciliation(original.subrequest_id)
    else:
        ledger.recover_for_reconciliation(original.subrequest_id)
        receipt = ledger.reconcile_uncertain(original, "receipt", actual, verify_receipt=verify)
    with sqlite3.connect(ledger.path) as connection:
        connection.execute("DELETE FROM budget_recovery WHERE subrequest_id=?", (original.subrequest_id,))
    reopened = guard(tmp_path)
    before = reopened.snapshot("photo-job")
    with pytest.raises(BudgetGuardError) as error:
        reopened.reconcile_uncertain(original, "receipt", actual)
    assert error.value.code == "budget_receipt_unverified"
    assert reopened.snapshot("photo-job") == before
    assert reopened.reconcile_uncertain(original, "receipt", actual, verify_receipt=verify) == receipt
    assert reopened.snapshot("photo-job") == before
