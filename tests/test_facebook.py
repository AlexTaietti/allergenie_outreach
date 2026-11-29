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
