"""active_etf 各投信持股解析測試。執行:/usr/bin/python3 -m unittest discover tests"""
import json
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from unittest import mock
from xml.sax.saxutils import escape

import requests
from curl_cffi.requests import Response as CurlResponse
from curl_cffi.requests.exceptions import HTTPError as CurlHTTPError
from curl_cffi.requests.exceptions import Timeout as CurlTimeout

from sources import active_etf as ae
from sources.active_etf import parse_cathay, parse_ctbc, parse_fuhhwa, parse_kgi

_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _xlsx(rows):
    """用 sharedStrings 組最小 xlsx(格式同復華原始檔:所有格都是字串)。"""
    strings, sheet_rows = [], []
    for r, row in enumerate(rows, 1):
        cells = []
        for v in row:
            strings.append(v)
            cells.append(f'<c t="s"><v>{len(strings) - 1}</v></c>')
        sheet_rows.append(f'<row r="{r}">{"".join(cells)}</row>')
    sst = "".join(f"<si><t>{escape(s)}</t></si>" for s in strings)
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/sharedStrings.xml", f'<sst xmlns="{_NS}">{sst}</sst>')
        z.writestr("xl/worksheets/sheet1.xml",
                   f'<worksheet xmlns="{_NS}"><sheetData>{"".join(sheet_rows)}'
                   f'</sheetData></worksheet>')
    return buf.getvalue()


_HEAD = [
    ["復華台灣未來50主動式ETF基金（證劵代碼：00991A）"],
    ["日期: 2026/12/09"],
    ["基金資產淨值"], ["56,019,253,161"],
    ["基金在外流通單位數"], ["4,648,916,000"],
    ["基金每單位淨值"], ["12.05"],
    ["證券代號", "證券名稱", "股數", "金額", "權重(%)"],
    ["2330", "台灣積體", "4,000,000", "8,480,000,000", "15.138%"],
    ["2890", "永豐金融", "311", "11,196", "0.000%"],
]
_FUT = [
    ["期貨代號", "期貨名稱", "口數", "金額", "權重(%)"],
    ["WTX202612", "115/12台股期貨", "200", "1,544,960,000", "2.760%"],
]


class ParseFuhhwaTest(unittest.TestCase):
    def test_stocks_only(self):
        snap = parse_fuhhwa("00991A", _xlsx(_HEAD))
        self.assertEqual(snap["data_date"], "2026-12-09")
        self.assertEqual(snap["nav"], 12.05)
        self.assertEqual(snap["units"], 4648916000)
        self.assertEqual(snap["total_assets"], 56019253161)
        self.assertEqual([h["code"] for h in snap["holdings"]], ["2330", "2890"])

    def test_futures_section(self):
        """2026-11-25 起股票表後多一段期貨表;表頭列不可被當資料解析。"""
        snap = parse_fuhhwa("00991A", _xlsx(_HEAD + _FUT))
        self.assertEqual(len(snap["holdings"]), 3)
        fut = snap["holdings"][-1]
        self.assertEqual(fut, {"code": "WTX202612", "name": "115/12台股期貨",
                               "shares": 200.0, "amount": 1544960000.0,
                               "weight": 2.76})


class ParseCathayTest(unittest.TestCase):
    ASSETS = {"result": {"preDate": "2026/12/09", "fundNav": "27,870,641,380",
                         "fundOutstandingShares": "2,536,640,000", "fundPerNav": "10.99"}}
    STOCKS = {"result": [{"stockCode": "2330", "stockName": "台積電",
                          "volumn": "1,641,000", "weights": "12.48"}]}
    FUT = {"result": [{"ftNo": "TX", "ftName": "台股期貨", "ntMkval": "2.08",
                       "volumn": "75", "ftDate": "2026/12"}]}

    def test_stocks_and_futures(self):
        snap = parse_cathay("00400A", self.ASSETS, self.STOCKS, self.FUT)
        self.assertEqual(snap["data_date"], "2026-12-09")
        self.assertEqual(snap["total_assets"], 27870641380)
        self.assertEqual(snap["units"], 2536640000)
        s, f = snap["holdings"]
        self.assertEqual((s["code"], s["shares"], s["weight"]), ("2330", 1641000, 12.48))
        self.assertEqual(s["amount"], round(27870641380 * 0.1248))
        self.assertEqual((f["code"], f["name"], f["shares"], f["weight"]),
                         ("TX202612", "2026/12台股期貨", 75, 2.08))

    def test_no_data(self):
        with self.assertRaises(LookupError):
            parse_cathay("00400A", {"result": None}, {}, {})


