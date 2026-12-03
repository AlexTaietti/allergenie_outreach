import json
from xml.sax.saxutils import escape

import pytest

from outreach import db, qualify
from outreach.scrapers import hygiene
from tests.conftest import add_restaurant, qualify_all


def establishment(fid, name, type_id, btype, lines, postcode, rating="5", date="2025-08-08", scheme="FHRS"):
    name, btype = escape(name), escape(btype)
    addr = "".join(f"<AddressLine{i}>{escape(l)}</AddressLine{i}>" for i, l in enumerate(lines, 1))
    return (f"<EstablishmentDetail><FHRSID>{fid}</FHRSID><BusinessName>{name}</BusinessName>"
            f"<BusinessType>{btype}</BusinessType><BusinessTypeID>{type_id}</BusinessTypeID>{addr}"
            f"<PostCode>{postcode}</PostCode><RatingValue>{rating}</RatingValue><RatingDate>{date}</RatingDate>"
            f"<LocalAuthorityCode>900</LocalAuthorityCode><LocalAuthorityName>Westminster</LocalAuthorityName>"
            f"<LocalAuthorityEmailAddress>council@westminster.gov.uk</LocalAuthorityEmailAddress>"
            f"<SchemeType>{scheme}</SchemeType><NewRatingPending>False</NewRatingPending>"
            f"<Geocode><Longitude>-0.13</Longitude><Latitude>51.51</Latitude></Geocode></EstablishmentDetail>")


def xml_file(*items):
    return ("<?xml version=\"1.0\"?><FHRSEstablishment><Header><ItemCount>%d</ItemCount></Header>"
            "<EstablishmentCollection>%s</EstablishmentCollection></FHRSEstablishment>" % (len(items), "".join(items))).encode()


FILE = xml_file(
    establishment(1, "UGLY DUMPLING", 1, "Restaurant/Cafe/Canteen", ["30 RATHBONE PLACE", "LONDON"], "W1T 1JQ"),
    establishment(2, "Khan's Restaurant", 1, "Restaurant/Cafe/Canteen", ["13-15 WESTBOURNE GROVE", "LONDON"], "W2 4UA"),
    establishment(3, "New Noodle Bar", 7844, "Takeaway/sandwich shop", ["1 NEW STREET", "LONDON"], "W1A 1AA",
                  rating="Awaiting Inspection", date=""),
    establishment(4, "Westminster Primary School", 5, "School/college/university", ["SCHOOL ROAD", "LONDON"], "SW1 1AA"),
    establishment(5, "Corner Shop", 4613, "Retailers - other", ["2 HIGH ROAD", "LONDON"], "SW1 2BB"),
    establishment(6, "The Grand", 7842, "Hotel/bed & breakfast/guest house", ["1 STRAND", "LONDON"], "WC2N 5HX"),
)


def test_parse_keeps_food_service_only_and_never_the_council_email():
    rows = hygiene.parse_file(FILE)
    assert [r["fhrs_id"] for r in rows] == [1, 2, 3, 6]
    r = rows[0]
    assert (r["address"], r["town"], r["postcode"], r["rating"]) == ("30 RATHBONE PLACE, LONDON", "LONDON", "W1T 1JQ", "5")
    assert r["normalised_name"] == "ugly dumpling" and r["latitude"] == 51.51
    assert all("council@" not in json.dumps(row) for row in rows)


def test_store_marks_businesses_that_leave_the_register(conn):
    rows = hygiene.parse_file(FILE)
    assert hygiene.store(conn, "900", rows) == {"kept": 4, "new": 4, "removed": 0}
    result = hygiene.store(conn, "900", [r for r in rows if r["fhrs_id"] != 2])
    assert result == {"kept": 3, "new": 0, "removed": 1}
    assert conn.execute("SELECT removed_at IS NOT NULL FROM hygiene WHERE fhrs_id = 2").fetchone()[0] == 1
    hygiene.store(conn, "900", rows)                          # back on the register
    assert conn.execute("SELECT removed_at FROM hygiene WHERE fhrs_id = 2").fetchone()[0] is None


