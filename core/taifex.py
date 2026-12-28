"""期交所(TAIFEX)資料的共用工具。

2026-12-25 起 www.taifex.com.tw 以 Cloudflare 驗證拒絕程式(每頁 403),日常抓取
改用期交所給程式用的開放資料 https://openapi.taifex.com.tw/v1/ (規格 /swagger.json)。
**不繞過網頁的驗證**:不模擬瀏覽器指紋、不偽裝標頭;被拒絕就回報「網站拒絕」。

開放資料的限制(2026-12-25 查證):
- 每天台北時間 06:36 左右更新一次,內容是**前一交易日**。交易日當天下午、晚上
  都還是前一交易日的資料(12-18 18:47 的存檔仍是 12-17),剛收盤的夜盤也要再隔
  一天才有。當天的由 core/finmind.py 補;補不到時顯示端用 lag_note() 標明是哪一天。
- 多數端點只有最新一天,漏抓就補不回來(PutCallRatio、匯率約有一個月)。
- 沒有夜盤三大法人。

網頁版不再用程式直接連(2026-12-27 主人決定):get / get_bytes 一律拒絕,手動 backfill
因此停用。當天要看網頁上的數字,走 core/taifex_web.py(Orca 瀏覽器正常開頁)。
"""
import json
import re
from datetime import date

import requests

API = "https://openapi.taifex.com.tw/v1/"


class Refused(RuntimeError):
    """網站拒絕程式存取;不重試、不繞過。"""


def _request(method, url, **kw):
    r = requests.request(method, url, timeout=60, allow_redirects=False, **kw)
    if r.status_code in (401, 403, 429) or r.headers.get("cf-mitigated"):
        raise Refused(f"網站拒絕（{r.status_code}）")
    if r.status_code != 200:
        raise RuntimeError(f"網站回應異常（{r.status_code}）")
    return r


def get(url, data=None):
    """抓網頁回傳 html 文字;data 給定時改用 POST。"""
    return get_bytes(url, data).decode("utf-8", errors="replace")


def get_bytes(url, data=None):
    """同 get 但回傳 bytes(CSV 下載等非 UTF-8 內容用)。"""
    raise Refused("期交所網頁不再用程式直接連線")


# ================================================================ 開放資料
_cache = {}      # 同一輪內重用:期貨行情由 futures_traders 與 fut_night 共用


def openapi(endpoint):
    """抓開放資料端點,回傳 [dict, ...];Date 已轉成 YYYY-MM-DD。"""
    if endpoint not in _cache:
        # 不指明 JSON 時伺服器可能回 CSV;內容偶爾帶 BOM
        raw = _request("GET", API + endpoint,
                       headers={"Accept": "application/json"}).content
        try:
            rows = json.loads(raw.decode("utf-8-sig"))
        except ValueError:
            raise RuntimeError("開放資料回應不是 JSON") from None
        if not rows or not isinstance(rows, list):
            raise RuntimeError("開放資料沒有內容")
        for x in rows:
            d = x["Date"]
            x["Date"] = f"{d[:4]}-{d[4:6]}-{d[6:]}"
        _cache[endpoint] = rows
    return _cache[endpoint]


def openapi_latest(endpoint, keep):
    """端點中最新資料日、且符合 keep(row) 的列 → (資料日, [row])。"""
    rows = openapi(endpoint)
    dd = max(x["Date"] for x in rows)
    out = [x for x in rows if x["Date"] == dd and keep(x)]
    if not out:
        raise RuntimeError(f"開放資料 {dd} 找不到需要的契約,欄位可能改版")
    return dd, out


def to_json(rows):
    """存原始檔用(只存用到的列;整份含全部股票期貨,一天近 1 MB)。"""
    return json.dumps(rows, ensure_ascii=False, indent=0).encode("utf-8")


def num(s):
    """'1,234' / '2.52%' → float;'-'、'NULL'、空白 → None。"""
    try:
        return float(str(s).replace(",", "").replace("%", ""))
    except ValueError:
        return None


def check_fresh(conn, dd):
    """資料日比「今天以前最近一個有收盤的交易日」還舊 → 丟例外,讓該子項記為失敗。

    以證交所實際有收盤的日子為準(颱風等臨時停市不在休市日曆裡)。
    呼叫端先入庫再檢查:舊資料寫的是它自己的日期,不會蓋到較新的。
    """
    exp = conn.execute(
        "SELECT MAX(data_date) FROM market_index WHERE close IS NOT NULL "
        "AND data_date<?", (date.today().isoformat(),)).fetchone()[0]
    if exp and dd < exp:
        raise RuntimeError(f"開放資料停在 {dd},應有 {exp}")


def is_lagging(conn, dd):
    """dd 是否落後證交所最新收盤日(交易日下午、晚上都會是這個狀態)。"""
    ref = conn.execute("SELECT MAX(data_date) FROM market_index "
                       "WHERE close IS NOT NULL").fetchone()[0]
    return bool(ref and dd and dd < ref)


