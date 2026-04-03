#!/usr/bin/env python3
"""
Scrape ITA Matrix monthly calendar fares and print lowest prices.

This script automates:
- Filling the search form (including advanced fields)
- Opening the monthly lowest-fare calendar
- Reading prices month by month for the coming year
- Printing the cheapest fares found

Install:
    pip install playwright
    playwright install chromium

Run (defaults already set for ZWE -> IST business class):
    python matrix_business_scraper.py

Reliable mode (default): persistent browser profile + spinner wait + retries:
    python matrix_business_scraper.py --reliable
    python matrix_business_scraper.py --no-reliable
    python matrix_business_scraper.py --retries 5 --calendar-timeout 240

Start date without opening the datepicker popup (default):
    python matrix_business_scraper.py --start-date-entry inject
    python matrix_business_scraper.py --start-date-entry popup
"""

from __future__ import annotations

import argparse
import datetime as dt
from pathlib import Path
import re
import sys
import time
from dataclasses import dataclass
from typing import List, Optional

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


PRICE_RE = re.compile(r"(€|\$|£)\s?\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})?")
# Calendar grid often shows bare numbers (no currency symbol)
PLAIN_FARE_RE = re.compile(r"\b([1-9]\d{2,4})\b")
MONTH_RE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\b",
    re.IGNORECASE,
)

# Day-of-week abbreviations used by Matrix calendar cells (e.g. "Fr", "Sa", "Su")
_DOW_ABBR_RE = re.compile(
    r"^(Mo|Tu|We|Th|Fr|Sa|Su|Mon|Tue|Wed|Thu|Fri|Sat|Sun)\b", re.I
)
_WEEKEND_ABBRS = frozenset({"fr", "fri", "sa", "sat", "su", "sun"})

# Alliance → IATA carrier codes (used in ITA Matrix routing codes)
ALLIANCE_CARRIERS: dict[str, list[str]] = {
    "skyteam": [
        "AF",  # Air France
        "KL",  # KLM
        "DL",  # Delta
        "KE",  # Korean Air
        "AZ",  # ITA Airways
        "AM",  # Aeromexico
        "AR",  # Aerolineas Argentinas
        "CI",  # China Airlines
        "CZ",  # China Southern
        "GA",  # Garuda Indonesia
        "KQ",  # Kenya Airways
        "ME",  # Middle East Airlines
        "MU",  # China Eastern
        "OK",  # Czech Airlines
        "RO",  # TAROM
        "SV",  # Saudia
        "SU",  # Aeroflot
        "VN",  # Vietnam Airlines
        "UX",  # Air Europa
        "XN",  # XiamenAir (SkyTeam associate)
    ],
    "star alliance": [
        "LH", "UA", "AC", "NH", "SQ", "TK", "SK", "OS", "LX", "SN",
        "TP", "MS", "ET", "AI", "CA", "NZ", "AV", "CM", "OU", "OZ",
        "SA", "TG", "ZH", "A3",
    ],
    "oneworld": [
        "AA", "BA", "QF", "CX", "JL", "IB", "AY", "MH", "QR", "RJ",
        "S7", "UL", "AT", "FJ",
    ],
}


@dataclass
class SearchConfig:
    origin: str
    destination: str
    start_date: str
    # inject = DOM without focus (avoids popup); popup = calendar day click
    start_date_entry: str
    duration_nights: str
    adults: str
    seniors: str
    youths: str
    children: str
    infants_seat: str
    infants_lap: str
    stops: str
    extra_stops: str
    cabin: str
    currency: str
    sales_city: str
    origin_routing: str
    origin_extension: str
    destination_routing: str
    destination_extension: str
    allow_airport_changes: bool
    available_only: bool
    weekend_only: bool


def first_of_next_month(today: Optional[dt.date] = None) -> dt.date:
    today = today or dt.date.today()
    year = today.year + (1 if today.month == 12 else 0)
    month = 1 if today.month == 12 else today.month + 1
    return dt.date(year, month, 1)


def parse_start_date_mmddyyyy(s: str) -> dt.date:
    """Parse M/D/YYYY or MM/DD/YYYY as used by Matrix."""
    parts = s.strip().split("/")
    if len(parts) != 3:
        raise ValueError(f"Bad date format: {s!r}")
    month, day, year = int(parts[0]), int(parts[1]), int(parts[2])
    return dt.date(year, month, day)


def normalize_price(price_text: str) -> float:
    number = re.sub(r"[^\d,\.]", "", price_text)
    if "," in number and "." in number:
        number = number.replace(",", "")
    elif "," in number and "." not in number:
        number = number.replace(",", ".")
    return float(number)


_YEAR_LIKE = frozenset(range(2023, 2032))


def summarize_cell_date_hint(text: str) -> Optional[str]:
    """Best-effort: 'Fr 10' style label from the top lines of a day cell."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) >= 2:
        if re.match(
            r"^(?:Mo|Tu|We|Th|Fr|Sa|Su|Mon|Tue|Wed|Thu|Fri|Sat|Sun)\b",
            lines[0],
            re.I,
        ) and re.match(r"^\d{1,2}$", lines[1]):
            return f"{lines[0]} {lines[1]}"
    return lines[0] if lines else None


def cell_day_of_week_abbr(text: str) -> Optional[str]:
    """Return the day-of-week abbreviation (e.g. 'Fr', 'Sa') from a calendar cell, or None."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    for line in lines:
        m = _DOW_ABBR_RE.match(line)
        if m:
            return m.group(1)
    return None


def is_weekend_cell(text: str) -> bool:
    """True if the calendar cell's day abbreviation is Friday, Saturday, or Sunday."""
    abbr = cell_day_of_week_abbr(text)
    return abbr is not None and abbr.lower() in _WEEKEND_ABBRS


