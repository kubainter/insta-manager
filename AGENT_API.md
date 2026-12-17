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

## 3. Idempotency-Key (tworzenie kart)

`POST /api/kanban` i `POST /api/kanban/{card_id}/duplicate` akceptują opcjonalny nagłówek:

```
Idempotency-Key: <unikalny-klucz-max-128-znakow>
```

Semantyka:

- **Retry z tym samym kluczem i identycznym payloadem** → `200` z nagłówkiem `X-Idempotent-Replay: true` i ciałem oryginalnej odpowiedzi. Karta **nie** jest tworzona ponownie.
- **Ten sam klucz z innym payloadem** → `409 Conflict`.
- Brak nagłówka → zachowanie bez zmian (każdy POST tworzy nową kartę).
- Klucze trzymane w pamięci procesu: TTL 15 min, max 512 wpisów (FIFO eviction). Po restarcie backendu klucze wygasają — bezpieczny retry wymaga nowego klucza dopiero po potwierdzeniu, że pierwsza próba nie powiodła się.

Zalecenie: generuj klucz per intencja (np. `uuid4` na kartę), nie per request HTTP retry.

## 4. Przepływ end-to-end: jedna karta od pomysłu do handoffu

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

## 5. Zasady współpracy

- **Nie publikujemy, nie zatwierdzamy, nie planujemy** — to wyłączna domena operatora. System odrzuci takie żądania (`403`).
- Edycja opisu automatycznie cofa ewentualne zatwierdzenie posta (`is_approved=false`) — serwer pilnuje spójności.
- Każda mutacja jest auditowana z rolą aktora; operator widzi pełny diff w UI.
- `dry-run` nie wykonuje żadnych zewnętrznych wywołań sieciowych — można go powtarzać bez ryzyka.
- Przy konflikcie stanów (np. karta przesunięta przez operatora poza strefę w międzyczasie) API odpowiada `403`/`409` zamiast cicho nadpisywać.

## 6. Kody błędów istotne dla agenta

| Kod | Znaczenie |
|---|---|
| `401` | brak/niepoprawny token albo wygasła sesja |
| `403` | operacja poza strefą uprawnień roli agent |
| `404` | karta/post nie istnieje |
| `409` | konflikt stanu (np. opublikowana karta read-only, Idempotency-Key z innym payloadem) |
| `429` | przekroczono kwotę godzinną LLM/upload |
