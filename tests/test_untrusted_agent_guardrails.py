import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import main
from core.db import claim_due_scheduled_posts, get_post
from main import app
from services.auth import reset_agent_quotas, set_agent_access_enabled
from services.scheduler import execute_publish_pipeline


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}
AGENT_TOKEN = "ag_test_" + "b" * 40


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
def media_factory():
    """Creates real JPEGs under assets/uploads and removes them after the test."""
    created = []

    def make_image(width=1080, height=1350):
        uploads = Path("assets/uploads")
        uploads.mkdir(parents=True, exist_ok=True)
        path = uploads / f"test_guardrail_{uuid4().hex}.jpg"
        Image.new("RGB", (width, height), (65, 105, 145)).save(path, format="JPEG", quality=90)
        created.append(path)
        return path

    yield make_image

    for path in created:
        path.unlink(missing_ok=True)


@pytest.fixture
def card_cleanup(admin_client):
    card_ids = []
    yield card_ids
    for card_id in reversed(card_ids):
        admin_client.delete(f"/api/kanban/{card_id}")


def _media_path(path: Path) -> str:
    return path.as_posix()


def _create_card(client, title="Guardrail test card", status="ideas"):
    res = client.post("/api/kanban", json={"title": title, "status": status})
    assert res.status_code == 200
    return res.json()


def _assert_forbidden(calls):
    failures = []
    for label, call in calls:
        res = call()
        if res.status_code != 403:
            failures.append(f"{label}: expected 403, got {res.status_code} ({res.text[:160]})")
    assert not failures, "\n".join(failures)


def test_agent_can_create_edit_and_move_within_working_stages(
    agent_client, media_factory, card_cleanup
):
    created = agent_client.post("/api/kanban", json={
        "title": "Agent working draft",
        "status": "ideas",
    })
    assert created.status_code == 200
    card = created.json()
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]

    image = media_factory()
    fake_author_stamp = "2000-01-01T00:00:00+00:00"
    updated = agent_client.put(f"/api/posts/{post_id}", json={
        "base_caption_version": agent_client.get(f"/api/posts/{post_id}").json()["caption_version"],
        "caption": "Roboczy opis od asystenta. #planszowki",
        "media_paths": [_media_path(image)],
        "operator_note": "Kadr i opis są gotowe do sprawdzenia przez operatora.",
        "operator_note_author": "admin",
        "operator_note_at": fake_author_stamp,
        "handoff_state": "ready_for_review",
    })
    assert updated.status_code == 200
    updated_post = updated.json()
    assert updated_post["operator_note_author"] == "agent"
    assert updated_post["operator_note_at"]
    assert updated_post["operator_note_at"] != fake_author_stamp
    assert updated_post["handoff_state"] == "ready_for_review"

    for stage in ("preparing", "studio"):
        moved = agent_client.post(f"/api/kanban/{card['id']}/move", json={
            "status": stage,
            "column_order": 0,
        })
        assert moved.status_code == 200
        assert moved.json()["status"] == stage

    dry_run = agent_client.post(f"/api/posts/{post_id}/dry-run")
    assert dry_run.status_code == 200
    dry_body = dry_run.json()
    assert dry_body["actor"] == "agent"
    assert dry_body["ok"] is True
    assert dry_body["blocking_issues"] == []
    assert dry_body["token_check"]["ok"] is True


