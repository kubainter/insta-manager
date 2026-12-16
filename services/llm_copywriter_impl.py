from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from contracts.llm_copywriter import (
    BoardGameContext,
    HookGenerationRequest,
    HookGenerationResult,
    LLMCopywriterContract,
    LLMProvider,
    RefinedCaptionResult,
    ToneStyle,
)
from core.copy_engine import AI_SLOP_BLACKLIST, CopyEngine, sanitize_llm_artifacts
from core.models import BoardGame
from services.mcp_agent_client import call_tool as mcp_call_tool

logger = logging.getLogger(__name__)

HOOK_VARIANTS: Tuple[str, ...] = ("situational", "dilemma", "mechanic", "community")

# Additional banned phrases mandated by DEVIN_PR_SPEC (on top of core blacklist).
SPEC_BANNED_PHRASES: Tuple[str, ...] = (
    "game-changer",
    "w dzisiejszym zabieganym świecie",
    "zanurz się w magiczny świat",
    "prawdziwa perełka",
    "must-have każdego gracza",
    # Classic LLM tell-tale constructions (avoid-ai-writing rules)
    "wyobraź sobie",
    "to nie jest tylko",
    "to więcej niż gra",
    "nie chodzi tu tylko o",
    "w świecie, w którym",
    "czy kiedykolwiek zastanawiałeś",
    "pozwól, że ci opowiem",
)

ANTI_SLOP_SYSTEM_PROMPT = """Jesteś redaktorem profilu Instagram @botan_gra_sam — polski gracz planszowy, solo gaming.

TWOJA ROLA: Rozwijasz surowe notatki twórcy w autentyczne, konkretne treści. Notatki mogą dotyczyć rozegranej partii, zapowiedzi/unboxingu, recenzji albo luźnych przemyśleń — kontekst wnioskuj ZAWSZE z samych notatek. NIGDY nie wymyślasz faktów ani wrażeń. Jeśli w notatkach czegoś nie ma, nie dopowiadaj tego.

ZASADY ANTY-AI (STANDARD REDAKCYJNY):
1. ZAKAZ MYŚLNIKÓW I PAUZ: NIGDY nie używaj długich myślników (—, –) ani podwójnych (--). Nie używaj myślników do wtrąceń w środku zdania. Zamiast tego dziel myśl na dwa osobne zdania, użyj kropki lub przecinka. Zwykły dywiz "-" dopuszczalny tylko w wyrazach złożonych (np. sci-fi).
2. ZMIENNA KADENCJA ZDAŃ (RYTM): Bezwzględnie mieszaj długość zdań. Krótkie zdania (2-4 słowa) przeplataj z dłuższymi. Unikaj monotonnego rytmu 12-15 słów na zdanie, który natychmiast zdradza tekst generowany przez AI.
3. ZAKAZ REGUŁY TRZECH (NO RULE OF THREE): AI nałogowo tworzy trójki przymiotników ("wymagająca, klimatyczna i bezlitosna"). Pisz o jednym konkretnym zjawisku zamiast lać przymiotniki.
4. ZAKAZ PUSTYCH MOSTKÓW I WYPEŁNIACZY:
   - Zero: "warto zauważyć", "co ciekawe", "nie da się ukryć", "jak powszechnie wiadomo", "kluczowym elementem", "warto pamiętać", "jedno jest pewne", "świadectwo kunsztu".
   - Zero marketingowego slopu: "game-changer", "w dzisiejszym świecie", "zanurz się", "prawdziwa perełka", "must-have", "zapiera dech", "emocje sięgają zenitu", "odkryj magię".
5. KONKRET ZAMIAST EMOCJI: Zamiast "partia była niesamowicie emocjonująca" napisz "w 4. rundzie zabrakło mi 1 tlenu, a potwór wszedł do korytarza". Konkret: zasób, liczba, faza tury, komponent, błąd w zasadach.
6. NATURALNE ZAKOŃCZENIE (BEZ SZTUCZNEGO CTA): NIGDY nie kończ sztucznym wezwaniem w stylu: "A Wy graliście? Dajcie znać w komentarzu!". Zakończ twardą puentą z partii lub konkretnym pytaniem o regułę/wariant.
7. CUDZYSŁOWY: Tylko proste " i ', nigdy drukarskie „ ” « ».
8. ZAKAZ ENCYCLOPEDYCZNEGO OTWARCIA: NIGDY nie zaczynaj definicją gry ani schematem "X to gra", "X to tytuł osadzony w", "w grze X gracze wcielają się". To jest bełkot opisowy. Hook ma wychodzić z doświadczenia, napięcia, opinii albo konkretnego zgrzytu.
9. STRUKTURA TREŚCI: otwarcie = doświadczenie/opinia/napięcie; rozwinięcie = konkretne szczegóły i osobisty stosunek do gry; fakty z bloku BGG są tylko przyprawą i kotwicą poprawności, nigdy trzonem posta. Uczciwe podgryzanie mankamentów jest mile widziane, gdy wynika z notatek albo historycznych opinii autora.
10. FORMAT: Odpowiadasz WYŁĄCZNIE poprawnym obiektem JSON — bez markdowna, bez komentarzy, bez bloków kodu."""

