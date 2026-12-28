"""資料源:台指期夜盤(期交所盤後交易時段)。

期交所「盤後交易時段」15:00 開盤、次日凌晨 5:00 收盤,成交歸入**次一交易日**
的日期——所以早上 8 點抓到的「今日盤後」列,就是剛結束的夜盤。漲跌基準為
前一日結算價。夜盤反映歐美盤時段的台股預期,搭配國際總經在早上推播。

2026-12-25 起改用期交所開放資料與 FinMind(原因見 core/taifex.py、core/finmind.py):
- 行情:近月(成交量最大月份)開高低收/量。剛收盤的這一節由 FinMind
  TaiwanFuturesDaily「after_market」列補(日期同樣歸屬次一交易日);官方開放資料
  隔天早上 06:36 才有,到時覆寫。兩邊都沒有就標「無資料」,不拿前一晚的充數。
- 夜盤三大法人(期貨、選擇權):官方開放資料沒有提供;FinMind 有,但要 Backer 以上。
  等級不足時標「無資料」,升級後自動補上,不必改程式。**欄位依官方文件寫,尚未以
  真實資料驗過**,升級後先跑 finmind_check.py 對 2026-12-24 的舊數字。

對外契約:NAME / fetch(conn) / build_message(conn)。
"""
from datetime import date, datetime, timedelta

from core import finmind, store, taifex

NAME = "fut_night"
API = "DailyMarketReportFut"
NO_QUOTE = "無資料(期交所隔天早上才公布)"
NO_INST = "無資料(期交所開放資料沒有提供)"

# 期交所契約名 → (顯示名, 合併權重:相對台指的契約規模)
CONTRACTS = {
    "臺股期貨": ("台指", 1.0),
    "小型臺指期貨": ("小台", 0.25),
    "微型臺指期貨": ("微台", 0.05),
}

NET_COLS = "foreign_net,trust_net,dealer_net"

SCHEMA = """
CREATE TABLE IF NOT EXISTS fut_night (
    data_date TEXT PRIMARY KEY,   -- 歸屬交易日(夜盤於當日凌晨收盤)
    month     TEXT,               -- 取用的契約月份(成交量最大=近月)
    open REAL, high REAL, low REAL, close REAL,
    chg REAL, chg_pct REAL,       -- 漲跌(vs 前一日結算價)
    volume REAL
);
CREATE TABLE IF NOT EXISTS fut_night_month (
    data_date TEXT NOT NULL,      -- 歸屬交易日
    month     TEXT NOT NULL,      -- 契約月份 YYYYMM,或價差單 YYYYMM/YYYYMM
    close REAL, chg REAL,         -- 收盤、漲跌(價差單無漲跌 → NULL)
    volume REAL,
    PRIMARY KEY (data_date, month)
);
CREATE TABLE IF NOT EXISTS fut_night_inst (
    data_date TEXT NOT NULL,      -- 歸屬交易日
    contract  TEXT NOT NULL,      -- 台指/小台/微台
    foreign_net REAL, trust_net REAL, dealer_net REAL,  -- 夜盤交易淨額(口)
    PRIMARY KEY (data_date, contract)
);
CREATE TABLE IF NOT EXISTS fut_night_opt (
    data_date TEXT NOT NULL,
    cp        TEXT NOT NULL,      -- 買權 / 賣權
    foreign_net REAL, trust_net REAL, dealer_net REAL,  -- 夜盤交易淨額(口)
    PRIMARY KEY (data_date, cp)
);
"""


def init(conn):
    conn.executescript(SCHEMA)


def _save_quotes(conn, dd, rows):
    """rows: [(月份或價差單, 開, 高, 低, 收, 漲跌, 漲跌%, 量)] 夜盤 → 入庫。"""
    best, months = None, []     # months:各月份與價差單,結算週顯示次月用
    for mon, op, hi, lo, cl, ch, pct, vol in rows:
        if cl is None or not mon.replace("/", "").isdigit():   # 無成交
            continue
        months.append((dd, mon, cl, ch if mon.isdigit() else None, vol))
        if (mon.isdigit() and None not in (op, hi, lo, ch, pct)
                and (best is None or vol > best[-1])):
            best = (dd, mon, op, hi, lo, cl, ch, pct, vol)
    if not best:
        raise RuntimeError("查無夜盤行情")
    store.replace_official(
        conn, "fut_night", "data_date,month,open,high,low,close,chg,chg_pct,volume", [best], 1)
    store.replace_official(conn, "fut_night_month", "data_date,month,close,chg,volume", months)


