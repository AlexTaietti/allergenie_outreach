#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════╗
║         Email Verifier                                       ║
║  Checks emails via MX lookup + SMTP handshake before sending ║
║  Input:   data/foodyas_uk_restaurants.csv  (or --csv path)   ║
║  Output:  data/email_verification.json                       ║
║  Log:     data/email_verify.log                              ║
╚══════════════════════════════════════════════════════════════╝

HOW IT WORKS:
  For each email in the CSV:
    1. Look up MX records for the domain — no MX means dead domain
    2. Open an SMTP connection to the mail server
    3. Send EHLO, MAIL FROM, RCPT TO — if the server rejects the
       recipient the address is bad
    4. Tag the result: "valid", "invalid", "catch_all", or "error"

  This does NOT send any email — it just checks if the mailbox exists.

  Catch-all detection: if the server accepts a random gibberish address
  at the same domain, it accepts everything and we can't tell if the
  real address works. These are tagged "catch_all".

USAGE:
  python3 email/verify.py                         # verify all
  python3 email/verify.py --limit 100             # first 100
  python3 email/verify.py --retry-errors          # re-check previous errors
  python3 email/verify.py --status                # show counts
  python3 email/verify.py --csv other.csv

RESUME:
  Results are saved in data/email_verification.json.
  Re-running skips already-verified addresses.
