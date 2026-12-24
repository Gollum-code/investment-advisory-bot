"""CLI 渲染、参数解析与缓存保鲜的单元测试。"""

import copy
import io
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

from iabot import __main__ as cli
from iabot.advisor import Advisor
from iabot.config import DEFAULTS, DEFAULT_MODE
from iabot.signals import build_plan

try:  # `discover -s tests` 和 `discover -t .` 两种跑法都要能用
    from .test_signals import DOWN_INTRADAY, NO_ROOM, RANGE, UP, cfg_with, make_snapshot
except ImportError:
    from test_signals import DOWN_INTRADAY, NO_ROOM, RANGE, UP, cfg_with, make_snapshot


class TestHeadline(unittest.TestCase):
    def test_long(self):
        plan = build_plan(make_snapshot(**UP), cfg_with(), mode="intraday")
        self.assertIn("做多", cli._headline(plan.to_dict()))

    def test_short(self):
        plan = build_plan(make_snapshot(**DOWN_INTRADAY), cfg_with(), mode="intraday")
        self.assertIn("做空", cli._headline(plan.to_dict()))

    def test_wait(self):
        plan = build_plan(make_snapshot(**RANGE), cfg_with(), mode="intraday")
        self.assertIn("观望", cli._headline(plan.to_dict()))


class TestShadowReportCli(unittest.TestCase):
    def test_hides_win_rate_when_sample_is_below_minimum(self):
        from iabot.shadow import summarize
        summary = summarize([{"variant": "base", "outcome": "pending", "r": None}])
        args = SimpleNamespace(json=False)
        output = io.StringIO()
        with (mock.patch("iabot.shadow.load", return_value=[{"symbol": "A-USDT", "plan": {}}
                                                             ]),
              mock.patch("iabot.__main__.load_config", return_value=DEFAULTS),
              mock.patch("iabot.__main__.Advisor"),
              mock.patch("iabot.shadow.report", return_value=summary),
              redirect_stdout(output)):
            self.assertEqual(cli.cmd_shadow_report(args), 0)
        self.assertIn("暂无", output.getvalue())
        self.assertIn("样本不足", output.getvalue())


class TestRenderPlan(unittest.TestCase):
    def setUp(self):
        self.plan = build_plan(make_snapshot(**UP), cfg_with(), mode="intraday")
        self.text = cli.render_plan(self.plan.to_dict())

    def test_shows_direction_entry_stop(self):
        self.assertIn("做多 LONG", self.text)
        self.assertIn("入场区间", self.text)
        self.assertIn("止损", self.text)

    def test_shows_actionable_sizing(self):
        self.assertIn("张", self.text)
        self.assertIn("保证金", self.text)
        self.assertIn("止损亏损", self.text)

    def test_shows_factor_breakdown(self):
        self.assertIn("因子明细", self.text)
        self.assertIn("日线趋势", self.text)

    def test_brief_hides_factors(self):
        brief = cli.render_plan(self.plan.to_dict(), verbose=False)
        self.assertNotIn("因子明细", brief)

    def test_wait_plan_has_no_sizing_numbers(self):
        wait = cli.render_plan(build_plan(make_snapshot(**RANGE), cfg_with(),
                                          mode="intraday").to_dict())
        self.assertIn("不给", wait)

    def test_explains_why_a_high_score_still_waits(self):
        # 把门槛调高来构造"被闸门拦下"的场景（门槛可配，别写死某个数值）
        cfg = cfg_with()
        cfg["analysis"]["gate"]["min_rr"] = 3.0
        plan = build_plan(make_snapshot(**NO_ROOM), cfg, mode="intraday")
        text = cli.render_plan(plan.to_dict())
        self.assertIn("其实指向做多", text)
        self.assertIn("盈亏比", text)
        self.assertIn("转为观望", text)

    def test_missing_price_does_not_crash(self):
        snap = make_snapshot(**UP)
        snap.price = None
        text = cli.render_plan(build_plan(snap, cfg_with(), mode="intraday").to_dict())
        self.assertIn("观望", text)

    def test_shows_liquidation_price(self):
        """强平价必须显示出来——它是杠杆仓位的关键风险信息。"""
        import copy as _copy
        cfg = _copy.deepcopy(DEFAULTS)
        cfg["account"]["preferred_leverage"] = 100
        cfg["account"]["max_leverage"] = 125
        plan = build_plan(make_snapshot(**UP), cfg, mode="intraday")
        text = cli.render_plan(plan.to_dict(), verbose=False)
        self.assertIn("强平价", text)
        self.assertIn(f"{plan.sizing['liquidation_price']:,.1f}", text)

    def test_reports_leverage_capped_by_liquidation(self):
        import copy as _copy
        cfg = _copy.deepcopy(DEFAULTS)
        cfg["account"]["preferred_leverage"] = 100
        cfg["account"]["max_leverage"] = 125
        plan = build_plan(make_snapshot(**UP), cfg, mode="intraday")
        self.assertTrue(plan.sizing["leverage_capped"])
        self.assertLess(plan.sizing["leverage"], 100)
        self.assertTrue(any("强平" in w for w in plan.warnings))

    def test_normal_leverage_not_capped(self):
        """默认 10x 不该被误伤。"""
        plan = build_plan(make_snapshot(**UP), cfg_with(), mode="intraday")
        self.assertFalse(plan.sizing.get("leverage_capped"))
        self.assertEqual(plan.sizing["leverage"], 10)