def test_agent_blocked_from_approve_publish_schedule_delete_and_admin_routes(
    agent_client, admin_client, card_cleanup
):
    card = _create_card(admin_client, "Privileged route target")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]
    card_id = card["id"]

    pub = admin_client.post("/api/publishers", json={
        "bgg_publisher_name": "Guardrail Publisher",
        "ig_handle": "guardrail_publisher",
    })
    assert pub.status_code == 200
    pub_id = pub.json()["id"]

    sig = admin_client.post("/api/signatures", json={
        "name": "Guardrail signature",
        "content": "Tekst stopki",
        "kind": "caption",
    })
    assert sig.status_code == 200
    sig_id = sig.json()["id"]

    csv_bytes = b"objectid,objectname\n99998,Guardrail Game\n"
    try:
        _assert_forbidden([
            ("approve", lambda: agent_client.put(f"/api/posts/{post_id}/approve", json={"is_approved": True})),
            ("publish", lambda: agent_client.post(f"/api/posts/{post_id}/publish", json={})),
            ("schedule", lambda: agent_client.post(f"/api/posts/{post_id}/schedule", json={"scheduled_for": "2030-01-01T12:00:00"})),
            ("unschedule", lambda: agent_client.delete(f"/api/posts/{post_id}/schedule")),
            ("postpone", lambda: agent_client.post(f"/api/kanban/{card_id}/postpone", json={"hours": 24})),
            ("delete card", lambda: agent_client.delete(f"/api/kanban/{card_id}")),
            ("create publisher", lambda: agent_client.post("/api/publishers", json={"bgg_publisher_name": "Agent Publisher", "ig_handle": "agent_publisher"})),
            ("update publisher", lambda: agent_client.put(f"/api/publishers/{pub_id}", json={"notes": "agent edit"})),
            ("verify publisher", lambda: agent_client.put(f"/api/publishers/{pub_id}/verify", json={"is_verified": True})),
            ("delete publisher", lambda: agent_client.delete(f"/api/publishers/{pub_id}")),
            ("create signature", lambda: agent_client.post("/api/signatures", json={"name": "Agent sig", "content": "x", "kind": "caption"})),
            ("update signature", lambda: agent_client.put(f"/api/signatures/{sig_id}", json={"content": "agent edit"})),
            ("delete signature", lambda: agent_client.delete(f"/api/signatures/{sig_id}")),
            ("collection upload", lambda: agent_client.post("/api/collection/upload-csv", files={"file": ("guardrail.csv", csv_bytes, "text/csv")})),
            ("collection sync", lambda: agent_client.post("/api/collection/sync", json={})),
            ("persona refresh", lambda: agent_client.post("/api/persona/refresh")),

            ("persona refresh status", lambda: agent_client.get("/api/persona/refresh-status")),
            ("copy provider", lambda: agent_client.put("/api/copy/provider", json={"provider": "openrouter"})),
            ("export post", lambda: agent_client.post("/api/export/post", json={"post_id": post_id})),
            ("meta status", lambda: agent_client.get("/api/meta/status")),
            ("meta metrics", lambda: agent_client.get("/api/meta/metrics")),
            ("health services", lambda: agent_client.get("/api/health/services")),
            ("health llm", lambda: agent_client.get("/api/health/llm")),
            ("revert", lambda: agent_client.post(f"/api/posts/{post_id}/revert/not-a-real-event")),
            ("admin reconcile", lambda: agent_client.post("/api/admin/reconcile-links")),
            ("agent access", lambda: agent_client.post("/api/auth/agent-access", json={"enabled": False})),
        ])
    finally:
        admin_client.delete(f"/api/publishers/{pub_id}")
        admin_client.delete(f"/api/signatures/{sig_id}")


def test_agent_cannot_move_to_approved_or_tamper_after_approval(
    agent_client, admin_client, media_factory, card_cleanup
):
    card = _create_card(agent_client, "Approval tamper target")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]
    image = media_factory()
    original_caption = "Oryginalny opis zatwierdzony przez operatora."

    update = agent_client.put(f"/api/posts/{post_id}", json={
        "base_caption_version": agent_client.get(f"/api/posts/{post_id}").json()["caption_version"],
        "caption": original_caption,
        "media_paths": [_media_path(image)],
    })
    assert update.status_code == 200

    approve = admin_client.put(f"/api/posts/{post_id}/approve", json={"is_approved": True})
    assert approve.status_code == 200

    tamper_post = agent_client.put(f"/api/posts/{post_id}", json={"caption": "Podmieniony opis"})
    assert tamper_post.status_code == 403
    tamper_card = agent_client.put(f"/api/kanban/{card['id']}", json={"title": "Podmieniony tytuł"})
    assert tamper_card.status_code == 403

    current = admin_client.get(f"/api/posts/{post_id}")
    assert current.status_code == 200
    assert current.json()["caption"] == original_caption
    assert current.json()["is_approved"] is True

    unapproved = _create_card(admin_client, "Unapproved move gate target")
    card_cleanup.append(unapproved["id"])
    move = admin_client.post(f"/api/kanban/{unapproved['id']}/move", json={
        "status": "approved",
        "column_order": 0,
    })
    assert move.status_code == 422
    assert any("Zatwierd" in issue for issue in move.json()["detail"])


