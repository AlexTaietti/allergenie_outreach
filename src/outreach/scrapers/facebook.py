"""Extract emails from Facebook page About sections.

Launches a real Chromium (Playwright) — or, with --use-chrome, your installed
Google Chrome with your own profile and cookies — and drives it over the Chrome
DevTools Protocol. Because it's a real browser with a real fingerprint, Facebook
serves the full About page, including the email, as you'd see it manually.

For each scraped restaurant with a Facebook page id (`restaurant_id`) and no
email, it opens facebook.com/<id>/about and pulls the first email. Every visit
(hit or miss) is stored in `fb_attempts`, so re-runs skip it unless
--retry-failed is given.

WHAT HAPPENS IN PRACTICE (logged out):
  * after roughly 45–50 page loads every page turns into the login screen, so the
    default --limit is 40 per run and the pace is slow and jittered
  * "This page isn't available at the moment" usually means rate limiting or a
    restricted page: it pauses and retries once, never records it as "no email",
    and stops after 3 in a row
  * "Log in to view this 18+ content" is normal for venues serving alcohol — it's
    recorded as age-gated, not as a closure signal
  * a deleted/hidden page is recorded and flagged for a manual check
  * a login wall stops the run cleanly; re-run later (progress is saved)
Respect Facebook's terms. --use-chrome uses your logged-in profile, which risks
that account being flagged.

With --activity it checks how recently a page posted instead: for qualifying A/B
leads that already have an email and haven't been contacted (best first), it opens
facebook.com/<id> and reads the newest post date it can see. The date goes into
`last_post` (→ +2 / 0 / −2 at the next `qualify`) and every check is stored in
`fb_activity`. Facebook often hides or scrambles dates for logged-out visitors;
then the result is "no date", never a guess.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import random
import re
import shutil
import socket
import sqlite3
import subprocess
import time
from datetime import date, timedelta
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from outreach import db, text

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_OK = True
except ImportError:  # optional dependency
    PLAYWRIGHT_OK = False

log = logging.getLogger("outreach.facebook")

DEFAULT_DELAY = 10.0  # seconds between pages (±30% jitter) — slow and steady
DEFAULT_LIMIT = 40    # logged out, the login wall arrives after ~45–50 loads
UNAVAILABLE_PAUSE = 90
MAX_UNAVAILABLE_IN_A_ROW = 3
PAGE_TIMEOUT = 25     # seconds to wait for the About page to render
ACTIVITY_TIMEOUT = 15  # seconds to wait for a post date on the main page
POLL_INTERVAL = 0.4

SKIP_DOMAINS = (
    "facebook.com", "fb.com", "sentry.io",
    "example.com", "domain.com", "fbcdn.net",
)

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")


class LoginWallError(Exception):
    """Facebook is showing a login wall — the session is being rate-limited."""


# Page states, checked in this order.
AGE_GATED = re.compile(r"log in to view this 18\+ content|18\+ content", re.I)
UNAVAILABLE = re.compile(r"this page isn.t available at the moment|something went wrong", re.I)
DELETED = re.compile(r"page not found|this content isn.t available|this page isn.t available\b(?! at the moment)", re.I)
ABOUT_READY = ("Contact and basic info", "No contact info")


def classify_page(page_text: str, html: str) -> str | None:
    """'age_gated' | 'unavailable' | 'deleted' | 'about' | 'login_wall' | None (still loading)."""
    if AGE_GATED.search(page_text):
        return "age_gated"
    if any(marker in page_text for marker in ABOUT_READY):
        return "about"
    if UNAVAILABLE.search(page_text):
        return "unavailable"
    if DELETED.search(page_text):
        return "deleted"
    if "Log in to Facebook" in page_text or "log_in_to_facebook" in html:
        return "login_wall"
    return None


_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"], 1)}
_MONTHS.update({m[:3]: i for m, i in list(_MONTHS.items())})
_MONTHS["sept"] = 9
_MON = "|".join(sorted(_MONTHS, key=len, reverse=True))
_AT_TIME = r"(?:,? at \d{1,2}[:.]\d{2}(?: ?[ap]m)?)?"
_RELATIVE = re.compile(r"^(\d{1,2}) ?(m|mins?|minutes?|h|hrs?|hours?|d|days?|w|wks?|weeks?|y|yrs?|years?)(?: ago)?$", re.I)
_DAY_MONTH = re.compile(rf"^(\d{{1,2}}) ({_MON})\.?(?:,? (\d{{4}}))?{_AT_TIME}$", re.I)
_MONTH_DAY = re.compile(rf"^({_MON})\.? (\d{{1,2}})(?:,? (\d{{4}}))?{_AT_TIME}$", re.I)


def _line_date(line: str, today: date) -> date | None:
    line = line.strip().rstrip("·").strip()
    low = line.lower()
    if low in ("just now", "now") or re.fullmatch(r"today" + _AT_TIME, low):
        return today
    if re.fullmatch(r"yesterday" + _AT_TIME, low):
        return today - timedelta(days=1)
    m = _RELATIVE.match(low)
    if m:
        n, unit = int(m.group(1)), m.group(2)[0]
        return today - {"m": timedelta(0), "h": timedelta(0), "d": timedelta(days=n),
                        "w": timedelta(weeks=n), "y": timedelta(days=365 * n)}[unit]
    for pattern, day_i, month_i in ((_DAY_MONTH, 1, 2), (_MONTH_DAY, 2, 1)):
        m = pattern.match(low)
        if m:
            day, month = int(m.group(day_i)), _MONTHS[m.group(month_i)]
            year = int(m.group(3)) if m.group(3) else today.year
            try:
                found = date(year, month, day)
            except ValueError:
                return None
            if not m.group(3) and found > today:   # "20 December" seen in January: last year
                found = found.replace(year=year - 1)
            return found
    return None


def latest_post_date(page_text: str, today: date | None = None) -> date | None:
    """The newest post date on a page's timeline text (one element per line), or None.

    Only a line that is nothing but a date counts ("3d", "2 w", "Yesterday at 18:05",
    "5 March", "March 5, 2024"), which is how Facebook renders post timestamps, so
    opening hours or text that merely mentions a date don't. Future dates (upcoming
    events) are ignored. The newest wins, so an old pinned post doesn't matter."""
    today = today or date.today()
    dates = [d for line in page_text.splitlines() if (d := _line_date(line, today)) and d <= today]
    return max(dates) if dates else None