"""

import csv
import dns.resolver
import json
import logging
import random
import smtplib
import socket
import string
import sys
import time
from pathlib import Path

# ── Configuration ─────────────────────────────────────────────────────────────
PROJECT_ROOT    = str(Path(__file__).resolve().parent.parent)
CSV_FILE        = f"{PROJECT_ROOT}/data/foodyas_uk_restaurants.csv"
VERIFY_FILE     = f"{PROJECT_ROOT}/data/email_verification.json"
LOG_FILE        = f"{PROJECT_ROOT}/data/email_verify.log"
SMTP_TIMEOUT    = 10
HELO_DOMAIN     = "verify.local"   # domain we announce in EHLO
DEFAULT_DELAY   = 1.0

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)
log = logging.getLogger(__name__)


# ── MX lookup ────────────────────────────────────────────────────────────────

_mx_cache: dict[str, list[str]] = {}


def get_mx_hosts(domain: str) -> list[str]:
    """Return MX hosts for a domain, sorted by priority. Cached."""
    if domain in _mx_cache:
        return _mx_cache[domain]
    try:
        answers = dns.resolver.resolve(domain, "MX")
        hosts = sorted(answers, key=lambda r: r.preference)
        result = [str(r.exchange).rstrip(".") for r in hosts]
    except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN,
            dns.resolver.NoNameservers, dns.exception.Timeout):
        result = []
    _mx_cache[domain] = result
    return result


# ── SMTP verification ───────────────────────────────────────────────────────

def verify_email(email: str) -> tuple[str, str]:
    """
    Verify a single email address via SMTP handshake.
    Returns (status, detail) where status is one of:
      "valid"     — server accepted RCPT TO
      "invalid"   — server rejected RCPT TO (mailbox doesn't exist)
      "catch_all" — server accepts everything (can't confirm)
      "no_mx"     — domain has no MX records
      "error"     — connection/timeout/other failure
    """
    domain = email.split("@", 1)[1]
    mx_hosts = get_mx_hosts(domain)
    if not mx_hosts:
        return "no_mx", f"No MX records for {domain}"

    for mx in mx_hosts[:2]:  # try top 2 MX servers
        try:
            smtp = smtplib.SMTP(timeout=SMTP_TIMEOUT)
            smtp.connect(mx, 25)
            smtp.ehlo(HELO_DOMAIN)

            # Some servers require a plausible sender. If they refuse ours,
            # a RCPT rejection says nothing about the mailbox — don't call
            # the address invalid (sender.py would then never email it).
            mail_code, mail_msg = smtp.mail(f"verify@{HELO_DOMAIN}")
            if mail_code != 250:
                smtp.quit()
                return "error", (f"Sender refused by {mx} {mail_code}: "
                                 f"{mail_msg.decode(errors='replace')}")
            code, msg = smtp.rcpt(email)
            msg = msg.decode(errors="replace")

            # Check for catch-all: try a random address
            gibberish = ''.join(random.choices(string.ascii_lowercase, k=12))
            fake_addr = f"{gibberish}@{domain}"
            fake_code, _ = smtp.rcpt(fake_addr)

            smtp.quit()

            if code == 250:
                if fake_code == 250:
                    return "catch_all", f"Server accepts all addresses ({mx})"
                return "valid", f"Accepted by {mx}"
            elif 400 <= code < 500:
                return "error", f"Temporary rejection {code}: {msg}"
            else:
                return "invalid", f"Rejected {code}: {msg}"

        except smtplib.SMTPServerDisconnected:
            return "error", f"Server {mx} disconnected"
        except (socket.timeout, socket.gaierror, ConnectionRefusedError, OSError) as exc:
            continue  # try next MX
        except Exception as exc:
            return "error", f"{type(exc).__name__}: {exc}"

    return "error", f"Could not connect to any MX for {domain}"


# ── Persistence ──────────────────────────────────────────────────────────────

def load_results() -> dict:
    if Path(VERIFY_FILE).exists():
        with open(VERIFY_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_results(results: dict):
    with open(VERIFY_FILE, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)


# ── CSV ──────────────────────────────────────────────────────────────────────

def load_csv(path: str):
    with open(path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    return rows


# ── Status ───────────────────────────────────────────────────────────────────

def show_status():
    results = load_results()
    if not results:
        log.info("No verification results yet.")
        return
    counts = {}
    for v in results.values():
        s = v["status"]
        counts[s] = counts.get(s, 0) + 1
    log.info("=" * 50)
    log.info(f"  Verified emails: {len(results)}")
    for s in ("valid", "invalid", "catch_all", "no_mx", "error"):
        if s in counts:
            log.info(f"    {s:10s} : {counts[s]}")
    log.info(f"  Results file: {VERIFY_FILE}")
    log.info("=" * 50)


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    args = sys.argv[1:]

    if "--status" in args:
        show_status()
        return

    csv_path     = CSV_FILE
    limit        = None
    retry_errors = "--retry-errors" in args

    if "--csv" in args:
        idx = args.index("--csv")
        csv_path = args[idx + 1] if idx + 1 < len(args) else csv_path

    if "--limit" in args:
        idx = args.index("--limit")
        try:
            limit = int(args[idx + 1])
        except (IndexError, ValueError):
            log.error("--limit requires an integer"); sys.exit(1)

    if not Path(csv_path).exists():
        log.error(f"CSV not found: {csv_path}"); sys.exit(1)

    rows    = load_csv(csv_path)
    results = load_results()   # keep earlier results; --retry-errors only re-checks errors

    # Collect unique emails to verify
    skip_statuses = {"valid", "invalid", "catch_all", "no_mx"}
    if not retry_errors:
        skip_statuses.add("error")

    emails = []
    seen = set()
    for r in rows:
        em = r.get("email", "").strip()
        if em and em not in seen:
            seen.add(em)
            existing = results.get(em, {}).get("status")
            if existing not in skip_statuses:
                emails.append(em)

    if limit:
        emails = emails[:limit]

    log.info("=" * 60)
    log.info("  Email Verifier")
    log.info(f"  CSV       : {csv_path}")
    log.info(f"  To verify : {len(emails)} addresses")
    log.info(f"  Already   : {len(results)} in results file")
    log.info("=" * 60)

    if not emails:
        log.info("Nothing to verify.")
        return

    valid = 0
    invalid = 0
    checked = 0

    try:
        for i, em in enumerate(emails, 1):
            log.info(f"[{i}/{len(emails)}] {em}")

            status, detail = verify_email(em)
            results[em] = {"status": status, "detail": detail}
            checked += 1

            if status == "valid":
                valid += 1
                log.info(f"  ✓ {detail}")
            elif status == "invalid":
                invalid += 1
                log.info(f"  ✗ {detail}")
            elif status == "catch_all":
                log.info(f"  ~ {detail}")
            elif status == "no_mx":
                invalid += 1
                log.info(f"  ✗ {detail}")
            else:
                log.info(f"  ? {detail}")

            # Checkpoint every 25
            if checked % 25 == 0:
                save_results(results)
                log.info(f"  Checkpoint: {valid} valid, {invalid} invalid")

            # Small delay to avoid hammering mail servers
            if i < len(emails):
                time.sleep(DEFAULT_DELAY + random.uniform(0, 0.5))

    except KeyboardInterrupt:
        log.warning("\n⚠  Interrupted — saving progress...")

    finally:
        save_results(results)
        log.info("=" * 60)
        log.info(f"  Checked : {checked}")
        log.info(f"  Valid   : {valid}")
        log.info(f"  Invalid : {invalid}")
        log.info(f"  Results : {VERIFY_FILE}")
        log.info("=" * 60)


if __name__ == "__main__":
    main()
