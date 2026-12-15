from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional
from pydantic import BaseModel, Field


class PostNotApprovedError(Exception):
    """Raised when an attempt is made to publish a post without explicit human approval."""
    pass


class MediaUploadResult(BaseModel):
    platform: str = "instagram"
    media_id: str
    container_id: Optional[str] = None
    status: str = "uploaded"  # 'uploaded', 'processing', 'ready', 'failed'


class PublishResult(BaseModel):
    platform: str = "instagram"
    external_id: str
    permalink: str
    published_at: str
    error: Optional[str] = None


class AccountMetrics(BaseModel):
    username: str
    followers_count: int
    media_count: int
    reach_last_30d: Optional[int] = None
    impressions_last_30d: Optional[int] = None


class PostInsights(BaseModel):
    media_id: str
    permalink: str
    like_count: int = 0
    comments_count: int = 0
    saved_count: Optional[int] = None
    shares_count: Optional[int] = None
    reach: Optional[int] = None
    impressions: Optional[int] = None


class MetaPublisherContract(ABC):
    """
    Contract specification for Devin: Meta Graph API integration for Instagram Direct Publishing.
    Must support single image posts, carousels, and reels.
    Guaranteed by Human-in-the-loop security gate.
    """

    @abstractmethod
    async def verify_token(self) -> bool:
        """Verifies if current IG / FB Graph API access token is valid and unexpired."""
        ...

    @abstractmethod
    async def upload_media_container(
        self,
        image_url_or_path: str,
        caption: str,
        is_carousel: bool = False,
    ) -> MediaUploadResult:
        """
        Creates an Instagram Media Container via POST /{ig-user-id}/media.
        Returns the container ID for status polling or immediate publishing.
        """
        ...

    @abstractmethod
    async def publish_post(
        self,
        container_id: str,
        is_approved: bool,
        scheduled_publish_time: Optional[str] = None,
    ) -> PublishResult:
        """
        Publishes the media container via POST /{ig-user-id}/media_publish.
        CRITICAL GUARDRAIL: Must immediately raise PostNotApprovedError if is_approved is False!
        """
        ...

    @abstractmethod
    async def get_metrics(self) -> AccountMetrics:
        """Fetches account-level analytics from Graph API."""
        ...

    @abstractmethod
    async def get_post_insights(self, media_id: str) -> PostInsights:
        """
        Fetches engagement metrics for an individual published post.
        Feeds the closed feedback loop so the system learns what content performs best.
        """
        ...
