"""Plan 080 — slide-mutation integrity contract tests.

Covers PUT /api/posts/{id}/slides (reorder/delete/set-first/clear, cap,
path safety, base_slides 409) and the base_media_paths optimistic-concurrency
guard on the generic post PUT, including agent-guard, auto-unapprove and
audit parity with the shared _update_post_core.
"""

import pytest
from fastapi.testclient import TestClient

from main import app
from services.auth import reset_agent_quotas, set_agent_access_enabled


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}
AGENT_TOKEN = "ag_test_" + "c" * 40

A = "assets/uploads/a.jpg"
B = "assets/uploads/b.jpg"
C = "assets/uploads/c.jpg"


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


@pytest.fixture
def card_cleanup(client):
    card_ids = []
    yield card_ids
    for card_id in reversed(card_ids):
        client.delete(f"/api/kanban/{card_id}")


def _create_card(client, card_cleanup, title="Slide integrity", status="ideas"):
    res = client.post("/api/kanban", json={"title": title, "status": status})
    assert res.status_code == 200
    card = res.json()
    card_cleanup.append(card["id"])
    return card


def _post_id(card):
    return card["post"]["id"]


def _seed_slides(client, post_id, slides):
    res = client.put(f"/api/posts/{post_id}", json={"media_paths": slides})
    assert res.status_code == 200
    return res.json()


def _media_paths(client, post_id):
    res = client.get(f"/api/posts/{post_id}")
    assert res.status_code == 200
    return res.json()["media_paths"]


def test_slides_reorder(client, card_cleanup):
    card = _create_card(client, card_cleanup)
    post_id = _post_id(card)
    _seed_slides(client, post_id, [A, B, C])

    res = client.put(f"/api/posts/{post_id}/slides", json={"slides": [C, A, B]})
    assert res.status_code == 200
    assert _media_paths(client, post_id) == [C, A, B]


def test_slides_delete(client, card_cleanup):
    card = _create_card(client, card_cleanup)
    post_id = _post_id(card)
    _seed_slides(client, post_id, [A, B, C])

    res = client.put(f"/api/posts/{post_id}/slides", json={"slides": [A, C]})
    assert res.status_code == 200
    assert _media_paths(client, post_id) == [A, C]


def test_slides_set_first_and_single(client, card_cleanup):
    card = _create_card(client, card_cleanup)
    post_id = _post_id(card)
    _seed_slides(client, post_id, [A, B, C])

    res = client.put(f"/api/posts/{post_id}/slides", json={"slides": [B]})
    assert res.status_code == 200
    assert _media_paths(client, post_id) == [B]


def test_slides_clear(client, card_cleanup):
    card = _create_card(client, card_cleanup)
    post_id = _post_id(card)
    _seed_slides(client, post_id, [A, B])

    res = client.put(f"/api/posts/{post_id}/slides", json={"slides": []})
    assert res.status_code == 200
    assert _media_paths(client, post_id) == []


def test_slides_cap_10(client, card_cleanup):
    card = _create_card(client, card_cleanup)
    post_id = _post_id(card)

    res = client.put(
        f"/api/posts/{post_id}/slides",
        json={"slides": [f"assets/uploads/s{i}.jpg" for i in range(11)]},
    )
    assert res.status_code == 422


def test_slides_rejects_unsafe_path(client, card_cleanup):
    card = _create_card(client, card_cleanup)
    post_id = _post_id(card)

    res = client.put(f"/api/posts/{post_id}/slides", json={"slides": ["../etc/passwd"]})
    assert res.status_code == 400


def test_slides_base_slides_match(client, card_cleanup):
    card = _create_card(client, card_cleanup)
    post_id = _post_id(card)
    _seed_slides(client, post_id, [A, B])

    res = client.put(
        f"/api/posts/{post_id}/slides",
        json={"slides": [B, A], "base_slides": [A, B]},
    )
    assert res.status_code == 200
    assert _media_paths(client, post_id) == [B, A]


def test_slides_base_slides_mismatch_409(client, card_cleanup):
    card = _create_card(client, card_cleanup)
    post_id = _post_id(card)
    _seed_slides(client, post_id, [A, B])

    res = client.put(
        f"/api/posts/{post_id}/slides",
        json={"slides": [B], "base_slides": [A, B, C]},
    )
    assert res.status_code == 409
    detail = res.json()["detail"]
    assert detail["code"] == "media_paths_conflict"
    assert detail["current_media_paths"] == [A, B]
    assert _media_paths(client, post_id) == [A, B]


