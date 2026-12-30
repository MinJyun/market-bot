"""市場數據追蹤:排程抓取 → 存 → 推 LINE。

每個資料源是 sources/ 下的一個模組,實作 fetch/build_message
(及選配的 backfill/report)。資料源依主題分組(GROUPS),每組合併成「一則」
LINE 推播:ETF 持股獨立一則、法人籌碼(現貨→期貨→選擇權)合併一則。
daily 會先把所有來源抓齊,才組訊息推播。

chips_pre(下午期貨籌碼)與 night(早上國際總經+夜盤)含不可公開的夜盤數字,只傳主人的
Telegram 私訊,不經 LINE 與 GitHub。

用法:
    python3 main.py fetch                  # 抓各來源最新資料入庫
    python3 main.py backfill --days 10     # 回補歷史(支援的來源)
    python3 main.py report                 # 產出報告(支援的來源)
    python3 main.py notify [--dry-run]     # 推 LINE(dry-run 只印不發)
    python3 main.py daily                  # fetch + report + notify + 當日 md(排程用)
    --source active_etf                    # 只處理指定來源(可重複)

結束碼(tools_slot.py done 據此決定時段要不要重試):
    0 正常  1 只有資料來源失敗(不重試)
    3 推播失敗,或抓取完成後當掉  4 抓取完成前就當掉
"""
import argparse
import json
import sys
import time
import traceback
from datetime import date, datetime

from core import notify as notifier
from core import store, taifex_web, tw_calendar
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
    # 早上這組只傳主人的 Telegram(圖含夜盤三大法人),不走 LINE;文字照寫 daily.md
    ("night", "國際總經與夜盤", [macro, fedwatch, fut_night]),
    # 先行版:現貨、期貨、選擇權三大法人當天到齊即出圖(約 15 點多),不等融資等較晚
    # 項目。成員與 chips 重疊(只重出這幾塊);只傳主人的 Telegram,不走 LINE。
    ("chips_pre", "期貨選擇權先行版", [futures_traders, options_traders, pc_ratio]),
]
# 各組實發時窗 [起, 迄):night 早上 8 點排程發(美股收盤+夜盤剛結束);
# chips 與 stocks 21:30 發——上櫃法人個股 18:00 尚未公布,提早發會在
# 21:30 因簽章更新而重發一次。其餘不限。md 彙整照寫、dry-run 不受限。
SEND_WINDOW = {"night": (6, 12), "chips": (21, 24), "stocks": (21, 24),
               "chips_pre": (15, 21), "etf": (18, 24)}
# 這些組優先推圖(渲染成儀表板 PNG),圖成功就不再推重複的文字;圖失敗退回文字
IMAGE_GROUPS = {"chips", "etf", "stocks"}
NIGHT_LAST = (8, 40)    # 早上最後一個時段(tools_slot.SLOTS):缺資料也傳,不再等
SPOT = {"上市": inst_spot, "上櫃": inst_otc}     # 先行版要等的現貨三大法人
SPOT_LAST = (15, 30)    # 這個時段(tools_slot.SLOTS)起,現貨沒到齊也傳先行版
SPOT_TRIES, SPOT_PAUSE = 5, 120     # 只差現貨時,同一輪內再查幾次、間隔幾秒
SOURCES = {s.NAME: s for _, _, members in GROUPS for s in members}


def _spot_missing(conn):
    """還沒有當天現貨三大法人的市場。"""
    return [name for name, s in SPOT.items() if not conn.execute(
        f"SELECT 1 FROM {s.NAME} WHERE data_date=?", (date.today().isoformat(),)).fetchone()]


def _wait_spot(conn):
    """只差現貨時,每隔 SPOT_PAUSE 秒重查還缺的市場(其他來源不重抓)。回傳仍缺的。"""
    for i in range(SPOT_TRIES):
        if not (missing := _spot_missing(conn)):
            break
        print(f"[notify] chips_pre: {'、'.join(missing)}現貨法人尚未公布,"
              f"{SPOT_PAUSE} 秒後再查({i + 1}/{SPOT_TRIES})", flush=True)
        time.sleep(SPOT_PAUSE)
        for name in missing:
            SPOT[name].fetch_today(conn)
    return _spot_missing(conn)


