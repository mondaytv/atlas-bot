"""Offline tests for the blue-chip PAPER sleeve (synthetic prices, no network)."""
import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

MODULE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import atlas_bluechip_runner as bc  # noqa: E402
import atlas_checkpoint as cp  # noqa: E402
from test_checkpoint import seed  # noqa: E402

DAY = 86400
START = 1_640_000_000 - (1_640_000_000 % DAY) + 14 * 3600 + 1800  # 14:30 UTC sessions


def synthetic(days=700, crash_symbol=None):
    charts = {}
    for k, symbol in enumerate(bc.INFO):
        drift = 0.0002 + 0.0001 * (k % 7) - 0.0003 * (k % 3 == 0)
        price, bars = 100.0 + 10 * k, []
        for d in range(days):
            price *= math.exp(drift + 0.012 * math.sin(d / (9 + k)))
            if symbol == crash_symbol and d > days - 40:
                price *= 0.97
            bars.append({"ts": START + d * DAY, "close": price})
        charts[symbol] = bars
    fx = [{"ts": START - 3 * 3600 + d * DAY, "close": 1.08 + 0.02 * math.sin(d / 50)} for d in range(days)]
    return bc.build_dataset(charts, fx)


class BlueChipTests(unittest.TestCase):
    def test_replay_is_consistent_and_finite(self):
        data = synthetic()
        n = len(data["dates"])
        replay = bc.run_replay(data, n)
        self.assertTrue(replay["available"])
        self.assertGreater(replay["orders"], 0)
        json.dumps(replay, allow_nan=False)
        self.assertLessEqual(len(replay["open_positions"]), bc.MAX_POSITIONS)

    def test_forward_never_overspends_and_respects_limits(self):
        data = synthetic()
        state = bc.blank_state()
        for i in range(bc.WARMUP, len(data["dates"])):
            bc.step(state, data, i)
            self.assertGreaterEqual(state["cash"], -1e-9)
            self.assertLessEqual(len(state["positions"]), bc.MAX_POSITIONS)
            sectors = [bc.INFO[s]["sector"] for s in state["positions"]]
            self.assertTrue(all(sectors.count(x) <= bc.MAX_PER_SECTOR for x in sectors))
        self.assertGreater(len(state["trades"]), 0)

    def test_round_trip_charges_all_costs(self):
        data = synthetic()
        state = bc.blank_state()
        i = len(data["dates"]) - 1
        close, rate = data["closes"]["AAPL"][i], data["fx"][i]
        self.assertTrue(bc.buy(state, "AAPL", 60.0, close, rate, "d"))
        trade = bc.sell(state, "AAPL", close, rate, "d", "TEST")
        self.assertLess(trade["pnl"], -2.0)  # two €1 commissions plus FX and spread
        self.assertAlmostEqual(state["cash"], 200.0 + trade["pnl"])

    def test_loss_making_company_is_excluded(self):
        data = synthetic()
        state = bc.blank_state()
        bc.refresh_fundamentals(state, lambda s: {"net_income_ttm": -1.0 if s == "NVDA" else 1.0, "as_of": "x"})
        rows = {r["symbol"]: r for r in bc.features(data, len(data["dates"]) - 1, state)}
        self.assertFalse(rows["NVDA"]["eligible"])
        self.assertEqual(state["fundamentals"]["NVDA"]["status"], "LOSS")

    def test_unreachable_fundamentals_do_not_block(self):
        state = bc.blank_state()
        def broken(_):
            raise RuntimeError("offline")
        bc.refresh_fundamentals(state, broken)
        self.assertTrue(all(bc.profitable(state, s) for s in bc.INFO))

    def test_no_stop_by_default_keeps_crashing_holding(self):
        data = synthetic(crash_symbol="NVDA")
        state = bc.blank_state()
        n = len(data["dates"])
        i = n - 45
        bc.buy(state, "NVDA", 60.0, data["closes"]["NVDA"][i], data["fx"][i], data["dates"][i])
        self.assertIsNone(state["positions"]["NVDA"]["stop_usd"])
        for j in range(i + 1, n):
            state["last_rebalance_month"] = data["dates"][j][:7]
            bc.step(state, data, j)
        self.assertIn("NVDA", state["positions"])
        self.assertFalse(any(t["reason"] == "TRAILING_STOP" for t in state["trades"]))

    def test_trailing_stop_sells_crashing_holding(self):
        self.addCleanup(setattr, bc, "TRAILING_STOP_PCT", bc.TRAILING_STOP_PCT)
        bc.TRAILING_STOP_PCT = 0.20
        data = synthetic(crash_symbol="NVDA")
        state = bc.blank_state()
        n = len(data["dates"])
        i = n - 45
        bc.buy(state, "NVDA", 60.0, data["closes"]["NVDA"][i], data["fx"][i], data["dates"][i])
        for j in range(i + 1, n):
            state["last_rebalance_month"] = data["dates"][j][:7]  # isolate the stop from monthly reviews
            bc.step(state, data, j)
        self.assertNotIn("NVDA", state["positions"])
        self.assertEqual(state["trades"][-1]["reason"], "TRAILING_STOP")

    def test_session_counts_only_after_the_us_close(self):
        open_ts = 1_795_700_000 - (1_795_700_000 % DAY) + 14 * 3600 + 1800  # 14:30 UTC open
        data = {"stamps": [open_ts - DAY, open_ts]}
        self.assertEqual(bc.completed_length(data, open_ts + 3 * 3600), 1)   # market still open
        self.assertEqual(bc.completed_length(data, open_ts + 6 * 3600 + 1800), 1)  # just closed
        self.assertEqual(bc.completed_length(data, open_ts + 7 * 3600), 2)   # 30 min after close

    def test_forward_benchmarks_start_with_the_account(self):
        data = synthetic()
        n = len(data["dates"])
        state = bc.blank_state()
        bc.run_forward(state, data, n - 30)
        self.assertEqual(state["forward_start_date"], data["dates"][n - 31])
        bc.run_forward(state, data, n)
        bench = bc.forward_benchmarks(state, data, n, bc.liquidation_equity(state, data, n - 1))
        self.assertEqual(bench["since"], data["dates"][n - 31])
        self.assertEqual(bench["trading_days"], 30)
        self.assertIsNone(bench["sp500_fund"])  # no fund prices in this synthetic set
        self.assertGreater(bench["equal_weight_18"]["equity"], 0)
        # Held from day 0 to day 0, the equal-weight basket only loses its entry costs.
        flat = bc.hold_value(data, list(bc.INFO), n - 1, n - 1, fixed_fees=False)
        self.assertLess(flat, bc.INITIAL_CAPITAL)
        self.assertGreater(flat, bc.INITIAL_CAPITAL * 0.99)

    def test_main_runs_inside_checkpoint(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as scratch:
            root = Path(scratch).resolve()
            seed(root)
            data = synthetic()
            originals = (bc.load_market, bc.refresh_fundamentals, bc.completed_length)
            bc.load_market = lambda: data
            bc.refresh_fundamentals = lambda state: None
            bc.completed_length = lambda d: len(d["dates"])
            try:
                cp.run_checkpoint(root, "bluechip-1", bc.main)
                cp.run_checkpoint(root, "bluechip-2", bc.main)
            finally:
                bc.load_market, bc.refresh_fundamentals, bc.completed_length = originals
            snapshot = cp.read_checkpoint(root)
            self.assertIn("dashboard/bluechip.json", snapshot["files"])
            out = json.loads((root / "dashboard/bluechip.json").read_text(encoding="utf-8"))
            self.assertTrue(out["paper_only"])
            self.assertFalse(out["real_trading_enabled"])
            self.assertEqual(out["decision"], "WAIT_NO_NEW_CANDLE")
            self.assertEqual(len(out["holdings"]), len(out["positions"]))
            self.assertEqual(len(out["universe"]), len(bc.INFO))


if __name__ == "__main__":
    unittest.main()
