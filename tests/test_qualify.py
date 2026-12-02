import json

from outreach import db, qualify
from tests.conftest import add_restaurant, qualify_all


def lead(conn, pk):
    r = dict(db.get_restaurant(conn, pk))
    r["flags"], r["fit_reasons"] = json.loads(r["flags"]), json.loads(r["fit_reasons"])
    return r


def test_disqualification_rules(conn, cfg):
    ids = {
        "hotel": add_restaurant(conn, 1, name="Grand Hotel", category="Hotel",
                                description="Two AA rosette restaurant, afternoon tea and weddings"),
        "bnb": add_restaurant(conn, 11, name="Rose Cottage", category="Bed and breakfast"),
        "buffet": add_restaurant(conn, 2, name="Golden Wok", category="Chinese Restaurant",
                                 description="All you can eat buffet every day"),
        "takeaway": add_restaurant(conn, 3, name="Taste Of Bengal", category="Food Delivery Service"),
        "mealkit": add_restaurant(conn, 4, name="Box Co", category="Food Delivery Service",
                                  description="Weekly meal kits and recipe boxes"),
        "creator": add_restaurant(conn, 5, name="Eats With Sam", category="Digital creator"),
        "roaster": add_restaurant(conn, 6, name="Bean There", category="Coffee roaster"),
        "chain": add_restaurant(conn, 7, name="Nando's Brixton", category="Chicken Joint"),
        "club": add_restaurant(conn, 8, name="Riverside Golf Club", category="Golf course"),
        "nightclub": add_restaurant(conn, 9, name="Bass", category="Nightclub", description="DJs every weekend"),
        "ok": add_restaurant(conn, 10, name="Little Thai", category="Thai Restaurant"),
    }
    qualify_all(conn, cfg)
    reasons = {k: lead(conn, pk)["disqualified"] for k, pk in ids.items()}
    assert reasons["hotel"] == ""             # hotels with a restaurant are good leads
    assert reasons["bnb"] == "accommodation without a restaurant"
    assert reasons["buffet"] == "buffet"
    assert reasons["takeaway"] == ""        # "Food Delivery Service" alone is just a takeaway
    assert reasons["mealkit"] == "delivery platform or meal kit"
    assert reasons["creator"] == "content creator"
    assert reasons["roaster"] == "coffee roaster"
    assert reasons["chain"] == "large chain: nando's"
    assert reasons["club"] == "members' club"
    assert reasons["nightclub"] == "venue without food"
    assert reasons["ok"] == ""


def test_small_chains_qualify_large_chains_do_not(conn, cfg):
    # Five unrelated "Red Lion" pubs: not one business at all.
    for n in range(5):
        add_restaurant(conn, n, name="The Red Lion", category="Pub", city=f"Town{n}", website=f"https://redlion{n}.co.uk")
    # A small chain sharing one website (like Plan Burrito): qualifies, scores for several sites, flagged.
    small = [add_restaurant(conn, n, name="Plan Burrito", category="Mexican restaurant", city=f"City{n}",
                            website="https://www.planburrito.co.uk/") for n in range(10, 15)]
    # Branch names differ but share the website host: still one business.
    branch = add_restaurant(conn, 16, name="Plan Burrito Guildford", category="Mexican restaurant",
                            website="https://planburrito.co.uk/guildford")
    # A large chain: more sites than large_chain_listings (10).
    for n in range(20, 32):
        add_restaurant(conn, n, name="Pepe's Piri Piri", category="Chicken Joint", city=f"Town{n}",
                       website="https://pepes.co.uk")
    qualify_all(conn, cfg)
    assert conn.execute("SELECT COUNT(*) FROM restaurants WHERE name = 'The Red Lion' AND disqualified = ''").fetchone()[0] == 5
    r = lead(conn, small[0])
    assert r["disqualified"] == ""
    assert "+2 several sites, one fixed price (6 sites)" in r["fit_reasons"]
    assert any(f.startswith("small chain: 6 sites") for f in r["flags"])
    assert lead(conn, branch)["disqualified"] == ""
    assert conn.execute("SELECT COUNT(*) FROM restaurants WHERE name = 'Pepe''s Piri Piri' "
                        "AND disqualified = 'large chain: 12 sites'").fetchone()[0] == 12


def test_shared_email_domain_chain_vs_agency(conn, cfg):
    for n in range(4):
        add_restaurant(conn, n, name=f"Bella Pasta {n}", category="Italian restaurant", city=f"Town{n}",
                       email=f"site{n}@bellapasta.co.uk")
    for n in range(40, 52):
        add_restaurant(conn, n, name=f"Big Grill {n}", category="Steakhouse", city=f"Town{n}",
                       email=f"site{n}@biggrill.co.uk")
    for n in range(10, 16):
        add_restaurant(conn, n, name=f"Unrelated Cafe {n}", category="Cafe", email=f"orders{n}@weborders-agency.com")
    qualify_all(conn, cfg)
    small = lead(conn, conn.execute("SELECT id FROM restaurants WHERE name = 'Bella Pasta 0'").fetchone()[0])
    assert small["disqualified"] == "" and "+2 several sites, one fixed price (4 sites)" in small["fit_reasons"]
    big = conn.execute("SELECT disqualified FROM restaurants WHERE name = 'Big Grill 40'").fetchone()[0]
    assert big == "large chain: 12 sites"
    agency = lead(conn, conn.execute("SELECT id FROM restaurants WHERE name = 'Unrelated Cafe 10'").fetchone()[0])
    assert agency["email"] == "" and agency["disqualified"] == ""
    assert any("shared by 6 unrelated businesses" in f for f in agency["flags"])


