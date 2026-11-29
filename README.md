# Allergenie outreach

Find UK restaurants, collect their contact emails, and send them the Allergenie
outreach email — with a local web interface for managing it all.

```
Foodyas.com listings ─► detail pages ─► website crawl ─┐
                                      └► Facebook About ┴─► verify ─► send
```

Everything is stored in one SQLite database (`data/outreach.db`). Every stage is
resumable: stop it at any point (Ctrl+C, or **Stop** in the web UI) and the next
run picks up where it left off.

## Setup

Requires Python 3.10+.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[browser,dev]'
playwright install chromium   # only needed for the Facebook scraper / JS-heavy websites
```

Then create `config/smtp.txt` from `config/smtp.example.txt` (it's gitignored).

### Moving over from the old scripts

If you have data from the old CSV-based scripts in `data/`, import it once:

```bash
outreach import-legacy
outreach status
```

This reads `foodyas_uk_restaurants.csv` (or the `.bak`), the listings cache and
all the JSON progress files. It's safe to re-run, and it never overwrites values
already in the database unless you pass `--overwrite`. The old files are left
untouched. If you had `email/config.txt`, it's still read, but move it to
`config/smtp.txt`.

## Web interface

```bash
outreach web          # http://127.0.0.1:5000
```

- **Dashboard**: the pipeline funnel, where emails came from, and top cities.
- **Restaurants**: search and filter all 240k listings (city, email status,
  source, verification, send status), edit any field, add notes, mark
  *do not contact*, pick a different email from what the crawler found, and
  export the current filter as CSV.
- **Emails**: one row per address. Sort by "shared by most restaurants" to find
  junk like `privacy@linktr.ee`, then **Junk** it: removed everywhere and
  suppressed, so it's never emailed.
- **Outreach**: edit the email template with a live preview, see who's next,
  send a test, and send a batch (dry run by default).
- **Jobs**: run any pipeline stage in the background with a live log, and stop it.

There's no login, so it binds to localhost only. Don't expose it to a network.

## Command line

Everything the web UI does is also a command:

```bash
outreach status                                   # counts at every stage
outreach scrape foodyas --city Bristol            # listings + detail pages
outreach scrape websites --workers 4              # crawl sites for emails
outreach scrape facebook --limit 100              # Facebook About pages
outreach verify                                   # MX + SMTP check
outreach send --batch 50 --dry-run                # preview
outreach send --batch 50                          # send for real
outreach export emails                            # data/emails.txt
```

See [docs/USAGE.md](docs/USAGE.md) for every command and flag.

## Development

```bash
pytest
```

Layout:

```
src/outreach/
  cli.py              `outreach` command
  db.py               SQLite schema and data access
  importer.py         one-off import of the old CSV/JSON files
  scrapers/           foodyas.py, website.py, facebook.py
  mailer/             config.py (SMTP + template), sender.py, verify.py
  jobs.py             background jobs for the web UI
  web/                Flask app, templates, static
config/               email_template.html, smtp.txt (yours, gitignored)
data/                 outreach.db, logs/
tests/
```
