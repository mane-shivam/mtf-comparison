"""Every test writes notify/portfolio state to a temp dir: the refresh workflow runs these tests before Notify,
and a test that wrote the real data/reminders_seen.json made the day's real reminder look already sent."""
import sys
import json
from datetime import datetime, timezone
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
    # Calendar-dependent rendering/broker fixtures must not depend on a retained
    # production calendar or current-year rollout. Synthetic CM only.
    from scrapers import holidays as cm
    now=datetime.now(timezone.utc);year=now.astimezone(cm.IST).year
    years={2026,2027,year}
    rows=[{"tradingDate":f"{y}-{md}","description":"Synthetic test holiday"}
          for y in sorted(years) for md in ("01-26","02-05","03-03","04-03","12-25")]
    raw=json.dumps({"CM":rows}).encode()
    calendar=cm.build_calendar({},raw,cm.API,now.isoformat(),year)
    monkeypatch.setattr(cm,"_cache",calendar)
    yield