def test_hotels(conn, cfg):
    dining = add_restaurant(conn, 1, name="Marygreen Manor Hotel", category="",
                            description="Hotel and restaurant with a two AA rosette menu and weddings")
    rooms = add_restaurant(conn, 2, name="Station Hotel", category="Hotel", description="Comfortable rooms near the station")
    in_pub = add_restaurant(conn, 3, name="The Walnut Tree Hotel", category="Pub", description="Sunday roast")
    qualify_all(conn, cfg)
    d, r, p = lead(conn, dining), lead(conn, rooms), lead(conn, in_pub)
    assert d["disqualified"] == "" and "+3 hotel with a restaurant" in d["fit_reasons"] and d["segment"] == "hotel"
    assert r["disqualified"] == "" and "+0 hotel — no restaurant mentioned" in r["fit_reasons"]
    assert "hotel: check it has a restaurant" in r["flags"]
    assert "+3 pub/bar serving food" in p["fit_reasons"]       # a pub with rooms is scored as a pub


def test_junk_cleared_personal_kept_and_flagged(conn, cfg):
    junk = add_restaurant(conn, 1, name="Venue", category="Restaurant", email="privacy@linktr.ee")
    manual = add_restaurant(conn, 2, name="Other", category="Restaurant", email="jobs@other.co.uk")
    conn.execute("UPDATE restaurants SET email_source = 'manual' WHERE id = ?", (manual,))
    personal = add_restaurant(conn, 3, name="Ugly Dumpling", category="Food stall", email="mario1972@gmail.com")
    mismatch = add_restaurant(conn, 4, name="Ugly Dumpling Two", category="Food stall", email="info@someagency.co.uk")
    conn.commit()
    qualify_all(conn, cfg)
    assert lead(conn, junk)["email"] == ""
    assert lead(conn, manual)["email"] == "jobs@other.co.uk"            # a person's choice is only flagged
    assert "check address: jobs@ is not a business contact" in lead(conn, manual)["flags"]
    p = lead(conn, personal)
    assert p["email"] == "mario1972@gmail.com" and "personal-looking address (kept)" in p["flags"]
    m = lead(conn, mismatch)
    assert "−2 email domain doesn't match the business" in m["fit_reasons"]
    assert "email domain doesn't match the business" in m["flags"]


def test_already_contacted_matches_domain_and_name(conn, cfg):
    add_restaurant(conn, 1, name="Spice Hut", category="Indian Restaurant", email="info@spicehut.co.uk")
    sibling_domain = add_restaurant(conn, 2, name="Spice Hut Express", category="Indian Restaurant",
                                    email="orders@spicehut.co.uk")
    sibling_name = add_restaurant(conn, 3, name="Spice Hut", category="Indian Restaurant", city="Leeds",
                                  email="spicehutleeds@gmail.com")
    free_mail = add_restaurant(conn, 4, name="Other Place", category="Cafe", email="someone@gmail.com")
    with db.transaction(conn):
        db.record_send(conn, "info@spicehut.co.uk", True)
        db.record_send(conn, "else@gmail.com", True)   # free domains never match by domain
    qualify_all(conn, cfg)
    assert lead(conn, sibling_domain)["disqualified"].startswith("already contacted")
    assert lead(conn, sibling_name)["disqualified"].startswith("already contacted")
    assert lead(conn, free_mail)["disqualified"] == ""


def test_scoring_signals(conn, cfg):
    pk = add_restaurant(conn, 1, name="Mama Thai", category="Thai Restaurant", website="https://mamathai.co.uk",
                        description="Family-run Thai kitchen. Gluten free options. Market stall on Saturdays, "
                                    "private hire and catering. Seasonal menu.")
    with db.transaction(conn):
        db.record_website_attempt(conn, "https://mamathai.co.uk", [], [], status="no email on site",
                                  findings={"allergen": "none", "events": True})
        conn.execute("UPDATE restaurants SET last_post = '2001-01-01' WHERE id = ?", (pk,))
    qualify_all(conn, cfg)
    r = lead(conn, pk)
    # text: 3 base + 3 free-from + 2 Thai + 2 street + 1 events + 1 changing menu + 1 independent
    assert r["fit_score"] == 13
    assert r["web_score"] == 3          # +2 no allergen info, +1 events
    assert r["social_score"] == -2      # stale Facebook
    assert r["final_score"] == 14 and r["fit_tier"] == "A"


