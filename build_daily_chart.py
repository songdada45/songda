"""每日「一张图」日报：两个方案合成一张图，飞书发一条富文本（图 + 几行字）。

用法：python build_daily_chart.py
依赖：matplotlib（CI 已装）、requests
"""
from __future__ import annotations

import datetime
import json
import os
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.font_manager as fm  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib.gridspec import GridSpec  # noqa: E402
from matplotlib.patches import Rectangle  # noqa: E402

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

OUT_DIR = Path.cwd() / ".daily_digest"
API_BASE = os.environ.get("FEISHU_API_BASE", "https://open.feishu.cn").rstrip("/")
OUT_DIR.mkdir(exist_ok=True)
PNG = OUT_DIR / "daily_dashboard.png"

C_BG = "#0f1117"
C_PANEL = "#161a22"
C_GRID = "#2a3040"
C_TXT = "#e6e8ee"
C_DIM = "#8b93a7"
C_UP = "#ff4d4f"      # 红 = 涨 / 盈利 / 持仓（A股习惯）
C_DOWN = "#2ecc71"    # 绿 = 跌 / 亏损 / 空仓
C_BLUE = "#5b9bff"
C_ORANGE = "#ffb020"
C_GRAY = "#6b7280"


# ───────────────────────── 字体 ─────────────────────────
def setup_font():
    cands = ["Microsoft YaHei", "Noto Sans CJK SC", "Noto Sans CJK JP",
             "WenQuanYi Zen Hei", "SimHei", "PingFang SC", "Source Han Sans SC"]
    have = {f.name for f in fm.fontManager.ttflist}
    for name in cands:
        if name in have:
            plt.rcParams["font.family"] = name
            plt.rcParams["axes.unicode_minus"] = False
            return name
    for p in ["/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
              "C:/Windows/Fonts/msyh.ttc"]:
        if os.path.exists(p):
            fm.fontManager.addfont(p)
            name = fm.FontProperties(fname=p).get_name()
            plt.rcParams["font.family"] = name
            plt.rcParams["axes.unicode_minus"] = False
            return name
    plt.rcParams["axes.unicode_minus"] = False
    return "default"


# ───────────────────────── 取数 ─────────────────────────
def collect(mod, scheme, growth_index_key="growth_cyb"):
    """从一个 monitor 模块里取绘图所需数据"""
    info = mod.INDICES[growth_index_key]
    div = mod.INDICES["dividend"]
    g = mod.get_index_data(info)
    d = mod.get_index_data(div)
    dates, gl, dl = mod.align_data(g, d)
    ratio = [a / b for a, b in zip(gl, dl)]
    ma = mod.calc_ma(ratio, mod.MA_WINDOW)
    sig = mod.calc_ma_band_signal(ratio, ma, mod.MA_BAND)

    rows, k = [], len(ratio) - len(sig)
    for j, s in enumerate(sig):
        i = k + j
        rows.append(dict(date=dates[i], ratio=ratio[i], ma=ma[i],
                         upper=s["upper"], lower=s["lower"],
                         state=s["state"], growth=gl[i], div=dl[i]))
    rows = rows[-260:]

    combined = None
    try:
        combined = mod.compute_combined_strategy()
    except Exception as e:  # noqa: BLE001
        print(f"[chart] {scheme} compute_combined 失败: {e}")

    basket = None
    try:
        basket = mod.get_current_basket_info()
    except Exception as e:  # noqa: BLE001
        print(f"[chart] {scheme} basket 失败: {e}")

    return dict(scheme=scheme, rows=rows, combined=combined, basket=basket,
                growth_name=info["name"], div_name=div["name"],
                band=mod.MA_BAND, window=mod.MA_WINDOW)


def verdict(d):
    rows = d["rows"]
    if not rows:
        return dict(last=None, in_growth=False, weight=0, pos={},
                    buy_trigger=0, need_up=0, sell_trigger=0, hold_days=0)
    last = rows[-1]
    in_growth = d["combined"] and (d["combined"].get("current_position") or {}).get("in_growth")
    pos = (d["combined"] or {}).get("current_position") or {}
    weight = pos.get("weight") or 0
    buy_trigger = last["upper"] * last["div"]
    need_up = buy_trigger / last["growth"] - 1 if last["growth"] else None
    sell_trigger = last["lower"] * last["div"]
    hold_days = 0
    if in_growth:
        for r in reversed(rows):
            if r["state"] == 1:
                hold_days += 1
            else:
                break
    # 今日收盘信号 vs 已执行仓位：T+1 才有待执行动作
    sig = d.get("signal")
    pending = None
    if sig == "红利" and in_growth:
        pending = "exit"
    elif sig == "成长" and not in_growth:
        pending = "entry"
    pol = d.get("policy") or {}
    if pending == "entry" and pol.get("current_blocked"):
        pending = "blocked"
    return dict(last=last, in_growth=in_growth, weight=weight, pos=pos,
                buy_trigger=buy_trigger, need_up=need_up,
                sell_trigger=sell_trigger, hold_days=hold_days,
                sig=sig, pending=pending, policy=pol)


