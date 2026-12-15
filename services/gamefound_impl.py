"""
GamefoundRadar — implementation of GamefoundScraperContract against the
official Gamefound public API (no auth required):

    GET /api/public/projects/getActiveCrowdfundingProjects
    GET /api/public/projects/getCrowdfundingProject?urlName=<slug>

The contract stays the isolation boundary: if Gamefound changes its schema,
only this adapter needs updating. Network failures degrade to empty lists —
the radar simply reports fewer ideas.
"""
from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from contracts.gamefound_scraper import CrowdfundingCampaign, GamefoundScraperContract
from contracts.proactive_radar import IdeaSuggestion

logger = logging.getLogger(__name__)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _slugify(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", _normalize(title)).strip("-")
    return slug


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


class GamefoundRadar(GamefoundScraperContract):
    """Crowdfunding campaign tracker for Gamefound's public API."""

    BASE_URL = "https://gamefound.com/api/public/projects"

    def __init__(self, timeout_s: float = 20.0):
        self.timeout_s = timeout_s
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"User-Agent": "InstaManager/1.0 (@botan_gra_sam)"},
                timeout=aiohttp.ClientTimeout(total=self.timeout_s),
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        session = await self._get_session()
        async with session.get(f"{self.BASE_URL}/{path.lstrip('/')}", params=params) as resp:
            resp.raise_for_status()
            return await resp.json(content_type=None)

    @staticmethod
    def _to_campaign(d: Dict[str, Any]) -> CrowdfundingCampaign:
        now = datetime.now(timezone.utc)
        start = _parse_dt(d.get("campaignStartDate"))
        end = _parse_dt(d.get("campaignEndDate"))
        goal = float(d.get("campaignGoal") or 0)
        raised = float(d.get("fundsGathered") or 0)
        days_left = (
            max(0, math.ceil((end - now).total_seconds() / 86400))
            if end else 0
        )

        if start and start > now:
            status = "upcoming"
        elif end and end < now:
            status = "ended"
        else:
            status = "active"

        text = f"{d.get('projectName', '')} {d.get('shortDescription', '')}"
        return CrowdfundingCampaign(
            campaign_id=str(d.get("projectUrlName") or d.get("projectName") or ""),
            platform="gamefound",
            title=d.get("projectName") or "Untitled campaign",
            publisher_name=d.get("creatorName") or "Unknown",
            banner_image_url=d.get("projectImageUrl"),
            funding_percent=round(raised / goal * 100, 1) if goal > 0 else 0.0,
            amount_raised=raised,
            currency=d.get("currencyShortName") or "EUR",
            backers_count=int(d.get("backerCount") or 0),
            days_left=days_left,
            has_solo_mode="solo" in _normalize(text),
            url=d.get("projectHomeUrl") or "",
            status=status,
        )

    async def _fetch_active(self) -> List[CrowdfundingCampaign]:
        data = await self._get_json("getActiveCrowdfundingProjects")
        if not isinstance(data, list):
            return []
        return [self._to_campaign(d) for d in data if isinstance(d, dict)]

    async def fetch_trending_campaigns(self, limit: int = 15) -> List[CrowdfundingCampaign]:
        """Top active campaigns by backer momentum."""
        try:
            campaigns = await self._fetch_active()
        except Exception as e:
            logger.warning(f"Gamefound active campaigns fetch failed: {e}")
            return []
        campaigns.sort(key=lambda c: (c.backers_count, c.amount_raised), reverse=True)
        return campaigns[:limit]

    async def fetch_ending_soon(self, hours_left: int = 48) -> List[CrowdfundingCampaign]:
        """Active campaigns in their final `hours_left` hours."""
        try:
            campaigns = await self._fetch_active()
        except Exception as e:
            logger.warning(f"Gamefound ending-soon fetch failed: {e}")
            return []
        max_days = hours_left / 24.0
        ending = [c for c in campaigns if c.status == "active" and 0 < c.days_left <= max_days + 1]
        return sorted(ending, key=lambda c: c.days_left)

    async def search_campaign(self, title: str) -> Optional[CrowdfundingCampaign]:
        """Exact lookup by slug first, then fuzzy match over active campaigns."""
        slug = _slugify(title)
        if slug:
            try:
                data = await self._get_json(
                    "getCrowdfundingProject", params={"urlName": slug}
                )
                if isinstance(data, dict) and data.get("projectName"):
                    return self._to_campaign(data)
            except Exception:
                pass
        try:
            campaigns = await self._fetch_active()
        except Exception as e:
            logger.warning(f"Gamefound search fallback failed: {e}")
            return None
        needle = _normalize(title)
        for c in campaigns:
            if needle in _normalize(c.title) or _normalize(c.title) in needle:
                return c
        return None

    async def suggest_ideas(
        self,
        known_games: Optional[List[Tuple[str, str]]] = None,
        limit: int = 5,
    ) -> List[IdeaSuggestion]:
        """
        Maps hot + closing campaigns to radar IdeaSuggestions
        (trigger_type='crowdfunding_alert', source_ref='gf:<urlName>').
        """
        trending = await self.fetch_trending_campaigns(limit=limit * 2)
        ending_refs = {c.campaign_id for c in await self.fetch_ending_soon(hours_left=72)}

        games = [(gid, _normalize(name)) for gid, name in (known_games or []) if name]
        suggestions: List[IdeaSuggestion] = []
        for c in trending[:limit]:
            matched = next(
                ((gid, name) for gid, name in games if len(name) > 3 and name in _normalize(c.title)),
                None,
            )
            closing = c.campaign_id in ending_refs
            suggestions.append(
                IdeaSuggestion(
                    id=f"idea_gf_{c.campaign_id}",
                    game_id=matched[0] if matched else "",
                    game_name=matched[1] if matched else c.publisher_name,
                    suggested_title=(
                        f"Zbiórka Gamefound: {c.title}"
                    ),
                    starter_notes=(
                        f"Zbiórka \"{c.title}\" ({c.publisher_name}): "
                        f"{c.funding_percent}% celu, {c.backers_count} wspierających, "
                        f"zostało {c.days_left} dni.\nLink: {c.url}"
                        + ("\nDostępny tryb solo." if c.has_solo_mode else "")
                    ),
                    trigger_type="crowdfunding_alert",
                    reasoning=(
                        f"{'Końcówka kampanii (ostatnie 72h). ' if closing else ''}"
                        f"{c.backers_count} wspierających i {c.funding_percent}% finansowania."
                    ),
                    urgency="high" if closing else "medium",
                    confidence_score=min(0.9, 0.5 + c.backers_count / 20000),
                    source_ref=f"gf:{c.campaign_id}",
                )
            )
        return suggestions
