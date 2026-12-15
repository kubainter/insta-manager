"""Published-post link reconciliation and crash-orphan duplicate guard (Plan 008)."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.db import (
    DEFAULT_DB_PATH,
    get_card,
    get_post,
    get_posts_missing_links,
    get_reconcile_pending_posts,
    move_card,
    set_post_last_container_id,
    set_post_publish_error,
    update_game_last_posted,
    update_post,
    update_post_insights,
    update_post_publish_result,
)
from core.models import Post, PostUpdate, utc_now_iso
from services.alerter import send_alert

logger = logging.getLogger(__name__)

_WS_RE = re.compile(r"\s+")
MAX_RECONCILE_WINDOW_S = 48 * 3600
MAX_MISS_ATTEMPTS = 10
MAX_MISS_AGE_DAYS = 90


def _norm_caption(text: Optional[str]) -> str:
    """Lowercase, collapse all whitespace to single spaces, strip."""
    if not text:
        return ""
    return _WS_RE.sub(" ", text).strip().lower()


def _parse_ts(value: Optional[str]) -> Optional[datetime]:
    """ISO-8601 -> aware UTC datetime; None on missing/unparseable. Handle 'Z'."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def match_media_for_post(
    post: Post,
    media_items: List[Dict[str, Any]],
    reference_ts: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Returns the single best /{ig-user-id}/media item for this post, or None.
    Rules:
      - media caption must match post.caption (fallback: post.generated_caption)
        after _norm_caption; accept exact equality OR media caption starting
        with the first 100 normalized chars of ours (Meta may truncate).
      - if post.published_at (or reference_ts) parses, |media.timestamp - ts|
        must be <= 48h; posts without a parseable timestamp match on caption alone.
      - among survivors pick min |dt diff|; if the two best are within 1s of
        each other (ambiguous), return None — a wrong link is worse than none.
    """
    post_cap = _norm_caption(post.caption) or _norm_caption(post.generated_caption)
    if not post_cap:
        return None
    prefix100 = post_cap[:100]
    ref_dt = _parse_ts(reference_ts if reference_ts is not None else post.published_at)

    scored: List[tuple[float, Dict[str, Any]]] = []
    for item in media_items or []:
        m_cap = _norm_caption(item.get("caption"))
        if not m_cap:
            continue
        if m_cap != post_cap and not (len(prefix100) >= 20 and m_cap.startswith(prefix100)):
            continue

        if ref_dt is not None:
            m_dt = _parse_ts(item.get("timestamp"))
            if m_dt is None:
                continue
            diff_s = abs((m_dt - ref_dt).total_seconds())
            if diff_s > MAX_RECONCILE_WINDOW_S:
                continue
        else:
            diff_s = 0.0
        scored.append((diff_s, item))

    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0])
    if len(scored) >= 2 and abs(scored[1][0] - scored[0][0]) <= 1.0:
        return None
    return scored[0][1]


async def reconcile_published_links(
    publisher: Any,
    db_path: Path | str = DEFAULT_DB_PATH,
    media_limit: int = 100,
) -> Dict[str, Any]:
    """
    One sweep: candidates from get_posts_missing_links -> fetch_recent_media
    -> match_media_for_post -> backfill external_id/permalink (+ small
    insights.reconcile snapshot) or increment bounded miss counter (stamping
    reconcile_checked_at after 10 attempts or >90 days).
    Never raises for per-post failures; MetaPublisherError from
    fetch_recent_media propagates (caller treats as non-fatal).
    """
    candidates = get_posts_missing_links(db_path=db_path)
    summary: Dict[str, Any] = {"checked": len(candidates), "matched": 0, "unmatched": 0, "details": []}
    if not candidates:
        return summary

    media_items = await publisher.fetch_recent_media(limit=media_limit)
    now_iso = utc_now_iso()
    now_dt = _parse_ts(now_iso) or datetime.now(timezone.utc)

    for post in candidates:
        try:
            hit = match_media_for_post(post, media_items)
            if hit:
                media_id = str(hit.get("id") or "")
                permalink = str(hit.get("permalink") or "")
                update_post(
                    post.id,
                    PostUpdate(external_id=media_id or post.external_id, permalink=permalink or post.permalink),
                    db_path=db_path,
                )
                fresh = get_post(post.id, db_path=db_path)
                merged = dict((fresh.insights if fresh else post.insights) or {})
                merged["reconcile"] = {
                    "result": "matched",
                    "matched_at": now_iso,
                    "like_count": hit.get("like_count"),
                    "comments_count": hit.get("comments_count"),
                    "media_timestamp": hit.get("timestamp"),
                }
                update_post_insights(post.id, merged, db_path=db_path)
                summary["matched"] += 1
                summary["details"].append({"post_id": post.id, "status": "matched", "external_id": media_id})
            else:
                fresh = get_post(post.id, db_path=db_path)
                merged = dict((fresh.insights if fresh else post.insights) or {})
                prev = merged.get("reconcile") if isinstance(merged.get("reconcile"), dict) else {}
                attempts = int(prev.get("attempts") or 0) + 1
                merged["reconcile"] = {
                    "result": "no_match",
                    "attempts": attempts,
                    "checked_at": now_iso,
                }
                pub_dt = _parse_ts(post.published_at)
                too_old = pub_dt is not None and (now_dt - pub_dt) > timedelta(days=MAX_MISS_AGE_DAYS)
                if attempts >= MAX_MISS_ATTEMPTS or too_old:
                    merged["reconcile_checked_at"] = now_iso
                update_post_insights(post.id, merged, db_path=db_path)
                summary["unmatched"] += 1
                summary["details"].append({"post_id": post.id, "status": "no_match", "attempts": attempts})
        except Exception as e:
            logger.warning(f"Reconcile failed for post {post.id} (non-fatal): {e}")
            summary["unmatched"] += 1
            summary["details"].append({"post_id": post.id, "status": "error", "error": str(e)[:200]})

    return summary


async def reconcile_crash_orphans(
    publisher: Any,
    db_path: Path | str = DEFAULT_DB_PATH,
    media_limit: int = 25,
) -> Dict[str, int]:
    """
    Mandatory pre-retry guard for posts stuck in 'reconcile_pending' (crashed
    after container upload / during media_publish). Checks IG recent media:
      - Match found: persist published result + move card to 'published' (duplicate prevented).
      - Confirmed no match: clear last_container_id and reset publish_status=NULL for safe retry.
      - Fetch error (offline/Meta error): disarm ('failed') + alert; NEVER blindly re-arm.
    """
    pending = get_reconcile_pending_posts(db_path=db_path)
    counts = {"checked": len(pending), "matched": 0, "rearmed": 0, "disarmed": 0}
    if not pending:
        return counts

    try:
        media_items = await publisher.fetch_recent_media(limit=media_limit)
    except Exception as e:
        msg = "Przerwano w trakcie publikacji — sprawdź IG lub uruchom reconcile przed ponowieniem"
        logger.warning(f"Crash-orphan reconcile fetch failed ({e}); disarming {len(pending)} post(s).")
        for post in pending:
            set_post_publish_error(post.id, msg, db_path=db_path, disarm=True)
            await send_alert(f"⚠️ Insta Manager: post {post.id} — {msg} ({e})")
            counts["disarmed"] += 1
        return counts

    for post in pending:
        hit = match_media_for_post(post, media_items, reference_ts=post.updated_at or post.created_at)
        if hit:
            media_id = str(hit.get("id") or "")
            permalink = str(hit.get("permalink") or "")
            update_post_publish_result(
                post.id,
                media_id,
                permalink,
                published_at=hit.get("timestamp") or utc_now_iso(),
                db_path=db_path,
            )
            card = get_card(post.kanban_card_id, db_path=db_path)
            if card:
                move_card(card.id, "published", 0, db_path=db_path)
                if card.board_game_id:
                    update_game_last_posted(card.board_game_id, db_path=db_path)
            logger.info(f"Crash-orphan {post.id} matched IG media {media_id} — duplicate prevented.")
            counts["matched"] += 1
        else:
            set_post_last_container_id(post.id, None, db_path=db_path)
            update_post(post.id, PostUpdate(publish_status=None), db_path=db_path)
            logger.info(f"Crash-orphan {post.id} confirmed absent on IG — safely re-armed.")
            counts["rearmed"] += 1

    return counts
