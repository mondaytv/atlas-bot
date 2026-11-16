import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import atlas_research as atlas
import paired_paper as paired
from test_research import POLICY,BASE,STEP,book


class PairedPaperTests(unittest.TestCase):
    def setUp(self):
        self.p=copy.deepcopy(POLICY)
        self.rows=[{"t":BASE+i*STEP,"o":100+i*.1,"h":101+i*.1,"l":99+i*.1,"c":100+i*.1,"v":10000} for i in range(240)]
        self.now=self.rows[-1]["t"]+STEP+3
        self.observer={"policy_hash":atlas.digest(self.p),"last_report":{"paper_only":True,"news":{
            "checked_at":atlas.iso(self.now),"sources_available":4,"status":"COMPLETE","items":[]}}}
        self.model={"status":"COMPLETE","mean_net_pnl_eur":2.,"estimated_loss_probability":.4,"paths":2048}
        self.state=paired.initial_state(self.p,self.now)

    def enter(self,model=None):
        with patch.object(paired.scenario_lab,"simulate",return_value=model or self.model):
            paired.cycle(self.state,self.rows,book(self.now,123),self.observer,self.now,self.p)

    def test_accepted_trial_has_identical_fills_costs_and_exits(self):
        self.enter()
        a,b=self.state["accounts"].values()
        self.assertIsNot(a,b)
        self.assertEqual(a["position"]["entry_price"],b["position"]["entry_price"])
        self.assertEqual(a["position"]["qty"],b["position"]["qty"])
        self.assertAlmostEqual(a["cash"],899.2);self.assertEqual(a["cash"],b["cash"])
        now=self.now+300
        paired.cycle(self.state,self.rows,book(now,100),self.observer,now,self.p)
        self.assertEqual(a["trades"][0]["exit_price"],b["trades"][0]["exit_price"])
        self.assertEqual(a["trades"][0]["fees"],b["trades"][0]["fees"])
        self.assertEqual(a["trades"][0]["pnl"],b["trades"][0]["pnl"])
        self.assertAlmostEqual(a["cash"],1000+a["trades"][0]["pnl"])
        self.assertEqual(self.state["trials"][0]["paired_delta_eur"],0)

    def test_vetoed_losing_trial_is_cash_not_a_winning_trade(self):
        self.enter(dict(self.model,mean_net_pnl_eur=-2.))
        a,b=self.state["accounts"].values();self.assertIsNotNone(a["position"]);self.assertIsNone(b["position"])
        self.assertEqual(b["cash"],1000)
        now=self.now+300
        paired.cycle(self.state,self.rows,book(now,100),self.observer,now,self.p)
        r=paired.report(self.state,self.p)
        self.assertEqual(r["accounts"]["filtered"]["metrics"]["closed_trades"],0)
        self.assertEqual(r["accounts"]["filtered"]["metrics"]["wins"],0)
        self.assertEqual(r["accounts"]["filtered"]["metrics"]["net_pnl_eur"],0)
        self.assertGreater(r["comparison"]["avoided_net_losses_eur"],0)
        self.assertFalse(r["comparison"]["filtered_positive_net"])
        self.assertFalse(r["comparison"]["validated"])

    def test_rejected_winner_is_counted_as_a_missed_gain(self):
        self.enter(dict(self.model,estimated_loss_probability=.8))
        now=self.now+300
        paired.cycle(self.state,self.rows,book(now,140),self.observer,now,self.p)
        r=paired.report(self.state,self.p)
        self.assertGreater(r["comparison"]["missed_net_gains_eur"],0)
        self.assertLess(r["comparison"]["closed_paired_delta_eur"],0)

    def test_missing_news_is_recorded_as_unavailable_not_favorable(self):
        self.observer["last_report"]["news"]["sources_available"]=1
        self.enter()
        trial=self.state["trials"][0]
        self.assertEqual(trial["analysis"]["decision"],"ANALYSIS_UNAVAILABLE")
        self.assertFalse(trial["analysis"]["complete_inputs"])
        self.assertIsNotNone(self.state["accounts"]["control"]["position"])
        self.assertIsNone(self.state["accounts"]["filtered"]["position"])

    def test_relevant_recent_hazard_blocks_but_old_or_unrelated_news_does_not(self):
        items=self.observer["last_report"]["news"]["items"]
        items.append({"title":"Bitcoin exchange exploit investigated","source":"Fixture","url":"https://example.org/story","published_at":atlas.iso(self.now-30)})
        r=paired.news_review(self.observer,self.p,self.now)
        self.assertTrue(r["available"]);self.assertEqual(len(r["hazards"]),1)
        items[0]["published_at"]=atlas.iso(self.now-3700)
        self.assertEqual(paired.news_review(self.observer,self.p,self.now)["hazards"],[])
        items[0].update(title="Bitcoin hackathon scheduled",published_at=atlas.iso(self.now-30))
        self.assertEqual(paired.news_review(self.observer,self.p,self.now)["hazards"],[])
        items[0].update(title="Unrelated local game exploit",published_at=atlas.iso(self.now-30))
        self.assertEqual(paired.news_review(self.observer,self.p,self.now)["hazards"],[])

    def test_same_slot_and_same_signal_never_duplicate_a_trade(self):
        self.enter();before=copy.deepcopy(self.state)
        self.assertFalse(paired.cycle(self.state,self.rows,book(self.now,123),self.observer,self.now,self.p))
        self.assertEqual(self.state,before)
        now=self.now+300
        paired.cycle(self.state,self.rows,book(now,100),self.observer,now,self.p)
        paired.cycle(self.state,self.rows,book(now+300,123),self.observer,now+300,self.p)
        self.assertEqual(len(self.state["trials"]),1)
        self.assertIsNone(self.state["accounts"]["control"]["position"])

    def test_no_signal_never_forces_either_account_to_enter(self):
        rows=[dict(r,c=200-i*.1,o=200-i*.1,h=201-i*.1,l=199-i*.1) for i,r in enumerate(self.rows)]
        with patch.object(paired.scenario_lab,"simulate",side_effect=AssertionError("No trial")):
            paired.cycle(self.state,rows,book(self.now,123),self.observer,self.now,self.p)
        self.assertEqual(self.state["trials"],[])
        self.assertEqual(self.state["last_action"],"NO_BASE_SIGNAL_BOTH_CASH")

    def test_missing_bid_preserves_positions_and_does_not_fabricate_an_exit(self):
        self.enter();before=copy.deepcopy(self.state["accounts"])
        paired.cycle(self.state,self.rows,{},self.observer,self.now+300,self.p)
        for key,a in self.state["accounts"].items():
            self.assertEqual(a["position"],before[key]["position"])
            self.assertEqual(a["trades"],[])
            self.assertTrue(a["equity_stale"])

    def test_exit_needs_valid_bids_not_unrelated_buy_side_liquidity(self):
        self.enter();now=self.now+300;q=book(now,100);q["asks"]=[]
        paired.cycle(self.state,self.rows,q,self.observer,now,self.p)
        self.assertIsNone(self.state["accounts"]["control"]["position"])
        self.assertEqual(len(self.state["accounts"]["filtered"]["trades"]),1)

    def test_benchmark_walks_its_own_quantity(self):
        self.state["benchmark"]={"qty":1.,"cost":100.8}
        q=book(self.now,90);q["bids"]=[["90","0.9",self.now],["80","10",self.now]]
        paired.mark(self.state,q,self.now,self.p)
        expected=89*(1-self.p["book_latency_buffer"])*(1-self.p["fee_per_side"])-100.8
        self.assertAlmostEqual(self.state["buy_hold_pnl_eur"],expected)

    def test_study_end_closes_both_and_freezes_benchmark_period(self):
        self.enter();now=self.state["study_end_at"]
        paired.cycle(self.state,self.rows,book(now,123),self.observer,now,self.p)
        self.assertEqual(self.state["status"],"COMPLETED")
        self.assertEqual(self.state["trials"][0]["exit_reason"],"STUDY_END")
        before=copy.deepcopy(self.state["accounts"]);bh=self.state["buy_hold_pnl_eur"]
        paired.cycle(self.state,self.rows,book(now+300,200),self.observer,now+300,self.p)
        self.assertEqual(self.state["accounts"],before);self.assertEqual(self.state["buy_hold_pnl_eur"],bh)
        self.assertEqual(paired.report(self.state,self.p)["comparison"]["verdict"],"INSUFFICIENT_CLOSED_SAMPLE")

    def test_changed_protocol_or_imported_unpaired_position_is_rejected_without_reset(self):
        self.enter();before=copy.deepcopy(self.state)
        with self.assertRaises(ValueError):
            paired.cycle(self.state,self.rows,book(self.now+300,123),self.observer,self.now+300,dict(self.p,trade_eur=50))
        self.assertEqual(self.state,before)
        self.state["accounts"]["filtered"]["position"]["qty"]+=1
        with self.assertRaises(ValueError):paired.validate(self.state,self.p)


if __name__=="__main__":
    unittest.main()
