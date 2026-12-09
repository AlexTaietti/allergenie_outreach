import pytest

from outreach import db
from outreach.scrapers import facebook
from tests.conftest import add_restaurant
from outreach.scrapers.facebook import classify_page, extract_email


def test_page_states_in_priority_order():
    assert classify_page("Log in to view this 18+ content", "") == "age_gated"
    assert classify_page("This page isn't available at the moment", "") == "unavailable"
    assert classify_page("This content isn't available right now", "") == "deleted"
    assert classify_page("Page not found", "") == "deleted"
    assert classify_page("Contact and basic info  hello@venue.co.uk", "") == "about"
    assert classify_page("Log in to Facebook", "") == "login_wall"
    assert classify_page("loading…", "") is None


def test_extract_email_skips_facebook_addresses():
    assert extract_email("security@facebookmail.com fb@fb.com hello@venue.co.uk") == "hello@venue.co.uk"


# ── Activity (latest post date) ──────────────────────────────────────────────

def test_latest_post_date_reads_only_whole_line_timestamps():
    from datetime import date
    today = date(2026, 12, 9)
    timeline = "\n".join([
        "Little Thai", "Open now", "Mon 9:00 – 17:00", "Pinned post", "12 January 2024 at 10:30",
        "Our new menu is out on 20 December!", "3d", "·", "Come and try it", "20 December",  # upcoming event
        "3d printing workshop"])
    assert facebook.latest_post_date(timeline, today) == date(2026, 12, 6)
    assert facebook.latest_post_date("Yesterday at 18:05", today) == date(2026, 12, 8)
    assert facebook.latest_post_date("March 5, 2024\n2 w", today) == date(2026, 11, 25)
    assert facebook.latest_post_date("20 December", today) == date(2025, 12, 20)   # last year's
    assert facebook.latest_post_date("No posts available\nOpen now", today) is None


def test_fetch_activity_statuses(monkeypatch):
    browser = facebook.Browser()

    def page(text, final=True, html=""):
        monkeypatch.setattr(browser, "_poll", lambda tab, url, judge, timeout, fb_id: judge(
            " ".join(text.split("\n")), text, html, final))
        return browser.fetch_activity("tab", "123")

    assert page("Little Thai\n2 w")[1] == "found"
    assert page("Little Thai\nOpen now") == ("", "no_date")
    assert page("Log in to view this 18+ content") == ("", "age_gated")
    assert page("Little Thai\nOpen now", final=False) is None      # still loading: keep reading
    with pytest.raises(facebook.LoginWallError):
        page("Log in to Facebook")


def test_activity_targets_and_recording(conn, cfg):
    from tests.conftest import qualify_all
    best = add_restaurant(conn, 1, category="Thai Restaurant", email="info@thai.co.uk",
                          description="Family-run, gluten free, street food")
    dated = add_restaurant(conn, 2, category="Thai Restaurant", email="info@thai2.co.uk",
                           description="Family-run, gluten free, street food")
    with db.transaction(conn):   # already has a post date
        conn.execute("UPDATE restaurants SET last_post = '2026-11-01' WHERE id = ?", (dated,))
    add_restaurant(conn, 3, category="Thai Restaurant", description="Family-run, gluten free, street food")  # no email
    low = add_restaurant(conn, 4, category="Shop", email="info@shop.co.uk")                                # tier C
    qualify_all(conn, cfg)
    assert [r["id"] for r in facebook.select_activity_targets(conn)] == [best]
    from datetime import date, timedelta
    recent = (date.today() - timedelta(days=8)).isoformat()
    fb_id = db.get_restaurant(conn, best)["restaurant_id"]
    with db.transaction(conn):
        assert db.record_fb_activity(conn, fb_id, recent, "found") == 1
    assert db.get_restaurant(conn, best)["last_post"] == recent
    assert facebook.select_activity_targets(conn) == []                                   # checked: not again
    with db.transaction(conn):   # an older date never overwrites a newer one
        db.record_fb_activity(conn, fb_id, "2025-01-01", "found")
    assert db.get_restaurant(conn, best)["last_post"] == recent
    assert db.get_restaurant(conn, low)["last_post"] == ""
    qualify_all(conn, cfg)
    assert "+2 Facebook: recent" in db.get_restaurant(conn, best)["fit_reasons"]
