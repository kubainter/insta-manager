"""
PublishScheduler — background auto-publish loop.

Graph API's media_publish has no native scheduling, so `scheduled_publish_time`
is honored by OUR side: posts armed via posts.scheduled_for are published by
this loop once the timestamp passes — still strictly behind the human gate
(post.is_approved must be True; the contract guardrail is re-enforced inside
publish_post).

Failure policy: a failed attempt writes publish_error and disarms the
schedule (no silent retry loops) — the human re-arms after fixing the cause.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from core.db import (
    DEFAULT_DB_PATH,
    append_post_audit_event,
    claim_due_scheduled_posts,
    count_posts_with_disabled_first_comment,
    count_recent_publishes,
    get_card,
    get_post,
    mark_stale_processing_for_reconcile,
    move_card,
    release_publish_claim,
    reset_stale_processing_posts,
    schedule_transient_retry,
    set_post_last_container_id,
    set_post_publish_error,
    update_game_last_posted,
    update_post,
    update_post_insights,
    update_post_publish_result,
)
from core.models import Post, PostUpdate
from services.alerter import send_alert
from services.meta_publisher_impl import MetaPublisher
from services.shelf_sync import ShelfCsvWatcher
from services.token_manager import TokenManager

logger = logging.getLogger(__name__)

_TRANSIENT_BACKOFF_MINUTES: Tuple[int, ...] = (5, 15, 45)
_TRANSIENT_HTTP_RE = re.compile(r"\b(429|500|502|503|504)\b")
_TRANSIENT_META_CODE_RE = re.compile(r"(?:code['\"\s:=]+)(2|4|17|32)\b", re.IGNORECASE)


class PublishOutcomeUncertainError(RuntimeError):
    """Raised when media_publish hits a timeout/transport error after container upload."""


def _classify_comment_error(e: Exception) -> str:
    """Maps a failed add_comment call to a 6-state first-comment status."""
    code = getattr(e, "code", None)
    msg = str(e).lower()
    if getattr(e, "is_network", False) or isinstance(e, (asyncio.TimeoutError, TimeoutError)):
        return "unconfirmed"
    if code == 613 or "rate limit" in msg:
        return "rate_limited"
    if code in (10, 190) or "permission" in msg or "scope" in msg or "unsupported" in msg:
        return "unsupported_scope"
    return "rejected"


def _is_transport_or_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError, TimeoutError, ConnectionError)):
        return True
    cause = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
    if cause and isinstance(cause, (httpx.TimeoutException, httpx.TransportError, TimeoutError, ConnectionError)):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("timed out", "timeout", "connection reset", "connecterror", "readerror"))


def _is_transient_publish_error(exc: BaseException) -> bool:
    if _is_transport_or_timeout(exc):
        return True
    status_code = getattr(exc, "status_code", None)
    if status_code in (429, 500, 502, 503, 504):
        return True
    msg = str(exc)
    if "is_transient" in msg.lower() and "true" in msg.lower():
        return True
    if _TRANSIENT_HTTP_RE.search(msg):
        return True
    if _TRANSIENT_META_CODE_RE.search(msg):
        return True
    return False

# Meta Content Publishing API caps API-published posts at ~25 per rolling 24 h.
PUBLISH_DAILY_LIMIT_ENV = "META_PUBLISH_DAILY_LIMIT"


class MetaPublishRateLimitError(RuntimeError):
    """Rolling 24 h Meta publish cap reached — transient, retry next window."""


def _scheduler_audit_snapshot(post: Post, card_status: Optional[str]) -> Dict[str, Any]:
    return {
        "external_id": post.external_id,
        "permalink": post.permalink,
        "published_at": post.published_at,
        "publish_status": post.publish_status,
        "publish_error": post.publish_error,
        "scheduled_for": post.scheduled_for,
        "is_approved": post.is_approved,
        "is_test": post.is_test,
        "card_status": card_status,
    }


def _append_scheduler_audit(
    post_id: str,
    action: str,
    before_state: Dict[str, Any],
    changed_fields: List[str],
    db_path: Path | str,
) -> None:
    """Best-effort scheduler audit write; audit persistence must never change publish outcome."""
    try:
        final_post = get_post(post_id, db_path=db_path)
        after_card = get_card(final_post.kanban_card_id, db_path=db_path) if final_post else None
        if final_post:
            append_post_audit_event(
                final_post.id,
                "system",
                action,
                card_id=final_post.kanban_card_id,
                changed_fields=changed_fields,
                before_state=before_state,
                after_state=_scheduler_audit_snapshot(final_post, after_card.status if after_card else None),
                db_path=db_path,
            )
    except Exception as audit_error:
        logger.warning(f"Scheduler audit write failed for {post_id} ({action}, non-fatal): {audit_error}")


def build_publish_media(post: Post) -> Tuple[Optional[str], bool, bool]:
    """
    Resolves which media the post publishes as.
    Returns (media_param, is_carousel, is_video):
      - >1 slides (images and/or videos) -> comma-joined CAROUSEL (max 10);
        MetaPublisher.upload_media_container creates VIDEO children for
        video slides (media_type=VIDEO) since plan 077.
      - exactly 1 video slide        -> that video as a Reel
      - exactly 1 image slide        -> that image
      - no slides                    -> thumbnail_url fallback (same rules)
    """
    paths = list(dict.fromkeys([p for p in (post.media_paths or []) if p]))
    if len(paths) > 1:
        return ",".join(paths[:10]), True, False
    media = paths[0] if paths else post.thumbnail_url
    is_video = bool(media) and MetaPublisher.media_kind(media) == "video"
    return media, False, is_video


async def execute_publish_pipeline(
    post: Post,
    publisher: MetaPublisher,
    caption: str,
    media: str,
    is_carousel: bool,
    is_video: bool,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """
    Shared publish pipeline used by both the scheduler tick and the manual
    /publish endpoint's background task: container -> poll -> media_publish ->
    persist result -> move card -> cross-post to selected targets.
    Instagram results are persisted BEFORE cross-posting — a failed FB/Threads
    fan-out never rolls back a successful IG publish (failures are logged,
    alerted and stored in insights.crosspost). Raises only when nothing
    succeeded, or MetaPublishRateLimitError before any Meta call when the
    rolling 24 h API publish cap is exhausted.
    """
    if getattr(post, "is_test", False):
        raise RuntimeError("Karta testowa (dry-run) nie może zostać opublikowana na żywo.")
    targets = set(post.publish_targets or ["instagram"])
    if not targets:
        raise ValueError("Nie wybrano żadnej platformy publikacji.")

    result = None
    if "instagram" in targets:
        limit = int(os.getenv(PUBLISH_DAILY_LIMIT_ENV, "25"))
        recent = count_recent_publishes(db_path=db_path)
        if recent >= limit:
            raise MetaPublishRateLimitError(
                f"Meta publish limit reached: {recent}/{limit} API posts in the last 24h."
            )
        container = await publisher.upload_media_container(
            media, caption, is_carousel=is_carousel
        )
        container_id = container.container_id or container.media_id
        if container_id:
            set_post_last_container_id(post.id, container_id, db_path=db_path)
        try:
            result = await publisher.publish_post(
                container_id,
                is_approved=True,
                scheduled_publish_time=post.scheduled_for,
                is_video=is_video,
            )
        except Exception as exc:
            if _is_transport_or_timeout(exc):
                update_post(post.id, PostUpdate(publish_status="reconcile_pending"), db_path=db_path)
                raise PublishOutcomeUncertainError(
                    f"Timeout/transport error during media_publish for {post.id}: {exc}"
                ) from exc
            raise
        update_post_publish_result(
            post.id, result.external_id, result.permalink, result.published_at,
            db_path=db_path,
        )
        # Transition the Kanban card to 'published' immediately after Meta
        # confirms publication so a later first-comment / cross-post / insights
        # error can never leave a live post stuck in 'scheduled'.
        card = get_card(post.kanban_card_id, db_path=db_path)
        if card and card.status != "published":
            move_card(card.id, "published", 0, db_path=db_path)
            if card.board_game_id:
                update_game_last_posted(card.board_game_id, db_path=db_path)

    # Optional first comment — posted only after the IG publish confirmed.
    # Failure is non-fatal by design: it never rolls back or fails the post.
    first_comment_status = None
    comment_text = (post.first_comment or "").strip()
    if comment_text and result is not None:
        if count_posts_with_disabled_first_comment(db_path=db_path) > 0:
            logger.info(f"First comment skipped for post {post.id}: scope previously disabled.")
            first_comment_status = {"status": "disabled"}
        else:
            try:
                comment_id = await publisher.add_comment(result.external_id, comment_text)
                first_comment_status = {"status": "posted", "comment_id": comment_id}
            except Exception as e:
                status = _classify_comment_error(e)
                if status == "unconfirmed":
                    try:
                        existing = await publisher.get_comments(result.external_id)
                        hit = next(
                            (c for c in existing if (c.get("text") or "").strip() == comment_text),
                            None,
                        )
                        if hit:
                            first_comment_status = {
                                "status": "posted",
                                "comment_id": hit.get("id"),
                                "checked_back": True,
                            }
                            status = "resolved"
                    except Exception as e2:
                        logger.warning(f"Comment read-back failed for {post.id}: {e2}")
                if status != "resolved" and first_comment_status is None:
                    logger.warning(f"First comment failed for post {post.id} ({status}): {e}")
                    first_comment_status = {
                        "status": status,
                        "detail": str(e)[:300],
                        "disabled": status == "unsupported_scope",
                    }
                    if status == "rejected":
                        await send_alert(
                            f"⚠️ Insta Manager: pierwszy komentarz do posta {post.id} został odrzucony przez Meta — sprawdź treść ({str(e)[:200]})."
                        )
                    elif status == "unsupported_scope":
                        await send_alert(
                            f"⚠️ Insta Manager: brak uprawnień instagram_manage_comments dla posta {post.id} — wyłączono automatyczne pierwsze komentarze ({str(e)[:200]})."
                        )

    # Facebook and Threads are independent targets. They are no longer an
    # implicit fan-out of every Instagram publication.
    cross_results: List[Dict[str, Any]] = []
    cross_targets = sorted(targets & {"facebook", "threads"})
    if cross_targets:
        from services.crosspost import CrosspostService

        cross_results = await CrosspostService().publish_all(
            media.split(",") if is_carousel else ([media] if media else []),
            caption,
            threads_text=post.threads_caption or None,
            targets=cross_targets,
        )
        if not any(item.get("ok") for item in cross_results):
            if result is None:
                raise RuntimeError(
                    "Żadna z wybranych platform nie przyjęła publikacji: "
                    + "; ".join(
                        f"{i.get('service')}: {i.get('error', '?')}" for i in cross_results
                    )
                )
        elif result is None:
            successful = next(item for item in cross_results if item.get("ok"))
            update_post_publish_result(
                post.id, successful.get("external_id") or "crosspost",
                successful.get("permalink") or "", db_path=db_path,
            )
        failures = [i for i in cross_results if not i.get("ok")]
        if failures:
            logger.warning(f"Cross-post failures for {post.id}: {failures}")
            await send_alert(
                f"⚠️ Insta Manager: post {post.id} — cross-post odrzucony przez "
                f"{', '.join(f.get('service', '?') for f in failures)} "
                "(szczegóły w insights.crosspost)."
            )

    # Record which platforms actually accepted the post — cumulative across
    # re-publishes so the UI can show e.g. IG ✓ Threads ✓ per card.
    succeeded = {"instagram"} if result is not None else set()
    succeeded |= {i["service"] for i in cross_results if i.get("ok")}
    if cross_results or succeeded:
        merged = dict(post.insights or {})
        if cross_results:
            merged["crosspost"] = cross_results
        merged["published_platforms"] = sorted(
            set(merged.get("published_platforms") or []) | succeeded
        )
        update_post_insights(post.id, merged, db_path=db_path)

    # The insights write above replaces the whole dict and post.insights is
    # now stale, so the comment outcome needs a fresh read-merge-write.
    if first_comment_status is not None:
        fresh = get_post(post.id, db_path=db_path)
        merged2 = dict((fresh.insights if fresh else {}) or {})
        merged2["first_comment"] = first_comment_status
        update_post_insights(post.id, merged2, db_path=db_path)

    card = get_card(post.kanban_card_id, db_path=db_path)
    if card and card.status != "published":
        move_card(card.id, "published", 0, db_path=db_path)
        if card.board_game_id:
            update_game_last_posted(card.board_game_id, db_path=db_path)
    logger.info(f"Post {post.id} published to {sorted(targets)}")


class PublishScheduler:
    """Periodic scanner that publishes due, approved posts via MetaPublisher."""

    def __init__(
        self,
        publisher: MetaPublisher,
        db_path: Path | str = DEFAULT_DB_PATH,
        interval_s: float = 30.0,
        max_concurrent: int = 2,
        token_manager: Optional[TokenManager] = None,
    ):
        self.publisher = publisher
        self.db_path = db_path
        self.token_manager = token_manager or getattr(publisher, "_token_manager", None) or TokenManager(db_path=db_path)
        self.interval_s = interval_s
        self.max_concurrent = max_concurrent
        self._task: Optional[asyncio.Task] = None
        self._stopping = asyncio.Event()
        # Posts overdue by more than this many hours are NOT auto-published —
        # they get publish_error + an alert instead (human re-arms). 0 = off.
        self.missed_grace_s = float(os.getenv("MISSED_GRACE_H", "6")) * 3600
        self._last_token_check: Optional[str] = None  # YYYY-MM-DD
        self._last_reconcile: Optional[str] = None  # YYYY-MM-DD
        # Re-imports the shelf whenever the collection CSV changes on disk.
        self._shelf_watcher = ShelfCsvWatcher(db_path=db_path)
        # Autonomous idea radar — async callable registered by the app layer
        # (main.py wires the radar populate pipeline here; stays None in tests).
        self.idea_provider = None
        self.idea_enabled = os.getenv("RADAR_AUTOPOPULATE_ENABLED", "1").strip().lower() in (
            "1", "true", "yes", "on",
        )
        self.idea_interval_s = float(os.getenv("RADAR_AUTOPOPULATE_INTERVAL_H", "6")) * 3600
        self.idea_first_delay_s = float(os.getenv("RADAR_AUTOPOPULATE_DELAY_S", "300"))
        self._idea_next_run: Optional[float] = None  # time.monotonic()
        # Inbound Instagram comments sync (Plan 017)
        self.comments_enabled = os.getenv("COMMENTS_SYNC_ENABLED", "1").strip().lower() in (
            "1", "true", "yes", "on",
        )
        self.comments_interval_s = float(os.getenv("COMMENTS_SYNC_INTERVAL_M", "30")) * 60
        self.comments_window_days = int(os.getenv("COMMENTS_SYNC_WINDOW_D", "14"))
        self.comments_first_delay_s = 60.0
        self._comments_next_run: Optional[float] = None  # time.monotonic()
        # Post metrics snapshots (+1h velocity + daily trajectory, Plan 018)
        self.metrics_enabled = os.getenv("METRICS_SNAPSHOT_ENABLED", "1").strip().lower() in (
            "1", "true", "yes", "on",
        )
        self.metrics_days = int(os.getenv("METRICS_SNAPSHOT_DAYS", "30"))
        self.metrics_check_interval_s = float(os.getenv("METRICS_SNAPSHOT_CHECK_S", "900"))
        self._next_metrics_check: float = 0.0

    async def start(self) -> None:
        pending_reconcile, rearmed = mark_stale_processing_for_reconcile(db_path=self.db_path)
        if rearmed:
            logger.warning(f"Re-armed {rearmed} post(s) stuck in 'processing' before container upload.")
        if pending_reconcile:
            logger.warning(
                f"Found {pending_reconcile} crash-orphaned post(s) with container_id; running IG reconcile."
            )
            try:
                from services.reconcile import reconcile_crash_orphans
                await reconcile_crash_orphans(self.publisher, db_path=self.db_path)
            except Exception as e:
                logger.warning(f"Startup crash-orphan reconcile failed (non-fatal): {e}")
        if self._task is None or self._task.done():
            self._stopping.clear()
            self._task = asyncio.create_task(self._loop())
            logger.info(f"PublishScheduler started (tick every {self.interval_s:.0f}s)")

    async def stop(self) -> None:
        self._stopping.set()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("PublishScheduler stopped")

    async def _loop(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.tick()
            except Exception as e:
                logger.error(f"PublishScheduler tick failed: {e}")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self.interval_s)
            except asyncio.TimeoutError:
                pass

    async def tick(self) -> List[str]:
        """
        Publishes all due + approved posts. Returns ids of posts published.
        Due posts are claimed atomically (publish_status='processing') so a
        second worker/process can't double-publish, then run concurrently
        (bounded by max_concurrent) — a slow Reel no longer blocks the queue.
        Unapproved due posts are skipped (gate) — they publish once approved
        since the timestamp is already in the past.
        """
        await self._daily_token_check()
        await self._maybe_capture_metrics()
        await self._daily_reconcile()
        try:
            synced = self._shelf_watcher.check()
            if synced:
                # New/changed shelf rows got the name heuristic — upgrade them
                # to the authoritative BGG subtype in the background (geekdo
                # JSON API needs no token). Fails quietly, retried next sync.
                asyncio.create_task(self._verify_subtypes())
        except Exception as e:
            logger.warning(f"Shelf CSV sync failed (non-fatal): {e}")
        await self._maybe_populate_ideas()
        await self._maybe_sync_comments()
        claimed = claim_due_scheduled_posts(db_path=self.db_path)
        sem = asyncio.Semaphore(self.max_concurrent)

        async def run(post: Post) -> Optional[str]:
            async with sem:
                if not post.is_approved:
                    logger.info(f"Skipping scheduled post {post.id}: not approved (gate)")
                    release_publish_claim(post.id, db_path=self.db_path)
                    return None
                before_card = get_card(post.kanban_card_id, db_path=self.db_path)
                before_state = _scheduler_audit_snapshot(post, before_card.status if before_card else None)
                if self._is_over_grace(post):
                    msg = (
                        f"Post pominięty — zaplanowany na {post.scheduled_for}, "
                        f"spóźnienie przekracza grace {self.missed_grace_s/3600:.0f}h. "
                        "Wymaga ponownego uzbrojenia."
                    )
                    logger.warning(f"Scheduled post {post.id} missed its window.")
                    set_post_publish_error(post.id, msg, db_path=self.db_path)
                    _append_scheduler_audit(
                        post.id,
                        "publish_failed",
                        before_state,
                        ["publish_status", "publish_error", "scheduled_for"],
                        self.db_path,
                    )
                    await send_alert(f"⚠️ Insta Manager: {msg}")
                    return None
                try:
                    await self._publish_one(post)
                    _append_scheduler_audit(
                        post.id,
                        "publish",
                        before_state,
                        ["external_id", "permalink", "published_at", "publish_status", "scheduled_for", "card_status"],
                        self.db_path,
                    )
                except MetaPublishRateLimitError as e:
                    # Transient: keep the post armed — the rolling window frees
                    # itself and the next tick will publish it automatically.
                    logger.warning(f"Scheduled publish of {post.id} deferred: {e}")
                    set_post_publish_error(
                        post.id, str(e), db_path=self.db_path, disarm=False
                    )
                    release_publish_claim(post.id, db_path=self.db_path)
                    if "limit" not in (post.publish_error or "").lower():
                        await send_alert(
                            f"⏳ Insta Manager: publikacja {post.id} odroczona — {e}"
                        )
                    return None
                except PublishOutcomeUncertainError as e:
                    logger.warning(f"Scheduled publish outcome uncertain for {post.id}: {e}")
                    await send_alert(
                        f"⚠️ Insta Manager: niepewny wynik publikacji {post.id} (timeout podczas media_publish) — "
                        "post oznaczony jako reconcile_pending, bez automatycznego ponowienia."
                    )
                    return None
                except Exception as e:
                    if _is_transient_publish_error(e) and (post.publish_attempts or 0) < len(_TRANSIENT_BACKOFF_MINUTES):
                        next_attempt = (post.publish_attempts or 0) + 1
                        delay_min = _TRANSIENT_BACKOFF_MINUTES[next_attempt - 1]
                        next_run = (datetime.now(timezone.utc) + timedelta(minutes=delay_min)).isoformat()
                        logger.warning(
                            f"Transient publish error for {post.id} (attempt {next_attempt}/{len(_TRANSIENT_BACKOFF_MINUTES)}); "
                            f"backing off +{delay_min}m: {e}"
                        )
                        schedule_transient_retry(
                            post.id,
                            next_run,
                            next_attempt,
                            f"Tymczasowy błąd Meta (próba {next_attempt}/{len(_TRANSIENT_BACKOFF_MINUTES)}, ponowienie za {delay_min}m): {e}",
                            db_path=self.db_path,
                        )
                        return None
                    logger.warning(f"Scheduled publish of {post.id} failed: {e}")
                    set_post_publish_error(post.id, str(e), db_path=self.db_path)
                    _append_scheduler_audit(
                        post.id,
                        "publish_failed",
                        before_state,
                        ["publish_status", "publish_error", "scheduled_for"],
                        self.db_path,
                    )
                    await send_alert(
                        f"❌ Insta Manager: publikacja {post.id} nie powiodła — {e}"
                    )
                    return None
                return post.id

        results = await asyncio.gather(*(run(p) for p in claimed))
        return [pid for pid in results if pid]

    async def _maybe_capture_metrics(self) -> None:
        """Periodic local-gated check for +1h and daily post metrics snapshots (Plan 018)."""
        if not self.metrics_enabled:
            return
        now = time.monotonic()
        if now < self._next_metrics_check:
            return
        self._next_metrics_check = now + self.metrics_check_interval_s
        try:
            from services.metrics_snapshots import capture_metrics_snapshots
            summary = await capture_metrics_snapshots(
                self.publisher, db_path=self.db_path, days=self.metrics_days
            )
            if summary.get("captured"):
                logger.info(f"Metrics snapshots: captured {summary['captured']} post(s)")
        except Exception as e:
            logger.warning(f"Metrics snapshot capture failed (non-fatal): {e}")

    async def _daily_reconcile(self) -> None:
        """Once per UTC day: backfill IG links for published posts missing them."""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._last_reconcile == today:
            return
        self._last_reconcile = today
        try:
            from services.reconcile import reconcile_published_links
            summary = await reconcile_published_links(self.publisher, db_path=self.db_path)
            if summary.get("matched"):
                logger.info(f"Reconcile backfilled {summary['matched']} post link(s)")
        except Exception as e:
            logger.warning(f"Daily reconcile failed (non-fatal): {e}")

    async def _maybe_populate_ideas(self) -> None:
        """
        Periodically runs the registered idea_provider (radar -> Kanban
        'ideas' cards). First run is delayed by idea_first_delay_s so startup
        warmups (forum curation cache) can finish; then every
        idea_interval_s. The provider does its own dedup/capping.
        """
        if not self.idea_enabled or self.idea_provider is None:
            return
        now = time.monotonic()
        if self._idea_next_run is None:
            self._idea_next_run = now + self.idea_first_delay_s
            return
        if now < self._idea_next_run:
            return
        self._idea_next_run = now + self.idea_interval_s
        try:
            await self.idea_provider()
        except Exception as e:
            logger.warning(f"Radar idea auto-populate failed (non-fatal): {e}")

    async def _maybe_sync_comments(self) -> None:
        """Periodically syncs inbound IG comments for recent published posts (non-fatal)."""
        if not self.comments_enabled:
            return
        now = time.monotonic()
        if self._comments_next_run is None:
            self._comments_next_run = now + self.comments_first_delay_s
            return
        if now < self._comments_next_run:
            return
        self._comments_next_run = now + self.comments_interval_s
        try:
            from services.comments_sync import sync_recent_comments
            summary = await sync_recent_comments(
                self.publisher,
                db_path=self.db_path,
                window_days=self.comments_window_days,
            )
            if summary.get("new_comments"):
                logger.info(f"Comments sync: {summary['new_comments']} new comment(s) across {summary['posts_scanned']} post(s)")
        except Exception as e:
            logger.warning(f"Comments sync failed (non-fatal): {e}")

    async def _verify_subtypes(self) -> None:
        from services.bgg import BGGClient
        from services.shelf_sync import verify_shelf_subtypes

        client = BGGClient()
        try:
            await verify_shelf_subtypes(client, db_path=self.db_path)
        except Exception as e:
            logger.warning(f"BGG subtype verification failed (non-fatal): {e}")
        finally:
            await client.close()

    def _is_over_grace(self, post: Post) -> bool:
        """Post scheduled_for is older than missed_grace_s (catch-up policy)."""
        if self.missed_grace_s <= 0 or not post.scheduled_for:
            return False
        try:
            sched = datetime.fromisoformat(post.scheduled_for)
            if sched.tzinfo is None:
                sched = sched.replace(tzinfo=timezone.utc)
        except Exception:
            return False
        return (datetime.now(timezone.utc) - sched).total_seconds() > self.missed_grace_s

    async def _daily_token_check(self) -> None:
        """
        Once per UTC day: delegate credential lifecycle maintenance to
        TokenManager. Unified Instagram is verify-only; Threads is the rotating
        provider and refresh state persists in the encrypted vault.
        """
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._last_token_check == today:
            return
        self._last_token_check = today
        try:
            results = await self.token_manager.maintenance()
        except Exception as e:
            logger.debug(f"Token lifecycle maintenance failed (non-fatal): {e}")
            return

        instagram = results.get("instagram") or {}
        if instagram.get("configured") and not instagram.get("ok"):
            await send_alert(
                "🔑 Insta Manager: unified token Meta jest nieprawidłowy "
                "lub został unieważniony — wygeneruj nowy META_UNIFIED_ACCESS_TOKEN."
            )

        threads = results.get("threads") or {}
        if threads.get("refreshed"):
            await send_alert("🔄 Insta Manager: token Threads odświeżony automatycznie.")
        elif threads.get("configured") and not threads.get("ok") and not threads.get("network_error"):
            await send_alert(
                "🔑 Insta Manager: token Threads nie działa i nie udało się "
                "go odświeżyć — wygeneruj nowy THREADS_ACCESS_TOKEN."
            )

    async def _publish_one(self, post: Post) -> None:
        caption = post.caption or post.generated_caption or ""
        media, is_carousel, is_video = build_publish_media(post)
        targets = set(post.publish_targets or ["instagram"])
        if not media and "instagram" in targets:
            raise RuntimeError("Post nie ma mediów do publikacji.")
        if not media and "instagram" not in targets and not (post.threads_caption or caption).strip():
            raise RuntimeError("Post tekstowy nie ma treści do publikacji.")

        await execute_publish_pipeline(
            post, self.publisher, caption, media or "", is_carousel, is_video,
            db_path=self.db_path,
        )
