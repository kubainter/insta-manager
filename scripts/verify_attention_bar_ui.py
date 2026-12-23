"""Pipeline attention bar UI acceptance check (Plan 071).

Isolated throwaway uvicorn + temp DB + Playwright:

- a ready-for-review card, a candidate above the priority threshold and a post
  with `last_generation_error` surface as chips on the Pipeline attention bar;
- "Szczegóły" expands the list with the card title, candidate title and error;
- clicking the ready card item activates it and switches to Copywriter;
- clicking the candidates chip switches to the Candidates tab;
- the bar hides itself once nothing needs attention;
- at 390 px the bar has no horizontal overflow, buttons are >= 44 px tall and
  every label stays at or above the 11 px font floor.

Prints exactly `ATTENTION BAR UI CHECKS PASSED` on success.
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


def seed_card(base_url: str, title: str) -> dict:
    resp = httpx.post(
        f"{base_url}/api/kanban",
        json={"title": title, "status": "ideas", "draft_notes": "Notatki do karty testowej."},
        headers=operator_headers(),
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to seed card: HTTP {resp.status_code}: {resp.text[:200]}")
    return resp.json()


def update_post_via_api(base_url: str, post_id: str, payload: dict) -> dict:
    resp = httpx.put(
        f"{base_url}/api/posts/{post_id}",
        json=payload,
        headers=operator_headers(),
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"PUT /api/posts/{post_id} failed: HTTP {resp.status_code}: {resp.text[:200]}"
        )
    return resp.json()


def seed_candidate_in_db(db_path: Path, title: str) -> str:
    """Seeds a high-priority candidate straight into the temp DB (never publisher.db)."""
    os.environ["PUBLISHER_DB"] = str(db_path)
    from core.db import init_db, upsert_candidate
    from core.models import ContentCandidate, EvidenceItem

    init_db(db_path)
    candidate = ContentCandidate(
        source_type="crowdfunding",
        source_ref="gf:attention-ui-candidate",
        source_url="https://example.com/attention-ui-candidate",
        title=title,
        evidence_items=[
            EvidenceItem(text="Kampania ma 240% finansowania.", source_label="brief")
        ],
        game_name="Test Campaign",
        relation_to_shelf="external",
        suggested_angle="CROWDFUNDING_PICK",
        urgency="high",
        confidence_score=0.85,
        editorial_priority=80,
        time_sensitivity="urgent_48h",
        dedupe_key="attention-ui-candidate",
    )
    stored, _created = upsert_candidate(candidate, db_path=db_path)
    return stored.id


def clear_attention_items(db_path: Path, ready_post_id: str, error_post_id: str, candidate_id: str) -> None:
    os.environ["PUBLISHER_DB"] = str(db_path)
    from core.db import update_candidate_fields, update_post
    from core.models import PostUpdate

    update_post(
        ready_post_id,
        PostUpdate(handoff_state=None, operator_note=None),
        db_path=db_path,
    )
    update_post(error_post_id, PostUpdate(insights={}), db_path=db_path)
    update_candidate_fields(
        candidate_id,
        {"status": "rejected", "rejection_reason": "off_brand"},
        db_path=db_path,
    )


async def login(page, username: str, token: str, base_url: str) -> None:
    await page.goto(f"{base_url}/", wait_until="networkidle")
    await page.locator('[data-testid="login-username-input"]').fill(username)
    await page.locator('[data-testid="login-token-input"]').fill(token)
    await page.locator('[data-testid="login-submit-btn"]').click()
    await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)


async def active_project_bar(page) -> dict:
    return await page.evaluate(
        """() => {
          const header = document.querySelector('header');
          const bar = header ? header.nextElementSibling : null;
          if (!bar) return { visible: false, text: '' };
          const text = bar.textContent || '';
          return {
            visible: text.includes('Aktywny projekt') && bar.getBoundingClientRect().height > 0,
            text,
          };
        }"""
    )


async def bar_metrics(page) -> dict:
    return await page.evaluate(
        """() => {
          const bar = document.querySelector('[data-testid="attention-bar"]');
          if (!bar) return { missing: true };
          const rect = bar.getBoundingClientRect();
          const clientW = document.documentElement.clientWidth;
          const buttons = Array.from(bar.querySelectorAll('button')).map((btn) => {
            const r = btn.getBoundingClientRect();
            return {
              label: (btn.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 40),
              height: r.height,
              right: r.right,
            };
          });
          const smallFonts = [];
          const walker = document.createTreeWalker(bar, NodeFilter.SHOW_TEXT);
          const seen = new Set();
          let node;
          while ((node = walker.nextNode())) {
            if (!node.nodeValue || !node.nodeValue.trim()) continue;
            const el = node.parentElement;
            if (!el || seen.has(el)) continue;
            seen.add(el);
            const fs = parseFloat(window.getComputedStyle(el).fontSize || '0');
            if (fs > 0 && fs < 11) smallFonts.push(`${(el.innerText || '').trim().slice(0, 30)}:${fs}px`);
          }
          return {
            missing: false,
            barRight: rect.right,
            clientW,
            scrollW: document.body.scrollWidth,
            bodyOverflow: document.body.scrollWidth > clientW + 1,
            buttons,
            smallFonts,
          };
        }"""
    )


async def run_check() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_attention_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_attention_exp_")
    test_db = Path(tmp_db_dir) / "attention_publisher.db"

    candidate_title = "Kandydat attention UI: kampania solo"
    candidate_id = seed_candidate_in_db(test_db, candidate_title)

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

        ready_title = "Attention UI: karta gotowa do przeglądu"
        ready_card = seed_card(base_url, ready_title)
        ready_post_id = ready_card["post"]["id"]
        update_post_via_api(
            base_url,
            ready_post_id,
            {"handoff_state": "ready_for_review", "operator_note": "Sprawdź hook przed publikacją"},
        )

        error_title = "Attention UI: karta z błędem generacji"
        error_card = seed_card(base_url, error_title)
        error_post_id = error_card["post"]["id"]
        error_text = "LLM niedostępny — użyto szablonu"
        update_post_via_api(
            base_url,
            error_post_id,
            {
                "insights": {
                    "last_generation_error": error_text,
                    "last_generation_error_at": "2026-12-23T10:00:00+00:00",
                }
            },
        )

        api_body = httpx.get(
            f"{base_url}/api/pipeline/attention",
            headers={"Authorization": f"Bearer {OPERATOR_TOKEN}"},
            timeout=10.0,
        )
        if api_body.status_code != 200:
            raise AssertionError(
                f"GET /api/pipeline/attention failed: HTTP {api_body.status_code}: {api_body.text[:200]}"
            )
        api_counts = api_body.json()["counts"]
        if api_counts != {
            "ready_for_review": 1,
            "blocked": 0,
            "candidates_above_threshold": 1,
            "generation_errors": 1,
            "total": 3,
        }:
            raise AssertionError(f"Unexpected attention API counts: {api_counts}")

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                context = await browser.new_context(viewport={"width": 1280, "height": 900})
                page = await context.new_page()
                await login(page, "operator", OPERATOR_TOKEN, base_url)

                # 1. Bar is visible with the three chips (no blocked chip).
                bar = page.locator('[data-testid="attention-bar"]')
                await bar.wait_for(state="visible", timeout=10000)
                ready_chip = page.locator('[data-testid="attention-chip-ready"]')
                cand_chip = page.locator('[data-testid="attention-chip-candidates"]')
                err_chip = page.locator('[data-testid="attention-chip-errors"]')
                for chip, expected in (
                    (ready_chip, "Do przeglądu: 1"),
                    (cand_chip, "Kandydaci ≥ progu: 1"),
                    (err_chip, "Błędy generacji: 1"),
                ):
                    await chip.wait_for(state="visible", timeout=5000)
                    chip_text = (await chip.inner_text()).strip()
                    if expected not in chip_text:
                        raise AssertionError(f"Chip text {chip_text!r} lacks {expected!r}")
                if await page.locator('[data-testid="attention-chip-blocked"]').count() != 0:
                    raise AssertionError("Blocked chip rendered although counts.blocked is 0")

                # 2. "Szczegóły" expands the list with card, candidate and error rows.
                await page.locator('[data-testid="attention-toggle"]').click()
                attention_list = page.locator('[data-testid="attention-list"]')
                await attention_list.wait_for(state="visible", timeout=5000)
                list_text = (await attention_list.inner_text()).strip()
                for expected in (ready_title, candidate_title, error_title, error_text):
                    if expected not in list_text:
                        raise AssertionError(f"Attention list lacks {expected!r}: {list_text[:300]!r}")

                # 3. Clicking the ready card item activates it and opens Copywriter.
                await attention_list.get_by_role("button", name=ready_title).first.click()
                await page.wait_for_selector("#tabpanel-copy", timeout=10000)
                if await page.locator("#tab-copy").get_attribute("aria-selected") != "true":
                    raise AssertionError("Copywriter tab did not become active after clicking attention card")
                bar_state = await active_project_bar(page)
                if not bar_state["visible"] or ready_title not in bar_state["text"]:
                    raise AssertionError(
                        f"Active project bar does not show the ready card: {bar_state['text'][:200]!r}"
                    )

                # 4. Back on Pipeline, the candidates chip switches to Candidates.
                await page.click("#tab-kanban")
                await page.wait_for_selector("#tabpanel-kanban", timeout=10000)
                await page.locator('[data-testid="attention-chip-candidates"]').click()
                await page.wait_for_selector("#tabpanel-candidates", timeout=10000)
                if await page.locator("#tab-candidates").get_attribute("aria-selected") != "true":
                    raise AssertionError("Candidates tab did not become active after clicking candidates chip")

                # 5. Mobile 390 px: no horizontal overflow, 44 px buttons, 11 px font floor.
                await page.click("#tab-kanban")
                await page.wait_for_selector("#tabpanel-kanban", timeout=10000)
                await page.set_viewport_size({"width": 390, "height": 844})
                await page.reload(wait_until="networkidle")
                await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)
                await page.locator('[data-testid="attention-bar"]').wait_for(state="visible", timeout=10000)
                await page.locator('[data-testid="attention-toggle"]').click()
                await page.locator('[data-testid="attention-list"]').wait_for(state="visible", timeout=5000)
                metrics = await bar_metrics(page)
                if metrics.get("missing"):
                    raise AssertionError("Attention bar disappeared at 390 px")
                if metrics["bodyOverflow"] or metrics["scrollW"] > metrics["clientW"] + 1:
                    raise AssertionError(
                        f"Horizontal overflow at 390 px: {metrics['scrollW']}>{metrics['clientW']}"
                    )
                if metrics["barRight"] > metrics["clientW"] + 1:
                    raise AssertionError(
                        f"Attention bar extends past viewport: right={metrics['barRight']} clientW={metrics['clientW']}"
                    )
                too_small = [
                    f"{b['label']}:{b['height']:.1f}px"
                    for b in metrics["buttons"]
                    if b["height"] < 43.5
                ]
                if too_small:
                    raise AssertionError(f"Buttons under 44 px at 390 px: {', '.join(too_small)}")
                if metrics["smallFonts"]:
                    raise AssertionError(f"Fonts under 11 px: {', '.join(metrics['smallFonts'])}")

                # 6. Once nothing needs attention the bar hides itself.
                clear_attention_items(test_db, ready_post_id, error_post_id, candidate_id)
                await page.reload(wait_until="networkidle")
                await page.wait_for_selector('[data-app-ready="true"]', timeout=15000)
                await page.wait_for_timeout(800)
                if await page.locator('[data-testid="attention-bar"]').count() != 0:
                    raise AssertionError("Attention bar still rendered with zero attention items")

                await context.close()
            finally:
                await browser.close()

        print("ATTENTION BAR UI CHECKS PASSED")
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
