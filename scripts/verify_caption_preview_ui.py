"""Feed-like caption preview acceptance check (Plan 067).

Isolated throwaway uvicorn + temp DB + Playwright, agent session, dead LLM
provider chain (Ollama pointed at an unreachable local port, so compose falls
back to the deterministic template):

- typing in `#live-caption` updates BOTH previews ("Podgląd na żywo" card and
  the Copywriter phone preview) immediately — before the 500 ms autosave
  debounce can persist anything;
- both previews clamp the caption at 125 chars + `…` and their `... więcej` /
  `zwiń` toggles expand/collapse them;
- a staged proposal supersedes the editor text in both previews and the header
  carries the `(propozycja)` suffix;
- typing one character into the editor clears the staged proposal and the
  previews follow the edited editor text again.

Runs fully offline: no real LLM/network call is needed to pass.
Prints exactly `CAPTION PREVIEW UI CHECKS PASSED` on success.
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

VALID_NOTES = (
    "W piątej rundzie brakło mi jednego tytanu na ocean, a potwór wszedł w korytarz."
)

# Two lines, well over the 125-char feed clamp.
LONG_CAPTION = (
    "Pierwsza linijka opisu, która ma być długa i wciągająca, żeby czytelnik został "
    "na dłużej przy tym wpisie.\n"
    "Druga linijka z konkretem: dwieście trzydzieści pięć punktów, zero kompromisów "
    "i jedna decyzja, która zmienia całą rozgrywkę."
)

CLAMP = 125

# The Copywriter tab renders TWO previews (phone chassis + "Podgląd na żywo"
# card); both carry data-testid="preview-caption-text", so scope them by
# structure instead of relying on DOM order.
PHONE_TEXT = '#tabpanel-copy .bg-black [data-testid="preview-caption-text"]'
LIVE_TEXT = (
    'xpath=//section[@id="tabpanel-copy"]'
    '//h3[normalize-space()="Podgląd na żywo"]'
    '/ancestor::div[2]//*[@data-testid="preview-caption-text"]'
)
LIVE_TOGGLE = '#tabpanel-copy [data-testid="preview-caption-toggle"]'
PHONE_TOGGLE = '#tabpanel-copy [data-testid="phone-preview-caption-toggle"]'
PROPOSAL_MARK = '#tabpanel-copy span.font-mono:has-text("(propozycja)")'
PROPOSAL_PANEL = '[data-testid="caption-proposal"]'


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
            "title": "Caption preview live source check",
            "status": "ideas",
            "draft_notes": VALID_NOTES,
        },
        headers={"Authorization": f"Bearer {OPERATOR_TOKEN}"},
        timeout=5.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to seed card: HTTP {resp.status_code}: {resp.text[:200]}")
    return str(resp.json()["id"])


def norm(text: str) -> str:
    return " ".join((text or "").split())


def collapsed(caption: str) -> str:
    return norm(caption[:CLAMP]) + "…"


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


async def text_of(locator, label: str) -> str:
    if await locator.count() != 1:
        raise AssertionError(f"{label}: expected exactly 1 node, found {await locator.count()}")
    return (await locator.inner_text()).strip()


async def wait_for_text(locator, predicate, timeout_s: float, label: str) -> str:
    deadline = time.time() + timeout_s
    last = ""
    while time.time() < deadline:
        last = (await locator.inner_text()).strip()
        if predicate(last):
            return last
        await asyncio.sleep(0.02)
    raise AssertionError(f"{label}: condition not met within {timeout_s}s, last={last!r}")


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_capprev_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_capprev_exp_")
    test_db = Path(tmp_db_dir) / "caption_preview_publisher.db"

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
                context = await browser.new_context(viewport={"width": 1280, "height": 900})
                page = await context.new_page()
                await login(page, "agent", AGENT_TOKEN, base_url)

                # Open the Copywriter tab on the seeded card.
                card = page.locator(f"#kanban-col-ideas [data-card-id='{card_id}']")
                await card.wait_for(state="visible", timeout=8000)
                await card.locator('[data-testid="card-toggle-details"]').click()
                details = page.locator(f"#card-details-{card_id}")
                await details.wait_for(state="visible", timeout=5000)
                await details.locator("button", has_text="Copywriter").click()
                await page.wait_for_selector("#tabpanel-copy", timeout=10000)

                notes = page.locator("#creator-notes")
                await notes.wait_for(state="visible", timeout=8000)
                await notes.fill(VALID_NOTES)

                live_input = page.locator("#live-caption")
                await live_input.wait_for(state="visible", timeout=8000)
                live_text = page.locator(LIVE_TEXT)
                phone_text = page.locator(PHONE_TEXT)
                if await live_text.count() != 1:
                    raise AssertionError(
                        f"live preview: expected 1 node, found {await live_text.count()}"
                    )
                if await phone_text.count() != 1:
                    raise AssertionError(
                        f"phone preview: expected 1 node, found {await phone_text.count()}"
                    )

                # 1. Typing in the editor drives the preview LIVE — the text is
                #    there before the 500 ms autosave debounce can fire.
                await live_input.fill(LONG_CAPTION)
                typed = await wait_for_text(
                    live_text,
                    lambda t: collapsed(LONG_CAPTION) in norm(t),
                    timeout_s=0.4,
                    label="live preview after typing (before autosave debounce)",
                )
                if norm(LONG_CAPTION) in norm(typed):
                    raise AssertionError(
                        f"live preview must clamp at {CLAMP} chars, got full text: {typed!r}"
                    )

                # 2. The live preview clamps at 125 chars + `…` and its toggle
                #    expands to the full text and collapses back.
                live_toggle = page.locator(LIVE_TOGGLE)
                await live_toggle.wait_for(state="visible", timeout=2000)
                if "więcej" not in await live_toggle.inner_text():
                    raise AssertionError(f"live toggle label: {await live_toggle.inner_text()!r}")
                await live_toggle.click()
                expanded = await wait_for_text(
                    live_text,
                    lambda t: norm(LONG_CAPTION) in norm(t),
                    timeout_s=2.0,
                    label="live preview expanded",
                )
                if "zwiń" not in await live_toggle.inner_text():
                    raise AssertionError(f"live toggle label after expand: {await live_toggle.inner_text()!r}")
                await live_toggle.click()
                await wait_for_text(
                    live_text,
                    lambda t: collapsed(LONG_CAPTION) in norm(t)
                    and norm(LONG_CAPTION) not in norm(t),
                    timeout_s=2.0,
                    label="live preview collapsed again",
                )

                # 3. The phone preview shows the SAME collapsed text and its own
                #    toggle works.
                phone = await text_of(phone_text, "phone preview")
                if collapsed(LONG_CAPTION) not in norm(phone):
                    raise AssertionError(
                        f"phone preview must show the same collapsed text: {phone!r}"
                    )
                phone_toggle = page.locator(PHONE_TOGGLE)
                await phone_toggle.wait_for(state="visible", timeout=2000)
                if "więcej" not in await phone_toggle.inner_text():
                    raise AssertionError(f"phone toggle label: {await phone_toggle.inner_text()!r}")
                await phone_toggle.click()
                await wait_for_text(
                    phone_text,
                    lambda t: norm(LONG_CAPTION) in norm(t),
                    timeout_s=2.0,
                    label="phone preview expanded",
                )
                await phone_toggle.click()
                await wait_for_text(
                    phone_text,
                    lambda t: collapsed(LONG_CAPTION) in norm(t)
                    and norm(LONG_CAPTION) not in norm(t),
                    timeout_s=2.0,
                    label="phone preview collapsed again",
                )
                print("[OK] Live editor text drives both previews, clamped at 125 chars with toggles")

                # 4. Generate hooks and compose a proposal offline (template
                #    fallback): the proposal supersedes the editor text.
                generate_btn = page.locator('[data-testid="generate-hooks-btn"]')
                await generate_btn.wait_for(state="visible", timeout=5000)
                if await generate_btn.is_disabled():
                    raise AssertionError("generate-hooks-btn is disabled for valid notes")
                await generate_btn.click()
                hook_cards = page.locator("#tabpanel-copy button:has(p.italic)")
                await hook_cards.first.wait_for(state="visible", timeout=15000)

                compose_btn = page.locator('[data-testid="compose-caption-btn"]')
                await compose_btn.wait_for(state="visible", timeout=10000)
                async with page.expect_response(
                    lambda r: r.url.endswith("/api/copy/compose") and r.request.method == "POST",
                    timeout=20000,
                ) as resp_info:
                    await compose_btn.click()
                response = await resp_info.value
                if response.status != 200:
                    raise AssertionError(f"compose must answer 200, got HTTP {response.status}")
                proposal_caption = str((await response.json()).get("caption") or "").strip()
                if len(proposal_caption) < 20:
                    raise AssertionError(f"compose returned an empty caption: {proposal_caption!r}")

                await page.wait_for_selector(PROPOSAL_PANEL, timeout=10000)
                mark = page.locator(PROPOSAL_MARK)
                await mark.first.wait_for(state="visible", timeout=5000)

                expected = (
                    collapsed(proposal_caption)
                    if len(proposal_caption) > CLAMP
                    else norm(proposal_caption)
                )
                proposal_live = await wait_for_text(
                    live_text,
                    lambda t: expected in norm(t),
                    timeout_s=2.0,
                    label="live preview showing the staged proposal",
                )
                if norm(LONG_CAPTION)[:40] in norm(proposal_live):
                    raise AssertionError(
                        "live preview still shows the editor text while a proposal is staged: "
                        f"{proposal_live!r}"
                    )
                phone = await text_of(phone_text, "phone preview with proposal")
                if expected not in norm(phone):
                    raise AssertionError(
                        f"phone preview must show the staged proposal too: {phone!r}"
                    )
                print("[OK] Staged proposal supersedes the editor text in both previews")

                # 5. A manual edit clears the staged proposal and the previews
                #    follow the edited editor text again.
                await live_input.evaluate(
                    "el => { el.focus(); el.setSelectionRange(el.value.length, el.value.length); }"
                )
                await page.keyboard.type("X")
                edited = LONG_CAPTION + "X"

                await page.wait_for_function(
                    """(sel) => document.querySelectorAll(sel).length === 0""",
                    arg=PROPOSAL_PANEL,
                    timeout=3000,
                )
                if await page.locator(PROPOSAL_MARK).count() != 0:
                    raise AssertionError(
                        "manual edit must clear the '(propozycja)' header suffix"
                    )
                edited_live = await wait_for_text(
                    live_text,
                    lambda t: collapsed(edited) in norm(t),
                    timeout_s=2.0,
                    label="live preview after manual edit",
                )
                proposal_head = collapsed(proposal_caption)[:40]
                if proposal_head != collapsed(edited)[:40] and proposal_head in norm(edited_live):
                    raise AssertionError(
                        f"live preview kept the stale proposal text: {edited_live!r}"
                    )
                phone = await text_of(phone_text, "phone preview after manual edit")
                if collapsed(edited) not in norm(phone):
                    raise AssertionError(
                        f"phone preview must follow the edited editor text: {phone!r}"
                    )
                print("[OK] Manual edit cleared the staged proposal and both previews follow the editor")

                await context.close()
            finally:
                await browser.close()

        print("CAPTION PREVIEW UI CHECKS PASSED")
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
