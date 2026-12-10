"""Clean, disqualify and score every scraped lead. Idempotent: re-run any time.

Steps, over all scraped restaurants at once (chain detection needs the whole set):
  1. normalise names; infer business type from "Ltd"/"Limited"
  2. clear junk emails (placeholders, platform/agency addresses shared by unrelated
     businesses, recruitment/press/privacy, tracking junk) — never a manual one
  3. disqualify: large chains (small chains qualify: one fixed price, no per-site fee),
     accommodation without a restaurant (hotels with one qualify), clubs/lounges/cinemas/theatres/festivals,
     music venues without food, delivery/meal-kit/manufacturer/wholesale/roaster/
     online shops, content creators, buffets, competitor customers, pubs with a
     third-party kitchen, closed businesses, and anything already contacted (matched
     on email, non-free email domain and normalised name)
  4. score: text fit + website findings + social activity → final score and tier
  5. flag for review: personal-looking address, domain mismatch, deleted social page,
     sensitive context, PECR business type

Personal-looking addresses (a gmail unrelated to the name) are KEPT — small
independents are the best target and often use them — just flagged.
A person's manual include/exclude always wins over the rules.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime

from outreach import companies_house, db, segments, text
from outreach.appconfig import AppConfig

log = logging.getLogger("outreach.qualify")

_R = lambda p: re.compile(p, re.I)  # noqa: E731

FOOD = _R(r"restaurant|cafe|café|caffe|coffee|tea ?room|tea house|bakery|baker|patisserie|takeaway|take away|"
          r"\bdeli\b|delicatessen|bistro|brasserie|diner|grill|kitchen|eatery|food|pizza|burger|sushi|ramen|noodle|"
          r"dessert|ice cream|gelato|cater|steakhouse|steak house|chippy|fish (&|and) chips|kebab|cuisine|sandwich|"
          r"juice|smoothie|brunch|breakfast|cr[eê]pe|donut|doughnut|cake|chocolat|street food|food truck|bbq|"
          r"barbecue|chicken|wings|tapas|meze|mezze|gastropub|canteen|dining|bagel|waffle|dumpling|bao")
PUB_OR_BAR = _R(r"\bpub\b|\bbar\b|\binn\b|tavern|cocktail|wine bar|brewery|taproom|tap room|nightclub|night club|"
                r"lounge|alehouse")
FOOD_MENTION = _R(r"\bfood\b|menu|kitchen|dining|lunch|dinner|meals?\b|roast|\beat\b|eats|dishes|brunch|"
                  r"breakfast|pizza|burger|tapas|small plates|bar snacks|pub grub")

HOTEL = _R(r"\bhotels?\b|\bresorts?\b")
RESTAURANT_MENTION = _R(r"restaurant|dining|brasserie|bistro|\bgrill\b|\bbar\b|menu|\bfood\b|kitchen|breakfast|"
                        r"brunch|lunch|dinner|afternoon tea|carvery|rosette|\bchef\b|\bmeals?\b|cuisine")

DELIVERY_PLATFORM = _R(r"meal kits?|recipe box|meal prep|meal plans?|ready meals delivered|grocery delivery|"
                       r"gousto|hello ?fresh|mindful chef|simply ?cook|deliveroo|just ?eat|uber ?eats|foodhub|"
                       r"food delivery (platform|app)")

DISQUALIFY_TEXT = [
    # Hotels are NOT here: a hotel with a restaurant is a good lead (and an existing customer type).
    ("accommodation without a restaurant", _R(r"bed (&|and) breakfast|\bb&b\b|guest ?house|hostel|\bmotel\b|"
                                              r"holiday (park|let|cottage)|serviced apartments?|self[- ]catering"), "cn"),
    ("members' club", _R(r"members'? club|private members|social club|golf club|country club|"
                         r"(cricket|rugby|football|tennis|sports|bowls|snooker|working ?men'?s) club"), "cn"),
    ("airport lounge", _R(r"airport lounge|\blounge\b.*\bairport|\bairport\b.*\blounge"), "cnd"),
    ("cinema or theatre", _R(r"\bcinemas?\b|\btheatres?\b|\btheaters?\b|playhouse|comedy club|opera house"), "cn"),
    ("festival organiser", _R(r"\bfestival\b"), "c"),
    # "Food Delivery Service" on its own is mostly ordinary takeaways — only the
    # platforms themselves and meal kits / meal prep are out.
    ("delivery platform or meal kit", DELIVERY_PLATFORM, "cn"),
    ("manufacturer or wholesaler", _R(r"manufactur|wholesal|distribut|\bsuppliers?\b|cash (&|and) carry|"
                                      r"food producer|food processing|importer"), "cn"),
    ("coffee roaster", _R(r"roaster|roastery|roasters"), "cn"),
    ("content creator", _R(r"blogger|\bblog\b|creator|influencer|public figure|food critic|recipes?\b|"
                           r"\bwriter\b|journalist|personal blog|media/news|news & media|magazine|"
                           r"tv show|podcast|community$"), "c"),
    ("content creator", _R(r"\bfood ?blog|\brecipes\b|\bfoodie\b.*\b(blog|reviews)"), "n"),
    ("buffet", _R(r"\bbuffets?\b|all you can eat"), "cnd"),
]
RETAIL_CATEGORY = _R(r"e-?commerce|online shop|online store|shopping (&|and) retail|retail company|"
                     r"product/service|\bbrand\b|grocery|supermarket|convenience store|food (&|and) beverage company|"
                     r"health food store|wine shop|off licen[cs]e|liquor store|butcher|fishmonger|"
                     r"farm shop|kitchen supplies|cookware")
MUSIC_VENUE = _R(r"music venue|concert|live music|nightclub|night club|arts cent(re|er)|event venue|"
                 r"event space|venue hire")
MENU_WORDS = _R(r"\bmenu\b|restaurant|\bcafe\b|café|dine|dining|takeaway|eat in|brunch|lunch|dinner|kitchen")
# Flag for a website that asks for no sales or marketing messages (form_leads skips these).
NO_SALES_FLAG = "website asks for no sales messages"
CLOSED_TEXT = _R(r"permanently closed|we have (now )?closed|closed (our doors )?for good|ceased trading")

FREE_FROM = _R(r"gluten[- ]?free|coeliac|celiac|dairy[- ]?free|free[- ]from|allergy[- ]friendly|allergens?\b|"
               r"nut[- ]free|egg[- ]free|food allerg")
STREET = _R(r"street food|market stall|food (truck|van|stand|stall|trailer)|\bvans?\b|\bstalls?\b|pop[- ]?ups?|"
            r"festivals?\b|\bmarkets?\b")
STREET_TRADER = _R(r"market stall|food (truck|van|stand|stall|trailer)|\bvan\b|\bstall\b|pop[- ]?up|"
                   r"catering (van|trailer)|horsebox")
MULTI_SITE_TEXT = _R(r"\b(two|three|four|five|both|all|our) (of our )?(sites|locations|branches|restaurants|shops|"
                     r"venues|cafes|cafés|bakeries)\b")
EVENTS = _R(r"\bevents?\b|catering|caterers?|private hire|private dining|weddings?|parties\b|functions?\b|"
            r"corporate")
CHANGING_MENU = _R(r"seasonal menu|changing menu|menu changes|changes (daily|weekly|regularly|with the seasons)|"
                   r"daily specials|specials board|weekly menu|seasonal produce|rotating menu|ever[- ]changing")
INDEPENDENT = _R(r"independent|family[- ]run|family[- ]owned|family business|husband and wife|small business|"
                 r"locally owned|run by a family")
VEGGIE = _R(r"\bvegan|vegetarian|plant[- ]based")
FULLY_VEGAN = _R(r"100% vegan|fully vegan|entirely vegan|completely vegan|all[- ]vegan|totally vegan|"
                 r"100% plant[- ]based|fully plant[- ]based|vegan (restaurant|cafe|café|bakery|kitchen|takeaway)")
LTD = _R(r"\b(ltd|limited|plc|llp)\b")


# ── Social activity ───────────────────────────────────────────────────────────

_DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d %B %Y", "%d %b %Y", "%B %d, %Y", "%b %d, %Y",
                 "%B %Y", "%b %Y", "%Y-%m", "%m/%Y")


def parse_date(value: str) -> date | None:
    value = (value or "").strip()
    if not value or not any(ch.isdigit() for ch in value):
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def social_state(status: str, last_post: str, today: date | None = None) -> str:
    """Normalise social activity to recent / quiet / stale / deleted / closed / age_gated / ''."""
    status = (status or "").strip().lower()
    if status in ("closed", "deleted", "age_gated"):
        return status
    posted = parse_date(last_post)
    if posted:
        months = ((today or date.today()) - posted).days / 30.4
        return "recent" if months <= 3 else "quiet" if months <= 12 else "stale"
    if status in ("recent", "quiet", "stale"):
        return status
    # Legacy free-text values from the hand-built CSV.
    if re.search(r"closed|goodbye|ceased", status):
        return "closed"
    if re.search(r"deleted|hidden|not found|unavailable", status):
        return "deleted"
    if re.search(r"18\+|age", status):
        return "age_gated"
    if re.search(r"no post|inactive|over a year|>\s*1 ?y", status):
        return "stale"
    return ""


SOCIAL_SCORES = {"recent": 2, "quiet": 0, "stale": -2, "deleted": -3, "age_gated": 0, "closed": 0, "": 0}


# ── Scoring one lead ──────────────────────────────────────────────────────────

def is_hotel(row: dict) -> bool:
    """A hotel/resort by category, or by name when the category isn't a food business."""
    c, n = row.get("category", ""), row.get("name", "")
    return bool(HOTEL.search(c) or (HOTEL.search(n) and not FOOD.search(c)))