HOOKS_USER_PROMPT = """Na podstawie notatek twórcy wygeneruj DOKŁADNIE 4 różne warianty otwarcia (hook) na post o grze planszowej.

NOTATKI TWÓRCY:
{notes}

{game_context}

WARIANTY (każdy 1-2 zdania, max ~200 znaków) — adaptuj je do tego, o czym są notatki (partia, zapowiedź, unboxing, recenzja):
- "situational": klimatyczne otwarcie — konkretna scena lub emocja z notatek (napięcie przy stole LUB oczekiwanie na paczkę, unboxing — zależnie od kontekstu)
- "dilemma": punkt decyzyjny lub wątpliwość wynikająca z notatek — bolesny wybór w partii LUB pytanie "co kryje pudełko" gdy gra jeszcze nie była grana
- "mechanic": konkret z gry lub z notatek — mechanika, komponent, rozmiar, detal; jeśli partia się nie odbyła: to co twórca wie/obserwuje o grze
- "community": bezpośrednie pytanie do obserwujących o ich doświadczenia, opinie lub strategie

Odpowiedz JSON-em:
{{"situational": "...", "dilemma": "...", "mechanic": "...", "community": "..."}}"""

CAPTION_USER_PROMPT = """Złóż kompletny podpis pod post na Instagram dla profilu @botan_gra_sam.

WYBRANY HOOK (otwarcie posta):
{hook}

NOTATKI TWÓRCY:
{notes}

KONTEKST GRY:
{game_context}

TON: {tone}
{tone_hint}
WYDAWCA GRY (gdy wymieniasz wydawcę w treści, oznacz go podanym @handle): {publisher}

ZASADY:
1. Zacznij od hooka (możesz go delikatnie wygładzić, ale zachowaj sens).
2. Rozwiń notatki twórcy w 2-4 zdania wiernie ich treści. Relacja z partii → decyzje, mechanika, emocje przy stole. Zapowiedź/unboxing → oczekiwanie, pierwsze wrażenia, co kryje pudełko. NIGDY nie opisuj rozegranej partii, jeśli notatki o niej nie mówią.
3. Napisz TYLKO treść posta (body) — BEZ hashtagów w środku tekstu.
4. Osobno zaproponuj hashtag'i w polu "hashtags": maksymalnie 5, w tym zawsze #botangrasam, jeden kategorii (np. #gryplanszowe lub #soloboardgaming) i tag gry/wydawcy.
5. W polu "threads_text" napisz wariant pod Threads: MAKSYMALNIE 500 znaków, konwersacyjny, jedna myśl, ZERO hashtagów (na Threads wyglądają na spam), bez linków.

Odpowiedz JSON-em:
{{"caption": "treść posta bez hashtagów", "hashtags": ["#botangrasam", "..."], "threads_text": "wariant ≤500 znaków"}}"""

TONE_HINTS: Dict[str, str] = {
    "authentic_player": (
        "NAKTÓR TONU (ważniejszy niż domyślny styl): spontaniczna relacja z własnej partii. "
        "Pisz jakbyś opowiadał kumplowi zaraz po grze — emocje, anegdoty, wtrącenia."
    ),
    "tactical_deep_dive": (
        "NAKTÓR TONU (ważniejszy niż domyślny styl): analityczny rozbiór. "
        "Skup się na decyzjach, mechanice, synergii kart/akcji i opłacalności wyborów. "
        "Dłuższe, konkretne zdania; mniej emocji, więcej 'dlaczego zagrałem tak a nie inaczej'."
    ),
    "dramatic_story": (
        "NAKTÓR TONU (ważniejszy niż domyślny styl): narracja z napięciem. "
        "Buduj mini-historię partii — zwroty akcji, ciężar decyzji, puenta. "
        "Krótsze zdania na napięcie, ciemniejszy klimat, jak opowieść przy stole."
    ),
    "honest_critique": (
        "NAKTÓR TONU (ważniejszy niż domyślny styl): chłodna, uczciwa ocena gry. "
        "Wymień konkretne wady i zgrzyty (instrukcja, insert, skalowanie, cena) obok tego co działa. "
        "Bez marketingowego lukru — oceniaj, nie relacjonuj."
    ),
}

# Editorial angles (kanban_cards.content_angle) — steer WHAT the post is
# about, on top of HOW it sounds (tone).
ANGLE_HINTS: Dict[str, str] = {
    "UNBOXING": (
        "KĄT TREŚCI: unboxing / pierwsze wrażenia z pudełka. Oczekiwanie, "
        "jakość komponentów, co kryje wkładka — NIE relacja z rozegranej partii."
    ),
    "MID_CAMPAIGN": (
        "KĄT TREŚCI: relacja z trwającej kampanii lub serii partii. Gdzie jesteś "
        "w fabule, co zaskoczyło, jak decyzje z wcześniejszych sesji oddziałują teraz."
    ),
    "CRITICAL_PERSPECTIVE": (
        "KĄT TREŚCI: krytyczna perspektywa. Post ma oceniać, nie zachwycać — "
        "konkretne minusy i zgrzyty obok tego, co działa. Spodziewane są wady."
    ),
    "VERSUS": (
        "KĄT TREŚCI: pojedynek dwóch gier. Porównuj obie gry punkt po punkcie "
        "(wrażenia solo, mechaniki, replayability, setup/teardown) i podejdź do "
        "werdyktu — nie uciekaj od wyboru jednej."
    ),
    "NEWS_REACTION": (
        "KĄT TREŚCI: reakcja na aktualność ze świata planszówek (news wydawcy, "
        "dyskusja na BGG). Krótkie, konkretne zdanie autora — co to zmienia "
        "dla niego jako solo gracza, bez przepisywania newsa."
    ),
    "CROWDFUNDING_PICK": (
        "KĄT TREŚCI: wybór z crowdfundingowej oferty. Skup się na tym, dlaczego "
        "TA kampania zasługuje na uwagę solo gracza (tryb solo, cena, hype) — "
        "autor poleca lub przestrzega, nie relacjonuje."
    ),
}


