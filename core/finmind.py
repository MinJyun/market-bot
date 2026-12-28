"""FinMind 公開 API(https://api.finmindtrade.com):期貨選擇權的**當日**資料。

期交所開放資料要隔天早上才有前一交易日(見 core/taifex.py),當天的改由這裡補。
分工:各來源先抓官方入庫,資料庫還缺「現在該有的那一天」才用 fill() 問 FinMind,
所以隔天早上官方資料照樣覆寫、以官方為準;FinMind 失敗就等於退回官方資料。

- 原始回應是授權資料,只把用到的數字寫進 data/market.db(未入版控),不存原始檔。
- token 沿用 .env 的 FINMIND_TOKEN,放標頭不放網址(連線錯誤訊息會帶網址);
  任何訊息都不可印出 token 或伺服器回應原文(權限不足的回應裡有 token 尾碼)。
- 免費等級每小時 600 次。同一輪同一份只抓一次;遇到限流、被拒或連不上,本輪不再試。
- PAID 四個資料集要 Backer 以上。等級不足只記一行、不算失敗;升級後自動生效。
"""
import os
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

from core import store, tw_calendar

API = "https://api.finmindtrade.com/api/v4/data"
PAID = {"TaiwanFuturesInstitutionalInvestorsAfterHours",
        "TaiwanOptionInstitutionalInvestorsAfterHours",
        "TaiwanFuturesOpenInterestLargeTraders",
        "TaiwanOptionOpenInterestLargeTraders"}


class NotYet(RuntimeError):
    """當天的還沒公布,或還沒到齊。"""


class NoPermission(RuntimeError):
    """會員等級不足。"""


_cache = {}      # 同一輪內重用
_denied = set()  # 本輪確認沒有權限的資料集
_down = None     # 限流、被拒、連不上:本輪不再試的原因
_anonymous = False   # token 不被接受,本輪改為不帶


def _token():
    tok = os.environ.get("FINMIND_TOKEN", "").strip()
    env = Path(__file__).parent.parent / ".env"
    if not tok and env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            k, _, v = line.strip().partition("=")
            if k.strip() == "FINMIND_TOKEN":
                tok = v.strip().strip('"').strip("'")
                break
    return tok


def _get(params):
    """送出請求 → (狀態碼, 回應 dict)。連線錯誤或伺服器錯誤隔 5 秒再試一次。"""
    tok = "" if _anonymous else _token()
    for attempt in range(2):
        try:
            r = requests.get(API, params=params, timeout=30, allow_redirects=False,
                             headers={"Authorization": f"Bearer {tok}"} if tok else {})
            if r.status_code < 500 or attempt:
                break
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt:
                return e.__class__.__name__, {}
        time.sleep(5)
    try:
        j = r.json()
    except ValueError:
        j = {}
    return r.status_code, j if isinstance(j, dict) else {}


def get(dataset, data_id, start, end):
    """抓一個資料集的 [start, end] 區間,回傳 [dict, ...](可能為空)。"""
    global _down, _anonymous
    key = (dataset, data_id, start, end)
    if key in _cache:
        return _cache[key]
    if dataset in _denied:
        raise NoPermission("FinMind 會員等級沒有權限")
    if _down:
        raise RuntimeError(_down)
    params = {"dataset": dataset, "data_id": data_id,
              "start_date": start, "end_date": end}
    code, j = _get(params)
    if code == 400 and "Token is illegal" in str(j.get("msg")) and not _anonymous:
        print("[fetch] FinMind: token 不被接受,本輪改用免登入額度")
        _anonymous = True
        code, j = _get(params)
    if str(j.get("msg", "")).startswith("Your level is"):
        _denied.update(PAID if dataset in PAID else {dataset})
        raise NoPermission("FinMind 會員等級沒有權限")
    if code != 200 or j.get("status") != 200 or not isinstance(j.get("data"), list):
        what = ("限流" if 402 in (code, j.get("status")) or code == 429 else
                "拒絕" if code in (401, 403) else "連線失敗" if isinstance(code, str) else
                "回應異常")
        msg = f"FinMind {what}（{code}）"
        if what != "回應異常":
            _down = msg
        raise RuntimeError(msg)
    if any(not start <= x["date"] <= end for x in j["data"]):
        raise RuntimeError("FinMind 資料日不符")
    _cache[key] = j["data"]
    return j["data"]


# ================================================================ 該有哪一天
def day_target(conn):
    """現在該有的日盤資料日:交易日 15 點後為今天,否則為前一交易日。"""
    today = date.today()
    if datetime.now().hour >= 15 and tw_calendar.is_trading_day(conn, today):
        return today.isoformat()
    return tw_calendar.prev_trading_day(conn, today).isoformat()


