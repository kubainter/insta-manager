"""Backend contract tests for the advisory in-memory presence heartbeat."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from core.db import list_post_audit_events
from main import app
from services.auth import set_agent_access_enabled
from services import presence as presence_service

OP_TOKEN = "op_" + "a" * 36
AG_TOKEN = "ag_" + "b" * 36
OP_HEADERS = {"Authorization": f"Bearer {OP_TOKEN}"}
AG_HEADERS = {"Authorization": f"Bearer {AG_TOKEN}"}
LOCAL_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


@pytest.fixture(autouse=True)
def reset_presence_store():
    presence_service._reset_for_tests()
    yield
    presence_service._reset_for_tests()


@pytest.fixture
def auth_env(monkeypatch):
    monkeypatch.setenv("REQUIRE_AUTH_LOCAL", "1")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)
    monkeypatch.setenv("AGENT_API_TOKEN", AG_TOKEN)
    set_agent_access_enabled(True)
    return TestClient(app)


def _create_card(client: TestClient, title: str = "Presence Test Card") -> dict:
    res = client.post(
        "/api/kanban",
        json={"title": title, "status": "ideas"},
        headers=OP_HEADERS,
    )
    assert res.status_code == 200
    return res.json()


def _heartbeat(client: TestClient, presence_id: str, card_id, headers):
    return client.post(
        "/api/presence/heartbeat",
        json={"presence_id": presence_id, "card_id": card_id},
        headers=headers,
    )


def test_heartbeat_excludes_caller_and_groups_other_role(auth_env):
    card = _create_card(auth_env)
    card_id = card["id"]

    first_admin = _heartbeat(auth_env, "admin-session-1", card_id, OP_HEADERS)
    assert first_admin.status_code == 200
    assert first_admin.json()["presence"] == {}

    agent_res = _heartbeat(auth_env, "agent-session-1", card_id, AG_HEADERS)
    assert agent_res.status_code == 200
    assert agent_res.json()["presence"] == {card_id: [{"role": "admin"}]}

    second_admin = _heartbeat(auth_env, "admin-session-1", card_id, OP_HEADERS)
    assert second_admin.status_code == 200
    assert second_admin.json()["presence"] == {card_id: [{"role": "agent"}]}


def test_null_card_clears_card_association(auth_env):
    card = _create_card(auth_env)
    card_id = card["id"]
    assert _heartbeat(auth_env, "admin-session-1", card_id, OP_HEADERS).status_code == 200
    assert _heartbeat(auth_env, "agent-session-1", card_id, AG_HEADERS).status_code == 200

    cleared = _heartbeat(auth_env, "agent-session-1", None, AG_HEADERS)
    assert cleared.status_code == 200
    assert cleared.json()["presence"] == {card_id: [{"role": "admin"}]}

    admin_view = _heartbeat(auth_env, "admin-session-1", card_id, OP_HEADERS)
    assert admin_view.status_code == 200
    assert admin_view.json()["presence"] == {}


def test_presence_entries_expire_with_injected_clock():
    assert presence_service.heartbeat("admin", "admin-session-1", "card-a", now=100.0) == {}
    assert presence_service.snapshot(now=100.1) == {"card-a": [{"role": "admin"}]}
    assert presence_service.snapshot(now=100.0 + presence_service.PRESENCE_TTL_S + 0.01) == {}


def test_heartbeat_validation_and_unknown_card(auth_env):
    bad_id = _heartbeat(auth_env, "bad!id", None, OP_HEADERS)
    assert bad_id.status_code == 422

    long_card = _heartbeat(auth_env, "admin-session-1", "x" * 65, OP_HEADERS)
    assert long_card.status_code == 422

    unknown = _heartbeat(auth_env, "admin-session-1", "missing-card", OP_HEADERS)
    assert unknown.status_code == 404


def test_agent_bearer_and_cookie_csrf_boundary(auth_env):
    card = _create_card(auth_env)
    card_id = card["id"]

    bearer = _heartbeat(auth_env, "agent-session-1", card_id, AG_HEADERS)
    assert bearer.status_code == 200

    cookie_client = TestClient(app)
    login = cookie_client.post(
        "/api/auth/login",
        json={"username": "agent", "password": AG_TOKEN},
    )
    assert login.status_code == 200

    without_local_header = cookie_client.post(
        "/api/presence/heartbeat",
        json={"presence_id": "agent-cookie-1", "card_id": card_id},
    )
    assert without_local_header.status_code == 403

    with_local_header = cookie_client.post(
        "/api/presence/heartbeat",
        json={"presence_id": "agent-cookie-1", "card_id": card_id},
        headers=LOCAL_HEADERS,
    )
    assert with_local_header.status_code == 200


def test_heartbeat_does_not_write_post_audit_events(auth_env):
    card = _create_card(auth_env)
    post_id = card["post"]["id"]
    before = list_post_audit_events(post_id, limit=500)

    res = _heartbeat(auth_env, "admin-session-1", card["id"], OP_HEADERS)
    assert res.status_code == 200

    after = list_post_audit_events(post_id, limit=500)
    assert [event.id for event in after] == [event.id for event in before]
