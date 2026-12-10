# Allergenie outreach

Find UK food businesses that fit Allergenie, find their contact email, write a
tailored cold email, and send it safely, with a person approving every email.

```
scrape Foodyas ─► find emails (websites, Facebook) ─► qualify & score ─► draft
     ─► review queue (you approve) ─► send (warm-up limits, working hours) ─► inbox (replies, bounces, opt-outs)
```

All state lives in one SQLite database (`data/outreach.db`). Every stage is
resumable and idempotent: stop it at any point (Ctrl+C, or **Stop** in the web
UI) and the next run carries on. The requirements and hard-won lessons behind
the rules are in [docs/outreach-playbook.md](docs/outreach-playbook.md).

**No AI in the loop.** Drafts are assembled from fixed, rule-checked templates.
Nothing calls an API or costs tokens. To polish a draft with Claude, the review
queue has a **Copy brief for Claude** button: paste it into a chat, then paste
the result back. The same rules are re-checked before you can approve it.

## Setup

Requires Python 3.11+.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[browser,dev]'
playwright install chromium   # only for the Facebook scraper
```

Then:

1. Copy `config/smtp.example.txt` to `config/smtp.txt` (it's gitignored) and fill in
   your mailbox's SMTP and IMAP settings. Send from your real mailbox, with SPF,
   DKIM and DMARC passing.
2. Check `config/outreach.toml`: the sender, the demo link, the daily limit
   (warm-up), working hours, known chains and tier thresholds.

### Moving over from the old scripts or the hand-built CSV

```bash
outreach import-legacy     # CSV + JSON progress files in data/ (+ find_emails_progress.jsonl)
outreach qualify           # clean emails, disqualify, score
outreach status
```

The import also carries over the columns added by hand: `contacted`,
`social_activity`/`last_post`, `web_findings` (as a note), and `message`, which
becomes a draft in the review queue. It also picks up `find_emails.py` output.
Rows are matched on Foodyas URL or website, never on row position.

## Daily routine

```bash
outreach web              # http://127.0.0.1:5000
```

1. **Review**: read the drafts, edit or reject, and approve the good ones. Flags show
   what to check: personal-looking addresses (kept on purpose), domain
   mismatches, odd greeting names, a deleted Facebook page, sensitive context,
   and PECR business type. Anything marked ✗ breaks a rule and blocks approval.
   If the address is wrong, change it in the draft's **To** field: it's saved on the
   lead (and kept by every future qualify run) and checked again.
2. **Send approved emails**: start the send job and leave it running. It sends one
   email at a time, 12–35 minutes apart, in working hours, up to the daily
   limit, and pauses itself if bounces go above 2.5%. First emails are plain text
   with no link (the demo link goes in the follow-up). Half are a short version
   (~120 words); the dashboard shows which version gets more replies.
3. **Check inbox**: replies, hard bounces and opt-outs are recorded. Opt-outs and
   bounces are suppressed immediately.
4. **Write drafts**: the next batch of best-fit leads, and the single follow-up for
   emails sent 4+ days ago with no reply.

The other pages:
- **Leads**: filter by state (new → scored → email found → drafted → approved → sent →
  followed up → replied / bounced / unsubscribed), tier, flag or disqualification
  reason; edit a lead; include or exclude it by hand; mark outcomes.
- **Emails**: clean up junk addresses.
- **Jobs**: run any stage with a live log.

There's no login, so it binds to localhost only. Don't expose it to a network.

## Command line

Everything in the web UI is also a command:

```bash
outreach scrape foodyas --city Bristol
outreach scrape websites                 # 8 sites at a time, polite, best leads first
outreach scrape facebook                 # 40 pages per run (login wall after ~45–50)
outreach qualify
outreach draft --limit 20 --min-tier B
outreach send --dry-run
outreach send                            # approved drafts only
outreach inbox
outreach status
```

See [docs/USAGE.md](docs/USAGE.md) for every command and flag.

## Development

```bash
pytest
```

```
src/outreach/
  cli.py              `outreach` command
  db.py               SQLite schema, migrations, lead states
  appconfig.py        config/outreach.toml
  text.py             cleaning names, websites and emails (junk, platform, personal)
  segments.py         cuisine/business segments and their allergen sentences
  qualify.py          disqualification rules, fit scoring, flags
  drafts.py           email templates, contact-form and follow-up versions, linter
  replacements.py     swap dead (invalid / no-MX / bounced) addresses for another one found
  replies.py          reply snippets and the brief for answering a reply
  calls.py            call list for good leads with a phone but no email
  formfill.py         fill in a lead's contact form in a browser window (you click Send)
  companies_house.py  company type (PECR), status and directors from Companies House
  importer.py         one-off import of the old CSV/JSON files
  scrapers/           foodyas.py, website.py, facebook.py
  mailer/             config.py, sender.py, inbox.py, verify.py
  jobs.py             background jobs for the web UI
  web/                Flask app, templates, static
config/               outreach.toml, smtp.txt (yours, gitignored)
docs/                 USAGE.md, outreach-playbook.md
data/                 outreach.db, logs/
tests/
```

This isn't legal advice. Check the ICO's PECR guidance for B2B email to sole
traders and partnerships.
