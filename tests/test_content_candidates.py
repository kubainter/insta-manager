from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from contracts.proactive_radar import IdeaSuggestion

import pytest
from fastapi.testclient import TestClient

from core.db import (
    count_candidates_by_statuses,
    db_session,
    get_card,
    get_candidate,
    get_post,
    init_db,
    list_cards,
    list_candidates,
    list_security_audit_events,
    update_candidate_fields,
    update_post,
    upsert_candidate,
)
from core.models import ContentCandidate, EvidenceItem, KanbanCardCreate, PostCreate, PostUpdate, validate_publishable
from core.db import create_card, create_post
from core.renderer import Composer4K
from main import app

LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


@pytest.fixture
def client():
    client = TestClient(app, headers=LOCAL_CLIENT_HEADERS)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def temp_db(tmp_path):
    db_file = tmp_path / "test_publisher.db"
    init_db(db_file)
    return db_file


def make_candidate(dedupe_key: str = "dedupe-test-1", **overrides) -> ContentCandidate:
    data = {
        "source_type": "crowdfunding",
        "source_ref": "gf:test-campaign",
        "source_url": "https://example.com/campaign",
        "title": "Gamefound: Testowa kampania solo",
        "evidence_items": [
            EvidenceItem(text="Kampania ma 240% finansowania.", url="https://example.com/campaign", source_label="brief")
        ],
        "game_id": None,
        "game_name": "Test Campaign",
        "relation_to_shelf": "external",
        "suggested_angle": "CROWDFUNDING_PICK",
        "urgency": "high",
        "confidence_score": 0.8,
        "editorial_priority": 80,
        "time_sensitivity": "urgent_48h",
        "media_availability": "cover_only",
        "dedupe_key": dedupe_key,
    }
    data.update(overrides)
    return ContentCandidate(**data)


def cleanup_candidate(candidate_id: str, card_id: str | None = None):
    with db_session() as conn:
        conn.execute("DELETE FROM content_candidates WHERE id = ?", (candidate_id,))
        if card_id:
            conn.execute("DELETE FROM posts WHERE kanban_card_id = ?", (card_id,))
            conn.execute("DELETE FROM kanban_cards WHERE id = ?", (card_id,))


def test_candidate_upsert_refreshes_ingestion_without_overwriting_decision(temp_db):
    candidate = make_candidate()
    stored, created = upsert_candidate(candidate, db_path=temp_db)
    assert created is True
    assert stored.status == "new"

    update_candidate_fields(
        stored.id,
        {"status": "rejected", "rejection_reason": "off_brand", "media_format": "threads_only"},
        db_path=temp_db,
    )
    replacement = make_candidate(title="Gamefound: Zaktualizowany tytuł")
    refreshed, created_again = upsert_candidate(replacement, db_path=temp_db)

    assert created_again is False
    assert refreshed.id == stored.id
    assert refreshed.title == "Gamefound: Zaktualizowany tytuł"
    assert refreshed.status == "rejected"
    assert refreshed.rejection_reason == "off_brand"
    assert refreshed.media_format == "threads_only"


def test_candidate_queue_is_chronological_not_priority_sorted(temp_db):
    older_low, _ = upsert_candidate(make_candidate(
        "dedupe-order-old",
        source_ref="gf:order-old",
        source_url="https://example.com/order-old",
        editorial_priority=10,
        created_at="2026-01-01T10:00:00+00:00",
    ), db_path=temp_db)
    newer_high, _ = upsert_candidate(make_candidate(
        "dedupe-order-new",
        source_ref="gf:order-new",
        source_url="https://example.com/order-new",
        editorial_priority=99,
        created_at="2026-01-02T10:00:00+00:00",
    ), db_path=temp_db)

    ordered = list_candidates(db_path=temp_db)
    assert [item.id for item in ordered[:2]] == [older_low.id, newer_high.id]


def test_candidate_upsert_dedupes_by_canonical_source_url(temp_db):
    first = make_candidate(
        "dedupe-url-a",
        source_ref="gf:url-a",
        source_url="https://www.example.com/campaign/?utm_source=newsletter&z=1#comments",
    )
    stored, created = upsert_candidate(first, db_path=temp_db)
    assert created is True
    assert stored.source_url == "https://example.com/campaign?z=1"

    second = make_candidate(
        "dedupe-url-b",
        source_ref="gf:url-b",
        source_url="https://example.com/campaign?z=1",
        title="Ta sama kampania z innego wpisu",
    )
    refreshed, created_again = upsert_candidate(second, db_path=temp_db)
    assert created_again is False
    assert refreshed.id == stored.id
    assert refreshed.title == "Ta sama kampania z innego wpisu"


