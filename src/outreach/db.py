"""SQLite storage for the whole pipeline.

One database replaces the old CSV plus its JSON sidecar files:

    restaurants          ← foodyas_uk_restaurants.csv  +  foodyas_listings_cache.json
                           (a row with detail_scraped_at NULL is a discovered listing
                           whose detail page has not been scraped yet)
    cities               ← remaining_cities in the listings cache
    website_attempts     ← website_email_attempts.json
    fb_attempts          ← fb_email_attempts.json
    email_verifications  ← email_verification.json
    email_sends          ← email_status.json
    suppressions         (new) addresses that must never be emailed
    jobs                 (new) commands started from the web UI
    meta                 key/value flags, e.g. foodyas discovery finished

The database runs in WAL mode, so the web UI can read while a scraper writes.
Scrapers commit after every item, so an interrupted run never loses work.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

from outreach import text

SCHEMA_VERSION = 11

# Columns that come from Foodyas / enrichment and are shared with the CSV export.
RESTAURANT_FIELDS = [
    "name", "city", "category", "address", "phone",
    "website", "facebook", "instagram", "email",
    "opening_hours", "description", "restaurant_id", "foodyas_url",
]

# Fields a person may edit from the web UI.
EDITABLE_FIELDS = [
    "name", "city", "category", "address", "phone", "website",
    "facebook", "instagram", "email", "contact_name", "opening_hours", "description", "notes",
]
# Qualification inputs a person may set from the web UI.
REVIEW_FIELDS = ["business_type", "manual_status", "social_status", "last_post", "sensitive_note"]
BUSINESS_TYPES = ("unknown", "corporate", "sole_trader", "partnership")
SOCIAL_STATUSES = ("", "recent", "quiet", "stale", "deleted", "closed", "age_gated")
OUTCOMES = ("replied", "bounced", "unsubscribed")

EMAIL_SOURCES = ("foodyas", "website", "facebook", "manual", "legacy")
# After a reply: where the conversation is. '' = no stage yet.
DEAL_STAGES = {
    "interested": "Interested", "demo_booked": "Call/demo booked", "setting_up": "Setting up",
    "customer": "Customer", "not_now": "Not now", "lost": "Not interested",
}
POSITIVE_STAGES = ("interested", "demo_booked", "setting_up", "customer")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cities (
    id                  INTEGER PRIMARY KEY,
    name                TEXT NOT NULL,
    city_id             TEXT NOT NULL DEFAULT '',
    url                 TEXT NOT NULL UNIQUE,
    listings_scraped_at TEXT
);

CREATE TABLE IF NOT EXISTS restaurants (
    id                INTEGER PRIMARY KEY,
    foodyas_url       TEXT NOT NULL UNIQUE,
    restaurant_id     TEXT NOT NULL DEFAULT '',   -- Facebook page id
    name              TEXT NOT NULL DEFAULT '',
    city              TEXT NOT NULL DEFAULT '',
    category          TEXT NOT NULL DEFAULT '',
    address           TEXT NOT NULL DEFAULT '',
    phone             TEXT NOT NULL DEFAULT '',
    website           TEXT NOT NULL DEFAULT '',
    facebook          TEXT NOT NULL DEFAULT '',
    instagram         TEXT NOT NULL DEFAULT '',
    email             TEXT NOT NULL DEFAULT '',
    opening_hours     TEXT NOT NULL DEFAULT '',
    description       TEXT NOT NULL DEFAULT '',
    email_source      TEXT NOT NULL DEFAULT '',
    notes             TEXT NOT NULL DEFAULT '',
    do_not_contact    INTEGER NOT NULL DEFAULT 0,
    detail_scraped_at TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_restaurants_city    ON restaurants(city COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_restaurants_email   ON restaurants(email);
CREATE INDEX IF NOT EXISTS idx_restaurants_fbid    ON restaurants(restaurant_id);
CREATE INDEX IF NOT EXISTS idx_restaurants_scraped ON restaurants(detail_scraped_at);

CREATE TABLE IF NOT EXISTS website_attempts (
    url_key      TEXT PRIMARY KEY,            -- normalised website, see website_key()
    website      TEXT NOT NULL,
    emails       TEXT NOT NULL DEFAULT '[]',  -- JSON list of kept emails
    phones       TEXT NOT NULL DEFAULT '[]',  -- JSON list
    attempted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fb_attempts (
    fb_id        TEXT PRIMARY KEY,
    email        TEXT NOT NULL DEFAULT '',
    attempted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS email_verifications (
    email      TEXT PRIMARY KEY,
    status     TEXT NOT NULL,   -- valid | invalid | catch_all | no_mx | error
    detail     TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS email_sends (
    email      TEXT PRIMARY KEY,
    status     TEXT NOT NULL CHECK (status IN ('sent', 'failed')),
    attempts   INTEGER NOT NULL DEFAULT 1,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS suppressions (
    email      TEXT PRIMARY KEY,
    reason     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,
    argv        TEXT NOT NULL,          -- JSON list passed to `outreach`
    status      TEXT NOT NULL,          -- running | stopping | succeeded | failed | stopped | lost
    pid         INTEGER,
    exit_code   INTEGER,
    log_path    TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT
);
"""


