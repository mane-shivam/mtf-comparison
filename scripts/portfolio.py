"""Private portfolio checks and the morning summary.

Positions are synced from the site as data/positions.enc.json, encrypted in the browser (AES-GCM-256,
key from the passphrase via PBKDF2-SHA256). With the same passphrase in the POSITIONS_PASSPHRASE
repository secret, this script decrypts them in the Actions runner and:

- warns when a position is at or within 3% of its margin top-up price, once a day per position;
- once a day, at the first run from 08:00 IST, builds a morning summary: portfolio P&L and interest,
  results due in the next 7 days for pinned stocks, and the last day's serious alerts.

Nothing readable about the positions is committed. Warnings and the summary go to gitignored files
(data/private_alerts.json, data/summary.json) that scripts/notify.py sends. The only committed state is
data/portfolio_seen.json: the summary date and keyed hashes of the warnings already sent, which reveal
nothing without the passphrase.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # scrapers.holidays
from scrapers.holidays import is_trading_day  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
ENC = ROOT / "data" / "positions.enc.json"
BROKER = ROOT / "data" / "broker.enc.json"
SEEN = ROOT / "data" / "portfolio_seen.json"
PRIVATE = ROOT / "data" / "private_alerts.json"
SUMMARY = ROOT / "data" / "summary.json"
RISK = ROOT / "data" / "risk_check.json"  # gitignored: the 09:05 risk check, for notify.py
RISK_FROM, RISK_UNTIL = (9, 0), (10, 30)  # IST: sent with the first run from 09:00, before the 09:15 open
HELD = ROOT / "data" / "held.json"  # gitignored: stocks held, per broker, so notify.py can rank portfolio alerts
PUB = ROOT / "public" / "data"
IST = timezone(timedelta(hours=5, minutes=30))
CALL_WARN = 3.0  # % above the top-up price that counts as close (same as the site)
SUMMARY_HOUR = 8
LABEL = {"kotak": "Kotak Neo", "rupeezy": "Rupeezy"}
SHORT = {"kotak": "Kotak", "rupeezy": "Rupeezy"}
# MTF interest, % a year: RATE_BASE before the first change, then each change from its date (same as the
# site). Kotak: 9.69% to 30 Nov 2026, 9.99% from 1 Dec 2026.
RATE_BASE = {"kotak": 9.69, "rupeezy": 10.99}
RATE_HISTORY = {"kotak": [("2026-12-01", 9.99)], "rupeezy": []}


def rate_on(broker: str, day: date) -> float:
    r = RATE_BASE.get(broker, 10.0)
    for start, v in RATE_HISTORY.get(broker, []):
        if day.isoformat() >= start:
            r = v
    return r


def custom_rate(broker: str, rates: dict) -> float | None:
    """A rate set in the site's calculator (the old default saved by an earlier version isn't one)."""
    v = (rates.get(broker) or {}).get("interest")
    return None if v is None or float(v) == RATE_BASE.get(broker) else float(v)


def accrued_rate_days(broker: str, rates: dict, bought: date, today: date) -> float:
    """Sum of each charged day's rate, from the day after buying to today: interest = funded x this / 36500."""
    c = custom_rate(broker, rates)
    days = max(0, (today - bought).days)
    if c is not None:
        return c * days
    return sum(rate_on(broker, bought + timedelta(days=k)) for k in range(1, days + 1))


def decrypt(passphrase: str, f: dict) -> dict:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    b = lambda s: base64.b64decode(s)  # noqa: E731
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=b(f["salt"]), iterations=int(f["iter"])).derive(
        passphrase.encode())
    return json.loads(AESGCM(key).decrypt(b(f["iv"]), b(f["data"]), None))


def rupees(x: float, signed: bool = False) -> str:
    s = f"₹{abs(x):,.0f}"
    if signed:
        return ("+" if x >= 0 else "−") + s
    return ("−" if x < 0 else "") + s


