"""`outreach` command line. Run `outreach --help` or `outreach <command> --help`."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
from pathlib import Path

from outreach import db
from outreach.settings import get_settings, setup_logging

log = logging.getLogger("outreach")


def _positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def _no_rescore(s: argparse.ArgumentParser) -> None:
    s.add_argument("--no-rescore", action="store_true",
                   help="don't re-score the leads at the end (run `outreach qualify` yourself later)")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="outreach",
        description="Allergenie outreach pipeline: Foodyas listings → emails → outreach.",
    )
    p.add_argument("--db", help="database path (default: data/outreach.db, or $OUTREACH_DB)")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    sub.add_parser("init", help="create the database if it doesn't exist")
    sub.add_parser("status", help="pipeline overview: counts at every stage")

    s = sub.add_parser("import-legacy", help="import the old CSV + JSON files into the database")
    s.add_argument("--data-dir", type=Path, help="folder holding the old files (default: data/)")
    s.add_argument("--csv", type=Path, help="restaurants CSV (default: data/foodyas_uk_restaurants.csv[.bak])")
    s.add_argument("--overwrite", action="store_true",
                   help="let CSV values replace values already in the database")

    # ── scrape ────────────────────────────────────────────────────────────────
    scrape = sub.add_parser("scrape", help="collect listings and contact details")
    ssub = scrape.add_subparsers(dest="source", required=True, metavar="SOURCE")

    s = ssub.add_parser("foodyas", help="Foodyas.com listings and detail pages")
    s.add_argument("--phase", choices=["all", "discover", "details"], default="all",
                   help="discover = find cities/listings, details = scrape detail pages (default: both)")
    s.add_argument("--city", help="only this city (name as on foodyas.com, case-insensitive)")
    s.add_argument("--limit", type=_positive_int, help="stop after N detail pages")
    s.add_argument("--refresh", action="store_true",
                   help="re-walk the city index and listing pages to find new restaurants")
    s.add_argument("--demo", metavar="URL", help="scrape one restaurant page and print it; stores nothing")
    _no_rescore(s)

    s = ssub.add_parser("websites", help="find emails (and fit signals) on restaurants' own websites")
    s.add_argument("--limit", type=_positive_int, help="stop after N websites")
    s.add_argument("--extra-pages", type=int, default=3,
                   help="contact/about pages to visit besides the homepage (default 3)")
    s.add_argument("--delay", type=float, default=0.5, help="seconds between requests to one site (default 0.5)")
    s.add_argument("--workers", type=_positive_int, default=8, help="sites crawled in parallel (default 8)")
    s.add_argument("--city", help="only restaurants in this city")
    s.add_argument("--retry-failed", action="store_true", help="re-crawl sites that found nothing before")
    s.add_argument("--all", action="store_true", dest="include_with_email",
                   help="also crawl leads that already have an email (to read website fit signals)")
    s.add_argument("--fill-phones", action="store_true",
                   help="target rows with a website but no phone (instead of no email)")
    s.add_argument("--check-forms", action="store_true",
                   help="instead: re-crawl tier A/B sites not yet checked for a contact form (with or without email)")
    s.add_argument("--test", action="store_true", help="dry run: print results, store nothing")
    _no_rescore(s)

    s = ssub.add_parser("facebook", help="emails from Facebook About pages (needs Playwright)")
    s.add_argument("--delay", type=float, default=10.0, help="seconds between pages, ±30%% (default 10)")
    s.add_argument("--limit", type=_positive_int, default=40,
                   help="pages this run (default 40: logged out, the login wall comes after ~45–50)")
    s.add_argument("--city", help="only restaurants in this city")
    s.add_argument("--retry-failed", action="store_true", help="re-visit pages that had no email")
    s.add_argument("--activity", action="store_true",
                   help="instead: record the latest post date for A/B leads with an email, before emailing them")
    s.add_argument("--use-chrome", action="store_true",
                   help="use your installed Chrome + logged-in profile (KILLS running Chrome first; "
                        "risks that account being flagged)")
    _no_rescore(s)

    # ── qualify / draft ───────────────────────────────────────────────────────
    sub.add_parser("qualify", help="clean emails, disqualify, score and flag every lead (re-run any time)")

    s = sub.add_parser("draft", help="write tailored emails into the review queue (sends nothing)")
    s.add_argument("--limit", type=_positive_int, default=20, help="drafts to write (default 20)")
    s.add_argument("--min-tier", choices=["A", "B", "C"], default="B", help="lowest fit tier (default B)")
    s.add_argument("--city", help="only restaurants in this city")
    s.add_argument("--forms", action="store_true",
                   help="contact-form messages for good leads whose website had no email")
    s.add_argument("--with-email", action="store_true",
                   help="with --forms: leads that have an email (not yet emailed) whose site has a contact form")
    s.add_argument("--followups", action="store_true",
                   help="the single follow-up for emails sent 4+ days ago with no reply")

    # ── email ─────────────────────────────────────────────────────────────────
    s = sub.add_parser("verify", help="check addresses with MX + SMTP handshake (sends nothing)")
    s.add_argument("--limit", type=_positive_int, help="verify at most N addresses")
    s.add_argument("--retry-errors", action="store_true", help="re-check addresses that errored")
    s.add_argument("--status", action="store_true", help="print counts and exit")
    _no_rescore(s)

    s = sub.add_parser("fill-form", help="open a contact-form message's form in a browser and fill it in "
                                         "(you click Send)")
    s.add_argument("draft", type=_positive_int, help="the contact-form draft's number")
    s.add_argument("--wait-minutes", type=float, default=30, help="keep the window open this long (default 30)")

    s = sub.add_parser("companies-house",
                       help="look up tier A/B leads on Companies House: company type (PECR), status, directors")
    s.add_argument("--limit", type=int, default=100, help="leads this run (default 100)")
    s.add_argument("--city", help="only restaurants in this city")
    s.add_argument("--recheck", action="store_true", help="look up leads checked before too")
    _no_rescore(s)

    s = sub.add_parser("replace-dead-emails",
                       help="swap invalid / no-MX / bounced addresses for another one found for the lead")
    s.add_argument("--dry-run", action="store_true", help="show what would change; change nothing")
    _no_rescore(s)

    s = sub.add_parser("send", help="send APPROVED drafts, spread through working hours, within the daily limit")
    s.add_argument("--max", type=_positive_int, dest="max_sends", help="stop after N emails this run")
    s.add_argument("--dry-run", action="store_true", help="show what would be sent now; send nothing")
    s.add_argument("--ignore-hours", action="store_true", help="send outside working hours (not recommended)")

    s = sub.add_parser("send-test", help="send a draft to yourself (not recorded)")
    s.add_argument("address")
    s.add_argument("--draft", type=int, help="draft id (default: the newest draft)")

    s = sub.add_parser("clear-imported-sends",
                       help="forget the undated 'sent' records imported from the old scripts (keeps this app's sends)")
    s.add_argument("--dry-run", action="store_true", help="show what would be cleared")

    s = sub.add_parser("inbox", help="read the mailbox for replies, bounces and opt-outs (IMAP, read-only)")
    s.add_argument("--days", type=_positive_int, default=30, help="how far back on the first run (default 30)")
    _no_rescore(s)

    # ── export ────────────────────────────────────────────────────────────────
    export = sub.add_parser("export", help="export data")
    esub = export.add_subparsers(dest="what", required=True, metavar="WHAT")
    s = esub.add_parser("csv", help="restaurants as CSV")
    s.add_argument("--out", type=Path, default=Path("data/restaurants_export.csv"))
    s.add_argument("--include-stubs", action="store_true", help="include listings not yet scraped")
    s = esub.add_parser("emails", help="unique email addresses, one per line")
    s.add_argument("--out", type=Path, default=Path("data/emails.txt"))
    s.add_argument("--filter-email", help="only addresses containing this text")

    # ── web ───────────────────────────────────────────────────────────────────
    s = sub.add_parser("web", help="start the web interface")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=5000)
    s.add_argument("--debug", action="store_true")

    return p


def _log_name(args: argparse.Namespace) -> str:
    if args.command == "scrape":
        return f"scrape_{args.source}"
    return args.command.replace("-", "_")


def main(argv: list[str] | None = None) -> int:
    # A process started in the background (nohup, `&`, a service) can inherit
    # "ignore SIGINT", which would make Stop in the web UI do nothing.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    args = build_parser().parse_args(argv)
    settings = get_settings(args.db)
    setup_logging(settings, _log_name(args), verbose=args.verbose)
    conn = db.connect(settings.db_path)
    before = conn.total_changes
    try:
        try:
            code = dispatch(args, settings, conn) or 0
        except SystemExit:          # e.g. Facebook rate limiting: what was saved still counts
            rescore_if_changed(args, settings, conn, before)
            raise
        rescore_if_changed(args, settings, conn, before)
        return code
    except KeyboardInterrupt:
        log.warning("Interrupted.")
        return 130
    finally:
        conn.close()


# Commands that change addresses, findings, post dates or contact history: scores and
# review flags are re-derived afterwards when they changed anything (unless --no-rescore).
RESCORE_AFTER = ("scrape", "verify", "replace-dead-emails", "inbox", "companies-house")


def rescore_if_changed(args, settings, conn, changes_before: int) -> None:
    if args.command not in RESCORE_AFTER or getattr(args, "dry_run", False) or getattr(args, "demo", None):
        return
    if conn.total_changes == changes_before:
        return
    if getattr(args, "no_rescore", False):
        log.info("Not re-scoring (--no-rescore): run Qualify & score to bring scores and review flags up to date.")
        return
    from outreach import appconfig, qualify
    log.info("Re-scoring leads so scores, states and review flags match what changed…")
    qualify.run(conn, appconfig.load(settings.app_config_path))


def dispatch(args, settings, conn) -> int | None:
    from outreach import appconfig
    cmd = args.command
    cfg = appconfig.load(settings.app_config_path)

    if cmd == "init":
        log.info(f"Database ready at {settings.db_path}")

    elif cmd == "status":
        print_status(conn, cfg)

    elif cmd == "import-legacy":
        from outreach.importer import import_legacy
        import_legacy(conn, args.data_dir or settings.data_dir, csv_path=args.csv,
                      overwrite=args.overwrite)
        print_status(conn, cfg)

    elif cmd == "scrape":
        if args.source == "foodyas":
            from outreach.scrapers import foodyas
            if args.demo:
                foodyas.demo(args.demo)
            else:
                foodyas.run(conn, phase=args.phase, city=args.city, limit=args.limit,
                            refresh=args.refresh)
        elif args.source == "websites":
            from outreach.scrapers import website
            website.run(conn, limit=args.limit, extra_pages=args.extra_pages, delay=args.delay,
                        city=args.city, retry_failed=args.retry_failed, test=args.test,
                        fill_phones=args.fill_phones, workers=args.workers,
                        competitor_markers=cfg.qualify.competitor_markers,
                        include_with_email=args.include_with_email, check_forms=args.check_forms)
        elif args.source == "facebook":
            from outreach.scrapers import facebook
            if args.activity:
                facebook.run_activity(conn, delay=args.delay, limit=args.limit, city=args.city,
                                      use_chrome=args.use_chrome)
            else:
                facebook.run(conn, delay=args.delay, limit=args.limit, city=args.city,
                             retry_failed=args.retry_failed, use_chrome=args.use_chrome)

    elif cmd == "verify":
        from outreach.mailer import verify
        if args.status:
            for status, n in sorted(verify.status_counts(conn).items()):
                print(f"  {status:10s} {n}")
        else:
            verify.run(conn, limit=args.limit, retry_errors=args.retry_errors)

    elif cmd == "fill-form":
        from outreach import formfill
        formfill.run(conn, cfg, args.draft, profile_dir=settings.data_dir / "form-browser",
                     wait_minutes=args.wait_minutes)

    elif cmd == "companies-house":
        from outreach import companies_house
        companies_house.run(conn, settings, limit=args.limit, city=args.city, recheck=args.recheck)

    elif cmd == "replace-dead-emails":
        from outreach import replacements
        replacements.run(conn, dry_run=args.dry_run)

    elif cmd == "clear-imported-sends":
        counts = db.send_record_counts(conn)
        log.info(f"Sent by this app: {counts['app']} addresses (kept). Imported from the old scripts: "
                 f"{counts['imported']} 'sent' + {counts['imported_failed']} 'failed' (to clear).")
        if not args.dry_run:
            with db.transaction(conn):
                n = db.clear_legacy_sends(conn)
            log.info(f"Cleared {n} imported records. Re-scoring so 'already contacted' leads come back…")
            from outreach import qualify
            qualify.run(conn, cfg)

    elif cmd == "qualify":
        from outreach import qualify
        qualify.run(conn, cfg)
        for reason, n in qualify.disqualification_summary(conn):
            log.info(f"  {n:6,}  {reason}")

    elif cmd == "draft":
        from outreach import drafts
        if args.followups:
            drafts.run_followups(conn, cfg)
        elif args.forms:
            drafts.run_forms(conn, cfg, limit=args.limit, min_tier=args.min_tier, with_email=args.with_email)
        else:
            drafts.run(conn, cfg, limit=args.limit, min_tier=args.min_tier, city=args.city)

    elif cmd in ("send", "send-test", "inbox"):
        from outreach.mailer import sender
        from outreach.mailer.config import ConfigError, load_config
        try:
            config = load_config(settings) if not (cmd == "send" and args.dry_run) else None
        except ConfigError as exc:
            log.error(str(exc))
            return 1
        if cmd == "inbox":
            from outreach.mailer import inbox
            inbox.run(conn, config, days=args.days)
        elif cmd == "send-test":
            row = conn.execute("SELECT * FROM drafts WHERE id = ?" if args.draft else
                               "SELECT * FROM drafts WHERE kind != 'form' ORDER BY id DESC LIMIT 1",
                               (args.draft,) if args.draft else ()).fetchone()
            if not row:
                log.error("No draft to send. Run `outreach draft` first.")
                return 1
            return 0 if sender.send_test(config, cfg, args.address, row["subject"], row["body"]) else 1
        else:
            sender.run(conn, config, cfg, max_sends=args.max_sends, dry_run=args.dry_run,
                       ignore_hours=args.ignore_hours)

    elif cmd == "export":
        from outreach import export
        out = args.out if args.out.is_absolute() else settings.root / args.out
        out.parent.mkdir(parents=True, exist_ok=True)
        if args.what == "csv":
            out.write_text(export.restaurants_csv(conn, include_stubs=args.include_stubs),
                           encoding="utf-8-sig")
            log.info(f"✅ Restaurants written to {out}")
        else:
            emails = export.unique_emails(conn, args.filter_email)
            out.write_text("\n".join(emails) + "\n", encoding="utf-8")
            log.info(f"✅ {len(emails)} emails written to {out}")

    elif cmd == "web":
        from outreach.jobs import InboxWatcher
        from outreach.web import create_app
        app = create_app(settings)
        InboxWatcher(app.extensions["job_runner"], settings).start()
        log.info(f"Web interface on http://{args.host}:{args.port}")
        app.run(host=args.host, port=args.port, debug=args.debug, use_reloader=False, threaded=True)

    return None


def print_status(conn, cfg) -> None:
    from outreach.mailer import sender
    s = db.pipeline_stats(conn)
    states = dict(conn.execute(f"SELECT {db.STATE_SQL} AS state, COUNT(*) FROM restaurants r "
                               "WHERE detail_scraped_at IS NOT NULL GROUP BY state").fetchall())
    drafts = dict(conn.execute("SELECT status, COUNT(*) FROM drafts GROUP BY status").fetchall())
    bounced, sent, rate = sender.bounce_stats(conn)
    rows = [
        ("Listings discovered", s["listings"]),
        ("Detail pages scraped", s["scraped"]),
        ("  with a website", s["with_website"]),
        ("Restaurants with email", s["with_email"]),
        ("Websites crawled", s["websites_crawled"]),
        ("Facebook pages visited", s["fb_visited"]),
    ]
    rows += [(f"Leads: {st.replace('_', ' ')}", states.get(st, 0)) for st in db.STATES]
    rows += [(f"Drafts: {st}", n) for st, n in sorted(drafts.items())]
    rows += [("Sent today", f"{sender.sent_today(conn, cfg)}/{cfg.sending.daily_limit}"),
             ("Bounce rate (queue sends)", f"{rate:.1%} of {sent}"),
             ("Suppressed addresses", s["suppressed"])]
    width = max(len(label) for label, _ in rows)
    print("=" * (width + 14))
    for label, n in rows:
        print(f"  {label:<{width}}  {n:>10,}" if isinstance(n, int) else f"  {label:<{width}}  {n:>10}")
    print("=" * (width + 14))


if __name__ == "__main__":
    sys.exit(main())
