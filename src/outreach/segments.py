"""Business segments: who a lead is, for scoring and for the email's opening line.

Every sentence names allergens only by the 14 main allergen names (celery, gluten,
crustaceans, eggs, fish, lupin, milk, molluscs, mustard, nuts, peanuts, sesame, soya,
sulphites): the app filters by those, so emails must never suggest guests can filter
by a specific ingredient such as walnuts or pine nuts.

Matching order matters: category first, then name, then description — otherwise a
pub whose description mentions cake would get the bakery sentence.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

ALLERGENS_14 = ("celery", "gluten", "crustaceans", "eggs", "fish", "lupin", "milk", "molluscs",
                "mustard", "nuts", "peanuts", "sesame", "soya", "sulphites")


@dataclass(frozen=True)
class Segment:
    key: str
    noun: str            # "a digital allergen menu for {noun}"
    sentence: str        # one sentence about where allergens hide for this business type
    pattern: re.Pattern
    hidden_allergens: bool = True  # +2 fit: a cuisine with many hidden allergens


def _p(words: str) -> re.Pattern:
    return re.compile(rf"\b({words})\b", re.I)


# Cuisines and specialist types, checked in order.
CUISINES = [
    Segment("indian", "Indian and Pakistani restaurants",
            "Curries and marinades often hide nuts, milk, mustard and celery, which guests can't see on the plate.",
            _p(r"indian|pakistani|bangladeshi|nepalese|nepali|sri lankan|punjabi|gujarati|curry|curries|tandoori?|"
               r"balti|biryani|desi")),
    Segment("middle_eastern", "Lebanese and Middle Eastern restaurants",
            "Hummus, tahini and pastries bring sesame, nuts and gluten into a lot of dishes that look simple.",
            _p(r"lebanese|middle eastern|syrian|persian|iranian|iraqi|levantine|palestinian|israeli|jordanian|"
               r"falafel|shawarma|shawerma|mezze|meze|arabic|yemeni|moroccan")),
    Segment("turkish", "Turkish restaurants and grills",
            "Breads, yoghurt sauces, tahini and pastries mean gluten, milk, sesame and nuts turn up across the menu.",
            _p(r"turkish|kurdish|ocakbasi|ocakbaşı|kebabs?|doner|döner|pide|lahmacun|baklava")),
    Segment("greek", "Greek and Cypriot restaurants",
            "Tzatziki, halloumi, filo pastry and tahini put milk, gluten and sesame into many dishes.",
            _p(r"greek|cypriot|souvlaki|gyros?|taverna")),
    Segment("japanese", "Japanese restaurants",
            "Soy sauce, miso and tempura batter bring soya and gluten into most dishes, alongside fish, "
            "crustaceans and sesame.",
            _p(r"japanese|sushi|ramen|izakaya|udon|teriyaki|bento|yakitori|katsu")),
    Segment("chinese", "Chinese restaurants",
            "Soy, oyster and sesame-based sauces put soya, gluten, molluscs and sesame into many dishes that look plain.",
            _p(r"chinese|cantonese|szechuan|sichuan|dim sum|hong kong|peking|hunan|dumplings?|noodle bar")),
    Segment("thai", "Thai restaurants",
            "Fish sauce, shrimp paste and peanuts mean fish, crustaceans and peanuts are in far more dishes "
            "than guests expect.",
            _p(r"thai")),
    Segment("vietnamese", "Vietnamese restaurants",
            "Fish sauce, peanut toppings and soy-based dips put fish, peanuts and soya into many dishes.",
            _p(r"vietnamese|pho|banh mi|bánh mì")),
    Segment("korean", "Korean restaurants",
            "Gochujang, soy sauce and sesame oil bring soya, gluten and sesame into most dishes, and kimchi "
            "often contains fish or crustaceans.",
            _p(r"korean|bibimbap|kimchi")),
    Segment("southeast_asian", "Southeast Asian restaurants",
            "Satay, sambal and curry pastes often contain peanuts, crustaceans, fish and soya.",
            _p(r"malaysian|indonesian|singaporean|filipino|burmese|cambodian|laotian|asian fusion|pan[- ]asian|"
               r"south ?east asian")),
    Segment("african", "African restaurants",
            "Peanut stews, egusi and spice blends mean peanuts, fish and crustaceans turn up in dishes where "
            "guests don't expect them.",
            _p(r"african|nigerian|ghanaian|ethiopian|eritrean|somali|senegalese|sudanese|kenyan|ugandan|"
               r"congolese|cameroonian|jollof")),
    Segment("caribbean", "Caribbean restaurants",
            "Patties, seasonings and saltfish dishes bring gluten, celery and fish into dishes where guests "
            "don't expect them.",
            _p(r"caribbean|jamaican|trinidadian|barbadian|bajan|west indian|jerk")),
    Segment("georgian", "Georgian restaurants",
            "Nut sauces, cheese breads and dumplings put nuts, milk, eggs and gluten into many dishes.",
            _p(r"georgian|khachapuri|khinkali")),
    Segment("bakery", "bakeries and patisseries",
            "Gluten, eggs, milk, nuts and sesame can turn up right across a counter range, often in small "
            "amounts that aren't obvious.",
            _p(r"bakery|bakeries|bakehouse|bake house|baker|bakers|patisserie|pâtisserie|patisseries|cakes?|"
               r"cupcakes?|cake shop|cake designer|celebration cakes|brownies|doughnuts?|donuts?|"
               r"confectioner|cookies")),
    Segment("desserts", "dessert parlours and ice cream shops",
            "Toppings, sauces and bases often share nuts, peanuts, milk, eggs and gluten across the whole menu.",
            _p(r"desserts?|ice cream|ice-cream|gelato|gelateria|waffles?|crepes?|crêpes?|creperie|frozen yogh?urt|"
               r"milkshakes?|sweet shop|dessert parlou?r")),
    Segment("italian", "Italian restaurants",
            "Pasta, cheese and fresh egg doughs bring gluten, milk and eggs into most of the menu, and sauces "
            "often add celery or nuts.",
            _p(r"italian|trattoria|osteria|pizzeria|pizzas?|pasta"), hidden_allergens=False),
    Segment("pub", "pubs",
            "Gravies, batters and sauces often hide gluten, celery, mustard and milk in classic pub dishes.",
            _p(r"pub|gastropub|gastro pub|tavern|inn|alehouse|ale house"), hidden_allergens=False),
]

# Hotels: matched on category or name only (a restaurant's description often mentions
# a nearby hotel), after cuisines and before the other fallbacks.
HOTEL = Segment("hotel", "hotels with restaurants",
                "Breakfast, restaurant, bar and event menus each carry their own allergens, and keeping every one "
                "accurate across a busy team is hard.",
                _p(r"hotels?|resorts?"), hidden_allergens=False)

# Fallbacks when no cuisine matched, by business type.
FALLBACKS = [
    Segment("street_food", "street food traders",
            "Changing menus and shared prep spaces make it hard to keep track of the 14 allergens across every dish.",
            _p(r"street food|food truck|food van|food stand|food stall|market stall|pop[- ]?up|catering van"),
            hidden_allergens=False),
    Segment("cafe", "cafés",
            "Breads, bakes and milk alternatives mean gluten, milk, nuts, soya and sesame are on almost every counter.",
            _p(r"cafe|café|caffe|coffee|tea room|tearoom|tea house|brunch|breakfast|sandwich|deli|juice bar"),
            hidden_allergens=False),
    Segment("caterer", "caterers",
            "Event menus change with every booking, so it's hard to keep the 14 allergens accurate for every dish.",
            _p(r"caterers?|catering"), hidden_allergens=False),
]
DEFAULT = Segment("restaurant", "independent restaurants",
                  "Sauces, dressings and garnishes are where most of the 14 allergens hide, and guests can't see "
                  "them on the plate.", _p(r"$^"), hidden_allergens=False)

BY_KEY = {s.key: s for s in CUISINES + [HOTEL] + FALLBACKS + [DEFAULT]}


def detect(category: str = "", name: str = "", description: str = "") -> Segment:
    """Category first, then name, then description; fall back by business type."""
    for field in (category, name, description):
        for seg in CUISINES:
            if field and seg.pattern.search(field):
                return seg
    if any(f and HOTEL.pattern.search(f) for f in (category, name)):
        return HOTEL
    for field in (category, name, description):
        for seg in FALLBACKS:
            if field and seg.pattern.search(field):
                return seg
    return DEFAULT
