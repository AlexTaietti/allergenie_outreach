"""Fill in a business's contact form with a contact-form message, for a person to send.

`outreach fill-form DRAFT_ID` (the "Fill in their form" button in the review queue)
opens the lead's contact-form page in a browser window on this machine and fills in
the sender's name, email, phone, company, the subject and the message. It never
clicks Send, and it never touches CAPTCHAs, tick boxes or drop-downs: the person
checks the form, does those, and sends it themselves. Hidden fields (honeypots)
are never filled.

Submitting forms by script is what websites' spam filters are built to catch, and
many of them drop a message they suspect while still showing "thanks": so a
person sends every one. When the page then shows a new "thank you" message, the
draft is recorded as sent; otherwise the person clicks "Mark sent via form".

The browser keeps its own profile in data/form-browser (cookie banners you accept
stay accepted). The window stays open until you close it, or 30 minutes.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field

from outreach import db, drafts
from outreach.appconfig import AppConfig
from outreach.qualify import NO_SALES_FLAG

log = logging.getLogger("outreach.formfill")

WAIT_MINUTES = 30
CHOICE = "choice"       # tick boxes, radio buttons, drop-downs: left for the person
UNKNOWN = "unknown"     # a field we can't place: left for the person
SKIP = "skip"

_F = lambda p: re.compile(p, re.I)  # noqa: E731
RULES = [  # (field, label pattern), first match wins; labels are lowercased descriptors
    ("email", _F(r"e-?mail")),
    ("phone", _F(r"phone|mobile|\btel\b|telephone|contact number")),
    ("first_name", _F(r"first.?name|fname|given.?name|forename")),
    ("last_name", _F(r"last.?name|surname|lname|family.?name")),
    ("company", _F(r"company|business|organi[sz]ation|restaurant|venue")),
    ("website", _F(r"website|web site|\burl\b")),
    ("subject", _F(r"subject|topic|regarding|\bre\b")),
    ("booking", _F(r"date|time|guests|party size|covers|people|booking|reservation|postcode|address")),
    ("name", _F(r"name")),
    ("message", _F(r"message|comment|enquiry|inquiry|question|details|how can we help")),
]
CAPTCHA = _F(r"recaptcha|hcaptcha|turnstile|captcha")
# Some sites load their CAPTCHA only once the form is used (Ajab Gajab, Dec 2026), so
# the live page is checked again after filling and while waiting for the person.
CAPTCHA_JS = r"""
() => !!document.querySelector('.g-recaptcha, .h-captcha, .cf-turnstile, iframe[src*="captcha"], ' +
  'iframe[src*="turnstile"], [name="g-recaptcha-response"], [name="h-captcha-response"]')
