"""Validated NSE Clearing C_VAR1 cash-market margin collector.

Source specification: https://www.nseclearing.in/risk-management/capital-market/margins
Report inventory: https://www.nseindia.com/all-reports
Pure parser plus injected transport; never calls a broker, sends credentials, or trades.
"""
from __future__ import annotations
import csv
import hashlib
import io
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

OFFICIAL_HOSTS = frozenset({
    "nsearchives.nseindia.com", "archives.nseindia.com",
    "nsearchives.nseindia.in", "archives.nseindia.in",
})
PRIMARY = "https://nsearchives.nseindia.com/archives/nsccl/var/C_VAR1_{d}_{v}.DAT"
SERIES = {"EQ": 3, "BE": 2, "BZ": 1}
MAX_BYTES = 10_000_000
ISIN = re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]\Z")
SYMBOL = re.compile(r"[A-Z0-9&_.\-]{1,25}\Z")
NUMBER = re.compile(r"\d{1,7}(?:\.\d{1,2})?\Z")


class VarValidationError(ValueError):
    pass


def _pct(value, label):
    if not NUMBER.fullmatch(value):
        raise VarValidationError(f"invalid {label} percentage")
    try:
        n = Decimal(value)
    except InvalidOperation:
        raise VarValidationError(f"invalid {label} percentage") from None
    if not Decimal(0) <= n <= Decimal(100):
        raise VarValidationError(f"out-of-range {label} percentage")
    return float(n)


def _url(url, expected_date, batch, allowed_hosts=OFFICIAL_HOSTS):
    p = urlsplit(url)
    name = f"C_VAR1_{expected_date:%d%m%Y}_{batch}.DAT"
    if (p.scheme != "https" or p.hostname not in allowed_hosts or p.username or p.password
            or p.query or p.fragment or p.port not in (None, 443) or p.path.rsplit("/", 1)[-1] != name):
        raise VarValidationError("untrusted source or mismatched filename")
    return url


def validate_var(raw, expected_date, batch, source_url, fetched_at, allowed_hosts=OFFICIAL_HOSTS):
    """Verify header, actual count, fields, dated filename and content; retain source evidence."""
    if not isinstance(expected_date, date) or isinstance(expected_date, datetime):
        raise VarValidationError("expected date must be date")
    if type(batch) is not int or not 1 <= batch <= 6:
        raise VarValidationError("invalid batch")
    _url(source_url, expected_date, batch, allowed_hosts)
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_BYTES:
        raise VarValidationError("invalid payload size/type")
    if not isinstance(fetched_at, datetime) or fetched_at.utcoffset() is None:
        raise VarValidationError("fetch timestamp must be timezone-aware")
    try:
        reader = csv.reader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
        records = [[f.strip() for f in row] for row in reader if any(f.strip() for f in row)]
    except (UnicodeError, csv.Error):
        raise VarValidationError("invalid CSV encoding/structure") from None
    if not records or len(records[0]) < 4 or records[0][0] != "10":
        raise VarValidationError("missing C_VAR1 control record")
    ctrl = records[0]
    if ctrl[1] != expected_date.strftime("%d%m%Y"):
        raise VarValidationError("control date does not match requested date")
    # The current public archive (observed 31 Dec 2026 batch 3) carries
    # an explicit batch at field 4 before count. Older published specification
    # omits this field. Validate both known layouts, never guess count by tail.
    while ctrl and ctrl[-1] == "":
        ctrl.pop()
    control_batch = None
    if len(ctrl) == 5:
        if not re.fullmatch(r"\d{1,2}", ctrl[3]) or int(ctrl[3]) != batch:
            raise VarValidationError("control batch does not match requested batch")
        control_batch = int(ctrl[3])
        count_field = ctrl[4]
    elif len(ctrl) == 4:
        count_field = ctrl[3]
    else:
        raise VarValidationError("unsupported C_VAR1 control layout")
    if not re.fullmatch(r"\d{1,7}", count_field):
        raise VarValidationError("invalid declared detail count")
    declared = int(count_field)
    if declared <= 0 or declared != len(records) - 1:
        raise VarValidationError("declared detail count differs from payload")
    selected = {}
    seen = {}
    identity_by_symbol = {}
    for index, fields in enumerate(records[1:], 2):
        if len(fields) < 10 or fields[0] != "20":
            raise VarValidationError(f"invalid detail record at row {index}")
        sym, series, isin = fields[1].upper(), fields[2].upper(), fields[3].upper()
        if not sym or not series or not ISIN.fullmatch(isin):
            raise VarValidationError(f"missing security identity at row {index}")
        # Required percentages only; security VAR and filler may be empty.
        var, elm, adhoc, daily = (_pct(fields[i], label) for i, label in
                                ((6, "VaR"), (7, "ELM"), (8, "ad-hoc"), (9, "daily")))
        if series not in SERIES:
            continue
        if not SYMBOL.fullmatch(sym) or daily <= 0 or adhoc > daily:
            raise VarValidationError(f"invalid equity margin or symbol at row {index}")
        # Retain the exchange-published applicable rate, not an uncapped recalculation.
        record = (isin, var, elm, adhoc, daily)
        previous_isin = identity_by_symbol.setdefault(sym, isin)
        if previous_isin != isin:
            raise VarValidationError(f"conflicting ISIN across eligible equity series: {sym}")
        key = (sym, series)
        if key in seen and seen[key] != record:
            raise VarValidationError(f"conflicting repeated equity identity: {sym}/{series}")
        seen[key] = record
        if sym not in selected or SERIES[series] > SERIES[selected[sym][0]]:
            selected[sym] = (series, record)
    if not selected:
        raise VarValidationError("no supported equity records")
    return {
        "date": expected_date.isoformat(),
        "rows": {sym: {"m": row[4], "adhoc": row[3]} for sym, (_, row) in selected.items()},
        "provenance": {
            "sourceUrl": source_url, "batch": batch, "controlBatch": control_batch, "declaredDetailCount": declared,
            "selectedCount": len(selected), "sizeBytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "fetchedAt": fetched_at.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "validated": True,
        },
    }


