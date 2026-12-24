---
name: verify
description: market-bot 改完程式後的固定驗證步驟。凡是改了 main.py、core/、sources/、web/、daily.sh、tools_slot.py，在說「完成」或 commit 之前使用；懷疑資料過期、推播內容不對或排程靜靜壞掉時也用。全程在暫存副本實跑，不推 LINE、不 push、不動正式資料。
---

# 驗證 market-bot

原則：**實際跑過、看過日期與筆數才算完成，結束碼 0 不算數**。期貨、選擇權、夜盤、總經有子項失敗時，結束碼仍是 0（刻意的，推播照常），要看 log 的「部分失敗(1/3) — 大額」；排程那輪另記在 `data/fetch_status.json` 與當天 `daily.md` 開頭。證交所來源抓不到當天會往回找舊日期，也算成功。

禁止：在正式目錄跑 `main.py daily`、`main.py notify`（沒加 `--dry-run`）或 `daily.sh`；重開 broker、broker-early 排程（主人故意停用，不是故障）。

## 0. 建副本（必做，約 5 秒）

避開排程時段（08:10、08:40、15:10、15:30、16:15、18:00、21:30 後約 15 分鐘），否則前後比對會混進排程的變動。以下各段在**同一個 shell** 跑；若每段是新 shell，先重設 `V`、`R`、`TZ` 再 `cd $V/market-bot`。

```sh
export TZ=Asia/Taipei
R=$(git rev-parse --show-toplevel)    # 在 repo 內執行
V=$(mktemp -d /private/tmp/mbverify.XXXXXX); echo "V=$V"
cd $R && git status --porcelain > $V/before.txt && stat -f %m data/notify_state.json > $V/state.txt
rsync -a --exclude .git --exclude .env --exclude line_config.json --exclude logs --exclude exports \
  --exclude reports --exclude web/demo --exclude data/raw --exclude 'data/*.db*' \
  --exclude data/notify_state.json ./ $V/market-bot/
sqlite3 "file:data/market.db?mode=ro" ".backup $V/market-bot/data/market.db"
cd $V/market-bot && sqlite3 data/market.db "DELETE FROM my_holdings"   # 個人持股不留在副本
echo '{}' > line_config.json    # 空設定：dry-run 能印；就算漏打 --dry-run，也沒有 token 可送
cp data/market.db $V/good.db
```

副本沒有 `.git`、LINE 金鑰與 `../trade-sync/.env`，所以不可能 push、推播或寫 Google Sheets。

檢查程式（各段共用，貼上執行一次）：

