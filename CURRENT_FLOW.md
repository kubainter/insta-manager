# Insta Manager â€” Current Flow (po czyszczeniu / refactorze 2025-09)

> Wygenerowano na podstawie stan kodu po usuniÄ™ciu dead code, dodaniu BGG search dla gier spoza pĂłĹ‚ki, naprawie tono-selektor i uproszczeniu Studio 4K.

---

## 1. Stan Architektury (krĂłtko)

| Warstwa | Plik / ModuĹ‚ | Uwagi |
|---------|--------------|-------|
| API / routing | `main.py` | 38 endpointĂłw, FastAPI + uvicorn |
| DB | `core/db.py` | SQLite WAL, migracje lekki, `PUBLISHER_DB` dla testĂłw |
| Modele | `core/models.py` | Pydantic v2, `KanbanStatus`, `HookVariant`, `ToneStyle` |
| Copywriter | `services/llm_copywriter_impl.py` | LLM chain (order via LLM_PROVIDER_CHAIN; default Devin local→Ollama→OpenRouter→OpenAI→Anthropic→Agy→BoteX→fallback) + persona + BGG facts enrichment + per-game memory injected into prompts |
| Persona | `services/persona.py` | IG captions â†’ styl pisma â†’ `data/persona.json` (injected do promptĂłw) |
| BGG | `services/bgg.py` | XMLAPI2 (token) + **geekdo JSON API (bez tokenu)** dla search/resolve |
| Shelf | `services/shelf_sync.py` | CSV source of truth, watcher mtime, upsert idempotent |
| Photo/Render | `core/photo_engine.py`, `core/renderer.py` | CLAHE/Unsharp, smart crop, manual crop (drag+zoom), Spotlight render |
| Studio UI | `frontend/index.html` + `frontend/js/app.js` | Vue 3 buildless, cropper interaktywny, auto-preview debounce |
| Publish | `services/meta_publisher_impl.py` | IG/FB/Threads, one-shot media tokens, human approval gate |
| Scheduler | `services/scheduler.py` | 30s tick, rate-limit guard (25/24h), missed-post grace (6h) |
| Cross-post | `services/crosspost.py` | FB Page + Threads (best-effort, nigdy nie rollbackuje IG) |

---

## 2. Flow: Nowy post od A do Z (Copywriter + Studio + Publish)

```mermaid
flowchart TD
  A[Nowa karta w "PomysĹ‚y"] --> B{Wybierz grÄ™}
  B -->|Z pĂłĹ‚ki| C[select board_game_id]
  B -->|Spoza pĂłĹ‚ki| D[Input "Szukaj w BGGâ€¦"]
  D --> E[GET /api/bgg/search?q=â€¦]
  E --> F[Wybierz wynik â†’ GET /api/bgg/resolve?bgg_id=]
  F --> G[game_ref JSON na karcie]
  C --> H[Notatki + ZdjÄ™cia]
  G --> H
  H --> I[Copywriter: Generuj hooki]
  I --> J[POST /api/copy/hooks {notes, game_id?, game_ref?}]
  J --> K[4 warianty hookĂłw + engine badge]
  K --> L[Wybierz wariant / zmieĹ„ Ton]
  L --> M[POST /api/copy/compose {notes, hook_variant, game_id?, game_ref?, tone}]
  M --> N[PeĹ‚ny caption + Threads variant â‰¤500ch]
  N --> O[Auto-save do karty]
  O --> P[Studio 4K â€” OPCJONALNIE]
  P --> Q{Tryb}
  Q -->|ZdjÄ™cie na feed| R[Cropper 4:5/1:1/9:16 + CLAHE/Unsharp â†’ "UĹĽyj jako media posta"]
  Q -->|Kompozycja 4K| S[Cropper hero-box + gra z pĂłĹ‚ki LUB custom title â†’ Render Spotlight]
  R --> T[Media gotowe do publikacji]
  S --> T
  T --> U[Approve â†’ karta w "Zatwierdzone"]
  U --> V[Schedule / Publish (human-in-the-loop)]
```

### Kluczowe punkty kontrolne (gates)

