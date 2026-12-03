"""Food Hygiene Rating data (Food Standards Agency): the official register of UK food businesses.

Free open data, no registration: one XML file per local authority, republished daily
(England, Wales and Northern Ireland: FHRS ratings 0–5; Scotland: FHIS Pass /
Improvement Required). https://www.food.gov.uk/uk-food-hygiene-rating-data-api

What it adds to the Foodyas listings:
  * is the business still trading? Councils remove closed businesses from the register,
    so a linked lead that disappears is flagged as a possible closure
  * new openings: "Awaiting Inspection" means registered but not yet inspected
  * a clean business type (restaurant, takeaway, pub, hotel, mobile caterer…)
  * food businesses Foodyas doesn't list at all (the Hygiene register page)

It has NO website, phone or email for the business. The only contact fields
(LocalAuthorityEmailAddress, LocalAuthorityWebSite) belong to the council and are never
used. Contact details still come from the website crawler, Facebook, or by hand.

Only food-service premises are kept: schools, hospitals, shops, manufacturers etc.
are skipped. A council's file is only downloaded again when it has been republished.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from collections import defaultdict

import requests

from outreach import db, text

log = logging.getLogger("outreach.hygiene")

API = "https://api.ratings.food.gov.uk"
PAGE_URL = "https://ratings.food.gov.uk/business/{fhrs_id}"
HEADERS = {"x-api-version": "2", "Accept": "application/json",
           "User-Agent": "AllergenieOutreach/1.0 (+https://allergenie.co.uk)"}
DELAY = 0.5

# BusinessTypeID → kept types (food service). Everything else is skipped.
FOOD_SERVICE_TYPES = {
    1: "Restaurant/Cafe/Canteen",
    7844: "Takeaway/sandwich shop",
    7843: "Pub/bar/nightclub",
    7842: "Hotel/bed & breakfast/guest house",
    7846: "Mobile caterer",
    7841: "Other catering premises",
}
AWAITING = re.compile(r"awaiting\s*inspection", re.I)
META_PUBLISHED = "hygiene_published:{code}"


def is_awaiting(rating: str | None) -> bool:
    return bool(AWAITING.search(rating or ""))


def page_url(fhrs_id: int | str) -> str:
    return PAGE_URL.format(fhrs_id=fhrs_id)


# ── Parsing (pure, unit-tested) ───────────────────────────────────────────────

def parse_file(xml_bytes: bytes) -> list[dict]:
    """Food-service establishments from one council's XML file."""
    root = ET.fromstring(xml_bytes)
    out = []
    for e in root.iter("EstablishmentDetail"):
        try:
            type_id = int(e.findtext("BusinessTypeID") or 0)
        except ValueError:
            continue
        if type_id not in FOOD_SERVICE_TYPES:
            continue
        lines = [(e.findtext(f"AddressLine{i}") or "").strip() for i in range(1, 5)]
        lines = [l for l in lines if l]
        geo = e.find("Geocode")

        def coord(tag: str) -> float | None:
            try:
                return float(geo.findtext(tag)) if geo is not None and geo.findtext(tag) else None
            except ValueError:
                return None

        name = (e.findtext("BusinessName") or "").strip()
        town = lines[-1] if lines else ""
        out.append({
            "fhrs_id": int(e.findtext("FHRSID")),
            "name": name,
            "business_type": FOOD_SERVICE_TYPES[type_id],
            "business_type_id": type_id,
            "address": ", ".join(lines),
            "town": town,
            "postcode": (e.findtext("PostCode") or "").strip().upper(),
            "authority": (e.findtext("LocalAuthorityName") or "").strip(),
            "authority_code": (e.findtext("LocalAuthorityCode") or "").strip(),
            "rating": (e.findtext("RatingValue") or "").strip(),
            "rating_date": (e.findtext("RatingDate") or "")[:10],
            "scheme": (e.findtext("SchemeType") or "").strip(),
            "new_rating_pending": 1 if (e.findtext("NewRatingPending") or "").lower() == "true" else 0,
            "latitude": coord("Latitude"),
            "longitude": coord("Longitude"),
            "normalised_name": text.normalise_name(name, town),
        })
    return out


# ── Download + store ──────────────────────────────────────────────────────────

def authorities(session: requests.Session) -> list[dict]:
    r = session.get(f"{API}/Authorities", headers=HEADERS, timeout=60)
    r.raise_for_status()
    return r.json()["authorities"]


