"""Agent brief discoverability acceptance check (Plan 062).

Isolated throwaway uvicorn + temp DB + Playwright:

- admin with an active persona and no approved brief sees the amber
  "no approved brief" banner in the Persona tab;
- agent `GET /api/persona/agent-brief` returns `{"exists": false, "hint": ...}`;
- after the operator generates + approves a brief via the admin API the banner
  disappears and the agent endpoint returns the approved brief payload.
"""

from __future__ import annotations

import asyncio
import json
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

EXPECTED_HINT = (
    "Brak zatwierdzonego briefu persony — operator musi go wygenerować "
    "i zatwierdzić w konsoli Persony."
)

BANNER_TEXT = "Brak zatwierdzonego briefu dla aktywnej persony — agent pisze bez persony."

# Minimal production-shaped persona profile used to seed the active version.
LEGACY_PROFILE = {
    "style_summary": "Pisze krótko, z suchym humorem i konkretem.",
    "tone_traits": ["suchy humor", "konkret"],
    "emoji_usage": "Rzadko, maksymalnie jedno emoji na post.",
    "sentence_style": "Krótkie zdania, bez dygresji.",
    "signature_phrases": ["no i git gra"],
    "do": ["zaczynaj od konkretnej sytuacji"],
    "dont": ["nie używaj superlatywów"],
}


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


def _agent_headers() -> dict:
    return {"Authorization": f"Bearer {AGENT_TOKEN}"}


def seed_active_persona(base_url: str) -> None:
    resp = httpx.post(
        f"{base_url}/api/persona/import-legacy",
        headers=_admin_headers(),
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"Failed to import legacy persona: HTTP {resp.status_code}: {resp.text[:200]}"
        )


def agent_brief(base_url: str) -> dict:
    resp = httpx.get(
        f"{base_url}/api/persona/agent-brief",
        headers=_agent_headers(),
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"Agent brief read failed: HTTP {resp.status_code}: {resp.text[:200]}"
        )
    return resp.json()


def generate_and_approve_brief(base_url: str) -> None:
    gen = httpx.post(
        f"{base_url}/api/persona/briefs/generate",
        headers=_admin_headers(),
        timeout=10.0,
    )
    if gen.status_code != 200:
        raise RuntimeError(f"Brief generate failed: HTTP {gen.status_code}: {gen.text[:200]}")
    draft_id = gen.json()["id"]
    approve = httpx.post(
        f"{base_url}/api/persona/briefs/{draft_id}/approve",
        headers=_admin_headers(),
        timeout=10.0,
    )
    if approve.status_code != 200:
        raise RuntimeError(
            f"Brief approve failed: HTTP {approve.status_code}: {approve.text[:200]}"
        )


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_brief_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_brief_exp_")
    tmp_persona_dir = tempfile.mkdtemp(prefix="insta_brief_persona_")
    test_db = Path(tmp_db_dir) / "brief_publisher.db"
    persona_file = Path(tmp_persona_dir) / "persona.json"
    persona_file.write_text(json.dumps(LEGACY_PROFILE, ensure_ascii=False), encoding="utf-8")

    env = {
        **os.environ,
        "PUBLISHER_DB": str(test_db),
        "PUBLISHER_EXPORT_DIR": tmp_export_dir,
        "PUBLISHER_DISABLE_DOTENV": "1",
        "PERSONA_PATH": str(persona_file),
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
        seed_active_persona(base_url)

        # 1. Agent side, before approval: exists:false + machine-readable hint.
        body = agent_brief(base_url)
        if body.get("exists") is not False:
            raise AssertionError(f"Expected exists:false before approval, got: {body}")
        if body.get("hint") != EXPECTED_HINT:
            raise AssertionError(f"Unexpected hint payload: {body.get('hint')!r}")
        if set(body) != {"exists", "hint"}:
            raise AssertionError(f"Unexpected keys in empty agent-brief payload: {sorted(body)}")

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                operator_context = await browser.new_context(viewport={"width": 1280, "height": 800})
                operator_page = await operator_context.new_page()

                await login(operator_page, "operator", OPERATOR_TOKEN, base_url)

                # The persona/brief console lives in the Copywriter tab.
                await operator_page.locator("#tab-copy").click()
                await operator_page.wait_for_selector("#tabpanel-copy", timeout=10000)

                # 2. Admin side, no approved brief -> amber banner visible.
                banner = operator_page.locator('[data-testid="brief-missing-banner"]')
                await banner.wait_for(state="visible", timeout=15000)
                banner_text = (await banner.inner_text()).strip()
                if BANNER_TEXT not in banner_text:
                    raise AssertionError(f"Banner text mismatch: {banner_text!r}")

                # The banner link scrolls/focuses the brief console.
                await operator_page.locator('[data-testid="brief-missing-banner-link"]').click()
                console = operator_page.locator("#agent-brief-console")
                if await console.count() == 0:
                    raise AssertionError("Brief console (#agent-brief-console) is not rendered")
                generate_btn = operator_page.locator('[data-testid="brief-generate-btn"]')
                await generate_btn.wait_for(state="visible", timeout=5000)

                # 3. Operator generates + approves through the admin API.
                generate_and_approve_brief(base_url)

                # 4. Admin side after approval: banner disappears.
                await operator_page.reload(wait_until="networkidle")
                await operator_page.wait_for_selector('[data-app-ready="true"]', timeout=15000)
                await operator_page.locator("#tab-copy").click()
                await operator_page.wait_for_selector("#tabpanel-copy", timeout=10000)
                await operator_page.locator('[data-testid="brief-missing-banner"]').wait_for(
                    state="hidden", timeout=10000
                )
                if await operator_page.locator('[data-testid="brief-missing-banner"]').count() != 0:
                    raise AssertionError("Banner remained visible after brief approval")
                chip = operator_page.locator('[data-testid="brief-status-chip"]')
                await chip.wait_for(state="visible", timeout=5000)
                chip_text = (await chip.inner_text()).strip()
                if "zatwierdzony" not in chip_text:
                    raise AssertionError(f"Brief status chip not approved: {chip_text!r}")

                # 5. Agent side after approval: approved brief payload, no hint.
                body = agent_brief(base_url)
                if body.get("exists") is not True:
                    raise AssertionError(f"Expected exists:true after approval, got: {body}")
                if body.get("persona_version_no") != 1:
                    raise AssertionError(f"Unexpected persona_version_no: {body.get('persona_version_no')}")
                if body.get("stale") is not False:
                    raise AssertionError(f"Expected stale:false, got: {body.get('stale')}")
                if "hint" in body:
                    raise AssertionError("Hint must not appear once an approved brief exists")
                if "no i git gra" in json.dumps(body, ensure_ascii=False):
                    raise AssertionError("Signature phrase leaked into the agent brief payload")

                await operator_context.close()
            finally:
                await browser.close()

        print("BRIEF GUIDANCE CHECKS PASSED")
        return 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        shutil.rmtree(tmp_db_dir, ignore_errors=True)
        shutil.rmtree(tmp_export_dir, ignore_errors=True)
        shutil.rmtree(tmp_persona_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_check()))