def test_agent_role_can_use_candidate_inbox(monkeypatch):
    from services.auth import reset_agent_quotas, set_agent_access_enabled

    token = "ag_candidate_test_" + "a" * 40
    monkeypatch.setenv("AGENT_API_TOKEN", token)
    set_agent_access_enabled(True)
    reset_agent_quotas()
    agent_client = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    candidate, _ = upsert_candidate(make_candidate("dedupe-agent-access"))
    try:
        listed = agent_client.get("/api/candidates?status=new")
        assert listed.status_code == 200, listed.text
        body = listed.json()
        assert "candidates" in body and "count" in body
        assert any(item["id"] == candidate.id for item in body["candidates"])

        detail = agent_client.get(f"/api/candidates/{candidate.id}")
        assert detail.status_code == 200
        assert "cluster_candidates" in detail.json()

        decision = agent_client.post(
            f"/api/candidates/{candidate.id}/decide",
            json={"action": "needs_evidence", "evidence_request": "Potwierdź liczbę solo wariantów."},
        )
        assert decision.status_code == 200, decision.text
        assert decision.json()["candidate"]["decided_by"] == "agent"

        context = agent_client.get("/api/editorial/context")
        assert context.status_code == 200
    finally:
        agent_client.close()
        cleanup_candidate(candidate.id)
        reset_agent_quotas()


def test_promote_as_threads_only_is_atomic_and_idempotent(client):
    candidate, _ = upsert_candidate(make_candidate("dedupe-api-threads"))
    payload = {
        "action": "promote_as_threads_only",
        "recommended_format": "threads",
        "graphic_hook": "Duża kampania solo wchodzi w ostatnie 48h",
        "decision_note": "Temat bez zdjęć, tylko Threads.",
    }
    headers = {"Idempotency-Key": "candidate-promote-test-1"}
    card_id = None
    try:
        res = client.post(f"/api/candidates/{candidate.id}/decide", json=payload, headers=headers)
        assert res.status_code == 200, res.text
        body = res.json()
        card_id = body["card_id"]
        post_id = body["post_id"]

        card = get_card(card_id)
        post = get_post(post_id)
        updated = get_candidate(candidate.id)
        assert card is not None and post is not None and updated is not None
        assert card.media_format == "threads_only"
        assert card.recommended_format == "threads"
        assert card.content_angle == "CROWDFUNDING_PICK"
        assert card.graphic_hook == payload["graphic_hook"]
        assert post.publish_targets == ["threads"]
        assert updated.status == "promoted"
        assert updated.promoted_card_id == card_id

        cards_before = len(list_cards())
        replay = client.post(f"/api/candidates/{candidate.id}/decide", json=payload, headers=headers)
        assert replay.status_code == 200
        assert replay.headers.get("x-idempotent-replay") == "true"
        assert replay.json()["card_id"] == card_id
        assert len(list_cards()) == cards_before

        board = client.get("/api/kanban")
        assert board.status_code == 200
        board_card = next(
            item
            for column in board.json()["columns"].values()
            for item in column
            if item["id"] == card_id
        )
        assert board_card["source_candidate"]["id"] == candidate.id
        assert board_card["source_candidate"]["source_type"] == "crowdfunding"
    finally:
        cleanup_candidate(candidate.id, card_id)


def test_external_promote_is_blocked_after_external_post(client):
    external_card = create_card(KanbanCardCreate(title="Poprzedni external"))
    external_post = create_post(PostCreate(kanban_card_id=external_card.id))
    external_post = update_post(
        external_post.id,
        PostUpdate(published_at=datetime.now(timezone.utc).isoformat()),
    ) or external_post
    candidate, _ = upsert_candidate(make_candidate("dedupe-external-streak"))
    promoted_card_id = None
    try:
        res = client.post(
            f"/api/candidates/{candidate.id}/decide",
            json={"action": "promote", "media_format": "template_radar", "recommended_format": "photo"},
        )
        assert res.status_code == 409
        assert "dwóch tematów external pod rząd" in str(res.json()["detail"])
        assert get_candidate(candidate.id).status == "new"
    finally:
        cleanup_candidate(candidate.id, promoted_card_id)
        with db_session() as conn:
            conn.execute("DELETE FROM posts WHERE id = ?", (external_post.id,))
            conn.execute("DELETE FROM kanban_cards WHERE id = ?", (external_card.id,))