def parse_fare_from_matrix_day_cell(text: str) -> Optional[float]:
    """
    One Matrix calendar *day* cell often looks like:

        Fr
        10
        757

    or contains an explicit € amount. We return a single fare for that cell, or None
    if the cell is empty / not yet priced (avoids mixing day numbers with fares).
    """
    t = (text or "").strip()
    if not t:
        return None

    # Explicit currency (most reliable)
    eur_vals: list[float] = []
    for m in re.finditer(PRICE_RE, t):
        try:
            eur_vals.append(normalize_price(m.group(0)))
        except Exception:
            continue
    if eur_vals:
        return min(eur_vals)

    # Plain layout: prefer the *last* line that is only a 3–5 digit fare (e.g. 757 under "Fr" / "10")
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    for line in reversed(lines):
        m = re.match(r"^(\d{3,5})$", line)
        if not m:
            continue
        v = int(m.group(1))
        if v in _YEAR_LIKE:
            continue
        if 150 <= v <= 25000:
            return float(v)

    # Fallback: any 3–5 digit token in fare range (single-line cells)
    cands: list[int] = []
    for m in re.finditer(r"\b(\d{3,5})\b", t):
        v = int(m.group(1))
        if v in _YEAR_LIKE:
            continue
        if 150 <= v <= 25000:
            cands.append(v)
    if not cands:
        return None
    return float(min(cands))


def safe_click_text(page, text: str, timeout_ms: int = 5000) -> bool:
    try:
        page.get_by_text(text, exact=False).first.click(timeout=timeout_ms)
        return True
    except Exception:
        return False


def _escape_xpath_text(s: str) -> str:
    if "'" not in s:
        return f"'{s}'"
    if '"' not in s:
        return f'"{s}"'
    parts = s.split("'")
    return "concat(" + ", \"'\", ".join(f"'{p}'" for p in parts) + ")"


def fill_near_label(page, label_text: str, value: str) -> bool:
    if value is None:
        return False
    label_text = label_text.strip()
    value = str(value).strip()
    if not value:
        return False

    label_xpath = (
        "//*[self::label or self::span or self::div]"
        f"[contains(translate(normalize-space(.), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), "
        f"{_escape_xpath_text(label_text.lower())})]"
    )

    try:
        label = page.locator(f"xpath={label_xpath}").first
        label.wait_for(state="visible", timeout=5000)
    except Exception:
        return False

    candidates = [
        label.locator("xpath=ancestor::div[1]//input[1]"),
        label.locator("xpath=ancestor::div[2]//input[1]"),
        label.locator("xpath=ancestor::div[1]//textarea[1]"),
        label.locator("xpath=following::input[1]"),
        label.locator("xpath=following::textarea[1]"),
    ]

    for candidate in candidates:
        try:
            if candidate.count() > 0:
                field = candidate.first
                field.click(timeout=2000)
                try:
                    field.fill("", timeout=1000)
                except Exception:
                    pass
                field.fill(value, timeout=3000)
                return True
        except Exception:
            continue
    return False


def fill_mat_input_by_label(page, label_text: str, value: str) -> bool:
    if value is None:
        return False
    v = str(value).strip()
    if not v:
        return False
    xpath = (
        f"//mat-form-field[.//mat-label[contains(translate(normalize-space(.), "
        f"'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'), {_escape_xpath_text(label_text.lower())})]]//input"
    )
    try:
        field = page.locator(f"xpath={xpath}").first
        field.wait_for(state="visible", timeout=5000)
        field.click()
        field.fill(v)
        return True
    except Exception:
        return False


def select_mat_option_by_label(page, label_text: str, option_text: str) -> bool:
    label_expr = _escape_xpath_text(label_text.lower())
    option_expr = _escape_xpath_text(option_text.lower())
    select_xpath = (
        "//mat-form-field[.//mat-label[contains("
        "translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),"
        f"{label_expr})]]//mat-select"
    )
    try:
        sel = page.locator(f"xpath={select_xpath}").first
        sel.wait_for(state="visible", timeout=5000)
        sel.click(timeout=3000)
        option_xpath = (
            "//mat-option[contains(translate(normalize-space(.),"
            "'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),"
            f"{option_expr})]"
        )
        opt = page.locator(f"xpath={option_xpath}").first
        opt.wait_for(state="visible", timeout=5000)
        opt.click(timeout=3000)
        return True
    except Exception:
        return False


def select_dropdown_by_text_label(page, label_text: str, option_text: str) -> bool:
    label_expr = _escape_xpath_text(label_text.lower())
    option_expr = _escape_xpath_text(option_text.lower())
    dropdown_xpath = (
        "//*[contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),"
        f"{label_expr})]/following::mat-select[1]"
    )
    try:
        dd = page.locator(f"xpath={dropdown_xpath}").first
        dd.wait_for(state="visible", timeout=5000)
        dd.click(timeout=3000)
        opt = page.locator(
            "xpath=//mat-option[contains(translate(normalize-space(.),"
            f"'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),{option_expr})]"
        ).first
        opt.wait_for(state="visible", timeout=5000)
        opt.click(timeout=3000)
        return True
    except Exception:
        return False


def set_search_mode_calendar(page) -> bool:
    try:
        dd = page.locator("mat-select:has-text('Search exact date')").first
        dd.click(timeout=3000)
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        page.keyboard.press("Escape")
        page.mouse.click(20, 20)
        time.sleep(0.2)
        return True
    except Exception:
        return False


