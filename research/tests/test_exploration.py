import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import atlas_research as atlas
import explore_research as explore
from test_research import POLICY, STEP, candles, book


class ExplorationTests(unittest.TestCase):
    def setUp(self):
        self.p = copy.deepcopy(POLICY)
        self.rows = atlas.features(candles(80))
        self.now = self.rows[-1]["t"]+STEP+3
        self.market = {"BTC": self.rows}
        self.books = {"BTC": book(self.now, 123)}
        self.recipe = {"family":"discovered", "logic":"any", "conditions":[
            {"op":"rsi_gt", "value":25}, {"op":"atr_pct_gt", "value":.005}],
            "stop_atr":2., "target_atr":5., "max_hold_bars":24}
        self.state = explore.initial_state(self.p, self.now)

    def start(self):
        self.assertTrue(explore.cycle(self.state, [self.recipe], self.market, self.books, self.now, self.p))
        return next(iter(self.state["accounts"].values()))

    def test_rejected_risk_and_absent_historical_pass_do_not_block_paper(self):
        self.books["BTC"]["volume_eur_24h"] = 1
        self.books["BTC"]["bids"] = [["120", "1000", self.now]]
        self.books["BTC"]["asks"] = [["126", "1000", self.now]]
        row = self.start()
        self.assertIn("SPREAD", row["observed_risk_reasons"])
        self.assertIn("VOLUME", row["observed_risk_reasons"])
        self.assertEqual(row["account"]["position"]["lane"], explore.LANE)
        self.assertEqual(row["account"]["position"]["entry_at"], self.now)
        self.assertAlmostEqual(row["account"]["position"]["entry_price"],126*1.0002)
        self.assertFalse(row["validated"])
        self.assertNotIn("epochs", self.state)

    def test_current_fill_real_costs_and_loss_are_preserved(self):
        row = self.start()
        a = row["account"]
        self.assertAlmostEqual(a["cash"], 899.2)
        self.assertLess(a["equity"], 1000)
        now = self.now+300
        quotes = {"BTC": book(now, 50)}
        explore.cycle(self.state, [self.recipe], self.market, quotes, now, self.p)
        self.assertIsNone(a["position"])
        self.assertEqual(len(a["trades"]), 1)
        self.assertLess(a["trades"][0]["pnl"], -50)
        self.assertEqual(a["trades"][0]["lane"], explore.LANE)
        self.assertEqual(a["status"], "EXPLORATORY")
        self.assertEqual(a["last_action"], "PAPER_SELL_STOP")
        self.assertGreater(a["max_drawdown_pct"], 5)

    def test_same_slot_retries_and_same_signal_do_not_duplicate(self):
        row = self.start()
        before = copy.deepcopy(self.state)
        self.assertFalse(explore.cycle(self.state, [self.recipe], self.market, self.books, self.now, self.p))
        self.assertEqual(self.state, before)
        self.assertEqual(len(self.state["accounts"]), 1)
        now = self.now+300
        explore.cycle(self.state, [self.recipe], self.market, {"BTC":book(now,50)}, now, self.p)
        now += 300
        explore.cycle(self.state, [self.recipe], self.market, {"BTC":book(now,123)}, now, self.p)
        self.assertIsNone(row["account"]["position"])
        self.assertEqual(len(row["account"]["trades"]),1)
        self.assertEqual(row["account"]["last_action"],"WAIT_FOR_NEW_CANDLE")

    def test_bad_or_stale_book_never_fabricates_an_entry_or_exit(self):
        self.books["BTC"]["observed_at"] -= 100
        explore.cycle(self.state, [self.recipe], self.market, self.books, self.now, self.p)
        self.assertEqual(self.state["accounts"], {})
        self.state = explore.initial_state(self.p,self.now)
        self.books = {"BTC":book(self.now,123)}
        row = self.start()
        pos = copy.deepcopy(row["account"]["position"])
        explore.cycle(self.state, [], self.market, {}, self.now+300, self.p)
        self.assertEqual(row["account"]["position"],pos)
        self.assertEqual(row["account"]["trades"],[])
        self.assertTrue(row["account"]["equity_stale"])

    def test_no_signal_no_future_candle_and_invalid_recipe_never_force_entries(self):
        never = dict(self.recipe,logic="all",conditions=[{"op":"rsi_gt","value":80},{"op":"rsi_lt","value":20}])
        explore.cycle(self.state, [never,{"family":"eval"}], self.market, self.books, self.now, self.p)
        self.assertEqual(self.state["accounts"],{})
        state = explore.initial_state(self.p,self.now)
        explore.cycle(state,[self.recipe],self.market,self.books,self.now-STEP,self.p)
        self.assertEqual(state["accounts"],{})

    def test_losses_do_not_kill_account_and_cash_is_not_reset(self):
        row = self.start()
        a = row["account"]
        a["position"] = None
        a["cash"] = 800
        a["max_drawdown_pct"] = 20
        a["trades"] = [{"pnl":-40} for _ in range(5)]
        self.assertTrue(explore.cycle(self.state,[],self.market,{"BTC":book(self.now+300,123)},self.now+300,self.p))
        self.assertEqual(a["status"],"EXPLORATORY")
        self.assertEqual(a["cash"],800)
        a["cash"] = 20
        explore.cycle(self.state,[],self.market,{"BTC":book(self.now+600,123)},self.now+600,self.p)
        self.assertEqual(a["status"],"EXHAUSTED")
        self.assertEqual(a["cash"],20)
        self.assertEqual(len(a["trades"]),5)

    def test_contract_changes_fail_without_resetting_state(self):
        self.start()
        before = copy.deepcopy(self.state)
        p = dict(self.p,trade_eur=50.)
        with self.assertRaises(ValueError):
            explore.cycle(self.state,[],self.market,self.books,self.now+300,p)
        self.assertEqual(self.state,before)

    def test_report_declares_nonvalidated_independent_accounts(self):
        self.start()
        r = explore.report(self.state,self.p)
        self.assertEqual(r["summary"]["open"],1)
        self.assertEqual(r["signal_interval_minutes"],240)
        self.assertEqual(r["check_interval_minutes"],5)
        self.assertFalse(r["historical_pass_required"])
        self.assertFalse(r["risk_admission_required"])
        self.assertFalse(r["validated"])
        self.assertLess(r["summary"]["net_pnl_eur"],0)


if __name__ == "__main__":
    unittest.main()
