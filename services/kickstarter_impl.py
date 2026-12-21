"""
KickstarterRadar — implementation of GamefoundScraperContract using Kicktraq RSS feeds.
This enables a Zero-Auth architecture without heavy browsers.
"""
import asyncio
import logging
import re
import urllib.request
from typing import Any, List, Optional

import feedparser

from contracts.gamefound_scraper import CrowdfundingCampaign, GamefoundScraperContract
from contracts.proactive_radar import IdeaSuggestion

logger = logging.getLogger(__name__)


def _format_days_left(days_left: float) -> str:
    days = max(1, round(days_left or 0))
    if days == 1:
        return "Został 1 dzień"
    if 2 <= days % 10 <= 4 and not 12 <= days % 100 <= 14:
        return f"Zostały {days} dni"
    return f"Zostało {days} dni"


class KickstarterRadar(GamefoundScraperContract):
    """Crowdfunding campaign tracker using Kicktraq RSS for Kickstarter tabletop games."""

    LATEST_RSS_URL = "https://www.kicktraq.com/categories/games/tabletop%20games/latest.rss"
    ENDING_RSS_URL = "https://www.kicktraq.com/categories/games/tabletop%20games/ending.rss"

    def _fetch_and_parse(self, url: str) -> List[CrowdfundingCampaign]:
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
            with urllib.request.urlopen(req, timeout=10) as resp:
                xml = resp.read()
            feed = feedparser.parse(xml)
            campaigns = []
            for entry in feed.entries:
                campaign = self._to_campaign(entry)
                if campaign:
                    campaigns.append(campaign)
            return campaigns
        except Exception as e:
            logger.warning(f"Kicktraq RSS fetch failed for {url}: {e}")
            return []

    def _to_campaign(self, entry: Any) -> Optional[CrowdfundingCampaign]:
        title = entry.get("title", "")
        if not title:
            return None
        
        link = entry.get("link", "")
        # Extract slug from kicktraq link: http://www.kicktraq.com/projects/creator/slug/
        match = re.search(r"/projects/[^/]+/([^/]+)/", link)
        slug = match.group(1) if match else re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')
        ks_url = f"https://www.kickstarter.com/projects/dummy/{slug}" if not match else link.replace("kicktraq.com", "kickstarter.com")

        summary = entry.get("summary", "")
        
        # Regex to extract amount raised, percent, and goal from summary
        # e.g., [currently $187 (187%) of $100 goal]
        raised = 0.0
        percent = 0.0
        currency = "USD"
        stats_match = re.search(r"currently\s+([^\d]+)?([\d,]+)\s+\(([\d,]+)%\)\s+of\s+[^\d]?([\d,]+)\s+goal", summary)
        if stats_match:
            try:
                raised = float(stats_match.group(2).replace(',', ''))
                percent = float(stats_match.group(3).replace(',', ''))
            except ValueError:
                pass

        # Try to extract image
        img_match = re.search(r'src="([^"]+)"', summary)
        img_url = img_match.group(1) if img_match else None

        return CrowdfundingCampaign(
            campaign_id=slug,
            platform="kickstarter",
            title=title,
            publisher_name="Unknown", # Kicktraq feed doesn't clearly provide the publisher name
            banner_image_url=img_url,
            funding_percent=percent,
            amount_raised=raised,
            currency=currency,
            backers_count=0, # Not in Kicktraq summary
            days_left=30, # Defaulting
            has_solo_mode=True, # Radar evaluates it later
            url=ks_url,
            status="active"
        )

    async def fetch_trending_campaigns(self, limit: int = 15) -> List[CrowdfundingCampaign]:
        campaigns = await asyncio.to_thread(self._fetch_and_parse, self.LATEST_RSS_URL)
        return campaigns[:limit]

    async def fetch_ending_soon(self, hours_left: int = 48) -> List[CrowdfundingCampaign]:
        campaigns = await asyncio.to_thread(self._fetch_and_parse, self.ENDING_RSS_URL)
        for c in campaigns:
            c.days_left = 2
        return campaigns

    async def search_campaign(self, title: str) -> Optional[CrowdfundingCampaign]:
        campaigns = await asyncio.to_thread(self._fetch_and_parse, self.LATEST_RSS_URL)
        title_lower = title.lower()
        for c in campaigns:
            if title_lower in c.title.lower():
                return c
        return None

    async def suggest_ideas(self, known_games: List[str]) -> List[IdeaSuggestion]:
        ideas = []
        try:
            # Trending
            trending = await self.fetch_trending_campaigns(limit=5)
            for c in trending:
                ideas.append(
                    IdeaSuggestion(
                        id=f"idea_ks_{c.campaign_id}",
                        game_id="",
                        game_name="Kickstarter",
                        trigger_type="crowdfunding_alert",
                        source_ref=f"ks:{c.campaign_id}",
                        suggested_title=f"Hot na Kickstarterze: {c.title}",
                        starter_notes=f"Kampania zebrała {c.funding_percent}%. Warto sprawdzić, jeśli lubisz te klimaty.\nLink: {c.url}",
                        reasoning=f"Gorący projekt na Kickstarterze, zebrano {c.funding_percent}%.\nLink: {c.url}",
                        urgency="medium",
                        confidence_score=0.7,
                    )
                )
            
            # Ending soon
            ending = await self.fetch_ending_soon(hours_left=48)
            for c in ending[:3]:
                ideas.append(
                    IdeaSuggestion(
                        id=f"idea_ks_ending_{c.campaign_id}",
                        game_id="",
                        game_name="Kickstarter",
                        trigger_type="crowdfunding_alert",
                        source_ref=f"ks:{c.campaign_id}",
                        suggested_title=f"Ostatnie godziny na KS: {c.title}",
                        starter_notes=f"Zbiórka kończy się niedługo! Zebrano {c.amount_raised} ({c.funding_percent}%). {_format_days_left(c.days_left)}.\nLink: {c.url}",
                        reasoning=f"Końcówka kampanii, zebrano {c.funding_percent}%. {_format_days_left(c.days_left)}.\nLink: {c.url}",
                        urgency="high",
                        confidence_score=0.9,
                    )
                )
        except Exception as e:
            logger.warning(f"Kickstarter radar suggest_ideas failed: {e}")
        
        return ideas
