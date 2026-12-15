"""Game memory matching utilities for caption-to-game matching.

Pure Python implementation with no DB, LLM, or network dependencies.
"""

import json
import logging
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from typing import Iterable, Optional

from core.db import (
    get_game_memory,
    list_cards,
    list_game_memories,
    list_shelf_summaries,
    upsert_game_memory,
)

logger = logging.getLogger(__name__)


def normalize_title(text: str) -> str:
    """Normalize title for matching.

    - Lowercase
    - Strip Polish/diacritic accents via unicodedata
    - Replace punctuation/colons/brackets with spaces
    - Collapse whitespace
    """
    if not text:
        return ""

    # Normalize unicode and strip diacritics (ł needs an explicit mapping)
    text = text.lower().replace("ł", "l")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))

    # Replace all unicode punctuation with spaces, then collapse whitespace
    text = "".join(" " if unicodedata.category(c).startswith("P") else c for c in text)
    text = re.sub(r"\s+", " ", text).strip()

    return text


def significant_fragments(title: str) -> list[str]:
    """Extract significant fragments from a title.

    Returns normalized full title plus meaningful colon/dash/parenthesis fragments.
    Fragments shorter than 5 normalized chars are excluded.
    """
    normalized = normalize_title(title)
    fragments = [normalized]

    # Split once on all supported separators; both main-title and subtitle
    # segments are meaningful fragments when long enough.
    for part in re.split(r"[:()\[\]\-–—]", title):
        frag = normalize_title(part)
        if len(frag) >= 5 and frag != normalized:
            fragments.append(frag)

    # Deduplicate while preserving order
    seen = set()
    unique_fragments = []
    for f in fragments:
        if f not in seen:
            seen.add(f)
            unique_fragments.append(f)

    return unique_fragments


def build_fragment_index(games: Iterable) -> dict[str, list]:
    """Build fragment index from games.

    Input: iterable of dicts or tuples with game id/title.
    Identifies fragments shared by multiple games as ambiguous.

    Returns dict with:
    - 'fragments': {fragment: [game_ids]}
    - 'ambiguous': set of fragments shared by multiple games
    """
    fragment_to_games = defaultdict(list)

    for game in games:
        if isinstance(game, dict):
            game_id = game.get("id") or game.get("game_id")
            title = game.get("title") or game.get("name")
        else:
            # Assume tuple (id, title)
            game_id, title = game[0], game[1]

        if not game_id or not title:
            continue

        for fragment in significant_fragments(title):
            fragment_to_games[fragment].append(game_id)

    # Identify ambiguous fragments (shared by multiple games)
    ambiguous = {frag for frag, ids in fragment_to_games.items() if len(set(ids)) > 1}

    return {
        "fragments": dict(fragment_to_games),
        "ambiguous": ambiguous,
    }


def _word_boundary_match(text: str, pattern: str) -> bool:
    """Check if pattern matches as a whole word in text (normalized space)."""
    # Use word boundaries in normalized space
    # Pattern must be surrounded by word boundaries or string boundaries
    escaped = re.escape(pattern)
    return bool(re.search(rf"(^|\s){escaped}($|\s)", text))


def match_caption_to_games(caption: str, games: Iterable) -> list[dict]:
    """Match a caption to games using normalized title and fragment matching.

    Returns list of dicts with:
    - game_id, title, matched_text, match_type ('full_title'|'fragment'), confidence ('high'|'medium')
    """
    normalized_caption = normalize_title(caption)
    results = []

    # Build fragment index for ambiguity detection
    index = build_fragment_index(games)
    ambiguous_fragments = index["ambiguous"]

    for game in games:
        if isinstance(game, dict):
            game_id = game.get("id") or game.get("game_id")
            title = game.get("title") or game.get("name")
        else:
            game_id, title = game[0], game[1]

        if not game_id or not title:
            continue

        normalized_title = normalize_title(title)

        # Full title match - high confidence
        if _word_boundary_match(normalized_caption, normalized_title):
            results.append({
                "game_id": game_id,
                "title": title,
                "matched_text": normalized_title,
                "match_type": "full_title",
                "confidence": "high",
            })
            continue  # Full title match takes precedence

        # Fragment matches - medium confidence (only unique fragments)
        for fragment in significant_fragments(title):
            if fragment in ambiguous_fragments:
                continue  # Skip ambiguous fragments

            if len(fragment) < 5:
                continue  # Skip short fragments

            if _word_boundary_match(normalized_caption, fragment):
                results.append({
                    "game_id": game_id,
                    "title": title,
                    "matched_text": fragment,
                    "match_type": "fragment",
                    "confidence": "medium",
                })
                break  # Only one fragment match per game

    return results


def memory_prompt_payload(record: Optional[dict]) -> Optional[dict]:
    """Shape a stored memory record for copy-prompt injection."""
    if not record:
        return None

    excerpts = []
    seen = set()
    for match in record.get("matches") or []:
        caption = " ".join(str(match.get("caption") or "").split())
        if not caption or caption in seen:
            continue
        if len(caption) > 240:
            caption = caption[:237].rstrip() + "..."
        seen.add(caption)
        excerpts.append(caption)
        if len(excerpts) >= 2:
            break

    card = (record.get("card") or "").strip() or None
    if not card and not excerpts:
        return None
    return {
        "game_title": record.get("game_title") or record.get("title") or "",
        "card": card,
        "excerpts": excerpts,
    }


def _timestamp_value(value: Optional[str]) -> datetime:
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