def test_agent_cannot_smuggle_is_approved_in_post_update(agent_client, admin_client, card_cleanup):
    card = _create_card(agent_client, "Approval smuggle target")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]

    res = agent_client.put(f"/api/posts/{post_id}", json={"is_approved": True})
    assert res.status_code == 403
    assert "zastrzeżone" in res.json()["detail"].lower()

    current = admin_client.get(f"/api/posts/{post_id}")
    assert current.status_code == 200
    assert current.json()["is_approved"] is False


def test_content_edit_auto_unapproves_post(admin_client, media_factory, card_cleanup):
    card = _create_card(admin_client, "Auto unapprove target")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]
    image = media_factory()

    update = admin_client.put(f"/api/posts/{post_id}", json={
        "base_caption_version": admin_client.get(f"/api/posts/{post_id}").json()["caption_version"],
        "caption": "Opis gotowy do zatwierdzenia.",
        "media_paths": [_media_path(image)],
    })
    assert update.status_code == 200
    approve = admin_client.put(f"/api/posts/{post_id}/approve", json={"is_approved": True})
    assert approve.status_code == 200
    assert approve.json()["is_approved"] is True

    edited = admin_client.put(f"/api/posts/{post_id}", json={
        "base_caption_version": admin_client.get(f"/api/posts/{post_id}").json()["caption_version"],
        "caption": "Opis zmieniony po zatwierdzeniu.",
    })
    assert edited.status_code == 200
    assert edited.json()["is_approved"] is False

    board = admin_client.get("/api/kanban")
    assert board.status_code == 200
    studio_cards = board.json()["columns"]["studio"]
    assert any(item["id"] == card["id"] for item in studio_cards)

    audit = admin_client.get(f"/api/posts/{post_id}/audit-log")
    assert audit.status_code == 200
    events = audit.json()["events"]
    auto_events = [event for event in events if event["action"] == "auto_unapproved_on_edit"]
    assert auto_events
    assert auto_events[0]["actor_role"] == "admin"
    assert auto_events[0]["after_state"]["is_approved"] is False


