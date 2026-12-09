"""Swap dead addresses for another one the crawlers found.

An address is dead when the verifier says the mailbox or its domain doesn't exist
(`invalid` / `no_mx`) or an email to it hard-bounced. Each lead using it gets the
next usable address found for that business: its website's other addresses (best
first, as the crawler ranks them), then its Facebook page's. Addresses that are
dead, suppressed or implausible are skipped, and so is a business-domain address
that doesn't match the business (a web agency's or a listings site's). With no alternative the lead's email
is cleared, so it goes back to "needs an email".

The lead's unsent first-email drafts follow the new address and go back to the
review queue (an approved draft is un-approved: a person checks the new address
before anything is sent). Every swap is logged in `email_replacements`.

Runs automatically when `verify` finds a dead address and when `inbox` (or the
"Bounced" button) records a hard bounce; `outreach replace-dead-emails` sweeps
the whole table.
"""

from __future__ import annotations

import json
import logging
import sqlite3

from outreach import db, text
from outreach.scrapers.website import candidate_emails, rank_emails

log = logging.getLogger("outreach.replacements")


def alternatives(conn: sqlite3.Connection, lead: sqlite3.Row | dict) -> list[tuple[str, str]]:
    """Usable (email, source) pairs for a lead other than its current address, best first."""
    found: list[tuple[str, str]] = []
    if lead["website"]:
        site = text.clean_website(lead["website"])
        found += [(e, "website") for e in rank_emails(candidate_emails(conn, lead["website"]), site)]
    fb_id = (lead["restaurant_id"] or "").strip()
    if fb_id:
        row = conn.execute("SELECT email FROM fb_attempts WHERE fb_id = ? AND email != ''", (fb_id,)).fetchone()
        if row and text.plausible_email(row["email"]):
            found.append((row["email"], "facebook"))
    out, seen = [], {db.norm_email(lead["email"])}
    for email, source in found:
        email = db.norm_email(email)
        if email in seen or db.bad_reason(conn, email) \
                or not text.domain_matches_business(email, lead["name"], lead["website"]):
            continue
        seen.add(email)
        out.append((email, source))
    return out


def replace_address(conn: sqlite3.Connection, email: str, reason: str = "", *,
                    dry_run: bool = False) -> list[dict]:
    """Replace a dead address on every lead that uses it. Returns one change per lead.
    `reason` defaults to why the address is dead; a live address is left alone."""
    email = db.norm_email(email)
    reason = reason or db.dead_reason(conn, email)
    if not email or not reason:
        return []
    changes = []
    for lead in conn.execute("SELECT * FROM restaurants WHERE email = ? ORDER BY id", (email,)).fetchall():
        alts = alternatives(conn, lead)
        new, source = alts[0] if alts else ("", "")
        changes.append({"restaurant_id": lead["id"], "name": lead["name"], "old": email,
                        "new": new, "source": source, "reason": reason})
        if dry_run:
            continue
        db.set_email(conn, lead["id"], new, source)
        note = f"Address changed: {email} was dead ({reason}), now {new or 'none'}. Check it before approving."
        for draft in conn.execute(
                "SELECT id, flags FROM drafts WHERE restaurant_id = ? AND kind = 'initial' AND email = ? "
                "AND status IN ('draft', 'approved')", (lead["id"], new)).fetchall():
            flags = [note] + [f for f in json.loads(draft["flags"] or "[]") if not f.startswith("Address changed:")]
            conn.execute("UPDATE drafts SET status = 'draft', flags = ?, updated_at = ? WHERE id = ?",
                         (json.dumps(flags), db.now(), draft["id"]))
        conn.execute("INSERT INTO email_replacements (restaurant_id, old_email, new_email, new_source, reason, "
                     "created_at) VALUES (?, ?, ?, ?, ?, ?)", (lead["id"], email, new, source, reason, db.now()))
    return changes


def dead_in_use(conn: sqlite3.Connection) -> list[str]:
    return [e for (e,) in conn.execute(
        f"SELECT DISTINCT email FROM restaurants WHERE email != '' AND email IN ({db.DEAD_EMAILS_SQL}) ORDER BY email")]


def log_changes(changes: list[dict], *, dry_run: bool = False) -> None:
    verb = "would change" if dry_run else "→"
    for c in changes:
        target = f"{c['new']} ({c['source']})" if c["new"] else "no other address: email cleared"
        log.info(f"  ↺  {c['name']}: {c['old']} [{c['reason']}] {verb} {target}")


def run(conn: sqlite3.Connection, *, dry_run: bool = False) -> list[dict]:
    """Replace every dead address still on a lead."""
    emails = dead_in_use(conn)
    log.info(f"{len(emails)} dead address(es) still on leads.")
    changes: list[dict] = []
    with db.transaction(conn):
        for email in emails:
            changes += replace_address(conn, email, dry_run=dry_run)
    log_changes(changes, dry_run=dry_run)
    replaced = sum(1 for c in changes if c["new"])
    log.info(f"{'Would replace' if dry_run else 'Replaced'} {replaced}, "
             f"{'would clear' if dry_run else 'cleared'} {len(changes) - replaced} (no other address found).")
    if dry_run:
        log.info("Dry run: nothing changed.")
    return changes


def history(conn: sqlite3.Connection, restaurant_pk: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM email_replacements WHERE restaurant_id = ? ORDER BY id DESC",
                        (restaurant_pk,)).fetchall()
