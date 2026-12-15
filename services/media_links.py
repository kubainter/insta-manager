"""
One-shot media links — the social-mcp pattern, pure FastAPI.

Meta Graph API pulls image_url/video_url from its own servers, so local files
must be publicly reachable. Instead of exposing whole static directories, the
backend mints a random, unguessable token URL per file:

    {MEDIA_PUBLIC_BASE_URL}/media/once/{token}

The token is valid for a short TTL and a bounded number of fetches (Meta may
HEAD + GET + retry), and is revoked as soon as publishing completes — so the
public surface per media file is seconds-to-minutes, not permanent.

The registry is process-local by design: a token's useful life is a single
publish operation (seconds). Tokens minted but never used expire via TTL.
"""
from __future__ import annotations

import os
import secrets
import time
from pathlib import Path
from typing import Dict, Iterable, Optional


def default_allowed_media_roots() -> tuple[Path, ...]:
    """Returns canonical media roots permitted for public one-shot serving."""
    exports_dir = os.getenv("PUBLISHER_EXPORT_DIR", "exports")
    return tuple(
        Path(p).resolve()
        for p in ("assets/uploads", "assets/covers", exports_dir)
    )


def is_path_within_roots(path: Path, roots: Iterable[Path]) -> bool:
    """Returns True if resolved `path` is strictly inside one of `roots`."""
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            root_resolved = root.resolve()
            resolved.relative_to(root_resolved)
            return True
        except (ValueError, OSError):
            continue
    return False


class MediaLinkRegistry:
    """In-memory registry of one-shot public media tokens."""

    def __init__(
        self,
        ttl_s: Optional[float] = None,
        max_uses: int = 8,
        allowed_roots: Optional[Iterable[Path]] = None,
    ):
        self._explicit_ttl_s = ttl_s
        self.max_uses = max_uses
        self._allowed_roots = tuple(Path(r) for r in allowed_roots) if allowed_roots is not None else None
        self._links: Dict[str, dict] = {}

    @property
    def ttl_s(self) -> float:
        if self._explicit_ttl_s is not None:
            return self._explicit_ttl_s
        if os.getenv("DEPLOYMENT_MODE", "local").strip().lower() == "public":
            return 600.0
        return 900.0

    def mint(self, path: Path) -> str:
        """Registers a local file and returns its one-shot 256-bit token."""
        self._gc()
        token = secrets.token_urlsafe(32)
        self._links[token] = {
            "path": str(Path(path)),
            "expires_at": time.monotonic() + self.ttl_s,
            "uses": 0,
        }
        return token

    def resolve(self, token: str, enforce_roots: Optional[bool] = None) -> Optional[Path]:
        """
        Returns the file path for a valid token (incrementing the use counter),
        or None when the token is unknown/expired/exhausted/outside allowed roots.
        """
        link = self._links.get(token)
        if link is None:
            return None
        if time.monotonic() > link["expires_at"] or link["uses"] >= self.max_uses:
            self._links.pop(token, None)
            return None

        target = Path(link["path"])
        should_enforce = (
            enforce_roots
            if enforce_roots is not None
            else (
                self._allowed_roots is not None
                or os.getenv("DEPLOYMENT_MODE", "local").strip().lower() == "public"
            )
        )
        if should_enforce:
            roots = self._allowed_roots if self._allowed_roots is not None else default_allowed_media_roots()
            if not is_path_within_roots(target, roots):
                self._links.pop(token, None)
                return None

        link["uses"] += 1
        return target

    def revoke(self, token: str) -> None:
        self._links.pop(token, None)

    def _gc(self) -> None:
        now = time.monotonic()
        dead = [t for t, l in self._links.items() if now > l["expires_at"]]
        for t in dead:
            self._links.pop(t, None)


# Shared singleton used by MetaPublisher (minting) and the /media/once endpoint.
media_links = MediaLinkRegistry()