def plausible_email(email: str | None) -> bool:
    """Usable as a contact address (see text.email_problem for the rules)."""
    return text.plausible_email(email)


# Version 2: qualification/scoring, crawl findings, drafts (review queue), outcomes.
MIGRATION_V2 = """
ALTER TABLE restaurants ADD COLUMN normalised_name TEXT NOT NULL DEFAULT '';
ALTER TABLE restaurants ADD COLUMN contact_name    TEXT NOT NULL DEFAULT '';
ALTER TABLE restaurants ADD COLUMN business_type   TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE restaurants ADD COLUMN manual_status   TEXT NOT NULL DEFAULT '';   -- '' | include | exclude
ALTER TABLE restaurants ADD COLUMN disqualified    TEXT NOT NULL DEFAULT '';   -- reason, '' = qualifies
ALTER TABLE restaurants ADD COLUMN contacted       TEXT NOT NULL DEFAULT '';   -- legacy CSV note
ALTER TABLE restaurants ADD COLUMN social_status   TEXT NOT NULL DEFAULT '';
ALTER TABLE restaurants ADD COLUMN last_post       TEXT NOT NULL DEFAULT '';
ALTER TABLE restaurants ADD COLUMN sensitive_note  TEXT NOT NULL DEFAULT '';
ALTER TABLE restaurants ADD COLUMN fit_score       INTEGER;
ALTER TABLE restaurants ADD COLUMN web_score       INTEGER;
ALTER TABLE restaurants ADD COLUMN social_score    INTEGER;
ALTER TABLE restaurants ADD COLUMN final_score     INTEGER;
ALTER TABLE restaurants ADD COLUMN fit_tier        TEXT NOT NULL DEFAULT '';
ALTER TABLE restaurants ADD COLUMN fit_reasons     TEXT NOT NULL DEFAULT '[]';  -- JSON list
ALTER TABLE restaurants ADD COLUMN flags           TEXT NOT NULL DEFAULT '[]';  -- JSON list
ALTER TABLE restaurants ADD COLUMN segment         TEXT NOT NULL DEFAULT '';
ALTER TABLE restaurants ADD COLUMN scored_at       TEXT;
CREATE INDEX IF NOT EXISTS idx_restaurants_norm  ON restaurants(normalised_name);
CREATE INDEX IF NOT EXISTS idx_restaurants_score ON restaurants(final_score);

ALTER TABLE website_attempts ADD COLUMN status   TEXT NOT NULL DEFAULT '';     -- found | no email on site | ...
ALTER TABLE website_attempts ADD COLUMN best     TEXT NOT NULL DEFAULT '';
ALTER TABLE website_attempts ADD COLUMN found_on TEXT NOT NULL DEFAULT '';
ALTER TABLE website_attempts ADD COLUMN findings TEXT NOT NULL DEFAULT '{}';   -- JSON

ALTER TABLE fb_attempts ADD COLUMN status TEXT NOT NULL DEFAULT '';            -- found | no_email | age_gated | deleted

ALTER TABLE email_sends ADD COLUMN outcome    TEXT NOT NULL DEFAULT '';        -- replied | bounced | unsubscribed
ALTER TABLE email_sends ADD COLUMN outcome_at TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS drafts (
    id            INTEGER PRIMARY KEY,
    restaurant_id INTEGER NOT NULL REFERENCES restaurants(id),
    kind          TEXT NOT NULL DEFAULT 'initial',   -- initial | followup | form
    parent_id     INTEGER REFERENCES drafts(id),     -- the initial email a follow-up replies to
    email         TEXT NOT NULL DEFAULT '',
    variant       TEXT NOT NULL DEFAULT '',          -- link | no_link
    subject       TEXT NOT NULL DEFAULT '',
    body          TEXT NOT NULL DEFAULT '',
    flags         TEXT NOT NULL DEFAULT '[]',        -- JSON list shown in the review queue
    status        TEXT NOT NULL DEFAULT 'draft',     -- draft | approved | rejected | sent | failed | blocked
    error         TEXT NOT NULL DEFAULT '',
    message_id    TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    approved_at   TEXT,
    sent_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_drafts_restaurant ON drafts(restaurant_id);
CREATE INDEX IF NOT EXISTS idx_drafts_status     ON drafts(status);
CREATE INDEX IF NOT EXISTS idx_drafts_email      ON drafts(email);
"""

