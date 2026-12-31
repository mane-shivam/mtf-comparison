"""Change alerts for pinned stocks.

Each refresh takes a small snapshot of every pinned stock (multiplier per broker, ASM/GSM/ESM flags,
F&O ban, price band and series, known events) and compares it with the snapshot from the previous
refresh. Differences become alerts. A stock seen for the first time (just pinned) only sets its
baseline, so pinning never floods the feed.

State: data/alerts_state.json. Output: public/data/alerts.json (last 30 days) and
data/alerts_new.json (this run's alerts, for scripts/notify.py).
"""

from __future__ import annotations

from datetime import datetime, timedelta

BROKER_LABEL = {"kotak": "Kotak Neo", "rupeezy": "Rupeezy"}
KEEP_DAYS = 30
KEEP_MAX = 600
STAGES = ["0", "I", "II", "III", "IV", "V", "VI"]


def _r1(x: float) -> float:
    return round(x + 1e-9, 1)


def surv_label(f: dict) -> str:
    if f["list"] == "ASM":
        return f"{'ST' if f.get('term') == 'short' else 'LT'}-ASM {f['stage']}"
    return f"{f['list']} {f['stage']}"


VOL_X, DELIV_X, DELIV_MIN = 2.0, 1.25, 35.0


def high_volume_delivery(dv: dict) -> bool:
    """One session (NSE's bhavcopy) with volume at least 2x its 20-session average and delivery % at least 1.25x
    its own average and 35% or more: shares bought to keep, not traded within the day."""
    q, qa, d, da = dv.get("q"), dv.get("qAvg"), dv.get("d"), dv.get("avg")
    return bool(q and qa and d is not None and da and q >= VOL_X * qa and d >= max(DELIV_MIN, DELIV_X * da))


def day_flags(price: dict | None, band: dict | None, deliv: dict | None) -> dict:
    """Price, volume and delivery conditions for the latest session, with the numbers for the message."""
    if not price:
        return {"date": None, "flags": {}}
    f: dict[str, str] = {}
    p, prev, chg = price.get("p"), price.get("prev"), price.get("chg")
    if chg is not None and chg <= -5:
        f["down5"] = f"Down {abs(chg):.1f}% today at ₹{p:,.2f}"
    if chg is not None and chg >= 5:
        f["up5"] = f"Up {chg:.1f}% today at ₹{p:,.2f}"
    if p and price.get("lo52") and p <= price["lo52"] * 1.005:
        f["low52"] = f"At a 52-week low (₹{p:,.2f})"
    if p and price.get("hi52") and p >= price["hi52"] * 0.995:
        f["high52"] = f"At a 52-week high (₹{p:,.2f})"
    b = (band or {}).get("band")
    if p and prev and b:
        if p <= prev * (1 - b / 100) * 1.01:
            f["lowCircuit"] = f"At or near the lower circuit ({b}% band): selling may not fill"
        elif p >= prev * (1 + b / 100) * 0.99:
            f["upperCircuit"] = f"At or near the upper circuit ({b}% band)"
    if price.get("vol") and price.get("avgVol") and price["vol"] >= 3 * price["avgVol"]:
        f["vol3"] = f"Volume {price['vol'] / price['avgVol']:.1f}× the 20-day average"
    if deliv and high_volume_delivery(deliv):
        f[f"volDeliv|{deliv.get('date')}"] = (f"High volume with high delivery: {deliv['q'] / deliv['qAvg']:.1f}× usual volume, "
                                             f"{deliv['d']:.0f}% delivered (usually {deliv['avg']:.0f}%)")
    elif deliv and deliv.get("d") is not None and deliv.get("avg") and deliv["d"] >= max(50, deliv["avg"] * 1.5):
        f[f"deliv|{deliv.get('date')}"] = f"Delivery {deliv['d']:.0f}% vs {deliv['avg']:.0f}% average"
    return {"date": price.get("date"), "flags": f}


