"""資料源:期交所期貨的機構籌碼(整合兩張表)+ 外資台指期成本估算。

追蹤台指期/電子期/金融期,一則訊息同時呈現:
  1. 三大法人未平倉「多空淨額」(外資/投信/自營)—— 各身份別的整體淨部位。
  2. 大額交易人「前五大/前十大交易人(特定法人)」淨部位 —— 最大帳戶的集中度。
  3. 台指期外資損益估算(foreign_summary):分「未實現」(現有未平倉 vs 其估算
     均價)與「年度已實現」(減碼、翻向、轉倉、留倉到結算)。外資不分月份,
     轉倉期依全市場分月 OI 推估、以結算日實際留倉校正(見 _foreign_pnl)。
     **這是估算**:進出場價一律用結算價,趨勢參考用。

兩者母體不同:三大法人是把「所有外資(或投信/自營)帳戶」加總;大額交易人的
「特定法人」只看部位最大的前 5/10 個帳戶中的法人。故可能外資整體淨空、但前十大
(多為投信)淨多。擺在一起看才不會誤讀。

日常抓取先走期交所開放資料(core/taifex.openapi),每天早上更新一次、只有前一
交易日;當天的三大法人與價格由 FinMind 補(core/finmind.py),隔天早上再以官方
覆寫。大額交易人當天的要 FinMind 付費等級,沒有權限時就是前一交易日。backfill 仍走網頁版(「三大法人淨部位」與「台指期近月結算價」),
2026-12-25 起網頁拒絕程式存取,遇到就停下。
對外契約:NAME / fetch(conn) / backfill(conn, days) / build_message(conn)。
"""
import csv
import io
import time
from datetime import date, timedelta

from core import finmind, store, taifex

NAME = "futures_traders"
LT_API = "OpenInterestOfLargeTradersFutures"                       # 大額交易人
INST_API = ("MarketDataOfMajorInstitutionalTraders"
            "DetailsOfFuturesContractsBytheDate")                  # 三大法人
PRICE_API = "DailyMarketReportFut"                                 # 每日行情
# 以下網頁版只剩 backfill 用
INST_URL = "https://www.taifex.com.tw/cht/3/futContractsDateExcel"
PRICE_URL = "https://www.taifex.com.tw/cht/3/futDataDown"

# 期交所契約名稱(兩張表皆用此名)→ 顯示名。台指期為 TX+MTX/4+TMF/20 合併計。
CONTRACTS = {
    "臺股期貨": "台指期",
    "電子期貨": "電子期",
    "金融期貨": "金融期",
}
LT_CODES = {"TX": "台指期", "TE": "電子期", "TF": "金融期"}   # 大額交易人與 FinMind 用代號
LT_COLS = ("contract,data_date,buy5,buy10,sell5,sell10,"
           "buy5_all,buy10_all,sell5_all,sell10_all,oi,fetched_at")
INST_COLS = ("contract,data_date,foreign_net,trust_net,dealer_net,"
             "foreign_trade,trust_trade,dealer_trade,fetched_at")

SCHEMA = """
CREATE TABLE IF NOT EXISTS futures_lt (
    contract   TEXT NOT NULL,
    data_date  TEXT NOT NULL,
    buy5   REAL, buy10  REAL, sell5  REAL, sell10  REAL,        -- 特定法人
    buy5_all REAL, buy10_all REAL, sell5_all REAL, sell10_all REAL,  -- 全部交易人
    oi     REAL,
    fetched_at TEXT,
    PRIMARY KEY (contract, data_date)
);
CREATE TABLE IF NOT EXISTS futures_inst (
    contract   TEXT NOT NULL,
    data_date  TEXT NOT NULL,
    foreign_net REAL, trust_net REAL, dealer_net REAL,          -- 未平倉多空淨額(口)
    foreign_trade REAL, trust_trade REAL, dealer_trade REAL,    -- 全日交易買賣淨額(口)=日盤+夜盤
    fetched_at TEXT,
    PRIMARY KEY (contract, data_date)
);
CREATE TABLE IF NOT EXISTS fut_price (
    data_date   TEXT PRIMARY KEY,  -- YYYY-MM-DD
    month       TEXT,              -- 取用的契約月份(一般時段成交量最大者=近月)
    close       REAL,              -- 收盤價
    settle      REAL,              -- 結算價
    settle_next REAL               -- 同日次月結算價(轉倉價差 = 本欄 − settle)
);
CREATE TABLE IF NOT EXISTS fut_month_oi (
    data_date  TEXT NOT NULL,      -- YYYY-MM-DD
    month      TEXT NOT NULL,      -- 到期月份 YYYYMM(不含週契約)
    oi         REAL,               -- TX 一般時段收盤未沖銷口數(全市場,不分身份)
    settle     REAL,               -- 該月份當日結算價(結算日即最後結算價)
    PRIMARY KEY (data_date, month)
);
"""


