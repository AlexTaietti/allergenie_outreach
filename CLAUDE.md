# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

UK restaurant outreach pipeline for Allergenie: scrape restaurant listings from Foodyas.com, find contact emails on restaurant websites and Facebook pages, verify them, and send an outreach email. It's a Python package (`src/outreach`) with one CLI (`outreach`) and a local Flask web UI. All state lives in one SQLite database, `data/outreach.db`.

## Pipeline

```
outreach scrape foodyas    → restaurants (stubs from discovery, then detail pages)
outreach scrape websites   → restaurants.email/phone, website_attempts
outreach scrape facebook   → restaurants.email, fb_attempts
outreach verify            → email_verifications
outreach send              → email_sends
outreach web               → browse/edit everything, run the above as background jobs
```

## Commands

```bash
pip install -e '.[browser,dev]'     # + `playwright install chromium` for Facebook
pytest                              # test suite (no network)
outreach --help                     # all commands; docs/USAGE.md has every flag
outreach import-legacy              # one-off import of the old CSV/JSON files in data/
outreach web                        # http://127.0.0.1:5000
```

## Architecture Notes

- **Database** (`db.py`): schema plus all shared write helpers. WAL mode, so the web UI reads while a scraper writes. Scrapers commit after every item: there are no checkpoint files, and Ctrl+C never loses work. Emails are always stored lowercased (`norm_email`); websites are compared via `website_key()`. `plausible_email()` is also registered as a SQL function. Bump `SCHEMA_VERSION` and add a migration step in `init_schema` when changing the schema.
- **Restaurants**: `foodyas_url` is the unique key. `detail_scraped_at IS NULL` means a discovered listing whose detail page hasn't been scraped yet. An empty string means it was scraped before the database existed (legacy import, date unknown). The same convention applies to other legacy timestamps.
- **Email ownership**: `restaurants.email` holds one address; `email_source` records where it came from (`foodyas`, `website`, `facebook`, `manual`, `legacy`). Re-scraping a detail page never clears an existing email. Send state, verification and suppression are keyed by address, not by restaurant, so an address shared by several restaurants is emailed once.
- **Scrapers** keep their parsing as pure functions (`parse_detail`, `extract_emails`, `filter_emails`…) so they're unit-tested on HTML fixtures. Network calls are monkeypatched in tests.
- **Website crawler** fetches with plain HTTP and falls back to Playwright on 403/JS-only pages. It prioritises contact/about links, and `--workers` crawls in threads while all DB writes stay on the main thread. After 10 consecutive unreachable sites it stops without recording them (network outage guard).
- **Facebook scraper** drives a real Chromium (or the user's Chrome with `--use-chrome`) over CDP to avoid bot detection. It detects login walls by page content and exits with code 2.
- **Web jobs** (`jobs.py`) run `python -m outreach …` subprocesses with logs in `data/logs/jobs/`. Only kinds in `JOB_KINDS` can be started; argv is built from validated fields, never a shell string. Stop sends SIGINT, which every stage handles by saving and exiting. `send` and the scrapers are exclusive: one at a time.
- **Web UI** (`web/__init__.py`): server-rendered Jinja, no build step, and a little vanilla JS in `static/app.js`. All POSTs need the session CSRF token. Bound to localhost; there's no auth.
- **Paths**: `settings.get_settings()` resolves the project root from the package location, overridable with `OUTREACH_ROOT` / `OUTREACH_DB`. Use an editable install.

## Credentials

`config/smtp.txt` is gitignored and holds SMTP credentials; see `config/smtp.example.txt` for the format. The old location `email/config.txt` is still read as a fallback. Never print `SMTP_PASS`; the web UI masks it.

## Data in git

`data/` still contains files committed before the database existed: the old CSV backup, the listings cache, attempts JSON and `emails.txt`. They're inputs to `outreach import-legacy`. New runtime files (`*.db`, `logs/`) are gitignored.
