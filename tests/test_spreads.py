"""逐笔真实点差：币安式「每笔成本可查」，且不改账本口径。

守四条：
1. 只换点数、不换公式——实测与规格估算必须同量纲，否则两张表没法比；
2. 开/平仓各付半边，只测到一边标 partial，绝不拿别的单来填；
3. 没有程序记录的历史单与手工单回落估算，算不出标 unknown，**绝不记 0**；
4. 三条平仓路径都接上采点，面板能逐笔下钻。
"""
from __future__ import annotations

import unittest
from pathlib import Path

from tests._autotrade_base import NOW, TempLedger, install_missing_stubs

install_missing_stubs()

from backtest.symbols import spread_cost_usd  # noqa: E402
from live import autotrade, reconcile, spreads, uiparts  # noqa: E402
from live.cost import cost_summary  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SYMBOL = "XAUUSDm"          # point=0.001, contract=100, 规格表 spread=240


def _trade(pid, *, vol=0.01, profit=1.0, commission=0.0, swap=0.0,
           symbol=SYMBOL, exit_time=NOW, vol_closed=None):
    return {
        "position_id": pid, "symbol": symbol, "direction": 1,
        "volume": vol, "volume_closed": vol_closed if vol_closed is not None else vol,
        "entry_time": exit_time - 120, "entry_price": 4000.0,
        "exit_time": exit_time, "exit_price": 4000.2,
        "profit": profit, "gross": profit, "commission": commission, "swap": swap,
        "comment": "", "close_reason": "tp", "magic": 20261022,
    }


def _record_pair(ticket, *, open_pts=200.0, close_pts=240.0, login="999"):
    """按点差点数造一组开/平仓报价（bid 固定 4000）。"""
    point = 0.001
    spreads.record("open", ticket, 4000.0, 4000.0 + open_pts * point,
                   SYMBOL, ts=NOW - 120, login=login)
    spreads.record("close", ticket, 4000.0, 4000.0 + close_pts * point,
                   SYMBOL, ts=NOW, login=login)


class TestFormulaUnchanged(TempLedger):
    def test_default_points_matches_spec_table(self):
        self.assertAlmostEqual(spread_cost_usd(SYMBOL, 0.01), 0.24, places=6)

    def test_points_only_replaces_the_spread_number(self):
        # 200/240 = 5/6，成本必须按同一比例缩，量纲不许变
        self.assertAlmostEqual(spread_cost_usd(SYMBOL, 0.01, points=200), 0.20, places=6)
        self.assertAlmostEqual(spread_cost_usd(SYMBOL, 0.02, points=200), 0.40, places=6)

    def test_bad_points_or_unknown_symbol_return_none(self):
        self.assertIsNone(spread_cost_usd(SYMBOL, 0.01, points=0))
        self.assertIsNone(spread_cost_usd("FOOm", 0.01, points=200))
        self.assertIsNone(spread_cost_usd("FOOm", 0.01))


class TestRecordAndLoad(TempLedger):
    def test_record_writes_two_rows_and_indexes_by_ticket(self):
        _record_pair(101)
        idx = spreads.load("999")
        self.assertEqual(set(idx[101]), {"open", "close"})
        self.assertEqual(idx[101]["open"]["spread_pts"], 200.0)
        self.assertEqual(idx[101]["close"]["spread_pts"], 240.0)
        self.assertEqual(len(spreads._read_rows("999")), 2)

    def test_duplicate_ticket_kind_writes_once(self):
        _record_pair(101)
        _record_pair(101, open_pts=999.0)
        self.assertEqual(len(spreads._read_rows("999")), 2)
        self.assertEqual(spreads.load("999")[101]["open"]["spread_pts"], 200.0)

    def test_paper_and_invalid_quotes_are_rejected(self):
        self.assertIsNone(spreads.record("open", 1, 4000, 4000.24, SYMBOL,
                                         login="999", dry_run=True))
        self.assertIsNone(spreads.record("open", -1, 4000, 4000.24, SYMBOL, login="999"))
        self.assertIsNone(spreads.record("open", 2, 4000.24, 4000.0, SYMBOL, login="999"))
        self.assertIsNone(spreads.record("hold", 3, 4000, 4000.24, SYMBOL, login="999"))
        self.assertEqual(spreads._read_rows("999"), [])

    def test_accounts_are_isolated(self):
        _record_pair(101, login="999")
        _record_pair(101, open_pts=800.0, close_pts=800.0, login="888")
        self.assertEqual(spreads.load("999")[101]["open"]["spread_pts"], 200.0)
        self.assertEqual(spreads.load("888")[101]["open"]["spread_pts"], 800.0)


class TestMeasuredPoints(TempLedger):
    def test_two_sides_average_into_a_round_trip(self):
        _record_pair(101, open_pts=200.0, close_pts=240.0)
        pts, how = spreads.measured_points(_trade(101), spreads.load("999"))
        self.assertEqual(how, "measured")
        self.assertAlmostEqual(pts, 220.0, places=6)

    def test_one_side_is_partial_not_borrowed(self):
        spreads.record("open", 102, 4000.0, 4000.30, SYMBOL, login="999")
        pts, how = spreads.measured_points(_trade(102), spreads.load("999"))
        self.assertEqual(how, "partial")
        self.assertEqual(pts, 300.0)
        pts2, how2 = spreads.measured_points(_trade(999), spreads.load("999"))
        self.assertEqual((pts2, how2), (None, "missing"))


