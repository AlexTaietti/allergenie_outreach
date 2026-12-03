# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Allergenie's lead pipeline. It finds UK food businesses (Foodyas.com), finds their contact email (their own website, then Facebook), disqualifies poor fits, scores the rest, drafts a tailored cold email, and sends it once a person approves it. It's a Python package (`src/outreach`) with one CLI (`outreach`) and a local Flask web UI. All state lives in one SQLite database, `data/outreach.db`.

**`docs/outreach-playbook.md` holds the requirements and hard-won lessons. Read it before changing any rule, score or email wording.** There is deliberately no AI/LLM in the repo: drafts come from rule-checked templates, and the user polishes them in a Claude chat via the "Copy brief for Claude" button. Don't add API calls.

## Pipeline

```
outreach scrape foodyas    → restaurants (stubs from discovery, then detail pages)
outreach scrape websites   → email + website_attempts (status, all emails, fit findings)
outreach scrape facebook   → email + fb_attempts (found / no_email / age_gated / deleted)
outreach hygiene           → hygiene (FSA food hygiene register) + restaurants.fhrs_id links
outreach osm               → osm_places (OpenStreetMap via Overpass) matched to hygiene → website/phone on leads
outreach qualify           → normalised_name, disqualified, fit/web/social/final score, tier, flags
outreach draft             → drafts (status 'draft'): the review queue
(web UI: a person approves) → drafts.status 'approved'
outreach send              → sends approved drafts only → drafts.status 'sent', email_sends
outreach inbox             → email_sends.outcome replied / bounced / unsubscribed (+ suppressions)
```

## Commands

```bash
pip install -e '.[browser,dev]'     # + `playwright install chromium` for Facebook
pytest                              # test suite (no network)
outreach --help                     # docs/USAGE.md has every flag
outreach web                        # http://127.0.0.1:5000
```

## Architecture Notes

- **Stable keys, never row position.** Restaurants are keyed by `foodyas_url`, crawl results by `website_key(clean_website(url))`, Facebook results by page ID, send state by email address. Re-sorting attached results to the wrong businesses twice before the database existed.
- **Database** (`db.py`): schema, migrations (`SCHEMA_VERSION`, `MIGRATIONS`), and shared write helpers. WAL mode; scrapers commit per item. Emails are stored lowercased. `STATE_SQL` derives a lead's state (new → scored → email_found → drafted → approved → sent → followed_up → replied/bounced/unsubscribed, or disqualified) from the data and is never stored. A `detail_scraped_at` / attempt timestamp of `''` means legacy import, date unknown.
- **text.py**: all cleaning rules (`email_problem`, `clean_website`, `normalise_name`, `greeting_name`, `personal_looking`, `domain_matches_business`). Personal-looking addresses are kept and flagged, never discarded.
- **qualify.py**: runs over the whole table, because chain detection and contacted matching need everyone. `rescore(ids)` re-scores a single lead after a UI edit. Chains are grouped by same name + website host or business email domain, or by a website host/email domain matching the branch names (common pub names aren't chains); `count_sites` counts distinct locations, so a venue listed twice counts once. Only large chains (`known_chains`, or more than `large_chain_listings` sites) are disqualified: small chains and hotels with a restaurant are leads (playbook Amendments, Dec 2026). `manual_status` include/exclude always wins.
- **segments.py / drafts.py**: segments match on category first, then name, then description. Sentences name allergens only by the 14 main allergens. `lint()` errors block approval (price, "free"/"trial", >1 link, HTML, legal overstatement, placeholders). Fixed text blocks are constants: version "a" of the full email is the playbook's exact text; the other hand-written versions (`*_VERSIONS`) and the short version (`SHORT_BODY_VERSIONS`, ≤ `SHORT_MAX_WORDS`) must keep the same wording rules. `choose_variant` picks length/version deterministically per lead (`[drafts]` config: `short_share`, `vary_text`, `first_email_link`); `drafts.variant` records it and `variant_stats` reports reply rates. First emails carry no link by default; the follow-up adds the demo link.
- **sender.py**: approved drafts only; no `List-Unsubscribe` header unless `list_unsubscribe_header` (it marks mail as bulk); working hours, `daily_limit`, random gaps between sends, bounce-rate pause, last-moment re-checks (`problem_with`); follow-ups thread via `In-Reply-To`/`References`. PECR: `business_type` sole_trader/partnership is never sent.
- **Website crawler**: the `find_emails.py` behaviour (robots.txt, honest UA, homepage + 3 contact pages, 0.5 s per-site delay, 12 s timeout, 1.5 MB cap, http fallback) plus fit findings. Threads crawl; all DB writes stay on the main thread. It stops after 10 consecutive unreachable sites without recording them.
- **Hygiene register** (`scrapers/hygiene.py`): FSA open data, per-council XML, downloaded only when republished. Has no business contact details (its email/website fields are the council's: never use them). `link()` needs a shared street token (and matching postcode district) when the lead has an address; name-only matches only for unique names in town; `hygiene_rejections` stores "not this business". Qualify uses it for +1 "awaiting inspection", a "left the register" flag (not an exclusion), and a mapped business type for blank categories. Register-only businesses become leads via `add_as_lead` (key `fhrs:<id>`).
- **OpenStreetMap** (`scrapers/osm.py`): one Overpass query per council (bbox from register coordinates, 2–98th percentile), only named food places with website/phone/email; matched to register entries within 150 m with name similarity ≥ 0.6 (generic names: identical, ≤ 50 m). Fills only empty lead fields (`email_source` 'osm'); `add_leads` skips Facebook/Linktree-only "websites". Fair use: endpoint fallback, back-off on busy, 30-day refetch. Credit "© OpenStreetMap contributors" wherever OSM data is shown.
- **Facebook scraper**: drives a real Chromium over CDP; `classify_page` separates about/age-gated/unavailable (retry, never recorded)/deleted/login-wall. Default 40 pages per run.
- **Web jobs** (`jobs.py`): run `python -m outreach …` subprocesses; only `JOB_KINDS` with validated fields; Stop = SIGINT. Exclusive kinds run one at a time.
- **Web UI**: server-rendered Jinja, vanilla JS, CSRF on every POST, localhost only, no auth.
- **Config**: `config/outreach.toml` (`appconfig.py`) holds business settings. Price and plan limits live there and never go in emails. `config/smtp.txt` (gitignored) holds SMTP/IMAP credentials; the old `email/config.txt` is still read as a fallback. Never print passwords.

## Data in git

`data/` still holds files committed before the database existed (old CSV backup, listings cache, attempts JSON, `emails.txt`). They're inputs to `outreach import-legacy`. Runtime files (`*.db`, `logs/`) are gitignored.
