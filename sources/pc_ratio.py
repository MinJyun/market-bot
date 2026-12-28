"""資料源:期交所臺指選擇權 Put/Call Ratio(市場情緒指標)。

追蹤臺指選擇權(TXO)每日賣權/買權的成交量比與未平倉量比(%)。比率越高代表
賣權(Put)相對買權(Call)越多——常被視為避險/偏空訊號;反之偏多。

日常抓取走期交所開放資料(core/taifex.openapi):一次給約一個月的交易日,fetch
每次執行就順帶回補近況;每天早上更新一次,最新到前一交易日。當天的由 FinMind
的 TXO 逐契約行情加總(見 _from_finmind),隔天早上再以官方覆寫。
backfill 仍走網頁版,2026-12-25 起網頁拒絕程式存取,遇到就停下。
對外契約:NAME / fetch(conn) / backfill(conn, days) / build_message(conn)。
"""
import re
import time
from datetime import date, timedelta

from core import finmind, store, taifex

NAME = "pc_ratio"
API = "PutCallRatio"
URL = "https://www.taifex.com.tw/cht/3/pcRatio"   # 只剩 backfill 用

SCHEMA = """
CREATE TABLE IF NOT EXISTS pc_ratio (
    data_date  TEXT NOT NULL PRIMARY KEY,
    put_vol    REAL, call_vol REAL, vol_ratio REAL,
    put_oi     REAL, call_oi  REAL, oi_ratio  REAL,
    fetched_at TEXT
);
"""

COLS = "data_date,put_vol,call_vol,vol_ratio,put_oi,call_oi,oi_ratio,fetched_at"

ROW_RE = re.compile(
    r'<td align="center">(\d{4}/\d{1,2}/\d{1,2})</td>\s*'
    r'<td align="center">([\d,]+)</td>\s*'
    r'<td align="center">([\d,]+)</td>\s*'
    r'<td align="center">([\d.]+)</td>\s*'
    r'<td align="center">\s*([\d,]+)</td>\s*'
    r'<td align="center">\s*([\d,]+)</td>\s*'
    r'<td align="center">([\d.]+)</td>'
)


def init(conn):
    conn.executescript(SCHEMA)


def _to_iso(d):
    y, m, day = d.split("/")
    return f"{y}-{int(m):02d}-{int(day):02d}"


def _expiry(month):
    """契約代號的名目到期日:202612=第三個週三、202612W4=第四個週三、202612F4=第四個週五。"""
    kind, n = (month[6], int(month[7:])) if len(month) > 6 else ("W", 3)
    first = date(int(month[:4]), int(month[4:6]), 1)
    return first + timedelta(days=({"W": 2, "F": 4}[kind] - first.weekday()) % 7 + 7 * (n - 1))


def _from_finmind(conn, dd):
    """由 TXO 逐契約行情加總 dd 的成交量(日盤+夜盤)與未平倉(日盤)入庫。

    當天到期的契約官方不計入未平倉,FinMind 仍列著,以「整個契約沒有結算價且名目
    到期日已到」剔除。2026-12 的 18 個交易日(含 7 個到期日)與官方全部一致。
    """
    rows = finmind.get("TaiwanOptionDaily", "TXO", dd, dd)
    day = [x for x in rows if x["trading_session"] == "position"]
    if not day:
        raise finmind.NotYet("尚未公布")
    priced = {x["contract_date"] for x in day if x["settlement_price"]}
    blank = {x["contract_date"] for x in day} - priced
    if len(day) == len(rows) or any(_expiry(m).isoformat() > dd for m in blank):
        raise finmind.NotYet("未到齊(缺夜盤或結算價)")

    def total(part, field, cp):
        return float(sum(x[field] for x in part if x["call_put"] == cp))
    live = [x for x in day if x["contract_date"] in priced]
    pv, cv = (total(rows, "volume", cp) for cp in ("put", "call"))
    po, co = (total(live, "open_interest", cp) for cp in ("put", "call"))
    if not (pv and cv and po and co):
        raise finmind.NotYet("未到齊(成交量或未平倉為 0)")
    store.replace_official(conn, NAME, COLS, [
        (dd, pv, cv, round(pv / cv * 100, 2), po, co, round(po / co * 100, 2),
         store.now())], 1)


