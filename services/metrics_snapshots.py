"""Post metrics snapshot capture service (+1h velocity & daily trajectory, Plan 018)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from core.db import (
    DEFAULT_DB_PATH,
    get_snapshot_capture_candidates,
    insert_metrics_snapshot,
    list_metrics_snapshots,
)
from core.models import PostMetricsSnapshot, utc_now_iso

logger = logging.getLogger(__name__)


def _parse_utc(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _is_due_for_snapshot(
    published_at: Optional[str],
    latest_captured_at: Optional[str],
    now: datetime,
) -> bool:
    pub_dt = _parse_utc(published_at)
    if pub_dt is None:
        return False
    age_s = (now - pub_dt).total_seconds()

    # 1. First-hour velocity mark (+1h): 0 snapshots and age in [55m, 20h)
    if latest_captured_at is None:
        return age_s >= 55 * 60

    # 2. Daily trajectory (+24h..D30): age >= 20h, not already captured today UTC, and >= 20h since last
    if age_s < 20 * 3600:
        return False
    last_dt = _parse_utc(latest_captured_at)
    if last_dt is None:
        return True
    if last_dt.strftime("%Y-%m-%d") == now.strftime("%Y-%m-%d"):
        return False
    return (now - last_dt).total_seconds() >= 20 * 3600


async def capture_metrics_snapshots(
    publisher: Any,
    db_path: Path | str = DEFAULT_DB_PATH,
    days: int = 30,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    One sweep over published IG posts younger than `days`:
      1. First-hour velocity mark (+1h): 0 snapshots & age >= 55m.
      2. Daily trajectory (+24h..D30): age >= 20h, no snapshot on current UTC
         date, and newest snapshot >= 20h old.
    Makes zero network calls when no candidate is due. Per-post failures are
    caught and logged (non-fatal).
    """
    now = now_dt or datetime.now(timezone.utc)
    candidates = get_snapshot_capture_candidates(days=days, db_path=db_path)
    summary = {"captured": 0, "skipped": 0, "errors": 0}

    for post in candidates:
        existing = list_metrics_snapshots(post.id, limit=1, db_path=db_path)
        latest_ts = existing[0].captured_at if existing else None
        if not _is_due_for_snapshot(post.published_at, latest_ts, now):
            summary["skipped"] += 1
            continue

        try:
            ins = await publisher.get_post_insights(post.external_id)
            snap = PostMetricsSnapshot(
                post_id=post.id,
                captured_at=now.isoformat() if now_dt is not None else utc_now_iso(),
                like_count=getattr(ins, "like_count", 0) or 0,
                comments_count=getattr(ins, "comments_count", 0) or 0,
                saved_count=getattr(ins, "saved_count", None),
                shares_count=getattr(ins, "shares_count", None),
                reach=getattr(ins, "reach", None),
                impressions=getattr(ins, "impressions", None),
            )
            insert_metrics_snapshot(snap, db_path=db_path)
            summary["captured"] += 1
        except Exception as e:
            logger.warning(f"Metrics snapshot failed for post {post.id} ({post.external_id}): {e}")
            summary["errors"] += 1

    return summary
