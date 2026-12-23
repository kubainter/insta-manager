"""Copy validation feedback acceptance check (Plan 063).

Isolated throwaway uvicorn + temp DB + Playwright, agent session:

- generateHooks on notes containing a blacklisted phrase ("nutką nostalgii")
  returns 400 and shows the amber validation message AND a toast;
- the generation status does not stay stuck (button returns to idle, status
  node removed);
- agent LLM quota `used` (GET /api/auth/me) is unchanged before/after the
  rejected attempt — no LLM call was attempted, so no quota slot may be spent.

Runs fully offline: the LLM provider chain points at an unreachable local
Ollama port, so any accidental network/LLM attempt would fail loudly.
Prints exactly `COPY VALIDATION UI CHECKS PASSED` on success.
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

BANNED_PHRASE = "nutką nostalgii"
BANNED_NOTES = (
    "Ta partia miała w sobie nutką nostalgii, bo pierwszy raz od lat "
    "usiedliśmy przy stole w pełnym składzie."
)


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
            "title": "Copy validation quota check",
            "status": "ideas",
            "draft_notes": "Wstępne notatki do karty testowej.",
        },
        headers={"Authorization": f"Bearer {OPERATOR_TOKEN}"},
        timeout=5.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to seed card: HTTP {resp.status_code}: {resp.text[:200]}")
    return str(resp.json()["id"])


def agent_llm_used(base_url: str) -> int:
    resp = httpx.get(
        f"{base_url}/api/auth/me",
        headers={"Authorization": f"Bearer {AGENT_TOKEN}"},
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Agent /api/auth/me failed: HTTP {resp.status_code}: {resp.text[:200]}")
    body = resp.json()
    if body.get("role") != "agent":
        raise RuntimeError(f"Expected agent role, got: {body.get('role')!r}")
    quotas = body.get("quotas") or {}
    llm = quotas.get("llm") or {}
    if "used" not in llm:
        raise RuntimeError(f"quotas.llm.used missing from /api/auth/me: {body}")
    return int(llm["used"])


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_copyval_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_copyval_exp_")
    test_db = Path(tmp_db_dir) / "copy_validation_publisher.db"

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
                await notes.fill(BANNED_NOTES)

                used_before = agent_llm_used(base_url)

                generate_btn = page.locator('[data-testid="generate-hooks-btn"]')
                await generate_btn.wait_for(state="visible", timeout=5000)
                if await generate_btn.is_disabled():
                    raise AssertionError("generate-hooks-btn is disabled for valid word count")
                await generate_btn.click()

                # 1. Amber inline validation message appears with the blocked phrase.
                validation = page.locator(
                    "#tabpanel-copy div.text-amber-400", has_text=BANNED_PHRASE
                ).first
                await validation.wait_for(state="visible", timeout=10000)
                validation_text = (await validation.inner_text()).strip()
                if "banał" not in validation_text:
                    raise AssertionError(f"Validation message lacks block explanation: {validation_text!r}")

                # 2. Toast parity — the same message also surfaces as a toast.
                toast = page.locator(
                    'div[role="status"][aria-live="polite"]', has_text=BANNED_PHRASE
                ).first
                await toast.wait_for(state="visible", timeout=5000)
                toast_text = (await toast.inner_text()).strip()
                if "Wykryto pusty banał" not in toast_text:
                    raise AssertionError(f"Toast text mismatch: {toast_text!r}")

                # 3. Generation status is not stuck: status node removed, button idle again.
                await page.wait_for_function(
                    """() => {
                        const btn = document.querySelector('[data-testid="generate-hooks-btn"]');
                        const status = document.querySelector('[data-testid="generation-status"]');
                        return !!btn && !btn.disabled && !status
                            && btn.innerText.includes('Generuj 4 hooki');
                    }""",
                    timeout=10000,
                )
                if await page.locator('[data-testid="generation-status"]').count() != 0:
                    raise AssertionError("generation-status remained visible after rejected request")
                if await page.locator('[data-testid="compose-caption-btn"]').count() != 0:
                    raise AssertionError("Hook selection grid rendered despite rejected notes")

                # 4. Rejected request never consumed an agent LLM quota slot.
                used_after = agent_llm_used(base_url)
                if used_after != used_before:
                    raise AssertionError(
                        f"Rejected notes consumed LLM quota: used {used_before} -> {used_after}"
                    )

                await context.close()
            finally:
                await browser.close()

        print("COPY VALIDATION UI CHECKS PASSED")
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