_KGI = """<span>&#x57FA;&#x91D1;&#x6DE8;&#x8CC7;&#x7522;&#x50F9;&#x503C;(&#x5143;)</span> <span>TWD$18,908,864,616</span>
<span>已發行受益權單位總數</span> <span>2,639,239,000</span>
<span>(2026/12/09)每受益權單位淨資產價值(元)</span> <span>TWD$7.16</span>
<div class="redemption-rest"><h4 class="redemption-rest__sub-title">&#x80A1;&#x7968;</h4>
<table><thead><tr><th>股票代號</th><th>股票名稱</th><th>股數</th><th>權重(%)</th></tr></thead>
<tbody><tr name="content"><td>2330</td><td>&#x53F0;&#x7A4D;&#x96FB;</td><td>1,102,000</td><td>12.36</td></tr>
<tr name="content"><td>6531</td><td>愛普*</td><td>79,000</td><td>0.20</td></tr></tbody></table>
<h4 class="redemption-rest__sub-title">現金</h4><table><tbody><tr><td>X</td><td>Y</td><td>1</td><td>1</td></tr></tbody></table></div>"""


class ParseKgiTest(unittest.TestCase):
    def test_parse(self):
        snap = parse_kgi("00407A", _KGI)
        self.assertEqual(snap["data_date"], "2026-12-09")   # 括號內資料日,非公告日
        self.assertEqual(snap["total_assets"], 18908864616)
        self.assertEqual(snap["units"], 2639239000)
        self.assertEqual(snap["nav"], 7.16)
        self.assertEqual([(h["code"], h["name"], h["shares"]) for h in snap["holdings"]],
                         [("2330", "台積電", 1102000), ("6531", "愛普*", 79000)])

    def test_no_date(self):
        with self.assertRaises(LookupError):
            parse_kgi("00407A", "<html>查無資料</html>")


class ParseCtbcTest(unittest.TestCase):
    DATA = {
        "FundAssets": [{"基金淨資產": "179,405,822,696", "基金在外流通單位數": "27,923,062,000",
                        "資料日期": "2026/12/09", "基金每單位淨值": "6.43"}],
        "FundAssetsDetail": [
            {"Code": "STOCK", "Data": [{"code_": "2330", "name_": "台灣積體電路製造", "ym_": "",
                                        "qty_": "7,892,000.00", "weights_": "9.29",
                                        "amount_": "16,731,040,000.00"}]},
            {"Code": "FUTURE", "Data": [{"code_": "TX", "name_": "臺股期貨", "ym_": "202612",
                                         "qty_": "5,430.00", "weights_": "23.38",
                                         "amount_": "41,945,664,000.00"}]},
            {"Code": "OPTION", "Data": [{"code_": "TXO", "name_": "臺指選擇權", "ym_": "202612",
                                         "qty_": "-8,100.00", "weights_": "-5.18",
                                         "amount_": "1.00"}]},
        ],
    }

    def test_stocks_futures_only(self):
        snap = parse_ctbc("00406A", self.DATA)
        self.assertEqual(snap["data_date"], "2026-12-09")
        self.assertEqual(snap["total_assets"], 179405822696)
        self.assertEqual([(h["code"], h["name"], h["shares"]) for h in snap["holdings"]],
                         [("2330", "台灣積體電路製造", 7892000), ("TX202612", "202612臺股期貨", 5430)])

    def test_no_data(self):
        with self.assertRaises(LookupError):
            parse_ctbc("00406A", {"FundAssets": []})


