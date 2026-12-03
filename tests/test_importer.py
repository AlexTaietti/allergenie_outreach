import csv
import json

from outreach import db
from outreach.importer import import_legacy
from outreach.scrapers.foodyas import META_DISCOVERY_DONE

FIELDS = ["name", "city", "category", "address", "phone", "website", "facebook", "instagram",
          "email", "opening_hours", "description", "restaurant_id", "foodyas_url", "contacted"]


def url(n):
    return f"https://www.foodyas.com/GB/London/{n}/R{n}"


def write_legacy(d, rows):
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "foodyas_uk_restaurants.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})
    listings = [{"name": r["name"], "city": "London", "restaurant_id": r["restaurant_id"],
                 "foodyas_url": r["foodyas_url"]} for r in rows]
    listings.append({"name": "Unscraped", "city": "Leeds", "restaurant_id": "999999999",
                     "foodyas_url": url(999999999)})
    (d / "foodyas_listings_cache.json").write_text(json.dumps({"listings": listings}))
    (d / "fb_email_attempts.json").write_text(json.dumps({"111111111": "FB@Venue.com", "222222222": ""}))
    (d / "website_email_attempts.json").write_text(json.dumps({"http://site.com/": ["web@site.com"]}))
    (d / "email_status.json").write_text(json.dumps({"FB@venue.com": "sent", "web@site.com": "failed"}))


def test_import_legacy(conn, tmp_path):
    d = tmp_path / "legacy"
    write_legacy(d, [
        {"name": "Fb Venue", "restaurant_id": "111111111", "foodyas_url": url(111111111),
         "email": "fb@venue.com", "city": "London"},
        {"name": "Web Venue", "restaurant_id": "222222222", "foodyas_url": url(222222222),
         "email": "web@site.com", "website": "https://site.com", "city": "London"},
        {"name": "No Email", "restaurant_id": "333333333", "foodyas_url": url(333333333), "city": "London"},
    ])
    report = import_legacy(conn, d)
    assert report["csv_rows"] == 3
    assert report["listings_added"] == 1

    rows = {r["name"]: r for r in conn.execute("SELECT * FROM restaurants")}
    assert len(rows) == 4
    assert rows["Fb Venue"]["email_source"] == "facebook"
    assert rows["Web Venue"]["email_source"] == "website"
    assert rows["No Email"]["email_source"] == ""
    assert rows["Unscraped"]["detail_scraped_at"] is None
    assert rows["Fb Venue"]["detail_scraped_at"] == ""  # scraped, date unknown
    assert db.get_meta(conn, META_DISCOVERY_DONE)
    assert conn.execute("SELECT status FROM email_sends WHERE email = 'fb@venue.com'").fetchone()[0] == "sent"
    assert conn.execute("SELECT COUNT(*) FROM fb_attempts").fetchone()[0] == 2
    assert conn.execute("SELECT emails FROM website_attempts WHERE url_key = 'site.com'").fetchone()[0] == '["web@site.com"]'


def test_import_is_idempotent_and_keeps_edits(conn, tmp_path):
    d = tmp_path / "legacy"
    write_legacy(d, [{"name": "Venue", "restaurant_id": "111111111", "foodyas_url": url(111111111),
                      "email": "fb@venue.com", "phone": ""}])
    import_legacy(conn, d)
    with db.transaction(conn):
        conn.execute("UPDATE restaurants SET email = 'edited@venue.com' WHERE name = 'Venue'")
    import_legacy(conn, d)
    assert conn.execute("SELECT COUNT(*) FROM restaurants").fetchone()[0] == 2
    assert conn.execute("SELECT email FROM restaurants WHERE name = 'Venue'").fetchone()[0] == "edited@venue.com"
    import_legacy(conn, d, overwrite=True)
    assert conn.execute("SELECT email FROM restaurants WHERE name = 'Venue'").fetchone()[0] == "fb@venue.com"


