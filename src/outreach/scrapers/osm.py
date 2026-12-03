"""OpenStreetMap: websites (and phones, sometimes emails) for food-register businesses.

The FSA hygiene register says a business exists and where it is, but has no
contact details. OpenStreetMap often has the website. For each council already
imported with `outreach hygiene`, this asks the public Overpass API for named
food places (restaurants, cafés, pubs, bars, takeaways, ice cream, hotels…) that
carry a website, phone or email, inside that council's area (taken from the
register's coordinates, ignoring outliers). Each register entry is then matched to
a place within MATCH_RADIUS_M metres whose name agrees.

What happens with a match:
  * a lead linked to that register entry gets the website/phone/email if it has none
    (then the website crawler finds the email as usual)
  * the Register page shows them, "Add as lead" copies them, and `--add-leads`
    creates leads for register businesses that have a website

Fair use: one query per council, a pause between queries, retries with back-off
when Overpass is busy, and a council is only fetched again after REFETCH_DAYS.
Map data © OpenStreetMap contributors, ODbL (https://www.openstreetmap.org/copyright).
"""

from __future__ import annotations

import logging
import math
import re
import sqlite3
import time
from collections import defaultdict

import requests

from outreach import db, text

log = logging.getLogger("outreach.osm")

ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
HEADERS = {"User-Agent": "AllergenieOutreach/1.0 (+https://allergenie.co.uk)"}
AMENITIES = "restaurant|cafe|pub|bar|fast_food|ice_cream|food_court|biergarten"
TOURISM = "hotel|guest_house"
CONTACT_KEYS = "website|contact:website|url|phone|contact:phone|email|contact:email"
MATCH_RADIUS_M = 150
PAUSE = 2.0
REFETCH_DAYS = 30
META_FETCHED = "osm_fetched:{code}"
ATTRIBUTION = "© OpenStreetMap contributors"


# ── Query ─────────────────────────────────────────────────────────────────────

def _percentile(values: list[float], p: float) -> float:
    values = sorted(values)
    return values[int(p * (len(values) - 1))]


def bbox_for(conn: sqlite3.Connection, authority_code: str) -> tuple[float, float, float, float] | None:
    """(south, west, north, east) around a council's register entries. The outer 2%
    on each side is ignored: a few entries carry wildly wrong coordinates."""
    pts = conn.execute("SELECT latitude, longitude FROM hygiene WHERE authority_code = ? "
                       "AND latitude IS NOT NULL AND longitude IS NOT NULL", (authority_code,)).fetchall()
    if not pts:
        return None
    lats, lons = [p[0] for p in pts], [p[1] for p in pts]
    pad = 0.005
    return (_percentile(lats, 0.02) - pad, _percentile(lons, 0.02) - pad,
            _percentile(lats, 0.98) + pad, _percentile(lons, 0.98) + pad)


def build_query(bbox: tuple[float, float, float, float]) -> str:
    s, w, n, e = (round(x, 5) for x in bbox)
    has_contact = f'[~"^({CONTACT_KEYS})$"~"."]'
    return (f'[out:json][timeout:180][bbox:{s},{w},{n},{e}];\n(\n'
            f'  nwr["amenity"~"^({AMENITIES})$"]["name"]{has_contact};\n'
            f'  nwr["tourism"~"^({TOURISM})$"]["name"]{has_contact};\n'
            ');\nout center tags;')


class OverpassBusy(Exception):
    pass


def fetch(query: str, session: requests.Session, endpoints=ENDPOINTS, retries: int = 4,
          sleep=time.sleep) -> dict:
    """Run a query, trying each endpoint, with back-off while Overpass is busy."""
    last = ""
    for attempt in range(retries):
        for url in endpoints:
            try:
                r = session.post(url, data={"data": query}, headers=HEADERS, timeout=240)
            except requests.RequestException as exc:
                last = f"{url}: {type(exc).__name__}"
                continue
            if r.status_code in (429, 503, 504):
                last = f"{url}: HTTP {r.status_code}"
                continue
            body = r.text
            if r.status_code != 200 or "runtime error" in body[:2000] or not body.lstrip().startswith("{"):
                plain = re.sub(r"<[^>]+>|\s+", " ", body).strip()
                error = plain.split("Error :", 1)[-1].strip() if "Error :" in plain else plain
                last = f"{url}: " + (error[:160] or f"HTTP {r.status_code}")
                continue
            data = r.json()
            remark = data.get("remark", "")
            if "runtime error" in remark:
                last = f"{url}: {remark[:160]}"
                continue
            return data
        wait = 30 * (attempt + 1)
        log.info(f"  Overpass busy ({last}) — waiting {wait}s")
        sleep(wait)
    raise OverpassBusy(last)


# ── Parsing (pure) ────────────────────────────────────────────────────────────

def _first(tags: dict, *keys: str) -> str:
    for k in keys:
        v = (tags.get(k) or "").split(";")[0].strip()
        if v:
            return v
    return ""


