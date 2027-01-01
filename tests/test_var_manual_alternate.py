"""Offline private manual C_VAR1 intake. Network is deliberately unused."""
from dataclasses import replace
from datetime import timedelta, datetime, timezone
from hashlib import sha256
from unittest import TestCase

from scrapers.var_validation import (AlternateBatch, VarValidationError, refresh_var,
                                     review_manual_import, validate_var)
from tests.test_var_validation import DAY, NOW, Response, mkrow, url


def reviewed(batch=6, **kwargs):
    raw = (f"10,31122026,0.00,{batch:02d},0000001\n" + mkrow() + "\n").encode()
    fields = dict(url=url(batch), session=DAY, batch=batch, raw=raw,
                  content_sha256=sha256(raw).hexdigest(),
                  selected_identity_sha256=sha256(b"RELIANCE,EQ,INE002A01018\n").hexdigest(),
                  detail_count=1, selected_count=1, authorization_sha256="a"*64,
                  receipt_sha256="b"*64, rights_scope="OWNER_PRIVATE_C_VAR1_PROCESSING",
                  observed_at=NOW-timedelta(minutes=1), expires_at=NOW+timedelta(minutes=1))
    return AlternateBatch(**(fields | kwargs))


def prior_source(snapshot):
    p = snapshot.get("provenance", {})
    return dict(status="ok", date=snapshot.get("date"), batch=p.get("batch"),
                sourceUrl=p.get("sourceUrl"), sha256=p.get("sha256"), count=p.get("selectedCount"),
                fetchedAt=p.get("fetchedAt"), lastSuccessAt=p.get("fetchedAt"))


def evaluate(alternate, prior=None, **kwargs):
    baseline = validate_var(reviewed(5).raw, DAY, 5, url(5), NOW-timedelta(minutes=10)) if prior is None else prior
    return review_manual_import(alternate, **(dict(expected_date=DAY, expected_batch=6,
                                                   last_good=baseline, last_success_source=prior_source(baseline),
                                                   prior_identities=[["RELIANCE","EQ","INE002A01018"]],
                                                   added_identities=[], removed_identities=[],
                                                   added_symbols=[], removed_symbols=[], overlap_count=1,
                                                   now=NOW) | kwargs))


def bundle():
    import json
    review = reviewed()
    as_json = lambda obj: json.dumps(obj).encode()
    snapshot = validate_var(reviewed(5).raw, DAY, 5, url(5), NOW-timedelta(minutes=10))
    prior = as_json(snapshot)
    roster = as_json({"identities":[["RELIANCE","EQ","INE002A01018"]]})
    source = as_json(prior_source(snapshot))
    evidence = b"SYNTHETIC operator-reviewed rights evidence only; not real authorization"
    authorization = as_json(dict(venue="NSE_CM", report="NSE_CLEARING_C_VAR1", session=DAY.isoformat(),
        batch=6, scope=review.rights_scope, decision="OWNER_PRIVATE_PROCESSING_CONFIRMED_BY_OPERATOR",
        evidence_sha256=sha256(evidence).hexdigest(), reviewed_at="2026-12-31T06:43:00Z",
        expires_at="2026-12-31T06:55:00Z"))
    receipt = dict(venue="NSE_CM", report="NSE_CLEARING_C_VAR1", session=DAY.isoformat(),
                   batch=6, source_url=review.url, content_sha256=review.content_sha256,
                   observed_at="2026-12-31T06:44:00Z", acquisition="AUTHORIZED_MANUAL_ORIGINAL",
                   http_status=200)
    raw_receipt = as_json(receipt)
    facts = dict(venue="NSE_CM", report="NSE_CLEARING_C_VAR1", session=DAY.isoformat(),
                 batch=6, scope=review.rights_scope, authorization_sha256=sha256(authorization).hexdigest(),
                 receipt_sha256=sha256(raw_receipt).hexdigest(), last_success_sha256=sha256(prior).hexdigest(),
                 last_success_source_sha256=sha256(source).hexdigest(),
                 identity_sha256=review.selected_identity_sha256, detail_count=1,
                 selected_count=1, added_symbols=[], removed_symbols=[], overlap_count=1,
                 prior_identities_sha256=sha256(roster).hexdigest(),added_identities=[],removed_identities=[],
                 expires_at="2026-12-31T06:46:00Z")
    return facts, receipt, review.raw, prior, source, authorization, evidence, roster



