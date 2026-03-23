#!/usr/bin/env python3
"""
ITA Matrix flow based on Playwright codegen recording, with fixes for slow loads.

Problem with raw recorder output: it calls context.close() immediately after Search,
so the browser exits before Matrix finishes loading the calendar (often 30–120s when busy).

Run:
    python matrix_recorded_flow.py

Requires: pip install playwright && playwright install chromium
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

from playwright.sync_api import Playwright, sync_playwright, expect


# Prices often appear as plain numbers in the calendar grid (no currency symbol)
PRICE_RE = re.compile(
    r"(?:€|\$|£)\s?\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})?"
    r"|\b\d{3,5}(?:[.,]\d{3})?(?:[.,]\d{2})?\b"
)


def wait_for_calendar_ready(page, timeout_ms: int = 180_000) -> None:
    """Wait until we leave /search or spinner is gone and something useful is on screen."""
    page.wait_for_timeout(500)

    # Prefer URL change to calendar
    try:
        page.wait_for_url(
            re.compile(r".*matrix\.itasoftware\.com/(calendar|search).*"),
            timeout=min(30_000, timeout_ms),
        )
    except Exception:
        pass

    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        url = page.url
        body = page.locator("body").inner_text()

        # Loading spinner text / progress
        if "Calendar:" in body or "/calendar?" in url:
            # Wait until spinner is gone (heuristic: mat-progress-spinner or loading text)
            try:
                spin = page.locator("mat-progress-spinner, .mat-mdc-progress-spinner, [class*='spinner']")
                if spin.count() and spin.first.is_visible():
                    page.wait_for_timeout(2000)
                    continue
            except Exception:
                pass

            # Any price-like token or grid cell
            if PRICE_RE.search(body) and len(body) > 500:
                return
            # Sometimes only numbers in cells
            if re.search(r"\b\d{3,4}\b", body) and "Calendar" in body:
                return

        page.wait_for_timeout(1500)

    raise TimeoutError("Calendar did not become ready in time (Matrix may be overloaded).")


def extract_lowest_prices_sample(page, max_values: int = 20) -> list[float]:
    """Best-effort: pull numeric fares from visible text (not perfect but useful)."""
    text = page.locator("body").inner_text()
    values: list[float] = []
    for m in re.finditer(
        r"(?:€|\$|£)\s?(\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})?)|\b(\d{3,5})\b",
        text,
    ):
        g = m.group(1) or m.group(2)
        if not g:
            continue
        try:
            n = float(g.replace(",", "").replace(".", "", 1) if g.count(".") > 1 else g.replace(",", ""))
        except ValueError:
            continue
        if 50 < n < 50000:
            values.append(n)
    values = sorted(set(values))
    return values[:max_values]


def run(playwright: Playwright) -> None:
    Path("matrix_debug").mkdir(exist_ok=True)
    browser = playwright.chromium.launch(headless=False)
    context = browser.new_context(
        viewport={"width": 1280, "height": 900},
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
    )
    page = context.new_page()
    page.set_default_timeout(120_000)

    page.goto("https://matrix.itasoftware.com/search", wait_until="domcontentloaded")
    page.wait_for_timeout(2000)

    # Origin — simplified vs recorder (no Shift+click on label)
    page.locator("#mat-input-0").click()
    page.locator("#mat-input-0").fill("ZWE")
    page.keyboard.press("Enter")
    page.wait_for_timeout(800)

    # Destination
    page.locator("#mat-input-1").click()
    page.locator("#mat-input-1").fill("IST")
    page.wait_for_timeout(500)
    try:
        page.get_by_text(re.compile(r"Istanbul.*All|Istanbul, Turkey", re.I)).first.click(
            timeout=10_000
        )
    except Exception:
        page.keyboard.press("Enter")

    page.wait_for_timeout(500)

    # Calendar mode
    page.locator("#mat-select-value-3").click()
    page.get_by_text("See calendar of lowest fares").click()
    page.wait_for_timeout(500)

    # Start date (calendar picker)
    page.get_by_role("textbox", name="Start Date").click()
    page.get_by_role("button", name=re.compile(r"Next month", re.I)).click()
    page.get_by_role("button", name=re.compile(r"Apr 1", re.I)).click()
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)

    # Duration: use range "1-2" or single "2" — Matrix accepts both in calendar mode
    page.get_by_role("textbox", name=re.compile(r"Duration \(nights\)", re.I)).fill("1-2")

    # Cabin
    page.locator("#mat-select-value-2").click()
    page.get_by_text("Business class or higher").click()
    page.wait_for_timeout(300)

    # Extra stops → No limit (recorder used mat-select-value-1)
    page.locator("#mat-select-value-1").click()
    page.get_by_role("option", name="No limit").click()
    page.wait_for_timeout(300)

    # Search — critical: do NOT close until results load
    search_btn = page.get_by_role("button", name=re.compile(r"^Search$", re.I))
    expect(search_btn).to_be_enabled(timeout=60_000)
    search_btn.click()

    print("Search clicked; waiting for calendar (can take 1–3 minutes if Matrix is slow)...", flush=True)

    try:
        wait_for_calendar_ready(page, timeout_ms=180_000)
    except TimeoutError as e:
        print(e, file=sys.stderr)
        page.screenshot(path="matrix_debug/recorder_timeout.png", full_page=True)
        print("Saved matrix_debug/recorder_timeout.png", flush=True)
        input("Press Enter to close the browser...")
        context.close()
        browser.close()
        sys.exit(1)

    page.screenshot(path="matrix_debug/recorder_calendar.png", full_page=True)
    print(f"Loaded: {page.url}", flush=True)

    lows = extract_lowest_prices_sample(page)
    if lows:
        print("Sample sorted fare-like values from page:", lows[:15])
        print("Lowest seen (approx):", min(lows))
    else:
        print("Could not parse prices from text; check matrix_debug/recorder_calendar.png")

    input("Press Enter to close the browser...")
    context.close()
    browser.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        run(playwright)
