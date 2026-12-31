"""Send this refresh's new alerts (data/alerts_new.json), private top-up warnings and the morning summary
(both from scripts/portfolio.py) to the phone.

Channels, each turned on by setting repository secrets (Settings > Secrets and variables > Actions):
- Telegram: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID
- ntfy (ntfy.sh app): NTFY_TOPIC, a long random topic name only you know
SITE_URL is the dashboard link added to each message. With no channel configured this does nothing.
"""

from __future__ import annotations

import json
from urllib.parse import quote
import os
import re
from datetime import datetime, timedelta, timezone
import sys
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # scrapers.holidays

import requests

ROOT = Path(__file__).resolve().parent.parent
NEW = ROOT / "data" / "alerts_new.json"
PRIVATE = ROOT / "data" / "private_alerts.json"  # top-up warnings, from scripts/portfolio.py
SUMMARY = ROOT / "data" / "summary.json"  # morning summary, from scripts/portfolio.py
SIGNIN = ROOT / "data" / "signin.json"  # "sign in to Rupeezy", from scripts/brokers.py
HEALTH = ROOT / "data" / "health.json"  # data sources that stopped updating, from scripts/health.py
HELD = ROOT / "data" / "held.json"
NEWS = ROOT / "data" / "news_new.json"  # new headlines, from scrapers/news.py (gitignored)  # stocks held, per broker, from scripts/portfolio.py (gitignored)

# ntfy priority: what concerns your holdings is "high"; a held stock entering ASM/GSM/ESM (or moving up a stage)
# is "urgent", the top level, which can sound through Do Not Disturb; everything else stays "default".
PRIORITY_NORMAL, PRIORITY_PORTFOLIO, PRIORITY_SURVEILLANCE = "default", "high", "urgent"
SURVEILLANCE = re.compile(r"\b(ASM|GSM|ESM)\b")
BROKER_WORDS = {"kotak": "Kotak", "rupeezy": "Rupeezy"}


def is_held(alert: dict, held: dict) -> bool:
    """About a stock you hold; one about a single broker (a Rupeezy leverage cut) only if held at that broker."""
    at = held.get(alert["symbol"])
    if not at:
        return False
    about = [b for b, w in BROKER_WORDS.items() if re.search(rf"\b{w}\b", alert["text"], re.I)]
    return not about or any(b in at for b in about)


def surveillance_up(alert: dict) -> bool:
    """Entered ASM/GSM/ESM or moved up a stage (not an exit or a step down, which are "good")."""
    return bool(SURVEILLANCE.search(alert["text"])) and alert["level"] in ("alert", "watch")
ICON = {"alert": "🔴", "watch": "🟠", "info": "🔵", "good": "🟢"}
ORDER = {"alert": 0, "watch": 1, "good": 2, "info": 3}
MAX_LINES = 40
NEWS_EACH = 4  # stocks with their own news message per run
NEWS_PUSHED = ROOT / "data" / "news_pushed.json"  # HMAC tags of headlines already pushed (no titles, no stocks)
TONE = {"up": "🟢", "down": "🔴"}


def news_line(n: dict) -> str:
    """📰 [Results] 🔴 Title (Source): the story's type and tone first, so the phone shows what it is at a glance."""
    kind = f"[{n['kind']}] " if n.get("kind") else ""
    return f"📰 {kind}{TONE.get(n.get('tone'), '')}{' ' if n.get('tone') in TONE else ''}{n['t']}" + (f" ({n['src']})" if n.get("src") else "")


def _news_tag(news_id: str) -> str:
    import hashlib
    import hmac
    key = os.environ.get("POSITIONS_PASSPHRASE", "").strip() or "-"
    return hmac.new(key.encode(), f"news|{news_id}".encode(), hashlib.sha256).hexdigest()[:16]


def news_pushed() -> set[str]:
    """Ids of headlines pushed in the last two days, read back from their tags."""
    tags = set((json.loads(NEWS_PUSHED.read_text()) if NEWS_PUSHED.exists() else {}).get("tags") or [])
    class _In:
        def __contains__(self, news_id: str) -> bool:
            return _news_tag(news_id) in tags
    return _In()  # type: ignore[return-value]


