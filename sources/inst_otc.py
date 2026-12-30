"""資料源:三大法人上櫃買賣超 + 上櫃逐股籌碼(TPEx 櫃買中心)。

LINE 訊息只用「三大法人買賣金額彙總表」:外資/投信/自營每日在上櫃市場的
買賣超金額(正=買超、負=賣超)。與 inst_spot(上市)互補——中小型股籌碼
主要在上櫃,只看上市會漏掉法人在中小型股的動向。

另抓三張逐股表入庫(不出 LINE,供 my_chips 交叉上櫃持股):
- insti/dailyTrade:逐股三大法人買賣超(股)→ inst_otc_stock
- margin/balance:逐股融資融券餘額(張)→ margin_otc_stock
- margin/sbl:逐股借券賣出餘額(股,版面同 TWSE TWT93U)→ margin_otc_stock

TPEx 開放 JSON、無 bot 防護,標準 requests 即可。可回補歷史。
對外契約:NAME / fetch(conn) / backfill(conn, days) / build_message(conn)。
"""
from datetime import date

import requests

from core import store
from core.twse import UA, backfill_days, fetch_recent, to_int

NAME = "inst_otc"
BASE = "https://www.tpex.org.tw/www/zh-tw"
URL = f"{BASE}/insti/summary"
STOCK_URL = f"{BASE}/insti/dailyTrade"
MARGIN_URL = f"{BASE}/margin/balance"
SBL_URL = f"{BASE}/margin/sbl"

SCHEMA = """
CREATE TABLE IF NOT EXISTS inst_otc (
    data_date  TEXT PRIMARY KEY,   -- YYYY-MM-DD
    foreign_net REAL, trust_net REAL, dealer_net REAL, total_net REAL,  -- 元
    fetched_at TEXT
);
CREATE TABLE IF NOT EXISTS inst_otc_stock (
    data_date   TEXT NOT NULL,
    code        TEXT NOT NULL,
    name        TEXT,
    foreign_net REAL, trust_net REAL, dealer_net REAL, total_net REAL,  -- 股
    PRIMARY KEY (data_date, code)
);
CREATE TABLE IF NOT EXISTS margin_otc_stock (
    data_date  TEXT NOT NULL,
    code       TEXT NOT NULL,
    name       TEXT,
    fin_prev   REAL, fin_bal   REAL,                 -- 融資餘額(張)
    short_prev REAL, short_bal REAL,                 -- 融券餘額(張)
    sbl_prev   REAL, sbl_bal   REAL,                 -- 借券賣出餘額(股)
    PRIMARY KEY (data_date, code)
);
"""


def init(conn):
    conn.executescript(SCHEMA)


def _rows(url, d: date, **extra):
    """回傳 (d 這天的資料列, 原始 bytes);還沒公布、或回的是別天的,資料列為空。"""
    r = requests.get(url, params={"date": f"{d:%Y/%m/%d}", "response": "json",
                                  **extra}, headers=UA, timeout=30)
    r.raise_for_status()
    t = (r.json().get("tables") or [{}])[0]
    same = t.get("date") == f"{d.year - 1911}/{d:%m/%d}"        # 民國年
    return (t.get("data") or []) if same else [], r.content


def _summary(d: date):
    """三大法人買賣金額彙總表(下午公布)→ (data_date, 淨額 dict, raw) 或 None。"""
    rows, raw = _rows(URL, d, type="Daily")
    net = {}
    for row in rows:
        name = row[0].strip()
        if name == "外資及陸資合計":
            net["外資"] = to_int(row[3])
        elif name == "投信":
            net["投信"] = to_int(row[3])
        elif name == "自營商合計":
            net["自營"] = to_int(row[3])
        elif name.startswith("三大法人合計"):
            net["合計"] = to_int(row[3])
    return (d.isoformat(), net, raw) if len(net) == 4 else None


def _save_summary(conn, got):
    dd, net, raw = got
    store.save_raw(NAME, dd, "summary", "json", raw)
    with conn:
        conn.execute("INSERT OR REPLACE INTO inst_otc VALUES (?,?,?,?,?,?)",
                     (dd, net["外資"], net["投信"], net["自營"], net["合計"],
                      store.now()))