def futures_daily(conn):
    """TX 每日行情(日盤+夜盤),期貨價格與夜盤行情共用同一次請求。

    結束日往後開兩週:夜盤歸屬次一交易日,週六早上、連假前抓的是未來的日期。
    """
    return get("TaiwanFuturesDaily", "TX", day_target(conn),
               (date.today() + timedelta(days=14)).isoformat())


def fill(conn, source, item, table, want, load):
    """table 還沒有 want 這天才執行 load(want)。

    回傳 "ok"(庫內已有或補到)/ "none"(還沒公布)/ "denied"(沒權限)/ "fail";
    中間兩種不算失敗。
    """
    if conn.execute(f"SELECT 1 FROM {table} WHERE data_date=? LIMIT 1", (want,)).fetchone():
        return "ok"
    try:
        load(want)
        print(f"[fetch] {source} {item}: FinMind 資料日 {want}")
        return "ok"
    except NoPermission:
        return "denied"      # 由呼叫端合併印一行
    except NotYet as e:
        # 晚上 9 點後證交所都收盤入庫了還沒有,才算失敗
        if datetime.now().hour < 21 or not conn.execute(
                "SELECT 1 FROM market_index WHERE data_date=? AND close IS NOT NULL",
                (want,)).fetchone():
            print(f"[fetch] {source} {item}: FinMind {want} {e},先用官方資料")
            return "none"
        why = f"FinMind {want} {e}"
    except Exception as e:
        # 只有自己丟的 RuntimeError 印內容,其餘(欄位改版等)只印類別
        why = str(e) if type(e) is RuntimeError else f"FinMind 處理失敗({e.__class__.__name__})"
    print(f"[fetch] {source}/{item}: 失敗 — {why},退回官方資料")
    return "fail"


def fill_all(conn, source, fails, want, items):
    """逐項 fill 後彙整成 fetch 的回傳值。fails:官方抓取失敗的子項;
    items:{子項: (資料表, load)}。官方全失敗、FinMind 也沒補到,才算整個來源失敗。"""
    got = {item: fill(conn, source, item, table, want, load)
           for item, (table, load) in items.items()}
    if denied := [i for i in got if got[i] == "denied"]:
        print(f"[fetch] {source} {'、'.join(denied)}: FinMind 會員等級沒有權限,用官方資料")
    return store.fetch_result(
        source, [i for i in items if i in fails or got[i] == "fail"], len(items),
        down=all(i in fails and got[i] != "ok" for i in items))


# ================================================================ 解析
WHO = ("外資", "投信", "自營")


def inst_net(rows, want, group, kinds):
    """三大法人列 → {契約: [外資, 投信, 自營商 的 kind 淨口數…, 依 kinds 順序]}。

    group: {列中代表契約的值: 契約名};kinds: 欄位去掉 long_/short_ 的部分。
    任何一個契約缺身份別、重複、或整個契約全是 0 → NotYet,不寫任何數字。
    """
    got = defaultdict(list)
    for x in rows:
        if x["date"] == want:
            k = x.get("call_put") or x.get("futures_id") or x.get("name")
            got[group.get(k)].append(x)
    out = {}
    for name in dict.fromkeys(group.values()):
        mine = {x["institutional_investors"][:2]: x for x in got[name]}
        if not mine:
            raise NotYet("尚未公布")
        if len(got[name]) != 3 or set(mine) != set(WHO):
            miss = "、".join(w for w in WHO if w not in mine) or "身份別重複"
            raise NotYet(f"未到齊({name} 缺 {miss})")
        legs = [(float(mine[w][f"long_{k}"]), float(mine[w][f"short_{k}"]))
                for k in kinds for w in WHO]
        if not any(a or b for a, b in legs):
            raise NotYet(f"未到齊({name} 全為 0)")
        out[name] = [a - b for a, b in legs]
    return out


# 日盤資料集寫 買權/賣權,夜盤資料集的文件範例寫 CALL/PUT
CALL_PUT = {"買權": "買權", "賣權": "賣權", "CALL": "買權", "PUT": "賣權"}
DAY = ("open_interest_balance_volume", "deal_volume")   # 未平倉、全日交易
NIGHT = ("deal_volume",)


def large_traders(rows, want):
    """大額交易人「所有契約」一列 → (buy5, buy10, sell5, sell10 特定法人, 同四欄全部交易人, oi)。"""
    mine = [x for x in rows if x["date"] == want and x["contract_type"].lower() == "all"]
    if not mine:
        raise NotYet("尚未公布")
    if len(mine) != 1 or not mine[0]["market_open_interest"]:
        raise RuntimeError("FinMind 大額交易人列數或未平倉異常")
    x = mine[0]
    return (*(float(x[f"{side}_top{n}_{who}_open_interest"])
              for who in ("specific", "trader") for side in ("buy", "sell")
              for n in (5, 10)), float(x["market_open_interest"]))
