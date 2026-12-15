from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from contracts.proactive_radar import (
    HotnessGame,
    IdeaSuggestion,
    ProactiveRadarContract,
    ProactiveRadarReport,
    ShelfGameSummary,
)

logger = logging.getLogger(__name__)

POLISH_WEEKDAYS = [
    "Poniedziałek",
    "Wtorek",
    "Środa",
    "Czwartek",
    "Piątek",
    "Sobota",
    "Niedziela",
]

URGENCY_ORDER = {"high": 0, "medium": 1, "low": 2}

# Recommended weekly publish slots (weekday, hour) — based on 2025-26 IG
# engagement studies (Buffer/Sprout/Later/PostPlanify): midweek dominates,
# lunch + evening windows win for hobby content in the CET audience.
RECOMMENDED_SLOTS = [
    (1, 20),  # Wtorek 20:00 — evening leisure peak
    (2, 12),  # Wednesday 12:00 — top lunch-break slot
    (3, 19),  # Czwartek 19:00 — evening, pre-weekend gaming mindset
]


def _normalize_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


class ProactiveRadar(ProactiveRadarContract):
    """
    Proactive Intelligence Radar.

    Cross-references the user's shelf with BGG The Hotness, detects high-rated
    neglected gems, and synthesizes weekly post briefs ready to be injected
    into the Kanban 'ideas' column. Pure, stateless logic — data comes in
    through method arguments (resilience-friendly, fully testable).
    """

    async def scan_hotness_cross_reference(
        self,
        shelf: List[ShelfGameSummary],
        hotness: List[HotnessGame],
    ) -> List[IdeaSuggestion]:
        # Expansions are not standalone post subjects — a 'retrospektywa solo'
        # brief for a stretch-goals box would produce mixed-context cards.
        shelf = [s for s in shelf if not s.is_expansion]
        shelf_by_id = {s.id: s for s in shelf}
        shelf_by_name = {_normalize_name(s.name): s for s in shelf}

        suggestions: List[IdeaSuggestion] = []
        for h in hotness:
            match = shelf_by_id.get(h.id)
            matched_by_name_only = False
            if match is None:
                match = shelf_by_name.get(_normalize_name(h.name))
                matched_by_name_only = match is not None
            if match is None:
                continue

            urgency = "high" if h.rank <= 10 else "medium"
            confidence = 0.95 - min(h.rank, 40) * 0.01
            if matched_by_name_only:
                confidence -= 0.2

            suggestions.append(
                IdeaSuggestion(
                    id=f"hot_{h.id}",
                    game_id=match.id,
                    game_name=match.name,
                    suggested_title=f"{match.name}: pozycja #{h.rank} na BGG The Hotness",
                    starter_notes=(
                        f"{match.name} wskoczyła na #{h.rank} na liście BGG The Hotness. "
                        f"Warto sprawdzić, co napędza ruch wokół tytułu: ostatnia partia solo, stan reguł i własne wrażenia z rozgrywki."
                    ),
                    trigger_type="bgg_hotness_surge",
                    reasoning=(
                        f"Tytuł z kolekcji na pozycji #{h.rank} w The Hotness. "
                        f"Aktualny temat o zwiększonym zainteresowaniu społeczności."
                    ),
                    urgency=urgency,
                    bgg_hotness_rank=h.rank,
                    confidence_score=round(max(0.3, min(1.0, confidence)), 2),
                    source_ref=f"hot:{h.id}",
                )
            )
        return suggestions

    async def scan_neglected_shelf_gems(
        self,
        shelf: List[ShelfGameSummary],
        min_rating: float = 7.5,
        days_since_last_post: int = 60,
    ) -> List[IdeaSuggestion]:
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=days_since_last_post)

        suggestions: List[IdeaSuggestion] = []
        for s in shelf:
            if s.is_expansion:
                continue
            if (s.rating_avg or 0.0) < min_rating:
                continue
            last_posted = _parse_iso(s.last_posted_at)
            if last_posted is not None and last_posted > cutoff:
                continue

            if last_posted is None:
                age_txt = "nigdy"
                urgency = "medium"
            else:
                days = max(0, (now - last_posted).days)
                age_txt = f"{days} dni temu"
                urgency = "low"

            suggestions.append(
                IdeaSuggestion(
                    id=f"gem_{s.id}",
                    game_id=s.id,
                    game_name=s.name,
                    suggested_title=f"{s.name}: powrót na stół po {age_txt}",
                    starter_notes=(
                        f"{s.name} z oceną BGG {s.rating_avg}/10, brak publikacji od {age_txt}. "
                        f"Weryfikacja tytułu po przerwie: regrywalność solo, czas setupu i to, jak mechanika broni się dzisiaj."
                    ),
                    trigger_type="shelf_neglected_gem",
                    reasoning=(
                        f"Wysoka ocena {s.rating_avg}/10 i brak wzmianki od {age_txt}. "
                        f"Konkretny materiał na powrót do sprawdzonego tytułu."
                    ),
                    urgency=urgency,
                    confidence_score=round(min(0.95, 0.6 + (s.rating_avg - 7.5) * 0.1), 2),
                    source_ref=f"gem:{s.id}",
                )
            )
        return suggestions

    async def generate_weekly_pipeline_proposals(
        self,
        shelf: List[ShelfGameSummary],
        hotness: List[HotnessGame],
        proposals_count: int = 3,
    ) -> ProactiveRadarReport:
        hot_matches = await self.scan_hotness_cross_reference(shelf, hotness)
        neglected = await self.scan_neglected_shelf_gems(shelf)

        merged: List[IdeaSuggestion] = []
        seen_games = set()
        for idea in hot_matches + neglected:
            if idea.game_id in seen_games:
                continue
            seen_games.add(idea.game_id)
            merged.append(idea)

        merged.sort(
            key=lambda i: (URGENCY_ORDER.get(i.urgency, 3), -(i.confidence_score or 0))
        )

        return ProactiveRadarReport(
            generated_at=datetime.now(timezone.utc).isoformat(),
            total_shelf_games=len(shelf),
            hotness_matches_count=len(hot_matches),
            suggested_ideas=merged[:proposals_count],
            recommended_post_day=self._recommended_slot(),
        )

    @staticmethod
    def _recommended_slot() -> str:
        """Two nearest upcoming publish slots from RECOMMENDED_SLOTS.
        Slots already past this week roll forward a full week, so the label
        never points at a past datetime."""
        now = datetime.now()
        upcoming = []
        for weekday, hour in RECOMMENDED_SLOTS:
            delta = (weekday - now.weekday()) % 7
            target = (now + timedelta(days=delta)).replace(
                hour=hour, minute=0, second=0, microsecond=0
            )
            if target <= now:
                target += timedelta(days=7)
            upcoming.append(target)
        upcoming.sort()
        return " • ".join(
            f"{POLISH_WEEKDAYS[t.weekday()]} {t.day}.{t.month:02d}, {t.hour:02d}:00"
            for t in upcoming[:2]
        )
