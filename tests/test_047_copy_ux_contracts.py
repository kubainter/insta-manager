"""Plan 047: copy/UX microfixes — backend contracts the frontend relies on.

The plan is frontend-only; these tests pin the API response shapes the new UI
consumes so a future backend drift breaks loudly instead of silently blanking
the preflight checklist or the dry-run timestamp formatting:

- ``GET /api/posts/{id}/preflight`` exposes ``media_checks.items[]`` with
  per-file ``{index, path, ok, issues, warnings}`` plus ``text_checks`` and
  ``publisher`` blocks.
- ``POST /api/posts/{id}/dry-run`` returns ``ran_at`` as an ISO-8601 UTC
  timestamp parseable by the UI's ``formatDateTimeWithSeconds`` (i.e. a shape
  ``new Date(...)`` understands: ISO with timezone marker).
"""
import re
from datetime import datetime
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


def _make_post_with_media(client):
    """Card + post with one valid 4:5 JPEG attached."""
    res = client.post("/api/kanban", json={
        "title": "Plan047 contract test",
        "status": "ideas",
        "draft_notes": "notatki testowe",
    })
    assert res.status_code == 200
    card_id = res.json()["id"]

    board = client.get("/api/kanban").json()
    matching = [c for c in board["columns"]["ideas"] if c["id"] == card_id]
    assert len(matching) == 1
    post_id = matching[0]["post"]["id"]

    uploads = Path("assets/uploads")
    uploads.mkdir(parents=True, exist_ok=True)
    media_path = uploads / f"test_047_media_{uuid4().hex}.jpg"
    Image.new("RGB", (1080, 1350), (65, 105, 145)).save(media_path, format="JPEG", quality=90)

    upd = client.put(f"/api/posts/{post_id}", json={
        "base_caption_version": client.get(f"/api/posts/{post_id}").json()["caption_version"],
        "caption": "Test caption #planszowki #solo #bgg",
        "generated_caption": "Test caption #planszowki #solo #bgg",
        "media_paths": [media_path.as_posix()],
    })
    assert upd.status_code == 200
    return card_id, post_id, media_path


def test_preflight_media_checks_items_shape(client):
    card_id, post_id, media_path = _make_post_with_media(client)
    try:
        res = client.get(f"/api/posts/{post_id}/preflight")
        assert res.status_code == 200
        data = res.json()

        # The checklist UI renders preflightData.media_checks.items verbatim.
        assert "media_checks" in data
        items = data["media_checks"].get("items")
        assert isinstance(items, list) and len(items) == 1
        item = items[0]
        for key in ("index", "path", "ok", "issues", "warnings"):
            assert key in item, f"media_checks.items[0] missing '{key}'"
        assert isinstance(item["issues"], list)
        assert isinstance(item["warnings"], list)
        assert item["ok"] is True

        # Compact summary row fields the checklist composes from.
        assert "text_checks" in data and "blocking_issues" in data["text_checks"]
        assert "publisher" in data and "checked" in data["publisher"]
    finally:
        client.delete(f"/api/kanban/{card_id}")
        media_path.unlink(missing_ok=True)


def test_preflight_media_item_marks_invalid_file(client):
    card_id, post_id, media_path = _make_post_with_media(client)
    try:
        # Point the post at a nonexistent file — the item must flip to ok=false
        # with a human-readable issue (the UI renders ✕ + message per file).
        bogus = (media_path.parent / "test_047_missing_file.jpg").as_posix()
        upd = client.put(f"/api/posts/{post_id}", json={"media_paths": [bogus]})
        assert upd.status_code == 200

        res = client.get(f"/api/posts/{post_id}/preflight")
        assert res.status_code == 200
        items = res.json()["media_checks"]["items"]
        assert len(items) == 1
        assert items[0]["ok"] is False
        assert items[0]["issues"], "invalid file must carry a per-item issue message"
    finally:
        client.delete(f"/api/kanban/{card_id}")
        media_path.unlink(missing_ok=True)


def test_dry_run_ran_at_is_iso_utc(client):
    card_id, post_id, media_path = _make_post_with_media(client)
    try:
        res = client.post(f"/api/posts/{post_id}/dry-run")
        assert res.status_code == 200
        data = res.json()

        ran_at = data.get("ran_at")
        assert ran_at, "dry-run must return ran_at"
        # ISO-8601 parseable (same shape audit-log timestamps use — the UI
        # formats both through one formatter).
        parsed = datetime.fromisoformat(ran_at.replace("Z", "+00:00"))
        assert parsed.tzinfo is not None, "ran_at must carry a timezone marker"
        assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", ran_at)
    finally:
        client.delete(f"/api/kanban/{card_id}")
        media_path.unlink(missing_ok=True)
