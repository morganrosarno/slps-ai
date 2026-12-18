"""Synthetic output binding fixtures; no SDK, network or real data."""
from concurrent.futures import ThreadPoolExecutor
import json
from unittest.mock import patch

from ai_budget_guard import AIBudgetGuard, BudgetGuardError
from slps_ai import AnalysisError
from written_output_binding import prepare_written_output_binding, process_durable_written_response
import test_written_response_contract as legacy
from test_written_analysis import sample


class DurableOutputBindingTests(legacy.WrittenResponseContractTests):
    # Reuse fixture setup and 11 legacy cases on the candidate entry point.
    # Three overrides below exercise the intentionally stricter semantics.
    def setUp(self):
        super().setUp()
        prepare_written_output_binding(self.guard, workers_quiescent=True)

    def process(self, envelope=None, **kwargs):
        return process_durable_written_response(self.guard, self.plan, self.reservation,
                                                envelope or self.envelope(), **kwargs)

    def test_content_replay_is_revalidated_not_authenticated(self):
        first = self.process()
        data = sample(); data["summary"] = "Changed fixture"
        with self.assertRaises(BudgetGuardError):
            self.process(self.envelope(self.response(output_text=json.dumps(data))))
        self.assertEqual(self.process(), first)
        self.state("settled", 30)

    def test_usage_settles_before_content_rejected(self):
        with self.assertRaises(AnalysisError):
            self.process(self.envelope(self.response(output_text="bad")))
        self.state("settled", 30)
        with self.assertRaises(BudgetGuardError):
            self.process()
        self.state("settled", 30)

    def test_recovery_explicit_verification_and_replay(self):
        self.reservation = self.guard.recover_for_reconciliation(self.reservation.subrequest_id)
        with self.assertRaises(BudgetGuardError):
            self.process(reconcile=True, verify_receipt=lambda *_: True)
        self.state("uncertain", 200)

    def test_committed_recovery_requires_proof_and_pinned_output(self):
        first = self.process()
        self.guard = AIBudgetGuard(self.guard.path, rates=self.rates, profile=self.profile)
        self.reservation = self.guard.recover_for_reconciliation(self.reservation.subrequest_id)
        with self.assertRaises(BudgetGuardError): self.process(reconcile=True)
        self.assertEqual(self.process(reconcile=True, verify_receipt=lambda *_: True), first)
        self.state("settled", 30)

    def test_missing_binding_no_repair(self):
        self.process()
        with self.guard._transaction() as db: db.execute("DELETE FROM written_output_bindings")
        with self.assertRaises(BudgetGuardError): self.process()
        self.state("settled", 30)
        with self.guard._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM written_output_bindings").fetchone()[0], 0)

    def test_corrupt_binding_fails_closed(self):
        self.process()
        with self.guard._transaction() as db:
            db.execute("UPDATE written_output_bindings SET result_json='{}'")
        with self.assertRaises(BudgetGuardError): self.process()
        self.state("settled", 30)

    def test_unprepared_table_never_auto_created(self):
        with self.guard._transaction() as db: db.execute("DROP TABLE written_output_bindings")
        with self.assertRaises(BudgetGuardError): self.process()
        self.state("dispatched", 200)

    def test_prepare_quiescence_and_schema(self):
        with self.assertRaises(BudgetGuardError): prepare_written_output_binding(self.guard)
        prepare_written_output_binding(self.guard, workers_quiescent=True)
        with self.guard._transaction() as db:
            db.execute("ALTER TABLE written_output_bindings ADD COLUMN extra TEXT")
        with self.assertRaises(BudgetGuardError): prepare_written_output_binding(self.guard, workers_quiescent=True)
        with self.assertRaises(BudgetGuardError): self.process()
        self.state("dispatched", 200)

    def test_incomplete_cannot_be_replaced_by_completed(self):
        with self.assertRaises(AnalysisError): self.process(self.envelope(self.response(status="incomplete")))
        with self.assertRaises(BudgetGuardError): self.process()
        self.state("settled", 30)

    def test_return_mutation_cannot_change_pin(self):
        first = self.process(); first.analysis["summary"] = "caller mutation"
        self.assertNotEqual(self.process().analysis["summary"], "caller mutation")

    def test_insert_failure_rolls_back_settlement_and_preserves_liability(self):
        from contextlib import contextmanager
        import sqlite3
        original = self.guard._transaction
        markers = []
        class FailInsert:
            def __init__(self, db): self.db = db
            def execute(self, sql, *args):
                if sql.startswith("INSERT INTO written_output_bindings"):
                    markers.append(self.db.execute("SELECT state FROM budget_subrequests").fetchone()[0])
                    raise sqlite3.OperationalError("synthetic binding insert failure")
                return self.db.execute(sql, *args)
        @contextmanager
        def fail_insert(**kwargs):
            with original(**kwargs) as db: yield FailInsert(db)
        with patch.object(self.guard, "_transaction", fail_insert):
            with self.assertRaises(BudgetGuardError): self.process()
        self.assertEqual(markers, ["settled"])
        self.state("dispatched", 200)
        with self.guard._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM written_output_bindings").fetchone()[0], 0)
        self.reservation = self.guard.recover_for_reconciliation(self.reservation.subrequest_id)
        with self.assertRaises(BudgetGuardError): self.process(reconcile=True, verify_receipt=lambda *_: True)
        self.state("uncertain", 200)

    def test_post_commit_crash_leaves_both_records(self):
        original = self.guard._settle
        def crash(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("synthetic post-commit crash")
        with patch.object(self.guard, "_settle", side_effect=crash):
            with self.assertRaises(RuntimeError): self.process()
        self.state("settled", 30)
        self.assertTrue(self.process().analysis)

    def test_concurrent_different_outputs_one_wins(self):
        data = sample(); data["summary"] = "Competing fixture"
        envelopes = (self.envelope(), self.envelope(self.response(output_text=json.dumps(data))))
        def run(envelope):
            try: return self.process(envelope)
            except BudgetGuardError: return None
        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(run, envelopes))
        self.assertEqual(sum(v is not None for v in outcomes), 1)
        winner = next(v for v in outcomes if v is not None)
        self.assertEqual(self.process(envelopes[0 if outcomes[0] else 1]), winner)
        self.state("settled", 30)

    def test_concurrent_identical_outputs_same_result(self):
        with ThreadPoolExecutor(max_workers=2) as executor:
            values = list(executor.map(lambda _: self.process(), range(2)))
        self.assertEqual(values[0], values[1])
        self.state("settled", 30)

    def test_unknown_delete_trigger_refused(self):
        with self.guard._transaction() as db:
            db.execute("CREATE TRIGGER delete_pin AFTER INSERT ON written_output_bindings BEGIN DELETE FROM written_output_bindings; END")
        with self.assertRaises(BudgetGuardError): self.process()
        self.state("dispatched", 200)

    def test_crash_after_binding_insert_rolls_back_both_records(self):
        from contextlib import contextmanager
        original = self.guard._transaction
        @contextmanager
        def crash(**kwargs):
            with original(**kwargs) as db:
                yield db
                raise RuntimeError("synthetic pre-commit crash")
        with patch.object(self.guard, "_transaction", crash):
            with self.assertRaises(RuntimeError): self.process()
        self.state("dispatched", 200)
        with self.guard._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM written_output_bindings").fetchone()[0], 0)
