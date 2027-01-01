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
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scrapers.holidays import calendar_day_state  # noqa: E402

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
RECENT = timedelta(minutes=10)  # legacy light-slot recent-run guard only
FULL_GRACE = timedelta(minutes=25)  # one bounded delayed full-slot attempt
FULL_API_TIMEOUT = 5
FULL_PROBE_MAX_JOBS = 3
FULL_READ_RETRY_CAP = 2
FULL_POLL = 30                     # seconds while another refresh is active
ACTIVE_RUNS = frozenset(("queued", "in_progress", "waiting", "pending", "requested"))
HOLIDAYS = Path(__file__).resolve().parent.parent / "public" / "data" / "holidays.json"
IST = timezone(timedelta(hours=5, minutes=30))
# Heartbeat: the longest gap allowed since the last finished run before you're told the checks have stopped.
FAST_GAP = timedelta(minutes=15)     # the 5-minute check, in market hours
REFRESH_GAP = timedelta(minutes=40)  # the 15-minute refresh, 07:00-22:00 IST


def holidays() -> dict:
    try:
        value=json.loads(HOLIDAYS.read_text())
        return value if isinstance(value,dict) else {}
    except (OSError, ValueError):
        return {}


def trading_day(d, now=None) -> bool:
    return calendar_day_state(d,holidays(),now=now or datetime.now(timezone.utc)) is True


def next_slot(after: datetime) -> datetime:
    """The first slot strictly after `after` (UTC): a refresh slot any day, a fast-check slot on weekdays."""
    day = after.replace(second=0, microsecond=0)
    for d in range(3):
        base = (day + timedelta(days=d)).replace(hour=0, minute=0)
        # Slots are UTC; 03:50-09:55 UTC is the same IST date.
        fast = FAST_SLOTS if trading_day(base.date(),after) else []
        for h, m in sorted(SLOTS + fast):
            t = base.replace(hour=h, minute=m)
            if t > after:
                return t
    raise AssertionError("no slot within three days")


def api(method: str, path: str, body: dict | None = None, *, timeout=30) -> dict:
    req = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}


def recent_refresh(now: datetime) -> bool:
    runs = api("GET", "/actions/workflows/refresh.yml/runs?per_page=5").get("workflow_runs", [])
    for run in runs:
        started = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        if run["status"] in ("queued", "in_progress", "waiting", "pending") or now - started < RECENT:
            return True
    return False


def _run_time(value: str) -> datetime:
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("refresh run timestamp missing timezone")
    return t.astimezone(timezone.utc)


def latest_due_full(now: datetime) -> datetime | None:
    """Recover a late keeper start within one bounded full-slot grace window."""
    slot = now.replace(minute=FULL_MINUTE, second=0, microsecond=0)
    if slot > now:
        slot -= timedelta(hours=1)
    if (slot.hour, slot.minute) in SLOTS and slot <= now < slot + FULL_GRACE:
        return slot
    return None


def full_slot_state(slot: datetime, now: datetime) -> str:
    """Scheduler attempt coalescing, not proof that any source receipt is current."""
    if (slot.hour, slot.minute) not in SLOTS or slot.minute != FULL_MINUTE or not slot <= now < slot + FULL_GRACE:
        return "EXPIRED"
    branch = os.environ.get("GITHUB_REF_NAME")
    if not branch:
        raise ValueError("keeper branch held")
    data = api("GET", "/actions/workflows/refresh.yml/runs?per_page=30", timeout=FULL_API_TIMEOUT)
    runs = data.get("workflow_runs")
    if type(runs) is not list:
        raise ValueError("refresh run inventory held")
    # Do not enqueue behind an active light/full run: the existing shared concurrency
    # group can replace pending jobs. Wait and reassess instead, never count light as full.
    if any(r["status"] in ACTIVE_RUNS for r in runs):
        return "WAIT_ACTIVE"
    checked_jobs = 0
    for run in runs:
        if run["status"] != "completed":
            raise ValueError("unrecognized refresh run state")
        if run.get("conclusion") != "success" or run.get("head_branch") != branch:
            continue
        started = _run_time(run["run_started_at"])
        if not slot <= started <= now:
            continue
        rid = run["id"]
        if type(rid) is not int or rid <= 0:
            raise ValueError("unrecognized refresh run identity")
        checked_jobs += 1
        if checked_jobs > FULL_PROBE_MAX_JOBS:
            return "HELD_FULL_INVENTORY_BOUND"
        jobs = api("GET", f"/actions/runs/{rid}/jobs?per_page=30", timeout=FULL_API_TIMEOUT).get("jobs")
        if type(jobs) is not list:
            raise ValueError("refresh job inventory held")
        matches = [job for job in jobs if job["name"] == "refresh"]
        if len(matches) != 1 or matches[0]["conclusion"] != "success":
            raise ValueError("refresh job receipt held")
        steps = matches[0]["steps"]
        by_name = {step["name"]: step["conclusion"] for step in steps}
        if len(by_name) != len(steps):
            raise ValueError("ambiguous refresh steps")
        full_steps = ("NSE master lists", "NSE trading holidays")
        conclusions = tuple(by_name[name] for name in full_steps)
        if conclusions == ("skipped", "skipped"):
            continue
        if conclusions == ("success", "success") and all(
                by_name.get(name) == "success" for name in ("Parser tests", "Merge")):
            return "FULL_ATTEMPT_COMPLETED"
        raise ValueError("unconfirmed full mode/attempt")
    return "DUE"