def test_reject_requires_structural_reason(client):
    candidate, _ = upsert_candidate(make_candidate("dedupe-api-reject"))
    try:
        res = client.post(f"/api/candidates/{candidate.id}/decide", json={"action": "reject"})
        assert res.status_code == 422

        res = client.post(
            f"/api/candidates/{candidate.id}/decide",
            json={"action": "reject", "rejection_reason": "too_thin_evidence", "decision_note": "Za mało faktów."},
        )
        assert res.status_code == 200, res.text
        updated = get_candidate(candidate.id)
        assert updated.status == "rejected"
        assert updated.rejection_reason == "too_thin_evidence"
        audit_events = list_security_audit_events(action="candidate_decision", limit=100)
        event = next((item for item in audit_events if item.object_ref == candidate.id), None)
        assert event is not None
        assert event.metadata["decision_action"] == "reject"
        assert event.metadata["rejection_reason"] == "too_thin_evidence"
        assert "decision_note" not in event.metadata
    finally:
        cleanup_candidate(candidate.id)


def test_batch_decide_rejects_noise_and_blocks_promote(client):
    first, _ = upsert_candidate(make_candidate(
        "dedupe-batch-one",
        source_ref="gf:batch-one",
        source_url="https://example.com/batch-one",
    ))
    second, _ = upsert_candidate(make_candidate(
        "dedupe-batch-two",
        source_ref="gf:batch-two",
        source_url="https://example.com/batch-two",
    ))
    try:
        denied = client.post(
            "/api/candidates/batch-decide",
            json={
                "candidate_ids": [first.id, second.id],
                "decision": {"action": "promote", "media_format": "template_radar"},
            },
        )
        assert denied.status_code == 422

        res = client.post(
            "/api/candidates/batch-decide",
            json={
                "candidate_ids": [first.id, second.id, "missing-candidate"],
                "decision": {"action": "reject", "rejection_reason": "off_brand"},
            },
            headers={"Idempotency-Key": f"batch-test-{first.id}"},
        )
        assert res.status_code == 200, res.text
        results = {item["candidate_id"]: item for item in res.json()["results"]}
        assert results[first.id]["ok"] is True
        assert results[second.id]["ok"] is True
        assert results["missing-candidate"]["ok"] is False
        assert get_candidate(first.id).status == "rejected"
        assert get_candidate(second.id).rejection_reason == "off_brand"

        replay = client.post(
            "/api/candidates/batch-decide",
            json={
                "candidate_ids": [first.id, second.id, "missing-candidate"],
                "decision": {"action": "reject", "rejection_reason": "off_brand"},
            },
            headers={"Idempotency-Key": f"batch-test-{first.id}"},
        )
        assert replay.status_code == 200
        assert replay.headers.get("x-idempotent-replay") == "true"
        assert replay.json() == res.json()
    finally:
        cleanup_candidate(first.id)
        cleanup_candidate(second.id)


def test_crowdfunding_deadline_controls_candidate_expiry():
    from main import _idea_to_candidate

    idea = IdeaSuggestion(
        id="idea_ks_deadline",
        game_id="",
        game_name="Kickstarter",
        suggested_title="Ostatnie godziny na KS: Test Campaign",
        starter_notes="Zbiórka kończy się niedługo. Zostały 2 dni.\nLink: https://example.com/campaign",
        trigger_type="crowdfunding_alert",
        reasoning="Końcówka kampanii. Zostały 2 dni.\nLink: https://example.com/campaign",
        urgency="medium",
        confidence_score=0.9,
        source_ref="ks:test-deadline",
    )

    candidate = _idea_to_candidate(idea)
    expires_at = datetime.fromisoformat(candidate.expires_at.replace("Z", "+00:00"))
    hours_left = (expires_at - datetime.now(timezone.utc)).total_seconds() / 3600

    assert candidate.source_type == "crowdfunding"
    assert 46 <= hours_left <= 50
    assert candidate.source_url == "https://example.com/campaign"


