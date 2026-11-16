"""Preregistered two-arm PAPER comparison: shared opportunities, one fixed entry filter."""
import argparse
import copy
import inspect
import json
import math
import re
import time
from datetime import datetime
from pathlib import Path

import atlas_research as atlas
import explore_research as market
import scenario_lab
import market_agents as observers

VERSION="atlas-paired-entry-v1"
RECIPE={"family":"trend","fast":20,"slow":50,"momentum":3,"volume_filter":False,"trend_filter":False,
        "stop_atr":2.,"target_atr":5.,"max_hold_bars":24}
FILTER={"mean_net_pnl_gt":0.,"loss_probability_lte":.5,"minimum_news_sources":2,"news_max_age_minutes":12,
        "headline_hazards":["hack","hacked","hacking","exploit","exploited","outage","bankrupt","bankruptcy","trading halted","withdrawals suspended","emergency"],
        "relevant_terms":["bitcoin","btc","crypto","cryptocurrency","kraken","exchange"],
        "news_scope":"HEADLINES_ONLY; no sentiment inference or price impact prediction",
        "unavailable_analysis":"FILTERED_ARM_STAYS_CASH; mark coverage incomplete"}
LANES={"control":"PAIRED_CONTROL_PAPER","filtered":"PAIRED_FILTERED_PAPER"}


def protocol(p):
    return {"version":VERSION,"paper_only":True,"symbol":"BTC","quote_currency":"EUR","pair":"XBTEUR","interval_minutes":p["interval_minutes"],
            "algorithm_hash":atlas.digest({"scenario_module":Path(scenario_lab.__file__).read_text(encoding="utf-8"),
                "rules":[inspect.getsource(fn) for fn in (atlas.features,atlas.signal,atlas.enter,atlas.close,atlas.mark,
                    atlas.execution,atlas.walk_book,market.collect,filter_entry,news_review,sell_price,finish_trial,cycle)]}),
            "scenario_model":{"version":scenario_lab.VERSION,"paths":scenario_lab.PATHS,"block_bars":scenario_lab.BLOCK_BARS,
                              "minimum_history":scenario_lab.MIN_HISTORY},"news_sources":[list(row) for row in observers.FEEDS],
            "recipe":copy.deepcopy(RECIPE),"initial_capital_per_arm":p["initial_capital_eur"],"trade_eur":p["trade_eur"],
            "fee_per_side":p["fee_per_side"],"book_latency_buffer":p["book_latency_buffer"],"filter":copy.deepcopy(FILTER),
            "study_days":p["forward_gate"]["minimum_days"],"minimum_closed_per_arm":p["forward_gate"]["minimum_closed_trades"],
            "entry_schedule":"Control defines common eligible opportunities; filtered arm accepts or stays cash for that entire trial",
            "same_entry_exit_prices_if_accepted":True,"one_position_per_arm":True,
            "analysis_model_limit":"Sampled candle touches approximate five-minute observed-book exits; not an execution guarantee",
            "study_end":"Close any study positions on first valid observed bid at/after the fixed end; never fabricate a fill",
            "parameter_tuning_during_study":False,"feedback_to_other_models":False,
            "cash_benchmark":"Same account capital, zero interest","buy_hold_benchmark":"Same BTC, start, EUR100 notional, fees and book execution",
            "minima_are_not_proof":True,"independent_trials_assumed":False}


def initial_state(p,now):
    atlas.validate_policy(p)
    return {"schema":1,"version":VERSION,"paper_only":True,"protocol":protocol(p),"protocol_hash":atlas.digest(protocol(p)),
            "policy_hash":atlas.digest(p),"registered_at":now,"market_started_at":None,"study_end_at":None,
            "last_slot":None,"last_evaluated_candle":None,"cycles":0,"status":"WAITING_FOR_MARKET_DATA",
            "accounts":{key:atlas.account(p,now) for key in LANES},"trials":[],"active_trial":None,
            "benchmark":None,"buy_hold_pnl_eur":None,"benchmark_stale":True,"cache":{},"errors":{}}


