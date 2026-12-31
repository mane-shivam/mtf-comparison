import base64
import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import portfolio  # noqa: E402

PASS = "correct horse battery"
POS = {"id": "a", "sym": "AAA", "broker": "kotak", "qty": 100, "price": 400.0, "date": "2026-10-10", "lev": 4}


def encrypt(payload: dict) -> dict:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    salt, iv = os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=1000).derive(PASS.encode())
    data = AESGCM(key).encrypt(iv, json.dumps(payload).encode(), None)
    b = lambda x: base64.b64encode(x).decode()  # noqa: E731
    return {"v": 1, "kdf": "PBKDF2-SHA256", "iter": 1000, "salt": b(salt), "iv": b(iv), "data": b(data)}


def test_round_trip():
    assert portfolio.decrypt(PASS, encrypt({"positions": [POS]}))["positions"] == [POS]


def test_top_up_price_and_levels():
    m = portfolio.metrics(POS, {"p": 400, "prev": 400, "date": "2026-11-09"}, {}, date(2026, 11, 9))
    # funded 30,000; 30 days at 9.69% = 238.93; call = (30000 + 238.93) / (100 × 0.75)
    assert round(m["call"], 2) == round((30000 + 30000 * 9.69 * 30 / 36500) / 75, 2)
    px = lambda p: {"AAA": {"p": p, "prev": p, "date": "2026-11-09"}}  # noqa: E731
    today = date(2026, 11, 9)
    assert portfolio.warnings([POS], px(500), {}, today) == []
    assert portfolio.warnings([POS], px(410), {}, today)[0]["level"] == "watch"
    assert portfolio.warnings([POS], px(380), {}, today)[0]["level"] == "alert"


def run(tmp_path, monkeypatch, price, now):
    for name in ("ENC", "SEEN", "PRIVATE", "SUMMARY", "BROKER"):
        monkeypatch.setattr(portfolio, name, tmp_path / name)
    monkeypatch.setattr(portfolio, "PUB", tmp_path)
    (tmp_path / "market.json").write_text(json.dumps({"prices": {"AAA": {"p": price, "prev": price, "date": "2026-11-09"}}}))
    if not portfolio.ENC.exists():
        portfolio.ENC.write_text(json.dumps(encrypt({"positions": [POS], "closed": [], "rates": {}})))
    monkeypatch.setenv("POSITIONS_PASSPHRASE", PASS)
    portfolio.main(now)
    out = json.loads(portfolio.PRIVATE.read_text()) if portfolio.PRIVATE.exists() else []
    summ = json.loads(portfolio.SUMMARY.read_text()) if portfolio.SUMMARY.exists() else None
    return out, summ


def test_warn_once_a_day_and_summary_once(tmp_path, monkeypatch):
    early = datetime(2026, 11, 10, 1, 0, tzinfo=timezone.utc)  # 06:30 IST: no summary yet
    out, summ = run(tmp_path, monkeypatch, 380, early)
    assert [a["level"] for a in out] == ["alert"] and summ is None
    assert "AAA" not in portfolio.SEEN.read_text()  # nothing readable is committed
    later = datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc)  # 08:30 IST
    out, summ = run(tmp_path, monkeypatch, 379, later)
    assert out == [] and summ["lines"][0] == "P&L −₹2,100 (-5.2%), last session +₹0"
    assert any(line.startswith("Margin: Kotak ₹") and line.endswith("short") for line in summ["lines"])
    out, summ = run(tmp_path, monkeypatch, 379, datetime(2026, 11, 10, 4, 0, tzinfo=timezone.utc))
    assert out == [] and summ is None  # both already sent today
    out, _ = run(tmp_path, monkeypatch, 379, datetime(2026, 11, 11, 4, 0, tzinfo=timezone.utc))
    assert [a["level"] for a in out] == ["alert"]  # a new day warns again


