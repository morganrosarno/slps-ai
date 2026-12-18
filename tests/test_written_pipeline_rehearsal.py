"""Finite offline integration rehearsal. All responses and costs are synthetic."""
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
import socket
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from ai_budget_guard import AIBudgetGuard, BudgetGuardError, BudgetProfile, RateCard, Usage
import slps_ai
import written_response_contract
from written_request import build_written_request, require_text_budget_support
from written_budget_contract import WrittenReservationPlan, reserve_written_plan
from written_response_contract import WrittenResponseEnvelope
from written_output_binding import prepare_written_output_binding, process_durable_written_response
from test_written_analysis import sample


class FixedTransport:
    """Test-only fixture delivery; no SDK, credential lookup or retry mechanism."""
    def __init__(self, response=None, *, timeout=False):
        self.response, self.timeout, self.calls = response, timeout, 0
        self.payload = None

    def deliver_once(self, request):
        if self.calls:
            raise AssertionError("fake transport cannot resend")
        self.calls += 1
        self.payload = request.payload
        if self.timeout:
            raise TimeoutError("synthetic timeout")
        return self.response


def fixture_response(**changes):
    values = dict(id="synthetic-receipt", model="fixture-model", status="completed",
                  usage=NS(input_tokens=10, output_tokens=20, total_tokens=30),
                  output=[], output_text=json.dumps(sample()))
    values.update(changes)
    return NS(**values)


class Rehearsal:
    """Composition fixture, deliberately outside the production modules."""
    def __init__(self, directory, transport, *, situation="Descrizione ambigua: verificare il dato"):
        self.transport = transport
        self.rates = RateCard(1000000, 1000000, 0, 0)
        self.profile = BudgetProfile("fixture", 500, 1, 0, 0, 1)
        self.path = Path(directory) / "private.sqlite"
        self.guard = AIBudgetGuard(self.path, rates=self.rates, profile=self.profile, clock=lambda: 1000.0)
        self.request = build_written_request(situation, model="fixture-model",
                                             maximum_usage=Usage(100, 100), max_output_tokens=100)
        self.plan = WrittenReservationPlan(self.request, self.profile, self.rates)
        self.guard.migrate_text_schema(workers_quiescent=True)
        prepare_written_output_binding(self.guard, workers_quiescent=True)
        self.reservation = reserve_written_plan(self.guard, "synthetic-job", self.plan, persist_recovery=True)
        self.guard.begin_dispatch(self.reservation)
        self.envelope = None

    def deliver(self):
        try:
            response = self.transport.deliver_once(self.request)
        except TimeoutError:
            self.guard.mark_uncertain(self.reservation, "timeout")
            raise
        self.envelope = WrittenResponseEnvelope(self.plan.binding_digest, self.reservation.subrequest_id,
                                                 "fixture-model", response)

    def process(self, envelope=None, **kwargs):
        return process_durable_written_response(self.guard, self.plan, self.reservation,
                                                envelope or self.envelope, **kwargs)

    def reopen(self):
        self.guard = AIBudgetGuard(self.path, rates=self.rates, profile=self.profile, clock=lambda: 1000.0)
        self.reservation = self.guard.recover_for_reconciliation(self.reservation.subrequest_id)

    def rows(self):
        with self.guard._connection() as db:
            row = dict(db.execute("SELECT * FROM budget_subrequests").fetchone())
            pins = [dict(value) for value in db.execute("SELECT * FROM written_output_bindings")]
        return row, pins


class WrittenPipelineRehearsalTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(slps_ai, "load_master", return_value=("MASTER FIXTURE", "a" * 64)))
        self.enterContext(patch.object(slps_ai, "load_sources", return_value=[
            {"id": "S1", "title": "Registry fixture", "excerpt": "Synthetic excerpt"}]))
        self.sdk = self.enterContext(patch.object(slps_ai, "OpenAI", side_effect=AssertionError("SDK forbidden")))
        self.dispatch = self.enterContext(patch.object(slps_ai, "_dispatch_photo", side_effect=AssertionError("dispatch forbidden")))
        self.enterContext(patch.object(written_response_contract, "process_written_response",
                                       side_effect=AssertionError("legacy processor forbidden")))
        self.enterContext(patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")))
        getenv = os.getenv
        def no_provider_environment(name, default=None):
            if name in {"OPENAI_API_KEY", "OPENAI_MODEL"}:
                raise AssertionError("provider environment lookup forbidden")
            return getenv(name, default)
        self.enterContext(patch.object(os, "getenv", side_effect=no_provider_environment))

    def make(self, response=None, **kwargs):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        return Rehearsal(directory, FixedTransport(response or fixture_response(), **kwargs))

    def assert_records(self, run, *, state, liability, pin, actual=None):
        row, pins = run.rows()
        self.assertEqual(run.transport.calls, 1)
        self.assertEqual(row["state"], state)
        self.assertEqual(row["kind"], "text")
        self.assertEqual(row["binding_digest"], run.plan.binding_digest)
        self.assertEqual(row["created_at"], 1000.0)
        self.assertEqual(row["updated_at"], 1000.0)
        self.assertEqual(json.loads(row["maximum_usage_json"]), asdict(Usage(100, 100)))
        self.assertEqual(run.guard.snapshot("synthetic-job").liability, liability)
        self.assertEqual(len(pins), int(pin))
        if actual is None:
            self.assertIsNone(row["actual_usage_json"])
            self.assertIsNone(row["actual_cost"])
            self.assertIsNone(row["receipt_digest"])
        else:
            self.assertEqual(json.loads(row["actual_usage_json"]), asdict(Usage(10, 20)))
            self.assertEqual(row["actual_cost"], actual)
            self.assertEqual(pins[0]["receipt_digest"], row["receipt_digest"])
            self.assertEqual(pins[0]["request_digest"], run.plan.binding_digest)
        self.sdk.assert_not_called()
        self.dispatch.assert_not_called()
        return row, pins

    def assert_no_resend_or_refund(self, run):
        before = run.rows()
        for action in (lambda: run.guard.begin_dispatch(run.reservation),
                       lambda: reserve_written_plan(run.guard, "synthetic-job", run.plan),
                       lambda: run.guard.release_before_dispatch(run.reservation, "cancelled_before_dispatch")):
            with self.assertRaises(BudgetGuardError):
                action()
        with self.assertRaises(AssertionError):
            run.transport.deliver_once(run.request)
        self.assertEqual(run.transport.calls, 1)
        self.assertEqual(run.rows(), before)

    def test_ambiguous_input_valid_receipt_and_reopen_preserve_pin(self):
        response_data = sample()
        response_data["findings"][0]["references"] = [{"source_id": "S1"}, {"source_id": "unknown"}]
        run = self.make(fixture_response(output_text=json.dumps(response_data)))
        with self.assertRaises(slps_ai.AnalysisError) as caught:
            require_text_budget_support(run.request)
        self.assertEqual(caught.exception.code, "budget_text_unsupported")
        self.assertEqual(run.transport.calls, 0)
        run.deliver()
        self.assertEqual(run.transport.payload, run.request.payload)
        self.assertEqual(run.request.payload["input"][0]["content"][0]["text"],
                         "Descrizione ambigua: verificare il dato")
        result = run.process()
        self.assertTrue(result.analysis["needs_clarification"])
        finding = result.analysis["findings"][0]
        self.assertEqual(finding["certainty"], "reported")
        self.assertEqual(finding["risk"], "undetermined")
        self.assertIsNone(finding["bbox"])
        self.assertEqual(finding["references"], [{"source_id": "S1"}])
        self.assertEqual([source["id"] for source in result.analysis["sources"]], ["S1"])
        self.assertNotIn("excerpt", result.analysis["sources"][0])
        _, pins = self.assert_records(run, state="settled", liability=30, pin=True, actual=30)
        self.assertEqual(json.loads(pins[0]["result_json"])["analysis"], result.analysis)
        run.reopen()
        with self.assertRaises(BudgetGuardError):
            run.process(reconcile=True)
        self.assertEqual(run.process(reconcile=True, verify_receipt=lambda *_: True), result)
        self.assertEqual(run.rows()[1], pins)
        self.assert_no_resend_or_refund(run)

    def test_missing_or_malformed_input_never_reaches_transport(self):
        for situation in (None, " ", [], 1):
            with self.subTest(kind=type(situation).__name__):
                transport = FixedTransport(fixture_response())
                directory = self.enterContext(tempfile.TemporaryDirectory())
                with self.assertRaises(slps_ai.AnalysisError):
                    Rehearsal(directory, transport, situation=situation)
                self.assertEqual(transport.calls, 0)
        self.sdk.assert_not_called()

    def test_invalid_content_commits_accounted_rejection_without_analysis(self):
        semantic = sample()
        semantic["findings"][0]["certainty"] = "visible"
        for output in ("not-json", None, json.dumps(semantic)):
            with self.subTest(output_kind=type(output).__name__):
                run = self.make(fixture_response(output_text=output))
                run.deliver()
                with self.assertRaises(slps_ai.AnalysisError) as caught:
                    run.process()
                _, pins = self.assert_records(run, state="settled", liability=30, pin=True, actual=30)
                self.assertEqual(json.loads(pins[0]["result_json"]),
                                 {"analysis": None, "error": caught.exception.code})
                # Even a valid replacement cannot invent an analysis for this receipt.
                replacement = WrittenResponseEnvelope(run.plan.binding_digest, run.reservation.subrequest_id,
                                                       "fixture-model", fixture_response())
                with self.assertRaises(BudgetGuardError):
                    run.process(replacement)
                self.assertEqual(run.rows()[1], pins)
                self.assert_no_resend_or_refund(run)

    def test_bad_missing_and_wrong_model_receipts_preserve_full_liability(self):
        for response in (fixture_response(id=None), fixture_response(usage=None),
                         fixture_response(model="different-model"),
                         fixture_response(usage=NS(input_tokens=10, output_tokens=20, total_tokens=99))):
            with self.subTest(response=response.id):
                run = self.make(response)
                run.deliver()
                with self.assertRaises(BudgetGuardError):
                    run.process()
                self.assert_records(run, state="uncertain", liability=200, pin=False)
                run.reopen()
                with self.assertRaises(BudgetGuardError):
                    run.process(reconcile=True, verify_receipt=lambda *_: True)
                self.assert_no_resend_or_refund(run)

    def test_timeout_remains_uncertain_after_restart_without_retry(self):
        run = self.make(timeout=True)
        with self.assertRaises(TimeoutError):
            run.deliver()
        row, _ = self.assert_records(run, state="uncertain", liability=200, pin=False)
        self.assertEqual(row["reason_code"], "timeout")
        self.assertIsNone(run.envelope)
        run.reopen()
        self.assert_records(run, state="uncertain", liability=200, pin=False)
        self.assert_no_resend_or_refund(run)

    def test_changed_valid_output_conflicts_across_restart(self):
        run = self.make()
        run.deliver()
        first = run.process()
        pins = run.rows()[1]
        changed = sample()
        changed["summary"] = "Changed synthetic output"
        envelope = WrittenResponseEnvelope(run.plan.binding_digest, run.reservation.subrequest_id,
                                            "fixture-model", fixture_response(output_text=json.dumps(changed)))
        run.reopen()
        with self.assertRaises(BudgetGuardError):
            run.process(envelope, reconcile=True, verify_receipt=lambda *_: True)
        self.assertEqual(run.process(reconcile=True, verify_receipt=lambda *_: True), first)
        self.assertEqual(run.rows()[1], pins)
        self.assert_records(run, state="settled", liability=30, pin=True, actual=30)
        self.assert_no_resend_or_refund(run)

    def test_restart_after_precommit_failure_cannot_rebuild_output(self):
        run = self.make()
        run.deliver()
        original = run.guard._transaction
        observed = []
        @contextmanager
        def fail_before_commit(**kwargs):
            with original(**kwargs) as db:
                yield db
                observed.append((db.execute("SELECT state FROM budget_subrequests").fetchone()[0],
                                 db.execute("SELECT COUNT(*) FROM written_output_bindings").fetchone()[0]))
                raise RuntimeError("synthetic failure before commit")
        with patch.object(run.guard, "_transaction", fail_before_commit):
            with self.assertRaises(RuntimeError):
                run.process()
        self.assertEqual(observed, [("settled", 1)])
        self.assert_records(run, state="dispatched", liability=200, pin=False)
        run.reopen()
        with self.assertRaises(BudgetGuardError):
            run.process(reconcile=True, verify_receipt=lambda *_: True)
        self.assert_records(run, state="uncertain", liability=200, pin=False)
        self.assert_no_resend_or_refund(run)

    def test_restart_after_lost_return_recovers_committed_result_without_transport(self):
        run = self.make()
        run.deliver()
        original = run.guard._settle
        def fail_after_commit(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("synthetic lost return after commit")
        with patch.object(run.guard, "_settle", side_effect=fail_after_commit):
            with self.assertRaises(RuntimeError):
                run.process()
        _, pins = self.assert_records(run, state="settled", liability=30, pin=True, actual=30)
        run.reopen()
        result = run.process(reconcile=True, verify_receipt=lambda *_: True)
        self.assertEqual(result.analysis, json.loads(pins[0]["result_json"])["analysis"])
        self.assertEqual(run.rows()[1], pins)
        self.assert_no_resend_or_refund(run)


if __name__ == "__main__":
    unittest.main()
