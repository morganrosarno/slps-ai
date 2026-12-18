"""Offline written-request reservation contract. No dispatch implementation.

This module prepares and reserves immutable text plans against an explicitly
migrated ledger. A reservation is accounting state, never permission to call a
provider. Transport, receipt parsing and application integration are absent.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import re

from ai_budget_guard import AIBudgetGuard, BudgetGuardError, BudgetProfile, RateCard, Reservation, SubrequestPlan, Usage
from written_request import WrittenRequest


def _invalid() -> None:
    raise BudgetGuardError("budget_written_contract_invalid", "Contratto budget testuale non valido.") from None


def _copy_request(request: WrittenRequest) -> WrittenRequest:
    """Check a text envelope without loading master, registry or credentials."""
    try:
        if type(request) is not WrittenRequest:
            _invalid()
        payload, sources, method = request.payload, request.sources, request.method
        if (not isinstance(payload, dict) or not isinstance(sources, list)
                or not all(isinstance(source, dict) for source in sources)
                or not isinstance(method, dict)):
            _invalid()
        if set(payload) != {"model", "instructions", "input", "text", "max_output_tokens", "store"}:
            _invalid()
        if (not isinstance(payload["model"], str) or not payload["model"].strip()
                or payload["model"] != payload["model"].strip()
                or not isinstance(payload["instructions"], str) or not payload["instructions"].strip()
                or payload["store"] is not False
                or type(payload["max_output_tokens"]) is not int
                or not 1 <= payload["max_output_tokens"] <= 12000):
            _invalid()
        messages = payload["input"]
        if (not isinstance(messages, list) or len(messages) != 1
                or set(messages[0]) != {"role", "content"} or messages[0]["role"] != "user"):
            _invalid()
        content = messages[0]["content"]
        if (not isinstance(content, list) or len(content) != 1
                or set(content[0]) != {"type", "text"} or content[0]["type"] != "input_text"
                or not isinstance(content[0]["text"], str) or not content[0]["text"].strip()
                or len(content[0]["text"]) > 8000):
            _invalid()
        fmt = payload["text"]["format"]
        if (fmt["type"] != "json_schema" or fmt["strict"] is not True
                or not isinstance(fmt["schema"], dict)
                or not all(isinstance(method[key], str) and method[key] for key in ("version", "adapter_version"))
                or re.fullmatch(r"[0-9a-f]{64}", method["sha256"]) is None):
            _invalid()
        if type(request.maximum_usage) is not Usage:
            _invalid()
        usage = Usage(**asdict(request.maximum_usage))
        # SubrequestPlan validates Usage's type and text-only dimensions.
        SubrequestPlan("text", 1, request.binding_digest, usage)
        if usage.input_units <= 0 or usage.output_units < payload["max_output_tokens"]:
            _invalid()
        encoded = json.dumps({"payload": payload, "sources": sources, "method": method},
                             sort_keys=True, separators=(",", ":"), allow_nan=False)
        return WrittenRequest(encoded, usage)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        _invalid()


@dataclass(frozen=True, repr=False)
class WrittenReservationPlan:
    """Private immutable snapshot, explicit profile and rate binding.

    Accessors return detached request payloads. The contract does not attest
    token estimates, method authenticity, model pricing or semantic quality.
    """
    request: WrittenRequest = field(repr=False)
    profile: BudgetProfile
    rates: RateCard
    ordinal: int = 1
    _sealed_digest: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "request", _copy_request(self.request))
        if type(self.profile) is not BudgetProfile or type(self.rates) is not RateCard:
            _invalid()
        try:
            object.__setattr__(self, "profile", BudgetProfile(**asdict(self.profile)))
            object.__setattr__(self, "rates", RateCard(**asdict(self.rates)))
        except (BudgetGuardError, TypeError, AttributeError):
            _invalid()
        if (self.profile.max_text != self.profile.max_subrequests
                or self.profile.max_vision != 0 or self.profile.max_transcription != 0):
            _invalid()
        self.subrequest  # Validate ordinal before any ledger access.
        object.__setattr__(self, "_sealed_digest", self.binding_digest)

    @property
    def binding_digest(self) -> str:
        value = {"contract": "written-reservation-1", "request": self.request.binding_digest,
                 "profile": self.profile.fingerprint, "rates": self.rates.fingerprint,
                 "ordinal": self.ordinal}
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    @property
    def subrequest(self) -> SubrequestPlan:
        return SubrequestPlan("text", self.ordinal, self.binding_digest, self.request.maximum_usage)


def reserve_written_plan(guard: AIBudgetGuard, job_id: str, plan: WrittenReservationPlan,
                         *, persist_recovery: bool = False) -> Reservation:
    """Reserve only; schema 2 fails closed, with no automatic migration.

    Duplicate requests retain the ledger's no-retry rule. Recovery remains the
    guard's reconciliation-only operation and never enables dispatch here.
    """
    if (type(plan) is not WrittenReservationPlan or not isinstance(guard, AIBudgetGuard)
            or type(persist_recovery) is not bool):
        _invalid()
    checked = WrittenReservationPlan(plan.request, plan.profile, plan.rates, plan.ordinal)
    if checked.binding_digest != getattr(plan, "_sealed_digest", None):
        _invalid()
    if (guard.profile.fingerprint != checked.profile.fingerprint
            or guard.rates.fingerprint != checked.rates.fingerprint):
        raise BudgetGuardError("budget_configuration_conflict", "Configurazione diversa dal contratto testuale.")
    guard.start_job(job_id, profile=checked.profile)
    return guard.reserve(job_id, checked.subrequest, persist_recovery=persist_recovery)
