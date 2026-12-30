# -*- coding: utf-8 -*-
"""現貨三大法人:上櫃三張表各自入庫、下午先行版等現貨到齊(全部用替身,不連網)。
執行:/usr/bin/python3 -W ignore -m unittest tests.test_spot"""
import datetime as dt
import json
from unittest import mock

import requests

import main
from core import dashboard, notify, store, twse
from sources import inst_otc, inst_spot, inst_stock
from tests import test_push_retry as push
from tests.test_telegram import D0, D1, Patrol, Resp as TgResp, fake_screenshot

SPOT_MISSING = main._spot_missing                       # Patrol 會換掉,這裡要用真的
LATE = "2026-12-31 00:00"


class Reply:
    def __init__(self, body):
        self.content = json.dumps(body).encode()

    def raise_for_status(self):
        pass

    def json(self):
        return json.loads(self.content)


class Sites:
    """假的證交所與櫃買中心;at[(表, 日期)] 為公布時刻,沒列的一律已公布。數字隨日期不同。"""

    def __init__(self):
        self.at, self.calls, self.broken = {}, [], set()

    def get(self, url, params, **kw):
        kind = url.rsplit("/", 1)[1]
        day = params.get("date") or params["dayDate"]
        day = dt.date(*(int(x) for x in (day.split("/") if "/" in day else (day[:4], day[4:6], day[6:]))))
        self.calls.append((kind, day.isoformat(), params))
        if kind in self.broken:
            raise requests.ConnectionError("stub")
        ready = day.weekday() < 5 and day.isoformat() != "2026-12-25" and push.CLOCK["now"] >= \
            dt.datetime.fromisoformat(self.at.get((kind, day.isoformat()), "2026-01-01 00:00"))
        n = day.day * 10**8
        if kind == "BFI82U":
            return Reply({"stat": "OK", "date": f"{day:%Y%m%d}", "data": [
                ["自營商(自行買賣)", "0", "0", f"{n:,}"], ["投信", "0", "0", f"{n:,}"],
                ["外資及陸資(不含外資自營商)", "0", "0", f"-{n:,}"], ["合計", "0", "0", f"{n:,}"]]}
                if ready else {"stat": "很抱歉，沒有符合條件的資料!"})
        rows = {"summary": [[k, "0", "0", f"{n:,}"] for k in
                            ("外資及陸資合計", "\u3000外資自營商", "投信", "自營商合計", "三大法人合計*")],
                "dailyTrade": [["6488", "環球晶"] + [str(day.day * 1000)] * 22],
                "balance": [["6488", "環球晶"] + [str(day.day)] * 18],
                "sbl": [["6488", "環球晶"] + [str(day.day * 1000)] * 13]}[kind]
        return Reply({"tables": [{"date": f"{day.year - 1911}/{day:%m/%d}", "data": rows if ready else []}]})

    def asked(self, day):
        return [k for k, d, _ in self.calls if d == day]


class Base(Patrol):
    def setUp(self):
        super().setUp()
        self.web = Sites()
        for m in (inst_spot, inst_otc, inst_stock):
            m.init(self.conn)
        self.conn.execute("CREATE TABLE futures_inst (data_date TEXT)")
        self.conn.execute("INSERT INTO futures_inst VALUES (?)", (D1,))
        self.conn.commit()
        self.naps = []

        def sleep(sec):
            self.naps.append(sec)
            push.CLOCK["now"] += dt.timedelta(seconds=sec)
        for target, name, val in [
                (requests, "get", self.web.get), (twse, "date", push.FakeDate),
                (main, "_spot_missing", SPOT_MISSING), (main.time, "sleep", sleep),
                (main, "SOURCES", {**main.SOURCES, "inst_spot": inst_spot, "inst_otc": inst_otc}),
                (dashboard, "_sec_futures", lambda c, p: "期貨"),
                (dashboard, "_sec_options", lambda c, p: "選擇權"), (dashboard, "_sec_pc", lambda c: "PC"),
                (dashboard, "_PRIVATE", {**dashboard._PRIVATE, "chips_pre": (
                    dashboard.render_chips_pre, "先行版")})]:
            p = mock.patch.object(target, name, val)
            p.start()
            self.addCleanup(p.stop)

    def days(self, table):
        return [r[0] for r in self.conn.execute(f"SELECT DISTINCT data_date FROM {table} ORDER BY 1")]

    def html(self):
        return (self.dir / "private/chips_pre.png").read_text(encoding="utf-8")


