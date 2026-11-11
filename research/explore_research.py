"""Unvalidated future PAPER experiments; no regime, profitability or risk-admission veto."""
import argparse
import copy
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import atlas_research as atlas

VERSION = "atlas-exploration-v1"
LANE = "UNFILTERED_EXPLORATORY_PAPER"
SLOTS = 64  # Computational sampling limit, independent diagnostic accounts.
SAMPLE_CLOSES = 10
OBSERVATION_DAYS = 28


def contract(p):
    return {"version": VERSION, "slots": SLOTS, "sample_closes": SAMPLE_CLOSES,
            "observation_days": OBSERVATION_DAYS, "policy_hash": atlas.digest(p)}


def initial_state(p, now):
    return {"version": VERSION, "paper_only": True, "contract": contract(p),
            "created_at": now, "last_slot": None, "cycles": 0, "accounts": {}, "cache": {}}


def collect(state, p, now):
    """Shared public observations; one feed per asset, regardless of account count."""
    step = p["interval_minutes"]*60
    expected = int(now//step)*step-step

    def one(item):
        symbol, pair = item
        rows = state["cache"].get(symbol, [])
        error, book = None, None
        if not rows or rows[-1]["t"] != expected:
            try:
                result = atlas.public_get("OHLC", {"pair": pair, "interval": p["interval_minutes"]})
                raw = next(value for key, value in result.items() if key != "last")
                rows = atlas.contiguous_tail(atlas.normalize_candles(raw, now, step), step)
            except (RuntimeError, ValueError, KeyError, TypeError, StopIteration, IndexError):
                error = "OHLC_UNAVAILABLE"
        try:
            raw = next(iter(atlas.public_get("Depth", {"pair": pair, "count": 100}).values()))
            book = {"bids": raw["bids"], "asks": raw["asks"], "observed_at": int(time.time()),
                    "volume_eur_24h": None}
            ticker = next(iter(atlas.public_get("Ticker", {"pair": pair}).values()))
            book["volume_eur_24h"] = float(ticker["v"][1])*float(ticker["p"][1])
        except (RuntimeError, ValueError, KeyError, TypeError, StopIteration, IndexError):
            error = error or ("TICKER_UNAVAILABLE" if book else "BOOK_UNAVAILABLE")
        return symbol, rows, book, error

    market, books, errors = {}, {}, {}
    with ThreadPoolExecutor(max_workers=len(p["symbols"])) as pool:
        for symbol, rows, book, error in pool.map(one, p["symbols"].items()):
            if rows:
                state["cache"][symbol] = rows
            if len(rows) >= p["warmup_bars"] and rows[-1]["t"] == expected:
                market[symbol] = atlas.features(rows)
            if book:
                books[symbol] = book
            if error:
                errors[symbol] = error
    return market, books, errors


def quote_for(book, p, now, qty=None):
    quote = atlas.execution(book, p, now, qty)
    if not all(math.isfinite(quote[key]) and quote[key] > 0 for key in ("buy", "sell", "mid")):
        raise ValueError("Invalid executable quote")
    # Entry risk reasons are measured and retained, not used as vetoes in this lane.
    return quote


def update_account(record, market, books, now, p):
    a, recipe, symbol = record["account"], record["recipe"], record["symbol"]
    a["last_action"] = "WAIT_FOR_SIGNAL"
    pos = a["position"]
    try:
        quote = quote_for(books[symbol], p, now, pos["qty"] if pos else None)
    except (KeyError, ValueError, TypeError, IndexError):
        a["equity_stale"] = True
        a["last_action"] = "MISSING_EXECUTABLE_BOOK"
        return
    a["equity_stale"] = False
    record["observed_risk_reasons"] = quote["reasons"]
    record["quote_at"] = books[symbol]["observed_at"]
    record["liquidation_price"] = quote["sell"]
    if pos:
        atlas.mark(a, quote["sell"], p)
        reason = ("STOP" if quote["sell"] <= pos["stop"] else
                  "TARGET" if quote["sell"] >= pos["target"] else
                  "MAX_HOLD" if now-pos["entry_at"] >= recipe["max_hold_bars"]*p["interval_minutes"]*60 else None)
        if reason:
            atlas.close(a, quote["sell"], now, reason, p)
            atlas.mark(a, 0, p)
        return  # Never reopen in the same check.
    atlas.mark(a, 0, p)
    if a["cash"] < p["trade_eur"]*(1+p["fee_per_side"]):
        a["status"] = "EXHAUSTED"
        a["last_action"] = "INSUFFICIENT_VIRTUAL_CASH"
        return
    if len(a["trades"]) >= SAMPLE_CLOSES or now-a["started_at"] >= OBSERVATION_DAYS*86400:
        a["status"] = "SAMPLE_COMPLETE"
        a["last_action"] = "OBSERVATION_COMPLETE_NOT_VALIDATED"
        return
    rows = market.get(symbol, [])
    step = p["interval_minutes"]*60
    if not rows or not 0 <= now-rows[-1]["t"]-step < step:
        a["last_action"] = "MISSING_FRESH_CANDLE"
        return
    f = rows[-1]
    if a["last_signal_t"] is not None and f["t"] <= a["last_signal_t"]:
        a["last_action"] = "WAIT_FOR_NEW_CANDLE"
        return
    if not atlas.signal(recipe, f):
        a["last_signal_t"] = f["t"]
        return
    if atlas.enter(a, recipe, symbol, f, quote["buy"], now, p, LANE):
        a["last_signal_t"] = f["t"]
        atlas.mark(a, quote["sell"], p)


def cycle(state, recipes, market, books, now, p, errors=None):
    atlas.validate_policy(p)
    if state.get("version") != VERSION or state.get("contract") != contract(p):
        raise ValueError("Exploration contract changed: preserve state and migrate explicitly")
    slot = int(now//300)
    if state["last_slot"] is not None and slot <= state["last_slot"]:
        return False
    for record in state["accounts"].values():
        if record["account"]["status"] == "EXPLORATORY" or record["account"]["position"]:
            update_account(record, market, books, now, p)
    occupied = sum(row["account"]["status"] == "EXPLORATORY" or bool(row["account"]["position"])
                   for row in state["accounts"].values())
    symbols = list(sorted(p["symbols"]))
    symbols = symbols[slot % len(symbols):]+symbols[:slot % len(symbols)]
    for recipe in recipes[:512]:
        if occupied >= SLOTS:
            break
        if not atlas.valid_screening_recipe(recipe) or recipe.get("family") != "discovered":
            continue
        for symbol in symbols:
            if occupied >= SLOTS:
                break
            cid = atlas.digest({"recipe": atlas.canonical(recipe), "symbol": symbol})[:24]
            if cid in state["accounts"]:
                continue
            rows = market.get(symbol, [])
            step = p["interval_minutes"]*60
            if not rows or not 0 <= now-rows[-1]["t"]-step < step or not atlas.signal(recipe, rows[-1]):
                continue
            a = atlas.account(p, now)
            a["status"] = "EXPLORATORY"
            record = {"id": cid, "recipe": copy.deepcopy(recipe), "symbol": symbol, "account": a,
                      "admission": "NO_HISTORICAL_OR_REGIME_GATE", "validated": False}
            update_account(record, market, books, now, p)
            if a["position"]:
                state["accounts"][cid] = record
                occupied += 1
    state["last_slot"] = slot
    state["cycles"] += 1
    state["checked_at"] = now
    state["errors"] = dict(errors or {})
    return True


def report(state, p):
    accounts = []
    for record in state["accounts"].values():
        a = record["account"]
        accounts.append({key: record.get(key) for key in
                         ("id", "symbol", "recipe", "admission", "validated", "observed_risk_reasons", "quote_at", "liquidation_price")} |
                        {"status": a["status"], "started_at": atlas.iso(a["started_at"]), "equity": a["equity"],
                         "equity_stale": a.get("equity_stale", False), "cash": a["cash"], "position": a["position"],
                         "trades": a["trades"], "last_action": a["last_action"], "metrics": atlas.metrics(a, p)})
    return {"schema": 1, "version": VERSION, "paper_only": True, "lane": LANE,
            "generated_at": atlas.iso(state["checked_at"]), "stale_after_minutes": 12, "check_interval_minutes": 5,
            "signal_interval_minutes": p["interval_minutes"], "slots": SLOTS,
            "risk_admission_required": False, "historical_pass_required": False, "validated": False,
            "initial_capital_per_account": p["initial_capital_eur"], "trade_eur": p["trade_eur"],
            "fee_per_side": p["fee_per_side"], "book_latency_buffer": p["book_latency_buffer"],
            "sample_closes": SAMPLE_CLOSES, "observation_days": OBSERVATION_DAYS,
            "symbols": list(p["symbols"]), "cycles": state["cycles"], "errors": state["errors"],
            "summary": {"accounts": len(accounts), "active": sum(a["status"] == "EXPLORATORY" for a in accounts),
                        "open": sum(a["position"] is not None for a in accounts),
                        "closed": sum(len(a["trades"]) for a in accounts),
                        "net_pnl_eur": sum(a["metrics"]["net_pnl_eur"] for a in accounts),
                        "stale_accounts": sum(a["equity_stale"] for a in accounts)},
            "accounts": accounts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("discovery", type=Path)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if len({args.discovery.resolve(), args.state.resolve(), args.output.resolve()}) != 3:
        raise SystemExit("Exploration paths must be separate")
    p = json.loads(Path(__file__).with_name("policy.json").read_text(encoding="utf-8"))
    atlas.validate_policy(p)
    now = int(time.time())
    state = json.loads(args.state.read_text(encoding="utf-8")) if args.state.exists() else initial_state(p, now)
    if state.get("contract") != contract(p):
        raise SystemExit("Exploration state contract mismatch; preserved without reset")
    if state["last_slot"] is not None and int(now//300) <= state["last_slot"]:
        atlas.atomic_json(args.output, report(state, p))
        return
    try:
        discovery = json.loads(args.discovery.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        discovery = {}
    recipes = discovery.get("exploration_recipes", []) if discovery.get("policy_hash") == atlas.digest(p) else []
    market, books, errors = collect(state, p, now)
    observed = int(time.time())
    cycle(state, recipes, market, books, observed, p, errors)
    atlas.atomic_json(args.state, state)
    atlas.atomic_json(args.output, report(state, p))


if __name__ == "__main__":
    main()