def full_probe(slot: datetime, now: datetime, budget_until: datetime) -> tuple[str, datetime | None]:
    """One admission poll only. Never sleep while a fast or light slot is due."""
    until = min(slot + FULL_GRACE, budget_until)
    if now >= until:
        return "EXPIRED_OR_KEEPER_HANDOVER", None
    try:
        state = full_slot_state(slot, now)
    except urllib.error.HTTPError as exc:
        # Explicit denial/rate limit must stay held. A temporary server failure
        # occurred on a GET only, so a bounded later read may be safe.
        if not 500 <= exc.code < 600:
            raise
        state = "WAIT_READ_TRANSIENT"
    except (TimeoutError, ConnectionError):
        state = "WAIT_READ_TRANSIENT"
    except urllib.error.URLError as exc:
        if not isinstance(exc.reason, (TimeoutError, ConnectionError)):
            raise
        state = "WAIT_READ_TRANSIENT"
    # API latency can cross the grace/budget boundary; recheck before dispatch.
    after = datetime.now(timezone.utc)
    if after >= until:
        return "EXPIRED_OR_KEEPER_HANDOVER", None
    return (state, min(after + timedelta(seconds=FULL_POLL), until)) if state in ("WAIT_ACTIVE", "WAIT_READ_TRANSIENT") else (state, None)


def next_event(regular: datetime, pending: datetime | None, probe_at: datetime | None) -> tuple[str, datetime]:
    """The next regular scheduled event wins ties; a pending full never blocks it."""
    if pending is not None and probe_at is not None and probe_at < regular:
        return "FULL_PROBE", probe_at
    return "REGULAR", regular


def last_finished(workflow: str) -> datetime | None:
    """When the workflow's latest successful run finished."""
    runs = api("GET", f"/actions/workflows/{workflow}/runs?per_page=10&status=success").get("workflow_runs", [])
    times = [datetime.fromisoformat(r["updated_at"].replace("Z", "+00:00")) for r in runs if r.get("updated_at")]
    return max(times) if times else None


def stalled(now: datetime) -> str | None:
    """What has stopped, in words, or None. Only while it should be running: the 5-minute check in market hours
    on trading days (from 09:35, after its first runs), the refresh 07:30-22:00 IST."""
    ist = now.astimezone(IST)
    hm = (ist.hour, ist.minute)
    if trading_day(ist.date(),now) and (9, 35) <= hm <= (15, 30):
        last = last_finished("fastcheck.yml")
        if last is None or now - last > FAST_GAP:
            return f"The 5-minute margin and news check last finished {ago(last, now)}."
    if (7, 30) <= hm <= (22, 0):
        last = last_finished("refresh.yml")
        if last is None or now - last > REFRESH_GAP:
            return f"The data refresh (broker sync, alerts) last finished {ago(last, now)}."
    return None


def ago(t: datetime | None, now: datetime) -> str:
    if t is None:
        return "not recently"
    return f"at {t.astimezone(IST):%I:%M %p} IST ({int((now - t).total_seconds() // 60)} min ago)"


def tell(title: str, body: str, urgent: bool) -> None:
    """ntfy and/or Telegram, if their secrets are set (the same channels as scripts/notify.py)."""
    site = os.environ.get("SITE_URL") or ""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(), os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if os.environ.get("DRY_RUN"):
        print(f"[keeper] would tell: {title}")
        return
    try:
        if topic:
            headers = {"Title": title.encode("utf-8"), "Priority": "urgent" if urgent else "default",
                       "Tags": "warning" if urgent else "white_check_mark", **({"Click": site} if site else {})}
            urllib.request.urlopen(urllib.request.Request(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"),
                                                          headers=headers, method="POST"), timeout=20).read()
        if token and chat:
            data = json.dumps({"chat_id": chat, "text": f"{title}\n{body}" + (f"\n{site}" if site else "")}).encode()
            urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data,
                                                          headers={"Content-Type": "application/json"}), timeout=20).read()
        print("[keeper] heartbeat message sent")
    except Exception as e:  # noqa: BLE001
        print(f"[keeper] heartbeat message failed: {type(e).__name__}")