def test_wrong_passphrase_still_sends_summary(tmp_path, monkeypatch):
    (tmp_path / "ENC").write_text(json.dumps(encrypt({"positions": [POS]})))
    for name in ("ENC", "SEEN", "PRIVATE", "SUMMARY", "BROKER"):
        monkeypatch.setattr(portfolio, name, tmp_path / name)
    monkeypatch.setattr(portfolio, "PUB", tmp_path)
    monkeypatch.setenv("POSITIONS_PASSPHRASE", "wrong passphrase!")
    portfolio.main(datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc))
    assert not portfolio.PRIVATE.exists()
    assert json.loads(portfolio.SUMMARY.read_text())["lines"] == ["Nothing new on your watchlist"]


def test_margin_is_checked_per_broker_account():
    today = date(2026, 11, 9)
    loser = {**POS, "id": "l", "sym": "LOS"}  # 100 @ 400, 4x: below its own margin at 380
    winner = {**POS, "id": "w", "sym": "WIN"}  # same size, up 20%
    prices = {"LOS": {"p": 380, "prev": 380, "date": "2026-11-09"}, "WIN": {"p": 480, "prev": 480, "date": "2026-11-09"}}
    assert portfolio.warnings([loser], prices, {}, today)[0]["level"] == "alert"
    # The gain at the same broker covers the loss: no top-up.
    assert portfolio.warnings([loser, winner], prices, {}, today) == []
    # At a different broker it doesn't help.
    got = portfolio.warnings([loser, {**winner, "broker": "rupeezy"}], prices, {}, today)
    assert [(a["symbol"], a["level"]) for a in got] == [("Kotak", "alert")]


def test_margin_uses_todays_broker_rate():
    today = date(2026, 11, 9)
    prices = {"AAA": {"p": 430, "prev": 430, "date": "2026-11-09"}}
    # At the entry 4x (25%) a 7.5% gain leaves room; if the broker now asks 40%, it's short.
    assert portfolio.warnings([POS], prices, {}, today, {"AAA": {"kotak": {"lev": 4.0}}}) == []
    got = portfolio.warnings([POS], prices, {}, today, {"AAA": {"kotak": {"lev": 2.5}}})
    assert got[0]["level"] == "alert"
    # Dropped from MTF: the full value is needed.
    assert portfolio.warnings([POS], prices, {}, today, {"AAA": {"kotak": None}})[0]["level"] == "alert"
    # Rupeezy's exact own-money % wins over 100 / leverage.
    r = {**POS, "broker": "rupeezy"}
    assert portfolio.margin_pct(r, {"AAA": {"rupeezy": {"lev": 4.0, "ownPct": 26.1}}}) == 26.1


def test_keeper_slots():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import keeper

    u = lambda *a: datetime(*a, tzinfo=timezone.utc)  # noqa: E731
    assert keeper.next_slot(u(2026, 11, 10, 1, 0)) == u(2026, 11, 10, 1, 30)  # 07:00 IST
    assert keeper.next_slot(u(2026, 11, 10, 1, 30)) == u(2026, 11, 10, 1, 45)  # then every 15 minutes
    assert keeper.next_slot(u(2026, 11, 10, 2, 50)) == u(2026, 11, 10, 3, 0)
    assert keeper.next_slot(u(2026, 11, 10, 16, 20)) == u(2026, 11, 10, 16, 30)  # 22:00 IST, the last
    assert keeper.next_slot(u(2026, 11, 10, 16, 31)) == u(2026, 11, 11, 1, 30)  # nothing overnight: 07:00 IST
    ist = sorted(((h * 60 + m + 330) % 1440) for h, m in keeper.SLOTS)
    assert ist[0] == 7 * 60 and ist[-1] == 22 * 60 and len(ist) == 61 and all(b - a == 15 for a, b in zip(ist, ist[1:]))
    # Full refresh on the hour in IST (:30 UTC); light at the other quarters.
    assert {m for _, m in keeper.SLOTS if m == keeper.FULL_MINUTE} == {30}


