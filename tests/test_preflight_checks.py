"""Plan 068: preflight checklist rows (media, caption, threads, publisher).

``GET /api/posts/{id}/preflight`` exposes an additive ``checks`` list
(``{id, label, status, detail}`` with status ``ok|warn|error|skip``) plus a
``threads`` summary block. These tests pin the statuses for the main post
shapes so the UI rows stay truthful; existing response keys and the
approval/publish gating stay untouched.
"""
import json
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from main import app


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


@pytest.fixture
def client():
    return TestClient(app, headers=LOCAL_CLIENT_HEADERS)


def _create_card_and_post(client, title="Plan068 preflight checks"):
    res = client.post("/api/kanban", json={
        "title": title,
        "status": "ideas",
        "draft_notes": "notatki testowe",
    })
    assert res.status_code == 200, res.text
    card_id = res.json()["id"]

    board = client.get("/api/kanban").json()
    matching = [c for c in board["columns"]["ideas"] if c["id"] == card_id]
    assert len(matching) == 1
    return card_id, matching[0]["post"]["id"]


def _make_media_file():
    uploads = Path("assets/uploads")
    uploads.mkdir(parents=True, exist_ok=True)
    media_path = uploads / f"test_068_media_{uuid4().hex}.jpg"
    Image.new("RGB", (1080, 1350), (65, 105, 145)).save(media_path, format="JPEG", quality=90)
    return media_path


def _update_post(client, post_id, **fields):
    payload = dict(fields)
    if {"caption", "generated_caption", "threads_caption", "first_comment"} & set(fields):
        payload["base_caption_version"] = client.get(f"/api/posts/{post_id}").json()["caption_version"]
    res = client.put(f"/api/posts/{post_id}", json=payload)
    assert res.status_code == 200, res.text
    return res.json()


def _preflight(client, post_id):
    res = client.get(f"/api/posts/{post_id}/preflight")
    assert res.status_code == 200, res.text
    return res.json()


def _checks_by_id(data):
    checks = data["checks"]
    for check in checks:
        assert set(check) == {"id", "label", "status", "detail"}, check
        assert check["status"] in {"ok", "warn", "error", "skip"}
    return {check["id"]: check for check in checks}


def test_ig_post_checklist_all_ok(client):
    card_id, post_id = _create_card_and_post(client)
    media_path = _make_media_file()
    try:
        _update_post(
            client,
            post_id,
            caption="Test caption #planszowki #solo #bgg",
            generated_caption="Test caption #planszowki #solo #bgg",
            media_paths=[media_path.as_posix()],
            publish_targets=["instagram"],
        )
        data = _preflight(client, post_id)
        assert data["ok"] is True
        assert [c["id"] for c in data["checks"]] == ["media", "caption", "threads", "publisher"]

        checks = _checks_by_id(data)
        assert checks["media"]["status"] == "ok"
        assert checks["media"]["detail"] == "1 plik(ów) OK"
        assert checks["caption"]["status"] == "ok"
        assert "3/5 hashtagów" in checks["caption"]["detail"]
        assert checks["threads"]["status"] == "skip"
        assert checks["threads"]["detail"] == "Threads nie jest celem publikacji"
        assert checks["publisher"]["status"] == "skip"

        assert data["threads"] == {
            "in_targets": False,
            "threads_only": False,
            "has_caption": False,
            "char_count": 0,
            "hashtag_count": 0,
        }
        # Additive only: existing keys keep their shape.
        for key in ("blocking_issues", "warnings", "media_checks", "text_checks", "publisher"):
            assert key in data
    finally:
        client.delete(f"/api/kanban/{card_id}")
        media_path.unlink(missing_ok=True)


def test_publisher_check_handle_present_and_missing(client):
    card_id, post_id = _create_card_and_post(client, title="Plan068 publisher check")
    media_path = _make_media_file()
    publisher_name = f"Plan068 Publisher {uuid4().hex[:8]}"
    handle = "@plan068pub"
    pub_res = client.post("/api/publishers", json={
        "bgg_publisher_name": publisher_name,
        "ig_handle": handle,
        "is_verified": True,
    })
    assert pub_res.status_code == 200, pub_res.text
    pub_id = pub_res.json()["id"]
    try:
        card_res = client.put(f"/api/kanban/{card_id}", json={
            "game_ref": json.dumps({"name": "Test Game", "publishers": [publisher_name]}),
        })
        assert card_res.status_code == 200, card_res.text

        _update_post(
            client,
            post_id,
            caption=f"Test caption z {handle} #planszowki #solo #bgg",
            generated_caption=f"Test caption z {handle} #planszowki #solo #bgg",
            media_paths=[media_path.as_posix()],
            publish_targets=["instagram"],
        )
        data = _preflight(client, post_id)
        checks = _checks_by_id(data)
        assert checks["publisher"]["status"] == "ok"
        assert handle in checks["publisher"]["detail"]
        assert data["ok"] is True

        _update_post(
            client,
            post_id,
            caption="Test caption bez handle #planszowki #solo #bgg",
            generated_caption="Test caption bez handle #planszowki #solo #bgg",
        )
        data = _preflight(client, post_id)
        checks = _checks_by_id(data)
        # Missing handle stays a warning (never a new blocking rule).
        assert checks["publisher"]["status"] == "warn"
        assert handle in checks["publisher"]["detail"]
        assert "nie występuje" in checks["publisher"]["detail"]
        assert data["ok"] is True
    finally:
        client.delete(f"/api/kanban/{card_id}")
        client.delete(f"/api/publishers/{pub_id}")
        media_path.unlink(missing_ok=True)


