"""Market data that matters for an open MTF position.

- Prices for pinned stocks: Yahoo Finance daily chart (<SYMBOL>.NS): last price, previous close, day
  range, 52-week range, volume and 20-day average volume, last 30 closes. NSE's own quote API refuses
  servers, so Yahoo is used for prices only.
- Exchange margin per stock: NSE C_VAR1 file (VaR + extreme loss + ad hoc = applicable margin %).
  Brokers set MTF leverage from it, so a rise usually comes before a broker cut.
- F&O open interest vs market-wide limit (MWPL %): NSE combineoi file; 95% means the F&O ban.
- Delivery %: NSE bhavcopy (sec_bhavdata_full), kept as a rolling 30-session history for pinned stocks.
- Bulk and block deals: NSE bulk.csv / block.csv, kept for 7 days.
- Promoter pledge: NSE corporate-pledgedata (by company name; merge.py maps it to symbols).

Writes data/raw/market.json and data/market_hist.json. Each part that fails keeps its previous data.
"""

from __future__ import annotations

import csv
import io
import json
import sys
import zipfile

import requests
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

if __package__ in (None, ""):
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))
from scrapers.common import RAW_DIR, ROOT, PoliteSession, now_iso
from scrapers.holidays import FILE as HOLIDAYS_FILE
from scrapers.var_validation import collect_var

IST = timezone(timedelta(hours=5, minutes=30))
OUT = RAW_DIR / "market.json"
HIST = ROOT / "data" / "market_hist.json"
PINS = ROOT / "data" / "pins.json"

YAHOO = "https://query{n}.finance.yahoo.com/v8/finance/chart/{sym}.NS?range=3mo&interval=1d"
YAHOO_BSE = YAHOO.replace(".NS?", ".BO?")  # stocks listed only on BSE (NSDL; NSE itself)
VAR = "https://nsearchives.nseindia.com/archives/nsccl/var/C_VAR1_{d}_{v}.DAT"
MWPL = "https://nsearchives.nseindia.com/archives/nsccl/mwpl/combineoi_{d}.zip"
BHAV = "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d}.csv"
BULK = "https://nsearchives.nseindia.com/content/equities/bulk.csv"
BLOCK = "https://nsearchives.nseindia.com/content/equities/block.csv"
PLEDGE = "https://www.nseindia.com/api/corporate-pledgedata?index=equities"
PLEDGE_PAGE = "https://www.nseindia.com/companies-listing/corporate-filings-pledged-data"
LOOKBACK = 6  # days to search back for the latest daily file
HIST_SESSIONS = 30
PRICE_LANES = 4  # parallel price lanes, each one request a second
DEAL_DAYS = 7


def num(v) -> float | None:
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def parse_yahoo(payload: dict) -> dict | None:
    res = (payload.get("chart") or {}).get("result") or []
    if not res:
        return None
    r = res[0]
    m = r.get("meta") or {}
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    days = [datetime.fromtimestamp(t, IST).date().isoformat() for t in r.get("timestamp") or []]
    bars = [(d, c, v) for d, c, v in zip(days, q.get("close") or [], q.get("volume") or []) if c is not None]
    price = m.get("regularMarketPrice")
    if not bars or price is None:
        return None
    last_day = datetime.fromtimestamp(m.get("regularMarketTime") or 0, IST).date().isoformat()
    past = [b for b in bars if b[0] < last_day]  # completed sessions before the latest one
    prev = past[-1][1] if past else None
    vols = [v for _, _, v in past[-20:] if v]
    return {
        "p": round(price, 2),
        "prev": round(prev, 2) if prev else None,
        "prevDate": past[-1][0] if past else None,
        "chg": round((price / prev - 1) * 100, 2) if prev else None,
        "dayHi": m.get("regularMarketDayHigh"),
        "dayLo": m.get("regularMarketDayLow"),
        "hi52": m.get("fiftyTwoWeekHigh"),
        "lo52": m.get("fiftyTwoWeekLow"),
        "vol": m.get("regularMarketVolume"),
        "avgVol": round(sum(vols) / len(vols)) if vols else None,
        "date": last_day,
        "t": m.get("regularMarketTime"),
        "closes": [[d, round(c, 2)] for d, c, _ in bars[-30:]],
    }


