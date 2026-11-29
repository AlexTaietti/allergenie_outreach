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

    s = ssub.add_parser("websites", help="crawl restaurant websites for emails/phones")
    s.add_argument("--limit", type=_positive_int, help="stop after N websites")
    s.add_argument("--max-pages", type=_positive_int, default=15, help="pages per site (default 15)")
    s.add_argument("--delay", type=float, default=0.0, help="seconds between page fetches (default 0)")
    s.add_argument("--workers", type=_positive_int, default=1, help="sites crawled in parallel (default 1)")
    s.add_argument("--city", help="only restaurants in this city")
    s.add_argument("--retry-failed", action="store_true", help="re-crawl sites that found nothing before")
    s.add_argument("--fill-phones", action="store_true",
                   help="target rows with a website but no phone (instead of no email)")
    s.add_argument("--test", action="store_true", help="dry run: print results, store nothing")

    s = ssub.add_parser("facebook", help="emails from Facebook About pages (needs Playwright)")
    s.add_argument("--delay", type=float, default=5.0, help="seconds between pages (default 5)")
    s.add_argument("--limit", type=_positive_int, help="stop after N pages")
    s.add_argument("--city", help="only restaurants in this city")
    s.add_argument("--retry-failed", action="store_true", help="re-visit pages that had no email")
    s.add_argument("--use-chrome", action="store_true",
                   help="use your installed Chrome + profile (KILLS running Chrome first)")

    # ── email ─────────────────────────────────────────────────────────────────
    s = sub.add_parser("verify", help="check addresses with MX + SMTP handshake (sends nothing)")
    s.add_argument("--limit", type=_positive_int, help="verify at most N addresses")
    s.add_argument("--retry-errors", action="store_true", help="re-check addresses that errored")
    s.add_argument("--status", action="store_true", help="print counts and exit")

    s = sub.add_parser("send", help="send the outreach email to the next batch")
    s.add_argument("--batch", type=_positive_int, default=50, help="emails this run (default 50)")
    s.add_argument("--delay", type=float, default=2.0, help="base seconds between sends (default 2)")
    s.add_argument("--filter-email", help="only addresses containing this text, e.g. gmail.com")
    s.add_argument("--city", help="only restaurants in this city")
    s.add_argument("--include-invalid", action="store_true",
                   help="also send to addresses that verified as invalid / no_mx")
    s.add_argument("--dry-run", action="store_true", help="list who would be emailed; send nothing")

    s = sub.add_parser("send-test", help="send one test email (not recorded)")
    s.add_argument("address")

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
    try:
        return dispatch(args, settings, conn) or 0
    except KeyboardInterrupt:
        log.warning("Interrupted.")
        return 130
    finally:
        conn.close()


def dispatch(args, settings, conn) -> int | None:
    cmd = args.command

    if cmd == "init":
        log.info(f"Database ready at {settings.db_path}")

    elif cmd == "status":
        print_status(conn)

    elif cmd == "import-legacy":
        from outreach.importer import import_legacy
        import_legacy(conn, args.data_dir or settings.data_dir, csv_path=args.csv,
                      overwrite=args.overwrite)
        print_status(conn)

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
            website.run(conn, limit=args.limit, max_pages=args.max_pages, delay=args.delay,
                        city=args.city, retry_failed=args.retry_failed, test=args.test,
                        fill_phones=args.fill_phones, workers=args.workers)
        elif args.source == "facebook":
            from outreach.scrapers import facebook
            facebook.run(conn, delay=args.delay, limit=args.limit, city=args.city,
                         retry_failed=args.retry_failed, use_chrome=args.use_chrome)

    elif cmd == "verify":
        from outreach.mailer import verify
        if args.status:
            for status, n in sorted(verify.status_counts(conn).items()):
                print(f"  {status:10s} {n}")
        else:
            verify.run(conn, limit=args.limit, retry_errors=args.retry_errors)

    elif cmd in ("send", "send-test"):
        from outreach.mailer import sender
        from outreach.mailer.config import ConfigError, load_body, load_config
        try:
            config = load_config(settings)
            html, plain = load_body(settings)
        except ConfigError as exc:
            log.error(str(exc))
            return 1
        if cmd == "send-test":
            return 0 if sender.send_test(config, html, plain, args.address) else 1
        sender.run(conn, config, html, plain, batch=args.batch, delay=args.delay,
                   dry_run=args.dry_run, email_filter=args.filter_email, city=args.city,
                   include_invalid=args.include_invalid)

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
        from outreach.web import create_app
        app = create_app(settings)
        log.info(f"Web interface on http://{args.host}:{args.port}")
        app.run(host=args.host, port=args.port, debug=args.debug, use_reloader=False, threaded=True)

    return None


def print_status(conn) -> None:
    from outreach.mailer import sender
    s = db.pipeline_stats(conn)
    rows = [
        ("Listings discovered", s["listings"]),
        ("Detail pages scraped", s["scraped"]),
        ("  with a website", s["with_website"]),
        ("Restaurants with email", s["with_email"]),
        ("  unique addresses", s["unique_emails"]),
        ("Websites crawled", s["websites_crawled"]),
        ("Facebook pages visited", s["fb_visited"]),
        ("Emails sent", s["sent"]),
        ("Sends failed (will retry)", s["failed"]),
        ("Suppressed addresses", s["suppressed"]),
        ("Pending (eligible to send)", sender.count_pending(conn)),
    ]
    width = max(len(label) for label, _ in rows)
    print("=" * (width + 12))
    for label, n in rows:
        print(f"  {label:<{width}}  {n:>8,}")
    if s["email_sources"]:
        print("  Email sources: " + ", ".join(f"{k} {v:,}" for k, v in s["email_sources"].items()))
    if s["verification"]:
        print("  Verification:  " + ", ".join(f"{k} {v:,}" for k, v in s["verification"].items()))
    print("=" * (width + 12))


if __name__ == "__main__":
    sys.exit(main())