class TestReviewedManualAlternate(TestCase):
    def test_private_candidate_keeps_observation_separate_from_last_success(self):
        review = reviewed()
        result = evaluate(review)
        self.assertEqual(result["status"], "PRIVATE_MANUAL_CANDIDATE_REVIEWED")
        self.assertEqual(result["snapshot"]["rows"]["RELIANCE"], {"m": 13.5, "adhoc": 0.0})
        self.assertEqual(result["snapshot"]["provenance"]["batch"], 6)
        self.assertEqual(result["lastSuccessAt"], "2026-12-31T06:35:00Z")
        self.assertEqual(result["manualSourceObservedAt"], "2026-12-31T06:44:00Z")
        self.assertEqual(result["attemptedAt"], "2026-12-31T06:45:00Z")
        self.assertEqual(result["snapshot"]["provenance"]["sourceReceiptSha256"], review.receipt_sha256)

    def test_old_or_unknown_last_success_and_exact_reconfirmation(self):
        prior = validate_var(reviewed().raw, DAY, 6, url(6), NOW-timedelta(minutes=2))
        self.assertEqual(evaluate(reviewed(), prior)["status"], "EXACT_LAST_GOOD_RECONFIRMED")
        with self.assertRaises(VarValidationError):
            evaluate(reviewed(5), prior, expected_batch=5)
        with self.assertRaises(VarValidationError):
            evaluate(reviewed(), {})
        with self.assertRaises(VarValidationError):
            evaluate(reviewed(), expected_date=DAY+timedelta(days=1))

    def test_same_batch_conflict_rejected_even_with_independent_digest(self):
        altered = reviewed().raw.replace(b",13.5", b",14.5")
        prior = validate_var(altered, DAY, 6, url(6), NOW-timedelta(minutes=2))
        with self.assertRaisesRegex(VarValidationError, "conflicts"):
            evaluate(reviewed(), prior)

    def test_invalid_original_proof_and_scope(self):
        r = reviewed()
        legacy = r.raw.replace(b",06,", b",")
        tests = (
            None, replace(r, url=r.url.replace("/archives/", "/other/")),
            replace(r, url=r.url.replace("nsearchives.nseindia.com", "evil.example")),
            replace(r, url=r.url+"?token=x"), replace(r, rights_scope="OWNER_DISPLAY"),
            replace(r, authorization_sha256=""), replace(r, receipt_sha256=""),
            replace(r, selected_count=2), replace(r, detail_count=2),
            replace(r, selected_identity_sha256="1"*64), replace(r, raw=r.raw+b"\n"),
            replace(r, session=DAY-timedelta(days=1)), replace(r, expires_at=NOW),
            replace(r, raw=legacy, content_sha256=sha256(legacy).hexdigest()),
        )
        for entry in tests:
            with self.subTest(entry=entry), self.assertRaises(VarValidationError):
                evaluate(entry)

    def test_repinned_duplicate_invalid_isin_and_non_numeric_elm_rejected(self):
        r = reviewed()
        invalid = r.raw.replace(b"INE002A01018", b"INE002A01019")
        duplicated = r.raw.replace(b"0000001", b"0000002") + (mkrow()+"\n").encode()
        for raw, count in ((invalid, 1), (duplicated, 2), (r.raw.replace(b",3.5,", b",NaN,"), 1)):
            with self.subTest(raw=raw), self.assertRaises(VarValidationError):
                evaluate(replace(r, raw=raw, content_sha256=sha256(raw).hexdigest(), detail_count=count))

    def test_public_collector_302_one_primary_attempt_and_no_manual_route(self):
        calls=[]
        def get(target):
            calls.append(target)
            return Response(302, url=target)
        value, source = refresh_var(get, DAY, clock=lambda: NOW, min_selected=1)
        self.assertEqual((value, source["status"], calls), ({}, "failed", [url(6)]))
        self.assertIsNone(source["lastSuccessAt"])
        with self.assertRaises(ValueError):
            refresh_var(get, DAY, templates=(reviewed().url,))
        self.assertEqual(calls, [url(6)])

    def test_operator_bundle_rejects_repinned_wrong_venue_and_prior_replacement(self):
        import json
        from scripts.review_var_manual import verify_bundle
        facts, receipt, raw, prior, source, authorization, evidence, roster = bundle()
        as_json = lambda obj: json.dumps(obj).encode()
        raw_receipt = as_json(receipt)
        self.assertEqual(verify_bundle(as_json(facts), raw_receipt, raw, prior, source, authorization,
                                      evidence, roster, NOW)["status"], "PRIVATE_MANUAL_CANDIDATE_REVIEWED")
        wrong = as_json(receipt | {"venue": "BSE_CM"})
        with self.assertRaises(VarValidationError):
            verify_bundle(as_json(facts | {"receipt_sha256": sha256(wrong).hexdigest()}), wrong, raw,
                          prior, source, authorization, evidence, roster, NOW)
        for args in ((prior+b" ", source, authorization, evidence),
                     (prior, source+b" ", authorization, evidence),
                     (prior, source, authorization+b" ", evidence),
                     (prior, source, authorization, evidence+b" ")):
            with self.assertRaises(VarValidationError):
                verify_bundle(as_json(facts), raw_receipt, raw, *args, roster, NOW)

    def test_future_session_before_observed_receipt_held(self):
        r = reviewed()
        tomorrow = DAY+timedelta(days=1)
        raw = ("10,01012027,0.00,06,0000001\n"+mkrow()+"\n").encode()
        with self.assertRaisesRegex(VarValidationError, "future-dated"):
            evaluate(replace(r, session=tomorrow, url=url(6).replace("31122026", "01012027"),
                             raw=raw, content_sha256=sha256(raw).hexdigest()), expected_date=tomorrow)

    def test_prior_source_receipt_time_and_exact_scope(self):
        baseline = validate_var(reviewed(5).raw, DAY, 5, url(5), NOW-timedelta(minutes=10))
        meta = prior_source(baseline)
        for bad in (meta | {"status":"stale"}, meta | {"count":2}, meta | {"sha256":"b"*64},
                    meta | {"fetchedAt":None}, meta | {"fetchedAt":"2026-12-31T06:46:00Z"},
                    meta | {"lastSuccessAt":"2026-12-31T06:34:00Z"}):
            with self.subTest(bad=bad), self.assertRaises(VarValidationError):
                evaluate(reviewed(), prior=baseline, last_success_source=bad)
        broken = dict(baseline, provenance={k:v for k,v in baseline["provenance"].items() if k!="fetchedAt"})
        with self.assertRaises(VarValidationError):
            evaluate(reviewed(), prior=broken)

    def test_same_count_disjoint_identity_scope_held_even_if_review_repinned(self):
        r = reviewed()
        raw = ("10,31122026,0.00,06,0000001\n"+mkrow("BIOCON",isin="INE376G01013")+"\n").encode()
        r = replace(r, raw=raw, content_sha256=sha256(raw).hexdigest(),
                    selected_identity_sha256=sha256(b"BIOCON,EQ,INE376G01013\n").hexdigest())
        with self.assertRaisesRegex(VarValidationError,"independently reviewed"):
            evaluate(r)
        with self.assertRaisesRegex(VarValidationError,"sufficient previous identities"):
            evaluate(r, added_symbols=["BIOCON"], removed_symbols=["RELIANCE"],overlap_count=0,
                     added_identities=[["BIOCON","EQ","INE376G01013"]],removed_identities=[["RELIANCE","EQ","INE002A01018"]])

    def test_exact_reviewed_overlap_and_changes_supported(self):
        holdings = [("RELIANCE","INE002A01018"),("BIOCON","INE376G01013"),
                    ("NAVINFLUOR","INE048G01026"),("COHANCE","INE03QK01018")]
        changed = holdings[1:]+[("LAURUSLABS","INE947Q01028")]
        def original(batch, identities):
            return (f"10,31122026,0.00,{batch:02d},{len(identities):07d}\n" +
                    "\n".join(mkrow(sym,isin=isin) for sym,isin in identities)+"\n").encode()
        before = validate_var(original(5,holdings),DAY,5,url(5),NOW-timedelta(minutes=10))
        raw = original(6,changed)
        pin = sha256("".join(f"{sym},EQ,{isin}\n" for sym,isin in sorted(changed)).encode()).hexdigest()
        r = replace(reviewed(),raw=raw,content_sha256=sha256(raw).hexdigest(),
                    selected_identity_sha256=pin,detail_count=4,selected_count=4)
        identities = [[sym,"EQ",isin] for sym,isin in sorted(holdings)]
        additions = [["LAURUSLABS","EQ","INE947Q01028"]]
        removals = [["RELIANCE","EQ","INE002A01018"]]
        result = evaluate(r,prior=before,prior_identities=identities,added_identities=additions,removed_identities=removals,
                          added_symbols=["LAURUSLABS"],removed_symbols=["RELIANCE"],overlap_count=3)
        self.assertEqual((result["overlapCount"],result["addedCount"],result["removedCount"]),(3,1,1))
        with self.assertRaises(VarValidationError):
            evaluate(r,prior=before,prior_identities=identities,added_identities=additions,removed_identities=removals,
                     added_symbols=["LAURUSLABS"],removed_symbols=["BIOCON"],overlap_count=3)

    def test_same_eligible_isin_distinct_symbol_alias_held(self):
        raw = ("10,31122026,0.00,06,0000002\n"+mkrow()+"\n"+mkrow("ALIAS")+"\n").encode()
        r = replace(reviewed(),raw=raw,content_sha256=sha256(raw).hexdigest(),
                    selected_identity_sha256=sha256(b"ALIAS,EQ,INE002A01018\nRELIANCE,EQ,INE002A01018\n").hexdigest(),
                    detail_count=2,selected_count=2)
        with self.assertRaisesRegex(VarValidationError,"ambiguous eligible ISIN alias"):
            evaluate(r,added_symbols=["ALIAS"])

    def test_operator_expired_or_rebound_rights_evidence_held(self):
        import json
        from scripts.review_var_manual import verify_bundle
        facts, receipt, raw, prior, source, authorization, evidence, roster = bundle()
        as_json = lambda obj: json.dumps(obj).encode()
        auth = json.loads(authorization)
        for changed in (auth | {"decision":"UNVERIFIED"}, auth | {"expires_at":"2026-12-31T06:45:00Z"},
                        auth | {"evidence_sha256":"b"*64}):
            modified=as_json(changed)
            review=as_json(facts | {"authorization_sha256":sha256(modified).hexdigest()})
            with self.assertRaises(VarValidationError):
                verify_bundle(review,as_json(receipt),raw,prior,source,modified,evidence,roster,NOW)

    def test_operator_cli_outputs_aggregate_only_no_raw_symbols_or_rights(self):
        import io,json
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from scripts import review_var_manual as operator
        facts,receipt,raw,prior,source,authorization,evidence,roster=bundle()
        files={"review.json":json.dumps(facts).encode(),"source-receipt.json":json.dumps(receipt).encode(),
               "report.dat":raw,"last-success.json":prior,"last-success-source.json":source,
               "authorization.json":authorization,"authorization-evidence.dat":evidence,"last-success-identities.json":roster}
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):return NOW
        output=io.StringIO()
        with patch.object(operator,"_directory",return_value=123),patch.object(operator,"_read",side_effect=lambda fd,n,limit:files[n]),patch.object(operator.os,"close"),patch.object(operator,"datetime",Clock),redirect_stdout(output):
            self.assertEqual(operator.main(),0)
        result=json.loads(output.getvalue())
        self.assertEqual((result["count"],result["overlapCount"]),(1,1))
        self.assertNotIn("RELIANCE",output.getvalue())
        self.assertNotIn("SYNTHETIC",output.getvalue())
        self.assertNotIn("snapshot",result)
        self.assertNotIn("authorizationSha256",result)

    def test_operator_cli_does_not_expose_held_error_or_open_files_for_nonroot(self):
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from scripts import review_var_manual as operator
        out = io.StringIO()
        with patch.object(operator.os, "geteuid", return_value=983), patch.object(operator.os, "open") as opening:
            with redirect_stdout(out):
                self.assertEqual(operator.main(), 1)
        opening.assert_not_called()
        self.assertEqual(out.getvalue(), "PRIVATE_VAR_MANUAL_IMPORT_HELD\n")

    def test_same_symbol_isin_relabel_and_series_change_hold_without_review(self):
        base = reviewed()
        for series,isin in (("EQ","INE376G01013"),("BE","INE002A01018")):
            raw = ("10,31122026,0.00,06,0000001\n"+mkrow(series=series,isin=isin)+"\n").encode()
            r = replace(base,raw=raw,content_sha256=sha256(raw).hexdigest(),
                selected_identity_sha256=sha256(f"RELIANCE,{series},{isin}\n".encode()).hexdigest())
            with self.assertRaisesRegex(VarValidationError,"independently reviewed"):
                evaluate(r)
            with self.assertRaisesRegex(VarValidationError,"sufficient previous identities"):
                evaluate(r,added_identities=[["RELIANCE",series,isin]],
                    removed_identities=[["RELIANCE","EQ","INE002A01018"]],overlap_count=0)

    def test_missing_or_relabelled_prior_roster_held_even_with_matching_symbols(self):
        baseline=validate_var(reviewed(5).raw,DAY,5,url(5),NOW-timedelta(minutes=10))
        legacy=dict(baseline,provenance={k:v for k,v in baseline["provenance"].items() if k!="selectedIdentitySha256"})
        for prior,roster in ((legacy,[["RELIANCE","EQ","INE002A01018"]]),
                            (baseline,[["RELIANCE","EQ","INE376G01013"]]),
                            (baseline,[["RELIANCE","BE","INE002A01018"]])):
            with self.assertRaisesRegex(VarValidationError,"roster proof missing"):
                evaluate(reviewed(),prior=prior,prior_identities=roster)

    def test_operator_roster_repinned_wrong_identity_held(self):
        import json
        from scripts.review_var_manual import verify_bundle
        facts,receipt,raw,prior,source,authorization,evidence,roster=bundle()
        as_json=lambda x:json.dumps(x).encode()
        wrong=as_json({"identities":[["RELIANCE","EQ","INE376G01013"]]})
        with self.assertRaisesRegex(VarValidationError,"roster proof missing"):
            verify_bundle(as_json(facts|{"prior_identities_sha256":sha256(wrong).hexdigest()}),
                as_json(receipt),raw,prior,source,authorization,evidence,wrong,NOW)
        with self.assertRaisesRegex(VarValidationError,"receipt binding"):
            verify_bundle(as_json(facts),as_json(receipt),raw,prior,source,authorization,evidence,wrong,NOW)
