# Command reference

Every command is `outreach <command>`; `outreach <command> --help` shows the same
flags. Unknown or misspelled flags are an error. Each command logs to the
terminal and to `data/logs/<command>.log`.

Global options (before the command): `--db PATH` (default `data/outreach.db`, or
`$OUTREACH_DB`), `-v` / `--verbose`.

Typical order: `scrape foodyas` → `scrape websites` → `scrape facebook` →
`qualify` → `draft` → review in the web UI → `send` → `inbox`. Re-run `qualify`
after any scrape or import.

---

## Data collection

### `outreach scrape foodyas`

**discover** walks the A–Z city index and every city's listing pages (listings
are stored as stubs). **details** scrapes each stub's detail page.

| Flag | Default | Description |
|------|---------|-------------|
| `--phase {all,discover,details}` | `all` | Which phase(s) to run |
| `--city NAME` | all UK | Only this city (case-insensitive) |
| `--limit N` | all | Stop after N detail pages |
| `--refresh` | off | Re-walk the index to find restaurants added since full discovery |
| `--demo URL` | — | Scrape one page and print it; stores nothing |

### `outreach scrape websites`

Ported from the tested `find_emails.py`. It visits the homepage plus up to 3
same-host pages whose path looks like contact, get-in-touch, about, find-us,
book, reserve, enquire, catering, events or privacy, with contact pages first.
It extracts emails from `mailto:` links, Cloudflare `data-cfemail`,
"name [at] domain [dot] co [dot] uk" spellings and a plain regex, and drops
junk. It picks the best address (the site's own domain, then info@, hello@,
contact@, bookings@ and so on) and keeps all the others.

It's polite: it respects robots.txt, sends an honest User-Agent, waits 0.5 s
between requests to a site, times out after 12 s, caps pages at 1.5 MB and
falls back to http. Each site gets a status: `found`, `no email on site`,
`blocked by robots.txt` or `site unreachable`. While on the site it records fit
signals (allergen info, several sites, street trading, events/catering, buffet,
retail-only, third-party kitchen, an existing allergen filter, closure notices).
Social and ordering links (Facebook, Linktree, Deliveroo, Uber Eats, Just Eat,
OpenTable, Etsy, Wix editor links, youtu.be…) are never crawled. Best leads go
first. A website shared by several listings is crawled once. If 10 sites in a
row are unreachable, it stops without recording them (your network is probably
down).

| Flag | Default | Description |
|------|---------|-------------|
| `--limit N` | all | Stop after N websites |
| `--workers N` | 8 | Sites crawled in parallel |
| `--extra-pages N` | 3 | Contact/about pages per site besides the homepage |
| `--delay S` | 0.5 | Seconds between requests to one site |
| `--city NAME` | all | Only this city |
| `--retry-failed` | off | Re-crawl sites that found nothing before |
| `--all` | off | Also crawl leads that already have an email, to read website fit signals |
| `--fill-phones` | off | Target rows with a website but no phone |
| `--test` | off | Dry run: print results, store nothing |

### `outreach scrape facebook`

Reads the email from each lead's Facebook About page in a real browser. Needs
`pip install -e '.[browser]'` and `playwright install chromium`.

Logged out, Facebook shows a login wall after roughly 45–50 page loads, so runs
default to 40 pages at a slow, jittered pace. "This page isn't available at the
moment" usually means rate limiting: it pauses and retries once, never records a
miss, and stops after 3 in a row. "Log in to view this 18+ content" is recorded
as age-gated (normal for venues serving alcohol, not a closure). Deleted or
hidden pages are recorded and flagged for a manual check. A login wall stops the
run (exit code 2). Respect Facebook's terms.

| Flag | Default | Description |
|------|---------|-------------|
| `--limit N` | 40 | Pages this run |
| `--delay S` | 10 | Seconds between pages, ±30% |
| `--city NAME` | all | Only this city |
| `--retry-failed` | off | Re-visit pages that had no email |
| `--use-chrome` | off | Use your installed Chrome with your logged-in profile. **Kills running Chrome first**, and risks that account being flagged. |

### `outreach hygiene`