def _finmind_quotes(conn, dd):
    rows = [x for x in finmind.futures_daily(conn) if x["date"] == dd
            and x["trading_session"] == "after_market" and x["volume"]]
    if not rows:
        raise finmind.NotYet("尚未公布")
    _save_quotes(conn, dd, [
        (x["contract_date"], *(float(x[k]) for k in (
            "open", "max", "min", "close", "spread", "spread_per", "volume"))) for x in rows])


def _finmind_inst(conn, dd):
    codes = {"TX": "台指", "MTX": "小台", "TMF": "微台"}
    got = finmind.inst_net(
        [x for c in codes for x in finmind.get(
            "TaiwanFuturesInstitutionalInvestorsAfterHours", c, dd, dd)],
        dd, codes, finmind.NIGHT)
    store.replace_official(conn, "fut_night_inst", "data_date,contract," + NET_COLS,
                           [(dd, name, *v) for name, v in got.items()])


def _finmind_opt(conn, dd):
    got = finmind.inst_net(
        finmind.get("TaiwanOptionInstitutionalInvestorsAfterHours", "TXO", dd, dd),
        dd, finmind.CALL_PUT, finmind.NIGHT)
    store.replace_official(conn, "fut_night_opt", "data_date,cp," + NET_COLS,
                           [(dd, side, *v) for side, v in got.items()])


def fetch(conn):
    fails = []
    try:
        dd, raw = taifex.openapi_latest(API, lambda x: (
            x["Contract"] == "TX" and x["TradingSession"] == "盤後"))
        _save_quotes(conn, dd, [
            (x["ContractMonth(Week)"], *(taifex.num(x[k]) for k in (
                "Open", "High", "Low", "Last", "Change", "%", "Volume"))) for x in raw])
        store.save_raw(NAME, dd, API, "json", taifex.to_json(raw))
        print(f"[fetch] fut_night 行情: 資料日 {dd}")
        taifex.check_fresh(conn, dd)
    except Exception as e:
        fails.append("行情")
        print(f"[fetch] fut_night/行情: 失敗 — {e}")
    if datetime.now().hour < 5:      # 這一節還在交易,FinMind 給的會是半節
        return store.fetch_result(NAME, fails, 1)
    want = expected_date(conn, date.today())
    got = {item: finmind.fill(conn, NAME, item, table, want, lambda dd: load(conn, dd))
           for item, table, load in (("行情", "fut_night", _finmind_quotes),
                                     ("期貨法人", "fut_night_inst", _finmind_inst),
                                     ("選擇權法人", "fut_night_opt", _finmind_opt))}
    if denied := [i for i in got if got[i] == "denied"]:
        store.unavailable(NAME, denied)
    return store.fetch_result(
        NAME, [i for i in got if i in fails or got[i] == "fail"], len(got),
        down="行情" in fails and got["行情"] != "ok")


def expected_date(conn, today):
    """早報該報的那節夜盤歸屬哪個交易日:今天,今天休市(週六)則為下一個交易日。"""
    from core import tw_calendar as cal
    d = today
    while not cal.is_trading_day(conn, d):
        d += timedelta(days=1)
    return d.isoformat()


