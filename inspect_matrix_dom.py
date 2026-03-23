from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    b = p.chromium.launch(headless=True)
    page = b.new_page()
    page.goto("https://matrix.itasoftware.com/search", wait_until="domcontentloaded")
    page.wait_for_timeout(4000)

    js = r"""
(() => {
  const items = [];
  const all = document.querySelectorAll('input, textarea, [role="combobox"], mat-select, button');
  all.forEach((el, idx) => {
    const label = el.closest('mat-form-field, .mat-mdc-form-field, .row-element, .origin-destination')?.innerText?.split('\n')[0] || '';
    items.push({
      idx,
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type'),
      role: el.getAttribute('role'),
      name: el.getAttribute('name'),
      id: el.id,
      placeholder: el.getAttribute('placeholder'),
      ariaLabel: el.getAttribute('aria-label'),
      text: (el.innerText || '').trim().slice(0, 80),
      className: (el.className || '').toString().slice(0, 120),
      label,
    });
  });
  return items;
})()
"""
    rows = page.evaluate(js)
    for r in rows:
        print(r)

    # Switch to calendar mode and inspect again
    try:
        page.locator("mat-select:has-text('Search exact date')").first.click()
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        page.keyboard.press("Escape")
        page.wait_for_timeout(1000)
        print("=== CALENDAR MODE ===")
        rows2 = page.evaluate(js)
        for r in rows2:
            print(r)
    except Exception as exc:
        print("calendar inspect failed", exc)
    b.close()
