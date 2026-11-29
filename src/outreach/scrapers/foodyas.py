"""Foodyas.com UK listings scraper.

SITE STRUCTURE (verified from live HTML):

  CITY INDEX  (A–Z tabs + pagination):
    /GB/cities/A      → lists towns starting with A
    /GB/cities/A/2    → page 2 of towns starting with A
    City link format: /GB/CityName/ShortID   (ShortID = 4–8 digits)

  CITY LISTING PAGE:
    /GB/CityName/ShortCityID          → page 1 of restaurants
    /GB/CityName/ShortCityID/2        → page 2 … etc.
    Restaurant card links: /GB/CityName/LongFBID/Slug  (LongFBID ≥ 9 digits)

  RESTAURANT DETAIL PAGE:
    name, address, phone, website, facebook, instagram,
    opening_hours, category, description

Two phases, both resumable from the database:
  discover  walk the city index, then every city's listing pages → restaurant stubs
  details   fetch the detail page for every stub not yet scraped
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from outreach import db

log = logging.getLogger("outreach.foodyas")

BASE_URL = "https://www.foodyas.com"
COUNTRY_CODE = "GB"
DELAY = 2.5  # seconds between requests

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

# Set once full city + listing discovery has completed.
META_DISCOVERY_DONE = "foodyas_discovery_complete"

_SKIP_EMAIL_DOMAINS = (
    "facebook.com", "fb.com", "sentry.io", "example.com", "domain.com",
    "fbcdn.net", "cloudflare.com", "googletagmanager.com",
    "google-analytics.com", "schema.org", "w3.org",
    "wix.com", "squarespace.com", "wordpress.com", "wordpress.org",
    "shopify.com", "webflow.io", "weebly.com",
    "paypal.com", "stripe.com", "opentable.com",
    "deliveroo.co.uk", "just-eat.co.uk", "ubereats.com",
    "tripadvisor.com", "tripadvisor.co.uk", "yelp.com",
    "adobe.com", "jquery.com", "bootstrapcdn.com",
    "apple.com", "microsoft.com", "google.com",
)

_WEBSITE_SKIP_DOMAINS = (
    "foodyas.com", "facebook.com", "graph.facebook.com",
    "google.com", "twitter.com", "linkedin.com",
    "pinterest.com", "reddit.com", "whatsapp.com",
    "telegram.org", "getclicky.com",
)

# First path segment of Instagram links that are posts/pages, not a profile.
_INSTAGRAM_NON_PROFILE = {"p", "reel", "reels", "tv", "explore", "stories", "accounts"}

_session = requests.Session()
_session.headers.update(HEADERS)


# ── HTTP ──────────────────────────────────────────────────────────────────────

def get_page(url: str, retries: int = 3) -> BeautifulSoup | None:
    """Fetch URL and return BeautifulSoup, or None on failure/404."""
    for attempt in range(1, retries + 1):
        try:
            resp = _session.get(url, timeout=20)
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

def is_city_link(parts: list[str]) -> bool:
    return (
        len(parts) == 3
        and parts[0] == COUNTRY_CODE
        and parts[1] not in ("cities", "country", "city")
        and parts[2].isdigit()
        and 4 <= len(parts[2]) <= 8
    )


def is_restaurant_link(parts: list[str]) -> bool:
    return (
        len(parts) == 4
        and len(parts[0]) == 2
        and parts[2].isdigit()
        and len(parts[2]) >= 9
        and bool(parts[3])
    )


def _has_next(soup: BeautifulSoup) -> bool:
    return any("next" in a.get_text(strip=True).lower() for a in soup.find_all("a", href=True))


# ── Parsing (pure functions, unit-tested) ─────────────────────────────────────

def parse_city_index(soup: BeautifulSoup) -> list[dict]:
    cities, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        parts = href.strip("/").split("/")
        if is_city_link(parts) and href not in seen:
            seen.add(href)
            cities.append({
                "name": unquote(parts[1]).replace("-", " ").replace("+", " "),
                "city_id": parts[2],
                "url": urljoin(BASE_URL, href),
            })
    return cities


def parse_city_listings(soup: BeautifulSoup, city_name: str) -> list[dict]:
    listings, seen = [], set()
    for a in soup.find_all("a", href=True):
        parts = a["href"].strip().strip("/").split("/")
        if not is_restaurant_link(parts):
            continue
        full_url = urljoin(BASE_URL, a["href"].strip())
        if full_url in seen:
            continue
        seen.add(full_url)
        listings.append({
            "name": unquote(parts[3]).replace("-", " ").replace("+", " ").title(),
            "city": city_name,
            "restaurant_id": parts[2],
            "foodyas_url": full_url,
        })
    return listings


def parse_detail(soup: BeautifulSoup, listing: dict) -> dict:
    """Extract restaurant fields from a detail page. `listing` supplies defaults."""
    info = dict(listing)

    # Name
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

    # Address
    addr_tag = soup.find(attrs={"itemprop": "streetAddress"})
    if addr_tag:
        info["address"] = addr_tag.get_text(" ", strip=True)
    else:
        for h in soup.find_all(["h2", "h3"], string=re.compile(r"^address$", re.I)):
            parts = []
            for sibling in h.next_siblings:
                if getattr(sibling, "name", None) in ("h2", "h3", "h4"):
                    break
                txt = (sibling.get_text(" ", strip=True)
                       if hasattr(sibling, "get_text") else str(sibling).strip())
                if txt:
                    parts.append(txt)
            addr = ", ".join(p for p in parts if p)
            if addr:
                info["address"] = addr
            break

    # Phone
    tel_link = soup.find("a", href=re.compile(r"^tel:", re.I))
    if tel_link:
        info["phone"] = tel_link["href"].replace("tel:", "").strip()

    # Website: first external link that isn't a social/infra domain
    for a in soup.find_all("a", href=re.compile(r"^https?://", re.I)):
        href = a["href"]
        if not any(d in href for d in _WEBSITE_SKIP_DOMAINS):
            info["website"] = href
            break

    # Facebook URL from the profile picture
    fb_img = soup.find("img", src=re.compile(r"graph\.facebook\.com/(\d+)/picture"))
    if fb_img:
        m = re.search(r"graph\.facebook\.com/(\d+)/picture", fb_img["src"])
        if m:
            info["facebook"] = f"https://www.facebook.com/{m.group(1)}/"

    # Instagram profile (not a post/reel)
    for a in soup.find_all("a", href=re.compile(r"instagram\.com/", re.I)):
        href = a["href"].strip().rstrip("/")
        segments = [s for s in urlparse(href).path.split("/") if s]
        if segments and segments[0].lower() not in _INSTAGRAM_NON_PROFILE:
            info["instagram"] = href
            break

    # Email directly on the Foodyas page
    for a in soup.find_all("a", href=re.compile(r"^mailto:", re.I)):
        em = a["href"][7:].split("?")[0].strip().lower()
        if em and "@" in em and not any(d in em for d in _SKIP_EMAIL_DOMAINS):
            info["email"] = em
            break

    # Opening hours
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

    # Category
    for a in soup.find_all("a", href=re.compile(r"/genre/", re.I)):
        info["category"] = a.get_text(strip=True)
        break

    # Description
    og_desc = soup.find("meta", property="og:description")
    if og_desc and og_desc.get("content"):
        info["description"] = og_desc["content"].strip()
    else:
        meta_desc = soup.find("meta", attrs={"name": "description"})
        if meta_desc and meta_desc.get("content"):
            info["description"] = meta_desc["content"].strip()

    return info


# ── Discovery ─────────────────────────────────────────────────────────────────

def _index_pages(letter: str):
    """Yield (page_num, soup) for every page of the city index under `letter`."""
    page_num = 1
    while True:
        url = (f"{BASE_URL}/{COUNTRY_CODE}/cities/{letter}" if page_num == 1
               else f"{BASE_URL}/{COUNTRY_CODE}/cities/{letter}/{page_num}")
        log.info(f"City index [{letter}] page {page_num}: {url}")
        soup = get_page(url)
        if not soup:
            return
        time.sleep(DELAY)
        yield page_num, soup
        if not _has_next(soup):
            return
        page_num += 1


def _store_cities(conn: sqlite3.Connection, cities: list[dict]) -> int:
    before = conn.total_changes
    with db.transaction(conn):
        conn.executemany(
            "INSERT INTO cities (name, city_id, url) VALUES (:name, :city_id, :url) "
            "ON CONFLICT(url) DO NOTHING", cities)
    return conn.total_changes - before


def discover_cities(conn: sqlite3.Connection) -> None:
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        for _, soup in _index_pages(letter):
            cities = parse_city_index(soup)
            added = _store_cities(conn, cities)
            log.info(f"  +{added} new cities")
            if not cities:
                break
    total = conn.execute("SELECT COUNT(*) FROM cities").fetchone()[0]
    log.info(f"Total UK cities/towns known: {total}")


def find_city(conn: sqlite3.Connection, name: str) -> list[sqlite3.Row]:
    """Look a city up by name, searching the live index if it's not stored yet."""
    rows = conn.execute("SELECT * FROM cities WHERE name = ? COLLATE NOCASE", (name,)).fetchall()
    if rows:
        return rows
    letter = name.strip()[0].upper()
    log.info(f"'{name}' not in the city table. Searching city index [{letter}]…")
    for _, soup in _index_pages(letter):
        cities = parse_city_index(soup)
        _store_cities(conn, cities)
        if not cities:
            break
    return conn.execute("SELECT * FROM cities WHERE name = ? COLLATE NOCASE", (name,)).fetchall()


