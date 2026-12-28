"""FinMind 升級 Backer 後的對照檢查(只讀:不寫資料庫、不存檔、不推播)。

夜盤三大法人與大額交易人的程式是照官方文件寫的,沒有真實資料可測。升級後跑一次,
拿指定日的數字和 market.db 裡當時由期交所網頁抓的原有數字逐欄比對。

用法:
    python3 finmind_check.py                # 預設比 2026-12-24
    python3 finmind_check.py 2026-12-23
結束碼:0 全部相同  1 有不同或抓不到  2 會員等級不足
"""
import sqlite3
import sys

from core import finmind, store
from sources import futures_traders, options_traders

LT = "buy5,buy10,sell5,sell10,buy5_all,buy10_all,sell5_all,sell10_all,oi"


def main():
    dd = sys.argv[1] if len(sys.argv) > 1 else "2026-12-24"
    conn = sqlite3.connect(f"file:{store.DB_PATH}?mode=ro", uri=True)
    bad = denied = 0

    def night(dataset, codes, group):
        return finmind.inst_net([x for c in codes for x in finmind.get(dataset, c, dd, dd)],
                                dd, group, finmind.NIGHT)

    def lt_opt():
        rows = finmind.get("TaiwanOptionOpenInterestLargeTraders", "TXO", dd, dd)
        return {name: finmind.large_traders(
                    [x for x in rows if x["put_call"].lower() == cp], dd)
                for cp, name in (("call", "臺指Call"), ("put", "臺指Put"))}
    fut = {"TX": "台指", "MTX": "小台", "TMF": "微台"}
    net = "foreign_net,trust_net,dealer_net"
    for title, table, key, cols, load in (
            ("期貨夜盤法人", "fut_night_inst", "contract", net,
             lambda: night("TaiwanFuturesInstitutionalInvestorsAfterHours", fut, fut)),
            ("選擇權夜盤法人", "fut_night_opt", "cp", net,
             lambda: night("TaiwanOptionInstitutionalInvestorsAfterHours", ["TXO"],
                           finmind.CALL_PUT)),
            ("期貨大額交易人", "futures_lt", "contract", LT,
             lambda: {name: finmind.large_traders(finmind.get(
                          "TaiwanFuturesOpenInterestLargeTraders", c, dd, dd), dd)
                      for c, name in futures_traders.LT_CODES.items()}),
            ("選擇權大額交易人", "options_lt", "contract", LT, lt_opt)):
        try:
            got = load()
        except finmind.NoPermission:
            denied += 1
            print(f"{title}: 會員等級沒有權限")
            continue
        except Exception as e:
            bad += 1
            print(f"{title}: 抓不到 — {e if type(e) in (RuntimeError, finmind.NotYet) else e.__class__.__name__}")
            continue
        old = {r[0]: r[1:] for r in conn.execute(
            f"SELECT {key},{cols} FROM {table} WHERE data_date=?", (dd,))}
        for name, vals in got.items():
            for col, new, was in zip(cols.split(","), vals, old.get(name) or [None] * 9):
                same = was is not None and float(was) == float(new)
                bad += not same
                print(f"{'相同' if same else '不同'}  {title} {dd} {name} {col}: "
                      f"FinMind {new:,.0f} / 原有 {'無' if was is None else f'{was:,.0f}'}")
    print("結果:", "會員等級不足,沒有比對" if denied else "全部相同" if not bad else f"{bad} 處不同或抓不到")
    return 2 if denied else 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