```sh
cat > $V/check.py <<'PY'
"""用法: check.py [表名...]  不給表名就全查。有 FAIL 時結束碼 1。"""
import sqlite3, statistics, sys
from datetime import date, datetime, timedelta
sys.path.insert(0, ".")
from core import tw_calendar as cal
c = sqlite3.connect("data/market.db"); now = datetime.now(); today = date.today()
bad = 0
def out(ok, name, msg):
    global bad; bad += not ok; print("PASS" if ok else "FAIL", name, msg)
def due(hour):                       # 這個時刻「應該已經有」的最近交易日
    if cal.is_trading_day(c, today) and now.hour >= hour: return today.isoformat()
    return cal.prev_trading_day(c, today).isoformat()
# 表: (幾點後該有當天資料, 每日筆數)。數字=固定筆數；None=與前 20 日中位數差 10% 內
T = {"market_index":(17,1), "futures_inst":(17,3), "futures_lt":(17,3), "options_inst":(17,1),
     "options_inst_cp":(17,2), "options_lt":(17,2), "pc_ratio":(17,1), "fut_price":(17,1),
     "inst_spot":(22,1), "inst_otc":(22,1), "margin":(22,1), "inst_stock":(22,None),
     "inst_otc_stock":(22,None), "margin_stock":(22,None), "margin_otc_stock":(22,None),
     "stock_close":(22,None), "fut_night":(9,1), "fut_night_inst":(9,3), "fut_night_opt":(9,2)}
want = sys.argv[1:] or [*T, "holding", "macro", "fedwatch"]
# 基準日交叉核對：休市日曆 vs 證交所實際有成交的日子（抓得到颱風等臨時停市）
tw = [r[0] for r in c.execute("SELECT data_date FROM market_index WHERE close IS NOT NULL ORDER BY 1")]
E = due(17); out(tw[-1] >= E, "基準日", f"日曆={E} 證交所最新成交日={tw[-1]}（不符：先 fetch market_index；仍不符可能是臨時停市）")
half = [r[0] for r in c.execute("SELECT data_date FROM market_index WHERE close IS NULL")]
if half: print("INFO 大盤半列", f"只有開高低、收盤未公布={half}（正常空檔，B、D 應顯示前一交易日並註明）")
for t in want:
    if t not in T: continue
    hour, fixed = T[t]; e = due(hour)
    w = "WHERE close IS NOT NULL" if t == "market_index" else ""   # 盤後會先出現只有開高低、沒有收盤的列
    rows = c.execute(f"SELECT data_date, COUNT(*) FROM {t} {w} GROUP BY 1 ORDER BY 1 DESC LIMIT 21").fetchall()
    if not rows: out(False, t, "空表"); continue
    d, n = rows[0]; med = statistics.median(r[1] for r in rows[1:]) if len(rows) > 1 else n
    ok_n = n == fixed if fixed else abs(n - med) <= med * .1
    have = {r[0] for r in rows}; gap = [x for x in tw[-10:] if x <= e and x not in have]
    late = t.startswith("fut_night") or d <= today.isoformat()   # 夜盤歸屬次一交易日
    out(d >= e and late and ok_n and not gap, t, f"最新={d}(應>={e}) 筆數={n}(基準 {fixed or med}) 近10日缺={gap}")
if "holding" in want:                # 投信公布較慢、海外型晚一天：容許落後一個交易日
    e = cal.prev_trading_day(c, date.fromisoformat(due(22))).isoformat()
    from sources.active_etf import FUNDS
    for f in FUNDS:
        r = c.execute("SELECT data_date, COUNT(*) FROM holding WHERE etf=? GROUP BY 1 ORDER BY 1 DESC LIMIT 2", (f,)).fetchall()
        if len(r) < 2: out(False, f, "不足兩天"); continue
        out(r[0][0] >= e and abs(r[0][1]-r[1][1]) <= r[1][1]*.3, f, f"最新={r[0][0]}(應>={e}) 檔數={r[0][1]}(前次 {r[1][1]})")
if "macro" in want:                  # Yahoo 會漏日、海外休市不同：只看是否斷更，不拿來判斷台股日期
    lim = (today - timedelta(days=5)).isoformat()
    from sources.macro import YAHOO_SERIES
    for s in ["USDTWD", "USDJPY"] + [x[0] for x in YAHOO_SERIES]:
        d = c.execute("SELECT MAX(data_date) FROM macro WHERE symbol=? AND value IS NOT NULL", (s,)).fetchone()[0]
        out(bool(d) and d >= lim, "macro " + s, f"最新={d}(應>={lim})")
if "fedwatch" in want:
    d, n, m = c.execute("SELECT data_date, COUNT(*), COUNT(DISTINCT meeting_date) FROM fedwatch GROUP BY 1 ORDER BY 1 DESC LIMIT 1").fetchone() or ("", 0, 0)
    out(d >= due(9) and n >= 30 and m >= 6, "fedwatch", f"最新={d} 區間={n}(應>=30) 會議={m}(應>=6)")
print(f"== FAIL {bad} 項"); sys.exit(bad > 0)
PY
scan() { grep -nE '失敗|Traceback|Error|不符|查無資料|逾時|中止' "$1" && echo "FAIL log 有錯" || echo "PASS log 乾淨"; }
```

門檻依據（2026-12-24 用正式資料庫統計）：固定筆數的表自 2026-09-01 起約 76 個交易日全部相同；個股表近 39 日與前 20 日中位數最多差 4.1%，取 10%；ETF 檔數相鄰兩日最多變 29%，取 30%；fedwatch 每日 44～66 筆，取 30。

## 1. 改了什麼就跑什麼

| 改動 | 跑 |
|---|---|
| `sources/某來源.py` | A（只跑該來源）→ B；期貨損益再加 C |
| `core/dashboard.py` | D |
| `core/notify.py`、`main.py` 分組 | B、D、F |
| `sources/active_etf.py` | A（active_etf）、E |
| `tools_slot.py`、`daily.sh`、`core/tw_calendar.py` | F |
| `web/` | G |
| `core/store.py`、`core/taifex.py`、`core/twse.py` 或不確定 | 全部 |

A 要先跑完；B～G 互不相依，可以同時跑。改動碰到抓取或判斷邏輯時，再做第 2 節。最後一律做第 3、4 節。