def refresh_var(get, expected_date, previous=None, previous_source=None, *,
                clock=lambda: datetime.now(timezone.utc), templates=(PRIMARY,),
                lookback=6, min_selected=1000, min_retained_ratio=.75,
                allowed_hosts=OFFICIAL_HOSTS, max_attempts=42, max_seconds=90):
    """Return (payload, source metadata) without writing. get(url) must return
    a requests-like response with status_code/content/url. Supply last exchange
    trading date as expected_date if closed; do not invent a trading calendar.
    Alternate templates must be supplied only after source route verification.
    A 404 is the only unsuccessful outcome allowing further discovery; all
    other unsuccessful outcomes retain the prior receipt until next schedule.
    """
    previous = previous or {}
    previous_source = previous_source or {}
    if not isinstance(expected_date, date) or isinstance(expected_date, datetime):
        raise ValueError("expected date must be date")
    if not 0 <= lookback <= 6 or min_selected < 1 or not 0 <= min_retained_ratio <= 1 or max_attempts < 1 or max_seconds <= 0:
        raise ValueError("invalid fetch configuration")
    if not templates:
        raise ValueError("at least one verified route required")
    attempts = Counter()
    failures = []
    started = time.monotonic()
    total_attempts = 0
    exhausted = False
    route_blocked = False
    prior_date = previous.get("date")
    prior_batch = (previous.get("provenance") or {}).get("batch")
    if prior_batch is None and previous_source.get("date") == prior_date:
        prior_batch = previous_source.get("batch")
    prior_count = len(previous.get("rows") or {})
    minimum = max(min_selected, int(prior_count * min_retained_ratio))
    uncertain_newer = False
    candidate = None
    # Keep previous successful data rather than re-fetch historical files on
    # every incident. A first-time bootstrap may search prior dates.
    days = 0 if previous.get("rows") else lookback
    for back in range(days + 1):
        day = expected_date - timedelta(days=back)
        for batch in range(6, 0, -1):
            unresolved = False
            for template in templates:
                if total_attempts >= max_attempts or time.monotonic() - started > max_seconds:
                    attempts["budget_exhausted"] += 1
                    exhausted = True
                    unresolved = True
                    break
                total_attempts += 1
                url = template.format(d=day.strftime("%d%m%Y"), v=batch)
                _url(url, day, batch, allowed_hosts)
                try:
                    response = get(url)
                except Exception as exc:
                    attempts["transport_error"] += 1
                    failures.append({"date": day.isoformat(), "batch": batch, "kind": "transport_error", "reason": type(exc).__name__})
                    unresolved = True
                    route_blocked = True
                    break
                status = response.status_code
                if status == 404:
                    attempts["not_found"] += 1
                    continue
                if status != 200:
                    kind = ("access_denied" if status in (401, 403) else
                            "rate_limited" if status == 429 else
                            "upstream_error" if 500 <= status < 600 else "unexpected_http")
                    attempts[kind] += 1
                    failures.append({"date": day.isoformat(), "batch": batch, "kind": kind, "httpStatus": status})
                    unresolved = True
                    # Only a confirmed 404 permits a search for another batch.
                    # Redirect, denial, rate limit and upstream errors all close
                    # this scheduled attempt without another route or batch.
                    route_blocked = True
                    break
                try:
                    final_url = getattr(response, "url", url) or url
                    found = validate_var(response.content, day, batch, final_url, clock(), allowed_hosts)
                    if len(found["rows"]) < minimum:
                        raise VarValidationError("insufficient equity coverage versus previous")
                except (VarValidationError, TypeError, AttributeError, ValueError) as exc:
                    attempts["validation_error"] += 1
                    failures.append({"date": day.isoformat(), "batch": batch, "kind": "validation_error", "reason": str(exc)[:160] if isinstance(exc, VarValidationError) else type(exc).__name__})
                    unresolved = True
                    route_blocked = True
                    break
                candidate = found
                attempts["validated"] += 1
                break
            if candidate is not None:
                break
            uncertain_newer = uncertain_newer or unresolved
            if exhausted or route_blocked:
                # Failure is not evidence of absence; do not consult another
                # route or batch during this scheduled attempt.
                break
        if candidate is not None or exhausted or route_blocked:
            break

    def retained(reason):
        source = dict(previous_source, status="stale" if previous.get("rows") else "failed",
                      error=reason, attempts=dict(attempts), failures=failures[-12:], attemptedAt=_stamp(clock()))
        return previous, source

    if candidate is None:
        causes = [k for k in sorted(attempts) if k != "not_found"]
        reason = "VaR retrieval failed: " + ", ".join(f"{k}={attempts[k]}" for k in causes) if causes else "No published C_VAR1 found (HTTP 404)"
        return retained(reason)
    prov = candidate["provenance"]
    if prior_date and (candidate["date"] < prior_date or
                       (candidate["date"] == prior_date and isinstance(prior_batch, int)
                        and prov["batch"] < prior_batch)):
        return retained("Validated candidate is older than retained VaR snapshot")
    stale = candidate["date"] != expected_date.isoformat() or uncertain_newer
    status = "stale" if stale else "ok"
    error = ("Latest expected VaR batch not verified; validated fallback retained" if stale else None)
    # Do not overwrite an identical-day retained file of unknown batch with an
    # older candidate if higher candidate attempts failed. Unknown provenance is
    # a gap, not evidence that the new fallback is better.
    if stale and prior_date == candidate["date"] and prior_batch is None and previous.get("rows"):
        return retained(error)
    return candidate, {
        "status": status, "fetchedAt": prov["fetchedAt"], "error": error,
        "attemptedAt": _stamp(clock()), "attempts": dict(attempts), "failures": failures[-12:],
        "sourceUrl": prov["sourceUrl"], "batch": prov["batch"], "date": candidate["date"],
        "sha256": prov["sha256"], "count": prov["selectedCount"],
    }


def collect_var(session, expected_date, previous=None, previous_source=None, **kw):
    """Correction adapter for scrapers.market.main. Uses the existing requests
    Session, at most one request/second, with no retries on denial/rate limit.
    Explicitly refuses redirects, so no unexpected host is contacted.
    """
    last = None
    def get(url):
        nonlocal last
        now = time.monotonic()
        if last is not None and now - last < 1.0:
            time.sleep(1.0 - (now - last))
        last = time.monotonic()
        return session.get(url, timeout=15, allow_redirects=False)
    return refresh_var(get, expected_date, previous, previous_source, **kw)


def _stamp(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("clock must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
