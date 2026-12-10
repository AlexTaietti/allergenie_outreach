"""Filling in contact forms: field matching, and a real browser run when one is available."""

import http.server
import json
import os
import threading

import pytest

from outreach import db, drafts, formfill
from outreach.scrapers import website
from tests.conftest import add_restaurant, qualify_all


def field(i, label, tag="input", type="text", visible=True, required=False, value="", maxlength=0):
    return {"i": i, "tag": tag, "type": type, "label": label, "visible": visible, "required": required,
            "value": value, "maxlength": maxlength}


VALUES = {"name": "Alex Taietti", "first_name": "Alex", "last_name": "Taietti", "email": "alex@allergenie.co.uk",
          "phone": "", "company": "Allergenie", "website": "https://allergenie.co.uk",
          "subject": "Allergen info for Little Thai", "message": "Hi Little Thai team, …"}


def test_fields_are_matched_and_the_rest_left_for_a_person():
    fields = [
        field(0, "First name | fname"), field(1, "Surname"), field(2, "Your Email | your-email", type="email"),
        field(3, "Phone number", type="tel", required=True), field(4, "Company name"),
        field(5, "Subject"), field(6, "How did you hear about us?", tag="select", required=True),
        field(7, "Date of event", type="date", required=True), field(8, "I agree to the privacy policy",
                                                                       type="checkbox", required=True),
        field(9, "Your message", tag="textarea"), field(10, "website | url", visible=False),   # honeypot
        field(11, "", type="hidden"), field(12, "Your name", value="already typed"),
    ]
    p = formfill.plan(fields, VALUES)
    assert [(i, what) for i, what, _ in p.fill] == [(0, "first_name"), (1, "last_name"), (2, "email"),
                                                    (4, "company"), (5, "subject"), (9, "message")]
    assert p.left == ["required: Phone number (no phone set in config/outreach.toml [sender])",
                      "required: How did you hear about us?", "required: Date of event",
                      "required: I agree to the privacy policy"]
    assert p.warnings == []


def test_message_too_long_and_no_message_box():
    p = formfill.plan([field(0, "Message", tag="textarea", maxlength=10)], VALUES)
    assert "takes 10 characters" in p.warnings[0]
    assert formfill.plan([field(0, "Name")], VALUES).warnings == [
        "no message box found: paste the message yourself (Copy message)"]


@pytest.mark.parametrize("text,found", [
    ("Please do not use this form for sales enquiries.", True),
    ("No marketing calls or emails please.", True),
    ("No marketing emails will be sent to you without consent.", False),
    ("Privacy policy. We don't send marketing emails.", False),
    ("Please don't send sales emails.", True),
    ("No sales calls please.", True),
    ("We do not accept unsolicited proposals.", True),
    ("This form is not for marketing or recruitment.", True),
    ("We will never send you marketing emails without your consent.", False),
    ("We do not sell your data to marketing companies.", False),
    ("Sales enquiries: sales@venue.co.uk", False),
])
def test_no_sales_notices(text, found):
    assert bool(website.findings_for([f"<p>{text}</p>"])["no_sales"]) is found


def test_no_sales_leads_are_flagged_and_left_out_of_form_messages(conn, cfg):
    pk = add_restaurant(conn, 1, category="Thai Restaurant", website="https://a.co.uk")
    with db.transaction(conn):
        db.record_website_attempt(conn, "https://a.co.uk", [], [], status="no email on site",
                                  findings={"allergen": "none", "contact_form": "https://a.co.uk/contact",
                                            "no_sales": "Please do not use this form for sales enquiries"})
        conn.execute("UPDATE restaurants SET contact_form = 'https://a.co.uk/contact' WHERE id = ?", (pk,))
    qualify_all(conn, cfg)
    assert "website asks for no sales messages" in db.get_restaurant(conn, pk)["flags"]
    assert drafts.form_leads(conn, min_tier="C") == []


