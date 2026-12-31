"""NSE data that can affect an MTF position, from 3 days ago onwards.

Sources (all NSE, which answers GitHub Actions):
- F&O ban: nsearchives.nseindia.com/content/fo/fo_secban.csv
- Price bands and series: nsearchives.nseindia.com/content/equities/sec_list.csv (2%/5%/10% circuit,
  BE/BZ trade-to-trade)
- Board meetings: /api/corporate-board-meetings (purpose, agenda, link to the filing)
- Corporate actions: /api/corporates-corporateActions (ex-dates for dividends, splits, bonuses, ...)
- Announcements: /api/corporate-announcements, kept only for categories that can hurt a position
  (default, insolvency, auditor exit, regulatory action, rating, litigation, pledges, ...)

Writes data/raw/events.json. A part that fails keeps its previous data and is marked stale.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import date, datetime, timedelta, timezone

if __package__ in (None, ""):
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))
from scrapers.common import RAW_DIR, PoliteSession, now_iso

BAN_CSV = "https://nsearchives.nseindia.com/content/fo/fo_secban.csv"
SEC_LIST = "https://nsearchives.nseindia.com/content/equities/sec_list.csv"
ANNOUNCEMENTS = "https://www.nseindia.com/api/corporate-announcements?index=equities&from_date={f}&to_date={t}"
NSE_PAGE = "https://www.nseindia.com/companies-listing/corporate-filings-event-calendar"
BOARD = "https://www.nseindia.com/api/corporate-board-meetings?index=equities&from_date={f}&to_date={t}"
ACTIONS = "https://www.nseindia.com/api/corporates-corporateActions?index=equities&from_date={f}&to_date={t}"
QUOTE = "https://www.nseindia.com/get-quotes/equity?symbol={sym}"
OUT = RAW_DIR / "events.json"
IST = timezone(timedelta(hours=5, minutes=30))
LOOKBACK_DAYS = 3
AHEAD_DAYS = 90


def iso(d: str) -> str | None:
    for fmt in ("%d-%b-%Y", "%d-%m-%Y", "%d-%B-%Y"):
        try:
            return datetime.strptime(d.strip(), fmt).date().isoformat()
        except (ValueError, AttributeError):
            pass
    return None


def parse_ban(text: str) -> dict:
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    m = re.search(r"Trade Date\s+(\S+?):?$", lines[0]) if lines else None
    symbols = [l.split(",", 1)[1].strip().upper() for l in lines[1:] if "," in l]
    return {"date": iso(m.group(1).rstrip(":")) if m else None, "symbols": symbols}


def meeting_title(purpose: str, desc: str) -> str:
    """'Financial Results/Dividend' -> 'Results · Dividend'; a bare intimation is read from its text."""
    text = f"{purpose} {desc}".lower() if purpose.lower().startswith("board meeting") else purpose.lower()
    parts = []
    for key, label in (("result", "Results"), ("dividend", "Dividend"), ("bonus", "Bonus"), ("split", "Split"),
                       ("sub-division", "Split"), ("buy back", "Buyback"), ("buyback", "Buyback"),
                       ("fund rais", "Fund raising"), ("right", "Rights"), ("merger", "Merger"),
                       ("amalgamation", "Merger"), ("scheme", "Scheme")):
        if key in text and label not in parts:
            parts.append(label)
    return " · ".join(parts) if parts else "Board meeting"


def parse_board(rows: list) -> list[dict]:
    """One event per stock and meeting date, keeping the most informative row and a readable link."""
    best: dict[tuple, dict] = {}
    for r in rows or []:
        sym, when = (r.get("bm_symbol") or "").upper(), iso(r.get("bm_date") or "")
        if not sym or not when:
            continue
        att = r.get("attachment") or ""
        link = att if att.lower().endswith(".pdf") else (r.get("ixbrl") or att or QUOTE.format(sym=sym))
        ev = {"symbol": sym, "date": when, "kind": "meeting",
              "title": meeting_title(r.get("bm_purpose") or "", r.get("bm_desc") or ""),
              "detail": " ".join((r.get("bm_desc") or "").split())[:240], "link": link}
        k = (sym, when)
        if k not in best or (best[k]["title"] == "Board meeting" and ev["title"] != "Board meeting"):
            best[k] = ev
    return list(best.values())


def action_title(subject: str) -> str:
    s = subject.lower()
    for key, label in (("dividend", "Ex-dividend"), ("bonus", "Bonus"), ("split", "Split"), ("sub-division", "Split"),
                       ("rights", "Rights"), ("buy back", "Buyback"), ("buyback", "Buyback"),
                       ("distribution", "Distribution"), ("demerger", "Demerger"), ("agm", "AGM"),
                       ("annual general", "AGM"), ("interest", "Interest payment"), ("redemption", "Redemption")):
        if key in s:
            return label
    return "Corporate action"


def parse_actions(rows: list) -> list[dict]:
    out = []
    for r in rows or []:
        sym, when = (r.get("symbol") or "").upper(), iso(r.get("exDate") or "")
        if not sym or not when:
            continue
        subject = " ".join((r.get("subject") or "").split())
        out.append({"symbol": sym, "date": when, "kind": "action", "title": action_title(subject),
                    "detail": subject[:240], "link": QUOTE.format(sym=sym)})
    return out


# Announcement categories worth flagging: (text in NSE's category, short title, level).
# 'alert' = can seriously hurt the stock; 'watch' = worth reading before adding to the position.
NEWS_RULES = [
    ("defaults on payment", "Payment default", "alert"),
    ("default", "Default", "alert"),
    ("insolvency", "Insolvency (CIRP)", "alert"),
    ("resignation of statutory auditor", "Auditor resigned", "alert"),
    ("action(s) taken or orders passed", "Regulatory/tax order", "watch"),
    ("action(s) initiated or orders passed", "Regulatory/tax order", "watch"),
    ("suspension of key licenses", "Licence/approval disclosure — verify", "watch"),
    ("fraud", "Fraud", "alert"),
    ("winding up", "Winding up", "alert"),
    ("delist", "Delisting", "alert"),
    ("change in auditors", "Auditor change", "watch"),
    ("disclosure of material issue", "Material issue", "watch"),
    ("pendency of litigation", "Litigation", "watch"),
    ("credit rating", "Credit rating update", "watch"),
    ("resignation of director/kmp/smp", "Director/KMP resigned", "watch"),
    ("sebi takeover", "Stake/pledge disclosure", "watch"),
    ("open offer", "Open offer", "watch"),
    ("demerger", "Demerger", "watch"),
    ("amalgamation/merger", "Merger", "watch"),
    ("buy back", "Buyback", "watch"),
    ("buyback", "Buyback", "watch"),
]


LICENCE_VERIFY = "Licence/approval disclosure — verify"
ENV_VERIFY = "Environmental clearance disclosure — verify"
GPIL_EC_LINK = "https://nsearchives.nseindia.in/corporate/GPIL_31122026164954_GPILNSEBSEECISP31122026.pdf"
FAZE_PLI_LINK = "https://nsearchives.nseindia.in/corporate/FAZETHREE_31122026171209_Intimation.pdf"


def licence_title(detail):
    t = " ".join((detail or "").casefold().split())
    positive = re.search(r"\bgrant of environmental clearance\b", t)
    adverse = re.search(r"\b(?:suspend\w*|suspension|revok\w*|revocation|cancel\w*|reject\w*|refus\w*|deni\w*|deny\w*|withdraw\w*|stay\w*|not|no)\b", t)
    return ENV_VERIFY if positive and not adverse else LICENCE_VERIFY


def correct_legacy_licence_event(e):
    identity = (e.get("symbol"), e.get("date"), e.get("kind"), e.get("title"), e.get("link"))
    if identity in (
            ("GPIL", "2026-12-31", "news", "Licence suspended", GPIL_EC_LINK),
            ("FAZE3Q", "2026-12-31", "news", "Licence suspended", FAZE_PLI_LINK)):
        return {**e, "title": licence_title(e.get("detail")), "level": "watch"}
    return e


CIRP_TRADING_WINDOW_VERIFY = "Trading-window notice — existing CIRP context"
OSIA_WINDOW_LINK = "https://nsearchives.nseindia.in/corporate/OSIAHYPER_31122026194705_Trading_Window_Closure_OSIA_Dec-26.pdf"
OSIA_WINDOW_DETAIL = ("Intimation for Closing of Trading Window in terms of SEBI "
                      "(Prohibition of Insider Trading), Regulation 2015- Osia Hyper Retail Limited Undergoing CIRP.")


def is_known_routine_cirp_window(sym, when, category, detail, link):
    """Exact routine-notice identity and exact base category; extensions retain the original alert."""
    normal = lambda x: " ".join((x or "").casefold().split())
    return ((sym, when, link) == ("OSIAHYPER", "2026-12-31", OSIA_WINDOW_LINK)
            and normal(category) == "corporate insolvency resolution process"
            and normal(detail) == normal(OSIA_WINDOW_DETAIL))


def parse_announcements(rows: list) -> list[dict]:
    out, seen = [], set()
    for r in rows or []:
        cat = (r.get("desc") or "").lower()
        rule = next((x for x in NEWS_RULES if x[0] in cat), None)
        sym = (r.get("symbol") or "").upper()
        when = iso((r.get("an_dt") or "")[:11])
        if not rule or not sym or not when:
            continue
        detail = " ".join((r.get("attchmntText") or "").split())
        title = licence_title(detail) if rule[0] == "suspension of key licenses" else rule[1]
        level = rule[2]
        if rule[0] == "insolvency" and is_known_routine_cirp_window(sym, when, cat, detail, r.get("attchmntFile")):
            title, level = CIRP_TRADING_WINDOW_VERIFY, "watch"
        key = (sym, when, title)
        if key in seen:
            continue
        seen.add(key)
        text = detail or " ".join((r.get("desc") or "").split())
        out.append({"symbol": sym, "date": when, "kind": "news", "level": level, "title": title,
                    "detail": text[:240], "link": r.get("attchmntFile") or QUOTE.format(sym=sym)})
    return out


def parse_results_out(rows: list) -> list[dict]:
    """Results filings (the outcome of a results board meeting), one per stock and day, with the filing link."""
    out, seen = [], set()
    for r in rows or []:
        cat = (r.get("desc") or "").lower()
        text = " ".join((r.get("attchmntText") or "").split())
        is_result = ("integrated filing- financial" in cat or "financial result" in cat
                     or ("outcome of board meeting" in cat and "result" in text.lower()))
        sym, when = (r.get("symbol") or "").upper(), iso((r.get("an_dt") or "")[:11])
        if not is_result or not sym or not when:
            continue
        # A clarification about previously filed results is not a new result.
        # Require explicit category or exchange-request/reply wording rather than
        # generic mentions of financial results or the word clarification alone.
        clarification = ("clarification" in cat or re.search(
            r"\b(?:exchange\s+(?:(?:has|had)\s+)?(?:sought|requested|asked\s+for)\s+clarification"
            r"|(?:reply|response)\s+to\s+(?:the\s+)?(?:exchange\s+)?clarification)\b",
            text.lower()) is not None)
        kind = "news" if clarification else "result"
        title = "Financial-results clarification — verify" if clarification else "Results out"
        key = (sym, when, kind, title)
        if key in seen:
            continue
        seen.add(key)
        event = {"symbol": sym, "date": when, "kind": kind, "title": title,
                 "detail": text[:240], "link": r.get("attchmntFile") or QUOTE.format(sym=sym)}
        if clarification:
            event["level"] = "watch"
        out.append(event)
    return out


def parse_sec_list(text: str) -> dict:
    """Stocks with a tight price band (2/5/10%) or in trade-to-trade (BE/BZ): {symbol: {band, series}}."""
    import csv
    import io
    out = {}
    for r in csv.DictReader(io.StringIO(text)):
        r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
        sym, series, band = r.get("Symbol", "").upper(), r.get("Series", ""), r.get("Band", "")
        if not sym or series not in ("EQ", "BE", "BZ"):
            continue
        tight = band in ("2", "5", "10")
        if tight or series in ("BE", "BZ"):
            out[sym] = {"band": int(band) if band.isdigit() else None, "series": series}
    return out


def main() -> int:
    today = datetime.now(IST).date()
    f, t = (today - timedelta(days=LOOKBACK_DAYS)).strftime("%d-%m-%Y"), (today + timedelta(days=AHEAD_DAYS)).strftime("%d-%m-%Y")
    prev = json.loads(OUT.read_text()) if OUT.exists() else {"sources": {}, "ban": None, "events": []}
    sources: dict = {}
    s = PoliteSession(referer=NSE_PAGE)

    try:
        ban = parse_ban(s.get(BAN_CSV).text)
        if not ban["date"]:
            raise RuntimeError("could not read the trade date")
        sources["ban"] = {"status": "ok", "fetchedAt": now_iso(), "error": None}
    except Exception as e:  # noqa: BLE001
        print(f"[events] F&O ban list failed: {e}")
        ban = prev.get("ban")
        sources["ban"] = {**prev["sources"].get("ban", {}), "status": "stale" if ban else "failed", "error": str(e)[:300]}

    try:
        bands = parse_sec_list(s.get(SEC_LIST).text)
        if len(bands) < 50:
            raise RuntimeError(f"only {len(bands)} rows with a band or T2T series")
        sources["bands"] = {"status": "ok", "fetchedAt": now_iso(), "error": None}
    except Exception as e:  # noqa: BLE001
        print(f"[events] price bands failed: {e}")
        bands = prev.get("bands") or {}
        sources["bands"] = {**prev["sources"].get("bands", {}), "status": "stale" if bands else "failed", "error": str(e)[:300]}

    try:
        s.s.headers["Accept"] = "application/json, text/plain, */*"
        s.get(NSE_PAGE)  # sets the cookies the API checks
        events = parse_board(s.get(BOARD.format(f=f, t=t)).json()) + parse_actions(s.get(ACTIONS.format(f=f, t=t)).json())
        announcements = s.get(ANNOUNCEMENTS.format(f=f, t=today.strftime("%d-%m-%Y"))).json()
        events += parse_announcements(announcements) + parse_results_out(announcements)
        if not events:
            raise RuntimeError("NSE returned no events")
        sources["events"] = {"status": "ok", "fetchedAt": now_iso(), "count": len(events), "error": None}
    except Exception as e:  # noqa: BLE001
        print(f"[events] corporate events failed: {e}")
        events = prev.get("events", [])
        sources["events"] = {**prev["sources"].get("events", {}), "status": "stale" if events else "failed", "error": str(e)[:300]}

    events = [correct_legacy_licence_event(e) for e in events]
    cutoff = (today - timedelta(days=LOOKBACK_DAYS)).isoformat()
    events = sorted((e for e in events if e["date"] >= cutoff), key=lambda e: (e["symbol"], e["date"]))
    OUT.write_text(json.dumps({"fetchedAt": now_iso(), "sources": sources, "ban": ban, "bands": bands, "events": events},
                              indent=0) + "\n")
    print(f"[events] ban {ban and ban['date']}: {ban and ban['symbols']}; {len(events)} events from {cutoff}")
    return 0 if any(v.get("status") == "ok" for v in sources.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