# Versions 3 and 4 belonged to the FSA hygiene-register and OpenStreetMap imports, which
# were removed (Dec 2026, see git history to bring them back). Their tables stay unused:
# the migrations are kept so schema numbering never goes backwards for databases that
# already ran them. Version 5 is the next change after them.
#
# Version 3: the Food Hygiene Rating register (FSA open data) and links to it.
MIGRATION_V3 = """
CREATE TABLE IF NOT EXISTS hygiene (
    fhrs_id            INTEGER PRIMARY KEY,
    name               TEXT NOT NULL,
    normalised_name    TEXT NOT NULL DEFAULT '',
    business_type      TEXT NOT NULL,
    business_type_id   INTEGER NOT NULL,
    address            TEXT NOT NULL DEFAULT '',
    town               TEXT NOT NULL DEFAULT '',
    postcode           TEXT NOT NULL DEFAULT '',
    authority          TEXT NOT NULL DEFAULT '',
    authority_code     TEXT NOT NULL DEFAULT '',
    rating             TEXT NOT NULL DEFAULT '',   -- 0-5, Pass, Improvement Required, Awaiting Inspection, Exempt…
    rating_date        TEXT NOT NULL DEFAULT '',
    scheme             TEXT NOT NULL DEFAULT '',   -- FHRS | FHIS (Scotland)
    new_rating_pending INTEGER NOT NULL DEFAULT 0,
    latitude           REAL,
    longitude          REAL,
    first_seen         TEXT NOT NULL,
    last_seen          TEXT NOT NULL,
    removed_at         TEXT                        -- set when it leaves the register (closure signal)
);
CREATE INDEX IF NOT EXISTS idx_hygiene_norm      ON hygiene(normalised_name);
CREATE INDEX IF NOT EXISTS idx_hygiene_authority ON hygiene(authority_code);

CREATE TABLE IF NOT EXISTS hygiene_rejections (
    restaurant_id INTEGER NOT NULL,
    fhrs_id       INTEGER NOT NULL,
    PRIMARY KEY (restaurant_id, fhrs_id)
);

ALTER TABLE restaurants ADD COLUMN fhrs_id    INTEGER;
ALTER TABLE restaurants ADD COLUMN fhrs_match TEXT NOT NULL DEFAULT '';  -- name+town | name+street | added
CREATE INDEX IF NOT EXISTS idx_restaurants_fhrs ON restaurants(fhrs_id);
"""

# Version 4: OpenStreetMap places with contact details, matched to register entries.
MIGRATION_V4 = """
CREATE TABLE IF NOT EXISTS osm_places (
    osm_ref         TEXT PRIMARY KEY,       -- n123 / w456 / r789
    name            TEXT NOT NULL,
    normalised_name TEXT NOT NULL DEFAULT '',
    kind            TEXT NOT NULL DEFAULT '',  -- amenity/tourism value
    latitude        REAL NOT NULL,
    longitude       REAL NOT NULL,
    website         TEXT NOT NULL DEFAULT '',
    phone           TEXT NOT NULL DEFAULT '',
    email           TEXT NOT NULL DEFAULT '',
    postcode        TEXT NOT NULL DEFAULT '',
    street          TEXT NOT NULL DEFAULT '',
    authority_code  TEXT NOT NULL DEFAULT '',
    fetched_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_osm_authority ON osm_places(authority_code);
ALTER TABLE hygiene ADD COLUMN osm_ref      TEXT;
ALTER TABLE hygiene ADD COLUMN osm_distance REAL;
"""

# Version 5: an audit trail of dead addresses swapped for another one (replacements.py).
MIGRATION_V5 = """
CREATE TABLE IF NOT EXISTS email_replacements (
    id            INTEGER PRIMARY KEY,
    restaurant_id INTEGER NOT NULL REFERENCES restaurants(id),
    old_email     TEXT NOT NULL,
    new_email     TEXT NOT NULL DEFAULT '',   -- '' = no other address found, email cleared
    new_source    TEXT NOT NULL DEFAULT '',   -- website | facebook
    reason        TEXT NOT NULL,              -- invalid | no_mx | bounced
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_email_replacements_lead ON email_replacements(restaurant_id);
"""

# Version 6: Facebook activity checks (the date of a page's latest post).
MIGRATION_V6 = """
CREATE TABLE IF NOT EXISTS fb_activity (
    fb_id      TEXT PRIMARY KEY,
    last_post  TEXT NOT NULL DEFAULT '',   -- YYYY-MM-DD, '' = no date found
    status     TEXT NOT NULL,              -- found | no_date | age_gated | deleted
    checked_at TEXT NOT NULL
);
"""

# Version 7: what happens after a reply — the deal stage and next step per lead, and
# the replies themselves (their own words, for answering them).
MIGRATION_V7 = """
ALTER TABLE restaurants ADD COLUMN deal_stage     TEXT NOT NULL DEFAULT '';  -- see DEAL_STAGES
ALTER TABLE restaurants ADD COLUMN next_action_at TEXT NOT NULL DEFAULT '';  -- YYYY-MM-DD
ALTER TABLE restaurants ADD COLUMN next_action    TEXT NOT NULL DEFAULT '';
CREATE TABLE IF NOT EXISTS replies (
    id            INTEGER PRIMARY KEY,
    email         TEXT NOT NULL,
    restaurant_id INTEGER REFERENCES restaurants(id),
    kind          TEXT NOT NULL,              -- replied | unsubscribed
    subject       TEXT NOT NULL DEFAULT '',
    body          TEXT NOT NULL DEFAULT '',   -- their words, without the quoted email
    message_id    TEXT NOT NULL DEFAULT '',
    received_at   TEXT NOT NULL,
    answered_at   TEXT NOT NULL DEFAULT ''    -- '' = still waiting for an answer
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_replies_message ON replies(message_id) WHERE message_id != '';
CREATE INDEX IF NOT EXISTS idx_replies_lead ON replies(restaurant_id);
"""