| Krok | Walidacja | BĹ‚Ä…d = 422 |
|------|-----------|------------|
| Move â†’ "Przygotowywanie" | `board_game_id` XOR `game_ref` | "Wymaga gry lub referencji BGG" |
| Move â†’ "Zatwierdzone" | caption + media + `is_approved=true` | "Brak podpisu/mediĂłw/zatwierdzenia" |
| Move â†’ "Zaplanowane" | `scheduled_for` | "Brak daty publikacji" |
| Move â†’ "Opublikowane" | karta miaĹ‚a `is_approved=true` | "Nie zatwierdzono" |
| `/api/posts/{id}/publish` | `is_approved` **przed** sieciÄ… | `PostNotApprovedError` |

---

## 3. Copywriter â€” PeĹ‚ny Pipeline

### Endpointy
- `POST /api/copy/hooks` â€” 4 warianty otwarcia (situational / dilemma / mechanic / community)
- `POST /api/copy/compose` â€” PeĹ‚ny caption + Threads variant (ten sam LLM call)
- `GET /api/copy/engine-status` â€” `{engine: "agy" | "ollama" | "template-fallback" â€¦}`

### Payload hooks
```json
{
  "notes": "OtrzymaĹ‚em tracking paczki...",
  "game_id": "381248",           // opcjonalnie â€” gra z pĂłĹ‚ki
  "game_ref": {                  // opcjonalnie â€” gra SPOZA pĂłĹ‚ki (z BGG search)
    "id": "466594",
    "name": "20 Strong: Nemesis",
    "year_published": 2026,
    "publishers": ["Chip Theory Games"],
    "mechanics": ["Dice Rolling", "Hidden Victory Points"]
  }
}
```
> **Zasada:** `game_id` i `game_ref` sÄ… wzajemnie wykluczajÄ…ce siÄ™. WybĂłr z pĂłĹ‚ki czyĹ›ci `game_ref` i odwrotnie.

### Prompt Construction (backend)
1. **System prompt** = `ANTI_SLOP_SYSTEM_PROMPT` + `_persona_block()` (zaĹ‚aduje `data/persona.json`)
2. **User prompt (hooks)** = `HOOKS_USER_PROMPT` z `{notes, game_context}`
3. **User prompt (compose)** = `CAPTION_USER_PROMPT` z `{hook, notes, game_context, tone, tone_hint, publisher}`
   - `tone_hint` pochodzi z `TONE_HINTS[tone]` â€” teraz **mocne, operatywne dyrektywy** (prefixed "NAKTĂ“R TONU (waĹĽniejszy niĹĽ domyĹ›lny styl): â€¦")
4. **Persona inject** = `style_summary`, `tone_traits`, `signature_phrases` (21 zweryfikowanych), `emoji_usage`, `sentence_style`, `dont`

### Tone Selector (UI)
```html
<select v-model="selectedTone" @change="onToneChange">
  <option value="authentic_player">Autentyczny Gracz</option>
  <option value="tactical_deep_dive">Tactical Deep-Dive</option>
  <option value="dramatic_story">Dramatyczna OpowieĹ›Ä‡</option>
  <option value="honest_critique">Uczciwa Krytyka</option>
</select>
```
- `@change="onToneChange"` â†’ `composeFullCaption()` (jeĹ›li hooki juĹĽ sÄ…)
- Backend przyjmuje `ToneStyle = "authentic_player" | "tactical_deep_dive" | "dramatic_story" | "honest_critique"`

### Fallback Behavior
- Gdy **ĹĽaden provider nie odpowiada** â†’ `template-fallback` (deterministyczny `CopyEngine`)
- Fallback hooki: neutralne otwarcia ("Emocje wokĂłĹ‚ X â€” {notes}", "Wielkie pytanie wokĂłĹ‚ X: {notes}") â€” **nie fabrykujÄ… rozegranej partii**
- Fallback caption: tylko hook + notes (bez duplikacji)

---

## 4. Studio 4K â€” Uproszczony Pipeline

### Dwa tryby wyjĹ›cia (toggle na gĂłrze panelu)