def snapshot(sym: str, row: dict | None, brokers: list[str], surv: list[dict], ban: bool,
             band: dict | None, events: list[dict], market: dict | None = None) -> dict:
    lev = {}
    for b in brokers:
        c = (row or {}).get(b)
        lev[b] = _r1(c["lev"]) if c and c["lev"] > 1 else None
    m = market or {}
    var = ((m.get("var") or {}).get("rows") or {}).get(sym) or {}
    oi = ((m.get("mwpl") or {}).get("rows") or {}).get(sym) or {}
    pct = oi.get("pct")
    pledge = (m.get("pledge") or {}).get(sym) or {}
    kotak = (row or {}).get("kotak") or {}
    return {
        "var": round(var["m"]) if var.get("m") is not None else None,
        "mwpl": None if pct is None else 90 if pct >= 90 else 80 if pct >= 80 else 0,
        "mwplPct": pct,
        "maxExp": kotak.get("maxExposureCr"),
        "pledge": round(pledge["pct"], 1) if pledge.get("pct") is not None else None,
        # Real deals only: round trips and trading desks (merge.deal_noise) never make an alert.
        "deals": {f"{d['date']}|{d['kind']}|{d['client']}|{d['side']}|{d['qty']}": d
                  for d in (m.get("deals") or {}).get(sym, []) if not d.get("noise")},
        "day": day_flags((m.get("prices") or {}).get(sym), band, (m.get("deliv") or {}).get(sym)),
        "name": (row or {}).get("name") or sym,
        "lev": lev,
        "surv": sorted(surv_label(f) for f in surv),
        "ban": ban,
        "band": (band or {}).get("band"),
        "series": (band or {}).get("series"),
        # Events the stock has right now, keyed so a newly announced one stands out.
        "events": {f"{e['kind']}|{e['date']}|{e['title']}": {"date": e["date"], "title": e["title"], "kind": e["kind"],
                                                            "level": e.get("level"), "link": e.get("link")}
                   for e in events if e["kind"] in ("meeting", "action", "news", "result")},
    }


