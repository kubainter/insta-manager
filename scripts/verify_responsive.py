"""Automated responsive, touch-target, and keyboard verification matrix (Plan 004).

Spawns an isolated uvicorn instance on a free localhost port with a throwaway
SQLite DB and export directory, seeds a sample Kanban card, and verifies five
viewports plus keyboard tab navigation via Playwright.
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
from dataclasses import dataclass
from pathlib import Path

import httpx
from playwright.async_api import async_playwright

MUTATING_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


@dataclass(frozen=True)
class ViewportSpec:
    name: str
    width: int
    height: int
    touch: bool


VIEWPORTS: tuple[ViewportSpec, ...] = (
    ViewportSpec("mobile", 390, 844, touch=True),
    ViewportSpec("tablet", 768, 1024, touch=True),
    ViewportSpec("small laptop", 1024, 768, touch=False),
    ViewportSpec("laptop", 1280, 800, touch=False),
    ViewportSpec("wide desktop", 1920, 1080, touch=False),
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
            if resp.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"Server at {base_url} did not become ready within {timeout_s}s")


def seed_sample_card(base_url: str) -> str:
    """Create a sample Kanban card so card controls and move <select> are verified."""
    last_status = None
    for _ in range(20):
        resp = httpx.post(
            f"{base_url}/api/kanban",
            json={
                "title": "Responsive Matrix Verification Card",
                "status": "ideas",
                "draft_notes": "Krótka notatka do weryfikacji responsywności kart Kanban.",
            },
            headers=MUTATING_HEADERS,
            timeout=5.0,
        )
        last_status = resp.status_code
        if resp.status_code == 200:
            return str(resp.json()["id"])
        time.sleep(0.5)
    raise RuntimeError(f"Failed to seed sample Kanban card (last HTTP {last_status})")


VIEWPORT_EVAL_JS = """
({ isTouch }) => {
  const isVisible = (el) => {
    if (!el || !el.isConnected) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };

  const labelFor = (el) => {
    const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
    const aria = el.getAttribute('aria-label') || '';
    const title = el.getAttribute('title') || '';
    const tag = el.tagName.toLowerCase();
    const label = aria || text || title || el.id || el.className.toString().slice(0, 40);
    return `${tag}(${label.slice(0, 45)})`;
  };

  // 1. Horizontal overflow
  const bodyScrollW = document.body.scrollWidth;
  const clientW = document.documentElement.clientWidth;
  const overflow = bodyScrollW > clientW;

  // 2. Active tab count
  const activeTabs = Array.from(document.querySelectorAll('[role="tab"][aria-selected="true"]')).filter(isVisible);

  // 3. Visible tabpanel count
  const visiblePanels = Array.from(document.querySelectorAll('[role="tabpanel"]')).filter(isVisible);

  // 4. Button target heights (24px floor everywhere; 36px on touch unless explicit inline-icon exception)
  const minBtnHeight = isTouch ? 36 : 24;
  const smallButtons = [];
  for (const btn of document.querySelectorAll('button')) {
    if (!isVisible(btn)) continue;
    const rect = btn.getBoundingClientRect();
    if (rect.height < 24) {
      smallButtons.push(`${labelFor(btn)}:${rect.height.toFixed(1)}px<24px`);
    } else if (isTouch && rect.height < minBtnHeight) {
      // Allow documented inline icon exception only if explicitly marked
      if (btn.dataset.touchException === 'inline-icon') continue;
      smallButtons.push(`${labelFor(btn)}:${rect.height.toFixed(1)}px<36px`);
    }
  }

  // 5. Minimum font-size floor (11px) for visible text-bearing elements
  const smallFonts = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const checkedEls = new Set();
  let node;
  while ((node = walker.nextNode())) {
    if (!node.nodeValue || !node.nodeValue.trim()) continue;
    const el = node.parentElement;
    if (!el || checkedEls.has(el) || !isVisible(el)) continue;
    checkedEls.add(el);
    if (el.getAttribute('aria-hidden') === 'true' || el.dataset.decorative === 'true') continue;
    const fs = parseFloat(window.getComputedStyle(el).fontSize || '0');
    if (fs > 0 && fs < 11) {
      smallFonts.push(`${labelFor(el)}:${fs.toFixed(1)}px`);
    }
  }

  // 6. Header overlap with first visible main heading
  let headerOverlap = false;
  let headerOverlapDetail = '';
  const header = document.querySelector('header');
  const main = document.querySelector('main');
  if (header && main && isVisible(header)) {
    const hRect = header.getBoundingClientRect();
    const headings = Array.from(main.querySelectorAll('h1, h2, h3')).filter(isVisible);
    if (headings.length > 0) {
      const firstH = headings[0].getBoundingClientRect();
      // Sticky header should not cover the entire or top half of the first heading
      if (firstH.bottom <= hRect.bottom || firstH.top < hRect.bottom - 4) {
        headerOverlap = true;
        headerOverlapDetail = `header.bottom=${hRect.bottom.toFixed(1)} vs heading.top=${firstH.top.toFixed(1)}`;
      }
    }
  }

  return {
    bodyScrollW,
    clientW,
    overflow,
    activeTabCount: activeTabs.length,
    visiblePanelCount: visiblePanels.length,
    smallButtons: smallButtons.slice(0, 8),
    smallButtonCount: smallButtons.length,
    smallFonts: smallFonts.slice(0, 8),
    smallFontCount: smallFonts.length,
    headerOverlap,
    headerOverlapDetail,
    coarsePointer: window.matchMedia('(pointer: coarse)').matches,
  };
}
"""


async def check_keyboard_and_controls(page, card_id: str) -> list[str]:
    """Run Plan 004 Step 3 keyboard and Kanban move-select checks."""
    failures: list[str] = []

    # 1. Focus active tab and test ArrowRight
    active_tab = page.locator('[role="tab"][aria-selected="true"]').first
    await active_tab.focus()
    initial_id = await active_tab.get_attribute("id")

    # Verify focus-visible outline on focused tab (via keyboard Tab/Arrow)
    await page.keyboard.press("ArrowRight")
    await page.wait_for_timeout(150)

    next_active = page.locator('[role="tab"][aria-selected="true"]').first
    next_id = await next_active.get_attribute("id")
    if next_id == initial_id:
        failures.append(f"ArrowRight did not change active tab (remained {initial_id})")

    focused_id = await page.evaluate("() => document.activeElement?.id || ''")
    if focused_id != next_id:
        failures.append(f"ArrowRight did not move focus to active tab (focused={focused_id}, active={next_id})")

    outline_info = await page.evaluate(
        """() => {
          const el = document.activeElement;
          if (!el) return { style: 'none', width: 0 };
          const cs = window.getComputedStyle(el);
          return { style: cs.outlineStyle, width: parseFloat(cs.outlineWidth || '0') };
        }"""
    )
    if outline_info["style"] == "none" or outline_info["width"] <= 0:
        failures.append(f"No focus-visible outline on active tab after keyboard nav: {outline_info}")

    # 2. Press End and Home
    all_tabs = page.locator('[role="tab"]')
    tab_count = await all_tabs.count()
    first_tab_id = await all_tabs.first.get_attribute("id")
    last_tab_id = await all_tabs.nth(tab_count - 1).get_attribute("id")

    await page.keyboard.press("End")
    await page.wait_for_timeout(150)
    end_active_id = await page.locator('[role="tab"][aria-selected="true"]').first.get_attribute("id")
    if end_active_id != last_tab_id:
        failures.append(f"End key selected {end_active_id}, expected {last_tab_id}")

    await page.keyboard.press("Home")
    await page.wait_for_timeout(150)
    home_active_id = await page.locator('[role="tab"][aria-selected="true"]').first.get_attribute("id")
    if home_active_id != first_tab_id:
        failures.append(f"Home key selected {home_active_id}, expected {first_tab_id}")

    # 3. Verify card move <select>, explicit stage buttons, and keyboard details toggle on Kanban tab
    card_el = page.locator(f"[data-card-id='{card_id}']")
    move_select = card_el.locator("select")
    if await move_select.count() < 1:
        failures.append(f"No move <select> found on Kanban card {card_id}")

    prev_btn = card_el.locator("[data-testid='card-step-prev']")
    next_btn = card_el.locator("[data-testid='card-step-next']")
    if await prev_btn.count() < 1 or await next_btn.count() < 1:
        failures.append(f"Missing explicit non-DnD stage buttons on Kanban card {card_id}")

    toggle_btn = card_el.locator("[data-testid='card-toggle-details']")
    if await toggle_btn.count() < 1:
        failures.append(f"Missing details toggle button on Kanban card {card_id}")
    else:
        await toggle_btn.focus()
        before_expanded = await toggle_btn.get_attribute("aria-expanded")
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(150)
        after_expanded = await toggle_btn.get_attribute("aria-expanded")
        if before_expanded != "false" or after_expanded != "true":
            failures.append(
                f"Details toggle Enter did not expand (before={before_expanded}, after={after_expanded})"
            )
        # Collapse back
        await page.keyboard.press("Space")
        await page.wait_for_timeout(150)

    return failures


async def run_matrix() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_resp_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_resp_exp_")
    test_db = Path(tmp_db_dir) / "responsive_publisher.db"

    env = {
        **os.environ,
        "PUBLISHER_DB": str(test_db),
        "PUBLISHER_EXPORT_DIR": tmp_export_dir,
        "RADAR_AUTOPOPULATE_ENABLED": "0",
        "AGY_ENABLED": "0",
        "BOTEX_ENABLED": "0",
        "DEVIN_LOCAL_ENABLED": "0",
        "PUBLISHER_DISABLE_DOTENV": "1",
    }

    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    any_failed = False
    try:
        wait_for_server(base_url)
        card_id = seed_sample_card(base_url)

        print(f"Responsive Verification Matrix ({base_url}, temp DB, card_id={card_id})")
        print("-" * 92)

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                for vp in VIEWPORTS:
                    context = await browser.new_context(
                        viewport={"width": vp.width, "height": vp.height},
                        has_touch=vp.touch,
                        is_mobile=vp.touch,
                    )
                    page = await context.new_page()
                    await page.goto(f"{base_url}/", wait_until="networkidle")
                    await page.wait_for_selector(f"[data-card-id='{card_id}']", timeout=8000)

                    res = await page.evaluate(VIEWPORT_EVAL_JS, {"isTouch": vp.touch})
                    issues: list[str] = []

                    if res["overflow"]:
                        issues.append(f"overflow({res['bodyScrollW']}>{res['clientW']})")
                    if res["activeTabCount"] != 1:
                        issues.append(f"activeTabs={res['activeTabCount']}")
                    if res["visiblePanelCount"] != 1:
                        issues.append(f"visiblePanels={res['visiblePanelCount']}")
                    if res["smallButtonCount"] > 0:
                        issues.append(
                            f"smallButtons({res['smallButtonCount']}): {', '.join(res['smallButtons'])}"
                        )
                    if res["smallFontCount"] > 0:
                        issues.append(
                            f"smallFonts({res['smallFontCount']}): {', '.join(res['smallFonts'])}"
                        )
                    if res["headerOverlap"]:
                        issues.append(f"headerOverlap({res['headerOverlapDetail']})")

                    status = "PASS" if not issues else "FAIL"
                    if issues:
                        any_failed = True
                    mode = "touch" if vp.touch else "desktop"
                    summary = "ok" if not issues else "; ".join(issues)
                    print(
                        f"[{status}] {vp.name:<13} {vp.width:>4}x{vp.height:<4} ({mode:<7}) | "
                        f"w={res['bodyScrollW']}/{res['clientW']} | {summary}"
                    )

                    if vp.name == "laptop":
                        kb_issues = await check_keyboard_and_controls(page, card_id)
                        if kb_issues:
                            any_failed = True
                            print(f"[FAIL] keyboard/controls ({vp.name}): {'; '.join(kb_issues)}")
                        else:
                            print(
                                f"[PASS] keyboard/controls ({vp.name}): "
                                "ArrowRight/Home/End + focus-visible + card move <select>"
                            )

                    await context.close()
            finally:
                await browser.close()

        print("-" * 92)
        print("Manual verification checklist (cannot be judged purely by automation):")
        print("  - Mobile/tablet: vertical scroll works without accidental horizontal panning.")
        print("  - Touch scroll over Kanban does not accidentally drag cards; move <select> works.")
        print("  - Studio sliders are operable by touch; modals fit small height & close on Escape.")
        print("  - Wide desktop (1920px): cards and text stay within a readable measure.")
        return 1 if any_failed else 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        shutil.rmtree(tmp_db_dir, ignore_errors=True)
        shutil.rmtree(tmp_export_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_matrix()))
