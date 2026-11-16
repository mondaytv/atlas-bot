import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import atlas_research as atlas
import signal_day as lane
from test_research import POLICY, BASE, book

STEP = 3600


def rising(n=120, swing=1.0):
    return [{"t": BASE+i*STEP, "o": 100+i*.1, "h": 100+i*.1+swing, "l": 100+i*.1-swing, "c": 100+i*.1, "v": 10000}
            for i in range(n)]


class SignalDayTests(unittest.TestCase):
    def setUp(self):
        self.p = copy.deepcopy(POLICY)
        self.rows = atlas.features(rising())
        self.now = self.rows[-1]["t"]+STEP+3
        self.state = lane.initial_state(self.p, self.now)
        self.mid = self.rows[-1]["c"]

    def run_cycle(self, now=None, mid=None, rows=None, books=None):
        now = self.now if now is None else now
        mid = self.mid if mid is None else mid
        rows = self.rows if rows is None else rows
        books = {s: book(now, mid) for s in lane.SYMBOLS} if books is None else books
        return lane.cycle(self.state, {"BTC": rows}, books, now, self.p)

    def test_policy_is_not_modified_and_lane_is_hourly_btc_eth(self):
        before = copy.deepcopy(self.p)
        q = lane.lane_policy(self.p)
        self.assertEqual(self.p, before)
        self.assertEqual(q["interval_minutes"], 60)
        self.assertEqual(list(q["symbols"]), ["BTC", "ETH"])
        self.assertEqual(q["fee_per_side"], .008)
        atlas.validate_policy(self.p)

    def test_signal_opens_one_virtual_position_with_frozen_costs(self):
        self.assertTrue(self.run_cycle())
        a = self.state["accounts"]["trend:kraken"]
        self.assertEqual(a["position"]["symbol"], "BTC")
        self.assertAlmostEqual(a["cash"], 899.2)
        self.assertLess(a["equity"], 1000)  # Entry and exit costs are visible immediately.
        for key in ("breakout:kraken", "pullback:kraken", "breakout:low", "pullback:low"):
            self.assertIsNone(self.state["accounts"][key]["position"])
            self.assertEqual(self.state["accounts"][key]["cash"], 1000)
        self.assertEqual(self.state["counters"]["trend:kraken"], {"signals": 1, "entered": 1, "skipped_costs": 0, "skipped_execution": 0})
        self.assertEqual(self.state["status"], "COLLECTING")
        self.assertEqual(self.state["study_end_at"], self.now+28*86400)

    def test_same_slot_is_idempotent(self):
        self.run_cycle()
        snapshot = copy.deepcopy(self.state)
        self.assertFalse(self.run_cycle())
        self.assertEqual(self.state, snapshot)

    def test_target_stop_and_time_exits(self):
        for mid, wait, reason, sign in ((self.mid*1.2, 300, "TARGET", 1), (self.mid*.9, 300, "STOP", -1), (self.mid, 24*3600, "MAX_HOLD", -1)):
            self.setUp()
            self.run_cycle()
            self.run_cycle(self.now+wait, mid, rows=[])
            a = self.state["accounts"]["trend:kraken"]
            self.assertIsNone(a["position"])
            trade = a["trades"][0]
            self.assertEqual(trade["reason"], reason)
            self.assertGreater(trade["pnl"]*sign, 0)
            self.assertAlmostEqual(a["cash"], 1000+trade["pnl"])
            self.assertAlmostEqual(a["equity"], a["cash"])
            r = lane.report(self.state, self.p)["tiers"]["kraken"]
            self.assertEqual(len(r["daily"]), 1)
            self.assertAlmostEqual(r["daily"][0]["pnl_eur"], trade["pnl"])
            self.assertAlmostEqual(r["summary"]["fees_eur"], trade["fees"])
            self.assertFalse(r["summary"]["validated"])
            self.assertFalse(lane.report(self.state, self.p)["real_orders_enabled"])

    def test_no_reentry_on_same_candle_after_close(self):
        self.run_cycle()
        self.run_cycle(self.now+300, self.mid*.9)
        self.run_cycle(self.now+600, self.mid)
        a = self.state["accounts"]["trend:kraken"]
        self.assertIsNone(a["position"])
        self.assertEqual(len(a["trades"]), 1)

    def test_target_smaller_than_twice_costs_is_skipped_not_traded(self):
        self.rows = atlas.features(rising(swing=.1))
        self.run_cycle()
        a = self.state["accounts"]["trend:kraken"]
        self.assertIsNone(a["position"])
        self.assertEqual(a["cash"], 1000)
        self.assertEqual(self.state["counters"]["trend:kraken"]["skipped_costs"], 1)
        self.run_cycle(self.now+300)
        self.assertEqual(self.state["counters"]["trend:kraken"]["signals"], 1)  # One evaluation per candle.

    def test_missing_book_never_fabricates_entry_or_exit(self):
        self.run_cycle(books={})
        self.assertEqual(self.state["status"], "WAITING_FOR_MARKET_DATA")
        self.assertIsNone(self.state["accounts"]["trend:kraken"]["position"])
        self.run_cycle(self.now+300)
        a = self.state["accounts"]["trend:kraken"]
        self.assertIsNotNone(a["position"])
        self.run_cycle(self.now+600, books={})
        self.assertIsNotNone(a["position"])
        self.assertTrue(a["equity_stale"])
        self.assertEqual(a["trades"], [])

    def test_stale_candle_gives_no_entry(self):
        self.run_cycle(self.now+2*STEP)
        self.assertIsNone(self.state["accounts"]["trend:kraken"]["position"])
        self.assertEqual(self.state["counters"]["trend:kraken"]["signals"], 0)

    def test_execution_limits_skip_entry(self):
        wide = {s: {"bids": [[str(self.mid-1), "1000", self.now]], "asks": [[str(self.mid+1), "1000", self.now]],
                    "observed_at": self.now, "volume_eur_24h": 10000000} for s in lane.SYMBOLS}
        self.run_cycle(books=wide)
        self.assertEqual(self.state["status"], "WAITING_FOR_MARKET_DATA")
        self.run_cycle(self.now+300)
        self.assertIsNotNone(self.state["accounts"]["trend:kraken"]["position"])

    def test_study_end_closes_freezes_and_never_validates(self):
        self.run_cycle()
        end = self.state["study_end_at"]
        self.run_cycle(end+5, self.mid*1.01, rows=[])
        a = self.state["accounts"]["trend:kraken"]
        self.assertEqual(a["trades"][0]["reason"], "STUDY_END")
        self.assertEqual(self.state["status"], "COMPLETED")
        frozen = copy.deepcopy(self.state["accounts"]), copy.deepcopy(self.state["benchmarks"])
        self.run_cycle(end+900, self.mid*2)
        self.assertEqual((self.state["accounts"], self.state["benchmarks"]), frozen)
        r = lane.report(self.state, self.p)
        for tier in r["tiers"].values():
            self.assertEqual(tier["summary"]["verdict"], "INSUFFICIENT_CLOSED_SAMPLE")
            self.assertFalse(tier["summary"]["validated"])

    def test_report_while_collecting_makes_no_conclusion(self):
        self.run_cycle()
        r = lane.report(self.state, self.p)
        for tier in r["tiers"].values():
            self.assertEqual(tier["summary"]["verdict"], "COLLECTING_NO_FINAL_CONCLUSION")
            self.assertIsNone(tier["summary"]["average_net_per_elapsed_day_eur"])
        self.assertTrue(r["paper_only"])
        self.assertTrue(r["tiers"]["low"]["hypothetical_costs"])
        self.assertFalse(r["tiers"]["kraken"]["hypothetical_costs"])

    def test_protocol_or_policy_drift_is_rejected_without_reset(self):
        self.run_cycle()
        snapshot = copy.deepcopy(self.state)
        changed = copy.deepcopy(self.p)
        changed["trade_eur"] = 50.0
        with self.assertRaises(ValueError):
            lane.cycle(self.state, {"BTC": self.rows}, {}, self.now+300, changed)
        self.assertEqual(self.state, snapshot)
        self.state["protocol_hash"] = "0"*64
        with self.assertRaises(ValueError):
            self.run_cycle(self.now+300)

    def test_cost_tiers_share_fills_and_differ_only_by_fee(self):
        self.run_cycle()
        a, b = self.state["accounts"]["trend:kraken"], self.state["accounts"]["trend:low"]
        self.assertEqual(a["position"]["entry_price"], b["position"]["entry_price"])
        self.assertEqual(a["position"]["qty"], b["position"]["qty"])
        self.assertAlmostEqual(b["cash"], 899.75)
        self.run_cycle(self.now+300, self.mid*1.2, rows=[])
        ta, tb = a["trades"][0], b["trades"][0]
        self.assertEqual(ta["exit_price"], tb["exit_price"])
        self.assertAlmostEqual(tb["pnl"]-ta["pnl"], ta["fees"]-tb["fees"])
        self.assertAlmostEqual(tb["fees"]/ta["fees"], .0025/.008)
        r = lane.report(self.state, self.p)
        self.assertAlmostEqual(r["cost_effect_net_eur"], tb["pnl"]-ta["pnl"])

    def test_signal_too_small_for_kraken_costs_can_pass_only_in_low_cost_scenario(self):
        self.rows = atlas.features(rising(swing=.2))
        self.run_cycle()
        self.assertIsNone(self.state["accounts"]["trend:kraken"]["position"])
        self.assertEqual(self.state["counters"]["trend:kraken"]["skipped_costs"], 1)
        self.assertIsNotNone(self.state["accounts"]["trend:low"]["position"])

    def test_kraken_tier_fee_is_the_frozen_atlas_fee(self):
        self.assertEqual(lane.COST_TIERS["kraken"]["fee_per_side"], self.p["fee_per_side"])
        self.assertEqual(lane.lane_policy(self.p, "low")["fee_per_side"], .0025)
        self.assertEqual(self.p["fee_per_side"], .008)

    def test_existing_paired_protocol_hash_is_untouched(self):
        import paired_paper
        self.assertEqual(atlas.digest(paired_paper.protocol(self.p)),
                         "f0dab36558886da30d05bd4437cbb9d2aa02d10f1fe3a3386fb9ba698ddb6e85")


if __name__ == "__main__":
    unittest.main()
