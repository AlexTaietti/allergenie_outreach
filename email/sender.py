#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════╗
║         Restaurant Email Sender                              ║
║  Reads template.html, sends to restaurants in the CSV        ║
║  Status tracked in data/email_status.json                    ║
╚══════════════════════════════════════════════════════════════╝

SETUP:
  1. Create email/template.html with your message body.
  2. Create email/config.txt with your SMTP settings:

       SMTP_HOST=mail.yourdomain.com
       SMTP_PORT=587
       SMTP_SECURITY=tls        # tls (STARTTLS, port 587) or ssl (port 465)
       SMTP_USER=you@yourdomain.com
       SMTP_PASS=yourpassword
       FROM_NAME=Your Name
       FROM_EMAIL=you@yourdomain.com
       SUBJECT=Your subject line here

USAGE:
  python3 email/sender.py --batch 50              # send next 50
  python3 email/sender.py --batch 50 --delay 3    # 3s between sends (default 2)
  python3 email/sender.py --csv other.csv         # different CSV
  python3 email/sender.py --dry-run --batch 10    # preview without sending
  python3 email/sender.py --status                # show counts
  python3 email/sender.py --test-send you@you.com # send yourself a test email
  python3 email/sender.py --batch 50 --filter-email gmail.com  # only gmail addresses
  python3 email/sender.py --list-blocked          # report addresses verify.py marked bad
  python3 email/sender.py --batch 50 --ignore-verification     # don't skip bad addresses

VERIFICATION:
  Addresses that email/verify.py tagged "invalid" or "no_mx" (in
  data/email_verification.json) are skipped. The file is read fresh on
  every run, so verifying after a batch was queued or previewed still
  excludes the bad addresses from the next send.

RESUME:
  Status is written to data/email_status.json (the CSV is never modified).
  Rows already marked 'sent' are always skipped.
  Rows marked 'failed' are retried on the next run.
