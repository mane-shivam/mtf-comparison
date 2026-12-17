"""Synthetic Kotak and Rupeezy tax P&L workbooks for the e2e tests: the same layout as the real statements
(checked against both brokers' Dec 2026 downloads), with made-up trades and no personal details.
Run: python3 e2e/fixtures/make_taxpnl.py"""

from pathlib import Path

import openpyxl

HERE = Path(__file__).resolve().parent


def kotak():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Tax P&L"
    ws.append([])
    ws.append(["Client Name", "TEST USER", None, "Taxable P&L", "0"])
    ws.append(["Client Code", "TEST1", None, "Total Charges", "0"])
    ws.append(["Transaction Period", "From : 2026-04-01 To : 2027-03-31"])
    ws.append([])
    ws.append([])
    ws.append([])
    top = ["Script Name", "Security Type", "ISIN", "Acquisition type", "Sell type", "Buy Date", "Buy Price Per Unit",
           "Buy Amt. (A)", "Sell Date", "Sell Price Per Unit", "Sell Amt. (B)", "FMV per Unit as on 31st Jan. 2018",
           "FMV as on 31st Jan. 2018", "Qty.", "Tax P&L (Including all charges excluding STT)", None, None, None,
           "Charges"] + [None] * 10 + ["Net P&L (T-S)\n(After deducting all charges)", "Gross P&L (T+(C+D+E))\n(Before deducting all charges)"]
    sub = [None] * 14 + ["Intraday", "Short Term", "Long Term", "Total\n(T = B - A)", "Buy GST", "Buy Brokerage", "Buy Misc.",
                         "Buy STT/CTT", "Buy Total", "Sell GST", "Sell Brokerage", "Sell Misc.", "Sell STT/CTT", "Sell Total",
                         "Total Charges"]
    ws.append(top)
    ws.append(sub)
    ws.append(["Equity"])

    def row(name, isin, bdate, sdate, qty, buy, sell, bch, bstt, sch, sstt):
        buy_amt = qty * buy + bch  # all buy charges but STT
        sell_amt = qty * sell - sch
        tot = sell_amt - buy_amt
        charges = bch + bstt + sch + sstt
        return [name, "EQUITY STOCK", isin + "   ", "On-market", "On-market", bdate, buy_amt / qty, buy_amt, sdate,
                sell_amt / qty, sell_amt, 0, 0, qty, 0, tot, 0, tot, 0, 0, bch, bstt, bch + bstt, 0, 0, sch, sstt,
                sch + sstt, charges, tot - bstt - sstt, (sell - buy) * qty]

    # CDSL: 300 bought 10 Nov at 1,300, sold 20 Nov at 1,450. HDFC Bank: an intraday trade.
    ws.append(row("Central Depository Services (India) Ltd", "INE736A01011", "10/11/2026", "20/11/2026", 300, 1300, 1450, 200, 390, 150, 435))
    ws.append(row("HDFC Bank Ltd", "INE040A01034", "18/11/2026", "18/11/2026", 10, 800, 810, 5, 0, 5, 2))
    ws.append(["Equity Total"])
    ws.append(["Derivatives"])
    ws.append(["NIFTY 01Dec26 PE 25900", "OPTIDX", "On-Market", 195.1, 38053.34, 204.8, 39945.95, "-", "-", 195])
    ws.append(["Derivatives Total"])
    ws.append(["Grand Total"])
    wb.save(HERE / "kotak-taxpnl.xlsx")


def rupeezy():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Equity PNL"
    ex = wb.create_sheet("Equity Trade Exits")
    for r in (["Test Broker"], ["Client Code", "TEST2"], ["Report Date", "2026-04-01 to 2026-12-17"]):
        ex.append(r)
    head = ["Symbol", "Buy Date", "Sell Date", "Qty", "Buy Price", "FMV", "Cost of Acquisition", "Buy Value", "Sell Price",
            "Sell Value", "Holding Days", "Gross PnL", "Buy Corporate Action", "Sell Corporate Action", "Brokerage (a)",
            "SEBI Turnover Fees (b)", "Exchange Transaction Charges (c)", "Central GST (9% of a+b+c)", "State GST (9% of a+b+c)",
            "Integrated GST", "Clearing Charges", "Securities Transaction Tax", "Stamp Duty", "IPFT"]

    def exit_(sym, b, s, q, bp, sp, days):
        return [sym, b, s, q, bp, "-", "-", q * bp, sp, q * sp, days, q * (sp - bp), "-", "-", 1.0, 0.1, 0.5, 0, 0, 0.3, 0, 2.0, 0.2, 0]

    ex.append(["Intraday"])
    ex.append(head)
    ex.append(exit_("BAJAJHCARE", "2026-12-16", "2026-12-16", 14, 434, 480, 0))  # one trade, split into parts
    ex.append(exit_("BAJAJHCARE", "2026-12-16", "2026-12-16", 6, 434, 480, 0))
    ex.append(["Intraday Total", 920])
    ex.append(["Short Term (STCG)"])
    ex.append(head)
    ex.append(exit_("ENTERO", "2026-11-10", "2026-11-24", 50, 2000, 2100, 14))
    ex.append(["Short Term (STCG) Total", 5000])
    ex.append(["Grand Total", 5920])
    wb.create_sheet("FO PNL").append(["SUNPHARMA", "23/11/2026", "FUTSTK"])
    wb.save(HERE / "rupeezy-taxpnl.xlsx")


if __name__ == "__main__":
    kotak()
    rupeezy()
