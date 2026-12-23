"""Caption version history UI acceptance check (Plan 069).

Isolated throwaway uvicorn + temp DB + Playwright, operator session:

- the Studio "Historia zmian" panel renders ``[data-testid="caption-history"]``
  with a versioned row for every real caption / Threads change;
- two caption edits plus one Threads edit produce three rows carrying the
  "Opis IG" and "Wariant Threads" labels and the incremented version badges
  (v1 / v2 / v3);
- ``[data-testid="caption-draft-vs-final"]`` compares the card's draft notes
  with the current caption;
- every version row renders Przed / Po blocks with non-empty text (the empty
  pre-change side shows the "(puste)" placeholder).

Prints exactly ``CAPTION HISTORY UI CHECKS PASSED`` on success.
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

DRAFT_NOTES = "Wstępne notatki draft do porównania z finalnym captionem."
CAPTION_V1 = "Pierwsza wersja opisu IG."
CAPTION_V2 = "Druga wersja opisu IG — wersja finalna."
THREADS_VARIANT = "Wariant Threads do historii wersji."

EMPTY_PLACEHOLDER = "(puste)"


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


def seed_card(base_url: str) -> tuple[str, dict]:
    resp = httpx.post(
        f"{base_url}/api/kanban",
        json={
            "title": "Caption history verification card",
            "status": "ideas",
            "draft_notes": DRAFT_NOTES,
        },
        headers=_headers(),
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to seed card: HTTP {resp.status_code}: {resp.text[:200]}")
    card_id = str(resp.json()["id"])

    post_resp = httpx.get(
        f"{base_url}/api/posts/by-card/{card_id}", headers=_headers(), timeout=10.0
    )
    if post_resp.status_code != 200:
        raise RuntimeError(
            f"Failed to read seeded post: HTTP {post_resp.status_code}: {post_resp.text[:200]}"
        )
    return card_id, post_resp.json()


def update_post(base_url: str, card_id: str, **fields) -> dict:
    post_resp = httpx.get(
        f"{base_url}/api/posts/by-card/{card_id}", headers=_headers(), timeout=10.0
    )
    if post_resp.status_code != 200:
        raise RuntimeError(f"Post read failed: HTTP {post_resp.status_code}")
    post = post_resp.json()
    payload = {"base_caption_version": post["caption_version"], **fields}
    put = httpx.put(
        f"{base_url}/api/posts/{post['id']}", json=payload, headers=_headers(), timeout=10.0
    )
    if put.status_code != 200:
        raise RuntimeError(f"Post update failed: HTTP {put.status_code}: {put.text[:200]}")
    return put.json()


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


def norm(text: str) -> str:
    return " ".join((text or "").split())


async def version_row(page, version: int):
    row = page.locator(f'#tabpanel-photo [data-testid="caption-version-{version}"]')
    await row.wait_for(state="visible", timeout=10000)
    if await row.count() != 1:
        raise AssertionError(
            f"caption-version-{version}: expected exactly 1 row, found {await row.count()}"
        )
    return row


async def assert_row(page, version: int, label: str, before: str, after: str) -> None:
    row = await version_row(page, version)
    text = await row.inner_text()
    if f"v{version}" not in text:
        raise AssertionError(f"row v{version} missing version badge: {text!r}")
    if label not in text:
        raise AssertionError(f"row v{version} missing field label {label!r}: {text!r}")

    pres = row.locator("pre")
    if await pres.count() != 2:
        raise AssertionError(
            f"row v{version}: expected Przed and Po blocks, found {await pres.count()}"
        )
    before_text = norm(await pres.nth(0).inner_text())
    after_text = norm(await pres.nth(1).inner_text())
    if not before_text or not after_text:
        raise AssertionError(
            f"row v{version}: empty Przed/Po block: before={before_text!r} after={after_text!r}"
        )
    if before not in before_text:
        raise AssertionError(f"row v{version} Przed mismatch: {before_text!r}")
    if after not in after_text:
        raise AssertionError(f"row v{version} Po mismatch: {after_text!r}")


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_caphist_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_caphist_exp_")
    test_db = Path(tmp_db_dir) / "caption_history_publisher.db"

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
        card_id, _post = seed_card(base_url)

        # Two caption edits + one Threads edit -> versions 1, 2 and 3.
        v1 = update_post(base_url, card_id, caption=CAPTION_V1)
        if v1.get("caption_version") != 1:
            raise RuntimeError(f"Expected caption_version 1, got {v1.get('caption_version')!r}")
        v2 = update_post(base_url, card_id, caption=CAPTION_V2)
        if v2.get("caption_version") != 2:
            raise RuntimeError(f"Expected caption_version 2, got {v2.get('caption_version')!r}")
        v3 = update_post(base_url, card_id, threads_caption=THREADS_VARIANT)
        if v3.get("caption_version") != 3:
            raise RuntimeError(f"Expected caption_version 3, got {v3.get('caption_version')!r}")

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                context = await browser.new_context(viewport={"width": 1280, "height": 900})
                page = await context.new_page()
                await login(page, "operator", OPERATOR_TOKEN, base_url)

                # Open the Studio tab on the seeded card.
                card = page.locator(f"#kanban-col-ideas [data-card-id='{card_id}']")
                await card.wait_for(state="visible", timeout=8000)
                await card.locator('[data-testid="card-open-studio"]').click()
                await page.wait_for_selector("#tabpanel-photo", timeout=10000)

                # 1. Open the audit panel and wait for the caption history section.
                await page.locator("#tabpanel-photo button", has_text="Pokaż historię").click()
                history = page.locator('#tabpanel-photo [data-testid="caption-history"]')
                await history.wait_for(state="visible", timeout=10000)

                rows = page.locator('#tabpanel-photo [data-testid^="caption-version-"]')
                row_count = await rows.count()
                if row_count < 3:
                    raise AssertionError(
                        f"caption-history: expected at least 3 version rows, found {row_count}"
                    )

                history_text = await history.inner_text()
                if "Historia wersji captionu" not in history_text:
                    raise AssertionError(f"missing section heading: {history_text!r}")
                for needle in ("Opis IG", "Wariant Threads", "v1", "v2", "v3"):
                    if needle not in history_text:
                        raise AssertionError(
                            f"caption-history missing {needle!r}: {history_text!r}"
                        )

                # 2. Each version row carries the changed field label and
                #    non-empty Przed / Po blocks.
                await assert_row(page, 1, "Opis IG", EMPTY_PLACEHOLDER, CAPTION_V1)
                await assert_row(page, 2, "Opis IG", CAPTION_V1, CAPTION_V2)
                await assert_row(page, 3, "Wariant Threads", EMPTY_PLACEHOLDER, THREADS_VARIANT)

                # 3. Draft-vs-final block compares the card's notes with the
                #    current caption.
                draft_final = page.locator(
                    '#tabpanel-photo [data-testid="caption-draft-vs-final"]'
                )
                await draft_final.wait_for(state="visible", timeout=5000)
                df_text = norm(await draft_final.inner_text())
                if norm(DRAFT_NOTES) not in df_text:
                    raise AssertionError(f"draft-vs-final missing draft notes: {df_text!r}")
                if norm(CAPTION_V2) not in df_text:
                    raise AssertionError(f"draft-vs-final missing final caption: {df_text!r}")

                await context.close()
            finally:
                await browser.close()

        print("CAPTION HISTORY UI CHECKS PASSED")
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
