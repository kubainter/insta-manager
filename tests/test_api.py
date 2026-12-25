import time
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import main
from main import app


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


@pytest.fixture
def client():
    return TestClient(app, headers=LOCAL_CLIENT_HEADERS)


@pytest.fixture
def untrusted_client():
    return TestClient(app)


@pytest.fixture
def valid_upload_image():
    """Creates one real feed-legal JPEG in the upload root and cleans it up."""
    uploads = Path("assets/uploads")
    uploads.mkdir(parents=True, exist_ok=True)
    path = uploads / f"test_valid_{uuid4().hex}.jpg"
    Image.new("RGB", (1080, 1350), (70, 110, 150)).save(path, format="JPEG", quality=90)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def _uploads_api_path(path: Path) -> str:
    return path.as_posix()


def test_mutating_api_requires_local_client_header(untrusted_client, client):
    payload = {"title": "Trust boundary test", "status": "ideas"}

    rejected = untrusted_client.post("/api/kanban", json=payload)
    assert rejected.status_code == 403

    accepted = client.post("/api/kanban", json=payload)
    assert accepted.status_code == 200
    client.delete(f"/api/kanban/{accepted.json()['id']}")


def test_readonly_api_and_non_api_mutations_do_not_require_header(untrusted_client):
    assert untrusted_client.get("/api/kanban").status_code == 200

    # There are no mutating non-API product routes in scope; this static/media
    # path must fail for routing reasons, not because of the API boundary.
    res = untrusted_client.post("/media/once/not-a-token")
    assert res.status_code != 403


def test_cors_preflight_rejects_hostile_origin(untrusted_client):
    res = untrusted_client.options(
        "/api/kanban",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "X-Insta-Manager-Client",
        },
    )
    allow_origin = res.headers.get("access-control-allow-origin", "")
    assert allow_origin not in {"*", "https://evil.example"}


def test_api_kanban_flow(client):
    # 1. Get initial board
    res = client.get("/api/kanban")
    assert res.status_code == 200
    data = res.json()
    assert "columns" in data
    assert "ideas" in data["columns"]

    # 2. Create card
    create_res = client.post("/api/kanban", json={
        "title": "API Test Idea",
        "status": "ideas"
    })
    assert create_res.status_code == 200
    card = create_res.json()
    card_id = card["id"]

    # 3. Move card to studio
    move_res = client.post(f"/api/kanban/{card_id}/move", json={
        "status": "studio",
        "column_order": 0
    })
    assert move_res.status_code == 200
    assert move_res.json()["status"] == "studio"

    # 4. Postpone card (+24h)
    postpone_res = client.post(f"/api/kanban/{card_id}/postpone", json={"hours": 24})
    assert postpone_res.status_code == 200
    assert postpone_res.json()["postpone_count"] == 1

    # 5. Delete card
    del_res = client.delete(f"/api/kanban/{card_id}")
    assert del_res.status_code == 200
    assert del_res.json()["deleted"] is True


def test_api_collection_and_radar(client):
    # List collection
    res = client.get("/api/collection")
    assert res.status_code == 200
    games = res.json()["games"]
    assert len(games) > 0

    # Search
    search_res = client.get("/api/collection?query=Terraform")
    assert search_res.status_code == 200
    found = search_res.json()["games"]
    assert any("Terraform" in g["name"] for g in found)

    # Radar
    radar_res = client.get("/api/radar/hotness")
    assert radar_res.status_code == 200
    assert "hotness" in radar_res.json()


def test_api_copy_endpoints(client):
    # Validate
    val_res = client.post("/api/copy/validate", json={"notes": "krótka"})
    assert val_res.status_code == 200
    assert val_res.json()["is_valid"] is False

    valid_notes = "W piątej rundzie brakło mi 1 tytanu na ocean, a potwór wszedł w korytarz."
    # Hooks
    hooks_res = client.post("/api/copy/hooks", json={"notes": valid_notes})
    assert hooks_res.status_code == 200
    hooks_payload = hooks_res.json()
    hooks = hooks_payload["hooks"]
    assert "situational" in hooks
    assert "diversity_warnings" in hooks_payload
    assert "max_hook_similarity" in hooks_payload

    # Compose
    compose_res = client.post("/api/copy/compose", json={
        "notes": valid_notes,
        "hook_variant": "situational"
    })
    assert compose_res.status_code == 200
    comp_data = compose_res.json()
    assert 3 <= int(comp_data["hashtag_count"]) <= 5
    # Plan 040: Threads variant is hashtag-free by server-side contract
    assert "#" not in comp_data["threads_caption"]


