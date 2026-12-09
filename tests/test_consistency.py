"""Records that must agree with each other: drafts vs the lead's address, sends vs outcomes."""

import json

from outreach import db, drafts
from outreach.mailer import inbox, sender
from outreach.scrapers import facebook
from tests import test_sender
from tests.conftest import add_restaurant, qualify_all
from tests.test_inbox import bounce
from tests.test_sender import approved

mailbox = test_sender.mailbox   # fixture


def lead_state(conn, pk):
    return conn.execute(f"SELECT {db.STATE_SQL} FROM restaurants r WHERE r.id = ?", (pk,)).fetchone()[0]


def test_sender_blocks_a_draft_whose_address_is_no_longer_the_leads(conn, cfg, mailbox):
    fake, config = mailbox
    pk, did = approved(conn, cfg, 1, email="info@one.co.uk")
    with db.transaction(conn):   # changed behind the draft's back (as qualify used to)
        conn.execute("UPDATE restaurants SET email = 'hello@one.co.uk' WHERE id = ?", (pk,))
    assert sender.run(conn, config, cfg, sleep=lambda s: None)["sent"] == 0 and fake.sent == []
    row = conn.execute("SELECT status, error FROM drafts WHERE id = ?", (did,)).fetchone()
    assert row["status"] == "blocked" and row["error"] == "no longer the lead's address (now hello@one.co.uk)"


def test_qualify_removing_an_address_takes_it_off_the_drafts(conn, cfg):
    # e.g. a draft imported from the old CSV, approved before qualify cleaned the address
    pk = add_restaurant(conn, 1, category="Thai Restaurant", email="privacy@linktr.ee")
    with db.transaction(conn):
        lead = dict(db.get_restaurant(conn, pk))
        did = drafts.save(conn, lead, drafts.compose(lead, cfg), cfg)
        conn.execute("UPDATE drafts SET status = 'approved' WHERE id = ?", (did,))
    qualify_all(conn, cfg)
    assert db.get_restaurant(conn, pk)["email"] == ""
    row = conn.execute("SELECT status, email, error FROM drafts WHERE id = ?", (did,)).fetchone()
    assert (row["status"], row["email"]) == ("draft", "")
    assert row["error"].startswith("privacy@linktr.ee was removed (") and "before approving" in row["error"]
    with db.transaction(conn):
        assert drafts.approve(conn, did, cfg) == ["no email address"]


def test_an_outcome_marked_for_an_unemailed_address_is_not_a_send(conn, cfg):
    replied = add_restaurant(conn, 1, name="Spice Hut", category="Indian Restaurant", email="info@spicehut.co.uk")
    sister = add_restaurant(conn, 2, name="Spice Hut Kitchen", category="Indian Restaurant",
                            email="orders@spicehut.co.uk", address="1 Other Road")
    bounced = add_restaurant(conn, 3, name="Noodle Bar", category="Thai Restaurant", email="old@noodlebar.co.uk")
    other = add_restaurant(conn, 4, name="Noodle Bar Two", category="Thai Restaurant", email="new@noodlebar.co.uk",
                           address="2 Far Street")
    with db.transaction(conn):   # marked by hand: talked on the phone / knew it was dead
        db.record_outcome(conn, "info@spicehut.co.uk", "replied")
        db.record_outcome(conn, "old@noodlebar.co.uk", "bounced")
    qualify_all(conn, cfg)
    assert db.pipeline_stats(conn)["sent"] == 0
    assert lead_state(conn, replied) == "replied" and lead_state(conn, bounced) == "bounced"
    # A reply is contact with the business; a known-dead address isn't.
    assert db.get_restaurant(conn, sister)["disqualified"].startswith("already contacted")
    assert db.get_restaurant(conn, other)["disqualified"] == ""
    eligible = {r["email"] for r in drafts.eligible_leads(conn)}
    assert "info@spicehut.co.uk" not in eligible and "new@noodlebar.co.uk" in eligible

    # A real send later still counts.
    with db.transaction(conn):
        db.record_send(conn, "new@noodlebar.co.uk", True)
    assert db.pipeline_stats(conn)["sent"] == 1


def test_inbox_ignores_bounces_for_mail_it_never_sent(conn):
    add_restaurant(conn, 1, email="someone@else.co.uk")
    counts = inbox.process(conn, [bounce(recipient="someone@else.co.uk")])
    assert counts == {"bounce_other": 1}
    assert conn.execute("SELECT COUNT(*) FROM suppressions").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM email_sends").fetchone()[0] == 0


def test_facebook_visits_the_best_qualifying_leads_first(conn, cfg):
    low = add_restaurant(conn, 1, category="Cafe")
    best = add_restaurant(conn, 2, category="Thai Restaurant", description="Family-run, gluten free, street food")
    out = add_restaurant(conn, 3, category="Thai Restaurant", description="Family-run, gluten free, street food")
    unscored = add_restaurant(conn, 4, category="Cafe")
    qualify_all(conn, cfg)
    with db.transaction(conn):
        db.update_restaurant(conn, out, {"manual_status": "exclude"})
        conn.execute("UPDATE restaurants SET final_score = NULL WHERE id = ?", (unscored,))
    assert [r["id"] for r in facebook.select_targets(conn)] == [best, low, unscored]
    assert [r["id"] for r in facebook.select_targets(conn, limit=1)] == [best]


