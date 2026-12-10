import json

import pytest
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


def test_runs_of_dead_sites_are_recorded_when_the_connection_works(conn, monkeypatch):
    for n in range(25):
        add_restaurant(conn, n, website=f"https://site{n}.co.uk")

    def crawl(site, *a, **k):   # site0–21 lapsed, the last three are up
        n = int(site.split("site")[1].split(".")[0])
        return result(f"info@site{n}.co.uk") if n >= 22 else result(status="site unreachable (ConnectionError)")
    monkeypatch.setattr(website, "crawl", crawl)
    monkeypatch.setattr(website, "network_ok", lambda: "https://www.google.com/")
    assert website.run(conn, workers=1) == {"checked": 25, "with_email": 3}
    assert conn.execute("SELECT COUNT(*) FROM website_attempts WHERE status LIKE 'site unreachable%'"
                        ).fetchone()[0] == 22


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


def test_pathological_pages_are_fast():
    """Huge runs of spaces or letters used to make the regexes quadratic: hours on one
    1.5 MB page, with every crawler thread and Stop frozen behind it."""
    import time
    for page in ("<p>" + " " * 1_500_000 + "[at]</p>", "a" * 1_500_000 + "@", "\n" * 1_500_000 + "(dot)"):
        start = time.monotonic()
        website.emails_in(page)
        assert time.monotonic() - start < 2


def test_a_trickling_page_is_cut_off_at_the_deadline(monkeypatch):
    class Slow:
        url, encoding, headers = "https://slow.co.uk/", "utf-8", {"Content-Type": "text/html"}

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            while True:                                  # never ends on its own
                clock[0] += 5
                yield b"<p>info@slow.co.uk</p>"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    clock = [0.0]
    monkeypatch.setattr(website.time, "monotonic", lambda: clock[0])
    session = type("S", (), {"get": lambda self, *a, **k: Slow()})()
    url, page = website.fetch("https://slow.co.uk/", session)
    assert "info@slow.co.uk" in page and clock[0] <= website.PAGE_DEADLINE + 5


def test_stop_ends_crawls_in_progress_promptly(conn, monkeypatch):
    import threading
    import time
    for n in range(6):
        add_restaurant(conn, n, website=f"https://site{n}.co.uk/")
    started = threading.Event()

    def slow_fetch(url, session):                       # a site that takes ages, page after page
        started.set()
        time.sleep(0.2)
        return url, '<a href="/contact">c</a>' * 3
    monkeypatch.setattr(website, "fetch", slow_fetch)
    monkeypatch.setattr(website, "allowed", lambda url, session: True)
    monkeypatch.setattr(website, "SITE_DEADLINE", 3600)

    real_as_completed = website.as_completed

    def as_completed(futures):                          # Ctrl+C / Stop arrives mid-crawl
        started.wait(5)
        raise KeyboardInterrupt
        yield from real_as_completed(futures)
    monkeypatch.setattr(website, "as_completed", as_completed)
    t = time.monotonic()
    assert website.run(conn, workers=3, extra_pages=50, delay=0)["checked"] == 0
    assert time.monotonic() - t < 2                     # not 50 pages × 0.2 s per site
    assert conn.execute("SELECT COUNT(*) FROM website_attempts").fetchone()[0] == 0   # crawled again next run


CF7_ASSETS = ('<link rel="stylesheet" href="/wp-content/plugins/contact-form-7/includes/css/styles.css">'
              '<script>var wpcf7 = {"api":{"root":"/wp-json/"}};</script>')
WEEBLY_BOOKING = ('<form action="//www.weebly.com/weebly/apps/formSubmit.php" method="POST"><div class="wsite-form-container">'
                  '<label for="n">Name</label><input id="n" name="_u1"><label for="e">Email</label><input id="e" type="email">'
                  '<label for="d">Date</label><input id="d"><label for="t">Time</label><input id="t">'
                  '<label for="g">Number of guests</label><input id="g"><textarea name="_u5"></textarea></div></form>')


@pytest.mark.parametrize("page,kind", [
    ('<form action="/send" class="contact"><input name="email"><textarea name="message"></textarea></form>', "contact"),
    ('<div class="wpcf7"><form class="wpcf7-form"><input type="email" name="your-email">'
     '<textarea name="your-message"></textarea></form></div>', "contact"),
    ('<form id="contact_form" action="/contact#contact_form"><input type="email" name="contact[email]">'
     '<textarea name="contact[body]"></textarea></form>', "contact"),                       # Shopify
    ('<form><input type="email" name="email"><input name="message" placeholder="Your message"></form>', "contact"),
    ('<form class="booking-enquiry"><input type="email" name="email"><textarea></textarea></form>', "contact"),
    ('<form><input type="email" name="email"><label for="d">Date of your event</label><input id="d" type="date">'
     '<textarea name="details"></textarea></form>', "contact"),                             # catering enquiry: one date
    ('<div class="sqs-block form-block sqs-block-form"></div>', "contact"),                  # drawn by JavaScript
    ('<div class="nf-form-cont"></div>', "contact"),
    ('<iframe src="https://docs.google.com/forms/d/e/x/viewform"></iframe>', "contact"),
    # Spot check, Dec 2026: cookie banner + Contact Form 7's assets on every page (smokingriddle.co.uk).
    ('<form id="cookie-law-info-bar"><input type="checkbox" id="wt-cli-checkbox-necessary">'
     '<input type="checkbox" id="wt-cli-checkbox-analytics"></form>' + CF7_ASSETS, ""),
    # TripAdvisor review widget (tandoorinightruncorn.com) and a Weebly booking form.
    ('<form action="https://www.tripadvisor.co.uk/UserReviewEdit"><input type="email"><textarea></textarea></form>', ""),
    (WEEBLY_BOOKING, "booking"),
    ('<form class="booking-form"><input type="email"><textarea name="requests"></textarea></form>', "booking"),
    ('<form role="search"><input name="q"></form>', ""),
    ('<form class="newsletter"><input type="email"></form>', ""),
    ('<form><textarea name="message"></textarea></form>', ""),                                 # no email field
    ('<form id="commentform" action="/wp-comments-post.php"><input type="email" name="email">'
     '<textarea name="comment"></textarea></form>', ""),
    ("<p>Call us on 0113 000 0000</p>", ""),
])
def test_contact_forms_are_told_from_other_forms(page, kind):
    assert website.form_kind(page) == kind


