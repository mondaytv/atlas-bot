"""Declarative entry formulas for autonomous PAPER research. No executable input."""
import itertools
import math
import operator

PERIODS = (3, 5, 6, 10, 12, 20, 40, 50)
SIZES = (2, 3, 4)
VERSION = "atlas-discovery-v1"


def atoms():
    result = []
    for name, values in (
        ("rsi_lt", range(20, 76, 5)), ("rsi_gt", range(25, 81, 5)),
        ("price_above", PERIODS), ("price_below", PERIODS),
        ("breakout", (5, 10, 20, 40, 50)),
        ("volume_gt", (.75, 1, 1.25, 1.5, 2)),
        ("atr_pct_gt", (.005, .01, .02, .03)), ("atr_pct_lt", (.005, .01, .02, .03)),
    ):
        result.extend({"op": name, "value": value} for value in values)
    for fast, slow in itertools.combinations(PERIODS, 2):
        for name in ("ma_gt", "ma_lt"):
            result.append({"op": name, "fast": fast, "slow": slow})
    for period, threshold in itertools.product((3, 6, 12, 20, 40), (-.05, -.02, 0, .02, .05, .1)):
        for name in ("momentum_gt", "momentum_lt"):
            result.append({"op": name, "period": period, "value": threshold})
    return tuple(result)


ATOMS = atoms()
ATOM_KEYS = {tuple(sorted(atom.items())) for atom in ATOMS}
SPACE = 2 * sum(math.comb(len(ATOMS), size) for size in SIZES)


def valid_entry(recipe):
    if recipe.get("family") != "discovered" or recipe.get("logic") not in ("all", "any"):
        return False
    conditions = recipe.get("conditions")
    if not isinstance(conditions, list) or len(conditions) not in SIZES:
        return False
    keys = []
    for condition in conditions:
        if not isinstance(condition, dict):
            return False
        try:
            key = tuple(sorted(condition.items()))
            if key not in ATOM_KEYS:
                return False
            # bool is numerically equal to 0/1 in Python, but is not a numeric parameter.
            if any(type(value) is bool for value in condition.values()):
                return False
            if any(type(condition[key]) is not int for key in ("fast", "slow", "period") if key in condition):
                return False
            if condition["op"] in {"price_above", "price_below", "breakout", "rsi_lt", "rsi_gt"} and type(condition["value"]) is not int:
                return False
            keys.append(key)
        except (TypeError, ValueError):
            return False
    return len(set(keys)) == len(keys)


def atom_signal(atom, feature):
    op = atom["op"]
    value = atom.get("value")
    close = feature["c"]
    if op == "rsi_lt":
        return feature["rsi"] < value
    if op == "rsi_gt":
        return feature["rsi"] > value
    if op in ("price_above", "price_below"):
        compare = operator.gt if op == "price_above" else operator.lt
        return compare(close, feature["sma" + str(value)])
    if op == "breakout":
        return close > feature["high" + str(value)]
    if op == "volume_gt":
        return feature["v"] > feature["volume_ma"] * value
    if op == "atr_pct_gt":
        return feature["atr"] / close > value
    if op == "atr_pct_lt":
        return feature["atr"] / close < value
    if op in ("ma_gt", "ma_lt"):
        compare = operator.gt if op == "ma_gt" else operator.lt
        return compare(feature["sma" + str(atom["fast"])], feature["sma" + str(atom["slow"])])
    if op in ("momentum_gt", "momentum_lt"):
        compare = operator.gt if op == "momentum_gt" else operator.lt
        return compare(feature["mom" + str(atom["period"])], value)
    raise ValueError("Unknown discovery primitive")


def signal(recipe, feature):
    if "atr" not in feature or feature["atr"] <= 0:
        return False
    values = (atom_signal(atom, feature) for atom in recipe["conditions"])
    return all(values) if recipe["logic"] == "all" else any(values)


def combination(rank, count, size):
    selected = []
    lower = 0
    for remaining in range(size - 1, -1, -1):
        for value in range(lower, count - remaining):
            block = math.comb(count - value - 1, remaining)
            if rank < block:
                selected.append(value)
                lower = value + 1
                break
            rank -= block
        else:
            raise ValueError("Discovery combination rank out of range")
    return selected


def entry_at(cursor, seed):
    """An injective traversal of a large formula space; no random resampling."""
    if not 0 <= cursor < SPACE:
        raise ValueError("Discovery formula space exhausted")
    stride = 4099
    while math.gcd(stride, SPACE) != 1:
        stride += 2
    rank = (cursor * stride + seed) % SPACE
    for size in SIZES:
        block = math.comb(len(ATOMS), size)
        for logic in ("all", "any"):
            if rank < block:
                chosen = combination(rank, len(ATOMS), size)
                return {"family": "discovered", "logic": logic, "conditions": [dict(ATOMS[i]) for i in chosen]}
            rank -= block
    raise ValueError("Discovery rank could not be decoded")
