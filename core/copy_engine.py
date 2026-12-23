from __future__ import annotations

import re
from typing import Dict, List, Optional, Set, Tuple

from core.models import BoardGame, HookVariant

AI_SLOP_BLACKLIST: Set[str] = {
    "czy jesteście gotowi na przygodę",
    "przygotujcie się na",
    "ta gra to prawdziwy hit",
    "emocje sięgają zenitu",
    "niezapomniane chwile",
    "królowa planszówek",
    "król planszówek",
    "must-have",
    "must have",
    "game changer",
    "gamechanger",
    "rewolucja w świecie gier",
    "zagłęb się w niezwykły świat",
    "zagłęb się w",
    "zagłębić się",
    "zanurz się w",
    "odkryj magię planszówek",
    "odkryj magię",
    "zapiera dech w piersiach",
    "jedno jest pewne",
    "przekonaj się sam",
    "gwarancja świetnej zabawy",
    "niezwykła podróż",
    "wciąga bez reszty",
    "prawdziwa perełka",
    "perełka z półki",
    "perełka",
    "nutka nostalgii",
    "nutką nostalgii",
    "warto zauważyć",
    "nie da się ukryć",
    "kluczowy element",
    "czas na post",
    "twój konik",
    "nie lada gratka",
    "robi wrażenie",
    "prawdziwy majstersztyk",
    "świadectwo kunsztu",
    "w dzisiejszym zabieganym świecie",
}


class AntiSlopViolation(Exception):
    """Raised when generated or input copy contains blacklisted AI clichés."""
    pass


_METADATA_CLAUSE_PATTERNS = (
    re.compile(r"ostatnio\s+o?publikowan[aeyoi]\s*:\s*[^.,;\n]+", re.IGNORECASE),
    re.compile(r"ostatnia\s+publikacja\s*:\s*[^.,;\n]+", re.IGNORECASE),
    re.compile(r"brak\s+publikacji\s+od\s+[^.,;\n]+", re.IGNORECASE),
    re.compile(r"status\s+karty(?:\s+w\s+pipeline)?\s*:\s*[^.,;\n]+", re.IGNORECASE),
    re.compile(
        r"status\s*:\s*(?:ideas|preparing|studio|approved|scheduled|published|archived)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\(\s*(?:z\s+)?(?:(?:moj[aą]\s+)?ocen[aąeęy]\s+)?(?:bgg|operatora)(?:\s*\(własna\))?\s*[:=]?\s*\d+(?:[.,]\d+)?\s*/\s*10\s*\)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|(?<=[\s,.;]))(?:z\s+)?(?:moj[aą]\s+)?ocen[aąeęy]\s+(?:bgg|operatora)(?:\s*\(własna\))?\s*[:=]?\s*\d+(?:[.,]\d+)?\s*/\s*10",
        re.IGNORECASE,
    ),
    re.compile(r"(?:^|(?<=[\s,.;]))bgg\s*[:=]\s*\d+(?:[.,]\d+)?\s*/\s*10", re.IGNORECASE),
    re.compile(
        r"nigdy\s+nie\s+by[łl][aoiyę]?\s+o?publikowan[aeyoi](?:\s+w\s+żadnym\s+kanale)?",
        re.IGNORECASE,
    ),
)


def contains_metadata_leak(text: str) -> bool:
    """Returns True if text contains internal card/system metadata clauses."""
    src = text or ""
    return any(pat.search(src) for pat in _METADATA_CLAUSE_PATTERNS)


