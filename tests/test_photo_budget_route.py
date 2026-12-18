import hashlib
import io
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image
import pytest

import server
import slps_ai
from ai_budget_guard import AIBudgetGuard, BudgetProfile, RateCard, Usage


@pytest.fixture
def synthetic(tmp_path, monkeypatch):
    method = b"Synthetic method fixture for the photo route test."
    method_path = tmp_path / "method.txt"
    method_path.write_bytes(method)
    model = "synthetic-photo-model"
    monkeypatch.setenv("SLPS_PROMPT_PATH", str(method_path))
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-fixture-only")
    monkeypatch.setenv("OPENAI_MODEL", model)
    monkeypatch.delenv("SLPS_SOURCES_PATH", raising=False)
    monkeypatch.setattr(slps_ai, "MASTER_SHA256", hashlib.sha256(method).hexdigest())
    sdk = Mock(side_effect=AssertionError("Unexpected SDK construction"))
    monkeypatch.setattr(slps_ai, "OpenAI", sdk)
    guard = AIBudgetGuard(
        tmp_path / "ledger" / "photo.sqlite3",
        rates=RateCard(1_000_000, 2_000_000, 0, 0),
        profile=BudgetProfile("photo-test", 44_000, 1, 1, 0),
    )
    provider = Mock()

    def synthetic_response(**payload):
        return SimpleNamespace(
            id=f"receipt_{provider.call_count}", model=payload["model"], status="completed", output=[],
            output_text=json.dumps({"summary": "Rapporto sintetico", "findings": [], "questions": [], "limitations": []}),
            usage=SimpleNamespace(input_tokens=100, output_tokens=50, total_tokens=150),
        )

    provider.side_effect = synthetic_response
    config = {
        "TESTING": True, "DATA_MODE": "synthetic", "AUTH_MODE": "pilot",
        "PRIVATE_GATE_ENABLED": False,
        "SECRET_KEY": "synthetic-test-session-secret-32-characters", "SESSION_COOKIE_SECURE": False,
        "PILOT_PASSWORD": "synthetic-test-password", "PILOT_TENANT_ID": "synthetic-company",
        "PILOT_OWNER_ID": "synthetic-owner", "PILOT_PLAN": "trial", "TRIAL_ANALYSES_TOTAL": 1,
        "RATE_DB_PATH": str(tmp_path / "limits.sqlite3"),
        "CASE_DB_PATH": str(tmp_path / "cases.sqlite3"),
        "HISTORY_ROOT": str(tmp_path / "media"), "ANALYSES_PER_HOUR": 10,
        "PHOTO_ANALYSIS_SYNTHETIC_ENABLED": True,
        "PHOTO_ANALYSIS_SYNTHETIC_BUDGET": server.SyntheticPhotoBudget(guard, model, Usage(20_000, 12_000)),
        "PHOTO_ANALYSIS_SYNTHETIC_PROVIDER": server.SyntheticPhotoProvider(provider),
    }
    yield config, guard, provider
    sdk.assert_not_called()


def _login(client):
    session = client.get("/api/session").json
    login = client.post("/api/login", json={"password": "synthetic-test-password"},
                        headers={"X-CSRF-Token": session["csrf"]})
    assert login.status_code == 200
    assert session["analysis_configured"] == login.json["analysis_configured"]
    return login.json


def _upload(client, login, *, filename="photo.png", **fields):
    raw = io.BytesIO()
    Image.new("RGB", (20, 30), "blue").save(raw, "PNG")
    raw.seek(0)
    return client.post("/analizza", data={"file": (raw, filename), "context": "Contesto sintetico", **fields},
                       headers={"X-CSRF-Token": login["csrf"]})


def _entitlement(client):
    return client.get("/api/session").json["entitlement"]


def _requests(guard):
    with sqlite3.connect(guard.path) as db:
        return db.execute("SELECT job_id, subrequest_id, state FROM budget_subrequests ORDER BY job_id").fetchall()


@pytest.mark.parametrize("overrides", [
    {"PHOTO_ANALYSIS_SYNTHETIC_ENABLED": False, "PHOTO_ANALYSIS_SYNTHETIC_BUDGET": None,
     "PHOTO_ANALYSIS_SYNTHETIC_PROVIDER": None},
    {"PHOTO_ANALYSIS_SYNTHETIC_ENABLED": "true"},
    {"PHOTO_ANALYSIS_SYNTHETIC_BUDGET": None},
    {"PHOTO_ANALYSIS_SYNTHETIC_PROVIDER": None},
    {"PHOTO_ANALYSIS_SYNTHETIC_PROVIDER": object()},
    {"TESTING": False},
])
def test_photo_route_requires_trusted_test_configuration(synthetic, overrides):
    config, guard, provider = synthetic
    app = server.create_app({**config, **overrides})
    client = app.test_client()
    login = _login(client)
    response = _upload(client, login, budget="100000000", job_id="client-job")
    assert not login["analysis_configured"]
    assert (response.status_code, response.json["error"]["code"]) == (503, "analysis_configuration_missing")
    assert _entitlement(client)["analyses_remaining"] == 1
    assert not _requests(guard)
    provider.assert_not_called()


