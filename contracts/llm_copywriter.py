from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Literal, Optional, Tuple
from pydantic import BaseModel, Field

from core.models import KanbanStatus


LLMProvider = Literal["botex_cloud", "openrouter", "openai", "anthropic", "ollama"]
ToneStyle = Literal["authentic_player", "tactical_deep_dive", "dramatic_story", "honest_critique"]


class BoardGameContext(BaseModel):
    id: str
    name: str
    year_published: Optional[int] = None
    weight: Optional[float] = None
    rating_avg: Optional[float] = None
    user_rating: Optional[float] = None
    last_posted_at: Optional[str] = None
    publishers: List[str] = Field(default_factory=list)
    mechanics: List[str] = Field(default_factory=list)
    designers: List[str] = Field(default_factory=list)
    min_players: Optional[int] = None
    max_players: Optional[int] = None
    min_playtime: Optional[int] = None
    max_playtime: Optional[int] = None


class HookGenerationRequest(BaseModel):
    raw_notes: str
    game: Optional[BoardGameContext] = None
    author_handle: str = "@botan_gra_sam"
    focus_solo: bool = True
    # Editorial angle from the Kanban card (UNBOXING/VERSUS/...). For VERSUS
    # versus_game carries the opponent game's context — any BGG game.
    content_angle: Optional[str] = None
    versus_game: Optional[BoardGameContext] = None
    # Optional per-game memory injection (controller-owned integration will provide it).
    # Expected shape: {"card": str, "excerpts": List[str], "game_title": str}
    game_memory: Optional[Dict[str, Any]] = None
    card_status: Optional[KanbanStatus] = None


class HookOption(BaseModel):
    variant: Literal["situational", "dilemma", "mechanic", "community"]
    headline: str
    rationale: str  # Why this hook works on Instagram algorithm


class HookGenerationResult(BaseModel):
    hooks: Dict[str, str]  # {variant_name: text}
    slop_score: float = Field(0.0, description="0.0 (clean authentic) to 1.0 (pure AI slop)")
    flagged_phrases: List[str] = Field(default_factory=list)
    diversity_warnings: List[str] = Field(default_factory=list)
    max_hook_similarity: float = 0.0
    degraded: bool = False


class RefinedCaptionResult(BaseModel):
    full_caption: str
    hook: str
    body: str
    publisher_tag: Optional[str] = None
    hashtags: List[str]
    threads_text: Optional[str] = None  # ≤500-char Threads rewrite (hashtag-free)
    word_count: int
    char_count: int
    degraded: bool = False


class LLMCopywriterContract(ABC):
    """
    Contract specification for Devin:
    Real LLM Copywriting Assistant for @botan_gra_sam.
    
    Transforms raw player notes into engaging, anti-slop Instagram captions.
    Supports BoteX Cloud (own gateway), OpenRouter, OpenAI, Anthropic, and
    local Ollama.
    """

    @abstractmethod
    async def generate_hooks(self, request: HookGenerationRequest) -> HookGenerationResult:
        """
        Generates 4 distinct, authentic hook variants based on the creator's raw notes.
        MUST reject clichés (e.g. 'W dzisiejszym zabieganym świecie', 'Prawdziwy game-changer').
        """
        ...

    @abstractmethod
    async def compose_caption(
        self,
        notes: str,
        chosen_hook: str,
        game: Optional[BoardGameContext] = None,
        publisher_ig_handle: Optional[str] = None,
        tone: ToneStyle = "authentic_player",
        content_angle: Optional[str] = None,
        versus_game: Optional[BoardGameContext] = None,
        *,
        game_memory: Optional[Dict[str, Any]] = None,
        card_status: Optional[KanbanStatus] = None,
    ) -> RefinedCaptionResult:
        """
        Synthesizes the creator's notes and selected hook into a full, high-converting post.
        Strict rule: MUST NOT exceed 5 hashtags total!
        """
        ...

    @abstractmethod
    def audit_anti_slop(self, text: str) -> Tuple[bool, List[str]]:
        """
        Audits text against banned AI buzzwords and corporate marketing clichés.
        Returns (is_clean, list_of_violations).
        """
        ...
