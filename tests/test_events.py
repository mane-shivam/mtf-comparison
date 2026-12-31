from scrapers import events


def test_parse_ban():
    ban = events.parse_ban("Securities in Ban For Trade Date 08-NOV-2026:\n1,KAYNES\n2,ABC\n")
    assert ban == {"date": "2026-11-08", "symbols": ["KAYNES", "ABC"]}
    assert events.parse_ban("Securities in Ban For Trade Date 09-NOV-2026:\n")["symbols"] == []


def test_meeting_title():
    assert events.meeting_title("Financial Results/Dividend", "") == "Results · Dividend"
    assert events.meeting_title("Board Meeting Intimation", "to consider the Unaudited Financial results") == "Results"
    assert events.meeting_title("Other business matters", "") == "Board meeting"


def test_parse_board_keeps_informative_row_and_readable_link():
    rows = [
        {"bm_symbol": "ABB", "bm_date": "13-Nov-2026", "bm_purpose": "Board Meeting Intimation", "bm_desc": "meeting",
         "attachment": "https://x/a.xml", "ixbrl": "https://x/a.html"},
        {"bm_symbol": "ABB", "bm_date": "13-Nov-2026", "bm_purpose": "Financial Results", "bm_desc": "results",
         "attachment": "https://x/b.pdf", "ixbrl": None},
    ]
    out = events.parse_board(rows)
    assert len(out) == 1
    assert out[0]["title"] == "Results" and out[0]["link"] == "https://x/b.pdf" and out[0]["date"] == "2026-11-13"


def test_parse_actions():
    out = events.parse_actions([
        {"symbol": "ITC", "exDate": "12-Nov-2026", "subject": "Interim Dividend - Rs 3 Per Share"},
        {"symbol": "XYZ", "exDate": "14-Nov-2026", "subject": "Face Value Split (Sub-Division) - From Rs 10/- To Re 1/-"},
        {"symbol": "BAD", "exDate": "-", "subject": "Dividend"},
    ])
    assert [(e["symbol"], e["title"], e["date"]) for e in out] == [("ITC", "Ex-dividend", "2026-11-12"), ("XYZ", "Split", "2026-11-14")]
    assert out[0]["link"].endswith("symbol=ITC")


def test_parse_announcements_keeps_risky_categories_only():
    rows = [
        {"symbol": "AAA", "an_dt": "07-Nov-2026 23:28:04", "desc": "Credit Rating", "attchmntText": "AAA rating",
         "attchmntFile": "https://x/a.pdf"},
        {"symbol": "BBB", "an_dt": "06-Nov-2026 10:00:00", "desc": "Resignation of Statutory Auditor", "attchmntText": "",
         "attchmntFile": ""},
        {"symbol": "CCC", "an_dt": "06-Nov-2026 10:00:00", "desc": "Copy of Newspaper Publication"},
    ]
    out = {e["symbol"]: e for e in events.parse_announcements(rows)}
    assert set(out) == {"AAA", "BBB"}
    assert out["AAA"]["level"] == "watch" and out["AAA"]["link"] == "https://x/a.pdf" and out["AAA"]["date"] == "2026-11-07"
    assert out["BBB"]["level"] == "alert" and out["BBB"]["title"] == "Auditor resigned"
    assert out["BBB"]["link"].endswith("symbol=BBB")


def test_parse_sec_list():
    text = "Symbol,Series,Security Name,Band,Remarks\nAAA,EQ,A,20,-\nBBB,EQ,B,5,-\nCCC,BE,C,2,-\nDDD,SM,D,5,-\nEEE,EQ,E,No Band,-\n"
    assert events.parse_sec_list(text) == {"BBB": {"band": 5, "series": "EQ"}, "CCC": {"band": 2, "series": "BE"}}


