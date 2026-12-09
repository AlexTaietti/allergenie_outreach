"""Companies House lookups, with a fake API (no network)."""

import json

import pytest

from outreach import companies_house as ch
from outreach import db
from outreach.web import create_app
from tests.conftest import add_restaurant, qualify_all
from tests.test_web import csrf


class FakeClient:
    def __init__(self, companies, officers=None):
        self.companies, self.officers, self.calls = companies, officers or {}, []

    def get(self, path, **params):
        self.calls.append((path, params))
        if path == "/search/companies":
            return {"items": self.companies}
        number = path.split("/")[2]
        return {"items": self.officers.get(number, [])}


def company(title, number="01234567", postcode="E1 6AN", locality="London", status="active", kind="ltd", **kw):
    return {"title": title, "company_number": number, "company_status": status, "company_type": kind,
            "address": {"postal_code": postcode, "locality": locality}, **kw}


def test_names_and_postcodes():
    assert ch.company_key("The Spice Hut Ltd.") == ch.company_key("SPICE HUT LIMITED") == "spice hut"
    assert ch.company_key("Fish & Chips") == "fish and chips"
    assert ch.outward("12 Brick Lane, London E1 6RF") == "E1"
    assert ch.person_name("SMITH, John Andrew") == "John Smith"
    assert ch.person_name("O'NEILL, Mary") == "Mary O'Neill"


def test_match_is_strict():
    lead = {"name": "Spice Hut", "normalised_name": "spice hut", "address": "1 Brick Lane, E1 6RF", "city": "London"}
    assert ch.match(lead, [company("SPICE HUT LTD", postcode="E1 7AA")])[0] == "matched"        # same district
    assert ch.match(lead, [company("SPICE HUT LTD", postcode="M1 1AA", locality="Manchester")])[0] == "possible"
    assert ch.match(lead, [company("SPICE HUT LTD", postcode="M1 1AA", locality="Manchester"),
                           company("SPICE HUT LIMITED", "2", postcode="B1 1AA", locality="Birmingham")])[0] == "none"
    assert ch.match(lead, [company("SPICE HUT EXPRESS LTD")])[0] == "none"                     # not the same name
    found = ch.match(lead, [company("SPICE HUT LTD", "1", status="dissolved"), company("SPICE HUT LTD", "2")])
    assert found == ("matched", company("SPICE HUT LTD", "2"))                                 # the active one


def test_run_sets_business_type_and_flags(conn, cfg, settings):
    lead = add_restaurant(conn, 1, name="Spice Hut", category="Indian Restaurant", email="info@spicehut.co.uk",
                          address="1 Brick Lane, London E1 6RF")
    closed = add_restaurant(conn, 2, name="Old Grill", category="Grill", email="info@oldgrill.co.uk",
                            address="5 High Street, London E2 7AA")
    qualify_all(conn, cfg)
    with db.transaction(conn):
        conn.execute("UPDATE restaurants SET fit_tier = 'A'")
    assert {r["id"] for r in ch.targets(conn)} == {lead, closed}

    officers = {"01234567": [{"name": "PATEL, Ravi", "officer_role": "director"},
                             {"name": "PATEL, Old", "officer_role": "director", "resigned_on": "2020-01-01"},
                             {"name": "SECRETARY, Some", "officer_role": "secretary"}]}

    class PerLead(FakeClient):
        def get(self, path, **params):
            if path == "/search/companies":
                return {"items": [company("SPICE HUT LTD")] if params["q"] == "Spice Hut" else
                        [company("OLD GRILL LIMITED", "7654321", postcode="E2 7AA", status="dissolved",
                                 date_of_cessation="2025-03-01")]}
            return super().get(path, **params)
    counts = ch.run(conn, settings, client=PerLead([], officers))
    assert (counts["matched"], counts["corporate"]) == (2, 2)
    assert db.get_restaurant(conn, lead)["business_type"] == "corporate"
    assert ch.for_lead(conn, lead)["directors"] == ["Ravi Patel"]
    assert ch.targets(conn) == []                                          # done: not looked up again

    qualify_all(conn, cfg)
    flags = json.loads(db.get_restaurant(conn, lead)["flags"])
    assert "PECR: business type unknown" not in flags
    assert any(f.startswith("Companies House director: Ravi Patel") for f in flags)
    assert any("OLD GRILL LIMITED is dissolved (since 2025-03-01)" in f
               for f in json.loads(db.get_restaurant(conn, closed)["flags"]))

    client = create_app(settings).test_client()
    page = client.get(f"/restaurants/{lead}").get_data(as_text=True)
    assert "SPICE HUT LTD" in page and "Ravi Patel" in page
    client.post(f"/restaurants/{lead}/contact", data={"csrf": csrf(client), "contact_name": "Ravi Patel"})
    r = db.get_restaurant(conn, lead)
    assert r["contact_name"] == "Ravi Patel"
    assert not any(f.startswith("Companies House director") for f in json.loads(r["flags"]))


def test_no_match_changes_nothing_and_no_key_explains(conn, cfg, settings, monkeypatch):
    lead = add_restaurant(conn, 1, name="Tiny Cafe", category="Cafe", email="hi@tinycafe.co.uk")
    qualify_all(conn, cfg)
    with db.transaction(conn):
        conn.execute("UPDATE restaurants SET fit_tier = 'A'")
    ch.run(conn, settings, client=FakeClient([company("SOMETHING ELSE LTD")]))
    assert ch.for_lead(conn, lead)["status"] == "none"
    assert db.get_restaurant(conn, lead)["business_type"] == "unknown"     # absence proves nothing
    monkeypatch.delenv("COMPANIES_HOUSE_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="companies_house.txt"):
        ch.run(conn, settings, recheck=True)
    (settings.config_dir / "companies_house.txt").write_text("# my key\nabc123\n")
    assert ch.api_key(settings) == "abc123"
