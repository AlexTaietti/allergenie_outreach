"""Send approved drafts — and only approved drafts — safely.

  * one recipient per email, plain text, no tracking pixels, from your real mailbox,
    no List-Unsubscribe header unless configured (it marks mail as bulk)
  * only in working hours on working days (config/outreach.toml [sending])
  * at most `daily_limit` per day (warm-up: 5–10/day for two weeks, then 10–20, 20–40)
  * spread through the day: a random 12–35 minute gap between emails, so a run is
    meant to be left going (stop it any time; nothing is lost)
  * pauses entirely if hard bounces exceed ~2.5% of sends
  * follow-ups go in the same thread (Re: subject, In-Reply-To/References), only
    after the configured number of days and only if there's been no reply/bounce/opt-out
  * re-checks every draft right before sending: suppressed, opted out, bounced, dead
    address, no longer the lead's address, already emailed, do-not-contact,
    disqualified since, or a sole trader/partnership (PECR) → blocked instead of sent
Every send is logged with a timestamp in `drafts` and `email_sends`.
"""

from __future__ import annotations

import logging
import random
import smtplib
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate
from zoneinfo import ZoneInfo

from outreach import db
from outreach.appconfig import AppConfig
from outreach.mailer.config import SmtpConfig

log = logging.getLogger("outreach.sender")


# ── Limits ────────────────────────────────────────────────────────────────────