def test_licence_category_is_not_a_confirmed_suspension():
    for detail, expected in [
        ("Grant of Environmental Clearance for proposed plant", events.ENV_VERIFY),
        ("", events.LICENCE_VERIFY),
        ("Grant of environmental clearance but cancellation is pending", events.LICENCE_VERIFY),
        ("No grant of environmental clearance", events.LICENCE_VERIFY),
        ("Licence was suspended", events.LICENCE_VERIFY),
    ]:
        row = {"symbol": "GPIL", "an_dt": "31-Dec-2026 16:49:54",
               "desc": "Suspension of key licenses", "attchmntText": detail, "attchmntFile": events.GPIL_EC_LINK}
        e, = events.parse_announcements([row])
        assert (e["title"], e["level"], e["link"]) == (expected, "watch", events.GPIL_EC_LINK)


def test_legacy_gpil_correction_exact_source_only():
    old = {"symbol": "GPIL", "date": "2026-12-31", "kind": "news", "title": "Licence suspended",
           "level": "alert", "detail": "Grant of Environmental Clearance for proposed plant",
           "link": events.GPIL_EC_LINK}
    fixed = events.correct_legacy_licence_event(old)
    assert fixed == {**old, "title": events.ENV_VERIFY, "level": "watch"}
    assert events.correct_legacy_licence_event(fixed) == fixed
    other = {**old, "link": "https://example.test/other.pdf"}
    assert events.correct_legacy_licence_event(other) == other


def test_legacy_faze_pli_correction_exact_source_only():
    old = {"symbol": "FAZE3Q", "date": "2026-12-31", "kind": "news", "title": "Licence suspended",
           "level": "alert", "detail": "Application for Migration to Round-4 under Production Linked Incentive (PLI) Scheme of Government of India",
           "link": events.FAZE_PLI_LINK}
    fixed = events.correct_legacy_licence_event(old)
    assert fixed == {**old, "title": events.LICENCE_VERIFY, "level": "watch"}
    assert events.correct_legacy_licence_event(fixed) == fixed
    for other in [{**old, "link": "https://example.test/other.pdf"},
                  {**old, "symbol": "GPIL"}, {**old, "date": "2027-01-01"}]:
        assert events.correct_legacy_licence_event(other) == other
    row = {"symbol": "FAZE3Q", "an_dt": "31-Dec-2026 17:12:09",
           "desc": "Suspension of key licenses", "attchmntText": old["detail"], "attchmntFile": events.FAZE_PLI_LINK}
    parsed, = events.parse_announcements([row])
    assert (parsed["title"], parsed["level"], parsed["link"]) == (events.LICENCE_VERIFY, "watch", events.FAZE_PLI_LINK)


def test_financial_results_clarification_is_neutral_and_preserves_source():
    text = ("The Exchange has sought clarification from Ansal Properties & Infrastructure "
            "Limited for the quarter ended 30-Sep-2026 with respect to Regulation 33 of the "
            "SEBI (Listing Obligations and Disclosure Requirements) Regulations, 2015. On basis o")
    for desc in ("Reply to Clarification- Financial results", "Financial Results"):
        row = {"symbol": "ANSALAPI", "an_dt": "31-Dec-2026 18:00:00",
               "desc": desc, "attchmntText": text, "attchmntFile": "-"}
        event, = events.parse_results_out([row])
        assert event == {"symbol": "ANSALAPI", "date": "2026-12-31", "kind": "news",
                         "title": "Financial-results clarification — verify", "level": "watch",
                         "detail": text[:240], "link": "-"}


def test_results_and_clarification_same_day_do_not_hide_each_other():
    result = {"symbol": "AAA", "an_dt": "31-Dec-2026 18:00:00",
              "desc": "Financial Results", "attchmntText": "Board approved unaudited financial results.",
              "attchmntFile": "https://example.test/results.pdf"}
    request = {**result, "desc": "Financial Results",
               "attchmntText": "The Exchange had requested clarification from the Company.",
               "attchmntFile": "https://example.test/clarification.pdf"}
    for rows in ([request, result, request, result], [result, request, result, request]):
        out = events.parse_results_out(rows)
        assert len(out) == 2
        assert {e["kind"] for e in out} == {"news", "result"}
        assert {e["link"] for e in out} == {result["attchmntFile"], request["attchmntFile"]}


