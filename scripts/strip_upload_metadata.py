# -*- coding: utf-8 -*-
"""
One-off scrubber: strip EXIF/GPS/XMP/IPTC metadata from images already
sitting in assets/uploads (uploaded before the ingest strip shipped).

Usage:
    .venv\\Scripts\\python.exe scripts\\strip_upload_metadata.py [--dry-run] [--dir assets/uploads]

Prints `stripped=N clean=N failed=N`; exit 0. Never touches non-image
files (.json sidecars, videos) — and never deletes anything.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Allow running from repo root without installing.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.media_metadata import strip_image_metadata  # noqa: E402

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def main() -> int:
    parser = argparse.ArgumentParser(description="Strip EXIF/GPS metadata from uploaded images.")
    parser.add_argument("--dry-run", action="store_true", help="report only, do not write")
    parser.add_argument("--dir", default="assets/uploads", help="uploads directory (non-recursive)")
    parser.add_argument("--recursive", action="store_true", help="also scan subdirectories")
    args = parser.parse_args()

    root = Path(args.dir)
    if not root.is_dir():
        print(f"error: directory not found: {root}")
        return 1

    files = sorted(
        p for p in (root.rglob("*") if args.recursive else root.glob("*"))
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS
    )

    stripped = clean = failed = 0
    for path in files:
        try:
            if args.dry_run:
                # Probe: strip in memory to see whether anything would change.
                from core.media_metadata import strip_image_metadata_bytes
                _, changed = strip_image_metadata_bytes(path.read_bytes())
                if changed:
                    stripped += 1
                    print(f"would strip: {path.name}")
                else:
                    clean += 1
            else:
                if strip_image_metadata(path):
                    stripped += 1
                    print(f"stripped: {path.name}")
                else:
                    clean += 1
        except Exception as e:  # noqa: BLE001 — keep scrubbing the rest
            failed += 1
            print(f"failed: {path.name}: {e}")

    suffix = " (dry-run)" if args.dry_run else ""
    print(f"stripped={stripped} clean={clean} failed={failed}{suffix}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
