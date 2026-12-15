"""Inbound Instagram comments synchronization service (Plan 017)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict

from core.db import (
    DEFAULT_DB_PATH,
    get_recent_published_ig_posts,
    upsert_post_comment,
)
from core.models import PostComment

logger = logging.getLogger(__name__)


async def sync_recent_comments(
    publisher: Any,
    db_path: Path | str = DEFAULT_DB_PATH,
    window_days: int = 14,
    limit: int = 50,
) -> Dict[str, Any]:
    """
    For each recently published IG post: GET /{external_id}/comments,
    upsert new rows (dedup by comment_id). Per-post failures caught+logged.
    Returns {"posts_scanned": n, "new_comments": n, "errors": n}.
    """
    posts = get_recent_published_ig_posts(days=window_days, db_path=db_path)
    summary = {"posts_scanned": len(posts), "new_comments": 0, "errors": 0}

    for post in posts:
        try:
            items = await publisher.get_comments(post.external_id, limit=limit)
            for item in items or []:
                cid = str(item.get("id") or "").strip()
                if not cid:
                    continue
                username = item.get("username")
                if not username and isinstance(item.get("from"), dict):
                    username = item["from"].get("username")
                comment = PostComment(
                    post_id=post.id,
                    media_id=post.external_id,
                    comment_id=cid,
                    username=username,
                    text=item.get("text"),
                    timestamp=item.get("timestamp"),
                )
                if upsert_post_comment(comment, db_path=db_path):
                    summary["new_comments"] += 1
        except Exception as e:
            logger.warning(f"Comments sync failed for post {post.id} ({post.external_id}): {e}")
            summary["errors"] += 1

    return summary
