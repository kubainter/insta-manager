"""Plan 070: Kanban rejected lane (reject with reason, restore, admin purge)."""

import pytest
from fastapi.testclient import TestClient

from core.db import (
    get_card,
    get_post,
    get_post_by_card_id,
    list_post_audit_events,
    move_card,
    update_card,
    update_post,
)
from core.models import KanbanCardUpdate, PostUpdate
from main import app
from services.auth import reset_agent_quotas, set_agent_access_enabled

LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}
AGENT_TOKEN = "ag_test_" + "c" * 40


@pytest.fixture
def admin_client():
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
def card_cleanup(admin_client):
    card_ids = []
    yield card_ids
    for card_id in reversed(card_ids):
        admin_client.delete(f"/api/kanban/{card_id}")


def _create_card(client, title="Rejected lane test card", status="ideas"):
    res = client.post("/api/kanban", json={"title": title, "status": status})
    assert res.status_code == 200, res.text
    return res.json()


def _board_card_ids(client, column):
    board = client.get("/api/kanban")
    assert board.status_code == 200
    return [card["id"] for card in board.json()["columns"][column]]


def test_admin_reject_moves_card_to_archived_lane_with_reason(admin_client, card_cleanup):
    card = _create_card(admin_client, "Admin reject target")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]

    res = admin_client.post(
        f"/api/kanban/{card['id']}/reject",
        json={"reason": "off_brand", "note": "Nie dla naszego profilu"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "archived"
    assert body["rejection_reason"] == "off_brand"
    assert body["rejection_note"] == "Nie dla naszego profilu"
    assert body["rejected_by"] == "admin"
    assert body["rejected_at"]

    assert card["id"] in _board_card_ids(admin_client, "archived")
    assert card["id"] not in _board_card_ids(admin_client, "ideas")

    events = list_post_audit_events(post_id)
    rejected = [event for event in events if event.action == "card_rejected"]
    assert len(rejected) == 1
    event = rejected[0]
    assert event.actor_role == "admin"
    assert set(event.changed_fields) == {
        "card_status",
        "rejection_reason",
        "rejection_note",
        "rejected_at",
        "rejected_by",
    }
    assert event.before_state["card_status"] == "ideas"
    assert event.before_state["rejection_reason"] is None
    assert event.after_state["card_status"] == "archived"
    assert event.after_state["rejection_reason"] == "off_brand"
    assert event.after_state["rejection_note"] == "Nie dla naszego profilu"
    assert event.after_state["rejected_by"] == "admin"
    assert event.after_state["rejected_at"] == body["rejected_at"]

    again = admin_client.post(f"/api/kanban/{card['id']}/reject", json={"reason": "stale"})
    assert again.status_code == 409


@pytest.mark.parametrize("stage", ["ideas", "preparing", "studio"])
def test_agent_rejects_draft_in_working_stages(agent_client, card_cleanup, stage):
    card = _create_card(agent_client, f"Agent draft in {stage}", status=stage)
    card_cleanup.append(card["id"])

    res = agent_client.post(f"/api/kanban/{card['id']}/reject", json={"reason": "stale"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "archived"
    assert body["rejection_reason"] == "stale"
    assert body["rejected_by"] == "agent"
    assert body["rejection_note"] is None


def test_agent_cannot_reject_approved_scheduled_or_locked_cards(
    agent_client, admin_client, card_cleanup
):
    approved_post = _create_card(admin_client, "Agent cannot reject approved post")
    card_cleanup.append(approved_post["id"])
    update_post(approved_post["post"]["id"], PostUpdate(is_approved=True))
    assert (
        agent_client.post(
            f"/api/kanban/{approved_post['id']}/reject", json={"reason": "off_brand"}
        ).status_code
        == 403
    )
    assert get_card(approved_post["id"]).status == "ideas"

    scheduled_post = _create_card(admin_client, "Agent cannot reject scheduled post")
    card_cleanup.append(scheduled_post["id"])
    update_post(
        scheduled_post["post"]["id"],
        PostUpdate(is_approved=True, scheduled_for="2999-01-01T00:00:00+00:00"),
    )
    assert (
        agent_client.post(
            f"/api/kanban/{scheduled_post['id']}/reject", json={"reason": "off_brand"}
        ).status_code
        == 403
    )

    scheduled_card = _create_card(admin_client, "Agent cannot reject scheduled card")
    card_cleanup.append(scheduled_card["id"])
    update_card(
        scheduled_card["id"],
        KanbanCardUpdate(scheduled_for="2999-01-01T00:00:00+00:00"),
    )
    assert (
        agent_client.post(
            f"/api/kanban/{scheduled_card['id']}/reject", json={"reason": "off_brand"}
        ).status_code
        == 403
    )

    for locked_status in ("approved", "scheduled"):
        locked = _create_card(admin_client, f"Agent cannot reject {locked_status} card")
        card_cleanup.append(locked["id"])
        move_card(locked["id"], locked_status, 0)
        res = agent_client.post(
            f"/api/kanban/{locked['id']}/reject", json={"reason": "off_brand"}
        )
        assert res.status_code == 403, res.text

    published = _create_card(admin_client, "Agent cannot reject published card")
    card_cleanup.append(published["id"])
    move_card(published["id"], "published", 0)
    assert (
        agent_client.post(
            f"/api/kanban/{published['id']}/reject", json={"reason": "off_brand"}
        ).status_code
        == 409
    )

    publishing_post = _create_card(admin_client, "Agent cannot reject publishing post")
    card_cleanup.append(publishing_post["id"])
    update_post(publishing_post["post"]["id"], PostUpdate(publish_status="published"))
    assert (
        agent_client.post(
            f"/api/kanban/{publishing_post['id']}/reject", json={"reason": "off_brand"}
        ).status_code
        == 409
    )


def test_agent_cannot_restore_purge_or_delete(agent_client, admin_client, card_cleanup):
    card = _create_card(admin_client, "Agent forbidden lane actions")
    card_cleanup.append(card["id"])
    rejected = admin_client.post(
        f"/api/kanban/{card['id']}/reject", json={"reason": "duplicate"}
    )
    assert rejected.status_code == 200

    assert agent_client.post(f"/api/kanban/{card['id']}/restore").status_code == 403
    assert agent_client.post(f"/api/kanban/{card['id']}/purge").status_code == 403
    assert agent_client.delete(f"/api/kanban/{card['id']}").status_code == 403

    current = get_card(card["id"])
    assert current is not None
    assert current.status == "archived"
    assert current.rejection_reason == "duplicate"


def test_admin_reject_disarms_approved_scheduled_card(admin_client, card_cleanup):
    card = _create_card(admin_client, "Approved scheduled reject target")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]
    due = "2999-01-01T00:00:00+00:00"
    update_post(post_id, PostUpdate(is_approved=True, scheduled_for=due))
    update_card(card["id"], KanbanCardUpdate(scheduled_for=due))
    move_card(card["id"], "scheduled", 0)

    res = admin_client.post(
        f"/api/kanban/{card['id']}/reject",
        json={"reason": "stale", "note": "Termin minął"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "archived"
    assert body["scheduled_for"] is None

    post = get_post(post_id)
    assert post is not None
    assert post.is_approved is False
    assert post.scheduled_for is None

    current = get_card(card["id"])
    assert current is not None
    assert current.scheduled_for is None
    assert current.rejection_reason == "stale"

    events = list_post_audit_events(post_id)
    rejected = [event for event in events if event.action == "card_rejected"]
    assert len(rejected) == 1
    event = rejected[0]
    assert event.before_state["is_approved"] is True
    assert event.before_state["scheduled_for"] == due
    assert event.before_state["card_status"] == "scheduled"
    assert event.after_state["is_approved"] is False
    assert event.after_state["scheduled_for"] is None
    assert event.after_state["card_status"] == "archived"
    assert event.after_state["rejection_reason"] == "stale"


def test_restore_rejected_card_returns_to_ideas(admin_client, card_cleanup):
    card = _create_card(admin_client, "Restore target")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]
    rejected = admin_client.post(
        f"/api/kanban/{card['id']}/reject",
        json={"reason": "too_thin_evidence", "note": "Za mało danych"},
    )
    assert rejected.status_code == 200

    res = admin_client.post(f"/api/kanban/{card['id']}/restore")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "ideas"
    assert body["rejection_reason"] is None
    assert body["rejection_note"] is None
    assert body["rejected_at"] is None
    assert body["rejected_by"] is None

    current = get_card(card["id"])
    assert current is not None
    assert current.status == "ideas"
    assert current.rejection_reason is None
    assert card["id"] in _board_card_ids(admin_client, "ideas")
    assert card["id"] not in _board_card_ids(admin_client, "archived")

    events = list_post_audit_events(post_id)
    restored = [event for event in events if event.action == "card_restored"]
    assert len(restored) == 1
    event = restored[0]
    assert event.actor_role == "admin"
    assert set(event.changed_fields) == {
        "card_status",
        "rejection_reason",
        "rejection_note",
        "rejected_at",
        "rejected_by",
    }
    assert event.before_state["card_status"] == "archived"
    assert event.before_state["rejection_reason"] == "too_thin_evidence"
    assert event.before_state["rejection_note"] == "Za mało danych"
    assert event.after_state["card_status"] == "ideas"
    assert event.after_state["rejection_reason"] is None
    assert event.after_state["rejection_note"] is None

    assert admin_client.post(f"/api/kanban/{card['id']}/restore").status_code == 409

    active = _create_card(admin_client, "Not rejected restore target")
    card_cleanup.append(active["id"])
    assert admin_client.post(f"/api/kanban/{active['id']}/restore").status_code == 409


def test_purge_only_from_rejected_lane(admin_client, agent_client, card_cleanup):
    card = _create_card(admin_client, "Purge target")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]

    not_rejected = admin_client.post(f"/api/kanban/{card['id']}/purge")
    assert not_rejected.status_code == 409
    assert get_card(card["id"]) is not None

    assert (
        admin_client.post(
            f"/api/kanban/{card['id']}/reject",
            json={"reason": "no_personal_angle", "note": "Brak kąta"},
        ).status_code
        == 200
    )
    purged = admin_client.post(f"/api/kanban/{card['id']}/purge")
    assert purged.status_code == 200, purged.text
    assert purged.json() == {"deleted": True, "card_id": card["id"]}
    assert get_card(card["id"]) is None
    assert get_post_by_card_id(card["id"]) is None
    assert card["id"] not in _board_card_ids(admin_client, "archived")

    events = list_post_audit_events(post_id)
    purged_events = [event for event in events if event.action == "card_purged"]
    assert len(purged_events) == 1
    event = purged_events[0]
    assert event.before_state["card_status"] == "archived"
    assert event.before_state["rejection_reason"] == "no_personal_angle"
    assert event.before_state["rejection_note"] == "Brak kąta"
    assert event.after_state == {}

    # Legacy admin DELETE stays callable from any status for maintenance/tests.
    legacy = _create_card(admin_client, "Legacy delete target")
    legacy_res = admin_client.delete(f"/api/kanban/{legacy['id']}")
    assert legacy_res.status_code == 200
    assert legacy_res.json() == {"deleted": True}

    legacy_agent_target = _create_card(admin_client, "Legacy delete agent target")
    card_cleanup.append(legacy_agent_target["id"])
    assert agent_client.delete(f"/api/kanban/{legacy_agent_target['id']}").status_code == 403


def test_generic_move_and_update_guards_block_archived(admin_client, card_cleanup):
    card = _create_card(admin_client, "Generic guard target")
    card_cleanup.append(card["id"])

    move_to_archived = admin_client.post(
        f"/api/kanban/{card['id']}/move", json={"status": "archived", "column_order": 0}
    )
    assert move_to_archived.status_code == 422
    assert any("Odrzuć" in issue for issue in move_to_archived.json()["detail"])

    put_to_archived = admin_client.put(f"/api/kanban/{card['id']}", json={"status": "archived"})
    assert put_to_archived.status_code == 409

    assert (
        admin_client.post(
            f"/api/kanban/{card['id']}/reject", json={"reason": "cooldown"}
        ).status_code
        == 200
    )

    move_from_archived = admin_client.post(
        f"/api/kanban/{card['id']}/move", json={"status": "ideas", "column_order": 0}
    )
    assert move_from_archived.status_code == 422
    assert any("Przywróć" in issue for issue in move_from_archived.json()["detail"])

    assert admin_client.put(f"/api/kanban/{card['id']}", json={"status": "ideas"}).status_code == 409
    assert (
        admin_client.put(f"/api/kanban/{card['id']}", json={"title": "Nowy tytuł"}).status_code
        == 409
    )
    current = get_card(card["id"])
    assert current is not None
    assert current.status == "archived"
    assert current.title == "Generic guard target"


def test_published_card_cannot_be_rejected(admin_client, card_cleanup):
    card = _create_card(admin_client, "Published reject target")
    card_cleanup.append(card["id"])
    move_card(card["id"], "published", 0)

    res = admin_client.post(f"/api/kanban/{card['id']}/reject", json={"reason": "stale"})
    assert res.status_code == 409
    current = get_card(card["id"])
    assert current is not None
    assert current.status == "published"
    assert current.rejection_reason is None

    publishing_post = _create_card(admin_client, "Publishing post reject target")
    card_cleanup.append(publishing_post["id"])
    update_post(publishing_post["post"]["id"], PostUpdate(publish_status="published"))
    res = admin_client.post(
        f"/api/kanban/{publishing_post['id']}/reject", json={"reason": "stale"}
    )
    assert res.status_code == 409
    still = get_card(publishing_post["id"])
    assert still is not None
    assert still.status == "ideas"
