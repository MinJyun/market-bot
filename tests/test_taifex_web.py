"""期交所網頁(Orca 瀏覽器)讀取的測試:不連網、不叫真的 Orca、記憶體資料庫。
頁面是照版型自己拼的,數字為假;期交所原始頁面不放進公開的 repo。
執行:/usr/bin/python3 -W ignore -m unittest tests.test_taifex_web"""
import datetime as dt
import json
import subprocess
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from core import dashboard, store, taifex_web as web, tw_calendar
from sources import fut_night, futures_traders, options_traders, pc_ratio
from tests import test_taifex_openapi as base
from tests.test_finmind import fm_data, ok
from tests.test_taifex_openapi import SOURCES, Resp, payload

D0, D1, D2 = "2026-12-24", "2026-12-28", "2026-12-29"
DAY_PAGES = ("futContractsDate", "callsAndPutsDate", "largeTraderFutQry", "largeTraderOptQry")
NIGHT_PAGES = ("futContractsDateAh", "callsAndPutsDateAh")
FORMAL = ("futures_inst", "options_inst", "options_inst_cp", "futures_lt", "options_lt",
          "fut_night_inst", "fut_night_opt")


def html(page, day, who=("自營商", "投信", "外資"), box=None, zero=False, edit=lambda s: s):
    """拼一頁:版型(標題列、rowspan)照期交所,數字是假的。外資淨 = 交易 30、未平倉 60。"""
    slash = day.replace("-", "/")
    td = lambda v, n=1: f'<td rowspan="{n}"> {v} </td>'
    th = lambda v, r=1, c=1: f'<th rowspan="{r}" colspan="{c}">{v}</th>'
    box = f'<input name="queryDate" type="text" id="queryDate" value="{(box or day).replace("-", "/")}">'
    if page.startswith("largeTrader"):
        head = (f"<tr>{th('契約名稱', 3)}{th('到期月份<br>(週別)', 3)}{th('買方', 1, 4)}{th('賣方', 1, 4)}"
                f"{th('全市場<br>未沖銷部位數', 3)}</tr><tr>"
                + "".join(th(f"前{n}大交易人合計<br>(特定法人合計)", 1, 2) for n in "五十五十")
                + "</tr><tr>" + (th("部位數") + th("百分比")) * 4 + "</tr>")
        names = (("臺股期貨<br>(TX+MTX/4+TMF/20)", "電子期貨(TE+ZEF/8)", "金融期貨(TF+ZFF/4)")
                 if "Fut" in page else ("臺指買權", "臺指賣權"))
        cells = "".join(td(f"{a:,}<br>({b:,})") + td("1%<br>(1%)")
                        for a, b in ((5500, 5000), (9900, 9000), (3300, 3000), (4400, 4000)))
        body = "".join(f"<tr>{td(n, 2)}{td('202701')}{cells}{td('7')}</tr>"
                       f"<tr>{td('所有契約')}{cells}{td('12,345')}</tr>" for n in names)
        date_ = f'<p class="12redbbb"> {slash}<br> (交易資訊)</p>'
    else:
        cp, day_ = "Puts" in page, not page.endswith("Ah")
        g, k = 2 if day_ else 1, 4 if cp else 3
        three = ("買方", "賣方", "買賣差額") if cp else ("多方", "空方", "多空淨額")
        head = (f"<tr>{th('', 2, k)}{th('交易口數與契約金額', 1, 6)}"
                + (th("未平倉餘額", 1, 6) if day_ else "") + "</tr><tr>"
                + "".join(th(x, 1, 2) for x in three) * g + "</tr><tr>"
                + "".join(map(th, ["序號", "商品<br>名稱"] + ["權別"] * cp + ["身份別"]))
                + (th("口數") + th("契約金額")) * 3 * g + "</tr>")

        def rows(first):
            out = []
            for i, w in enumerate(who):
                nums = ""
                for scale in (1000, 2000)[:g]:
                    net = 0 if zero else {"外資": 30, "投信": 20}.get(w, -10) * scale // 1000
                    buy = 0 if zero else scale + net
                    nums += "".join(td(f"{v:,}") + td("9") for v in (buy, buy - net, net))
                out.append(f"<tr>{first if i == 0 else ''}{td(w)}{nums}</tr>")
            return "".join(out)
        n = len(who)
        if cp:
            body = (rows(td(1, 2 * n) + td("臺指選擇權", 2 * n) + td("買權", n))
                    + rows(td("賣權", n)))
        else:
            body = "".join(rows(td(i, n) + td(c, n)) for i, c in enumerate(
                ("臺股期貨", "電子期貨", "金融期貨", "小型臺指期貨", "微型臺指期貨"), 1))
        date_ = f'<span class="right">日期{slash}</span>'
    return edit(f"<html><body>{box}{date_}<table><tbody>{head}{body}</tbody></table></body></html>")


