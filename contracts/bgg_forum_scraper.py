from __future__ import annotations

from abc import ABC, abstractmethod
from typing import List, Optional
from pydantic import BaseModel, Field


class ForumThread(BaseModel):
    thread_id: str
    title: str
    forum_name: str  # General Gaming, News, Solo Board Games, Crowdfunding
    author: str
    reply_count: int
    last_post_at: str
    url: str
    summary_snippet: Optional[str] = None
    is_drama: bool = False
    category: str = "DEBATA"  # DRAMA, SOLO, DEBATA
    game_names_mentioned: List[str] = Field(default_factory=list)


class BGGForumScraperContract(ABC):
    """
    Contract specification for Devin: BGG Forum & Discussion Scraper.
    Monitors hot discussion topics, publisher updates, and solo play reviews.
    """

    @abstractmethod
    async def fetch_hot_threads(self, limit: int = 20) -> List[ForumThread]:
        """Fetches currently trending threads across BGG forums."""
        ...

    @abstractmethod
    async def fetch_solo_gaming_discussions(self, limit: int = 15) -> List[ForumThread]:
        """Fetches active threads from the 1 Player Guild / Solo Gaming subforums."""
        ...

    @abstractmethod
    async def search_threads_for_game(self, game_name: str, limit: int = 10) -> List[ForumThread]:
        """Finds recent discussions and reviews specifically concerning the given board game."""
        ...
