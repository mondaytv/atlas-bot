"""Preregistered V3 PAPER lane: daily trend filter built from the losses of earlier lanes.

Lessons applied (diagnosis of 185 closed PAPER trades, 2026-11-19): 92% were opened while the daily
trend was down or flat; 90%+ ended at the stop; losses came mostly from direction, not only fees.
So V3 trades only BTC and ETH, only on completed daily candles, only while the daily trend is up
(close above a rising 50-day mean), lets winners run without a fixed target, and leaves on a daily
close below its trend line or on a wide 3 ATR stop. Fewer, longer trades. Cash is a valid outcome.
"""
import argparse
import copy
import inspect
import json
import math
import time
from pathlib import Path

import atlas_research as atlas
import explore_research as market

VERSION = "atlas-trend-v3"
LANE = "TREND_V3_PAPER"
INTERVAL_MINUTES = 1440
SYMBOLS = ("BTC", "ETH")
STUDY_DAYS = 90
MINIMUM_CLOSED = 10
STOP_ATR = 3.0
REGIME_SLOPE_DAYS = 5
COST_TIERS = {"kraken": {"label": "Costi Kraken attuali", "fee_per_side": .008, "observed_venue": True},
              "low": {"label": "Ipotesi costi bassi", "fee_per_side": .0025, "observed_venue": False}}
RULES = {
    "trend": {"label": "Tendenza giornaliera",
              "plain": "Compra se il prezzo giornaliero e' sopra la media a 50 giorni in salita, sopra la media a 20 giorni e piu' alto di 20 giorni fa. Esce se una chiusura giornaliera scende sotto la media a 50 giorni.",
              "exit_mean": "sma50"},
    "breakout": {"label": "Rottura in tendenza",
                 "plain": "Compra se, con la media a 50 giorni in salita e il prezzo sopra, la chiusura giornaliera supera il massimo dei 20 giorni precedenti. Esce se una chiusura scende sotto la media a 20 giorni.",
                 "exit_mean": "sma20"},
    "pullback": {"label": "Rientro in tendenza",
                 "plain": "Compra se, con la media a 50 giorni in salita e il prezzo sopra, il prezzo torna sopra la media a 20 giorni dopo esserci sceso sotto. Esce se una chiusura scende sotto la media a 50 giorni.",
                 "exit_mean": "sma50"},
}
LESSONS = ["Il 92% delle 185 operazioni chiuse prima di V3 era stato aperto con il mercato giornaliero in discesa o laterale.",
           "Oltre il 90% di quelle operazioni e' finito allo stop: le perdite venivano soprattutto dalla direzione del mercato, non solo dalle commissioni.",
           "Gli acquisti 'sul calo' (ritorno alla media) in un mercato che scende hanno perso quasi sempre.",
           "Le poche operazioni aperte con il mercato in salita hanno perso anch'esse: il filtro riduce il danno, non garantisce guadagni."]


def account_keys():
    return [rule+":"+tier for rule in RULES for tier in COST_TIERS]


def lane_policy(p, tier="kraken"):
    q = copy.deepcopy(p)
    q["interval_minutes"] = INTERVAL_MINUTES
    q["symbols"] = {symbol: p["symbols"][symbol] for symbol in SYMBOLS}
    q["fee_per_side"] = COST_TIERS[tier]["fee_per_side"]
    return q


def regime_up(rows):
    """Daily close above the 50-day mean, and that mean higher than five completed days earlier."""
    if len(rows) < REGIME_SLOPE_DAYS+1:
        return False
    f, before = rows[-1], rows[-1-REGIME_SLOPE_DAYS]
    if "sma50" not in f or "sma50" not in before:
        return False
    return f["c"] > f["sma50"] > before["sma50"]


def entry_signal(rule, rows):
    if len(rows) < 2 or "sma20" not in rows[-1] or "sma20" not in rows[-2] or not regime_up(rows):
        return False
    f, prev = rows[-1], rows[-2]
    if not f.get("atr") or f["atr"] <= 0:
        return False
    if rule == "trend":
        return f["c"] > f["sma20"] and f["mom20"] > 0
    if rule == "breakout":
        return f["c"] > f["high20"]
    if rule == "pullback":
        return prev["c"] <= prev["sma20"] and f["c"] > f["sma20"]
    raise ValueError("Unknown V3 rule")


def exit_signal(rule, f):
    mean = RULES[rule]["exit_mean"]
    return mean in f and f["c"] < f[mean]


