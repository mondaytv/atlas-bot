"""Semantic formula checks and reproducible exploration/refinement for Laboratory V2."""
import copy
import random

import atlas_research as atlas
import discovery_rules as rules

GROUPS = ("TREND", "BREAKOUT", "PULLBACK", "REVERSION")


def group_of(recipe):
    ops = {a["op"] for a in recipe["conditions"]}
    if "breakout" in ops:
        return "BREAKOUT"
    if "rsi_lt" in ops:
        return "REVERSION"
    if ops & {"price_below", "momentum_lt"}:
        return "PULLBACK"
    return "TREND"


def bound(atom):
    op = atom["op"]
    if op.startswith("rsi_"):
        return ("rsi",), "lower" if op.endswith("gt") else "upper", atom["value"]
    if op.startswith("atr_pct_"):
        return ("atr",), "lower" if op.endswith("gt") else "upper", atom["value"]
    if op.startswith("momentum_"):
        return ("mom", atom["period"]), "lower" if op.endswith("gt") else "upper", atom["value"]
    if op.startswith("ma_"):
        return ("ma", atom["fast"], atom["slow"]), "lower" if op.endswith("gt") else "upper", 1
    if op.startswith("price_"):
        return ("price", atom["value"]), "lower" if op.endswith("above") else "upper", 1
    if op == "volume_gt":
        return ("volume",), "lower", atom["value"]
    return ("breakout", atom["value"]), "lower", 1


def normalize(recipe):
    """Remove dominated predicates; reject impossible AND / tautological OR rules."""
    if not atlas.valid_screening_recipe(recipe) or recipe.get("family") != "discovered":
        return None, "INVALID_GRAMMAR"
    all_of = recipe["logic"] == "all"
    bounds = {}
    for atom in recipe["conditions"]:
        variable, side, value = bound(atom)
        row = bounds.setdefault(variable, {})
        old = row.get(side)
        stronger = old is None or ((value > old[0]) if (all_of == (side == "lower")) else (value < old[0]))
        if stronger:
            row[side] = (value, atom)
    atoms = []
    for row in bounds.values():
        if "lower" in row and "upper" in row:
            lo, hi = row["lower"][0], row["upper"][0]
            if all_of and lo >= hi:
                return None, "CONTRADICTION"
            if not all_of and lo < hi:
                return None, "TAUTOLOGY"
        atoms.extend(value[1] for value in row.values())
    if len(atoms) < 2:
        return None, "REDUNDANT_SINGLE_PREDICATE"
    result = copy.deepcopy(recipe)
    result["conditions"] = sorted(atoms, key=atlas.digest)
    return result, None


def novel(group, rng):
    pools = {
        "TREND": {"ma_gt", "price_above", "momentum_gt", "volume_gt", "atr_pct_lt"},
        "BREAKOUT": {"breakout", "volume_gt", "ma_gt", "atr_pct_gt", "momentum_gt"},
        "PULLBACK": {"price_below", "ma_gt", "momentum_lt", "rsi_gt", "volume_gt"},
        "REVERSION": {"rsi_lt", "price_below", "momentum_lt", "atr_pct_lt", "volume_gt"},
    }
    atoms = [dict(a) for a in rules.ATOMS if a["op"] in pools[group]]
    anchors = {"TREND":"ma_gt", "BREAKOUT":"breakout", "PULLBACK":"price_below", "REVERSION":"rsi_lt"}
    anchor = rng.choice([a for a in atoms if a["op"] == anchors[group]])
    chosen = [anchor] + rng.sample([a for a in atoms if a != anchor], rng.choice((1, 2, 3)))
    return {"family":"discovered", "logic":rng.choice(("all", "any")), "conditions":chosen,
            "stop_atr":rng.choice((1., 1.5, 2., 3., 4.5)), "target_atr":rng.choice((2., 3., 5., 7., 9.5)),
            "max_hold_bars":rng.choice((6, 12, 24, 42, 72))}


def mutate(parent, rng):
    recipe = copy.deepcopy(parent["recipe"])
    cause = parent.get("dominant_component")
    kind = rng.choice(("atom", "atom", "target", "hold", "stop"))
    if cause in {"FEES", "EXECUTION"}:
        kind = rng.choice(("target", "hold", "atom"))
    if kind == "atom":
        i = rng.randrange(len(recipe["conditions"]))
        old = recipe["conditions"][i]
        choices = [dict(a) for a in rules.ATOMS if a["op"] == old["op"] and a != old]
        if choices:
            recipe["conditions"][i] = rng.choice(choices)
    else:
        key, values = {"target":("target_atr", (2.,3.,5.,7.,9.5)),
                       "hold":("max_hold_bars", (6,12,24,42,72)),
                       "stop":("stop_atr", (1.,1.5,2.,3.,4.5))}[kind]
        choices = [value for value in values if value != recipe[key]]
        if cause in {"FEES", "EXECUTION"} and kind in {"target", "hold"}:
            choices = [value for value in choices if value > recipe[key]] or choices
        recipe[key] = rng.choice(choices)
    return recipe


def proposals(seed, batch, parents, per_group=32):
    rng = random.Random(f"{seed}:{batch}")
    result = []
    for group in GROUPS:
        group_parents = [p for p in parents if p["group"] == group]
        for i in range(per_group):
            refine = bool(group_parents) and i % 2 == 1
            parent = rng.choice(group_parents) if refine else None
            raw = mutate(parent, rng) if parent else novel(group, rng)
            recipe, rejection = normalize(raw)
            result.append({"recipe":recipe, "rejection":rejection, "group":group,
                           "origin":"REFINEMENT" if parent else "EXPLORATION",
                           "parent_id":parent.get("id") if parent else None})
    return result
