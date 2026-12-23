"""Plan 054 — optimistic locking for collaborative caption writes."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from core.db import init_db
from main import app


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


@pytest.fixture
def client():
    client = TestClient(app, headers=LOCAL_CLIENT_HEADERS)
    try:
        yield client
    finally:
        client.close()


def _create_card(client, title="Caption version test card"):
    res = client.post("/api/kanban", json={"title": title, "status": "ideas"})
    assert res.status_code == 200
    return res.json()


def _current_post(client, post_id):
    res = client.get(f"/api/posts/{post_id}")
    assert res.status_code == 200
    return res.json()


def _base_version(client, post_id):
    return _current_post(client, post_id)["caption_version"]


def test_caption_version_column_exists_in_fresh_and_migrated_dbs(tmp_path):
    new_db = tmp_path / "new.db"
    init_db(new_db)
    with sqlite3.connect(new_db) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(posts)").fetchall()}
    assert "caption_version" in cols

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
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
    init_db(legacy_db)
    with sqlite3.connect(legacy_db) as conn:
        migrated_cols = {row[1] for row in conn.execute("PRAGMA table_info(posts)").fetchall()}
    assert "caption_version" in migrated_cols


def test_text_update_requires_base_caption_version(client):
    card = _create_card(client)
    post_id = card["post"]["id"]
    try:
        res = client.put(f"/api/posts/{post_id}", json={"caption": "Niebezpieczny zapis"})
        assert res.status_code == 409
        detail = res.json()["detail"]
        assert detail["code"] == "caption_base_version_required"
        assert detail["current_caption_version"] == 0
        assert _current_post(client, post_id)["caption"] is None
    finally:
        client.delete(f"/api/kanban/{card['id']}")


def test_versioned_text_update_succeeds_and_increments_version(client):
    card = _create_card(client)
    post_id = card["post"]["id"]
    try:
        base = _base_version(client, post_id)
        res = client.put(
            f"/api/posts/{post_id}",
            json={"caption": "Wersjonowany opis", "base_caption_version": base},
        )
        assert res.status_code == 200
        assert res.json()["caption"] == "Wersjonowany opis"
        assert res.json()["caption_version"] == base + 1
        assert _current_post(client, post_id)["caption_version"] == base + 1
    finally:
        client.delete(f"/api/kanban/{card['id']}")


def test_stale_caption_version_conflict_does_not_overwrite(client):
    card = _create_card(client)
    post_id = card["post"]["id"]
    try:
        base = _base_version(client, post_id)
        first = client.put(
            f"/api/posts/{post_id}",
            json={"caption": "Wersja A", "base_caption_version": base},
        )
        assert first.status_code == 200
        second_base = first.json()["caption_version"]
        second = client.put(
            f"/api/posts/{post_id}",
            json={"caption": "Wersja B", "base_caption_version": second_base},
        )
        assert second.status_code == 200

        stale = client.put(
            f"/api/posts/{post_id}",
            json={"caption": "Nadpisanie ze starej wersji", "base_caption_version": base},
        )
        assert stale.status_code == 409
        detail = stale.json()["detail"]
        assert detail["code"] == "caption_version_conflict"
        assert detail["current_caption"] == "Wersja B"
        assert detail["current_caption_version"] == second.json()["caption_version"]
        assert _current_post(client, post_id)["caption"] == "Wersja B"
    finally:
        client.delete(f"/api/kanban/{card['id']}")


def test_non_text_update_without_version_still_succeeds(client):
    card = _create_card(client)
    post_id = card["post"]["id"]
    try:
        before_version = _base_version(client, post_id)
        res = client.put(f"/api/posts/{post_id}", json={"operator_note": "Notatka operacyjna"})
        assert res.status_code == 200
        assert res.json()["caption_version"] == before_version
        assert _current_post(client, post_id)["caption_version"] == before_version
    finally:
        client.delete(f"/api/kanban/{card['id']}")


def test_same_value_text_write_does_not_increment_version(client):
    card = _create_card(client)
    post_id = card["post"]["id"]
    try:
        base = _base_version(client, post_id)
        first = client.put(
            f"/api/posts/{post_id}",
            json={"caption": "Ta sama treść", "base_caption_version": base},
        )
        assert first.status_code == 200
        version = first.json()["caption_version"]
        duplicate = client.put(
            f"/api/posts/{post_id}",
            json={"caption": "Ta sama treść", "base_caption_version": version},
        )
        assert duplicate.status_code == 200
        assert duplicate.json()["caption_version"] == version
    finally:
        client.delete(f"/api/kanban/{card['id']}")


def test_threads_caption_requires_base_version_and_reports_conflict(client):
    """Plan 059: the manually edited Threads variant rides the same lock."""
    card = _create_card(client, title="Threads variant version test card")
    post_id = card["post"]["id"]
    try:
        base = _base_version(client, post_id)
        missing = client.put(
            f"/api/posts/{post_id}",
            json={"threads_caption": "Ręczny wariant Threads"},
        )
        assert missing.status_code == 409
        assert missing.json()["detail"]["code"] == "caption_base_version_required"
        assert _current_post(client, post_id)["threads_caption"] is None

        first = client.put(
            f"/api/posts/{post_id}",
            json={"threads_caption": "Ręczny wariant Threads", "base_caption_version": base},
        )
        assert first.status_code == 200
        assert first.json()["threads_caption"] == "Ręczny wariant Threads"
        assert first.json()["caption_version"] == base + 1

        second = client.put(
            f"/api/posts/{post_id}",
            json={
                "threads_caption": "Wariant z drugiej sesji",
                "base_caption_version": first.json()["caption_version"],
            },
        )
        assert second.status_code == 200
        second_version = second.json()["caption_version"]
        assert second_version == base + 2

        stale = client.put(
            f"/api/posts/{post_id}",
            json={"threads_caption": "Nieaktualny wariant", "base_caption_version": base},
        )
        assert stale.status_code == 409
        conflict = stale.json()["detail"]
        assert conflict["code"] == "caption_version_conflict"
        assert conflict["current_threads_caption"] == "Wariant z drugiej sesji"
        assert conflict["current_caption_version"] == second_version
        assert _current_post(client, post_id)["threads_caption"] == "Wariant z drugiej sesji"
    finally:
        client.delete(f"/api/kanban/{card['id']}")


def test_conflict_audit_preserves_previous_caption(client):
    card = _create_card(client)
    post_id = card["post"]["id"]
    try:
        base = _base_version(client, post_id)
        first = client.put(
            f"/api/posts/{post_id}",
            json={"caption": "Wersja A", "base_caption_version": base},
        )
        assert first.status_code == 200
        second = client.put(
            f"/api/posts/{post_id}",
            json={"caption": "Wersja B", "base_caption_version": first.json()["caption_version"]},
        )
        assert second.status_code == 200
        stale = client.put(
            f"/api/posts/{post_id}",
            json={"caption": "Konfliktowa wersja", "base_caption_version": base},
        )
        assert stale.status_code == 409

        audit = client.get(f"/api/posts/{post_id}/audit-log")
        assert audit.status_code == 200
        events = audit.json()["events"]
        successful = [
            event for event in events
            if event["action"] == "post_updated" and event["after_state"].get("caption") == "Wersja B"
        ]
        assert successful
        assert successful[0]["before_state"]["caption"] == "Wersja A"
        assert successful[0]["after_state"]["caption"] == "Wersja B"
        assert not any(
            event["action"] == "post_updated" and event["after_state"].get("caption") == "Konfliktowa wersja"
            for event in events
        )
    finally:
        client.delete(f"/api/kanban/{card['id']}")
