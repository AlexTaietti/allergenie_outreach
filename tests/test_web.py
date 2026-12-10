import re
import time

import pytest

from outreach import db, drafts
from outreach.jobs import JOB_KINDS, JobError
from outreach.web import create_app
from tests.conftest import add_restaurant, qualify_all


@pytest.fixture
def client(settings, conn, cfg, monkeypatch):
    monkeypatch.setattr("outreach.appconfig.load", lambda path: cfg)
    add_restaurant(conn, 1, name="Little Thai", category="Thai Restaurant", email="hello@littlethai.co.uk",
                   website="https://littlethai.co.uk", description="Family-run, gluten free options")
    add_restaurant(conn, 2, name="Linktree A", category="Cafe", email="privacy@linktr.ee")
    add_restaurant(conn, 3, name="Rose Cottage", category="Bed and breakfast", email="stay@grandhotel.co.uk")
    add_restaurant(conn, 4, scraped=False, name="Stub Place")
    qualify_all(conn, cfg)
    app = create_app(settings)
    app.config["TESTING"] = True
    return app.test_client()


def csrf(client):
    html = client.get("/").get_data(as_text=True)
    return re.search(r'name="csrf-token" content="([0-9a-f]+)"', html).group(1)


@pytest.mark.parametrize("url", [
    "/", "/restaurants", "/restaurants?stage=all&sort=id", "/restaurants?state=email_found&tier=A",
    "/restaurants?state=disqualified&reason=accommodation", "/restaurants?flag=PECR", "/restaurants?form=has", "/restaurants?form=unchecked", "/restaurants/1", "/restaurants/3",
    "/review", "/review?status=approved&kind=form", "/emails", "/emails?status=unsubscribed", "/jobs",
    "/cities.json?q=Lo", "/restaurants/export.csv?tier=A",
])
def test_pages_render(client, url):
    assert client.get(url).status_code == 200


def test_post_requires_csrf(client):
    assert client.post("/restaurants/1", data={"notes": "x"}).status_code == 400


def test_lead_filters(client):
    assert "4 results" in client.get("/restaurants?stage=all").get_data(as_text=True)
    assert "1 result" in client.get("/restaurants?state=disqualified").get_data(as_text=True)
    assert "Little Thai" in client.get("/restaurants?state=email_found").get_data(as_text=True)


def test_edit_rescores_and_manual_include(client, conn):
    token = csrf(client)
    client.post("/restaurants/1", data={"csrf": token, "business_type": "sole_trader", "contact_name": "Priya"})
    row = db.get_restaurant(conn, 1)
    assert row["business_type"] == "sole_trader" and "PECR: sole trader" in row["flags"]
    client.post("/restaurants/3/manual", data={"csrf": token, "manual_status": "include"})
    state = conn.execute(f"SELECT {db.STATE_SQL} FROM restaurants r WHERE id = 3").fetchone()[0]
    assert state == "email_found"


def test_review_flow(client, conn):
    token = csrf(client)
    r = client.post("/restaurants/1/draft", data={"csrf": token, "kind": "initial"})
    assert r.status_code == 302
    draft = conn.execute("SELECT * FROM drafts").fetchone()
    page = client.get("/review").get_data(as_text=True)
    assert "Allergen info for Little Thai" in page and "Copy brief for Claude" in page
    # an edit that breaks the rules can't be approved
    client.post(f"/review/{draft['id']}", data={"csrf": token, "action": "approve", "subject": draft["subject"],
                                                "body": draft["body"] + "\n\nOnly £4.99!"})
    assert conn.execute("SELECT status FROM drafts").fetchone()[0] == "draft"
    client.post(f"/review/{draft['id']}", data={"csrf": token, "action": "approve", "subject": draft["subject"],
                                                "body": draft["body"]})
    assert conn.execute("SELECT status FROM drafts").fetchone()[0] == "approved"
    client.post(f"/review/{draft['id']}", data={"csrf": token, "action": "unapprove"})
    assert conn.execute("SELECT status FROM drafts").fetchone()[0] == "draft"


def test_outcomes_and_junk(client, conn):
    token = csrf(client)
    client.post("/restaurants/1/outcome", data={"csrf": token, "outcome": "unsubscribed"})
    assert conn.execute("SELECT outcome FROM email_sends WHERE email = 'hello@littlethai.co.uk'").fetchone()[0] == "unsubscribed"
    assert conn.execute("SELECT 1 FROM suppressions WHERE email = 'hello@littlethai.co.uk'").fetchone()
    r = client.post("/emails/action", data={"csrf": token, "email": "stay@grandhotel.co.uk",
                                            "action": "clear_suppress", "next": "//evil.com"})
    assert r.headers["Location"] == "/emails"
    assert db.get_restaurant(conn, 3)["email"] == ""