def score_lead(row: dict, *, findings: dict, name_count: int, cfg: AppConfig) -> dict:
    """Text, web and social scores with reasons. Pure function (unit-tested)."""
    c, n, d = row.get("category", ""), row.get("name", ""), row.get("description", "")
    everything = f"{c} {n} {d}"
    reasons: list[str] = []
    fit = 0

    is_pub = bool(PUB_OR_BAR.search(c)) and not FOOD.search(c)
    if is_hotel(row) and not is_pub:
        if RESTAURANT_MENTION.search(f"{c} {d}"):
            fit += 3
            reasons.append("+3 hotel with a restaurant")
        else:
            reasons.append("+0 hotel — no restaurant mentioned")
    elif is_pub:
        if FOOD_MENTION.search(d):
            fit += 3
            reasons.append("+3 pub/bar serving food")
        else:
            reasons.append("+0 pub/bar with no food mentioned")
    elif FOOD.search(c) or (not c and FOOD.search(f"{n} {d}")):
        fit += 3
        reasons.append("+3 food business")
    else:
        reasons.append("+0 not clearly a food business")

    if FREE_FROM.search(everything):
        fit += 3
        reasons.append("+3 already highlights allergies / free-from")
    seg = segments.detect(c, n, d)
    if seg.hidden_allergens:
        fit += 2
        reasons.append(f"+2 {seg.noun}: many hidden allergens")
    if STREET.search(everything):
        fit += 2
        reasons.append("+2 street food / markets / pop-ups")
    if 2 <= name_count or MULTI_SITE_TEXT.search(d):
        fit += 2
        reasons.append(f"+2 several sites, one fixed price{f' ({name_count} sites)' if name_count >= 2 else ''}")
    if EVENTS.search(everything):
        fit += 1
        reasons.append("+1 events / catering / private hire")
    if CHANGING_MENU.search(d):
        fit += 1
        reasons.append("+1 menu changes often")
    if INDEPENDENT.search(d):
        fit += 1
        reasons.append("+1 independent / family-run")
    if VEGGIE.search(everything):
        fit += 1
        reasons.append("+1 vegan / vegetarian focus")
    email = row.get("email", "")
    if email and not text.is_free_email(email) and not text.domain_matches_business(email, n, row.get("website", "")):
        fit -= 2
        reasons.append("−2 email domain doesn't match the business")

    web = 0
    if findings:
        allergen = findings.get("allergen")
        if allergen in ("none", "ask_staff"):
            web += 2
            reasons.append("+2 website: no allergen info" if allergen == "none"
                           else "+2 website: only 'ask staff' about allergens")
        elif allergen == "data":
            web += 1
            reasons.append("+1 website: allergen data already exists (quick setup, good demo)")
        if findings.get("multi_site"):
            web += 2
            reasons.append("+2 website: several sites")
        if findings.get("street"):
            web += 1
            reasons.append("+1 website: street trading")
        if findings.get("events"):
            web += 1
            reasons.append("+1 website: events / catering")
        if findings.get("competitor"):
            web -= 8
            reasons.append(f"−8 website: already uses an allergen filter ({findings['competitor']})")
        if findings.get("retail_only"):
            web -= 5
            reasons.append("−5 website: retail only")
        if findings.get("third_party_kitchen"):
            web -= 6
            reasons.append("−6 website: kitchen run by a third party")
        if findings.get("buffet"):
            web -= 2
            reasons.append("−2 website: offers a buffet")

    social = social_state(row.get("social_status", ""), row.get("last_post", ""))
    social_score = SOCIAL_SCORES[social]
    if social and social_score:
        reasons.append(f"{social_score:+d} Facebook: {social}".replace("-", "−"))

    final = fit + web + social_score
    return {"fit_score": fit, "web_score": web if findings else None, "social_score": social_score,
            "final_score": final, "fit_tier": cfg.tier(final), "fit_reasons": reasons,
            "segment": seg.key, "social": social}


