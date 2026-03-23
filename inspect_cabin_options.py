from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(headless=False, slow_mo=250)
    page = browser.new_page()
    page.goto("https://matrix.itasoftware.com/search", wait_until="domcontentloaded")
    page.wait_for_timeout(2000)

    page.get_by_text("Round Trip", exact=False).first.click()
    page.get_by_text("Show Advanced Controls", exact=False).first.click()
    page.wait_for_timeout(800)

    # Open cabin dropdown
    page.locator("mat-select#mat-select-2").first.click()
    page.wait_for_timeout(800)

    options = page.locator("mat-option")
    print("Cabin options count:", options.count())
    for i in range(options.count()):
        print("-", options.nth(i).inner_text().strip())

    page.wait_for_timeout(3000)
    browser.close()
