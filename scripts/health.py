"""Tell the phone when a data source stops updating, the same day, instead of it showing up weeks later as a
small "20d" on the site (Kotak's MTF list broke on 27 Nov 2026 and nobody heard).

Runs in each refresh, after the merge. A source is stuck when its last good fetch is more than STUCK_AFTER
old; checked from 10:00 IST (overnight there are no refreshes, so the morning's first ones are allowed to
catch up). Each stuck source is reported once a day: data/health.json (gitignored) for scripts/notify.py;
data/health_seen.json keeps which were sent today (names only).

Sources: the Kotak and Rupeezy MTF lists, NSE surveillance, F&O ban and events, prices and NSE market files
(public/data/meta.json), the news outlets (data/raw/news.json; RedBox India within the hour), and the broker account syncs (data/broker.enc.json; needs POSITIONS_PASSPHRASE).
A Rupeezy account that is only signed out isn't reported here: that has its own daily sign-in message.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
META = ROOT / "public" / "data" / "meta.json"
BROKER = ROOT / "data" / "broker.enc.json"
NEWS = ROOT / "data" / "raw" / "news.json"
OUT = ROOT / "data" / "health.json"
SEEN = ROOT / "data" / "health_seen.json"
IST = timezone(timedelta(hours=5, minutes=30))
STUCK_AFTER = timedelta(hours=3)
# News sources that must not go quiet: reported after an hour instead of three.
REQUIRED_NEWS = {"RedBox India"}
REQUIRED_AFTER = timedelta(hours=1)
CHECK_FROM_HOUR = 10
NAMES = {"kotak": "Kotak MTF list", "rupeezy": "Rupeezy MTF list", "NSE": "NSE ASM/GSM lists", "ban": "F&O ban list",
         "bands": "price bands", "events": "company events", "prices": "prices", "var": "NSE margin file",
         "mwpl": "F&O open interest", "deliv": "delivery data", "deals": "bulk/block deals", "pledge": "promoter pledges"}


HOLIDAYS = Path(__file__).resolve().parent.parent / "public" / "data" / "holidays.json"


def _ts(v) -> datetime | None:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def sources(meta: dict) -> list[tuple[str, datetime | None, str | None]]:
    """(name, last good fetch, last error) for every source in meta.json."""
    out = [(NAMES.get(b, b), _ts(x.get("fetchedAt")), x.get("error")) for b, x in (meta.get("brokers") or {}).items()]
    for part in ("surveillance", "events", "market"):
        for k, x in ((meta.get(part) or {}).get("sources") or {}).items():
            out.append((NAMES.get(k, k), _ts(x.get("fetchedAt")), x.get("error")))
    return out


def accounts(snapshot: dict) -> list[tuple[str, datetime | None, str | None]]:
    out = []
    for b, x in (snapshot.get("brokers") or {}).items():
        err = x.get("error") or ""
        if b == "rupeezy" and any(k in err.lower() for k in ("not signed in", "expired", "sign-in", "sign in")):
            continue  # the daily "sign in to Rupeezy" message covers it
        out.append((f"{'Kotak' if b == 'kotak' else 'Rupeezy'} account sync", _ts(x.get("at")), err or None))
    return out


def news(raw: dict) -> list[tuple]:
    """Each news outlet's last good read (scrapers/news.py); RedBox India must be read within the hour."""
    src = raw.get("sources") or {}
    out = [(f"{n} news", _ts(x.get("fetchedAt")), x.get("error"), REQUIRED_AFTER if n in REQUIRED_NEWS else STUCK_AFTER)
           for n, x in src.items()]
    for n in REQUIRED_NEWS - set(src):
        out.append((f"{n} news", None, "never read", REQUIRED_AFTER))
    return out


def stuck(items, now: datetime) -> list[dict]:
    out = []
    for it in items:
        n, t, e = it[:3]
        limit = it[3] if len(it) > 3 else STUCK_AFTER
        if t is None or now - t > limit:
            out.append({"name": n, "since": t.isoformat() if t else None, "error": e})
    return out


def calendar_health(calendar: dict, now: datetime) -> tuple[str, datetime | None]:
    """Current-year CM proof and retained receipt age are independent of an HTTP attempt."""
    from scrapers.holidays import calendar_year_verified
    if not isinstance(calendar, dict):
        calendar = {}
    year = now.astimezone(IST).year
    receipt = _ts(calendar.get("at"))
    if receipt is not None and (receipt.utcoffset() is None or receipt > now + timedelta(minutes=5)):
        receipt = None
    if calendar_year_verified(calendar, year, now=now):
        return "verified", receipt
    if receipt is not None and now - receipt > timedelta(days=3):
        return "retained_age_stale", receipt
    return "current_year_pending", receipt


def main(now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    OUT.unlink(missing_ok=True)
    if now.astimezone(IST).hour < CHECK_FROM_HOUR:
        return 0
    items = sources(json.loads(META.read_text())) if META.exists() else []
    if NEWS.exists():
        items += news(json.loads(NEWS.read_text()))
    # Calendar evidence pending is not an observed provider attempt/failure.
    try:
        calendar = json.loads(HOLIDAYS.read_text()) if HOLIDAYS.exists() else {}
    except (OSError, ValueError):
        calendar = {}
    calendar_state, calendar_receipt = calendar_health(calendar, now)
    if calendar_state == "retained_age_stale":
        items.append(("NSE holiday list", calendar_receipt,
                      "Retained receipt exceeds three days; current-year CM schedule unverified",
                      timedelta(days=3)))
    else:
        # A fresh receipt can still be an old-year or wrong-segment calendar.
        print(f"[health] NSE CM calendar: {calendar_state}; retained receipt {calendar_receipt}")
    passphrase = os.environ.get("POSITIONS_PASSPHRASE", "").strip()
    if passphrase and BROKER.exists():
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from portfolio import decrypt
            items += accounts(decrypt(passphrase, json.loads(BROKER.read_text())))
        except Exception as e:  # noqa: BLE001
            print(f"[health] broker snapshot unreadable: {type(e).__name__}")
    day = now.astimezone(IST).date().isoformat()
    seen = json.loads(SEEN.read_text()) if SEEN.exists() else {}
    sent = set(seen.get("sent") or []) if seen.get("date") == day else set()
    new = [s for s in stuck(items, now) if s["name"] not in sent]
    for s in new:
        print(f"[health] stuck: {s['name']} since {s['since']}: {s['error']}")
    if new:
        OUT.write_text(json.dumps(new, ensure_ascii=False, indent=1) + "\n")
        SEEN.write_text(json.dumps({"date": day, "sent": sorted(sent | {s["name"] for s in new})}) + "\n")
    print(f"[health] {len(items)} sources checked, {len(new)} newly stuck")
    return 0


if __name__ == "__main__":
    sys.exit(main())
