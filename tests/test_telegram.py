# -*- coding: utf-8 -*-
"""只傳主人 Telegram 的兩張圖:下午期貨籌碼(chips_pre)、早上國際總經+夜盤(night)。
全部用替身:不連網、不傳 Telegram 或 LINE、不開 Chrome、不碰 git。
執行:/usr/bin/python3 -W ignore -m unittest tests.test_telegram"""
import datetime as dt
import json
import re
import shutil
import subprocess
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

import main
from core import dashboard, notify, store, taifex_web as web, telegram
from sources import fut_night, inst_otc, inst_spot, macro
from tests import test_push_retry as push, test_taifex_web as webtest
from tests.test_finmind import fm_data, ok
from tests.test_taifex_openapi import payload

TOKEN, CHAT = "123456:SECRET-token", "987654321"
D0, D1 = "2026-12-24", "2026-12-28"


class Resp:
    def __init__(self, code=200, body='{"ok": true}'):
        self.status_code, self.body = code, body

    def json(self):
        return json.loads(self.body)


class Telegram:
    """假 Telegram;replies 依序是回應或要丟的例外,用完就成功。"""

    def __init__(self, line=None):
        self.sent, self.tries, self.replies, self.line = [], 0, [], line

    def post(self, url, **kw):
        if "api.telegram.org" not in url:
            return self.line(url, **kw)
        self.tries += 1
        got = self.replies.pop(0) if self.replies else Resp()
        if isinstance(got, Exception):
            raise got
        if got.status_code == 200 and got.body == '{"ok": true}':
            self.sent.append((url.rsplit("/", 1)[1], kw["data"], kw.get("files")))
        return got

    def kinds(self):
        return [s[0] for s in self.sent]


def env_file(case, text=f"# x\nTELEGRAM_BOT_TOKEN='{TOKEN}'\nTELEGRAM_CHAT_ID={CHAT}\n"):
    d = Path(tempfile.mkdtemp())
    case.addCleanup(shutil.rmtree, d)
    (d / ".env").write_text(text)
    p = mock.patch.object(telegram, "ENV", d / ".env")
    p.start()
    case.addCleanup(p.stop)


def fake_screenshot(body, name, root=None):
    path = (root or store.REPORTS) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


class SendTest(unittest.TestCase):
    def setUp(self):
        env_file(self)
        self.tg = Telegram()
        for p in (mock.patch.object(telegram.requests, "post", self.tg.post),
                  mock.patch.object(telegram.time, "sleep")):
            p.start()
            self.addCleanup(p.stop)

    def fails(self, *replies):
        self.tg.replies, self.tg.tries = list(replies), 0
        with self.assertRaises(RuntimeError) as e:
            telegram.text("x")
        self.assertNotIn("SECRET", str(e.exception))
        self.assertNotIn(CHAT, str(e.exception))
        self.assertTrue(e.exception.__cause__ is None)
        return str(e.exception)

    def test_photo(self):
        f = Path(tempfile.mkstemp()[1])
        self.addCleanup(f.unlink)
        f.write_bytes(b"png")
        telegram.photo(f, "標題")
        self.assertEqual(self.tg.sent, [("sendPhoto", {"chat_id": CHAT, "caption": "標題"},
                                         {"photo": ("chips.png", b"png")})])

    def test_failures_hide_token(self):
        R = telegram.requests
        leak = f"Max retries exceeded with url: /bot{TOKEN}/sendMessage"
        self.assertIn("ConnectionError", self.fails(R.ConnectionError(leak), R.ConnectionError(leak)))
        self.assertEqual(self.tg.tries, 2)
        self.assertIn("ReadTimeout", self.fails(R.ReadTimeout(leak)))
        self.assertEqual(self.tg.tries, 1)                  # 可能已送達,不立刻再送
        self.assertIn("回應 400", self.fails(Resp(400, '{"ok": false}')))
        self.assertIn("回應 200", self.fails(Resp(200, '{"ok": false}')))
        self.assertIn("回應 502", self.fails(Resp(502, "<html>")))
        self.assertIn("回應 200", self.fails(Resp(200, "<html>")))

    def test_connection_error_then_ok(self):
        self.tg.replies = [telegram.requests.ConnectionError("x")]
        telegram.text("嗨")
        self.assertEqual(self.tg.kinds(), ["sendMessage"])

    def test_only_private_chat(self):
        for text in ("TELEGRAM_BOT_TOKEN=a\nTELEGRAM_CHAT_ID=-100123\n",
                     "TELEGRAM_BOT_TOKEN=a\nTELEGRAM_CHAT_ID=@room\n",
                     "TELEGRAM_BOT_TOKEN=a\n", ""):
            env_file(self, text)
            self.fails()
            self.assertEqual(self.tg.tries, 0)


