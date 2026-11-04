"""Optional read-only paper telemetry. No trading decisions or state mutations."""
from __future__ import annotations

import json
import math
import random
from datetime import datetime, timezone
from pathlib import Path

import requests

VERSION = "paper-observability-v1"
HISTORY = Path("dashboard/equity_history.json")
MAX_POINTS = 2000
TARGET_TRADES = 50
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 73471
CORE = ("BTC", "ETH", "XRP", "SOL", "LINK")


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def percentile(ordered, fraction):
    index = (len(ordered) - 1) * fraction
    lower = int(index)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)


def evidence(state):
    """Use the complete private closed-trade ledger, never public recent trades."""
    trades = state.get("trades", [])
    pnls = [float(t["pnl"]) for t in trades if finite(t.get("pnl"))]
    n = len(pnls)
    profits = sum(max(p, 0.0) for p in pnls)
    losses = -sum(min(p, 0.0) for p in pnls)
    fees_known = all(finite(t.get("fees")) for t in trades)
    fees = sum(float(t["fees"]) for t in trades) if fees_known else None
    # Execution prices already embed spread/impact; no independent historical
    # slippage ledger exists. Never reverse-engineer or double count those costs.
    slippage_known = all(finite(t.get("slippage_eur")) for t in trades)
    slippage = sum(float(t["slippage_eur"]) for t in trades) if slippage_known else None
    costs = fees + slippage if fees is not None and slippage is not None else None
    gross_profit = sum(max(float(t["pnl"]) + float(t["fees"]) + float(t["slippage_eur"]), 0.0)
                       for t in trades) if costs is not None else None
    capital = state.get("initial_capital")
    peak = equity = float(capital) if finite(capital) and capital > 0 else 0.0
    max_dd = 0.0
    for trade in sorted(trades, key=lambda t: str(t.get("exit_ts", ""))):
        if not finite(trade.get("pnl")):
            continue
        equity += float(trade["pnl"])
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak * 100 if peak else 0.0)
    ci = None
    if n >= 10:
        rng = random.Random(BOOTSTRAP_SEED)
        means = sorted(sum(rng.choices(pnls, k=n)) / n for _ in range(BOOTSTRAP_RESAMPLES))
        ci = [percentile(means, .025), percentile(means, .975)]
    status = "INSUFFICIENT" if n < 10 else "EARLY" if n < 30 else "PRELIMINARY" if n < 50 else "MODEL_SELECTION_READY"
    assets = {}
    for trade in trades:
        symbol = trade.get("symbol")
        if symbol:
            assets[symbol] = assets.get(symbol, 0) + 1
    return {
        "version": VERSION,
        "scope": "complete_private_closed_paper_trades",
        "closed_trades": n, "target_trades": TARGET_TRADES,
        "win_rate": sum(p > 0 for p in pnls) / n * 100 if n else None,
        "avg_net_pnl": sum(pnls) / n if n else None,
        "profit_factor": profits / losses if losses > 0 else None,
        "total_fees_eur": fees, "total_slippage_eur": slippage,
        "cost_drag_pct": costs / gross_profit * 100 if gross_profit and gross_profit > 0 else None,
        "cost_coverage": {
            "fee_trades": sum(finite(t.get("fees")) for t in trades),
            "slippage_trades": sum(finite(t.get("slippage_eur")) for t in trades),
            "closed_trades": len(trades),
            "note": "Closed-trade fees exclude open-position entry fees; historical spread/impact is embedded in fills and not separately itemized.",
        },
        "max_drawdown_closed": max_dd if peak else None,
        "max_drawdown_closed_unit": "percent",
        "bootstrap_ci_mean_pnl": ci, "insufficient_sample": n < 10,
        "bootstrap_method": {
            "resamples": BOOTSTRAP_RESAMPLES, "seed": BOOTSTRAP_SEED,
            "confidence_level": .95, "method": "IID percentile bootstrap; dependence and multiple testing are not corrected",
        },
        "evidence_status": status, "observed_since": state.get("started_at"),
        "closed_asset_counts": assets,
        "largest_closed_asset_share_pct": max(assets.values()) / sum(assets.values()) * 100 if assets else None,
        "limitations": ["No proof of profitability", "Serial dependence and strategy selection can overstate apparent evidence"]
                      + (["Historical slippage/impact components unavailable; total cost drag cannot be reconstructed"] if slippage is None else []),
    }