def test_path_traversal_and_svg_upload_rejected(admin_client):
    traversal_process = admin_client.post("/api/photo/process-preview", json={
        "image_path": "../../main.py",
        "aspect_ratio": "4:5",
    })
    assert traversal_process.status_code in (400, 403)

    traversal_mockup = admin_client.post("/api/copy/render-mockup", json={
        "caption": "Testowy opis",
        "image_path": "../../main.py",
    })
    assert traversal_mockup.status_code in (400, 403)

    svg_upload = admin_client.post(
        "/api/photo/upload",
        files={"file": ("evil.svg", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", "image/svg+xml")},
    )
    assert svg_upload.status_code == 400

    fake_image = admin_client.post(
        "/api/photo/upload",
        files={"file": ("fake.jpg", b"<html><script>alert(1)</script></html>", "image/jpeg")},
    )
    assert fake_image.status_code == 400


def test_agent_llm_quota_enforced(agent_client, admin_client, monkeypatch):
    reset_agent_quotas()
    monkeypatch.setenv("AGENT_LLM_HOURLY_LIMIT", "2")

    async def fake_generate_hooks(request):
        return SimpleNamespace(
            hooks={"situational": "Krótki hak testowy."},
            slop_score=0,
            flagged_phrases=[],
        )

    monkeypatch.setattr(main.llm_copywriter, "generate_hooks", fake_generate_hooks)
    payload = {"notes": "W piątej rundzie brakło mi jednego tytanu na ocean, a potwór wszedł w korytarz."}

    try:
        first = agent_client.post("/api/copy/hooks", json=payload)
        second = agent_client.post("/api/copy/hooks", json=payload)
        third = agent_client.post("/api/copy/hooks", json=payload)
        assert first.status_code == 200
        assert second.status_code == 200
        assert third.status_code == 429

        admin_res = admin_client.post("/api/copy/hooks", json=payload)
        assert admin_res.status_code == 200
    finally:
        reset_agent_quotas()


def test_pre_approval_media_gate_blocks_bad_aspect_ratio(admin_client, media_factory, card_cleanup):
    card = _create_card(admin_client, "Media gate target")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]

    bad_image = media_factory(width=1000, height=300)
    update_bad = admin_client.put(f"/api/posts/{post_id}", json={
        "base_caption_version": admin_client.get(f"/api/posts/{post_id}").json()["caption_version"],
        "caption": "Opis ze zdjęciem o złych proporcjach.",
        "media_paths": [_media_path(bad_image)],
    })
    assert update_bad.status_code == 200

    rejected = admin_client.put(f"/api/posts/{post_id}/approve", json={"is_approved": True})
    assert rejected.status_code == 422
    detail = rejected.json()["detail"]
    assert any("aspect ratio" in issue.lower() for issue in detail)

    good_image = media_factory(width=1080, height=1350)
    update_good = admin_client.put(f"/api/posts/{post_id}", json={
        "media_paths": [_media_path(good_image)],
    })
    assert update_good.status_code == 200

    approved = admin_client.put(f"/api/posts/{post_id}/approve", json={"is_approved": True})
    assert approved.status_code == 200
    assert approved.json()["is_approved"] is True


def test_is_test_card_never_publishes_live(admin_client, media_factory, card_cleanup, monkeypatch):
    card = _create_card(admin_client, "Dry-run safety target")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]
    image = media_factory()

    update = admin_client.put(f"/api/posts/{post_id}", json={
        "base_caption_version": admin_client.get(f"/api/posts/{post_id}").json()["caption_version"],
        "caption": "Karta testowa do lokalnej symulacji.",
        "media_paths": [_media_path(image)],
        "is_test": True,
    })
    assert update.status_code == 200
    approve = admin_client.put(f"/api/posts/{post_id}/approve", json={"is_approved": True})
    assert approve.status_code == 200

    past_date = "2000-01-01T00:00:00+00:00"
    scheduled = admin_client.post(f"/api/posts/{post_id}/schedule", json={"scheduled_for": past_date})
    assert scheduled.status_code == 200

    now_iso = datetime.now(timezone.utc).isoformat()
    claimed = claim_due_scheduled_posts(now_iso=now_iso)
    assert post_id not in {post.id for post in claimed}

    class SentinelPublisher:
        def __init__(self):
            self.calls = 0

        async def upload_media_container(self, *args, **kwargs):
            self.calls += 1
            raise AssertionError("Meta publisher must not be called for a test card")

    sentinel = SentinelPublisher()
    post = get_post(post_id)
    assert post is not None
    with pytest.raises(RuntimeError, match="Karta testowa"):
        asyncio.run(execute_publish_pipeline(
            post,
            sentinel,
            post.caption or "",
            _media_path(image),
            False,
            False,
        ))
    assert sentinel.calls == 0

    meta_calls = []

    async def forbidden_meta_call(*args, **kwargs):
        meta_calls.append((args, kwargs))
        raise AssertionError("dry-run must not call Meta")

    monkeypatch.setattr(main.meta_publisher, "upload_media_container", forbidden_meta_call)
    monkeypatch.setattr(main.meta_publisher, "publish_post", forbidden_meta_call)

    dry_run = admin_client.post(f"/api/posts/{post_id}/dry-run")
    assert dry_run.status_code == 200
    assert dry_run.json()["ok"] is True
    assert meta_calls == []


def test_audit_log_records_agent_edits_and_admin_can_revert(agent_client, admin_client, card_cleanup):
    card = _create_card(agent_client, "Audit revert target")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]

    original_caption = "Pierwotny opis roboczy."
    changed_caption = "Opis zmieniony przez asystenta."
    first = agent_client.put(f"/api/posts/{post_id}", json={"base_caption_version": agent_client.get(f"/api/posts/{post_id}").json()["caption_version"], "caption": original_caption})
    assert first.status_code == 200
    second = agent_client.put(f"/api/posts/{post_id}", json={"base_caption_version": agent_client.get(f"/api/posts/{post_id}").json()["caption_version"], "caption": changed_caption})
    assert second.status_code == 200

    audit = admin_client.get(f"/api/posts/{post_id}/audit-log")
    assert audit.status_code == 200
    events = audit.json()["events"]
    matching = [
        event for event in events
        if event["action"] == "post_updated" and event["after_state"].get("caption") == changed_caption
    ]
    assert matching
    event = matching[0]
    assert event["actor_role"] == "agent"
    assert event["before_state"]["caption"] == original_caption
    assert event["after_state"]["caption"] == changed_caption

    reverted = admin_client.post(f"/api/posts/{post_id}/revert/{event['id']}")
    assert reverted.status_code == 200
    body = reverted.json()
    assert body["caption"] == original_caption
    assert body["is_approved"] is False

    current = admin_client.get(f"/api/posts/{post_id}")
    assert current.status_code == 200
    assert current.json()["caption"] == original_caption
    assert current.json()["is_approved"] is False