**A. 抓資料**（兩批同時跑，全部約 30 秒；期交所、證交所會限流，同一來源不要連續重跑）

```sh
(/usr/bin/python3 -W ignore main.py fetch --source active_etf > $V/a1.log 2>&1; echo rc=$? >> $V/a1.log) &
(/usr/bin/python3 -W ignore main.py fetch --source market_index --source inst_spot --source inst_otc --source inst_stock --source margin \
  --source futures_traders --source options_traders --source pc_ratio --source fut_night --source macro --source fedwatch \
  > $V/a2.log 2>&1; echo rc=$? >> $V/a2.log) &
wait; cat $V/a1.log $V/a2.log; scan $V/a1.log; scan $V/a2.log
/usr/bin/python3 -W ignore $V/check.py          # 只改一個來源時：check.py 表名 表名
```

「INFO 大盤半列」：盤後證交所先給開高低、稍後才給收盤的空檔。程式會改用最近一個有收盤的日子，並註明「※ MM/DD 收盤尚未公布」；B、D 的加權指數標題日期必須是那個有收盤的日子。

單一投信逾時多半是對方問題：隔幾分鐘重跑一次，仍失敗才算。來源與表名不同者：futures_traders → futures_inst futures_lt fut_price；options_traders → options_inst options_inst_cp options_lt；margin → margin margin_stock margin_otc_stock stock_close；inst_stock → inst_stock inst_otc_stock；fut_night → fut_night fut_night_inst fut_night_opt；active_etf → holding。

**B. 推播文字**（約 2 秒，只印不發）

```sh
/usr/bin/python3 -W ignore main.py notify --dry-run > $V/b.txt 2>$V/b.err; echo rc=$?; cat $V/b.txt
test -s $V/b.err && { echo "FAIL stderr"; cat $V/b.err; }; grep -nEw 'None|nan|inf' $V/b.txt && echo "FAIL 有空值"
```

要看到 ETF、法人籌碼、個股、國際總經與夜盤、先行版的內容，標題日期與 A 相符，並讀一遍數字是否合理。

**C. 台指期損益**（約 2 秒；曾發生「沒當掉但月份算錯」，所以逐日重算，含結算日與隔天）

```sh
/usr/bin/python3 - <<'PY'
import sqlite3, sys, calendar; from datetime import date
sys.path.insert(0, "."); from sources import futures_traders as ft
src = sqlite3.connect("data/market.db"); bad = 0
days = [r[0] for r in src.execute("SELECT DISTINCT data_date FROM futures_inst WHERE data_date IN "
    "(SELECT data_date FROM fut_month_oi WHERE settle>0) ORDER BY 1 DESC LIMIT 25")]
for d in sorted(days):
    c = sqlite3.connect(":memory:")
    for t in ("fut_month_oi", "futures_inst"):
        c.execute(src.execute("SELECT sql FROM sqlite_master WHERE name=?", (t,)).fetchone()[0])
        rows = src.execute(f"SELECT * FROM {t} WHERE data_date<=?", (d,)).fetchall()
        c.executemany(f"INSERT INTO {t} VALUES ({','.join('?'*len(rows[0]))})", rows)
    near, nxt = [r[0] for r in c.execute("SELECT month FROM fut_month_oi WHERE data_date=? AND settle>0 ORDER BY 1 LIMIT 2", (d,))]
    y, m = int(near[:4]), int(near[4:])
    wed = [x for x in range(1, calendar.monthrange(y, m)[1]+1) if date(y, m, x).weekday() == 2][2]
    left = (date(y, m, wed) - date.fromisoformat(d)).days
    want = {nxt} if left == 0 else {near} if left > 7 else {near, nxt}
    for who in ("foreign", "trust"):
        try:
            lots = ft._foreign_pnl(c, who)[0]; s = ft.foreign_summary(c, who)
            pos = c.execute(f"SELECT {who}_net FROM futures_inst WHERE contract='台指期' AND data_date=?", (d,)).fetchone()[0]
            ok = set(lots) <= want and abs(s["pos"] - pos) < 1
            msg = f"月份={sorted(lots)} 成本={s['cost']:,.0f} 未實現={s['unreal']:+,.1f}億"
        except Exception as e: ok, msg = False, repr(e)
        bad += not ok
        if not ok or d == max(days): print("PASS" if ok else "FAIL", d, who, msg)
print(f"== {len(days)} 日 x 2（最新 {max(days)}；結算價比法人晚公布，當天可能還沒有），FAIL {bad}"); sys.exit(bad > 0)
PY
```

