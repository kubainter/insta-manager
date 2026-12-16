# Insta Manager — Current Flow

Architecture and runtime flow overview (covering BGG off-shelf search, tone selector, simplified Studio 4K, and Unified Login publish pipeline).

---

## 1. Architecture Overview

| Layer | File / Module | Notes |
|-------|---------------|-------|
| API / routing | `main.py` | FastAPI + uvicorn |
| DB | `core/db.py` | SQLite WAL, lightweight migrations, `PUBLISHER_DB` for tests |
| Models | `core/models.py` | Pydantic v2, `KanbanStatus`, `HookVariant`, `ToneStyle` |
| Copywriter | `services/llm_copywriter_impl.py` | Configurable `LLM_PROVIDER_CHAIN` (default: Devin local -> Ollama -> OpenRouter -> OpenAI -> Anthropic -> Agy -> BoteX -> fallback) + persona + BGG facts + per-game memory |
| Persona | `services/persona.py` | IG captions -> writing style -> `data/persona.json` (injected into prompts) |
| BGG | `services/bgg.py` | XMLAPI2 (token) + geekdo JSON API (no token) for search/resolve |
| Shelf | `services/shelf_sync.py` | CSV source of truth, mtime watcher, idempotent upsert |
| Photo/Render | `core/photo_engine.py`, `core/renderer.py` | CLAHE/Unsharp, smart crop, manual crop (drag+zoom), Spotlight render |
| Studio UI | `frontend/index.html` + `frontend/js/app.js` | Buildless Vue 3, interactive cropper, debounced auto-preview |
| Publish | `services/meta_publisher_impl.py` | IG/FB/Threads, one-shot media tokens, human approval gate |
| Scheduler | `services/scheduler.py` | 30s tick, rate-limit guard (25/24h), missed-post grace (6h) |
| Cross-post | `services/crosspost.py` | FB Page + Threads (best-effort, never rolls back IG) |

---

## 2. End-to-End Post Flow (Copywriter -> Studio -> Publish)

```mermaid
flowchart TD
  A[New card in Ideas] --> B{Pick a game}
  B -->|From shelf| C[select board_game_id]
  B -->|Off-shelf| D[Search BGG input]
  D --> E[GET /api/bgg/search?q=...]
  E --> F[Pick result -> GET /api/bgg/resolve?bgg_id=]
  F --> G[game_ref JSON on card]
  C --> H[Notes + Photos]
  G --> H
  H --> I[Copywriter: Generate hooks]
  I --> J[POST /api/copy/hooks {notes, game_id?, game_ref?}]
  J --> K[4 hook variants + engine badge]
  K --> L[Pick variant / switch tone]
  L --> M[POST /api/copy/compose {notes, hook_variant, game_id?, game_ref?, tone}]
  M --> N[Full caption + Threads variant <=500 chars]
  N --> O[Auto-save to card]
  O --> P[Studio 4K - optional]
  P --> Q{Mode}
  Q -->|Feed photo| R[Cropper 4:5/1:1/9:16 + CLAHE/Unsharp -> Use as post media]
  Q -->|4K composition| S[Cropper hero-box + game or custom title -> Render Spotlight]
  R --> T[Media ready to publish]
  S --> T
  T --> U[Approve -> card moves to Approved]
  U --> V[Schedule / Publish - human-in-the-loop]
```

### Move Gates (422 on failure)

| Step | Check |
|------|-------|
| Move -> Preparing | `board_game_id` XOR `game_ref` required |
| Move -> Approved | caption + media + `is_approved=true` required |
| Move -> Scheduled | `scheduled_for` required |
| Move -> Published | card must have `is_approved=true` |
| `/api/posts/{id}/publish` | `is_approved` checked **before** any network call (`PostNotApprovedError`) |

---

## 3. Copywriter Pipeline

### Endpoints
- `POST /api/copy/hooks` — 4 opening variants (`situational`, `dilemma`, `mechanic`, `community`)
- `POST /api/copy/compose` — full IG caption + Threads variant (single LLM call)
- `GET /api/copy/engine-status` — `{engine: "devin" | "ollama" | "template-fallback" ...}`

### Hooks Payload
```json
{
  "notes": "Tracking number just arrived...",
  "game_id": "381248",
  "game_ref": {
    "id": "466594",
    "name": "20 Strong: Nemesis",
    "year_published": 2026,
    "publishers": ["Chip Theory Games"],
    "mechanics": ["Dice Rolling", "Hidden Victory Points"]
  }
}
```
> `game_id` and `game_ref` are mutually exclusive. Picking a shelf game clears `game_ref` and vice versa.

### Prompt Construction
1. **System prompt** = `ANTI_SLOP_SYSTEM_PROMPT` + `_persona_block()` (loads `data/persona.json`)
2. **User prompt (hooks)** = `HOOKS_USER_PROMPT` with `{notes, game_context}`
3. **User prompt (compose)** = `CAPTION_USER_PROMPT` with `{hook, notes, game_context, tone, tone_hint, publisher}`
4. **Persona inject** = `style_summary`, `tone_traits`, `signature_phrases`, `emoji_usage`, `sentence_style`, `dont`

### Tone Selector & Fallback
- Supported `ToneStyle` values: `"authentic_player" | "tactical_deep_dive" | "dramatic_story" | "honest_critique"`.
- Switching tone in the UI triggers `composeFullCaption()` when hooks already exist.
- When no LLM provider responds, the deterministic `CopyEngine` (`template-fallback`) builds neutral hooks and a clean caption from `hook + notes` without inventing play sessions.

---

## 4. Studio 4K Pipeline

