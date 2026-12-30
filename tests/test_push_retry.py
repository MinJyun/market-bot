"""推播重試、漏發紀錄、休市日曆(全部用替身,不連網、不推 LINE)。

執行:/usr/bin/python3 -m unittest discover tests
"""
import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import main  # noqa: E402
import tools_slot as slot  # noqa: E402
from core import dashboard, notify, store, tw_calendar as cal  # noqa: E402

CLOCK = {"now": None}


class FakeDate(dt.date):
    @classmethod
    def today(cls):
        n = CLOCK["now"]
        return cls(n.year, n.month, n.day)


class FakeDatetime(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return CLOCK["now"]


class Resp:
    def __init__(self, code):
        self.status_code, self.text = code, "stub"


class Line:
    """假 LINE:記下真正送達的訊息,可指定下一次起如何失敗。"""

    def __init__(self):
        self.delivered, self.keys, self.mode = [], set(), {}

    def post(self, url, headers=None, json=None, timeout=None, **kw):
        msg = json["messages"][0]
        key = headers["X-Line-Retry-Key"]
        group = json["to"]
        how = self.mode.get(group)
        if how == "down":
            raise notify.requests.ConnectionError("stub")
        if key in self.keys:
            return Resp(409)
        self.keys.add(key)
        self.delivered.append((group, msg["type"]))
        if how == "timeout_after_accept":
            raise notify.requests.Timeout("stub")
        return Resp(200)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.db = self.dir / "t.db"
        self.conn = sqlite3.connect(self.db)
        cal.init(self.conn)
        self.conn.execute("CREATE TABLE market_index (data_date TEXT, close REAL)")
        self.conn.executemany("INSERT INTO tw_holidays VALUES (?,?,?,?)", [
            ("2026-01-01", "元旦", "放假", 1), ("2026-12-25", "行憲紀念日", "放假", 1),
            ("2027-01-01", "元旦", "放假", 1)])
        self.conn.commit()
        self.addCleanup(self.conn.close)
        self.line = Line()
        self.day = "2026-12-22"
        self.fetches = 0
        self.fetch_fail = []

        def src(name):
            def fetch(conn):
                self.fetches += 1
                return [name] if name in self.fetch_fail else []
            return types.SimpleNamespace(
                NAME=name, init=lambda c: None, fetch=fetch,
                build_message=lambda c: (name, {"date": self.day}))
        a, b = src("a"), src("b")
        groups = [("chips", "法人籌碼", [a]), ("stocks", "個股籌碼", [b])]

        def deliver(conn, cfg, notifier, key, sig):
            notifier.push_image(cfg, key, "https://x/" + key, sig)
            return True
        for target, name, val in [
                (main, "date", FakeDate), (main, "datetime", FakeDatetime),
                (notify, "date", FakeDate), (notify, "datetime", FakeDatetime),
                (slot, "date", FakeDate), (slot, "datetime", FakeDatetime),
                (slot, "STATE", self.dir / "slot.json"),
                (notify, "STATE", self.dir / "notify.json"),
                (notify, "PUSH_LOG", self.dir / "push.json"),
                (store, "BASE", self.dir), (store, "REPORTS", self.dir / "r"),
                (store, "connect", lambda: sqlite3.connect(self.db)),
                (main.taifex_web, "run", lambda conn: None),    # 不可真的開瀏覽器
                (main, "GROUPS", groups), (main, "SOURCES", {"a": a, "b": b}),
                (notify, "load_config", lambda: {
                    "channel_access_token": "stub",
                    "targets": {"chips": "chips", "stocks": "stocks"}}),
                (notify, "quota_status", lambda c: (None, None)),
                (notify.requests, "post", self.line.post),
                (notify.time, "sleep", lambda s: None),
                (dashboard, "deliver", deliver)]:
            p = mock.patch.object(target, name, val)
            p.start()
            self.addCleanup(p.stop)

    def call(self, fn, *argv):
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["x", *argv]), \
                contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                rc = fn()
            except SystemExit as e:
                rc = e.code
        return rc, buf.getvalue()

    def patrol(self, when):
        """模擬 daily.sh 一次巡邏:due → main → done → audit。"""
        CLOCK["now"] = dt.datetime.strptime(when, "%Y-%m-%d %H:%M")
        rc, due = self.call(slot.main, "due")
        if rc:
            return None, ""
        hhmm, mode = due.split()
        rc, out = self.call(main.main, mode)
        out += self.call(slot.main, "done", hhmm, str(rc))[1]
        out += self.call(slot.main, "audit")[1]
        return (mode, rc), out

    def close_day(self, *days):
        self.conn.executemany("INSERT INTO market_index VALUES (?,1)",
                              [(d,) for d in days])
        self.conn.commit()

    def log(self, **days):
        (self.dir / "push.json").write_text(json.dumps(
            {k[1:].replace("_", "-"): {g: "21:35" for g in v}
             for k, v in days.items()}))


