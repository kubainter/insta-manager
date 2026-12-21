# InstaManager — Agent REST API

Kontakt kontraktowy dla integracji z rolą `agent` (np. zewnętrzny redaktor/automat). Dokument nie zawiera żadnych sekretów — token operatora/agenta nigdy nie trafia do repo.

## 1. Uwierzytelnianie

### REST Bearer (rekomendowane dla agentów)

```
Authorization: Bearer <AGENT_API_TOKEN>
```

- JSON REST, **nie wymaga** nagłówka `X-Insta-Manager-Client: local-ui` (to zabezpieczenie CSRF dotyczy wyłącznie klientów przeglądarkowych).
- Token sprawdzany per request; unieważnienie (kill-switch `POST /api/auth/agent-access` przez operatora) odcina dostęp natychmiast.
- Rola: `agent` — robocza strefa pipeline'u, bez praw publikacji.

### Sesja przeglądarkowa (alternatywa, tylko UI)

`POST /api/auth/login` → HttpOnly cookie `insta_session` (TTL: agent 8h, operator 168h). Klient przeglądarkowy musi dodatkowo wysyłać `X-Insta-Manager-Client: local-ui` przy każdej mutacji.

### Introspekcja

```
GET /api/auth/me
```

Odpowiedź: `role`, `expires_at`, oraz dla agenta niekonsumujący podgląd kwot (`quotas.llm`, `quotas.upload` — `used`/`limit`/`window_s`).

## 2. Strefa uprawnień roli `agent`

**Dozwolone kolumny pipeline'u:** `ideas`, `preparing`, `studio` (robocze).

**Twarde 403 (brak wyjątków):**

- zatwierdzanie, publikacja, planowanie: `POST /api/posts/{id}/approve`, `/publish`, `/schedule` (+ `DELETE` schedule)
- usuwanie kart: `DELETE /api/kanban/{id}`
- przesuwanie terminu operatora (`postpone` na kartach poza strefą)
- `GET/POST /api/meta/*`, `/api/health/*`, `/api/admin/*`, `POST /api/auth/agent-access`
- edycja kart poza strefą `ideas/preparing/studio`, kart zatwierdzonych albo zaplanowanych (nawet w strefie)

**Kwoty godzinne (okno kroczące 3600 s):**

| Zasób | Domyślny limit | Env |
|---|---|---|
| Generowanie LLM (hooks/compose) | 30/h | `AGENT_LLM_HOURLY_LIMIT` |
| Upload mediów | 40/h | `AGENT_UPLOAD_HOURLY_LIMIT` |

Przekroczenie → `429` z komunikatem po polsku.

## 3. Idempotency-Key (mutacje powtarzalne)

`POST /api/kanban`, `POST /api/kanban/{card_id}/duplicate`, `POST /api/candidates/{candidate_id}/decide` i `POST /api/candidates/batch-decide` akceptują opcjonalny nagłówek:

```
Idempotency-Key: <unikalny-klucz-max-128-znakow>
```

Semantyka:

- **Retry z tym samym kluczem i identycznym payloadem** → `200` z nagłówkiem `X-Idempotent-Replay: true` i ciałem oryginalnej odpowiedzi. Efekt uboczny **nie** jest powtarzany (karta/decyzja nie powstaje drugi raz).
- **Ten sam klucz z innym payloadem** → `409 Conflict`.
- Brak nagłówka → zachowanie bez zmian (dla kart każdy POST tworzy nową kartę; decyzje kandydatów są chronione stanami, ale retry nie dostaje replay).
- Klucze trzymane w pamięci procesu: TTL 15 min, max 512 wpisów (FIFO eviction). Po restarcie backendu klucze wygasają — bezpieczny retry wymaga nowego klucza dopiero po potwierdzeniu, że pierwsza próba nie powiodła się.

Zalecenie: generuj klucz per intencja (np. `uuid4` na kartę albo decyzję), nie per request HTTP retry.

## 4. Candidate inbox (discovery → selekcja redakcyjna)

Radar nie tworzy już kart Kanban automatycznie. Sygnały trafiają do `content_candidates`; dopiero decyzja roli `agent` albo operatora materializuje kartę.

### Odczyt kolejki i kontekstu

```
GET /api/candidates?due_only=true&limit=80
GET /api/candidates/{candidate_id}
GET /api/editorial/context
```

- Kolejka jest chronologiczna; `editorial_priority` jest podpowiedzią, nie sortowaniem.
- `due_only=true` zwraca aktywnych kandydatów gotowych do decyzji, w tym wróconych z `defer`/`needs_evidence`.
- Detail zawiera `evidence_items`, `shelf_context`, `cluster_candidates` i — dla gry z półki — `game_memory`.
- `editorial/context` zawiera mix ostatnich 14 postów, `external_streak`, skróty ostatnich captionów, kampanie z deadline w 7 dni, cooldowny z datą końca, liczbę otwartych kart oraz kandydatów `new` starszych niż 48h.

### Decyzja o kandydacie

```
POST /api/candidates/{candidate_id}/decide
Idempotency-Key: <klucz-decyzji>
```

Dozwolone akcje:

