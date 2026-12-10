# Command reference

Every command is `outreach <command>`; `outreach <command> --help` shows the same
flags. Unknown or misspelled flags are an error. Each command logs to the
terminal and to `data/logs/<command>.log`.

Global options (before the command): `--db PATH` (default `data/outreach.db`, or
`$OUTREACH_DB`), `-v` / `--verbose`.

Typical order: `scrape foodyas` → `qualify` → `scrape websites` → `scrape facebook` →
`qualify` → `draft` → review in the web UI → `send` → `inbox`. `scrape`, `verify`,
`replace-dead-emails`, `inbox` and `companies-house` re-score the leads themselves
when they changed anything (about 15 seconds on a full database), and so do the
outcome buttons on a lead's page. Pass `--no-rescore` (web: tick **Don't re-score at
the end**) to skip that and run `qualify` yourself later, e.g. between several short
runs. Run `qualify` yourself after an import or a config change too. The
website and Facebook scrapers visit the best-scoring qualifying leads first.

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

It also notes whether the site has a **contact form**, and on which page. A message
sent through a contact form lands in their inbox rather than a spam folder. A form
counts if it has a message box *and* an email field, and isn't a cookie banner,
search, newsletter, login, blog-comment, review (TripAdvisor) or checkout form. Only
forms on the business's own website (or a subdomain) count: a site that redirects to
a hotel group's or platform's site doesn't get that site's form. A form asking for
two or more of date, time and party size (or named booking/reservation) is a
**table-booking form**: it's shown on the lead page but never used for messages.
Forms drawn by JavaScript count from their container or iframe (Ninja Forms,
Squarespace, Wix, WPForms, HubSpot, Google/Microsoft Forms, Typeform, Jotform, Tally,
Cognito, Formstack). A plugin's scripts or stylesheets on the page don't count:
Contact Form 7 loads them on every page, form or not.

A form found isn't proof a message will arrive: many submit by JavaScript to an
address you can't see. After a hand check in December 2026 (9 of 12 right) the rules
got stricter, and schema v11 marks every form found before then as not checked, so
`--check-forms` checks those sites again.
The result is stored on the lead (`contact_form`: the page, `''` for none, empty
for not checked yet). It shows on the lead page, the review queue (“has a contact
form” on email drafts, “open their contact form” on form messages), the Calls page,
and in the leads filter **Contact form** (has one / none / not checked). Sites
crawled before this existed haven't been checked: run with `--check-forms`.
It also notes whether that form has a CAPTCHA (a pill on the lead page: "CAPTCHA" to
tick before sending, or "CAPTCHA (invisible)" for reCAPTCHA v3 and the like; Shopify
contact forms count, as Shopify adds hCaptcha when the form is sent). No pill means no
CAPTCHA in the page's HTML, not none: some only load once the form is used, and the
fill-in button points those out when they appear. It also notes whether
the site asks visitors not to send sales or marketing messages ("Please do not use
this form for sales enquiries"): such leads get the flag "website asks for no sales
messages" and are left out of `draft --forms`.
Social and ordering links (Facebook, Linktree, Deliveroo, Uber Eats, Just Eat,
OpenTable, Etsy, Wix editor links, youtu.be…) are never crawled. Best leads go
first. A website shared by several listings is crawled once. If 10 sites in a
row are unreachable, it checks your own connection by trying google.com, bbc.co.uk
and cloudflare.com. If one of them answers, those sites really are gone (lapsed
domains often come in runs): they're recorded as `site unreachable` and the crawl
carries on. If none answers, your connection is down, so it stops without
recording them.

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
| `--check-forms` | off | Instead: re-crawl tier A/B leads' sites not yet checked for a contact form, with or without an email (best first) |
| `--test` | off | Dry run: print results, store nothing |

### `outreach scrape facebook`

Reads the email from each lead's Facebook About page in a real browser. Needs
`pip install -e '.[browser]'` and `playwright install chromium`. Pages are
visited best lead first (highest score, qualifying leads only), because each run
only gets about 40 page loads.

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
| `--activity` | off | Instead of emails: record the latest post date (see below) |
| `--use-chrome` | off | Use your installed Chrome with your logged-in profile. **Kills running Chrome first**, and risks that account being flagged. |

**Activity check (`--activity`).** Opens the main page of each tier A/B lead that has
an email, hasn't been contacted and has no post date yet (best first, one visit per
page) and records the newest post date it can see. It counts towards the same ~40
page loads. The leads are re-scored at the end: a post within 3 months scores +2,
3–12 months 0, older −2. Only a timestamp shown on its own counts ("3d", "Yesterday at 18:05",
"5 March"), never a date mentioned in text, and future dates (events) are ignored.
Logged out, Facebook sometimes hides post dates; the result is then "no date" rather
than a guess. Pages are checked once; an older date never replaces a newer one. Web:
Jobs → Scrape Facebook → tick "check how recently … posted".

