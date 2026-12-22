import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import keeper  # noqa: E402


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
