import base64
import hashlib
import io
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from PIL import Image
import slps_ai
from ai_budget_guard import AIBudgetGuard, BudgetProfile, RateCard, Usage

def sample():
    return {"summary": "Un passaggio richiede verifica.", "findings": [{
        "id": "F1", "title": "Libera il passaggio", "evidence": "Un cavo attraversa il passaggio.",
        "certainty": "visible", "risk": "medium", "exposed_people": "Persone che attraversano il passaggio.",
        "action": "Instrada il cavo fuori dal percorso.", "deadline": "Prima del prossimo passaggio",
        "question": "", "critical_unknown": False,
        "bbox": {"x": 0.1, "y": 0.6, "width": 0.6, "height": 0.2}, "references": []
    }], "questions": [], "limitations": []}

@pytest.fixture
def configured(monkeypatch, tmp_path):
    raw = ("METODO DI PROVA: fonte solo per test software.\n"
           "37. REGOLA FINALE\nNon inventare.\n"
           "APPENDICE — CHANGELOG DELLA REVISIONE 1.1\nCronologia da escludere.").encode()
    path = tmp_path / "master.txt"
    path.write_bytes(raw)
    monkeypatch.setattr(slps_ai, "MASTER_SHA256", hashlib.sha256(raw).hexdigest())
    monkeypatch.setenv("SLPS_PROMPT_PATH", str(path))
    monkeypatch.setenv("OPENAI_API_KEY", "unit-test-no-network")
    monkeypatch.setenv("OPENAI_MODEL", "unit-test-model")
    monkeypatch.delenv("SLPS_SOURCES_PATH", raising=False)
    return path

@pytest.fixture
def photo_budget(tmp_path):
    guard = AIBudgetGuard(
        tmp_path / "private" / "ledger.sqlite3",
        rates=RateCard(1_000_000, 2_000_000, 0, 0),
        profile=BudgetProfile("mock", 44_000, 1, 1, 0),
    )
    return slps_ai.PhotoBudget(guard, "one-photo", "unit-test-model", Usage(20_000, 12_000))


def mock_client(data=None, **response_args):
    response = SimpleNamespace(id="resp_example", model="unit-test-model", status="completed", output=[],
                               output_text=json.dumps(data or sample()),
                               usage=SimpleNamespace(input_tokens=100, output_tokens=50, total_tokens=150))
    for key, value in response_args.items():
        setattr(response, key, value)
    client = Mock(max_retries=0)
    client.responses.create.return_value = response
    return client

def test_actual_photo_and_context_transmitted_with_approved_method(configured, photo_budget):
    output = io.BytesIO()
    Image.new("RGB", (4, 3), "red").save(output, "PNG")
    raw = output.getvalue()
    client = mock_client()
    result = slps_ai.analizza_immagine(raw, "image/png", "Macchina ferma.", budget=photo_budget, client=client)
    call = client.responses.create.call_args.kwargs
    parts = call["input"][0]["content"]
    assert "Macchina ferma." in parts[0]["text"]
    assert parts[1]["type"] == "input_image"
    assert base64.b64decode(parts[1]["image_url"].split(",", 1)[1]) == raw
    assert "37. REGOLA FINALE" in call["instructions"]
    assert "Cronologia da escludere." not in call["instructions"]
    assert call["store"] is False
    assert call["text"]["format"]["strict"] is True
    assert result["meta"]["model"] == call["model"] == photo_budget.model
    assert result["meta"]["method_version"] == "1.8"
    assert result["meta"]["image_sha256"] == hashlib.sha256(raw).hexdigest()
    assert result["sources"] == []
    assert "non ha fonti" in result["limitations"][-1]

@pytest.mark.parametrize("missing", ["OPENAI_API_KEY", "OPENAI_MODEL"])
def test_missing_configuration_no_provider_call(configured, photo_budget, monkeypatch, missing):
    monkeypatch.delenv(missing)
    client = mock_client()
    with pytest.raises(slps_ai.AnalysisError) as e:
        slps_ai.analizza_immagine(b"photo", "image/jpeg", budget=photo_budget, client=client)
    assert e.value.status == 503
    client.responses.create.assert_not_called()

