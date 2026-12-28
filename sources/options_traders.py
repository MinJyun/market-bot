"""資料源:期交所臺指選擇權的機構籌碼(整合兩張表)。

追蹤臺指選擇權,一則訊息同時呈現:
  1. 三大法人(外資/投信/自營)未平倉「多空淨額」—— 臺指選擇權整體,不分買賣權
     方向(該頁未依 Call/Put 拆分,與期交所公開統計口徑一致)。
  2. 三大法人「買賣權分計」—— 同上但依買權(Call)/賣權(Put)拆分的未平倉
     淨口數(外資買 Put 避險 vs 買 Call 追多的主要判讀)。
  3. 買權(Call)、賣權(Put)「所有契約」列的前五大/前十大交易人(特定法人)
     買方、賣方部位。Call/Put 方向意義相反(買 Call 偏多、買 Put 偏空/避險),
     故不併成單一淨部位,分別呈現大戶在兩邊的買賣口數。

日常抓取先走期交所開放資料(core/taifex.openapi),每天早上更新一次、只有前一
交易日;當天的三大法人由 FinMind 補(core/finmind.py),隔天早上再以官方覆寫。
大額交易人當天的要 FinMind 付費等級,沒有權限時就是前一交易日。
對外契約:NAME / fetch(conn) / backfill(conn, days) / build_message(conn)。

backfill 只涵蓋三大法人(未平倉與買賣權分計):optContractsDateExcel 與
callsAndPutsDateExcel 帶 queryDate 可查歷史,實測 2026-06-10 解析正常;
2026-12-25 起網頁拒絕程式存取,遇到就停下。
**大額交易人(十大交易人)不可回補** —— largeTraderOptQry 帶 queryDate 會把
頁面日期換掉但內容是「查無資料」,期交所該表只給最新一日;歷史只能每日累積。
"""
import time
from datetime import date, timedelta

from core import finmind, store, taifex

NAME = "options_traders"
LT_API = "OpenInterestOfLargeTradersOptions"                      # 大額交易人
INST_API = ("MarketDataOfMajorInstitutionalTraders"
            "DetailsOfOptionsContractsBytheDate")                 # 三大法人
CP_API = ("MarketDataOfMajorInstitutionalTraders"
          "DetailsOfCallsAndPutsBytheDate")                       # 買賣權分計
# 以下網頁版只剩 backfill 用
INST_URL = "https://www.taifex.com.tw/cht/3/optContractsDateExcel"
CP_URL = "https://www.taifex.com.tw/cht/3/callsAndPutsDateExcel"

# 大額交易人的 CallPut 欄 → 顯示名
CONTRACTS = {
    "買權": "臺指Call",
    "賣權": "臺指Put",
}
INST_CONTRACT = "臺指選擇權"  # 三大法人的商品名稱,不分 Call/Put
LT_COLS = ("contract,data_date,buy5,buy10,sell5,sell10,"
           "buy5_all,buy10_all,sell5_all,sell10_all,oi,fetched_at")
NET_COLS = ("data_date,foreign_net,trust_net,dealer_net,"
            "foreign_trade,trust_trade,dealer_trade,fetched_at")

SCHEMA = """
CREATE TABLE IF NOT EXISTS options_lt (
    contract   TEXT NOT NULL,
    data_date  TEXT NOT NULL,
    buy5   REAL, buy10  REAL, sell5  REAL, sell10  REAL,        -- 特定法人
    buy5_all REAL, buy10_all REAL, sell5_all REAL, sell10_all REAL,  -- 全部交易人
    oi     REAL,
    fetched_at TEXT,
    PRIMARY KEY (contract, data_date)
);
CREATE TABLE IF NOT EXISTS options_inst (
    contract   TEXT NOT NULL,
    data_date  TEXT NOT NULL,
    foreign_net REAL, trust_net REAL, dealer_net REAL,          -- 未平倉多空淨額(口)
    foreign_trade REAL, trust_trade REAL, dealer_trade REAL,    -- 全日交易買賣淨額(口)=日盤+夜盤
    fetched_at TEXT,
    PRIMARY KEY (contract, data_date)
);
CREATE TABLE IF NOT EXISTS options_inst_cp (
    cp         TEXT NOT NULL,      -- 買權 / 賣權
    data_date  TEXT NOT NULL,
    foreign_net REAL, trust_net REAL, dealer_net REAL,          -- 未平倉淨口數
    foreign_trade REAL, trust_trade REAL, dealer_trade REAL,    -- 全日交易買賣淨額(口)=日盤+夜盤
    fetched_at TEXT,
    PRIMARY KEY (cp, data_date)
);
"""


