"""Stateful formula discovery. Historical search evidence is provisional PAPER input."""
import argparse
import json
import time
from pathlib import Path

import numpy as np

import atlas_research as atlas
import discovery_rules as rules
import screen_research as engine

ENTRY_BATCH = 512
ELITE_LIMIT = 24
RECHECK_BUDGET = 3
SAVED_LIMIT = 24


def load(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def prepare_memory(previous, context):
    if previous.get("context") == context and previous.get("version") == rules.VERSION:
        return previous
    archived = list(previous.get("archives", []))[-3:]
    if previous.get("context"):
        archived.append({key: previous.get(key) for key in
                         ("context", "cursor", "batches", "total_simulations", "saved", "rejected_total")})
    return {"version": rules.VERSION, "context": context, "cursor": 0, "batches": 0,
            "total_simulations": 0, "elites": [], "saved": [], "rejected": {},
            "rejected_total": 0, "rejected_fingerprints": [], "archives": archived}


def input_paths(market, start, end, entries):
    masks = np.array([[[rules.atom_signal(atom, row) for row in rows[start-1:end-1]]
                      for rows in market.values()] for atom in rules.ATOMS], dtype=np.bool_)
    indices = {tuple(sorted(atom.items())): i for i, atom in enumerate(rules.ATOMS)}
    unique = {}
    for entry in entries:
        chosen = [indices[tuple(sorted(atom.items()))] for atom in entry["conditions"]]
        signals = np.all(masks[chosen], axis=0) if entry["logic"] == "all" else np.any(masks[chosen], axis=0)
        path = np.argmax(signals, axis=0).astype(np.int8)
        path[~np.any(signals, axis=0)] = -1
        if np.any(path >= 0):
            unique.setdefault(path.tobytes(), (entry, path))
    return list(unique.values())


def run(state, policy, previous, slot):
    started = time.perf_counter()
    epoch, market, timeline = engine.from_checkpoint(state, policy)
    input_hash = atlas.digest({asset: [[row[key] for key in ("t", "o", "h", "l", "c", "v")] for row in rows]
                               for asset, rows in market.items()})
    context = atlas.digest([rules.VERSION, atlas.digest(policy), epoch["dataset_hash"], input_hash])
    memory = prepare_memory(previous, context)
    if memory.get("last_slot") == slot and memory.get("last_result"):
        return memory["last_result"], memory
    events = []

    def record(code, **data):
        events.append({"code": code, "at": atlas.iso(time.time()), "data": data})

    start, end = policy["warmup_bars"], len(timeline)
    split = start + (end-start)*2//3
    record("INPUT_READY", epoch=epoch["id"], assets=len(market), bars=end-start)
    first = memory["cursor"]
    last = min(rules.SPACE, first + ENTRY_BATCH)
    seed = int(context[:16], 16)
    entries = [rules.entry_at(cursor, seed) for cursor in range(first, last)]
    paths = input_paths(market, start, split, entries) if entries else []
    exit_count = len(engine.STOPS) * len(engine.TARGETS) * len(engine.HOLDS)
    record("DISCOVERY_GENERATED", new_rules=len(entries), total_rules=last, batch=memory["batches"]+1,
           retained=len(memory["saved"]), rejected=memory["rejected_total"])
    record("ENTRY_FILTERED", paths=len(paths), grid=len(entries)*exit_count)
    prices = np.array([[[row["o"], row["h"], row["l"], row["c"], row.get("atr", 0)] for row in rows]
                       for rows in market.values()])
    args = (policy["initial_capital_eur"], policy["trade_eur"], policy["fee_per_side"], policy["historical_slippage_per_side"])
    gate = policy["gate"]
    pool = {row["fingerprint"]: row for row in memory["elites"]}
    rejected_fingerprints = set(memory.get("rejected_fingerprints", []))
    saved_fingerprints = {row.get("train_fingerprint") for row in memory["saved"]}
    count = 0
    fingerprints = []
    for npath, (entry, path) in enumerate(paths):
        metrics, hashes = engine.evaluate_grid(prices, path, start, engine.STOPS, engine.TARGETS, engine.HOLDS, *args)
        count += len(metrics)
        net, dd, trades, gain, loss = metrics.T
        fingerprints.append(hashes[trades > 0])
        viable = np.flatnonzero((trades >= gate["minimum_closed_trades"]) & (net > gate["minimum_net_pnl_eur"]) &
                                (gain >= gate["minimum_profit_factor"]*loss) & (dd <= gate["maximum_drawdown_pct"]))
        per_path = set()
        for i in sorted(viable, key=lambda i: (-float(net[i]-dd[i]), int(i))):
            fingerprint = str(int(hashes[i]))
            if fingerprint in per_path or fingerprint in rejected_fingerprints or fingerprint in saved_fingerprints:
                continue
            per_path.add(fingerprint)
            exit_index, hold_index = divmod(int(i), len(engine.HOLDS))
            stop_index, target_index = divmod(exit_index, len(engine.TARGETS))
            recipe = dict(entry, stop_atr=float(engine.STOPS[stop_index]), target_atr=float(engine.TARGETS[target_index]),
                          max_hold_bars=int(engine.HOLDS[hold_index]))
            candidate_id = atlas.digest(recipe)[:20]
            score = float(net[i]-dd[i])
            row = {"id": candidate_id, "recipe": recipe, "score": score, "fingerprint": fingerprint}
            if fingerprint not in pool or score > pool[fingerprint]["score"]:
                pool[fingerprint] = row
            if len(per_path) >= 2:
                break
        if (npath+1) % max(1, (len(paths)+2)//3) == 0 or npath == len(paths)-1:
            record("SIMULATION_PROGRESS", done=count, total=len(paths)*exit_count)

    saved_ids = {row["id"] for row in memory["saved"]}
    ranked = sorted((row for row in pool.values() if row["id"] not in memory["rejected"] and row["id"] not in saved_ids
                     and row["fingerprint"] not in rejected_fingerprints and row["fingerprint"] not in saved_fingerprints),
                    key=lambda row: (-row["score"], row["id"]))[:ELITE_LIMIT]
    nominees = ranked[:min(RECHECK_BUDGET, SAVED_LIMIT-len(memory["saved"]))]
    record("SHORTLIST_FROZEN", nominees=len(nominees))
    checked = []
    for row in nominees:
        recipe, candidate_id = row["recipe"], row["id"]
        initial = atlas.backtest(recipe, market, timeline, start, split, policy)
        record("CANDIDATE_PROPOSED", candidate_id=candidate_id, pnl=initial["net_pnl_eur"], closed=initial["closed_trades"])
        recheck = atlas.backtest(recipe, market, timeline, split, end, policy)
        checks = atlas.gates(recheck, policy)
        record("CANDIDATE_RECHECKED", candidate_id=candidate_id, pnl=recheck["net_pnl_eur"], closed=recheck["closed_trades"])
        failed = [key for key, passed in checks["checks"].items() if not passed]
        record("CANDIDATE_REVIEWED", candidate_id=candidate_id, passed=checks["passed"], failed_gates=failed)
        candidate = {"id": candidate_id, "recipe": recipe, "screen": initial, "train_fingerprint": row["fingerprint"],
                     "historical_recheck": recheck, "recheck_gates": checks}
        checked.append(candidate)
        if checks["passed"]:
            memory["saved"].append(candidate)
        else:
            memory["rejected"][candidate_id] = {"failed_gates": failed, "batch": memory["batches"]+1}
            rejected_fingerprints.add(row["fingerprint"])
            memory["rejected_total"] += 1
    evaluated = {row["id"] for row in checked}
    memory["elites"] = [row for row in ranked if row["id"] not in evaluated]
    # New entry formulas are never replayed in this context. Only a compact recent failure diary is needed.
    memory["rejected"] = dict(list(memory["rejected"].items())[-2000:])
    memory["rejected_fingerprints"] = sorted(rejected_fingerprints)
    memory["cursor"] = last
    memory["batches"] += 1
    memory["total_simulations"] += count
    elapsed = round(time.perf_counter()-started, 3)
    passed = sum(row["recheck_gates"]["passed"] for row in checked)
    record("SCREEN_COMPLETE", done=count, nominees=len(checked), passed=passed, seconds=elapsed)
    result = {
        "version": rules.VERSION, "mode": "PAPER_HISTORICAL_SCREEN_ONLY", "generated_at": atlas.iso(time.time()),
        "epoch": epoch["id"], "epoch_dataset_hash": epoch["dataset_hash"], "policy_hash": atlas.digest(policy),
        "training_input_hash": input_hash, "discovery_batch": memory["batches"],
        "new_entry_rules": len(entries), "total_entry_rules": last, "total_simulations": memory["total_simulations"],
        "saved_candidates": len(memory["saved"]), "rejected_total": memory["rejected_total"],
        "rule_space_size": rules.SPACE, "space_exhausted": last == rules.SPACE,
        "screen_from": atlas.iso(timeline[start]), "screen_to": atlas.iso(timeline[split-1]),
        "recheck_from": atlas.iso(timeline[split]), "recheck_to": atlas.iso(timeline[-1]),
        "raw_parameter_grid": len(entries)*exit_count, "distinct_entry_paths_with_signals": len(paths),
        "executed_simulations": count,
        "distinct_trade_fingerprints": int(len(np.unique(np.concatenate(fingerprints)))) if fingerprints else 0,
        "elapsed_seconds": elapsed, "candidates_rechecked": len(checked), "passed_historical_recheck": passed,
        "candidates": memory["saved"], "events": events,
        # A separate future-PAPER sample may examine failures as well as winners.
        # Selection uses catalogue order, never profitability or the admission gates.
        "exploration_recipes": [dict(entry,
            stop_atr=float(engine.STOPS[int(atlas.digest(entry)[:8], 16) % len(engine.STOPS)]),
            target_atr=float(engine.TARGETS[int(atlas.digest(entry)[8:16], 16) % len(engine.TARGETS)]),
            max_hold_bars=int(engine.HOLDS[int(atlas.digest(entry)[16:24], 16) % len(engine.HOLDS)]))
            for entry in entries],
        "evidence_note": "Historical rechecks guide the search and are reused. Independent evidence starts with future PAPER.",
    }
    memory["last_slot"] = slot
    memory["last_result"] = result
    return result, memory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--memory", type=Path, required=True)
    parser.add_argument("--slot", type=int, required=True)
    args = parser.parse_args()
    if len({args.checkpoint.resolve(), args.output.resolve(), args.memory.resolve()}) != 3:
        raise SystemExit("Discovery input, report and memory must be separate")
    state = load(args.checkpoint)
    policy = load(Path(__file__).with_name("policy.json"))
    atlas.validate_policy(policy)
    if state.get("policy_hash") != atlas.digest(policy):
        raise SystemExit("Incompatible discovery input")
    result, memory = run(state, policy, load(args.memory), args.slot)
    atlas.atomic_json(args.memory, memory)
    atlas.atomic_json(args.output, result)
    print(json.dumps({key: value for key, value in result.items() if key not in ("candidates", "events", "exploration_recipes")}))


if __name__ == "__main__":
    main()