| Tryb | Opis | Cropper Aspect | Output |
|------|------|----------------|--------|
| đź“· **ZdjÄ™cie na feed** | Przetworzone zdjÄ™cie prosto do posta | 4:5 / 1:1 / 9:16 = faktyczny format publikacji | `POST /api/photo/process-final` â†’ full-res (crop+CLAHE+Unsharp) â†’ `media_paths` + thumbnail |
| â­ **Kompozycja 4K** | Gold-frame + god-rays layout | hero-box ~1.23:1 (zaleĹĽny od canvasu) | `POST /api/render/spotlight` â†’ `spotlight_*.png` thumbnail |

### Interakcje Croppera
- **Drag** = pan (przesuwanie kadru)
- **Scroll** = zoom 1Ă—â€“5Ă— (clamp do granic obrazu)
- **Reset** = powrĂłt do smart-crop auto
- **Auto-preview** = `watch photoSettings` z debounce 400 ms (brak przycisku "PodglÄ…d")

### Render Spotlight
- `game_id` **opcjonalny** â€” moĹĽna wpisaÄ‡ `custom_title` (pole pod selectem)
- Badge BGG (â… rating, âš– weight) **tylko gdy gra ma statystyki** â€” custom title = bez badge'a
- `crop_zoom`, `crop_cx`, `crop_cy` trafiajÄ… do rendera â†’ kompozycja kadruje hero dokĹ‚adnie tak jak ustawiono

### UsuniÄ™te / Uproszczone
- âťŚ Przycisk "PodglÄ…d na Ĺ»ywo" (byĹ‚ zbÄ™dny â€” auto-preview)
- âťŚ WymĂłg wyboru gry z pĂłĹ‚ki przy renderze
- âťŚ DomyĹ›lne agresywne CLAHE 2.5 / Unsharp 1.3 â†’ teraz 1.5 / 0.6 (Unsharp do 0 = wyĹ‚Ä…czony)
- âťŚ Myliwy komunikat "Wyrenderowany Post 4K" dla zdjÄ™Ä‡ `processed_*.jpg` â€” render block widoczny **tylko w trybie Spotlight**

---

## 5. BGG Search dla Gier Spoza Kolekcji

### Endpointy
| Endpoint | Opis | Auth |
|----------|------|------|
| `GET /api/bgg/search?q=20+Strong` | `geeksearch.php` + curl_cffi (Chrome TLS, omija Cloudflare) | **brak** |
| `GET /api/bgg/resolve?bgg_id=466594` | `api.geekdo.com/api/geekitems` â†’ peĹ‚ny kontekst | **brak** |

### Response `resolve`
```json
{
  "id": "466594",
  "name": "20 Strong: Nemesis",
  "year_published": 2026,
  "subtype": "boardgameexpansion",
  "publishers": ["Chip Theory Games"],
  "mechanics": ["Dice Rolling", "Hidden Victory Points", "Semi-Cooperative Game"],
  "min_players": 1, "max_players": 3,
  "min_playtime": 40, "max_playtime": 60,
  "image_url": "https://cf.geekdo-images.com/...jpg"
}
```

### Persistence na Karcie
- Kolumna `kanban_cards.game_ref` (TEXT, JSON) â€” **nie trafia do `board_games`**, nie zaĹ›mieca pĂłĹ‚ki
- `board_game_id` i `game_ref` sÄ… wzajemnie wykluczone (UI czyĹ›ci drugie przy wyborze pierwszego)
- Copywriter payloady przyjmujÄ… `game_ref` â†’ `_ref_to_context()` buduje `BoardGameContext`

---

## 6. Persona System

### Pliki
| Plik | Rola |
|------|------|
| `data/persona.json` | **Kanoniczny** â€” merged Agy + DeepSeek (zweryfikowane 21/22 fraz w korpusie) |
| `data/persona_agy.json` | Backup czystego Agy |
| `data/persona_botex.json` | Backup czystego DeepSeek |

### Wstrzykiwanie
`_persona_block()` â†’ Ĺ‚aduje `data/persona.json` przy **kaĹĽdym** request (bez restartu):
- Hooks: `ANTI_SLOP_SYSTEM_PROMPT` + persona
- Compose: `ANTI_SLOP_SYSTEM_PROMPT` + persona
- Threads variant: ten sam LLM call (pole `threads_text` w JSON)

### Refresh
`POST /api/persona/refresh?limit=50` â†’ map-reduce (5 chunkĂłw Ă— 10 captionĂłw) â†’ synteza â†’ zapis do `persona.json`

