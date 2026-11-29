#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════╗
║         Foodyas.com UK Restaurant Scraper                    ║
║  Scrapes all food businesses listed on foodyas.com/GB        ║
║  Output:  data/foodyas_uk_restaurants.csv                     ║
║  Log:     data/foodyas_scraper.log                            ║
╚══════════════════════════════════════════════════════════════╝

SITE STRUCTURE (verified from live HTML):

  CITY INDEX  (A–Z tabs + pagination):
    /GB/cities/A      → lists towns starting with A
    /GB/cities/A/2    → page 2 of towns starting with A

    City link format: /GB/CityName/ShortID
      ShortID = small integer, 4–8 digits

  CITY LISTING PAGE:
    /GB/CityName/ShortCityID          → page 1 of restaurants
    /GB/CityName/ShortCityID/2        → page 2 … etc.

    Restaurant card links: /GB/CityName/LongFBID/Slug
      LongFBID = long Facebook page ID, ≥ 9 digits

  RESTAURANT DETAIL PAGE:
    Fields: name, address, phone, website, facebook, instagram,
            opening_hours, category, description

HOW TO RUN:

  # Full scrape (city discovery + detail pages):
  python3 scrapers/foodyas_scraper.py

  # Test a single restaurant:
  python3 scrapers/foodyas_scraper.py --demo "https://www.foodyas.com/GB/Aberdeen/257391867673665/The-Ashvale"

  # Scrape a single city only:
  python3 scrapers/foodyas_scraper.py --city London
  python3 scrapers/foodyas_scraper.py --city "Aberdeen"

  # Populate email column from each restaurant's own website:
  python3 scrapers/foodyas_scraper.py --fill-emails-web
  python3 scrapers/foodyas_scraper.py --fill-emails-web --csv path/to/file.csv
  python3 scrapers/foodyas_scraper.py --fill-emails-web --workers 10   # default 5
  python3 scrapers/foodyas_scraper.py --fill-emails-web --retry-failed # re-check sites that previously had no email
  python3 scrapers/foodyas_scraper.py --fill-emails-web --overwrite    # re-check rows that already have email

RESUME: Re-run at any time — progress is tracked in:
  data/foodyas_progress.json    (detail pages already scraped)
  data/foodyas_listings_cache.json  (city+listing discovery)
