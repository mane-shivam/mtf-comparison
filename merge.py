"""Merge the three broker lists into public/data/*.json.

Reads   data/raw/<broker>.json (+ .error.json), data/nse/master.json, data/overrides.csv
Writes  public/data/mtf.json, meta.json, unmatched.json, history.json
        data/history/YYYY-MM-DD.json (one snapshot per IST day, overwritten on each run)
"""

from __future__ import annotations

import csv
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import alerts

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "data" / "raw"
HISTORY = ROOT / "data" / "history"
MASTER = ROOT / "data" / "nse" / "master.json"
OVERRIDES = ROOT / "data" / "overrides.csv"
OUT = ROOT / "public" / "data"
ALERT_STATE = ROOT / "data" / "alerts_state.json"
ALERTS_NEW = ROOT / "data" / "alerts_new.json"

BROKERS = ["kotak", "rupeezy"]
IST = timezone(timedelta(hours=5, minutes=30))
FUZZY_MIN = 92
STALE_AFTER = timedelta(hours=26)
HISTORY_KEEP_DAYS = 90
HISTORY_PUBLISH = 7

_STOP = re.compile(r"\b(ltd|limited|the|co|company|corp|corporation|inc)\b")


def normalise(name: str) -> str:
    s = (name or "").lower().replace("&", " and ")
    s = re.sub(r"[.,'()\-/]", " ", s)
    s = _STOP.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


class Matcher:
    """Resolve a broker row to an NSE symbol: overrides, ISIN, broker symbol, exact name, fuzzy name."""

    def __init__(self, master: list[dict], overrides: list[dict]):
        self.by_symbol = {m["symbol"]: m for m in master}
        self.by_isin = {m["isin"]: m["symbol"] for m in master if m.get("isin")}
        self.by_name: dict[str, str] = {}
        for m in master:
            self.by_name.setdefault(normalise(m["name"]), m["symbol"])
        self.names = list(self.by_name)
        self.overrides = {}
        for o in overrides:
            key = ((o.get("broker") or "").strip().lower(), normalise(o.get("name", "")))
            self.overrides[key] = (o.get("symbol") or "").strip().upper()

    def resolve(self, broker: str, row: dict) -> tuple[str | None, str]:
        n = normalise(row.get("name", ""))
        for key in ((broker, n), ("", n)):
            if key in self.overrides:
                return self.overrides[key] or None, "override"
        isin = row.get("isin")
        if isin and isin in self.by_isin:
            return self.by_isin[isin], "isin"
        sym = row.get("symbol")
        if sym and row.get("exchange", "NSE") == "NSE":
            return sym, "symbol"
        if n in self.by_name:
            return self.by_name[n], "name"
        if self.names and n:
            try:
                from rapidfuzz import fuzz, process
            except ImportError:
                return None, "unmatched"
            hit = process.extractOne(n, self.names, scorer=fuzz.token_sort_ratio, score_cutoff=FUZZY_MIN)
            if hit:
                return self.by_name[hit[0]], "fuzzy"
        return None, "unmatched"


def broker_status(broker: str, raw: dict | None, now: datetime) -> dict:
    err = load_json(RAW / f"{broker}.error.json", None)
    fetched = parse_ts(raw.get("fetchedAt")) if raw else None
    info = {"fetchedAt": raw.get("fetchedAt") if raw else None, "count": raw.get("count", 0) if raw else 0,
            "status": "ok", "error": None}
    if not raw:
        info.update(status="failed", error=(err or {}).get("error") or "no data yet")
    elif err and (parse_ts(err.get("attemptedAt")) or now) >= fetched:
        info.update(status="stale", error=err.get("error"))
    elif now - fetched > STALE_AFTER:
        info.update(status="stale", error="last successful fetch is over a day old")
    return info


def cell(broker: str, row: dict) -> dict:
    c = {"lev": row["lev"]}
    if broker == "kotak":
        c["maxExposureCr"] = row.get("maxExposureCr")
    else:
        c["ownPct"] = row.get("ownPct")
    return c