def test_lot_bought_with_spare_margin_uses_up_spare():
    today = date(2026, 11, 9)
    prices = {"AAA": {"p": 480, "prev": 480, "date": "2026-11-09"}, "BBB": {"p": 100, "prev": 100, "date": "2026-11-09"}}
    winner = {**POS, "id": "w"}  # 100 @ 400 -> 480 at 4x: lots of spare margin
    a = portfolio.accounts([winner], prices, {}, today)[0]
    # A new lot paid fully from that spare (cash 0) must use the spare up, not add fresh money.
    new = {"id": "n", "sym": "BBB", "broker": "kotak", "qty": 200, "price": 100.0, "date": "2026-11-09", "lev": 4, "cash": 0}
    b = portfolio.accounts([winner, new], prices, {}, today)[0]
    assert round(a["spare"] - b["spare"]) == 5000  # its 25% margin (20,000 x 25%) comes out of the spare
    same_as_cash = {**new, "cash": None}
    c = portfolio.accounts([winner, same_as_cash], prices, {}, today)[0]
    assert round(c["spare"]) == round(a["spare"])  # new money covers its own margin: spare unchanged


def test_broker_figure_is_the_spare():
    today = date(2026, 11, 9)
    now = datetime(2026, 11, 9, 18, 0, tzinfo=timezone.utc)
    prices = {"AAA": {"p": 480, "prev": 480, "date": "2026-11-09"}}
    lots = portfolio.accounts([POS], prices, {}, today)[0]
    snap = {"brokers": {"kotak": {"ok": True, "at": "2026-11-09T17:30:00Z", "raw": {"limits": {"Net": "9967.5"}}},
                        "rupeezy": {"ok": True, "at": "2026-11-09T17:30:00Z",
                                    "raw": {"funds": {"nse": {"net_available": -369.0}}}}}}
    rep = portfolio.broker_avail(snap, now)
    assert rep == {"kotak": 9967.5, "rupeezy": -369.0}
    a = portfolio.accounts([POS], prices, {}, today, None, rep)[0]
    assert round(a["spare"], 2) == 9967.5 and round(lots["spare"]) != 9968  # the broker wins over the lots
    assert round(a["equity"] - a["needed"], 2) == 9967.5
    # Rupeezy reports short: that's a top-up alert even though the lots look fine.
    r = {**POS, "broker": "rupeezy"}
    got = portfolio.warnings([r], prices, {}, today, None, rep)
    assert got[0]["level"] == "alert" and got[0]["text"] == "₹369 short"
    # Kotak's night maintenance: the last reading is kept with its own time; older than a day is ignored.
    snap["brokers"]["kotak"]["raw"]["_errors"] = {"limits": "down"}
    assert "kotak" not in portfolio.broker_avail(snap, now)
    snap["brokers"]["kotak"]["raw"]["_stale"] = {"limits": "2026-11-09T10:00:00Z"}
    assert portfolio.broker_avail(snap, now)["kotak"] == 9967.5
    assert "kotak" not in portfolio.broker_avail(snap, datetime(2026, 11, 10, 13, 0, tzinfo=timezone.utc))


def test_broker_alert_counts_only_where_held():
    held = {"NAVINFLUOR": {"kotak"}}
    a = lambda t: {"symbol": "NAVINFLUOR", "text": t}  # noqa: E731
    assert not portfolio.is_mine(a("Rupeezy leverage cut 4.1× → 4.0×: you need more margin"), held)
    assert portfolio.is_mine(a("Kotak Neo leverage cut 4.1× → 4.0×: you need more margin"), held)
    assert portfolio.is_mine(a("At a 52-week high (₹9,649.00)"), held)
    assert not portfolio.is_mine({"symbol": "ENTERO", "text": "Down 5%"}, held)


