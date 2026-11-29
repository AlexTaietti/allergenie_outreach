"""Flask web interface for browsing and managing the pipeline data.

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

from outreach import db, export
from outreach.jobs import JOB_KINDS, JobError, JobRunner
from outreach.mailer import sender
from outreach.mailer.config import ConfigError, load_body, load_config
from outreach.scrapers.website import candidate_emails
from outreach.settings import Settings, get_settings

PAGE_SIZE = 50

SORTS = {
    "name": "r.name COLLATE NOCASE",
    "city": "r.city COLLATE NOCASE, r.name COLLATE NOCASE",
    "updated": "r.updated_at DESC",
    "id": "r.id",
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
        "email": args.get("email") or "",
        "send": args.get("send") or "",
        "source": args.get("source") or "",
        "verification": args.get("verification") or "",
        "dnc": args.get("dnc") or "",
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
    if f["email"] == "has":
        where.append("r.email != ''")
    elif f["email"] == "none":
        where.append("r.email = ''")
    elif f["email"] == "none_with_website":
        where.append("r.email = '' AND r.website != ''")
    if f["send"] == "sent":
        where.append("r.email IN (SELECT email FROM email_sends WHERE status = 'sent')")
    elif f["send"] == "failed":
        where.append("r.email IN (SELECT email FROM email_sends WHERE status = 'failed')")
    elif f["send"] == "unsent":
        where.append("r.email != '' AND r.email NOT IN (SELECT email FROM email_sends WHERE status = 'sent')")
    if f["source"]:
        where.append("r.email_source = ?")
        params.append(f["source"])
    if f["verification"] == "unverified":
        where.append("r.email != '' AND r.email NOT IN (SELECT email FROM email_verifications)")
    elif f["verification"]:
        where.append("r.email IN (SELECT email FROM email_verifications WHERE status = ?)")
        params.append(f["verification"])
    if f["dnc"] == "1":
        where.append("r.do_not_contact = 1")
    elif f["dnc"] == "0":
        where.append("r.do_not_contact = 0")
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
            args.update({k: v for k, v in changes.items()})
            args = {k: v for k, v in args.items() if v not in (None, "")}
            return f"{request.path}?{urlencode(args)}"

        running = get_db().execute("SELECT COUNT(*) FROM jobs WHERE status IN ('running', 'stopping')").fetchone()[0]
        return {"csrf_token": csrf_token, "page_url": page_url, "running_jobs": running}

    @app.template_filter("num")
    def num(value):
        return f"{value or 0:,}"

    @app.template_filter("when")
    def when(value):
        return f"{value} UTC" if value else "before migration"

    @app.template_filter("fromjson")
    def fromjson(value):
        return json.loads(value) if value else []

    # ── Dashboard ─────────────────────────────────────────────────────────────

    @app.get("/")
    def dashboard():
        conn = get_db()
        stats = db.pipeline_stats(conn)
        stats["pending"] = sender.count_pending(conn)
        cities = conn.execute("""
            SELECT city, COUNT(*) AS restaurants, SUM(email != '') AS with_email,
                   SUM(email IN (SELECT email FROM email_sends WHERE status = 'sent')) AS sent
            FROM restaurants WHERE detail_scraped_at IS NOT NULL AND city != ''
            GROUP BY city COLLATE NOCASE ORDER BY restaurants DESC LIMIT 15""").fetchall()
        jobs = conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 5").fetchall()
        return render_template("dashboard.html", stats=stats, cities=cities, jobs=jobs)

    # ── Restaurants ───────────────────────────────────────────────────────────

    @app.get("/restaurants")
    def restaurants():
        conn = get_db()
        where, params, filters = restaurant_filters(request.args)
        sort = request.args.get("sort", "id")
        order = SORTS.get(sort, SORTS["id"])
        page = max(1, request.args.get("page", 1, type=int))
        where_sql = f"WHERE {where}" if where else ""
        total = conn.execute(f"SELECT COUNT(*) FROM restaurants r {where_sql}", params).fetchone()[0]
        rows = conn.execute(f"""
            SELECT r.*, s.status AS send_status, v.status AS verification,
                   (SELECT COUNT(*) FROM restaurants r2 WHERE r2.email = r.email AND r.email != '') AS email_shared,
                   (r.email IN (SELECT email FROM suppressions)) AS suppressed
            FROM restaurants r
            LEFT JOIN email_sends s ON s.email = r.email AND r.email != ''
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
        where, params, filters = restaurant_filters(request.args)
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
        r = db.get_restaurant(conn, pk)
        if not r:
            abort(404)
        email = r["email"]
        ctx = {
            "r": r,
            "send": conn.execute("SELECT * FROM email_sends WHERE email = ?", (email,)).fetchone() if email else None,
            "verification": conn.execute("SELECT * FROM email_verifications WHERE email = ?", (email,)).fetchone() if email else None,
            "suppressed": conn.execute("SELECT * FROM suppressions WHERE email = ?", (email,)).fetchone() if email else None,
            "shared": conn.execute("SELECT id, name, city FROM restaurants WHERE email = ? AND id != ? LIMIT 50",
                                   (email, pk)).fetchall() if email else [],
            "web_attempt": conn.execute("SELECT * FROM website_attempts WHERE url_key = ?",
                                        (db.website_key(r["website"]),)).fetchone() if r["website"] else None,
            "fb_attempt": conn.execute("SELECT * FROM fb_attempts WHERE fb_id = ?",
                                       (r["restaurant_id"],)).fetchone() if r["restaurant_id"] else None,
            "candidates": candidate_emails(conn, r["website"]) if r["website"] else [],
            "fields": db.EDITABLE_FIELDS,
        }
        return render_template("restaurant.html", **ctx)

    @app.post("/restaurants/<int:pk>")
    def restaurant_update(pk: int):
        conn = get_db()
        if not db.get_restaurant(conn, pk):
            abort(404)
        changes = {f: request.form.get(f, "") for f in db.EDITABLE_FIELDS if f in request.form}
        changes["do_not_contact"] = request.form.get("do_not_contact") == "on"
        if changes.get("email") and "@" not in changes["email"]:
            flash("That doesn't look like an email address — not saved.", "error")
            return redirect(url_for("restaurant", pk=pk))
        with db.transaction(conn):
            db.update_restaurant(conn, pk, changes)
        flash("Saved.", "ok")
        return redirect(url_for("restaurant", pk=pk))

    @app.post("/restaurants/<int:pk>/email")
    def restaurant_set_email(pk: int):
        conn = get_db()
        if not db.get_restaurant(conn, pk):
            abort(404)
        email = request.form.get("email", "")
        with db.transaction(conn):
            db.set_email(conn, pk, email, "manual" if email else "")
        flash(f"Email set to {email}." if email else "Email cleared.", "ok")
        return redirect(url_for("restaurant", pk=pk))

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
                   s.status AS send_status, s.updated_at AS sent_at, v.status AS verification,
                   (sp.email IS NOT NULL) AS suppressed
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
        return redirect(_safe_next(request.form.get("next")) or url_for("emails"))

    # ── Outreach ──────────────────────────────────────────────────────────────

    @app.get("/outreach")
    def outreach():
        conn = get_db()
        try:
            config, config_error = load_config(settings, create=False), None
        except ConfigError as exc:
            config, config_error = None, str(exc)
        template = settings.template_html.read_text(encoding="utf-8") if settings.template_html.exists() else ""
        recent = conn.execute("""
            SELECT s.*, (SELECT name FROM restaurants WHERE email = s.email LIMIT 1) AS name
            FROM email_sends s ORDER BY s.updated_at = '', s.updated_at DESC, s.rowid DESC LIMIT 15""").fetchall()
        return render_template(
            "outreach.html", config=config.public() if config else None, config_error=config_error,
            config_path=settings.smtp_config, template=template, template_path=settings.template_html,
            pending=sender.count_pending(conn), next_up=sender.pending(conn, limit=10), recent=recent,
            send_kind=JOB_KINDS["send"], test_kind=JOB_KINDS["send-test"])

    @app.get("/outreach/preview")
    def outreach_preview():
        if not settings.template_html.exists():
            return Response("<p>No template yet.</p>", mimetype="text/html")
        resp = Response(settings.template_html.read_text(encoding="utf-8"), mimetype="text/html")
        resp.headers["Content-Security-Policy"] = "script-src 'none'"
        return resp

    @app.get("/outreach/preview.txt")
    def outreach_preview_text():
        try:
            _, plain = load_body(settings)
        except ConfigError as exc:
            plain = str(exc)
        return Response(plain, mimetype="text/plain")

    @app.post("/outreach/template")
    def outreach_template():
        body = request.form.get("template", "")
        if not body.strip():
            flash("The template can't be empty.", "error")
        else:
            settings.template_html.write_text(body.replace("\r\n", "\n"), encoding="utf-8")
            flash("Template saved.", "ok")
        return redirect(url_for("outreach") + "#template")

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
            return redirect(_safe_next(request.form.get("next")) or url_for("jobs"))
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
