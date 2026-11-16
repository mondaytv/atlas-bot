"""Preregistered intraday signal PAPER lane: a signal arrives, a virtual position opens and closes within a day."""
import argparse
import copy
import inspect
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path

import atlas_research as atlas
import explore_research as market

try:
    from zoneinfo import ZoneInfo
    LOCAL = ZoneInfo("Europe/Rome")
except Exception:  # Runner without tz database: report days in UTC and say so.
    LOCAL = timezone.utc

VERSION = "atlas-signal-day-v1"
LANE = "SIGNAL_DAY_PAPER"
INTERVAL_MINUTES = 60
SYMBOLS = ("BTC", "ETH")
STUDY_DAYS = 28
MINIMUM_CLOSED = 10
# A trade is opened only when the distance to the target is at least this many times the
# measured round-trip cost (two fees plus the observed buy/sell gap). Fixed before any observation.
MIN_TARGET_TO_COST = 2.0
# Every rule runs twice on the same signals and the same observed Kraken books; only the fee differs.
# "kraken" is the frozen ATLAS fee. "low" is a what-if at a published entry-tier taker fee of 0.25% per side
# (Bitvavo fee page, read 2026-11-16): its real order book is NOT observed here, so it is a cost scenario only.
COST_TIERS = {"kraken": {"label": "Costi Kraken attuali", "fee_per_side": .008, "observed_venue": True},
              "low": {"label": "Ipotesi costi bassi", "fee_per_side": .0025, "observed_venue": False}}
RULES = {
    "breakout": {"label": "Rottura dei massimi",
                 "plain": "Compra quando la candela da 1 ora chiude sopra il massimo delle 20 ore precedenti, con volume sopra la media e prezzo sopra la media a 50 ore.",
                 "recipe": {"family": "breakout", "lookback": 20, "volume_filter": True, "trend_filter": True,
                            "stop_atr": 2.0, "target_atr": 6.0, "max_hold_bars": 24}},
    "pullback": {"label": "Rientro nel trend",
                 "plain": "Compra quando il trend a 1 ora e' positivo (media 20 sopra media 50), il prezzo e' sceso sotto la media a 20 ore con RSI fino a 40 e l'ultima candela torna a salire.",
                 "recipe": {"family": "pullback", "fast": 20, "slow": 50, "rsi": 40, "volume_filter": False, "trend_filter": False,
                            "stop_atr": 2.0, "target_atr": 6.0, "max_hold_bars": 24}},
    "trend": {"label": "Spinta di tendenza",
              "plain": "Compra quando il prezzo e' sopra la media a 10 ore, la media a 10 e' sopra quella a 50 e il prezzo e' salito nelle ultime 6 ore.",
              "recipe": {"family": "trend", "fast": 10, "slow": 50, "momentum": 6, "volume_filter": False, "trend_filter": False,
                         "stop_atr": 2.0, "target_atr": 6.0, "max_hold_bars": 24}},
}


def account_keys():
    return [rule+":"+tier for rule in RULES for tier in COST_TIERS]


def lane_policy(p, tier="kraken"):
    """Same execution limits as the frozen policy; only candle interval, the two assets and the tier fee differ."""
    q = copy.deepcopy(p)
    q["interval_minutes"] = INTERVAL_MINUTES
    q["symbols"] = {symbol: p["symbols"][symbol] for symbol in SYMBOLS}
    q["fee_per_side"] = COST_TIERS[tier]["fee_per_side"]
    return q


def protocol(p):
    return {"version": VERSION, "paper_only": True, "real_orders_enabled": False, "lane": LANE,
            "interval_minutes": INTERVAL_MINUTES, "symbols": list(SYMBOLS), "quote_currency": "EUR",
            "rules": copy.deepcopy(RULES), "cost_tiers": copy.deepcopy(COST_TIERS), "one_position_per_account": True, "long_only": True, "leverage": False,
            "initial_capital_per_account": p["initial_capital_eur"], "trade_eur": p["trade_eur"],
            "frozen_atlas_fee_per_side": p["fee_per_side"], "book_latency_buffer": p["book_latency_buffer"],
            "entry_limits": {key: p[key] for key in ("max_spread_pct", "max_impact_pct", "min_depth_multiple", "min_volume_eur_24h")},
            "minimum_target_to_cost": MIN_TARGET_TO_COST, "study_days": STUDY_DAYS, "minimum_closed_per_account": MINIMUM_CLOSED,
            "algorithm_hash": atlas.digest([inspect.getsource(fn) for fn in (
                atlas.features, atlas.signal, atlas.enter, atlas.close, atlas.mark, atlas.execution, atlas.walk_book,
                market.collect, lane_policy, manage, consider, update_benchmarks, cycle)]),
            "parameter_tuning_during_study": False, "feedback_to_other_models": False,
            "benchmark": "Buy and hold of the same assets from the same start, EUR100 each, same tier fee and book execution",
            "low_cost_tier_limit": "Hypothetical fee applied to observed Kraken books; not a measurement of another exchange",
            "minima_are_not_proof": True}


