#!/usr/bin/env python3
"""
成长/红利风格轮动 — 缓冲均线策略 每日监控工具
基于 ZF1Huang/growth_dividend_rotation_research 的均线趋势策略 + 缓冲区

策略逻辑:
  1. Ratio = 成长指数收盘价 / 红利指数收盘价
  2. MA   = Ratio 的 20日简单移动平均
  3. 上轨 = MA × (1 + band), 下轨 = MA × (1 - band)
  4. Ratio >= 上轨  → 成长期 (切入成长)
  5. Ratio <= 下轨  → 红利期 (切入红利)
  6. 上下轨之间     → 维持原仓位 (缓冲区, 不调仓)

默认 band = 1% (0.01), 来自原研究中收益回撤最优的参数

数据源: 腾讯财经 → 新浪财经 → 东方财富 (三层容灾)
指数: 创业板指 399006 / 中证红利 000922
"""

import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo

CN_TZ = ZoneInfo("Asia/Shanghai")


def now_cn() -> datetime:
    """北京时间（naive，与原来的 now_cn() 用法兼容）。

    原来的实现直接用 now_cn()，而 GitHub Actions runner 是 UTC，
    导致 15:10 收盘固化判断在线上永远失效（每天全量重抓）。统一改用北京时间。
    """
    return datetime.now(CN_TZ).replace(tzinfo=None)


def today_cn() -> date:
    return now_cn().date()
from pathlib import Path

import requests

# ─── 配置 ────────────────────────────────────────────
INDICES = {
    "growth_cyb":  {"name": "创业板指",  "code": "399006", "market": "sz"},
    "dividend":    {"name": "中证红利", "code": "000922", "market": "sh"},
}

GROWTH_KEY = "growth_cyb"

MA_WINDOW = 20          # 均线窗口
MA_BAND = 0.01          # 缓冲区带宽 1% (原研究最优参数)
DATA_DAYS = 2000        # 约8年交易日(腾讯API上限)，支持长期收益对比
ONE_WAY_FEE = 0.001     # 单边交易费率 0.1%
CACHE_VERSION = 1       # 价格缓存版本锁: 改 MA_WINDOW/MA_BAND/买卖逻辑/DATA_DAYS 时 +1, 自动失效重抓

# ─── 大涨过热过滤 (纯跳过) ───────────────────────────
# 实证结论(12年全样本 + 样本外验证): 在"成长→买入"信号日前 lookback 个交易日窗口内,
# 成长指(创业板指399006)先谷后峰涨幅 >= THRESH(即最近一波已涨太多、过热), 判定为"大涨过热",
# 跳过该次买入、继续空仓, 直到窗口内涨幅回落到阈值以下才允许下一次正常买入。
# 效果: 年化 +53.86%(>原+47.16%), 最大回撤 -33.62%(<原-43.63%), 样本内外均"收益↑+回撤↓"。
OVERHEAT_FILTER_ENABLED = True   # 是否启用大涨过热过滤
OVERHEAT_LOOKBACK = 120          # 回看窗口(交易日, 约6个月)
OVERHEAT_THRESH = 0.50           # 先谷后峰涨幅阈值(涨>=50% 判定过热)

# ─── 减半仓保护(可选项, 默认关闭) ─────────────────────────
# 与上方 OVERHEAT_FILTER(过热纯跳过) 是两套独立机制:
#  OVERHEAT_FILTER 针对 ratios(创业板/红利比值), 涨太多则"不建仓";
#  HALF_POSITION 针对"创业板指399006本身"建仓前从近期低点的涨幅(runup):
#   若信号触发建仓时, 指数已从近 W 日低点涨了 25%~50%(=追在半山腰, 历史雷区),
#   则本次成长期只用 HALF_POS_FRAC 仓位, 而非全仓. 跌幅照常扛, 但少亏一半本金.
# 默认关闭: HALF_POS_ENABLED=False 时 simulate_enhanced 走原全仓逻辑, 行为不变.
# 验证来源: half_position_test.py (W=60 触发7笔全亏, 半仓后总收益↑/夏普↑/回撤↓).
HALF_POS_ENABLED = True           # 是否启用"建仓前涨幅超阈值则减半仓" (用户2026-08-24指定: W=60 启用)
HALF_POS_WINDOW = 60             # 回看窗口(交易日, 约1季度) — 验证表明 W=60 优于 W=20
HALF_POS_LOW = 0.25              # 建仓前涨幅下界(25%)
HALF_POS_HIGH = 0.50             # 建仓前涨幅上界(50%)
HALF_POS_FRAC = 0.5              # 触发时的仓位系数(0.5=半仓)

# ─── 回测/报告起点 & 剔除个股 ─────────────────────────
# 用户2026-08-24指定: 两个方案均从 2017-01-01 起做(抛开乐视网早期异常, 此前数据不要)。
# 仅裁剪回测/报告窗口; 信号MA仍用全量历史做预热, 不影响2017+信号判定。
BACKTEST_START_DATE = "2017-01-01"
# 乐视网(300104): 退市异常股, 从所有篮子中剔除(抛开意外); 2017+篮子本已不含, 此处置为防御性兜底。
EXCLUDE_STOCKS = ["300104"]

# 收盘固化阈值: A股15:00收盘(含14:57-15:00集合竞价), 15:10后数据方视为当日终值。
# 盘中(或收盘竞价未结束)写入的"今日"价一律视为临时值, 下次运行强制重抓,
# 杜绝盘中测试价被当收盘价固化进缓存 (见 2026-08-13 盘中价误作收盘 bug)。
MARKET_CLOSE_HHMM = (15, 10)


def _cache_finalized_today(saved_at: str | None, today_str: str) -> bool:
    """缓存中的'今日'数据是否已收盘固化。

    返回 False 的情形: 无时间戳 / 时间戳解析失败 / 时间戳不是今天 /
    时间戳早于收盘阈值。这些情况下'今日'缓存是盘中临时值, 必须重抓。
    """
    if not saved_at:
        return False
    try:
        dt = datetime.fromisoformat(saved_at)
    except Exception:
        return False
    if dt.strftime("%Y-%m-%d") != today_str:
        return False
    return (dt.hour, dt.minute) >= MARKET_CLOSE_HHMM


CACHE_DIR = Path.cwd() / ".growth_dividend_cache"
CACHE_DIR.mkdir(exist_ok=True)
# 两套方案共用 000922 红利指数：本目录缺失时借用另一套的缓存，避免重复抓取被限流
OTHER_CACHE_DIR = Path.cwd() / ".kechuang50_cache"

# ─── 飞书推送配置 (GitHub Actions 通过 Secrets 注入) ───
FEISHU_APP_ID = os.environ.get("FEISHU_APP_ID", "cli_aae07cacb1785bdb")
FEISHU_APP_SECRET = os.environ.get("FEISHU_APP_SECRET", "")
FEISHU_CHAT_ID = os.environ.get("FEISHU_CHAT_ID", "oc_228f22564f13ddf89372bcbfb0513921")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://finance.sina.com.cn/",
}

EASTMONEY_SECID = {"399006": "0.399006", "000922": "1.000922"}

# ─── 篮子策略配置 (创业板50 TOP3 × 红利信号轮动) ─────────
# 创红方案: 用「创业板指/红利 缓冲均线信号」作总开关, 成长期开盘买入当期
# 创业板50 前3权重等权篮子(1/3), 红利期空仓; 半年官方生效日调仓.
BASKET_CACHE_DIR = CACHE_DIR / "basket_cache"
BASKET_CACHE_DIR.mkdir(exist_ok=True)
BASKET_CACHE_VERSION = 1          # 篮子个股数据版本锁: 改 MA_WINDOW/调仓名单/买卖逻辑时 +1
BASKET_INDEX = {"code": "399673", "market": "sz"}   # 创业板50 (基准/调仓来源)

# 13 只曾进入 TOP3 的个股 (覆盖 2014-06 ~ 2026-06 全部 21 期)
STOCK_CODES = ["300104", "300059", "300070", "300033", "300433", "300136",
               "300015", "300750", "300760", "300274", "300124", "300308", "300502"]

# ─── TOP3 篮子换仓时间口径 (2026-08-13 按用户要求订正) ───
# 国证样本股调整方案通常在实施前约2周(约10个交易日)公布 (招募说明书明载:
# "样本股调整方案通常在实施前两周公布")。时间口径严格定义如下:
#   发布日(公告日) = 生效日 - ANNOUNCE_GAP 交易日 (≈实施前2周)
#   清单于发布日【收盘后】才公布 → 发布日当天盘中无法得知清单, 不能交易;
#   执行日 = 发布日 + EXEC_DELAY 交易日 (EXEC_DELAY=1 → 发布日后第一交易日开盘换仓)。
# 即: 执行日 = 生效日 - ANNOUNCE_GAP + EXEC_DELAY = 生效日 - 9 交易日。
# 无前视偏差: 仅在清单公布后的下一交易日开盘才买入新篮子。
ANNOUNCE_GAP = 10   # 生效日前约10个交易日 = 国证「发布日」(权重清单收盘后才公布)
EXEC_DELAY = 1      # 发布日当天不知清单(盘后才公布), 执行日 = 发布日 + 1 交易日(开盘换仓)


def _shift_trading(d: str, n: int) -> str:
    """d(YYYY-MM-DD) 平移 n 个交易日(周末跳过)。

    节假日未列入, 但回测在 master_dates(真实交易日)上对齐时会自动把落在
    非交易日的执行日吸附到下一真实交易日, 故不影响结果。
    """
    dt = datetime.strptime(d, "%Y-%m-%d")
    step = 1 if n >= 0 else -1
    cnt = 0
    while cnt < abs(n):
        dt += timedelta(days=step)
        if dt.weekday() < 5:
            cnt += 1
    return dt.strftime("%Y-%m-%d")


# 官方生效日 → TOP3 (原 SCHEDULE 内容, 保留以利审计/披露)
_SCHEDULE_EFFECTIVE = {
    "2014-06-18": ["300104", "300059", "300070"], "2014-10-08": ["300104", "300059", "300033"],
    "2015-04-01": ["300059", "300104", "300033"], "2015-10-08": ["300104", "300059", "300433"],
    "2016-04-01": ["300059", "300104", "300433"], "2016-10-10": ["300059", "300433", "300136"],
    "2017-04-05": ["300059", "300136", "300433"], "2017-10-09": ["300059", "300433", "300136"],
    "2018-04-02": ["300059", "300433", "300015"], "2018-10-08": ["300750", "300059", "300015"],
    "2019-06-10": ["300059", "300760", "300015"], "2019-12-09": ["300760", "300059", "300750"],
    "2020-06-15": ["300750", "300760", "300059"], "2020-12-14": ["300750", "300760", "300274"],
    "2021-06-15": ["300750", "300274", "300760"], "2021-12-13": ["300750", "300274", "300124"],
    "2022-06-13": ["300750", "300274", "300124"], "2022-12-12": ["300750", "300760", "300059"],
    "2023-06-12": ["300750", "300308", "300760"], "2023-12-11": ["300750", "300308", "300274"],
    "2024-06-11": ["300750", "300308", "300274"], "2024-12-09": ["300750", "300308", "300502"],
    "2025-06-16": ["300750", "300308", "300502"], "2025-12-15": ["300750", "300308", "300502"],
    "2026-06-15": ["300750", "300308", "300502"],   # 与国证官网 2026-07-31 快照一致
    "2026-12-14": ["300750", "300308", "300502"],   # 国证2026-11-30权重快照 TOP3(宁德时代/中际旭创/新易盛)
}

def _latest_effective_upto(today=None):
    """最近一个已经生效的样本生效日（6月/12月第二个周五的下一交易日）"""
    if today is None:
        today = today_cn()
    cands = []
    for y in (today.year - 1, today.year, today.year + 1):
        for m in (6, 12):
            eff = _next_trading_day(_second_friday(y, m))
            if eff <= today:
                cands.append(eff)
    return max(cands) if cands else None


def auto_extend_schedule(live_codes):
    """国证换样后自动补录: 最近生效日未登记 → 用国证实时 TOP3 自动补一期。"""
    if not live_codes:
        return False
    eff = _latest_effective_upto()
    if eff is None:
        return False
    effs = eff.isoformat()
    if effs in _SCHEDULE_EFFECTIVE:
        return False
    _SCHEDULE_EFFECTIVE[effs] = list(live_codes)
    _ex = _shift_trading(effs, -ANNOUNCE_GAP + EXEC_DELAY)
    SCHEDULE[_ex] = list(live_codes)
    EFFECTIVE_BY_EXEC[_ex] = effs
    print(f"  [名单] 自动补录 {effs} 期 TOP3: {live_codes}（国证实时权重）")
    return True


# 21 期 TOP3; 执行日(发布日+EXEC_DELAY) → TOP3 ; 驱动 get_bucket_codes / simulate / 回测
SCHEDULE = {_shift_trading(eff, -ANNOUNCE_GAP + EXEC_DELAY): codes
            for eff, codes in _SCHEDULE_EFFECTIVE.items()}
# 执行日 → 官方生效日 (报告披露用)
EFFECTIVE_BY_EXEC = {_shift_trading(eff, -ANNOUNCE_GAP + EXEC_DELAY): eff
                     for eff in _SCHEDULE_EFFECTIVE}

# 个股简称 (报告文字用)
STOCK_NAMES = {"300104": "乐视网", "300059": "东方财富", "300070": "碧水源", "300033": "同花顺",
               "300433": "蓝思科技", "300136": "信维通信", "300015": "爱尔眼科", "300750": "宁德时代",
               "300760": "迈瑞医疗", "300274": "阳光电源", "300124": "汇川技术", "300308": "中际旭创",
               "300502": "新易盛"}

# 国证创业板50 半年度调仓规则: 每年6月/12月第二个星期五的下一交易日生效
CNINDEX_TOP3_URL = "https://www.cnindex.com.cn/sample-detail/download-history?indexcode=399673"


# ─── 数据获取 (四层容灾) ──────────────────────────────


# ─── 行情请求：重试 + 退避 + 限速（CI 上腾讯会对高频请求返回 501） ───
_LAST_REQ_TS = [0.0]
_FAIL_STREAK = 0
_CIRCUIT_UNTIL = 0.0


def _throttle(min_interval: float = 0.35):
    import time as _t
    dt = _t.time() - _LAST_REQ_TS[0]
    if dt < min_interval:
        _t.sleep(min_interval - dt)
    _LAST_REQ_TS[0] = _t.time()


def http_get_json(url: str, params: dict, timeout: int = 20, retries: int = 3,
                  tag: str = "", critical: bool = False):
    """带重试的 GET JSON。连续失败会触发熔断：后续请求直接放弃，快速降级用缓存。"""
    import time as _t
    global _FAIL_STREAK, _CIRCUIT_UNTIL
    now = _t.time()
    if now < _CIRCUIT_UNTIL and not critical:
        return None
    last = None
    for attempt in range(retries):
        _throttle()
        try:
            resp = requests.get(url, params=params, headers=HEADERS, timeout=timeout)
            if resp.status_code in (429, 500, 501, 502, 503, 504):
                last = f"HTTP {resp.status_code}"
                _FAIL_STREAK += 1
                if _FAIL_STREAK >= 5:          # 连续 5 次失败 → 熔断 120 秒
                    _CIRCUIT_UNTIL = _t.time() + 120
                    print(f"  [行情] 连续失败 {_FAIL_STREAK} 次，熔断 120s，改用缓存数据")
                    return None
                _t.sleep(min(1.0 * (2 ** attempt), 8.0))
                continue
            resp.raise_for_status()
            _FAIL_STREAK = 0
            return resp.json()
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
            _t.sleep(0.5 * (attempt + 1))
    _FAIL_STREAK += 1
    print(f"  [行情] {tag or url} 失败: {last}")
    return None


def fetch_tencent_kline(market: str, code: str, days: int, adj: str = "qfq") -> list[dict] | None:
    """从腾讯财经获取日K线 (adj: qfq|hfq)。用\"最近days\"格式, 含当日已收盘数据。"""
    url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    params = {"param": f"{market}{code},day,,,{days},{adj}"}
    try:
        data = http_get_json(url, params, tag=f"腾讯 {market}{code}", critical=True)
        if not data:
            return None
        klines = data.get("data", {}).get(f"{market}{code}", {}).get("qfqday", []) or \
                 data.get("data", {}).get(f"{market}{code}", {}).get("day", [])
        if not klines:
            return None
        return [{"date": str(k[0]), "open": float(k[1]), "close": float(k[2])} for k in klines]
    except Exception as e:
        print(f"  腾讯 {market}{code} 失败: {e}")
        return None