"""

import csv
import json
import logging
import re
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urljoin

import requests
from bs4 import BeautifulSoup

# ── Configuration ─────────────────────────────────────────────────────────────
PROJECT_ROOT    = str(Path(__file__).resolve().parent.parent)
BASE_URL        = "https://www.foodyas.com"
COUNTRY_CODE    = "GB"
OUTPUT_FILE     = f"{PROJECT_ROOT}/data/foodyas_uk_restaurants.csv"
PROGRESS_FILE   = f"{PROJECT_ROOT}/data/foodyas_progress.json"
LISTINGS_CACHE  = f"{PROJECT_ROOT}/data/foodyas_listings_cache.json"
WEB_ATTEMPTS    = f"{PROJECT_ROOT}/data/foodyas_web_attempts.json"   # websites already tried (hit or miss)
LOG_FILE        = f"{PROJECT_ROOT}/data/foodyas_scraper.log"
DELAY           = 2.5   # seconds between requests

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/123.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-GB,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Referer": "https://www.foodyas.com/",
}

CSV_FIELDS = [
    "name", "city", "category", "address", "phone",
    "website", "facebook", "instagram", "email",
    "opening_hours", "description", "restaurant_id", "foodyas_url",
    "contacted",
]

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

# ── Shared requests session ───────────────────────────────────────────────────
session = requests.Session()
session.headers.update(HEADERS)


# ── HTTP helper ───────────────────────────────────────────────────────────────
def get_page(url: str, retries: int = 3):
    """Fetch URL and return BeautifulSoup, or None on failure/404."""
    for attempt in range(1, retries + 1):
        try:
            resp = session.get(url, timeout=20)
            if resp.status_code == 404:
                log.debug(f"404: {url}")
                return None
            resp.raise_for_status()
            return BeautifulSoup(resp.text, "html.parser")
        except requests.RequestException as exc:
            wait = DELAY * attempt * 2
            log.warning(f"[{attempt}/{retries}] {url} → {exc}  (retry in {wait:.0f}s)")
            time.sleep(wait)
    log.error(f"Giving up on: {url}")
    return None


# ── URL classifiers ───────────────────────────────────────────────────────────
def _is_city_link(parts: list[str]) -> bool:
    return (
        len(parts) == 3
        and parts[0] == COUNTRY_CODE
        and parts[1] not in ("cities", "country", "city")
        and parts[2].isdigit()
        and 4 <= len(parts[2]) <= 8
    )


def _is_restaurant_link(parts: list[str]) -> bool:
    return (
        len(parts) == 4
        and len(parts[0]) == 2
        and parts[2].isdigit()
        and len(parts[2]) >= 9
        and bool(parts[3])
    )


# ── Step 1: Discover all UK cities via A–Z index ──────────────────────────────
def get_all_city_urls() -> list[dict]:
    cities, seen = [], set()

    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        page_num = 1
        while True:
            url = (
                f"{BASE_URL}/{COUNTRY_CODE}/cities/{letter}" if page_num == 1
                else f"{BASE_URL}/{COUNTRY_CODE}/cities/{letter}/{page_num}"
            )
            log.info(f"City index [{letter}] page {page_num}: {url}")
            soup = get_page(url)
            if not soup:
                break
            time.sleep(DELAY)

            count = 0
            for a in soup.find_all("a", href=True):
                href = a["href"].strip()
                parts = href.strip("/").split("/")
                if _is_city_link(parts) and href not in seen:
                    seen.add(href)
                    city_name = unquote(parts[1]).replace("-", " ").replace("+", " ")
                    cities.append({
                        "city":    city_name,
                        "city_id": parts[2],
                        "url":     urljoin(BASE_URL, href),
                    })
                    count += 1

            log.info(f"  +{count} cities (total so far: {len(cities)})")

            has_next = any(
                "next" in a.get_text(strip=True).lower()
                for a in soup.find_all("a", href=True)
            )
            if not has_next or count == 0:
                break
            page_num += 1

    log.info(f"Total UK cities/towns discovered: {len(cities)}")
    return cities


# ── Step 2: Get restaurant stubs from a city listing page ─────────────────────
def get_listings_from_city(city: dict) -> list[dict]:
    listings, seen_urls = [], set()
    city_name = city["city"]
    city_base = city["url"]
    page_num  = 1

    while True:
        page_url = (
            city_base if page_num == 1
            else f"{city_base}/{page_num}"
        )
        log.info(f"  [{city_name}] page {page_num}: {page_url}")
        soup = get_page(page_url)
        if not soup:
            break
        time.sleep(DELAY)

        count = 0
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            parts = href.strip("/").split("/")
            if _is_restaurant_link(parts):
                full_url = urljoin(BASE_URL, href)
                if full_url not in seen_urls:
                    seen_urls.add(full_url)
                    rest_name = (
                        unquote(parts[3])
                        .replace("-", " ")
                        .replace("+", " ")
                        .title()
                    )
                    listings.append({
                        "name":          rest_name,
                        "city":          city_name,
                        "restaurant_id": parts[2],
                        "foodyas_url":   full_url,
                    })
                    count += 1

        log.info(f"    +{count} listings (city total: {len(listings)})")

        has_next = any(
            "next" in a.get_text(strip=True).lower()
            for a in soup.find_all("a", href=True)
        )
        if count == 0 or not has_next:
            break
        page_num += 1

    return listings


# ── Step 3: Scrape a restaurant detail page ───────────────────────────────────
def scrape_detail(listing: dict) -> dict:
    soup = get_page(listing["foodyas_url"])
    if not soup:
        return listing
    time.sleep(DELAY)

    info = dict(listing)

    # ── Name ──────────────────────────────────────────────────────────────────
    h1 = soup.find("h1")
    if h1:
        info["name"] = h1.get_text(strip=True).title()
    else:
        og_title = soup.find("meta", property="og:title")
        if og_title and og_title.get("content"):
            raw = og_title["content"].strip()
            raw = re.sub(r"\s*\(\d{4}\)\s*$", "", raw)
            raw = re.sub(r",\s*\d.*$", "", raw).strip()
            info["name"] = raw

    # ── Address ───────────────────────────────────────────────────────────────
    addr_tag = soup.find(attrs={"itemprop": "streetAddress"})
    if addr_tag:
        info["address"] = addr_tag.get_text(" ", strip=True)
    else:
        for h in soup.find_all(["h2", "h3"], string=re.compile(r"^address$", re.I)):
            parts = []
            for sibling in h.next_siblings:
                if hasattr(sibling, "name") and sibling.name in ("h2", "h3", "h4"):
                    break
                txt = (sibling.get_text(" ", strip=True)
                       if hasattr(sibling, "get_text") else str(sibling).strip())
                if txt:
                    parts.append(txt)
            addr = ", ".join(p for p in parts if p)
            if addr:
                info["address"] = addr
            break

    # ── Phone ─────────────────────────────────────────────────────────────────
    tel_link = soup.find("a", href=re.compile(r"^tel:", re.I))
    if tel_link:
        info["phone"] = tel_link["href"].replace("tel:", "").strip()

    # ── Website ───────────────────────────────────────────────────────────────
    skip_domains = (
        "foodyas.com", "facebook.com", "graph.facebook.com",
        "google.com", "twitter.com", "linkedin.com",
        "pinterest.com", "reddit.com", "whatsapp.com",
        "telegram.org", "getclicky.com",
    )
    for a in soup.find_all("a", href=re.compile(r"^https?://", re.I)):
        href = a["href"]
        if not any(d in href for d in skip_domains):
            info["website"] = href
            break

    # ── Facebook URL ──────────────────────────────────────────────────────────
    fb_img = soup.find("img", src=re.compile(r"graph\.facebook\.com/(\d+)/picture"))
    if fb_img:
        m = re.search(r"graph\.facebook\.com/(\d+)/picture", fb_img["src"])
        if m:
            info["facebook"] = f"https://www.facebook.com/{m.group(1)}/"

    # ── Instagram ─────────────────────────────────────────────────────────────
    for a in soup.find_all("a", href=re.compile(r"instagram\.com/", re.I)):
        href = a["href"].strip().rstrip("/")
        parts = [p for p in href.split("/") if p and "instagram.com" not in p]
        if parts and not parts[0].startswith(("p", "reel", "explore", "stories")):
            info["instagram"] = href
            break

    # ── Email (directly from the foodyas page) ────────────────────────────────
    for a in soup.find_all("a", href=re.compile(r"^mailto:", re.I)):
        em = a["href"][7:].split("?")[0].strip().lower()
        if em and "@" in em and not any(d in em for d in _SKIP_EMAIL_DOMAINS):
            info["email"] = em
            break

    # ── Opening Hours ─────────────────────────────────────────────────────────
    for h in soup.find_all(["h2", "h3"], string=re.compile(r"opening hours", re.I)):
        tbl = h.find_next("table")
        if tbl:
            rows = []
            for tr in tbl.find_all("tr"):
                cells = [td.get_text(strip=True) for td in tr.find_all(["td", "th"])]
                if len(cells) >= 2:
                    rows.append(f"{cells[0]}: {cells[1]}")
                elif cells:
                    rows.append(cells[0])
            if rows:
                info["opening_hours"] = " | ".join(rows)
        break

    # ── Category ──────────────────────────────────────────────────────────────
    for a in soup.find_all("a", href=re.compile(r"/genre/", re.I)):
        info["category"] = a.get_text(strip=True)
        break

    # ── Description ───────────────────────────────────────────────────────────
    og_desc = soup.find("meta", property="og:description")
    if og_desc and og_desc.get("content"):
        info["description"] = og_desc["content"].strip()
    else:
        meta_desc = soup.find("meta", attrs={"name": "description"})
        if meta_desc and meta_desc.get("content"):
            info["description"] = meta_desc["content"].strip()

    return info


# ── Progress / CSV helpers ────────────────────────────────────────────────────
def load_progress() -> set:
    if Path(PROGRESS_FILE).exists():
        with open(PROGRESS_FILE, encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_progress(done_urls: set):
    with open(PROGRESS_FILE, "w", encoding="utf-8") as f:
        json.dump(list(done_urls), f)


def write_csv(records: list[dict]):
    with open(OUTPUT_FILE, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)


def load_web_attempts() -> set:
    """Load the set of website URLs we have already attempted (hit or miss)."""
    if Path(WEB_ATTEMPTS).exists():
        with open(WEB_ATTEMPTS, encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_web_attempts(attempted: set):
    with open(WEB_ATTEMPTS, "w", encoding="utf-8") as f:
        json.dump(sorted(attempted), f, indent=2)


# ── Demo mode ─────────────────────────────────────────────────────────────────
def demo_single(url: str):
    """Scrape and pretty-print one restaurant URL. Good for testing selectors."""
    log.info("=== DEMO: scraping single restaurant ===")
    parts = url.replace(BASE_URL, "").strip("/").split("/")
    stub = {
        "name":          unquote(parts[3]).replace("-", " ").title() if len(parts) >= 4 else "Unknown",
        "city":          unquote(parts[1]).replace("-", " ")         if len(parts) >= 2 else "Unknown",
        "restaurant_id": parts[2]                                    if len(parts) >= 3 else "",
        "foodyas_url":   url,
    }
    result = scrape_detail(stub)
    print("\n" + "=" * 60)
    print("SCRAPED RESULT:")
    print("=" * 60)
    for k, v in result.items():
        if v:
            print(f"  {k:<20}: {v}")
    print("=" * 60 + "\n")


# ── Listings cache helpers ────────────────────────────────────────────────────
def save_listings_cache(listings: list[dict], *, cities_done: int = -1,
                        total_cities: int = -1, cities: list[dict] | None = None):
    payload: dict = {"listings": listings}
    if cities_done >= 0 and cities is not None:
        payload["cities_done"]      = cities_done
        payload["total_cities"]     = total_cities
        payload["remaining_cities"] = cities[cities_done:]
    with open(LISTINGS_CACHE, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    status = (f"{cities_done}/{total_cities} cities" if cities_done >= 0 else "complete")
    log.info(f"Listings cache saved → {LISTINGS_CACHE}  ({len(listings)} listings, {status})")


def load_listings_cache() -> tuple[list[dict], list[dict] | None] | None:
    if not Path(LISTINGS_CACHE).exists():
        return None
    with open(LISTINGS_CACHE, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):
        log.info(f"Loaded legacy listings cache: {len(data)} entries")
        return data, None
    listings  = data["listings"]
    remaining = data.get("remaining_cities")
    cities_done  = data.get("cities_done", len(listings))
    total_cities = data.get("total_cities", "?")
    if remaining:
        log.info(f"Resuming listing discovery: {cities_done}/{total_cities} cities done, "
                 f"{len(remaining)} remaining.  {len(listings)} listings so far.")
    else:
        log.info(f"Loaded complete listings cache: {len(listings)} entries")
    return listings, remaining


# ── Web email harvesting ──────────────────────────────────────────────────────
_EMAIL_RE = re.compile(
    r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"
)

_SKIP_EMAIL_DOMAINS = (
    # Social / tracking / infra
    "facebook.com", "fb.com", "sentry.io", "example.com", "domain.com",
    "fbcdn.net", "cloudflare.com", "googletagmanager.com",
    "google-analytics.com", "schema.org", "w3.org",
    # CMS / hosting
    "wix.com", "squarespace.com", "wordpress.com", "wordpress.org",
    "shopify.com", "webflow.io", "weebly.com",
    # Payments / booking
    "paypal.com", "stripe.com", "opentable.com",
    # Aggregators
    "deliveroo.co.uk", "just-eat.co.uk", "ubereats.com",
    "tripadvisor.com", "tripadvisor.co.uk", "yelp.com",
    # Generic tech
    "adobe.com", "jquery.com", "bootstrapcdn.com",
    "apple.com", "microsoft.com", "google.com",
)


def _extract_email_from_html(html: str, source_domain: str = "") -> str:
    """
    Return the best candidate email from raw HTML.
    Priority:
      1. mailto: links  (most reliable — explicitly placed by the site owner)
      2. Plain-text regex scan
    Filters out addresses from known infrastructure/platform domains.
    """
    soup = BeautifulSoup(html, "html.parser")

    # 1. mailto: links
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("mailto:"):
            em = href[7:].split("?")[0].strip().lower()
            if em and "@" in em and not any(d in em for d in _SKIP_EMAIL_DOMAINS):
                return em

    # 2. Plain-text scan
    text = soup.get_text(" ")
    for em in _EMAIL_RE.findall(text):
        em = em.lower().rstrip(".")
        if any(d in em for d in _SKIP_EMAIL_DOMAINS):
            continue
        if source_domain and em.endswith("@" + source_domain):
            continue
        return em

    return ""


def _website_email(website_url: str, web_session: requests.Session) -> str:
    """
    Try to find an email on a restaurant's own website.
    Checks homepage first, then common contact/about slugs.
    """
    from urllib.parse import urlparse

    if not website_url:
        return ""
    if not website_url.startswith("http"):
        website_url = "https://" + website_url

    parsed     = urlparse(website_url)
    base       = f"{parsed.scheme}://{parsed.netloc}"
    source_dom = parsed.netloc.lstrip("www.")

    candidates = [website_url] + [
        base + slug for slug in (
            "/contact", "/contact-us", "/about", "/about-us",
            "/contactus", "/contacts", "/reach-us",
        )
    ]

    for url in candidates:
        try:
            r = web_session.get(url, timeout=10, allow_redirects=True)
            r.raise_for_status()
            email = _extract_email_from_html(r.text, source_dom)
            if email:
                return email
            time.sleep(0.4)
        except Exception as exc:
            log.debug(f"  {url} → {exc}")
            continue

    return ""


def fill_emails_web(csv_path: str = OUTPUT_FILE,
                    overwrite: bool = False,
                    retry_failed: bool = False,
                    workers: int = 5):
    """
    Read the CSV, find rows with a website but no email, then scrape each
    restaurant's own website for an email address using parallel workers.

    Much faster than Facebook: no JS rendering, no bot detection, fully parallel.
    Checks homepage first, then /contact, /contact-us, /about, /about-us.

    Previously-attempted websites are tracked in foodyas_web_attempts.json and
    skipped on subsequent runs unless --retry-failed is passed.

    Usage:
      python3 foodyas_scraper.py --fill-emails-web
      python3 foodyas_scraper.py --fill-emails-web --csv path/to/file.csv
      python3 foodyas_scraper.py --fill-emails-web --workers 10
      python3 foodyas_scraper.py --fill-emails-web --overwrite    # re-check rows that already have email
      python3 foodyas_scraper.py --fill-emails-web --retry-failed # retry websites that previously returned no email
    """
    import concurrent.futures
    import threading

    p = Path(csv_path)
    if not p.exists():
        log.error(f"CSV not found: {csv_path}")
        sys.exit(1)

    with open(p, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))

    fields   = list(rows[0].keys()) if rows else CSV_FIELDS
    attempted = set() if retry_failed else load_web_attempts()

    if attempted:
        log.info(f"Loaded {len(attempted)} previously-attempted websites "
                 f"(pass --retry-failed to re-check these).")

    targets = [
        (i, r) for i, r in enumerate(rows)
        if r.get("website", "").strip()
        and (overwrite or not r.get("email", "").strip())
        and r["website"].strip() not in attempted
    ]

    skipped_known = sum(
        1 for r in rows
        if r.get("website", "").strip() in attempted
        and not r.get("email", "").strip()
    )

    log.info("=" * 60)
    log.info("  --fill-emails-web  mode")
    log.info(f"  CSV          : {csv_path}  ({len(rows)} rows)")
    log.info(f"  Targets      : {len(targets)} websites to try")
    log.info(f"  Skipped      : {skipped_known} previously attempted with no result")
    log.info(f"  Workers      : {workers} parallel")
    log.info("=" * 60)

    if not targets:
        log.info("Nothing to do. Run with --retry-failed to re-check websites "
                 "that previously returned no email.")
        return

    filled  = 0
    checked = 0
    lock    = threading.Lock()

    def process(item):
        nonlocal filled, checked
        idx, row = item
        website  = row["website"].strip()
        name     = row.get("name", website)

        web_session = requests.Session()
        web_session.headers.update(HEADERS)
        web_session.max_redirects = 5

        email = _website_email(website, web_session)

        with lock:
            checked += 1
            attempted.add(website)
            if email:
                rows[idx]["email"] = email
                filled += 1
                log.info(f"[{checked}/{len(targets)}] ✉  {name}  →  {email}")
            else:
                log.info(f"[{checked}/{len(targets)}] –  {name}  (no email found)")

            if checked % 50 == 0:
                with open(p, "w", newline="", encoding="utf-8-sig") as f:
                    writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
                    writer.writeheader()
                    writer.writerows(rows)
                save_web_attempts(attempted)
                log.info(f"  Checkpoint saved ({filled} emails so far)")

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(process, targets))
    except KeyboardInterrupt:
        log.warning("\n  Interrupted — saving progress...")
    finally:
        with open(p, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        save_web_attempts(attempted)
        log.info("=" * 60)
        log.info(f"  Emails filled : {filled} / {len(targets)} websites checked")
        log.info(f"  Attempts log  : {WEB_ATTEMPTS}  ({len(attempted)} total)")
        log.info(f"  Saved → {csv_path}")
        log.info("=" * 60)


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    args = sys.argv[1:]

    # --fill-emails-web [--csv path] [--overwrite] [--retry-failed] [--workers N]
    if args and args[0] == "--fill-emails-web":
        csv_path     = OUTPUT_FILE
        overwrite    = "--overwrite" in args
        retry_failed = "--retry-failed" in args
        workers      = 5
        if "--csv" in args:
            idx = args.index("--csv")
            if idx + 1 < len(args):
                csv_path = args[idx + 1]
            else:
                log.error("--csv requires a file path"); sys.exit(1)
        if "--workers" in args:
            idx = args.index("--workers")
            if idx + 1 < len(args):
                try:
                    workers = int(args[idx + 1])
                except ValueError:
                    log.error("--workers requires an integer"); sys.exit(1)
        fill_emails_web(csv_path, overwrite=overwrite,
                        retry_failed=retry_failed, workers=workers)
        return

    # --demo URL
    if len(args) >= 2 and args[0] == "--demo":
        demo_single(args[1])
        return

    # --city CityName  (scrape a single city, bypass full discovery)
    city_filter = None
    if "--city" in args:
        idx = args.index("--city")
        if idx + 1 < len(args):
            city_filter = args[idx + 1].strip()
        else:
            log.error("--city requires a city name argument"); sys.exit(1)

    # ── Full scrape ───────────────────────────────────────────────────────────
    log.info("=" * 60)
    if city_filter:
        log.info(f"  Foodyas.com UK Scraper — city: {city_filter}")
    else:
        log.info("  Foodyas.com UK Scraper — full UK")
    log.info("=" * 60)

    # ── Single-city mode ──────────────────────────────────────────────────────
    if city_filter:
        all_listings = []
        seen_urls    = set()

        # Check listings cache first — avoids re-scraping if we already have them
        cache_result = load_listings_cache()
        if cache_result is not None:
            cached_listings, _ = cache_result
            from_cache = [
                s for s in cached_listings
                if s.get("city", "").lower() == city_filter.lower()
            ]
            if from_cache:
                log.info(f"Found {len(from_cache)} listings for '{city_filter}' "
                         f"in cache — skipping listing discovery.")
                all_listings = from_cache
                seen_urls    = {s["foodyas_url"] for s in from_cache}

        # Nothing in cache — scrape the city listing pages
        if not all_listings:
            letter = city_filter.strip()[0].upper()
            log.info(f"No cached listings for '{city_filter}'. "
                     f"Searching city index [{letter}]...")
            candidate_cities = []
            page_num = 1
            while True:
                url = (
                    f"{BASE_URL}/{COUNTRY_CODE}/cities/{letter}" if page_num == 1
                    else f"{BASE_URL}/{COUNTRY_CODE}/cities/{letter}/{page_num}"
                )
                soup = get_page(url)
                if not soup:
                    break
                time.sleep(DELAY)
                found_any = False
                for a in soup.find_all("a", href=True):
                    parts = a["href"].strip().strip("/").split("/")
                    if _is_city_link(parts):
                        name = unquote(parts[1]).replace("-", " ").replace("+", " ")
                        if name.lower() == city_filter.lower():
                            candidate_cities.append({
                                "city":    name,
                                "city_id": parts[2],
                                "url":     urljoin(BASE_URL, a["href"]),
                            })
                        found_any = True
                has_next = any(
                    "next" in a.get_text(strip=True).lower()
                    for a in soup.find_all("a", href=True)
                )
                if not has_next or not found_any:
                    break
                page_num += 1

            if not candidate_cities:
                log.error(f"City '{city_filter}' not found on foodyas.com. "
                          f"Check spelling — it must match exactly as listed.")
                sys.exit(1)

            for city in candidate_cities:
                log.info(f"Found: {city['city']} (id {city['city_id']})")
                stubs = get_listings_from_city(city)
                for s in stubs:
                    if s["foodyas_url"] not in seen_urls:
                        seen_urls.add(s["foodyas_url"])
                        all_listings.append(s)

        log.info(f"\n{len(all_listings)} unique listings found in {city_filter}.\n")

        done_urls = load_progress()
        enriched  = []
        if Path(OUTPUT_FILE).exists() and done_urls:
            with open(OUTPUT_FILE, encoding="utf-8-sig") as f:
                enriched = list(csv.DictReader(f))
            log.info(f"Resuming: {len(enriched)} records already scraped.")

        city_pending = [l for l in all_listings if l["foodyas_url"] not in done_urls]
        city_total   = len(city_pending)
        city_scraped = 0
        try:
            for listing in all_listings:
                url = listing["foodyas_url"]
                if url in done_urls:
                    continue
                city_scraped += 1
                log.info(f"[{city_scraped}/{city_total}] {listing['name']}")
                record = scrape_detail(listing)
                enriched.append(record)
                done_urls.add(url)
                if len(enriched) % 50 == 0:
                    write_csv(enriched)
                    save_progress(done_urls)
                    log.info(f"  ✔ Checkpoint: {len(enriched)} records saved")
        except KeyboardInterrupt:
            log.warning("\n⚠  Interrupted — saving progress before exit…")
        finally:
            write_csv(enriched)
            save_progress(done_urls)
            log.info(f"\n{'='*60}")
            log.info(f"  💾  Saved {len(enriched)} records → {OUTPUT_FILE}")
            log.info(f"{'='*60}")
        return

    cache_result = load_listings_cache()

    if cache_result is None:
        all_listings     = None
        remaining_cities = None
    else:
        all_listings, remaining_cities = cache_result

    # ── Phase 1 & 2: city + listing discovery ─────────────────────────────────
    if all_listings is None:
        log.info("No listings cache found — running full city + listing discovery.")

        cities = get_all_city_urls()
        if not cities:
            log.error("No cities found — aborting.")
            sys.exit(1)

        all_listings, seen_urls = [], set()
        cities_done = 0
        try:
            for i, city in enumerate(cities, 1):
                log.info(f"\n[{i}/{len(cities)}] {city['city']}")
                stubs = get_listings_from_city(city)
                for s in stubs:
                    if s["foodyas_url"] not in seen_urls:
                        seen_urls.add(s["foodyas_url"])
                        all_listings.append(s)
                cities_done += 1
                log.info(f"  Running unique total: {len(all_listings)}")
                if cities_done % 25 == 0:
                    save_listings_cache(all_listings, cities_done=cities_done,
                                        total_cities=len(cities), cities=cities)
        except KeyboardInterrupt:
            log.warning("\n⚠  Interrupted during listing discovery.")
            save_listings_cache(all_listings, cities_done=cities_done,
                                total_cities=len(cities), cities=cities)
            log.warning("   Re-run to resume from this point.")
            sys.exit(0)

        log.info(f"\n{'='*60}")
        log.info(f"Total unique UK restaurant listings: {len(all_listings)}")
        log.info(f"{'='*60}\n")

    elif remaining_cities:
        seen_urls   = {s["foodyas_url"] for s in all_listings}
        cities_done = len(all_listings)
        log.info(f"Resuming listing discovery for {len(remaining_cities)} remaining cities…")
        try:
            for i, city in enumerate(remaining_cities, 1):
                log.info(f"\n[resuming {i}/{len(remaining_cities)}] {city['city']}")
                stubs = get_listings_from_city(city)
                for s in stubs:
                    if s["foodyas_url"] not in seen_urls:
                        seen_urls.add(s["foodyas_url"])
                        all_listings.append(s)
                cities_done += 1
                log.info(f"  Running unique total: {len(all_listings)}")
                if cities_done % 25 == 0:
                    save_listings_cache(
                        all_listings, cities_done=cities_done,
                        total_cities=cities_done + len(remaining_cities) - i,
                        cities=remaining_cities[i:],
                    )
        except KeyboardInterrupt:
            log.warning("\n⚠  Interrupted during listing discovery.")
            save_listings_cache(all_listings, cities_done=cities_done,
                                total_cities=cities_done,
                                cities=remaining_cities[i:])
            log.warning("   Re-run to continue.")
            sys.exit(0)

        save_listings_cache(all_listings)
        log.info(f"Listing discovery complete: {len(all_listings)} unique restaurants.")

    else:
        log.info("Skipping city/listing discovery — using cached listings.")

    # ── Phase 3: scrape detail pages (resumable) ──────────────────────────────
    done_urls = load_progress()
    enriched  = []

    if Path(OUTPUT_FILE).exists() and done_urls:
        with open(OUTPUT_FILE, encoding="utf-8-sig") as f:
            enriched = list(csv.DictReader(f))
        log.info(f"Resuming: {len(enriched)} records already scraped.")

    total      = len(all_listings)
    remaining  = total - len(done_urls)
    scraped    = len(enriched)   # count at start of this run

    try:
        for i, listing in enumerate(all_listings, 1):
            url = listing["foodyas_url"]
            if url in done_urls:
                continue
            scraped += 1
            log.info(f"[{scraped}/{total}] {listing['name']} — {listing['city']}")
            record = scrape_detail(listing)
            enriched.append(record)
            done_urls.add(url)

            if len(enriched) % 50 == 0:
                write_csv(enriched)
                save_progress(done_urls)
                log.info(f"  ✔ Checkpoint: {len(enriched)} records saved")

    except KeyboardInterrupt:
        log.warning("\n⚠  Interrupted — saving progress before exit…")

    finally:
        write_csv(enriched)
        save_progress(done_urls)
        log.info(f"\n{'='*60}")
        log.info(f"  💾  Saved {len(enriched)} records → {OUTPUT_FILE}")
        log.info(f"{'='*60}")


if __name__ == "__main__":
    main()