def funded(c: dict | None) -> bool:
    return bool(c) and c["lev"] > 1


def previous_snapshot(today: str) -> dict:
    files = sorted(p for p in HISTORY.glob("*.json") if p.stem < today)
    return load_json(files[-1], {}) if files else {}


def build_surveillance(matcher: "Matcher") -> tuple[dict, dict]:
    """Group NSE/BSE ASM and GSM entries by NSE symbol; the same measure on both exchanges is one flag."""
    raw = load_json(RAW / "surveillance.json", None)
    if not raw:
        return {}, {}
    grouped: dict[str, dict[tuple, dict]] = {}
    for e in raw.get("entries", []):
        sym = e["symbol"]
        if sym not in matcher.by_symbol and e.get("name"):
            # A BSE code that isn't an NSE symbol: match the company name instead.
            sym = matcher.by_name.get(normalise(e["name"]), sym)
        k = (e["list"], e.get("term"), e["stage"])
        f = grouped.setdefault(sym, {}).setdefault(k, {
            "ex": [], "list": e["list"], "term": e.get("term"), "stage": e["stage"],
            "since": e.get("since"), "exact": bool(e.get("exact")), "desc": ""})
        if e["ex"] not in f["ex"]:
            f["ex"].append(e["ex"])
        if e["ex"] == "NSE" and e.get("desc"):
            f["desc"] = e["desc"]
        # Prefer an exchange-published date, and the earliest of those.
        if e.get("since") and (not f["since"] or (e.get("exact"), ) > (f["exact"], ) or
                               (bool(e.get("exact")) == f["exact"] and e["since"] < f["since"])):
            f["since"], f["exact"] = e["since"], bool(e.get("exact"))
    out = {sym: sorted(v.values(), key=lambda f: (f["list"], f["term"] or "", f["stage"])) for sym, v in sorted(grouped.items())}
    return out, {"fetchedAt": raw.get("fetchedAt"), "sources": raw.get("sources", {})}


BROKER_LABEL = {"kotak": "Kotak Neo", "rupeezy": "Rupeezy"}
BROKER_LIST = {"kotak": "https://www.kotakneo.com/margin-requirement/margin-trading/1/",
               "rupeezy": "https://rupeezy.in/margin-trading-facility/mtf-stock-lists"}
CHANGE_DAYS = 3  # broker-list changes stay flagged this many days


def broker_changes(dates: list[str], snaps: list[dict]) -> list[dict]:
    """Day-over-day changes in each broker's MTF list over the last few snapshots."""
    out = []
    pairs = list(zip(range(len(snaps) - 1), range(1, len(snaps))))[-CHANGE_DAYS:]
    for i, j in pairs:
        prev, cur = snaps[i], snaps[j]
        for sym in set(prev) | set(cur):
            p, c = prev.get(sym) or [None] * len(BROKERS), cur.get(sym) or [None] * len(BROKERS)
            for bi, b in enumerate(BROKERS):
                pv, cv = p[bi], c[bi]
                pf, cf = pv is not None and pv > 1, cv is not None and cv > 1
                ev = None
                if pf and not cf:
                    ev = ("alert", f"Dropped from {BROKER_LABEL[b]} MTF",
                          f"{BROKER_LABEL[b]} stopped funding this stock (was {round(pv, 1)}×). Existing MTF positions may need "
                          "to be converted to delivery or closed; check the app.")
                elif pf and cf and round(pv, 1) - round(cv, 1) >= 0.2 - 1e-9:
                    ev = ("watch", f"{BROKER_LABEL[b]} leverage cut",
                          f"{BROKER_LABEL[b]} cut the multiplier from {round(pv, 1)}× to {round(cv, 1)}×, so an existing "
                          "position needs more of your own margin.")
                elif cf and not pf:
                    ev = ("info", f"Added to {BROKER_LABEL[b]} MTF", f"{BROKER_LABEL[b]} now funds this stock at {round(cv, 1)}×.")
                if ev:
                    out.append({"symbol": sym, "date": dates[j], "kind": "broker", "level": ev[0], "title": ev[1],
                                "detail": ev[2], "link": BROKER_LIST[b]})
    return out


