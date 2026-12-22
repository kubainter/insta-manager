"""Browser acceptance for the agent read-only publisher handles panel (Plan 056).

Spawns an isolated uvicorn instance on a free loopback port with a throwaway
SQLite DB and export dir, seeds publisher fixtures exclusively through the
admin REST API (never the production DB), then verifies with Playwright:

- agent login lands on a Shelf panel with verified handles only,
- the seeded Awaken Realms handle is @awakenrealmspolska,
- unverified mappings are invisible to the agent,
- no mutation controls render for the agent role,
- the local filter narrows the list,
- distinct IG/Threads handles get explicit platform labels,
- the operator still sees the admin add form.

Prints exactly `AGENT PUBLISHER UI CHECKS PASSED` on success.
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

# Dummy fixed test tokens — never real credentials.
OPERATOR_TOKEN = "op_test_token_plan056"
AGENT_TOKEN = "ag_test_" + "a" * 40

ADMIN_HEADERS = {
    "Authorization": f"Bearer {OPERATOR_TOKEN}",
    "X-Insta-Manager-Client": "local-ui",
}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for_server(base_url: str, timeout_s: float = 40.0) -> None:
    """HTTP 401 from /api/kanban proves the authenticated server is up."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            resp = httpx.get(f"{base_url}/api/kanban", timeout=1.0)
            if resp.status_code == 401:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"Server at {base_url} did not become ready within {timeout_s}s")


def seed_publisher_fixtures(base_url: str) -> None:
    """Fixture guard via admin REST — no direct DB access."""
    deadline = time.time() + 30.0
    pubs = []
    while time.time() < deadline:
        resp = httpx.get(f"{base_url}/api/publishers", headers=ADMIN_HEADERS, timeout=5.0)
        if resp.status_code == 200:
            pubs = resp.json()["publishers"]
            break
        time.sleep(0.5)
    else:
        raise RuntimeError("admin GET /api/publishers never succeeded")

    awaken = next((p for p in pubs if p["bgg_publisher_name"] == "Awaken Realms"), None)
    if awaken is None:
        resp = httpx.post(
            f"{base_url}/api/publishers",
            json={
                "bgg_publisher_name": "Awaken Realms",
                "ig_handle": "@awakenrealmspolska",
                "is_verified": True,
                "notes": "Fixture guard",
            },
            headers=ADMIN_HEADERS,
            timeout=5.0,
        )
        assert resp.status_code == 200, resp.text
    elif awaken["ig_handle"] != "@awakenrealmspolska" or not awaken["is_verified"]:
        resp = httpx.put(
            f"{base_url}/api/publishers/{awaken['id']}",
            json={"ig_handle": "@awakenrealmspolska", "is_verified": True},
            headers=ADMIN_HEADERS,
            timeout=5.0,
        )
        assert resp.status_code == 200, resp.text

    fixtures = [
        {
            "bgg_publisher_name": "Unverified Example",
            "ig_handle": "@unverifiedguess",
            "is_verified": False,
            "notes": "Fixture: unverified guess must stay hidden from agents",
        },
        {
            "bgg_publisher_name": "Split Handle Fixture",
            "ig_handle": "@splitig",
            "threads_handle": "@splitthreads",
            "is_verified": True,
            "notes": "Fixture: distinct platform handles",
        },
    ]
    for fixture in fixtures:
        resp = httpx.post(
            f"{base_url}/api/publishers",
            json=fixture,
            headers=ADMIN_HEADERS,
            timeout=5.0,
        )
        assert resp.status_code == 200, f"{fixture['bgg_publisher_name']}: {resp.text}"