# Version 8: phone calls to good leads that have no email (calls.py).
MIGRATION_V8 = """
CREATE TABLE IF NOT EXISTS calls (
    id            INTEGER PRIMARY KEY,
    restaurant_id INTEGER NOT NULL REFERENCES restaurants(id),
    outcome       TEXT NOT NULL,              -- see calls.OUTCOMES
    note          TEXT NOT NULL DEFAULT '',
    called_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_calls_lead ON calls(restaurant_id);
"""

# Version 9: Companies House lookups (companies_house.py), one per lead.
MIGRATION_V9 = """
CREATE TABLE IF NOT EXISTS companies_house (
    restaurant_id  INTEGER PRIMARY KEY REFERENCES restaurants(id),
    status         TEXT NOT NULL,             -- matched | possible | none
    company_number TEXT NOT NULL DEFAULT '',
    company_name   TEXT NOT NULL DEFAULT '',
    company_type   TEXT NOT NULL DEFAULT '',  -- ltd, plc, llp, …
    company_status TEXT NOT NULL DEFAULT '',  -- active, dissolved, liquidation, …
    ceased_on      TEXT NOT NULL DEFAULT '',
    directors      TEXT NOT NULL DEFAULT '[]',
    checked_at     TEXT NOT NULL
);
"""

# The page of the business's website with a contact form: NULL = not checked yet
# (crawled before form detection, or never), '' = checked, none found.
MIGRATION_V10 = """
ALTER TABLE restaurants ADD COLUMN contact_form TEXT;
"""

# Contact-form detection got stricter after a hand check (cookie banners, booking
# forms and parent companies' forms were counted): forms found so far are checked again.
MIGRATION_V11 = """
UPDATE restaurants SET contact_form = NULL WHERE contact_form != '';
"""

MIGRATIONS = {2: MIGRATION_V2, 3: MIGRATION_V3, 4: MIGRATION_V4, 5: MIGRATION_V5, 6: MIGRATION_V6,
              7: MIGRATION_V7, 8: MIGRATION_V8, 9: MIGRATION_V9, 10: MIGRATION_V10,
              11: MIGRATION_V11}

# A lead's place in the pipeline, derived from the data (never stored, so it can't
# drift): new → scored → email_found → drafted → approved → sent → followed_up,
# ending replied / bounced / unsubscribed. Use as `{STATE_SQL} AS state` on `restaurants r`.
STATE_SQL = """CASE
  WHEN (SELECT outcome FROM email_sends WHERE email = r.email AND r.email != '' AND outcome != '') IS NOT NULL
       THEN (SELECT outcome FROM email_sends WHERE email = r.email)
  WHEN EXISTS (SELECT 1 FROM drafts d WHERE d.restaurant_id = r.id AND d.kind = 'followup' AND d.status = 'sent'
               AND d.email NOT IN (SELECT email FROM email_sends WHERE outcome = 'bounced'))
       THEN 'followed_up'
  WHEN EXISTS (SELECT 1 FROM drafts d WHERE d.restaurant_id = r.id AND d.status = 'sent'
               AND d.email NOT IN (SELECT email FROM email_sends WHERE outcome = 'bounced'))
       OR (r.email != '' AND r.email IN (SELECT email FROM email_sends WHERE status = 'sent' AND attempts > 0))
       THEN 'sent'
  WHEN r.manual_status = 'exclude' OR (r.disqualified != '' AND r.manual_status != 'include')
       THEN 'disqualified'
  WHEN EXISTS (SELECT 1 FROM drafts d WHERE d.restaurant_id = r.id AND d.status = 'approved') THEN 'approved'
  WHEN EXISTS (SELECT 1 FROM drafts d WHERE d.restaurant_id = r.id AND d.status = 'draft') THEN 'drafted'
  -- An earlier send bounced and the lead moved to another address that isn't drafted yet.
  WHEN EXISTS (SELECT 1 FROM drafts d WHERE d.restaurant_id = r.id AND d.status = 'sent') THEN 'bounced'
  WHEN r.final_score IS NOT NULL AND r.email != '' THEN 'email_found'
  WHEN r.final_score IS NOT NULL THEN 'scored'
  ELSE 'new' END"""

STATES = ("new", "scored", "email_found", "drafted", "approved", "sent", "followed_up",
          "replied", "bounced", "unsubscribed", "disqualified")

# Addresses that can't receive mail: the verifier found no such mailbox (invalid) or no
# mail server for the domain (no_mx), or a send to it hard-bounced. Never drafted,
# approved or sent to; replacements.py swaps them for another address.
# An address actually emailed (by this app, or the old scripts). A row with attempts = 0
# only holds an outcome (Replied/Bounced/Opted out marked by hand, or read from the
# inbox) for an address that was never emailed: it must not count as a send.
SENT_EMAILS_SQL = "SELECT email FROM email_sends WHERE status = 'sent' AND attempts > 0"
# Contact happened: a real send, or a reply or opt-out recorded for the address.
CONTACTED_EMAILS_SQL = (SENT_EMAILS_SQL + " UNION SELECT email FROM email_sends "
                        "WHERE outcome IN ('replied', 'unsubscribed')")

DEAD_STATUSES = ("invalid", "no_mx")
# Verified, but existence couldn't be confirmed either way: allowed, with a warning in review.
UNCONFIRMED_STATUSES = ("catch_all", "error")
DEAD_EMAILS_SQL = ("SELECT email FROM email_verifications WHERE status IN ('invalid', 'no_mx') "
                   "UNION SELECT email FROM email_sends WHERE outcome = 'bounced'")
