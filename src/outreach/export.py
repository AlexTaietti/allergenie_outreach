"""Exports: the restaurants table as CSV, or a plain list of email addresses."""

from __future__ import annotations

import csv
import io
import sqlite3
from typing import Iterable

from outreach import db

EXPORT_FIELDS = db.RESTAURANT_FIELDS + [
    "email_source", "final_score", "fit_tier", "fit_reasons", "disqualified", "flags", "business_type",
    "social_status", "last_post", "notes", "do_not_contact", "send_status", "outcome", "verification"]

EXPORT_SELECT = """
SELECT r.*, CASE WHEN s.attempts > 0 THEN s.status ELSE '' END AS send_status, COALESCE(s.outcome, '') AS outcome,
       COALESCE(v.status, '') AS verification
FROM restaurants r
LEFT JOIN email_sends s ON s.email = r.email AND r.email != ''
LEFT JOIN email_verifications v ON v.email = r.email AND r.email != ''
"""


def write_csv(rows: Iterable[sqlite3.Row], out) -> int:
    writer = csv.DictWriter(out, fieldnames=EXPORT_FIELDS, extrasaction="ignore")
    writer.writeheader()
    n = 0
    for r in rows:
        writer.writerow({k: r[k] for k in EXPORT_FIELDS})
        n += 1
    return n


def restaurants_csv(conn: sqlite3.Connection, where: str = "", params: list | None = None,
                    include_stubs: bool = False) -> str:
    clauses = [where] if where else []
    if not include_stubs:
        clauses.append("r.detail_scraped_at IS NOT NULL")
    sql = EXPORT_SELECT + (" WHERE " + " AND ".join(clauses) if clauses else "") + " ORDER BY r.id"
    buf = io.StringIO()
    write_csv(conn.execute(sql, params or []), buf)
    return buf.getvalue()


def unique_emails(conn: sqlite3.Connection, email_filter: str | None = None) -> list[str]:
    sql = "SELECT email FROM restaurants WHERE email != ''"
    params: list = []
    if email_filter:
        sql += " AND instr(email, ?) > 0"
        params.append(email_filter.lower().strip())
    sql += " GROUP BY email ORDER BY MIN(id)"
    return [r[0] for r in conn.execute(sql, params)]