def test_modified_master_rejected_before_provider(configured, photo_budget):
    configured.write_text("Unapproved method")
    client = mock_client()
    with pytest.raises(slps_ai.AnalysisError, match="non corrisponde"):
        slps_ai.analizza_immagine(b"photo", "image/jpeg", budget=photo_budget, client=client)
    client.responses.create.assert_not_called()

def test_missing_master_startup_and_failure_are_controlled(configured, photo_budget):
    configured.unlink()
    assert slps_ai.is_analysis_configured(budget=photo_budget) is False
    with pytest.raises(slps_ai.AnalysisError) as e:
        slps_ai.load_master()
    assert e.value.code == "prompt_missing"

@pytest.mark.parametrize("result", [{"summary": "all safe"}, {"findings": []}, None, [], "safe"])
def test_invalid_provider_result_not_shown_as_assessment(result):
    with pytest.raises(slps_ai.AnalysisError):
        slps_ai.validate_analysis(result, [])

def test_unknown_citation_removed_and_limitation_added():
    data = sample()
    data["findings"][0]["references"] = [{"source_id": "invented-law"}]
    result = slps_ai.validate_analysis(data, [])
    assert result["findings"][0]["references"] == []
    assert any("esclusi" in x for x in result["limitations"])

def test_critical_unknown_never_marked_complete():
    data = sample()
    data["findings"][0].update(risk="low", critical_unknown=True, question="Il mezzo è in movimento?")
    result = slps_ai.validate_analysis(data, [])
    assert result["needs_clarification"] is True

def test_undetermined_risk_never_marked_complete():
    data = sample()
    data["findings"][0]["risk"] = "undetermined"
    assert slps_ai.validate_analysis(data, [])["needs_clarification"] is True

def test_invalid_crop_not_displayed():
    data = sample()
    data["findings"][0]["bbox"].update(x=0.8, width=0.5)
    assert slps_ai.validate_analysis(data, [])["findings"][0]["bbox"] is None

def test_blank_urgent_question_rejected():
    data = sample()
    data["findings"][0]["critical_unknown"] = True
    with pytest.raises(slps_ai.AnalysisError):
        slps_ai.validate_analysis(data, [])

def test_duplicate_observation_ids_rejected():
    data = sample()
    data["findings"].append(deepcopy(data["findings"][0]))
    with pytest.raises(slps_ai.AnalysisError):
        slps_ai.validate_analysis(data, [])

@pytest.mark.parametrize("kwargs,code", [
    ({"status": "incomplete"}, "incomplete_response"),
    ({"output_text": "<h1>safe</h1>"}, "invalid_response"),
    ({"output": [SimpleNamespace(content=[SimpleNamespace(type="refusal")])]}, "refused"),
])
def test_incomplete_refused_or_nonjson_output(configured, photo_budget, kwargs, code):
    with pytest.raises(slps_ai.AnalysisError) as e:
        slps_ai.analizza_immagine(b"photo", "image/jpeg", budget=photo_budget, client=mock_client(**kwargs))
    assert e.value.code == code
    assert photo_budget.guard.snapshot(photo_budget.job_id).liability == 200

def test_quota_error_no_retry_no_provider_details(configured, photo_budget, monkeypatch):
    class FakeQuota(Exception):
        pass
    monkeypatch.setattr(slps_ai, "RateLimitError", FakeQuota)
    client = mock_client()
    client.responses.create.side_effect = FakeQuota("secret internal account detail")
    with pytest.raises(slps_ai.AnalysisError) as e:
        slps_ai.analizza_immagine(b"photo", "image/jpeg", budget=photo_budget, client=client)
    assert e.value.code == "quota_exceeded" and e.value.status == 429
    assert "secret" not in str(e.value)
    assert client.responses.create.call_count == 1

def test_sources_from_owner_registry_only(configured, photo_budget, monkeypatch, tmp_path):
    sources = [{"id": "S1", "title": "Fonte di prova", "url": "https://www.suva.ch/it-ch", "verified_at": "2026-10-23", "excerpt": "Testo esclusivamente per verifica software."}]
    path = tmp_path / "sources.json"
    path.write_text(json.dumps(sources))
    monkeypatch.setenv("SLPS_SOURCES_PATH", str(path))
    data = sample()
    data["findings"][0]["references"] = [{"source_id": "S1"}]
    result = slps_ai.analizza_immagine(b"photo", "image/jpeg", budget=photo_budget, client=mock_client(data))
    assert result["findings"][0]["references"] == [{"source_id": "S1"}]
    assert "excerpt" not in result["sources"][0]
    assert result["meta"]["reference_mode"] == "owner_verified_registry"


