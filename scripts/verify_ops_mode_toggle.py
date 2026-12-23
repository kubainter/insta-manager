"""Studio ops-mode toggle acceptance check (Plan 061).

Isolated throwaway uvicorn + temp DB + Playwright:

- `GET /api/photo/ops` returns the static catalog without any photo;
- on a card WITHOUT a photo, clicking "Zaawansowane" loads the catalog on
  click, switches the mode (aria-pressed honest), renders the advanced panel
  with an inline "no photo yet" hint and the catalog entries — never a
  silent no-op;
- if the catalog request fails, the mode still switches and the panel shows
  an inline error with a working retry;
- on a card WITH a photo, clicking "Zaawansowane" renders the panel with the
  catalog and no hint, and the draft is seeded (053 behavior unchanged).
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
from PIL import Image
from playwright.async_api import async_playwright

OPERATOR_TOKEN = "operator-test-token"
AGENT_TOKEN = "agent-test-token-0123456789abcdef"

ADVANCED_PANEL = '[data-testid="ops-advanced-panel"]'
NO_PHOTO_HINT = '[data-testid="ops-no-photo-hint"]'
CATALOG_ERROR = '[data-testid="ops-catalog-error"]'
CATALOG_RETRY = '[data-testid="ops-catalog-retry"]'
CORE_OP_TOGGLE = '[data-testid="op-toggle-denoise.fastnlm"]'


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
    return {"Authorization": f"Bearer {OPERATOR_TOKEN}"}


def seed_card(base_url: str, title: str) -> str:
    resp = httpx.post(
        f"{base_url}/api/kanban",
        json={
            "title": title,
            "status": "ideas",
            "draft_notes": "Ops mode toggle verification card.",
        },
        headers=_admin_headers(),
        timeout=5.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to seed card: HTTP {resp.status_code}: {resp.text[:200]}")
    return str(resp.json()["id"])


def assert_catalog_without_photo(base_url: str) -> None:
    """Step 1 evidence: the catalog is static and needs no uploaded photo."""
    resp = httpx.get(f"{base_url}/api/photo/ops", headers=_admin_headers(), timeout=5.0)
    if resp.status_code != 200:
        raise AssertionError(f"GET /api/photo/ops without photo failed: HTTP {resp.status_code}")
    ops = resp.json().get("ops") or []
    ids = {o.get("id") for o in ops}
    if "denoise.fastnlm" not in ids:
        raise AssertionError(f"Catalog missing core op denoise.fastnlm: {sorted(ids)[:10]}")


def wait_for_post_media(base_url: str, card_id: str, timeout_s: float = 20.0) -> str:
    """Poll until the card's post has media_paths; return the first path."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        resp = httpx.get(f"{base_url}/api/kanban", headers=_admin_headers(), timeout=5.0)
        if resp.status_code == 200:
            columns = (resp.json().get("columns") or {}).values()
            for cards in columns:
                for card in cards:
                    if str(card.get("id")) != card_id:
                        continue
                    paths = [p for p in ((card.get("post") or {}).get("media_paths") or []) if p]
                    if paths:
                        return paths[0]
        time.sleep(0.3)
    raise AssertionError(f"Card {card_id} post never received media_paths after upload")


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


async def open_studio(page, card_id: str, column: str = "ideas") -> None:
    card = page.locator(f"#kanban-col-{column} [data-card-id='{card_id}']")
    await card.wait_for(state="visible", timeout=10000)
    await card.locator('[data-testid="card-open-studio"]').click()
    await page.wait_for_selector("#tabpanel-photo", timeout=10000)


async def aria_pressed(page, testid: str) -> str:
    value = await page.locator(f'[data-testid="{testid}"]').get_attribute("aria-pressed")
    return value or ""


async def check_no_photo_flow(browser, base_url: str, card_id: str) -> None:
    context = await browser.new_context(viewport={"width": 1280, "height": 900})
    try:
        page = await context.new_page()
        await login(page, "operator", OPERATOR_TOKEN, base_url)
        await open_studio(page, card_id)

        # Toggle must be visible even before any photo/catalog is loaded.
        advanced_btn = page.locator('[data-testid="ops-mode-advanced"]')
        await advanced_btn.wait_for(state="visible", timeout=5000)
        if not await advanced_btn.is_enabled():
            raise AssertionError("Zaawansowane button must be clickable (load-on-click option)")

        await advanced_btn.click()
        panel = page.locator(ADVANCED_PANEL)
        await panel.wait_for(state="visible", timeout=8000)

        # aria-pressed honesty: advanced true, basic false.
        if await aria_pressed(page, "ops-mode-advanced") != "true":
            raise AssertionError("aria-pressed on Zaawansowane did not become true after click")
        if await aria_pressed(page, "ops-mode-basic") != "false":
            raise AssertionError("aria-pressed on Podstawowe did not become false after click")

        # Catalog arrived via click-to-load without a photo.
        await page.locator(CORE_OP_TOGGLE).wait_for(state="visible", timeout=8000)
        toggles = await page.locator('[data-testid^="op-toggle-"]').count()
        if toggles < 3:
            raise AssertionError(f"Expected at least 3 catalog op toggles, got {toggles}")

        # Inline hint explains ops apply after a photo is uploaded.
        hint = page.locator(NO_PHOTO_HINT)
        await hint.wait_for(state="visible", timeout=5000)
        hint_text = (await hint.inner_text()).strip()
        if "wgraniu zdjęcia" not in hint_text:
            raise AssertionError(f"Unexpected no-photo hint text: {hint_text!r}")

        # Draft seeded from the catalog: core op enabled by default.
        if not await page.locator(CORE_OP_TOGGLE).is_checked():
            raise AssertionError("denoise.fastnlm draft entry should be enabled after seeding")

        # Switching back to basic hides the panel and flips aria-pressed.
        await page.locator('[data-testid="ops-mode-basic"]').click()
        await panel.wait_for(state="hidden", timeout=5000)
        if await aria_pressed(page, "ops-mode-basic") != "true":
            raise AssertionError("aria-pressed on Podstawowe did not become true after switching back")
        if await aria_pressed(page, "ops-mode-advanced") != "false":
            raise AssertionError("aria-pressed on Zaawansowane did not become false after switching back")
    finally:
        await context.close()