# Bulk and block deals that say nothing about a stock: the same client buying and selling it the same day (a round
# trip), and high-frequency, prop and broking desks, which trade in and out. These stay off the alerts; the
# site lists them only as a count under the deals.
TRADING_FIRMS = re.compile(
    r"\b(ALGO\w*|\w*QUANT\w*|ARBITRAGE|PROPRIETARY|BROK(?:ING|ERS?)|COMMODITIES|TRADING|FINSOL|MARKETEDGE|HITECH|"
    r"STOCK VISION|SHARES? AND (?:FINANCE|STOCK)|CAPITAL MARKETS?|SECURITIES (?:RESEARCH|PRIVATE|PVT|LLP|& FINANCE)|"
    r"RESEARCH (?:CAPITAL|TECH)|MICROCURVES|HRTI|JUNOMONETA|J4S FINANCIAL|IRAGE|GRAVITON|IMC INDIA|ALPHAGREP|"
    r"TOWER RESEARCH|MATHISYS|XTX|JUMP TRADING|DOLAT|SILVERLEAF)\b")


def round_trips(deals: list[dict]) -> set[tuple]:
    sides: dict[tuple, set] = {}
    for d in deals:
        sides.setdefault((d["symbol"], d["date"], d["client"].strip().upper()), set()).add(d.get("side"))
    return {k for k, v in sides.items() if len(v) > 1}


def deal_noise(d: dict, trips: set[tuple]) -> str | None:
    """Why a deal is noise ("round trip" or "trading firm"), or None for a real one."""
    client = d["client"].strip().upper()
    if (d["symbol"], d["date"], client) in trips:
        return "round trip"
    if TRADING_FIRMS.search(client):
        return "trading firm"
    return None


def build_market(matcher: "Matcher", universe: set[str], pins: list[str]) -> tuple[dict, dict]:
    """Prices, exchange margin, MWPL, delivery %, pledges and deals for public/data/market.json."""
    raw = load_json(RAW / "market.json", None) or {}
    keep = universe | set(pins)
    deliv = {}
    for sym, days in (raw.get("deliv") or {}).items():
        series = [v for _, v in sorted(days.items())]
        if not series:
            continue
        last_day = max(days)
        cur = series[-1][0]
        base = [row[0] for row in series[-21:-1] if row[0] is not None]  # rows: [delivery %, qty, close]
        # Traded quantity of the same session (NSE's bhavcopy), so volume and delivery describe one day.
        q = series[-1][1] if len(series[-1]) > 1 else None
        qs = [row[1] for row in series[-21:-1] if len(row) > 1 and row[1]]
        deliv[sym] = {"d": cur, "avg": round(sum(base) / len(base), 1) if base else None, "date": last_day,
                      "q": q, "qAvg": round(sum(qs) / len(qs)) if qs else None}
    pledge = {}
    for r in raw.get("pledge") or []:
        sym = matcher.by_name.get(normalise(r["name"]))
        if sym in keep:
            pledge[sym] = {"pct": r["pct"], "promoter": r.get("promoter"), "asOf": r.get("asOf")}
    deals: dict[str, list] = {}
    all_deals = raw.get("deals") or []
    trips = round_trips(all_deals)
    for d in all_deals:
        if d["symbol"] in keep:
            row = {k: d[k] for k in ("date", "kind", "client", "side", "qty", "price")}
            why = deal_noise(d, trips)
            if why:
                row["noise"] = why
            deals.setdefault(d["symbol"], []).append(row)
    var = raw.get("var") or {}
    mwpl = raw.get("mwpl") or {}
    data = {
        "prices": raw.get("prices") or {},
        "var": {"date": var.get("date"), "rows": {k: v for k, v in (var.get("rows") or {}).items() if k in keep}},
        "mwpl": {"date": mwpl.get("date"), "rows": mwpl.get("rows") or {}},
        "deliv": deliv,
        "pledge": pledge,
        "deals": deals,
    }
    return data, {"fetchedAt": raw.get("fetchedAt"), "sources": raw.get("sources", {})}


