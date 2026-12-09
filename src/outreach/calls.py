"""Call list: good leads (tier A/B, qualifying) with a phone number but no email.

For a restaurant a call often works better than an email, and it's the only way to
reach these leads at all (a contact-form message is the other). Each call is logged
in `calls`; an outcome that settles the lead takes it off the list:

  got an email   → saved as a manual address, so the lead can be drafted
  interested     → deal stage "interested" (see the Replies page)
  not interested → deal stage "not interested" and do-not-contact
  wrong number / closed → off the list
  call back      → back on top of the list on that date
  no answer      → back on the list tomorrow

PECR: unsolicited marketing calls must not go to numbers on the TPS or CTPS (sole
traders register on the TPS, companies on the CTPS). Check before calling.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date

from outreach import db, text
from outreach.appconfig import AppConfig

OUTCOMES = {
    "no_answer": "No answer",
    "call_back": "Call back",
    "email": "Got an email",
    "interested": "Interested",
    "not_interested": "Not interested",
    "wrong_number": "Wrong number / closed",
}
SETTLED = ("email", "interested", "not_interested", "wrong_number")


def call_list(conn: sqlite3.Connection, *, city: str | None = None, limit: int = 100,
              today: date | None = None) -> list[dict]:
    """Who to call, in order: call-backs due, never called (best score first), then
    unanswered ones tried longest ago. One row per business (same phone or name)."""
    today_s = (today or date.today()).isoformat()
    sql = (f"""SELECT r.*,
              (SELECT COUNT(*) FROM calls c WHERE c.restaurant_id = r.id) AS attempts,
              (SELECT MAX(called_at) FROM calls c WHERE c.restaurant_id = r.id) AS last_called,
              (SELECT outcome FROM calls c WHERE c.restaurant_id = r.id ORDER BY c.id DESC LIMIT 1) AS last_outcome,
              (SELECT status FROM drafts d WHERE d.restaurant_id = r.id AND d.kind = 'form'
                 ORDER BY d.id DESC LIMIT 1) AS form_status
            FROM restaurants r
            WHERE r.email = '' AND r.phone != '' AND r.fit_tier IN ('A', 'B') AND {db.QUALIFIES_SQL}
              AND r.do_not_contact = 0 AND r.deal_stage = ''""")
    params: list = []
    if city:
        sql += " AND r.city = ? COLLATE NOCASE"
        params.append(city)
    rows = [dict(r) for r in conn.execute(sql, params)]

    def due(r: dict) -> bool:
        if r["last_outcome"] in SETTLED:
            return False
        if r["last_outcome"] == "call_back":
            return (r["next_action_at"] or today_s) <= today_s
        return not r["last_called"] or r["last_called"][:10] < today_s     # no answer: try again tomorrow

    def order(r: dict) -> tuple:
        group = 0 if r["last_outcome"] == "call_back" else 1 if not r["attempts"] else 2
        return group, (r["last_called"] or "") if group == 2 else "", -(r["final_score"] or 0), r["id"]

    out, seen = [], set()
    for r in sorted(filter(due, rows), key=order):
        keys = {"phone:" + re.sub(r"\D", "", r["phone"])[-10:]}
        if r["normalised_name"] and not text.is_generic_name(r["normalised_name"]):
            keys.add("name:" + r["normalised_name"])
        if keys & seen:
            continue
        seen |= keys
        out.append(r)
        if len(out) >= limit:
            break
    return out


def record_call(conn: sqlite3.Connection, pk: int, outcome: str, *, note: str = "", email: str = "",
                callback_at: str = "") -> str:
    """Log a call and apply its outcome. Returns a message for the person; raises
    ValueError for an unknown outcome, a bad address or a bad date."""
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome {outcome!r}")
    note = note.strip()[:500]
    if outcome == "email":
        email = db.norm_email(email)
        if text.email_problem(email) in ("empty", "malformed", "encoded junk"):
            raise ValueError(f"“{email or '(empty)'}” isn't an email address")
        db.set_email(conn, pk, email, "manual")
    elif outcome == "interested":
        db.set_deal(conn, pk, "interested", callback_at, note or "Interested on the phone")
    elif outcome == "not_interested":
        db.set_deal(conn, pk, "lost", "", note or "Not interested on the phone")
        conn.execute("UPDATE restaurants SET do_not_contact = 1, updated_at = ? WHERE id = ?", (db.now(), pk))
    elif outcome == "call_back":
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", callback_at.strip()):
            raise ValueError("pick the day to call back")
        conn.execute("UPDATE restaurants SET next_action_at = ?, next_action = ?, updated_at = ? WHERE id = ?",
                     (callback_at.strip(), note or "Call back", db.now(), pk))
    conn.execute("INSERT INTO calls (restaurant_id, outcome, note, called_at) VALUES (?, ?, ?, ?)",
                 (pk, outcome, note, db.now()))
    return {
        "email": f"Saved {email}: the lead can be drafted now.",
        "interested": "Marked interested: it's on the Replies page with its next step.",
        "not_interested": "Marked not interested; it won't be contacted again.",
        "call_back": f"It's back on the list on {callback_at}.",
        "wrong_number": "Taken off the list.",
        "no_answer": "It's back on the list tomorrow.",
    }[outcome]


def history(conn: sqlite3.Connection, pk: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM calls WHERE restaurant_id = ? ORDER BY id DESC", (pk,)).fetchall()


def script(cfg: AppConfig) -> str:
    """Talking points for the call: the same facts as the email, said out loud."""
    p, s = cfg.product, cfg.sender
    return f"""Ask for the owner or manager. If they're busy: "When's a good time to call back?"

"Hi, it's {s.name.split()[0]} from {p.name}. We make digital allergen menus for restaurants. \
Have you got two minutes?"

"Guests scan a QR code, choose what they need to avoid, and the menu adapts: unsafe dishes fade out, \
and dishes that can be made safe are highlighted. Your team can check the same menu during service."

"Since March 2025 the Food Standards Agency expects allergen information to be available in writing. \
{p.name} gives you that, kept up to date in one place."

"Could I put together a sample with a few of your dishes and email it over? What's the best address?"

Several sites: one account, one fixed price, no extra fees per site.
Don't say it keeps them compliant or that it's required by law."""
