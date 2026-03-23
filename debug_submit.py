from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(headless=False, slow_mo=150)
    page = browser.new_page()

    def on_response(resp):
        u = resp.url
        if "matrix.itasoftware.com" in u and ("search" in u or "api" in u):
            print("RESP", resp.status, u[:140])

    page.on("response", on_response)
    page.goto("https://matrix.itasoftware.com/search", wait_until="domcontentloaded")
    page.wait_for_timeout(2000)

    page.get_by_text("Show Advanced Controls", exact=False).first.click()
    page.wait_for_timeout(500)

    airports = page.locator("input[placeholder='Add airport']")
    airports.nth(0).fill("ZWE")
    page.keyboard.press("Enter")
    airports.nth(1).fill("IST")
    page.keyboard.press("Enter")

    page.locator("mat-select:has-text('Search exact date')").first.click()
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    page.keyboard.press("Escape")

    page.locator("xpath=//mat-form-field[.//mat-label[contains(., 'Start Date')]]//input").first.fill("04/01/2026")
    page.locator("input[placeholder='Duration']").first.fill("2")

    # cabin business
    page.locator("mat-select#mat-select-2").click()
    page.locator("mat-option:has-text('Business class or higher')").click()

    btn = page.locator("button.search-button").first
    print("Before click URL:", page.url)
    print("Button classes:", btn.get_attribute("class"))
    btn.click(force=True)
    page.wait_for_timeout(15000)
    print("After click URL:", page.url)
    print("H1s:", page.locator("h1, h2, h3").all_inner_texts()[:10])
    page.screenshot(path="matrix_debug/submit_debug.png", full_page=True)
    browser.close()