# ───────────────────────── 画图 ─────────────────────────
def draw_panel(fig, gs, d, v, title):
    sub = gs.subgridspec(1, 2, width_ratios=[1.75, 1], wspace=0.06)

    # ---- 左：比值走势 ----
    ax = fig.add_subplot(sub[0, 0])
    ax.set_facecolor(C_PANEL)
    for sp in ax.spines.values():
        sp.set_color(C_GRID)
    ax.tick_params(colors=C_DIM, labelsize=9)
    ax.grid(True, color=C_GRID, lw=0.5, alpha=0.45)

    rows = d["rows"]
    if not rows:
        ax.text(0.5, 0.5, "本方案今日无数据", color=C_DIM, fontsize=14,
                ha="center", va="center", transform=ax.transAxes)
        ax.set_xticks([]); ax.set_yticks([])
        ax.set_title(title, color=C_TXT, fontsize=13, loc="left", pad=8, fontweight="bold")
        return
    x = np.arange(len(rows))
    r = np.array([q["ratio"] for q in rows])
    ma = np.array([q["ma"] for q in rows])
    up = np.array([q["upper"] for q in rows])
    lo = np.array([q["lower"] for q in rows])
    st = np.array([q["state"] for q in rows])

    # regime 底色
    for i in range(len(rows)):
        col = C_UP if st[i] == 1 else C_DOWN
        ax.axvspan(i - 0.5, i + 0.5, color=col, alpha=0.07, lw=0)

    ax.fill_between(x, lo, up, color=C_BLUE, alpha=0.16, label="缓冲区")
    ax.plot(x, ma, color=C_ORANGE, lw=1.6, label=f"MA{d['window']}")
    ax.plot(x, up, color=C_ORANGE, lw=0.8, ls="--", alpha=0.7)
    ax.plot(x, lo, color=C_ORANGE, lw=0.8, ls="--", alpha=0.7)
    ax.plot(x, r, color=C_TXT, lw=2.0, label="比值")
    ax.scatter([x[-1]], [r[-1]], s=24, color=C_BLUE, zorder=5,
               edgecolor="white", linewidth=0.7)

    # 标注当前值
    ax.annotate(f"{r[-1]:.4f}", (x[-1], r[-1]), xytext=(-14, 26),
                textcoords="offset points", color=C_TXT, fontsize=11,
                ha="right", fontweight="bold")
    ax.set_xlim(-1, len(rows))
    pad = (r.max() - r.min()) * 0.12 + 1e-4
    ax.set_ylim(min(lo.min(), r.min()) - pad, max(up.max(), r.max()) + pad)
    ax.set_title(title, color=C_TXT, fontsize=13, loc="left", pad=8, fontweight="bold")
    ax.legend(loc="lower left", fontsize=7.5, facecolor=C_PANEL,
              edgecolor=C_GRID, labelcolor=C_TXT, ncol=2, framealpha=0.85)
    # x 轴只标首尾
    ax.set_xticks([0, len(rows) // 2, len(rows) - 1])
    ax.set_xticklabels([rows[0]["date"][5:], rows[len(rows) // 2]["date"][5:],
                        rows[-1]["date"][5:]], color=C_DIM, fontsize=8)

    # ---- 右：状态卡 ----
    ax2 = fig.add_subplot(sub[0, 1])
    ax2.set_facecolor(C_PANEL)
    ax2.set_xticks([]); ax2.set_yticks([])
    for sp in ax2.spines.values():
        sp.set_color(C_GRID)
    ax2.set_xlim(0, 1); ax2.set_ylim(0, 1)

    ok = bool(v["in_growth"])
    if ok:
        badge, bcol = ("满仓" if v["weight"] >= 1 else "半仓"), C_UP
    else:
        badge, bcol = "空仓", C_DOWN

    # 标题
    ax2.text(0.06, 0.95, badge, color=bcol, fontsize=30, fontweight="bold", va="top")
    _sub = ("成长期 · 持有前 3 权重" if ok else "红利期 · 持币等待")
    if v.get("pending") == "exit":
        _sub = "收盘已跌破下轨 · 明日开盘清仓"
    elif v.get("pending") == "entry":
        _sub = "收盘已上穿上轨 · 明日开盘买入"
    elif v.get("pending") == "blocked":
        _sub = "护盘冷却中 · 暂不买入"
    ax2.text(0.06, 0.855, _sub, color=C_DIM, fontsize=10, va="top")

    # 状态条
    bar_x, bar_w, bar_y, bar_h = 0.06, 0.88, 0.70, 0.055
    for x0, w, col, alpha in [(bar_x, bar_w * 0.25, C_DOWN, 0.30),
                              (bar_x + bar_w * 0.25, bar_w * 0.5, C_GRAY, 0.35),
                              (bar_x + bar_w * 0.75, bar_w * 0.25, C_UP, 0.30)]:
        ax2.add_patch(Rectangle((x0, bar_y), w, bar_h, facecolor=col, alpha=alpha, lw=0))
    ax2.text(bar_x + bar_w * 0.125, bar_y - 0.035, "红利区", color=C_DOWN, fontsize=8, ha="center")
    ax2.text(bar_x + bar_w * 0.50, bar_y - 0.035, "缓冲区", color=C_DIM, fontsize=8, ha="center")
    ax2.text(bar_x + bar_w * 0.875, bar_y - 0.035, "成长区", color=C_UP, fontsize=8, ha="center")

    dev = v["last"]["ratio"] / v["last"]["ma"] - 1
    norm = 0.5 + 0.5 * (dev / d["band"]) / 2.0
    norm = min(max(norm, 0.03), 0.97)
    mx = bar_x + bar_w * norm
    ax2.plot([mx, mx], [bar_y - 0.012, bar_y + bar_h + 0.012], color=C_BLUE, lw=1.4, alpha=0.9)
    ax2.scatter([mx], [bar_y + bar_h / 2], s=120, color=C_BLUE, zorder=6,
                edgecolor="white", linewidth=1.2)
    # 「现在」标签：贴边时自动换到另一侧
    ax2.text(mx + (0.03 if norm < 0.5 else -0.03), bar_y + bar_h + 0.035, "现在",
             color=C_BLUE, fontsize=9, fontweight="bold",
             ha="left" if norm < 0.5 else "right")
    if (norm <= 0.04 or norm >= 0.96) and not v.get("pending"):
        ax2.text(0.06, bar_y - 0.075,
                 "↓ 已远低于下轨（超出区间）" if norm <= 0.04 else "↑ 已远高于上轨（超出区间）",
                 color=C_DIM, fontsize=8.5)

    # 关键数字
    if v.get("pending") == "blocked":
        _pol = v.get("policy") or {}
        ax2.text(0.06, 0.565, "暂不买入", color=C_DOWN, fontsize=26, fontweight="bold")
        _le = (_pol.get("last_event") or "")[5:]
        _lch = _pol.get("last_event_chg") or 0
        ax2.text(0.06, 0.475, f"护盘冷却中（剩 {_pol.get('remaining', 0)} 个交易日）",
                 color=C_TXT, fontsize=10)
        if _lch is None:
            _t = f"触发：{_le} 监管/官媒发声 → 冷却 {_pol.get('cooldown', 40)} 日"
        else:
            _t = f"触发：{_le} 588000 份额 +{_lch*100:.1f}% → 冷却 {_pol.get('cooldown', 40)} 日"
        ax2.text(0.06, 0.405, _t, color=C_DIM, fontsize=9.5)
    elif v.get("pending") == "exit":
        ax2.text(0.06, 0.565, "明日开盘清仓", color=C_DOWN, fontsize=24, fontweight="bold")
        ax2.text(0.06, 0.475, f"收盘比值已跌破下轨 {v['last']['lower']:.4f}",
                 color=C_TXT, fontsize=10)
        ax2.text(0.06, 0.405, f"{d['growth_name']} 今天 {v['last']['growth']:,.0f}，"
                              f"清仓参考价 {v['sell_trigger']:,.0f}", color=C_DIM, fontsize=9.5)
    elif v.get("pending") == "entry":
        ax2.text(0.06, 0.565, "明日开盘买入", color=C_UP, fontsize=24, fontweight="bold")
        ax2.text(0.06, 0.475, f"收盘比值已上穿上轨 {v['last']['upper']:.4f}",
                 color=C_TXT, fontsize=10)
        ax2.text(0.06, 0.405, f"{d['growth_name']} 今天 {v['last']['growth']:,.0f}，"
                              f"买入参考价 {v['buy_trigger']:,.0f}", color=C_DIM, fontsize=9.5)
    elif not ok:
        ax2.text(0.06, 0.56, "距买入还差", color=C_DIM, fontsize=10)
        ax2.text(0.06, 0.475, f"{abs(v['need_up'])*100:.1f}%", color=C_UP,
                 fontsize=30, fontweight="bold")
        ax2.text(0.06, 0.405, f"买点 {d['growth_name']} {v['buy_trigger']:,.0f}"
                              f"（今天 {v['last']['growth']:,.0f}）", color=C_TXT, fontsize=10)
    else:
        need_down = v["last"]["growth"] / v["sell_trigger"] - 1
        ax2.text(0.06, 0.56, "距卖出还差", color=C_DIM, fontsize=10)
        ax2.text(0.06, 0.475, f"{abs(need_down)*100:.1f}%", color=C_DOWN,
                 fontsize=30, fontweight="bold")
        ax2.text(0.06, 0.405, f"卖点 {d['growth_name']} {v['sell_trigger']:,.0f}"
                              f"（今天 {v['last']['growth']:,.0f}）", color=C_TXT, fontsize=10)

    # 底部信息
    yy = 0.29
    if d["basket"]:
        b = d["basket"]
        hold = "、".join(b.get("names") or []) or "—"
        live = "、".join(b.get("names_live") or [])
        ax2.text(0.06, yy, f"本期篮子：{hold}", color=C_TXT, fontsize=9.5)
        if live and live != hold:
            ax2.text(0.06, yy - 0.062, f"指数实时TOP3：{live}", color=C_DIM, fontsize=8.5)
        _ne = b.get("next_effective")
        _nx = b.get("next_rebalance") or "?"
        ax2.text(0.06, yy - 0.128,
                 f"下次换股 {_nx}（{b.get('days_left','?')} 天"
                 + (f" · 官方生效 {_ne}" if _ne else "") + "）",
                 color=C_DIM, fontsize=9)
    if ok and v["pos"].get("entry_date"):
        ax2.text(0.06, yy - 0.195,
                 (f"已持有 {v['hold_days']} 个交易日" if v['hold_days'] else "今日建仓")
                 + " · 建仓前涨幅 "
                 f"{(v['pos'].get('runup') or 0)*100:+.0f}%", color=C_TXT, fontsize=9)
    elif not ok:
        _pol = v.get("policy") or {}
        if _pol.get("current_blocked"):
            ax2.text(0.06, yy - 0.195,
                     f"当前不持有 · 护盘冷却中（剩 {_pol.get('remaining', 0)} 日）",
                     color=C_ORANGE, fontsize=9)
        else:
            ax2.text(0.06, yy - 0.195, "当前不持有任何标的", color=C_DIM, fontsize=9)
    cm = d.get("combined") or {}
    if cm:
        ann = cm.get("ann_ret")
        mdd = cm.get("max_dd")
        if ann is not None and mdd is not None:
            ax2.text(0.06, 0.055, f"回测年化 {ann*100:+.0f}% · 最大回撤 {mdd*100:.0f}%",
                     color=C_GRAY, fontsize=8)


def build(d1, d2, now=None):
    now = now or datetime.datetime.now()
    setup_font()
    fig = plt.figure(figsize=(12.5, 13.5), dpi=100, facecolor=C_BG)
    gs = GridSpec(4, 1, figure=fig, height_ratios=[0.55, 4.1, 4.1, 0.5],
                  hspace=0.16, left=0.04, right=0.97, top=0.975, bottom=0.02)

    axh = fig.add_subplot(gs[0, 0]); axh.axis("off")
    axh.text(0, 0.72, "大周期轮动 · 每日一图", color=C_TXT, fontsize=22,
             fontweight="bold", transform=axh.transAxes)
    empty = any(not d.get("rows") for d in (d1, d2))
    stale = any(d.get("stale") for d in (d1, d2))
    both_out = all(not verdict(d)["in_growth"] for d in (d1, d2)) and not empty
    both_in = all(verdict(d)["in_growth"] for d in (d1, d2))
    if empty:
        headline, hcol = "注意：有一路数据未更新，见下方标注", C_ORANGE
    elif stale:
        headline, hcol = "注意：数据未更新到最新交易日，仅供参考", C_ORANGE
    elif any((verdict(d).get("policy") or {}).get("current_blocked") for d in (d1, d2)):
        _rem = max(((verdict(d).get("policy") or {}).get("remaining", 0)) for d in (d1, d2))
        headline, hcol = f"今天：空仓等待（护盘冷却中，剩 {_rem} 个交易日）", C_ORANGE
    elif any(verdict(d).get("pending") for d in (d1, d2)):
        _acts = []
        for d in (d1, d2):
            _v = verdict(d)
            if _v.get("pending") == "exit":
                _acts.append(f"{d['scheme']} 明日开盘清仓")
            elif _v.get("pending") == "entry":
                _acts.append(f"{d['scheme']} 明日开盘买入")
            elif _v.get("pending") == "blocked":
                _acts.append(f"{d['scheme']} 护盘冷却中，暂不买入")
        headline, hcol = ("明天要动手：" if any(
            _v.get("pending") in ("exit", "entry") for _v in (verdict(d) for d in (d1, d2)))
            else "") + "；".join(a.replace("明日开盘", "开盘") for a in _acts), C_ORANGE
    elif both_out:
        headline, hcol = "今天：两套方案都空仓，不用操作", C_DOWN
    elif both_in:
        headline, hcol = "今天：两套方案都持仓，继续持有", C_UP
    else:
        headline, hcol = "今天：一套持仓一套空仓，按各自条件执行", C_ORANGE
    axh.text(0, 0.30, f"{now:%Y-%m-%d}（周{'一二三四五六日'[now.weekday()]}）",
             color=C_DIM, fontsize=10, transform=axh.transAxes)
    axh.text(0.42, 0.30, headline, color=hcol, fontsize=12, fontweight="bold",
             transform=axh.transAxes)


    for i, (d, scheme_key) in enumerate([(d1, "①"), (d2, "②")]):
        v = verdict(d)
        title = (f"{scheme_key} {d['scheme']} · {d['growth_name']} vs {d['div_name']}"
                 + ("    [数据异常]" if d.get("data_bad") else ""))
        draw_panel(fig, gs[1 + i], d, v, title)

    # footer
    axf = fig.add_subplot(gs[3, 0]); axf.axis("off")
    _fl = None
    try:
        _fp = OUT_DIR / "etf_flow.json"
        if _fp.exists():
            _fl = json.loads(_fp.read_text(encoding="utf-8"))
    except Exception:
        _fl = None
    _fltxt = ""
    if _fl:
        _fltxt = (f"   ·   宽基ETF净申购 今日 {_fl.get('today', 0):+.1f}亿 / "
                  f"近5日 {_fl.get('d5', 0):+.1f}亿")
    axf.text(0, 0.55, f"更新 {now:%Y-%m-%d %H:%M}   ·   红底＝满仓期，绿底＝空仓期{_fltxt}",
             color=C_DIM, fontsize=9, transform=axf.transAxes)
    axf.text(0, 0.10, "比值上穿上轨＝买入，下破下轨＝清仓；买卖点按均线估算，每天会变",
             color=C_GRAY, fontsize=8.5, transform=axf.transAxes)

    fig.savefig(PNG, facecolor=C_BG, dpi=100)
    plt.close(fig)
    print(f"[chart] 已生成 {PNG} ({PNG.stat().st_size/1024:.0f} KB)")
    return PNG


# ───────────────────────── 飞书 ─────────────────────────
def _feishu_token(app_id, app_secret):
    import requests
    r = requests.post(f"{API_BASE}/open-apis/auth/v3/tenant_access_token/internal",
                      json={"app_id": app_id, "app_secret": app_secret}, timeout=15)
    d = r.json()
    return d.get("tenant_access_token") if d.get("code") == 0 else None


def already_sent_today(chat_id, key_text, app_id, app_secret):
    """当天是否已经发过同类消息（按标题关键字判断）。查不到就返回 False（宁可按未发处理）。"""
    if os.environ.get("FORCE_SEND") == "1":
        print("[幂等] FORCE_SEND=1，强制发送")
        return False
    try:
        import requests
        at = _feishu_token(app_id, app_secret)
        if not at:
            return False
        r = requests.get(f"{API_BASE}/open-apis/im/v1/messages",
                         headers={"Authorization": f"Bearer {at}"},
                         params={"container_id_type": "chat", "container_id": chat_id,
                                 "sort_type": "ByCreateTimeDesc", "page_size": 20},
                         timeout=15)
        d = r.json()
        if d.get("code") != 0:
            print(f"[幂等] 查询消息失败（按未发处理）: {d.get('msg')}")
            return False
        for it in d.get("data", {}).get("items", []):
            body = it.get("body", {}).get("content", "")
            if key_text in body:
                print(f"[幂等] 本期已推送过（{key_text}），跳过")
                return True
        return False
    except Exception as e:  # noqa: BLE001
        print(f"[幂等] 检查异常（按未发处理）: {e}")
        return False


def _bj_now():
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8)))


