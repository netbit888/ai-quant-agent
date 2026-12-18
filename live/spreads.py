"""逐笔真实点差账本：像币安逐笔手续费那样，可查、可下钻、口径不猜。

为什么单独一个文件
------------------
MT5 的 deal 里**没有 bid/ask**，账本 `profit` 也不含点差——券商把点差
做进成交价了。要算「这一笔真实付了多少点差」，只能在**下单与平仓那一刻**
把报价记下来，事后再按 position_id 关联回 `journal.build_trades` 重建的交易。

不放 `autotrade_log.jsonl`：那份流水已经 16.5MB / 20 万行，面板每 3 秒
要一次统计，按 ticket 反查必须全量读；而且流水是决策链复盘用的，混进
成本行会污染所有按 kind 统计的工具（教训库已经被同样的问题咬过一次）。
独立文件只记程序单，几百行，一次读完建索引。

口径与量纲
----------
逐字沿用 `backtest/symbols.py::spread_cost_usd`：
    points × point × volume × contract ÷ quote_rate
只把 `points` 从「规格表中位数」换成「实测点数」，其余一模一样——
实测和估算因此可以放在同一张表里比，不会各算各的。

点数取**开仓与平仓点差的均值**：买入按 ask 成交、卖出按 bid 成交，
一笔往返各付半边点差，所以两次点差的均值正好是完整往返的价距。
只拿到一边时用它补另一边并标 `partial`，绝不拿别的交易的点差来填。

历史数据兼容
------------
本文件上线前的交易、以及手工在终端下的单（magic=0），都没有程序记录。
这些笔回落规格表估算并标 `estimated`；连规格表都没有的标 `unknown`，
**绝不记 0**。成本依旧另列、不参与加总，账本口径与决策链都不动。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from backtest.symbols import spread_cost_usd
from live import paths
from live.units import point as point_of

FILENAME = "spreads.jsonl"

# mtime + size 缓存：面板一轮请求里 cost_summary 会被 stats / quality /
# reconcile 各调一次，没必要读三遍文件。写盘后 size 必变，缓存自然失效。
_CACHE: dict = {"key": None, "index": {}}


def spread_path(login: int | str | None = None) -> Path:
    return paths.account_file(paths.resolve_login(login), FILENAME)


def _read_rows(login: int | str | None = None) -> list[dict]:
    p = spread_path(login)
    if not p.exists():
        return []
    rows: list[dict] = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict) and d.get("ticket") is not None:
                rows.append(d)
    except OSError:
        return []
    return rows


def load(login: int | str | None = None) -> dict[int, dict]:
    """ticket -> {"open": row, "close": row}。只读，不写文件。

    key 用程序流水的 `ticket`（= 开仓 order 号 = MT5 position id），
    与 `journal.build_trades` 的 `position_id` 对齐；`_read_fill_volume`
    也是拿同一个号去 `positions_get` 里认领持仓的，口径已经钉死。
    """
    p = spread_path(login)
    try:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(p), 0, 0)
    if _CACHE["key"] == key:
        return _CACHE["index"]
    index: dict[int, dict] = {}
    for r in _read_rows(login):
        try:
            ticket = int(r["ticket"])
        except (KeyError, TypeError, ValueError):
            continue
        if ticket <= 0:
            continue
        slot = index.setdefault(ticket, {})
        kind = r.get("kind")
        if kind in ("open", "close") and kind not in slot:
            slot[kind] = r
    _CACHE.update(key=key, index=index)
    return index


def record(kind: str, ticket: int | str | None, bid: float, ask: float,
           symbol: str, ts: int | None = None,
           login: int | str | None = None, dry_run: bool = False) -> dict | None:
    """记一次真实报价点差。失败静默返回 None——**绝不带走交易线程**。

    同 (ticket, kind) 只记一次：平仓重试、面板清仓与决策轮抢同一笔时
    不该写两行把成本算双。
    """
    if dry_run or kind not in ("open", "close"):
        return None
    try:
        t = int(ticket)
        b, a = float(bid), float(ask)
    except (TypeError, ValueError):
        return None
    if t <= 0 or b <= 0 or a <= b:
        return None
    p = point_of(symbol)
    if p <= 0:
        return None
    row = {
        "ts": int(ts if ts is not None else time.time()),
        "kind": kind,
        "ticket": t,
        "symbol": str(symbol),
        "bid": b,
        "ask": a,
        "spread_pts": round((a - b) / p, 2),
        "point": p,
    }
    try:
        path = spread_path(login)
        # 去重在读到的索引上判，不额外引入锁：记录只由同一个做单线程追加，
        # 而 load 的缓存会在写盘后因 size 变化失效。
        if kind in load(login).get(t, {}):
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        _CACHE["key"] = None
    except (OSError, ValueError):
        return None
    return row


def measured_points(trade: dict, index: dict[int, dict]) -> tuple[float | None, str]:
    """这一笔的实测往返点差点数 + 完整度（measured / partial / missing）。"""
    try:
        ticket = int(trade.get("position_id") or 0)
    except (TypeError, ValueError):
        return None, "missing"
    rec = index.get(ticket) or {}
    o, c = rec.get("open"), rec.get("close")
    if not o and not c:
        return None, "missing"
    pts = [float(r["spread_pts"]) for r in (o, c)
           if r and float(r.get("spread_pts") or 0) > 0]
    if not pts:
        return None, "missing"
    return sum(pts) / len(pts), ("measured" if len(pts) == 2 else "partial")


def trade_cost(trade: dict, index: dict[int, dict]) -> dict:
    """单笔成本明细。usd 为 None 表示算不出，调用方必须标 unknown 而不是记 0。

    返回的 `source`：measured（开平仓都实测）/ partial（只测到一边，另一边
    用同一笔补）/ estimated（回落规格表）/ unknown（连规格表都没有）。
    """
    sym = trade.get("symbol") or ""
    vol = float(trade.get("volume_closed") or trade.get("volume") or 0.0)
    price = trade.get("entry_price")
    pts, completeness = measured_points(trade, index)
    source = completeness if completeness != "missing" else "estimated"
    usd = spread_cost_usd(sym, vol, price, points=pts)
    if usd is None:
        source = "unknown"
    rec = {}
    if completeness != "missing":
        try:
            rec = index.get(int(trade.get("position_id") or 0)) or {}
        except (TypeError, ValueError):
            rec = {}
    return {
        "usd": usd,
        "source": source,
        "points": round(pts, 2) if pts is not None else None,
        "open_pts": (rec.get("open") or {}).get("spread_pts"),
        "close_pts": (rec.get("close") or {}).get("spread_pts"),
        "volume": vol,
        "symbol": sym,
    }


def breakdown(rows: list[dict], login: int | str | None = None,
              limit: int = 100) -> list[dict]:
    """面板下钻用：逐笔成本明细，最近平仓的在前。

    只列已平仓交易（成本只在结算那一刻成立），字段精简到能画一张表：
    时间、品种、笔数标识、开/平点差、成本、来源。
    """
    index = load(login)
    closed = [t for t in rows if t.get("exit_time")]
    closed.sort(key=lambda t: t.get("exit_time") or 0, reverse=True)
    out = []
    for t in closed[:max(0, limit)]:
        c = trade_cost(t, index)
        out.append({
            "position_id": t.get("position_id"),
            "symbol": c["symbol"],
            "exit_time": t.get("exit_time"),
            "profit": round(float(t.get("profit") or 0.0), 2),
            "open_pts": c["open_pts"],
            "close_pts": c["close_pts"],
            "points": c["points"],
            "usd": round(c["usd"], 4) if c["usd"] is not None else None,
            "source": c["source"],
        })
    return out
