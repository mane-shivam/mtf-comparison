"""News headlines for the watchlist (data/pins.json): business channels, papers and Google News.

Sources, all free RSS that answers GitHub Actions:
- Google News search (India edition), stock names in batches of BATCH per query, last 2 days. It carries the
  channels and papers (ET, Moneycontrol, Business Standard, Mint, CNBC-TV18, NDTV Profit, ...).
- The market feeds of ET, Moneycontrol, Business Standard, Mint and CNBC-TV18, read directly.
X (Twitter) has no free way in (its API is paid, the public mirrors are gone), so it isn't covered.

A headline counts for a stock only when its title names the company: its name (without Limited, (India)),
a shorter form when that can't be another company, a brand from ALIASES, or the symbol when the symbol can't be
an ordinary word or an index (CDSL yes; BSE no: "BSE Sensex" isn't news about BSE Ltd). A combined search
returns plenty that only mentions a name in passing; the title test keeps what is about the stock.

Writes data/raw/news.json: per stock the last DAYS days, newest first, at most PER_STOCK, each
{id, t (title), src, url, at}. Headlines first seen in this run, at most FRESH_HOURS old, also go to
data/news_new.json (gitignored) for scripts/notify.py. The first run only records, so it notifies nothing.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus

if __package__ in (None, ""):
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))
from scrapers.common import RAW_DIR, ROOT, PoliteSession, now_iso

OUT = RAW_DIR / "news.json"
NEW = ROOT / "data" / "news_new.json"
PINS = ROOT / "data" / "pins.json"
NAMES = ROOT / "public" / "data" / "mtf.json"
MASTER = ROOT / "data" / "nse" / "master.json"
GOOGLE = "https://news.google.com/rss/search?q={q}+when:2d&hl=en-IN&gl=IN&ceid=IN:en"
FEEDS = {
    "Economic Times": "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms",
    "Moneycontrol": "https://www.moneycontrol.com/rss/business.xml",
    "Business Standard": "https://www.business-standard.com/rss/markets-106.rss",
    "Mint": "https://www.livemint.com/rss/markets",
    "CNBC-TV18": "https://www.cnbctv18.com/commonfeeds/v1/cne/rss/market.xml",
}
BATCH = 8
DAYS = 7
PER_STOCK = 20
FRESH_HOURS = 6
# Brand names a headline uses instead of the company name.
ALIASES = {
    "INDIGO": ["IndiGo", "InterGlobe"], "PAYTM": ["Paytm", "One 97"], "POLICYBZR": ["PB Fintech", "Policybazaar"],
    "M&M": ["Mahindra & Mahindra", "M&M"], "BALKRISIND": ["Balkrishna Industries", "BKT"], "GROWW": ["Groww"],
    "PWL": ["PhysicsWallah", "Physics Wallah"], "LENSKART": ["Lenskart"], "URBANCO": ["Urban Company"],
    "SWIGGY": ["Swiggy"], "ZETWERK": ["Zetwerk"], "SHADOWFAX": ["Shadowfax"], "RENTOMOJO": ["Rentomojo"],
    "MILKYMIST": ["Milky Mist"], "HAL": ["HAL", "Hindustan Aeronautics"], "GRSE": ["GRSE", "Garden Reach"],
    "BEL": ["Bharat Electronics"], "SBIN": ["SBI", "State Bank of India"], "TVSMOTOR": ["TVS Motor"],
    "EIHOTEL": ["EIH", "Oberoi Hotels"], "DIVISLAB": ["Divi's", "Divis Lab"], "MCX": ["MCX", "Multi Commodity Exchange"],
    "CDSL": ["CDSL"], "NSE": ["NSE IPO", "National Stock Exchange"], "BSE": ["BSE Ltd", "BSE shares", "BSE stock"],
    "KOTAKBANK": ["Kotak Mahindra Bank", "Kotak Bank"], "BAJFINANCE": ["Bajaj Finance"], "PIIND": ["PI Industries"],
}
# Symbols that are also ordinary words, other companies' names or index names: never matched as a bare word.
AMBIGUOUS = {"BSE", "NSE", "ACE", "SJS", "IGIL", "ICIL", "AZAD", "APOLLO", "INDIGO", "SOLARA", "CHALET", "AMBER",
             "DIXON", "SHAILY", "BIOCON", "GLENMARK", "SUVEN", "CENTUM", "AETHER", "CRAFTSMAN", "MANKIND", "ENTERO",
             "NELCAST", "RUBICON", "SIGMAADV", "AKUMS", "PGIL", "HEGAM", "ZENTEC", "RAYMOND", "INDGN", "SGFIN"}
STOP = {"limited", "ltd", "the", "co", "company", "corporation", "corp"}
# Names that also belong to people, other companies or brokerages quoted as the source ("..., says Nuvama"):
# they count only when a stock word follows them ("Bosch shares", "Cummins India", "Nuvama Q3 results").
WEAK = {"bosch", "cummins", "crisil", "mcx", "raymond", "dixon", "amber", "apollo", "chalet", "solara", "centum",
        "aether", "craftsman", "mankind", "rubicon", "nuvama", "motilal oswal", "anand rathi", "axis", "inox", "sigma"}
NEXT = r"(?:'s )?(?:share|shares|stock|stocks|ltd|limited|india|q[1-4]|results?|profit|order|orders|board|ipo|target|stake|block) "
SECOND_WORD_STOP = {"of", "and", "&", "india", "the"}


def norm(s: str) -> str:
    return " " + re.sub(r"[^a-z0-9&]+", " ", html.unescape(s).lower().replace("’", "'").replace("'s", "")).strip() + " "


def names_for(sym: str, name: str, taken: set[str]) -> list[str]:
    """Ways a headline names the stock, longest first."""
    words = [w for w in re.sub(r"\(.*?\)", " ", name).split() if w.lower().strip(".,") not in STOP]
    # A one-word name of an ambiguous stock ("BSE") is left to its explicit aliases ("BSE Ltd").
    out = [" ".join(words)] if words and not (len(words) == 1 and sym in AMBIGUOUS) else []
    # A two-word form ("Navin Fluorine"), when no other watchlist company starts the same way.
    if len(words) >= 3 and words[1].lower() not in SECOND_WORD_STOP:
        short = " ".join(words[:2])
        if short.lower() not in taken:
            out.append(short)
    out += ALIASES.get(sym, [])
    if sym not in AMBIGUOUS and len(sym) >= 4 and sym.isalpha():
        out.append(sym)
    seen, res = set(), []
    for n in out:
        k = norm(n)
        if len(k.strip()) >= 3 and k not in seen:
            seen.add(k)
            res.append(n)
    return res


def parse_rss(xml: str, source: str | None = None) -> list[dict]:
    items = []
    for it in re.findall(r"<item>(.*?)</item>", xml, re.S):
        def tag(name: str) -> str:
            m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", it, re.S)
            return html.unescape(re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", m.group(1), flags=re.S)).strip() if m else ""
        title, link, src = tag("title"), tag("link"), tag("source") or source or ""
        if src and title.endswith(f" - {src}"):
            title = title[: -len(src) - 3]
        try:
            at = parsedate_to_datetime(tag("pubDate")).astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        if title and link.startswith("http"):
            items.append({"t": title, "src": src, "url": link, "at": at})
    return items


# A one-word name ("Bosch", "Cummins") also names people and places: it counts only with market words around it.
MARKET = re.compile(r" (shares?|stocks?|price|target|rating|buy|sell|hold|q[1-4]|results?|profit|revenue|sales|order|orders|"
                    r"contract|dividend|stake|ipo|crore|cr|rs|ltd|limited|nse|bse|merger|acquisition|acquires|deal|board|ceo|"
                    r"md|plant|capacity|guidance|upgrade|downgrade|rally|rallies|falls|surges|jumps|slips|soars|tanks|record|"
                    r"listing|lists|block|bulk|promoter|pledge|fund|funding|invest|investment|quarter|fy\d\d) ")


def match(items: list[dict], stocks: dict[str, list[str]]) -> dict[str, list[dict]]:
    """Headlines per stock: the title must name it. A headline naming two stocks counts for both."""
    keys = {sym: [norm(n) for n in names] for sym, names in stocks.items()}
    out: dict[str, list[dict]] = {}
    for it in items:
        t = norm(it["t"])
        for sym, ks in keys.items():
            if any(k in t and (re.search(re.escape(k) + NEXT, t) if k.strip() in WEAK
                               else len(k.split()) > 1 or MARKET.search(t)) for k in ks):
                out.setdefault(sym, []).append(it)
    return out


def item_id(title: str) -> str:
    return hashlib.sha1(norm(title).encode()).hexdigest()[:12]


def main(now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    pins = (json.loads(PINS.read_text()) if PINS.exists() else {}).get("pins", [])
    names = {r["symbol"]: r["name"] for r in json.loads(MASTER.read_text())} if MASTER.exists() else {}
    names.update({r["symbol"]: r["name"] for r in (json.loads(NAMES.read_text()) if NAMES.exists() else [])})
    first2 = [" ".join([w for w in re.sub(r"\(.*?\)", " ", names.get(s, s)).split() if w.lower() not in STOP][:2]).lower() for s in pins]
    taken = {k for k in first2 if first2.count(k) > 1}
    stocks = {s: names_for(s, names.get(s, s), taken) for s in pins}
    s = PoliteSession(referer="https://news.google.com/")
    items: list[dict] = []
    failed = 0
    for src, url in FEEDS.items():
        try:
            items += parse_rss(s.get(url).text, src)
        except Exception as e:  # noqa: BLE001 - one feed down doesn't stop the rest
            failed += 1
            print(f"[news] {src}: {type(e).__name__}")
    syms = [x for x in pins if stocks.get(x)]
    for i in range(0, len(syms), BATCH):
        q = " OR ".join(f'"{stocks[x][0]}"' for x in syms[i:i + BATCH])
        try:
            items += parse_rss(s.get(GOOGLE.format(q=quote_plus(q))).text)
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"[news] Google News batch {i // BATCH + 1}: {type(e).__name__}")
    prev = json.loads(OUT.read_text()) if OUT.exists() else None
    seen = {x["id"] for v in (prev or {}).get("stocks", {}).values() for x in v}
    keep_from = now - timedelta(days=DAYS)
    out: dict[str, list[dict]] = {}
    for sym, its in match(items, stocks).items():
        for it in its:
            if it["at"] >= keep_from:
                out.setdefault(sym, []).append({"id": item_id(it["t"]), "t": it["t"], "src": it["src"], "url": it["url"],
                                                "at": it["at"].isoformat().replace("+00:00", "Z")})
    # Earlier headlines still inside the window stay, so a quiet hour doesn't empty a stock.
    for sym, old in ((prev or {}).get("stocks") or {}).items():
        if sym in stocks:
            out.setdefault(sym, []).extend(x for x in old if x["at"] >= keep_from.isoformat().replace("+00:00", "Z"))
    for sym, its in out.items():
        uniq = {}
        for x in sorted(its, key=lambda x: x["at"], reverse=True):
            uniq.setdefault(x["id"], x)
        out[sym] = list(uniq.values())[:PER_STOCK]
    fresh_from = (now - timedelta(hours=FRESH_HOURS)).isoformat().replace("+00:00", "Z")
    new = [{"symbol": sym, **x} for sym, its in out.items() for x in its if x["id"] not in seen and x["at"] >= fresh_from]
    NEW.unlink(missing_ok=True)
    if prev is not None and new:
        NEW.write_text(json.dumps(new, ensure_ascii=False, indent=1) + "\n")
    total = len(FEEDS) + (len(syms) + BATCH - 1) // BATCH
    if failed == total:
        print("[news] every source failed: keeping the last news")
        return 1
    OUT.write_text(json.dumps({"fetchedAt": now_iso(), "stocks": dict(sorted(out.items()))}, ensure_ascii=False,
                              separators=(",", ":")) + "\n")
    print(f"[news] {sum(map(len, out.values()))} headlines for {len(out)} of {len(pins)} stocks; "
          f"{len(new) if prev is not None else 0} new; {failed} of {total} sources failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
