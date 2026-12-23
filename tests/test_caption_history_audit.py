"""Plan 069: caption version history — audit snapshots carry caption_version.

The UI's "Historia wersji captionu" section is derived entirely from
``post_audit_log`` snapshots, so these tests pin the backend contract it
relies on:

- ``AUDIT_TRACKED_FIELDS`` includes ``caption_version`` so new audit events
  expose the optimistic-lock version in ``before_state``/``after_state``;
- real caption / Threads edits increment the version and record a
  before/after diff;
- unchanged caption PUTs do not bump the version (plan 054 behaviour);
- ``GET /api/posts/{id}/audit-log?limit=100`` honours the requested limit.
"""
import pytest
from fastapi.testclient import TestClient

from main import app


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


@pytest.fixture
def client():
    return TestClient(app, headers=LOCAL_CLIENT_HEADERS)


def _create_post(client, draft_notes="Notatki robocze do historii captionu."):
    """Card + auto-created post; post id read back from the board."""
    res = client.post("/api/kanban", json={
        "title": "Plan069 caption history test",
        "status": "ideas",
        "draft_notes": draft_notes,
    })
    assert res.status_code == 200
    card_id = res.json()["id"]

    board = client.get("/api/kanban").json()
    matching = [c for c in board["columns"]["ideas"] if c["id"] == card_id]
    assert len(matching) == 1
    return card_id, matching[0]["post"]["id"]


def _current_post(client, post_id):
    res = client.get(f"/api/posts/{post_id}")
    assert res.status_code == 200
    return res.json()


def _put_caption(client, post_id, **fields):
    if "base_caption_version" not in fields:
        fields["base_caption_version"] = _current_post(client, post_id)["caption_version"]
    return client.put(f"/api/posts/{post_id}", json=fields)


def _newest_post_updated(client, post_id):
    res = client.get(f"/api/posts/{post_id}/audit-log")
    assert res.status_code == 200
    events = res.json()["events"]
    updated = [event for event in events if event["action"] == "post_updated"]
    assert updated, "expected at least one post_updated audit event"
    return updated[0]


def test_caption_version_is_recorded_in_audit_snapshots(client):
    card_id, post_id = _create_post(client)
    try:
        assert _current_post(client, post_id)["caption_version"] == 0

        first = _put_caption(client, post_id, caption="Pierwsza wersja captionu.")
        assert first.status_code == 200
        assert first.json()["caption_version"] == 1

        newest = _newest_post_updated(client, post_id)
        assert newest["after_state"]["caption_version"] == 1
        assert newest["before_state"]["caption_version"] == 0
        assert newest["after_state"]["caption"] == "Pierwsza wersja captionu."
        assert newest["before_state"]["caption"] is None
    finally:
        client.delete(f"/api/kanban/{card_id}")


def test_second_caption_edit_records_previous_and_new_version(client):
    card_id, post_id = _create_post(client)
    try:
        first = _put_caption(client, post_id, caption="Wersja pierwsza.")
        assert first.status_code == 200

        second = _put_caption(client, post_id, caption="Wersja druga.")
        assert second.status_code == 200
        assert second.json()["caption_version"] == 2

        newest = _newest_post_updated(client, post_id)
        assert newest["before_state"]["caption_version"] == 1
        assert newest["after_state"]["caption_version"] == 2
        assert newest["before_state"]["caption"] == "Wersja pierwsza."
        assert newest["after_state"]["caption"] == "Wersja druga."
    finally:
        client.delete(f"/api/kanban/{card_id}")


def test_threads_caption_edit_records_diff_and_increments_version(client):
    card_id, post_id = _create_post(client)
    try:
        base = _put_caption(client, post_id, caption="Opis bazowy.")
        assert base.status_code == 200
        assert base.json()["caption_version"] == 1

        threads = _put_caption(client, post_id, threads_caption="Wariant Threads pierwszy.")
        assert threads.status_code == 200
        # threads_caption is in CAPTION_TEXT_FIELDS — a real change bumps the version.
        assert threads.json()["caption_version"] == 2

        newest = _newest_post_updated(client, post_id)
        assert newest["before_state"]["threads_caption"] is None
        assert newest["after_state"]["threads_caption"] == "Wariant Threads pierwszy."
        assert newest["before_state"]["caption_version"] == 1
        assert newest["after_state"]["caption_version"] == 2
    finally:
        client.delete(f"/api/kanban/{card_id}")


def test_unchanged_caption_put_does_not_increment_version(client):
    card_id, post_id = _create_post(client)
    try:
        first = _put_caption(client, post_id, caption="Bez zmian.")
        assert first.status_code == 200
        assert first.json()["caption_version"] == 1

        same = _put_caption(client, post_id, caption="Bez zmian.")
        assert same.status_code == 200
        assert same.json()["caption_version"] == 1
        assert _current_post(client, post_id)["caption_version"] == 1
    finally:
        client.delete(f"/api/kanban/{card_id}")


def test_audit_log_limit_honours_100_and_includes_created_events(client):
    card_id, post_id = _create_post(client)
    try:
        for index in range(3):
            res = _put_caption(client, post_id, caption=f"Wersja {index}.")
            assert res.status_code == 200

        res = client.get(f"/api/posts/{post_id}/audit-log?limit=100")
        assert res.status_code == 200
        data = res.json()
        events = data["events"]
        assert data["count"] == len(events)
        assert len(events) <= 100

        actions = [event["action"] for event in events]
        assert actions.count("post_updated") == 3
        assert "card_created" in actions

        limited = client.get(f"/api/posts/{post_id}/audit-log?limit=1")
        assert limited.status_code == 200
        assert len(limited.json()["events"]) == 1
    finally:
        client.delete(f"/api/kanban/{card_id}")
