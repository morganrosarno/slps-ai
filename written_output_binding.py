"""Private synthetic-only candidate. No real-data durability certification.

The existing budget ledger owns accounting and atomic result bindings. Trusted
server correlation labels do not authenticate provider responses.
"""
import hashlib
import json
import secrets

from ai_budget_guard import AIBudgetGuard, BudgetGuardError
from slps_ai import AnalysisError, _read_photo_receipt
from written_analysis import validate_written_analysis
from written_response_contract import WrittenResponseResult, _check_binding, _invalid, _quarantine

_TABLE = """CREATE TABLE written_output_bindings (
 subrequest_id TEXT PRIMARY KEY REFERENCES budget_subrequests(subrequest_id),
 request_digest TEXT NOT NULL,
 receipt_digest TEXT NOT NULL,
 content_digest TEXT NOT NULL,
 result_json TEXT NOT NULL,
 record_digest TEXT NOT NULL
)"""


def _fail():
    raise BudgetGuardError("budget_output_binding_unavailable",
                           "Esito testuale non confermato; verifica necessaria.") from None


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _hash(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _schema(db):
    row = db.execute("SELECT sql FROM sqlite_master WHERE name='written_output_bindings'").fetchone()
    if row is None or row[0] != _TABLE:
        _fail()
    if db.execute("SELECT 1 FROM sqlite_master WHERE tbl_name='written_output_bindings' "
                  "AND type<>'table' AND sql IS NOT NULL LIMIT 1").fetchone():
        _fail()


def prepare_written_output_binding(guard, *, workers_quiescent=False):
    """Explicit opt-in, synthetic ledgers only. Never invoked by processing.

    No backfill of historical receipts from incoming responses is supported.
    """
    if type(guard) is not AIBudgetGuard or workers_quiescent is not True:
        _fail()
    with guard._transaction(exclusive=True) as db:
        if guard._schema_version(db) != 3:
            _fail()
        row = db.execute("SELECT 1 FROM sqlite_master WHERE name='written_output_bindings'").fetchone()
        if row is None:
            db.execute(_TABLE)
        _schema(db)


def process_durable_written_response(guard, plan, reservation, envelope, *,
                                    reconcile=False, verify_receipt=None):
    """Atomically persist the synthetic outcome with usage, then return or reject.

    Recovery requires existing trusted receipt proof AND an intact matching
    output binding. Unbound recovered outputs are unavailable, without repair.
    """
    checked = _check_binding(guard, plan, reservation, envelope)
    if type(reconcile) is not bool or (verify_receipt is not None and not callable(verify_receipt)):
        _invalid()
    try:
        receipt_id, usage, output_text = _read_photo_receipt(envelope.response)
        response = envelope.response
        if (getattr(response.usage, "image_units", 0) != 0
                or getattr(response.usage, "audio_milliseconds", 0) != 0
                or getattr(response, "model", None) != checked.request.payload["model"]):
            _invalid()
        status = getattr(response, "status", None)
        refusal = any(getattr(p, "type", None) == "refusal"
                      for item in getattr(response, "output", [])
                      for p in getattr(item, "content", []))
        content_digest = _hash({"text": output_text, "status": status, "refusal": refusal})
    except Exception:
        _quarantine(guard, reservation)
        raise BudgetGuardError("budget_receipt_missing", "Consumo testuale non confermato; verifica necessaria.") from None
    error = None
    analysis = None
    try:
        if status != "completed":
            raise AnalysisError("incomplete_response", "Elaborazione testuale incompleta.")
        if refusal:
            raise AnalysisError("refused", "Nessuna analisi testuale prodotta.", 422)
        try:
            data = json.loads(output_text)
        except Exception:
            raise AnalysisError("invalid_response", "Risposta testuale non utilizzabile.") from None
        analysis = validate_written_analysis(data, checked.request.sources)
    except AnalysisError as exc:
        error = exc
    candidate_json = _json({"analysis": analysis, "error": error.code if error else None})
    stored = []

    def bind(db, row, replay, recovered):
        _schema(db)
        found = db.execute("SELECT * FROM written_output_bindings WHERE subrequest_id=?",
                           (reservation.subrequest_id,)).fetchone()
        values = (reservation.subrequest_id, checked.binding_digest, row["receipt_digest"],
                  content_digest, candidate_json)
        digest = _hash(values)
        if found is not None:
            persisted = tuple(found[k] for k in ("subrequest_id", "request_digest", "receipt_digest",
                                                 "content_digest", "result_json"))
            if (not replay or any(type(v) is not str for v in (*persisted, found["record_digest"]))
                    or not secrets.compare_digest(_hash(persisted), found["record_digest"])
                    or persisted != values or not secrets.compare_digest(digest, found["record_digest"])):
                _fail()
            stored.append(json.loads(found["result_json"]))
            return
        if replay or recovered or row["reason_code"] == "operator_reconciliation_required":
            _fail()
        db.execute("INSERT INTO written_output_bindings VALUES (?,?,?,?,?,?)", (*values, digest))
        stored.append(json.loads(candidate_json))

    try:
        receipt = guard._settle(reservation, receipt_id, usage,
                                expected_states=("uncertain",) if reconcile else ("dispatched",),
                                verify_receipt=verify_receipt, _bind_result=bind)
    except BudgetGuardError as exc:
        if exc.code in {"budget_identifier_invalid", "budget_receipt_conflict"}:
            _quarantine(guard, reservation)
        raise
    if receipt.state != "settled":
        raise AnalysisError("budget_overage", "Il consumo supera la riserva autorizzata.", 503)
    if error is not None:
        raise error
    return WrittenResponseResult(stored[0]["analysis"], receipt)
