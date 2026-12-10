"""Find contact emails on restaurants' own websites, and read fit signals while there.

Ported from the hand-tested `find_emails.py`:
  * visit the homepage plus up to 3 same-host pages whose path looks like contact,
    get-in-touch, about, find-us, book, reserve, enquire, catering, events or privacy
    (contact pages first)
  * extract emails from mailto: links, Cloudflare `data-cfemail`, "name [at] domain
    [dot] co [dot] uk" spellings and a plain regex; drop junk (see text.email_problem)
  * pick the best address: the site's own domain first, then info@/hello@/contact@/
    bookings@…; keep every address found
  * be polite: robots.txt, an honest User-Agent, 0.5 s between requests to a site,
    12 s timeout, pages capped at 1.5 MB, http fallback when https fails
  * every site gets a status: found / no email on site / blocked by robots.txt /
    site unreachable

While on the site it also records findings used by the fit score: allergen info
(none / "ask staff" only / allergen data exists), several sites, street trading,
events and catering, buffets, retail-only, a third-party kitchen, an existing
allergen filter tool (a competitor's customer) and closure notices.

Results are keyed by website (never by row position), stored in `website_attempts`,
and copied to every restaurant sharing that website.
"""

from __future__ import annotations

import html as htmllib
import json
import logging
import re
import sqlite3
import threading
import time
import urllib.robotparser
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import unquote, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from outreach import db, text

log = logging.getLogger("outreach.website")

USER_AGENT = "Mozilla/5.0 (compatible; AllergenieContactFinder/1.0; +https://allergenie.co.uk)"
TIMEOUT = 12            # connect, and each read: a slow site can still trickle for ever…
PAGE_DEADLINE = 25      # …so a page gets this many seconds in total, keeping what arrived
SITE_DEADLINE = 120     # and a site this long before its remaining pages are skipped
MAX_BYTES = 1_500_000
ROBOTS_MAX_BYTES = 200_000
EXTRA_PAGES = 3
PAGE_DELAY = 0.5
DEFAULT_WORKERS = 8
# After this many unreachable sites in a row, check our own connection: if it's down,
# stop without recording them (so they aren't written off); if it works, the sites
# really are gone (lapsed domains come in runs), so record them and carry on.
MAX_CONSECUTIVE_UNREACHABLE = 10
# Big, always-up sites: reaching any one of them means the connection works.
PROBE_URLS = ("https://www.google.com/", "https://www.bbc.co.uk/", "https://www.cloudflare.com/")
PROBE_TIMEOUT = 10

HEADERS = {"User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.8", "Accept-Language": "en-GB,en;q=0.8"}

CONTACT_HINT = re.compile(r"contact|get-in-touch|getintouch|about|find-us|findus|visit|enquir|book|reserv|"
                          r"catering|events|privacy", re.I)
CONTACT_FIRST = re.compile(r"contact|get-in-touch|getintouch", re.I)
GOOD_PREFIX = ("info", "hello", "contact", "enquiries", "enquiry", "bookings", "booking", "reservations",
               "eat", "hi", "events", "catering", "orders", "office", "manager", "admin")

STATUS_FOUND = "found"
STATUS_NONE = "no email on site"
STATUS_ROBOTS = "blocked by robots.txt"
STATUS_UNREACHABLE = "site unreachable"

_robots: dict[str, urllib.robotparser.RobotFileParser] = {}
_robots_lock = threading.Lock()
# Set on Stop/Ctrl+C: crawls in progress end at their next page instead of finishing the site.
_stop = threading.Event()


class Stopped(Exception):
    pass


# ── Fetching ──────────────────────────────────────────────────────────────────

def _read(r: requests.Response, max_bytes: int, deadline: float) -> bytes:
    """The body, up to max_bytes, stopping at the deadline (what arrived is kept)."""
    raw = bytearray()
    for chunk in r.iter_content(65536):
        raw += chunk
        if len(raw) >= max_bytes or time.monotonic() > deadline or _stop.is_set():
            break
    return bytes(raw[:max_bytes])


