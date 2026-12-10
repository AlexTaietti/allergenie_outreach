import json

import pytest

from outreach import db, drafts, segments
from tests.conftest import add_restaurant, qualify_all


def lead(**kw):
    base = {"id": 1, "name": "Little Thai", "city": "Leeds", "category": "Thai Restaurant", "description": "",
            "email": "info@littlethai.co.uk", "flags": "[]", "fit_reasons": "[]"}
    return {**base, **kw}


def test_full_version_a_is_the_playbook_text(cfg):
    d = drafts.compose(lead(), cfg, length="full", version="a")
    assert d.variant == "full-a"
    assert d.subject == "Allergen info for Little Thai"
    parts = d.body.split("\n\n")
    assert parts[0] == "Hi Little Thai team,"
    assert parts[1].startswith("I run Allergenie, a digital allergen menu for Thai restaurants. ")
    assert parts[2] == drafts.HOW_IT_WORKS
    assert parts[3] == drafts.COMPLIANCE
    assert parts[4] == "I'd be happy to set it up for you. Would it be useful if I sent over a short demo?"
    assert parts[5] == drafts.OPT_OUT
    assert parts[6] == "Best,\nAlex Taietti\nFounder, Allergenie\nalex@allergenie.co.uk"
    assert "http" not in d.body                       # no link in a first email by default
    assert drafts.lint(d.subject, d.body, cfg) == ([], [])


def test_first_email_link_when_configured(cfg):
    d = drafts.compose(lead(), cfg, length="full", version="a", link=True)
    assert d.variant == "full-a-link"
    assert "You can see a demo menu here: https://allergenie.co.uk/menu/guest/14" in d.body
    assert drafts.CALL in d.body


def test_short_version(cfg):
    for version in drafts.SHORT_BODY_VERSIONS:
        d = drafts.compose(lead(description="Catering and private hire. Gluten free options."), cfg,
                           length="short", version=version)
        assert d.variant == f"short-{version}"
        assert 90 <= drafts.word_count(d.body) <= drafts.SHORT_MAX_WORDS
        assert drafts.COMPLIANCE not in d.body and "written allergen information" in d.body
        assert drafts.OPT_OUT in d.body and d.body.endswith("alex@allergenie.co.uk")
        assert drafts.lint(d.subject, d.body, cfg)[0] == []
        assert sum(line in d.body for line in (drafts.LINE_EVENTS, drafts.LINE_FREE_FROM)) <= 1


def test_every_text_version_keeps_the_wording_rules(cfg):
    blocks = [*drafts.HOW_IT_WORKS_VERSIONS.values(), *drafts.COMPLIANCE_VERSIONS.values(),
              *drafts.SHORT_BODY_VERSIONS.values()]
    for block in blocks:
        assert not drafts.LEGALESE.search(block) and not drafts.FLATTERY.search(block)
        assert "free" not in block.lower().split()
    for block in [*drafts.COMPLIANCE_VERSIONS.values(), *drafts.SHORT_BODY_VERSIONS.values()]:
        assert "Food Standards Agency" in block and "March 2025" in block and "written" in block
    for block in drafts.COMPLIANCE_VERSIONS.values():
        assert "gives you that written information" in block and "14 major allergens" in block


def test_variant_choice_is_stable_and_split(cfg):
    choices = [drafts.choose_variant(i, cfg) for i in range(1000)]
    assert choices == [drafts.choose_variant(i, cfg) for i in range(1000)]
    shorts = sum(1 for length, _ in choices if length == "short")
    assert 420 < shorts < 580
    assert {v for length, v in choices if length == "full"} == {"a", "b", "c"}
    assert {v for length, v in choices if length == "short"} == {"a", "b"}
    # the same lead gets the same email when redrafted
    assert drafts.compose(lead(id=7), cfg).body == drafts.compose(lead(id=7), cfg).body


