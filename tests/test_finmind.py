"""FinMind 當日資料、退回官方、先行版發送規則的測試(不連網、記憶體資料庫)。
執行:/usr/bin/python3 -W ignore -m unittest tests.test_finmind

付費資料集(夜盤三大法人、大額交易人)只能用照官方文件欄位做的假資料測,未以真實回應驗過。
"""
import json
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

import main
from core import dashboard, finmind, store
from sources import fut_night, futures_traders, options_traders, pc_ratio
from tests import test_taifex_openapi as base
from tests.test_taifex_openapi import SOURCES, Resp, fake_datetime, payload

D0, D1, D2 = "2026-12-24", "2026-12-28", "2026-12-29"      # 官方最新、當日、次一交易日
WHO = ("自營商", "投信", "外資")
NIGHT_F = "TaiwanFuturesInstitutionalInvestorsAfterHours"
NIGHT_O = "TaiwanOptionInstitutionalInvestorsAfterHours"
LT_F, LT_O = "TaiwanFuturesOpenInterestLargeTraders", "TaiwanOptionOpenInterestLargeTraders"
DAY_TABLES = ("futures_inst", "fut_price", "fut_month_oi", "options_inst",
              "options_inst_cp", "pc_ratio")


def fm_data(day=D1, night=D1):
    """FinMind 各資料集的列。外資/投信/自營 未平倉淨 = 900/90/9,交易淨 = 300/30/3。"""
    def inst(oi=True, **kw):
        out = []
        for w, n in zip(WHO, (1, 10, 100)):
            x = {"date": day if oi else night, "institutional_investors": w, **kw,
                 "long_deal_volume": 5 * n, "short_deal_volume": 2 * n}
            if oi:
                x.update(long_open_interest_balance_volume=10 * n,
                         short_open_interest_balance_volume=n)
            out.append(x)
        return out

    def fut(month, session, settle, oi, vol, d=day):
        return {"date": d, "futures_id": "TX", "contract_date": month, "open": 29000.0,
                "max": 29200.0, "min": 28900.0, "close": 29100.0, "spread": 50.0,
                "spread_per": 0.17, "volume": vol, "settlement_price": settle,
                "open_interest": oi, "trading_session": session}

    def opt(month, cp, session, settle, oi, vol):
        return {"date": day, "option_id": "TXO", "contract_date": month, "call_put": cp,
                "volume": vol, "settlement_price": settle, "open_interest": oi,
                "trading_session": session}

    def lt(kind, **kw):
        x = {"date": day, "contract_type": kind, "market_open_interest": 1000, **kw}
        for i, side in enumerate(("buy", "sell")):
            for n in (5, 10):
                x[f"{side}_top{n}_specific_open_interest"] = n * 10 + i
                x[f"{side}_top{n}_trader_open_interest"] = n * 20 + i
        return x
    return {
        "TaiwanFuturesInstitutionalInvestors":
            [r for c in ("TX", "TE", "TF") for r in inst(futures_id=c)],
        "TaiwanOptionInstitutionalInvestors":
            inst(option_id="TXO", call_put="買權") + inst(option_id="TXO", call_put="賣權"),
        "TaiwanFuturesDaily": [
            fut("202701", "position", 29110.0, 500, 99), fut("202702", "position", 29210.0, 50, 9),
            fut("202701", "after_market", 0.0, 0, 88, night),
            fut("202702", "after_market", 0.0, 0, 8, night),
            fut("202712", "after_market", 0.0, 0, 0, night)],
        "TaiwanOptionDaily": [
            opt("202701", "put", "position", 5.0, 30, 10), opt("202701", "call", "position", 6.0, 40, 10),
            opt("202701", "put", "after_market", 0.0, 0, 5), opt("202701", "call", "after_market", 0.0, 0, 15)],
        NIGHT_F: [r for c in ("TX", "MTX", "TMF") for r in inst(False, futures_id=c)],
        NIGHT_O: inst(False, option_id="TXO", call_put="CALL")
            + inst(False, option_id="TXO", call_put="PUT"),
        LT_F: [lt(k, futures_id=c) for c in ("TX", "TE", "TF") for k in ("202701", "all")],
        LT_O: [lt(k, option_id="TXO", put_call=c) for c in ("call", "put") for k in ("202701", "all")],
    }


def ok(rows):
    return Resp(content=json.dumps({"msg": "success", "status": 200, "data": rows}).encode())


