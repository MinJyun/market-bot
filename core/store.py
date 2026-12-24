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
