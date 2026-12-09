"""Cleaning and classifying the messy scraped fields: names, websites, emails.

Rules come from doing this by hand on the 51k-row Foodyas export:
  * websites carry trailing commas, are http-only, or point at social/ordering platforms
  * emails include placeholders, platform/agency addresses shared across unrelated
    businesses, recruitment/press/privacy inboxes and tracking-code junk
  * personal-looking addresses (a gmail unrelated to the name) are often the best
    contact at a small independent — keep them, just flag them
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit

# ── Emails ────────────────────────────────────────────────────────────────────

# The lookbehind makes matches start only at the beginning of a run of address
# characters. Without it, a long run with no "@" (minified code, encoded data) is
# rescanned from every position: quadratic, minutes or hours on a 1.5 MB page.
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}")
_EMAIL_SHAPE = re.compile(r"^[a-z0-9_%+'-]+(\.[a-z0-9_%+'-]+)*@[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,24}$")
_FILE_TLDS = {"js", "css", "png", "jpg", "jpeg", "gif", "svg", "webp", "ico", "json", "php", "html", "pdf"}

FREE_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "ymail.com", "rocketmail.com",
    "outlook.com", "outlook.co.uk", "hotmail.com", "hotmail.co.uk", "live.com", "live.co.uk",
    "msn.com", "icloud.com", "me.com", "mac.com", "aol.com", "aol.co.uk", "protonmail.com",
    "proton.me", "btinternet.com", "btopenworld.com", "sky.com", "virginmedia.com",
    "talktalk.net", "mail.com", "zoho.com", "gmx.com", "gmx.co.uk", "tiscali.co.uk",
    "ntlworld.com", "blueyonder.co.uk",
}

# Ordering platforms, agencies, ticketing, link-in-bio and site builders: an address
# on these domains belongs to the platform (or is shared by unrelated businesses).
PLATFORM_EMAIL_DOMAINS = {
    "justorderonline.co.uk", "zpos.co.uk", "deliveroo.co.uk", "deliveroo.com", "just-eat.co.uk",
    "justeat.com", "ubereats.com", "uber.com", "opentable.com", "opentable.co.uk",
    "tripadvisor.com", "tripadvisor.co.uk", "linktr.ee", "eventbrite.com", "eventbrite.co.uk",
    "designmynight.com", "flipdish.com", "sumup.com", "squareup.com", "toasttab.com",
    "resdiary.com", "sevenrooms.com", "wix.com", "wixpress.com", "squarespace.com",
    "godaddy.com", "shopify.com", "change.org", "facebook.com", "fb.com", "instagram.com",
    "google.com", "yelp.com", "yelp.co.uk", "booking.com", "groupon.co.uk",
    # Press and guides: a crawler picks these up from "as featured in" links.
    "theguardian.com", "guardian.co.uk", "bbc.co.uk", "timeout.com", "standard.co.uk",
    "telegraph.co.uk", "thetimes.co.uk", "independent.co.uk", "dailymail.co.uk", "mirror.co.uk",
    "metro.co.uk", "eveningstandard.co.uk", "squaremeal.co.uk", "hardens.com", "michelin.com",
    "eater.com", "theinfatuation.com", "food.gov.uk", "gov.uk", "nhs.net",
}

_JUNK_DOMAIN_PARTS = ("sentry", "wixpress", "example.", "domain.com", "yourdomain", "email.com",
                      "cloudflare", "jquery", "bootstrap", "schema.org", "wordpress")
_JUNK_LOCAL = re.compile(
    r"^(no-?reply|donotreply|do-not-reply|privacy|gdpr|dpo|dataprotection|data\.protection|abuse|"
    r"postmaster|webmaster|hostmaster|mailer-daemon|jobs?|careers?|recruit(ment|ing)?|hr|vacancies|"
    r"press|media|pr|newsroom|unsubscribe|test|example|yourname|your\.?name|name|user|email|"
    r"franchis(e|ing)|investors?)$")
# Specific placeholder addresses seen in the data.
PLACEHOLDER_EMAILS = {"admin@gmail.com", "example@email.co.uk", "info@gmail.com", "test@test.com",
                      "email@email.com", "name@domain.com", "user@domain.com"}


def norm_email(email: str | None) -> str:
    return (email or "").strip().strip(".,;:").lower()


def email_domain(email: str) -> str:
    return norm_email(email).rsplit("@", 1)[-1] if "@" in (email or "") else ""


def is_free_email(email: str) -> bool:
    return email_domain(email) in FREE_EMAIL_DOMAINS


def email_problem(email: str | None) -> str:
    """Why an address must not be used ('' if it's fine)."""
    e = norm_email(email)
    if not e:
        return "empty"
    if "%" in e or "u00" in e:
        return "encoded junk"
    if not _EMAIL_SHAPE.match(e) or len(e) > 80:
        return "malformed"
    if e in PLACEHOLDER_EMAILS:
        return "placeholder"
    local, domain = e.rsplit("@", 1)
    if domain.rsplit(".", 1)[1] in _FILE_TLDS or re.search(r"@\dx\.", e):
        return "file name, not an address"
    if any(part in domain for part in _JUNK_DOMAIN_PARTS):
        return "tracking/library junk"
    if domain in PLATFORM_EMAIL_DOMAINS or any(domain.endswith("." + d) for d in PLATFORM_EMAIL_DOMAINS):
        return "platform address"
    if _JUNK_LOCAL.match(local):
        return f"{local}@ is not a business contact"
    return ""


def plausible_email(email: str | None) -> bool:
    return email_problem(email) == ""


# ── Names ─────────────────────────────────────────────────────────────────────

_NON_LATIN = re.compile(r"[^\u0000-ɏ‘’]")  # keep Latin incl. accents, curly quotes
_LEGAL = re.compile(r"\b(ltd|limited|plc|llp|llc|inc|co\.? ?uk|uk)\b\.?", re.I)
_NAME_NOISE = re.compile(r"\((official|officiel|ltd|uk)\)|\bofficial\b", re.I)


def _cut_suffixes(name: str) -> str:
    for sep in (" - ", " – ", " — ", "|", ",", " @ ", "•"):
        if sep in name:
            name = name.split(sep)[0]
    return name


def normalise_name(name: str, city: str = "") -> str:
    """Comparable form of a business name, for spotting chains and duplicates."""
    n = _cut_suffixes(name or "")
    n = unicodedata.normalize("NFKD", n)
    n = "".join(c for c in n if not unicodedata.combining(c)).lower()
    n = _LEGAL.sub(" ", n)
    n = n.replace("&", " and ").replace("'", "").replace("’", "")
    n = re.sub(r"[^a-z0-9 ]+", " ", n)
    words = [w for w in n.split() if w not in ("the", "official", "london")]
    if city:
        city_words = normalise_name(city).split() if city.lower() != "london" else []
        if city_words and words[-len(city_words):] == city_words and len(words) > len(city_words):
            words = words[:-len(city_words)]
    return " ".join(words)


def greeting_name(name: str, city: str = "") -> tuple[str, bool]:
    """Name to use in "Hi {name} team,". Returns (name, looks_odd).

    Strips non-Latin scripts, emoji, "(Official)", "Ltd", "London", underscores and
    anything after " - ", "|" or ","; fixes "'S" → "'s". Odd-looking results are
    flagged so the draft gets a closer look in the review queue.
    """
    n = _cut_suffixes(name or "")
    n = _NON_LATIN.sub(" ", n).replace("_", " ")
    n = _NAME_NOISE.sub(" ", n)
    n = re.sub(r"\b(ltd|limited|plc)\b\.?", " ", n, flags=re.I)
    n = re.sub(r"\blondon\b", " ", n, flags=re.I)
    if city and city.lower() != "london":
        n = re.sub(rf"\s+{re.escape(city)}\s*$", " ", n, flags=re.I)
    n = re.sub(r"['’]S\b", "'s", n)
    n = re.sub(r"\s+", " ", n).strip(" .-&")
    words = re.findall(r"[a-zà-ÿ']+", n.lower())
    odd = (not n or len(n) > 40 or len(n) < 3 or any(ch.isdigit() for ch in n)
           or (n.isupper() and len(n) > 4)
           or (bool(city) and city.lower() in n.lower())
           or (bool(words) and all(w in _GENERIC_WORDS for w in words)))
    return n, odd


def is_generic_name(normalised: str) -> bool:
    """A name made only of generic words ("cafe", "indian restaurant") identifies nobody."""
    words = normalised.split()
    return not words or all(w in _GENERIC_WORDS for w in words)


# Names made only of these read badly: "Hi Turkish Restaurant team".
_GENERIC_WORDS = {
    "restaurant", "restaurants", "cafe", "café", "takeaway", "take", "away", "kitchen", "grill",
    "bar", "pub", "bakery", "food", "foods", "and", "the", "of", "&", "indian", "chinese", "thai",
    "turkish", "italian", "pizza", "kebab", "house", "shop", "coffee", "tea", "room", "bistro",
    "street", "catering", "caterers", "lounge", "diner", "express", "fish", "chips", "chip",
}


# ── Websites ──────────────────────────────────────────────────────────────────

PLATFORM_SITES = re.compile(
    r"facebook\.|fb\.com|instagram\.|linktr\.ee|tiktok\.|twitter\.|(^|\.)x\.com|youtube\.|youtu\.be|"
    r"deliveroo\.|ubereats\.|just-eat\.|justeat\.|opentable\.|tripadvisor\.|google\.|goo\.gl|"
    r"editor\.wix\.com|wix\.com/|etsy\.|amazon\.|square\.site|order\.online|flipdish|sumup|wa\.me|"
    r"foodhub\.|menulog|resdiary\.|sevenrooms\.|eventbrite\.|whatsapp\.|"
    # URL shorteners and link-in-bio pages: shared by unrelated businesses, not a website
    r"(^|//|\.)(t\.co|bit\.ly|spr\.ly|s\.id|nuvi\.me|tinyurl\.com|ow\.ly|buff\.ly|rebrand\.ly|shor\.by|"
    r"cutt\.ly|is\.gd|lnk\.bio|linkin\.bio|beacons\.ai|taplink\.cc|msha\.ke|linkr\.bio|direct\.me)(/|$)", re.I)


def clean_website(url: str | None) -> str:
    """A crawlable homepage URL, or '' for blanks and social/platform links."""
    url = (url or "").split(",")[0].split(" ")[0].strip()
    if not url or PLATFORM_SITES.search(url):
        return ""
    if not re.match(r"https?://", url, re.I):
        url = "https://" + url
    return url if site_host(url) and "." in site_host(url) else ""


def site_host(url: str) -> str:
    try:
        host = urlsplit(url if "//" in url else "https://" + url).netloc.lower()
    except ValueError:  # e.g. stray brackets read as a broken IPv6 address
        return ""
    host = host.split("@")[-1].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def _stem(domain: str) -> str:
    parts = domain.split(".")
    # foo.co.uk → foo ; foo.com → foo ; shop.foo.com → foo
    if len(parts) >= 3 and parts[-2] in ("co", "org", "ac", "gov", "ltd", "me", "net"):
        return parts[-3]
    return parts[-2] if len(parts) >= 2 else domain


def domain_matches_business(email: str, name: str, website: str = "") -> bool:
    """Does a business (non-free) email domain plausibly belong to this business?"""
    domain = email_domain(email)
    if not domain or domain in FREE_EMAIL_DOMAINS:
        return True
    if website and clean_website(website):
        host = site_host(clean_website(website))
        if domain == host or domain.endswith("." + host) or _stem(domain) == _stem(host):
            return True
    stem = re.sub(r"[^a-z0-9]", "", _stem(domain))
    squashed = re.sub(r"[^a-z0-9]", "", normalise_name(name))
    if len(stem) < 3 or not squashed:   # "t" (t.co) would match almost any name
        return False
    if stem in squashed or squashed in stem:
        return True
    words = [w for w in normalise_name(name).split() if len(w) >= 4]
    return any(w in stem for w in words)


def personal_looking(email: str, name: str) -> bool:
    """A free-mail address whose inbox name has nothing to do with the business."""
    if not is_free_email(email):
        return False
    local = re.sub(r"[^a-z]", "", norm_email(email).split("@")[0])
    words = [w for w in normalise_name(name).split() if len(w) >= 4]
    return not any(w in local for w in words)