def _read_calendar_header_month_year(page) -> Optional[tuple[int, int]]:
    """Read (year, month) from Material datepicker header (e.g. APR 2026)."""
    try:
        scope = page.locator(".mat-datepicker-content, mat-datepicker-content")
        btn = scope.locator("button.mat-calendar-period-button").first
        if not btn.count():
            btn = page.locator("button.mat-calendar-period-button").first
        if not btn.count():
            btn = page.locator(".mat-datepicker-content button").filter(has_text=re.compile(r"\d{4}")).first
        text = btn.inner_text(timeout=3000).strip()
        for fmt in ("%b %Y", "%B %Y"):
            try:
                parsed = dt.datetime.strptime(text, fmt)
                return parsed.year, parsed.month
            except ValueError:
                continue
    except Exception:
        pass
    return None


def _calendar_navigate_to_month(page, target: dt.date, max_steps: int = 36) -> bool:
    """Click Previous/Next month until the calendar shows target's month."""
    for _ in range(max_steps):
        cur = _read_calendar_header_month_year(page)
        if cur is None:
            time.sleep(0.3)
            continue
        y, m = cur
        if y == target.year and m == target.month:
            return True
        if (y, m) < (target.year, target.month):
            try:
                page.get_by_role("button", name=re.compile(r"Next month", re.I)).click(timeout=3000)
            except Exception:
                page.locator('[aria-label*="Next month" i]').first.click(timeout=3000)
        else:
            try:
                page.get_by_role("button", name=re.compile(r"Previous month", re.I)).click(timeout=3000)
            except Exception:
                page.locator('[aria-label*="Previous month" i]').first.click(timeout=3000)
        time.sleep(0.25)
    return False


def dismiss_mat_datepicker_overlay(page) -> None:
    """Close/remove any open Material datepicker overlay (Escape + DOM cleanup)."""
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    try:
        page.evaluate(
            """() => {
            document.querySelectorAll(
                '.cdk-overlay-container .mat-datepicker-popup, mat-datepicker-popup'
            ).forEach((el) => el.remove());
        }"""
        )
    except Exception:
        pass


def set_start_date_inject_no_focus(page, date_mmddyyyy: str) -> bool:
    """
    Set Start Date without focusing the input, so the Material datepicker popup usually stays closed.
    Matrix does not expose a 'disable datepicker' flag — this is the practical automation workaround.
    """
    ok = page.evaluate(
        """(dateStr) => {
        const labels = Array.from(document.querySelectorAll('mat-label'));
        const lab = labels.find((l) => /Start Date/i.test((l.textContent || '').trim()));
        if (!lab) return false;
        const formField = lab.closest('mat-form-field');
        if (!formField) return false;
        const input = formField.querySelector(
            'input.mat-datepicker-input, input.mat-mdc-input-element, input[matInput], input[matinput]'
        );
        if (!input) return false;
        const proto = window.HTMLInputElement.prototype;
        const desc = Object.getOwnPropertyDescriptor(proto, 'value');
        if (desc && desc.set) {
            desc.set.call(input, dateStr);
        } else {
            input.value = dateStr;
        }
        input.dispatchEvent(
            new InputEvent('input', {
                bubbles: true,
                cancelable: true,
                inputType: 'insertFromPaste',
                data: dateStr,
            })
        );
        input.dispatchEvent(new Event('input', { bubbles: true }));
        input.dispatchEvent(new Event('change', { bubbles: true }));
        input.dispatchEvent(new Event('blur', { bubbles: true }));
        return true;
    }""",
        date_mmddyyyy,
    )
    return bool(ok)


def pick_start_date_via_calendar_popup(page, target: dt.date, verbose: bool = False) -> bool:
    """
    Open the Start Date datepicker and click the target day in the grid.
    Matrix v5 often ignores typed dates until a day is chosen in the popup.
    """
    try:
        page.get_by_role("textbox", name=re.compile(r"Start Date", re.I)).click(timeout=8000)
    except Exception:
        try:
            page.locator('mat-form-field:has(mat-label:has-text("Start Date")) button[aria-label="Open calendar"]').click(
                timeout=5000
            )
        except Exception:
            try:
                page.locator('[aria-label="Open calendar"]').first.click(timeout=3000)
            except Exception:
                if verbose:
                    print("Could not open Start Date calendar popup.", flush=True)
                return False

    page.wait_for_timeout(500)
    try:
        page.locator(".mat-datepicker-content, mat-datepicker-content").first.wait_for(
            state="visible", timeout=10_000
        )
    except Exception:
        pass

    if not _calendar_navigate_to_month(page, target):
        if verbose:
            print("Could not navigate calendar to target month.", flush=True)
        page.keyboard.press("Escape")
        return False

    page.wait_for_timeout(300)

    # Prefer accessible name with full date (Material)
    month_name = target.strftime("%B")
    try:
        page.get_by_role(
            "button",
            name=re.compile(
                rf"{re.escape(month_name)}\s+0?{target.day},\s+{target.year}",
                re.I,
            ),
        ).click(timeout=5000)
        page.keyboard.press("Escape")
        return True
    except Exception:
        pass

    # Fallback: click day number in grid (only one cell for that day in month view)
    try:
        cell = page.locator("button.mat-calendar-body-cell").filter(
            has_text=re.compile(rf"^{target.day}$")
        )
        if cell.count() == 0:
            cell = page.locator(".mat-calendar-body-cell-content").filter(
                has_text=re.compile(rf"^{target.day}$")
            )
        cell.first.click(timeout=5000)
        page.keyboard.press("Escape")
        return True
    except Exception:
        pass

    page.keyboard.press("Escape")
    return False


