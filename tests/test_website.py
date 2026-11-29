import json

from outreach import db
from outreach.scrapers import website
from tests.conftest import add_restaurant


def test_extract_emails_decodes_cloudflare_and_entities():
    key = 0x42
    encoded = f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in "hi@venue.com")
    html = f'<a data-cfemail="{encoded}">[email protected]</a> book&#64;venue.com x@sentry.io a@2x.png'
    assert website.extract_emails(html) == {"hi@venue.com", "book@venue.com"}


def test_extract_phones():
    html = '<a href="tel:+44 20 7946 0018">call</a> or 0161 496 0000'
    assert website.extract_phones(html) == {"02079460018", "01614960000"}


def test_filter_emails_prefers_hello_then_info_then_relevant():
    assert website.filter_emails({"only@other.com"}, "https://venue.com") == {"only@other.com"}
    assert website.filter_emails({"hello@venue.com", "info@venue.com"}, "https://venue.com") == {"hello@venue.com"}
    assert website.filter_emails({"info@venue.com", "x@venue.com"}, "https://venue.com") == {"info@venue.com"}
    assert website.filter_emails({"bookings@venue.com", "privacy@linktr.ee", "chef@gmail.com"},
                                 "https://www.venue.com") == {"bookings@venue.com", "chef@gmail.com"}


def test_domain_strip_does_not_eat_letters():
    # the old code used lstrip("www."), which turned "web.com" into "eb.com"
    assert website._domain("www.web.com") == "web.com"
    assert website._domain("web.com") == "web.com"


def test_same_domain_links_prioritise_contact():
    html = ('<a href="/menu">m</a><a href="/contact-us">c</a><a href="https://other.com/x">o</a>'
            '<a href="/logo.png">i</a><a href="mailto:a@b.c">e</a><a href="https://www.venue.com/about#team">a</a>')
    links = website.get_same_domain_links(html, "https://www.venue.com/")
    assert links == ["https://www.venue.com/contact-us", "https://www.venue.com/about", "https://www.venue.com/menu"]


def test_run_crawls_each_site_once_and_fills_every_row(conn, monkeypatch):
    a = add_restaurant(conn, 1, website="https://chain.com/")
    b = add_restaurant(conn, 2, website="http://chain.com")
    c = add_restaurant(conn, 3, website="https://done.com")
    with db.transaction(conn):
        db.record_website_attempt(conn, "https://done.com", [], [])
    calls = []

    def fake_crawl(site, max_pages, delay):
        calls.append(site)
        return {"info@chain.com"}, {"02079460018"}

    monkeypatch.setattr(website, "crawl_site", fake_crawl)
    result = website.run(conn, workers=2)
    assert calls == ["https://chain.com/"]
    assert result == {"checked": 1, "with_email": 1}
    for pk in (a, b):
        row = db.get_restaurant(conn, pk)
        assert (row["email"], row["email_source"], row["phone"]) == ("info@chain.com", "website", "02079460018")
    assert db.get_restaurant(conn, c)["email"] == ""
    assert json.loads(conn.execute("SELECT emails FROM website_attempts WHERE url_key='chain.com'").fetchone()[0]) == ["info@chain.com"]
    # second run: nothing to do; --retry-failed revisits only empty attempts
    assert website.select_targets(conn) == []
    assert [r["website"] for r in website.select_targets(conn, retry_failed=True)] == ["https://done.com"]


def test_test_mode_writes_nothing(conn, monkeypatch):
    pk = add_restaurant(conn, 1, website="https://venue.com")
    monkeypatch.setattr(website, "crawl_site", lambda *a: ({"hi@venue.com"}, set()))
    website.run(conn, test=True)
    assert db.get_restaurant(conn, pk)["email"] == ""
    assert conn.execute("SELECT COUNT(*) FROM website_attempts").fetchone()[0] == 0


def test_network_outage_does_not_write_off_sites(conn, monkeypatch):
    for n in range(15):
        add_restaurant(conn, n, website=f"https://site{n}.com")

    def down(site, max_pages, delay):
        r = website.CrawlResult((set(), set()))
        r.reachable = False
        return r

    monkeypatch.setattr(website, "crawl_site", down)
    website.run(conn)
    assert conn.execute("SELECT COUNT(*) FROM website_attempts").fetchone()[0] == 0


def test_isolated_dead_sites_are_recorded(conn, monkeypatch):
    for n in range(3):
        add_restaurant(conn, n, website=f"https://site{n}.com")

    def flaky(site, max_pages, delay):
        r = website.CrawlResult(({"info@site1.com"} if "site1" in site else set(), set()))
        r.reachable = "site1" in site
        return r

    monkeypatch.setattr(website, "crawl_site", flaky)
    assert website.run(conn) == {"checked": 3, "with_email": 1}
    assert conn.execute("SELECT COUNT(*) FROM website_attempts").fetchone()[0] == 3