def test_import_hand_built_columns_and_find_emails(conn, tmp_path):
    d = tmp_path / "legacy"
    d.mkdir()
    fields = FIELDS + ["message", "fit_score", "social_activity", "last_post", "web_findings",
                       "found_email", "all_emails_found", "crawl_status"]
    rows = [
        {"name": "Sent Already", "foodyas_url": url(111111111), "restaurant_id": "111111111",
         "email": "a@sent.co.uk", "contacted": "2025-10-02"},
        {"name": "Has Message", "foodyas_url": url(222222222), "restaurant_id": "222222222",
         "email": "hi@msg.co.uk", "message": "Subject: Allergen info for Has Message\nHi Has Message team,\n\nBody",
         "social_activity": "last post 2 weeks ago", "last_post": "2026-11-01", "web_findings": "allergen PDF"},
        {"name": "Found By Crawler", "foodyas_url": url(333333333), "restaurant_id": "333333333",
         "website": "https://crawler.co.uk", "found_email": "info@crawler.co.uk",
         "all_emails_found": "info@crawler.co.uk; chef@crawler.co.uk", "crawl_status": "found"},
    ]
    with open(d / "foodyas_uk_restaurants.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})
    (d / "find_emails_progress.jsonl").write_text(
        json.dumps({"site": "https://crawler.co.uk", "found_email": "info@crawler.co.uk", "found_on":
                    "https://crawler.co.uk/contact", "all_emails_found": "info@crawler.co.uk; chef@crawler.co.uk",
                    "status": "found"}) + "\nnot json\n")
    report = import_legacy(conn, d)
    assert report["contacted"] == 1 and report["messages_to_drafts"] == 1 and report["found_emails"] == 1
    assert report["find_emails_sites"] == 1

    by_name = {r["name"]: r for r in conn.execute("SELECT * FROM restaurants")}
    assert by_name["Sent Already"]["contacted"] == "2025-10-02"
    assert by_name["Has Message"]["last_post"] == "2026-11-01"
    assert "Website (CSV): allergen PDF" in by_name["Has Message"]["notes"]
    assert (by_name["Found By Crawler"]["email"], by_name["Found By Crawler"]["email_source"]) == ("info@crawler.co.uk", "website")
    draft = conn.execute("SELECT * FROM drafts").fetchone()
    assert (draft["subject"], draft["status"]) == ("Allergen info for Has Message", "draft")
    attempt = conn.execute("SELECT * FROM website_attempts WHERE url_key = 'crawler.co.uk'").fetchone()
    assert attempt["found_on"] == "https://crawler.co.uk/contact" and json.loads(attempt["emails"]) == [
        "info@crawler.co.uk", "chef@crawler.co.uk"]
    import_legacy(conn, d)  # idempotent
    assert conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 1


def test_clear_imported_sends_keeps_this_apps_sends(conn, tmp_path, cfg):
    from tests.conftest import qualify_all
    d = tmp_path / "legacy"
    write_legacy(d, [
        {"name": "Old Only", "restaurant_id": "111111111", "foodyas_url": url(111111111), "email": "old@only.co.uk",
         "category": "Cafe"},
        {"name": "Old Only Express", "restaurant_id": "121212121", "foodyas_url": url(121212121),
         "email": "express@only.co.uk", "category": "Cafe"},
        {"name": "Sent By App", "restaurant_id": "222222222", "foodyas_url": url(222222222), "email": "app@venue.co.uk",
         "category": "Cafe"},
        {"name": "Replied", "restaurant_id": "333333333", "foodyas_url": url(333333333), "email": "reply@venue2.co.uk",
         "category": "Cafe"},
    ])
    (d / "email_status.json").write_text(json.dumps({
        "old@only.co.uk": "sent", "app@venue.co.uk": "sent", "reply@venue2.co.uk": "sent", "gone@x.co.uk": "failed"}))
    import_legacy(conn, d)
    # This app then sends two emails (one to an address the old file also listed) and a reply comes in.
    app_lead = conn.execute("SELECT id FROM restaurants WHERE name = 'Sent By App'").fetchone()[0]
    with db.transaction(conn):
        for email in ("app@venue.co.uk", "new@fresh.co.uk"):
            conn.execute("INSERT INTO drafts (restaurant_id, kind, email, status, message_id, created_at, updated_at, "
                         "sent_at) VALUES (?, 'initial', ?, 'sent', '<m>', '', '', '2026-12-01 10:00:00')", (app_lead, email))
            db.record_send(conn, email, True)
        db.record_outcome(conn, "reply@venue2.co.uk", "replied")
    qualify_all(conn, cfg)
    sibling = conn.execute("SELECT disqualified FROM restaurants WHERE name = 'Old Only Express'").fetchone()[0]
    assert sibling.startswith("already contacted")          # blocked by the imported record

    assert db.send_record_counts(conn) == {"app": 2, "imported": 1, "imported_failed": 1}
    with db.transaction(conn):
        assert db.clear_legacy_sends(conn) == 2
    remaining = dict(conn.execute("SELECT email, status FROM email_sends"))
    assert remaining == {"app@venue.co.uk": "sent", "new@fresh.co.uk": "sent", "reply@venue2.co.uk": "sent"}

    qualify_all(conn, cfg)
    assert conn.execute("SELECT disqualified FROM restaurants WHERE name = 'Old Only Express'").fetchone()[0] == ""
    import_legacy(conn, d)                                  # re-importing doesn't bring them back
    assert "old@only.co.uk" not in dict(conn.execute("SELECT email, status FROM email_sends"))
