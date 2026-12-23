"""Plan 072: card quick actions backend contract.

- PUT /api/kanban/{id} syncs post.publish_targets when media_format changes
  (threads_only -> ["threads"], away from threads_only while targets are
  ["threads"] -> ["instagram"], multi-target untouched);
- POST /api/kanban/{id}/duplicate accepts an optional {"mode": "draft" |
  "radar"} body; default is byte-for-byte legacy behaviour and radar clones a
  template_radar/photo draft with the copied graphic_hook.
"""

import pytest
from fastapi.testclient import TestClient

from main import app
from services.auth import reset_agent_quotas, set_agent_access_enabled

LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}
AGENT_TOKEN = "ag_test_" + "q" * 40


@pytest.fixture
def client():
    test_client = TestClient(app, headers=LOCAL_CLIENT_HEADERS)
    try:
        yield test_client
    finally:
        test_client.close()


@pytest.fixture
def agent_client(monkeypatch):
    monkeypatch.setenv("AGENT_API_TOKEN", AGENT_TOKEN)
    set_agent_access_enabled(True)
    reset_agent_quotas()
    test_client = TestClient(app, headers={"Authorization": f"Bearer {AGENT_TOKEN}"})
    try:
        yield test_client
    finally:
        test_client.close()
        reset_agent_quotas()


@pytest.fixture
def card_cleanup(client):
    card_ids = []
    yield card_ids
    for card_id in reversed(card_ids):
        client.delete(f"/api/kanban/{card_id}")


def _create_card(http, title, **extra):
    payload = {"title": title, "status": "ideas", **extra}
    res = http.post("/api/kanban", json=payload)
    assert res.status_code == 200, res.text
    return res.json()