def parse_var(text: str) -> dict:
    """{symbol: {m: applicable margin %, adhoc: %}} from a C_VAR1 file (EQ preferred over BE/BZ)."""
    out = {}
    for line in text.splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) < 10 or f[0] != "20":
            continue
        sym, series = f[1].upper(), f[2]
        if series not in ("EQ", "BE", "BZ") or (sym in out and out[sym]["series"] == "EQ"):
            continue
        out[sym] = {"m": num(f[9]), "adhoc": num(f[8]), "series": series}
    return {k: {"m": v["m"], "adhoc": v["adhoc"]} for k, v in out.items()}


def parse_mwpl(csv_text: str) -> dict:
    """{symbol: {pct, ban}}: futures-equivalent OI as % of the market-wide position limit."""
    out = {}
    for r in csv.DictReader(io.StringIO(csv_text)):
        r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
        sym, mwpl, fut = r.get("NSE Symbol", "").upper(), num(r.get("MWPL")), num(r.get("Future Equivalent Open Interest"))
        if sym and mwpl:
            out[sym] = {"pct": round(fut / mwpl * 100, 1) if fut is not None else None,
                        "ban": "no fresh" in r.get("Limit for Next Day", "").lower()}
    return out


def parse_bhav(text: str, symbols: set[str]) -> dict:
    """{symbol: [delivery %, traded qty, official close]} for EQ rows of the given symbols."""
    out = {}
    for r in csv.DictReader(io.StringIO(text)):
        r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
        sym = r.get("SYMBOL", "").upper()
        if sym in symbols and r.get("SERIES") in ("EQ", "BE", "BZ"):
            out[sym] = [num(r.get("DELIV_PER")), num(r.get("TTL_TRD_QNTY")), num(r.get("CLOSE_PRICE"))]
    return out


def bhav_date(text: str) -> str | None:
    """The session a bhavcopy is for (its DATE1 column). On a market holiday NSE's file for that date
    repeats the previous session (10 Nov 2026 held 9 Nov's data), so the name alone can't be trusted."""
    for r in csv.DictReader(io.StringIO(text)):
        r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
        try:
            return datetime.strptime(r.get("DATE1", ""), "%d-%b-%Y").date().isoformat()
        except ValueError:
            return None
    return None


def fix_prev(prices: dict, hist: dict) -> int:
    """Use NSE's official close (bhavcopy) as the previous close. Yahoo's daily bars sometimes miss the last
    session during market hours, and then "today's change" is measured from two sessions back: a fall from
    yesterday shows up again as today's (ENTERO, 12 Nov 2026). Returns how many prices were corrected."""
    fixed = 0
    for sym, p in prices.items():
        session = p.get("date")
        days = {d: row[2] for d, row in ((hist.get("deliv") or {}).get(sym) or {}).items()
                if len(row) > 2 and row[2] and session and d < session}
        if not days:
            continue
        day = max(days)
        if p.get("prevDate") and day < p["prevDate"]:
            continue  # NSE's file for the last session isn't in yet: Yahoo's is newer
        close = round(days[day], 2)
        if p.get("prev") != close or p.get("prevDate") != day:
            fixed += 1
        p.update(prev=close, prevDate=day, chg=round((p["p"] / close - 1) * 100, 2) if p.get("p") else None)
    return fixed


def parse_deals(text: str, kind: str) -> list[dict]:
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
        try:
            d = datetime.strptime(r.get("Date", ""), "%d-%b-%Y").date().isoformat()
        except ValueError:
            continue
        sym = r.get("Symbol", "").upper()
        if sym:
            out.append({"symbol": sym, "date": d, "kind": kind, "client": r.get("Client Name", ""),
                        "side": r.get("Buy/Sell", "").upper(), "qty": num(r.get("Quantity Traded")),
                        "price": num(r.get("Trade Price / Wght. Avg. Price"))})
    return out


def parse_pledge(payload: dict) -> list[dict]:
    out = []
    for r in (payload or {}).get("data") or []:
        pct = num(r.get("percPromoterShares"))
        if r.get("comName") and pct is not None:
            out.append({"name": r["comName"].strip(), "pct": pct, "promoter": num(r.get("percPromoterHolding")),
                        "asOf": (r.get("broadcastDt") or "")[:11]})
    return out