def validate(state,p):
    atlas.validate_policy(p)
    if state.get("version")!=VERSION or state.get("protocol_hash")!=atlas.digest(protocol(p)) or state.get("policy_hash")!=atlas.digest(p):
        raise ValueError("Paired protocol changed: keep existing accounts and start an explicit new study")
    if set(state["accounts"])!=set(LANES):
        raise ValueError("Invalid paired arms")
    a,b=state["accounts"]["control"]["position"],state["accounts"]["filtered"]["position"]
    if (a is None)!=(state["active_trial"] is None) or (b is not None and a is None):
        raise ValueError("Unpaired position or trial")
    if b and (b["qty"]!=a["qty"] or b.get("trial_id")!=a.get("trial_id")):
        raise ValueError("Matched positions must have identical fills")


def stamp(value):
    try:
        d=datetime.fromisoformat(value)
        return d.timestamp() if d.tzinfo else None
    except (TypeError,ValueError):
        return None


def news_review(observer,p,now):
    report=observer.get("last_report") or {}
    news=report.get("news") or {};at=stamp(news.get("checked_at"))
    enough=(observer.get("policy_hash")==atlas.digest(p) and report.get("paper_only") is True and
            at is not None and 0<=now-at<=FILTER["news_max_age_minutes"]*60 and
            type(news.get("sources_available")) is int and news["sources_available"]>=FILTER["minimum_news_sources"] and
            news.get("status") in {"COMPLETE","PARTIAL"})
    hazards=[]
    if enough:
        for item in news.get("items",[]):
            published=stamp(item.get("published_at"));title=item.get("title","")
            if published is None or not 0<=now-published<=3600 or not isinstance(title,str):
                continue
            lower=title.lower()
            matched=lambda term:re.search(r"(?<!\w)"+re.escape(term)+r"(?!\w)",lower) is not None
            words=[term for term in FILTER["headline_hazards"] if matched(term)]
            relevant=any(matched(term) for term in FILTER["relevant_terms"]) or item.get("source")=="Federal Reserve"
            if words and relevant:
                hazards.append({"source":item.get("source"),"title":title,"url":item.get("url"),
                                "published_at":item.get("published_at"),"matched_terms":words})
    return {"available":enough,"checked_at":news.get("checked_at"),"sources_available":news.get("sources_available"),
            "hazards":hazards,"rule":"Literal relevant-headline hazard screen; not a news sentiment model"}


def filter_entry(candles,feature,entry,exit_price,mid,observer,p,now):
    plan={"symbol":"BTC","interval_minutes":p["interval_minutes"],"mid":mid,"entry_price":entry,
          "exit_ratio":exit_price/mid,"stop":entry-RECIPE["stop_atr"]*feature["atr"],
          "target":entry+RECIPE["target_atr"]*feature["atr"],"horizon_bars":RECIPE["max_hold_bars"],"hypothesis_only":False}
    reasons=[];complete=True
    try:
        scenarios=scenario_lab.simulate(candles[-360:],plan,p)
    except (ValueError,KeyError,TypeError):
        scenarios={"status":"UNAVAILABLE"}
    if scenarios.get("status")!="COMPLETE":
        reasons.append("SCENARIOS_UNAVAILABLE");complete=False
    else:
        mean=scenarios.get("mean_net_pnl_eur");loss=scenarios.get("estimated_loss_probability")
        if not all(type(v) in (int,float) and math.isfinite(v) for v in (mean,loss)) or not 0<=loss<=1:
            reasons.append("SCENARIOS_UNAVAILABLE");complete=False
        else:
            if mean<=FILTER["mean_net_pnl_gt"]:reasons.append("NONPOSITIVE_MODEL_MEAN")
            if loss>FILTER["loss_probability_lte"]:reasons.append("HIGH_MODEL_LOSS_FRACTION")
    news=news_review(observer,p,now)
    if not news["available"]:
        reasons.append("NEWS_UNAVAILABLE_OR_STALE");complete=False
    elif news["hazards"]:
        reasons.append("RELEVANT_HEADLINE_HAZARD")
    return {"decision":"ACCEPT" if not reasons else "VETO" if complete else "ANALYSIS_UNAVAILABLE",
            "complete_inputs":complete,"reasons":reasons,"evaluated_at":now,"news":news,"scenarios":scenarios,
            "input_hash":atlas.digest({"candles":candles[-360:],"plan":plan,"news":news}),
            "warning":"Conditional model evidence, not precise future probabilities"}


