"""下单前风险读数：把「这一手最多亏多少」翻译成账户单位与本金占比。

第一性原理的约束（别在改动里破掉）：
  · 价距↔金额只走 price_dist_of / _sl_price_for / _pnl_at_price —— 和持仓
    面板「最坏 −100.20」、复盘 R 倍数同一把尺，不许有第二个风险口径；
  · 分母只走 journal.net_deposits（净入金），和 stats._roi 同一个存量本金；
  · 算不出就 None，绝不写 0 冒充「打止损刚好不亏」；
  · 只挂在 summary 返回给面板的副本上，state 里那条 pending_signal 不动；
  · 平仓信号不显示——那一键是「平掉」，写最坏亏损语义是反的。
"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from tests._stubs import install_missing_stubs

install_missing_stubs()

from live import autotrade, journal, uiparts

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "tools" / "ui"


def _ledger(capital: float = 1000.0) -> dict:
    """入金 capital、出金 200，净入金 = capital − 200。"""
    return {
        1: {"ticket": 1, "type": journal.TYPE_BALANCE, "profit": capital},
        2: {"ticket": 2, "type": journal.TYPE_BALANCE, "profit": -200.0},
        3: {"ticket": 3, "type": 0, "profit": 12.0},   # 普通成交，不是本金
    }


def _sig(**kw) -> dict:
    out = {"id": "a1", "kind": "entry", "direction": 1, "price": 4000.0}
    out.update(kw)
    return out


def _pos(ticket: int = 9, direction: int = 1) -> dict:
    return {"ticket": ticket, "direction": direction,
            "price_open": 4000.0, "lots": 0.01}


def _shadow(sl: float = 3997.0, ticket: int = 77) -> dict:
    return {str(ticket): {"ticket": ticket, "direction": 1,
                          "price_open": 4000.0, "lots": 0.01, "sl": sl}}


class _RiskBase(unittest.TestCase):
    """把价距/合约/账户系数钉成 1:1:100:1，让数字能口算，不依赖 MT5。

    结果：0.01 手、contract=100 时，1.00 价距 = 1.00 账户货币，
    所以 sl_usd=3.0 → 最坏 −3.00；净入金 800 → 占本金 0.38%。
    """

    def setUp(self):
        patcher = mock.patch.multiple(
            autotrade, price_dist_of=lambda cfg, v: abs(float(v)),
            _symbol_contract=lambda sym: 100.0, _acct_factor=lambda: 1.0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cfg = autotrade.Cfg(sl_usd=3.0, lots=0.01)

    def risk(self, sig=None, state=None, ledger=None, shadow=None):
        with mock.patch.object(autotrade, "_load_manual_shadow",
                               return_value=shadow or {}):
            return autotrade._signal_risk(
                self.cfg, sig or _sig(), state or {},
                _ledger() if ledger is None else ledger, login=None)


class SingleRiskTest(_RiskBase):
    def test_same_ruler_as_holding_panel(self):
        """最坏亏损必须等于 _pnl_at_price(cfg, pos, _sl_price_for(...))。"""
        r = self.risk()
        pos = {"direction": 1, "price_open": 4000.0, "lots": 0.01}
        expected = autotrade._pnl_at_price(
            self.cfg, pos, autotrade._sl_price_for(self.cfg, pos))
        self.assertEqual(r["worst"], expected)
        self.assertLess(r["worst"], 0, "最坏亏损必须是负数")
        self.assertEqual(r["worst"], -3.0)

    def test_short_direction_uses_the_same_distance(self):
        r = self.risk(sig=_sig(direction=-1))
        self.assertEqual(r["worst"], -3.0)

    def test_pct_uses_net_deposits_denominator(self):
        r = self.risk()
        self.assertEqual(r["capital"], journal.net_deposits(_ledger()))
        self.assertEqual(r["pct"], round(3.0 / 800.0 * 100, 2))
        self.assertEqual(r["total"], r["worst"] + 0.0)
        self.assertEqual(r["total_pct"], r["pct"])

    def test_capital_is_net_not_gross(self):
        """出金不算亏损，也不能拿入金总额当分母。"""
        r = self.risk(ledger=_ledger(capital=5000.0))
        self.assertEqual(r["capital"], 4800.0)
        self.assertEqual(r["pct"], round(3.0 / 4800.0 * 100, 2))

    def test_no_capital_no_fake_zero_pct(self):
        r = self.risk(ledger={})
        self.assertEqual(r["capital"], 0.0)
        self.assertIsNone(r["pct"])
        self.assertIsNone(r["total_pct"])

    def test_sl_disabled_is_none_not_zero(self):
        cfg = autotrade.Cfg(sl_usd=0.0, lots=0.01)
        with mock.patch.object(autotrade, "_load_manual_shadow", return_value={}):
            r = autotrade._signal_risk(cfg, _sig(), {}, _ledger())
        self.assertIsNone(r["worst"])
        self.assertIsNone(r["pct"])
        self.assertIsNone(r["total"])
        self.assertFalse(r["unknown"], "没有持仓就不该说敞口未知")

    def test_no_signal_price_no_fake_number(self):
        r = self.risk(sig=_sig(price=0.0))
        self.assertIsNone(r["worst"])


class ExposureTest(_RiskBase):
    def test_sums_program_position_and_shadows(self):
        own = _pos(ticket=9)
        sh = _shadow(ticket=77)
        sh.update(_shadow(sl=3995.0, ticket=88))
        r = self.risk(state={"position": own}, shadow=sh)
        # 程序仓 −3.00，两笔手工单 −3.00 / −5.00
        self.assertEqual(r["open_count"], 3)
        self.assertEqual(r["open_worst"], -11.0)
        self.assertEqual(r["total"], -14.0)
        self.assertEqual(r["total_pct"], round(14.0 / 800.0 * 100, 2))
        self.assertFalse(r["unknown"])

    def test_same_ticket_shadow_is_not_double_counted(self):
        """影子洞修补前遗留的同 ticket 条目，不能把程序自己的仓算两遍。"""
        r = self.risk(state={"position": _pos(ticket=9)},
                      shadow=_shadow(ticket=9))
        self.assertEqual(r["open_count"], 1)
        self.assertEqual(r["open_worst"], -3.0)

    def test_unknown_when_a_position_has_no_sl(self):
        r = self.risk(state={"position": _pos(ticket=9)},
                      shadow=_shadow(sl=0.0, ticket=77))
        self.assertTrue(r["unknown"])
        self.assertIsNone(r["total_pct"], "敞口未知时不给假精度")
        self.assertEqual(r["open_count"], 2)
        # 已算出的部分仍是有效下限，前端会写「至少」
        self.assertEqual(r["open_worst"], -3.0)
        self.assertEqual(r["total"], -6.0)

    def test_no_other_positions_is_zero_not_unknown(self):
        r = self.risk()
        self.assertEqual(r["open_count"], 0)
        self.assertEqual(r["open_worst"], 0.0)
        self.assertFalse(r["unknown"])

    def test_exit_signal_has_no_risk_block(self):
        r = self.risk(sig=_sig(kind="exit"))
        self.assertIsNone(r)


class SummaryWiringTest(unittest.TestCase):
    def _call(self, state, ledger=None):
        worker = mock.Mock()
        worker.alive.return_value = True
        with mock.patch.object(autotrade, "load_state", return_value=state), \
                mock.patch.object(autotrade, "read_log", return_value=[]), \
                mock.patch.object(autotrade, "WORKER", worker), \
                mock.patch("live.journal.load_ledger", return_value=ledger or {}), \
                mock.patch.object(autotrade, "_load_manual_shadow", return_value={}), \
                mock.patch.multiple(autotrade,
                                    price_dist_of=lambda cfg, v: abs(float(v)),
                                    _symbol_contract=lambda sym: 100.0,
                                    _acct_factor=lambda: 1.0):
            return autotrade.summary()

    @staticmethod
    def _state(kind="entry"):
        return {"running": True, "owner": "panel",
                "cfg": {"assist": True, "sl_usd": 3.0, "lots": 0.01},
                "pending_signal": _sig(kind=kind)}

    def test_risk_attached_only_to_returned_copy(self):
        st = self._state()
        s = self._call(st, _ledger())
        self.assertIsNotNone(s["pending_signal"]["risk"])
        self.assertEqual(s["pending_signal"]["risk"]["worst"], -3.0)
        self.assertNotIn("risk", st["pending_signal"], "展示数字不许写进 state")

    def test_exit_signal_carries_no_risk(self):
        s = self._call(self._state(kind="exit"), _ledger())
        self.assertIsNone(s["pending_signal"]["risk"])

    def test_risk_failure_never_breaks_summary(self):
        st = self._state()
        with mock.patch.object(autotrade, "_signal_risk", side_effect=OSError("boom")):
            s = self._call(st, _ledger())
        self.assertEqual(s["ok"], True)
        self.assertIsNone(s["pending_signal"]["risk"])

    def test_lightweight_view_stays_read_only(self):
        """pending_signal_view 没有生产调用方，契约是「只读 state」，别塞账本 IO。"""
        worker = mock.Mock()
        worker.alive.return_value = True
        with mock.patch.object(autotrade, "load_state", return_value=self._state()), \
                mock.patch.object(autotrade, "WORKER", worker):
            v = autotrade.pending_signal_view()
        self.assertIn("signal", v)
        self.assertNotIn("risk", v["signal"])


class FrontendWiringTest(unittest.TestCase):
    def test_html_css_js_all_wired(self):
        html = (UI / "html" / "modals.html").read_text(encoding="utf-8")
        css = (UI / "css" / "modals.css").read_text(encoding="utf-8")
        js = (UI / "js" / "sig-modal.js").read_text(encoding="utf-8")
        for needle in ('id="sigRisk"', 'id="sigRiskWorst"', 'id="sigRiskPct"',
                       'id="sigRiskTotal"'):
            self.assertIn(needle, html)
        self.assertIn(".sig-risk-main", css)
        self.assertIn("function sigRenderRisk", js)
        self.assertIn("sigRenderRisk(sig);", js)
        self.assertIn("sig.kind === 'exit'", js)
        self.assertIn("当前无其他持仓", js)
        self.assertIn("合计敞口未知", js)
        # 前端只显示后端算好的数，不许自己再除一遍本金
        self.assertNotIn("/ r.capital", js)
        self.assertNotIn("/ r.worst", js)
        self.assertNotIn("Math.abs(r.worst)", js)

    def test_assembled_template_contains_the_block(self):
        page = uiparts.load_template().decode("utf-8")
        self.assertIn('id="sigRisk"', page)
        self.assertIn("sigRenderRisk(sig);", page)
        self.assertNotIn("<!--@include", page)


if __name__ == "__main__":
    unittest.main()