**D. 五張圖**（約 20 秒，只渲染，不經過 `deliver()`，不會 commit/push/推播）

```sh
/usr/bin/python3 -W ignore - <<'PY'
import re, sys; sys.path.insert(0, ".")
from core import dashboard as D, store
from PIL import Image
c = store.connect(); bad = 0
for k, f in D._RENDER.items():
    try:
        png, dd = f(c); t = re.sub(r"<style.*?</style>|<[^>]+>", " ", png.with_suffix(".html").read_text(), flags=re.S)
        w, h = Image.open(png).size; ok = h > 300 and len(t.split()) > 50 and not re.search(r"\b(None|nan|inf)\b", t)
        msg = f"資料日={dd} {w}x{h} 字詞={len(t.split())} {png}"
    except Exception as e: ok, msg = False, repr(e)
    bad += not ok; print("PASS" if ok else "FAIL", k, msg)
sys.exit(bad > 0)
PY
```

用 Read 打開改到的那張 PNG，看有沒有破版、空欄；資料日要和 A 相符。

**E. ETF 報告與解析測試**（約 5 秒）

```sh
/usr/bin/python3 -m unittest discover tests 2>&1 | tail -4
/usr/bin/python3 -W ignore main.py report --source active_etf > $V/e.log 2>&1; echo rc=$?; tail -12 $V/e.log; scan $V/e.log
ls -t reports/*/*.md | head -3; head -15 "$(ls -t reports/*/*.md | head -1)"
```

12 檔都要有「寫入」，結束日與 A 的資料日相同。

**F. 排程判斷與語法**（1 秒）

```sh
zsh -n daily.sh && echo PASS syntax
/usr/bin/python3 -W ignore - <<'PY'
import sys; sys.path.insert(0, ".")
import tools_slot as s; from datetime import datetime as T, date; from core import store, tw_calendar as cal
c = store.connect(); fail = 0
def eq(n, a, b):
    global fail; fail += a != b; print("PASS" if a == b else "FAIL", n, a, "" if a == b else f"應為 {b}")
eq("週一 08:09", s._due(T(2026,12,28,8,9)), None); eq("週一 08:10", s._due(T(2026,12,28,8,10)), "08:10")
eq("週一 15:29", s._due(T(2026,12,28,15,29)), "15:10"); eq("週一 21:30", s._due(T(2026,12,28,21,30)), "21:30")
eq("週六 21:30", s._due(T(2026,12,26,21,30)), "08:40"); eq("週日", s._due(T(2026,12,27,12,0)), None)
eq("12/25 休市", cal.is_trading_day(c, date(2026,12,25)), False)
eq("12/28 前一交易日", str(cal.prev_trading_day(c, date(2026,12,28))), "2026-12-24")
eq("12/25 早報", cal.morning_mode(c, date(2026,12,25)), "skip"); eq("12/28 早報", cal.morning_mode(c, date(2026,12,28)), "special")
sys.exit(fail > 0)
PY
```

正式排程只看不跑：`launchctl list | grep market-bot`，以及 `grep -E '時段(開始|結束)|已推播|Traceback|失敗' $R/logs/daily.log | tail -20`。最近該跑的時段要有開始、結束與預期的「已推播」。

**G. 分點網頁**（約 10 秒，另開 8899 埠；`broker.db` 只用唯讀連結，不複製）

```sh
ln -s $R/data/broker.db data/broker.db
/usr/bin/python3 web/server.py --port 8899 > $V/g.log 2>&1 & W=$!; sleep 2
for p in / /app.js /api/meta /api/index /api/etf/meta /api/brokers; do
  curl -s -m 60 -o $V/g.out -w "$p %{http_code} %{size_download}B " http://127.0.0.1:8899$p; head -c 110 $V/g.out | LC_ALL=C tr '\n' ' '; echo; done
kill $W; rm data/broker.db; grep -n Traceback $V/g.log
```

每個都要 200、內容沒有 `"error"`。改了 `web/server.py` 要重啟正式網頁服務才會生效（重啟前先問主人）；改 js/css 重新整理即可。`date_max` 停在 2026-09-30 是正常的（分點排程停用），日期不得倒退。

