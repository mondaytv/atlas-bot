"""Bounded strategy discovery and isolated forward PAPER experiment. Standard library only.

No import of the original engine; no access to its state, logs or checkpoints.
Only fixed public Kraken GET endpoints are implemented. Recipes are data, never code.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import random
import statistics
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import discovery_rules

SCHEMA = 1
PERIODS = (3, 5, 6, 10, 12, 20, 40, 50)
SCREENING_SHADOW_SLOTS = 1


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=".research-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate_policy(p):
    if p.get("paper_only") is not True or p.get("original_accounts_writable") is not False:
        raise ValueError("Research must remain isolated PAPER ONLY")
    if p.get("auto_transfer_to_original_models") is not False:
        raise ValueError("Automatic transfer to the frozen experiment is forbidden")
    if p["fee_per_side"] != .008 or p["historical_slippage_per_side"] != .0005 or p["book_latency_buffer"] != .0002:
        raise ValueError("Version 1 cost contract does not match frozen ATLAS costs")
    if not 1 <= p["candidate_budget"] <= 256 or not 1 <= p["shadow_slots"] <= 3:
        raise ValueError("Research resource budget exceeded")
    if not 0 < p["trade_eur"] <= p["initial_capital_eur"] or p["interval_minutes"] != 240:
        raise ValueError("Invalid unleveraged research account")


def public_get(endpoint, params):
    if endpoint not in {"OHLC", "Depth", "Ticker"}:
        raise ValueError("Only allowlisted public market data endpoints are permitted")
    request = Request("https://api.kraken.com/0/public/" + endpoint + "?" + urlencode(params),
                      headers={"User-Agent": "ATLAS-Isolated-Paper-Research/1"}, method="GET")
    for attempt in range(3):
        try:
            with urlopen(request, timeout=12) as response:
                data = json.load(response)
            if data.get("error"):
                raise ValueError("Kraken returned a market-data error")
            return data["result"]
        except (OSError, ValueError, KeyError):
            if attempt == 2:
                raise RuntimeError("Public market data unavailable: " + endpoint) from None
            time.sleep(attempt + 1)


def normalize_candles(rows, now, interval):
    out = {}
    for row in rows:
        t = int(row[0])
        values = [float(v) for v in row[1:5]]
        volume = float(row[6])
        if t % interval or not all(math.isfinite(v) and v > 0 for v in values):
            raise ValueError("Invalid OHLC data")
        o, h, low, close = values
        if low > min(o, close) or h < max(o, close) or h < low or not math.isfinite(volume) or volume < 0:
            raise ValueError("Invalid candle range/volume")
        if t + interval <= now:  # Never consume Kraken's unfinished final candle.
            candle = {"t": t, "o": o, "h": h, "l": low, "c": close, "v": volume}
            if t in out and out[t] != candle:
                raise ValueError("Conflicting duplicate candles")
            out[t] = candle
    return [out[t] for t in sorted(out)]


def collect(p, now):
    candles, books, errors = {}, {}, {}
    for symbol, pair in p["symbols"].items():
        try:
            result = public_get("OHLC", {"pair": pair, "interval": p["interval_minutes"]})
            rows = next(value for key, value in result.items() if key != "last")
            candles[symbol] = normalize_candles(rows, now, p["interval_minutes"] * 60)
            if not candles[symbol]:
                raise ValueError("No completed candles")
        except (RuntimeError, ValueError, StopIteration, TypeError, IndexError, KeyError):
            errors[symbol] = "OHLC_UNAVAILABLE"
            continue
        try:
            book = next(iter(public_get("Depth", {"pair": pair, "count": 100}).values()))
            books[symbol] = {"bids": book["bids"], "asks": book["asks"], "observed_at": int(time.time()),
                             "volume_eur_24h": None}
        except (RuntimeError, ValueError, KeyError, TypeError, StopIteration, IndexError):
            errors[symbol] = "BOOK_UNAVAILABLE"
            continue
        try:
            ticker = next(iter(public_get("Ticker", {"pair": pair}).values()))
            books[symbol]["volume_eur_24h"] = float(ticker["v"][1]) * float(ticker["p"][1])
        except (RuntimeError, ValueError, KeyError, TypeError, StopIteration, IndexError):
            errors[symbol] = "TICKER_UNAVAILABLE"
    return candles, books, errors


def features(candles):
    result = []
    for i, candle in enumerate(candles):
        f = dict(candle)
        if i >= 50:
            for period in PERIODS:
                sample = candles[i - period + 1:i + 1]
                f["sma" + str(period)] = statistics.fmean(x["c"] for x in sample)
                f["mom" + str(period)] = candle["c"] / candles[i - period]["c"] - 1
                f["high" + str(period)] = max(x["h"] for x in candles[i - period:i])
            changes = [candles[j]["c"] - candles[j - 1]["c"] for j in range(i - 13, i + 1)]
            gain = sum(max(x, 0) for x in changes)
            loss = sum(max(-x, 0) for x in changes)
            f["rsi"] = 100 * gain / (gain + loss) if gain + loss else 50
            f["atr"] = statistics.fmean(max(candles[j]["h"] - candles[j]["l"],
                                          abs(candles[j]["h"] - candles[j - 1]["c"]),
                                          abs(candles[j]["l"] - candles[j - 1]["c"])) for j in range(i - 13, i + 1))
            f["volume_ma"] = statistics.fmean(x["v"] for x in candles[i - 20:i])
            f["previous_close"] = candles[i - 1]["c"]
        result.append(f)
    return result


def contiguous_tail(rows, step):
    start = len(rows) - 1
    while start > 0 and rows[start]["t"] - rows[start - 1]["t"] == step:
        start -= 1
    return rows[max(start, 0):]


def canonical(recipe):
    if recipe["family"] == "discovered":
        normalized = {key: recipe[key] for key in ("family", "logic", "conditions", "stop_atr", "target_atr", "max_hold_bars")}
        normalized["conditions"] = sorted(normalized["conditions"], key=lambda condition: json.dumps(condition, sort_keys=True))
        return normalized
    keys = {"family", "stop_atr", "target_atr", "max_hold_bars", "volume_filter", "trend_filter"}
    family = recipe["family"]
    if family == "breakout":
        keys |= {"lookback"}
    elif family == "trend":
        keys |= {"fast", "slow", "momentum"}
    elif family == "pullback":
        keys |= {"fast", "slow", "rsi"}
    elif family == "reversion":
        keys |= {"rsi"}
    else:
        raise ValueError("Unknown recipe primitive")
    return {key: recipe[key] for key in sorted(keys)}


def generate(p, epoch, parents=(), excluded=()):
    rng = random.Random(digest([p, epoch]))
    space, recipes = p["recipe_space"], {}
    for _ in range(p["candidate_budget"] * 50):
        child = {key: rng.choice(values) for key, values in space.items() if key != "families"}
        child["family"] = rng.choice(space["families"])
        # Mutate successful historical parents; never change an existing recipe/account.
        if parents and rng.random() < .5:
            parent = rng.choice(parents)
            child.update(parent)
            key = rng.choice(list(parent))
            child[key] = rng.choice(space["families"] if key == "family" else space[key])
        if child["fast"] >= child["slow"]:
            continue
        child = canonical(child)
        recipe_id = digest(child)[:20]
        if recipe_id in excluded:
            continue
        recipes[recipe_id] = child
        if len(recipes) == p["candidate_budget"]:
            break
    return recipes


def signal(recipe, f):
    if recipe.get("family") == "discovered":
        return discovery_rules.signal(recipe, f)
    if "atr" not in f or f["atr"] <= 0:
        return False
    if recipe["volume_filter"] and f["v"] <= f["volume_ma"] * recipe.get("volume_ratio", 1):
        return False
    if recipe["trend_filter"] and f["c"] <= f["sma50"]:
        return False
    family = recipe["family"]
    if family == "breakout":
        return f["c"] > f["high" + str(recipe["lookback"])]
    if family == "trend":
        return f["c"] > f["sma" + str(recipe["fast"])] > f["sma" + str(recipe["slow"])] and f["mom" + str(recipe["momentum"])] > 0
    if family == "pullback":
        return (f["sma" + str(recipe["fast"])] > f["sma" + str(recipe["slow"])] and
                f["c"] <= f["sma" + str(recipe["fast"])] and f["rsi"] <= recipe["rsi"] and f["c"] > f["previous_close"])
    return f["rsi"] <= recipe["rsi"] and f["c"] > f["previous_close"]


def account(p, now):
    return {"started_at": now, "cash": p["initial_capital_eur"], "position": None, "trades": [],
            "peak": p["initial_capital_eur"], "equity": p["initial_capital_eur"], "max_drawdown_pct": 0.0,
            "last_signal_t": None, "status": "PAPER_RESEARCH", "last_action": "WAIT_FOR_NEW_CANDLE"}


def enter(a, recipe, symbol, f, price, now, p, lane):
    notional = p["trade_eur"]
    fee = notional * p["fee_per_side"]
    if a["position"] or a["cash"] < notional + fee:
        return False
    a["cash"] -= notional + fee
    a["position"] = {"symbol": symbol, "qty": notional / price, "entry_price": price,
                     "entry_notional": notional, "entry_fee": fee, "cost_total": notional + fee,
                     "entry_at": now, "signal_t": f["t"], "stop": price - recipe["stop_atr"] * f["atr"],
                     "target": price + recipe["target_atr"] * f["atr"], "lane": lane,
                     "entry_context": {key: f[key] for key in ("rsi", "atr", "c", "sma20", "sma50")}}
    a["last_action"] = "PAPER_BUY_" + symbol
    return True


def close(a, price, now, reason, p):
    position = a["position"]
    gross = position["qty"] * price
    fee = gross * p["fee_per_side"]
    a["cash"] += gross - fee
    trade = {"symbol": position["symbol"], "entry_at": position["entry_at"], "exit_at": now,
             "entry_price": position["entry_price"], "exit_price": price,
             "pnl": gross - fee - position["cost_total"], "fees": position["entry_fee"] + fee,
             "reason": reason, "lane": position["lane"], "entry_context": position["entry_context"]}
    a["trades"].append(trade)
    a["position"] = None
    a["last_action"] = "PAPER_SELL_" + reason
    return trade


def mark(a, exit_price, p):
    a["equity"] = a["cash"] + (a["position"]["qty"] * exit_price * (1 - p["fee_per_side"]) if a["position"] else 0)
    a["peak"] = max(a["peak"], a["equity"])
    a["max_drawdown_pct"] = max(a["max_drawdown_pct"], 100 * (1 - a["equity"] / a["peak"]))


def metrics(a, p, buy_hold=None):
    trades = a["trades"]
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [-t["pnl"] for t in trades if t["pnl"] < 0]
    gains = sum(wins)
    by_asset = {}
    for t in trades:
        by_asset[t["symbol"]] = by_asset.get(t["symbol"], 0) + max(t["pnl"], 0)
    return {"closed_trades": len(trades), "wins": len(wins), "net_pnl_eur": a["equity"] - p["initial_capital_eur"],
            "realized_pnl_eur": sum(t["pnl"] for t in trades), "fees_eur": sum(t["fees"] for t in trades),
            "profit_factor": gains / sum(losses) if sum(losses) else (None if gains else 0),
            "profit_factor_no_losses": bool(gains and not losses), "max_drawdown_pct": a["max_drawdown_pct"],
            "single_trade_profit_share": max(wins, default=0) / gains if gains else None,
            "single_asset_profit_share": max(by_asset.values(), default=0) / gains if gains else None,
            "buy_hold_pnl_eur": buy_hold, "buy_hold_excess_eur": a["equity"] - p["initial_capital_eur"] - buy_hold if buy_hold is not None else None,
            "trade_fingerprint": digest([(t["symbol"], t["entry_at"], t["exit_at"], round(t["pnl"], 8)) for t in trades])}


def gates(m, p):
    g = p["gate"]
    enough = m["closed_trades"] >= g["minimum_closed_trades"]
    pf_pass = m["profit_factor_no_losses"] or (m["profit_factor"] is not None and m["profit_factor"] >= g["minimum_profit_factor"])
    tests = {"minimum_closed_trades": enough, "positive_net_pnl": m["net_pnl_eur"] > g["minimum_net_pnl_eur"],
             "profit_factor": pf_pass, "drawdown": m["max_drawdown_pct"] <= g["maximum_drawdown_pct"],
             "single_trade": m["single_trade_profit_share"] is not None and m["single_trade_profit_share"] <= g["maximum_single_trade_profit_share"],
             "single_asset": m["single_asset_profit_share"] is not None and m["single_asset_profit_share"] <= g["maximum_single_asset_profit_share"],
             "beats_buy_hold": m["buy_hold_excess_eur"] is not None and m["buy_hold_excess_eur"] >= g["minimum_buy_hold_excess_eur"]}
    return {"passed": all(tests.values()), "checks": tests,
            "status": "INSUFFICIENT_SAMPLE" if not enough else ("PASS" if all(tests.values()) else "FAIL")}


def rank(m):
    # Fixed ranking, not optimized against the holdout. Zero-trade recipes rank last.
    return (m["closed_trades"] > 0, m["net_pnl_eur"] - m["max_drawdown_pct"], m["closed_trades"])


def backtest(recipe, market, timeline, lo, hi, p, cost_multiple=1):
    """One cash account, one position across all assets; next-open fills only.

    Historical bid/ask/depth are unknown. Explicit slippage assumption, never claimed
    as observed execution. Same-bar ambiguity uses stop before target. No future features.
    """
    indexes = {s: {f["t"]: i for i, f in enumerate(rows)} for s, rows in market.items()}
    a = account(p, timeline[lo])
    step = p["interval_minutes"] * 60
    slip = p["historical_slippage_per_side"] * cost_multiple
    for k in range(lo, hi):
        t = timeline[k]
        exited = False
        if a["position"]:
            pos = a["position"]
            symbol = pos["symbol"]
            i = indexes[symbol][t]
            f = market[symbol][i]
            reason, price = None, None
            if f["l"] <= pos["stop"]:
                reason, price = "STOP", min(f["o"], pos["stop"])
            elif f["h"] >= pos["target"]:
                reason, price = "TARGET", pos["target"]
            elif t - pos["entry_at"] >= recipe["max_hold_bars"] * step:
                reason, price = "MAX_HOLD", f["o"]
            if reason:
                close(a, price * (1 - slip), t, reason, p)
                exited = True
        if not a["position"] and not exited:
            for symbol in sorted(market):
                i = indexes[symbol][t]
                if i < p["warmup_bars"]:
                    continue
                f, previous = market[symbol][i], market[symbol][i - 1]
                if previous["t"] + step == t and signal(recipe, previous):
                    # Entry at next open; stop checks start with this new bar only.
                    enter(a, recipe, symbol, previous, f["o"] * (1 + slip), t, p, "HISTORICAL_ASSUMPTIONS")
                    if a["position"]:
                        pos = a["position"]
                        if f["l"] <= pos["stop"]:
                            close(a, min(f["o"], pos["stop"]) * (1 - slip), t, "STOP", p)
                        elif f["h"] >= pos["target"]:
                            close(a, pos["target"] * (1 - slip), t, "TARGET", p)
                    break
        price = market[a["position"]["symbol"]][indexes[a["position"]["symbol"]][t]]["c"] * (1 - slip) if a["position"] else 0
        mark(a, price, p)
    if a["position"]:
        t = timeline[hi - 1]
        f = market[a["position"]["symbol"]][indexes[a["position"]["symbol"]][t]]
        close(a, f["c"] * (1 - slip), t + step, "FOLD_END", p)
        mark(a, 0, p)
    bh = []
    for symbol, rows in market.items():
        first, last = rows[indexes[symbol][timeline[lo]]], rows[indexes[symbol][timeline[hi - 1]]]
        qty = p["trade_eur"] / (first["o"] * (1 + slip))
        bh.append(qty * last["c"] * (1 - slip) * (1 - p["fee_per_side"]) - p["trade_eur"] * (1 + p["fee_per_side"]))
    # Equal-weight benchmark with total notional identical to one research position.
    return metrics(a, p, statistics.fmean(bh))


def walk_book(levels, amount, quote):
    remaining, units, value = amount, 0.0, 0.0
    for level in levels:
        price, quantity = float(level[0]), float(level[1])
        if not all(math.isfinite(x) for x in (price, quantity)) or price <= 0 or quantity < 0:
            raise ValueError("Invalid book level")
        take = min(remaining / price, quantity) if quote else min(remaining, quantity)
        units += take
        value += take * price
        remaining -= take * price if quote else take
        if remaining <= 1e-10:
            break
    if remaining > 1e-8 or units <= 0:
        raise ValueError("Insufficient book liquidity")
    return value / units


def execution(book, p, now, qty=None):
    if abs(now - book["observed_at"]) > 90:
        raise ValueError("Stale book")
    bid, ask = float(book["bids"][0][0]), float(book["asks"][0][0])
    if not 0 < bid < ask:
        raise ValueError("Invalid spread")
    mid = (ask + bid) / 2
    buy = walk_book(book["asks"], p["trade_eur"], True) * (1 + p["book_latency_buffer"])
    sell = walk_book(book["bids"], qty if qty is not None else p["trade_eur"] / mid, False) * (1 - p["book_latency_buffer"])
    depth = min(sum(float(x[0]) * float(x[1]) for x in book[side]) for side in ("bids", "asks"))
    reasons = []
    if (ask - bid) / mid * 100 > p["max_spread_pct"]:
        reasons.append("SPREAD")
    if depth < p["trade_eur"] * p["min_depth_multiple"]:
        reasons.append("DEPTH")
    if max((buy / mid - 1) * 100, (1 - sell / mid) * 100) > p["max_impact_pct"]:
        reasons.append("IMPACT")
    volume = book.get("volume_eur_24h")
    if volume is None or not math.isfinite(volume) or volume < p["min_volume_eur_24h"]:
        reasons.append("VOLUME")
    return {"buy": buy, "sell": sell, "mid": mid, "entry_ok": not reasons, "reasons": reasons}


def forward_step(a, recipe, market, books, now, p, allow_initial_signal=False):
    step = p["interval_minutes"] * 60
    a["last_action"] = "WAIT"
    pos = a["position"]
    if pos:
        try:
            quote = execution(books[pos["symbol"]], p, now, pos["qty"])
        except (KeyError, ValueError, IndexError, TypeError):
            a["last_action"] = "EXIT_BLOCKED_MISSING_FRESH_BOOK"
            a["equity_stale"] = True
            return
        mark(a, quote["sell"], p)
        reason = ("STOP" if quote["sell"] <= pos["stop"] else
                  "TARGET" if quote["sell"] >= pos["target"] else
                  "MAX_HOLD" if now - pos["entry_at"] >= recipe["max_hold_bars"] * step else None)
        if a["status"] in {"RETIRED", "RESEARCH_STOPPED"}:
            reason = "RESEARCH_EXIT"
        if a["max_drawdown_pct"] >= p["research_only_kill"]["drawdown_pct"]:
            reason = "RESEARCH_DRAWDOWN_STOP"
        if reason:
            close(a, quote["sell"], now, reason, p)
            mark(a, 0, p)
        # Never close and immediately reopen within a single check.
        a["equity_stale"] = False
        return
    if a["status"] not in {"PAPER_RESEARCH", "RESEARCH_QUALIFIED"}:
        return
    latest = max((rows[-1]["t"] for rows in market.values() if rows), default=0)
    if a["last_signal_t"] is not None and latest <= a["last_signal_t"]:
        a["last_action"] = "WAIT_FOR_NEW_CANDLE"
        return
    a["last_signal_t"] = latest
    if latest + step <= a["started_at"] and not allow_initial_signal:
        a["last_action"] = "WAIT_FOR_FUTURE_CANDLE"
        return
    for symbol in sorted(market):
        f = market[symbol][-1]
        if f["t"] != latest or not 0 <= now - (f["t"] + step) < step:
            continue
        if not signal(recipe, f):
            continue
        try:
            quote = execution(books[symbol], p, now)
        except (KeyError, ValueError, IndexError, TypeError):
            a["last_action"] = "ENTRY_BLOCKED_MISSING_FRESH_BOOK"
            continue
        if not quote["entry_ok"]:
            a["last_action"] = "ENTRY_BLOCKED_" + "_".join(quote["reasons"])
            continue
        enter(a, recipe, symbol, f, quote["buy"], now, p, "FUTURE_SHADOW_PAPER")
        mark(a, quote["sell"], p)
        a["equity_stale"] = False
        break


def forward_status(a, p, now):
    if a["status"] in {"RETIRED", "RESEARCH_STOPPED"}:
        return
    k = p["research_only_kill"]
    losses = 0
    for trade in reversed(a["trades"]):
        if trade["pnl"] >= 0:
            break
        losses += 1
    days = (now - a["started_at"]) / 86400
    if a["max_drawdown_pct"] >= k["drawdown_pct"] or (len(a["trades"]) >= k["minimum_trades"] and losses >= k["loss_streak"]):
        a["status"], a["stop_reason"] = "RESEARCH_STOPPED", "DRAWDOWN_OR_LOSS_STREAK"
    elif days >= k["max_observation_days"]:
        a["status"], a["stop_reason"] = "RETIRED", "OBSERVATION_WINDOW_COMPLETE"
    elif days >= p["forward_gate"]["minimum_days"] and len(a["trades"]) >= p["forward_gate"]["minimum_closed_trades"]:
        m = metrics(a, p, a.get("buy_hold_pnl_eur"))
        # No qualification without a valid same-period forward benchmark.
        if a.get("buy_hold_pnl_eur") is not None and not a.get("equity_stale") and gates(m, p)["passed"]:
            a["status"] = "RESEARCH_QUALIFIED"
        elif a["status"] == "RESEARCH_QUALIFIED":
            a["status"] = "PAPER_RESEARCH"


def initial_state(p, now):
    return {"schema": SCHEMA, "policy_hash": digest(p), "created_at": now, "last_bucket": None,
            "cache": {}, "epochs": [], "candidates": {}, "shadow": {}, "cycles": 0, "errors": {},
            "failure_memory": {}, "candle_revisions": {}}


def discover(state, market, timeline, now, p):
    hi = len(timeline)
    ntest = p["test_bars"]
    train_end, validation_end = hi - 2 * ntest, hi - ntest
    prior = state["epochs"][-1] if state["epochs"] else None
    if prior and timeline[validation_end] <= prior["holdout_end"]:
        return False
    if prior and sum(t > prior["holdout_end"] for t in timeline) < p["minimum_new_holdout_bars"]:
        return False
    active = sum(a["status"] not in {"RETIRED", "RESEARCH_STOPPED"} or a["position"] for a in state["shadow"].values())
    if active >= p["shadow_slots"]:
        return False
    epoch = {"id": len(state["epochs"]) + 1, "created_at": now, "policy_hash": digest(p),
             "dataset_hash": digest({s: [{k: f[k] for k in ("t", "o", "h", "l", "c", "v")} for f in rows] for s, rows in market.items()}),
             "train": [timeline[p["warmup_bars"]], timeline[train_end - 1]],
             "validation": [timeline[train_end], timeline[validation_end - 1]],
             "holdout": [timeline[validation_end], timeline[-1]], "holdout_end": timeline[-1],
             "trials": [], "nominees_before_holdout": [], "known_failed_recipes": sorted(state["failure_memory"])}
    parents = []
    if prior:
        for cid in prior["nominees_before_holdout"]:
            # Parent fitness uses already-observed results only; descendants have new IDs.
            old = state["candidates"][cid]
            shadow = state["shadow"].get(cid)
            if old["validation"]["net_pnl_eur"] > 0 and (not shadow or shadow["status"] != "RESEARCH_STOPPED"):
                parents.append(old["recipe"])
    tested = {row["recipe_id"] for row in state["candidates"].values()}
    population = generate(p, epoch["id"], parents, excluded=tested | state["failure_memory"].keys())
    training, behaviors = [], set()
    for cid, recipe in population.items():
        key = str(epoch["id"]) + ":" + cid
        m = backtest(recipe, market, timeline, p["warmup_bars"], train_end, p)
        duplicate = m["trade_fingerprint"] in behaviors
        behaviors.add(m["trade_fingerprint"])
        row = {"id": key, "recipe_id": cid, "epoch": epoch["id"], "recipe": recipe, "train": m,
               "status": "DUPLICATE_TRAIN_BEHAVIOR" if duplicate else "TRAIN_REJECTED"}
        state["candidates"][key] = row
        epoch["trials"].append(key)
        if not duplicate and m["closed_trades"]:
            training.append(row)
    training.sort(key=lambda row: (rank(row["train"]), row["id"]), reverse=True)
    validated = []
    for row in training[:p["validation_budget"]]:
        row["validation"] = backtest(row["recipe"], market, timeline, train_end, validation_end, p)
        row["validation_gate"] = gates(row["validation"], p)
        row["status"] = "VALIDATION_REJECTED"
        validated.append(row)
    validated.sort(key=lambda row: (row["validation_gate"]["passed"], rank(row["validation"]), row["id"]), reverse=True)
    # Freeze nominees BEFORE reading holdout. Never rank/reselect using holdout P&L.
    nominees = validated[:p["shadow_slots"] - active]
    epoch["nominees_before_holdout"] = [row["id"] for row in nominees]
    epoch["nominee_manifest_hash"] = digest(epoch["nominees_before_holdout"])
    for row in nominees:
        row["holdout"] = backtest(row["recipe"], market, timeline, validation_end, hi, p)
        row["holdout_gate"] = gates(row["holdout"], p)
        stress = backtest(row["recipe"], market, timeline, validation_end, hi, p, cost_multiple=2)
        row["slippage_stress"] = stress
        row["historical_eligible"] = row["validation_gate"]["passed"] and row["holdout_gate"]["passed"] and stress["net_pnl_eur"] > 0
        row["status"] = "FUTURE_PAPER_RESEARCH" if row["historical_eligible"] else "EXPLORATORY_PAPER_NOT_VALIDATED"
        state["shadow"][row["id"]] = account(p, now)
        state["shadow"][row["id"]]["benchmark_start"] = {}
    state["epochs"].append(epoch)
    return True


def update_benchmark(a, books, now, p):
    start = a.setdefault("benchmark_start", {})
    try:
        # Start only at nomination, never reconstruct a missed start from later prices.
        if not start and now - a["started_at"] <= 90:
            start_quotes = {s: execution(books[s], p, now)["buy"] for s in p["symbols"]}
            start.update({s: {"buy": value, "at": now} for s, value in start_quotes.items()})
        if set(start) != set(p["symbols"]):
            raise ValueError("Missing contemporaneous benchmark start")
        returns = []
        for symbol in start:
            q = execution(books[symbol], p, now)
            returns.append(p["trade_eur"] / start[symbol]["buy"] * q["sell"] * (1 - p["fee_per_side"]) - p["trade_eur"] * (1 + p["fee_per_side"]))
        a["buy_hold_pnl_eur"] = statistics.fmean(returns)
    except (ValueError, KeyError, TypeError, IndexError):
        a["buy_hold_pnl_eur"] = None


def screening_recipe_key(recipe):
    normalized = canonical(recipe)
    if normalized.get("volume_filter"):
        normalized["volume_ratio"] = float(recipe.get("volume_ratio", 1))
    normalized["stop_atr"] = float(normalized["stop_atr"])
    normalized["target_atr"] = float(normalized["target_atr"])
    return digest(normalized)


def valid_screening_recipe(recipe):
    if not isinstance(recipe, dict):
        return False
    try:
        if recipe.get("family") == "discovered":
            if set(recipe) != {"family", "logic", "conditions", "stop_atr", "target_atr", "max_hold_bars"} or not discovery_rules.valid_entry(recipe):
                return False
            return (type(recipe["stop_atr"]) in (int, float) and 1 <= recipe["stop_atr"] <= 4.75 and
                    type(recipe["target_atr"]) in (int, float) and 2 <= recipe["target_atr"] <= 9.5 and
                    type(recipe["max_hold_bars"]) is int and 6 <= recipe["max_hold_bars"] <= 72)
        if set(recipe) != set(canonical(recipe)) | {"volume_ratio"}:
            return False
        if type(recipe["trend_filter"]) is not bool or type(recipe["volume_filter"]) is not bool:
            return False
        ratio = recipe["volume_ratio"]
        if type(ratio) not in (int, float) or ratio not in (0, 1, 1.25, 1.5) or recipe["volume_filter"] != (ratio > 0):
            return False
        stop, target = recipe["stop_atr"], recipe["target_atr"]
        hold = recipe["max_hold_bars"]
        if (type(stop) not in (int, float) or not 1 <= stop <= 4.75 or
                type(target) not in (int, float) or not 2 <= target <= 9.5 or
                type(hold) is not int or not 6 <= hold <= 72):
            return False
        for key in ("fast", "slow", "lookback", "momentum"):
            if key in recipe and (type(recipe[key]) is not int or recipe[key] not in PERIODS):
                return False
        if "fast" in recipe and recipe["fast"] >= recipe["slow"]:
            return False
        return "rsi" not in recipe or (type(recipe["rsi"]) is int and 20 <= recipe["rsi"] <= 50)
    except (KeyError, TypeError, ValueError):
        return False


def eligible_screening_rows(state, result, now, p):
    """Only admit candidates from the authoritative epoch and its frozen recipe."""
    if not isinstance(result, dict) or not state["epochs"]:
        return None
    epoch = state["epochs"][-1]
    if (result.get("version") != "atlas-screen-v1" or result.get("mode") != "PAPER_HISTORICAL_SCREEN_ONLY" or
            result.get("epoch") != epoch["id"] or result.get("epoch_dataset_hash") != epoch["dataset_hash"] or
            result.get("policy_hash") != state["policy_hash"]):
        return None
    try:
        screen_start, screen_end, recheck_start, recheck_end, screened_at = [
            datetime.fromisoformat(result[key]).timestamp()
            for key in ("screen_from", "screen_to", "recheck_from", "recheck_to", "generated_at")
        ]
        if not epoch["train"][0] <= screen_start < screen_end < recheck_start < recheck_end <= epoch["train"][1]:
            return None
        if not recheck_end + p["interval_minutes"] * 60 <= screened_at <= now:
            return None
    except (KeyError, ValueError, TypeError, OverflowError):
        return None
    rows = result.get("candidates")
    if not isinstance(rows, list) or len(rows) > 24:
        return None
    eligible = []
    for row in rows:
        try:
            recipe = row["recipe"]
            if not valid_screening_recipe(recipe) or row["id"] != digest(recipe)[:20]:
                continue
            initial = gates(row["screen"], p)["checks"]
            if not all(initial[key] for key in ("minimum_closed_trades", "positive_net_pnl", "profit_factor", "drawdown")):
                continue
            if row["recheck_gates"]["passed"] is not True or not gates(row["historical_recheck"], p)["passed"]:
                continue
            # Keep screening's shortlist order. Recheck is a gate, not a new ranking.
            eligible.append(row)
        except (KeyError, TypeError, ValueError):
            continue
    return eligible


def advance_screening_paper(state, screening, market, books, now, p):
    accounts = state.setdefault("screening_shadow", {})
    for record in accounts.values():
        a = record["account"]
        if a["status"] in {"RETIRED", "RESEARCH_STOPPED"} and not a["position"]:
            continue
        forward_status(a, p, now)
        forward_step(a, record["recipe"], market, books, now, p)
        update_benchmark(a, books, now, p)
        forward_status(a, p, now)
    occupied = sum(record["account"]["status"] not in {"RETIRED", "RESEARCH_STOPPED"} or
                   bool(record["account"]["position"]) for record in accounts.values())
    if occupied >= SCREENING_SHADOW_SLOTS:
        return "ACTIVE"
    rows = eligible_screening_rows(state, screening, now, p)
    if rows is None:
        return "WAITING_FOR_SCREENING"
    if not rows:
        return "NO_ELIGIBLE_CANDIDATE"
    tried = {screening_recipe_key(record["recipe"]) for record in accounts.values()}
    tried.update(screening_recipe_key(state["candidates"][cid]["recipe"]) for cid in state["shadow"])
    for row in rows:
        if screening_recipe_key(row["recipe"]) in tried:
            continue
        a = account(p, now)
        update_benchmark(a, books, now, p)
        if not a["benchmark_start"]:
            return "WAITING_FOR_FRESH_BOOK"
        accounts["screen:" + row["id"]] = {
            "account": a, "recipe": row["recipe"], "epoch": screening["epoch"],
            "validation": row["screen"], "holdout": row["historical_recheck"],
        }
        if screening.get("origin") == discovery_rules.VERSION:
            # The historical selection uses old training data only. Observe a current
            # closed-candle signal and fill at today's book, never at an old candle price.
            forward_step(a, row["recipe"], market, books, now, p, allow_initial_signal=True)
        return "ACTIVE"
    return "ALREADY_TESTED"


def verify_discovery_proposals(state, proposals, p, now):
    """Public search output is untrusted. Recompute its evidence in the private engine."""
    if not isinstance(proposals, dict) or proposals.get("version") != discovery_rules.VERSION or not state["epochs"]:
        return None
    epoch = state["epochs"][-1]
    if (proposals.get("epoch_dataset_hash") != epoch["dataset_hash"] or
            proposals.get("policy_hash") != state["policy_hash"] or proposals.get("epoch") != epoch["id"]):
        return None
    candidates = proposals.get("candidates")
    if not isinstance(candidates, list) or len(candidates) > 24:
        return None
    step = p["interval_minutes"] * 60
    first, last = epoch["train"]
    timeline = list(range(first-p["warmup_bars"]*step, last+step, step))
    market = {}
    try:
        for symbol in sorted(p["symbols"]):
            indexed = {row["t"]: row for row in state["cache"][symbol] if timeline[0] <= row["t"] <= timeline[-1]}
            if set(indexed) != set(timeline):
                return None
            market[symbol] = features([indexed[t] for t in timeline])
        actual_hash = digest({asset: [[row[key] for key in ("t", "o", "h", "l", "c", "v")] for row in rows]
                              for asset, rows in market.items()})
        if proposals.get("training_input_hash") != actual_hash:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    start, end = p["warmup_bars"], len(timeline)
    split = start+(end-start)*2//3
    verified = []
    known = {screening_recipe_key(row["recipe"]) for row in state.get("screening_shadow", {}).values()}
    attempts = 0
    for row in candidates:
        if attempts >= 3:
            break
        try:
            recipe = row["recipe"]
            if not isinstance(recipe, dict):
                continue
            if recipe.get("family") != "discovered" or not valid_screening_recipe(recipe) or row["id"] != digest(recipe)[:20]:
                continue
            if screening_recipe_key(recipe) in known:
                continue
            attempts += 1
            initial = backtest(recipe, market, timeline, start, split, p)
            recheck = backtest(recipe, market, timeline, split, end, p)
            checks = gates(recheck, p)
            if checks["passed"]:
                verified.append({"id": row["id"], "recipe": recipe, "screen": initial,
                                 "historical_recheck": recheck, "recheck_gates": checks})
        except (KeyError, TypeError, ValueError):
            continue
    return {"version": "atlas-screen-v1", "origin": discovery_rules.VERSION,
            "mode": "PAPER_HISTORICAL_SCREEN_ONLY", "epoch": epoch["id"],
            "epoch_dataset_hash": epoch["dataset_hash"], "policy_hash": state["policy_hash"],
            "screen_from": iso(timeline[start]), "screen_to": iso(timeline[split-1]),
            "recheck_from": iso(timeline[split]), "recheck_to": iso(timeline[-1]),
            "generated_at": iso(now), "candidates": verified}


def fetch_discovery_proposals():
    request = Request("https://api.github.com/repos/mondaytv/atlas-dashboard/contents/screening-proposals.json?ref=research-monitor&t="+str(int(time.time())),
                      headers={"User-Agent": "ATLAS-PAPER-Private-Verification/1", "Accept": "application/vnd.github.raw+json"})
    try:
        with urlopen(request, timeout=8) as response:
            data = response.read(262145)
        if len(data) > 262144:
            return None
        return json.loads(data)
    except (OSError, ValueError):
        return None


def cycle(state, incoming, books, now, p, errors=None, screening=None):
    validate_policy(p)
    if state["schema"] != SCHEMA or state["policy_hash"] != digest(p):
        raise ValueError("Policy/schema changed: explicit migration/new experiment required; no reset")
    if not p["enabled"]:
        raise ValueError("Research disabled; existing state preserved")
    bucket = int(now // (p["interval_minutes"] * 60))
    if state["last_bucket"] is not None and bucket <= state["last_bucket"]:
        return False
    state["errors"] = dict(errors or {})
    step = p["interval_minutes"] * 60
    for symbol, rows in incoming.items():
        if symbol not in p["symbols"]:
            raise ValueError("Unexpected asset")
        merged = {r["t"]: r for r in state["cache"].get(symbol, [])}
        revised = 0
        for row in rows:
            if row["t"] in merged and merged[row["t"]] != row:
                revised += 1
            merged[row["t"]] = row
        if revised:
            state["errors"][symbol + "_revision"] = f"PROVIDER_REVISED_{revised}_CANDLES_FOR_FUTURE_CYCLES"
            state["candle_revisions"][symbol] = state["candle_revisions"].get(symbol, 0) + revised
        # Keep enough bounded history for fresh holdouts. Registry/trades never truncated.
        state["cache"][symbol] = [merged[t] for t in sorted(merged)][-2160:]
    market = {s: features(contiguous_tail(rows, step)) for s, rows in state["cache"].items() if rows}
    common = set.intersection(*(set(f["t"] for f in rows) for rows in market.values())) if market else set()
    timeline = sorted(common)
    ready = len(market) == len(p["symbols"]) and len(timeline) >= p["minimum_history_bars"]
    if ready:
        ready = all(b - a == step for a, b in zip(timeline, timeline[1:])) and 0 <= now - timeline[-1] - step < step
    if not ready:
        state["errors"]["research"] = "WAITING_FOR_COMPLETE_FRESH_CONTIGUOUS_HISTORY"
    # Forward never replays missed entries or fills at an old candle price.
    for cid, a in state["shadow"].items():
        terminal_at_start = a["status"] in {"RETIRED", "RESEARCH_STOPPED"} and not a["position"]
        forward_status(a, p, now)
        forward_step(a, state["candidates"][cid]["recipe"], market, books, now, p)
        if not terminal_at_start:
            update_benchmark(a, books, now, p)
        forward_status(a, p, now)
        if a["status"] == "RESEARCH_QUALIFIED" and not state["candidates"][cid]["historical_eligible"]:
            a["status"] = "PAPER_RESEARCH"
        recipe_id = state["candidates"][cid]["recipe_id"]
        if a["status"] == "RESEARCH_STOPPED" and not a.get("failure_registered"):
            failure = state["failure_memory"].setdefault(recipe_id, {"stopped_accounts": 0, "accounts": []})
            failure["stopped_accounts"] += 1
            failure["accounts"].append(cid)
            a["failure_registered"] = True
    if ready:
        if discover(state, market, timeline, now, p):
            for a in state["shadow"].values():
                if a["started_at"] == now:
                    update_benchmark(a, books, now, p)
    state["screening_paper_status"] = advance_screening_paper(state, screening, market, books, now, p)
    state["cycles"] += 1
    state["last_bucket"] = bucket
    state["generated_at"] = iso(now)
    state["source_commit"] = os.environ.get("ATLAS_RESEARCH_SOURCE_COMMIT")
    return True


def report(state, p, screening=None, now=None):
    shadows = []
    for cid, a in state["shadow"].items():
        row = state["candidates"][cid]
        shadows.append({"id": cid, "recipe": row["recipe"], "historical_eligible": row["historical_eligible"],
                        "status": a["status"], "selection_label": row["status"], "started_at": iso(a["started_at"]),
                        "last_action": a["last_action"], "position": a["position"], "equity_eur": a["equity"],
                        "equity_stale": a.get("equity_stale", False), "trades": a["trades"],
                        "forward": metrics(a, p, a.get("buy_hold_pnl_eur")),
                        "benchmark_available": a.get("buy_hold_pnl_eur") is not None,
                        "validation": row["validation"], "validation_gate": row["validation_gate"],
                        "holdout": row["holdout"], "holdout_gate": row["holdout_gate"], "stop_reason": a.get("stop_reason")})
    screening_accounts = []
    for cid, row in state.get("screening_shadow", {}).items():
        a = row["account"]
        screening_accounts.append({
            "id": cid, "source": "MASS_SCREENING", "epoch": row["epoch"], "recipe": row["recipe"],
            "historical_eligible": True, "status": a["status"], "started_at": iso(a["started_at"]),
            "last_action": a["last_action"], "position": a["position"], "equity_eur": a["equity"],
            "equity_stale": a.get("equity_stale", False), "trades": a["trades"],
            "forward": metrics(a, p, a.get("buy_hold_pnl_eur")), "stop_reason": a.get("stop_reason"),
            "validation": row["validation"], "validation_gate": gates(row["validation"], p),
            "holdout": row["holdout"], "holdout_gate": gates(row["holdout"], p),
        })
    screening_status = state.get("screening_paper_status", "WAITING_FOR_SCREENING")
    if screening_status == "WAITING_FOR_SCREENING" and now is not None and eligible_screening_rows(state, screening, now, p) == []:
        screening_status = "NO_ELIGIBLE_CANDIDATE"
    trial_counts = {}
    for row in state["candidates"].values():
        status = row["status"]
        trial_counts[status] = trial_counts.get(status, 0) + 1
    return {"schema": SCHEMA, "mode": "ISOLATED_AUTONOMOUS_PAPER_RESEARCH", "paper_only": True,
            "generated_at": state.get("generated_at"), "source_commit": state.get("source_commit"),
            "policy_hash": state["policy_hash"], "policy": p, "cycles": state["cycles"],
            "epochs": state["epochs"], "trials_total": len(state["candidates"]), "trial_counts": trial_counts,
            "historical_eligible": sum(r.get("historical_eligible", False) for r in state["candidates"].values()),
            "research_qualified": sum(a["status"] == "RESEARCH_QUALIFIED" for a in state["shadow"].values()),
            "shadow": shadows, "failure_memory": state["failure_memory"], "errors": state["errors"],
            "screening_paper": {"status": screening_status, "slots": SCREENING_SHADOW_SLOTS, "accounts": screening_accounts},
            "screening_paper_updated_at": state.get("screening_paper_updated_at"),
            "candle_revisions": state["candle_revisions"], "stale_after_minutes": p["interval_minutes"] * 2,
            "warnings": ["Not included in the seven original accounts or their equity.",
                         "Historical spreads/order books unavailable; replay uses explicit slippage assumptions.",
                         "Exploratory candidates may have failed historical gates. Not validated or recommended.",
                         "Multiple testing can select chance winners; future PAPER evidence is mandatory.",
                         "Checks every 4 hours; stops are observed-price simulations, not guaranteed intrabar fills.",
                         "No automatic promotion into original models; no real orders; no guaranteed profit."]}


def markdown(r):
    lines = ["# ATLAS — Laboratorio autonomo PAPER", "", "Ricerca separata dai sette conti originali. Nessun ordine reale.", "",
             f"Snapshot: {r['generated_at']} · codice: `{r['source_commit'] or 'n/d'}`", "",
             f"Tentativi registrati: **{r['trials_total']}** · idonee storiche: **{r['historical_eligible']}** · qualificate nel laboratorio: **{r['research_qualified']}**", "",
             "| Candidata | Famiglia | Stato | Chiusure / PnL holdout | Chiusure / PnL PAPER | Ultima attività |", "|---|---|---|---:|---:|---|"]
    statuses = {"PAPER_RESEARCH": "Osservazione", "RESEARCH_STOPPED": "Fermata", "RETIRED": "Archiviata", "RESEARCH_QUALIFIED": "Qualificata nel laboratorio"}
    for row in r["shadow"]:
        label = "Idonea storica" if row["historical_eligible"] else "Esplorativa non validata"
        lines.append(f"| `{row['id']}` | {row['recipe']['family']} | {label} · {statuses[row['status']]} | {row['holdout']['closed_trades']} / €{row['holdout']['net_pnl_eur']:+.2f} | {row['forward']['closed_trades']} / €{row['forward']['net_pnl_eur']:+.2f} | `{row['last_action']}` |")
    screen = r["screening_paper"]
    lines += ["", "## Conto PAPER dello screening massivo", "",
              f"Stato: `{screen['status']}` · slot dedicati: {screen['slots']}"]
    for row in screen["accounts"]:
        lines.append(f"- `{row['id']}` · {statuses[row['status']]} · {row['forward']['closed_trades']} chiusure PAPER · ultima attività `{row['last_action']}`")
    lines += ["", "Il ciclo è previsto ogni quattro ore. Se lo snapshot ha più di otto ore, consideralo non aggiornato.",
              "", "Il backtest stima lo slippage. Il PAPER successivo usa il book osservato al momento del controllo.",
              "I risultati vanno confrontati con i costi e il benchmark. Provare molte ricette aumenta la probabilità di trovare risultati positivi per caso."]
    if r["errors"]:
        lines += ["", "## Dati mancanti / attesa", "", "```json", json.dumps(r["errors"], indent=2), "```"]
    lines += ["", "Policy, parametri, periodi e manifest dei tentativi: `research.json`. Registro completo: `state.json` nel branch privato `research-state`.", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--policy", default=str(Path(__file__).with_name("policy.json")))
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args()
    root = Path(args.state_dir).resolve()
    # Refuse a location containing original engine/account files.
    if any((root / f).exists() for f in ("atlas_multi_runner.py", "strategy_states", ".atlas_checkpoints")):
        raise SystemExit("Refusing to write into the original ATLAS account directory")
    p = json.loads(Path(args.policy).read_text(encoding="utf-8"))
    validate_policy(p)
    state_path = root / "state.json"
    now = int(time.time())
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else initial_state(p, now)
    try:
        screening = json.loads((root / "screening.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        screening = None
    if not args.report_only:
        candles, books, errors = collect(p, now)
        if not candles:
            raise SystemExit("No market data; existing research checkpoint preserved")
        observed = int(time.time())
        discovery = verify_discovery_proposals(state, fetch_discovery_proposals(), p, observed)
        if discovery and discovery["candidates"]:
            screening = discovery
        updated = cycle(state, candles, books, observed, p, errors, screening)
        occupied = any(record["account"]["status"] not in {"RETIRED", "RESEARCH_STOPPED"} or
                       record["account"]["position"] for record in state.get("screening_shadow", {}).values())
        if discovery and discovery["candidates"] and not updated and not occupied:
            market = {symbol: features(rows) for symbol, rows in candles.items() if rows}
            state["screening_paper_status"] = advance_screening_paper(state, discovery, market, books, observed, p)
            state["screening_paper_updated_at"] = iso(observed)
            updated = True
        if updated:
            atomic_json(state_path, state)
    if state["policy_hash"] != digest(p):
        raise SystemExit("Policy mismatch; no report generated")
    r = report(state, p, screening, time.time())
    atomic_json(root / "research.json", r)
    (root / "README.md").write_text(markdown(r), encoding="utf-8")
    print(json.dumps({key: r[key] for key in ("mode", "cycles", "trials_total", "historical_eligible", "research_qualified", "errors")}))


if __name__ == "__main__":
    main()
