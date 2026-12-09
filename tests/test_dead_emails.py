"""Dead addresses (invalid / no_mx / bounced): blocked everywhere, and replaced."""

import json

from outreach import db, drafts, replacements
from outreach.mailer import inbox, sender, verify
from outreach.mailer.verify import mail_hosts as real_mail_hosts   # before conftest's no_dns stubs it
from outreach.scrapers import website
from tests.conftest import add_restaurant, qualify_all
from tests.test_inbox import bounce
from tests import test_sender
from tests.test_sender import approved

SITE = "https://littlethai.co.uk"
mailbox = test_sender.mailbox   # fixture


def crawled(conn, emails, best, site=SITE):
    with db.transaction(conn):
        db.record_website_attempt(conn, site, emails, [], status="found", best=best)


def verified(conn, email, status):
    with db.transaction(conn):
        db.record_verification(conn, email, status, "test")


def test_dead_and_bad_reasons(conn):
    verified(conn, "a@x.co.uk", "invalid")
    verified(conn, "b@x.co.uk", "no_mx")
    verified(conn, "c@x.co.uk", "catch_all")
    with db.transaction(conn):
        db.record_outcome(conn, "d@x.co.uk", "bounced")
        db.suppress(conn, "e@x.co.uk", "manual")
    assert [db.dead_reason(conn, e) for e in ("a@x.co.uk", "B@x.co.uk", "c@x.co.uk", "d@x.co.uk", "e@x.co.uk")] \
        == ["invalid", "no_mx", "", "bounced", ""]
    assert db.bad_reason(conn, "e@x.co.uk") == "suppressed" and db.bad_reason(conn, "c@x.co.uk") == ""


def test_dead_address_is_never_drafted_or_approved(conn, cfg):
    pk = add_restaurant(conn, 1, category="Thai Restaurant", email="info@one.co.uk")
    add_restaurant(conn, 2, category="Thai Restaurant", email="info@two.co.uk")
    add_restaurant(conn, 3, category="Thai Restaurant", email="info@three.co.uk")
    qualify_all(conn, cfg)
    verified(conn, "info@one.co.uk", "invalid")
    verified(conn, "info@two.co.uk", "catch_all")         # unconfirmed: still allowed
    assert {r["email"] for r in drafts.eligible_leads(conn)} == {"info@two.co.uk", "info@three.co.uk"}

    # A draft written before verification can't be approved once the address is known dead.
    with db.transaction(conn):
        lead = dict(db.get_restaurant(conn, pk))
        did = drafts.save(conn, lead, drafts.compose(lead, cfg), cfg)
        assert drafts.approve(conn, did, cfg) == ["dead address: the mail server says this mailbox doesn't exist"]


def test_sender_blocks_dead_address_at_the_last_moment(conn, cfg, mailbox):
    fake, config = mailbox
    _, did = approved(conn, cfg, 1, email="gone@one.co.uk")
    verified(conn, "gone@one.co.uk", "no_mx")
    result = sender.run(conn, config, cfg, sleep=lambda s: None)
    assert result["sent"] == 0 and fake.sent == []
    row = conn.execute("SELECT status, error FROM drafts WHERE id = ?", (did,)).fetchone()
    assert row["status"] == "blocked" and "no mail server" in row["error"]


def test_replacement_picks_next_usable_address_and_unapproves(conn, cfg):
    pk, did = approved(conn, cfg, 1, email="info@littlethai.co.uk", website=SITE)
    crawled(conn, ["info@littlethai.co.uk", "old@littlethai.co.uk", "hello@littlethai.co.uk",
                   "someone@gmail.com"], best="info@littlethai.co.uk")
    verified(conn, "info@littlethai.co.uk", "invalid")
    verified(conn, "hello@littlethai.co.uk", "invalid")          # also dead: skipped
    with db.transaction(conn):
        db.suppress(conn, "old@littlethai.co.uk", "manual")       # suppressed: skipped
        changes = replacements.replace_address(conn, "info@littlethai.co.uk")
    assert changes == [{"restaurant_id": pk, "name": "Restaurant 1", "old": "info@littlethai.co.uk",
                        "new": "someone@gmail.com", "source": "website", "reason": "invalid"}]
    lead = db.get_restaurant(conn, pk)
    assert (lead["email"], lead["email_source"]) == ("someone@gmail.com", "website")
    draft = conn.execute("SELECT * FROM drafts WHERE id = ?", (did,)).fetchone()
    assert draft["status"] == "draft" and draft["email"] == "someone@gmail.com"   # back to review
    assert json.loads(draft["flags"])[0].startswith("Address changed: info@littlethai.co.uk was dead")
    audit = conn.execute("SELECT old_email, new_email, new_source, reason FROM email_replacements").fetchall()
    assert [tuple(a) for a in audit] == [("info@littlethai.co.uk", "someone@gmail.com", "website", "invalid")]


