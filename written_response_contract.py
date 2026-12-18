"""Offline written response accounting; no dispatch or provider authentication.

Only a trusted server boundary may supply the binding envelope and any recovery
verifier. These labels bind local fixtures; they do not prove receipt provenance.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Callable

from ai_budget_guard import AIBudgetGuard, BudgetGuardError, ReceiptMetadata, Reservation, Usage
from slps_ai import AnalysisError, _read_photo_receipt
from written_analysis import validate_written_analysis
from written_budget_contract import WrittenReservationPlan


@dataclass(frozen=True, repr=False)
class WrittenResponseEnvelope:
    """Trusted local correlation labels, never values accepted from an HTTP client."""
    binding_digest: str
    subrequest_id: str
    model: str
    response: object = field(repr=False)


@dataclass(frozen=True, repr=False)
class WrittenResponseResult:
    analysis: dict = field(repr=False)
    receipt: ReceiptMetadata


def _invalid() -> None:
    raise BudgetGuardError("budget_written_response_invalid", "Contratto della risposta testuale non valido.") from None


def _check_binding(guard, plan, reservation, envelope):
    if (not isinstance(guard, AIBudgetGuard) or type(plan) is not WrittenReservationPlan
            or type(reservation) is not Reservation or type(envelope) is not WrittenResponseEnvelope):
        _invalid()
    checked = WrittenReservationPlan(plan.request, plan.profile, plan.rates, plan.ordinal)
    if (checked.binding_digest != getattr(plan, "_sealed_digest", None)
            or guard.profile.fingerprint != checked.profile.fingerprint
            or guard.rates.fingerprint != checked.rates.fingerprint
            or reservation.kind != "text" or reservation.ordinal != checked.ordinal
            or reservation.subrequest_id != checked.subrequest.stable_id(reservation.job_id)
            or reservation.reserved_cost != checked.request.maximum_usage.cost(checked.rates)
            or envelope.binding_digest != checked.binding_digest
            or envelope.subrequest_id != reservation.subrequest_id
            or envelope.model != checked.request.payload["model"]):
        _invalid()
    return checked


def _quarantine(guard, reservation):
    # Never release or synthesize a zero-cost receipt. The transition also
    # authorizes the capability. Terminal/recovered states retain their state.
    if guard.subrequest_state(reservation.subrequest_id) == "dispatched":
        guard.mark_uncertain(reservation, "provider_receipt_missing")


def process_written_response(guard: AIBudgetGuard, plan: WrittenReservationPlan,
                             reservation: Reservation, envelope: WrittenResponseEnvelope, *,
                             reconcile: bool = False,
                             verify_receipt: Callable[[str, str, Usage], bool] | None = None
                             ) -> WrittenResponseResult:
    """Account an already obtained synthetic response, then validate its content.

    Caller must have recorded dispatch separately. No reservation, dispatch,
    migration, retry, recovery or release occurs here. Reconciliation is explicit;
    recovered capabilities require the guard's trusted verification callback.
    Even unusable content can cost money, so valid usage settles first.
    """
    checked = _check_binding(guard, plan, reservation, envelope)
    if type(reconcile) is not bool or (verify_receipt is not None and not callable(verify_receipt)):
        _invalid()
    try:
        # Reuse the existing combined-token parser, including total/type checks.
        receipt_id, usage, output_text = _read_photo_receipt(envelope.response)
        # A text receipt cannot silently discard other modality dimensions.
        counts = envelope.response.usage
        if (getattr(counts, "image_units", 0) != 0
                or getattr(counts, "audio_milliseconds", 0) != 0
                or getattr(envelope.response, "model", None) != checked.request.payload["model"]):
            _invalid()
    except Exception:
        _quarantine(guard, reservation)
        raise BudgetGuardError("budget_receipt_missing", "Consumo testuale non confermato; verifica necessaria.") from None
    try:
        if reconcile:
            receipt = guard.reconcile_uncertain(reservation, receipt_id, usage, verify_receipt=verify_receipt)
        else:
            receipt = guard.settle(reservation, receipt_id, usage)
    except BudgetGuardError as exc:
        if exc.code in {"budget_identifier_invalid", "budget_receipt_conflict"}:
            _quarantine(guard, reservation)
        raise
    if receipt.state != "settled":
        raise AnalysisError("budget_overage", "Il consumo supera la riserva autorizzata.", 503)
    try:
        response = envelope.response
        if getattr(response, "status", None) != "completed":
            raise AnalysisError("incomplete_response", "Elaborazione testuale incompleta.")
        if any(getattr(part, "type", None) == "refusal"
               for item in getattr(response, "output", []) for part in getattr(item, "content", [])):
            raise AnalysisError("refused", "Nessuna analisi testuale prodotta.", 422)
        data = json.loads(output_text)
    except AnalysisError:
        raise
    except Exception:
        raise AnalysisError("invalid_response", "Risposta testuale non utilizzabile.") from None
    return WrittenResponseResult(validate_written_analysis(data, checked.request.sources), receipt)