def test_no_budget_no_dispatch_even_with_configured_sdk(configured, monkeypatch):
    constructor = Mock()
    monkeypatch.setattr(slps_ai, "OpenAI", constructor)
    assert not slps_ai.is_analysis_configured()
    for _ in range(2):
        with pytest.raises(slps_ai.AnalysisError) as error:
            slps_ai.analizza_immagine(b"photo", "image/jpeg")
        assert error.value.code == "budget_required"
    constructor.assert_not_called()


def test_timeout_holds_full_reservation_across_reopen(configured, photo_budget, monkeypatch):
    client = mock_client()
    guard = photo_budget.guard

    def timeout(**payload):
        before = guard.snapshot(photo_budget.job_id)
        assert (before.unresolved, before.liability) == (1, 44_000)
        raise TimeoutError()

    client.responses.create.side_effect = timeout
    constructor = Mock(return_value=client)
    monkeypatch.setattr(slps_ai, "OpenAI", constructor)
    with pytest.raises(slps_ai.AnalysisError) as error:
        slps_ai.analizza_immagine(b"photo", "image/jpeg", budget=photo_budget)
    assert error.value.code == "provider_timeout"
    reopened = AIBudgetGuard(guard.path, rates=guard.rates, profile=guard.profile)
    ticket = slps_ai.PhotoBudget(reopened, photo_budget.job_id, photo_budget.model, photo_budget.maximum_usage)
    with pytest.raises(slps_ai.AnalysisError) as retry:
        slps_ai.analizza_immagine(b"photo", "image/jpeg", budget=ticket)
    assert retry.value.code == "budget_subrequest_already_recorded"
    after = reopened.snapshot(ticket.job_id)
    assert (after.unresolved, after.liability) == (1, 44_000)
    assert constructor.call_count == 1 and constructor.call_args.kwargs["max_retries"] == 0
    assert client.responses.create.call_count == 1


@pytest.mark.parametrize("fields", [
    {"id": None}, {"usage": None},
    {"model": None}, {"model": 123}, {"model": ""}, {"model": "unit-test-model "},
    {"usage": SimpleNamespace(input_tokens=True, output_tokens=12, total_tokens=13)},
    {"usage": SimpleNamespace(input_tokens=0, output_tokens=0, total_tokens=0)},
    {"usage": SimpleNamespace(input_tokens=0, output_tokens=5, total_tokens=5)},
    {"usage": SimpleNamespace(input_tokens=10, output_tokens=0, total_tokens=10)},
    {"usage": SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=1500)},
    {"usage": SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15.0)},
    {"usage": SimpleNamespace(input_tokens=10, output_tokens=5)},
])
def test_missing_receipt_cannot_return_a_report(configured, photo_budget, fields):
    client = mock_client(**fields)
    with pytest.raises(slps_ai.AnalysisError) as error:
        slps_ai.analizza_immagine(b"photo", "image/jpeg", budget=photo_budget, client=client)
    assert error.value.code == "budget_receipt_missing"
    state = photo_budget.guard.snapshot(photo_budget.job_id)
    assert (state.unresolved, state.liability) == (1, 44_000)


@pytest.mark.parametrize("case", ["different", "missing", "unreadable"])
def test_unconfirmed_photo_model_holds_reservation_across_reopen(configured, photo_budget, case):
    from dataclasses import replace
    import sqlite3

    client = mock_client(model="unit-test-model-tag")
    response = client.responses.create.return_value
    if case == "missing":
        del response.model
    elif case == "unreadable":
        class UnreadableModel(SimpleNamespace):
            @property
            def model(self):
                raise RuntimeError("private provider detail")
        client.responses.create.return_value = UnreadableModel(**vars(response))

    with pytest.raises(slps_ai.AnalysisError) as error:
        slps_ai.analizza_immagine(b"photo", "image/jpeg", budget=photo_budget, client=client)
    assert error.value.code == "budget_receipt_missing"
    assert "private provider detail" not in str(error.value)
    guard = photo_budget.guard
    reopened = AIBudgetGuard(guard.path, rates=guard.rates, profile=guard.profile)
    with pytest.raises(slps_ai.AnalysisError) as retry:
        slps_ai.analizza_immagine(b"photo", "image/jpeg", budget=replace(photo_budget, guard=reopened), client=client)
    assert retry.value.code == "budget_subrequest_already_recorded"
    client.responses.create.assert_called_once()
    with sqlite3.connect(guard.path) as connection:
        sid = connection.execute("SELECT subrequest_id FROM budget_subrequests").fetchone()[0]
    assert reopened.subrequest_state(sid) == "uncertain"
    state = reopened.snapshot(photo_budget.job_id)
    assert (state.unresolved, state.liability) == (1, 44_000)


