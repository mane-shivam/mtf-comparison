"""Start the data refresh on time.

GitHub runs scheduled workflows late or not at all when it is busy, which for a small repo can mean
hours without a refresh. This script runs in .github/workflows/keeper.yml: it waits for each refresh
slot and starts refresh.yml through the API (workflow_dispatch, which the built-in token is allowed
to trigger). Before GitHub's 6-hour job limit it starts a fresh keeper run and exits, so the chain
continues. A slot that already had a refresh in the last 25 minutes (the site's Refresh button, or a
scheduled run that did fire) is skipped.

Env: GITHUB_TOKEN, GITHUB_REPOSITORY, GITHUB_REF_NAME. DRY_RUN=1 prints instead of calling GitHub.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

# Refresh slots in UTC (hour, minute): every 15 minutes 07:00-22:00 IST, none overnight (Kotak's funds API
# is down for maintenance and the Rupeezy session has ended by then). The :30 slot (the hour in IST) is a
# full refresh; the others are light (accounts, prices, surveillance, alerts).
SLOTS = [(h, m) for h in range(1, 17) for m in (0, 15, 30, 45) if (1, 30) <= (h, m) <= (16, 30)]
# The 5-minute margin and breaking-news check (fastcheck.yml), market hours 09:20-15:25 IST, in the minutes
# between refreshes. Started from here: GitHub's own schedule skips most 5-minute runs.
FAST_SLOTS = [(h, m) for h in range(3, 10) for m in range(5, 60, 5)
              if m % 15 and (3, 50) <= (h, m) <= (9, 55)]
FULL_MINUTE = 30
BUDGET = timedelta(hours=5, minutes=30)  # hand over before the 6-hour job limit
RECENT = timedelta(minutes=10)  # a refresh started this recently covers the slot


def next_slot(after: datetime) -> datetime:
    """The first slot strictly after `after` (UTC): a refresh slot any day, a fast-check slot on weekdays."""
    day = after.replace(second=0, microsecond=0)
    for d in range(3):
        base = (day + timedelta(days=d)).replace(hour=0, minute=0)
        fast = FAST_SLOTS if base.weekday() < 5 else []
        for h, m in sorted(SLOTS + fast):
            t = base.replace(hour=h, minute=m)
            if t > after:
                return t
    raise AssertionError("no slot within three days")


def api(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}


def recent_refresh(now: datetime) -> bool:
    runs = api("GET", "/actions/workflows/refresh.yml/runs?per_page=5").get("workflow_runs", [])
    for run in runs:
        started = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        if run["status"] in ("queued", "in_progress", "waiting", "pending") or now - started < RECENT:
            return True
    return False


def dispatch(workflow: str, inputs: dict | None = None) -> None:
    if os.environ.get("DRY_RUN"):
        print(f"[keeper] would start {workflow} {inputs or ''}")
        return
    api("POST", f"/actions/workflows/{workflow}/dispatches", {"ref": os.environ["GITHUB_REF_NAME"], **({"inputs": inputs} if inputs else {})})
    print(f"[keeper] started {workflow} {inputs or ''}")


def main() -> int:
    start = datetime.now(timezone.utc)
    while True:
        now = datetime.now(timezone.utc)
        slot = next_slot(now)
        if slot - start > BUDGET:
            # Nothing more to start in this run (overnight, the next slot is ~9 hours off): wait out the budget
            # here, then hand over. Handing over at once started a new run every few seconds all night.
            rest = (start + BUDGET - now).total_seconds()
            print(f"[keeper] next refresh {slot:%Y-%m-%d %H:%M} UTC is past this run: waiting {max(0, rest) / 60:.0f} min to hand over", flush=True)
            time.sleep(max(0, rest))
            break
        wait = (slot - now).total_seconds()
        print(f"[keeper] next refresh {slot:%Y-%m-%d %H:%M} UTC, waiting {wait / 60:.0f} min", flush=True)
        time.sleep(max(0, wait))
        now = datetime.now(timezone.utc)
        try:
            if (slot.hour, slot.minute) not in SLOTS:
                dispatch("fastcheck.yml")
            elif recent_refresh(now):
                print("[keeper] a refresh ran or is running already: skipped")
            else:
                dispatch("refresh.yml", {"full": "true" if slot.minute == FULL_MINUTE else "false"})
        except Exception as e:  # noqa: BLE001 - one failed call must not end the chain
            print(f"[keeper] could not start the refresh: {e}")
    for attempt in range(4):  # continue in a fresh run; the backup schedule restarts the chain if this fails
        try:
            dispatch("keeper.yml")
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"[keeper] could not start the next keeper run: {e}")
            time.sleep(15 * (attempt + 1))
    return 1


if __name__ == "__main__":
    sys.exit(main())