---

## 7. Publish Pipeline (Human-in-the-loop)

Przed publikacjÄ… karta ma selektor **Publikuj na** z trzema niezaleĹĽnymi celami:

- `Instagram`
- `Facebook`
- `Threads`

MoĹĽna wybraÄ‡ dowolny zestaw, takĹĽe tylko Facebook albo tylko Threads. DomyĹ›lnie stare i nowe posty majÄ… `publish_targets=["instagram"]`, wiÄ™c dotychczasowe karty zachowujÄ… siÄ™ bezpiecznie.

Cele sÄ… zapisane na poĹ›cie w kolumnie `posts.publish_targets` jako JSON. Publikacja rÄ™czna moĹĽe dodatkowo przekazaÄ‡ je w payloadzie:

```json
POST /api/posts/{id}/publish
{"publish_targets": ["instagram", "threads"]}
```

```mermaid
sequenceDiagram
  participant UI
  participant API
  participant Scheduler
  participant IG as Instagram
  participant X as Facebook/Threads

  UI->>API: PUT /api/posts/{id} {publish_targets: [...]}
  UI->>API: POST /api/posts/{id}/publish {publish_targets: [...]}
  API->>API: validate_publishable() + approval + config gate
  alt Instagram selected
    API->>IG: create container â†’ poll â†’ media_publish
  end
  alt Facebook or Threads selected
    API->>X: publish only selected targets
  end
  API->>DB: persist result + per-platform crosspost results
  API-->>UI: 202 processing â†’ poll status
```

- Facebook/Threads **nie sÄ… juĹĽ automatycznym fan-outem** po kaĹĽdym Instagramie.
- Facebook-only i Threads-only sÄ… obsĹ‚ugiwane niezaleĹĽnie; Instagram nie jest wymagany.
- Wyniki dodatkowych platform sÄ… zapisane w `posts.insights.crosspost` (takĹĽe `not configured` / bĹ‚Ä™dy).
- IG publikuje siÄ™ pierwszy i jest zapisywany od razu â€” bĹ‚Ä…d FB/Threads po sukcesie IG lÄ…duje w `insights.crosspost` + alert, bez oznaczania posta jako failed.
- Brak konfiguracji ktĂłrejkolwiek zaznaczonej platformy blokuje publikacjÄ™ przed wywoĹ‚aniem sieci.
- **Rate limit** 25/24h dotyczy tylko publikacji Instagram API.
- **Missed posts** > 6h grace â†’ disarmed + alert

---

## 8. Scheduler & Background Jobs

| Job | InterwaĹ‚ | Opis |
|-----|----------|------|
| `publish_tick` | 30s | Sprawdza `scheduled_for` due, publikuje approved |
| `shelf_watcher` | co tick | mtime CSV â†’ re-sync jeĹ›li zmieniony |
| `verify_subtypes` | co tick (gdy brakuje) | geekdo API â†’ `bgg_subtype` autorytatywny |
| `radar_populate` | codziennie / on-demand | RSS publishers + Gamefound + BGG activity feeds â†’ `idea_suggestions` |
| `token_maintenance` | codziennie + startup catch-up | Instagram Unified verify-only; Threads rotating refresh through encrypted vault/TokenManager |
| `alerts` | on-event | Discord/Telegram webhook na fail/publish/missed/rate-limit |

---

## 9. Testing & Quality Gates

```bash
# Unit + Integration
.venv\Scripts\pytest.exe tests -v        # 122 passed

# E2E (Playwright, podnosi wĹ‚asny serwer na temp DB)
.venv\Scripts\python.exe test_e2e_unified_workflow.py

# Lint / Typecheck (jeĹ›li skonfigurowane)
# ruff check . && mypy .
```

**Coverage areas:**
- Kanban CRUD + move gates (`test_api.py`)
- Copywriter engine + persona + tone + fallback (`test_services_impl.py`)
- Photo engine: smart crop, CLAHE, manual crop, proxy (`test_services_impl.py`)
- Renderer: spotlight, instagram mockup (`test_renderer.py`)
- BGG: CSV parser, geekdo resolve, shelf sync (`test_services_impl.py`)
- Scheduler, cross-post, export, persona, radar

---