def store(conn: sqlite3.Connection, authority_code: str, rows: list[dict]) -> dict:
    """Upsert one council's food businesses; mark ones that left the register as removed."""
    ts = db.now()
    before = {fid for (fid,) in conn.execute(
        "SELECT fhrs_id FROM hygiene WHERE authority_code = ? AND removed_at IS NULL", (authority_code,))}
    seen = {r["fhrs_id"] for r in rows}
    cols = [k for k in rows[0]] if rows else []
    with db.transaction(conn):
        if rows:
            conn.executemany(
                f"INSERT INTO hygiene ({', '.join(cols)}, first_seen, last_seen) "
                f"VALUES ({', '.join(':' + c for c in cols)}, :ts, :ts) ON CONFLICT(fhrs_id) DO UPDATE SET "
                + ", ".join(f"{c} = excluded.{c}" for c in cols if c != "fhrs_id")
                + ", last_seen = excluded.last_seen, removed_at = NULL",
                [{**r, "ts": ts} for r in rows])
        gone = before - seen
        if gone:
            conn.executemany("UPDATE hygiene SET removed_at = ? WHERE fhrs_id = ?", [(ts, g) for g in gone])
    new = len(seen - before)
    return {"kept": len(rows), "new": new, "removed": len(gone)}


def run(conn: sqlite3.Connection, *, authority: str | None = None, refresh: bool = False,
        link_leads: bool = True, session: requests.Session | None = None) -> dict:
    session = session or requests.Session()
    las = authorities(session)
    if authority:
        las = [a for a in las if authority.lower() in a["Name"].lower()]
        if not las:
            raise SystemExit(f"No local authority matches '{authority}'.")
    log.info(f"Food hygiene register: {len(las)} council file(s) to check.")
    totals = defaultdict(int)
    try:
        for i, la in enumerate(las, 1):
            code = str(la["LocalAuthorityIdCode"])
            key = META_PUBLISHED.format(code=code)
            if not refresh and db.get_meta(conn, key) == la["LastPublishedDate"]:
                totals["unchanged"] += 1
                continue
            r = session.get(la["FileName"], headers={"User-Agent": HEADERS["User-Agent"]}, timeout=120)
            r.raise_for_status()
            rows = parse_file(r.content)
            result = store(conn, code, rows)
            with db.transaction(conn):
                db.set_meta(conn, key, la["LastPublishedDate"])
            for k, v in result.items():
                totals[k] += v
            totals["files"] += 1
            log.info(f"[{i}/{len(las)}] {la['Name']}: {result['kept']:,} food businesses "
                     f"({result['new']} new, {result['removed']} left the register)")
            time.sleep(DELAY)
    except KeyboardInterrupt:
        log.warning("\n⚠  Interrupted — councils done so far are saved.")
    log.info(f"Downloaded {totals['files']} files ({totals['unchanged']} unchanged since last time): "
             f"{totals['new']:,} new businesses, {totals['removed']:,} left the register.")
    if link_leads:
        link(conn)
    return dict(totals)


# ── Linking to leads ──────────────────────────────────────────────────────────

_ADDRESS_NOISE = {"street", "road", "lane", "avenue", "london", "unit", "units", "floor", "ground", "first",
                  "level", "upper", "lower", "the", "and", "house", "building", "centre", "center", "shop", "suite",
                  "place", "square", "station", "market", "high"}
POSTCODE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?)\s*\d[A-Z]{2}\b", re.I)


def _address_words(address: str) -> set[str]:
    """Meaningful address tokens: house numbers and street names, not generic words."""
    words = set()
    for w in re.findall(r"[a-z0-9]+", (address or "").lower()):
        if w.isdigit() or (len(w) > 2 and w not in _ADDRESS_NOISE and not re.fullmatch(r"\d+[a-z]", w)):
            words.add(w)
    return words


def _district(address: str) -> str:
    m = POSTCODE.search(address or "")
    return m.group(1).upper() if m else ""