_chain_cache: dict[tuple, tuple[re.Pattern, dict[str, str]] | None] = {}


def _chain_matcher(chains: tuple[str, ...]):
    """One regex for all known chains (normalised once, not once per row)."""
    if chains not in _chain_cache:
        names = {text.normalise_name(c): c for c in chains if text.normalise_name(c)}
        _chain_cache[chains] = (re.compile(r"(?:^| )(" + "|".join(sorted(map(re.escape, names), key=len, reverse=True))
                                           + r")(?: |$)"), names) if names else None
    return _chain_cache[chains]


def disqualify_reason(row: dict, *, findings: dict, social: str, cfg: AppConfig) -> str:
    c, n, d = row.get("category", ""), row.get("name", ""), row.get("description", "")
    fields = {"c": c, "n": n, "d": d}
    matcher = _chain_matcher(tuple(cfg.qualify.known_chains))
    if matcher:
        m = matcher[0].search(row["normalised_name"])
        if m:
            return f"large chain: {matcher[1][m.group(1)]}"
    for reason, pattern, where in DISQUALIFY_TEXT:
        if any(pattern.search(fields[w]) for w in where):
            return reason
    if re.search(r"delivery", c, re.I) and DELIVERY_PLATFORM.search(d):
        return "delivery platform or meal kit"
    if RETAIL_CATEGORY.search(c) and not MENU_WORDS.search(f"{n} {d}"):
        return "shop selling products, no menu"
    if MUSIC_VENUE.search(c) and not FOOD_MENTION.search(d):
        return "venue without food"
    if social == "closed" or findings.get("closed") or CLOSED_TEXT.search(d):
        return "closed"
    if findings.get("competitor"):
        return f"already uses an allergen filter ({findings['competitor']})"
    if findings.get("buffet"):
        return "buffet (website mentions one)"
    if findings.get("third_party_kitchen") and PUB_OR_BAR.search(c):
        return "pub whose kitchen is run by a separate business"
    if text.norm_email(row.get("email")).startswith("franchis"):
        return "franchise address"
    return ""