def parse_elements(data: dict) -> list[dict]:
    out = []
    for el in data.get("elements", []):
        tags = el.get("tags") or {}
        lat = el.get("lat", (el.get("center") or {}).get("lat"))
        lon = el.get("lon", (el.get("center") or {}).get("lon"))
        name = (tags.get("name") or "").strip()
        if lat is None or lon is None or not name:
            continue
        email = text.norm_email(_first(tags, "email", "contact:email").removeprefix("mailto:"))
        out.append({
            "osm_ref": f"{el['type'][0]}{el['id']}",
            "name": name,
            "normalised_name": text.normalise_name(name),
            "kind": tags.get("amenity") or tags.get("tourism") or "",
            "latitude": float(lat),
            "longitude": float(lon),
            "website": _first(tags, "website", "contact:website", "url"),
            "phone": _first(tags, "phone", "contact:phone"),
            "email": email if text.plausible_email(email) else "",
            "postcode": (tags.get("addr:postcode") or "").upper(),
            "street": " ".join(filter(None, [tags.get("addr:housenumber"), tags.get("addr:street")])),
        })
    return out


# ── Matching (pure helpers) ───────────────────────────────────────────────────

def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def name_similarity(a: str, b: str) -> float:
    """1.0 same name; 0.9 when one name is contained in the other ("costa" ⊂ "costa coffee");
    otherwise the share of words in common."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    wa, wb = set(a.split()), set(b.split())
    small = wa if len(wa) <= len(wb) else wb
    if small <= (wb if small is wa else wa) and any(len(w) >= 4 for w in small):
        return 0.9
    return len(wa & wb) / len(wa | wb)


def _cell(lat: float, lon: float) -> tuple[int, int]:
    return int(lat / 0.002), int(lon / 0.003)


def best_match(entry: dict, grid: dict, radius_m: float = MATCH_RADIUS_M) -> tuple[dict, float] | None:
    ci, cj = _cell(entry["latitude"], entry["longitude"])
    best = None
    generic = text.is_generic_name(entry["normalised_name"])
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            for place in grid.get((ci + di, cj + dj), ()):
                d = distance_m(entry["latitude"], entry["longitude"], place["latitude"], place["longitude"])
                if d > radius_m:
                    continue
                sim = name_similarity(entry["normalised_name"], place["normalised_name"])
                # Generic names ("the cafe") must be identical and very close.
                if sim < 0.6 or (generic and (sim < 1.0 or d > 50)):
                    continue
                key = (sim, -d)
                if best is None or key > best[0]:
                    best = (key, place, d)
    return (best[1], best[2]) if best else None


# ── Store, match, apply ───────────────────────────────────────────────────────

def store(conn: sqlite3.Connection, authority_code: str, rows: list[dict]) -> int:
    ts = db.now()
    if not rows:
        return 0
    cols = list(rows[0])
    with db.transaction(conn):
        conn.executemany(
            f"INSERT INTO osm_places ({', '.join(cols)}, authority_code, fetched_at) "
            f"VALUES ({', '.join(':' + c for c in cols)}, :authority_code, :ts) ON CONFLICT(osm_ref) DO UPDATE SET "
            + ", ".join(f"{c} = excluded.{c}" for c in cols if c != "osm_ref")
            + ", authority_code = excluded.authority_code, fetched_at = excluded.fetched_at",
            [{**r, "authority_code": authority_code, "ts": ts} for r in rows])
    return len(rows)


def match(conn: sqlite3.Connection, authority_code: str | None = None) -> dict:
    """Link register entries (with coordinates) to nearby OSM places with the same name."""
    sql_places = "SELECT * FROM osm_places" + (" WHERE authority_code = ?" if authority_code else "")
    grid: dict[tuple[int, int], list[dict]] = defaultdict(list)
    for p in conn.execute(sql_places, (authority_code,) if authority_code else ()):
        p = dict(p)
        grid[_cell(p["latitude"], p["longitude"])].append(p)
    sql = ("SELECT fhrs_id, normalised_name, latitude, longitude, osm_ref FROM hygiene "
           "WHERE removed_at IS NULL AND latitude IS NOT NULL" + (" AND authority_code = ?" if authority_code else ""))
    updates, counts = [], defaultdict(int)
    for h in conn.execute(sql, (authority_code,) if authority_code else ()):
        found = best_match(dict(h), grid)
        ref, d = (found[0]["osm_ref"], round(found[1], 1)) if found else (None, None)
        if ref != h["osm_ref"]:
            updates.append((ref, d, h["fhrs_id"]))
        counts["matched" if ref else "unmatched"] += 1
    with db.transaction(conn):
        conn.executemany("UPDATE hygiene SET osm_ref = ?, osm_distance = ? WHERE fhrs_id = ?", updates)
    return dict(counts)


def apply_to_leads(conn: sqlite3.Connection) -> dict:
    """Fill empty website/phone/email on leads linked to a matched register entry."""
    rows = conn.execute(
        "SELECT r.id, r.website, r.phone, r.email, p.website AS w, p.phone AS ph, p.email AS em "
        "FROM restaurants r JOIN hygiene h ON h.fhrs_id = r.fhrs_id JOIN osm_places p ON p.osm_ref = h.osm_ref "
        "WHERE (r.website = '' AND p.website != '') OR (r.phone = '' AND p.phone != '') "
        "OR (r.email = '' AND p.email != '')").fetchall()
    counts = defaultdict(int)
    with db.transaction(conn):
        for r in rows:
            if not r["website"] and r["w"]:
                conn.execute("UPDATE restaurants SET website = ?, updated_at = ? WHERE id = ?", (r["w"], db.now(), r["id"]))
                counts["websites"] += 1
            if not r["phone"] and r["ph"]:
                conn.execute("UPDATE restaurants SET phone = ?, updated_at = ? WHERE id = ?", (r["ph"], db.now(), r["id"]))
                counts["phones"] += 1
            if not r["email"] and r["em"]:
                db.set_email(conn, r["id"], r["em"], "osm")
                counts["emails"] += 1
    return dict(counts)


def add_leads(conn: sqlite3.Connection, which: str = "new") -> int:
    """Create leads for register businesses Foodyas doesn't have but OSM gives a website for.
    which: 'new' (awaiting first inspection only) or 'all'."""
    from outreach.scrapers import hygiene
    sql = ("SELECT h.fhrs_id, p.website FROM hygiene h JOIN osm_places p ON p.osm_ref = h.osm_ref "
           "WHERE h.removed_at IS NULL AND p.website != '' "
           "AND NOT EXISTS (SELECT 1 FROM restaurants r WHERE r.fhrs_id = h.fhrs_id)")
    if which == "new":
        sql += " AND h.rating LIKE 'Awaiting%'"
    added = 0
    for row in conn.execute(sql).fetchall():
        if text.clean_website(row["website"]):  # skip Facebook/Linktree-only "websites"
            hygiene.add_as_lead(conn, row["fhrs_id"])
            added += 1
    return added


def run(conn: sqlite3.Connection, *, authority: str | None = None, refresh: bool = False,
        add: str | None = None, session: requests.Session | None = None, endpoints=ENDPOINTS,
        sleep=time.sleep) -> dict:
    session = session or requests.Session()
    councils = conn.execute("SELECT authority_code, MAX(authority) AS name, COUNT(*) AS n FROM hygiene "
                            "GROUP BY authority_code ORDER BY name").fetchall()
    if authority:
        councils = [c for c in councils if authority.lower() in c["name"].lower()]
    if not councils:
        raise SystemExit("No councils imported yet" + (f" matching '{authority}'" if authority else "")
                         + " — run `outreach hygiene` first.")
    totals: dict[str, int] = defaultdict(int)
    log.info(f"OpenStreetMap: {len(councils)} council(s). Map data {ATTRIBUTION}, ODbL.")
    try:
        for i, c in enumerate(councils, 1):
            key = META_FETCHED.format(code=c["authority_code"])
            last = db.get_meta(conn, key)
            if last and not refresh and conn.execute(
                    "SELECT julianday('now') - julianday(?) < ?", (last, REFETCH_DAYS)).fetchone()[0]:
                totals["skipped"] += 1
                continue
            bbox = bbox_for(conn, c["authority_code"])
            if not bbox:
                continue
            try:
                data = fetch(build_query(bbox), session, endpoints, sleep=sleep)
            except OverpassBusy as exc:
                log.warning(f"[{i}/{len(councils)}] {c['name']}: Overpass unavailable ({exc}) — skipped, try later")
                totals["failed"] += 1
                continue
            places = parse_elements(data)
            store(conn, c["authority_code"], places)
            result = match(conn, c["authority_code"])
            with db.transaction(conn):
                db.set_meta(conn, key, db.now())
            totals["places"] += len(places)
            totals["matched"] += result.get("matched", 0)
            log.info(f"[{i}/{len(councils)}] {c['name']}: {len(places):,} places with contact details, "
                     f"{result.get('matched', 0):,} of {c['n']:,} register entries matched")
            sleep(PAUSE)
    except KeyboardInterrupt:
        log.warning("\n⚠  Interrupted — councils done so far are saved.")
    applied = apply_to_leads(conn)
    log.info(f"Leads updated from OpenStreetMap: {applied.get('websites', 0)} websites, "
             f"{applied.get('phones', 0)} phones, {applied.get('emails', 0)} emails.")
    totals.update({f"lead_{k}": v for k, v in applied.items()})
    if add:
        totals["leads_added"] = add_leads(conn, add)
        log.info(f"Added {totals['leads_added']} register businesses with a website as leads.")
    return dict(totals)