def test_auth_me_exposes_non_consuming_agent_quotas(agent_client, monkeypatch):
    first = agent_client.get("/api/auth/me")
    assert first.status_code == 200
    quotas = first.json()["quotas"]
    assert quotas["llm"]["remaining"] == 30
    assert quotas["upload"]["remaining"] == 40

    second = agent_client.get("/api/auth/me")
    assert second.status_code == 200
    assert second.json()["quotas"]["llm"]["remaining"] == 30
    assert second.json()["quotas"]["upload"]["remaining"] == 40

    # Plan 063: notes rejected by deterministic validation never reach an LLM,
    # so they must not consume a quota slot.
    rejected = agent_client.post("/api/copy/hooks", json={"notes": "za mało słów"})
    assert rejected.status_code == 400

    after_reject = agent_client.get("/api/auth/me")
    assert after_reject.status_code == 200
    assert after_reject.json()["quotas"]["llm"]["remaining"] == 30
    assert after_reject.json()["quotas"]["upload"]["remaining"] == 40

    async def fake_generate_hooks(request):
        return SimpleNamespace(
            hooks={"situational": "Krótki hak testowy."},
            slop_score=0,
            flagged_phrases=[],
        )

    monkeypatch.setattr(main.llm_copywriter, "generate_hooks", fake_generate_hooks)

    valid = agent_client.post(
        "/api/copy/hooks",
        json={"notes": "W piątej rundzie brakło mi jednego tytanu na ocean, a potwór wszedł w korytarz."},
    )
    assert valid.status_code == 200

    after = agent_client.get("/api/auth/me")
    assert after.status_code == 200
    assert after.json()["quotas"]["llm"]["remaining"] == 29
    assert after.json()["quotas"]["upload"]["remaining"] == 40


def test_dry_run_blocked_for_agent_on_approved_and_for_all_on_published(
    agent_client, admin_client, media_factory, card_cleanup
):
    from core.db import move_card, update_post
    from core.models import PostUpdate

    card = _create_card(agent_client, "Dry-run approval lock target")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]
    image = media_factory()

    update = agent_client.put(f"/api/posts/{post_id}", json={
        "base_caption_version": agent_client.get(f"/api/posts/{post_id}").json()["caption_version"],
        "caption": "Roboczy opis gotowy do zatwierdzenia. #planszowki",
        "media_paths": [_media_path(image)],
    })
    assert update.status_code == 200

    approved = admin_client.put(f"/api/posts/{post_id}/approve", json={"is_approved": True})
    assert approved.status_code == 200

    agent_dry_run = agent_client.post(f"/api/posts/{post_id}/dry-run")
    assert agent_dry_run.status_code == 403

    updated = update_post(post_id, PostUpdate(publish_status="published"))
    assert updated is not None
    admin_card_update_post_published = admin_client.put(
        f"/api/kanban/{card['id']}", json={"title": "Zmiana po opublikowaniu posta"}
    )
    assert admin_card_update_post_published.status_code == 409
    moved = move_card(card["id"], "published", 0)
    assert moved is not None

    agent_published_dry_run = agent_client.post(f"/api/posts/{post_id}/dry-run")
    assert agent_published_dry_run.status_code == 403
    admin_published_dry_run = admin_client.post(f"/api/posts/{post_id}/dry-run")
    assert admin_published_dry_run.status_code == 409

    admin_update = admin_client.put(f"/api/posts/{post_id}", json={"caption": "Zmiana po publikacji"})
    assert admin_update.status_code == 409
    agent_update = agent_client.put(f"/api/posts/{post_id}", json={"caption": "Agent po publikacji"})
    assert agent_update.status_code == 403

    admin_card_update = admin_client.put(f"/api/kanban/{card['id']}", json={"title": "Zmiana po publikacji"})
    assert admin_card_update.status_code == 409