def init(conn):
    conn.executescript(SCHEMA)
    # 既有 DB 補欄(全日交易淨額),新欄 ALTER 於表尾;所有存取走具名欄位
    cols = {r[1] for r in conn.execute("PRAGMA table_info(futures_inst)")}
    for c in ("foreign_trade", "trust_trade", "dealer_trade"):
        if c not in cols:
            conn.execute(f"ALTER TABLE futures_inst ADD COLUMN {c} REAL")
    if "settle_next" not in {r[1] for r in
                             conn.execute("PRAGMA table_info(fut_price)")}:
        conn.execute("ALTER TABLE fut_price ADD COLUMN settle_next REAL")
    if "settle" not in {r[1] for r in
                        conn.execute("PRAGMA table_info(fut_month_oi)")}:
        conn.execute("ALTER TABLE fut_month_oi ADD COLUMN settle REAL")


# ================================================================ 台指期價格
def _third_wed(month):
    """契約月份 YYYYMM 的第三個週三(到期日;遇假日順延的月份會早於實際)。"""
    first = date(int(month[:4]), int(month[4:]), 1)
    return first + timedelta(days=(2 - first.weekday()) % 7 + 14)


def _backfill_prices(conn, start: date, end: date):
    """網頁版 futDataDown 抓 TX 日行情 CSV(區間 ≤30 日)入庫;回傳筆數。"""
    raw = taifex.get_bytes(PRICE_URL, data={
        "down_type": "1", "commodity_id": "TX",
        "queryStartDate": f"{start:%Y/%m/%d}", "queryEndDate": f"{end:%Y/%m/%d}"})
    text = raw.decode("big5", errors="replace")
    return len(_save_prices(conn, [
        # 交易日期,契約,到期月份,開,高,低,收,漲跌,漲跌%,成交量,結算價,未平倉,…,交易時段
        (r[0].strip().replace("/", "-"), r[2].strip(), r[6], r[9], r[10], r[11])
        for r in csv.reader(io.StringIO(text))
        if len(r) >= 18 and r[1].strip() == "TX" and r[17].strip() == "一般"]))


def _fetch_prices(conn):
    """開放資料的 TX 一般時段行情入庫,回傳資料日。"""
    dd, rows = taifex.openapi_latest(PRICE_API, lambda x: (
        x["Contract"] == "TX" and x["TradingSession"] == "一般"))
    _save_prices(conn, [(dd, x["ContractMonth(Week)"], x["Last"], x["Volume"],
                         x["SettlementPrice"], x["OpenInterest"]) for x in rows])
    store.save_raw(NAME, dd, PRICE_API, "json", taifex.to_json(rows))
    return dd


def _finmind_prices(conn, want):
    """FinMind 的 TX 一般時段行情入庫;缺結算價、或近兩個月份缺未平倉就當還沒到齊。"""
    rows = sorted((x["contract_date"], x) for x in finmind.futures_daily(conn)
                  if x["date"] == want and x["trading_session"] == "position"
                  and x["contract_date"].isdigit() and x["volume"])
    if not rows:
        raise finmind.NotYet("尚未公布")
    live = [x for m, x in rows if _third_wed(m).isoformat() > want]
    if len(live) < 2 or not all(x["settlement_price"] for x in live) \
            or not all(x["open_interest"] for x in live[:2]):
        raise finmind.NotYet("未到齊(缺結算價或未平倉)")
    # FinMind 以 0 表示沒有值;到期月份當天沒有結算價,由 _save_prices 以收盤近似
    _save_prices(conn, [(want, m, x["close"] or None, x["volume"],
                         x["settlement_price"] or None, x["open_interest"])
                        for m, x in rows])


