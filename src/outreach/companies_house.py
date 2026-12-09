"""Companies House lookup: is the business a company (PECR), is it still trading, and
who are its directors (a name to greet instead of "Hi X team").

Uses the free Companies House public data API. It needs an API key: register at
https://developer.company-information.service.gov.uk/, create an application with a
"REST" key, and put the key in config/companies_house.txt (gitignored) or the
COMPANIES_HOUSE_API_KEY environment variable. Limit: 600 requests per 5 minutes.

Matching is deliberately strict, because a trading name ("Spice Hut") is often not
the company's name ("ABC Foods Ltd"):
  matched  — same name (ignoring Ltd/Limited/The, punctuation) and the same postcode
             district or town. Sets business_type to corporate when it was unknown.
  possible — same name, but only one such company and no location to confirm it.
             Shown for a person to check; changes nothing.
  none     — nothing with that name. Says nothing about sole traders, who aren't
             registered: business_type stays unknown.
Results are kept in `companies_house`, one row per lead; qualify turns them into
flags (dissolved company, directors' names).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field

import requests

from outreach import db, text
from outreach.settings import Settings

log = logging.getLogger("outreach.companies_house")

API = "https://api.company-information.service.gov.uk"
COMPANY_PAGE = "https://find-and-update.company-information.service.gov.uk/company/{number}"
DEFAULT_LIMIT = 100
DEFAULT_DELAY = 0.6            # 600 requests / 5 minutes = one every 0.5 s
TIMEOUT = 15

# Corporate bodies can receive B2B email under PECR; a limited partnership is not one.
CORPORATE_TYPES = {
    "ltd", "plc", "llp", "private-unlimited", "private-unlimited-nsc", "old-public-company",
    "private-limited-guarant-nsc", "private-limited-guarant-nsc-limited-exemption",
    "private-limited-shares-section-30-exemption", "royal-charter", "industrial-and-provident-society",
    "registered-society-non-jurisdictional", "charitable-incorporated-organisation",
    "scottish-charitable-incorporated-organisation", "uk-establishment", "registered-overseas-entity",
}
PARTNERSHIP_TYPES = {"limited-partnership", "scottish-partnership"}
NOT_TRADING = {"dissolved", "liquidation", "receivership", "administration", "voluntary-arrangement",
               "converted-closed", "insolvency-proceedings", "removed", "closed"}
DIRECTOR_ROLES = {"director", "llp-member", "llp-designated-member", "corporate-director"}

POSTCODE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?)\s*(\d[A-Z]{2})\b", re.I)
_SUFFIX = re.compile(r"\b(limited|ltd|plc|llp|the|t/a|uk)\b")


class ApiError(Exception):
    pass


def api_key(settings: Settings) -> str:
    """The key from COMPANIES_HOUSE_API_KEY or config/companies_house.txt ('' if none)."""
    key = os.environ.get("COMPANIES_HOUSE_API_KEY", "").strip()
    path = settings.config_dir / "companies_house.txt"
    if not key and path.exists():
        lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()]
        key = next((ln.split("=", 1)[-1].strip() for ln in lines if ln and not ln.startswith("#")), "")
    return key


class Client:
    def __init__(self, key: str, delay: float = DEFAULT_DELAY):
        self.session = requests.Session()
        self.session.auth = (key, "")
        self.delay = delay
        self._last = 0.0

    def get(self, path: str, **params) -> dict:
        for attempt in range(2):
            wait = self._last + self.delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            resp = self.session.get(API + path, params=params, timeout=TIMEOUT)
            if resp.status_code == 429 and attempt == 0:
                log.warning("  Rate limited by Companies House: waiting a minute…")
                time.sleep(60)
                continue
            if resp.status_code == 404:
                return {}
            if resp.status_code == 401:
                raise ApiError("the API key was rejected (401). Check config/companies_house.txt.")
            if resp.status_code >= 400:
                raise ApiError(f"HTTP {resp.status_code} for {path}")
            return resp.json()
        raise ApiError("rate limited twice in a row")


def company_key(name: str) -> str:
    """Comparable form of a business or company name."""
    s = (name or "").lower().replace("&", " and ").replace("'", "")
    s = _SUFFIX.sub(" ", re.sub(r"[^a-z0-9/ ]+", " ", s))
    return " ".join(s.split())


def outward(postcode: str) -> str:
    m = POSTCODE.search(postcode or "")
    return m.group(1).upper() if m else ""


def person_name(officer_name: str) -> str:
    """'SMITH, John Andrew' → 'John Smith'."""
    if "," not in officer_name:
        return officer_name.title().strip()
    surname, rest = officer_name.split(",", 1)
    first = rest.split()[0] if rest.split() else ""
    first = first if first.lower() not in ("mr", "mrs", "ms", "miss", "dr") else (rest.split()[1:2] or [""])[0]
    return f"{first.title()} {surname.strip().title()}".strip()


@dataclass
class Result:
    status: str                      # matched | possible | none
    company_number: str = ""
    company_name: str = ""
    company_type: str = ""
    company_status: str = ""
    ceased_on: str = ""
    directors: list[str] = field(default_factory=list)


def match(lead: dict, items: list[dict]) -> tuple[str, dict | None]:
    """(status, item) for a lead among search results."""
    names = {company_key(lead.get("name", "")), company_key(lead.get("normalised_name", ""))} - {""}
    same_name = [i for i in items if company_key(i.get("title", "")) in names]
    if not same_name:
        return "none", None
    place = outward(lead.get("address", ""))
    city = (lead.get("city") or "").strip().lower()

    def here(item: dict) -> bool:
        addr = item.get("address") or {}
        return bool((place and outward(addr.get("postal_code", "")) == place)
                    or (city and (addr.get("locality") or "").strip().lower() == city))
    local = [i for i in same_name if here(i)]
    if local:
        local.sort(key=lambda i: i.get("company_status") != "active")   # an active one first
        return "matched", local[0]
    if len(same_name) == 1:
        return "possible", same_name[0]
    return "none", None


def lookup(client: Client, lead: dict) -> Result:
    query = text.greeting_name(lead.get("name", ""), lead.get("city", ""))[0] or lead.get("name", "")
    items = client.get("/search/companies", q=query, items_per_page=20).get("items", [])
    status, item = match(lead, items)
    if not item:
        return Result("none")
    number = item.get("company_number", "")
    officers = client.get(f"/company/{number}/officers", items_per_page=20).get("items", []) if number else []
    directors = [person_name(o.get("name", "")) for o in officers
                 if o.get("officer_role") in DIRECTOR_ROLES and not o.get("resigned_on")
                 and o.get("officer_role") != "corporate-director"]
    return Result(status, number, item.get("title", ""), item.get("company_type", ""),
                  item.get("company_status", ""), item.get("date_of_cessation", ""), directors[:5])


def save(conn: sqlite3.Connection, lead: dict, result: Result) -> bool:
    """Store a result; set business_type when it was unknown and the match is sure.
    Returns whether business_type changed."""
    conn.execute(
        "INSERT INTO companies_house (restaurant_id, status, company_number, company_name, company_type, "
        "company_status, ceased_on, directors, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(restaurant_id) DO UPDATE SET status = excluded.status, company_number = excluded.company_number, "
        "company_name = excluded.company_name, company_type = excluded.company_type, "
        "company_status = excluded.company_status, ceased_on = excluded.ceased_on, "
        "directors = excluded.directors, checked_at = excluded.checked_at",
        (lead["id"], result.status, result.company_number, result.company_name, result.company_type,
         result.company_status, result.ceased_on, json.dumps(result.directors), db.now()))
    if result.status != "matched" or lead.get("business_type") not in ("", "unknown"):
        return False
    new = ("corporate" if result.company_type in CORPORATE_TYPES else
           "partnership" if result.company_type in PARTNERSHIP_TYPES else "")
    if new:
        conn.execute("UPDATE restaurants SET business_type = ?, updated_at = ? WHERE id = ?", (new, db.now(), lead["id"]))
    return bool(new)


def targets(conn: sqlite3.Connection, *, city: str | None = None, limit: int | None = DEFAULT_LIMIT,
            recheck: bool = False) -> list[dict]:
    """Tier A/B qualifying leads with an email whose business type is unknown, best first."""
    sql = (f"SELECT r.* FROM restaurants r WHERE r.email != '' AND r.fit_tier IN ('A', 'B') AND {db.QUALIFIES_SQL} "
           "AND r.business_type IN ('', 'unknown')")
    if not recheck:
        sql += " AND r.id NOT IN (SELECT restaurant_id FROM companies_house)"
    params: list = []
    if city:
        sql += " AND r.city = ? COLLATE NOCASE"
        params.append(city)
    sql += " ORDER BY r.final_score DESC, r.id"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return [dict(r) for r in conn.execute(sql, params)]


def run(conn: sqlite3.Connection, settings: Settings, *, limit: int | None = DEFAULT_LIMIT, city: str | None = None,
        recheck: bool = False, client: Client | None = None) -> dict:
    if client is None:
        key = api_key(settings)
        if not key:
            raise SystemExit("No Companies House API key. Register (free) at "
                             "https://developer.company-information.service.gov.uk/, create a REST key, and put it in "
                             f"{settings.config_dir / 'companies_house.txt'}.")
        client = Client(key)
    leads = targets(conn, city=city, limit=limit, recheck=recheck)
    log.info(f"Companies House: looking up {len(leads)} leads (tier A/B with an email, business type unknown)…")
    counts = {"matched": 0, "possible": 0, "none": 0, "corporate": 0, "errors": 0}
    try:
        for n, lead in enumerate(leads, 1):
            try:
                result = lookup(client, lead)
            except (ApiError, requests.RequestException) as exc:
                counts["errors"] += 1
                log.error(f"  [{n}/{len(leads)}] {lead['name']}: {exc}")
                if isinstance(exc, ApiError) and "401" in str(exc):
                    break
                continue
            with db.transaction(conn):
                typed = save(conn, lead, result)
            counts[result.status] += 1
            counts["corporate"] += typed
            detail = (f"{result.company_name} ({result.company_type}, {result.company_status})"
                      + (f", directors: {', '.join(result.directors)}" if result.directors else "")
                      if result.company_number else "no company with that name")
            log.info(f"  [{n}/{len(leads)}] {lead['name']}: {result.status} — {detail}")
    except KeyboardInterrupt:
        log.warning("Interrupted — results so far are saved.")
    log.info(f"Matched {counts['matched']} (business type set on {counts['corporate']}), possible "
             f"{counts['possible']}, not found {counts['none']}, errors {counts['errors']}.")
    return counts


def for_lead(conn: sqlite3.Connection, pk: int) -> dict | None:
    row = conn.execute("SELECT * FROM companies_house WHERE restaurant_id = ?", (pk,)).fetchone()
    if not row:
        return None
    out = dict(row)
    out["directors"] = json.loads(out["directors"] or "[]")
    out["url"] = COMPANY_PAGE.format(number=out["company_number"]) if out["company_number"] else ""
    return out