class FakeOrca:
    """假的 orca 指令。pages: {頁名: html 或 dict(status/title/url/error 覆寫)}。"""

    def __init__(self, pages=None, identity="native", down=None, dead=0, live=None):
        """dead: 前幾個分頁開了但畫面沒接上(除了開分頁和列清單,指令都回 browser_tab_not_found)。"""
        self.pages, self.identity, self.down, self.dead = pages or {}, identity, down, dead
        self.commands, self.opened, self.live, self.n = [], [], live or {}, 0

    def __call__(self, argv, **kw):
        assert argv[0] == web.ORCA and argv[-1] == "--json" and kw["timeout"]
        a = argv[1:-1]
        self.commands.append(a)
        if isinstance(self.down, Exception):
            raise self.down
        if self.down is not None:
            return mock.Mock(stdout=self.down)
        opt = lambda k: a[a.index(k) + 1]
        if a[1:3] == ["identity", "get"]:
            r = {"identity": {"appliedMode": self.identity, "configuredMode": self.identity}}
        elif a[1:3] == ["tab", "create"]:
            assert opt("--url") == "about:blank"
            self.n += 1
            tab = f"tab{self.n}"
            self.live[tab] = "dead" if self.n <= self.dead else None
            r = {"browserPageId": tab}
        elif a[1:3] == ["tab", "list"]:
            r = {"tabs": [{"browserPageId": t} for t in self.live]}
        elif self.live.get(opt("--page"), "dead") == "dead":
            return mock.Mock(stdout=json.dumps({"ok": False, "error": {"code": "browser_tab_not_found"}}))
        elif a[1:3] == ["tab", "close"]:
            self.live.pop(opt("--page"))
            r = {"closed": True}
        elif a[1] == "goto":
            page = opt("--url").rsplit("/", 1)[1]
            self.opened.append(page)
            if self.pages[page] == "nogo":
                return mock.Mock(stdout=json.dumps({"ok": False, "error": {"code": "browser_error"}}))
            self.live[opt("--page")] = page
            if isinstance(self.pages[page], dict) and self.pages[page].get("goto_error"):
                return mock.Mock(stdout=json.dumps({"ok": False, "error": {"code": "browser_error"}}))
            r = {"url": opt("--url")}
        elif self.live[opt("--page")] is None:      # 還在空白頁
            r = {"tab": {}, "result": json.dumps({"url": "data:text/html,", "title": "", "html": ""})}
        else:
            page = self.live[opt("--page")]
            p = self.pages[page]
            p = {"html": p} if isinstance(p, str) else p
            if p.get("hang") and a[1] == "wait":
                raise subprocess.TimeoutExpired("orca", 45)
            if a[1] == "wait":
                r = {"state": "domcontentloaded"}
            elif a[1:3] == ["tab", "show"]:
                r = {"tab": {"httpStatus": p.get("status", 200), "loadError": p.get("error")}}
            else:
                r = {"result": json.dumps({"url": p.get("url", web.BASE + page),
                                           "title": p.get("title", "臺灣期貨交易所-交易資訊"),
                                           "html": p.get("html", "")})}
        return mock.Mock(stdout=json.dumps({"ok": True, "result": r}))