def latest(s: PoliteSession, url_for, today: date):
    """Fetch the newest daily file that exists within LOOKBACK days: (date, response)."""
    for back in range(LOOKBACK + 1):
        d = today - timedelta(days=back)
        for url in url_for(d.strftime("%d%m%Y")):
            try:
                r = s.s.get(url, timeout=30)
                if r.status_code == 200 and len(r.content) > 200:
                    return d.isoformat(), r
            except Exception:  # noqa: BLE001
                pass
    raise RuntimeError("no file in the last %d days" % LOOKBACK)



def expected_var_session(today: date, calendar: dict, now: datetime) -> date:
    """Conservative session date from the existing NSE CM holiday calendar.
    Missing/stale calendar is not evidence that the exchange is open.
    """
    if not isinstance(calendar, dict) or not isinstance(calendar.get("days"), dict):
        raise ValueError("missing NSE CM holiday calendar")
    days = calendar["days"]
    stamp = calendar.get("at")
    if not isinstance(stamp, str):
        raise ValueError("missing NSE CM calendar timestamp")
    updated = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if updated.utcoffset() is None or now.utcoffset() is None:
        raise ValueError("invalid NSE CM calendar timestamp")
    age = now - updated
    if age < -timedelta(minutes=5) or age > timedelta(hours=36):
        raise ValueError("NSE CM holiday calendar is stale")
    # Require dated coverage for the year; older holiday lists cannot prove a
    # new year's weekdays are trading days. Retain previous on uncertainty.
    def has_year(d: date) -> bool:
        return sum(isinstance(k, str) and len(k) == 10 and k.startswith(f"{d.year:04d}-")
                   for k in days) >= 5

    for back in range(15):
        day = today - timedelta(days=back)
        if not has_year(day):
            raise ValueError("NSE CM holiday calendar lacks session-year coverage")
        reason = days.get(day.isoformat())
        if reason and ("muhurat" in str(reason).lower() or str(reason).rstrip().endswith("*")):
            # The current holiday schema cannot prove a special session's
            # opening status. Leave VaR stale rather than infer it.
            raise ValueError("NSE special trading session requires verification")
        if day.weekday() < 5 and day.isoformat() not in days:
            return day
    raise ValueError("no verified recent NSE trading session")