def test_kotak_rate_change_applies_from_its_date():
    # Bought 21 Nov, today 6 Dec: nights charged 22 Nov-6 Dec = 9 days at 9.69% + 6 days at 9.99%.
    pos = {**POS, "date": "2026-11-21"}
    m = portfolio.metrics(pos, {"p": 400, "prev": 400, "date": "2026-12-06"}, {}, date(2026, 12, 6))
    assert round(m["interest"], 4) == round(30000 * (9 * 9.69 + 6 * 9.99) / 36500, 4)
    assert round(m["perDay"], 4) == round(30000 * 9.99 / 36500, 4)
    # A rate set in the calculator wins; the old 9.69 default saved by an earlier version doesn't count.
    assert round(portfolio.metrics(pos, None, {"kotak": {"interest": 9.5}}, date(2026, 12, 6))["interest"], 4) == round(30000 * 15 * 9.5 / 36500, 4)
    assert portfolio.metrics(pos, None, {"kotak": {"interest": 9.69}}, date(2026, 12, 6))["interest"] == m["interest"]


def test_health_reports_a_stuck_source_once_a_day(tmp_path, monkeypatch):
    import health
    import notify

    for name in ("META", "OUT", "SEEN"):
        monkeypatch.setattr(health, name, tmp_path / name)
    monkeypatch.setattr(health, "BROKER", tmp_path / "none")
    monkeypatch.setattr(health, "NEWS", tmp_path / "none")
    (tmp_path / "META").write_text(json.dumps({
        "brokers": {"kotak": {"fetchedAt": "2026-11-27T11:32:16Z", "error": "MTF table not found on Kotak page"},
                    "rupeezy": {"fetchedAt": "2026-12-17T04:31:56Z", "error": None}},
        "market": {"sources": {"prices": {"fetchedAt": "2026-12-17T04:32:25Z", "error": None}}}}))
    noon = datetime(2026, 12, 17, 6, 30, tzinfo=timezone.utc)  # 12:00 IST
    health.main(datetime(2026, 12, 17, 2, 0, tzinfo=timezone.utc))  # 07:30 IST: too early to judge
    assert not (tmp_path / "OUT").exists()
    health.main(noon)
    got = json.loads((tmp_path / "OUT").read_text())
    assert [g["name"] for g in got] == ["Kotak MTF list"] and "not found" in got[0]["error"]
    health.main(noon.replace(hour=7))  # same day, half an hour later: not again
    assert not (tmp_path / "OUT").exists()
    health.main(noon.replace(day=18))  # next day: again
    assert (tmp_path / "OUT").exists()
    # The phone message names it and says since when.
    for name in ("NEW", "PRIVATE", "SUMMARY", "SIGNIN", "HELD"):
        monkeypatch.setattr(notify, name, tmp_path / f"x{name}")
    monkeypatch.setattr(notify, "HEALTH", tmp_path / "OUT")
    (m,) = notify.messages()
    assert m[0].startswith("Not updating: Kotak MTF list") and "since 27 Nov, 5:02 PM. MTF table not found" in m[1] and m[2] == "high"


def test_health_reports_redbox_within_the_hour(tmp_path, monkeypatch):
    import health

    for name in ("META", "OUT", "SEEN", "NEWS"):
        monkeypatch.setattr(health, name, tmp_path / name)
    monkeypatch.setattr(health, "BROKER", tmp_path / "none")
    noon = datetime(2026, 12, 17, 6, 30, tzinfo=timezone.utc)  # 12:00 IST
    (tmp_path / "NEWS").write_text(json.dumps({"sources": {
        "RedBox India": {"fetchedAt": "2026-12-17T05:15:00Z", "error": "ValueError"},  # 75 min ago: required, stuck
        "Mint": {"fetchedAt": "2026-12-17T05:15:00Z", "error": None}}}))  # 75 min: fine for an ordinary outlet
    health.main(noon)
    got = json.loads((tmp_path / "OUT").read_text())
    assert [g["name"] for g in got] == ["RedBox India news"] and got[0]["error"] == "ValueError"


