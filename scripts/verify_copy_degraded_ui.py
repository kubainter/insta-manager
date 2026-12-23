"""Copy degraded-generation feedback acceptance check (Plan 066).

Isolated throwaway uvicorn + temp DB + Playwright, agent session, dead LLM
provider chain (Ollama pointed at an unreachable local port):

- clicking "Generuj 4 hooki" on valid notes returns 200 with `degraded: true`,
  `engine: "template-fallback"` and a short `generation_error`;
- the deterministic template hooks still render (4 hook cards);
- a toast tells the user the LLM was unavailable and the quota was refunded;
- agent LLM quota `used` (GET /api/auth/me) is unchanged before/after — the
  consumed slot is refunded because no provider answered;
- the active post records `insights.last_generation_error` (plan 071 source).

Runs fully offline: no real LLM/network call is needed to pass.
Prints exactly `COPY DEGRADED UI CHECKS PASSED` on success.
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


def seed_card(base_url: str) -> tuple[str, str]:
    resp = httpx.post(
        f"{base_url}/api/kanban",
        json={
            "title": "Copy degraded quota check",
            "status": "ideas",
            "draft_notes": "Wstępne notatki do karty testowej.",
        },
        headers={"Authorization": f"Bearer {OPERATOR_TOKEN}"},
        timeout=5.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to seed card: HTTP {resp.status_code}: {resp.text[:200]}")
    body = resp.json()
    return str(body["id"]), str(body["post"]["id"])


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


def post_generation_error(base_url: str, post_id: str) -> str | None:
    resp = httpx.get(
        f"{base_url}/api/posts/{post_id}",
        headers={"Authorization": f"Bearer {AGENT_TOKEN}"},
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"GET /api/posts/{post_id} failed: HTTP {resp.status_code}")
    insights = resp.json().get("insights") or {}
    return insights.get("last_generation_error")


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_copydeg_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_copydeg_exp_")
    test_db = Path(tmp_db_dir) / "copy_degraded_publisher.db"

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
        card_id, post_id = seed_card(base_url)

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

                used_before = agent_llm_used(base_url)

                generate_btn = page.locator('[data-testid="generate-hooks-btn"]')
                await generate_btn.wait_for(state="visible", timeout=5000)
                if await generate_btn.is_disabled():
                    raise AssertionError("generate-hooks-btn is disabled for valid notes")

                async with page.expect_response(
                    lambda r: r.url.endswith("/api/copy/hooks") and r.request.method == "POST",
                    timeout=20000,
                ) as resp_info:
                    await generate_btn.click()
                response = await resp_info.value
                if response.status != 200:
                    raise AssertionError(
                        f"Degraded hooks must still answer 200, got HTTP {response.status}"
                    )
                data = await response.json()
                if data.get("degraded") is not True:
                    raise AssertionError(f"Expected degraded=true, got: {data.get('degraded')!r}")
                if data.get("engine") != "template-fallback":
                    raise AssertionError(f"Expected template-fallback engine, got: {data.get('engine')!r}")
                generation_error = str(data.get("generation_error") or "")
                if "quota zwrócona" not in generation_error:
                    raise AssertionError(f"Missing degraded generation_error: {generation_error!r}")

                # 1. The user is told the result came from the template fallback.
                toast = page.locator(
                    'div[role="status"][aria-live="polite"]', has_text="niedostępny"
                ).first
                await toast.wait_for(state="visible", timeout=10000)
                toast_text = (await toast.inner_text()).strip()
                if "szablon" not in toast_text:
                    raise AssertionError(f"Degraded toast lacks template hint: {toast_text!r}")

                # 2. Deterministic template hooks still render (4 hook cards).
                compose_btn = page.locator('[data-testid="compose-caption-btn"]')
                await compose_btn.wait_for(state="visible", timeout=10000)
                hook_cards = page.locator("#tabpanel-copy button:has(p.italic)")
                await hook_cards.first.wait_for(state="visible", timeout=5000)
                if await hook_cards.count() != 4:
                    raise AssertionError(
                        f"Expected 4 template hook cards, got {await hook_cards.count()}"
                    )
                for idx in range(4):
                    hook_text = (await hook_cards.nth(idx).inner_text()).strip()
                    if len(hook_text) < 5:
                        raise AssertionError(f"Hook card {idx} is empty: {hook_text!r}")

                # 3. Engine label surfaces the offline template fallback.
                engine_label = page.locator('[data-testid="copy-engine-status-text"]')
                await engine_label.wait_for(state="visible", timeout=5000)
                label_text = (await engine_label.inner_text()).strip()
                if "Szablon offline" not in label_text:
                    raise AssertionError(f"Engine label mismatch: {label_text!r}")

                # 4. Generation status does not stay stuck.
                await page.wait_for_function(
                    """() => {
                        const btn = document.querySelector('[data-testid="generate-hooks-btn"]');
                        const status = document.querySelector('[data-testid="generation-status"]');
                        return !!btn && !btn.disabled && !status;
                    }""",
                    timeout=10000,
                )

                # 5. Degraded generation refunded the consumed LLM slot.
                used_after = agent_llm_used(base_url)
                if used_after != used_before:
                    raise AssertionError(
                        f"Degraded generation spent LLM quota: used {used_before} -> {used_after}"
                    )

                # 6. The active post records the last generation error (post_id wiring).
                recorded = post_generation_error(base_url, post_id)
                if not recorded or "LLM niedostępny" not in recorded:
                    raise AssertionError(
                        f"post.insights.last_generation_error not recorded: {recorded!r}"
                    )

                await context.close()
            finally:
                await browser.close()

        print("COPY DEGRADED UI CHECKS PASSED")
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