def test_switches(cfg):
    from dataclasses import replace
    fixed = replace(cfg, drafts=replace(cfg.drafts, vary_text=False, short_share=0.0))
    assert {drafts.compose(lead(id=i), fixed).variant for i in range(50)} == {"full-a"}
    short = replace(cfg, drafts=replace(cfg.drafts, short_share=1.0))
    assert all(drafts.compose(lead(id=i), short).variant.startswith("short-") for i in range(50))


def test_tailored_lines(cfg):
    stall = drafts.compose(lead(category="Food stall", name="Ugly Dumpling", description="market stalls"), cfg, length="full")
    assert drafts.LINE_STALL in stall.body
    # a restaurant that only calls itself "street food" doesn't get the stall line
    resto = drafts.compose(lead(description="Indian street food inspired restaurant"), cfg, length="full")
    assert drafts.LINE_STALL not in resto.body
    many = drafts.compose(lead(), cfg, length="full", sites=3, findings={"allergen": "data", "events": True})
    assert drafts.LINE_ALLERGEN_DATA in many.body and "All 3 of your locations" in many.body
    assert drafts.LINE_EVENTS not in many.body          # at most 2 tailored lines
    vegan = drafts.compose(lead(category="Vegan restaurant", description="100% vegan, gluten free options"), cfg, length="full")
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
                "sent_at": "2026-05-04 10:00:00", "variant": "short-a"}
    d = drafts.compose_followup(lead(), original, cfg)
    assert d.subject == "Re: Allergen info for Little Thai"
    # the demo link moves to the follow-up when the first email had none
    assert "You can also try a demo menu here: https://allergenie.co.uk/menu/guest/14" in d.body
    linked = dict(original, body="Demo: https://allergenie.co.uk/menu/guest/14")
    assert "try a demo menu" not in drafts.compose_followup(lead(), linked, cfg).body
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


def test_variant_stats(conn, cfg):
    from tests.conftest import add_restaurant
    for n, (variant, outcome) in enumerate([("short-a", "replied"), ("short-b", ""), ("full-a", ""),
                                            ("full-a", "unsubscribed"), ("link", "")]):
        pk = add_restaurant(conn, n, email=f"x{n}@venue{n}.co.uk")
        with db.transaction(conn):
            conn.execute("INSERT INTO drafts (restaurant_id, kind, email, variant, status, created_at, updated_at, "
                         "sent_at) VALUES (?, 'initial', ?, ?, 'sent', '', '', '2026-01-01 10:00:00')",
                         (pk, f"x{n}@venue{n}.co.uk", variant))
            db.record_send(conn, f"x{n}@venue{n}.co.uk", True)
            if outcome:
                db.record_outcome(conn, f"x{n}@venue{n}.co.uk", outcome)
    stats = drafts.variant_stats(conn)
    by_length = {r["variant"]: r for r in stats["by_length"]}
    assert (by_length["short"]["sent"], by_length["short"]["replied"], by_length["short"]["reply_rate"]) == (2, 1, 0.5)
    assert (by_length["full"]["sent"], by_length["full"]["opted_out"]) == (2, 1)
    assert by_length["older"]["sent"] == 1


def test_hotel_email(cfg):
    d = drafts.compose(lead(name="Marygreen Manor Hotel", category="Hotel", description="restaurant and weddings"),
                       cfg, length="full", version="a")
    assert "a digital allergen menu for hotels with restaurants." in d.body
    assert drafts.LINE_HOTEL in d.body
    assert segments.detect("Restaurant", "Nonna's", "Opposite the Hilton hotel").key == "restaurant"