def select_cabin_robust(page, cabin_display_text: str) -> bool:
    """
    Select Cabin in Matrix v5. Uses the field's mat-select (not a fuzzy 'following' xpath),
    then the overlay option by role/text.
    """
    cabin_display_text = cabin_display_text.strip()
    # Prefer label-scoped mat-select (avoids matching wrong dropdown)
    cabin_ms = page.locator(
        "xpath=//mat-form-field[.//mat-label[contains(translate(normalize-space(.), "
        "'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'), 'cabin')]]//mat-select"
    ).first

    if cabin_ms.count() == 0:
        cabin_ms = page.locator("#mat-select-2").first

    try:
        cabin_ms.wait_for(state="visible", timeout=8000)
        cabin_ms.click(timeout=5000)
        page.wait_for_timeout(450)
        # Overlay panel attached to body
        page.locator(
            "div.mat-mdc-select-panel, .mat-mdc-select-panel, mat-select-panel mat-option"
        ).first.wait_for(state="visible", timeout=8000)
    except Exception:
        return False

    # Exact or partial match on option visible text (overlay options)
    try:
        opts = page.locator(
            ".cdk-overlay-container mat-option, .mat-mdc-select-panel mat-option, mat-select-panel mat-option"
        )
        opts.first.wait_for(state="visible", timeout=8000)
        picked = False
        for i in range(min(opts.count(), 20)):
            t = opts.nth(i).inner_text().strip()
            if not t:
                continue
            if cabin_display_text.lower() in t.lower() or t.lower() in cabin_display_text.lower():
                opts.nth(i).click(timeout=5000)
                picked = True
                break
        if not picked and "business" in cabin_display_text.lower():
            alt = page.locator("mat-option").filter(
                has_text=re.compile(r"Business class or higher", re.I)
            )
            if alt.count():
                alt.first.click(timeout=5000)
                picked = True
        if not picked:
            page.keyboard.press("Escape")
            return False
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)
        return True
    except Exception:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        return False


def set_cabin_business_or_higher(page) -> bool:
    return select_cabin_robust(page, "Business class or higher")


def set_checkbox_near_text(page, text: str, checked: bool) -> bool:
    try:
        anchor = page.get_by_text(text, exact=False).first
        anchor.wait_for(state="visible", timeout=5000)
    except Exception:
        return False

    checkbox_candidates = [
        anchor.locator("xpath=ancestor::label[1]//input[@type='checkbox']"),
        anchor.locator("xpath=preceding::input[@type='checkbox'][1]"),
        anchor.locator("xpath=following::input[@type='checkbox'][1]"),
    ]

    for loc in checkbox_candidates:
        try:
            if loc.count() > 0:
                cb = loc.first
                current = cb.is_checked()
                if current != checked:
                    cb.click(timeout=2000)
                return True
        except Exception:
            continue
    return False


def fill_form(page, cfg: SearchConfig) -> None:
    safe_click_text(page, "Round Trip")
    safe_click_text(page, "Show Advanced Controls")

    # Origin / destination in v5 are "Add airport" combobox chip inputs.
    airports = page.locator("input[placeholder='Add airport']")
    if airports.count() >= 2:
        o = airports.nth(0)
        d = airports.nth(1)
        o.click()
        o.fill(cfg.origin)
        page.keyboard.press("Enter")
        d.click()
        d.fill(cfg.destination)
        page.keyboard.press("Enter")
    else:
        fill_near_label(page, "Origin", cfg.origin)
        fill_near_label(page, "Destination", cfg.destination)

    # Advanced controls from left/right sections
    fill_near_label(page, "Routing Codes", cfg.origin_routing)
    fill_near_label(page, "Extension Codes", cfg.origin_extension)
    fill_near_label(page, "Routing Codes", cfg.destination_routing)
    fill_near_label(page, "Extension Codes", cfg.destination_extension)

    # Calendar & travel details
    set_search_mode_calendar(page)
    # Start Date: either inject (no popup) or calendar popup + day click
    try:
        start_target = parse_start_date_mmddyyyy(cfg.start_date)
    except ValueError:
        start_target = first_of_next_month()

    if cfg.start_date_entry == "popup":
        if not pick_start_date_via_calendar_popup(page, start_target):
            fill_mat_input_by_label(page, "Start Date", cfg.start_date)
    else:
        # inject: avoid focus/click so the datepicker overlay usually does not open
        dismiss_mat_datepicker_overlay(page)
        if not set_start_date_inject_no_focus(page, cfg.start_date):
            fill_mat_input_by_label(page, "Start Date", cfg.start_date)
        else:
            page.wait_for_timeout(300)
            dismiss_mat_datepicker_overlay(page)

    fill_mat_input_by_label(page, "Duration (nights)", cfg.duration_nights)
    try:
        page.locator("input[placeholder='Duration']").first.fill(cfg.duration_nights)
    except Exception:
        pass
    page.keyboard.press("Escape")

    # Passenger counts
    fill_mat_input_by_label(page, "Adults", cfg.adults)
    fill_mat_input_by_label(page, "Seniors", cfg.seniors)
    fill_mat_input_by_label(page, "Youths", cfg.youths)
    fill_mat_input_by_label(page, "Children", cfg.children)
    fill_mat_input_by_label(page, "Infants in seat", cfg.infants_seat)
    fill_mat_input_by_label(page, "Infants in lap", cfg.infants_lap)

    # Filters — Stops / Extra stops first, then Cabin (reliable mat-select), then currency
    select_dropdown_by_text_label(page, "Stops", cfg.stops)
    select_dropdown_by_text_label(page, "Extra stops", cfg.extra_stops)

    if not select_cabin_robust(page, cfg.cabin):
        if "business" in cfg.cabin.lower():
            select_cabin_robust(page, "Business class or higher")

    # Keep defaults unless explicitly overridden; typing default text can break validation.
    if cfg.currency and not cfg.currency.lower().startswith("default"):
        fill_near_label(page, "Currency", cfg.currency)
    if cfg.sales_city and not cfg.sales_city.lower().startswith("default"):
        fill_near_label(page, "Sales City", cfg.sales_city)

    set_checkbox_near_text(page, "Allow airport changes", cfg.allow_airport_changes)
    set_checkbox_near_text(page, "Only show flights and prices with available", cfg.available_only)

    # Blur / commit Angular form (helps Search enable after inject date + selects)
    try:
        page.mouse.click(10, 10)
    except Exception:
        pass
    page.wait_for_timeout(400)
    wait_until_search_button_enabled(page, timeout_ms=90_000)


