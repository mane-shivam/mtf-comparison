"""News headlines for the watchlist (data/pins.json): business channels, papers and Google News.

Sources, all free RSS that answers GitHub Actions:
- Google News search (India edition), stock names in batches of BATCH per query, last 2 days. It carries the
  channels and papers (ET, Moneycontrol, Business Standard, Mint, CNBC-TV18, NDTV Profit, ...).
- The feeds of ET, Moneycontrol, Business Standard, Mint, CNBC-TV18 (markets and latest) and NDTV Profit.
- Telegram channels with a public web preview (t.me/s/...): RedBox India's flashes (the same feed as its X
  account, @REDBOXINDIA) and Moneycontrol. Read back page by page to the last run, so a busy hour isn't cut.
X itself has no free way in (its API is paid, the public mirrors are gone); RedBox comes through its Telegram.

`--fast` (the 15-minute light refreshes) reads the Telegram channels and the feeds only; the full hourly run
adds the Google News searches.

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
import time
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
# Outlets' own feeds: (source, url). Several feeds per outlet, since each feed carries only one section.
FEEDS = [
    ("Economic Times", "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"),
    ("Economic Times", "https://economictimes.indiatimes.com/markets/stocks/news/rssfeeds/2146843.cms"),
    ("Economic Times", "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"),
    ("Economic Times", "https://economictimes.indiatimes.com/industry/rssfeeds/13352306.cms"),
    ("Moneycontrol", "https://www.moneycontrol.com/rss/business.xml"),
    ("Moneycontrol", "https://www.moneycontrol.com/rss/latestnews.xml"),
    ("Moneycontrol", "https://www.moneycontrol.com/rss/buzzingstocks.xml"),
    ("Moneycontrol", "https://www.moneycontrol.com/rss/results.xml"),
    ("Moneycontrol", "https://www.moneycontrol.com/rss/marketreports.xml"),
    ("Business Standard", "https://www.business-standard.com/rss/markets-106.rss"),
    ("Business Standard", "https://www.business-standard.com/rss/markets-news-10601.rss"),
    ("Business Standard", "https://www.business-standard.com/rss/companies-101.rss"),
    ("Business Standard", "https://www.business-standard.com/rss/latest.rss"),
    ("Mint", "https://www.livemint.com/rss/markets"),
    ("Mint", "https://www.livemint.com/rss/companies"),
    ("Mint", "https://www.livemint.com/rss/news"),
    ("CNBC-TV18", "https://www.cnbctv18.com/commonfeeds/v1/cne/rss/market.xml"),
    ("CNBC-TV18", "https://www.cnbctv18.com/commonfeeds/v1/cne/rss/latest.xml"),
    ("NDTV Profit", "https://feeds.feedburner.com/ndtvprofit-latest"),
]
# Telegram channels: source name -> channel. Their public preview (t.me/s/<channel>) needs no account.
# RedBox (its channel is titled "RedboxGlobal India") is mandatory: it is retried, and data/health
# reports it within the hour when it can't be read (scripts/health.py).
TELEGRAM = {"RedBox India": "Indiaredboxglobal", "Moneycontrol": "moneycontrolcom"}
REQUIRED = {"RedBox India"}
TG_PAGES = 15  # at most this many pages (about 20 posts each) back per channel per run
BATCH = 8
DAYS = 7
PER_STOCK = 20  # stories per stock
MAX_ALSO = 6  # other outlets' copies kept per story
FRESH_HOURS = 6
# Brand names a headline uses instead of the company name.
ALIASES = {
    "INDIGO": ["IndiGo", "InterGlobe"], "FIBE": ["Fibe"], "HINDUNILVR": ["HUL"], "INCRDFIN": ["InCred"],
    "KIRLOSENG": ["Kirloskar Oil"], "KPIL": ["Kalpataru Projects"], "SPAL": ["SP Apparels", "S.P. Apparels"], "GVT&D": ["GE Vernova T&D", "GE T&D India"],
    "POWERINDIA": ["Hitachi Energy India"], "IGIL": ["IGI India", "International Gemological Institute (India)"], "PAYTM": ["Paytm", "One 97"], "POLICYBZR": ["PB Fintech", "Policybazaar"],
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
             "NELCAST", "RUBICON", "SIGMAADV", "AKUMS", "PGIL", "HEGAM", "ZENTEC", "RAYMOND", "INDGN", "SGFIN", "APEX",
             # Ordinary words: "urban development", "persistent inflation", "endurance race".
             "URBANCO", "PERSISTENT", "ENDURANCE"}
STOP = {"limited", "ltd", "the", "co", "company", "corporation", "corp"}
# Names that also belong to people, other companies or brokerages quoted as the source ("..., says Nuvama"):
# they count only when a stock word follows them ("Bosch shares", "Cummins India", "Nuvama Q3 results").
WEAK = {"bosch", "cummins", "crisil", "mcx", "raymond", "dixon", "amber", "apollo", "chalet", "solara", "centum",
        "aether", "craftsman", "mankind", "rubicon", "nuvama", "motilal oswal", "anand rathi", "axis", "inox", "sigma",
        "skipper"}
NEXT = r"(?:'s )?(?:share|shares|stock|stocks|ltd|limited|india|q[1-4]|results?|profit|order|orders|board|ipo|target|stake|block) "
SECOND_WORD_STOP = {"of", "and", "&", "india", "the"}


def norm(s: str) -> str:
    return " " + re.sub(r"[^a-z0-9&]+", " ", html.unescape(s).lower().replace("’", "'").replace("'s", "")).strip() + " "


# Indian arms of global companies: the two-word form is the global parent ("GE Vernova", "Hitachi Energy",
# "International Gemological"), so only the full Indian name or an alias counts. Also names whose first two
# words are initials ("S. P." of S. P. Apparels).
PARENT_NAMED = {"GVT&D", "POWERINDIA", "IGIL", "SPAL"}


def names_for(sym: str, name: str, taken: set[str]) -> list[str]:
    """Ways a headline names the stock, longest first."""
    words = [w for w in re.sub(r"\(.*?\)", " ", name).split() if w.lower().strip(".,") not in STOP]
    # A one-word name of an ambiguous stock ("BSE") is left to its explicit aliases ("BSE Ltd").
    out = [" ".join(words)] if words and not (len(words) == 1 and sym in AMBIGUOUS) else []
    # A two-word form ("Navin Fluorine"), when no other watchlist company starts the same way.
    if len(words) >= 3 and words[1].lower() not in SECOND_WORD_STOP and sym not in PARENT_NAMED:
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


# Quote pages and grey-market trackers that Google News lists as headlines: not news.
NOT_NEWS = re.compile(r"share price today|stock price live|price live nse|live nse|ipo gmp|grey market premium|"
                      r"share price news: price rise|trader analysis \| stockiq", re.I)


def match(items: list[dict], stocks: dict[str, list[str]]) -> dict[str, list[dict]]:
    """Headlines per stock: the title must name it. A headline naming two stocks counts for both."""
    keys = {sym: [norm(n) for n in names] for sym, names in stocks.items()}
    out: dict[str, list[dict]] = {}
    for it in items:
        if NOT_NEWS.search(it["t"]):
            continue
        t = norm(it["t"])
        for sym, ks in keys.items():
            if any(k in t and (re.search(re.escape(k) + NEXT, t) if k.strip() in WEAK
                               else len(k.split()) > 1 or MARKET.search(t)) for k in ks):
                out.setdefault(sym, []).append(it)
    return out


def parse_telegram(page: str, channel: str, source: str) -> list[dict]:
    """Posts on a t.me/s/<channel> page: the first line (or 200 characters) as the title, the post as the link."""
    out = []
    for block in re.split(r'(?=<div class="tgme_widget_message_wrap)', page)[1:]:
        post = re.search(r'data-post="([^"]+/\d+)"', block)
        text = re.search(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', block, re.S)
        when = re.search(r'<time[^>]*datetime="([^"]+)"', block)
        if not (post and text and when):
            continue
        body = html.unescape(re.sub(r"<br\s*/?>", "\n", text.group(1)))
        body = re.sub(r"<[^>]+>", "", body).strip()
        first = body.split("\n")[0].strip() or body
        try:
            at = datetime.fromisoformat(when.group(1)).astimezone(timezone.utc)
        except ValueError:
            continue
        out.append({"t": first[:200], "src": source, "url": f"https://t.me/{post.group(1)}", "at": at,
                    "n": int(post.group(1).rsplit("/", 1)[1])})
    return out


def read_telegram(s, channel: str, source: str, since: datetime) -> list[dict]:
    """A channel's posts back to `since`, following its "older posts" pages."""
    got: list[dict] = []
    url = f"https://t.me/s/{channel}"
    for _ in range(TG_PAGES):
        posts = parse_telegram(s.get(url).text, channel, source)
        if not posts:
            if not got:  # an empty first page means the preview is blocked or its layout changed
                raise ValueError("no posts on the channel page")
            break
        got += posts
        oldest = min(posts, key=lambda p: p["n"])
        if oldest["at"] <= since:
            break
        url = f"https://t.me/s/{channel}?before={oldest['n']}"
    return [{k: v for k, v in p.items() if k != "n"} for p in got if p["at"] > since]