def metrics(pos: dict, px: dict | None, rates: dict, today: date) -> dict:
    lev = max(1.0, float(pos["lev"]))
    buy = pos["qty"] * pos["price"]
    funded = buy - buy / lev
    bought = date.fromisoformat(pos["date"])
    rate = custom_rate(pos["broker"], rates) or rate_on(pos["broker"], today)  # today's rate, for per day
    interest = funded * accrued_rate_days(pos["broker"], rates, bought, today) / 36500
    # Cash actually put in: a lot bought with spare margin (e.g. unrealised gains) has less than its margin.
    cash = min(buy / lev, max(0.0, float(pos["cash"]))) if pos.get("cash") is not None else buy / lev
    m = {"buy": buy, "own": cash, "debt": buy - cash, "funded": funded, "interest": interest, "perDay": funded * rate / 36500,
         "ltp": None, "value": None, "gross": None, "day": None, "call": None, "dist": None}
    if lev > 1:
        m["call"] = (funded + interest) / (pos["qty"] * (1 - 1 / lev))
    if not px or not px.get("p"):
        return m
    p = px["p"]
    m.update(ltp=p, value=pos["qty"] * p, gross=pos["qty"] * p - m["buy"])
    base = pos["price"] if pos["date"] >= (px.get("date") or "") else px.get("prev")
    if base:
        m["day"] = pos["qty"] * (p - base)
    if m["call"]:
        m["dist"] = (p / m["call"] - 1) * 100
    return m


def margin_pct(pos: dict, mtf: dict | None) -> float:
    """The broker's margin for this stock today (% of value), from public/data/mtf.json; 100 if no longer funded."""
    if mtf is None:
        return 100 / max(1.0, float(pos["lev"]))
    c = (mtf.get(pos["sym"]) or {}).get(pos["broker"])
    if not c or c.get("lev", 0) <= 1:
        return 100.0
    return float(c.get("ownPct") or 100 / c["lev"])


def broker_avail(snapshot: dict | None, now: datetime) -> dict:
    """Each broker's own free-margin figure from data/broker.enc.json (Kotak's net limit, Rupeezy's net
    available funds), if read in the last 26 hours. Same rule as the site."""
    out: dict = {}
    for b, x in ((snapshot or {}).get("brokers") or {}).items():
        raw = (x or {}).get("raw") or {}
        part = "limits" if b == "kotak" else "funds"
        if not x.get("at") or ((raw.get("_errors") or {}).get(part) and not (raw.get("_stale") or {}).get(part)):
            continue
        at = (raw.get("_stale") or {}).get(part) or x["at"]
        try:
            age = now - datetime.fromisoformat(str(at).replace("Z", "+00:00"))
            v = float(raw["limits"]["Net"]) if b == "kotak" else float(
                (raw["funds"].get("nse") or raw["funds"].get("exchange_combined"))["net_available"])
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        # An older figure (a sync failed since: Rupeezy's sign-in expired) still stands; moved_avail() carries it
        # forward by the price moves since it was read.
        if age < timedelta(hours=26):
            out[b] = v
    return out


def figure_at(snapshot: dict | None, b: str) -> datetime | None:
    x = ((snapshot or {}).get("brokers") or {}).get(b) or {}
    raw = x.get("raw") or {}
    at = (raw.get("_stale") or {}).get("limits" if b == "kotak" else "funds") or x.get("at")
    try:
        return datetime.fromisoformat(str(at).replace("Z", "+00:00")) if at else None
    except ValueError:
        return None


def moved_avail(snapshot: dict | None, now: datetime, positions: list[dict], prices: dict, mtf: dict | None) -> dict:
    """Each broker's free-margin figure carried to the current prices: + each held lot's change in value since the
    figure was read, net of the margin that value needs. The base price is the one saved with the sync; for an
    older sync without it, a figure read before today's open is at yesterday's close."""
    out = {}
    for b, v in broker_avail(snapshot, now).items():
        x = ((snapshot or {}).get("brokers") or {}).get(b) or {}
        px_at = x.get("px") or {}
        at = figure_at(snapshot, b)
        today = now.astimezone(IST).date().isoformat()
        before_open = at is not None and (at.astimezone(IST).date().isoformat() < today
                                          or (at.astimezone(IST).hour, at.astimezone(IST).minute) < (9, 15))
        d = 0.0
        for p in positions:
            if p.get("broker") != b or float(p.get("lev") or 1) <= 1:
                continue
            cur = prices.get(p["sym"]) or {}
            if not cur.get("p"):
                continue
            base = px_at.get(p["sym"])
            if base is None and before_open and cur.get("date") == today:
                base = cur.get("prev")
            if base is None:
                continue
            d += p["qty"] * (cur["p"] - base) * (1 - margin_pct(p, mtf) / 100)
        out[b] = v + d
    return out


