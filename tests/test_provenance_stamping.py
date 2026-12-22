"""Plan 041 — generation provenance stamping (persona version + copy engine)."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

import main
from core.db import create_persona_version, db_session, init_db
from main import app
from services.auth import reset_agent_quotas, set_agent_access_enabled


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}
AGENT_TOKEN = "ag_provenance_" + "c" * 40


@pytest.fixture
def client():
    client = TestClient(app, headers=LOCAL_CLIENT_HEADERS)
    try:
        yield client
    finally:
        client.close()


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


@pytest.fixture(autouse=True)
def clean_persona_versions():
    with db_session() as conn:
        conn.execute("DELETE FROM persona_versions")
    yield
    with db_session() as conn:
        conn.execute("DELETE FROM persona_versions")


def _create_card(client, title="Provenance test card"):
    res = client.post("/api/kanban", json={"title": title, "status": "ideas"})
    assert res.status_code == 200
    return res.json()


def test_new_db_and_legacy_posts_table_have_provenance_columns(tmp_path):
    new_db = tmp_path / "new.db"
    init_db(new_db)
    with sqlite3.connect(new_db) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(posts)").fetchall()}
    assert "persona_version" in cols
    assert "copy_engine" in cols

    legacy_db = tmp_path / "legacy.db"
    with sqlite3.connect(legacy_db) as conn:
        conn.execute(
            """
            CREATE TABLE posts (
                id TEXT PRIMARY KEY,
                kanban_card_id TEXT NOT NULL,
                platform TEXT NOT NULL DEFAULT 'instagram',
                caption TEXT,
                generated_caption TEXT,
                hook_type TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
    init_db(legacy_db)
    with sqlite3.connect(legacy_db) as conn:
        migrated_cols = {row[1] for row in conn.execute("PRAGMA table_info(posts)").fetchall()}
    assert "persona_version" in migrated_cols
    assert "copy_engine" in migrated_cols


def test_put_post_persists_and_returns_provenance(client):
    card = _create_card(client)
    post_id = card["post"]["id"]
    try:
        res = client.put(
            f"/api/posts/{post_id}",
            json={"persona_version": 7, "copy_engine": "template-fallback"},
        )
        assert res.status_code == 200
        assert res.json()["persona_version"] == 7
        assert res.json()["copy_engine"] == "template-fallback"

        fetched = client.get(f"/api/posts/{post_id}")
        assert fetched.status_code == 200
        assert fetched.json()["persona_version"] == 7
        assert fetched.json()["copy_engine"] == "template-fallback"
    finally:
        client.delete(f"/api/kanban/{card['id']}")


def test_compose_returns_non_sensitive_provenance(client):
    version = create_persona_version(
        {"style_summary": "rzeczowy, osobisty styl"},
        source_type="import",
        status="active",
    )
    res = client.post(
        "/api/copy/compose",
        json={
            "notes": "W piątej rundzie brakło mi jednego tytanu, a potwór wszedł w korytarz.",
            "hook_variant": "situational",
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["persona_version"] == version.version_no
    assert body["copy_engine"] == body["engine"] == main.llm_copywriter.provider_name
    assert "persona_version_sha" not in body
    assert "persona" not in body


def test_agent_normal_and_privileged_post_write_boundaries_unchanged(agent_client):
    card = _create_card(agent_client, "Agent provenance boundary")
    post_id = card["post"]["id"]
    try:
        normal = agent_client.put(
            f"/api/posts/{post_id}",
            json={
                "caption": "Roboczy opis agenta. #planszowki",
                "base_caption_version": agent_client.get(f"/api/posts/{post_id}").json()["caption_version"],
            },
        )
        assert normal.status_code == 200
        assert normal.json()["caption"] == "Roboczy opis agenta. #planszowki"

        privileged = agent_client.put(
            f"/api/posts/{post_id}",
            json={"is_approved": True},
        )
        assert privileged.status_code == 403
    finally:
        # Agents cannot delete cards; use an admin-scoped local client for cleanup.
        with TestClient(app, headers=LOCAL_CLIENT_HEADERS) as admin:
            admin.delete(f"/api/kanban/{card['id']}")


def test_provenance_update_is_captured_in_post_audit_log(client):
    card = _create_card(client, "Audit provenance card")
    post_id = card["post"]["id"]
    try:
        res = client.put(
            f"/api/posts/{post_id}",
            json={"persona_version": 3, "copy_engine": "openrouter"},
        )
        assert res.status_code == 200

        audit = client.get(f"/api/posts/{post_id}/audit-log")
        assert audit.status_code == 200
        updates = [e for e in audit.json()["events"] if e["action"] == "post_updated"]
        assert updates, "expected a post_updated audit event"
        event = updates[0]
        assert "persona_version" in event["changed_fields"]
        assert "copy_engine" in event["changed_fields"]
        assert event["before_state"]["persona_version"] is None
        assert event["before_state"]["copy_engine"] is None
        assert event["after_state"]["persona_version"] == 3
        assert event["after_state"]["copy_engine"] == "openrouter"
    finally:
        client.delete(f"/api/kanban/{card['id']}")
