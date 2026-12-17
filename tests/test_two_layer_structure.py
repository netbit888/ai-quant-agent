"""复盘台两层结构：时间范围 + 口径桥接（2026-12-17）。

第一性约束只有两条，其余都是它们的推论：

1. **时间范围只换分子**：收益率分母恒为净入金（存量本金），窗口收益率
   必须与全账户收益率同口径，否则「7 天 +5.1%」和「累计 +17.7%」没法比。
   窗口内所有指标复用 `compute`，前端不自己重算。
2. **口径桥接只做解释，不改口径**：券商账本、程序账本、复盘页三套数字
   天然对不上。构成卡把总盈亏拆成程序单/手工单并说明差额来源，
   绝不为了"对平"去动任何一套账本，也不把成本减进 profit 里凑数。
"""
from __future__ import annotations

import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests._stubs import install_missing_stubs

install_missing_stubs()

from live import reconcile, uiparts  # noqa: E402
from live.stats import (  # noqa: E402
    RANGE_ORDER, _roi, compute, opening_balance, range_since, window_stats,
)

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "tools" / "ui"
REVIEW_HTML = UI / "html" / "view-review.html"
REVIEW_JS = UI / "js" / "review.js"
RECON_CSS = UI / "css" / "reconcile.css"
DASHBOARD = ROOT / "tools" / "dashboard.py"
STATS_PY = ROOT / "live" / "stats.py"
RECON_PY = ROOT / "live" / "reconcile.py"

NOW = 1797519704          # 2026-12-17 附近，固定时间戳让断言可复现


def _trade(pid, profit, exit_time, magic=0):
    return {
        "position_id": pid, "symbol": "XAUUSDc", "direction": 1, "volume": 0.01,
        "magic": magic, "entry_time": exit_time - 600, "entry_price": 4000.0,
        "exit_time": exit_time, "exit_price": 4000.0,
        "profit": profit, "gross": profit, "commission": 0.0, "swap": 0.0,
        "comment": "", "close_reason": "manual",
    }


def _sample():
    """三笔：两笔手工大赢 + 一笔程序小赢，跨 40 天。"""
    return [
        _trade(1, 300.0, NOW - 40 * 86400),
        _trade(2, 200.0, NOW - 20 * 86400),
        _trade(3, 20.0, NOW - 3600, magic=20261022),
    ]


class TestRangeBoundary(unittest.TestCase):
    def test_all_orders_are_supported(self):
        self.assertEqual(set(RANGE_ORDER),
                         {"session", "today", "7d", "30d", "all"})

    def test_unknown_key_falls_back_to_all_without_raising(self):
        since, label = range_since("nonsense", _sample(), now=NOW)
        self.assertEqual((since, label), (0, "全部"))

    def test_n_day_windows(self):
        self.assertEqual(range_since("7d", [], now=NOW)[0], int(NOW - 7 * 86400))
        self.assertEqual(range_since("30d", [], now=NOW)[0], int(NOW - 30 * 86400))

    def test_today_is_utc_midnight(self):
        since, label = range_since("today", [], now=NOW)
        d = datetime.fromtimestamp(NOW, timezone.utc)
        self.assertEqual(since, int(datetime(d.year, d.month, d.day,
                                             tzinfo=timezone.utc).timestamp()))
        self.assertEqual(label, "今日")

    def test_session_uses_newest_session_start(self):
        # sessions 是倒序，最近一场在前；切场口径见 live/sessions.py
        ss = [{"start": NOW - 900}, {"start": NOW - 40 * 86400}]
        self.assertEqual(range_since("session", _sample(), ss, now=NOW)[0], NOW - 900)

    def test_session_without_sessions_does_not_pretend_precision(self):
        since, label = range_since("session", _sample(), [], now=NOW)
        self.assertEqual(since, NOW - 3600 - 1800)
        self.assertEqual(label, "本场")


