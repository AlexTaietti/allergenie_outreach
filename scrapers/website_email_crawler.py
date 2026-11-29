#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════╗
║         Website Email Crawler                                ║
║  Crawls restaurant websites to harvest email addresses       ║
║  Input:   data/foodyas_uk_restaurants.csv  (or --csv path)   ║
║  Output:  updates email column in-place                      ║
║  Log:     data/website_email_crawler.log                     ║
╚══════════════════════════════════════════════════════════════╝

HOW IT WORKS:
  For each restaurant that has a website but no email:
    1. Fetch the homepage with a plain HTTP request (no JS)
    2. Collect all same-domain links from the page
    3. Extract emails from the homepage
    4. Crawl each discovered link (breadth-first, same domain only)
       collecting emails from every page
    5. If plain HTTP gets blocked (403/captcha), retry with Playwright
    6. All found emails are stored (filtering happens later)

USAGE:
  python3 scrapers/website_email_crawler.py
  python3 scrapers/website_email_crawler.py --csv my_file.csv
  python3 scrapers/website_email_crawler.py --limit 50
  python3 scrapers/website_email_crawler.py --max-pages 10      # max pages per site (default 15)
  python3 scrapers/website_email_crawler.py --delay 2            # seconds between requests (default 1.5)
  python3 scrapers/website_email_crawler.py --retry-failed       # re-attempt sites that found nothing
  python3 scrapers/website_email_crawler.py --test               # dry run: print emails to stdout, don't touch CSV or attempts
  python3 scrapers/website_email_crawler.py --workers 5          # concurrent sites (default 1)

RESUME:
  Attempted websites are tracked in data/website_email_attempts.json.
  Re-running skips already-attempted sites automatically.