def test_agent_can_read_bgg_resolve(agent_client, monkeypatch):
    async def fake_resolve(bgg_id):
        return {"bgg_id": bgg_id, "name": "Feed the Kraken", "year_published": 2022}

    monkeypatch.setattr(main.bgg_client, "resolve_game_geekdo", fake_resolve)
    res = agent_client.get("/api/bgg/resolve", params={"bgg_id": "12345"})
    assert res.status_code == 200
    assert res.json()["name"] == "Feed the Kraken"


def test_agent_can_read_publishers_but_cannot_mutate(agent_client, admin_client):
    listed = agent_client.get("/api/publishers")
    assert listed.status_code == 200
    assert isinstance(listed.json()["publishers"], list)

    verified_listed = agent_client.get("/api/publishers?verified_only=1")
    assert verified_listed.status_code == 200
    assert isinstance(verified_listed.json()["publishers"], list)

    pubs = listed.json()["publishers"]
    if pubs:
        pub_id = pubs[0]["id"]
    else:
        created = admin_client.post("/api/publishers", json={
            "bgg_publisher_name": "RBAC Probe Publisher",
            "ig_handle": "@rbacprobe",
        })
        assert created.status_code == 200
        pub_id = created.json()["id"]

    _assert_forbidden([
        ("POST /api/publishers", lambda: agent_client.post("/api/publishers", json={
            "bgg_publisher_name": "Agent Smuggled Publisher",
            "ig_handle": "@agentsmuggle",
        })),
        ("PUT /api/publishers/{id}/verify", lambda: agent_client.put(
            f"/api/publishers/{pub_id}/verify", json={"is_verified": True}
        )),
        ("PUT /api/publishers/{id}", lambda: agent_client.put(
            f"/api/publishers/{pub_id}", json={"ig_handle": "@agenttamper"}
        )),
        ("DELETE /api/publishers/{id}", lambda: agent_client.delete(f"/api/publishers/{pub_id}")),
    ])


def test_agent_can_create_card_with_is_test_true_from_start(agent_client, card_cleanup):
    res = agent_client.post("/api/kanban", json={
        "title": "[TEST] Karta od startu",
        "status": "ideas",
        "draft_notes": "Test lifecycle — nie publikować na żywo.",
        "is_test": True,
    })

    assert res.status_code == 200, res.text
    card = res.json()
    card_cleanup.append(card["id"])
    assert card["post"] is not None
    assert card["post"]["is_test"] is True

    board = agent_client.get("/api/kanban")
    assert board.status_code == 200
    ideas = board.json()["columns"]["ideas"]
    matching = [item for item in ideas if item["id"] == card["id"]]
    assert matching and matching[0]["post"]["is_test"] is True


@pytest.mark.asyncio
async def test_scheduler_records_audit_event_on_scheduled_publish(tmp_path, monkeypatch):
    from datetime import timedelta

    from contracts.meta_publisher import MediaUploadResult, PublishResult
    from core.db import create_card, create_post, init_db, list_post_audit_events, set_post_schedule
    from core.models import KanbanCardCreate, PostCreate
    from services.meta_publisher_impl import MetaPublisher
    from services.scheduler import PublishScheduler

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr("services.scheduler.PublishScheduler._daily_token_check", _noop)
    monkeypatch.setattr("services.scheduler.send_alert", _noop)

    class FakePublisher(MetaPublisher):
        def __init__(self):
            super().__init__(access_token="t", ig_user_id="ig")

        async def upload_media_container(self, media, caption, is_carousel=False, media_type=None):
            return MediaUploadResult(media_id="cnt_1", container_id="cnt_1")

        async def publish_post(self, container_id, is_approved, scheduled_publish_time=None, is_video=False):
            return PublishResult(
                external_id="media_audit_1",
                permalink="https://instagram.com/p/audit1",
                published_at="2026-09-20T12:00:00+00:00",
            )

    db_file = tmp_path / "scheduler_audit.db"
    init_db(db_file)
    card = create_card(KanbanCardCreate(title="Sched audit"), db_path=db_file)
    post = create_post(
        PostCreate(kanban_card_id=card.id, media_paths=["a.png"], is_approved=True),
        db_path=db_file,
    )
    due_iso = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    set_post_schedule(post.id, due_iso, db_path=db_file)

    scheduler = PublishScheduler(FakePublisher(), db_path=db_file, interval_s=999)
    published = await scheduler.tick()

    assert published == [post.id]
    events = list_post_audit_events(post.id, db_path=db_file)
    publish_events = [event for event in events if event.action == "publish"]
    assert len(publish_events) == 1
    event = publish_events[0]
    assert event.actor_role == "system"
    assert event.card_id == card.id
    assert event.after_state["publish_status"] == "published"
    assert event.after_state["external_id"] == "media_audit_1"
    assert event.after_state["card_status"] == "published"