def protocol(p):
    return {"version": VERSION, "paper_only": True, "real_orders_enabled": False, "lane": LANE,
            "interval_minutes": INTERVAL_MINUTES, "symbols": list(SYMBOLS), "quote_currency": "EUR",
            "rules": copy.deepcopy(RULES), "cost_tiers": copy.deepcopy(COST_TIERS), "stop_atr": STOP_ATR,
            "regime": "close > SMA50 and SMA50 > SMA50 five completed days earlier", "fixed_target": False,
            "one_position_per_account": True, "long_only": True, "leverage": False,
            "initial_capital_per_account": p["initial_capital_eur"], "trade_eur": p["trade_eur"],
            "frozen_atlas_fee_per_side": p["fee_per_side"], "book_latency_buffer": p["book_latency_buffer"],
            "entry_limits": {key: p[key] for key in ("max_spread_pct", "max_impact_pct", "min_depth_multiple", "min_volume_eur_24h")},
            "study_days": STUDY_DAYS, "minimum_closed_per_account": MINIMUM_CLOSED, "lessons": list(LESSONS),
            "algorithm_hash": atlas.digest([inspect.getsource(fn) for fn in (
                atlas.features, atlas.enter, atlas.close, atlas.mark, atlas.execution, atlas.walk_book,
                market.collect, lane_policy, regime_up, entry_signal, exit_signal, manage, consider,
                update_benchmarks, cycle)]),
            "parameter_tuning_during_study": False, "feedback_to_other_models": False,
            "designed_after_seeing_losses": True,
            "benchmark": "Cash (0) and buy and hold of BTC and ETH from the same start, EUR100 each, same tier fee and book execution",
            "low_cost_tier_limit": "Hypothetical fee applied to observed Kraken books; not a measurement of another exchange",
            "minima_are_not_proof": True}


def initial_state(p, now):
    atlas.validate_policy(p)
    return {"schema": 1, "version": VERSION, "paper_only": True, "protocol": protocol(p),
            "protocol_hash": atlas.digest(protocol(p)), "policy_hash": atlas.digest(p), "registered_at": now,
            "market_started_at": None, "study_end_at": None, "last_slot": None, "cycles": 0,
            "status": "WAITING_FOR_MARKET_DATA", "regime": {},
            "accounts": {key: atlas.account(p, now) for key in account_keys()},
            "evaluated": {key: {} for key in account_keys()},
            "counters": {key: {"candles_checked": 0, "blocked_by_trend_filter": 0, "signals": 0, "entered": 0,
                               "skipped_execution": 0} for key in account_keys()},
            "benchmarks": {}, "cache": {}, "errors": {}}


def validate(state, p):
    atlas.validate_policy(p)
    if (state.get("version") != VERSION or state.get("protocol_hash") != atlas.digest(protocol(p))
            or state.get("policy_hash") != atlas.digest(p)):
        raise ValueError("Trend V3 protocol changed: keep existing accounts and start an explicit new study")
    if COST_TIERS["kraken"]["fee_per_side"] != p["fee_per_side"]:
        raise ValueError("Kraken tier must equal the frozen ATLAS fee")
    if set(state["accounts"]) != set(account_keys()):
        raise ValueError("Invalid trend V3 accounts")


def manage(a, rule, rows_by_symbol, books, now, q, ended):
    """Mark at the executable bid; close on the wide stop (every check), on a daily close below the
    rule's trend line (once per new completed candle) or at study end. Never fabricate a fill."""
    pos = a["position"]
    try:
        price = atlas.execution(books[pos["symbol"]], q, now, pos["qty"])["sell"]
        if not math.isfinite(price) or price <= 0:
            raise ValueError("Invalid bid")
    except (KeyError, ValueError, TypeError, IndexError):
        a["equity_stale"] = True
        a["last_action"] = "EXIT_WAITING_FOR_FRESH_BID"
        return
    a["equity_stale"] = False
    atlas.mark(a, price, q)
    rows = rows_by_symbol.get(pos["symbol"]) or []
    fresh = rows[-1] if rows and rows[-1]["t"] > pos["signal_t"] and rows[-1]["t"] > pos.get("exit_checked_t", 0) else None
    reason = None
    if ended:
        reason = "STUDY_END"
    elif price <= pos["stop"]:
        reason = "STOP"
    elif fresh is not None:
        pos["exit_checked_t"] = fresh["t"]
        if exit_signal(rule, fresh):
            reason = "TREND_EXIT"
    if reason:
        atlas.close(a, price, now, reason, q)
        atlas.mark(a, 0, q)
    else:
        a["last_action"] = "MANAGING_OPEN_POSITION"


