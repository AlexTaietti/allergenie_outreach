import json

import pytest

from outreach import db, drafts, segments
from tests.conftest import add_restaurant, qualify_all


def lead(**kw):
    base = {"id": 1, "name": "Little Thai", "city": "Leeds", "category": "Thai Restaurant", "description": "",
            "email": "info@littlethai.co.uk", "flags": "[]", "fit_reasons": "[]"}
    return {**base, **kw}


def test_structure_order_and_exact_blocks(cfg):
    d = drafts.compose(lead(), cfg, variant="link")
    assert d.subject == "Allergen info for Little Thai"
    parts = d.body.split("\n\n")
    assert parts[0] == "Hi Little Thai team,"
    assert parts[1].startswith("I run Allergenie, a digital allergen menu for Thai restaurants. ")
    assert parts[2] == drafts.HOW_IT_WORKS
    assert parts[3] == drafts.COMPLIANCE
    assert parts[4] == "I'd be happy to set it up for you. You can see a demo menu here: https://allergenie.co.uk/menu/guest/14"
    assert parts[5] == drafts.CALL
    assert parts[6] == drafts.OPT_OUT
    assert parts[7] == "Best,\nAlex Taietti\nFounder, Allergenie\nalex@allergenie.co.uk"
    assert drafts.lint(d.subject, d.body, cfg) == ([], [])


def test_no_link_variant(cfg):
    d = drafts.compose(lead(), cfg, variant="no_link")
    assert "http" not in d.body and drafts.CALL not in d.body
    assert "I'd be happy to set it up for you. Would it be useful if I sent over a short demo?" in d.body


def test_variant_split_is_stable_and_roughly_even(cfg):
    variants = [drafts._variant(i, 0.5) for i in range(400)]
    assert variants == [drafts._variant(i, 0.5) for i in range(400)]
    assert 150 < variants.count("no_link") < 250


def test_tailored_lines(cfg):
    stall = drafts.compose(lead(category="Food stall", name="Ugly Dumpling", description="market stalls"), cfg)
    assert drafts.LINE_STALL in stall.body
    # a restaurant that only calls itself "street food" doesn't get the stall line
    resto = drafts.compose(lead(description="Indian street food inspired restaurant"), cfg)
    assert drafts.LINE_STALL not in resto.body
    many = drafts.compose(lead(), cfg, sites=3, findings={"allergen": "data", "events": True})
    assert drafts.LINE_ALLERGEN_DATA in many.body and "All 3 of your locations" in many.body
    assert drafts.LINE_EVENTS not in many.body          # at most 2 tailored lines
    vegan = drafts.compose(lead(category="Vegan restaurant", description="100% vegan, gluten free options"), cfg)
    assert drafts.LINE_VEGAN in vegan.body and drafts.LINE_FREE_FROM not in vegan.body


def test_segment_matching_order():
    # category first: a pub that mentions cake is still a pub
    assert segments.detect("Pub", "The Plough", "Homemade cakes and Sunday roast").key == "pub"
    assert segments.detect("Restaurant", "Golden Dragon", "Cantonese dim sum").key == "chinese"
    assert segments.detect("", "Sweet Treats Bakery", "").key == "bakery"
    assert segments.detect("Coffee shop", "", "").key == "cafe"
    assert segments.detect("Restaurant", "Bob's", "Modern British").key == "restaurant"


def test_segment_sentences_use_only_main_allergen_names():
    for seg in segments.CUISINES + segments.FALLBACKS + [segments.DEFAULT]:
        assert not drafts.SPECIFIC_NUTS.search(seg.sentence), seg.key


def test_greeting_and_contact_name(cfg):
    assert drafts.compose(lead(name="Mama'S Kitchen Ltd - Order Online"), cfg).body.startswith("Hi Mama's Kitchen team,")
    assert drafts.compose(lead(contact_name="Priya Shah"), cfg).body.startswith("Hi Priya,")
    odd = drafts.compose(lead(name="Turkish Restaurant Leeds"), cfg)
    assert "greeting name reads oddly — check it" in odd.flags


