from email.message import EmailMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from outreach import db
from outreach.mailer import inbox
from tests.conftest import add_restaurant


def reply(body, subject="Re: Allergen info for Venue", in_reply_to="<abc@allergenie.co.uk>", sender="owner@venue.co.uk", **headers):
    m = EmailMessage()
    m["From"], m["Subject"] = sender, subject
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content(body)
    return m


def bounce(status="5.1.1", recipient="gone@venue.co.uk"):
    m = MIMEMultipart("report", report_type="delivery-status")
    m["From"], m["Subject"] = "MAILER-DAEMON@mx.example.com", "Undelivered Mail Returned to Sender"
    m.attach(MIMEText("Delivery failed."))
    m.attach(MIMEText(f"Final-Recipient: rfc822; {recipient}\nAction: failed\nStatus: {status}\n"))
    return m


IDS = {"<abc@allergenie.co.uk>": "owner@venue.co.uk"}


def test_classify():
    assert inbox.classify(reply("Sounds interesting, call me Tuesday."), IDS, set()) == ("replied", "owner@venue.co.uk")
    assert inbox.classify(reply("Please remove me from your list.\n\n> I run Allergenie"), IDS, set())[0] == "unsubscribed"
    assert inbox.classify(reply("Not interested thanks"), IDS, set())[0] == "unsubscribed"
    # opt-out words only in the quoted original don't count
    assert inbox.classify(reply("Yes please!\n\nOn Mon, Alex wrote:\n> just let me know and I won't get in touch again. unsubscribe"),
                          IDS, set())[0] == "replied"
    assert inbox.classify(reply("I'm away until Monday", subject="Automatic reply: Allergen info"), IDS, set())[0] == "auto_reply"
    assert inbox.classify(reply("hi", in_reply_to="", sender="owner@venue.co.uk"), {}, {"owner@venue.co.uk"})[0] == "replied"
    assert inbox.classify(reply("hi", in_reply_to="", sender="stranger@x.com"), {}, set()) == ("", "")


def test_bounces():
    assert inbox.classify(bounce(), {}, set()) == ("bounced", "gone@venue.co.uk")
    assert inbox.classify(bounce("4.2.2"), {}, set())[0] == "soft_bounce"


def test_process_records_and_suppresses(conn):
    pk = add_restaurant(conn, 1, email="owner@venue.co.uk")
    with db.transaction(conn):
        db.record_send(conn, "owner@venue.co.uk", True)
        db.record_send(conn, "gone@venue.co.uk", True)
        conn.execute("INSERT INTO drafts (restaurant_id, email, status, message_id, created_at, updated_at) "
                     "VALUES (?, 'owner@venue.co.uk', 'sent', '<abc@allergenie.co.uk>', '', '')", (pk,))
    counts = inbox.process(conn, [reply("Love to chat"), reply("unsubscribe"), bounce()])
    assert counts == {"replied": 1, "unsubscribed": 1, "bounced": 1}
    outcomes = dict(conn.execute("SELECT email, outcome FROM email_sends"))
    assert outcomes == {"owner@venue.co.uk": "unsubscribed", "gone@venue.co.uk": "bounced"}
    assert {e for (e,) in conn.execute("SELECT email FROM suppressions")} == {"owner@venue.co.uk", "gone@venue.co.uk"}