def extract_email(html: str) -> str:
    """The page's contact address: skips Facebook's own addresses and junk."""
    for m in EMAIL_RE.finditer(html):
        em = m.group(0).lower()
        domain = em.rsplit("@", 1)[1]
        if any(d in domain for d in SKIP_DOMAINS) or "facebook" in domain or text.email_problem(em):
            continue
        return em
    return ""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]


# ── Browser management ───────────────────────────────────────────────────────

class Browser:
    """A Chromium with a CDP port: Playwright-managed, or the user's own Chrome."""

    def __init__(self, use_chrome: bool = False):
        self.use_chrome = use_chrome
        self._playwright = None
        self._browser = None
        self._chrome_process: subprocess.Popen | None = None
        self.port = 0

    def __enter__(self) -> "Browser":
        self.port = self._launch_chrome() if self.use_chrome else self._launch_playwright()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @staticmethod
    def _find_chrome_binary() -> str:
        if platform.system() == "Darwin":
            candidates = [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
            ]
        else:
            candidates = ["google-chrome", "google-chrome-stable", "chromium-browser", "chromium"]
        for c in candidates:
            if Path(c).exists() or shutil.which(c):
                return c
        return ""

    def _launch_chrome(self) -> int:
        """Launch the user's real Chrome with their default profile and CDP enabled.
        Their cookies come along, so Facebook is less likely to show a login wall."""
        chrome = self._find_chrome_binary()
        if not chrome:
            raise SystemExit("Could not find Google Chrome. Install it or run without --use-chrome.")
        if platform.system() == "Darwin":
            profile = Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
        else:
            profile = Path.home() / ".config" / "google-chrome"
        if not profile.exists():
            raise SystemExit(f"Chrome profile not found at {profile}. Use Chrome at least once first.")

        # Lingering Chrome helpers make a new launch hand off and exit immediately,
        # losing our --remote-debugging-port flag — so kill them first.
        subprocess.run(["pkill", "-f", "Google Chrome"], capture_output=True)
        time.sleep(1)
        for lock in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            lock_path = profile / lock
            if lock_path.exists() or lock_path.is_symlink():
                lock_path.unlink(missing_ok=True)

        port = _free_port()
        log.info(f"Launching your Chrome (profile {profile}) on CDP port {port}…")
        self._chrome_process = subprocess.Popen(
            [chrome, f"--remote-debugging-port={port}", "--remote-allow-origins=*",
             f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
             "about:blank"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        for _ in range(30):
            if self._chrome_process.poll() is not None:
                _, stderr = self._chrome_process.communicate()
                raise SystemExit(f"Chrome exited immediately (code {self._chrome_process.returncode}). "
                                 f"{stderr.decode(errors='replace')[:500]}")
            try:
                requests.get(f"http://localhost:{port}/json", timeout=1)
                break
            except requests.ConnectionError:
                time.sleep(0.5)
        else:
            raise SystemExit("Chrome started but CDP never became available.")
        log.info(f"Chrome ready on port {port}.")
        return port

    def _launch_playwright(self) -> int:
        if not PLAYWRIGHT_OK:
            raise SystemExit("Playwright is not installed.\n"
                             "Run: pip install -e '.[browser]' && playwright install chromium")
        port = _free_port()
        log.info(f"Launching Playwright Chromium on CDP port {port}…")
        self._playwright = sync_playwright().__enter__()
        self._browser = self._playwright.chromium.launch(
            headless=False,
            args=[f"--remote-debugging-port={port}", "--remote-allow-origins=*",
                  "--no-first-run", "--no-default-browser-check"],
        )
        self._browser.new_page()  # give CDP a tab to connect to
        log.info(f"Browser ready on port {port}.")
        return port

    def close(self) -> None:
        if self._chrome_process:
            try:
                self._chrome_process.terminate()
                self._chrome_process.wait(timeout=5)
            except Exception:
                pass
            self._chrome_process = None
            return
        if not self._browser and not self._playwright:
            return
        # Chromium writes teardown noise straight to fds 1/2, bypassing Python —
        # silence them at the OS level while closing.
        devnull = os.open(os.devnull, os.O_WRONLY)
        saved_out, saved_err = os.dup(1), os.dup(2)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        try:
            for closer in (lambda: self._browser.close(),
                           lambda: self._playwright.__exit__(None, None, None)):
                try:
                    closer()
                except Exception:
                    pass
            self._browser = self._playwright = None
        finally:
            os.dup2(saved_out, 1)
            os.dup2(saved_err, 2)
            for fd in (saved_out, saved_err, devnull):
                os.close(fd)

    # ── CDP ──────────────────────────────────────────────────────────────────

    def _tabs(self) -> list[dict]:
        return requests.get(f"http://localhost:{self.port}/json", timeout=5).json()

    def pick_tab(self) -> str:
        """Return a tab id, preferring an open facebook.com tab."""
        tabs = self._tabs()
        for tab in tabs:
            if tab.get("type") == "page" and "facebook.com" in tab.get("url", ""):
                return tab["id"]
        for tab in tabs:
            if tab.get("type") == "page":
                return tab["id"]
        raise SystemExit("No usable browser tab found.")

    def ws_url(self, tab_id: str) -> str:
        """Fresh WebSocket URL for a tab. Reusing a stale one after a redirect
        (numeric id → vanity slug) makes CDP commands silently miss the page."""
        tabs = self._tabs()
        for tab in tabs:
            if tab.get("id") == tab_id:
                return tab["webSocketDebuggerUrl"]
        for tab in tabs:
            if tab.get("type") == "page":
                return tab["webSocketDebuggerUrl"]
        return ""

    def fetch_about_email(self, tab_id: str, fb_id: str) -> tuple[str, str]:
        """Open facebook.com/<fb_id>/about and return (email, status).

        status: found | no_email | age_gated | deleted | unavailable | timeout.

        Login-wall detection is content-based, not URL-based: vanity URLs pass
        through a /login redirect on the way, so the URL alone gives false positives.
        """
        def judge(page_text: str, lines: str, html: str, final: bool):
            state = classify_page(page_text, html)
            if state == "login_wall":
                raise LoginWallError("Facebook is showing a login wall — being rate-limited.")
            if state == "about":
                email = extract_email(html)
                return email, "found" if email else "no_email"
            if state in ("age_gated", "unavailable", "deleted"):
                return "", state
            return None

        return self._poll(tab_id, f"https://www.facebook.com/{fb_id}/about", judge, PAGE_TIMEOUT, fb_id)

    def fetch_activity(self, tab_id: str, fb_id: str) -> tuple[str, str]:
        """Open facebook.com/<fb_id> and return (last post YYYY-MM-DD or '', status).

        status: found | no_date | age_gated | deleted | unavailable | timeout."""
        def judge(page_text: str, lines: str, html: str, final: bool):
            posted = latest_post_date(lines)
            if posted:
                return posted.isoformat(), "found"
            state = classify_page(page_text, html)
            if state in ("age_gated", "unavailable", "deleted"):
                return "", state
            if final:   # the page loaded, but no date we can trust
                if state == "login_wall":
                    raise LoginWallError("Facebook is showing a login wall — being rate-limited.")
                return "", "no_date"
            return None

        return self._poll(tab_id, f"https://www.facebook.com/{fb_id}", judge, ACTIVITY_TIMEOUT, fb_id)

    def _poll(self, tab_id: str, url: str, judge, timeout: float, fb_id: str) -> tuple[str, str]:
        """Navigate, then re-read the page until judge(text, lines, html, final) returns a
        (value, status) pair. `lines` has one page element per line; `final` is True on
        the last read before giving up."""
        import websocket  # websocket-client

        result = ("", "timeout")
        try:
            ws = websocket.create_connection(self.ws_url(tab_id), timeout=10,
                                             origin=f"http://localhost:{self.port}")
        except Exception as exc:
            log.warning(f"  CDP connect error for {fb_id}: {exc}")
            return "", "timeout"

        msg_id = 0

        def send(method: str, params: dict | None = None) -> dict:
            nonlocal msg_id
            msg_id += 1
            this_id = msg_id
            ws.send(json.dumps({"id": this_id, "method": method, "params": params or {}}))
            deadline = time.time() + 10
            while time.time() < deadline:
                try:
                    ws.settimeout(1)
                    data = json.loads(ws.recv())
                    if data.get("id") == this_id:
                        return data.get("result", {})
                except websocket.WebSocketTimeoutException:
                    break
            return {}

        try:
            send("Page.navigate", {"url": url})
            deadline = time.time() + timeout
            while True:
                time.sleep(POLL_INTERVAL)
                final = time.time() >= deadline
                html = send("Runtime.evaluate", {
                    "expression": "document.documentElement.innerHTML",
                    "returnByValue": True,
                }).get("result", {}).get("value", "")
                if html:
                    soup = BeautifulSoup(html, "html.parser")
                    # One element per line too: post timestamps are their own elements.
                    verdict = judge(soup.get_text(" "), soup.get_text("\n"), html, final)
                    if verdict is not None:
                        result = verdict
                        break
                if final:
                    break
        except LoginWallError:
            raise
        except Exception as exc:
            log.warning(f"  CDP error for {fb_id}: {exc}")
        finally:
            try:
                ws.close()
            except Exception:
                pass
        return result


# ── Runner ───────────────────────────────────────────────────────────────────

def select_targets(conn: sqlite3.Connection, *, city: str | None = None,
                   retry_failed: bool = False, limit: int | None = None) -> list[sqlite3.Row]:
    attempted = ("SELECT fb_id FROM fb_attempts WHERE email != ''" if retry_failed
                 else "SELECT fb_id FROM fb_attempts")
    # Facebook allows only ~40 page loads a run, so spend them on the best leads:
    # qualifying ones only, highest score first (run `qualify` before this).
    sql = (f"SELECT id, name, restaurant_id FROM restaurants r "
           f"WHERE restaurant_id != '' AND email = '' AND detail_scraped_at IS NOT NULL AND {db.QUALIFIES_SQL} "
           f"AND restaurant_id NOT IN ({attempted})")
    params: list = []
    if city:
        sql += " AND city = ? COLLATE NOCASE"
        params.append(city)
    sql += " ORDER BY COALESCE(final_score, -99) DESC, id"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def select_activity_targets(conn: sqlite3.Connection, *, city: str | None = None, limit: int | None = None,
                            recheck_days: int | None = None) -> list[sqlite3.Row]:
    """Leads worth an activity check: qualifying, tier A/B, with an email, not contacted
    yet, no post date on record, best first. One per Facebook page."""
    checked = ("SELECT fb_id FROM fb_activity" if recheck_days is None else
               f"SELECT fb_id FROM fb_activity WHERE julianday('now') - julianday(checked_at) < {int(recheck_days)}")
    sql = (f"SELECT MIN(id) AS id, name, restaurant_id FROM restaurants r "
           f"WHERE restaurant_id != '' AND email != '' AND detail_scraped_at IS NOT NULL AND {db.QUALIFIES_SQL} "
           "AND fit_tier IN ('A', 'B') AND last_post = '' AND social_status = '' "
           f"AND restaurant_id NOT IN ({checked}) AND email NOT IN ({db.CONTACTED_EMAILS_SQL}) "
           "AND NOT EXISTS (SELECT 1 FROM drafts d WHERE d.restaurant_id = r.id AND d.status = 'sent')")
    params: list = []
    if city:
        sql += " AND city = ? COLLATE NOCASE"
        params.append(city)
    sql += " GROUP BY restaurant_id ORDER BY MAX(final_score) DESC, MIN(id)"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def run_activity(conn: sqlite3.Connection, *, delay: float = DEFAULT_DELAY, limit: int | None = DEFAULT_LIMIT,
                 city: str | None = None, use_chrome: bool = False) -> dict:
    """Record the latest post date for the leads about to be emailed."""
    targets = select_activity_targets(conn, city=city, limit=limit)
    log.info("=" * 60)
    log.info("  Facebook activity check" + (f"  [city: {city}]" if city else ""))
    log.info(f"  Targets  : {len(targets)} pages (A/B leads with an email, not contacted, best first)")
    log.info("=" * 60)
    if not targets:
        log.info("Nothing to do: every A/B lead with an email has a post date or was checked.")
        return {"checked": 0, "dated": 0, "changed_ids": []}

    checked = dated = unavailable_streak = 0
    changed_ids: list[int] = []
    stopped_reason = ""
    today = date.today()
    with Browser(use_chrome=use_chrome) as browser:
        tab_id = browser.pick_tab()
        try:
            for i, row in enumerate(targets, 1):
                fb_id = row["restaurant_id"].strip()
                log.info(f"[{i}/{len(targets)}] {row['name']}  (FB: {fb_id})")
                try:
                    last_post, status = browser.fetch_activity(tab_id, fb_id)
                    if status == "unavailable":
                        log.info(f"  …  page unavailable — pausing {UNAVAILABLE_PAUSE}s, then retrying once")
                        time.sleep(UNAVAILABLE_PAUSE)
                        last_post, status = browser.fetch_activity(tab_id, fb_id)
                except LoginWallError as exc:
                    stopped_reason = str(exc)
                    log.error(f"  ⚠  {exc}\n  Stopping. Re-run later — it picks up from here.")
                    break
                if status in ("unavailable", "timeout"):
                    unavailable_streak += 1
                    log.info(f"  –  {status}; not recorded, it will be retried next run")
                    if unavailable_streak >= MAX_UNAVAILABLE_IN_A_ROW:
                        stopped_reason = "rate limited"
                        log.error("  ⚠  Several pages in a row unavailable — Facebook is rate-limiting. Stopping.")
                        break
                    time.sleep(delay)
                    continue
                unavailable_streak = 0
                checked += 1
                with db.transaction(conn):
                    db.record_fb_activity(conn, fb_id, last_post, status)
                changed_ids += [r for (r,) in conn.execute("SELECT id FROM restaurants WHERE restaurant_id = ?",
                                                             (fb_id,))]
                if last_post:
                    dated += 1
                    days = (today - date.fromisoformat(last_post)).days
                    log.info(f"  ✓  last post {last_post} ({days} days ago)")
                else:
                    log.info(f"  –  {status.replace('_', ' ')}")
                time.sleep(delay * random.uniform(0.7, 1.3))
        except KeyboardInterrupt:
            log.warning("\n⚠  Interrupted — progress so far is saved.")

    log.info("=" * 60)
    log.info(f"  Post dates found : {dated} / {checked} checked")
    log.info("=" * 60)
    if stopped_reason:
        raise SystemExit(2)
    return {"checked": checked, "dated": dated, "changed_ids": changed_ids}


def run(conn: sqlite3.Connection, *, delay: float = DEFAULT_DELAY, limit: int | None = DEFAULT_LIMIT,
        city: str | None = None, retry_failed: bool = False, use_chrome: bool = False) -> dict:
    total, hits = conn.execute("SELECT COUNT(*), SUM(email != '') FROM fb_attempts").fetchone()
    if total:
        log.info(f"{total} Facebook pages visited before ({hits or 0} with email). "
                 "Pass --retry-failed to re-check the empty ones.")
    targets = select_targets(conn, city=city, retry_failed=retry_failed, limit=limit)

    log.info("=" * 60)
    log.info("  Facebook Email Scraper" + (f"  [city: {city}]" if city else ""))
    log.info(f"  Targets  : {len(targets)} Facebook pages to visit")
    log.info(f"  Delay    : {delay}s between pages")
    log.info("=" * 60)
    if not targets:
        log.info("Nothing to do. Use --retry-failed to re-attempt empty results.")
        return {"checked": 0, "filled": 0}

    checked = filled = unavailable_streak = 0
    stopped_reason = ""
    with Browser(use_chrome=use_chrome) as browser:
        tab_id = browser.pick_tab()
        log.info("Starting scrape.\n")
        try:
            for i, row in enumerate(targets, 1):
                fb_id = row["restaurant_id"].strip()
                log.info(f"[{i}/{len(targets)}] {row['name']}  (FB: {fb_id})")
                try:
                    email, status = browser.fetch_about_email(tab_id, fb_id)
                    if status == "unavailable":
                        log.info(f"  …  page unavailable (likely rate limiting) — pausing {UNAVAILABLE_PAUSE}s, then retrying once")
                        time.sleep(UNAVAILABLE_PAUSE)
                        email, status = browser.fetch_about_email(tab_id, fb_id)
                except LoginWallError as exc:
                    stopped_reason = str(exc)
                    log.error(f"  ⚠  {exc}\n  Stopping. Re-run later — it picks up from here.")
                    break
                if status in ("unavailable", "timeout"):
                    unavailable_streak += 1
                    log.info(f"  –  {status}; not recorded, it will be retried next run")
                    if unavailable_streak >= MAX_UNAVAILABLE_IN_A_ROW:
                        stopped_reason = "rate limited"
                        log.error("  ⚠  Several pages in a row unavailable — Facebook is rate-limiting. Stopping.")
                        break
                    time.sleep(delay)
                    continue
                unavailable_streak = 0
                checked += 1
                if email and text.email_problem(email):
                    log.info(f"  ✗  {email}: {text.email_problem(email)}")
                    email = ""
                with db.transaction(conn):
                    db.record_fb_attempt(conn, fb_id, email, status if status != "found" or email else "no_email")
                    bad = db.bad_reason(conn, email) if email else ""
                    if bad:
                        log.info(f"  ✗  {email}: not used ({bad})")
                        email = ""
                    if email:
                        db.set_email(conn, row["id"], email, "facebook")
                    if status in ("deleted", "age_gated"):
                        conn.execute("UPDATE restaurants SET social_status = ? WHERE id = ? AND social_status = ''",
                                     (status, row["id"]))
                if email:
                    filled += 1
                    log.info(f"  ✉  {email}")
                else:
                    log.info(f"  –  {status.replace('_', ' ')}")
                time.sleep(delay * random.uniform(0.7, 1.3))
        except KeyboardInterrupt:
            log.warning("\n⚠  Interrupted — progress so far is saved.")

    log.info("=" * 60)
    log.info(f"  Emails filled : {filled} / {checked} checked")
    log.info("=" * 60)
    if stopped_reason:
        raise SystemExit(2)
    return {"checked": checked, "filled": filled}
