from outreach import db
from tests.conftest import add_restaurant


def test_schema_is_created_once(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    db.init_schema(conn)  # idempotent
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_website_key():
    assert db.website_key("HTTPS://www.Example.com/") == "www.example.com"
    assert db.website_key("http://a.com/menu/") == "a.com/menu"
    assert db.website_key("a.com") == "a.com"


def test_plausible_email():
    assert db.plausible_email("Info@Venue.co.uk")
    assert db.plausible_email("djfunk80.com@gmail.com")
    for junk in ["vendor.@sparkware.10e12c47.js", "logo@2x.png", "abc@sentry.io", "privacy@linktr.ee",
                 "a..b@c.com", "no-at-sign", "x@localhost"]:
        assert not db.plausible_email(junk), junk


def test_detail_rescrape_keeps_existing_email(conn):
    pk = add_restaurant(conn, 1, email="hello@venue.com")
    with db.transaction(conn):
        db.save_detail(conn, {"foodyas_url": db.get_restaurant(conn, pk)["foodyas_url"],
                              "name": "Renamed", "email": "other@venue.com"})
    row = db.get_restaurant(conn, pk)
    assert row["name"] == "Renamed"
    assert row["email"] == "hello@venue.com"
    assert row["email_source"] == "website"


def test_add_listings_never_overwrites(conn):
    pk = add_restaurant(conn, 1, phone="0123")
    url = db.get_restaurant(conn, pk)["foodyas_url"]
    with db.transaction(conn):
        added = db.add_listings(conn, [{"foodyas_url": url, "name": "Stub"},
                                       {"foodyas_url": url + "x", "name": "New"}])
    assert added == 1
    assert db.get_restaurant(conn, pk)["name"] == "Restaurant 1"


def test_update_restaurant_marks_manual_email_and_ignores_unknown_fields(conn):
    pk = add_restaurant(conn, 1, email="a@venue.com")
    with db.transaction(conn):
        db.update_restaurant(conn, pk, {"email": " B@Venue.com ", "notes": "called",
                                        "detail_scraped_at": None, "do_not_contact": True})
    row = db.get_restaurant(conn, pk)
    assert row["email"] == "b@venue.com"
    assert row["email_source"] == "manual"
    assert row["notes"] == "called"
    assert row["do_not_contact"] == 1
    assert row["detail_scraped_at"] is not None


def test_clear_email_everywhere_and_send_tracking(conn):
    a = add_restaurant(conn, 1, email="junk@platform.com")
    b = add_restaurant(conn, 2, email="junk@platform.com")
    with db.transaction(conn):
        assert db.clear_email_everywhere(conn, "JUNK@platform.com") == 2
        db.record_send(conn, "x@y.com", False, "boom")
        db.record_send(conn, "x@y.com", True)
    assert db.get_restaurant(conn, a)["email"] == db.get_restaurant(conn, b)["email"] == ""
    row = conn.execute("SELECT * FROM email_sends").fetchone()
    assert (row["status"], row["attempts"]) == ("sent", 2)


def test_migrates_a_version_1_database(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(db.SCHEMA)
    old.execute("PRAGMA user_version=1")
    old.execute("INSERT INTO restaurants (foodyas_url, name, created_at, updated_at) VALUES ('u', 'Old', '', '')")
    old.commit()
    old.close()
    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    row = conn.execute("SELECT name, business_type, flags FROM restaurants").fetchone()
    assert tuple(row) == ("Old", "unknown", "[]")
    assert conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 0
