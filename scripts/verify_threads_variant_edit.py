"""Editable Threads variant acceptance check (Plan 059).

Isolated throwaway uvicorn + temp DB + Playwright:

- a card with a generated Threads variant shows an editable textarea
  pre-filled with it and a live character counter;
- an IG-only card (no threads_caption) still shows the textarea so the
  operator can write the variant by hand;
- typing a new variant autosaves through the optimistic-lock path
  (base_caption_version, no conflict panel on the happy path);
- the Threads preview updates live from the textarea;
- after a reload the edited variant is persisted in the textarea and preview.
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

SEEDED_CAPTION = "Opis Instagram z weryfikacji wariantu Threads."
GENERATED_THREADS = "Wariant Threads wygenerowany przez LLM: krótko o partii."
EDITED_THREADS = "Ręcznie pisany wariant Threads — z linkiem w komentarzu."
VERSION_A = "Wersja A wariantu Threads z pierwszej sesji."
VERSION_A2 = "Wersja A2 wariantu Threads z pierwszej sesji."
VERSION_B = "Wersja B wariantu Threads z drugiej sesji."
VERSION_B2 = "Wersja B2 wariantu Threads z drugiej sesji."
VERSION_B3 = "Wersja B3 wariantu Threads z drugiej sesji."
SERVER_OUT_OF_BAND = "Wariant Threads zapisany poza sesjami przeglądarki."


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


def seed_card(base_url: str, title: str, caption: str, threads: str | None) -> tuple[str, str, int]:
    resp = httpx.post(
        f"{base_url}/api/kanban",
        json={
            "title": title,
            "status": "ideas",
            "draft_notes": "Karta weryfikacji ręcznej edycji wariantu Threads.",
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
            "caption": caption,
            "generated_caption": caption,
            "threads_caption": threads,
        },
        headers=_headers(),
        timeout=10.0,
    )
    if put.status_code != 200:
        raise RuntimeError(f"Failed to seed post copy: HTTP {put.status_code}: {put.text[:200]}")
    return card_id, post["id"], put.json()["caption_version"]


def backend_post(base_url: str, card_id: str) -> dict:
    resp = httpx.get(f"{base_url}/api/posts/by-card/{card_id}", headers=_headers(), timeout=5.0)
    if resp.status_code != 200:
        raise RuntimeError(f"Post read failed: HTTP {resp.status_code}")
    return resp.json()


async def wait_for_threads(base_url: str, card_id: str, expected: str, timeout_s: float = 8.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if backend_post(base_url, card_id).get("threads_caption") == expected:
            return
        time.sleep(0.2)
    raise AssertionError(
        f"Server threads_caption did not reach {expected!r}: "
        f"{backend_post(base_url, card_id).get('threads_caption')!r}"
    )


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


async def open_card_copy_tab(page, card_id: str):
    card = page.locator(f"[data-card-id='{card_id}']")
    await card.locator('[data-testid="card-open-studio"]').click()
    await page.wait_for_selector("text=Aktywny projekt", timeout=5000)
    await page.locator("#tab-copy").click()
    textarea = page.locator('[data-testid="threads-caption-input"]')
    await textarea.wait_for(state="visible", timeout=8000)
    return textarea


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_threads_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_threads_exp_")
    test_db = Path(tmp_db_dir) / "threads_publisher.db"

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
        card_id, _post_id, start_version = seed_card(
            base_url, "Threads variant verification card", SEEDED_CAPTION, GENERATED_THREADS
        )
        ig_only_card_id, _ig_post_id, _ = seed_card(
            base_url, "IG only verification card", SEEDED_CAPTION, None
        )

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                context = await browser.new_context(viewport={"width": 1280, "height": 900})
                page = await context.new_page()

                await login(page, "operator", OPERATOR_TOKEN, base_url)

                # 1. Card with a generated Threads variant -> editable textarea
                #    pre-filled with it + visible counter.
                textarea = await open_card_copy_tab(page, card_id)
                initial_value = await textarea.input_value()
                if initial_value != GENERATED_THREADS:
                    raise AssertionError(
                        f"Threads textarea not pre-filled with the generated variant: {initial_value!r}"
                    )
                label_text = await page.locator('label[for="threads-caption"]').inner_text()
                if f"({len(GENERATED_THREADS)}/500)" not in label_text:
                    raise AssertionError(f"Threads counter mismatch in label: {label_text!r}")

                # 2. Manual edit autosaves through the versioned write path.
                await textarea.fill(EDITED_THREADS)
                deadline = time.time() + 8
                persisted = backend_post(base_url, card_id)
                while persisted.get("threads_caption") != EDITED_THREADS and time.time() < deadline:
                    await page.wait_for_timeout(200)
                    persisted = backend_post(base_url, card_id)
                if persisted.get("threads_caption") != EDITED_THREADS:
                    raise AssertionError(
                        f"Autosave did not persist the edited Threads variant: "
                        f"{persisted.get('threads_caption')!r}"
                    )
                if persisted.get("caption_version") <= start_version:
                    raise AssertionError(
                        f"caption_version did not bump on a real threads_caption change "
                        f"(start={start_version}, now={persisted.get('caption_version')})"
                    )
                if await page.locator('[data-testid="caption-conflict-panel"]').count() != 0:
                    raise AssertionError("Conflict panel appeared during a happy-path Threads autosave")

                # 3. Live Threads preview follows the textarea (no reload).
                await page.locator("#tab-photo").click()
                await page.wait_for_selector("#tabpanel-photo", timeout=5000)
                await page.get_by_role("button", name="Threads", exact=True).click()
                await page.locator("p", has_text=EDITED_THREADS).first.wait_for(state="visible", timeout=5000)
                await page.get_by_text(f"{len(EDITED_THREADS)}/500 znaków").wait_for(
                    state="visible", timeout=5000
                )

                # 4. Reload -> the hash deep-link (#/photo/<card_id>) restores
                #    the active card; the persisted variant is previewed and
                #    still present in the textarea.
                await page.reload(wait_until="networkidle")
                await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)
                await page.wait_for_selector("#tabpanel-photo", timeout=8000)
                await page.get_by_role("button", name="Threads", exact=True).click()
                await page.locator("p", has_text=EDITED_THREADS).first.wait_for(state="visible", timeout=5000)

                await page.locator("#tab-copy").click()
                await page.wait_for_selector("#tabpanel-copy", timeout=8000)
                textarea = page.locator('[data-testid="threads-caption-input"]')
                await textarea.wait_for(state="visible", timeout=8000)
                reloaded_value = await textarea.input_value()
                if reloaded_value != EDITED_THREADS:
                    raise AssertionError(f"Edited Threads variant lost after reload: {reloaded_value!r}")

                # 5. IG-only card (no threads_caption) still exposes the
                #    textarea so the operator can write the variant by hand.
                await page.locator("#tab-kanban").click()
                ig_textarea = await open_card_copy_tab(page, ig_only_card_id)
                ig_value = await ig_textarea.input_value()
                if ig_value != "":
                    raise AssertionError(f"IG-only card Threads textarea should start empty: {ig_value!r}")

                # 6. Concurrent Threads edits raise the shared conflict panel
                #    and all three resolution actions behave correctly.
                await page.goto(f"{base_url}/#/copy/{card_id}")
                await page.reload(wait_until="networkidle")
                await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)
                await page.wait_for_selector("#tabpanel-copy", timeout=8000)
                textarea = page.locator('[data-testid="threads-caption-input"]')
                await textarea.wait_for(state="visible", timeout=8000)

                page_b = await context.new_page()
                await page_b.goto(f"{base_url}/#/copy/{card_id}", wait_until="networkidle")
                await page_b.wait_for_selector('[data-app-ready="true"]', timeout=15000)
                textarea_b = page_b.locator('[data-testid="threads-caption-input"]')
                await textarea_b.wait_for(state="visible", timeout=8000)
                if await textarea_b.input_value() != EDITED_THREADS:
                    raise AssertionError("Second session did not load the persisted Threads variant")
                panel_b = page_b.locator('[data-testid="caption-conflict-panel"]')

                # 6a. Session A saves; session B's stale edit raises the panel.
                await textarea.fill(VERSION_A)
                await wait_for_threads(base_url, card_id, VERSION_A)
                await textarea_b.fill(VERSION_B)
                await panel_b.wait_for(state="visible", timeout=8000)
                panel_text = await panel_b.inner_text()
                if VERSION_A not in panel_text:
                    raise AssertionError(f"Threads conflict panel missing server variant: {panel_text!r}")
                if VERSION_B not in panel_text:
                    raise AssertionError(f"Threads conflict panel missing attempted variant: {panel_text!r}")
                if "Wersja na serwerze" in panel_text:
                    raise AssertionError("Threads-only conflict must not render the IG caption block")
                if await page_b.locator('[data-testid="caption-conflict-threads-server"]').count() != 1:
                    raise AssertionError("Threads-only conflict panel missing the server Threads block")

                # 6b. "Use server" restores the server Threads variant into the textarea.
                await page_b.locator('[data-testid="caption-conflict-use-server"]').click()
                deadline = time.time() + 6
                while await textarea_b.input_value() != VERSION_A and time.time() < deadline:
                    await page_b.wait_for_timeout(150)
                if await textarea_b.input_value() != VERSION_A:
                    raise AssertionError(
                        f"use-server did not restore the server Threads variant: "
                        f"{await textarea_b.input_value()!r}"
                    )
                if await panel_b.count() != 0:
                    raise AssertionError("Conflict panel stayed open after use-server")

                # 6c. "Keep mine" retries the local Threads variant.
                await textarea.fill(VERSION_A2)
                await wait_for_threads(base_url, card_id, VERSION_A2)
                await textarea_b.fill(VERSION_B2)
                await panel_b.wait_for(state="visible", timeout=8000)
                await page_b.locator('[data-testid="caption-conflict-keep-mine"]').click()
                await wait_for_threads(base_url, card_id, VERSION_B2)
                if await panel_b.count() != 0:
                    raise AssertionError("Conflict panel stayed open after keep-mine")

                # 6d. "Copy mine" copies the attempted Threads variant.
                current = backend_post(base_url, card_id)
                oob = httpx.put(
                    f"{base_url}/api/posts/{current['id']}",
                    json={
                        "base_caption_version": current["caption_version"],
                        "threads_caption": SERVER_OUT_OF_BAND,
                    },
                    headers=_headers(),
                    timeout=10.0,
                )
                if oob.status_code != 200:
                    raise RuntimeError(f"Out-of-band threads edit failed: HTTP {oob.status_code}: {oob.text[:200]}")
                await textarea_b.fill(VERSION_B3)
                await panel_b.wait_for(state="visible", timeout=8000)
                await context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base_url)
                await page_b.locator('[data-testid="caption-conflict-copy-mine"]').click()
                await page_b.wait_for_timeout(300)
                clipboard_text = await page_b.evaluate("navigator.clipboard.readText()")
                if VERSION_B3 not in clipboard_text:
                    raise AssertionError(
                        f"copy-mine did not copy the attempted Threads variant: {clipboard_text!r}"
                    )
                await page_b.close()

                await context.close()
            finally:
                await browser.close()

        print("THREADS VARIANT EDIT CHECKS PASSED")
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
