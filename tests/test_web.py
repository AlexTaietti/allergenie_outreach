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
    "/restaurants?state=disqualified&reason=accommodation", "/restaurants?flag=PECR", "/restaurants/1", "/restaurants/3",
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
