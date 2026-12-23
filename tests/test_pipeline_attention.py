"""Plan 071: GET /api/pipeline/attention — read-only operator summary."""

import pytest
from fastapi.testclient import TestClient

from core.db import (
    db_session,
    move_card,
    update_candidate_fields,
    upsert_candidate,
)
from core.models import ContentCandidate, EvidenceItem
from main import app
from services.auth import reset_agent_quotas, set_agent_access_enabled

LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}
AGENT_TOKEN = "ag_test_" + "b" * 40

TOP_LEVEL_KEYS = {
    "ready_for_review",
    "blocked",
    "candidates_above_threshold",
    "generation_errors",
    "counts",
    "threshold",
}
COUNT_KEYS = {
    "ready_for_review",
    "blocked",
    "candidates_above_threshold",
    "generation_errors",
    "total",
}
CARD_ITEM_KEYS = {"card_id", "post_id", "title", "handoff_state", "operator_note"}
CANDIDATE_ITEM_KEYS = {
    "candidate_id",
    "title",
    "editorial_priority",
    "confidence_score",
    "urgency",
    "time_sensitivity",
    "status",
}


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
def cleanup(admin_client):
    state = {"cards": [], "candidates": []}
    yield state
    for card_id in reversed(state["cards"]):
        admin_client.delete(f"/api/kanban/{card_id}")
    if state["candidates"]:
        placeholders = ",".join("?" for _ in state["candidates"])
        with db_session() as conn:
            conn.execute(
                f"DELETE FROM content_candidates WHERE id IN ({placeholders})",
                state["candidates"],
            )


def _create_card(client, title, status="ideas"):
    res = client.post("/api/kanban", json={"title": title, "status": status})
    assert res.status_code == 200, res.text
    return res.json()


def _set_handoff(client, post_id, state, note=None):
    payload = {"handoff_state": state}
    if note is not None:
        payload["operator_note"] = note
    res = client.put(f"/api/posts/{post_id}", json=payload)
    assert res.status_code == 200, res.text
    return res.json()


def _attention(client, path="/api/pipeline/attention"):
    res = client.get(path)
    assert res.status_code == 200, res.text
    return res.json()


def _make_candidate(dedupe_key, **overrides):
    data = {
        "source_type": "crowdfunding",
        "source_ref": f"gf:{dedupe_key}",
        "source_url": f"https://example.com/{dedupe_key}",
        "title": f"Kandydat {dedupe_key}",
        "evidence_items": [EvidenceItem(text="Kampania ma 240% finansowania.")],
        "game_name": "Test Campaign",
        "relation_to_shelf": "external",
        "suggested_angle": "CROWDFUNDING_PICK",
        "urgency": "high",
        "confidence_score": 0.8,
        "editorial_priority": 80,
        "time_sensitivity": "urgent_48h",
        "dedupe_key": dedupe_key,
    }
    data.update(overrides)
    return ContentCandidate(**data)


def test_ready_and_blocked_cards_are_reported_with_counts(admin_client, cleanup):
    ready = _create_card(admin_client, "Attention ready card")
    cleanup["cards"].append(ready["id"])
    blocked = _create_card(admin_client, "Attention blocked card")
    cleanup["cards"].append(blocked["id"])
    _set_handoff(admin_client, ready["post"]["id"], "ready_for_review", "Gotowe do przeglądu")
    _set_handoff(admin_client, blocked["post"]["id"], "blocked_needs_decision", "Czekam na decyzję")

    body = _attention(admin_client)

    assert set(body) == TOP_LEVEL_KEYS
    assert set(body["counts"]) == COUNT_KEYS
    assert body["threshold"] == 50

    ready_ids = [item["card_id"] for item in body["ready_for_review"]]
    blocked_ids = [item["card_id"] for item in body["blocked"]]
    assert ready["id"] in ready_ids
    assert blocked["id"] in blocked_ids
    assert blocked["id"] not in ready_ids
    assert body["counts"]["ready_for_review"] >= 1
    assert body["counts"]["blocked"] >= 1

    item = next(i for i in body["ready_for_review"] if i["card_id"] == ready["id"])
    assert set(item) == CARD_ITEM_KEYS
    assert item["post_id"] == ready["post"]["id"]
    assert item["title"] == "Attention ready card"
    assert item["handoff_state"] == "ready_for_review"
    assert item["operator_note"] == "Gotowe do przeglądu"


def test_published_and_archived_cards_are_excluded(admin_client, cleanup):
    published = _create_card(admin_client, "Attention published card")
    cleanup["cards"].append(published["id"])
    _set_handoff(admin_client, published["post"]["id"], "ready_for_review")
    move_card(published["id"], "published", 0)

    archived = _create_card(admin_client, "Attention archived card")
    cleanup["cards"].append(archived["id"])
    _set_handoff(admin_client, archived["post"]["id"], "ready_for_review")
    move_card(archived["id"], "archived", 0)

    body = _attention(admin_client)
    reported_ids = {
        item["card_id"]
        for key in ("ready_for_review", "blocked", "generation_errors")
        for item in body[key]
    }
    assert published["id"] not in reported_ids
    assert archived["id"] not in reported_ids


