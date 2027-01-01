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
from urllib.parse import urlsplit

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

# Fixed diagnostic enums only. Never log original response body/URL, cookies or exception text.
DIAGNOSTIC_CODES = frozenset({
    "SESSION_SETUP_FAILED", "PAGE_REQUEST_FAILED", "API_REQUEST_FAILED",
    "HTTP_STATUS_NOT_OK", "ORIGINAL_URI_INVALID", "ORIGINAL_BODY_INVALID",
    "ASSESSMENT_YEAR_INVALID", "RECEIPT_TIME_INVALID", "RECEIPT_TIME_REGRESSED",
    "RECEIPT_YEAR_MISMATCH", "MALFORMED_JSON", "DUPLICATE_JSON_KEY",
    "CM_MISSING_OR_EMPTY", "CM_ROW_NOT_OBJECT", "CM_ROW_FIELDS_MISSING",
    "CM_DATE_INVALID", "CM_DATE_DUPLICATE", "CURRENT_YEAR_CM_COUNT_INSUFFICIENT",
    "PROVENANCE_CHECK_FAILED", "BUILD_UNCLASSIFIED_FAILED",
})
ENDPOINT_CODES = frozenset({"EXACT_API", "EXACT_PAGE", "OFFICIAL_IN_SAME_PATH_QUERY", "FINAL_URL_MISSING",
                            "FINAL_URL_INVALID", "FINAL_HOST_MISMATCH", "FINAL_PATH_QUERY_MISMATCH"})

class CalendarEvidenceError(ValueError):
    def __init__(self, code: str, *, current_year_rows: int | None = None):
        super().__init__(code if code in DIAGNOSTIC_CODES else "BUILD_UNCLASSIFIED_FAILED")
        self.code = code if code in DIAGNOSTIC_CODES else "BUILD_UNCLASSIFIED_FAILED"
        self.current_year_rows = current_year_rows if type(current_year_rows) is int and 0 <= current_year_rows <= 100000 else None

def endpoint_class(url, expected_url=API) -> str:
    # Classification is diagnostic only; an .in redirect is NOT accepted by build_calendar.
    if url is None or url == "": return "FINAL_URL_MISSING"
    if type(url) is not str or len(url) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in url):
        return "FINAL_URL_INVALID"
    if expected_url not in (API,PAGE): return "FINAL_URL_INVALID"
    if url == expected_url: return "EXACT_API" if expected_url==API else "EXACT_PAGE"
    try:
        actual=urlsplit(url); expected=urlsplit(expected_url)
        if actual.scheme!="https" or actual.username or actual.password or actual.port is not None or actual.fragment:
            return "FINAL_URL_INVALID"
        if actual.netloc not in ("www.nseindia.com", "www.nseindia.in"):
            return "FINAL_HOST_MISMATCH"
        if (actual.path,actual.query)!=(expected.path,expected.query):
            return "FINAL_PATH_QUERY_MISMATCH"
        return "OFFICIAL_IN_SAME_PATH_QUERY" if actual.netloc=="www.nseindia.in" else "FINAL_URL_INVALID"
    except (ValueError,TypeError,AttributeError): return "FINAL_URL_INVALID"

def sanitized_status(value):
    return value if type(value) is int and 100 <= value <= 599 else None

def diagnostic(code, *, endpoint=None, status=None, page_endpoint=None, page_status=None, year=None, current_year_rows=None):
    record={"code": code if code in DIAGNOSTIC_CODES else "BUILD_UNCLASSIFIED_FAILED",
            "final_endpoint": endpoint if endpoint in ENDPOINT_CODES else None,
            "http_status": sanitized_status(status),
            "page_final_endpoint": page_endpoint if page_endpoint in ENDPOINT_CODES else None,
            "page_http_status": sanitized_status(page_status),
            "assessment_year": year if type(year) is int and 2000 <= year <= 2100 else None,
            "current_year_cm_rows": current_year_rows if type(current_year_rows) is int and 0 <= current_year_rows <= 100000 else None}
    print("[holidays] NSE CM failed, keeping last list: "+json.dumps(record,sort_keys=True,separators=(",",":")))


