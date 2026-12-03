"""One-off migration of the old CSV + JSON files into the database.

Reads from a data directory (default: data/):

    foodyas_uk_restaurants.csv      (or foodyas_uk_restaurants.csv.bak)
    foodyas_listings_cache.json     discovered listings not yet scraped
    foodyas_progress.json           detail pages already scraped
    website_email_attempts.json     website crawler results
    fb_email_attempts.json          Facebook scraper results
    email_status.json               sent / failed
    email_verification.json         verifier results

Columns from the hand-built CSV are carried over too: `contacted`,
`social_activity`/`last_post` (social activity), `web_findings` (kept as a note),
`message` (becomes a draft in the review queue), and the `find_emails.py` output
columns `found_email`/`all_emails_found`/`crawl_status` — plus its
`find_emails_progress.jsonl`. Everything is matched on the Foodyas URL or the
website, never on row position. Fit scores are recomputed by `outreach qualify`.

Safe to re-run: existing rows are only filled in where empty, unless
overwrite=True, in which case CSV values replace what's in the database.
"""

from __future__ import annotations

import csv
import json
import logging
import sqlite3
from pathlib import Path

from outreach import db, text
from outreach.scrapers.foodyas import META_DISCOVERY_DONE

log = logging.getLogger("outreach.importer")

CSV_NAMES = ("foodyas_uk_restaurants.csv", "foodyas_uk_restaurants.csv.bak")


def _load_json(path: Path):
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def find_csv(data_dir: Path) -> Path | None:
    for name in CSV_NAMES:
        if (data_dir / name).exists():
            return data_dir / name
    return None


def _infer_source(email: str, fb_id: str, website: str,
                  fb_attempts: dict, web_attempts: dict) -> str:
    if not email:
        return ""
    if fb_id and db.norm_email(fb_attempts.get(fb_id)) == email:
        return "facebook"
    if email in web_attempts.get(db.website_key(website), ()):
        return "website"
    return "legacy"