"""

import csv
import json
import logging
import random
import smtplib
import sys
import time
import uuid
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from pathlib import Path

# ── File paths ────────────────────────────────────────────────────────────────
PROJECT_ROOT   = str(Path(__file__).resolve().parent.parent)
CSV_FILE       = f"{PROJECT_ROOT}/data/foodyas_uk_restaurants.csv"
CONFIG_FILE    = f"{PROJECT_ROOT}/email/config.txt"
BODY_FILE      = f"{PROJECT_ROOT}/email/template.html"   # HTML body — write in HTML
TEXT_FILE      = f"{PROJECT_ROOT}/email/plain.txt"  # optional plain-text fallback (auto-generated if absent)
LOG_FILE       = f"{PROJECT_ROOT}/data/send_emails.log"
STATUS_FILE    = f"{PROJECT_ROOT}/data/email_status.json"  # separate file — never touched by other scripts
VERIFY_FILE    = f"{PROJECT_ROOT}/data/email_verification.json"  # written by email/verify.py
BLOCKED_FILE   = f"{PROJECT_ROOT}/data/blocked_emails.csv"       # written by --list-blocked
BLOCK_STATUSES = {"invalid", "no_mx"}   # verify.py results that stop a send
DEFAULT_DELAY  = 2
DEFAULT_BATCH  = 50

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


# ── Config ────────────────────────────────────────────────────────────────────
def load_config() -> dict:
    p = Path(CONFIG_FILE)
    if not p.exists():
        p.write_text(
            "# SMTP configuration — fill in your details and save\n"
            "# SMTP configuration — fill in your details and save\n"
            "SMTP_HOST=mail.yourdomain.com\n"
            "SMTP_PORT=587\n"
            "SMTP_SECURITY=tls\n"
            "# SMTP_SECURITY options:\n"
            "#   tls  — STARTTLS on port 587 (most common)\n"
            "#   ssl  — SSL/TLS on port 465\n"
            "SMTP_USER=you@yourdomain.com\n"
            "SMTP_PASS=yourpassword\n"
            "FROM_NAME=Your Name\n"
            "FROM_EMAIL=you@yourdomain.com\n"
            "SUBJECT=Your subject line here\n",
            encoding="utf-8",
        )
        log.error(f"Config not found — created template at '{CONFIG_FILE}'. Fill it in and re-run.")
        sys.exit(1)

    config = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            k, _, v = line.partition("=")
            config[k.strip()] = v.strip()

    missing = [k for k in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS",
                            "FROM_EMAIL", "SUBJECT") if not config.get(k)]
    if missing:
        log.error(f"Missing config keys: {', '.join(missing)}")
        sys.exit(1)
    return config


# ── Body ──────────────────────────────────────────────────────────────────────
def load_body() -> tuple[str, str]:
    """
    Returns (html_body, plain_text_body).
    Reads HTML from email.txt. Plain text is read from email_plain.txt if it
    exists, otherwise auto-stripped from the HTML as a basic fallback.
    """
    import re as _re
    p = Path(BODY_FILE)
    if not p.exists():
        p.write_text(
            "<p>Hi,</p>\n\n"
            "<p>I came across your venue and wanted to reach out.</p>\n\n"
            "<p>[Your message here]</p>\n\n"
            "<p>Best regards,<br>[Your name]</p>\n",
            encoding="utf-8",
        )
        log.error(f"Body file not found — created HTML example at '{BODY_FILE}'. Edit it and re-run.")
        sys.exit(1)
    html = p.read_text(encoding="utf-8").strip()
    if not html:
        log.error(f"'{BODY_FILE}' is empty.")
        sys.exit(1)

    # Plain text: use email_plain.txt if it exists, otherwise strip HTML tags
    tp = Path(TEXT_FILE)
    if tp.exists():
        plain = tp.read_text(encoding="utf-8").strip()
    else:
        plain = _re.sub(r"<[^>]+>", "", html)
        plain = _re.sub(r"\n{3,}", "\n\n", plain).strip()

    return html, plain


# ── CSV ───────────────────────────────────────────────────────────────────────
def load_csv(path: str):
    if not Path(path).exists():
        log.error(f"CSV not found: {path}")
        sys.exit(1)
    with open(path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    fields = list(rows[0].keys()) if rows else []
    return rows, fields


def save_csv(path: str, rows: list, fields: list):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


# ── Email status ─────────────────────────────────────────────────────────────

def load_status() -> dict:
    """
    Returns {email_address: "sent"|"failed"} from the dedicated status file.
    Completely separate from the main CSV so other scripts cannot overwrite it.
    """
    if Path(STATUS_FILE).exists():
        with open(STATUS_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_status(status: dict):
    with open(STATUS_FILE, "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2)


# ── Verification results ─────────────────────────────────────────────────────

def load_blocked() -> dict:
    """
    Returns {lowercased_email: {"status": ..., "detail": ...}} for every
    address email/verify.py tagged with a status in BLOCK_STATUSES.
    """
    if not Path(VERIFY_FILE).exists():
        return {}
    with open(VERIFY_FILE, encoding="utf-8") as f:
        results = json.load(f)
    return {
        em.strip().lower(): v
        for em, v in results.items()
        if v.get("status") in BLOCK_STATUSES
    }


def list_blocked(csv_path: str):
    """
    Retroactive check: write every CSV address that verification marked bad
    to BLOCKED_FILE, together with what the sender has already done with it.
    Use it to pull bad addresses out of anything built before verification
    ran (drafts, exported lists, other tools) and to spot sends that will
    bounce.
    """
    rows, _ = load_csv(csv_path)
    status  = load_status()
    blocked = load_blocked()

    if not Path(VERIFY_FILE).exists():
        log.warning(f"No verification results at {VERIFY_FILE} — run email/verify.py first.")
        return

    out, seen = [], set()
    for r in rows:
        em = r.get("email", "").strip()
        if not em or em.lower() in seen or em.lower() not in blocked:
            continue
        seen.add(em.lower())
        v = blocked[em.lower()]
        out.append({
            "email":         em,
            "name":          r.get("name", ""),
            "verify_status": v.get("status", ""),
            "verify_detail": v.get("detail", ""),
            "send_status":   status.get(em, "pending"),
        })

    with open(BLOCKED_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["email", "name", "verify_status",
                                               "verify_detail", "send_status"])
        writer.writeheader()
        writer.writerows(out)

    already_sent = [o for o in out if o["send_status"] == "sent"]
    not_sent     = [o for o in out if o["send_status"] != "sent"]
    log.info("=" * 60)
    log.info(f"  Addresses marked {' / '.join(sorted(BLOCK_STATUSES))}: {len(out)}")
    log.info(f"    Not sent yet (will be skipped) : {len(not_sent)}")
    log.info(f"    Already sent (likely bounced)  : {len(already_sent)}")
    for o in already_sent:
        log.info(f"      {o['email']}  ({o['verify_status']})")
    log.info(f"  Written to: {BLOCKED_FILE}")
    log.info("=" * 60)


# ── SMTP ──────────────────────────────────────────────────────────────────────
def make_smtp(config: dict) -> smtplib.SMTP:
    host     = config["SMTP_HOST"]
    port     = int(config["SMTP_PORT"])
    security = config.get("SMTP_SECURITY", "tls").strip().lower()

    if security not in ("tls", "ssl"):
        log.error(f"SMTP_SECURITY must be 'tls' or 'ssl', got: '{security}'")
        sys.exit(1)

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


def build_message(config: dict, to_email: str,
                  html_body: str, plain_body: str) -> str:
    """
    Build a text/html email.
    Includes Message-ID and Date headers which spam filters check for.
    """
    msg = MIMEText(html_body, "html", "utf-8")
    msg["Subject"]    = config["SUBJECT"]
    msg["From"]       = formataddr((config.get("FROM_NAME", ""), config["FROM_EMAIL"]))
    msg["To"]         = to_email
    msg["Date"]       = formatdate(localtime=True)
    msg["Message-ID"] = f"<{uuid.uuid4()}@{config['FROM_EMAIL'].split('@')[-1]}>"
    msg["List-Unsubscribe"] = "<mailto:alex@allergenie.co.uk?subject=unsubscribe>"
    return msg.as_string()


def send_one(smtp: smtplib.SMTP, config: dict, to_email: str,
             html_body: str, plain_body: str, dry_run: bool) -> tuple[bool, smtplib.SMTP]:
    """Send one email. Returns (success, smtp) — smtp may be a new connection if reconnected."""
    if dry_run:
        log.info(f"  [DRY RUN] → {to_email}")
        return True, smtp

    raw = build_message(config, to_email, html_body, plain_body)
    try:
        smtp.sendmail(config["FROM_EMAIL"], [to_email], raw)
        return True, smtp
    except smtplib.SMTPServerDisconnected:
        log.warning("  SMTP disconnected — reconnecting...")
        try:
            smtp = make_smtp(config)
            raw = build_message(config, to_email, html_body, plain_body)
            smtp.sendmail(config["FROM_EMAIL"], [to_email], raw)
            return True, smtp
        except Exception as exc:
            log.error(f"  Failed after reconnect: {exc}")
            return False, smtp
    except Exception as exc:
        log.error(f"  Failed: {exc}")
        return False, smtp


# ── Status ────────────────────────────────────────────────────────────────────
def show_status(csv_path: str):
    rows, _ = load_csv(csv_path)
    status   = load_status()
    blocked  = load_blocked()
    is_blocked = lambda r: r["email"].strip().lower() in blocked
    has_email = [r for r in rows if r.get("email", "").strip()]
    sent      = [r for r in has_email if status.get(r["email"].strip()) == "sent"]
    failed    = [r for r in has_email if status.get(r["email"].strip()) == "failed"
                 and not is_blocked(r)]
    pending   = [r for r in has_email if r["email"].strip() not in status
                 and not is_blocked(r)]
    skipped   = [r for r in has_email if status.get(r["email"].strip()) != "sent"
                 and is_blocked(r)]
    log.info("=" * 50)
    log.info(f"  Rows with email  : {len(has_email)}")
    log.info(f"  Sent             : {len(sent)}")
    log.info(f"  Failed (retry)   : {len(failed)}")
    log.info(f"  Pending          : {len(pending)}")
    log.info(f"  Skipped (verify) : {len(skipped)}  — invalid / no_mx, see --list-blocked")
    log.info(f"  Status file      : {STATUS_FILE}")
    log.info("=" * 50)


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    args = sys.argv[1:]

    # --status
    if "--status" in args:
        csv_path = CSV_FILE
        if "--csv" in args:
            idx = args.index("--csv")
            if idx + 1 < len(args):
                csv_path = args[idx + 1]
        show_status(csv_path)
        return

    # --list-blocked
    if "--list-blocked" in args:
        csv_path = CSV_FILE
        if "--csv" in args:
            idx = args.index("--csv")
            if idx + 1 < len(args):
                csv_path = args[idx + 1]
        list_blocked(csv_path)
        return

    # --test-send address
    if "--test-send" in args:
        idx = args.index("--test-send")
        if idx + 1 >= len(args):
            log.error("--test-send requires an email address"); sys.exit(1)
        test_addr = args[idx + 1]
        config           = load_config()
        html_body, plain_body = load_body()
        smtp             = make_smtp(config)
        ok, smtp = send_one(smtp, config, test_addr, html_body, plain_body, dry_run=False)
        try:
            smtp.quit()
        except Exception:
            pass
        if ok:
            log.info(f"✅ Test email sent to {test_addr}")
        else:
            log.error(f"❌ Test email failed to {test_addr}")
        return

    # Parse flags
    csv_path = CSV_FILE
    batch    = DEFAULT_BATCH
    delay    = DEFAULT_DELAY
    dry_run  = "--dry-run" in args
    ignore_verification = "--ignore-verification" in args

    if "--csv" in args:
        idx = args.index("--csv")
        if idx + 1 < len(args):
            csv_path = args[idx + 1]
        else:
            log.error("--csv requires a file path"); sys.exit(1)

    if "--batch" in args:
        idx = args.index("--batch")
        try:
            batch = int(args[idx + 1])
        except (IndexError, ValueError):
            log.error("--batch requires an integer"); sys.exit(1)

    if "--delay" in args:
        idx = args.index("--delay")
        try:
            delay = float(args[idx + 1])
        except (IndexError, ValueError):
            log.error("--delay requires a number"); sys.exit(1)

    email_filter = None
    if "--filter-email" in args:
        idx = args.index("--filter-email")
        if idx + 1 < len(args):
            email_filter = args[idx + 1].lower().strip()
        else:
            log.error("--filter-email requires a string"); sys.exit(1)

    csv_path = str(Path(csv_path).resolve())  # always use absolute path
    config           = load_config()
    html_body, plain_body = load_body()
    rows, fields     = load_csv(csv_path)
    status           = load_status()
    blocked          = {} if ignore_verification else load_blocked()

    # Targets: has email, not already successfully sent
    # Failed rows ARE retried (they're included here)
    candidates = [
        (i, r) for i, r in enumerate(rows)
        if r.get("email", "").strip()
        and status.get(r["email"].strip()) != "sent"
        and (email_filter is None or email_filter in r["email"].strip().lower())
    ]
    # Drop addresses verify.py marked invalid / no_mx
    targets = [(i, r) for i, r in candidates
               if r["email"].strip().lower() not in blocked]
    skipped_bad = len(candidates) - len(targets)

    total_remaining = len(targets)
    targets = targets[:batch]
    log.info(f"  Targeting {len(targets)} rows (indices: {[i for i,_ in targets][:10]}{'...' if len(targets)>10 else ''})")
    already_sent = sum(1 for v in status.values() if v == "sent")
    log.info(f"  Already sent (status file): {already_sent}")

    log.info("=" * 60)
    log.info(f"  Restaurant Email Sender{'  [DRY RUN]' if dry_run else ''}")
    log.info(f"  CSV        : {csv_path}  ({len(rows)} rows)")
    log.info(f"  Body (HTML): {BODY_FILE}")
    log.info(f"  Batch      : {len(targets)} emails")
    log.info(f"  Remaining after batch : {max(0, total_remaining - batch)}")
    log.info(f"  Delay      : {delay}s between sends")
    if ignore_verification:
        log.info("  Verify     : IGNORED (--ignore-verification)")
    elif not Path(VERIFY_FILE).exists():
        log.info("  Verify     : no results file — nothing skipped (run email/verify.py)")
    else:
        log.info(f"  Verify     : skipped {skipped_bad} invalid / no_mx address(es)")
    log.info(f"  From       : {config.get('FROM_NAME', '')} <{config['FROM_EMAIL']}>")
    log.info(f"  Subject    : {config['SUBJECT']}")
    if email_filter:
        log.info(f"  Filter     : addresses containing '{email_filter}'")
    log.info("=" * 60)

    if not targets:
        log.info("Nothing to send. Use --status to check progress.")
        return

    smtp = None
    if not dry_run:
        smtp = make_smtp(config)

    sent_count = 0
    failed     = 0

    try:
        for n, (row_idx, row) in enumerate(targets, 1):
            to_email = row["email"].strip()
            name     = row.get("name", to_email)

            log.info(f"[{n}/{len(targets)}] {name}  →  {to_email}")
            ok, smtp = send_one(smtp, config, to_email, html_body, plain_body, dry_run)

            # Record outcome in the status file only — never touch the main CSV
            outcome = "sent" if ok else "failed"
            status[to_email] = outcome
            log.info(f"  Status: {outcome}")

            if ok:
                sent_count += 1
            else:
                failed += 1

            # Checkpoint every 10
            if n % 10 == 0 and not dry_run:
                save_status(status)
                log.info(f"  Checkpoint saved ({sent_count} sent so far)")

            if n < len(targets):
                # Randomize delay to look human: ±50% of base delay
                jitter = delay * random.uniform(0.5, 1.5)
                time.sleep(jitter)

    except KeyboardInterrupt:
        log.warning("\n⚠  Interrupted — saving progress...")

    finally:
        if smtp:
            try:
                smtp.quit()
            except Exception:
                pass
        if not dry_run:
            save_status(status)
        log.info("=" * 60)
        log.info(f"  Sent      : {sent_count}")
        log.info(f"  Failed    : {failed}")
        log.info(f"  Remaining : {max(0, total_remaining - sent_count)}")
        log.info(f"  Status    : {STATUS_FILE}")
        log.info("=" * 60)


if __name__ == "__main__":
    main()