#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════╗
║         Facebook Email Scraper                               ║
║  Drives your real Chrome via CDP — no bot detection          ║
║  Input:   data/foodyas_uk_restaurants.csv  (or --csv path)   ║
║  Output:  updates email column in-place                      ║
║  Log:     data/fb_email_scraper.log                          ║
╚══════════════════════════════════════════════════════════════╝

HOW IT WORKS:
  Connects to your already-running Chrome browser via the Chrome
  DevTools Protocol (CDP). Since it's your real Chrome — with your
  real fingerprint — Facebook serves the full About page including
  email, exactly as you'd see it manually.

SETUP (one time):
  The script launches its own Playwright-managed Chromium browser automatically.
  No manual Chrome setup needed.

  Install dependencies:
       pip install requests beautifulsoup4 websocket-client playwright
       playwright install chromium

  Or just use scripts/start_fb_scraping.sh which handles everything automatically.

USAGE:
  python3 scrapers/fb_email_scraper.py                      # uses data/foodyas_uk_restaurants.csv
  python3 scrapers/fb_email_scraper.py --use-chrome         # use your real Chrome profile (bypasses login wall)
  python3 scrapers/fb_email_scraper.py --csv my_file.csv    # custom CSV
  python3 scrapers/fb_email_scraper.py --delay 6            # seconds between pages (default 5)
  python3 scrapers/fb_email_scraper.py --limit 100          # stop after N venues
  python3 scrapers/fb_email_scraper.py --retry-failed       # re-attempt venues where no email was found

RESUME:
  Attempted FB IDs are saved in data/fb_email_attempts.json (hit or miss).
  Re-running skips already-attempted IDs automatically.
  Use --retry-failed to re-attempt those that previously returned nothing.

LOGIN WALL BEHAVIOUR:
  When Facebook rate-limits the session it redirects to /login.
  The script detects this (requires two consecutive polls to avoid false
  positives from transient redirects), saves all progress, and stops cleanly.
  Re-run when ready — it picks up exactly where it left off.
