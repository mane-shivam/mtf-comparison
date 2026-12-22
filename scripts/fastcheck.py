"""Margin check every 5 minutes in market hours, between the 15-minute refreshes, for when the site is closed.

No broker login (a new Kotak session could cut off the site's live prices): it takes each broker's free-margin
figure from the last refresh's sync and moves it by how much your holdings' prices have moved since that
refresh (public/data/market.json holds the prices that sync was measured against). Fresh prices for the
stocks you hold come from Yahoo. It sends, at once:
  - an account short of margin, or within 3% of a call (the same warning the refresh sends, never twice);
  - a held stock down 4%, 7% or 10% on the day, or at its lower circuit.
Only hashes of what was sent are committed (data/fast_seen.json), never stock names or amounts."""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import notify  # noqa: E402
import portfolio  # noqa: E402
from portfolio import IST, LABEL, SHORT, decrypt, load_json, rupees, tag  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PUB = ROOT / "public" / "data"
FAST_SEEN = ROOT / "data" / "fast_seen.json"
DROPS = ((10, 3), (7, 2), (4, 1))  # % down on the day -> level


def in_market(now: datetime) -> bool:
    t = now.astimezone(IST)
    from scrapers.holidays import is_trading_day
    return is_trading_day(t.date()) and (9, 15) <= (t.hour, t.minute) <= (15, 30)


def fetch_prices(syms: list[str]) -> dict:
    from scrapers.common import PoliteSession
    from scrapers.market import YAHOO, YAHOO_BSE, parse_yahoo
    s = PoliteSession(referer="https://finance.yahoo.com/")
    out = {}
    for i, sym in enumerate(syms):
        try:
            try:
                r = s.get(YAHOO.format(n=1 + i % 2, sym=quote(sym, safe="")))
            except Exception as e:  # noqa: BLE001
                if "404" not in str(e):
                    raise
                r = s.get(YAHOO_BSE.format(n=1 + i % 2, sym=quote(sym, safe="")))  # BSE-only listing
            p = parse_yahoo(r.json())
            if p:
                out[sym] = p
        except Exception as e:  # noqa: BLE001
            print(f"[fastcheck] a price failed: {type(e).__name__}")
    return out


def drift(positions: list[dict], base: dict, now: dict, mtf: dict | None) -> dict:
    """Per broker: the change in (holdings' value - margin they need) since the base prices."""
    out: dict = {}
    for p in positions:
        b0, b1 = (base.get(p["sym"]) or {}).get("p"), (now.get(p["sym"]) or {}).get("p")
        if b0 is None or b1 is None:
            continue
        out[p["broker"]] = out.get(p["broker"], 0.0) + p["qty"] * (b1 - b0) * (1 - portfolio.margin_pct(p, mtf) / 100)
    return out


def today_only(fresh: dict, base: dict, day: str) -> dict:
    """Prices from today's session only (on a holiday Yahoo still returns the last session, and its move would be
    told again), with the previous close taken from market.json when that has it for today: the refresh
    corrects it for Yahoo's missed bars."""
    out = {}
    for sym, px in fresh.items():
        if px.get("date") != day:
            continue
        b = base.get(sym) or {}
        out[sym] = {**px, "prev": b["prev"]} if b.get("date") == day and b.get("prev") else px
    return out


def checks(positions: list[dict], rates: dict, base: dict, fresh: dict, reported: dict, bands: dict,
           mtf: dict | None, today) -> list[dict]:
    """[{key, level, title, body, sym?}] for everything worth sounding now."""
    prices = {**base, **fresh}
    d = drift(positions, base, fresh, mtf)
    moved = {b: v + d.get(b, 0.0) for b, v in reported.items()}
    out = []
    for w in portfolio.warnings(positions, prices, rates, today, mtf, moved):
        level = 3 if w["level"] == "alert" else 2
        out.append({"key": f"{w['id']}|{w['level']}", "seen_as": (w["id"], w["level"]), "level": level,
                    "title": (f"Top-up needed: {w['symbol']} {w['text']}" if w["level"] == "alert" else f"Margin low: {w['symbol']}"),
                    "body": w["text"] if w["level"] != "alert" else "Add funds or sell now, before the broker squares off."})
    for sym in sorted({p["sym"] for p in positions}):
        px = fresh.get(sym)
        if not px or not px.get("prev"):
            continue
        band = (bands.get(sym) or {}).get("band")
        if band and px["p"] <= px["prev"] * (1 - band / 100) * 1.015:
            out.append({"key": f"lc|{sym}", "level": 3, "sym": sym, "title": f"{sym} (you hold it) at its lower circuit",
                        "body": f"₹{px['p']:,.2f}: selling may not fill. Check your position."})
            continue
        chg = (px["p"] / px["prev"] - 1) * 100
        level = next((lv for cut, lv in DROPS if chg <= -cut), 0)
        if level:
            out.append({"key": f"drop|{sym}|{level}", "level": level, "sym": sym, "title": f"{sym} (you hold it) {chg:.1f}% today",
                        "body": f"₹{px['p']:,.2f}, down from ₹{px['prev']:,.2f}."})
    return out