"""

import csv
import json
import logging
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_OK = True
except ImportError:
    PLAYWRIGHT_OK = False

# ── Configuration ─────────────────────────────────────────────────────────────
PROJECT_ROOT   = str(Path(__file__).resolve().parent.parent)
CSV_FILE       = f"{PROJECT_ROOT}/data/foodyas_uk_restaurants.csv"
ATTEMPTS_FILE  = f"{PROJECT_ROOT}/data/website_email_attempts.json"
LOG_FILE       = f"{PROJECT_ROOT}/data/website_email_crawler.log"
DEFAULT_DELAY  = 0
DEFAULT_MAX_PAGES = 15
REQUEST_TIMEOUT   = 15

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

# Prioritize pages likely to have contact info
PRIORITY_KEYWORDS = {"contact", "about", "info", "team", "imprint", "impressum"}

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


# ── Email extraction ─────────────────────────────────────────────────────────

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
CF_EMAIL_RE = re.compile(r'data-cfemail="([0-9a-fA-F]+)"')


def decode_cf_email(encoded: str) -> str:
    """Decode a Cloudflare-obfuscated email. The first 2 hex chars are the XOR key."""
    key = int(encoded[:2], 16)
    return "".join(chr(int(encoded[i:i+2], 16) ^ key) for i in range(2, len(encoded), 2))


def extract_emails(html: str) -> set[str]:
    """Pull all email addresses from HTML, filtering out junk domains."""
    # Decode Cloudflare email protection
    for m in CF_EMAIL_RE.finditer(html):
        try:
            decoded = decode_cf_email(m.group(1))
            html += f" {decoded} "
        except Exception:
            pass

    # Also decode mailto: links and common HTML entities
    text = html.replace("&#64;", "@").replace("&#x40;", "@").replace("[at]", "@")
    found = set()
    for m in EMAIL_RE.finditer(text):
        em = m.group(0).lower().rstrip(".")
        domain = em.split("@", 1)[1]
        if domain not in SKIP_EMAIL_DOMAINS and not em.endswith(".png") and not em.endswith(".jpg"):
            found.add(em)
    return found


# ── Phone extraction ─────────────────────────────────────────────────────────

# UK phone patterns: +44, 0xx, (0xx), with various separators
PHONE_RE = re.compile(
    r"""(?:(?:\+44\s?|0)            # +44 or leading 0
    (?:\d\s?){9,10})                # 9-10 digits with optional spaces
    """,
    re.VERBOSE,
)

# tel: href often has the cleanest number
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

    # tel: links first — most reliable
    for m in TEL_HREF_RE.finditer(html):
        num = normalise_phone(m.group(1))
        if 10 <= len(num) <= 11 and num.startswith("0"):
            found.add(num)

    # Then regex over visible text
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ")
    for m in PHONE_RE.finditer(text):
        num = normalise_phone(m.group(0))
        if 10 <= len(num) <= 11 and num.startswith("0"):
            found.add(num)

    return found


# ── Link discovery ───────────────────────────────────────────────────────────

def get_same_domain_links(html: str, base_url: str) -> list[str]:
    """
    Extract all links from HTML that belong to the same domain as base_url.
    Returns deduplicated list, with priority pages (contact, about) first.
    """
    soup = BeautifulSoup(html, "html.parser")
    base_parsed = urlparse(base_url)
    base_domain = base_parsed.netloc.lower().lstrip("www.")

    seen = set()
    priority = []
    normal = []

    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        if href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue

        full_url = urljoin(base_url, href)
        parsed = urlparse(full_url)

        # Strip fragments, keep path + query
        clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if parsed.query:
            clean += f"?{parsed.query}"

        link_domain = parsed.netloc.lower().lstrip("www.")
        if link_domain != base_domain:
            continue

        # Skip binary/asset files
        path_lower = parsed.path.lower()
        if any(path_lower.endswith(ext) for ext in SKIP_EXTENSIONS):
            continue

        if clean in seen:
            continue
        seen.add(clean)

        # Prioritize contact/about pages
        if any(kw in path_lower for kw in PRIORITY_KEYWORDS):
            priority.append(clean)
        else:
            normal.append(clean)

    return priority + normal


# ── Page fetching ────────────────────────────────────────────────────────────

def fetch_page(url: str, session: requests.Session) -> tuple[str, bool]:
    """
    Fetch a page with plain HTTP. Returns (html, needs_js).
    needs_js is True if the response suggests JS rendering is required.
    """
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT, headers=HEADERS,
                           allow_redirects=True)
        if resp.status_code == 403:
            return "", True
        if resp.status_code >= 400:
            return "", False
        html = resp.text
        # Detect JS-only pages (common SPA patterns)
        if len(html) < 1500 and ("noscript" in html.lower() or "enable javascript" in html.lower()):
            return html, True
        return html, False
    except requests.RequestException as exc:
        log.debug(f"    Request failed for {url}: {exc}")
        return "", False


def fetch_page_js(url: str) -> str:
    """Fetch a page with Playwright (JS rendering). Returns HTML."""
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

def crawl_site(website: str, max_pages: int, delay: float) -> tuple[set[str], set[str]]:
    """
    Crawl a restaurant website collecting emails and phone numbers.
    Returns (emails, phones).
    """
    # Normalize the starting URL
    if not website.startswith(("http://", "https://")):
        website = "https://" + website
    website = website.rstrip("/")

    all_emails = set()
    all_phones = set()
    visited = set()
    to_visit = [website]
    used_js = False

    session = requests.Session()
    session.headers.update(HEADERS)

    pages_crawled = 0

    while to_visit and pages_crawled < max_pages:
        url = to_visit.pop(0)
        if url in visited:
            continue
        visited.add(url)

        log.info(f"    [{pages_crawled+1}/{max_pages}] {url}")

        html, needs_js = fetch_page(url, session)

        # If first page needs JS, switch to Playwright for it
        if needs_js and not used_js:
            log.info(f"    JS required, switching to Playwright for {url}")
            html = fetch_page_js(url)
            if html:
                used_js = True

        pages_crawled += 1

        if not html:
            continue

        # Extract emails and phones from this page
        page_emails = extract_emails(html)
        page_phones = extract_phones(html)
        if page_emails:
            all_emails.update(page_emails)
            log.info(f"    Found {len(page_emails)} email(s) on {urlparse(url).path or '/'}")
        if page_phones:
            all_phones.update(page_phones)
            log.info(f"    Found {len(page_phones)} phone(s) on {urlparse(url).path or '/'}")

        # Stop early if we already have a hello@ or info@
        if any(em.startswith(("hello@", "info@")) for em in all_emails):
            break

        # If we found any email on the homepage, no need to keep crawling
        if pages_crawled == 1 and all_emails:
            break

        # Discover new links from homepage
        if pages_crawled == 1:
            # From homepage, grab all same-domain links
            new_links = get_same_domain_links(html, url)
            for link in new_links:
                if link not in visited:
                    to_visit.append(link)

        if pages_crawled < max_pages and delay > 0:
            time.sleep(delay)

    # Filter emails
    site_domain = urlparse(website).netloc.lower().lstrip("www.")
    site_base = site_domain.split(".")[-2] if len(site_domain.split(".")) >= 2 else site_domain

    def is_relevant(em):
        """Keep if domain matches site, overlaps partially, is a known provider,
        or the local part (inbox name) appears in the site domain."""
        local, em_domain = em.split("@", 1)
        em_base = em_domain.split(".")[-2] if len(em_domain.split(".")) >= 2 else em_domain
        return (em_domain == site_domain
                or em_domain.endswith(f".{site_domain}")
                or site_base in em_base or em_base in site_base
                or local in site_domain
                or em_domain in ALLOWED_EMAIL_PROVIDERS)

    if len(all_emails) == 1:
        # Single email on the whole site — keep it regardless
        kept = all_emails
    else:
        # Multiple emails: prefer hello@, then info@, then any relevant email
        hellos = {em for em in all_emails if em.startswith("hello@")}
        if hellos:
            kept = hellos
        else:
            infos = {em for em in all_emails if em.startswith("info@")}
            kept = infos if infos else {em for em in all_emails if is_relevant(em)}

    discarded = all_emails - kept
    for em in sorted(discarded):
        log.info(f"    ✗ discarded: {em}")

    return kept, all_phones


# ── Attempts log ──────────────────────────────────────────────────────────────

def load_attempts() -> dict:
    """Returns {website: [list_of_emails] or []} for all previously tried sites."""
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
    max_pages    = DEFAULT_MAX_PAGES
    limit        = None
    retry_failed = "--retry-failed" in args
    test_mode    = "--test" in args
    fill_phones  = "--fill-phones" in args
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

    if "--max-pages" in args:
        idx = args.index("--max-pages")
        try:
            max_pages = int(args[idx + 1])
        except (IndexError, ValueError):
            log.error("--max-pages requires an integer"); sys.exit(1)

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

    if not test_mode and attempts:
        log.info(f"Loaded {len(attempts)} previously-attempted websites "
                 f"({sum(1 for v in attempts.values() if v)} with email, "
                 f"{sum(1 for v in attempts.values() if not v)} empty). "
                 f"Pass --retry-failed to re-check empty ones.")

    # Normalize website for comparison
    def norm_url(w):
        w = w.strip().rstrip("/")
        if w.startswith("http://"):
            w = w[7:]
        if w.startswith("https://"):
            w = w[8:]
        return w.lower()

    attempted_normalized = set() if test_mode else {norm_url(k) for k in attempts}

    if fill_phones:
        # Target rows that have a website but no phone number
        targets = [
            (i, r) for i, r in enumerate(rows)
            if r.get("website", "").strip()
            and not r.get("phone", "").strip()
            and (city_filter is None or r.get("city", "").strip().lower() == city_filter)
        ]
    else:
        targets = [
            (i, r) for i, r in enumerate(rows)
            if r.get("website", "").strip()
            and not r.get("email", "").strip()
            and norm_url(r["website"]) not in attempted_normalized
            and (city_filter is None or r.get("city", "").strip().lower() == city_filter)
        ]

    if limit:
        targets = targets[:limit]

    log.info("=" * 60)
    mode_tags = ""
    if test_mode:    mode_tags += "  [TEST MODE]"
    if fill_phones:  mode_tags += "  [FILL PHONES]"
    if city_filter:  mode_tags += f"  [city: {city_filter}]"
    log.info("  Website Email Crawler" + mode_tags)
    log.info(f"  CSV       : {csv_path}  ({len(rows)} rows)")
    log.info(f"  Targets   : {len(targets)} websites to crawl")
    log.info(f"  Max pages : {max_pages} per site")
    log.info(f"  Delay     : {delay}s between page fetches")
    log.info("=" * 60)

    if not targets:
        log.info("Nothing to do. Use --retry-failed to re-attempt empty results.")
        return

    filled  = 0
    checked = 0

    try:
        for i, (row_idx, row) in enumerate(targets, 1):
            website = row["website"].strip()
            name    = row.get("name", website)

            log.info(f"[{i}/{len(targets)}] {name}  ({website})")

            try:
                emails, phones = crawl_site(website, max_pages, delay)
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                log.warning(f"  Error crawling {website}: {exc}")
                emails, phones = set(), set()

            email_list = sorted(emails)
            phone_list = sorted(phones)
            checked += 1

            if email_list or phone_list:
                filled += 1
                parts = [name, website]
                parts.append(', '.join(email_list) if email_list else '-')
                parts.append(', '.join(phone_list) if phone_list else '-')
                print('\t'.join(parts))

            if test_mode:
                continue

            attempts[website] = email_list
            if email_list:
                rows[row_idx]["email"] = email_list[0]
            if phone_list and not row.get("phone", "").strip():
                rows[row_idx]["phone"] = phone_list[0]
            if not email_list and not phone_list:
                log.info(f"  –  no email or phone found")

            if checked % 10 == 0:
                save_csv(csv_path, rows, fields)
                save_attempts(attempts)
                log.info(f"  Checkpoint: {filled} emails from {checked} sites")

    except KeyboardInterrupt:
        log.warning("\n⚠  Interrupted — saving progress...")

    finally:
        if not test_mode:
            save_csv(csv_path, rows, fields)
            save_attempts(attempts)
        log.info("=" * 60)
        log.info(f"  Sites with email : {filled} / {checked} checked")
        log.info("=" * 60)


if __name__ == "__main__":
    main()