def test_job_argv_validation():
    form = {"max_sends": "5", "dry_run": "on"}.get
    assert JOB_KINDS["send"].build_argv(form) == ["send", "--max", "5", "--dry-run"]
    assert JOB_KINDS["websites"].build_argv({"include_with_email": "on", "workers": "8"}.get) == [
        "scrape", "websites", "--workers", "8", "--all"]
    assert JOB_KINDS["draft"].build_argv({"limit": "10", "min_tier": "A", "followups": "on"}.get) == [
        "draft", "--limit", "10", "--min-tier", "A", "--followups"]
    with pytest.raises(JobError):
        JOB_KINDS["draft"].build_argv({"min_tier": "Z"}.get)
    with pytest.raises(JobError):
        JOB_KINDS["websites"].build_argv({"city": "--retry-failed"}.get)
    assert JOB_KINDS["send-test"].build_argv({"address": "me@x.com", "draft": "3"}.get) == [
        "send-test", "me@x.com", "--draft", "3"]


def test_run_job_end_to_end(client, conn, cfg):
    """Approve a draft, then run a dry-run send from the UI as a real subprocess."""
    with db.transaction(conn):
        did = drafts.save(conn, dict(db.get_restaurant(conn, 1)), drafts.compose(dict(db.get_restaurant(conn, 1)), cfg), cfg)
        assert drafts.approve(conn, did, cfg) == []
    token = csrf(client)
    r = client.post("/jobs", data={"csrf": token, "kind": "send", "dry_run": "on", "ignore_hours": "on"})
    job_id = int(r.headers["Location"].rsplit("/", 1)[1])
    deadline = time.time() + 30
    while time.time() < deadline:
        data = client.get(f"/jobs/{job_id}/log").get_json()
        if data["status"] not in ("running", "stopping"):
            break
        time.sleep(0.2)
    assert data["status"] == "succeeded", data
    log = client.get(f"/jobs/{job_id}/log").get_json()["text"]
    assert "[DRY RUN] would send" in log and "hello@littlethai.co.uk" in log
    assert conn.execute("SELECT status FROM drafts").fetchone()[0] == "approved"


def test_change_address_from_the_review_queue(client, conn, cfg):
    token = csrf(client)
    client.post("/restaurants/1/draft", data={"csrf": token, "kind": "initial"})
    d = conn.execute("SELECT * FROM drafts").fetchone()
    assert 'name="email"' in client.get("/review").get_data(as_text=True)
    # not an address: nothing changes
    r = client.post(f"/review/{d['id']}", data={"csrf": token, "action": "save", "email": "nonsense",
                                                "subject": d["subject"], "body": d["body"]}, follow_redirects=True)
    assert "isn" in r.get_data(as_text=True) and conn.execute("SELECT email FROM drafts").fetchone()[0] == d["email"]
    # a real address: draft + lead updated, marked manual, approved in one go
    r = client.post(f"/review/{d['id']}", data={"csrf": token, "action": "approve", "email": " Owner@LittleThai.co.uk ",
                                                "subject": d["subject"], "body": d["body"]}, follow_redirects=True)
    assert "Address changed to owner@littlethai.co.uk" in r.get_data(as_text=True)
    row = conn.execute("SELECT * FROM drafts WHERE id = ?", (d["id"],)).fetchone()
    assert (row["email"], row["status"]) == ("owner@littlethai.co.uk", "approved")
    lead = db.get_restaurant(conn, 1)
    assert (lead["email"], lead["email_source"]) == ("owner@littlethai.co.uk", "manual")


def test_change_address_warns_about_problems(client, conn):
    token = csrf(client)
    client.post("/restaurants/1/draft", data={"csrf": token, "kind": "initial"})
    d = conn.execute("SELECT * FROM drafts").fetchone()
    with db.transaction(conn):
        db.suppress(conn, "jobs@littlethai.co.uk", "test")
    page = client.post(f"/review/{d['id']}", data={"csrf": token, "action": "save", "email": "jobs@littlethai.co.uk",
                                                   "subject": d["subject"], "body": d["body"]},
                       follow_redirects=True).get_data(as_text=True)
    assert "is suppressed" in page and "jobs@ is not a business contact" in page


