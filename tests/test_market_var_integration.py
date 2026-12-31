"""Market collector integration tests; no HTTP or broker calls."""
import json
from datetime import date, datetime, timezone
from unittest import TestCase
from unittest.mock import patch
from scrapers import market, holidays
from scrapers.var_validation import refresh_var, PRIMARY

DAY = date(2026,12,31)
NOW = datetime(2026,12,31,7,8,tzinfo=timezone.utc)
# Synthetic calendar only, not official Jan1 dates.
CALENDAR_DAYS = {
    "2026-01-26": "Republic Day", "2026-03-03": "Holi", "2026-04-03": "Good Friday",
    "2026-11-08": "Diwali Laxmi Pujan*", "2026-12-25": "Christmas",
    "2027-01-01": "Synthetic Holiday", "2027-01-26": "Republic Day", "2027-03-22": "Holi",
    "2027-04-02": "Holiday", "2027-12-25": "Christmas",
}
def calendar_at(at,year):
    raw=json.dumps({"CM":[{"tradingDate":d,"description":v} for d,v in CALENDAR_DAYS.items()]}).encode()
    return holidays.build_calendar({},raw,holidays.API,at,year)
CALENDAR=calendar_at("2026-12-31T01:35:04Z",2026)
PRIOR = {"var": {"date": "2026-12-31", "rows": {"BIOCON": {"m": 14.59, "adhoc": 0.0}}},
         "sources": {"var": {"status": "stale", "fetchedAt": "2026-12-31T05:36:48Z",
                             "error": "no file in the last 6 days"}}}
# Synthetic actual-format fixture, NOT the original exchange file.
DAT = b"10,31122026,0.00,03,0000001\n20,BIOCON,EQ,INE376G01013,0.00,0.00,11.29,3.50,0.00,14.79\n"
URL = PRIMARY.format(d="31122026",v=3)

class Reply:
    def __init__(self, status, content=b"", url=None):
        self.status_code=status
        self.content=content
        self.url=url


def actual_format_fixture(*, uncertain=False):
    def fake_collect(session, session_date, previous, previous_source):
        def get(url):
            if url == URL: return Reply(200, DAT, url)
            if uncertain and url == PRIMARY.format(d="31122026",v=4):
                return Reply(500, b"", url)
            return Reply(404, b"", url)
        return refresh_var(get, session_date, previous, previous_source, clock=lambda:NOW,
                           min_selected=1, min_retained_ratio=0)
    return fake_collect