def test_insufficient_reservation_leaves_trial_available(synthetic):
    config, guard, provider = synthetic
    oversized = server.SyntheticPhotoBudget(guard, config["PHOTO_ANALYSIS_SYNTHETIC_BUDGET"].model, Usage(20_001, 12_000))
    client = server.create_app({**config, "PHOTO_ANALYSIS_SYNTHETIC_BUDGET": oversized}).test_client()
    response = _upload(client, _login(client), budget="999999999")
    assert (response.status_code, response.json["error"]["code"]) == (503, "budget_ceiling_exceeded")
    assert _entitlement(client)["analyses_remaining"] == 1
    provider.assert_not_called()
    assert not _requests(guard)
    restarted = server.create_app(config).test_client()
    assert _upload(restarted, _login(restarted)).status_code == 200
    assert _entitlement(restarted)["analyses_remaining"] == 0


def test_duplicate_is_bound_to_normalized_input_and_owner(synthetic, monkeypatch):
    config, guard, provider = synthetic
    config["PILOT_PLAN"] = "internal"
    readiness = Mock(wraps=server.is_analysis_configured)
    analysis = Mock(wraps=server.analizza_immagine)
    monkeypatch.setattr(server, "is_analysis_configured", readiness)
    monkeypatch.setattr(server, "analizza_immagine", analysis)
    client = server.create_app(config).test_client()
    login = _login(client)
    assert login["analysis_configured"]
    with sqlite3.connect(guard.path) as db:
        assert db.execute("SELECT COUNT(*) FROM budget_jobs").fetchone()[0] == 0
    first = _upload(client, login, budget="fake", job_id="first-client-id")
    assert first.status_code == 200 and first.json["archive"]["saved"]
    assert first.json["analysis"]["meta"]["real_ai_analysis"] is False
    assert readiness.call_args.kwargs["budget"] is analysis.call_args.kwargs["budget"]
    duplicate = _upload(client, login, filename="renamed.png", job_id="second-client-id")
    assert (duplicate.status_code, duplicate.json["error"]["code"]) == (503, "budget_subrequest_already_recorded")
    provider.assert_called_once()
    changed_input = _upload(client, login, context="Altro contesto sintetico", job_id="first-client-id")
    assert changed_input.status_code == 200
    other_owner = server.create_app({**config, "PILOT_OWNER_ID": "synthetic-other-owner"}).test_client()
    assert _upload(other_owner, _login(other_owner)).status_code == 200
    assert provider.call_count == 3
    assert len({job for job, _, state in _requests(guard) if state == "settled"}) == 3


def test_uncertain_receipt_survives_restart_and_does_not_spend_trial(synthetic):
    config, guard, provider = synthetic
    valid_response = provider.side_effect
    provider.side_effect = lambda **_payload: SimpleNamespace(model="synthetic-photo-model", usage=None)
    app = server.create_app(config)
    client = app.test_client()
    first = _upload(client, _login(client))
    assert (first.status_code, first.json["error"]["code"]) == (502, "budget_receipt_missing")
    assert _entitlement(client)["analyses_remaining"] == 1
    [(job, subrequest, state)] = _requests(guard)
    assert state == "uncertain"

    reopened = AIBudgetGuard(guard.path, rates=guard.rates, profile=guard.profile)
    config["PHOTO_ANALYSIS_SYNTHETIC_BUDGET"] = server.SyntheticPhotoBudget(
        reopened, config["PHOTO_ANALYSIS_SYNTHETIC_BUDGET"].model, Usage(20_000, 12_000),
    )
    provider.side_effect = valid_response
    restarted = server.create_app(config).test_client()
    duplicate = _upload(restarted, _login(restarted), job_id="different-client-id")
    assert (duplicate.status_code, duplicate.json["error"]["code"]) == (503, "budget_subrequest_already_recorded")
    assert _entitlement(restarted)["analyses_remaining"] == 1
    provider.assert_called_once()
    snapshot = reopened.snapshot(job)
    assert (snapshot.unresolved, snapshot.liability) == (1, 44_000)
    assert reopened.recover_for_reconciliation(subrequest).job_id == job