def test_lead_page_email_change_repoints_unsent_drafts(client, conn, cfg):
    token = csrf(client)
    client.post("/restaurants/1/draft", data={"csrf": token, "kind": "initial"})
    did = conn.execute("SELECT id FROM drafts").fetchone()[0]
    with db.transaction(conn):
        assert drafts.approve(conn, did, cfg) == []
        conn.execute("UPDATE drafts SET status = 'blocked', error = 'address is suppressed' WHERE id = ?", (did,))
    r = client.post("/restaurants/1", data={"csrf": token, "email": "new@littlethai.co.uk"}, follow_redirects=True)
    assert "Unsent drafts now go to the new address" in r.get_data(as_text=True)
    row = conn.execute("SELECT * FROM drafts WHERE id = ?", (did,)).fetchone()
    assert (row["email"], row["status"], row["error"]) == ("new@littlethai.co.uk", "draft", "")


def test_clear_imported_sends_button(client, conn):
    with db.transaction(conn):
        conn.execute("INSERT INTO email_sends (email, status, attempts, updated_at) VALUES ('old@x.co.uk', 'sent', 1, '')")
    page = client.get("/").get_data(as_text=True)
    assert "Clear imported records" in page
    r = client.post("/sends/clear-imported", data={"csrf": csrf(client)}, follow_redirects=True)
    assert "Cleared 1 imported" in r.get_data(as_text=True)
    assert conn.execute("SELECT COUNT(*) FROM email_sends").fetchone()[0] == 0
    assert "Clear imported records" not in client.get("/").get_data(as_text=True)


def test_every_job_kind_has_a_form_on_the_jobs_page(settings):
    from outreach.jobs import JOB_KINDS
    page = create_app(settings).test_client().get("/jobs").get_data(as_text=True)
    on_review_page = {"send", "send-test", "fill-form"}   # started from the review queue
    missing = [key for key in JOB_KINDS if key not in on_review_page and f'id="{key}"' not in page]
    assert missing == []


def test_jobs_page_tabs(conn, settings):
    import os

    with db.transaction(conn):
        for n in range(60):
            conn.execute("INSERT INTO jobs (kind, argv, status, log_path, started_at) VALUES (?, ?, ?, '', ?)",
                         ("qualify" if n % 2 else "inbox", '["qualify"]' if n % 2 else '["inbox"]',
                          "running" if n == 59 else "succeeded", f"2026-12-0{1 + n % 9} 10:00:00"))
        conn.execute("UPDATE jobs SET pid = ? WHERE status = 'running'", (os.getpid(),))   # a live process
    client = create_app(settings).test_client()
    run = client.get("/jobs").get_data(as_text=True)
    assert "Running now" in run and run.count('href="/jobs/') == 1         # only the running job, not all 60
    assert 'id="companies-house"' in run
    history = client.get("/jobs?tab=history").get_data(as_text=True)
    assert "60 results" in history and "Page 1 of 2" in history
    only = client.get("/jobs?tab=history&kind=inbox&status=succeeded").get_data(as_text=True)
    assert "30 results" in only and "outreach qualify" not in only


def test_contact_form_shows_on_lead_and_filter(client, conn):
    conn.execute("UPDATE restaurants SET contact_form = 'https://littlethai.co.uk/contact' WHERE id = 1")
    conn.execute("UPDATE restaurants SET contact_form = '', website = 'https://grandhotel.co.uk' WHERE id = 3")
    conn.commit()
    assert 'href="https://littlethai.co.uk/contact"' in client.get("/restaurants/1").get_data(as_text=True)
    assert "none found" in client.get("/restaurants/3").get_data(as_text=True)
    listed = client.get("/restaurants?form=has&stage=all").get_data(as_text=True)
    assert "Little Thai" in listed and "Rose Cottage" not in listed


def test_form_messages_have_a_fill_in_button(client, conn, cfg):
    from outreach import drafts
    with db.transaction(conn):
        conn.execute("UPDATE restaurants SET contact_form = 'https://littlethai.co.uk/contact' WHERE id = 1")
        lead = dict(db.get_restaurant(conn, 1))
        did = drafts.save(conn, lead, drafts.compose_form(lead, cfg), cfg, kind="form", email="")
    page = client.get("/review?kind=form").get_data(as_text=True)
    assert f'form="fill-{did}"' in page and f'id="fill-{did}"' in page and 'value="fill-form"' in page
    assert "open their contact form" in page
