"""Every test writes notify/portfolio state to a temp dir: the refresh workflow runs these tests before Notify,
and a test that wrote the real data/reminders_seen.json made the day's real reminder look already sent."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    import notify
    for name in ("REMINDED", "MOVERS_SEEN", "NEWS_PUSHED"):
        if hasattr(notify, name):
            monkeypatch.setattr(notify, name, tmp_path / f"{name.lower()}.json")
    monkeypatch.setattr(notify, "PENDING_NEWS", [])
    import health
    monkeypatch.setattr(health, "HOLIDAYS", tmp_path / "holidays.json")
    yield