"""
SUCCESS = _F(r"thank(s| you)|been (sent|received)|was (sent|received)|successfully|be in touch|get back to you|"
             r"message (sent|received)")

# Gathers the fields of the best contact form in a frame and tags each one with
# data-allergenie-field so Python can fill it. Hidden fields are reported as such.
COLLECT_JS = r"""
() => {
  const visible = el => {
    const s = getComputedStyle(el), r = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0.05
      && r.width > 2 && r.height > 2 && el.getAttribute('aria-hidden') !== 'true' && el.tabIndex !== -1;
  };
  const notContact = /comment|search|checkout|cart|basket|login|sign-?in|newsletter|subscribe|cookie|consent|gdpr|\bcli-|tripadvisor|\breview|book|reserv/i;
  const contactWord = /contact|enquir|inquir|message|get.?in.?touch/i;
  const about = f => [f.id, f.className, f.getAttribute('action') || '', f.getAttribute('name') || ''].join(' ');
  const forms = [...document.querySelectorAll('form')].filter(f =>
    [...f.querySelectorAll('textarea')].some(visible) && (!notContact.test(about(f)) || contactWord.test(about(f))));
  let scope = forms[0];
  if (!scope) {
    const ta = [...document.querySelectorAll('textarea')].find(visible);
    if (!ta) return null;
    scope = ta;
    for (let i = 0; i < 6 && scope.parentElement; i++) {
      scope = scope.parentElement;
      if (scope.querySelector('input[type=email], button, input[type=submit]')) break;
    }
  }
  const labelOf = el => {
    const t = [];
    if (el.id) {
      const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (l) t.push(l.innerText);
    }
    const wrap = el.closest('label'); if (wrap) t.push(wrap.innerText);
    for (const id of (el.getAttribute('aria-labelledby') || '').split(/\s+/)) {
      const n = id && document.getElementById(id); if (n) t.push(n.innerText);
    }
    t.push(el.getAttribute('aria-label') || '', el.getAttribute('placeholder') || '', el.name || '',
           el.id || '', el.getAttribute('autocomplete') || '');
    if (t.join('').trim().length < 2 && el.parentElement) t.push((el.parentElement.innerText || '').slice(0, 80));
    return t.join(' | ').replace(/\s+/g, ' ').slice(0, 300);
  };
  const fields = [...scope.querySelectorAll('input, textarea, select')].map((el, i) => {
    el.setAttribute('data-allergenie-field', String(i));
    return {i, tag: el.tagName.toLowerCase(), type: (el.getAttribute('type') || '').toLowerCase(),
            label: labelOf(el), visible: visible(el), required: el.required || el.getAttribute('aria-required') === 'true',
            value: el.value || '', maxlength: el.maxLength > 0 ? el.maxLength : 0};
  });
  scope.setAttribute('data-allergenie-form', '1');
  return {fields, html: scope.outerHTML.slice(0, 20000)};
}
"""

BANNER_JS = r"""
(text) => {
  const b = document.createElement('div');
  b.textContent = text;
  b.style.cssText = 'position:fixed;z-index:2147483647;left:12px;right:12px;bottom:12px;padding:12px 16px;' +
    'background:#1f5f3f;color:#fff;font:15px/1.4 system-ui,sans-serif;border-radius:8px;' +
    'box-shadow:0 4px 16px rgba(0,0,0,.3);pointer-events:none';
  document.body.appendChild(b);
  setTimeout(() => b.remove(), 20000);
  const form = document.querySelector('[data-allergenie-form]');
  if (form) { form.style.outline = '3px solid #2e8b57'; form.scrollIntoView({block: 'center'}); }
}
"""

WATCH_JS = r"""
() => {
  const form = document.querySelector('[data-allergenie-form]');
  const note = () => window.allergenieSubmitted && window.allergenieSubmitted();
  document.addEventListener('submit', note, true);
  if (form) form.addEventListener('click', e => {
    const b = e.target.closest('button, input[type=submit], [role=button]');
    if (b && /send|submit|enquire|contact|go/i.test(b.innerText || b.value || b.getAttribute('aria-label') || ''))
      note();
  }, true);
}
"""


def classify(f: dict) -> str:
    """Which of our details goes in a form field (see RULES), or CHOICE/UNKNOWN/SKIP."""
    if not f.get("visible", True):
        return SKIP                              # hidden: a honeypot or a builder's own field
    tag, kind = f["tag"], f.get("type", "")
    if tag == "textarea":
        return "message"
    if tag == "select" or kind in ("checkbox", "radio"):
        return CHOICE
    if kind in ("hidden", "submit", "button", "reset", "image", "file", "password", "search", "range", "color"):
        return SKIP
    if kind == "email":
        return "email"
    if kind == "tel":
        return "phone"
    if kind in ("date", "time", "datetime-local", "number"):
        return UNKNOWN
    label = f.get("label", "").lower()
    for name, pattern in RULES:
        if pattern.search(label):
            return UNKNOWN if name == "booking" else name
    return UNKNOWN


@dataclass
class Plan:
    fill: list[tuple[int, str, str]] = field(default_factory=list)    # (field index, what, value)
    left: list[str] = field(default_factory=list)                     # for the person to do
    warnings: list[str] = field(default_factory=list)


def values_for(lead: dict, draft: dict, cfg: AppConfig) -> dict[str, str]:
    first, _, last = cfg.sender.name.partition(" ")
    return {
        "name": cfg.sender.name, "first_name": first, "last_name": last or first,
        "email": cfg.sender.email, "phone": cfg.sender.phone, "company": cfg.product.name,
        "website": f"https://{cfg.product.site}",
        "subject": draft.get("subject") or drafts.SUBJECTS["s1"].format(name=lead["name"]),
        "message": draft["body"],
    }


def plan(fields: list[dict], values: dict[str, str]) -> Plan:
    """What to fill where. Fills only empty fields, and each of our details once
    (a second 'email' box, e.g. "confirm email", gets it too)."""
    p = Plan()
    used_message = False
    for f in fields:
        what = classify(f)
        label = (f.get("label") or f.get("type") or f["tag"]).split(" | ")[0].strip()[:60] or f["tag"]
        if what == SKIP:
            continue
        if what in (CHOICE, UNKNOWN):
            if f.get("required") or what == CHOICE:
                p.left.append(f"{'required: ' if f.get('required') else ''}{label}")
            continue
        if what == "message":
            if used_message:
                continue
            used_message = True
        if f.get("value"):
            continue
        value = values.get(what, "")
        if not value:
            if f.get("required"):
                p.left.append(f"required: {label} (no {what.replace('_', ' ')} set in config/outreach.toml [sender])")
            continue
        if what == "message" and f.get("maxlength") and len(value) > f["maxlength"]:
            p.warnings.append(f"their message box takes {f['maxlength']} characters; the message has "
                              f"{len(value)}: shorten it before sending")
        p.fill.append((f["i"], what, value))
    if not used_message:
        p.warnings.append("no message box found: paste the message yourself (Copy message)")
    return p


def _load(conn: sqlite3.Connection, draft_id: int) -> tuple[dict, dict]:
    row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
    if not row:
        raise SystemExit(f"No draft #{draft_id}.")
    if row["kind"] != "form":
        raise SystemExit(f"Draft #{draft_id} is an email, not a contact-form message.")
    if row["status"] == "sent":
        raise SystemExit(f"Draft #{draft_id} was already sent.")
    if row["status"] == "rejected":
        raise SystemExit(f"Draft #{draft_id} was rejected.")
    lead = db.get_restaurant(conn, row["restaurant_id"])
    if lead["do_not_contact"]:
        raise SystemExit(f"{lead['name']} is marked do-not-contact.")
    return dict(row), dict(lead)


def run(conn: sqlite3.Connection, cfg: AppConfig, draft_id: int, *, profile_dir, headless: bool = False,
        executable_path: str | None = None, wait_minutes: float = WAIT_MINUTES) -> str:
    """Open, fill, then wait for the person. Returns 'sent' (a thank-you appeared after
    they sent it), 'submitted' (sent, not confirmed), 'filled' or 'not_found'."""
    draft, lead = _load(conn, draft_id)
    url = lead["contact_form"] or lead["website"]
    if not url:
        raise SystemExit(f"{lead['name']} has no website.")
    if NO_SALES_FLAG in (lead["flags"] or ""):
        log.warning("⚠  Their website asks for no sales messages: think twice before sending this.")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SystemExit("Playwright isn't installed: pip install -e '.[browser]' && playwright install chromium")

    log.info(f"Opening {url} for {lead['name']} (draft #{draft_id})…")
    outcome = "not_found"
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(profile_dir), headless=headless, executable_path=executable_path, no_viewport=not headless,
            ignore_default_args=["--enable-automation"], args=["--start-maximized"])
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            submitted: list[float] = []
            page.expose_function("allergenieSubmitted", lambda: submitted.append(time.time()))
            page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            try:
                page.wait_for_load_state("networkidle", timeout=10_000)
            except Exception:  # noqa: BLE001 — busy pages never go idle; carry on
                pass
            found = None
            for frame in [page.main_frame] + [f for f in page.frames if f != page.main_frame]:
                try:
                    found = frame.evaluate(COLLECT_JS)
                except Exception:  # noqa: BLE001 — a frame that went away
                    continue
                if found:
                    break
            if not found:
                log.warning("No contact form with a message box on this page. Find it on their site and paste "
                            "the message (Copy message in the review queue). The window stays open.")
            else:
                p = plan(found["fields"], values_for(lead, draft, cfg))
                for i, what, value in p.fill:
                    try:
                        frame.locator(f'[data-allergenie-field="{i}"]').fill(value, timeout=5000)
                        log.info(f"  ✓ {what.replace('_', ' ')}")
                    except Exception:  # noqa: BLE001 — read-only or replaced by the page's script
                        p.left.append(f"{what.replace('_', ' ')} (couldn't fill it)")
                before = _text(page)
                frame.evaluate(WATCH_JS)             # watch for Send from now on
                page.wait_for_timeout(1500)          # a CAPTCHA loaded by typing in the form
                captcha = bool(CAPTCHA.search(found["html"])) or _captcha_now(page)
                if captcha:
                    p.left.append("the CAPTCHA (“I'm not a robot”)")
                for item in p.left:
                    log.info(f"  ☐ for you: {item}")
                for w in p.warnings:
                    log.warning(f"  ⚠ {w}")
                frame.evaluate(BANNER_JS, "Allergenie filled this in. Check it, do any tick boxes"
                               + (" and the CAPTCHA" if captcha else "") + ", then click Send yourself.")
                outcome = "filled"
                log.info("Check the form in the browser window and click Send yourself. Nothing has been sent.")
            if not found:
                before = _text(page)
            outcome = _wait(conn, page, ctx, submitted, before, draft_id, wait_minutes, outcome,
                            captcha=bool(found) and captcha)
        except KeyboardInterrupt:
            log.info("Stopped.")
        finally:
            try:
                ctx.close()
            except Exception:  # noqa: BLE001 — already closed by the person
                pass
    return outcome


def _text(page) -> str:
    try:
        return " ".join(f.evaluate("() => document.body ? document.body.innerText : ''") for f in page.frames)
    except Exception:  # noqa: BLE001
        return ""


def _captcha_now(page) -> bool:
    for f in page.frames:
        try:
            if CAPTCHA.search(f.url) or f.evaluate(CAPTCHA_JS):
                return True
        except Exception:  # noqa: BLE001 — a frame that went away
            continue
    return False


def _wait(conn, page, ctx, submitted, before, draft_id, wait_minutes, outcome, *, captcha: bool = True) -> str:
    """Until the window is closed: say if a CAPTCHA turns up late; when Send is clicked
    and a new thank-you appears, record it."""
    deadline = time.time() + wait_minutes * 60
    seen_before = set(m.group(0).lower() for m in SUCCESS.finditer(before))
    while time.time() < deadline:
        if page.is_closed() or not ctx.pages:
            break
        try:
            page.wait_for_timeout(1000)
        except Exception:  # noqa: BLE001 — the window was closed
            break
        if not captcha and outcome != "sent" and _captcha_now(page):
            captcha = True
            log.info("  ☐ for you: a CAPTCHA has appeared now the form's been used: tick it before sending "
                     "(if you already clicked Send, it may be waiting for it).")
        if not submitted or outcome == "sent":
            continue
        outcome = "submitted"
        now_text = _text(page)
        new = [m.group(0) for m in SUCCESS.finditer(now_text) if m.group(0).lower() not in seen_before]
        if new and time.time() - submitted[-1] < 60:
            with db.transaction(conn):
                drafts.set_status(conn, draft_id, "sent")
            log.info(f"✓ Their page says “{new[0]}”: draft #{draft_id} recorded as sent. You can close the window.")
            outcome = "sent"
    if outcome == "sent":
        return outcome
    if outcome == "submitted":
        log.info("You clicked Send, but the page showed no confirmation. If it went through, click “Mark sent via "
                 "form” in the review queue.")
    elif outcome == "filled":
        log.info("Window closed without sending. Nothing was recorded.")
    return outcome