class Base(base.Base):
    def setUp(self):
        super().setUp()
        self.conn.executescript(web.SCHEMA)
        self.when("2026-12-28 15:10")
        for p in (mock.patch.object(web, "ENABLED", True),
                  mock.patch.object(web, "OPEN", DAY_PAGES + NIGHT_PAGES), mock.patch.object(web.time, "sleep")):
            p.start()
            self.addCleanup(p.stop)

    def when(self, text):
        now = dt.datetime.strptime(text, "%Y-%m-%d %H:%M")
        self.at(text[:10], now.hour)

        class D(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromisoformat(now.isoformat())
        for target, value in (("core.taifex_web.datetime", D),
                              ("core.taifex_web.date", base.fake_date(text[:10])),
                              ("core.store.datetime", D)):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    def run_web(self, orca, left=()):
        out = StringIO()
        with mock.patch.object(web.subprocess, "run", orca), redirect_stdout(out):
            web.run(self.conn)
        self.assertEqual(set(orca.live), set(left), "分頁沒關")
        return out.getvalue()

    def local(self):
        return {r[0] for r in self.conn.execute("SELECT DISTINCT item FROM taifex_web")}

    def formal(self):
        return {t: self.conn.execute(f"SELECT * FROM {t}").fetchall() for t in FORMAL}


def day_pages(day=D1, **kw):
    return {p: html(p, day, **kw) for p in DAY_PAGES}


def night_pages(day=D1, **kw):
    return {p: html(p, day, **kw) for p in NIGHT_PAGES}


class ReadTest(Base):
    def test_values(self):
        got = {p: web.parse(p, {"status": 200, "error": None, "url": web.BASE + p,
                                "title": "臺灣期貨交易所", "html": h}, D1)
               for p, h in {**day_pages(), **night_pages()}.items()}
        inst = {"foreign_net": 60, "trust_net": 40, "dealer_net": -20,
                "foreign_trade": 30, "trust_trade": 20, "dealer_trade": -10}
        self.assertEqual(got["futContractsDate"], (D1, {
            "futures_inst": {c: inst for c in ("台指期", "電子期", "金融期")},
            "futures_inst_small": {c: inst for c in ("小台", "微台")}}))
        self.assertEqual(got["callsAndPutsDate"][1], {
            "options_inst_cp": {"買權": inst, "賣權": inst},
            "options_inst": {"臺指選擇權": dict.fromkeys(inst, 0)}})
        lt = {"oi": 12345, "buy5_all": 5500, "buy5": 5000, "buy10_all": 9900, "buy10": 9000,
              "sell5_all": 3300, "sell5": 3000, "sell10_all": 4400, "sell10": 4000}
        self.assertEqual(got["largeTraderFutQry"][1], {"futures_lt": {
            c: lt for c in ("台指期", "電子期", "金融期")}})
        self.assertEqual(got["largeTraderOptQry"][1], {"options_lt": {"臺指Call": lt, "臺指Put": lt}})
        night = {"foreign_net": 30, "trust_net": 20, "dealer_net": -10}   # 夜盤的淨額是交易淨額
        self.assertEqual(got["futContractsDateAh"][1], {"fut_night_inst": {
            c: night for c in ("台指", "小台", "微台")}})
        self.assertEqual(got["callsAndPutsDateAh"][1], {"fut_night_opt": {"買權": night, "賣權": night}})

    def test_only_needed_pages_and_plain_commands(self):
        orca = FakeOrca(day_pages())
        self.run_web(orca)
        self.assertEqual(orca.opened, list(DAY_PAGES))
        self.assertEqual({tuple(c[1:3]) if c[1] in ("tab", "identity") else c[1]
                          for c in orca.commands},
                         {("identity", "get"), ("tab", "create"), ("tab", "show"),
                          ("tab", "close"), "goto", "wait", "eval"})
        self.when("2026-12-28 15:31")                 # 已經有了就不再開
        again = FakeOrca(day_pages())
        self.run_web(again)
        self.assertEqual(again.commands, [])


class NoDataTest(Base):
    def test_wrong_date(self):
        for kw in ({"day": D0}, {"day": D2}, {"day": D1, "box": D0},
                   {"day": D0, "box": D1}):
            with self.subTest(kw):
                self.conn.execute("DELETE FROM taifex_web_open")
                out = self.run_web(FakeOrca(day_pages(**kw)))
                self.assertEqual(self.local(), set())
                self.assertIn("期貨法人: 頁面日期是", out)
                self.assertNotIn("失敗", out)

    def test_missing_party_or_zero(self):
        for kw in ({"who": ("自營商", "投信")}, {"who": ("自營商", "外資")},
                   {"who": ("投信", "外資")}, {"who": ("自營商", "外資", "外資")}, {"zero": True}):
            with self.subTest(kw):
                self.conn.execute("DELETE FROM taifex_web_open")
                self.conn.execute("DELETE FROM taifex_web")
                self.run_web(FakeOrca({**day_pages(), "futContractsDate": html("futContractsDate", D1, **kw),
                                       "callsAndPutsDate": html("callsAndPutsDate", D1, **kw)}))
                self.assertEqual(self.local(), {"futures_lt", "options_lt"})

    def test_large_trader_incomplete(self):
        for old, new in (("金融期貨(TF", "其他期貨(TF"), ("12,345", "0")):
            with self.subTest(old):
                self.conn.execute("DELETE FROM taifex_web_open")
                self.conn.execute("DELETE FROM taifex_web")
                self.run_web(FakeOrca({**day_pages(), "largeTraderFutQry": html(
                    "largeTraderFutQry", D1, edit=lambda s: s.replace(old, new))}))
                self.assertEqual(self.local(), {*web.ITEMS["day"], "futures_inst_small"} - {"futures_lt"})

    def test_header_or_numbers_changed(self):
        """欄位標題換掉、淨額對不上:當作沒資料,那一頁當天不再開,其他頁照常。"""
        for old, new in (("多空淨額", "多空比"), ("未平倉餘額", "其他"), ("<td rowspan=\"1\"> 60 </td>", "<td> 61 </td>")):
            with self.subTest(new):
                self.conn.execute("DELETE FROM taifex_web_open")
                self.conn.execute("DELETE FROM taifex_web")
                pages = {**day_pages(), "futContractsDate": html(
                    "futContractsDate", D1, edit=lambda s: s.replace(old, new))}
                self.when("2026-12-28 15:10")
                self.assertIn("taifex_web/期貨法人: 失敗", self.run_web(FakeOrca(pages)))
                self.assertNotIn("futures_inst", self.local())
                self.assertIn("options_inst_cp", self.local())
                self.when("2026-12-28 15:31")
                orca = FakeOrca(day_pages())
                self.run_web(orca)
                self.assertEqual(orca.opened, [])

    def test_retry_limit_and_gap(self):
        opened = {}
        for t in ("15:10", "15:15", "15:31", "16:15", "16:40", "17:30"):
            self.when(f"2026-12-28 {t}")
            orca = FakeOrca(day_pages(day=D0))
            self.run_web(orca)
            opened[t] = orca.opened.count("futContractsDate")
        self.assertEqual(opened, {"15:10": 1, "15:15": 0, "15:31": 1, "16:15": 1, "16:40": 0, "17:30": 0})

    def test_updated_on_second_try(self):
        self.run_web(FakeOrca(day_pages(day=D0)))
        self.when("2026-12-28 15:31")
        self.run_web(FakeOrca(day_pages()))
        self.assertIn("futures_inst", self.local())


class StopTest(Base):
    def test_challenge_403_abnormal_stop_for_the_day(self):
        cases = {
            "真人驗證": {"status": 403, "title": "Just a moment...", "html": "<div id='challenge-form'>"},
            "真人驗證 ": {"status": 200, "html": html("futContractsDate", D1) + "<div class='cf-turnstile'>"},
            "網頁回應 403": {"status": 403, "title": "403 Forbidden", "html": "<h1>403</h1>"},
            "網頁回應 503": {"status": 503, "title": "x", "html": "x"},
            "異常頁": {"title": "系統維護", "html": "x"},
            "異常頁(": {"url": "https://www.taifex.com.tw/cht/index", "html": html("futContractsDate", D1)}}
        for why, page in cases.items():
            with self.subTest(why):
                self.conn.execute("DELETE FROM taifex_web_open")
                self.when("2026-12-28 15:10")
                orca = FakeOrca({**day_pages(), "futContractsDate": page})
                out = self.run_web(orca)
                self.assertIn(why.strip(), out)
                self.assertIn("今天不再開期交所網頁,改用備援", out)
                self.assertEqual(orca.opened, ["futContractsDate"])     # 立刻停,其他頁也不開
                self.assertEqual(self.local(), set())
                self.when("2026-12-28 16:15")
                later = FakeOrca(day_pages())
                self.run_web(later)
                self.assertEqual(later.commands, [])                    # 當天不再試
        self.when("2026-12-29 08:10")
        self.run_web(FakeOrca(night_pages(D2)))                         # 隔天恢復
        self.assertEqual(self.local(), {"fut_night_inst", "fut_night_opt"})


    def test_manual_read_also_stops_the_day(self):
        import sqlite3
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d, mock.patch.object(store, "DB_PATH", Path(d) / "t.db"):
            bad = FakeOrca({"futContractsDate": {"status": 403, "title": "Just a moment...", "html": ""}})
            with sqlite3.connect(store.DB_PATH) as conn:
                tw_calendar.init(conn)
            with mock.patch.object(web.subprocess, "run", bad), \
                    mock.patch.object(store, "connect", lambda: sqlite3.connect(store.DB_PATH)):
                with self.assertRaisesRegex(web.Blocked, r"特徵 Just a moment,回應 403"):
                    web.main(["read", "futContractsDate"])
                with self.assertRaisesRegex(RuntimeError, "今天已停用"):
                    web.main(["read", "futContractsDateAh"])
            self.assertEqual((bad.opened, bad.live), (["futContractsDate"], {}))


class HaltTest(Base):
    """累計兩個不同交易日遇到真人驗證 → 自動停用到人工 resume。"""
    CHALLENGE = {"status": 403, "title": "Just a moment...", "html": ""}

    def visit(self, when, page=None):
        """在 when 跑一輪(夜盤頁或日盤頁給 page,沒給就是正常頁),回傳 (開了哪些頁, 紀錄)。"""
        self.when(when)
        pages = {**day_pages(when[:10]), **night_pages(when[:10])}
        orca = FakeOrca({p: page or h for p, h in pages.items()})
        out = self.run_web(orca)
        return orca.opened, out

    def resume(self):
        out = StringIO()
        with mock.patch.object(store, "connect", lambda: self.conn), redirect_stdout(out):
            web.main(["resume"])
        return out.getvalue()

    def test_two_trading_days(self):
        out = self.visit("2026-12-28 15:10", self.CHALLENGE)[1]
        self.assertNotIn("自動停用", out)
        self.assertEqual(self.visit("2026-12-28 16:15"), ([], ""))      # 同一天不再開,也不重複算
        opened, out = self.visit("2026-12-30 15:10", self.CHALLENGE)    # 不必連續
        self.assertEqual(len(opened), 1)
        self.assertIn("2026-12-28、2026-12-30 共 2 個交易日遇到真人驗證或 403,已自動停用", out)
        for t in ("2026-12-31 08:10", "2026-12-31 15:10", "2027-01-05 15:10"):
            opened, out = self.visit(t)
            self.assertEqual(opened, [], t)
            self.assertIn("已自動停用;人工執行 python3 -m core.taifex_web resume", out)

    def test_resume(self):
        self.visit("2026-12-28 15:10", self.CHALLENGE)
        self.visit("2026-12-29 15:10", self.CHALLENGE)
        self.when("2026-12-29 16:00")
        self.assertIn("已重新啟用", self.resume())
        self.assertEqual(self.visit("2026-12-29 16:15"), ([], ""))      # 當天的停用不因此解除
        self.assertTrue(self.visit("2026-12-30 15:10", self.CHALLENGE)[0])
        self.assertTrue(self.visit("2026-12-31 15:10")[0])              # 重新起算,才 1 天

    def test_what_counts(self):
        """非交易日、不是驗證的異常(維護頁、503)只停當天,不累計。"""
        self.visit("2026-12-26 08:10", self.CHALLENGE)                  # 週六
        self.visit("2026-12-28 15:10", {"status": 503, "title": "x", "html": "x"})
        self.visit("2026-12-29 15:10", {"title": "系統維護", "html": "x"})
        self.visit("2026-12-30 15:10", {"status": 403, "title": "403 Forbidden", "html": "x"})
        opened, out = self.visit("2026-12-31 15:10")
        self.assertTrue(opened)
        self.assertNotIn("停用", out)

    def test_manual_read_refused_after_halt(self):
        self.visit("2026-12-28 15:10", self.CHALLENGE)
        self.visit("2026-12-29 15:10", self.CHALLENGE)
        self.when("2026-12-30 15:10")
        import sqlite3
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d, mock.patch.object(store, "DB_PATH", Path(d) / "t.db"):
            self.conn.commit()
            with sqlite3.connect(store.DB_PATH) as copy:
                self.conn.backup(copy)
            orca = FakeOrca(day_pages("2026-12-30"))
            with mock.patch.object(web.subprocess, "run", orca), \
                    self.assertRaisesRegex(RuntimeError, "已自動停用"):
                web.main(["read", "futContractsDate"])
            self.assertEqual(orca.commands, [])


SHIPPED = ("futContractsDate", "futContractsDateAh", "callsAndPutsDateAh")


class ShippedPagesTest(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(web, "OPEN", SHIPPED)
        p.start()
        self.addCleanup(p.stop)

    def test_only_these_pages(self):
        """實際設定:08:10 開夜盤期貨、選擇權頁,15:10 只開日盤期貨頁,一天共 3 次。"""
        for t, pages, items in (
                ("2026-12-28 08:10", NIGHT_PAGES, {"fut_night_inst", "fut_night_opt"}),
                ("2026-12-28 15:10", DAY_PAGES[:1], {"futures_inst"})):
            self.when(t)
            orca = FakeOrca({p: html(p, D1) for p in pages})
            self.run_web(orca)
            self.assertEqual(orca.opened, list(pages))
            self.assertLessEqual(items, self.local())
        for t in ("2026-12-28 08:40", "2026-12-28 15:30", "2026-12-28 18:05"):
            self.when(t)
            orca = FakeOrca()
            self.run_web(orca)
            self.assertEqual(orca.commands, [])
        with redirect_stdout(StringIO()):           # 沒列入的頁,手動也不開
            self.assertEqual(web.main(["read", "largeTraderFutQry"]), 2)

    def test_option_page_trouble_keeps_futures(self):
        """選擇權頁沒更新、改版、連不上、被擋:期貨照樣存好,08:40 只補選擇權。"""
        page = "callsAndPutsDateAh"
        for bad, retry in ((html(page, D0), True), ("nogo", True),
                           (html(page, D1, edit=lambda s: s.replace("權別", "類別")), False),
                           ({"status": 403, "title": "", "url": web.BASE + page}, False)):
            with self.subTest(str(bad)[:30]):
                self.conn.execute("DELETE FROM taifex_web_open")
                self.conn.execute("DELETE FROM taifex_web")
                self.when("2026-12-28 08:10")
                self.run_web(FakeOrca({"futContractsDateAh": html("futContractsDateAh", D1), page: bad}))
                self.assertEqual(self.local(), {"fut_night_inst"})
                self.when("2026-12-28 08:40")
                orca = FakeOrca(night_pages())
                self.run_web(orca)
                self.assertEqual(orca.opened, [page] if retry else [])
                self.assertEqual("fut_night_opt" in self.local(), retry)


class OrcaDownTest(Base):
    def test_falls_back_to_finmind(self):
        closed = json.dumps({"ok": False, "error": {"code": "runtime_unavailable"}})
        for down in (closed, "", "not json", FileNotFoundError(), subprocess.TimeoutExpired("orca", 45)):
            with self.subTest(str(down)):
                out = self.run_web(FakeOrca(down=down))
                self.assertIn("taifex_web: 失敗 — Orca", out)
                self.assertIn("本輪改用備援", out)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM taifex_web_open").fetchone(), (0,))
        self.close(D1)                                                  # 後面的來源照常
        data = fm_data(D1, D1)
        self.finmind = lambda url, params, **kw: ok([
            x for x in data.get(params["dataset"], []) if x["date"] == D1
            and x.get("futures_id", params["data_id"]) == params["data_id"]])
        self.when("2026-12-28 18:05")
        self.fetch(payload(D0))
        self.assertIn(D1, self.dates("futures_inst"))

    def test_page_hangs(self):
        """開頁後卡住:分頁照關、不當成被擋,下個時段可再試。"""
        self.run_web(FakeOrca({"futContractsDate": {"hang": True}}))
        self.when("2026-12-28 15:31")
        self.run_web(FakeOrca(day_pages()))
        self.assertIn("futures_inst", self.local())

    def test_offline(self):
        out = self.run_web(FakeOrca({"futContractsDate": {
            "goto_error": True, "status": None, "error": {"code": -105}, "title": "",
            "url": "chrome-error://chromewebdata/"}}))
        self.assertIn("連不上期交所網頁,本輪改用備援", out)

    def test_tab_not_attached_uses_another(self):
        """2026-12-28 08:17 實況:第一個分頁沒接上 → 換一個照樣讀到,只算開一次。"""
        orca = FakeOrca(day_pages(), dead=1)
        out = self.run_web(orca, left=["tab1"])
        self.assertIn("期貨法人: 資料日", out)
        self.assertIn("分頁沒關成 — Orca 沒開或指令失敗(browser_tab_not_found),下次再關", out)
        self.assertEqual(orca.opened.count("futContractsDate"), 1)
        # 下一次 Orca 補接上了:即使沒有頁要讀,也留著紀錄;有開頁時一併關掉
        self.assertEqual(self.tabs(), ["tab:tab1"])
        self.when("2026-12-29 15:10")
        later = FakeOrca(day_pages(D2), live={"tab1": None})
        later.n = 1
        self.assertNotIn("沒關成", self.run_web(later))
        self.assertEqual(self.tabs(), [])

    def test_tab_never_attached(self):
        """兩個都沒接上:沒連到期交所,不算開頁次數、不停用,下個時段再試。"""
        orca = FakeOrca(day_pages(), dead=2)
        out = self.run_web(orca, left=["tab1", "tab2"])
        self.assertIn("開了分頁但畫面沒接上,試了 2 次", out)
        self.assertIn("本輪改用備援", out)
        self.assertEqual(orca.opened, [])
        self.assertEqual(self.tabs(), ["tab:tab1", "tab:tab2"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM taifex_web_open WHERE page NOT LIKE 'tab:%'").fetchone(), (0,))
        self.when("2026-12-28 15:31")
        again = FakeOrca(day_pages())             # 分頁已自己消失:關不到也不在清單上 → 紀錄清掉
        self.assertNotIn("沒關成", self.run_web(again))
        self.assertEqual(self.tabs(), [])
        self.assertIn("futures_inst", self.local())

    def test_goto_fails_on_blank_page(self):
        """沒離開空白頁是 Orca 的問題,不可當成異常頁而停一整天。"""
        out = self.run_web(FakeOrca({"futContractsDate": "nogo"}))
        self.assertIn("失敗 — Orca 沒開或指令失敗(browser_error),本輪改用備援", out)
        self.when("2026-12-28 15:31")
        self.run_web(FakeOrca(day_pages()))
        self.assertIn("futures_inst", self.local())

    def test_goto_error_but_blocked(self):
        """前往時回錯誤、頁面其實是 403:仍要當成被擋,今天停用。"""
        out = self.run_web(FakeOrca({"futContractsDate": {
            "goto_error": True, "status": 403, "title": "", "url": "chrome-error://chromewebdata/"}}))
        self.assertIn("網頁回應 403,今天不再開期交所網頁", out)

    def tabs(self):
        return [p for (p,) in self.conn.execute(
            "SELECT page FROM taifex_web_open WHERE page LIKE 'tab:%' ORDER BY page")]

    def test_not_native_identity(self):
        orca = FakeOrca(day_pages(), identity="chrome")
        self.assertIn("不是 native,不開", self.run_web(orca))
        self.assertEqual(orca.opened, [])

    def test_never_raises(self):
        with mock.patch.object(web, "_run_pages", side_effect=KeyError("x")):
            self.assertIn("失敗 — KeyError", self.run_web(FakeOrca()))


class ScheduleTest(Base):
    def test_when(self):
        """日盤 15~18 點、夜盤 5~12 點;休市日不讀日盤;夜盤日期歸屬沿用早報規則。"""
        self.conn.execute("INSERT OR REPLACE INTO tw_holidays VALUES ('2026-12-25','x','放假',1)")
        for t, want in (("2026-12-28 08:10", (None, D1)), ("2026-12-28 15:10", (D1, None)),
                        ("2026-12-28 14:59", (None, None)), ("2026-12-28 18:05", (None, None)),
                        ("2026-12-28 21:30", (None, None)), ("2026-12-25 15:10", (None, None)),
                        ("2026-12-26 08:10", (None, D1)), ("2026-12-29 08:40", (None, D2))):
            self.when(t)
            self.assertEqual((web._target(self.conn, "day"), web._target(self.conn, "night")), want, t)


class PublicTest(Base):
    def outputs(self):
        return [(m.build_message(self.conn)) for m in SOURCES] + [
            dashboard._sec_futures(self.conn), dashboard._sec_options(self.conn)]

    def test_shipped_settings(self):
        import importlib
        fresh = importlib.util.module_from_spec(web.__spec__)
        web.__spec__.loader.exec_module(fresh)
        self.assertEqual((fresh.ENABLED, fresh.PUBLISH, fresh.OPEN),
                         (True, set(), SHIPPED))
        with mock.patch.object(web, "ENABLED", False):
            orca = FakeOrca(day_pages())
            self.assertEqual(self.run_web(orca), "")
            self.assertEqual(orca.commands, [])

    def test_local_only(self):
        """沒准許公開:正式資料表與所有圖文一個字都不變,也不存頁面原文。"""
        self.close(D1)
        self.fetch(payload(D0))
        before = self.formal(), self.outputs()
        store.save_raw.reset_mock()
        self.run_web(FakeOrca(day_pages()))
        self.when("2026-12-29 08:10")
        self.run_web(FakeOrca(night_pages(D2)))
        self.when("2026-12-28 15:10")
        self.assertEqual(self.local(), {*FORMAL, "futures_inst_small"})
        self.assertEqual((self.formal(), self.outputs()), before)
        store.save_raw.assert_not_called()

    def test_publish_day_only(self):
        self.close(D1)
        self.fetch(payload(D0))
        self.when("2026-12-28 08:10")
        with mock.patch.object(web, "PUBLISH", {"day"}):
            self.run_web(FakeOrca(night_pages()))
            self.when("2026-12-28 15:10")
            self.assertEqual(dashboard.chips_pre_missing(self.conn), ["期貨法人", "選擇權法人"])
            self.run_web(FakeOrca(day_pages()))
        self.assertEqual(dashboard.chips_pre_missing(self.conn), [])
        self.assertEqual(self.dates("fut_night_inst") + self.dates("fut_night_opt"), [])
        self.assertEqual(self.conn.execute(
            "SELECT foreign_net, foreign_trade FROM futures_inst WHERE contract='台指期' "
            f"AND data_date='{D1}'").fetchone(), (60, 30))
        asked = []                                     # 已有的不再問 FinMind
        self.finmind = lambda url, params, **kw: asked.append(params["dataset"]) or base.EMPTY
        self.fetch(payload(D0))
        self.assertFalse([d for d in asked if "Institutional" in d and "AfterHours" not in d])
        self.when("2026-12-29 08:10")                  # 隔天官方照樣覆寫
        self.fetch(payload(D1))
        self.assertIn(f"futures_inst 台指期 {D1}: 庫內原有數字與官方不同,以官方為準", self.out)

    def test_publish_night(self):
        self.when("2026-12-29 08:10")
        with mock.patch.object(web, "PUBLISH", {"night"}):
            self.run_web(FakeOrca(night_pages(D2)))
        self.assertEqual(sorted(self.conn.execute("SELECT * FROM fut_night_inst").fetchall()),
                         sorted((D2, c, 30, 20, -10) for c in ("台指", "小台", "微台")))
        self.assertEqual(len(self.dates("fut_night_opt")), 1)


if __name__ == "__main__":
    base.unittest.main()