def wait_until_search_button_enabled(page, timeout_ms: int = 90_000) -> bool:
    """Wait until Matrix Search is not disabled (form valid)."""
    btn = page.locator("button.search-button").first
    if btn.count() == 0:
        btn = page.get_by_role("button", name=re.compile(r"Search", re.I)).first

    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        try:
            if btn.count() == 0:
                time.sleep(0.2)
                continue
            cls = btn.get_attribute("class") or ""
            disabled_class = "mat-mdc-button-disabled" in cls or "mat-button-disabled" in cls
            try:
                native_disabled = btn.is_disabled()
            except Exception:
                native_disabled = True
            if not native_disabled and not disabled_class:
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def click_search(page, verbose: bool = False) -> None:
    selectors = [
        "button.search-button",
        "button:has-text('Search')",
        "button:has-text('See Flights')",
        "button[type='submit']",
        "[role='button']:has-text('Search')",
    ]
    for selector in selectors:
        try:
            btn = page.locator(selector).first
            if btn.count() > 0 and btn.is_visible():
                if verbose:
                    print(f"Clicking search with selector: {selector}")
                    print(f"URL before click: {page.url}")
                    print(f"Search class: {btn.get_attribute('class')}")
                    print(f"Search disabled attr: {btn.get_attribute('disabled')}")
                wait_until_search_button_enabled(page, timeout_ms=30_000)
                btn.click(timeout=15_000, force=True)
                page.wait_for_timeout(800)
                if verbose:
                    print(f"URL after click: {page.url}")
                if "/calendar?" not in page.url:
                    page.keyboard.press("Enter")
                    page.wait_for_timeout(1000)
                    if verbose:
                        print(f"URL after Enter fallback: {page.url}")
                return
        except Exception:
            continue
    page.keyboard.press("Enter")


def current_month_title(page) -> str:
    candidates = [
        "h2",
        "[class*='month']",
        "[class*='Month']",
        "[data-testid*='month']",
    ]
    for sel in candidates:
        try:
            for node_text in page.locator(sel).all_inner_texts():
                t = node_text.strip()
                if MONTH_RE.search(t):
                    return t
        except Exception:
            continue
    return "Unknown month"


def extract_visible_prices(page, include_plain_numbers: bool = False) -> List[str]:
    prices = []
    seen = set()
    body_text = page.locator("body").inner_text()
    for match in re.finditer(PRICE_RE, body_text):
        p = match.group(0).strip()
        if p not in seen:
            seen.add(p)
            prices.append(p)
    if include_plain_numbers and "/calendar" in page.url:
        for m in PLAIN_FARE_RE.finditer(body_text):
            raw = m.group(1)
            try:
                v = float(raw)
            except ValueError:
                continue
            if 150 <= v <= 25000:
                p = raw
                if p not in seen:
                    seen.add(p)
                    prices.append(p)
    return prices


def extract_calendar_grid_prices(page, include_plain_numbers: bool = False) -> List[str]:
    """
    Extract fare-like values from the *visible results calendar grid*.
    Uses **one element per day** (`button.mat-calendar-body-cell`) so we do not double-count
    nested `.mat-calendar-body-cell-content` nodes (which can invent fake lows like 319).

    Matrix cells often look like::

        Fr
        10
        757

    In that case the **last** standalone 3–5 digit line is the fare (757), not the day (10).
    """
    # One node per day — do not include inner `.mat-calendar-body-cell-content` separately
    cells = page.locator("button.mat-calendar-body-cell, [role='button'].mat-calendar-body-cell")
    if cells.count() == 0:
        cells = page.locator(".mat-calendar-body-cell")
    if cells.count() == 0:
        return extract_visible_prices(page, include_plain_numbers=include_plain_numbers)

    prices: list[str] = []
    max_cells = min(cells.count(), 80)
    for i in range(max_cells):
        try:
            text = (cells.nth(i).inner_text() or "").strip()
        except Exception:
            continue
        fare = parse_fare_from_matrix_day_cell(text)
        if fare is None:
            continue
        prices.append(str(int(fare)) if fare == int(fare) else str(fare))

    return prices


@dataclass
class MonthFareResult:
    fares: list[float]
    cheapest_hint: Optional[str]
    cheapest_fare: Optional[float]
    weekend_fares: list[float]
    weekend_cheapest_hint: Optional[str]
    weekend_cheapest_fare: Optional[float]