# ── Run over the whole table ─────────────────────────────────────────────────

def website_group_counts(rows: list[dict]) -> dict[int, int]:
    """Branches sharing one website whose host matches their names (pepes.co.uk for
    "Pepe's Piri Piri Leeds", "Pepe's Brixton"…), by row id. Hosts that don't match the
    names (booking platforms, site builders) are ignored."""
    by_host: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        site = text.clean_website(r["website"])
        if site:
            by_host[text.site_host(site)].append(r)
    out: dict[int, int] = {}
    for host, group in by_host.items():
        if len(group) < 2:
            continue
        matching = sum(text.domain_matches_business(f"x@{host}", g["name"]) for g in group)
        if matching >= len(group) / 2:
            for g in group:
                out[g["id"]] = count_sites(group)
    return out


def same_business_counts(rows: list[dict]) -> dict[int, int]:
    """How many listings each row's business has (by row id).

    The same name alone isn't enough — "Royal Oak" or "Red Lion" are mostly
    unrelated pubs — so rows only count as one business when they share a
    normalised name AND a website host or a business email domain.
    """
    groups: dict[tuple, list[dict]] = defaultdict(list)
    keys: dict[int, list[tuple]] = {}
    for r in rows:
        name = r["normalised_name"]
        if not name or text.is_generic_name(name):
            keys[r["id"]] = []
            continue
        k = []
        site = text.clean_website(r["website"])
        if site:
            k.append((name, "site", text.site_host(site)))
        if r["email"] and not text.is_free_email(r["email"]):
            k.append((name, "mail", text.email_domain(r["email"])))
        keys[r["id"]] = k
        for key in k:
            groups[key].append(r)
    sites = {key: count_sites(group) for key, group in groups.items()}
    return {rid: max((sites[k] for k in ks), default=1) for rid, ks in keys.items()}