@pytest.mark.parametrize("snippet, problem", [
    ("Only £4.99 a month.", "mentions a price"),
    ("Start your free trial today.", 'uses "free"'),
    ("See https://a.co.uk/x and https://b.co.uk/y", "2 links"),
    ("This keeps you compliant.", "overstates the law"),
    ("It's required by law.", "overstates the law"),
    ('<img src="logo.png">', "contains HTML"),
    ("Hi {name} team", "unfilled placeholder"),
])
def test_lint_errors(cfg, snippet, problem):
    errors, _ = drafts.lint("Subject", f"Hello.\n\n{snippet}\n\n{drafts.OPT_OUT}", cfg)
    assert any(problem in e for e in errors), errors


def test_lint_allows_free_from_and_warns_on_nuts_and_flattery(cfg):
    body = f"We love your gluten free and dairy-free menu, a real institution. Pine nuts too.\n\n{drafts.OPT_OUT}"
    errors, warnings = drafts.lint("Allergen info", body, cfg)
    assert errors == []
    assert any("specific nut" in w for w in warnings) and any("flattery" in w for w in warnings)


def test_contact_form_version(cfg):
    d = drafts.compose_form(lead(category="Food stall", description="market stalls, catering, events, gluten free"), cfg)
    assert d.subject == "" and drafts.OPT_OUT not in d.body
    assert len(d.body) <= drafts.FORM_MAX_CHARS
    assert "allergenie.co.uk/menu/guest/14" in d.body and "https://" not in d.body


def test_followup_threads_and_quotes(cfg):
    original = {"subject": "Allergen info for Little Thai", "body": "Hi Little Thai team,\n\nFirst email.",
                "sent_at": "2026-05-04 10:00:00", "variant": "link"}
    d = drafts.compose_followup(lead(), original, cfg)
    assert d.subject == "Re: Allergen info for Little Thai"
    assert "> First email." in d.body and drafts.OPT_OUT in d.body
    assert drafts.lint(d.subject, d.body, cfg, "followup")[0] == []


def test_queue_one_draft_per_business_and_approval_rules(conn, cfg):
    a = add_restaurant(conn, 1, name="Spice Hut", category="Indian Restaurant", email="info@spicehut.co.uk",
                       description="Family-run, gluten free options")
    add_restaurant(conn, 2, name="Spice Hut Express", category="Indian Restaurant", email="orders@spicehut.co.uk",
                   description="Family-run, gluten free options")
    sole = add_restaurant(conn, 3, name="Sam's Van", category="Food truck", email="sam.v@gmail.com",
                          description="Street food van at markets, gluten free")
    with db.transaction(conn):
        db.update_restaurant(conn, sole, {"business_type": "sole_trader"})
    qualify_all(conn, cfg)
    assert drafts.run(conn, cfg, min_tier="C") == 2          # Spice Hut once (same domain), plus the van
    rows = {r["restaurant_id"]: r for r in conn.execute("SELECT * FROM drafts")}
    assert set(rows) == {a, sole}
    assert drafts.run(conn, cfg, min_tier="C") == 0          # idempotent

    with db.transaction(conn):
        assert drafts.approve(conn, rows[a]["id"], cfg) == []
        assert drafts.approve(conn, rows[sole]["id"], cfg) == ["sole trader/partnership: PECR needs prior consent"]
        drafts.update_draft(conn, rows[a]["id"], "Hi", "Now only £5!", cfg)
    flags = json.loads(conn.execute("SELECT flags FROM drafts WHERE id = ?", (rows[a]["id"],)).fetchone()[0])
    assert any(f.startswith("✗ mentions a price") for f in flags)


def test_brief_for_claude(cfg):
    text = drafts.brief(lead(fit_reasons='["+2 Thai restaurants: many hidden allergens"]'),
                        {"subject": "Allergen info for Little Thai", "body": "Hi team", "flags": "[]"}, cfg,
                        {"allergen": "none", "events": True})
    assert "Little Thai" in text and "+2 Thai restaurants" in text and "allergen: none" in text
    assert "No price" in text and "Hi team" in text