def init(conn):
    conn.executescript(SCHEMA)
    # 既有 DB 補欄(全日交易淨額);所有存取走具名欄位
    for t in ("options_inst", "options_inst_cp"):
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}
        for c in ("foreign_trade", "trust_trade", "dealer_trade"):
            if c not in cols:
                conn.execute(f"ALTER TABLE {t} ADD COLUMN {c} REAL")


# ================================================================ 抓取
def fetch(conn):
    fails = []
    # 1) 大額交易人
    try:
        dd, lt, raw = taifex.large_traders(LT_API, lambda x: (
            CONTRACTS.get(x["CallPut"]) if x["Contract"].strip() == "TXO" else None))
        if len(lt) != 2:
            raise RuntimeError(f"大額交易人契約不齊:只有 {'、'.join(lt)}")
        store.save_raw(NAME, dd, LT_API, "json", taifex.to_json(raw))
        store.replace_official(conn, "options_lt", LT_COLS, [
            (disp, dd, d["buy5"], d["buy10"], d["sell5"], d["sell10"],
             d["buy5_all"], d["buy10_all"], d["sell5_all"],
             d["sell10_all"], d["oi"], store.now()) for disp, d in lt.items()])
        print(f"[fetch] options_traders 大額: 資料日 {dd},{len(lt)} 契約")
        taifex.check_fresh(conn, dd)
    except Exception as e:
        fails.append("大額")
        print(f"[fetch] options_traders/大額: 失敗 — {e}")
    # 2) 三大法人
    try:
        dd, raw = taifex.openapi_latest(
            INST_API, lambda x: x["ContractCode"] == INST_CONTRACT)
        row = (INST_CONTRACT, dd, *taifex.inst_net(raw, "OpenInterest(Net)"),
               *taifex.inst_net(raw, "TradingVolume(Net)"), store.now())  # 後者為全日
        store.save_raw(NAME, dd, "optContracts", "json", taifex.to_json(raw))
        store.replace_official(conn, "options_inst", "contract," + NET_COLS, [row])
        print(f"[fetch] options_traders 三大法人: 資料日 {dd}")
        taifex.check_fresh(conn, dd)
    except Exception as e:
        fails.append("三大法人")
        print(f"[fetch] options_traders/三大法人: 失敗 — {e}")
    # 3) 三大法人買賣權分計
    try:
        dd, raw = taifex.openapi_latest(
            CP_API, lambda x: x["ContractCode"] == INST_CONTRACT)
        rows = []
        for side, code in (("買權", "CALL"), ("賣權", "PUT")):
            mine = [x for x in raw if x["CallPut"] == code]
            rows.append((side, dd, *taifex.inst_net(mine, "OpenInterest(Net)"),
                         *taifex.inst_net(mine, "TradingVolume(Net)"), store.now()))
        store.save_raw(NAME, dd, "callsAndPuts", "json", taifex.to_json(raw))
        store.replace_official(conn, "options_inst_cp", "cp," + NET_COLS, rows)
        print(f"[fetch] options_traders 買賣權分計: 資料日 {dd}")
        taifex.check_fresh(conn, dd)
    except Exception as e:
        fails.append("買賣權分計")
        print(f"[fetch] options_traders/買賣權分計: 失敗 — {e}")
    # 4) 官方還沒有的當日資料由 FinMind 補
    want = finmind.day_target(conn)

    def fill_lt(dd):
        rows = finmind.get("TaiwanOptionOpenInterestLargeTraders", "TXO", dd, dd)
        store.replace_official(conn, "options_lt", LT_COLS, [
            (disp, dd, *finmind.large_traders(
                [x for x in rows if x["put_call"].lower() == code], dd), store.now())
            for code, disp in (("call", "臺指Call"), ("put", "臺指Put"))])

    def cp(dd):
        return finmind.inst_net(
            finmind.get("TaiwanOptionInstitutionalInvestors", "TXO", dd, dd),
            dd, finmind.CALL_PUT, finmind.DAY)

    def fill_inst(dd):       # 不分買賣權 = 買權淨 − 賣權淨(2026-09~12 共 78 天與官方全部一致)
        both = cp(dd)
        store.replace_official(conn, "options_inst", "contract," + NET_COLS, [
            (INST_CONTRACT, dd, *(c - p for c, p in zip(both["買權"], both["賣權"])),
             store.now())])

    def fill_cp(dd):
        store.replace_official(conn, "options_inst_cp", "cp," + NET_COLS, [
            (side, dd, *v, store.now()) for side, v in cp(dd).items()])

    return finmind.fill_all(conn, NAME, fails, want, {
        "大額": ("options_lt", fill_lt),
        "三大法人": ("options_inst", fill_inst),
        "買賣權分計": ("options_inst_cp", fill_cp)})


