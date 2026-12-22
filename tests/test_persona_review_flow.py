"""Plan 032 — candidate-only persona refresh and operator review flow."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import main
import services.persona as persona_module
from core.db import (
    create_persona_suggestion,
    create_persona_version,
    db_session,
    get_active_persona_version,
    get_persona_version,
)
from core.models import PersonaSuggestion
from services.auth import set_agent_access_enabled
from services.persona import PersonaService

LOCAL_HEADERS = {"X-Insta-Manager-Client": "local-ui"}
OP_TOKEN = "op_" + "c" * 36
AG_TOKEN = "ag_" + "d" * 36


@pytest.fixture(autouse=True)
def _clean_persona_review_state():
    with db_session() as conn:
        conn.execute("DELETE FROM persona_suggestions")
        conn.execute("DELETE FROM persona_versions")
        conn.execute("DELETE FROM security_audit_log")
    yield
    with db_session() as conn:
        conn.execute("DELETE FROM persona_suggestions")
        conn.execute("DELETE FROM persona_versions")
        conn.execute("DELETE FROM security_audit_log")


def _profile(label: str):
    return {
        "style_summary": f"Styl {label}: rzeczowy i osobisty.",
        "tone_traits": ["konkretny", label],
        "emoji_usage": "Emoji oszczędnie.",
        "sentence_style": "Krótkie i średnie zdania.",
        "do": ["Pisz o konkretach z partii"],
        "dont": ["Unikaj marketingowego napompowania"],
    }


def _media():
    return [
        {
            "id": "m1",
            "caption": "Właśnie zagraliśmy po raz trzeci. Tempo jest świetne.",
            "like_count": 10,
            "comments_count": 2,
        }
    ]


@pytest.mark.asyncio
async def test_refresh_creates_candidate_not_active(tmp_path):
    active_before = create_persona_version(
        _profile("aktywny"), source_type="import", created_by="admin", status="active"
    )
    svc = PersonaService(llm=None, path=tmp_path / "persona.json")

    profile = await svc.refresh(publisher=None, media=_media())

    assert profile["candidate_version"] == active_before.version_no + 1
    assert profile["activated"] is False
    assert "persona_version" not in profile
    assert not (tmp_path / "persona.json").exists()

    active_after = get_active_persona_version()
    assert active_after is not None
    assert active_after.version_no == active_before.version_no
    candidate = get_persona_version(profile["candidate_version"])
    assert candidate is not None
    assert candidate.status == "candidate"
    assert candidate.source_type == "refresh"
    assert "candidate_version" not in candidate.profile
    assert "activated" not in candidate.profile


def test_activate_candidate_flow(tmp_path, monkeypatch):
    monkeypatch.setattr(persona_module, "PERSONA_PATH", tmp_path / "persona.json")
    first = create_persona_version(
        _profile("v1"), source_type="import", created_by="admin", status="active"
    )
    candidate = create_persona_version(
        _profile("v2"), source_type="refresh", created_by="admin", status="candidate"
    )
    client = TestClient(main.app, headers=LOCAL_HEADERS)

    res = client.post(f"/api/persona/versions/{candidate.version_no}/activate")

    assert res.status_code == 200
    assert res.json() == {"version_no": candidate.version_no, "status": "active"}
    assert get_persona_version(first.version_no).status == "superseded"
    assert get_active_persona_version().version_no == candidate.version_no
    mirror = tmp_path / "persona.json"
    assert mirror.exists()
    assert json.loads(mirror.read_text(encoding="utf-8"))["style_summary"] == candidate.profile["style_summary"]


def test_reject_candidate():
    active = create_persona_version(
        _profile("aktywny"), source_type="import", created_by="admin", status="active"
    )
    candidate = create_persona_version(
        _profile("kandydat"), source_type="refresh", created_by="admin", status="candidate"
    )
    client = TestClient(main.app, headers=LOCAL_HEADERS)

    res = client.post(f"/api/persona/versions/{candidate.version_no}/reject")

    assert res.status_code == 200
    assert res.json() == {"version_no": candidate.version_no, "status": "rejected"}
    assert get_persona_version(candidate.version_no).status == "rejected"
    assert client.post(f"/api/persona/versions/{candidate.version_no}/activate").status_code == 409
    assert client.post(f"/api/persona/versions/{active.version_no}/reject").status_code == 409
    assert client.post(f"/api/persona/versions/{candidate.version_no}/reject").status_code == 409


def test_suggestion_accept_still_activates_immediately(tmp_path, monkeypatch):
    monkeypatch.setattr(persona_module, "PERSONA_PATH", tmp_path / "persona.json")
    active = create_persona_version(
        _profile("aktywny"), source_type="import", created_by="admin", status="active"
    )
    suggestion = create_persona_suggestion(PersonaSuggestion(
        base_version_no=active.version_no,
        patch={"operations": [{"op": "append_item", "field": "tone_traits", "value": "bardziej konwersacyjny"}]},
        rationale="Operator coraz częściej pisze swobodniej i mniej formalnie.",
        evidence=[{"note": "obserwacja redakcyjna"}],
        payload_hash="plan032-accept",
    ))
    client = TestClient(main.app, headers=LOCAL_HEADERS)

    res = client.post(f"/api/persona/suggestions/{suggestion.id}/accept")

    assert res.status_code == 200
    assert res.json()["status"] == "accepted"
    new_active = get_active_persona_version()
    assert new_active is not None
    assert new_active.version_no == active.version_no + 1
    assert new_active.source_type == "suggestion"
    assert "bardziej konwersacyjny" in new_active.profile["tone_traits"]
    mirror = json.loads((tmp_path / "persona.json").read_text(encoding="utf-8"))
    assert "bardziej konwersacyjny" in mirror["tone_traits"]


def test_reject_endpoint_public_mode_authz(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)
    monkeypatch.setenv("AGENT_API_TOKEN", AG_TOKEN)
    set_agent_access_enabled(True)
    candidate = create_persona_version(
        _profile("kandydat"), source_type="refresh", created_by="admin", status="candidate"
    )

    anon = TestClient(main.app)
    assert anon.post(f"/api/persona/versions/{candidate.version_no}/reject").status_code == 401

    agent = TestClient(main.app)
    agent_headers = {"Authorization": f"Bearer {AG_TOKEN}"}
    assert agent.post(
        f"/api/persona/versions/{candidate.version_no}/reject", headers=agent_headers
    ).status_code == 403