@pytest.mark.parametrize("page,captcha", [
    ('<div class="g-recaptcha" data-sitekey="x"></div><script src="https://www.google.com/recaptcha/api.js"></script>',
     "visible"),
    ('<script src="https://www.google.com/recaptcha/api.js?render=6Lc_x"></script>', "invisible"),    # v3
    ('<script>var wpcf7_recaptcha = {"sitekey":"6Lc_x","actions":{}};</script>', "invisible"),      # CF7 + v3
    ('<div class="h-captcha" data-sitekey="x"></div>', "visible"),
    ('<textarea name="contact[body]"></textarea>', "visible"),       # Shopify adds hCaptcha when it's sent
    ('<form><textarea></textarea></form>', ""),
])
def test_captcha_kinds(page, captcha):
    assert website.captcha_on(page) == captcha


def test_crawl_records_the_contact_form_page(monkeypatch):
    website._stop.clear()      # an earlier run() leaves it set
    pages = {"/": '<a href="/contact">Contact</a><form role="search"><input name="q"></form>',
             "/contact": '<form method="post"><input name="email"><textarea name="msg"></textarea></form>'}
    fetch, allowed = fake_site(pages)
    monkeypatch.setattr(website, "fetch", fetch)
    monkeypatch.setattr(website, "allowed", allowed)
    r = website.crawl("https://venue.co.uk/", delay=0)
    assert r["status"] == website.STATUS_NONE and r["findings"]["contact_form"] == "https://venue.co.uk/contact"
    fetch, allowed = fake_site({"/": "Email info@venue.co.uk"})
    monkeypatch.setattr(website, "fetch", fetch)
    assert website.crawl("https://venue.co.uk/", delay=0)["findings"]["contact_form"] == ""


def test_contact_form_is_stored_on_every_lead_and_older_crawls_can_be_checked(conn, monkeypatch):
    a = add_restaurant(conn, 1, website="https://venue.co.uk", email="info@venue.co.uk")
    b = add_restaurant(conn, 2, website="https://venue.co.uk/")
    c = add_restaurant(conn, 3, website="https://other.co.uk")
    add_restaurant(conn, 4, website="https://tier-c.co.uk")
    conn.execute("UPDATE restaurants SET fit_tier = CASE id WHEN 4 THEN 'C' ELSE 'A' END")
    with db.transaction(conn):
        website.apply_result(conn, "https://other.co.uk", result(status="no email on site"))  # before forms
    # Sites not yet checked for a form are crawled again, with or without an email.
    assert [t["site"] for t in website.select_targets(conn, check_forms=True)] == ["https://venue.co.uk",
                                                                                    "https://other.co.uk"]
    found = dict(result("info@venue.co.uk"), findings={"allergen": "none", "contact_form": "https://venue.co.uk/contact"})
    with db.transaction(conn):
        website.apply_result(conn, "https://venue.co.uk", found)
        website.apply_result(conn, "https://other.co.uk",
                             dict(result(status="no email on site"), findings={"contact_form": ""}))
    assert [db.get_restaurant(conn, pk)["contact_form"] for pk in (a, b, c)] == [
        "https://venue.co.uk/contact", "https://venue.co.uk/contact", ""]
    assert website.select_targets(conn, check_forms=True) == []


def test_forms_off_the_business_site_and_booking_forms_are_not_contact_forms(monkeypatch):
    """House of Ming's website led to its hotel's own contact form (stjamescourthotel.co.uk)."""
    website._stop.clear()
    contact = '<form><input type="email" name="email"><textarea name="message"></textarea></form>'

    def fetch(url, session):
        if "houseofming" in url:                  # the listed site redirects to the hotel group
            return "https://www.stjamescourthotel.co.uk/", '<a href="/contact-us">Contact</a>'
        if url.endswith("/contact-us"):
            return url, contact
        if url.rstrip("/").endswith("tandoori.co.uk"):
            return url, '<a href="/book">Book</a>'
        return url, WEEBLY_BOOKING
    monkeypatch.setattr(website, "fetch", fetch)
    monkeypatch.setattr(website, "allowed", lambda url, session: True)
    hotel = website.crawl("https://houseofming.co.uk/", delay=0)["findings"]
    assert hotel["contact_form"] == "" and hotel["booking_form"] == ""
    tandoori = website.crawl("https://tandoori.co.uk/", delay=0)["findings"]
    assert tandoori["contact_form"] == "" and tandoori["booking_form"] == "https://tandoori.co.uk/book"
    assert website.same_site("https://shop.venue.co.uk/contact", "https://www.venue.co.uk")