def test_api_publishers_endpoints(client):
    res = client.get("/api/publishers")
    assert res.status_code == 200
    pubs = res.json()["publishers"]
    assert len(pubs) > 0

    # Verify endpoint
    first_pub = pubs[0]
    ver_res = client.put(f"/api/publishers/{first_pub['id']}/verify", json={"is_verified": True})
    assert ver_res.status_code == 200
    assert ver_res.json()["is_verified"] is True

    # verified_only=1 must exclude unverified rows but keep verified ones
    unique_name = f"Unverified Probe {uuid4().hex[:8]}"
    create_res = client.post("/api/publishers", json={
        "bgg_publisher_name": unique_name,
        "ig_handle": "@unverifiedprobe",
        "is_verified": False,
    })
    assert create_res.status_code == 200
    try:
        filtered = client.get("/api/publishers?verified_only=1")
        assert filtered.status_code == 200
        filtered_pubs = filtered.json()["publishers"]
        assert all(p["is_verified"] for p in filtered_pubs)
        assert unique_name not in {p["bgg_publisher_name"] for p in filtered_pubs}
        assert len(filtered_pubs) > 0
    finally:
        client.delete(f"/api/publishers/{create_res.json()['id']}")


def test_api_photo_upload_validation(client):
    # 1. Zero-byte file upload must return 400
    res_empty = client.post(
        "/api/photo/upload",
        files={"file": ("empty.jpg", b"", "image/jpeg")}
    )
    assert res_empty.status_code == 400
    assert "empty" in res_empty.json()["detail"].lower()

    # 2. Corrupt non-image bytes must return 400
    res_corrupt = client.post(
        "/api/photo/upload",
        files={"file": ("corrupt.jpg", b"not a valid image content at all", "image/jpeg")}
    )
    assert res_corrupt.status_code == 400
    assert "invalid image format" in res_corrupt.json()["detail"].lower()


def test_api_photo_process_traversal_rejection(client):
    # Attempt path traversal
    res = client.post("/api/photo/process-preview", json={
        "image_path": "../../Windows/System32/drivers/etc/hosts",
        "aspect_ratio": "4:5"
    })
    assert res.status_code in (400, 403, 404)


def test_api_photo_auto_plan_and_final_dims(client):
    """auto-plan returns ImageEnhancementPlan-shaped fields + sidecar;
    process-final downscales to the 1080px feed width."""
    from core.photo_engine import safe_cv2_write

    uploads = Path("assets/uploads")
    uploads.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(2)
    # Portrait 1350x2400 -> 4:5 crop is 1350x1687 -> must downscale to 1080x1350
    img = np.clip(rng.normal(90, 40, (2400, 1350, 3)), 0, 255).astype(np.uint8)
    src = safe_cv2_write(uploads / "test_plan_src.jpg", img)
    sidecar = uploads / "test_plan_src.plan.json"
    produced = []
    try:
        res = client.post("/api/photo/auto-plan", json={
            "image_path": str(src), "aspect_ratio": "4:5",
        })
        assert res.status_code == 200
        plan = res.json()["plan"]
        assert len(plan["crop_box_normalized"]) == 4
        assert "denoise_strength" in plan and "color_temperature_shift" in plan
        assert sidecar.exists()

        res2 = client.post("/api/photo/process-final", json={
            "image_path": str(src), "aspect_ratio": "4:5",
            "denoise_strength": 0, "wb_shift": -10,
        })
        assert res2.status_code == 200
        out = res2.json()
        produced.append(uploads / Path(out["file_path"]).name)
        assert out["width"] == 1080
        assert out["height"] == 1350

        # auto-plan rejects paths outside assets/uploads even inside workspace
        res3 = client.post("/api/photo/auto-plan", json={
            "image_path": "requirements.txt",
        })
        assert res3.status_code == 400
    finally:
        src.unlink(missing_ok=True)
        sidecar.unlink(missing_ok=True)
        for p in produced:
            p.unlink(missing_ok=True)


