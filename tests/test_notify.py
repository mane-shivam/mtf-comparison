import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import notify  # noqa: E402


def test_compose_orders_by_severity_and_adds_link():
    alerts = [
        {"symbol": "ABB", "level": "info", "text": "Results on 13 Nov (board meeting announced)"},
        {"symbol": "MTARTECH", "level": "alert", "text": "LT-ASM stage I → II"},
        {"symbol": "HFCL", "level": "good", "text": "Exited LT-ASM IV"},
    ]
    title, body = notify.compose(alerts)
    assert title == "3 watchlist changes, 1 serious"
    assert body.splitlines()[:3] == ["🔴 MTARTECH: LT-ASM stage I → II", "🟢 HFCL: Exited LT-ASM IV",
                                     "🔵 ABB: Results on 13 Nov (board meeting announced)"]
    assert len(body.splitlines()) == 3  # the site opens from the notification itself
    assert notify.short("Rupeezy leverage cut 3.5× → 3.4×: you need more margin") == "Rupeezy leverage cut 3.5× → 3.4×"


def test_no_alerts_sends_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(notify, "NEW", tmp_path / "none.json")
    assert notify.main() == 0


def test_rupeezy_sign_in_message_opens_the_sign_in(tmp_path, monkeypatch):
    for name in ("NEW", "PRIVATE", "SUMMARY", "SIGNIN"):
        monkeypatch.setattr(notify, name, tmp_path / name)
    (tmp_path / "SIGNIN").write_text('{"broker": "rupeezy"}')
    msgs = notify.messages("https://x.github.io/mtf/")
    assert msgs[0][0] == "Sign in to Rupeezy for today" and msgs[0][3] == "https://x.github.io/mtf/#rupeezy-login"


def test_priorities_portfolio_high_surveillance_urgent_rest_default(tmp_path, monkeypatch):
    import json

    for name in ("NEW", "PRIVATE", "SUMMARY", "SIGNIN", "HELD"):
        monkeypatch.setattr(notify, name, tmp_path / name)
    (tmp_path / "HELD").write_text(json.dumps({"NAVINFLUOR": ["kotak"], "ENTERO": ["rupeezy"]}))
    a = lambda sym, level, text: {"symbol": sym, "name": sym, "level": level, "text": text}  # noqa: E731
    (tmp_path / "NEW").write_text(json.dumps([
        a("ENTERO", "alert", "Entered ST-ASM II"),                                   # held: urgent, on its own
        a("NAVINFLUOR", "good", "At a 52-week high (₹9,649.00)"),                    # held: high
        a("NAVINFLUOR", "watch", "Rupeezy leverage cut 4.1× → 4.0×: you need more margin"),  # held at Kotak only: default
        a("TCS", "alert", "Entered GSM 1"),                                          # not held: default
        a("ENTERO", "good", "Exited LT-ASM I"),                                      # held, good news: high, not urgent
    ]))
    msgs = notify.messages("https://x/")
    got = [(m[0], m[2]) for m in msgs]
    assert got[0] == ("ENTERO (you hold it): Entered ST-ASM II", "urgent")
    assert got[1][1] == "high" and got[1][0].startswith("2 changes to your holdings")
    assert got[2][1] == "default" and got[2][0].startswith("2 watchlist changes")
    assert "Rupeezy leverage cut" in msgs[2][1] and "TCS" in msgs[2][1]


def test_news_is_sent_only_for_stocks_you_hold(tmp_path, monkeypatch):
    import json

    for name in ("NEW", "PRIVATE", "SUMMARY", "SIGNIN", "HELD", "HEALTH", "NEWS"):
        monkeypatch.setattr(notify, name, tmp_path / name)
    (tmp_path / "HELD").write_text(json.dumps({"NAVINFLUOR": ["kotak"]}))
    (tmp_path / "NEWS").write_text(json.dumps([
        {"symbol": "NAVINFLUOR", "t": "Navin Fluorine announces share split", "src": "Mint", "at": "2026-12-17T05:00:00Z"},
        {"symbol": "TCS", "t": "TCS wins a deal", "src": "ET", "at": "2026-12-17T06:00:00Z"},
    ]))
    (m,) = notify.messages("https://x.github.io/mtf/")
    assert m[0] == "News on NAVINFLUOR" and m[1] == "📰 Navin Fluorine announces share split (Mint)" and m[2] == "high"
    assert m[3] == "https://x.github.io/mtf/#news=NAVINFLUOR"  # tapping it opens the stock's News tab


def test_news_on_several_held_stocks_is_one_message_each_with_its_own_link(tmp_path, monkeypatch):
    import json

    for name in ("NEW", "PRIVATE", "SUMMARY", "SIGNIN", "HELD", "HEALTH", "NEWS"):
        monkeypatch.setattr(notify, name, tmp_path / name)
    syms = ["BAJAJHCARE", "POLICYBZR", "CDSL", "HAL", "BEL", "M&M"]
    (tmp_path / "HELD").write_text(json.dumps({s: ["kotak"] for s in syms}))
    (tmp_path / "NEWS").write_text(json.dumps([
        {"symbol": s, "t": f"{s} headline", "src": "ET", "at": f"2026-12-18T0{i}:00:00Z"} for i, s in enumerate(syms)]
        + [{"symbol": "POLICYBZR", "t": "PB Fintech second", "src": "Mint", "at": "2026-12-18T09:00:00Z"}]))
    msgs = notify.messages("https://s/")
    assert [(m[0], m[3]) for m in msgs] == [
        ("News on POLICYBZR (2)", "https://s/#news=POLICYBZR"), ("News on M&M", "https://s/#news=M%26M"),
        ("News on BEL", "https://s/#news=BEL"), ("News on HAL", "https://s/#news=HAL"),
        ("News on 2 more of your stocks", "https://s/#news")]


