"""盈亏「相对本金增长率」的口径与显示层级（2026-12-17）。

参照币安的资产/盈亏显示，只取口径不取视觉：金额旁边给一个相对净入金的
百分比，让不同资金规模、不同日期可比较。这里钉三件事：

  1. 分母固定是净入金（入金 − 出金），不是余额、峰值余额或保证金占用；
     分母不可用时返回 None，绝不写 0% 假装算过。
  2. 今日与累计两栏同源（都走 live/stats.py::_roi），前端不自己再除一次。
  3. 百分比必须占主数字正下方一档独立位置，不能退回 .s 副标题的小字里。
"""
from __future__ import annotations

import time
import unittest
from pathlib import Path

from tests._stubs import install_missing_stubs

install_missing_stubs()

from live import uiparts  # noqa: E402
from live.stats import _roi, compute  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "tools" / "ui"
REVIEW_HTML = UI / "html" / "view-review.html"
REVIEW_JS = UI / "js" / "review.js"
SETUP_CSS = UI / "css" / "setup.css"
STATS_PY = ROOT / "live" / "stats.py"


def _trade(pid, profit, exit_time):
    return {
        "position_id": pid, "symbol": "XAUUSDm", "direction": 1, "volume": 0.1,
        "entry_time": exit_time - 3600, "entry_price": 4000.0,
        "exit_time": exit_time, "exit_price": 4000.0,
        "profit": profit, "gross": profit, "commission": 0.0, "swap": 0.0,
        "comment": "", "close_reason": "sl",
    }


class TestRoiDenominator(unittest.TestCase):
    def test_roi_is_profit_over_net_deposits(self):
        self.assertAlmostEqual(_roi(200.0, 1000.0), 20.0)
        self.assertAlmostEqual(_roi(-50.0, 1000.0), -5.0)
        # 同一笔盈利，本金越小收益率越高——这正是要归一化的原因
        self.assertAlmostEqual(_roi(200.0, 400.0), 50.0)

    def test_no_deposits_means_no_roi_not_zero(self):
        self.assertIsNone(_roi(200.0, 0.0))
        self.assertIsNone(_roi(200.0, -100.0))  # 净出金为负也不算
        self.assertIsNone(_roi(0.0, 0.0))

    def test_compute_uses_same_helper_for_total(self):
        t = _trade(1, 200.0, int(time.time()) - 7200)
        s = compute([t], {"balance": 1200}, 1000.0)
        self.assertAlmostEqual(s["return_pct"], 20.0)
        self.assertAlmostEqual(_roi(s["net"], s["deposits"]), s["return_pct"])

    def test_today_roi_uses_same_denominator(self):
        now = int(time.time())
        day_start = now - (now % 86400)  # UTC 00:00，和 _day() 的口径一致
        t = _trade(1, 50.0, day_start + 3600)
        s = compute([t], {"balance": 1050}, 1000.0)
        self.assertAlmostEqual(s["today"]["profit"], 50.0)
        self.assertAlmostEqual(s["today"]["return_pct"], 5.0)
        self.assertAlmostEqual(s["today"]["return_pct"], _roi(s["today"]["profit"], s["deposits"]))

    def test_today_roi_is_none_without_deposits(self):
        now = int(time.time())
        day_start = now - (now % 86400)
        t = _trade(1, 50.0, day_start + 3600)
        s = compute([t], {"balance": 50}, 0.0)
        self.assertIsNone(s["return_pct"])
        self.assertIsNone(s["today"]["return_pct"])

    def test_empty_ledger_carries_the_same_shape(self):
        s = compute([], None, 0.0)
        self.assertTrue(s["empty"])
        self.assertIsNone(s["return_pct"])
        self.assertIsNone(s["today"]["return_pct"])
        self.assertEqual(s["today"]["trades"], 0)

    def test_today_payload_does_not_pollute_daily(self):
        """今日是副本，别把 return_pct 塞进逐日柱状图的数据行。"""
        now = int(time.time())
        day_start = now - (now % 86400)
        s = compute([_trade(1, 50.0, day_start + 3600)], {"balance": 1050}, 1000.0)
        self.assertNotIn("return_pct", s["daily"][0])

    def test_stats_has_single_roi_helper(self):
        src = STATS_PY.read_text(encoding="utf-8")
        self.assertEqual(src.count("def _roi("), 1)
        # 累计和今日都调同一个 helper，不许在 return 里再除一次。
        # risk_flags 里的 balance / deposits 是「剩余本金%」，另一个指标，别混。
        self.assertIn('"return_pct": _roi(net, deposits)', src)
        self.assertIn('out["return_pct"] = _roi(out["profit"], deposits)', src)


class TestRoiDisplay(unittest.TestCase):
    def test_two_kpi_cards_have_roi_badges(self):
        html = REVIEW_HTML.read_text(encoding="utf-8")
        for rid in ("lvTodayRoi", "lvNetRoi"):
            self.assertIn(f'id="{rid}"', html)
            self.assertIn("kpi-roi", html)
        # 徽标在主数字之后、副标题之前（层级不能退回小字里）
        i_today = html.index('id="lvToday"')
        i_roi = html.index('id="lvTodayRoi"')
        i_sub = html.index('id="lvTodaySub"')
        self.assertLess(i_today, i_roi)
        self.assertLess(i_roi, i_sub)

    def test_denominator_is_stated_on_screen(self):
        html = REVIEW_HTML.read_text(encoding="utf-8")
        self.assertIn("收益率 = 盈亏 / 净入金", html)
        self.assertIn("roi-note", html)

    def test_frontend_does_not_recompute_the_ratio(self):
        js = REVIEW_JS.read_text(encoding="utf-8")
        # 时间范围上线后：第一格吃后端下发的窗口统计，第二格仍是全账户锚。
        # 两处都只是把后端算好的百分比交给同一个 roi()，不许自己再除一次。
        self.assertIn("roi(w.return_pct, 'lvTodayRoi')", js)
        self.assertIn("roi(s.return_pct, 'lvNetRoi')", js)
        self.assertIn("const w = d.window || s;", js)
        self.assertIn("qs.set('range', liveRange)", js)
        self.assertIn("收益率 = 盈亏 / 净入金", js)
        # 旧的「副标题里藏一句相对入金 X%」必须消失，否则两处数字口径会漂
        self.assertNotIn("相对入金", js)
        self.assertNotIn("/ s.deposits", js)
        self.assertNotIn("/ s.deposits *", js)

    def test_badge_has_sign_colors_without_decoration(self):
        css = SETUP_CSS.read_text(encoding="utf-8")
        self.assertIn(".kpi .kpi-roi.pos { color: var(--up); }", css)
        self.assertIn(".kpi .kpi-roi.neg { color: var(--down); }", css)
        seg = css[css.index(".kpi .kpi-roi {"):css.index(".roi-note")]
        for banned in ("animation", "transition", "gradient", "text-shadow", "#"):
            self.assertNotIn(banned, seg)
        self.assertIn("font-variant-numeric: tabular-nums", seg)

    def test_assembled_page_contains_badges(self):
        html = uiparts.load_template().decode("utf-8")
        for key in ("lvTodayRoi", "lvNetRoi", "收益率 = 盈亏 / 净入金"):
            self.assertIn(key, html)


if __name__ == "__main__":
    unittest.main()
