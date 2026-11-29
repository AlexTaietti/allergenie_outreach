import pytest

from outreach import db
from outreach.settings import Settings


@pytest.fixture
def settings(tmp_path, monkeypatch):
    root = tmp_path / "project"
    (root / "config").mkdir(parents=True)
    (root / "config" / "email_template.html").write_text(
        "<html><head><style>p{color:red}</style></head><body><p>Hello there,</p><p>Bye</p></body></html>")
    monkeypatch.setenv("OUTREACH_ROOT", str(root))
    s = Settings(root=root, db_path=root / "data" / "outreach.db")
    s.ensure_dirs()
    monkeypatch.setenv("OUTREACH_DB", str(s.db_path))
    return s


@pytest.fixture
def conn(settings):
    c = db.connect(settings.db_path)
    yield c
    c.close()


@pytest.fixture
def smtp_config(settings):
    settings.smtp_config.write_text(
        "SMTP_HOST=smtp.test\nSMTP_PORT=587\nSMTP_SECURITY=tls\nSMTP_USER=me@allergenie.test\n"
        "SMTP_PASS=secret\nFROM_NAME=Me\nFROM_EMAIL=me@allergenie.test\nSUBJECT=Hi\n")
    return settings.smtp_config


def add_restaurant(conn, n, scraped=True, **fields):
    """Insert a restaurant row; returns its primary key."""
    record = {"foodyas_url": f"https://www.foodyas.com/GB/London/{100000000 + n}/R{n}",
              "restaurant_id": str(100000000 + n), "name": f"Restaurant {n}", "city": "London"}
    record.update(fields)
    with db.transaction(conn):
        if scraped:
            email = record.pop("email", "")
            db.save_detail(conn, record)
            pk = conn.execute("SELECT id FROM restaurants WHERE foodyas_url = ?",
                              (record["foodyas_url"],)).fetchone()[0]
            if email:
                db.set_email(conn, pk, email, fields.get("email_source", "website"))
        else:
            db.add_listings(conn, [record])
            pk = conn.execute("SELECT id FROM restaurants WHERE foodyas_url = ?",
                              (record["foodyas_url"],)).fetchone()[0]
    return pk
