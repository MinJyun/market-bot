"""傳圖片或短訊到主人的 Telegram 私訊:只留本機、不公開的內容走這裡,不經 GitHub 與 LINE。

token、chat id 沿用期貨專案既有的設定檔,送出時才讀。requests 的錯誤訊息會帶網址(裡面有
token),所以失敗一律只報狀態碼或錯誤類別。失敗丟 RuntimeError,由呼叫端記成推播失敗。
"""
import time
from pathlib import Path

import requests

ENV = Path(__file__).resolve().parents[3] / "FuturesTrade" / "sj-trading" / ".env"


def _config():
    got = {}
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            got[k.strip()] = v.strip().strip("\"'")
    tok, chat = got.get("TELEGRAM_BOT_TOKEN"), got.get("TELEGRAM_CHAT_ID")
    if not (tok and chat):
        raise RuntimeError("找不到 Telegram 設定")
    if not chat.isdigit():            # 群組是負數、頻道是 @名稱
        raise RuntimeError("Telegram 目標不是個人私訊,不傳")
    return tok, chat


def _send(method, data, photo=None):
    tok, chat = _config()
    for attempt in range(2):
        try:
            r = requests.post(f"https://api.telegram.org/bot{tok}/{method}",
                              data={"chat_id": chat, **data}, timeout=(10, 60),
                              files={"photo": ("chips.png", photo)} if photo else None)
            break
        except requests.ConnectionError as e:      # 沒連上才立刻再試;逾時可能已送達
            why = e.__class__.__name__
        except requests.RequestException as e:
            raise RuntimeError(f"Telegram 傳送失敗({e.__class__.__name__})") from None
        if attempt:
            raise RuntimeError(f"Telegram 傳送失敗({why})")
        time.sleep(5)
    try:
        ok = r.status_code == 200 and r.json().get("ok") is True
    except ValueError:
        ok = False
    if not ok:
        raise RuntimeError(f"Telegram 傳送失敗(回應 {r.status_code})")


def text(msg):
    _send("sendMessage", {"text": msg})


def photo(path, caption):
    _send("sendPhoto", {"caption": caption}, Path(path).read_bytes())