### `outreach verify`

MX lookup plus SMTP `RCPT TO` check for every unverified address. Sends nothing.
Results: `valid`, `invalid`, `catch_all`, `no_mx`, `error`. Options: `--limit N`,
`--retry-errors`, `--status`. Port 25 is blocked on many home ISPs. The check uses
the empty sender (`MAIL FROM:<>`), so servers that check the sender's domain don't
reject it, and introduces itself with a fixed name (`verify.local`), never your
machine's. If a server refuses the sender anyway, the result is `error` (retry
later), never `invalid`. When a server hangs up or refuses the connection, the
result says at which step (e.g. "disconnected at EHLO", "refused at connect 554…").

- **Dead** (`invalid`, `no_mx`, or a hard bounce): never drafted, approved or sent.
  Each lead using the address is switched straight away to the next usable address
  found for that business (its website's other addresses, then its Facebook
  page's), skipping dead, suppressed and unrelated-domain addresses. The new address
  is verified in the same run. With no alternative, the lead's email is cleared.
  Its unsent first-email drafts follow the new address and go back to **To review**
  (approved ones are un-approved), with a note saying what changed. The lead page
  lists every change under "Address changes".
- **Unconfirmed** (`catch_all`, `error`): still allowed, with a warning in the
  review queue ("couldn't confirm this address exists").

The review queue shows each draft's verification next to the address.

### `outreach replace-dead-emails [--dry-run]`

Does the same replacement for every dead address still on a lead (e.g. ones
verified before this existed). It also happens on its own after `verify`,
`inbox` and the lead page's **Bounced** button. Web: Jobs → Replace dead emails.
Scrapers never give a lead a dead or suppressed address.

First it looks up every `no_mx` address again in DNS (no connection to their mail
servers, so it's safe while your IP is listed); `verify` does the same before it starts.
Older versions marked a domain `no_mx` on a DNS timeout, or when it had no MX record but
an ordinary address record (mail is still delivered there). An address that receives mail
after all loses its `no_mx` result (it counts as unverified again) and goes back on the
leads it was taken from, with their drafts back in review. A lead keeps its new address
if that one has already been emailed, or if someone changed it by hand since.

### `outreach fill-form DRAFT [--wait-minutes 30]`

Web: the **Fill in their form** button on a contact-form message in the review queue
(save your edits first). It opens the lead's contact-form page (or their homepage, if
no form page is known) in a browser window on this machine and fills in your name,
email, phone, company name, a subject and the message from `[sender]` and
`[product]` in `config/outreach.toml`. It **never clicks Send**, and never touches
tick boxes, drop-downs or CAPTCHAs: the job's log lists what's left for you
("☐ for you: required: How did you hear about us?", "☐ for you: the CAPTCHA").
It checks the page for a CAPTCHA again after filling and while you're on it, since
some only load once the form is used.
Hidden fields are never filled: they're usually traps for spam bots. You check the
form and click Send yourself; websites' spam filters are built to catch scripts that
submit forms, and many drop a message they suspect while still showing "thanks".

If the page then shows a new confirmation ("Thanks for your message"), the message
is recorded as sent. If not, click **Mark sent via form**. The window stays open
until you close it (or 30 minutes). The browser keeps its own profile in
`data/form-browser`, so cookie banners you accept stay accepted. Set `phone` under
`[sender]` if you want phone fields filled. Needs the `browser` extra
(`pip install -e '.[browser]'` and `playwright install chromium`).

### `outreach companies-house [--limit N] [--city C] [--recheck]`

Looks up tier A/B leads that have an email and an unknown business type (best first,
100 per run) on Companies House. It answers three questions:

- **Is it a company?** PECR lets you cold-email a company but not a sole trader or
  partnership. A sure match sets the business type to corporate, which removes the
  "PECR: business type unknown" flag.
- **Is it still trading?** A dissolved company, or one in liquidation or
  administration, is flagged.
- **Who runs it?** The active directors are listed on the lead's page. Click one to use
  them as the contact name, then **Rewrite** the draft to greet them by first name.

Matching is strict, because many restaurants trade under a name that isn't their
company's: the name must be the same (ignoring Ltd, Limited, The and punctuation)
and the postcode district or town must agree. A same-name company elsewhere shows as a
**possible match** and changes nothing. No match leaves the business type unknown:
sole traders aren't registered, so absence proves nothing.

It needs a free API key: register at
https://developer.company-information.service.gov.uk/, create an application with a
REST key, and save the key in `config/companies_house.txt` (gitignored), or set
`COMPANIES_HOUSE_API_KEY`. Web: Jobs → Companies House lookup.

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
| `--forms` | — | Instead: contact-form messages for good leads with no email (no subject or opt-out, ≤ 1,400 characters, link as plain text). Sites with a known contact form go first; sites checked and found to have none are skipped |
| `--with-email` | — | With `--forms`: leads that do have an email, not yet emailed, whose site has a contact form (a form message instead of an email, to avoid spam folders). Each business still gets one draft, so it won't also get an email |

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
- `sample_close_share` (0.5): an A/B split in the closing question. Half the
  first emails ask "Would it be useful if I sent over a short demo?", half "Would
  it be useful if I put together a sample with a few of your dishes, so you can
  see how it would look?". The follow-up to a sample email doesn't offer the
  sample as if it were new. Emails with the demo link keep their usual close.
- `second_subject_share` (0.5): an A/B split in the subject: "Allergen info for
  {name}" or "Allergen questions at {name}".

The three splits are independent, and the dashboard compares each one (length,
close, subject) on its own. Each lead's choices are deterministic, so redrafting
gives the same email, and are recorded in `drafts.variant` (e.g. `short-b`,
`full-a-link`, `short-a-sample-s2`).

**Wrong address?** Change it in the draft's **To** field in the review queue, or in the
lead's Details. Either way it's saved on the lead as a manual address (qualify never
overwrites it), the lead is re-scored, unsent first-email drafts switch to it (a draft
blocked over the old address goes back to review), and you're warned if the new
address is suppressed, already emailed, junk-looking or used by another business.

**Changed the lead after drafting?** (name, contact name, type, address) Press
**Rewrite** on the draft: it's written again from the lead's current details and goes
back to drafts. Your edits to it are lost. A draft's flags are re-derived every time
the lead is re-scored, so they never describe an old address. Two flags say a check
was skipped: **website not checked yet** (a lead that arrived with an email never had
its website crawled, so the competitor, closed, buffet and allergen-data checks didn't
run: `scrape websites --all`) and **Facebook activity not checked** (`scrape facebook
--activity`).

A send that bounced isn't contact: once the lead moves to another address it shows
**bounced** until it's drafted again, and the business's other sites aren't treated as
already contacted.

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
with `list_unsubscribe_header = true`. It sends only in the sending windows
(`working_hours`, default 09:30–11:45 and 14:30–16:30, skipping lunch service) on
working days, at most `daily_limit` a day, spacing emails `min_gap_minutes`–
`max_gap_minutes` apart, so leave the run going: when one window closes and
another opens later that day, it waits for it. One window (`["09:30", "17:00"]`)
works too. The bounce rate is information only: above `max_bounce_rate` the dashboard,
review queue and send log warn you, but nothing is held back. Follow-ups thread onto the first email (`Re:`,
`In-Reply-To`, `References`). Just before each first email, the address's domain is
looked up in DNS (no connection to their mail server, so it's safe from a home IP): a
domain that no longer exists or receives no mail is recorded as `no_mx`, and the lead
is switched to its next address (or cleared) with its draft back in review. A failed
lookup sends as normal. Each draft is also re-checked just before sending:
suppressed, opted out, bounced, dead address (`invalid` / `no_mx`), no longer the
lead's address (e.g. `qualify` removed it as junk), already emailed,
do-not-contact, disqualified since, or a sole trader/partnership → blocked. When
`qualify` removes an address, that lead's first-email drafts lose it and approved
ones go back to review with a note.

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
(5.x.x) is recorded as **bounced** and suppressed, and the lead is switched to
another address found for it (see `verify`), so it can be drafted again. A reply to one of our emails
is recorded as **replied**. A reply asking to stop ("unsubscribe", "remove me",
"not interested"…) is recorded as **unsubscribed** and suppressed immediately.
Auto-replies and soft bounces are ignored, and so are bounces for mail this app
never sent. Marking Replied, Bounced or Opted out on a lead that was never emailed
records the outcome without counting it as a send (a reply still counts as contact
with that business; a bounce doesn't). The first run looks back `--days`
(default 30); after that it reads only new messages.

The words of each reply and opt-out (without the quoted email) are kept for the
**Replies** page.

While `outreach web` runs, it checks the inbox by itself every `check_every_minutes`
(`[inbox]` in `config/outreach.toml`, default 30; `0` turns it off). It only does so
when `IMAP_HOST` is filled in, and never while another inbox check is running. The
Replies page shows when the last check ran.

### Replies page (web UI)

Everything after a reply, so it turns into a customer instead of getting lost:

- **Waiting for an answer**: every reply you haven't answered yet, oldest first, with
  the text. The nav shows how many are waiting. **Copy brief for Claude** copies
  the reply, the business's details and the product facts (price, plan limits,
  freeze, demo link) for drafting your answer in a chat. Send the answer from your
  mailbox, then mark it answered.
- **Read as opt-outs**: replies the inbox suppressed as opt-outs, until you've looked
  at them. "Not interested right now, maybe in spring" reads as an opt-out; **Not an
  opt-out: undo** lifts the suppression, records it as a reply and moves it to
  Waiting for an answer.
- **Stage** per lead: Interested → Call/demo booked → Setting up → Customer, or Not
  now / Not interested, with a date and a note for the next step. Setting a stage
  marks the lead's replies as answered. Overdue next steps are highlighted. The same
  form is on each lead's page.
- **Paragraphs to paste**: price, demo, setup, several sites, off-season freeze, book a
  call, not now. Price only ever appears here, never in cold emails. Replace or add
  your own under `[replies]` in `config/outreach.toml`.
- The dashboard's version table also counts **Interested** (any stage from
  Interested to Customer) and **Customers** per email version, so versions are
  compared by results, not just replies.

### Calls page (web UI)

Tier A and B leads with a phone number but no email address: in the copy of the
database from November there were about 1,800 of them, ten times the leads with an
email. For a restaurant a call often works better than an email anyway.

- The list is in order: call-backs that are due, then leads never called (best score
  first), then unanswered ones tried longest ago. One row per business (same phone or
  name). **Download CSV** gives the same list to call from your phone.
- Log every call with one button: **No answer** (back on the list tomorrow), **Call
  back** (pick the day), **Got an email** (saved on the lead as a manual address, so
  `draft` can pick it up), **Interested** (deal stage, shown on the Replies page),
  **Not interested** (deal stage "not interested" and do-not-contact), **Wrong number /
  closed** (off the list). The lead's page shows its calls.
- **What to say** has talking points built from the same facts as the email.
- Call between services, about 10:00–11:30 or 15:00–17:00.
- **PECR:** marketing calls must not go to numbers registered on the TPS (sole traders)
  or CTPS (companies). Check each number before calling.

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
| `config/companies_house.txt` | Companies House API key (gitignored), for `companies-house` |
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
