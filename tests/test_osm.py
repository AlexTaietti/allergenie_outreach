import pytest
import requests

from outreach import db
from outreach.scrapers import hygiene, osm
from tests.conftest import add_restaurant
from tests.test_hygiene import FILE

# A realistic Overpass "out center tags" response.
OVERPASS = {
    "version": 0.6, "osm3s": {"copyright": "The data included in this document is from www.openstreetmap.org."},
    "elements": [
        {"type": "node", "id": 101, "lat": 51.5101, "lon": -0.1301,
         "tags": {"amenity": "restaurant", "name": "Ugly Dumpling", "website": "https://uglydumpling.co.uk",
                  "phone": "+44 20 7000 0000;+44 20 7000 0001", "addr:postcode": "w1t 1jq"}},
        {"type": "way", "id": 202, "center": {"lat": 51.5103, "lon": -0.1299},
         "tags": {"amenity": "fast_food", "name": "New Noodle Bar", "contact:website": "http://newnoodle.co.uk",
                  "contact:email": "mailto:Hello@NewNoodle.co.uk"}},
        {"type": "node", "id": 303, "lat": 51.6000, "lon": -0.2000,          # far away: never matched
         "tags": {"amenity": "restaurant", "name": "Khan's Restaurant", "website": "https://khans.co.uk"}},
        {"type": "node", "id": 404, "lat": 51.5100, "lon": -0.1300,
         "tags": {"tourism": "hotel", "name": "The Grand Hotel", "website": "https://www.facebook.com/grand"}},
        {"type": "node", "id": 505, "lat": 51.5, "lon": -0.1, "tags": {"amenity": "cafe"}},   # no name
    ],
}


def test_parse_elements():
    places = {p["osm_ref"]: p for p in osm.parse_elements(OVERPASS)}
    assert set(places) == {"n101", "w202", "n303", "n404"}
    assert places["n101"]["phone"] == "+44 20 7000 0000" and places["n101"]["postcode"] == "W1T 1JQ"
    assert places["w202"]["latitude"] == 51.5103 and places["w202"]["website"] == "http://newnoodle.co.uk"
    assert places["w202"]["email"] == "hello@newnoodle.co.uk"


def test_query_and_bbox_ignore_outliers(conn):
    rows = hygiene.parse_file(FILE)
    for i, r in enumerate(rows):
        r["latitude"], r["longitude"] = 51.51 + i * 0.001, -0.13
    rows.append({**rows[0], "fhrs_id": 99, "latitude": 56.0, "longitude": -4.0})   # stray coordinates
    rows.extend({**rows[0], "fhrs_id": 1000 + i, "latitude": 51.512, "longitude": -0.131} for i in range(60))
    hygiene.store(conn, "900", rows)
    s, w, n, e = osm.bbox_for(conn, "900")
    assert n < 51.6 and w > -0.2                     # the Scottish outlier didn't stretch the box
    q = osm.build_query((s, w, n, e))
    assert q.startswith("[out:json]") and "out center tags;" in q and 'nwr["amenity"' in q and "website" in q


def test_name_similarity_and_distance():
    assert osm.name_similarity("ugly dumpling", "ugly dumpling") == 1.0
    assert osm.name_similarity("costa", "costa coffee") == 0.9
    assert osm.name_similarity("khans restaurant", "lahore kebab house") == 0.0
    assert 100 < osm.distance_m(51.5100, -0.1300, 51.5110, -0.1300) < 120


def test_match_apply_and_add_leads(conn):
    rows = hygiene.parse_file(FILE)
    coords = {1: (51.5100, -0.1300), 2: (51.5100, -0.1300), 3: (51.5100, -0.1300), 6: (51.5100, -0.1300)}
    for r in rows:
        r["latitude"], r["longitude"] = coords[r["fhrs_id"]]
    hygiene.store(conn, "900", rows)
    osm.store(conn, "900", osm.parse_elements(OVERPASS))
    assert osm.match(conn, "900") == {"matched": 3, "unmatched": 1}   # Khan's place is 10 km away
    refs = dict(conn.execute("SELECT fhrs_id, osm_ref FROM hygiene"))
    assert refs == {1: "n101", 2: None, 3: "w202", 6: "n404"}

    lead = add_restaurant(conn, 1, name="Ugly Dumpling", city="London", address="30 Rathbone Place", website="")
    hygiene.link(conn)
    assert osm.apply_to_leads(conn) == {"websites": 1, "phones": 1}
    row = db.get_restaurant(conn, lead)
    assert (row["website"], row["phone"]) == ("https://uglydumpling.co.uk", "+44 20 7000 0000")

    assert osm.add_leads(conn, "new") == 1                 # New Noodle Bar: awaiting inspection, has a website
    new = conn.execute("SELECT * FROM restaurants WHERE fhrs_id = 3").fetchone()
    assert (new["website"], new["email"], new["email_source"]) == ("http://newnoodle.co.uk", "hello@newnoodle.co.uk", "osm")
    assert osm.add_leads(conn, "all") == 0                 # the hotel's only "website" is Facebook: skipped


class Resp:
    def __init__(self, status=200, body="", data=None):
        self.status_code, self.text, self._data = status, body, data

    def json(self):
        return self._data


def test_fetch_retries_busy_servers_and_falls_back():
    import json
    calls = []

    class Session:
        def post(self, url, **kw):
            calls.append(url)
            if len(calls) == 1:
                raise requests.ConnectionError("reset")
            if len(calls) == 2:
                return Resp(200, "<html>runtime error: ... The server is probably too busy</html>")
            return Resp(200, json.dumps(OVERPASS), OVERPASS)

    waits = []
    data = osm.fetch("q", Session(), endpoints=("https://a/api", "https://b/api"), sleep=waits.append)
    assert data["elements"] and calls == ["https://a/api", "https://b/api", "https://a/api"] and waits == [30]

    class Busy:
        def post(self, url, **kw):
            return Resp(200, "<p>The data is made available under ODbL.</p><p>Error : runtime error: "
                             "The server is probably too busy to handle your request.</p>")
    with pytest.raises(osm.OverpassBusy, match=r"^https://a/api: runtime error: The server is probably too busy"):
        osm.fetch("q", Busy(), endpoints=("https://a/api",), retries=1, sleep=lambda s: None)
    with pytest.raises(osm.OverpassBusy):
        class Down:
            def post(self, url, **kw):
                return Resp(504, "Gateway Timeout")
        osm.fetch("q", Down(), endpoints=("https://a/api",), retries=2, sleep=lambda s: None)


def test_run_fetches_each_council_once_a_month(conn):
    import json
    rows = hygiene.parse_file(FILE)
    for r in rows:
        r["latitude"], r["longitude"] = 51.5100, -0.1300
    hygiene.store(conn, "900", rows)

    class Session:
        posts = 0

        def post(self, url, **kw):
            Session.posts += 1
            return Resp(200, json.dumps(OVERPASS), OVERPASS)

    result = osm.run(conn, session=Session(), sleep=lambda s: None)
    assert result["places"] == 4 and result["matched"] == 3
    osm.run(conn, session=Session(), sleep=lambda s: None)
    assert Session.posts == 1                               # fetched within 30 days: skipped
    osm.run(conn, session=Session(), sleep=lambda s: None, refresh=True)
    assert Session.posts == 2
    with pytest.raises(SystemExit):
        osm.run(conn, session=Session(), authority="Nowhere", sleep=lambda s: None)