### Two Output Modes
| Mode | Description | Cropper Aspect | Output |
|------|-------------|----------------|--------|
| **Feed photo** | Processed photo straight to the post | 4:5 / 1:1 / 9:16 | `POST /api/photo/process-final` -> full-res (`crop + CLAHE + Unsharp`) -> `media_paths` + thumbnail |
| **4K composition** | Gold-frame + god-rays layout | hero-box ~1.23:1 | `POST /api/render/spotlight` -> `spotlight_*.png` thumbnail |

### Cropper Controls
- **Drag** = pan
- **Scroll** = zoom 1x-5x (clamped to image bounds)
- **Reset** = back to auto smart-crop
- **Auto-preview** = `watch photoSettings` with a 400 ms debounce
- **Render Spotlight**: `game_id` is optional (`custom_title` works without BGG stats badge); `crop_zoom`, `crop_cx`, `crop_cy` pass straight to the renderer.

---

## 5. Off-Shelf BGG Search

| Endpoint | How it works | Auth |
|----------|--------------|------|
| `GET /api/bgg/search?q=20+Strong` | `geeksearch.php` + `curl_cffi` (Chrome TLS, bypasses Cloudflare) | none |
| `GET /api/bgg/resolve?bgg_id=466594` | `api.geekdo.com/api/geekitems` -> full game context | none |

- Stored in `kanban_cards.game_ref` (TEXT, JSON) so off-shelf games don't pollute `board_games`.
- `board_game_id` and `game_ref` are mutually exclusive; copywriter payloads accept `game_ref` and build `BoardGameContext` via `_ref_to_context()`.

---

## 6. Persona & Game Memory

- `data/persona.json` is the canonical style profile loaded by `_persona_block()` on each request (no server restart needed).
- `POST /api/persona/refresh` fetches recent IG captions once and updates both the writing-style profile and per-game personal cards in `game_memory`.

---

## 7. Publish Pipeline (Human-in-the-Loop)

Each card has a target selector (`publish_targets` JSON column on `posts`, defaulting to `["instagram"]`) with three independent targets:
- `instagram`
- `facebook`
- `threads`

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
    API->>IG: create container -> poll -> media_publish
  end
  alt Facebook or Threads selected
    API->>X: publish only selected targets
  end
  API->>DB: persist result + per-platform crosspost results
  API-->>UI: 202 processing -> poll status
```

- Facebook and Threads are independent targets, not automatic fan-out after Instagram.
- Cross-post outcomes land in `posts.insights.crosspost`; a failure on FB/Threads after a successful IG publish triggers an alert without rolling back IG.
- Missing configuration for any selected target blocks publishing before any network call.
- Instagram's 25/24h rate-limit guard applies only to IG API publishes; posts overdue past `MISSED_GRACE_H` (default 6h) are disarmed and alerted.

---

## 8. Scheduler & Background Jobs

| Job | Interval | Purpose |
|-----|----------|---------|
| `publish_tick` | 30s | Finds due `scheduled_for` posts and publishes approved ones |
| `shelf_watcher` | per tick | Re-syncs `SHELF_CSV_PATH` when file mtime changes |
| `verify_subtypes` | per tick (when missing) | Resolves authoritative `bgg_subtype` via geekdo API |
| `radar_populate` | periodic / on-demand | Polls RSS feeds, Gamefound, and BGG activity into `idea_suggestions` |
| `token_maintenance` | daily + startup catch-up | IG Unified verify-only; rotating Threads refresh via encrypted vault |
| `alerts` | on-event | Discord/Telegram webhook for failures, publishes, missed posts, rate limits |

---

## 8b. Collaboration Guardrails, Preflight & Audit Log

- **RBAC & quotas (`services/auth.py`)**: `role="agent"` is confined to `ideas` / `preparing` / `studio` drafts, blocked from `/approve`, `/publish`, `/schedule`, `DELETE`, and admin routes, and rate-limited via `AGENT_LLM_HOURLY_LIMIT` (default `30`) and `AGENT_UPLOAD_HOURLY_LIMIT` (default `40`). Editing an approved post resets `is_approved=False` and returns the card to `studio`.
- **Media validation (`core/media_validator.py`)**: `resolve_safe_media_path` enforces containment to `assets/uploads`, `assets/covers`, and `exports`; `validate_uploaded_bytes` blocks script uploads (`.svg`/`.html`); `GET /api/posts/{id}/preflight` and `PUT /api/posts/{id}/approve` enforce Instagram `4:5`–`1.91:1` aspect ratio and container rules (`422` on blocking issues).
- **Dry-run & audit (`core/db.py`, `services/scheduler.py`)**: `POST /api/posts/{id}/dry-run` validates media and local one-shot links with zero Meta calls; `is_test=True` cards are excluded from `claim_due_scheduled_posts` and rejected by `execute_publish_pipeline`. `post_audit_log` powers `GET /api/posts/{id}/audit-log` and admin `POST /api/posts/{id}/revert/{event_id}`.

---

## 9. Running & Testing

```bash
# Dev server (auto-reload, excludes .venv, assets, data)
.venv\Scripts\python.exe run.py

# Public via ngrok (exposes /media/* only)
.venv\Scripts\python.exe run_public.py

# Public via Cloudflare named tunnel
$env:CF_QUICK_TUNNEL="0"
$env:CF_TUNNEL_HOSTNAME="media.example.com"
.venv\Scripts\python.exe run_public_cf.py

# Unit + integration tests
.venv\Scripts\pytest.exe tests -v

# E2E (Playwright against an isolated temp DB)
.venv\Scripts\python.exe test_e2e_unified_workflow.py
```