def parse(j) -> dict[str, str]:
    """Strictly parse the official CM list; another segment cannot substitute."""
    if not isinstance(j, dict) or not isinstance(j.get("CM"), list) or not j["CM"]:
        raise CalendarEvidenceError("CM_MISSING_OR_EMPTY")
    out = {}
    for r in j["CM"]:
        if not isinstance(r, dict):
            raise CalendarEvidenceError("CM_ROW_NOT_OBJECT")
        raw = r.get("tradingDate") or r.get("date")
        description = r.get("description")
        if not isinstance(raw, str) or not isinstance(description, str) or not description.strip():
            raise CalendarEvidenceError("CM_ROW_FIELDS_MISSING")
        parsed = None
        for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                parsed = datetime.strptime(raw.strip(), fmt).date().isoformat()
                break
            except ValueError:
                continue
        if parsed is None: raise CalendarEvidenceError("CM_DATE_INVALID")
        if parsed in out: raise CalendarEvidenceError("CM_DATE_DUPLICATE")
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
    if source_url != API: raise CalendarEvidenceError("ORIGINAL_URI_INVALID")
    if not isinstance(raw,bytes) or not 0<len(raw)<=2_000_000: raise CalendarEvidenceError("ORIGINAL_BODY_INVALID")
    if type(current_year) is not int: raise CalendarEvidenceError("ASSESSMENT_YEAR_INVALID")
    try: t=_time(observed_at)
    except (ValueError,TypeError,AttributeError,OverflowError): raise CalendarEvidenceError("RECEIPT_TIME_INVALID") from None
    if isinstance(old,dict) and old.get('at'):
        try:prior_time=_time(old['at'])
        except (TypeError,ValueError):prior_time=None
        if prior_time is not None and t<prior_time:raise CalendarEvidenceError('RECEIPT_TIME_REGRESSED')
    if t.astimezone(IST).year!=current_year:
        raise CalendarEvidenceError("RECEIPT_YEAR_MISMATCH")
    def unique(pairs):
        d={}
        for k,v in pairs:
            if k in d:raise CalendarEvidenceError("DUPLICATE_JSON_KEY")
            d[k]=v
        return d
    try: payload=json.loads(raw.decode("utf-8-sig"),object_pairs_hook=unique)
    except CalendarEvidenceError: raise
    except (ValueError,UnicodeDecodeError): raise CalendarEvidenceError("MALFORMED_JSON") from None
    days=parse(payload)
    by_year={}
    for k,v in days.items():
        by_year.setdefault(int(k[:4]),{})[k]=v
    eligible={y:v for y,v in by_year.items() if len(v)>=5}
    if current_year not in eligible:
        raise CalendarEvidenceError("CURRENT_YEAR_CM_COUNT_INSUFFICIENT",current_year_rows=len(by_year.get(current_year,{})))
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
        raise CalendarEvidenceError("PROVENANCE_CHECK_FAILED")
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
    stage="SESSION_SETUP_FAILED"; final_endpoint=None; status=None; page_endpoint=None; page_status=None
    try:
        from scrapers.common import PoliteSession, now_iso
        s=PoliteSession(referer=PAGE)
        s.s.headers["Accept"]="application/json, text/plain, */*"
        stage="PAGE_REQUEST_FAILED"; page_response=s.get(PAGE)
        try:
            page_status=sanitized_status(getattr(page_response,"status_code",None))
            page_endpoint=endpoint_class(getattr(page_response,"url",None),PAGE)
        except Exception:  # diagnostic only; old collector ignored page metadata
            page_status=None; page_endpoint=None
        stage="API_REQUEST_FAILED"; response=s.get(API)
        stage="BUILD_UNCLASSIFIED_FAILED"
        status=sanitized_status(getattr(response,"status_code",None))
        final_endpoint=endpoint_class(getattr(response,"url",None))
        if getattr(response,"status_code",None)!=200:
            raise CalendarEvidenceError("HTTP_STATUS_NOT_OK")
        calendar=build_calendar(old,response.content,getattr(response,"url",None),now_iso(),year)
    except CalendarEvidenceError as e:
        diagnostic(e.code,endpoint=final_endpoint,status=status,page_endpoint=page_endpoint,page_status=page_status,year=year,current_year_rows=e.current_year_rows)
        return 1
    except Exception:  # noqa: BLE001 - stage enum only, no raw exception or source content
        diagnostic(stage,endpoint=final_endpoint,status=status,page_endpoint=page_endpoint,page_status=page_status,year=year)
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