def test_close_and_subject_splits(cfg):
    from outreach import appconfig
    split = appconfig.parse({"drafts": {"sample_close_share": 0.5, "second_subject_share": 0.5}})
    made = [drafts.compose(lead(id=n), split, length="short") for n in range(1, 81)]
    sample = [d for d in made if "-sample" in d.variant]
    second = [d for d in made if d.variant.endswith("-s2")]
    assert 20 < len(sample) < 60 and 20 < len(second) < 60            # roughly half each, independently
    assert all(drafts.SAMPLE_OFFER in d.body and drafts.DEMO_OFFER not in d.body for d in sample)
    assert all(d.subject == "Allergen questions at Little Thai" for d in second)
    for d in made:
        assert drafts.lint(d.subject, d.body, split) == ([], [])
        assert drafts.word_count(d.body) <= drafts.SHORT_MAX_WORDS
    assert drafts.compose(lead(id=1), split, length="short").variant == made[0].variant   # stable per lead
    linked = drafts.compose(lead(), split, length="full", version="a", link=True, close="sample")
    assert "-sample" not in linked.variant and drafts.SAMPLE_OFFER not in linked.body   # the link email keeps its close

    first = drafts.compose(lead(), split, length="short", close="sample", subject_line="s2")
    follow = drafts.compose_followup(lead(), {"subject": first.subject, "body": first.body,
                                              "sent_at": "2026-12-01 10:00:00", "variant": first.variant}, split)
    assert follow.subject == "Re: Allergen questions at Little Thai"
    assert follow.body.startswith("Hi Little Thai team,\n\n" + drafts.FOLLOWUP_AFTER_SAMPLE)


def test_variant_stats_by_close_and_subject(conn, settings):
    for n, variant in enumerate(["short-a", "short-a-sample", "full-b-sample-s2", "full-a-s2", "link"]):
        pk = add_restaurant(conn, n, email=f"x{n}@venue{n}.co.uk")
        with db.transaction(conn):
            conn.execute("INSERT INTO drafts (restaurant_id, kind, email, variant, status, created_at, updated_at, "
                         "sent_at) VALUES (?, 'initial', ?, ?, 'sent', '', '', '2026-01-01 10:00:00')",
                         (pk, f"x{n}@venue{n}.co.uk", variant))
            db.record_send(conn, f"x{n}@venue{n}.co.uk", True)
            if n in (1, 2):
                db.record_outcome(conn, f"x{n}@venue{n}.co.uk", "replied")
    stats = drafts.variant_stats(conn)
    close = {r["variant"]: (r["sent"], r["replied"]) for r in stats["by_close"]}
    subject = {r["variant"]: (r["sent"], r["replied"]) for r in stats["by_subject"]}
    assert close == {"demo": (2, 0), "sample": (2, 2)}                 # "link" (before variants) is left out
    assert subject == {"s1": (2, 1), "s2": (2, 1)}
    from outreach.web import create_app
    page = create_app(settings).test_client().get("/").get_data(as_text=True)
    assert "Close: offers a sample with their dishes" in page and "Subject: Allergen questions at" in page


def test_form_leads_use_known_forms(conn, cfg):
    from tests.conftest import add_restaurant, qualify_all
    leads = {}
    for n, (email, form) in enumerate([("", "https://a.co.uk/contact"), ("", None), ("", ""),
                                        ("info@d.co.uk", "https://d.co.uk/contact"), ("info@e.co.uk", None)]):
        pk = add_restaurant(conn, n, category="Thai Restaurant", website=f"https://{'abcde'[n]}.co.uk", email=email)
        conn.execute("UPDATE restaurants SET contact_form = ? WHERE id = ?", (form, pk))
        leads["abcde"[n]] = pk
    conn.commit()
    qualify_all(conn, cfg)
    ids = lambda **k: [r["id"] for r in drafts.form_leads(conn, min_tier="C", **k)]  # noqa: E731
    # No email: known forms first, unchecked sites next, sites without a form skipped.
    assert ids() == [leads["a"], leads["b"]]
    # With an email: only sites known to have a form, not yet emailed.
    assert ids(with_email=True) == [leads["d"]]
    with db.transaction(conn):
        db.record_send(conn, "info@d.co.uk", True)
    assert ids(with_email=True) == []