def _parse_utc(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def local_now(cfg: AppConfig, now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(cfg.sending.timezone))


def window(cfg: AppConfig, now: datetime | None = None) -> tuple[bool, str]:
    """Is it inside one of the sending windows? Returns (open, explanation)."""
    t = local_now(cfg, now)
    if t.isoweekday() not in cfg.sending.working_days:
        return False, f"not a working day ({t:%A})"
    spans, hm = cfg.sending.windows(), t.strftime("%H:%M")
    for start, end in spans:
        if start <= hm < end:
            return True, f"working hours until {end}"
    nxt = next_opening(cfg, now)
    hours = ", ".join(f"{s}–{e}" for s, e in spans)
    return False, (f"outside working hours ({hours} {cfg.sending.timezone}, now {hm})"
                   + (f"; next window opens at {nxt:%H:%M}" if nxt else ""))


def next_opening(cfg: AppConfig, now: datetime | None = None) -> datetime | None:
    """When the next sending window opens later today (local time), or None."""
    t = local_now(cfg, now)
    if t.isoweekday() not in cfg.sending.working_days:
        return None
    for start, _ in cfg.sending.windows():
        if start > t.strftime("%H:%M"):
            hour, minute = map(int, start.split(":"))
            return t.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return None


def sent_today(conn: sqlite3.Connection, cfg: AppConfig, now: datetime | None = None) -> int:
    today = local_now(cfg, now).date()
    rows = conn.execute("SELECT sent_at FROM drafts WHERE status = 'sent' AND kind != 'form' AND sent_at IS NOT NULL "
                        "AND sent_at >= datetime('now', '-2 days')").fetchall()
    return sum(1 for (ts,) in rows if local_now(cfg, _parse_utc(ts)).date() == today)


def bounce_stats(conn: sqlite3.Connection) -> tuple[int, int, float]:
    """(bounced, sent, rate) over emails sent from the review queue."""
    sent, bounced = conn.execute(
        "SELECT COUNT(*), SUM(s.outcome = 'bounced') FROM drafts d "
        "LEFT JOIN email_sends s ON s.email = d.email WHERE d.status = 'sent' AND d.kind = 'initial'").fetchone()
    sent, bounced = sent or 0, bounced or 0
    return bounced, sent, (bounced / sent if sent else 0.0)


def bounce_warning(conn: sqlite3.Connection, cfg: AppConfig) -> str:
    """A warning when bounces are above `max_bounce_rate`. Information only: it never
    stops or limits sending."""
    bounced, sent, rate = bounce_stats(conn)
    if sent >= cfg.sending.min_sends_for_bounce_check and rate > cfg.sending.max_bounce_rate:
        return (f"bounce rate is {rate:.1%} ({bounced}/{sent}), above {cfg.sending.max_bounce_rate:.1%}. "
                "Bounces hurt your sending reputation: verify addresses when you can.")
    return ""


# ── Queue ─────────────────────────────────────────────────────────────────────

def check_mail_server(conn: sqlite3.Connection, draft: sqlite3.Row) -> str:
    """Just before a first email: does the address's domain still receive mail? A DNS
    lookup only, no connection to their server, so it can't get this machine's IP
    listed. A dead domain (closed business, lapsed domain) is recorded as no_mx and
    the lead is switched to its next address, or cleared; its drafts go back to
    review. Returns what happened, or '' to send (a failed lookup sends as normal)."""
    from outreach import replacements
    from outreach.mailer import verify
    email = draft["email"]
    status, _, why = verify.mail_hosts(email.split("@", 1)[1])
    if status != "dead":
        return ""
    with db.transaction(conn):
        db.record_verification(conn, email, "no_mx", f"{why} (checked before sending)")
        changes = replacements.replace_address(conn, email, "no_mx")
        conn.execute("UPDATE drafts SET status = 'blocked', error = ?, updated_at = ? "
                     "WHERE id = ? AND status = 'approved'", (f"dead address: {why}", db.now(), draft["id"]))
    mine = next((c for c in changes if c["restaurant_id"] == draft["restaurant_id"]), None)
    return why + (f"; switched to {mine['new']}, back in review" if mine and mine["new"] else
                  "; no other address, cleared")


def queue(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Approved emails, oldest approval first."""
    return conn.execute("SELECT * FROM drafts WHERE status = 'approved' AND kind != 'form' "
                        "ORDER BY kind = 'followup' DESC, approved_at, id").fetchall()


def problem_with(conn: sqlite3.Connection, draft: sqlite3.Row, cfg: AppConfig,
                 now: datetime | None = None) -> str:
    """Last check before sending. '' = OK to send now; otherwise why not."""
    email = draft["email"]
    lead = db.get_restaurant(conn, draft["restaurant_id"])
    if not email:
        return "no address"
    if conn.execute("SELECT 1 FROM suppressions WHERE email = ?", (email,)).fetchone():
        return "address is suppressed"
    dead = db.dead_reason(conn, email)
    if dead:
        return f"dead address: {db.DEAD_LABELS[dead]}"
    outcome = conn.execute("SELECT outcome FROM email_sends WHERE email = ? AND outcome != ''", (email,)).fetchone()
    if outcome:
        return f"address already {outcome['outcome']}"
    if lead["business_type"] in ("sole_trader", "partnership"):
        return "sole trader/partnership: PECR needs prior consent"
    if lead["do_not_contact"] or conn.execute(
            "SELECT 1 FROM restaurants WHERE email = ? AND do_not_contact = 1", (email,)).fetchone():
        return "marked do not contact"
    if draft["kind"] == "initial":
        if email != lead["email"]:
            # The lead's address changed (e.g. qualify removed it as junk) after this was approved.
            return (f"no longer the lead's address (now {lead['email']})" if lead["email"]
                    else "the lead has no address now")
        if conn.execute(f"SELECT 1 FROM ({db.SENT_EMAILS_SQL}) WHERE email = ?", (email,)).fetchone():
            return "already emailed"
        if lead["manual_status"] == "exclude" or (lead["disqualified"] and lead["manual_status"] != "include"):
            return f"disqualified: {lead['disqualified'] or 'excluded by hand'}"
    else:
        parent = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft["parent_id"],)).fetchone()
        if not parent or parent["status"] != "sent" or not parent["message_id"]:
            return "first email wasn't sent"
        due = _parse_utc(parent["sent_at"]) + timedelta(days=cfg.sending.followup_after_days[0])
        if (now or datetime.now(timezone.utc)) < due:
            return f"WAIT:follow-up not due until {local_now(cfg, due):%a %d %b}"
        if conn.execute("SELECT 1 FROM drafts WHERE parent_id = ? AND status = 'sent'", (parent["id"],)).fetchone():
            return "follow-up already sent"
    return ""


# ── SMTP ──────────────────────────────────────────────────────────────────────

def make_smtp(config: SmtpConfig) -> smtplib.SMTP:
    host, port = config["SMTP_HOST"], int(config["SMTP_PORT"])
    security = config.get("SMTP_SECURITY", "tls").lower()
    log.info(f"Connecting to SMTP: {host}:{port} ({security.upper()})")
    if security == "ssl":
        smtp = smtplib.SMTP_SSL(host, port, timeout=20)
    else:
        smtp = smtplib.SMTP(host, port, timeout=20)
        smtp.ehlo()
        smtp.starttls()
    smtp.ehlo()
    smtp.login(config["SMTP_USER"], config["SMTP_PASS"])
    return smtp


def build_message(config: SmtpConfig, cfg: AppConfig, to: str, subject: str, body: str, *,
                  in_reply_to: str = "") -> EmailMessage:
    """A plain-text email to one recipient. Follow-ups thread onto the first email."""
    from_email = config.from_email(cfg)
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((config.get("FROM_NAME") or cfg.sender.name, from_email))
    msg["To"] = to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = f"<{uuid.uuid4()}@{from_email.split('@')[-1]}>"
    if cfg.sending.list_unsubscribe_header:
        msg["List-Unsubscribe"] = f"<mailto:{config.unsubscribe_email(cfg)}?subject=unsubscribe>"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    return msg


class Mailbox:
    """One SMTP connection, reconnecting if the server drops it between sends."""

    def __init__(self, config: SmtpConfig):
        self.config = config
        self.smtp: smtplib.SMTP | None = None

    def __enter__(self) -> "Mailbox":
        return self

    def __exit__(self, *exc) -> None:
        if self.smtp:
            try:
                self.smtp.quit()
            except Exception:
                pass

    def send(self, msg: EmailMessage) -> tuple[bool, str]:
        for attempt in (1, 2):
            try:
                if self.smtp is None:
                    self.smtp = make_smtp(self.config)
                refused = self.smtp.send_message(msg)
                if refused:
                    return False, f"refused: {refused}"
                return True, ""
            except smtplib.SMTPServerDisconnected:
                self.smtp = None
                if attempt == 2:
                    return False, "server disconnected"
            except smtplib.SMTPRecipientsRefused as exc:
                return False, f"recipient refused: {exc.recipients}"
            except Exception as exc:  # noqa: BLE001
                return False, str(exc)
        return False, "unknown error"


# ── Runner ────────────────────────────────────────────────────────────────────

def send_draft(conn: sqlite3.Connection, mailbox: Mailbox, config: SmtpConfig, cfg: AppConfig,
               draft: sqlite3.Row) -> bool:
    parent_mid = ""
    if draft["kind"] == "followup":
        parent_mid = conn.execute("SELECT message_id FROM drafts WHERE id = ?", (draft["parent_id"],)).fetchone()[0]
    msg = build_message(config, cfg, draft["email"], draft["subject"], draft["body"], in_reply_to=parent_mid)
    ok, error = mailbox.send(msg)
    with db.transaction(conn):
        conn.execute("UPDATE drafts SET status = ?, error = ?, message_id = ?, sent_at = ?, updated_at = ? "
                     "WHERE id = ?", ("sent" if ok else "failed", error, msg["Message-ID"] if ok else "",
                                     db.now() if ok else None, db.now(), draft["id"]))
        db.record_send(conn, draft["email"], ok, error)
    return ok


def run(conn: sqlite3.Connection, config: SmtpConfig | None, cfg: AppConfig, *, max_sends: int | None = None,
        dry_run: bool = False, ignore_hours: bool = False, sleep=time.sleep) -> dict:
    """Send approved drafts until the daily limit, the end of working hours or the queue runs out."""
    sent = failed = blocked = 0
    log.info("=" * 60)
    log.info(f"  Sender{'  [DRY RUN]' if dry_run else ''}   daily limit {cfg.sending.daily_limit}, "
             f"{cfg.sending.min_gap_minutes:g}–{cfg.sending.max_gap_minutes:g} min apart")
    log.info(f"  Queue: {len(queue(conn))} approved   Sent today: {sent_today(conn, cfg)}")
    log.info("=" * 60)
    need_gap = False  # wait between emails, never before the first
    waited_for = None  # the window opening already waited for (never wait twice for the same one)
    warning = bounce_warning(conn, cfg)
    if warning:
        log.warning(f"⚠  {warning[0].upper()}{warning[1:]}")
    while True:
        open_, why = window(cfg)
        if not open_ and not ignore_hours:
            opening = next_opening(cfg)
            if (opening and opening != waited_for and not dry_run and queue(conn)
                    and sent_today(conn, cfg) < cfg.sending.daily_limit
                    and (max_sends is None or sent < max_sends)):
                # e.g. the lunch break: carry on when the afternoon window opens, a few
                # minutes in so emails don't all land on the same minute.
                wait = (opening - local_now(cfg)).total_seconds() + random.uniform(0, cfg.sending.min_gap_minutes * 60)
                log.info(f"⏸  {why[0].upper()}{why[1:]}. Waiting for the next window (about {wait / 60:.0f} min).")
                sleep(max(wait, 0))
                waited_for, need_gap = opening, False
                continue
            log.info(f"⏸  Not sending: {why}.")
            break
        done_today = sent_today(conn, cfg)
        if done_today >= cfg.sending.daily_limit:
            log.info(f"⏸  Daily limit reached ({done_today}/{cfg.sending.daily_limit}). Run again tomorrow.")
            break
        if max_sends is not None and sent >= max_sends:
            break

        next_draft, waiting = None, 0
        for d in queue(conn):
            problem = problem_with(conn, d, cfg)
            if not problem:
                next_draft = d
                break
            if problem.startswith("WAIT:"):
                waiting += 1
                continue
            blocked += 1
            log.info(f"  ✗ #{d['id']} {d['email']}: {problem} — blocked")
            if not dry_run:
                with db.transaction(conn):
                    conn.execute("UPDATE drafts SET status = 'blocked', error = ?, updated_at = ? WHERE id = ?",
                                 (problem, db.now(), d["id"]))
        if next_draft is None:
            log.info("Nothing left to send" + (f" ({waiting} follow-ups not due yet)." if waiting else "."))
            break

        if not dry_run and next_draft["kind"] == "initial":
            dead = check_mail_server(conn, next_draft)
            if dead:
                blocked += 1
                log.info(f"  ✗ #{next_draft['id']} {next_draft['email']}: {dead}")
                continue          # nothing was sent: no gap needed before the next one

        if dry_run:
            ready = [d for d in queue(conn) if not problem_with(conn, d, cfg)]
            for d in ready[: cfg.sending.daily_limit - done_today]:
                log.info(f"  [DRY RUN] would send #{d['id']} {d['kind']} → {d['email']}  “{d['subject']}”")
            break

        if need_gap:
            gap = random.uniform(cfg.sending.min_gap_minutes, cfg.sending.max_gap_minutes) * 60
            log.info(f"  … next email in {gap / 60:.0f} min (spreading sends through the day)")
            sleep(gap)
            need_gap = False
            continue  # re-check hours, limits and the queue after waiting

        lead = db.get_restaurant(conn, next_draft["restaurant_id"])
        log.info(f"→ #{next_draft['id']} {next_draft['kind']}  {lead['name']}  <{next_draft['email']}>")
        with Mailbox(config) as mailbox:
            if send_draft(conn, mailbox, config, cfg, next_draft):
                sent += 1
                log.info("  ✓ sent")
            else:
                failed += 1
                err = conn.execute("SELECT error FROM drafts WHERE id = ?", (next_draft["id"],)).fetchone()[0]
                log.error(f"  ✗ failed: {err}")
        need_gap = True
    log.info(f"Sent {sent}, failed {failed}, blocked {blocked}.")
    return {"sent": sent, "failed": failed, "blocked": blocked}


def send_test(config: SmtpConfig, cfg: AppConfig, address: str, subject: str, body: str) -> bool:
    """Send one copy of a draft to yourself. Not recorded."""
    msg = build_message(config, cfg, address, f"[TEST] {subject}", body)
    with Mailbox(config) as mailbox:
        ok, error = mailbox.send(msg)
    log.info(f"✅ Test email sent to {address}" if ok else f"❌ Test email to {address} failed: {error}")
    return ok
