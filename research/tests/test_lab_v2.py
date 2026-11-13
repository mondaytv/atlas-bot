import copy
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import atlas_research as atlas
import lab_v2 as v2
import lab_v2_rules as grammar
from test_research import POLICY,STEP,candles,book


def formula(stop=2.,target=5.,hold=24):
    return {"family":"discovered","logic":"any","conditions":[{"op":"rsi_gt","value":25},{"op":"atr_pct_gt","value":.005}],
            "stop_atr":stop,"target_atr":target,"max_hold_bars":hold}


class FormulaV2Tests(unittest.TestCase):
    def test_contradictions_tautologies_and_dominated_predicates(self):
        r=dict(formula(),logic="all",conditions=[{"op":"rsi_gt","value":65},{"op":"rsi_lt","value":55}])
        self.assertEqual(grammar.normalize(r)[1],"CONTRADICTION")
        r["logic"]="any"
        r["conditions"]=[{"op":"rsi_gt","value":55},{"op":"rsi_lt","value":65}]
        self.assertEqual(grammar.normalize(r)[1],"TAUTOLOGY")
        r=dict(formula(),logic="all",conditions=[{"op":"rsi_gt","value":25},{"op":"rsi_gt","value":55},{"op":"atr_pct_gt","value":.005}])
        normalized,error=grammar.normalize(r)
        self.assertIsNone(error);self.assertEqual(len(normalized["conditions"]),2)
        for rows in [atlas.features(candles(90))]:
            for f in rows[60:]:
                self.assertEqual(atlas.signal(r,f),atlas.signal(normalized,f))

    def test_generation_is_balanced_reproducible_and_mutations_do_not_edit_parents(self):
        parents=[{"id":"parent","recipe":formula(),"group":"TREND","dominant_component":"FEES"}]
        before=copy.deepcopy(parents)
        a=grammar.proposals("seed",1,parents,8)
        self.assertEqual(a,grammar.proposals("seed",1,parents,8))
        self.assertNotEqual(a,grammar.proposals("seed",2,parents,8))
        self.assertEqual(parents,before)
        for group in grammar.GROUPS:
            self.assertEqual(sum(r["group"]==group for r in a),8)
        self.assertEqual(sum(r["origin"]=="REFINEMENT" for r in a),4)


