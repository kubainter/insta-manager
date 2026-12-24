from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp

from contracts.meta_publisher import (
    AccountMetrics,
    MediaUploadResult,
    MetaPublisherContract,
    PostInsights,
    PostNotApprovedError,
    PublishResult,
)
from services.token_manager import TokenManager

logger = logging.getLogger(__name__)


class MetaPublisherError(Exception):
    """Raised on Meta Graph API errors or missing configuration."""

    def __init__(
        self,
        message: str,
        *,
        code: Optional[int] = None,
        error_subcode: Optional[int] = None,
        is_network: bool = False,
    ):
        super().__init__(message)
        self.code = code
        self.error_subcode = error_subcode
        self.is_network = is_network


REQUIRED_UNIFIED_SCOPES = {
    "instagram_basic",
    "instagram_content_publish",
    "instagram_manage_comments",
    "instagram_manage_insights",
}


class MetaPublisher(MetaPublisherContract):
    """
    Meta Graph API (v24.0+) publisher for Instagram Business accounts.

    Environment variables:
      META_UNIFIED_ACCESS_TOKEN       - Unified Login system-user token
      INSTAGRAM_BUSINESS_ACCOUNT_ID   - IG business account id
      META_API_VERSION                - optional, default "v24.0"
      MEDIA_PUBLIC_BASE_URL           - public base URL for serving local media
                                        (e.g. https://xxx.ngrok.io or your domain).
                                        Meta fetches image_url from its own servers,
                                        so local files must be publicly reachable.

    Resilience: when credentials are missing, all API methods fail gracefully
    with MetaPublisherError (verify_token returns False). The approval guardrail
    is enforced BEFORE any network traffic.
    """

    GRAPH_BASE = "https://graph.facebook.com"

    def __init__(
        self,
        access_token: Optional[str] = None,
        ig_user_id: Optional[str] = None,
        api_version: Optional[str] = None,
        public_base_url: Optional[str] = None,
        session: Optional[aiohttp.ClientSession] = None,
        token_manager: Optional[TokenManager] = None,
    ):
        # Explicit constructor tokens remain supported for tests; runtime
        # Instagram credentials come only from the encrypted unified vault row.
        if access_token is not None:
            self.credential_source = "explicit"
            self.access_token = access_token.strip()
            self.ig_user_id = (ig_user_id or os.getenv("INSTAGRAM_BUSINESS_ACCOUNT_ID") or "").strip()
            self._token_manager = None
        else:
            self._token_manager = token_manager or TokenManager()
            self.credential_source = self._token_manager.get_credential_source("instagram")
            self.access_token = (self._token_manager.peek_token("instagram") or "").strip()
            self.ig_user_id = (
                ig_user_id or self._token_manager.get_account_id("instagram")
            ).strip()
        self.api_version = (api_version or os.getenv("META_API_VERSION") or "v24.0").strip()
        self.public_base_url = (public_base_url or os.getenv("MEDIA_PUBLIC_BASE_URL") or "").strip()
        self.poll_timeout = float(os.getenv("META_CONTAINER_POLL_TIMEOUT", "60"))
        self.video_poll_timeout = float(os.getenv("META_CONTAINER_VIDEO_POLL_TIMEOUT", "300"))
        self.poll_interval = float(os.getenv("META_CONTAINER_POLL_INTERVAL", "3"))
        self._session = session
        # One-shot media tokens are tracked per container_id — concurrent
        # publishes must not revoke each other's pending media URLs.
        self._container_tokens: Dict[str, List[str]] = {}

    async def _sync_credentials_from_vault(self) -> None:
        """Refreshes the in-memory credential snapshot before network traffic."""
        if self._token_manager is None:
            return
        try:
            token = await self._token_manager.get_token("instagram")
            if token:
                self.access_token = token.strip()
            account_id = self._token_manager.get_account_id("instagram")
            if account_id:
                self.ig_user_id = account_id
        except Exception as e:
            logger.warning(f"Instagram vault credential resolution failed: {e}")

    @property
    def is_configured(self) -> bool:
        return bool(self.access_token and self.ig_user_id)

    def _require_config(self) -> None:
        if not self.is_configured:
            raise MetaPublisherError(
                "Meta Graph API nie jest skonfigurowane. Brak unified credential w vault; "
                "bootstrap wymaga META_UNIFIED_ACCESS_TOKEN i INSTAGRAM_BUSINESS_ACCOUNT_ID."
            )

    @property
    def base_url(self) -> str:
        """Unified Instagram Graph traffic uses the Facebook Graph host only."""
        return f"{self.GRAPH_BASE}/{self.api_version}"

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=45, connect=10)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _graph_request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Single Graph API call returning parsed JSON or raising MetaPublisherError."""
        await self._sync_credentials_from_vault()
        session = await self._get_session()
        url = f"{self.base_url}/{path.lstrip('/')}"
        # Bearer header instead of ?access_token= — keeps the token out of
        # URLs, which can leak into exception messages and error reporting.
        headers = {"Authorization": f"Bearer {self.access_token}"}
        try:
            async with session.request(
                method, url, params=params, data=data, headers=headers
            ) as resp:
                payload = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            # Scrub the token — aiohttp errors can embed the request URL and
            # this message lands in publish_error / alerts.
            safe = str(e).replace(self.access_token, "***") if self.access_token else str(e)
            raise MetaPublisherError(
                f"Meta Graph API network error: {safe}", is_network=True
            ) from e

        if resp.status >= 400 or (isinstance(payload, dict) and "error" in payload):
            err = payload.get("error", {}) if isinstance(payload, dict) else {}
            raise MetaPublisherError(
                f"Meta Graph API {resp.status}: {err.get('message', payload)}",
                code=err.get("code") if isinstance(err, dict) else None,
                error_subcode=err.get("error_subcode") if isinstance(err, dict) else None,
            )
        if not isinstance(payload, dict):
            raise MetaPublisherError(f"Meta Graph API returned non-JSON payload: {payload!r}")
        return payload

    # ------------------------------------------------------------------
    # Media URL resolution (Meta fetches image_url/video_url server-side;
    # local files are exposed via one-shot token URLs — social-mcp pattern)
    # ------------------------------------------------------------------

    VIDEO_EXTS = {".mp4", ".mov", ".m4v"}

    @staticmethod
    def media_kind(path_or_url: str) -> str:
        """'video' or 'image' based on the file extension / URL suffix."""
        suffix = Path(path_or_url.split("?")[0]).suffix.lower()
        return "video" if suffix in MetaPublisher.VIDEO_EXTS else "image"

    def _resolve_media_url(
        self, media_url_or_path: str, token_sink: Optional[List[str]] = None
    ) -> str:
        value = (media_url_or_path or "").strip()
        if not value:
            raise MetaPublisherError("Brak adresu/ścieżki mediów do publikacji.")
        if value.startswith(("http://", "https://")):
            return value

        if not self.public_base_url:
            raise MetaPublisherError(
                "Lokalne media wymagają MEDIA_PUBLIC_BASE_URL — Meta pobiera image_url/video_url "
                "ze swoich serwerów, więc plik musi być publicznie osiągalny "
                "(np. tunel ngrok/cloudflared albo własny serwer)."
            )
        local = Path(value)
        if not local.is_absolute():
            local = Path(os.getcwd()) / local
        if not local.exists():
            raise MetaPublisherError(f"Plik mediów nie istnieje: {local}")

        # One-shot token URL — the file is served at /media/once/{token} only,
        # for a short TTL and a bounded fetch count, then revoked on publish.
        from services.media_links import media_links

        token = media_links.mint(local)
        # token_sink is always provided by container flow; direct calls mint
        # tokens that self-expire via MediaLinkRegistry TTL.
        return f"{self.public_base_url.rstrip('/')}/media/once/{token}"

    def _revoke_tokens(self, tokens: List[str]) -> None:
        if not tokens:
            return
        from services.media_links import media_links

        for token in tokens:
            media_links.revoke(token)

    @staticmethod
    def _preflight_local_video(path_or_url: str, max_duration_s: float = 15 * 60) -> None:
        """cv2 sanity check for LOCAL video files before Meta sees them."""
        if path_or_url.startswith(("http://", "https://")):
            return
        local = Path(path_or_url)
        if not local.is_absolute():
            local = Path(os.getcwd()) / local
        try:
            import cv2
        except ImportError:
            return  # cv2 unavailable — Meta validates server-side
        cap = cv2.VideoCapture(str(local))
        try:
            if not cap.isOpened():
                raise MetaPublisherError(
                    f"Plik wideo nieczytelny: {local.name} — wymagane MP4/MOV z H.264/AAC."
                )
            fps = cap.get(cv2.CAP_PROP_FPS) or 0
            frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
            duration = frames / fps if fps > 0 else 0
            logger.info(
                f"Reel preflight: {duration:.1f}s, "
                f"{cap.get(cv2.CAP_PROP_FRAME_WIDTH):.0f}x{cap.get(cv2.CAP_PROP_FRAME_HEIGHT):.0f}, {fps:.1f}fps"
            )
            if duration > max_duration_s:
                limit_label = f"{int(max_duration_s)}s — limit wideo w karuzeli." if max_duration_s <= 60 else "15 min — limit Reels."
                raise MetaPublisherError(f"Wideo przekracza {limit_label}")
        finally:
            cap.release()

    # ------------------------------------------------------------------
    # Contract methods
    # ------------------------------------------------------------------

    async def verify_token(self) -> bool:
        """True if credentials exist and the Graph API accepts the token."""
        if not self.is_configured:
            return False
        try:
            data = await self._graph_request("GET", self.ig_user_id, params={"fields": "id,username"})
            return bool(data.get("id"))
        except Exception as e:
            logger.warning(f"Meta token verification failed: {e}")
            return False

    async def get_token_debug(self) -> Dict[str, Any]:
        """
        Best-effort unified token introspection via Graph's debug_token.
        Returns token validity/type/app metadata, ISO expiry timestamps, and
        merged scopes when available. Never raises: offline/unsupported -> {}.
        """
        if not self.is_configured:
            return {}

        def iso_timestamp(value: Any) -> Optional[str]:
            try:
                ts = int(value or 0)
            except (TypeError, ValueError):
                return None
            if not ts:
                return None
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()

        try:
            data = await self._graph_request(
                "GET", "debug_token", params={"input_token": self.access_token}
            )
            info = data.get("data") or {}
            scopes = sorted(
                {
                    str(scope).strip()
                    for scope in (info.get("scopes") or [])
                    if str(scope).strip()
                }
                | {
                    part
                    for g in (info.get("granular_scopes") or [])
                    if isinstance(g, dict)
                    for raw_part in str(g.get("scope") or "").split(",")
                    for part in [raw_part.strip()]
                    if part
                }
            )
            app_id = info.get("app_id")
            result = {
                "is_valid": info.get("is_valid"),
                "token_type": info.get("type"),
                "app_id": str(app_id) if app_id is not None else None,
                "expires_at": iso_timestamp(info.get("expires_at")),
                "data_access_expires_at": iso_timestamp(info.get("data_access_expires_at")),
            }
            if "scopes" in info or "granular_scopes" in info:
                result["scopes"] = scopes
            return result
        except Exception as e:
            logger.debug(f"debug_token introspection unavailable: {e}")
            return {}

    async def upload_media_container(
        self,
        image_url_or_path: str,
        caption: str,
        is_carousel: bool = False,
        media_type: Optional[str] = None,
    ) -> MediaUploadResult:
        """
        Creates an IG media container — single image, carousel (up to 10
        children, images or videos), or a Reel/Video via video_url.
        `media_type`: 'reels' | 'video' | 'image' | None (auto-detect by extension).
        """
        self._require_config()

        minted: List[str] = []
        try:
            if is_carousel:
                parts = [p.strip() for p in image_url_or_path.split(",") if p.strip()]
                if len(parts) < 2:
                    raise MetaPublisherError("Karuzela wymaga co najmniej 2 adresów mediów (oddzielonych przecinkami).")
                children_ids: List[str] = []
                child_is_video: List[bool] = []
                for part in parts[:10]:
                    is_vid = self.media_kind(part) == "video"
                    if is_vid:
                        self._preflight_local_video(part, max_duration_s=60.0)
                    child_url = self._resolve_media_url(part, minted)
                    key = "video_url" if is_vid else "image_url"
                    child_data = {key: child_url, "is_carousel_item": "true"}
                    if is_vid:
                        child_data["media_type"] = "VIDEO"
                    child = await self._graph_request(
                        "POST",
                        f"{self.ig_user_id}/media",
                        data=child_data,
                    )
                    children_ids.append(str(child["id"]))
                    child_is_video.append(is_vid)
                # Meta requires every child container to reach FINISHED before
                # the parent CAROUSEL container is created — otherwise the
                # parent fails or a child dies in ERROR after publish.
                for cid, is_vid in zip(children_ids, child_is_video):
                    await self._wait_for_container(
                        cid,
                        timeout=self.video_poll_timeout if is_vid else self.poll_timeout,
                    )
                payload = await self._graph_request(
                    "POST",
                    f"{self.ig_user_id}/media",
                    data={
                        "media_type": "CAROUSEL",
                        "children": ",".join(children_ids),
                        "caption": caption,
                    },
                )
            else:
                kind = (media_type or "").strip().lower()
                if not kind:
                    # Auto-detected videos publish as Reels (modern IG feed format);
                    # pass media_type='video' explicitly for a legacy VIDEO container.
                    kind = "reels" if self.media_kind(image_url_or_path) == "video" else "image"
                if kind in ("video", "reels"):
                    self._preflight_local_video(image_url_or_path)
                url = self._resolve_media_url(image_url_or_path, minted)
                if kind in ("video", "reels"):
                    # IG Graph API publishes feed videos as REELS containers.
                    api_media_type = "VIDEO" if kind == "video" else "REELS"
                    payload = await self._graph_request(
                        "POST",
                        f"{self.ig_user_id}/media",
                        data={"video_url": url, "media_type": api_media_type, "caption": caption},
                    )
                else:
                    payload = await self._graph_request(
                        "POST",
                        f"{self.ig_user_id}/media",
                        data={"image_url": url, "caption": caption},
                    )
        except Exception:
            # Upload aborted — minted tokens are useless, don't leave them open.
            self._revoke_tokens(minted)
            raise

        container_id = str(payload.get("id", ""))
        if not container_id:
            self._revoke_tokens(minted)
            raise MetaPublisherError(f"Meta nie zwróciło container_id: {payload}")
        self._container_tokens[container_id] = minted
        return MediaUploadResult(media_id=container_id, container_id=container_id, status="processing")

    async def _wait_for_container(self, container_id: str, timeout: Optional[float] = None) -> None:
        """Polls container status_code until FINISHED (or fails on ERROR/EXPIRED/timeout)."""
        deadline = time.monotonic() + (timeout if timeout is not None else self.poll_timeout)
        while time.monotonic() < deadline:
            payload = await self._graph_request(
                "GET", container_id, params={"fields": "status_code"}
            )
            status = payload.get("status_code")
            if status == "FINISHED":
                return
            if status in ("ERROR", "EXPIRED"):
                raise MetaPublisherError(f"Kontener mediów zakończył się statusem {status}.")
            await asyncio.sleep(self.poll_interval)
        raise MetaPublisherError(
            f"Timeout ({timeout if timeout is not None else self.poll_timeout:.0f}s) oczekiwania na przetworzenie kontenera {container_id}."
        )

    async def publish_post(
        self,
        container_id: str,
        is_approved: bool,
        scheduled_publish_time: Optional[str] = None,
        is_video: bool = False,
    ) -> PublishResult:
        """
        Publishes a media container via POST /{ig-user-id}/media_publish.
        GUARDRAIL: raises PostNotApprovedError before any network call.
        """
        if not is_approved:
            raise PostNotApprovedError("CRITICAL: Human approval required before publishing.")
        self._require_config()

        if scheduled_publish_time:
            logger.info(
                "Graph API media_publish nie wspiera natywnego schedulingu — "
                "publikacja wykona się natychmiast (parametr zapisany tylko informacyjnie)."
            )

        # Meta pulls the media at container-creation time, so the one-shot
        # URLs can be killed once this call ends — success, ERROR/EXPIRED or
        # polling timeout alike (finally, not just the happy path).
        tokens = self._container_tokens.pop(container_id, [])
        try:
            # Reels/video processing takes much longer than images.
            await self._wait_for_container(
                container_id,
                timeout=self.video_poll_timeout if is_video else None,
            )

            published = await self._graph_request(
                "POST",
                f"{self.ig_user_id}/media_publish",
                data={"creation_id": container_id},
            )
            media_id = str(published.get("id", ""))
            if not media_id:
                raise MetaPublisherError(f"Meta nie zwróciło media_id: {published}")

            permalink = ""
            timestamp = ""
            try:
                media = await self._graph_request(
                    "GET", media_id, params={"fields": "permalink,timestamp"}
                )
                permalink = media.get("permalink") or ""
                timestamp = media.get("timestamp") or ""
            except MetaPublisherError as e:
                logger.warning(f"Published {media_id} but permalink fetch failed: {e}")

            return PublishResult(
                external_id=media_id,
                permalink=permalink,
                published_at=timestamp or datetime.now(timezone.utc).isoformat(),
            )
        finally:
            self._revoke_tokens(tokens)

    async def add_comment(self, media_id: str, message: str) -> str:
        """
        Posts a comment on own IG media via POST /{ig-media-id}/comments.
        Requires instagram_manage_comments scope. Returns the comment id.
        Raises MetaPublisherError on Graph/network failure — callers treat
        comment failure as non-fatal (publish already succeeded).
        """
        self._require_config()
        resp = await self._graph_request(
            "POST", f"{media_id}/comments", data={"message": message}
        )
        comment_id = str(resp.get("id", ""))
        if not comment_id:
            raise MetaPublisherError(f"Meta nie zwróciło comment_id: {resp}")
        return comment_id

    async def get_comments(self, media_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        """GET /{media-id}/comments — used to resolve 'unconfirmed' first-comment
        attempts and sync inbound comments. Raises MetaPublisherError on failure."""
        self._require_config()
        data = await self._graph_request(
            "GET",
            f"{media_id}/comments",
            params={"fields": "id,text,timestamp,username,from", "limit": str(limit)},
        )
        return data.get("data", []) or []

    async def reply_to_comment(self, comment_id: str, message: str) -> str:
        """POST /{comment-id}/replies — public reply to a comment. Returns reply id."""
        self._require_config()
        resp = await self._graph_request(
            "POST", f"{comment_id}/replies", data={"message": message}
        )
        reply_id = str(resp.get("id", ""))
        if not reply_id:
            raise MetaPublisherError(f"Meta nie zwróciło reply id: {resp}")
        return reply_id

    async def get_metrics(self) -> AccountMetrics:
        """Account-level analytics: followers, media count, 28d reach/impressions."""
        self._require_config()
        data = await self._graph_request(
            "GET",
            self.ig_user_id,
            params={"fields": "username,followers_count,media_count"},
        )

        reach_30d: Optional[int] = None
        impressions_30d: Optional[int] = None
        try:
            # Graph ~v22+ killed account-level 'impressions' (replaced by
            # 'views') and prefers total_value aggregation over a since/until
            # window. 'views' is the direct successor metric, so it fills the
            # impressions_last_30d field (same concept, new upstream name).
            now = int(datetime.now(timezone.utc).timestamp())
            since = now - 28 * 86400
            insights = await self._graph_request(
                "GET",
                f"{self.ig_user_id}/insights",
                params={
                    "metric": "reach,views",
                    "period": "day",
                    "metric_type": "total_value",
                    "since": str(since),
                    "until": str(now),
                },
            )
            for entry in insights.get("data", []):
                total_value = (entry.get("total_value") or {}).get("value")
                if total_value is None:
                    values = entry.get("values") or []
                    total_value = sum(v.get("value", 0) for v in values if isinstance(v, dict))
                if entry.get("name") == "reach":
                    reach_30d = int(total_value or 0)
                elif entry.get("name") in ("views", "impressions"):
                    impressions_30d = int(total_value or 0)
        except MetaPublisherError as e:
            logger.warning(f"Account insights unavailable (non-fatal): {e}")

        return AccountMetrics(
            username=data.get("username", ""),
            followers_count=int(data.get("followers_count", 0) or 0),
            media_count=int(data.get("media_count", 0) or 0),
            reach_last_30d=reach_30d,
            impressions_last_30d=impressions_30d,
        )

    async def get_post_insights(self, media_id: str) -> PostInsights:
        """Engagement metrics for a single published post (closed feedback loop)."""
        self._require_config()
        media = await self._graph_request(
            "GET",
            media_id,
            params={"fields": "like_count,comments_count,permalink,media_product_type"},
        )

        # Since Graph ~v22 'impressions'/'plays' are unified into 'views' for
        # all media types (and 'plays' is rejected outright on v24+). Legacy
        # names stay as fallbacks for older pinned versions.
        metrics = "views,reach,saved,shares"

        metric_map: Dict[str, int] = {}
        try:
            insights = await self._graph_request("GET", f"{media_id}/insights", params={"metric": metrics})
        except MetaPublisherError as e:
            err_msg = str(e).lower()
            if "must be one of" in err_msg or "not support" in err_msg or "impressions" in err_msg or "views" in err_msg:
                try:
                    insights = await self._graph_request("GET", f"{media_id}/insights", params={"metric": "impressions,reach,saved,shares"})
                except MetaPublisherError:
                    try:
                        insights = await self._graph_request("GET", f"{media_id}/insights", params={"metric": "carousel_album_impressions,carousel_album_reach,carousel_album_saved,carousel_album_engagement"})
                    except MetaPublisherError as e3:
                        logger.warning(f"Media insights completely unavailable after fallbacks: {e3}")
                        insights = {}
            else:
                logger.warning(f"Media insights unavailable: {e}")
                insights = {}

        for entry in insights.get("data", []):
            values = entry.get("values") or []
            if values and isinstance(values[0], dict):
                raw_name = entry.get("name", "")
                # 'views' is the current name for what used to be impressions/plays
                norm_name = (
                    raw_name.replace("carousel_album_", "")
                    .replace("plays", "impressions")
                    .replace("views", "impressions")
                )
                metric_map[norm_name] = int(values[0].get("value", 0) or 0)

        return PostInsights(
            media_id=media_id,
            permalink=media.get("permalink") or "",
            like_count=int(media.get("like_count", 0) or 0),
            comments_count=int(media.get("comments_count", 0) or 0),
            saved_count=metric_map.get("saved"),
            shares_count=metric_map.get("shares"),
            reach=metric_map.get("reach"),
            impressions=metric_map.get("impressions") or metric_map.get("plays"),
        )

    async def fetch_recent_media(self, limit: int = 25) -> List[Dict[str, Any]]:
        """
        Lists the account's own media WITH captions — used by PersonaService
        to mine the creator's authentic writing style.
        """
        self._require_config()
        data = await self._graph_request(
            "GET",
            f"{self.ig_user_id}/media",
            params={
                "fields": "id,caption,timestamp,media_type,like_count,comments_count,permalink",
                "limit": str(min(max(int(limit), 1), 100)),
            },
        )
        items = data.get("data", [])
        if not isinstance(items, list):
            raise MetaPublisherError(f"Meta zwróciło nieoczekiwaną listę mediów: {data}")
        return items