def _chips_pre_hold(conn, started, wait):
    """先行版這輪不發的原因;可以發則回 None。

    期貨、選擇權三大法人當天都到齊才發,一天只發一次;21 點起由完整版接手,
    還沒發也不補發(--catchup 也一樣),只在紀錄寫明原因。
    現貨也等到齊;SPOT_LAST 那輪起缺的標「尚未公布」照發。wait 為這輪可否等著重查,
    started 為本輪開始的時刻。
    """
    lo, hi = SEND_WINDOW["chips_pre"]
    hour, today = datetime.now().hour, date.today()
    if hour < lo:
        return f"只在 {lo}~{hi} 點間推播"
    if not tw_calendar.is_trading_day(conn, today):
        return "今天休市"
    if "chips_pre" in notifier.load_push_log().get(today.isoformat(), {}):
        return "今天已發過"
    from core import dashboard
    missing = dashboard.chips_pre_missing(conn)
    why = f"{'、'.join(missing)}當日資料未齊"
    if hour >= hi:
        return f"今天沒發,不補發({why if missing else f'當日資料到 {hi} 點後才齊'})"
    if missing:
        return why
    spot = _wait_spot(conn) if wait else _spot_missing(conn)
    if spot and (started.hour, started.minute) < SPOT_LAST:
        return f"{'、'.join(spot)}現貨法人尚未公布,等下一個時段"
    return None


def _night_hold(conn, started, catchup):
    """早上傳主人的圖(國際總經+夜盤)這輪不傳的原因;可以傳則回 None。一天一次。

    國際資料是這輪剛抓的、夜盤也到齊就傳;還有下一個時段時先等,最後一個時段起
    缺什麼都照傳,缺的寫在圖上。started 為本輪開始的時刻。
    """
    lo, hi = SEND_WINDOW["night"]
    today = date.today()
    if not catchup and not lo <= started.hour < hi:
        return f"只在 {lo}~{hi} 點間推播"
    # 台股連假期間靜默:收假後第一天的圖會涵蓋整段變化
    if tw_calendar.morning_mode(conn, today) == "skip":
        return "台股連假期間"
    if "night" in notifier.load_push_log().get(today.isoformat(), {}):
        return "今天已發過"
    if catchup or (started.hour, started.minute) >= NIGHT_LAST:
        return None
    from core import dashboard
    missing = dashboard.night_missing(conn)
    return f"{'、'.join(missing)}還沒有,等下一個時段" if missing else None


def _write_fetch_status(failures):
    """本輪抓取結果 data/fetch_status.json(只在 daily 寫,每輪覆蓋)。

    部分失敗刻意不反映在結束碼(見 store.fetch_result),要看這裡或 log。
    """
    (store.BASE / "fetch_status.json").write_text(json.dumps(
        {"time": store.now(), "failed": failures, "partial": store.PARTIAL,
         "unavailable": store.UNAVAILABLE},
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


EXIT_PUSH, EXIT_CRASH = 3, 4
_fetched = False        # 抓取階段是否已完成;當掉時決定重試要不要重抓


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
    global _fetched
    started = datetime.now()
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
        if only is None:
            taifex_web.run(conn)      # 期交所網頁(只存本機);沒讀到的由各來源的備援補
        for s in SOURCES.values():
            if active(s):
                failures += [x if x == s.NAME else f"{s.NAME}:{x}"
                             for x in (s.fetch(conn) or [])]
        if args.command == "daily":
            _write_fetch_status(list(failures))
    _fetched = True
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
            # 決定是否保留本輪:時窗未到,或先行版不該發(見 _chips_pre_hold)
            hold = None
            if not args.dry_run:
                # --catchup:時段被睡過去才補推,內容對不對由資料簽章決定,
                # 不該再被「現在幾點」擋下。重複送由 notify 去重負責
                if key == "chips_pre":
                    hold = _chips_pre_hold(
                        conn, started, wait=args.command == "daily" and not only)
                elif key == "night":
                    hold = ("只處理指定來源" if only else
                            _night_hold(conn, started, args.catchup))
                elif key in SEND_WINDOW and not args.catchup:
                    lo, hi = SEND_WINDOW[key]
                    if not (lo <= datetime.now().hour < hi):
                        hold = f"只在 {lo}~{hi} 點間推播"
                if hold is None and key != "night":
                    if missed := notifier.missed_before(key, sig):
                        hold = f"{missed} 當天沒發出,不補發舊圖"
            if key in ("chips_pre", "night") and not args.dry_run:
                if hold:
                    print(f"[notify] {key}: {hold},本輪保留")
                    continue
                from core import dashboard
                try:
                    notifier.notify_private(
                        key, lambda: dashboard.deliver_private(conn, key))
                except Exception as e:
                    failures.append(f"notify:{key}")
                    print(f"[notify] {key}: 失敗 — {e}")
            elif cfg is None:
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
                    deliver = lambda k=key, s=sig: dashboard.deliver(
                        conn, cfg, notifier, k, s)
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
    if any(f.startswith("notify:") for f in failures):
        sys.exit(EXIT_PUSH)
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(EXIT_PUSH if _fetched else EXIT_CRASH)