def dns(monkeypatch, dead=(), unknown=()):
    def fake(domain):
        if domain in dead:
            return ("dead", [], f"{domain} does not exist")
        if domain in unknown:
            return ("unknown", [], "timeout")
        return ("ok", [f"mx.{domain}"], "")
    monkeypatch.setattr(verify, "mail_hosts", fake)


def test_replacement_falls_back_to_facebook_then_clears(conn, cfg, monkeypatch):
    dns(monkeypatch, dead={"one.co.uk"})
    a = add_restaurant(conn, 1, email="dead@one.co.uk", website="https://one.co.uk")
    b = add_restaurant(conn, 2, email="dead@two.co.uk")
    with db.transaction(conn):
        db.record_fb_attempt(conn, "100000001", "owner.one@gmail.com")
    verified(conn, "dead@one.co.uk", "no_mx")
    verified(conn, "dead@two.co.uk", "invalid")
    assert replacements.run(conn, dry_run=True)[0]["new"] == "owner.one@gmail.com"
    assert db.get_restaurant(conn, a)["email"] == "dead@one.co.uk"       # dry run changed nothing
    changes = replacements.run(conn)
    assert {(c["restaurant_id"], c["new"], c["source"]) for c in changes} == {(a, "owner.one@gmail.com", "facebook"),
                                                                             (b, "", "")}
    assert db.get_restaurant(conn, b)["email"] == ""
    assert replacements.run(conn) == []                                   # nothing left to do


def test_hard_bounce_replaces_and_allows_a_new_first_email(conn, cfg):
    pk = add_restaurant(conn, 1, category="Thai Restaurant", email="gone@venue.co.uk", website="https://venue.co.uk")
    crawled(conn, ["gone@venue.co.uk", "bookings@venue.co.uk"], best="gone@venue.co.uk", site="https://venue.co.uk")
    qualify_all(conn, cfg)
    with db.transaction(conn):
        lead = dict(db.get_restaurant(conn, pk))
        did = drafts.save(conn, lead, drafts.compose(lead, cfg), cfg)
        conn.execute("UPDATE drafts SET status = 'sent', sent_at = ? WHERE id = ?", (db.now(), did))
        db.record_send(conn, "gone@venue.co.uk", True)
    counts = inbox.process(conn, [bounce()])
    assert counts == {"bounced": 1, "address_changed": 1}
    assert db.get_restaurant(conn, pk)["email"] == "bookings@venue.co.uk"
    # The first email never arrived, so the business can be drafted again at its new address.
    assert [r["email"] for r in drafts.eligible_leads(conn)] == ["bookings@venue.co.uk"]


def test_crawlers_never_write_a_known_bad_address(conn):
    pk = add_restaurant(conn, 1, website=SITE)
    verified(conn, "info@littlethai.co.uk", "invalid")
    result = {"emails": ["info@littlethai.co.uk", "hello@littlethai.co.uk"], "phones": [], "status": "found",
              "best": "info@littlethai.co.uk", "found_on": SITE, "findings": {}}
    assert website.apply_result(conn, SITE, result) == 1
    assert db.get_restaurant(conn, pk)["email"] == "hello@littlethai.co.uk"

    # Foodyas re-scrapes don't bring a dead address back either.
    with db.transaction(conn):
        db.set_email(conn, pk, "", "")
        db.save_detail(conn, {"foodyas_url": db.get_restaurant(conn, pk)["foodyas_url"], "name": "Restaurant 1",
                              "email": "info@littlethai.co.uk"})
    assert db.get_restaurant(conn, pk)["email"] == ""


