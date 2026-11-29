# Command reference

Every command is `outreach <command>`. Run `outreach <command> --help` for the
same information. Unknown or misspelled flags are an error.

Global options (before the command):

| Flag | Description |
|------|-------------|
| `--db PATH` | Database file (default `data/outreach.db`, or `$OUTREACH_DB`) |
| `-v`, `--verbose` | Debug logging |

Each command logs to the terminal and to `data/logs/<command>.log`.

---

## `outreach status`

Counts at every stage: listings, scraped, with website, with email, crawled,
Facebook visited, sent, failed, suppressed, and how many addresses are eligible
to send.

## `outreach import-legacy`

One-off import of the pre-database files from `data/`.

| Flag | Default | Description |
|------|---------|-------------|
| `--data-dir DIR` | `data/` | Where the old files are |
| `--csv PATH` | `data/foodyas_uk_restaurants.csv`, else `.csv.bak` | Restaurants CSV |
| `--overwrite` | off | CSV values replace values already in the database |

Imports: the restaurants CSV, `foodyas_listings_cache.json` (unscraped listings
become stubs), `foodyas_progress.json`, `website_email_attempts.json`,
`fb_email_attempts.json`, `email_status.json` and `email_verification.json`. The
old files record no dates, so imported rows show "before migration" in the UI.

---

## `outreach scrape foodyas`

Two phases. **discover** walks the A–Z city index and every city's listing pages
to find restaurants, which are stored as stubs. **details** scrapes the detail
page of every stub. Both are resumable.

| Flag | Default | Description |
|------|---------|-------------|
| `--phase {all,discover,details}` | `all` | Which phase(s) to run |
| `--city NAME` | all UK | Only this city (name as on foodyas.com, case-insensitive) |
| `--limit N` | all | Stop after N detail pages |
| `--refresh` | off | Re-walk the city index and listing pages to find new restaurants. Full discovery is otherwise done once. |
| `--demo URL` | — | Scrape one restaurant page and print it; stores nothing. Useful for checking the selectors still work. |

The delay between requests is 2.5 s (`DELAY` in `scrapers/foodyas.py`).

## `outreach scrape websites`

For each restaurant with a website and no email, crawl the site and collect
emails and UK phone numbers. It fetches the homepage, then same-domain links with
contact/about pages first, up to `--max-pages`. It falls back to Playwright for
403s and JS-only pages, if Playwright is installed. When several restaurants
share a website (chains), the site is crawled once and the result goes to all
of them.

| Flag | Default | Description |
|------|---------|-------------|
| `--limit N` | all | Stop after N websites |
| `--max-pages N` | 15 | Pages per site |
| `--delay S` | 0 | Seconds between page fetches |
| `--workers N` | 1 | Sites crawled in parallel |
| `--city NAME` | all | Only this city |
| `--retry-failed` | off | Re-crawl sites that found nothing before |
| `--fill-phones` | off | Target rows with a website but **no phone** instead. Only fills empty fields. |
| `--test` | off | Dry run: print `name ⇥ website ⇥ emails ⇥ phones`, store nothing |

If 10 sites in a row are unreachable, the crawler assumes your connection is
down. It stops without marking those sites as crawled.

## `outreach scrape facebook`

For each scraped restaurant with a Facebook page id and no email, open
`facebook.com/<id>/about` in a real browser and take the email. Needs
`pip install -e '.[browser]'` and `playwright install chromium`, or use
`scripts/start_fb_scraping.sh`, which installs them.

| Flag | Default | Description |
|------|---------|-------------|
| `--delay S` | 5 | Seconds between pages. Keep it human-speed. |
| `--limit N` | all | Stop after N pages |
| `--city NAME` | all | Only this city |
| `--retry-failed` | off | Re-visit pages that had no email |
| `--use-chrome` | off | Use your installed Chrome with your real profile (logged-in cookies). **Kills all running Chrome processes first.** |