def consider(a, rule, seen, counts, rows_by_symbol, books, now, q):
    """Evaluate each fresh completed daily candle once; enter at the current observed book only."""
    step = INTERVAL_MINUTES*60
    a["last_action"] = "WAIT_FOR_SIGNAL"
    if a["cash"] < q["trade_eur"]*(1+q["fee_per_side"]):
        a["last_action"] = "CAPITAL_LIMIT_NO_RESET"
        return
    blocked = 0
    for symbol in SYMBOLS:
        rows = rows_by_symbol.get(symbol) or []
        if not rows or not 0 <= now-rows[-1]["t"]-step < step:
            continue
        f = rows[-1]
        if seen.get(symbol) is not None and f["t"] <= seen[symbol]:
            continue
        if not regime_up(rows):
            seen[symbol] = f["t"]
            counts["candles_checked"] += 1
            counts["blocked_by_trend_filter"] += 1
            blocked += 1
            continue
        if not entry_signal(rule, rows):
            seen[symbol] = f["t"]
            counts["candles_checked"] += 1
            continue
        try:
            quote = atlas.execution(books[symbol], q, now)
        except (KeyError, ValueError, TypeError, IndexError):
            a["last_action"] = "SIGNAL_WAITING_FOR_EXECUTABLE_BOOK"  # Retry within the same day.
            continue
        seen[symbol] = f["t"]
        counts["candles_checked"] += 1
        counts["signals"] += 1
        if not quote["entry_ok"]:
            counts["skipped_execution"] += 1
            a["last_action"] = "SIGNAL_SKIPPED_EXECUTION_LIMITS"
            continue
        if atlas.enter(a, {"stop_atr": STOP_ATR, "target_atr": 0.0}, symbol, f, quote["buy"], now, q, LANE):
            a["position"]["target"] = None  # No fixed target: the trend exit decides.
            counts["entered"] += 1
            atlas.mark(a, quote["sell"], q)
            return
    if blocked and a["last_action"] == "WAIT_FOR_SIGNAL":
        a["last_action"] = "TREND_FILTER_KEEPS_CASH"


def update_benchmarks(state, books, now, p):
    for tier, rows in state["benchmarks"].items():
        q = lane_policy(p, tier)
        for symbol, b in rows.items():
            try:
                price = atlas.execution(books[symbol], q, now, b["qty"])["sell"]
                b["pnl_eur"] = b["qty"]*price*(1-q["fee_per_side"])-b["cost"]
                b["stale"] = False
            except (KeyError, ValueError, TypeError, IndexError):
                b["stale"] = True