class FakeResponse:
    def __init__(self, content=b"", data=None):
        self.content, self._data = content, data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class FakeSession:
    def __init__(self):
        self.calls = []

    def get(self, url, **kw):
        self.calls.append(url)
        if url.endswith("/Authorities"):
            return FakeResponse(data={"authorities": [
                {"Name": "Westminster", "LocalAuthorityIdCode": "900", "LastPublishedDate": "2026-12-02T00:41:45",
                 "FileName": "https://ratings.food.gov.uk/OpenDataFiles/FHRS900en-GB.xml"}]})
        return FakeResponse(content=FILE)


def test_run_skips_unchanged_files(conn, monkeypatch):
    monkeypatch.setattr(hygiene, "DELAY", 0)
    session = FakeSession()
    assert hygiene.run(conn, session=session)["files"] == 1
    assert hygiene.run(conn, session=session).get("files", 0) == 0      # not republished: not downloaded
    assert sum(u.endswith(".xml") for u in session.calls) == 1
    assert hygiene.run(conn, session=session, refresh=True)["files"] == 1
    with pytest.raises(SystemExit):
        hygiene.run(conn, session=session, authority="Nowhere")


def test_linking_rules(conn):
    hygiene.store(conn, "900", hygiene.parse_file(FILE))
    right = add_restaurant(conn, 1, name="Ugly Dumpling", city="London", address="30 Rathbone Place, Fitzrovia")
    wrong_branch = add_restaurant(conn, 2, name="Khan's Restaurant - Battersea", city="London",
                                  address="159 Lavender Hill, Battersea")
    no_address = add_restaurant(conn, 3, name="New Noodle Bar", city="London", address="")
    other_district = add_restaurant(conn, 4, name="The Grand", city="London", address="1 Strand, London SE1 7PB")
    result = hygiene.link(conn)
    links = dict(conn.execute("SELECT id, fhrs_id FROM restaurants"))
    assert links[right] == 1 and links[no_address] == 3
    assert links[wrong_branch] is None          # same name, different street: not linked
    assert links[other_district] is None        # postcode districts disagree
    assert result == {"linked": 2, "unmatched": 2}

    hygiene.reject_link(conn, right)            # "Not this business" sticks
    hygiene.link(conn)
    assert dict(conn.execute("SELECT id, fhrs_id FROM restaurants"))[right] is None


def test_qualify_uses_the_register(conn, cfg):
    hygiene.store(conn, "900", hygiene.parse_file(FILE))
    new = add_restaurant(conn, 1, name="New Noodle Bar", city="London", category="Noodle shop")
    hotel = add_restaurant(conn, 2, name="The Grand", city="London", address="1 Strand", category="",
                           description="Rooms and our restaurant")
    closing = add_restaurant(conn, 3, name="Ugly Dumpling", city="London", address="30 Rathbone Place",
                             category="Food stall")
    hygiene.link(conn)
    hygiene.store(conn, "900", [r for r in hygiene.parse_file(FILE) if r["fhrs_id"] != 1])   # it leaves
    qualify_all(conn, cfg)
    n, h, c = (dict(db.get_restaurant(conn, pk)) for pk in (new, hotel, closing))
    assert "+1 newly registered food business (awaiting its first hygiene inspection)" in json.loads(n["fit_reasons"])
    assert h["disqualified"] == "" and "+3 hotel with a restaurant" in json.loads(h["fit_reasons"])
    assert any(f.startswith("left the food hygiene register") for f in json.loads(c["flags"]))
    assert c["disqualified"] == ""              # flagged for a check, not excluded


def test_add_as_lead(conn, cfg):
    hygiene.store(conn, "900", hygiene.parse_file(FILE))
    pk = hygiene.add_as_lead(conn, 1)
    lead = db.get_restaurant(conn, pk)
    assert (lead["name"], lead["city"], lead["fhrs_match"], lead["foodyas_url"]) == (
        "Ugly Dumpling", "London", "added", "fhrs:1")
    assert "W1T 1JQ" in lead["address"]
    assert hygiene.add_as_lead(conn, 1) == pk               # idempotent
    hygiene.link(conn)
    assert db.get_restaurant(conn, pk)["fhrs_id"] == 1      # linker leaves added leads alone
    qualify.rescore(conn, cfg, [pk])
    assert db.get_restaurant(conn, pk)["final_score"] is not None
