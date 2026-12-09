"""After a reply: stored words, deal stages, snippets, briefs and the Replies page."""

import pytest

from outreach import db, drafts, replies
from outreach.mailer import inbox
from outreach.web import create_app
from tests.conftest import add_restaurant
from tests.test_inbox import reply


@pytest.fixture
def sent_lead(conn):
    pk = add_restaurant(conn, 1, name="Little Thai", category="Thai Restaurant", email="owner@venue.co.uk")
    with db.transaction(conn):
        db.record_send(conn, "owner@venue.co.uk", True)
        conn.execute("INSERT INTO drafts (restaurant_id, email, status, message_id, sent_at, created_at, updated_at) "
                     "VALUES (?, 'owner@venue.co.uk', 'sent', '<abc@allergenie.co.uk>', ?, '', '')", (pk, db.now()))
    return pk


def test_inbox_keeps_the_reply_without_the_quoted_email(conn, sent_lead):
    msg = reply("Sounds good, how much is it?\n\nOn Mon, Alex wrote:\n> I run Allergenie", Message_ID="<r1@venue>",
                Date="Tue, 08 Dec 2026 10:15:00 +0000")
    inbox.process(conn, [msg, msg])                                   # the same message twice: stored once
    rows = conn.execute("SELECT * FROM replies").fetchall()
    assert len(rows) == 1
    r = rows[0]
    assert (r["restaurant_id"], r["kind"], r["body"], r["received_at"], r["answered_at"]) == \
        (sent_lead, "replied", "Sounds good, how much is it?", "2026-12-08 10:15:00", "")
    assert conn.execute(f"SELECT COUNT(*) FROM ({db.WAITING_REPLIES_SQL})").fetchone()[0] == 1


def test_setting_a_stage_answers_the_reply_and_counts_per_version(conn, cfg, sent_lead):
    with db.transaction(conn):
        conn.execute("UPDATE drafts SET kind = 'initial', variant = 'short-a'")
    inbox.process(conn, [reply("Yes please, send the demo", Message_ID="<r2@venue>")])
    with db.transaction(conn):
        db.set_deal(conn, sent_lead, "demo_booked", "2026-12-15", "Call Tue 3pm")
    lead = db.get_restaurant(conn, sent_lead)
    assert (lead["deal_stage"], lead["next_action_at"], lead["next_action"]) == ("demo_booked", "2026-12-15", "Call Tue 3pm")
    assert conn.execute(f"SELECT COUNT(*) FROM ({db.WAITING_REPLIES_SQL})").fetchone()[0] == 0
    stats = drafts.variant_stats(conn)["by_variant"][0]
    assert (stats["replied"], stats["interested"], stats["customers"]) == (1, 1, 0)
    with db.transaction(conn), pytest.raises(ValueError):
        db.set_deal(conn, sent_lead, "maybe")
    with db.transaction(conn), pytest.raises(ValueError):
        db.set_deal(conn, sent_lead, "interested", "next tuesday")


def test_snippets_and_brief(cfg, conn, sent_lead):
    from dataclasses import replace
    cfg = replace(cfg, product=replace(cfg.product, monthly_price="£4.99", plan_limits={"dishes": 500, "venues": 10}),
                  replies={"Setup": "Send me your menu.", "Not now": "", "Thanks": "Thanks for getting back to me."})
    got = dict(replies.snippets(cfg))
    assert got["Price"] == ("It's one fixed price of £4.99 a month, with no extra fees per site, and it covers "
                            "up to 500 dishes and 10 venues.")
    assert got["Setup"] == "Send me your menu." and "Not now" not in got and got["Thanks"]
    text = replies.brief(dict(db.get_restaurant(conn, sent_lead)),
                         [{"received_at": "2026-12-08 10:15:00", "subject": "Re: hi", "body": "How much?"}], cfg)
    assert "How much?" in text and "£4.99" in text and "Little Thai" in text and "required by law" in text


def test_replies_page_and_stage_form(conn, cfg, settings, sent_lead, monkeypatch):
    from tests.test_web import csrf
    monkeypatch.setattr("outreach.appconfig.load", lambda path: cfg)
    inbox.process(conn, [reply("Interested! Call me", Message_ID="<r3@venue>")])
    client = create_app(settings).test_client()
    page = client.get("/replies").get_data(as_text=True)
    assert "Interested! Call me" in page and "Copy brief for Claude" in page and "Paragraphs to paste" in page
    assert 'pill good">1<' in client.get("/").get_data(as_text=True).replace("\n", "")   # nav badge
    token = csrf(client)
    r = client.post(f"/restaurants/{sent_lead}/deal", data={"csrf": token, "deal_stage": "interested",
                                                            "next_action_at": "2026-12-20", "next_action": "send menu"},
                    follow_redirects=True)
    assert r.status_code == 200 and db.get_restaurant(conn, sent_lead)["deal_stage"] == "interested"
    page = client.get("/replies").get_data(as_text=True)
    assert "Nothing waiting." in page and "send menu" in page
    assert "Conversation" in client.get(f"/restaurants/{sent_lead}").get_data(as_text=True)


def test_inbox_watcher_runs_when_due(settings, conn, monkeypatch):
    from outreach.jobs import InboxWatcher, JobRunner
    runner = JobRunner(settings)
    started = []
    monkeypatch.setattr(runner, "start", lambda kind, form: started.append(kind) or 1)
    watcher = InboxWatcher(runner, settings)
    assert watcher.check() is None and started == []                  # no IMAP configured
    settings.smtp_config.parent.mkdir(parents=True, exist_ok=True)
    settings.smtp_config.write_text("SMTP_HOST=smtp.test\nSMTP_PORT=587\nSMTP_USER=me@test\nSMTP_PASS=x\n"
                                    "IMAP_HOST=imap.test\n")
    assert watcher.check() == 1 and started == ["inbox"]               # never checked: due now
    with db.transaction(conn):
        conn.execute("INSERT INTO jobs (kind, argv, status, log_path, started_at) "
                     "VALUES ('inbox', '[]', 'succeeded', '', ?)", (db.now(),))
    assert watcher.check() is None                                     # checked a moment ago
    with db.transaction(conn):
        conn.execute("UPDATE jobs SET started_at = datetime('now', '-31 minutes')")
    assert watcher.check() == 1


def test_undo_a_wrong_optout(conn, sent_lead, settings, cfg, monkeypatch):
    from tests.test_web import csrf
    monkeypatch.setattr("outreach.appconfig.load", lambda path: cfg)
    inbox.process(conn, [reply("Not interested right now, maybe in spring", Message_ID="<o1@venue>")])
    assert conn.execute("SELECT COUNT(*) FROM suppressions").fetchone()[0] == 1
    client = create_app(settings).test_client()
    assert "Read as opt-outs" in client.get("/replies").get_data(as_text=True)
    rid = conn.execute("SELECT id FROM replies").fetchone()[0]
    client.post(f"/replies/{rid}/optout", data={"csrf": csrf(client), "action": "undo"})
    assert conn.execute("SELECT COUNT(*) FROM suppressions").fetchone()[0] == 0
    assert conn.execute("SELECT outcome FROM email_sends").fetchone()[0] == "replied"
    page = client.get("/replies").get_data(as_text=True)
    assert "Read as opt-outs" not in page and "maybe in spring" in page                # now waiting for an answer