def request_public(endpoint, params):
    response = requests.get("https://api.kraken.com/0/public/" + endpoint,
                            params=params, timeout=5,
                            headers={"User-Agent": "ATLAS-Paper-Observability/1"})
    response.raise_for_status()
    payload = response.json()
    if payload.get("error"):
        raise ValueError("Public market data unavailable")
    return payload["result"]


def fetch_baseline(start):
    """Last completed hourly close BEFORE cohort start; never a future close."""
    epoch = datetime.fromisoformat(start.replace("Z", "+00:00")).timestamp()
    prices, timestamps = {}, {}
    for symbol in CORE:
        try:
            result = request_public("OHLC", {"pair": ("XBT" if symbol == "BTC" else symbol) + "EUR",
                                             "interval": 60, "since": int(epoch) - 7200})
            rows = next(value for key, value in result.items() if key != "last" and isinstance(value, list))
            candidates = [row for row in rows if 0 <= epoch - (int(row[0]) + 3600) <= 3600]
            if candidates:
                row = max(candidates, key=lambda item: int(item[0]))
                price = float(row[4])
                if price > 0 and math.isfinite(price):
                    prices[symbol] = price
                    timestamps[symbol] = datetime.fromtimestamp(int(row[0]) + 3600, timezone.utc).isoformat()
        except Exception:
            continue
    return prices, timestamps


def fetch_bids():
    result = request_public("Ticker", {"pair": "XBTEUR,ETHEUR,XRPEUR,SOLEUR,LINKEUR"})
    out = {}
    # Only explicit pair aliases; never match by price or result ordering.
    aliases = {"BTC": ("XXBTZEUR", "XBTEUR"),
               "ETH": ("XETHZEUR", "ETHEUR"), "XRP": ("XXRPZEUR", "XRPEUR"),
               "SOL": ("SOLEUR",), "LINK": ("LINKEUR",)}
    for symbol, keys in aliases.items():
        row = next((result[k] for k in keys if k in result), None)
        if row:
            bid = float(row["b"][0])
            if bid > 0 and math.isfinite(bid):
                out[symbol] = bid
    return out


def benchmark(symbols, baseline, bids, capital, fee):
    if not symbols or any(symbol not in baseline["prices"] or symbol not in bids for symbol in symbols):
        return None
    allocated = capital / len(symbols)
    # The entry fee is funded inside the fixed capital, never by adding cash.
    return sum(allocated / (1 + fee) / baseline["prices"][symbol] * bids[symbol] * (1 - fee)
               for symbol in symbols)