def _stocks(d: date):
    """逐股三大法人(股)→ (data_date, {代號: 值}, raw) 或 None。

    欄位為 7 組買/賣/買賣超——外資不含自營、外資自營、外資合計(idx10)、投信(idx13)、
    自營自行、自營避險、自營合計(idx22),最後一欄(idx23)為三大法人合計。
    """
    rows, raw = _rows(STOCK_URL, d, type="Daily", sect="EW")
    inst = {row[0].strip(): (row[1].strip(), to_int(row[10]), to_int(row[13]),
                             to_int(row[22]), to_int(row[23])) for row in rows}
    return (d.isoformat(), inst, raw) if inst else None


def _save_stocks(conn, got):
    dd, inst, raw = got
    store.save_raw(NAME, dd, "dailyTrade", "json", raw)
    with conn:
        conn.execute("DELETE FROM inst_otc_stock WHERE data_date=?", (dd,))
        conn.executemany(
            "INSERT INTO inst_otc_stock VALUES (?,?,?,?,?,?,?)",
            [(dd, code, *vals) for code, vals in inst.items()])
    return f",{len(inst)} 檔"


def _margins(d: date):
    """逐股資券(張)+借券賣出(股),晚上才公布;兩張表都有才算到齊,否則 None。"""
    # 前資餘額 idx2、資餘額 idx6、前券餘額 idx10、券餘額 idx14
    rows, raw = _rows(MARGIN_URL, d)
    if not rows:
        return None
    ms = {row[0].strip(): [row[1].strip(), to_int(row[2]), to_int(row[6]),
                           to_int(row[10]), to_int(row[14]), 0, 0] for row in rows}
    # 版面同 TWT93U:前日餘額 idx8、當日餘額 idx12
    rows, raw2 = _rows(SBL_URL, d)
    if not rows:
        return None
    for row in rows:
        entry = ms.setdefault(row[0].strip(),
                              [row[1].strip(), 0, 0, 0, 0, 0, 0])
        entry[5], entry[6] = to_int(row[8]), to_int(row[12])
    return d.isoformat(), ms, raw, raw2


def _save_margins(conn, got):
    dd, ms, raw, raw2 = got
    store.save_raw(NAME, dd, "balance", "json", raw)
    store.save_raw(NAME, dd, "sbl", "json", raw2)
    with conn:
        conn.execute("DELETE FROM margin_otc_stock WHERE data_date=?", (dd,))
        conn.executemany(
            "INSERT INTO margin_otc_stock VALUES (?,?,?,?,?,?,?,?,?)",
            [(dd, code, *vals) for code, vals in ms.items()])
    return f",{len(ms)} 檔"


# 公布時間不同,各自找最近一個有資料的交易日入庫,互不等待
PARTS = (("總表", _summary, _save_summary), ("逐股法人", _stocks, _save_stocks),
         ("逐股資券", _margins, _save_margins))


def fetch(conn):
    fails = [label for label, load, save in PARTS
             if fetch_recent(conn, f"{NAME}/{label}", load, save)]
    return store.fetch_result(NAME, fails, len(PARTS))


def fetch_today(conn):
    """只查今天的總表(先行版等現貨時重查用)。"""
    fetch_recent(conn, f"{NAME}/總表", _summary, _save_summary, lookback=1)


def backfill(conn, days):
    for label, load, save in PARTS:
        backfill_days(conn, f"{NAME}/{label}", load, save, days)


def build_message(conn):
    row = conn.execute(
        "SELECT data_date,foreign_net,trust_net,dealer_net,total_net "
        "FROM inst_otc ORDER BY data_date DESC LIMIT 1").fetchone()
    if not row:
        return None, {}
    dd, fo, tr, de, to = row

    def line(name, v):
        return f"{name} {'買超' if v >= 0 else '賣超'} {abs(v) / 1e8:,.1f} 億"

    text = "\n".join([
        f"📊 上櫃三大法人買賣超 {dd[5:].replace('-', '/')}",
        line("外資", fo), line("投信", tr), line("自營", de), line("合計", to),
    ])
    return text, {"date": dd}
