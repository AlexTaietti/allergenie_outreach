"""Answering replies: ready-made paragraphs and a brief for a Claude chat.

Price and plan limits come from config/outreach.toml and appear only here, in
replies, never in cold emails. The snippets state only what the playbook says
about the product; change or add your own under [replies] in the config.
"""

from __future__ import annotations

import json
import re

from outreach import db
from outreach.appconfig import AppConfig


def snippets(cfg: AppConfig) -> list[tuple[str, str]]:
    """(title, text) pairs to paste into an answer."""
    p = cfg.product
    limits = p.plan_limits or {}
    limit_bits = [f"{limits[k]} {label}" for k, label in
                  (("dishes", "dishes"), ("menus", "menus"), ("venues", "venues")) if limits.get(k)]
    out = []
    if p.monthly_price:
        out.append(("Price", (
            f"It's one fixed price of {p.monthly_price} a month, with no extra fees per site"
            + (f", and it covers up to {_and(limit_bits)}" if limit_bits else "") + ".")))
    out += [
        ("Demo", f"You can try a demo menu here: {p.demo_url}\nOpen it on your phone, pick an allergen or two "
                 "and you'll see the dishes adapt."),
        ("Setup", "I'd be happy to set it up for you. If you send me your current menu with the allergens for "
                  "each dish (a PDF, a spreadsheet or photos are all fine), I'll build it and send you the link "
                  "to check before anything goes live."),
        ("Several sites", "All of your sites can share one account at the same fixed price: each site is a "
                          "venue with its own QR code and menus."),
        ("Seasonal / off-season", "If you close for part of the year, you can freeze the account: billing stops "
                                  "and the menu is hidden until you unfreeze it, which starts a new billing cycle."),
        ("Book a call", "Would a quick 15-minute call work? Let me know a day and time that suits you, or I can "
                        "fit around service."),
        ("Not now", "No problem at all, thanks for letting me know. Would it be all right if I checked back in a "
                    "few months?"),
    ]
    # [replies] in config/outreach.toml: a title there replaces the same snippet here
    # (or adds a new one); an empty text removes it.
    custom = dict(cfg.replies)
    out = [(t, custom.pop(t, x)) for t, x in out] + list(custom.items())
    return [(t, x.strip()) for t, x in out if x and x.strip()]


def brief(lead: dict, replies: list[dict], cfg: AppConfig) -> str:
    """Paste-ready context for answering a reply in a Claude chat (no API, no cost here)."""
    p = cfg.product
    limits = ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in (p.plan_limits or {}).items()) or "see config"
    reasons = "; ".join(json.loads(lead.get("fit_reasons") or "[]"))
    thread = "\n\n".join(
        f"[{r.get('received_at', '')[:16]} UTC] {r.get('subject', '')}\n{_clean(r.get('body', ''))}" for r in replies)
    stage = db.DEAL_STAGES.get(lead.get("deal_stage") or "", "none yet")
    return f"""Please help me answer this reply to my cold email. Return only the email body, ready to send.

ME
{cfg.sender.name}, {cfg.sender.title}, {cfg.sender.email}
{p.name} ({p.site}) is a digital allergen menu for restaurants: guests scan a QR code, choose what they need to \
avoid, and the menu adapts (unsafe dishes fade out, dishes that can be made safe by leaving something out are \
highlighted, "may contain" is supported). It covers the UK's 14 major allergens plus extra allergens and dietary \
options, photos per dish, themes, and venues (menus grouped behind one QR code). Staff use the same menu during service.
Price: {p.monthly_price or '(not set)'} a month, one fixed price, no per-site fees. Plan limits: {limits}.
Accounts can be frozen in the off-season (billing stops, menus hidden; unfreezing starts a new billing cycle).
Demo menu: {p.demo_url}

THE BUSINESS
{lead.get('name', '')} ({lead.get('city', '')}), {lead.get('category', '')}
{lead.get('description', '')}
Website: {lead.get('website', '') or 'none'}
Why it's a fit: {reasons}
Stage so far: {stage}

THEIR REPLY
{thread}

RULES
- Answer what they asked, briefly and warmly; plain text, no images, at most one link.
- Say the FSA "expects" written allergen information; never "keeps you compliant" or "required by law".
- Name allergens only by the 14 main allergens; never suggest filtering by specific ingredients.
- End with one clear next step (a short call, or sending their menu so I can set it up).
"""


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _clean(body: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", body or "").strip()