def test_stocks_the_broker_holds_count_as_held_for_an_asm_entry(tmp_path, monkeypatch):
    """Bought since the site last saved: still held, so an ASM entry on it is sent at the top priority."""
    import notify
    from portfolio import broker_held

    now = datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc)
    snap = {"brokers": {
        "kotak": {"ok": True, "at": "2026-12-18T01:30:00Z",
                  "raw": {"holdings": {"data": [{"symbol": "CDSL", "quantity": 10, "exchangeSegment": "nse_cm"}]}},
                  "fills": [{"d": "2026-12-17", "sym": "BAJAJHCARE", "side": "B", "qty": 50, "px": 400},  # not settled yet
                            {"d": "2026-12-17", "sym": "SWIGGY", "side": "B", "qty": 5, "px": 400},
                            {"d": "2026-12-17", "sym": "SWIGGY", "side": "S", "qty": 5, "px": 410}]},  # bought and sold
        "rupeezy": {"ok": True, "at": "2026-12-18T01:30:00Z", "raw": {"positions": {"data": {"net": [
            {"symbol": "ENTERO", "exchange": "NSE_EQ", "product": "MTF", "quantity": 20, "option_type": "XX"},
            {"symbol": "SUNPHARMA", "exchange": "NSE_FO", "product": "NRML", "quantity": 350},  # futures
            {"symbol": "HAL", "exchange": "NSE_EQ", "product": "INTRADAY", "quantity": 5}]}}}},
        "old": {"ok": True, "at": "2026-12-15T01:30:00Z", "raw": {"holdings": {"data": [{"symbol": "TCS", "quantity": 1}]}}},
    }}
    held = broker_held(snap, now)
    assert {k: sorted(v) for k, v in held.items()} == {"CDSL": ["kotak"], "BAJAJHCARE": ["kotak"], "ENTERO": ["rupeezy"]}

    for name in ("NEW", "PRIVATE", "SUMMARY", "SIGNIN", "HEALTH", "NEWS", "HELD"):
        monkeypatch.setattr(notify, name, tmp_path / name)
    (tmp_path / "HELD").write_text(json.dumps({k: sorted(v) for k, v in held.items()}))
    (tmp_path / "NEW").write_text(json.dumps([
        {"symbol": "BAJAJHCARE", "name": "Bajaj Healthcare", "level": "watch", "text": "Entered ST-ASM I", "at": "x"}]))
    (m,) = notify.messages()
    assert m[0].startswith("BAJAJHCARE (you hold it): Entered ST-ASM I") and m[2] == "urgent"


def test_the_broker_sync_puts_held_stocks_on_the_watchlist(tmp_path, monkeypatch):
    import brokers

    monkeypatch.setattr(brokers, "PINS", tmp_path / "pins.json")
    (tmp_path / "pins.json").write_text(json.dumps({"pins": ["CDSL"]}))
    at = datetime.now(timezone.utc).isoformat()
    snap = {"brokers": {"kotak": {"ok": True, "at": at, "raw": {"holdings": {"data": [
        {"symbol": "CDSL", "quantity": 10}, {"symbol": "BAJAJHCARE-EQ", "quantity": 50}]}}},
        "rupeezy": {"ok": False, "at": at, "raw": {"positions": {"data": {"net": [{"symbol": "HAL", "exchange": "NSE_EQ", "quantity": 1}]}}}}}}
    assert brokers.pin_held(snap) == ["BAJAJHCARE"]  # a failed sync's old rows don't add anything
    assert json.loads((tmp_path / "pins.json").read_text())["pins"] == ["CDSL", "BAJAJHCARE"]


def test_high_volume_with_high_delivery_is_one_watch_alert_per_session():
    import alerts

    price = {"p": 100, "prev": 98, "chg": 2.0, "date": "2026-12-22"}
    dv = {"d": 68.7, "avg": 51.0, "date": "2026-12-22", "q": 230000, "qAvg": 100000}
    f = alerts.day_flags(price, None, dv)["flags"]
    assert f == {"volDeliv|2026-12-22": "High volume with high delivery: 2.3× usual volume, 69% delivered (usually 51%)"}
    # High delivery on ordinary volume, or a volume spike that was traded within the day: not this alert.
    assert not alerts.high_volume_delivery({**dv, "q": 150000})
    assert not alerts.high_volume_delivery({**dv, "d": 55.0})
    assert not alerts.high_volume_delivery({**dv, "d": 30.0, "avg": 20.0})  # under 35% delivered
    base = {"name": "R", "lev": {}, "surv": [], "ban": False, "band": None, "series": None, "events": {}}
    prev = {**base, "day": {"date": "2026-12-21", "flags": {}}}
    cur = {**base, "day": {"date": "2026-12-22", "flags": f}}
    (a,) = alerts.diff("RATEGAIN", prev, cur)
    assert a["level"] == "watch" and a["text"].startswith("High volume with high delivery")
    assert alerts.diff("RATEGAIN", cur, cur) == []  # once


