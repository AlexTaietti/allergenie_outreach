import pytest

from outreach import text


@pytest.mark.parametrize("email, problem", [
    ("info@venue.co.uk", ""),
    ("chef.mario@gmail.com", ""),                      # personal-looking addresses are kept
    ("example@email.co.uk", "placeholder"),
    ("admin@gmail.com", "placeholder"),
    ("orders@justorderonline.co.uk", "platform address"),
    ("support@zpos.co.uk", "platform address"),
    ("animalsfarmed@theguardian.com", "platform address"),
    ("jobs@venue.co.uk", "jobs@ is not a business contact"),
    ("press@venue.co.uk", "press@ is not a business contact"),
    ("privacy@venue.co.uk", "privacy@ is not a business contact"),
    ("noreply@venue.co.uk", "noreply@ is not a business contact"),
    ("franchise@venue.co.uk", "franchise@ is not a business contact"),
    ("605a7b@sentry-next.wixpress.com", "tracking/library junk"),
    ("logo@2x.png", "file name, not an address"),
    ("vendor.@sparkware.10e12c47.js", "malformed"),
    ("hello%40venue.com", "encoded junk"),
])
def test_email_problem(email, problem):
    assert text.email_problem(email) == problem


def test_greeting_name_cleaning():
    assert text.greeting_name("Mama'S Kitchen Ltd - Best Food | Order Now", "Leeds") == ("Mama's Kitchen", False)
    assert text.greeting_name("Pho Viet (Official) London")[0] == "Pho Viet"
    assert text.greeting_name("مطعم Al Amir_Grill")[0] == "Al Amir Grill"
    assert text.greeting_name("Sushi 🍣 Bar, Soho")[0] == "Sushi Bar"
    # reads oddly → flagged for review
    assert text.greeting_name("Turkish Restaurant Peterborough", "Peterborough") == ("Turkish Restaurant", True)
    assert text.greeting_name("BURGER SHACK 2")[1] is True


def test_normalise_name_for_dedupe():
    assert text.normalise_name("The Ugly Dumpling Ltd - Soho") == "ugly dumpling"
    assert text.normalise_name("Nando's Brixton", "London") == "nandos brixton"
    assert text.normalise_name("Café Rouge Leeds", "Leeds") == "cafe rouge"
    assert text.is_generic_name(text.normalise_name("The Cafe"))
    assert not text.is_generic_name("red lion")


@pytest.mark.parametrize("raw, clean", [
    ("http://venue.co.uk/,", "http://venue.co.uk/"),
    ("venue.co.uk", "https://venue.co.uk"),
    ("https://www.facebook.com/venue", ""),
    ("http://linktr.ee/venue", ""),
    ("https://deliveroo.co.uk/menu/london/venue", ""),
    ("https://editor.wix.com/html/editor", ""),
    ("https://youtu.be/xyz", ""),
    ("https://t.co/AbC123", ""),
    ("http://bit.ly/plan-b", ""),
    ("https://spr.ly/6011abc", ""),
    ("https://www.bitly-burgers.co.uk", "https://www.bitly-burgers.co.uk"),
    ("http://[broken", ""),
    ("", ""),
])
def test_clean_website(raw, clean):
    assert text.clean_website(raw) == clean


def test_domain_match_and_personal_addresses():
    assert text.domain_matches_business("info@uglydumpling.co.uk", "Ugly Dumpling")
    assert text.domain_matches_business("hi@shop.example.com", "Whatever", "https://www.example.com")
    assert not text.domain_matches_business("info@zpos-agency.co.uk", "Ugly Dumpling")
    assert not text.domain_matches_business("x@t.co", "The Red Lion")   # one-letter stem matches nothing
    assert text.domain_matches_business("mario1972@gmail.com", "Ugly Dumpling")  # free mail is exempt
    assert text.personal_looking("mario1972@gmail.com", "Ugly Dumpling")
    assert not text.personal_looking("uglydumplingldn@gmail.com", "Ugly Dumpling")
    assert not text.personal_looking("info@uglydumpling.co.uk", "Ugly Dumpling")