def test_api_kanban_rejects_empty_title(client):
    res = client.post("/api/kanban", json={
        "title": "   ",
        "status": "ideas"
    })
    assert res.status_code == 422


def test_api_root_and_frontend_bundle(client):
    res = client.get("/")
    assert res.status_code == 200
    assert "text/html" in res.headers["content-type"]
    assert '<script type="module" src="/static/dist/app.bundle.js?v=' in res.text


def test_static_frontend_bundle_is_compressed_and_cached(client):
    res = client.get("/static/dist/app.bundle.js", headers={"Accept-Encoding": "gzip"})
    assert res.status_code == 200
    assert res.headers.get("content-encoding") == "gzip"
    assert "max-age=3600" in (res.headers.get("cache-control") or "")


def test_api_upload_csv(client):
    csv_content = """objectid,objectname,own,yearpublished,avgweight,average,version_publishers
99999,"Frosthaven_Test",1,2022,4.3,8.7,"Cephalofair Games"
"""
    res = client.post(
        "/api/collection/upload-csv",
        files={"file": ("test_collection.csv", csv_content.encode("utf-8"), "text/csv")}
    )
    assert res.status_code == 200
    assert res.json()["imported_count"] == 1

    # Verify game is now in collection
    game_res = client.get("/api/collection/99999")
    assert game_res.status_code == 200
    assert game_res.json()["name"] == "Frosthaven_Test"
    
    # Cleanup to not pollute main DB
    from core.db import get_connection, DEFAULT_DB_PATH
    with get_connection(DEFAULT_DB_PATH) as conn:
        conn.execute("DELETE FROM board_games WHERE id = '99999'")


def test_api_copy_render_mockup(client):
    res = client.post(
        "/api/copy/render-mockup",
        json={
            "caption": "Testowy post na IG! #botangrasam",
            "game_id": None,
            "image_path": None,
        }
    )
    assert res.status_code == 200
    data = res.json()
    assert "mockup_url" in data
    assert data["mockup_url"].endswith(".png")


def test_api_kanban_post_integration_and_export(client, valid_upload_image):
    # 1. Create card with draft_notes and board_game_id
    res = client.post("/api/kanban", json={
        "title": "Integrated Post Workflow",
        "status": "ideas",
        "draft_notes": "Genialna partia solo w Nemesis, królowa pokonana w ostatnim ruchu!"
    })
    assert res.status_code == 200
    card = res.json()
    card_id = card["id"]

    # 2. Get kanban board and verify linked post exists with draft_notes
    board_res = client.get("/api/kanban")
    assert board_res.status_code == 200
    columns = board_res.json()["columns"]
    matching = [c for c in columns["ideas"] if c["id"] == card_id]
    assert len(matching) == 1
    post = matching[0]["post"]
    assert post is not None
    assert post["draft_notes"] == "Genialna partia solo w Nemesis, królowa pokonana w ostatnim ruchu!"
    post_id = post["id"]

    # 3. Simulate Studio / Copywriter saving thumbnail and generated caption
    thumb_path = _uploads_api_path(valid_upload_image)
    update_res = client.put(f"/api/posts/{post_id}", json={
        "base_caption_version": client.get(f"/api/posts/{post_id}").json()["caption_version"],
        "thumbnail_url": thumb_path,
        "generated_caption": "Czy warto grać w Nemesis solo? Moje wrażenia! #nemesis #gryplanszowe",
        "caption": "Czy warto grać w Nemesis solo? Moje wrażenia! #nemesis #gryplanszowe",
        "hook_type": "situational"
    })
    assert update_res.status_code == 200
    updated_post = update_res.json()
    assert updated_post["thumbnail_url"] == thumb_path
    assert updated_post["hook_type"] == "situational"

    # 4. Approve post -> Card status moves to 'approved'
    approve_res = client.put(f"/api/posts/{post_id}/approve", json={"is_approved": True})
    assert approve_res.status_code == 200
    assert approve_res.json()["is_approved"] is True

    # Verify card status is now approved
    board_res2 = client.get("/api/kanban")
    approved_cards = [c for c in board_res2.json()["columns"]["approved"] if c["id"] == card_id]
    assert len(approved_cards) == 1

    # 5. Export post -> Creates package and moves card to 'scheduled'
    export_res = client.post("/api/export/post", json={
        "post_id": post_id
    })
    assert export_res.status_code == 200
    exp_data = export_res.json()
    assert "folder" in exp_data
    assert "caption" in exp_data

    # Verify card status is now scheduled
    board_res3 = client.get("/api/kanban")
    scheduled_cards = [c for c in board_res3.json()["columns"]["scheduled"] if c["id"] == card_id]
    assert len(scheduled_cards) == 1

    # Cleanup
    client.delete(f"/api/kanban/{card_id}")


