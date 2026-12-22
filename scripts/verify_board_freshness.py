"""Cross-session Pipeline board freshness acceptance check (Plan 057).

Spawns an isolated uvicorn server with a throwaway database, moves a card via
a second REST session, and verifies tab-entry plus visible polling refreshes in
an already-open browser without a page reload.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from playwright.async_api import async_playwright

OPERATOR_TOKEN = "operator-test-token"
AGENT_TOKEN = "agent-test-token-0123456789abcdef"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for_server(base_url: str, timeout_s: float = 30.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            resp = httpx.get(f"{base_url}/api/kanban", timeout=1.0)
            if resp.status_code in (200, 401):
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"Server at {base_url} did not become ready within {timeout_s}s")


def operator_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {OPERATOR_TOKEN}"}


def seed_card(base_url: str) -> str:
    resp = httpx.post(
        f"{base_url}/api/kanban",
        json={
            "title": "Freshness Cross-Session Card",
            "status": "ideas",
            "draft_notes": "Cross-session freshness verification.",
        },
        headers=operator_headers(),
        timeout=5.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to seed card: HTTP {resp.status_code}: {resp.text[:200]}")
    return str(resp.json()["id"])


def move_card(base_url: str, card_id: str, status: str) -> None:
    resp = httpx.post(
        f"{base_url}/api/kanban/{card_id}/move",
        json={"status": status, "column_order": 0},
        headers=operator_headers(),
        timeout=5.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Move to {status} failed: HTTP {resp.status_code}: {resp.text[:200]}")


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_fresh_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_fresh_exp_")
    test_db = Path(tmp_db_dir) / "freshness_publisher.db"

    env = {
        **os.environ,
        "PUBLISHER_DB": str(test_db),
        "PUBLISHER_EXPORT_DIR": tmp_export_dir,
        "PUBLISHER_DISABLE_DOTENV": "1",
        "RADAR_AUTOPOPULATE_ENABLED": "0",
        "LLM_PROVIDER_CHAIN": "ollama",
        "OLLAMA_BASE_URL": "http://127.0.0.1:9",
        "REQUIRE_AUTH_LOCAL": "1",
        "OPERATOR_API_TOKEN": OPERATOR_TOKEN,
        "AGENT_API_TOKEN": AGENT_TOKEN,
    }

    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        wait_for_server(base_url)
        card_id = seed_card(base_url)

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                context = await browser.new_context(viewport={"width": 1280, "height": 800})
                page = await context.new_page()
                await login(page, "agent", AGENT_TOKEN, base_url)

                card_in_ideas = page.locator(f"#kanban-col-ideas [data-card-id='{card_id}']")
                await card_in_ideas.wait_for(state="visible", timeout=8000)

                freshness = page.locator('[data-testid="board-freshness"]')
                await freshness.wait_for(state="visible", timeout=5000)
                initial_freshness = (await freshness.inner_text()).strip()
                if not re.search(r"Dane z \d{2}:\d{2}:\d{2}", initial_freshness):
                    raise AssertionError(f"Unexpected freshness label: {initial_freshness!r}")

                await page.evaluate("() => { window.__freshnessNoReload = true; }")

                # A different REST session moves the card. Leaving and re-entering
                # Pipeline must silently refresh the already-open board.
                move_card(base_url, card_id, "preparing")
                await page.locator("#tab-shelf").click()
                await page.wait_for_selector("#tabpanel-shelf", timeout=5000)
                await page.locator("#tab-kanban").click()
                card_in_preparing = page.locator(f"#kanban-col-preparing [data-card-id='{card_id}']")
                await card_in_preparing.wait_for(state="visible", timeout=8000)
                if not await page.evaluate("() => window.__freshnessNoReload === true"):
                    raise AssertionError("Browser page reloaded during tab-entry refresh")

                before_poll_text = (await freshness.inner_text()).strip()

                # A second cross-session move must arrive through the visible 15 s
                # polling loop without tab switching or a reload.
                move_card(base_url, card_id, "studio")
                card_in_studio = page.locator(f"#kanban-col-studio [data-card-id='{card_id}']")
                await card_in_studio.wait_for(state="visible", timeout=25000)
                if not await page.evaluate("() => window.__freshnessNoReload === true"):
                    raise AssertionError("Browser page reloaded during polling refresh")

                await freshness.wait_for(state="visible", timeout=5000)
                after_poll_text = (await freshness.inner_text()).strip()
                if not re.search(r"Dane z \d{2}:\d{2}:\d{2}", after_poll_text):
                    raise AssertionError(f"Freshness label missing after poll: {after_poll_text!r}")
                if await freshness.count() != 1:
                    raise AssertionError("Freshness DOM node did not remain present after poll update")
                if before_poll_text == after_poll_text:
                    # A same-second transition is harmless; the node and fresh card
                    # position are the behavioral assertions. Keep this non-flaky.
                    print("[info] freshness text second did not change; DOM/card update already verified")

                await context.close()
            finally:
                await browser.close()

        print("BOARD FRESHNESS CHECKS PASSED")
        return 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        shutil.rmtree(tmp_db_dir, ignore_errors=True)
        shutil.rmtree(tmp_export_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_check()))