class WaitTest(Base):
    def test_all_ready(self):
        got, out = self.patrol(D1 + " 15:16")
        self.assertEqual((got, self.naps, self.tg.kinds()), (("daily", 0), [], ["sendPhoto"]))
        self.assertNotIn("尚未公布", self.html())
        self.patrol(D1 + " 15:36")
        self.assertEqual((self.tg.tries, self.sent_log(), self.line.delivered), (1, ["chips_pre"], []))

    def test_recheck_in_same_round(self):
        """上市 15:21 才有:同一輪每 2 分鐘只重查上市,到齊就傳,之後不再傳。"""
        self.web.at["BFI82U", D1] = D1 + " 15:21"
        self.assertEqual(self.patrol(D1 + " 15:16")[0], ("daily", 0))
        self.assertEqual(self.naps, [120] * 3)
        self.assertEqual(self.web.asked(D1), ["BFI82U", "summary", "dailyTrade", "balance", "sbl"] + ["BFI82U"] * 3)
        self.assertEqual(len(self.order), 2)                # 其他來源不重抓
        self.assertIn("外資</td><td class='num'><span class=\"dn\">賣超 -28.0", self.html())
        for t in ("15:36", "16:19", "18:09"):
            self.assertIn("今天已發過", self.patrol(f"{D1} {t}")[1])
        self.assertEqual((self.tg.tries, self.sent_log()), (1, ["chips_pre"]))

    def test_first_round_holds_then_last_round_sends(self):
        for kind, name, other in (("BFI82U", "上市", "上櫃"), ("summary", "上櫃", "上市")):
            with self.subTest(name):
                self.web.at = {(kind, D1): LATE}
                push.slot.STATE.unlink(missing_ok=True)
                notify.PUSH_LOG.unlink(missing_ok=True)
                self.naps.clear()
                self.tg.tries = 0
                with self.conn:
                    for t in ("inst_spot", "inst_otc"):
                        self.conn.execute(f"DELETE FROM {t}")
                got, out = self.patrol(D1 + " 15:16")
                self.assertEqual((got, self.tg.tries, self.naps), (("daily", 0), 0, [120] * 5))
                self.assertIn(f"chips_pre: {name}現貨法人尚未公布,等下一個時段", out)
                self.assertEqual(self.patrol(D1 + " 15:36")[0], ("daily", 0))
                self.assertEqual((self.tg.tries, self.sent_log()), (1, ["chips_pre"]))
                html = self.html()
                self.assertEqual(html.count("尚未公布"), 1)
                self.assertIn("尚未公布", html.split(f"{name}三大法人")[1].split(f"{other}三大法人")[0])
                self.assertNotIn("24.0", html)              # 12/24 的數字不可出現
                self.assertIn("28.0", html)
                self.web.at = {}
                self.patrol(D1 + " 16:19")                  # 之後到齊也不補傳
                self.assertEqual(self.tg.tries, 1)

    def test_no_wait_when_futures_missing(self):
        self.missing = ["期貨法人"]
        self.web.at["BFI82U", D1] = LATE
        self.assertIn("期貨法人當日資料未齊", self.patrol(D1 + " 15:16")[1])
        self.assertEqual((self.naps, self.tg.tries), ([], 0))

    def test_closed_day_never_waits(self):
        self.patrol("2026-12-25 15:16")
        self.assertEqual((self.naps, self.tg.tries), ([], 0))

    def test_recheck_error_is_not_fatal(self):
        self.web.at["BFI82U", D1] = LATE
        self.web.broken = {"BFI82U"}
        self.patrol(D1 + " 15:16")
        self.assertEqual((len(self.naps), self.tg.tries), (5, 0))
        self.patrol(D1 + " 15:36")
        self.assertEqual(self.tg.tries, 1)

    def test_push_retry_does_not_wait_again(self):
        self.web.at["BFI82U", D1] = LATE
        self.tg.replies = [TgResp(500, "x")]
        self.assertEqual(self.patrol(D1 + " 15:36")[0], ("daily", 3))
        self.naps.clear()
        self.assertEqual(self.patrol(D1 + " 15:56")[0], ("notify", 0))
        self.assertEqual((self.naps, self.tg.kinds(), self.sent_log()), ([], ["sendPhoto"], ["chips_pre"]))

    def test_every_request_skips_cdn_cache(self):
        self.web.at["BFI82U", D1] = LATE
        with mock.patch.object(inst_spot.time, "time", side_effect=range(1, 99)):
            self.patrol(D1 + " 15:16")
        stamps = [p["_"] for k, _, p in self.web.calls if k == "BFI82U"]
        self.assertEqual(len(stamps), len(set(stamps)))