class Heartbeat:
    """Tells you once when a check stops, and once when it's back: silence means everything ran."""

    def __init__(self) -> None:
        self.down: str | None = None

    def check(self, now: datetime) -> None:
        try:
            what = stalled(now)
        except Exception as e:  # noqa: BLE001
            print(f"[keeper] heartbeat check failed: {type(e).__name__}")
            return
        if what and not self.down:
            tell("Checks have stopped: margin warnings may not reach you",
                 f"{what} Open the site (it alarms on its own while open) and keep an eye on your broker app.", True)
        elif not what and self.down:
            tell("Checks are running again", "Margin warnings and news are reaching you again.", False)
        self.down = what


def dispatch(workflow: str, inputs: dict | None = None) -> None:
    if os.environ.get("DRY_RUN"):
        print(f"[keeper] would start {workflow} {inputs or ''}")
        return
    api("POST", f"/actions/workflows/{workflow}/dispatches", {"ref": os.environ["GITHUB_REF_NAME"], **({"inputs": inputs} if inputs else {})})
    print(f"[keeper] started {workflow} {inputs or ''}")


def main() -> int:
    start = datetime.now(timezone.utc)
    beat = Heartbeat()
    handled_full = set()  # this process never repeats an uncertain full dispatch
    pending_full = latest_due_full(start)
    probe_at = start if pending_full is not None else None
    probe_failures = 0
    regular = next_slot(start)
    budget_until = start + BUDGET
    while True:
        now = datetime.now(timezone.utc)
        kind, wake = next_event(regular, pending_full, probe_at)
        if wake >= budget_until:
            rest = (budget_until - now).total_seconds()
            print(f"[keeper] next event {wake:%Y-%m-%d %H:%M} UTC is past this run: waiting {max(0, rest) / 60:.0f} min to hand over", flush=True)
            time.sleep(max(0, rest))
            break
        wait = (wake - now).total_seconds()
        print(f"[keeper] next {kind} {wake:%Y-%m-%d %H:%M} UTC, waiting {max(0, wait) / 60:.0f} min", flush=True)
        time.sleep(max(0, wait))
        now = datetime.now(timezone.utc)
        if now >= budget_until:
            break
        # An API poll or sleep can overrun a scheduled slot. Keep its cursor,
        # service the due regular event before another full poll, and never replay
        # very old light/fast slots as a burst.
        if regular <= now:
            kind, wake = "REGULAR", regular
        try:
            if kind == "REGULAR":
                slot = regular
                regular = next_slot(slot)
                if (slot.hour, slot.minute) not in SLOTS:
                    if now - slot <= timedelta(minutes=1):
                        dispatch("fastcheck.yml")
                    else:
                        print("[keeper] stale fast slot held: no replay")
                elif slot.minute == FULL_MINUTE:
                    if slot not in handled_full and now < slot + FULL_GRACE:
                        if pending_full is None or pending_full == slot:
                            pending_full = slot
                            probe_at = now
                            probe_failures = 0
                        else:
                            print("[keeper] previous full still pending: new full held")
                    else:
                        print("[keeper] full slot already handled or expired")
                elif now - slot > timedelta(minutes=2):
                    print("[keeper] stale light slot held: no replay")
                elif pending_full is not None:
                    print("[keeper] light slot held while full is pending; no concurrent enqueue")
                elif recent_refresh(now):
                    print("[keeper] a refresh ran or is running already: skipped")
                else:
                    dispatch("refresh.yml", {"full": "false"})
            elif pending_full is not None:
                # Exactly one bounded readback poll. Do not block the schedule loop.
                state, next_probe = full_probe(pending_full, now, budget_until)
                if state == "WAIT_READ_TRANSIENT":
                    probe_failures += 1
                    if probe_failures <= FULL_READ_RETRY_CAP:
                        probe_at = next_probe
                        print("[keeper] full readback transient: bounded later read, no dispatch")
                        state = "WAIT_ACTIVE"
                    else:
                        state = "HELD_READ_RETRY_CAP"
                if state == "WAIT_ACTIVE":
                    probe_at = next_probe
                else:
                    handled_full.add(pending_full)
                    pending_full, probe_at = None, None
                    if state == "DUE":
                        dispatch("refresh.yml", {"full": "true"})
                    else:
                        print(f"[keeper] full slot {state}: no new dispatch (source receipt unverified)")
        except Exception as e:  # noqa: BLE001 - one failed call must not end the chain
            if kind == "FULL_PROBE" and pending_full is not None:
                handled_full.add(pending_full)
                pending_full, probe_at = None, None
            print(f"[keeper] could not start the refresh: {e}")
        if kind == "REGULAR":
            beat.check(datetime.now(timezone.utc))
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
