"""Check addresses via MX lookup + SMTP RCPT TO handshake. Sends no email.

Each address is tagged:
  valid      server accepted RCPT TO
  invalid    server rejected it (mailbox doesn't exist)
  catch_all  server also accepts a random address, so we can't tell
  no_mx      domain has no MX records
  error      connection/timeout/temporary failure (retry with --retry-errors)

`invalid` and `no_mx` addresses are dead: they're never drafted, approved or
sent to, and each lead using one is switched to another address found for it
(see replacements.py). `catch_all` and `error` addresses can still be used, with
a warning in the review queue.

The check uses the empty sender (`MAIL FROM:<>`, the one bounce messages use,
which servers must accept), so no domain of ours is involved and servers that
check the sender's domain can't reject a made-up one. It introduces itself with a
fixed name (HELO_NAME), never this machine's hostname or address. If a server
hangs up, the result says at which step, so the cause can be told apart.

Outbound port 25 is blocked on many home ISPs, which makes everything come
back as `error`. Run from a server if that happens.
"""

from __future__ import annotations

import logging
import random
import smtplib
import socket
import sqlite3
import string
import time

from outreach import db, replacements

log = logging.getLogger("outreach.verify")

SMTP_TIMEOUT = 10
HELO_NAME = "verify.local"   # fixed on purpose: doesn't reveal this machine
NULL_SENDER = ""             # smtplib sends it as MAIL FROM:<>
DEFAULT_DELAY = 1.0
STATUSES = ("valid", "invalid", "catch_all", "no_mx", "error")

_mx_cache: dict[str, tuple[str, list[str], str]] = {}


def mail_hosts(domain: str) -> tuple[str, list[str], str]:
    """(status, hosts, detail) for where a domain's mail goes. A DNS-only lookup: it
    never connects to the mail server, so it's safe from any network.

      ok       MX hosts by priority, or the domain itself when it has no MX but an
               address record (mail still goes there, RFC 5321 "implicit MX")
      dead     the domain doesn't exist, has neither MX nor address, or publishes a
               "null MX" (RFC 7505: it accepts no mail)
      unknown  the lookup failed (timeout, no answer from its name servers): says
               nothing about the address, so it's never treated as dead
    """
    import dns.exception
    import dns.resolver

    if domain in _mx_cache:
        return _mx_cache[domain]
    try:
        try:
            answers = dns.resolver.resolve(domain, "MX")
            hosts = [str(r.exchange).rstrip(".") for r in sorted(answers, key=lambda r: r.preference)]
            if hosts in ([], [""]):
                result = ("dead", [], f"{domain} accepts no mail (null MX)")
            else:
                result = ("ok", [h for h in hosts if h], "")
        except dns.resolver.NoAnswer:
            for rtype in ("A", "AAAA"):
                try:
                    dns.resolver.resolve(domain, rtype)
                    result = ("ok", [domain], "")
                    break
                except dns.resolver.NoAnswer:
                    continue
            else:
                result = ("dead", [], f"No mail server for {domain} (no MX or address record)")
    except dns.resolver.NXDOMAIN:
        result = ("dead", [], f"{domain} doesn't exist")
    except (dns.resolver.NoNameservers, dns.exception.Timeout, dns.exception.DNSException) as exc:
        return ("unknown", [], f"DNS lookup for {domain} failed ({type(exc).__name__})")   # not cached
    _mx_cache[domain] = result
    return result


def _verdict(mx: str, code: int, msg: str, fake_code: int | None) -> tuple[str, str]:
    """Read the RCPT TO answers. fake_code None = the catch-all check didn't happen."""
    if code == 250:
        if fake_code is None:
            return "catch_all", f"Accepted by {mx}; it hung up before the catch-all check"
        if fake_code == 250:
            return "catch_all", f"Server accepts all addresses ({mx})"
        return "valid", f"Accepted by {mx}"
    if 400 <= code < 500:
        return "error", f"Temporary rejection {code}: {msg}"
    return "invalid", f"Rejected {code}: {msg}"


