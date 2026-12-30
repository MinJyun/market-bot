"""巡邏式排程的時段判斷:這次該不該跑、跑過沒。

原本用 launchd 的 StartCalendarInterval,有兩個治不好的毛病:
  1. 觸發時刻跟著**機器本地時區**跑。2026-10-05 人在 Oslo(UTC+2),台北
     8:10 的早報變成台北 14:10 才觸發,時窗判斷也跟著整組偏掉。
  2. 錯過就是錯過。機器睡著時不會觸發,只在喚醒時補跑一次,而剛喚醒
     DNS 往往還沒就緒(10-03、10-05 兩次整輪全軍覆沒都是這樣)。

改成每 30 分鐘巡邏一次,由本檔以**台北時間**判斷「今天有哪個時段已到而
還沒跑」。時區再怎麼變都無所謂;睡過頭的時段醒來後下一次巡邏就補上。

用法:
    tools_slot.py due             # 有時段該跑 → 印出「HH:MM daily」並 exit 0;否則
                                  # exit 1。重試且資料已抓完時印「HH:MM notify」
    tools_slot.py done HH:MM RC   # 依 main.py 結束碼記錄:0/1 → 已完成;其餘 →
                                  # 不記完成,下次巡邏重試,次數有上限
    tools_slot.py audit           # 查過去幾天有沒有漏發,每個時段只寫一行
"""
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

os.environ["TZ"] = "Asia/Taipei"   # 不靠呼叫端的環境,本檔自己釘住台北時間
time.tzset()

STATE = Path(__file__).parent / "data" / "slot_state.json"
MAX_RETRY = 3       # 推播失敗後最多再試幾次(巡邏間隔 10 分鐘)
MAX_REFETCH = 1     # 抓取中當掉或逾時,重試得整輪重抓,只給一次以免撞限流

# (時, 分, 星期集合)  星期:週一=0 … 週日=6
MON_FRI = {0, 1, 2, 3, 4}
MON_SAT = {0, 1, 2, 3, 4, 5}
SLOTS = [
    (8, 10, MON_SAT),    # 早上國際+夜盤圖(只傳 Telegram;週六報週五夜盤;週一/收假後為休市特別版)
    (8, 40, MON_SAT),    # 第二輪:8:10 資料未齊時補,仍缺也傳
    (15, 10, MON_FRI),   # 現貨期貨選擇權先行版(資料未齊不傳,見 main._chips_pre_hold)
    (15, 30, MON_FRI),   # 先行版第二輪:15:10 未齊時補;只缺現貨也傳
    (16, 15, MON_FRI),   # 先行版補一輪
    (18, 0, MON_FRI),    # 主動式 ETF(此時持股才完整)
    (21, 30, MON_FRI),   # 完整籌碼 + 個股籌碼
]
# 每天該發出的組別,以及它最後一個主要時段(漏發紀錄用這個時段稱呼)
EXPECT = [("08:40", ["night"]), ("18:00", ["chips_pre"]),
          ("18:00", ["etf"]), ("21:30", ["chips", "stocks"])]
# 新增或改規則的組別從哪天起算;之前的日子沒有這項功能,不算漏發
SINCE = {"night": "2026-12-29"}
AUDIT_WAIT = 14     # 查不到大盤資料時最多等幾天才認定當天有開市


def _due(now):
    """回傳今天已到而最晚的那個時段 'HH:MM';今天還沒有任何時段到則 None。"""
    passed = [(h, m) for h, m, days in SLOTS
              if now.weekday() in days and (h, m) <= (now.hour, now.minute)]
    if not passed:
        return None
    h, m = max(passed)
    return f"{h:02d}:{m:02d}"


def _load():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def _finish(state, today, slot, rc):
    """依結束碼更新狀態,回傳 (新狀態, 要印的訊息或 None)。"""
    if state.get("date") != today:
        state = {"date": today, "last": None}
    retry = state.pop("retry", None) or {}
    n = retry.get("n", 0) if retry.get("slot") == slot else 0
    if rc in (0, 1):              # 1 = 只有資料來源失敗,維持不重試
        state["last"] = slot
        return state, None
    limit = MAX_RETRY if rc == 3 else MAX_REFETCH
    if n >= limit:
        state["last"] = slot
        return state, f"{slot} 重試 {n} 次仍未完成推播(rc={rc}),今天不再重試"
    # 3 = 資料已抓完,重試只補推播,不重抓(避免撞限流)
    state["retry"] = {"slot": slot, "n": n + 1,
                      "mode": "notify" if rc == 3 else "daily"}
    return state, f"{slot} 未完成推播(rc={rc}),下次巡邏重試 {n + 1}/{limit}"


def _missed(conn, log, d):
    """d 這天漏發的 [(時段, [組別])];還無法判斷當天有沒有開市則回 None。

    休市日曆不含颱風等臨時停市,所以盤後各組以證交所有沒有當天收盤為準。
    """
    from core import tw_calendar as cal
    morning = d.weekday() < 6 and cal.morning_mode(conn, d) != "skip"
    traded = False
    if cal.is_trading_day(conn, d):
        q = "SELECT COUNT(*) FROM market_index WHERE close IS NOT NULL AND data_date"
        traded = bool(conn.execute(q + "=?", (d.isoformat(),)).fetchone()[0])
        if not traded and not conn.execute(q + ">?", (d.isoformat(),)).fetchone()[0]:
            if (date.today() - d).days <= AUDIT_WAIT:
                return None
            traded = True
    sent = log.get(d.isoformat(), {})
    out = []
    for slot, keys in EXPECT:
        lost = [k for k in keys if k not in sent and d.isoformat() >= SINCE.get(k, "")]
        if lost and (morning if keys == ["night"] else traded):
            out.append((slot, lost))
    return out


def audit():
    """逐日檢查到昨天為止有沒有漏發。只記錄,不補發。"""
    from core import notify, store
    state = _load()
    today = date.today()
    d = date.fromisoformat(state.get("audited") or
                           (today - timedelta(days=1)).isoformat())
    conn = store.connect()
    log = notify.load_push_log()
    while d + timedelta(days=1) < today:
        lost = _missed(conn, log, d + timedelta(days=1))
        if lost is None:
            break
        d += timedelta(days=1)
        for slot, keys in lost:
            print(f"[{datetime.now():%m-%d %H:%M:%S}] [audit] "
                  f"失敗：{d} {slot} 沒有推播（{'、'.join(keys)}）", flush=True)
    state["audited"] = d.isoformat()
    _save(state)


def _save(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False))
    tmp.replace(STATE)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    now = datetime.now()
    today = now.date().isoformat()

    if cmd == "due":
        slot = _due(now)
        if not slot:
            return 1
        state = _load()
        # 跨到新的一天就重新開始;同一天只在「有更晚的時段到了」才再跑
        done = state.get("last") if state.get("date") == today else None
        if done is not None and slot <= done:
            return 1
        retry = state.get("retry") or {}
        same = state.get("date") == today and retry.get("slot") == slot
        print(slot, retry["mode"] if same else "daily")
        return 0

    if cmd == "done" and len(sys.argv) > 3:
        old = _load()
        state, msg = _finish(old, today, sys.argv[2], int(sys.argv[3]))
        if "audited" in old:
            state["audited"] = old["audited"]
        _save(state)
        if msg:
            print(f"[{now:%m-%d %H:%M:%S}] [slot] {msg}")
        return 0

    if cmd == "audit":
        audit()
        return 0

    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