def fetch(conn):
    fails = []
    try:
        rows = taifex.openapi(API)
        now = store.now()
        store.replace_official(conn, NAME, COLS, [
            (x["Date"], float(x["PutVolume"]), float(x["CallVolume"]),
             float(x["PutCallVolumeRatio%"]), float(x["PutOI"]),
             float(x["CallOI"]), float(x["PutCallOIRatio%"]), now)
            for x in rows], 1)
        dd = max(x["Date"] for x in rows)
        store.save_raw(NAME, dd, API, "json", taifex.to_json(rows))
        print(f"[fetch] pc_ratio: {len(rows)} 個交易日(最新 {dd})")
        taifex.check_fresh(conn, dd)
    except Exception as e:
        print(f"[fetch] pc_ratio: 失敗 — {e}")
        fails.append("PC比")
    return finmind.fill_all(conn, NAME, fails, finmind.day_target(conn), {
        "PC比": (NAME, lambda dd: _from_finmind(conn, dd))})


def backfill(conn, days):
    """回補 P/C ratio。該頁支援 queryStartDate/queryEndDate 區間查詢,
    一次可取一整段,故依 30 天為一批往前走(不必逐日打)。"""
    end = date.today()
    first = date.today() - timedelta(days=days)
    while end >= first:
        start = max(first, end - timedelta(days=29))
        try:
            html = taifex.get(URL, data={"queryStartDate": f"{start:%Y/%m/%d}",
                                         "queryEndDate": f"{end:%Y/%m/%d}"})
            rows = ROW_RE.findall(html)
            now = store.now()
            with conn:
                for d, pv, cv, vr, po, co, oir in rows:
                    conn.execute(
                        "INSERT OR REPLACE INTO pc_ratio VALUES (?,?,?,?,?,?,?,?)",
                        (_to_iso(d), float(pv.replace(",", "")),
                         float(cv.replace(",", "")), float(vr),
                         float(po.replace(",", "")), float(co.replace(",", "")),
                         float(oir), now))
            print(f"[backfill] pc_ratio {start}~{end}:{len(rows)} 個交易日")
        except taifex.Refused as e:
            print(f"[backfill] pc_ratio: {e},中止")
            return
        except Exception as e:
            print(f"[backfill] pc_ratio {start}~{end}: 失敗 — {e}")
        end = start - timedelta(days=1)
        # 期交所對單一路徑有 Cloudflare 限流,間隔 >=2s(見 taifex-rate-limit)
        time.sleep(2)


def build_message(conn):
    rows = conn.execute(
        "SELECT data_date, put_vol, call_vol, vol_ratio, put_oi, call_oi, oi_ratio "
        "FROM pc_ratio ORDER BY data_date DESC LIMIT 2").fetchall()
    if not rows:
        return None, {}
    curr = rows[0]
    prev = rows[1] if len(rows) > 1 else None
    dd, pv, cv, vr, po, co, oir = curr

    def chg(idx):
        return f"（{curr[idx] - prev[idx]:+.2f}）" if prev else ""

    note = taifex.lag_note(conn, {"PC": dd})
    lines = [
        f"📊 臺指選擇權 Put/Call Ratio {dd[5:].replace('-', '/')}",
        *([note] if note else []),
        f"成交量比 {vr:.2f}%{chg(3)}（賣{pv:,.0f}／買{cv:,.0f}口）",
        f"未平倉比 {oir:.2f}%{chg(6)}（賣{po:,.0f}／買{co:,.0f}口）",
    ]
    return "\n".join(lines), {"date": dd}