def test_api_card_returns_full_dict_with_post_and_draft_notes_update(client):
    # 1. Create a card with draft_notes and NO game assigned initially
    create_res = client.post("/api/kanban", json={
        "title": "Solo Journey Without Game",
        "status": "ideas",
        "draft_notes": "Pierwsze wrażenia: gra solo niesamowicie wciągająca, klimat 10/10."
    })
    assert create_res.status_code == 200
    card_dict = create_res.json()
    card_id = card_dict["id"]

    # Verify that the response immediately includes the linked post with draft_notes
    assert "post" in card_dict
    assert card_dict["post"]["draft_notes"] == "Pierwsze wrażenia: gra solo niesamowicie wciągająca, klimat 10/10."
    post_id = card_dict["post"]["id"]

    # 2. Update card: assign board_game_id and update draft_notes in a single PUT /api/kanban/{id}
    update_res = client.put(f"/api/kanban/{card_id}", json={
        "board_game_id": "167791",
        "draft_notes": "Zaktualizowana notatka: pokonano bossa w 6. rundzie!"
    })
    assert update_res.status_code == 200
    updated_card = update_res.json()
    assert updated_card["board_game_id"] == "167791"
    assert "board_game" in updated_card
    assert updated_card["board_game"]["name"] == "Terraformacja Marsa"
    assert updated_card["post"]["draft_notes"] == "Zaktualizowana notatka: pokonano bossa w 6. rundzie!"

    # 3. Verify get_post_by_card endpoint also reflects the updated draft notes
    post_res = client.get(f"/api/posts/by-card/{card_id}")
    assert post_res.status_code == 200
    assert post_res.json()["draft_notes"] == "Zaktualizowana notatka: pokonano bossa w 6. rundzie!"

    # 4. Clean up
    client.delete(f"/api/kanban/{card_id}")


# ============================================================
# Kanban state-machine gates + publish pre-flight (PR-1/PR-2)
# ============================================================

def _make_publishable_post(client, image_path: Path):
    """Creates a card + post ready for publish; returns (card_id, post_id)."""
    create_res = client.post("/api/kanban", json={"title": "Publishable post"})
    card_id = create_res.json()["id"]
    post_id = create_res.json()["post"]["id"]
    update_res = client.put(f"/api/posts/{post_id}", json={
        "base_caption_version": client.get(f"/api/posts/{post_id}").json()["caption_version"],
        "caption": "Solidna partia solo! #botangrasam",
        "media_paths": [_uploads_api_path(image_path)],
        "is_approved": True,
    })
    assert update_res.status_code == 200
    return card_id, post_id


def test_api_publish_targets_are_persisted_and_default_to_instagram(client):
    create_res = client.post("/api/kanban", json={"title": "Target selector test"})
    post_id = create_res.json()["post"]["id"]
    assert create_res.json()["post"]["publish_targets"] == ["instagram"]

    updated = client.put(
        f"/api/posts/{post_id}",
        json={"publish_targets": ["facebook", "threads"]},
    )
    assert updated.status_code == 200
    assert updated.json()["publish_targets"] == ["facebook", "threads"]

    fetched = client.get(f"/api/posts/{post_id}")
    assert fetched.status_code == 200
    assert fetched.json()["publish_targets"] == ["facebook", "threads"]