# Never written to a lead by a scraper: dead, or suppressed (bounced, opted out, removed by hand).
BAD_EMAILS_SQL = DEAD_EMAILS_SQL + " UNION SELECT email FROM suppressions"
DEAD_LABELS = {
    "invalid": "the mail server says this mailbox doesn't exist",
    "no_mx": "the domain can't receive email (no mail server)",
    "bounced": "an earlier email to it bounced",
}
UNCONFIRMED_NOTE = "couldn't confirm this address exists"

# Qualifies for outreach (not disqualified, or manually included).
QUALIFIES_SQL = ("(r.manual_status = 'include' OR (r.manual_status != 'exclude' AND r.disqualified = ''))")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the database, creating and migrating it if needed."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.create_function("plausible_email", 1, lambda e: int(plausible_email(e)), deterministic=True)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Create the schema, or migrate an older database step by step."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= SCHEMA_VERSION:
        return
    if version == 0:
        conn.executescript(SCHEMA)
        version = 1
    for target in range(version + 1, SCHEMA_VERSION + 1):
        conn.executescript("BEGIN;\n" + MIGRATIONS[target] + f"\nPRAGMA user_version={target};\nCOMMIT;")
    conn.commit()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Commit on success, roll back on error."""
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


# ── Normalisation ─────────────────────────────────────────────────────────────

def norm_email(email: str | None) -> str:
    return (email or "").strip().lower()


def website_key(website: str) -> str:
    """Comparable form of a website URL: no scheme, no trailing slash, lowercase."""
    w = (website or "").strip().rstrip("/")
    for prefix in ("http://", "https://"):
        if w.lower().startswith(prefix):
            w = w[len(prefix):]
    return w.lower()


# ── Meta ──────────────────────────────────────────────────────────────────────

def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


# ── Restaurants ───────────────────────────────────────────────────────────────

def add_listings(conn: sqlite3.Connection, listings: Iterable[dict]) -> int:
    """Insert discovered listing stubs; existing URLs are left untouched.
    Returns the number of new rows."""
    ts = now()
    before = conn.total_changes
    conn.executemany(
        "INSERT INTO restaurants (foodyas_url, restaurant_id, name, city, created_at, updated_at) "
        "VALUES (:foodyas_url, :restaurant_id, :name, :city, :ts, :ts) "
        "ON CONFLICT(foodyas_url) DO NOTHING",
        ({"foodyas_url": l["foodyas_url"], "restaurant_id": l.get("restaurant_id", ""),
          "name": l.get("name", ""), "city": l.get("city", ""), "ts": ts} for l in listings),
    )
    return conn.total_changes - before


def save_detail(conn: sqlite3.Connection, record: dict) -> None:
    """Store a scraped Foodyas detail page. Never clears an email already set."""
    ts = now()
    fields = [f for f in RESTAURANT_FIELDS if f not in ("foodyas_url", "email")]
    values = {f: (record.get(f) or "").strip() for f in fields}
    email = norm_email(record.get("email"))
    if email and bad_reason(conn, email):
        email = ""
    conn.execute(
        f"""
        INSERT INTO restaurants (foodyas_url, {", ".join(fields)}, email, email_source,
                                 detail_scraped_at, created_at, updated_at)
        VALUES (:foodyas_url, {", ".join(":" + f for f in fields)}, :email, :email_source,
                :ts, :ts, :ts)
        ON CONFLICT(foodyas_url) DO UPDATE SET
            {", ".join(f"{f} = excluded.{f}" for f in fields)},
            email        = CASE WHEN restaurants.email = '' THEN excluded.email ELSE restaurants.email END,
            email_source = CASE WHEN restaurants.email = '' THEN excluded.email_source ELSE restaurants.email_source END,
            detail_scraped_at = excluded.detail_scraped_at,
            updated_at = excluded.updated_at
        """,
        {**values, "foodyas_url": record["foodyas_url"], "email": email,
         "email_source": "foodyas" if email else "", "ts": ts},
    )


def set_email(conn: sqlite3.Connection, restaurant_pk: int, email: str, source: str) -> int:
    """Set a lead's email. Returns how many unsent drafts were re-pointed to it."""
    conn.execute(
        "UPDATE restaurants SET email = ?, email_source = ?, updated_at = ? WHERE id = ?",
        (norm_email(email), source if email else "", now(), restaurant_pk),
    )
    return retarget_drafts(conn, restaurant_pk, email)


def retarget_drafts(conn: sqlite3.Connection, restaurant_pk: int, email: str, *, unapprove_note: str = "") -> int:
    """Point a lead's unsent first-email drafts at its (new) address. A draft that was
    blocked or failed because of the old address goes back to review. Follow-ups keep
    their address: they reply in the original thread. With `unapprove_note`, approved
    drafts go back to review too, and every draft in review shows the note."""
    if unapprove_note:
        conn.execute("UPDATE drafts SET status = 'draft', error = ?, updated_at = ? "
                     "WHERE restaurant_id = ? AND kind = 'initial' AND status IN ('draft', 'approved')",
                     (unapprove_note, now(), restaurant_pk))
    cur = conn.execute(
        "UPDATE drafts SET email = ?, updated_at = ?, "
        "status = CASE WHEN status IN ('blocked', 'failed') THEN 'draft' ELSE status END, "
        "error = CASE WHEN status IN ('blocked', 'failed') THEN '' ELSE error END "
        "WHERE restaurant_id = ? AND kind = 'initial' AND email != ? "
        "AND status IN ('draft', 'approved', 'blocked', 'failed', 'rejected')",
        (norm_email(email), now(), restaurant_pk, norm_email(email)))
    return cur.rowcount


