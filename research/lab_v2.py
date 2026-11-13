"""Versioned, diversified PAPER research with sealed forward feedback and error attribution."""
import argparse
import copy
import json
import math
import time
from collections import Counter
from pathlib import Path

import atlas_research as atlas
import explore_research as legacy
import lab_v2_rules as grammar

VERSION = "atlas-laboratory-v2"
LANE = "LAB_V2_FROZEN_FUTURE_PAPER"
PROTOCOL = {"version":VERSION, "paper_only":True, "slots":64, "max_new_per_check":4,
            "max_new_per_signal_bar":16, "per_family":16, "per_asset":13,
            "proposals_per_family":32, "historical_rechecks":8,
            "minimum_signal_frequency":.02, "maximum_signal_frequency":.98,
            "pending_max_age_bars":12, "maximum_observation_days":56,
            "feedback_sealed_until_complete":True, "historical_windows":3,
            "shared_capital_enabled":False, "measured_correlation_gate_enabled":False}
COMPLETE = {"FORWARD_CRITERIA_MET", "OBSERVATION_COMPLETE", "INSUFFICIENT_FINAL_SAMPLE", "EXHAUSTED"}


def initial_state(p, now):
    return {"version":VERSION, "protocol":copy.deepcopy(PROTOCOL), "policy_hash":atlas.digest(p),
            "created_at":now, "last_slot":None, "cycles":0, "accounts":{}, "cache":{},
            "pending":{}, "batches":0, "total_simulations":0, "search_seen":{},
            "search":{}, "learning":{}, "errors":{}}


def check_state(state, p):
    atlas.validate_policy(p)
    if state.get("version") != VERSION or state.get("protocol") != PROTOCOL or state.get("policy_hash") != atlas.digest(p):
        raise ValueError("V2 contract changed; preserve state and migrate explicitly")


def postmortem(trade, p):
    net, fees = trade["pnl"], trade["fees"]
    quantity = p["trade_eur"]/trade["entry_price"]
    gross = net+fees
    mids = trade.get("entry_mid"), trade.get("exit_mid")
    if all(type(x) in (int,float) and math.isfinite(x) and x > 0 for x in mids):
        market = quantity*(mids[1]-mids[0])
        execution = market-gross
        cause = max((("MARKET",max(-market,0)),("EXECUTION",max(execution,0)),("FEES",fees)),key=lambda x:x[1])[0]
    else:
        market = execution = None
        cause = "FEES" if gross >= 0 and net < 0 else "GROSS_FILL_LOSS" if net < 0 else "POSITIVE_NET"
    return {"net_pnl_eur":net, "gross_fill_pnl_eur":gross, "fees_eur":fees,
            "mid_market_component_eur":market, "execution_drag_eur":execution,
            "dominant_component":cause if net < 0 else "POSITIVE_NET",
            "attribution_kind":"ACCOUNTING_NOT_CAUSAL", "exit_reason":trade["reason"],
            "entry_context":trade.get("entry_context"), "entry_at":trade["entry_at"], "exit_at":trade["exit_at"]}