class Patrol(push.Base):
    """借用 test_push_retry 的巡邏替身(due → main → done → audit)。"""

    def setUp(self):
        super().setUp()
        env_file(self)
        self.tg = Telegram(self.line.post)
        self.conn.executescript(web.SCHEMA + fut_night.SCHEMA + macro.SCHEMA)
        self.conn.commit()
        push.CLOCK["now"] = dt.datetime.fromisoformat(D1 + " 00:00")
        self.order = []
        night, other = main.SOURCES["a"], main.SOURCES["b"]
        night.fetch = lambda c: self.order.append(("夜盤", len(self.tg.sent))) or []
        other.fetch, other.NAME = self.fetch_intl, "fedwatch"
        night.build_message = lambda c: ("早報文字", {"date": self.day})
        self.missing, self.intl_fail, self.price = [], [], 7000
        for target, name, val in [
                (main, "fut_night", night), (main, "SOURCES", {"b": other, "a": night}),
                (main, "GROUPS", [("night", "國際總經與夜盤", [night]),
                                  ("chips_pre", "先行版", [other])]),
                (telegram.requests, "post", self.tg.post),
                (dashboard, "date", push.FakeDate), (web, "date", push.FakeDate),
                (dashboard, "PRIVATE", self.dir / "private"),
                (dashboard, "chips_pre_missing", lambda c: self.missing),
                (main, "_spot_missing", lambda c: []),          # 等現貨的規則在 test_spot.py
                (dashboard, "_PRIVATE", {**dashboard._PRIVATE, "chips_pre": (
                    lambda c: (fake_screenshot("x", "chips_pre.png", dashboard.PRIVATE), D1), "先行版")}),
                (dashboard, "_screenshot", fake_screenshot),
                (dashboard, "_fedwatch_block", lambda c: "FedWatch表"),
                (store, "PARTIAL", []),
                (store, "now", lambda: push.CLOCK["now"].isoformat(timespec="seconds")),
                (dashboard.subprocess, "run", mock.Mock(side_effect=AssertionError("不可動 git"))),
                (dashboard, "deliver", mock.Mock(side_effect=AssertionError("不可走 LINE")))]:
            p = mock.patch.object(target, name, val)
            p.start()
            self.addCleanup(p.stop)

    def fetch_intl(self, conn):
        """假的國際總經:每輪抓到的數字都不同;intl_fail 為沒抓到的項目。"""
        self.order.append(("國際", len(self.tg.sent)))
        store.PARTIAL[:] = [x for x in self.intl_fail if "/" in x]
        self.price += 1
        today = push.FakeDate.today()
        with conn:
            conn.executemany("INSERT OR REPLACE INTO macro VALUES (?,?,?)", [
                ((today - dt.timedelta(days=1)).isoformat(), s, self.price) for s in ("USDTWD", "SPX")]
                + [(today.isoformat(), "BTC", 50000 + self.price)])
        return [x for x in self.intl_fail if "/" not in x]

    def quote(self, day, close=28888):
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO fut_night VALUES "
                              "(?,'202701',1,33333,22222,?,-555,-1.11,66666)", (day, close))

    def full(self, day):
        """歸屬 day 的那節夜盤全部到齊。"""
        self.save(day)
        self.save_opt(day)
        self.quote(day)

    def save(self, day, names=("台指", "小台", "微台"), base=100):
        web.save(self.conn, day, {"fut_night_inst": {
            n: {"foreign_net": base + i, "trust_net": 0, "dealer_net": -base - i}
            for i, n in enumerate(names)}})
        self.conn.commit()

    def save_opt(self, day, call=(-1111, 0, -2222), put=(33, 0, -4444)):
        cols = ("foreign_net", "trust_net", "dealer_net")
        web.save(self.conn, day, {"fut_night_opt": {
            "買權": dict(zip(cols, call)), "賣權": dict(zip(cols, put))}})
        self.conn.commit()

    def sent_log(self, day=D1):
        return sorted(notify.load_push_log().get(day, {}))

    def blocked(self, page, stop, n=0):
        with self.conn:
            self.conn.execute("INSERT INTO taifex_web_open VALUES (?,?,?,?,?)",
                              (D1, page, n, D1 + "T08:17:00", stop))


