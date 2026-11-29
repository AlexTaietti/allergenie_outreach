"""Extract emails from Facebook page About sections.

Launches a real Chromium (Playwright) — or, with --use-chrome, your installed
Google Chrome with your own profile and cookies — and drives it over the Chrome
DevTools Protocol. Because it's a real browser with a real fingerprint, Facebook
serves the full About page, including the email, as you'd see it manually.

For each scraped restaurant with a Facebook page id (`restaurant_id`) and no
email, it opens facebook.com/<id>/about and pulls the first email. Every visit
(hit or miss) is stored in `fb_attempts`, so re-runs skip it unless
--retry-failed is given.

LOGIN WALL: when Facebook rate-limits the session it shows a login form instead
of the About page. The scraper detects that, stops cleanly (progress is already
saved), and you can re-run later or try --use-chrome.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import shutil
import socket
import sqlite3
import subprocess
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from outreach import db

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_OK = True
except ImportError:  # optional dependency
    PLAYWRIGHT_OK = False

log = logging.getLogger("outreach.facebook")

DEFAULT_DELAY = 5.0   # seconds between pages — keep it human-speed
PAGE_TIMEOUT = 25     # seconds to wait for the About page to render
POLL_INTERVAL = 0.4

SKIP_DOMAINS = (
    "facebook.com", "fb.com", "sentry.io",
    "example.com", "domain.com", "fbcdn.net",
)

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")


class LoginWallError(Exception):
    """Facebook is showing a login wall — the session is being rate-limited."""


def extract_email(html: str) -> str:
    for m in EMAIL_RE.finditer(html):
        em = m.group(0).lower()
        if not any(d in em for d in SKIP_DOMAINS):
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

    def fetch_about_email(self, tab_id: str, fb_id: str) -> str:
        """Open facebook.com/<fb_id>/about, wait for the About section, return its email.

        Login-wall detection is content-based, not URL-based: vanity URLs pass
        through a /login redirect on the way, so the URL alone gives false positives.
        """
        import websocket  # websocket-client

        url = f"https://www.facebook.com/{fb_id}/about"
        email = ""
        try:
            ws = websocket.create_connection(self.ws_url(tab_id), timeout=10,
                                             origin=f"http://localhost:{self.port}")
        except Exception as exc:
            log.warning(f"  CDP connect error for {fb_id}: {exc}")
            return ""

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
                if (("Log in to Facebook" in text or "log_in_to_facebook" in html)
                        and "Contact and basic info" not in text
                        and "No contact info" not in text):
                    raise LoginWallError("Facebook is showing a login wall — being rate-limited.")
                if any(marker in text for marker in (
                        "Contact and basic info", "No contact info",
                        "Page not found", "This content isn")):
                    email = extract_email(html)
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
        return email


# ── Runner ───────────────────────────────────────────────────────────────────

def select_targets(conn: sqlite3.Connection, *, city: str | None = None,
                   retry_failed: bool = False, limit: int | None = None) -> list[sqlite3.Row]:
    attempted = ("SELECT fb_id FROM fb_attempts WHERE email != ''" if retry_failed
                 else "SELECT fb_id FROM fb_attempts")
    sql = (f"SELECT id, name, restaurant_id FROM restaurants "
           f"WHERE restaurant_id != '' AND email = '' AND detail_scraped_at IS NOT NULL "
           f"AND restaurant_id NOT IN ({attempted})")
    params: list = []
    if city:
        sql += " AND city = ? COLLATE NOCASE"
        params.append(city)
    sql += " ORDER BY id"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def run(conn: sqlite3.Connection, *, delay: float = DEFAULT_DELAY, limit: int | None = None,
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

    checked = filled = 0
    stopped_reason = ""
    with Browser(use_chrome=use_chrome) as browser:
        tab_id = browser.pick_tab()
        log.info("Starting scrape.\n")
        try:
            for i, row in enumerate(targets, 1):
                fb_id = row["restaurant_id"].strip()
                log.info(f"[{i}/{len(targets)}] {row['name']}  (FB: {fb_id})")
                try:
                    email = browser.fetch_about_email(tab_id, fb_id)
                except LoginWallError as exc:
                    stopped_reason = str(exc)
                    log.error(f"  ⚠  {exc}\n  Stopping. Re-run later — it picks up from here.")
                    break
                checked += 1
                with db.transaction(conn):
                    db.record_fb_attempt(conn, fb_id, email)
                    if email:
                        db.set_email(conn, row["id"], email, "facebook")
                if email:
                    filled += 1
                    log.info(f"  ✉  {email}")
                else:
                    log.info("  –  no email found")
                time.sleep(delay)
        except KeyboardInterrupt:
            log.warning("\n⚠  Interrupted — progress so far is saved.")

    log.info("=" * 60)
    log.info(f"  Emails filled : {filled} / {checked} checked")
    log.info("=" * 60)
    if stopped_reason:
        raise SystemExit(2)
    return {"checked": checked, "filled": filled}