def learn(state, seed, p, now):
    """V1 closed observations and completed V2 cohorts only. Ongoing final tests are sealed."""
    sources = [("V1", row) for row in seed.get("accounts", [])]
    sources += [("V2_COMPLETE",row) for row in state["accounts"].values() if row["account"]["status"] in COMPLETE]
    parents, families, failures = {}, {}, []
    for source,row in sources:
        recipe = row.get("recipe")
        if not isinstance(recipe,dict) or not atlas.valid_screening_recipe(recipe) or recipe.get("family") != "discovered":
            continue
        group = row.get("group") or grammar.group_of(recipe)
        trades = row.get("trades",[]) if source == "V1" else row["account"]["trades"]
        trades = [t for t in trades if t.get("exit_at",now+1) <= now and all(k in t for k in ("pnl","fees","entry_price","entry_at","reason"))]
        if not trades:
            continue
        pid = atlas.digest(atlas.canonical(recipe))[:20]
        parent = parents.setdefault(pid,{"id":pid,"recipe":copy.deepcopy(recipe),"group":group,"net":0.,"closed":0,"causes":Counter(),"sources":set()})
        family = families.setdefault(group,{"closed":0,"losses":0,"net_pnl_eur":0.,"fees_eur":0.,"gross_fill_pnl_eur":0.,"exit_reasons":Counter()})
        for trade in trades:
            d = postmortem(trade,p)
            parent["closed"] += 1
            parent["net"] += trade["pnl"]
            parent["causes"][d["dominant_component"]] += 1
            parent["sources"].add(source)
            family["closed"] += 1
            family["losses"] += trade["pnl"] < 0
            family["net_pnl_eur"] += trade["pnl"]
            family["fees_eur"] += trade["fees"]
            family["gross_fill_pnl_eur"] += d["gross_fill_pnl_eur"]
            family["exit_reasons"][trade["reason"]] += 1
            if trade["pnl"] < 0:
                failures.append(dict(d,source=source,parent_id=pid,group=group))
    candidates=[]
    for parent in parents.values():
        parent["dominant_component"] = parent.pop("causes").most_common(1)[0][0]
        parent["sources"] = sorted(parent["sources"])
        parent["selection_score"] = parent["net"]/(parent["closed"]+10)
        parent["low_sample"] = parent["closed"] < p["gate"]["minimum_closed_trades"]
        candidates.append(parent)
    selected=[]
    for group in grammar.GROUPS:
        selected += sorted((r for r in candidates if r["group"]==group),key=lambda r:(-r["selection_score"],r["id"]))[:4]
    return {"updated_at":atlas.iso(now),"method":"PAST_CLOSED_ACCOUNTING_ERRORS_AND_COMPLETED_COHORTS",
            "sealed_active_v2_accounts":sum(r["account"]["status"] not in COMPLETE for r in state["accounts"].values()),
            "parents":selected,"families":families,"recent_failures":sorted(failures,key=lambda r:r["exit_at"])[-32:],
            "warning":"Small, overlapping samples; selecting parents is not validation."}