class TestWindowStats(unittest.TestCase):
    def setUp(self):
        self.trades = _sample()
        self.deposits = 1000.0
        self.flows = [{"time": NOW - 45 * 86400, "amount": 1000.0}]

    def test_all_window_equals_compute_field_by_field(self):
        full = compute(self.trades, {"balance": 1500.0}, self.deposits, self.flows)
        w = window_stats(self.trades, {"balance": 1500.0}, self.deposits,
                         self.flows, "all")
        self.assertEqual({k: v for k, v in w.items()
                          if k not in ("range", "label", "since", "opening_balance")},
                         full)
        self.assertEqual((w["range"], w["since"], w["opening_balance"]),
                         ("all", 0, 0.0))

    def test_window_only_changes_numerator_not_denominator(self):
        for key in RANGE_ORDER:
            w = window_stats(self.trades, None, self.deposits, self.flows,
                             key, now=NOW)
            self.assertEqual(w["deposits"], self.deposits)
            self.assertEqual(w["return_pct"], _roi(w.get("net", 0.0), self.deposits),
                             f"{key} 的收益率不是同一个分母算出来的")

    def test_seven_day_window_excludes_old_trades(self):
        w = window_stats(self.trades, None, self.deposits, self.flows,
                         "7d", now=NOW)
        self.assertEqual(w["count"], 1)
        self.assertAlmostEqual(w["net"], 20.0)
        self.assertEqual(w["label"], "7 天")
        self.assertEqual(len(w["daily"]), 1)
        # 分维度表也必须跟着窗口，不能切了范围下面还是全量
        self.assertEqual(sum(r["trades"] for r in w["by_symbol"]), 1)

    def test_window_metrics_come_from_compute(self):
        since, _ = range_since("30d", self.trades, now=NOW)
        inside = [t for t in self.trades if t["exit_time"] >= since]
        manual = compute(inside, None, self.deposits, [])
        w = window_stats(self.trades, None, self.deposits, self.flows,
                         "30d", now=NOW)
        for k in ("count", "net", "win_rate", "pf", "cost", "by_direction",
                  "by_reason", "daily"):
            self.assertEqual(w[k], manual[k], f"{k} 与 compute 分叉了")

    def test_opening_balance_is_the_water_line_not_zero(self):
        since = NOW - 10 * 86400
        seed = opening_balance(self.trades, self.flows, self.deposits, since)
        # 窗口前已有 1000 入金 + 两笔 +300/+200 → 起点余额 1500，不能从 0 起算
        self.assertAlmostEqual(seed, 1500.0)
        w = window_stats(self.trades, None, self.deposits, self.flows,
                         "30d", now=NOW)
        self.assertGreater(w["opening_balance"], 0)

    def test_curve_seed_does_not_change_denominator(self):
        a = compute(self.trades, None, self.deposits, self.flows)
        b = compute(self.trades, None, self.deposits, self.flows, curve_seed=999.0)
        self.assertEqual(a["deposits"], b["deposits"])
        self.assertEqual(a["return_pct"], b["return_pct"])
        self.assertNotEqual(a["peak_balance"], b["peak_balance"])

    def test_empty_window_is_shaped_like_empty_compute(self):
        # 把「今天」推到最后一笔平仓之后：窗口非空但窗口内没有交易
        w = window_stats(self.trades, None, self.deposits, self.flows,
                         "today", now=NOW + 86400)
        self.assertTrue(w.get("empty"))
        self.assertEqual(w.get("count"), 0)
        self.assertIsNone(w.get("return_pct"))
        self.assertEqual(w["daily"], [])


