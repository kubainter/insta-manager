"""Rejected lane UI acceptance check (Plan 070).

Isolated throwaway uvicorn + temp DB + Playwright:

- admin rejects a card from its expanded details (reason + note); the card
  leaves the active columns and appears in the rejected lane with the reason
  label and note;
- GET /api/kanban lists it under columns.archived (stored status 'archived');
- restore returns it to ideas and removes it from the lane;
- purge (confirm accepted) hard-deletes the card;
- agent can reject a draft via API but gets 403 on restore/purge/delete;
- at 390 px the mobile stage strip has the "Odrzucone" tab and selecting it
  shows the rejected lane instead of the active columns.

Prints exactly `REJECTED LANE UI CHECKS PASSED` on success.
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
MUTATING_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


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


def operator_headers() -> dict:
    return {"Authorization": f"Bearer {OPERATOR_TOKEN}", **MUTATING_HEADERS}


def agent_headers() -> dict:
    return {"Authorization": f"Bearer {AGENT_TOKEN}"}


def seed_card(base_url: str, title: str, client=None, headers=None) -> str:
    hdrs = operator_headers() if headers is None else headers
    requester = client or httpx
    resp = requester.post(
        f"{base_url}/api/kanban",
        json={"title": title, "status": "ideas", "draft_notes": "Notatki do karty testowej."},
        headers=hdrs,
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to seed card: HTTP {resp.status_code}: {resp.text[:200]}")
    return str(resp.json()["id"])


def board_columns(base_url: str) -> dict:
    resp = httpx.get(
        f"{base_url}/api/kanban", headers=operator_headers(), timeout=10.0
    )
    if resp.status_code != 200:
        raise RuntimeError(f"GET /api/kanban failed: HTTP {resp.status_code}: {resp.text[:200]}")
    return resp.json()["columns"]


def column_ids(base_url: str, column: str) -> list[str]:
    return [str(card["id"]) for card in board_columns(base_url).get(column, [])]


def reject_via_api(base_url: str, card_id: str, reason: str, note: str | None = None) -> None:
    resp = httpx.post(
        f"{base_url}/api/kanban/{card_id}/reject",
        json={"reason": reason, "note": note},
        headers=operator_headers(),
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"API reject failed: HTTP {resp.status_code}: {resp.text[:200]}")


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


async def wait_for_toast(page, text: str) -> None:
    toast = page.locator('div[role="status"][aria-live="polite"]', has_text=text).first
    await toast.wait_for(state="visible", timeout=8000)


async def active_project_bar_visible(page) -> bool:
    return await page.evaluate(
        """() => {
          const header = document.querySelector('header');
          const bar = header ? header.nextElementSibling : null;
          if (!bar) return false;
          if (!(bar.textContent || '').includes('Aktywny projekt')) return false;
          return bar.getBoundingClientRect().height > 0;
        }"""
    )


async def visible_kanban_columns(page) -> list[str]:
    return await page.evaluate(
        """() => Array.from(document.querySelectorAll('[id^="kanban-col-"]'))
            .filter((el) => {
              let node = el;
              while (node && node !== document.body) {
                if (window.getComputedStyle(node).display === 'none') return false;
                node = node.parentElement;
              }
              return true;
            })
            .map((el) => el.id)"""
    )


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_rejected_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_rejected_exp_")
    test_db = Path(tmp_db_dir) / "rejected_publisher.db"

    env = {
        **os.environ,
        "PUBLISHER_DB": str(test_db),
        "PUBLISHER_EXPORT_DIR": tmp_export_dir,
        "PUBLISHER_DISABLE_DOTENV": "1",
        "RADAR_AUTOPOPULATE_ENABLED": "0",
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
        card_a = seed_card(base_url, "Rejected lane UI card A")
        seed_card(base_url, "Rejected lane UI card B")

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                context = await browser.new_context(viewport={"width": 1280, "height": 900})
                page = await context.new_page()
                await login(page, "operator", OPERATOR_TOKEN, base_url)

                # 1. Activate card A, then reject it from the expanded details.
                card_a_locator = page.locator(f"#kanban-col-ideas [data-card-id='{card_a}']")
                await card_a_locator.wait_for(state="visible", timeout=8000)
                await card_a_locator.locator('[data-testid="card-open-studio"]').click()
                await page.wait_for_selector("#tabpanel-photo", timeout=10000)
                await page.click("#tab-kanban")
                await page.wait_for_selector("#tabpanel-kanban", timeout=10000)
                if not await active_project_bar_visible(page):
                    raise AssertionError("card A was not activated before rejection")

                card_a_locator = page.locator(f"#kanban-col-ideas [data-card-id='{card_a}']")
                await card_a_locator.locator('[data-testid="card-toggle-details"]').click()
                details = page.locator(f"#card-details-{card_a}")
                await details.wait_for(state="visible", timeout=5000)
                await details.locator(f'[data-testid="card-reject-{card_a}"]').click()
                await page.select_option('[data-testid="card-reject-reason"]', "off_brand")
                await page.fill('[data-testid="card-reject-note"]', "test")
                await page.locator(f'[data-testid="card-reject-confirm-{card_a}"]').click()

                await wait_for_toast(page, "Odrzucono kartę")
                rejected_item = page.locator(
                    f'[data-testid="rejected-lane"] [data-rejected-card-id="{card_a}"]'
                )
                await rejected_item.wait_for(state="visible", timeout=8000)
                item_text = (await rejected_item.inner_text()).strip()
                if "Nie pasuje do profilu" not in item_text:
                    raise AssertionError(f"Rejected lane item lacks reason label: {item_text!r}")
                if "test" not in item_text:
                    raise AssertionError(f"Rejected lane item lacks rejection note: {item_text!r}")
                if await page.locator(f"#kanban-col-ideas [data-card-id='{card_a}']").count() != 0:
                    raise AssertionError("Rejected card A still rendered in active ideas column")
                if await active_project_bar_visible(page):
                    raise AssertionError("Active card was not cleared after rejection")

                # 2. API board lists card A under columns.archived.
                if card_a not in column_ids(base_url, "archived"):
                    raise AssertionError("GET /api/kanban columns.archived missing rejected card A")
                if card_a in column_ids(base_url, "ideas"):
                    raise AssertionError("GET /api/kanban columns.ideas still contains rejected card A")

                # 3. Restore returns card A to ideas and removes it from the lane.
                await page.locator(f'[data-testid="card-restore-{card_a}"]').click()
                await wait_for_toast(page, "Przywrócono kartę do Pomysłów")
                await page.locator(f"#kanban-col-ideas [data-card-id='{card_a}']").wait_for(
                    state="visible", timeout=8000
                )
                if await rejected_item.count() != 0:
                    raise AssertionError("Restored card A still visible in rejected lane")

                # 4. Reject again, then purge from the lane (confirm accepted).
                reject_via_api(base_url, card_a, "duplicate", "test")
                await page.reload(wait_until="networkidle")
                rejected_item = page.locator(
                    f'[data-testid="rejected-lane"] [data-rejected-card-id="{card_a}"]'
                )
                await rejected_item.wait_for(state="visible", timeout=10000)

                page.on(
                    "dialog",
                    lambda dialog: asyncio.create_task(dialog.accept()),
                )
                await page.locator(f'[data-testid="card-purge-{card_a}"]').click()
                await wait_for_toast(page, "Trwale usunięto kartę")
                await page.wait_for_function(
                    """(cardId) => !document.querySelector(`[data-rejected-card-id="${cardId}"]`)""",
                    arg=card_a,
                    timeout=8000,
                )
                all_board_ids = {
                    str(card["id"])
                    for cards in board_columns(base_url).values()
                    for card in cards
                }
                if card_a in all_board_ids:
                    raise AssertionError("Purged card A still present in /api/kanban")

                # 5. Agent can reject a draft via API but gets 403 on restore/purge/delete.
                agent_card = seed_card(
                    base_url,
                    "Agent rejected draft",
                    client=httpx.Client(headers=agent_headers(), timeout=10.0),
                    headers=agent_headers(),
                )
                agent_reject = httpx.post(
                    f"{base_url}/api/kanban/{agent_card}/reject",
                    json={"reason": "stale", "note": "Przeterminowane"},
                    headers=agent_headers(),
                    timeout=10.0,
                )
                if agent_reject.status_code != 200:
                    raise AssertionError(
                        f"Agent reject failed: HTTP {agent_reject.status_code}: {agent_reject.text[:200]}"
                    )
                agent_body = agent_reject.json()
                if agent_body.get("status") != "archived" or agent_body.get("rejected_by") != "agent":
                    raise AssertionError(f"Unexpected agent reject response: {agent_body}")
                for label, path in (
                    ("restore", "restore"),
                    ("purge", "purge"),
                ):
                    resp = httpx.post(
                        f"{base_url}/api/kanban/{agent_card}/{path}",
                        headers=agent_headers(),
                        timeout=10.0,
                    )
                    if resp.status_code != 403:
                        raise AssertionError(
                            f"Agent {label} expected 403, got {resp.status_code}: {resp.text[:200]}"
                        )
                agent_delete = httpx.delete(
                    f"{base_url}/api/kanban/{agent_card}",
                    headers=agent_headers(),
                    timeout=10.0,
                )
                if agent_delete.status_code != 403:
                    raise AssertionError(
                        f"Agent delete expected 403, got {agent_delete.status_code}"
                    )
                if agent_card not in column_ids(base_url, "archived"):
                    raise AssertionError("Agent-rejected card missing from archived lane")
                cleanup = httpx.delete(
                    f"{base_url}/api/kanban/{agent_card}",
                    headers=operator_headers(),
                    timeout=10.0,
                )
                if cleanup.status_code != 200:
                    raise AssertionError(f"Operator cleanup delete failed: {cleanup.status_code}")

                # 6. Mobile 390 px: stage strip has "Odrzucone" tab showing the lane.
                mobile_card = seed_card(base_url, "Mobile rejected lane card")
                reject_via_api(base_url, mobile_card, "no_media", "Brak mediów")
                await page.set_viewport_size({"width": 390, "height": 844})
                await page.reload(wait_until="networkidle")
                await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)
                mobile_tab = page.locator('[data-testid="mobile-stage-archived"]')
                await mobile_tab.wait_for(state="visible", timeout=8000)
                if "Odrzucone" not in (await mobile_tab.inner_text()):
                    raise AssertionError(
                        f"Mobile archived tab label mismatch: {await mobile_tab.inner_text()!r}"
                    )
                await mobile_tab.click()
                await page.wait_for_timeout(300)
                mobile_item = page.locator(
                    f'[data-testid="rejected-lane"] [data-rejected-card-id="{mobile_card}"]'
                )
                await mobile_item.wait_for(state="visible", timeout=8000)
                visible_cols = await visible_kanban_columns(page)
                if visible_cols != []:
                    raise AssertionError(
                        f"Mobile archived tab still shows active columns: {visible_cols}"
                    )
                if not await page.locator('[data-testid="rejected-lane"]').is_visible():
                    raise AssertionError("Mobile archived tab did not show the rejected lane")

                await context.close()
            finally:
                await browser.close()

        print("REJECTED LANE UI CHECKS PASSED")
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