**無法安全驗證**（回報時照列）
- LINE 實際送達、圖片 commit/push：一跑就會發給群組或推上公開 repo。改看下一個排程的 `[notify] … 已推播`。
- `daily.sh` 整支：結尾會 `git add/commit/push`，沒有關閉選項；只能驗語法與 F。
- `my_chips`：會寫入主人的 Google 試算表，且含個人持股。只能看正式 log 的 `[fetch] my_chips`、`[report] my_chips`。
- `daily_broker.sh`、`finmind_*.py`、`demo_build.py`、`tools_summary.py`、`tools_broker_names.py`：排程已停用、耗用付費額度或會寫 6 GB 的 `broker.db`。
- `backfill`：逐日連打會觸發限流；改到時只在副本跑 `--days 2` 並限定一個來源。
- Cloudflare tunnel 登入後的畫面：需要主人登入。

## 2. 故意弄壞（只在副本，約 15 秒）

1～4 **必須**看到 FAIL，5 **必須**兩個都 PASS；不是的話，表示驗證本身失效，不能回報通過。

```sh
bad() { cp $V/good.db data/market.db; }      # 每項之前還原
bad; sqlite3 data/market.db "DELETE FROM futures_inst WHERE data_date>=(SELECT MAX(data_date) FROM futures_inst)"
echo "1 舊日期"; /usr/bin/python3 -W ignore $V/check.py futures_inst
bad; sqlite3 data/market.db "DELETE FROM inst_stock WHERE data_date=(SELECT MAX(data_date) FROM inst_stock) AND code>'2000'; DELETE FROM pc_ratio"
echo "2 殘缺與空表"; /usr/bin/python3 -W ignore $V/check.py inst_stock pc_ratio
bad; echo "3 斷開來源"; HTTPS_PROXY=http://127.0.0.1:9 https_proxy=http://127.0.0.1:9 /usr/bin/python3 -W ignore main.py fetch --source pc_ratio > $V/x3.log 2>&1; echo rc=$?; scan $V/x3.log
echo "4 子項失敗（rc 是 0；要看到 futures_traders/大額: 失敗 與 部分失敗(1/3)）"
/usr/bin/python3 -W ignore -c "
import sys; sys.path.insert(0,'.')
from core import store; from sources import futures_traders as f
f.LT_URL='https://127.0.0.1:9/'; f.fetch(store.connect()); print('PARTIAL =', store.PARTIAL)" > $V/x4.log 2>&1; echo rc=$?; cat $V/x4.log; scan $V/x4.log
bad; echo "5 有開高低、沒收盤（假日期 2099-01-01）"
sqlite3 data/market.db "INSERT INTO market_index(data_date,open,high,low) VALUES('2099-01-01',1,2,1)"
/usr/bin/python3 -W ignore main.py notify --dry-run > $V/x5.txt 2>&1; echo rc=$?; grep -A3 '加權指數' $V/x5.txt
grep -q '※ 01/01 收盤尚未公布' $V/x5.txt && ! grep -q '加權指數 01/01' $V/x5.txt && grep -q 'Put/Call' $V/x5.txt && echo "PASS 文字" || echo "FAIL 文字"
/usr/bin/python3 -W ignore -c "
import sys; sys.path.insert(0,'.')
from core import dashboard as D, store
p, dd = D.render(store.connect()); h = p.with_suffix('.html').read_text()
print('PASS 圖' if '01/01 收盤尚未公布' in h and dd != '2099-01-01' else 'FAIL 圖', dd)"
bad
```

## 3. 收尾（必做）

```sh
cd $R && git status --porcelain | diff $V/before.txt - && echo "PASS git 無變動"
[ "$(stat -f %m data/notify_state.json)" = "$(cat $V/state.txt)" ] && echo "PASS 沒有推播"
case $V in /private/tmp/mbverify.*) rm -rf "$V";; esac; ls /private/tmp | grep mbverify || echo "PASS 副本已清"
```

有變動時先看是不是排程或別的程式在這段時間寫的（查 `logs/daily.log`），不要直接還原。

## 4. 回報格式

```
改了什麼：
| 功能 | 指令 | 看到的資料日期／筆數 | 通過？ |
弄壞測試：1 舊日期／2 殘缺與空表／3 斷線／4 子項失敗／5 有開高低沒收盤，各自的結果
沒驗到：項目＋原因（沒跑的段落也要列）
發現的問題：檔案:行號、怎麼重現（不順手改，先回報）
```

有任何 FAIL 就不能說「完成」；附上原始輸出。休市日資料停在前一交易日是正常的。