def search(state, checkpoint, p, now):
    import numpy as np
    import discovery_rules
    import screen_research as fast
    if checkpoint.get("policy_hash") != atlas.digest(p):
        raise ValueError("Historical input policy mismatch")
    epoch,market,timeline=fast.from_checkpoint(checkpoint,p)
    context=atlas.digest({"epoch":epoch,"policy":atlas.digest(p),"training":{
        symbol:[[row[k] for k in ("t","o","h","l","c","v")] for row in rows] for symbol,rows in market.items()}})
    batch=state["batches"]+1
    proposed=grammar.proposals(context,batch,state["learning"]["parents"],PROTOCOL["proposals_per_family"])
    start,end=p["warmup_bars"],len(timeline)
    split=start+(end-start)//2
    filters=Counter(); pool={g:[] for g in grammar.GROUPS}; simulations=0
    seen=state["search_seen"]
    windows=[(split+(end-split)*i//3,split+(end-split)*(i+1)//3) for i in range(3)]
    args=(p["initial_capital_eur"],p["trade_eur"],p["fee_per_side"],p["historical_slippage_per_side"])
    symbols=list(sorted(market))
    for proposal in proposed:
        recipe=proposal["recipe"]
        if recipe is None:
            filters[proposal["rejection"]]+=1; continue
        for symbol in symbols:
            rows=market[symbol]
            mask=np.array([discovery_rules.signal(recipe,row) for row in rows[start-1:split-1]],dtype=np.bool_)
            frequency=float(mask.mean())
            if not PROTOCOL["minimum_signal_frequency"] <= frequency <= PROTOCOL["maximum_signal_frequency"]:
                filters["EMPIRICALLY_CONSTANT_OR_NEAR_CONSTANT"]+=1; continue
            behavior=atlas.digest([context,symbol,np.packbits(mask).tolist()])
            if behavior in seen:
                filters["EQUIVALENT_TRAINING_ENTRY_PATH"]+=1; continue
            seen[behavior]=batch
            path=np.where(mask,0,-1).astype(np.int8)
            prices=np.array([[[f["o"],f["h"],f["l"],f["c"],f.get("atr",0)] for f in rows]])
            metrics,hashes=fast.evaluate_grid(prices,path,start,fast.STOPS,fast.TARGETS,fast.HOLDS,*args)
            simulations+=len(metrics)
            best=int(np.argmax(metrics[:,0]-p["initial_capital_eur"]*metrics[:,1]/100))
            sampled=int(atlas.digest([recipe,symbol])[:12],16)%len(metrics)
            for index in {best,sampled}:
                exit_index,hold=divmod(index,len(fast.HOLDS));stop,target=divmod(exit_index,len(fast.TARGETS))
                candidate_recipe=dict(recipe,stop_atr=float(fast.STOPS[stop]),target_atr=float(fast.TARGETS[target]),max_hold_bars=int(fast.HOLDS[hold]))
                cid=atlas.digest({"recipe":atlas.canonical(candidate_recipe),"symbol":symbol})[:24]
                row={"id":cid,"recipe":candidate_recipe,"symbol":symbol,"group":proposal["group"],
                     "origin":proposal["origin"],"parent_id":proposal["parent_id"],"nominated_at":now,
                     "training_behavior":behavior,"training_trade_fingerprint":str(int(hashes[index])),
                     "training_score":float(metrics[index,0]-p["initial_capital_eur"]*metrics[index,1]/100),
                     "training_frequency":frequency,"selection":"TRAIN_BEST" if index==best else "EXPLORATORY_EXIT_SAMPLE"}
                pool[proposal["group"]].append(row)
    nominees=[]
    for group in grammar.GROUPS:
        rows=sorted(pool[group],key=lambda r:(-r["training_score"],r["id"]))
        if rows:
            nominees.append(rows[0])
        other=sorted((r for r in rows[1:] if r["id"]!=rows[0]["id"]),key=lambda r:atlas.digest([batch,r["id"]])) if rows else []
        if other:
            nominees.append(other[0])
    for row in nominees[:PROTOCOL["historical_rechecks"]]:
        single={row["symbol"]:market[row["symbol"]]}
        row["training"]=atlas.backtest(row["recipe"],single,timeline,start,split,p)
        row["diagnostic_windows"]=[{"from":atlas.iso(timeline[lo]),"to":atlas.iso(timeline[hi-1]+p["interval_minutes"]*60),
            "metrics":atlas.backtest(row["recipe"],single,timeline,lo,hi,p)} for lo,hi in windows]
        for window in row["diagnostic_windows"]:
            window["gate"]=atlas.gates(window["metrics"],p)
        row["historical_windows_positive"]=sum(w["metrics"]["net_pnl_eur"]>0 for w in row["diagnostic_windows"])
        row["final_evidence"]="FUTURE_ONLY_NOT_YET_OBSERVED"
        if row["id"] not in state["accounts"]:
            state["pending"].setdefault(row["id"],row)
    state["search_seen"]=dict(list(seen.items())[-30000:])
    state["batches"]=batch;state["total_simulations"]+=simulations
    state["search"]={"generated_at":atlas.iso(now),"batch":batch,"proposals":len(proposed),
        "exploration":sum(r["origin"]=="EXPLORATION" for r in proposed),"refinements":sum(r["origin"]=="REFINEMENT" for r in proposed),
        "filtered":dict(filters),"executed_simulations":simulations,"total_simulations":state["total_simulations"],
        "historical_rechecks":len(nominees),"training_from":atlas.iso(timeline[start]),"training_to":atlas.iso(timeline[split-1]),
        "windows":[{"from":atlas.iso(timeline[lo]),"to":atlas.iso(timeline[hi-1]+p["interval_minutes"]*60)} for lo,hi in windows],
        "final_test":"FROZEN_FUTURE_PAPER; active outcomes excluded from optimization",
        "historical_note":"All historical windows guide repeated selection; none is an untouched final holdout."}


def mark_benchmark(record, quote, p):
    benchmark=record.get("benchmark")
    if benchmark:
        record["buy_hold_pnl_eur"]=benchmark["qty"]*quote["sell"]*(1-p["fee_per_side"])-benchmark["cost"]


def final_gate(record,p,now):
    a=record["account"]
    m=atlas.metrics(a,p,record.get("buy_hold_pnl_eur"))
    enough_days=now-a["started_at"]>=p["forward_gate"]["minimum_days"]*86400
    enough_trades=len(a["trades"])>=p["forward_gate"]["minimum_closed_trades"]
    criteria=atlas.gates(m,p)
    return {"minimum_days":p["forward_gate"]["minimum_days"],"minimum_closes":p["forward_gate"]["minimum_closed_trades"],
            "days_observed":(now-a["started_at"])/86400,"days_met":enough_days,"closes_met":enough_trades,
            "eligible_for_assessment":enough_days and enough_trades and not a.get("equity_stale"),
            "criteria":criteria,"not_proof_of_profitability":True}


def step_account(record,market,books,now,p):
    a,recipe,symbol=record["account"],record["recipe"],record["symbol"]
    if atlas.digest(recipe)!=record["frozen_recipe_hash"]:
        raise ValueError("Attempted mutation of a nominated future test")
    pos=a["position"]
    try:
        quote=legacy.quote_for(books[symbol],p,now,pos["qty"] if pos else None)
    except (KeyError,ValueError,TypeError,IndexError):
        a["equity_stale"]=True;a["last_action"]="MISSING_EXECUTABLE_BOOK";return
    a["equity_stale"]=False;record["quote_at"]=books[symbol]["observed_at"]
    record["observed_risk_reasons"]=quote["reasons"]
    mark_benchmark(record,quote,p)
    atlas.mark(a,quote["sell"] if pos else 0,p)
    if pos:
        reason=("STOP" if quote["sell"]<=pos["stop"] else "TARGET" if quote["sell"]>=pos["target"] else
                "MAX_HOLD" if now-pos["entry_at"]>=recipe["max_hold_bars"]*p["interval_minutes"]*60 else None)
        if reason:
            before=copy.deepcopy(pos)
            trade=atlas.close(a,quote["sell"],now,reason,p)
            trade.update(entry_mid=before["entry_mid"],exit_mid=quote["mid"])
            trade["attribution"]=postmortem(trade,p)
            atlas.mark(a,0,p)
        else:
            a["last_action"]="HOLD_POSITION"
        return
    gate=final_gate(record,p,now)
    if gate["eligible_for_assessment"]:
        a["status"]="FORWARD_CRITERIA_MET" if gate["criteria"]["passed"] else "OBSERVATION_COMPLETE"
        a["last_action"]="FROZEN_FINAL_ASSESSED";return
    if now-a["started_at"]>=PROTOCOL["maximum_observation_days"]*86400:
        a["status"]="INSUFFICIENT_FINAL_SAMPLE";a["last_action"]="FINAL_SAMPLE_INCOMPLETE";return
    if a["cash"]<p["trade_eur"]*(1+p["fee_per_side"]):
        a["status"]="EXHAUSTED";a["last_action"]="INSUFFICIENT_VIRTUAL_CASH";return
    rows=market.get(symbol,[]);step=p["interval_minutes"]*60
    if not rows or not 0<=now-rows[-1]["t"]-step<step:
        a["last_action"]="MISSING_FRESH_CANDLE";return
    f=rows[-1]
    if a["last_signal_t"] is not None and f["t"]<=a["last_signal_t"]:
        a["last_action"]="WAIT_FOR_NEW_CANDLE";return
    if not atlas.signal(recipe,f):
        a["last_signal_t"]=f["t"];a["last_action"]="WAIT_FOR_SIGNAL";return
    if atlas.enter(a,recipe,symbol,f,quote["buy"],now,p,LANE):
        a["last_signal_t"]=f["t"];a["position"]["entry_mid"]=quote["mid"]
        a["position"]["observed_risk_reasons"]=list(quote["reasons"])
        if not record.get("benchmark"):
            record["benchmark"]={"qty":a["position"]["qty"],"cost":a["position"]["cost_total"],"started_at":now}
        mark_benchmark(record,quote,p);atlas.mark(a,quote["sell"],p)


def admissions(state,market,books,now,p):
    step=p["interval_minutes"]*60;bar=int(now//step)
    active=[r for r in state["accounts"].values() if r["account"]["status"] not in COMPLETE or r["account"]["position"]]
    families=Counter(r["group"] for r in active);assets=Counter(r["symbol"] for r in active)
    admitted=sum(r.get("admission_bar")==bar for r in state["accounts"].values())
    budget=min(PROTOCOL["max_new_per_check"],PROTOCOL["slots"]-len(active),PROTOCOL["max_new_per_signal_bar"]-admitted)
    state["pending"]={cid:r for cid,r in state["pending"].items() if now-r["nominated_at"]<=PROTOCOL["pending_max_age_bars"]*step and cid not in state["accounts"]}
    seen={r["forward_behavior"] for r in state["accounts"].values() if r.get("forward_behavior")}
    opened=0
    while opened<budget:
        pool=sorted(state["pending"].values(),key=lambda r:(assets[r["symbol"]],families[r["group"]],atlas.digest([bar,r["id"]])))
        selected=None
        for row in pool:
            if assets[row["symbol"]]>=PROTOCOL["per_asset"] or families[row["group"]]>=PROTOCOL["per_family"]:
                continue
            rows=market.get(row["symbol"],[])
            if not rows or not 0<=now-rows[-1]["t"]-step<step or not atlas.signal(row["recipe"],rows[-1]):
                continue
            behavior=atlas.digest([row["symbol"],[atlas.signal(row["recipe"],f) for f in rows[-120:] if "atr" in f],
                                  row["recipe"]["stop_atr"],row["recipe"]["target_atr"],row["recipe"]["max_hold_bars"]])
            if behavior in seen:
                continue
            a=atlas.account(p,now);a["status"]="V2_FINAL_OBSERVATION"
            record=copy.deepcopy(row)|{"account":a,"frozen_recipe_hash":atlas.digest(row["recipe"]),
                    "admission_bar":bar,"forward_behavior":behavior,"final_started_at":now}
            step_account(record,market,books,now,p)
            if not a["position"]:
                continue
            selected=record;seen.add(behavior);break
        if selected is None:
            break
        state["accounts"][selected["id"]]=selected;state["pending"].pop(selected["id"])
        assets[selected["symbol"]]+=1;families[selected["group"]]+=1;opened+=1
    # Keep a bounded representative waiting queue, not only profitable candidates.
    compact={}
    for group in grammar.GROUPS:
        for row in sorted((r for r in state["pending"].values() if r["group"]==group),key=lambda r:(-r["nominated_at"],r["id"]))[:32]:
            compact[row["id"]]=row
    state["pending"]=compact
    state["sampling"]={"new_entries":opened,"entries_this_signal_bar":admitted+opened,
                       "active_by_asset":dict(assets),"active_by_family":dict(families),
                       "waiting":len(compact),"next_time_cohort_at":atlas.iso((bar+1)*step)}


def cycle(state,checkpoint,seed,market,books,now,p,errors=None,screen=True):
    check_state(state,p)
    slot=int(now//300)
    if state["last_slot"] is not None and slot<=state["last_slot"]:
        return False
    for record in state["accounts"].values():
        if record["account"]["status"] not in COMPLETE or record["account"]["position"]:
            step_account(record,market,books,now,p)
    state["learning"]=learn(state,seed,p,now)
    state["errors"]=dict(errors or {})
    if screen:
        try:
            search(state,checkpoint,p,now)
        except (ValueError,KeyError,TypeError,IndexError):
            state["errors"]["historical_search"]="UNAVAILABLE_LAST_DIAGNOSTICS_PRESERVED"
    admissions(state,market,books,now,p)
    state["checked_at"]=now;state["cycles"]+=1;state["last_slot"]=slot
    return True


def report(state,p):
    accounts=[]
    for record in state["accounts"].values():
        a=record["account"]
        accounts.append({key:record.get(key) for key in ("id","symbol","group","origin","parent_id","recipe",
                         "frozen_recipe_hash","quote_at","observed_risk_reasons","training","diagnostic_windows",
                         "historical_windows_positive","nominated_at")} |
                        {"started_at":atlas.iso(a["started_at"]),"status":a["status"],"cash":a["cash"],"equity":a["equity"],
                         "equity_stale":a.get("equity_stale",False),"position":a["position"],"trades":a["trades"],
                         "last_action":a["last_action"],"metrics":atlas.metrics(a,p,record.get("buy_hold_pnl_eur")),
                         "cash_benchmark_pnl_eur":0.,"final_gate":final_gate(record,p,state["checked_at"]),
                         "feedback_sealed":a["status"] not in COMPLETE,"validated":False})
    trades=[t for a in accounts for t in a["trades"]]
    return {"schema":1,"version":VERSION,"paper_only":True,"lane":LANE,"generated_at":atlas.iso(state["checked_at"]),
            "protocol_registered_at":atlas.iso(state["created_at"]),"protocol_hash":atlas.digest(PROTOCOL),
            "protocol":state["protocol"],"policy_hash":state["policy_hash"],"validated":False,"stale_after_minutes":12,
            "check_interval_minutes":5,"signal_interval_minutes":p["interval_minutes"],
            "initial_capital_per_account":p["initial_capital_eur"],"trade_eur":p["trade_eur"],"fee_per_side":p["fee_per_side"],
            "forward_gate":copy.deepcopy(p["forward_gate"]),"assessment_criteria":copy.deepcopy(p["gate"]),
            "sampling":state.get("sampling"),"search":state["search"],
            "learning":dict(state["learning"],sealed_active_v2_accounts=sum(a["feedback_sealed"] for a in accounts)),"errors":state["errors"],
            "summary":{"accounts":len(accounts),"active":sum(a["status"] not in COMPLETE for a in accounts),
                       "open":sum(a["position"] is not None for a in accounts),"closed":len(trades),
                       "net_pnl_eur":sum(a["metrics"]["net_pnl_eur"] for a in accounts),
                       "realized_pnl_eur":sum(t["pnl"] for t in trades),"fees_closed_eur":sum(t["fees"] for t in trades),
                       "criteria_met":sum(a["status"]=="FORWARD_CRITERIA_MET" for a in accounts),
                       "stale_accounts":sum(a["equity_stale"] for a in accounts)},
            "accounts":accounts,"warnings":["Independent diagnostic accounts; not one financeable portfolio.",
            "Historical windows are reused for selection. Only frozen future observation is final evidence.",
            "Multiple testing and overlapping assets limit certainty; criteria met is not proof of profit.",
            "Long-only spot PAPER. Five-minute checks do not imply five-minute trading signals."]}


def read(path):
    if not path.exists():
        return {}
    data=json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data,dict):
        raise ValueError("Expected an object")
    return data


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint",type=Path);parser.add_argument("--seed",type=Path,required=True)
    parser.add_argument("--state",type=Path,required=True);parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    if len({getattr(args,key).resolve() for key in ("checkpoint","seed","state","output")})!=4:
        raise SystemExit("V2 inputs, state and report must be separate")
    p=read(Path(__file__).with_name("policy.json"));now=int(time.time())
    state=read(args.state) if args.state.exists() else initial_state(p,now)
    check_state(state,p)
    if state["last_slot"] is None or int(now//300)>state["last_slot"]:
        checkpoint,seed=read(args.checkpoint),read(args.seed)
        state["learning"]=learn(state,seed,p,now)
        search_errors={}
        try:
            search(state,checkpoint,p,now)
        except (ValueError,KeyError,TypeError,IndexError):
            search_errors["historical_search"]="UNAVAILABLE_LAST_DIAGNOSTICS_PRESERVED"
        # Observe fresh books after computation; never backdate a fill to its start.
        market,books,errors=legacy.collect(state,p,int(time.time()))
        cycle(state,checkpoint,seed,market,books,int(time.time()),p,dict(errors,**search_errors),screen=False)
        atlas.atomic_json(args.state,state)
    atlas.atomic_json(args.output,report(state,p))


if __name__=="__main__":
    main()