def test_fastcheck_moves_reported_margin_with_prices_and_flags_falls():
    import sys as _s
    _s.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import fastcheck
    from datetime import date as _d
    pos = [{"id": "c", "sym": "CDSL", "broker": "kotak", "qty": 300, "price": 1300, "date": "2026-12-01", "lev": 4}]
    base = {"CDSL": {"p": 1500, "prev": 1490}}
    # Kotak reported ₹20,000 free when CDSL was ₹1,500. CDSL has fallen ₹100 since: 300 × 100 × (1 - 25%) = ₹22,500 less.
    from datetime import datetime as _dt, timezone as _tz
    import portfolio as _pf
    fresh = {"CDSL": {"p": 1400, "prev": 1500, "date": "2026-12-23"}}
    now = _dt(2026, 12, 23, 6, 0, tzinfo=_tz.utc)
    snap = {"brokers": {"kotak": {"at": "2026-12-23T05:30:00Z", "raw": {"limits": {"Net": "20000"}}, "px": {"CDSL": 1500}}}}
    moved = _pf.moved_avail(snap, now, pos, fresh, None)
    assert round(moved["kotak"]) == 20000 - 22500
    # A figure read at 07:45 (the sync failing since, no saved prices) is at yesterday's close: carried from there,
    # not dropped for a guess from the lots.
    old = {"brokers": {"kotak": {"at": "2026-12-23T02:15:00Z", "raw": {"limits": {"Net": "20000"}}}}}
    assert round(_pf.moved_avail(old, now, pos, fresh, None)["kotak"]) == 20000 - 22500
    items = fastcheck.checks(pos, {}, base, fresh, moved, {}, None, _d(2026, 12, 23))
    acct = [i for i in items if i["key"].startswith("kotak|")]
    assert acct and acct[0]["level"] == 3 and acct[0]["title"].startswith("Top-up needed: Kotak")
    drop = [i for i in items if i["key"].startswith("drop|CDSL")]
    assert drop and drop[0]["level"] == 1 and "-6.7%" in drop[0]["title"]
    # Lower circuit wins over the % fall.
    lc = fastcheck.checks(pos, {}, base, {"CDSL": {"p": 1350, "prev": 1500}}, {}, {"CDSL": {"band": 10}}, None, _d(2026, 12, 23))
    assert [i["key"] for i in lc] == ["lc|CDSL"]
    # Unchanged prices: the broker's figure stands, nothing to say.
    assert fastcheck.checks(pos, {}, base, {"CDSL": {"p": 1500, "prev": 1490}}, {"kotak": 20000}, {}, None, _d(2026, 12, 23)) == []
    # A delivery (1×) lot doesn't move the MTF figure.
    assert _pf.moved_avail(snap, now, [{**pos[0], "lev": 1}], fresh, None) == {"kotak": 20000.0}