ALL = ["night", "chips_pre", "etf", "chips", "stocks"]


class Retry(Base):
    def test_fail_then_success(self):
        self.line.mode = {"chips": "down", "stocks": "down"}
        self.assertEqual(self.patrol("2026-12-22 21:33")[0], ("daily", 3))
        self.assertEqual(self.line.delivered, [])
        self.line.mode = {}
        self.assertEqual(self.patrol("2026-12-22 21:43")[0], ("notify", 0))
        self.assertEqual(self.line.delivered, [("chips", "image"), ("stocks", "image")])
        self.assertEqual(self.fetches, 2)            # 兩個來源各一次,重試沒重抓
        self.assertIsNone(self.patrol("2026-12-22 21:53")[0])

    def test_always_fail_is_bounded(self):
        self.line.mode = {"chips": "down", "stocks": "down"}
        runs = [self.patrol(f"2026-12-22 {t}")[0] for t in
                ("21:33", "21:43", "21:53", "22:03", "22:13", "22:23")]
        self.assertEqual(runs, [("daily", 3)] + [("notify", 3)] * 3 + [None, None])
        self.assertEqual(self.fetches, 2)

    def test_partial_sent_not_resent(self):
        self.line.mode = {"stocks": "down"}
        self.assertEqual(self.patrol("2026-12-22 21:33")[0], ("daily", 3))
        self.line.mode = {}
        self.patrol("2026-12-22 21:43")
        self.assertEqual(self.line.delivered, [("chips", "image"), ("stocks", "image")])

    def test_timeout_but_accepted_not_duplicated(self):
        self.line.mode = {"chips": "timeout_after_accept"}
        self.patrol("2026-12-22 21:33")
        self.patrol("2026-12-22 21:43")
        self.assertEqual(self.line.delivered.count(("chips", "image")), 1)
        self.assertNotIn(("chips", "text"), self.line.delivered)

    def test_source_failure_only_no_retry(self):
        self.fetch_fail = ["a"]
        self.assertEqual(self.patrol("2026-12-22 21:33")[0], ("daily", 1))
        self.assertIsNone(self.patrol("2026-12-22 21:43")[0])

    def test_crash_refetches_once_only(self):
        CLOCK["now"] = dt.datetime(2026, 12, 22, 21, 33)
        for want in ("21:30 daily", "21:30 daily"):
            self.assertEqual(self.call(slot.main, "due")[1].strip(), want)
            self.call(slot.main, "done", "21:30", "143")
        self.assertEqual(self.call(slot.main, "due")[0], 1)

    def test_next_day_does_not_push_old_chart(self):
        self.log(_2026_12_21=ALL)
        self.day = "2026-12-22"                       # 12-22 整晚沒發
        _, out = self.patrol("2026-12-23 21:33")
        self.assertIn("2026-12-22 當天沒發出,不補發舊圖", out)
        self.assertEqual(self.line.delivered, [])
        self.day = "2026-12-23"
        slot.STATE.write_text("{}")
        self.patrol("2026-12-23 21:43")
        self.assertEqual(len(self.line.delivered), 2)