If Facebook shows a login wall (rate limiting), it stops cleanly with exit code 2.
Wait, then re-run (or try `--use-chrome`).

---

## `outreach verify`

MX lookup plus SMTP `RCPT TO` handshake for every address not yet checked. Sends
no email. Results are `valid`, `invalid`, `catch_all`, `no_mx` or `error`. The
sender skips `invalid` and `no_mx`.

| Flag | Default | Description |
|------|---------|-------------|
| `--limit N` | all | Verify at most N addresses |
| `--retry-errors` | off | Re-check addresses that errored |
| `--status` | — | Print counts and exit |

Outbound port 25 is blocked on many home ISPs, which makes everything come back
as `error`. Run it from a server if that happens.

## `outreach send`

Send `config/email_template.html` to the next batch of eligible addresses. An
address is eligible if it:

- is on at least one restaurant, and none of its restaurants is *do not contact*
- isn't suppressed
- hasn't been sent to (failed sends are retried)
- didn't verify as `invalid` or `no_mx` (override with `--include-invalid`)
- looks like a real address (crawler junk such as `logo@2x.png` is skipped)

Each address gets one email, however many restaurants share it. The message is
`multipart/alternative`: the HTML plus a plain-text part from
`config/email_plain.txt`, or generated from the HTML.

| Flag | Default | Description |
|------|---------|-------------|
| `--batch N` | 50 | Emails this run |
| `--delay S` | 2 | Base seconds between sends, randomised to 50–150% |
| `--filter-email TEXT` | — | Only addresses containing TEXT, e.g. `gmail.com` |
| `--city NAME` | — | Only restaurants in this city |
| `--include-invalid` | off | Also send to addresses that verified invalid / no MX |
| `--dry-run` | off | List who would be emailed; send and record nothing |

## `outreach send-test ADDRESS`

Send one copy to ADDRESS. Nothing is recorded.

---

## `outreach export csv` / `outreach export emails`

| Command | Flags | Output |
|---------|-------|--------|
| `export csv` | `--out PATH` (default `data/restaurants_export.csv`), `--include-stubs` | Restaurants in the original CSV column order, plus `email_source, notes, do_not_contact, send_status, verification` |
| `export emails` | `--out PATH` (default `data/emails.txt`), `--filter-email TEXT` | Unique addresses, one per line |

The web UI's **Export CSV** button exports whatever the Restaurants page is
currently filtered to.

## `outreach web`

| Flag | Default |
|------|---------|
| `--host` | `127.0.0.1` |
| `--port` | `5000` |
| `--debug` | off |

---

## Files

| Path | What |
|------|------|
| `data/outreach.db` | Everything: restaurants, attempts, verification, sends, suppressions, jobs |
| `data/logs/*.log` | Per-command logs; `data/logs/jobs/<id>.log` for web jobs |
| `config/smtp.txt` | SMTP credentials (gitignored). Template: `config/smtp.example.txt` |
| `config/email_template.html` | Email body (editable in the web UI) |
| `config/email_plain.txt` | Optional hand-written plain-text version |

`config/smtp.txt` keys: `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY` (`tls`/`ssl`),
`SMTP_USER`, `SMTP_PASS`, `FROM_NAME`, `FROM_EMAIL`, `SUBJECT`, and optionally
`UNSUBSCRIBE_EMAIL` for the `List-Unsubscribe` header (defaults to `FROM_EMAIL`).

## Recipes

```bash
# A new city, end to end
outreach scrape foodyas --city Bristol
outreach scrape websites --city Bristol --workers 4
outreach scrape facebook --city Bristol
outreach verify
outreach send-test you@example.com
outreach send --city Bristol --batch 50 --dry-run
outreach send --city Bristol --batch 50

# Look for restaurants added to Foodyas since the last full discovery
outreach scrape foodyas --phase discover --refresh

# Inspect the database directly
sqlite3 data/outreach.db "SELECT city, COUNT(*) FROM restaurants WHERE email != '' GROUP BY city"
```