def fetch(url: str, session: requests.Session) -> tuple[str, str]:
    """GET a page. Returns (final_url, html); html is '' for non-text responses."""
    with session.get(url, timeout=TIMEOUT, headers=HEADERS, stream=True, allow_redirects=True) as r:
        r.raise_for_status()
        ctype = r.headers.get("Content-Type", "")
        if "html" not in ctype and "text" not in ctype:
            return r.url, ""
        raw = _read(r, MAX_BYTES, time.monotonic() + PAGE_DEADLINE)
        return r.url, raw.decode(r.encoding or "utf-8", "replace")


def network_ok() -> str:
    """The first probe site that answers (any HTTP status), or '' if none does."""
    for url in PROBE_URLS:
        try:
            requests.head(url, timeout=PROBE_TIMEOUT, headers=HEADERS, allow_redirects=False).close()
            return url
        except requests.RequestException:
            continue
    return ""


def allowed(url: str, session: requests.Session) -> bool:
    parts = urlsplit(url)
    root = f"{parts.scheme}://{parts.netloc}"
    with _robots_lock:
        rp = _robots.get(root)
    if rp is None:
        rp = urllib.robotparser.RobotFileParser()
        try:
            with session.get(root + "/robots.txt", timeout=TIMEOUT, headers=HEADERS, stream=True) as r:
                body = _read(r, ROBOTS_MAX_BYTES, time.monotonic() + PAGE_DEADLINE) if r.status_code == 200 else b""
            rp.parse(body.decode(r.encoding or "utf-8", "replace").splitlines())
        except requests.RequestException:
            rp.parse([])  # unreachable robots.txt: treated as allowed
        with _robots_lock:
            _robots[root] = rp
    return rp.can_fetch(USER_AGENT, url)


# ── Extraction ────────────────────────────────────────────────────────────────

def decode_cf_email(hexstr: str) -> str:
    """Decode Cloudflare's email obfuscation: the first byte is the XOR key."""
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return ""


def emails_in(page: str) -> set[str]:
    """Every usable address on a page."""
    raw = htmllib.unescape(page)
    found: set[str] = set()
    for m in re.finditer(r'mailto:([^"\'?>\s]+)', raw, re.I):
        found.add(unquote(m.group(1)))
    for m in re.finditer(r'data-cfemail="([0-9a-fA-F]+)"', raw):
        found.add(decode_cf_email(m.group(1)))
    # "name [at] site [dot] co [dot] uk". (?<!\s) lets a match start only where a run of
    # whitespace starts: a bare leading \s* is retried from every space of a long run
    # (quadratic, hours on a 1.5 MB page, and it blocks every thread while it runs).
    deob = re.sub(r"(?<!\s)\s*[\[\(]\s*at\s*[\]\)]\s*", "@", raw, flags=re.I)
    deob = re.sub(r"(?<!\s)\s*[\[\(]\s*dot\s*[\]\)]\s*", ".", deob, flags=re.I)
    found.update(text.EMAIL_RE.findall(deob))
    return {e for e in (text.norm_email(x) for x in found) if text.plausible_email(e)}


def contact_links(page: str, base: str, limit: int = EXTRA_PAGES) -> list[str]:
    """Same-host links that look like contact/about/booking pages, contact first."""
    host = text.site_host(base)
    seen: set[str] = set()
    out: list[str] = []
    for m in re.finditer(r'href=["\']([^"\'#]+)', page, re.I):
        u = urljoin(base, htmllib.unescape(m.group(1)))
        p = urlsplit(u)
        if p.scheme not in ("http", "https") or text.site_host(u) != host:
            continue
        if CONTACT_HINT.search(p.path) and u not in seen:
            seen.add(u)
            out.append(u)
    out.sort(key=lambda u: (0 if CONTACT_FIRST.search(u) else 1, len(u)))
    return out[:limit]


