"""
Public runner — launches the app behind an ngrok tunnel.

What it does:
  1. Starts `ngrok http <APP_PORT>` (optionally --domain=<NGROK_DOMAIN>).
  2. Reads the assigned public https URL from ngrok's local agent API (:4040).
  3. Sets MEDIA_PUBLIC_BASE_URL so MetaPublisher mints one-shot media URLs
     under the tunnel origin.
  4. Starts uvicorn bound to 127.0.0.1 — the tunnel is the only way in.

Usage:
    .venv\\Scripts\\python.exe run_public.py
Env:
    APP_PORT=8000         app port (ngrok forwards here)
    NGROK_DOMAIN=         optional reserved domain (paid ngrok accounts)
    PUBLIC_MEDIA_ONLY=1   (default) — only /media/* is reachable via the tunnel
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.request

# On Windows, SelectorEventLoop does not support subprocess pipes —
# ProactorEventLoop is required for MCP stdio agents (Agy / BoteX).
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

NGROK_API = "http://127.0.0.1:4040/api/tunnels"
APP_PORT = int(os.getenv("APP_PORT", "8000"))


def wait_for_public_url(timeout_s: float = 30.0) -> str:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(NGROK_API, timeout=2) as resp:
                data = json.load(resp)
            for tunnel in data.get("tunnels", []):
                url = tunnel.get("public_url", "")
                if url.startswith("https://"):
                    return url
        except Exception:
            pass
        time.sleep(0.5)
    return ""


def main() -> int:
    ngrok_bin = os.getenv("NGROK_BIN", "ngrok")
    cmd = [ngrok_bin, "http", str(APP_PORT)]
    domain = os.getenv("NGROK_DOMAIN", "").strip()
    if domain:
        cmd += ["--domain", domain]

    print(f"[run_public] starting: {' '.join(cmd)}")
    try:
        ngrok = subprocess.Popen(cmd)
    except FileNotFoundError:
        print(f"[run_public] ERROR: '{ngrok_bin}' not found. "
              "Install ngrok or set NGROK_BIN to the binary path.")
        return 1
    try:
        url = wait_for_public_url()
        if not url:
            print("[run_public] ERROR: no https tunnel URL from ngrok agent API. "
                  "Is ngrok installed and authed (ngrok config add-authtoken)?")
            return 1
        print(f"[run_public] public URL: {url}")
        print("[run_public] MEDIA_PUBLIC_BASE_URL wired automatically.")
        print("[run_public] NOTE: only /media/* is public (PUBLIC_MEDIA_ONLY=1). "
              "Admin UI stays on http://localhost:%d" % APP_PORT)

        os.environ["MEDIA_PUBLIC_BASE_URL"] = url
        os.environ.setdefault("PUBLIC_MEDIA_ONLY", "1")
        import uvicorn
        uvicorn.run("main:app", host="127.0.0.1", port=APP_PORT, reload=False)
        return 0
    finally:
        ngrok.terminate()


if __name__ == "__main__":
    sys.exit(main())
