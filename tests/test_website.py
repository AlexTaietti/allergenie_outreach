import json

import requests

from outreach import db
from outreach.scrapers import website
from tests.conftest import add_restaurant


def test_emails_in_every_spelling():
    key = 0x42
    cf = f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in "hi@venue.co.uk")
    page = (f'<a href="mailto:Bookings@Venue.co.uk?subject=x">book</a> <span data-cfemail="{cf}"></span> '
            "events [at] venue [dot] co [dot] uk · chef (at) venue.co.uk · info&#64;venue.co.uk "
            "noreply@venue.co.uk logo@2x.png 1a2b@sentry.io privacy@venue.co.uk owner1972@gmail.com")
    assert website.emails_in(page) == {"bookings@venue.co.uk", "hi@venue.co.uk", "events@venue.co.uk",
                                       "chef@venue.co.uk", "info@venue.co.uk", "owner1972@gmail.com"}


def test_contact_links_same_host_contact_first_max_three():
    page = ('<a href="/about-us">a</a><a href="/menu">m</a><a href="/book-a-table">b</a>'
            '<a href="https://www.venue.co.uk/contact">c</a><a href="https://other.com/contact">x</a>'
            '<a href="/events">e</a><a href="/privacy">p</a>')
    assert website.contact_links(page, "https://venue.co.uk/") == [
        "https://www.venue.co.uk/contact", "https://venue.co.uk/events", "https://venue.co.uk/privacy"]


def test_best_email_prefers_own_domain_then_role():
    found = {"zed@gmail.com", "chef@venue.co.uk", "info@venue.co.uk", "hello@agency.com"}
    assert website.best_email(found, "https://www.venue.co.uk") == "info@venue.co.uk"
    assert website.best_email({"zed@gmail.com", "hello@agency.com"}, "https://venue.co.uk") == "hello@agency.com"
    assert website.best_email({"mario.rossi@gmail.com"}, "https://venue.co.uk") == "mario.rossi@gmail.com"


def test_findings():
    pdf = website.findings_for(['<a href="/files/Allergen-Menu-2025.pdf">Allergens</a> Our other sites: Leeds'])
    assert pdf["allergen"] == "data" and pdf["multi_site"]
    staff = website.findings_for(["<p>Please inform a member of staff of any allergies before ordering.</p>"])
    assert staff["allergen"] == "ask_staff"
    none = website.findings_for(["<p>Fresh pasta. Catering and private hire available. Sunday buffet!</p>"],
                                ("filter by allergen",))
    assert none["allergen"] == "none" and none["events"] and none["buffet"] and not none["competitor"]
    comp = website.findings_for(["<p>Filter by allergen on our menu</p>"], ("filter by allergen",))
    assert comp["competitor"] == "filter by allergen"
    shop = website.findings_for(["<button>Add to basket</button> Coffee beans 250g"])
    assert shop["retail_only"]
    kitchen = website.findings_for(["<p>Our kitchen is run by Smoke & Salt.</p>"])
    assert kitchen["third_party_kitchen"]


def fake_site(pages, robots_ok=True, https_fails=False):
    def fetch(url, session):
        if https_fails and url.startswith("https://"):
            raise requests.ConnectionError("no https")
        path = "/" + url.split("/", 3)[3] if url.count("/") >= 3 else "/"
        if path not in pages:
            raise requests.HTTPError("404")
        return url, pages[path]
    return fetch, (lambda url, session: robots_ok)


def test_crawl_visits_contact_pages_and_falls_back_to_http(monkeypatch):
    pages = {"/": '<a href="/contact">Contact</a><a href="/menu">Menu</a>', "/contact": "Email us: info@venue.co.uk"}
    fetch, allowed = fake_site(pages, https_fails=True)
    monkeypatch.setattr(website, "fetch", fetch)
    monkeypatch.setattr(website, "allowed", allowed)
    r = website.crawl("https://venue.co.uk/", delay=0)
    assert r["status"] == "found" and r["best"] == "info@venue.co.uk"
    assert r["found_on"] == "http://venue.co.uk/contact" and r["findings"]["allergen"] == "none"


def test_crawl_statuses(monkeypatch):
    fetch, allowed = fake_site({"/": "nothing here"}, robots_ok=False)
    monkeypatch.setattr(website, "fetch", fetch)
    monkeypatch.setattr(website, "allowed", allowed)
    assert website.crawl("https://venue.co.uk", delay=0)["status"] == website.STATUS_ROBOTS
    fetch, allowed = fake_site({"/": "nothing here"})
    monkeypatch.setattr(website, "fetch", fetch)
    monkeypatch.setattr(website, "allowed", allowed)
    assert website.crawl("https://venue.co.uk", delay=0)["status"] == website.STATUS_NONE

    def down(url, session):
        raise requests.ConnectionError("dns")
    monkeypatch.setattr(website, "fetch", down)
    assert website.crawl("https://venue.co.uk", delay=0)["status"].startswith(website.STATUS_UNREACHABLE)


def result(best="", status="found", emails=None):
    return {"best": best, "found_on": "", "emails": emails or ([best] if best else []), "phones": [],
            "status": status, "findings": {"allergen": "none"}}


def test_run_crawls_shared_sites_once_skips_platforms_and_fills_rows(conn, monkeypatch):
    a = add_restaurant(conn, 1, website="https://chain.co.uk/")
    b = add_restaurant(conn, 2, website="http://chain.co.uk,")
    c = add_restaurant(conn, 3, website="https://www.facebook.com/chainpage")
    calls = []
    monkeypatch.setattr(website, "crawl", lambda site, *a, **k: calls.append(site) or result("info@chain.co.uk"))
    assert website.run(conn, workers=2) == {"checked": 1, "with_email": 1}
    assert calls == ["https://chain.co.uk/"]
    for pk in (a, b):
        row = db.get_restaurant(conn, pk)
        assert (row["email"], row["email_source"]) == ("info@chain.co.uk", "website")
    assert db.get_restaurant(conn, c)["email"] == ""
    attempt = conn.execute("SELECT * FROM website_attempts").fetchone()
    assert attempt["status"] == "found" and json.loads(attempt["findings"]) == {"allergen": "none"}
    assert website.select_targets(conn) == []


def test_network_outage_does_not_write_off_sites(conn, monkeypatch):
    for n in range(15):
        add_restaurant(conn, n, website=f"https://site{n}.co.uk")
    monkeypatch.setattr(website, "crawl", lambda *a, **k: result(status="site unreachable (ConnectionError)"))
    website.run(conn, workers=1)
    assert conn.execute("SELECT COUNT(*) FROM website_attempts").fetchone()[0] == 0


def test_isolated_dead_sites_are_recorded(conn, monkeypatch):
    for n in range(3):
        add_restaurant(conn, n, website=f"https://site{n}.co.uk")

    def flaky(site, *a, **k):
        return result("info@site1.co.uk") if "site1" in site else result(status="site unreachable (Timeout)")
    monkeypatch.setattr(website, "crawl", flaky)
    assert website.run(conn, workers=1) == {"checked": 3, "with_email": 1}
    assert conn.execute("SELECT COUNT(*) FROM website_attempts").fetchone()[0] == 3


def test_test_mode_writes_nothing(conn, monkeypatch):
    pk = add_restaurant(conn, 1, website="https://venue.co.uk")
    monkeypatch.setattr(website, "crawl", lambda *a, **k: result("hi@venue.co.uk"))
    website.run(conn, test=True, workers=1)
    assert db.get_restaurant(conn, pk)["email"] == ""
    assert conn.execute("SELECT COUNT(*) FROM website_attempts").fetchone()[0] == 0
