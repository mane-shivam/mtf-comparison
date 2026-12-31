import sys
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import keeper  # noqa: E402
from scrapers import holidays as cm

def fixture(extra=(),at='2026-12-23T00:00:00Z'):
    dates={f'2026-02-{i:02d}' for i in range(1,6)}|set(extra)
    raw=json.dumps({'CM':[{'tradingDate':d,'description':'Synthetic'} for d in sorted(dates)]}).encode()
    return cm.build_calendar({},raw,cm.API,at,2026)


def test_overnight_the_run_waits_out_its_budget_before_handing_over(monkeypatch):
    clock = {"t": datetime(2026, 12, 22, 16, 31, tzinfo=timezone.utc)}  # 22:01 IST, after the last slot

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["t"]

    slept, started = [], []
    monkeypatch.setattr(keeper, "datetime", FakeDT)
    monkeypatch.setattr(keeper.time, "sleep", lambda s: (slept.append(s), clock.__setitem__("t", clock["t"] + timedelta(seconds=s))))
    monkeypatch.setattr(keeper, "dispatch", lambda wf, inputs=None: started.append(wf))
    assert keeper.main() == 0
    assert started == ["keeper.yml"]  # one hand-over
    assert abs(sum(slept) - keeper.BUDGET.total_seconds()) < 1  # after waiting the whole budget


def test_no_fast_check_on_a_holiday(monkeypatch):
    monkeypatch.setattr(keeper, "holidays", lambda: fixture({"2026-12-25"},'2026-12-24T00:00:00Z'))
    t = keeper.next_slot(datetime(2026, 12, 25, 3, 40, tzinfo=timezone.utc))  # Friday, Christmas
    assert (t.hour, t.minute) in keeper.SLOTS  # only refresh slots that day
    t = keeper.next_slot(datetime(2026, 12, 24, 3, 46, tzinfo=timezone.utc))
    assert (t.hour, t.minute) == (3, 50)  # a normal day has them


def test_heartbeat_tells_once_when_checks_stop_and_once_when_back(monkeypatch):
    told = []
    monkeypatch.setattr(keeper, "tell", lambda title, body, urgent: told.append((title, urgent)))
    monkeypatch.setattr(keeper, "holidays", lambda: fixture())
    now = datetime(2026, 12, 23, 6, 0, tzinfo=timezone.utc)  # 11:30 IST, Wednesday
    last = {"fastcheck.yml": now - timedelta(minutes=40), "refresh.yml": now - timedelta(minutes=10)}
    monkeypatch.setattr(keeper, "last_finished", lambda wf: last[wf])
    beat = keeper.Heartbeat()
    beat.check(now)
    beat.check(now + timedelta(minutes=5))
    assert told == [("Checks have stopped: margin warnings may not reach you", True)]
    last["fastcheck.yml"] = now + timedelta(minutes=9)
    beat.check(now + timedelta(minutes=10))
    assert told[-1] == ("Checks are running again", False) and len(told) == 2
    # Out of market hours the 5-minute check isn't expected; a holiday neither.
    later = datetime(2026, 12, 23, 11, 0, tzinfo=timezone.utc)  # 16:30 IST
    last["refresh.yml"] = later - timedelta(minutes=10)
    assert keeper.stalled(later) is None
    monkeypatch.setattr(keeper, "holidays", lambda: fixture({"2026-12-23"}))
    assert keeper.stalled(now) is None


def test_unknown_year_preserves_normal_refresh_slots(monkeypatch):
    monkeypatch.setattr(keeper,"holidays",lambda: fixture())
    t=keeper.next_slot(datetime(2027,1,1,1,29,tzinfo=timezone.utc))
    assert (t.hour,t.minute)==(1,30)
    t=keeper.next_slot(datetime(2027,1,1,3,46,tzinfo=timezone.utc))
    assert (t.hour,t.minute) in keeper.SLOTS