class TestArgParsing(unittest.TestCase):
    def test_analyze_defaults(self):
        args = cli.build_parser().parse_args(["analyze", "BTC-USDT"])
        # 默认模式必须是 DEFAULT_MODE（swing）。之前是 intraday，而 intraday
        # 完整历史回测是 -0.094R 的负期望，不能让用户默认踩进去。
        self.assertEqual(args.mode, DEFAULT_MODE)
        self.assertFalse(args.json)

    def test_analyze_save_flag_parses(self):
        args = cli.build_parser().parse_args(["analyze", "BTC-USDT", "--save"])
        self.assertTrue(args.save)

    def test_swing_mode(self):
        args = cli.build_parser().parse_args(["analyze", "eth", "--mode", "swing"])
        self.assertEqual(args.mode, "swing")

    def test_scan_parses_list(self):
        args = cli.build_parser().parse_args(["scan", "BTC-USDT,ETH-USDT"])
        self.assertEqual(args.symbols, "BTC-USDT,ETH-USDT")

    def test_scan_save_flag_parses(self):
        args = cli.build_parser().parse_args(["scan", "BTC-USDT,ETH-USDT", "--save"])
        self.assertTrue(args.save)

    def test_bad_mode_is_rejected(self):
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["analyze", "BTC-USDT", "--mode", "scalp"])

    def test_bare_symbol_is_treated_as_analyze(self):
        # main() 会把裸合约代码改写成 analyze 子命令
        argv = ["btc"]
        if argv[0] not in cli.COMMANDS and not argv[0].startswith("-"):
            argv = ["analyze"] + argv
        args = cli.build_parser().parse_args(argv)
        self.assertEqual(args.cmd, "analyze")
        self.assertEqual(args.symbol, "btc")


class FakeClient:
    """假行情源：每次调用都返回一份新的快照，用来验证缓存行为。"""

    def __init__(self, scenario):
        self.scenario = scenario
        self.calls = 0

    def snapshot(self, symbol, *, periods, kline_size):
        self.calls += 1
        snap = make_snapshot(**self.scenario)
        snap.fetched_at = float(self.calls)
        return snap

    def health(self):
        return [{"base": "fake", "ok": True, "ms": 1, "error": "", "current": True}]