def extract_calendar_month_fare_details(page) -> MonthFareResult:
    """
    Returns fare data for all days and weekend-only (Fri/Sat/Sun) days.
    """
    cells = page.locator("button.mat-calendar-body-cell, [role='button'].mat-calendar-body-cell")
    if cells.count() == 0:
        cells = page.locator(".mat-calendar-body-cell")

    cell_texts: list[str] = []
    fares: list[float] = []
    weekend_fares: list[float] = []
    max_cells = min(cells.count(), 80)

    for i in range(max_cells):
        try:
            text = (cells.nth(i).inner_text() or "").strip()
        except Exception:
            continue
        cell_texts.append(text)
        fare = parse_fare_from_matrix_day_cell(text)
        if fare is None:
            continue
        fares.append(fare)
        if is_weekend_cell(text):
            weekend_fares.append(fare)

    if not fares:
        return MonthFareResult([], None, None, [], None, None)

    min_f = min(fares)
    hint: Optional[str] = None
    for text in cell_texts:
        f = parse_fare_from_matrix_day_cell(text)
        if f is not None and abs(f - min_f) < 0.01:
            hint = summarize_cell_date_hint(text)
            break

    wk_min: Optional[float] = min(weekend_fares) if weekend_fares else None
    wk_hint: Optional[str] = None
    if wk_min is not None:
        for text in cell_texts:
            if not is_weekend_cell(text):
                continue
            f = parse_fare_from_matrix_day_cell(text)
            if f is not None and abs(f - wk_min) < 0.01:
                wk_hint = summarize_cell_date_hint(text)
                break

    return MonthFareResult(fares, hint, min_f, weekend_fares, wk_hint, wk_min)


def go_next_month(page) -> bool:
    """
    Advance the *results calendar* by exactly one month.
    Uses tight selectors to avoid other unrelated "Next" buttons.
    """
    old_title = current_month_title(page)

    btn = page.get_by_role("button", name=re.compile(r"Next month", re.I)).first
    if btn.count() == 0:
        btn = page.locator('[aria-label*="Next month" i]').first
    if btn.count() == 0:
        btn = page.locator("button:has-text('Next month')").first
    if btn.count() == 0:
        return False

    btn.click(timeout=10_000, force=True)

    # Wait for month title to change (results sometimes re-render asynchronously)
    deadline = time.time() + 45
    while time.time() < deadline:
        time.sleep(0.75)
        new_title = current_month_title(page)
        if new_title != old_title:
            # Give the grid a moment to fully re-render
            wait_for_spinner_gone(page, timeout_ms=60_000)
            return True

    return False


def scrape_year(page, months: int, include_plain_numbers: bool = False) -> List[dict]:
    rows = []
    seen_months = set()

    for _ in range(months):
        # Wait until any async work has settled, then read the currently visible month grid.
        wait_for_spinner_gone(page, timeout_ms=60_000)
        month_title = current_month_title(page)
        result = extract_calendar_month_fare_details(page)
        if not result.fares:
            prices = extract_calendar_grid_prices(
                page, include_plain_numbers=include_plain_numbers
            )
            month_prices = []
            for p in prices:
                try:
                    month_prices.append(normalize_price(p))
                except Exception:
                    continue
            if not month_prices:
                if not go_next_month(page):
                    break
                if current_month_title(page) in seen_months:
                    break
                continue
            min_p = min(month_prices)
            row = {
                "month": month_title,
                "min_price": min_p,
                "price_count": len(month_prices),
                "cheapest_day_hint": None,
                "weekend_min_price": None,
                "weekend_price_count": 0,
                "weekend_cheapest_hint": None,
            }
        else:
            month_prices = result.fares
            min_p = min(month_prices)
            row = {
                "month": month_title,
                "min_price": min_p,
                "price_count": len(month_prices),
                "cheapest_day_hint": result.cheapest_hint,
                "weekend_min_price": result.weekend_cheapest_fare,
                "weekend_price_count": len(result.weekend_fares),
                "weekend_cheapest_hint": result.weekend_cheapest_hint,
            }
        rows.append(row)
        seen_months.add(month_title)
        if not go_next_month(page):
            break
        # Stop if month title loops (e.g., calendar end)
        if current_month_title(page) in seen_months:
            break

    return rows


def _any_spinner_visible(page) -> bool:
    loc = page.locator(
        "mat-progress-spinner, mat-spinner, .mat-mdc-progress-spinner, "
        "[class*='progress-spinner'], [role='progressbar']"
    )
    try:
        n = loc.count()
        for i in range(min(n, 8)):
            if loc.nth(i).is_visible():
                return True
    except Exception:
        pass
    return False


def wait_for_calendar_url(page, timeout_ms: int = 90_000) -> bool:
    try:
        page.wait_for_url(re.compile(r".*matrix\.itasoftware\.com/calendar\?.*"), timeout=timeout_ms)
        return True
    except PlaywrightTimeoutError:
        return "/calendar?" in page.url


def wait_for_spinner_gone(page, timeout_ms: int = 180_000) -> bool:
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        if not _any_spinner_visible(page):
            return True
        time.sleep(0.4)
    return not _any_spinner_visible(page)


def body_has_fare_signals(page) -> bool:
    body = page.locator("body").inner_text()
    if PRICE_RE.search(body):
        return True
    if "Calendar:" not in body and "/calendar" not in page.url:
        return False
    for m in PLAIN_FARE_RE.finditer(body):
        try:
            v = float(m.group(1))
        except ValueError:
            continue
        if 150 <= v <= 25000:
            return True
    return False


def wait_for_calendar_ready(
    page,
    calendar_timeout_s: int = 180,
    verbose: bool = False,
) -> bool:
    """
    Wait for: navigation to /calendar, spinner gone, then fare-like content.
    """
    t0 = time.time()
    if not wait_for_calendar_url(page, timeout_ms=min(90_000, calendar_timeout_s * 1000)):
        if verbose:
            print("Warning: URL may still be /search", flush=True)

    if verbose:
        print(f"Calendar URL phase done in {time.time() - t0:.1f}s, url={page.url!r}", flush=True)

    remaining_ms = max(10_000, int((calendar_timeout_s - (time.time() - t0)) * 1000))
    wait_for_spinner_gone(page, timeout_ms=remaining_ms)

    deadline = time.time() + max(5, calendar_timeout_s - (time.time() - t0))
    while time.time() < deadline:
        if body_has_fare_signals(page):
            if verbose:
                print(f"Fare signals detected after {time.time() - t0:.1f}s", flush=True)
            return True
        time.sleep(1.0)
    return body_has_fare_signals(page)


