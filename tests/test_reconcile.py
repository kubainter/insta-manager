"""Tests for Plan 008: published-link reconcile, crash-orphan duplicate guard, and transient backoff."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

from services.meta_publisher_impl import MetaPublisherError
from core.db import (
    create_card,
    create_post,
    get_card,
    get_post,
    get_posts_missing_links,
    init_db,
    mark_stale_processing_for_reconcile,
    set_post_last_container_id,
    update_post,
    update_post_insights,
)
from core.models import KanbanCardCreate, PostCreate, PostUpdate, utc_now_iso
from services.reconcile import (
    _norm_caption,
    match_media_for_post,
    reconcile_crash_orphans,
    reconcile_published_links,
)
from services.scheduler import PublishScheduler


@pytest.fixture
def temp_db(tmp_path: Path) -> Path:
    db = tmp_path / "reconcile_test.db"
    init_db(db)
    return db


def _make_card_and_post(db_path: Path, **post_kwargs) -> tuple[str, str]:
    card = create_card(KanbanCardCreate(title="Test Card", status="approved"), db_path=db_path)
    post = create_post(
        PostCreate(
            kanban_card_id=card.id,
            caption=post_kwargs.pop("caption", "Wieczorna partia w Nemesis solo — kosmos nie wybacza!"),
            is_approved=post_kwargs.pop("is_approved", True),
            **post_kwargs,
        ),
        db_path=db_path,
    )
    return card.id, post.id


def test_norm_caption():
    assert _norm_caption("  Hello   WORLD\n\tTest  ") == "hello world test"
    assert _norm_caption(None) == ""
    assert _norm_caption("") == ""


def test_match_exact_caption_and_window(temp_db: Path):
    _, pid = _make_card_and_post(temp_db, caption="Solo sesja w Mage Knight!  ")
    now = datetime.now(timezone.utc)
    post = update_post(pid, PostUpdate(published_at=now.isoformat()), db_path=temp_db)
    media = [
        {
            "id": "ig_123",
            "caption": "solo sesja w mage knight!",
            "timestamp": (now + timedelta(minutes=5)).isoformat(),
            "permalink": "https://instagram.com/p/abc/",
        }
    ]
    hit = match_media_for_post(post, media)
    assert hit is not None
    assert hit["id"] == "ig_123"


def test_match_rejects_outside_window(temp_db: Path):
    _, pid = _make_card_and_post(temp_db, caption="Stara partia w Spirit Island")
    now = datetime.now(timezone.utc)
    post = update_post(pid, PostUpdate(published_at=now.isoformat()), db_path=temp_db)
    media = [
        {
            "id": "ig_old",
            "caption": "Stara partia w Spirit Island",
            "timestamp": (now - timedelta(days=30)).isoformat(),
            "permalink": "https://instagram.com/p/old/",
        }
    ]
    assert match_media_for_post(post, media) is None


def test_match_ambiguous_returns_none(temp_db: Path):
    _, pid = _make_card_and_post(temp_db, caption="Identyczny opis posta")
    now = datetime.now(timezone.utc)
    post = update_post(pid, PostUpdate(published_at=now.isoformat()), db_path=temp_db)
    media = [
        {"id": "ig_1", "caption": "Identyczny opis posta", "timestamp": now.isoformat(), "permalink": "https://ig/1"},
        {"id": "ig_2", "caption": "Identyczny opis posta", "timestamp": (now + timedelta(milliseconds=500)).isoformat(), "permalink": "https://ig/2"},
    ]
    assert match_media_for_post(post, media) is None


def test_match_caption_fallback_generated(temp_db: Path):
    _, pid = _make_card_and_post(temp_db, caption=None)
    now = datetime.now(timezone.utc)
    post = update_post(
        pid,
        PostUpdate(generated_caption="Wygenerowany opis dla Gloomhaven", published_at=now.isoformat()),
        db_path=temp_db,
    )
    media = [
        {
            "id": "ig_gen",
            "caption": "Wygenerowany opis dla Gloomhaven",
            "timestamp": now.isoformat(),
            "permalink": "https://instagram.com/p/gen/",
        }
    ]
    hit = match_media_for_post(post, media)
    assert hit is not None
    assert hit["id"] == "ig_gen"


@pytest.mark.asyncio
async def test_reconcile_run_backfills(temp_db: Path):
    _, pid = _make_card_and_post(temp_db, caption="Backfill test caption")
    now = utc_now_iso()
    update_post(
        pid,
        PostUpdate(
            publish_status="published",
            published_at=now,
            external_id="crosspost",
            permalink="",
            insights={"published_platforms": ["instagram"]},
        ),
        db_path=temp_db,
    )

    class FakePub:
        async def fetch_recent_media(self, limit: int = 100) -> List[Dict[str, Any]]:
            return [
                {
                    "id": "1789000111",
                    "caption": "Backfill test caption",
                    "timestamp": now,
                    "permalink": "https://instagram.com/p/backfill/",
                    "like_count": 42,
                    "comments_count": 5,
                }
            ]

    summary = await reconcile_published_links(FakePub(), db_path=temp_db)
    assert summary["checked"] == 1
    assert summary["matched"] == 1
    updated = get_post(pid, db_path=temp_db)
    assert updated.external_id == "1789000111"
    assert updated.permalink == "https://instagram.com/p/backfill/"
    assert updated.insights["reconcile"]["result"] == "matched"


def test_reconcile_skips_non_ig(temp_db: Path):
    _, pid = _make_card_and_post(temp_db, caption="Facebook only post")
    update_post(
        pid,
        PostUpdate(
            publish_status="published",
            published_at=utc_now_iso(),
            external_id="crosspost",
            permalink="",
            insights={"published_platforms": ["facebook"]},
        ),
        db_path=temp_db,
    )
    assert get_posts_missing_links(db_path=temp_db) == []


@pytest.mark.asyncio
async def test_reconcile_marks_no_match(temp_db: Path):
    _, pid = _make_card_and_post(temp_db, caption="Unmatched post")
    update_post(
        pid,
        PostUpdate(
            publish_status="published",
            published_at=utc_now_iso(),
            external_id="",
            permalink="",
            insights={"published_platforms": ["instagram"]},
        ),
        db_path=temp_db,
    )

    class EmptyPub:
        async def fetch_recent_media(self, limit: int = 100) -> List[Dict[str, Any]]:
            return []

    # First miss increments attempts to 1 without stamping reconcile_checked_at
    s1 = await reconcile_published_links(EmptyPub(), db_path=temp_db)
    assert s1["unmatched"] == 1
    p1 = get_post(pid, db_path=temp_db)
    assert p1.insights["reconcile"]["attempts"] == 1
    assert "reconcile_checked_at" not in p1.insights

    # Simulate 9 previous attempts -> 10th stamps reconcile_checked_at and removes from candidates
    ins = dict(p1.insights)
    ins["reconcile"]["attempts"] = 9
    update_post_insights(pid, ins, db_path=temp_db)
    await reconcile_published_links(EmptyPub(), db_path=temp_db)
    p10 = get_post(pid, db_path=temp_db)
    assert p10.insights["reconcile"]["attempts"] == 10
    assert "reconcile_checked_at" in p10.insights
    assert get_posts_missing_links(db_path=temp_db) == []


@pytest.mark.asyncio
async def test_crash_orphan_with_container_matched_prevents_duplicate(temp_db: Path):
    cid, pid = _make_card_and_post(temp_db, caption="Crash mid publish caption")
    update_post(pid, PostUpdate(publish_status="processing"), db_path=temp_db)
    set_post_last_container_id(pid, "container_999", db_path=temp_db)

    pending_n, rearmed_n = mark_stale_processing_for_reconcile(db_path=temp_db)
    assert pending_n == 1
    assert rearmed_n == 0

    class MatchedPub:
        async def fetch_recent_media(self, limit: int = 25) -> List[Dict[str, Any]]:
            return [
                {
                    "id": "ig_live_999",
                    "caption": "Crash mid publish caption",
                    "timestamp": utc_now_iso(),
                    "permalink": "https://instagram.com/p/live999/",
                }
            ]

    res = await reconcile_crash_orphans(MatchedPub(), db_path=temp_db)
    assert res["matched"] == 1
    post = get_post(pid, db_path=temp_db)
    assert post.publish_status == "published"
    assert post.external_id == "ig_live_999"
    assert post.last_container_id is None
    card = get_card(cid, db_path=temp_db)
    assert card.status == "published"


@pytest.mark.asyncio
async def test_crash_orphan_offline_disarms_safely(temp_db: Path, monkeypatch):
    _, pid = _make_card_and_post(temp_db, caption="Offline crash orphan")
    update_post(pid, PostUpdate(publish_status="processing", scheduled_for=utc_now_iso()), db_path=temp_db)
    set_post_last_container_id(pid, "container_offline", db_path=temp_db)
    mark_stale_processing_for_reconcile(db_path=temp_db)

    alerts: List[str] = []

    async def fake_alert(msg: str) -> None:
        alerts.append(msg)

    monkeypatch.setattr("services.reconcile.send_alert", fake_alert)

    class OfflinePub:
        async def fetch_recent_media(self, limit: int = 25) -> List[Dict[str, Any]]:
            raise MetaPublisherError("Network unreachable")

    res = await reconcile_crash_orphans(OfflinePub(), db_path=temp_db)
    assert res["disarmed"] == 1
    post = get_post(pid, db_path=temp_db)
    assert post.publish_status == "failed"
    assert post.scheduled_for is None
    assert len(alerts) == 1


@pytest.mark.asyncio
async def test_transient_429_5xx_schedules_backoff_up_to_3_attempts(temp_db: Path, monkeypatch):
    _, pid = _make_card_and_post(temp_db, caption="Transient retry test", media_paths=["/assets/test.jpg"])
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    update_post(pid, PostUpdate(scheduled_for=past), db_path=temp_db)

    alerts: List[str] = []

    async def fake_alert(msg: str) -> None:
        alerts.append(msg)

    monkeypatch.setattr("services.scheduler.send_alert", fake_alert)

    class FlakyPub:
        def __init__(self, exc: Exception):
            self.exc = exc

        async def upload_media_container(self, *args, **kwargs):
            raise self.exc

    # Attempt 1..3 on HTTP 503 -> reschedules without disarming
    sched = PublishScheduler(FlakyPub(MetaPublisherError("HTTP 503 Service Unavailable")), db_path=temp_db)
    sched._last_token_check = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    sched._last_reconcile = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    sched.idea_enabled = False

    async def fake_publish_one(post):
        raise sched.publisher.exc

    monkeypatch.setattr(sched, "_publish_one", fake_publish_one)

    for expected_attempt in (1, 2, 3):
        update_post(pid, PostUpdate(scheduled_for=past), db_path=temp_db)
        await sched.tick()
        p = get_post(pid, db_path=temp_db)
        assert p.publish_attempts == expected_attempt
        assert p.publish_status is None
        assert p.scheduled_for is not None and p.scheduled_for > past
        assert len(alerts) == 0

    # 4th failure (after 3 backoff attempts) -> disarms + alerts
    update_post(pid, PostUpdate(scheduled_for=past), db_path=temp_db)
    await sched.tick()
    p_final = get_post(pid, db_path=temp_db)
    assert p_final.publish_status == "failed"
    assert p_final.scheduled_for is None
    assert len(alerts) == 1

    # Permanent 400 disarms immediately on 1st failure
    _, pid2 = _make_card_and_post(temp_db, caption="Permanent 400 test")
    update_post(pid2, PostUpdate(scheduled_for=past), db_path=temp_db)
    sched.publisher = FlakyPub(MetaPublisherError("HTTP 400 Bad Request: invalid media"))
    await sched.tick()
    p2 = get_post(pid2, db_path=temp_db)
    assert p2.publish_status == "failed"
    assert p2.scheduled_for is None
    assert len(alerts) == 2