def test_reject_mismatched_model_retries_and_excessive_reservation(configured, photo_budget, monkeypatch):
    client = mock_client()
    monkeypatch.setenv("OPENAI_MODEL", "unexpected")
    assert not slps_ai.is_analysis_configured(budget=photo_budget)
    with pytest.raises(slps_ai.AnalysisError) as wrong_model:
        slps_ai.analizza_immagine(b"photo", "image/jpeg", client=client, budget=photo_budget)
    assert wrong_model.value.code == "budget_configuration_invalid"
    monkeypatch.setenv("OPENAI_MODEL", photo_budget.model)
    assert slps_ai.is_analysis_configured(budget=photo_budget)
    client.max_retries = 1
    with pytest.raises(slps_ai.AnalysisError) as retries:
        slps_ai.analizza_immagine(b"photo", "image/jpeg", client=client, budget=photo_budget)
    assert retries.value.code == "budget_configuration_invalid"
    client.max_retries = 0
    ticket = slps_ai.PhotoBudget(photo_budget.guard, "over", photo_budget.model, Usage(20_001, 12_000))
    with pytest.raises(slps_ai.AnalysisError) as ceiling:
        slps_ai.analizza_immagine(b"photo", "image/jpeg", client=client, budget=ticket)
    assert ceiling.value.code == "budget_ceiling_exceeded"
    client.responses.create.assert_not_called()


def test_actual_overage_blocks_job_and_report(configured, photo_budget):
    client = mock_client(usage=SimpleNamespace(input_tokens=20_001, output_tokens=1, total_tokens=20_002))
    for code in ("budget_overage", "budget_job_blocked"):
        with pytest.raises(slps_ai.AnalysisError) as error:
            slps_ai.analizza_immagine(b"photo", "image/jpeg", client=client, budget=photo_budget)
        assert error.value.code == code
    assert client.responses.create.call_count == 1


def test_photo_recovery_opt_in_timeout_restart_never_resends(configured, photo_budget):
    from dataclasses import replace
    import sqlite3
    ticket = replace(photo_budget, persist_recovery=True)
    client = mock_client()
    client.responses.create.side_effect = TimeoutError("private provider detail")
    with pytest.raises(slps_ai.AnalysisError) as error:
        slps_ai.analizza_immagine(b"photo", "image/png", budget=ticket, client=client)
    assert error.value.code == "provider_timeout"
    with sqlite3.connect(ticket.guard.path) as connection:
        sid = connection.execute("SELECT subrequest_id FROM budget_subrequests").fetchone()[0]
    reopened = AIBudgetGuard(ticket.guard.path, rates=ticket.guard.rates, profile=ticket.guard.profile)
    recovered = reopened.recover_for_reconciliation(sid)
    assert reopened.snapshot(ticket.job_id).liability == recovered.reserved_cost
    with pytest.raises(slps_ai.AnalysisError):
        slps_ai.analizza_immagine(b"photo", "image/png", budget=replace(ticket, guard=reopened), client=client)
    assert client.responses.create.call_count == 1
    assert recovered.capability not in str(error.value)
    receipt = reopened.reconcile_uncertain(recovered, "operator-verified", Usage(100, 50), verify_receipt=lambda *args: True)
    assert receipt.state == "settled"
    assert recovered.capability not in repr(receipt)


def test_photo_recovery_flag_requires_bool_before_dispatch(configured, photo_budget):
    from dataclasses import replace
    client = mock_client()
    with pytest.raises(slps_ai.AnalysisError) as error:
        slps_ai.analizza_immagine(b"photo", "image/png", budget=replace(photo_budget, persist_recovery="true"), client=client)
    assert error.value.code == "budget_configuration_invalid"
    client.responses.create.assert_not_called()
