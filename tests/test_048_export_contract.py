"""Plan 048: export package contract — story 9:16 derivation from feed render.

Covers:
- story PNG derived (center-crop) when the post has a feed image
- metadata.json carries story_derived_from_feed=true in that case
- no story file and no flag when the post has no image at all
- explicit story_image_path still wins over derivation (no flag)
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


@pytest.fixture
def feed_image_file():
    uploads = Path("assets/uploads")
    uploads.mkdir(parents=True, exist_ok=True)
    path = uploads / f"test_048_feed_{uuid4().hex}.jpg"
    Image.new("RGB", (1080, 1350), (70, 110, 150)).save(path, format="JPEG", quality=90)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def _make_post(client, thumbnail_url=None):
    res = client.post("/api/kanban", json={
        "title": "Export contract test",
        "status": "ideas",
        "draft_notes": "notatki testowe",
    })
    assert res.status_code == 200
    card_id = res.json()["id"]

    board = client.get("/api/kanban").json()
    matching = [c for c in board["columns"]["ideas"] if c["id"] == card_id]
    assert len(matching) == 1
    post_id = matching[0]["post"]["id"]

    update = {
        "caption": "Test caption #planszowki",
        "generated_caption": "Test caption",
        "base_caption_version": client.get(f"/api/posts/{post_id}").json()["caption_version"],
    }
    if thumbnail_url:
        update["thumbnail_url"] = thumbnail_url
    upd = client.put(f"/api/posts/{post_id}", json=update)
    assert upd.status_code == 200
    # Approval is best-effort here (it may validate media presence); the export
    # endpoint itself does not require approval.
    client.put(f"/api/posts/{post_id}/approve", json={"is_approved": True})
    return card_id, post_id


def test_story_derived_from_feed_when_image_present(client, feed_image_file):
    card_id, post_id = _make_post(client, thumbnail_url=feed_image_file.as_posix())
    try:
        res = client.post("/api/export/post", json={"post_id": post_id})
        assert res.status_code == 200
        folder = Path(res.json()["folder"])

        story_file = folder / "render_story_9x16.png"
        assert story_file.exists(), "story PNG should be derived from the feed render"

        meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
        assert meta.get("story_derived_from_feed") is True

        # derived story: 9:16-ish aspect (center-crop), never upscaled beyond 1080x1920
        with Image.open(story_file) as img:
            w, h = img.size
        assert w <= 1080 and h <= 1920
        assert abs((w / h) - (9 / 16)) < 0.02
    finally:
        client.delete(f"/api/kanban/{card_id}")


def test_no_story_and_no_flag_when_no_image(client):
    card_id, post_id = _make_post(client)
    try:
        res = client.post("/api/export/post", json={"post_id": post_id})
        assert res.status_code == 200
        folder = Path(res.json()["folder"])

        assert not (folder / "render_story_9x16.png").exists(), "no feed image -> no story derivation"
        meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
        assert "story_derived_from_feed" not in meta
    finally:
        client.delete(f"/api/kanban/{card_id}")


def test_explicit_story_path_wins_over_derivation(client, feed_image_file):
    story_src = Path("assets/uploads") / f"test_048_story_{uuid4().hex}.png"
    Image.new("RGB", (720, 1280), (200, 30, 30)).save(story_src)

    card_id, post_id = _make_post(client, thumbnail_url=feed_image_file.as_posix())
    try:
        res = client.post("/api/export/post", json={
            "post_id": post_id,
            "story_image_path": story_src.as_posix(),
        })
        assert res.status_code == 200
        folder = Path(res.json()["folder"])
        assert (folder / "render_story_9x16.png").exists()
        meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
        assert meta.get("story_derived_from_feed") is not True
    finally:
        client.delete(f"/api/kanban/{card_id}")
        story_src.unlink(missing_ok=True)