def verify_email(email: str) -> tuple[str, str]:
    """Return (status, detail) for one address."""
    domain = email.split("@", 1)[1]
    found, mx_hosts, why = mail_hosts(domain)
    if found == "dead":
        return "no_mx", why
    if found == "unknown":
        return "error", why

    for mx in mx_hosts[:2]:  # top 2 MX servers
        step, code, msg = "connect", None, ""
        smtp = smtplib.SMTP(timeout=SMTP_TIMEOUT)
        try:
            smtp.connect(mx, 25)
            step = "EHLO"
            smtp.ehlo(HELO_NAME)
            step = "MAIL FROM"
            mail_code, mail_msg = smtp.mail(NULL_SENDER)
            if mail_code != 250:
                # The server refused our sender, so RCPT TO answers would say nothing
                # about the mailbox (and could wrongly read as "invalid").
                return "error", f"{mx} refused MAIL FROM {mail_code}: {mail_msg.decode(errors='replace')}"
            step = "RCPT TO"
            code, raw = smtp.rcpt(email)
            msg = raw.decode(errors="replace")
            step = "catch-all check"
            fake = "".join(random.choices(string.ascii_lowercase, k=12)) + f"@{domain}"
            fake_code, _ = smtp.rcpt(fake)
            return _verdict(mx, code, msg, fake_code)
        except smtplib.SMTPServerDisconnected as exc:
            if code is not None and not 400 <= code < 500:
                return _verdict(mx, code, msg, None)   # it answered for the address, then hung up
            return "error", f"{mx} disconnected at {step}: {exc}"
        except smtplib.SMTPResponseException as exc:   # e.g. a 554 greeting: our IP is refused
            reply = exc.smtp_error.decode(errors="replace") if isinstance(exc.smtp_error, bytes) else exc.smtp_error
            return "error", f"{mx} refused at {step} {exc.smtp_code}: {reply}"
        except (socket.timeout, socket.gaierror, ConnectionRefusedError, OSError) as exc:
            if step != "connect":
                return "error", f"{mx} {type(exc).__name__} at {step}: {exc}"
            continue  # couldn't connect: try the next MX
        except Exception as exc:
            return "error", f"{type(exc).__name__} at {step}: {exc}"
        finally:
            try:
                smtp.quit()
            except Exception:  # noqa: BLE001 — already gone; nothing to tidy up
                smtp.close()
    return "error", f"Could not connect to any MX for {domain}"


def select_targets(conn: sqlite3.Connection, retry_errors: bool = False,
                   limit: int | None = None) -> list[str]:
    done = ("SELECT email FROM email_verifications WHERE status != 'error'" if retry_errors
            else "SELECT email FROM email_verifications")
    sql = (f"SELECT email FROM restaurants WHERE email != '' AND email NOT IN ({done}) "
           "GROUP BY email ORDER BY MIN(id)")
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [r[0] for r in conn.execute(sql)]


def status_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {r[0]: r[1] for r in conn.execute(
        "SELECT status, COUNT(*) FROM email_verifications GROUP BY status")}


def run(conn: sqlite3.Connection, *, limit: int | None = None, retry_errors: bool = False) -> dict:
    replacements.recheck_no_mx(conn)   # clear wrong "no mail server" results first (DNS only)
    emails = select_targets(conn, retry_errors=retry_errors, limit=limit)
    log.info("=" * 60)
    log.info("  Email Verifier")
    log.info(f"  To verify : {len(emails)} addresses")
    log.info(f"  Already   : {sum(status_counts(conn).values())} verified")
    log.info("=" * 60)
    if not emails:
        log.info("Nothing to verify.")
        return {}

    counts: dict[str, int] = {}
    marks = {"valid": "✓", "invalid": "✗", "no_mx": "✗", "catch_all": "~", "error": "?"}
    try:
        for i, em in enumerate(emails, 1):
            log.info(f"[{i}/{len(emails)}] {em}")
            status, detail = verify_email(em)
            with db.transaction(conn):
                db.record_verification(conn, em, status, detail)
                changes = replacements.replace_address(conn, em, status) if status in db.DEAD_STATUSES else []
            counts[status] = counts.get(status, 0) + 1
            log.info(f"  {marks[status]} {detail}")
            replacements.log_changes(changes)
            for c in changes:  # check the replacement in this run too
                if c["new"] and c["new"] not in emails and not db.verification_status(conn, c["new"]):
                    emails.append(c["new"])
            if i < len(emails):
                time.sleep(DEFAULT_DELAY + random.uniform(0, 0.5))
    except KeyboardInterrupt:
        log.warning("\n⚠  Interrupted — results so far are saved.")

    log.info("=" * 60)
    for s in STATUSES:
        if s in counts:
            log.info(f"  {s:10s}: {counts[s]}")
    log.info("=" * 60)
    return counts

