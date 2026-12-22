"""
Plan 029 — versioned persona storage: immutable persona_versions rows,
DB-first load_persona, admin-only version endpoints, legacy file import.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import main
from core.db import (
    activate_persona_version,
    create_persona_version,
    db_session,
    get_active_persona_version,
    get_persona_version,
    list_persona_versions,
    persona_version_count,
    rollback_persona_to,
)
from services.auth import set_agent_access_enabled
from services.persona import PersonaService, load_persona

OP_TOKEN = "op_" + "a" * 36
AG_TOKEN = "ag_" + "b" * 36
LOCAL_HEADERS = {"X-Insta-Manager-Client": "local-ui"}

_PROFILE_A = {"style_summary": "Krótko i konkretnie.", "tone_traits": ["suchy humor"]}
_PROFILE_B = {"style_summary": "Dłużej i z dygresjami.", "tone_traits": ["entuzjazm"]}


@pytest.fixture(autouse=True)
def _clean_persona_versions():
    "persona_versions lives in the shared throwaway test DB — keep it empty per test."
    with db_session() as conn:
        conn.execute("DELETE FROM persona_versions")
    yield
    with db_session() as conn:
        conn.execute("DELETE FROM persona_versions")


def _media():
    return [
        {
            "caption": "Właśnie zagraliśmy po raz trzeci. Tempo jest świetne.",
            "like_count": 10,
            "comments_count": 2,
        }
    ]


# ---------- DB helpers ----------


def test_create_get_list_versions():
    v1 = create_persona_version(_PROFILE_A, source_type="import", status="active")
    v2 = create_persona_version(_PROFILE_B, source_type="refresh", status="candidate")

    assert v1.version_no == 1 and v2.version_no == 2
    assert get_persona_version(1).profile == _PROFILE_A
    assert get_persona_version(2).profile == _PROFILE_B
    assert [v.version_no for v in list_persona_versions()] == [2, 1]
    assert persona_version_count() == 2


def test_activate_supersedes_previous_active():
    v1 = create_persona_version(_PROFILE_A, source_type="import", status="active")
    v2 = create_persona_version(_PROFILE_B, source_type="refresh", status="candidate")

    activated = activate_persona_version(v2.version_no)

    assert activated.status == "active"
    assert get_persona_version(v1.version_no).status == "superseded"
    assert get_active_persona_version().version_no == v2.version_no


def test_rollback_creates_new_version_and_preserves_history():
    v1 = create_persona_version(_PROFILE_A, source_type="import", status="active")
    v2 = create_persona_version(_PROFILE_B, source_type="refresh")
    activate_persona_version(v2.version_no)

    rolled = rollback_persona_to(v1.version_no, created_by="admin", note="wracamy do v1")

    assert rolled.version_no == 3
    assert rolled.source_type == "rollback"
    assert rolled.parent_version_no == v1.version_no
    assert rolled.profile == _PROFILE_A
    assert rolled.status == "active"
    # history untouched: v1/v2 rows keep their profiles and statuses
    assert get_persona_version(v1.version_no).status == "superseded"
    assert get_persona_version(v2.version_no).status == "superseded"
    assert get_persona_version(v1.version_no).profile == _PROFILE_A


def test_rejected_version_cannot_be_activated():
    v1 = create_persona_version(_PROFILE_A, source_type="import", status="active")
    v2 = create_persona_version(_PROFILE_B, source_type="refresh", status="candidate")
    with db_session() as conn:
        conn.execute(
            "UPDATE persona_versions SET status = 'rejected' WHERE version_no = ?",
            (v2.version_no,),
        )

    with pytest.raises(ValueError, match="rejected"):
        activate_persona_version(v2.version_no)
    with pytest.raises(ValueError, match="rejected"):
        rollback_persona_to(v2.version_no)
    # active version untouched by the failed attempts
    assert get_active_persona_version().version_no == v1.version_no


def test_missing_version_returns_none():
    assert get_persona_version(999) is None
    assert activate_persona_version(999) is None
    assert rollback_persona_to(999) is None


# ---------- load_persona ----------


def test_load_persona_prefers_db_and_injects_provenance(tmp_path):
    create_persona_version(_PROFILE_A, source_type="import", status="active")

    loaded = load_persona(tmp_path / "nonexistent.json")

    assert loaded["style_summary"] == _PROFILE_A["style_summary"]
    assert loaded["persona_version"] == 1
    assert loaded["persona_version_sha"]


def test_load_persona_falls_back_to_file(tmp_path):
    persona_file = tmp_path / "persona.json"
    persona_file.write_text('{"style_summary": "z pliku"}', encoding="utf-8")

    loaded = load_persona(persona_file)

    assert loaded == {"style_summary": "z pliku"}
    assert "persona_version" not in loaded


# ---------- refresh() integration ----------


@pytest.mark.asyncio
async def test_refresh_creates_candidate_without_activation(tmp_path):
    svc = PersonaService(llm=None, path=tmp_path / "persona.json")

    profile = await svc.refresh(publisher=None, media=_media())

    assert profile["candidate_version"] == 1
    assert profile["activated"] is False
    assert "persona_version" not in profile
    assert get_active_persona_version() is None
    candidate = get_persona_version(1)
    assert candidate is not None and candidate.status == "candidate"
    assert candidate.source_type == "refresh"
    assert not (tmp_path / "persona.json").exists()


@pytest.mark.asyncio
async def test_second_refresh_creates_second_candidate(tmp_path):
    svc = PersonaService(llm=None, path=tmp_path / "persona.json")
    await svc.refresh(publisher=None, media=_media())
    await svc.refresh(publisher=None, media=_media())

    versions = list_persona_versions()
    assert [v.version_no for v in versions] == [2, 1]
    assert versions[0].status == "candidate"
    assert versions[1].status == "candidate"


# ---------- API endpoints ----------


def test_persona_version_endpoints_local_admin():
    create_persona_version(_PROFILE_A, source_type="import", status="active")
    create_persona_version(_PROFILE_B, source_type="refresh", status="candidate")

    client = TestClient(main.app, headers=LOCAL_HEADERS)

    res = client.get("/api/persona/versions")
    assert res.status_code == 200
    versions = res.json()["versions"]
    assert [v["version_no"] for v in versions] == [2, 1]
    assert "profile" not in versions[0]

    res = client.get("/api/persona/versions/1")
    assert res.status_code == 200
    assert res.json()["profile"]["style_summary"] == _PROFILE_A["style_summary"]

    res = client.get("/api/persona/versions/999")
    assert res.status_code == 404

    res = client.post("/api/persona/versions/2/activate")
    assert res.status_code == 200
    assert res.json()["status"] == "active"
    assert get_persona_version(1).status == "superseded"

    res = client.post("/api/persona/versions/1/rollback")
    assert res.status_code == 200
    body = res.json()
    assert body["version_no"] == 3
    assert body["rolled_back_from"] == 1
    assert get_active_persona_version().version_no == 3


def test_persona_version_endpoints_public_mode_authz(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)
    monkeypatch.setenv("AGENT_API_TOKEN", AG_TOKEN)
    set_agent_access_enabled(True)
    create_persona_version(_PROFILE_A, source_type="import", status="active")

    anon = TestClient(main.app)
    assert anon.get("/api/persona/versions").status_code == 401
    assert anon.post("/api/persona/import-legacy").status_code == 401

    agent = TestClient(main.app)
    agent_hdr = {"Authorization": f"Bearer {AG_TOKEN}"}
    assert agent.get("/api/persona/versions", headers=agent_hdr).status_code == 403
    assert agent.get("/api/persona/versions/1", headers=agent_hdr).status_code == 403
    assert agent.post("/api/persona/versions/1/activate", headers=agent_hdr).status_code == 403
    assert agent.post("/api/persona/versions/1/rollback", headers=agent_hdr).status_code == 403
    assert agent.post("/api/persona/import-legacy", headers=agent_hdr).status_code == 403

    admin = TestClient(main.app, base_url="https://testserver")
    login = admin.post("/api/auth/login", json={"username": "operator", "password": OP_TOKEN})
    assert login.status_code == 200
    assert admin.get("/api/persona/versions").status_code == 200
    assert admin.get("/api/persona/versions/1").status_code == 200

    try:
        set_agent_access_enabled(False)
        assert agent.get("/api/persona/versions", headers=agent_hdr).status_code == 401
    finally:
        set_agent_access_enabled(True)


def test_import_legacy_endpoint(monkeypatch):
    client = TestClient(main.app, headers=LOCAL_HEADERS)

    # no file -> 404
    monkeypatch.setattr(main, "load_legacy_persona_file", lambda *a, **k: None)
    res = client.post("/api/persona/import-legacy")
    assert res.status_code == 404

    # file present -> v1 active
    monkeypatch.setattr(
        main, "load_legacy_persona_file", lambda *a, **k: dict(_PROFILE_A)
    )
    res = client.post("/api/persona/import-legacy")
    assert res.status_code == 200
    body = res.json()
    assert body["version_no"] == 1
    assert body["status"] == "active"
    assert get_persona_version(1).source_type == "import"

    # second call -> 409
    res = client.post("/api/persona/import-legacy")
    assert res.status_code == 409
