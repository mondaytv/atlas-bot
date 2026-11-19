import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import atlas_research as atlas
import trend_v3 as lane
from test_research import POLICY, book

DAY = 86400
BASE = 19675*DAY  # UTC day boundary


def series(n=120, slope=.5, swing=1.0):
    return [{"t": BASE+i*DAY, "o": 100+i*slope, "h": 100+i*slope+swing, "l": 100+i*slope-swing, "c": 100+i*slope, "v": 10000}
            for i in range(n)]


class TrendV3Tests(unittest.TestCase):
    def setUp(self):
        self.p = copy.deepcopy(POLICY)
        self.raw = series()
        self.rows = atlas.features(self.raw)
        self.now = self.rows[-1]["t"]+DAY+3
        self.state = lane.initial_state(self.p, self.now)
        self.mid = self.rows[-1]["c"]

    def run_cycle(self, now=None, mid=None, rows=None, books=None):
        now = self.now if now is None else now
        mid = self.mid if mid is None else mid
        rows = self.rows if rows is None else rows
        books = {s: book(now, mid) for s in lane.SYMBOLS} if books is None else books
        return lane.cycle(self.state, {"BTC": rows}, books, now, self.p)

    def next_day(self, close):
        raw = self.raw+[{"t": self.raw[-1]["t"]+DAY, "o": close, "h": close+1, "l": close-1, "c": close, "v": 10000}]
        return atlas.features(raw)

    def test_policy_is_not_modified_and_lane_is_daily_btc_eth(self):
        before = copy.deepcopy(self.p)
        q = lane.lane_policy(self.p)
        self.assertEqual(self.p, before)
        self.assertEqual(q["interval_minutes"], 1440)
        self.assertEqual(list(q["symbols"]), ["BTC", "ETH"])
        self.assertEqual(q["fee_per_side"], .008)
        atlas.validate_policy(self.p)

    def test_uptrend_trend_rule_enters_with_frozen_costs_and_no_target(self):
        self.assertTrue(self.run_cycle())
        a = self.state["accounts"]["trend:kraken"]
        self.assertEqual(a["position"]["symbol"], "BTC")
        self.assertIsNone(a["position"]["target"])
        self.assertAlmostEqual(a["position"]["stop"], a["position"]["entry_price"]-3*self.rows[-1]["atr"])
        self.assertAlmostEqual(a["cash"], 899.2)
        for key in ("breakout:kraken", "pullback:kraken"):
            self.assertIsNone(self.state["accounts"][key]["position"])
        self.assertEqual(self.state["counters"]["trend:kraken"]["entered"], 1)
        self.assertEqual(self.state["status"], "COLLECTING")
        self.assertEqual(self.state["study_end_at"], self.now+90*DAY)
        self.assertTrue(self.state["regime"]["BTC"]["trend_up"])

    def test_downtrend_is_blocked_and_counted(self):
        self.raw = series(slope=-.5)
        self.rows = atlas.features(self.raw)
        self.mid = self.rows[-1]["c"]
        self.run_cycle()
        for key, a in self.state["accounts"].items():
            self.assertIsNone(a["position"])
            self.assertEqual(a["cash"], 1000)
            self.assertEqual(self.state["counters"][key]["blocked_by_trend_filter"], 1)
            self.assertEqual(a["last_action"], "TREND_FILTER_KEEPS_CASH")
        self.assertFalse(self.state["regime"]["BTC"]["trend_up"])
        self.run_cycle(self.now+300)
        self.assertEqual(self.state["counters"]["trend:kraken"]["candles_checked"], 1)  # Once per candle.

    def test_same_slot_is_idempotent(self):
        self.run_cycle()
        snapshot = copy.deepcopy(self.state)
        self.assertFalse(self.run_cycle())
        self.assertEqual(self.state, snapshot)

    def test_stop_exit_at_observed_bid(self):
        self.run_cycle()
        self.run_cycle(self.now+300, self.mid-10, rows=self.rows)
        a = self.state["accounts"]["trend:kraken"]
        self.assertIsNone(a["position"])
        self.assertEqual(a["trades"][0]["reason"], "STOP")
        self.assertLess(a["trades"][0]["pnl"], 0)
        self.assertAlmostEqual(a["cash"], 1000+a["trades"][0]["pnl"])

    def test_trend_exit_only_on_a_new_daily_close_below_the_line(self):
        self.run_cycle()
        self.run_cycle(self.now+300)  # Same candle: no rule exit.
        self.assertIsNotNone(self.state["accounts"]["trend:kraken"]["position"])
        below = self.rows[-1]["sma50"]-2
        rows = self.next_day(below)
        self.run_cycle(self.now+DAY, self.mid, rows=rows)
        a = self.state["accounts"]["trend:kraken"]
        self.assertIsNone(a["position"])
        self.assertEqual(a["trades"][0]["reason"], "TREND_EXIT")

    def test_new_close_above_the_line_keeps_the_trade_and_no_target_exit(self):
        self.run_cycle()
        rows = self.next_day(self.mid*1.3)
        self.run_cycle(self.now+DAY, self.mid*1.3, rows=rows)
        a = self.state["accounts"]["trend:kraken"]
        self.assertIsNotNone(a["position"])
        self.assertGreater(a["equity"], 1000)

    def test_missing_book_never_fabricates_entry_or_exit(self):
        self.run_cycle(books={})
        self.assertEqual(self.state["status"], "WAITING_FOR_MARKET_DATA")
        self.run_cycle(self.now+300)
        a = self.state["accounts"]["trend:kraken"]
        self.assertIsNotNone(a["position"])
        self.run_cycle(self.now+600, books={})
        self.assertIsNotNone(a["position"])
        self.assertTrue(a["equity_stale"])
        self.assertEqual(a["trades"], [])

    def test_stale_candle_gives_no_entry(self):
        self.run_cycle(self.now+2*DAY)
        self.assertIsNone(self.state["accounts"]["trend:kraken"]["position"])
        self.assertEqual(self.state["counters"]["trend:kraken"]["signals"], 0)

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
        for tier in lane.report(self.state, self.p)["tiers"].values():
            self.assertEqual(tier["summary"]["verdict"], "INSUFFICIENT_CLOSED_SAMPLE")
            self.assertFalse(tier["summary"]["validated"])

    def test_report_while_collecting_makes_no_conclusion(self):
        self.run_cycle()
        r = lane.report(self.state, self.p)
        self.assertTrue(r["paper_only"])
        self.assertFalse(r["real_orders_enabled"])
        self.assertTrue(r["protocol"]["designed_after_seeing_losses"])
        for tier in r["tiers"].values():
            self.assertEqual(tier["summary"]["verdict"], "COLLECTING_NO_FINAL_CONCLUSION")
            self.assertEqual(tier["summary"]["cash_pnl_eur"], 0.0)
        self.assertTrue(r["tiers"]["low"]["hypothetical_costs"])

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
        self.assertAlmostEqual(b["cash"], 899.75)
        self.run_cycle(self.now+300, self.mid-10)
        self.assertAlmostEqual(b["trades"][0]["fees"]/a["trades"][0]["fees"], .0025/.008)

    def test_breakout_and_pullback_signals(self):
        rows = atlas.features(series())
        self.assertFalse(lane.entry_signal("breakout", rows))
        jump = series()
        jump[-1] = dict(jump[-1], c=jump[-1]["c"]+5, h=jump[-1]["c"]+6)
        self.assertTrue(lane.entry_signal("breakout", atlas.features(jump)))
        dip = series()
        dip[-2] = dict(dip[-2], c=dip[-2]["c"]-8, l=dip[-2]["c"]-9)
        self.assertTrue(lane.entry_signal("pullback", atlas.features(dip)))
        self.assertFalse(lane.entry_signal("trend", atlas.features(series(slope=-.5))))

    def test_existing_protocol_hashes_are_untouched(self):
        import paired_paper
        self.assertEqual(atlas.digest(paired_paper.protocol(self.p)),
                         "f0dab36558886da30d05bd4437cbb9d2aa02d10f1fe3a3386fb9ba698ddb6e85")
        import signal_day
        self.assertEqual(atlas.digest(signal_day.protocol(self.p)),
                         "ba9ae1aea8132000e9c20e1cd0555f0a21fce644db2b0cbff66eb4a68ff77a5d")


if __name__ == "__main__":
    unittest.main()