def roll_detail(conn, dd, main):
    """結算週(近月到期前 7 天內)回傳另一個月份與價差單的夜盤行情,否則 None。

    main 為夜盤卡顯示的月份(成交量最大);回傳
    {"month", "close", "chg", "volume", "spread", "spread_close", "spread_vol"}。
    到期日 = 近月第三個週三(與日盤轉倉區塊同一假設)。
    """
    import calendar
    rows = {m: (c, ch, v) for m, c, ch, v in conn.execute(
        "SELECT month, close, chg, volume FROM fut_night_month WHERE data_date=?", (dd,))}
    singles = sorted(m for m in rows if m.isdigit())
    if len(singles) < 2:
        return None
    near, nxt = singles[:2]
    y, m = int(near[:4]), int(near[4:])
    weds = [d for d in range(1, calendar.monthrange(y, m)[1] + 1)
            if date(y, m, d).weekday() == 2]
    if not 0 <= (date(y, m, weds[2]) - date.fromisoformat(dd)).days <= 7:
        return None
    other = nxt if main == near else near
    c, ch, v = rows[other]
    sp = rows.get(f"{near}/{nxt}")
    return {"month": other, "close": c, "chg": ch, "volume": v,
            "spread": rows[nxt][0] - rows[near][0],
            "spread_close": sp[0] if sp else None, "spread_vol": sp[2] if sp else 0}


def build_message(conn):
    # 跨越休市的早報(週一、連假收假後)不報夜盤:那段期間台股沒開,DB 裡最新
    # 的夜盤是休市前最後一晚、且已在當時的早報報過,重貼會被當成新資料
    from datetime import date
    from core import tw_calendar as cal
    if cal.morning_mode(conn, date.today()) == "special":
        return None, {}
    row = conn.execute(
        "SELECT data_date, close, chg, chg_pct, high, low, volume, month "
        "FROM fut_night ORDER BY data_date DESC LIMIT 1").fetchone()
    exp = expected_date(conn, date.today())
    if not row or row[0] < exp:      # 剛收盤的那節還沒公布,不拿前一晚的充數
        return (f"🌙 台指期夜盤 {exp[5:].replace('-', '/')}(凌晨5點收盤)\n"
                f"行情:{NO_QUOTE}\n三大法人:{NO_INST}"), {
                    "date": exp, "quote": 0, "inst": 0, "opt": 0}   # 行情晚到時簽章會變,8:40 補發
    dd, close, chg, pct, high, low, vol, mon = row
    lines = [
        f"🌙 台指期夜盤 {dd[5:].replace('-', '/')}(凌晨5點收盤)",
        f"收盤 {close:,.0f}（{chg:+,.0f},{pct:+.2f}%）{int(mon[4:])}月",
        f"高 {high:,.0f} 低 {low:,.0f},成交 {vol:,.0f} 口",
    ]
    rd = roll_detail(conn, dd, mon)
    if rd:
        sp = (f",轉倉單 {rd['spread_vol']:,.0f} 口" if rd["spread_vol"] else "")
        lines.append(f"{int(rd['month'][4:])}月 {rd['close']:,.0f}（{rd['chg']:+,.0f}）"
                     f"量 {rd['volume']:,.0f}｜價差 {rd['spread']:+,.0f}{sp}")

    def who_fmt(fo, tr, de):
        return f"外資{fo:+,.0f} 投信{tr:+,.0f} 自營{de:+,.0f}"

    inst = {r[0]: r[1:] for r in conn.execute(
        "SELECT contract, foreign_net, trust_net, dealer_net "
        "FROM fut_night_inst WHERE data_date=?", (dd,))}
    if inst:
        lines.append("▍期貨夜盤淨額(口)")
        merged = [0.0, 0.0, 0.0]
        for name, (disp, weight) in CONTRACTS.items():
            if disp not in inst:
                continue
            vals = inst[disp]
            lines.append(f"　{disp} {who_fmt(*vals)}")
            for i, v in enumerate(vals):
                merged[i] += v * weight
        if len(inst) > 1:
            lines.append(f"　合併 {who_fmt(*merged)}"
                         "(台指+0.25小台+0.05微台)")
    opt = {r[0]: r[1:] for r in conn.execute(
        "SELECT cp, foreign_net, trust_net, dealer_net "
        "FROM fut_night_opt WHERE data_date=?", (dd,))}
    if opt:
        lines.append("▍臺指選擇權夜盤淨額(口)")
        for side, label in (("買權", "Call"), ("賣權", "Put")):
            if side in opt:
                lines.append(f"　{label} {who_fmt(*opt[side])}")
    if not inst and not opt:
        lines.append(f"三大法人:{NO_INST}")
    return "\n".join(lines), {"date": dd, "inst": len(inst), "opt": len(opt)}
