import copy
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import atlas_research as atlas
import discovery_rules as rules
from test_research import POLICY, BASE, STEP, book, candles, screening_fixture


class FormulaTests(unittest.TestCase):
    def test_unique_deterministic_search_without_repeating_entry_formulas(self):
        first = [rules.entry_at(i, 123456) for i in range(1200)]
        second = [rules.entry_at(i, 123456) for i in range(1200, 2400)]
        ids = [atlas.digest(entry) for entry in first+second]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(first[57], rules.entry_at(57, 123456))
        self.assertTrue(all(rules.valid_entry(entry) for entry in first))
        with self.assertRaises(ValueError):
            rules.entry_at(rules.SPACE, 1)

    def test_entry_language_rejects_executable_or_unknown_conditions(self):
        entry = rules.entry_at(10, 20)
        bad = copy.deepcopy(entry)
        bad["conditions"][0] = {"op": "eval", "value": "__import__('os')"}
        self.assertFalse(rules.valid_entry(bad))
        bad = {"family": "discovered", "logic": "all",
               "conditions": [{"op": "price_above", "value": 3.0}, {"op": "rsi_gt", "value": 25}]}
        self.assertFalse(rules.valid_entry(bad))

    def test_discovery_signal_admits_at_current_book_without_old_price_fill(self):
        p = copy.deepcopy(POLICY)
        rows = atlas.features(candles(80))
        now = rows[-1]["t"]+STEP+3
        state = atlas.initial_state(p, now)
        recipe = {"family": "discovered", "logic": "any",
                  "conditions": [{"op": "rsi_gt", "value": 25}, {"op": "atr_pct_gt", "value": .005}],
                  "stop_atr": 2., "target_atr": 5., "max_hold_bars": 24}
        evidence = screening_fixture(state, now, [recipe])
        evidence["origin"] = rules.VERSION
        quotes = {s: book(now, 123) for s in p["symbols"]}
        self.assertEqual(atlas.advance_screening_paper(state, evidence, {"BTC": rows}, quotes, now, p), "ACTIVE")
        account = next(iter(state["screening_shadow"].values()))["account"]
        self.assertIsNotNone(account["position"])
        self.assertAlmostEqual(account["position"]["entry_price"], 123.01*1.0002)
        self.assertEqual(account["position"]["entry_at"], now)
        self.assertEqual(account["position"]["lane"], "FUTURE_SHADOW_PAPER")

    def test_public_claim_cannot_override_private_historical_gates(self):
        p = copy.deepcopy(POLICY)
        state = atlas.initial_state(p, BASE)
        rows = candles()
        state["cache"] = {s: copy.deepcopy(rows) for s in p["symbols"]}
        state["epochs"] = [{"id": 1, "dataset_hash": "fixture", "train": [rows[60]["t"], rows[439]["t"]]}]
        recipe = {"family": "discovered", "logic": "all",
                  "conditions": [{"op": "rsi_lt", "value": 20}, {"op": "rsi_gt", "value": 80}],
                  "stop_atr": 2., "target_atr": 5., "max_hold_bars": 24}
        market = {s: atlas.features(rows[:440]) for s in sorted(p["symbols"])}
        input_hash = atlas.digest({s: [[f[k] for k in ("t","o","h","l","c","v")] for f in fs] for s, fs in market.items()})
        proposal = {"version": rules.VERSION, "epoch": 1, "epoch_dataset_hash": "fixture",
                    "policy_hash": state["policy_hash"], "training_input_hash": input_hash,
                    "candidates": [{"id": atlas.digest(recipe)[:20], "recipe": recipe, "recheck_gates": {"passed": True}}]}
        result = atlas.verify_discovery_proposals(state, proposal, p, rows[-1]["t"]+STEP)
        self.assertEqual(result["candidates"], [])
        proposal["training_input_hash"] = "different-data"
        self.assertIsNone(atlas.verify_discovery_proposals(state, proposal, p, rows[-1]["t"]+STEP))
        proposal["training_input_hash"] = input_hash
        proposal["candidates"] = [{"id":"bad","recipe":[]}]
        self.assertEqual(atlas.verify_discovery_proposals(state, proposal, p, rows[-1]["t"]+STEP)["candidates"],[])
        self.assertFalse(atlas.valid_screening_recipe([]))


@unittest.skipUnless(importlib.util.find_spec("numpy") and importlib.util.find_spec("numba"), "Compiled screening dependencies are optional in the PAPER job")
class DiscoveryEngineTests(unittest.TestCase):
    def test_generated_formula_masks_and_compiled_fills_match_private_engine(self):
        import numpy as np
        import evolve_research as discovery
        p = copy.deepcopy(POLICY)
        data = candles(350)
        market = {s: atlas.features(copy.deepcopy(data)) for s in sorted(p["symbols"])}
        timeline = [row["t"] for row in data]
        entries = [rules.entry_at(i, 12345678) for i in range(40)]
        paths = discovery.input_paths(market, 60, 250, entries)
        prices = np.array([[[f["o"], f["h"], f["l"], f["c"], f.get("atr",0)] for f in rows] for rows in market.values()])
        args = (p["initial_capital_eur"],p["trade_eur"],p["fee_per_side"],p["historical_slippage_per_side"])
        self.assertTrue(paths)
        for entry, path in paths[:8]:
            expected = [next((i for i, rows in enumerate(market.values()) if atlas.signal(entry, rows[k-1])), -1)
                        for k in range(60,250)]
            self.assertEqual(path.tolist(), expected)
            recipe = dict(entry, stop_atr=2., target_atr=5., max_hold_bars=24)
            result = atlas.backtest(recipe, market, timeline, 60, 250, p)
            net, dd, closed, _, _, _ = discovery.engine.evaluate_path(prices,path,60,2.,5.,24,*args)
            self.assertAlmostEqual(net,result["net_pnl_eur"],places=8)
            self.assertAlmostEqual(dd,result["max_drawdown_pct"],places=8)
            self.assertEqual(closed,result["closed_trades"])

    def test_successive_batches_keep_memory_and_skip_identical_slot_retry(self):
        import numpy as np
        import evolve_research as discovery
        p = copy.deepcopy(POLICY)
        state = atlas.initial_state(p, BASE)
        rows = candles()
        state["cache"] = {s: copy.deepcopy(rows) for s in p["symbols"]}
        state["epochs"] = [{"id": 1, "dataset_hash": "fixture", "train": [rows[60]["t"], rows[439]["t"]]}]
        with patch.object(discovery, "ENTRY_BATCH", 12), \
             patch.object(discovery.engine, "STOPS", np.array([2.])), \
             patch.object(discovery.engine, "TARGETS", np.array([5.])), \
             patch.object(discovery.engine, "HOLDS", np.array([24])):
            a, memory = discovery.run(state, p, {}, 100)
            before = copy.deepcopy(memory)
            retry, memory = discovery.run(state, p, memory, 100)
            self.assertEqual(retry, a)
            self.assertEqual(memory, before)
            b, memory = discovery.run(state, p, memory, 101)
            self.assertEqual(a["new_entry_rules"], 12)
            self.assertEqual(len(a["exploration_recipes"]),12)
            self.assertTrue(all(atlas.valid_screening_recipe(r) for r in a["exploration_recipes"]))
            self.assertEqual(b["total_entry_rules"], 24)
            self.assertEqual(memory["batches"], 2)
            self.assertEqual(b["total_simulations"], a["executed_simulations"]+b["executed_simulations"])
            self.assertEqual(a["training_input_hash"], b["training_input_hash"])
            self.assertLess(a["candidates_rechecked"], 4)


if __name__ == "__main__":
    unittest.main()
