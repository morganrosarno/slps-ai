"""Offline fixtures; fake dispatch exists only in this test module."""
from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_budget_guard import AIBudgetGuard, BudgetGuardError, BudgetProfile, RateCard, Usage
import slps_ai
from written_request import WrittenRequest, build_written_request, require_text_budget_support
from written_budget_contract import WrittenReservationPlan, reserve_written_plan


class WrittenBudgetContractTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(slps_ai, "load_master", return_value=("METHOD FIXTURE", "a" * 64)))
        self.enterContext(patch.object(slps_ai, "load_sources", return_value=[]))
        self.sdk = self.enterContext(patch.object(slps_ai, "OpenAI", side_effect=AssertionError("SDK prohibited")))
        self.directory = self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]))
        self.rates = RateCard(1000000, 1000000, 0, 0)
        self.profile = BudgetProfile("text-fixture", 500, 2, 0, 0, 2)
        self.guard = AIBudgetGuard(Path(self.directory) / "ledger.sqlite", rates=self.rates, profile=self.profile)
        self.request = build_written_request("CASE FIXTURE", model="fixture-model", maximum_usage=Usage(100, 100), max_output_tokens=100)

    def plan(self, ordinal=1):
        return WrittenReservationPlan(self.request, self.profile, self.rates, ordinal)

    def migrate(self):
        self.guard.migrate_text_schema(workers_quiescent=True)

    def assert_code(self, code, function, *args, **kwargs):
        with self.assertRaises(BudgetGuardError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_schema2_refuses_without_automatic_migration_or_job(self):
        self.assert_code("budget_text_schema_required", reserve_written_plan, self.guard, "job", self.plan())
        self.assert_code("budget_job_missing", self.guard.snapshot, "job")
        self.sdk.assert_not_called()

    def test_reserve_precedes_test_only_fake_dispatch(self):
        self.migrate()
        plan = self.plan()
        reservation = reserve_written_plan(self.guard, "job", plan)
        observed = []
        def fake_dispatch(payload):
            observed.append(self.guard.subrequest_state(reservation.subrequest_id))
            self.assertEqual(payload["input"][0]["content"][0]["type"], "input_text")
            return "fake-receipt", Usage(80, 90)
        self.assertEqual(self.guard.subrequest_state(reservation.subrequest_id), "reserved")
        self.assertEqual(self.guard.snapshot("job").liability, 200)
        self.guard.begin_dispatch(reservation)
        receipt, usage = fake_dispatch(plan.request.payload)
        result = self.guard.settle(reservation, receipt, usage)
        self.assertEqual(observed, ["dispatched"])
        self.assertEqual(result.actual_cost, 170)
        self.assertEqual(self.guard.snapshot("job").text, 1)
        self.sdk.assert_not_called()

    def test_plan_detaches_request_and_accessors_and_has_stable_identity(self):
        plan = self.plan()
        self.assertEqual(plan.binding_digest, self.plan().binding_digest)
        original = plan.binding_digest
        plan.request.payload["model"] = "changed"
        object.__setattr__(self.request, "_snapshot_json", "{}")
        self.assertEqual(plan.binding_digest, original)
        self.assertNotIn("CASE FIXTURE", repr(plan))
        with self.assertRaises(FrozenInstanceError):
            plan.ordinal = 2

    def test_stale_snapshot_usage_profile_rates_and_ordinal_refuse_before_job(self):
        self.migrate()
        for mutation in ("snapshot", "usage", "profile", "rates", "ordinal"):
            plan = self.plan()
            if mutation == "snapshot":
                payload = json.loads(plan.request._snapshot_json)
                payload["payload"]["input"][0]["content"][0]["text"] = "changed"
                object.__setattr__(plan.request, "_snapshot_json", json.dumps(payload))
            elif mutation == "usage":
                object.__setattr__(plan.request, "maximum_usage", Usage(101, 100))
            elif mutation == "profile":
                object.__setattr__(plan, "profile", BudgetProfile("other", 500, 2, 0, 0, 2))
            elif mutation == "rates":
                object.__setattr__(plan, "rates", RateCard(1, 1, 0, 0))
            else:
                object.__setattr__(plan, "ordinal", 2)
            self.assert_code("budget_written_contract_invalid", reserve_written_plan, self.guard, "job", plan)
        self.assert_code("budget_job_missing", self.guard.snapshot, "job")

    def test_legacy_and_mixed_profiles_rejected(self):
        for profile in (BudgetProfile("legacy", 500, 2, 2, 0), BudgetProfile("mixed", 500, 2, 1, 0, 1)):
            self.assert_code("budget_written_contract_invalid", WrittenReservationPlan, self.request, profile, self.rates)

    def test_source_usage_profile_rates_are_detached_and_revalidated(self):
        plan = self.plan()
        before = plan.binding_digest
        object.__setattr__(self.request.maximum_usage, "input_units", -1)
        object.__setattr__(self.profile, "ceiling", -1)
        object.__setattr__(self.rates, "input_per_million", -1)
        self.assertEqual(plan.binding_digest, before)
        self.assertEqual(plan.request.maximum_usage.input_units, 100)
        self.assert_code("budget_written_contract_invalid", WrittenReservationPlan, self.request, self.profile, self.rates)

    def test_ceiling_refuses_before_dispatch_and_does_not_add_reservation(self):
        self.migrate()
        large = build_written_request("CASE FIXTURE", model="fixture-model", maximum_usage=Usage(450, 100), max_output_tokens=100)
        plan = WrittenReservationPlan(large, self.profile, self.rates)
        self.assert_code("budget_ceiling_exceeded", reserve_written_plan, self.guard, "job", plan)
        self.assertEqual(self.guard.snapshot("job").subrequests, 0)
        self.assertEqual(self.guard.snapshot("job").liability, 0)

    def test_guard_configuration_mismatch_before_job(self):
        plan = WrittenReservationPlan(self.request, self.profile, RateCard(1, 1, 0, 0))
        self.assert_code("budget_configuration_conflict", reserve_written_plan, self.guard, "job", plan)

    def test_duplicate_reservation_and_receipt_replay(self):
        self.migrate()
        reservation = reserve_written_plan(self.guard, "job", self.plan())
        self.assert_code("budget_subrequest_already_recorded", reserve_written_plan, self.guard, "job", self.plan())
        self.guard.begin_dispatch(reservation)
        receipt = self.guard.settle(reservation, "r1", Usage(10, 10))
        self.assertEqual(self.guard.settle(reservation, "r1", Usage(10, 10)), receipt)
        self.assert_code("budget_receipt_conflict", self.guard.settle, reservation, "r2", Usage(10, 10))

    def test_timeout_liability_and_recovery_cannot_redispatch(self):
        self.migrate()
        reservation = reserve_written_plan(self.guard, "job", self.plan(), persist_recovery=True)
        self.guard.begin_dispatch(reservation)
        self.guard.mark_uncertain(reservation, "timeout")
        self.assertEqual(self.guard.snapshot("job").liability, 200)
        reopened = AIBudgetGuard(self.guard.path, rates=self.rates, profile=self.profile)
        recovered = reopened.recover_for_reconciliation(reservation.subrequest_id)
        self.assert_code("budget_state_conflict", reopened.begin_dispatch, recovered)
        self.assert_code("budget_receipt_unverified", reopened.reconcile_uncertain, recovered, "r1", Usage(10, 10))
        reopened.reconcile_uncertain(recovered, "r1", Usage(10, 10), verify_receipt=lambda *_: True)
        self.assertEqual(reopened.snapshot("job").liability, 20)

    def test_quota_and_receipt_cross_request_reuse(self):
        self.migrate()
        first = reserve_written_plan(self.guard, "job", self.plan())
        second = reserve_written_plan(self.guard, "job", self.plan(2))
        self.assert_code("budget_call_limit_reached", reserve_written_plan, self.guard, "job", self.plan(3))
        for reservation in (first, second):
            self.guard.begin_dispatch(reservation)
        self.guard.settle(first, "r1", Usage(10, 10))
        self.assert_code("budget_receipt_conflict", self.guard.settle, second, "r1", Usage(10, 10))
        self.guard.mark_uncertain(second, "provider_receipt_missing")
        self.assertEqual(self.guard.snapshot("job").liability, 220)

    def test_malformed_request_sanitized_and_gate_still_blocked(self):
        for snapshot in ("PRIVATE INVALID", "{}", '[]'):
            bad = WrittenRequest(snapshot, Usage(100, 100))
            self.assert_code("budget_written_contract_invalid", WrittenReservationPlan, bad, self.profile, self.rates)
        with self.assertRaises(slps_ai.AnalysisError) as caught:
            require_text_budget_support(self.request)
        self.assertEqual(caught.exception.code, "budget_text_unsupported")


if __name__ == "__main__":
    unittest.main()