class TestReconcile(unittest.TestCase):
    def setUp(self):
        self.trades = _sample()
        self.info = {"trades": self.trades}
        self.stats = compute(self.trades, None, 1000.0)
        self.fake_state = {"closed": 1, "wins": 1, "pnl": 20.0}

    def _build(self):
        with patch.object(reconcile, "load_state", return_value=self.fake_state):
            return reconcile.build(self.info, self.stats, 165106125)

    def test_parts_add_up_to_ledger_total(self):
        r = self._build()
        self.assertEqual(r["ledger"]["trades"],
                         r["program_ledger"]["trades"] + r["manual_ledger"]["trades"])
        self.assertAlmostEqual(r["ledger"]["net"],
                               r["program_ledger"]["net"] + r["manual_ledger"]["net"])

    def test_cost_is_listed_separately_not_subtracted(self):
        r = self._build()
        self.assertIn("total_usd", r["cost"])
        # 账本 profit 不含点差，成本只是另列；合计仍然是两部分相加
        self.assertAlmostEqual(r["ledger"]["net"],
                               r["program_ledger"]["net"] + r["manual_ledger"]["net"])
        notes = " ".join(r["notes"])
        self.assertIn("成本另列", notes)

    def test_program_ledger_is_read_from_state_only(self):
        r = self._build()
        self.assertEqual(r["program"], {"closed": 1, "wins": 1, "pnl": 20.0})
        self.assertEqual(r["gap"]["trades"], 3 - 1)
        self.assertIn("不是账本缺数据", " ".join(r["notes"]))

    def test_top_three_and_share(self):
        r = self._build()
        self.assertEqual(len(r["top"]), 3)
        self.assertEqual([x["profit"] for x in r["top"]], [300.0, 200.0, 20.0])
        self.assertAlmostEqual(r["top_sum"], 520.0)
        self.assertAlmostEqual(r["top_share"], 100.0)

    def test_share_is_none_when_total_not_positive(self):
        bad = [_trade(1, -10.0, NOW - 86400)]
        with patch.object(reconcile, "load_state", return_value={}):
            r = reconcile.build({"trades": bad}, compute(bad, None, 1000.0))
        self.assertIsNone(r["top_share"], "负分母算贡献率会印出吓人的大数")

    def test_notes_explain_denominator_is_fixed(self):
        self.assertIn("净入金", " ".join(self._build()["notes"]))


class TestApiAndUiWiring(unittest.TestCase):
    def test_api_live_exposes_window_and_reconcile(self):
        src = DASHBOARD.read_text(encoding="utf-8")
        self.assertIn("rng = (qs.get(\"range\")", src)
        self.assertIn("window_stats(info[\"trades\"]", src)
        self.assertIn("reconcile.build(info, stats, login)", src)
        for field in ('"window": window', '"range": window.get("range")',
                      '"reconcile": recon'):
            self.assertIn(field, src)

    def test_window_stats_calls_compute_not_a_second_implementation(self):
        src = STATS_PY.read_text(encoding="utf-8")
        body = src[src.index("def window_stats"):src.index("def _reason_cn")]
        self.assertIn("compute(", body)
        self.assertIn("curve_seed=seed", body)
        # 不许在窗口里另写一套收益率/胜率/PF 公式
        for banned in ("/ deposits * 100", "len(wins) /", "gross_win / gross_loss"):
            self.assertNotIn(banned, body)

    def test_range_picker_has_five_options_and_defaults_to_today(self):
        html = REVIEW_HTML.read_text(encoding="utf-8")
        self.assertIn('id="revRange"', html)
        for key in RANGE_ORDER:
            self.assertIn(f'data-range="{key}"', html)
        self.assertIn('class="win-tab active" data-range="today"', html)
        self.assertIn("pickRange(this)", html)

    def test_reconcile_card_fields(self):
        html = REVIEW_HTML.read_text(encoding="utf-8")
        for eid in ("reconcileCard", "recAiTrades", "recAiNet", "recManTrades",
                    "recManNet", "recLedgerNet", "recCost", "recProgram",
                    "recGap", "recTop", "recTopRows", "recNotes", "roiNote",
                    "lvRangeLabel", "revRangeNote"):
            self.assertIn(f'id="{eid}"', html)
        self.assertIn("不随时间范围变化", html)
        self.assertIn("另列，不参与加总", html)

    def test_js_uses_backend_window_and_reconcile(self):
        js = REVIEW_JS.read_text(encoding="utf-8")
        for needle in ("function pickRange", "function renderReconcile",
                       "function openRoiBreakdown", "const w = d.window || s;",
                       "qs.set('range', liveRange)", "renderReconcile(d.reconcile)",
                       "w.balance_curve", "lastDailyRows = (w.daily || [])"):
            self.assertIn(needle, js)
        # 第二格累计锚仍吃全量 stats，不许被窗口覆盖
        self.assertIn("$('lvNet').textContent = money(s.net);", js)

    def test_css_part_is_included_and_assembles(self):
        index = (UI / "index.html").read_text(encoding="utf-8")
        self.assertIn("<!--@include css/reconcile.css-->", index)
        self.assertTrue(RECON_CSS.is_file())
        page = uiparts.load_template().decode("utf-8")
        self.assertIn('id="revRange"', page)
        self.assertIn(".rec-row", page)
        self.assertNotIn("<!--@include", page)


if __name__ == "__main__":
    unittest.main()