class FakeVerifySMTP:
    def __init__(self, mail_code=250, rcpt_code=550, hang_up_at=None):
        self.mail_code, self.rcpt_code, self.hang_up_at = mail_code, rcpt_code, hang_up_at
        self.rcpts, self.helo, self.sender = [], None, None

    def _maybe_hang_up(self, step):
        if self.hang_up_at == step:
            raise verify.smtplib.SMTPServerDisconnected("Connection unexpectedly closed")

    def connect(self, host, port):
        pass

    def ehlo(self, name):
        self._maybe_hang_up("ehlo")
        self.helo = name

    def mail(self, sender):
        self._maybe_hang_up("mail")
        self.sender = sender
        return self.mail_code, b"sender refused" if self.mail_code != 250 else b"ok"

    def rcpt(self, addr):
        self._maybe_hang_up("rcpt" if not self.rcpts else "fake_rcpt")
        self.rcpts.append(addr)
        return self.rcpt_code, b"no such user"

    def quit(self):
        pass

    def close(self):
        pass


def use_fake(monkeypatch, **kw):
    monkeypatch.setattr(verify, "mail_hosts", lambda domain: ("ok", ["mx.test"], ""))
    fake = FakeVerifySMTP(**kw)
    monkeypatch.setattr(verify.smtplib, "SMTP", lambda timeout: fake)
    return fake


def test_verify_uses_null_sender_and_a_fixed_helo_name(monkeypatch):
    fake = use_fake(monkeypatch, rcpt_code=250)
    verify.verify_email("someone@venue.co.uk")
    assert fake.sender == "" and verify.smtplib.quoteaddr(fake.sender) == "<>"   # MAIL FROM:<>
    assert fake.helo == "verify.local"                                         # not this machine's name


def test_verify_says_where_a_server_hung_up(monkeypatch):
    use_fake(monkeypatch, hang_up_at="ehlo")
    status, detail = verify.verify_email("someone@venue.co.uk")
    assert status == "error" and detail.startswith("mx.test disconnected at EHLO")
    use_fake(monkeypatch, hang_up_at="mail")
    assert "disconnected at MAIL FROM" in verify.verify_email("someone@venue.co.uk")[1]
    # A verdict given before the hang-up still counts.
    use_fake(monkeypatch, rcpt_code=550, hang_up_at="fake_rcpt")
    assert verify.verify_email("someone@venue.co.uk")[0] == "invalid"
    use_fake(monkeypatch, rcpt_code=250, hang_up_at="fake_rcpt")
    assert verify.verify_email("someone@venue.co.uk")[0] == "catch_all"        # can't tell: allowed, with a warning


def test_verify_reports_a_refused_greeting(monkeypatch):
    def refuse(timeout):
        fake = FakeVerifySMTP()
        def connect(host, port):
            raise verify.smtplib.SMTPConnectError(554, b"Your IP is listed")
        fake.connect = connect
        return fake
    monkeypatch.setattr(verify, "mail_hosts", lambda domain: ("ok", ["mx.test"], ""))
    monkeypatch.setattr(verify.smtplib, "SMTP", refuse)
    assert verify.verify_email("someone@venue.co.uk") == ("error", "mx.test refused at connect 554: Your IP is listed")


def test_verify_checks_mail_from(monkeypatch):
    monkeypatch.setattr(verify, "mail_hosts", lambda domain: ("ok", ["mx.test"], ""))
    fake = FakeVerifySMTP(mail_code=553)
    monkeypatch.setattr(verify.smtplib, "SMTP", lambda timeout: fake)
    status, detail = verify.verify_email("someone@venue.co.uk")
    assert status == "error" and "MAIL FROM 553" in detail and fake.rcpts == []   # not "invalid"
    monkeypatch.setattr(verify.smtplib, "SMTP", lambda timeout: FakeVerifySMTP())
    assert verify.verify_email("someone@venue.co.uk")[0] == "invalid"


def test_verify_run_replaces_and_checks_the_replacement(conn, monkeypatch):
    pk = add_restaurant(conn, 1, email="info@littlethai.co.uk", website=SITE)
    crawled(conn, ["info@littlethai.co.uk", "hello@littlethai.co.uk"], best="info@littlethai.co.uk")
    results = {"info@littlethai.co.uk": ("invalid", "Rejected 550"), "hello@littlethai.co.uk": ("valid", "ok")}
    monkeypatch.setattr(verify, "verify_email", lambda e: results[e])
    monkeypatch.setattr(verify.time, "sleep", lambda s: None)
    assert verify.run(conn) == {"invalid": 1, "valid": 1}
    assert db.get_restaurant(conn, pk)["email"] == "hello@littlethai.co.uk"
    assert db.verification_status(conn, "hello@littlethai.co.uk") == "valid"


