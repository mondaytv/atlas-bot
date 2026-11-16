import copy
import importlib.util
import json
import sys
import unittest
from datetime import datetime,timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import atlas_research as atlas
import market_agents as agents
import scenario_lab as scenarios
from test_research import POLICY,BASE,STEP,candles,book


class ObserverTests(unittest.TestCase):
    def test_only_online_eur_spot_markets_are_counted(self):
        source={"XXBTZEUR":{"wsname":"XBT/EUR","quote":"ZEUR","altname":"XBTEUR","status":"online"},
                "ETHUSD":{"wsname":"ETH/USD","quote":"ZUSD","status":"online"},
                "GBPEUR":{"wsname":"GBP/EUR","quote":"ZEUR","status":"online"},
                "X":{"wsname":"X/EUR","quote":"ZEUR","status":"cancel_only"}}
        self.assertEqual(list(agents.normalize_universe(source)),["XBTEUR"])

    def test_round_robin_counts_actual_jobs_and_respects_budget(self):
        state=agents.initial_state(POLICY,BASE);universe={f"A{i}EUR":{"symbol":f"A{i}"} for i in range(40)}
        universe["XBTEUR"]={"symbol":"XBT"}
        first=agents.select_jobs(state,universe,BASE,POLICY)
        self.assertEqual(len(first),agents.CHART_BUDGET)
        self.assertEqual(len(first),len(set(first)))
        self.assertIn(("XBTEUR",240),first)
        for pair,tf in first:
            state["charts"][f"{pair}:{tf}"]={"candle_t":int(BASE//(tf*60))*tf*60-tf*60}
        second=agents.select_jobs(state,universe,BASE,POLICY)
        self.assertTrue(set(first).isdisjoint(second))

    def test_news_enforces_last_hour_dates_and_safe_links(self):
        now=BASE
        stamp=lambda x:format_datetime(datetime.fromtimestamp(x,timezone.utc))
        xml=f'''<rss><channel>
        <item><title>Latest &amp; real</title><link>https://example.org/new</link><pubDate>{stamp(now-20)}</pubDate></item>
        <item><title>Old</title><link>https://example.org/old</link><pubDate>{stamp(now-3700)}</pubDate></item>
        <item><title>Future</title><link>https://example.org/future</link><pubDate>{stamp(now+20)}</pubDate></item>
        <item><title>Unsafe</title><link>javascript:alert(1)</link><pubDate>{stamp(now-10)}</pubDate></item>
        </channel></rss>'''.encode()
        rows=agents.parse_feed(xml,"Fixture",now)
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]["title"],"Latest & real")
        self.assertTrue(rows[0]["untrusted_source_text"])
        with self.assertRaises(ValueError):
            agents.parse_feed(b'<!DOCTYPE x [<!ENTITY y "unsafe">]><rss/>',"Fixture",now)

    def test_failed_sources_are_not_reported_as_no_news(self):
        with patch.object(agents,"urlopen",side_effect=OSError("Unavailable")):
            report=agents.collect_news(BASE)
        self.assertEqual(report["status"],"UNAVAILABLE")
        self.assertEqual(report["sources_available"],0)

    def test_observers_are_read_only_and_same_slot_is_idempotent(self):
        state=agents.initial_state(POLICY,BASE)
        scanner={"checked_at":atlas.iso(BASE),"charts_this_check":12}
        news={"checked_at":atlas.iso(BASE),"items":[]}
        with patch.object(agents,"scan",return_value=(scanner,{},[])) as scan, \
             patch.object(agents,"collect_news",return_value=news),patch.object(agents,"entry_reviews",return_value=[]), \
             patch.object(atlas,"enter",side_effect=AssertionError("No orders allowed")),patch.object(atlas,"close",side_effect=AssertionError("No orders allowed")):
            first=agents.cycle(state,POLICY,BASE)
            second=agents.cycle(state,POLICY,BASE)
        self.assertEqual(first,second);self.assertEqual(scan.call_count,1)
        self.assertFalse(first["auto_entry_enabled"]);self.assertFalse(first["llm_enabled"])
        self.assertTrue(first["advisory_only"])

    def test_contract_drift_preserves_previous_state(self):
        state=agents.initial_state(POLICY,BASE);before=copy.deepcopy(state)
        p=dict(POLICY,trade_eur=50)
        with self.assertRaises(ValueError):
            agents.cycle(state,p,BASE)
        self.assertEqual(state,before)

    def test_authenticated_order_endpoint_is_rejected_before_network(self):
        with patch.object(agents,"urlopen",side_effect=AssertionError("Must not call")):
            with self.assertRaises(ValueError):
                agents.market_get("AddOrder",{})

    def test_another_assets_candles_or_book_cannot_be_used_as_fallback(self):
        with self.assertRaises(ValueError):
            agents.pair_result({"ETHEUR":[]},"XBTEUR",{"ticker_key":"XXBTZEUR"})
        self.assertEqual(agents.pair_result({"XXBTZEUR":[1]},"XBTEUR",{"ticker_key":"XXBTZEUR"}),[1])