def test_results_with_non_exchange_clarification_are_not_misclassified():
    row = {"symbol": "AAA", "an_dt": "31-Dec-2026 18:00:00", "desc": "Financial Results",
           "attchmntText": "Board approved results with clarification of an accounting policy.",
           "attchmntFile": "https://example.test/results.pdf"}
    event, = events.parse_results_out([row])
    assert event["kind"] == "result" and event["title"] == "Results out" and "level" not in event
    assert events.parse_results_out([{**row, "desc": "Other business",
                                     "attchmntText": "The Exchange sought clarification"}]) == []


def _osia_window_row():
    return {"symbol": "OSIAHYPER", "an_dt": "31-Dec-2026 19:47:05",
            "desc": "Corporate Insolvency Resolution Process",
            "attchmntText": events.OSIA_WINDOW_DETAIL, "attchmntFile": events.OSIA_WINDOW_LINK}


def test_reviewed_osia_window_exact_identity_and_content_only():
    base = _osia_window_row()
    for detail in (events.OSIA_WINDOW_DETAIL, "  " + events.OSIA_WINDOW_DETAIL.upper() + "  "):
        event, = events.parse_announcements([{**base, "attchmntText": detail}])
        assert event == {"symbol": "OSIAHYPER", "date": "2026-12-31", "kind": "news",
                         "title": events.CIRP_TRADING_WINDOW_VERIFY, "level": "watch",
                         "detail": " ".join(detail.split()), "link": events.OSIA_WINDOW_LINK}
    for changed in ({"symbol": "OTHER"}, {"an_dt": "01-Jan-2027 19:47:05"},
                    {"attchmntFile": "https://example.test/other.pdf"},
                    {"attchmntText": "Trading window closure, company in CIRP"},
                    {"attchmntText": ""}, {"attchmntFile": ""}):
        event, = events.parse_announcements([{**base, **changed}])
        assert event["title"] == "Insolvency (CIRP)" and event["level"] == "alert"


def test_all_additional_material_clauses_stay_alert_without_denylist():
    base = _osia_window_row()
    for clause in (" CIRP extended by 90 days.", " Resolution plan approved.",
                   " Resolution professional replaced.", " Insolvency terminated.",
                   " Withdrawal allowed.", " IAA order received.", " NCLAT order received.",
                   " NCLT admission order.", " Outcome of CoC meeting.",
                   " Further material change disclosed.", " Any unknown additional clause."):
        event, = events.parse_announcements([{**base, "attchmntText": events.OSIA_WINDOW_DETAIL + clause}])
        assert event["title"] == "Insolvency (CIRP)" and event["level"] == "alert"


def test_osia_window_and_material_update_same_day_both_survive():
    window = _osia_window_row()
    material = {**window, "attchmntText": "CIRP extended 90 days by NCLT",
                "attchmntFile": "https://example.test/cirp.pdf"}
    for rows in ([window, material, window], [material, window, material]):
        output = events.parse_announcements(rows)
        assert len(output) == 2
        assert {e["level"] for e in output} == {"watch", "alert"}
        assert {e["link"] for e in output} == {window["attchmntFile"], material["attchmntFile"]}


def test_osia_guard_does_not_modify_other_announcement_classes():
    event, = events.parse_announcements([{**_osia_window_row(), "desc": "Credit Rating"}])
    assert event["title"] == "Credit rating update" and event["level"] == "watch"


def test_osia_exact_category_no_extension_or_alternate_spelling():
    base = _osia_window_row()
    for desc in ("Corporate Insolvency Resolution Process",
                 "  CORPORATE  INSOLVENCY  RESOLUTION  PROCESS  "):
        event, = events.parse_announcements([{**base, "desc": desc}])
        assert event["title"] == events.CIRP_TRADING_WINDOW_VERIFY and event["level"] == "watch"
    for desc in ("Corporate Insolvency Resolution Process - Resolution Professional replacement",
                 "Corporate Insolvency Resolution Process: extended by 90 days",
                 "Corporate Insolvency Resolution Process / approval of resolution plan",
                 "Corporate Insolvency Resolution Process - NCLT order",
                 "Corporate Insolvency Resolution Process withdrawal",
                 "Corporate Insolvency Resolution Process update",
                 "Insolvency"):
        event, = events.parse_announcements([{**base, "desc": desc}])
        assert event["title"] == "Insolvency (CIRP)" and event["level"] == "alert"