def test_review_and_lead_pages_show_address_status(conn, cfg, settings, monkeypatch):
    from tests.test_web import csrf
    from outreach.web import create_app
    monkeypatch.setattr("outreach.appconfig.load", lambda path: cfg)
    a = add_restaurant(conn, 1, category="Thai Restaurant", email="info@one.co.uk")
    b = add_restaurant(conn, 2, category="Thai Restaurant", email="info@two.co.uk")
    c = add_restaurant(conn, 3, category="Thai Restaurant", email="info@three.co.uk", website="https://three.co.uk")
    crawled(conn, ["info@three.co.uk", "hello@three.co.uk"], best="info@three.co.uk", site="https://three.co.uk")
    qualify_all(conn, cfg)
    drafts.run(conn, cfg, min_tier="C")
    verified(conn, "info@one.co.uk", "invalid")
    verified(conn, "info@two.co.uk", "catch_all")
    client = create_app(settings).test_client()
    page = client.get("/review").get_data(as_text=True)
    assert "Dead address (invalid)" in page and "Couldn&#39;t confirm this address exists (catch all" in page
    assert 'class="pill unverified"' in page
    assert "replace-dead" in client.get("/jobs").get_data(as_text=True)

    token = csrf(client)
    r = client.post(f"/restaurants/{c}/outcome", data={"csrf": token, "outcome": "bounced"}, follow_redirects=True)
    html = r.get_data(as_text=True)
    assert "Switched to hello@three.co.uk" in html and "Address changes" in html
    assert db.get_restaurant(conn, c)["email"] == "hello@three.co.uk"
    assert db.get_restaurant(conn, a)["email"] == "info@one.co.uk"   # other leads untouched
    assert db.get_restaurant(conn, b)["email"] == "info@two.co.uk"


def test_mail_hosts_tells_dead_from_unknown(monkeypatch):
    import dns.exception
    import dns.resolver

    class MX:
        def __init__(self, host, pref=10):
            self.exchange, self.preference = host + ".", pref
    zone = {("venue.co.uk", "MX"): [MX("mx2.venue.co.uk", 20), MX("mx1.venue.co.uk")],
            ("webonly.co.uk", "MX"): dns.resolver.NoAnswer, ("webonly.co.uk", "A"): ["1.2.3.4"],
            ("parked.co.uk", "MX"): dns.resolver.NoAnswer, ("parked.co.uk", "A"): dns.resolver.NoAnswer,
            ("parked.co.uk", "AAAA"): dns.resolver.NoAnswer,
            ("nomail.co.uk", "MX"): [MX("", 0)],
            ("gone.co.uk", "MX"): dns.resolver.NXDOMAIN,
            ("slow.co.uk", "MX"): dns.exception.Timeout}

    def resolve(name, rtype):
        answer = zone[(name, rtype)]
        if isinstance(answer, type) and issubclass(answer, Exception):
            raise answer()
        return answer
    monkeypatch.setattr(dns.resolver, "resolve", resolve)
    monkeypatch.setattr(verify, "_mx_cache", {})
    assert real_mail_hosts("venue.co.uk")[:2] == ("ok", ["mx1.venue.co.uk", "mx2.venue.co.uk"])
    assert real_mail_hosts("webonly.co.uk")[:2] == ("ok", ["webonly.co.uk"])      # implicit MX: mail still arrives
    assert real_mail_hosts("parked.co.uk")[0] == "dead"
    assert real_mail_hosts("nomail.co.uk") == ("dead", [], "nomail.co.uk accepts no mail (null MX)")
    assert real_mail_hosts("gone.co.uk") == ("dead", [], "gone.co.uk doesn't exist")
    assert real_mail_hosts("slow.co.uk")[0] == "unknown"                          # a timeout isn't a dead domain
    assert "slow.co.uk" not in verify._mx_cache                                    # and is asked again next time
    monkeypatch.setattr(verify, "mail_hosts", real_mail_hosts)
    assert verify.verify_email("a@slow.co.uk")[0] == "error"                       # was "no_mx" (dead) before
    assert verify.verify_email("a@gone.co.uk") == ("no_mx", "gone.co.uk doesn't exist")


