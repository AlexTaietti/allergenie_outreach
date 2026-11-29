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