class TestAdvisorCache(unittest.TestCase):
    def _advisor(self, **analysis):
        cfg = copy.deepcopy(DEFAULTS)
        cfg["analysis"].update(analysis)
        adv = Advisor(cfg)
        adv.client = FakeClient(UP)
        return adv

    def test_second_fetch_within_ttl_uses_cache(self):
        adv = self._advisor(cache_ttl_sec=60, snapshot_ttl_sec=60)
        adv.fetch("BTC-USDT")
        adv.fetch("BTC-USDT")
        self.assertEqual(adv.client.calls, 1)

    def test_forced_fetch_bypasses_cache(self):
        adv = self._advisor(cache_ttl_sec=60, snapshot_ttl_sec=60)
        adv.fetch("BTC-USDT")
        adv.fetch("BTC-USDT", force=True)
        self.assertEqual(adv.client.calls, 2)

    def test_stale_snapshot_is_refreshed(self):
        """快照过期后必须重新拉，否则定时任务会一直分析同一份行情。"""
        adv = self._advisor(cache_ttl_sec=0.001, snapshot_ttl_sec=0.001)
        first = adv.fetch("BTC-USDT")
        import time
        time.sleep(0.02)
        second = adv.fetch("BTC-USDT")
        self.assertEqual(adv.client.calls, 2)
        self.assertNotEqual(first.fetched_at, second.fetched_at)

    def test_force_analyze_refetches_market_data(self):
        adv = self._advisor(cache_ttl_sec=60, snapshot_ttl_sec=60)
        adv.analyze("BTC-USDT", force=True)
        adv.analyze("BTC-USDT", force=True)
        self.assertEqual(adv.client.calls, 2)

    def test_plan_cache_returns_same_object_without_force(self):
        adv = self._advisor(cache_ttl_sec=60, snapshot_ttl_sec=60)
        a = adv.analyze("BTC-USDT")
        b = adv.analyze("BTC-USDT")
        self.assertIs(a, b)
        self.assertEqual(adv.client.calls, 1)

    def test_invalidate_clears_caches(self):
        adv = self._advisor(cache_ttl_sec=60, snapshot_ttl_sec=60)
        adv.analyze("BTC-USDT")
        adv.invalidate("BTC-USDT")
        adv.analyze("BTC-USDT")
        self.assertEqual(adv.client.calls, 2)

    def test_plan_cache_keyed_by_account(self):
        """账户参数不同 -> 必须重算，不能复用另一个账户算出的张数。

        行情快照仍然走缓存（calls 仍是 1），只有计划按账户重算。
        """
        adv = self._advisor(cache_ttl_sec=60, snapshot_ttl_sec=60)
        a = adv.analyze("BTC-USDT", account={"equity_usdt": 100.0})
        b = adv.analyze("BTC-USDT", account={"equity_usdt": 1000.0})
        self.assertIsNot(a, b)
        self.assertEqual(adv.client.calls, 1)  # 快照复用
        self.assertGreater(b.sizing["contracts"], a.sizing["contracts"])

    def test_plan_cache_default_account_is_reused(self):
        adv = self._advisor(cache_ttl_sec=60, snapshot_ttl_sec=60)
        a = adv.analyze("BTC-USDT")
        b = adv.analyze("BTC-USDT")
        self.assertIs(a, b)
        self.assertEqual(adv.client.calls, 1)


class TestFullPayload(unittest.TestCase):
    def _advisor(self, **analysis):
        cfg = copy.deepcopy(DEFAULTS)
        cfg["analysis"].update(analysis)
        adv = Advisor(cfg)
        adv.client = FakeClient(UP)
        return adv

    def test_plan_and_snapshot_share_one_source(self):
        adv = self._advisor(cache_ttl_sec=60, snapshot_ttl_sec=60)
        p1 = adv.full_payload("BTC-USDT")
        p2 = adv.full_payload("BTC-USDT")
        self.assertEqual(adv.client.calls, 1)
        self.assertEqual(p1["snapshot"]["fetched_at"], p2["snapshot"]["fetched_at"])
        self.assertEqual(p1["plan"]["generated_at"], p2["plan"]["generated_at"])

    def test_stale_snapshot_rebuilds_plan(self):
        adv = self._advisor(cache_ttl_sec=0.001, snapshot_ttl_sec=0.001)
        adv.full_payload("BTC-USDT")
        import time
        time.sleep(0.02)
        adv.full_payload("BTC-USDT")
        self.assertEqual(adv.client.calls, 2)


if __name__ == "__main__":
    unittest.main()
