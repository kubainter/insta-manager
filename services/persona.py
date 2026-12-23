"""
PersonaService — mines the creator's authentic Instagram voice.

Fetches the account's own recent media (captions) via Meta Graph API and
synthesizes a reusable style profile — first through the LLM provider chain
(the same one that writes copy: OpenRouter/Ollama/Devin/Agy/BoteX), falling back to
deterministic caption statistics when no provider is reachable.

The active profile is stored in versioned DB rows and injected into the copywriter
system prompt, so generated hooks/captions imitate the creator, not generic AI.
data/persona.json is only a legacy mirror of the active version.
"""
from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.db import (
    create_persona_version,
    get_active_persona_version,
)
from services.persona_schema import validate_persona_profile

logger = logging.getLogger(__name__)

PERSONA_PATH = Path(os.getenv("PERSONA_PATH", "data/persona.json"))

PERSONA_SYSTEM_PROMPT = """Jesteś analitykiem stylu pisarskiego profilu Instagram. Analizujesz korpus podpisów autora i destylujesz jego personę — jak pisze, czego unika, co go wyróżnia. Odpowiadasz WYŁĄCZNIE poprawnym JSON-em — bez markdown, bez komentarzy."""

PERSONA_USER_PROMPT = """Przeanalizuj poniższe podpisy z Instagram profilu @botan_gra_sam (planszówki, głównie solo) i wypracuj personę pisarską autora.

PODPISY AUTORA:
{corpus}

Odpowiedz DOKŁADNIE takim JSON-em:
{{"style_summary": "2-4 zdania opisu stylu autora po polsku",
 "tone_traits": ["cecha1", "cecha2", "cecha3"],
 "emoji_usage": "jak i kiedy używa emoji (rzadko/często, jakie)",
 "sentence_style": "długość i budowa zdań",
 "signature_phrases": ["powtarzalne frazy/zwroty autora"],
 "do": ["co robić żeby brzmieć jak autor"],
 "dont": ["czego unikać bo autor tak nie pisze"]}}"""

_EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F900-\U0001F9FF⭐♟🎲]", re.UNICODE
)
_HASHTAG_RE = re.compile(r"#(\w+)", re.UNICODE)

# ~12k chars per LLM chunk — enough for ~10 long captions, well under context.
_CORPUS_CHUNK_CHARS = 12000

PERSONA_SYNTHESIS_PROMPT = """Oto kilka cząstkowych analiz stylu pisarskiego autora @botan_gra_sam — każda powstała na innym wycinku jego postów (od najnowszych do starszych). Scal je w JEDEN spójny profil: style_summary ma być zwartą syntezą (2-4 zdania), listy cech/fraz/do/dont — zdeduplikowaną unią najsilniejszych sygnałów powtarzających się w analizach. Odpowiadasz WYŁĄCZNIE poprawnym JSON-em — bez markdown, bez komentarzy.

ANALIZY CZĄSTKOWE:
{partials}

Odpowiedz DOKŁADNIE takim JSON-em:
{{"style_summary": "2-4 zdania opisu stylu autora po polsku",
 "tone_traits": ["cecha1", "cecha2", "cecha3"],
 "emoji_usage": "jak i kiedy używa emoji (rzadko/często, jakie)",
 "sentence_style": "długość i budowa zdań",
 "signature_phrases": ["powtarzalne frazy/zwroty autora"],
 "do": ["co robić żeby brzmieć jak autor"],
 "dont": ["czego unikać bo autor tak nie pisze"]}}"""


def _chunk_captions(captions: List[str], max_chars: int = _CORPUS_CHUNK_CHARS) -> List[List[str]]:
    """Splits captions into chunks bounded at caption borders, ~max_chars each."""
    chunks: List[List[str]] = []
    current: List[str] = []
    size = 0
    for cap in captions:
        if current and size + len(cap) + 4 > max_chars:
            chunks.append(current)
            current, size = [], 0
        current.append(cap)
        size += len(cap) + 4  # '\n---\n' separator
    if current:
        chunks.append(current)
    return chunks


def load_legacy_persona_file(path: Path = PERSONA_PATH) -> Optional[Dict[str, Any]]:
    """Reads the legacy persona.json file verbatim (no DB involvement)."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_persona(path: Path = PERSONA_PATH) -> Optional[Dict[str, Any]]:
    """
    Loads the active persona version from the DB (authoritative), falling back
    to the legacy persona.json file while no versions exist. Returned profiles
    carry `persona_version`/`persona_version_sha` provenance keys.
    """
    try:
        active = get_active_persona_version()
    except Exception:
        logger.warning("persona_versions lookup failed; falling back to file", exc_info=True)
        active = None
    if active is not None:
        try:
            file_mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            created_at = datetime.fromisoformat(str(active.created_at).replace("Z", "+00:00"))
            if file_mtime > created_at:
                mirror = load_legacy_persona_file(path)
                if mirror != active.profile:
                    logger.warning(
                        "persona.json is newer than active DB persona version and diverges — DB wins"
                    )
        except Exception:
            pass
        profile = dict(active.profile)
        profile["persona_version"] = active.version_no
        profile["persona_version_sha"] = active.sha256[:12]
        return profile
    return load_legacy_persona_file(path)


def sync_legacy_persona_file(profile: Dict[str, Any]) -> None:
    """Writes the active-persona projection to the legacy mirror path."""
    path = PERSONA_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")


def normalize_caption_for_compare(text: Optional[str]) -> str:
    """NFKC + whitespace collapse so trivial spacing differences don't count as edits."""
    return " ".join(unicodedata.normalize("NFKC", text or "").split())


