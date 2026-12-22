import json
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


def test_telegram_posts_become_headlines_back_to_the_last_run():
    from datetime import timedelta

    def page(posts):
        return "".join(
            f'<div class="tgme_widget_message_wrap js-widget_message_wrap"><div class="tgme_widget_message" data-post="Ch/{n}">'
            f'<div class="tgme_widget_message_text js-message_text" dir="auto">{t}<br/>More detail</div>'
            f'<a class="tgme_widget_message_date"><time datetime="{at}" class="time"></time></a></div></div>' for n, t, at in posts)

    pages = {
        "https://t.me/s/Ch": page([(10, "TMC TRANSFORMERS: CO RECEIVES ₹106 CR LOI", "2026-12-17T12:20:00+00:00"),
                                   (11, "SHAILY ENGINEERING PLASTICS: CO SIGNS PACT &amp; MORE", "2026-12-17T12:25:00+00:00")]),
        "https://t.me/s/Ch?before=10": page([(8, "OLD: NOT NEEDED", "2026-12-17T10:00:00+00:00"),
                                              (9, "PIDILITE INDUSTRIES: CO TO HOLD INVESTOR MEET", "2026-12-17T12:05:00+00:00")]),
    }

    class S:
        def get(self, url):
            return type("R", (), {"text": pages.get(url, "")})()

    since = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
    got = news.read_telegram(S(), "Ch", "RedBox India", since)
    assert sorted(g["t"] for g in got) == ["PIDILITE INDUSTRIES: CO TO HOLD INVESTOR MEET", "SHAILY ENGINEERING PLASTICS: CO SIGNS PACT & MORE",
                                           "TMC TRANSFORMERS: CO RECEIVES ₹106 CR LOI"]  # older page read; nothing before `since`
    assert {g["url"] for g in got} >= {"https://t.me/Ch/11"} and all(g["src"] == "RedBox India" for g in got)
    st = {"SHAILY": news.names_for("SHAILY", "Shaily Engineering Plastics Limited", set())}
    assert list(news.match(got, st)) == ["SHAILY"]
    assert since - timedelta(hours=1) < got[0]["at"]


def test_redbox_is_retried_and_its_status_recorded(tmp_path, monkeypatch):
    calls = {"n": 0}

    class S:
        def __init__(self, *a, **k):
            pass

        def get(self, url):
            if "t.me" in url and "Indiaredboxglobal" in url:
                calls["n"] += 1
                return type("R", (), {"text": ""})()  # empty page: blocked or layout changed
            return type("R", (), {"text": "<rss></rss>"})()

    for name in ("OUT", "NEW"):
        monkeypatch.setattr(news, name, tmp_path / name)
    monkeypatch.setattr(news, "PoliteSession", S)
    monkeypatch.setattr(news.time, "sleep", lambda _: None)
    news.main(datetime(2026, 12, 17, 6, 30, tzinfo=timezone.utc), fast=True)
    assert calls["n"] == 3  # required source: three tries
    src = json.loads((tmp_path / "OUT").read_text())["sources"]
    assert src["RedBox India"]["error"] == "ValueError" and not src["RedBox India"].get("fetchedAt")
    assert src["Mint"]["fetchedAt"] and src["Mint"]["error"] is None


def test_the_same_story_from_several_outlets_is_one_entry():
    names = news.names_for("ATHERENERG", "Ather Energy Limited", set())
    x = lambda i, t, src, at: {"id": i, "t": t, "src": src, "url": f"https://{src}/{i}", "at": at}
    got = news.stories([
        x("a", "JPMorgan Raises Ather Energy Target 36% to Rs 2,510, Backs Stock", "CNBC-TV18", "2026-12-17T05:00:00Z"),
        x("b", "Ather Energy Ltd Hits ₹2,167 as JPMorgan Lifts Target to ₹2,510", "Mint", "2026-12-17T05:40:00Z"),
        x("c", "Ather Energy Q3 results: loss narrows, revenue up 40%", "Moneycontrol", "2026-12-17T06:00:00Z"),
    ], names)
    assert [s["id"] for s in got] == ["c", "a"]  # newest story first; the JPMorgan story under its first outlet
    assert [a["src"] for a in got[1]["also"]] == ["Mint"] and "also" not in got[0]
    # Grouping again (the next run reads its own output back) keeps the same stories.
    assert [(s["id"], [a["id"] for a in s.get("also", [])]) for s in news.stories(got, names)] == [("c", []), ("a", ["b"])]
    # A different event with the same company name isn't merged.
    assert not news.same_story(news.story_words("Ather Energy opens new plant in Maharashtra", names),
                               news.story_words("Ather Energy shares fall 3%", names))


