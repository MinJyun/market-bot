"""用 Orca 內建瀏覽器正常打開期交所網頁,讀頁面上的表格。

為什麼:FinMind 免費版的期貨三大法人約 18:00 才有,夜盤三大法人更只有期交所網頁有
(主人 2026-12-27 同意這個做法)。順位:本檔 → FinMind → 官方開放資料。

界線(改這個檔之前先讀):
- 就是一般開頁:browser identity 必須是 native;不改 user agent、不匯入 cookie、
  不加任何隱藏自動化的東西。身份不是 native 就不開。
- 看到真人驗證、403 或異常頁 → 立刻停、當天整站不再開、寫紀錄、走備援。
  不點驗證、不等它自己過、不重試。
- 累計 2 個不同交易日遇到真人驗證(或 403)→ 自動停用,人工執行 resume 才會再開。
  不為了避開驗證調整瀏覽器或開頁方式。
- 每頁每天最多開 3 次、間隔至少 10 分鐘;讀完一定關分頁。
- 先開空白分頁,確認 Orca 真的接上畫面才前往期交所(_tab 有說明)。
- 只有頁面日期等於要的交易日、欄位標題符合、三個身份別到齊才算有資料。

公開範圍:期交所條款要求引用或轉載先取得書面同意,而 reports/、data/ 會推上公開的
GitHub、圖文會發 LINE。所以讀到的一律只存 data/market.db(未入版控)的 taifex_web 表,只用在傳主人
Telegram 私訊的圖(dashboard.PRIVATE,也不入版控);
PUBLISH 有列的場次才會抄進正式資料表(= 進入公開圖文)。頁面原文不落地。

    python3 -m core.taifex_web show [YYYY-MM-DD]   # 看本機存的(預設最新各一天)
    python3 -m core.taifex_web read 頁名           # 只讀測試:開一頁印出來,不存數字(被擋才記停用)
    python3 -m core.taifex_web resume              # 自動停用後,由人決定重新啟用
"""
import json
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

from core import store, tw_calendar

ENABLED = True        # 正式排程要不要開瀏覽器
# 只開這些頁;PAGES 其餘的穩定後再加。期貨排前面:選擇權頁出狀況時期貨已經存好
OPEN = ("futContractsDate", "futContractsDateAh", "callsAndPutsDateAh")
PUBLISH = set()       # 准許進入公開圖文的場次:"day" 日盤、"night" 夜盤

ORCA = "/Applications/Orca.app/Contents/Resources/bin/orca"   # launchd 的 PATH 找不到,寫完整路徑
BASE = "https://www.taifex.com.tw/cht/3/"
MAX_OPEN, MIN_GAP = 3, timedelta(minutes=10)
HALT_DAYS = 2         # 累計幾個不同交易日被擋就自動停用
HOURS = {"day": (15, 18), "night": (5, 12)}      # 只在這些鐘點開 [起, 迄)

SCHEMA = """
CREATE TABLE IF NOT EXISTS taifex_web (       -- 瀏覽器讀到的數字,只存本機
    item       TEXT NOT NULL,                 -- 對應的正式資料表
    data_date  TEXT NOT NULL,
    name       TEXT NOT NULL,                 -- 契約或買賣權
    col        TEXT NOT NULL,                 -- 正式資料表的欄位
    value      REAL NOT NULL,
    fetched_at TEXT,
    PRIMARY KEY (item, data_date, name, col)
);
CREATE TABLE IF NOT EXISTS taifex_web_open (  -- 每天開頁次數;page='*' 且 stop 非空 = 整站停用;'resume' = 人工重新啟用;'tab:分頁' = 沒關成的分頁
    day  TEXT NOT NULL,
    page TEXT NOT NULL,
    n    INTEGER NOT NULL,
    last TEXT NOT NULL,
    stop TEXT,
    PRIMARY KEY (day, page)
);
"""


class OrcaDown(RuntimeError):
    """Orca 沒開、指令失敗或連不上網;本輪不再試。"""


class Blocked(RuntimeError):
    """真人驗證、403、異常頁;今天整站不再開。"""


class Changed(RuntimeError):
    """頁面正常但欄位對不上;這一頁今天不再開。"""


class NotYet(RuntimeError):
    """還不是要的那天,或身份別未到齊;下個時段可再試。"""


