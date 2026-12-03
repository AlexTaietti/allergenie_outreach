"""Flask web interface for managing leads, reviewing drafts and running the pipeline.

Start it with `outreach web` and open http://127.0.0.1:5000. It binds to
localhost by default: there is no login, so don't expose it to a network.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from math import ceil
from urllib.parse import urlencode

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)

from outreach import appconfig, db, drafts, export, qualify, text
from outreach.jobs import JOB_KINDS, JobError, JobRunner
from outreach.mailer import sender
from outreach.mailer.config import ConfigError, load_config
from outreach.scrapers import hygiene as hygiene_register
from outreach.scrapers.website import attempt_for, candidate_emails
from outreach.settings import Settings, get_settings

PAGE_SIZE = 50
REVIEW_PAGE_SIZE = 15

SORTS = {
    "score": "COALESCE(r.final_score, -99) DESC, r.id",
    "name": "r.name COLLATE NOCASE",
    "city": "r.city COLLATE NOCASE, r.name COLLATE NOCASE",
    "updated": "r.updated_at DESC",
    "id": "r.id",
}

STATE_LABELS = {
    "new": "New", "scored": "Scored, no email", "email_found": "Email found", "drafted": "Drafted",
    "approved": "Approved", "sent": "Sent", "followed_up": "Followed up", "replied": "Replied",
    "bounced": "Bounced", "unsubscribed": "Unsubscribed", "disqualified": "Disqualified",
}


def _secret_key(settings: Settings) -> str:
    path = settings.data_dir / ".flask_secret"
    if path.exists():
        return path.read_text().strip()
    settings.ensure_dirs()
    key = secrets.token_hex(32)
    path.write_text(key)
    return key


def restaurant_filters(args) -> tuple[str, list, dict]:
    """Translate query-string filters into (where_sql, params, active_filters)."""
    f = {
        "q": (args.get("q") or "").strip(),
        "city": (args.get("city") or "").strip(),
        "stage": args.get("stage") or "scraped",
        "state": args.get("state") or "",
        "tier": args.get("tier") or "",
        "email": args.get("email") or "",
        "source": args.get("source") or "",
        "verification": args.get("verification") or "",
        "flag": (args.get("flag") or "").strip(),
        "reason": (args.get("reason") or "").strip(),
    }
    where, params = [], []
    if f["q"]:
        like = f"%{f['q']}%"
        where.append("(r.name LIKE ? OR r.email LIKE ? OR r.website LIKE ? OR r.phone LIKE ? "
                     "OR r.address LIKE ? OR r.restaurant_id = ?)")
        params += [like, like, like, like, like, f["q"]]
    if f["city"]:
        where.append("r.city = ? COLLATE NOCASE")
        params.append(f["city"])
    if f["stage"] == "scraped":
        where.append("r.detail_scraped_at IS NOT NULL")
    elif f["stage"] == "stub":
        where.append("r.detail_scraped_at IS NULL")
    if f["state"] in STATE_LABELS:
        where.append(f"({db.STATE_SQL}) = ?")
        params.append(f["state"])
    elif f["state"] == "qualified":
        where.append(db.QUALIFIES_SQL)
    if f["tier"] in ("A", "B", "C"):
        where.append(f"r.fit_tier = ? AND {db.QUALIFIES_SQL}")
        params.append(f["tier"])
    if f["email"] == "has":
        where.append("r.email != ''")
    elif f["email"] == "none":
        where.append("r.email = ''")
    elif f["email"] == "none_with_website":
        where.append("r.email = '' AND r.website != ''")
    if f["source"]:
        where.append("r.email_source = ?")
        params.append(f["source"])
    if f["verification"] == "unverified":
        where.append("r.email != '' AND r.email NOT IN (SELECT email FROM email_verifications)")
    elif f["verification"]:
        where.append("r.email IN (SELECT email FROM email_verifications WHERE status = ?)")
        params.append(f["verification"])
    if f["flag"]:
        where.append("r.flags LIKE ?")
        params.append(f"%{f['flag']}%")
    if f["reason"]:
        where.append("r.disqualified LIKE ?")
        params.append(f"{f['reason']}%")
    return " AND ".join(where), params, f


def create_app(settings: Settings | None = None) -> Flask:
    settings = settings or get_settings()
    settings.ensure_dirs()
    app = Flask(__name__)
    app.config["SETTINGS"] = settings
    app.secret_key = _secret_key(settings)
    runner = JobRunner(settings)
    runner.reconcile()
    app.extensions["job_runner"] = runner

    def cfg() -> appconfig.AppConfig:
        return appconfig.load(settings.app_config_path)

    # ── Request plumbing ──────────────────────────────────────────────────────

    def get_db() -> sqlite3.Connection:
        if "db" not in g:
            g.db = db.connect(settings.db_path)
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    def csrf_token() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return session["csrf"]

    @app.before_request
    def check_csrf():
        if request.method == "POST":
            sent = request.form.get("csrf") or request.headers.get("X-CSRF-Token")
            if not sent or sent != session.get("csrf"):
                abort(400, "Missing or invalid CSRF token — reload the page and try again.")

    @app.context_processor
    def inject():
        def page_url(**changes):
            args = {k: v for k, v in request.args.items()}
            args.update(changes)
            args = {k: v for k, v in args.items() if v not in (None, "")}
            return f"{request.path}?{urlencode(args)}"

        conn = get_db()
        return {
            "csrf_token": csrf_token, "page_url": page_url, "state_labels": STATE_LABELS,
            "running_jobs": conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('running', 'stopping')").fetchone()[0],
            "to_review": conn.execute("SELECT COUNT(*) FROM drafts WHERE status = 'draft'").fetchone()[0],
        }

    @app.template_filter("num")
    def num(value):
        return f"{value or 0:,}"

    @app.template_filter("fromjson")
    def fromjson(value):
        return json.loads(value) if value else []

    @app.template_filter("blocking")
    def blocking(flags):
        return [f for f in flags if f.startswith("✗")]

    @app.template_filter("when")
    def when(value):
        return f"{value} UTC" if value else "before migration"

    def back(default: str) -> str:
        return _safe_next(request.form.get("next")) or default

    # ── Dashboard ─────────────────────────────────────────────────────────────

    @app.get("/")
    def dashboard():
        conn = get_db()
        c = cfg()
        stats = db.pipeline_stats(conn)
        states = dict(conn.execute(f"SELECT {db.STATE_SQL} AS state, COUNT(*) FROM restaurants r "
                                   "WHERE detail_scraped_at IS NOT NULL GROUP BY state").fetchall())
        tiers = dict(conn.execute(f"SELECT fit_tier, COUNT(*) FROM restaurants r WHERE fit_tier != '' "
                                  f"AND {db.QUALIFIES_SQL} AND email != '' GROUP BY fit_tier").fetchall())
        bounced, sent_n, rate = sender.bounce_stats(conn)
        open_, why = sender.window(c)
        sending = {"today": sender.sent_today(conn, c), "limit": c.sending.daily_limit, "open": open_,
                   "why": why, "approved": len(sender.queue(conn)), "bounced": bounced, "sent": sent_n,
                   "rate": rate, "paused": sender.bounce_pause(conn, c)}
        jobs = conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 5").fetchall()
        reasons = qualify.disqualification_summary(conn, 12)
        scored = conn.execute("SELECT COUNT(*) FROM restaurants WHERE final_score IS NOT NULL").fetchone()[0]
        return render_template("dashboard.html", stats=stats, states=states, tiers=tiers, sending=sending,
                               send_records=db.send_record_counts(conn),
                               jobs=jobs, reasons=reasons, scored=scored, variants=drafts.variant_stats(conn))

    # ── Leads ─────────────────────────────────────────────────────────────────

    @app.get("/restaurants")
    def restaurants():
        conn = get_db()
        where, params, filters = restaurant_filters(request.args)
        sort = request.args.get("sort", "score")
        order = SORTS.get(sort, SORTS["score"])
        page = max(1, request.args.get("page", 1, type=int))
        where_sql = f"WHERE {where}" if where else ""
        total = conn.execute(f"SELECT COUNT(*) FROM restaurants r {where_sql}", params).fetchone()[0]
        rows = conn.execute(f"""
            SELECT r.*, {db.STATE_SQL} AS state, v.status AS verification
            FROM restaurants r
            LEFT JOIN email_verifications v ON v.email = r.email AND r.email != ''
            {where_sql} ORDER BY {order} LIMIT ? OFFSET ?""",
            [*params, PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
        sources = [r[0] for r in conn.execute(
            "SELECT DISTINCT email_source FROM restaurants WHERE email_source != '' ORDER BY 1")]
        return render_template("restaurants.html", rows=rows, total=total, page=page,
                               pages=max(1, ceil(total / PAGE_SIZE)), filters=filters,
                               sort=sort, sources=sources)

    @app.get("/restaurants/export.csv")
    def restaurants_export():
        where, params, _ = restaurant_filters(request.args)
        body = export.restaurants_csv(get_db(), where, params, include_stubs=True)
        return Response("﻿" + body, mimetype="text/csv", headers={
            "Content-Disposition": "attachment; filename=restaurants.csv"})

    @app.get("/cities.json")
    def cities_json():
        q = (request.args.get("q") or "").strip()
        rows = get_db().execute(
            "SELECT city FROM restaurants WHERE city LIKE ? AND detail_scraped_at IS NOT NULL "
            "GROUP BY city COLLATE NOCASE ORDER BY COUNT(*) DESC LIMIT 20", (f"{q}%",)).fetchall()
        return jsonify([r[0] for r in rows])

    @app.get("/restaurants/<int:pk>")
    def restaurant(pk: int):
        conn = get_db()
        r = conn.execute(f"SELECT r.*, {db.STATE_SQL} AS state FROM restaurants r WHERE r.id = ?", (pk,)).fetchone()
        if not r:
            abort(404)
        email = r["email"]
        one = lambda sql, *a: conn.execute(sql, a).fetchone()  # noqa: E731
        ctx = {
            "r": r,
            "send": one("SELECT * FROM email_sends WHERE email = ?", email) if email else None,
            "verification": one("SELECT * FROM email_verifications WHERE email = ?", email) if email else None,
            "suppressed": one("SELECT * FROM suppressions WHERE email = ?", email) if email else None,
            "shared": conn.execute("SELECT id, name, city FROM restaurants WHERE email = ? AND id != ? LIMIT 50",
                                   (email, pk)).fetchall() if email else [],
            "same_name": conn.execute(
                "SELECT id, name, city, email FROM restaurants WHERE normalised_name = ? AND id != ? "
                "AND normalised_name != '' LIMIT 20", (r["normalised_name"], pk)).fetchall(),
            "web_attempt": attempt_for(conn, r["website"]) if r["website"] else None,
            "fb_attempt": one("SELECT * FROM fb_attempts WHERE fb_id = ?", r["restaurant_id"]) if r["restaurant_id"] else None,
            "candidates": candidate_emails(conn, r["website"]) if r["website"] else [],
            "drafts": conn.execute("SELECT * FROM drafts WHERE restaurant_id = ? ORDER BY id DESC", (pk,)).fetchall(),
            "hygiene": one("SELECT * FROM hygiene WHERE fhrs_id = ?", r["fhrs_id"]) if r["fhrs_id"] else None,
            "osm": one("SELECT p.* FROM hygiene h JOIN osm_places p ON p.osm_ref = h.osm_ref WHERE h.fhrs_id = ?",
                       r["fhrs_id"]) if r["fhrs_id"] else None,
            "hygiene_url": hygiene_register.page_url,
            "fields": db.EDITABLE_FIELDS,
            "business_types": db.BUSINESS_TYPES,
            "social_statuses": db.SOCIAL_STATUSES,
        }
        return render_template("restaurant.html", **ctx)

    def _requalify(conn, pk):
        """Re-score the edited lead (and its chain/contacted checks) straight away."""
        qualify.rescore(conn, cfg(), [pk])

    @app.post("/restaurants/<int:pk>")
    def restaurant_update(pk: int):
        conn = get_db()
        if not db.get_restaurant(conn, pk):
            abort(404)
        changes = {f: request.form.get(f, "") for f in db.EDITABLE_FIELDS + db.REVIEW_FIELDS if f in request.form}
        changes["do_not_contact"] = request.form.get("do_not_contact") == "on"
        new_email = db.norm_email(changes.get("email", ""))
        if new_email and text.email_problem(new_email) in ("malformed", "encoded junk"):
            flash("That doesn't look like an email address — not saved.", "error")
            return redirect(url_for("restaurant", pk=pk))
        old_email = db.get_restaurant(conn, pk)["email"]
        with db.transaction(conn):
            db.update_restaurant(conn, pk, changes)
        _requalify(conn, pk)
        if "email" in changes and new_email != old_email and new_email:
            for note in email_change_notes(conn, pk, new_email):
                flash(note, "error")
        flash("Saved and re-scored." + (" Unsent drafts now go to the new address."
                                         if "email" in changes and new_email != old_email else ""), "ok")
        return redirect(url_for("restaurant", pk=pk))

    @app.post("/restaurants/<int:pk>/email")
    def restaurant_set_email(pk: int):
        conn = get_db()
        if not db.get_restaurant(conn, pk):
            abort(404)
        email = request.form.get("email", "")
        with db.transaction(conn):
            db.set_email(conn, pk, email, "manual" if email else "")
        _requalify(conn, pk)
        flash(f"Email set to {email}." if email else "Email cleared.", "ok")
        return redirect(url_for("restaurant", pk=pk))

    @app.post("/restaurants/<int:pk>/manual")
    def restaurant_manual(pk: int):
        conn = get_db()
        status = request.form.get("manual_status", "")
        if status not in ("", "include", "exclude"):
            abort(400)
        with db.transaction(conn):
            db.update_restaurant(conn, pk, {"manual_status": status})
        _requalify(conn, pk)
        flash({"include": "Included despite the rules.", "exclude": "Excluded.",
               "": "Back to the automatic rules."}[status], "ok")
        return redirect(back(url_for("restaurant", pk=pk)))

    @app.post("/restaurants/<int:pk>/draft")
    def restaurant_draft(pk: int):
        conn = get_db()
        lead = conn.execute("SELECT * FROM restaurants WHERE id = ?", (pk,)).fetchone()
        if not lead:
            abort(404)
        kind = request.form.get("kind", "initial")
        with db.transaction(conn):
            if kind == "form":
                findings, sites = drafts._context(conn, dict(lead))
                draft_id = drafts.save(conn, dict(lead), drafts.compose_form(dict(lead), cfg(), findings=findings,
                                                                               sites=sites), cfg(), kind="form", email="")
            else:
                made = drafts.eligible_leads(conn, min_tier="C", lead_ids=[pk])
                if not made:
                    flash("Can't draft this lead: it needs an email and must qualify, with no draft or send "
                          "for this business yet.", "error")
                    return redirect(url_for("restaurant", pk=pk))
                findings, sites = drafts._context(conn, made[0])
                draft_id = drafts.save(conn, made[0], drafts.compose(made[0], cfg(), findings=findings, sites=sites), cfg())
        return redirect(url_for("review", status="draft") + f"#d{draft_id}")

    @app.post("/restaurants/<int:pk>/outcome")
    def restaurant_outcome(pk: int):
        conn = get_db()
        r = db.get_restaurant(conn, pk)
        if not r or not r["email"]:
            abort(400)
        outcome = request.form.get("outcome", "")
        with db.transaction(conn):
            if outcome == "clear":
                db.clear_outcome(conn, r["email"])
            elif outcome in db.OUTCOMES:
                db.record_outcome(conn, r["email"], outcome)
            else:
                abort(400)
        flash("Outcome cleared." if outcome == "clear" else f"Marked {outcome}."
              + (" The address is suppressed." if outcome in ("unsubscribed", "bounced") else ""), "ok")
        return redirect(back(url_for("restaurant", pk=pk)))

    @app.post("/restaurants/<int:pk>/hygiene/reject")
    def restaurant_hygiene_reject(pk: int):
        conn = get_db()
        hygiene_register.reject_link(conn, pk)
        _requalify(conn, pk)
        flash("Unlinked from the hygiene register; this match won't be suggested again.", "ok")
        return redirect(url_for("restaurant", pk=pk))

    # ── Hygiene register ──────────────────────────────────────────────────────

    def register_filters(args) -> tuple[str, list, dict]:
        f = {"q": (args.get("q") or "").strip(), "authority": (args.get("authority") or "").strip(),
             "type": args.get("type", ""), "show": args.get("show", "new"), "contact": args.get("contact", "")}
        where, params = ["h.removed_at IS NULL"], []
        if f["q"]:
            where.append("(h.name LIKE ? OR h.postcode LIKE ? OR h.town LIKE ?)")
            params += [f"%{f['q']}%", f"{f['q'].upper()}%", f"{f['q']}%"]
        if f["authority"]:
            where.append("h.authority = ?")
            params.append(f["authority"])
        if f["type"]:
            where.append("h.business_type = ?")
            params.append(f["type"])
        if f["show"] == "new":
            where.append("h.rating LIKE 'Awaiting%' AND r.id IS NULL")
        elif f["show"] == "unlinked":
            where.append("r.id IS NULL")
        elif f["show"] == "linked":
            where.append("r.id IS NOT NULL")
        elif f["show"] == "removed":
            where[0] = "h.removed_at IS NOT NULL"
        if f["contact"] == "website":
            where.append("p.website != ''")
        elif f["contact"] == "any":
            where.append("p.osm_ref IS NOT NULL")
        base = ("FROM hygiene h LEFT JOIN restaurants r ON r.fhrs_id = h.fhrs_id "
                "LEFT JOIN osm_places p ON p.osm_ref = h.osm_ref WHERE " + " AND ".join(where))
        return base, params, f

    @app.get("/hygiene")
    def hygiene():
        conn = get_db()
        base, params, f = register_filters(request.args)
        page = max(1, request.args.get("page", 1, type=int))
        total = conn.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
        addable = conn.execute(f"SELECT COUNT(*) {base} AND r.id IS NULL AND p.website != ''", params).fetchone()[0]
        rows = conn.execute(f"SELECT h.*, r.id AS lead_id, r.name AS lead_name, p.website AS osm_website, "
                            f"p.phone AS osm_phone, p.email AS osm_email {base} "
                            "ORDER BY h.first_seen DESC, h.rating_date DESC, h.name LIMIT ? OFFSET ?",
                            [*params, PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
        stats = conn.execute("SELECT COUNT(*) AS total, SUM(removed_at IS NULL AND rating LIKE 'Awaiting%') AS new, "
                             "SUM(removed_at IS NOT NULL) AS removed, COUNT(DISTINCT authority) AS councils, "
                             "SUM(osm_ref IS NOT NULL) AS on_osm FROM hygiene").fetchone()
        linked = conn.execute("SELECT COUNT(*) FROM restaurants WHERE fhrs_id IS NOT NULL").fetchone()[0]
        authorities = [a for (a,) in conn.execute("SELECT DISTINCT authority FROM hygiene ORDER BY 1")]
        return render_template("hygiene.html", rows=rows, total=total, page=page, addable=addable,
                               pages=max(1, ceil(total / PAGE_SIZE)), f=f, stats=stats, linked=linked,
                               authorities=authorities, types=list(hygiene_register.FOOD_SERVICE_TYPES.values()),
                               hygiene_url=hygiene_register.page_url, kind=JOB_KINDS["hygiene"],
                               osm_kind=JOB_KINDS["osm"])

    @app.post("/hygiene/add-listed")
    def hygiene_add_listed():
        conn = get_db()
        base, params, _ = register_filters(request.form)
        ids = [i for (i, w) in conn.execute(
            f"SELECT h.fhrs_id, p.website {base} AND r.id IS NULL AND p.website != '' LIMIT 2000", params)
            if text.clean_website(w)]
        added = [hygiene_register.add_as_lead(conn, i) for i in ids]
        if added:
            qualify.rescore(conn, cfg(), added)
        flash(f"Added {len(added)} businesses as leads. Next: Jobs → Find emails on websites.", "ok")
        return redirect(url_for("hygiene", **{k: v for k, v in request.form.items() if k in
                                               ("q", "authority", "type", "show", "contact")}))

    @app.post("/hygiene/<int:fhrs_id>/add")
    def hygiene_add(fhrs_id: int):
        conn = get_db()
        try:
            pk = hygiene_register.add_as_lead(conn, fhrs_id)
        except LookupError:
            abort(404)
        _requalify(conn, pk)
        flash("Added as a lead. Add their website or email to contact them.", "ok")
        return redirect(url_for("restaurant", pk=pk))

    # ── Review queue ──────────────────────────────────────────────────────────

    @app.get("/review")
    def review():
        conn = get_db()
        c = cfg()
        status = request.args.get("status", "draft")
        kind = request.args.get("kind", "")
        page = max(1, request.args.get("page", 1, type=int))
        where, params = ["d.status = ?"], [status]
        if kind:
            where.append("d.kind = ?")
            params.append(kind)
        order = "r.final_score DESC, d.id" if status == "draft" else "COALESCE(d.sent_at, d.approved_at, d.updated_at) DESC"
        total = conn.execute(f"SELECT COUNT(*) FROM drafts d WHERE {' AND '.join(where)}", params).fetchone()[0]
        rows = conn.execute(f"""
            SELECT d.*, r.name, r.city, r.category, r.final_score, r.fit_tier, r.fit_reasons, r.business_type,
                   r.website, r.email_source
            FROM drafts d JOIN restaurants r ON r.id = d.restaurant_id
            WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ? OFFSET ?""",
            [*params, REVIEW_PAGE_SIZE, (page - 1) * REVIEW_PAGE_SIZE]).fetchall()
        counts = dict(conn.execute("SELECT status, COUNT(*) FROM drafts GROUP BY status").fetchall())
        open_, why = sender.window(c)
        try:
            load_config(settings, create=False)
            mailbox_error = ""
        except ConfigError as exc:
            mailbox_error = str(exc)
        sending = {"today": sender.sent_today(conn, c), "limit": c.sending.daily_limit, "open": open_, "why": why,
                   "paused": sender.bounce_pause(conn, c), "rate": sender.bounce_stats(conn)[2]}
        followups_due = conn.execute(
            "SELECT COUNT(*) FROM drafts d WHERE d.kind = 'initial' AND d.status = 'sent' "
            "AND julianday('now') - julianday(d.sent_at) >= ? AND NOT EXISTS (SELECT 1 FROM drafts f WHERE f.parent_id = d.id) "
            "AND d.email NOT IN (SELECT email FROM email_sends WHERE outcome != '')",
            (c.sending.followup_after_days[0],)).fetchone()[0]
        briefs = {}
        for row in rows:
            if row["status"] in ("draft", "approved", "rejected", "blocked", "failed"):
                lead = dict(db.get_restaurant(conn, row["restaurant_id"]))
                findings, _ = drafts._context(conn, lead)
                briefs[row["id"]] = drafts.brief(lead, dict(row), c, findings)
        return render_template("review.html", rows=rows, total=total, page=page, briefs=briefs,
                               pages=max(1, ceil(total / REVIEW_PAGE_SIZE)), status=status, kind=kind,
                               counts=counts, sending=sending, mailbox_error=mailbox_error,
                               kinds=JOB_KINDS, followups_due=followups_due, cfg=c)

    @app.post("/review/<int:draft_id>")
    def review_update(draft_id: int):
        conn = get_db()
        c = cfg()
        row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        if not row:
            abort(404)
        action = request.form.get("action", "save")
        editable = row["status"] in ("draft", "rejected", "approved", "blocked", "failed")
        new_email = db.norm_email(request.form.get("email", row["email"]))
        if editable and row["kind"] == "initial" and new_email != row["email"]:
            if text.email_problem(new_email) in ("empty", "malformed", "encoded junk"):
                flash(f"“{new_email or '(empty)'}” isn't an email address — the address wasn't changed.", "error")
                return redirect(back(url_for("review")) + f"#d{draft_id}")
            with db.transaction(conn):
                db.set_email(conn, row["restaurant_id"], new_email, "manual")
            qualify.rescore(conn, c, [row["restaurant_id"]])
            for note in email_change_notes(conn, row["restaurant_id"], new_email):
                flash(note, "error")
            flash(f"Address changed to {new_email}.", "ok")
            row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        with db.transaction(conn):
            if editable and "body" in request.form:
                drafts.update_draft(conn, draft_id, request.form.get("subject", row["subject"]),
                                    request.form["body"], c)
            if action == "approve":
                if row["status"] in ("approved", "blocked", "failed"):
                    conn.execute("UPDATE drafts SET status = 'draft' WHERE id = ?", (draft_id,))
                problems = drafts.approve(conn, draft_id, c)
                if problems:
                    flash(f"Not approved: {'; '.join(problems)}", "error")
                else:
                    flash("Approved — it'll go out with the next send run.", "ok")
            elif action == "reject":
                drafts.set_status(conn, draft_id, "rejected")
                flash("Rejected.", "ok")
            elif action == "unapprove":
                drafts.set_status(conn, draft_id, "draft")
                flash("Moved back to drafts.", "ok")
            elif action == "mark_sent" and row["kind"] == "form":
                drafts.set_status(conn, draft_id, "sent")
                flash("Recorded as sent through the contact form.", "ok")
            elif action == "save":
                flash("Saved.", "ok")
        return redirect(back(url_for("review")) + f"#d{draft_id}")

    def email_change_notes(conn, restaurant_pk: int, email: str) -> list[str]:
        """Warnings worth seeing right after changing an address by hand."""
        notes = []
        problem = text.email_problem(email)
        if problem:
            notes.append(f"Check {email}: {problem}.")
        if conn.execute("SELECT 1 FROM suppressions WHERE email = ?", (email,)).fetchone():
            notes.append(f"{email} is suppressed — it won't be sent.")
        if conn.execute("SELECT 1 FROM email_sends WHERE email = ? AND status = 'sent'", (email,)).fetchone():
            notes.append(f"{email} has already been emailed — it won't be sent again.")
        others = conn.execute("SELECT name FROM restaurants WHERE email = ? AND id != ? LIMIT 3",
                              (email, restaurant_pk)).fetchall()
        if others:
            notes.append(f"{email} is also on: {', '.join(o['name'] for o in others)}.")
        lead = db.get_restaurant(conn, restaurant_pk)
        if lead["disqualified"] and lead["manual_status"] != "include":
            notes.append(f"With this address the lead is disqualified: {lead['disqualified']}.")
        return notes

    @app.post("/sends/clear-imported")
    def clear_imported_sends():
        conn = get_db()
        with db.transaction(conn):
            n = db.clear_legacy_sends(conn)
        qualify.run(conn, cfg())
        flash(f"Cleared {n} imported 'sent' records and re-scored. Emails sent from this app are untouched.", "ok")
        return redirect(url_for("dashboard"))

    @app.get("/outreach")
    def outreach():
        return redirect(url_for("review"))

    # ── Emails ────────────────────────────────────────────────────────────────

    @app.get("/emails")
    def emails():
        conn = get_db()
        q = (request.args.get("q") or "").strip().lower()
        status = request.args.get("status", "")
        shared = request.args.get("shared", "")
        sort = request.args.get("sort", "count")
        page = max(1, request.args.get("page", 1, type=int))
        where, params = ["r.email != ''"], []
        if q:
            where.append("instr(r.email, ?) > 0")
            params.append(q)
        having = "HAVING COUNT(*) > 1" if shared == "1" else ""
        base = f"""
            SELECT r.email, COUNT(*) AS restaurants, MIN(r.id) AS first_id, MIN(r.name) AS name,
                   GROUP_CONCAT(DISTINCT r.email_source) AS sources, MAX(r.do_not_contact) AS dnc,
                   s.status AS send_status, s.updated_at AS sent_at, s.outcome AS outcome,
                   v.status AS verification, (sp.email IS NOT NULL) AS suppressed
            FROM restaurants r
            LEFT JOIN email_sends s ON s.email = r.email
            LEFT JOIN email_verifications v ON v.email = r.email
            LEFT JOIN suppressions sp ON sp.email = r.email
            WHERE {' AND '.join(where)} GROUP BY r.email {having}"""
        outer = []
        if status == "sent":
            outer.append("send_status = 'sent'")
        elif status == "failed":
            outer.append("send_status = 'failed'")
        elif status == "pending":
            outer.append("send_status IS NULL AND NOT suppressed AND NOT dnc")
        elif status == "suppressed":
            outer.append("suppressed")
        elif status == "malformed":
            outer.append("NOT plausible_email(email)")
        elif status in ("replied", "bounced", "unsubscribed"):
            outer.append("outcome = ?")
            params.append(status)
        elif status in ("invalid", "no_mx", "valid", "catch_all", "error"):
            outer.append("verification = ?")
            params.append(status)
        outer_sql = f"WHERE {' AND '.join(outer)}" if outer else ""
        order = {"count": "restaurants DESC, email", "email": "email",
                 "sent": "sent_at IS NULL, sent_at = '', sent_at DESC, email"}.get(sort, "restaurants DESC, email")
        total = conn.execute(f"SELECT COUNT(*) FROM ({base}) {outer_sql}", params).fetchone()[0]
        rows = conn.execute(f"SELECT * FROM ({base}) {outer_sql} ORDER BY {order} LIMIT ? OFFSET ?",
                            [*params, PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
        return render_template("emails.html", rows=rows, total=total, page=page,
                               pages=max(1, ceil(total / PAGE_SIZE)), q=q, status=status,
                               shared=shared, sort=sort)

    @app.post("/emails/action")
    def email_action():
        conn = get_db()
        email = db.norm_email(request.form.get("email"))
        action = request.form.get("action")
        if not email:
            abort(400)
        with db.transaction(conn):
            if action == "suppress":
                db.suppress(conn, email, request.form.get("reason", "manual"))
                flash(f"{email} will never be emailed.", "ok")
            elif action == "unsuppress":
                db.unsuppress(conn, email)
                flash(f"{email} removed from the suppression list.", "ok")
            elif action == "clear":
                n = db.clear_email_everywhere(conn, email)
                flash(f"Removed {email} from {n} restaurant(s).", "ok")
            elif action == "clear_suppress":
                n = db.clear_email_everywhere(conn, email)
                db.suppress(conn, email, "junk")
                flash(f"Removed {email} from {n} restaurant(s) and suppressed it.", "ok")
            else:
                abort(400)
        return redirect(back(url_for("emails")))

    # ── Jobs ──────────────────────────────────────────────────────────────────

    @app.get("/jobs")
    def jobs():
        runner.reconcile()
        rows = get_db().execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 100").fetchall()
        return render_template("jobs.html", jobs=rows, kinds=JOB_KINDS)

    @app.post("/jobs")
    def job_start():
        kind = request.form.get("kind", "")
        try:
            job_id = runner.start(kind, request.form.get)
        except JobError as exc:
            flash(str(exc), "error")
            return redirect(back(url_for("jobs")))
        return redirect(url_for("job", job_id=job_id))

    @app.get("/jobs/<int:job_id>")
    def job(job_id: int):
        row = get_db().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            abort(404)
        return render_template("job.html", job=row, kind=JOB_KINDS.get(row["kind"]))

    @app.get("/jobs/<int:job_id>/log")
    def job_log(job_id: int):
        row = get_db().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            abort(404)
        text, offset = runner.read_log(row, request.args.get("offset", 0, type=int))
        return jsonify(text=text, offset=offset, status=row["status"], exit_code=row["exit_code"])

    @app.post("/jobs/<int:job_id>/stop")
    def job_stop(job_id: int):
        try:
            runner.stop(job_id)
            flash("Stop requested — the job saves its progress and exits.", "ok")
        except JobError as exc:
            flash(str(exc), "error")
        return redirect(url_for("job", job_id=job_id))

    return app


def _safe_next(target: str | None) -> str | None:
    """Only allow same-site relative redirects."""
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return None