DENIED = Resp(400, b'{"msg":"Your level is register. Please update","status":400,"token_tail":"...SECRET"}')


class Base(base.Base):
    def setUp(self):
        super().setUp()
        self.close(D1)
        self.calls = []

    def serve(self, data, paid=False, honest=True):
        """honest=False:伺服器不理會要求的區間,把所有列都回來。"""
        def finmind_get(url, params, **kw):
            self.calls.append((params["dataset"], params["data_id"], url, params, kw))
            if params["dataset"] in finmind.PAID and not paid:
                return DENIED
            return ok([x for x in data.get(params["dataset"], [])
                       if params["data_id"] in (x.get("futures_id"), x.get("option_id"))
                       or "futures_id" not in x and "option_id" not in x
                       or params["dataset"] == "TaiwanOptionDaily"
                       if not honest or params["start_date"] <= x["date"] <= params["end_date"]])
        self.finmind = finmind_get

    def run_at(self, day, hour, official=D0):
        self.at(day, hour)
        store.PARTIAL.clear()
        store.UNAVAILABLE.clear()
        return self.fetch(payload(official))

    def has(self, table, day=D1):
        return day in self.dates(table)


class SameDayTest(Base):
    def test_normal(self):
        self.serve(fm_data())
        self.assertEqual(self.run_at(D1, 18), {m.NAME: [] for m in SOURCES})
        self.assertNotIn("失敗", self.out)
        self.assertEqual(store.PARTIAL, [])
        for t in DAY_TABLES:
            self.assertEqual(self.dates(t), [D0, D1], t)       # 官方的前一交易日照樣入庫
        q = lambda sql: self.conn.execute(sql + f" WHERE data_date='{D1}'").fetchall()
        cols = "foreign_net,trust_net,dealer_net,foreign_trade,trust_trade,dealer_trade"
        self.assertEqual(q(f"SELECT {cols} FROM futures_inst"), [(900, 90, 9, 300, 30, 3)] * 3)
        self.assertEqual(q(f"SELECT {cols} FROM options_inst_cp"), [(900, 90, 9, 300, 30, 3)] * 2)
        self.assertEqual(q(f"SELECT {cols} FROM options_inst"), [(0,) * 6])   # 買權淨 − 賣權淨
        self.assertEqual(q("SELECT month,close,settle,settle_next FROM fut_price"),
                         [("202701", 29100, 29110, 29210)])
        self.assertEqual(q("SELECT put_vol,call_vol,vol_ratio,put_oi,call_oi,oi_ratio FROM pc_ratio"),
                         [(15, 25, 60, 30, 40, 75)])
        self.assertEqual(q("SELECT month,open,high,low,close,chg,chg_pct,volume FROM fut_night"),
                         [("202701", 29000, 29200, 28900, 29100, 50, 0.17, 88)])
        self.assertEqual(dashboard.chips_pre_missing(self.conn), [])
        # 同一份只抓一次;付費資料集整輪只試一次
        self.assertEqual(len(self.calls), 6 + 1)
        # 當天已有 → 下一個時段不再向 FinMind 要免費資料
        self.calls.clear()
        self.run_at(D1, 21)
        self.assertEqual([c for c in self.calls if c[0] not in finmind.PAID], [])

    def test_request_has_no_personal_data(self):
        self.serve(fm_data())
        self.run_at(D1, 18)
        for _, _, url, params, kw in self.calls:
            self.assertEqual(url, finmind.API)
            self.assertEqual(set(params), {"dataset", "data_id", "start_date", "end_date"})
            self.assertEqual(kw["headers"], {"Authorization": "Bearer TOKEN-SECRET"})

    def test_missing_party(self):
        """任何契約缺一種身份就整組不寫;下午不算失敗,21 點後才算。"""
        for ds, table, item in (
                ("TaiwanFuturesInstitutionalInvestors", "futures_inst", "futures_traders/三大法人"),
                ("TaiwanOptionInstitutionalInvestors", "options_inst_cp", "options_traders/買賣權分計")):
            for who in WHO:
                data = fm_data()
                i = max(i for i, x in enumerate(data[ds]) if x["institutional_investors"] == who)
                data[ds].pop(i)                       # 只有最後一個契約缺
                with self.subTest(ds, who=who):
                    self.conn.execute(f"DELETE FROM {table}")
                    self.serve(data)
                    self.run_at(D1, 18)
                    self.assertEqual(self.dates(table), [D0])
                    self.assertIn("未到齊", self.out)
                    self.assertIn(f"缺 {who[:2]}", self.out)
                    self.assertNotIn("失敗", self.out)
                    self.assertTrue(dashboard.chips_pre_missing(self.conn))
                    self.run_at(D1, 21)
                    self.assertIn(item, store.PARTIAL)
                    self.assertIn(f"[fetch] {item}: 失敗 — FinMind {D1} 未到齊", self.out)

    def test_duplicate_party_is_not_complete(self):
        """三列但身份重複(兩個外資、沒有投信)也不算到齊。"""
        data = fm_data()
        data["TaiwanFuturesInstitutionalInvestors"][1]["institutional_investors"] = "外資"
        self.serve(data)
        self.run_at(D1, 18)
        self.assertEqual(self.dates("futures_inst"), [D0])
        self.assertIn("台指期 缺 投信", self.out)

    def test_all_zero_is_not_data(self):
        data = fm_data()
        for x in data["TaiwanFuturesInstitutionalInvestors"]:
            if x["futures_id"] == "TE":
                x.update({k: 0 for k in x if k.endswith("volume")})
        self.serve(data)
        self.run_at(D1, 18)
        self.assertEqual(self.dates("futures_inst"), [D0])

    def test_wrong_date(self):
        """伺服器回別天的資料:不寫、記失敗、官方那天的數字不動。"""
        self.serve(fm_data(day="2026-12-23", night="2026-12-23"), honest=False)
        self.run_at(D1, 18)
        for t in DAY_TABLES + ("fut_night",):
            self.assertEqual(self.dates(t), [D0], t)
        self.assertIn("futures_traders/三大法人: 失敗 — FinMind 資料日不符,退回官方資料", self.out)
        self.assertEqual(self.conn.execute(
            "SELECT foreign_net FROM futures_inst WHERE contract='台指期'").fetchone(), (-102,))

    def test_prices_incomplete(self):
        for field, i in (("settlement_price", 0), ("open_interest", 1)):
            data = fm_data()
            data["TaiwanFuturesDaily"][i][field] = 0
            self.serve(data)
            self.run_at(D1, 16)
            self.assertFalse(self.has("fut_price") or self.has("fut_month_oi"))
            self.assertNotIn("失敗", self.out)

    def test_futures_settlement_day(self):
        """到期月份 FinMind 結算價為 0 → 以收盤近似,和官方路徑相同。"""
        day = "2027-01-20"
        self.close("2027-01-19", day)
        data = fm_data(day, day)
        rows = data["TaiwanFuturesDaily"]
        rows[0].update(settlement_price=0.0, close=29050.0)
        rows.insert(2, dict(rows[1], contract_date="202703", settlement_price=29310.0))
        self.serve(data)
        self.run_at(day, 18, official="2027-01-19")
        self.assertEqual(self.conn.execute(
            f"SELECT month,oi,settle FROM fut_month_oi WHERE data_date='{day}'").fetchall(),
            [("202701", 500, 29050), ("202702", 50, 29210), ("202703", 50, 29310)])


