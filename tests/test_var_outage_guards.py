"""Offline outage recurrence regressions; no external source calls."""
import hashlib
import unittest
from datetime import date, datetime, timezone
from scrapers.var_validation import PRIMARY, refresh_var, validate_var
DAY=date(2026,12,31)
NOW=datetime(2026,12,31,16,36,18,tzinfo=timezone.utc)
OLD=datetime(2026,12,31,15,36,29,tzinfo=timezone.utc)
URL=lambda batch:PRIMARY.format(d="31122026",v=batch)
ALTERNATE="https://archives.nseindia.com/archives/nsccl/var/C_VAR1_{d}_{v}.DAT"
def dat(batch=6, m="13.5"):
    return (f"10,31122026,0.00,{batch:02d},0000001\n"
            f"20,RELIANCE,EQ,INE002A01018,0.00,0.00,10,3.50,0,{m}\n").encode()
class Response:
    def __init__(self,status,content=b"",url=None):
        self.status_code=status;self.content=content;self.url=url
class OutageTests(unittest.TestCase):
    def prior(self, legacy=False):
        v=validate_var(dat(),DAY,6,URL(6),OLD)
        p=v["provenance"]
        s={"status":"ok","date":v["date"],"batch":6,"sha256":p["sha256"],"count":1,
           "fetchedAt":p["fetchedAt"],"attemptedAt":p["fetchedAt"],"sourceUrl":URL(6)}
        return ({"date":v["date"],"rows":v["rows"]} if legacy else v),s
    def run_fixture(self, response, legacy=False, **kw):
        previous, source=self.prior(legacy)
        calls=[]
        def get(url):
            calls.append(url)
            return response(url)
        v,s=refresh_var(get,DAY,previous,source,clock=lambda:NOW,min_selected=1,lookback=0,**kw)
        return previous,source,v,s,calls
    def test_302_single_request_retains_previous_receipt(self):
        a,b,v,s,c=self.run_fixture(lambda u:Response(302,b"",u))
        self.assertEqual(c,[URL(6)])
        self.assertEqual(v,a)
        self.assertEqual(s["fetchedAt"],b["fetchedAt"])
        self.assertEqual(s["sha256"],b["sha256"])
        self.assertEqual(s["status"],"stale")
        self.assertEqual(s["attempts"],{"unexpected_http":1})
        self.assertEqual(s["failures"][0]["httpStatus"],302)
    def test_public_collector_rejects_alternate_before_any_get(self):
        calls=[]
        def get(u):
            calls.append(u)
            raise AssertionError("alternate must never be requested")
        for templates in ((PRIMARY,ALTERNATE),(ALTERNATE,)):
            with self.subTest(templates=templates),self.assertRaisesRegex(ValueError,"manual alternatives"):
                refresh_var(get,DAY,clock=lambda:NOW,min_selected=1,lookback=0,templates=templates)
        self.assertEqual(calls,[])
    def test_denial_and_rate_limit_stop_before_other_alias(self):
        for status in (401,403,429):
            with self.subTest(status=status):
                a,b,v,s,c=self.run_fixture(lambda u:Response(status,b"",u))
                self.assertEqual(c,[URL(6)])
                self.assertEqual(v,a)
                self.assertEqual(s["fetchedAt"],b["fetchedAt"])
    def test_404_lower_batch_cannot_replace_known_metadata_batch(self):
        a,b,v,s,c=self.run_fixture(lambda u:Response(200,dat(5,"14"),u) if u==URL(5) else Response(404,b"",u),legacy=True)
        self.assertEqual(c,[URL(6),URL(5)])
        self.assertEqual(v,a)
        self.assertEqual(s["status"],"stale")
        self.assertIn("older",s["error"])
    def test_same_hash_fresh_receipt_not_new_values(self):
        a,b,v,s,c=self.run_fixture(lambda u:Response(200,dat(),u))
        self.assertEqual(c,[URL(6)])
        self.assertEqual(v["rows"],a["rows"])
        self.assertEqual(s["sha256"],b["sha256"])
        self.assertEqual(s["status"],"ok")
        self.assertEqual(s["fetchedAt"],"2026-12-31T16:36:18Z")
    def test_404_only_batch_discovery_before_first_success(self):
        calls=[]
        def get(u):
            calls.append(u)
            return Response(200,dat(5),u) if u==URL(5) else Response(404,b"",u)
        v,s=refresh_var(get,DAY,clock=lambda:NOW,min_selected=1,lookback=0)
        self.assertEqual(calls,[URL(6),URL(5)])
        self.assertEqual(s["status"],"ok")
        self.assertEqual(s["batch"],5)
    def test_bounded_attempt_does_not_inflate_source(self):
        # Explicit caller scheduling gate, not a claim about exchange availability.
        a,b,v,s,c=self.run_fixture(lambda u:Response(302,b"",u),max_attempts=1)
        self.assertEqual(len(c),1)
        self.assertEqual(s["status"],"stale")
        self.assertEqual(v,a)
    def test_5xx_and_malformed_200_stop_before_lower_or_alias(self):
        for status,raw in ((500,b""),(503,b""),(200,b"<html>not a DAT</html>")):
            with self.subTest(status=status):
                a,b,v,s,c=self.run_fixture(lambda u:Response(status,raw,u))
                self.assertEqual(c,[URL(6)])
                self.assertEqual(v,a)
                self.assertEqual(s["fetchedAt"],b["fetchedAt"])
                self.assertEqual(s["status"],"stale")
    def test_transport_failure_stops_before_lower_or_alias(self):
        def fail(u):
            raise TimeoutError("synthetic")
        a,b,v,s,c=self.run_fixture(fail)
        self.assertEqual(c,[URL(6)])
        self.assertEqual(v,a)
        self.assertEqual(s["fetchedAt"],b["fetchedAt"])
        self.assertEqual(s["attempts"],{"transport_error":1})
    def test_only_explicit_404_advances_to_lower_when_candidate_invalid(self):
        def respond(u):
            if u==URL(6): return Response(404,b"",u)
            if u==URL(5): return Response(200,b"<html>",u)
            return Response(200,dat(4),u)
        a,b,v,s,c=self.run_fixture(respond)
        self.assertEqual(c,[URL(6),URL(5)])
        self.assertEqual(v,a)
        self.assertEqual(s["fetchedAt"],b["fetchedAt"])
        self.assertEqual(s["attempts"],{"not_found":1,"validation_error":1})