def fetch_sina_kline(market: str, code: str, days: int) -> list[dict] | None:
    """从新浪财经获取日K线"""
    sina_code = f"{market}{code}"
    url = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
    params = {"symbol": sina_code, "scale": str(min(days, 240)), "ma": "no", "datalen": str(days)}
    try:
        resp = requests.get(url, params=params, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        if not data or not isinstance(data, list):
            return None
        records = []
        for k in data:
            if "day" in k and "close" in k:
                rec = {"date": str(k["day"]), "close": float(k["close"])}
                if k.get("open") not in (None, ""):
                    rec["open"] = float(k["open"])
                records.append(rec)
        return records if len(records) >= 15 else None
    except Exception as e:
        print(f"  新浪 {sina_code} 失败: {e}")
        return None


def fetch_eastmoney(code: str, days: int) -> list[dict] | None:
    """从东方财富获取日K线"""
    secid = EASTMONEY_SECID.get(code, "")
    if not secid:
        return None
    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    params = {
        "secid": secid,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "klt": "101", "fqt": "1", "end": "20500101", "lmt": str(days),
    }
    try:
        resp = requests.get(url, params=params, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        klines = data.get("data", {}).get("klines", [])
        if not klines:
            return None
        records = []
        for line in klines:
            parts = line.split(",")
            records.append({"date": parts[0], "open": float(parts[1]), "close": float(parts[2])})
        return records
    except Exception as e:
        print(f"  东方财富 {code} 失败: {e}")
        return None


def load_cache(index_code: str) -> dict | None:
    """返回完整缓存 payload {version, records, saved_at?}; 无/失效/不足返回 None。

    同时看本方案目录和另一套方案的目录（000922 共用），取「数据最新」的那份；
    超过 400 天的视为损坏（例如历史上写坏的 2019 年那份），不能挡住好缓存。
    """
    today = now_cn().date()
    best, best_date, best_dir = None, "", None
    for _dir in (CACHE_DIR, OTHER_CACHE_DIR):
        cache_file = _dir / f"{index_code}.json"
        if not cache_file.exists():
            continue
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
                continue
            records = data.get("records")
            if not isinstance(records, list) or len(records) < 15:
                continue
            _ld = max((r.get("date") or "" for r in records), default="")
            try:
                if (today - datetime.strptime(_ld, "%Y-%m-%d").date()).days > 400:
                    continue          # 损坏缓存，跳过
            except Exception:
                continue
            if _ld > best_date:
                best, best_date, best_dir = data, _ld, _dir
        except Exception:
            continue
    if best is not None and best_dir is not CACHE_DIR:
        print(f"  [缓存] {index_code} 使用另一方案的较新缓存（截至 {best_date}）")
        try:
            save_cache(index_code, best.get("records") or [])
        except Exception:
            pass
    return best


def save_cache(index_code: str, records: list[dict]):
    payload = {"version": CACHE_VERSION, "records": records,
               "saved_at": now_cn().isoformat(timespec="seconds")}
    (CACHE_DIR / f"{index_code}.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")


# ─── 政策底（国家队 ETF 申购）冷却规则 ─────────────────────
# 判定依据: 588000(科创50ETF) 单日份额增幅 ≥ 4% → 疑似政策底(国家队进场)
# 之后 40 个交易日内不买入（卖出不受影响）
POLICY_BOTTOM_ENABLED = True
POLICY_ETF_CODE = "588000"
POLICY_SHARE_JUMP = 0.04
POLICY_COOLDOWN = 40
POLICY_SEED = Path(__file__).resolve().parent / "data" / "etf_share_588000_daily.json"
POLICY_CACHE = CACHE_DIR / "etf_share_588000.json"
POLICY_OFFICIAL = Path(__file__).resolve().parent / "data" / "policy_official_events.json"


def load_official_events():
    """手工维护的监管/官媒发声事件表 [{date, source, note}]，返回 {date: meta}"""
    try:
        data = json.loads(POLICY_OFFICIAL.read_text(encoding="utf-8"))
        return {e["date"]: e for e in data if e.get("date")}
    except Exception:
        return {}


def _sse_etf_share(date_str):
    """上交所 ETF 份额（万份）；失败返回 None"""
    import urllib.request as _u, urllib.parse as _p
    params = {"sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
              "STAT_DATE": date_str, "pageHelp.pageSize": "1200",
              "pageHelp.pageNo": "1", "pageHelp.beginPage": "1",
              "pageHelp.cacheSize": "1", "isPagination": "true"}
    url = "https://query.sse.com.cn/commonQuery.do?" + _p.urlencode(params)
    for _ in range(3):
        try:
            req = _u.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Referer": "https://www.sse.com.cn/", "Accept": "*/*"})
            with _u.urlopen(req, timeout=25) as r:
                d = json.loads(r.read().decode())
            for row in ((d.get("pageHelp") or {}).get("data") or []):
                if row.get("SEC_CODE") == POLICY_ETF_CODE:
                    return float(row.get("TOT_VOL"))
            return None
        except Exception:
            time.sleep(1.5)
    return None


def load_policy_shares(master_dates):
    """历史种子 + 最近增量；返回 {date: 份额（万份）}"""
    sh = {}
    for src in (POLICY_SEED, POLICY_CACHE):
        try:
            if src.exists():
                sh.update(json.loads(src.read_text(encoding="utf-8")))
        except Exception:
            pass
    missing = [d for d in master_dates if d not in sh or sh.get(d) is None]
    for d in missing[-10:]:
        v = _sse_etf_share(d)
        if v:
            sh[d] = v
            print(f"  [政策底] 抓取 {d} 份额 {v:.0f} 万份")
    try:
        POLICY_CACHE.write_text(json.dumps(
            {d: sh.get(d) for d in master_dates if sh.get(d) is not None},
            ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return sh


def policy_bottom_info(master_dates):
    """政策底识别（v2）

    两类信号性质相反（2020-11~2026-12 实测）:
      - 588000 份额单日 ≥4%：国家队护盘式申购 → 之后市场仍下跌 → 触发冷却（N 日不买入）
      - 监管/官媒发声：政策底确认 → 之后市场多为上涨 → 解除冷却
    返回 (份额事件字典, 官方事件字典, 冷却日期集合, 当前剩余冷却交易日数)
    """
    if not POLICY_BOTTOM_ENABLED:
        return {}, {}, set(), 0
    try:
        sh = load_policy_shares(master_dates)
    except Exception as e:
        print(f"  [政策底] 份额数据加载失败: {e}")
        return {}, {}, set(), 0
    events = {}
    for i in range(1, len(master_dates)):
        a, b = sh.get(master_dates[i - 1]), sh.get(master_dates[i])
        if a and b and b / a - 1 >= POLICY_SHARE_JUMP:
            events[master_dates[i]] = b / a - 1
    official = load_official_events()
    idx = {d: i for i, d in enumerate(master_dates)}
    off_idx = {idx[d] for d in official if d in idx}
    blocked = set()
    cool_until = -1
    for i, d in enumerate(master_dates):
        if d in events:
            cool_until = max(cool_until, i + POLICY_COOLDOWN - 1)
        if i in off_idx:
            cool_until = -1          # 官方发声 → 政策底确认 → 解除冷却
        if i <= cool_until:
            blocked.add(d)
    remain = max(0, cool_until - (len(master_dates) - 1) + 1)
    return events, official, blocked, remain


def load_long_csv_data() -> dict[str, list[dict]] | None:
    """从博主15年CSV数据加载更长历史 (用于年度涨幅表 / 只做成长曲线扩展时间轴)
    
    CSV 来源: ZF1Huang/growth_dividend_rotation_research data_cache/
    数据范围:
      - 399006 (创业板指): 2010-06-01 起 (~16年)
      - 000922 (中证红利):  2007-05-28 起 (~19年)  
    
    返回: {code: [{"date":..., "close":...}, ...]} 或 None
    """
    csv_dir = Path(__file__).parent / "long_data"
    codes = ["399006", "000922", "000688"]
    result = {}
    for code in codes:
        csv_path = csv_dir / f"{code}.csv"
        if not csv_path.exists():
            continue
        try:
            with open(csv_path, "r", encoding="utf-8-sig") as f:
                reader = csv.reader(f)
                header = next(reader)
                ci = header.index("close") if "close" in header else 2
                oi = header.index("open") if "open" in header else 1
                rows = []
                for r in reader:
                    if len(r) > ci:
                        rec = {"date": r[0], "close": float(r[ci])}
                        if len(r) > oi:
                            try:
                                rec["open"] = float(r[oi])
                            except ValueError:
                                pass
                        rows.append(rec)
                result[code] = rows
        except Exception as e:
            print(f"  加载CSV {code} 失败: {e}")
            return None
    return result


def get_index_data(index_info: dict) -> list[dict] | None:
    """获取指数日线数据，多源容灾 + 本地缓存"""
    code = index_info["code"]
    market = index_info["market"]
    days = DATA_DAYS

    cached_full = load_cache(code)
    if cached_full:
        cached = cached_full.get("records", [])
        if cached:
            _ld = max((r.get("date") or "" for r in cached), default="")
            try:
                if (now_cn().date() - datetime.strptime(_ld, "%Y-%m-%d").date()).days > 400:
                    print(f"  [缓存] {code} 最后数据 {_ld} 超过 400 天，判定损坏，忽略")
                    cached_full, cached = None, []
            except Exception:
                pass
        if cached and len(cached) >= 15:
            latest_date = max(r["date"] for r in cached)
            today_str = now_cn().strftime("%Y-%m-%d")
            if latest_date >= today_str and _cache_finalized_today(
                    cached_full.get("saved_at"), today_str):
                # 缓存含今日且为收盘后固化的终值 → 复用, 不必重新抓取
                return cached
            if latest_date >= today_str:
                print(f"  缓存{today_str}为盘中临时价(保存于{cached_full.get('saved_at')})，"
                      f"收盘后重新抓取真实收盘...")
            else:
                print(f"  缓存非今日 ({latest_date})，重新抓取今日数据...")

    sources = [
        ("腾讯财经", lambda: fetch_tencent_kline(market, code, days)),
        ("新浪财经", lambda: fetch_sina_kline(market, code, days)),
        ("东方财富", lambda: fetch_eastmoney(code, days)),
    ]

    # 参考日期：今天往前 20 天，或已有缓存的最新日（取更近者）
    _today_d = now_cn().date()
    _ref_date = _today_d - timedelta(days=20)
    try:
        if cached:
            _cl = datetime.strptime(max(r.get("date") or "" for r in cached)[:10], "%Y-%m-%d").date()
            if _cl > _ref_date:
                _ref_date = _cl
    except Exception:
        pass

    for name, fetcher in sources:
        try:
            records = fetcher()
            if records and len(records) >= 15:
                # 数据陈旧校验：新浪对 000922 会返回 2019 年的旧数据，不能当有效数据
                try:
                    _last = max(r.get("date") or "" for r in records)[:10]
                    _ld = datetime.strptime(_last, "%Y-%m-%d").date()
                    if _ld < _ref_date:
                        print(f"  [{name}] 数据陈旧（最后 {_last}，早于 {_ref_date}），丢弃并尝试下一源")
                        time.sleep(0.5)
                        continue
                except Exception:
                    pass
                save_cache(code, records)
                return records
            print(f"  [{name}] 数据不足, 尝试下一源")
        except Exception as e:
            print(f"  [{name}] 异常: {e}")
        time.sleep(0.5)

    # 最终兜底：本地长 CSV（仓库自带，截至 2026-07-29），取"更新的那个"
    def _last_date(recs):
        return max((r.get("date") or "" for r in recs), default="")

    csv_data = load_long_csv_data() or {}
    csv_recs = csv_data.get(code) or []
    if csv_recs:
        if cached and _last_date(cached) >= _last_date(csv_recs):
            print(f"  使用过期缓存（截至 {_last_date(cached)}）")
            return cached
        print(f"  使用本地 long_data（{len(csv_recs)} 根K线，截至 {_last_date(csv_recs)}）")
        return csv_recs
    if cached:
        print(f"  使用过期缓存（截至 {_last_date(cached)}）")
        return cached
    return None


# ─── 篮子个股数据抓取 (hfq, 乐视特例 qfq) ────────────────

def _fetch_one_chunk_basket(market, code, start, end, adj):
    """抓取单块日K线; adj='hfq'|'qfq'; 解析 hfqday/qfqday/day"""
    url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    params = {"param": f"{market}{code},day,{start},{end},800,{adj}"}
    try:
        data = http_get_json(url, params, tag=f"{market}{code} {start}~{end}")
        if not data:
            return []
        node = data.get("data", {}).get(f"{market}{code}", {})
        if not isinstance(node, dict):
            return []
        klines = (node.get("hfqday") or node.get("qfqday") or node.get("day") or [])
        if not klines:
            return []
        return [{"date": str(k[0]), "open": float(k[1]), "close": float(k[2])} for k in klines]
    except Exception as e:
        print(f"  篮子 {market}{code}({adj}) 抓取失败: {e}")
        return []


def fetch_kline_basket(market, code, start="2014-06-18", end="2026-12-31", adj="hfq"):
    """按 400 天分块抓取个股全历史 (避免腾讯单笔上限)"""
    from datetime import timedelta
    cur = datetime.strptime(start, "%Y-%m-%d")
    end_d = datetime.strptime(end, "%Y-%m-%d")
    recs = []
    seen = set()
    while cur < end_d:
        nxt = min(cur + timedelta(days=400), end_d)
        cs, ce = cur.strftime("%Y-%m-%d"), nxt.strftime("%Y-%m-%d")
        chunk = _fetch_one_chunk_basket(market, code, cs, ce, adj)
        for r in chunk:
            if r["date"] not in seen:
                seen.add(r["date"])
                recs.append(r)
        cur = nxt
    recs.sort(key=lambda r: r["date"])
    # 补齐当日(收盘)数据, 防止前向填充出假涨幅:
    # 腾讯 hfq 的 "最近days" 端点返回空, 故统一用 qfq days 端点拿当日;
    # 若需 hfq, 则按 "hfq/qfq 比率(非除权日恒定)" 用当日 qfq 涨跌幅推算当日 hfq。
    # qfq 则直接覆盖最后 20 天。
    try:
        qfq_recent = fetch_tencent_kline(market, code, 20, "qfq")
        if qfq_recent:
            if adj == "qfq":
                by = {r["date"]: r for r in recs}
                for r in qfq_recent:
                    by[r["date"]] = r
                recs = sorted(by.values(), key=lambda r: r["date"])
            else:  # hfq: 用 qfq 当日涨跌幅推算当日 hfq
                if recs:
                    last_hfq = recs[-1]
                    lh_date = last_hfq["date"]
                    lh_close = float(last_hfq["close"])
                    qfq_by = {r["date"]: r for r in qfq_recent}
                    if lh_date in qfq_by:
                        lq_close = float(qfq_by[lh_date]["close"])
                        if lq_close:
                            factor = lh_close / lq_close
                            for r in qfq_recent:
                                if r["date"] > lh_date:
                                    hc = float(r["close"]) * factor
                                    ho = float(r["open"]) * factor if r.get("open") else hc
                                    recs.append({"date": r["date"],
                                                 "open": round(ho, 4),
                                                 "close": round(hc, 4)})
                            recs.sort(key=lambda r: r["date"])
    except Exception as e:
        print(f"  篮子 {market}{code}({adj}) 当日补齐异常: {e}")
    return recs


def load_or_fetch_basket(market, code, adj):
    """版本锁缓存个股 hfq/qfq 数据到 BASKET_CACHE_DIR。

    每日新鲜度: 缓存最新日 < 今日 → 增量补齐缺口段(start=最新日, end=今日+400天),
    与原缓存按日期合并后回写; 补齐失败/返回空 → 降级用过期缓存(不破坏运行)。
    无缓存 → 全量抓取。这样篮子(含TOP3个股与组合指数)每天都会刷新到最新交易日,
    不会一次抓取后永久停留。
    """
    from datetime import timedelta
    cf = BASKET_CACHE_DIR / f"{market}{code}_{adj}.json"
    cached = None
    cached_saved_at = None
    if cf.exists():
        try:
            d = json.loads(cf.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("version") == BASKET_CACHE_VERSION and d.get("records"):
                cached = d["records"]
                cached_saved_at = d.get("saved_at")
        except Exception:
            pass
    today_str = now_cn().strftime("%Y-%m-%d")

    def _merge_and_save(merged):
        cf.write_text(json.dumps(
            {"version": BASKET_CACHE_VERSION, "records": merged,
             "saved_at": now_cn().isoformat(timespec="seconds")},
            ensure_ascii=False), encoding="utf-8")

    if cached:
        latest_date = max(r["date"] for r in cached if r.get("date"))
        if latest_date >= today_str and _cache_finalized_today(cached_saved_at, today_str):
            return cached
        if latest_date >= today_str:
            print(f"  篮子 {market}{code}({adj}) 今日为盘中临时价(保存于{cached_saved_at})，"
                  f"收盘后重新补齐真实收盘...")
        else:
            print(f"  篮子 {market}{code}({adj}) 缓存非今日({latest_date})，增量补齐至 {today_str}...")
        try:
            end_d = (now_cn() + timedelta(days=400)).strftime("%Y-%m-%d")
            new_recs = fetch_kline_basket(market, code, start=latest_date, end=end_d, adj=adj)
            if new_recs:
                by = {r["date"]: r for r in cached}
                for r in new_recs:
                    by[r["date"]] = r
                merged = sorted(by.values(), key=lambda r: r["date"])
                _merge_and_save(merged)
                return merged
        except Exception as e:
            print(f"  篮子 {market}{code}({adj}) 增量补齐异常({e})，降级用过期缓存")
        return cached
    # 无缓存 → 全量抓取
    recs = fetch_kline_basket(market, code, adj=adj)
    if recs:
        _merge_and_save(recs)
    return recs


# ─── 篮子对齐 / 调仓 / 模拟 ─────────────────────────────

def get_bucket_codes(date_str, schedule=SCHEDULE):
    """返回 schedule 中 执行/公告日 <= date_str 的最新一期 TOP3 (字符串日期可比)。

    schedule 默认为 SCHEDULE(公告日执行); 评估脚本可传入其他窗口映射表。
    """
    best = None
    for sd in schedule:
        if sd <= date_str:
            best = sd
    if best is None:                       # 数据起点早于首期 → 退回最早一期
        return schedule[min(schedule)]
    return schedule[best]


def _resolve_bucket(date_str: str, override: dict | None = None) -> list:
    """统一解析某日应持 TOP3: 国证已变更且属当前期时, 用 override 实时名单;
    否则用硬编码 SCHEDULE。override = {"from": 执行日, "codes": [...]}。
    末尾剔除 EXCLUDE_STOCKS(乐视网等异常股), 抛开意外。"""
    if override and date_str >= override.get("from", ""):
        codes = override["codes"]
    else:
        codes = get_bucket_codes(date_str)
    return [c for c in codes if c not in EXCLUDE_STOCKS]


def align_to_master_basket(recs, master_dates, zero_after_last=True):
    """把个股/指数日线对齐到 master_dates; 历史缺口前Fill, 末日之后→0(退市)."""
    by = {r["date"]: r for r in recs}
    opens, closes = [], []
    last_o = last_c = None
    last_idx = -1
    for i, d in enumerate(master_dates):
        rec = by.get(d)
        if rec:
            o = rec.get("open", rec["close"])
            c = rec["close"]
            last_o, last_c, last_idx = o, c, i
            opens.append(o)
            closes.append(c)
        else:
            if last_idx >= 0:
                opens.append(last_o)
                closes.append(last_c)
            else:
                opens.append(None)
                closes.append(None)
    if zero_after_last:
        for i in range(last_idx + 1, len(master_dates)):
            opens[i] = 0.0
            closes[i] = 0.0
    return opens, closes


def _half_pos_info(master_dates, i, index_closes):
    """建仓日(i)前 HALF_POS_WINDOW 日, 指数(399006/000688)从低点涨幅 → 仓位与原因。

    三档(用户2026-08-24指定):
      runup < LOW(25%)     → 权重1.0  正常区(历史正常盈利)
      LOW~HIGH(25-50%)     → 权重0.5  追高雷区(历史该区全亏→减半仓控风险)
      runup > HIGH(>50%)   → 权重1.0  极端强势区(历史该区100%盈利→全仓)
    口径: runup = index_closes[i] / min(index_closes[lo..i]) - 1, 与 half_position_test.py 一致。
    默认关闭或数据不足时返回全仓默认。
    """
    _def = {"weight": 1.0, "zone": "正常区", "runup": None,
            "reason": "减半仓未启用/数据不足, 默认全仓"}
    if not HALF_POS_ENABLED or index_closes is None or i <= 0:
        return _def
    lo = max(0, i - HALF_POS_WINDOW)
    window = index_closes[lo:i + 1]
    if not window:
        return _def
    low = min(window)
    if low <= 0:
        return _def
    runup = index_closes[i] / low - 1.0
    if runup < HALF_POS_LOW:
        return {"weight": 1.0, "zone": "正常区", "runup": runup,
                "reason": f"建仓前涨幅{runup*100:.1f}% < {HALF_POS_LOW*100:.0f}%, 正常建仓全仓"}
    if HALF_POS_LOW <= runup <= HALF_POS_HIGH:
        return {"weight": HALF_POS_FRAC, "zone": "追高雷区", "runup": runup,
                "reason": f"建仓前涨幅{runup*100:.1f}% 落{HALF_POS_LOW*100:.0f}%-{HALF_POS_HIGH*100:.0f}%雷区(历史全亏), 减半仓控风险"}
    return {"weight": 1.0, "zone": "极端强势区", "runup": runup,
            "reason": f"建仓前涨幅{runup*100:.1f}% > {HALF_POS_HIGH*100:.0f}%(历史100%盈利), 全仓"}


def _half_pos_weight(master_dates, i, index_closes):
    """建仓日(i)前指数从低点涨幅; 落[LOW,HIGH]则半仓. 返回仓位系数(float), 供净值模拟。"""
    return _half_pos_info(master_dates, i, index_closes)["weight"]


def _annotate_period_positions(combined: dict, cyb_closes: list, master_dates: list) -> list:
    """给每个成长期持仓周期附上建仓前涨幅/仓位/原因(仓位控制·每期报告用)。"""
    periods = _compute_holding_periods(combined) if combined else []
    d2i = {d: k for k, d in enumerate(master_dates)}
    out = []
    for p in periods:
        bi = d2i.get(p["buy"])
        info = _half_pos_info(master_dates, bi, cyb_closes) if bi is not None else \
            {"weight": 1.0, "zone": "正常区", "runup": None, "reason": "全仓"}
        q = dict(p)
        q["runup"] = info["runup"]
        q["weight"] = info["weight"]
        q["zone"] = info["zone"]
        q["pos_reason"] = info["reason"]
        q["pos_label"] = "半仓" if info["weight"] < 1.0 else "全仓"
        out.append(q)
    return out


def _current_position_info(combined: dict, cyb_closes: list, master_dates: list) -> dict:
    """当前持仓的仓位控制建议(每日报告前置展示)。"""
    pos = combined.get("positions") if combined else None
    if not pos:
        return {"in_growth": False, "weight": 0.0, "zone": "空仓", "runup": None,
                "reason": "无信号, 默认空仓", "entry_date": None}
    if pos[-1] != 1:
        return {"in_growth": False, "weight": 0.0, "zone": "空仓", "runup": None,
                "reason": "当前红利期, 空仓持币(无仓位)", "entry_date": None}
    n = len(pos)
    i = n - 1
    while i > 0 and pos[i - 1] == 1:
        i -= 1
    info = _half_pos_info(master_dates, i, cyb_closes)
    return {"in_growth": True, "weight": info["weight"], "zone": info["zone"],
            "runup": info["runup"], "reason": info["reason"], "entry_date": master_dates[i]}


def simulate_enhanced(master_dates, sig_by_date, stock_open, stock_close,
                      div_open, div_close, div_on, schedule=SCHEDULE,
                      top3_override=None, index_closes=None, entry_block=None):
    """创红方案净值模拟: 开盘价执行, T-1收盘信号→T开盘; 含 ONE_WAY_FEE; 退市→末日后0。

    - div_on=False: 红利期空仓(=1.0)  ← 创红方案采用此口径
    - div_on=True:  红利期持有中证红利
    返回值 (nav, positions), 长度=len(master_dates)。
    """
    n = len(master_dates)

    def basket_oc(i, codes):
        o = sum(stock_open[c][i] for c in codes) / len(codes)
        c = sum(stock_close[c][i] for c in codes) / len(codes)
        return o, c

    first_idx = next((i for i in range(n)
                      if sig_by_date.get(master_dates[i]) is not None), None)
    if first_idx is None or first_idx + 1 >= n:
        return [1.0] * n, [None] * n
    trade_date = first_idx + 1
    init = sig_by_date[master_dates[first_idx]]

    nav = [1.0] * n
    positions = [None] * n
    cur_w = 1.0
    if init == 1 and entry_block and master_dates[trade_date] in entry_block:
        init = 0       # 政策底冷却期，不建仓
    if init == 1:
        codes = _resolve_bucket(master_dates[trade_date], top3_override)
        o0, c0 = basket_oc(trade_date, codes)
        nav0 = (c0 / o0) * (1 - ONE_WAY_FEE)
        cur_codes = codes
        cur_w = _half_pos_weight(master_dates, trade_date, index_closes)
        pos = 1
    else:
        if div_on:
            do = div_open[trade_date]
            dc = div_close[trade_date]
            nav0 = (dc / do) * (1 - ONE_WAY_FEE) if (do and do > 0) else 1.0
        else:
            nav0 = 1.0
        cur_codes = None
        pos = 0
    nav[trade_date] = nav0
    positions[trade_date] = init

    for i in range(trade_date + 1, n):
        sig_prev = sig_by_date.get(master_dates[i - 1])
        if sig_prev is None:
            sig_prev = pos
        tgt = sig_prev
        if pos == 1:
            o_prev, c_prev = basket_oc(i - 1, cur_codes)
            o_cur, c_cur = basket_oc(i, cur_codes)
            ov = o_cur / c_prev
            if tgt == 1:
                new_codes = _resolve_bucket(master_dates[i], top3_override)
                if new_codes != cur_codes:
                    o1n, c1n = basket_oc(i, new_codes)
                    idr = (1 - ONE_WAY_FEE) * (c1n / o1n)
                    cur_codes = new_codes
                else:
                    idr = c_cur / o_cur
                dayfac = ov * idr
                if HALF_POS_ENABLED:
                    dayfac = 1.0 + cur_w * (dayfac - 1.0)
            else:
                if div_on:
                    do = div_open[i]
                    dc = div_close[i]
                    idr = (1 - ONE_WAY_FEE) * (dc / do) if (do and do > 0) else (1 - ONE_WAY_FEE)
                else:
                    idr = (1 - ONE_WAY_FEE)
                dayfac = ov * idr
                cur_codes = None
        else:
            if div_on:
                dc_prev = div_close[i - 1]
                do_cur = div_open[i]
                dc_cur = div_close[i]
                ov = do_cur / dc_prev if (dc_prev and dc_prev > 0) else 1.0
            else:
                ov = 1.0
            if tgt == 0:
                if div_on:
                    dc_cur = div_close[i]
                    do_cur = div_open[i]
                    idr = dc_cur / do_cur if (do_cur and do_cur > 0) else 1.0
                else:
                    idr = 1.0
                dayfac = ov * idr
            else:
                if entry_block and master_dates[i] in entry_block:
                    tgt = 0          # 政策底冷却期：不买入，保持空仓
                    if div_on:
                        dc_cur = div_close[i]
                        do_cur = div_open[i]
                        idr = dc_cur / do_cur if (do_cur and do_cur > 0) else 1.0
                    else:
                        idr = 1.0
                    dayfac = ov * idr
                else:
                    codes = _resolve_bucket(master_dates[i], top3_override)
                    o1, c1 = basket_oc(i, codes)
                    dayfac = ov * (1 - ONE_WAY_FEE) * (c1 / o1)
                    cur_codes = codes
                    # 建仓日: 依建仓前指数从低点涨幅, 判定本成长期仓位系数
                    cur_w = _half_pos_weight(master_dates, i, index_closes)
                    if HALF_POS_ENABLED:
                        dayfac = 1.0 + cur_w * (dayfac - 1.0)
        nav[i] = nav[i - 1] * dayfac
        positions[i] = tgt
        pos = tgt
    return nav, positions


def growth_entry_profit_map(master_dates, positions, nav):
    """返回 {信号切入成长日(str): 该成长持有段是否盈利(bool)}。

    用于趋势图成长标记着色: 盈利→紫(#a855f7), 未盈利→蓝(#58a6ff)。
    进场执行日在信号日次交易日, 故标记日取 master_dates[i-1]; 同时以执行日
    master_dates[i] 兜底, 提高与趋势图信号日的匹配容错。
    """
    out, n = {}, len(master_dates)
    i = 0
    while i < n:
        if positions[i] == 1 and (i == 0 or positions[i - 1] in (0, None)):
            j = i + 1
            while j < n and positions[j] == 1:
                j += 1
            exit_idx = (j - 1) if j < n else (n - 1)
            profit = (nav[exit_idx] / nav[i] - 1) > 0 if nav[i] > 0 else False
            marker = master_dates[i - 1] if i >= 1 else master_dates[i]
            out[marker] = profit
            out[master_dates[i]] = profit   # 兜底键(执行日)
            i = j if j < n else n
        else:
            i += 1
    return out


# ─── 策略计算 ──────────────────────────────────────────

def align_data(series_a: list[dict], series_b: list[dict]) -> tuple[list, list, list]:
    """对齐两组数据的日期"""
    lookup_a = {r["date"]: r["close"] for r in series_a}
    lookup_b = {r["date"]: r["close"] for r in series_b}
    common_dates = sorted(set(lookup_a.keys()) & set(lookup_b.keys()))
    return common_dates, [lookup_a[d] for d in common_dates], [lookup_b[d] for d in common_dates]


def calc_ma(values: list[float], window: int) -> list[float | None]:
    """计算简单移动平均"""
    ma = []
    for i in range(len(values)):
        if i < window - 1:
            ma.append(None)
        else:
            ma.append(sum(values[i - window + 1: i + 1]) / window)
    return ma


def calc_ma_band_signal(ratios: list[float], mas: list[float | None],
                        band: float) -> list[dict]:
    """
    计算缓冲均线信号

    规则:
      - Ratio >= MA × (1 + band)  → state = 1 (成长期, 持成长)
      - Ratio <= MA × (1 - band)  → state = 0 (红利期, 持红利)
      - 缓冲区内 → state 延续上一日 (由信号链的上一日决定，完全由数据确定)

    返回: [{"date", "ratio", "ma", "upper", "lower", "state", "signal", "zone"}, ...]
    """
    signals = []
    last_state = None

    for i in range(len(ratios)):
        if mas[i] is None:
            continue

        r = ratios[i]
        m = mas[i]
        upper = m * (1 + band)
        lower = m * (1 - band)

        if r >= upper:
            state = 1
            zone = "突破上轨"
        elif r <= lower:
            state = 0
            zone = "跌破下轨"
        else:
            # 缓冲区内
            if last_state is None:
                state = 1 if r >= m else 0   # 初始化: 按均线判断
                zone = "缓冲区内(初始)"
            else:
                state = last_state
                zone = "缓冲区内(维持)"

        last_state = state
        signals.append({
            "date": "",
            "ratio": round(r, 4),
            "ma": round(m, 4),
            "upper": round(upper, 4),
            "lower": round(lower, 4),
            "state": state,
            "signal": "成长" if state == 1 else "红利",
            "zone": zone,
        })

    return signals


def calc_strategy_returns(growth_closes: list[float], div_closes: list[float],
                          growth_opens: list[float | None], div_opens: list[float | None],
                          dates_list: list[str]) -> tuple[list, list, list, list]:
    """计算策略轮动收益 (无前视偏差, 开盘价执行)。

    方法论与 growth_dividend_backtest.py 完全一致:
      - Day T-1 收盘信号 → Day T 开盘执行调仓
      - 隔夜收益: 前仓位 × (T开盘 / T-1收盘)
      - 日内收益: 新仓位 × (T收盘 / T开盘)，调仓日扣单边费 ONE_WAY_FEE
      - 红利贡献净值只在持红利期间累积红利资产收益；成长贡献同理
      - 恒等式: 策略终值 = 红利贡献 × 成长贡献 (误差≈0)

    返回 (nav, positions, div_nav, growth_nav)，四者长度均等于 len(dates_list)，
    nav[i]/positions[i] 对应 dates_list[i]；建仓前的日期 nav=1.0, position=None。
    opens 为与 dates_list 对齐的列表，缺失(None)时回退为同日的收盘价(隔夜收益=1)。
    """
    n = len(dates_list)
    ratios = [g / d for g, d in zip(growth_closes, div_closes)]
    mas = calc_ma(ratios, MA_WINDOW)
    signals = calc_ma_band_signal(ratios, mas, MA_BAND)
    sig_by_date: dict = {}
    valid_start = len(ratios) - len(signals)
    for j, s in enumerate(signals):
        sig_by_date[dates_list[valid_start + j]] = s["state"]

    def _open(opens, i, closes):
        o = opens[i] if i < len(opens) and opens[i] is not None else None
        return o if o is not None else closes[i]

    # 第一个有效信号日 → 次日开盘建仓
    first_idx = next((i for i in range(n) if sig_by_date.get(dates_list[i]) is not None), None)
    if first_idx is None or first_idx + 1 >= n:
        return [1.0] * n, [None] * n, [1.0] * n, [1.0] * n
    trade_date = first_idx + 1
    init = sig_by_date[dates_list[first_idx]]

    g_open = _open(growth_opens, trade_date, growth_closes)
    g_close = growth_closes[trade_date]
    d_open = _open(div_opens, trade_date, div_closes)
    d_close = div_closes[trade_date]
    if init == 1:
        nav0 = (g_close / g_open) * (1 - ONE_WAY_FEE)
        growth_nav0, div_nav0 = nav0, 1.0
    else:
        nav0 = (d_close / d_open) * (1 - ONE_WAY_FEE)
        div_nav0, growth_nav0 = nav0, 1.0

    nav = [1.0] * n
    div_nav = [1.0] * n
    growth_nav = [1.0] * n
    positions = [None] * n
    nav[trade_date] = nav0
    div_nav[trade_date] = div_nav0
    growth_nav[trade_date] = growth_nav0
    positions[trade_date] = init
    pos = init

    for i in range(trade_date + 1, n):
        sig_prev = sig_by_date.get(dates_list[i - 1])
        if sig_prev is None:
            sig_prev = pos

        go = _open(growth_opens, i, growth_closes)
        gc = growth_closes[i]
        do = _open(div_opens, i, div_closes)
        dc = div_closes[i]
        gcp = growth_closes[i - 1]
        dcp = div_closes[i - 1]

        # 隔夜腿 (前一日仓位): close[T-1] -> open[T]
        if pos == 1:
            ov_g, ov_d = go / gcp, 1.0
        else:
            ov_d, ov_g = do / dcp, 1.0
        # 日内腿 (切换后仓位): open[T] -> close[T]
        switched = (sig_prev != pos)
        if sig_prev == 1:
            id_g = ((1 - ONE_WAY_FEE) * (gc / go)) if switched else (gc / go)
            id_d = 1.0
        else:
            id_d = ((1 - ONE_WAY_FEE) * (dc / do)) if switched else (dc / do)
            id_g = 1.0

        nav[i] = nav[i - 1] * ov_g * ov_d * id_g * id_d
        growth_nav[i] = growth_nav[i - 1] * ov_g * id_g
        div_nav[i] = div_nav[i - 1] * ov_d * id_d
        positions[i] = sig_prev
        pos = sig_prev

    return nav, positions, div_nav, growth_nav


def compute_annual_returns(dates: list, nav: list) -> list:
    """计算策略净值在每一自然年的涨幅。

    nav[i] 对应 dates[i] 收盘后的净值（开盘价执行，nav[0]=1.0 基准）。
    对每自然年 Y，取该年最后一个交易日的 nav 作为年末值，取上一年最后一个
    交易日的 nav 作为年初值；首年年初 = nav[0]（=1.0，资金起点）。
    返回 [(year, ret), ...]，ret 为小数（+0.231 表示 +23.1%）。
    注意: 若数据起点非 1 月 1 日（如 2010-07 起），首年涨幅实为部分年涨幅；
    若数据截止非 12 月 31 日（如年中），末年涨幅为年内至今涨幅。
    """
    if not dates or not nav:
        return []
    year_end_idx = {}
    for i, d in enumerate(dates):
        year_end_idx[d.year] = i  # 覆盖为当年最后一个交易日的索引
    out = []
    prev_nav = None
    for y in sorted(year_end_idx.keys()):
        end_nav = nav[year_end_idx[y]]
        start_nav = nav[0] if prev_nav is None else prev_nav
        out.append((y, end_nav / start_nav - 1.0))
        prev_nav = end_nav
    return out


# ─── 主分析 ────────────────────────────────────────────

def analyze(growth_key: str, growth_profit_map=None, prep=None) -> dict:
    """分析给定成长指数的缓冲均线信号"""
    growth_info = INDICES[growth_key]
    div_info = INDICES["dividend"]

    print(f"\n{'='*50}")
    print(f"获取 {growth_info['name']}({growth_info['code']}) 数据...")
    growth_data = get_index_data(growth_info)

    print(f"获取 {div_info['name']}({div_info['code']}) 数据...")
    div_data = get_index_data(div_info)

    if growth_data is None or div_data is None:
        return {"error": "数据获取失败，请检查网络连接"}

    dates, growth_closes, div_closes = align_data(growth_data, div_data)

    if len(growth_closes) < MA_WINDOW:
        return {"error": f"共同交易日不足 {MA_WINDOW} 天 (只有 {len(growth_closes)} 天)"}

    # 计算比值和均线
    ratios = [g / d for g, d in zip(growth_closes, div_closes)]
    mas = calc_ma(ratios, MA_WINDOW)

    # 计算缓冲均线信号 (基于完整数据窗口重算，结果完全由数据决定，无外部状态依赖)
    all_signals = calc_ma_band_signal(ratios, mas, MA_BAND)

    # 关联日期
    valid_start = len(ratios) - len(all_signals)
    for j, s in enumerate(all_signals):
        s["date"] = dates[valid_start + j]
        s["growth_close"] = round(growth_closes[valid_start + j], 2)
        s["dividend_close"] = round(div_closes[valid_start + j], 2)

    # 最近10个信号
    recent = all_signals[-10:]

    current = recent[-1]

    # 检查是否有信号切换 (上轨/下轨 触发)
    signal_change = None
    if len(recent) >= 2:
        prev = recent[-2]
        if prev["signal"] != current["signal"] and current["zone"] != "缓冲区内(维持)":
            signal_change = {
                "from": prev["signal"], "to": current["signal"],
                "date": current["date"], "trigger": current["zone"],
            }

    result = {
        "index_pair": f"{growth_info['name']} vs {div_info['name']}",
        "growth_code": growth_info["code"],
        "dividend_code": div_info["code"],
        "strategy": f"缓冲均线策略 (带宽={MA_BAND*100:.1f}%, 均线={MA_WINDOW}日)",
        "current_signal": current["signal"],
        "current_zone": current["zone"],
        "current_ratio": current["ratio"],
        "current_ma": current["ma"],
        "current_upper": current["upper"],
        "current_lower": current["lower"],
        "latest_date": current["date"],
        "ratio_ma_diff": round(current["ratio"] - current["ma"], 4),
        "ratio_ma_diff_pct": round((current["ratio"] / current["ma"] - 1) * 100, 2),
        "distance_to_upper": round((current["ratio"] / current["upper"] - 1) * 100, 2),
        "distance_to_lower": round((current["ratio"] / current["lower"] - 1) * 100, 2),
        "signal_change": signal_change,
        "recent_10d": recent,
        "fetch_time": now_cn().strftime("%Y-%m-%d %H:%M:%S"),
    }

    # 生成可视化图表 (长期趋势、短期细节)
    date_str = now_cn().strftime("%Y%m%d")
    code = growth_info["code"]
    chart_paths = []

    # --- 短期细节图 (2个月) — 先放上面，重点 ---
    chart_short = str(CACHE_DIR / f"chart_{code}_short_{date_str}.png")
    try:
        plot_chart_short(all_signals, result, chart_short,
                         profit_map=growth_profit_map)
        chart_paths.append(("short", chart_short))
    except Exception as e:
        print(f"  短期图表生成失败: {e}")

    # --- 长期趋势图 (拉满历史) — 放下面，参考 ---
    chart_long = str(CACHE_DIR / f"chart_{code}_long_{date_str}.png")
    try:
        nav = prep.get("cyb_growth_nav") if prep else None
        nav_dates = prep.get("cyb_div_dates") if prep else None
        plot_chart_long(all_signals, result, chart_long,
                        profit_map=growth_profit_map, nav=nav, nav_dates=nav_dates)
        chart_paths.append(("long", chart_long))
    except Exception as e:
        print(f"  长期图表生成失败: {e}")

    result["chart_paths"] = chart_paths
    return result


# ─── 报告格式化 ────────────────────────────────────────

def format_report(result: dict) -> str:
    """格式化输出报告"""
    if "error" in result:
        return f"ERROR: {result['error']}"

    signal = result["current_signal"]
    emoji = ">>" if signal == "成长" else "<<"
    zone = result["current_zone"]
    diff_pct = result["ratio_ma_diff_pct"]
    direction = "上方" if diff_pct > 0 else "下方"

    lines = [
        "=" * 62,
        f"  成长/红利风格轮动 — {result['strategy']}",
        "=" * 62,
        f"  指数对:    {result['index_pair']}",
        f"  数据时间:  {result['fetch_time']}",
        f"  最新交易日:{result['recent_10d'][-1]['date']}",
        "",
        f"  | 当前信号:  {emoji}  {signal.upper()}期",
        f"  | 触发区域:  {zone}",
        "",
        f"  比值 (成长/红利): {result['current_ratio']:.4f}",
        f"  20日均线:          {result['current_ma']:.4f}",
        f"  上轨 (均线+1%):     {result['current_upper']:.4f}",
        f"  下轨 (均线-1%):     {result['current_lower']:.4f}",
        f"  与均线偏离:        {diff_pct:+.2f}%  (比值在均线{direction})",
        f"  距上轨:            {result['distance_to_upper']:+.2f}%",
        f"  距下轨:            {result['distance_to_lower']:+.2f}%",
    ]

    if result["signal_change"]:
        sc = result["signal_change"]
        lines.append(f"\n  ⚡ 信号切换: {sc['from']} -> {sc['to']} ({sc['date']})  触发:{sc['trigger']}")

    lines.append(f"\n  最近走势:")
    lines.append(f"  {'日期':<12} {'成长':>10} {'红利':>10} {'比值':>8} {'均线':>8} {'信号':>6} {'区域'}")
    lines.append(f"  {'-'*70}")
    for r in result["recent_10d"]:
        tag = "<-" if r == result["recent_10d"][-1] else "  "
        lines.append(
            f"{tag}{r['date']:<11} {r['growth_close']:>10.2f} {r['dividend_close']:>10.2f} "
            f"{r['ratio']:>8.4f} {r['ma']:>8.4f} {r['signal']:>6} {r['zone']}"
        )

    lines.append(f"\n  规则:")
    lines.append(f"    比值 >= 均线×1.01 (上轨) → 持成长")
    lines.append(f"    比值 <= 均线×0.99 (下轨) → 持红利")
    lines.append(f"    上下轨之间 → 维持原仓位 (避免频繁换仓)")
    if result.get("chart_paths"):
        lines.append(f"\n  📊 趋势图:")
        for ctype, cpath in result["chart_paths"]:
            label = {"long": "长期(3年)", "short": "短期(2月)"}
            lines.append(f"     {label.get(ctype, ctype)}: {cpath}")
    lines.append(f"\n  仅供研究参考, 不构成投资建议")
    lines.append("=" * 62)
    return "\n".join(lines)


def format_brief(result: dict, basket_info: dict | None = None) -> str:
    """简洁版报告 (用于消息推送/保存)"""
    if "error" in result:
        return f"[轮动监控] 错误: {result['error']}"

    signal = result["current_signal"]
    emoji = "📈" if signal == "成长" else "💰"
    diff_pct = result["ratio_ma_diff_pct"]

    lines = [
        f"{emoji} 创红方案每日监控 {result['index_pair']}",
        f"信号: {signal}期",
        f"区域: {result['current_zone']}",
        f"比值: {result['current_ratio']:.4f} | 均线: {result['current_ma']:.4f}",
        f"偏离: {diff_pct:+.2f}%",
        f"距上轨: {result['distance_to_upper']:+.2f}% | 距下轨: {result['distance_to_lower']:+.2f}%",
    ]

    if result["signal_change"]:
        sc = result["signal_change"]
        lines.insert(2, f"⚡ 切换: {sc['from']}→{sc['to']} 触发:{sc['trigger']}")

    lines.append(f"\n{result['fetch_time']} | 策略: {result['strategy']}")
    if result.get("chart_paths"):
        lines.append(f"📊 图表: {len(result['chart_paths'])} 张 (长期/短期)")

    # 创红方案篮子信息 (资讯联动)
    if basket_info:
        top3 = basket_info["top3"]
        names = "、".join(t["name"] for t in top3)
        lines.append(f"\n🧺 当前篮子: {names}（创业板50 TOP3）")
        lines.append(f"   下次调仓(执行): {basket_info['next_rebalance']}（剩 {basket_info['days_left']} 天）")
        if basket_info.get("next_effective"):
            lines.append(f"   官方生效: {basket_info['next_effective']}（剩 {basket_info['days_left_effective']} 天）")
        lines.append(f"   数据源: {basket_info['source']}{basket_info['note']}")
    return "\n".join(lines)


# ─── 可视化图表 (长期 / 短期) ───────────────────────────

CHART_LONG_DAYS = 2000   # 长期图: 拉满全部可用历史(~8年), 看清长周期
CHART_SHORT_DAYS = 90    # 短期图: 近3个月交易日, 观察近期拐点


def setup_chinese_font():
    """配置中文字体 —— 直接按文件路径查找, 不依赖 matplotlib 字体名解析

    策略: 找到字体 .ttc/.ttf 物理文件 → FontProperties(fname=路径) 提取真名
    → 直接设为 font.family (跳过 sans-serif 回退链, 避免 DejaVu Sans 拦截 CJK)
    """
    import matplotlib
    import matplotlib.font_manager as fm
    import glob as _glob

    font_file = None

    # ── 1. Linux / GitHub Actions 字体路径 ──
    linux_bases = ["/usr/share/fonts", "/usr/local/share/fonts"]
    linux_patterns = [
        "NotoSans*CJK*.ttc", "NotoSans*CJK*.ttf",
        "NotoSans*SC*.ttc", "NotoSans*SC*.ttf",
        "wqy*.ttc", "wqy*.ttf",
        "WenQuanYi*.ttc", "WenQuanYi*.ttf",
    ]
    for base in linux_bases:
        if not os.path.exists(base):
            continue
        for pattern in linux_patterns:
            found = sorted(_glob.glob(os.path.join(base, "**", pattern), recursive=True))
            if found:
                font_file = found[0]
                break
        if font_file:
            break

    # ── 2. Windows 字体路径 ──
    if not font_file and os.name == "nt":
        win_font_dir = os.environ.get("WINDIR", r"C:\Windows") + r"\Fonts"
        win_candidates = [
            "msyh.ttc",       # 微软雅黑
            "msyhbd.ttc",     # 微软雅黑粗体
            "simhei.ttf",     # 黑体
            "simsun.ttc",     # 宋体
            "simkai.ttf",     # 楷体
            "msjh.ttc",       # 微软正黑体
            "msjhbd.ttc",
        ]
        for cand in win_candidates:
            path = os.path.join(win_font_dir, cand)
            if os.path.exists(path):
                font_file = path
                break
        # 也尝试通过 matplotlib fontManager 搜索 Windows 已注册字体
        if not font_file:
            try:
                for cand_name in ["Microsoft YaHei", "SimHei", "SimSun", "NSimSun"]:
                    try:
                        fp = fm.FontProperties(family=cand_name)
                        path = fm.findfont(fp)
                        if path and "DejaVu" not in path and os.path.exists(path):
                            font_file = path
                            break
                    except Exception:
                        continue
            except Exception:
                pass

    if not font_file:
        print("  [字体] ❌ 未找到 CJK 字体文件, 中文将显示方框", file=sys.stderr)
        return "sans-serif"

    print(f"  [字体] 找到字体文件: {font_file}", file=sys.stderr)

    # ── 核心: 用 FontProperties(fname=) 直取字体真名 ──
    try:
        fp = fm.FontProperties(fname=font_file)
        font_name = fp.get_name()
        print(f"  [字体] FontProperties 解析 → 真实名称: '{font_name}'", file=sys.stderr)
    except Exception as e:
        print(f"  [字体] FontProperties 失败: {e}, 回退", file=sys.stderr)
        return "sans-serif"

    # 注册到 fontManager + 清除缓存以防万一
    try:
        fm.fontManager.addfont(font_file)
        print(f"  [字体] 已注册到 fontManager", file=sys.stderr)
    except Exception:
        pass

    # 清理缓存
    cache_dir = matplotlib.get_cachedir()
    for pat in ["fontlist*.json", "fontlist-v*.json"]:
        for cf in _glob.glob(os.path.join(cache_dir, pat)):
            try:
                os.remove(cf)
            except Exception:
                pass

    return font_name


def _setup_dark_style():
    """统一深色主题配置"""
    import matplotlib.pyplot as plt
    font_name = setup_chinese_font()

    # 抑制 matplotlib 启动期噪音(font cache 构建/字体查找 DEBUG/INFO 日志),
    # 减少每日运行日志体积, 让输出更干净、token 消耗更低
    try:
        import logging as _logging
        import matplotlib as _mpl
        _logging.getLogger("matplotlib").setLevel(_logging.ERROR)
        _mpl.set_loglevel("ERROR")
    except Exception:
        pass

    # ── 关键: font.family 直接设为 CJK 字体名, 不走 sans-serif 回退链 ──
    # 原因: font.family='sans-serif' → DejaVu Sans 在回退链最前会拦截渲染
    #   → CJK 字符缺字时 matplotlib 某些版本不自动回退 → 方框/乱码
    # 解决: font.family 设为 CJK 字体真实名称, 它本身包含拉丁字符 → 全正常
    if font_name != "sans-serif":
        plt.rcParams["font.family"] = font_name
    else:
        # Linux 常见 CJK 字体名称 (最后的回退)
        for fallback in ["Noto Sans CJK SC", "WenQuanYi Micro Hei",
                          "Noto Sans CJK TC", "Noto Sans CJK"]:
            from matplotlib.font_manager import findfont
            try:
                findfont(fallback, fallback_to_default=False)
                plt.rcParams["font.family"] = fallback
                break
            except Exception:
                continue

    plt.rcParams["font.size"] = 14
    plt.rcParams["axes.labelsize"] = 14
    plt.rcParams["xtick.labelsize"] = 12
    plt.rcParams["ytick.labelsize"] = 12
    plt.rcParams["legend.fontsize"] = 13
    plt.rcParams["axes.titlesize"] = 16
    plt.rcParams["axes.unicode_minus"] = False
    print(f"  [字体] rcParams['font.family'] = '{plt.rcParams['font.family']}'", file=sys.stderr)


def _style_ax(ax, ylabel: str = ""):
    """统一坐标轴美化"""
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color("#30363d")
    ax.spines["bottom"].set_color("#30363d")
    ax.tick_params(colors="#8b949e", labelsize=12)
    ax.grid(True, alpha=0.12, color="#8b949e")
    if ylabel:
        ax.set_ylabel(ylabel, color="#8b949e", fontsize=13)


def _draw_signal_zones(ax, dates, sig_labels, alpha_growth=0.06, alpha_div=0.04):
    """绘制成长期/红利期背景着色"""
    in_growth = False
    zone_start = 0
    for i in range(len(dates)):
        is_growth = sig_labels[i] == "成长"
        if i == 0:
            in_growth = is_growth
            zone_start = 0
        elif is_growth != in_growth:
            if in_growth:
                ax.axvspan(dates[zone_start], dates[i], alpha=alpha_growth, color="#1a3a6e")
            else:
                ax.axvspan(dates[zone_start], dates[i], alpha=alpha_div, color="#3d1a1a")
            in_growth = is_growth
            zone_start = i
    if in_growth:
        ax.axvspan(dates[zone_start], dates[-1], alpha=alpha_growth, color="#1a3a6e")
    else:
        ax.axvspan(dates[zone_start], dates[-1], alpha=alpha_div, color="#3d1a1a")


def _add_signal_markers(ax, dates, ratios, sig_labels, zones, show_labels=True,
                         profit_map=None):
    """标注信号切换点。

    成长(▲)标记按该持有段是否盈利着色: 盈利→紫(#a855f7), 未盈利→蓝(#58a6ff);
    红利(▼)标记保持红(#ff4444)。profit_map 为 growth_entry_profit_map 的输出。
    """
    for i in range(1, len(dates)):
        if zones[i] != "缓冲区内(维持)" and sig_labels[i] != sig_labels[i - 1]:
            is_growth = (sig_labels[i] == "成长")
            color = "#ff4444"                      # 红利(▼) 红
            if is_growth:
                if profit_map is not None:
                    d = dates[i].strftime("%Y-%m-%d") if hasattr(dates[i], "strftime") \
                        else str(dates[i])
                    profitable = profit_map.get(d)
                    color = "#a855f7" if profitable else "#58a6ff"   # 盈利紫/未盈利蓝
                else:
                    color = "#a855f7"
            marker = "▲" if is_growth else "▼"
            ax.scatter(dates[i], ratios[i], color=color, s=50, zorder=10,
                       edgecolors="white", linewidths=0.8)
            if show_labels:
                ax.annotate(marker, (dates[i], ratios[i]),
                            textcoords="offset points",
                            xytext=(0, 15 if is_growth else -18),
                            fontsize=10, color=color, ha="center", fontweight="bold")


def _add_info_box(ax, result: dict):
    """添加信号信息框"""
    info = (
        f"信号: {result['current_signal']}期\n"
        f"比值: {result['current_ratio']:.4f} | 均线: {result['current_ma']:.4f}\n"
        f"偏离: {result['ratio_ma_diff_pct']:+.2f}% | "
        f"距上轨: {result['distance_to_upper']:+.2f}% | 距下轨: {result['distance_to_lower']:+.2f}%"
    )
    ax.text(0.02, 0.97, info, transform=ax.transAxes,
            fontsize=12, color="#8b949e", va="top", ha="left",
            bbox=dict(boxstyle="round,pad=0.5", facecolor="#161b22",
                       edgecolor="#30363d", alpha=0.9))


def _add_legend(ax, lines: list):
    """添加图例 (深色主题) — 图表下方两列，永不遮挡曲线"""
    legend = ax.legend(lines, [l.get_label() for l in lines],
                       loc="upper center", bbox_to_anchor=(0.5, -0.10),
                       framealpha=0.85, fontsize=11, ncol=2,
                       facecolor="#161b22", edgecolor="#30363d",
                       labelcolor="#e6edf3")
    for text in legend.get_texts():
        text.set_color("#e6edf3")


def _plot_current_marker(ax, sig_labels, dates, ratios, *, s=80, lw=1.2, text, xytext):
    """当前位置标记: 成长期=金色, 红利期=红色; 尺寸小避免遮挡趋势线。"""
    current_signal = sig_labels[-1]
    color = "#FFC832" if current_signal == "成长" else "#ff4444"
    ax.scatter(dates[-1], ratios[-1], color=color, s=s, zorder=15,
               edgecolors="white", linewidths=lw)
    ax.annotate(text, (dates[-1], ratios[-1]),
                textcoords="offset points", xytext=xytext,
                fontsize=10, color=color, fontweight="bold", va="center")


# ── 图表 1: 长期趋势 (约1年) ──────────────────────────────

def plot_chart_long(signals: list[dict], result: dict, save_path: str,
                    profit_map=None, nav=None, nav_dates=None):
    """长期趋势图 — 比值+均线+上下轨走势(拉满历史), 叠加『只做成长』累计净值(紫, 右轴)"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    from datetime import datetime as dt

    _setup_dark_style()

    display = signals[-CHART_LONG_DAYS:] if len(signals) > CHART_LONG_DAYS else signals
    dates = [dt.strptime(s["date"], "%Y-%m-%d") for s in display]
    ratios = [s["ratio"] for s in display]
    mas = [s["ma"] for s in display]
    uppers = [s["upper"] for s in display]
    lowers = [s["lower"] for s in display]
    sig_labels = [s["signal"] for s in display]
    zones = [s["zone"] for s in display]

    fig, ax = plt.subplots(figsize=(22, 7.5))
    fig.patch.set_facecolor("#0d1117")
    ax.set_facecolor("#0d1117")

    _draw_signal_zones(ax, dates, sig_labels, alpha_growth=0.05, alpha_div=0.03)

    l1 = ax.plot(dates, uppers, color="#58a6ff", linewidth=0.8, linestyle="--",
                 alpha=0.6, label="上轨(MAx1.01)")[0]
    l2 = ax.plot(dates, lowers, color="#ff6b6b", linewidth=0.8, linestyle="--",
                 alpha=0.6, label="下轨(MAx0.99)")[0]
    l3 = ax.plot(dates, mas, color="#f08d49", linewidth=1.5, alpha=0.85,
                 label="20日均线")[0]
    l4 = ax.plot(dates, ratios, color="#58a6ff", linewidth=1.8, alpha=1.0,
                 label="成长/红利 比值")[0]

    _add_signal_markers(ax, dates, ratios, sig_labels, zones, show_labels=False,
                         profit_map=profit_map)

    # ── 叠加『只做成长』累计净值(紫色, 右轴) ──
    nav_line = None
    if nav is not None and nav_dates is not None:
        _nav_map = {d: v for d, v in zip(nav_dates, nav)}
        _nx, _ny = [], []
        for s in display:
            v = _nav_map.get(s["date"])
            if v is not None:
                _nx.append(dt.strptime(s["date"], "%Y-%m-%d"))
                _ny.append(v)
        if _nx:
            ax2 = ax.twinx()
            ax2.set_facecolor("none")
            nav_line = ax2.plot(_nx, _ny, color="#a855f7", linewidth=2.2,
                                alpha=0.92, zorder=4,
                                label="只做成长 累计净值(紫)")[0]
            ax2.set_yscale("log")
            ax2.set_ylabel("只做成长 累计净值(倍)", color="#a855f7", fontsize=13)
            ax2.tick_params(colors="#a855f7", labelsize=11)
            _lo = min(_ny)
            ax2.set_ylim(max(_lo * 0.95, 0.1), max(_ny) * 1.15)

    # 当前位置标记: 成长期=金色, 红利期=红色
    _plot_current_marker(ax, sig_labels, dates, ratios, s=80, lw=1.2,
                         text=f"  {sig_labels[-1]}期", xytext=(8, 0))

    _add_info_box(ax, result)
    _style_ax(ax, ylabel="成长/红利 比值")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y/%m"))
    ax.xaxis.set_major_locator(mdates.MonthLocator(interval=2))
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f"{v:.4f}"))
    fig.autofmt_xdate(rotation=30)

    # 对数纵轴: 同等比例涨跌等距, 便于看清早年走势
    ax.set_yscale("log")
    ax.yaxis.set_major_locator(matplotlib.ticker.LogLocator(base=10.0, numticks=8))

    plt.suptitle(f"{result['index_pair']} — 长期趋势 (全部历史)",
                 fontsize=20, color="#e6edf3", fontweight="bold", y=0.98)
    _add_legend(ax, [l4, l3, l1, l2, nav_line] if nav_line else [l4, l3, l1, l2])

    fig.tight_layout(rect=[0, 0.12, 1, 0.93])
    fig.savefig(save_path, dpi=150, facecolor="#0d1117", bbox_inches="tight")
    plt.close(fig)


# ── 图表 2: 短期细节 (约2个月) ──────────────────────────

def plot_chart_short(signals: list[dict], result: dict, save_path: str,
                      profit_map=None):
    """短期细节图 — 近2个月的比值走势+精确信号标注，聚焦短期拐点"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    from datetime import datetime as dt

    _setup_dark_style()

    display = signals[-CHART_SHORT_DAYS:] if len(signals) > CHART_SHORT_DAYS else signals
    dates = [dt.strptime(s["date"], "%Y-%m-%d") for s in display]
    ratios = [s["ratio"] for s in display]
    mas = [s["ma"] for s in display]
    uppers = [s["upper"] for s in display]
    lowers = [s["lower"] for s in display]
    sig_labels = [s["signal"] for s in display]
    zones = [s["zone"] for s in display]

    fig, ax = plt.subplots(figsize=(20, 7))
    fig.patch.set_facecolor("#0d1117")
    ax.set_facecolor("#0d1117")

    _draw_signal_zones(ax, dates, sig_labels, alpha_growth=0.08, alpha_div=0.06)

    l1 = ax.plot(dates, uppers, color="#58a6ff", linewidth=1.0, linestyle="--",
                 alpha=0.7, label="上轨(MAx1.01)")[0]
    l2 = ax.plot(dates, lowers, color="#ff6b6b", linewidth=1.0, linestyle="--",
                 alpha=0.7, label="下轨(MAx0.99)")[0]
    l3 = ax.plot(dates, mas, color="#f08d49", linewidth=1.8, alpha=0.9,
                 label="20日均线")[0]
    l4 = ax.plot(dates, ratios, color="#e6edf3", linewidth=2.5, alpha=1.0,
                 marker="o", markersize=3, markerfacecolor="#e6edf3",
                 label="成长/红利 比值")[0]

    _add_signal_markers(ax, dates, ratios, sig_labels, zones, show_labels=True,
                         profit_map=profit_map)

    # 当前位置标记: 成长期=金色, 红利期=红色
    _plot_current_marker(ax, sig_labels, dates, ratios, s=100, lw=1.5,
                         text=f"<- {sig_labels[-1]}期 ({result['current_zone']})",
                         xytext=(12, 0))

    _add_info_box(ax, result)
    _style_ax(ax, ylabel="成长/红利 比值")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d"))
    ax.xaxis.set_major_locator(mdates.WeekdayLocator(interval=2))
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f"{v:.4f}"))
    fig.autofmt_xdate(rotation=30)

    plt.suptitle(f"{result['index_pair']} — 短期细节 (近2月)",
                 fontsize=20, color="#e6edf3", fontweight="bold", y=0.98)
    _add_legend(ax, [l4, l3, l1, l2])

    fig.tight_layout(rect=[0, 0.12, 1, 0.93])
    fig.savefig(save_path, dpi=150, facecolor="#0d1117", bbox_inches="tight")
    plt.close(fig)


def _merge_price_maps(csv_rows, api_rows):
    """CSV长数据 + API最新数据合并, CSV优先(覆盖更早日期)。
    返回 (close_map, open_map); open 缺失记为 None(策略计算时回退收盘价)。"""
    close_map, open_map = {}, {}
    if csv_rows:
        for r in csv_rows:
            close_map[r["date"]] = r["close"]
            if r.get("open") is not None:
                open_map[r["date"]] = r["open"]
    if api_rows:
        for r in api_rows:
            if r["date"] not in close_map:
                close_map[r["date"]] = r["close"]
            if r["date"] not in open_map and r.get("open") is not None:
                open_map[r["date"]] = r["open"]
    return close_map, open_map


def prepare_backtest_data() -> dict | None:
    """一次性加载并合并长数据 + 腾讯API最新日, 计算创业板指/红利策略 NAV/信号/逐年收益。

    供 compose_all_charts 共用,
    消除原设计中创业板对 NAV 被算两遍、API 被调 6 次的冗余。
    返回 None 表示数据不全, 调用方应跳过相关图。
    """
    from datetime import datetime as dt

    div_info = INDICES["dividend"]
    cyb_info = INDICES["growth_cyb"]

    csv_data = load_long_csv_data()
    api_div = get_index_data(div_info)
    api_cyb = get_index_data(cyb_info)
    if not api_div or not api_cyb:
        print("  [数据] 腾讯API获取不全, 跳过往期收益图")
        return None

    div_map, div_open = _merge_price_maps(csv_data["000922"] if csv_data else None, api_div)
    cyb_map, cyb_open = _merge_price_maps(csv_data["399006"] if csv_data else None, api_cyb)

    cyb_div_dates = sorted(set(div_map.keys()) & set(cyb_map.keys()))
    if len(cyb_div_dates) < MA_WINDOW + 2:
        print(f"  [数据] 创板+红利交易日不足 ({len(cyb_div_dates)}天)")
        return None

    # 创业板指 vs 红利
    cyb_strat_nav, cyb_strat_pos, cyb_div_nav, cyb_growth_nav = calc_strategy_returns(
        [cyb_map[d] for d in cyb_div_dates], [div_map[d] for d in cyb_div_dates],
        [cyb_open.get(d) for d in cyb_div_dates], [div_open.get(d) for d in cyb_div_dates],
        cyb_div_dates)
    cyb_strat_dates = [dt.strptime(d, "%Y-%m-%d") for d in cyb_div_dates[-len(cyb_strat_nav):]]
    cyb_annual = compute_annual_returns(cyb_strat_dates, cyb_strat_nav)
    cyb_go_annual = compute_annual_returns(cyb_strat_dates, cyb_growth_nav)

    return {
        "div_map": div_map, "div_open": div_open,
        "cyb_map": cyb_map, "cyb_open": cyb_open,
        "cyb_div_dates": cyb_div_dates,
        "cyb_strat_nav": cyb_strat_nav, "cyb_strat_pos": cyb_strat_pos,
        "cyb_div_nav": cyb_div_nav, "cyb_growth_nav": cyb_growth_nav,
        "cyb_strat_dates": cyb_strat_dates, "cyb_annual": cyb_annual, "cyb_go_annual": cyb_go_annual,
    }


def save_report(result: dict, report_text: str):
    """保存报告"""
    date_str = now_cn().strftime("%Y%m%d")
    (CACHE_DIR / f"report_{date_str}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (CACHE_DIR / f"report_{date_str}.txt").write_text(report_text, encoding="utf-8")


# ─── 创红方案计算 (篮子 × 信号) ─────────────────────────

def _extend_index_with_fresh(market: str, code: str, recs: list) -> list:
    """用 get_index_data(更及时的腾讯端点) 补齐指数 recs 末尾缺失的交易日。

    背景: 盘中 gtimg 的 fqkline 日线常滞后一天(未收盘不更新), 而 get_index_data 用的端点
    能拿到当日盘中日线。若两者截止日不同, 直接用 gtimg 会导致创红方案回测比趋势信号少一天,
    出现"顶部写持有TOP3、持仓表却停在旧缺口"的不一致。这里把更及时的最后几天并回 recs。
    """
    try:
        fresh = get_index_data({"code": code, "market": market, "name": code})
        if not fresh:
            return recs
        by = {r["date"]: r for r in recs}
        last = max(by) if by else ""
        added = False
        for r in fresh:
            if r["date"] > last:
                by[r["date"]] = r
                added = True
        if added:
            return sorted(by.values(), key=lambda r: r["date"])
    except Exception:
        pass
    return recs


# ─── 大涨过热过滤 (纯跳过) ───────────────────────────
def _overheat_flag(closes: list[float], i: int, L: int, THRESH: float) -> bool:
    """closes[i] 前 L 个交易日窗口(含 i)内, 先谷后峰涨幅是否 >= THRESH。

    只认"先见低点、后见高点"的大涨(谷在前、峰在后), 即最近一波从底部涨起来的幅度;
    排除"先峰后谷"的下跌形态(那是大跌, 不是过热)。
    """
    lo = max(0, i - L + 1)
    w = closes[lo:i + 1]
    trough = min(w)
    tp = w.index(trough)
    peak = max(w[tp:])
    if trough <= 0:
        return False
    return (peak / trough - 1.0) >= THRESH


def overheat_skip_filter(master_dates: list[str], growth_closes: list[float],
                         sig_by_date: dict,
                         lookback: int = OVERHEAT_LOOKBACK,
                         thresh: float = OVERHEAT_THRESH,
                         enabled: bool = OVERHEAT_FILTER_ENABLED):
    """把"大涨过热"的买入信号置 0 (纯跳过, 继续空仓)。

    在买入信号日前 lookback 个交易日窗口内, 成长指(growth_closes)先谷后峰涨幅 >= thresh
    即判定为"大涨过热", 过滤该次买入、继续空仓, 直到窗口内涨幅回落到阈值以下才恢复。

    返回 (eff_sig_by_date, skipped_count, blocked_at_end, latest_signal_skipped):
      - eff_sig_by_date: 仅在原信号非 None 的日期有值(0/1), 与 sig_by_date 口径一致
      - skipped_count: 被过滤的买入次数
      - blocked_at_end: 序列末尾是否仍处于"大涨过热"窗口(当前成长买点会被跳过)
      - latest_signal_skipped: 最新一日若出现"应买入却被过滤", 为 True
    """
    if not enabled:
        return dict(sig_by_date), 0, False, False
    n = len(master_dates)
    eff: dict = {}
    blocked = False
    holding = False
    skipped = 0
    latest_signal_skipped = False
    for i, t in enumerate(master_dates):
        s = sig_by_date.get(t)
        if s is None:
            continue
        if blocked:
            eff[t] = 0
            if not _overheat_flag(growth_closes, i, lookback, thresh):
                blocked = False
        else:
            if s == 1:
                if holding:
                    eff[t] = 1                      # 已在持有 → 继续(不改退出逻辑)
                else:
                    if _overheat_flag(growth_closes, i, lookback, thresh):
                        blocked = True
                        eff[t] = 0
                        skipped += 1                # 本次买入被过滤
                        if i == n - 1:
                            latest_signal_skipped = True
                    else:
                        eff[t] = 1
                        holding = True
            else:
                eff[t] = 0
                holding = False
    return eff, skipped, blocked, latest_signal_skipped


def overheat_relief_estimate(growth_closes: list[float], master_dates: list[str],
                             lookback: int = OVERHEAT_LOOKBACK,
                             thresh: float = OVERHEAT_THRESH) -> dict:
    """估算"大涨过热过滤"的预计自动解除日期, 供报告提示(不改任何过滤逻辑)。

    原理: 过热由窗口内"先谷后峰涨幅>=thresh"触发; 随着窗口前滚, 触发该过热的临界谷
    (close <= peak/(1+thresh)) 滚出 lookback 交易日窗口后, 若期间不出现新的>=thresh
    谷峰组合, 过热自动解除。本函数定位窗口内最晚一个临界谷, 推算其滚出窗口的预计日期。
    """
    n = len(growth_closes)
    if n < 2 or not master_dates or n != len(master_dates):
        return {"active": False}
    active = _overheat_flag(growth_closes, n - 1, lookback, thresh) if n >= lookback else False
    if not active:
        return {"active": False}
    w_start = max(0, n - lookback)
    win = growth_closes[w_start:]
    if len(win) < 2:
        return {"active": True}
    peak_val = max(win)
    peak_idx = w_start + win.index(peak_val)
    peak_date = master_dates[peak_idx]
    threshold_low = peak_val / (1.0 + thresh)
    crit = [(master_dates[w_start + i], win[i]) for i in range(len(win)) if win[i] <= threshold_low]
    if not crit:
        return {"active": True, "peak": peak_val, "peak_date": peak_date,
                "threshold_low": threshold_low}
    crit.sort()
    last_low_date, last_low = crit[-1]
    g = master_dates.index(last_low_date)
    need = g + lookback - (n - 1)
    if need < 0:
        need = 0
    relief_idx = (n - 1) + need
    if relief_idx < n:
        relief_date = master_dates[relief_idx]
    else:
        try:
            from datetime import datetime as _dt, timedelta as _td
            d0 = _dt.strptime(master_dates[-1], "%Y-%m-%d")
            relief_date = (d0 + _td(days=int(need * 1.4))).strftime("%Y-%m-%d")
        except Exception:
            relief_date = "约%d个交易日后" % need
    return {
        "active": True,
        "peak": peak_val, "peak_date": peak_date,
        "threshold_low": threshold_low,
        "trigger_low_date": last_low_date, "trigger_low": last_low,
        "need_trading_days": need,
        "relief_date": relief_date,
    }

def compute_combined_strategy(top3_override=None) -> dict | None:
    """创红方案(创业板50 TOP3 篮子 × 红利信号)净值/逐年收益/逐年持仓。

    信号源: 创业板指(399006) vs 中证红利(000922) 缓冲均线 (与线上 24.06x 基线同口径)。
    资产: 成长期持当期创业板50 TOP3 等权, 红利期空仓 (regime B)。
    失败返回 None (降级, 不影响原报告)。
    """
    try:
        from datetime import datetime as dt
        from collections import defaultdict

        # 指数长数据: 腾讯 qfq 分块抓 2014-06 起 (不依赖 long_data, 自洽)
        cyb_recs = load_or_fetch_basket("sz", "399006", "qfq")
        div_recs = load_or_fetch_basket("sh", "000922", "qfq")
        # 与趋势信号同源/同截止日: 用更及时的端点补齐指数末尾交易日
        # (盘中 gtimg 日线滞后一天会导致创红回测比趋势少一天, 出现顶部/持仓表不一致)
        cyb_recs = _extend_index_with_fresh("sz", "399006", cyb_recs)
        div_recs = _extend_index_with_fresh("sh", "000922", div_recs)
        if not cyb_recs or not div_recs:
            print("  [创红方案] 指数数据不足, 跳过")
            return None
        cyb_map = {r["date"]: r["close"] for r in cyb_recs}
        div_map = {r["date"]: r["close"] for r in div_recs}
        master_dates = sorted(set(cyb_map) & set(div_map))
        if len(master_dates) < MA_WINDOW + 2:
            print(f"  [创红方案] 共同交易日不足 ({len(master_dates)})")
            return None

        cyb_closes = [cyb_map[d] for d in master_dates]
        div_closes = [div_map[d] for d in master_dates]
        ratios = [g / d for g, d in zip(cyb_closes, div_closes)]
        mas = calc_ma(ratios, MA_WINDOW)
        sigs = calc_ma_band_signal(ratios, mas, MA_BAND)
        valid_start = len(ratios) - len(sigs)
        sig_by_date = {master_dates[valid_start + j]: s["state"] for j, s in enumerate(sigs)}

        # ── 大涨过热过滤 (纯跳过): 应用到创红方案信号流 ──
        sig_by_date, _cf_skip, _cf_block, _cf_latest = overheat_skip_filter(
            master_dates, cyb_closes, sig_by_date)
        # 过热解除预计时间(供报告提示, 不改任何过滤逻辑)
        _cf_relief = overheat_relief_estimate(cyb_closes, master_dates,
                                             OVERHEAT_LOOKBACK, OVERHEAT_THRESH)

        # ── 政策底冷却（588000 份额单日跳增 ≥4% 后 40 个交易日内不买入）──
        _pb_events, _pb_official, _pb_blocked, _pb_remain = policy_bottom_info(master_dates)

        # 个股 hfq (乐视退市特例 qfq)
        stock_open, stock_close = {}, {}
        for code in STOCK_CODES:
            adj = "qfq" if code == "300104" else "hfq"
            recs = load_or_fetch_basket("sz", code, adj)
            if not recs:
                print(f"  [创红方案] 个股 {code} 无数据, 跳过")
                return None
            # 非退市个股: 末尾缺失交易日向前填充(避免盘中少一天导致价格=0破坏净值);
            # 乐视(300104)已退市 → 末日后置0
            o, c = align_to_master_basket(recs, master_dates, zero_after_last=(code == "300104"))
            stock_open[code] = o
            stock_close[code] = c

        # ── 回测/报告起点: 从 BACKTEST_START_DATE 起(用户要求2017年起, 抛开乐视早期异常) ──
        _si = 0
        for _k, _d in enumerate(master_dates):
            if _d >= BACKTEST_START_DATE:
                _si = _k
                break
        if _si > 0:
            master_dates = master_dates[_si:]
            cyb_closes = cyb_closes[_si:]
            div_closes = div_closes[_si:]
            stock_open = {_c: _a[_si:] for _c, _a in stock_open.items()}
            stock_close = {_c: _a[_si:] for _c, _a in stock_close.items()}

        nav, positions = simulate_enhanced(master_dates, sig_by_date,
                                           stock_open, stock_close, None, None, False,
                                           top3_override=top3_override,
                                           index_closes=cyb_closes,
                                           entry_block=_pb_blocked)

        dates_dt = [dt.strptime(d, "%Y-%m-%d") for d in master_dates]
        combined_annual = compute_annual_returns(dates_dt, nav)

        # 逐年持仓: 成长期篮子集合 + 成长/空仓天数
        year_growth = defaultdict(int)
        year_empty = defaultdict(int)
        year_buckets = defaultdict(set)
        for i, d in enumerate(master_dates):
            if positions[i] is None:
                continue
            yr = int(d[:4])
            if positions[i] == 1:
                year_growth[yr] += 1
                year_buckets[yr].add(tuple(_resolve_bucket(d, top3_override)))
            else:
                year_empty[yr] += 1

        def full_names(codes):
            return "/".join(STOCK_NAMES.get(c, c) for c in codes)

        combined_holdings = {}
        for yr, _ret in combined_annual:
            buckets = year_buckets.get(yr, set())
            gi = year_growth.get(yr, 0)
            ei = year_empty.get(yr, 0)
            # 多年份有多期篮子: 年度表只列代表篮子, 完整明细见"调仓历史"表
            if not buckets:
                combined_holdings[yr] = "空仓"
            elif len(buckets) == 1:
                btxt = full_names(list(buckets)[0])
                combined_holdings[yr] = f"{btxt}（含空仓）" if ei else btxt
            else:
                combined_holdings[yr] = f"{len(buckets)}期调仓·见历史表" + ("（含空仓）" if ei else "")

        # 指标
        mdd = 0.0
        peak = nav[0]
        for v in nav:
            if v > peak:
                peak = v
            dd = v / peak - 1
            if dd < mdd:
                mdd = dd
        start_dt = dates_dt[0]
        end_dt = dates_dt[-1]
        years = (end_dt - start_dt).days / 365.25
        total = nav[-1] / nav[0] - 1
        ann = (nav[-1] / nav[0]) ** (1 / years) - 1 if nav[0] > 0 else 0

        result = {
            "nav": nav, "dates": master_dates, "positions": positions,
            "combined_annual": combined_annual, "combined_holdings": combined_holdings,
            "growth_entry_profit": growth_entry_profit_map(master_dates, positions, nav),
            "final_nav": nav[-1], "start_date": master_dates[0], "end_date": master_dates[-1],
            "max_dd": mdd, "total_ret": total, "ann_ret": ann,
            "policy_bottom": {
                "enabled": POLICY_BOTTOM_ENABLED,
                "thresh": POLICY_SHARE_JUMP,
                "cooldown": POLICY_COOLDOWN,
                "events": sorted(_pb_events),
                "official_events": sorted(_pb_official),
                "current_blocked": bool(master_dates and master_dates[-1] in _pb_blocked),
                "remaining": _pb_remain,
                "last_event": sorted(_pb_events)[-1] if _pb_events else None,
                "last_event_chg": _pb_events.get(sorted(_pb_events)[-1]) if _pb_events else None,
            },
            "overheat_filter": {
                "enabled": OVERHEAT_FILTER_ENABLED,
                "thresh": OVERHEAT_THRESH,
                "lookback": OVERHEAT_LOOKBACK,
                "skipped": _cf_skip,
                "blocked_at_end": _cf_block,
                "latest_signal_skipped": _cf_latest,
                "relief": _cf_relief,
            },
        }
        # 仓位控制(每期报告前置)
        result["period_positions"] = _annotate_period_positions(result, cyb_closes, master_dates)
        result["current_position"] = _current_position_info(result, cyb_closes, master_dates)
        return result
    except Exception as e:
        print(f"  [创红方案] 计算异常: {e}")
        return None


# ─── 资讯联动: 国证创业板50 实时 TOP3 + 下次调仓 ───────────

def fetch_cyb50_top3() -> list | None:
    """联网抓国证创业板50 前3权重股(含权重%)。失败返回 None。纯标准库解析 xlsx。"""
    import io as _io, re as _re, html as _html, zipfile as _zip, urllib.request as _urllib
    try:
        req = _urllib.Request(
            CNINDEX_TOP3_URL,
            headers={"User-Agent": "Mozilla/5.0",
                     "Referer": "https://www.cnindex.com.cn/"})
        data = _urllib.urlopen(req, timeout=30).read()
        z = _zip.ZipFile(_io.BytesIO(data))
        sheet = z.read("xl/worksheets/sheet1.xml").decode("utf-8", "ignore")
        rows = _re.findall(r"<row[^>]*>(.*?)</row>", sheet, _re.S)

        def cval(c):
            m = _re.search(r"<t[^>]*>(.*?)</t>", c, _re.S)
            if m:
                return _html.unescape(m.group(1))
            m = _re.search(r"<v>(.*?)</v>", c, _re.S)
            return m.group(1) if m else ""

        recs = []
        for r in rows[1:]:
            cells = _re.findall(r"<c[^>]*>(.*?)</c>", r, _re.S)
            v = [cval(c) for c in cells]
            if len(v) >= 6 and v[1]:
                try:
                    recs.append({"date": v[0], "code": v[1].zfill(6),
                                 "name": v[2], "weight": float(v[5])})
                except ValueError:
                    continue
        if not recs:
            return None
        # 取「最新快照日」的前3权重股 —— 防御: 国证若返回多日历史样本,
        # 绝不能跨全历史取最高权重股(会得到历史最高权重成分, 而非当前TOP3)。
        latest_date = max(r["date"] for r in recs)
        latest = [r for r in recs if r["date"] == latest_date]
        return sorted(latest, key=lambda x: x["weight"], reverse=True)[:3]
    except Exception as e:
        print(f"  [资讯联动] 国证官网抓取失败: {e}")
        return None


def _second_friday(year: int, month: int) -> date:
    """某年某月第二个星期五"""
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7 + 7)


def _next_trading_day(d: datetime.date, holidays=None) -> datetime.date:
    """d 之后第一个交易日 (跳过周末/节假日)"""
    holidays = holidays or set()
    nd = d + timedelta(days=1)
    while nd.weekday() >= 5 or nd in holidays:
        nd += timedelta(days=1)
    return nd


def compute_next_rebalance(today=None):
    """返回 (下次生效日 date, 距今天数 int)"""
    if today is None:
        today = today_cn()
    cands = []
    for y in (today.year, today.year + 1):
        for m in (6, 12):
            eff = _next_trading_day(_second_friday(y, m))
            if eff > today:
                cands.append(eff)
    eff = min(cands)
    return eff, (eff - today).days


def get_current_basket_info() -> dict:
    """当前篮子 TOP3 + 下次调仓 + 关键日期; 联网抓取并与硬编码名单交叉核对。"""
    today = today_cn()
    tstr = today.strftime("%Y-%m-%d")
    live = fetch_cyb50_top3()
    try:
        auto_extend_schedule([x["code"] for x in live] if live else [])
    except Exception as _e:
        print(f"  [名单] 自动补录异常: {_e}")
    hard = get_bucket_codes(tstr)
    live_codes = [x["code"] for x in live] if live else []
    live_date = live[0]["date"] if live else ""
    match = (set(live_codes) == set(hard)) if live else False

    if live:
        top3 = live
        source = f"国证官网 {live[0]['date']}"
        note = "（与名单一致）" if match else "（⚠联网与名单不符，以官方为准）"
    else:
        top3 = [{"code": c, "name": STOCK_NAMES.get(c, c), "weight": None} for c in hard]
        source = "硬编码兜底（未联网）"
        note = ""
    eff, days_left = compute_next_rebalance(today)
    # 当前期: 执行日(公告日后首交易日) 与 官方生效日 并存披露
    exec_keys = sorted(SCHEDULE.keys())
    cur_exec = max((k for k in exec_keys if k <= tstr), default=exec_keys[0])
    cur_eff = EFFECTIVE_BY_EXEC.get(cur_exec, cur_exec)
    # 下次执行日 = 下次生效日 - 公告窗口 + 执行延迟(发布日+1)
    next_exec = _shift_trading(eff.isoformat(), -ANNOUNCE_GAP + EXEC_DELAY)
    days_left_exec = (date.fromisoformat(next_exec) - today).days
    key_dates = [
        f"本期生效 {cur_eff}（执行日 {cur_exec}）",
        f"下次生效 {eff.isoformat()} → 执行日 {next_exec}（剩 {days_left_exec} 天）",
    ]
    if today.month in (5, 11) and today.day >= 20:
        key_dates.append("关注国证调样公告（通常生效前约2周发布）")
    # 新纳入个股提醒: 当前期 TOP3 相对上一期新增的个股 (报告高亮/预警用)
    _exec_keys = sorted(SCHEDULE.keys())
    _ci = _exec_keys.index(cur_exec) if cur_exec in _exec_keys else len(_exec_keys) - 1
    _prev_codes = SCHEDULE[_exec_keys[_ci - 1]] if _ci > 0 else []
    # 以「实时(国证)或硬编码」当前期为准计算新增 (国证变更时高亮更准确)
    _base = live_codes if live else hard
    new_entries = [c for c in _base if c not in _prev_codes]
    return {
        "top3": top3, "source": source, "note": note,
        "live_codes": live_codes, "live_date": live_date, "match": match,
        "schedule_codes": hard, "cur_exec": cur_exec,
        "next_rebalance": next_exec, "days_left": days_left_exec,
        "next_effective": eff.isoformat(), "days_left_effective": days_left,
        "key_dates": key_dates, "new_entries": new_entries,
    }


# ─── 数据准确性校验层 (每次运行必跑, 确保 TOP3 与各价格最新且一致) ──

def _last_trading_day(as_of=None) -> "date":
    """as_of(默认今天) 当日或之前最近的交易日(跳过周末)。"""
    d = as_of or today_cn()
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _cache_latest_date(cf) -> str:
    """读取缓存 json 的最新日期; 失败返回 ''。"""
    try:
        if cf.exists():
            d = json.loads(cf.read_text(encoding="utf-8"))
            recs = d.get("records") if isinstance(d, dict) else None
            if recs:
                return max((r.get("date", "") for r in recs if r.get("date")), default="")
    except Exception:
        pass
    return ""


def _days_old(ld: str, today: "date") -> int:
    if not ld:
        return 999
    try:
        return (today - date.fromisoformat(ld)).days
    except Exception:
        return 999


def verify_data_freshness(basket_info: dict | None = None) -> dict:
    """数据准确性校验层: 每次运行实测 TOP3(国证实时) / 指数价 / 个股价 新鲜度与一致性。

    返回结构化结果供报告头/飞书展示, overall ∈ {OK, WARN, CRITICAL}:
      - TOP3: 国证实时抓取 ↔ 硬编码 SCHEDULE 交叉核对。
          · VERIFIED        国证与名单一致
          · UNVERIFIED      国证抓取失败(无法联网验证, 名单为硬编码兜底)
          · MISMATCH_CRITICAL 国证已变更但名单未同步 → 影响收益
      - 指数/个股价: 比对缓存最新日与「最近交易日」, 滞后→STALE。
    CRITICAL 且属当前期时, 主流程改用国证实时 TOP3 计算当前开放期(绝不静默用旧名单)。
    """
    today = today_cn()
    expected = _last_trading_day(today)
    expected_str = expected.strftime("%Y-%m-%d")
    msgs = []

    # ── 1. TOP3 (国证官网实时) ──
    live = basket_info.get("live_codes") if basket_info else None
    live_date = basket_info.get("live_date", "") if basket_info else ""
    hard = basket_info.get("schedule_codes") if basket_info else get_bucket_codes(today.strftime("%Y-%m-%d"))
    match = basket_info.get("match", False) if basket_info else False
    cur_exec = basket_info.get("cur_exec") if basket_info else max(
        (k for k in SCHEDULE if k <= today.strftime("%Y-%m-%d")), default=min(SCHEDULE))

    if live is None:
        top3_state = "UNVERIFIED"
        top3_detail = "国证官网抓取失败 → TOP3 沿用硬编码名单(未经联网验证)"
        msgs.append("⚠ TOP3 未经联网验证: 国证官网抓取失败, 当前名单为硬编码兜底")
        live_le_cur = False
    elif match:
        top3_state = "VERIFIED"
        top3_detail = f"国证官网 {live_date} 与硬编码名单一致 ✓"
        live_le_cur = True
    else:
        # 国证快照晚于当前执行期 → 属「未来期已公布」(不应误用); 否则属「当前期已变更」
        live_le_cur = (live_date <= cur_exec)
        if live_le_cur:
            top3_state = "MISMATCH_CRITICAL"
            top3_detail = (f"⚠ 国证 {live_date} 已变更为 {live} 但硬编码名单仍为 {hard} "
                           f"→ 当前开放期改按国证实时TOP3计算")
            msgs.append(f"⚠【关键】国证TOP3已更新({live_date})但名单未同步, 已改用实时TOP3算当前期")
        else:
            top3_state = "MISMATCH_CRITICAL"
            top3_detail = (f"⚠ 国证 {live_date} 公布未来期TOP3 {live}, 当前名单 {hard} 未更新 "
                           f"→ 请同步SCHEDULE; 当前收益仍按现名单(避免误用未来期)")
            msgs.append(f"⚠【关键】国证已公布未来期TOP3({live_date}), 请更新SCHEDULE名单")

    # ── 2. 指数价 (创业板指 / 中证红利) ──
    idx_stale = []
    for code in ("399006", "000922"):
        ld = _cache_latest_date(CACHE_DIR / f"{code}.json")
        fresh = (ld >= expected_str) or _days_old(ld, today) <= 4
        if not fresh:
            idx_stale.append(f"{code}({ld})")
            msgs.append(f"⚠ 指数 {code} 价格停留在 {ld}, 期望 ≤ {expected_str}")
    idx_state = "OK" if not idx_stale else "STALE"

    # ── 3. 个股价 (当前 TOP3 个股; 399673 创业板50指数不参与收益计算, 不查) ──
    check_codes = list(dict.fromkeys(live or hard))
    basket_stale = []
    for code in check_codes:
        cf = BASKET_CACHE_DIR / f"sz{code}_hfq.json"
        if not cf.exists():
            cf = BASKET_CACHE_DIR / f"sz{code}_qfq.json"
        ld = _cache_latest_date(cf)
        fresh = (ld >= expected_str) or _days_old(ld, today) <= 4
        if not fresh:
            basket_stale.append(f"{code}({ld})")
            msgs.append(f"⚠ 个股 {code} 价格停留在 {ld}, 期望 ≤ {expected_str}")
    basket_state = "OK" if not basket_stale else "STALE"

    # ── 汇总 ──
    if top3_state == "MISMATCH_CRITICAL" or idx_state == "STALE" or basket_state == "STALE":
        overall = "CRITICAL"
    elif top3_state == "UNVERIFIED":
        overall = "WARN"
    else:
        overall = "OK"

    return {
        "overall": overall,
        "top3": {"state": top3_state, "detail": top3_detail,
                 "live_codes": live or [], "live_date": live_date,
                 "schedule_codes": hard, "match": match,
                 "cur_exec": cur_exec, "live_le_cur_period": live_le_cur},
        "index": {"state": idx_state, "expected": expected_str, "stale": idx_stale},
        "basket": {"state": basket_state, "expected": expected_str, "stale": basket_stale,
                   "checked": check_codes},
        "expected_trading_day": expected_str,
        "today": today.strftime("%Y-%m-%d"),
        "messages": msgs,
    }


# ─── 合成图: 所有图表纵向拼接为一张大图 ─────────────────

def _compute_holding_periods(combined: dict, top3_override=None) -> list[dict]:
    """从创红方案 NAV/仓位 提取每个成长期持仓周期。

    返回每行: {buy, sell, top3, ret, days, status}
      - buy:  成长期首日出 (信号次日开盘买入)
      - sell: 下一交易日(红利期首日, 开盘卖出); 若仍持有则为 None
      - top3: 该期创业板50 TOP3 代码 (get_bucket_codes)
      - ret:  该周期策略 NAV 区间收益
      - days: 持有交易日数
      - status: 持有中 / 已清仓
    红利期(positions==0 / None) 跳过 —— 即"空仓等待"阶段。
    """
    dates = combined.get("dates", [])
    positions = combined.get("positions", [])
    nav = combined.get("nav", [])
    if not (dates and positions and nav):
        return []
    if not (len(dates) == len(positions) == len(nav)):
        return []
    periods = []
    n = len(dates)
    i = 0
    while i < n:
        if positions[i] == 1:
            start = i
            j = i
            while j < n and positions[j] == 1:
                j += 1
            end = j - 1
            exit_idx = j if j < n else end   # 有卖出日则取到红利期首日(含开盘卖出那一跳)
            buy = dates[start]
            sell = dates[j] if j < n else None   # 切换日(红利期首日)即卖出执行日
            top3 = _resolve_bucket(buy, top3_override)
            # ret 口径: 含入场日开盘->收盘那一跳(nav[start-1]=入场前一日市值),
            #          并含红利期首日开盘卖出那一跳(nav[exit_idx]); 真实已实现收益。
            prev = nav[start - 1] if start > 0 else nav[start]
            ret = (nav[exit_idx] / prev - 1.0) if prev else 0.0
            days = end - start + 1
            status = "持有中" if sell is None else "已清仓"
            periods.append({"buy": buy, "sell": sell, "top3": top3,
                            "ret": ret, "days": days, "status": status})
            i = j
        else:
            i += 1
    return periods


def plot_trade_returns(holding_periods: list[dict], save_path: str,
                       annual: list | None = None) -> str | None:
    """逐笔交易收益率散点+橘黄连线, 叠加年度收益柱(与逐笔融合, 同%纵轴)

    横轴 = 买入执行日(buy, 即信号次日开盘)
    纵轴 = 该笔区间收益率(%) / 年度收益(%)
    盈利(>=0) = 紫色点, 亏损(<0) = 绿色点
    相邻两点用橘黄线连接, 零轴分隔盈亏区域.
    annual = [(year, ret), ...] 年度收益(涨红跌绿), 与逐笔交易时间对齐叠加.
    返回保存路径; 失败返回 None.
    """
    import matplotlib
    matplotlib.use("Agg")
    _setup_dark_style()
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    from datetime import datetime as _dt, timedelta
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch

    if not holding_periods:
        return None

    # 按买入日排序
    ps = sorted(holding_periods, key=lambda p: p["buy"], reverse=True)
    xs = [_dt.strptime(p["buy"], "%Y-%m-%d") for p in ps]
    ys = [p["ret"] * 100 for p in ps]

    BG = "#0d1117"
    PROFIT_COLOR = "#a855f7"   # 紫色 — 盈利
    LOSS_COLOR = "#3fb950"     # 绿色  — 亏损
    LINE_COLOR = "#ff9500"     # 橘黄 — 连线

    fig, ax = plt.subplots(figsize=(24, 8), dpi=120)
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)

    # 零轴
    ax.axhline(0, color="#8b949e", linewidth=1.5, zorder=1)

    # 年度收益柱 (与逐笔交易融合: 同%纵轴, 时间对齐; 涨红跌绿)
    if annual:
        _bar_x = [_dt(y, 7, 1) for y, _ in annual]
        _bar_h = [r * 100 for _, r in annual]
        _bar_c = ["#ff6b6b" if h >= 0 else "#2ea043" for h in _bar_h]
        ax.bar(_bar_x, _bar_h, width=timedelta(days=300),
               color=_bar_c, alpha=0.30, zorder=1,
               label="年度收益(涨红跌绿)")

    # 橘黄连线 (相邻点按时间顺序连接)
    ax.plot(xs, ys, color=LINE_COLOR, linewidth=1.6, zorder=2)

    # 散点: 盈利紫 / 亏损绿
    for x, y in zip(xs, ys):
        c = PROFIT_COLOR if y >= 0 else LOSS_COLOR
        ax.scatter([x], [y], s=42, color=c, edgecolors="none", zorder=3)

    n_win = sum(1 for y in ys if y >= 0)
    n_loss = len(ys) - n_win

    ax.set_title("逐笔交易收益率（创红方案 · 已平仓交易）",
                 color="#e6edf3", fontsize=18, fontweight="bold", pad=14)
    ax.set_xlabel("买入执行日", color="#8b949e", fontsize=13)
    ax.set_ylabel("该笔区间收益率 (%)", color="#8b949e", fontsize=13)
    ax.tick_params(colors="#8b949e", labelsize=11)
    for spine in ax.spines.values():
        spine.set_color("#30363d")
    ax.grid(axis="y", color="#21262d", linewidth=0.8, zorder=0)
    ax.xaxis.set_major_locator(mdates.YearLocator(1))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    ax.tick_params(axis="x", colors="#8b949e", labelsize=11, rotation=0)

    legend_handles = [
        Line2D([0], [0], color=LINE_COLOR, lw=2, label="相邻交易连线 (橘黄)"),
        Line2D([0], [0], marker="o", color="w", markerfacecolor=PROFIT_COLOR,
               markersize=10, label=f"盈利 {n_win} 笔 (紫色)"),
        Line2D([0], [0], marker="o", color="w", markerfacecolor=LOSS_COLOR,
               markersize=10, label=f"亏损 {n_loss} 笔 (绿色)"),
        Patch(facecolor="#ff6b6b", alpha=0.30, label="年度收益柱(涨红跌绿)"),
    ]
    ax.legend(handles=legend_handles, loc="upper left", frameon=False,
              fontsize=11, labelcolor="#e6edf3")

    plt.tight_layout()
    plt.savefig(save_path, facecolor=BG)
    plt.close(fig)
    return save_path


def compose_all_charts(chart_files: list[tuple[str, str]], save_path: str,
                       results: list[dict] | None = None,
                       annual_returns: dict | None = None,
                       combined: dict | None = None,
                       basket_info: dict | None = None,
                       freshness: dict | None = None):
    """将多张图表纵向拼接为一张大图，每张图前加详细数据说明，顶部加摘要

    针对手机端阅读优化：使用大字号、每张图前提供数据驱动的多行描述
    创红方案(创业板50 TOP3 篮子 × 红利信号)作头条: 顶部持仓指令 + 篮子信息块,
    底部年度表扩为 5 列(追加 创红方案收益 / 创红方案持仓)。
    """
    from PIL import Image, ImageDraw, ImageFont

    BORDER = 50          # 边距（加大）
    HEADER_HEIGHT = 470   # 顶部摘要区（含过热解除提示 / 持仓指令 / TOP3日期）
    BG_COLOR = (13, 17, 23)         # #0d1117
    CAPTION_COLOR = (230, 237, 243)  # #e6edf3
    SEP_COLOR = (48, 54, 61)         # #30363d
    SUBTLE_COLOR = (139, 148, 158)   # #8b949e
    RED_COLOR = (255, 107, 107)      # 红利/红色信号
    BLUE_COLOR = (88, 166, 255)       # 成长/蓝色信号
    GOLD_COLOR = (255, 200, 50)      # 持仓指令高亮色
    GREEN_COLOR = (63, 185, 80)      # 下跌/绿色 (中国惯例: 跌=绿)

    # ── 加载字体（跨平台：自动发现）──
    import glob as _glob

    # 动态发现 Noto CJK 字体 (Linux GitHub Actions)
    def _discover_fonts():
        paths = []
        # Linux: 递归搜索 Noto CJK 字体
        for base in ["/usr/share/fonts", "/usr/local/share/fonts"]:
            if os.path.exists(base):
                paths.extend(_glob.glob(os.path.join(base, "**", "NotoSans*CJK*.ttc"), recursive=True))
                paths.extend(_glob.glob(os.path.join(base, "**", "NotoSans*CJK*.ttf"), recursive=True))
                # 也搜索文泉驿
                paths.extend(_glob.glob(os.path.join(base, "**", "wqy*.ttc"), recursive=True))
                paths.extend(_glob.glob(os.path.join(base, "**", "wqy*.ttf"), recursive=True))
        # Windows 字体
        win_fonts = [
            "C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/msyhbd.ttc",
            "C:/Windows/Fonts/simhei.ttf", "C:/Windows/Fonts/simsun.ttc",
        ]
        for fp in win_fonts:
            if os.path.exists(fp):
                paths.append(fp)
        return paths

    font_paths = _discover_fonts()
    if font_paths:
        print(f"  [PIL合成] 找到 {len(font_paths)} 个候选字体, 首选: {font_paths[0]}", file=sys.stderr)
    else:
        print(f"  [PIL合成] ❌ 未找到任何中文字体文件!", file=sys.stderr)

    def _load_font(size):
        for fp in font_paths:
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                continue
        # 最后回退
        print(f"  [PIL合成] ⚠️ 字体回退: load_default() (中文将为方框!)", file=sys.stderr)
        try:
            return ImageFont.truetype("C:/Windows/Fonts/arial.ttf", size)
        except Exception:
            return ImageFont.load_default()

    def wrap_text(text, font, max_w):
        # 按像素宽度换行: CJK逐字断, 拉丁按词断。返回行列表。
        lines = []
        for raw in text.splitlines():
            if not raw:
                lines.append("")
                continue
            cur = ""
            for ch in raw:
                trial = cur + ch
                try:
                    w = font.getlength(trial)
                except Exception:
                    w = font.getsize(trial)[0]
                if w <= max_w or not cur:
                    cur = trial
                else:
                    lines.append(cur)
                    cur = ch
            lines.append(cur)
        return lines

    def draw_wrapped(draw, xy, text, font, fill, max_w, lh=44):
        # 换行绘制, 返回结束 y。
        x, y = xy
        for line in wrap_text(text, font, max_w):
            draw.text((x, y), line, fill=fill, font=font)
            y += lh
        return y

    # 字体全部放大 ~1.5倍
    font_title = _load_font(72)       # 大标题
    font_hold = _load_font(90)        # 持仓指令（最大最醒目）
    font_sub = _load_font(48)         # 副标题/数据行
    font_section = _load_font(60)     # 章节标题
    font_body = _load_font(46)        # 图表说明正文
    font_small = _load_font(40)       # 图表说明小字

    # ── 读取所有图片 ──
    images = []
    max_w = 0
    for _title, path in chart_files:
        try:
            img = Image.open(path)
            images.append(img)
            max_w = max(max_w, img.width)
        except Exception as e:
            print(f"  无法读取 {path}: {e}")

    if not images or not results:
        print("  没有可拼接的图片或结果数据")
        return

    uniform_w = max_w + BORDER * 2

    # ── 为每张图生成数据驱动说明 ──
    def _gen_caption(idx_pair: str, chart_type: str, r: dict) -> list[str]:
        """图表说明标题（信号详情已并入趋势图信息框，此处不再重复）"""
        if chart_type == "short":
            return [f"【{idx_pair}】短期趋势（近2月）"]
        elif chart_type == "long":
            return [f"【{idx_pair}】长期趋势（近3年）"]
        return [f"【{idx_pair}】"]

    def _calc_caption_height(lines: list[str]) -> int:
        """根据行数估算说明区域高度"""
        line_h = 68  # font_body 行高（放大后）
        return 36 + len(lines) * line_h + 30  # 上下 padding

    def _draw_annual_table(draw, x: int, y: int, width: int,
                           annual_returns: dict, data_date: str):
        """在画布底部绘制逐年涨幅表 (5 列)。

        列: 年份 | 创业板轮动 | 创业板只成长 | 创红方案收益 | 创红方案持仓
          - 轮动 = 本策略(红利视为风险指标, 跌破下轨切红利)
          - 只成长 = 成长期持有成长、红利期空仓(=1.0), 即策略的"成长贡献"分量
          - 创红方案 = 创业板50 TOP3 篮子 × 红利信号 (成长→持TOP3, 红利→空仓), 2014-06 起
        涨(>=0)=红, 跌(<0)=绿(中国惯例)。缺失年份显示 —。最新年份标 * 表示年内至今。
        """
        # ── 标题 ──
        draw.text((x, y), "逐年涨幅：轮动对比 + 创红方案", fill=CAPTION_COLOR, font=font_section)
        sub = (f"按自然年 · 涨红跌绿 · 末行*为年内至今(截至 {data_date}) · "
               f"空仓=红利期主动持币(收益=0, 非缺数据)")
        _sub_lines = wrap_text(sub, font_small, width - 8)
        _sy = y + 64
        for _sl in _sub_lines:
            draw.text((x, _sy), _sl, fill=SUBTLE_COLOR, font=font_small)
            _sy += 52

        # ── 列布局 (5 列) ──
        w_year = width * 0.11
        w_a = width * 0.21       # 2 个对比列等宽
        w_comb = width * 0.13    # 创红方案收益列
        w_hold = width - (w_year + 2 * w_a + w_comb)  # 创红方案持仓列 (占满余数)
        x_year_end = x + w_year
        x_a1 = x_year_end
        x_a2 = x_a1 + w_a
        x_comb = x_a2 + w_a
        x_hold = x_comb + w_comb

        HEADER_ROW_H = 84
        ROW_H = 76
        ty = y + 64 + len(_sub_lines) * 52 + 12  # 表头起始 y (含换行副标题)

        cyb_map = {yy: rr for yy, rr in annual_returns.get("cyb", [])}
        cyb_go_map = {yy: rr for yy, rr in annual_returns.get("cyb_go", [])}
        comb_map = {yy: rr for yy, rr in annual_returns.get("combined", [])}
        comb_hold = annual_returns.get("combined_hold", {})
        all_years = sorted(set(cyb_map) | set(cyb_go_map) | set(comb_map), reverse=True)
        if not all_years:
            return
        max_year = max(all_years)

        # ── 表头 (附连乘终值, 便于直接验算: 各年(1+ret)连乘=该终值) ──
        def _term(mp):
            p = 1.0
            for yy in sorted(mp):
                p *= (1 + mp[yy])
            return p
        cyb_term = _term(cyb_map)
        cyb_go_term = _term(cyb_go_map)
        comb_term = _term(comb_map)
        draw.rectangle([(x, ty), (x + width, ty + HEADER_ROW_H)], fill=(22, 27, 34))
        draw.line([(x, ty + HEADER_ROW_H), (x + width, ty + HEADER_ROW_H)],
                  fill=SEP_COLOR, width=2)
        draw.text((x + 20, ty + 24), "年份", fill=CAPTION_COLOR, font=font_small)
        draw.text((x_a1 + 18, ty + 24), f"创业板轮动 {cyb_term:.2f}x", fill=RED_COLOR, font=font_small)
        draw.text((x_a2 + 18, ty + 24), f"创业板只成长 {cyb_go_term:.2f}x", fill=BLUE_COLOR, font=font_small)
        draw.text((x_comb + 16, ty + 24), f"创红方案 {comb_term:.2f}x", fill=GOLD_COLOR, font=font_small)
        draw.text((x_hold + 16, ty + 24), "创红方案持仓", fill=GOLD_COLOR, font=font_small)

        # ── 数据行 ──
        ry = ty + HEADER_ROW_H
        for i, yr in enumerate(all_years):
            row_bg = (17, 21, 28) if i % 2 == 0 else (22, 27, 34)
            draw.rectangle([(x, ry), (x + width, ry + ROW_H)], fill=row_bg)
            yr_label = str(yr) + ("*" if yr == max_year else "")
            draw.text((x + 20, ry + 24), yr_label, fill=CAPTION_COLOR, font=font_small)

            for xc, mp in [(x_a1, cyb_map), (x_a2, cyb_go_map)]:
                if yr in mp:
                    ret = mp[yr]
                    col = RED_COLOR if ret >= 0 else GREEN_COLOR
                    draw.text((xc + 18, ry + 24), f"{ret * 100:+.1f}%", fill=col, font=font_small)
                else:
                    draw.text((xc + 18, ry + 24), "—", fill=SUBTLE_COLOR, font=font_small)
            # 创红方案收益
            if yr in comb_map:
                ret = comb_map[yr]
                col = RED_COLOR if ret >= 0 else GREEN_COLOR
                draw.text((x_comb + 16, ry + 24), f"{ret * 100:+.1f}%", fill=col, font=font_small)
            else:
                draw.text((x_comb + 16, ry + 24), "—", fill=SUBTLE_COLOR, font=font_small)
            # 创红方案持仓 (列宽不足时自动缩字号, 避免文字截断)
            if yr in comb_hold:
                _htxt = comb_hold[yr]
                _hf = font_small
                _avail = w_hold - 32
                try:
                    if draw.textlength(_htxt, font=font_small) > _avail:
                        _hf = _load_font(30)
                except Exception:
                    pass
                draw.text((x_hold + 16, ry + 24), _htxt, fill=CAPTION_COLOR, font=_hf)
            else:
                draw.text((x_hold + 16, ry + 24), "—", fill=SUBTLE_COLOR, font=font_small)
            ry += ROW_H

        # ── 竖网格线 ──
        for xg in [x, x_year_end, x_a1, x_a2, x_comb, x_hold, x + width]:
            draw.line([(xg, ty), (xg, ry)], fill=SEP_COLOR, width=1)

    def _draw_holding_periods(draw, x: int, y: int, width: int, periods: list[dict],
                              cyb_prices: dict | None = None):
        """创红方案 持仓周期表: 每个成长期持仓周期一行。

        列: 买入日期 | 卖出日期 | 持有TOP3 | 区间收益 | 创业板指涨幅 | 持有天数
        红利期=空仓等待(持币, 收益=0); 成长期=满仓持有当期TOP3等权。
        """
        # 构建创业板指 date→close 映射(用于计算该时段指数涨跌幅对比)
        if cyb_prices is None:
            try:
                import json as _json
                _cp = CACHE_DIR / "399006.json"
                if _cp.exists():
                    _recs = _json.load(open(_cp))["records"]
                    cyb_prices = {r["date"]: r["close"] for r in _recs}
            except Exception:
                cyb_prices = {}

        draw.text((x, y), "创红方案 持仓周期表（每次买入 → 卖出）",
                  fill=CAPTION_COLOR, font=font_section)
        sub = ("红利期=空仓等待(持币, 收益=0); 成长期=满仓持有当期TOP3等权。"
               "买入/卖出日期均为信号次日开盘执行。"
               "★金色 = 本期新纳入TOP3（相较上一持有期）。")
        _sy = y + 64
        for _sl in wrap_text(sub, font_small, width - 8):
            draw.text((x, _sy), _sl, fill=SUBTLE_COLOR, font=font_small)
            _sy += 44

        # ── 8 列布局（含 建仓前涨幅 / 仓位 两列仓位控制信息）──
        w_buy = width * 0.12
        w_sell = width * 0.12
        w_top3 = width * 0.24
        w_ret = width * 0.11
        w_cyb = width * 0.11
        w_runup = width * 0.12       # 建仓前涨幅(仓位控制)
        w_pos = width * 0.10         # 仓位(全/半)
        w_days = width - (w_buy + w_sell + w_top3 + w_ret + w_cyb + w_runup + w_pos)
        x_buy = x
        x_sell = x + w_buy
        x_top3 = x_sell + w_sell
        x_ret = x_top3 + w_top3
        x_cyb = x_ret + w_ret
        x_runup = x_cyb + w_cyb
        x_pos = x_runup + w_runup
        x_days = x_pos + w_pos

        HEADER_ROW_H = 84
        ROW_H = 76
        ty = y + 64 + len(wrap_text(sub, font_small, width - 8)) * 44 + 12

        draw.rectangle([(x, ty), (x + width, ty + HEADER_ROW_H)], fill=(22, 27, 34))
        draw.line([(x, ty + HEADER_ROW_H), (x + width, ty + HEADER_ROW_H)],
                  fill=SEP_COLOR, width=2)
        _hx = ty + 24
        draw.text((x_buy + 16, _hx), "买入日期", fill=CAPTION_COLOR, font=font_small)
        draw.text((x_sell + 16, _hx), "卖出日期", fill=CAPTION_COLOR, font=font_small)
        draw.text((x_top3 + 16, _hx), "持有TOP3（等权）", fill=CAPTION_COLOR, font=font_small)
        draw.text((x_ret + 16, _hx), "区间收益", fill=CAPTION_COLOR, font=font_small)
        draw.text((x_cyb + 16, _hx), "创业板指", fill=CAPTION_COLOR, font=font_small)
        draw.text((x_runup + 16, _hx), "建仓前涨幅", fill=GOLD_COLOR, font=font_small)
        draw.text((x_pos + 16, _hx), "仓位", fill=GOLD_COLOR, font=font_small)
        draw.text((x_days + 16, _hx), "持有天数", fill=CAPTION_COLOR, font=font_small)

        ry = ty + HEADER_ROW_H
        _latest_cyb_date = max(cyb_prices.keys()) if cyb_prices else ""

        for i, p in enumerate(periods):
            row_bg = (17, 21, 28) if i % 2 == 0 else (22, 27, 34)
            draw.rectangle([(x, ry), (x + width, ry + ROW_H)], fill=row_bg)
            ry24 = ry + 24
            draw.text((x_buy + 16, ry24), p["buy"], fill=CAPTION_COLOR, font=font_small)
            _selling = p["sell"] if p["sell"] else "持有中"
            draw.text((x_sell + 16, ry24), _selling,
                      fill=BLUE_COLOR if p["sell"] is None else CAPTION_COLOR, font=font_small)
            # 新纳入个股高亮: 本期相对上一持有期篮子新增的个股标金色★
            prev_top3 = periods[i + 1]["top3"] if i + 1 < len(periods) else []
            names = "/".join(STOCK_NAMES.get(c, c) for c in p["top3"])
            _hf = font_small
            _avail = w_top3 - 32
            try:
                if draw.textlength(names, font=font_small) > _avail:
                    _hf = _load_font(30)
            except Exception:
                pass
            # 逐个绘制名称, 新纳入者金色高亮并加★标识
            _cx = x_top3 + 16
            for _ci2, _c in enumerate(p["top3"]):
                _nm = STOCK_NAMES.get(_c, _c)
                _is_new = _c not in prev_top3
                _label = _nm + (" ★" if _is_new else "")
                draw.text((_cx, ry24), _label,
                          fill=GOLD_COLOR if _is_new else CAPTION_COLOR, font=_hf)
                try:
                    _w = draw.textlength(_label, font=_hf)
                except Exception:
                    _w = 60
                _cx += _w
                if _ci2 < len(p["top3"]) - 1:
                    draw.text((_cx, ry24), " /", fill=CAPTION_COLOR, font=_hf)
                    try:
                        _cx += draw.textlength(" /", font=_hf)
                    except Exception:
                        _cx += 18
            ret = p["ret"]
            _rc = RED_COLOR if ret >= 0 else GREEN_COLOR
            draw.text((x_ret + 16, ry24), f"{ret * 100:+.1f}%", fill=_rc, font=font_small)

            # 创业板指该时段涨跌幅(与策略区间收益做对比)
            _bp = cyb_prices.get(p["buy"])
            _sp = cyb_prices.get(p["sell"]) if p["sell"] else cyb_prices.get(_latest_cyb_date)
            if _bp and _sp and _bp > 0:
                _cyb_r = (_sp / _bp - 1.0)
                _crc = RED_COLOR if _cyb_r >= 0 else GREEN_COLOR
                draw.text((x_cyb + 16, ry24), f"{_cyb_r * 100:+.1f}%", fill=_crc, font=font_small)
            else:
                draw.text((x_cyb + 16, ry24), "-", fill=SUBTLE_COLOR, font=font_small)

            # 建仓前涨幅 + 仓位(仓位控制·每期报告)
            _ru = p.get("runup")
            if _ru is not None:
                _ruc = RED_COLOR if _ru >= HALF_POS_LOW else CAPTION_COLOR
                draw.text((x_runup + 16, ry24), f"{_ru*100:+.1f}%", fill=_ruc, font=font_small)
            else:
                draw.text((x_runup + 16, ry24), "-", fill=SUBTLE_COLOR, font=font_small)
            _pl = p.get("pos_label", "全仓")
            _pc = GOLD_COLOR if _pl == "半仓" else BLUE_COLOR
            draw.text((x_pos + 16, ry24), _pl, fill=_pc, font=font_small)

            draw.text((x_days + 16, ry24), f"{p['days']}天", fill=CAPTION_COLOR, font=font_small)
            ry += ROW_H

        for xg in [x, x_buy + w_buy, x_sell + w_sell, x_top3 + w_top3,
                   x_ret + w_ret, x_cyb + w_cyb, x_runup + w_runup, x_pos + w_pos, x + width]:
            draw.line([(xg, ty), (xg, ry)], fill=SEP_COLOR, width=1)

    # ── 计算总高度 ──
    total_h = HEADER_HEIGHT
    for i, (img, (title_key, _path)) in enumerate(zip(images, chart_files)):
        # 仅创业板策略, results 只含 growth_cyb (r_idx 恒为 0)
        r_idx = 0
        r = results[r_idx] if r_idx < len(results) else None

        if r and "error" not in r:
            idx_pair = r.get("index_pair", "").split(" vs ")[0]
            if "短期" in title_key:
                caption_lines = _gen_caption(idx_pair, "short", r)
            elif "长期" in title_key:
                caption_lines = _gen_caption(idx_pair, "long", r)
            else:
                caption_lines = [title_key]
        else:
            caption_lines = [title_key]

        caption_h = _calc_caption_height(caption_lines)
        total_h += caption_h + img.height + BORDER // 2
    total_h += BORDER

    # ── 年度涨幅表预留高度 ──
    annual_height = 0
    if annual_returns:
        _cyb_y = [y for y, _ in annual_returns.get("cyb", [])]
        _comb_y = [y for y, _ in annual_returns.get("combined", [])]
        _ally = _cyb_y + _comb_y
        if _ally:
            _row_count = max(_ally) - min(_ally) + 1
            # 动态计算副标题行数(原为写死的"最多3行", 副标题换行超3行会顶掉表格/重叠)
            _sub_text = (f"按自然年 · 涨红跌绿 · 末行*为年内至今(截至 YYYY-MM-DD) · "
                         f"空仓=红利期主动持币(收益=0, 非缺数据)")
            _sub_n = len(wrap_text(_sub_text, font_small, uniform_w - 2 * BORDER - 8))
            annual_height = 64 + _sub_n * 52 + 12 + 84 + _row_count * 76 + 30
            total_h += BORDER + annual_height

    # ── 持仓周期表预留高度 ──
    history_height = 0
    holding_periods = []
    if combined:
        holding_periods = combined.get("period_positions") or _compute_holding_periods(combined)
        # 最新买入周期排最前, 方便查看当前持仓与最新收益(与年度表一致: 最新在上)
        holding_periods.sort(key=lambda p: p["buy"], reverse=True)
        _n = len(holding_periods)
        _w = uniform_w - 2 * BORDER
        _sub_text = ("红利期=空仓等待(持币, 收益=0); 成长期=满仓持有当期TOP3等权。"
                     "买入/卖出日期均为信号次日开盘执行。")
        _sub_n = len(wrap_text(_sub_text, font_small, _w - 8))
        history_height = 64 + _sub_n * 44 + 12 + 84 + _n * 76 + 30
        total_h += BORDER + history_height


    # ── 创建画布 ──
    canvas = Image.new("RGB", (uniform_w, total_h), BG_COLOR)
    draw = ImageDraw.Draw(canvas)

    # ════════════════════════════════════════════
    # 顶部持仓指令区
    # ════════════════════════════════════════════
    draw.rectangle([(0, 0), (uniform_w, HEADER_HEIGHT)], fill=(22, 27, 34))
    draw.line([(0, HEADER_HEIGHT - 2), (uniform_w, HEADER_HEIGHT - 2)],
              fill=SEP_COLOR, width=3)

    fetch_time = results[0].get("fetch_time", "") if results else now_cn().strftime("%Y-%m-%d %H:%M")
    data_date = results[0].get("latest_date", "") if results else ""
    if not data_date:
        data_date = fetch_time[:10] if fetch_time else now_cn().strftime("%Y-%m-%d")

    # ── 第一行：方案名 + 数据日期 ──
    draw.text((BORDER, 25), f"创红方案 · 数据日期 {data_date}", fill=CAPTION_COLOR, font=font_title)

    # ── 第二行：持仓指令（大字，含大涨过热过滤）──
    _cf = combined.get("overheat_filter") if combined else None
    y = 150
    cyb_signal = next((r.get("current_signal") for r in results if "error" not in r), None)
    # 头条以创红方案最新持仓位为准(已含大涨过热过滤), 保证与方案表一致
    if combined is not None:
        _pos = combined.get("positions")
        if _pos:
            _p = _pos[-1]
            if _p == 1:
                cyb_signal = "成长"
            elif _p == 0:
                cyb_signal = "红利"
    _cf_skip_now = bool(_cf and _cf.get("latest_signal_skipped"))
    _cf_blocked = bool(_cf and _cf.get("blocked_at_end"))
    if _cf_skip_now:
        hold_text = "成长买入·大涨过热过滤→空仓"
        hold_color = GOLD_COLOR
        hold_bg = (60, 50, 10)
    elif cyb_signal == "红利":
        hold_text = "空仓观望（大涨过热窗口）" if _cf_blocked else "空仓观望"
        hold_color = RED_COLOR
        hold_bg = (60, 20, 20)
    elif cyb_signal == "成长":
        names = "、".join(t["name"] for t in basket_info["top3"]) if basket_info else "创业板50 TOP3"
        _cp = combined.get("current_position") if combined else None
        _pos_suffix = ""
        if _cp and _cp.get("in_growth"):
            _w = _cp.get("weight", 1.0) or 1.0
            _lab = _cp.get("pos_label") or ("半仓" if _w < 1.0 else "全仓")
            _zone = _cp.get("zone") or ""
            _pos_suffix = f"（{_lab}·{_zone}）" if _zone else f"（{_lab}）"
        hold_text = f"持有{names}{_pos_suffix}"
        _half = bool(_cp and _cp.get("weight", 1.0) < 1.0)
        hold_color = GOLD_COLOR if _half else BLUE_COLOR
        hold_bg = (60, 50, 10) if _half else (20, 30, 60)
    else:
        hold_text = "信号不一致，按创业板指信号执行"
        hold_color = GOLD_COLOR
        hold_bg = (60, 50, 10)

    box_h = 120
    draw.rectangle([(BORDER, y), (uniform_w - BORDER, y + box_h)],
                   fill=hold_bg)
    draw.rectangle([(BORDER, y), (uniform_w - BORDER, y + box_h)],
                   outline=hold_color, width=4)
    draw.text((BORDER + 30, y + 20), hold_text, fill=hold_color, font=font_hold)
    y += box_h + 36

    # ── 第三行：本期TOP3发布 + 下次发布 + 剩余时间 ──
    if basket_info:
        _cur = basket_info.get("cur_exec", "")
        _next = basket_info.get("next_rebalance", "")
        _dl = basket_info.get("days_left", 0)
        draw.text((BORDER, y), f"本期TOP3: {_cur}  |  下次: {_next}（剩 {_dl} 天）",
                  fill=GOLD_COLOR, font=font_sub)
    else:
        draw.text((BORDER, y), "（篮子信息获取中…）", fill=SUBTLE_COLOR, font=font_sub)

    # ── 第四行：过热过滤预计解除提示(仅当前处于过热窗口时显示) ──
    if _cf and _cf.get("relief", {}).get("active"):
        _rel = _cf["relief"]
        _ry = 360
        draw.text((BORDER, _ry),
                  f"过热过滤预计解除: 约 {_rel['relief_date']} 前后",
                  fill=GOLD_COLOR, font=font_sub)
        draw.text((BORDER, _ry + 52),
                  f"触发源 {_rel['trigger_low_date']} 低点{_rel['trigger_low']:.0f} · 待滚出120日窗口",
                  fill=SUBTLE_COLOR, font=font_body)

    y_offset = HEADER_HEIGHT

    # ════════════════════════════════════════════
    # 逐个图表 + 说明
    # ════════════════════════════════════════════
    for i, (img, (title_key, _path)) in enumerate(zip(images, chart_files)):
        # 仅创业板策略, results 只含 growth_cyb (r_idx 恒为 0)
        r_idx = 0
        r = results[r_idx] if r_idx < len(results) else None

        if r and "error" not in r:
            idx_pair = r.get("index_pair", "").split(" vs ")[0]
            if "短期" in title_key:
                caption_lines = _gen_caption(idx_pair, "short", r)
            elif "长期" in title_key:
                caption_lines = _gen_caption(idx_pair, "long", r)
            else:
                caption_lines = [title_key]
        else:
            caption_lines = [title_key]

        caption_h = _calc_caption_height(caption_lines)

        # ── 说明区域背景 ──
        draw.rectangle([(0, y_offset), (uniform_w, y_offset + caption_h)],
                       fill=(22, 27, 34))
        draw.line([(0, y_offset + caption_h - 1),
                    (uniform_w, y_offset + caption_h - 1)],
                  fill=SEP_COLOR, width=1)

        # ── 逐行绘制说明文字 ──
        line_y = y_offset + 14
        for j, line in enumerate(caption_lines):
            if j == 0:
                # 第一行 = 章节标题（大号加粗）
                draw.text((BORDER, line_y), line, fill=CAPTION_COLOR, font=font_section)
                line_y += 58
            elif line.startswith("   "):
                # 缩进行 = 正文（小号）
                draw.text((BORDER + 20, line_y), line.strip(), fill=SUBTLE_COLOR,
                          font=font_small)
                line_y += 44
            else:
                # 正文行
                # 判断是否含颜色标记
                use_color = CAPTION_COLOR
                if "红利" in line and "信号" in line:
                    use_color = RED_COLOR
                elif "成长" in line and "信号" in line:
                    use_color = BLUE_COLOR
                draw.text((BORDER, line_y), line, fill=use_color, font=font_body)
                line_y += 52

        y_offset += caption_h

        # ── 放置图表 ──
        x_center = (uniform_w - img.width) // 2
        canvas.paste(img, (x_center, y_offset))
        y_offset += img.height + BORDER // 2

    # ════════════════════════════════════════════
    # 年度涨幅表 (放在最底部)
    # ════════════════════════════════════════════
    if annual_returns and annual_height:
        y_offset += BORDER // 2
        _draw_annual_table(draw, BORDER, y_offset, uniform_w - 2 * BORDER,
                           annual_returns, data_date)
        y_offset += annual_height
    if combined:
        y_offset += BORDER // 2
        _draw_holding_periods(draw, BORDER, y_offset, uniform_w - 2 * BORDER, holding_periods)
        y_offset += history_height

    # ════════════════════════════════════════════

    canvas.save(save_path, "PNG")
    print(f"  合成大图: {save_path} ({uniform_w}x{total_h})")
    return save_path


# ─── 飞书推送 ──────────────────────────────────────────

def push_to_feishu(image_path: str, chat_id: str = None) -> bool:
    """通过飞书 Open API 上传图片并发送到指定群聊

    使用环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET 获取凭证。
    流程: 获取 tenant_access_token → 上传图片 → 发送图片消息
    """
    if chat_id is None:
        chat_id = FEISHU_CHAT_ID

    app_id = FEISHU_APP_ID
    app_secret = FEISHU_APP_SECRET

    if not app_secret:
        print("  [飞书推送] 跳过: 未配置 FEISHU_APP_SECRET")
        return False

    try:
        # 1. 获取 tenant_access_token
        token_url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
        resp = requests.post(token_url, json={
            "app_id": app_id,
            "app_secret": app_secret,
        }, timeout=15)
        resp.raise_for_status()
        token_data = resp.json()
        if token_data.get("code") != 0:
            print(f"  [飞书推送] 获取 token 失败: {token_data}")
            return False
        access_token = token_data["tenant_access_token"]
        print(f"  [飞书推送] 获取 tenant_access_token 成功")

        # 2. 上传图片
        upload_url = "https://open.feishu.cn/open-apis/im/v1/images"
        with open(image_path, "rb") as f:
            resp = requests.post(upload_url, headers={
                "Authorization": f"Bearer {access_token}",
            }, files={
                "image_type": (None, "message"),
                "image": (os.path.basename(image_path), f, "image/png"),
            }, timeout=30)
        resp.raise_for_status()
        upload_data = resp.json()
        if upload_data.get("code") != 0:
            print(f"  [飞书推送] 上传图片失败: {upload_data}")
            return False
        image_key = upload_data["data"]["image_key"]
        print(f"  [飞书推送] 上传图片成功: {image_key}")

        # 3. 发送图片消息
        msg_url = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id"
        content = json.dumps({"image_key": image_key})
        resp = requests.post(msg_url, headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }, json={
            "receive_id": chat_id,
            "msg_type": "image",
            "content": content,
        }, timeout=15)
        resp.raise_for_status()
        msg_data = resp.json()
        if msg_data.get("code") != 0:
            print(f"  [飞书推送] 发送消息失败: {msg_data}")
            return False
        print(f"  [飞书推送] 发送成功! message_id: {msg_data.get('data', {}).get('message_id', '?')}")
        return True

    except Exception as e:
        print(f"  [飞书推送] 异常: {e}")
        return False


def push_text_to_feishu(text: str, chat_id: str = None) -> bool:
    """发送纯文本消息（手机上比图片好读，作为每日报告主通道）。"""
    if chat_id is None:
        chat_id = FEISHU_CHAT_ID
    if not FEISHU_APP_SECRET:
        print("  [飞书推送] 跳过: 未配置 FEISHU_APP_SECRET")
        return False
    try:
        resp = requests.post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET}, timeout=15)
        resp.raise_for_status()
        td = resp.json()
        if td.get("code") != 0:
            print(f"  [飞书文本] 获取 token 失败: {td}")
            return False
        r = requests.post(
            "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
            headers={"Authorization": f"Bearer {td['tenant_access_token']}"},
            json={"receive_id": chat_id, "msg_type": "text",
                  "content": json.dumps({"text": text}, ensure_ascii=False)}, timeout=15)
        r.raise_for_status()
        rd = r.json()
        if rd.get("code") != 0:
            print(f"  [飞书文本] 发送失败: {rd}")
            return False
        print(f"  [飞书文本] 发送成功 message_id: {rd.get('data', {}).get('message_id', '?')}")
        return True
    except Exception as e:
        print(f"  [飞书文本] 异常: {e}")
        return False