def build_events(dates: list[str], snaps: list[dict]) -> tuple[dict, dict]:
    """F&O ban, price bands, company events and broker-list changes by symbol, for public/data/events.json."""
    raw = load_json(RAW / "events.json", None) or {}
    by_sym: dict[str, list] = {}
    for e in raw.get("events", []) + broker_changes(dates, snaps):
        by_sym.setdefault(e["symbol"], []).append(
            {k: e[k] for k in ("date", "kind", "title", "detail", "link")} | ({"level": e["level"]} if e.get("level") else {}))
    data = {"ban": raw.get("ban"), "bands": raw.get("bands", {}), "events": by_sym}
    return data, {"fetchedAt": raw.get("fetchedAt"), "sources": raw.get("sources", {})}


def main() -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    today = now.astimezone(IST).date().isoformat()

    master = load_json(MASTER, [])
    overrides = []
    if OVERRIDES.exists():
        with OVERRIDES.open(newline="") as f:
            overrides = [r for r in csv.DictReader(f) if not (r.get("broker") or "").startswith("#")]
    matcher = Matcher(master, overrides)

    stocks: dict[str, dict] = {}
    unmatched: list[dict] = []
    meta_brokers = {}

    for b in BROKERS:
        raw = load_json(RAW / f"{b}.json", None)
        meta_brokers[b] = broker_status(b, raw, now)
        matched = 0
        for row in (raw or {}).get("rows", []):
            sym, how = matcher.resolve(b, row)
            if not sym:
                unmatched.append({"broker": b, "name": row.get("name"), "symbol": row.get("symbol"),
                                  "isin": row.get("isin"), "exchange": row.get("exchange"), "lev": row["lev"]})
                continue
            matched += 1
            m = matcher.by_symbol.get(sym, {})
            # NSE's ETF list names the underlying index ("Nifty 50"), so ETFs take the broker's name.
            nse_name = m.get("name") if m.get("type") == "equity" else None
            s = stocks.setdefault(sym, {"symbol": sym, "name": nse_name or row.get("name") or sym,
                                        "type": m.get("type") or row.get("type") or "equity",
                                        "kotak": None, "rupeezy": None})
            # NSE has the best equity names, then Kotak; Rupeezy has the best ETF names.
            preferred = "rupeezy" if s["type"] == "etf" else None if nse_name else "kotak"
            if b == preferred and row.get("name"):
                s["name"] = row["name"]
            if s[b] is None or row["lev"] > s[b]["lev"]:
                s[b] = cell(b, row)
        meta_brokers[b]["matched"] = matched

    prev = previous_snapshot(today)
    snapshot = {}
    for s in stocks.values():
        if "etf" in s["name"].lower() or "bees" in s["symbol"].lower():
            s["type"] = "etf"
        top = max((s[b]["lev"] for b in BROKERS if funded(s[b])), default=None)
        s["best"] = [b for b in BROKERS if funded(s[b]) and top - s[b]["lev"] < 0.005] if top else []
        s["bestLev"] = top
        levs = [s[b]["lev"] if s[b] else None for b in BROKERS]
        snapshot[s["symbol"]] = levs
        p = prev.get(s["symbol"])
        s["change"] = {b: (round(levs[i] - p[i], 2) if p and p[i] is not None and levs[i] is not None else 0)
                       for i, b in enumerate(BROKERS)}

    rows = sorted(stocks.values(), key=lambda s: s["symbol"])

    # Daily history: today's snapshot, prune old files, publish the last 7 days.
    HISTORY.mkdir(parents=True, exist_ok=True)
    (HISTORY / f"{today}.json").write_text(json.dumps(snapshot, separators=(",", ":"), sort_keys=True) + "\n")
    files = sorted(HISTORY.glob("*.json"))
    cutoff = (now.astimezone(IST).date() - timedelta(days=HISTORY_KEEP_DAYS)).isoformat()
    for p in files:
        if p.stem < cutoff:
            p.unlink()
    recent = [p for p in files if p.stem >= cutoff][-HISTORY_PUBLISH:]
    snaps = [load_json(p, {}) for p in recent]
    history = {"brokers": BROKERS, "dates": [p.stem for p in recent],
               "rows": {sym: [sn.get(sym) for sn in snaps] for sym in snapshot}}

    surveillance, surv_meta = build_surveillance(matcher)
    events, events_meta = build_events([p.stem for p in recent], snaps)
    pins = (load_json(ROOT / "data" / "pins.json", {}) or {}).get("pins", [])
    market, market_meta = build_market(matcher, set(stocks), pins)

    meta = {
        "generatedAt": now.isoformat().replace("+00:00", "Z"),
        "surveillance": surv_meta,
        "events": events_meta,
        "market": market_meta,
        "brokers": meta_brokers,
        "total": len(rows),
        "unmatched": len(unmatched),
    }

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "mtf.json").write_text(json.dumps(rows, separators=(",", ":"), ensure_ascii=False) + "\n")
    (OUT / "unmatched.json").write_text(json.dumps(unmatched, indent=1, ensure_ascii=False) + "\n")
    (OUT / "history.json").write_text(json.dumps(history, separators=(",", ":")) + "\n")
    (OUT / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    (OUT / "market.json").write_text(json.dumps(market, separators=(",", ":"), ensure_ascii=False) + "\n")
    (OUT / "events.json").write_text(json.dumps(events, separators=(",", ":"), ensure_ascii=False) + "\n")
    (OUT / "surveillance.json").write_text(json.dumps(surveillance, separators=(",", ":")) + "\n")
    # Watchlist news (scrapers/news.py), for the stock sheet and the news flag.
    news = load_json(RAW / "news.json", {}) or {}
    (OUT / "news.json").write_text(json.dumps({"fetchedAt": news.get("fetchedAt"),
                                               "stocks": {k: v for k, v in (news.get("stocks") or {}).items() if k in pins}},
                                              ensure_ascii=False, separators=(",", ":")) + "\n")
    # ISIN -> NSE symbol, for the site's tax P&L import (Kotak's report names stocks by company name and ISIN).
    (OUT / "isin.json").write_text(json.dumps({m["isin"]: m["symbol"] for m in master if m.get("isin")},
                                              separators=(",", ":")) + "\n")

    # Change alerts for pinned stocks (compared with the previous refresh).
    live = {b for b, info in meta_brokers.items() if info["status"] != "failed"}
    state, log, fresh = alerts.run(pins, stocks, BROKERS, surveillance, events, market,
                                   load_json(ALERT_STATE, {}), load_json(OUT / "alerts.json", []),
                                   meta["generatedAt"], live)
    ALERT_STATE.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True, ensure_ascii=False) + "\n")
    (OUT / "alerts.json").write_text(json.dumps(log, indent=0, ensure_ascii=False) + "\n")
    ALERTS_NEW.write_text(json.dumps(fresh, indent=1, ensure_ascii=False) + "\n")
    # Every NSE symbol, so the site can pin a stock no broker funds yet.
    listed = sorted({m["symbol"]: m["name"] for m in master}.items())
    (OUT / "symbols.json").write_text(json.dumps(listed, separators=(",", ":"), ensure_ascii=False) + "\n")

    print(f"merged {len(rows)} stocks, {len(unmatched)} unmatched, {len(fresh)} new alerts for {len(pins)} pins")
    for b, info in meta_brokers.items():
        print(f"  {b:8} {info['status']:6} rows={info['count']:5} matched={info['matched']:5} {info['error'] or ''}")


if __name__ == "__main__":
    main()