# Words that say nothing about which story it is.
FILLER = set("a an the of to in on for and as at by with from is are was be its it this that after amid over into up "
             "down shares share stock stocks ltd limited india co company says said news today market markets nse bse "
             "rs cr crore".split())
SAME_WINDOW = timedelta(hours=36)


def story_words(title: str, names: list[str]) -> set[str]:
    """The words of a headline that say what happened: the company's own names and filler words removed,
    the rest cut to 6 letters so "raises"/"raised" match."""
    t = norm(title)
    for n in names:
        t = t.replace(norm(n), " ")
    return {w[:6] for w in t.split() if w not in FILLER and len(w) > 1}


def same_story(a: set[str], b: set[str]) -> bool:
    """Two headlines report one story when at least half the smaller one's words (and two or more) are shared."""
    common = len(a & b)
    return common >= 2 and common >= 0.5 * min(len(a), len(b))


def stories(items: list[dict], names: list[str]) -> list[dict]:
    """One entry per story: the earliest headline (the fastest source), with the other outlets' copies under "also"."""
    flat = []
    for x in items:
        flat.append({k: v for k, v in x.items() if k != "also"})
        flat += [dict(a) for a in x.get("also") or []]
    uniq: dict[str, dict] = {}
    for x in sorted(flat, key=lambda x: x["at"]):
        uniq.setdefault(x["id"], x)
    groups: list[list[tuple[set[str], dict]]] = []
    for x in uniq.values():
        w = story_words(x["t"], names)
        for g in groups:
            if any(same_story(w, gw) and _gap(x["at"], gx["at"]) <= SAME_WINDOW for gw, gx in g):
                g.append((w, x))
                break
        else:
            groups.append([(w, x)])
    out = []
    for g in groups:
        first, rest = g[0][1], [x for _, x in g[1:]]
        out.append({**first, **({"also": [{k: x[k] for k in ("id", "t", "src", "url", "at")} for x in rest][:MAX_ALSO]}
                                 if rest else {})})
    return sorted(out, key=lambda x: x["at"], reverse=True)


