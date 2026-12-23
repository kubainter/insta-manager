"""Publish-now discoverability acceptance check (Plan 060).

Isolated throwaway uvicorn + temp DB + Playwright:

- an approved, unpublished card with media + caption and NO `scheduled_for`,
  opened as admin, shows the global-bar "Publikuj teraz" control
  (`data-testid="publish-now-btn"`), visible, enabled, with the clarity title;
- the existing "Eksportuj" global-bar CTA and the Kanban-details publish block
  ("Publikuj wybrane" + target checkboxes) still render for the approved card;
- an unapproved card never shows the publish-now control;
- an agent session never shows the publish-now control (nor the bar export CTA
  / details publish block), even with the approved card active;
- clicking "Publikuj teraz" asks for confirmation listing the publish targets,
  disables the button while in flight, and POSTs `/api/posts/{id}/publish`
  with `publish_targets` and WITHOUT any `scheduled_for` field — no schedule
  is required. The POST is stubbed offline so real Meta APIs are never called.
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
import uuid
from pathlib import Path

import httpx
from PIL import Image
from playwright.async_api import async_playwright

OPERATOR_TOKEN = "operator-test-token"
AGENT_TOKEN = "agent-test-token-0123456789abcdef"

APPROVED_CAPTION = "Zatwierdzony opis do publikacji natychmiastowej bez terminu."
UNAPPROVED_CAPTION = "Szkic opisu — karta jeszcze niezatwierdzona."

PUBLISH_NOW = '[data-testid="publish-now-btn"]'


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


def _admin_headers() -> dict:
    return {
        "Authorization": f"Bearer {OPERATOR_TOKEN}",
        "X-Insta-Manager-Client": "local-ui",
    }


def seed_card(base_url: str, title: str, caption: str) -> tuple[str, str, int]:
    """Create a card (ideas) and seed its post caption; returns ids + version."""
    resp = httpx.post(
        f"{base_url}/api/kanban",
        json={
            "title": title,
            "status": "ideas",
            "draft_notes": "Karta weryfikacji publikacji natychmiastowej.",
        },
        headers=_admin_headers(),
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to seed card: HTTP {resp.status_code}: {resp.text[:200]}")
    card_id = str(resp.json()["id"])

    post_resp = httpx.get(
        f"{base_url}/api/posts/by-card/{card_id}", headers=_admin_headers(), timeout=10.0
    )
    if post_resp.status_code != 200:
        raise RuntimeError(
            f"Failed to read seeded post: HTTP {post_resp.status_code}: {post_resp.text[:200]}"
        )
    post = post_resp.json()

    put = httpx.put(
        f"{base_url}/api/posts/{post['id']}",
        json={
            "base_caption_version": post["caption_version"],
            "caption": caption,
            "generated_caption": caption,
        },
        headers=_admin_headers(),
        timeout=10.0,
    )
    if put.status_code != 200:
        raise RuntimeError(f"Failed to seed post copy: HTTP {put.status_code}: {put.text[:200]}")
    return card_id, post["id"], put.json()["caption_version"]


def approve_with_media(
    base_url: str, post_id: str, caption_version: int, media_path: str
) -> dict:
    """Attach valid 4:5 media, then approve (moves the card to 'approved')."""
    put = httpx.put(
        f"{base_url}/api/posts/{post_id}",
        json={
            "base_caption_version": caption_version,
            "media_paths": [media_path],
        },
        headers=_admin_headers(),
        timeout=10.0,
    )
    if put.status_code != 200:
        raise RuntimeError(f"Failed to attach media: HTTP {put.status_code}: {put.text[:200]}")

    approve = httpx.put(
        f"{base_url}/api/posts/{post_id}/approve",
        json={"is_approved": True},
        headers=_admin_headers(),
        timeout=10.0,
    )
    if approve.status_code != 200:
        raise RuntimeError(f"Failed to approve post: HTTP {approve.status_code}: {approve.text[:200]}")
    post = approve.json()
    if post.get("is_approved") is not True:
        raise AssertionError(f"Post not approved after approve call: {post}")
    if post.get("scheduled_for") is not None:
        raise AssertionError(
            f"Seeded approved post must have no scheduled_for, got {post.get('scheduled_for')!r}"
        )
    return post


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


async def open_card(page, card_id: str, column: str) -> None:
    """Activate a Kanban card so the global sticky bar shows its context."""
    card = page.locator(f"#kanban-col-{column} [data-card-id='{card_id}']")
    await card.wait_for(state="visible", timeout=10000)
    await card.locator('[data-testid="card-open-studio"]').click()
    await page.locator("text=Aktywny projekt").first.wait_for(state="visible", timeout=8000)


async def check_admin_flow(
    browser,
    base_url: str,
    approved_card_id: str,
    approved_post_id: str,
    unapproved_card_id: str,
) -> None:
    context = await browser.new_context(viewport={"width": 1280, "height": 900})
    try:
        page = await context.new_page()
        await login(page, "operator", OPERATOR_TOKEN, base_url)

        # 1. Approved + unpublished active card -> global bar shows the CTA.
        await open_card(page, approved_card_id, "approved")
        publish_now = page.locator(PUBLISH_NOW)
        await publish_now.wait_for(state="visible", timeout=5000)
        if not await publish_now.is_enabled():
            raise AssertionError("publish-now-btn must be enabled for an approved active card")

        label = (await publish_now.inner_text()).strip()
        if "Publikuj teraz" not in label:
            raise AssertionError(f"Unexpected publish-now label: {label!r}")

        title = await publish_now.get_attribute("title") or ""
        if "nie wymaga ustawiania terminu" not in title:
            raise AssertionError(f"publish-now title missing clarity copy: {title!r}")
        if "Zaplanuj" not in title:
            raise AssertionError(f"publish-now title missing schedule hint: {title!r}")

        # "Eksportuj" stays as-is next to the new CTA.
        if await page.locator('button:has-text("Eksportuj")').count() == 0:
            raise AssertionError("Global bar lost its Eksportuj button for approved cards")

        # Publish-now must never require a schedule field on screen.
        if await page.locator('input[type="datetime-local"]').count() != 0:
            raise AssertionError("A schedule input is visible while publish-now is offered")

        # 2. Existing Kanban-details publish block still renders (unchanged).
        await page.locator("#tab-kanban").click()
        await page.wait_for_selector("#tabpanel-kanban", timeout=8000)
        approved_card = page.locator(
            f"#kanban-col-approved [data-card-id='{approved_card_id}']"
        )
        await approved_card.locator('[data-testid="card-toggle-details"]').click()
        await approved_card.locator("text=Publikuj wybrane").wait_for(state="visible", timeout=5000)
        if await approved_card.locator('input[type="checkbox"]').count() != 3:
            raise AssertionError("Kanban-details publish block lost its 3 target checkboxes")

        # 3. Offline confirm + POST path (no real Meta call — POST is stubbed).
        dialogs: list[str] = []
        publish_requests: list[dict] = []

        async def handle_dialog(dialog) -> None:
            dialogs.append(dialog.message)
            await dialog.accept()

        async def handle_publish_route(route) -> None:
            request = route.request
            publish_requests.append(
                {
                    "method": request.method,
                    "url": request.url,
                    "json": request.post_data_json,
                }
            )
            # Hold the request briefly so the in-flight disabled state is observable.
            await asyncio.sleep(1.2)
            await route.fulfill(
                status=202, content_type="application/json", body='{"status": "accepted"}'
            )

        page.on("dialog", handle_dialog)
        await page.route(f"**/api/posts/{approved_post_id}/publish", handle_publish_route)

        # The bar CTA is still visible on the Kanban tab.
        await publish_now.wait_for(state="visible", timeout=5000)
        await publish_now.click()

        deadline = time.time() + 8
        while not publish_requests and time.time() < deadline:
            await page.wait_for_timeout(100)
        if not publish_requests:
            raise AssertionError("publish-now-btn did not POST /api/posts/{id}/publish")

        request = publish_requests[0]
        if request["method"] != "POST":
            raise AssertionError(f"Unexpected publish method: {request['method']}")
        body = request["json"] or {}
        if "scheduled_for" in body:
            raise AssertionError(f"publish-now must not require/send scheduled_for: {body}")
        if body.get("publish_targets") != ["instagram"]:
            raise AssertionError(f"Unexpected publish_targets payload: {body}")

        if not dialogs:
            raise AssertionError("publish-now did not ask for confirmation")
        confirm_text = dialogs[0]
        if "Opublikować ten post na:" not in confirm_text:
            raise AssertionError(f"Confirm dialog does not name targets: {confirm_text!r}")
        if "instagram" not in confirm_text:
            raise AssertionError(f"Confirm dialog missing target list: {confirm_text!r}")

        # In-flight state: the CTA disables while publishingPostId is set.
        disabled = False
        deadline = time.time() + 3
        while time.time() < deadline:
            if await publish_now.is_disabled():
                disabled = True
                break
            await page.wait_for_timeout(50)
        if not disabled:
            raise AssertionError("publish-now-btn did not disable while publishing")

        await page.locator("text=Publikacja rozpoczęta").first.wait_for(state="visible", timeout=8000)

        # 4. Unapproved active card -> no publish-now control (admin).
        await open_card(page, unapproved_card_id, "ideas")
        await page.locator('button:has-text("Zatwierdź")').first.wait_for(
            state="visible", timeout=5000
        )
        if await page.locator(PUBLISH_NOW).count() != 0:
            raise AssertionError("publish-now-btn must be hidden for an unapproved active card")
    finally:
        await context.close()


async def check_agent_flow(browser, base_url: str, approved_card_id: str) -> None:
    context = await browser.new_context(viewport={"width": 1280, "height": 900})
    try:
        page = await context.new_page()
        await login(page, "agent", AGENT_TOKEN, base_url)

        # Same approved card active in an agent session.
        await open_card(page, approved_card_id, "approved")
        if await page.locator(PUBLISH_NOW).count() != 0:
            raise AssertionError("Agent session must never see publish-now-btn")
        if await page.locator('button:has-text("Eksportuj")').count() != 0:
            raise AssertionError("Agent session must not see the global-bar export CTA")

        # The Kanban-details publish block stays hidden for agents as well.
        await page.locator("#tab-kanban").click()
        await page.wait_for_selector("#tabpanel-kanban", timeout=8000)
        approved_card = page.locator(
            f"#kanban-col-approved [data-card-id='{approved_card_id}']"
        )
        await approved_card.locator('[data-testid="card-toggle-details"]').click()
        await approved_card.locator("text=Gotowy opis").wait_for(state="visible", timeout=5000)
        if await approved_card.locator("text=Publikuj wybrane").count() != 0:
            raise AssertionError("Agent session must not see the details publish block")
    finally:
        await context.close()


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_pubnow_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_pubnow_exp_")
    test_db = Path(tmp_db_dir) / "pubnow_publisher.db"

    uploads = Path("assets/uploads")
    uploads.mkdir(parents=True, exist_ok=True)
    media_file = uploads / f"verify_publish_now_{uuid.uuid4().hex[:8]}.jpg"
    Image.new("RGB", (1080, 1350), (70, 110, 150)).save(media_file, format="JPEG", quality=90)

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

        approved_card_id, approved_post_id, approved_version = seed_card(
            base_url, "Publish Now Approved", APPROVED_CAPTION
        )
        approve_with_media(
            base_url, approved_post_id, approved_version, media_file.as_posix()
        )
        unapproved_card_id, _, _ = seed_card(
            base_url, "Publish Now Unapproved", UNAPPROVED_CAPTION
        )

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                await check_admin_flow(
                    browser,
                    base_url,
                    approved_card_id,
                    approved_post_id,
                    unapproved_card_id,
                )
                await check_agent_flow(browser, base_url, approved_card_id)
            finally:
                await browser.close()

        print("PUBLISH NOW UI CHECKS PASSED")
        return 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        shutil.rmtree(tmp_db_dir, ignore_errors=True)
        shutil.rmtree(tmp_export_dir, ignore_errors=True)
        try:
            media_file.unlink(missing_ok=True)
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_check()))