def rank_emails(emails: set[str] | list[str], site: str) -> list[str]:
    """Best first: the site's own domain, then a role prefix (info@, hello@…), then shortest."""
    host = text.site_host(site)
    stem = host.split(".")[0]

    def rank(e: str):
        local, dom = e.split("@")
        own = dom == host or dom.endswith("." + host) or stem in dom
        good = local in GOOD_PREFIX or local.startswith(GOOD_PREFIX)
        return (0 if own else 1, 0 if good else 1, len(e), e)

    return sorted(emails, key=rank)


def best_email(emails: set[str] | list[str], site: str) -> str:
    ranked = rank_emails(emails, site)
    return ranked[0] if ranked else ""


PHONE_RE = re.compile(r"(?:(?:\+44\s?|0)(?:\d\s?){9,10})")
TEL_HREF_RE = re.compile(r'href="tel:([^"]+)"', re.I)


def normalise_phone(raw: str) -> str:
    digits = re.sub(r"[^\d+]", "", raw)
    if digits.startswith("+44"):
        digits = "0" + digits[3:]
    if digits.startswith("44") and len(digits) == 12:
        digits = "0" + digits[2:]
    return digits


def phones_in(page: str, page_text: str) -> set[str]:
    found = set()
    for raw in TEL_HREF_RE.findall(page) + PHONE_RE.findall(page_text):
        num = normalise_phone(raw)
        if 10 <= len(num) <= 11 and num.startswith("0"):
            found.add(num)
    return found


# ── Findings (fit signals) ────────────────────────────────────────────────────

_F = lambda p: re.compile(p, re.I)  # noqa: E731
ALLERGEN_PDF = _F(r"href=[\"'][^\"']*(allergen|allergy|allergies)[^\"']*\.pdf")
ALLERGEN_DATA = _F(r"allergen (menu|matrix|chart|guide|information sheet|list|table)|allergy (menu|matrix|chart)|"
                   r"allergens? (are |is )?(listed|shown|marked) (next to|on|against|for) (each|every|all)")
ASK_STAFF = _F(r"(inform|speak to|ask|tell|let) (a member of|one of|our|your)[^.]{0,40}(staff|team|server)"
               r"[^.]{0,80}(allerg|dietary)|(allerg|dietary)[^.]{0,120}(inform|speak to|ask|tell|let)[^.]{0,30}"
               r"(staff|team|server|member)")
ALLERGEN_WORD = _F(r"allerg")
MULTI_SITE = _F(r"\b(our (other )?(sites|locations|branches|restaurants|venues|shops|cafes|cafés|bakeries|kitchens)\b|"
                r"both (of our )?(sites|locations|branches|restaurants|venues|shops)|"
                r"find (a|your nearest|your local) (branch|location|restaurant|shop|cafe)|all (our|of our) (locations|branches))")
STREET = _F(r"\b(market stall|food truck|food van|street food (van|stall|truck|trader)|our (van|stall|truck|trailer)|"
            r"find us at [^.]{0,40}market|pop-?up|street food markets?|festival season)\b")
EVENTS = _F(r"\b(catering|private hire|private dining|private parties|weddings?|corporate events?|event menus?|"
            r"outside catering|hire (the|our) (venue|space|restaurant))\b")
BUFFET = _F(r"\bbuffets?\b")
RETAIL = _F(r"\b(add to (basket|cart|bag)|shop now|checkout|view basket|free (uk )?delivery on orders)\b")
MENU = _F(r"\b(menu|book a table|reserve a table|dine in|eat in|table booking|our dishes|starters|mains)\b")
THIRD_PARTY_KITCHEN = _F(r"kitchen (is )?(run|operated|managed) by|kitchen residen(cy|ce)|in residence|"
                         r"resident kitchen|food (is )?(provided|served|run) by [^.]{0,40}(kitchen|residency)")
CLOSED = _F(r"permanently closed|we have (now )?closed|closed (our doors )?for good|sadly (we )?(have )?closed|"
            r"ceased trading|closing (our doors )?for the (last|final) time")


