"""
PublisherNewsRadar — official publisher blogs (WordPress/Shopify RSS) as a
100% legal, free trend source for the proactive radar.

Feeds come from the PUBLISHER_RSS_FEEDS env var (comma-separated URLs).
Each feed entry becomes an IdeaSuggestion with trigger_type='publisher_news'
and a stable source_ref ('rss:<guid|link>') so populate-ideas can dedup it
across weeks. Every feed fails independently — one dead feed never blocks
the rest, and no feedparser/network means an empty list, not an exception.
"""
from __future__ import annotations

import logging
import os
import re
import time
from calendar import timegm
from typing import List, Optional, Tuple

import aiohttp

from contracts.proactive_radar import IdeaSuggestion

logger = logging.getLogger(__name__)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _is_reply_title(title: str) -> bool:
    """
    BGG thing feeds (rss/thing/<id>) emit forum traffic — both new threads and
    plain replies like 'Reply: X:: General:: Re: Components'. Replies are
    noise for content ideas, so we keep only new-thread style entries.
    """
    t = _normalize(title)
    if t.startswith(("reply:", "re:")):
        return True
    # BGG reply titles look like 'Reply: <Game>:: <Forum>:: Re: <thread>'.
    last_segment = t.split("::")[-1].strip()
    return last_segment.startswith("re:")


def _entry_timestamp(entry) -> Optional[float]:
    for key in ("published_parsed", "updated_parsed"):
        parsed = getattr(entry, key, None) or entry.get(key)
        if parsed:
            try:
                return float(timegm(parsed))
            except Exception:
                continue
    return None


class PublisherNewsRadar:
    """Fetches publisher RSS feeds and maps fresh entries to idea suggestions."""

    def __init__(
        self,
        feeds: Optional[List[str]] = None,
        max_age_days: int = 14,
        timeout_s: float = 15.0,
        trigger_type: str = "publisher_news",
    ):
        env = os.getenv("PUBLISHER_RSS_FEEDS", "")
        self.feeds = feeds if feeds is not None else [
            u.strip() for u in env.split(",") if u.strip()
        ]
        self.max_age_days = max_age_days
        self.timeout_s = timeout_s
        self.trigger_type = trigger_type

    async def _fetch_feed(self, session: aiohttp.ClientSession, url: str) -> str:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=self.timeout_s)) as resp:
            resp.raise_for_status()
            return await resp.text()

    async def fetch_news(
        self,
        known_games: Optional[List[Tuple[str, str]]] = None,
        limit: int = 15,
        feeds: Optional[List[str]] = None,
        feed_games: Optional[dict] = None,
    ) -> List[IdeaSuggestion]:
        """
        known_games: [(game_id, game_name)] — an entry mentioning a shelf game
        by name gets linked to it (higher confidence + urgency).
        feeds: optional per-call feed list overriding the configured one.
        feed_games: {feed_url: (game_id, game_name)} — hard attribution for
        per-game feeds like BGG's /rss/thing/<id> (no name guessing needed).
        """
        feed_urls = feeds if feeds is not None else self.feeds
        if not feed_urls:
            return []
        try:
            import feedparser
        except ImportError:
            logger.warning("feedparser not installed — RSS radar disabled.")
            return []

        # Longest name first — 'Nemesis: Retaliation' must win over 'Nemesis'
        # when a news title mentions the longer title as a substring match.
        games = sorted(
            ((gid, _normalize(name)) for gid, name in (known_games or []) if name),
            key=lambda g: -len(g[1]),
        )
        cutoff = time.time() - self.max_age_days * 86400
        suggestions: List[IdeaSuggestion] = []
        seen_refs = set()

        async with aiohttp.ClientSession(
            headers={"User-Agent": "InstaManager/1.0"}
        ) as session:
            for url in feed_urls:
                try:
                    content = await self._fetch_feed(session, url)
                    feed = feedparser.parse(content)
                except Exception as e:
                    logger.warning(f"RSS feed {url} failed: {e}")
                    continue

                feed_title = feed.feed.get("title", url) if getattr(feed, "feed", None) else url
                for entry in feed.entries:
                    ts = _entry_timestamp(entry)
                    if ts is not None and ts < cutoff:
                        continue
                    ref = f"rss:{getattr(entry, 'id', None) or entry.get('link') or entry.get('title', '')}"
                    if ref in seen_refs:
                        continue
                    seen_refs.add(ref)

                    title = (entry.get("title") or "").strip()
                    # Reply/Re filtering is scoped to BGG thing feeds — their
                    # titles carry forum replies as 'Reply: Game:: Forum:: Re:
                    # thread'. Publisher blogs legitimately use 'Re:' prefixes.
                    hard_game = (feed_games or {}).get(url)
                    if not title or (hard_game and _is_reply_title(title)):
                        continue
                    matched = hard_game or next(
                        ((gid, name) for gid, name in games if len(name) > 3 and name in _normalize(title)),
                        None,
                    )
                    game_id, game_name = (matched[0], matched[1]) if matched else ("", feed_title)
                    link = entry.get("link", "")

                    suggestions.append(
                        IdeaSuggestion(
                            id=ref.replace("rss:", "idea_rss_"),
                            game_id=game_id,
                            game_name=game_name,
                            suggested_title=(
                                f"News: {title}" if not matched else f"{matched[1].title()}: {title}"
                            ),
                            starter_notes=(
                                f"Z {feed_title}: \"{title}\""
                                + (f"\nLink: {link}" if link else "")
                                + "\nKontekst: relacja z egzemplarzem z półki lub planami wydawcy."
                            ),
                            trigger_type=self.trigger_type,
                            reasoning=(
                                "Wpis z oficjalnego bloga wydawcy."
                                + (" Temat dotyczy gry z Twojej półki." if matched else "")
                            ),
                            urgency="medium" if matched else "low",
                            confidence_score=0.7 if matched else 0.45,
                            source_ref=ref,
                        )
                    )

        suggestions.sort(key=lambda i: (-i.confidence_score, i.suggested_title))
        return suggestions[:limit]
