"""单笔浮盈路径：真实观测序列 + 前端证据图（2026-12-17）。

为什么要有这条线
----------------
复盘的第一性证据是「行情给了多少 / 我拿了多少」，峰值数字和一句
「跑得早」只是结论。影子每 3 秒记一个真实浮盈，平仓时落在流水行里，
面板据此画一张小图。这里钉住四件事：
1. 只记真实观测值，坏值一律不进序列（NaN/inf/字符串会毁掉整张图）；
2. 抽稀只丢中间密度，首尾必留 —— 丢了两端就没法回答"从哪到哪"；
3. 落行有上限，不把每秒轮询的 recent=30 行撑胖；
4. 前端入口只在真有序列时出现，拿不到数据就如实说没有，绝不合成。
"""

from __future__ import annotations

import math
import unittest
from unittest import mock

from tests._autotrade_base import NOW, TempLedger, bars_up

from live import autotrade, uiparts
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "tools" / "ui"


def _cfg():
    return autotrade.Cfg(symbol="XAUUSDc", lots=0.1)


def _rows(ticket=111):
    return [{
        "ticket": ticket, "position_id": ticket, "symbol": "XAUUSDc",
        "direction": 1, "volume": 0.1, "price_open": 4000.0,
        "price_current": 4000.0, "sl": 0.0, "tp": 0.0,
        "profit": 0.0, "swap": 0.0, "open_time": int(NOW), "comment": "",
    }]


class FpAppend(unittest.TestCase):
    def test_rejects_non_finite_and_junk(self):
        for bad in (float("nan"), float("inf"), -float("inf"), "abc", None, object()):
            sh = {"fp_series": []}
            self.assertFalse(autotrade._fp_append(sh, bad, NOW), f"{bad!r} 不该被记进去")
            self.assertEqual(sh["fp_series"], [])

    def test_same_second_overwrites_last_point(self):
        sh = {"fp_series": []}
        autotrade._fp_append(sh, 3.0, NOW)
        autotrade._fp_append(sh, 7.5, NOW)
        self.assertEqual(sh["fp_series"], [[int(NOW), 7.5]])
        self.assertEqual(len(sh["fp_series"]), 1)

    def test_keeps_ends_when_thinning(self):
        sh = {"fp_series": []}
        for i in range(600):
            self.assertTrue(autotrade._fp_append(sh, float(i % 40), NOW + i * 3))
        ser = sh["fp_series"]
        self.assertLessEqual(len(ser), autotrade._MANUAL_FP_MAX)
        self.assertEqual(ser[0][0], int(NOW))
        self.assertEqual(ser[-1][0], int(NOW + 599 * 3))
        self.assertTrue(all(a[0] < b[0] for a, b in zip(ser, ser[1:])))

    def test_repairs_corrupt_shadow_series(self):
        sh = {"fp_series": [None, [NOW, 2.0], [NOW + 1, "x"], 5, [NOW + 2]]}
        autotrade._fp_append(sh, 4.0, NOW + 3)
        ser = sh["fp_series"]
        self.assertEqual(len(ser), 2)
        self.assertEqual(ser[-1], [int(NOW + 3), 4.0])

    def test_row_downsampling_keeps_ends(self):
        sh = {"fp_series": [[NOW + i, float(i)] for i in range(240)]}
        row = autotrade._fp_series_for_row(sh)
        self.assertEqual(len(row), autotrade._MANUAL_FP_ROW_MAX)
        self.assertEqual(row[0], [int(NOW), 0.0])
        self.assertEqual(row[-1], [int(NOW + 239), 239.0])
        self.assertTrue(all(a[0] < b[0] for a, b in zip(row, row[1:])))
        self.assertTrue(all(math.isfinite(float(p[1])) for p in row))

    def test_row_rejects_short_and_broken(self):
        self.assertEqual(autotrade._fp_series_for_row({"fp_series": [[NOW, 1.0]]}), [])
        self.assertEqual(autotrade._fp_series_for_row({}), [])
        self.assertEqual(autotrade._fp_series_for_row({"fp_series": "oops"}), [])