@unittest.skipUnless(importlib.util.find_spec("numpy"),"Optional scenario dependency")
class ScenarioTests(unittest.TestCase):
    def setUp(self):
        self.rows=[{"t":BASE+i*STEP,"o":100.,"h":100.,"l":100.,"c":100.,"v":1000.} for i in range(240)]
        self.plan={"symbol":"BTC","interval_minutes":240,"mid":100.,"entry_price":100.02,"exit_ratio":.9998,
                   "stop":90.,"target":110.,"horizon_bars":6,"hypothesis_only":True}

    def test_flat_paths_pay_both_fees_and_never_claim_future_certainty(self):
        result=scenarios.simulate(self.rows,self.plan,POLICY,paths=64)
        expected=100/100.02*(100*.9998)*(1-.008)-100*(1+.008)
        self.assertAlmostEqual(result["mean_net_pnl_eur"],expected)
        self.assertEqual(result["estimated_loss_probability"],1)
        self.assertEqual(result["outcomes"]["TIME_LIMIT"]["count"],64)
        self.assertFalse(result["all_possible_outcomes"]);self.assertFalse(result["predictive_guarantee"])
        self.assertFalse(result["news_effects_modelled"])
        self.assertIsNone(result["stress_tests"][-1]["net_pnl_eur"])

    def test_samples_are_reproducible_inputs_are_immutable_and_outcome_counts_sum(self):
        rows=candles(240);before=copy.deepcopy(rows)
        a=scenarios.simulate(rows,self.plan,POLICY,paths=256);b=scenarios.simulate(rows,self.plan,POLICY,paths=256)
        self.assertEqual(a,b);self.assertEqual(rows,before)
        self.assertEqual(sum(r["count"] for r in a["outcomes"].values()),256)
        self.assertLessEqual(a["p05_net_pnl_eur"],a["median_net_pnl_eur"])
        self.assertLessEqual(a["median_net_pnl_eur"],a["p95_net_pnl_eur"])
        self.assertLess(a["stress_tests"][1]["net_pnl_eur"],-20)

    def test_missing_history_and_gaps_do_not_invent_statistics(self):
        result=scenarios.simulate(self.rows[:40],self.plan,POLICY,paths=64)
        self.assertEqual(result["status"],"INSUFFICIENT_HISTORY")
        self.assertNotIn("estimated_loss_probability",result)
        self.rows[100]["t"]+=1
        with self.assertRaises(ValueError):
            scenarios.simulate(self.rows,self.plan,POLICY,paths=64)

    def test_no_setup_does_not_become_an_entry_because_scenarios_exist(self):
        state=agents.initial_state(POLICY,BASE);rows=atlas.features(candles(240));now=rows[-1]["t"]+STEP+1
        state["histories"]["XBTEUR"]={"candles":candles(240)}
        chart={"pair":"XBTEUR","symbol":"BTC","market":"BTC/EUR","interval_minutes":240,
               "ticker_key":"XXBTZEUR",
               "candle_t":rows[-1]["t"],"setups":[],"feature":rows[-1]}
        ticker={"XBTEUR":{"volume_eur_24h":10000000}}
        q=book(now,123)
        with patch.object(agents,"market_get",return_value={"XXBTZEUR":q}),patch.object(agents.time,"time",return_value=now):
            result=agents.entry_reviews(state,POLICY,ticker,[chart],now)[0]
        self.assertEqual(result["status"],"WAIT_FOR_SETUP")
        self.assertFalse(result["order_authorized"]);self.assertFalse(result["perfect_timing_claim"])
        self.assertTrue(result["scenarios"]["plan"]["hypothesis_only"])


if __name__=="__main__":
    unittest.main()