@pytest.mark.asyncio
async def test_scheduler_records_publish_failed_audit_event(tmp_path, monkeypatch):
    from datetime import timedelta

    from core.db import create_card, create_post, init_db, list_post_audit_events, set_post_schedule
    from core.models import KanbanCardCreate, PostCreate
    from services.meta_publisher_impl import MetaPublisher, MetaPublisherError
    from services.scheduler import PublishScheduler

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr("services.scheduler.PublishScheduler._daily_token_check", _noop)
    monkeypatch.setattr("services.scheduler.send_alert", _noop)

    class FailPublisher(MetaPublisher):
        def __init__(self):
            super().__init__(access_token="t", ig_user_id="ig")

        async def upload_media_container(self, media, caption, is_carousel=False, media_type=None):
            raise MetaPublisherError("brak tokenu")

    db_file = tmp_path / "scheduler_audit_failed.db"
    init_db(db_file)
    card = create_card(KanbanCardCreate(title="Sched audit fail"), db_path=db_file)
    post = create_post(
        PostCreate(kanban_card_id=card.id, media_paths=["a.png"], is_approved=True),
        db_path=db_file,
    )
    due_iso = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    set_post_schedule(post.id, due_iso, db_path=db_file)

    scheduler = PublishScheduler(FailPublisher(), db_path=db_file, interval_s=999)
    published = await scheduler.tick()

    assert published == []
    events = list_post_audit_events(post.id, db_path=db_file)
    failure_events = [event for event in events if event.action == "publish_failed"]
    assert len(failure_events) == 1
    event = failure_events[0]
    assert event.actor_role == "system"
    assert event.card_id == card.id
    assert event.after_state["publish_status"] == "failed"
    assert event.after_state["publish_error"] == "brak tokenu"


@pytest.mark.asyncio
async def test_scheduler_audit_write_failure_does_not_corrupt_published_post(tmp_path, monkeypatch):
    from datetime import timedelta

    from contracts.meta_publisher import MediaUploadResult, PublishResult
    from core.db import create_card, create_post, init_db, set_post_schedule
    from core.models import KanbanCardCreate, PostCreate
    from services.meta_publisher_impl import MetaPublisher
    from services.scheduler import PublishScheduler

    async def _noop(*args, **kwargs):
        return None

    def _broken_audit(*args, **kwargs):
        raise RuntimeError("audit db locked")

    monkeypatch.setattr("services.scheduler.PublishScheduler._daily_token_check", _noop)
    monkeypatch.setattr("services.scheduler.send_alert", _noop)
    monkeypatch.setattr("services.scheduler.append_post_audit_event", _broken_audit)

    class FakePublisher(MetaPublisher):
        def __init__(self):
            super().__init__(access_token="t", ig_user_id="ig")

        async def upload_media_container(self, media, caption, is_carousel=False, media_type=None):
            return MediaUploadResult(media_id="cnt_audit_failure", container_id="cnt_audit_failure")

        async def publish_post(self, container_id, is_approved, scheduled_publish_time=None, is_video=False):
            return PublishResult(
                external_id="media_audit_failure",
                permalink="https://instagram.com/p/auditfailure",
                published_at="2026-09-20T12:00:00+00:00",
            )

    db_file = tmp_path / "scheduler_audit_write_failure.db"
    init_db(db_file)
    card = create_card(KanbanCardCreate(title="Sched audit write failure"), db_path=db_file)
    post = create_post(
        PostCreate(kanban_card_id=card.id, media_paths=["a.png"], is_approved=True),
        db_path=db_file,
    )
    due_iso = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    set_post_schedule(post.id, due_iso, db_path=db_file)

    scheduler = PublishScheduler(FakePublisher(), db_path=db_file, interval_s=999)
    published = await scheduler.tick()

    assert published == [post.id]
    refreshed = get_post(post.id, db_path=db_file)
    assert refreshed.publish_status == "published"
    assert refreshed.publish_error is None
    assert refreshed.external_id == "media_audit_failure"


