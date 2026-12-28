"""LINE 群組推播(Messaging API)。各資料源提供 build_message(conn) → (text, sig)。

設定檔 line_config.json(gitignore,勿入版控),token 兩種擇一：
    {"channel_access_token": "<長期權杖>", ...}
    {"channel_id": "<Channel ID>", "channel_secret": "<Channel secret>", ...}
後者每次推播自動換發 stateless token(Basic settings 分頁就有這兩個值)。

推播目標：
    {..., "to": "<預設群組>", "targets": {"active_etf": "C...", "futures": "C..."}}
targets 未指定的來源用 to 當預設。

去重：狀態記在 data/notify_state.json,以「來源名稱」為 key,
同一來源的簽章(sig)未變就不重發,所以 18:00 與 21:30 兩個排程時段不會重複。
"""
import json
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

from core import store

CONFIG = Path(__file__).parent.parent / "line_config.json"
STATE = store.BASE / "notify_state.json"
# 每日實際發出的組別 {"YYYY-MM-DD": {組別: "HH:MM"}},tools_slot.py audit 用來查漏發
PUSH_LOG = store.BASE / "push_log.json"


def load_config():
    return json.loads(CONFIG.read_text()) if CONFIG.exists() else None


def _token(cfg):
    if cfg.get("channel_access_token"):
        return cfg["channel_access_token"]
    r = requests.post(
        "https://api.line.me/oauth2/v3/token",
        data={"grant_type": "client_credentials",
              "client_id": cfg["channel_id"],
              "client_secret": cfg["channel_secret"]},
        timeout=30,
    )
    if r.status_code != 200:
        raise RuntimeError(f"LINE 換發 token 失敗 {r.status_code}: {r.text}")
    return r.json()["access_token"]


def _target(cfg, source):
    return cfg.get("targets", {}).get(source) or cfg.get("to")


def _retry_key(source, sig, kind):
    """同一天、同一組、同一份資料、同一種訊息 → 固定的 LINE 重試金鑰。

    LINE 對 24 小時內重複的 X-Line-Retry-Key 回 409 且不再送出,所以「其實
    已送達、但回應逾時」的推播,重試也不會變成兩則。
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(
        [date.today().isoformat(), source, sig, kind], sort_keys=True)))


def _post_line(token, body, retry_key):
    """推播 API 呼叫;連線錯誤或逾時重試 3 次(靠 retry_key 保證不重複送)。"""
    for attempt in range(3):
        try:
            r = requests.post(
                "https://api.line.me/v2/bot/message/push",
                headers={"Authorization": f"Bearer {token}",
                         "X-Line-Retry-Key": retry_key},
                json=body, timeout=30)
            break
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == 2:
                raise
            print(f"[notify] 連線失敗({e.__class__.__name__}),20 秒後重試")
            time.sleep(20)
    if r.status_code == 409:      # 同一金鑰先前已被接受 = 早就送出了
        print("[notify] LINE 回覆這則先前已送出,不重送")
        return
    if r.status_code != 200:
        raise RuntimeError(f"LINE push 失敗 {r.status_code}: {r.text}")


def push(token, to, text, retry_key):
    _post_line(token, {"to": to,
                       "messages": [{"type": "text", "text": text[:4900]}]},
               retry_key)


def push_image(cfg, source, url, sig):
    """推播圖片訊息(url 須為公開 HTTPS,LINE 於送達時抓取)。"""
    _post_line(_token(cfg),
               {"to": _target(cfg, source),
                "messages": [{"type": "image", "originalContentUrl": url,
                              "previewImageUrl": url}]},
               _retry_key(source, sig, "image"))


def quota_status(cfg):
    """回傳 (本月已用, 每月上限);查詢失敗回 (None, None)。"""
    try:
        hdr = {"Authorization": f"Bearer {_token(cfg)}"}
        used = requests.get("https://api.line.me/v2/bot/message/quota/consumption",
                            headers=hdr, timeout=20).json().get("totalUsage")
        limit = requests.get("https://api.line.me/v2/bot/message/quota",
                             headers=hdr, timeout=20).json().get("value")
        return used, limit
    except Exception:
        return None, None


def _load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def load_push_log():
    return json.loads(PUSH_LOG.read_text()) if PUSH_LOG.exists() else {}


def _log_push(source):
    log = load_push_log()
    log.setdefault(date.today().isoformat(), {})[source] = f"{datetime.now():%H:%M}"
    keep = (date.today() - timedelta(days=60)).isoformat()
    PUSH_LOG.write_text(json.dumps({d: v for d, v in log.items() if d >= keep},
                                   ensure_ascii=False, indent=1))


def notify_private(source, send):
    """執行 send()(傳主人的 Telegram 私訊),成功才寫推播紀錄。

    失敗就讓例外往外丟,由 main.py 記成推播失敗、下次巡邏重試;不退回 LINE。
    一天一次由呼叫端查 push_log 決定。
    """
    send()
    _log_push(source)
    print(f"[notify] {source}: 已傳 Telegram")


def missed_before(source, sig):
    """資料最新日是過去某天、而那天這組沒發出 → 回傳該日(隔天不補發舊圖)。

    紀錄涵蓋不到的日期一律視為發過;那天發過、之後才更新的資料照常可推。
    """
    log = load_push_log()
    days = [v for s in sig.values() for v in s.values()
            if isinstance(v, str) and len(v) == 10]
    newest = max(days, default=None)
    if newest and log and min(log) <= newest < date.today().isoformat() \
            and source not in log.get(newest, {}):
        return newest
    return None


def notify(cfg, source, text, sig, dry_run=False, image_deliver=None):
    """推播一則訊息並回傳是否實際送出。dry_run 只印不發、不受去重限制。

    source 是推播/去重 key:main.py 以 GROUPS 的群組 key 呼叫(一組多來源
    合併一則),sig 則是 {來源名: 各自簽章} 的 dict,整包比對決定要不要重發。
    image_deliver 若給定:先試推圖(回傳 True 表示成功),圖成功就不推文字
    以免重複;圖渲染失敗則退回推文字。去重集中在此:圖或文字擇一送出後
    才寫入 state,故 8:10/8:40 兩輪同資料不會重送。

    退回文字時另記一個 "<source>#textonly" 旗標,下一輪同資料仍會再試推圖
    (圖推成功就清旗標)。否則一次 push 逾時就等於一整天沒圖 —— 去重只看
    資料有沒有變,不知道上一輪只送出了文字。補圖失敗則不重送文字。
    """
    if not text:
        print(f"[notify] {source}: 無內容，跳過")
        return False
    if dry_run:
        print(text)
        return False
    state = _load_state()
    tkey = f"{source}#textonly"
    retry_img = image_deliver is not None and state.get(tkey) == sig
    if state.get(source) == sig and not retry_img:
        print(f"[notify] {source}: 資料未更新，跳過推播")
        return False
    via = None
    if image_deliver is not None:
        try:
            if image_deliver():
                via = "圖片"
        except Exception as e:
            print(f"[notify] {source}: 圖渲染失敗，退回文字 — {e}")
    if via is None:
        if retry_img:   # 文字稍早已送出,補圖又失敗 —— 不重送文字
            print(f"[notify] {source}: 補圖仍失敗,文字稍早已送出,不重送")
            return False
        push(_token(cfg), _target(cfg, source), text,
             _retry_key(source, sig, "text"))
        via = f"文字 {len(text)} 字"
    state[source] = sig
    if via == "圖片" or image_deliver is None:
        state.pop(tkey, None)
    else:
        state[tkey] = sig
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    _log_push(source)
    print(f"[notify] {source}: 已推播（{via}）")
    return True