def initial_state(p, now):
    atlas.validate_policy(p)
    return {"schema": 1, "version": VERSION, "paper_only": True, "protocol": protocol(p),
            "protocol_hash": atlas.digest(protocol(p)), "policy_hash": atlas.digest(p), "registered_at": now,
            "market_started_at": None, "study_end_at": None, "last_slot": None, "cycles": 0,
            "status": "WAITING_FOR_MARKET_DATA",
            "accounts": {key: atlas.account(p, now) for key in account_keys()},
            "evaluated": {key: {} for key in account_keys()},
            "counters": {key: {"signals": 0, "entered": 0, "skipped_costs": 0, "skipped_execution": 0} for key in account_keys()},
            "benchmarks": {}, "cache": {}, "errors": {}}


def validate(state, p):
    atlas.validate_policy(p)
    if (state.get("version") != VERSION or state.get("protocol_hash") != atlas.digest(protocol(p))
            or state.get("policy_hash") != atlas.digest(p)):
        raise ValueError("Signal-day protocol changed: keep existing accounts and start an explicit new study")
    if COST_TIERS["kraken"]["fee_per_side"] != p["fee_per_side"]:
        raise ValueError("Kraken tier must equal the frozen ATLAS fee")
    if set(state["accounts"]) != set(account_keys()):
        raise ValueError("Invalid signal-day accounts")


def manage(a, recipe, books, now, q, ended):
    """Mark an open position at the executable bid and close it on stop, target, time or study end."""
    pos = a["position"]
    try:
        price = atlas.execution(books[pos["symbol"]], q, now, pos["qty"])["sell"]
        if not math.isfinite(price) or price <= 0:
            raise ValueError("Invalid bid")
    except (KeyError, ValueError, TypeError, IndexError):
        a["equity_stale"] = True
        a["last_action"] = "EXIT_WAITING_FOR_FRESH_BID"  # Never fabricate a fill.
        return
    a["equity_stale"] = False
    atlas.mark(a, price, q)
    reason = ("STUDY_END" if ended else "STOP" if price <= pos["stop"] else "TARGET" if price >= pos["target"] else
              "MAX_HOLD" if now-pos["entry_at"] >= recipe["max_hold_bars"]*INTERVAL_MINUTES*60 else None)
    if reason:
        atlas.close(a, price, now, reason, q)
        atlas.mark(a, 0, q)
    else:
        a["last_action"] = "MANAGING_OPEN_POSITION"


def consider(a, recipe, seen, counts, rows_by_symbol, books, now, q):
    """Evaluate each fresh completed hourly candle once; enter at the current observed book only."""
    step = INTERVAL_MINUTES*60
    a["last_action"] = "WAIT_FOR_SIGNAL"
    if a["cash"] < q["trade_eur"]*(1+q["fee_per_side"]):
        a["last_action"] = "CAPITAL_LIMIT_NO_RESET"
        return
    for symbol in SYMBOLS:
        rows = rows_by_symbol.get(symbol) or []
        if not rows or not 0 <= now-rows[-1]["t"]-step < step:
            continue
        f = rows[-1]
        if seen.get(symbol) is not None and f["t"] <= seen[symbol]:
            continue
        if not atlas.signal(recipe, f):
            seen[symbol] = f["t"]
            continue
        try:
            quote = atlas.execution(books[symbol], q, now)
        except (KeyError, ValueError, TypeError, IndexError):
            a["last_action"] = "SIGNAL_WAITING_FOR_EXECUTABLE_BOOK"  # Retry within the same candle.
            continue
        seen[symbol] = f["t"]
        counts["signals"] += 1
        if not quote["entry_ok"]:
            counts["skipped_execution"] += 1
            a["last_action"] = "SIGNAL_SKIPPED_EXECUTION_LIMITS"
            continue
        round_trip = 2*q["fee_per_side"]+(quote["buy"]-quote["sell"])/quote["mid"]
        if recipe["target_atr"]*f["atr"]/quote["buy"] < MIN_TARGET_TO_COST*round_trip:
            counts["skipped_costs"] += 1
            a["last_action"] = "SIGNAL_SKIPPED_TARGET_TOO_SMALL_FOR_COSTS"
            continue
        if atlas.enter(a, recipe, symbol, f, quote["buy"], now, q, LANE):
            counts["entered"] += 1
            atlas.mark(a, quote["sell"], q)
            return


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
        update_benchmarks(state, books, now, p)  # Frozen once the study is over and flat.
    for key, a in state["accounts"].items():
        rule, tier = key.split(":")
        recipe, tiered = RULES[rule]["recipe"], lane_policy(p, tier)
        if a["position"]:
            manage(a, recipe, books, now, tiered, ended)  # Never reopen in the same check.
        elif not ended:
            consider(a, recipe, state["evaluated"][key], state["counters"][key], rows_by_symbol, books, now, tiered)
    if ended and not any(a["position"] for a in state["accounts"].values()):
        state["status"] = "COMPLETED"
        state.setdefault("completed_at", now)
    return True