class ChipsPreTest(Patrol):
    def test_once_a_day_and_never_line(self):
        got, out = self.patrol(D1 + " 15:19")
        self.assertEqual(got, ("daily", 0))
        self.assertIn("chips_pre: 已傳 Telegram", out)
        for t in ("15:39", "16:19", "18:09"):
            self.assertIn("今天已發過", self.patrol(f"{D1} {t}")[1])
        self.assertEqual(self.tg.kinds(), ["sendPhoto"])
        self.assertEqual(self.line.delivered, [])
        self.assertEqual(self.sent_log(), ["chips_pre"])

    def test_failure_is_failure_then_retried(self):
        self.tg.replies = [Resp(500, "x")]
        got, out = self.patrol(D1 + " 15:19")
        self.assertEqual(got, ("daily", 3))
        self.assertIn("chips_pre: 失敗 — Telegram 傳送失敗(回應 500)", out)
        self.assertIn("下次巡邏重試", out)
        self.assertNotIn("已傳", out)
        self.assertEqual(self.sent_log(), [])
        self.assertEqual(self.patrol(D1 + " 15:29")[0], ("notify", 0))
        self.assertEqual((self.tg.kinds(), self.sent_log()), (["sendPhoto"], ["chips_pre"]))
        self.assertEqual(self.line.delivered, [])           # 失敗也不退回 LINE 文字

    def test_render_failure_is_failure(self):
        with mock.patch.dict(dashboard._PRIVATE, {"chips_pre": (lambda c: None, "x")}):
            got, out = self.patrol(D1 + " 15:19")
        self.assertEqual(got, ("daily", 3))
        self.assertIn("失敗 — 沒有資料可以產圖", out)
        self.assertEqual((self.tg.tries, self.sent_log()), (0, []))

    def test_waits_for_data(self):
        self.missing = ["期貨法人"]
        self.assertIn("期貨法人當日資料未齊", self.patrol(D1 + " 15:19")[1])
        self.missing = []
        self.patrol(D1 + " 15:39")
        self.assertEqual(self.tg.kinds(), ["sendPhoto"])

    def test_works_without_line_config(self):
        with mock.patch.object(notify, "load_config", lambda: None):
            self.assertEqual(self.patrol(D1 + " 15:19")[0], ("daily", 0))
        self.assertEqual(self.tg.kinds(), ["sendPhoto"])

    def test_dry_run_sends_nothing(self):
        self.full(D1)
        for t in ("08:47", "15:19"):
            push.CLOCK["now"] = dt.datetime.fromisoformat(f"{D1} {t}")
            for cmd in ("daily", "notify"):
                self.call(main.main, cmd, "--dry-run")
        self.assertEqual((self.tg.tries, self.line.delivered, self.sent_log()), (0, [], []))

    def test_never_sent_is_reported(self):
        self.close_day("2026-12-30")
        self.log(_2026_12_30=[k for k in push.ALL if k not in ("chips_pre", "night")])
        push.CLOCK["now"] = dt.datetime(2026, 12, 31, 20, 0)
        push.slot.STATE.write_text(json.dumps({"audited": "2026-12-29"}))
        out = self.call(push.slot.main, "audit")[1]
        self.assertIn("失敗：2026-12-30 18:00 沒有推播（chips_pre）", out)
        self.assertIn("失敗：2026-12-30 08:40 沒有推播（night）", out)


