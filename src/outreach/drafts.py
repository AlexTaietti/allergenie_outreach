"""Write tailored cold emails into a review queue. Nothing is sent from here.

Full version (the playbook structure, in this order):
  1. Subject: Allergen info for {name}
  2. Hi {name} team,  — or the contact's first name if known
  3. "I run Allergenie, a digital allergen menu for {segment}." + one sentence about
     the allergens in that cuisine/business type. No compliment opener, no flattery.
  4. How it works
  5. Compliance and staff paragraph
  6. At most 2 tailored lines, then "I'd be happy to set it up for you."
  7. "Would it be useful if I sent over a short demo?"  (or, with first_email_link,
     the demo link and "Would you be open to a quick 15-minute call?")
  8. Opt-out line and signature

Short version (~100–130 words before the signature): the same opening, how it works
and the compliance point in two sentences, at most 1 tailored line, the same close.
Shorter cold emails get more replies, and replies are what build sender reputation.

Deliverability choices (see docs/USAGE.md):
  * the first email carries no link by default; the demo link goes in the follow-up
  * full/short is an A/B split, and the fixed paragraphs come in 2–3 hand-written
    versions, so not every email shares the same 150 words. Version "a" of the full
    email is the playbook's exact text. Each lead's choice is deterministic (stable
    when a draft is regenerated) and recorded in drafts.variant, e.g. "short-b".
  * two more splits (playbook Amendments, Dec 2026): the close offers a demo or a sample
    with a few of the business's own dishes ("-sample"), and the subject is
    "Allergen info for {name}" or "Allergen questions at {name}" ("-s2").

Rules enforced by `lint()`: no price, no "free"/"free trial", at most one link, no
images, no "keeps you compliant"/"required by law", only the 14 main allergen names
(never specific nuts), no flattery.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field

from outreach import db, segments, text
from outreach.appconfig import AppConfig
from outreach.qualify import FREE_FROM, FULLY_VEGAN, NO_SALES_FLAG, STREET_TRADER

log = logging.getLogger("outreach.drafts")

# ── Fixed blocks ──────────────────────────────────────────────────────────────
# Version "a" of each is the playbook's exact text. The others say the same thing,
# keep the same wording rules (the FSA "expects" written information; Allergenie
# "gives you that written information"; never "compliant" or "required by law").

HOW_IT_WORKS = (
    "Guests scan a QR code, choose what they need to avoid, and the menu adapts instantly. Unsafe dishes fade "
    "out, dishes that can be made safe by leaving something out are highlighted, and vegetarian and vegan "
    "options are easy to find.")

COMPLIANCE = (
    "It's also a matter of compliance, not just a nicer menu. Food businesses must give accurate information "
    "on the 14 major allergens, and since March 2025 the Food Standards Agency expects that information to be "
    "available in writing, alongside a conversation with staff. Allergenie gives you that written information, "
    "kept up to date in one place, and gives guests the easiest way to check what suits them. Your team can "
    "check the same menu during service too, so everyone works from the latest information, with fewer close "
    "calls and no out-of-date answers passed on to guests.")

HOW_IT_WORKS_VERSIONS = {
    "a": HOW_IT_WORKS,
    "b": ("It works through a QR code: guests pick what they need to avoid and the menu adjusts straight away. "
          "Dishes that aren't safe fade out, dishes that can be made safe by leaving something out are "
          "highlighted, and vegetarian and vegan options are easy to spot."),
    "c": ("Guests scan a QR code, tick what they need to avoid, and the menu changes in front of them: unsafe "
          "dishes fade out, anything that can be made safe by leaving an ingredient out is highlighted, and "
          "vegetarian and vegan choices stand out."),
}

COMPLIANCE_VERSIONS = {
    "a": COMPLIANCE,
    "b": ("It also covers the compliance side, not just the guest experience. Food businesses must give accurate "
          "information on the 14 major allergens, and since March 2025 the Food Standards Agency expects that "
          "information to be available in writing as well as through a conversation with staff. Allergenie gives "
          "you that written information, kept current in one place, and gives guests the simplest way to check "
          "what suits them. Staff can use the same menu during service, so everyone works from up-to-date "
          "information, with fewer close calls."),
    "c": ("There's a compliance side too. Food businesses must give accurate information on the 14 major "
          "allergens, and since March 2025 the Food Standards Agency expects it to be available in writing, "
          "alongside a conversation with staff. Allergenie gives you that written information in one place that's "
          "easy to keep up to date, and your team can check the same menu during service, so nobody passes on an "
          "out-of-date answer."),
}

# Short version: how it works + the compliance point, two sentences.
SHORT_BODY_VERSIONS = {
    "a": ("Guests scan a QR code, choose what they need to avoid, and the menu adapts, highlighting dishes that "
          "can be made safe by leaving something out. It also gives you the written allergen information the Food "
          "Standards Agency has expected since March 2025."),
    "b": ("Guests scan a QR code, pick what they need to avoid and see which dishes are safe, or can be made safe "
          "by leaving something out. It gives you the written allergen information the Food Standards Agency has "
          "expected since March 2025, for guests and staff alike."),
}
# The short version keeps its one tailored line only while it stays within this many words.
SHORT_MAX_WORDS = 135

OPT_OUT = "If this isn't relevant for you, just let me know and I won't get in touch again."
SET_UP = "I'd be happy to set it up for you."
CALL = "Would you be open to a quick 15-minute call?"
DEMO_OFFER = "Would it be useful if I sent over a short demo?"
SAMPLE_OFFER = "Would it be useful if I put together a sample with a few of your dishes, so you can see how it would look?"
SUBJECTS = {"s1": "Allergen info for {name}", "s2": "Allergen questions at {name}"}

LINE_ALLERGEN_DATA = ("As you already have allergen information for each dish, moving it onto Allergenie would "
                      "be quick, and guests could filter it instead of reading a chart.")
LINE_TWO_SITES = ("Both of your sites can share one menu from a single account at one fixed price, with no "
                  "extra fees per site.")
LINE_N_SITES = ("All {n} of your locations can share one menu from a single account at one fixed price, with "
                "no extra fees per site.")
LINE_STALL = ("A QR code on the stall or van lets customers check while they queue, and you can update the menu "
              "from your phone for each market or event, or freeze the account in the off-season.")
LINE_EVENTS = "Each event or catering menu can also be shared as a link with organisers and their guests before the day."
LINE_HOTEL = ("Your breakfast, restaurant, bar and event menus can each live in one account, grouped behind a "
              "single QR code.")
LINE_BAKERY = "Your counter range and celebration cakes can sit in one account and be updated whenever the range changes."
LINE_FREE_FROM = ("You already cater for guests with dietary needs, and Allergenie lets them check everything "
                  "else, from nuts to sesame, before they order.")
LINE_VEGAN = ("Being plant-based answers a lot of questions already, but gluten, nuts, soya, sesame and celery "
              "still turn up in plant-based cooking, and Allergenie lets guests check them dish by dish.")

FOLLOWUP = (
    "Just following up on my note below about Allergenie, the digital allergen menu. If it helps, I can set "
    "up a sample with a few of your dishes so you can see exactly how it would look for your guests.")
# After a first email that already offered a sample: don't offer it as if it were new.
FOLLOWUP_AFTER_SAMPLE = (
    "Just following up on my note below about Allergenie, the digital allergen menu. I'm still happy to put "
    "together a sample with a few of your dishes, so you can see exactly how it would look for your guests.")
FOLLOWUP_DEMO = "You can also try a demo menu here: {url}"

FORM_MAX_CHARS = 1400


@dataclass
class Draft:
    subject: str
    body: str
    variant: str
    flags: list[str] = field(default_factory=list)


def _signature(cfg: AppConfig) -> str:
    s = cfg.sender
    return f"Best,\n{s.name}\n{s.title}\n{s.email}"


def _unit(lead_id: int, salt: str) -> float:
    """A stable number in [0, 1) per lead and purpose, so regenerating a draft keeps its choices."""
    return int(hashlib.sha256(f"{salt}:{lead_id}".encode()).hexdigest()[:8], 16) / 0x100000000


def choose_variant(lead_id: int, cfg: AppConfig) -> tuple[str, str]:
    """(length, version) for a lead: length is 'short' or 'full', version a letter."""
    length = "short" if _unit(lead_id, "length") < cfg.drafts.short_share else "full"
    versions = sorted(SHORT_BODY_VERSIONS if length == "short" else HOW_IT_WORKS_VERSIONS)
    if not cfg.drafts.vary_text:
        return length, "a"
    return length, versions[int(_unit(lead_id, "version") * len(versions))]


def choose_close(lead_id: int, cfg: AppConfig) -> str:
    """'sample' or 'demo': what the first email offers (stable per lead)."""
    return "sample" if _unit(lead_id, "close") < cfg.drafts.sample_close_share else "demo"


def choose_subject(lead_id: int, cfg: AppConfig) -> str:
    """'s1' (the playbook's subject) or 's2' (stable per lead)."""
    return "s2" if _unit(lead_id, "subject") < cfg.drafts.second_subject_share else "s1"


def variant_name(length: str, version: str, link: bool, close: str = "demo", subject: str = "s1") -> str:
    return (f"{length}-{version}" + ("-link" if link else "") + ("-sample" if close == "sample" else "")
            + ("-s2" if subject == "s2" else ""))


def tailored_lines(lead: dict, findings: dict, seg: segments.Segment, sites: int) -> list[str]:
    """Matching tailored lines, most specific first (callers keep at most 2, or 1 when short)."""
    everything = " ".join(lead.get(k, "") for k in ("category", "name", "description"))
    lines: list[str] = []
    if findings.get("allergen") == "data":
        lines.append(LINE_ALLERGEN_DATA)
    if sites >= 3:
        lines.append(LINE_N_SITES.format(n=sites))
    elif sites == 2 or findings.get("multi_site"):
        lines.append(LINE_TWO_SITES)
    # Only actual stalls, vans and pop-ups — not restaurants that call themselves "street food".
    if STREET_TRADER.search(everything) or findings.get("street"):
        lines.append(LINE_STALL)
    if re.search(r"catering|caterer|private hire|\bevents?\b", everything, re.I) or findings.get("events"):
        lines.append(LINE_EVENTS)
    if seg.key == "hotel":
        lines.insert(0, LINE_HOTEL)
    if seg.key == "bakery":
        lines.append(LINE_BAKERY)
    if FULLY_VEGAN.search(everything):
        lines.append(LINE_VEGAN)
    elif FREE_FROM.search(everything):
        lines.append(LINE_FREE_FROM)
    return lines[:2]


def greeting(lead: dict) -> tuple[str, bool]:
    first = (lead.get("contact_name") or "").strip().split(" ")[0]
    if first:
        return f"Hi {first},", False
    name, odd = text.greeting_name(lead.get("name", ""), lead.get("city", ""))
    if not name:
        return "Hi there,", True
    return f"Hi {name} team,", odd


def _segment(lead: dict) -> segments.Segment:
    return segments.BY_KEY.get(lead.get("segment") or "") or segments.detect(
        lead.get("category", ""), lead.get("name", ""), lead.get("description", ""))


def compose(lead: dict, cfg: AppConfig, *, findings: dict | None = None, sites: int = 1,
            length: str | None = None, version: str | None = None, link: bool | None = None,
            close: str | None = None, subject_line: str | None = None) -> Draft:
    """A first email. length/version/link/close/subject default to the lead's stable
    choice and the config. The sample close only applies to emails without the link."""
    findings = findings or {}
    seg = _segment(lead)
    hello, odd = greeting(lead)
    lead_id = lead.get("id", 0)
    subject_name, _ = text.greeting_name(lead.get("name", ""), lead.get("city", ""))
    subject_line = subject_line or choose_subject(lead_id, cfg)
    subject = SUBJECTS[subject_line].format(name=subject_name or lead.get("name", "").strip())
    auto_length, auto_version = choose_variant(lead_id, cfg)
    length = length or auto_length
    version = version or (auto_version if length == auto_length else "a")
    link = cfg.drafts.first_email_link if link is None else link
    close = "demo" if link else (close or choose_close(lead_id, cfg))
    lines = tailored_lines(lead, findings, seg, sites)

    if link:
        ending = [f"{SET_UP} You can see a demo menu here: {cfg.product.demo_url}", CALL]
    else:
        ending = [f"{SET_UP} {SAMPLE_OFFER if close == 'sample' else DEMO_OFFER}"]
    opening = f"I run {cfg.product.name}, a digital allergen menu for {seg.noun}. {seg.sentence}"
    if length == "short":
        middle = [SHORT_BODY_VERSIONS[version], *lines[:1]]
        draft_body = "\n\n".join([hello, opening, *middle, *ending, OPT_OUT])
        if lines and len(draft_body.split()) > SHORT_MAX_WORDS:
            middle = middle[:1]
    else:
        middle = [HOW_IT_WORKS_VERSIONS[version], COMPLIANCE_VERSIONS[version],
                  *([" ".join(lines)] if lines else [])]
    body = "\n\n".join([hello, opening, *middle, *ending, OPT_OUT, _signature(cfg)])
    flags = [ODD_GREETING] if odd else []
    return Draft(subject=subject, body=body, variant=variant_name(length, version, link, close, subject_line),
                 flags=flags)


def word_count(body: str) -> int:
    """Words before the signature (and before any quoted email)."""
    return len(body.split("\n\nBest,")[0].split("\n\nOn ")[0].split())


def compose_form(lead: dict, cfg: AppConfig, *, findings: dict | None = None, sites: int = 1) -> Draft:
    """Contact-form version: no subject or opt-out, ≤ ~1,400 characters, demo link as plain text."""
    findings = findings or {}
    seg = _segment(lead)
    hello, odd = greeting(lead)
    plain_link = re.sub(r"^https?://", "", cfg.product.demo_url)
    lines = tailored_lines(lead, findings, seg, sites)
    _, version = choose_variant(lead.get("id", 0), cfg)
    version = version if version in COMPLIANCE_VERSIONS else "a"
    for keep in (len(lines), 1, 0):
        close = " ".join(lines[:keep] + [SET_UP, f"There's a demo menu at {plain_link}", CALL])
        body = "\n\n".join([
            hello, f"I run {cfg.product.name}, a digital allergen menu for {seg.noun}. {seg.sentence}",
            HOW_IT_WORKS_VERSIONS[version], COMPLIANCE_VERSIONS[version], close, _signature(cfg)])
        if len(body) <= FORM_MAX_CHARS:
            break
    flags = [ODD_GREETING] if odd else []
    if len(body) > FORM_MAX_CHARS:
        flags.append(f"{len(body)} characters — trim for the form")
    return Draft(subject="", body=body, variant=f"form-{version}", flags=flags)


def compose_followup(lead: dict, original: dict, cfg: AppConfig) -> Draft:
    """One follow-up, same thread, quoting the first email. Carries the demo link
    when the first email didn't."""
    hello, _ = greeting(lead)
    sent = (original.get("sent_at") or "")[:10]
    quoted = "\n".join("> " + line if line else ">" for line in original["body"].splitlines())
    first_had_link = cfg.product.demo_url in original.get("body", "")
    demo = [] if first_had_link else [FOLLOWUP_DEMO.format(url=cfg.product.demo_url)]
    nudge = FOLLOWUP_AFTER_SAMPLE if SAMPLE_OFFER in original.get("body", "") else FOLLOWUP
    body = "\n\n".join([hello, nudge, *demo, CALL, OPT_OUT, _signature(cfg)])
    body += f"\n\nOn {sent}, {cfg.sender.name} <{cfg.sender.email}> wrote:\n{quoted}"
    subject = original["subject"] if original["subject"].lower().startswith("re:") else f"Re: {original['subject']}"
    return Draft(subject=subject, body=body, variant=original.get("variant", ""))


# ── Lint ──────────────────────────────────────────────────────────────────────

SPECIFIC_NUTS = re.compile(r"\b(pine ?nuts?|walnuts?|almonds?|cashews?|pistachios?|hazelnuts?|pecans?|"
                           r"brazil nuts?|macadamias?)\b", re.I)
FLATTERY = re.compile(r"\b(institution|love (your|what you)|huge fan|amazing|fantastic|incredible|"
                      r"great reviews|big fan|stunning|impressive|really impressed)\b", re.I)
LEGALESE = re.compile(r"keeps? you compliant|required by law|legal(ly)? requir|legal obligation|"
                      r"you must legally|law requires", re.I)
LINK = re.compile(r"(?:https?://|www\.)\S+|\b[a-z0-9-]+\.(?:co\.uk|com|uk|io)/\S*", re.I)


def lint(subject: str, body: str, cfg: AppConfig, kind: str = "initial") -> tuple[list[str], list[str]]:
    """(errors, warnings). Errors block approval."""
    errors, warnings = [], []
    whole = f"{subject}\n{body}"
    original_body = body.split("\n\nOn ", 1)[0] if kind == "followup" else body
    if cfg.product.monthly_price and cfg.product.monthly_price in whole or "£" in whole:
        errors.append("mentions a price — prices belong in replies")
    for m in re.finditer(r"\bfree\b", whole, re.I):
        before = whole[max(0, m.start() - 12):m.start()].lower()
        after = whole[m.end():m.end() + 6].lower()
        if not re.search(r"(gluten|dairy|nut|egg|milk|allergen|wheat)[- ]$", before) and not after.startswith(("-from", " from")):
            errors.append('uses "free" — spam filters dislike it')
            break
    if re.search(r"\btrial\b", whole, re.I):
        errors.append('mentions a "trial"')
    links = len(LINK.findall(original_body))
    if links > 1:
        errors.append(f"{links} links — at most one (the demo)")
    if re.search(r"<img|<html|<a ", whole, re.I):
        errors.append("contains HTML or images — first emails are plain text")
    if LEGALESE.search(whole):
        errors.append('overstates the law — say "gives you that written information"')
    if re.search(r"[{}]", whole):
        errors.append("unfilled placeholder")
    if SPECIFIC_NUTS.search(original_body):
        warnings.append("names a specific nut — the app filters by the 14 main allergens only")
    if FLATTERY.search(original_body):
        warnings.append("sounds like flattery — get straight to the point")
    if kind == "initial" and OPT_OUT not in body:
        warnings.append("opt-out line missing")
    return errors, warnings


# ── Queue ─────────────────────────────────────────────────────────────────────

def _context(conn: sqlite3.Connection, lead: dict) -> tuple[dict, int]:
    """Website findings and number of sites for a lead."""
    findings = {}
    site = text.clean_website(lead.get("website", ""))
    if site:
        row = conn.execute("SELECT findings FROM website_attempts WHERE url_key = ?",
                           (db.website_key(site),)).fetchone()
        findings = json.loads(row["findings"]) if row and row["findings"] else {}
    sites = 1
    m = re.search(r"several sites[^(]*\((\d+) sites\)", lead.get("fit_reasons", ""))
    if m:
        sites = int(m.group(1))
    return findings, sites


ODD_GREETING = "greeting name reads oddly — check it"
WEBSITE_UNCHECKED = ("website not checked yet (competitor, closed, buffet and allergen-data checks): "
                     "run Scrape websites with “also leads that have an email”")
ACTIVITY_UNCHECKED = "Facebook activity not checked: is it still trading? Run Scrape Facebook with “activity”"


def unchecked(conn: sqlite3.Connection, lead: dict) -> list[str]:
    """Checks this lead skipped: a lead that arrived with an email never had its website
    crawled, and Facebook activity is only read on request."""
    flags = []
    site = text.clean_website(lead.get("website") or "")
    if site and not conn.execute("SELECT 1 FROM website_attempts WHERE url_key = ?",
                                 (db.website_key(site),)).fetchone():
        flags.append(WEBSITE_UNCHECKED)
    fb = lead.get("restaurant_id") or ""
    if fb and not (lead.get("last_post") or lead.get("social_status")) and not conn.execute(
            "SELECT 1 FROM fb_activity WHERE fb_id = ?", (fb,)).fetchone():
        flags.append(ACTIVITY_UNCHECKED)
    return flags


def draft_flags(conn: sqlite3.Connection, lead: dict, subject: str, body: str, cfg: AppConfig, kind: str,
                extra: list[str] = ()) -> list[str]:
    """A draft's review flags: the lead's current flags, checks it skipped, the
    composer's own (`extra`) and lint results."""
    errors, warnings = lint(subject, body, cfg, kind)
    skipped = unchecked(conn, lead) if kind != "followup" else []
    return list(dict.fromkeys(json.loads(lead.get("flags") or "[]") + list(extra) + skipped + warnings
                              + [f"✗ {e}" for e in errors]))


def refresh_flags(conn: sqlite3.Connection, cfg: AppConfig, lead_ids: list[int] | None = None) -> int:
    """Re-derive unsent drafts' flags after the lead changed (re-scored, new address,
    crawled), so the review queue never shows a stale picture. Returns drafts changed."""
    sql = "SELECT * FROM drafts WHERE status IN ('draft', 'approved', 'blocked', 'failed')"
    params: list = []
    if lead_ids:
        sql += f" AND restaurant_id IN ({','.join('?' * len(lead_ids))})"
        params = list(lead_ids)
    changed = 0
    leads: dict[int, dict] = {}
    for d in conn.execute(sql, params).fetchall():
        lead = leads.get(d["restaurant_id"])
        if lead is None:
            row = db.get_restaurant(conn, d["restaurant_id"])
            if not row:
                continue
            lead = leads[d["restaurant_id"]] = dict(row)
        old = json.loads(d["flags"] or "[]")
        keep = [f for f in old if f == ODD_GREETING]
        new = draft_flags(conn, lead, d["subject"], d["body"], cfg, d["kind"], keep)
        if new != old:
            conn.execute("UPDATE drafts SET flags = ? WHERE id = ?", (json.dumps(new), d["id"]))
            changed += 1
    return changed


def rewrite(conn: sqlite3.Connection, draft_id: int, cfg: AppConfig) -> str:
    """Write an unsent first email or contact-form message again from the lead's current
    details (name, contact name, address, segment, website findings). Hand edits are
    lost. It goes back to 'draft'. Returns a problem, or ''."""
    row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
    if not row or row["status"] == "sent" or row["kind"] not in ("initial", "form"):
        return "only unsent first emails and contact-form messages can be rewritten"
    lead = dict(db.get_restaurant(conn, row["restaurant_id"]))
    findings, sites = _context(conn, lead)
    if row["kind"] == "form":
        draft, email = compose_form(lead, cfg, findings=findings, sites=sites), row["email"]
    else:
        draft, email = compose(lead, cfg, findings=findings, sites=sites), lead.get("email", "")
    flags = draft_flags(conn, lead, draft.subject, draft.body, cfg, row["kind"], draft.flags)
    conn.execute("UPDATE drafts SET email = ?, variant = ?, subject = ?, body = ?, flags = ?, status = 'draft', "
                 "error = '', updated_at = ? WHERE id = ?",
                 (email, draft.variant, draft.subject, draft.body, json.dumps(flags), db.now(), draft_id))
    return ""


def save(conn: sqlite3.Connection, lead: dict, draft: Draft, cfg: AppConfig, *, kind: str = "initial",
         parent_id: int | None = None, email: str | None = None) -> int:
    flags = draft_flags(conn, lead, draft.subject, draft.body, cfg, kind, draft.flags)
    ts = db.now()
    cur = conn.execute(
        "INSERT INTO drafts (restaurant_id, kind, parent_id, email, variant, subject, body, flags, status, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?)",
        (lead["id"], kind, parent_id, email if email is not None else lead.get("email", ""), draft.variant,
         draft.subject, draft.body, json.dumps(flags), ts, ts))
    return cur.lastrowid


def eligible_leads(conn: sqlite3.Connection, *, limit: int | None = None, min_tier: str = "C",
                   city: str | None = None, lead_ids: list[int] | None = None) -> list[dict]:
    """Qualified, scored leads with an email that have no draft or send yet.
    One per business: skips a lead whose address, business domain or name already has a draft."""
    tiers = {"A": ("A",), "B": ("A", "B"), "C": ("A", "B", "C")}[min_tier]
    sql = (f"SELECT r.* FROM restaurants r WHERE r.email != '' AND r.final_score IS NOT NULL AND {db.QUALIFIES_SQL} "
           f"AND r.fit_tier IN ({','.join('?' * len(tiers))}) "
           "AND r.email NOT IN (SELECT email FROM suppressions) "
           f"AND r.email NOT IN ({db.DEAD_EMAILS_SQL}) "
           f"AND r.email NOT IN ({db.SENT_EMAILS_SQL}) "
           "AND r.email NOT IN (SELECT email FROM email_sends WHERE outcome != '') "
           # A draft to an old, dead address doesn't count: the business can be emailed at its new one.
           "AND NOT EXISTS (SELECT 1 FROM drafts d WHERE (d.restaurant_id = r.id OR d.email = r.email) "
           f"                AND d.status != 'rejected' AND (d.email = r.email OR d.email NOT IN ({db.DEAD_EMAILS_SQL}))) "
           "AND r.email NOT IN (SELECT email FROM restaurants WHERE do_not_contact = 1 AND email != '') "
           "AND r.do_not_contact = 0")
    params: list = list(tiers)
    if city:
        sql += " AND r.city = ? COLLATE NOCASE"
        params.append(city)
    if lead_ids:
        sql += f" AND r.id IN ({','.join('?' * len(lead_ids))})"
        params += lead_ids
    sql += " ORDER BY r.final_score DESC, r.id"
    rows = [dict(r) for r in conn.execute(sql, params)]

    taken_domains = {text.email_domain(e) for (e,) in conn.execute(
        f"SELECT email FROM drafts WHERE status != 'rejected' AND email != '' AND email NOT IN ({db.DEAD_EMAILS_SQL})")
        if not text.is_free_email(e)}
    taken_names = {n for (n,) in conn.execute(
        "SELECT r.normalised_name FROM drafts d JOIN restaurants r ON r.id = d.restaurant_id "
        f"WHERE d.status != 'rejected' AND r.normalised_name != '' AND d.email NOT IN ({db.DEAD_EMAILS_SQL})")}
    out = []
    for r in rows:
        domain = "" if text.is_free_email(r["email"]) else text.email_domain(r["email"])
        if (domain and domain in taken_domains) or (r["normalised_name"] and r["normalised_name"] in taken_names):
            continue
        if domain:
            taken_domains.add(domain)
        if r["normalised_name"] and not text.is_generic_name(r["normalised_name"]):
            taken_names.add(r["normalised_name"])
        out.append(r)
        if limit and len(out) >= limit:
            break
    return out


def run(conn: sqlite3.Connection, cfg: AppConfig, *, limit: int = 20, min_tier: str = "B",
        city: str | None = None, lead_ids: list[int] | None = None) -> int:
    leads = eligible_leads(conn, limit=limit, min_tier=min_tier, city=city, lead_ids=lead_ids)
    log.info(f"Drafting {len(leads)} emails (tier {min_tier} or better, best first)…")
    with db.transaction(conn):
        for lead in leads:
            findings, sites = _context(conn, lead)
            draft = compose(lead, cfg, findings=findings, sites=sites)
            save(conn, lead, draft, cfg)
            log.info(f"  ✎ {lead['name']}  →  {lead['email']}  [{lead['fit_tier']} {lead['final_score']}]"
                     + (f"  ⚑ {len(draft.flags)}" if draft.flags else ""))
    log.info("Drafts are waiting in the review queue — nothing is sent until you approve them.")
    return len(leads)


def form_leads(conn: sqlite3.Connection, *, limit: int = 20, min_tier: str = "B",
               with_email: bool = False) -> list[dict]:
    """Good leads to message through their website's contact form, best first: ones
    with no email (sites with a contact form first; a site checked and found to have
    none is skipped), or with `with_email`, leads not yet emailed whose site has a
    form (a form message lands in their inbox, not a spam folder)."""
    tiers = {"A": ("A",), "B": ("A", "B"), "C": ("A", "B", "C")}[min_tier]
    if with_email:
        who = (f"r.email != '' AND r.contact_form != '' AND r.email NOT IN ({db.CONTACTED_EMAILS_SQL}) "
               f"AND r.email NOT IN (SELECT email FROM suppressions)")
    else:
        who = "r.email = '' AND (r.contact_form IS NULL OR r.contact_form != '')"
    return [dict(r) for r in conn.execute(
        f"SELECT r.* FROM restaurants r WHERE {who} AND r.website != '' AND {db.QUALIFIES_SQL} "
        f"AND r.fit_tier IN ({','.join('?' * len(tiers))}) AND r.do_not_contact = 0 "
        "AND NOT EXISTS (SELECT 1 FROM drafts d WHERE d.restaurant_id = r.id AND d.status != 'rejected') "
        "AND r.flags NOT LIKE ? "
        "ORDER BY r.contact_form IS NULL, r.final_score DESC, r.id LIMIT ?", (*tiers, f"%{NO_SALES_FLAG}%", limit))]


def run_forms(conn: sqlite3.Connection, cfg: AppConfig, *, limit: int = 20, min_tier: str = "B",
              with_email: bool = False) -> int:
    """Contact-form drafts (see `form_leads`)."""
    leads = form_leads(conn, limit=limit, min_tier=min_tier, with_email=with_email)
    with db.transaction(conn):
        for lead in leads:
            findings, sites = _context(conn, lead)
            save(conn, lead, compose_form(lead, cfg, findings=findings, sites=sites), cfg, kind="form", email="")
    log.info(f"Drafted {len(leads)} contact-form messages.")
    return len(leads)


def run_followups(conn: sqlite3.Connection, cfg: AppConfig) -> int:
    """Draft the single follow-up for first emails sent at least N days ago with no outcome."""
    min_days = cfg.sending.followup_after_days[0]
    originals = [dict(r) for r in conn.execute(
        "SELECT d.* FROM drafts d WHERE d.kind = 'initial' AND d.status = 'sent' "
        "AND julianday('now') - julianday(d.sent_at) >= ? "
        "AND NOT EXISTS (SELECT 1 FROM drafts f WHERE f.parent_id = d.id) "
        "AND d.email NOT IN (SELECT email FROM email_sends WHERE outcome != '') "
        "AND d.email NOT IN (SELECT email FROM suppressions)", (min_days,))]
    n = 0
    with db.transaction(conn):
        for original in originals:
            lead = dict(db.get_restaurant(conn, original["restaurant_id"]))
            draft = compose_followup(lead, original, cfg)
            save(conn, lead, draft, cfg, kind="followup", parent_id=original["id"], email=original["email"])
            n += 1
    log.info(f"Drafted {n} follow-ups.")
    return n


def update_draft(conn: sqlite3.Connection, draft_id: int, subject: str, body: str, cfg: AppConfig) -> None:
    row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
    lead = dict(db.get_restaurant(conn, row["restaurant_id"]))
    flags = draft_flags(conn, lead, subject, body, cfg, row["kind"])
    conn.execute("UPDATE drafts SET subject = ?, body = ?, flags = ?, updated_at = ? WHERE id = ?",
                 (subject.strip(), body.replace("\r\n", "\n").strip(), json.dumps(flags), db.now(), draft_id))


def approve(conn: sqlite3.Connection, draft_id: int, cfg: AppConfig) -> list[str]:
    """Approve a draft. Returns blocking problems (empty = approved)."""
    row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
    if row is None:
        return ["no such draft"]
    if row["status"] not in ("draft", "rejected"):
        return [f"draft is {row['status']}"]
    errors, _ = lint(row["subject"], row["body"], cfg, row["kind"])
    lead = db.get_restaurant(conn, row["restaurant_id"])
    if row["kind"] != "form":
        if not row["email"]:
            errors.append("no email address")
        elif db.dead_reason(conn, row["email"]):
            errors.append(f"dead address: {db.DEAD_LABELS[db.dead_reason(conn, row['email'])]}")
        if lead["business_type"] in ("sole_trader", "partnership"):
            errors.append("sole trader/partnership: PECR needs prior consent")
    if errors:
        return errors
    conn.execute("UPDATE drafts SET status = 'approved', approved_at = ?, updated_at = ?, error = '' WHERE id = ?",
                 (db.now(), db.now(), draft_id))
    return []


def set_status(conn: sqlite3.Connection, draft_id: int, status: str) -> None:
    assert status in ("draft", "rejected", "sent")
    extra = ", sent_at = ?" if status == "sent" else ""
    params = [status, db.now()] + ([db.now()] if status == "sent" else []) + [draft_id]
    conn.execute(f"UPDATE drafts SET status = ?, updated_at = ?{extra} WHERE id = ?", params)


# ── Brief for a Claude chat ───────────────────────────────────────────────────

def brief(lead: dict, draft: dict, cfg: AppConfig, findings: dict | None = None) -> str:
    """Paste-ready context for improving one draft in a Claude chat (no API, no cost here)."""
    reasons = "; ".join(json.loads(lead.get("fit_reasons") or "[]"))
    flags = "; ".join(json.loads(draft.get("flags") or "[]"))
    found = ", ".join(f"{k}: {v}" for k, v in (findings or {}).items() if v not in (False, "", None)) or "not crawled"
    return f"""Please improve this cold email from {cfg.sender.name} ({cfg.product.name}, a digital allergen menu for \
restaurants) to a UK food business. Return only the subject line and the email body.

ABOUT THE BUSINESS
Name: {lead.get('name', '')} ({lead.get('city', '')})
Category: {lead.get('category', '')}
Description: {lead.get('description', '')}
Website: {lead.get('website', '') or 'none'}
Website findings: {found}
Why it scored as a fit: {reasons}
Review flags: {flags or 'none'}
Current length: {word_count(draft.get('body', ''))} words before the signature

RULES (keep all of them)
- Keep it short: about 100–130 words before the signature. Shorter cold emails get more replies, and replies \
protect the sender's reputation.
- Structure: "Hi {{name}} team," (or first name if known); "I run Allergenie, a digital allergen menu for {{segment}}." \
plus one sentence about the allergens in that cuisine; how it works and the written-allergen-information point; at \
most 1–2 tailored lines; "I'd be happy to set it up for you." and the current draft's closing question (a short \
demo, or a sample with a few of their dishes); the opt-out line and signature unchanged. Keep the subject line's wording.
- No link in a first email (the demo link goes in the follow-up). Never more than one link.
- No compliment opener, no flattery. Get straight to the point.
- Name allergens only by the 14 main allergens (celery, gluten, crustaceans, eggs, fish, lupin, milk, molluscs, \
mustard, nuts, peanuts, sesame, soya, sulphites). Never suggest filtering by specific ingredients like walnuts or pine nuts.
- No price, no "free", no "trial". Plain text, no images.
- Say the FSA "expects" written allergen information and Allergenie "gives you that written information"; never \
"keeps you compliant" or "required by law".
- Only use tailored lines that are true for this business (stall/van line only for actual stalls, vans or pop-ups).

CURRENT DRAFT
Subject: {draft.get('subject', '')}

{draft.get('body', '')}
"""


# ── Variant results ───────────────────────────────────────────────────────────

def variant_stats(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    """Reply/opt-out/bounce counts for first emails, by length and by exact variant, plus
    what the replies became (interested or further, customer: the lead's deal stage).

    Also grouped by close (demo / sample offer) and subject (s1 / s2), first emails
    with a variant name only. Old drafts (before variants) show as "link"/"no_link"/"imported"."""
    positive = ",".join(f"'{s}'" for s in db.POSITIVE_STAGES)
    rows = conn.execute(
        "SELECT d.variant, COUNT(*) AS sent, SUM(s.outcome = 'replied') AS replied, "
        "SUM(s.outcome = 'unsubscribed') AS opted_out, SUM(s.outcome = 'bounced') AS bounced, "
        f"SUM(r.deal_stage IN ({positive})) AS interested, SUM(r.deal_stage = 'customer') AS customers "
        "FROM drafts d LEFT JOIN email_sends s ON s.email = d.email "
        "LEFT JOIN restaurants r ON r.id = d.restaurant_id "
        "WHERE d.kind = 'initial' AND d.status = 'sent' GROUP BY d.variant ORDER BY d.variant").fetchall()
    keys = ("sent", "replied", "opted_out", "bounced", "interested", "customers")
    by_variant = [{"variant": r["variant"] or "unknown", **{k: r[k] or 0 for k in keys}} for r in rows]
    groups: dict[str, dict[str, dict]] = {"length": {}, "close": {}, "subject": {}}
    for r in by_variant:
        parts = r["variant"].split("-")
        ours = parts[0] in ("short", "full")
        keys_for = {"length": parts[0] if ours else "older"}
        if ours:
            keys_for["close"] = "sample" if "sample" in parts else "demo"
            keys_for["subject"] = "s2" if "s2" in parts else "s1"
        for group, key in keys_for.items():
            agg = groups[group].setdefault(key, {"variant": key, **{k: 0 for k in keys}})
            for k in keys:
                agg[k] += r[k]
    for r in [*by_variant, *(a for g in groups.values() for a in g.values())]:
        r["reply_rate"] = r["replied"] / r["sent"] if r["sent"] else 0.0
    return {f"by_{g}": sorted(rows.values(), key=lambda r: r["variant"]) for g, rows in groups.items()} | \
        {"by_variant": by_variant}
