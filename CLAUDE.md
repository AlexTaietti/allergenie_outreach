# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Allergenie's lead pipeline. It finds UK food businesses (Foodyas.com), finds their contact email (their own website, then Facebook), disqualifies poor fits, scores the rest, drafts a tailored cold email, and sends it once a person approves it. It's a Python package (`src/outreach`) with one CLI (`outreach`) and a local Flask web UI. All state lives in one SQLite database, `data/outreach.db`.

**`docs/outreach-playbook.md` holds the requirements and hard-won lessons. Read it before changing any rule, score or email wording.** There is deliberately no AI/LLM in the repo: drafts come from rule-checked templates, and the user polishes them in a Claude chat via the "Copy brief for Claude" button. Don't add API calls.

## Pipeline

```
outreach scrape foodyas    → restaurants (stubs from discovery, then detail pages)
outreach scrape websites   → email + website_attempts (status, all emails, fit findings) + restaurants.contact_form
outreach scrape facebook   → email + fb_attempts (found / no_email / age_gated / deleted)
   … --activity            → fb_activity + restaurants.last_post (A/B leads with an email, before emailing)
outreach verify            → email_verifications; dead addresses replaced (email_replacements)
outreach companies-house   → companies_house; business_type, dissolved/director flags
outreach fill-form DRAFT   → fills a form draft's contact form in a browser; the person sends → drafts.status 'sent' 
outreach qualify           → normalised_name, disqualified, fit/web/social/final score, tier, flags
outreach draft             → drafts (status 'draft'): the review queue
(web UI: a person approves) → drafts.status 'approved'
outreach send              → sends approved drafts only → drafts.status 'sent', email_sends
outreach inbox             → email_sends.outcome replied / bounced / unsubscribed (+ suppressions), replies (their words)
(web UI: Replies page)      → restaurants.deal_stage / next_action_at / next_action; replies.answered_at
(web UI: Calls page)        → calls (A/B leads with a phone, no email); an address they give → restaurants.email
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
- **segments.py / drafts.py**: segments match on category first, then name, then description. Sentences name allergens only by the 14 main allergens. `lint()` errors block approval (price, "free"/"trial", >1 link, HTML, legal overstatement, placeholders). Fixed text blocks are constants: version "a" of the full email is the playbook's exact text; the other hand-written versions (`*_VERSIONS`) and the short version (`SHORT_BODY_VERSIONS`, ≤ `SHORT_MAX_WORDS`) must keep the same wording rules. `choose_variant` picks length/version deterministically per lead (`[drafts]` config: `short_share`, `vary_text`, `first_email_link`), and `choose_close`/`choose_subject` the close (demo or sample, `sample_close_share`) and subject (`SUBJECTS`, `second_subject_share`); `drafts.variant` records them (e.g. `short-a-sample-s2`) and `variant_stats` reports reply rates by length, close and subject. First emails carry no link by default; the follow-up adds the demo link.
- **Dead addresses** (`db.DEAD_EMAILS_SQL`: verification `invalid`/`no_mx`, or a hard bounce) are excluded from `eligible_leads`, blocked by `approve()` and by `sender.problem_with`. `replacements.py` swaps them on every lead for the next usable website/Facebook address (skipping dead, suppressed and `domain_matches_business` misses), un-approves that lead's drafts and logs `email_replacements`; it runs from `verify`, `inbox`, the Bounced button and `outreach replace-dead-emails`. `replacements.recheck_no_mx` (DNS only, at the start of `verify` and `replace-dead-emails`) undoes `no_mx` results the old lookup got wrong: it drops the result and puts the address back on leads it was taken from, unless their new address was already contacted or changed by hand. Scrapers and `save_detail` never write a `db.bad_reason` address. `catch_all`/`error` are allowed with a review warning.
- **Re-scoring**: `cli.RESCORE_AFTER` commands (`scrape`, `verify`, `replace-dead-emails`, `inbox`) run `qualify` at the end when `conn.total_changes` moved, unless `--no-rescore` (job checkbox `NO_RESCORE`); `qualify` ends with `drafts.refresh_flags`, so draft flags follow the lead (`drafts.draft_flags` = lead flags + skipped checks (`unchecked`) + lint). A bounced send is not contact (`qualify`, `STATE_SQL`). `drafts.rewrite` recomposes an unsent draft from the lead's current details.
- **Sends vs outcomes**: `email_sends` rows with `attempts = 0` only hold an outcome for an address never emailed; use `db.SENT_EMAILS_SQL` (real sends) or `db.CONTACTED_EMAILS_SQL` (sends + replies/opt-outs), never `status = 'sent'` alone. A first-email draft must carry its lead's current address: `qualify` retargets drafts when it removes one and `problem_with` blocks a mismatch.
- **Replies** (`replies.py`, `/replies`): reply snippets (price lives only here) and a Claude brief for answering; `db.DEAL_STAGES`, `db.set_deal` (setting a stage marks replies answered). `variant_stats` counts interested/customers per version. Automatic opt-outs wait on the page until a person confirms or undoes them (`db.undo_optout`). `jobs.InboxWatcher` starts an `inbox` job every `[inbox] check_every_minutes` while `outreach web` runs.
- **Calls** (`calls.py`, `/calls`, table `calls`, v8): tier A/B leads with a phone and no email. `call_list` orders and dedupes (phone, name); `record_call` applies outcomes (address → manual email, interested/not interested → deal stage, not interested → do-not-contact). PECR: TPS/CTPS check before calling.
- **Companies House** (`companies_house.py`, table `companies_house`, v9): strict name + postcode-district/town match; only a "matched" result sets `business_type` (corporate/partnership) when unknown; qualify flags dissolved companies and directors (lead page: use a director as contact name). Key in `config/companies_house.txt` (gitignored) or `COMPANIES_HOUSE_API_KEY`; never print it.
- **sender.py**: approved drafts only; no `List-Unsubscribe` header unless `list_unsubscribe_header` (it marks mail as bulk); sending windows (`Sending.windows()`: one or several `working_hours` spans; a run waits for a later window the same day), `daily_limit`, random gaps between sends, bounce rate as a warning only (`bounce_warning`, over `max_bounce_rate`; never limits sending, by the user's choice), last-moment re-checks (`problem_with`), and a DNS-only mail-domain check before each first email (`check_mail_server` → `verify.mail_hosts`: dead = NXDOMAIN / no MX or address record / null MX → no_mx + replacement; a failed lookup is "unknown" and never dead; tests stub it in conftest `no_dns`); follow-ups thread via `In-Reply-To`/`References`. PECR: `business_type` sole_trader/partnership is never sent.
- **Website crawler**: the `find_emails.py` behaviour (robots.txt, honest UA, homepage + 3 contact pages, 0.5 s per-site delay, 12 s timeout, 1.5 MB cap, http fallback) plus fit findings and contact-form detection (`form_kind`: a `<form>` with a message box AND an email field that isn't a cookie banner/search/login/newsletter/comment/review/checkout form; 2+ of date/time/party size → `booking`, recorded apart in `findings["booking_form"]`; JS-drawn forms only from element classes (`FORM_JS_CLASS`), iframes (`FORM_IFRAME`) or inline HubSpot calls, never from plugin scripts/styles; only pages on the lead's own site (`same_site`). The first contact page → `findings["contact_form"]` → `restaurants.contact_form` (v10: NULL = not checked, '' = none; v11 reset found ones after a hand check); `captcha_on` → `form_captcha` visible/invisible; `--check-forms` re-crawls unchecked tier A/B sites). `drafts.form_leads` drafts form messages: no-email leads (known forms first, no-form sites skipped), or with `with_email` leads not yet emailed whose site has a form. Threads crawl; all DB writes stay on the main thread. After 10 consecutive unreachable sites it checks the connection (`network_ok`, `PROBE_URLS`; stubbed offline in conftest): if it works it records them and carries on, otherwise it stops without recording them.
- **Contact forms** (`formfill.py`, job `fill-form`, review "Fill in their form"): Playwright persistent context (`data/form-browser`), headed. `COLLECT_JS` picks the form with a visible textarea and tags fields; `classify`/`plan` map them to sender values (`[sender]` incl. `phone`) and fill only empty, visible fields — never hidden ones (honeypots), tick boxes, selects or CAPTCHAs, and never clicks Send. A submit followed by new thank-you text (`SUCCESS`) marks the draft sent. CAPTCHAs can load only once the form is used, so `_captcha_now` re-checks the live page after filling and in `_wait`; the crawler's `form_captcha` only covers the static HTML. Hand-check results and known misses are in the playbook ("Contact forms"). The crawler adds `form_captcha` and `no_sales` (`NO_SALES`) to findings; qualify flags `NO_SALES_FLAG` and `form_leads` skips it. The browser test in `tests/test_formfill.py` runs only when Chromium is available (`OUTREACH_TEST_CHROMIUM` for a custom binary).
- **Facebook scraper**: drives a real Chromium over CDP; `classify_page` separates about/age-gated/unavailable (retry, never recorded)/deleted/login-wall. Default 40 pages per run.
- **Web jobs** (`jobs.py`): run `python -m outreach …` subprocesses; only `JOB_KINDS` with validated fields; Stop = SIGINT. Exclusive kinds run one at a time.
- **Web UI**: server-rendered Jinja, vanilla JS, CSRF on every POST, localhost only, no auth.
- **Config**: `config/outreach.toml` (`appconfig.py`) holds business settings. Price and plan limits live there and never go in emails. `config/smtp.txt` (gitignored) holds SMTP/IMAP credentials; the old `email/config.txt` is still read as a fallback. Never print passwords.

## Data in git

`data/` still holds files committed before the database existed (old CSV backup, listings cache, attempts JSON, `emails.txt`). They're inputs to `outreach import-legacy`. Runtime files (`*.db`, `logs/`) are gitignored.
