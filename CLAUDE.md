# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

UK restaurant data pipeline: scrape restaurant listings from Foodyas.com, enrich with emails from Facebook pages, then send outreach emails in bulk. All stages are resumable and checkpoint their progress via JSON files in `data/`.

## Pipeline Stages

```
scrapers/foodyas_scraper.py  →  data/foodyas_uk_restaurants.csv
                                        ↓
scrapers/fb_email_scraper.py        →  updates email column in-place (Facebook)
scrapers/website_email_crawler.py   →  updates email column in-place (direct website crawl)
                                        ↓
email/verify.py              →  MX + SMTP handshake check → data/email_verification.json
email/sender.py              →  sends HTML emails via SMTP (skips invalid / no_mx addresses)
email/export_emails.py       →  extracts emails to plain text
```

The CSV is the central shared artifact. All scripts read/write the same column schema:
`name, city, category, address, phone, website, facebook, instagram, email, opening_hours, description, restaurant_id, foodyas_url`

## Running the Scripts

```bash
# Stage 1 — scrape Foodyas listings
python3 scrapers/foodyas_scraper.py                      # full UK scrape
python3 scrapers/foodyas_scraper.py --city Aberdeen      # single city
python3 scrapers/foodyas_scraper.py --fill-emails-web    # harvest emails from restaurant websites

# Stage 2a — crawl restaurant websites directly for emails
python3 scrapers/website_email_crawler.py                # crawl all sites
python3 scrapers/website_email_crawler.py --limit 50     # first 50 sites
python3 scrapers/website_email_crawler.py --max-pages 10 # max pages per site

# Stage 2b — extract emails from Facebook pages (needs Playwright)
./scripts/start_fb_scraping.sh                           # auto-installs deps + runs
python3 scrapers/fb_email_scraper.py --delay 6 --limit 100

# Stage 3 — send emails
python3 email/sender.py --batch 50 --dry-run             # preview first
python3 email/sender.py --batch 50                       # send for real

# Export emails to text
python3 email/export_emails.py
```

## Dependencies

No `requirements.txt` — install manually:
```bash
pip install requests beautifulsoup4 playwright
playwright install chromium
```

## Architecture Notes

- **Path resolution**: All scripts compute `PROJECT_ROOT` from `Path(__file__).resolve().parent.parent` and reference files as absolute paths. This means they work from any working directory.
- **Resumability**: Each scraper tracks progress in JSON sidecar files (`data/foodyas_progress.json`, `data/fb_email_attempts.json`, `data/email_status.json`). Re-running a script picks up where it left off. Use `--retry-failed` to revisit entries that previously returned nothing.
- **Website email crawler** fetches each restaurant's website with plain HTTP first. If it gets a 403 or detects a JS-only page, it falls back to Playwright. It discovers all same-domain links from the homepage, prioritizes contact/about pages, and crawls up to `--max-pages` (default 15) collecting every email. Progress tracked in `data/website_email_attempts.json`.
- **Facebook scraper** uses Playwright to launch a real Chromium browser via CDP — this avoids bot detection. It detects login walls (rate-limiting) and exits cleanly, saving progress.
- **Email sender** reads HTML body from `email/template.html` and SMTP config from `email/config.txt` (gitignored — contains credentials). A template config is auto-generated on first run.

## Credentials

`email/config.txt` is gitignored and contains SMTP credentials. Format:
```
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_SECURITY=tls
SMTP_USER=you@example.com
SMTP_PASS=yourpassword
FROM_NAME=Your Name
FROM_EMAIL=you@example.com
SUBJECT=Your subject line
```
