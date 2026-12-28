"""共用 SQLite 連線與原始檔落地。各資料源的建表(init)由 main.py 統一呼叫。"""
import sqlite3
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).parent.parent / "data"
DB_PATH = BASE / "market.db"
REPORTS = Path(__file__).parent.parent / "reports"


def now() -> str:
    """入庫用時間戳(fetched_at)。"""
    return datetime.now().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    BASE.mkdir(exist_ok=True)
    return sqlite3.connect(DB_PATH)


# 本輪抓取的部分失敗:["來源/子項", ...],main.py 寫進 fetch_status.json
PARTIAL = []


# 官方沒有提供、FinMind 等級也不足的子項:["來源/子項", ...];不算失敗
UNAVAILABLE = []


def unavailable(source: str, items: list):
    UNAVAILABLE.extend(f"{source}/{x}" for x in items)
    print(f"[fetch] {source} {'、'.join(items)}: 官方沒有提供,FinMind 會員等級沒有權限,略過")


def replace_official(conn, table: str, cols: str, rows: list, nkey: int = 2):
    """官方資料入庫(覆寫);與庫內同一天的數字不同就寫進紀錄。cols 前 nkey 欄為主鍵。"""
    names = cols.split(",")
    for r in rows:
        old = conn.execute(
            f"SELECT {cols} FROM {table} WHERE "
            + " AND ".join(f"{c}=?" for c in names[:nkey]), r[:nkey]).fetchone()
        diff = [f"{c} {o}→{n}" for c, o, n in zip(names[nkey:], (old or ())[nkey:], r[nkey:])
                if c != "fetched_at" and o is not None and o != n]
        if diff:
            print(f"[fetch] {table} {' '.join(r[:nkey])}: 庫內原有數字與官方不同,"
                  f"以官方為準 — {'、'.join(diff)}")
    with conn:
        conn.executemany(f"INSERT OR REPLACE INTO {table} ({cols}) VALUES "
                         f"({','.join('?' * len(names))})", rows)


def fetch_result(source: str, fails: list, total: int, down: bool = None) -> list:
    """多子項來源的 fetch 回傳值:整個來源算失敗才回 [source](影響結束碼)。

    部分失敗不影響結束碼(推播照常),但印出「部分失敗」並記進 PARTIAL。
    子項的錯誤行須印成「[fetch] 來源/子項: 失敗 — 原因」(名稱不可有空格),
    外部的排程體檢靠這個格式認出是哪一項。
    """
    if not fails:
        return []
    if len(fails) == total if down is None else down:
        return [source]
    PARTIAL.extend(f"{source}/{f}" for f in fails)
    print(f"[fetch] {source}: 部分失敗({len(fails)}/{total}) — {'、'.join(fails)}")
    return []


def save_raw(source: str, data_date: str, name: str, ext: str, content: bytes):
    """原始回應落檔 data/raw/<source>/<data_date>/<name>.<ext>，供重新解析備查。"""
    d = BASE / "raw" / source / data_date
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.{ext}").write_bytes(content)