| Akcja | Wymagane pola / efekt |
|---|---|
| `promote` | `media_format`: `own_photo` albo `template_radar`; opcjonalnie `content_angle`, `recommended_format`, `graphic_hook`; atomowo tworzy kartę + post i zwraca `card_id`/`post_id` |
| `promote_as_threads_only` | jak promote, ale wymusza `media_format=threads_only`, `recommended_format=threads` i `publish_targets=["threads"]` |
| `reject` | strukturalny `rejection_reason`: `no_media`, `too_thin_evidence`, `off_brand`, `stale`, `duplicate`, `cooldown`, `no_personal_angle` |
| `defer` | przyszły `defer_until`; po terminie kandydat wraca do `new` |
| `needs_evidence` | `evidence_request`; opcjonalnie `evidence_owner` (`system`/`operator`/`agent`) i `evidence_due_at` (domyślnie +48h) |
| `merge` | `target_candidate_id`; dowody źródła są doklejane do celu, a źródło dostaje `reject/duplicate` |

Twarda reguła redakcyjna przy promote: nie wolno wybrać tematu `external`, jeżeli ostatni opublikowany post też był `external`.

### Masowe czyszczenie kolejki

```
POST /api/candidates/batch-decide
Idempotency-Key: <klucz-batch>
{
  "candidate_ids": ["..."],
  "decision": {"action": "reject", "rejection_reason": "off_brand"}
}
```

Batch obsługuje wyłącznie `reject`, `defer` i `needs_evidence` — nigdy promote/merge. Wynik jest per kandydat (`ok`/`error`), więc częściowe błędy nie wycofują poprawnych decyzji.

## 5. Przepływ end-to-end: jedna karta od pomysłu do handoffu

Preferowany start dla tematów z discovery: `promote`/`promote_as_threads_only` w candidate inbox. Ręczne tworzenie karty poniżej pozostaje dostępne dla pomysłów spoza radaru.

1. **Utwórz kartę roboczą**
   ```
   POST /api/kanban
   {"title": "...", "status": "ideas", "board_game_id": <id|null>, "draft_notes": "...", "is_test": true}
   ```
   Ustawiaj `is_test: true` dla każdej karty testowej — testowe karty **nigdy** nie publikują na żywo (serwerowy hard-gate). Odpowiedź zawiera `id` karty i zagnieżdżony `post` z `post.id`.

2. **Media** (opcjonalnie)
   ```
   POST /api/photo/upload          # multipart, pole `file`
   POST /api/photo/process-final   # pipeline 4K
   # lub: POST /api/render/spotlight
   # dla kart media_format=template_radar: POST /api/render/radar
   ```

3. **Copy** (konsumuje kwotę LLM)
   ```
   POST /api/copy/hooks            # warianty haka
   POST /api/copy/compose          # pełny opis IG + wariant Threads
   ```

4. **Zapis treści na poście**
   ```
   PUT /api/posts/{post_id}
   {"caption": "...", "threads_caption": "...", "first_comment": "...",
    "media_paths": [...], "operator_note": "...", "handoff_state": "ready_for_review"}
   ```

5. **Przesuń kartę w strefie roboczej**
   ```
   POST /api/kanban/{card_id}/move
   {"status": "studio", "column_order": 0}
   ```

6. **Weryfikacja przed handoffem**
   ```
   GET  /api/posts/{post_id}/preflight   # walidacja mediów/formatów
   POST /api/posts/{post_id}/dry-run     # symulacja publikacji (bez sieci)
   GET  /api/posts/{post_id}/audit-log   # pełna historia zmian
   ```

7. **Handoff do operatora** — przez `PUT /api/posts/{post_id}` z jednym ze stanów:
   - `ready_for_review` — gotowe do przeglądu operatora
   - `blocked_needs_decision` — zablokowane, potrzebna decyzja (+ `operator_note` z pytaniem)
   - `propose_discard` — propozycja odrzucenia (+ `operator_note` z uzasadnieniem)
   - `in_progress` — praca trwa (stan początkowy/domyslny)

## 6. Zasady współpracy

- **Nie publikujemy, nie zatwierdzamy, nie planujemy** — to wyłączna domena operatora. System odrzuci takie żądania (`403`).
- Edycja opisu automatycznie cofa ewentualne zatwierdzenie posta (`is_approved=false`) — serwer pilnuje spójności.
- Każda mutacja jest auditowana z rolą aktora; operator widzi pełny diff w UI.
- `dry-run` nie wykonuje żadnych zewnętrznych wywołań sieciowych — można go powtarzać bez ryzyka.
- Przy konflikcie stanów (np. karta przesunięta przez operatora poza strefę w międzyczasie) API odpowiada `403`/`409` zamiast cicho nadpisywać.

## 7. Kody błędów istotne dla agenta

| Kod | Znaczenie |
|---|---|
| `401` | brak/niepoprawny token albo wygasła sesja |
| `403` | operacja poza strefą uprawnień roli agent |
| `404` | karta/post nie istnieje |
| `409` | konflikt stanu (np. opublikowana karta read-only, Idempotency-Key z innym payloadem) |
| `429` | przekroczono kwotę godzinną LLM/upload |