def mark_news_pushed(ids: list[str], now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    d = json.loads(NEWS_PUSHED.read_text()) if NEWS_PUSHED.exists() else {}
    day = now.date().isoformat()
    days = {k: v for k, v in (d.get("days") or {}).items() if k >= (now.date() - timedelta(days=2)).isoformat()}
    days[day] = sorted(set(days.get(day, [])) | {_news_tag(i) for i in ids})
    NEWS_PUSHED.write_text(json.dumps({"days": days, "tags": sorted({t for v in days.values() for t in v})}) + "\n")


# Site wording explains itself ("…: you need more margin"); a notification only needs the change.
TRIM = (": you need more margin", ": you need less margin", ": a broker leverage cut may follow",
        ". Convert or close an existing position.", ": selling may not fill", ": read the filing")


def is_deal(alert: dict) -> bool:
    return alert["text"].startswith(("Bulk deal:", "Block deal:"))


def short(text: str) -> str:
    for t in TRIM:
        text = text.replace(t, "")
    return text


def line(a: dict) -> str:
    return f"{ICON.get(a['level'], '•')} {a['symbol']}: {short(a['text'])}"


def compose(alerts: list[dict], site: str | None = None, what: str = "watchlist change") -> tuple[str, str]:
    """(title, body): most serious first, one short line per change."""
    alerts = sorted(alerts, key=lambda a: (ORDER.get(a["level"], 9), a["symbol"]))
    lines = [line(a) for a in alerts[:MAX_LINES]]
    if len(alerts) > MAX_LINES:
        lines.append(f"+{len(alerts) - MAX_LINES} more")
    serious = sum(a["level"] == "alert" for a in alerts)
    n = len(alerts)
    title = f"{n} {what}{'s' if n != 1 else ''}" + (f", {serious} serious" if serious else "")
    return title, "\n".join(lines)


def send_telegram(token: str, chat: str, title: str, body: str, site: str | None = None) -> None:
    text = f"{title}\n{body}" + (f"\n{site}" if site else "")
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=20,
                      json={"chat_id": chat, "text": text[:4000],
                            "disable_web_page_preview": True})
    r.raise_for_status()


def send_ntfy(topic: str, title: str, body: str, site: str | None, priority: str) -> None:
    tags = {PRIORITY_SURVEILLANCE: "rotating_light", PRIORITY_PORTFOLIO: "chart_with_downwards_trend"}.get(priority, "bell")
    headers = {"Title": title.encode("utf-8"), "Tags": tags, "Priority": priority}
    if site:
        headers["Click"] = site
    r = requests.post(f"https://ntfy.sh/{topic}", data=fit(body).encode("utf-8"), headers=headers, timeout=20)
    r.raise_for_status()


NTFY_MAX = 3900  # ntfy turns a longer body into a file attachment


def fit(body: str, limit: int = NTFY_MAX) -> str:
    """The body cut at a line under `limit` bytes, with "+N more" for the lines left out."""
    if len(body.encode("utf-8")) <= limit:
        return body
    lines, out = body.split("\n"), []
    for i, ln in enumerate(lines):
        if len("\n".join(out + [ln, f"+{len(lines)} more"]).encode("utf-8")) > limit:
            return "\n".join(out + [f"+{len(lines) - i} more on the site"])
        out.append(ln)
    return "\n".join(out)


def _retry(fn, *args) -> None:
    """Three tries, 2 s then 6 s apart: one 5xx or timeout mustn't lose a top-up warning."""
    for attempt in range(3):
        try:
            return fn(*args)
        except Exception:  # noqa: BLE001
            if attempt == 2:
                raise
            time.sleep(2 + attempt * 4)


