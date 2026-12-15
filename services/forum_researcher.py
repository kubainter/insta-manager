from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import aiohttp

logger = logging.getLogger(__name__)

FORUM_ANALYSIS_PROMPT = """Jesteś analitykiem społeczności gier planszowych dla kanału @botan_gra_sam.
Twoim zadaniem jest przeczytanie podanego fragmentu dyskusji z forum (BGG) i zwrócenie krótkiej syntezy (max 3 punkty) z informacją o co spierają się gracze, co chwalą, lub jaki jest główny problem.

Na podstawie dyskusji wybierz też najbardziej pasujący "content_angle" (kąt treści) z poniższej listy:
- "CRITICAL_PERSPECTIVE" (jeśli wątek to głównie narzekania, wady, problemy z balansem, drama)
- "VERSUS" (jeśli dyskusja to porównanie z inną grą)
- "UNBOXING" (jeśli zachwycają się komponentami, jakością wydania)
- "NEWS_REACTION" (jeśli komentują zapowiedź wydawcy)

ZWRÓĆ DOKŁADNIE 1 OBIEKT JSON:
{
    "starter_notes": "1. ...\\n2. ...\\n3. ...",
    "content_angle": "WYBRANY_KĄT"
}

Zabronione jest używanie markdowna, bloków kodu (```) i jakichkolwiek innych komentarzy. Zwróć sam czysty JSON.
Oto dyskusja:
---
Tytuł: {title}
{snippet}
---
"""

# Built-in free models tried after the primary (and after any models listed in
# OPENROUTER_RESEARCH_FALLBACK_MODELS) when earlier ones fail or return nothing.
DEFAULT_FALLBACK_MODELS = [
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3.5-lightning:free",
    "qwen/qwen3.8-27b:free",
    "openrouter/free",
]


class _TransientResearchError(Exception):
    """Retryable Tier-1 failure: 429/5xx, timeout, empty or unparsable reply."""


