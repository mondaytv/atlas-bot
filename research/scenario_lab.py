"""Conditional sampled trade outcomes. No exhaustive future, signal optimization or order IO."""
import math

import atlas_research as atlas

VERSION="atlas-scenario-bootstrap-v1"
PATHS=2048
BLOCK_BARS=6
MIN_HISTORY=180


def wilson(count,total):
    z=1.959963984540054
    p=count/total;den=1+z*z/total
    center=(p+z*z/(2*total))/den
    half=z*math.sqrt(p*(1-p)/total+z*z/(4*total*total))/den
    return [max(0.,center-half),min(1.,center+half)]


def simulate(candles,plan,policy,paths=PATHS):
    """Moving-block bootstrap of observed OHLC/gap ratios, with same-bar stop first."""
    import numpy as np
    if len(candles)<MIN_HISTORY:
        return {"version":VERSION,"status":"INSUFFICIENT_HISTORY","historical_bars":len(candles),"minimum_bars":MIN_HISTORY,
                "all_possible_outcomes":False,"predictive_guarantee":False}
    if not 64<=paths<=8192:
        raise ValueError("Invalid scenario resource budget")
    if not all(math.isfinite(plan[k]) and plan[k]>0 for k in ("mid","entry_price","exit_ratio","stop","target")):
        raise ValueError("Invalid hypothesis")
    if not plan["stop"]<plan["entry_price"]<plan["target"] or not 6<=plan["horizon_bars"]<=72:
        raise ValueError("Invalid stop/target/horizon")
    ratios=[]
    for previous,row in zip(candles,candles[1:]):
        if row["t"]-previous["t"]!=plan["interval_minutes"]*60:
            raise ValueError("Historical gap: no invented returns")
        ratios.append((row["o"]/previous["c"],row["h"]/row["o"],row["l"]/row["o"],row["c"]/row["o"]))
    data=np.asarray(ratios,dtype=float)
    if not np.isfinite(data).all() or (data<=0).any():
        raise ValueError("Invalid historical ratios")
    seed=int(atlas.digest({"version":VERSION,"data":candles,"symbol":plan["symbol"],
                          "interval_minutes":plan["interval_minutes"],"horizon_bars":plan["horizon_bars"]})[:16],16)
    rng=np.random.default_rng(seed)
    current=np.full(paths,plan["mid"]);active=np.ones(paths,dtype=np.bool_)
    fills=np.zeros(paths);reasons=np.full(paths,2,dtype=np.int8);offsets=np.zeros(paths,dtype=np.int64)
    block=min(BLOCK_BARS,len(data))
    for bar in range(plan["horizon_bars"]):
        if bar%block==0:
            offsets=rng.integers(0,len(data)-block+1,size=paths)
        sampled=data[offsets+bar%block]
        opening=current*sampled[:,0];high=opening*sampled[:,1];low=opening*sampled[:,2];close=opening*sampled[:,3]
        stopped=active&(low<=plan["stop"])
        targeted=active&~stopped&(high>=plan["target"])
        fills[stopped]=np.minimum(opening[stopped],plan["stop"])*plan["exit_ratio"]
        fills[targeted]=plan["target"]*plan["exit_ratio"]
        reasons[stopped]=0;reasons[targeted]=1
        active&=~(stopped|targeted);current=close
    fills[active]=current[active]*plan["exit_ratio"]
    qty=policy["trade_eur"]/plan["entry_price"]
    net=qty*fills*(1-policy["fee_per_side"])-policy["trade_eur"]*(1+policy["fee_per_side"])
    loss_count=int((net<0).sum());q05,q50,q95=np.quantile(net,[.05,.5,.95])
    tail=net[net<=q05]
    outcomes={name:{"count":int((reasons==i).sum()),"probability":float((reasons==i).mean()),
                    "mean_net_pnl_eur":float(net[reasons==i].mean()) if (reasons==i).any() else None}
              for i,name in enumerate(("STOP","TARGET","TIME_LIMIT"))}
    def gap(stress):
        opened=plan["mid"]*(1+stress)
        raw=min(opened,plan["stop"]) if opened<=plan["stop"] else plan["target"] if opened>=plan["target"] else opened
        return qty*raw*plan["exit_ratio"]*(1-policy["fee_per_side"])-policy["trade_eur"]*(1+policy["fee_per_side"])
    return {"version":VERSION,"status":"COMPLETE","method":"MOVING_BLOCK_BOOTSTRAP_OHLC_WITH_GAPS",
        "paths":paths,"seed":seed,"block_bars":block,"historical_bars":len(candles),
        "common_random_paths":True,
        "history_from":atlas.iso(candles[0]["t"]),"history_to":atlas.iso(candles[-1]["t"]+plan["interval_minutes"]*60),
        "plan":plan,"fee_per_side":policy["fee_per_side"],"notional_eur":policy["trade_eur"],
        "mean_net_pnl_eur":float(net.mean()),"median_net_pnl_eur":float(q50),"p05_net_pnl_eur":float(q05),
        "p95_net_pnl_eur":float(q95),"expected_shortfall_05_eur":float(tail.mean()),
        "sample_min_net_pnl_eur":float(net.min()),"sample_max_net_pnl_eur":float(net.max()),
        "estimated_loss_probability":loss_count/paths,"monte_carlo_sampling_interval_95":wilson(loss_count,paths),
        "outcomes":outcomes,"stress_tests":[{"gap_return":x,"net_pnl_eur":gap(x),"probability":None,"execution_assumption":"CURRENT_FRICTION_NOT_STRESSED_BOOK"} for x in (-.1,-.3,.2)]+
            [{"event":"NO_EXECUTABLE_LIQUIDITY","net_pnl_eur":None,"probability":None}],
        "all_possible_outcomes":False,"predictive_guarantee":False,"news_effects_modelled":False,
        "uncertainty_note":"Sampling interval describes Monte Carlo sampling error conditional on this model, not future market uncertainty.",
        "limitations":["Only sampled historical return paths, not every possible future.",
            "Unseen crises, regime changes and current news are not assigned invented probabilities.",
            "Future spread/depth are unknown; current observed exit friction is held constant in the simulation.",
            "Stop before target if both touched in a sampled bar; stops may be exceeded by gaps.",
            "No setup or order is authorized by these statistics. No parameters are optimized to improve this output."]}