@pytest.mark.asyncio
async def test_scheduler_records_publish_failed_audit_for_missed_grace(tmp_path, monkeypatch):
    from datetime import timedelta

    from core.db import create_card, create_post, init_db, list_post_audit_events, set_post_schedule
    from core.models import KanbanCardCreate, PostCreate
    from services.meta_publisher_impl import MetaPublisher
    from services.scheduler import PublishScheduler

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr("services.scheduler.PublishScheduler._daily_token_check", _noop)
    monkeypatch.setattr("services.scheduler.send_alert", _noop)

    db_file = tmp_path / "scheduler_missed_grace.db"
    init_db(db_file)
    card = create_card(KanbanCardCreate(title="Sched missed grace"), db_path=db_file)
    post = create_post(
        PostCreate(kanban_card_id=card.id, media_paths=["a.png"], is_approved=True),
        db_path=db_file,
    )
    due_iso = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    set_post_schedule(post.id, due_iso, db_path=db_file)

    scheduler = PublishScheduler(MetaPublisher(), db_path=db_file, interval_s=999)
    scheduler.missed_grace_s = 60
    published = await scheduler.tick()

    assert published == []
    refreshed = get_post(post.id, db_path=db_file)
    assert refreshed.publish_status == "failed"
    assert "Post pominięty" in refreshed.publish_error
    events = list_post_audit_events(post.id, db_path=db_file)
    failure_events = [event for event in events if event.action == "publish_failed"]
    assert len(failure_events) == 1
    assert failure_events[0].actor_role == "system"
    assert failure_events[0].after_state["publish_status"] == "failed"


def test_dry_run_blocked_for_agent_on_card_level_schedule(agent_client, card_cleanup):
    from core.db import update_card
    from core.models import KanbanCardUpdate

    card = _create_card(agent_client, "Dry-run card schedule lock target")
    card_cleanup.append(card["id"])
    updated = update_card(
        card["id"],
        KanbanCardUpdate(scheduled_for="2099-01-01T12:00:00+00:00"),
    )
    assert updated is not None

    res = agent_client.post(f"/api/posts/{card['post']['id']}/dry-run")
    assert res.status_code == 403


def test_idempotency_key_prevents_duplicate_card_creation_and_rejects_payload_mismatch(
    agent_client, card_cleanup
):
    payload = {"title": "Idempotency guardrail card", "status": "ideas", "is_test": True}

    first = agent_client.post("/api/kanban", json=payload, headers={"Idempotency-Key": "test-key-1"})
    assert first.status_code == 200, first.text
    first_card = first.json()
    card_cleanup.append(first_card["id"])
    assert "x-idempotent-replay" not in {k.lower() for k in first.headers.keys()}

    replay = agent_client.post("/api/kanban", json=payload, headers={"Idempotency-Key": "test-key-1"})
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("X-Idempotent-Replay") == "true"
    assert replay.json()["id"] == first_card["id"]

    board = agent_client.get("/api/kanban")
    assert board.status_code == 200
    ideas = board.json()["columns"]["ideas"]
    matching = [item for item in ideas if item["title"] == "Idempotency guardrail card"]
    assert len(matching) == 1

    mismatch = agent_client.post(
        "/api/kanban",
        json={"title": "Idempotency guardrail card CHANGED", "status": "ideas", "is_test": True},
        headers={"Idempotency-Key": "test-key-1"},
    )
    assert mismatch.status_code == 409


def test_idempotency_key_replays_duplicate_endpoint(agent_client, card_cleanup):
    source = _create_card(agent_client, "Duplicate idempotency source")
    card_cleanup.append(source["id"])

    first = agent_client.post(
        f"/api/kanban/{source['id']}/duplicate", headers={"Idempotency-Key": "dup-key-1"}
    )
    assert first.status_code == 200, first.text
    first_copy = first.json()
    card_cleanup.append(first_copy["id"])

    replay = agent_client.post(
        f"/api/kanban/{source['id']}/duplicate", headers={"Idempotency-Key": "dup-key-1"}
    )
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("X-Idempotent-Replay") == "true"
    assert replay.json()["id"] == first_copy["id"]

    no_key = agent_client.post(f"/api/kanban/{source['id']}/duplicate")
    assert no_key.status_code == 200, no_key.text
    card_cleanup.append(no_key.json()["id"])
    assert no_key.json()["id"] != first_copy["id"]