class PcTest(Base):
    def pc(self, change):
        data = fm_data()
        change(data["TaiwanOptionDaily"])
        self.serve(data)
        self.run_at(D1, 18)
        return self.conn.execute("SELECT put_vol,call_vol,put_oi,call_oi FROM pc_ratio "
                                 f"WHERE data_date='{D1}'").fetchone()

    def extra(self, month):
        return lambda rows: rows.extend(
            dict(x, contract_date=month, settlement_price=0.0, open_interest=7) for x in rows[:2])

    def test_expired_contract_oi_excluded(self):
        # 12-23 是第四個週三,12-28 時已過期:成交量照計、未平倉剔除
        self.assertEqual(self.pc(self.extra("202612W4")), (25, 35, 30, 40))

    def test_unpriced_live_contract_is_incomplete(self):
        self.assertIsNone(self.pc(self.extra("202702")))

    def test_night_session_missing(self):
        self.assertIsNone(self.pc(lambda rows: rows.__delitem__(slice(2, 4))))

    def test_expiry(self):
        for m, d in (("202612", "2026-12-16"), ("202612W1", "2026-12-02"),
                     ("202612W4", "2026-12-23"), ("202612F1", "2026-12-04"), ("202612F3", "2026-12-18")):
            self.assertEqual(pc_ratio._expiry(m).isoformat(), d)


