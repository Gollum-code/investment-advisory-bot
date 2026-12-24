from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from unittest import mock

from iabot.config import DEFAULTS, _merge, validate_config
from iabot.market import Candle
from iabot.shadow import load, record, report, summarize

from tests.test_backtest import _trading_snapshot


def _fake_plan(direction="long", symbol="X"):
    from iabot.signals import Plan
    return Plan(symbol=symbol, mode="intraday", direction=direction,
                price=100.0, generated_at=0.0)

T0 = 1_700_000_000.0


def _cfg():
    cfg = copy.deepcopy(DEFAULTS)
    cfg["analysis"]["score_threshold"] = 20   # 夹具能出方向
    return validate_config(cfg)


def _c(ts_off, o, h, l, cl):
    return Candle(ts=T0 + ts_off, open=o, high=h, low=l, close=cl, volume=1.0)


class TestTf4hVariant(unittest.TestCase):
    """tf4h 变体：同一批快照按 4hour 口径再记一份（多时间框架前向对照）。"""

    def test_required_periods_for_tf4h(self):
        from iabot.shadow import required_periods
        # tf4h 需要快照含基础+上一级+下一级（4hour/12hour/60min）
        self.assertEqual(required_periods(["tf4h"]), ["4hour", "12hour", "60min"])
        # 默认方案（base/trail_1atr）不需要额外周期
        self.assertEqual(required_periods(["base", "trail_1atr"]), [])
        self.assertEqual(required_periods(None), [])

    def test_record_applies_timeframe_for_tf4h(self):
        """tf4h 变体生成的记录里，plan.timeframe 必须是 4hour（base 则没有）。

        record 把 VARIANTS[name] patch 进 cfg 后调用 build_plan(snap, vcfg)，
        多时间框架由 vcfg 的 analysis.timeframe 携带，不单独成参数。
        """
        snap = _trading_snapshot()

        def fake_build_plan(s, cfg, mode):
            from iabot.signals import Plan
            tf = (cfg.get("analysis") or {}).get("timeframe") or None
            return Plan(symbol=s.symbol, mode=mode, direction="long",
                        price=100.0, generated_at=0.0, timeframe=tf)

        with mock.patch("iabot.shadow.build_plan", side_effect=fake_build_plan):
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "shadow.jsonl")
                out = record({"A-USDT": snap}, _cfg(),
                             variants=["base", "tf4h"], mode="swing", path=p,
                             now=T0)
                self.assertEqual(out["written"], 2)
                rows = load(p)
                by = {r["variant"]: r["plan"].get("timeframe") for r in rows}
                self.assertEqual(by["base"], None)
                self.assertEqual(by["tf4h"], "4hour")

    def test_readiness_works_for_tf4h(self):
        from iabot.shadow import readiness
        r = readiness({"variants": {"tf4h": {
            "decided": 12, "pending": 60, "target": 100}}})
        self.assertEqual(r["tf4h"]["status"], "不足")
        self.assertIn("还差", r["tf4h"]["advice"])