def test_solo_community_trigger_maps_source_type_and_angle():
    from main import _idea_to_candidate

    candidate = _idea_to_candidate(IdeaSuggestion(
        id="idea_solo_mapping",
        game_id="167791",
        game_name="Terraforming Mars",
        suggested_title="Solo wariant według społeczności",
        starter_notes="Wątek o solo wariancie.\nLink: https://example.com/thread",
        trigger_type="solo_community_trend",
        reasoning="Dyskusja solo community.\nLink: https://example.com/thread",
        urgency="medium",
        source_ref="thread:solo-mapping",
    ))

    assert candidate.source_type == "solo_community"
    assert candidate.suggested_angle == "CRITICAL_PERSPECTIVE"
    assert candidate.relation_to_shelf == "owned"


def test_defer_and_needs_evidence_have_return_deadlines(client):
    candidate, _ = upsert_candidate(make_candidate("dedupe-api-defer"))
    try:
        res = client.post(
            f"/api/candidates/{candidate.id}/decide",
            json={"action": "defer", "defer_until": "2999-01-01T12:00:00+00:00"},
        )
        assert res.status_code == 200, res.text
        assert res.json()["candidate"]["status"] == "deferred"
        assert res.json()["candidate"]["defer_until"].startswith("2999-01-01")

        res = client.post(
            f"/api/candidates/{candidate.id}/decide",
            json={"action": "needs_evidence", "evidence_request": "Potwierdź, czy kampania ma tryb solo."},
        )
        assert res.status_code == 200, res.text
        body = res.json()["candidate"]
        assert body["status"] == "needs_evidence"
        assert body["evidence_owner"] == "system"
        assert body["evidence_due_at"]
    finally:
        cleanup_candidate(candidate.id)


def test_needs_evidence_returns_to_inbox_after_deadline(temp_db):
    candidate, _ = upsert_candidate(make_candidate("dedupe-evidence-due"), db_path=temp_db)
    update_candidate_fields(candidate.id, {
        "status": "needs_evidence",
        "evidence_request": "Potwierdź datę końca kampanii.",
        "evidence_owner": "system",
        "evidence_due_at": "2000-01-01T00:00:00+00:00",
    }, db_path=temp_db)

    rows = list_candidates(status="new", db_path=temp_db)
    assert any(item.id == candidate.id for item in rows)
    refreshed = get_candidate(candidate.id, db_path=temp_db)
    assert refreshed.status == "new"
    assert refreshed.evidence_request == "Potwierdź datę końca kampanii."
    assert refreshed.evidence_owner is None
    assert refreshed.evidence_due_at is None


def test_merge_candidate_consolidates_evidence(client):
    source, _ = upsert_candidate(make_candidate(
        "dedupe-merge-source",
        source_ref="gf:merge-source",
        source_url="https://example.com/campaign-a",
        title="Sygnał A",
    ))
    target, _ = upsert_candidate(make_candidate(
        "dedupe-merge-target",
        source_ref="gf:merge-target",
        source_url="https://example.com/campaign-b",
        title="Sygnał główny",
    ))
    try:
        res = client.post(
            f"/api/candidates/{source.id}/decide",
            json={"action": "merge", "target_candidate_id": target.id, "decision_note": "To samo wydarzenie."},
        )
        assert res.status_code == 200, res.text
        merged = get_candidate(source.id)
        consolidated = get_candidate(target.id)
        assert merged.status == "rejected"
        assert merged.rejection_reason == "duplicate"
        assert merged.merged_into_candidate_id == target.id
        assert any("Scalono dodatkowy sygnał" in item.text for item in consolidated.evidence_items)
    finally:
        cleanup_candidate(source.id)
        cleanup_candidate(target.id)


def test_editorial_context_contract_shape(client):
    res = client.get("/api/editorial/context")
    assert res.status_code == 200
    body = res.json()
    assert body["window_size"] == 14
    assert body["hard_rules"]["never_two_external_in_a_row"] is True
    for key in ("mix_counts", "recent_caption_briefs", "active_campaigns_due_7d", "cooldowns", "open_cards"):
        assert key in body


