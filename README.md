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

## Tests

```powershell
.venv\Scripts\pytest.exe tests -v
```

## Production Deployment

See [deploy/README.md](deploy/README.md) for the Linux VPS deployment runbook, encrypted backups, and credential vault setup.