def test_sender_checks_the_domain_before_a_first_email(conn, cfg, mailbox, monkeypatch):
    fake, config = mailbox
    pk, did = approved(conn, cfg, 1, name="One Cafe", email="info@onecafe-old.co.uk", website="https://onecafe.co.uk")
    _, ok_id = approved(conn, cfg, 2, email="info@two.co.uk")
    with db.transaction(conn):   # the website crawl also found a current address
        conn.execute("INSERT INTO website_attempts (url_key, website, emails, attempted_at) "
                     "VALUES ('onecafe.co.uk', 'https://onecafe.co.uk', ?, ?)",
                     ('["hello@onecafe.co.uk", "info@onecafe-old.co.uk"]', db.now()))
    looked_up = []

    def mail_hosts(domain):
        looked_up.append(domain)
        return ("dead", [], f"{domain} doesn't exist") if domain == "onecafe-old.co.uk" else ("ok", ["mx"], "")
    monkeypatch.setattr(verify, "mail_hosts", mail_hosts)
    assert sender.run(conn, config, cfg, sleep=lambda s: None)["sent"] == 1
    assert [m["To"] for m in fake.sent] == ["info@two.co.uk"]
    assert looked_up == ["onecafe-old.co.uk", "two.co.uk"]
    assert db.verification_status(conn, "info@onecafe-old.co.uk") == "no_mx"
    assert db.get_restaurant(conn, pk)["email"] == "hello@onecafe.co.uk"          # switched to the next address
    row = conn.execute("SELECT status, email FROM drafts WHERE id = ?", (did,)).fetchone()
    assert (row["status"], row["email"]) == ("draft", "hello@onecafe.co.uk")     # back in review, not sent


def test_a_failed_dns_lookup_still_sends(conn, cfg, mailbox, monkeypatch):
    fake, config = mailbox
    approved(conn, cfg, 1, email="info@one.co.uk")
    monkeypatch.setattr(verify, "mail_hosts", lambda domain: ("unknown", [], "DNS lookup failed (Timeout)"))
    assert sender.run(conn, config, cfg, sleep=lambda s: None)["sent"] == 1


def test_wrong_no_mx_results_are_undone_by_a_dns_recheck(conn, cfg, monkeypatch):
    # An older lookup marked these no_mx; DNS now says which really receive mail.
    a = add_restaurant(conn, 1, email="info@alive.co.uk", website="https://alive.co.uk")
    b = add_restaurant(conn, 2, email="info@moved.co.uk", website="https://moved.co.uk")
    c = add_restaurant(conn, 3, email="info@emailed.co.uk", website="https://emailed.co.uk")
    d = add_restaurant(conn, 4, email="info@gone.co.uk")
    crawled(conn, ["info@moved.co.uk", "hello@moved.co.uk"], best="info@moved.co.uk", site="https://moved.co.uk")
    crawled(conn, ["info@emailed.co.uk", "hi@emailed.co.uk"], best="info@emailed.co.uk", site="https://emailed.co.uk")
    for e in ("info@alive.co.uk", "info@moved.co.uk", "info@emailed.co.uk", "info@gone.co.uk", "x@slow.co.uk"):
        verified(conn, e, "no_mx")
    dns(monkeypatch, dead={"alive.co.uk", "moved.co.uk", "emailed.co.uk", "gone.co.uk"}, unknown={"slow.co.uk"})
    replacements.run(conn)
    assert [db.get_restaurant(conn, pk)["email"] for pk in (a, b, c, d)] == ["", "hello@moved.co.uk",
                                                                              "hi@emailed.co.uk", ""]
    with db.transaction(conn):
        db.record_send(conn, "hi@emailed.co.uk", True)      # the new address has been emailed: keep it

    dns(monkeypatch, dead={"gone.co.uk"}, unknown={"slow.co.uk"})
    assert replacements.recheck_no_mx(conn, dry_run=True)["alive"] == 3
    assert db.get_restaurant(conn, a)["email"] == ""                       # dry run changed nothing
    counts = replacements.recheck_no_mx(conn)
    assert counts == {"checked": 5, "alive": 3, "restored": 2, "kept": 1}
    assert [db.get_restaurant(conn, pk)["email"] for pk in (a, b, c, d)] == ["info@alive.co.uk", "info@moved.co.uk",
                                                                              "hi@emailed.co.uk", ""]
    assert db.get_restaurant(conn, b)["email_source"] == "website"
    assert {r["email"] for r in conn.execute("SELECT email FROM email_verifications WHERE status = 'no_mx'")} \
        == {"info@gone.co.uk", "x@slow.co.uk"}                            # dead and unknown stay as they were
    assert replacements.recheck_no_mx(conn)["alive"] == 0