def test_ordinary_words_and_quote_pages_are_not_news():
    st = stocks(("URBANCO", "Urban Company Limited"), ("PERSISTENT", "Persistent Systems Limited"), ("SKIPPER", "Skipper Limited"),
                ("CDSL", "Central Depository Services (India) Limited"))
    got = news.match([item("Madhya Pradesh clears ₹45,300 crore package for urban infrastructure"),
                      item("Persistent inflation keeps RBI cautious on rate cuts"),
                      item("India skipper scores 120, team wins by 200 runs"),
                      item("Central Depository Services (India) IPO GMP, Grey Market Premium Today"),
                      item("Urban Company shares jump 8% on strong Q3"),
                      item("Persistent Systems wins $200 million deal"),
                      item("Skipper Ltd bags ₹500 crore order")], st)
    assert {k: [x["t"].split()[0] for x in v] for k, v in got.items()} == {
        "URBANCO": ["Urban"], "PERSISTENT": ["Persistent"], "SKIPPER": ["Skipper"]}


def test_a_global_parent_is_not_its_indian_arm():
    st = stocks(("GVT&D", "GE Vernova T&D India Limited"), ("AZAD", "Azad Engineering Limited"),
                ("POWERINDIA", "Hitachi Energy India Limited"))
    got = news.match([item("AZAD ENGINEERING: CO. EXTENDS GE VERNOVA SUPPLY AGREEMENT UNTIL 2032"),
                      item("Hitachi Energy to invest $250 million in transformers"),
                      item("GE Vernova T&D India bags ₹500 crore order"),
                      item("Hitachi Energy India Q3 profit doubles")], st)
    assert {k: len(v) for k, v in got.items()} == {"AZAD": 1, "GVT&D": 1, "POWERINDIA": 1}


def test_old_stories_redated_by_aggregators_are_dropped():
    from datetime import datetime, timezone
    from scrapers import news
    at = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
    old = ["Aeroflex Industries to host Q1FY27 earnings call on July 28", "Azad Engineering sets Sept 29 AGM to approve CEO pay hike",
           "Tata Communications readies Sky for F1 in UHD in 2017", "TD Power Systems Reports Strong Q3FY26 Results",
           "Block deals on Dec 2: Paytm share worth ₹2,233 crore changes hands"]
    fresh = ["AXIS BANK: CO TO CONSIDER Q3 RESULTS ON JAN 16", "Acme Q2 FY27 results: profit up 20%",
             "Defence stocks today, December 18: MTAR jumps, Paras Defence declines 1.97%",
             "RAILTEL: ORDER WORTH ₹47 CRORE; EXECUTION PERIOD UNTIL DECEMBER 2",
             "Venus Pipes gets ISO 19443:2018 certification", "KEC gets GST demand for FY 2022-23",
             "TD Power ESOP allotment under 2019 Plan", "Acme record date December 30"]
    assert [t for t in old if not news.stale(t, at)] == []
    assert [t for t in fresh if news.stale(t, at)] == []


def test_from_google_news_only_known_outlets_count():
    from scrapers import news
    assert news.trusted({"via": "google", "src": "The Economic Times"})
    assert news.trusted({"via": "google", "src": "CNBC TV18"})
    assert not news.trusted({"via": "google", "src": "scanx.trade"})
    assert not news.trusted({"via": "google", "src": "Univest"})
    assert news.trusted({"src": "RedBox India"})  # Telegram and outlet feeds are kept


def test_labels():
    from scrapers import news
    assert news.label("Acme bags ₹500 crore order from NHAI") == {"kind": "Order win", "tone": "up"}
    assert news.label("Acme shares tank 8% after USFDA warning letter") == {"kind": "Regulatory", "tone": "down"}
    assert news.label("Stocks to watch: Acme, Beta, Gamma, Delta").get("roundup")
