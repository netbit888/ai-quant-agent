"""实盘统计：把逐笔交易汇总成可操作的数字。

所有指标都有明确的定义，不做模糊表述：

  - 盈利因子 PF = 总盈利 / |总亏损|
  - 期望 R = 平均每笔盈亏 / 平均每笔亏损（用平仓单的均价做风险单位）
  - **最大回撤按「账户余额曲线」算**，不是按「累计交易盈亏」算。
    余额曲线 = 出入金流水 + 逐笔平仓盈亏，按时间累积。
    两者差别很大：累计盈亏从 0 起算，一旦某段时间盈利后回吐，
    (峰值-谷值)/峰值 会算出几百 %，那不是回撤，是算术错误。
  - 余额下限取 0：券商有负余额保护，穿仓后账户会被抹平到 0，
    不可能真的亏到负数。因此回撤百分比的上限是 100%。
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import datetime, timezone

from live.cost import cost_summary


def _day(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def _hour(ts: int) -> int:
    return datetime.fromtimestamp(ts, timezone.utc).hour


def _weekday(ts: int) -> int:
    return datetime.fromtimestamp(ts, timezone.utc).weekday()  # 0=周一


def _roi(pnl: float, deposits: float) -> float | None:
    """盈亏相对净入金（本金）的百分比——整个系统里「收益率」的唯一口径。

    分母就是净投入本金（入金 − 出金），不换成余额、峰值余额或保证金占用：
    余额会被出入金和已实现盈亏改动，拿它当分母，同一笔盈利在出入金前后会
    算出两个不同的「收益率」。分母不可用时返回 None，绝不写 0% 假装算过。
    """
    return round(pnl / deposits * 100, 1) if deposits > 0 else None


def _today_payload(row: dict | None, today: str, deposits: float) -> dict:
    """今日这一行的副本，附上相对本金的收益率；不往 daily 里塞多余字段。"""
    out = dict(row) if row else {
        "date": today, "trades": 0, "wins": 0, "profit": 0.0, "win_rate": 0.0,
    }
    out["return_pct"] = _roi(out["profit"], deposits)
    return out


WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def build_balance_curve(trades: list[dict], flows: list[dict] | None,
                        deposits: float, start_balance: float | None = None) -> dict:
    """按时间累积出账户余额曲线，并算出真实的峰值回撤。

    flows: [{"time": ts, "amount": 正数入金/负数出金}, ...]
           为 None 或空时，退化为「起始本金在首笔交易前一次性到账」。
    start_balance: 窗口统计的水位起点（窗口开始那一刻的余额）。给了它
           就从这条线起算，且不再补「净入金一次性到账」事件，但窗口内
           的真实出入金流水仍然照常叠加。全账户统计时留 None。
    """
    closed = sorted([t for t in trades if t.get("exit_time")], key=lambda t: t["exit_time"])

    events: list[tuple[int, float, int]] = []  # (时间, 金额, 排序权重)
    if flows:
        for f in flows:
            events.append((int(f["time"]), float(f["amount"]), 0))
    elif deposits and start_balance is None:
        # 没有流水明细、也不是窗口统计时，把净入金当作交易开始前到账
        start = closed[0]["entry_time"] if closed else 0
        events.append((int(start), float(deposits), 0))
    for t in closed:
        events.append((int(t["exit_time"]), float(t["profit"]), 1))

    # 同一时刻先到账再交易
    events.sort(key=lambda e: (e[0], e[2]))

    # 按时间戳分组：同一秒内的多笔流水必须一起结算。
    # 否则「穿仓 -0.94 → 券商补 0.94 归零」会被拆成两步，
    # 中间那笔补款反而被当成新的峰值。
    groups: list[tuple[int, list[tuple[float, int]]]] = []
    for ts, amount, kind in events:
        if groups and groups[-1][0] == ts:
            groups[-1][1].append((amount, kind))
        else:
            groups.append((ts, [(amount, kind)]))

    balance = float(start_balance or 0.0)
    # peak：用于计算回撤的水位线，出金时会同步下调
    # peak_high：历史最高余额，只增不减，用于展示
    # 窗口统计时两者都从「起始水位」出发，回撤才不会把窗口前的攒盈算进来
    peak = balance
    peak_high = balance
    max_dd = 0.0
    max_dd_pct = 0.0
    max_dd_at = 0
    max_dd_peak = 0.0
    max_dd_trough = 0.0
    climax_at = 0
    wipeouts = 0
    series: list[dict] = []

    for ts, items in groups:
        prev = balance
        trade_delta = 0.0
        flow_delta = 0.0
        for amount, kind in items:
            if kind == 1:
                trade_delta += amount
            else:
                flow_delta += amount
        balance += trade_delta + flow_delta

        # 出金不是亏损：把峰值同步下调，避免"取钱"被算成回撤
        if flow_delta < 0:
            peak = max(balance, peak + flow_delta)

        # 负余额保护：券商在穿仓后会把余额抹到 0
        if balance < 0:
            balance = 0.0

        # 只有「交易造成的」清零才算爆仓，出金取空不算
        if trade_delta < 0 and prev > 0 and balance <= 1e-9:
            wipeouts += 1

        if balance > peak:
            peak = balance
            climax_at = ts
        if balance > peak_high:
            peak_high = balance

        dd = peak - balance
        if dd > max_dd:
            max_dd = dd
            max_dd_at = ts
            max_dd_peak = peak
            max_dd_trough = balance
            max_dd_pct = (dd / peak * 100) if peak > 0 else 0.0

        if trade_delta or flow_delta:
            series.append({"ts": ts, "balance": round(balance, 2), "trade": round(trade_delta, 2)})

    return {
        "max_dd": round(max_dd, 2),
        "max_dd_pct": round(min(max_dd_pct, 100.0), 1),
        "peak_balance": round(peak_high, 2),
        "dd_peak": round(max_dd_peak, 2),
        "trough_balance": round(max_dd_trough, 2),
        "dd_at": max_dd_at,
        "climax_at": climax_at,
        "final_balance": round(balance, 2),
        "wipeouts": wipeouts,
        "series": series,
    }


def compute(
    trades: list[dict],
    account: dict | None = None,
    deposits: float = 0.0,
    flows: list[dict] | None = None,
    curve_seed: float | None = None,
) -> dict:
    """把一组已平仓交易汇总成面板用的统计。

    ``deposits`` 是**净入金（存量本金）**，同时是收益率的分母和余额曲线的
    兜底起点；``curve_seed`` 只给窗口统计用：窗口开始那一刻的账户余额。
    两者必须分开——窗口的收益率分母仍然是全量净入金，但窗口内余额曲线
    不能从 0 起算，否则回撤和峰值全是假的。
    """
    closed = [t for t in trades if t.get("exit_time")]
    closed.sort(key=lambda t: t["exit_time"])
    # 逐笔真实点差按账户隔离存；离线回看历史账户时 account 里带的 login
    # 才是正确键，不能让它回落到「当前登录账户」。
    login = (account or {}).get("login")

    if not closed:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return {
            "empty": True,
            "count": 0,
            "note": "账本里还没有已平仓的交易",
            "deposits": round(deposits, 2),
            "return_pct": None,
            "today": _today_payload(None, today, deposits),
            "cost": cost_summary([], login=login),
            "daily": [],
            "by_symbol": [],
            "by_direction": [],
            "by_weekday": [],
            "by_hour": [],
            "by_reason": [],
            "equity": [],
        }

    wins = [t for t in closed if t["profit"] > 0]
    losses = [t for t in closed if t["profit"] < 0]
    flats = [t for t in closed if t["profit"] == 0]

    gross_win = sum(t["profit"] for t in wins)
    gross_loss = abs(sum(t["profit"] for t in losses))
    net = gross_win - gross_loss

    avg_win = gross_win / len(wins) if wins else 0.0
    avg_loss = gross_loss / len(losses) if losses else 0.0
    risk_unit = avg_loss or 1e-9

    # ---- 累计交易盈亏（不含出入金，用于曲线展示）----
    equity = []
    cum = 0.0
    for t in closed:
        cum += t["profit"]
        equity.append({"ts": t["exit_time"], "cum": round(cum, 2), "profit": t["profit"]})

    # ---- 真实回撤：基于账户余额曲线 ----
    # 全账户：种子 = 净入金（无流水明细时视作交易开始前一次到账）；
    # 窗口：种子 = 窗口开始时的余额，由 window_stats 从全量曲线量出来。
    curve = build_balance_curve(closed, flows, deposits, start_balance=curve_seed)

    # ---- 连续盈亏 ----
    max_win_streak = max_loss_streak = cur_w = cur_l = 0
    for t in closed:
        if t["profit"] > 0:
            cur_w += 1
            cur_l = 0
        elif t["profit"] < 0:
            cur_l += 1
            cur_w = 0
        else:
            cur_w = cur_l = 0
        max_win_streak = max(max_win_streak, cur_w)
        max_loss_streak = max(max_loss_streak, cur_l)

    # ---- 持仓时长 ----
    holds = [(t["exit_time"] - t["entry_time"]) / 60 for t in closed]
    holds.sort()

    # ---- 分组 ----
    def group(key_fn, label_fn=None):
        bucket: dict = defaultdict(list)
        for t in closed:
            bucket[key_fn(t)].append(t)
        rows = []
        for k, items in bucket.items():
            w = [x for x in items if x["profit"] > 0]
            gw = sum(x["profit"] for x in items if x["profit"] > 0)
            gl = abs(sum(x["profit"] for x in items if x["profit"] < 0))
            rows.append(
                {
                    "key": label_fn(k) if label_fn else k,
                    "trades": len(items),
                    "wins": len(w),
                    "win_rate": round(len(w) / len(items) * 100, 1),
                    "net": round(sum(x["profit"] for x in items), 2),
                    "pf": round(gw / gl, 2) if gl > 0 else None,
                }
            )
        return sorted(rows, key=lambda r: r["net"], reverse=True)

    by_symbol = group(lambda t: t["symbol"])
    by_direction = group(lambda t: "多" if t["direction"] > 0 else "空")
    by_weekday = group(lambda t: _weekday(t["entry_time"]), lambda k: WEEKDAY_CN[k])
    by_hour = group(lambda t: _hour(t["entry_time"]), lambda k: f"{k:02d}:00")
    by_reason = group(lambda t: t.get("close_reason") or "manual", _reason_cn)

    # ---- 逐日 ----
    # 每天多给一份「程序/手工」拆分（2026-11-25）：这张图原来只有合计，17 天
    # +509.30 看着像系统的成绩，按开仓 magic 拆开才发现程序只占 +26.80、其余
    # 全是手工单。归属看开仓 deal（人工平掉程序仓时平仓 deal magic=0）。
    day_map: dict[str, dict] = {}
    for t in closed:
        d = _day(t["exit_time"])
        row = day_map.setdefault(d, {"date": d, "trades": 0, "wins": 0, "profit": 0.0,
                                     "volume": 0.0, "ai": 0.0, "manual": 0.0,
                                     "trades_ai": 0, "trades_manual": 0})
        is_ai = bool(t.get("magic"))
        row["trades"] += 1
        row["wins"] += 1 if t["profit"] > 0 else 0
        row["profit"] = round(row["profit"] + t["profit"], 2)
        row["volume"] = round(row["volume"] + (t.get("volume_closed") or t["volume"]), 4)
        row["ai" if is_ai else "manual"] = round(row["ai" if is_ai else "manual"] + t["profit"], 2)
        row["trades_ai" if is_ai else "trades_manual"] += 1
    daily = [day_map[k] for k in sorted(day_map)]
    for row in daily:
        row["win_rate"] = round(row["wins"] / row["trades"] * 100, 1) if row["trades"] else 0.0

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today_row = day_map.get(today)
    active_days = len(daily)
    span_days = (
        (closed[-1]["exit_time"] - closed[0]["entry_time"]) / 86400 if len(closed) > 1 else 1.0
    )

    return {
        "empty": False,
        "count": len(closed),
        "open_count": len([t for t in trades if not t.get("exit_time")]),
        "net": round(net, 2),
        "gross_win": round(gross_win, 2),
        "gross_loss": round(-gross_loss, 2),
        "win_rate": round(len(wins) / len(closed) * 100, 1),
        "wins": len(wins),
        "losses": len(losses),
        "flats": len(flats),
        "pf": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "avg_win": round(avg_win, 2),
        "avg_loss": round(-avg_loss, 2),
        "expectancy": round(net / len(closed), 2),
        "expectancy_r": round((net / len(closed)) / risk_unit, 3) if avg_loss else None,
        "risk_reward": round(avg_win / avg_loss, 2) if avg_loss else None,
        "max_dd": curve["max_dd"],
        "max_dd_pct": curve["max_dd_pct"],
        "peak_balance": curve["peak_balance"],
        "dd_peak": curve["dd_peak"],
        "trough_balance": curve["trough_balance"],
        "dd_at": curve["dd_at"],
        "wipeouts": curve["wipeouts"],
        "balance_curve": curve["series"],
        "max_win_streak": max_win_streak,
        "max_loss_streak": max_loss_streak,
        "risk_unit": round(avg_loss, 4) if avg_loss else None,
        "cur_streak": cur_w if cur_w else -cur_l,
        "hold_median_min": round(statistics.median(holds), 1) if holds else None,
        "hold_max_min": round(holds[-1], 1) if holds else None,
        "first_trade": closed[0]["entry_time"],
        "last_trade": closed[-1]["exit_time"],
        "active_days": active_days,
        "span_days": round(span_days, 1),
        # 频率按「有交易的天」算：span_days 把没开单的日子也算进分母，
        # 隔几天打一次的人会被算成「低频」，跟实际状态不符。
        "trades_per_day": round(len(closed) / max(active_days, 1), 2),
        "today": _today_payload(today_row, today, deposits),
        "deposits": round(deposits, 2),
        # 收益率口径统一走 _roi：今日和累计、后端和前端都别自己再除一次。
        "return_pct": _roi(net, deposits),
        "account": account,
        # 点差优先按逐笔实测补算（账本 profit 不含点差），没记录的历史单
        # 才回落规格表；不补就等于成本记 0
        "cost": cost_summary(closed, login=login),
        "daily": daily,
        "equity": equity,
        "by_symbol": by_symbol,
        "by_direction": by_direction,
        "by_weekday": by_weekday,
        "by_hour": by_hour,
        "by_reason": by_reason,
        "best": max(closed, key=lambda t: t["profit"]),
        "worst": min(closed, key=lambda t: t["profit"]),
    }


# ---------------------------------------------------------------- 时间范围
# 面板上的「时间范围」只换**分子**（窗口内盈亏），分母永远是净入金这个存量
# 本金。所以 7 天窗口和 30 天窗口读出的百分比可以直接比较，不会像"占当期
# 余额"那样随出入金漂移。
RANGE_LABELS = {
    "session": "本场", "today": "今日", "7d": "7 天", "30d": "30 天", "all": "全部",
}
RANGE_ORDER = ("session", "today", "7d", "30d", "all")


def range_since(key: str, trades: list[dict], sessions: list[dict] | None = None,
                now: float | None = None) -> tuple[int, str]:
    """（窗口起点 epoch 秒, 中文名）。未知 key 一律退回全部，不抛错。"""
    if key not in RANGE_LABELS:
        key = "all"
    now = float(now if now is not None else datetime.now(timezone.utc).timestamp())
    if key == "today":
        d = datetime.fromtimestamp(now, timezone.utc)
        since = datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()
    elif key == "7d":
        since = now - 7 * 86400
    elif key == "30d":
        since = now - 30 * 86400
    elif key == "session":
        # sessions 是**倒序**（最近一场在前），切场口径见 live/sessions.py：
        # 上一笔平仓到下一笔开仓超过 30 分钟断场。没有场次数据时退回按
        # 最后一笔平仓前 30 分钟取，不假装精确。
        ss = sessions or []
        if ss and ss[0].get("start"):
            since = float(ss[0]["start"])
        else:
            ends = sorted(int(t["exit_time"]) for t in trades if t.get("exit_time"))
            since = float(ends[-1] - 1800) if ends else 0.0
    else:
        since = 0.0
    return int(since), RANGE_LABELS[key]


def opening_balance(trades: list[dict], flows: list[dict] | None,
                    deposits: float, since: int) -> float:
    """窗口开始那一刻的账户余额：全量余额曲线里 since 之前最后一个点。

    窗口内回撤必须以这个数为水位起点。从 0 起算会把窗口前攒下的盈利全
    算成"窗口内涨上去又跌回来"，回撤百分比凭空放大。
    """
    if since <= 0:
        return 0.0
    curve = build_balance_curve([t for t in trades if t.get("exit_time")],
                               flows, deposits)
    before = [p["balance"] for p in curve["series"] if p["ts"] < since]
    return float(before[-1]) if before else 0.0


def window_stats(trades: list[dict], account: dict | None = None,
                 deposits: float = 0.0, flows: list[dict] | None = None,
                 key: str = "all", sessions: list[dict] | None = None,
                 now: float | None = None) -> dict:
    """面板时间范围选择器的数据源。

    刻意不自己算指标：过滤完交易与流水后交给 compute，保证窗口与全账户的
    胜率/PF/回撤/成本/分组**逐字段同源**。只额外挂窗口边界信息。
    """
    since, label = range_since(key, trades, sessions, now)
    if key == "all" or since <= 0:
        out = compute(trades, account, deposits, flows)
        out.update({"range": "all", "label": label, "since": 0,
                    "opening_balance": 0.0})
        return out
    wtrades = [t for t in trades
               if t.get("exit_time") and int(t["exit_time"]) >= since]
    wflows = [f for f in (flows or []) if int(f["time"]) >= since]
    seed = opening_balance(trades, flows, deposits, since)
    out = compute(wtrades, account, deposits, wflows, curve_seed=seed)
    out.update({"range": key, "label": label, "since": since,
                "opening_balance": round(seed, 2)})
    return out


def _reason_cn(k: str) -> str:
    return {
        "tp": "止盈",
        "sl": "止损",
        "stop_out": "强制平仓",
        "close_by": "对冲平仓",
        "manual": "手动平仓",
        "open": "未平仓",
    }.get(k, k)


def risk_flags(stats: dict) -> list[dict]:
    """把统计里明显危险的地方标出来。不依赖 LLM，纯规则，确保每次都跑。"""
    flags: list[dict] = []
    if stats.get("empty"):
        return flags

    acct = stats.get("account") or {}
    balance = acct.get("balance") or 0
    deposits = stats.get("deposits") or 0

    if deposits > 0 and balance > 0 and balance < deposits * 0.3:
        flags.append(
            {
                "level": "high",
                "title": "本金已亏损超过 70%",
                "detail": f"净入金 {deposits:.2f}，当前余额 {balance:.2f}，剩余 {balance / deposits * 100:.1f}%。",
            }
        )

    pf = stats.get("pf")
    if pf is not None and pf < 1:
        flags.append(
            {
                "level": "high",
                "title": f"盈利因子 {pf} < 1",
                "detail": f"总盈利 {stats['gross_win']} 小于总亏损 {stats['gross_loss']}，长期必亏。",
            }
        )
    elif pf is not None and pf < 1.3:
        flags.append(
            {
                "level": "mid",
                "title": f"盈利因子 {pf} 偏低",
                "detail": "低于 1.3 意味着扣掉滑点和隔夜费后大概率转负。",
            }
        )

    if stats.get("max_loss_streak", 0) >= 5:
        flags.append(
            {
                "level": "mid",
                "title": f"最长连亏 {stats['max_loss_streak']} 笔",
                "detail": "连亏 5 笔以上通常意味着策略在某个行情阶段失效，而不是运气差。",
            }
        )

    hold = stats.get("hold_median_min")
    if hold is not None and hold < 10 and stats.get("count", 0) >= 20:
        # 成本必须按本账户真实成交（品种规格 + 实际手数）算，
        # 以前这里写死「240 points 的黄金、2.4 USD/0.1 手」，
        # 换个手数或品种就报错十倍，还当成结论印在面板上。
        c = stats.get("cost") or {}
        if c.get("spread_unknown"):
            detail = (
                f"持仓中位数只有 {hold} 分钟；{c.get('unknown_trades', 0)} 笔"
                "既无逐笔实测点差、也无品种规格，成本未计入，先补数据再判断。"
            )
        elif c.get("cost_pct") is not None:
            detail = (
                f"{stats.get('count', 0)} 笔合计成本 {c['total_usd']:.2f} USD"
                f"（点差 {c['spread_usd']:.2f} + 费用 {c['fee_usd']:.2f}），"
                f"占毛盈亏规模 {c['cost_pct']}%，平均每笔 {c['per_trade_usd']:.2f} USD。"
                "持仓越短，这笔成本越难被单笔盈亏覆盖。"
            )
        else:
            detail = (
                f"持仓中位数只有 {hold} 分钟；全部交易盈亏为 0，"
                "摊不出成本占比。"
            )
        flags.append(
            {
                "level": "mid",
                "title": f"持仓中位数只有 {hold} 分钟",
                "detail": detail,
            }
        )

    so = next((r for r in stats.get("by_reason", []) if r["key"] == "强制平仓"), None)
    wipes = stats.get("wipeouts") or 0
    if wipes > 0:
        flags.append(
            {
                "level": "high",
                "title": f"账户被清零 {wipes} 次",
                "detail": (
                    f"余额曾 {wipes} 次跌到 0（负余额保护抹平）。峰值余额 {stats.get('peak_balance')}，"
                    f"最大回撤 {stats.get('max_dd')}（占峰值 {stats.get('max_dd_pct')}%）。"
                    "这种情况下已经不是策略问题，是仓位管理与账户规模不匹配。"
                ),
            }
        )
    elif so and so["trades"] > 0:
        flags.append(
            {
                "level": "high",
                "title": f"出现 {so['trades']} 次强制平仓（爆仓）",
                "detail": f"这部分合计 {so['net']}。说明仓位管理已经失效，不是策略问题而是资金问题。",
            }
        )

    if acct.get("margin_level") and 0 < acct["margin_level"] < 200:
        flags.append(
            {
                "level": "high",
                "title": f"保证金水平仅 {acct['margin_level']:.0f}%",
                "detail": "低于 200% 已进入危险区，一次反向跳空就可能被强平。",
            }
        )

    if not flags:
        flags.append({"level": "ok", "title": "未触发风险规则", "detail": "当前统计没有命中硬性风险阈值。"})
    return flags