def test_api_move_gate_blocks_unfinished_cards(client):
    create_res = client.post("/api/kanban", json={"title": "Gate test"})
    card_id = create_res.json()["id"]

    # -> approved without caption: blocked
    res = client.post(f"/api/kanban/{card_id}/move", json={"status": "approved", "column_order": 0})
    assert res.status_code == 422
    assert isinstance(res.json()["detail"], list)

    # -> published without approval: blocked
    res = client.post(f"/api/kanban/{card_id}/move", json={"status": "published", "column_order": 0})
    assert res.status_code == 422

    # -> scheduled without date: blocked
    res = client.post(f"/api/kanban/{card_id}/move", json={"status": "scheduled", "column_order": 0})
    assert res.status_code == 422
    assert any("daty" in i for i in res.json()["detail"])

    # -> studio: always allowed
    res = client.post(f"/api/kanban/{card_id}/move", json={"status": "studio", "column_order": 0})
    assert res.status_code == 200
    client.delete(f"/api/kanban/{card_id}")


def test_api_schedule_requires_publishable_post(client):
    create_res = client.post("/api/kanban", json={"title": "Schedule gate test"})
    card_id = create_res.json()["id"]
    post_id = create_res.json()["post"]["id"]

    # Not approved, no caption, no media -> 422 with issue list
    res = client.post(f"/api/posts/{post_id}/schedule", json={"scheduled_for": "2030-01-01T12:00:00"})
    assert res.status_code == 422
    issues = res.json()["detail"]
    assert isinstance(issues, list) and len(issues) >= 2
    client.delete(f"/api/kanban/{card_id}")


def test_api_schedule_accepts_publishable_post(client, valid_upload_image):
    card_id, post_id = _make_publishable_post(client, valid_upload_image)
    res = client.post(f"/api/posts/{post_id}/schedule", json={"scheduled_for": "2030-01-01T12:00:00"})
    assert res.status_code == 200
    assert res.json()["scheduled_for"].startswith("2030-01-01")

    client.delete(f"/api/posts/{post_id}/schedule")
    client.delete(f"/api/kanban/{card_id}")


def test_api_schedule_rejects_overlong_caption(client, valid_upload_image):
    card_id, post_id = _make_publishable_post(client, valid_upload_image)
    client.put(f"/api/posts/{post_id}", json={
        "caption": "x" * 2300,
        "base_caption_version": client.get(f"/api/posts/{post_id}").json()["caption_version"],
    })
    res = client.post(f"/api/posts/{post_id}/schedule", json={"scheduled_for": "2030-01-01T12:00:00"})
    assert res.status_code == 422
    assert any("2200" in i for i in res.json()["detail"])
    client.delete(f"/api/kanban/{card_id}")


