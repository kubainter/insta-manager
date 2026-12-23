"""Preflight checklist UI acceptance check (Plan 068).

Isolated throwaway uvicorn + temp DB + Playwright, operator session:

- the Studio preflight panel renders ``[data-testid="preflight-checks"]`` with
  always-visible rows for media, caption, threads and publisher (never inside
  a collapsed ``<details>``), each row at or above the 11 px font floor;
- an IG-only post shows ✓ for media/caption and — (skip) for threads/publisher;
- switching ``publish_targets`` to instagram+threads with a 120-char threads
  caption and refreshing flips the threads row to ✓ with "120/500";
- clearing the threads caption flips it to ⚠ "Brak wariantu Threads";
- the Copywriter preflight panel renders the same checklist rows.

Prints exactly ``PREFLIGHT CHECKLIST UI CHECKS PASSED`` on success.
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
from uuid import uuid4

import httpx
from PIL import Image
from playwright.async_api import async_playwright

OPERATOR_TOKEN = "operator-test-token"
AGENT_TOKEN = "agent-test-token-0123456789abcdef"

CAPTION = "Opis testowy preflightu #planszowki #solo #bgg"
THREADS_VARIANT = "T" * 120

CHECK_IDS = ("media", "caption", "threads", "publisher")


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


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {OPERATOR_TOKEN}",
        "X-Insta-Manager-Client": "local-ui",
    }


def make_media_file() -> Path:
    uploads = Path("assets/uploads")
    uploads.mkdir(parents=True, exist_ok=True)
    media_path = uploads / f"verify_068_media_{uuid4().hex}.jpg"
    Image.new("RGB", (1080, 1350), (65, 105, 145)).save(media_path, format="JPEG", quality=90)
    return media_path


def seed_card(base_url: str, media_path: Path) -> tuple[str, str]:
    resp = httpx.post(
        f"{base_url}/api/kanban",
        json={
            "title": "Preflight checklist verification card",
            "status": "ideas",
            "draft_notes": "Karta weryfikacji checklisty preflightu.",
        },
        headers=_headers(),
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to seed card: HTTP {resp.status_code}: {resp.text[:200]}")
    card_id = str(resp.json()["id"])

    post_resp = httpx.get(f"{base_url}/api/posts/by-card/{card_id}", headers=_headers(), timeout=10.0)
    if post_resp.status_code != 200:
        raise RuntimeError(f"Failed to read seeded post: HTTP {post_resp.status_code}: {post_resp.text[:200]}")
    post = post_resp.json()

    put = httpx.put(
        f"{base_url}/api/posts/{post['id']}",
        json={
            "base_caption_version": post["caption_version"],
            "caption": CAPTION,
            "generated_caption": CAPTION,
            "media_paths": [media_path.as_posix()],
            "publish_targets": ["instagram"],
        },
        headers=_headers(),
        timeout=10.0,
    )
    if put.status_code != 200:
        raise RuntimeError(f"Failed to seed post copy: HTTP {put.status_code}: {put.text[:200]}")
    return card_id, str(post["id"])


def update_post(base_url: str, card_id: str, **fields) -> None:
    post_resp = httpx.get(f"{base_url}/api/posts/by-card/{card_id}", headers=_headers(), timeout=10.0)
    if post_resp.status_code != 200:
        raise RuntimeError(f"Post read failed: HTTP {post_resp.status_code}")
    post = post_resp.json()
    payload = {"base_caption_version": post["caption_version"], **fields}
    put = httpx.put(f"{base_url}/api/posts/{post['id']}", json=payload, headers=_headers(), timeout=10.0)
    if put.status_code != 200:
        raise RuntimeError(f"Post update failed: HTTP {put.status_code}: {put.text[:200]}")


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


async def row_text(page, check_id: str) -> str:
    locator = page.locator(f'[data-testid="preflight-check-{check_id}"]')
    await locator.wait_for(state="visible", timeout=10000)
    return (await locator.inner_text()).strip()


async def wait_for_row_contains(page, check_id: str, needle: str, timeout_ms: int = 10000) -> None:
    await page.wait_for_function(
        """([id, needle]) => {
            const el = document.querySelector(`[data-testid="preflight-check-${id}"]`);
            return !!el && el.innerText.includes(needle);
        }""",
        arg=[check_id, needle],
        timeout=timeout_ms,
    )


async def refresh_preflight(page) -> None:
    await page.locator("#tabpanel-photo button", has_text="Odśwież preflight").click()


async def assert_rows_visible(page, panel_selector: str) -> None:
    checks = page.locator(f"{panel_selector} [data-testid='preflight-checks']")
    await checks.wait_for(state="visible", timeout=10000)
    for check_id in CHECK_IDS:
        row = page.locator(f"{panel_selector} [data-testid='preflight-check-{check_id}']")
        await row.wait_for(state="visible", timeout=5000)
    inside_details = await page.evaluate(
        f"""() => {{
            const el = document.querySelector("{panel_selector} [data-testid='preflight-checks']");
            return !!el && !!el.closest('details');
        }}"""
    )
    if inside_details:
        raise AssertionError(f"preflight checklist inside <details> in {panel_selector}")
    min_font = await page.evaluate(
        f"""() => {{
            const rows = document.querySelectorAll("{panel_selector} [data-testid='preflight-checks'] li");
            let smallest = Infinity;
            rows.forEach((row) => {{
                const size = parseFloat(getComputedStyle(row).fontSize);
                if (size < smallest) smallest = size;
            }});
            return smallest;
        }}"""
    )
    if not (min_font >= 11):
        raise AssertionError(f"preflight checklist font below 11px floor: {min_font}px")


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_preflight_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_preflight_exp_")
    test_db = Path(tmp_db_dir) / "preflight_publisher.db"
    media_path = make_media_file()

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
        card_id, _post_id = seed_card(base_url, media_path)

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                context = await browser.new_context(viewport={"width": 1280, "height": 900})
                page = await context.new_page()
                await login(page, "operator", OPERATOR_TOKEN, base_url)

                # Open the Studio (photo) tab on the seeded card.
                card = page.locator(f"#kanban-col-ideas [data-card-id='{card_id}']")
                await card.wait_for(state="visible", timeout=8000)
                await card.locator('[data-testid="card-open-studio"]').click()
                await page.wait_for_selector("#tabpanel-photo", timeout=10000)

                # 1. Checklist rows are always visible with the expected IG-only states.
                await assert_rows_visible(page, "#tabpanel-photo")
                media_row = await row_text(page, "media")
                if "✓" not in media_row or "1 plik(ów) OK" not in media_row:
                    raise AssertionError(f"Unexpected media row: {media_row!r}")
                caption_row = await row_text(page, "caption")
                if "✓" not in caption_row or "3/5 hashtagów" not in caption_row:
                    raise AssertionError(f"Unexpected caption row: {caption_row!r}")
                threads_row = await row_text(page, "threads")
                if "—" not in threads_row or "Threads nie jest celem publikacji" not in threads_row:
                    raise AssertionError(f"Unexpected IG-only threads row: {threads_row!r}")
                publisher_row = await row_text(page, "publisher")
                if "—" not in publisher_row or "Handle wydawcy:" not in publisher_row:
                    raise AssertionError(f"Unexpected publisher row: {publisher_row!r}")

                # 2. Multi-target post with a 120-char threads variant -> threads ✓.
                update_post(
                    base_url,
                    card_id,
                    publish_targets=["instagram", "threads"],
                    threads_caption=THREADS_VARIANT,
                )
                await refresh_preflight(page)
                await wait_for_row_contains(page, "threads", "120/500")
                threads_row = await row_text(page, "threads")
                if "✓" not in threads_row:
                    raise AssertionError(f"Threads row did not turn ✓: {threads_row!r}")
                if "bez hashtagów" not in threads_row:
                    raise AssertionError(f"Threads row missing hashtag detail: {threads_row!r}")

                # 3. Clearing the threads variant -> threads ⚠.
                update_post(base_url, card_id, threads_caption="")
                await refresh_preflight(page)
                await wait_for_row_contains(page, "threads", "Brak wariantu Threads")
                threads_row = await row_text(page, "threads")
                if "⚠" not in threads_row:
                    raise AssertionError(f"Threads row did not turn ⚠: {threads_row!r}")

                # 4. Copywriter panel renders the same checklist rows.
                await page.locator("#tab-copy").click()
                await page.wait_for_selector("#tabpanel-copy", timeout=10000)
                await assert_rows_visible(page, "#tabpanel-copy")
                copy_threads_row = await row_text(page, "threads")
                if "Brak wariantu Threads" not in copy_threads_row:
                    raise AssertionError(f"Copywriter threads row stale: {copy_threads_row!r}")

                await context.close()
            finally:
                await browser.close()

        print("PREFLIGHT CHECKLIST UI CHECKS PASSED")
        return 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        shutil.rmtree(tmp_db_dir, ignore_errors=True)
        shutil.rmtree(tmp_export_dir, ignore_errors=True)
        media_path.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_check()))