class FallbackTest(Base):
    def check_official_only(self):
        for t in DAY_TABLES:
            self.assertEqual(self.dates(t), [D0], t)
        self.assertNotIn("TOKEN-SECRET", self.out)
        self.assertNotIn("SECRET", self.out)

    def test_rate_limit(self):
        for resp in (Resp(402, b'{"msg":"Requests reach the upper limit.","status":402}'),
                     Resp(429, b"slow down")):
            self.calls.clear()
            self.finmind = lambda url, params, **kw: self.calls.append(1) or resp
            self.assertEqual(self.run_at(D1, 18), {m.NAME: [] for m in SOURCES})  # 官方有抓到
            self.assertEqual(len(self.calls), 1)                 # 限流後本輪不再試
            self.assertIn(f"futures_traders/三大法人: 失敗 — FinMind 限流（{resp.status_code}）,退回官方資料", self.out)
            self.assertIn("futures_traders/三大法人", store.PARTIAL)
            self.check_official_only()

    def test_cloudflare_or_down(self):
        import requests
        self.finmind = lambda *a, **k: self.calls.append(1) or Resp(403, b"<html>")
        self.run_at(D1, 18)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("FinMind 拒絕（403）", self.out)
        self.check_official_only()

        def boom(url, params, **kw):
            self.calls.append(1)
            raise requests.ConnectionError(f"{url}?token=TOKEN-SECRET")
        self.calls.clear()
        self.finmind = boom
        self.run_at(D1, 18)
        self.assertEqual(len(self.calls), 2)                     # 只重試一次
        self.assertIn("FinMind 連線失敗（ConnectionError）", self.out)
        self.check_official_only()

    def test_garbage(self):
        for body in (b"<html>", b"[]", b'{"status":200}', b'{"status":200,"data":null}'):
            self.finmind = lambda *a, body=body, **k: Resp(content=body)
            self.run_at(D1, 18)
            self.assertIn("FinMind 回應異常（200）", self.out)
            self.check_official_only()
        data = fm_data()                                         # 欄位改名
        for rows in data.values():
            for x in rows:
                x.pop("long_deal_volume", None)
                x.pop("volume", None)
        self.serve(data)
        self.run_at(D1, 18)
        self.assertIn("futures_traders/三大法人: 失敗 — FinMind 處理失敗(KeyError)", self.out)
        self.check_official_only()

    def test_bad_token_goes_anonymous(self):
        data = fm_data()
        self.serve(data)
        good = self.finmind

        def fm(url, params, headers, **kw):
            if headers:
                self.calls.append("token")
                return Resp(400, b'{"msg":"Token is illegal.","status":400,"token_tail":"...SECRET"}')
            return good(url, params, headers=headers, **kw)
        self.finmind = fm
        self.run_at(D1, 18)
        self.assertEqual(self.calls.count("token"), 1)
        self.assertTrue(self.has("futures_inst"))
        self.assertNotIn("SECRET", self.out)

    def test_both_down(self):
        self.finmind = lambda *a, **k: Resp(403)
        self.at(D1, 18)
        self.assertEqual(self.fetch(Resp(403)), {m.NAME: [m.NAME] for m in SOURCES})

    def test_official_down_finmind_covers(self):
        """早上官方被拒:庫內缺的前一交易日由 FinMind 補,不算整個來源失敗。"""
        self.serve(fm_data(D1, D2))
        self.at(D2, 8)
        self.assertEqual(self.fetch(Resp(403)), {m.NAME: [] for m in SOURCES})
        self.assertIn("futures_traders/三大法人", store.PARTIAL)
        self.assertTrue(self.has("futures_inst") and self.has("fut_night", D2))


class OfficialWinsTest(Base):
    def test_next_morning_overwrites_and_logs(self):
        self.serve(fm_data())
        self.run_at(D1, 18)
        self.run_at(D2, 8, official=D1)
        self.assertEqual(self.conn.execute(
            f"SELECT foreign_net FROM futures_inst WHERE contract='台指期' AND data_date='{D1}'"
        ).fetchone(), (-102,))
        self.assertIn(f"futures_inst 台指期 {D1}: 庫內原有數字與官方不同,以官方為準 — "
                      "foreign_net 900.0→-102.0", self.out)
        for t in ("pc_ratio", "fut_price", "fut_month_oi", "options_inst_cp", "fut_night"):
            self.assertRegex(self.out, f"{t} .*{D1}.*以官方為準")
        self.run_at(D2, 8, official=D1)                # 相同就不寫
        self.assertNotIn("以官方為準", self.out)