def test_api_publish_returns_202_and_finishes_in_background(client, monkeypatch, valid_upload_image):
    monkeypatch.setattr(main.meta_publisher, "access_token", "tok")
    monkeypatch.setattr(main.meta_publisher, "ig_user_id", "ig1")
    monkeypatch.setattr(main.meta_publisher, "poll_interval", 0)
    monkeypatch.setattr(main.meta_publisher, "public_base_url", "https://media.example.test")
    # Keep the test hermetic — real crosspost credentials may live in .env
    monkeypatch.delenv("FB_PAGE_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("FB_PAGE_ID", raising=False)
    monkeypatch.delenv("THREADS_ACCESS_TOKEN", raising=False)

    async def fake_request(method, path, params=None, data=None):
        if method == "GET" and path == "cnt_1":
            return {"status_code": "FINISHED"}
        if method == "POST" and path == "ig1/media_publish":
            return {"id": "media_bg"}
        if method == "GET" and path == "media_bg":
            return {"permalink": "https://instagram.com/p/bg", "timestamp": "2026-09-21T10:00:00Z"}
        return {"id": "cnt_1"}

    monkeypatch.setattr(main.meta_publisher, "_graph_request", fake_request)

    card_id, post_id = _make_publishable_post(client, valid_upload_image)
    res = client.post(f"/api/posts/{post_id}/publish", json={})
    assert res.status_code == 202
    assert res.json()["publish_status"] == "processing"

    # Second publish attempt while processing/published -> 409 (claim guard)
    res2 = client.post(f"/api/posts/{post_id}/publish", json={})
    assert res2.status_code == 409

    # Poll until the background task finishes
    deadline = time.monotonic() + 10
    post = {}
    while time.monotonic() < deadline:
        post = client.get(f"/api/posts/{post_id}").json()
        if post.get("publish_status") != "processing":
            break
        time.sleep(0.1)

    assert post["publish_status"] == "published"
    assert post["external_id"] == "media_bg"
    assert post["permalink"] == "https://instagram.com/p/bg"

    # Card moved to published column
    board = client.get("/api/kanban").json()
    assert any(c["id"] == card_id for c in board["columns"]["published"])

    client.delete(f"/api/kanban/{card_id}")


def test_api_publish_422_on_unpublishable_post(client, monkeypatch):
    monkeypatch.setattr(main.meta_publisher, "access_token", "tok")
    monkeypatch.setattr(main.meta_publisher, "ig_user_id", "ig1")
    create_res = client.post("/api/kanban", json={"title": "No media publish"})
    card_id = create_res.json()["id"]
    post_id = create_res.json()["post"]["id"]
    client.put(f"/api/posts/{post_id}", json={
        "caption": "jest caption",
        "is_approved": True,
        "base_caption_version": client.get(f"/api/posts/{post_id}").json()["caption_version"],
    })

    res = client.post(f"/api/posts/{post_id}/publish", json={})
    assert res.status_code == 422
    assert any("mediów" in i for i in res.json()["detail"])
    client.delete(f"/api/kanban/{card_id}")


def test_api_get_post_exposes_publish_issues(client):
    create_res = client.post("/api/kanban", json={"title": "Issues test"})
    card_id = create_res.json()["id"]
    post_id = create_res.json()["post"]["id"]

    post = client.get(f"/api/posts/{post_id}").json()
    assert post["publish_status"] is None
    assert len(post["publish_issues"]) >= 2  # not approved + no caption + no media

    client.delete(f"/api/kanban/{card_id}")


def test_api_radar_merges_external_sources_and_dedups(client, monkeypatch):
    """RSS + Gamefound ideas merge into proposals; populated source_refs never resurface."""
    from contracts.proactive_radar import IdeaSuggestion

    async def fake_hotness(*a, **k):
        return []

    async def fake_rss(*a, **k):
        return [IdeaSuggestion(
            id="idea_rss_t1", game_id="", game_name="Portal Games",
            suggested_title="News: testowy wpis RSS", starter_notes="n",
            trigger_type="publisher_news", reasoning="r",
            source_ref="rss:test-1", confidence_score=0.5,
        )]

    async def fake_gf(*a, **k):
        return [IdeaSuggestion(
            id="idea_gf_t1", game_id="", game_name="Mindclash",
            suggested_title="Hot na Gamefound: Void", starter_notes="n",
            trigger_type="crowdfunding_alert", reasoning="r",
            source_ref="gf:test-1", urgency="high", confidence_score=0.8,
        )]

    monkeypatch.setattr(main.bgg_client, "get_hotness", fake_hotness)
    monkeypatch.setattr(main.rss_radar, "fetch_news", fake_rss)
    monkeypatch.setattr(main.gamefound_radar, "suggest_ideas", fake_gf)

    res = client.get("/api/radar/proposals?count=50")
    assert res.status_code == 200
    ideas = res.json()["suggested_ideas"]
    ids = {i["id"] for i in ideas}
    assert "idea_rss_t1" in ids
    assert "idea_gf_t1" in ids
    # high urgency sorts first
    assert ideas[0]["trigger_type"] == "crowdfunding_alert"

    # Populate -> candidates created for both (idea_ids keeps real shelf gems out)
    pop = client.post("/api/radar/populate-ideas", json={
        "count": 50, "idea_ids": ["idea_rss_t1", "idea_gf_t1"],
    })
    assert pop.status_code == 200
    created = pop.json()["created"]
    try:
        assert len(created) == 2
        assert all("card_id" not in item for item in created)

        # Re-ingesting the same sources updates candidates deterministically.
        pop2 = client.post("/api/radar/populate-ideas", json={
            "count": 50, "idea_ids": ["idea_rss_t1", "idea_gf_t1"],
        })
        assert pop2.status_code == 200
        assert pop2.json()["created"] == []
        assert len(pop2.json()["updated"]) == 2
    finally:
        from core.db import db_session
        with db_session() as conn:
            for item in created:
                conn.execute("DELETE FROM content_candidates WHERE id = ?", (item["candidate_id"],))


def test_api_signatures_endpoints(client):
    res = client.post("/api/signatures", json={
        "name": "CTA",
        "content": "Pełna recenzja w komentarzu",
        "kind": "caption",
        "is_default": True,
    })
    assert res.status_code == 200
    sig = res.json()
    assert sig["is_default"] is True

    listed = client.get("/api/signatures")
    assert listed.status_code == 200
    assert any(s["id"] == sig["id"] for s in listed.json()["signatures"])

    filtered = client.get("/api/signatures?kind=first_comment")
    assert filtered.status_code == 200
    assert all(s["kind"] == "first_comment" for s in filtered.json()["signatures"])

    updated = client.put(f"/api/signatures/{sig['id']}", json={"content": "Zmieniona treść"})
    assert updated.status_code == 200
    assert updated.json()["content"] == "Zmieniona treść"

    deleted = client.delete(f"/api/signatures/{sig['id']}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True}
    assert client.delete(f"/api/signatures/{sig['id']}").status_code == 404


def test_duplicate_card_copies_draft(client, valid_upload_image):
    c_res = client.post("/api/kanban", json={
        "title": "Top 3 gry solo",
        "status": "approved",
        "content_angle": "UNBOXING",
        "draft_notes": "Notatka bazowa",
    })
    assert c_res.status_code == 200
    src_card = c_res.json()
    src_post_id = src_card["post"]["id"]

    upd = client.put(f"/api/posts/{src_post_id}", json={
        "base_caption_version": client.get(f"/api/posts/{src_post_id}").json()["caption_version"],
        "caption": "Opis główny",
        "generated_caption": "Wygenerowany opis",
        "threads_caption": "Krótki opis Threads",
        "first_comment": "Link w komentarzu",
        "hook_type": "situational",
        "media_paths": [_uploads_api_path(valid_upload_image)],
        "is_approved": True,
        "external_id": "ig_999",
    })
    assert upd.status_code == 200

    dup = client.post(f"/api/kanban/{src_card['id']}/duplicate")
    assert dup.status_code == 200
    copy_card = dup.json()
    try:
        assert copy_card["id"] != src_card["id"]
        assert copy_card["title"] == "Top 3 gry solo (kopia)"
        assert copy_card["status"] == "ideas"
        assert copy_card["content_angle"] == "UNBOXING"

        copy_post = copy_card["post"]
        assert copy_post["draft_notes"] == "Notatka bazowa"
        assert copy_post["caption"] == "Opis główny"
        assert copy_post["generated_caption"] == "Wygenerowany opis"
        assert copy_post["threads_caption"] == "Krótki opis Threads"
        assert copy_post["first_comment"] == "Link w komentarzu"
        assert copy_post["hook_type"] == "situational"
        assert copy_post["is_approved"] is False
        assert copy_post["media_paths"] == []
        assert copy_post["external_id"] is None
    finally:
        client.delete(f"/api/kanban/{src_card['id']}")
        client.delete(f"/api/kanban/{copy_card['id']}")


def test_duplicate_card_404(client):
    res = client.post("/api/kanban/nonexistent_card_id_xyz/duplicate")
    assert res.status_code == 404
