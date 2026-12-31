"""NSE CM scheduled trading holidays; no actual live-phase inference.
Natural full refresh only. Preserve dated prior calendar on invalid/unknown current-year input.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import re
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
CM_MAX_AGE = timedelta(hours=36)
IST = timezone(timedelta(hours=5, minutes=30))
_cache: dict | None = None


def parse(j) -> dict[str, str]:
    """Strictly parse the official CM list; another segment cannot substitute."""
    if not isinstance(j, dict) or not isinstance(j.get("CM"), list) or not j["CM"]:
        raise ValueError("missing NSE CM holiday list")
    out = {}
    for r in j["CM"]:
        if not isinstance(r, dict):
            raise ValueError("malformed NSE CM holiday row")
        raw = r.get("tradingDate") or r.get("date")
        description = r.get("description")
        if not isinstance(raw, str) or not isinstance(description, str) or not description.strip():
            raise ValueError("missing NSE CM holiday date/description")
        parsed = None
        for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                parsed = datetime.strptime(raw.strip(), fmt).date().isoformat()
                break
            except ValueError:
                continue
        if parsed is None or parsed in out:
            raise ValueError("invalid or duplicate NSE CM holiday date")
        out[parsed] = description.strip()
    return out


def _time(v):
    if not isinstance(v, str):
        raise ValueError("missing NSE CM calendar timestamp")
    t = datetime.fromisoformat(v.replace("Z", "+00:00"))
    if t.utcoffset() is None:
        raise ValueError("missing NSE CM calendar timezone")
    return t


def calendar_year_verified(calendar: dict, year: int, *, now: datetime | None = None,
                           max_age: timedelta = CM_MAX_AGE) -> bool:
    """A date count alone is never CM proof. Require exact reviewed source envelope.
    This is scheduled-calendar evidence only, not actual market phase.
    """
    try:
        days = calendar["days"]; meta = calendar["cm_years"][str(year)]
        if not isinstance(days, dict) or not isinstance(meta, dict):
            return False
        if meta.get("segment") != "CM" or meta.get("sourceUrl") != API or not re.fullmatch(r"[a-f0-9]{64}", meta.get("responseSha256","")):
            return False
        yr = {k:v for k,v in days.items() if isinstance(k,str) and k.startswith(f"{year:04d}-")}
        if len(yr) < 5 or type(meta.get("dayCount")) is not int or meta["dayCount"] != len(yr):
            return False
        if any(date.fromisoformat(k).isoformat()!=k or not isinstance(v,str) or not v.strip() for k,v in yr.items()):
            return False
        if meta.get("yearDaysSha256")!=hashlib.sha256(json.dumps(yr,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()).hexdigest():
            return False
        t = _time(meta.get("at")); overall = _time(calendar.get("at"))
        if t > overall:
            return False
        if now is not None:
            if now.utcoffset() is None or any(now-x < -timedelta(minutes=5) or now-x > max_age for x in (t,overall)):
                return False
        return True
    except (KeyError,TypeError,ValueError,AttributeError,OverflowError):
        return False


def build_calendar(old: dict, raw: bytes, source_url: str, observed_at: str, current_year: int) -> dict:
    """Bind annual CM projection to original response bytes; no source call here."""
    if source_url != API or not isinstance(raw,bytes) or not 0<len(raw)<=2_000_000 or type(current_year) is not int:
        raise ValueError("unverified NSE CM response identity")
    t=_time(observed_at)
    if isinstance(old,dict) and old.get('at'):
        try:prior_time=_time(old['at'])
        except (TypeError,ValueError):prior_time=None
        if prior_time is not None and t<prior_time:raise ValueError('regressed NSE CM calendar receipt')
    if t.astimezone(IST).year!=current_year:
        raise ValueError("NSE CM response year/time mismatch")
    def unique(pairs):
        d={}
        for k,v in pairs:
            if k in d:raise ValueError("duplicate JSON key")
            d[k]=v
        return d
    days=parse(json.loads(raw.decode("utf-8-sig"),object_pairs_hook=unique))
    by_year={}
    for k,v in days.items():
        by_year.setdefault(int(k[:4]),{})[k]=v
    eligible={y:v for y,v in by_year.items() if len(v)>=5}
    if current_year not in eligible:
        raise ValueError("NSE CM response lacks current-year coverage")
    # Retain historical display dates but not unproven year metadata. Replace each
    # newly received eligible year's dates, rather than keep obsolete listed holidays.
    merged=dict(old.get("days") or {}) if isinstance(old,dict) and isinstance(old.get("days"),dict) else {}
    prior_meta=old.get("cm_years") if isinstance(old,dict) else None
    confirmed={}
    if isinstance(prior_meta,dict):
        for y in prior_meta:
            if isinstance(y,str) and re.fullmatch(r"\d{4}",y) and int(y) not in eligible and calendar_year_verified(old,int(y)):
                confirmed[y]=prior_meta[y]
    digest=hashlib.sha256(raw).hexdigest()
    for y,rows in eligible.items():
        merged={k:v for k,v in merged.items() if not isinstance(k,str) or not k.startswith(f"{y:04d}-")}
        merged.update(rows)
        confirmed[str(y)]={"segment":"CM","sourceUrl":API,"responseSha256":digest,"yearDaysSha256":hashlib.sha256(json.dumps(rows,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()).hexdigest(),"at":observed_at,"dayCount":len(rows)}
    result={"at":observed_at,"days":dict(sorted(merged.items())),"cm_years":confirmed}
    if not calendar_year_verified(result,current_year,now=t):
        raise ValueError("NSE CM provenance invalid")
    return result


def _load_calendar() -> dict:
    global _cache
    if _cache is None:
        try:
            value=json.loads(FILE.read_text())
            _cache=value if isinstance(value,dict) else {}
        except (OSError,ValueError):
            _cache={}
    return _cache


def load() -> dict[str,str]:
    return _load_calendar().get("days") or {}


def calendar_day_state(d: date, calendar: dict, *, now: datetime | None = None) -> bool | None:
    """True/False only for verified ordinary scheduled CM calendar; None unknown."""
    if type(d) is not date or not calendar_year_verified(calendar,d.year,now=now):
        return None
    reason=calendar["days"].get(d.isoformat())
    if reason and ("muhurat" in reason.lower() or reason.rstrip().endswith("*")):
        return None
    return d.weekday()<5 and reason is None


def is_trading_day(d: date) -> bool:
    return calendar_day_state(d,_load_calendar(),now=datetime.now(timezone.utc)) is True


def _adjacent(d: date, step: int) -> date:
    calendar=_load_calendar(); now=datetime.now(timezone.utc)
    for _ in range(15):
        d+=timedelta(days=step)
        state=calendar_day_state(d,calendar,now=now)
        if state is None:
            raise ValueError("NSE CM session date unverified")
        if state:
            return d
    raise ValueError("no verified nearby NSE CM trading day")


def prev_trading(d: date) -> date:
    return _adjacent(d,-1)


def next_trading(d: date) -> date:
    return _adjacent(d,1)


def main(force: bool = False) -> int:
    global _cache
    try:
        old=json.loads(FILE.read_text()) if FILE.exists() else {}
    except (OSError,ValueError):
        old={}
    now=datetime.now(timezone.utc); year=now.astimezone(IST).year
    if not force and calendar_year_verified(old,year,now=now,max_age=MAX_AGE):
        print("[holidays] verified current-year CM calendar fresh enough: skipped")
        return 0
    from scrapers.common import PoliteSession, now_iso
    try:
        s=PoliteSession(referer=PAGE)
        s.s.headers["Accept"]="application/json, text/plain, */*"
        s.get(PAGE)
        response=s.get(API)
        if getattr(response,"status_code",None)!=200:
            raise ValueError("NSE CM HTTP response not OK")
        calendar=build_calendar(old,response.content,getattr(response,"url",None),now_iso(),year)
    except Exception as e:  # noqa: BLE001
        print(f"[holidays] NSE CM failed, keeping last list: {type(e).__name__}")
        return 1
    # Preserve prior bytes if a write fails before the atomic same-directory replace.
    temp=None
    try:
        with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=FILE.parent,prefix=".holidays-",delete=False) as f:
            temp=Path(f.name);f.write(json.dumps(calendar,indent=0)+"\n");f.flush();os.fsync(f.fileno())
        os.replace(temp,FILE);temp=None
    finally:
        if temp is not None:temp.unlink(missing_ok=True)
    _cache=calendar
    print(f"[holidays] verified {calendar['cm_years'][str(year)]['dayCount']} current-year NSE CM holidays")
    return 0


if __name__ == "__main__":
    sys.exit(main(force="--force" in sys.argv))