def backfill(conn, days):
    """回補選擇權三大法人未平倉與買賣權分計(POST queryDate 可查歷史)。

    **大額交易人(十大交易人)不可回補**:largeTraderOptQry 帶 queryDate 雖然
    會把頁面日期換掉,內容卻是「查無資料」—— 期交所該表只提供最新一日
    (futures_traders 的同一頁也是如此)。
    """
    q = {"queryType": "1", "goDay": "", "doQuery": "1", "dateaddcnt": "",
         "commodityId": ""}
    for i in range(1, days + 1):
        d = date.today() - timedelta(days=i)
        if d.weekday() >= 5:
            continue
        qd = dict(q, queryDate=f"{d:%Y/%m/%d}")
        try:
            html = taifex.get(INST_URL, data=qd)
            dd = taifex.inst_date(html)
            if dd != d.isoformat():      # 假日查詢會回別天,跳過免得蓋錯日期
                continue
            inst = taifex.parse_inst(html).get(INST_CONTRACT) or {}
            tr = taifex.parse_inst(html, 4).get(INST_CONTRACT) or {}
            if inst:
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO options_inst "
                        "(contract,data_date,foreign_net,trust_net,dealer_net,"
                        "foreign_trade,trust_trade,dealer_trade,fetched_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (INST_CONTRACT, dd, inst.get("外資", 0),
                         inst.get("投信", 0), inst.get("自營商", 0),
                         tr.get("外資", 0), tr.get("投信", 0),
                         tr.get("自營商", 0), store.now()))
        except taifex.Refused as e:
            print(f"[backfill] options_traders: {e},中止")
            return
        except Exception as e:
            print(f"[backfill] options_traders 三大法人 {d}: 失敗 — {e}")
        time.sleep(2)      # 期交所路徑級限流,見 taifex-rate-limit
        try:
            html = taifex.get(CP_URL, data=qd)
            dd = taifex.inst_date(html)
            if dd != d.isoformat():
                continue
            cp = taifex.parse_inst_cp(html).get(INST_CONTRACT) or {}
            cpt = taifex.parse_inst_cp(html, 4).get(INST_CONTRACT) or {}
            now = store.now()
            with conn:
                for side, who in cp.items():
                    t = cpt.get(side, {})
                    conn.execute(
                        "INSERT OR REPLACE INTO options_inst_cp "
                        "(cp,data_date,foreign_net,trust_net,dealer_net,"
                        "foreign_trade,trust_trade,dealer_trade,fetched_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (side, dd, who.get("外資", 0), who.get("投信", 0),
                         who.get("自營商", 0), t.get("外資", 0),
                         t.get("投信", 0), t.get("自營商", 0), now))
            if cp:
                print(f"[backfill] options_traders {dd}:未平倉+買賣權分計")
        except taifex.Refused as e:
            print(f"[backfill] options_traders: {e},中止")
            return
        except Exception as e:
            print(f"[backfill] options_traders 買賣權分計 {d}: 失敗 — {e}")
        time.sleep(2)