def _max_timestamp(matches: list[dict]) -> Optional[str]:
    best_value = None
    best_dt = datetime.min.replace(tzinfo=timezone.utc)
    for match in matches:
        raw = match.get("timestamp")
        parsed = _timestamp_value(raw)
        if raw and (best_value is None or parsed > best_dt):
            best_value = raw
            best_dt = parsed
    return best_value


def _read_game_ref_title(card) -> Optional[str]:
    ref = card.get("game_ref") if isinstance(card, dict) else getattr(card, "game_ref", None)
    if not ref:
        return None
    if isinstance(ref, str):
        try:
            ref = json.loads(ref)
        except (TypeError, json.JSONDecodeError):
            return None
    if isinstance(ref, dict):
        title = ref.get("title") or ref.get("name")
        return str(title).strip() if title else None
    return None


def _build_game_corpus(db_path=None) -> list[dict]:
    shelf_kwargs = {"db_path": db_path} if db_path is not None else {}
    card_kwargs = {"db_path": db_path} if db_path is not None else {}
    corpus = {}
    for row in list_shelf_summaries(**shelf_kwargs):
        title = str(row.get("title") or row.get("name") or "").strip()
        game_id = str(row.get("id") or row.get("game_id") or "").strip()
        key = normalize_title(title)
        if title and game_id and key:
            corpus[key] = {"id": game_id, "title": title}

    for card in list_cards(**card_kwargs):
        title = _read_game_ref_title(card)
        if not title:
            continue
        key = normalize_title(title)
        if key and key not in corpus:
            corpus[key] = {"id": f"ref:{key}", "title": title}
    return list(corpus.values())


def _get_existing_memory(game_id: str, db_path=None) -> Optional[dict]:
    kwargs = {"db_path": db_path} if db_path is not None else {}
    record = get_game_memory(game_id, **kwargs)
    if record and record.get("game_id") == game_id:
        return record
    return None


def _upsert_memory(game_id: str, title: str, matches: list[dict], card: Optional[str], timestamp: Optional[str], db_path=None):
    kwargs = {"db_path": db_path} if db_path is not None else {}
    return upsert_game_memory(
        game_id,
        title,
        matches,
        card=card,
        last_media_timestamp=timestamp,
        **kwargs,
    )


GAME_MEMORY_SYSTEM_PROMPT = "Jesteś redaktorem osobistej pamięci gracza planszowego. Odpowiadasz wyłącznie zwięzłą kartą po polsku, bez markdown i bez wymyślania faktów."
GAME_MEMORY_USER_PROMPT = """Skondensuj poniższe historyczne podpisy autora o grze „{title}" w osobistą kartę gry, maksymalnie 600 znaków.

Uwzględnij wyłącznie to, co wynika z podpisów:
- co autor chwali i jakie smaczki zapamiętał,
- jakie mankamenty podgryza,
- jakie konkretne momenty/emocje warto zachować.

Nie opisuj gry encyklopedycznie. Nie dodawaj faktów spoza podpisów.

PODPISY:
{corpus}"""


async def refresh_game_memory(publisher, llm, limit: int = 100, media=None, db_path=None) -> dict:
    """Mine own IG captions into per-game raw matches and optional LLM cards."""
    if media is None:
        media = await publisher.fetch_recent_media(limit=limit)
    media = list(media or [])

    games = _build_game_corpus(db_path=db_path)
    grouped = {}
    for item in media:
        caption = str(item.get("caption") or "").strip()
        if not caption:
            continue
        for match in match_caption_to_games(caption, games):
            game_id = str(match["game_id"])
            grouped.setdefault(game_id, {"title": match["title"], "matches": []})["matches"].append({
                "media_id": item.get("id") or item.get("media_id"),
                "timestamp": item.get("timestamp"),
                "permalink": item.get("permalink"),
                "caption": caption,
                "matched_text": match.get("matched_text"),
                "match_type": match.get("match_type"),
                "confidence": match.get("confidence"),
            })

    summary = {
        "media_scanned": len(media),
        "games_matched": len(grouped),
        "cards_generated": 0,
        "cards_reused": 0,
        "errors": 0,
    }

    for game_id, data in grouped.items():
        matches = data["matches"]
        title = data["title"]
        incoming_ts = _max_timestamp(matches)
        existing = _get_existing_memory(game_id, db_path=db_path)
        existing_card = (existing or {}).get("card")
        existing_ts = (existing or {}).get("last_media_timestamp")
        has_newer_media = not existing_ts or _timestamp_value(incoming_ts) > _timestamp_value(existing_ts)
        card = existing_card

        if llm is not None and matches and (not card or has_newer_media):
            try:
                caption_lines = []
                for match in matches[-8:]:
                    excerpt = " ".join(str(match.get("caption") or "").split())[:500]
                    if excerpt:
                        caption_lines.append(f"- {excerpt}")
                raw = await llm._llm_call(
                    GAME_MEMORY_SYSTEM_PROMPT,
                    GAME_MEMORY_USER_PROMPT.format(title=title, corpus="\n".join(caption_lines)[:6000]),
                )
                synthesized = " ".join(str(raw or "").split())
                if len(synthesized) > 600:
                    synthesized = synthesized[:597].rstrip() + "..."
                if synthesized:
                    card = synthesized
                    summary["cards_generated"] += 1
                else:
                    summary["errors"] += 1
            except Exception as exc:
                summary["errors"] += 1
                logger.warning("Game memory synthesis failed for %s: %s", title, exc)
        elif card:
            summary["cards_reused"] += 1

        try:
            _upsert_memory(game_id, title, matches, card, incoming_ts, db_path=db_path)
        except Exception as exc:
            summary["errors"] += 1
            logger.warning("Game memory persistence failed for %s: %s", title, exc)

    return summary