class NightTest(Patrol):
    """早上那張:國際總經 → FedWatch → 夜盤行情 → 夜盤三大法人。"""

    def setUp(self):
        super().setUp()
        self.missing = ["期貨法人"]                          # 先行版不在這裡測

    def html(self):
        return (self.dir / "private/night.png").read_text(encoding="utf-8")

    def rows(self):
        return re.sub(r"(<[^>]+>|\s)+", " ", self.html())

    def test_all_ready_sends_once_with_fresh_data(self):
        self.full("2026-12-29")
        self.assertEqual(self.patrol("2026-12-29 08:17")[0], ("daily", 0))
        self.assertEqual([(m, d["caption"]) for m, d, _ in self.tg.sent],
                         [("sendPhoto", "國際與夜盤 12/29")])
        self.assertEqual({n for _, n in self.order}, {0})   # 全部抓完才傳
        flat = self.rows()
        at = [flat.index(s) for s in (
            "國際總經", "S&P500 7,001", "FedWatch表", "收盤（1月）", "28,888", "▼ 555", "夜盤三大法人",
            "台指 +100 +0 -100", "小台 +101", "微台 +102", "Call -1,111 +0 -2,222", "Put +33 +0 -4,444")]
        self.assertEqual(at, sorted(at))
        self.assertEqual(flat.count("28,888"), 1)
        for s in ("無資料", "沒有資料", "沒抓到"):
            self.assertNotIn(s, flat)
        for t in ("08:47", "09:07"):
            push.CLOCK["now"] = dt.datetime.fromisoformat("2026-12-29 " + t)
            self.assertIn("今天已發過", self.call(main.main, "daily")[1])
        self.assertEqual(self.tg.tries, 1)
        self.assertEqual((self.sent_log("2026-12-29"), self.line.delivered), (["night"], []))

    def test_waits_for_second_slot(self):
        """任何一樣沒齊,08:10 都先等;前一天的不可拿來用。"""
        day = "2026-12-29"
        cases = {"夜盤期貨法人": (self.save_opt, self.quote), "夜盤選擇權法人": (self.save, self.quote),
                 "夜盤行情": (self.save, self.save_opt)}
        self.full(D1)
        for name, have in cases.items():
            with self.conn:
                for t in ("taifex_web", "fut_night"):
                    self.conn.execute(f"DELETE FROM {t} WHERE data_date=?", (day,))
            for f in have:
                f(day)
            push.slot.STATE.unlink(missing_ok=True)
            got, out = self.patrol(day + " 08:17")
            self.assertEqual((got, self.tg.tries), (("daily", 0), 0))
            self.assertIn(f"night: {name}還沒有,等下一個時段", out)
            push.CLOCK["now"] = dt.datetime.fromisoformat(day + " 08:27")
            self.call(main.main, "notify")                  # 別的原因重試,也不可提早傳
            self.assertEqual(self.tg.tries, 0)
        self.full(day)
        self.patrol(day + " 08:47")
        self.assertEqual((self.tg.kinds(), self.sent_log(day)), (["sendPhoto"], ["night"]))
        self.assertIn("7,004", self.html())                 # 用的是 08:40 這輪新抓的國際資料

    def test_second_slot_sends_without_night(self):
        day = "2026-12-29"
        self.full(D1)
        with self.conn:
            self.conn.execute("INSERT INTO taifex_web_open VALUES (?,'*',0,?,?)", (
                day, day + "T08:17:00", "出現真人驗證(特徵 Just a moment,回應 403)"))
        self.patrol(day + " 08:17")
        self.assertEqual(self.tg.tries, 0)
        self.assertEqual(self.patrol(day + " 08:47")[0], ("daily", 0))
        self.assertEqual(self.tg.kinds(), ["sendPhoto"])    # 只有圖,沒有另一則短訊
        flat = self.rows()
        for s in ("S&P500 7,002", "FedWatch表", "行情 無資料", "台指 — — —", "Put — — —",
                  "期貨沒有資料:期交所網頁出現真人驗證", "選擇權沒有資料:期交所網頁出現真人驗證"):
            self.assertIn(s, flat)
        for s in ("+100", "1,111", "28,888"):               # 前一天的
            self.assertNotIn(s, flat)
        self.assertEqual((self.sent_log(day), self.line.delivered), (["night"], []))

    def test_international_failure(self):
        """國際資料這輪沒抓到:08:10 等,08:40 照傳並註明不是今天的;圖上沒有的項目不理會。"""
        day = "2026-12-29"
        self.full(day)
        self.intl_fail = ["macro/費半", "macro/比特幣", "fedwatch"]
        self.assertIn("費半、FedWatch還沒有,等下一個時段", self.patrol(day + " 08:17")[1])
        self.patrol(day + " 08:47")
        self.assertEqual(self.tg.kinds(), ["sendPhoto"])
        self.assertIn("今天沒抓到新資料,圖上是之前的數字:費半、FedWatch", self.html())
        push.CLOCK["now"] = dt.datetime.fromisoformat(day + " 08:47")
        for bad, want in ((["macro/比特幣"], []), (["macro"], ["國際總經"]), (["macro/匯率"], ["匯率"])):
            (self.dir / "fetch_status.json").write_text(json.dumps(
                {"time": day + "T08:13:00", "failed": bad, "partial": []}))
            self.assertEqual(dashboard.night_missing(self.conn), want)
        (self.dir / "fetch_status.json").write_text(json.dumps(
            {"time": D1 + "T08:13:00", "failed": [], "partial": []}))
        self.assertEqual(dashboard.night_missing(self.conn), ["國際總經", "FedWatch"])   # 昨天抓的不算

    def test_failure_retried(self):
        day = "2026-12-29"
        self.full(day)
        R = telegram.requests
        self.tg.replies = [R.ReadTimeout(f"/bot{TOKEN}/")]
        got, out = self.patrol(day + " 08:17")
        self.assertEqual((got, self.sent_log(day)), (("daily", 3), []))
        self.assertIn("night: 失敗 — Telegram 傳送失敗(ReadTimeout)", out)
        self.assertNotIn("SECRET", out)
        self.assertEqual(self.patrol(day + " 08:27")[0], ("notify", 0))
        self.assertEqual((self.tg.kinds(), self.sent_log(day)), (["sendPhoto"], ["night"]))
        self.assertEqual(len(self.order), 2)                # 重試不重抓
        self.assertEqual(self.line.delivered, [])           # 失敗也不退回 LINE 文字

    def test_closed_days(self):
        """國定假日、連假不傳;一般週六照傳(夜盤歸屬下週一);收假後第一天是休市特別版。"""
        for day in ("2026-12-28", "2026-12-21"):
            self.full(day)
        for when in ("2026-12-25 08:47", "2026-12-26 08:47"):
            self.assertIn("台股連假期間", self.patrol(when)[1])
        self.assertEqual(self.tg.tries, 0)
        self.patrol("2026-12-19 08:17")                     # 一般週六
        self.assertEqual(self.tg.sent[0][1]["caption"], "國際與夜盤 12/19")
        self.assertIn("國際總經", self.html())
        self.assertIn("歸屬 12/21 交易日", self.html())
        self.assertIn("28,888", self.html())
        with self.conn:
            self.conn.execute("INSERT INTO macro VALUES ('2026-12-24','BTC',40000)")
        self.patrol(D1 + " 08:17")                          # 收假後第一天
        self.assertEqual(self.tg.sent[1][1]["caption"], "國際與夜盤 12/28")
        for s in ("休市期間變化", "對比 12/24 收盤", "歸屬 12/28 交易日", "28,888"):
            self.assertIn(s, self.html())

    def test_other_hours(self):
        self.full(D1)
        for t in ("15:19", "18:09", "21:39"):
            self.assertIn("night: 只在 6~12 點間推播", self.patrol(f"{D1} {t}")[1])
        self.assertEqual(self.tg.tries, 0)

    def test_daily_md_keeps_text_only(self):
        self.full(D1)
        self.patrol(D1 + " 08:17")
        md = (store.REPORTS / D1 / "daily.md").read_text(encoding="utf-8")
        self.assertIn("## 國際總經與夜盤\n\n```\n早報文字\n```", md)
        self.assertEqual([p.name for p in store.REPORTS.rglob("*") if p.is_file()], ["daily.md"])

    def test_reasons(self):
        push.CLOCK["now"] = dt.datetime.fromisoformat(D1 + " 08:47")
        why = lambda: web.why_missing(self.conn, "futContractsDateAh")
        self.assertEqual(why(), "瀏覽器沒有打開期交所網頁")
        self.blocked("futContractsDateAh", None, 2)
        self.assertEqual(why(), "期交所網頁沒有讀到當天資料")
        self.blocked("*", "網頁回應 403")
        self.assertEqual(why(), "期交所網頁回應 403")
        with mock.patch.object(web, "_halted", lambda c: "x"):
            self.assertIn("已自動停用", why())