_ADDRESS_NOISE = {"road", "rd", "street", "st", "lane", "ln", "avenue", "ave", "unit", "ltd", "limited", "the",
                  "and", "of", "uk", "united", "kingdom", "england", "london", "floor", "ground", "shop", "suite"}


def _address_words(address: str, city: str) -> set[str]:
    city_words = set(re.findall(r"[a-z0-9]+", city.lower()))
    return {w for w in re.findall(r"[a-z0-9]+", address.lower())
            if w not in _ADDRESS_NOISE and w not in city_words and (len(w) > 1 or w.isdigit())}


def count_sites(group: list[dict]) -> int:
    """Distinct locations in a group of listings. Foodyas often lists one venue twice
    (two Facebook pages), with the address written differently or missing, so listings
    in the same town only count as separate sites when their addresses clearly differ."""
    by_city: dict[str, list[set[str]]] = defaultdict(list)
    for r in group:
        city = (r.get("city") or "").strip().lower()
        by_city[city].append(_address_words(r.get("address") or "", city))
    total = 0
    for addresses in by_city.values():
        sites: list[set[str]] = []
        for words in addresses:
            if not words:
                continue
            same = next((site for site in sites
                         if len(words & site) / min(len(words), len(site)) >= 0.5), None)
            if same is not None:
                same |= words
            else:
                sites.append(set(words))
        total += max(1, len(sites))
    return total


def _findings_by_key(conn: sqlite3.Connection) -> dict[str, dict]:
    return {r["url_key"]: json.loads(r["findings"] or "{}")
            for r in conn.execute("SELECT url_key, findings FROM website_attempts WHERE findings != '{}'")}


