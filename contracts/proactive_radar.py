from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import List, Literal, Optional
from pydantic import BaseModel, Field


TriggerType = Literal[
    "bgg_hotness_surge",
    "shelf_neglected_gem",
    "anniversary_or_expansion",
    "solo_community_trend",
    "publisher_news",
    "crowdfunding_alert",
    "community_activity",
    "forum_hot",
]


class HotnessGame(BaseModel):
    id: str
    rank: int
    name: str
    year_published: Optional[int] = None
    thumbnail_url: Optional[str] = None


class ShelfGameSummary(BaseModel):
    id: str
    name: str
    year_published: Optional[int] = None
    weight: Optional[float] = None
    rating_avg: Optional[float] = None
    is_expansion: bool = False
    last_posted_at: Optional[str] = None  # ISO timestamp
    post_count: int = 0


class IdeaSuggestion(BaseModel):
    id: str
    game_id: str
    game_name: str
    suggested_title: str
    starter_notes: str
    trigger_type: TriggerType
    reasoning: str
    urgency: Literal["high", "medium", "low"] = "medium"
    bgg_hotness_rank: Optional[int] = None
    confidence_score: float = Field(default=0.85, ge=0.0, le=1.0)
    # Stable dedup key for persistence (e.g. 'hot:167791', 'rss:<guid>',
    # 'gf:<urlName>') — lets the backend remember which ideas already
    # produced a Kanban card across weeks.
    source_ref: Optional[str] = None


class ProactiveRadarReport(BaseModel):
    generated_at: str
    total_shelf_games: int
    hotness_matches_count: int
    suggested_ideas: List[IdeaSuggestion]
    recommended_post_day: Optional[str] = None  # e.g. "Wtorek 29.09, 20:00 • Środa 30.09, 12:00"


class ProactiveRadarContract(ABC):
    """
    Contract specification for Devin:
    Proactive Intelligence Radar for @botan_gra_sam.
    
    Transforms passive collection browsing into an autonomous topic suggestion engine.
    Scans the user's shelf games, cross-references with BGG The Hotness and posting history,
    and automatically feeds the Kanban 'ideas' column with timely post briefs.
    """

    @abstractmethod
    async def scan_hotness_cross_reference(
        self,
        shelf: List[ShelfGameSummary],
        hotness: List[HotnessGame],
    ) -> List[IdeaSuggestion]:
        """
        Cross-references BGG Hotness with the user's shelf.
        Flags when a game owned by the user is currently trending on BGG.
        """
        ...

    @abstractmethod
    async def scan_neglected_shelf_gems(
        self,
        shelf: List[ShelfGameSummary],
        min_rating: float = 7.5,
        days_since_last_post: int = 60,
    ) -> List[IdeaSuggestion]:
        """
        Detects high-rated games from the user's collection that haven't been featured
        in a long time (preventing feed monotony and rediscovering hidden gems).
        """
        ...

    @abstractmethod
    async def generate_weekly_pipeline_proposals(
        self,
        shelf: List[ShelfGameSummary],
        hotness: List[HotnessGame],
        proposals_count: int = 3,
    ) -> ProactiveRadarReport:
        """
        Synthesizes the top 3 weekly post candidates ready to be injected
        straight into the Kanban board's 'ideas' column.
        """
        ...
