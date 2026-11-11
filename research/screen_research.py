"""Mass historical screening. Reads a PAPER checkpoint and writes only a report."""
import argparse
import itertools
import json
import time
from pathlib import Path

import numpy as np
from numba import njit

import atlas_research as atlas

VERSION = "atlas-screen-v1"
SHORTLIST = 24
STOPS = np.arange(4, 20, dtype=np.float64) / 4
TARGETS = np.arange(4, 20, dtype=np.float64) / 2
HOLDS = np.array([6, 9, 12, 15, 18, 21, 24, 27, 30, 33, 36, 42, 48, 54, 60, 72])
VOLUME_RATIOS = (0, 1, 1.25, 1.5)


def entry_recipes():
    fast_slow = [(fast, slow) for fast in (5, 10, 12, 20) for slow in (20, 40, 50) if fast < slow]
    rsi_values = (20, 25, 30, 35, 40, 45, 50)
    base = (
        [dict(family="breakout", lookback=n) for n in (10, 12, 20, 40, 50)]
        + [dict(family="trend", fast=f, slow=s, momentum=m) for (f, s), m in itertools.product(fast_slow, (3, 5, 6, 10, 12))]
        + [dict(family="pullback", fast=f, slow=s, rsi=r) for (f, s), r in itertools.product(fast_slow, rsi_values)]
        + [dict(family="reversion", rsi=r) for r in rsi_values]
    )
    for recipe, ratio, trend in itertools.product(base, VOLUME_RATIOS, (False, True)):
        yield dict(recipe, volume_filter=ratio > 0, trend_filter=trend, volume_ratio=ratio)


def make_entry_paths(market, start, end, policy):
    """Encode the first eligible asset per bar, on the previous completed candle."""
    recipes = list(entry_recipes())
    unique = {}
    for recipe in recipes:
        path = np.full(end - start, -1, dtype=np.int8)
        for asset, rows in enumerate(market.values()):
            for k in range(max(start, policy["warmup_bars"]), end):
                if path[k - start] >= 0:
                    continue
                previous = rows[k - 1]
                if atlas.signal(recipe, previous):
                    path[k - start] = asset
        # Entries with an identical observed path share a single representative.
        # Equivalent here does not mean equivalent on a different market window.
        unique.setdefault(path.tobytes(), (recipe, path))
    return recipes, [value for value in unique.values() if np.any(value[1] >= 0)]


@njit(cache=True)
def evaluate_path(prices, entries, start, stop_atr, target_atr, max_hold, capital, size, fee, slip):
    cash = capital
    peak = capital
    drawdown = 0.0
    gain = loss = 0.0
    closed = 0
    asset = -1
    entry_bar = 0
    quantity = stop = target = 0.0
    fingerprint = np.uint64(14695981039346656037)
    cost = size + size * fee
    for offset in range(len(entries)):
        bar = start + offset
        entering = asset < 0
        if entering and entries[offset] >= 0 and cash >= cost:
            asset = entries[offset]
            entry_bar = bar
            buy = prices[asset, bar, 0] * (1 + slip)
            quantity = size / buy
            atr = prices[asset, bar - 1, 4]
            stop = buy - stop_atr * atr
            target = buy + target_atr * atr
            cash -= cost
        equity = cash
        if asset >= 0:
            opening, high, low, close, _ = prices[asset, bar]
            sell = 0.0
            if low <= stop:
                sell = min(opening, stop)
            elif high >= target:
                sell = target
            elif not entering and bar - entry_bar >= max_hold:
                sell = opening
            elif offset == len(entries) - 1:
                sell = close
            if sell > 0:
                gross = quantity * (sell * (1 - slip))
                net = gross - gross * fee
                pnl = net - cost
                cash += net
                equity = cash
                gain += max(pnl, 0.0)
                loss += max(-pnl, 0.0)
                closed += 1
                for value in (asset, entry_bar, bar, int(round(net * 1e8))):
                    fingerprint = (fingerprint ^ np.uint64(value)) * np.uint64(1099511628211)
                asset = -1
            else:
                equity += quantity * (close * (1 - slip)) * (1 - fee)
        peak = max(peak, equity)
        drawdown = max(drawdown, 100 * (1 - equity / peak))
    return cash - capital, drawdown, closed, gain, loss, fingerprint


