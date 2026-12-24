"""市場數據追蹤:排程抓取 → 存 → 推 LINE。

每個資料源是 sources/ 下的一個模組,實作 fetch/build_message
(及選配的 backfill/report)。資料源依主題分組(GROUPS),每組合併成「一則」
LINE 推播:ETF 持股獨立一則、法人籌碼(現貨→期貨→選擇權)合併一則。
daily 會先把所有來源抓齊,才組訊息推播。

用法:
    python3 main.py fetch                  # 抓各來源最新資料入庫
    python3 main.py backfill --days 10     # 回補歷史(支援的來源)
    python3 main.py report                 # 產出報告(支援的來源)
    python3 main.py notify [--dry-run]     # 推 LINE(dry-run 只印不發)
    python3 main.py daily                  # fetch + report + notify + 當日 md(排程用)
    --source active_etf                    # 只處理指定來源(可重複)
"""
import argparse
import json
import sys
from datetime import date, datetime

from core import notify as notifier
from core import store, tw_calendar
from sources import (active_etf, fedwatch, fut_night, futures_traders,
                     inst_otc, inst_spot, inst_stock, macro, margin,
                     market_index, my_chips, options_traders, pc_ratio)

# (去重/推播目標 key, md 區塊標題, 成員來源)。每組合併成一則 LINE。
# my_chips 只寫 Google Sheets、不出 LINE(build_message 恆回 None)。
GROUPS = [
    ("etf", "主動ETF持股", [active_etf]),
    ("chips", "法人籌碼", [market_index, inst_spot, inst_otc, margin,
                          futures_traders, options_traders, pc_ratio,
                          my_chips]),
    ("stocks", "個股籌碼", [inst_stock]),
    ("morning", "國際總經與夜盤", [macro, fedwatch, fut_night]),
    # 先行版:期貨/選擇權機構籌碼 15 點多公布即出圖,不等融資等較晚項目。
    # 成員與 chips 重疊(只重出這幾塊),推播/去重走獨立 key。
    ("chips_pre", "期貨選擇權先行版", [futures_traders, options_traders, pc_ratio]),
]
# 各組實發時窗 [起, 迄):morning 早上 8 點排程發(美股收盤+夜盤剛結束);
# chips 與 stocks 21:30 發——上櫃法人個股 18:00 尚未公布,提早發會在
# 21:30 因簽章更新而重發一次。其餘不限。md 彙整照寫、dry-run 不受限。
SEND_WINDOW = {"morning": (6, 12), "chips": (21, 24), "stocks": (21, 24),
               "chips_pre": (15, 21), "etf": (18, 24)}
# 這些組優先推圖(渲染成儀表板 PNG),圖成功就不再推重複的文字;圖失敗退回文字
IMAGE_GROUPS = {"morning", "chips", "chips_pre", "etf", "stocks"}
SOURCES = {s.NAME: s for _, _, members in GROUPS for s in members}


def _write_fetch_status(failures):
    """本輪抓取結果 data/fetch_status.json(只在 daily 寫,每輪覆蓋)。

    部分失敗刻意不反映在結束碼(見 store.fetch_result),要看這裡或 log。
    """
    (store.BASE / "fetch_status.json").write_text(json.dumps(
        {"time": store.now(), "failed": failures, "partial": store.PARTIAL},
        ensure_ascii=False, indent=1), encoding="utf-8")


def _write_daily_md(sections):
    """一天一份彙整檔 reports/<本機當天日期>/daily.md,含當天全部區塊。"""
    today = date.today().isoformat()
    out = store.REPORTS / today
    out.mkdir(parents=True, exist_ok=True)
    body = [f"# 每日市場籌碼 {today}", ""]
    if store.PARTIAL:
        body.append(f"> ⚠ 本輪部分抓取失敗:{'、'.join(store.PARTIAL)}\n")
    for title, text in sections:
        body.append(f"## {title}\n\n```\n{text}\n```\n")
    (out / "daily.md").write_text("\n".join(body), encoding="utf-8")
    print(f"[daily] 已寫入 {out / 'daily.md'}")