def collect_market_var(session, today: date, previous: dict, *,
                       calendar: dict, now: datetime) -> tuple[dict, dict]:
    """Bridge validated C_VAR1 collector to market.json's established shape."""
    prior = previous.get("var") or {}
    prior_source = (previous.get("sources") or {}).get("var") or {}

    def retain(reason, diagnostics=None):
        # Consumers of market.json expect date/rows and source metadata. Never
        # replace them with an unverified latest batch or shift fetchedAt.
        status = "stale" if prior.get("rows") else "failed"
        source = {k: v for k, v in prior_source.items()
                  if k not in ("attempts", "failures", "attemptedCandidate", "attemptedAt")}
        source.update(status=status, error=reason,
                      lastSuccessAt=prior_source.get("lastSuccessAt") or prior_source.get("fetchedAt"),
                      attemptedAt=now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"))
        if diagnostics:
            for key in ("attemptedAt", "attempts", "failures"):
                if key in diagnostics:
                    source[key] = diagnostics[key]
            if ("sourceUrl" in diagnostics and "sha256" in diagnostics and diagnostics.get("date")
                    and (diagnostics.get("sha256"), diagnostics.get("batch"), diagnostics.get("date"))
                    != (prior_source.get("sha256"), prior_source.get("batch"), prior_source.get("date"))):
                candidate = {k: diagnostics[k] for k in ("sourceUrl", "batch", "date", "sha256", "count", "fetchedAt")
                             if k in diagnostics}
                source["attemptedCandidate"] = candidate
        return prior, source

    try:
        session_date = expected_var_session(today, calendar, now)
    except (ValueError, TypeError, OverflowError):
        return retain("NSE CM session date unverified; retain last good VaR")
    try:
        value, source = collect_var(session, session_date, prior, prior_source)
    except Exception as exc:  # noqa: BLE001 - one failed source does not stop the full refresh
        return retain(f"VaR collector failed: {type(exc).__name__}")
    if not isinstance(value, dict) or not isinstance(source, dict):
        return retain("VaR collector returned invalid data/metadata")
    if source.get("status") == "ok":
        prov = value.get("provenance") or {}
        if (value.get("date") != session_date.isoformat() or not value.get("rows")
                or prov.get("validated") is not True or not prov.get("sha256")
                or source.get("count") != len(value["rows"])
                or prov.get("selectedCount") != len(value["rows"])
                or (source.get("date"), source.get("sha256"), source.get("batch"), source.get("fetchedAt"))
                    != (value.get("date"), prov.get("sha256"), prov.get("batch"), prov.get("fetchedAt"))):
            return retain("VaR collector success lacks matching validated provenance")
    # The public merge's alert engine consumes VaR rows regardless of source
    # metadata. On an uncertain higher batch, keep last-good rows to avoid
    # treating a fallback as a new market-margin change.
    if source.get("status") != "ok" and prior.get("rows"):
        return retain(source.get("error") or "latest VaR batch unverified", source)
    return value, source


def main() -> int:
    today = datetime.now(IST).date()
    prev = json.loads(OUT.read_text()) if OUT.exists() else {}
    hist = json.loads(HIST.read_text()) if HIST.exists() else {"bhavTried": {}, "deliv": {}, "deals": []}
    pins = (json.loads(PINS.read_text()) if PINS.exists() else {}).get("pins", [])
    sources, out = {}, {}

    def part(name, fn, fallback):
        try:
            out[name] = fn()
            sources[name] = {"status": "ok", "fetchedAt": now_iso(), "error": None}
        except Exception as e:  # noqa: BLE001
            print(f"[market] {name} failed: {e}")
            out[name] = prev.get(name, fallback)
            sources[name] = {**(prev.get("sources") or {}).get(name, {}), "status": "stale" if out[name] else "failed",
                             "error": str(e)[:300]}

    def prices():
        # Four lanes, each still about one request a second (PoliteSession), so ~4x faster than one queue.
        from concurrent.futures import ThreadPoolExecutor

        got = {}

        def lane(chunk):
            ys = PoliteSession(referer="https://finance.yahoo.com/")
            out = {}
            for i, sym in chunk:
                try:
                    try:
                        r = ys.get(YAHOO.format(n=1 + i % 2, sym=quote(sym, safe="")))
                    except requests.HTTPError as e:
                        if "404" not in str(e):
                            raise
                        r = ys.get(YAHOO_BSE.format(n=1 + i % 2, sym=quote(sym, safe="")))
                    p = parse_yahoo(r.json())
                    if p:
                        out[sym] = p
                except Exception as e:  # noqa: BLE001 - one missing stock shouldn't fail the rest
                    print(f"[market] price {sym}: {e}")
            return out

        items = list(enumerate(pins))
        with ThreadPoolExecutor(PRICE_LANES) as pool:
            for part_ in pool.map(lane, [items[k::PRICE_LANES] for k in range(PRICE_LANES)]):
                got.update(part_)
        if pins and len(got) < len(pins) * 0.5:
            raise RuntimeError(f"prices for only {len(got)} of {len(pins)} pins")
        # A stock whose price failed this run keeps its last one, marked stale: dropping it would leave a holding
        # out of the margin maths (spare margin overstated).
        old = prev.get("prices") or {}
        for sym in pins:
            if sym not in got and sym in old:
                got[sym] = {**old[sym], "stale": True}
        return got

    ns = PoliteSession(referer="https://www.nseindia.com/")

    def mwpl():
        d, r = latest(ns, lambda d: [MWPL.format(d=d)], today)
        z = zipfile.ZipFile(io.BytesIO(r.content))
        name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        return {"date": d, "rows": parse_mwpl(z.read(name).decode("utf-8", "replace"))}

    def deliv():
        # Fill the rolling per-stock history with any session file not fetched yet.
        syms = set(pins)
        for back in range(HIST_SESSIONS + 15):
            d = today - timedelta(days=back)
            key = d.isoformat()
            if d.weekday() >= 5:
                continue
            # Recent sessions fetched before closes were kept are fetched again, once, for the close.
            stale = back <= 7 and hist["bhavTried"].get(key) == "ok" and any(
                len(v) < 3 for s_, days in hist["deliv"].items() if s_ in syms for k_, v in days.items() if k_ == key)
            if key in hist["bhavTried"] and not stale:
                continue
            r = ns.s.get(BHAV.format(d=d.strftime("%d%m%Y")), timeout=30)
            if r.status_code == 200 and len(r.content) > 1000 and bhav_date(r.text) not in (None, key):
                hist["bhavTried"][key] = "holiday"  # the file repeats an earlier session
                for days in hist["deliv"].values():
                    days.pop(key, None)
            elif r.status_code == 200 and len(r.content) > 1000:
                for sym, row in parse_bhav(r.text, syms).items():
                    hist["deliv"].setdefault(sym, {})[key] = row
                hist["bhavTried"][key] = "ok"
            elif back > 1:  # today's or yesterday's file may still appear later
                hist["bhavTried"][key] = "missing"
        keep = (today - timedelta(days=HIST_SESSIONS * 2)).isoformat()
        hist["bhavTried"] = {k: v for k, v in hist["bhavTried"].items() if k >= keep}
        hist["deliv"] = {s: {d: v for d, v in sorted(days.items())[-HIST_SESSIONS:]}
                         for s, days in hist["deliv"].items() if s in syms}
        return {s: hist["deliv"][s] for s in syms if s in hist["deliv"]}

    def deals():
        new = parse_deals(ns.get(BULK).text, "bulk") + parse_deals(ns.get(BLOCK).text, "block")
        cutoff = (today - timedelta(days=DEAL_DAYS)).isoformat()
        seen, keep = set(), []
        for d in new + hist.get("deals", []):
            k = (d["symbol"], d["date"], d["kind"], d["client"], d["side"], d["qty"])
            if d["date"] >= cutoff and k not in seen:
                seen.add(k)
                keep.append(d)
        hist["deals"] = keep
        return keep

    def pledge():
        s = PoliteSession(referer=PLEDGE_PAGE)
        s.s.headers["Accept"] = "application/json, text/plain, */*"
        s.get(PLEDGE_PAGE)
        rows = parse_pledge(s.get(PLEDGE).json())
        if len(rows) < 100:
            raise RuntimeError(f"only {len(rows)} pledge rows")
        return rows

    part("prices", prices, {})
    if "--prices-only" in sys.argv:
        # Quick sync (Refresh button): everything except prices stays as the last full refresh left it.
        for k in ("var", "mwpl", "deliv", "deals", "pledge"):
            out[k] = prev.get(k, [] if k in ("deals", "pledge") else {})
            sources[k] = (prev.get("sources") or {}).get(k, {"status": "stale", "fetchedAt": None, "error": None})
    else:
        try:
            calendar = json.loads(HOLIDAYS_FILE.read_text())
        except (OSError, ValueError):
            calendar = {}
        out["var"], sources["var"] = collect_market_var(
            ns.s, today, prev, calendar=calendar, now=datetime.now(timezone.utc)
        )
        if sources["var"].get("status") != "ok":
            print(f"[market] var {sources['var'].get('status')}: {sources['var'].get('error')}")
        part("mwpl", mwpl, {})
        part("deliv", deliv, {})
        part("deals", deals, [])
        part("pledge", pledge, [])

    if out.get("prices"):
        n = fix_prev(out["prices"], hist)
        if n:
            print(f"[market] previous close from NSE's bhavcopy for {n} stocks")
    HIST.write_text(json.dumps(hist, separators=(",", ":")) + "\n")
    OUT.write_text(json.dumps({"fetchedAt": now_iso(), "sources": sources, **out}, separators=(",", ":")) + "\n")
    print("[market] " + ", ".join(f"{k}: {v['status']}" for k, v in sources.items())
          + f"; prices {len(out['prices'])}/{len(pins)}")
    return 0 if any(v["status"] == "ok" for v in sources.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