class ForumResearcher:
    """
    Tier 1 Research & Forum Synthesizer.
    Connects directly to OpenRouter using a dedicated non-ZDR API key
    (OPENROUTER_RESEARCH_API_KEY) and a free model (OPENROUTER_RESEARCH_MODEL,
    e.g. google/gemini-2.0-flash-lite-preview-02-05:free or meta-llama/llama-3.3-70b-instruct:free).

    This decouples research/synthesis from the private/paid copywriting key (OPENROUTER_API_KEY)
    and allows free models without Zero Data Retention (ZDR) policy rejections.
    """

    def __init__(self):
        self._session: Optional[aiohttp.ClientSession] = None
        self._cache: Dict[str, Tuple[str, str]] = {}

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=45.0)
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    VALID_ANGLES = {
        "UNBOXING",
        "MID_CAMPAIGN",
        "CRITICAL_PERSPECTIVE",
        "VERSUS",
        "NEWS_REACTION",
        "CROWDFUNDING_PICK",
    }

    async def synthesize_thread(
        self,
        title: Optional[str],
        snippet: Optional[str] = "",
        timeout: float = 30.0,
    ) -> Tuple[str, str]:
        """
        Synthesizes a forum thread using direct OpenRouter Tier 1 (non-ZDR).
        Falls back to Custom MCP agent if enabled, or deterministic fallback on failure.
        Returns: (starter_notes, content_angle)
        """
        clean_title = (title or "").strip() or "Dyskusja na forum BGG"
        clean_snippet = (snippet or "").strip()
        cache_key = f"{clean_title}::{clean_snippet[:100]}"
        if cache_key in self._cache:
            return self._cache[cache_key]

        api_key = (
            os.getenv("OPENROUTER_RESEARCH_API_KEY", "").strip()
            or os.getenv("OPENROUTER_API_KEY", "").strip()
        )
        primary_model = os.getenv("OPENROUTER_RESEARCH_MODEL", "google/gemini-2.0-flash-lite-preview-02-05:free").strip()
        extra_models = [
            m.strip()
            for m in os.getenv("OPENROUTER_RESEARCH_FALLBACK_MODELS", "").split(",")
            if m.strip()
        ]
        # Remove duplicates/empties while preserving order
        models_to_try = list(dict.fromkeys(
            m for m in [primary_model] + extra_models + DEFAULT_FALLBACK_MODELS if m
        ))
        try:
            attempts_per_model = max(1, int(os.getenv("OPENROUTER_RESEARCH_RETRIES", "2")))
        except ValueError:
            attempts_per_model = 2

        # 1. Primary: Direct OpenRouter HTTP call with fallback chain.
        # Transient failures (429/5xx, timeouts, empty or unparsable replies)
        # are retried on the same model up to `attempts_per_model` times —
        # 'openrouter/free' re-routes to a different backend on every call.
        # Hard rejections (4xx: auth, ZDR, unknown model) skip to the next model.
        if api_key:
            for current_model in models_to_try:
                for attempt in range(1, attempts_per_model + 1):
                    try:
                        res = await self._call_openrouter(api_key, current_model, clean_title, clean_snippet, timeout)
                    except Exception as e:
                        logger.warning(
                            f"OpenRouter forum synthesis attempt {attempt}/{attempts_per_model} "
                            f"for model '{current_model}' failed: {e}"
                        )
                        if attempt < attempts_per_model:
                            await asyncio.sleep(min(0.5 * attempt, 2.0))
                        continue
                    if res:
                        self._cache[cache_key] = res
                        return res
                    break

        # 2. Secondary fallback: Custom MCP Agent if explicitly enabled
        mcp_enabled = (os.getenv("CUSTOM_MCP_ENABLED") or os.getenv("BOTEX_ENABLED", "0")).strip().lower() in (
            "1", "true", "yes", "on",
        )
        if mcp_enabled:
            try:
                res = await self._call_custom_mcp(clean_title, clean_snippet, timeout)
                if res:
                    self._cache[cache_key] = res
                    return res
            except Exception as e:
                logger.warning(f"Custom MCP forum synthesis fallback failed: {e}")

        # 3. Safe fallback: Deterministic offline synthesis
        res = self._fallback_synthesis(clean_title, clean_snippet)
        self._cache[cache_key] = res
        return res

    async def _call_openrouter(
        self,
        api_key: str,
        model: str,
        title: str,
        snippet: str,
        timeout: float,
    ) -> Optional[Tuple[str, str]]:
        session = await self._get_session()
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/botan-gra-sam/insta-manager",
            "X-Title": "Insta Manager Forum Research",
        }
        prompt = (
            FORUM_ANALYSIS_PROMPT
            .replace("{title}", title)
            .replace("{snippet}", snippet or "Brak opisu, wnioskuj z tytułu.")
        )
        payload = {
            "model": model,
            "messages": [
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.4,
            "max_tokens": 400,
        }
        async with session.post(
            "https://openrouter.ai/api/v1/chat/completions",
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            if resp.status >= 400:
                body = await resp.text()
                low_body = body.lower()
                if resp.status in (400, 401, 403, 404):
                    if "retention" in low_body or "zdr" in low_body or "data policy" in low_body:
                        logger.warning(
                            f"OpenRouter rejected model '{model}' due to Zero Data Retention (ZDR) policy. "
                            f"Ensure OPENROUTER_RESEARCH_API_KEY is configured with a key that has ZDR disabled for free models: {body[:150]}"
                        )
                    else:
                        logger.warning(f"OpenRouter research API error {resp.status} for model '{model}': {body[:200]}")
                    return None
                logger.warning(f"OpenRouter research API error {resp.status} for model '{model}' (retryable): {body[:200]}")
                raise _TransientResearchError(f"HTTP {resp.status}")
            try:
                data = await resp.json(content_type=None)
                content = data["choices"][0]["message"].get("content")
            except Exception as e:
                raise _TransientResearchError(f"malformed payload for model '{model}': {e}")
            if not content:
                raise _TransientResearchError(f"empty content for model '{model}'")
            parsed = self._parse_json_result(content.strip(), title)
            if parsed is None:
                raise _TransientResearchError(f"unparsable output from model '{model}'")
            return parsed

    async def _call_custom_mcp(
        self,
        title: str,
        snippet: str,
        timeout: float,
    ) -> Optional[Tuple[str, str]]:
        from services.mcp_agent_client import call_tool as mcp_call_tool

        default_py = r"C:\Users\kubai\AppData\Local\Python\bin\python.exe"
        command = os.getenv("CUSTOM_MCP_COMMAND") or os.getenv("BOTEX_MCP_COMMAND", default_py)
        script = os.getenv("CUSTOM_MCP_SCRIPT") or os.getenv("BOTEX_MCP_SCRIPT", r"C:\Users\kubai\.ai\harness\server.py")
        if not os.path.exists(script):
            return None

        out_dir = Path(os.getenv("CUSTOM_MCP_OUT_DIR") or os.getenv("BOTEX_OUT_DIR", ".agent_tmp"))
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"mcp_research_{time.time_ns()}.json"

        task = (
            FORUM_ANALYSIS_PROMPT
            .replace("{title}", title)
            .replace("{snippet}", snippet or "Brak opisu, wnioskuj z tytułu.")
            + f"\nZapisz wynik jako czysty JSON do pliku: {out_file.absolute()}"
        )

        try:
            await mcp_call_tool(
                command,
                ["-u", script],
                "run_subagent",
                {
                    "task": task,
                    "workspace_dir": os.getcwd(),
                    "model": os.getenv("CUSTOM_MCP_MODEL") or os.getenv("BOTEX_RESEARCH_MODEL", ""),
                    "profile": os.getenv("CUSTOM_MCP_PROFILE") or os.getenv("BOTEX_RESEARCH_PROFILE", "fast"),
                    "mode": "edit",
                    "max_turns": 4,
                    "max_duration_s": int(timeout),
                },
                timeout + 15,
            )
            if not out_file.exists():
                return None
            content = out_file.read_text(encoding="utf-8").strip()
            return self._parse_json_result(content, title)
        finally:
            if out_file.exists():
                try:
                    out_file.unlink()
                except OSError:
                    pass

    def _normalize_angle(self, raw_angle: str) -> str:
        angle_upper = (raw_angle or "").strip().upper()
        if angle_upper in self.VALID_ANGLES:
            return angle_upper
        if "CRITIC" in angle_upper or "DRAMA" in angle_upper or "PROBLEM" in angle_upper:
            return "CRITICAL_PERSPECTIVE"
        if "VERSUS" in angle_upper or "VS" in angle_upper:
            return "VERSUS"
        if "UNBOX" in angle_upper or "COMPONENT" in angle_upper:
            return "UNBOXING"
        if "NEWS" in angle_upper or "ANNOUNCE" in angle_upper:
            return "NEWS_REACTION"
        if "CROWD" in angle_upper or "KICK" in angle_upper or "GAMEFOUND" in angle_upper:
            return "CROWDFUNDING_PICK"
        return "CRITICAL_PERSPECTIVE"

    def _parse_json_result(self, raw_text: str, default_title: str) -> Optional[Tuple[str, str]]:
        clean = (raw_text or "").strip()
        if clean.startswith("```json"):
            clean = clean[7:]
        elif clean.startswith("```"):
            clean = clean[3:]
        if clean.endswith("```"):
            clean = clean[:-3]
        clean = clean.strip()

        start = clean.find("{")
        end = clean.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None

        clean = clean[start : end + 1]

        try:
            data = json.loads(clean)
        except Exception:
            notes_match = re.search(r'"starter_notes"\s*:\s*"([^"]+)"', clean)
            angle_match = re.search(r'"content_angle"\s*:\s*"([^"]+)"', clean)
            if notes_match:
                notes = notes_match.group(1).replace(r"\n", "\n")
                raw_angle = angle_match.group(1) if angle_match else ""
                return notes, self._normalize_angle(raw_angle)
            return None

        notes = data.get("starter_notes", default_title)
        if isinstance(notes, list):
            notes = "\n".join(str(x) for x in notes)
        elif not isinstance(notes, str):
            notes = str(notes) if notes is not None else default_title

        raw_angle = str(data.get("content_angle", "")).strip()
        angle = self._normalize_angle(raw_angle)
        return notes, angle

    def _fallback_synthesis(self, title: str, snippet: str) -> Tuple[str, str]:
        """Deterministic fallback when no AI provider is reachable."""
        clean_title = (title or "").strip() or "Dyskusja na forum BGG"
        clean_snippet = (snippet or "").strip()
        notes = f"Gorący wątek na forum: {clean_title}"
        if clean_snippet:
            notes += f"\nFragment dyskusji: {clean_snippet[:200]}..."

        angle = "CRITICAL_PERSPECTIVE"
        lower = clean_title.lower()
        if "vs" in lower or "versus" in lower or " or " in lower:
            angle = "VERSUS"
        elif any(w in lower for w in ("unboxing", "components", "deluxe", "quality", "meeples", "insert")):
            angle = "UNBOXING"
        elif any(w in lower for w in ("announce", "expansion", "release", "news", "update")):
            angle = "NEWS_REACTION"
        elif any(w in lower for w in ("issue", "problem", "broken", "terrible", "rules", "bad", "scam", "drama")):
            angle = "CRITICAL_PERSPECTIVE"

        return notes, angle


# Backward-compatibility alias
BotexResearcher = ForumResearcher