def sell_price(book,qty,p,now):
    if abs(now-book["observed_at"])>90:
        raise ValueError("Stale bid")
    return atlas.walk_book(book["bids"],qty,False)*(1-p["book_latency_buffer"])


def mark(state,book,now,p):
    for a in state["accounts"].values():
        try:
            price=sell_price(book,a["position"]["qty"],p,now) if a["position"] else 0.
            atlas.mark(a,price,p);a["equity_stale"]=False
        except (ValueError,KeyError,IndexError,TypeError):
            a["equity_stale"]=True
    b=state.get("benchmark")
    if b:
        try:
            price=sell_price(book,b["qty"],p,now)
            state["buy_hold_pnl_eur"]=b["qty"]*price*(1-p["fee_per_side"])-b["cost"]
            state["benchmark_stale"]=False
        except (ValueError,KeyError,IndexError,TypeError):
            state["benchmark_stale"]=True


def finish_trial(state,price,now,reason,p):
    trial=state["trials"][state["active_trial"]]
    for key,a in state["accounts"].items():
        if a["position"]:
            trade=atlas.close(a,price,now,reason,p);trade["trial_id"]=trial["id"]
            atlas.mark(a,0,p);trial[key+"_pnl_eur"]=trade["pnl"]
        else:
            trial[key+"_pnl_eur"]=0.
    trial["closed_at"]=now;trial["exit_price"]=price;trial["exit_reason"]=reason
    trial["filtered_trade_executed"]=trial["analysis"]["decision"]=="ACCEPT"
    trial["paired_delta_eur"]=trial["filtered_pnl_eur"]-trial["control_pnl_eur"]
    state["active_trial"]=None