class Integration(TestCase):
    def test_calendar_fresh(self):
        self.assertEqual(market.expected_var_session(DAY,CALENDAR,NOW),DAY)

    def test_calendar_closed_and_cross_year(self):
        now=datetime(2027,1,3,7,tzinfo=timezone.utc)
        cal=calendar_at("2027-01-03T00:00:00Z",2027)
        self.assertEqual(market.expected_var_session(date(2027,1,3),cal,now),DAY)

    def test_calendar_stale_or_missing_year_no_network(self):
        bads=[{}, {**CALENDAR,"at":"2026-12-25T00:00:00Z"},
              {**CALENDAR,"days":{"2025-12-25":"Holiday"}},
              {**CALENDAR,"at":"2026-12-31T08:00:00Z"}]
        for cal in bads:
            with self.subTest(calendar=cal), patch.object(market,"collect_var") as mocked:
                value,source=market.collect_market_var(object(),DAY,PRIOR,calendar=cal,now=NOW)
                self.assertEqual(value,PRIOR["var"])
                self.assertEqual(source["fetchedAt"],PRIOR["sources"]["var"]["fetchedAt"])
                self.assertEqual(source["status"],"stale")
                mocked.assert_not_called()

    def test_special_session_not_assumed_closed_or_open(self):
        now=datetime(2026,11,8,7,tzinfo=timezone.utc)
        cal=calendar_at("2026-11-08T00:00:00Z",2026)
        with self.assertRaisesRegex(ValueError,"special/unknown trading session"):
            market.expected_var_session(date(2026,11,8),cal,now)

    def test_recovery_through_real_validator_and_market_adapter(self):
        with patch.object(market,"collect_var",side_effect=actual_format_fixture()):
            value,source=market.collect_market_var(object(),DAY,PRIOR,calendar=CALENDAR,now=NOW)
        self.assertEqual(value["date"],"2026-12-31")
        self.assertEqual(value["rows"],{"BIOCON":{"m":14.79,"adhoc":0.0}})
        self.assertEqual(source["status"],"ok")
        self.assertEqual(source["batch"],3)
        self.assertEqual(source["sha256"],value["provenance"]["sha256"])
        self.assertEqual(value["provenance"]["controlBatch"],3)
        self.assertEqual(source["error"],None)
        self.assertNotEqual(source["fetchedAt"],PRIOR["sources"]["var"]["fetchedAt"])

    def test_uncertain_higher_does_not_trigger_new_margin_change(self):
        # Non-404 at higher batch closes the scheduled collector attempt.
        # The adapter retains the old rows, receipt and hash.
        prior={"var":{**PRIOR["var"],"provenance":{"batch":2}},
               "sources":{"var":{**PRIOR["sources"]["var"],"batch":2,"date":"2026-12-31","sha256":"old"}}}
        with patch.object(market,"collect_var",side_effect=actual_format_fixture(uncertain=True)):
            value,source=market.collect_market_var(object(),DAY,prior,calendar=CALENDAR,now=NOW)
        self.assertEqual(value,prior["var"])
        self.assertEqual(source["status"],"stale")
        self.assertEqual(source["fetchedAt"],prior["sources"]["var"]["fetchedAt"])
        self.assertEqual(source["sha256"],"old")
        self.assertNotIn("attemptedCandidate",source)
        self.assertEqual(source["attempts"]["upstream_error"],1)

    def test_missing_provenance_does_not_claim_success(self):
        with patch.object(market,"collect_var",return_value=({"date":DAY.isoformat(),"rows":{"BIOCON":{"m":25}}},{"status":"ok"})):
            value,source=market.collect_market_var(object(),DAY,PRIOR,calendar=CALENDAR,now=NOW)
        self.assertEqual(value,PRIOR["var"])
        self.assertEqual(source["status"],"stale")
        self.assertIn("provenance",source["error"])

    def test_exception_keeps_last_good_and_does_not_stop_other_sources(self):
        with patch.object(market,"collect_var",side_effect=ConnectionError("sensitive transport error")):
            value,source=market.collect_market_var(object(),DAY,PRIOR,calendar=CALENDAR,now=NOW)
        self.assertEqual(value,PRIOR["var"])
        self.assertEqual(source["status"],"stale")
        self.assertEqual(source["error"],"VaR collector failed: ConnectionError")

    def test_no_previous_calendar_failure(self):
        with patch.object(market,"collect_var") as mocked:
            value,source=market.collect_market_var(object(),DAY,{},calendar={},now=NOW)
        self.assertEqual(value,{})
        self.assertEqual(source["status"],"failed")
        mocked.assert_not_called()

    def test_merge_consumer_public_shape_preserved(self):
        import merge
        with patch.object(market,"collect_var",side_effect=actual_format_fixture()):
            value,source=market.collect_market_var(object(),DAY,PRIOR,calendar=CALENDAR,now=NOW)
        raw={"fetchedAt":"2026-12-31T07:08:01Z","var":value,"sources":{"var":source}}
        with patch.object(merge,"load_json",return_value=raw):
            data,meta=merge.build_market(merge.Matcher([],[]),{"BIOCON"},["BIOCON"])
        self.assertEqual(data["var"],{"date":"2026-12-31","rows":{"BIOCON":{"m":14.79,"adhoc":0.0}}})
        self.assertEqual(meta["sources"]["var"]["sha256"],source["sha256"])
        self.assertEqual(meta["sources"]["var"]["status"],"ok")

    def test_count_mismatch_cannot_promote_partial_payload(self):
        with patch.object(market,"collect_var",side_effect=actual_format_fixture()):
            value,source=market.collect_market_var(object(),DAY,PRIOR,calendar=CALENDAR,now=NOW)
        source["count"]=5013
        with patch.object(market,"collect_var",return_value=(value,source)):
            retained,meta=market.collect_market_var(object(),DAY,PRIOR,calendar=CALENDAR,now=NOW)
        self.assertEqual(retained,PRIOR["var"])
        self.assertEqual(meta["status"],"stale")

    def test_calendar_gate_retains_actual_attempt_and_last_success(self):
        prior={"var":PRIOR["var"],"sources":{"var":{**PRIOR["sources"]["var"],
                "attemptedAt":"2026-12-31T16:36:18Z","lastSuccessAt":"2026-12-31T05:36:47Z"}}}
        with patch.object(market,"collect_var") as mocked:
            value,source=market.collect_market_var(object(),DAY,prior,calendar={},now=NOW)
        mocked.assert_not_called()
        self.assertEqual(value,prior["var"])
        self.assertEqual(source["attemptedAt"],prior["sources"]["var"]["attemptedAt"])
        self.assertEqual(source["lastSuccessAt"],prior["sources"]["var"]["lastSuccessAt"])
        self.assertEqual(source["fetchedAt"],prior["sources"]["var"]["fetchedAt"])
        self.assertFalse(source["sourceAttempted"])
        self.assertIn("assessmentAt",source)

    def test_actual_failed_http_preserves_last_success_and_clears_calendar_gate(self):
        prior={"var":PRIOR["var"],"sources":{"var":{**PRIOR["sources"]["var"],
                "lastSuccessAt":"2026-12-31T05:36:47Z","sourceAttempted":False,
                "assessmentAt":"2026-12-31T06:45:00Z"}}}
        with patch.object(market,"collect_var",side_effect=actual_format_fixture(uncertain=True)):
            value,source=market.collect_market_var(object(),DAY,prior,calendar=CALENDAR,now=NOW)
        self.assertEqual(value,prior["var"])
        self.assertEqual(source["lastSuccessAt"],prior["sources"]["var"]["lastSuccessAt"])
        self.assertEqual(source["attempts"]["upstream_error"],1)
        self.assertNotIn("sourceAttempted",source)
        self.assertNotIn("assessmentAt",source)