@njit(cache=True)
def evaluate_grid(prices, path, start, stops, targets, holds, capital, size, fee, slip):
    count = len(stops) * len(targets) * len(holds)
    metrics = np.empty((count, 5))
    fingerprints = np.empty(count, dtype=np.uint64)
    index = 0
    for stop in stops:
        for target in targets:
            for hold in holds:
                net, dd, closed, gain, loss, fingerprint = evaluate_path(
                    prices, path, start, stop, target, hold, capital, size, fee, slip,
                )
                metrics[index, 0] = net
                metrics[index, 1] = dd
                metrics[index, 2] = closed
                metrics[index, 3] = gain
                metrics[index, 4] = loss
                fingerprints[index] = fingerprint
                index += 1
    return metrics, fingerprints


def from_checkpoint(state, policy):
    epoch = state["epochs"][-1]
    train_start, train_end = epoch["train"]
    step = policy["interval_minutes"] * 60
    warmup = policy["warmup_bars"]
    start = train_start - warmup * step
    timeline = list(range(start, train_end + step, step))
    if len(timeline) - warmup < 300:
        raise ValueError("Screen needs at least 300 training candles")
    cache = state["cache"]
    if set(cache) != set(policy["symbols"]):
        raise ValueError("Incomplete market universe")
    market = {}
    for symbol in sorted(cache):
        by_time = {row["t"]: row for row in cache[symbol] if start <= row["t"] <= train_end}
        if set(by_time) != set(timeline):
            raise ValueError("Training history has gaps or was pruned")
        market[symbol] = atlas.features([by_time[t] for t in timeline])
    return epoch, market, timeline