_COLUMNS = ("id, name, city, address, category, description, website, email, email_source, business_type, "
            "manual_status, contacted, social_status, last_post, sensitive_note, normalised_name, contact_name")


def _population(conn: sqlite3.Connection, targets: list[dict]) -> list[dict]:
    """Rows that can affect the targets' chain/several-sites counts: same name or email domain."""
    names = {text.normalise_name(r["name"], r["city"]) for r in targets} - {""}
    domains = {text.email_domain(r["email"]) for r in targets if r["email"] and not text.is_free_email(r["email"])}
    ids = {r["id"] for r in targets}
    extra: list[dict] = []
    if names:
        extra += [dict(r) for r in conn.execute(
            f"SELECT {_COLUMNS} FROM restaurants WHERE detail_scraped_at IS NOT NULL "
            f"AND normalised_name IN ({','.join('?' * len(names))})", list(names))]
    for d in domains:
        extra += [dict(r) for r in conn.execute(
            f"SELECT {_COLUMNS} FROM restaurants WHERE detail_scraped_at IS NOT NULL AND email LIKE ?", (f"%@{d}",))]
    hosts = {text.site_host(text.clean_website(r["website"])) for r in targets if text.clean_website(r["website"])}
    for h in hosts - {""}:
        extra += [dict(r) for r in conn.execute(
            f"SELECT {_COLUMNS} FROM restaurants WHERE detail_scraped_at IS NOT NULL AND website LIKE ?", (f"%{h}%",))]
    for name in {r["name"] for r in targets}:
        extra += [dict(r) for r in conn.execute(
            f"SELECT {_COLUMNS} FROM restaurants WHERE detail_scraped_at IS NOT NULL AND name = ?", (name,))]
    seen, out = set(ids), list(targets)
    for r in extra:
        if r["id"] not in seen:
            seen.add(r["id"])
            out.append(r)
    return out


def rescore(conn: sqlite3.Connection, cfg: AppConfig, ids: list[int]) -> dict:
    """Qualify just these leads (fast enough to run after an edit in the UI)."""
    return run(conn, cfg, ids=ids)