class PaidTest(Base):
    """假資料;欄位照 FinMind 文件。"""

    def test_no_permission(self):
        self.serve(fm_data(D1, D2))
        self.assertEqual(self.run_at(D2, 8, official=D1), {m.NAME: [] for m in SOURCES})
        self.assertEqual(sum(c[0] in finmind.PAID for c in self.calls), 1)
        self.assertEqual(store.UNAVAILABLE, ["fut_night/期貨法人", "fut_night/選擇權法人"])
        self.assertEqual(self.out.count("fut_night 期貨法人"), 1)
        self.assertNotIn("失敗", self.out)
        self.assertNotIn("SECRET", self.out)
        self.assertEqual(self.dates("fut_night_inst"), [])
        text, sig = fut_night.build_message(self.conn)
        self.assertIn("29,100", text)
        self.assertIn(fut_night.NO_INST, text)

    def test_upgraded(self):
        self.serve(fm_data(D1, D2), paid=True)
        self.run_at(D2, 8, official=D1)
        self.assertEqual(self.conn.execute("SELECT * FROM fut_night_inst").fetchall(),
                         [(D2, c, 300, 30, 3) for c in ("台指", "小台", "微台")])
        self.assertEqual(self.conn.execute("SELECT * FROM fut_night_opt").fetchall(),
                         [(D2, "買權", 300, 30, 3), (D2, "賣權", 300, 30, 3)])
        self.assertEqual(store.UNAVAILABLE, [])
        text, sig = fut_night.build_message(self.conn)
        self.assertIn("合併 外資+390", text)                   # 300 × (1+0.25+0.05)
        self.assertNotIn(fut_night.NO_INST, text)
        self.assertEqual(sig, {"date": D2, "inst": 3, "opt": 2})

    def test_large_traders_same_day(self):
        self.serve(fm_data(D1, D1), paid=True)
        self.run_at(D1, 18)
        want = (50, 100, 51, 101, 100, 200, 101, 201, 1000)
        cols = "buy5,buy10,sell5,sell10,buy5_all,buy10_all,sell5_all,sell10_all,oi"
        for t, n in (("futures_lt", 3), ("options_lt", 2)):
            self.assertEqual(self.conn.execute(
                f"SELECT {cols} FROM {t} WHERE data_date='{D1}'").fetchall(), [want] * n)
        for f in (dashboard._sec_futures, dashboard._sec_options):
            self.assertNotIn("※ ", f(self.conn).replace("※ 前日Δ", ""))

    def test_night_missing_party(self):
        data = fm_data(D1, D2)
        data[NIGHT_F].pop()
        self.serve(data, paid=True)
        self.run_at(D2, 8, official=D1)
        self.assertEqual(self.dates("fut_night_inst"), [])
        self.assertEqual(self.dates("fut_night_opt"), [D2])

    def test_half_session_not_stored(self):
        self.serve(fm_data(D1, D2), paid=True)
        self.run_at(D2, 1, official=D1)                         # 凌晨 1 點夜盤還在交易
        self.assertFalse(self.has("fut_night", D2) or self.dates("fut_night_inst"))


class NoteTest(Base):
    def test_only_older_parts_marked(self):
        self.serve(fm_data())
        self.run_at(D1, 18)
        note = "※ 未平倉口數、前五大/前十大為 12/24 的資料"
        for m, sec in ((futures_traders, dashboard._sec_futures),
                       (options_traders, dashboard._sec_options)):
            text, html = m.build_message(self.conn)[0], sec(self.conn)
            self.assertIn("12/28", text.splitlines()[0])
            self.assertIn(note, text)
            self.assertEqual(html.count(note), 1)
            self.assertIn("今日交易", html)
            self.assertIn('<span class="muted"> 12/24</span>', html)
        self.assertNotIn("※", pc_ratio.build_message(self.conn)[0])
        self.assertNotIn("※", dashboard._sec_pc(self.conn))

    def test_everything_old(self):
        self.run_at(D1, 18)                                     # FinMind 還沒公布
        text, _ = futures_traders.build_message(self.conn)
        self.assertIn("※ 12/24 的資料(期交所隔天早上才公布)", text)
        self.assertNotIn("前五大/前十大為", text)

    def test_large_trader_date_not_in_signature(self):
        """隔天早上官方大額交易人到了,簽章不變 → 休市日晚上不會重推。"""
        self.serve(fm_data())
        self.run_at(D1, 18)
        before = [m.build_message(self.conn)[1] for m in (futures_traders, options_traders)]
        self.run_at(D2, 8, official=D1)
        self.assertTrue(self.has("futures_lt"))
        self.assertEqual(before, [m.build_message(self.conn)[1]
                                  for m in (futures_traders, options_traders)])


