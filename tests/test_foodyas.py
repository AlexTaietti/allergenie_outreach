from bs4 import BeautifulSoup

from outreach import db
from outreach.scrapers import foodyas

DETAIL = """
<html><head>
<meta property="og:description" content="Family-run pizzeria since 1990.">
</head><body>
<h1>LUIGI'S PIZZA</h1>
<span itemprop="streetAddress">1 High Street, Aberdeen</span>
<a href="tel:+441224000000">Call</a>
<a href="https://www.facebook.com/luigis">fb</a>
<a href="https://luigis.example.co.uk/">Website</a>
<img src="https://graph.facebook.com/257391867673665/picture?type=large">
<a href="https://www.instagram.com/p/abc123">post</a>
<a href="https://www.instagram.com/reel/xyz">reel</a>
<a href="https://www.instagram.com/pizzalovers_luigi/">insta</a>
<a href="mailto:noreply@facebook.com">x</a>
<a href="mailto:Ciao@Luigis.co.uk?subject=Hi">email</a>
<h2>Opening hours</h2><table><tr><td>Monday</td><td>12-10</td></tr><tr><td>Tuesday</td><td>Closed</td></tr></table>
<a href="/genre/pizza">Pizza Place</a>
</body></html>
"""

INDEX = """
<a href="/GB/Aberdeen/12345">Aberdeen</a>
<a href="/GB/Milton-Keynes/6789012">Milton Keynes</a>
<a href="/GB/cities/A/2">Next</a>
<a href="/GB/Aberdeen/12345">dup</a>
<a href="/GB/Aberdeen/257391867673665/The-Ashvale">not a city</a>
"""

LISTING = """
<a href="/GB/Aberdeen/257391867673665/The-Ashvale">The Ashvale</a>
<a href="/GB/Aberdeen/257391867673665/The-Ashvale">again</a>
<a href="/GB/Aberdeen/12345/2">page 2</a>
<a href="/GB/Aberdeen/111222333444/Caf%C3%A9-Rouge">Café</a>
"""


def soup(html):
    return BeautifulSoup(html, "html.parser")


def test_parse_detail():
    info = foodyas.parse_detail(soup(DETAIL), {"name": "Stub", "foodyas_url": "u", "city": "Aberdeen"})
    assert info["name"] == "Luigi'S Pizza"
    assert info["address"] == "1 High Street, Aberdeen"
    assert info["phone"] == "+441224000000"
    assert info["website"] == "https://luigis.example.co.uk/"
    assert info["facebook"] == "https://www.facebook.com/257391867673665/"
    assert info["instagram"] == "https://www.instagram.com/pizzalovers_luigi"
    assert info["email"] == "ciao@luigis.co.uk"
    assert info["opening_hours"] == "Monday: 12-10 | Tuesday: Closed"
    assert info["category"] == "Pizza Place"
    assert info["description"] == "Family-run pizzeria since 1990."
    assert info["city"] == "Aberdeen"


def test_parse_city_index_and_listings():
    cities = foodyas.parse_city_index(soup(INDEX))
    assert [c["name"] for c in cities] == ["Aberdeen", "Milton Keynes"]
    assert cities[0]["url"] == "https://www.foodyas.com/GB/Aberdeen/12345"

    listings = foodyas.parse_city_listings(soup(LISTING), "Aberdeen")
    assert [(l["name"], l["restaurant_id"]) for l in listings] == [
        ("The Ashvale", "257391867673665"), ("Café Rouge", "111222333444")]


def test_run_details_stores_and_marks_dead_pages(conn, monkeypatch):
    with db.transaction(conn):
        db.add_listings(conn, [
            {"foodyas_url": "https://www.foodyas.com/GB/A/111111111/Ok", "name": "Ok", "city": "A"},
            {"foodyas_url": "https://www.foodyas.com/GB/A/222222222/Gone", "name": "Gone", "city": "A"},
        ])
    monkeypatch.setattr(foodyas, "DELAY", 0)
    monkeypatch.setattr(foodyas, "get_page",
                        lambda url: soup(DETAIL) if url.endswith("/Ok") else None)
    assert foodyas.run_details(conn) == 2
    rows = {r["name"]: r for r in conn.execute("SELECT * FROM restaurants")}
    assert rows["Luigi'S Pizza"]["email_source"] == "foodyas"
    assert rows["Gone"]["detail_scraped_at"] is not None
    assert foodyas.run_details(conn) == 0  # nothing left