def messages(site: str | None = None) -> list[tuple]:
    """(title, body, priority[, link]) for each message this run sends: Rupeezy sign-in, top-up warnings, changes
    to your holdings, other watchlist changes, summary. A link replaces the site link (the sign-in opens Rupeezy)."""
    out: list[tuple] = []
    if SIGNIN.exists():
        out.append(("Sign in to Rupeezy for today", "Tap to sign in; its sync then starts. Kotak syncs on its own.",
                    PRIORITY_PORTFOLIO, f"{site}#rupeezy-login" if site else None))
    private = json.loads(PRIVATE.read_text()) if PRIVATE.exists() else []
    if private:
        private = sorted(private, key=lambda a: ORDER.get(a["level"], 9))
        top = private[0]
        title = (f"Top-up needed: {top['symbol']} {top['text']}" if top["level"] == "alert"
                 else f"Margin low: {top['symbol']}")
        rest = private[1:] if top["level"] == "alert" else private
        out.append((title, "\n".join(line(a) for a in rest) or "Add funds or reduce positions", PRIORITY_PORTFOLIO))
    stuck = json.loads(HEALTH.read_text()) if HEALTH.exists() else []
    if stuck:
        def ago(s):
            t = datetime.fromisoformat(s["since"].replace("Z", "+00:00")) if s.get("since") else None
            return f"since {t.astimezone(timezone(timedelta(hours=5, minutes=30))):%-d %b, %-I:%M %p}" if t else "never fetched"
        names = ", ".join(s["name"] for s in stuck)
        out.append((f"Not updating: {names}", "\n".join(f"{s['name']}: {ago(s)}" + (f". {s['error']}" if s.get("error") else "")
                                                         for s in stuck) + "\nThe site shows the last good data meanwhile.", PRIORITY_PORTFOLIO))
    alerts = json.loads(NEW.read_text()) if NEW.exists() else []
    held = json.loads(HELD.read_text()) if HELD.exists() else {}
    # Bulk and block deals on any watchlist stock: their own message (only real deals reach here, see
    # merge.deal_noise), high priority when one is on a stock you hold.
    deals = [a for a in alerts if is_deal(a)]
    alerts = [a for a in alerts if not is_deal(a)]
    if deals:
        deals.sort(key=lambda a: (a["symbol"] not in held, a["symbol"]))
        body = [f"{'💼 ' if a['symbol'] in held else ''}{a['symbol']}: {a['text'].split(': ', 1)[-1]}" for a in deals[:MAX_LINES]]
        if len(deals) > MAX_LINES:
            body.append(f"+{len(deals) - MAX_LINES} more")
        out.append((f"Bulk/block deals: {len(deals)} on your watchlist" if len(deals) > 1 else f"{deals[0]['text'].split(':')[0]} in {deals[0]['symbol']}",
                    "\n".join(body), PRIORITY_PORTFOLIO if any(a["symbol"] in held for a in deals) else PRIORITY_NORMAL))
    mine = [a for a in alerts if is_held(a, held)]
    others = [a for a in alerts if a not in mine]
    # A held stock into ASM/GSM/ESM: its own message, at the top priority, so it isn't lost in a list.
    surv = [a for a in mine if surveillance_up(a)]
    for a in surv:
        out.append((f"{a['symbol']} (you hold it): {short(a['text'])}", f"{a.get('name') or a['symbol']}. Check your position.",
                    PRIORITY_SURVEILLANCE))
    rest = [a for a in mine if a not in surv]
    if rest:
        title, body = compose(rest, what="change")
        out.append((title.replace("change", "change to your holdings", 1) if len(rest) == 1 else title.replace("changes", "changes to your holdings", 1), body, PRIORITY_PORTFOLIO))
    if others:
        title, body = compose(others)
        out.append((title, body, PRIORITY_NORMAL))
    # News: only on stocks you hold (the rest is on the site). One message per stock, newest first, and tapping it
    # opens that stock's News tab on the site (#news=SYM) with every headline and its Read link; past
    # NEWS_EACH stocks, one more message for the rest, opening the alerts on News.
    # Roundups ("stocks to watch: A, B, C ...") stay on the site; headlines already pushed by the 5-minute check
    # (scripts/fastcheck.py) aren't sent again.
    pushed = news_pushed()
    news = [n for n in (json.loads(NEWS.read_text()) if NEWS.exists() else [])
            if n["symbol"] in held and not n.get("roundup") and not (n.get("id") and n["id"] in pushed)]
    if news:
        PENDING_NEWS.extend(n["id"] for n in news if n.get("id"))
        news.sort(key=lambda n: n["at"], reverse=True)
        line = news_line  # noqa: E731
        syms = list(dict.fromkeys(n["symbol"] for n in news))
        for sym in syms[:NEWS_EACH]:
            its = [n for n in news if n["symbol"] == sym]
            out.append((f"News on {sym}" + (f" ({len(its)})" if len(its) > 1 else ""), "\n".join(line(n) for n in its[:MAX_LINES]),
                        PRIORITY_PORTFOLIO, f"{site}#news={quote(sym)}" if site else (its[0].get("url") or None)))
        rest = [n for n in news if n["symbol"] in syms[NEWS_EACH:]]
        if rest:
            out.append((f"News on {len(syms) - NEWS_EACH} more of your stocks",
                        "\n".join(f"📰 {n['symbol']}: {n['t']}" for n in rest[:MAX_LINES]), PRIORITY_PORTFOLIO,
                        f"{site}#news" if site else None))
    if RISK.exists():
        r = json.loads(RISK.read_text())
        out.append((r["title"], "\n".join(r["lines"]), PRIORITY_PORTFOLIO if r.get("urgent") else PRIORITY_NORMAL))
    if SUMMARY.exists():
        s = json.loads(SUMMARY.read_text())
        out.append((s["title"], "\n".join(s["lines"]), PRIORITY_NORMAL))
    return out


