from datetime import datetime, timezone

import pytest

from outreach import db, drafts
from outreach.mailer import sender
from outreach.mailer.config import ConfigError, load_config
from tests.conftest import add_restaurant, qualify_all


class FakeSMTP:
    def __init__(self, fail=()):
        self.sent, self.fail = [], set(fail)

    def send_message(self, msg):
        if msg["To"] in self.fail:
            raise RuntimeError("550 no such user")
        self.sent.append(msg)
        return {}

    def ehlo(self, *a):
        pass

    def quit(self):
        pass


@pytest.fixture
def mailbox(settings, smtp_config, monkeypatch):
    fake = FakeSMTP(fail={"bad@venue.co.uk"})
    monkeypatch.setattr(sender, "make_smtp", lambda config: fake)
    return fake, load_config(settings)


def approved(conn, cfg, n, **fields):
    pk = add_restaurant(conn, n, category="Thai Restaurant", **fields)
    qualify_all(conn, cfg)
    with db.transaction(conn):
        did = drafts.save(conn, dict(db.get_restaurant(conn, pk)),
                          drafts.compose(dict(db.get_restaurant(conn, pk)), cfg), cfg)
        assert drafts.approve(conn, did, cfg) == []
    return pk, did


def test_sends_only_approved_with_gaps_and_daily_limit(conn, cfg, mailbox):
    fake, config = mailbox
    for n in range(5):
        approved(conn, cfg, n, email=f"owner{n}@venue{n}.co.uk")
    add_restaurant(conn, 9, category="Cafe", email="unapproved@cafe.co.uk")   # never approved
    sleeps = []
    result = sender.run(conn, config, cfg, sleep=sleeps.append)
    assert result["sent"] == 3                         # daily_limit = 3 in the test config
    assert [m["To"] for m in fake.sent] == ["owner0@venue0.co.uk", "owner1@venue1.co.uk", "owner2@venue2.co.uk"]
    assert sleeps == [720.0, 720.0]                    # 12-minute gaps between sends, none before the first
    msg = fake.sent[0]
    assert msg.get_content_type() == "text/plain" and msg["Subject"].startswith("Allergen info for")
    assert msg["List-Unsubscribe"] is None              # one-to-one email: opt-out line, no bulk header
    assert "http" not in msg.get_content()             # no link in a first email
    row = conn.execute("SELECT * FROM drafts WHERE email = 'owner0@venue0.co.uk'").fetchone()
    assert row["status"] == "sent" and row["message_id"] == msg["Message-ID"] and row["sent_at"]
    assert sender.sent_today(conn, cfg) == 3
    assert sender.run(conn, config, cfg, sleep=sleeps.append)["sent"] == 0   # limit reached


def test_blocks_at_the_last_moment(conn, cfg, mailbox):
    fake, config = mailbox
    _, opted_out = approved(conn, cfg, 1, email="a@one.co.uk")
    sole_pk, sole = approved(conn, cfg, 2, email="b@two.co.uk")
    with db.transaction(conn):
        db.record_outcome(conn, "a@one.co.uk", "unsubscribed")   # opt-out after approval
        db.update_restaurant(conn, sole_pk, {"business_type": "sole_trader"})
    result = sender.run(conn, config, cfg, sleep=lambda s: None)
    assert result["sent"] == 0 and fake.sent == []
    statuses = dict(conn.execute("SELECT id, status FROM drafts"))
    assert statuses[opted_out] == "blocked" and statuses[sole] == "blocked"


def test_failure_is_recorded(conn, cfg, mailbox):
    fake, config = mailbox
    _, did = approved(conn, cfg, 1, email="bad@venue.co.uk")
    assert sender.run(conn, config, cfg, sleep=lambda s: None)["failed"] == 1
    row = conn.execute("SELECT * FROM drafts WHERE id = ?", (did,)).fetchone()
    assert row["status"] == "failed" and "550" in row["error"]


def test_outside_hours_and_bounce_pause(conn, cfg, mailbox):
    fake, config = mailbox
    approved(conn, cfg, 1, email="a@one.co.uk")
    from outreach import appconfig
    closed = appconfig.parse({"sending": {"working_days": [1], "working_hours": ["09:00", "09:01"]}})
    assert sender.window(closed, datetime(2026, 6, 2, 12, 0, tzinfo=timezone.utc))[0] is False  # a Tuesday
    assert sender.run(conn, config, closed, sleep=lambda s: None)["sent"] == 0

    for n in range(4):
        with db.transaction(conn):
            conn.execute("INSERT INTO drafts (restaurant_id, kind, email, status, created_at, updated_at, sent_at) "
                         "VALUES (1, 'initial', ?, 'sent', '', '', '2026-01-01 10:00:00')", (f"x{n}@y.co.uk",))
            db.record_send(conn, f"x{n}@y.co.uk", True)
    with db.transaction(conn):
        db.record_outcome(conn, "x0@y.co.uk", "bounced")
        db.record_outcome(conn, "x1@y.co.uk", "bounced")
    assert "sending is paused" in sender.bounce_pause(conn, cfg)
    assert sender.run(conn, config, cfg, sleep=lambda s: None)["sent"] == 0


def test_followup_threads_after_the_wait(conn, cfg, mailbox):
    fake, config = mailbox
    pk, did = approved(conn, cfg, 1, email="a@one.co.uk")
    sender.run(conn, config, cfg, sleep=lambda s: None)
    first_id = fake.sent[0]["Message-ID"]
    assert drafts.run_followups(conn, cfg) == 0            # not 4 days yet
    with db.transaction(conn):
        conn.execute("UPDATE drafts SET sent_at = datetime('now', '-5 days') WHERE id = ?", (did,))
    assert drafts.run_followups(conn, cfg) == 1
    fid = conn.execute("SELECT id FROM drafts WHERE kind = 'followup'").fetchone()[0]
    with db.transaction(conn):
        assert drafts.approve(conn, fid, cfg) == []
    sender.run(conn, config, cfg, sleep=lambda s: None)
    follow = fake.sent[-1]
    assert follow["Subject"].startswith("Re: Allergen info for")
    assert follow["In-Reply-To"] == first_id and follow["References"] == first_id
    assert conn.execute(f"SELECT {db.STATE_SQL} FROM restaurants r WHERE id = ?", (pk,)).fetchone()[0] == "followed_up"


def test_dry_run_sends_and_records_nothing(conn, cfg, mailbox):
    fake, config = mailbox
    approved(conn, cfg, 1, email="a@one.co.uk")
    sender.run(conn, None, cfg, dry_run=True)
    assert fake.sent == [] and conn.execute("SELECT status FROM drafts").fetchone()[0] == "approved"


def test_mailbox_config(settings):
    with pytest.raises(ConfigError, match="created a template"):
        load_config(settings)
    assert "IMAP_HOST=" in settings.smtp_config.read_text()


def test_list_unsubscribe_header_is_opt_in(settings, smtp_config, cfg):
    from dataclasses import replace
    config = load_config(settings)
    on = replace(cfg, sending=replace(cfg.sending, list_unsubscribe_header=True))
    msg = sender.build_message(config, on, "x@venue.co.uk", "Hi", "Body")
    assert msg["List-Unsubscribe"] == "<mailto:me@allergenie.test?subject=unsubscribe>"
    assert sender.build_message(config, cfg, "x@venue.co.uk", "Hi", "Body")["List-Unsubscribe"] is None
