import pytest

from outreach import db
from outreach.settings import Settings


@pytest.fixture
def settings(tmp_path, monkeypatch):
    root = tmp_path / "project"
    (root / "config").mkdir(parents=True)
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
        "SMTP_PASS=secret\nFROM_NAME=Me\nFROM_EMAIL=me@allergenie.test\n")
    return settings.smtp_config


@pytest.fixture(autouse=True)
def no_network_probe(monkeypatch):
    """The crawler's connection check: offline in tests unless a test says otherwise."""
    from outreach.scrapers import website
    monkeypatch.setattr(website, "network_ok", lambda: "")


@pytest.fixture(autouse=True)
def no_dns(monkeypatch):
    """Tests never touch real DNS: every domain receives mail unless a test says otherwise."""
    from outreach.mailer import verify
    monkeypatch.setattr(verify, "mail_hosts", lambda domain: ("ok", ["mx.test"], ""))


@pytest.fixture
def cfg():
    from outreach import appconfig
    return appconfig.parse({
        "sending": {"daily_limit": 3, "working_days": [1, 2, 3, 4, 5, 6, 7], "working_hours": ["00:00", "24:00"],
                    "min_gap_minutes": 12, "max_gap_minutes": 12, "min_sends_for_bounce_check": 4,
                    "max_bounce_rate": 0.25, "followup_after_days": [4, 7]},
        # The close and subject splits are tested on their own; elsewhere every email is s1 + demo.
        "drafts": {"sample_close_share": 0, "second_subject_share": 0},
        "qualify": {"large_chain_listings": 10, "shared_domain_rows": 5, "known_chains": ["nando's", "wagamama"],
                    "competitor_markers": ["filter by allergen"]},
    })


def qualify_all(conn, cfg):
    from outreach import qualify
    return qualify.run(conn, cfg)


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
