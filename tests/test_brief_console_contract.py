"""
Plan 044 — brief console contract: the end-to-end operator chain that no
existing test covers (legacy import -> generate -> approve -> agent read),
plus endpoint-level rejection of forbidden persona keys in operator edits.

Import-legacy 404/200/409 semantics are already covered in
tests/test_persona_versions.py::test_import_legacy_endpoint; reserved
envelope keys in tests/test_agent_persona_brief.py — not duplicated here.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import main
from core.db import (
    db_session,
    get_persona_brief,
    list_persona_briefs,
)
from services.auth import reset_agent_quotas, set_agent_access_enabled

OP_TOKEN = "op_" + "c" * 36
AG_TOKEN = "ag_" + "d" * 36
LOCAL_HEADERS = {"X-Insta-Manager-Client": "local-ui"}

# Minimal but production-shaped persona profile — carries the sensitive keys
# the projection must strip (signature phrases, raw stats).
_PROFILE = {
    "style_summary": "Pisze krótko, z suchym humorem.",
    "tone_traits": ["suchy humor", "konkret"],
    "emoji_usage": "Rzadko, maksymalnie jedno emoji.",
    "sentence_style": "Krótkie zdania.",
    "signature_phrases": ["no i git gra"],
    "do": ["zaczynaj od konkretu"],
    "dont": ["bez ścian hashtagów"],
    "posts_analyzed": 42,
    "avg_caption_length": 650,
    "top_hashtags": ["#planszowki"],
}


@pytest.fixture(autouse=True)
def _clean_state():
    reset_agent_quotas()
    with db_session() as conn:
        conn.execute("DELETE FROM persona_briefs")
        conn.execute("DELETE FROM persona_versions")
        conn.execute("DELETE FROM security_audit_log")
    yield
    with db_session() as conn:
        conn.execute("DELETE FROM persona_briefs")
        conn.execute("DELETE FROM persona_versions")
        conn.execute("DELETE FROM security_audit_log")
    reset_agent_quotas()


@pytest.fixture
def public_mode(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)
    monkeypatch.setenv("AGENT_API_TOKEN", AG_TOKEN)
    set_agent_access_enabled(True)
    yield
    set_agent_access_enabled(True)


def _admin_client():
    admin = TestClient(main.app, base_url="https://testserver", headers=LOCAL_HEADERS)
    res = admin.post("/api/auth/login", json={"username": "operator", "password": OP_TOKEN})
    assert res.status_code == 200
    return admin


def _agent_client():
    return TestClient(main.app, headers={"Authorization": f"Bearer {AG_TOKEN}"})


def test_import_legacy_then_generate_approve_roundtrip(public_mode, monkeypatch):
    """The exact chain the operator console drives: import -> generate ->
    approve -> agent-visible brief, with consistent version signaling."""
    monkeypatch.setattr(
        main, "load_legacy_persona_file", lambda *a, **k: dict(_PROFILE)
    )
    admin = _admin_client()

    # 1. legacy import creates active v1
    res = admin.post("/api/persona/import-legacy")
    assert res.status_code == 200
    assert res.json()["version_no"] == 1

    # 2. generate now succeeds (would 409 without the active version)
    res = admin.post("/api/persona/briefs/generate")
    assert res.status_code == 200
    draft = res.json()
    assert draft["status"] == "draft"
    assert draft["persona_version_no"] == 1
    # signature phrase content must never appear in the projection
    assert "no i git gra" not in str(draft["brief"])

    # 3. approve without edits
    res = admin.post(f"/api/persona/briefs/{draft['id']}/approve")
    assert res.status_code == 200
    assert res.json()["status"] == "approved"

    # 4. agent read: exists with matching version, not stale
    agent_res = _agent_client().get("/api/persona/agent-brief")
    assert agent_res.status_code == 200
    body = agent_res.json()
    assert body["exists"] is True
    assert body["persona_version_no"] == 1
    assert body["stale"] is False
    assert not any(k.startswith("_") for k in body)


def test_approve_with_forbidden_persona_key_422(public_mode, monkeypatch):
    """Operator edits containing persona-internal keys (not just reserved
    envelope keys) are rejected with 422 and the draft stays a draft."""
    monkeypatch.setattr(
        main, "load_legacy_persona_file", lambda *a, **k: dict(_PROFILE)
    )
    admin = _admin_client()
    assert admin.post("/api/persona/import-legacy").status_code == 200
    draft = admin.post("/api/persona/briefs/generate").json()

    edited = dict(draft["brief"])
    edited["signature_phrases"] = ["no i git gra"]
    res = admin.post(f"/api/persona/briefs/{draft['id']}/approve", json={"brief": edited})
    assert res.status_code == 422

    row = get_persona_brief(draft["id"])
    assert row is not None
    assert row.status == "draft"
    assert all(b.status == "draft" for b in list_persona_briefs())
