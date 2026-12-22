"""Top gainers and losers of the Nifty 50 and Nifty 500 (NSE's index API), hourly in market hours.

Written to public/data/movers.json. The news step also searches these stocks (watchlist or not), and the
notification pairs each mover with its latest headline."""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scrapers.common import PoliteSession  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "public" / "data" / "movers.json"
PAGE = "https://www.nseindia.com/market-data/live-equity-market"
API = "https://www.nseindia.com/api/equity-stockIndices?index={i}"
INDICES = ("NIFTY 50", "NIFTY 500")
TOP = 5
IST = timezone(timedelta(hours=5, minutes=30))


def in_session(now: datetime) -> bool:
    t = now.astimezone(IST)
    from scrapers.holidays import is_trading_day
    return is_trading_day(t.date()) and (9, 20) <= (t.hour, t.minute) <= (15, 45)


def parse(payload: dict, index: str) -> list[dict]:
    rows = []
    for r in payload.get("data") or []:
        sym = (r.get("symbol") or "").strip()
        if not sym or sym == index or r.get("priority") == 1:  # the index's own row
            continue
        try:
            chg, p = float(r["pChange"]), float(r["lastPrice"])
        except (KeyError, TypeError, ValueError):
            continue
        name = ((r.get("meta") or {}).get("companyName") or "").strip() or sym
        rows.append({"sym": sym, "name": name, "p": p, "chg": round(chg, 2)})
    return rows


def top(rows: list[dict], n: int = TOP) -> dict:
    up = sorted((r for r in rows if r["chg"] > 0), key=lambda r: -r["chg"])[:n]
    down = sorted((r for r in rows if r["chg"] < 0), key=lambda r: r["chg"])[:n]
    return {"gainers": up, "losers": down}


def symbols(movers: dict) -> list[str]:
    return list(dict.fromkeys(r["sym"] for ix in (movers.get("indices") or {}).values()
                              for side in ("gainers", "losers") for r in ix.get(side, [])))


def main(now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    if not in_session(now) and "--force" not in sys.argv:
        print("[movers] market closed: skipped")
        return 0
    s = PoliteSession(referer=PAGE)
    s.s.headers["Accept"] = "application/json, text/plain, */*"
    out = {}
    try:
        s.get(PAGE)
        for ix in INDICES:
            rows = parse(s.get(API.format(i=ix.replace(" ", "%20"))).json(), ix)
            if len(rows) < (40 if ix == "NIFTY 50" else 400):
                raise ValueError(f"{ix}: only {len(rows)} stocks")
            out[ix] = top(rows)
    except Exception as e:  # noqa: BLE001 - keep the last list
        print(f"[movers] failed: {type(e).__name__}: {e}")
        return 0
    OUT.write_text(json.dumps({"at": now.isoformat(timespec="seconds").replace("+00:00", "Z"), "indices": out},
                              separators=(",", ":")) + "\n")
    print("[movers] " + "; ".join(f"{ix}: {len(v['gainers'])} up, {len(v['losers'])} down" for ix, v in out.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