class OtcTest(Base):
    def fetch(self, when, m=inst_otc):
        push.CLOCK["now"] = dt.datetime.fromisoformat(when)
        out = []
        self.call(lambda: out.append(m.fetch(self.conn)))
        return out[0]

    def test_summary_does_not_wait_for_margin(self):
        """資券晚上才公布:下午總表先入庫,前一天的逐股資料不動,晚上各自補齊。"""
        self.fetch(D0 + " 21:40")
        self.web.at = {("dailyTrade", D1): D1 + " 16:00", ("balance", D1): D1 + " 20:00", ("sbl", D1): D1 + " 21:00"}
        tables = ("inst_otc", "inst_otc_stock", "margin_otc_stock")
        for when, want in (("15:16", (2, 1, 1)), ("16:19", (2, 2, 1)), ("20:30", (2, 2, 1)), ("21:40", (2, 2, 2))):
            self.assertEqual(self.fetch(f"{D1} {when}"), [])
            self.assertEqual([self.days(t) for t in tables], [[D0, D1][:n] for n in want], when)
        row = lambda t: self.conn.execute(f"SELECT * FROM {t} WHERE data_date=?", (D1,)).fetchall()
        self.assertEqual(row("inst_otc")[0][1:5], (28e8,) * 4)
        self.assertEqual(row("inst_otc_stock"), [(D1, "6488", "環球晶", 28000, 28000, 28000, 28000)])
        self.assertEqual(row("margin_otc_stock"), [(D1, "6488", "環球晶", 28, 28, 28, 28, 28000, 28000)])

    def test_empty_reply_never_erases(self):
        self.fetch(D1 + " 21:40")
        before = [self.conn.execute(f"SELECT * FROM {t}").fetchall() for t in ("inst_otc_stock", "margin_otc_stock")]
        self.web.at = {(k, D1): LATE for k in ("summary", "dailyTrade", "balance", "sbl")}
        self.fetch(D1 + " 21:50")
        after = [[r for r in self.conn.execute(f"SELECT * FROM {t}") if r[0] == D1]
                 for t in ("inst_otc_stock", "margin_otc_stock")]
        self.assertEqual(after, before)

    def test_other_days_reply_is_not_todays(self):
        """網站回了別天的表:不可當成今天的。"""
        real = self.web.get
        with mock.patch.object(requests, "get", lambda url, params, **kw: real(
                url, {**params, "date": "2026/12/24"}, **kw)):
            self.fetch(D1 + " 15:16")
        for t in ("inst_otc", "inst_otc_stock", "margin_otc_stock"):
            self.assertEqual(self.days(t), [D0])

    def test_failure_of_one_part(self):
        self.web.broken = {"balance"}
        self.assertEqual(self.fetch(D1 + " 21:40"), [])
        self.assertEqual(store.PARTIAL, ["inst_otc/逐股資券"])
        self.assertEqual((self.days("inst_otc"), self.days("margin_otc_stock")), ([D1], []))
        self.web.broken = {"summary", "dailyTrade", "balance"}
        self.assertEqual(self.fetch(D1 + " 21:40"), ["inst_otc"])

    def test_backfill(self):
        push.CLOCK["now"] = dt.datetime.fromisoformat("2026-12-29 10:00")
        self.call(lambda: inst_otc.backfill(self.conn, 5))
        for t in ("inst_otc", "inst_otc_stock", "margin_otc_stock"):
            self.assertEqual(self.days(t), [D0, D1])

    def test_mixed_days_are_labelled(self):
        """上市、上櫃逐股資料日不同時要標出來;相同時跟原本一樣。"""
        self.conn.executemany("INSERT INTO inst_stock VALUES (?,?,?,1000,1000,1000,3000,'')",
                              [(D1, "2330", "台積電")])
        self.fetch(D0 + " 21:40")
        with mock.patch("sources.active_etf.latest_holding_codes", lambda c: {"2330", "6488"}):
            show = lambda: (inst_stock.build_message(self.conn)[0], dashboard.render_stocks(self.conn)[0].read_text())
            text, html = show()
            self.assertIn("▍上櫃(12/24)·三大法人", text)
            self.assertIn("※ 上櫃為(12/24)", text)
            self.assertIn("(上櫃為 12/24)", html)
            self.fetch(D1 + " 21:40")
            text, html = show()
            self.assertIn("▍上櫃·三大法人", text)
            self.assertNotIn("上櫃為", text + html)
