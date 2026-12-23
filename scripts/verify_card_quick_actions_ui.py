"""Card quick actions UI acceptance check (Plan 072).

Isolated throwaway uvicorn + temp DB + Playwright:

- the closed card shows no quick actions row; expanding the card details
  reveals the three quick actions (Tylko Threads, Duplikuj jako Radar,
  Odrzuć z powodem);
- the reject quick action opens plan 070's inline reject form (same testids)
  and cancel closes it again;
- "Tylko Threads" sets media_format=threads_only, recommended_format=threads
  and syncs the post's publish_targets to ["threads"];
- "Duplikuj jako Radar" creates an ideas card with title "(Radar)",
  media_format=template_radar, recommended_format=photo and the copied
  graphic_hook;
- at 390 px the quick action buttons are >= 44 px tall and do not overflow.

Prints exactly `CARD QUICK ACTIONS UI CHECKS PASSED` on success.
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

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

OPERATOR_TOKEN = "operator-test-token"
MUTATING_HEADERS = {"X-Insta-Manager-Client": "local-ui"}
GAME_ID = "167791"
GRAPHIC_HOOK = "Kampania wchodzi w finał"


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


def seed_board_game(db_path: Path) -> None:
    """Seeds a shelf game straight into the temp DB (never publisher.db)."""
    os.environ["PUBLISHER_DB"] = str(db_path)
    from core.db import init_db, upsert_board_game
    from core.models import BoardGame

    init_db(db_path)
    upsert_board_game(
        BoardGame(id=GAME_ID, name="Terraformacja Marsa", rating_avg=8.4, year_published=2016),
        db_path=db_path,
    )


def seed_card(base_url: str, title: str) -> dict:
    resp = httpx.post(
        f"{base_url}/api/kanban",
        json={
            "title": title,
            "status": "ideas",
            "board_game_id": GAME_ID,
            "graphic_hook": GRAPHIC_HOOK,
            "draft_notes": "Notatki do karty quick actions.",
        },
        headers=operator_headers(),
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to seed card: HTTP {resp.status_code}: {resp.text[:200]}")
    return resp.json()


def board_columns(base_url: str) -> dict:
    resp = httpx.get(f"{base_url}/api/kanban", headers=operator_headers(), timeout=10.0)
    if resp.status_code != 200:
        raise RuntimeError(f"GET /api/kanban failed: HTTP {resp.status_code}: {resp.text[:200]}")
    return resp.json()["columns"]


def find_card(base_url: str, card_id: str) -> tuple[str | None, dict | None]:
    for column, cards in board_columns(base_url).items():
        for card in cards:
            if str(card["id"]) == card_id:
                return column, card
    return None, None


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


async def wait_for_toast(page, text: str) -> None:
    toast = page.locator('div[role="status"][aria-live="polite"]', has_text=text).first
    await toast.wait_for(state="visible", timeout=8000)


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_quick_actions_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_quick_actions_exp_")
    test_db = Path(tmp_db_dir) / "quick_actions_publisher.db"

    env = {
        **os.environ,
        "PUBLISHER_DB": str(test_db),
        "PUBLISHER_EXPORT_DIR": tmp_export_dir,
        "PUBLISHER_DISABLE_DOTENV": "1",
        "RADAR_AUTOPOPULATE_ENABLED": "0",
        "REQUIRE_AUTH_LOCAL": "1",
        "OPERATOR_API_TOKEN": OPERATOR_TOKEN,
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
        seed_board_game(test_db)
        source = seed_card(base_url, "Quick actions UI card")
        card_id = str(source["id"])

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                context = await browser.new_context(viewport={"width": 1280, "height": 900})
                page = await context.new_page()
                await login(page, "operator", OPERATOR_TOKEN, base_url)

                card_locator = page.locator(f"#kanban-col-ideas [data-card-id='{card_id}']")
                await card_locator.wait_for(state="visible", timeout=8000)

                # 1. Closed card has no quick actions row.
                if await card_locator.locator('[data-testid="card-quick-actions"]').count() != 0:
                    raise AssertionError("Quick actions row rendered on a closed card")
                if (
                    await card_locator.locator(
                        f'[data-testid="card-threads-only-{card_id}"]'
                    ).count()
                    != 0
                ):
                    raise AssertionError("Threads-only quick action rendered on a closed card")

                # 2. Expand details -> three quick actions are present.
                await card_locator.locator('[data-testid="card-toggle-details"]').click()
                details = page.locator(f"#card-details-{card_id}")
                await details.wait_for(state="visible", timeout=5000)
                row = details.locator('[data-testid="card-quick-actions"]')
                await row.wait_for(state="visible", timeout=5000)

                threads_btn = row.locator(f'[data-testid="card-threads-only-{card_id}"]')
                radar_btn = row.locator(f'[data-testid="card-duplicate-radar-{card_id}"]')
                reject_btn = row.locator(f'[data-testid="card-reject-{card_id}"]')
                for label, locator in (
                    ("Tylko Threads", threads_btn),
                    ("Duplikuj jako Radar", radar_btn),
                    ("Odrzuć z powodem", reject_btn),
                ):
                    if await locator.count() != 1:
                        raise AssertionError(f"Missing quick action button: {label}")
                    text = (await locator.inner_text()).strip()
                    if label not in text:
                        raise AssertionError(
                            f"Quick action button label mismatch: expected {label!r}, got {text!r}"
                        )

                # 3. Reject quick action opens plan 070's inline form; cancel closes it.
                await reject_btn.click()
                reason_select = page.locator('[data-testid="card-reject-reason"]')
                await reason_select.wait_for(state="visible", timeout=5000)
                if await page.locator('[data-testid="card-reject-note"]').count() != 1:
                    raise AssertionError("Reject note input missing in inline reject form")
                if (
                    await page.locator(f'[data-testid="card-reject-confirm-{card_id}"]').count()
                    != 1
                ):
                    raise AssertionError("Reject confirm button missing in inline reject form")
                await page.locator(f'[data-testid="card-reject-cancel-{card_id}"]').click()
                await reason_select.wait_for(state="hidden", timeout=5000)

                # 4. Tylko Threads -> toast + media_format + publish_targets sync.
                await threads_btn.click()
                await wait_for_toast(page, "Ustawiono tylko Threads")
                column, updated = find_card(base_url, card_id)
                if updated is None or column != "ideas":
                    raise AssertionError(f"Threads-only card missing from ideas: {updated}")
                if updated.get("media_format") != "threads_only":
                    raise AssertionError(f"media_format not set: {updated.get('media_format')!r}")
                if updated.get("recommended_format") != "threads":
                    raise AssertionError(
                        f"recommended_format not set: {updated.get('recommended_format')!r}"
                    )
                targets = (updated.get("post") or {}).get("publish_targets")
                if targets != ["threads"]:
                    raise AssertionError(f"publish_targets not synced to threads: {targets!r}")

                # 5. Duplikuj jako Radar -> new template_radar/photo card in ideas.
                await radar_btn.click()
                radar_copy = None
                deadline = time.time() + 10.0
                expected_title = f"{source['title']} (Radar)"
                while time.time() < deadline:
                    for card in board_columns(base_url).get("ideas", []):
                        if str(card["id"]) != card_id and card.get("title") == expected_title:
                            radar_copy = card
                            break
                    if radar_copy is not None:
                        break
                    await page.wait_for_timeout(250)
                if radar_copy is None:
                    raise AssertionError("Radar duplicate card not found in ideas column")
                if radar_copy.get("media_format") != "template_radar":
                    raise AssertionError(
                        f"Radar copy media_format mismatch: {radar_copy.get('media_format')!r}"
                    )
                if radar_copy.get("recommended_format") != "photo":
                    raise AssertionError(
                        "Radar copy recommended_format mismatch: "
                        f"{radar_copy.get('recommended_format')!r}"
                    )
                if radar_copy.get("graphic_hook") != GRAPHIC_HOOK:
                    raise AssertionError(
                        f"Radar copy did not copy graphic_hook: {radar_copy.get('graphic_hook')!r}"
                    )
                if not str(radar_copy.get("title", "")).endswith("(Radar)"):
                    raise AssertionError(f"Radar copy title mismatch: {radar_copy.get('title')!r}")

                # 6. Mobile 390 px: quick action buttons >= 44 px tall, no overflow.
                await page.set_viewport_size({"width": 390, "height": 844})
                await page.reload(wait_until="networkidle")
                await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)
                mobile_card = page.locator(f"#kanban-col-ideas [data-card-id='{card_id}']")
                await mobile_card.wait_for(state="visible", timeout=10000)
                await mobile_card.locator('[data-testid="card-toggle-details"]').click()
                await page.locator(f"#card-details-{card_id}").wait_for(
                    state="visible", timeout=5000
                )
                metrics = await page.evaluate(
                    """(cardId) => {
                      const details = document.getElementById('card-details-' + cardId);
                      const row = details ? details.querySelector('[data-testid="card-quick-actions"]') : null;
                      if (!details || !row) return { missing: true };
                      const buttons = Array.from(row.querySelectorAll('button'));
                      const clientW = document.documentElement.clientWidth;
                      const heights = buttons.map((b) => b.getBoundingClientRect().height);
                      const rights = buttons.map((b) => b.getBoundingClientRect().right);
                      return {
                        missing: false,
                        count: buttons.length,
                        minHeight: Math.min(...heights),
                        maxRight: Math.max(...rights),
                        rowOverflow: row.scrollWidth > row.clientWidth + 1,
                        bodyOverflow: document.body.scrollWidth > clientW + 1,
                        clientW,
                        bodyScrollW: document.body.scrollWidth,
                      };
                    }""",
                    card_id,
                )
                if metrics.get("missing"):
                    raise AssertionError("Quick actions row missing at 390 px")
                if metrics["count"] != 3:
                    raise AssertionError(f"Expected 3 quick action buttons, got {metrics['count']}")
                if metrics["minHeight"] < 44:
                    raise AssertionError(
                        f"Quick action button below 44 px touch floor: {metrics['minHeight']:.1f}px"
                    )
                if metrics["rowOverflow"]:
                    raise AssertionError("Quick actions row overflows horizontally at 390 px")
                if metrics["bodyOverflow"] or metrics["maxRight"] > metrics["clientW"] + 1:
                    raise AssertionError(
                        "Quick actions overflow the 390 px viewport: "
                        f"body={metrics['bodyScrollW']}/{metrics['clientW']} "
                        f"maxRight={metrics['maxRight']:.1f}"
                    )

                await context.close()
            finally:
                await browser.close()

        print("CARD QUICK ACTIONS UI CHECKS PASSED")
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
