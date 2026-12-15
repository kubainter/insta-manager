"""Tests for Plan 017: inbound Instagram comments sync + reply + API endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

from core.db import (
    count_unread_comments,
    count_unread_comments_by_post,
    create_card,
    create_post,
    init_db,
    list_post_comments,
    mark_post_comments_read,
    update_post,
    upsert_post_comment,
)
from core.models import KanbanCardCreate, PostComment, PostCreate, PostUpdate, utc_now_iso
from services.comments_sync import sync_recent_comments
from services.meta_publisher_impl import MetaPublisherError


@pytest.fixture
def temp_db(tmp_path: Path) -> Path:
    db = tmp_path / "comments_sync_test.db"
    init_db(db)
    return db


def _make_published_post(db_path: Path, external_id: str = "ig_media_1", days_ago: int = 1) -> str:
    card = create_card(KanbanCardCreate(title="Pub Card", status="published"), db_path=db_path)
    post = create_post(
        PostCreate(kanban_card_id=card.id, caption="Caption", is_approved=True),
        db_path=db_path,
    )
    pub_ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    update_post(
        post.id,
        PostUpdate(
            publish_status="published",
            external_id=external_id,
            permalink=f"https://instagram.com/p/{external_id}/",
            published_at=pub_ts,
        ),
        db_path=db_path,
    )
    return post.id


def test_post_comment_upsert_dedup(temp_db: Path):
    pid = _make_published_post(temp_db)
    c1 = PostComment(post_id=pid, media_id="ig_media_1", comment_id="c_100", username="alice", text="Super gra!")
    assert upsert_post_comment(c1, db_path=temp_db) is True
    # Duplicate comment_id ignored
    c2 = PostComment(post_id=pid, media_id="ig_media_1", comment_id="c_100", username="alice", text="Super gra!")
    assert upsert_post_comment(c2, db_path=temp_db) is False
    assert len(list_post_comments(pid, db_path=temp_db)) == 1


def test_unread_and_mark_read(temp_db: Path):
    pid = _make_published_post(temp_db)
    upsert_post_comment(PostComment(post_id=pid, media_id="m1", comment_id="c1", text="A"), db_path=temp_db)
    upsert_post_comment(PostComment(post_id=pid, media_id="m1", comment_id="c2", text="B"), db_path=temp_db)
    assert count_unread_comments(pid, db_path=temp_db) == 2

    marked = mark_post_comments_read(pid, db_path=temp_db)
    assert marked == 2
    assert count_unread_comments(pid, db_path=temp_db) == 0


def test_unread_by_post(temp_db: Path):
    p1 = _make_published_post(temp_db, external_id="m1")
    p2 = _make_published_post(temp_db, external_id="m2")
    upsert_post_comment(PostComment(post_id=p1, media_id="m1", comment_id="c1", text="A"), db_path=temp_db)
    upsert_post_comment(PostComment(post_id=p2, media_id="m2", comment_id="c2", text="B"), db_path=temp_db)
    upsert_post_comment(PostComment(post_id=p2, media_id="m2", comment_id="c3", text="C"), db_path=temp_db)
    assert count_unread_comments_by_post(db_path=temp_db) == {p1: 1, p2: 2}


@pytest.mark.asyncio
async def test_sync_recent_comments(temp_db: Path):
    pid = _make_published_post(temp_db, external_id="m_recent", days_ago=2)

    class FakePub:
        async def get_comments(self, media_id: str, limit: int = 50) -> List[Dict[str, Any]]:
            assert media_id == "m_recent"
            return [
                {"id": "cm_1", "username": "jan", "text": "Świetny wpis!", "timestamp": utc_now_iso()},
                {"id": "cm_2", "username": "anna", "text": "Grałem solo!", "timestamp": utc_now_iso()},
            ]

    s1 = await sync_recent_comments(FakePub(), db_path=temp_db)
    assert s1 == {"posts_scanned": 1, "new_comments": 2, "errors": 0}
    # Second run dedups
    s2 = await sync_recent_comments(FakePub(), db_path=temp_db)
    assert s2 == {"posts_scanned": 1, "new_comments": 0, "errors": 0}
    assert len(list_post_comments(pid, db_path=temp_db)) == 2


@pytest.mark.asyncio
async def test_sync_skips_crosspost_and_old(temp_db: Path):
    _make_published_post(temp_db, external_id="crosspost", days_ago=1)
    _make_published_post(temp_db, external_id="m_old", days_ago=30)

    called: List[str] = []

    class SpyPub:
        async def get_comments(self, media_id: str, limit: int = 50):
            called.append(media_id)
            return []

    s = await sync_recent_comments(SpyPub(), db_path=temp_db, window_days=14)
    assert s == {"posts_scanned": 0, "new_comments": 0, "errors": 0}
    assert called == []


@pytest.mark.asyncio
async def test_sync_per_post_failure_nonfatal(temp_db: Path):
    _make_published_post(temp_db, external_id="m_bad", days_ago=1)
    _make_published_post(temp_db, external_id="m_ok", days_ago=1)

    class MixedPub:
        async def get_comments(self, media_id: str, limit: int = 50):
            if media_id == "m_bad":
                raise MetaPublisherError("temporary error")
            return [{"id": "cm_ok", "username": "kuba", "text": "Działa!", "timestamp": utc_now_iso()}]

    s = await sync_recent_comments(MixedPub(), db_path=temp_db)
    assert s["posts_scanned"] == 2
    assert s["new_comments"] == 1
    assert s["errors"] == 1


def test_comments_and_reply_endpoints(monkeypatch):
    from fastapi.testclient import TestClient
    import main as app_main

    client = TestClient(app_main.app)

    # Create a post in the test client's DB and seed a comment
    headers = {"X-Insta-Manager-Client": "local-ui"}
    card_res = client.post("/api/kanban", json={"title": "Comments API Test", "status": "ideas"}, headers=headers)
    assert card_res.status_code == 200
    card_id = card_res.json()["id"]
    post_res = client.get(f"/api/posts/by-card/{card_id}")
    post_id = post_res.json()["id"]

    upsert_post_comment(
        PostComment(post_id=post_id, media_id="m_api", comment_id="cm_api_1", username="gracz", text="Pytanie o zasady")
    )

    # Unread map includes post_id
    unread_res = client.get("/api/comments/unread")
    assert unread_res.status_code == 200
    assert unread_res.json().get(post_id) == 1

    # List comments
    list_res = client.get(f"/api/posts/{post_id}/comments")
    assert list_res.status_code == 200
    assert len(list_res.json()["comments"]) == 1
    assert list_res.json()["unread"] == 1

    # Mark read
    mr_res = client.post(f"/api/posts/{post_id}/comments/mark-read", headers=headers)
    assert mr_res.status_code == 200
    assert mr_res.json()["marked_read"] == 1

    # Reply success
    async def fake_reply(comment_id: str, message: str) -> str:
        assert comment_id == "cm_api_1"
        assert message == "Dzięki za komentarz!"
        return "reply_999"

    monkeypatch.setattr(app_main.meta_publisher, "reply_to_comment", fake_reply)
    rep_res = client.post(
        "/api/comments/cm_api_1/reply",
        json={"message": "Dzięki za komentarz!"},
        headers=headers,
    )
    assert rep_res.status_code == 200
    assert rep_res.json()["reply_id"] == "reply_999"

    # Replied flag persisted
    after = client.get(f"/api/posts/{post_id}/comments").json()["comments"][0]
    assert after["replied"] is True
    assert after["reply_comment_id"] == "reply_999"

    # Reply error surfaces as 502
    async def fail_reply(comment_id: str, message: str) -> str:
        raise MetaPublisherError("Meta API 500")

    monkeypatch.setattr(app_main.meta_publisher, "reply_to_comment", fail_reply)
    err_res = client.post(
        "/api/comments/cm_api_1/reply",
        json={"message": "Test error"},
        headers=headers,
    )
    assert err_res.status_code == 502