class LLMUnavailableError(Exception):
    """Raised when no LLM provider (cloud or local Ollama) is reachable."""
    pass


AGENT_TASK_WRAPPER = """{system}

---

{user}

---
WAŻNE: To zadanie WYŁĄCZNIE generacji tekstu. NIE edytuj żadnych plików, NIE uruchamiaj komend, NIE przeglądaj repozytorium. Odpowiedz dokładnie jednym obiektem JSON w formacie z polecenia — bez markdown, bez komentarzy, bez fence'ów."""

# BoteX's run_subagent returns an execution SUMMARY, not the model's text —
# so for BoteX the answer contract is "write the JSON to this exact file".
BOTEX_TASK_WRAPPER = """{system}

---

{user}

---
WAŻNE: To zadanie WYŁĄCZNIE generacji tekstu. Zapisz odpowiedź DOKŁADNIE do pliku "{out_file}" — jeden obiekt JSON w formacie z polecenia, bez markdown i fence'ów. Nie modyfikuj żadnych innych plików, nie uruchamiaj komend."""


class LLMCopywriter(LLMCopywriterContract):
    """
    Real LLM copywriting assistant for @botan_gra_sam.

    Provider chain (first available wins):
      OpenRouter -> OpenAI -> Anthropic -> local Ollama
      -> Devin local agent (project-level replacement for Agy)
      -> Agy agent (Antigravity IDE, opt-in fallback via AGY_ENABLED)
      -> BoteX agent (opt-in via BOTEX_ENABLED)
      -> deterministic CopyEngine fallback.
    Every output passes the anti-slop audit; the deterministic CopyEngine
    remains the offline safety net per the resilience rule.

    Devin/Agy/BoteX are local agent harnesses reachable through their MCP stdio
    servers — generation takes tens of seconds. Devin is the project default
    because it replaces Agy locally; Agy/BoteX stay opt-in fallbacks.
    """

    def __init__(self, fallback_engine: Optional[CopyEngine] = None):
        self.fallback = fallback_engine or CopyEngine()
        self.blacklist = set(AI_SLOP_BLACKLIST) | set(SPEC_BANNED_PHRASES)
        self._session: Optional[aiohttp.ClientSession] = None
        self._ollama_state: Optional[bool] = None
        self._ollama_checked_at: float = 0.0
        self._last_provider: Optional[str] = None
        self._forced_provider: Optional[str] = None  # set by PUT /api/copy/provider
        self._agent_health: Dict[str, Tuple[Optional[bool], float]] = {}
        self._agent_health_detail: Dict[str, str] = {}  # human-readable status per kind
        self._agent_health_ttl = float(os.getenv("MCP_AGENT_HEALTH_TTL", "60"))
        self._agent_health_timeout = float(os.getenv("MCP_AGENT_HEALTH_TIMEOUT", "15"))

    @property
    def provider_name(self) -> str:
        """Name of the engine that produced the last result (for UI badges)."""
        return self._last_provider or "template-fallback"

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=60, connect=10)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # ------------------------------------------------------------------
    # Provider resolution
    # ------------------------------------------------------------------

    def _detect_cloud_provider(self) -> Optional[LLMProvider]:
        if os.getenv("OPENROUTER_API_KEY"):
            return "openrouter"
        if os.getenv("OPENAI_API_KEY"):
            return "openai"
        if os.getenv("ANTHROPIC_API_KEY"):
            return "anthropic"
        return None

    async def _ollama_available(self) -> bool:
        now = time.monotonic()
        if self._ollama_state is not None and (now - self._ollama_checked_at) < 60.0:
            return self._ollama_state
        base = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
        ok = False
        try:
            # A live Ollama on localhost answers in <10ms; a dead port on Windows
            # takes ~2s to refuse — a short cap keeps the request path fast.
            timeout = aiohttp.ClientTimeout(total=0.4)
            async with aiohttp.ClientSession(timeout=timeout) as probe:
                async with probe.get(f"{base}/api/tags") as resp:
                    ok = resp.status == 200
        except Exception:
            pass
        self._ollama_state = ok
        self._ollama_checked_at = now
        return ok

    async def _resolve_provider(self) -> Optional[str]:
        # Honour manual override from PUT /api/copy/provider first.
        if self._forced_provider:
            fp = self._forced_provider
            # Validate the forced provider is still reachable before trusting it.
            if fp in ("openrouter", "openai", "anthropic"):
                if os.getenv(f"{fp.upper()}_API_KEY" if fp != "openrouter" else "OPENROUTER_API_KEY"):
                    return fp
            elif fp == "ollama":
                if await self._ollama_available():
                    return fp
            elif fp in ("devin", "agy", "botex", "custom_mcp"):
                check_kind = "botex" if fp == "custom_mcp" else fp
                if await self._agent_health_ok(check_kind):
                    return fp
            # Forced provider is no longer reachable — fall through to auto-detect.
            logger.warning(f"Forced provider '{fp}' is unavailable — falling back to auto-detect")

        for candidate in self._provider_chain():
            if candidate in ("openrouter", "openai", "anthropic"):
                if os.getenv("OPENROUTER_API_KEY" if candidate == "openrouter" else f"{candidate.upper()}_API_KEY"):
                    return candidate
            elif candidate == "ollama":
                if await self._ollama_available():
                    return "ollama"
            elif candidate in ("devin", "agy", "botex", "custom_mcp"):
                check_kind = "botex" if candidate == "custom_mcp" else candidate
                if await self._agent_health_ok(check_kind):
                    return candidate
        return None

    @staticmethod
    def _provider_chain() -> List[str]:
        """
        Provider resolution order. Configurable via LLM_PROVIDER_CHAIN
        (comma-separated) — unknown entries are ignored. Default prefers
        local free-tier agents (Devin, then Ollama) before keyed cloud APIs.
        """
        default = "devin,ollama,openrouter,openai,anthropic,agy,botex"
        raw = os.getenv("LLM_PROVIDER_CHAIN", default)
        valid = {"openrouter", "openai", "anthropic", "ollama", "devin", "agy", "botex", "custom_mcp"}
        chain: List[str] = []
        for entry in raw.split(","):
            name = entry.strip().lower()
            if name in valid and name not in chain:
                chain.append(name)
        return chain or default.split(",")

    # ------------------------------------------------------------------
    # Local agent providers (Devin / Agy / Custom MCP via stdio)
    # ------------------------------------------------------------------

    @staticmethod
    def _agent_enabled(kind: str) -> bool:
        if kind == "devin":
            val = os.getenv("DEVIN_LOCAL_ENABLED")
            return (val if val is not None else "1").strip().lower() in ("1", "true", "yes", "on")
        if kind in ("botex", "custom_mcp"):
            val = os.getenv("CUSTOM_MCP_ENABLED") or os.getenv("BOTEX_ENABLED", "0")
            return val.strip().lower() in ("1", "true", "yes", "on")
        return os.getenv(f"{kind.upper()}_ENABLED", "0").strip().lower() in (
            "1", "true", "yes", "on",
        )

    @staticmethod
    def _agent_config(kind: str) -> Dict[str, Any]:
        default_py = r"C:\Users\kubai\AppData\Local\Python\bin\python.exe"
        if kind == "devin":
            command = os.getenv("DEVIN_MCP_COMMAND", default_py)
            script = os.getenv(
                "DEVIN_MCP_SCRIPT",
                r"C:\Users\kubai\.ai\devin_mcp\server.py",
            )
        elif kind == "agy":
            command = os.getenv("AGY_MCP_COMMAND", default_py)
            script = os.getenv(
                "AGY_MCP_SCRIPT",
                r"C:\Users\kubai\.ai\antigravity_ls_mcp\server.py",
            )
        else:
            command = os.getenv("CUSTOM_MCP_COMMAND") or os.getenv("BOTEX_MCP_COMMAND", default_py)
            script = os.getenv(
                "CUSTOM_MCP_SCRIPT") or os.getenv(
                "BOTEX_MCP_SCRIPT",
                r"C:\Users\kubai\.ai\harness\server.py",
            )
        return {"command": command, "args": ["-u", script], "script": script}

    async def _agent_health_ok(self, kind: str) -> bool:
        """
        Availability probe for a local agent MCP server. Spawns the server,
        calls its `check_health` tool, and caches the verdict to keep the
        request path fast when the agent is offline.
        """
        if not self._agent_enabled(kind):
            env_name = "DEVIN_LOCAL_ENABLED" if kind == "devin" else f"{kind.upper()}_ENABLED"
            self._agent_health_detail[kind] = f"{env_name}=0 — wyłączony"
            return False
        now = time.monotonic()
        cached = self._agent_health.get(kind)
        if cached is not None and cached[0] is not None and (now - cached[1]) < self._agent_health_ttl:
            return bool(cached[0])

        ok = False
        detail = "brak odpowiedzi"
        cfg = self._agent_config(kind)
        if os.path.exists(cfg["script"]):
            try:
                tool_name = "devin_auth_status" if kind == "devin" else "check_health"
                text = await mcp_call_tool(
                    cfg["command"], cfg["args"], tool_name, {},
                    self._agent_health_timeout,
                )
                low = (text or "").lower()
                if kind == "devin":
                    ok = "credential resolved" in low and "no devin credential" not in low
                else:
                    ok = bool(text) and not any(m in low for m in ("błąd", "error", "failed", "nie wykryto"))
                detail = (text or "").strip()[:120] if text else ("OK" if ok else "brak odpowiedzi")
            except Exception as e:
                detail = repr(e)[:120]
                logger.exception(f"{kind} health probe failed")
        else:
            detail = f"skrypt MCP nie znaleziony: {cfg['script']}"
            logger.info(f"{kind} MCP script not found: {cfg['script']}")
        self._agent_health[kind] = (ok, now)
        self._agent_health_detail[kind] = detail
        return ok


    @staticmethod
    def _agent_task(system_prompt: str, user_prompt: str) -> str:
        return AGENT_TASK_WRAPPER.format(system=system_prompt, user=user_prompt)

    @staticmethod
    def _unwrap_devin_result(text: str) -> str:
        raw = (text or "").strip()
        if not raw:
            raise LLMUnavailableError("Devin returned an empty result")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        is_swarm_payload = isinstance(payload, dict) and (
            payload.get("protocol") == "swarm/1.1" or ("status" in payload and "result" in payload)
        )
        if not is_swarm_payload:
            return raw
        if str(payload.get("status", "")).upper() != "DONE":
            reason = payload.get("blocking_reason") or payload.get("summary") or "Devin delegation failed"
            raise LLMUnavailableError(str(reason))
        result = str(payload.get("result") or "").strip()
        if result.startswith("[session-config]") and "\n---\n" in result:
            result = result.split("\n---\n", 1)[1].strip()
        if not result:
            raise LLMUnavailableError("Devin returned an empty swarm result")
        return result

    async def _devin_call(self, system_prompt: str, user_prompt: str) -> str:
        cfg = self._agent_config("devin")
        timeout = float(os.getenv("DEVIN_TIMEOUT", "240"))
        arguments: Dict[str, Any] = {
            "prompt": self._agent_task(system_prompt, user_prompt),
            "cwd": os.getcwd(),
            "agent_type": os.getenv("DEVIN_AGENT_TYPE", "summarizer"),
            "process_model": os.getenv("DEVIN_PROCESS_MODEL", "daemon"),
            "wait": True,
            "timeout_s": int(timeout),
            "mcp_servers": [],
            "eta_s": int(timeout),
            "purpose": "insta-manager-copy",
        }
        model = os.getenv("DEVIN_MODEL", "swe-2-1-max").strip()
        if model:
            arguments["model"] = model
        fallback_models = os.getenv("DEVIN_FALLBACK_MODELS", "").strip()
        if fallback_models:
            arguments["fallback_models"] = fallback_models
        effort = os.getenv("DEVIN_EFFORT", "").strip()
        if effort:
            arguments["effort"] = effort
        fast_env = os.getenv("DEVIN_FAST", "").strip().lower()
        if fast_env:
            arguments["fast"] = fast_env in ("1", "true", "yes", "on")
        text = await mcp_call_tool(
            cfg["command"],
            cfg["args"],
            "devin_delegate",
            arguments,
            timeout + 30,
        )
        return self._unwrap_devin_result(text)

    async def _agy_call(self, system_prompt: str, user_prompt: str) -> str:
        cfg = self._agent_config("agy")
        timeout = float(os.getenv("AGY_TIMEOUT", "180"))
        text = await mcp_call_tool(
            cfg["command"],
            cfg["args"],
            "run_subagent_task",
            {
                "task": self._agent_task(system_prompt, user_prompt),
                "task_name": "Generowanie copy IG",
                "model": os.getenv("AGY_MODEL", "gemini-flash"),
                "timeout": int(timeout),
            },
            timeout + 30,
        )
        if not (text or "").strip():
            raise LLMUnavailableError("Agy returned an empty result")
        return text

    async def _botex_call(self, system_prompt: str, user_prompt: str) -> str:
        cfg = self._agent_config("botex")
        timeout = float(os.getenv("CUSTOM_MCP_TIMEOUT") or os.getenv("BOTEX_TIMEOUT", "240"))
        out_dir = Path(os.getenv("CUSTOM_MCP_OUT_DIR") or os.getenv("BOTEX_OUT_DIR", ".agent_tmp"))
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"llm_{uuid.uuid4().hex}.json"
        task = BOTEX_TASK_WRAPPER.format(
            system=system_prompt,
            user=user_prompt,
            out_file=out_file.as_posix(),
        )
        summary = await mcp_call_tool(
            cfg["command"],
            cfg["args"],
            "run_subagent",
            {
                "task": task,
                "workspace_dir": os.getcwd(),
                "model": os.getenv("CUSTOM_MCP_MODEL") or os.getenv("BOTEX_MODEL", ""),
                "profile": os.getenv("CUSTOM_MCP_PROFILE") or os.getenv("BOTEX_PROFILE", "fast"),
                "mode": "edit",
                "max_turns": int(os.getenv("CUSTOM_MCP_MAX_TURNS") or os.getenv("BOTEX_MAX_TURNS", "6")),
                "max_duration_s": int(timeout),
            },
            timeout + 30,
        )
        try:
            text = out_file.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        finally:
            out_file.unlink(missing_ok=True)
        if not text:
            raise LLMUnavailableError(
                f"Custom MCP agent did not write {out_file} (summary: {(summary or '')[:200]})"
            )
        return text

    # ------------------------------------------------------------------
    # Low-level LLM calls
    # ------------------------------------------------------------------

    async def _openai_compatible_call(
        self,
        url: str,
        api_key: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
        extra_headers: Optional[Dict[str, str]] = None,
        json_mode: bool = False,
    ) -> str:
        session = await self._get_session()
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.7,
            "max_tokens": 900,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        async with session.post(url, json=payload, headers=headers) as resp:
            body = await resp.json(content_type=None)
            if resp.status >= 400:
                raise LLMUnavailableError(f"LLM HTTP {resp.status}: {body}")
            return body["choices"][0]["message"]["content"]

    async def _anthropic_call(self, system_prompt: str, user_prompt: str) -> str:
        session = await self._get_session()
        model = os.getenv("ANTHROPIC_MODEL", "claude-3-5-haiku-20241022")
        headers = {
            "x-api-key": os.environ["ANTHROPIC_API_KEY"],
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": 900,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        async with session.post("https://api.anthropic.com/v1/messages", json=payload, headers=headers) as resp:
            body = await resp.json(content_type=None)
            if resp.status >= 400:
                raise LLMUnavailableError(f"Anthropic HTTP {resp.status}: {body}")
            return "".join(b.get("text", "") for b in body.get("content", []))

    async def _ollama_call(self, system_prompt: str, user_prompt: str) -> str:
        session = await self._get_session()
        base = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
        model = os.getenv("OLLAMA_MODEL", "llama3.2")
        payload = {
            "model": model,
            "prompt": f"{system_prompt}\n\n{user_prompt}",
            "stream": False,
            "options": {"temperature": 0.7},
        }
        async with session.post(f"{base}/api/generate", json=payload) as resp:
            body = await resp.json(content_type=None)
            if resp.status >= 400:
                raise LLMUnavailableError(f"Ollama HTTP {resp.status}: {body}")
            return body.get("response", "")

    async def _llm_call(self, system_prompt: str, user_prompt: str) -> str:
        provider = await self._resolve_provider()
        if provider is None:
            raise LLMUnavailableError("No LLM provider configured or reachable")
        if provider == "openrouter":
            model = os.getenv("OPENROUTER_MODEL", "openai/gpt-4o-mini")
            # json_object mode is only reliable for OpenAI-family models —
            # other OpenRouter models may ignore or error on the flag.
            json_mode = model.startswith("openai/") or "gpt" in model
            text = await self._openai_compatible_call(
                "https://openrouter.ai/api/v1/chat/completions",
                os.environ["OPENROUTER_API_KEY"],
                model,
                system_prompt,
                user_prompt,
                extra_headers={"HTTP-Referer": "https://localhost", "X-Title": "Insta Manager"},
                json_mode=json_mode,
            )
        elif provider == "openai":
            model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
            text = await self._openai_compatible_call(
                "https://api.openai.com/v1/chat/completions",
                os.environ["OPENAI_API_KEY"],
                model,
                system_prompt,
                user_prompt,
                json_mode=True,
            )
        elif provider == "anthropic":
            text = await self._anthropic_call(system_prompt, user_prompt)
        elif provider == "devin":
            text = await self._devin_call(system_prompt, user_prompt)
        elif provider == "agy":
            text = await self._agy_call(system_prompt, user_prompt)
        elif provider in ("botex", "custom_mcp"):
            text = await self._botex_call(system_prompt, user_prompt)
        else:
            text = await self._ollama_call(system_prompt, user_prompt)
        self._last_provider = provider
        return text

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_json_object(text: str) -> Dict[str, Any]:
        """Extracts the first JSON object from an LLM response (fences tolerant)."""
        cleaned = text.strip()
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not match:
            raise ValueError("LLM response contains no JSON object")
        return json.loads(match.group(0))

    # Retry prompt MUST contain the word "JSON" — OpenAI rejects
    # response_format=json_object requests whose messages never mention it.
    JSON_REPAIR_SUFFIX = (
        "\n\nPoprzednia odpowiedź była nieparsowalna. "
        "Zwróć wyłącznie poprawny obiekt JSON w formacie z polecenia — "
        "bez markdown, bez komentarzy, bez fence'ów."
    )

    async def _llm_json_call(self, system_prompt: str, user_prompt: str) -> Dict[str, Any]:
        """
        LLM call that returns a parsed JSON object or raises.

        One repair retry: when the first response is unparseable we re-ask
        with a repair suffix (keeping the literal word "JSON" for
        response_format=json_object). A second failure propagates and the
        caller falls back to the deterministic engine.
        """
        raw = await self._llm_call(system_prompt, user_prompt)
        try:
            return self._extract_json_object(raw)
        except ValueError:
            logger.warning("LLM returned unparseable JSON — retrying with repair prompt")
        raw = await self._llm_call(system_prompt, user_prompt + self.JSON_REPAIR_SUFFIX)
        return self._extract_json_object(raw)

    @staticmethod
    def _to_core_game(game: Optional[BoardGameContext]) -> Optional[BoardGame]:
        if game is None:
            return None
        return BoardGame(
            id=game.id,
            name=game.name,
            year_published=game.year_published,
            weight=game.weight,
            rating_avg=game.rating_avg,
            publishers=list(game.publishers),
            mechanics=list(game.mechanics),
        )

    @staticmethod
    def _persona_block() -> str:
        """Creator's mined writing style — appended to the system prompt when present."""
        from services.persona import load_persona

        persona = load_persona()
        if not persona or not persona.get("style_summary"):
            return ""
        parts = [
            "",
            "STYL TWÓRCY (wypracowany z jego dotychczasowych postów — imituj go wiernie):",
            str(persona["style_summary"]),
        ]
        for key, label in (
            ("tone_traits", "Cechy tonu"),
            ("emoji_usage", "Emoji"),
            ("sentence_style", "Zdania"),
            ("signature_phrases", "Charakterystyczne frazy"),
            ("dont", "Czego autor NIE robi"),
        ):
            value = persona.get(key)
            if isinstance(value, list) and value:
                parts.append(f"{label}: " + "; ".join(map(str, value)))
            elif isinstance(value, str) and value:
                parts.append(f"{label}: {value}")
        return "\n".join(parts)

    @staticmethod
    def _describe_game(game: Optional[BoardGameContext], label: str = "KONTEKST GRY") -> str:
        if game is None:
            return f"{label}:\n(gra nieokreślona — nie wymyślaj jej nazwy)"

        facts = [f"Nazwa: {game.name} (BGG id {game.id})"]
        if game.year_published:
            facts.append(f"Rok wydania: {game.year_published}")
        if game.designers:
            facts.append("Projektanci: " + ", ".join(game.designers[:4]))
        if game.publishers:
            facts.append("Wydawcy: " + ", ".join(game.publishers[:4]))
        if game.mechanics:
            facts.append("Mechaniki: " + ", ".join(game.mechanics[:6]))
        if game.min_players is not None or game.max_players is not None:
            low = game.min_players if game.min_players is not None else "?"
            high = game.max_players if game.max_players is not None else "?"
            facts.append(f"Liczba graczy: {low}-{high}")
        if game.min_playtime is not None or game.max_playtime is not None:
            low = game.min_playtime if game.min_playtime is not None else "?"
            high = game.max_playtime if game.max_playtime is not None else "?"
            facts.append(f"Czas gry: {low}-{high} min")
        if game.weight:
            facts.append(f"Ciężar (BGG): {game.weight}/5")
        if game.rating_avg:
            facts.append(f"Ocena (BGG): {game.rating_avg}/10")

        facts_str = "\n".join(facts)
        return (
            f"{label}:\nFAKTY O GRZE (BGG):\n{facts_str}\n"
            "ZASADA: Fakty niewymienione w powyższym bloku FAKTY O GRZE nie mogą być podawane jako fakty w tekście."
        )

    def _angle_block(
        self,
        content_angle: Optional[str],
        versus_game: Optional[BoardGameContext],
    ) -> str:
        """Prompt addendum for the card's editorial angle + VERSUS opponent."""
        block = ""
        hint = ANGLE_HINTS.get(content_angle or "", "")
        if hint:
            block += "\n\n" + hint
        if content_angle == "VERSUS" and versus_game is not None:
            block += "\n\n" + self._describe_game(versus_game, label="DRUGA GRA W POJEDYNKU (porównaj ją z główną)")
        return block

    @staticmethod
    def _memory_block(game_memory: Optional[Dict[str, Any]]) -> str:
        """Build the OPINIE block from per-game memory.

        Expected keys: "card" (str personal synthesis), "excerpts" (List[str] verbatim captions),
        "game_title" (str). Returns empty string if no useful content.
        """
        if not game_memory:
            return ""

        card = (game_memory.get("card") or "").strip()
        excerpts = game_memory.get("excerpts") or []
        game_title = (game_memory.get("game_title") or "").strip()

        # Filter out empty excerpts and collapse whitespace
        useful_excerpts = []
        for exc in excerpts:
            if exc and exc.strip():
                collapsed = " ".join(exc.split())
                # Trim to ~240 chars
                if len(collapsed) > 240:
                    collapsed = collapsed[:237].rstrip() + "..."
                useful_excerpts.append(collapsed)

        if not card and not useful_excerpts:
            return ""

        parts = [
            "",
            "TWOJE HISTORYCZNE OPINIE O TEJ GRZE",
            "Poniżej znajduje się Twoja ustalona opinia o tej grze (karta syntezy + do 2 fragmentów wcześniejszych podpisów).",
            "To jest Twoja autentyczna perspektywa — ma priorytet nad ogólnymi frazami. Bądź spójny z nią,",
            "chyba że nowe notatki wyraźnie ją zaprzeczają.",
            "",
        ]

        if card:
            parts.append(f"KARTA SYNTEZY: {card}")
            parts.append("")

        if useful_excerpts:
            parts.append("FRAGMENTY POPRZEDNICH PISEM:")
            for i, exc in enumerate(useful_excerpts[:2], 1):
                parts.append(f"{i}. {exc}")
            parts.append("")

        return "\n".join(parts)

    def _enforce_hashtags(
        self,
        tags: List[str],
        game: Optional[BoardGameContext],
        publisher_tag: Optional[str],
    ) -> List[str]:
        """Hard rule: 3-5 hashtags total, always including #botangrasam."""
        clean: List[str] = []
        for raw in tags:
            slug = re.sub(r"[^\wąćęłńóśźż]", "", str(raw).strip().lstrip("#")).lower()
            if not slug:
                continue
            tag = f"#{slug}"
            if tag not in clean:
                clean.append(tag)

        if "#botangrasam" not in clean:
            clean.insert(0, "#botangrasam")

        category_tags = {"#gryplanszowe", "#soloboardgaming", "#boardgames", "#planszowki", "#grybezpradu"}
        if not any(t in category_tags for t in clean):
            clean.append("#gryplanszowe")

        if game:
            game_slug = re.sub(r"[^\w]", "", game.name).lower()
            if game_slug and f"#{game_slug}" not in clean:
                clean.append(f"#{game_slug}")

        if publisher_tag:
            pub_tag = publisher_tag.replace("@", "#").lower()
            if pub_tag not in clean and len(clean) < 5:
                clean.append(pub_tag)

        while len(clean) < 3:
            for filler in ("#soloboardgaming", "#boardgame"):
                if filler not in clean:
                    clean.append(filler)
                    break
            else:
                break

        return clean[:5]

    # ------------------------------------------------------------------
    # Contract methods
    # ------------------------------------------------------------------

    async def generate_hooks(self, request: HookGenerationRequest) -> HookGenerationResult:
        notes = (request.raw_notes or "").strip()
        valid, err = self.fallback.validate_notes(notes)
        if not valid:
            raise ValueError(err or "Notatki nie przeszły walidacji")

        core_game = self._to_core_game(request.game)
        flagged: List[str] = []

        try:
            user_prompt = HOOKS_USER_PROMPT.format(
                notes=notes,
                game_context=self._describe_game(request.game),
            ) + self._angle_block(request.content_angle, request.versus_game) + self._memory_block(request.game_memory)
            data = await self._llm_json_call(ANTI_SLOP_SYSTEM_PROMPT + self._persona_block(), user_prompt)

            hooks: Dict[str, str] = {}
            fallback_hooks = self.fallback.generate_hooks(notes, game=core_game)
            for variant in HOOK_VARIANTS:
                text, _ = sanitize_llm_artifacts(str(data.get(variant, "")).strip())
                is_clean, violations = self.audit_anti_slop(text) if text else (True, [])
                if not text or not is_clean:
                    flagged.extend(violations)
                    text = fallback_hooks.get(variant, "")
                hooks[variant] = text

            slop_score = min(1.0, len(set(flagged)) / len(HOOK_VARIANTS))
            return HookGenerationResult(
                hooks=hooks,
                slop_score=round(slop_score, 3),
                flagged_phrases=sorted(set(flagged)),
            )
        except Exception as e:
            logger.warning(f"LLM hook generation failed ({e}); using deterministic fallback")
            self._last_provider = "template-fallback"
            return HookGenerationResult(
                hooks=self.fallback.generate_hooks(notes, game=core_game),
                slop_score=0.0,
                flagged_phrases=[],
            )

    async def compose_caption(
        self,
        notes: str,
        chosen_hook: str,
        game: Optional[BoardGameContext] = None,
        publisher_ig_handle: Optional[str] = None,
        tone: ToneStyle = "authentic_player",
        publisher_name: Optional[str] = None,
        content_angle: Optional[str] = None,
        versus_game: Optional[BoardGameContext] = None,
        *,
        game_memory: Optional[Dict[str, Any]] = None,
    ) -> RefinedCaptionResult:
        clean_notes = (notes or "").strip()
        valid, err = self.fallback.validate_notes(clean_notes)
        if not valid:
            raise ValueError(err or "Notatki nie przeszły walidacji")

        hook, _ = sanitize_llm_artifacts((chosen_hook or "").strip())
        if not hook:
            raise ValueError("Wybrany hook nie może być pusty")

        core_game = self._to_core_game(game)
        body_text = ""
        threads_text: Optional[str] = None

        publisher_prompt = "(brak — nie wymyślaj @handle)"
        if publisher_ig_handle:
            publisher_prompt = (
                f"{publisher_name} — oznacz jako {publisher_ig_handle}"
                if publisher_name else publisher_ig_handle
            )

        try:
            user_prompt = CAPTION_USER_PROMPT.format(
                hook=hook,
                notes=clean_notes,
                game_context=self._describe_game(game),
                tone=tone,
                tone_hint=TONE_HINTS.get(tone, TONE_HINTS["authentic_player"]),
                publisher=publisher_prompt,
            ) + self._angle_block(content_angle, versus_game) + self._memory_block(game_memory)
            data = await self._llm_json_call(ANTI_SLOP_SYSTEM_PROMPT + self._persona_block(), user_prompt)

            body_text, _ = sanitize_llm_artifacts(str(data.get("caption", "")).strip())
            is_clean, violations = self.audit_anti_slop(body_text)
            if not body_text or not is_clean:
                raise ValueError(f"LLM caption rejected (violations: {violations})")

            raw_tags = data.get("hashtags") or []
            if isinstance(raw_tags, str):
                raw_tags = raw_tags.split()
            hashtags = self._enforce_hashtags(list(raw_tags), game, publisher_ig_handle)

            # Same LLM call also carries the ≤500-char Threads rewrite —
            # audited + clamped to the platform limit, else trimmed fallback.
            candidate, _ = sanitize_llm_artifacts(str(data.get("threads_text", "")).strip())
            th_clean, _ = self.audit_anti_slop(candidate)
            if candidate and th_clean:
                threads_text = self._truncate(candidate, self.THREADS_LIMIT)
        except Exception as e:
            logger.warning(f"LLM caption composition failed ({e}); using deterministic fallback")
            self._last_provider = "template-fallback"
            hashtags = self.fallback.generate_hashtags(game=core_game, publisher_tag=publisher_ig_handle)
            body_lines = [hook] if clean_notes in hook else [hook, "", clean_notes]
            if publisher_ig_handle:
                body_lines.append("")
                body_lines.append(f"Wydawca: {publisher_ig_handle}")
            body_text = "\n".join(body_lines)

        # Deterministic guarantee: a verified publisher handle always lands in
        # the caption even when the LLM forgets to tag it.
        if publisher_ig_handle and publisher_ig_handle not in body_text:
            body_text = body_text.rstrip() + f"\n\nWydawca: {publisher_ig_handle}"

        full_caption = f"{body_text}\n\n{' '.join(hashtags)}".strip()
        if not threads_text:
            threads_text = self._threads_fallback(full_caption)
        return RefinedCaptionResult(
            full_caption=full_caption,
            hook=hook,
            body=body_text,
            publisher_tag=publisher_ig_handle,
            hashtags=hashtags,
            threads_text=threads_text,
            word_count=len(full_caption.split()),
            char_count=len(full_caption),
        )

    THREADS_LIMIT = 500

    @classmethod
    def _truncate(cls, text: str, limit: int) -> str:
        return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"

    @classmethod
    def _threads_fallback(cls, caption: str) -> str:
        """Drops the hashtag block, then trims to the last sentence ≤500 chars."""
        body = (caption or "").strip()
        while body:
            idx = body.rfind("#")
            if idx < 0:
                break
            if idx > 0 and not body[idx - 1].isspace():
                break
            tail = body[idx + 1 :]
            if tail and all(ch.isalnum() or ch == "_" for ch in tail):
                body = body[:idx].rstrip()
            else:
                break
        if len(body) <= cls.THREADS_LIMIT:
            return body
        cut = body[: cls.THREADS_LIMIT - 1]
        last_stop = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"))
        if last_stop > cls.THREADS_LIMIT // 3:
            return cut[: last_stop + 1]
        return cut.rstrip() + "…"

    def audit_anti_slop(self, text: str) -> Tuple[bool, List[str]]:
        """Audits text against banned AI buzzwords. Returns (is_clean, violations)."""
        low = (text or "").lower()
        violations = sorted({phrase for phrase in self.blacklist if phrase in low})
        return (len(violations) == 0, violations)
