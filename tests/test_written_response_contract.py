"""Synthetic accounting fixtures, never real provider responses."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from ai_budget_guard import AIBudgetGuard, BudgetGuardError, BudgetProfile, RateCard, Usage
import slps_ai
from written_request import build_written_request, require_text_budget_support
from written_budget_contract import WrittenReservationPlan, reserve_written_plan
from written_response_contract import WrittenResponseEnvelope, process_written_response
from test_written_analysis import sample

class WrittenResponseContractTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(slps_ai, "load_master", return_value=("FIXTURE", "a" * 64)))
        self.enterContext(patch.object(slps_ai, "load_sources", return_value=[]))
        self.sdk = self.enterContext(patch.object(slps_ai, "OpenAI", side_effect=AssertionError("SDK forbidden")))
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.rates = RateCard(1000000, 1000000, 0, 0)
        self.profile = BudgetProfile("fixture", 500, 2, 0, 0, 2)
        self.guard = AIBudgetGuard(Path(directory)/"ledger.sqlite", rates=self.rates, profile=self.profile)
        self.guard.migrate_text_schema(workers_quiescent=True)
        request = build_written_request("CASE FIXTURE", model="fixture-model", maximum_usage=Usage(100,100), max_output_tokens=100)
        self.plan = WrittenReservationPlan(request, self.profile, self.rates)
        self.reservation = reserve_written_plan(self.guard, "fixture-job", self.plan, persist_recovery=True)
        self.guard.begin_dispatch(self.reservation)
    def response(self, **changes):
        values = dict(id="fixture-receipt",model="fixture-model",usage=NS(input_tokens=10,output_tokens=20,total_tokens=30),status="completed",output=[],output_text=json.dumps(sample()))
        values.update(changes)
        return NS(**values)
    def envelope(self, response=None, **changes):
        values = dict(binding_digest=self.plan.binding_digest,subrequest_id=self.reservation.subrequest_id,model="fixture-model",response=response or self.response())
        values.update(changes)
        return WrittenResponseEnvelope(**values)
    def process(self, envelope=None, **kwargs):
        return process_written_response(self.guard,self.plan,self.reservation,envelope or self.envelope(),**kwargs)
    def state(self, state, liability):
        self.assertEqual(self.guard.subrequest_state(self.reservation.subrequest_id),state)
        self.assertEqual(self.guard.snapshot("fixture-job").liability,liability)
        self.sdk.assert_not_called()
    def test_valid_and_exact_accounting_replay(self):
        first=self.process()
        self.assertTrue(first.analysis["needs_clarification"])
        self.assertEqual(self.process().receipt,first.receipt)
        self.state("settled",30)
    def test_envelope_mismatches_preserve_funds(self):
        for change in (dict(binding_digest="b"*64),dict(subrequest_id="srq_"+"c"*40),dict(model="alias")):
            with self.subTest(change=change),self.assertRaises(BudgetGuardError): self.process(self.envelope(**change))
            self.state("dispatched",200)
    def test_tampered_plan(self):
        object.__setattr__(self.plan,"ordinal",2)
        with self.assertRaises(BudgetGuardError): self.process()
        self.state("dispatched",200)
    def test_wrong_reservation(self):
        for value in (replace(self.reservation,job_id="other"),replace(self.reservation,capability="bad"),replace(self.reservation,kind="vision"),replace(self.reservation,reserved_cost=1)):
            with self.subTest(),self.assertRaises(BudgetGuardError): process_written_response(self.guard,self.plan,value,self.envelope())
        self.state("dispatched",200)
    def test_response_model_missing_or_alias(self):
        for model in (None,"alias","",1):
            with self.subTest(),self.assertRaises(BudgetGuardError): self.process(self.envelope(self.response(model=model)))
            self.state("uncertain",200)
        response=self.response(); del response.model
        with self.assertRaises(BudgetGuardError): self.process(self.envelope(response))
    def test_invalid_usage_and_dimensions(self):
        for usage in (None,NS(input_tokens=True,output_tokens=20,total_tokens=21),NS(input_tokens=-1,output_tokens=20,total_tokens=19),NS(input_tokens=10,output_tokens=20,total_tokens=31),NS(input_tokens=10,output_tokens=20,total_tokens=30,image_units=1),NS(input_tokens=10,output_tokens=20,total_tokens=30,audio_milliseconds=1),NS(input_tokens=0,output_tokens=20,total_tokens=20)):
            with self.subTest(),self.assertRaises(BudgetGuardError): self.process(self.envelope(self.response(usage=usage)))
            self.state("uncertain",200)
    def test_invalid_receipt_id(self):
        with self.assertRaises(BudgetGuardError): self.process(self.envelope(self.response(id=None)))
        self.state("uncertain",200)
    def test_usage_settles_before_content_rejected(self):
        data=sample(); data["findings"][0]["certainty"]="visible"
        for change in (dict(output_text="bad"),dict(output_text="{}"),dict(output_text=None),dict(status="incomplete"),dict(output=[NS(content=[NS(type="refusal")])]),dict(output_text=json.dumps(data))):
            with self.subTest(),self.assertRaises(slps_ai.AnalysisError): self.process(self.envelope(self.response(**change)))
            self.state("settled",30)
    def test_overage(self):
        with self.assertRaises(slps_ai.AnalysisError) as caught: self.process(self.envelope(self.response(usage=NS(input_tokens=101,output_tokens=20,total_tokens=121))))
        self.assertEqual(caught.exception.code,"budget_overage")
        self.state("overage",121)
        self.assertEqual(self.guard.snapshot("fixture-job").status,"blocked")
    def test_conflicting_receipt_replay(self):
        first=self.process()
        with self.assertRaises(BudgetGuardError): self.process(self.envelope(self.response(id="different")))
        self.assertEqual(self.guard.receipt(self.reservation.subrequest_id),first.receipt)
        self.state("settled",30)
    def test_receipt_reuse_between_requests(self):
        self.process()
        plan=WrittenReservationPlan(self.plan.request,self.profile,self.rates,2)
        reservation=reserve_written_plan(self.guard,"fixture-job",plan)
        self.guard.begin_dispatch(reservation)
        envelope=WrittenResponseEnvelope(plan.binding_digest,reservation.subrequest_id,"fixture-model",self.response())
        with self.assertRaises(BudgetGuardError): process_written_response(self.guard,plan,reservation,envelope)
        self.assertEqual(self.guard.subrequest_state(reservation.subrequest_id),"uncertain")
        self.assertEqual(self.guard.snapshot("fixture-job").liability,230)
    def test_reserved_cannot_settle_gate_blocked(self):
        plan=WrittenReservationPlan(self.plan.request,self.profile,self.rates,2)
        reservation=reserve_written_plan(self.guard,"fixture-job",plan)
        envelope=WrittenResponseEnvelope(plan.binding_digest,reservation.subrequest_id,"fixture-model",self.response())
        with self.assertRaises(BudgetGuardError): process_written_response(self.guard,plan,reservation,envelope)
        self.assertEqual(self.guard.subrequest_state(reservation.subrequest_id),"reserved")
        with self.assertRaises(slps_ai.AnalysisError) as caught: require_text_budget_support(plan.request)
        self.assertEqual(caught.exception.code,"budget_text_unsupported")
    def test_recovery_explicit_verification_and_replay(self):
        self.reservation=self.guard.recover_for_reconciliation(self.reservation.subrequest_id)
        for kwargs in ({},dict(reconcile=True),dict(reconcile=True,verify_receipt=lambda *_:False)):
            with self.subTest(),self.assertRaises(BudgetGuardError): self.process(**kwargs)
            self.state("uncertain",200)
        first=self.process(reconcile=True,verify_receipt=lambda *_:True)
        self.state("settled",30)
        with self.assertRaises(BudgetGuardError): self.process(reconcile=True)
        self.assertEqual(self.process(reconcile=True,verify_receipt=lambda *_:True).receipt,first.receipt)
    def test_content_replay_is_revalidated_not_authenticated(self):
        first=self.process()
        data=sample(); data["summary"]="Changed fixture"
        second=self.process(self.envelope(self.response(output_text=json.dumps(data))))
        self.assertEqual(first.receipt,second.receipt)
        self.assertNotEqual(first.analysis["summary"],second.analysis["summary"])
        self.state("settled",30)

if __name__ == "__main__": unittest.main()