def update_restaurant(conn: sqlite3.Connection, restaurant_pk: int, changes: dict) -> None:
    """Apply edits from the UI. Only EDITABLE_FIELDS (+ do_not_contact) are accepted."""
    allowed = {k: v for k, v in changes.items() if k in EDITABLE_FIELDS or k in REVIEW_FIELDS}
    if allowed.get("business_type", "unknown") not in BUSINESS_TYPES:
        allowed.pop("business_type")
    if allowed.get("manual_status", "") not in ("", "include", "exclude"):
        allowed.pop("manual_status")
    if allowed.get("social_status", "") not in SOCIAL_STATUSES:
        allowed.pop("social_status")
    sets = {k: (v or "").strip() for k, v in allowed.items()}
    if "email" in sets:
        sets["email"] = norm_email(sets["email"])
        current = conn.execute("SELECT email FROM restaurants WHERE id = ?", (restaurant_pk,)).fetchone()
        if current and current["email"] != sets["email"]:
            sets["email_source"] = "manual" if sets["email"] else ""
            retarget_drafts(conn, restaurant_pk, sets["email"])
    if "do_not_contact" in changes:
        sets["do_not_contact"] = 1 if changes["do_not_contact"] else 0
    if not sets:
        return
    sets["updated_at"] = now()
    assignments = ", ".join(f"{k} = :{k}" for k in sets)
    conn.execute(f"UPDATE restaurants SET {assignments} WHERE id = :pk", {**sets, "pk": restaurant_pk})


def get_restaurant(conn: sqlite3.Connection, restaurant_pk: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM restaurants WHERE id = ?", (restaurant_pk,)).fetchone()


# ── Attempts ──────────────────────────────────────────────────────────────────

def record_website_attempt(conn: sqlite3.Connection, website: str, emails: list[str],
                           phones: list[str], *, status: str = "", best: str = "",
                           found_on: str = "", findings: dict | None = None) -> None:
    conn.execute(
        "INSERT INTO website_attempts (url_key, website, emails, phones, attempted_at, status, best, "
        "found_on, findings) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(url_key) DO UPDATE SET "
        "website = excluded.website, emails = excluded.emails, phones = excluded.phones, "
        "attempted_at = excluded.attempted_at, status = excluded.status, best = excluded.best, "
        "found_on = excluded.found_on, findings = excluded.findings",
        (website_key(website), website, json.dumps(emails), json.dumps(phones), now(), status, best,
         found_on, json.dumps(findings or {})),
    )


def record_fb_attempt(conn: sqlite3.Connection, fb_id: str, email: str, status: str = "") -> None:
    status = status or ("found" if email else "no_email")
    conn.execute(
        "INSERT INTO fb_attempts (fb_id, email, attempted_at, status) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(fb_id) DO UPDATE SET email = excluded.email, attempted_at = excluded.attempted_at, "
        "status = excluded.status",
        (fb_id, norm_email(email), now(), status),
    )


def record_fb_activity(conn: sqlite3.Connection, fb_id: str, last_post: str, status: str) -> int:
    """Store a Facebook activity check and copy a found date onto every lead with that page
    (unless the lead already has a later one). Returns leads updated."""
    conn.execute(
        "INSERT INTO fb_activity (fb_id, last_post, status, checked_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(fb_id) DO UPDATE SET last_post = excluded.last_post, status = excluded.status, "
        "checked_at = excluded.checked_at", (fb_id, last_post, status, now()))
    changed = 0
    if last_post:
        changed += conn.execute(
            "UPDATE restaurants SET last_post = ?, updated_at = ? WHERE restaurant_id = ? "
            "AND (last_post = '' OR last_post GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' AND last_post < ?)",
            (last_post, now(), fb_id, last_post)).rowcount
    if status in ("deleted", "age_gated"):
        changed += conn.execute("UPDATE restaurants SET social_status = ?, updated_at = ? "
                                "WHERE restaurant_id = ? AND social_status = ''", (status, now(), fb_id)).rowcount
    return changed


# ── Replies and deals ─────────────────────────────────────────────────────────

def lead_for_email(conn: sqlite3.Connection, email: str) -> int | None:
    """The lead an address belongs to: the one we emailed at it, else the one that has it."""
    row = conn.execute("SELECT restaurant_id FROM drafts WHERE email = ? AND status = 'sent' "
                       "ORDER BY sent_at DESC LIMIT 1", (norm_email(email),)).fetchone() or conn.execute(
        "SELECT id FROM restaurants WHERE email = ? ORDER BY id LIMIT 1", (norm_email(email),)).fetchone()
    return row[0] if row else None


def record_reply(conn: sqlite3.Connection, email: str, kind: str, subject: str, body: str,
                 message_id: str = "", received_at: str = "") -> bool:
    """Keep a reply's own words. False if this message was stored already."""
    if message_id and conn.execute("SELECT 1 FROM replies WHERE message_id = ?", (message_id,)).fetchone():
        return False
    conn.execute(
        "INSERT INTO replies (email, restaurant_id, kind, subject, body, message_id, received_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (norm_email(email), lead_for_email(conn, email), kind, subject[:300], body.strip()[:4000], message_id,
         received_at or now()))
    return True


