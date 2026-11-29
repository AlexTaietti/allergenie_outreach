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

SCHEMA_VERSION = 1

# Columns that come from Foodyas / enrichment and are shared with the CSV export.
RESTAURANT_FIELDS = [
    "name", "city", "category", "address", "phone",
    "website", "facebook", "instagram", "email",
    "opening_hours", "description", "restaurant_id", "foodyas_url",
]

# Fields a person may edit from the web UI.
EDITABLE_FIELDS = [
    "name", "city", "category", "address", "phone", "website",
    "facebook", "instagram", "email", "opening_hours", "description", "notes",
]

EMAIL_SOURCES = ("foodyas", "website", "facebook", "manual", "legacy")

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


_EMAIL_SHAPE = re.compile(r"^[a-z0-9_%+'-]+(\.[a-z0-9_%+'-]+)*@[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}$")
_FILE_TLDS = {"js", "css", "png", "jpg", "jpeg", "gif", "svg", "webp", "ico", "json", "php", "html"}


def plausible_email(email: str | None) -> bool:
    """Reject crawler junk: filenames (x@2x.png, a.@b.js), tracking ids, broken syntax."""
    email = norm_email(email)
    if not _EMAIL_SHAPE.match(email):
        return False
    domain = email.rsplit("@", 1)[1]
    return domain.rsplit(".", 1)[1] not in _FILE_TLDS and "sentry" not in domain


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
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= SCHEMA_VERSION:
        return
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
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


def set_email(conn: sqlite3.Connection, restaurant_pk: int, email: str, source: str) -> None:
    conn.execute(
        "UPDATE restaurants SET email = ?, email_source = ?, updated_at = ? WHERE id = ?",
        (norm_email(email), source if email else "", now(), restaurant_pk),
    )


def update_restaurant(conn: sqlite3.Connection, restaurant_pk: int, changes: dict) -> None:
    """Apply edits from the UI. Only EDITABLE_FIELDS (+ do_not_contact) are accepted."""
    allowed = {k: v for k, v in changes.items() if k in EDITABLE_FIELDS}
    sets = {k: (v or "").strip() for k, v in allowed.items()}
    if "email" in sets:
        sets["email"] = norm_email(sets["email"])
        current = conn.execute("SELECT email FROM restaurants WHERE id = ?", (restaurant_pk,)).fetchone()
        if current and current["email"] != sets["email"]:
            sets["email_source"] = "manual" if sets["email"] else ""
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

def record_website_attempt(conn: sqlite3.Connection, website: str,
                           emails: list[str], phones: list[str]) -> None:
    conn.execute(
        "INSERT INTO website_attempts (url_key, website, emails, phones, attempted_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(url_key) DO UPDATE SET "
        "website = excluded.website, emails = excluded.emails, phones = excluded.phones, "
        "attempted_at = excluded.attempted_at",
        (website_key(website), website, json.dumps(emails), json.dumps(phones), now()),
    )


def record_fb_attempt(conn: sqlite3.Connection, fb_id: str, email: str) -> None:
    conn.execute(
        "INSERT INTO fb_attempts (fb_id, email, attempted_at) VALUES (?, ?, ?) "
        "ON CONFLICT(fb_id) DO UPDATE SET email = excluded.email, attempted_at = excluded.attempted_at",
        (fb_id, norm_email(email), now()),
    )


# ── Email state ───────────────────────────────────────────────────────────────

def record_send(conn: sqlite3.Connection, email: str, ok: bool, error: str = "") -> None:
    conn.execute(
        "INSERT INTO email_sends (email, status, attempts, last_error, updated_at) "
        "VALUES (?, ?, 1, ?, ?) ON CONFLICT(email) DO UPDATE SET "
        "status = excluded.status, attempts = email_sends.attempts + 1, "
        "last_error = excluded.last_error, updated_at = excluded.updated_at",
        (norm_email(email), "sent" if ok else "failed", error, now()),
    )


def record_verification(conn: sqlite3.Connection, email: str, status: str, detail: str) -> None:
    conn.execute(
        "INSERT INTO email_verifications (email, status, detail, checked_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(email) DO UPDATE SET status = excluded.status, detail = excluded.detail, "
        "checked_at = excluded.checked_at",
        (norm_email(email), status, detail, now()),
    )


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
        "sent": q("SELECT COUNT(*) FROM email_sends WHERE status = 'sent'"),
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
