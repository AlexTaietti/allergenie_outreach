"""Send the outreach email to every eligible address, in batches.

An address is eligible when it:
  * is on at least one restaurant not marked do-not-contact,
  * is not in the suppression list,
  * has not already been sent to (failed sends are retried),
  * did not verify as `invalid` / `no_mx` (unless include_invalid=True),
  * looks like a real address (not crawler junk such as `a.@b.js`).

Each address is emailed once, however many restaurants share it. Every outcome
is written to `email_sends` immediately, so an interrupted batch never re-sends.
"""

from __future__ import annotations

import logging
import random
import smtplib
import sqlite3
import time
import uuid
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate

from outreach import db
from outreach.mailer.config import SmtpConfig

log = logging.getLogger("outreach.sender")

DEFAULT_DELAY = 2.0
DEFAULT_BATCH = 50
BAD_VERIFICATION = ("invalid", "no_mx")


def eligible_sql(*, include_invalid: bool = False, email_filter: str | None = None,
                 city: str | None = None) -> tuple[str, list]:
    """SQL selecting (email, name, city, restaurant_pk) — one row per address."""
    where = [
        "r.email != ''",
        "plausible_email(r.email)",
        "r.do_not_contact = 0",
        "r.email NOT IN (SELECT email FROM suppressions)",
        "r.email NOT IN (SELECT email FROM email_sends WHERE status = 'sent')",
    ]
    params: list = []
    if not include_invalid:
        where.append("r.email NOT IN (SELECT email FROM email_verifications "
                     f"WHERE status IN ({', '.join('?' * len(BAD_VERIFICATION))}))")
        params.extend(BAD_VERIFICATION)
    if email_filter:
        where.append("instr(r.email, ?) > 0")
        params.append(email_filter.lower().strip())
    if city:
        where.append("r.city = ? COLLATE NOCASE")
        params.append(city)
    sql = (
        "SELECT r.email, MIN(r.id) AS restaurant_pk, r.name, r.city "
        "FROM restaurants r WHERE " + " AND ".join(where) + " "
        # An address on a do-not-contact row is excluded everywhere.
        "AND r.email NOT IN (SELECT email FROM restaurants WHERE do_not_contact = 1 AND email != '') "
        "GROUP BY r.email ORDER BY MIN(r.id)"
    )
    return sql, params


def pending(conn: sqlite3.Connection, limit: int | None = None, **filters) -> list[sqlite3.Row]:
    sql, params = eligible_sql(**filters)
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def count_pending(conn: sqlite3.Connection, **filters) -> int:
    sql, params = eligible_sql(**filters)
    return conn.execute(f"SELECT COUNT(*) FROM ({sql})", params).fetchone()[0]


# ── SMTP ──────────────────────────────────────────────────────────────────────

def make_smtp(config: SmtpConfig) -> smtplib.SMTP:
    host, port = config["SMTP_HOST"], int(config["SMTP_PORT"])
    security = config.get("SMTP_SECURITY", "tls").lower()
    log.info(f"Connecting to SMTP: {host}:{port} ({security.upper()})")
    if security == "ssl":
        smtp = smtplib.SMTP_SSL(host, port, timeout=10)
        smtp.ehlo()
    else:
        smtp = smtplib.SMTP(host, port, timeout=10)
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()
    smtp.login(config["SMTP_USER"], config["SMTP_PASS"])
    log.info("SMTP connected.")
    return smtp