Imports the **Food Hygiene Rating register** (Food Standards Agency open data: free,
no registration, one file per council, republished daily) and links it to leads.
Only food-service premises are kept (restaurants/cafés, takeaways, pubs/bars,
hotels, mobile caterers, other caterers), and a council's file is only downloaded
again when it has been republished.

The register has **no website, phone or email** for a business. Its contact fields
belong to the council and are never used.

What it adds:
- **Links to leads:** same name, and a shared house number or street name (postcode
  districts must agree). A lead with no address only needs the name to be unique in
  its town. **Not this business** on the lead page undoes a wrong match for good.
- **New openings:** "Awaiting Inspection" (registered, not yet inspected) scores +1
  and shows on the lead.
- **Closures:** a linked business that leaves the register is flagged "may have
  closed" (not excluded automatically).
- **Business type:** fills a blank Foodyas category; mobile caterers count as street food.
- **The Register page:** food businesses Foodyas doesn't list, with new openings
  first. **Add as lead** creates a lead you can add a website or email to.

| Flag | Description |
|------|-------------|
| `--authority NAME` | Only councils whose name contains NAME, e.g. `Leeds` |
| `--refresh` | Download every file, even if unchanged |
| `--link-only` | Don't download; just re-link leads |
| `--no-qualify` | Don't re-score afterwards (it does by default) |

The whole UK (363 councils, about 600,000 businesses, of which roughly half are food
service) takes a while the first time; later runs only fetch changed files.

### `outreach osm`

Finds **websites (and phones, sometimes emails)** for hygiene-register businesses on
OpenStreetMap, through the public Overpass API. For each council already imported
with `outreach hygiene`, one query fetches the named food places (restaurants, cafés,
pubs, bars, takeaways, ice cream, hotels…) that carry a website, phone or email, inside
the council's area. Each register entry is matched to a place **within 150 m whose
name agrees** ("Costa" matches "Costa Coffee"; generic names like "The Cafe" must be
identical and within 50 m).

Then:
- leads linked to a matched entry get the website, phone or email **if they have none**;
- the Register page shows them, and **Add as lead** copies them across (the page can
  also add every listed business that has a website in one go);
- `--add-leads new|all` creates leads for register businesses with a website: new
  openings only, or all of them;
- then **Find emails on websites** finds the email as usual.

| Flag | Description |
|------|-------------|
| `--authority NAME` | Only councils whose name contains NAME |
| `--add-leads new\|all` | Add register businesses with a website as leads |
| `--refresh` | Fetch again even if fetched in the last 30 days |
| `--endpoint URL` | Overpass server(s) to use (repeatable). Default: overpass-api.de, then the overpass.kumi.systems mirror |
| `--no-qualify` | Don't re-score afterwards |

Overpass is a free shared service: queries are paced, retried with back-off when it's
busy, and a council isn't fetched again for 30 days. If it stays busy, that council is
skipped; run it again later. Map data © OpenStreetMap contributors (ODbL), credited
wherever it's shown.

### `outreach verify`

MX lookup plus SMTP `RCPT TO` check for every unverified address. Sends nothing.
Results: `valid`, `invalid`, `catch_all`, `no_mx`, `error`. Options: `--limit N`,
`--retry-errors`, `--status`. Port 25 is blocked on many home ISPs.

---

## Qualifying and drafting

### `outreach qualify`

Runs over every scraped lead. It's idempotent and takes about 10 s for 51k rows.

1. **Clean emails.** Removes placeholders (`example@email.co.uk`, `admin@gmail.com`),
   platform, agency and press addresses (`justorderonline.co.uk`, `zpos.co.uk`,
   `linktr.ee`, newspapers…), recruitment, press and privacy inboxes, and tracking
   junk. Business domains on more than 5 rows with unrelated names are treated as
   agencies and cleared. Addresses you set by hand are only flagged. Personal-looking
   addresses (a gmail unrelated to the name) are **kept** and flagged.
