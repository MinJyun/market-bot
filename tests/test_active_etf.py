"""active_etf 復華 Excel 解析測試。執行:/usr/bin/python3 -m unittest discover tests"""
import unittest
import zipfile
from io import BytesIO
from xml.sax.saxutils import escape

from sources.active_etf import parse_fuhhwa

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


if __name__ == "__main__":
    unittest.main()
