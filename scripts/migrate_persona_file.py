"""One-time operator script (Plan 029): import data/persona.json as persona_versions v1.

Run from the repo root with the project interpreter:

    .venv\\Scripts\\python.exe scripts\\migrate_persona_file.py

Idempotent: exits 0 with "already present" once any persona version exists.
The file content is stored verbatim (no validation) as source_type='import'.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.db import create_persona_version, init_db, persona_version_count  # noqa: E402
from services.persona import PERSONA_PATH, load_legacy_persona_file  # noqa: E402


def main() -> int:
    init_db()
    if persona_version_count() > 0:
        print("persona_versions already populated — nothing to import")
        return 0
    profile = load_legacy_persona_file(PERSONA_PATH)
    if not profile:
        print(f"no readable persona file at {PERSONA_PATH}")
        return 1
    version = create_persona_version(
        profile,
        source_type="import",
        created_by="admin",
        status="active",
    )
    print(f"imported persona v{version.version_no} (sha256 {version.sha256[:12]})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
