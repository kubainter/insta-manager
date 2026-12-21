from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from typing import List, Union

from core.models import BoardGame


EXPANSION_KEYWORDS = (
    "expansion", "rozszerzenie", "dodatek", "zestaw", "stretch goal",
    "enemy box", "heroes set", "hero set", "monster set", "character pack",
    "mini rozszerzenie", "promo pack",
)
# Word-boundary match — 'zestaw' must not fire inside 'zestawienie'.
_EXPANSION_KEYWORD_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(k) for k in EXPANSION_KEYWORDS) + r")\b"
)


def _family_key(name: str) -> str:
    """Base-game family key — text before ':' or '–'/'—' separator."""
    n = re.sub(r"\s+", " ", (name or "").strip().lower())
    n = re.split(r"[:–—]", n, maxsplit=1)[0].strip()
    return n


BASE_GAME_SUFFIXES = ("gra planszowa", "the board game")


def _is_base_named(n: str) -> bool:
    return n.endswith(BASE_GAME_SUFFIXES)


def looks_like_expansion(name: str, all_names) -> bool:
    """
    Heuristic for sources that don't carry BGG's subtype flag (CSV export).
    Flags a name when it contains an expansion keyword, or when a base-game
    member of the same 'Base: Subtitle' family exists on the shelf — either a
    strictly shorter name ('Destinies' vs 'Destinies: Cechy postaci') or a
    base-suffixed one ('Sniper Elite: Gra Planszowa' vs 'Sniper Elite: Orle
    Gniazdo'). Base-suffixed names themselves are never flagged.
    """
    n = re.sub(r"\s+", " ", (name or "").strip().lower())
    if _is_base_named(n):
        return False
    if _EXPANSION_KEYWORD_RE.search(n):
        return True
    family = _family_key(name)
    if len(family) < 4 or family == n:
        return False
    for o in all_names:
        on = re.sub(r"\s+", " ", (o or "").strip().lower())
        if _family_key(o) != family or on == n:
            continue
        if len(on) < len(n) or _is_base_named(on):
            return True
    return False


def decode_csv_bytes(raw_bytes: bytes) -> str:
    """
    Decodes CSV bytes trying UTF-8-sig first, then cp1250 (Windows Polish Excel),
    then iso-8859-2, and finally utf-8 with replacement.
    """
    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        return raw_bytes.decode("cp1250")
    except UnicodeDecodeError:
        pass
    try:
        return raw_bytes.decode("iso-8859-2")
    except UnicodeDecodeError:
        pass
    return raw_bytes.decode("utf-8-sig", errors="replace")


def parse_bgg_csv(
    file_or_content: Union[str, Path, bytes],
    only_owned: bool = False
) -> List[BoardGame]:
    """
    Parses a BGG collection CSV export into a list of BoardGame models.
    Supports file path, raw string, or bytes content.
    Handles flexible column naming (objectid, objectname, minplayers, etc.)
    and multi-encoding (UTF-8, Windows-1250 Polish Excel, ISO-8859-2).
    """
    if isinstance(file_or_content, Path):
        text_data = decode_csv_bytes(file_or_content.read_bytes())
    elif isinstance(file_or_content, bytes):
        text_data = decode_csv_bytes(file_or_content)
    elif isinstance(file_or_content, str):
        # Could be path or raw csv text
        if "\n" not in file_or_content and Path(file_or_content).exists():
            text_data = decode_csv_bytes(Path(file_or_content).read_bytes())
        else:
            text_data = file_or_content
    else:
        raise ValueError("Unsupported input type for parse_bgg_csv")

    reader = csv.DictReader(io.StringIO(text_data))
    if not reader.fieldnames:
        return []

    # Normalize field names to lower case without whitespace
    header_map = {name: name.strip().lower() for name in reader.fieldnames if name}

    games: List[BoardGame] = []

    for row in reader:
        # Standardize keys safely handling None values in malformed rows
        clean_row = {header_map.get(k, k): (v.strip() if v is not None else "") for k, v in row.items() if k}

        # Check ownership if requested
        if only_owned:
            own_val = clean_row.get("own", clean_row.get("status_own", "1"))
            if str(own_val).strip() not in ("1", "true", "True"):
                continue

        # Extract object ID
        bgg_id = clean_row.get("objectid") or clean_row.get("id") or clean_row.get("game_id")
        if not bgg_id:
            continue

        # Extract name
        name = clean_row.get("objectname") or clean_row.get("name") or clean_row.get("title")
        if not name:
            continue

        # Numbers
        def to_int(val: str | None) -> int | None:
            if not val:
                return None
            try:
                return int(float(val))
            except (ValueError, TypeError):
                return None

        def to_float(val: str | None) -> float | None:
            if not val:
                return None
            try:
                return round(float(val), 2)
            except (ValueError, TypeError):
                return None

        year = to_int(clean_row.get("yearpublished") or clean_row.get("year"))
        min_players = to_int(clean_row.get("minplayers") or clean_row.get("min_players"))
        max_players = to_int(clean_row.get("maxplayers") or clean_row.get("max_players"))
        playing_time = to_int(clean_row.get("playingtime") or clean_row.get("maxplaytime") or clean_row.get("playing_time"))
        
        # Rating: prefer non-zero user rating or community average
        r_user = to_float(clean_row.get("rating"))
        r_avg = to_float(clean_row.get("average") or clean_row.get("baverage"))
        rating_avg = r_user if (r_user and r_user > 0) else r_avg

        # Weight: prefer community avgweight over user's personal weight rating (which is often 0)
        w_avg = to_float(clean_row.get("avgweight"))
        w_user = to_float(clean_row.get("weight"))
        weight = w_avg if (w_avg and w_avg > 0) else w_user

        users_rated = to_int(clean_row.get("numvoters") or clean_row.get("usersrated"))

        # Image & thumbnails
        image_url = clean_row.get("image") or clean_row.get("image_url") or clean_row.get("imageurl")
        thumbnail_url = clean_row.get("thumbnail") or clean_row.get("thumbnail_url")

        # Categories & Mechanics (sometimes in CSV as semicolon/comma separated)
        categories_raw = clean_row.get("categories") or clean_row.get("category") or ""
        categories = [c.strip() for c in categories_raw.replace(";", ",").split(",") if c.strip()]

        mechanics_raw = clean_row.get("mechanics") or clean_row.get("mechanic") or ""
        mechanics = [m.strip() for m in mechanics_raw.replace(";", ",").split(",") if m.strip()]

        publishers_raw = clean_row.get("publishers") or clean_row.get("publisher") or clean_row.get("version_publishers") or ""
        publishers = [p.strip() for p in publishers_raw.replace(";", ",").split(",") if p.strip()]

        description = clean_row.get("comment") or clean_row.get("description") or None

        games.append(
            BoardGame(
                id=str(bgg_id),
                name=name,
                year_published=year,
                image_url=image_url,
                thumbnail_url=thumbnail_url,
                min_players=min_players,
                max_players=max_players,
                playing_time=playing_time,
                rating_avg=rating_avg,
                user_rating=r_user if (r_user and r_user > 0) else None,
                weight=weight,
                users_rated=users_rated,
                categories=categories,
                mechanics=mechanics,
                publishers=publishers,
                description=description,
            )
        )

    # CSV export has no subtype column — flag expansions heuristically so the
    # radar can exclude them from proposals (see looks_like_expansion).
    names = [g.name for g in games]
    for g in games:
        g.is_expansion = looks_like_expansion(g.name, names)

    return games