class TestRecord(unittest.TestCase):
    def test_dedupe_config_preserves_explicit_zero_values(self):
        from iabot.shadow import _dedupe_config
        cfg = _cfg()
        cfg["schedule"]["shadow"]["dedupe"].update(
            {"cooldown_sec": 0, "score_delta": 0})
        out = _dedupe_config(cfg)
        self.assertEqual(out["cooldown_sec"], 0.0)
        self.assertEqual(out["score_delta"], 0.0)

    def test_writes_one_line_per_variant_and_symbol(self):
        snap = _trading_snapshot()
        with mock.patch("iabot.shadow.build_plan",
                        side_effect=lambda s, c, mode: _fake_plan("long", s.symbol)):
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "shadow.jsonl")
                out = record({"A-USDT": snap, "B-USDT": copy.deepcopy(snap)},
                             _cfg(), variants=["base", "trend_veto"],
                             mode="intraday", path=p, now=T0)
                self.assertEqual(out["written"], 4)   # 2 标的 × 2 方案
                rows = load(p)
                self.assertEqual(len(rows), 4)
                self.assertEqual({r["variant"] for r in rows},
                                 {"base", "trend_veto"})
                for r in rows:
                    self.assertIn(r["plan"]["direction"], ("long", "short"))
                    self.assertEqual(r["ts"], T0)

    def test_wait_plans_are_skipped(self):
        snap = _trading_snapshot()
        with mock.patch("iabot.shadow.build_plan",
                        side_effect=lambda s, c, mode: _fake_plan("wait", s.symbol)):
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "shadow.jsonl")
                out = record({"A-USDT": snap}, _cfg(), variants=["base"],
                             mode="intraday", path=p, now=T0)
                self.assertEqual(out["written"], 0)
                self.assertEqual(out["skipped_wait"], 1)

    def test_unknown_variant_raises(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            with self.assertRaises(ValueError):
                record({"A-USDT": _trading_snapshot()}, _cfg(),
                       variants=["nope"], path=p)

    def test_dedupe_skips_same_signal_during_cooldown(self):
        """同一 (标的×方案) 同方向同评分且在冷却期内：不重复记，算去重跳过。"""
        snap = _trading_snapshot()
        loader = [{"direction": "long", "score": 40.0}]
        def fake_build(s, c, mode):
            plan = _fake_plan(loader[0]["direction"], s.symbol)
            plan.score = loader[0]["score"]
            return plan
        with mock.patch("iabot.shadow.build_plan", side_effect=fake_build):
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "shadow.jsonl")
                # 第一次：写入（无上一条）
                r1 = record({"A-USDT": snap}, _cfg(), variants=["base"],
                            mode="swing", path=p, now=T0)
                self.assertEqual(r1["written"], 1)
                # 第二次：同方向同评分，冷却期内（21600s 内）-> 跳过
                r2 = record({"A-USDT": snap}, _cfg(), variants=["base"],
                            mode="swing", path=p, now=T0 + 100)
                self.assertEqual(r2["written"], 0)
                self.assertEqual(r2["skipped_dup"], 1)
                self.assertEqual(len(load(p)), 1)

    def test_dedupe_keeps_direction_flip(self):
        """方向翻转必须是独立新信号，不能被去重吞掉。"""
        snap = _trading_snapshot()
        loader = [{"direction": "long", "score": 40.0}]
        def fake_build(s, c, mode):
            plan = _fake_plan(loader[0]["direction"], s.symbol)
            plan.score = loader[0]["score"]
            return plan
        with mock.patch("iabot.shadow.build_plan", side_effect=fake_build):
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "shadow.jsonl")
                record({"A-USDT": snap}, _cfg(), variants=["base"],
                       mode="swing", path=p, now=T0)   # long
                loader[0]["direction"] = "short"       # 翻转为空头
                r2 = record({"A-USDT": snap}, _cfg(), variants=["base"],
                            mode="swing", path=p, now=T0 + 100)
                self.assertEqual(r2["written"], 1)     # 方向变了必须记
                self.assertEqual(r2["skipped_dup"], 0)
                self.assertEqual(len(load(p)), 2)

    def test_dedupe_keeps_score_jump(self):
        """评分变化超过阈值（强度升级）算新信号。"""
        snap = _trading_snapshot()
        loader = [{"direction": "long", "score": 40.0}]
        def fake_build(s, c, mode):
            plan = _fake_plan(loader[0]["direction"], s.symbol)
            plan.score = loader[0]["score"]
            return plan
        with mock.patch("iabot.shadow.build_plan", side_effect=fake_build):
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "shadow.jsonl")
                record({"A-USDT": snap}, _cfg(), variants=["base"],
                       mode="swing", path=p, now=T0)   # 40 分
                loader[0]["score"] = 70.0              # 评分跳变 >8
                r2 = record({"A-USDT": snap}, _cfg(), variants=["base"],
                            mode="swing", path=p, now=T0 + 100)
                self.assertEqual(r2["written"], 1)
                self.assertEqual(len(load(p)), 2)

    def test_dedupe_keeps_after_cooldown(self):
        """超出冷却期后，同向信号算新的独立采样。"""
        snap = _trading_snapshot()
        def fake_build(s, c, mode):
            return _fake_plan("long", s.symbol)
        with mock.patch("iabot.shadow.build_plan", side_effect=fake_build):
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "shadow.jsonl")
                record({"A-USDT": snap}, _cfg(), variants=["base"],
                       mode="swing", path=p, now=T0)
                r2 = record({"A-USDT": snap}, _cfg(), variants=["base"],
                            mode="swing", path=p, now=T0 + 30000)  # >21600s
                self.assertEqual(r2["written"], 1)
                self.assertEqual(len(load(p)), 2)

    def test_load_missing_file_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(load(os.path.join(d, "none.jsonl")), [])

    def test_jsonl_lines_are_valid_json(self):
        with mock.patch("iabot.shadow.build_plan",
                        side_effect=lambda s, c, mode: _fake_plan("short", s.symbol)):
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "s.jsonl")
                record({"A-USDT": _trading_snapshot()}, _cfg(), path=p, now=T0)
                with open(p, encoding="utf-8") as fh:
                    for line in fh:
                        json.loads(line)

    def test_recorded_plan_keeps_variant_config_effect(self):
        # 反空转：不同方案必须用各自的配置生成计划，不能共用一份
        seen = []

        def spy(s, c, mode):
            seen.append(bool(c["analysis"].get("trend_veto")))
            return _fake_plan("long", s.symbol)

        with mock.patch("iabot.shadow.build_plan", side_effect=spy):
            with tempfile.TemporaryDirectory() as d:
                record({"A-USDT": _trading_snapshot()}, _cfg(),
                       variants=["base", "trend_veto"],
                       path=os.path.join(d, "s.jsonl"), now=T0)
        self.assertIn(False, seen)
        self.assertIn(True, seen)