def _date(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%-d %b")


def _stage(s: str) -> int:
    return STAGES.index(s) if s in STAGES else 0


def today_ist() -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date().isoformat()


LEV_MIN_PP = 2.0  # margin-% points a leverage change must move to be told


def diff(sym: str, prev: dict, cur: dict, live_brokers: set[str] | None = None) -> list[dict]:
    """Alerts for one stock. level: alert (bad), watch (worth a look), info (neutral), good."""
    out: list[dict] = []

    def add(level: str, text: str, link: str | None = None):
        out.append({"symbol": sym, "name": cur["name"], "level": level, "text": text, "link": link})

    # Leverage: brokers' lists wobble by 0.1× and flip back within the day (NEOGEN 2.6×/2.7× five times on 21 Dec).
    # A change counts when the margin needed moves LEV_MIN_PP points from the last level told (small steps add
    # up), and each direction is told once a day per broker. Dropped or newly funded always counts.
    # Each direction once a day per broker, unless it goes further (a second real cut is told; flipping back to
    # a level already told isn't). Day = IST calendar date, so a cut published before the open counts as today.
    day_key = today_ist()
    ref_prev = prev.get("levRef") or {}
    told = (prev.get("levTold") or {}) if (prev.get("levTold") or {}).get("date") == day_key else {}
    told = {"date": day_key, **{k: dict(v) for k, v in told.items() if k != "date" and isinstance(v, dict)}}
    ref_cur: dict = {}
    for b, label in BROKER_LABEL.items():
        p, c = prev.get("lev", {}).get(b), cur["lev"].get(b)
        ref = ref_prev.get(b) or p
        if live_brokers is not None and b not in live_brokers:
            if ref:
                ref_cur[b] = ref
            continue  # no data from this broker this run: don't read it as "dropped"
        if p and not c:
            add("alert", f"Dropped from {label} MTF (was {p}×). Convert or close an existing position.")
        elif c and not p:
            add("good", f"Now funded by {label} at {c}×")
            ref = c
        elif ref and c and abs(100 / c - 100 / ref) >= LEV_MIN_PP - 1e-9:
            way = "cut" if c < ref else "up"
            last = told.get(b, {}).get(way)
            further = last is None or (100 / c - 100 / last >= LEV_MIN_PP - 1e-9 if way == "cut"
                                       else 100 / last - 100 / c >= LEV_MIN_PP - 1e-9)
            if further:
                told.setdefault(b, {})[way] = c
                if way == "cut":
                    add("watch", f"{label} leverage cut {ref}× → {c}×: you need more margin")
                else:
                    add("good", f"{label} leverage up {ref}× → {c}×: you need less margin")
            ref = c
        if c:
            ref_cur[b] = ref or c
    cur["levRef"], cur["levTold"] = ref_cur, told

    before, after = set(prev.get("surv", [])), set(cur["surv"])
    # Pair a stage change on the same list (LT-ASM I -> LT-ASM II) into one alert.
    kind = lambda lbl: lbl.rsplit(" ", 1)[0]  # noqa: E731
    gone, new = sorted(before - after), sorted(after - before)
    for g in list(gone):
        match = next((n for n in new if kind(n) == kind(g)), None)
        if match:
            gone.remove(g)
            new.remove(match)
            worse = _stage(match.rsplit(" ", 1)[1]) > _stage(g.rsplit(" ", 1)[1])
            add("alert" if worse else "good", f"{kind(g)} stage {g.rsplit(' ', 1)[1]} → {match.rsplit(' ', 1)[1]}")
    for n in new:
        add("alert" if n.rsplit(" ", 1)[1] not in ("I", "0") else "watch", f"Entered {n}")
    for g in gone:
        add("good", f"Exited {g}")

    if cur["ban"] and not prev.get("ban"):
        add("alert", "Entered the F&O ban", "https://nsearchives.nseindia.com/content/fo/fo_secban.csv")
    elif prev.get("ban") and not cur["ban"]:
        add("good", "Out of the F&O ban")

    pb, cb = prev.get("band"), cur["band"]
    if pb != cb and (pb or cb):
        tighter = (cb or 100) < (pb or 100)
        add("watch" if tighter else "good", f"Price band {pb or 'none'}{'%' if pb else ''} → {cb or 'none'}{'%' if cb else ''}")
    ps, cs = prev.get("series"), cur["series"]
    if ps != cs:
        if cs in ("BE", "BZ") and ps not in ("BE", "BZ"):
            add("watch", f"Moved to trade-to-trade ({cs})")
        elif ps in ("BE", "BZ") and cs not in ("BE", "BZ"):
            add("good", "Moved out of trade-to-trade")

    for k, e in cur["events"].items():
        if k in prev.get("events", {}):
            continue
        # A same-source correction of a prior category-only licence title is not a new event.
        if (e.get("kind") == "news" and e.get("level") == "watch"
                and e.get("title") in ("Licence/approval disclosure — verify", "Environmental clearance disclosure — verify")
                and e.get("link") and any(
                    old.get("kind") == "news" and old.get("date") == e.get("date")
                    and old.get("title") == "Licence suspended" and old.get("link") == e.get("link")
                    for old in prev.get("events", {}).values())):
            continue
        when = _date(e["date"])
        if e["kind"] == "result":
            add("info", f"Results out ({when}): read the filing", e["link"])
        elif e["kind"] == "meeting":
            add("info", f"{e['title']} on {when} (board meeting announced)", e["link"])
        elif e["kind"] == "action":
            add("info", f"{e['title']}: ex-date {when}", e["link"])
        else:
            add("alert" if e.get("level") == "alert" else "watch", f"{e['title']} ({when})", e["link"])

    # Exchange margin: brokers set MTF leverage from it, so a rise is an early warning.
    pv, cv = prev.get("var"), cur.get("var")
    if pv is not None and cv is not None:
        if cv - pv >= 5:
            add("alert" if cv >= 50 > pv else "watch", f"Exchange margin {pv}% → {cv}%: a broker leverage cut may follow")
        elif pv - cv >= 5:
            add("good", f"Exchange margin {pv}% → {cv}%")

    pm, cm = prev.get("mwpl"), cur.get("mwpl")
    if pm is not None and cm is not None and cm != pm:
        if cm > pm:
            add("alert" if cm >= 90 else "watch", f"F&O open interest at {cur['mwplPct']:.0f}% of the limit (ban at 95%)")
        elif pm >= 80 > cm:
            add("good", f"F&O open interest back to {cur['mwplPct']:.0f}% of the limit")

    pe, ce = prev.get("maxExp"), cur.get("maxExp")
    if pe is not None and ce is not None and pe != ce:
        add("watch" if ce < pe else "info", f"Kotak Neo max MTF exposure ₹{pe:g} Cr → ₹{ce:g} Cr")

    pp, cp = prev.get("pledge"), cur.get("pledge")
    if pp is not None and cp is not None:
        if pp == 0 and cp > 0:
            add("alert", f"Promoters pledged {cp:g}% of their shares")
        elif cp - pp >= 1:
            add("watch", f"Promoter pledge {pp:g}% → {cp:g}%")
        elif pp - cp >= 1:
            add("good", f"Promoter pledge {pp:g}% → {cp:g}%")

    for k, d in cur.get("deals", {}).items():
        if k in prev.get("deals", {}):
            continue
        qty = f"{d['qty']:,.0f}" if d.get("qty") else "?"
        price = f" at ₹{d['price']:,.2f}" if d.get("price") else ""
        value = f" (₹{d['qty'] * d['price'] / 1e7:,.1f} Cr)" if d.get("qty") and d.get("price") else ""
        what = "sold" if d.get("side") == "SELL" else "bought"
        add("watch" if d.get("side") == "SELL" else "info", f"{d['kind'].title()} deal: {d['client']} {what} {qty} shares{price}{value}")

    pd, cd = prev.get("day") or {}, cur.get("day") or {}
    # Once per session: every flag already sent today is remembered ("sent"), not just the last run's. A source
    # can miss a field for one run (Yahoo's volume), and the flag's return isn't news (SMT, 22 Dec: three times).
    if cd.get("date") is None and pd.get("date"):
        cd["date"] = pd["date"]
    same = pd.get("date") == cd.get("date")
    seen = (set(pd.get("sent") or ()) | set(pd.get("flags") or {})) if same else set()
    if "day" in cur:
        cd["sent"] = sorted(seen | set(cd.get("flags") or {}))
    levels = {"down5": "watch", "low52": "watch", "lowCircuit": "alert"}
    for k, text in (cd.get("flags") or {}).items():
        if k not in seen and not (k.startswith(("deliv|", "volDeliv|")) and k in (pd.get("flags") or {})):
            add("watch" if k.startswith("volDeliv|") else levels.get(k, "info" if k != "high52" else "good"), text)
    return out


def run(pins: list[str], rows: dict, brokers: list[str], surveillance: dict, events: dict, market: dict,
        prev_state: dict, prev_log: list, now_iso: str, live_brokers: set[str] | None = None) -> tuple[dict, list, list]:
    """Return (new state, full alert log, alerts from this run)."""
    ban = set((events.get("ban") or {}).get("symbols") or [])
    state, fresh = {}, []
    for sym in pins:
        cur = snapshot(sym, rows.get(sym), brokers, surveillance.get(sym, []), sym in ban,
                       (events.get("bands") or {}).get(sym), (events.get("events") or {}).get(sym, []), market)
        state[sym] = cur
        # A snapshot saved before a field existed is only a baseline, so new kinds of alert don't
        # fire for everything that was already true when they were introduced.
        if sym in prev_state and "day" in prev_state[sym]:
            fresh += [{**a, "at": now_iso} for a in diff(sym, prev_state[sym], cur, live_brokers)]
    cutoff = (datetime.fromisoformat(now_iso.replace("Z", "+00:00")) - timedelta(days=KEEP_DAYS)).isoformat()
    log = [a for a in prev_log if a["at"].replace("Z", "+00:00") >= cutoff] + fresh
    return state, log[-KEEP_MAX:], fresh