def import_legacy(conn: sqlite3.Connection, data_dir: Path, csv_path: Path | None = None,
                  overwrite: bool = False) -> dict:
    data_dir = Path(data_dir)
    report: dict[str, int | str] = {}
    ts = db.now()
    # The old JSON files never recorded when things happened: store '' rather
    # than pretending it was the import time. The UI shows it as "before migration".
    legacy_ts = ""

    fb_attempts = _load_json(data_dir / "fb_email_attempts.json") or {}
    web_raw = _load_json(data_dir / "website_email_attempts.json") or {}
    web_attempts = {db.website_key(k): [db.norm_email(e) for e in v] for k, v in web_raw.items()}

    # ── Restaurants from the CSV ──────────────────────────────────────────────
    csv_path = Path(csv_path) if csv_path else find_csv(data_dir)
    if csv_path and csv_path.exists():
        with open(csv_path, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        fields = [f for f in db.RESTAURANT_FIELDS if f != "foodyas_url"]
        records = []
        for r in rows:
            url = (r.get("foodyas_url") or "").strip()
            if not url:
                continue
            rec = {f: (r.get(f) or "").strip() for f in fields}
            rec["email"] = db.norm_email(rec["email"])
            rec["foodyas_url"] = url
            rec["email_source"] = _infer_source(rec["email"], rec["restaurant_id"], rec["website"],
                                                fb_attempts, web_attempts)
            rec["ts"] = ts
            rec["legacy"] = ""  # scraped, but when is unknown
            records.append(rec)

        all_cols = fields + ["email_source"]
        if overwrite:
            update = ", ".join(f"{c} = excluded.{c}" for c in all_cols)
        else:
            update = ", ".join(
                f"{c} = CASE WHEN restaurants.{c} = '' THEN excluded.{c} ELSE restaurants.{c} END"
                for c in all_cols)
        with db.transaction(conn):
            conn.executemany(
                f"""INSERT INTO restaurants (foodyas_url, {", ".join(all_cols)},
                                             detail_scraped_at, created_at, updated_at)
                    VALUES (:foodyas_url, {", ".join(":" + c for c in all_cols)}, :legacy, :ts, :ts)
                    ON CONFLICT(foodyas_url) DO UPDATE SET {update},
                        detail_scraped_at = COALESCE(restaurants.detail_scraped_at, excluded.detail_scraped_at)""",
                records,
            )
        report.update(_import_extra_columns(conn, rows, ts))
        report["csv"] = str(csv_path)
        report["csv_rows"] = len(records)
        log.info(f"Imported {len(records)} restaurants from {csv_path.name}")
    else:
        log.warning(f"No restaurants CSV found in {data_dir}")

    # ── Listing stubs from the cache ──────────────────────────────────────────
    cache = _load_json(data_dir / "foodyas_listings_cache.json")
    if cache is not None:
        listings = cache if isinstance(cache, list) else cache.get("listings", [])
        remaining = [] if isinstance(cache, list) else cache.get("remaining_cities") or []
        with db.transaction(conn):
            added = db.add_listings(conn, listings)
            if remaining:
                conn.executemany(
                    "INSERT INTO cities (name, city_id, url) VALUES (?, ?, ?) "
                    "ON CONFLICT(url) DO NOTHING",
                    [(c["city"], c.get("city_id", ""), c["url"]) for c in remaining])
            else:
                db.set_meta(conn, META_DISCOVERY_DONE, ts)
        report["listings_added"] = added
        report["cities_remaining"] = len(remaining)
        log.info(f"Imported {added} new listing stubs from the listings cache"
                 + (f"; {len(remaining)} cities still to discover" if remaining
                    else "; discovery marked complete"))

    progress = _load_json(data_dir / "foodyas_progress.json")
    if progress:
        with db.transaction(conn):
            conn.executemany(
                "UPDATE restaurants SET detail_scraped_at = ? "
                "WHERE foodyas_url = ? AND detail_scraped_at IS NULL",
                [("", u) for u in progress])
        report["progress_urls"] = len(progress)

    # ── Attempts and email state ──────────────────────────────────────────────
    with db.transaction(conn):
        conn.executemany(
            "INSERT INTO fb_attempts (fb_id, email, attempted_at) VALUES (?, ?, ?) "
            "ON CONFLICT(fb_id) DO NOTHING",
            [(k, db.norm_email(v), legacy_ts) for k, v in fb_attempts.items()])
        conn.executemany(
            "INSERT INTO website_attempts (url_key, website, emails, phones, attempted_at) "
            "VALUES (?, ?, ?, '[]', ?) ON CONFLICT(url_key) DO NOTHING",
            [(db.website_key(k), k, json.dumps(v), legacy_ts) for k, v in web_raw.items()])

        status = _load_json(data_dir / "email_status.json") or {}
        if db.get_meta(conn, db.META_LEGACY_SENDS_CLEARED):
            log.info("Skipping email_status.json: its imported 'sent' records were cleared on purpose.")
            status = {}
        conn.executemany(
            "INSERT INTO email_sends (email, status, attempts, updated_at) VALUES (?, ?, 1, ?) "
            "ON CONFLICT(email) DO NOTHING",
            [(db.norm_email(k), v, legacy_ts) for k, v in status.items() if v in ("sent", "failed")])

        verification = _load_json(data_dir / "email_verification.json") or {}
        conn.executemany(
            "INSERT INTO email_verifications (email, status, detail, checked_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(email) DO NOTHING",
            [(db.norm_email(k), v.get("status", "error"), v.get("detail", ""), legacy_ts)
             for k, v in verification.items()])

    report["find_emails_sites"] = _import_find_emails_progress(conn, data_dir / "find_emails_progress.jsonl")
    report.update(fb_attempts=len(fb_attempts), website_attempts=len(web_raw),
                  email_status=len(status), verifications=len(verification))
    log.info(f"Imported {len(fb_attempts)} Facebook attempts, {len(web_raw)} website attempts, "
             f"{len(status)} send statuses, {len(verification)} verifications.")
    return report


def _import_extra_columns(conn: sqlite3.Connection, rows: list[dict], ts: str) -> dict:
    """Columns added by hand in the earlier session, matched on foodyas_url."""
    from outreach.qualify import social_state

    fields = set(rows[0].keys()) if rows else set()
    report = {"contacted": 0, "messages_to_drafts": 0, "found_emails": 0}
    with db.transaction(conn):
        for r in rows:
            url = (r.get("foodyas_url") or "").strip()
            row = conn.execute("SELECT * FROM restaurants WHERE foodyas_url = ?", (url,)).fetchone()
            if not url or row is None:
                continue
            sets: dict[str, str] = {}
            contacted = (r.get("contacted") or "").strip()
            if contacted and not row["contacted"]:
                sets["contacted"] = contacted
                report["contacted"] += 1
            social_raw, last_post = (r.get("social_activity") or "").strip(), (r.get("last_post") or "").strip()
            if (social_raw or last_post) and not row["social_status"] and not row["last_post"]:
                sets["social_status"] = social_state(social_raw, last_post)
                sets["last_post"] = last_post
            notes = [n for n in (row["notes"],) if n]
            if social_raw and f"Facebook (CSV): {social_raw}" not in row["notes"]:
                notes.append(f"Facebook (CSV): {social_raw}")
            web_notes = (r.get("web_findings") or "").strip()
            if web_notes and f"Website (CSV): {web_notes}" not in row["notes"]:
                notes.append(f"Website (CSV): {web_notes}")
            if len(notes) > (1 if row["notes"] else 0):
                sets["notes"] = "\n".join(notes)
            found = db.norm_email(r.get("found_email"))
            if found and not row["email"] and text.plausible_email(found):
                sets["email"], sets["email_source"] = found, "website"
                report["found_emails"] += 1
            if sets:
                sets["updated_at"] = ts
                conn.execute(f"UPDATE restaurants SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?",
                             [*sets.values(), row["id"]])
            # A drafted message from the earlier session: into the review queue, never sent as-is.
            message = (r.get("message") or "").strip()
            email = sets.get("email") or row["email"]
            if message and not contacted and email and not conn.execute(
                    "SELECT 1 FROM drafts WHERE restaurant_id = ?", (row["id"],)).fetchone():
                subject, body = "", message
                first, _, rest = message.partition("\n")
                if first.lower().startswith("subject:"):
                    subject, body = first.split(":", 1)[1].strip(), rest.strip()
                conn.execute(
                    "INSERT INTO drafts (restaurant_id, kind, email, variant, subject, body, flags, status, "
                    "created_at, updated_at) VALUES (?, 'initial', ?, 'imported', ?, ?, ?, 'draft', ?, ?)",
                    (row["id"], email, subject, body, json.dumps(["imported from the CSV — review before approving"]),
                     ts, ts))
                report["messages_to_drafts"] += 1
    if "found_email" in fields or "message" in fields or "contacted" in fields:
        log.info(f"CSV extras: {report['contacted']} contacted, {report['found_emails']} found emails, "
                 f"{report['messages_to_drafts']} drafted messages → review queue")
    return report


def _import_find_emails_progress(conn: sqlite3.Connection, path: Path) -> int:
    """find_emails.py's resumable results, keyed by website."""
    if not path.exists():
        return 0
    n = 0
    with db.transaction(conn), open(path, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            site = text.clean_website(r.get("site", ""))
            if not site:
                continue
            emails = [e for e in (x.strip() for x in (r.get("all_emails_found") or "").split(";")) if e]
            conn.execute(
                "INSERT INTO website_attempts (url_key, website, emails, phones, attempted_at, status, best, found_on) "
                "VALUES (?, ?, ?, '[]', '', ?, ?, ?) ON CONFLICT(url_key) DO NOTHING",
                (db.website_key(site), site, json.dumps(emails), r.get("status", ""), r.get("found_email", ""),
                 r.get("found_on", "")))
            n += 1
    log.info(f"Imported {n} sites from {path.name}")
    return n