def test_event_reminders_today_and_next_trading_day_once_a_day(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timezone, timedelta

    def synthetic_next(d):
        d+=timedelta(days=1)
        while d.weekday()>=5:d+=timedelta(days=1)
        return d
    monkeypatch.setattr(notify,"_next_trading",synthetic_next)
    for name in ("HELD", "EVENTS", "PINS", "REMINDED"):
        monkeypatch.setattr(notify, name, tmp_path / name)
    (tmp_path / "HELD").write_text(json.dumps({"BOSCHLTD": ["kotak"]}))
    (tmp_path / "PINS").write_text(json.dumps({"pins": ["BOSCHLTD", "AEROFLEX", "COFORGE"]}))
    (tmp_path / "EVENTS").write_text(json.dumps({"events": {
        "BOSCHLTD": [{"date": "2026-12-21", "kind": "action", "title": "Bonus", "detail": "Bonus 3:1"},
                     {"date": "2027-02-03", "kind": "meeting", "title": "Results", "detail": "BOSCH LIMITED has informed..."}],
        "AEROFLEX": [{"date": "2026-12-21", "kind": "meeting", "title": "Fund raising", "detail": "Aeroflex Industries Limited has informed"}],
        "COFORGE": [{"date": "2026-12-22", "kind": "meeting", "title": "Results", "detail": "COFORGE LIMITED has informed"},
                    {"date": "2026-12-21", "kind": "result", "title": "Results out"}],  # already sent when filed
        "TCS": [{"date": "2026-12-21", "kind": "meeting", "title": "Results"}],  # not on the watchlist
    }}))
    early = datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc)  # 6:30 AM IST: before the reminder time
    assert notify.reminders(early, "https://s/") == []
    morning = datetime(2026, 12, 21, 1, 35, tzinfo=timezone.utc)  # Monday 7:05 AM IST
    mine, rest = notify.reminders(morning, "https://s/")
    assert mine == ("Coming up for your holdings: BOSCHLTD", "📅 Today · BOSCHLTD: Bonus 3:1 (ex-date)", "high", "https://s/#open=BOSCHLTD")
    assert rest[0] == "Coming up on your watchlist: 2 events" and rest[2] == "default"
    assert rest[1] == "📅 Today · AEROFLEX: Fund raising (board meeting)\n📅 Tomorrow · COFORGE: Results (board meeting)"
    assert notify.reminders(morning.replace(hour=5), "https://s/") == []  # once a day
    # Friday: the next trading day is Monday.
    monkeypatch.setattr(notify, "REMINDED", tmp_path / "R2")
    (tmp_path / "EVENTS").write_text(json.dumps({"events": {"COFORGE": [{"date": "2026-12-21", "kind": "meeting", "title": "Results"}]}}))
    (only,) = notify.reminders(datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc), None)
    assert only[1] == "📅 Mon 21 Dec · COFORGE: Results (board meeting)"


def test_movers_message_once_per_list_with_latest_headline(tmp_path, monkeypatch):
    import json
    m = tmp_path / "movers.json"
    m.write_text(json.dumps({"at": "2026-12-22T06:00:00Z", "indices": {
        "NIFTY 50": {"gainers": [{"sym": "TCS", "chg": 4.1}], "losers": [{"sym": "CIPLA", "chg": -3.2}]},
        "NIFTY 500": {"gainers": [{"sym": "TCS", "chg": 4.1}, {"sym": "RATEGAIN", "chg": 9.8}], "losers": []}}}))
    news = tmp_path / "news.json"
    news.write_text(json.dumps({"stocks": {"TCS": [
        {"t": "Old story", "src": "Mint", "at": "2026-12-20T06:00:00Z"},
        {"t": "TCS wins a big deal", "src": "ET", "at": "2026-12-22T05:10:00Z"}]}}))
    held = tmp_path / "held.json"
    held.write_text(json.dumps({"CIPLA": ["kotak"]}))
    monkeypatch.setattr(notify, "MOVERS", m)
    monkeypatch.setattr(notify, "NEWS_ALL", news)
    monkeypatch.setattr(notify, "HELD", held)
    monkeypatch.setattr(notify, "MOVERS_SEEN", tmp_path / "seen.json")
    (title, body, prio, link), = notify.movers("https://x/")
    assert title == "Top Nifty movers, 11:30 AM" and prio == notify.PRIORITY_PORTFOLIO and link == "https://x/#movers"
    assert body.splitlines() == ["NIFTY 50 gainers:", "▲ TCS +4.1%: 📰 TCS wins a big deal (ET)",
                                 "NIFTY 50 losers:", "▼ CIPLA 💼 -3.2%: no news found",
                                 "NIFTY 500 gainers:", "▲ RATEGAIN +9.8%: no news found"]
    assert notify.movers("https://x/") == []  # the same list isn't sent twice


def test_unverified_calendar_keeps_reminders_pending(tmp_path,monkeypatch):
    from datetime import datetime,timezone
    monkeypatch.setattr(notify,"REMINDED",tmp_path/"reminded.json")
    monkeypatch.setattr(notify,"EVENTS",tmp_path/"events.json")
    (tmp_path/"events.json").write_text("{}")
    def unknown(_):raise ValueError("NSE CM session unverified")
    monkeypatch.setattr(notify,"_next_trading",unknown)
    assert notify.reminders(datetime(2027,1,1,2,tzinfo=timezone.utc))==[]
    assert not (tmp_path/"reminded.json").exists()
