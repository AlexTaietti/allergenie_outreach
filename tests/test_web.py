import re
import time

import pytest

from outreach import db
from outreach.jobs import JOB_KINDS, JobError
from outreach.web import create_app
from tests.conftest import add_restaurant


@pytest.fixture
def client(settings, conn):
    add_restaurant(conn, 1, email="hello@venue.com", website="https://venue.com", city="London")
    add_restaurant(conn, 2, email="privacy@linktr.ee", city="London")
    add_restaurant(conn, 3, email="privacy@linktr.ee", city="Leeds")
    add_restaurant(conn, 4, scraped=False, name="Stub Place")
    app = create_app(settings)
    app.config["TESTING"] = True
    return app.test_client()


def csrf(client):
    html = client.get("/").get_data(as_text=True)
    return re.search(r'name="csrf-token" content="([0-9a-f]+)"', html).group(1)


@pytest.mark.parametrize("url", [
    "/", "/restaurants", "/restaurants?stage=all", "/restaurants?q=venue&email=has&sort=name",
    "/restaurants?send=unsent&verification=unverified&dnc=0", "/restaurants/1", "/emails",
    "/emails?shared=1&status=pending", "/emails?status=malformed", "/outreach", "/outreach/preview",
    "/outreach/preview.txt", "/jobs", "/cities.json?q=Lo",
])
def test_pages_render(client, url):
    assert client.get(url).status_code == 200


def test_restaurant_filters(client):
    page = client.get("/restaurants?stage=all").get_data(as_text=True)
    assert "Stub Place" in page and "4 results" in page
    page = client.get("/restaurants?city=leeds").get_data(as_text=True)
    assert "1 result" in page
    csv_body = client.get("/restaurants/export.csv?email=has").get_data(as_text=True)
    assert csv_body.count("\n") == 4 and "hello@venue.com" in csv_body


def test_post_requires_csrf(client):
    assert client.post("/restaurants/1", data={"notes": "x"}).status_code == 400


def test_edit_restaurant(client, conn):
    token = csrf(client)
    r = client.post("/restaurants/1", data={"csrf": token, "email": "New@Venue.com", "notes": "Spoke to owner",
                                            "do_not_contact": "on"})
    assert r.status_code == 302
    row = db.get_restaurant(conn, 1)
    assert (row["email"], row["email_source"], row["notes"], row["do_not_contact"]) == (
        "new@venue.com", "manual", "Spoke to owner", 1)
    r = client.post("/restaurants/1", data={"csrf": token, "email": "not-an-email"}, follow_redirects=True)
    assert "doesn" in r.get_data(as_text=True)
    assert db.get_restaurant(conn, 1)["email"] == "new@venue.com"


def test_junk_email_action(client, conn):
    token = csrf(client)
    r = client.post("/emails/action", data={"csrf": token, "email": "privacy@linktr.ee",
                                            "action": "clear_suppress", "next": "//evil.com"})
    assert r.headers["Location"] == "/emails"
    assert conn.execute("SELECT COUNT(*) FROM restaurants WHERE email = 'privacy@linktr.ee'").fetchone()[0] == 0
    assert conn.execute("SELECT reason FROM suppressions").fetchone()[0] == "junk"


def test_template_save(client, settings):
    token = csrf(client)
    client.post("/outreach/template", data={"csrf": token, "template": "<p>New body</p>\r\n"})
    assert settings.template_html.read_text() == "<p>New body</p>\n"


def test_job_argv_validation():
    form = {"batch": "10", "delay": "1.5", "city": "London", "dry_run": "on", "filter_email": ""}.get
    assert JOB_KINDS["send"].build_argv(form) == [
        "send", "--batch", "10", "--delay", "1.5", "--city", "London", "--dry-run"]
    with pytest.raises(JobError):
        JOB_KINDS["send"].build_argv({"batch": "-1"}.get)
    with pytest.raises(JobError):
        JOB_KINDS["websites"].build_argv({"city": "--retry-failed"}.get)
    with pytest.raises(JobError):
        JOB_KINDS["send-test"].build_argv({}.get)
    assert JOB_KINDS["send-test"].build_argv({"address": "me@x.com"}.get) == ["send-test", "me@x.com"]


def test_run_job_end_to_end(client, conn, smtp_config):
    """Start a dry-run send from the UI; it runs as a real subprocess."""
    token = csrf(client)
    r = client.post("/jobs", data={"csrf": token, "kind": "send", "batch": "5", "dry_run": "on"})
    assert r.status_code == 302
    job_id = int(r.headers["Location"].rsplit("/", 1)[1])
    second = client.post("/jobs", data={"csrf": token, "kind": "send", "dry_run": "on"}, follow_redirects=True)
    deadline = time.time() + 30
    while time.time() < deadline:
        data = client.get(f"/jobs/{job_id}/log").get_json()
        if data["status"] not in ("running", "stopping"):
            break
        time.sleep(0.2)
    assert data["status"] == "succeeded", data
    assert "[DRY RUN]" in data["text"] and "hello@venue.com" in data["text"]
    assert conn.execute("SELECT COUNT(*) FROM email_sends").fetchone()[0] == 0
    # A second send job while the first was running is refused (or ran after it finished).
    assert second.status_code == 200