def set_deal(conn: sqlite3.Connection, restaurant_pk: int, stage: str, next_action_at: str = "",
             next_action: str = "") -> None:
    """Set a lead's deal stage and next step. Setting a stage answers its waiting replies."""
    if stage not in DEAL_STAGES and stage != "":
        raise ValueError(stage)
    next_action_at = next_action_at.strip()
    if next_action_at and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", next_action_at):
        raise ValueError(next_action_at)
    conn.execute("UPDATE restaurants SET deal_stage = ?, next_action_at = ?, next_action = ?, updated_at = ? "
                 "WHERE id = ?", (stage, next_action_at, next_action.strip()[:300], now(), restaurant_pk))
    if stage:
        mark_answered(conn, restaurant_pk)


def mark_answered(conn: sqlite3.Connection, restaurant_pk: int) -> int:
    return conn.execute("UPDATE replies SET answered_at = ? WHERE restaurant_id = ? AND answered_at = ''",
                        (now(), restaurant_pk)).rowcount


WAITING_REPLIES_SQL = "SELECT * FROM replies WHERE kind = 'replied' AND answered_at = ''"
# Replies the inbox read as an opt-out, not yet looked at by a person.
OPTOUTS_TO_CHECK_SQL = "SELECT * FROM replies WHERE kind = 'unsubscribed' AND answered_at = ''"


def undo_optout(conn: sqlite3.Connection, reply_id: int) -> str:
    """A reply wrongly read as an opt-out ("not right now, maybe in spring"): lift the
    suppression it caused, record it as a reply instead, and put it in the answer queue.
    Returns the address."""
    row = conn.execute("SELECT email FROM replies WHERE id = ?", (reply_id,)).fetchone()
    if not row:
        return ""
    email = row["email"]
    conn.execute("DELETE FROM suppressions WHERE email = ? AND reason = 'unsubscribed'", (email,))
    conn.execute("UPDATE email_sends SET outcome = 'replied', outcome_at = ? WHERE email = ? AND outcome = 'unsubscribed'",
                 (now(), email))
    conn.execute("UPDATE replies SET kind = 'replied', answered_at = '' WHERE id = ?", (reply_id,))
    return email


# ── Email state ───────────────────────────────────────────────────────────────

def record_send(conn: sqlite3.Connection, email: str, ok: bool, error: str = "") -> None:
    conn.execute(
        "INSERT INTO email_sends (email, status, attempts, last_error, updated_at) "
        "VALUES (?, ?, 1, ?, ?) ON CONFLICT(email) DO UPDATE SET "
        "status = excluded.status, attempts = email_sends.attempts + 1, "
        "last_error = excluded.last_error, updated_at = excluded.updated_at",
        (norm_email(email), "sent" if ok else "failed", error, now()),
    )


def record_outcome(conn: sqlite3.Connection, email: str, outcome: str) -> None:
    """replied / bounced / unsubscribed. Unsubscribes (and hard bounces) are suppressed for good.
    For an address never emailed the row gets attempts = 0, so it isn't counted as a send
    (the table only allows status 'sent'/'failed'; see SENT_EMAILS_SQL)."""
    if outcome not in OUTCOMES:
        raise ValueError(outcome)
    email = norm_email(email)
    conn.execute(
        "INSERT INTO email_sends (email, status, attempts, updated_at, outcome, outcome_at) "
        "VALUES (?, 'sent', 0, ?, ?, ?) ON CONFLICT(email) DO UPDATE SET "
        "outcome = excluded.outcome, outcome_at = excluded.outcome_at",
        (email, now(), outcome, now()))
    if outcome in ("unsubscribed", "bounced"):
        suppress(conn, email, outcome)
    # Don't send anything else that's queued for this address.
    conn.execute("UPDATE drafts SET status = 'blocked', error = ?, updated_at = ? "
                 "WHERE email = ? AND status IN ('draft', 'approved')", (outcome, now(), email))


def clear_outcome(conn: sqlite3.Connection, email: str) -> None:
    conn.execute("UPDATE email_sends SET outcome = '', outcome_at = '' WHERE email = ?", (norm_email(email),))


# ── Imported send records ─────────────────────────────────────────────────────
# `import-legacy` copies the old scripts' email_status.json into email_sends with no
# date (updated_at = ''). Sends made by this app always have a dated draft.

META_LEGACY_SENDS_CLEARED = "legacy_sends_cleared"

_LEGACY_SENDS_WHERE = (
    "updated_at = '' AND outcome = '' "
    "AND email NOT IN (SELECT email FROM drafts WHERE status = 'sent' AND email != '')")