def should_send_now(data_date_str):
    """只在北京时间 14:45 之后推送；凌晨/早盘的重复跑直接跳过（数据还是前一天的）。

    返回 (是否发送, 说明)
    """
    now = _bj_now()
    today = now.strftime("%Y-%m-%d")
    if os.environ.get("FORCE_SEND") == "1":
        return True, f"FORCE_SEND=1，强制推送（北京时间 {now:%H:%M}，数据日 {data_date_str}）"
    # 只有在「数据是今天、但今天还没收盘」时才跳过（那是盘中快照）；
    # 若数据是更早的交易日（调度延迟到凌晨/次日），照常补发 —— 迟到也比不发好。
    before_close = (now.hour, now.minute) < (15, 5)
    if before_close and (data_date_str or "") == today:
        return False, (f"北京时间 {now:%H:%M} 未收盘且数据是今天的盘中值"
                       f"（数据日 {data_date_str}），跳过")
    if before_close:
        return True, (f"北京时间 {now:%H:%M} 早于收盘，但数据日是 {data_date_str}"
                      f"（前一天收盘数据），补发")
    return True, f"北京时间 {now:%H:%M}，数据日 {data_date_str}，正常推送"


def feishu_send_post(png_path, title, lines, key_suffix="", data_date="",
                     extra_images=None, data_key_prefix=""):
    import requests
    app_id = os.environ.get("FEISHU_APP_ID", "cli_aae07cacb1785bdb")
    app_secret = os.environ.get("FEISHU_APP_SECRET", "")
    # 收件人：优先 FEISHU_RECEIVE_ID（可私聊 open_id 或群 chat_id）
    recv_id = (os.environ.get("FEISHU_RECEIVE_ID")
               or os.environ.get("FEISHU_CHAT_ID", "oc_228f22564f13ddf89372bcbfb0513921"))
    recv_type = os.environ.get("FEISHU_RECEIVE_ID_TYPE", "chat_id")
    chat_id = recv_id
    if not app_secret:
        print("[chart] 未配置 FEISHU_APP_SECRET，跳过发送")
        return False
    if os.environ.get("SKIP_SEND") == "1":
        print("[幂等] 当日已推送过（Actions 缓存标记），跳过")
        return True
    _data_date = data_date or str(datetime.date.today())
    key = f"每日一图 {_data_date[5:]}{key_suffix}"

    try:
        r = requests.post(f"{API_BASE}/open-apis/auth/v3/tenant_access_token/internal",
                          json={"app_id": app_id, "app_secret": app_secret}, timeout=15)
        r.raise_for_status()
        tok = r.json()
        if tok.get("code") != 0:
            print("[chart] token 失败", tok); return False
        at = tok["tenant_access_token"]

        img_keys = []
        for pth in [png_path] + list(extra_images or []):
            if not pth or not os.path.exists(pth):
                continue
            with open(pth, "rb") as f:
                up = requests.post(f"{API_BASE}/open-apis/im/v1/images",
                                   headers={"Authorization": f"Bearer {at}"},
                                   files={"image_type": (None, "message"),
                                          "image": (os.path.basename(pth), f, "image/png")},
                                   timeout=90)
            up.raise_for_status()
            ud = up.json()
            if ud.get("code") != 0:
                print("[chart] 上传图失败", pth, ud); continue
            img_keys.append(ud["data"]["image_key"])
        if not img_keys:
            print("[chart] 没有可上传的图"); return False

        content = {"zh_cn": {"title": title,
                             "content": [[{"tag": "text", "text": ln}] for ln in lines]
                                        + [[{"tag": "img", "image_key": k}] for k in img_keys]}}
        resp = requests.post(
            f"{API_BASE}/open-apis/im/v1/messages?receive_id_type={recv_type}",
            headers={"Authorization": f"Bearer {at}"},
            json={"receive_id": recv_id, "msg_type": "post",
                  "content": json.dumps(content, ensure_ascii=False)}, timeout=30)
        resp.raise_for_status()
        rd = resp.json()
        if rd.get("code") != 0:
            print("[chart] 发送失败", rd); return False
        print("[chart] 发送成功 message_id:", rd.get("data", {}).get("message_id", "?"))
        try:
            (OUT_DIR.parent / ".sent_marker").write_text(
                f"{_data_date} {datetime.datetime.now():%Y-%m-%d %H:%M:%S}",
                encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        return True
    except Exception as e:  # noqa: BLE001
        print("[chart] 异常:", e)
        return False


# ───────────────────────── 交易明细图 ─────────────────────────
def build_trade_chart(d, out_path):
    """上：净值曲线 + 买卖点（盈利红/亏损绿）；下：逐笔收益柱。"""
    import numpy as np
    trades = sorted([t for t in (d.get("trades") or []) if t.get("ret") is not None],
                    key=lambda t: t.get("buy") or "")
    nav = d.get("nav") or []
    ndates = d.get("nav_dates") or []
    if not trades or len(nav) < 10:
        return None

    setup_font()
    fig = plt.figure(figsize=(12.5, 7.2), dpi=100, facecolor=C_BG)
    gs = GridSpec(2, 1, figure=fig, height_ratios=[1.55, 1],
                  hspace=0.30, left=0.07, right=0.97, top=0.88, bottom=0.10)

    # ── 上：净值 + 买卖点 ──
    ax = fig.add_subplot(gs[0, 0])
    ax.set_facecolor(C_PANEL)
    for sp in ax.spines.values():
        sp.set_color(C_GRID)
    ax.tick_params(colors=C_DIM, labelsize=8.5)
    ax.grid(True, color=C_GRID, lw=0.5, alpha=0.4)

    x = np.arange(len(nav))
    ax.plot(x, nav, color=C_TXT, lw=1.3)
    ax.fill_between(x, 1, nav, where=np.array(nav) >= 1, color=C_UP, alpha=0.07)
    ax.fill_between(x, 1, nav, where=np.array(nav) < 1, color=C_DOWN, alpha=0.07)

    didx = {dt: i for i, dt in enumerate(ndates)}
    wins = losses = 0
    for t in trades:
        i = didx.get(t.get("buy"))
        j = didx.get(t.get("sell")) if t.get("sell") else len(nav) - 1
        if i is None:
            continue
        j = j if j is not None and j < len(nav) else len(nav) - 1
        col = C_UP if (t["ret"] or 0) >= 0 else C_DOWN
        if (t["ret"] or 0) >= 0:
            wins += 1
        else:
            losses += 1
        ax.axvspan(i, j, color=col, alpha=0.10, lw=0)
        ax.scatter([i], [nav[i]], marker="^", s=38, color=col, zorder=5,
                   edgecolor="white", linewidth=0.6)
        ax.scatter([j], [nav[j]], marker="v", s=38, color=col, zorder=5,
                   edgecolor="white", linewidth=0.6)

    try:
        ax.set_yscale("log")
        ax.set_yticks([1, 2, 5, 10, 20, 50, 100, 200, 500])
        ax.set_yticklabels(["1", "2", "5", "10", "20", "50", "100", "200", "500"])
        ax.minorticks_off()
    except Exception:
        pass
    ax.set_xlim(-2, len(nav) + 1)
    ax.set_title(f"{d['scheme']} · 净值与买卖点（▲买入 ▼卖出；红=盈利笔，绿=亏损笔）",
                 color=C_TXT, fontsize=12, loc="left", pad=8, fontweight="bold")
    step = max(1, len(ndates) // 6)
    ticks = list(range(0, len(ndates), step))
    ax.set_xticks(ticks)
    ax.set_xticklabels([ndates[i][2:] for i in ticks], color=C_DIM, fontsize=8)

    # ── 下：逐笔盈亏柱 ──
    ax2 = fig.add_subplot(gs[1, 0])
    ax2.set_facecolor(C_PANEL)
    for sp in ax2.spines.values():
        sp.set_color(C_GRID)
    ax2.tick_params(colors=C_DIM, labelsize=8.5)
    ax2.grid(True, axis="y", color=C_GRID, lw=0.5, alpha=0.4)

    rets = [t["ret"] for t in trades]
    bx = np.arange(len(rets))
    cols = [C_UP if r >= 0 else C_DOWN for r in rets]
    ax2.bar(bx, [r * 100 for r in rets], color=cols, alpha=0.85, width=0.72)
    ax2.axhline(0, color=C_DIM, lw=0.8)
    avg = sum(rets) / len(rets) * 100
    ax2.set_title(f"逐笔收益（{len(rets)} 笔：盈 {wins} / 亏 {losses}，"
                  f"平均 {avg:+.1f}%，胜率 {wins/len(rets)*100:.0f}%）",
                  color=C_TXT, fontsize=11, loc="left", pad=6, fontweight="bold")
    ax2.set_ylabel("每笔收益 %", color=C_DIM, fontsize=9)
    ax2.set_xlim(-1, len(rets))
    step2 = max(1, len(trades) // 12)
    ax2.set_xticks(list(range(0, len(trades), step2)))
    ax2.set_xticklabels([(t.get("buy") or "")[2:] for t in trades][::step2],
                        color=C_DIM, fontsize=7.5, rotation=0)

    fig.savefig(out_path, facecolor=C_BG, dpi=100)
    plt.close(fig)
    return out_path


# ───────────────────────── 最近交易表 ─────────────────────────
def build_recent_table(d1, d2, out_path):
    """两套方案并排：最近 8 笔交易的买入日/卖出日/持有天数/收益，含当前持仓。"""
    setup_font()
    fig = plt.figure(figsize=(12.5, 7.2), dpi=100, facecolor=C_BG)

    def draw(ax, d):
        ax.axis("off")
        ax.set_facecolor(C_BG)
        title = f"{d.get('scheme','')} · 最近 8 笔买入"
        ax.text(0.0, 1.02, title, color=C_TXT, fontsize=14, fontweight="bold",
                transform=ax.transAxes, va="bottom")
        tr = [t for t in (d.get("trades") or []) if t.get("ret") is not None]
        tr = sorted(tr, key=lambda t: t.get("buy") or "")[-8:][::-1]  # 最新在上
        if not tr:
            ax.text(0.0, 0.9, "暂无交易记录", color=C_DIM, fontsize=11, transform=ax.transAxes)
            return
        cols = ["买入", "卖出", "持有", "收益"]
        xs = [0.0, 0.30, 0.62, 0.80]
        y = 0.90
        for c, x in zip(cols, xs):
            ax.text(x, y, c, color=C_DIM, fontsize=10, transform=ax.transAxes)
        y -= 0.075
        ax.plot([0.0, 1.0], [y + 0.028, y + 0.028], color=C_GRID, lw=0.8,
                transform=ax.transAxes, clip_on=False)
        for t in tr:
            ret = t["ret"] * 100
            col = C_UP if ret >= 0 else C_DOWN
            sell = (t.get("sell") or "持有中")
            status = t.get("status") or ""
            ax.text(xs[0], y, (t.get("buy") or "")[2:], color=C_TXT, fontsize=9.5,
                    transform=ax.transAxes)
            ax.text(xs[1], y, (sell[2:] if sell != "持有中" else sell),
                    color=(C_ORANGE if sell == "持有中" else C_TXT), fontsize=9.5,
                    transform=ax.transAxes)
            ax.text(xs[2], y, f"{t.get('days','?')}天", color=C_TXT, fontsize=9.5,
                    transform=ax.transAxes)
            ax.text(xs[3], y, f"{ret:+.1f}%", color=col, fontsize=11, fontweight="bold",
                    transform=ax.transAxes)
            if status == "持有中":
                ax.text(xs[3] + 0.16, y, "（当前持仓）", color=C_ORANGE, fontsize=8.5,
                        transform=ax.transAxes)
            y -= 0.098
        # 小结
        rets = [t["ret"] for t in tr]
        wins = sum(1 for r in rets if r > 0)
        y -= 0.02
        ax.plot([0.0, 1.0], [y + 0.03, y + 0.03], color=C_GRID, lw=0.8,
                transform=ax.transAxes, clip_on=False)
        ax.text(0.0, y - 0.02, f"最近 {len(rets)} 笔：{wins} 盈 / {len(rets)-wins} 亏，"
                              f"平均 {sum(rets)/len(rets)*100:+.1f}%",
                color=C_DIM, fontsize=10, transform=ax.transAxes)

    ax1 = fig.add_axes([0.05, 0.10, 0.42, 0.80])
    ax2 = fig.add_axes([0.52, 0.10, 0.42, 0.80])
    draw(ax1, d1)
    draw(ax2, d2)
    fig.text(0.05, 0.96, "最近交易 · 每笔买入后的实际收益（已清仓＝已实现，持有中＝浮盈浮亏）",
             color=C_DIM, fontsize=10)
    fig.savefig(out_path, facecolor=C_BG, dpi=100)
    plt.close(fig)
    return out_path


def load_json(name):
    p = OUT_DIR / name
    if not p.exists():
        return None
    d = json.loads(p.read_text(encoding="utf-8"))
    # 适配绘图函数需要的结构
    return dict(
        scheme=d["scheme"], date=d.get("date"), rows=d["rows"],
        signal=d.get("signal"), policy=d.get("policy") or {},
        growth_name=d["growth_name"],
        div_name=d["div_name"], band=0.01, window=20,
        combined={"current_position": d["position"],
                  "ann_ret": (d.get("perf") or {}).get("ann"),
                  "max_dd": (d.get("perf") or {}).get("mdd")},
        trades=d.get("trades") or [], nav=d.get("nav") or [],
        nav_dates=d.get("nav_dates") or [],
        basket={"names": (d.get("basket") or {}).get("names", []),
                "names_live": (d.get("basket") or {}).get("names_live", []),
                "next_rebalance": (d.get("basket") or {}).get("next"),
                "days_left": (d.get("basket") or {}).get("days"),
                "next_effective": (d.get("basket") or {}).get("next_effective")},
        data_bad=False,
        stale=(d.get("stale") or False),
    )


def main():
    d1 = load_json("01_创红.json")
    d2 = load_json("02_科红.json")
    if not d1 and not d2:
        print("[chart] 没有可用的绘图数据（两个 JSON 都缺失），退出由文字日报兜底")
        return 1
    # 缺一个时用占位，保证单方案也能出图
    for i, d in enumerate((d1, d2)):
        if d is None:
            d = dict(scheme="—", rows=[], growth_name="—", div_name="—", band=0.01,
                     window=20, combined=None, basket=None, data_bad=True)
            if i == 0:
                d1 = d
            else:
                d2 = d

    png = build(d1, d2)

    v1, v2 = verdict(d1), verdict(d2)
    d1["perf"] = d1.get("perf")
    def short(d, v):
        if not d["rows"]:
            return f"{d['scheme']}｜今日无数据"
        if v.get("pending") == "exit":
            return (f"{d['scheme']}｜满仓，收盘已跌破下轨，"
                    f"明日开盘清仓（{d['growth_name']} 现 {v['last']['growth']:,.0f}）")
        if v.get("pending") == "entry":
            return (f"{d['scheme']}｜空仓，收盘已上穿，"
                    f"明日开盘买入（{d['growth_name']} 现 {v['last']['growth']:,.0f}）")
        if v.get("pending") == "blocked":
            _pol = v.get("policy") or {}
            return (f"{d['scheme']}｜空仓，护盘冷却中（剩 {_pol.get('remaining', 0)} 日），"
                    f"暂不买入（{d['growth_name']} 现 {v['last']['growth']:,.0f}）")
        _pol = v.get("policy") or {}
        if _pol.get("current_blocked"):
            return (f"{d['scheme']}｜涨到 {v['buy_trigger']:,.0f} 才买，还差 {abs(v['need_up'])*100:.1f}%"
                    f"（现 {v['last']['growth']:,.0f}）｜护盘冷却中（剩 {_pol.get('remaining', 0)} 日）")
        if v["in_growth"]:
            return (f"{d['scheme']}｜满仓，{d['growth_name']} 跌到 "
                    f"{v['sell_trigger']:,.0f} 就清仓"
                    f"（现 {v['last']['growth']:,.0f}）")
        return (f"{d['scheme']}｜{d['growth_name']} 涨到 "
                f"{v['buy_trigger']:,.0f} 才买，还差 {abs(v['need_up'])*100:.1f}%"
                f"（现 {v['last']['growth']:,.0f}）")

    date_s = datetime.date.today().strftime("%m-%d")
    if any(not d.get("rows") for d in (d1, d2)):
        title = f"{date_s} · 有方案数据未更新，仅图供参考"
    elif any((verdict(d).get("policy") or {}).get("current_blocked") for d in (d1, d2)):
        _rem = max(((verdict(d).get("policy") or {}).get("remaining", 0)) for d in (d1, d2))
        title = f"{date_s} · 空仓等待，护盘冷却中（剩 {_rem} 个交易日）"
    elif v1.get("pending") or v2.get("pending"):
        _acts = []
        for _d, _v in ((d1, v1), (d2, v2)):
            if _v.get("pending") == "exit":
                _acts.append(f"{_d['scheme']} 开盘清仓")
            elif _v.get("pending") == "entry":
                _acts.append(f"{_d['scheme']} 开盘买入")
            elif _v.get("pending") == "blocked":
                _acts.append(f"{_d['scheme']} 护盘冷却")
        title = f"{date_s} · 明天要动手：{'、'.join(_acts)}"
    elif not v1["in_growth"] and not v2["in_growth"]:
        title = f"{date_s} · 两套都空仓，今天不用操作"
    elif v1["in_growth"] and v2["in_growth"]:
        title = f"{date_s} · 两套都持仓，继续拿着"
    else:
        title = f"{date_s} · 一套持仓一套空仓，各自按条件执行"
    lines = [short(d1, v1), short(d2, v2)]
    _dd = (d1.get("date") if d1.get("rows") else (d2.get("date") if d2.get("rows") else ""))
    _now = _bj_now()
    _intraday = (_now.hour, _now.minute) < (15, 5) and _now.weekday() < 5
    _go, _why = should_send_now(_dd)
    print(f"[窗口] {_why}")
    if not _go:
        (OUT_DIR / "caption.txt").write_text(title + "\n" + "\n".join(lines) +
                                             "\n\n（本次未推送：不在收盘后窗口）", encoding="utf-8")
        return 0
    if _intraday:
        title = title + "（盘中快照）"
    trade_imgs = []
    for _d in (d1, d2):
        try:
            _p = build_trade_chart(_d, str(OUT_DIR / f"trades_{_d['scheme']}.png"))
            if _p:
                trade_imgs.append(_p)
        except Exception as _e:  # noqa: BLE001
            print(f"[chart] {_d.get('scheme')} 交易图失败: {_e}")
    try:
        _rt = build_recent_table(d1, d2, str(OUT_DIR / "recent_trades.png"))
        if _rt:
            trade_imgs.append(_rt)
    except Exception as _e:  # noqa: BLE001
        print(f"[chart] 最近交易表失败: {_e}")
    ok = feishu_send_post(str(png), title, lines,
                          key_suffix=" 盘中" if _intraday else "", data_date=_dd,
                          extra_images=trade_imgs)
    (OUT_DIR / "caption.txt").write_text(title + "\n" + "\n".join(lines), encoding="utf-8")
    return 0 if (ok or not os.environ.get("FEISHU_APP_SECRET")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