def write_chart_json(path, scheme, result, combined, prep, basket_info, days=260):
    """把出图所需数据落成 JSON，供 build_daily_chart.py 离线绘制（不再联网）。"""
    try:
        if not result or "error" in result:
            return
        prep = prep or {}
        dates = prep.get("cyb_div_dates") or []
        gm = prep.get("cyb_map") or {}
        dm = prep.get("div_map") or {}
        if not dates:
            # prep 缺失时直接从指数数据构建
            _gi = get_index_data(INDICES[GROWTH_KEY])
            _di = get_index_data(INDICES["dividend"])
            if not _gi or not _di:
                print("  [图表数据] 指数数据不足，跳过")
                return
            dates, _g, _d = align_data(_gi, _di)
            gm = dict(zip(dates, _g))
            dm = dict(zip(dates, _d))
        if not dates:
            return
        ratio = [gm[d] / dm[d] for d in dates]
        ma = calc_ma(ratio, MA_WINDOW)
        sig = calc_ma_band_signal(ratio, ma, MA_BAND)
        k = len(ratio) - len(sig)
        rows = []
        for j, s in enumerate(sig):
            i = k + j
            rows.append({"date": dates[i], "ratio": round(ratio[i], 6),
                         "ma": round(ma[i], 6), "upper": round(s["upper"], 6),
                         "lower": round(s["lower"], 6), "state": s["state"],
                         "growth": round(gm[dates[i]], 4), "div": round(dm[dates[i]], 4)})
        rows = rows[-days:]

        pos = (combined or {}).get("current_position") or {}
        positions = (combined or {}).get("positions") or []
        hold_days = 0
        for p in reversed(positions):
            if p == 1:
                hold_days += 1
            else:
                break
        annual = dict((combined or {}).get("combined_annual") or [])
        ytd = annual.get(int(rows[-1]["date"][:4])) if rows else None
        nav = (combined or {}).get("nav") or []
        dd_now = None
        if nav:
            peak = max(nav)
            dd_now = nav[-1] / peak - 1

        names = []
        names_live = []
        nxt, ndays, neff = None, None, None
        if basket_info:
            names = [STOCK_NAMES.get(c, c) for c in (basket_info.get("schedule_codes") or [])]
            names_live = [t.get("name") for t in basket_info.get("top3", [])]
            nxt = basket_info.get("next_rebalance")
            ndays = basket_info.get("days_left")
            neff = basket_info.get("next_effective")

        data = {
            "scheme": scheme,
            "date": rows[-1]["date"],
            "growth_name": result.get("index_pair", "成长").split(" vs ")[0],
            "div_name": result.get("index_pair", " vs 红利").split(" vs ")[-1],
            "signal": result.get("current_signal"),
            "ratio": rows[-1]["ratio"], "ma": rows[-1]["ma"],
            "upper": rows[-1]["upper"], "lower": rows[-1]["lower"],
            "growth": rows[-1]["growth"], "dividend": rows[-1]["div"],
            "rows": rows,
            "position": {"in_growth": bool(pos.get("in_growth")),
                         "weight": pos.get("weight"),
                         "entry_date": pos.get("entry_date"),
                         "runup": pos.get("runup"),
                         "hold_days": hold_days},
            "basket": {"names": names, "names_live": names_live,
                       "next": nxt, "days": ndays, "next_effective": neff},
            "stale": (datetime.strptime(rows[-1]["date"], "%Y-%m-%d").date()
                      < now_cn().date() - timedelta(days=2)),
            "trades": [
                {"buy": t.get("buy"), "sell": t.get("sell"), "ret": t.get("ret"),
                 "days": t.get("days"), "status": t.get("status"),
                 "weight": t.get("weight")}
                for t in ((combined or {}).get("period_positions") or [])
            ],
            "nav": [round(v, 5) for v in ((combined or {}).get("nav") or [])],
            "nav_dates": list((combined or {}).get("dates") or []),
            "perf": {"ann": (combined or {}).get("ann_ret"),
                     "mdd": (combined or {}).get("max_dd"),
                     "ytd": ytd, "dd_now": dd_now},
            "policy": (combined or {}).get("policy_bottom") or {},
        }
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        print(f"  [图表数据] 已写入 {p}（{len(rows)} 根K线）")
    except Exception as e:  # noqa: BLE001
        print(f"  [图表数据] 写入失败: {e}")