def _save_prices(conn, rows):
    """rows: [(日期, 契約月份, 收盤, 成交量, 結算價, 未平倉)] 一般時段 → 入庫的日期。"""
    best = {}       # dd -> (volume, month, close, settle)
    bymonth = {}    # dd -> {month: settle}  同日各月份,算轉倉價差用
    oirows = []     # (dd, month, oi, settle)  各月份未平倉與結算價,估轉倉用
    for dd, month, *vals in rows:
        if not month.isdigit():          # 排除價差組合(如 202608/202609)
            continue
        close, vol, settle, oi = map(taifex.num, vals)
        if settle is None and close is not None:
            # 結算日的到期月份沒有結算價(網頁版填 0,開放資料可能是 NULL)
            if dd < _third_wed(month).isoformat():
                raise RuntimeError(f"{dd} {month} 沒有結算價")
            settle = 0.0
        if None in (vol, close, settle):   # 當天沒成交的遠月
            continue
        bymonth.setdefault(dd, {})[month] = settle
        if oi is not None:
            # 結算日到期月份結算價欄為 0,以收盤價近似最後結算價(13:30 收盤,
            # 最後結算價為現貨最後 30 分鐘均價,兩者相近)
            oirows.append((dd, month, oi, settle or close))   # 未沖銷契約數
        if dd not in best or vol > best[dd][0]:
            best[dd] = (vol, month, close, settle)
    if best:
        rows = []
        for dd, (v, m, c, s) in best.items():
            later = sorted(x for x in bymonth[dd] if x > m)
            rows.append((dd, m, c, s, bymonth[dd][later[0]] if later else None))
        # 具名欄位:settle_next 是後來 ALTER 加的,positional INSERT 會錯位
        store.replace_official(
            conn, "fut_price", "data_date,month,close,settle,settle_next", rows, 1)
        store.replace_official(conn, "fut_month_oi", "data_date,month,oi,settle", oirows)
    return sorted(best)


# ================================================================ 成本估算
ROLL_WINDOW = 7   # 到期前幾天(日曆日)起視為轉倉期