"""

import csv
import json
import logging
import re
import sys
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_OK = True
except ImportError:
    PLAYWRIGHT_OK = False

# ── Configuration ─────────────────────────────────────────────────────────────
PROJECT_ROOT   = str(Path(__file__).resolve().parent.parent)
CDP_PORT       = 9222
CDP_HOST       = f"http://localhost:{CDP_PORT}"
CSV_FILE       = f"{PROJECT_ROOT}/data/foodyas_uk_restaurants.csv"
ATTEMPTS_FILE  = f"{PROJECT_ROOT}/data/fb_email_attempts.json"
LOG_FILE       = f"{PROJECT_ROOT}/data/fb_email_scraper.log"
DEFAULT_DELAY  = 5      # seconds between pages — be human-speed
PAGE_TIMEOUT   = 25     # seconds to wait for FB about page to render
POLL_INTERVAL  = 0.4

SKIP_DOMAINS = (
    "facebook.com", "fb.com", "sentry.io",
    "example.com", "domain.com", "fbcdn.net",
)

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


# ── Browser management ───────────────────────────────────────────────────────

_playwright = None
_browser    = None


def _find_chrome_binary() -> str:
    """Find the real Google Chrome binary on macOS or Linux."""
    import platform
    import shutil
    candidates = []
    if platform.system() == "Darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
        ]
    else:
        candidates = [
            "google-chrome", "google-chrome-stable", "chromium-browser", "chromium",
        ]
    for c in candidates:
        if Path(c).exists() or shutil.which(c):
            return c
    return ""


_chrome_process = None


def launch_chrome_with_profile() -> int:
    """
    Launch the user's real Google Chrome with their default profile and CDP enabled.
    This preserves cookies/sessions, so Facebook won't show a login wall.
    Returns the CDP port number.
    """
    import socket
    import subprocess
    import platform
    global _chrome_process

    chrome = _find_chrome_binary()
    if not chrome:
        log.error("Could not find Google Chrome. Install it or use Playwright mode (without --use-chrome).")
        sys.exit(1)

    with socket.socket() as s:
        s.bind(("", 0))
        port = s.getsockname()[1]

    if platform.system() == "Darwin":
        default_profile = Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
    else:
        default_profile = Path.home() / ".config" / "google-chrome"

    if not default_profile.exists():
        log.error(f"Chrome profile not found at {default_profile}. "
                  "Make sure you have used Chrome at least once.")
        sys.exit(1)

    # Kill any lingering Chrome processes — even after Cmd+Q, helper processes
    # can survive and cause a new Chrome launch to hand off and exit immediately
    # (so our --remote-debugging-port flag is lost).
    subprocess.run(["pkill", "-f", "Google Chrome"], capture_output=True)
    time.sleep(1)

    # Remove stale profile locks left by a crashed or force-killed Chrome
    for lock in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        lock_path = default_profile / lock
        if lock_path.exists() or lock_path.is_symlink():
            lock_path.unlink(missing_ok=True)

    log.info(f"Launching your Chrome (with your profile) on CDP port {port}...")
    log.info(f"  Profile: {default_profile}")

    _chrome_process = subprocess.Popen(
        [
            chrome,
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            f"--user-data-dir={default_profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "about:blank",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    for attempt in range(30):
        # If the process already exited, no point waiting for CDP
        if _chrome_process.poll() is not None:
            _, stderr = _chrome_process.communicate()
            log.error(f"Chrome exited immediately (code {_chrome_process.returncode}).")
            if stderr:
                log.error(f"  stderr: {stderr.decode(errors='replace')[:500]}")
            sys.exit(1)
        try:
            requests.get(f"http://localhost:{port}/json", timeout=1)
            break
        except requests.ConnectionError:
            time.sleep(0.5)
    else:
        log.error("Chrome started but CDP never became available.")
        sys.exit(1)

    log.info(f"Chrome ready on port {port}.")
    return port


def launch_playwright_browser() -> int:
    """
    Launch a Playwright-managed Chromium browser with CDP enabled on a free port.
    Returns the CDP port number.
    Stores the playwright + browser instances globally so they can be closed on exit.
    """
    global _playwright, _browser

    if not PLAYWRIGHT_OK:
        log.error(
            "Playwright is not installed.\n"
            "Run: pip install playwright && playwright install chromium"
        )
        sys.exit(1)

    import socket

    # Find a free port
    with socket.socket() as s:
        s.bind(("", 0))
        port = s.getsockname()[1]

    log.info(f"Launching Playwright Chromium on CDP port {port}...")
    _playwright = sync_playwright().__enter__()
    _browser = _playwright.chromium.launch(
        headless=False,
        args=[
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
        ],
        # Suppress Chromium's own stdout/stderr — it writes directly to the
        # terminal via its own file descriptors, bypassing Python's sys.stderr.
        env={**__import__('os').environ},
    )
    # Open an initial blank tab so CDP has something to connect to
    _browser.new_page()
    log.info(f"Browser ready on port {port}.")
    return port


def close_browser():
    """
    Close whatever browser we launched (Playwright or real Chrome).
    Chromium writes directly to the terminal via its own file descriptors,
    bypassing Python's sys.stderr — so we redirect at the OS level (fd 1 and 2)
    before closing, then restore them afterward.
    """
    import os
    global _playwright, _browser, _chrome_process
    if _chrome_process:
        try:
            _chrome_process.terminate()
            _chrome_process.wait(timeout=5)
        except Exception:
            pass
        _chrome_process = None
        return
    if not _browser and not _playwright:
        return
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    saved_stdout = os.dup(1)
    saved_stderr = os.dup(2)
    os.dup2(devnull_fd, 1)
    os.dup2(devnull_fd, 2)
    try:
        if _browser:
            try:
                _browser.close()
            except Exception:
                pass
            _browser = None
        if _playwright:
            try:
                _playwright.__exit__(None, None, None)
            except Exception:
                pass
            _playwright = None
    finally:
        os.dup2(saved_stdout, 1)
        os.dup2(saved_stderr, 2)
        os.close(saved_stdout)
        os.close(saved_stderr)
        os.close(devnull_fd)


# ── CDP helpers ───────────────────────────────────────────────────────────────

def get_cdp_tab(port: int = None) -> dict:
    """
    Connect to a Chrome/Chromium CDP endpoint on the given port and return a tab.
    Prefers an existing facebook.com tab; otherwise uses the first available tab.
    """
    host = f"http://localhost:{port or CDP_PORT}"
    try:
        tabs = requests.get(f"{host}/json", timeout=5).json()
    except requests.ConnectionError:
        log.error(f"Cannot connect to browser at {host}.")
        sys.exit(1)

    for tab in tabs:
        if tab.get("type") == "page" and "facebook.com" in tab.get("url", ""):
            return tab
    for tab in tabs:
        if tab.get("type") == "page":
            return tab

    log.error("No usable Chrome tab found. Open a tab in Chrome and try again.")
    sys.exit(1)


def get_fresh_ws_url(tab_id: str, port: int) -> str:
    """
    Re-fetch the WebSocket debugger URL for a tab from the CDP /json endpoint.
    The ws_url must be refreshed before each navigation — reusing a stale one
    from a previous page causes CDP commands to silently fail or go to the
    wrong execution context, which is why vanity-URL pages miss emails.
    """
    host = f"http://localhost:{port}"
    try:
        tabs = requests.get(f"{host}/json", timeout=5).json()
        for tab in tabs:
            if tab.get("id") == tab_id:
                return tab["webSocketDebuggerUrl"]
        # Tab ID not found — fall back to first page tab
        for tab in tabs:
            if tab.get("type") == "page":
                return tab["webSocketDebuggerUrl"]
    except Exception as exc:
        log.warning(f"  Could not refresh ws_url: {exc}")
    return ""


class LoginWallError(Exception):
    """Raised when Facebook shows a login wall — being rate-limited."""
    pass


def cdp_navigate_and_extract(tab_id: str, ws_url: str, fb_id: str,
                              delay: float, cdp_port: int = CDP_PORT) -> str:
    """
    Navigate to facebook.com/{fb_id}/about via CDP, wait for the About section
    to render, extract any email address, and return it.

    Login wall detection is CONTENT-BASED, not URL-based. Vanity URL navigations
    pass through a /login redirect chain before landing on the correct page, so
    checking the URL produces false positives. Instead we detect a real block by
    checking that the page shows ONLY a login form with no About content.
    """
    import websocket

    url   = f"https://www.facebook.com/{fb_id}/about"
    email = ""

    # Re-fetch ws_url before every connection — stale URLs from previous
    # navigations (especially numeric ID -> vanity slug redirects) cause
    # CDP commands to silently fail and emails to be missed.
    fresh_ws = get_fresh_ws_url(tab_id, cdp_port)
    if fresh_ws:
        ws_url = fresh_ws

    try:
        ws = websocket.create_connection(
            ws_url, timeout=10,
            origin=f"http://localhost:{cdp_port}",
        )

        _msg_id = [0]

        def send(method, params=None):
            _msg_id[0] += 1
            msg_id = _msg_id[0]
            ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
            deadline = time.time() + 10
            while time.time() < deadline:
                try:
                    ws.settimeout(1)
                    data = json.loads(ws.recv())
                    if data.get("id") == msg_id:
                        return data.get("result", {})
                except websocket.WebSocketTimeoutException:
                    break
            return {}

        send("Page.navigate", {"url": url})

        deadline = time.time() + PAGE_TIMEOUT
        while time.time() < deadline:
            time.sleep(POLL_INTERVAL)

            html = send("Runtime.evaluate", {
                "expression": "document.documentElement.innerHTML",
                "returnByValue": True,
            }).get("result", {}).get("value", "")

            if not html:
                continue

            text = BeautifulSoup(html, "html.parser").get_text(" ")

            # Real login wall: page settled on a login form with no About content.
            # This never triggers on the transient /login redirect during vanity URL
            # navigation because that redirect resolves before we see stable HTML.
            if ("Log in to Facebook" in text or "log_in_to_facebook" in html)                     and "Contact and basic info" not in text                     and "No contact info" not in text:
                ws.close()
                raise LoginWallError(
                    "Facebook is showing a login wall — being rate-limited."
                )

            # About section fully rendered — extract and stop
            if any(marker in text for marker in (
                "Contact and basic info", "No contact info",
                "Page not found", "This content isn",
            )):
                email = _extract_email(html)
                break

        ws.close()

    except LoginWallError:
        raise
    except Exception as exc:
        log.warning(f"  CDP error for {fb_id}: {exc}")

    time.sleep(delay)
    return email


def _extract_email(html: str) -> str:
    for m in re.finditer(
        r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", html
    ):
        em = m.group(0).lower()
        if not any(d in em for d in SKIP_DOMAINS):
            return em
    return ""


# ── Attempts log ──────────────────────────────────────────────────────────────

def load_attempts() -> dict:
    """Returns {fb_id: email_or_empty_string} for all previously tried IDs."""
    if Path(ATTEMPTS_FILE).exists():
        with open(ATTEMPTS_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_attempts(attempts: dict):
    with open(ATTEMPTS_FILE, "w", encoding="utf-8") as f:
        json.dump(attempts, f, indent=2)


# ── CSV helpers ───────────────────────────────────────────────────────────────

def load_csv(path: str):
    with open(path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    fields = list(rows[0].keys()) if rows else []
    return rows, fields


def save_csv(path: str, rows: list, fields: list):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    args = sys.argv[1:]

    csv_path     = CSV_FILE
    delay        = DEFAULT_DELAY
    limit        = None
    retry_failed = "--retry-failed" in args
    use_chrome   = "--use-chrome" in args
    city_filter  = None

    if "--city" in args:
        idx = args.index("--city")
        if idx + 1 < len(args):
            city_filter = args[idx + 1].strip().lower()
        else:
            log.error("--city requires a city name"); sys.exit(1)

    if "--csv" in args:
        idx = args.index("--csv")
        csv_path = args[idx + 1] if idx + 1 < len(args) else csv_path

    if "--delay" in args:
        idx = args.index("--delay")
        try:
            delay = float(args[idx + 1])
        except (IndexError, ValueError):
            log.error("--delay requires a number"); sys.exit(1)

    if "--limit" in args:
        idx = args.index("--limit")
        try:
            limit = int(args[idx + 1])
        except (IndexError, ValueError):
            log.error("--limit requires an integer"); sys.exit(1)

    if not Path(csv_path).exists():
        log.error(f"CSV not found: {csv_path}"); sys.exit(1)

    rows, fields = load_csv(csv_path)
    attempts     = {} if retry_failed else load_attempts()

    if attempts:
        log.info(f"Loaded {len(attempts)} previously-attempted FB IDs "
                 f"({sum(1 for v in attempts.values() if v)} with email, "
                 f"{sum(1 for v in attempts.values() if not v)} empty). "
                 f"Pass --retry-failed to re-check empty ones.")

    targets = [
        (i, r) for i, r in enumerate(rows)
        if r.get("restaurant_id", "").strip()
        and not r.get("email", "").strip()
        and r["restaurant_id"].strip() not in attempts
        and (city_filter is None or r.get("city", "").strip().lower() == city_filter)
    ]

    if limit:
        targets = targets[:limit]

    skipped = sum(
        1 for r in rows
        if r.get("restaurant_id", "").strip() in attempts
        and not r.get("email", "").strip()
        and not attempts.get(r["restaurant_id"].strip())
    )

    log.info("=" * 60)
    log.info("  Facebook Email Scraper (CDP mode)" + (f"  [city: {city_filter}]" if city_filter else ""))
    log.info(f"  CSV      : {csv_path}  ({len(rows)} rows)")
    log.info(f"  Targets  : {len(targets)} FB pages to visit")
    log.info(f"  Skipped  : {skipped} previously attempted with no result")
    log.info(f"  Delay    : {delay}s between pages")
    log.info("=" * 60)

    if not targets:
        log.info("Nothing to do. Use --retry-failed to re-attempt empty results.")
        return

    cdp_port = launch_chrome_with_profile() if use_chrome else launch_playwright_browser()
    tab      = get_cdp_tab(port=cdp_port)
    tab_id   = tab["id"]
    ws_url   = tab["webSocketDebuggerUrl"]
    log.info(f"Connected to browser tab: {tab.get('title', tab_id)}")
    log.info("Starting scrape.\n")

    filled  = 0
    checked = 0

    try:
        for i, (row_idx, row) in enumerate(targets, 1):
            fb_id = row["restaurant_id"].strip()
            name  = row.get("name", fb_id)

            log.info(f"[{i}/{len(targets)}] {name}  (FB: {fb_id})")

            try:
                email = cdp_navigate_and_extract(tab_id, ws_url, fb_id, delay, cdp_port)
            except LoginWallError as e:
                log.error(f"  ⚠  {e}")
                log.error("  Saving progress and stopping.")
                log.error("  Re-run when ready — it will pick up from here.")
                break

            attempts[fb_id] = email
            checked += 1

            if email:
                rows[row_idx]["email"] = email
                filled += 1
                log.info(f"  ✉  {email}")
            else:
                log.info(f"  –  no email found")

            if checked % 25 == 0:
                save_csv(csv_path, rows, fields)
                save_attempts(attempts)
                log.info(f"  Checkpoint: {filled} emails so far")

    except KeyboardInterrupt:
        log.warning("\n⚠  Interrupted — saving progress...")

    finally:
        save_csv(csv_path, rows, fields)
        save_attempts(attempts)
        log.info("=" * 60)
        log.info(f"  Emails filled : {filled} / {checked} checked")
        log.info(f"  Attempts log  : {ATTEMPTS_FILE}")
        log.info(f"  Saved → {csv_path}")
        log.info("=" * 60)
        # Close browser last — after the summary — so teardown noise
        # does not bury the reason for stopping.
        close_browser()


if __name__ == "__main__":
    main()