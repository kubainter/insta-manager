from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from difflib import SequenceMatcher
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
from core.copy_engine import (
    AI_SLOP_BLACKLIST,
    CopyEngine,
    contains_metadata_leak,
    sanitize_llm_artifacts,
    strip_metadata_clauses,
)
from core.models import BoardGame

logger = logging.getLogger(__name__)

HOOK_VARIANTS: Tuple[str, ...] = ("situational", "dilemma", "mechanic", "community")

HOOK_SIMILARITY_WARN_THRESHOLD = 0.65
HOOK_NEAR_IDENTICAL_RATIO = 0.85
_HOOK_STOPWORDS = frozenset({
    "i", "w", "na", "do", "że", "to", "się", "a", "z", "o", "po",
    "jest", "był", "była", "ale", "nie", "jak", "za", "mi", "mnie",
    "mój", "moja", "the",
})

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
10. FORMAT: Odpowiadasz WYŁĄCZNIE poprawnym obiektem JSON — bez markdowna, bez komentarzy, bez bloków kodu.
11. KONTEKST WEWNĘTRZNY (ZERO WYCIEKU METADANYCH): Pola systemowe karty (ocena operatora, data ostatniej publikacji, status w pipeline) służą WYŁĄCZNIE do doboru tonu i kąta. NIGDY nie cytuj ich dosłownie w treści posta, hookach ani Threads (zakaz fraz typu "ocena BGG 10/10", "ostatnio publikowana: nigdy", "nigdy nie była publikowana", "status: ideas"). Ocenę operatora oddaj tonem i zaangażowaniem, nie liczbą — chyba że operator sam wyraźnie wpisał ją jako świadomą opinię w tekście posta."""

HOOKS_USER_PROMPT = """Na podstawie notatek twórcy wygeneruj DOKŁADNIE 4 różne warianty otwarcia (hook) na post o grze planszowej.

NOTATKI TWÓRCY:
{notes}

{game_context}

TWARDY ZAKAZ PARAFRAZOWANIA: każdy wariant musi używać innego kąta i innego rodzaju informacji. Nie wolno opisywać tej samej sceny czterema różnymi sformułowaniami. Jeśli notatki nie dają materiału na dany kąt, użyj definicyjnej funkcji wariantu (np. mechanikę, decyzję albo pytanie do społeczności) zamiast przepisywać scenę z innego wariantu.

WARIANTY (każdy 1-2 zdania, max ~200 znaków) — adaptuj je do tego, o czym są notatki (partia, zapowiedź, unboxing, recenzja):
- "situational": klimatyczne otwarcie — konkretna scena lub emocja z notatek (napięcie przy stole LUB oczekiwanie na paczkę, unboxing — zależnie od kontekstu)
- "dilemma": punkt decyzyjny lub wątpliwość wynikająca z notatek — bolesny wybór w partii LUB pytanie "co kryje pudełko" gdy gra jeszcze nie była grana
- "mechanic": konkret z gry lub z notatek — mechanika, komponent, rozmiar, detal; jeśli partia się nie odbyła: to co twórca wie/obserwuje o grze
- "community": bezpośrednie pytanie do obserwujących o ich doświadczenia, opinie lub strategie

Nie cytuj dosłownie metadanych z bloku KONTEKST WEWNĘTRZNY ani fraz systemowych ("ostatnio publikowana", "status", gołe "Ocena BGG X/10") — używaj ich wyłącznie do doboru tonu.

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
6. Nie cytuj dosłownie metadanych z bloku KONTEKST WEWNĘTRZNY ani fraz systemowych ("ostatnio publikowana", "status", gołe "Ocena BGG X/10") — używaj ich wyłącznie do doboru tonu.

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