def test_slides_without_base_slides_is_last_writer_wins(client, card_cleanup):
    # base_slides is optional: omitting it keeps the endpoint usable for
    # non-OCC callers (documented last-writer-wins fallback). The Studio UI
    # always sends it; the guard only engages when a base is provided.
    card = _create_card(client, card_cleanup)
    post_id = _post_id(card)
    _seed_slides(client, post_id, [A, B])

    res = client.put(
        f"/api/posts/{post_id}/slides",
        json={"slides": [B]},
    )
    assert res.status_code == 200
    assert _media_paths(client, post_id) == [B]


def test_post_update_base_media_paths_guard(client, card_cleanup):
    card = _create_card(client, card_cleanup)
    post_id = _post_id(card)
    _seed_slides(client, post_id, [A, B])

    stale = client.put(
        f"/api/posts/{post_id}",
        json={"media_paths": [A], "base_media_paths": [A, B, C]},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "media_paths_conflict"

    ok = client.put(
        f"/api/posts/{post_id}",
        json={"media_paths": [A], "base_media_paths": [A, B]},
    )
    assert ok.status_code == 200
    assert _media_paths(client, post_id) == [A]

    # No base_media_paths -> last-writer-wins, backward compatible.
    legacy = client.put(f"/api/posts/{post_id}", json={"media_paths": [B, A]})
    assert legacy.status_code == 200
    assert _media_paths(client, post_id) == [B, A]


def test_agent_slides_endpoint_shares_post_guards(agent_client, client, card_cleanup):
    card = _create_card(client, card_cleanup, status="studio")
    post_id = _post_id(card)
    _seed_slides(client, post_id, [A, B])

    agent_res = agent_client.put(
        f"/api/posts/{post_id}/slides", json={"slides": [B, A]}
    )
    assert agent_res.status_code == 200
    assert _media_paths(client, post_id) == [B, A]

    # Generic PUT approval — /approve runs preflight which needs real media
    # files; the agent guard keys on post.is_approved either way.
    approve = client.put(f"/api/posts/{post_id}", json={"is_approved": True})
    assert approve.status_code == 200

    blocked = agent_client.put(
        f"/api/posts/{post_id}/slides", json={"slides": [A, B]}
    )
    assert blocked.status_code == 403
    assert _media_paths(client, post_id) == [B, A]


def test_slides_write_auto_unapproves(client, card_cleanup):
    card = _create_card(client, card_cleanup)
    post_id = _post_id(card)
    _seed_slides(client, post_id, [A, B])

    approve = client.put(f"/api/posts/{post_id}", json={"is_approved": True})
    assert approve.status_code == 200

    res = client.put(f"/api/posts/{post_id}/slides", json={"slides": [B, A]})
    assert res.status_code == 200

    current = client.get(f"/api/posts/{post_id}")
    assert current.status_code == 200
    assert current.json()["is_approved"] is False
    assert current.json()["media_paths"] == [B, A]


def test_slides_write_is_audited(client, card_cleanup):
    card = _create_card(client, card_cleanup)
    post_id = _post_id(card)
    _seed_slides(client, post_id, [A, B])

    res = client.put(f"/api/posts/{post_id}/slides", json={"slides": [B, A]})
    assert res.status_code == 200

    audit = client.get(f"/api/posts/{post_id}/audit-log")
    assert audit.status_code == 200
    events = audit.json()["events"]
    slide_events = [
        event
        for event in events
        if event["action"] == "post_updated"
        and event["after_state"].get("media_paths") == [B, A]
    ]
    assert slide_events
    assert "media_paths" in slide_events[0]["changed_fields"]


def test_generic_put_media_paths_cap(client, card_cleanup):
    card = _create_card(client, card_cleanup)
    post_id = _post_id(card)

    too_many = client.put(
        f"/api/posts/{post_id}",
        json={"media_paths": [f"assets/uploads/s{i}.jpg" for i in range(11)]},
    )
    assert too_many.status_code == 422

    ok = client.put(
        f"/api/posts/{post_id}",
        json={"media_paths": [f"assets/uploads/s{i}.jpg" for i in range(10)]},
    )
    assert ok.status_code == 200
    assert len(_media_paths(client, post_id)) == 10