class FpPathInLedger(TempLedger):
    def _sync(self, rows, fps):
        with mock.patch.object(autotrade, "_bars", return_value=bars_up(40)):
            return autotrade._manual_shadow_sync(_cfg(), rows, fps, "999")

    def _seed_series(self):
        """模拟后续几轮观测：_fp_append 的 now 是显式入参，不用 mock 全局时钟。"""
        sh = autotrade._load_manual_shadow("999")["111"]
        for ts, v in [(NOW + 3, 8.0), (NOW + 6, 12.0), (NOW + 9, 4.0)]:
            autotrade._fp_append(sh, v, ts)
        autotrade._save_manual_shadow({"111": sh}, "999")
        return sh

    def test_sync_calls_append_and_close_row_carries_series(self):
        with mock.patch.object(autotrade, "_fp_append",
                               wraps=autotrade._fp_append) as appended:
            self._sync(_rows(), {111: 5.0})
            self.assertTrue(appended.called, "影子推进没接上 _fp_append")
        sh = self._seed_series()
        self.assertEqual(len(sh["fp_series"]), 4)

        written: list = []
        fills = {"pnl": 4.1, "price": 3883.436, "reason": 0, "time": NOW + 12}
        with mock.patch.object(autotrade, "_close_fills", return_value=fills), \
                mock.patch.object(autotrade, "append_log",
                                  side_effect=lambda row, login=None: written.append(row)):
            self._sync([], {})
        self.assertEqual(len(written), 1)
        row = written[0]
        self.assertEqual(row["kind"], "manual_close")
        self.assertEqual(row["fp_series"], sh["fp_series"])
        self.assertEqual(row["fp_series"][0][1], 5.0)
        self.assertEqual(row["fp_series"][-1][1], 4.0)
        # 序列不进 state：手工单只是被画像，没被接管
        self.assertNotIn("111", autotrade._load_manual_shadow("999"))

    def test_unread_close_row_also_carries_series(self):
        self._sync(_rows(), {111: 5.0})
        self._seed_series()
        written: list = []
        old = autotrade._MANUAL_SHADOW_MISS_MAX
        autotrade._MANUAL_SHADOW_MISS_MAX = 1
        try:
            with mock.patch.object(autotrade, "_close_fills", return_value=None), \
                    mock.patch.object(autotrade, "append_log",
                                      side_effect=lambda row, login=None: written.append(row)):
                self._sync([], {})
        finally:
            autotrade._MANUAL_SHADOW_MISS_MAX = old
        self.assertEqual(len(written), 1)
        self.assertIsNone(written[0]["pnl"])
        self.assertEqual(len(written[0]["fp_series"]), 4)


class TradePathUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = uiparts.load_template().decode("utf-8")
        cls.path_js = (UI / "js" / "trade-path.js").read_text(encoding="utf-8")
        cls.path_css = (UI / "css" / "trade-path.css").read_text(encoding="utf-8")

    def test_wiring_is_in_assembled_template(self):
        for key in ("openTradePath", "PATH_ROWS", "pathMask", "pathSvg",
                    "pathReadout", "path-btn", "fp_series", "path-line"):
            self.assertIn(key, self.html, f"拼装后的模板缺 {key}")

    def test_entry_only_when_series_exists(self):
        self.assertIn("r.fp_series.length >= 2", (UI / "js" / "desk-auto.js")
                      .read_text(encoding="utf-8"))
        self.assertIn("升级前的单", self.path_js)

    def test_no_synthetic_data(self):
        # 拿不到序列时只显示"没有"，不允许拿峰值或 K 线凑一条线
        self.assertIn("这笔没有浮盈路径记录", self.path_js)
        self.assertNotIn("Math.random", self.path_js)

    def test_risk_line_does_not_flatten_path(self):
        # 浏览器实测（12-17）：−100 的 SL 基线进值域会把 0~12 的浮盈压成
        # 一条贴顶直线，落差完全读不出来。风险读数只允许进 readout。
        self.assertNotIn("Math.min(lo, risk0)", self.path_js)
        self.assertIn("risk0 >= lo", self.path_js)
        self.assertIn("SL 最坏", self.path_js)

    def test_no_decoration(self):
        self.assertNotIn("filter", self.path_css)
        self.assertNotIn("box-shadow", self.path_css)
        self.assertNotIn("animation", self.path_css)
        self.assertNotIn("gradient", self.path_css)
        self.assertIn("var(--info)", self.path_css)

    def test_four_noise_cards_are_folded(self):
        review = (UI / "html" / "view-review.html").read_text(encoding="utf-8")
        self.assertGreaterEqual(review.count('<details class="rev-fold">'), 4)
        for key in ("chartRolling", "chartBalance", "rowsSym", "rowsWeek"):
            i = review.index(f'id="{key}"')
            opened = review[:i].rfind('<details class="rev-fold">')
            closed = review[:i].rfind('</details>')
            self.assertGreater(opened, closed, f"{key} 没被收进次要层")
        # 分组 id 与顺序不受折叠影响
        self.assertIn('id="revBreak"', review)
        self.assertIn('id="revFlow"', review)


if __name__ == "__main__":
    unittest.main()
