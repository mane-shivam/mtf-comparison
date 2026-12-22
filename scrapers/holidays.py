"""NSE's trading holidays, one calendar for every job and the site.

Fetched from NSE (holiday-master, the equity segment) in the full refresh, at most once a day, and written to
public/data/holidays.json: {"at": ..., "days": {"2026-12-25": "Christmas", ...}}. A failed fetch keeps the last
file. Every check that asks "is the market open today?" uses is_trading_day(): the 5-minute margin and news
check, the keeper's schedule for it, the top-movers job, the 09:00 risk check, the reminders' "next session"
and the broker sync's session day; the site reads the same file.
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent
FILE = ROOT / "public" / "data" / "holidays.json"
API = "https://www.nseindia.com/api/holiday-master?type=trading"
PAGE = "https://www.nseindia.com/resources/exchange-communication-holidays"
MAX_AGE = timedelta(hours=20)

_cache: dict[str, str] | None = None


def parse(j) -> dict[str, str]:
    """{iso date: description} from NSE's reply: {"CM": [{"tradingDate": "25-Dec-2026", "description": ...}], ...}.
    The equity segment (CM) when present; otherwise every list's rows."""
    if not isinstance(j, dict):
        return {}
    rows = j.get("CM") if isinstance(j.get("CM"), list) else [r for v in j.values() if isinstance(v, list) for r in v]
    out = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        raw = str(r.get("tradingDate") or r.get("date") or "").strip()
        for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                out[datetime.strptime(raw, fmt).date().isoformat()] = str(r.get("description") or "Holiday").strip()
                break
            except ValueError:
                continue
    return out


def load() -> dict[str, str]:
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(FILE.read_text()).get("days") or {}
        except (OSError, ValueError):
            _cache = {}
    return _cache


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d.isoformat() not in load()


def prev_trading(d: date) -> date:
    d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def next_trading(d: date) -> date:
    d += timedelta(days=1)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


def main(force: bool = False) -> int:
    old = json.loads(FILE.read_text()) if FILE.exists() else {}
    if not force and old.get("at"):
        if datetime.now(timezone.utc) - datetime.fromisoformat(old["at"].replace("Z", "+00:00")) < MAX_AGE:
            print("[holidays] fresh enough: skipped")
            return 0
    from scrapers.common import PoliteSession, now_iso
    try:
        s = PoliteSession(referer=PAGE)
        s.s.headers["Accept"] = "application/json, text/plain, */*"
        s.get(PAGE)
        days = parse(s.get(API).json())
        if len(days) < 5:
            raise ValueError("too few holidays in the reply")
    except Exception as e:  # noqa: BLE001
        print(f"[holidays] NSE failed, keeping the last list: {type(e).__name__}")
        return 1
    # Past holidays stay (the year's list replaces itself in January), so earlier sessions stay right too.
    merged = {**(old.get("days") or {}), **days}
    FILE.write_text(json.dumps({"at": now_iso(), "days": dict(sorted(merged.items()))}, indent=0) + "\n")
    print(f"[holidays] {len(days)} NSE holidays")
    return 0


if __name__ == "__main__":
    sys.exit(main(force="--force" in sys.argv))