def test_threads_multi_target_variants(client):
    card_id, post_id = _create_card_and_post(client, title="Plan068 multi-target threads")
    media_path = _make_media_file()
    try:
        _update_post(
            client,
            post_id,
            caption="Test caption #planszowki #solo #bgg",
            generated_caption="Test caption #planszowki #solo #bgg",
            media_paths=[media_path.as_posix()],
            publish_targets=["instagram", "threads"],
        )

        # No threads variant yet -> warning, never blocking.
        data = _preflight(client, post_id)
        checks = _checks_by_id(data)
        assert checks["threads"]["status"] == "warn"
        assert "Brak wariantu Threads" in checks["threads"]["detail"]
        assert data["threads"]["in_targets"] is True
        assert data["threads"]["has_caption"] is False
        assert data["ok"] is True

        # 120-char hashtag-free variant -> ok.
        variant_120 = "T" * 120
        _update_post(client, post_id, threads_caption=variant_120)
        data = _preflight(client, post_id)
        checks = _checks_by_id(data)
        assert checks["threads"]["status"] == "ok"
        assert "120/500" in checks["threads"]["detail"]
        assert data["threads"]["has_caption"] is True
        assert data["threads"]["char_count"] == 120
        assert data["threads"]["hashtag_count"] == 0

        # Hashtags in the threads variant -> warning.
        _update_post(client, post_id, threads_caption="Krótki wariant #planszowki")
        data = _preflight(client, post_id)
        checks = _checks_by_id(data)
        assert checks["threads"]["status"] == "warn"
        assert "Zawiera hashtagi (1)" in checks["threads"]["detail"]
        assert data["threads"]["hashtag_count"] == 1

        # 501-char variant -> threads row is an error, but for multi-target
        # posts validate_publishable only warns, so ``ok`` stays True.
        _update_post(client, post_id, threads_caption="T" * 501)
        data = _preflight(client, post_id)
        checks = _checks_by_id(data)
        assert checks["threads"]["status"] == "error"
        assert "Przekracza 500 znaków" in checks["threads"]["detail"]
        assert data["ok"] is True
        assert any("Wariant Threads przekracza 500 znaków" in w for w in data["warnings"])
    finally:
        client.delete(f"/api/kanban/{card_id}")
        media_path.unlink(missing_ok=True)


def test_threads_only_post_checklist(client):
    card_id, post_id = _create_card_and_post(client, title="Plan068 threads-only")
    try:
        threads_text = "Krótki tekst na Threads."
        _update_post(
            client,
            post_id,
            threads_caption=threads_text,
            publish_targets=["threads"],
        )
        data = _preflight(client, post_id)
        assert data["ok"] is True
        checks = _checks_by_id(data)
        assert checks["media"]["status"] == "ok"
        assert "Threads-only" in checks["media"]["detail"]
        # Caption row falls back to the threads variant, matching
        # validate_publishable's threads-only caption selection.
        assert checks["caption"]["status"] == "ok"
        assert checks["threads"]["status"] == "ok"
        assert f"{len(threads_text)}/500" in checks["threads"]["detail"]
        assert data["threads"] == {
            "in_targets": True,
            "threads_only": True,
            "has_caption": True,
            "char_count": len(threads_text),
            "hashtag_count": 0,
        }
    finally:
        client.delete(f"/api/kanban/{card_id}")


def test_caption_missing_and_too_many_hashtags(client):
    card_id, post_id = _create_card_and_post(client, title="Plan068 caption errors")
    media_path = _make_media_file()
    try:
        _update_post(
            client,
            post_id,
            caption="",
            generated_caption="",
            media_paths=[media_path.as_posix()],
            publish_targets=["instagram"],
        )
        data = _preflight(client, post_id)
        checks = _checks_by_id(data)
        assert checks["caption"]["status"] == "error"
        assert "Brak treści podpisu" in checks["caption"]["detail"]
        assert data["ok"] is False

        _update_post(
            client,
            post_id,
            caption="Test #a #b #c #d #e #f",
            generated_caption="Test #a #b #c #d #e #f",
        )
        data = _preflight(client, post_id)
        checks = _checks_by_id(data)
        assert checks["caption"]["status"] == "error"
        assert "Za dużo hashtagów (6/5)" in checks["caption"]["detail"]
        assert data["ok"] is False
    finally:
        client.delete(f"/api/kanban/{card_id}")
        media_path.unlink(missing_ok=True)