def _foreign_pnl(conn, who="foreign"):
    """外資台指期分月部位估算:已實現 / 未實現分開。

    外資淨未平倉只有總數、不分月份,這裡假設**轉倉期(到期前 ROLL_WINDOW 天)
    外資近月/次月的比例與全市場相同**(fut_month_oi),其餘日子全部在近月:
    - 次月佔比每日增加的部分 = 當天轉過去的量:近月那份以近月結算價實現,
      次月那份以次月結算價建倉 → 次月均價由轉倉期逐日加權而成。
    - 結算日還留在近月的部分以最後結算價(近似為當日收盤)實現。
    - 非轉倉期:加碼以結算價攤入、減碼以結算價實現、翻向整筆實現後重建。
    出場/進場價一律用當日結算價(非實際成交價),只能當估算。

    回傳 (lots, events, last_date, start):
      lots  {月份: (口數 signed, 均價, 最新結算價)}
      events [(日期, 類別 '轉倉'|'結算'|'減碼'|'翻向', 月份, 口數 signed, 損益億)]
    """
    mons, expiry = {}, {}
    for dd, m, oi, st in conn.execute(
            "SELECT data_date, month, oi, settle FROM fut_month_oi "
            "WHERE settle > 0 ORDER BY data_date"):
        mons.setdefault(dd, {})[m] = (oi or 0, st)
        expiry[m] = dd                         # 最後出現日 = 到期日
    if not mons:
        return None
    import calendar
    last_dd = max(mons)
    for m, dd in expiry.items():               # 最新一天還在的月份尚未到期 → 第三個週三
        if dd == last_dd:
            y, mo = int(m[:4]), int(m[4:])
            weds = [d for d in range(1, calendar.monthrange(y, mo)[1] + 1)
                    if date(y, mo, d).weekday() == 2]
            expiry[m] = date(y, mo, weds[2]).isoformat()
    inst = conn.execute(
        f"SELECT data_date, {who}_net, {who}_trade FROM futures_inst "
        "WHERE contract='台指期' ORDER BY data_date").fetchall()
    rows = [(dd, p) for dd, p, _ in inst if dd in mons]
    if len(rows) < 2:
        return None
    # 校正:外資轉得比全市場快(2026-03~12 結算前一天全市場約 15% 還在近月,
    # 外資只剩 1~5%)。結算日「全日交易淨 − 淨OI Δ」= 外資實際留倉到結算的
    # 口數,反推外資轉倉進度相對全市場的倍數;進行中的轉倉用歷月中位數。
    ratio = {}
    for i in range(1, len(inst)):
        dd, pos, trade = inst[i]
        pdd, ppos = inst[i - 1][0], inst[i - 1][1]
        m = min(mons.get(dd, {}) or [""])      # 只看近月是否當天到期
        if (not m or expiry[m] != dd or trade is None or not ppos
                or pdd not in mons):
            continue
        pm = mons[pdd]
        nxt = min((x for x in pm if x > m), default=None)
        if not nxt or m not in pm:
            continue
        s_end = pm[nxt][0] / ((pm[m][0] + pm[nxt][0]) or 1)
        f_end = min(max(1 - (trade - (pos - ppos)) / ppos, 0.0), 1.0)
        if s_end > 0:
            ratio[m] = f_end / s_end
    default = sorted(ratio.values())[len(ratio) // 2] if ratio else 1.0
    lots, events, start = {}, [], rows[0][0]
    for dd, pos in rows:
        mm = mons[dd]
        live = sorted(mm)
        near, nxt = live[0], live[1]
        left = (date.fromisoformat(expiry[near]) - date.fromisoformat(dd)).days
        rolling = left <= ROLL_WINDOW
        if left == 0:                          # 結算日:近月已到期,淨部位全在次月
            target = {nxt: pos}
        elif rolling:
            s = mm[nxt][0] / ((mm[near][0] + mm[nxt][0]) or 1)
            s = min(s * ratio.get(near, default), 1.0)
            target = {near: pos * (1 - s), nxt: pos * s}
        else:
            target = {near: pos}
        for m in sorted(set(lots) | set(target)):
            cur, cost = lots.get(m, (0.0, 0.0))
            tgt = target.get(m, 0.0)
            price = mm[m][1] if m in mm else cost
            if cur and (tgt == 0 or (tgt > 0) != (cur > 0) or abs(tgt) < abs(cur)):
                closed = cur if (tgt == 0 or (tgt > 0) != (cur > 0)) else cur - tgt
                kind = ("結算" if m == near and left == 0 else
                        "轉倉" if m == near and rolling else
                        "翻向" if tgt and (tgt > 0) != (cur > 0) else "減碼")
                events.append((dd, kind, m, closed,
                               (price - cost) * closed * 200 / 1e8))
                cur -= closed
            if tgt and (not cur or (tgt > 0) == (cur > 0)) and abs(tgt) > abs(cur):
                cost = (cost * abs(cur) + price * (abs(tgt) - abs(cur))) / abs(tgt)
                cur = tgt
            if cur:
                lots[m] = (cur, cost)
            else:
                lots.pop(m, None)
    last = rows[-1][0]
    out = {m: (q, c, mons[last][m][1]) for m, (q, c) in lots.items()}
    return out, events, last, start


def foreign_summary(conn, who="foreign"):
    """推播用摘要:未平倉成本/未實現 + 年度已實現(含本月轉倉)。

    回傳 dict 或 None:cost(各月份估算部位按口數加權均價)、settle、pos、
    unreal(億)、year、ytd(年度已實現,億)、ytd_from(該年資料起算日)、date(算到哪天)、
    roll_month(本月轉倉+結算已實現,億)。
    """
    r = _foreign_pnl(conn, who)
    if not r:
        return None
    lots, events, last, start = r
    qty = sum(abs(q) for q, _, _ in lots.values())
    year = last[:4]
    ytd_from = max(start, f"{year}-01-01")
    return {
        "cost": sum(abs(q) * c for q, c, _ in lots.values()) / qty if qty else None,
        "settle": sum(abs(q) * st for q, _, st in lots.values()) / qty if qty else None,
        "pos": sum(q for q, _, _ in lots.values()),
        "unreal": sum((st - c) * q * 200 / 1e8 for q, c, st in lots.values()),
        "year": year, "ytd_from": ytd_from, "date": last,
        "ytd": sum(e[4] for e in events if e[0] >= ytd_from),
        "roll_month": sum(e[4] for e in events
                          if e[0][:7] == last[:7] and e[1] in ("轉倉", "結算")),
    }


# ================================================================ 抓取
def fetch(conn):
    fails = []
    # 1) 大額交易人
    try:
        dd, lt, raw = taifex.large_traders(
            LT_API, lambda x: LT_CODES.get(x["Contract"].strip()))
        if set(lt) != set(LT_CODES.values()):
            raise RuntimeError(f"大額交易人契約不齊:只有 {'、'.join(lt)}")
        store.save_raw(NAME, dd, LT_API, "json", taifex.to_json(raw))
        store.replace_official(conn, "futures_lt", LT_COLS, [
            (disp, dd, d["buy5"], d["buy10"], d["sell5"], d["sell10"],
             d["buy5_all"], d["buy10_all"], d["sell5_all"],
             d["sell10_all"], d["oi"], store.now()) for disp, d in lt.items()])
        print(f"[fetch] futures_traders 大額: 資料日 {dd},{len(lt)} 契約")
        taifex.check_fresh(conn, dd)
    except Exception as e:
        fails.append("大額")
        print(f"[fetch] futures_traders/大額: 失敗 — {e}")
    # 2) 三大法人
    try:
        dd, raw = taifex.openapi_latest(
            INST_API, lambda x: x["ContractCode"] in CONTRACTS)
        rows = []
        for name, disp in CONTRACTS.items():
            mine = [x for x in raw if x["ContractCode"] == name]
            rows.append((disp, dd, *taifex.inst_net(mine, "OpenInterest(Net)"),
                         # 全日交易淨額(供拆日盤=全日-夜盤)
                         *taifex.inst_net(mine, "TradingVolume(Net)"), store.now()))
        store.save_raw(NAME, dd, "futContracts", "json", taifex.to_json(raw))
        store.replace_official(conn, "futures_inst", INST_COLS, rows)
        print(f"[fetch] futures_traders 三大法人: 資料日 {dd},{len(rows)} 契約")
        taifex.check_fresh(conn, dd)
    except Exception as e:
        fails.append("三大法人")
        print(f"[fetch] futures_traders/三大法人: 失敗 — {e}")
    # 3) 台指期近月結算價
    try:
        dd = _fetch_prices(conn)
        print(f"[fetch] futures_traders 價格: 資料日 {dd}")
        taifex.check_fresh(conn, dd)
    except Exception as e:
        fails.append("價格")
        print(f"[fetch] futures_traders/價格: 失敗 — {e}")
    # 4) 官方還沒有的當日資料由 FinMind 補
    want = finmind.day_target(conn)

    def fill_lt(dd):
        rows = [(disp, dd, *finmind.large_traders(finmind.get(
                    "TaiwanFuturesOpenInterestLargeTraders", code, dd, dd), dd), store.now())
                for code, disp in LT_CODES.items()]
        store.replace_official(conn, "futures_lt", LT_COLS, rows)

    def fill_inst(dd):
        got = finmind.inst_net(
            [x for code in LT_CODES for x in finmind.get(
                "TaiwanFuturesInstitutionalInvestors", code, dd, dd)],
            dd, LT_CODES, finmind.DAY)
        store.replace_official(conn, "futures_inst", INST_COLS, [
            (disp, dd, *v, store.now()) for disp, v in got.items()])

    return finmind.fill_all(conn, NAME, fails, want, {
        "大額": ("futures_lt", fill_lt),
        "三大法人": ("futures_inst", fill_inst),
        "價格": ("fut_price", lambda dd: _finmind_prices(conn, dd))})


def backfill(conn, days, pace=3.0, max_blocked=6):
    """回補三大法人淨部位(POST 可查歷史)與台指期結算價;大額交易人不可回補。

    **被限流時要中止,不能當成假日跳過**:期交所擋人時回的是一頁沒有日期的
    短頁面(約 3.5 KB,正常頁 215 KB),`inst_date()` 回 None。原本的寫法
    `if dd != d.isoformat(): continue` 會把它當「假日」靜默跳過 ——
    2026-09-05 的 365 天回補就是這樣:抓到 2026-02-23 被擋,接著無聲跳過
    剩下 127 天,**一個失敗都沒印**,看起來像正常跑完。
    (同一輪的 options_traders 沒事,因為期交所的限流是路徑級的。)
    """
    # 已有的日期不重抓。期交所對此路徑有**請求配額**(實測約 134 次就被擋,
    # 間隔 2s 與 3s 皆然,所以不是速率而是次數),若照樣從今天往回重走,配額
    # 會全部花在已經有的資料上,永遠走不到缺的那段 —— 2026-09-05 連續兩次
    # 回補都卡在同一天(2026-02-23)就是這個原因,不是期交所不給舊資料
    # (直接查 2025-12-15 是拿得到的)。
    have = {r[0] for r in conn.execute(
        "SELECT data_date FROM futures_inst GROUP BY data_date"
        " HAVING COUNT(DISTINCT contract) >= ?", (len(CONTRACTS),))}
    blocked = 0
    for i in range(1, days + 1):
        d = date.today() - timedelta(days=i)
        if d.weekday() >= 5 or d.isoformat() in have:
            continue
        try:
            html = taifex.get(INST_URL, data={
                "queryType": "1", "goDay": "", "doQuery": "1",
                "dateaddcnt": "", "queryDate": f"{d:%Y/%m/%d}",
                "commodityId": ""})
            dd = taifex.inst_date(html)
            if dd is None:               # 頁面沒有日期 = 被擋,不是假日
                blocked += 1
                if blocked >= max_blocked:
                    print(f"[backfill] futures_traders: 連續 {blocked} 頁無日期,"
                          f"中止(多半被限流,冷卻後重跑)")
                    return
                time.sleep(pace)
                continue
            blocked = 0
            if dd != d.isoformat():      # 假日查詢會回別天,跳過避免蓋錯日期
                time.sleep(pace)
                continue
            inst = {n: w for n, w in taifex.parse_inst(html).items()
                    if n in CONTRACTS}
            # 全日交易淨額:與 fetch() 一致,回補也要帶(拆日盤=全日−夜盤要用)
            trade = {n: w for n, w in taifex.parse_inst(html, 4).items()
                     if n in CONTRACTS}
            if not inst:
                continue
            now = store.now()
            with conn:
                for name, who in inst.items():
                    tr = trade.get(name, {})
                    # 具名欄位。原本是 `VALUES (?,?,?,?,?,?)`,而 futures_inst
                    # 後來 ALTER 加了 *_trade 三欄變成 9 欄 —— 這行從那時起
                    # 就一直丟 "table has 9 columns but 6 values were supplied",
                    # 整個回補等於沒作用(fetch() 早就改具名了,backfill 沒跟上)。
                    conn.execute(
                        "INSERT OR REPLACE INTO futures_inst "
                        "(contract,data_date,foreign_net,trust_net,dealer_net,"
                        "foreign_trade,trust_trade,dealer_trade,fetched_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (CONTRACTS[name], dd, who.get("外資", 0),
                         who.get("投信", 0), who.get("自營商", 0),
                         tr.get("外資", 0), tr.get("投信", 0),
                         tr.get("自營商", 0), now))
            print(f"[backfill] futures_traders 三大法人 {dd}")
        except taifex.Refused as e:
            print(f"[backfill] futures_traders: {e},中止")
            return
        except Exception as e:
            print(f"[backfill] futures_traders {d}: 失敗 — {e}")
        # 0.4s 曾觸發 Cloudflare 對此路徑的 IP 限流(擋數小時)。2s 跑 365 天
        # 仍在第 134 天被擋,故預設放寬到 3s。
        time.sleep(pace)
    # 結算價:futDataDown 一次最多約 30 日,分段抓
    end = date.today()
    while (date.today() - end).days < days:
        start = max(end - timedelta(days=29),
                    date.today() - timedelta(days=days))
        try:
            n = _backfill_prices(conn, start, end)
            print(f"[backfill] futures_traders 價格 {start}~{end}:{n} 日")
        except taifex.Refused as e:
            print(f"[backfill] futures_traders 價格: {e},中止")
            return
        except Exception as e:
            print(f"[backfill] futures_traders 價格 {start}~{end}: 失敗 — {e}")
        if start <= date.today() - timedelta(days=days):
            break
        end = start - timedelta(days=1)
        time.sleep(0.4)


