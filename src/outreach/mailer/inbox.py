"""Read the mailbox (IMAP, read-only) for replies, bounces and opt-outs.

  * hard bounce (delivery report with a 5.x.x status) → outcome "bounced", address
    suppressed; soft bounces (4.x.x) are ignored
  * a reply to one of our emails (In-Reply-To/References, or from a contacted address)
    → "replied"; if it asks to stop ("unsubscribe", "remove me", "not interested"…)
    → "unsubscribed" and suppressed immediately
  * out-of-office and other auto-replies are ignored
Messages are fetched with BODY.PEEK, so nothing is marked as read.
"""

from __future__ import annotations

import email
import imaplib
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime

from outreach import db, replacements
from outreach.mailer.config import SmtpConfig

log = logging.getLogger("outreach.inbox")

OPT_OUT = re.compile(r"unsubscribe|remove (me|us|my|our)|take (me|us) off|not interested|no,? thank|"
                     r"(don'?t|do not|stop|please stop) (contact|email|e-mail|messag)|opt(ed)? out|"
                     r"not relevant|stop sending", re.I)
AUTO_SUBJECT = re.compile(r"^(automatic reply|auto(matic)?[- ]?reply|out of (the )?office|away from|"
                          r"on holiday|annual leave|thank you for (your|contacting))", re.I)
META_LAST_UID = "inbox_last_uid"


def _text_part(msg: Message) -> str:
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_type() == "text/plain" and not part.get_filename():
            payload = part.get_payload(decode=True) or b""
            return payload.decode(part.get_content_charset() or "utf-8", "replace")
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_type() == "text/html":
            payload = part.get_payload(decode=True) or b""
            return re.sub(r"<[^>]+>", " ", payload.decode(part.get_content_charset() or "utf-8", "replace"))
    return ""


def new_text(body: str) -> str:
    """The reply's own words, without the quoted email below it."""
    out = []
    for line in body.splitlines():
        if line.startswith(">") or re.match(r"^\s*On .+wrote:\s*$", line) or re.match(r"^-{2,}\s*Original", line) \
                or re.match(r"^From: ", line):
            break
        out.append(line)
    return "\n".join(out)


def _bounce(msg: Message) -> tuple[str, bool] | None:
    """(recipient, hard) if this is a delivery failure report."""
    sender = parseaddr(msg.get("From", ""))[1].lower()
    is_report = msg.get_content_type() == "multipart/report" or "mailer-daemon" in sender or "postmaster" in sender
    if not is_report:
        return None
    recipient, status = "", ""
    for part in msg.walk():
        if part.get_content_type() == "message/delivery-status":
            for block in part.get_payload():
                recipient = recipient or (block.get("Final-Recipient") or block.get("Original-Recipient") or "")
                status = status or (block.get("Status") or "")
    raw = msg.as_string()
    if not recipient:
        m = re.search(r"(?:Final-Recipient|Original-Recipient):\s*rfc822;\s*(\S+)", raw, re.I) or \
            re.search(r"<([^<>@\s]+@[^<>\s]+)>[^\n]*(?:\n[^\n]*)?(?:5\.\d\.\d|550|user unknown|does not exist)", raw, re.I)
        recipient = m.group(1) if m else ""
    if not status:
        m = re.search(r"\b([245]\.\d{1,3}\.\d{1,3})\b", raw)
        status = m.group(1) if m else ("5.0.0" if re.search(r"\b55\d\b|permanent", raw, re.I) else "")
    recipient = recipient.split(";")[-1].strip().strip("<>").lower()
    return (recipient, status.startswith("5")) if recipient else None