def test_fastcheck_run_sends_once_and_commits_only_hashes(tmp_path, monkeypatch):
    import json as _j
    import sys as _s
    from datetime import datetime as _dt, timezone as _tz
    _s.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import brokers
    import fastcheck
    import portfolio as pf
    pw = "pw"
    enc = tmp_path / "positions.enc.json"
    enc.write_text(_j.dumps(brokers.encrypt(pw, {"positions": [
        {"id": "c", "sym": "CDSL", "broker": "kotak", "qty": 300, "price": 1300, "date": "2026-12-01", "lev": 4}]})))
    pub = tmp_path / "pub"
    pub.mkdir()
    (pub / "market.json").write_text(_j.dumps({"prices": {"CDSL": {"p": 1500, "prev": 1490}}}))
    monkeypatch.setattr(pf, "ENC", enc)
    monkeypatch.setattr(pf, "BROKER", tmp_path / "none.json")
    monkeypatch.setattr(pf, "SEEN", tmp_path / "seen.json")
    monkeypatch.setattr(fastcheck, "PUB", pub)
    monkeypatch.setattr(fastcheck, "FAST_SEEN", tmp_path / "fast_seen.json")
    monkeypatch.setattr(fastcheck, "fetch_prices", lambda syms: {"CDSL": {"p": 1380, "prev": 1500, "date": "2026-12-23"}})
    monkeypatch.setattr(fastcheck, "breaking_news", lambda held, now, site: ([], []))
    sent = []
    monkeypatch.setattr(fastcheck.notify, "deliver", lambda msgs, site: sent.extend(msgs))
    monkeypatch.setenv("POSITIONS_PASSPHRASE", pw)
    monkeypatch.setenv("SITE_URL", "https://x/")
    at = _dt(2026, 12, 23, 6, 0, tzinfo=_tz.utc)  # 11:30 IST
    assert fastcheck.main(at) == 0
    assert [m[0] for m in sent] == ["CDSL (you hold it) -8.0% today"] and sent[0][3] == "https://x/#open=CDSL"
    assert fastcheck.main(at) == 0 and len(sent) == 1  # not again
    saved = (tmp_path / "fast_seen.json").read_text()
    assert "CDSL" not in saved and "kotak" not in saved
    # A holiday: Yahoo's last price is from an earlier session, so nothing is told again.
    sent.clear()
    monkeypatch.setattr(fastcheck, "FAST_SEEN", tmp_path / "fast_seen2.json")
    monkeypatch.setattr(fastcheck, "fetch_prices", lambda syms: {"CDSL": {"p": 1380, "prev": 1500, "date": "2026-12-24"}})
    assert fastcheck.main(_dt(2026, 12, 25, 6, 0, tzinfo=_tz.utc)) == 0 and sent == []


def test_breaking_news_on_held_stocks_once(monkeypatch, tmp_path):
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    import fastcheck
    from scrapers import news
    now = _dt(2026, 12, 23, 6, 0, tzinfo=_tz.utc)
    its = [{"t": "CDSL shares tank 6% after SEBI order", "src": "RedBox India", "url": "https://t.me/x/1", "at": now - _td(minutes=20)},
           {"t": "CDSL Q1 FY26 results call on July 28", "src": "RedBox India", "url": "https://t.me/x/2", "at": now - _td(minutes=20)},
           {"t": "Stocks to watch: CDSL, BSE, Angel One, CAMS", "src": "Moneycontrol", "url": "https://t.me/x/3", "at": now - _td(minutes=10)},
           {"t": "CDSL old story", "src": "RedBox India", "url": "https://t.me/x/4", "at": now - _td(hours=5)}]
    monkeypatch.setattr(news, "read_telegram", lambda s, ch, src, since: its if src == "RedBox India" else [])
    monkeypatch.setattr(news, "FEEDS", [])
    monkeypatch.setattr(fastcheck, "load_json", lambda p, d: [{"symbol": "CDSL", "name": "Central Depository Services (India) Limited"}] if "master" in str(p) else d)
    msgs, ids = fastcheck.breaking_news(["CDSL"], now, "https://x/")
    assert len(msgs) == 1 and msgs[0][0] == "News on CDSL (you hold it)"
    assert msgs[0][1] == "📰 [Regulatory] 🔴 CDSL shares tank 6% after SEBI order (RedBox India)"
    assert msgs[0][2] == fastcheck.notify.PRIORITY_SURVEILLANCE and msgs[0][3] == "https://x/#news=CDSL"
    fastcheck.notify.mark_news_pushed(ids, now)
    assert fastcheck.breaking_news(["CDSL"], now, "https://x/") == ([], [])