def local_day(ts):
    return datetime.fromtimestamp(ts, LOCAL).date().isoformat()


def daily(trades):
    days = {}
    for t in trades:
        row = days.setdefault(local_day(t["exit_at"]), {"closed": 0, "wins": 0, "pnl_eur": 0.0, "fees_eur": 0.0})
        row["closed"] += 1
        row["wins"] += t["pnl"] > 0
        row["pnl_eur"] += t["pnl"]
        row["fees_eur"] += t["fees"]
    return [dict(date=day, **days[day]) for day in sorted(days, reverse=True)]


def tier_report(state, p, tier):
    benchmarks = state["benchmarks"].get(tier, {})
    known = [b["pnl_eur"] for b in benchmarks.values() if b["pnl_eur"] is not None]
    buy_hold = sum(known)/len(known) if benchmarks and len(known) == len(benchmarks) else None
    accounts, everything = {}, []
    for rule in RULES:
        key = rule+":"+tier
        a = state["accounts"][key]
        accounts[rule] = {"label": RULES[rule]["label"], "rule": RULES[rule]["plain"], "recipe": RULES[rule]["recipe"],
                          "cash": a["cash"], "equity": a["equity"], "equity_stale": a.get("equity_stale", False),
                          "position": a["position"], "trades": a["trades"][-50:], "metrics": atlas.metrics(a, p, buy_hold),
                          "last_action": a["last_action"], "counters": state["counters"][key], "daily": daily(a["trades"])}
        everything += a["trades"]
    days = daily(everything)
    elapsed = (state.get("checked_at", state["registered_at"])-state["market_started_at"])/86400 if state["market_started_at"] else 0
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
    net = sum(row["metrics"]["net_pnl_eur"] for row in accounts.values())
    return {"label": COST_TIERS[tier]["label"], "fee_per_side": COST_TIERS[tier]["fee_per_side"],
            "observed_venue": COST_TIERS[tier]["observed_venue"], "hypothetical_costs": not COST_TIERS[tier]["observed_venue"],
            "accounts": accounts, "daily": days,
            "summary": {"days_elapsed": elapsed, "closed_trades": len(everything), "net_pnl_eur": net,
                        "realized_pnl_eur": sum(t["pnl"] for t in everything), "fees_eur": sum(t["fees"] for t in everything),
                        "days_with_closes": len(days), "positive_days": sum(d["pnl_eur"] > 0 for d in days),
                        "negative_days": sum(d["pnl_eur"] < 0 for d in days),
                        "best_day_eur": max((d["pnl_eur"] for d in days), default=None),
                        "worst_day_eur": min((d["pnl_eur"] for d in days), default=None),
                        "average_net_per_elapsed_day_eur": net/elapsed if elapsed >= 1 else None,
                        "buy_hold_pnl_eur": buy_hold, "benchmark_stale": stale,
                        "minimum_sample_met": enough, "accounts_positive_and_above_buy_hold": winners,
                        "verdict": verdict, "validated": False}}


def report(state, p):
    tiers = {tier: tier_report(state, p, tier) for tier in COST_TIERS}
    return {"schema": 1, "version": VERSION, "paper_only": True, "real_orders_enabled": False, "lane": LANE,
            "generated_at": atlas.iso(state.get("checked_at", state["registered_at"])),
            "stale_after_minutes": 12, "check_interval_minutes": 5, "signal_interval_minutes": INTERVAL_MINUTES,
            "day_timezone": getattr(LOCAL, "key", "UTC"),
            "protocol": state["protocol"], "protocol_hash": state["protocol_hash"],
            "registered_at": atlas.iso(state["registered_at"]),
            "market_started_at": atlas.iso(state["market_started_at"]) if state["market_started_at"] else None,
            "study_end_at": atlas.iso(state["study_end_at"]) if state["study_end_at"] else None,
            "status": state["status"], "cycles": state["cycles"], "tiers": tiers,
            "cost_effect_net_eur": tiers["low"]["summary"]["net_pnl_eur"]-tiers["kraken"]["summary"]["net_pnl_eur"],
            "errors": state["errors"],
            "limits": ["PAPER only: no order is sent anywhere; results are simulated on observed public books.",
                       "Checks are planned every five minutes; stops are sampled, gaps can exceed them.",
                       "Three fixed rules on two assets: a positive month can be chance, not a proven edge.",
                       "A signal whose target is smaller than twice the round-trip cost is skipped, not traded.",
                       "The low-cost tier applies a hypothetical fee to Kraken books; another exchange's real spread and depth are not measured.",
                       "Daily euro figures refer to EUR100 virtual trades and are not a forecast of real income.",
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
        raise SystemExit("Signal-day state and report must be separate")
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