def classify(msg: Message, message_ids: dict[str, str], contacted: set[str]) -> tuple[str, str]:
    """('bounced'|'unsubscribed'|'replied'|'soft_bounce'|'auto_reply'|'', address)."""
    bounce = _bounce(msg)
    if bounce:
        recipient, hard = bounce
        if not recipient:
            m = next((message_ids[mid] for mid in re.findall(r"<[^<>\s]+>", msg.as_string()) if mid in message_ids), "")
            recipient = m
        return ("bounced" if hard else "soft_bounce"), recipient
    refs = set(re.findall(r"<[^<>\s]+>", f"{msg.get('In-Reply-To', '')} {msg.get('References', '')}"))
    address = next((message_ids[r] for r in refs if r in message_ids), "")
    sender = parseaddr(msg.get("From", ""))[1].lower()
    if not address and sender in contacted:
        address = sender
    if not address:
        return "", ""
    if (msg.get("Auto-Submitted", "no").lower() != "no" or msg.get("X-Autoreply") or msg.get("X-Autorespond")
            or AUTO_SUBJECT.search(msg.get("Subject", "").removeprefix("Re: ").removeprefix("RE: "))):
        return "auto_reply", address
    if OPT_OUT.search(new_text(_text_part(msg))) or OPT_OUT.search(msg.get("Subject", "")):
        return "unsubscribed", address
    return "replied", address


def _received_at(msg: Message) -> str:
    """The message's Date header as UTC 'YYYY-MM-DD HH:MM:SS' ('' if missing or unreadable)."""
    try:
        sent = parsedate_to_datetime(msg.get("Date", ""))
    except (TypeError, ValueError):
        return ""
    if sent is None:
        return ""
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    return sent.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def process(conn: sqlite3.Connection, messages: list[Message]) -> dict:
    message_ids = {mid: e for mid, e in conn.execute(
        "SELECT message_id, email FROM drafts WHERE message_id != ''")}
    contacted = {e for (e,) in conn.execute(db.SENT_EMAILS_SQL)}
    ours = contacted | set(message_ids.values())
    counts: dict[str, int] = {}
    with db.transaction(conn):
        for msg in messages:
            kind, address = classify(msg, message_ids, contacted)
            if kind == "bounced" and address not in ours:
                kind = "bounce_other"   # a bounce for mail this app never sent: not our business
            if kind in ("replied", "unsubscribed") and address:
                # Their own words, so the reply can be answered from the Replies page.
                db.record_reply(conn, address, kind, msg.get("Subject", ""), new_text(_text_part(msg)),
                                msg.get("Message-ID", "").strip(), _received_at(msg))
            if kind in ("replied", "unsubscribed", "bounced") and address:
                current = conn.execute("SELECT outcome FROM email_sends WHERE email = ?", (address,)).fetchone()
                # An opt-out or bounce always wins over an earlier "replied".
                if not current or current["outcome"] in ("", "replied"):
                    db.record_outcome(conn, address, kind)
                    log.info(f"  {kind:12s} {address}")
                    if kind == "bounced":
                        changes = replacements.replace_address(conn, address, "bounced")
                        replacements.log_changes(changes)
                        if changes:
                            counts["address_changed"] = counts.get("address_changed", 0) + len(changes)
            if kind:
                counts[kind] = counts.get(kind, 0) + 1
    return counts


def run(conn: sqlite3.Connection, config: SmtpConfig, *, days: int = 30) -> dict:
    imap_cfg = config.imap
    if not imap_cfg["host"]:
        raise SystemExit("Set IMAP_HOST (and optionally IMAP_USER/IMAP_PASS) in config/smtp.txt.")
    log.info(f"Checking {imap_cfg['user']}@{imap_cfg['host']} / {imap_cfg['folder']} …")
    imap = imaplib.IMAP4_SSL(imap_cfg["host"], imap_cfg["port"])
    try:
        imap.login(imap_cfg["user"], imap_cfg["password"])
        imap.select(imap_cfg["folder"], readonly=True)
        last_uid = int(db.get_meta(conn, META_LAST_UID, "0") or 0)
        if last_uid:
            _, data = imap.uid("SEARCH", None, f"UID {last_uid + 1}:*")
        else:
            since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
            _, data = imap.uid("SEARCH", None, f"SINCE {since}")
        uids = [int(u) for u in (data[0] or b"").split() if int(u) > last_uid]
        messages = []
        for uid in uids:
            _, parts = imap.uid("FETCH", str(uid), "(BODY.PEEK[])")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
            if raw:
                messages.append(email.message_from_bytes(raw))
        counts = process(conn, messages)
        if uids:
            with db.transaction(conn):
                db.set_meta(conn, META_LAST_UID, str(max(uids)))
        log.info(f"Read {len(messages)} new messages: " + (", ".join(f"{k} {v}" for k, v in counts.items()) or "nothing relevant"))
        return counts
    finally:
        try:
            imap.logout()
        except Exception:
            pass