def cycle(state, rows_by_symbol, books, now, p, errors=None):
    validate(state, p)
    slot = int(now//300)
    if state["last_slot"] is not None and slot <= state["last_slot"]:
        return False
    q = lane_policy(p)
    state["errors"] = dict(errors or {})
    state["checked_at"] = now
    state["last_slot"] = slot
    state["cycles"] += 1
    state["regime"] = {symbol: {"trend_up": regime_up(rows_by_symbol[symbol]), "candle_t": rows_by_symbol[symbol][-1]["t"],
                                "close": rows_by_symbol[symbol][-1]["c"], "sma50": rows_by_symbol[symbol][-1].get("sma50")}
                       for symbol in SYMBOLS if rows_by_symbol.get(symbol)} or state.get("regime", {})
    if state["status"] == "COMPLETED":
        return True
    if not state["market_started_at"]:
        try:
            quotes = {symbol: atlas.execution(books[symbol], q, now) for symbol in SYMBOLS}
            if not all(quote["entry_ok"] for quote in quotes.values()):
                raise ValueError("Benchmark execution unavailable")
        except (KeyError, ValueError, TypeError, IndexError):
            return True
        state["benchmarks"] = {tier: {symbol: {"qty": q["trade_eur"]/quote["buy"],
                                               "cost": q["trade_eur"]*(1+COST_TIERS[tier]["fee_per_side"]),
                                               "entry_price": quote["buy"], "started_at": now, "pnl_eur": None, "stale": True}
                                      for symbol, quote in quotes.items()} for tier in COST_TIERS}
        state["market_started_at"] = now
        state["study_end_at"] = now+STUDY_DAYS*86400
        state["status"] = "COLLECTING"
    ended = now >= state["study_end_at"]
    if not ended or any(a["position"] for a in state["accounts"].values()):
        update_benchmarks(state, books, now, p)
    for key, a in state["accounts"].items():
        rule, tier = key.split(":")
        tiered = lane_policy(p, tier)
        if a["position"]:
            manage(a, rule, rows_by_symbol, books, now, tiered, ended)  # Never reopen in the same check.
        elif not ended:
            consider(a, rule, state["evaluated"][key], state["counters"][key], rows_by_symbol, books, now, tiered)
    if ended and not any(a["position"] for a in state["accounts"].values()):
        state["status"] = "COMPLETED"
        state.setdefault("completed_at", now)
    return True


def tier_report(state, p, tier):
    benchmarks = state["benchmarks"].get(tier, {})
    known = [b["pnl_eur"] for b in benchmarks.values() if b["pnl_eur"] is not None]
    buy_hold = sum(known)/len(known) if benchmarks and len(known) == len(benchmarks) else None
    accounts, everything = {}, []
    for rule in RULES:
        key = rule+":"+tier
        a = state["accounts"][key]
        accounts[rule] = {"label": RULES[rule]["label"], "rule": RULES[rule]["plain"],
                          "cash": a["cash"], "equity": a["equity"], "equity_stale": a.get("equity_stale", False),
                          "position": a["position"], "trades": a["trades"][-50:], "metrics": atlas.metrics(a, p, buy_hold),
                          "last_action": a["last_action"], "counters": state["counters"][key]}
        everything += a["trades"]
    enough = min(row["metrics"]["closed_trades"] for row in accounts.values()) >= MINIMUM_CLOSED
    stale = any(b["stale"] for b in benchmarks.values()) or not benchmarks
    winners = [rule for rule, row in accounts.items() if row["metrics"]["closed_trades"] >= MINIMUM_CLOSED
               and row["metrics"]["net_pnl_eur"] > 0 and row["metrics"]["buy_hold_excess_eur"] is not None
               and row["metrics"]["buy_hold_excess_eur"] > 0]
    if state["status"] != "COMPLETED":
        verdict = "COLLECTING_NO_FINAL_CONCLUSION"
    elif stale:
        verdict = "DATA_INCOMPLETE_NO_CONCLUSION"
    elif winners:
        verdict = "OBSERVED_POSITIVE_IN_THIS_SAMPLE_NOT_VALIDATED"
    elif not enough:
        verdict = "INSUFFICIENT_CLOSED_SAMPLE"
    else:
        verdict = "NO_PROFIT_DEMONSTRATED"
    # Per-account comparison: each account risks at most one EUR100 position, like one benchmark position.
    net_per_account = {rule: row["metrics"]["net_pnl_eur"] for rule, row in accounts.items()}
    return {"label": COST_TIERS[tier]["label"], "fee_per_side": COST_TIERS[tier]["fee_per_side"],
            "observed_venue": COST_TIERS[tier]["observed_venue"], "hypothetical_costs": not COST_TIERS[tier]["observed_venue"],
            "accounts": accounts,
            "summary": {"closed_trades": len(everything), "net_pnl_eur_sum_of_accounts": sum(net_per_account.values()),
                        "net_pnl_eur_per_account": net_per_account,
                        "realized_pnl_eur": sum(t["pnl"] for t in everything), "fees_eur": sum(t["fees"] for t in everything),
                        "buy_hold_pnl_eur_per_100": buy_hold, "cash_pnl_eur": 0.0, "benchmark_stale": stale,
                        "minimum_sample_met": enough, "accounts_positive_and_above_buy_hold": winners,
                        "verdict": verdict, "validated": False}}


def report(state, p):
    tiers = {tier: tier_report(state, p, tier) for tier in COST_TIERS}
    return {"schema": 1, "version": VERSION, "paper_only": True, "real_orders_enabled": False, "lane": LANE,
            "generated_at": atlas.iso(state.get("checked_at", state["registered_at"])),
            "stale_after_minutes": 12, "check_interval_minutes": 5, "signal_interval_minutes": INTERVAL_MINUTES,
            "protocol": state["protocol"], "protocol_hash": state["protocol_hash"],
            "registered_at": atlas.iso(state["registered_at"]),
            "market_started_at": atlas.iso(state["market_started_at"]) if state["market_started_at"] else None,
            "study_end_at": atlas.iso(state["study_end_at"]) if state["study_end_at"] else None,
            "status": state["status"], "cycles": state["cycles"], "regime": state.get("regime", {}), "tiers": tiers,
            "errors": state["errors"], "lessons": list(LESSONS),
            "limits": ["PAPER only: no order is sent anywhere; results are simulated on observed public books.",
                       "The rules were designed after seeing earlier losses: only future data from the start date counts.",
                       "Daily rules trade rarely: few or zero trades in 90 days is a likely and valid outcome.",
                       "Checks are planned every five minutes; stops are sampled, gaps can exceed them.",
                       "The low-cost tier applies a hypothetical fee to Kraken books; another exchange is not measured.",
                       "Other Atlas accounts and their records are never read, reset or modified by this module."]}


def read(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.state.resolve() == args.output.resolve():
        raise SystemExit("Trend V3 state and report must be separate")
    p = read(Path(__file__).with_name("policy.json"))
    now = int(time.time())
    if args.state.exists():
        state = read(args.state)
    else:
        state = initial_state(p, now)
        atlas.atomic_json(args.state, state)  # Register the protocol before any market observation.
    validate(state, p)
    if state["last_slot"] is None or now//300 > state["last_slot"]:
        rows, books, errors = market.collect(state, lane_policy(p), now)
        cycle(state, rows, books, int(time.time()), p, errors)
        atlas.atomic_json(args.state, state)
    atlas.atomic_json(args.output, report(state, p))


if __name__ == "__main__":
    main()
