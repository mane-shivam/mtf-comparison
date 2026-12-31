import json
from pathlib import Path

from scrapers import kotak, rupeezy

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def test_kotak_first_page():
    rows, total = kotak.parse_page((SAMPLES / "kotak_p1.html").read_text())
    assert total == 58
    assert len(rows) == 30
    assert rows[0] == {"symbol": "ASHIANA", "name": "Ashiana Housing Limited", "exchange": "NSE",
                       "lev": 1.0, "maxExposureCr": 0.1}
    assert all(r["symbol"] and r["lev"] >= 1 for r in rows)


def test_kotak_last_page():
    rows, total = kotak.parse_page((SAMPLES / "kotak_p58.html").read_text())
    assert total == 58
    assert rows[-1]["symbol"] == "ZYDUSWELL"
    assert rows[-1]["lev"] == 3.1


def test_rupeezy():
    rows, total = rupeezy.parse(json.loads((SAMPLES / "rupeezy_api_p1.json").read_text()))
    assert total == 2198
    assert len(rows) == 100
    hdfc = rows[0]
    assert hdfc["symbol"] == "HDFCBANK" and hdfc["lev"] == 5 and hdfc["ownPct"] == 20


def test_rupeezy_below_one_is_full_own_funds():
    rows, _ = rupeezy.parse(json.loads((SAMPLES / "rupeezy_api_p22.json").read_text()))
    cnl = next(r for r in rows if r["symbol"] == "CNL")
    assert cnl["lev"] == 0.88 and cnl["ownPct"] == 100.0


def test_partial_list_is_rejected(tmp_path, monkeypatch):
    import json as _json
    from scrapers import common
    monkeypatch.setattr(common, "RAW_DIR", tmp_path)
    monkeypatch.setattr(common, "ROOT", tmp_path)
    good = [{"symbol": f"S{i}", "lev": 3.0} for i in range(1000)]
    assert common.run_scraper("x", lambda: good, min_rows=10) == 0
    half = good[:700]  # 30% of funded stocks gone at once: a partial scrape
    assert common.run_scraper("x", lambda: half, min_rows=10) == 1
    assert len(_json.loads((tmp_path / "x.json").read_text())["rows"]) == 1000  # last good kept
    assert common.run_scraper("x", lambda: good[:950], min_rows=10) == 0  # a normal change passes


def test_kotak_page_after_the_nov_2026_redesign():
    # "NSE Symbol" became "Symbol", 15 rows a page, the name's title is a div: found by header names now.
    rows, total = kotak.parse_page((SAMPLES / "kotak_2026-12_p1.html").read_text())
    assert total == 118 and len(rows) == 15
    assert rows[0] == {"symbol": "ASHIANA", "name": "Ashiana Housing Limited", "exchange": "NSE", "lev": 1.0, "maxExposureCr": 0.1}
    assert rows[2]["symbol"] == "GOLD360" and rows[2]["lev"] == 3.33


def test_feed_tokens_keep_cash_series_and_prefer_eq():
    from scrapers import feed_tokens
    text = ("token,exchange,symbol,instrument_name,series\n"
            "2885,NSE_EQ,RELIANCE,EQUITIES,EQ\n"
            "999,NSE_EQ,RELIANCE,EQUITIES,BE\n"
            "1,NSE_FO,RELIANCE,FUTSTK,XX\n"
            "21174,NSE_EQ,CDSL,EQUITIES,EQ\n"
            "5,NSE_EQ,SOMEGS,GSEC,GS\n"
            "777,NSE_EQ,SMEONE,EQUITIES,SM\n")
    assert feed_tokens.parse(text) == {"CDSL": 21174, "RELIANCE": 2885, "SMEONE": 777}


def test_movers_parse_skips_the_index_row_and_ranks():
    from scrapers import movers
    payload = {"data": [{"symbol": "NIFTY 50", "priority": 1, "pChange": 0.4, "lastPrice": 26000},
                        {"symbol": "TCS", "pChange": 4.12, "lastPrice": 3500, "meta": {"companyName": "Tata Consultancy"}},
                        {"symbol": "CIPLA", "pChange": -3.2, "lastPrice": 1500},
                        {"symbol": "ITC", "pChange": 0.5, "lastPrice": 400},
                        {"symbol": "BAD", "pChange": None, "lastPrice": 1}]}
    rows = movers.parse(payload, "NIFTY 50")
    assert [r["sym"] for r in rows] == ["TCS", "CIPLA", "ITC"] and rows[0]["name"] == "Tata Consultancy"
    t = movers.top(rows, 1)
    assert [r["sym"] for r in t["gainers"]] == ["TCS"] and [r["sym"] for r in t["losers"]] == ["CIPLA"]
    assert movers.symbols({"indices": {"NIFTY 50": t, "NIFTY 500": t}}) == ["TCS", "CIPLA"]


def test_nse_holidays_parse_and_trading_days(monkeypatch):
    import json
    from datetime import date, datetime, timezone
    from scrapers import holidays as h
    j = {"CM": [{"tradingDate": "25-Dec-2026", "weekDay": "Friday", "description": "Christmas", "Sr_no": 1},
                {"tradingDate": "26-Jan-2027", "description": "Republic Day"}],
         "FO": [{"tradingDate": "01-Jan-2027", "description": "only F&O"}]}
    assert h.parse(j) == {"2026-12-25": "Christmas", "2027-01-26": "Republic Day"}
    raw=json.dumps({"CM":[{"tradingDate":f"{d}-Dec-2026","description":"Synthetic"} for d in (1,2,3,4,25)]}).encode()
    cal=h.build_calendar({},raw,h.API,"2026-12-24T00:00:00Z",2026)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return datetime(2026,12,24,1,tzinfo=timezone.utc)
    monkeypatch.setattr(h,"datetime",Clock)
    monkeypatch.setattr(h, "_cache", cal)
    assert not h.is_trading_day(date(2026, 12, 25)) and h.is_trading_day(date(2026, 12, 24))
    assert h.next_trading(date(2026, 12, 24)) == date(2026, 12, 28)  # past the holiday and the weekend
    assert h.prev_trading(date(2026, 12, 28)) == date(2026, 12, 24)