async def check_error_and_retry_flow(browser, base_url: str, card_id: str) -> None:
    context = await browser.new_context(viewport={"width": 1280, "height": 900})
    try:
        await context.route("**/api/photo/ops", lambda route: route.abort())
        page = await context.new_page()
        await login(page, "operator", OPERATOR_TOKEN, base_url)
        await open_studio(page, card_id)

        await page.locator('[data-testid="ops-mode-advanced"]').click()
        panel = page.locator(ADVANCED_PANEL)
        await panel.wait_for(state="visible", timeout=8000)
        if await aria_pressed(page, "ops-mode-advanced") != "true":
            raise AssertionError("Mode did not switch to advanced when catalog load failed")

        error_block = page.locator(CATALOG_ERROR)
        await error_block.wait_for(state="visible", timeout=5000)
        error_text = (await error_block.inner_text()).strip()
        if "/api/photo/ops" not in error_text:
            raise AssertionError(f"Unexpected catalog error text: {error_text!r}")

        # Retry after the endpoint recovers: catalog + draft appear.
        await context.unroute("**/api/photo/ops")
        await page.locator(CATALOG_RETRY).click()
        await page.locator(CORE_OP_TOGGLE).wait_for(state="visible", timeout=8000)
        await error_block.wait_for(state="hidden", timeout=5000)
        if not await page.locator(CORE_OP_TOGGLE).is_checked():
            raise AssertionError("Draft was not seeded after catalog retry")
    finally:
        await context.close()


async def check_with_photo_flow(
    browser, base_url: str, card_id: str, image_path: Path, uploaded_files: list
) -> None:
    context = await browser.new_context(viewport={"width": 1280, "height": 900})
    try:
        page = await context.new_page()
        await login(page, "operator", OPERATOR_TOKEN, base_url)
        await open_studio(page, card_id)

        # Upload a real photo through the Studio dropzone input; the upload
        # auto-saves it to the card's post (and moves ideas -> preparing).
        async with page.expect_response("**/api/photo/upload", timeout=30000) as resp_info:
            await page.locator("#studio-photo-upload").set_input_files(str(image_path))
        upload_resp = await resp_info.value
        if upload_resp.status != 200:
            raise AssertionError(f"Photo upload failed: HTTP {upload_resp.status}")
        upload_body = await upload_resp.json()
        if upload_body.get("file_path"):
            uploaded_files.append(upload_body["file_path"])
        await page.locator('text=Wgrano:').first.wait_for(state="visible", timeout=30000)
        wait_for_post_media(base_url, card_id)

        # Fresh page state: reopening the card WITH a photo restores
        # uploadedImagePath from post.media_paths and shows the cropper image.
        await page.reload(wait_until="networkidle")
        await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)
        await page.locator("#tab-kanban").click()
        await open_studio(page, card_id, column="preparing")
        await page.locator('img[alt="Kadrowane zdjęcie"]').wait_for(state="visible", timeout=15000)

        await page.locator('[data-testid="ops-mode-advanced"]').click()
        await page.locator(ADVANCED_PANEL).wait_for(state="visible", timeout=8000)
        if await aria_pressed(page, "ops-mode-advanced") != "true":
            raise AssertionError("aria-pressed on Zaawansowane did not become true (photo loaded)")
        await page.locator(CORE_OP_TOGGLE).wait_for(state="visible", timeout=8000)

        if await page.locator(NO_PHOTO_HINT).count() != 0:
            raise AssertionError("No-photo hint must not render when a photo is loaded")
        if await page.locator(CATALOG_ERROR).count() != 0:
            raise AssertionError("Catalog error must not render on the happy path")
        if not await page.locator(CORE_OP_TOGGLE).is_checked():
            raise AssertionError("denoise.fastnlm draft entry should be enabled after seeding")
    finally:
        await context.close()


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_opsmode_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_opsmode_exp_")
    tmp_media_dir = tempfile.mkdtemp(prefix="insta_opsmode_media_")
    test_db = Path(tmp_db_dir) / "opsmode_publisher.db"

    image_path = Path(tmp_media_dir) / "ops_mode_test.jpg"
    Image.new("RGB", (1200, 1500), (120, 90, 60)).save(image_path, format="JPEG")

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
    uploaded_files: list[str] = []
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        wait_for_server(base_url)
        assert_catalog_without_photo(base_url)
        no_photo_card = seed_card(base_url, "Ops Toggle No Photo")
        with_photo_card = seed_card(base_url, "Ops Toggle With Photo")

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                await check_no_photo_flow(browser, base_url, no_photo_card)
                await check_error_and_retry_flow(browser, base_url, no_photo_card)
                await check_with_photo_flow(
                    browser, base_url, with_photo_card, image_path, uploaded_files
                )
            finally:
                await browser.close()

        print("OPS MODE TOGGLE CHECKS PASSED")
        return 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        shutil.rmtree(tmp_db_dir, ignore_errors=True)
        shutil.rmtree(tmp_export_dir, ignore_errors=True)
        shutil.rmtree(tmp_media_dir, ignore_errors=True)
        for rel in uploaded_files:
            try:
                Path(rel).unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_check()))
