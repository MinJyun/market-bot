"""期交所開放資料的抓取與顯示測試(不連網、記憶體資料庫)。
執行:/usr/bin/python3 -m unittest discover tests"""
import datetime as dt
import json
import sqlite3
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from core import dashboard, finmind, store, taifex, tw_calendar
from sources import (active_etf, fut_night, futures_traders, macro,
                     market_index, options_traders, pc_ratio)

SOURCES = (futures_traders, options_traders, pc_ratio, fut_night)
WHO = ("自營商", "投信", "外資及陸資")


def fake_date(iso):
    class D(dt.date):
        @classmethod
        def today(cls):
            return cls.fromisoformat(iso)
    return D


def payload(d, base=100):
    """資料日 d 的一整組開放資料回應(只含用得到的契約)。"""
    d = d.replace("-", "")

    def inst(name, **kw):
        return [{"Date": d, "ContractCode": name, "Item": w, **kw,
                 "TradingVolume(Net)": str(base + i), "OpenInterest(Net)": str(-base - i)}
                for i, w in enumerate(WHO)]

    def lt(**kw):
        return [{"Date": d, "SettlementMonth": m, "TypeOfTraders": t, **kw,
                 "Top5Buy": "5", "Top5Sell": "3", "Top10Buy": "9", "Top10Sell": "4",
                 "OIOfMarket": str(base)} for m in ("202701", "999912") for t in "01"]

    def fut(month, session, settle, last="38000", vol="10"):
        return {"Date": d, "Contract": "TX", "ContractMonth(Week)": month,
                "Open": last, "High": last, "Low": last, "Last": last, "Change": "5",
                "%": "0.01%", "Volume": vol, "SettlementPrice": settle,
                "OpenInterest": "-" if session == "盤後" else "7",
                "TradingSession": session}
    pre = "MarketDataOfMajorInstitutionalTradersDetailsOf"
    return {
        "OpenInterestOfLargeTradersFutures":
            lt(Contract="TX") + lt(Contract="TE") + lt(Contract="TF"),
        "OpenInterestOfLargeTradersOptions":
            lt(Contract="TXO", CallPut="買權") + lt(Contract="TXO", CallPut="賣權"),
        pre + "FuturesContractsBytheDate":
            inst("臺股期貨") + inst("電子期貨") + inst("金融期貨"),
        pre + "OptionsContractsBytheDate": inst("臺指選擇權"),
        pre + "CallsAndPutsBytheDate":
            inst("臺指選擇權", CallPut="CALL") + inst("臺指選擇權", CallPut="PUT"),
        "PutCallRatio": [{"Date": d, "PutVolume": "1", "CallVolume": "2",
                          "PutCallVolumeRatio%": "50", "PutOI": "3", "CallOI": "4",
                          "PutCallOIRatio%": "75"}],
        "DailyForeignExchangeRates": [{"Date": d, "USD/NTD": "32.5", "USD/JPY": "160"}],
        "DailyMarketReportFut": [
            fut("202701", "一般", "38010", vol="99"), fut("202702", "一般", "38110"),
            fut("202701", "盤後", "NULL", vol="88"), fut("202702", "盤後", "NULL"),
            fut("202712", "盤後", "NULL", last="-", vol="0")],
    }