# ================================================================ LINE 訊息
def build_message(conn):
    dates = [r[0] for r in conn.execute(
        "SELECT DISTINCT data_date FROM options_lt ORDER BY data_date DESC LIMIT 2")]
    idates = [r[0] for r in conn.execute(
        "SELECT DISTINCT data_date FROM options_inst ORDER BY data_date DESC LIMIT 2")]
    if not dates and not idates:
        return None, {}
    curr = dates[0] if dates else None       # 大額交易人的資料日,可能比三大法人舊
    prev = dates[1] if len(dates) > 1 else None
    icurr = idates[0] if idates else None
    iprev = idates[1] if len(idates) > 1 else None

    def row(dd, contract):
        r = conn.execute(
            "SELECT buy5,buy10,sell5,sell10,oi FROM options_lt "
            "WHERE contract=? AND data_date=?", (contract, dd)).fetchone()
        return r  # (買5,買10,賣5,賣10,oi) 特定法人 or None

    def inst(dd):
        return conn.execute(
            "SELECT foreign_net,trust_net,dealer_net FROM options_inst "
            "WHERE contract=? AND data_date=?", (INST_CONTRACT, dd)).fetchone()

    def chg(cur, contract, idx):
        if not prev:
            return ""
        p = row(prev, contract)
        return f"（{cur - p[idx]:+,.0f}）" if p else ""

    cpdd = conn.execute(
        "SELECT MAX(data_date) FROM options_inst_cp").fetchone()[0]
    head = max(filter(None, (curr, icurr)))
    lines = [f"📊 臺指選擇權機構籌碼 {head[5:].replace('-', '/')}"]
    if note := taifex.lag_note(conn, {"三大法人": icurr, "Call/Put 三大法人": cpdd,
                                      "未平倉口數、前五大/前十大": curr}):
        lines.append(note)
    ic = inst(icurr) if icurr else None
    if ic:
        ip = inst(iprev) if iprev else None
        fchg = f"（前日{ic[0] - ip[0]:+,.0f}）" if ip else ""
        lines.append(f"三大法人淨(不分買賣權):外資{ic[0]:+,.0f}{fchg} "
                     f"投信{ic[1]:+,.0f} 自營{ic[2]:+,.0f}")
    if cpdd:
        cps = {r[0]: r[1:] for r in conn.execute(
            "SELECT cp, foreign_net, trust_net, dealer_net "
            "FROM options_inst_cp WHERE data_date=?", (cpdd,))}
        for side, label in (("買權", "Call"), ("賣權", "Put")):
            if side in cps:
                fo, tr, de = cps[side]
                lines.append(f"　{label}淨OI:外資{fo:+,.0f} 投信{tr:+,.0f} "
                             f"自營{de:+,.0f}")
    lines.append("(所有契約·前五大/前十大特定法人)")
    for disp in CONTRACTS.values():
        r = row(curr, disp) if curr else None
        if not r:
            continue
        b5, b10, s5, s10, oi = r
        lines.append(f"▍{disp} 未平倉 {oi:,.0f} 口")
        lines.append(f"　前五大 買{b5:,.0f} 賣{s5:,.0f}")
        lines.append(f"　前十大 買{b10:,.0f}{chg(b10, disp, 1)} "
                     f"賣{s10:,.0f}{chg(s10, disp, 3)}")
    # 大額交易人的日期不列入,原因同 futures_traders
    return "\n".join(lines), {"inst": icurr, "cp": cpdd}