def cycle(state,candles,book,observer,now,p,errors=None):
    validate(state,p)
    slot=int(now//300)
    if state["last_slot"] is not None and slot<=state["last_slot"]:
        return False
    state["errors"]=dict(errors or {});state["checked_at"]=now;state["last_slot"]=slot;state["cycles"]+=1
    if state["status"]=="COMPLETED":
        return True
    mark(state,book,now,p)
    control=state["accounts"]["control"];filtered=state["accounts"]["filtered"]
    if not state["market_started_at"]:
        try:
            quote=atlas.execution(book,p,now)
            if not quote["entry_ok"]:raise ValueError("Benchmark execution unavailable")
            state["benchmark"]={"qty":p["trade_eur"]/quote["buy"],"cost":p["trade_eur"]*(1+p["fee_per_side"]),
                                "entry_price":quote["buy"],"started_at":now}
            state["market_started_at"]=now;state["study_end_at"]=now+state["protocol"]["study_days"]*86400
            state["status"]="COLLECTING";mark(state,book,now,p)
        except (KeyError,ValueError,TypeError,IndexError):
            state["last_action"]="WAITING_FOR_SHARED_MARKET_DATA";return True
    ended=now>=state["study_end_at"]
    if control["position"]:
        pos=control["position"]
        try:
            price=sell_price(book,pos["qty"],p,now)
        except (KeyError,ValueError,TypeError,IndexError):
            state["last_action"]="EXIT_WAITING_FOR_FRESH_BID";return True
        reason=("STUDY_END" if ended else "STOP" if price<=pos["stop"] else "TARGET" if price>=pos["target"] else
                "MAX_HOLD" if now-pos["entry_at"]>=RECIPE["max_hold_bars"]*p["interval_minutes"]*60 else None)
        if reason:
            finish_trial(state,price,now,reason,p)
            state["last_action"]="PAIRED_CLOSE_"+reason
            if ended:state["status"]="COMPLETED";state["completed_at"]=now
        else:
            state["last_action"]="MANAGING_SHARED_TRIAL"
        return True
    if filtered["position"]:
        raise ValueError("Filtered arm cannot have an unpaired position")
    if ended:
        state["status"]="COMPLETED";state["completed_at"]=now;state["last_action"]="STUDY_COMPLETE";return True
    step=p["interval_minutes"]*60
    if len(candles)<p["warmup_bars"] or not 0<=now-candles[-1]["t"]-step<step:
        state["last_action"]="WAITING_FOR_FRESH_CLOSED_CANDLE";return True
    f=atlas.features(candles)[-1]
    if state["last_evaluated_candle"] is not None and f["t"]<=state["last_evaluated_candle"]:
        state["last_action"]="WAITING_FOR_NEXT_SIGNAL_CANDLE";return True
    if not atlas.signal(RECIPE,f):
        state["last_evaluated_candle"]=f["t"];state["last_action"]="NO_BASE_SIGNAL_BOTH_CASH";return True
    try:
        quote=atlas.execution(book,p,now)
        if not quote["entry_ok"]:
            state["last_action"]="SHARED_EXECUTION_FILTERS_FAILED";return True
        exit_price=sell_price(book,p["trade_eur"]/quote["buy"],p,now)
    except (KeyError,ValueError,TypeError,IndexError):
        state["last_action"]="WAITING_FOR_SHARED_EXECUTABLE_BOOK";return True
    if any(a["cash"]<p["trade_eur"]*(1+p["fee_per_side"]) for a in state["accounts"].values()):
        state["last_action"]="CAPITAL_LIMIT_NO_RESET";return True
    analysis=filter_entry(candles,f,quote["buy"],exit_price,quote["mid"],observer,p,now)
    cid=atlas.digest([state["protocol_hash"],f["t"],len(state["trials"])])[:20]
    trial={"id":cid,"signal_candle_t":f["t"],"opened_at":now,"entry_price":quote["buy"],"analysis":analysis,
           "closed_at":None,"control_pnl_eur":None,"filtered_pnl_eur":None,"paired_delta_eur":None}
    if not atlas.enter(control,RECIPE,"BTC",f,quote["buy"],now,p,LANES["control"]):
        raise ValueError("Control entry unexpectedly rejected")
    control["position"]["trial_id"]=cid
    if analysis["decision"]=="ACCEPT":
        if not atlas.enter(filtered,RECIPE,"BTC",f,quote["buy"],now,p,LANES["filtered"]):
            raise ValueError("Filtered entry unexpectedly rejected")
        filtered["position"]["trial_id"]=cid
    state["trials"].append(trial);state["active_trial"]=len(state["trials"])-1
    state["last_evaluated_candle"]=f["t"];state["last_action"]="BASE_ENTERED_FILTER_"+analysis["decision"]
    mark(state,book,now,p)
    return True


def report(state,p):
    accounts={}
    for key,a in state["accounts"].items():
        accounts[key]={"label":"A · Strategia base" if key=="control" else "B · Stessa strategia + analisi",
            "cash":a["cash"],"equity":a["equity"],"equity_stale":a.get("equity_stale",False),
            "position":a["position"],"trades":a["trades"],"metrics":atlas.metrics(a,p,state["buy_hold_pnl_eur"]),
            "fees_paid_eur":sum(t["fees"] for t in a["trades"])+(a["position"]["entry_fee"] if a["position"] else 0.)}
    closed=[r for r in state["trials"] if r["closed_at"] is not None]
    skipped=[r for r in closed if r["analysis"]["decision"]!="ACCEPT"]
    missing=sum(not r["analysis"]["complete_inputs"] for r in state["trials"])
    b=accounts["filtered"]["metrics"];a=accounts["control"]["metrics"]
    difference=accounts["filtered"]["equity"]-accounts["control"]["equity"]
    enough=min(a["closed_trades"],b["closed_trades"])>=state["protocol"]["minimum_closed_per_arm"]
    if state["status"]!="COMPLETED":verdict="COLLECTING_NO_FINAL_CONCLUSION"
    elif missing or state["benchmark_stale"]:verdict="DATA_INCOMPLETE_NO_CONCLUSION"
    elif not enough:verdict="INSUFFICIENT_CLOSED_SAMPLE"
    elif b["net_pnl_eur"]>0 and difference>0 and b["buy_hold_excess_eur"] is not None and b["buy_hold_excess_eur"]>0:
        verdict="OBSERVED_ADVANTAGE_IN_THIS_SAMPLE_NOT_VALIDATED"
    else:verdict="NO_PROFITABLE_ADVANTAGE_DEMONSTRATED"
    return {"schema":1,"version":VERSION,"paper_only":True,"real_orders_enabled":False,
        "generated_at":atlas.iso(state.get("checked_at",state["registered_at"])),"stale_after_minutes":12,"check_interval_minutes":5,
        "protocol":state["protocol"],"protocol_hash":state["protocol_hash"],"registered_at":atlas.iso(state["registered_at"]),
        "market_started_at":atlas.iso(state["market_started_at"]) if state["market_started_at"] else None,
        "study_end_at":atlas.iso(state["study_end_at"]) if state["study_end_at"] else None,
        "status":state["status"],"last_action":state.get("last_action"),"cycles":state["cycles"],"accounts":accounts,
        "comparison":{"filtered_minus_control_eur":difference,"closed_paired_delta_eur":sum(r["paired_delta_eur"] for r in closed),
            "opportunities":len(state["trials"]),"closed_opportunities":len(closed),
            "accepted":sum(r["analysis"]["decision"]=="ACCEPT" for r in state["trials"]),
            "skipped":sum(r["analysis"]["decision"]!="ACCEPT" for r in state["trials"]),"missing_analysis":missing,
            "avoided_net_losses_eur":sum(-r["control_pnl_eur"] for r in skipped if r["control_pnl_eur"]<0),
            "missed_net_gains_eur":sum(r["control_pnl_eur"] for r in skipped if r["control_pnl_eur"]>0),
            "filtered_positive_net":b["net_pnl_eur"]>0,"filtered_has_closed_trades":b["closed_trades"]>0,
            "cash_preservation_is_not_profitable_trading":True,"minimum_sample_met":enough,"verdict":verdict,"validated":False},
        "cash_benchmark_pnl_eur":0.,"buy_hold_pnl_eur":state["buy_hold_pnl_eur"],"benchmark_stale":state["benchmark_stale"],
        "recent_trials":state["trials"][-20:][::-1],"errors":state["errors"],
        "limits":["Forward matched policy test, not randomized independent trials or a guarantee.",
          "Skipped opportunities earn no trading profit: filtered cash is not recorded as a winning trade.",
          "Agent rules are deterministic conditional-model/headline filters, not perfect timing or an LLM.",
          "Historical scenario paths do not cover all futures; news screen reads only selected headlines.",
          "Account equity includes liquidation costs; prices/fees are identical in both arms when accepted.",
          "Other Atlas accounts and their records are never read, reset or modified by this module."]}


def read(path):
    if not path.exists():return {}
    data=json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data,dict):raise ValueError("Expected JSON object")
    return data


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state",type=Path,required=True);parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--observers",type=Path,required=True);args=parser.parse_args()
    if len({args.state.resolve(),args.output.resolve(),args.observers.resolve()})!=3:
        raise SystemExit("Paired state/report and observer input must be separate")
    p=read(Path(__file__).with_name("policy.json"));now=int(time.time())
    if args.state.exists():state=read(args.state)
    else:
        state=initial_state(p,now);atlas.atomic_json(args.state,state)  # Register before any new market observations.
    validate(state,p)
    if state["last_slot"] is None or now//300>state["last_slot"]:
        one=copy.deepcopy(p);one["symbols"]={"BTC":p["symbols"]["BTC"]}
        _,books,errors=market.collect(state,one,now)
        cycle(state,state["cache"].get("BTC",[]),books.get("BTC",{}),read(args.observers),int(time.time()),p,errors)
        atlas.atomic_json(args.state,state)
    atlas.atomic_json(args.output,report(state,p))


if __name__=="__main__":
    main()