def test_pub_without_food_scores_nothing(conn, cfg):
    dry = add_restaurant(conn, 1, name="The Anchor", category="Pub", description="Real ales and live sport")
    food = add_restaurant(conn, 2, name="The Plough", category="Pub", description="Sunday roast and seasonal menu")
    qualify_all(conn, cfg)
    assert lead(conn, dry)["fit_score"] == 0
    assert lead(conn, food)["fit_score"] == 4


def test_social_state():
    from datetime import date
    today = date(2026, 6, 1)
    assert qualify.social_state("", "2026-04-20", today) == "recent"
    assert qualify.social_state("", "2025-11-01", today) == "quiet"
    assert qualify.social_state("", "Mar 2024", today) == "stale"
    assert qualify.social_state("Log in to view this 18+ content", "") == "age_gated"
    assert qualify.social_state("goodbye drinks... then it's all over", "") == "closed"
    assert qualify.social_state("deleted", "2026-05-01", today) == "deleted"


def test_closed_and_manual_override(conn, cfg):
    pk = add_restaurant(conn, 1, name="Old Cafe", category="Cafe")
    with db.transaction(conn):
        db.update_restaurant(conn, pk, {"social_status": "closed"})
    qualify_all(conn, cfg)
    assert lead(conn, pk)["disqualified"] == "closed"
    with db.transaction(conn):
        db.update_restaurant(conn, pk, {"manual_status": "include"})
    assert conn.execute(f"SELECT {db.STATE_SQL} FROM restaurants r WHERE id = ?", (pk,)).fetchone()[0] != "disqualified"


def test_rescore_one_lead_matches_full_run(conn, cfg):
    for n in range(11):
        add_restaurant(conn, n, name="Pepe's Piri Piri", category="Chicken Joint", city=f"Town{n}",
                       website="https://pepes.co.uk")
    target = add_restaurant(conn, 20, name="Pepe's Piri Piri", category="Chicken Joint", city="Town20",
                            website="https://pepes.co.uk")
    qualify.rescore(conn, cfg, [target])
    assert lead(conn, target)["disqualified"] == "large chain: 12 sites"


def test_pecr_flags(conn, cfg):
    ltd = add_restaurant(conn, 1, name="Tasty Bites Ltd", category="Restaurant")
    sole = add_restaurant(conn, 2, name="Sam's Van", category="Food truck")
    with db.transaction(conn):
        db.update_restaurant(conn, sole, {"business_type": "sole_trader"})
    qualify_all(conn, cfg)
    assert lead(conn, ltd)["business_type"] == "corporate"
    assert any("PECR: sole trader" in f for f in lead(conn, sole)["flags"])


def test_address_shared_by_unrelated_businesses_is_flagged(conn, cfg):
    a = add_restaurant(conn, 1, name="Longboys", category="Bakery", email="someone@gmail.com")
    add_restaurant(conn, 2, name="Burger Palace", category="Burger restaurant", email="someone@gmail.com")
    qualify_all(conn, cfg)
    assert any("differently named businesses" in f for f in lead(conn, a)["flags"])


def test_duplicate_listings_are_one_site(conn, cfg):
    # The same venue listed twice (two Facebook pages): one site, not a chain.
    a = add_restaurant(conn, 1, name="Manor At Abberley", category="Restaurant", city="Abberley",
                       address="Netherwood Lane", website="https://manorabberley.co.uk")
    add_restaurant(conn, 2, name="Manor At Abberley", category="Restaurant", city="Abberley",
                   address="", website="https://manorabberley.co.uk")
    add_restaurant(conn, 5, name="Manor At Abberley", category="Restaurant", city="Abberley",
                   address="The Manor, Netherwood Lane, Abberley", website="https://manorabberley.co.uk")
    # Two branches in one city: two sites.
    b = add_restaurant(conn, 3, name="Pho Mai", category="Vietnamese restaurant", city="London",
                       address="1 High St", website="https://phomai.co.uk")
    add_restaurant(conn, 4, name="Pho Mai", category="Vietnamese restaurant", city="London",
                   address="22 Market Rd", website="https://phomai.co.uk")
    qualify_all(conn, cfg)
    assert not any("small chain" in f for f in lead(conn, a)["flags"])
    assert not any("several sites" in r for r in lead(conn, a)["fit_reasons"])
    assert "+2 several sites, one fixed price (2 sites)" in lead(conn, b)["fit_reasons"]


def test_count_sites():
    same = [{"city": "Birmingham", "address": "57 Birch Road East , Witton"},
            {"city": "Birmingham", "address": "Cater Flame LTD, Unit 57, Birch Road East , Witton"}]
    assert qualify.count_sites(same) == 1
    branches = [{"city": "London", "address": "1 High St"}, {"city": "London", "address": "22 Market Rd"},
                {"city": "Leeds", "address": ""}, {"city": "London", "address": ""}]
    assert qualify.count_sites(branches) == 3