def test_candidates_above_threshold_are_filtered_sorted_and_terminal_excluded(
    admin_client, cleanup
):
    high_low_conf = upsert_candidate(
        _make_candidate("att-high-a", editorial_priority=80, confidence_score=0.6)
    )[0]
    high_high_conf = upsert_candidate(
        _make_candidate("att-high-b", editorial_priority=80, confidence_score=0.9)
    )[0]
    at_threshold = upsert_candidate(
        _make_candidate(
            "att-threshold",
            editorial_priority=50,
            confidence_score=0.5,
            urgency="medium",
        )
    )[0]
    low = upsert_candidate(
        _make_candidate("att-low", editorial_priority=20, confidence_score=0.9)
    )[0]
    rejected = upsert_candidate(_make_candidate("att-rejected", editorial_priority=80))[0]
    update_candidate_fields(rejected.id, {"status": "rejected", "rejection_reason": "off_brand"})
    promoted = upsert_candidate(_make_candidate("att-promoted", editorial_priority=80))[0]
    update_candidate_fields(promoted.id, {"status": "promoted"})
    expired = upsert_candidate(_make_candidate("att-expired", editorial_priority=80))[0]
    update_candidate_fields(expired.id, {"status": "expired"})
    cleanup["candidates"].extend(
        [
            high_low_conf.id,
            high_high_conf.id,
            at_threshold.id,
            low.id,
            rejected.id,
            promoted.id,
            expired.id,
        ]
    )

    body = _attention(admin_client)
    items = body["candidates_above_threshold"]
    ids = [item["candidate_id"] for item in items]

    assert high_high_conf.id in ids
    assert high_low_conf.id in ids
    assert at_threshold.id in ids
    assert low.id not in ids
    assert rejected.id not in ids
    assert promoted.id not in ids
    assert expired.id not in ids
    assert body["counts"]["candidates_above_threshold"] >= 3
    assert len(items) <= 10
    assert all(item["editorial_priority"] >= body["threshold"] for item in items)

    ours = [
        item["candidate_id"]
        for item in items
        if item["candidate_id"] in {high_high_conf.id, high_low_conf.id, at_threshold.id}
    ]
    assert ours == [high_high_conf.id, high_low_conf.id, at_threshold.id]

    sample = next(i for i in items if i["candidate_id"] == high_high_conf.id)
    assert set(sample) == CANDIDATE_ITEM_KEYS
    assert sample["title"] == "Kandydat att-high-b"
    assert sample["editorial_priority"] == 80
    assert sample["confidence_score"] == pytest.approx(0.9)
    assert sample["urgency"] == "high"
    assert sample["time_sensitivity"] == "urgent_48h"
    assert sample["status"] == "new"


def test_generation_error_shows_until_cleared(admin_client, cleanup):
    card = _create_card(admin_client, "Attention error card")
    cleanup["cards"].append(card["id"])
    post_id = card["post"]["id"]

    stored = admin_client.put(
        f"/api/posts/{post_id}",
        json={
            "insights": {
                "last_generation_error": "LLM niedostępny",
                "last_generation_error_at": "2026-12-23T10:00:00+00:00",
            }
        },
    )
    assert stored.status_code == 200, stored.text

    body = _attention(admin_client)
    errors = {item["card_id"]: item for item in body["generation_errors"]}
    assert card["id"] in errors
    assert errors[card["id"]]["error"] == "LLM niedostępny"
    assert errors[card["id"]]["at"] == "2026-12-23T10:00:00+00:00"
    assert errors[card["id"]]["post_id"] == post_id
    assert body["counts"]["generation_errors"] >= 1

    cleared = admin_client.put(f"/api/posts/{post_id}", json={"insights": {}})
    assert cleared.status_code == 200, cleared.text

    body_after = _attention(admin_client)
    assert card["id"] not in {item["card_id"] for item in body_after["generation_errors"]}


def test_lists_are_capped_while_counts_keep_the_full_number(admin_client, cleanup):
    for index in range(6):
        card = _create_card(admin_client, f"Attention cap card {index}")
        cleanup["cards"].append(card["id"])
        _set_handoff(admin_client, card["post"]["id"], "ready_for_review")

    body = _attention(admin_client)
    assert len(body["ready_for_review"]) == 5
    assert body["counts"]["ready_for_review"] >= 6
    assert body["counts"]["total"] == (
        body["counts"]["ready_for_review"]
        + body["counts"]["blocked"]
        + body["counts"]["candidates_above_threshold"]
        + body["counts"]["generation_errors"]
    )


def test_agent_can_read_attention_and_endpoint_is_read_only(
    admin_client, agent_client, cleanup
):
    ready = _create_card(admin_client, "Attention agent visibility card")
    cleanup["cards"].append(ready["id"])
    _set_handoff(admin_client, ready["post"]["id"], "ready_for_review", "Sprawdź przed publikacją")

    agent_body = _attention(agent_client)
    assert set(agent_body) == TOP_LEVEL_KEYS
    assert set(agent_body["counts"]) == COUNT_KEYS
    ready_item = next(
        item for item in agent_body["ready_for_review"] if item["card_id"] == ready["id"]
    )
    assert set(ready_item) == CARD_ITEM_KEYS

    admin_body = _attention(admin_client)
    assert agent_body == admin_body

    # Query junk is ignored: the endpoint takes no parameters and mutates nothing.
    junk_body = _attention(agent_client, "/api/pipeline/attention?limit=1&status=rejected&junk=1")
    assert junk_body == agent_body
    assert _attention(admin_client) == admin_body
