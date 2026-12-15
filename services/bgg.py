from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import quote
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from core.models import BoardGame

logger = logging.getLogger(__name__)


class TokenBucket:
    """Rate limiter: default 10 requests per 60 seconds (1 req every 6s)."""
    def __init__(self, rate: float = 10.0, window: float = 60.0):
        self.rate = rate
        self.window = window
        self.tokens = rate
        self.last_refill = time.monotonic()
        self._lock = threading.Lock()

    async def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self.last_refill
                self.tokens = min(self.rate, self.tokens + elapsed * (self.rate / self.window))
                self.last_refill = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
            await asyncio.sleep(0.5)


class BGGError(Exception):
    pass


class BGGUnauthorizedError(BGGError):
    pass


class BGGTimeoutError(BGGError):
    pass


class BGGClient:
    """
    Async BGG XMLAPI2 client with token-bucket rate limiting, 202 retry logic,
    thing batching (up to 20 IDs), and offline sample fallback.
    """
    BASE_URL = "https://boardgamegeek.com/xmlapi2"
    # Internal JSON API used by the BGG frontend — works WITHOUT the
    # application token that XMLAPI2 now requires. Returns item.subtypes.
    GEEKDO_URL = "https://api.geekdo.com/api/geekitems"

    def __init__(
        self,
        username: Optional[str] = None,
        sample_path: Path = Path("assets/sample_collection.json"),
        covers_dir: Path = Path("assets/covers"),
        rate: float = 10.0,
        window: float = 60.0,
    ):
        self.username = username
        self.sample_path = sample_path
        self.covers_dir = covers_dir
        self.throttler = TokenBucket(rate=rate, window=window)
        self._session: Optional[aiohttp.ClientSession] = None
        self._cached_hotness: Optional[Tuple[float, List[Dict[str, Any]], str, str]] = None
        self._hotness_meta: Dict[str, Any] = {
            "source": "unknown",
            "original_source": "unknown",
            "fetched_at": None,
            "cache_age_seconds": None,
        }

    def get_hotness_metadata(self) -> Dict[str, Any]:
        """Returns provenance metadata for the most recent get_hotness() result."""
        return dict(self._hotness_meta)

    def _set_hotness_metadata(
        self,
        source: str,
        original_source: str,
        fetched_at: Optional[str],
        cache_age_seconds: Optional[int],
    ) -> None:
        self._hotness_meta = {
            "source": source,
            "original_source": original_source,
            "fetched_at": fetched_at,
            "cache_age_seconds": cache_age_seconds,
        }

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=45, connect=10)
            headers = {"User-Agent": "InstaManager/1.0 (@botan_gra_sam)"}
            token = os.getenv("BGG_API_TOKEN") or os.getenv("BGG_BEARER_TOKEN")
            if token:
                headers["Authorization"] = f"Bearer {token.strip()}"
            self._session = aiohttp.ClientSession(
                headers=headers,
                timeout=timeout,
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _fetch_with_retry(self, url: str, max_wait: float = 30.0) -> str:
        """Fetch URL with exponential backoff on HTTP 202 (BGG queue processing)."""
        session = await self._get_session()
        start_time = time.monotonic()
        attempt = 0

        while (time.monotonic() - start_time) < max_wait:
            await self.throttler.acquire()
            try:
                async with session.get(url) as resp:
                    if resp.status == 401:
                        raise BGGUnauthorizedError(
                            "BGG API wymaga autoryzacji tokenem (HTTP 401). Wniosek o token jest jeszcze w toku weryfikacji. Skorzystaj z natychmiastowego importu pliku CSV!"
                        )
                    if resp.status == 202:
                        attempt += 1
                        backoff = min(2 ** attempt, 6)
                        logger.info(f"BGG returned 202 Accepted. Retrying in {backoff}s...")
                        await asyncio.sleep(backoff)
                        continue
                    if resp.status == 403:
                        # Cloudflare/WAF occasionally fingerprint-blocks plain
                        # aiohttp; retry once through curl_cffi (Chrome TLS).
                        text = await self._fetch_via_cffi(url)
                        if text is not None:
                            return text
                    resp.raise_for_status()
                    text = await resp.text()
                    if "accepted and will be processed" in text.lower():
                        attempt += 1
                        backoff = min(2 ** attempt, 6)
                        logger.info(f"BGG queue message. Retrying in {backoff}s...")
                        await asyncio.sleep(backoff)
                        continue
                    return text
            except (BGGUnauthorizedError, BGGTimeoutError):
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.warning(f"BGG request error: {e}")
                if (time.monotonic() - start_time) >= max_wait:
                    raise
                await asyncio.sleep(2.0)

        raise BGGTimeoutError(f"BGG request timed out after {max_wait}s for {url}")

    async def _fetch_via_cffi(self, url: str) -> Optional[str]:
        """
        Fallback transport for HTTP 403s: curl_cffi impersonates Chrome's TLS
        fingerprint to slip past Cloudflare blocks. Optional dependency —
        returns None when the package is missing or the attempt fails, and the
        caller falls back to the normal aiohttp error path.
        """
        try:
            import curl_cffi.requests as cffi_requests
        except ImportError:
            logger.warning("curl_cffi not installed — no 403 bypass available.")
            return None
        headers = dict((await self._get_session()).headers)
        try:
            resp = await asyncio.to_thread(
                lambda: cffi_requests.get(
                    url, impersonate="chrome", headers=headers, timeout=45
                )
            )
        except Exception as e:
            logger.warning(f"curl_cffi fallback failed for {url}: {e}")
            return None
        if resp.status_code == 401:
            raise BGGUnauthorizedError(
                "BGG API wymaga autoryzacji tokenem (HTTP 401). Wniosek o token jest jeszcze w toku weryfikacji. Skorzystaj z natychmiastowego importu pliku CSV!"
            )
        if resp.status_code >= 400:
            logger.warning(f"curl_cffi fallback got HTTP {resp.status_code} for {url}")
            return None
        logger.info(f"curl_cffi fallback succeeded for {url}")
        return resp.text

    async def search_games(self, query: str, limit: int = 15) -> List[Dict[str, Any]]:
        """
        Name search on BGG via the legacy geeksearch.php endpoint — the same
        one the BGG website autocomplete hits. Cloudflare fingerprint-blocks
        plain aiohttp here, so curl_cffi (Chrome TLS impersonation) is the
        primary transport; plain aiohttp is the fallback. Returns
        [{id, name, kind}] where kind is 'boardgame'/'boardgameexpansion'.
        """
        q = (query or "").strip()
        if len(q) < 2:
            return []
        url = (
            "https://boardgamegeek.com/geeksearch.php"
            f"?action=search&objecttype=boardgame&q={quote(q)}"
        )
        text = await self._fetch_via_cffi(url)
        if text is None:
            try:
                session = await self._get_session()
                await self.throttler.acquire()
                async with session.get(url) as resp:
                    if resp.status != 200:
                        logger.warning(f"BGG geeksearch HTTP {resp.status}")
                        return []
                    text = await resp.text()
            except Exception as e:
                logger.warning(f"BGG geeksearch failed: {e}")
                return []

        results: List[Dict[str, Any]] = []
        seen: set = set()
        # Rows pair a /boardgame|<exp>/<id>/<slug> href with the thumbnail's
        # alt="Board Game: <name>" — the alt carries the real display name.
        for m in re.finditer(
            r'href="/(boardgame|boardgameexpansion)/(\d+)/[^"]*"[^>]*>\s*<img\s+alt="Board Game: ([^"]+)"',
            text,
        ):
            kind, gid, name = m.group(1), m.group(2), m.group(3).strip()
            if gid in seen:
                continue
            seen.add(gid)
            results.append({"id": gid, "name": name, "kind": kind})
            if len(results) >= limit:
                break
        return results

    async def resolve_game_geekdo(self, game_id: str) -> Optional[Dict[str, Any]]:
        """
        Full context for a BGG thing via the geekdo JSON API (no token needed):
        name, year, subtype, publishers, mechanics, player count, playtime.
        Used for games NOT on the shelf — the result is stored on the kanban
        card as game_ref, never upserted into board_games.
        """
        try:
            session = await self._get_session()
            await self.throttler.acquire()
            async with session.get(
                self.GEEKDO_URL,
                params={"objectid": str(game_id), "objecttype": "thing", "subtype": "boardgame"},
            ) as resp:
                if resp.status != 200:
                    logger.warning(f"geekdo resolve for {game_id}: HTTP {resp.status}")
                    return None
                data = await resp.json(content_type=None)
            item = data.get("item") or {}
            if not item.get("name"):
                return None
            links = item.get("links") or {}

            def _names(key: str, cap: int = 8) -> List[str]:
                return [x.get("name", "") for x in links.get(key, [])][:cap]

            def _int(key: str) -> Optional[int]:
                try:
                    return int(item[key]) if item.get(key) else None
                except (TypeError, ValueError):
                    return None

            return {
                "id": str(item.get("objectid") or game_id),
                "name": item["name"],
                "year_published": _int("yearpublished"),
                "subtype": item.get("subtype"),
                "publishers": _names("boardgamepublisher", 4),
                "mechanics": _names("boardgamemechanic"),
                "designers": _names("boardgamedesigner", 4),
                "min_players": _int("minplayers"),
                "max_players": _int("maxplayers"),
                "min_playtime": _int("minplaytime"),
                "max_playtime": _int("maxplaytime"),
                "image_url": item.get("imageurl"),
            }
        except Exception as e:
            logger.warning(f"geekdo resolve failed for {game_id}: {e}")
            return None

    async def get_subtype_geekdo(self, game_id: str) -> Optional[str]:
        """
        Fetches the authoritative BGG subtype ('boardgame', 'boardgameexpansion',
        'boardgameaccessory', ...) for a single game via the geekdo JSON API —
        no application token needed, unlike XMLAPI2. Returns None on any
        failure (missing item, network error, unexpected payload).
        """
        try:
            session = await self._get_session()
            await self.throttler.acquire()
            async with session.get(
                self.GEEKDO_URL,
                params={"objectid": str(game_id), "objecttype": "thing"},
            ) as resp:
                if resp.status != 200:
                    logger.warning(f"geekdo subtype for {game_id}: HTTP {resp.status}")
                    return None
                data = await resp.json(content_type=None)
            item = data.get("item") or {}
            subtypes = item.get("subtypes") or []
            if "boardgameexpansion" in subtypes:
                return "boardgameexpansion"
            return item.get("subtype") or None
        except Exception as e:
            logger.warning(f"geekdo subtype fetch failed for {game_id}: {e}")
            return None

    def load_offline_sample(self) -> List[BoardGame]:
        """Loads offline sample collection fallback."""
        if not self.sample_path.exists():
            logger.warning(f"Sample path {self.sample_path} does not exist.")
            return []
        try:
            data = json.loads(self.sample_path.read_text(encoding="utf-8"))
            return [BoardGame(**item) for item in data]
        except Exception as e:
            logger.error(f"Error loading offline sample: {e}")
            return []

    async def get_collection(self, username: Optional[str] = None, fallback_to_sample: bool = False) -> List[BoardGame]:
        """
        Fetches user's collection from BGG. If username is not given, returns sample.
        If fallback_to_sample is False, raises BGGError on failure so caller can inform user.
        """
        user = username or self.username
        if not user:
            logger.info("No BGG username specified; returning offline sample collection.")
            return self.load_offline_sample()

        url = f"{self.BASE_URL}/collection?username={user}&stats=1&own=1"
        try:
            xml_text = await self._fetch_with_retry(url, max_wait=30.0)
            return self._parse_collection_xml(xml_text)
        except Exception as e:
            if not fallback_to_sample:
                raise
            logger.warning(f"Failed to fetch BGG collection for {user} ({e}). Falling back to sample.")
            return self.load_offline_sample()

    def _parse_collection_xml(self, xml_text: str) -> List[BoardGame]:
        root = ET.fromstring(xml_text)
        # Check for error elements returned by BGG
        err_msg = root.find(".//error/message")
        if err_msg is not None and err_msg.text:
            raise BGGError(f"BGG: {err_msg.text.strip()}")
        msg_el = root.find("message")
        if msg_el is not None and msg_el.text:
            raise BGGError(f"BGG: {msg_el.text.strip()}")

        games: List[BoardGame] = []

        for item in root.findall("item"):
            bgg_id = item.get("objectid")
            if not bgg_id:
                continue

            subtype = item.get("subtype")
            is_expansion = subtype == "boardgameexpansion"

            name_el = item.find("name")
            name = name_el.text if name_el is not None and name_el.text else "Unknown"

            year_el = item.find("yearpublished")
            year = int(year_el.text) if year_el is not None and year_el.text and year_el.text.isdigit() else None

            image_el = item.find("image")
            image_url = image_el.text if image_el is not None else None

            thumb_el = item.find("thumbnail")
            thumb_url = thumb_el.text if thumb_el is not None else None

            stats_el = item.find("stats")
            min_players, max_players, playing_time, rating_avg, rating_std, users_rated = None, None, None, None, None, None
            if stats_el is not None:
                min_players = int(stats_el.get("minplayers", 0)) or None
                max_players = int(stats_el.get("maxplayers", 0)) or None
                playing_time = int(stats_el.get("playingtime", 0)) or None

                rating_el = stats_el.find("rating")
                if rating_el is not None:
                    users_el = rating_el.find("usersrated")
                    if users_el is not None and users_el.get("value"):
                        try:
                            users_rated = int(users_el.get("value"))
                        except ValueError:
                            pass
                    avg_el = rating_el.find("average")
                    if avg_el is not None and avg_el.get("value"):
                        try:
                            rating_avg = round(float(avg_el.get("value")), 2)
                        except ValueError:
                            pass

            games.append(
                BoardGame(
                    id=bgg_id,
                    name=name,
                    year_published=year,
                    image_url=image_url,
                    thumbnail_url=thumb_url,
                    min_players=min_players,
                    max_players=max_players,
                    playing_time=playing_time,
                    rating_avg=rating_avg,
                    users_rated=users_rated,
                    is_expansion=is_expansion,
                    bgg_subtype=subtype,
                )
            )
        return games

    async def get_hotness(self, force_refresh: bool = False, max_wait: float = 6.0) -> List[Dict[str, Any]]:
        """
        Fetches current BGG The Hotness list (/xmlapi2/hot?type=boardgame).
        Returns list of dicts with rank, id, name, year, thumbnail.
        Cached for 1 hour to ensure fast responses and avoid hitting rate limits.
        """
        now = time.monotonic()
        if not force_refresh and self._cached_hotness is not None:
            cache_time, cached_data, original_source, fetched_at = self._cached_hotness
            if (now - cache_time) < 3600.0:
                self._set_hotness_metadata(
                    source="cache",
                    original_source=original_source,
                    fetched_at=fetched_at,
                    cache_age_seconds=max(0, int(now - cache_time)),
                )
                return cached_data

        url = f"{self.BASE_URL}/hot?type=boardgame"
        try:
            xml_text = await self._fetch_with_retry(url, max_wait=max_wait)
            root = ET.fromstring(xml_text)
            hot_list = []
            for item in root.findall("item"):
                rank = int(item.get("rank", 0))
                bgg_id = item.get("id")
                name_el = item.find("name")
                name = name_el.get("value") if name_el is not None else "Unknown"
                year_el = item.find("yearpublished")
                year = int(year_el.get("value", 0)) if year_el is not None and year_el.get("value") else None
                thumb_el = item.find("thumbnail")
                thumb = thumb_el.get("value") if thumb_el is not None else None

                hot_list.append({
                    "rank": rank,
                    "id": bgg_id,
                    "name": name,
                    "year_published": year,
                    "thumbnail_url": thumb,
                })
            fetched_at = datetime.now(timezone.utc).isoformat()
            self._cached_hotness = (now, hot_list, "live", fetched_at)
            self._set_hotness_metadata("live", "live", fetched_at, 0)
            return hot_list
        except Exception as e:
            logger.warning(f"Failed to fetch BGG hotness ({e}). Returning fallback.")
            sample = self.load_offline_sample()
            fallback_list = [
                {
                    "rank": idx + 1,
                    "id": g.id,
                    "name": g.name,
                    "year_published": g.year_published,
                    "thumbnail_url": g.thumbnail_url,
                }
                for idx, g in enumerate(sample[:10])
            ]
            fetched_at = datetime.now(timezone.utc).isoformat()
            self._cached_hotness = (now, fallback_list, "fallback", fetched_at)
            self._set_hotness_metadata("fallback", "fallback", fetched_at, 0)
            return fallback_list