class PersonaService:
    def __init__(self, llm=None, path: Path = PERSONA_PATH):
        # llm: an LLMCopywriter instance (reuses its provider chain via _llm_call)
        self.llm = llm
        self.path = path

    async def refresh(
        self,
        publisher,
        limit: int = 25,
        media: Optional[List[Dict[str, Any]]] = None,
        exclude_media_ids: Optional[set] = None,
    ) -> Dict[str, Any]:
        """
        Fetches own IG media, analyzes captions, persists persona profile.
        Media ids in `exclude_media_ids` (unedited AI output) are dropped from
        the corpus before chunking so model output never feeds back into the
        persona. Raises MetaPublisherError when Meta is unconfigured/unreachable.
        """
        if media is None:
            media = await publisher.fetch_recent_media(limit=limit)
        excluded_count = 0
        if exclude_media_ids:
            kept = [m for m in media if str(m.get("id") or "") not in exclude_media_ids]
            excluded_count = len(media) - len(kept)
            media = kept
            if excluded_count:
                logger.info(
                    "Persona corpus: excluded %d unedited AI captions", excluded_count
                )
        captions = [
            str(m.get("caption") or "").strip()
            for m in media
            if str(m.get("caption") or "").strip()
        ]
        profile = self._compute_stats(media, captions)
        profile["generated_at"] = datetime.now(timezone.utc).isoformat()

        if captions and self.llm is not None:
            try:
                llm_profile = await self._analyze_corpus(captions)
                if llm_profile.get("style_summary"):
                    profile.update(llm_profile)
                    profile["analysis_engine"] = self.llm.provider_name
                else:
                    profile["analysis_engine"] = "stats-only"
            except Exception as e:
                err_msg = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                logger.warning(f"LLM persona analysis failed ({err_msg}); stats only")
                profile["analysis_engine"] = "stats-only"
        else:
            profile["analysis_engine"] = "stats-only"

        cleaned, flags = validate_persona_profile(profile)
        if flags:
            logger.warning("Persona validation flags: %s", ",".join(flags))
        cleaned["validation_flags"] = flags
        profile = cleaned

        try:
            version = create_persona_version(
                profile,
                source_type="refresh",
                created_by="admin",
                status="candidate",
            )
            profile["candidate_version"] = version.version_no
        except Exception as e:
            logger.warning("Persona candidate bookkeeping failed (%s)", e)
        profile["activated"] = False
        profile["captions_excluded_unedited_ai"] = excluded_count
        return profile

    async def _analyze_corpus(self, captions: List[str]) -> Dict[str, Any]:
        """
        Map-reduce persona analysis: captions are chunked to ~12k chars, each
        chunk gets its own partial profile, and a final LLM call synthesizes
        them into one persona. A failed chunk is skipped; all-fail raises.
        """
        def _parse_profile(raw: str) -> Dict[str, Any]:
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            return json.loads(match.group(0)) if match else {}

        chunks = _chunk_captions(captions)
        partials: List[Dict[str, Any]] = []
        consecutive_failures = 0
        for i, chunk in enumerate(chunks, 1):
            corpus = "\n---\n".join(chunk)
            try:
                raw = await self.llm._llm_call(
                    PERSONA_SYSTEM_PROMPT, PERSONA_USER_PROMPT.format(corpus=corpus)
                )
                part = _parse_profile(raw)
                if part.get("style_summary"):
                    partials.append(part)
                    consecutive_failures = 0
            except Exception as e:
                consecutive_failures += 1
                err_msg = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                logger.warning(f"Persona chunk {i}/{len(chunks)} failed: {err_msg}")
                if consecutive_failures >= 3:
                    logger.warning(
                        "Persona analysis aborting after %d consecutive failures (remaining chunks skipped)",
                        consecutive_failures,
                    )
                    break

        if not partials:
            return {}
        if len(partials) == 1:
            return partials[0]

        try:
            raw = await self.llm._llm_call(
                PERSONA_SYSTEM_PROMPT,
                PERSONA_SYNTHESIS_PROMPT.format(
                    partials="\n---\n".join(json.dumps(p, ensure_ascii=False) for p in partials)
                ),
            )
            merged = _parse_profile(raw)
            if merged.get("style_summary"):
                return merged
        except Exception as e:
            logger.warning(f"Persona synthesis failed ({e}); using first partial")
        return partials[0]

    @staticmethod
    def _compute_stats(media: List[Dict[str, Any]], captions: List[str]) -> Dict[str, Any]:
        """Deterministic caption statistics — the offline-safe persona floor."""
        lengths = [len(c) for c in captions]
        emoji_posts = sum(1 for c in captions if _EMOJI_RE.search(c))
        questions = sum(1 for c in captions if "?" in c)
        hashtags: Counter = Counter()
        for c in captions:
            hashtags.update(t.lower() for t in _HASHTAG_RE.findall(c))

        total_likes = sum(int(m.get("like_count") or 0) for m in media)
        total_comments = sum(int(m.get("comments_count") or 0) for m in media)

        return {
            "posts_analyzed": len(media),
            "captions_analyzed": len(captions),
            "avg_caption_length": round(sum(lengths) / len(lengths)) if lengths else 0,
            "emoji_post_ratio": round(emoji_posts / len(captions), 2) if captions else 0,
            "question_post_ratio": round(questions / len(captions), 2) if captions else 0,
            "top_hashtags": [t for t, _ in hashtags.most_common(10)],
            "engagement": {"total_likes": total_likes, "total_comments": total_comments},
        }
