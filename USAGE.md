# Script Usage Reference

Quick reference for every script in this project, with all flags and their
defaults. Flags were taken from the argument-parsing code in each script (not
just the docstrings, which are out of date in a few places — see
[Gotchas](#gotchas)).

All scripts resolve paths relative to the project root, so they can be run from
any directory. Commands below assume you are in the project root.

---

## Pipeline at a glance

```
1. scrapers/foodyas_scraper.py         → builds data/foodyas_uk_restaurants.csv
2. scrapers/website_email_crawler.py   → fills `email` (and `phone`) from restaurant websites
   scrapers/foodyas_scraper.py --fill-emails-web   (older, lighter alternative)
   scrapers/fb_email_scraper.py        → fills `email` from Facebook About pages
3. email/verify.py                     → checks addresses (MX + SMTP handshake); sender skips invalid / no_mx
4. email/sender.py                     → sends the outreach email
   email/export_emails.py              → dumps emails to a plain text file
```

Every stage is resumable: interrupt with `Ctrl+C` and re-run the same command
to continue where it left off.

---

## Setup

```bash
pip install requests beautifulsoup4 playwright websocket-client dnspython
playwright install chromium
```

| Package            | Needed by                                              |
|--------------------|--------------------------------------------------------|
| `requests`, `beautifulsoup4` | all scrapers                                 |
| `playwright`       | `fb_email_scraper.py`; `website_email_crawler.py` (fallback for blocked/JS sites) |
| `websocket-client` | `fb_email_scraper.py`                                  |
| `dnspython`        | `email/verify.py`                                      |

---

## 1. `scrapers/foodyas_scraper.py` — scrape Foodyas listings

Scrapes UK restaurant listings from foodyas.com into
`data/foodyas_uk_restaurants.csv`.

This script has **three modes**, chosen by the first argument.

### Mode A — scrape listings (default)

```bash
python3 scrapers/foodyas_scraper.py                     # full UK scrape
python3 scrapers/foodyas_scraper.py --city Aberdeen     # one city only
python3 scrapers/foodyas_scraper.py --city "Milton Keynes"
```

| Flag            | Value     | Default | Description |
|-----------------|-----------|---------|-------------|
| `--city NAME`   | city name | all UK  | Scrape only this city. Must match the name on foodyas.com (case-insensitive). Uses the listings cache if the city is already in it. |

### Mode B — fill emails from websites (`--fill-emails-web`)

```bash
python3 scrapers/foodyas_scraper.py --fill-emails-web
python3 scrapers/foodyas_scraper.py --fill-emails-web --workers 10
python3 scrapers/foodyas_scraper.py --fill-emails-web --retry-failed
python3 scrapers/foodyas_scraper.py --fill-emails-web --overwrite
python3 scrapers/foodyas_scraper.py --fill-emails-web --csv path/to/file.csv
```

> `--fill-emails-web` **must be the first argument**, or it is ignored and a
> full scrape starts instead.

Checks only the homepage plus `/contact`, `/contact-us`, `/about`, `/about-us`.
For a deeper crawl use `website_email_crawler.py` (below).

| Flag              | Value | Default | Description |
|-------------------|-------|---------|-------------|
| `--workers N`     | int   | `5`     | Websites fetched in parallel. |
| `--retry-failed`  | —     | off     | Ignore the attempts file and re-check sites that previously returned no email. |
| `--overwrite`     | —     | off     | Also re-check rows that already have an email. |
| `--csv PATH`      | path  | `data/foodyas_uk_restaurants.csv` | CSV to read and update. |

### Mode C — test one restaurant page (`--demo`)

```bash
python3 scrapers/foodyas_scraper.py --demo "https://www.foodyas.com/GB/Aberdeen/257391867673665/The-Ashvale"
```

> `--demo URL` **must be the first argument**. Prints the scraped fields;
> writes nothing. Useful for checking the HTML selectors still work.

### Files

| File | Purpose |
|------|---------|
| `data/foodyas_uk_restaurants.csv` | Output |
| `data/foodyas_listings_cache.json` | Discovered cities + listings (delete to force rediscovery) |
| `data/foodyas_progress.json` | Detail pages already scraped |
| `data/foodyas_web_attempts.json` | Websites already tried by `--fill-emails-web` |
| `data/foodyas_scraper.log` | Log |

Fixed delay between requests: 2.5 s (`DELAY` constant in the script, no flag).

---

## 2a. `scrapers/website_email_crawler.py` — crawl websites for emails

For each row with a `website` but no `email`: fetch the homepage, discover
same-domain links (contact/about pages first), crawl up to `--max-pages`, and
collect emails and phone numbers. Falls back to Playwright if plain HTTP is
blocked or the page is JS-only.

```bash
python3 scrapers/website_email_crawler.py
python3 scrapers/website_email_crawler.py --limit 50
python3 scrapers/website_email_crawler.py --max-pages 10 --delay 1
python3 scrapers/website_email_crawler.py --city London
python3 scrapers/website_email_crawler.py --retry-failed
python3 scrapers/website_email_crawler.py --test --limit 5      # dry run
python3 scrapers/website_email_crawler.py --fill-phones
```

| Flag              | Value     | Default | Description |
|-------------------|-----------|---------|-------------|
| `--limit N`       | int       | all     | Stop after N websites. |
| `--max-pages N`   | int       | `15`    | Max pages crawled per site. |
| `--delay S`       | float     | `0`     | Seconds between page fetches. |
| `--city NAME`     | city name | all     | Only rows whose `city` matches (case-insensitive). |
| `--retry-failed`  | —         | off     | Ignore the attempts file; re-crawl sites that found nothing. |
| `--test`          | —         | off     | Dry run: print results to stdout (`name ⇥ website ⇥ emails ⇥ phones`); does not touch the CSV or attempts file. |
| `--fill-phones`   | —         | off     | Target rows that have a website but **no phone** (instead of no email). Ignores the attempts file. |
| `--csv PATH`      | path      | `data/foodyas_uk_restaurants.csv` | CSV to read and update. |

When an email/phone is found, the first one is written to the CSV (phone only
if the row had none). Progress is checkpointed every 10 sites.

### Files

| File | Purpose |
|------|---------|
| `data/website_email_attempts.json` | Websites already crawled (with emails found) |
| `data/website_email_crawler.log` | Log |

---

## 2b. `scrapers/fb_email_scraper.py` — emails from Facebook pages

For each row with a `restaurant_id` (Facebook page ID) but no `email`, opens
the Facebook About page in a real browser and extracts the email.

```bash
python3 scrapers/fb_email_scraper.py
python3 scrapers/fb_email_scraper.py --delay 6 --limit 100
python3 scrapers/fb_email_scraper.py --city Leeds
python3 scrapers/fb_email_scraper.py --use-chrome
python3 scrapers/fb_email_scraper.py --retry-failed
```

| Flag              | Value     | Default | Description |
|-------------------|-----------|---------|-------------|
| `--delay S`       | float     | `5`     | Seconds between pages. Keep it human-speed. |
| `--limit N`       | int       | all     | Stop after N venues. |
| `--city NAME`     | city name | all     | Only rows whose `city` matches (case-insensitive). |
| `--use-chrome`    | —         | off     | Use your installed Google Chrome with your real profile (logged-in cookies) instead of a fresh Playwright Chromium. Helps when Facebook shows a login wall. **Kills all running Chrome processes first** — save your work in Chrome before using it. |
| `--retry-failed`  | —         | off     | Ignore the attempts file; re-check venues that previously returned no email. |
| `--csv PATH`      | path      | `data/foodyas_uk_restaurants.csv` | CSV to read and update. |

If Facebook redirects to its login page (rate-limited), the script saves
progress and stops. Wait a while, then re-run (or try `--use-chrome`).
Checkpoints every 25 venues.

### Wrapper: `scripts/start_fb_scraping.sh`

```bash
./scripts/start_fb_scraping.sh                       # installs Playwright if missing, then runs
./scripts/start_fb_scraping.sh --delay 8 --limit 50  # all args forwarded to fb_email_scraper.py
```

### Files

| File | Purpose |
|------|---------|
| `data/fb_email_attempts.json` | FB page IDs already visited (hit or miss) |
| `data/fb_email_scraper.log` | Log |

---

## 3. `email/verify.py` — verify addresses before sending

MX lookup + SMTP `RCPT TO` handshake for each unique email in the CSV. Sends no
email. Tags each address `valid`, `invalid`, `no_mx`, `catch_all`, or `error`.

```bash
python3 email/verify.py                  # verify everything not yet checked
python3 email/verify.py --limit 100
python3 email/verify.py --retry-errors   # re-check addresses that errored
python3 email/verify.py --status         # show counts only
```

| Flag              | Value | Default | Description |
|-------------------|-------|---------|-------------|
| `--limit N`       | int   | all     | Verify at most N addresses this run. |
| `--retry-errors`  | —     | off     | Also re-check addresses whose previous result was `error` (other results are kept). |
| `--status`        | —     | —       | Print counts and exit. |
| `--csv PATH`      | path  | `data/foodyas_uk_restaurants.csv` | CSV to read emails from. |

Results go to `data/email_verification.json`; log in `data/email_verify.log`.
`sender.py` and `export_emails.py` read this file and leave out addresses
tagged `invalid` or `no_mx`. `catch_all` and `error` addresses are still sent.
If the mail server refuses the verifier's own sender address, the result is
`error`, not `invalid`, so a refusal aimed at the verifier can't block a real
address.

> Outbound port 25 is blocked on many home ISPs, which makes every address
> come back as `error`. Run from a server if that happens.

---

## 4. `email/sender.py` — send the outreach email

Sends `email/template.html` to every CSV row with an email that has not
already been sent, skipping addresses `verify.py` tagged `invalid` or `no_mx`.
Uses SMTP settings from `email/config.txt`.

```bash
python3 email/sender.py --status                       # counts: sent / failed / pending
python3 email/sender.py --test-send you@example.com    # send one test to yourself
python3 email/sender.py --batch 50 --dry-run           # preview the next 50, send nothing
python3 email/sender.py --batch 50                     # send the next 50
python3 email/sender.py --batch 50 --delay 5
python3 email/sender.py --batch 50 --filter-email gmail.com
python3 email/sender.py --list-blocked                 # report invalid / no_mx addresses
```

| Flag                   | Value  | Default | Description |
|------------------------|--------|---------|-------------|
| `--batch N`            | int    | `50`    | Number of emails to send this run. |
| `--delay S`            | float  | `2`     | Base seconds between sends; actual delay is randomised to 50–150 % of this. |
| `--filter-email TEXT`  | string | none    | Only send to addresses containing TEXT (e.g. `gmail.com`). |
| `--dry-run`            | —      | off     | Log who would be emailed without sending. Writes nothing to `data/email_status.json`, so a real run afterwards targets the same addresses. Still needs a valid `email/config.txt` and `email/template.html`. |
| `--status`             | —      | —       | Print sent / failed / pending / skipped counts and exit (accepts `--csv`). |
| `--list-blocked`       | —      | —       | Write every CSV address tagged `invalid` / `no_mx` to `data/blocked_emails.csv` with its send status, list any that were already sent, and exit (accepts `--csv`). |
| `--ignore-verification`| —      | off     | Send to `invalid` / `no_mx` addresses too. |
| `--test-send ADDRESS`  | email  | —       | Send one email to ADDRESS and exit. Not recorded in the status file. |
| `--csv PATH`           | path   | `data/foodyas_uk_restaurants.csv` | CSV to read recipients from. |

Rows marked `failed` are retried automatically on the next run. Status is
checkpointed every 10 sends.

### Verifying after the fact

The sender reads `data/email_verification.json` again on every run. Running
`verify.py` after you've queued or dry-run a batch still removes bad addresses
from the next real send. For addresses that already went into something else
(drafts in another tool, an exported list):

```bash
python3 email/verify.py                  # verify whatever hasn't been checked yet
python3 email/sender.py --list-blocked   # → data/blocked_emails.csv
python3 email/export_emails.py           # regenerate data/emails.txt without them
```

`data/blocked_emails.csv` has `email, name, verify_status, verify_detail,
send_status`. Rows with `send_status = sent` were emailed before verification
and have probably bounced.

### Files

| File | Purpose |
|------|---------|
| `email/config.txt` | SMTP settings (template auto-created on first run) |
| `email/template.html` | HTML body (example auto-created if missing) |
| `email/plain.txt` | Optional plain-text version; auto-generated from the HTML if absent |
| `data/email_status.json` | `email → sent/failed` (the CSV itself is never modified) |
| `data/email_verification.json` | Read-only here: `invalid` / `no_mx` addresses are skipped |
| `data/blocked_emails.csv` | Written by `--list-blocked` |
| `data/send_emails.log` | Log |

`email/config.txt` format:

```
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_SECURITY=tls          # tls = STARTTLS on 587, ssl = port 465
SMTP_USER=you@example.com
SMTP_PASS=yourpassword
FROM_NAME=Your Name
FROM_EMAIL=you@example.com
SUBJECT=Your subject line
```

---

## 5. `email/export_emails.py` — export emails to a text file

Writes every unique email from the CSV (lowercased, one per line) to a text file.
Addresses `verify.py` tagged `invalid` or `no_mx` are left out.

```bash
python3 email/export_emails.py
python3 email/export_emails.py --filter-email gmail --out gmail_only.txt
```

| Flag                  | Value  | Default             | Description |
|-----------------------|--------|---------------------|-------------|
| `--out PATH`          | path   | `data/emails.txt`   | Output file. |
| `--filter-email TEXT` | string | none                | Only addresses containing TEXT. |
| `--include-invalid`   | —      | off                 | Keep `invalid` / `no_mx` addresses. |
| `--csv PATH`          | path   | `data/foodyas_uk_restaurants.csv` | CSV to read. |

---

## Common recipes

```bash
# Fresh city, end to end
python3 scrapers/foodyas_scraper.py --city Bristol
python3 scrapers/website_email_crawler.py --city Bristol
python3 scrapers/fb_email_scraper.py --city Bristol
python3 email/verify.py
python3 email/sender.py --test-send you@example.com
python3 email/sender.py --batch 50

# Preview what the crawler finds without changing anything
python3 scrapers/website_email_crawler.py --test --limit 10

# Start a scraper stage over from scratch: delete its attempts/progress file, e.g.
rm data/website_email_attempts.json
```

---

## Gotchas

- **Unknown or misspelled flags are silently ignored** — none of the scripts
  use `argparse`. If a run doesn't behave as expected, check the spelling.
  A numeric flag missing its value (e.g. `--limit` at the end) errors out, but
  in the crawler, FB scraper and verifier `--csv` with no path silently falls
  back to the default CSV.
- **`foodyas_scraper.py`**: `--fill-emails-web` and `--demo` only work as the
  *first* argument.
- **Out-of-date docstrings** (trust this file over the script headers):
  - `website_email_crawler.py` advertises `--workers` — it is not implemented
    (crawling is sequential), and its default delay is `0`, not `1.5`.
  - `start_fb_scraping.sh` header shows `--batch 100` — the FB scraper has no
    `--batch` flag; use `--limit`.
- **`website_email_crawler.py --fill-phones`** also writes any email it finds,
  replacing an email the row may already have.