class LLMCopywriter(LLMCopywriterContract):
    """
    Real LLM copywriting assistant for @botan_gra_sam.

    Provider chain (first available wins):
      BoteX Cloud (own gateway, free models) -> OpenRouter -> OpenAI
      -> Anthropic -> local Ollama -> deterministic CopyEngine fallback.
    Every output passes the anti-slop audit; the deterministic CopyEngine
    remains the offline safety net per the resilience rule.
    """

    def __init__(self, fallback_engine: Optional[CopyEngine] = None):
        self.fallback = fallback_engine or CopyEngine()
        self.blacklist = set(AI_SLOP_BLACKLIST) | set(SPEC_BANNED_PHRASES)
        self._session: Optional[aiohttp.ClientSession] = None
        self._ollama_state: Optional[bool] = None
        self._ollama_checked_at: float = 0.0
        self._last_provider: Optional[str] = None
        self._forced_provider: Optional[str] = None  # set by PUT /api/copy/provider
        self._botex_cloud_state: Optional[bool] = None
        self._botex_cloud_checked_at: float = 0.0
        self._botex_cloud_detail: str = ""
        self._botex_target_cooldown_until: Dict[Tuple[str, str], float] = {}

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

    # ------------------------------------------------------------------
    # BoteX Cloud provider (own gateway, SSE chat, free models)
    # ------------------------------------------------------------------

    @staticmethod
    def _botex_cloud_configured() -> bool:
        return bool(
            os.getenv("BOTEX_CLOUD_URL", "").strip()
            and os.getenv("BOTEX_CLOUD_TOKEN", "").strip()
        )

    async def _botex_cloud_health_ok(self) -> Tuple[bool, str]:
        """
        Cached availability probe. /api/health is agent-forbidden on the
        gateway, so we probe GET /api/chat/sessions instead — any 200 proves
        reachability AND that the agent-scoped token is accepted.
        """
        now = time.monotonic()
        # Positive results cache for 60s; failures only 15s — a single
        # transient timeout on a busy gateway must not block the chain.
        ttl = 60.0 if self._botex_cloud_state is True else 15.0
        if (
            self._botex_cloud_state is not None
            and (now - self._botex_cloud_checked_at) < ttl
        ):
            return self._botex_cloud_state, self._botex_cloud_detail

        ok = False
        detail = "niedostępny"
        if not self._botex_cloud_configured():
            detail = "brak BOTEX_CLOUD_URL/BOTEX_CLOUD_TOKEN"
        else:
            url = os.getenv("BOTEX_CLOUD_URL", "").rstrip("/")
            token = os.getenv("BOTEX_CLOUD_TOKEN", "")
            try:
                timeout = aiohttp.ClientTimeout(total=15, connect=5)
                async with aiohttp.ClientSession(timeout=timeout) as probe:
                    async with probe.get(
                        f"{url}/api/chat/sessions",
                        params={"workspace_dir": ""},
                        headers={"Authorization": f"Bearer {token}"},
                    ) as resp:
                        if resp.status == 200:
                            ok = True
                            detail = "OK"
                        elif resp.status in (401, 403):
                            detail = f"auth odrzucone (HTTP {resp.status})"
                        else:
                            detail = f"HTTP {resp.status}"
            except Exception as e:
                detail = str(e)[:80] or "błąd połączenia"
        self._botex_cloud_state = ok
        self._botex_cloud_checked_at = now
        self._botex_cloud_detail = detail
        return ok, detail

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
            elif fp == "botex_cloud":
                ok, _ = await self._botex_cloud_health_ok()
                if ok:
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
            elif candidate == "botex_cloud":
                ok, _ = await self._botex_cloud_health_ok()
                if ok:
                    return "botex_cloud"
        return None

    @staticmethod
    def _provider_chain() -> List[str]:
        """
        Provider resolution order. Configurable via LLM_PROVIDER_CHAIN
        (comma-separated) — unknown entries are ignored.
        """
        default = "botex_cloud,openrouter,openai,anthropic,ollama"
        raw = os.getenv("LLM_PROVIDER_CHAIN", default)
        valid = {"botex_cloud", "openrouter", "openai", "anthropic", "ollama"}
        chain: List[str] = []
        for entry in raw.split(","):
            name = entry.strip().lower()
            if name in valid and name not in chain:
                chain.append(name)
        return chain or default.split(",")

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

    _BOTEX_ALLOWED_PROVIDERS = frozenset({"openrouter-free", "groq", "cloudflare", "nvidia"})
    _BOTEX_DEFAULT_FALLBACK_TARGETS: Tuple[Tuple[str, str], ...] = (
        ("openrouter-free", ""),
        ("groq", ""),
        ("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
    )

    @staticmethod
    def _fmt_exc(exc: BaseException) -> str:
        msg = str(exc).strip()
        return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__

    @classmethod
    def _botex_cloud_target_allowed(cls, provider: str, model: str) -> bool:
        """Guardrail: never route botex_cloud calls to paid `openrouter` or non-:free slugs."""
        prov = (provider or "").strip().lower()
        mod = (model or "").strip()
        if prov not in cls._BOTEX_ALLOWED_PROVIDERS:
            return False
        if prov == "openrouter-free" and mod:
            return mod == "openrouter/free" or mod.endswith(":free")
        return True

    @classmethod
    def _botex_cloud_targets(cls) -> List[Tuple[str, str]]:
        """
        Ordered (provider, model) targets for BoteX Cloud chat.
        Configured via BOTEX_CLOUD_TARGETS (comma-separated `provider` or
        `provider:model`, e.g. `openrouter-free:openrouter/free,groq,cloudflare:@cf/...`).
        Falls back to (BOTEX_CLOUD_PROVIDER, BOTEX_CLOUD_MODEL) -> groq -> cloudflare.
        Paid `openrouter` is rejected by allowlist.
        """
        raw = os.getenv("BOTEX_CLOUD_TARGETS", "").strip()
        candidates: List[Tuple[str, str]] = []
        if raw:
            for item in raw.split(","):
                entry = item.strip()
                if not entry:
                    continue
                if ":" in entry:
                    prov, mod = entry.split(":", 1)
                else:
                    prov, mod = entry, ""
                candidates.append((prov.strip().lower(), mod.strip()))
        else:
            primary_prov = os.getenv("BOTEX_CLOUD_PROVIDER", "openrouter-free").strip().lower() or "openrouter-free"
            primary_mod = os.getenv("BOTEX_CLOUD_MODEL", "").strip()
            candidates.append((primary_prov, primary_mod))
            for fb_prov, fb_mod in cls._BOTEX_DEFAULT_FALLBACK_TARGETS:
                if fb_prov != primary_prov:
                    candidates.append((fb_prov, fb_mod))

        allowed: List[Tuple[str, str]] = []
        seen: set[Tuple[str, str]] = set()
        for prov, mod in candidates:
            key = (prov, mod)
            if key in seen:
                continue
            if not cls._botex_cloud_target_allowed(prov, mod):
                logger.warning(
                    "BoteX Cloud target rejected by free/non-ZDR guardrail: %s:%s",
                    prov,
                    mod or "<default>",
                )
                continue
            seen.add(key)
            allowed.append(key)
        return allowed

    @staticmethod
    def _botex_failure_cooldown(exc: BaseException) -> float:
        """Cooldown seconds before retrying a failing BoteX Cloud target."""
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            return 60.0
        low = str(exc).lower()
        if any(tok in low for tok in ("auth_failure", "http 401", "http 403", "code: 401", "code: 403", "api key expired")):
            return 300.0
        if any(tok in low for tok in ("http 400", "http 422", "code: 400", "unsupported parameter")):
            return 300.0
        return 60.0

    async def _botex_cloud_single_call(
        self,
        url: str,
        token: str,
        workspace: str,
        provider: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
    ) -> str:
        session_id = f"insta_{uuid.uuid4().hex[:12]}"
        payload = {
            "message": user_prompt,
            "session_id": session_id,
            "workspace_dir": workspace,
            "model": model,
            "provider": provider,
            "profile": os.getenv("BOTEX_CLOUD_PROFILE", "default"),
            "system_prompt": system_prompt,
        }
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-Agent-Id": "insta-manager",
        }
        timeout = aiohttp.ClientTimeout(
            total=float(os.getenv("BOTEX_CLOUD_TIMEOUT", "35")),
            connect=10,
        )
        session = await self._get_session()
        try:
            async with session.post(
                f"{url}/api/chat", json=payload, headers=headers, timeout=timeout
            ) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    raise LLMUnavailableError(
                        f"BoteX Cloud HTTP {resp.status}: {body[:200]}"
                    )
                return await self._consume_botex_sse(resp.content)
        finally:
            # Chat sessions persist transcripts server-side — delete ours
            # (best-effort; prompts carry persona style blocks).
            await self._botex_cloud_delete_session(url, token, session_id, workspace)

    async def _botex_cloud_call(self, system_prompt: str, user_prompt: str) -> str:
        url = os.getenv("BOTEX_CLOUD_URL", "").rstrip("/")
        token = os.getenv("BOTEX_CLOUD_TOKEN", "")
        workspace = os.getenv("BOTEX_CLOUD_WORKSPACE", "")
        targets = self._botex_cloud_targets()
        if not targets:
            raise LLMUnavailableError("BoteX Cloud: no allowed targets configured")

        now = time.monotonic()
        per_target_timeout = float(os.getenv("BOTEX_CLOUD_TIMEOUT", "35"))
        total_budget = float(os.getenv("BOTEX_CLOUD_TOTAL_TIMEOUT", "75"))
        deadline = now + total_budget
        errors: List[str] = []
        attempted = 0
        for provider, model in targets:
            key = (provider, model)
            now = time.monotonic()
            until = self._botex_target_cooldown_until.get(key, 0.0)
            if now < until:
                errors.append(f"{provider}({model or 'default'})=cooldown({int(until - now)}s)")
                continue
            remaining = deadline - now
            if attempted > 0 and remaining < 2.0:
                errors.append(f"{provider}({model or 'default'})=budget_exhausted")
                logger.warning(
                    "BoteX Cloud total timeout budget (%.0fs) exhausted before trying %s:%s",
                    total_budget,
                    provider,
                    model or "<default>",
                )
                break
            attempt_timeout = min(per_target_timeout, max(0.05, remaining))
            attempted += 1
            try:
                text = await asyncio.wait_for(
                    self._botex_cloud_single_call(
                        url, token, workspace, provider, model, system_prompt, user_prompt
                    ),
                    timeout=attempt_timeout,
                )
                self._botex_target_cooldown_until.pop(key, None)
                return text
            except Exception as exc:
                cooldown = self._botex_failure_cooldown(exc)
                self._botex_target_cooldown_until[key] = time.monotonic() + cooldown
                reason = self._fmt_exc(exc)
                errors.append(f"{provider}({model or 'default'})={reason}")
                logger.warning(
                    "BoteX Cloud target %s:%s failed (%s); cooldown %.0fs",
                    provider,
                    model or "<default>",
                    reason,
                    cooldown,
                )

        if attempted == 0:
            raise LLMUnavailableError(
                "BoteX Cloud: all targets in cooldown (" + "; ".join(errors) + ")"
            )
        raise LLMUnavailableError(
            "BoteX Cloud: all targets failed (" + "; ".join(errors) + ")"
        )

    async def _botex_cloud_delete_session(
        self, url: str, token: str, session_id: str, workspace: str
    ) -> None:
        try:
            timeout = aiohttp.ClientTimeout(total=5, connect=3)
            async with aiohttp.ClientSession(timeout=timeout) as probe:
                await probe.delete(
                    f"{url}/api/chat/sessions/{session_id}",
                    params={"workspace_dir": workspace},
                    headers={"Authorization": f"Bearer {token}"},
                )
        except Exception:
            pass

    @staticmethod
    def _handle_botex_event(event: Dict[str, Any], state: Dict[str, str]) -> Optional[str]:
        """
        Dispatch one parsed SSE payload. Returns the final assistant content
        on `done`, raises on `error`/`leak_detected`, None to keep streaming.
        """
        etype = event.get("type")
        if etype == "content_chunk":
            accumulated = event.get("accumulated")
            if isinstance(accumulated, str):
                state["accumulated"] = accumulated
            state["delta_text"] += str(event.get("delta") or "")
        elif etype == "done":
            content = event.get("content")
            if isinstance(content, str) and content.strip():
                logger.debug(
                    "BoteX Cloud done: model=%s provider=%s",
                    event.get("model"),
                    event.get("provider"),
                )
                return content
            return state["accumulated"] or state["delta_text"]
        elif etype == "error":
            code = event.get("code") or "unknown"
            err_class = event.get("error_class") or "unknown"
            message = str(event.get("error") or "unknown error")[:200]
            raise LLMUnavailableError(
                f"BoteX Cloud error [{code}/{err_class}]: {message}"
            )
        elif etype == "leak_detected":
            raise LLMUnavailableError("BoteX Cloud prompt-leak guard triggered")
        return None

    async def _consume_botex_sse(self, stream) -> str:
        """Consume the BoteX Cloud SSE stream; returns final assistant content."""
        state: Dict[str, str] = {"accumulated": "", "delta_text": ""}
        data_lines: List[str] = []

        async def dispatch() -> Optional[str]:
            nonlocal data_lines
            if not data_lines:
                return None
            raw = "\n".join(data_lines).strip()
            data_lines = []
            if not raw:
                return None
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning("BoteX Cloud SSE: unparsable data payload skipped")
                return None
            return self._handle_botex_event(event, state)

        async for raw in stream:
            line = (
                raw.decode("utf-8", errors="replace")
                if isinstance(raw, (bytes, bytearray))
                else str(raw)
            ).rstrip("\r\n")
            if line == "":
                result = await dispatch()
                if result is not None:
                    return result
            elif line.startswith(":"):
                continue  # SSE comment / keepalive
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            # event:/id:/retry: lines are informational — payload carries `type`

        result = await dispatch()
        if result is not None:
            return result
        raise LLMUnavailableError("BoteX Cloud stream ended without done event")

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
        elif provider == "botex_cloud":
            text = await self._botex_cloud_call(system_prompt, user_prompt)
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
            facts.append(f"Ocena społeczności (BGG): {game.rating_avg}/10")

        facts_str = "\n".join(facts)
        return (
            f"{label}:\nFAKTY O GRZE (BGG):\n{facts_str}\n"
            "ZASADA: Fakty niewymienione w powyższym bloku FAKTY O GRZE nie mogą być podawane jako fakty w tekście."
        )

    @staticmethod
    def _internal_context_block(
        game: Optional[BoardGameContext],
        card_status: Optional[str] = None,
    ) -> str:
        """Fenced internal card metadata — tone/angle signal only, never quoted."""
        lines: List[str] = []
        if game is not None:
            if game.user_rating is not None:
                lines.append(f"- Ocena operatora (własna): {game.user_rating}/10")
            lines.append(f"- Ostatnio publikowana: {game.last_posted_at or 'nigdy'}")
        if card_status:
            lines.append(f"- Status karty w pipeline: {card_status}")
        if not lines:
            return ""
        return (
            "\n\nKONTEKST WEWNĘTRZNY (TYLKO DO DOBORU TONU — NIE CYTOWAĆ DOSŁOWNIE):\n"
            + "\n".join(lines)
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

        prompt_notes = strip_metadata_clauses(notes)
        if not prompt_notes:
            raise ValueError(
                "Notatki zawierają wyłącznie metadane systemowe. Dodaj konkret o grze lub partii."
            )

        try:
            user_prompt = (
                HOOKS_USER_PROMPT.format(
                    notes=prompt_notes,
                    game_context=self._describe_game(request.game),
                )
                + self._angle_block(request.content_angle, request.versus_game)
                + self._memory_block(request.game_memory)
                + self._internal_context_block(request.game, request.card_status)
            )
            data = await self._llm_json_call(ANTI_SLOP_SYSTEM_PROMPT + self._persona_block(), user_prompt)

            hooks: Dict[str, str] = {}
            fallback_hooks = self.fallback.generate_hooks(notes, game=core_game)
            for variant in HOOK_VARIANTS:
                text, _ = sanitize_llm_artifacts(str(data.get(variant, "")).strip())
                if text and contains_metadata_leak(text):
                    logger.warning("Stripped internal metadata leak from LLM hook variant '%s'", variant)
                    text = strip_metadata_clauses(text)
                is_clean, violations = self.audit_anti_slop(text) if text else (True, [])
                if not text or not is_clean:
                    flagged.extend(violations)
                    text = fallback_hooks.get(variant, "")
                hooks[variant] = text

            slop_score = min(1.0, len(set(flagged)) / len(HOOK_VARIANTS))
            diversity_warnings, max_hook_similarity = self._hook_diversity_analysis(hooks)
            return HookGenerationResult(
                hooks=hooks,
                slop_score=round(slop_score, 3),
                flagged_phrases=sorted(set(flagged)),
                diversity_warnings=diversity_warnings,
                max_hook_similarity=max_hook_similarity,
            )
        except Exception as e:
            logger.warning(f"LLM hook generation failed ({self._fmt_exc(e)}); using deterministic fallback")
            self._last_provider = "template-fallback"
            fallback_hooks = self.fallback.generate_hooks(notes, game=core_game)
            diversity_warnings, max_hook_similarity = self._hook_diversity_analysis(fallback_hooks)
            return HookGenerationResult(
                hooks=fallback_hooks,
                slop_score=0.0,
                flagged_phrases=[],
                diversity_warnings=diversity_warnings,
                max_hook_similarity=max_hook_similarity,
                degraded=True,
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
        card_status: Optional[str] = None,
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
        degraded = False

        publisher_prompt = "(brak — nie wymyślaj @handle)"
        if publisher_ig_handle:
            publisher_prompt = (
                f"{publisher_name} — oznacz jako {publisher_ig_handle}"
                if publisher_name else publisher_ig_handle
            )

        prompt_notes = strip_metadata_clauses(clean_notes)
        if not prompt_notes:
            raise ValueError(
                "Notatki zawierają wyłącznie metadane systemowe. Dodaj konkret o grze lub partii."
            )

        try:
            user_prompt = (
                CAPTION_USER_PROMPT.format(
                    hook=hook,
                    notes=prompt_notes,
                    game_context=self._describe_game(game),
                    tone=tone,
                    tone_hint=TONE_HINTS.get(tone, TONE_HINTS["authentic_player"]),
                    publisher=publisher_prompt,
                )
                + self._angle_block(content_angle, versus_game)
                + self._memory_block(game_memory)
                + self._internal_context_block(game, card_status)
            )
            data = await self._llm_json_call(ANTI_SLOP_SYSTEM_PROMPT + self._persona_block(), user_prompt)

            body_text, _ = sanitize_llm_artifacts(str(data.get("caption", "")).strip())
            if body_text and contains_metadata_leak(body_text):
                logger.warning("Stripped internal metadata leak from LLM caption body")
                body_text = strip_metadata_clauses(body_text)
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
            candidate = self._strip_threads_hashtags(candidate)
            if candidate and contains_metadata_leak(candidate):
                logger.warning("Stripped internal metadata leak from LLM threads_text")
                candidate = strip_metadata_clauses(candidate)
            th_clean, _ = self.audit_anti_slop(candidate)
            if candidate and th_clean:
                threads_text = self._truncate(candidate, self.THREADS_LIMIT)
        except Exception as e:
            logger.warning(f"LLM caption composition failed ({self._fmt_exc(e)}); using deterministic fallback")
            self._last_provider = "template-fallback"
            degraded = True
            hashtags = self.fallback.generate_hashtags(game=core_game, publisher_tag=publisher_ig_handle)
            stripped_notes = strip_metadata_clauses(clean_notes)
            body_lines = [hook] if (not stripped_notes or stripped_notes in hook) else [hook, "", stripped_notes]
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
        # Defensive: the hashtag-free Threads contract is enforced server-side
        # on every source path, never left to model compliance.
        threads_text = self._truncate(self._strip_threads_hashtags(threads_text), self.THREADS_LIMIT)
        if not threads_text:
            threads_text = self._truncate(self._strip_threads_hashtags(body_text.split("\n")[0] or hook), self.THREADS_LIMIT)
        return RefinedCaptionResult(
            full_caption=full_caption,
            hook=hook,
            body=body_text,
            publisher_tag=publisher_ig_handle,
            hashtags=hashtags,
            threads_text=threads_text,
            word_count=len(full_caption.split()),
            char_count=len(full_caption),
            degraded=degraded,
        )

    THREADS_LIMIT = 500

    _THREADS_HASHTAG_RE = re.compile(r"(?<!\w)#[\wąćęłńóśźżĄĆĘŁŃÓŚŹŻ]+")

    @classmethod
    def _strip_threads_hashtags(cls, text: str) -> str:
        """Deterministic platform filter: Threads copy is hashtag-free by contract."""
        cleaned = cls._THREADS_HASHTAG_RE.sub("", text or "")
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
        cleaned = re.sub(r" *\n *", "\n", cleaned)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        return cleaned.strip()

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

    @staticmethod
    def _hook_content_tokens(text: str) -> set[str]:
        tokens = re.findall(r"[^\W_]+", (text or "").lower(), flags=re.UNICODE)
        return {token for token in tokens if token not in _HOOK_STOPWORDS}

    @staticmethod
    def _jaccard_similarity(a: set[str], b: set[str]) -> float:
        union = a | b
        return len(a & b) / len(union) if union else 0.0

    @staticmethod
    def _normalize_hook_text(text: str) -> str:
        normalized = (text or "").lower()
        normalized = re.sub(r"[^\w\s]+", " ", normalized, flags=re.UNICODE)
        return re.sub(r"\s+", " ", normalized).strip()

    @classmethod
    def _hook_diversity_analysis(cls, hooks: Dict[str, str]) -> Tuple[List[str], float]:
        warnings: List[str] = []
        max_similarity = 0.0
        present = [variant for variant in HOOK_VARIANTS if variant in hooks]
        for idx, left in enumerate(present):
            left_text = str(hooks.get(left) or "")
            left_tokens = cls._hook_content_tokens(left_text)
            left_norm = cls._normalize_hook_text(left_text)
            for right in present[idx + 1:]:
                right_text = str(hooks.get(right) or "")
                jaccard = cls._jaccard_similarity(left_tokens, cls._hook_content_tokens(right_text))
                ratio = SequenceMatcher(None, left_norm, cls._normalize_hook_text(right_text)).ratio()
                pair_similarity = max(jaccard, ratio)
                max_similarity = max(max_similarity, pair_similarity)
                if jaccard >= HOOK_SIMILARITY_WARN_THRESHOLD or ratio >= HOOK_NEAR_IDENTICAL_RATIO:
                    warnings.append(
                        f"Hooki „{left}” i „{right}” są zbyt podobne "
                        f"(Jaccard {jaccard:.2f}, tekst {ratio:.2f})."
                    )
        return warnings, round(max_similarity, 3)

    @classmethod
    def _hook_diversity_warnings(cls, hooks: Dict[str, str]) -> List[str]:
        return cls._hook_diversity_analysis(hooks)[0]

    def audit_anti_slop(self, text: str) -> Tuple[bool, List[str]]:
        """Audits text against banned AI buzzwords. Returns (is_clean, violations)."""
        low = (text or "").lower()
        violations = sorted({phrase for phrase in self.blacklist if phrase in low})
        return (len(violations) == 0, violations)