def strip_metadata_clauses(text: str) -> str:
    """
    Removes internal card/system metadata clauses (publication recency, card
    status, bare BGG/operator rating dumps) while preserving real gameplay prose.
    Returns the input unchanged when no metadata pattern matched.
    """
    out = text or ""
    matched = False
    for pat in _METADATA_CLAUSE_PATTERNS:
        new_out, count = pat.subn(" ", out)
        if count:
            matched = True
            out = new_out

    if not matched:
        return out

    # Collapse leftover punctuation, empty parens, and whitespace only around removed clauses.
    # Normalize tabs/runs of spaces first and trim lines with str methods to stay strictly O(n)
    # (avoids CodeQL py/polynomial-redos on repeated '\t').
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r"\( ?z? ?\)", " ", out)
    out = re.sub(r" ([.,;:!?])", r"\1", out)
    out = re.sub(r",(?: ?,)+", ",", out)
    out = re.sub(r", ?\.", ".", out)
    out = re.sub(r"\. ?,", ".", out)
    out = re.sub(r"\. +\.", ".", out)
    out = re.sub(r"(?<!\.)\.\.(?!\.)", ".", out)
    out = re.sub(r";(?: ?;)+", ";", out)
    out = "\n".join(
        line.lstrip(" ,.;:–—").rstrip(" ,;–—")
        for line in out.splitlines()
    )
    out = re.sub(r" {2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    if out in {".", ",", ";", ":"}:
        return ""
    return out


def sanitize_llm_artifacts(text: str) -> Tuple[str, List[str]]:
    """
    Strips the classic LLM-output artifacts that make copy read as generated:
    em/en dashes and double hyphens -> spaced plain hyphen, smart quotes ->
    straight quotes, markdown emphasis/headers -> plain text, stray whitespace
    -> collapsed. Returns (cleaned_text, applied_rule_names).
    """
    applied: List[str] = []
    out = text or ""

    # Markdown leaks: **bold**, __bold__, `code`, leading "#" headers
    cleaned = re.sub(r"\*\*(.+?)\*\*|__(.+?)__|`(.+?)`",
                     lambda m: next(g for g in m.groups() if g is not None), out)
    cleaned = re.sub(r"(?m)^#{1,6}\s+", "", cleaned)
    if cleaned != out:
        applied.append("markdown")
        out = cleaned

    # Dashes: em-dash (—), en-dash (–), and double/triple hyphens (--)
    cleaned = re.sub(r"--+|—|–", " - ", out)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    # Avoid clumsy ', - ' or '. - ' constructs
    cleaned = re.sub(r"([,.;:!?])[ \t]*-[ \t]*", r"\1 ", cleaned)
    if cleaned != out:
        applied.append("dashes")
        out = cleaned

    # Smart/typographic quotes -> straight quotes used on socials
    cleaned = re.sub(r"[„“”«»‟]", '"', out)
    cleaned = re.sub(r"[‚‘’‛`]", "'", cleaned)
    if cleaned != out:
        applied.append("quotes")
        out = cleaned

    # Whitespace: trailing spaces, >2 blank lines, doubled spaces
    cleaned = "\n".join(line.rstrip() for line in out.splitlines())
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if cleaned != out:
        applied.append("whitespace")
        out = cleaned

    return out, applied


class CopyEngine:
    """
    Anti-slop copywriting engine specifically tuned for @botan_gra_sam (solo board gaming).
    Enforces authentic creator notes, generates 4 distinctive hook variants,
    strictly limits hashtags to 3-5, and purges all AI marketing clichés.
    """

    def __init__(self, blacklist: Optional[Set[str]] = None):
        self.blacklist = blacklist or AI_SLOP_BLACKLIST

    def validate_notes(self, notes: str) -> Tuple[bool, Optional[str]]:
        """
        Validates creator's draft notes.
        Requires at least 5 words with concrete gameplay substance.
        """
        if not notes or not notes.strip():
            return False, "Notatki są puste. Dodaj min. 5 słów o konkretnej sytuacji lub mechanice z partii."

        words = [w for w in re.split(r"\s+", notes.strip()) if len(w) > 1]
        if len(words) < 5:
            return False, f"Notatka ma tylko {len(words)} słów. Wpisz min. 5 słów konkretu o partii."

        lower_notes = notes.lower()
        for phrase in self.blacklist:
            if phrase in lower_notes:
                return False, f"Wykryto pusty banał marketingowy: '{phrase}'. Opisz faktyczne wrażenia."

        return True, None

    def sanitize_text(self, text: str) -> str:
        """
        Inspects text for blacklisted phrases and raises AntiSlopViolation if found.
        """
        lower = text.lower()
        for phrase in self.blacklist:
            if phrase in lower:
                raise AntiSlopViolation(f"Blacklisted AI slop phrase detected: '{phrase}'")
        return text.strip()

    def generate_hashtags(self, game: Optional[BoardGame] = None, publisher_tag: Optional[str] = None) -> List[str]:
        """
        Generates strictly between 3 and 5 hashtags:
        1. Fixed profile tag: #botangrasam
        2. Broad niche tag: #gryplanszowe or #soloboardgaming
        3. Game-specific tag: e.g. #nemesisboardgame / #terraformingmars
        4. Optional publisher or mechanic tag to stay within [3, 5]
        """
        tags: List[str] = ["#botangrasam", "#gryplanszowe"]

        # Game specific tag
        if game:
            clean_name = re.sub(r"[^\w]", "", game.name).lower()
            if clean_name:
                tags.append(f"#{clean_name}")

        # Publisher tag
        if publisher_tag and len(tags) < 5:
            clean_pub = publisher_tag.replace("@", "#").lower()
            if clean_pub and clean_pub not in tags:
                tags.append(clean_pub)

        # Solo tag if needed to reach min 3
        if len(tags) < 3:
            tags.append("#soloboardgaming")

        # Cap strictly at 5
        return tags[:5]

    def generate_hooks(self, notes: str, game: Optional[BoardGame] = None) -> Dict[HookVariant, str]:
        """
        Generates 4 distinct, authentic hook variants based on the creator's gameplay note.
        """
        valid, err = self.validate_notes(notes)
        if not valid:
            raise ValueError(err)

        gname = game.name if game else "tej planszówce"
        clean_notes = strip_metadata_clauses(notes.strip())
        if not clean_notes:
            raise ValueError(
                "Notatki zawierają wyłącznie metadane systemowe. Dodaj konkret o grze lub partii."
            )

        # Neutral openers — never fabricate gameplay facts the notes don't mention
        # (notes may be a session report, an anticipation/unboxing teaser, or a review).
        situational = f"Emocje wokół {gname} — {clean_notes}"

        # 2. Dilemma hook (choice or open question arising from the notes)
        dilemma = f"Wielkie pytanie wokół {gname}: {clean_notes}"

        # 3. Mechanic hook (concrete detail / gameplay angle)
        mechanic_name = game.mechanics[0] if game and game.mechanics else "decyzyjność"
        mechanic = f"{gname} i jej mechanika ({mechanic_name}) — {clean_notes}"

        # 4. Community question hook (direct challenge to fellow players)
        community = f"A Wy jak widzicie {gname}? {clean_notes}"

        hooks = {
            "situational": self.sanitize_text(situational),
            "dilemma": self.sanitize_text(dilemma),
            "mechanic": self.sanitize_text(mechanic),
            "community": self.sanitize_text(community),
        }
        return hooks

    def compose_full_post(
        self,
        notes: str,
        hook_variant: HookVariant,
        game: Optional[BoardGame] = None,
        publisher_handle: Optional[str] = None,
    ) -> Dict[str, str]:
        """
        Composes the complete ready-to-publish Instagram caption:
        - Strong hook
        - Thoughtful concise body expanding creator's notes
        - Verified publisher attribution
        - Exactly 3-5 relevant hashtags
        """
        hooks = self.generate_hooks(notes, game)
        chosen_hook = hooks[hook_variant]

        # The hooks already carry the notes — don't paste them a second time.
        clean_notes = strip_metadata_clauses(notes.strip())
        if not clean_notes or clean_notes in chosen_hook:
            body_lines = [chosen_hook]
        else:
            body_lines = [chosen_hook, "", clean_notes]

        if game and (game.min_players or game.playing_time or game.weight):
            meta_details = []
            if game.playing_time:
                meta_details.append(f"⏱ Czas: {game.playing_time} min")
            if game.weight:
                meta_details.append(f"⚖ Złożoność: {game.weight:.2f}/5")
            if meta_details:
                body_lines.append("")
                body_lines.append(" • ".join(meta_details))

        if publisher_handle:
            body_lines.append("")
            body_lines.append(f"Wydawca: {publisher_handle}")

        hashtags = self.generate_hashtags(game=game, publisher_tag=publisher_handle)
        body_lines.append("")
        body_lines.append(" ".join(hashtags))

        full_caption = "\n".join(body_lines)
        self.sanitize_text(full_caption)

        return {
            "hook_type": hook_variant,
            "hook": chosen_hook,
            "caption": full_caption,
            "hashtags": " ".join(hashtags),
            "hashtag_count": str(len(hashtags)),
        }