## 10. Dead Code / Redundancy UsuniÄ™te (podsumowanie)

| Co usuniÄ™to | Dlaczego |
|-------------|----------|
| `BGGClient.download_image`, `get_games_details_batched`, `_parse_thing_xml` | Brak callerĂłw produkcyjnych |
| `core/db.py`: `get_post_by_external_id`, `list_due_scheduled_posts`, `delete_post` | Nigdy nie wywoĹ‚ywane |
| `services/media_links.py: pending()` | Unused |
| `services/alerter.py: alert_sync()` | Unused |
| `core/photo_engine.py`: `process_file`, `denoise`, `PhotoConfig.target_aspects`, `denoise_strength` | Dead chain, uĹĽywane tylko w testach proposalowych |
| `core/renderer.py`: `render_54321_edition` | Tylko w testach, brak endpointu/UI |
| `services/llm_copywriter_impl.py`: `compose_threads_variant`, `THREADS_USER_PROMPT` | Threads variant robi siÄ™ w compose callu |
| `services/crosspost.py`: `enabled_platforms` | Tylko w testach |
| `core/export.py`: `safe_cv2_write` import | Unused |
| `contracts/__init__.py`: `BGGForumScraperContract` | Brak implementacji |
| `PublisherMapUpdate` model | Unused |
| Duplicate `utc_now_iso` (db.py â†’ models.py) | DRY |
| Redundant local imports (`from PIL import Image` w funkcji, `import re` w metodach, `from datetime import datetime` w metodach) | Hygiena |
| `print()` w `export.py` â†’ `logger.warning` | Consistent logging |
| `_pending_tokens` w `meta_publisher_impl.py` | Dead store (TTL expiry w registry) |
| `uploadCsvFile` alias w `app.js` | Unused |

---

## 11. Environment Variables (kluczowe)

```bash
# LLM Chain
DEVIN_LOCAL_ENABLED=1      # project-level provider zamiast Agy; nie wymaga Toolport
DEVIN_AGENT_TYPE=summarizer
AGY_ENABLED=0              # opcjonalny fallback, Antigravity IDE musi byÄ‡ odpalone
AGY_MODEL=gemini-flash
BOTEX_ENABLED=0
OLLAMA_BASE_URL=http://127.0.0.1:11434
OPENROUTER_API_KEY=        # optional
OPENAI_API_KEY=            # optional
ANTHROPIC_API_KEY=         # optional

# Meta
META_UNIFIED_ACCESS_TOKEN=  # Unified Login bootstrap do encrypted vault; runtime verify-only
INSTAGRAM_BUSINESS_ACCOUNT_ID=  # IG user_id
META_API_VERSION=v24.0
MEDIA_PUBLIC_BASE_URL=  # run_public.py / run_public_cf.py ustawiajÄ… automatycznie

# BGG
BGG_API_TOKEN=             # XMLAPI2 (opcjonalny â€” geekdo dziaĹ‚a bez)
SHELF_CSV_PATH=data/bgg_collection.csv

# Scheduler / Limits
META_PUBLISH_DAILY_LIMIT=25
MISSED_GRACE_H=6
MCP_AGENT_HEALTH_TTL=60

# Alerting
ALERT_WEBHOOK_URL=         # Discord/Slack
ALERT_TELEGRAM_CHAT_ID=    # optional
```

---

## 12. Uruchomienie

```bash
# Dev (reload, wyklucza .venv, assets, data)
.venv\Scripts\python.exe run.py

# Public via ngrok (tylko /media/* na tunelu)
.venv\Scripts\python.exe run_public.py

# Public via Cloudflare Quick Tunnel (tymczasowy, bez logowania/domeny)
$env:CF_QUICK_TUNNEL="1"
.venv\Scripts\python.exe run_public_cf.py

# Public via Cloudflare named tunnel (stabilny hostname)
$env:CF_QUICK_TUNNEL="0"
$env:CF_TUNNEL_HOSTNAME="media.example.com"
.venv\Scripts\python.exe run_public_cf.py

# NajproĹ›ciej: wybĂłr trybu przez menu
run_app.bat
```

---

*Dokument aktualizowany na podstawie bieĹĽÄ…cego stanu kodu. Ostatnia weryfikacja: **122 passed**.*