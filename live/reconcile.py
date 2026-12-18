"""口径对账：把复盘台那个总盈亏拆成看得懂的构成，并说明三套口径为何对不上。

为什么单独一个模块
------------------
面板上有三个「盈亏」，来自三套互不等价的数据：

  1. 复盘台 KPI / 账户条 / 曲线：`live/journal.py::build_trades` 从券商 deal
     重建，**magic=0 的手工单和程序单混在一起**。这是本模块要拆解的对象。
  2. AI 做单战绩：`live/storage.py` 的 state + 流水，只认 `kind="close"`，
     也就是 AI 线程自己下的单，手工单不进。
  3. 复盘页：券商账本口径（`journal.load_ledger`），按场上限截断，笔数与
     逐笔表和第 1 套天然对不上——这是刻意的，不是数据错误。

以前三个数字各摆一处、谁也不解释谁。用户手动做单多，复盘台那个 +17.7%
读起来像"这套系统赚的"，实际绝大部分来自手工单。所以这里只做两件事：
把总盈亏**拆开**，再把差额**说清楚**。绝不为了"对得上"去改任何一套口径。

  另有一条不能含糊的：账本 `profit` 不含点差（点差做进成交价里），成本由
  `live/cost.py` 优先按 `live/spreads.py` 的逐笔实测点差补算，没程序记录的
  历史单与手工单才回落规格表。所以成本**另列**，不参与加总，硬减进去
  凑不平反而是假账。构成卡另给逐笔明细，回答「这个数是实测还是估的」。
"""

from __future__ import annotations

from live import spreads
from live.cost import cost_summary
from live.storage import load_state


def _part(rows: list[dict]) -> dict:
    net = round(sum(float(t.get("profit") or 0.0) for t in rows), 2)
    wins = sum(1 for t in rows if float(t.get("profit") or 0.0) > 0)
    return {"trades": len(rows), "net": net, "wins": wins}


def build(info: dict, stats: dict, login: int | str | None = None) -> dict:
    """`/api/live` 用。只读，不写任何文件，不碰运行态。

    返回的是**全账户口径**（不随面板的时间范围变）：它回答的是"这三套数字
    各自包含谁"，窗口内的波动该由 `live.stats.window_stats` 负责。
    """
    trades = info.get("trades") or []
    closed = [t for t in trades if t.get("exit_time")]
    ai = [t for t in closed if t.get("magic")]
    manual = [t for t in closed if not t.get("magic")]

    ledger = _part(closed)
    prog = _part(ai)
    hand = _part(manual)
    cost = stats.get("cost") or cost_summary(closed, login=login)

    # 程序账本：只读 state 的累计计数器，不扫流水（面板每 3 秒要一次）
    state = load_state(login)
    program = {
        "closed": int(state.get("closed") or 0),
        "wins": int(state.get("wins") or 0),
        "pnl": round(float(state.get("pnl") or 0.0), 2),
    }

    top = sorted(closed, key=lambda t: float(t.get("profit") or 0.0), reverse=True)[:3]
    top_rows = [
        {
            "position_id": t.get("position_id"),
            "symbol": t.get("symbol"),
            "profit": round(float(t.get("profit") or 0.0), 2),
            "exit_time": t.get("exit_time"),
            "origin": "程序" if t.get("magic") else "手工",
        }
        for t in top
    ]
    # 前 3 笔占窗口总盈亏的比例。总盈亏为 0 或为负时不给这个比例——
    # 拿负分母算"贡献率"会印出吓人的大数，那是算术不是结论。
    top_sum = round(sum(r["profit"] for r in top_rows), 2)
    share = round(top_sum / ledger["net"] * 100, 1) if ledger["net"] > 0 else None

    gap = ledger["trades"] - program["closed"]
    return {
        "ledger": ledger,
        "program_ledger": prog,       # 券商账本里 magic≠0 的那部分
        "manual_ledger": hand,        # 券商账本里 magic=0 的那部分
        "cost": {
            "total_usd": cost.get("total_usd"),
            "spread_usd": cost.get("spread_usd"),
            "fee_usd": cost.get("fee_usd"),
            "spread_unknown": bool(cost.get("spread_unknown")),
            "spread_source": cost.get("spread_source"),
            "measured_trades": cost.get("measured_trades"),
            "partial_trades": cost.get("partial_trades"),
            "estimated_trades": cost.get("estimated_trades"),
            "unknown_trades": cost.get("unknown_trades"),
            "measured_usd": cost.get("measured_usd"),
            "estimated_usd": cost.get("estimated_usd"),
            # 逐笔下钻：只读，最多 100 笔，最近平仓的在前
            "breakdown": spreads.breakdown(closed, login),
        },
        "program": program,
        "gap": {"trades": gap},
        "top": top_rows,
        "top_sum": top_sum,
        "top_share": share,
        "notes": [
            "复盘台盈亏 = 券商账本按成交重建，含程序单与手工单；AI 做单战绩只记 AI 线程自己下的单。",
            "笔数对不上是口径不同，不是账本缺数据：券商账本按 position_id 合并成交，程序账本按平仓行计数。",
            "点差优先按开/平仓逐笔实测补算，没程序记录的历史单与手工单回落规格表；账本 profit 不含它，所以成本另列、不参与加总。",
            "收益率分母固定为净入金（存量本金），不随上方时间范围变化。",
        ],
    }
