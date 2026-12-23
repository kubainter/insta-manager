"""Plan 063: copy endpoints must validate notes BEFORE consuming LLM quota.

A request rejected by deterministic `CopyEngine.validate_notes` never reaches an
LLM provider, so it must not spend an agent LLM quota slot. Quota telemetry is
read from `GET /api/auth/me` (`quotas.llm.used`). The quota limiter is a
module-level in-memory counter shared across the whole test process, so every
assertion uses the before/after delta of `used` rather than assuming zero.
"""

import pytest
from fastapi.testclient import TestClient

import main
from contracts.llm_copywriter import HookGenerationResult
from main import app
from services.auth import reset_agent_quotas, set_agent_access_enabled

AGENT_TOKEN = "ag_test_" + "c" * 40

BANNED_PHRASE = "nutką nostalgii"
BANNED_NOTES = (
    "Ta partia miała w sobie nutką nostalgii, bo pierwszy raz od lat "
    "usiedliśmy przy stole w pełnym składzie."
)
SHORT_NOTES = "za mało słów"
VALID_NOTES = (
    "W piątej rundzie brakło mi jednego tytanu na ocean, a potwór wszedł w korytarz."
)


@pytest.fixture
def agent_client(monkeypatch):
    monkeypatch.setenv("AGENT_API_TOKEN", AGENT_TOKEN)
    set_agent_access_enabled(True)
    reset_agent_quotas()
    client = TestClient(app, headers={"Authorization": f"Bearer {AGENT_TOKEN}"})
    try:
        yield client
    finally:
        client.close()
        reset_agent_quotas()


def _llm_used(client) -> int:
    res = client.get("/api/auth/me")
    assert res.status_code == 200
    quotas = res.json()["quotas"]
    assert quotas is not None, "agent /api/auth/me must expose quotas"
    return quotas["llm"]["used"]


def test_hooks_rejects_blacklisted_notes_without_consuming_quota(agent_client):
    before = _llm_used(agent_client)

    res = agent_client.post("/api/copy/hooks", json={"notes": BANNED_NOTES})

    assert res.status_code == 400
    detail = res.json()["detail"]
    assert BANNED_PHRASE in detail
    assert "banał" in detail
    assert _llm_used(agent_client) == before


def test_hooks_rejects_short_notes_without_consuming_quota(agent_client):
    before = _llm_used(agent_client)

    res = agent_client.post("/api/copy/hooks", json={"notes": SHORT_NOTES})

    assert res.status_code == 400
    assert "5 słów" in res.json()["detail"]
    assert _llm_used(agent_client) == before


def test_hooks_with_valid_notes_consumes_exactly_one_slot(agent_client, monkeypatch):
    async def fake_generate_hooks(request):
        return HookGenerationResult(
            hooks={"situational": "Piąta runda, jeden tytan za mało."},
            slop_score=0.0,
            flagged_phrases=[],
        )

    monkeypatch.setattr(main.llm_copywriter, "generate_hooks", fake_generate_hooks)

    before = _llm_used(agent_client)

    res = agent_client.post("/api/copy/hooks", json={"notes": VALID_NOTES})

    assert res.status_code == 200
    assert res.json()["hooks"]["situational"] == "Piąta runda, jeden tytan za mało."
    assert _llm_used(agent_client) == before + 1


def test_compose_rejects_blacklisted_notes_without_consuming_quota(agent_client):
    before = _llm_used(agent_client)

    res = agent_client.post(
        "/api/copy/compose",
        json={
            "notes": BANNED_NOTES,
            "hook_variant": "situational",
            "hook_text": "Piąta runda, jeden tytan za mało.",
        },
    )

    assert res.status_code == 400
    assert BANNED_PHRASE in res.json()["detail"]
    assert _llm_used(agent_client) == before