# ================================================================ LINE 訊息
def build_message(conn):
    dates = [r[0] for r in conn.execute(
        "SELECT DISTINCT data_date FROM futures_lt ORDER BY data_date DESC LIMIT 2")]
    idates = [r[0] for r in conn.execute(
        "SELECT DISTINCT data_date FROM futures_inst ORDER BY data_date DESC LIMIT 2")]
    if not dates and not idates:
        return None, {}
    curr = dates[0] if dates else None       # 大額交易人的資料日,可能比三大法人舊
    prev = dates[1] if len(dates) > 1 else None
    iprev = idates[1] if len(idates) > 1 else None

    def lt(dd, c):
        return conn.execute("SELECT buy5,buy10,sell5,sell10,oi FROM futures_lt "
                            "WHERE contract=? AND data_date=?", (c, dd)).fetchone()

    def inst(dd, c):
        return conn.execute(
            "SELECT foreign_net,trust_net,dealer_net FROM futures_inst "
            "WHERE contract=? AND data_date=?", (c, dd)).fetchone()

    icurr = idates[0] if idates else None

    def signed(v, chg=None):
        s = f"{v:+,.0f}"
        return s + (f"（前日{chg:+,.0f}）" if chg is not None else "")

    def netfmt(net, chg):
        s = f"{'淨多' if net >= 0 else '淨空'}{abs(net):,.0f}口"
        return s + (f"（前日{chg:+,.0f}）" if chg is not None else "")


    pnl = foreign_summary(conn)
    head = max(filter(None, (curr, icurr)))
    lines = [f"📊 期貨機構籌碼 {head[5:].replace('-', '/')}"]
    if note := taifex.lag_note(conn, {"三大法人": icurr, "未平倉口數、前五大/前十大": curr,
                                      "成本損益": pnl and pnl["date"]}):
        lines.append(note)
    for disp in CONTRACTS.values():
        block = []
        ic = inst(icurr, disp) if icurr else None
        if ic:
            ip = inst(iprev, disp) if iprev else None
            fchg = (ic[0] - ip[0]) if ip else None
            block.append(f"　三大法人淨:外資{signed(ic[0], fchg)} "
                         f"投信{ic[1]:+,.0f} 自營{ic[2]:+,.0f}")
        if disp == "台指期":
            for who, label in (("foreign", "外資"), ("trust", "投信")):
                f = foreign_summary(conn, who)
                if not f or not f["cost"]:
                    continue
                since = "" if f["ytd_from"].endswith("01-01") else f"({f['ytd_from'][5:].replace('-', '/')}起)"
                roll = f",本月轉倉{f['roll_month']:+,.0f}億" if f["roll_month"] else ""
                block.append(f"　{label}未平倉成本(估) {f['cost']:,.0f},未實現{f['unreal']:+,.1f}億,"
                             f"{f['year']}已實現{since}{f['ytd']:+,.0f}億{roll}")
        c = lt(curr, disp) if curr else None
        if c:
            b5, b10, s5, s10, oi = c
            p = lt(prev, disp) if prev else None
            n5, n10 = b5 - s5, b10 - s10
            c5 = (n5 - (p[0] - p[2])) if p else None
            c10 = (n10 - (p[1] - p[3])) if p else None
            block = [f"▍{disp} 未平倉 {oi:,.0f} 口"] + block
            block.append(f"　大戶前五大 {netfmt(n5, c5)}")
            block.append(f"　大戶前十大 {netfmt(n10, c10)}")
        elif block:
            block = [f"▍{disp}"] + block
        if block:
            lines += block
    price_dd = conn.execute(
        "SELECT MAX(data_date) FROM fut_price").fetchone()[0]
    # 大額交易人的日期不列入:它隔天早上才到,列入會讓休市日晚上重推一次舊圖
    return "\n".join(lines), {"inst": icurr, "price": price_dd}
