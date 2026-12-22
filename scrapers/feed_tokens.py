"""NSE scrip numbers for the site's live prices (Kotak's websocket subscribes as "nse_cm|<number>").

The numbers are NSE's own instrument tokens; Rupeezy publishes them for every listed stock in its public
instrument list. Written to public/data/feed_tokens.json as {"at": time, "t": {symbol: number}}, refreshed
once a day (by the time inside the file: a checkout resets file times)."""
import csv
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "public" / "data" / "feed_tokens.json"
MASTER = "https://instruments.rupeezy.in/master.csv"
SERIES = ("EQ", "BE", "BZ", "SM", "ST")  # cash-market series; EQ wins when a symbol has more than one
MAX_AGE = 20 * 3600


def parse(text: str) -> dict:
    best: dict[str, tuple[int, int]] = {}
    for r in csv.DictReader(io.StringIO(text)):
        if r.get("exchange") != "NSE_EQ" or r.get("series") not in SERIES:
            continue
        try:
            token = int(r["token"])
        except (KeyError, ValueError):
            continue
        sym, rank = r["symbol"].strip().upper(), SERIES.index(r["series"])
        if sym and (sym not in best or rank < best[sym][1]):
            best[sym] = (token, rank)
    return {s: t for s, (t, _) in sorted(best.items())}


def main(force: bool = False) -> int:
    now = datetime.now(timezone.utc)
    try:
        last = datetime.fromisoformat(json.loads(OUT.read_text())["at"].replace("Z", "+00:00"))
    except (OSError, ValueError, KeyError, TypeError):
        last = None
    if not force and last and (now - last).total_seconds() < MAX_AGE:
        print("[feed_tokens] fresh enough: skipped")
        return 0
    try:
        r = requests.get(MASTER, timeout=120)
        r.raise_for_status()
        tokens = parse(r.text)
    except (requests.RequestException, ValueError) as e:
        print(f"[feed_tokens] failed: {type(e).__name__}; keeping the last list")
        return 0
    if len(tokens) < 1000:  # a cut-off download: keep the last good list
        print(f"[feed_tokens] only {len(tokens)} stocks: keeping the last list")
        return 0
    at = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    OUT.write_text(json.dumps({"at": at, "t": tokens}, separators=(",", ":")) + "\n")
    print(f"[feed_tokens] {len(tokens)} stocks")
    return 0


if __name__ == "__main__":
    sys.exit(main("--force" in sys.argv))
