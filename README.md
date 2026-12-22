# Insta Manager

Personal social media publishing workbench (Instagram, Facebook Page, Threads) with a Kanban workflow, BGG game-truth enrichment, persona-aware copywriting, and human-in-the-loop approval gates.

## Stack

- **Backend:** Python 3.12, FastAPI (`main.py`), SQLite (`core/db.py`, WAL mode), Pydantic v2 (`core/models.py`)
- **Frontend:** Buildless Vue 3 (ESM) in `frontend/` + static Tailwind CSS (`frontend/dist/app.css`)
- **Integrations:** Meta Graph API (Unified Login), Threads API, BGG XMLAPI2 / geekdo JSON, configurable LLM provider chain

## Quick Start (Local)

1. Create and activate a virtual environment, then install dependencies:
   ```powershell
   python -m venv .venv
   .venv\Scripts\pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and fill in any API keys you have (all core features have offline fallbacks):
   ```powershell
   Copy-Item .env.example .env
   ```
3. Run the app on `http://127.0.0.1:8000`:
   ```powershell
   .venv\Scripts\python.exe run.py
   ```
   For public exposure via Cloudflare Tunnel, see `run_public_cf.py`.

## Tests & CI

```powershell
.venv\Scripts\pytest.exe tests -v
node --check frontend\js\app.js
npm run build:css
```

GitHub Actions (`.github/workflows/ci.yml`) runs both backend (`py_compile` + `pytest`) and frontend (`node --check` + `npm run build:css`) checks on every push and pull request to `main`.

## Assistant Collaboration & Guardrails

- **Two-role access (`admin` / `agent`)**: `services/auth.py` restricts `role="agent"` to working drafts (`ideas`, `preparing`, `studio`) with hourly LLM (`AGENT_LLM_HOURLY_LIMIT`, default `30`) and upload (`AGENT_UPLOAD_HOURLY_LIMIT`, default `40`) quotas. Approve, publish, schedule, delete, and settings routes are admin-only.
- **Media preflight & dry-run**: `core/media_validator.py` enforces path containment, binary upload checks (rejecting `.svg`/`.html`), and Instagram aspect-ratio rules (`4:5`–`1.91:1`) via `GET /api/posts/{id}/preflight` and `POST /api/posts/{id}/dry-run` (`is_test` cards can never publish live).
- **Audit log & revert**: `GET /api/posts/{id}/audit-log` tracks draft changes and handoff notes; admins can roll back any revision via `POST /api/posts/{id}/revert/{event_id}`.

## Production Deployment

See [deploy/README.md](deploy/README.md) for public-safe deployment expectations. Operator-specific infrastructure and recovery runbooks are intentionally kept outside the public repository.