def main(now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    if not in_market(now) and "--force" not in sys.argv:
        print("[fastcheck] market closed: skipped")
        return 0
    passphrase = os.environ.get("POSITIONS_PASSPHRASE", "").strip()
    if not passphrase or not portfolio.ENC.exists():
        print("[fastcheck] no positions to check")
        return 0
    payload = decrypt(passphrase, json.loads(portfolio.ENC.read_text()))
    positions = [p for p in payload.get("positions") or [] if float(p.get("lev") or 1) >= 1]
    if not positions:
        print("[fastcheck] no positions")
        return 0
    snap = decrypt(passphrase, json.loads(portfolio.BROKER.read_text())) if portfolio.BROKER.exists() else None
    reported = portfolio.broker_avail(snap, now)
    base = load_json(PUB / "market.json", {}).get("prices") or {}
    rows = load_json(PUB / "mtf.json", None)
    mtf = {r["symbol"]: r for r in rows} if isinstance(rows, list) else None
    bands = load_json(PUB / "events.json", {}).get("bands") or {}
    today = now.astimezone(IST).date()
    fresh = today_only(fetch_prices(sorted({p["sym"] for p in positions})), base, today.isoformat())
    if not fresh:
        print("[fastcheck] no prices from today's session (holiday?): skipped")
        return 0
    items = checks(positions, payload.get("rates") or {}, base, fresh, reported, bands, mtf, today)

    day = today.isoformat()
    mine = load_json(FAST_SEEN, {})
    sent = set(mine.get("sent") or []) if mine.get("day") == day else set()
    refresh_sent = set(load_json(portfolio.SEEN, {}).get("sent") or [])
    site = os.environ.get("SITE_URL") or None
    msgs = []
    for i in sorted(items, key=lambda i: -i["level"]):
        k = tag(passphrase, day, "fast", i["key"])
        already = k in sent or ("seen_as" in i and tag(passphrase, day, *i["seen_as"]) in refresh_sent)
        if already:
            continue
        sent.add(k)
        prio = notify.PRIORITY_SURVEILLANCE if i["level"] == 3 else notify.PRIORITY_PORTFOLIO
        link = f"{site}#open={quote(i['sym'])}" if site and i.get("sym") else site
        msgs.append((i["title"], i["body"], prio, link))
    FAST_SEEN.write_text(json.dumps({"day": day, "sent": sorted(sent)}) + "\n")
    news_ids: list[str] = []
    try:
        news_msgs, news_ids = breaking_news(sorted({p["sym"] for p in positions}), now, site)
        msgs += news_msgs
    except Exception as e:  # noqa: BLE001 - news must never stop the margin warnings
        print(f"[fastcheck] news: {type(e).__name__}")
    print(f"[fastcheck] {len(msgs)} new messages")
    if msgs and notify.deliver(msgs, site) == 0 and news_ids:
        notify.mark_news_pushed(news_ids, now)
    return 0


NEWS_WINDOW = timedelta(minutes=90)  # how far back a headline still counts as breaking


def breaking_news(held: list[str], now: datetime, site: str | None) -> tuple[list[tuple], list[str]]:
    """Headlines on stocks you hold from the fast sources (channel feeds and the Telegram flashes, RedBox first),
    in the last NEWS_WINDOW, not pushed before (by this check or the 15-minute refresh). One message per stock."""
    from scrapers import news
    names = {r["symbol"]: r["name"] for r in load_json(ROOT / "data" / "nse" / "master.json", [])}
    names.update({r["symbol"]: r["name"] for r in load_json(PUB / "mtf.json", []) if isinstance(r, dict)})
    stocks = {s: news.names_for(s, names.get(s, s), set()) for s in held}
    stocks = {s: v for s, v in stocks.items() if v}
    if not stocks:
        return [], []
    sess = news.PoliteSession(referer="https://t.me/")
    since = now - NEWS_WINDOW
    items: list[dict] = []
    for src, ch in news.TELEGRAM.items():
        try:
            items += news.read_telegram(sess, ch, src, since)
        except Exception as e:  # noqa: BLE001
            print(f"[fastcheck] news {src}: {type(e).__name__}")
    for src, url in news.FEEDS:
        try:
            items += news.parse_rss(sess.get(url).text, src)
        except Exception:  # noqa: BLE001
            pass
    items = [it for it in items if it["at"] >= since and news.keep(it)]
    pushed = notify.news_pushed()
    msgs, ids = [], []
    for sym, its in sorted(news.match(items, stocks).items()):
        fresh = []
        for it in sorted(its, key=lambda x: x["at"], reverse=True):
            nid = news.item_id(it["t"])
            lab = news.label(it["t"])
            if nid in pushed or nid in ids or lab.get("roundup"):
                continue
            ids.append(nid)
            fresh.append({"t": it["t"], "src": it["src"], **lab})
        if fresh:
            bad = any(f.get("tone") == "down" or f.get("kind") in ("Regulatory", "Pledge") for f in fresh)
            msgs.append((f"News on {sym} (you hold it)", "\n".join(notify.news_line(f) for f in fresh[:6]),
                         notify.PRIORITY_SURVEILLANCE if bad else notify.PRIORITY_PORTFOLIO,
                         f"{site}#news={quote(sym)}" if site else None))
    return msgs, ids


if __name__ == "__main__":
    sys.exit(main())
