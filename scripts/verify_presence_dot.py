"""Two-session collaborator presence-dot acceptance check (Plan 058).

Uses two isolated Playwright browser contexts against a throwaway uvicorn+DB
instance to prove that presence is cross-session, non-self, ephemeral, and
strictly advisory.
"""

from __future__ import annotations

import asyncio
import os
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


def seed_card(base_url: str) -> str:
    resp = httpx.post(
        f"{base_url}/api/kanban",
        json={
            "title": "Presence Dot Verification Card",
            "status": "ideas",
            "draft_notes": "Presence verification card.",
        },
        headers={"Authorization": f"Bearer {OPERATOR_TOKEN}"},
        timeout=5.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to seed card: HTTP {resp.status_code}: {resp.text[:200]}")
    return str(resp.json()["id"])


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


async def open_card_and_return_to_pipeline(page, card_id: str) -> None:
    card = page.locator(f"[data-card-id='{card_id}']")
    await card.locator('[data-testid="card-open-studio"]').click()
    await page.wait_for_selector("text=Aktywny projekt", timeout=5000)
    # Opening Studio is what establishes the working-card session; return to
    # Pipeline only for inspecting the card-level dot.
    await page.locator("#tab-kanban").click()
    await page.wait_for_selector(f"#kanban-col-ideas [data-card-id='{card_id}']", timeout=5000)
    # The active-card watcher heartbeat is asynchronous. Give it a short but
    # deterministic opportunity to land before the other session heartbeats.
    await page.wait_for_timeout(700)


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_presence_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_presence_exp_")
    test_db = Path(tmp_db_dir) / "presence_publisher.db"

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
                agent_context = await browser.new_context(viewport={"width": 1280, "height": 800})
                operator_context = await browser.new_context(viewport={"width": 1280, "height": 800})
                agent_page = await agent_context.new_page()
                operator_page = await operator_context.new_page()

                await login(agent_page, "agent", AGENT_TOKEN, base_url)
                await login(operator_page, "operator", OPERATOR_TOKEN, base_url)

                await open_card_and_return_to_pipeline(agent_page, card_id)

                agent_self_dot = agent_page.locator(f'[data-testid="card-presence-{card_id}"]')
                if await agent_self_dot.count() != 0:
                    raise AssertionError("Agent saw a presence dot before any other session joined")

                await open_card_and_return_to_pipeline(operator_page, card_id)

                operator_dot = operator_page.locator(f'[data-testid="card-presence-{card_id}"]')
                await operator_dot.wait_for(state="visible", timeout=8000)
                active_badge = operator_page.locator('[data-testid="active-card-presence"]')
                await active_badge.wait_for(state="visible", timeout=5000)
                badge_text = (await active_badge.inner_text()).strip()
                if "Asystent" not in badge_text:
                    raise AssertionError(f"Operator presence badge did not mention Asystent: {badge_text!r}")

                # Clearing the agent's active card publishes card_id=null. The
                # operator learns this on its next 15 s heartbeat; no lock or
                # editing state is involved.
                await agent_page.locator('button[title="Odłącz aktywny post (zamknij kontekst)"]').click()
                await operator_dot.wait_for(state="hidden", timeout=22000)
                if await operator_page.locator('[data-testid="active-card-presence"]').count() != 0:
                    raise AssertionError("Active-card presence badge remained after agent cleared the card")

                # Presence is advisory only: normal card movement still works.
                operator_card = operator_page.locator(f"[data-card-id='{card_id}']")
                await operator_card.locator('[data-testid="card-move-select"]').select_option("preparing")
                await operator_page.locator(f"#kanban-col-preparing [data-card-id='{card_id}']").wait_for(
                    state="visible",
                    timeout=8000,
                )

                await agent_context.close()
                await operator_context.close()
            finally:
                await browser.close()

        print("PRESENCE DOT CHECKS PASSED")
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