def scrape_city_listings(conn: sqlite3.Connection, city: sqlite3.Row) -> int:
    """Walk every listing page of one city, storing stubs. Returns new listings."""
    added, page_num = 0, 1
    while True:
        page_url = city["url"] if page_num == 1 else f"{city['url']}/{page_num}"
        log.info(f"  [{city['name']}] page {page_num}: {page_url}")
        soup = get_page(page_url)
        if not soup:
            break
        time.sleep(DELAY)
        listings = parse_city_listings(soup, city["name"])
        with db.transaction(conn):
            new = db.add_listings(conn, listings)
        added += new
        log.info(f"    {len(listings)} listings on page, {new} new")
        if not listings or not _has_next(soup):
            break
        page_num += 1
    with db.transaction(conn):
        conn.execute("UPDATE cities SET listings_scraped_at = ? WHERE id = ?", (db.now(), city["id"]))
    return added


def run_discovery(conn: sqlite3.Connection, refresh: bool = False) -> None:
    if db.get_meta(conn, META_DISCOVERY_DONE) and not refresh:
        log.info("City + listing discovery already complete — skipping "
                 "(use --refresh to re-walk every city).")
        return
    if refresh:
        with db.transaction(conn):
            conn.execute("UPDATE cities SET listings_scraped_at = NULL")
            conn.execute("DELETE FROM meta WHERE key = ?", (META_DISCOVERY_DONE,))
    if not conn.execute("SELECT 1 FROM cities LIMIT 1").fetchone() or refresh:
        discover_cities(conn)
    pending = conn.execute(
        "SELECT * FROM cities WHERE listings_scraped_at IS NULL ORDER BY name").fetchall()
    log.info(f"{len(pending)} cities still need their listings scraped.")
    for i, city in enumerate(pending, 1):
        log.info(f"\n[{i}/{len(pending)}] {city['name']}")
        scrape_city_listings(conn, city)
    with db.transaction(conn):
        db.set_meta(conn, META_DISCOVERY_DONE, db.now())
    total = conn.execute("SELECT COUNT(*) FROM restaurants").fetchone()[0]
    log.info(f"Listing discovery complete: {total} restaurants known.")