PAGE = """<!doctype html><html><body><h1>Contact us</h1>
<form id="contact" class="wpcf7-form">
  <label for="n">Your name</label><input id="n" name="your-name" required>
  <label>Email <input type="email" name="your-email" required></label>
  <input name="website" style="display:none">
  <label for="s">How did you hear about us?</label><select id="s"><option>-</option><option>Google</option></select>
  <label><input type="checkbox" id="ok" required> I agree to the privacy policy</label>
  <label for="m">Your message</label><textarea id="m" name="your-message"></textarea>
  <button type="submit">Send</button>
</form>
<script>
  // Stands in for the person: once the message is filled in, tick the box and click Send.
  const t = setInterval(() => {
    if (document.getElementById('m').value) {
      clearInterval(t);
      setTimeout(() => { document.getElementById('ok').click(); document.querySelector('button').click(); }, 500);
    }
  }, 200);
  document.getElementById('contact').addEventListener('submit', e => {
    e.preventDefault();
    const f = e.target;
    fetch('/got', {method: 'POST', body: JSON.stringify({
      name: f['your-name'].value, email: f['your-email'].value, honeypot: f.website.value,
      message: f['your-message'].value})});
    document.body.innerHTML = '<p>Thanks for your message!</p>';
  });
</script></body></html>"""


LAZY_CAPTCHA = """<!doctype html><html><body><form class="contact">
  <label>Email <input type="email" name="email"></label><label>Message <textarea name="message"></textarea></label>
  <button type="submit">Send</button></form>
<script>
  // Like Ajab Gajab's: the CAPTCHA only loads a while after the form is first used.
  document.querySelector('textarea').addEventListener('input', () => setTimeout(() => {
    if (document.querySelector('.g-recaptcha')) return;
    const c = document.createElement('div'); c.className = 'g-recaptcha';
    document.querySelector('form').appendChild(c);
  }, 2500), {once: true});
</script></body></html>"""


@pytest.fixture
def form_site():
    got = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()

        def do_GET(self):
            body = (LAZY_CAPTCHA if self.path == "/lazy" else PAGE).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", got
    server.shutdown()


def test_fill_in_a_real_form_and_record_the_send(conn, cfg, form_site, tmp_path):
    pytest.importorskip("playwright.sync_api")
    url, got = form_site
    url += "/contact"
    pk = add_restaurant(conn, 1, category="Thai Restaurant", name="Little Thai", website="https://littlethai.co.uk")
    with db.transaction(conn):
        conn.execute("UPDATE restaurants SET contact_form = ? WHERE id = ?", (url, pk))
        lead = dict(db.get_restaurant(conn, pk))
        did = drafts.save(conn, lead, drafts.compose_form(lead, cfg), cfg, kind="form", email="")
    try:
        outcome = formfill.run(conn, cfg, did, profile_dir=tmp_path / "profile", headless=True,
                               executable_path=os.environ.get("OUTREACH_TEST_CHROMIUM"), wait_minutes=0.15)
    except Exception as exc:  # noqa: BLE001 — no browser installed here
        if "Executable doesn't exist" in str(exc) or "playwright install" in str(exc):
            pytest.skip("no Chromium for Playwright")
        raise
    assert outcome == "sent"
    body = conn.execute("SELECT body FROM drafts WHERE id = ?", (did,)).fetchone()[0]
    assert got == [{"name": cfg.sender.name, "email": cfg.sender.email, "honeypot": "", "message": body}]
    assert conn.execute("SELECT status FROM drafts WHERE id = ?", (did,)).fetchone()[0] == "sent"


def test_a_captcha_that_loads_late_is_pointed_out(conn, cfg, form_site, tmp_path, caplog):
    pytest.importorskip("playwright.sync_api")
    url, _ = form_site
    pk = add_restaurant(conn, 1, category="Thai Restaurant", name="Ajab Gajab", website="https://ajab.co.uk")
    with db.transaction(conn):
        conn.execute("UPDATE restaurants SET contact_form = ? WHERE id = ?", (url + "/lazy", pk))
        lead = dict(db.get_restaurant(conn, pk))
        did = drafts.save(conn, lead, drafts.compose_form(lead, cfg), cfg, kind="form", email="")
    caplog.set_level("INFO", logger="outreach.formfill")
    try:
        outcome = formfill.run(conn, cfg, did, profile_dir=tmp_path / "profile", headless=True,
                               executable_path=os.environ.get("OUTREACH_TEST_CHROMIUM"), wait_minutes=0.1)
    except Exception as exc:  # noqa: BLE001 — no browser installed here
        if "Executable doesn't exist" in str(exc) or "playwright install" in str(exc):
            pytest.skip("no Chromium for Playwright")
        raise
    assert outcome == "filled"                                   # nobody clicked Send
    assert "a CAPTCHA has appeared now the form's been used" in caplog.text