def screen(state, policy):
    started = time.perf_counter()
    events = []

    def record(code, **data):
        events.append({"code": code, "at": atlas.iso(time.time()), "data": data})

    epoch, market, timeline = from_checkpoint(state, policy)
    start = policy["warmup_bars"]
    end = len(timeline)
    split = start + (end - start) * 2 // 3
    record("INPUT_READY", epoch=epoch["id"], assets=len(market), bars=end-start)
    prices = np.array([[[f["o"], f["h"], f["l"], f["c"], f.get("atr", 0)] for f in rows]
                       for rows in market.values()])
    recipes, paths = make_entry_paths(market, start, split, policy)
    exit_count = len(STOPS) * len(TARGETS) * len(HOLDS)
    record("ENTRY_FILTERED", paths=len(paths), grid=len(recipes)*exit_count)
    gate = policy["gate"]
    args = (policy["initial_capital_eur"], policy["trade_eur"], policy["fee_per_side"], policy["historical_slippage_per_side"])
    fingerprints = []
    shortlist = {}
    count = 0
    for path_index, (entry, path) in enumerate(paths):
        scores, digests = evaluate_grid(prices, path, start, STOPS, TARGETS, HOLDS, *args)
        count += len(scores)
        net, dd, trades, gain, loss = scores.T
        fingerprints.append(digests[trades > 0])
        viable = np.flatnonzero((trades >= gate["minimum_closed_trades"]) & (net > 0) &
                                (gain >= gate["minimum_profit_factor"] * loss) & (dd <= gate["maximum_drawdown_pct"]))
        ordering = sorted(viable, key=lambda i: (-float(net[i] - dd[i]), int(i)))
        per_path = set()
        for i in ordering:
            fingerprint = int(digests[i])
            if fingerprint in per_path:
                continue
            per_path.add(fingerprint)
            n, hold = divmod(int(i), len(HOLDS))
            stop, target = divmod(n, len(TARGETS))
            recipe = dict(entry, stop_atr=float(STOPS[stop]), target_atr=float(TARGETS[target]), max_hold_bars=int(HOLDS[hold]))
            score = float(net[i] - dd[i])
            if fingerprint not in shortlist or score > shortlist[fingerprint][0]:
                shortlist[fingerprint] = (score, recipe)
            if len(per_path) >= SHORTLIST:
                break
        if (path_index + 1) % max(1, (len(paths) + 5) // 6) == 0 or path_index == len(paths) - 1:
            record("SIMULATION_PROGRESS", done=count, total=len(paths)*exit_count)
    nominees = sorted(shortlist.values(), key=lambda item: (-item[0], atlas.digest(item[1])))[:SHORTLIST]
    record("SHORTLIST_FROZEN", nominees=len(nominees))
    checked = []
    for index, (_, recipe) in enumerate(nominees):
        candidate_id = atlas.digest(recipe)[:20]
        first = atlas.backtest(recipe, market, timeline, start, split, policy)
        if index < 3:
            record("CANDIDATE_PROPOSED", candidate_id=candidate_id, pnl=first["net_pnl_eur"], closed=first["closed_trades"])
        second = atlas.backtest(recipe, market, timeline, split, end, policy)
        recheck_gates = atlas.gates(second, policy)
        checked.append({"id": candidate_id, "recipe": recipe, "screen": first,
                        "historical_recheck": second, "recheck_gates": recheck_gates})
        if index < 3:
            record("CANDIDATE_RECHECKED", candidate_id=candidate_id, pnl=second["net_pnl_eur"], closed=second["closed_trades"])
            record("CANDIDATE_REVIEWED", candidate_id=candidate_id, passed=recheck_gates["passed"],
                   failed_gates=[key for key, passed in recheck_gates["checks"].items() if not passed])
    fingerprints_count = int(len(np.unique(np.concatenate(fingerprints)))) if fingerprints else 0
    passed_count = sum(row["recheck_gates"]["passed"] for row in checked)
    elapsed = round(time.perf_counter() - started, 3)
    record("SCREEN_COMPLETE", done=count, paths=fingerprints_count, nominees=len(checked),
           passed=passed_count, seconds=elapsed)
    return {
        "version": VERSION, "mode": "PAPER_HISTORICAL_SCREEN_ONLY", "generated_at": atlas.iso(time.time()),
        "epoch": epoch["id"], "epoch_dataset_hash": epoch["dataset_hash"], "policy_hash": atlas.digest(policy),
        "training_input_hash": atlas.digest({asset: [[f[key] for key in ("t", "o", "h", "l", "c", "v")] for f in rows]
                                             for asset, rows in market.items()}),
        "screen_from": atlas.iso(timeline[start]), "screen_to": atlas.iso(timeline[split - 1]),
        "recheck_from": atlas.iso(timeline[split]), "recheck_to": atlas.iso(timeline[-1]),
        "raw_parameter_grid": len(recipes) * exit_count, "distinct_entry_paths_with_signals": len(paths),
        "executed_simulations": count,
        "distinct_trade_fingerprints": fingerprints_count,
        "elapsed_seconds": elapsed, "candidates_rechecked": len(checked),
        "passed_historical_recheck": passed_count,
        "candidates": checked, "events": events,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.resolve() == args.checkpoint.resolve() or args.output.name != "screening.json":
        raise SystemExit("Output must be a separate screening.json file")
    state = json.loads(args.checkpoint.read_text(encoding="utf-8"))
    policy = json.loads(Path(__file__).with_name("policy.json").read_text(encoding="utf-8"))
    atlas.validate_policy(policy)
    if state.get("policy_hash") != atlas.digest(policy) or not state.get("epochs"):
        raise SystemExit("No compatible research epoch")
    result = screen(state, policy)
    atlas.atomic_json(args.output, result)
    print(json.dumps({key: value for key, value in result.items() if key != "candidates"}))


if __name__ == "__main__":
    main()