# Contact forms (spot-checked by hand, Dec 2026: 9 of 12 right; the misses were cookie
# banners, a hotel parent site's form and a table-booking form).
#  * A <form> counts when it has a message box (a <textarea>, or a field named
#    message/comment/enquiry/body) AND an email field, and isn't a cookie banner,
#    search, login, newsletter, comment, review (TripAdvisor) or checkout form.
#  * A form asking for two or more of date, time, party size/covers/guests (or named
#    booking/reservation) is a booking form: recorded apart, never used as contact.
#  * Builders that draw the form with JavaScript (no fields in the HTML) count from
#    their container or iframe. Only element classes, ids and iframe sources are read:
#    a plugin's script or stylesheet (e.g. Contact Form 7's, loaded on every page) is
#    not a form.
FORM_JS_CLASS = _F(r"\bnf-form-cont\b|\bsqs-block-form\b|\bwixui-form\b|\bhbspt-form\b|\bwpforms-container\b")
FORM_IFRAME = _F(r"docs\.google\.com/forms|forms\.gle/|typeform\.com/to/|form\.jotform\.com|jotform\.com/|"
                 r"tally\.so/(r|embed)/|forms\.office\.com|forms\.zohopublic|cognitoforms\.com|formstack\.com")
FORM_SCRIPT = _F(r"hbspt\.forms\.create|js\.hsforms\.net/forms")
FORM_NOT_CONTACT = _F(r"comment|search|checkout|cart|basket|login|log-in|sign-?in|password|newsletter|subscribe|"
                      r"mailing|cookie|consent|gdpr|\bcli-|cmplz|tripadvisor|\breview")
FORM_BOOKING_NAME = _F(r"\bbook|reserv|\btable")
FORM_CONTACT = _F(r"contact|enquir|inquir|message|get.?in.?touch")
FIELD_MESSAGE = _F(r"message|comment|enquir|inquir|body|question|details")
FIELD_EMAIL = _F(r"e-?mail")
FIELD_BOOKING = _F(r"covers|party.?size|no\.? ?of (people|guests)|number of (people|guests|diners)|\bguests\b|"
                   r"\bpax\b|arrival|reservation|booking")
FORM_CAPTCHA = _F(r"recaptcha|g-recaptcha-response|h-captcha|hcaptcha|cf-turnstile|challenges\.cloudflare\.com/turnstile|"
                  r"frc-captcha|friendlycaptcha")
# reCAPTCHA v3 (Contact Form 7 only supports v3) and invisible v2: nothing to tick.
CAPTCHA_INVISIBLE = _F(r"recaptcha/api\.js\?[^\"']*render=(?!explicit)|grecaptcha\.execute|data-size=[\"']invisible|"
                       r"wpcf7[_-]recaptcha")
SHOPIFY_CONTACT = _F(r"contact\[body\]")


def _describe(tag) -> str:
    return " ".join([str(tag.get("id", "")), " ".join(tag.get("class") or []), str(tag.get("action", "")),
                     str(tag.get("name", "")), str(tag.get("aria-label", ""))])


def _field_text(el, soup) -> str:
    bits = [el.get("name", ""), el.get("id", ""), el.get("placeholder", ""), el.get("aria-label", ""),
            el.get("autocomplete", "")]
    if el.get("id"):
        label = soup.find("label", attrs={"for": el["id"]})
        if label:
            bits.append(label.get_text(" "))
    if el.find_parent("label"):
        bits.append(el.find_parent("label").get_text(" "))
    return " ".join(str(b) for b in bits)