EVENTS = ROOT / "public" / "data" / "events.json"
PINS = ROOT / "data" / "pins.json"
REMINDED = ROOT / "data" / "reminders_seen.json"  # the day the reminder was last sent (a date only, no stocks)
REMIND_FROM_HOUR = 7
WHEN = {"meeting": "board meeting", "action": "ex-date"}


def _next_trading(d):
    from scrapers.holidays import next_trading
    return next_trading(d)


def reminders(now: datetime, site: str | None = None) -> list[tuple]:
    """Once a day (the first run from 7 AM IST): board meetings (results, fund raising, dividends) and ex-dates
    (dividend, bonus, split, buyback) today and on the next trading day, for the watchlist and your holdings.
    Your holdings get their own message at the portfolio priority; the rest of the watchlist one at normal.
    Newly announced events are already sent the run they appear (the watchlist changes)."""
    ist = now.astimezone(timezone(timedelta(hours=5, minutes=30)))
    day = ist.date()
    seen = json.loads(REMINDED.read_text()) if REMINDED.exists() else {}
    if ist.hour < REMIND_FROM_HOUR or seen.get("date") == day.isoformat() or not EVENTS.exists():
        return []
    try:
        nxt = _next_trading(day)
    except ValueError:
        print("[notify] NSE CM next session unverified; leaving reminders pending")
        return []
    REMINDED.write_text(json.dumps({"date": day.isoformat()}) + "\n")
    held = json.loads(HELD.read_text()) if HELD.exists() else {}
    pins = set((json.loads(PINS.read_text()) if PINS.exists() else {}).get("pins") or []) | set(held)
    events = (json.loads(EVENTS.read_text()).get("events") or {})
    rows = []
    for sym in sorted(pins):
        for e in events.get(sym) or []:
            if e.get("kind") in WHEN and e.get("date") in (day.isoformat(), nxt.isoformat()):
                when = "Today" if e["date"] == day.isoformat() else ("Tomorrow" if nxt == day + timedelta(days=1) else nxt.strftime("%a %-d %b"))
                detail = (e.get("detail") or "") if e["kind"] == "action" else ""
                what = detail if detail and len(detail) <= 60 and not detail.lower().startswith(sym.lower()) else e["title"]
                rows.append((e["date"], sym, f"📅 {when} · {sym}: {what} ({WHEN[e['kind']]})"))
    out = []
    for mine in (True, False):
        part = sorted({r for r in rows if (r[1] in held) == mine})
        if not part:
            continue
        syms = list(dict.fromkeys(r[1] for r in part))
        link = (f"{site}#open={quote(syms[0])}" if len(syms) == 1 else site) if site else None
        title = (f"Coming up for your holdings: {', '.join(syms[:4])}" if mine
                 else f"Coming up on your watchlist: {len(part)} event{'s' if len(part) != 1 else ''}")
        out.append((title, "\n".join(r[2] for r in part[:MAX_LINES]), PRIORITY_PORTFOLIO if mine else PRIORITY_NORMAL, link))
    return out