def run(conn: sqlite3.Connection, cfg: AppConfig, ids: list[int] | None = None) -> dict:
    if ids:
        targets = [dict(r) for r in conn.execute(
            f"SELECT {_COLUMNS} FROM restaurants WHERE detail_scraped_at IS NOT NULL "
            f"AND id IN ({','.join('?' * len(ids))})", ids)]
        everyone = _population(conn, targets)
    else:
        targets = everyone = [dict(r) for r in conn.execute(
            f"SELECT {_COLUMNS} FROM restaurants WHERE detail_scraped_at IS NOT NULL")]
        log.info(f"Qualifying {len(targets):,} scraped restaurants…")
    target_ids = {r["id"] for r in targets}
    rows = everyone
    findings_by_key = _findings_by_key(conn)
    ts = db.now()

    # 1. Normalise names.
    for r in rows:
        if r["id"] in target_ids or not r["normalised_name"]:
            r["normalised_name"] = text.normalise_name(r["name"], r["city"])
        r["flags"] = []

    # 2. Clear junk emails (a person's manual choice is only flagged).
    cleared = 0
    removed: dict[int, str] = {}   # row id → why its address was removed (its drafts follow)
    for r in rows:
        problem = text.email_problem(r["email"]) if r["email"] else ""
        if problem:
            if r["email_source"] == "manual":
                r["flags"].append(f"check address: {problem}")
            else:
                r["flags"].append(f"removed {r['email']} ({problem})")
                removed[r["id"]] = f"{r['email']} was removed ({problem})"
                r["email"], r["email_source"] = "", ""
                cleared += 1

    # 3. Shared business domains: a chain (domain matches the names) or an
    #    agency/platform address used by unrelated businesses (clear it).
    by_domain: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r["email"] and not text.is_free_email(r["email"]):
            by_domain[text.email_domain(r["email"])].append(r)
    domain_sites: dict[str, int] = {}   # a business domain shared by branches of one business
    for domain, group in by_domain.items():
        if len(group) < 2:
            continue
        matching = sum(text.domain_matches_business(g["email"], g["name"], g["website"]) for g in group)
        if matching >= len(group) / 2:
            domain_sites[domain] = count_sites(group)
        elif len(group) > cfg.qualify.shared_domain_rows:
            for g in group:
                if g["email_source"] != "manual":
                    g["flags"].append(f"removed {g['email']} (shared by {len(group)} unrelated businesses)")
                    removed[g["id"]] = f"{g['email']} was removed (shared by {len(group)} unrelated businesses)"
                    g["email"], g["email_source"] = "", ""
                    cleared += 1

    name_counts = same_business_counts(rows)
    host_sites = website_group_counts(rows)
    names_per_email: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        if r["email"]:
            names_per_email[r["email"]].add(r["normalised_name"])

    # 4. Already contacted: by address, by non-free domain, by normalised name.
    # A send that bounced reached nobody: it doesn't make the business "contacted" (its
    # lead, now on another address, and its sister sites stay leads).
    bounced = "SELECT email FROM email_sends WHERE outcome = 'bounced'"
    sent_emails = {e for (e,) in conn.execute(f"SELECT email FROM ({db.CONTACTED_EMAILS_SQL}) "
                                              f"WHERE email NOT IN ({bounced})")}
    sent_emails |= {e for (e,) in conn.execute("SELECT email FROM drafts WHERE status = 'sent' AND email != '' "
                                               f"AND email NOT IN ({bounced})")}
    contacted_ids = {i for (i,) in conn.execute("SELECT DISTINCT restaurant_id FROM drafts WHERE status = 'sent' "
                                                f"AND email NOT IN ({bounced})")}
    sent_domains = {text.email_domain(e) for e in sent_emails if e and not text.is_free_email(e)}
    contacted_names = {r["normalised_name"] for r in rows
                       if r["normalised_name"] and (r["email"] in sent_emails or r["contacted"].strip()
                                                    or r["id"] in contacted_ids)}

    companies = {row["restaurant_id"]: row for row in conn.execute("SELECT * FROM companies_house")}
    counts: Counter = Counter()
    updates = []
    for r in rows:
        if r["id"] not in target_ids:
            continue
        findings = findings_by_key.get(db.website_key(text.clean_website(r["website"]))) if r["website"] else None
        findings = findings or {}
        domain = text.email_domain(r["email"]) if r["email"] and not text.is_free_email(r["email"]) else ""
        n_count = max(name_counts.get(r["id"], 1), domain_sites.get(domain, 1), host_sites.get(r["id"], 1))
        scored = score_lead(r, findings=findings, name_count=n_count, cfg=cfg)
        reason = disqualify_reason(r, findings=findings, social=scored["social"], cfg=cfg)
        contacted_self = r["id"] in contacted_ids or r["email"] in sent_emails or r["contacted"].strip()
        if not reason:
            if n_count > cfg.qualify.large_chain_listings:
                reason = f"large chain: {n_count} sites"
            elif not contacted_self and (
                    (r["email"] and text.email_domain(r["email"]) in sent_domains)
                    or r["normalised_name"] in contacted_names):
                reason = "already contacted (same business: matching domain or name)"

        flags = r["flags"]
        if 2 <= n_count <= cfg.qualify.large_chain_listings:
            flags.append(f"small chain: {n_count} sites on Foodyas — check how many it really has and who decides")
        if is_hotel(r) and not RESTAURANT_MENTION.search(f"{r['category']} {r['description']}"):
            flags.append("hotel: check it has a restaurant")
        if r["email"] and len(names_per_email[r["email"]]) > 1:
            flags.append(f"same address on {len(names_per_email[r['email']])} differently named businesses — check it's theirs")
        if r["email"] and text.personal_looking(r["email"], r["name"]):
            flags.append("personal-looking address (kept)")
        if r["email"] and not text.domain_matches_business(r["email"], r["name"], r["website"]):
            flags.append("email domain doesn't match the business")
        if scored["social"] == "deleted":
            flags.append("Facebook page deleted or hidden — check manually")
        if findings.get("no_sales"):
            flags.append(f"{NO_SALES_FLAG}: “{findings['no_sales'][:80]}”")
        if r["sensitive_note"].strip():
            flags.append(f"sensitive: {r['sensitive_note'].strip()}")
        ch = companies.get(r["id"])
        if ch and ch["status"] == "matched" and ch["company_status"] in companies_house.NOT_TRADING:
            flags.append(f"Companies House: {ch['company_name']} is {ch['company_status'].replace('-', ' ')}"
                         + (f" (since {ch['ceased_on']})" if ch["ceased_on"] else "") + " — check it still trades")
        if ch and ch["status"] in ("matched", "possible") and not r["contact_name"].strip():
            directors = json.loads(ch["directors"] or "[]")
            if directors:
                flags.append(f"Companies House director{'s' if len(directors) > 1 else ''}: {', '.join(directors[:3])}"
                             + (f" (possible match: {ch['company_name']}, check it's theirs)"
                                if ch["status"] == "possible" else "")
                             + " — set a contact name to greet them by name")
        business_type = r["business_type"]
        if business_type == "unknown" and LTD.search(r["name"]):
            business_type = "corporate"
        if business_type in ("sole_trader", "partnership"):
            flags.append("PECR: sole trader/partnership — needs prior consent, won't be sent")
        elif business_type == "unknown":
            flags.append("PECR: business type unknown")

        counts["disqualified" if reason and r["manual_status"] != "include" else "qualified"] += 1
        counts[f"tier {scored['fit_tier']}"] += 0 if reason else 1
        updates.append((r["normalised_name"], r["email"], r["email_source"], business_type, reason,
                        scored["fit_score"], scored["web_score"], scored["social_score"],
                        scored["final_score"], scored["fit_tier"], json.dumps(scored["fit_reasons"]),
                        json.dumps(flags), scored["segment"], ts, r["id"]))

    with db.transaction(conn):
        conn.executemany(
            "UPDATE restaurants SET normalised_name = ?, email = ?, email_source = ?, business_type = ?, "
            "disqualified = ?, fit_score = ?, web_score = ?, social_score = ?, final_score = ?, fit_tier = ?, "
            "fit_reasons = ?, flags = ?, segment = ?, scored_at = ? WHERE id = ?", updates)
        # Drafts follow a removed address: unsent first emails lose it and approved
        # ones go back to review, so nothing goes to an address judged junk.
        for rid, why in removed.items():
            if rid in target_ids:
                db.retarget_drafts(conn, rid, "", unapprove_note=f"{why}. Add the right address before approving.")
    counts["emails_cleared"] = cleared
    from outreach import drafts   # drafts imports from this module
    with db.transaction(conn):
        counts["draft_flags_updated"] = drafts.refresh_flags(conn, cfg, list(target_ids) if ids else None)
    if ids:
        return dict(counts)
    log.info(f"  Qualified: {counts['qualified']:,}   Disqualified: {counts['disqualified']:,}   "
             f"Junk emails cleared: {cleared}")
    log.info(f"  Tiers (qualified): A {counts['tier A']:,} · B {counts['tier B']:,} · C {counts['tier C']:,}")
    return dict(counts)


def disqualification_summary(conn: sqlite3.Connection, limit: int = 20) -> list[tuple[str, int]]:
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT CASE WHEN disqualified LIKE 'large chain%' THEN 'large chain' ELSE disqualified END AS reason, COUNT(*) "
        "FROM restaurants WHERE disqualified != '' GROUP BY reason ORDER BY 2 DESC LIMIT ?", (limit,))]