class FetchRetryTest(unittest.TestCase):
    """fetch 的補抓(替身:不連網、不寫資料庫、時鐘是假的)。"""

    CANCEL = CurlHTTPError("curl: (92) HTTP/2 stream 1 was not closed cleanly", 92)
    TIMEOUT = CurlTimeout("curl: (28) Operation timed out", 28)

    def run_fetch(self, script, cost=1):
        """script: {etf: [每次呼叫的結果]},例外就丟出、其餘或用完視為成功。"""
        self.clock, self.calls, self.sleeps, self.saved = 0.0, [], [], []
        script = {k: list(v) for k, v in script.items()}

        def one(etf, target=None):
            self.calls.append(etf)
            todo = script.get(etf)
            r = todo.pop(0) if todo else None
            self.clock += 30 if isinstance(r, CurlTimeout) else cost
            if r is not None:
                raise r
            return {"etf": etf, "data_date": "2026-12-24", "holdings": [1]}

        def sleep(s):
            self.sleeps.append(s)
            self.clock += s
        out, err = StringIO(), StringIO()
        with mock.patch.object(ae, "_fetch_one", one), \
                mock.patch.object(ae, "_save", lambda c, s: self.saved.append(s["etf"])), \
                mock.patch.object(ae.time, "sleep", sleep), \
                mock.patch.object(ae.time, "monotonic", lambda: self.clock), \
                redirect_stdout(out), redirect_stderr(err):
            failures = ae.fetch(None)
        self.out, self.err = out.getvalue(), err.getvalue()
        return failures

    def assert_quiet(self):
        # 與 smart 體檢 check.py 的 ERR 同字樣
        self.assertNotRegex(self.out + self.err, r"失敗|錯誤|(?:Error|Exception)\b.*:")

    def test_all_ok_unchanged(self):
        self.assertEqual(self.run_fetch({}), [])
        self.assertEqual(self.calls, list(ae.FUNDS))
        self.assertEqual(self.sleeps, [1] * len(ae.FUNDS))
        self.assert_quiet()

    def test_retry_after_full_round_then_ok(self):
        self.assertEqual(self.run_fetch(
            {"00992A": [self.TIMEOUT], "00406A": [self.CANCEL, self.CANCEL]}), [])
        n = len(ae.FUNDS)
        self.assertEqual(self.calls[:n], list(ae.FUNDS))
        self.assertEqual(self.calls[n:], ["00992A", "00406A", "00406A"])
        self.assertEqual(self.sleeps.count(ae.RETRY_WAIT), 2)
        self.assertEqual(sorted(self.saved), sorted(ae.FUNDS))
        self.assert_quiet()

    def test_still_down_reported_once_in_old_format(self):
        self.assertEqual(self.run_fetch({"00406A": [self.CANCEL] * 9}), ["00406A"])
        self.assertEqual(self.calls.count("00406A"), 3)
        self.assertEqual(self.err.splitlines(), [f"[fetch] 00406A: 失敗 — {self.CANCEL}"])

    def test_other_errors_not_retried(self):
        r = CurlResponse()
        r.ok, r.status_code, r.reason = False, 503, "x"
        with self.assertRaises(CurlHTTPError) as cm:
            r.raise_for_status()
        for e in (LookupError("無持股明細"), RuntimeError("改版"), KeyError("nav"),
                  json.JSONDecodeError("x", "", 0), cm.exception,
                  requests.HTTPError("503"), requests.exceptions.JSONDecodeError("x", "", 0)):
            with self.subTest(e=repr(e)):
                self.assertEqual(self.run_fetch({"00992A": [e]}), ["00992A"])
                self.assertEqual(self.calls.count("00992A"), 1)
                self.assertNotIn(ae.RETRY_WAIT, self.sleeps)

    def test_requests_connection_errors_retried(self):
        for e in (requests.ConnectionError("x"), requests.ReadTimeout("x"),
                  requests.exceptions.ChunkedEncodingError("x")):
            self.assertEqual(self.run_fetch({"00981A": [e]}), [])

    def test_parse_error_on_retry_stops(self):
        self.assertEqual(self.run_fetch(
            {"00992A": [self.TIMEOUT, LookupError("無持股明細")]}), ["00992A"])
        self.assertEqual(self.calls.count("00992A"), 2)

    def test_failures_keep_fund_order(self):
        self.assertEqual(self.run_fetch(
            {"00981A": [self.CANCEL] * 9, "00992A": [LookupError("x")]}),
            ["00981A", "00992A"])

    def test_deadline_bounds_total_time(self):
        """任何幾檔持續逾時,總時間都不超過期限加上一檔。"""
        worst = 0
        for n in range(len(ae.FUNDS) + 1):
            down = list(ae.FUNDS)[:n]
            self.assertEqual(self.run_fetch({e: [self.TIMEOUT] * 9 for e in down}), down)
            self.assertEqual(len(self.err.splitlines()), n)
            worst = max(worst, self.clock)
        self.assertLessEqual(worst, ae.RETRY_DEADLINE + ae.RETRY_WAIT + 31)

if __name__ == "__main__":
    unittest.main()