class TestCostSummary(TempLedger):
    def test_measured_replaces_estimate(self):
        _record_pair(101, open_pts=200.0, close_pts=240.0)   # 均值 220 → 0.22
        c = cost_summary([_trade(101)], login="999")
        self.assertAlmostEqual(c["spread_usd"], 0.22, places=2)
        self.assertEqual(c["spread_source"], "measured")
        self.assertEqual(c["measured_trades"], 1)
        self.assertEqual(c["estimated_trades"], 0)
        self.assertFalse(c["spread_unknown"])

    def test_mixed_and_source_counts(self):
        _record_pair(101)
        c = cost_summary([_trade(101), _trade(202)], login="999")
        self.assertEqual(c["spread_source"], "mixed")
        self.assertEqual(c["measured_trades"], 1)
        self.assertEqual(c["estimated_trades"], 1)
        self.assertAlmostEqual(c["total_usd"], 0.46, places=2)
        self.assertAlmostEqual(c["estimated_usd"], 0.24, places=2)

    def test_no_record_falls_back_to_spec_estimate(self):
        c = cost_summary([_trade(303)], login="999")
        self.assertAlmostEqual(c["spread_usd"], 0.24, places=2)
        self.assertEqual(c["spread_source"], "estimated")

    def test_unknown_is_flagged_never_zero(self):
        spreads.record("open", 404, 4000.0, 4000.20, "FOOm", login="999")
        spreads.record("close", 404, 4000.0, 4000.20, "FOOm", login="999")
        c = cost_summary([_trade(404, symbol="FOOm")], login="999")
        self.assertEqual(c["spread_usd"], 0.0)
        self.assertEqual(c["unknown_trades"], 1)
        self.assertTrue(c["spread_unknown"])
        self.assertEqual(c["spread_source"], "unknown")

    def test_partial_close_only_pays_for_settled_volume(self):
        _record_pair(101, open_pts=200.0, close_pts=200.0)
        t = _trade(101, vol=0.02, vol_closed=0.01)
        c = cost_summary([t], login="999")
        self.assertAlmostEqual(c["spread_usd"], 0.20, places=2)

    def test_fees_keep_signs_and_cost_stays_separate(self):
        _record_pair(101)
        c = cost_summary([_trade(101, commission=-0.1, swap=0.05)], login="999")
        self.assertAlmostEqual(c["fee_usd"], 0.05, places=2)
        self.assertAlmostEqual(c["total_usd"], 0.27, places=2)
        self.assertEqual(c["gross_abs"], 1.0)

    def test_empty_rows_shape(self):
        c = cost_summary([], login="999")
        self.assertEqual(c["spread_source"], "none")
        self.assertEqual(c["total_usd"], 0.0)


class TestBreakdown(TempLedger):
    def test_rows_are_recent_first_and_carry_source(self):
        _record_pair(101)
        rows = spreads.breakdown([_trade(101, exit_time=NOW - 10),
                                 _trade(202, exit_time=NOW)], login="999")
        self.assertEqual([r["position_id"] for r in rows], [202, 101])
        self.assertEqual(rows[0]["source"], "estimated")
        self.assertEqual(rows[1]["source"], "measured")
        self.assertEqual(rows[1]["open_pts"], 200.0)
        self.assertEqual(rows[1]["close_pts"], 240.0)

    def test_unclosed_trades_are_excluded(self):
        t = _trade(101)
        t["exit_time"] = None
        self.assertEqual(spreads.breakdown([t], login="999"), [])

    def test_reconcile_exposes_breakdown(self):
        _record_pair(101)
        info = {"trades": [_trade(101)]}
        stats = {"cost": cost_summary([_trade(101)], login="999")}
        r = reconcile.build(info, stats, login="999")
        self.assertEqual(len(r["cost"]["breakdown"]), 1)
        self.assertEqual(r["cost"]["breakdown"][0]["source"], "measured")
        self.assertEqual(r["cost"]["spread_source"], "measured")


class TestWiring(TempLedger):
    def test_book_close_records_close_quote(self):
        state = autotrade._empty_state()
        pos = {"ticket": 77, "direction": 1, "opened_at": NOW - 90,
               "dry_run": False, "plan": "trend", "atr": 1.2}
        autotrade._book_close(state, pos, 1.5, NOW, source="llm", reason="平",
                              bid=4000.0, ask=4000.24, symbol=SYMBOL, login="999")
        self.assertEqual(spreads.load("999")[77]["close"]["spread_pts"], 240.0)

    def test_three_close_paths_pass_quotes(self):
        src = (ROOT / "live" / "autotrade.py").read_text(encoding="utf-8")
        parts = src.split("_book_close(state, pos, pnl, now")[1:]
        self.assertEqual(len(parts), 3)
        for p in parts:
            self.assertIn("bid=bid, ask=ask", p[:300])
            self.assertIn("symbol=cfg.symbol, login=login", p[:300])
        self.assertIn('spreads.record("close", pos.get("ticket"), bid, ask, sym', src)
        self.assertIn('spreads.record("open", ticket, bid, ask, cfg.symbol', src)

    def test_ui_parts_wired(self):
        html = uiparts.load_template()
        if isinstance(html, bytes):
            html = html.decode("utf-8")
        self.assertIn('id="recCostDetail"', html)
        self.assertIn('id="recCostRows"', html)
        self.assertIn("openCostBreakdown()", html)
        js = (ROOT / "tools" / "ui" / "js" / "review.js").read_text(encoding="utf-8")
        self.assertIn("function renderCostBreakdown", js)
        self.assertIn("cost.breakdown", js)
        css = (ROOT / "tools" / "ui" / "css" / "reconcile.css").read_text(encoding="utf-8")
        self.assertIn(".rec-cost-detail", css)


if __name__ == "__main__":
    unittest.main()
