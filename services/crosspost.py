"""
Cross-posting to Facebook Page and Threads — replicates what the Instagram
app's "share to Facebook / Threads" toggles did client-side.

Each platform is opt-in via env vars and fails independently: a broken FB
token must never roll back a successful Instagram publish.

    FB_PAGE_ACCESS_TOKEN + FB_PAGE_ID     -> POST /{page}/photos|videos|feed
    THREADS_ACCESS_TOKEN (+THREADS_USER_ID) -> graph.threads.net containers

Media delivery uses the same one-shot public URL mechanism as MetaPublisher
(Meta/Threads pull from URL server-side); tokens minted here are revoked
once the platform confirms the upload.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from services.media_links import media_links
from services.meta_publisher_impl import MetaPublisher
from services.token_manager import TokenManager

logger = logging.getLogger(__name__)

THREADS_TEXT_LIMIT = 500


def _resolve_public_urls(media: List[str]) -> tuple[List[str], List[str]]:
    """
    Maps local paths to one-shot public URLs (or passes http(s) through).
    Returns (urls, minted_tokens) — caller should revoke tokens when done.
    """
    urls: List[str] = []
    tokens: List[str] = []
    base = os.getenv("MEDIA_PUBLIC_BASE_URL", "").strip().rstrip("/")
    for m in media:
        m = (m or "").strip()
        if not m:
            continue
        if m.startswith(("http://", "https://")):
            urls.append(m)
            continue
        local = Path(m)
        if not local.is_absolute():
            local = Path(os.getcwd()) / local
        if not local.exists() or not base:
            raise RuntimeError(
                f"Cross-post: '{m}' nie jest osiągalny publicznie "
                f"(brak pliku lub MEDIA_PUBLIC_BASE_URL)."
            )
        token = media_links.mint(local)
        tokens.append(token)
        urls.append(f"{base}/media/once/{token}")
    return urls, tokens


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


class FacebookPagePublisher:
    """Publishes to a Facebook Page via a Page access token."""

    def __init__(
        self,
        token: Optional[str] = None,
        page_id: Optional[str] = None,
        token_manager: Optional[TokenManager] = None,
    ) -> None:
        if token is not None:
            self._token_manager = None
            self.token = token.strip()
            self.page_id = (page_id or os.getenv("FB_PAGE_ID", "")).strip()
        else:
            self._token_manager = token_manager or TokenManager()
            self.token = (self._token_manager.peek_token("facebook_page") or "").strip()
            self.page_id = (page_id or self._token_manager.get_account_id("facebook_page")).strip()
        self.version = os.getenv("META_API_VERSION", "v24.0").strip()

    async def _sync_credentials_from_vault(self) -> None:
        if self._token_manager is None:
            return
        try:
            token = await self._token_manager.get_token("facebook_page")
            if token:
                self.token = token.strip()
            account_id = self._token_manager.get_account_id("facebook_page")
            if account_id:
                self.page_id = account_id
        except Exception as e:
            logger.warning(f"Facebook vault credential resolution failed: {e}")

    @property
    def is_configured(self) -> bool:
        return bool(self.token and self.page_id)

    @property
    def _base(self) -> str:
        return f"https://graph.facebook.com/{self.version}"

    async def verify(self) -> Dict[str, Any]:
        await self._sync_credentials_from_vault()
        if not self.is_configured:
            return {"configured": False, "ok": False,
                    "detail": "brak credential vault dla Facebook Page"}
        try:
            async with httpx.AsyncClient(timeout=15) as cl:
                r = await cl.get(
                    f"{self._base}/{self.page_id}",
                    params={"fields": "id,name"},
                    headers={"Authorization": f"Bearer {self.token}"},
                )
            data = r.json()
            if r.status_code >= 400 or "error" in data:
                return {"configured": True, "ok": False,
                        "detail": (data.get("error") or {}).get("message", "błąd API")}
            return {"configured": True, "ok": True,
                    "detail": f"strona: {data.get('name', self.page_id)}"}
        except Exception as e:
            return {"configured": True, "ok": False, "detail": f"network: {e}"}

    async def publish(self, media: List[str], caption: str) -> Dict[str, Any]:
        """
        Publishes photo(s) or a video to the Page.
        - 1 image  -> POST /{page}/photos
        - N images -> unpublished photos + POST /{page}/feed (attached_media)
        - video    -> POST /{page}/videos (file_url pull)
        """
        await self._sync_credentials_from_vault()
        if not self.is_configured:
            raise RuntimeError("Facebook Page nie jest skonfigurowany.")
        urls, tokens = _resolve_public_urls(media)
        if not urls:
            raise RuntimeError("Cross-post FB: brak mediów.")
        try:
            async with httpx.AsyncClient(timeout=60) as cl:
                if MetaPublisher.media_kind(media[0]) == "video":
                    r = await cl.post(
                        f"{self._base}/{self.page_id}/videos",
                        data={"file_url": urls[0], "description": caption,
                              "access_token": self.token},
                    )
                elif len(urls) > 1:
                    ids = []
                    for u in urls[:10]:
                        r = await cl.post(
                            f"{self._base}/{self.page_id}/photos",
                            data={"url": u, "published": "false",
                                  "access_token": self.token},
                        )
                        d = r.json()
                        if "error" in d:
                            raise RuntimeError(d["error"].get("message", "FB photos error"))
                        ids.append(d["id"])
                    payload: Dict[str, Any] = {
                        "message": caption, "access_token": self.token,
                    }
                    for i, pid in enumerate(ids):
                        payload[f"attached_media[{i}]"] = f'{{"media_fbid":"{pid}"}}'
                    r = await cl.post(f"{self._base}/{self.page_id}/feed", data=payload)
                else:
                    r = await cl.post(
                        f"{self._base}/{self.page_id}/photos",
                        data={"url": urls[0], "caption": caption,
                              "access_token": self.token},
                    )
            data = r.json()
            if r.status_code >= 400 or "error" in data:
                raise RuntimeError((data.get("error") or {}).get("message", "FB publish error"))
            return {"service": "facebook", "ok": True,
                    "external_id": data.get("id") or data.get("post_id")}
        finally:
            for t in tokens:
                media_links.revoke(t)


class ThreadsPublisher:
    """Publishes to Threads via the Threads API (graph.threads.net)."""

    BASE = "https://graph.threads.net/v1.0"
    REFRESH_URL = "https://graph.threads.net/refresh_access_token"

    def __init__(
        self,
        token: Optional[str] = None,
        user_id: Optional[str] = None,
        token_manager: Optional[TokenManager] = None,
    ) -> None:
        if token is not None:
            self._token_manager = None
            self.token = token.strip()
            self.user_id = (user_id or os.getenv("THREADS_USER_ID", "")).strip() or "me"
        else:
            self._token_manager = token_manager or TokenManager()
            self.token = (self._token_manager.peek_token("threads") or "").strip()
            self.user_id = (
                user_id or self._token_manager.get_account_id("threads") or "me"
            ).strip() or "me"

    async def _sync_credentials_from_vault(self) -> None:
        if self._token_manager is None:
            return
        try:
            token = await self._token_manager.get_token("threads")
            if token:
                self.token = token.strip()
            account_id = self._token_manager.get_account_id("threads")
            if account_id:
                self.user_id = account_id
        except Exception as e:
            logger.warning(f"Threads vault credential resolution failed: {e}")

    @property
    def is_configured(self) -> bool:
        return bool(self.token)

    async def verify(self) -> Dict[str, Any]:
        await self._sync_credentials_from_vault()
        if not self.is_configured:
            return {"configured": False, "ok": False,
                    "detail": "brak credential vault dla Threads"}
        try:
            async with httpx.AsyncClient(timeout=15) as cl:
                r = await cl.get(
                    f"{self.BASE}/me",
                    params={"fields": "id,username"},
                    headers={"Authorization": f"Bearer {self.token}"},
                )
            data = r.json()
            if r.status_code >= 400 or "error" in data:
                return {"configured": True, "ok": False,
                        "detail": (data.get("error") or {}).get("message", "błąd API")}
            return {"configured": True, "ok": True,
                    "detail": f"@{data.get('username', '?')}"}
        except Exception as e:
            return {"configured": True, "ok": False, "detail": f"network: {e}"}

    async def refresh_token(self) -> bool:
        """
        Refreshes the rotating Threads credential through TokenManager.
        Rotation persists only to the encrypted social_accounts vault — never
        back to process env or .env. Explicit constructor tokens are test-only
        and therefore are not rotated here.
        """
        if self._token_manager is None or not self.is_configured:
            return False
        ok = await self._token_manager.refresh_provider("threads", force=True)
        if ok:
            self.token = (self._token_manager.peek_token("threads") or self.token).strip()
        return ok

    async def _create_container(self, cl: httpx.AsyncClient, **fields) -> str:
        r = await cl.post(f"{self.BASE}/{self.user_id}/threads",
                          data={**fields, "access_token": self.token})
        data = r.json()
        if r.status_code >= 400 or "error" in data:
            raise RuntimeError((data.get("error") or {}).get("message", "Threads container error"))
        return str(data["id"])

    async def _wait_container(self, cl: httpx.AsyncClient, cid: str, timeout: float = 120.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            r = await cl.get(
                f"{self.BASE}/{cid}",
                params={"fields": "status"},
                headers={"Authorization": f"Bearer {self.token}"},
            )
            status = (r.json() or {}).get("status")
            if status == "FINISHED":
                return
            if status in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Threads container status: {status}")
            await asyncio.sleep(3)
        raise RuntimeError("Threads container timeout")

    async def publish(
        self, media: List[str], caption: str, text: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Text limit is 500 chars; carousels go through children containers.
        `text` = pre-composed Threads variant (LLMCopywriter); when absent the
        IG caption is truncated to the limit as a bare-minimum fallback.
        """
        await self._sync_credentials_from_vault()
        if not self.is_configured:
            raise RuntimeError("Threads nie jest skonfigurowany.")
        media = [m for m in (media or []) if m]
        urls, tokens = _resolve_public_urls(media)
        text = _truncate(text or caption, THREADS_TEXT_LIMIT)
        if not urls and not text.strip():
            raise RuntimeError("Cross-post Threads: brak tekstu i mediów.")
        try:
            async with httpx.AsyncClient(timeout=60) as cl:
                kind = "text"
                if not urls:
                    cid = await self._create_container(
                        cl,
                        media_type="TEXT",
                        text=text,
                    )
                elif len(urls) > 1:
                    children = []
                    video_children = []
                    for m, u in zip(media, urls):
                        child_kind = MetaPublisher.media_kind(m)
                        child_id = await self._create_container(
                            cl,
                            media_type="VIDEO" if child_kind == "video" else "IMAGE",
                            **({"video_url": u} if child_kind == "video" else {"image_url": u}),
                            is_carousel_item="true",
                        )
                        children.append(child_id)
                        if child_kind == "video":
                            video_children.append(child_id)
                    for child_id in video_children:
                        await self._wait_container(cl, child_id)
                    cid = await self._create_container(
                        cl, media_type="CAROUSEL", children=",".join(children),
                        text=text,
                    )
                    kind = "carousel"
                else:
                    kind = MetaPublisher.media_kind(media[0])
                    cid = await self._create_container(
                        cl,
                        media_type="VIDEO" if kind == "video" else "IMAGE",
                        **({"video_url": urls[0]} if kind == "video" else {"image_url": urls[0]}),
                        text=text,
                    )
                if kind in {"video", "carousel"}:
                    await self._wait_container(cl, cid)
                r = await cl.post(
                    f"{self.BASE}/{self.user_id}/threads_publish",
                    data={"creation_id": cid, "access_token": self.token},
                )
                data = r.json()
                if r.status_code >= 400 or "error" in data:
                    raise RuntimeError((data.get("error") or {}).get("message", "Threads publish error"))
                return {"service": "threads", "ok": True, "external_id": data.get("id")}
        finally:
            for t in tokens:
                media_links.revoke(t)


