"""Call list for good leads with a phone and no email."""

from datetime import date

from outreach import calls, db
from outreach.web import create_app
from tests.conftest import add_restaurant, qualify_all
from tests.test_web import csrf


def leads(conn, cfg):
    best = add_restaurant(conn, 1, name="Spice Hut", category="Indian Restaurant", phone="020 7946 0001",
                          description="Family-run curry house, gluten free options, catering and events")
    other = add_restaurant(conn, 2, name="Little Thai", category="Thai Restaurant", phone="020 7946 0002")
    add_restaurant(conn, 3, name="Has Email", category="Thai Restaurant", phone="020 7946 0003", email="a@b.co.uk")
    add_restaurant(conn, 4, name="No Phone", category="Thai Restaurant")
    add_restaurant(conn, 5, name="Spice Hut", category="Indian Restaurant", phone="020 7946 0001",
                   address="Second listing")                                    # same business, same phone
    qualify_all(conn, cfg)
    with db.transaction(conn):
        conn.execute("UPDATE restaurants SET fit_tier = 'A' WHERE id IN (?, ?)", (best, other))
    return best, other


def test_call_list_and_outcomes(conn, cfg):
    best, other = leads(conn, cfg)
    today = date(2026, 12, 9)
    assert [r["id"] for r in calls.call_list(conn, today=today)] in ([best, other], [other, best])
    with db.transaction(conn):
        calls.record_call(conn, best, "no_answer")
    assert [r["id"] for r in calls.call_list(conn, today=date.today())] == [other]      # tried today
    assert best in [r["id"] for r in calls.call_list(conn, today=date(2099, 1, 1))]      # back tomorrow
    with db.transaction(conn):
        calls.record_call(conn, other, "call_back", callback_at="2099-01-01", note="ask for Mo")
    assert other not in [r["id"] for r in calls.call_list(conn)]
    assert calls.call_list(conn, today=date(2099, 1, 1))[0]["id"] == other               # due: first
    with db.transaction(conn):
        msg = calls.record_call(conn, other, "email", email=" Mo@LittleThai.co.uk ")
    assert "mo@littlethai.co.uk" in msg and db.get_restaurant(conn, other)["email"] == "mo@littlethai.co.uk"
    assert db.get_restaurant(conn, other)["email_source"] == "manual"
    with db.transaction(conn):
        calls.record_call(conn, best, "not_interested")
    lead = db.get_restaurant(conn, best)
    assert (lead["deal_stage"], lead["do_not_contact"]) == ("lost", 1)
    assert calls.call_list(conn, today=date(2099, 1, 1)) == []
    for bad in ({"outcome": "email", "email": "nope"}, {"outcome": "call_back"}, {"outcome": "shrug"}):
        try:
            calls.record_call(conn, best, bad.pop("outcome"), **bad)
            raise AssertionError("accepted")
        except ValueError:
            pass


def test_calls_page(conn, cfg, settings, monkeypatch):
    monkeypatch.setattr("outreach.appconfig.load", lambda path: cfg)
    best, other = leads(conn, cfg)
    client = create_app(settings).test_client()
    page = client.get("/calls").get_data(as_text=True)
    assert "Spice Hut" in page and "Little Thai" in page and "Has Email" not in page and "TPS" in page
    assert 'href="tel:02079460001"' in page
    csv = client.get("/calls.csv").get_data(as_text=True)
    assert "Spice Hut" in csv and "020 7946 0002" in csv
    client.post(f"/calls/{other}", data={"csrf": csrf(client), "outcome": "interested", "note": "Owner keen"})
    lead = db.get_restaurant(conn, other)
    assert (lead["deal_stage"], lead["next_action"]) == ("interested", "Owner keen")
    assert "Little Thai" not in client.get("/calls").get_data(as_text=True)
    lead_page = client.get(f"/restaurants/{other}").get_data(as_text=True)
    assert "Calls" in lead_page and "Interested" in lead_page