def fake_datetime(iso, hour):
    class D(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(f"{iso}T{hour:02d}:10:00")
    return D


class Resp:
    def __init__(self, status=200, content=b"", headers=None):
        self.status_code, self.content, self.headers = status, content, headers or {}

    def json(self):
        return json.loads(self.content)


EMPTY = Resp(content=b'{"msg":"success","status":200,"data":[]}')


class Base(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        for m in (*SOURCES, macro, market_index, tw_calendar):
            m.init(self.conn)
        # 12-25(五)休市;證交所 12-23、12-24 有收盤
        self.conn.execute("INSERT INTO tw_holidays VALUES ('2026-12-25','行憲紀念日','放假',1)")
        self.close("2026-12-23", "2026-12-24")
        self.urls = []
        for p in (mock.patch.object(store, "save_raw"),
                  mock.patch.object(store, "PARTIAL", []),
                  mock.patch.object(store, "UNAVAILABLE", []),
                  mock.patch.object(taifex, "_cache", {}),
                  mock.patch.object(finmind, "_token", lambda: "TOKEN-SECRET"),
                  mock.patch.object(finmind.time, "sleep"),
                  mock.patch.object(finmind.requests, "get",
                                    lambda *a, **k: self.finmind(*a, **k))):
            p.start()
            self.addCleanup(p.stop)

    def close(self, *days):
        self.conn.executemany("INSERT INTO market_index (data_date, close) VALUES (?,1)",
                              [(d,) for d in days])

    def finmind(self, url, params, **kw):
        """FinMind 的回應;預設什麼都沒有(還沒公布),test_finmind.py 會換掉。"""
        return EMPTY

    def at(self, today, hour=8):
        """把所有用到的 date.today() 換成 today,時刻換成 hour 點。"""
        for target in ("core.finmind.datetime", "sources.fut_night.datetime"):
            p = mock.patch(target, fake_datetime(today, hour))
            p.start()
            self.addCleanup(p.stop)
        D = fake_date(today)
        for target in ("datetime.date", "core.taifex.date", "core.dashboard.date",
                       "sources.fut_night.date", "core.finmind.date"):
            p = mock.patch(target, D)
            p.start()
            self.addCleanup(p.stop)

    def fetch(self, reply, sources=SOURCES):
        """reply:{端點: 列} 或 Resp。回傳 {來源: fetch 回傳值},輸出放 self.out。"""
        taifex._cache.clear()
        finmind._cache.clear()
        finmind._denied.clear()
        finmind._down, finmind._anonymous = None, False

        def request(method, url, **kw):
            self.urls.append(url)
            if isinstance(reply, Resp):
                return reply
            return Resp(content=json.dumps(reply[url[len(taifex.API):]]).encode())
        out = StringIO()
        with mock.patch.object(taifex.requests, "request", request), redirect_stdout(out):
            got = {m.NAME: m.fetch(self.conn) for m in sources}
        self.out = out.getvalue()
        return got

    def dates(self, table):
        return [r[0] for r in self.conn.execute(
            f"SELECT DISTINCT data_date FROM {table} ORDER BY 1")]


TABLES = ("futures_lt", "futures_inst", "fut_price", "fut_month_oi", "options_lt",
          "options_inst", "options_inst_cp", "pc_ratio", "fut_night", "fut_night_month")


class FetchTest(Base):
    def test_normal(self):
        self.at("2026-12-25")
        self.assertEqual(self.fetch(payload("2026-12-24")), {m.NAME: [] for m in SOURCES})
        self.assertNotIn("失敗", self.out)
        for t in TABLES:
            self.assertEqual(self.dates(t), ["2026-12-24"], t)
        self.assertEqual(self.conn.execute(
            "SELECT foreign_net, trust_net, dealer_net, foreign_trade, trust_trade, "
            "dealer_trade FROM futures_inst WHERE contract='台指期'").fetchone(),
            (-102, -101, -100, 102, 101, 100))
        self.assertEqual(self.conn.execute(
            "SELECT buy5, buy10, sell5, sell10, buy5_all, oi FROM options_lt "
            "WHERE contract='臺指Put'").fetchone(), (5, 9, 3, 4, 5, 100))
        self.assertEqual(self.conn.execute("SELECT * FROM fut_price").fetchone(),
                         ("2026-12-24", "202701", 38000, 38010, 38110))
        self.assertEqual(self.conn.execute("SELECT month, volume FROM fut_night").fetchone(),
                         ("202701", 88))
        # 只連開放資料;同一端點一輪只抓一次
        self.assertTrue(all(u.startswith("https://openapi.taifex.com.tw/v1/") for u in self.urls))
        self.assertEqual(len(self.urls), len(set(self.urls)))

    def test_night_inst_not_provided(self):
        """夜盤法人官方沒有、FinMind 等級不足:不算失敗、不寫任何代替數字。"""
        self.at("2026-12-25")
        self.finmind = lambda url, params, **kw: (
            Resp(400, b'{"msg":"Your level is register. ","status":400}')
            if params["dataset"] in finmind.PAID else EMPTY)
        self.assertEqual(self.fetch(payload("2026-12-24"))["fut_night"], [])
        self.assertEqual(store.UNAVAILABLE, ["fut_night/期貨法人", "fut_night/選擇權法人"])
        self.assertEqual(store.PARTIAL, [])
        self.assertIn("官方沒有提供", self.out)
        self.assertEqual(self.dates("fut_night_inst") + self.dates("fut_night_opt"), [])

    def test_refused(self):
        self.at("2026-12-25")
        for r in (Resp(403), Resp(403, headers={"cf-mitigated": "challenge"})):
            got = self.fetch(r)
            self.assertEqual(got, {m.NAME: [m.NAME] for m in SOURCES})
            self.assertEqual(self.out.count("失敗 — 網站拒絕（403）"), 8)
            self.assertNotRegex(self.out, "解析|改版")

    def test_web_pages_never_requested_directly(self):
        """www.taifex.com.tw 不再用程式直接連:backfill 不送出任何請求。"""
        for m in (futures_traders, options_traders, pc_ratio):
            calls, out = [], StringIO()
            with mock.patch.object(taifex.requests, "request",
                                   lambda *a, **k: calls.append(a) or Resp(403)), \
                    redirect_stdout(out):
                m.backfill(self.conn, 40)
            self.assertEqual(calls, [], m.NAME)
            self.assertIn("不再用程式直接連線", out.getvalue())

    def test_no_disguise(self):
        """不帶偽裝的瀏覽器標頭或 cookie。"""
        seen = []
        with mock.patch.object(taifex.requests, "request",
                               lambda *a, **k: seen.append(k) or Resp(content=b"[{\"Date\":\"20261224\"}]")):
            taifex.openapi("PutCallRatio")
        for k in seen:
            self.assertNotIn("cookies", k)
            self.assertFalse({"User-Agent", "Cookie", "Referer"} & set(k.get("headers") or {}))

    def test_bad_content(self):
        for body, msg in ((b"\xef\xbb\xbf\xe6\x97\xa5\xe6\x9c\x9f,a", "不是 JSON"),
                          (b"<html>", "不是 JSON"), (b"[]", "沒有內容")):
            with mock.patch.object(taifex.requests, "request",
                                   lambda *a, **k: Resp(content=body)):
                with self.assertRaisesRegex(RuntimeError, msg):
                    taifex.openapi("PutCallRatio")
        with mock.patch.object(taifex.requests, "request", lambda *a, **k: Resp(
                content=b"\xef\xbb\xbf[{\"Date\":\"20261224\"}]")):   # 帶 BOM 的 JSON
            self.assertEqual(taifex.openapi("PutCallRatio"), [{"Date": "2026-12-24"}])

    def test_missing_party_writes_nothing(self):
        self.at("2026-12-25")
        p = payload("2026-12-24")
        for k in p:
            if "Institutional" in k:
                p[k] = [x for x in p[k] if x["Item"] != "外資及陸資"]
        self.fetch(p)
        self.assertIn("futures_traders/三大法人", store.PARTIAL)
        self.assertEqual(self.dates("futures_inst") + self.dates("options_inst")
                         + self.dates("options_inst_cp"), [])

    def test_settlement_day(self):
        """結算日到期月份沒有結算價 → 以收盤近似;其他日子缺結算價則算失敗。"""
        self.close("2027-01-20")
        self.at("2027-01-21")
        for blank in ("0", "NULL", "-"):
            self.conn.execute("DELETE FROM fut_month_oi")
            p = payload("2027-01-20")
            p["DailyMarketReportFut"][0]["SettlementPrice"] = blank
            self.assertEqual(self.fetch(p)["futures_traders"], [])
            self.assertEqual(self.conn.execute(
                "SELECT settle FROM fut_month_oi WHERE month='202701'").fetchone(), (38000,))
        p = payload("2026-12-24")
        p["DailyMarketReportFut"][0]["SettlementPrice"] = "NULL"
        self.fetch(p)
        self.assertIn("沒有結算價", self.out)
        self.assertNotIn("2026-12-24", self.dates("fut_price"))


class StaleTest(Base):
    def test_old_data_keeps_its_own_date(self):
        """抓到更舊的資料:寫在自己的日期、不動較新的列,並記為失敗。"""
        self.at("2026-12-25")
        self.fetch(payload("2026-12-24", base=500))
        before = {t: self.conn.execute(
            f"SELECT * FROM {t} WHERE data_date='2026-12-24'").fetchall() for t in TABLES}
        self.fetch(payload("2026-12-23", base=1))
        for t in TABLES:
            self.assertEqual(self.conn.execute(
                f"SELECT * FROM {t} WHERE data_date='2026-12-24'").fetchall(), before[t], t)
        self.assertIn("futures_traders/三大法人", store.PARTIAL)
        self.assertIn("開放資料停在 2026-12-23,應有 2026-12-24", self.out)

    def test_weekday_slots(self):
        """12-29(二):開放資料整天都是 12-28。早上證交所還沒收盤,下午起已有 12-29。"""
        self.close("2026-12-28")
        self.at("2026-12-29")
        for slot, traded in (("08:10", 0), ("08:40", 0), ("15:10", 1), ("15:30", 0),
                             ("16:15", 0), ("18:00", 0), ("21:30", 0)):
            if traded:
                self.close("2026-12-29")
            lag = "2026-12-29" in self.dates("market_index")
            self.at("2026-12-29", int(slot[:2]))
            with self.subTest(slot):
                got = self.fetch(payload("2026-12-28"))
                self.assertEqual(got, {m.NAME: [] for m in SOURCES})   # 正常落後不算失敗
                # FinMind 整天都沒有當日資料:21 點以前不算失敗,21:30 起才算
                self.assertEqual(bool(store.PARTIAL), slot == "21:30")
                for t in TABLES:
                    self.assertEqual(self.dates(t), ["2026-12-28"], t)
                self.assertEqual(dashboard.chips_pre_missing(self.conn), ["期貨法人", "選擇權法人"])
                for m in (futures_traders, options_traders, pc_ratio):
                    text, _ = m.build_message(self.conn)
                    self.assertIn("12/28", text.splitlines()[0])
                    self.assertEqual("※ 12/28 的資料" in text, lag, m.NAME)
                html = (dashboard._sec_futures(self.conn) + dashboard._sec_options(self.conn)
                        + dashboard._sec_pc(self.conn))
                self.assertEqual(html.count("※ 12/28 的資料"), 3 if lag else 0)
                self.assertEqual("今日交易" in html, not lag)
                self.assertEqual("12/28交易" in html, lag)
                self.assertIn("官方沒有提供夜盤法人", html)

    def test_after_typhoon(self):
        """12-28 臨時停市(日曆查不到、證交所沒收盤):12-29 早上資料停在 12-24 是正常的。"""
        self.at("2026-12-29")
        self.assertEqual(self.fetch(payload("2026-12-24"))["futures_traders"], [])


class MorningTest(Base):
    def morning(self, today):
        self.at(today)
        text, sig = fut_night.build_message(self.conn)
        return text, sig, dashboard._sec_night(self.conn, sig["date"])

    def test_yesterdays_night_not_shown_as_todays(self):
        self.close("2026-12-28")
        self.at("2026-12-29")
        self.fetch(payload("2026-12-28"))
        text, sig, html = self.morning("2026-12-29")
        for s in (text, html):
            self.assertIn("12/29", s)
            self.assertIn(fut_night.NO_QUOTE, s)
            self.assertNotIn("38,000", s)
        self.assertIn(fut_night.NO_INST, text)
        self.assertIn("期貨沒有資料:", html)
        self.assertEqual(sig, {"date": "2026-12-29", "quote": 0, "inst": 0, "opt": 0})

    def test_saturday_expects_next_trading_day(self):
        text, _, _ = self.morning("2026-12-19")
        self.assertIn("12/21", text)

    def test_quote_without_inst(self):
        """行情有、法人沒有:數字照出,法人標無資料。"""
        self.close("2026-12-28")
        self.at("2026-12-29")
        self.fetch(payload("2026-12-29"))
        text, _, html = self.morning("2026-12-29")
        for s in (text, html):
            self.assertIn("38,000", s)
            self.assertNotIn(fut_night.NO_QUOTE, s)
        self.assertIn(fut_night.NO_INST, text)
        self.assertNotIn(fut_night.NO_INST, html)
        self.assertIn("期貨沒有資料:", html)

    def test_image_still_rendered(self):
        self.conn.execute("CREATE TABLE IF NOT EXISTS fedwatch (data_date, meeting_date)")
        self.conn.executemany("INSERT INTO macro VALUES (?,?,?)",
                              [("2026-12-28", "USDTWD", 32.5), ("2026-12-28", "SPX", 7000)])
        self.at("2026-12-29")
        with mock.patch.object(dashboard, "_screenshot", lambda body, name, root: (body, root)), \
                mock.patch.object(dashboard, "_fedwatch_block", lambda c: ""):
            (body, root), dd = dashboard.render_night(self.conn)
        self.assertIn("S&P500", body)
        self.assertIn("期貨沒有資料:", body)
        self.assertEqual((root, dd), (dashboard.PRIVATE, "2026-12-29"))


class FxTest(Base):
    def test_fx(self):
        self.at("2026-12-25")
        with mock.patch.object(macro, "YAHOO_SERIES", []):
            self.fetch(payload("2026-12-24"), [macro])
            self.assertEqual(self.conn.execute("SELECT * FROM macro ORDER BY symbol").fetchall(),
                             [("2026-12-24", "USDJPY", 160), ("2026-12-24", "USDTWD", 32.5)])
            self.fetch(Resp(403), [macro])
        self.assertIn("macro/匯率: 失敗 — 網站拒絕（403）", self.out)


class KgiMaintenanceTest(unittest.TestCase):
    def test_message(self):
        page = "<p>本公司將於2026年12月25日進行系統安全性更新。官網瀏覽、登入等服務將暫停使用。</p>"
        with self.assertRaisesRegex(LookupError, "官網維護中"):
            active_etf.parse_kgi("00407A", page)


if __name__ == "__main__":
    unittest.main()
