import copy
import importlib.util
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("atlas_research", ROOT / "atlas_research.py")
lab = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lab)
POLICY = json.loads((ROOT / "policy.json").read_text())
STEP = 14400
BASE = 1700006400  # UTC four-hour boundary


def candles(n=720, offset=0):
    out = []
    for i in range(n):
        price = 100 + i * .04 + math.sin(i / 7) * 6 + math.sin(i / 23) * 9 + offset
        out.append({"t": BASE + i * STEP, "o": price - .1, "h": price + 1.4,
                    "l": price - 1.4, "c": price, "v": 10000 + (i % 7) * 1000})
    return out


def book(now, mid=100):
    return {"bids": [[str(mid - .01), "1000", now]], "asks": [[str(mid + .01), "1000", now]],
            "observed_at": now, "volume_eur_24h": 10000000}


def recipe():
    return {"family": "trend", "fast": 5, "slow": 20, "momentum": 3,
            "stop_atr": 2, "target_atr": 5, "max_hold_bars": 12,
            "volume_filter": False, "trend_filter": False}


def screening_fixture(state, now, candidates):
    epoch = {"id": 1, "dataset_hash": "screening-test-dataset", "train": [now - 100 * STEP, now - 2 * STEP]}
    state["epochs"].append(epoch)
    historical = {"closed_trades": 12, "net_pnl_eur": 10, "profit_factor": 1.5,
                  "profit_factor_no_losses": False, "max_drawdown_pct": 2, "single_trade_profit_share": .2,
                  "single_asset_profit_share": .4, "buy_hold_excess_eur": 3}
    return {
        "version": "atlas-screen-v1", "mode": "PAPER_HISTORICAL_SCREEN_ONLY", "epoch": 1,
        "epoch_dataset_hash": epoch["dataset_hash"], "policy_hash": state["policy_hash"],
        "screen_from": lab.iso(now - 100 * STEP), "screen_to": lab.iso(now - 51 * STEP),
        "recheck_from": lab.iso(now - 50 * STEP), "recheck_to": lab.iso(now - 2 * STEP),
        "generated_at": lab.iso(now - 1), "candidates": [
            {"id": lab.digest(r)[:20], "recipe": r, "screen": historical.copy(),
             "historical_recheck": historical.copy(), "recheck_gates": {"passed": True}}
            for r in candidates
        ],
    }


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.p = copy.deepcopy(POLICY)

    def test_screened_candidate_runs_only_on_future_signal_and_closes(self):
        n = 80
        market = [{"t": BASE + i * STEP, "o": 100+i*.3, "h": 101+i*.3, "l": 99+i*.3,
                   "c": 100+i*.3, "v": 100000.0} for i in range(n + 2)]
        now = BASE + n * STEP + 3
        state = lab.initial_state(self.p, now)
        chosen = dict(recipe(), volume_ratio=0)
        backup = dict(chosen, max_hold_bars=24)
        screen = screening_fixture(state, now, [chosen, backup])
        quotes = {s: book(now, 125) for s in self.p["symbols"]}
        original = copy.deepcopy(state["shadow"])
        self.assertTrue(lab.cycle(state, {"BTC": market[:n]}, quotes, now, self.p, screening=screen))
        self.assertEqual(state["shadow"], original)
        self.assertEqual(len(state["screening_shadow"]), 1)
        cid = "screen:" + lab.digest(chosen)[:20]
        trial = state["screening_shadow"][cid]["account"]
        self.assertIsNone(trial["position"])
        self.assertFalse(lab.cycle(state, {"BTC": market[:n]}, quotes, now, self.p, screening=screen))

        opening = now + STEP
        quotes = {s: book(opening, 125) for s in self.p["symbols"]}
        lab.cycle(state, {"BTC": market[n:n+1]}, quotes, opening, self.p, screening=screen)
        self.assertEqual(trial["position"]["symbol"], "BTC")
        self.assertEqual(trial["position"]["lane"], "FUTURE_SHADOW_PAPER")
        self.assertEqual(trial["position"]["entry_at"], opening)
        self.assertEqual(trial["position"]["entry_notional"], 100)
        self.assertFalse(lab.cycle(state, {"BTC": market[n:n+1]}, quotes, opening, self.p, screening=screen))
        self.assertEqual(len(state["screening_shadow"]), 1)

        closing = opening + STEP
        quotes = {s: book(closing, 117) for s in self.p["symbols"]}
        lab.cycle(state, {"BTC": market[n+1:]}, quotes, closing, self.p, screening=screen)
        self.assertIsNone(trial["position"])
        self.assertEqual(len(trial["trades"]), 1)
        self.assertEqual(trial["trades"][0]["reason"], "STOP")
        self.assertGreater(trial["trades"][0]["fees"], 0)
        published = lab.report(state, self.p)
        self.assertEqual(published["shadow"], [])
        self.assertEqual(published["screening_paper"]["accounts"][0]["forward"]["closed_trades"], 1)
        trial["status"] = "RETIRED"
        self.assertEqual(lab.advance_screening_paper(state, screen, {}, quotes, closing, self.p), "ACTIVE")
        self.assertIn("screen:" + lab.digest(backup)[:20], state["screening_shadow"])

    def test_screening_handoff_requires_current_passing_evidence_and_fresh_book(self):
        now = BASE + 5
        state = lab.initial_state(self.p, now)
        result = screening_fixture(state, now, [dict(recipe(), volume_ratio=0)])
        quotes = {s: book(now) for s in self.p["symbols"]}
        self.assertEqual(lab.advance_screening_paper(state, result, {}, {}, now, self.p), "WAITING_FOR_FRESH_BOOK")
        self.assertFalse(state["screening_shadow"])
        old = dict(result, epoch_dataset_hash="stale")
        self.assertEqual(lab.advance_screening_paper(state, old, {}, quotes, now, self.p), "WAITING_FOR_SCREENING")
        bad = copy.deepcopy(result)
        bad["candidates"][0]["historical_recheck"]["net_pnl_eur"] = -1
        self.assertEqual(lab.advance_screening_paper(state, bad, {}, quotes, now, self.p), "NO_ELIGIBLE_CANDIDATE")
        self.assertFalse(state["screening_shadow"])

    def test_screening_volume_filter_preserves_frozen_multiplier(self):
        f = dict(t=BASE, atr=2, v=120, volume_ma=100, c=12, sma5=11, sma20=10, mom3=.1)
        regular = dict(recipe(), volume_filter=True)
        screened = dict(regular, volume_ratio=1.25)
        self.assertTrue(lab.signal(regular, f))
        self.assertFalse(lab.signal(screened, f))
        f["v"] = 130
        self.assertTrue(lab.signal(screened, f))

    def test_paper_and_frozen_cost_contract_fail_closed(self):
        for key, value in (("paper_only", False), ("original_accounts_writable", True),
                           ("auto_transfer_to_original_models", True), ("fee_per_side", .001)):
            p = copy.deepcopy(self.p)
            p[key] = value
            with self.assertRaises(ValueError):
                lab.validate_policy(p)

    def test_no_authenticated_endpoint_or_executable_recipe(self):
        with self.assertRaises(ValueError):
            lab.public_get("AddOrder", {})
        with self.assertRaises(ValueError):
            lab.canonical({"family": "eval"})

    def test_unfinished_candle_removed_and_invalid_values_rejected(self):
        rows = [[BASE, "100", "102", "99", "101", "100", "5", 1],
                [BASE + STEP, "101", "103", "99", "102", "100", "5", 1]]
        self.assertEqual(len(lab.normalize_candles(rows, BASE + STEP + 1, STEP)), 1)
        rows[0][2] = "NaN"
        with self.assertRaises(ValueError):
            lab.normalize_candles(rows, BASE + 3 * STEP, STEP)

    def test_feature_values_and_signals_do_not_change_when_future_appended(self):
        rows = candles()
        short, long = lab.features(rows[:300]), lab.features(rows)
        self.assertEqual(short, long[:300])
        r = recipe()
        self.assertEqual([lab.signal(r, f) for f in short], [lab.signal(r, f) for f in long[:300]])

    def test_deterministic_canonical_unique_bounded_generation_and_mutation(self):
        first = lab.generate(self.p, 1)
        self.assertEqual(first, lab.generate(self.p, 1))
        self.assertEqual(len(first), self.p["candidate_budget"])
        self.assertNotEqual(first, lab.generate(self.p, 2, list(first.values())[:3]))
        self.assertEqual(len(set(lab.digest(r) for r in first.values())), len(first))
        second = lab.generate(self.p, 2, list(first.values())[:3], excluded=first)
        self.assertEqual(len(second), self.p["candidate_budget"])
        self.assertFalse(set(first).intersection(second))

    def test_explicit_costs_round_trip_account_and_no_double_slippage(self):
        a = lab.account(self.p, BASE)
        f = lab.features(candles(80))[-1]
        lab.enter(a, recipe(), "BTC", f, 100, BASE, self.p, "TEST")
        self.assertAlmostEqual(a["cash"], 899.2)
        lab.close(a, 100, BASE + STEP, "TEST", self.p)
        lab.mark(a, 0, self.p)
        self.assertAlmostEqual(a["equity"], 998.4)
        self.assertAlmostEqual(a["trades"][0]["fees"], 1.6)
        q = lab.execution(book(BASE), self.p, BASE)
        self.assertAlmostEqual(q["buy"], 100.01 * 1.0002)
        self.assertAlmostEqual(q["sell"], 99.99 * .9998)

    def test_book_filters_freshness_and_missing_depth_fail_closed(self):
        b = book(BASE)
        with self.assertRaises(ValueError):
            lab.execution(b, self.p, BASE + 91)
        b["asks"][0][0] = "110"
        self.assertFalse(lab.execution(b, self.p, BASE)["entry_ok"])
        b = book(BASE)
        b["asks"][0][1] = ".00001"
        with self.assertRaises(ValueError):
            lab.execution(b, self.p, BASE)

    def test_one_position_no_leverage(self):
        a = lab.account(self.p, BASE)
        f = lab.features(candles(80))[-1]
        self.assertTrue(lab.enter(a, recipe(), "BTC", f, 100, BASE, self.p, "TEST"))
        self.assertFalse(lab.enter(a, recipe(), "ETH", f, 100, BASE, self.p, "TEST"))

    def test_historical_folds_ignore_future_and_use_next_open(self):
        rows = candles()
        market = {"BTC": lab.features(rows)}
        times = [x["t"] for x in rows]
        m1 = lab.backtest(recipe(), market, times, 60, 400, self.p)
        for row in rows[400:]:
            row.update(o=100000, h=100001, l=99999, c=100000)
        m2 = lab.backtest(recipe(), {"BTC": lab.features(rows)}, times, 60, 400, self.p)
        self.assertEqual(m1, m2)
        seen = []
        original_enter = lab.enter
        def capture(a, r, s, f, price, now, p, lane):
            seen.append((f["t"], now, price))
            return original_enter(a, r, s, f, price, now, p, lane)
        with patch.object(lab, "enter", side_effect=capture):
            lab.backtest(recipe(), market, times, 60, 120, self.p)
        self.assertTrue(seen)
        for signal_t, entry_t, price in seen:
            self.assertEqual(entry_t - signal_t, STEP)
            i = times.index(entry_t)
            self.assertAlmostEqual(price, rows[i]["o"] * 1.0005)

    def test_stop_before_target_same_bar(self):
        rows = candles(80)
        rows[61].update(o=100, h=200, l=1, c=100)
        with patch.object(lab, "signal", return_value=True):
            market = {"BTC": lab.features(rows)}
            times = [x["t"] for x in rows]
            seen = []
            original_close = lab.close
            def capture(a, price, now, reason, p):
                seen.append(reason)
                return original_close(a, price, now, reason, p)
            with patch.object(lab, "close", side_effect=capture):
                lab.backtest(recipe(), market, times, 61, 62, self.p)
            self.assertEqual(seen, ["STOP"])

    def test_nomination_frozen_before_holdout_and_not_reselected(self):
        p = copy.deepcopy(self.p)
        p["candidate_budget"], p["validation_budget"] = 12, 6
        rows = candles()
        market = {"BTC": lab.features(rows)}
        times = [x["t"] for x in rows]
        s1, s2 = lab.initial_state(p, BASE), lab.initial_state(p, BASE)
        lab.discover(s1, market, times, times[-1] + STEP, p)
        changed = copy.deepcopy(rows)
        for i, row in enumerate(changed[-140:]):
            row.update(o=10000 + i, h=11000 + i, l=9000 + i, c=10000 + i)
        lab.discover(s2, {"BTC": lab.features(changed)}, times, times[-1] + STEP, p)
        self.assertEqual(s1["epochs"][0]["nominees_before_holdout"], s2["epochs"][0]["nominees_before_holdout"])
        self.assertFalse(lab.discover(s1, market, times, times[-1] + 2 * STEP, p))
        self.assertEqual(len(s1["epochs"]), 1)
        self.assertLess(s1["epochs"][0]["validation"][1], s1["epochs"][0]["holdout"][0])

    def test_zero_trades_insufficient_not_validated_no_infinity_json(self):
        a = lab.account(self.p, BASE)
        m = lab.metrics(a, self.p)
        self.assertEqual(lab.gates(m, self.p)["status"], "INSUFFICIENT_SAMPLE")
        self.assertIsNone(m["buy_hold_excess_eur"])
        json.dumps(m, allow_nan=False)

    def test_forward_never_backfills_old_signal_and_uses_current_book(self):
        rows = lab.features(candles(80))
        now = rows[-1]["t"] + STEP + 10
        a = lab.account(self.p, now)
        with patch.object(lab, "signal", return_value=True):
            lab.forward_step(a, recipe(), {"BTC": rows}, {"BTC": book(now)}, now, self.p)
            self.assertIsNone(a["position"])
            new = lab.features(candles(81))
            later = new[-1]["t"] + STEP + 10
            lab.forward_step(a, recipe(), {"BTC": new}, {"BTC": book(later, 123)}, later, self.p)
            self.assertIsNotNone(a["position"])
            self.assertAlmostEqual(a["position"]["entry_price"], 123.01 * 1.0002)
            self.assertEqual(a["position"]["entry_at"], later)

    def test_missing_book_blocks_exit_and_keeps_position_not_fabricated(self):
        a = lab.account(self.p, BASE)
        f = lab.features(candles(80))[-1]
        lab.enter(a, recipe(), "BTC", f, 100, BASE, self.p, "TEST")
        lab.forward_step(a, recipe(), {"BTC": [f]}, {}, BASE + STEP, self.p)
        self.assertIsNotNone(a["position"])
        self.assertTrue(a["equity_stale"])
        self.assertEqual(a["last_action"], "EXIT_BLOCKED_MISSING_FRESH_BOOK")

    def test_no_invented_forward_benchmark_start(self):
        a = lab.account(self.p, BASE)
        books = {s: book(BASE + STEP) for s in self.p["symbols"]}
        lab.update_benchmark(a, books, BASE + STEP, self.p)
        self.assertIsNone(a["buy_hold_pnl_eur"])
        self.assertFalse(a["benchmark_start"])

    def test_retry_same_bucket_no_duplicate_trial_or_account(self):
        p = copy.deepcopy(self.p)
        p["candidate_budget"], p["validation_budget"] = 12, 6
        rows = candles()
        now = rows[-1]["t"] + STEP + 10
        data = {s: copy.deepcopy(rows) for s in p["symbols"]}
        books = {s: book(now) for s in p["symbols"]}
        state = lab.initial_state(p, now)
        self.assertTrue(lab.cycle(state, data, books, now, p))
        before = copy.deepcopy(state)
        self.assertFalse(lab.cycle(state, data, books, now + 1, p))
        self.assertEqual(state, before)
        self.assertEqual(len(state["epochs"]), 1)
        self.assertEqual(len(state["shadow"]), 3)
        self.assertTrue(all(a.get("buy_hold_pnl_eur") is not None for a in state["shadow"].values()))

    def test_gap_or_policy_change_does_not_start_experiment(self):
        rows = candles()
        rows.pop(300)
        data = {s: copy.deepcopy(rows) for s in self.p["symbols"]}
        now = rows[-1]["t"] + STEP + 10
        state = lab.initial_state(self.p, now)
        lab.cycle(state, data, {}, now, self.p)
        self.assertEqual(len(state["epochs"]), 0)
        self.assertIn("research", state["errors"])
        p = copy.deepcopy(self.p)
        p["gate"]["minimum_closed_trades"] = 1
        with self.assertRaises(ValueError):
            lab.cycle(state, data, {}, now + STEP, p)

    def test_candle_revision_tracked_without_rewriting_recorded_evidence(self):
        state = lab.initial_state(self.p, BASE)
        rows = candles(80)
        lab.cycle(state, {"BTC": rows}, {}, rows[-1]["t"] + STEP + 1, self.p)
        changed = copy.deepcopy(rows)
        changed[5]["c"] += .01
        lab.cycle(state, {"BTC": changed}, {}, rows[-1]["t"] + 2 * STEP + 1, self.p)
        self.assertEqual(state["candle_revisions"], {"BTC": 1})
        self.assertEqual(state["cache"]["BTC"][5], changed[5])
        self.assertIn("BTC_revision", state["errors"])

    def test_research_kill_keeps_history_and_original_has_no_io(self):
        a = lab.account(self.p, BASE)
        a["max_drawdown_pct"] = 8
        lab.forward_status(a, self.p, BASE + STEP)
        self.assertEqual(a["status"], "RESEARCH_STOPPED")
        self.assertIn("trades", a)
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            path = Path(directory) / "state.json"
            lab.atomic_json(path, a)
            self.assertEqual(json.loads(path.read_text()), a)
            before = path.read_bytes()
            with self.assertRaises(ValueError):
                lab.atomic_json(path, {"invalid": float("nan")})
            self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