class MorningTest(Base):
    def test_night_quote_arrives_later(self):
        """8:10 還沒有 → 標無資料;8:40 有了 → 簽章改變,補發一次。"""
        self.serve(fm_data(D1, D0))
        self.run_at(D2, 8, official=D1)
        text, first = fut_night.build_message(self.conn)
        self.assertIn(fut_night.NO_QUOTE, text)
        self.assertNotIn("失敗", self.out)
        self.serve(fm_data(D1, D2))
        self.run_at(D2, 8, official=D1)
        text, second = fut_night.build_message(self.conn)
        self.assertIn("收盤 29,100", text)
        self.assertIn("12/29", text)
        self.assertNotEqual(first, second)


class ChipsPreTest(Base):
    def setUp(self):
        super().setUp()
        for m in main.SPOT.values():                    # 現貨已到齊;等現貨的規則在 test_spot.py
            m.init(self.conn)
            self.conn.execute(f"INSERT INTO {m.NAME} VALUES (?,1,1,1,3,'')", (D1,))

    def hold(self, day, hour, log=None):
        self.at(day, hour)
        with mock.patch("main.date", base.fake_date(day)), \
                mock.patch("main.datetime", fake_datetime(day, hour)), \
                mock.patch.object(main.notifier, "load_push_log", lambda: log or {}):
            return main._chips_pre_hold(self.conn, main.datetime.now(), wait=False)

    def test_rules(self):
        self.assertEqual(self.hold(D1, 8), "只在 15~21 點間推播")
        self.assertEqual(self.hold("2026-12-25", 21), "今天休市")
        self.assertEqual(self.hold(D1, 15), "期貨法人、選擇權法人當日資料未齊")
        self.assertEqual(self.hold(D1, 21), "今天沒發,不補發(期貨法人、選擇權法人當日資料未齊)")
        data = fm_data()
        options = data.pop("TaiwanOptionInstitutionalInvestors")
        self.serve(data)
        self.run_at(D1, 18)
        self.assertEqual(self.hold(D1, 18), "選擇權法人當日資料未齊")
        self.serve({**data, "TaiwanOptionInstitutionalInvestors": options})
        self.run_at(D1, 18)
        self.assertIsNone(self.hold(D1, 18))
        with self.conn:                                         # 三個期貨契約少一個也不發
            self.conn.execute("UPDATE futures_inst SET contract='x', data_date='2026-01-01' "
                              f"WHERE contract='金融期' AND data_date='{D1}'")
        self.assertEqual(self.hold(D1, 18), "期貨法人當日資料未齊")
        self.run_at(D1, 18)
        self.conn.execute(f"DELETE FROM futures_inst WHERE data_date='{D1}'")
        self.run_at(D1, 18)
        self.assertEqual(self.hold(D1, 18, {D1: {"chips_pre": "18:06"}}), "今天已發過")
        self.assertEqual(self.hold(D1, 21, {D1: {"chips_pre": "18:06"}}), "今天已發過")
        self.assertEqual(self.hold(D1, 21), "今天沒發,不補發(當日資料到 21 點後才齊)")


class TokenTest(base.unittest.TestCase):
    def test_reads_env(self):
        with mock.patch.dict("os.environ", {"FINMIND_TOKEN": "abc"}):
            self.assertEqual(finmind._token(), "abc")

    def test_check_command_is_read_only(self):
        src = (store.BASE.parent / "finmind_check.py").read_text(encoding="utf-8")
        self.assertIn("mode=ro", src)
        self.assertNotRegex(src, "INSERT|UPDATE|DELETE|write_text|save_raw|_token")


if __name__ == "__main__":
    base.unittest.main()