def test_threads_only_preflight_does_not_require_media(client):
    card = create_card(KanbanCardCreate(title="Threads-only validation"))
    post = create_post(
        PostCreate(
            kanban_card_id=card.id,
            publish_targets=["threads"],
            is_approved=True,
        )
    )
    post = update_post(post.id, PostUpdate(threads_caption="Krótki tekst na Threads.")) or post
    try:
        assert validate_publishable(post) == []
        res = client.get(f"/api/posts/{post.id}/preflight")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True
        assert "no media files supplied" not in body["blocking_issues"]

        from core.media_validator import validate_media_for_instagram
        assert "no media files supplied" not in validate_media_for_instagram([], ["threads"])["blocking_issues"]
        assert "no media files supplied" in validate_media_for_instagram([], ["facebook"])["blocking_issues"]
    finally:
        with db_session() as conn:
            conn.execute("DELETE FROM posts WHERE id = ?", (post.id,))
            conn.execute("DELETE FROM kanban_cards WHERE id = ?", (card.id,))


def test_radar_renderer_is_deterministic_4x5():
    composer = Composer4K()
    first = composer.render_radar("Ostatnie 48 godzin dużej kampanii solo", "KAMPANIA", game_title="Test Campaign")
    second = composer.render_radar("Ostatnie 48 godzin dużej kampanii solo", "KAMPANIA", game_title="Test Campaign")
    assert first.size == (1080, 1350)
    assert first.mode == "RGB"
    assert list(first.getdata()) == list(second.getdata())


def test_render_radar_endpoint_returns_upload_path(client, tmp_path):
    res = client.post(
        "/api/render/radar",
        json={"custom_title": "Test Campaign", "graphic_hook": "Kampania wchodzi w finał", "category": "crowdfunding"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["render_url"].startswith("/assets/uploads/radar_")
    path = Path(body["render_path"])
    assert path.exists()
    path.unlink(missing_ok=True)


def test_render_radar_truncates_oversized_hook():
    composer = Composer4K()
    img = composer.render_radar("x" * 5000, "KAMPANIA", game_title="Test Campaign")
    assert img.size == (1080, 1350)
    assert img.mode == "RGB"


def test_update_candidate_fields_rejects_unknown_columns(temp_db):
    candidate, _ = upsert_candidate(make_candidate("dedupe-unknown-column"), db_path=temp_db)
    with pytest.raises(ValueError, match="unsupported column"):
        update_candidate_fields(candidate.id, {"title = 'x' --": "boom"}, db_path=temp_db)
    assert get_candidate(candidate.id, db_path=temp_db).title == candidate.title


def test_list_candidates_filters_by_cluster_and_counts_by_statuses(temp_db):
    first, _ = upsert_candidate(
        make_candidate(
            "dedupe-cluster-a",
            source_ref="gf:cluster-a",
            source_url="https://example.com/cluster-a",
            cluster_id="cluster-1",
        ),
        db_path=temp_db,
    )
    second, _ = upsert_candidate(
        make_candidate(
            "dedupe-cluster-b",
            source_ref="gf:cluster-b",
            source_url="https://example.com/cluster-b",
            cluster_id="cluster-1",
        ),
        db_path=temp_db,
    )
    other, _ = upsert_candidate(
        make_candidate(
            "dedupe-cluster-c",
            source_ref="gf:cluster-c",
            source_url="https://example.com/cluster-c",
            cluster_id="cluster-2",
        ),
        db_path=temp_db,
    )
    cluster = list_candidates(cluster_id="cluster-1", db_path=temp_db)
    assert {item.id for item in cluster} == {first.id, second.id}
    assert other.id not in {item.id for item in cluster}
    assert count_candidates_by_statuses({"new"}, db_path=temp_db) >= 3
    assert count_candidates_by_statuses(set(), db_path=temp_db) == 0


def test_media_validator_rejects_unc_paths_and_warns_unknown_targets():
    from core.media_validator import validate_media_for_instagram

    unc = validate_media_for_instagram(["\\\\server\\share\\photo.jpg"], ["instagram"])
    assert any("invalid or disallowed media path" in issue for issue in unc["blocking_issues"])

    threads = validate_media_for_instagram([], ["threads", "bogus_target"])
    assert threads["blocking_issues"] == []
    assert any("unknown publish targets" in warning for warning in threads["warnings"])