def lag_note(conn, parts):
    """顯示用註記:資料落後時標明是哪一天的,否則空字串。parts: {區塊名: 資料日}。

    最新的那塊落後證交所收盤日 → 整張標日期;其餘只點名比最新那塊更舊的。
    """
    parts = {k: d for k, d in parts.items() if d}
    if not parts:
        return ""
    new = max(parts.values())
    late = {}
    for name, d in parts.items():
        if d < new:
            late.setdefault(d, []).append(name)
    notes = [f"{d[5:].replace('-', '/')} 的資料" for d in [new] if is_lagging(conn, d)]
    notes += [f"{'、'.join(names)}為 {d[5:].replace('-', '/')} 的資料"
              for d, names in sorted(late.items(), reverse=True)]
    return f"※ {';'.join(notes)}(期交所隔天早上才公布)" if notes else ""


def large_traders(endpoint, keep):
    """大額交易人「所有契約」列 → (資料日, {鍵: dict(buy5…, buy5_all…, oi)}, 原始列)。

    keep(row) 回傳該列的鍵(不需要的列回 None)。到期月份 9999xx = 所有契約;
    TypeOfTraders 0 = 全部交易人、1 = 特定法人。
    """
    dd, rows = openapi_latest(endpoint, lambda x: (
        x["SettlementMonth"].startswith("9999") and keep(x)))
    out = {}
    for x in rows:
        sfx = {"0": "_all", "1": ""}[x["TypeOfTraders"]]
        d = out.setdefault(keep(x), {})
        for col, f in (("buy5", "Top5Buy"), ("sell5", "Top5Sell"),
                       ("buy10", "Top10Buy"), ("sell10", "Top10Sell")):
            d[col + sfx] = float(x[f])
        d["oi"] = float(x["OIOfMarket"])
    return dd, out, rows


def inst_net(rows, col):
    """三大法人列 → (外資, 投信, 自營商) 的 col 欄淨口數;缺任何一種身份就丟 KeyError。"""
    who = {x["Item"][:2]: float(x[col]) for x in rows}   # 「外資及陸資」→ 外資
    return who["外資"], who["投信"], who["自營"]


# ================================================================ 網頁表格解析
def to_int(s):
    s = re.sub(r"[^\d\-]", "", s or "")
    return int(s) if s not in ("", "-") else 0


def inst_date(html):
    """三大法人頁的「日期 YYYY/MM/DD」→ YYYY-MM-DD。"""
    m = re.search(r"日期\s*(\d{4})/(\d{2})/(\d{2})", html)
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None


def parse_inst(html, col=10):
    """解析三大法人 Excel 頁,回傳 {商品名: {'外資'|'投信'|'自營商': 淨口}}。

    表格用大寫 <TR>/<TD>;每商品三列(自營商/投信/外資),商品名稱用 rowspan。
    身份別後的數字欄:col=10 為「未平倉餘額-多空淨額-口數」(預設);col=4 為
    「交易口數-買賣淨額」(全日=日盤+夜盤的交易流量)。
    """
    def cells(tr):
        return [re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", c))
                for c in re.split(r"(?i)<t[dh][^>]*>", tr)[1:]]

    out, contract = {}, None
    for tr in re.split(r"(?i)<tr[^>]*>", html)[1:]:
        cs = [c for c in cells(tr) if c != ""]
        if len(cs) >= 15 and re.match(r"^\d+$", cs[0]) and cs[2] in (
                "自營商", "投信", "外資"):
            contract, who, nums = cs[1], cs[2], cs[3:]
        elif len(cs) >= 13 and cs[0] in ("自營商", "投信", "外資"):
            who, nums = cs[0], cs[1:]
        else:
            continue
        if contract:
            out.setdefault(contract, {})[who] = to_int(nums[col])
    return out


def parse_inst_cp(html, col=10):
    """解析三大法人「選擇權買賣權分計」頁,回傳 {商品: {權別: {身份: 淨口}}}。

    結構同 parse_inst,多一層「買權/賣權」欄(同樣用 rowspan 省略);身份別後的
    數字欄:col=10 為「未平倉餘額-買賣差額-口數」(預設);col=4 為「交易口數-
    買賣淨額」(全日=日盤+夜盤)。
    """
    def cells(tr):
        return [re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", c))
                for c in re.split(r"(?i)<t[dh][^>]*>", tr)[1:]]

    out, contract, cp = {}, None, None
    for tr in re.split(r"(?i)<tr[^>]*>", html)[1:]:
        cs = [c for c in cells(tr) if c != ""]
        if len(cs) >= 16 and re.match(r"^\d+$", cs[0]) and cs[3] in (
                "自營商", "投信", "外資"):
            contract, cp, who, nums = cs[1], cs[2], cs[3], cs[4:]
        elif len(cs) >= 14 and cs[0] in ("買權", "賣權") and cs[1] in (
                "自營商", "投信", "外資"):
            cp, who, nums = cs[0], cs[1], cs[2:]
        elif len(cs) >= 13 and cs[0] in ("自營商", "投信", "外資"):
            who, nums = cs[0], cs[1:]
        else:
            continue
        if contract and cp:
            out.setdefault(contract, {}).setdefault(cp, {})[who] = to_int(nums[col])
    return out