RISK = ROOT / "data" / "risk_check.json"  # scripts/portfolio.py, once a day just after 09:00 IST
MOVERS = ROOT / "public" / "data" / "movers.json"  # scrapers/movers.py, hourly in market hours
NEWS_ALL = ROOT / "public" / "data" / "news.json"
MOVERS_SEEN = ROOT / "data" / "movers_seen.json"  # the list last sent, so each hour's goes once


def movers(site: str | None = None) -> list[tuple]:
    """The hour's top Nifty 50 and Nifty 500 gainers and losers, each with its newest headline of the last day."""
    try:
        m = json.loads(MOVERS.read_text())
    except (OSError, ValueError):
        return []
    sent = json.loads(MOVERS_SEEN.read_text()).get("at") if MOVERS_SEEN.exists() else None
    if not m.get("at") or m["at"] == sent:
        return []
    MOVERS_SEEN.write_text(json.dumps({"at": m["at"]}) + "\n")
    try:
        news = json.loads(NEWS_ALL.read_text()).get("stocks") or {}
    except (OSError, ValueError):
        news = {}
    held = json.loads(HELD.read_text()) if HELD.exists() else {}
    since = (datetime.fromisoformat(m["at"].replace("Z", "+00:00")) - timedelta(hours=24)).isoformat().replace("+00:00", "Z")
    lines, listed = [], set()
    for ix, sides in (m.get("indices") or {}).items():
        for side, arrow in (("gainers", "▲"), ("losers", "▼")):
            rows = [r for r in sides.get(side, []) if r["sym"] not in listed]
            if not rows:
                continue
            lines.append(f"{ix} {side}:")
            for r in rows:
                listed.add(r["sym"])
                top = next((n for n in sorted(news.get(r["sym"], []), key=lambda n: n["at"], reverse=True) if n["at"] >= since), None)
                why = f"📰 {top['t']} ({top['src']})" if top else "no news found"
                lines.append(f"{arrow} {r['sym']}{' 💼' if r['sym'] in held else ''} {r['chg']:+.1f}%: {why}")
    if not lines:
        return []
    at = datetime.fromisoformat(m["at"].replace("Z", "+00:00")).astimezone(timezone(timedelta(hours=5, minutes=30)))
    return [(f"Top Nifty movers, {at:%-I:%M %p}", "\n".join(lines),
             PRIORITY_PORTFOLIO if listed & set(held) else PRIORITY_NORMAL, f"{site}#movers" if site else None)]


def main() -> int:
    site = os.environ.get("SITE_URL") or None
    msgs = messages(site) + movers(site) + reminders(datetime.now(timezone.utc), site)
    if not msgs:
        print("[notify] nothing to send")
        return 0
    rc = deliver(msgs, site)
    if rc == 0 and PENDING_NEWS:
        mark_news_pushed(PENDING_NEWS)
    return rc


PENDING_NEWS: list[str] = []  # headline ids in this run's messages, recorded once they're sent


def deliver(msgs: list[tuple], site: str | None) -> int:
    """Sends (title, body, priority[, link]) messages to every configured channel."""
    sent, failed = [], []
    token, chat, topic = (os.environ.get(k, "").strip() for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "NTFY_TOPIC"))
    for title, body, priority, *link in msgs:
        url = (link[0] if link else None) or site
        if token and chat:
            try:
                _retry(send_telegram, token, chat, title, body, url)
                sent.append("Telegram")
            except Exception as e:  # noqa: BLE001
                failed.append(f"Telegram: {e}")
        if topic:
            try:
                _retry(send_ntfy, topic, title, body, url, priority)
                sent.append("ntfy")
            except Exception as e:  # noqa: BLE001
                failed.append(f"ntfy: {e}")
    print(f"[notify] {len(msgs)} messages; sent via {', '.join(sorted(set(sent))) or 'nothing (no channel configured)'}")
    for f in failed:
        print(f"[notify] failed: {f}")
    return 1 if failed and not sent else 0

if __name__ == "__main__":
    sys.exit(main())