def _gap(a: str, b: str) -> timedelta:
    return abs(datetime.fromisoformat(a.replace("Z", "+00:00")) - datetime.fromisoformat(b.replace("Z", "+00:00")))


def item_id(title: str) -> str:
    return hashlib.sha1(norm(title).encode()).hexdigest()[:12]


MOVERS = ROOT / "public" / "data" / "movers.json"


def recent_movers(now: datetime) -> list[str]:
    try:
        m = json.loads(MOVERS.read_text())
        if now - datetime.fromisoformat(m["at"].replace("Z", "+00:00")) > timedelta(hours=2):
            return []
        return list(dict.fromkeys(r["sym"] for ix in m["indices"].values() for side in ("gainers", "losers") for r in ix[side]))
    except (OSError, ValueError, KeyError, TypeError):
        return []


def main(now: datetime | None = None, fast: bool = False) -> int:
    now = now or datetime.now(timezone.utc)
    pins = (json.loads(PINS.read_text()) if PINS.exists() else {}).get("pins", [])
    # The hour's top Nifty movers get their news looked up too, watchlist or not (scrapers/movers.py).
    pins = list(dict.fromkeys(pins + recent_movers(now)))
    names = {r["symbol"]: r["name"] for r in json.loads(MASTER.read_text())} if MASTER.exists() else {}
    names.update({r["symbol"]: r["name"] for r in (json.loads(NAMES.read_text()) if NAMES.exists() else [])})
    first2 = [" ".join([w for w in re.sub(r"\(.*?\)", " ", names.get(s, s)).split() if w.lower() not in STOP][:2]).lower() for s in pins]
    taken = {k for k in first2 if first2.count(k) > 1}
    stocks = {s: names_for(s, names.get(s, s), taken) for s in pins}
    s = PoliteSession(referer="https://news.google.com/")
    items: list[dict] = []
    failed = 0
    prev = json.loads(OUT.read_text()) if OUT.exists() else None
    # Last good read and last error per source (names only), for the health check.
    status: dict[str, dict] = dict((prev or {}).get("sources") or {})

    def mark(src: str, ok: bool, err: str | None = None) -> None:
        st = dict(status.get(src) or {})
        if ok:
            st["fetchedAt"], st["error"] = now_iso(), None
        elif not st.get("error"):
            st["error"] = err
        status[src] = st

    feed_ok: dict[str, bool] = {}
    for src, url in FEEDS:
        try:
            items += parse_rss(s.get(url).text, src)
            feed_ok[src] = True
        except Exception as e:  # noqa: BLE001 - one feed down doesn't stop the rest
            failed += 1
            feed_ok.setdefault(src, False)
            print(f"[news] {src} feed: {type(e).__name__}")
    for src, ok in feed_ok.items():
        mark(src, ok, None if ok else "every feed failed")
    # Telegram back to the last run (a little overlap), or the last few hours on a first run.
    last = datetime.fromisoformat(prev["fetchedAt"].replace("Z", "+00:00")) if prev and prev.get("fetchedAt") else None
    since = (last - timedelta(minutes=10)) if last else now - timedelta(hours=FRESH_HOURS)
    since = max(since, now - timedelta(days=1))
    for src, ch in TELEGRAM.items():
        for attempt in range(3 if src in REQUIRED else 1):
            try:
                items += read_telegram(s, ch, src, since)
                mark(src, True)
                break
            except Exception as e:  # noqa: BLE001
                if attempt == (2 if src in REQUIRED else 0):
                    failed += 1
                    mark(src, False, type(e).__name__)
                    print(f"[news] Telegram {src}: {type(e).__name__}"
                          + (" (required source)" if src in REQUIRED else ""))
                else:
                    time.sleep(5)
    syms = [x for x in pins if stocks.get(x)] if not fast else []
    for i in range(0, len(syms), BATCH):
        q = " OR ".join(f'"{stocks[x][0]}"' for x in syms[i:i + BATCH])
        try:
            items += parse_rss(s.get(GOOGLE.format(q=quote_plus(q))).text)
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"[news] Google News batch {i // BATCH + 1}: {type(e).__name__}")
    seen = {i for v in (prev or {}).get("stocks", {}).values() for x in v
            for i in [x["id"], *(a["id"] for a in x.get("also") or [])]}
    keep_from = now - timedelta(days=DAYS)
    out: dict[str, list[dict]] = {}
    for sym, its in match(items, stocks).items():
        for it in its:
            if it["at"] >= keep_from:
                out.setdefault(sym, []).append({"id": item_id(it["t"]), "t": it["t"], "src": it["src"].strip(), "url": it["url"],
                                                "at": it["at"].isoformat().replace("+00:00", "Z")})
    # Earlier headlines still inside the window stay, so a quiet hour doesn't empty a stock.
    for sym, old in ((prev or {}).get("stocks") or {}).items():
        if sym in stocks:
            # Re-checked against today's matching rules, so a rule tightened later also clears old headlines.
            kept = [x for x in old if x["at"] >= keep_from.isoformat().replace("+00:00", "Z")]
            kept = [{**x, "also": [a for a in x.get("also") or [] if match([a], {sym: stocks[sym]})]}
                    for x in kept if match([x], {sym: stocks[sym]})]
            out.setdefault(sym, []).extend(kept)
    for sym, its in out.items():
        out[sym] = stories(its, stocks[sym])[:PER_STOCK]
    fresh_from = (now - timedelta(hours=FRESH_HOURS)).isoformat().replace("+00:00", "Z")
    # New stories only: a story is new when none of its copies was seen before (another outlet repeating it isn't).
    new = [{"symbol": sym, **{k: v for k, v in x.items() if k != "also"}} for sym, its in out.items() for x in its
           if x["at"] >= fresh_from and not ({x["id"], *(a["id"] for a in x.get("also") or [])} & seen)]
    NEW.unlink(missing_ok=True)
    if prev is not None and new:
        NEW.write_text(json.dumps(new, ensure_ascii=False, indent=1) + "\n")
    total = len(FEEDS) + len(TELEGRAM) + (len(syms) + BATCH - 1) // BATCH
    if failed == total:
        print("[news] every source failed: keeping the last news")
        return 1
    OUT.write_text(json.dumps({"fetchedAt": now_iso(), "sources": dict(sorted(status.items())),
                               "stocks": dict(sorted(out.items()))}, ensure_ascii=False,
                              separators=(",", ":")) + "\n")
    print(f"[news] {sum(map(len, out.values()))} stories for {len(out)} of {len(pins)} stocks; "
          f"{len(new) if prev is not None else 0} new; {failed} of {total} sources failed")
    return 0


if __name__ == "__main__":
    sys.exit(main(fast="--fast" in sys.argv))