class ImageTest(webtest.Base):
    """下午圖的日盤/夜盤,以及晚間完整版不可帶出夜盤數字。"""

    def setUp(self):
        super().setUp()
        self.close(D1)
        inst_spot.init(self.conn)
        inst_otc.init(self.conn)
        self.serve = lambda data: setattr(self, "finmind", lambda url, params, **kw: ok(
            [x for x in data.get(params["dataset"], [])
             if params["data_id"] in (x.get("futures_id"), x.get("option_id"))
             and "AfterHours" not in params["dataset"]
             and params["start_date"] <= x["date"] <= params["end_date"]]))
        self.serve(fm_data())
        self.when(D1 + " 18:10")
        self.fetch(payload(D0))
        for p in (mock.patch.object(dashboard, "_screenshot", lambda body, name, root=None: (body, root)),):
            p.start()
            self.addCleanup(p.stop)

    def save(self, item, day, names, trade="_net", v=(77, 5, -8)):
        web.save(self.conn, day, {item: {n: dict(zip(
            (w + trade for w in ("foreign", "trust", "dealer")), v)) for n in names}})

    def night(self, day=D1):
        self.save("fut_night_inst", day, ("台指", "小台", "微台"))

    def small(self, v=(1000, 200, -30)):
        self.save("futures_inst_small", D1, ("小台", "微台"), "_trade", v)

    def table(self, title):
        body, root = dashboard.render_chips_pre(self.conn)[0]
        self.assertEqual(root, dashboard.PRIVATE)
        part = body.split(f">{title}</div>", 1)[1].split("</div>")[0]
        cells = re.findall(r"<td[^>]*>(.*?)</td>", part.split("</table>")[0])
        text = [re.sub("<[^>]+>", "", c) for c in cells]
        return [text[i + 1:i + 4] for i in range(0, 12, 4)], re.sub("<[^>]+>", "", part.split("</table>")[1])

    def test_day_is_full_minus_night(self):
        self.night()
        self.small()
        rows, note = self.table("今日交易(口)")                 # 全日 300/30/3
        self.assertEqual(rows, [["+223", "+77", "+300"], ["+25", "+5", "+30"], ["+11", "-8", "+3"]])
        self.assertIn("相減算出", note)
        for name in ("小台", "微台"):
            rows, note = self.table(name + "今日交易(口)")
            self.assertEqual(rows, [["+923", "+77", "+1,000"], ["+195", "+5", "+200"], ["-22", "-8", "-30"]])

    def test_night_missing_is_blank_with_reason(self):
        self.night(D0)                                          # 只有前一天的
        self.small()
        rows, note = self.table("今日交易(口)")
        self.assertEqual(rows, [["—", "—", "+300"], ["—", "—", "+30"], ["—", "—", "+3"]])
        self.assertEqual(note, "夜盤留白:瀏覽器沒有打開期交所網頁")
        self.assertEqual(self.table("小台今日交易(口)")[0][0], ["—", "—", "+1,000"])

    def test_full_missing_is_not_computed(self):
        self.night()
        rows, note = self.table("小台今日交易(口)")
        self.assertEqual(rows, [["—", "+77", "—"], ["—", "+5", "—"], ["—", "-8", "—"]])
        self.assertIn("不計算日盤", note)
        with self.conn:
            self.conn.execute(f"UPDATE futures_inst SET trust_trade=NULL WHERE data_date='{D1}'")
        self.assertEqual(self.table("今日交易(口)")[0][1], ["—", "+5", "—"])

    def spot(self, table, day, v):
        self.conn.execute(f"INSERT INTO {table} VALUES (?,?,?,?,?,'')",
                          (day, *(x * 1e8 for x in v), sum(v) * 1e8))

    def test_spot_on_top_same_day_only(self):
        """現貨在最上面;沒有當天的寫「尚未公布」,不拿前一天的數字。"""
        text = lambda: re.sub(r"(<[^>]+>|\s)+", " ", dashboard.render_chips_pre(self.conn)[0][0])
        self.spot("inst_spot", D1, (11.1, -22.2, 33.3))
        self.spot("inst_otc", D0, (44.4, 55.5, 66.6))
        got = text()
        self.assertRegex(got, "上市三大法人現貨買賣超 12/28 .*外資 買超 11.1 投信 賣超 -22.2 自營 買超 33.3 "
                              "合計 買超 22.2 .*上櫃三大法人現貨買賣超 12/28 尚未公布 .*Put/Call Ratio.*先行版:現貨三大法人")
        self.assertNotIn("44.4", got)
        self.assertNotIn("現貨法人等較晚", got)
        self.spot("inst_otc", D1, (77.7, 1.1, 2.2))
        self.assertIn("外資 買超 77.7", text())
        self.assertNotIn("尚未公布", text())
        self.assertIn("55.5", dashboard._sec_inst(self.conn, "inst_otc", "x", D0))

    def test_neither_small(self):
        self.assertNotIn("小台今日交易", dashboard.render_chips_pre(self.conn)[0][0])

    def options(self):
        """[Call 表, Put 表],每張 = (外資/投信/自營 × 日/夜/全, 說明)。"""
        body = dashboard.render_chips_pre(self.conn)[0][0]
        out = []
        for part in body.split(">今日交易·三大法人(口)</div>")[1:]:
            table, rest = part.split("</table>", 1)
            cells = [re.sub("<[^>]+>", "", c) for c in re.findall(r"<td[^>]*>(.*?)</td>", table)]
            out.append(([cells[i + 1:i + 4] for i in range(0, 12, 4)],
                        re.sub("<[^>]+>", "", rest.split("</div>")[0])))
        return out

    def save_opt(self, day=D1):
        for side, v in (("買權", (77, 5, -8)), ("賣權", (-400, 0, 1))):
            self.save("fut_night_opt", day, (side,), v=v)

    def test_options_day_is_full_minus_night(self):
        self.save_opt()                                         # 全日 300/30/3
        call, put = self.options()
        self.assertEqual(call[0], [["+223", "+77", "+300"], ["+25", "+5", "+30"], ["+11", "-8", "+3"]])
        self.assertEqual(put[0], [["+700", "-400", "+300"], ["+30", "+0", "+30"], ["+2", "+1", "+3"]])
        self.assertIn("相減算出", call[1])
        self.assertEqual(self.table("今日交易(口)")[0][0], ["—", "—", "+300"])   # 期貨夜盤缺,各自獨立

    def test_options_missing_or_other_day(self):
        self.night()
        for day in (None, D0, "2026-12-29"):
            if day:
                self.save_opt(day)
            for rows, note in self.options():
                self.assertEqual(rows, [["—", "—", "+300"], ["—", "—", "+30"], ["—", "—", "+3"]])
                self.assertEqual(note, "夜盤留白:瀏覽器沒有打開期交所網頁")
        self.assertEqual(self.table("今日交易(口)")[0][0], ["+223", "+77", "+300"])

    def test_public_images_unchanged(self):
        """本機有沒有夜盤數字,走 LINE、進 GitHub 的圖文都一模一樣。"""
        def public():
            return [dashboard._sec_futures(self.conn), dashboard._sec_options(self.conn),
                    *(m.build_message(self.conn) for m in webtest.SOURCES)]
        before = public()
        self.night()
        self.save_opt()
        self.small()
        self.assertEqual(public(), before)
        self.assertIn("無法拆日盤/夜盤", before[0])
        self.assertNotIn("+77", str(before))

    def test_small_rows_optional(self):
        page = webtest.html("futContractsDate", D1, edit=lambda s: s.replace("微型臺指期貨", "別的"))
        got = web.PAGES["futContractsDate"][2](page)
        self.assertEqual(set(got), {"futures_inst"})


