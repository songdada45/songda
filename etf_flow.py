"""宽基 ETF 篮子资金流：每日净申购（亿元）→ .daily_digest/etf_flow.json

净申购 = Σ (当日份额 - 前日份额) [万份] × 当日收盘价 [元] ÷ 10000  → 亿元
数据：data/etf_share_basket_daily.json（上交所份额种子）、data/etf_basket_price.json（新浪收盘价种子）；
每天收盘后只补最近缺失的交易日。仅用于报告展示「资金动向」，不参与买卖规则。
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
OUT = Path.cwd() / ".daily_digest"
SH_FILE = DATA / "etf_share_basket_daily.json"
PX_FILE = DATA / "etf_basket_price.json"
FLOW_OUT = OUT / "etf_flow.json"
CODES = ["588000", "510300", "510310", "510330", "510050", "510500", "512100", "588080"]
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def _sse_shares(date_str):
    params = {"sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L", "STAT_DATE": date_str,
              "pageHelp.pageSize": "1200", "pageHelp.pageNo": "1",
              "pageHelp.beginPage": "1", "pageHelp.cacheSize": "1", "isPagination": "true"}
    url = "https://query.sse.com.cn/commonQuery.do?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={**HEADERS, "Referer": "https://www.sse.com.cn/", "Accept": "*/*"})
    for k in range(2):
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                d = json.loads(r.read().decode())
            out = {}
            for row in (d.get("pageHelp") or {}).get("data") or []:
                c = row.get("SEC_CODE")
                if c in CODES:
                    try:
                        out[c] = float(row.get("TOT_VOL"))
                    except Exception:
                        pass
            return out or None
        except Exception:
            time.sleep(1.5)
    return None


def _sina_price(code):
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           f"CN_MarketData.getKLineData?symbol=sh{code}&scale=240&ma=no&datalen=60")
    req = urllib.request.Request(url, headers={**HEADERS, "Referer": "https://finance.sina.com.cn/"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            arr = json.loads(r.read().decode())
        return {a["day"][:10]: float(a["close"]) for a in arr}
    except Exception:
        return {}


def main():
    sh = json.loads(SH_FILE.read_text(encoding="utf-8")) if SH_FILE.exists() else {}
    px = json.loads(PX_FILE.read_text(encoding="utf-8")) if PX_FILE.exists() else {}
    last = max(sh) if sh else ""
    # 最近 12 个工作日（用于补最近缺失数据）
    from datetime import date, timedelta
    today = date.today()
    days = []
    d = today
    while len(days) < 12:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d -= timedelta(days=1)
    days = sorted([x for x in days if x > last or x not in sh])
    for x in days:
        if x not in sh:
            v = _sse_shares(x)
            if v:
                sh[x] = v
                print(f"[etf-flow] 补份额 {x}: {len(v)} 只")
        time.sleep(0.25)

    # 价格：最近 60 天（新浪一次返回），补进种子
    for c in CODES:
        got = _sina_price(c)
        if got:
            px.setdefault(c, {}).update({k: {"close": v} for k, v in got.items()})

    dates = sorted(sh)
    rows = {}
    for i in range(1, len(dates)):
        d0, d1 = dates[i - 1], dates[i]
        tot = 0.0
        for c in CODES:
            s0 = sh.get(d0, {}).get(c); s1 = sh.get(d1, {}).get(c)
            p = (px.get(c, {}).get(d1) or {}).get("close")
            if s0 and s1 and p:
                tot += (s1 - s0) * p / 10000.0
        rows[d1] = tot
    if not rows:
        print("[etf-flow] 无数据")
        return
    latest = max(rows)
    order = sorted(rows)
    seq = [rows[x] for x in order]
    out = {"date": latest, "today": round(rows[latest], 1),
           "d5": round(sum(seq[-5:]), 1), "d20": round(sum(seq[-20:]), 1),
           "dates": order[-20:], "flows": [round(x, 1) for x in seq[-20:]]}
    OUT.mkdir(exist_ok=True)
    FLOW_OUT.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    # 回写种子（CI 里工作区临时，主要为了当天 / 本地）
    try:
        SH_FILE.write_text(json.dumps(sh, ensure_ascii=False), encoding="utf-8")
        PX_FILE.write_text(json.dumps(px, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    print(f"[etf-flow] {latest} 今日净申购 {out['today']:+.1f} 亿，近5日 {out['d5']:+.1f} 亿，近20日 {out['d20']:+.1f} 亿")


if __name__ == "__main__":
    main()