class _Stamped:
    """每行前綴時間戳。

    daily.log 原本沒有時間,排查「哪一步卡住」只能靠檔案 mtime 與 commit
    時間反推(2026-09-30 一輪跑了 27 分鐘就查不出慢在哪)。格式對齊
    daily_broker.log。子程序(git 等)直接寫 fd,不經過這裡,不受影響。
    """

    def __init__(self, stream):
        self._s = stream
        self._bol = True            # 目前是否在行首

    def write(self, text):
        if not text:
            return 0
        out = []
        for line in text.splitlines(keepends=True):
            if self._bol:
                out.append(datetime.now().strftime("[%m-%d %H:%M:%S] "))
            out.append(line)
            self._bol = line.endswith("\n")
        self._s.write("".join(out))
        return len(text)

    def __getattr__(self, name):
        return getattr(self._s, name)


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command",
                    choices=["fetch", "backfill", "report", "notify", "daily"])
    ap.add_argument("--source", action="append", choices=list(SOURCES),
                    help="只處理指定來源(可重複),預設全部")
    ap.add_argument("--days", type=int, default=10, help="backfill 回補天數")
    ap.add_argument("--dry-run", action="store_true", help="notify 只印不發")
    ap.add_argument("--catchup", action="store_true",
                    help="忽略推播時窗,補推今天該推而未推的(機器睡過排程時用;"
                         "重複由 notify 的簽章去重擋下)")
    args = ap.parse_args()
    # dry-run 印的是推播訊息本文,要能逐字元對照,不加時間戳
    if not args.dry_run:
        sys.stdout = _Stamped(sys.stdout)
        sys.stderr = _Stamped(sys.stderr)
    only = set(args.source) if args.source else None

    conn = store.connect()
    cfg = notifier.load_config()
    failures = []

    # 統一建表:report/notify 單獨執行(或跨來源查詢)也不會缺表
    for s in SOURCES.values():
        s.init(conn)
    # 交易日曆:早報分版與連假靜默都要用。證交所有限流,已有該年資料就不再抓;
    # 明年的表通常年底才公告,故只在 12 月順帶備妥
    tw_calendar.init(conn)
    tw_calendar.ensure(conn, date.today().year)
    if date.today().month == 12:
        tw_calendar.ensure(conn, date.today().year + 1)

    def active(s):
        return only is None or s.NAME in only

    # 1) 先把所有來源抓齊(發通知前確保資料完整)
    if args.command in ("fetch", "daily"):
        for s in SOURCES.values():
            if active(s):
                failures += [x if x == s.NAME else f"{s.NAME}:{x}"
                             for x in (s.fetch(conn) or [])]
        if args.command == "daily":
            _write_fetch_status(list(failures))
    if args.command == "backfill":
        for s in SOURCES.values():
            if active(s) and hasattr(s, "backfill"):
                s.backfill(conn, args.days)
    if args.command in ("report", "daily"):
        for s in SOURCES.values():
            if active(s) and hasattr(s, "report"):
                s.report(conn)

    # 2) 分組:每組合併成一則推播
    sections = []
    if args.command in ("notify", "daily"):
        for key, title, members in GROUPS:
            parts, sig = [], {}
            for m in members:
                if not active(m):
                    continue
                text, s = m.build_message(conn)
                if text:
                    parts.append(text)
                    sig[m.NAME] = s
            if not parts:
                continue
            combined = "\n\n".join(parts)
            if key != "chips_pre":   # 先行版內容與 chips 重複,不另存入 daily.md
                sections.append((title, combined))
            # 決定是否保留本輪:時窗未到,或先行版當日資料未齊(避免推殘缺)
            hold = None
            if not args.dry_run:
                # --catchup:時段被睡過去才補推,內容對不對由資料簽章決定,
                # 不該再被「現在幾點」擋下。重複送由 notify 去重負責
                if key in SEND_WINDOW and not args.catchup:
                    lo, hi = SEND_WINDOW[key]
                    if not (lo <= datetime.now().hour < hi):
                        hold = f"只在 {lo}~{hi} 點間推播"
                if hold is None and key == "morning":
                    # 台股連假期間靜默:收假後第一天的早報會涵蓋整段變化
                    if tw_calendar.morning_mode(conn, date.today()) == "skip":
                        hold = "台股連假期間"
                if hold is None and key == "chips_pre":
                    from core import dashboard
                    if not dashboard.chips_pre_ready(conn):
                        hold = "期貨/選擇權/PC 當日資料未齊"
            if cfg is None:
                if args.command == "notify":
                    print("[notify] 未設定 line_config.json,跳過推播")
            elif hold:
                print(f"[notify] {key}: {hold},本輪保留")
            else:
                # 圖組:傳入 deliver 讓 notify 優先推圖、圖失敗退文字(同一份
                # DB 資料渲染)。單組推播失敗不拖垮其他組;狀態未寫入,下一輪
                # 排程會重試
                deliver = None
                if key in IMAGE_GROUPS:
                    from core import dashboard
                    deliver = lambda k=key: dashboard.deliver(conn, cfg,
                                                              notifier, k)
                try:
                    notifier.notify(cfg, key, combined, sig,
                                    dry_run=args.dry_run, image_deliver=deliver)
                except Exception as e:
                    failures.append(f"notify:{key}")
                    print(f"[notify] {key}: 失敗 — {e}")
                    continue

    # 3) 當日彙整 md + 用量:只在完整 daily 執行時寫(避免被單源覆寫)
    if args.command == "daily":
        if sections:
            _write_daily_md(sections)
        if cfg is not None:
            used, limit = notifier.quota_status(cfg)
            if used is not None:
                print(f"[quota] 本月已通知 {used} / {limit} 封 LINE")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