# ── Details ───────────────────────────────────────────────────────────────────

def scrape_detail(listing: dict) -> dict | None:
    soup = get_page(listing["foodyas_url"])
    if not soup:
        return None
    time.sleep(DELAY)
    return parse_detail(soup, listing)


def run_details(conn: sqlite3.Connection, city: str | None = None, limit: int | None = None) -> int:
    sql = ("SELECT id, foodyas_url, restaurant_id, name, city FROM restaurants "
           "WHERE detail_scraped_at IS NULL")
    params: list = []
    if city:
        sql += " AND city = ? COLLATE NOCASE"
        params.append(city)
    sql += " ORDER BY id"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    pending = [dict(r) for r in conn.execute(sql, params)]
    log.info(f"{len(pending)} detail pages to scrape{f' in {city}' if city else ''}.")

    done = 0
    for i, listing in enumerate(pending, 1):
        log.info(f"[{i}/{len(pending)}] {listing['name']} — {listing['city']}")
        record = scrape_detail(listing)
        if record is None:
            # 404 or repeated failure: mark it done with the stub's data (as the
            # old scraper did) so dead pages aren't retried forever.
            log.info("  –  page unavailable, keeping listing data only")
            record = listing
        with db.transaction(conn):
            db.save_detail(conn, record)
        done += 1
    log.info(f"Scraped {done} detail pages.")
    return done


def run(conn: sqlite3.Connection, phase: str = "all", city: str | None = None,
        limit: int | None = None, refresh: bool = False) -> None:
    if city:
        has_rows = conn.execute(
            "SELECT 1 FROM restaurants WHERE city = ? COLLATE NOCASE LIMIT 1", (city,)).fetchone()
        if phase in ("all", "discover") and (refresh or not has_rows):
            matches = find_city(conn, city)
            if not matches:
                raise SystemExit(f"City '{city}' not found on foodyas.com. "
                                 "Check spelling — it must match the name as listed.")
            for c in matches:
                log.info(f"Found: {c['name']} (id {c['city_id']})")
                scrape_city_listings(conn, c)
        elif phase in ("all", "discover"):
            log.info(f"Listings for '{city}' already known — skipping discovery.")
        if phase in ("all", "details"):
            run_details(conn, city=city, limit=limit)
        return

    if phase in ("all", "discover"):
        run_discovery(conn, refresh=refresh)
    if phase in ("all", "details"):
        run_details(conn, limit=limit)


def demo(url: str) -> dict:
    """Scrape and print one restaurant page without storing it."""
    parts = url.replace(BASE_URL, "").strip("/").split("/")
    stub = {
        "name": unquote(parts[3]).replace("-", " ").title() if len(parts) >= 4 else "Unknown",
        "city": unquote(parts[1]).replace("-", " ") if len(parts) >= 2 else "Unknown",
        "restaurant_id": parts[2] if len(parts) >= 3 else "",
        "foodyas_url": url,
    }
    result = scrape_detail(stub) or stub
    print("\n" + "=" * 60 + "\nSCRAPED RESULT:\n" + "=" * 60)
    for k, v in result.items():
        if v:
            print(f"  {k:<20}: {v}")
    print("=" * 60 + "\n")
    return result