class CrosspostService:
    """Fans a published IG post out to FB Page and Threads — best-effort."""

    def __init__(self, token_manager: Optional[TokenManager] = None) -> None:
        self.token_manager = token_manager or TokenManager()
        self.facebook = FacebookPagePublisher(token_manager=self.token_manager)
        self.threads = ThreadsPublisher(token_manager=self.token_manager)

    async def publish_all(
        self,
        media: List[str],
        caption: str,
        threads_text: Optional[str] = None,
        targets: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        requested = set(targets or ("facebook", "threads"))
        results: List[Dict[str, Any]] = []
        for name, pub in (("facebook", self.facebook), ("threads", self.threads)):
            if name not in requested:
                continue
            if not pub.is_configured:
                results.append({"service": name, "ok": False, "error": "not configured"})
                continue
            try:
                if name == "threads":
                    results.append(await pub.publish(media, caption, text=threads_text))
                else:
                    results.append(await pub.publish(media, caption))
            except Exception as e:
                logger.warning(f"Cross-post to {name} failed: {e}")
                results.append({"service": name, "ok": False, "error": str(e)})
        return results

    async def health(self) -> Dict[str, Dict[str, Any]]:
        fb, th = await asyncio.gather(self.facebook.verify(), self.threads.verify())
        return {"facebook": fb, "threads": th}