class LocalOnlyTest(unittest.TestCase):
    def test_line_never_gets_morning(self):
        for group in (main.IMAGE_GROUPS, dashboard._RENDER):
            self.assertEqual(set(group), {"etf", "chips", "stocks"})
        self.assertEqual({g[0] for g in main.GROUPS} - main.IMAGE_GROUPS, set(dashboard._PRIVATE))

    def test_public_list(self):
        self.assertFalse(set(dashboard._RENDER) & set(dashboard._PRIVATE))
        self.assertFalse(main.IMAGE_GROUPS & set(dashboard._PRIVATE))

    def test_git_never_sees_private_files(self):
        """照 daily.sh 的 git add,連同直接 git add -A,都不會帶進私人圖。"""
        root = store.BASE.parent
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        subprocess.run(["git", "init", "-q", str(d)], check=True)
        shutil.copy(root / ".gitignore", d)
        for f in (dashboard.PRIVATE.relative_to(root) / D1 / "chips_pre.png",
                  dashboard.PRIVATE.relative_to(root) / D1 / "night.html",
                  Path("data/market.db"), Path("reports/x.png")):
            (d / f).parent.mkdir(parents=True, exist_ok=True)
            (d / f).write_text("x")
        cmd = re.search(r"^git (add -A .+)$", (root / "daily.sh").read_text(encoding="utf-8"), re.M)[1]
        for args in (cmd.split(), ["add", "-A"]):
            subprocess.run(["git", *args], cwd=d, check=True)
            staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=d,
                                    capture_output=True, text=True).stdout.split()
            self.assertEqual([f for f in staged if f != ".gitignore"], ["reports/x.png"])


if __name__ == "__main__":
    unittest.main()
