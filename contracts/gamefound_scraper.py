from __future__ import annotations

from abc import ABC, abstractmethod
from typing import List, Optional
from pydantic import BaseModel, Field


class CrowdfundingCampaign(BaseModel):
    campaign_id: str
    platform: str = "gamefound"  # 'gamefound' or 'kickstarter'
    title: str
    publisher_name: str
    banner_image_url: Optional[str] = None
    funding_percent: float
    amount_raised: float
    currency: str = "EUR"
    backers_count: int
    days_left: int
    has_solo_mode: bool = True
    url: str
    status: str = "active"  # 'upcoming', 'active', 'ended'


class GamefoundScraperContract(ABC):
    """
    Contract specification for Devin: Crowdfunding campaign tracker (Gamefound / Kickstarter).
    Monitors hot and closing campaigns with dedicated solo modes.
    """

    @abstractmethod
    async def fetch_trending_campaigns(self, limit: int = 15) -> List[CrowdfundingCampaign]:
        """Fetches top trending campaigns with solo mode interest."""
        ...

    @abstractmethod
    async def fetch_ending_soon(self, hours_left: int = 48) -> List[CrowdfundingCampaign]:
        """Fetches campaigns in their final 48 hours for urgent spotlight posts."""
        ...

    @abstractmethod
    async def search_campaign(self, title: str) -> Optional[CrowdfundingCampaign]:
        """Looks up a specific campaign by title or slug."""
        ...