def broker_held(snapshot: dict | None, now: datetime) -> dict[str, set[str]]:
    """Stocks each broker says you hold in its latest sync (read at the start of every refresh), so a stock is
    known as held even before the site saves your positions: Kotak's holdings plus its last two days' net buys
    (its holdings list only settled shares), and Rupeezy's delivery/MTF positions and holdings. Syncs older
    than 26 hours are ignored."""
    sym = lambda v: re.sub(r"-(EQ|BE|BZ|SM|ST)$", "", str(v or "").upper()).strip()  # noqa: E731
    num = lambda v: float(str(v).replace(",", "")) if str(v or "").strip() else 0.0  # noqa: E731
    out: dict[str, set[str]] = {}
    for b, x in ((snapshot or {}).get("brokers") or {}).items():
        x = x or {}
        raw = x.get("raw") or {}
        try:
            if not x.get("at") or now - datetime.fromisoformat(str(x["at"]).replace("Z", "+00:00")) > timedelta(hours=26):
                continue
        except ValueError:
            continue
        rows: list[dict] = []
        for part in ("holdings", "positions"):
            d = (raw.get(part) or {}).get("data") if isinstance(raw.get(part), dict) else None
            rows += d if isinstance(d, list) else (d.get("net") or []) if isinstance(d, dict) else []
        have: dict[str, float] = {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            seg = str(r.get("exchangeSegment") or r.get("exchange") or r.get("exSeg") or "").upper()
            if re.search(r"INTRADAY|MIS", str(r.get("product") or r.get("prod") or "").upper()):
                continue
            if "FO" in seg.replace("FOR", "") or str(r.get("option_type") or "").upper() in ("CE", "PE") \
                    or re.search(r"FUT|OPT", str(r.get("instrument_type") or r.get("instrument") or "").upper()):
                continue
            q = num(r.get("quantity") if r.get("quantity") is not None else r.get("qty") or r.get("netQty") or 0)
            s_ = sym(r.get("symbol") or r.get("displaySymbol") or r.get("trdSym"))
            if s_ and q > 0:
                have[s_] = max(have.get(s_, 0), q)
        # Recent buys not yet in a settled holdings list.
        since = (now.astimezone(IST).date() - timedelta(days=4)).isoformat()
        net: dict[str, float] = {}
        for f in x.get("fills") or []:
            if f.get("d", "") >= since:
                net[f["sym"]] = net.get(f["sym"], 0) + (f["qty"] if f.get("side") == "B" else -f["qty"])
        for s_, q in net.items():
            if q > 0:
                have[s_] = have.get(s_, 0) + q
        for s_ in have:
            out.setdefault(s_, set()).add(b)
    return out


def accounts(positions: list[dict], prices: dict, rates: dict, today: date, mtf: dict | None = None,
             reported: dict | None = None) -> list[dict]:
    """Margin per broker account, as brokers check it: a gain on one stock covers a loss on another.

    needed = sum(value x the broker's margin % for that stock today), equity = sum(value - broker's money - interest), spare = equity - needed,
    fall = % every holding can drop together before spare reaches zero (same as the site).
    When the broker reports its own free margin, that is the spare (it counts charges, interest and
    withdrawals taken from cash, idle cash, and its exact margin per stock); equity follows from it.
    """
    out = []
    for broker in LABEL:
        value = needed = equity = 0.0
        n = 0
        for pos in positions:
            if pos["broker"] != broker:
                continue
            m = metrics(pos, prices.get(pos["sym"]), rates, today)
            lev = max(1.0, float(pos["lev"]))
            if m["value"] is None or lev <= 1:
                continue
            n += 1
            value += m["value"]
            needed += m["value"] * margin_pct(pos, mtf) / 100
            equity += m["value"] - m["debt"] - m["interest"]  # cash in + unrealised P&L - interest
        if not n:
            continue
        if reported and broker in reported:
            equity = needed + reported[broker]
        spare, sens = equity - needed, value - needed
        out.append({"broker": broker, "n": n, "needed": needed, "equity": equity, "spare": spare,
                    "fall": spare / sens * 100 if sens > 0 else None})
    return out


def warnings(positions: list[dict], prices: dict, rates: dict, today: date, mtf: dict | None = None,
             reported: dict | None = None) -> list[dict]:
    out = []
    for a in accounts(positions, prices, rates, today, mtf, reported):
        label = SHORT[a["broker"]]
        if a["spare"] < 0:
            level, text = "alert", f"{rupees(-a['spare'])} short"
        elif a["fall"] is not None and a["fall"] <= CALL_WARN:
            level, text = "watch", f"{a['fall']:.1f}% from a top-up ({rupees(a['spare'])} spare)"
        else:
            continue
        out.append({"id": a["broker"], "symbol": label, "name": label, "level": level, "text": text, "link": None})
    return out


def tag(passphrase: str, *parts: str) -> str:
    return hmac.new(passphrase.encode(), "|".join(parts).encode(), hashlib.sha256).hexdigest()[:20]


def results_due(pins: list[str], events: dict, today: date, days: int = 7) -> list[str]:
    end = (today + timedelta(days=days)).isoformat()
    out = []
    for sym in pins:
        for e in events.get(sym, []):
            if e["kind"] == "meeting" and "Results" in e["title"] and today.isoformat() <= e["date"] <= end:
                out.append((e["date"], sym))
                break
    return [f"{sym} {datetime.fromisoformat(d).strftime('%a')}" for d, sym in sorted(out)]


def summary(payload: dict | None, prices: dict, pins: list[str], events: dict, alerts: list[dict],
            now: datetime, held: dict[str, set[str]], mtf: dict | None = None, reported: dict | None = None) -> dict:
    today = now.date()
    lines: list[str] = []
    if payload is not None:
        pos = payload.get("positions") or []
        ms = [(p, metrics(p, prices.get(p["sym"]), payload.get("rates") or {}, today)) for p in pos]
        priced = [(p, m) for p, m in ms if m["value"] is not None]
        if pos:
            own = sum(m["own"] for _, m in ms)
            gross = sum(m["gross"] for _, m in priced)
            day = sum(m["day"] or 0 for _, m in priced)
            invest = sum(m["buy"] for _, m in priced)
            pct = gross / invest * 100 if invest else 0
            lines.append(f"P&L {rupees(gross, True)} ({pct:+.1f}%), last session {rupees(day, True)}")
            lines.append(f"Interest {rupees(sum(m['perDay'] for _, m in ms))}/day")
            margin = [f"{SHORT[a['broker']]} {rupees(-a['spare'])} short" if a["spare"] < 0
                      else f"{SHORT[a['broker']]} {a['fall'] or 0:.1f}% headroom"
                      for a in accounts(pos, prices, payload.get("rates") or {}, today, mtf, reported)]
            if margin:
                lines.append("Margin: " + ", ".join(margin))
            movers = sorted(priced, key=lambda x: x[1]["day"] or 0)
            if len(movers) >= 2:
                lo, hi = movers[0], movers[-1]
                lines.append(f"Movers: {hi[0]['sym']} {rupees(hi[1]['day'] or 0, True)}, "
                             f"{lo[0]['sym']} {rupees(lo[1]['day'] or 0, True)}")
        booked = float(payload.get("start") or 0) + sum(c["pnl"] for c in payload.get("closed") or [])
        if booked:
            lines.append(f"Booked {rupees(booked, True)}")
    due = results_due(pins, events, today)
    if due:
        lines.append("Results: " + ", ".join(due))
    since = (now - timedelta(hours=24)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    recent = [a for a in alerts if a["at"] >= since and a["level"] in ("alert", "watch")]
    if recent:
        mine = [a for a in recent if is_mine(a, held)]
        serious = [a for a in recent if a["level"] == "alert"]
        lines.append(f"24h: {len(recent)} flag{'s' if len(recent) != 1 else ''}" + (f", {len(mine)} held" if held else ""))
        for a in sorted(serious, key=lambda a: not is_mine(a, held))[:3]:
            lines.append(f"🔴 {a['symbol']}: {a['text']}")
    if not lines:
        lines.append("Nothing new on your watchlist")
    return {"title": f"Morning summary, {today.strftime('%a %-d %b')}", "lines": lines}


def risk_check(held: dict[str, set[str]], positions: list[dict], prices: dict, rates: dict, today: date,
               events: dict, ban: dict, bands: dict, surv: dict, news: dict, mtf: dict | None,
               reported: dict | None, now: datetime) -> dict:
    """Before the open: what can hurt each stock you hold today. Results, board meetings or an ex-date today; in
    the F&O ban; in ASM/GSM/ESM; a tight circuit band or trade-to-trade; a broker asking more margin than when you
    bought; news since yesterday evening. Then each account's headroom: the gap-down that would mean a top-up."""
    day = today.isoformat()
    since = (now.astimezone(IST).replace(hour=18, minute=0, second=0, microsecond=0) - timedelta(days=1))
    since_s = since.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    lines, n = [], 0
    for sym in sorted(held):
        why = []
        for e in events.get(sym, []):
            if e.get("date") == day:
                why.append(("📅 " + e["title"]) if e.get("kind") == "meeting" else f"📅 {e['title']} (ex-date)")
        if sym in (ban.get("symbols") or []) and ban.get("date") == day:
            why.append("⛔ in the F&O ban today")
        for x in surv.get(sym) or []:
            why.append(f"🚨 {x['list']}{(' stage ' + x['stage']) if x.get('stage') else ''}")
        b = bands.get(sym) or {}
        if b.get("series") in ("BE", "BZ"):
            why.append(f"trade-to-trade ({b['series']})")
        if b.get("band") and b["band"] <= 5:
            why.append(f"{b['band']}% circuit band")
        for p in positions:
            if p["sym"] != sym:
                continue
            now_pct, at_buy = margin_pct(p, mtf), 100 / max(1.0, float(p["lev"]))
            if now_pct >= at_buy + 5:
                why.append(f"{SHORT[p['broker']]} no longer funds it: full value needed" if now_pct >= 100 else
                           f"{SHORT[p['broker']]} now wants {now_pct:.0f}% margin (you bought at {at_buy:.0f}%)")
                break
        fresh = [x for x in news.get(sym) or [] if x["at"] >= since_s]
        if fresh:
            top = max(fresh, key=lambda x: x["at"])
            why.append(f"📰 {top['t']}" + (f" (+{len(fresh) - 1} more)" if len(fresh) > 1 else ""))
        if why:
            n += 1
            lines.append(f"{sym}: " + "; ".join(why))
    for a in accounts(positions, prices, rates, today, mtf, reported):
        label = SHORT[a["broker"]]
        if a["spare"] < 0:
            lines.append(f"💰 {label}: {rupees(-a['spare'])} short before the open: add funds or sell at 9:15")
        elif a["fall"] is not None:
            lines.append(f"💰 {label}: a {a['fall']:.1f}% gap-down across your holdings there means a top-up ({rupees(a['spare'])} spare)")
    short = any(a["spare"] < 0 for a in accounts(positions, prices, rates, today, mtf, reported))
    title = (f"Before the open: {n} of your stocks need a look" if n else "Before the open: nothing on your stocks today")
    return {"title": title, "lines": lines or ["Nothing found for today."], "urgent": bool(n) or short}


def is_mine(alert: dict, held: dict[str, set[str]]) -> bool:
    """An alert about a stock you hold; one about a single broker (a Rupeezy leverage cut) only if you hold
    the stock at that broker. Same rule as the site."""
    at = held.get(alert["symbol"])
    if not at:
        return False
    about = [b for b, name in SHORT.items() if re.search(rf"\b{name}\b", alert["text"], re.I)]
    return not about or any(b in at for b in about)


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return default


def main(now: datetime | None = None) -> int:
    now = (now or datetime.now(timezone.utc)).astimezone(IST)
    today = now.date()
    for p in (PRIVATE, SUMMARY, HELD, RISK):
        p.unlink(missing_ok=True)
    seen = load_json(SEEN, {"summary": None, "sent": []})
    passphrase = os.environ.get("POSITIONS_PASSPHRASE", "").strip()
    market = load_json(PUB / "market.json", {})
    prices = market.get("prices") or {}
    rows = load_json(PUB / "mtf.json", None)
    mtf = {r["symbol"]: r for r in rows} if isinstance(rows, list) else None

    payload = None
    reported: dict = {}
    broker_snap = None
    from_broker: dict[str, set[str]] = {}
    if passphrase and BROKER.exists():
        try:
            snap = decrypt(passphrase, json.loads(BROKER.read_text()))
            broker_snap = snap
            from_broker = broker_held(snap, now)
        except Exception as e:  # noqa: BLE001
            print(f"[portfolio] broker figures unavailable: {type(e).__name__}")
    if passphrase and ENC.exists():
        try:
            payload = decrypt(passphrase, json.loads(ENC.read_text()))
        except Exception as e:  # noqa: BLE001
            print(f"[portfolio] could not decrypt positions (wrong passphrase?): {type(e).__name__}")
    elif not passphrase:
        print("[portfolio] POSITIONS_PASSPHRASE not set: no top-up warnings")

    # Held = your positions on the site, plus what the brokers' own sync says you hold (a stock bought since the
    # site last saved still counts), so an ASM/GSM entry on it is sent at the top priority.
    holding: dict[str, set[str]] = {k: set(v) for k, v in from_broker.items()}
    for p in (payload or {}).get("positions") or []:
        holding.setdefault(p["sym"], set()).add(p["broker"])
    if holding:
        HELD.write_text(json.dumps({k: sorted(v) for k, v in holding.items()}) + "\n")
    if payload is not None:
        fresh, sent = [], set(seen.get("sent") or [])
        day = today.isoformat()
        # The 5-minute check (scripts/fastcheck.py) may have sent it already.
        fast = load_json(ROOT / "data" / "fast_seen.json", {})
        fast_sent = set(fast.get("sent") or []) if fast.get("day") == day else set()
        reported = moved_avail(broker_snap, now, payload.get("positions") or [], prices, mtf)
        for w in warnings(payload.get("positions") or [], prices, payload.get("rates") or {}, today, mtf, reported):
            b = w.pop("id")
            k = tag(passphrase, day, b, w["level"])
            if tag(passphrase, day, "fast", f"{b}|{w['level']}") in fast_sent:
                sent.add(k)
            if k not in sent:
                fresh.append(w)
                sent.add(k)
        if fresh:
            PRIVATE.write_text(json.dumps(fresh, ensure_ascii=False, indent=1) + "\n")
        # Only today's tags matter; older ones can't repeat.
        seen["sent"] = [k for k in sent if k in {tag(passphrase, day, b, lv) for b in LABEL for lv in ("alert", "watch")}]
        print(f"[portfolio] checked; {'new top-up warnings' if fresh else 'no new top-up warnings'}")

    if now.hour >= SUMMARY_HOUR and seen.get("summary") != today.isoformat():
        pins = load_json(ROOT / "data" / "pins.json", {}).get("pins") or []
        events = load_json(PUB / "events.json", {}).get("events") or {}
        alerts = load_json(PUB / "alerts.json", [])
        held: dict[str, set[str]] = {}
        for p in (payload or {}).get("positions") or []:
            held.setdefault(p["sym"], set()).add(p["broker"])
        SUMMARY.write_text(json.dumps(summary(payload, prices, pins, events, alerts, now, held, mtf, reported), ensure_ascii=False,
                                      indent=1) + "\n")
        seen["summary"] = today.isoformat()
        print("[portfolio] morning summary ready")

    hm = (now.hour, now.minute)
    if (payload is not None or holding) and is_trading_day(now.astimezone(IST).date()) and RISK_FROM <= hm <= RISK_UNTIL and seen.get("risk") != today.isoformat():
        ev = load_json(PUB / "events.json", {})
        news = load_json(PUB / "news.json", {}).get("stocks") or {}
        surv = load_json(PUB / "surveillance.json", {})
        RISK.write_text(json.dumps(risk_check(holding, (payload or {}).get("positions") or [], prices,
                                              (payload or {}).get("rates") or {}, today, ev.get("events") or {},
                                              ev.get("ban") or {}, ev.get("bands") or {}, surv, news, mtf, reported, now),
                                   ensure_ascii=False, indent=1) + "\n")
        seen["risk"] = today.isoformat()
        print("[portfolio] risk check ready")

    SEEN.write_text(json.dumps(seen, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
