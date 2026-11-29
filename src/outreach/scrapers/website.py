"""Crawl restaurant websites for contact emails (and phone numbers).

For each restaurant with a website but no email:
  1. Fetch the homepage with plain HTTP (no JS)
  2. Extract emails/phones; stop early if hello@/info@ or any homepage email found
  3. Otherwise crawl same-domain links, contact/about pages first, up to --max-pages
  4. If plain HTTP is blocked (403) or the page is JS-only, retry it with Playwright
  5. Filter the collected emails down to the ones that look like the venue's own

Every crawled website is recorded in `website_attempts` (with what it found), so
re-runs skip it unless --retry-failed is given.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from outreach import db

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_OK = True
except ImportError:  # optional dependency
    PLAYWRIGHT_OK = False

log = logging.getLogger("outreach.website")

DEFAULT_DELAY = 0.0
DEFAULT_MAX_PAGES = 15
REQUEST_TIMEOUT = 15
# This many unreachable sites in a row means our connection is down, not the
# sites: stop without recording them, so they aren't written off as "no email".
MAX_CONSECUTIVE_UNREACHABLE = 10

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}

# Emails at these domains are not restaurant contacts
SKIP_EMAIL_DOMAINS = {
    "example.com", "domain.com", "sentry.io", "wixpress.com",
    "facebook.com", "fb.com", "instagram.com", "twitter.com",
    "google.com", "googleapis.com", "gstatic.com",
    "squarespace.com", "wordpress.com", "shopify.com",
    "mailchimp.com", "cloudflare.com",
}

# Don't follow links to these file types
SKIP_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".ico",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx",
    ".zip", ".tar", ".gz",
    ".mp3", ".mp4", ".avi", ".mov", ".wmv",
    ".css", ".js", ".json", ".xml", ".woff", ".woff2", ".ttf", ".eot",
}

# Popular email providers — keep these even when they don't match the website domain
ALLOWED_EMAIL_PROVIDERS = {
    "gmail.com", "googlemail.com",
    "yahoo.com", "yahoo.co.uk",
    "outlook.com", "hotmail.com", "hotmail.co.uk", "live.com", "live.co.uk", "msn.com",
    "icloud.com", "me.com", "mac.com",
    "aol.com",
    "protonmail.com", "proton.me",
    "btinternet.com", "btopenworld.com",
    "sky.com",
    "virginmedia.com",
    "talktalk.net",
    "mail.com",
    "zoho.com",
    "ymail.com",
    "gmx.com", "gmx.co.uk",
}

# Prioritise pages likely to have contact info
PRIORITY_KEYWORDS = {"contact", "about", "info", "team", "imprint", "impressum"}


def _domain(netloc: str) -> str:
    netloc = netloc.lower()
    return netloc[4:] if netloc.startswith("www.") else netloc


# ── Email extraction ─────────────────────────────────────────────────────────

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
CF_EMAIL_RE = re.compile(r'data-cfemail="([0-9a-fA-F]+)"')


def decode_cf_email(encoded: str) -> str:
    """Decode a Cloudflare-obfuscated email. The first 2 hex chars are the XOR key."""
    key = int(encoded[:2], 16)
    return "".join(chr(int(encoded[i:i + 2], 16) ^ key) for i in range(2, len(encoded), 2))


def extract_emails(html: str) -> set[str]:
    """Pull all email addresses from HTML, filtering out junk domains."""
    for m in CF_EMAIL_RE.finditer(html):
        try:
            html += f" {decode_cf_email(m.group(1))} "
        except Exception:
            pass

    text = html.replace("&#64;", "@").replace("&#x40;", "@").replace("[at]", "@")
    found = set()
    for m in EMAIL_RE.finditer(text):
        em = m.group(0).lower().rstrip(".")
        domain = em.split("@", 1)[1]
        if domain not in SKIP_EMAIL_DOMAINS and not em.endswith((".png", ".jpg")):
            found.add(em)
    return found


# ── Phone extraction ─────────────────────────────────────────────────────────

PHONE_RE = re.compile(
    r"""(?:(?:\+44\s?|0)            # +44 or leading 0
    (?:\d\s?){9,10})                # 9-10 digits with optional spaces
    """,
    re.VERBOSE,
)
TEL_HREF_RE = re.compile(r'href="tel:([^"]+)"', re.IGNORECASE)


def normalise_phone(raw: str) -> str:
    """Strip a phone string down to digits, normalise to 0xx format."""
    digits = re.sub(r"[^\d+]", "", raw)
    if digits.startswith("+44"):
        digits = "0" + digits[3:]
    if digits.startswith("44") and len(digits) == 12:
        digits = "0" + digits[2:]
    return digits


def extract_phones(html: str) -> set[str]:
    """Pull UK phone numbers from HTML, preferring tel: hrefs."""
    found = set()
    for m in TEL_HREF_RE.finditer(html):
        num = normalise_phone(m.group(1))
        if 10 <= len(num) <= 11 and num.startswith("0"):
            found.add(num)
    text = BeautifulSoup(html, "html.parser").get_text(" ")
    for m in PHONE_RE.finditer(text):
        num = normalise_phone(m.group(0))
        if 10 <= len(num) <= 11 and num.startswith("0"):
            found.add(num)
    return found


# ── Link discovery ───────────────────────────────────────────────────────────

def get_same_domain_links(html: str, base_url: str) -> list[str]:
    """Same-domain links from a page, deduplicated, contact/about pages first."""
    soup = BeautifulSoup(html, "html.parser")
    base_domain = _domain(urlparse(base_url).netloc)
    seen: set[str] = set()
    priority: list[str] = []
    normal: list[str] = []

    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        if href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        parsed = urlparse(urljoin(base_url, href))
        clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if parsed.query:
            clean += f"?{parsed.query}"
        if _domain(parsed.netloc) != base_domain:
            continue
        path_lower = parsed.path.lower()
        if any(path_lower.endswith(ext) for ext in SKIP_EXTENSIONS):
            continue
        if clean in seen:
            continue
        seen.add(clean)
        (priority if any(kw in path_lower for kw in PRIORITY_KEYWORDS) else normal).append(clean)

    return priority + normal


# ── Page fetching ────────────────────────────────────────────────────────────

def fetch_page(url: str, session: requests.Session) -> tuple[str, bool]:
    """Fetch a page with plain HTTP. Returns (html, needs_js)."""
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT, headers=HEADERS, allow_redirects=True)
        if resp.status_code == 403:
            return "", True
        if resp.status_code >= 400:
            return "", False
        html = resp.text
        if len(html) < 1500 and ("noscript" in html.lower() or "enable javascript" in html.lower()):
            return html, True
        return html, False
    except requests.RequestException as exc:
        log.debug(f"    Request failed for {url}: {exc}")
        return "", False


def fetch_page_js(url: str) -> str:
    """Fetch a page with Playwright (JS rendering). Returns HTML, or '' if unavailable."""
    if not PLAYWRIGHT_OK:
        return ""
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_extra_http_headers({
                "User-Agent": HEADERS["User-Agent"],
                "Accept-Language": "en-GB,en;q=0.9",
            })
            page.goto(url, wait_until="networkidle", timeout=20000)
            html = page.content()
            browser.close()
            return html
    except Exception as exc:
        log.debug(f"    Playwright failed for {url}: {exc}")
        return ""


# ── Site crawler ─────────────────────────────────────────────────────────────

def filter_emails(all_emails: set[str], website: str) -> set[str]:
    """Pick the emails that most likely belong to the venue."""
    if len(all_emails) <= 1:
        return set(all_emails)  # a single email on the whole site — keep it regardless

    hellos = {em for em in all_emails if em.startswith("hello@")}
    if hellos:
        return hellos
    infos = {em for em in all_emails if em.startswith("info@")}
    if infos:
        return infos

    site_domain = _domain(urlparse(website).netloc)
    site_parts = site_domain.split(".")
    site_base = site_parts[-2] if len(site_parts) >= 2 else site_domain

    def is_relevant(em: str) -> bool:
        local, em_domain = em.split("@", 1)
        em_parts = em_domain.split(".")
        em_base = em_parts[-2] if len(em_parts) >= 2 else em_domain
        return (em_domain == site_domain
                or em_domain.endswith(f".{site_domain}")
                or site_base in em_base or em_base in site_base
                or local in site_domain
                or em_domain in ALLOWED_EMAIL_PROVIDERS)

    return {em for em in all_emails if is_relevant(em)}


class CrawlResult(tuple):
    """(emails, phones) plus whether any page actually loaded."""
    reachable: bool = True


def crawl_site(website: str, max_pages: int = DEFAULT_MAX_PAGES,
               delay: float = DEFAULT_DELAY) -> CrawlResult:
    """Crawl one website. Returns (kept_emails, phones) with a .reachable flag."""
    if not website.startswith(("http://", "https://")):
        website = "https://" + website
    website = website.rstrip("/")

    all_emails: set[str] = set()
    all_phones: set[str] = set()
    visited: set[str] = set()
    to_visit = [website]
    used_js = False
    session = requests.Session()
    session.headers.update(HEADERS)
    pages_crawled = 0
    pages_loaded = 0

    while to_visit and pages_crawled < max_pages:
        url = to_visit.pop(0)
        if url in visited:
            continue
        visited.add(url)
        log.debug(f"    [{pages_crawled + 1}/{max_pages}] {url}")

        html, needs_js = fetch_page(url, session)
        if needs_js and not used_js:
            log.info(f"    JS required, switching to Playwright for {url}")
            html = fetch_page_js(url)
            if html:
                used_js = True
        pages_crawled += 1
        if not html:
            continue
        pages_loaded += 1

        all_emails |= extract_emails(html)
        all_phones |= extract_phones(html)

        if any(em.startswith(("hello@", "info@")) for em in all_emails):
            break
        if pages_crawled == 1 and all_emails:
            break
        if pages_crawled == 1:
            to_visit.extend(l for l in get_same_domain_links(html, url) if l not in visited)
        if pages_crawled < max_pages and delay > 0:
            time.sleep(delay)

    kept = filter_emails(all_emails, website)
    for em in sorted(all_emails - kept):
        log.info(f"    ✗ discarded: {em}")
    result = CrawlResult((kept, all_phones))
    result.reachable = pages_loaded > 0
    return result


# ── Runner ───────────────────────────────────────────────────────────────────

def select_targets(conn: sqlite3.Connection, *, city: str | None = None,
                   retry_failed: bool = False, fill_phones: bool = False,
                   limit: int | None = None) -> list[sqlite3.Row]:
    sql = "SELECT id, name, website, email, phone FROM restaurants WHERE website != ''"
    params: list = []
    sql += " AND phone = ''" if fill_phones else " AND email = ''"
    if city:
        sql += " AND city = ? COLLATE NOCASE"
        params.append(city)
    sql += " ORDER BY id"
    rows = conn.execute(sql, params).fetchall()

    if fill_phones:
        targets = rows  # --fill-phones ignores previous attempts
    else:
        if retry_failed:
            skip = {r[0] for r in conn.execute(
                "SELECT url_key FROM website_attempts WHERE emails != '[]'")}
        else:
            skip = {r[0] for r in conn.execute("SELECT url_key FROM website_attempts")}
        targets = [r for r in rows if db.website_key(r["website"]) not in skip]

    # Several restaurants (chains) can share one website: crawl it once.
    seen, unique = set(), []
    for r in targets:
        key = db.website_key(r["website"])
        if key not in seen:
            seen.add(key)
            unique.append(r)
    return unique[:limit] if limit else unique


def _apply_result(conn: sqlite3.Connection, website: str, emails: list[str],
                  phones: list[str]) -> int:
    """Record the attempt and fill every row with this website. Returns rows given an email."""
    key = db.website_key(website)
    filled = 0
    with db.transaction(conn):
        db.record_website_attempt(conn, website, emails, phones)
        for row in conn.execute("SELECT id, website, email, phone FROM restaurants WHERE website != ''"
                                " AND (email = '' OR phone = '') AND website LIKE ?",
                                (f"%{key.split('/')[0]}%",)).fetchall():
            if db.website_key(row["website"]) != key:
                continue
            if emails and not row["email"]:
                db.set_email(conn, row["id"], emails[0], "website")
                filled += 1
            if phones and not row["phone"]:
                conn.execute("UPDATE restaurants SET phone = ?, updated_at = ? WHERE id = ?",
                             (phones[0], db.now(), row["id"]))
    return filled


def run(conn: sqlite3.Connection, *, limit: int | None = None,
        max_pages: int = DEFAULT_MAX_PAGES, delay: float = DEFAULT_DELAY,
        city: str | None = None, retry_failed: bool = False, test: bool = False,
        fill_phones: bool = False, workers: int = 1) -> dict:
    attempts = conn.execute("SELECT COUNT(*), SUM(emails != '[]') FROM website_attempts").fetchone()
    if attempts[0] and not test:
        log.info(f"{attempts[0]} websites crawled before ({attempts[1] or 0} with email). "
                 "Pass --retry-failed to re-check the empty ones.")

    targets = select_targets(conn, city=city, retry_failed=retry_failed,
                             fill_phones=fill_phones, limit=limit)
    tags = "".join([
        "  [TEST MODE]" if test else "", "  [FILL PHONES]" if fill_phones else "",
        f"  [city: {city}]" if city else "",
    ])
    log.info("=" * 60)
    log.info("  Website Email Crawler" + tags)
    log.info(f"  Targets   : {len(targets)} websites to crawl")
    log.info(f"  Max pages : {max_pages} per site")
    log.info(f"  Delay     : {delay}s between page fetches")
    log.info(f"  Workers   : {workers}")
    log.info(f"  Playwright: {'available' if PLAYWRIGHT_OK else 'not installed (JS-only sites skipped)'}")
    log.info("=" * 60)
    if not targets:
        log.info("Nothing to do. Use --retry-failed to re-attempt empty results.")
        return {"checked": 0, "with_email": 0}

    checked = with_email = 0
    unreachable: list[sqlite3.Row] = []  # consecutive, not yet recorded

    class NetworkDown(Exception):
        pass

    def handle(n: int, row: sqlite3.Row, result) -> None:
        nonlocal checked, with_email
        emails, phones = result
        if not getattr(result, "reachable", True) and not test:
            unreachable.append(row)
            log.info(f"[{n}/{len(targets)}] {row['name']}  ({row['website']})\n  ✗  unreachable")
            if len(unreachable) >= MAX_CONSECUTIVE_UNREACHABLE:
                raise NetworkDown()
            return
        for dead in unreachable:  # the network is fine — those sites really are down
            _apply_result(conn, dead["website"].strip(), [], [])
        checked += len(unreachable) + 1
        unreachable.clear()
        email_list, phone_list = sorted(emails), sorted(phones)
        prefix = f"[{n}/{len(targets)}] {row['name']}  ({row['website']})"
        if email_list:
            with_email += 1
            log.info(f"{prefix}\n  ✉  {', '.join(email_list)}")
        elif phone_list:
            log.info(f"{prefix}\n  ☎  {', '.join(phone_list)}")
        else:
            log.info(f"{prefix}\n  –  no email or phone found")
        if test:
            print("\t".join([row["name"], row["website"], ", ".join(email_list) or "-",
                             ", ".join(phone_list) or "-"]))
            return
        _apply_result(conn, row["website"].strip(), email_list, phone_list)

    def safe_crawl(row: sqlite3.Row):
        try:
            return crawl_site(row["website"].strip(), max_pages, delay)
        except Exception as exc:  # one bad site must not stop the run
            log.warning(f"  Error crawling {row['website']}: {exc}")
            return set(), set()

    try:
        if workers <= 1:
            for n, row in enumerate(targets, 1):
                handle(n, row, safe_crawl(row))
        else:
            # Crawl in threads; all database writes stay on this thread.
            pool = ThreadPoolExecutor(max_workers=workers)
            futures = {pool.submit(safe_crawl, row): row for row in targets}
            try:
                for n, fut in enumerate(as_completed(futures), 1):
                    handle(n, futures[fut], fut.result())
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
    except KeyboardInterrupt:
        log.warning("\n⚠  Interrupted — progress so far is saved.")
    except NetworkDown:
        log.error(f"\n⚠  {MAX_CONSECUTIVE_UNREACHABLE} sites in a row were unreachable — is the "
                  "network down? Stopping; those sites were not marked as crawled.")
        unreachable.clear()
    for dead in unreachable:  # a short unreachable streak at the very end
        _apply_result(conn, dead["website"].strip(), [], [])
        checked += 1

    log.info("=" * 60)
    log.info(f"  Sites with email : {with_email} / {checked} checked")
    log.info("=" * 60)
    return {"checked": checked, "with_email": with_email}


def candidate_emails(conn: sqlite3.Connection, website: str) -> list[str]:
    """Every email the crawler kept for this website (the row only stores the first)."""
    row = conn.execute("SELECT emails FROM website_attempts WHERE url_key = ?",
                       (db.website_key(website),)).fetchone()
    return json.loads(row["emails"]) if row else []