# ================================================================ 開頁
def _orca(*args):
    try:
        r = subprocess.run([ORCA, *args, "--json"], capture_output=True, text=True,
                           timeout=45, cwd=Path(__file__).parent.parent)
        j = json.loads(r.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
        raise OrcaDown(f"Orca 叫不動({e.__class__.__name__})") from None
    if not j.get("ok"):
        raise OrcaDown(f"Orca 沒開或指令失敗({(j.get('error') or {}).get('code')})")
    return j["result"]


def check_identity():
    who = _orca("browser", "identity", "get")["identity"]
    if (who.get("appliedMode"), who.get("configuredMode")) != ("native", "native"):
        raise OrcaDown("瀏覽器身份不是 native,不開")


_JS = ("JSON.stringify({url:location.href,title:document.title,"
       "html:document.documentElement.outerHTML})")


@contextmanager
def _tab(conn=None):
    """開一個空白分頁並確認能用,離開時關掉。

    2026-12-28 08:17:Orca 重啟後第一次開分頁,畫面沒接上,但 tab create 等 11 秒後照樣回
    成功,之後每個指令(含關閉)都是 browser_tab_not_found,留下一個空白分頁。所以先開空白頁
    試一下,不能用就換一個;這時還沒連到期交所,不算開頁次數。
    """
    opened = []
    try:
        for _ in range(2):
            opened.append(_orca("browser", "tab", "create", "--url", "about:blank")["browserPageId"])
            try:
                _orca("browser", "eval", "--page", opened[-1], "--expression", "1")
                break
            except OrcaDown as e:
                why = e
        else:
            raise OrcaDown(f"開了分頁但畫面沒接上,試了 2 次({why})")
        yield opened[-1]
    finally:
        old = [p[4:] for (p,) in conn.execute(
            "SELECT DISTINCT page FROM taifex_web_open WHERE page LIKE 'tab:%'")] if conn else []
        for tab in dict.fromkeys(opened + old):
            _close(conn, tab)


def _close(conn, tab):
    """關分頁;關不掉又還在清單上的記下來,下次再關。"""
    try:
        _orca("browser", "tab", "close", "--page", tab)
    except OrcaDown as e:
        try:
            left = any(t["browserPageId"] == tab for t in _orca("browser", "tab", "list")["tabs"])
        except OrcaDown:
            left = True
        if left:
            print(f"[fetch] taifex_web: 分頁沒關成 — {e}{',下次再關' if conn else ''}")
            if conn:
                _mark(conn, f"tab:{tab}")
            return
    if conn:
        with conn:
            conn.execute("DELETE FROM taifex_web_open WHERE page=?", (f"tab:{tab}",))


def read_page(page, tab):
    """在 tab 打開一頁,回傳 {status, error, url, title, html}。"""
    failed = OrcaDown("Orca 沒有前往網頁")
    try:
        _orca("browser", "goto", "--url", BASE + page, "--page", tab)
    except OrcaDown as e:                   # 連不上時停在錯誤頁,由 check_page 判斷
        failed = e
    _orca("browser", "wait", "--load", "domcontentloaded", "--timeout", "25000", "--page", tab)
    info = _orca("browser", "tab", "show", "--page", tab)
    info = info.get("tab", info)
    got = json.loads(_orca("browser", "eval", "--page", tab, "--expression", _JS)["result"])
    if got["url"].startswith(("about:", "data:")):
        raise failed
    return {"status": info.get("httpStatus"), "error": info.get("loadError"), **got}


# Cloudflare 驗證頁的標題與元件
_CHALLENGE = re.compile(r"Just a moment|Attention Required|請稍候|challenge-form|cf-turnstile|"
                        r"challenges\.cloudflare\.com|cf-chl-|Verify you are human|驗證您是人類|"
                        r"確認您是真人", re.I)


def check_page(page, got):
    """不是正常的期交所頁面就丟例外。"""
    if m := _CHALLENGE.search(got["title"]) or _CHALLENGE.search(got["html"]):
        raise Blocked(f"出現真人驗證(特徵 {m[0]},回應 {got['status']})")
    if got["error"] and not got["status"]:
        raise OrcaDown("連不上期交所網頁")
    if got["status"] != 200:
        raise Blocked(f"網頁回應 {got['status']}")
    if got["url"].split("?")[0] != BASE + page or "臺灣期貨交易所" not in got["title"]:
        raise Blocked("異常頁(網址或標題不對)")


# ================================================================ 解析
class _Tables(HTMLParser):
    """把每個 <table> 展開成二維文字(rowspan/colspan 補滿、去空白)。"""

    def __init__(self, html):
        super().__init__()
        self.tables, self._cell = [], None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table":
            self.tables.append([])
            self._span = {}                       # 欄 → (還要往下補幾列, 文字)
        elif tag == "tr" and self.tables:
            self.tables[-1].append([])
            self._fill()
        elif tag in ("td", "th") and self.tables and self.tables[-1]:
            self._cell = [int(a.get("rowspan") or 1), int(a.get("colspan") or 1), ""]

    def _fill(self):
        row = self.tables[-1][-1]
        while self._span.get(len(row), (0,))[0]:
            n, text = self._span[len(row)]
            self._span[len(row)] = (n - 1, text)
            row.append(text)

    def handle_data(self, data):
        if self._cell:
            self._cell[2] += data

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell:
            down, across, text = self._cell
            text, row = re.sub(r"\s+", "", text), self.tables[-1][-1]
            for _ in range(across):
                self._span[len(row)] = (down - 1, text)
                row.append(text)
            self._cell = None
            self._fill()


def page_date(html):
    """表格旁的日期;和查詢框的日期不一致就當作不可信。回傳 YYYY-MM-DD 或 None。"""
    shown = re.search(r"日期\s*(\d{4}/\d\d/\d\d)\s*<|<p class=\"12redbbb\">\s*(\d{4}/\d\d/\d\d)\s*<", html)
    box = re.search(r"<input[^>]*id=\"queryDate\"[^>]*value=\"(\d{4}/\d\d/\d\d)\"", html)
    if not shown or not box or (shown[1] or shown[2]) != box[1]:
        return None
    return box[1].replace("/", "-")


def _table(html, header):
    """標題列完全等於 header 的那張表,回傳資料列。"""
    for t in _Tables(html).tables:
        if t[:len(header)] == header:
            return t[len(header):]
    raise Changed("找不到欄位標題符合的表格")


def _int(s):
    if not re.fullmatch(r"-?[\d,]+", s):
        raise Changed(f"數字格式不對({s[:20]})")
    return float(s.replace(",", ""))


WHO = {"外資": "foreign", "投信": "trust", "自營商": "dealer"}


def _inst(html, names, cp=False, day=True):
    """三大法人頁 → {名稱: {foreign_net…}}。日盤:_net 為未平倉、_trade 為交易;夜盤:_net 為交易。"""
    three = ("買方", "賣方", "買賣差額") if cp else ("多方", "空方", "多空淨額")
    keys = ["序號", "商品名稱"] + ["權別"] * cp + ["身份別"]
    groups = ["交易口數與契約金額"] + ["未平倉餘額"] * day
    rows = _table(html, [[""] * len(keys) + [g for g in groups for _ in range(6)],
                         [""] * len(keys) + [x for x in three for _ in range(2)] * len(groups),
                         keys + ["口數", "契約金額"] * 3 * len(groups)])
    k, seen, out = len(keys), {}, {}
    for r in rows:
        name = names.get(r[1] + (r[2] if cp else "")) if len(r) == k + 6 * len(groups) else None
        if not name:
            continue
        vals, used = {}, False
        for g in range(len(groups)):
            buy, sell, net = (_int(r[k + 6 * g + i]) for i in (0, 2, 4))
            if buy - sell != net:
                raise Changed(f"{name} {r[k - 1]} 多空相減不等於淨額")
            vals["_trade" if day and g == 0 else "_net"] = net
            used = used or buy or sell
        seen.setdefault(name, {})[r[k - 1]] = bool(used)
        for kind, net in vals.items():
            out.setdefault(name, {})[WHO.get(r[k - 1], "?") + kind] = net
    for name in names.values():
        if set(seen.get(name, {})) != set(WHO):
            raise NotYet(f"{name} 身份別未到齊")
        if not any(seen[name].values()):
            raise NotYet(f"{name} 全為 0")
    return out


def _large(html, names):
    """大額交易人頁「所有契約」列 → {名稱: {buy5(特定法人), buy5_all(全部)…, oi}}。"""
    head = ["契約名稱", "到期月份(週別)"]
    who = ["前五大交易人合計(特定法人合計)"] * 2 + ["前十大交易人合計(特定法人合計)"] * 2
    rows = _table(html, [head + ["買方"] * 4 + ["賣方"] * 4 + ["全市場未沖銷部位數"],
                         head + who * 2 + ["全市場未沖銷部位數"],
                         head + ["部位數", "百分比"] * 4 + ["全市場未沖銷部位數"]])
    out = {}
    for r in rows:
        name = names.get(r[0].split("(")[0]) if len(r) == 11 and r[1] == "所有契約" else None
        if not name:
            continue
        d = out[name] = {"oi": _int(r[10])}
        for i, col in ((2, "buy5"), (4, "buy10"), (6, "sell5"), (8, "sell10")):
            m = re.fullmatch(r"([\d,]+)\(([\d,]+)\)", r[i])
            if not m:
                raise Changed(f"部位格式不對({r[i][:20]})")
            d[col + "_all"], d[col] = _int(m[1]), _int(m[2])
    if set(out) != set(names.values()) or not all(d["oi"] for d in out.values()):
        raise NotYet("契約未到齊")
    return out


def _options(html):
    """買賣權分計;不分買賣權 = 買權淨 − 賣權淨(與官方一致,少開一頁)。"""
    cp = _inst(html, {"臺指選擇權買權": "買權", "臺指選擇權賣權": "賣權"}, cp=True)
    return {"options_inst_cp": cp, "options_inst": {
        "臺指選擇權": {c: v - cp["賣權"][c] for c, v in cp["買權"].items()}}}


def _small(html):
    """小台、微台三大法人,只給傳主人私訊的圖用;沒讀到不影響主要三個契約。"""
    try:
        return {"futures_inst_small": _inst(html, {"小型臺指期貨": "小台", "微型臺指期貨": "微台"})}
    except (NotYet, Changed):
        return {}


# 頁名 → (場次, 顯示名, 解析 html → {正式資料表: {名稱: {欄: 值}}})。只列圖文真正用到的頁,
# 三大法人排前面:大額交易人頁若出狀況不影響它
PAGES = {
    "futContractsDate": ("day", "期貨法人", lambda h: {"futures_inst": _inst(
        h, {"臺股期貨": "台指期", "電子期貨": "電子期", "金融期貨": "金融期"}), **_small(h)}),
    "callsAndPutsDate": ("day", "選擇權法人", _options),
    "largeTraderFutQry": ("day", "期貨大額", lambda h: {"futures_lt": _large(
        h, {"臺股期貨": "台指期", "電子期貨": "電子期", "金融期貨": "金融期"})}),
    "largeTraderOptQry": ("day", "選擇權大額", lambda h: {"options_lt": _large(
        h, {"臺指買權": "臺指Call", "臺指賣權": "臺指Put"})}),
    "futContractsDateAh": ("night", "期貨夜盤法人", lambda h: {"fut_night_inst": _inst(
        h, {"臺股期貨": "台指", "小型臺指期貨": "小台", "微型臺指期貨": "微台"}, day=False)}),
    "callsAndPutsDateAh": ("night", "選擇權夜盤法人", lambda h: {"fut_night_opt": _inst(
        h, {"臺指選擇權買權": "買權", "臺指選擇權賣權": "賣權"}, cp=True, day=False)}),
}
ITEMS = {"day": ("futures_inst", "options_inst", "options_inst_cp", "futures_lt", "options_lt"),
         "night": ("fut_night_inst", "fut_night_opt")}
MAIN = {"futContractsDate": "futures_inst", "callsAndPutsDate": "options_inst_cp",
        "largeTraderFutQry": "futures_lt", "largeTraderOptQry": "options_lt",
        "futContractsDateAh": "fut_night_inst", "callsAndPutsDateAh": "fut_night_opt"}


def parse(page, got, want=None):
    """檢查並解析一頁 → (資料日, {正式資料表: …})。want 給定時日期必須完全相同。"""
    check_page(page, got)
    dd = page_date(got["html"])
    if want and dd != want:
        raise NotYet(f"頁面日期是 {dd or '不明'},要的是 {want}")
    return dd, PAGES[page][2](got["html"])


# ================================================================ 排程用
def _target(conn, session):
    """現在該讀哪一天的;不在時段內回 None。"""
    lo, hi = HOURS[session]
    today = date.today()
    if not lo <= datetime.now().hour < hi:
        return None
    if session == "night":
        from sources.fut_night import expected_date
        return expected_date(conn, today)
    return today.isoformat() if tw_calendar.is_trading_day(conn, today) else None


def _has(conn, table, dd):
    where = ("FROM taifex_web WHERE item=? AND data_date=?", (table, dd))
    return bool(conn.execute(f"SELECT 1 {where[0]}", where[1]).fetchone() or conn.execute(
        f"SELECT 1 FROM {table} WHERE data_date=?", (dd,)).fetchone())


def _halted(conn):
    """累計 HALT_DAYS 個不同交易日被擋就回傳停用說明,否則 None;人工 resume 後重新起算。"""
    days = [d for (d,) in conn.execute(
        "SELECT day FROM taifex_web_open WHERE page='*' "
        "AND (stop LIKE '出現真人驗證%' OR stop LIKE '網頁回應 403%') AND last > COALESCE("
        "(SELECT MAX(last) FROM taifex_web_open WHERE page='resume'), '') ORDER BY day").fetchall()
        if tw_calendar.is_trading_day(conn, date.fromisoformat(d))]
    if len(days) < HALT_DAYS:
        return None
    return (f"{'、'.join(days)} 共 {len(days)} 個交易日遇到真人驗證或 403,已自動停用;"
            "人工執行 python3 -m core.taifex_web resume 才會再開")


def _may_open(conn, page):
    day = date.today().isoformat()
    if conn.execute("SELECT 1 FROM taifex_web_open WHERE day=? AND page='*'", (day,)).fetchone():
        return False
    r = conn.execute("SELECT n, last, stop FROM taifex_web_open WHERE day=? AND page=?",
                     (day, page)).fetchone()
    return not r or (r[0] < MAX_OPEN and not r[2]
                     and datetime.now() - datetime.fromisoformat(r[1]) >= MIN_GAP)


def _mark(conn, page, opened=0, stop=None):
    with conn:
        conn.execute(
            "INSERT INTO taifex_web_open VALUES (?,?,?,?,?) ON CONFLICT(day,page) DO UPDATE "
            "SET n=n+excluded.n, last=excluded.last, stop=COALESCE(excluded.stop, stop)",
            (date.today().isoformat(), page, opened, store.now(), stop))


def run(conn):
    """每輪抓取前呼叫一次:讀該讀的頁、存本機、把准許公開的抄進正式資料表。

    任何狀況都不丟例外也不影響結束碼——沒讀到就由後面的 FinMind、官方開放資料補。
    """
    if not ENABLED:
        return
    conn.executescript(SCHEMA)
    try:
        _run_pages(conn)
    except OrcaDown as e:
        print(f"[fetch] taifex_web: 失敗 — {e},本輪改用備援")
    except Exception as e:
        print(f"[fetch] taifex_web: 失敗 — {e.__class__.__name__},本輪改用備援")
    publish(conn)


def _run_pages(conn):
    if why := _halted(conn):
        print(f"[fetch] taifex_web: {why},本輪改用備援")
        return
    ready = False
    for page in OPEN:
        session, title, _ = PAGES[page]
        want = _target(conn, session)
        if not want or _has(conn, MAIN[page], want) or not _may_open(conn, page):
            continue
        if ready:
            time.sleep(3)
        else:
            check_identity()
            ready = True
        try:
            with _tab(conn) as tab:
                _mark(conn, page, opened=1)
                got = read_page(page, tab)
            save(conn, *parse(page, got, want))
            print(f"[fetch] taifex_web {title}: 資料日 {want},"
                  f"{'' if session in PUBLISH else '只存本機'}")
        except NotYet as e:
            print(f"[fetch] taifex_web {title}: {e},先用備援")
        except Changed as e:
            _mark(conn, page, stop=str(e))
            print(f"[fetch] taifex_web/{title}: 失敗 — {e},今天不再開這頁,改用備援")
        except Blocked as e:
            _mark(conn, "*", stop=str(e))
            print(f"[fetch] taifex_web/{title}: 失敗 — {e},今天不再開期交所網頁,改用備援")
            if why := _halted(conn):
                print(f"[fetch] taifex_web: {why}")
            return


def save(conn, dd, items):
    with conn:
        conn.executemany("INSERT OR REPLACE INTO taifex_web VALUES (?,?,?,?,?,?)", [
            (item, dd, name, col, v, store.now())
            for item, rows in items.items() for name, vals in rows.items()
            for col, v in vals.items()])


def publish(conn):
    """准許公開的場次:正式資料表還沒有的日期,由本機表抄過去。"""
    for item in (i for s in PUBLISH for i in ITEMS[s]):
        info = [r[1] for r in conn.execute(f"PRAGMA table_info({item})")]
        key = "cp" if "cp" in info else "contract"
        for (dd,) in conn.execute(
                "SELECT DISTINCT data_date FROM taifex_web WHERE item=? AND data_date NOT IN "
                f"(SELECT data_date FROM {item})", (item,)).fetchall():
            rows = {}
            for name, col, v in conn.execute(
                    "SELECT name, col, value FROM taifex_web WHERE item=? AND data_date=?", (item, dd)):
                rows.setdefault(name, {})[col] = v
            cols = [c for c in info if c in next(iter(rows.values()))]
            stamp = ["fetched_at"] if "fetched_at" in info else []
            store.replace_official(conn, item, ",".join([key, "data_date", *cols, *stamp]), [
                (name, dd, *(v[c] for c in cols), *(store.now() for _ in stamp))
                for name, v in rows.items()])


# ================================================================ 給傳主人私訊的圖用(不公開)
def local(conn, item, dd):
    """本機讀到的某一天 → {名稱: {欄: 值}};沒有就是空的,不拿別天代替。"""
    conn.executescript(SCHEMA)
    out = {}
    for name, col, v in conn.execute(
            "SELECT name, col, value FROM taifex_web WHERE item=? AND data_date=?", (item, dd)):
        out.setdefault(name, {})[col] = v
    return out


def why_missing(conn, page):
    """今天這一頁為什麼沒有資料(給人看的短句)。"""
    conn.executescript(SCHEMA)
    if _halted(conn):
        return "期交所網頁多次出現真人驗證,已自動停用"
    got = {p: (n, stop) for p, n, stop in conn.execute(
        "SELECT page, n, stop FROM taifex_web_open WHERE day=? AND page IN ('*', ?)",
        (date.today().isoformat(), page))}
    n, stop = got.get("*") or got.get(page) or (0, None)
    if stop:
        return "期交所" + ("" if stop.startswith("網頁") else "網頁") + stop.split("(")[0]
    return "期交所網頁沒有讀到當天資料" if n else "瀏覽器沒有打開期交所網頁"


# ================================================================ 指令
def _stopped():
    """現在不可以開頁的原因(自動停用或今天停用),沒有則 None(唯讀)。"""
    import sqlite3
    if not store.DB_PATH.exists():
        return None
    conn = sqlite3.connect(f"file:{store.DB_PATH}?mode=ro", uri=True)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='taifex_web_open'").fetchone():
        return None                        # 還沒跑過
    r = conn.execute("SELECT stop FROM taifex_web_open WHERE day=? AND page='*'",
                     (date.today().isoformat(),)).fetchone()
    return _halted(conn) or (f"今天已停用({r[0]})" if r else None)


def _print(dd, items):
    for item, rows in items.items():
        print(f"{dd} {item}")
        for name, vals in rows.items():
            print(f"  {name}: " + " ".join(f"{c}={v:+,.0f}" for c, v in vals.items()))


def main(argv):
    if argv[:1] == ["read"] and len(argv) == 2 and argv[1] in OPEN:
        if stop := _stopped():
            raise RuntimeError(stop)
        check_identity()
        try:
            with _tab() as tab:
                got = read_page(argv[1], tab)
            _print(*parse(argv[1], got))
        except Blocked as e:                # 手動讀到也算數:今天排程與手動都不再開
            conn = store.connect()
            conn.executescript(SCHEMA)
            _mark(conn, "*", stop=str(e))
            raise
        return 0
    if argv == ["resume"]:
        conn = store.connect()
        conn.executescript(SCHEMA)
        with conn:
            conn.execute("INSERT OR REPLACE INTO taifex_web_open VALUES (?,'resume',0,?,NULL)",
                         (date.today().isoformat(), store.now()))
        print("已重新啟用,被擋天數重新起算;今天若已停用,明天才會再開")
        return 0
    if argv[:1] == ["show"]:
        import sqlite3
        conn = sqlite3.connect(f"file:{store.DB_PATH}?mode=ro", uri=True)
        got = {}
        try:
            for item, dd, name, col, v in conn.execute(
                    "SELECT item, data_date, name, col, value FROM taifex_web t WHERE data_date="
                    "COALESCE(?, (SELECT MAX(data_date) FROM taifex_web WHERE item=t.item))",
                    (argv[1] if len(argv) > 1 else None,)):
                got.setdefault(dd, {}).setdefault(item, {}).setdefault(name, {})[col] = v
        except sqlite3.OperationalError:
            pass
        for dd in sorted(got):
            _print(dd, got[dd])
        if not got:
            print("本機沒有資料")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except RuntimeError as e:
        sys.exit(f"沒讀到:{e}")