def form_kind(page: str) -> str:
    """'contact', 'booking' or '' for the best form on a page (see above)."""
    if not page:
        return ""
    lower = page.lower()
    if "<form" not in lower and "<iframe" not in lower and not FORM_JS_CLASS.search(page) \
            and not FORM_SCRIPT.search(page):
        return ""
    soup = BeautifulSoup(page, "html.parser")
    booking = False
    for form in soup.find_all("form"):
        about = _describe(form)
        fields = form.find_all(["input", "textarea", "select"])
        texts = [(f.name, (f.get("type") or "").lower(), _field_text(f, soup)) for f in fields]
        if FORM_NOT_CONTACT.search(about) and not FORM_CONTACT.search(about):
            continue
        visible = [t for t in texts if t[1] not in ("hidden", "submit", "button", "reset", "image")]
        if visible and all(t[1] in ("checkbox", "radio") for t in visible):
            continue                                # consent toggles, filters
        signals = sum([any(t[1] == "date" or re.search(r"\bdate\b", t[2], re.I) for t in visible),
                       any(t[1] == "time" or re.search(r"\btime\b", t[2], re.I) for t in visible),
                       any(FIELD_BOOKING.search(t[2]) for t in visible)])
        if signals >= 2 or (FORM_BOOKING_NAME.search(about) and not FORM_CONTACT.search(about)):
            booking = True
            continue
        message = any(t[0] == "textarea" and not re.search(r"g-recaptcha|h-captcha", t[2]) for t in visible) \
            or any(t[1] in ("", "text") and FIELD_MESSAGE.search(t[2]) for t in visible)
        email = any(t[1] == "email" or FIELD_EMAIL.search(t[2]) for t in visible)
        if message and email:
            return "contact"
    for tag in soup.find_all(class_=True):
        if FORM_JS_CLASS.search(" ".join(tag.get("class") or [])):
            return "contact"
    for frame in soup.find_all("iframe", src=True):
        if FORM_IFRAME.search(frame["src"]):
            return "contact"
    if any(FORM_SCRIPT.search(sc.string or "") for sc in soup.find_all("script")):
        return "contact"
    return "booking" if booking else ""


def has_contact_form(page: str) -> bool:
    return form_kind(page) == "contact"


def captcha_on(page: str) -> str:
    """'visible', 'invisible' (reCAPTCHA v3 and the like: nothing for a person to do)
    or '' for a contact-form page. Shopify adds hCaptcha when the form is sent."""
    if CAPTCHA_INVISIBLE.search(page) and not re.search(r"g-recaptcha\b(?!-response)|h-captcha\b(?!-response)|"
                                                        r"cf-turnstile", page, re.I):
        return "invisible"
    if FORM_CAPTCHA.search(page) or SHOPIFY_CONTACT.search(page):
        return "visible"
    return ""


def same_site(url: str, site: str) -> bool:
    """`url` is on the business's own website (the same host, or a subdomain either way)."""
    a, b = text.site_host(url), text.site_host(site)
    return bool(a and b) and (a == b or a.endswith("." + b) or b.endswith("." + a))


# The business asking visitors not to send sales or marketing messages.
_KINDS = r"(?:sales|marketing|advertising|seo|cold|solicitations?|unsolicited)"
_ASKS = r"(?:enquiries|inquiries|calls|emails|e-mails|messages|pitches|offers|requests|approaches)"
NO_SALES = _F(
    rf"(?:^|[.!?:]\s+|please\s+)(?:do not|don't) (?:use this (?:form|page|address) |contact us |email us |send (?:us )?)?"
    rf"(?:for |with |regarding |about )?(?:any )?{_KINDS}[ -]{_ASKS}|"
    rf"\bno {_KINDS} {_ASKS}(?:(?: or | and |, ){_ASKS})?,? please|\bplease,? no {_KINDS}\b|"
    rf"\b(?:this form|this (?:email|inbox|address)) is not (?:to be used )?for (?:sales|marketing|advertising|solicitation)|"
    rf"\bwe (?:do not|don't) (?:accept|respond to|reply to|welcome) (?:unsolicited|sales|marketing|cold)\b")


