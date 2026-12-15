"""
Public runner for Cloudflare Tunnel.

Supports two modes:
  - Quick Tunnel (temporary): cloudflared creates a random
    https://*.trycloudflare.com URL. No Cloudflare login or domain is needed.
  - Named Tunnel (stable): set CF_TUNNEL_HOSTNAME and run cloudflared
    separately with a configured named tunnel.

The public URL is assigned to MEDIA_PUBLIC_BASE_URL before uvicorn starts.
With PUBLIC_MEDIA_ONLY=1, only /media/* is reachable through the tunnel.
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

# On Windows, SelectorEventLoop does not support subprocess pipes —
# ProactorEventLoop is required for MCP stdio agents (Agy / BoteX).
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

APP_PORT = int(os.getenv("APP_PORT", "8000"))
CLOUDFLARED_BIN = os.getenv("CLOUDFLARED_BIN", "cloudflared")


def _read_quick_tunnel_url(proc: subprocess.Popen[str], timeout_s: float = 30.0) -> str:
    """Reads the first trycloudflare.com URL emitted by cloudflared."""
    deadline = time.time() + timeout_s
    pattern = re.compile(r"https://\S*trycloudflare\.com\S*", re.IGNORECASE)
    while time.time() < deadline:
        line = proc.stdout.readline() if proc.stdout else ""
        if line:
            print(f"[cloudflare] {line.rstrip()}")
            match = pattern.search(line)
            if match:
                parts = urlsplit(match.group(0))
                if parts.scheme == "https" and parts.netloc.endswith(".trycloudflare.com"):
                    return f"https://{parts.netloc}"
        elif proc.poll() is not None:
            break
        else:
            time.sleep(0.1)
    return ""


def _run_app(url: str, tunnel: subprocess.Popen[str] | None = None) -> int:
    os.environ["MEDIA_PUBLIC_BASE_URL"] = url
    os.environ.setdefault("PUBLIC_MEDIA_ONLY", "1")
    print(f"[run_public_cf] public URL: {url}")
    print("[run_public_cf] MEDIA_PUBLIC_BASE_URL wired automatically.")
    print(
        "[run_public_cf] NOTE: only /media/* is public (PUBLIC_MEDIA_ONLY=1). "
        f"Admin UI stays on http://localhost:{APP_PORT}"
    )
    try:
        import uvicorn

        uvicorn.run("main:app", host="127.0.0.1", port=APP_PORT, reload=False)
        return 0
    finally:
        if tunnel is not None and tunnel.poll() is None:
            tunnel.terminate()
            try:
                tunnel.wait(timeout=5)
            except subprocess.TimeoutExpired:
                tunnel.kill()


def run_quick_tunnel() -> int:
    command = [CLOUDFLARED_BIN, "tunnel", "--url", f"http://127.0.0.1:{APP_PORT}"]
    print(f"[run_public_cf] starting temporary tunnel: {' '.join(command)}")
    try:
        tunnel = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        print(
            f"[run_public_cf] ERROR: '{CLOUDFLARED_BIN}' not found. "
            "Install cloudflared or set CLOUDFLARED_BIN."
        )
        return 1

    url = _read_quick_tunnel_url(tunnel)
    if not url:
        print("[run_public_cf] ERROR: no Quick Tunnel URL received from cloudflared.")
        if tunnel.poll() is None:
            tunnel.terminate()
        return 1
    return _run_app(url, tunnel=tunnel)


def run_named_tunnel() -> int:
    hostname = os.getenv("CF_TUNNEL_HOSTNAME", "").strip()
    if not hostname:
        print(
            "[run_public_cf] ERROR: set CF_TUNNEL_HOSTNAME for named tunnel "
            "or use CF_QUICK_TUNNEL=1."
        )
        return 1
    print(
        "[run_public_cf] Start `cloudflared tunnel run <name>` in another "
        "terminal if it isn't already running."
    )
    return _run_app(f"https://{hostname}")


def main() -> int:
    if os.getenv("CF_QUICK_TUNNEL", "0").strip().lower() in ("1", "true", "yes", "on"):
        return run_quick_tunnel()
    return run_named_tunnel()


if __name__ == "__main__":
    raise SystemExit(main())