def wait_for_calendar_prices(page, timeout_s: int = 120) -> bool:
    return wait_for_calendar_ready(page, calendar_timeout_s=timeout_s, verbose=False)


def parse_args() -> argparse.Namespace:
    default_start = first_of_next_month().strftime("%m/%d/%Y")
    parser = argparse.ArgumentParser(
        description="Scrape ITA Matrix and print lowest business fares for coming year."
    )
    parser.add_argument("--origin", default="ZWE")
    parser.add_argument("--destination", default="IST")
    parser.add_argument("--start-date", default=default_start)
    parser.add_argument(
        "--start-date-entry",
        choices=("inject", "popup"),
        default="inject",
        help="Start Date: inject=set value in DOM without focusing (avoids datepicker popup); "
        "popup=open calendar and pick the day (Matrix UI). You cannot disable the site datepicker itself.",
    )
    parser.add_argument("--duration-nights", default="2")
    parser.add_argument("--adults", default="1")
    parser.add_argument("--seniors", default="0")
    parser.add_argument("--youths", default="0")
    parser.add_argument("--children", default="0")
    parser.add_argument("--infants-seat", default="0")
    parser.add_argument("--infants-lap", default="0")
    parser.add_argument("--stops", default="No limit")
    parser.add_argument("--extra-stops", default="No limit")
    parser.add_argument("--cabin", default="Business class or higher")
    parser.add_argument("--currency", default="Default (currency of sales city)")
    parser.add_argument("--sales-city", default="Default (departure city)")
    parser.add_argument("--origin-routing", default="")
    parser.add_argument("--origin-extension", default="")
    parser.add_argument("--destination-routing", default="")
    parser.add_argument("--destination-extension", default="")
    parser.add_argument(
        "--alliance",
        default="",
        help="Restrict to an airline alliance (skyteam, star alliance, oneworld). "
        "Sets origin routing codes to the alliance's carrier codes.",
    )
    parser.add_argument(
        "--airlines",
        default="",
        help="Comma-separated IATA airline codes to restrict routing (e.g. 'AF,KL,DL'). "
        "Overrides --alliance if both given.",
    )
    parser.add_argument("--allow-airport-changes", action="store_true", default=True)
    parser.add_argument("--no-allow-airport-changes", action="store_false", dest="allow_airport_changes")
    parser.add_argument("--available-only", action="store_true", default=True)
    parser.add_argument("--include-unavailable", action="store_false", dest="available_only")
    parser.add_argument(
        "--weekend-only",
        action="store_true",
        default=False,
        help="Only show weekend (Fri/Sat/Sun departure) fares in the output.",
    )
    parser.add_argument("--months", type=int, default=12)
    parser.add_argument("--headless", action="store_true", default=False)
    parser.add_argument("--debug-dir", default="matrix_debug")
    # Reliable mode: persistent profile + calendar/spinner waits + retries
    parser.add_argument(
        "--reliable",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Use persistent browser profile and robust waits (default: --reliable)",
    )
    parser.add_argument(
        "--user-data-dir",
        default="matrix_playwright_profile",
        help="Directory for persistent Chromium/Firefox profile (reliable mode)",
    )
    parser.add_argument("--retries", type=int, default=3, help="Full run retries on failure")
    parser.add_argument(
        "--retry-backoff",
        type=int,
        default=8,
        help="Seconds to wait before retry (multiplied by attempt number)",
    )
    parser.add_argument(
        "--calendar-timeout",
        type=int,
        default=180,
        help="Max seconds to wait for calendar URL + spinner + fare signals",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Log waits and search clicks")
    parser.add_argument(
        "--browser",
        choices=("chromium", "firefox"),
        default="chromium",
        help="Browser for reliable mode (default: chromium)",
    )
    return parser.parse_args()


def _launch_context(playwright, args):
    """Returns (context, page, browser_or_none). Close context; close browser if not None."""
    viewport = {"width": 1280, "height": 900}
    profile = Path(args.user_data_dir).resolve()
    profile.mkdir(parents=True, exist_ok=True)

    if args.reliable:
        if args.browser == "chromium":
            ctx = playwright.chromium.launch_persistent_context(
                str(profile),
                headless=args.headless,
                viewport=viewport,
                ignore_https_errors=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
        else:
            ctx = playwright.firefox.launch_persistent_context(
                str(profile),
                headless=args.headless,
                viewport=viewport,
                ignore_https_errors=True,
            )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        return ctx, page, None

    if args.browser == "chromium":
        browser = playwright.chromium.launch(headless=args.headless)
    else:
        browser = playwright.firefox.launch(headless=args.headless)
    context = browser.new_context(viewport=viewport)
    page = context.new_page()
    return context, page, browser


def _resolve_routing_codes(args) -> str:
    """Build origin routing codes from --airlines, --alliance, or --origin-routing."""
    if args.airlines:
        codes = [c.strip().upper() for c in args.airlines.split(",") if c.strip()]
        return " ".join(codes)
    if args.alliance:
        key = args.alliance.lower().strip()
        carriers = ALLIANCE_CARRIERS.get(key)
        if carriers is None:
            avail = ", ".join(sorted(ALLIANCE_CARRIERS.keys()))
            print(f"Unknown alliance {args.alliance!r}. Available: {avail}", file=sys.stderr)
            sys.exit(1)
        print(f"Alliance filter: {args.alliance} ({len(carriers)} carriers)")
        return " ".join(carriers)
    return args.origin_routing


def main() -> int:
    args = parse_args()
    origin_routing = _resolve_routing_codes(args)

    cfg = SearchConfig(
        origin=args.origin,
        destination=args.destination,
        start_date=args.start_date,
        start_date_entry=args.start_date_entry,
        duration_nights=args.duration_nights,
        adults=args.adults,
        seniors=args.seniors,
        youths=args.youths,
        children=args.children,
        infants_seat=args.infants_seat,
        infants_lap=args.infants_lap,
        stops=args.stops,
        extra_stops=args.extra_stops,
        cabin=args.cabin,
        currency=args.currency,
        sales_city=args.sales_city,
        origin_routing=origin_routing,
        origin_extension=args.origin_extension,
        destination_routing=args.destination_routing,
        destination_extension=args.destination_extension,
        allow_airport_changes=args.allow_airport_changes,
        available_only=args.available_only,
        weekend_only=args.weekend_only,
    )

    debug_dir = Path(args.debug_dir)
    debug_dir.mkdir(parents=True, exist_ok=True)
    data: List[dict] = []

    with sync_playwright() as p:
        context, page, browser = _launch_context(p, args)
        page.set_default_timeout(120_000)

        try:
            for attempt in range(1, args.retries + 1):
                data = []
                if args.verbose:
                    print(f"--- Attempt {attempt}/{args.retries} (reliable={args.reliable}) ---", flush=True)
                try:
                    page.goto(
                        "https://matrix.itasoftware.com/search",
                        wait_until="domcontentloaded",
                    )
                    page.wait_for_timeout(1500)
                    fill_form(page, cfg)
                    page.screenshot(
                        path=str(debug_dir / f"01_filled_form_attempt{attempt}.png"),
                        full_page=True,
                    )
                    click_search(page, verbose=args.verbose)

                    ready = wait_for_calendar_ready(
                        page,
                        calendar_timeout_s=args.calendar_timeout,
                        verbose=args.verbose,
                    )
                    page.screenshot(
                        path=str(debug_dir / f"02_after_search_attempt{attempt}.png"),
                        full_page=True,
                    )

                    if not ready:
                        if args.verbose:
                            print("Calendar not ready (timeout). Retrying...", flush=True)
                        time.sleep(args.retry_backoff * attempt)
                        continue

                    include_plain = "/calendar" in page.url
                    data = scrape_year(
                        page,
                        months=args.months,
                        include_plain_numbers=include_plain,
                    )

                    if data:
                        break

                    html_path = debug_dir / f"debug_page_attempt{attempt}.html"
                    png_path = debug_dir / f"debug_page_attempt{attempt}.png"
                    with html_path.open("w", encoding="utf-8") as f:
                        f.write(page.content())
                    page.screenshot(path=str(png_path), full_page=True)
                    print(
                        f"No prices parsed (attempt {attempt}). Saved {html_path.name}, {png_path.name}",
                        flush=True,
                    )
                except PlaywrightTimeoutError as e:
                    print(f"Timeout attempt {attempt}: {e}", file=sys.stderr)
                except Exception as exc:
                    print(f"Attempt {attempt} error: {exc}", file=sys.stderr)

                if attempt < args.retries:
                    time.sleep(args.retry_backoff * attempt)

            if not data:
                print(
                    "No prices found after all retries. "
                    "Try: non-headless, larger --calendar-timeout, or off-peak. "
                    f"Profile dir: {Path(args.user_data_dir).resolve()}",
                    file=sys.stderr,
                )
                return 2

        finally:
            context.close()
            if browser is not None:
                browser.close()

    weekend_mode = cfg.weekend_only
    alliance_label = f" [{args.alliance.upper()}]" if args.alliance else ""
    mode_label = " (weekends only)" if weekend_mode else ""

    if weekend_mode:
        # Filter to months that have weekend fares
        wk_data = [r for r in data if r.get("weekend_min_price") is not None]
        if not wk_data:
            print("No weekend fares found in any month.", file=sys.stderr)
            # Fall back to showing all data
            weekend_mode = False

    print(
        f"\nLowest fares for {cfg.origin} -> {cfg.destination}{alliance_label}"
        f" (next {args.months} months){mode_label}:"
    )
    print("-" * 80)

    if weekend_mode:
        for row in data:
            wk_price = row.get("weekend_min_price")
            wk_hint = row.get("weekend_cheapest_hint")
            wk_count = row.get("weekend_price_count", 0)
            if wk_price is not None:
                hint_s = f"  @ {wk_hint}" if wk_hint else ""
                print(
                    f"{row['month']:<25} wknd min: {wk_price:>8.2f}   "
                    f"n={wk_count:<3}{hint_s}"
                )
            else:
                print(f"{row['month']:<25} wknd min:      n/a")
        wk_prices = [r["weekend_min_price"] for r in data if r.get("weekend_min_price") is not None]
        if wk_prices:
            print("-" * 80)
            print(f"GLOBAL LOWEST (weekends): {min(wk_prices):.2f}")
    else:
        for row in data:
            hint = row.get("cheapest_day_hint")
            hint_s = f"  @ {hint}" if hint else ""
            wk_extra = ""
            wk_price = row.get("weekend_min_price")
            if wk_price is not None:
                wk_extra = f"  | wknd: {wk_price:>8.2f}"
            print(
                f"{row['month']:<25} min: {row['min_price']:>8.2f}   "
                f"n={row['price_count']:<3}{hint_s}{wk_extra}"
            )
        print("-" * 80)
        global_lowest = min(r["min_price"] for r in data if r.get("min_price") is not None)
        print(f"GLOBAL LOWEST: {global_lowest:.2f}")
        wk_prices = [r["weekend_min_price"] for r in data if r.get("weekend_min_price") is not None]
        if wk_prices:
            print(f"GLOBAL LOWEST (weekends): {min(wk_prices):.2f}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
