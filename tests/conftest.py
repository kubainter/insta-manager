# Test isolation: the copywriter provider chain must stay deterministic —
# .env may carry real keys for production use; unit tests must not resolve
# real providers. Individual tests opt in via monkeypatch.
import os
import tempfile
from pathlib import Path

os.environ["PUBLISHER_DISABLE_DOTENV"] = "1"
# Provider chain order must stay deterministic regardless of the operator env.
os.environ.pop("LLM_PROVIDER_CHAIN", None)

# Test-only fixed vault key: prevents vault code from creating data/vault.key
# in the repository and makes ciphertext deterministicly readable inside tests.
os.environ["SOCIAL_VAULT_KEY"] = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="

# Social OAuth material must never enter assertions, logs or the shared test DB
# from the operator environment/.env. Individual tests opt in with fake values.
# Historical negative-fixture sentinel: the removed legacy Instagram env key is
# intentionally scrubbed here and referenced indirectly in regression tests.
# Keep this as the only exact literal so stale-reference scans stay meaningful.
LEGACY_INSTAGRAM_TOKEN_ENV = "META_ACCESS_TOKEN"
_SOCIAL_ENV_KEYS = (
    "META_UNIFIED_ACCESS_TOKEN",
    LEGACY_INSTAGRAM_TOKEN_ENV,
    "INSTAGRAM_BUSINESS_ACCOUNT_ID",
    "FB_PAGE_ACCESS_TOKEN",
    "FB_PAGE_ID",
    "THREADS_ACCESS_TOKEN",
    "THREADS_USER_ID",
)
for _key in _SOCIAL_ENV_KEYS:
    os.environ.pop(_key, None)

# Never let the scheduler's background radar populate run during tests —
# it would hit real network sources (BGG/RSS/Gamefound/LLM).
os.environ["RADAR_AUTOPOPULATE_ENABLED"] = "0"

# Never let a real BoteX Cloud gateway leak into unit tests — provider
# resolution must stay offline/deterministic (tests opt in via monkeypatch).
os.environ.pop("BOTEX_CLOUD_URL", None)
os.environ.pop("BOTEX_CLOUD_TOKEN", None)

# Point the app at a throwaway database BEFORE any test module imports `main`
# (conftest is imported first). API tests using TestClient would otherwise
# write straight into the production publisher.db.
_TEST_DB = Path(tempfile.mkdtemp(prefix="insta_test_")) / "test_publisher.db"
os.environ["PUBLISHER_DB"] = str(_TEST_DB)

# Same for the shelf CSV — the upload endpoint persists it to SHELF_CSV_PATH
# and tests must not overwrite the real data/bgg_collection.csv.
os.environ["SHELF_CSV_PATH"] = str(
    Path(tempfile.mkdtemp(prefix="insta_test_shelf_")) / "bgg_collection.csv"
)

# Export endpoint writes real files — keep test packages out of ./exports.
os.environ["PUBLISHER_EXPORT_DIR"] = tempfile.mkdtemp(prefix="insta_test_exports_")

# Seed a minimal shelf — some API tests assert the collection is non-empty
# and radar hotness matching needs at least one shelf game.
from core.db import init_db, upsert_board_game  # noqa: E402
from core.models import BoardGame  # noqa: E402

init_db(_TEST_DB)
upsert_board_game(
    BoardGame(id="167791", name="Terraformacja Marsa", rating_avg=8.4, year_published=2016),
    db_path=_TEST_DB,
)
upsert_board_game(
    BoardGame(id="174430", name="Gloomhaven", rating_avg=8.7, year_published=2017),
    db_path=_TEST_DB,
)


def _scrub_social_state() -> None:
    for key in _SOCIAL_ENV_KEYS:
        os.environ.pop(key, None)
    # TokenManager resolves against the app-level throwaway DB, not the
    # per-test temp_db fixture. Clear rows so a bootstrap in one test cannot
    # become authoritative state for the next test.
    from core.db import db_session

    with db_session(_TEST_DB) as conn:
        conn.execute("DELETE FROM social_accounts")


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def isolate_social_vault():
    _scrub_social_state()
    yield
    _scrub_social_state()
