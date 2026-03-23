# ITA Scraper

Python tooling to automate [ITA Matrix](https://matrix.itasoftware.com/search) (flight search) and collect **lowest calendar fares** (e.g. business class) using [Playwright](https://playwright.dev/python/).

## Setup

```bash
pip install -r requirements.txt
playwright install chromium
```

## Main script

```bash
python matrix_business_scraper.py
```

Useful flags:

- `--months 12` — how many months to walk on the results calendar
- `--start-date-entry inject` — set start date without opening the datepicker (default)
- `--start-date-entry popup` — use the calendar popup to pick the day
- `--verbose` — more logging

See `python matrix_business_scraper.py --help`.

## Other files

- `matrix_recorded_flow.py` — headed flow with waits (good for debugging)
- `inspect_matrix_dom.py` / `inspect_cabin_options.py` — one-off DOM helpers
- `debug_submit.py` — submit/calendar debug helper

## Legal

Respect ITA/Google terms of use and site load. This project is for personal automation only.