2. **Disqualify.** Large chains: known national brands (`known_chains`), or more
   than `large_chain_listings` (10) distinct sites sharing a name plus a website or
   business email domain (unrelated "Red Lion" pubs don't count, and a venue listed
   twice counts once). **Small chains qualify**: they score +2 for several sites and
   are flagged so you can check the real site count. Also out: accommodation
   without a restaurant (B&Bs, guest houses, hostels, holiday lets; **hotels with a
   restaurant qualify**), members' clubs, airport lounges, cinemas and theatres,
   festival organisers, music venues without food, meal kits/meal prep/delivery
   platforms, manufacturers and wholesalers, coffee roasters, shops with no menu,
   content creators, buffets (including a buffet on their website), existing
   allergen-filter users, pubs whose kitchen is run by a separate business, closed
   businesses, and anything already contacted (matched on address, non-free email
   domain or normalised name).
3. **Score.**
   - Text: base 3 for a food business (pubs only if they mention food, hotels only
     if they mention a restaurant or dining); +3
     free-from/allergies; +2 hidden-allergen cuisine; +2 street food, markets or
     pop-ups; +2 several sites; +1 each for events/catering/hire, changing menus,
     independent or family-run, vegan/vegetarian; −2 business email domain
     doesn't match the name.
   - Website: +2 no allergen info or only "ask staff"; +1 allergen data already
     exists; +2 several sites; +1 street trading; +1 events; −8 competitor
     filter; −5 retail only; −6 third-party kitchen; −2 buffet.
   - Facebook: +2 posted within 3 months; 0 within 12 months; −2 older; −3
     deleted or hidden.
   - Tiers: A ≥ 9, B ≥ 6, otherwise C (set in `config/outreach.toml`).
4. **Flag for review.** Personal-looking address, address shared by differently
   named businesses, domain mismatch, deleted Facebook page, sensitive context, and
   PECR business type (unknown, or a sole trader/partnership, which is never sent),
   small chain (check the real site count and who decides), hotel with no restaurant
   mentioned.

### `outreach draft`

Writes emails into the review queue. Sends nothing.

| Flag | Default | Description |
|------|---------|-------------|
| `--limit N` | 20 | Drafts to write, best fit first |
| `--min-tier {A,B,C}` | B | Lowest tier |
| `--city NAME` | — | Only this city |
| `--followups` | — | Instead: the single follow-up for first emails sent 4+ days ago with no reply, bounce or opt-out (same thread, quoting the original) |
| `--forms` | — | Instead: contact-form messages for good leads with no email (no subject or opt-out, ≤ 1,400 characters, link as plain text) |

Each business gets one draft. Leads sharing a business email domain or a name
are skipped once one has a draft.

**Full version** (the playbook structure): subject "Allergen info for {name}";
"Hi {name} team,"; "I run Allergenie, a digital allergen menu for {segment}."
plus one allergen sentence for that cuisine; how it works; compliance and staff;
up to 2 tailored lines; "I'd be happy to set it up for you. Would it be useful if I
sent over a short demo?"; then the opt-out line and signature. About 220–255 words.

**Short version** (about 105–135 words): the same opening, how it works and the
compliance point in two sentences, at most 1 tailored line (only if it still fits
in 135 words), and the same close.

Deliverability choices, all in the `[drafts]` section of `config/outreach.toml`:
- `short_share` (0.5): an A/B split between the short and full versions. The
  dashboard's **Which version gets replies** card compares reply, opt-out and
  bounce rates. Wait for 100+ sends per version before deciding.
- `vary_text` (true): the fixed paragraphs come in 2–3 hand-written versions
  (full a/b/c, short a/b), so emails don't all share the same 150 words. Full
  version **a** is the playbook's exact text.
- `first_email_link` (false): first emails offer a demo instead of linking to
  it. The follow-up carries the demo link.

Each lead's version is chosen deterministically, so redrafting gives the same
email, and recorded in `drafts.variant` (e.g. `short-b`, `full-a`, `full-a-link`).

**Wrong address?** Change it in the draft's **To** field in the review queue, or in the
lead's Details. Either way it's saved on the lead as a manual address (qualify never
overwrites it), the lead is re-scored, unsent first-email drafts switch to it (a draft
blocked over the old address goes back to review), and you're warned if the new
address is suppressed, already emailed, junk-looking or used by another business.