def findings_for(pages: list[str], competitor_markers: tuple[str, ...] = ()) -> dict:
    """Fit signals from the HTML of every page visited on a site."""
    joined_html = "\n".join(pages)
    page_text = " ".join(BeautifulSoup(p, "html.parser").get_text(" ") for p in pages)
    page_text = re.sub(r"\s+", " ", page_text)
    lower = page_text.lower()

    if ALLERGEN_PDF.search(joined_html) or ALLERGEN_DATA.search(page_text):
        allergen = "data"
    elif ASK_STAFF.search(page_text):
        allergen = "ask_staff"
    elif ALLERGEN_WORD.search(page_text):
        allergen = "mentioned"
    else:
        allergen = "none"
    competitor = next((m for m in competitor_markers if m.lower() in lower), "")
    no_sales = NO_SALES.search(page_text)
    return {
        "allergen": allergen,
        "multi_site": bool(MULTI_SITE.search(page_text)),
        "street": bool(STREET.search(page_text)),
        "events": bool(EVENTS.search(page_text)),
        "buffet": bool(BUFFET.search(page_text)),
        "retail_only": bool(RETAIL.search(page_text)) and not MENU.search(page_text),
        "third_party_kitchen": bool(THIRD_PARTY_KITCHEN.search(page_text)),
        "competitor": competitor,
        "closed": bool(CLOSED.search(page_text)),
        "no_sales": no_sales.group(0).strip() if no_sales else "",
    }


# ── Crawl one site ────────────────────────────────────────────────────────────

def crawl(site: str, competitor_markers: tuple[str, ...] = (), extra_pages: int = EXTRA_PAGES,
          delay: float = PAGE_DELAY) -> dict:
    """Crawl one site. Never raises: failures come back as a status."""
    result = {"best": "", "found_on": "", "emails": [], "phones": [], "status": "", "findings": {}}
    session = requests.Session()
    pages, all_emails, where, phones, htmls = [site], set(), {}, set(), []
    form_url, captcha, booking_url = "", "", ""
    give_up = time.monotonic() + SITE_DEADLINE
    try:
        for i, url in enumerate(pages):
            if _stop.is_set():
                raise Stopped()
            if i > 0 and time.monotonic() > give_up:
                break                       # use the pages we have
            if not allowed(url, session):
                result["status"] = result["status"] or STATUS_ROBOTS
                continue
            try:
                final, page = fetch(url, session)
            except requests.RequestException:
                if i == 0 and url.startswith("https://"):
                    final, page = fetch("http://" + url[8:], session)  # some small sites have no https
                elif i == 0:
                    raise
                else:
                    continue
            htmls.append(page)
            if not form_url and same_site(final, site):     # never a parent company's or platform's form
                kind = form_kind(page)
                if kind == "contact":
                    form_url, captcha = final, captcha_on(page)
                elif kind == "booking" and not booking_url:
                    booking_url = final
            for e in emails_in(page):
                all_emails.add(e)
                where.setdefault(e, final)
            phones |= phones_in(page, BeautifulSoup(page, "html.parser").get_text(" ") if page else "")
            if i == 0:
                pages.extend(contact_links(page, final, extra_pages))
            time.sleep(delay)
        best = best_email(all_emails, site)
        findings = findings_for(htmls, competitor_markers) if htmls else {}
        if htmls:
            findings["contact_form"] = form_url
            findings["form_captcha"] = captcha
            findings["booking_form"] = booking_url
        result.update(best=best, found_on=where.get(best, ""), emails=sorted(all_emails),
                      phones=sorted(phones), findings=findings,
                      status=STATUS_FOUND if best else (result["status"] or STATUS_NONE))
    except Stopped:
        raise
    except Exception as exc:  # noqa: BLE001 — any failure is just "unreachable"
        result["status"] = f"{STATUS_UNREACHABLE} ({type(exc).__name__})"
    return result


# ── Runner ───────────────────────────────────────────────────────────────────