def link(conn: sqlite3.Connection) -> dict:
    """Match scraped leads to the register by normalised name, then place:
      * the lead has an address → it must share a house number or street name with the
        register's address (and the postcode district, when both have one);
      * no address on the lead → the name must be unique in that town.
    Ambiguous matches are left alone. Leads added from the register keep their link, and
    a pair rejected by hand is never matched again."""
    by_name: dict[str, list[dict]] = defaultdict(list)
    for r in conn.execute("SELECT fhrs_id, normalised_name, address, town, authority, postcode FROM hygiene "
                          "WHERE normalised_name != '' AND removed_at IS NULL"):
        by_name[r["normalised_name"]].append(dict(r))
    leads = conn.execute(
        "SELECT id, name, city, address, normalised_name, fhrs_id, fhrs_match FROM restaurants "
        "WHERE detail_scraped_at IS NOT NULL AND fhrs_match != 'added'").fetchall()
    rejected = {(lid, fid) for lid, fid in conn.execute("SELECT restaurant_id, fhrs_id FROM hygiene_rejections")}
    updates, counts = [], defaultdict(int)
    for lead in leads:
        norm = lead["normalised_name"] or text.normalise_name(lead["name"], lead["city"])
        candidates = [c for c in by_name.get(norm, []) if (lead["id"], c["fhrs_id"]) not in rejected]
        city = (lead["city"] or "").strip().lower()
        if city:
            candidates = [c for c in candidates if city in f"{c['address']} {c['authority']}".lower()]
        match, how = None, ""
        street = _address_words(lead["address"])
        if candidates and street:
            district = _district(lead["address"])
            scored = []
            for c in candidates:
                if district and c["postcode"] and _district(c["postcode"]) != district:
                    continue
                overlap = len(street & _address_words(f"{c['address']} {c['postcode']}"))
                if overlap:
                    scored.append((overlap, c))
            scored.sort(key=lambda x: -x[0])
            if scored and (len(scored) == 1 or scored[0][0] > scored[1][0]):
                match, how = scored[0][1], "name+street"
        elif len(candidates) == 1 and not text.is_generic_name(norm):
            match, how = candidates[0], "name+town"
        fid = match["fhrs_id"] if match else None
        if fid != lead["fhrs_id"]:
            updates.append((fid, how, lead["id"]))
        counts["linked" if fid else "unmatched"] += 1
    with db.transaction(conn):
        conn.executemany("UPDATE restaurants SET fhrs_id = ?, fhrs_match = ? WHERE id = ?", updates)
    log.info(f"Linked {counts['linked']:,} leads to the hygiene register ({counts['unmatched']:,} not found "
             "— not imported yet, renamed, or listed under a different name).")
    return dict(counts)


def add_as_lead(conn: sqlite3.Connection, fhrs_id: int) -> int:
    """Create a lead from a register entry (for businesses Foodyas doesn't list)."""
    h = conn.execute("SELECT * FROM hygiene WHERE fhrs_id = ?", (fhrs_id,)).fetchone()
    if h is None:
        raise LookupError(fhrs_id)
    existing = conn.execute("SELECT id FROM restaurants WHERE fhrs_id = ?", (fhrs_id,)).fetchone()
    if existing:
        return existing["id"]
    name = h["name"].title() if h["name"].isupper() else h["name"]
    name = re.sub(r"['’]S\b", "'s", name)
    osm = (conn.execute("SELECT website, phone, email FROM osm_places WHERE osm_ref = ?", (h["osm_ref"],)).fetchone()
           if h["osm_ref"] else None)
    ts = db.now()
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO restaurants (foodyas_url, name, city, category, address, website, phone, email, email_source, "
            "detail_scraped_at, created_at, updated_at, fhrs_id, fhrs_match) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'added')",
            (f"fhrs:{fhrs_id}", name, h["town"].title() if h["town"].isupper() else h["town"], h["business_type"],
             ", ".join(filter(None, [h["address"], h["postcode"]])),
             osm["website"] if osm else "", osm["phone"] if osm else "", osm["email"] if osm else "",
             "osm" if osm and osm["email"] else "", ts, ts, ts, fhrs_id))
    return cur.lastrowid


def reject_link(conn: sqlite3.Connection, restaurant_pk: int) -> None:
    """"Not this business": unlink, and never match this pair again."""
    row = conn.execute("SELECT fhrs_id FROM restaurants WHERE id = ?", (restaurant_pk,)).fetchone()
    with db.transaction(conn):
        if row and row["fhrs_id"]:
            conn.execute("INSERT OR IGNORE INTO hygiene_rejections (restaurant_id, fhrs_id) VALUES (?, ?)",
                         (restaurant_pk, row["fhrs_id"]))
        conn.execute("UPDATE restaurants SET fhrs_id = NULL, fhrs_match = '' WHERE id = ?", (restaurant_pk,))