def build_message(config: SmtpConfig, to_email: str, html_body: str, plain_body: str) -> str:
    """multipart/alternative (plain + HTML) with the headers spam filters check for."""
    msg = MIMEMultipart("alternative")
    msg["Subject"] = config["SUBJECT"]
    msg["From"] = formataddr((config.get("FROM_NAME"), config["FROM_EMAIL"]))
    msg["To"] = to_email
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = f"<{uuid.uuid4()}@{config['FROM_EMAIL'].split('@')[-1]}>"
    msg["List-Unsubscribe"] = f"<mailto:{config.unsubscribe_email}?subject=unsubscribe>"
    msg.attach(MIMEText(plain_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    return msg.as_string()


class Sender:
    """Holds one SMTP connection and reconnects if the server drops it."""

    def __init__(self, config: SmtpConfig, html_body: str, plain_body: str):
        self.config, self.html, self.plain = config, html_body, plain_body
        self.smtp: smtplib.SMTP | None = None

    def __enter__(self) -> "Sender":
        self.smtp = make_smtp(self.config)
        return self

    def __exit__(self, *exc) -> None:
        if self.smtp:
            try:
                self.smtp.quit()
            except Exception:
                pass

    def send(self, to_email: str) -> tuple[bool, str]:
        raw = build_message(self.config, to_email, self.html, self.plain)
        try:
            self.smtp.sendmail(self.config["FROM_EMAIL"], [to_email], raw)
            return True, ""
        except smtplib.SMTPServerDisconnected:
            log.warning("  SMTP disconnected — reconnecting…")
            try:
                self.smtp = make_smtp(self.config)
                self.smtp.sendmail(self.config["FROM_EMAIL"], [to_email], raw)
                return True, ""
            except Exception as exc:
                return False, f"after reconnect: {exc}"
        except Exception as exc:
            return False, str(exc)


# ── Runner ────────────────────────────────────────────────────────────────────

def run(conn: sqlite3.Connection, config: SmtpConfig, html_body: str, plain_body: str, *,
        batch: int = DEFAULT_BATCH, delay: float = DEFAULT_DELAY, dry_run: bool = False,
        email_filter: str | None = None, city: str | None = None,
        include_invalid: bool = False) -> dict:
    filters = dict(email_filter=email_filter, city=city, include_invalid=include_invalid)
    total = count_pending(conn, **filters)
    targets = pending(conn, limit=batch, **filters)

    log.info("=" * 60)
    log.info(f"  Restaurant Email Sender{'  [DRY RUN]' if dry_run else ''}")
    log.info(f"  Batch      : {len(targets)} of {total} eligible addresses")
    log.info(f"  Delay      : ~{delay}s between sends (randomised ±50%)")
    log.info(f"  From       : {config.get('FROM_NAME')} <{config['FROM_EMAIL']}>")
    log.info(f"  Subject    : {config['SUBJECT']}")
    if email_filter:
        log.info(f"  Filter     : addresses containing '{email_filter}'")
    if city:
        log.info(f"  City       : {city}")
    log.info("=" * 60)
    if not targets:
        log.info("Nothing to send.")
        return {"sent": 0, "failed": 0, "remaining": total}

    sent = failed = 0
    if dry_run:
        for n, row in enumerate(targets, 1):
            log.info(f"[{n}/{len(targets)}] [DRY RUN] {row['name']}  →  {row['email']}")
        return {"sent": 0, "failed": 0, "remaining": total, "would_send": len(targets)}

    try:
        with Sender(config, html_body, plain_body) as sender:
            for n, row in enumerate(targets, 1):
                to_email = row["email"]
                log.info(f"[{n}/{len(targets)}] {row['name']}  →  {to_email}")
                ok, error = sender.send(to_email)
                with db.transaction(conn):
                    db.record_send(conn, to_email, ok, error)
                if ok:
                    sent += 1
                    log.info("  ✓ sent")
                else:
                    failed += 1
                    log.error(f"  ✗ failed: {error}")
                if n < len(targets):
                    time.sleep(delay * random.uniform(0.5, 1.5))
    except KeyboardInterrupt:
        log.warning("\n⚠  Interrupted — every send so far is recorded.")

    log.info("=" * 60)
    log.info(f"  Sent      : {sent}")
    log.info(f"  Failed    : {failed}")
    log.info(f"  Remaining : {max(0, total - sent)}")
    log.info("=" * 60)
    return {"sent": sent, "failed": failed, "remaining": max(0, total - sent)}


def send_test(config: SmtpConfig, html_body: str, plain_body: str, address: str) -> bool:
    """Send one email to `address`. Not recorded anywhere."""
    with Sender(config, html_body, plain_body) as sender:
        ok, error = sender.send(address)
    if ok:
        log.info(f"✅ Test email sent to {address}")
    else:
        log.error(f"❌ Test email to {address} failed: {error}")
    return ok
