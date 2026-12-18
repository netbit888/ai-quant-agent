"""成本核算：逐笔真实点差 + 佣金 + 库存费。

为什么要有这个模块
------------------
MT5 账本里的 `profit` **不含点差**——点差是做进成交价里的，所以逐笔盈亏
看起来比真实好。不把点差补回来的话，「持仓 1.9 分钟、每笔赚 1.5」这种
数字会让人误以为策略有边际，实际上 0.01 手黄金每笔光点差就 0.24 USD。

2026-12-18 起优先用 `live/spreads.py` 的**逐笔实测点差**（开/平仓那一刻
的 bid/ask），像币安逐笔手续费那样可查可下钻；没有程序记录的历史单与
手工单才回落 `backtest/symbols.py` 的实测规格表中位数，并标 `estimated`。
两条路共用 `spread_cost_usd` 的同一个公式（points × point × volume ×
contract ÷ quote_rate），只换点数，所以实盘、回测、估算三套口径可比。

规格表里没有的品种返回 None 并标记 `spread_unknown`——没数据不等于没成本，
绝不记 0。

佣金/库存费带符号处理：负数 = 成本，正数 = 收入。当前账户的券商是
**免库存费**（swap 恒为 0）且无佣金，所以 fee_usd 一直是 0，成本就等于点差；
但换到收费平台或持仓过夜的账户，这条逻辑必须成立，不能把收入算成成本。
"""

from __future__ import annotations

from live import spreads


def cost_summary(rows: list[dict], login: int | str | None = None) -> dict:
    """一组交易的汇总成本。rows 可以是窗口内的，也可以是全账户的。

    `login` 决定读哪个账户的逐笔点差账本；不传走当前账户。
    离线回看历史账户必须显式传，否则会拿当前登录账户的点差去算别人的单。

    fee_usd 是**净**费用，带符号：佣金/库存费为负（成本）时是正数，
    拿到正库存费（收入）时会变小甚至为负。total_usd = 点差 + 净费用。
    """
    index = spreads.load(login)
    spread = 0.0
    fee = 0.0
    spread_unknown = False
    symbols: set[str] = set()
    counts = {"measured": 0, "partial": 0, "estimated": 0, "unknown": 0}
    by_source = {"measured": 0.0, "partial": 0.0, "estimated": 0.0, "unknown": 0.0}
    for t in rows:
        sym = t.get("symbol") or ""
        if sym:
            symbols.add(sym)
        # 部分平仓时只结算了 volume_closed，点差也只该按这部分算一次
        c = spreads.trade_cost(t, index)
        counts[c["source"]] += 1
        if c["usd"] is None:
            spread_unknown = True
        else:
            spread += c["usd"]
            by_source[c["source"]] += c["usd"]
        # 佣金/库存费带符号累加：负数 = 成本，正数 = 收入（隔夜利息可能为正是收入）。
        # 以前用 abs() 会把收入也算成成本，持仓跨结算日时成本被高估。
        fee -= float(t.get("commission") or 0.0) + float(t.get("swap") or 0.0)

    total = spread + fee
    # 毛盈亏规模：|总盈利| + |总亏损|，等价于逐笔 |profit| 求和
    gross_abs = sum(abs(t.get("profit") or 0.0) for t in rows)
    n = len(rows)
    measured_n = counts["measured"] + counts["partial"]
    if counts["estimated"] or counts["unknown"]:
        source = "mixed" if measured_n else ("unknown" if not counts["estimated"] else "estimated")
    else:
        source = "measured" if measured_n else "none"
    return {
        "spread_usd": round(spread, 2),
        "fee_usd": round(fee, 2),
        "total_usd": round(total, 2),
        "per_trade_usd": round(total / n, 2) if n else 0.0,
        "gross_abs": round(gross_abs, 2),
        "cost_pct": round(total / gross_abs * 100, 1) if gross_abs > 0 else None,
        "spread_unknown": spread_unknown,
        "symbols": sorted(symbols),
        # 来源构成：面板要能回答「这个数是实测还是估的」，不能只给一个总数。
        "spread_source": source,
        "measured_trades": counts["measured"],
        "partial_trades": counts["partial"],
        "estimated_trades": counts["estimated"],
        "unknown_trades": counts["unknown"],
        "measured_usd": round(by_source["measured"] + by_source["partial"], 2),
        "estimated_usd": round(by_source["estimated"], 2),
    }