class TestReport(unittest.TestCase):
    def _entry(self, variant, direction="long", entry=100.0, stop=95.0,
               tp=110.0):
        return {
            "ts": T0, "symbol": "A-USDT", "variant": variant, "mode": "swing",
            "plan": {
                "direction": direction,
                "entry_low": entry - 0.5, "entry_high": entry + 0.5,
                "stop": stop, "targets": [{"label": "TP1", "price": tp,
                                           "rr": 2.0}],
                "generated_at": T0, "mode": "swing", "market": {"atr": None},
            },
        }

    def test_tp_and_stop_counted(self):
        entries = [self._entry("base")]
        candles = {"A-USDT": [_c(600, 100, 111, 99.5, 110.5)]}
        out = report(entries, candles)
        v = out["variants"]["base"]
        self.assertEqual(v["decided"], 1)
        self.assertEqual(v["wins"], 1)
        self.assertAlmostEqual(v["expectancy_r"], 2.0, places=4)

    def test_loss_counts_as_minus_one(self):
        entries = [self._entry("base")]
        candles = {"A-USDT": [_c(600, 100, 100.2, 94.0, 94.5)]}
        v = report(entries, candles)["variants"]["base"]
        self.assertEqual(v["wins"], 0)
        self.assertAlmostEqual(v["expectancy_r"], -1.0, places=4)

    def test_missing_candles_are_pending(self):
        entries = [self._entry("base")]
        v = report(entries, {})["variants"]["base"]
        self.assertEqual(v["decided"], 0)
        self.assertEqual(v["pending"], 1)

    def test_no_fill_is_pending_not_loss(self):
        entries = [self._entry("base")]
        # 价格一路涨走，从没进过入场区
        candles = {"A-USDT": [_c(600, 101, 111, 100.6, 110.5)]}
        v = report(entries, candles)["variants"]["base"]
        self.assertEqual(v["pending"], 1)
        self.assertEqual(v["decided"], 0)

    def test_zero_sample_summary_has_no_win_rate_claim(self):
        from iabot.shadow import readiness
        summary = summarize([{"variant": "base", "outcome": "pending", "r": None}])
        self.assertEqual(summary["variants"]["base"]["win_rate"], 0.0)
        self.assertEqual(readiness(summary)["base"]["status"], "不足")

    def test_variants_compared_separately(self):
        entries = [self._entry("base"), self._entry("trend_veto")]
        candles = {"A-USDT": [_c(600, 100, 111, 99.5, 110.5)]}
        out = report(entries, candles)["variants"]
        self.assertEqual(set(out), {"base", "trend_veto"})
        self.assertAlmostEqual(out["base"]["expectancy_r"],
                               out["trend_veto"]["expectancy_r"], places=4)

    def test_exit_override_changes_outcome(self):
        # 同一批 K 线：保本让第二笔从 -1R 变成 0R
        entries = [self._entry("be")]
        candles = {"A-USDT": [
            _c(600, 100, 106.0, 99.5, 105.5),
            _c(1200, 105.5, 105.5, 94.0, 94.5),
        ]}
        base = report(entries, candles)["variants"]["be"]
        be = report(entries, candles,
                    exit_by_variant={"be": {"breakeven_at_r": 1.0}}
                    )["variants"]["be"]
        self.assertAlmostEqual(base["expectancy_r"], -1.0, places=4)
        self.assertAlmostEqual(be["expectancy_r"], 0.0, places=4)


class TestSummarize(unittest.TestCase):
    def test_empty(self):
        out = summarize([])
        self.assertEqual(out["variants"], {})

    def test_ci_present_with_enough_samples(self):
        rows = [{"variant": "v", "outcome": "tp1", "r": 1.0}] * 40
        rows += [{"variant": "v", "outcome": "stopped", "r": -1.0}] * 40
        v = summarize(rows)["variants"]["v"]
        self.assertEqual(v["decided"], 80)
        self.assertIsNotNone(v["expectancy_ci"])
        self.assertLess(v["expectancy_ci"][0], v["expectancy_r"])
        self.assertGreater(v["expectancy_ci"][1], v["expectancy_r"])


class TestReadiness(unittest.TestCase):
    def _v(self, decided, pending=0):
        return {"decided": decided, "pending": pending}

    def test_below_significance(self):
        from iabot.shadow import MIN_SAMPLES, readiness
        out = readiness({"variants": {"a": self._v(5, 20)}})["a"]
        self.assertEqual(out["status"], "不足")
        self.assertIn(str(MIN_SAMPLES - 5), out["advice"])
        self.assertLess(out["progress"], 1.0)

    def test_at_significance(self):
        from iabot.shadow import MIN_SAMPLES, readiness
        out = readiness({"variants": {"a": self._v(MIN_SAMPLES)}})["a"]
        self.assertEqual(out["status"], "初步")

    def test_ready(self):
        from iabot.shadow import READY_SAMPLES, readiness
        out = readiness({"variants": {"a": self._v(READY_SAMPLES)}})["a"]
        self.assertEqual(out["status"], "ready")
        self.assertAlmostEqual(out["progress"], 1.0)

    def test_empty(self):
        from iabot.shadow import readiness
        self.assertEqual(readiness({"variants": {}}), {})


if __name__ == "__main__":
    unittest.main()