async def run_checks() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_agentpub_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_agentpub_exp_")
    test_db = Path(tmp_db_dir) / "agent_publishers_publisher.db"

    env = {
        **os.environ,
        "PUBLISHER_DB": str(test_db),
        "PUBLISHER_EXPORT_DIR": tmp_export_dir,
        "RADAR_AUTOPOPULATE_ENABLED": "0",
        "PUBLISHER_DISABLE_DOTENV": "1",
        "REQUIRE_AUTH_LOCAL": "1",
        "OPERATOR_API_TOKEN": OPERATOR_TOKEN,
        "AGENT_API_TOKEN": AGENT_TOKEN,
    }

    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    failures: list[str] = []
    try:
        wait_for_server(base_url)
        seed_publisher_fixtures(base_url)

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                # ---- Agent context ----
                context = await browser.new_context(viewport={"width": 1280, "height": 900})
                page = await context.new_page()
                page.on("pageerror", lambda exc: print(f"[pageerror] {exc}", file=sys.stderr))
                await page.goto(f"{base_url}/", wait_until="networkidle")

                await page.fill("[data-testid='login-username-input']", "agent")
                await page.fill("[data-testid='login-token-input']", AGENT_TOKEN)
                await page.click("[data-testid='login-submit-btn']")
                await page.wait_for_selector("[data-app-ready='true']", timeout=15000)

                # Navigate to the Shelf tab
                await page.evaluate("window.location.hash = '#/shelf'")
                await page.wait_for_selector("[data-testid='publishers-card']", timeout=8000)
                await page.wait_for_timeout(400)

                card = page.locator("[data-testid='publishers-card']")
                card_text = (await card.inner_text()).replace("\u200b", "")

                # 1. Seeded verified handle visible
                if "@awakenrealmspolska" not in card_text:
                    failures.append("agent: @awakenrealmspolska not visible in publishers card")

                # 2. Unverified mapping invisible
                if "@unverifiedguess" in card_text or "Unverified Example" in card_text:
                    failures.append("agent: unverified publisher row leaked into agent view")

                # 3. No mutation controls rendered for the agent
                mutation_labels = ["+ Dodaj", "Zatwierdź", "Zapisz"]
                for label in mutation_labels:
                    if label in card_text:
                        failures.append(f"agent: mutation control text {label!r} rendered")
                btn_count = await card.locator("button").count()
                if btn_count != 0:
                    failures.append(f"agent: {btn_count} <button> elements rendered inside publishers card")
                edit_icons = await card.locator("[aria-label='Edytuj wydawcę'], [aria-label='Usuń wydawcę']").count()
                if edit_icons != 0:
                    failures.append("agent: edit/delete aria-labelled controls rendered")
                add_inputs = await card.locator("[aria-label='Nazwa BGG wydawcy']").count()
                if add_inputs != 0:
                    failures.append("agent: add-publisher form inputs rendered")

                # 4. Filter narrows to the canonical Awaken row
                await page.fill("[data-testid='publisher-filter']", "awaken")
                await page.wait_for_timeout(300)
                filtered_text = await card.inner_text()
                if "Awaken Realms" not in filtered_text or "@awakenrealmspolska" not in filtered_text:
                    failures.append("agent: filter 'awaken' did not keep the canonical Awaken Realms row visible")
                if "Split Handle Fixture" in filtered_text:
                    failures.append("agent: filter 'awaken' failed to hide unrelated rows")

                # 5. Distinct handles get explicit IG/Threads labels
                await page.fill("[data-testid='publisher-filter']", "split")
                await page.wait_for_timeout(300)
                split_text = await card.inner_text()
                if "IG" not in split_text or "Threads" not in split_text:
                    failures.append("agent: distinct-handle row missing explicit IG/Threads labels")
                if "@splitig" not in split_text or "@splitthreads" not in split_text:
                    failures.append("agent: distinct-handle row missing one of the platform handles")

                # 5b. Empty state appears for a filter matching nothing
                await page.fill("[data-testid='publisher-filter']", "zz-no-such-publisher")
                await page.wait_for_timeout(300)
                empty_state = page.locator("[data-testid='publishers-empty-state']")
                if await empty_state.count() < 1 or not await empty_state.first.is_visible():
                    failures.append("agent: empty state not visible for unmatched filter")
                elif "zgłoś brak operatorowi" not in await empty_state.first.inner_text():
                    failures.append("agent: empty state missing agent guidance copy")
                await page.fill("[data-testid='publisher-filter']", "")
                await page.wait_for_timeout(300)

                await context.close()

                # ---- Operator context: admin form still visible ----
                op_context = await browser.new_context(viewport={"width": 1280, "height": 900})
                op_page = await op_context.new_page()
                await op_page.goto(f"{base_url}/", wait_until="networkidle")
                await op_page.fill("[data-testid='login-username-input']", "operator")
                await op_page.fill("[data-testid='login-token-input']", OPERATOR_TOKEN)
                await op_page.click("[data-testid='login-submit-btn']")
                await op_page.wait_for_selector("[data-app-ready='true']", timeout=15000)
                await op_page.evaluate("window.location.hash = '#/shelf'")
                await op_page.wait_for_selector("[data-testid='publishers-card']", timeout=8000)
                await op_page.wait_for_timeout(400)
                op_add = await op_page.locator("[data-testid='publishers-card'] [aria-label='Nazwa BGG wydawcy']").count()
                if op_add < 1:
                    failures.append("operator: admin add-publisher form not visible")
                op_threads_input = await op_page.locator(
                    "[data-testid='publishers-card'] [aria-label='Handle Threads (opcjonalnie)']"
                ).count()
                if op_threads_input < 1:
                    failures.append("operator: optional Threads handle input not visible in add form")
                await op_context.close()
            finally:
                await browser.close()
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        shutil.rmtree(tmp_db_dir, ignore_errors=True)
        shutil.rmtree(tmp_export_dir, ignore_errors=True)

    if failures:
        for failure in failures:
            print(f"[FAIL] {failure}")
        return 1
    print("AGENT PUBLISHER UI CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_checks()))