def test_risk_check_before_the_open():
    from datetime import date as _d, datetime as _dt, timezone as _tz
    import portfolio as pf
    pos = [{"id": "c", "sym": "CDSL", "broker": "kotak", "qty": 300, "price": 1300, "date": "2026-12-01", "lev": 4},
           {"id": "e", "sym": "ENTERO", "broker": "rupeezy", "qty": 100, "price": 2000, "date": "2026-12-01", "lev": 2}]
    held = {"CDSL": {"kotak"}, "ENTERO": {"rupeezy"}, "QUIET": {"kotak"}}
    r = pf.risk_check(
        held, pos, {"CDSL": {"p": 1500}, "ENTERO": {"p": 2100}}, {}, _d(2026, 12, 23),
        events={"CDSL": [{"date": "2026-12-23", "kind": "meeting", "title": "Results"}],
                "ENTERO": [{"date": "2026-12-24", "kind": "meeting", "title": "Results"}]},
        ban={"date": "2026-12-23", "symbols": ["ENTERO"]}, bands={"ENTERO": {"band": 5, "series": "BE"}},
        surv={"CDSL": [{"list": "ASM", "stage": "I"}]},
        news={"CDSL": [{"t": "CDSL Q3 preview", "at": "2026-12-22T14:00:00Z"}, {"t": "Old", "at": "2026-12-20T14:00:00Z"}]},
        mtf={"ENTERO": {"rupeezy": {"lev": 1.25}}, "CDSL": {"kotak": {"lev": 4}}}, reported={}, now=_dt(2026, 12, 23, 3, 35, tzinfo=_tz.utc))
    assert r["title"] == "Before the open: 2 of your stocks need a look" and r["urgent"]
    lines = r["lines"]
    assert lines[0] == "CDSL: 📅 Results; 🚨 ASM stage I; 📰 CDSL Q3 preview"
    assert lines[1].startswith("ENTERO: ⛔ in the F&O ban today; trade-to-trade (BE); 5% circuit band; Rupeezy now wants 80% margin (you bought at 50%)")
    assert any(x.startswith("💰 Kotak: a ") and "gap-down" in x for x in lines)
    dropped = pf.risk_check({"CDSL": {"kotak"}}, pos[:1], {"CDSL": {"p": 1500}}, {}, _d(2026, 12, 23), {}, {}, {}, {}, {},
                            {}, {}, _dt(2026, 12, 23, 3, 35, tzinfo=_tz.utc))
    assert dropped["lines"][0] == "CDSL: Kotak no longer funds it: full value needed"

def test_calendar_health_distinguishes_current_year_pending_from_age(monkeypatch):
    from scrapers import holidays as cm
    import health
    checked=datetime(2027,1,1,5,0,tzinfo=timezone.utc)
    old={"at":"2026-12-31T01:35:04Z","days":{"2026-01-26":"Historical"}}
    state,receipt=health.calendar_health(old,checked)
    assert state=="current_year_pending" and receipt.isoformat()=="2026-12-31T01:35:04+00:00"
    assert health.calendar_health(old,datetime(2027,1,5,5,0,tzinfo=timezone.utc))[0]=="retained_age_stale"
    assert health.calendar_health({},checked)==("current_year_pending",None)
    assert health.calendar_health({"at":"2027-01-02T00:00:00Z"},checked)==("current_year_pending",None)
    rows=[{"tradingDate":f"2027-{d}","description":"Synthetic"} for d in ("01-26","02-05","03-03","04-03","12-25")]
    calendar=cm.build_calendar({},json.dumps({"CM":rows}).encode(),cm.API,checked.isoformat(),2027)
    assert health.calendar_health(calendar,checked)[0]=="verified"
    assert health.calendar_health(calendar,datetime(2027,1,3,1,0,tzinfo=timezone.utc))[0]=="current_year_pending"
