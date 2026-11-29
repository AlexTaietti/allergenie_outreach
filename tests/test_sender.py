import email

import pytest

from outreach import db
from outreach.mailer import sender
from outreach.mailer.config import ConfigError, html_to_text, load_body, load_config
from tests.conftest import add_restaurant


class FakeSMTP:
    def __init__(self, fail=()):
        self.sent, self.fail = [], set(fail)

    def sendmail(self, frm, to, raw):
        if to[0] in self.fail:
            raise RuntimeError("550 no such user")
        self.sent.append((to[0], raw))

    def quit(self):
        pass


@pytest.fixture
def mailer(settings, smtp_config, monkeypatch):
    fake = FakeSMTP(fail={"bad@venue.com"})
    monkeypatch.setattr(sender, "make_smtp", lambda config: fake)
    monkeypatch.setattr(sender.time, "sleep", lambda s: None)
    config = load_config(settings)
    html, plain = load_body(settings)
    return fake, config, html, plain


def test_eligibility_rules(conn):
    add_restaurant(conn, 1, email="ok@venue.com")
    add_restaurant(conn, 2, email="ok@venue.com")              # shared: emailed once
    add_restaurant(conn, 3, email="sent@venue.com")
    add_restaurant(conn, 4, email="suppressed@venue.com")
    add_restaurant(conn, 5, email="dnc@venue.com")
    add_restaurant(conn, 6, email="dnc@venue.com")             # dnc on one row blocks the address
    add_restaurant(conn, 7, email="invalid@venue.com")
    add_restaurant(conn, 8, email="vendor.@sparkware.10e12c47.js")
    add_restaurant(conn, 9, email="failed@venue.com", city="Leeds")
    with db.transaction(conn):
        db.record_send(conn, "sent@venue.com", True)
        db.record_send(conn, "failed@venue.com", False, "timeout")
        db.suppress(conn, "suppressed@venue.com")
        conn.execute("UPDATE restaurants SET do_not_contact = 1 WHERE name = 'Restaurant 5'")
        db.record_verification(conn, "invalid@venue.com", "invalid", "550")

    assert [r["email"] for r in sender.pending(conn)] == ["ok@venue.com", "failed@venue.com"]
    assert [r["email"] for r in sender.pending(conn, include_invalid=True)] == [
        "ok@venue.com", "invalid@venue.com", "failed@venue.com"]
    assert [r["email"] for r in sender.pending(conn, city="leeds")] == ["failed@venue.com"]
    assert [r["email"] for r in sender.pending(conn, email_filter="OK@")] == ["ok@venue.com"]
    assert sender.count_pending(conn) == 2


def test_run_sends_and_records(conn, mailer):
    fake, config, html, plain = mailer
    add_restaurant(conn, 1, email="a@venue.com")
    add_restaurant(conn, 2, email="bad@venue.com")
    add_restaurant(conn, 3, email="c@venue.com")
    result = sender.run(conn, config, html, plain, batch=2)
    assert result == {"sent": 1, "failed": 1, "remaining": 2}
    assert [to for to, _ in fake.sent] == ["a@venue.com"]
    statuses = dict(conn.execute("SELECT email, status FROM email_sends"))
    assert statuses == {"a@venue.com": "sent", "bad@venue.com": "failed"}
    # failed addresses are retried; sent ones never are
    assert [r["email"] for r in sender.pending(conn)] == ["bad@venue.com", "c@venue.com"]


def test_dry_run_records_nothing(conn, mailer):
    fake, config, html, plain = mailer
    add_restaurant(conn, 1, email="a@venue.com")
    result = sender.run(conn, config, html, plain, dry_run=True)
    assert result["would_send"] == 1
    assert fake.sent == []
    assert conn.execute("SELECT COUNT(*) FROM email_sends").fetchone()[0] == 0


def test_message_is_multipart_with_unsubscribe(mailer):
    _, config, html, plain = mailer
    msg = email.message_from_string(sender.build_message(config, "x@venue.com", html, plain))
    assert msg.get_content_type() == "multipart/alternative"
    assert [p.get_content_type() for p in msg.get_payload()] == ["text/plain", "text/html"]
    assert msg["List-Unsubscribe"] == "<mailto:me@allergenie.test?subject=unsubscribe>"
    assert "color:red" not in msg.get_payload()[0].get_payload(decode=True).decode()


def test_missing_config_creates_template(settings):
    with pytest.raises(ConfigError, match="created a template"):
        load_config(settings)
    assert "SMTP_HOST=" in settings.smtp_config.read_text()
    with pytest.raises(ConfigError, match="Missing keys"):
        settings.smtp_config.write_text("SMTP_HOST=x\n")
        load_config(settings)


def test_legacy_config_location_is_used(settings, smtp_config):
    legacy = settings.legacy_smtp_config
    legacy.parent.mkdir()
    legacy.write_text(smtp_config.read_text().replace("SUBJECT=Hi", "SUBJECT=Legacy"))
    smtp_config.unlink()
    assert load_config(settings)["SUBJECT"] == "Legacy"


def test_html_to_text():
    assert html_to_text("<style>x{}</style><p>Hi,</p><p>Line<br>two</p>") == "Hi,\n\nLine\ntwo"