def test_a_bounced_send_is_not_contact_and_the_lead_shows_bounced(conn, cfg):
    pk = add_restaurant(conn, 1, name="Noodle Bar", category="Thai Restaurant", email="old@noodlebar.co.uk")
    sister = add_restaurant(conn, 2, name="Noodle Bar Two", category="Thai Restaurant",
                            email="info@noodlebar.co.uk", address="2 Far Street")
    with db.transaction(conn):
        conn.execute("INSERT INTO drafts (restaurant_id, kind, email, status, sent_at, created_at, updated_at) "
                     "VALUES (?, 'initial', 'old@noodlebar.co.uk', 'sent', ?, '', '')", (pk, db.now()))
        db.record_send(conn, "old@noodlebar.co.uk", True)
        db.record_outcome(conn, "old@noodlebar.co.uk", "bounced")
        db.set_email(conn, pk, "hello@noodlebar.co.uk", "facebook")       # switched to another address
    qualify_all(conn, cfg)
    assert lead_state(conn, pk) == "bounced"                              # not "sent": nobody got it
    assert db.get_restaurant(conn, pk)["disqualified"] == ""
    assert db.get_restaurant(conn, sister)["disqualified"] == ""          # a bounce isn't contact with the business
    assert pk in {r["id"] for r in drafts.eligible_leads(conn)}
    drafts.run(conn, cfg, min_tier="C", lead_ids=[pk])
    assert lead_state(conn, pk) == "drafted"


def test_rewrite_follows_edits_to_the_lead(conn, cfg, settings):
    from outreach.web import create_app
    from tests.test_web import csrf
    pk, did = approved(conn, cfg, 1, name="Little Thai", email="info@littlethai.co.uk")
    with db.transaction(conn):
        db.update_restaurant(conn, pk, {"contact_name": "Somchai Jones"})
    client = create_app(settings).test_client()
    client.post(f"/review/{did}", data={"csrf": csrf(client), "action": "rewrite", "email": "info@littlethai.co.uk",
                                         "body": "my hand edit"})
    row = conn.execute("SELECT * FROM drafts WHERE id = ?", (did,)).fetchone()
    assert row["status"] == "draft" and row["body"].startswith("Hi Somchai,") and "hand edit" not in row["body"]
    with db.transaction(conn):
        conn.execute("UPDATE drafts SET status = 'sent' WHERE id = ?", (did,))
        assert drafts.rewrite(conn, did, cfg)                             # a sent email is never rewritten


def test_drafts_flag_checks_the_lead_skipped_until_they_run(conn, cfg):
    pk, did = approved(conn, cfg, 1, email="info@one.co.uk", website="https://one.co.uk")
    flags = json.loads(conn.execute("SELECT flags FROM drafts WHERE id = ?", (did,)).fetchone()[0])
    assert drafts.WEBSITE_UNCHECKED in flags and drafts.ACTIVITY_UNCHECKED in flags
    with db.transaction(conn):
        conn.execute("INSERT INTO website_attempts (url_key, website, attempted_at) "
                     "VALUES ('one.co.uk', 'https://one.co.uk', ?)", (db.now(),))
        db.record_fb_activity(conn, str(100000001), "2026-12-01", "found")
    qualify_all(conn, cfg)                                                # re-derives open drafts' flags
    flags = json.loads(conn.execute("SELECT flags FROM drafts WHERE id = ?", (did,)).fetchone()[0])
    assert drafts.WEBSITE_UNCHECKED not in flags and drafts.ACTIVITY_UNCHECKED not in flags


def test_commands_that_change_leads_rescore_them(conn, settings):
    from argparse import Namespace

    from outreach import cli
    pk = add_restaurant(conn, 1, category="Thai Restaurant", email="info@one.co.uk")
    args = Namespace(command="inbox")
    cli.rescore_if_changed(args, settings, conn, conn.total_changes)      # nothing changed: nothing done
    assert db.get_restaurant(conn, pk)["final_score"] is None
    before = conn.total_changes
    with db.transaction(conn):
        db.record_outcome(conn, "info@one.co.uk", "replied")
    cli.rescore_if_changed(args, settings, conn, before)
    assert db.get_restaurant(conn, pk)["final_score"] is not None


def test_no_rescore_skips_the_rescore(conn, settings):
    from outreach import cli
    from outreach.jobs import JOB_KINDS
    pk = add_restaurant(conn, 1, category="Thai Restaurant", email="info@one.co.uk")
    args = cli.build_parser().parse_args(["inbox", "--no-rescore"])
    before = conn.total_changes
    with db.transaction(conn):
        db.record_outcome(conn, "info@one.co.uk", "replied")
    cli.rescore_if_changed(args, settings, conn, before)
    assert db.get_restaurant(conn, pk)["final_score"] is None
    # every job that re-scores offers the checkbox, and it reaches the command line
    for key in ("foodyas", "websites", "facebook", "verify", "replace-dead", "companies-house", "inbox"):
        argv = JOB_KINDS[key].build_argv(lambda name: "on" if name == "no_rescore" else None)
        assert "--no-rescore" in argv
        cli.build_parser().parse_args(argv)          # accepted by that command
