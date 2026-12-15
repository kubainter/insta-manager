"""Tests for Plan 018: post metrics snapshots (+1h velocity + daily trajectory)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from contracts.meta_publisher import PostInsights
from core.db import (
    create_card,
    create_post,
    init_db,
    insert_metrics_snapshot,
    list_metrics_snapshots,
    update_post,
)
from core.models import KanbanCardCreate, PostCreate, PostMetricsSnapshot, PostUpdate
from services.meta_publisher_impl import MetaPublisherError
from services.metrics_snapshots import capture_metrics_snapshots


@pytest.fixture
def temp_db(tmp_path: Path) -> Path:
    db = tmp_path / "metrics_snap_test.db"
    init_db(db)
    return db


def _make_published_post(db_path: Path, external_id: str, published_at: datetime) -> str:
    card = create_card(KanbanCardCreate(title=f"Card {external_id}", status="published"), db_path=db_path)
    post = create_post(PostCreate(kanban_card_id=card.id, caption="Cap", is_approved=True), db_path=db_path)
    update_post(
        post.id,
        PostUpdate(
            publish_status="published",
            external_id=external_id,
            permalink=f"https://instagram.com/p/{external_id}/",
            published_at=published_at.isoformat(),
        ),
        db_path=db_path,
    )
    return post.id


def test_snapshot_insert_and_list(temp_db: Path):
    now = datetime.now(timezone.utc)
    pid = _make_published_post(temp_db, "m1", now - timedelta(days=2))
    insert_metrics_snapshot(PostMetricsSnapshot(post_id=pid, captured_at=(now - timedelta(hours=48)).isoformat(), like_count=5), db_path=temp_db)
    insert_metrics_snapshot(PostMetricsSnapshot(post_id=pid, captured_at=(now - timedelta(hours=24)).isoformat(), like_count=12), db_path=temp_db)
    insert_metrics_snapshot(PostMetricsSnapshot(post_id=pid, captured_at=now.isoformat(), like_count=30), db_path=temp_db)

    rows = list_metrics_snapshots(pid, db_path=temp_db)
    assert [r.like_count for r in rows] == [30, 12, 5]


@pytest.mark.asyncio
async def test_capture_metrics_snapshots(temp_db: Path):
    now = datetime.now(timezone.utc)
    pid = _make_published_post(temp_db, "m_cap", now - timedelta(hours=2))

    class FakePub:
        async def get_post_insights(self, media_id: str) -> PostInsights:
            return PostInsights(media_id=media_id, permalink="", like_count=15, comments_count=3, saved_count=4, reach=250)

    res = await capture_metrics_snapshots(FakePub(), db_path=temp_db, now_dt=now)
    assert res == {"captured": 1, "skipped": 0, "errors": 0}
    rows = list_metrics_snapshots(pid, db_path=temp_db)
    assert len(rows) == 1
    assert rows[0].like_count == 15
    assert rows[0].reach == 250


@pytest.mark.asyncio
async def test_capture_first_hour_then_24h(temp_db: Path):
    pub_time = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)
    pid = _make_published_post(temp_db, "m_vel", pub_time)

    calls = 0

    class CountingPub:
        async def get_post_insights(self, media_id: str) -> PostInsights:
            nonlocal calls
            calls += 1
            return PostInsights(media_id=media_id, permalink="", like_count=calls * 10, comments_count=calls)

    pub = CountingPub()

    # 70 min after publish -> captures +1h snapshot
    r1 = await capture_metrics_snapshots(pub, db_path=temp_db, now_dt=pub_time + timedelta(minutes=70))
    assert r1 == {"captured": 1, "skipped": 0, "errors": 0}
    assert calls == 1

    # 90 min after publish -> skipped (zero network calls)
    r2 = await capture_metrics_snapshots(pub, db_path=temp_db, now_dt=pub_time + timedelta(minutes=90))
    assert r2 == {"captured": 0, "skipped": 1, "errors": 0}
    assert calls == 1

    # 25h after publish -> captures +24h daily snapshot
    r3 = await capture_metrics_snapshots(pub, db_path=temp_db, now_dt=pub_time + timedelta(hours=25))
    assert r3 == {"captured": 1, "skipped": 0, "errors": 0}
    assert calls == 2

    # 26h after publish (same UTC day, <20h since last) -> skipped
    r4 = await capture_metrics_snapshots(pub, db_path=temp_db, now_dt=pub_time + timedelta(hours=26))
    assert r4 == {"captured": 0, "skipped": 1, "errors": 0}
    assert calls == 2
    assert len(list_metrics_snapshots(pid, db_path=temp_db)) == 2


@pytest.mark.asyncio
async def test_capture_skips_crosspost_and_old(temp_db: Path):
    now = datetime.now(timezone.utc)
    _make_published_post(temp_db, "crosspost", now - timedelta(hours=2))
    _make_published_post(temp_db, "m_old", now - timedelta(days=45))

    called = []

    class SpyPub:
        async def get_post_insights(self, media_id: str) -> PostInsights:
            called.append(media_id)
            return PostInsights(media_id=media_id)

    res = await capture_metrics_snapshots(SpyPub(), db_path=temp_db, days=30, now_dt=now)
    assert res == {"captured": 0, "skipped": 0, "errors": 0}
    assert called == []


@pytest.mark.asyncio
async def test_capture_failure_nonfatal(temp_db: Path):
    now = datetime.now(timezone.utc)
    _make_published_post(temp_db, "m_err", now - timedelta(hours=2))
    _make_published_post(temp_db, "m_ok", now - timedelta(hours=2))

    class MixedPub:
        async def get_post_insights(self, media_id: str) -> PostInsights:
            if media_id == "m_err":
                raise MetaPublisherError("Graph 500")
            return PostInsights(media_id=media_id, permalink="", like_count=7)

    res = await capture_metrics_snapshots(MixedPub(), db_path=temp_db, now_dt=now)
    assert res == {"captured": 1, "skipped": 0, "errors": 1}


def test_metrics_history_endpoint():
    import main as app_main

    client = TestClient(app_main.app)
    headers = {"X-Insta-Manager-Client": "local-ui"}
    c_res = client.post("/api/kanban", json={"title": "Metrics API", "status": "ideas"}, headers=headers)
    card_id = c_res.json()["id"]
    post_id = client.get(f"/api/posts/by-card/{card_id}").json()["id"]

    insert_metrics_snapshot(PostMetricsSnapshot(post_id=post_id, like_count=22, comments_count=4, saved_count=3))
    res = client.get(f"/api/posts/{post_id}/metrics-history")
    assert res.status_code == 200
    body = res.json()
    assert body["count"] == 1
    assert body["latest"]["like_count"] == 22