def history_document(payload, states, fee, bucket_seconds, bids_provider=fetch_bids, baseline_provider=fetch_baseline):
    cohort = payload["test_plan_id"]
    start = min((s["started_at"] for s in states.values() if s.get("started_at")), default=payload["generated_at"])
    warning = None
    try:
        history = json.loads(HISTORY.read_text(encoding="utf-8"))
        if not isinstance(history, dict) or history.get("test_plan_id") != cohort or not isinstance(history.get("points"), list):
            raise ValueError("Invalid history shape/cohort")
        baseline = history.get("baseline", {})
        if not isinstance(baseline, dict) or not isinstance(baseline.get("prices"), dict):
            raise ValueError("Invalid baseline")
        prices = baseline["prices"]
        if any(k not in CORE or not finite(v) or v <= 0 for k, v in prices.items()):
            raise ValueError("Invalid baseline prices")
        points = history["points"]
        if any(not isinstance(p, dict) or not finite(p.get("total")) or not isinstance(p.get("models"), dict)
               or not isinstance(p.get("t"), str) for p in points):
            raise ValueError("Invalid history points")
        for point in points:
            datetime.fromisoformat(point["t"].replace("Z", "+00:00"))
    except FileNotFoundError:
        history = {"points": [], "baseline": {"t": start, "prices": {}}}
    except Exception:
        warning = "Missing/invalid history recreated; no past model equity was invented"
        history = {"points": [], "baseline": {"t": start, "prices": {}}}
    baseline = history["baseline"]
    if not baseline["prices"]:
        prices, price_times = baseline_provider(start)
        if prices:
            baseline.update({"prices": prices, "price_timestamps": price_times,
                             "basket_symbols": [s for s in CORE if s in prices]})
    # Existing nonempty prices and basket composition are frozen for this cohort.
    baseline.setdefault("basket_symbols", [s for s in CORE if s in baseline["prices"]])
    baseline["price_basis"] = "Last completed hourly OHLC close before cohort start; historical ask/spread unavailable"
    baseline["entry_fee_fraction"] = fee
    baseline["exit_fee_fraction"] = fee
    initial_values = [s.get("initial_capital") for s in states.values()]
    capital = initial_values[0] if initial_values and finite(initial_values[0]) and all(v == initial_values[0] for v in initial_values) else None
    history.update({
        "version": VERSION, "test_plan_id": cohort, "generated_at": payload["generated_at"],
        "bucket_seconds": bucket_seconds, "max_points": MAX_POINTS,
        "initial_total_capital": sum(s["initial_capital"] for s in states.values()),
        "benchmark_capital": capital,
        "benchmark_method": "Fund entry fee inside benchmark capital; mark current public best bid less exit fee. Historical OHLC entry is a proxy, not a reconstructed executable fill.",
        "history_start_reason": "Forward collection from first telemetry write; no complete historical per-model liquidation snapshots exist",
        "retention_note": "One immutable point per bucket; rolling retention drops oldest points after limit",
        "baseline": baseline,
    })
    t = payload["generated_at"]
    epoch = datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()
    bucket = int(epoch // bucket_seconds)
    # Dedupe by timestamp bucket without adding keys to compact points.
    existing = {int(datetime.fromisoformat(p["t"].replace("Z", "+00:00")).timestamp() // bucket_seconds) for p in history["points"]}
    if bucket not in existing:
        try:
            bids = bids_provider()
        except Exception:
            bids = {}
        models = {s["id"]: s["equity"] for s in payload["strategies"]}
        if any(not finite(v) for v in models.values()):
            raise ValueError("Non-finite model liquidation equity")
        history["points"].append({
            "t": t, "total": sum(models.values()), "models": models,
            "exposure_eur": sum(float(p.get("entry_notional", p["qty"] * p["entry_price"]))
                                for state in states.values() for p in state.get("positions", {}).values()),
            "btc_hold": benchmark(["BTC"], baseline, bids, capital, fee) if capital else None,
            "basket_hold": benchmark(baseline["basket_symbols"], baseline, bids, capital, fee) if capital else None,
        })
    history["points"] = history["points"][-MAX_POINTS:]
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    temporary = HISTORY.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(history, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(HISTORY)
    return warning


def enrich_payload(payload, states, fee, bucket_seconds, report):
    """Fail-open telemetry boundary; all preexisting fields/state stay untouched."""
    for summary in payload.get("strategies", []):
        try:
            summary["evidence"] = evidence(states[summary["id"]])
        except Exception as exc:
            report("EVIDENCE_ERROR", type(exc).__name__)
    try:
        warning = history_document(payload, states, fee, bucket_seconds)
        if warning:
            report("EQUITY_HISTORY_RECOVERED", warning)
    except Exception as exc:
        report("EQUITY_HISTORY_ERROR", type(exc).__name__)