def select_targets(conn: sqlite3.Connection, *, city: str | None = None, retry_failed: bool = False,
                   fill_phones: bool = False, limit: int | None = None,
                   include_with_email: bool = False, check_forms: bool = False) -> list[dict]:
    """One entry per crawlable website (chains share one crawl). `check_forms`: tier A/B
    leads' sites not yet checked for a contact form, whether or not the lead has an email."""
    sql = ("SELECT id, name, website, email, phone FROM restaurants r "
           f"WHERE website != '' AND detail_scraped_at IS NOT NULL AND {db.QUALIFIES_SQL}")
    params: list = []
    if check_forms:
        sql += " AND contact_form IS NULL AND fit_tier IN ('A', 'B')"   # the leads worth a form message
    elif fill_phones:
        sql += " AND phone = ''"
    elif not include_with_email:
        sql += " AND email = ''"
    if city:
        sql += " AND city = ? COLLATE NOCASE"
        params.append(city)
    rows = conn.execute(sql + " ORDER BY COALESCE(final_score, -99) DESC, id", params).fetchall()

    if fill_phones or check_forms:
        skip: set[str] = set()
    elif retry_failed:
        skip = {r[0] for r in conn.execute("SELECT url_key FROM website_attempts WHERE emails != '[]'")}
    else:
        skip = {r[0] for r in conn.execute("SELECT url_key FROM website_attempts")}

    seen, targets = set(), []
    for r in rows:
        site = text.clean_website(r["website"])
        key = db.website_key(site) if site else ""
        if not site or key in skip or key in seen:
            continue
        seen.add(key)
        targets.append({"id": r["id"], "name": r["name"], "website": r["website"], "site": site})
    return targets[:limit] if limit else targets


def apply_result(conn: sqlite3.Connection, website: str, result: dict) -> int:
    """Record a crawl and fill every restaurant with this website. Returns rows given an email."""
    site = text.clean_website(website)
    key = db.website_key(site)
    filled = 0
    with db.transaction(conn):
        db.record_website_attempt(conn, site, result["emails"], result["phones"], status=result["status"],
                                  best=result["best"], found_on=result["found_on"], findings=result["findings"])
        # Never hand a lead an address known not to work (or that's suppressed): use the next best.
        best = result["best"]
        if best and db.bad_reason(conn, best):
            best = next((e for e in rank_emails(result["emails"], site)
                         if text.plausible_email(e) and not db.bad_reason(conn, e)), "")
        host = key.split("/")[0]
        for row in conn.execute("SELECT id, website, email, phone FROM restaurants "
                                "WHERE website LIKE ?", (f"%{host}%",)).fetchall():
            if db.website_key(text.clean_website(row["website"])) != key:
                continue
            if best and not row["email"]:
                db.set_email(conn, row["id"], best, "website")
                filled += 1
            if "contact_form" in result["findings"]:
                conn.execute("UPDATE restaurants SET contact_form = ? WHERE id = ?",
                             (result["findings"]["contact_form"], row["id"]))
            if result["phones"] and not row["phone"]:
                conn.execute("UPDATE restaurants SET phone = ?, updated_at = ? WHERE id = ?",
                             (result["phones"][0], db.now(), row["id"]))
    return filled