def test_put_threads_only_syncs_publish_targets_and_preflight(client, card_cleanup):
    card = _create_card(client, "Threads-only quick action", draft_notes="Notatka robocza")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]
    assert card["post"]["publish_targets"] == ["instagram"]

    res = client.put(
        f"/api/kanban/{card['id']}",
        json={"media_format": "threads_only", "recommended_format": "threads"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["media_format"] == "threads_only"
    assert body["recommended_format"] == "threads"
    assert body["post"]["publish_targets"] == ["threads"]

    version = client.get(f"/api/posts/{post_id}").json()["caption_version"]
    caption_update = client.put(
        f"/api/posts/{post_id}",
        json={
            "base_caption_version": version,
            "threads_caption": "Krótki tekst na Threads.",
        },
    )
    assert caption_update.status_code == 200, caption_update.text

    preflight = client.get(f"/api/posts/{post_id}/preflight")
    assert preflight.status_code == 200, preflight.text
    pf = preflight.json()
    media_check = next(check for check in pf["checks"] if check["id"] == "media")
    assert media_check["status"] == "ok", media_check
    assert not any("Brak mediów do publikacji" in issue for issue in pf["blocking_issues"])
    assert not any("no media files supplied" in issue for issue in pf["blocking_issues"])

    audit = client.get(f"/api/posts/{post_id}/audit-log")
    assert audit.status_code == 200, audit.text
    updated_events = [
        event for event in audit.json()["events"]
        if event["action"] == "card_updated" and "publish_targets" in event["changed_fields"]
    ]
    assert updated_events, "publish_targets sync must be visible in the audit log"
    assert updated_events[0]["before_state"]["publish_targets"] == ["instagram"]
    assert updated_events[0]["after_state"]["publish_targets"] == ["threads"]


def test_put_media_format_away_from_threads_only_restores_instagram(client, card_cleanup):
    card = _create_card(client, "Revert threads-only sync card")
    card_cleanup.append(card["id"])

    threads = client.put(f"/api/kanban/{card['id']}", json={"media_format": "threads_only"})
    assert threads.status_code == 200, threads.text
    assert threads.json()["post"]["publish_targets"] == ["threads"]

    # Updates without media_format must not touch publish_targets.
    title_only = client.put(f"/api/kanban/{card['id']}", json={"title": "Nowy tytuł"})
    assert title_only.status_code == 200, title_only.text
    assert title_only.json()["post"]["publish_targets"] == ["threads"]

    reverted = client.put(f"/api/kanban/{card['id']}", json={"media_format": "own_photo"})
    assert reverted.status_code == 200, reverted.text
    assert reverted.json()["media_format"] == "own_photo"
    assert reverted.json()["post"]["publish_targets"] == ["instagram"]


def test_multi_target_publish_targets_are_not_overwritten(client, card_cleanup):
    card = _create_card(client, "Multi-target publish card")
    card_cleanup.append(card["id"])
    post_id = card["post"]["id"]

    targets_update = client.put(
        f"/api/posts/{post_id}", json={"publish_targets": ["instagram", "threads"]}
    )
    assert targets_update.status_code == 200, targets_update.text
    assert targets_update.json()["publish_targets"] == ["instagram", "threads"]

    res = client.put(f"/api/kanban/{card['id']}", json={"media_format": "own_photo"})
    assert res.status_code == 200, res.text
    assert res.json()["post"]["publish_targets"] == ["instagram", "threads"]


def test_agent_can_set_threads_only_on_draft_but_not_on_approved_card(
    agent_client, client, card_cleanup
):
    draft = _create_card(agent_client, "Agent threads-only draft")
    card_cleanup.append(draft["id"])

    allowed = agent_client.put(
        f"/api/kanban/{draft['id']}",
        json={"media_format": "threads_only", "recommended_format": "threads"},
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["media_format"] == "threads_only"
    assert allowed.json()["post"]["publish_targets"] == ["threads"]

    approved_card = _create_card(client, "Approved threads-only target", status="approved")
    card_cleanup.append(approved_card["id"])

    forbidden = agent_client.put(
        f"/api/kanban/{approved_card['id']}", json={"media_format": "threads_only"}
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"]
    assert (
        client.get(f"/api/posts/{approved_card['post']['id']}").json()["publish_targets"]
        == ["instagram"]
    )

    admin_ok = client.put(
        f"/api/kanban/{approved_card['id']}", json={"media_format": "threads_only"}
    )
    assert admin_ok.status_code == 200, admin_ok.text
    assert admin_ok.json()["post"]["publish_targets"] == ["threads"]


def test_duplicate_default_mode_is_unchanged(client, card_cleanup):
    source = _create_card(
        client,
        "Duplicate default source",
        draft_notes="Notatka źródłowa",
        graphic_hook="Hook tylko dla radaru",
    )
    card_cleanup.append(source["id"])

    res = client.post(f"/api/kanban/{source['id']}/duplicate")
    assert res.status_code == 200, res.text
    copy = res.json()
    card_cleanup.append(copy["id"])
    assert copy["id"] != source["id"]
    assert copy["title"] == "Duplicate default source (kopia)"
    assert copy["status"] == "ideas"
    assert copy["media_format"] is None
    assert copy["recommended_format"] is None
    assert copy["graphic_hook"] is None
    assert copy["post"]["draft_notes"] == "Notatka źródłowa"
    assert copy["post"]["is_approved"] is False
    assert copy["post"]["media_paths"] == []

    explicit = client.post(
        f"/api/kanban/{source['id']}/duplicate", json={"mode": "draft"}
    )
    assert explicit.status_code == 200, explicit.text
    explicit_copy = explicit.json()
    card_cleanup.append(explicit_copy["id"])
    assert explicit_copy["title"] == "Duplicate default source (kopia)"
    assert explicit_copy["media_format"] is None


def test_duplicate_radar_mode_clones_template_radar(client, card_cleanup):
    source = _create_card(
        client,
        "Radar source",
        content_angle="CROWDFUNDING_PICK",
        angle_ref="gf:test-campaign",
        media_format="own_photo",
        recommended_format="reels",
        graphic_hook="Kampania wchodzi w finał",
        draft_notes="Notatka źródłowa",
    )
    card_cleanup.append(source["id"])
    source_post_id = source["post"]["id"]
    version = client.get(f"/api/posts/{source_post_id}").json()["caption_version"]
    post_update = client.put(
        f"/api/posts/{source_post_id}",
        json={
            "base_caption_version": version,
            "caption": "Opis główny",
            "generated_caption": "Wygenerowany opis",
            "threads_caption": "Krótki opis Threads",
            "first_comment": "Link w komentarzu",
            "hook_type": "situational",
        },
    )
    assert post_update.status_code == 200, post_update.text

    res = client.post(f"/api/kanban/{source['id']}/duplicate", json={"mode": "radar"})
    assert res.status_code == 200, res.text
    copy = res.json()
    card_cleanup.append(copy["id"])
    assert copy["id"] != source["id"]
    assert copy["title"] == "Radar source (Radar)"
    assert copy["status"] == "ideas"
    assert copy["media_format"] == "template_radar"
    assert copy["recommended_format"] == "photo"
    assert copy["graphic_hook"] == "Kampania wchodzi w finał"
    assert copy["content_angle"] == "CROWDFUNDING_PICK"
    assert copy["angle_ref"] == "gf:test-campaign"

    copy_post = copy["post"]
    assert copy_post["draft_notes"] == "Notatka źródłowa"
    assert copy_post["caption"] == "Opis główny"
    assert copy_post["generated_caption"] == "Wygenerowany opis"
    assert copy_post["threads_caption"] == "Krótki opis Threads"
    assert copy_post["first_comment"] == "Link w komentarzu"
    assert copy_post["hook_type"] == "situational"
    assert copy_post["is_approved"] is False
    assert copy_post["media_paths"] == []
    assert copy_post["scheduled_for"] is None

    invalid = client.post(f"/api/kanban/{source['id']}/duplicate", json={"mode": "bogus"})
    assert invalid.status_code == 422


def test_duplicate_radar_idempotency_replays_and_rejects_mode_mismatch(client, card_cleanup):
    source = _create_card(client, "Radar idempotency source")
    card_cleanup.append(source["id"])

    radar_key = {"Idempotency-Key": "quick-actions-radar-key-1"}
    first = client.post(
        f"/api/kanban/{source['id']}/duplicate", json={"mode": "radar"}, headers=radar_key
    )
    assert first.status_code == 200, first.text
    first_copy = first.json()
    card_cleanup.append(first_copy["id"])
    assert first_copy["title"] == "Radar idempotency source (Radar)"

    replay = client.post(
        f"/api/kanban/{source['id']}/duplicate", json={"mode": "radar"}, headers=radar_key
    )
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("X-Idempotent-Replay") == "true"
    assert replay.json()["id"] == first_copy["id"]

    mismatch = client.post(f"/api/kanban/{source['id']}/duplicate", headers=radar_key)
    assert mismatch.status_code == 409

    draft_key = {"Idempotency-Key": "quick-actions-draft-key-1"}
    draft_first = client.post(
        f"/api/kanban/{source['id']}/duplicate", json={"mode": "draft"}, headers=draft_key
    )
    assert draft_first.status_code == 200, draft_first.text
    draft_copy = draft_first.json()
    card_cleanup.append(draft_copy["id"])
    assert draft_copy["title"] == "Radar idempotency source (kopia)"

    draft_replay = client.post(
        f"/api/kanban/{source['id']}/duplicate", headers=draft_key
    )
    assert draft_replay.status_code == 200, draft_replay.text
    assert draft_replay.headers.get("X-Idempotent-Replay") == "true"
    assert draft_replay.json()["id"] == draft_copy["id"]