class FutureV2Tests(unittest.TestCase):
    def setUp(self):
        self.p=copy.deepcopy(POLICY)
        rows=atlas.features(candles(80))
        self.now=rows[-1]["t"]+STEP+3
        self.market={s:copy.deepcopy(rows) for s in self.p["symbols"]}
        self.books={s:book(self.now,123) for s in self.p["symbols"]}
        self.state=v2.initial_state(self.p,self.now)
        for i in range(64):
            recipe=formula(stop=1.+(i%8)*.5,target=2.+(i//8)*.5)
            for symbol in self.p["symbols"]:
                cid=atlas.digest([recipe,symbol])[:24]
                self.state["pending"][cid]={"id":cid,"recipe":recipe,"symbol":symbol,"group":grammar.GROUPS[i%4],
                    "origin":"EXPLORATION","parent_id":None,"nominated_at":self.now,"diagnostic_windows":[{"gate":{"passed":False}}]}

    def tick(self,now=None):
        now=now or self.now
        quotes={s:book(now,123) for s in self.p["symbols"]}
        v2.cycle(self.state,{}, {},self.market,quotes,now,self.p,screen=False)

    def test_four_entries_per_check_and_time_asset_family_reservations(self):
        self.tick()
        self.assertEqual(len(self.state["accounts"]),4)
        self.assertEqual(v2.report(self.state,self.p)["learning"]["sealed_active_v2_accounts"],4)
        for i in range(1,5):
            self.tick(self.now+300*i)
        self.assertEqual(len(self.state["accounts"]),16)
        sampling=self.state["sampling"]
        self.assertEqual(sampling["entries_this_signal_bar"],16)
        self.assertLessEqual(max(sampling["active_by_asset"].values()),13)
        self.assertLessEqual(max(sampling["active_by_family"].values()),16)
        self.assertGreater(len(sampling["active_by_asset"]),1)
        self.assertGreater(len(sampling["active_by_family"]),1)
        self.assertGreater(len({r["account"]["started_at"] for r in self.state["accounts"].values()}),1)

    def test_retry_is_idempotent_and_immutable_formula_is_enforced(self):
        self.tick();before=copy.deepcopy(self.state)
        self.assertFalse(v2.cycle(self.state,{}, {},self.market,self.books,self.now,self.p,screen=False))
        self.assertEqual(self.state,before)
        row=next(iter(self.state["accounts"].values()))
        row["recipe"]["target_atr"]+=.5
        with self.assertRaisesRegex(ValueError,"mutation"):
            v2.step_account(row,self.market,self.books,self.now,self.p)

    def test_no_historical_or_risk_profit_gate_blocks_an_exploratory_entry(self):
        for q in self.books.values():
            q["volume_eur_24h"]=1
        v2.admissions(self.state,self.market,self.books,self.now,self.p)
        self.assertEqual(len(self.state["accounts"]),4)
        self.assertTrue(all("VOLUME" in r["observed_risk_reasons"] for r in self.state["accounts"].values()))
        self.assertTrue(all(r["account"]["position"]["lane"]==v2.LANE for r in self.state["accounts"].values()))

    def test_close_decomposition_reconciles_and_cash_buyhold_comparators_are_observed(self):
        self.tick();row=next(iter(self.state["accounts"].values()))
        now=self.now+300
        v2.step_account(row,self.market,{row["symbol"]:book(now,50)},now,self.p)
        t=row["account"]["trades"][0];d=t["attribution"]
        self.assertAlmostEqual(d["net_pnl_eur"],d["mid_market_component_eur"]-d["execution_drag_eur"]-d["fees_eur"])
        self.assertAlmostEqual(d["gross_fill_pnl_eur"],t["pnl"]+t["fees"])
        self.assertEqual(d["dominant_component"],"MARKET")
        self.assertIsNotNone(row["buy_hold_pnl_eur"])
        self.assertEqual(row["account"]["status"],"V2_FINAL_OBSERVATION")
        self.assertTrue(v2.report(self.state,self.p)["accounts"][0]["feedback_sealed"])

    def test_active_final_outcomes_are_excluded_from_learning_and_seed_is_not_edited(self):
        self.tick();row=next(iter(self.state["accounts"].values()))
        now=self.now+300
        v2.step_account(row,self.market,{row["symbol"]:book(now,50)},now,self.p)
        empty=v2.learn(self.state,{},self.p,now)
        self.assertEqual(empty["parents"],[])
        row["account"]["status"]="OBSERVATION_COMPLETE"
        complete=v2.learn(self.state,{},self.p,now)
        self.assertEqual(len(complete["parents"]),1)
        self.assertEqual(complete["parents"][0]["sources"],["V2_COMPLETE"])
        seed={"accounts":[{"id":"legacy","recipe":formula(),"trades":copy.deepcopy(row["account"]["trades"])}]}
        del seed["accounts"][0]["trades"][0]["entry_mid"]
        before=copy.deepcopy(seed)
        learning=v2.learn(v2.initial_state(self.p,now),seed,self.p,now)
        self.assertEqual(seed,before)
        self.assertIsNone(learning["recent_failures"][0]["mid_market_component_eur"])

    def test_missing_book_keeps_open_position_and_records_staleness(self):
        self.tick();row=next(iter(self.state["accounts"].values()));before=copy.deepcopy(row["account"]["position"])
        v2.step_account(row,self.market,{},self.now+300,self.p)
        self.assertEqual(row["account"]["position"],before)
        self.assertEqual(row["account"]["trades"],[])
        self.assertTrue(row["account"]["equity_stale"])

    def test_final_assessment_requires_days_and_closures_and_never_claims_validation(self):
        self.tick();row=next(iter(self.state["accounts"].values()))
        gate=v2.final_gate(row,self.p,self.now)
        self.assertFalse(gate["eligible_for_assessment"])
        self.assertEqual(gate["minimum_days"],28)
        self.assertEqual(gate["minimum_closes"],10)
        self.assertFalse(v2.report(self.state,self.p)["validated"])
        self.assertEqual(v2.report(self.state,self.p)["accounts"][0]["cash_benchmark_pnl_eur"],0)

    def test_contract_changes_fail_without_reset(self):
        self.tick();before=copy.deepcopy(self.state)
        with self.assertRaises(ValueError):
            v2.cycle(self.state,{}, {},self.market,self.books,self.now+300,dict(self.p,trade_eur=50),screen=False)
        self.assertEqual(self.state,before)

    def test_later_candle_cohorts_keep_asset_and_family_limits(self):
        self.tick()
        for cohort in range(4):
            for rows in self.market.values():
                rows[-1]["t"]=self.now-3-STEP+cohort*STEP
            for i in range(4):
                self.tick(self.now+cohort*STEP+300*i)
        rows=list(self.state["accounts"].values())
        self.assertGreater(len(rows),16)
        self.assertLessEqual(len(rows),64)
        from collections import Counter
        self.assertLessEqual(max(Counter(r["symbol"] for r in rows).values()),13)
        self.assertLessEqual(max(Counter(r["group"] for r in rows).values()),16)
        self.assertLessEqual(max(Counter(r["admission_bar"] for r in rows).values()),16)

    def test_completed_losing_final_is_retained_and_becomes_feedback(self):
        self.tick();row=next(iter(self.state["accounts"].values()))
        v2.step_account(row,self.market,{row["symbol"]:book(self.now+300,50)},self.now+300,self.p)
        trade=row["account"]["trades"][0]
        row["account"]["trades"]=[dict(copy.deepcopy(trade),exit_at=self.now+300+i*300) for i in range(10)]
        row["account"]["cash"]=self.p["initial_capital_eur"]+sum(t["pnl"] for t in row["account"]["trades"])
        cash=row["account"]["cash"]
        now=self.now+28*86400
        v2.step_account(row,self.market,{row["symbol"]:book(now,50)},now,self.p)
        self.assertEqual(row["account"]["status"],"OBSERVATION_COMPLETE")
        self.assertEqual(row["account"]["cash"],cash)
        self.assertEqual(len(row["account"]["trades"]),10)
        self.assertEqual(len(v2.learn(self.state,{},self.p,now)["parents"]),1)


@unittest.skipUnless(importlib.util.find_spec("numpy") and importlib.util.find_spec("numba"),"Optional compiled search dependencies")
class HistoricalV2Tests(unittest.TestCase):
    def test_three_diagnostic_windows_and_no_dependency_on_future_cache(self):
        import numpy as np
        import screen_research as fast
        p=copy.deepcopy(POLICY);rows=candles();now=rows[-1]["t"]+STEP
        checkpoint={"policy_hash":atlas.digest(p),"cache":{s:copy.deepcopy(rows) for s in p["symbols"]},
                    "epochs":[{"id":1,"dataset_hash":"fixture","train":[rows[60]["t"],rows[439]["t"]]}]}
        a=v2.initial_state(p,now);a["learning"]={"parents":[]}
        b=copy.deepcopy(a);changed=copy.deepcopy(checkpoint)
        for data in changed["cache"].values():
            for row in data[440:]:
                row["c"]*=2;row["h"]*=3
        with patch.dict(v2.PROTOCOL,proposals_per_family=3),patch.object(fast,"STOPS",np.array([2.])), \
             patch.object(fast,"TARGETS",np.array([5.])),patch.object(fast,"HOLDS",np.array([24])):
            v2.search(a,checkpoint,p,now)
            v2.search(b,changed,p,now)
        self.assertEqual(a,b)
        self.assertGreater(a["search"]["executed_simulations"],0)
        windows=a["search"]["windows"]
        self.assertEqual(len(windows),3)
        self.assertTrue(all(windows[i]["to"]<=windows[i+1]["from"] for i in range(2)))
        self.assertTrue(all(r["final_evidence"]=="FUTURE_ONLY_NOT_YET_OBSERVED" for r in a["pending"].values()))

    def test_seen_training_behaviors_are_not_recomputed(self):
        import numpy as np
        import screen_research as fast
        p=copy.deepcopy(POLICY);rows=candles()
        checkpoint={"policy_hash":atlas.digest(p),"cache":{s:copy.deepcopy(rows) for s in p["symbols"]},
                    "epochs":[{"id":1,"dataset_hash":"fixture","train":[rows[60]["t"],rows[439]["t"]]}]}
        state=v2.initial_state(p,rows[-1]["t"]);state["learning"]={"parents":[]}
        fixed=[{"recipe":dict(formula(),logic="all"),"rejection":None,"group":"TREND","origin":"EXPLORATION","parent_id":None}]
        with patch.object(grammar,"proposals",return_value=fixed),patch.object(fast,"STOPS",np.array([2.])), \
             patch.object(fast,"TARGETS",np.array([5.])),patch.object(fast,"HOLDS",np.array([24])):
            v2.search(state,checkpoint,p,rows[-1]["t"])
            v2.search(state,checkpoint,p,rows[-1]["t"]+300)
        self.assertEqual(state["search"]["executed_simulations"],0)
        self.assertGreater(state["search"]["filtered"].get("EQUIVALENT_TRAINING_ENTRY_PATH",0),0)


if __name__=="__main__":
    unittest.main()
