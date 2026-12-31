"""Synthetic regressions only; no market service access."""
import hashlib
import unittest
from datetime import date, datetime, timedelta, timezone
from scrapers.var_validation import PRIMARY, validate_var, refresh_var, collect_var, VarValidationError

DAY = date(2026,12,31)
NOW = datetime(2026,12,31,6,45,tzinfo=timezone.utc)
def mkrow(sym="RELIANCE", series="EQ", isin="INE002A01018", v="10", elm="3.5", adhoc="0", m="13.5"):
    return ",".join(["20",sym,series,isin,"","",v,elm,adhoc,m])
def payload(*rows, ctrl_date="31122026", declared=None):
    return ("10,"+ctrl_date+",,"+str(len(rows) if declared is None else declared)+"\n"+"\n".join(rows)+"\n").encode()
def url(v):
    return PRIMARY.format(d="31122026",v=v)
class Response:
    def __init__(self,status,content=b"",url=None):
        self.status_code=status; self.content=content; self.url=url

class Tests(unittest.TestCase):
    def validate(self,raw,**kw):
        return validate_var(raw, kw.get("date",DAY), kw.get("batch",3), kw.get("url",url(3)),NOW)
    def test_valid_provenance(self):
        raw=payload(mkrow(),mkrow("RELIANCE","BE",m="100"),mkrow("500012",m="25"),mkrow("BOND","GB",m="10"))
        v=self.validate(raw)
        self.assertEqual(v["rows"]["RELIANCE"],{"m":13.5,"adhoc":0.0})
        self.assertEqual(v["rows"]["500012"]["m"],25)
        self.assertEqual(v["provenance"]["declaredDetailCount"],4)
        self.assertEqual(v["provenance"]["selectedCount"],2)
        self.assertEqual(v["provenance"]["sha256"],hashlib.sha256(raw).hexdigest())
    def test_real_public_control_header_layout(self):
        raw = ("10,31122026,0.00,03,0000001\n" + mkrow() + "\n").encode()
        v = self.validate(raw)
        self.assertEqual(v["provenance"]["controlBatch"],3)
        self.assertEqual(v["provenance"]["declaredDetailCount"],1)
        for bad in (raw.replace(b",03,",b",02,"),raw.replace(b"0000001",b"0019000"),raw.replace(b",03,",b",03,99,")):
            with self.subTest(raw=bad), self.assertRaises(VarValidationError): self.validate(bad)
    def test_date_count_and_html(self):
        for raw in (payload(mkrow(),ctrl_date="30122026"),payload(mkrow(),declared=2),b"<html>Access Denied</html>",b"10,31122026,,0\n",payload("foobar")):
            with self.subTest(raw=raw), self.assertRaises(VarValidationError): self.validate(raw)
    def test_bad_values(self):
        for raw in (payload(mkrow(m="NaN")),payload(mkrow(m="101")),payload(mkrow(m="0")),payload(mkrow(adhoc="25",m="10")),payload(mkrow(v="abc")),payload(mkrow(isin="bad")),payload(mkrow(m="-1"))):
            with self.subTest(raw=raw), self.assertRaises(VarValidationError): self.validate(raw)
    def test_conflicting_duplicates(self):
        with self.assertRaises(VarValidationError): self.validate(payload(mkrow(),mkrow(m="15")))
    def test_cross_series_identity_conflict(self):
        # Same canonical symbol must have the same security identity across
        # eligible EQ/BE/BZ; precedence cannot silently hide another ISIN.
        with self.assertRaisesRegex(VarValidationError,"conflicting ISIN"):
            self.validate(payload(mkrow(series="EQ"),mkrow(series="BE",isin="INE376G01013")))
        v=self.validate(payload(mkrow(series="BE",m="25"),mkrow(series="EQ",m="13.5")))
        self.assertEqual(v["rows"]["RELIANCE"]["m"],13.5)
    def test_real_requests_session_adapter_without_network(self):
        import requests
        from unittest.mock import patch
        from requests.adapters import BaseAdapter
        calls=[]
        class LocalOnly(BaseAdapter):
            def send(self, request, **kwargs):
                calls.append((request.url,kwargs.get("timeout")))
                response=requests.Response()
                response.status_code=200 if request.url==url(3) else 404
                response._content=payload(mkrow()) if response.status_code==200 else b""
                response.url=request.url
                response.request=request
                return response
            def close(self):
                pass
        with requests.Session() as session:
            session.trust_env=False
            session.mount("https://",LocalOnly())
            session.mount("http://",LocalOnly())
            with patch("scrapers.var_validation.time.sleep"):
                value,source=collect_var(session,DAY,clock=lambda:NOW,lookback=0,min_selected=1)
        self.assertEqual((source["status"],source["batch"],source["count"]),("ok",3,1))
        self.assertEqual([timeout for _,timeout in calls],[15,15,15,15])
        self.assertEqual(value["rows"]["RELIANCE"]["m"],13.5)
    def test_wrong_url(self):
        for u in ("http://nsearchives.nseindia.com/archives/nsccl/var/C_VAR1_31122026_3.DAT",url(2),url(3)+"?x=1",url(3).replace("nsearchives.nseindia.com","evil.example")):
            with self.subTest(url=u), self.assertRaises(VarValidationError): self.validate(payload(mkrow()),url=u)
    def refresh(self, mapping, **kw):
        calls=[]
        def get(u):
            calls.append(u)
            status,data=mapping.get(u,(404,b""))
            return Response(status,data,u)
        value,source=refresh_var(get,DAY,clock=lambda:NOW,lookback=0,min_selected=1,**kw)
        return value,source,calls
    def test_published_lower_batch(self):
        v,s,calls=self.refresh({url(3):(200,payload(mkrow()))})
        self.assertEqual((s["status"],s["batch"],len(calls)),("ok",3,4))
        self.assertEqual(s["attempts"],{"not_found":3,"validated":1})
    def test_bad_newer_file_then_valid_stale(self):
        v,s,calls=self.refresh({url(4):(200,b"<HTML>Error</HTML>"),url(3):(200,payload(mkrow()))})
        # Non-404 at batch 4 closes this scheduled attempt; batch 3 must not be fetched.
        self.assertEqual(s["status"],"failed")
        self.assertEqual(s["attempts"],{"not_found":2,"validation_error":1})
        self.assertEqual(v,{})
        self.assertEqual(calls,[url(6),url(5),url(4)])
    def test_forbidden_stops_and_retains(self):
        prior=self.validate(payload(mkrow()))
        v,s,calls=self.refresh({url(6):(403,b"")},previous=prior,previous_source={"fetchedAt":"earlier"})
        self.assertEqual(v,prior)
        self.assertEqual((s["status"],s["fetchedAt"],len(calls)),("stale","earlier",1))
        self.assertIn("access_denied",s["error"])
    def test_http_429_not_not_found(self):
        v,s,calls=self.refresh({url(6):(429,b"")})
        self.assertEqual(s["status"],"failed")
        self.assertIn("rate_limited",s["error"])
        self.assertEqual(len(calls),1)
    def test_cannot_downgrade_known_batch(self):
        prior=self.validate(payload(mkrow()))
        v,s,calls=self.refresh({url(2):(200,payload(mkrow(m="14")))},previous=prior)
        self.assertEqual(v,prior)
        self.assertIn("older",s["error"])
    def test_legacy_kept_if_higher_unresolved(self):
        prior={"date":DAY.isoformat(),"rows":{"RELIANCE":{"m":18,"adhoc":0}}}
        v,s,calls=self.refresh({url(4):(500,b""),url(3):(200,payload(mkrow()))},previous=prior)
        self.assertEqual(v,prior)
        self.assertEqual(s["status"],"stale")
    def test_all_404(self):
        v,s,calls=self.refresh({})
        self.assertEqual((v,s["status"],len(calls)),({},"failed",6))
        self.assertIn("404",s["error"])
    def test_previous_coverage_cut(self):
        prior={"date":DAY.isoformat(),"rows":{str(i):{"m":25,"adhoc":0} for i in range(10)}}
        v,s,calls=self.refresh({url(3):(200,payload(mkrow()))},previous=prior)
        self.assertEqual(v,prior)
        self.assertIn("validation_error",s["error"])
    def test_old_bootstrap_stale(self):
        prevdate=DAY-timedelta(days=1)
        def get(u):
            if "30122026_6" in u:
                return Response(200,payload(mkrow(),ctrl_date="30122026"),u)
            return Response(404)
        v,s=refresh_var(get,DAY,clock=lambda:NOW,lookback=1,min_selected=1)
        self.assertEqual((v["date"],s["status"]),("2026-12-30","stale"))
    def test_budget_cutoff(self):
        calls=[]
        def get(u):
            calls.append(u)
            return Response(404)
        v,s=refresh_var(get,DAY,clock=lambda:NOW,lookback=6,min_selected=1,max_attempts=2)
        self.assertEqual(len(calls),2)
        self.assertEqual(s["attempts"]["budget_exhausted"],1)
    def test_untrusted_redirect(self):
        def get(u):
            return Response(200,payload(mkrow()),u.replace("nsearchives.nseindia.com","evil.example"))
        v,s=refresh_var(get,DAY,clock=lambda:NOW,lookback=0,min_selected=1)
        self.assertEqual(v,{})
        self.assertEqual(s["attempts"]["validation_error"],1)

if __name__ == "__main__":
    unittest.main(verbosity=2)
