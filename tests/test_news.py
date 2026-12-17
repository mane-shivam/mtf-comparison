from datetime import datetime, timezone

from scrapers import news


def item(t):
    return {"t": t, "src": "x", "url": "https://x", "at": datetime(2026, 12, 17, tzinfo=timezone.utc)}


def stocks(*pairs):
    return {s: news.names_for(s, n, set()) for s, n in pairs}


def test_a_headline_counts_only_when_its_title_names_the_company():
    st = stocks(("NAVINFLUOR", "Navin Fluorine International Limited"), ("BOSCHLTD", "Bosch Limited"),
                ("CUMMINSIND", "Cummins India Limited"), ("BSE", "BSE Limited"), ("MCX", "Multi Commodity Exchange of India Limited"),
                ("NUVAMA", "Nuvama Wealth Management Limited"), ("CDSL", "Central Depository Services (India) Limited"),
                ("INDIGO", "InterGlobe Aviation Limited"))
    titles = {
        "Navin Fluorine announces postal ballot on share split": ["NAVINFLUOR"],          # two-word short name
        "Corbin Bosch auction price and team - IPL 2027": [],                             # a cricketer
        "Bosch share price nears ₹59,000 ahead of stock split": ["BOSCHLTD"],
        "Barclays downgrades Cummins to Equal-Weight": [],                                # the US company
        "Cummins India Q3 results beat estimates": ["CUMMINSIND"],
        "Mother Agri Food makes BSE SME debut, lists at premium": [],                     # the exchange, not BSE Ltd
        "BSE shares hit record high on F&O volumes": ["BSE"],
        "Gold falls ₹1,356 on MCX": [],                                                    # commodity prices
        "Unimech shares jump as Nuvama initiates coverage": [],                           # Nuvama as the source
        "Nuvama Wealth Management Q3 profit rises 20%": ["NUVAMA"],
        "CDSL shares slip after SEBI circular": ["CDSL"],
        "IndiGo shares fall as fares drop": ["INDIGO"],                                    # brand alias
    }
    got = news.match([item(t) for t in titles], st)
    for t, want in titles.items():
        assert sorted(s for s, its in got.items() if any(i["t"] == t for i in its)) == want, t


def test_google_news_title_drops_the_source_suffix():
    xml = ("<rss><channel><item><title>Coforge shares rally - The Economic Times</title><link>https://n.example/a</link>"
           "<pubDate>Wed, 16 Dec 2026 09:00:00 GMT</pubDate><source url='https://et'>The Economic Times</source></item>"
           "<item><title>No date</title><link>https://n.example/b</link></item></channel></rss>")
    (it,) = news.parse_rss(xml)
    assert it["t"] == "Coforge shares rally" and it["src"] == "The Economic Times"