def run(conn: sqlite3.Connection, *, limit: int | None = None, extra_pages: int = EXTRA_PAGES,
        delay: float = PAGE_DELAY, city: str | None = None, retry_failed: bool = False,
        test: bool = False, fill_phones: bool = False, workers: int = DEFAULT_WORKERS,
        competitor_markers: tuple[str, ...] = (), include_with_email: bool = False,
        check_forms: bool = False) -> dict:
    done = conn.execute("SELECT COUNT(*), SUM(best != '' OR emails != '[]') FROM website_attempts").fetchone()
    if done[0] and not test:
        log.info(f"{done[0]} websites crawled before ({done[1] or 0} with email). "
                 "Pass --retry-failed to re-check the empty ones.")
    targets = select_targets(conn, city=city, retry_failed=retry_failed, fill_phones=fill_phones,
                             limit=limit, include_with_email=include_with_email, check_forms=check_forms)
    log.info("=" * 60)
    log.info("  Website email finder" + ("  [TEST MODE]" if test else "") + (f"  [city: {city}]" if city else ""))
    log.info(f"  Sites     : {len(targets)} to crawl (highest fit score first)")
    log.info(f"  Pages     : homepage + up to {extra_pages} contact/about pages, {delay}s apart")
    log.info(f"  Workers   : {workers}")
    log.info("=" * 60)
    if not targets:
        log.info("Nothing to do. Use --retry-failed to re-check sites that had no email.")
        return {"checked": 0, "with_email": 0}

    checked = with_email = 0
    unreachable: list[tuple[dict, dict]] = []  # consecutive, not yet recorded
    start = time.time()

    class NetworkDown(Exception):
        pass

    def record_unreachable() -> None:  # the network is fine — those sites really are down
        nonlocal checked
        for t, r in unreachable:
            apply_result(conn, t["website"], r)
        checked += len(unreachable)
        unreachable.clear()

    def handle(n: int, target: dict, result: dict) -> None:
        nonlocal checked, with_email
        label = f"[{n}/{len(targets)}] {target['name']}  ({target['site']})"
        if result["status"].startswith(STATUS_UNREACHABLE) and not test:
            unreachable.append((target, result))
            log.info(f"{label}  ✗ {result['status']}")
            if len(unreachable) >= MAX_CONSECUTIVE_UNREACHABLE:
                reached = network_ok()
                if not reached:
                    raise NetworkDown()
                log.info(f"  {len(unreachable)} sites in a row unreachable, but the connection works "
                         f"({reached} answered): those sites are gone. Recording them and carrying on.")
                record_unreachable()
            return
        record_unreachable()
        checked += 1
        form = "  ☐ contact form" if result["findings"].get("contact_form") else ""
        if result["best"]:
            with_email += 1
            extra = f"  (+{len(result['emails']) - 1} more)" if len(result["emails"]) > 1 else ""
            log.info(f"{label}  ✉ {result['best']}{extra}{form}")
        else:
            log.info(f"{label}  – {result['status']}{form}")
        if test:
            print("\t".join([target["name"], target["site"], result["status"], result["best"] or "-",
                             "; ".join(result["emails"]) or "-", json.dumps(result["findings"])]))
        else:
            apply_result(conn, target["website"], result)
        if checked % 25 == 0:
            rate = checked / max(time.time() - start, 1)
            log.info(f"  {checked}/{len(targets)} sites, {with_email} emails, "
                     f"about {(len(targets) - checked) / max(rate, 1e-9) / 60:.0f} min left")

    def safe_crawl(target: dict) -> dict:
        return crawl(target["site"], competitor_markers, extra_pages, delay)

    _stop.clear()
    try:
        if workers <= 1:
            for n, target in enumerate(targets, 1):
                handle(n, target, safe_crawl(target))
        else:
            pool = ThreadPoolExecutor(max_workers=workers)
            futures = {pool.submit(safe_crawl, t): t for t in targets}
            try:
                for n, fut in enumerate(as_completed(futures), 1):
                    handle(n, futures[fut], fut.result())
            finally:
                # Sites still being crawled stop at their next page (unrecorded: they're
                # crawled again next run), so Stop takes seconds, not as long as the slowest site.
                _stop.set()
                pool.shutdown(wait=True, cancel_futures=True)
    except (KeyboardInterrupt, Stopped):
        log.warning("\n⚠  Interrupted — progress so far is saved.")
    except NetworkDown:
        log.error(f"\n⚠  {MAX_CONSECUTIVE_UNREACHABLE} sites in a row were unreachable, and so were "
                  f"{', '.join(PROBE_URLS)}: your connection looks down. Stopping; those sites were not "
                  "marked as crawled.")
        unreachable.clear()
    record_unreachable()  # a short unreachable streak at the very end

    log.info("=" * 60)
    log.info(f"  Sites with email : {with_email} / {checked} checked")
    log.info("=" * 60)
    return {"checked": checked, "with_email": with_email}


def candidate_emails(conn: sqlite3.Connection, website: str) -> list[str]:
    """Every address the crawler found for this website (the row only stores the best)."""
    site = text.clean_website(website)
    if not site:
        return []
    row = conn.execute("SELECT emails FROM website_attempts WHERE url_key = ?",
                       (db.website_key(site),)).fetchone()
    return [e for e in json.loads(row["emails"]) if text.plausible_email(e)] if row else []


def attempt_for(conn: sqlite3.Connection, website: str) -> sqlite3.Row | None:
    site = text.clean_website(website)
    if not site:
        return None
    return conn.execute("SELECT * FROM website_attempts WHERE url_key = ?", (db.website_key(site),)).fetchone()