# ─── 入口 ──────────────────────────────────────────────

def main():
    """运行完整监控"""
    all_results = []
    all_briefs = []
    all_chart_files = []  # [(标题, 路径), ...] 用于合成大图

    # 资讯联动: 当前篮子 TOP3 + 下次调仓 (联网抓取国证官网, 失败兜底)
    try:
        basket_info = get_current_basket_info()
    except Exception as e:
        print(f"  [资讯联动] 异常: {e}")
        basket_info = None

    # 数据准确性校验层: 实测 TOP3(国证实时)/指数价/个股价 新鲜度与一致性
    # 早期跑一次: 仅用 TOP3 部分(国证联网, 不依赖价格缓存)决定开放期是否改用实时名单;
    # 价格新鲜度在「指数/个股缓存本轮刷新后」再跑一次(见下方), 以保证校验准确。
    try:
        fres_early = verify_data_freshness(basket_info)
    except Exception as e:
        print(f"  [数据校验] 异常: {e}")
        fres_early = None
    top3_override = None
    if fres_early and fres_early["top3"]["state"] == "MISMATCH_CRITICAL" \
            and fres_early["top3"].get("live_le_cur_period"):
        # 国证已变更且属当前期 → 当前开放期改用国证实时TOP3(避免用旧名单算收益)
        top3_override = {"from": fres_early["top3"]["cur_exec"],
                         "codes": fres_early["top3"]["live_codes"]}
    if fres_early:
        _fv = fres_early["overall"]
        print(f"\n  [数据校验·TOP3] 总评={_fv}  TOP3={fres_early['top3']['state']}")
        if fres_early["top3"]["state"] == "MISMATCH_CRITICAL":
            print("  [数据校验] ⚠ " + " | ".join(fres_early["messages"]))
        if top3_override:
            print(f"  [数据校验] 当前开放期改用国证实时TOP3: {top3_override['codes']}")

    # 先算创红方案(含每段成长盈利映射), 供趋势图成长标记按盈亏着色
    try:
        combined = compute_combined_strategy(top3_override=top3_override)
    except Exception as e:
        print(f"  [创红方案] 异常: {e}")
        combined = None
    profit_map = combined.get("growth_entry_profit") if combined else None

    date_str = now_cn().strftime("%Y%m%d")

    # 一次性准备回测数据 (供长期趋势图紫色净值线 + 逐笔图年度柱 + 年度表)
    prep = prepare_backtest_data()
    cyb_annual, cyb_go_annual = [], []
    if prep:
        cyb_annual = prep.get("cyb_annual", [])
        cyb_go_annual = prep.get("cyb_go_annual", [])

    for growth_key in ["growth_cyb"]:
        result = analyze(growth_key, growth_profit_map=profit_map, prep=prep)
        report = format_report(result)
        brief = format_brief(result, basket_info)
        print(report)
        all_results.append(result)
        all_briefs.append(brief)
        if "error" not in result:
            save_report(result, report)
        # 收集创业板指的趋势图
        if growth_key == "growth_cyb" and result.get("chart_paths"):
            name_map = {"short": "短期趋势 (近3月)", "long": "长期趋势 (全部历史)"}
            for ctype, cpath in result["chart_paths"]:
                idx_name = result.get("index_pair", "未知").split(" vs ")[0]
                all_chart_files.append((f"{idx_name} — {name_map.get(ctype, ctype)}", cpath))

    # 创红方案(创业板50 TOP3 篮子 × 红利信号) — 净值/逐年收益/逐年持仓
    # (已在 analyze 前计算并供趋势图着色; 此处仅在异常时为 None 时补算)
    if combined is None:
        try:
            combined = compute_combined_strategy(top3_override=top3_override)
        except Exception as e:
            print(f"  [创红方案] 异常: {e}")
            combined = None
    if combined:
        print(f"  [创红方案] 总 {combined['total_ret']*100:+.0f}%  年化 {combined['ann_ret']*100:+.1f}%  "
              f"回撤 {combined['max_dd']*100:+.1f}%  ({combined['start_date']}~{combined['end_date']})")
        _cf = combined.get("overheat_filter")
        if _cf:
            print(f"  [大涨过热过滤] 启用={'是' if _cf['enabled'] else '否'}  涨幅阈值={int(_cf['thresh']*100)}%  "
                  f"历史过滤 {_cf['skipped']} 次买入  当前跳过={'是' if _cf['latest_signal_skipped'] else '否'}")
            _rel = _cf.get("relief", {})
            if _rel.get("active"):
                print(f"  [过热解除预计] 约 {_rel['relief_date']} 前后  "
                      f"(触发源 {_rel['trigger_low_date']} 低点{_rel['trigger_low']:.0f}, "
                      f"待滚出120日窗口, 还需约{_rel['need_trading_days']}交易日)")

    # 逐笔交易收益率图 (第三张图: 散点+橘黄连线+年度收益柱融合)
    if combined:
        try:
            holding_periods = _compute_holding_periods(combined, top3_override=top3_override)
            trade_ret_path = str(CACHE_DIR / f"chart_trade_returns_{date_str}.png")
            # 年度收益(只做成长口径, 与逐笔交易融合)
            trade_annual = []
            if prep:
                from datetime import datetime as _td
                _dd = [_td.strptime(d, "%Y-%m-%d") for d in prep["cyb_div_dates"]]
                trade_annual = compute_annual_returns(_dd, prep["cyb_growth_nav"])
            p = plot_trade_returns(holding_periods, trade_ret_path, annual=trade_annual)
            if p:
                all_chart_files.append(("逐笔交易收益率（创红方案）", p))
                print(f"  [逐笔交易图] 已生成: {p}")
            # 透明化导出: 持仓周期写入 JSON, 供核对"最新收益"是否含当日
            try:
                import json as _json
                (CACHE_DIR / f"holding_periods_{date_str}.json").write_text(
                    _json.dumps(holding_periods, ensure_ascii=False, indent=2), encoding="utf-8")
                _latest = max(holding_periods, key=lambda p: p["buy"])
                print(f"  [持仓核对] 最新周期: 买入 {_latest['buy']} | 卖出 {_latest['sell'] or '持有中'} "
                      f"| 区间收益 {_latest['ret']*100:+.1f}% | {_latest['status']}")
            except Exception as _e:
                print(f"  [持仓核对] 导出失败: {_e}")
            # 每期仓位控制报告(CSV)
            if combined.get("period_positions"):
                try:
                    import csv as _csv
                    _csvp = CACHE_DIR / f"position_control_{date_str}.csv"
                    with open(_csvp, "w", newline="", encoding="utf-8-sig") as _f:
                        _w = _csv.writer(_f)
                        _w.writerow(["买入日期", "卖出日期", "持有TOP3", "建仓前涨幅", "仓位",
                                     "区间收益", "持有天数", "状态"])
                        for _p in combined["period_positions"]:
                            _ru = _p.get("runup")
                            _w.writerow([
                                _p["buy"], _p["sell"] or "持有中",
                                "/".join(STOCK_NAMES.get(c, c) for c in _p["top3"]),
                                f"{_ru*100:+.1f}%" if _ru is not None else "-",
                                _p.get("pos_label", "全仓"), f"{_p['ret']*100:+.1f}%",
                                f"{_p['days']}天", _p["status"]])
                    print(f"  [每期仓位报告] 已生成: {_csvp}")
                except Exception as _e:
                    print(f"  [每期仓位报告] 生成失败: {_e}")
        except Exception as e:
            print(f"  [逐笔交易图] 生成失败: {e}")

    # ── 数据准确性校验(价格缓存本轮已刷新, 此时校验才准确) ──
    try:
        freshness = verify_data_freshness(basket_info)
    except Exception as e:
        print(f"  [数据校验] 异常: {e}")
        freshness = fres_early
    if freshness:
        _fv = freshness["overall"]
        print(f"\n  [数据校验·全量] 总评={_fv}  TOP3={freshness['top3']['state']}  "
              f"指数={freshness['index']['state']}  个股={freshness['basket']['state']}"
              f"  期望最新交易日={freshness['expected_trading_day']}")
        if _fv != "OK":
            print("  [数据校验] ⚠ " + " | ".join(freshness["messages"]))
            if _fv == "CRITICAL":
                print("  [数据校验] 🛑 存在关键数据不一致, 报告已红色标注; 收益可能因名单/价格偏差而不准!")

    # ── 合成大图 ──
    composed_path = str(CACHE_DIR / f"chart_all_in_one_{date_str}.png")
    annual_dict = {"cyb": cyb_annual, "cyb_go": cyb_go_annual}
    if combined:
        annual_dict["combined"] = combined["combined_annual"]
        annual_dict["combined_hold"] = combined["combined_holdings"]
    compose_all_charts(all_chart_files, composed_path, results=all_results,
                       annual_returns=annual_dict, combined=combined,
                       basket_info=basket_info, freshness=freshness)

    # 写入合并摘要（v2：结论优先，一屏可读；失败回退旧版）
    summary, v2_ok = None, False
    try:
        from daily_report_v2 import render_daily_report, render_appendix
        if all_results:
            _res0 = all_results[0]
            summary = render_daily_report(_res0, combined, basket_info, freshness,
                                          scheme="创红")
            _app = render_appendix(_res0)
            if _app:
                summary += "\n\n" + _app
            v2_ok = True
    except Exception as _e:  # noqa: BLE001
        print(f"  [v2报告] 生成失败，降级为旧版简报: {_e}")

    # 数据校验留痕（无论哪版都写）
    if freshness:
        import json as _json
        (CACHE_DIR / f"data_freshness_{date_str}.json").write_text(
            _json.dumps(freshness, ensure_ascii=False, indent=2), encoding="utf-8")

    if not v2_ok:
        summary = "\n\n".join(all_briefs)
        summary += f"\n\n📊 合并大图: {composed_path}"
        if freshness:
            _ov = freshness["overall"]
            _t3 = freshness["top3"]
            _line = (f"\n\n【数据准确性校验】总评={_ov} | TOP3:{_t3['state']}"
                     f"(国证{_t3.get('live_date','?')}) | 指数:{freshness['index']['state']}"
                     f" | 个股:{freshness['basket']['state']}"
                     f" | 期望最新交易日={freshness['expected_trading_day']}")
            if _ov != "OK":
                _line += "\n⚠ " + " | ".join(freshness["messages"])
            summary += _line
        if combined:
            _cp = combined.get("current_position")
            if _cp:
                if not _cp.get("in_growth"):
                    _ptxt = "空仓（红利期, 持币无仓位）"
                elif _cp.get("weight", 1.0) < 1.0:
                    _ptxt = f"半仓（{_cp['reason']}）"
                else:
                    _ptxt = f"全仓（{_cp['reason']}）"
                summary += f"\n\n【仓位控制】当前建议: {_ptxt}"

    (CACHE_DIR / "latest_summary.txt").write_text(summary, encoding="utf-8")
    print("\n\n" + summary)

    # ── 只落盘，不推送：由 send_daily_digest.py / build_daily_chart.py 统一处理 ──
    try:
        _dg = Path.cwd() / ".daily_digest"
        _dg.mkdir(exist_ok=True)
        (_dg / "01_创红.txt").write_text(summary or "", encoding="utf-8")
        print(f"\n[日报] 已写入 {_dg / '01_创红.txt'}")
    except Exception as _e:  # noqa: BLE001
        print(f"  [日报] 写入失败: {_e}")

    # 供「每日一图」使用的离线数据（不联网）
    try:
        write_chart_json(_dg / "01_创红.json", "创红",
                         all_results[0] if all_results else None,
                         combined, prep, basket_info)
    except Exception as _e:  # noqa: BLE001
        print(f"  [图表数据] 异常: {_e}")

    return all_results, summary, composed_path


if __name__ == "__main__":
    main()