def send_record_counts(conn: sqlite3.Connection) -> dict:
    """Addresses marked sent, split into sends by this app and undated imported records."""
    q = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
    return {
        "app": q("SELECT COUNT(DISTINCT email) FROM drafts WHERE status = 'sent' AND kind != 'form' AND email != ''"),
        "imported": q(f"SELECT COUNT(*) FROM email_sends WHERE status = 'sent' AND {_LEGACY_SENDS_WHERE}"),
        "imported_failed": q(f"SELECT COUNT(*) FROM email_sends WHERE status = 'failed' AND {_LEGACY_SENDS_WHERE}"),
    }


def clear_legacy_sends(conn: sqlite3.Connection) -> int:
    """Forget the undated "sent"/"failed" records imported from the old scripts.

    Keeps every address this app sent to (it has a dated draft), and any imported
    address with a reply, bounce or opt-out on record (real contact happened).
    Also stops a later `import-legacy` from bringing them back."""
    cur = conn.execute(f"DELETE FROM email_sends WHERE {_LEGACY_SENDS_WHERE}")
    set_meta(conn, META_LEGACY_SENDS_CLEARED, now())
    return cur.rowcount


def record_verification(conn: sqlite3.Connection, email: str, status: str, detail: str) -> None:
    conn.execute(
        "INSERT INTO email_verifications (email, status, detail, checked_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(email) DO UPDATE SET status = excluded.status, detail = excluded.detail, "
        "checked_at = excluded.checked_at",
        (norm_email(email), status, detail, now()),
    )


def dead_reason(conn: sqlite3.Connection, email: str) -> str:
    """'invalid' / 'no_mx' / 'bounced' if the address can't receive mail, else ''."""
    email = norm_email(email)
    if not email:
        return ""
    row = conn.execute("SELECT status FROM email_verifications WHERE email = ? AND status IN ('invalid', 'no_mx')",
                       (email,)).fetchone()
    if row:
        return row["status"]
    if conn.execute("SELECT 1 FROM email_sends WHERE email = ? AND outcome = 'bounced'", (email,)).fetchone():
        return "bounced"
    return ""


def bad_reason(conn: sqlite3.Connection, email: str) -> str:
    """Why a scraper must not give a lead this address ('' = fine): dead or suppressed."""
    dead = dead_reason(conn, email)
    if dead:
        return dead
    if conn.execute("SELECT 1 FROM suppressions WHERE email = ?", (norm_email(email),)).fetchone():
        return "suppressed"
    return ""


def verification_status(conn: sqlite3.Connection, email: str) -> str:
    row = conn.execute("SELECT status FROM email_verifications WHERE email = ?", (norm_email(email),)).fetchone()
    return row["status"] if row else ""


def suppress(conn: sqlite3.Connection, email: str, reason: str = "") -> None:
    conn.execute(
        "INSERT INTO suppressions (email, reason, created_at) VALUES (?, ?, ?) "
        "ON CONFLICT(email) DO UPDATE SET reason = excluded.reason",
        (norm_email(email), reason, now()),
    )


def unsuppress(conn: sqlite3.Connection, email: str) -> None:
    conn.execute("DELETE FROM suppressions WHERE email = ?", (norm_email(email),))


def clear_email_everywhere(conn: sqlite3.Connection, email: str) -> int:
    """Remove an address from every restaurant that has it. Returns rows changed."""
    cur = conn.execute(
        "UPDATE restaurants SET email = '', email_source = '', updated_at = ? WHERE email = ?",
        (now(), norm_email(email)),
    )
    return cur.rowcount


# ── Reporting ─────────────────────────────────────────────────────────────────

def pipeline_stats(conn: sqlite3.Connection) -> dict:
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]  # noqa: E731
    stats = {
        "listings": q("SELECT COUNT(*) FROM restaurants"),
        "scraped": q("SELECT COUNT(*) FROM restaurants WHERE detail_scraped_at IS NOT NULL"),
        "with_website": q("SELECT COUNT(*) FROM restaurants WHERE website != ''"),
        "with_email": q("SELECT COUNT(*) FROM restaurants WHERE email != ''"),
        "unique_emails": q("SELECT COUNT(DISTINCT email) FROM restaurants WHERE email != ''"),
        "websites_crawled": q("SELECT COUNT(*) FROM website_attempts"),
        "fb_visited": q("SELECT COUNT(*) FROM fb_attempts"),
        "sent": q("SELECT COUNT(*) FROM email_sends WHERE status = 'sent' AND attempts > 0"),
        "sent_by_app": q("SELECT COUNT(DISTINCT email) FROM drafts WHERE status = 'sent' AND kind != 'form' AND email != ''"),
        "failed": q("SELECT COUNT(*) FROM email_sends WHERE status = 'failed'"),
        "suppressed": q("SELECT COUNT(*) FROM suppressions"),
        "cities": q("SELECT COUNT(DISTINCT city) FROM restaurants WHERE detail_scraped_at IS NOT NULL"),
    }
    stats["email_sources"] = {
        r["email_source"] or "unknown": r["n"] for r in conn.execute(
            "SELECT email_source, COUNT(*) AS n FROM restaurants WHERE email != '' "
            "GROUP BY email_source ORDER BY n DESC")
    }
    stats["verification"] = {
        r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM email_verifications GROUP BY status ORDER BY n DESC")
    }
    return stats