The linter blocks approval on a price, "free"/"trial", more than one link, HTML
or images, "keeps you compliant"/"required by law", or unfilled placeholders. It
warns on specific nut names or flattery.

---

## Sending

### `outreach send`

Sends **approved** drafts only. Each email is plain text to a single recipient,
sent from your mailbox with no tracking. There's no `List-Unsubscribe` header:
it marks mail as bulk, and Gmail and Yahoo only require it from about 5,000
emails a day. The opt-out line in the body does that job; switch the header on
with `list_unsubscribe_header = true`. It sends only in working hours on
working days, at most `daily_limit` a day, spacing emails `min_gap_minutes`–
`max_gap_minutes` apart, so leave the run going. It pauses if hard bounces
exceed `max_bounce_rate`. Follow-ups thread onto the first email (`Re:`,
`In-Reply-To`, `References`). Each draft is re-checked just before sending:
suppressed, opted out, bounced, already emailed, do-not-contact, disqualified
since, or a sole trader/partnership → blocked.

| Flag | Description |
|------|-------------|
| `--max N` | Stop after N emails this run |
| `--dry-run` | Show what would be sent now; send nothing (no mailbox needed) |
| `--ignore-hours` | Send outside working hours (not recommended) |

### `outreach send-test ADDRESS [--draft ID]`

Sends a draft (default: the newest) to ADDRESS with "[TEST]" in the subject.
Nothing is recorded.

### `outreach inbox [--days N]`

Reads the mailbox over IMAP, read-only (nothing is marked as read). A hard bounce
(5.x.x) is recorded as **bounced** and suppressed. A reply to one of our emails
is recorded as **replied**. A reply asking to stop ("unsubscribe", "remove me",
"not interested"…) is recorded as **unsubscribed** and suppressed immediately.
Auto-replies and soft bounces are ignored. The first run looks back `--days`
(default 30); after that it reads only new messages.

---

## Other commands

| Command | |
|---------|-|
| `outreach status` | Counts at every stage, drafts, today's sends, bounce rate |
| `outreach clear-imported-sends [--dry-run]` | Forget the undated "sent"/"failed" records imported from the old scripts' `email_status.json`. Keeps every address this app sent to and any imported address with a reply, bounce or opt-out, re-scores, and stops `import-legacy` from re-importing them. Also a button on the dashboard |
| `outreach import-legacy [--data-dir DIR] [--csv PATH] [--overwrite]` | One-off import of the old files (see the README) |
| `outreach export csv [--out PATH] [--include-stubs]` | Leads with scores, reasons, flags and outcomes |
| `outreach export emails [--out PATH] [--filter-email TEXT]` | Unique addresses, one per line |
| `outreach web [--host] [--port] [--debug]` | The web interface (localhost:5000) |

---

## Configuration

| File | What |
|------|------|
| `config/outreach.toml` | Product (demo link; price kept out of emails), sender, sending limits and hours, draft A/B settings, qualification rules (known chains, competitor markers, thresholds), tiers |
| `config/smtp.txt` | Mailbox credentials (gitignored). Template: `config/smtp.example.txt`. SMTP for sending, IMAP for `inbox` |
| `data/outreach.db` | Everything else |

### Deliverability checklist (outside the code)

- SPF, DKIM **and** DMARC (at least `p=none`, aligned) on the sending domain, and TLS.
  Keep SPF under 10 DNS lookups.
- Keep spam complaints very low: good targeting (`qualify`) and an easy opt-out.
  Google Postmaster Tools shows your spam rate once you have enough Gmail volume.
- Reply to replies promptly: two-way conversations build mailbox reputation.
- Above about 40 a day, send from a separate domain or subdomain so `allergenie.co.uk`
  stays clean.
- Verify addresses first (`outreach verify`). Sending pauses above a 2.5% bounce rate.
- Spot-check by sending to Gmail and Outlook accounts you own: is it in the inbox, and do
  the headers show SPF, DKIM and DMARC "pass"?

### Warm-up

Raise `daily_limit` in `config/outreach.toml` gradually: 5–10 a day in weeks 1–2,
10–20 in weeks 3–4 (if replies come in and bounces stay low), then 20–40. Stay
at or below about 50 per mailbox, and add a separate sending domain to scale.