class Audit(Base):
    def audit(self, when, audited):
        CLOCK["now"] = dt.datetime.strptime(when, "%Y-%m-%d %H:%M")
        if audited:
            slot.STATE.write_text(json.dumps({"audited": audited}))
        out = self.call(slot.main, "audit")[1]
        return [l.split("[audit] ")[1] for l in out.splitlines()]

    def test_whole_evening_missed_written_once(self):
        self.close_day("2026-12-11")
        self.log(_2026_12_10=ALL, _2026_12_11=["night", "chips_pre"])
        self.assertEqual(self.audit("2026-12-12 20:14", "2026-12-10"), [
            "失敗：2026-12-11 18:00 沒有推播（etf）",
            "失敗：2026-12-11 21:30 沒有推播（chips、stocks）"])
        self.assertEqual(self.audit("2026-12-12 20:24", None), [])

    def test_all_sent_is_quiet(self):
        self.close_day("2026-12-22")
        self.log(_2026_12_22=ALL)
        self.assertEqual(self.audit("2026-12-23 08:12", "2026-12-21"), [])

    def test_holiday_and_weekend_quiet(self):
        self.close_day("2026-12-24")
        self.log(_2026_12_24=ALL)
        # 12-25(五)休市、12-26(六)連假、12-27(日)
        self.assertEqual(self.audit("2026-12-28 08:12", "2026-12-23"), [])

    def test_normal_saturday_expects_only_night(self):
        self.close_day("2027-01-08")
        self.log(_2027_01_08=ALL)
        self.assertEqual(self.audit("2027-01-11 08:12", "2027-01-07"),
                         ["失敗：2027-01-09 08:40 沒有推播（night）"])

    def test_night_not_counted_before_it_existed(self):
        """12-28 還沒有早上那張圖,不算漏發;12-29 起才算。LINE 早報停傳也不可誤報。"""
        old = [k for k in ALL if k != "night"]
        self.close_day("2026-12-28", "2026-12-29", "2026-12-30")
        self.log(_2026_12_28=old, _2026_12_29=ALL, _2026_12_30=old)
        self.assertEqual(self.audit("2026-12-31 08:12", "2026-12-27"),
                         ["失敗：2026-12-30 08:40 沒有推播（night）"])

    def test_typhoon_day_quiet(self):
        self.close_day("2026-12-21", "2026-12-23")    # 12-22 臨時停市
        self.log(_2026_12_21=ALL, _2026_12_22=["night"], _2026_12_23=ALL)
        self.assertEqual(self.audit("2026-12-24 08:12", "2026-12-20"), [])

    def test_waits_until_market_data_known(self):
        self.close_day("2026-12-21")
        self.log(_2026_12_21=ALL, _2026_12_22=["night"])
        self.assertEqual(self.audit("2026-12-23 08:12", "2026-12-21"), [])
        self.close_day("2026-12-22")
        self.assertEqual(len(self.audit("2026-12-23 15:12", None)), 3)


class Calendar(unittest.TestCase):
    def test_is_closed(self):
        last = "農曆春節前最後交易。 2月2日及2月3日市場無交易，僅辦理結算交割作業。"
        for name, note, want in [
                ("農曆春節前最後交易日", last, False),
                ("國曆新年開始交易日", "國曆新年開始交易。", False),
                ("市場無交易，僅辦理結算交割作業。", "", True),
                ("勞動節", "依規定放假1日。", True), ("颱風", "停止上班", True)]:
            self.assertEqual(cal._is_closed(name, note), want, name)


class DailySh(unittest.TestCase):
    """真的跑 daily.sh,main.py 與 curl 換成替身,在沒有遠端的暫存 repo。"""

    def test_shell_flow(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        for f in ("daily.sh", "tools_slot.py", "core"):
            (shutil.copytree if f == "core" else shutil.copy)(ROOT / f, d / f)
        (d / "data").mkdir()
        (d / "reports").mkdir()
        (d / "reports/x").write_text("x")
        # 固定時刻:把所有時段改成一個一定已到的 00:00
        t = (d / "tools_slot.py").read_text()
        i, j = t.index("SLOTS = ["), t.index("]\n", t.index("SLOTS = ["))
        (d / "tools_slot.py").write_text(
            t[:i] + "SLOTS = [(0, 0, set(range(7)))" + t[j:])
        (d / "main.py").write_text(
            "import sys\nopen('calls','a').write(sys.argv[1]+'\\n')\n"
            "sys.exit(int(open('rc').read()))\n")
        (d / "bin").mkdir()
        (d / "bin/curl").write_text("#!/bin/sh\nexit 0\n")
        (d / "bin/curl").chmod(0o755)
        c = sqlite3.connect(d / "data/market.db")
        cal.init(c)
        c.execute("CREATE TABLE market_index (data_date TEXT, close REAL)")
        c.commit()
        c.close()
        subprocess.run(["git", "init", "-q", str(d)], check=True)
        env = dict(os.environ, PATH=f"{d}/bin:{os.environ['PATH']}")

        def run(rc):
            (d / "rc").write_text(str(rc))
            r = subprocess.run(["/bin/zsh", str(d / "daily.sh")], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertNotIn("Traceback", r.stdout + r.stderr)
            return r.returncode
        self.assertEqual([run(3), run(3), run(1), run(0)], [3, 3, 1, 0])
        self.assertEqual((d / "calls").read_text().split(),
                         ["daily", "notify", "notify"])


if __name__ == "__main__":
    unittest.main()
