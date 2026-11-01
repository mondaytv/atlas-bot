"""ATLAS thirty-day multi-strategy + adaptive agent forward PAPER test.

Eleven isolated EUR accounts share the same public Kraken market reads.  No API
key, authenticated endpoint, or real-order code exists in this module.
"""

from __future__ import annotations

import json
import math
import statistics
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import atlas_runner as market_api
import requests


INITIAL_CAPITAL = 1000.0
TRADE_EUR = 100.0
MAX_POSITIONS = 2
FEE = 0.0080  # Conservative Kraken Spot tier-1 taker fee per side.
SLIPPAGE = 0.0005
RISK_STOP = 0.10
MIN_EDGE_COST_MULTIPLE = 1.5
MIN_VOLUME_EUR_24H = 500000.0
MAX_SPREAD_PCT = 0.25
MAX_EXECUTION_IMPACT_PCT = 0.35
MIN_BOOK_DEPTH_MULTIPLE = 20.0
LATENCY_BUFFER = 0.0002
SCOUT_SHORTLIST_SIZE = 25
SCOUT_BOOK_WORKERS = 6
TEST_PLAN_ID = "net-edge-30d-2026-11"
PILOT_ARCHIVE_DIR = Path("pilot_archive")
EVENTS_FILE = Path("events_strategies.jsonl")
SUMMARY_FILE = Path("dashboard/strategies.json")
STATUS_FILE = Path("STATUS_STRATEGIES.md")


@dataclass(frozen=True)
class Strategy:
    id: str
    name: str
    family: str
    interval: int
    description: str
    universe_size: int = 25
    atr_mult: float = 2.0
    max_hold: int = 0
    active: bool = True
    retired_reason: str = ""


STRATEGIES = (
    Strategy("baseline_breakout", "Baseline Breakout", "breakout_strict", 240, "4h · Donchian 40 + SMA200 + ADX18"),
    Strategy("fast_breakout", "Fast Breakout", "breakout_fast", 60, "Pensionata · duplicava il breakout", active=False, retired_reason="DUPLICATE_SIGNAL"),
    Strategy("donchian_trend", "Donchian Trend", "donchian", 60, "Pensionata · duplicava il breakout", atr_mult=2.5, active=False, retired_reason="DUPLICATE_SIGNAL"),
    Strategy("ema_trend", "EMA Trend", "ema", 60, "1h · EMA20 sopra EMA50", max_hold=72),
    Strategy("macd_trend", "MACD Trend", "macd", 60, "1h · MACD positivo + SMA100", max_hold=72),
    Strategy("momentum_12", "Momentum 12", "momentum", 60, "1h · ROC 12h + SMA50", max_hold=48),
    Strategy("rsi_pullback", "RSI Pullback", "pullback", 60, "1h · trend rialzista + RSI 38–52", max_hold=48),
    Strategy("bollinger_breakout", "Bollinger Breakout", "bollinger_breakout", 60, "Pensionata · risultato correlato ai breakout", atr_mult=2.2, max_hold=48, active=False, retired_reason="DUPLICATE_SIGNAL"),
    Strategy("mean_reversion", "Mean Reversion", "mean_reversion", 60, "1h · RSI basso + banda inferiore", atr_mult=1.5, max_hold=24),
    Strategy("ai_ensemble", "ATLAS AI Portfolio Trader", "ai_ensemble", 60, "IA · riceve la shortlist, valuta regime, consenso e risultati paper", atr_mult=1.8, max_hold=48),
    Strategy("sprint_momentum", "Sprint Momentum", "sprint", 15, "Pensionata · turnover incompatibile con le fee", universe_size=10, atr_mult=1.2, active=False, retired_reason="FEE_DRAG"),
)

AI_PEER_IDS = tuple(
    strategy.id for strategy in STRATEGIES
    if strategy.active and strategy.family != "ai_ensemble"
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def state_path(strategy: Strategy) -> Path:
    if strategy.id == "baseline_breakout":
        return Path("state.json")
    if strategy.id == "fast_breakout":
        return Path("state_test.json")
    return Path("strategy_states") / f"{strategy.id}.json"


def blank_state(strategy: Strategy) -> dict:
    return {
        "version": "multi-paper-v3-net-edge",
        "test_plan_id": TEST_PLAN_ID,
        "strategy_id": strategy.id,
        "strategy_name": strategy.name,
        "started_at": now_iso(),
        "initial_capital": INITIAL_CAPITAL,
        "cash": INITIAL_CAPITAL,
        "positions": {},
        "trades": [],
        "cycles": 0,
        "max_equity": INITIAL_CAPITAL,
        "max_drawdown_pct": 0.0,
        "last_cycle": None,
        "last_signals": {},
        "stopped": False,
    }


def load_state(strategy: Strategy) -> dict:
    path = state_path(strategy)
    if path.exists():
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("test_plan_id") != TEST_PLAN_ID:
            PILOT_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
            archive_path = PILOT_ARCHIVE_DIR / f"{strategy.id}-before-{TEST_PLAN_ID}.json"
            if not archive_path.exists():
                archive_path.write_text(
                    json.dumps(state, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
            if strategy.active:
                state = blank_state(strategy)
                state["prior_cohort_archive_file"] = archive_path.as_posix()
            else:
                # Retired models keep their failed evidence visible while the
                # recoverable archive freezes the pre-retirement state.
                state["retired_archive_file"] = archive_path.as_posix()
                state["retired_at"] = now_iso()
                state["retired_reason"] = strategy.retired_reason
    else:
        state = blank_state(strategy)

    # One-time, auditable migration from the previous €200 paper accounts.
    old_capital = float(state.get("initial_capital", INITIAL_CAPITAL))
    if old_capital != INITIAL_CAPITAL:
        delta = INITIAL_CAPITAL - old_capital
        state["cash"] = float(state.get("cash", old_capital)) + delta
        state["max_equity"] = float(state.get("max_equity", old_capital)) + delta
        state["capital_migration"] = {
            "at": now_iso(),
            "from": old_capital,
            "to": INITIAL_CAPITAL,
            "cash_adjustment": delta,
        }
    state["initial_capital"] = INITIAL_CAPITAL
    state["version"] = "multi-paper-v3-net-edge"
    state["test_plan_id"] = TEST_PLAN_ID
    state["strategy_id"] = strategy.id
    state["strategy_name"] = strategy.name
    state["active"] = strategy.active
    state["retired_reason"] = strategy.retired_reason or None
    state.setdefault("cash", INITIAL_CAPITAL)
    state.setdefault("positions", {})
    state.setdefault("trades", [])
    state.setdefault("cycles", 0)
    state.setdefault("last_signals", {})
    state.setdefault("max_equity", INITIAL_CAPITAL)
    state.setdefault("max_drawdown_pct", 0.0)
    state.setdefault("stopped", False)
    return state


def save_state(strategy: Strategy, state: dict) -> None:
    path = state_path(strategy)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def log_event(strategy: Strategy, kind: str, message: str, data: dict | None = None) -> None:
    row = {"ts": now_iso(), "strategy": strategy.id, "kind": kind, "message": message}
    if data is not None:
        row["data"] = data
    with EVENTS_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _walk_buy(asks: list[dict], quote_amount: float) -> float:
    remaining = quote_amount
    acquired = 0.0
    spent = 0.0
    for level in asks:
        price, quantity = float(level["price"]), float(level["qty"])
        available_quote = price * quantity
        take_quote = min(remaining, available_quote)
        acquired += take_quote / price
        spent += take_quote
        remaining -= take_quote
        if remaining <= 1e-9:
            break
    if remaining > 0.01 or acquired <= 0:
        raise RuntimeError("Insufficient ask depth for paper order")
    return spent / acquired


def _walk_sell(bids: list[dict], base_quantity: float) -> float:
    remaining = base_quantity
    sold = 0.0
    proceeds = 0.0
    for level in bids:
        price, quantity = float(level["price"]), float(level["qty"])
        take_quantity = min(remaining, quantity)
        sold += take_quantity
        proceeds += take_quantity * price
        remaining -= take_quantity
        if remaining <= 1e-12:
            break
    if remaining > 1e-9 or sold <= 0:
        raise RuntimeError("Insufficient bid depth for paper order")
    return proceeds / sold


def analyze_book(result: dict, quote_amount: float = TRADE_EUR) -> dict:
    bids = result.get("bids") or []
    asks = result.get("asks") or []
    if not bids or not asks:
        raise RuntimeError("Empty Kraken pre-trade book")
    best_bid = float(bids[0]["price"])
    best_ask = float(asks[0]["price"])
    if best_bid <= 0 or best_ask <= best_bid:
        raise RuntimeError("Invalid Kraken bid/ask")
    mid = (best_bid + best_ask) / 2
    spread_pct = (best_ask - best_bid) / mid * 100
    bid_depth_eur = sum(float(level["price"]) * float(level["qty"]) for level in bids)
    ask_depth_eur = sum(float(level["price"]) * float(level["qty"]) for level in asks)
    buy_vwap = _walk_buy(asks, quote_amount)
    base_quantity = quote_amount / mid
    sell_vwap = _walk_sell(bids, base_quantity)
    buy_price = buy_vwap * (1 + LATENCY_BUFFER)
    sell_price = sell_vwap * (1 - LATENCY_BUFFER)
    buy_impact_pct = (buy_price / mid - 1) * 100
    sell_impact_pct = (1 - sell_price / mid) * 100
    minimum_depth = quote_amount * MIN_BOOK_DEPTH_MULTIPLE
    book_ok = (
        spread_pct <= MAX_SPREAD_PCT
        and bid_depth_eur >= minimum_depth
        and ask_depth_eur >= minimum_depth
        and buy_impact_pct <= MAX_EXECUTION_IMPACT_PCT
        and sell_impact_pct <= MAX_EXECUTION_IMPACT_PCT
    )
    if spread_pct > MAX_SPREAD_PCT:
        reason = "SPREAD"
    elif min(bid_depth_eur, ask_depth_eur) < minimum_depth:
        reason = "DEPTH"
    elif max(buy_impact_pct, sell_impact_pct) > MAX_EXECUTION_IMPACT_PCT:
        reason = "IMPACT"
    else:
        reason = "OK"
    return {
        "book_ok": book_ok,
        "book_reason": reason,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mark_price": mid,
        "spread_pct": spread_pct,
        "bid_depth_eur": bid_depth_eur,
        "ask_depth_eur": ask_depth_eur,
        "buy_price": buy_price,
        "sell_price": sell_price,
        "buy_impact_pct": buy_impact_pct,
        "sell_impact_pct": sell_impact_pct,
    }


def get_book_metrics(symbol: str) -> dict:
    response = requests.get(
        "https://api.kraken.com/0/public/PreTrade",
        params={"symbol": f"{symbol}/EUR"},
        timeout=20,
        headers={"Accept": "application/json", "User-Agent": "ATLAS-Paper-Bot/2.0"},
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("error"):
        raise RuntimeError(f"Kraken PreTrade error: {payload['error']}")
    return analyze_book(payload["result"])


def scout_quality_score(volume_eur: float, book: dict) -> float:
    """Comparable 0-100 execution-quality score for the scout ranking."""
    if not book.get("book_ok"):
        return 0.0
    volume_score = min(35.0, max(0.0, math.log10(max(volume_eur, 1.0) / MIN_VOLUME_EUR_24H) * 18.0 + 15.0))
    spread_score = max(0.0, 25.0 * (1.0 - float(book.get("spread_pct", MAX_SPREAD_PCT)) / MAX_SPREAD_PCT))
    depth = min(float(book.get("bid_depth_eur", 0.0)), float(book.get("ask_depth_eur", 0.0)))
    depth_score = min(25.0, depth / (TRADE_EUR * MIN_BOOK_DEPTH_MULTIPLE) * 8.0)
    impact = max(float(book.get("buy_impact_pct", 0.0)), float(book.get("sell_impact_pct", 0.0)))
    impact_score = max(0.0, 15.0 * (1.0 - impact / MAX_EXECUTION_IMPACT_PCT))
    return round(min(100.0, volume_score + spread_score + depth_score + impact_score), 2)


def run_market_scout(aggregate_positions: dict) -> tuple[dict, dict, dict, list[dict]]:
    """Agent 1: inspect every eligible Kraken/EUR market and rank a shortlist.

    Asset discovery and 24h ticker filtering cover the full online EUR universe.
    Order-book checks run concurrently to keep the single GitHub job inexpensive.
    Open positions are always retained for management, even outside the shortlist.
    """
    pairs = market_api.discover_eur_pairs()
    ticker = market_api.ticker_quote_volumes(pairs)
    candidates = {
        symbol: {
            "pair": data["pair"],
            "last": data["last"],
            "quote_volume_eur": data["quote_volume_eur"],
        }
        for symbol, data in ticker.items()
        if data["quote_volume_eur"] >= MIN_VOLUME_EUR_24H
    }
    volume_eligible_count = len(candidates)
    for symbol, position in aggregate_positions.items():
        pair = position.get("pair") or pairs.get(symbol)
        if pair:
            candidates.setdefault(symbol, {
                "pair": pair,
                "last": ticker.get(symbol, {}).get("last", position.get("entry_price", 0.0)),
                "quote_volume_eur": ticker.get(symbol, {}).get("quote_volume_eur", 0.0),
            })

    books = {}
    with ThreadPoolExecutor(max_workers=SCOUT_BOOK_WORKERS) as pool:
        futures = {pool.submit(get_book_metrics, symbol): symbol for symbol in candidates}
        for future in as_completed(futures):
            symbol = futures[future]
            try:
                books[symbol] = future.result()
            except Exception as exc:
                books[symbol] = {
                    "book_ok": False,
                    "book_reason": "BOOK_UNAVAILABLE",
                    "book_error": str(exc),
                }
                log_event(STRATEGIES[0], "BOOK_ERROR", f"{symbol} book unavailable", {"error": str(exc)})

    rows = []
    for symbol, info in candidates.items():
        book = books[symbol]
        volume_ok = info["quote_volume_eur"] >= MIN_VOLUME_EUR_24H
        tradeable = volume_ok and book.get("book_ok", False)
        reason = "OK" if tradeable else ("VOLUME" if not volume_ok else book.get("book_reason", "BOOK_UNAVAILABLE"))
        rows.append({
            "symbol": symbol,
            "pair": info["pair"],
            "price": book.get("mark_price", info.get("last", 0.0)),
            "volume_eur_24h": info["quote_volume_eur"],
            "tradeable": tradeable,
            "reason": reason,
            "scout_score": scout_quality_score(info["quote_volume_eur"], book),
            "spread_pct": book.get("spread_pct"),
            "bid_depth_eur": book.get("bid_depth_eur"),
            "ask_depth_eur": book.get("ask_depth_eur"),
            "buy_impact_pct": book.get("buy_impact_pct"),
            "sell_impact_pct": book.get("sell_impact_pct"),
        })
    rows.sort(key=lambda row: (row["tradeable"], row["scout_score"], row["volume_eur_24h"]), reverse=True)
    shortlist_rows = [row for row in rows if row["tradeable"]][:SCOUT_SHORTLIST_SIZE]
    shortlist = {
        row["symbol"]: {
            "pair": row["pair"],
            "quote_volume_eur": row["volume_eur_24h"],
        }
        for row in shortlist_rows
    }
    for symbol, position in aggregate_positions.items():
        if symbol in candidates:
            shortlist.setdefault(symbol, {
                "pair": candidates[symbol]["pair"],
                "quote_volume_eur": candidates[symbol]["quote_volume_eur"],
            })
    report = {
        "agent": "ATLAS AI Market Scout",
        "eur_pairs_discovered": len(pairs),
        "tickers_analyzed": len(ticker),
        "volume_eligible": volume_eligible_count,
        "managed_outside_filter": max(0, len(candidates) - volume_eligible_count),
        "execution_tradeable": sum(1 for row in rows if row["tradeable"]),
        "shortlist_size": len(shortlist_rows),
        "shortlist": [
            {"symbol": row["symbol"], "score": row["scout_score"], "reason": "EXECUTION_OK"}
            for row in shortlist_rows
        ],
        "handoff_to": "ATLAS AI Portfolio Trader",
    }
    return shortlist, books, report, rows


def sma(values: list[float], length: int) -> float | None:
    return sum(values[-length:]) / length if len(values) >= length else None


def ema(values: list[float], length: int) -> float | None:
    if len(values) < length:
        return None
    alpha = 2.0 / (length + 1)
    value = sum(values[:length]) / length
    for current in values[length:]:
        value = current * alpha + value * (1 - alpha)
    return value


def rsi(values: list[float], length: int = 14) -> float | None:
    if len(values) < length + 1:
        return None
    changes = [values[i] - values[i - 1] for i in range(len(values) - length, len(values))]
    gains = sum(max(change, 0.0) for change in changes) / length
    losses = sum(max(-change, 0.0) for change in changes) / length
    if losses == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + gains / losses)


def atr(candles: list[dict], length: int = 14) -> float | None:
    if len(candles) < length + 1:
        return None
    ranges = []
    for index in range(len(candles) - length, len(candles)):
        current, previous = candles[index], candles[index - 1]
        ranges.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"]),
        ))
    return sum(ranges) / length


def adx(candles: list[dict], length: int = 14) -> float:
    return float(market_api.adx(candles, length) or 0.0)


def common_indicators(candles: list[dict]) -> dict:
    closes = [row["close"] for row in candles]
    close = closes[-1]
    avg20 = sma(closes, 20)
    std20 = statistics.pstdev(closes[-20:]) if len(closes) >= 20 else 0.0
    current_atr = atr(candles) or 0.0
    macd_line = (ema(closes, 12) or close) - (ema(closes, 26) or close)
    macd_series = []
    if len(closes) >= 35:
        for end in range(26, len(closes) + 1):
            sample = closes[:end]
            macd_series.append((ema(sample, 12) or sample[-1]) - (ema(sample, 26) or sample[-1]))
    signal_line = ema(macd_series, 9) if macd_series else 0.0
    return {
        "close": close,
        "high": candles[-1]["high"],
        "low": candles[-1]["low"],
        "candle_ts": candles[-1]["ts"],
        "sma20": avg20,
        "sma50": sma(closes, 50),
        "sma100": sma(closes, 100),
        "sma200": sma(closes, 200),
        "slope200": ((sma(closes, 200) / sma(closes[:-1], 200)) - 1) * 100 if len(closes) >= 201 else 0.0,
        "ema20": ema(closes, 20),
        "ema50": ema(closes, 50),
        "rsi": rsi(closes) or 50.0,
        "atr": current_atr,
        "atr_pct": current_atr / close * 100 if close else 0.0,
        "adx": adx(candles),
        "roc3": (close / closes[-4] - 1) * 100 if len(closes) >= 4 else 0.0,
        "roc12": (close / closes[-13] - 1) * 100 if len(closes) >= 13 else 0.0,
        "upper20": avg20 + 2 * std20 if avg20 is not None else close,
        "lower20": avg20 - 2 * std20 if avg20 is not None else close,
        "macd": macd_line,
        "macd_signal": signal_line or 0.0,
        "high20": max(row["high"] for row in candles[-21:-1]),
        "high40": max(row["high"] for row in candles[-41:-1]),
        "low10": min(row["low"] for row in candles[-11:-1]),
    }


def evaluate(strategy: Strategy, candles: list[dict]) -> dict:
    signal = common_indicators(candles)
    close = signal["close"]
    family = strategy.family
    entry = False
    score = 0.0

    if family == "breakout_strict":
        entry = close > signal["sma200"] and signal["slope200"] >= 0 and signal["adx"] >= 18 and signal["atr_pct"] >= 1 and close > signal["high40"]
        score = (close / signal["high40"] - 1) * 100
    elif family == "breakout_fast":
        entry = close > signal["sma200"] and signal["slope200"] >= 0 and signal["adx"] >= 15 and signal["atr_pct"] >= 0.7 and close > signal["high20"]
        score = (close / signal["high20"] - 1) * 100
    elif family == "donchian":
        entry = close > signal["sma100"] and signal["adx"] >= 12 and close > signal["high20"]
        score = (close / signal["high20"] - 1) * 100
    elif family == "ema":
        entry = close > signal["sma200"] and signal["slope200"] >= 0 and signal["ema20"] > signal["ema50"] and close > signal["ema20"] and signal["adx"] >= 14
        score = (signal["ema20"] / signal["ema50"] - 1) * 100
    elif family == "macd":
        entry = close > signal["sma200"] and signal["slope200"] >= 0 and signal["ema20"] > signal["ema50"] and signal["macd"] > signal["macd_signal"] and 50 <= signal["rsi"] <= 72
        score = signal["macd"] - signal["macd_signal"]
    elif family == "momentum":
        entry = close > signal["sma200"] and signal["slope200"] >= 0 and signal["ema20"] > signal["ema50"] and signal["roc12"] > 1.5 and signal["rsi"] < 75
        score = signal["roc12"]
    elif family == "pullback":
        entry = close > signal["sma100"] and 38 <= signal["rsi"] <= 52 and close <= signal["ema20"] * 1.01
        score = 52 - signal["rsi"]
    elif family == "bollinger_breakout":
        entry = close > signal["upper20"] and signal["adx"] >= 12 and signal["rsi"] < 80
        score = (close / signal["upper20"] - 1) * 100
    elif family == "mean_reversion":
        entry = close > signal["sma200"] and signal["slope200"] >= 0 and close < signal["lower20"] and signal["rsi"] < 38
        score = 42 - signal["rsi"]
    elif family == "sprint":
        # Ranking happens across the universe; two strongest are selected even
        # in a weak market so the execution lifecycle is continuously tested.
        entry = True
        score = signal["roc3"]

    signal["entry_ok"] = bool(entry)
    signal["score"] = float(score)
    return signal


def learn_ai_weights(states: dict[str, dict]) -> dict[str, float]:
    """Build bounded online weights from closed PAPER trades only.

    A beta prior prevents a strategy with one lucky trade from dominating the
    agent.  Until enough trades exist every peer stays close to weight 1.0.
    """
    weights = {}
    for strategy_id in AI_PEER_IDS:
        trades = states.get(strategy_id, {}).get("trades", [])
        sample_count = len(trades)
        wins = sum(1 for trade in trades if float(trade.get("pnl", 0.0)) > 0)
        posterior_win_rate = (wins + 2.0) / (sample_count + 4.0)
        average_return = (
            sum(float(trade.get("pnl", 0.0)) / TRADE_EUR for trade in trades) / sample_count
            if sample_count else 0.0
        )
        evidence = min(sample_count / 20.0, 1.0)
        learned_edge = (posterior_win_rate - 0.5) * 1.2 + max(-0.25, min(0.25, average_return * 4.0))
        weights[strategy_id] = round(max(0.65, min(1.35, 1.0 + evidence * learned_edge)), 4)
    return weights


def evaluate_ai(candles: list[dict], peer_weights: dict[str, float]) -> dict:
    """Explainable adaptive ensemble; no external model or paid API is used."""
    signal = common_indicators(candles)
    close = signal["close"]
    votes = {
        "baseline_breakout": close > signal["sma200"] and signal["slope200"] >= 0 and signal["adx"] >= 18 and signal["atr_pct"] >= 1 and close > signal["high40"],
        "fast_breakout": close > signal["sma200"] and signal["slope200"] >= 0 and signal["adx"] >= 15 and signal["atr_pct"] >= 0.7 and close > signal["high20"],
        "donchian_trend": close > signal["sma100"] and signal["adx"] >= 12 and close > signal["high20"],
        "ema_trend": close > signal["sma200"] and signal["slope200"] >= 0 and signal["ema20"] > signal["ema50"] and close > signal["ema20"] and signal["adx"] >= 14,
        "macd_trend": close > signal["sma200"] and signal["slope200"] >= 0 and signal["ema20"] > signal["ema50"] and signal["macd"] > signal["macd_signal"] and 50 <= signal["rsi"] <= 72,
        "momentum_12": close > signal["sma200"] and signal["slope200"] >= 0 and signal["ema20"] > signal["ema50"] and signal["roc12"] > 1.5 and signal["rsi"] < 75,
        "rsi_pullback": close > signal["sma100"] and 38 <= signal["rsi"] <= 52 and close <= signal["ema20"] * 1.01,
        "bollinger_breakout": close > signal["upper20"] and signal["adx"] >= 12 and signal["rsi"] < 80,
        "mean_reversion": close > signal["sma200"] and signal["slope200"] >= 0 and close < signal["lower20"] and signal["rsi"] < 38,
    }

    if close < signal["sma100"] and signal["ema20"] < signal["ema50"]:
        regime = "RISK_OFF"
        active_models = ("ema_trend", "macd_trend", "momentum_12")
        threshold, minimum_votes = 1.0, 3
    elif signal["adx"] >= 18 and signal["ema20"] > signal["ema50"]:
        regime = "TREND"
        active_models = ("baseline_breakout", "ema_trend", "macd_trend", "momentum_12")
        threshold, minimum_votes = 0.55, 2
    elif signal["adx"] < 15:
        regime = "RANGE"
        active_models = ("rsi_pullback", "mean_reversion")
        threshold, minimum_votes = 0.55, 2
    else:
        regime = "TRANSITION"
        active_models = ("ema_trend", "macd_trend", "momentum_12", "rsi_pullback")
        threshold, minimum_votes = 0.55, 2

    total_weight = sum(peer_weights.get(model, 1.0) for model in active_models)
    positive_models = [model for model in active_models if votes.get(model, False)]
    positive_weight = sum(peer_weights.get(model, 1.0) for model in positive_models)
    confidence = positive_weight / total_weight if total_weight else 0.0
    entry = (
        regime != "RISK_OFF"
        and len(positive_models) >= minimum_votes
        and confidence >= threshold
        and signal["rsi"] < 82
    )
    signal.update({
        "entry_ok": bool(entry),
        "score": float(confidence * 100 + max(-5.0, min(5.0, signal["roc12"]))),
        "ai_confidence": round(confidence, 4),
        "ai_regime": regime,
        "ai_votes": positive_models,
        "ai_models_considered": list(active_models),
        "ai_model_weights": peer_weights,
        "ai_threshold": threshold,
    })
    return signal


def exit_reason(strategy: Strategy, position: dict, signal: dict) -> str | None:
    close = signal["close"]
    if close <= position.get("trailing_stop", 0.0):
        return "ATR_TRAILING_STOP"
    if close <= position["entry_price"] * 0.94:
        return "HARD_STOP_6PCT"
    if strategy.family == "sprint":
        entry_time = datetime.fromisoformat(position["entry_ts"].replace("Z", "+00:00"))
        if (datetime.now(timezone.utc) - entry_time).total_seconds() >= 8 * 60:
            return "NEXT_CYCLE_EXIT"
    if strategy.max_hold and position.get("holding_cycles", 0) >= strategy.max_hold:
        return "TIME_EXIT"
    if strategy.family in {"breakout_strict", "breakout_fast", "donchian", "bollinger_breakout"} and close < signal["low10"]:
        return "DONCHIAN_10_EXIT"
    if strategy.family == "ema" and signal["ema20"] < signal["ema50"]:
        return "EMA_CROSS_DOWN"
    if strategy.family == "macd" and signal["macd"] < signal["macd_signal"]:
        return "MACD_CROSS_DOWN"
    if strategy.family == "momentum" and signal["roc12"] <= 0:
        return "MOMENTUM_LOST"
    if strategy.family == "pullback" and signal["rsi"] >= 68:
        return "RSI_TARGET"
    if strategy.family == "mean_reversion" and close >= signal["sma20"]:
        return "MEAN_REACHED"
    if strategy.family == "ai_ensemble":
        if signal.get("ai_regime") == "RISK_OFF":
            return "AI_RISK_OFF"
        if position.get("holding_cycles", 0) >= 2 and signal.get("ai_confidence", 0.0) < 0.30:
            return "AI_CONFIDENCE_LOST"
    return None


def buy(strategy: Strategy, state: dict, symbol: str, signal: dict) -> None:
    if symbol in state["positions"] or len(state["positions"]) >= MAX_POSITIONS:
        return
    notional = min(TRADE_EUR, max(0.0, state["cash"] / (1 + FEE)))
    if notional < 5:
        return
    entry = signal.get("buy_price", signal["close"] * (1 + SLIPPAGE))
    fee = notional * FEE
    quantity = notional / entry
    state["cash"] -= notional + fee
    state["positions"][symbol] = {
        "symbol": symbol,
        "pair": signal.get("pair"),
        "qty": quantity,
        "entry_price": entry,
        "entry_notional": notional,
        "entry_fee": fee,
        "cost_total": notional + fee,
        "entry_ts": now_iso(),
        "entry_candle_ts": signal["candle_ts"],
        "high_water": signal["high"],
        "trailing_stop": signal["high"] - strategy.atr_mult * signal["atr"],
        "holding_cycles": 0,
    }
    if strategy.family == "ai_ensemble":
        state["positions"][symbol]["agent_entry"] = {
            "confidence": signal.get("ai_confidence", 0.0),
            "regime": signal.get("ai_regime"),
            "votes": signal.get("ai_votes", []),
        }
    log_event(strategy, "BUY", f"{symbol} PAPER BUY", {"entry": entry, "notional": notional, "fee": fee})


def sell(strategy: Strategy, state: dict, symbol: str, signal: dict, reason: str) -> None:
    position = state["positions"][symbol]
    exit_price = signal.get("sell_price", signal["close"] * (1 - SLIPPAGE))
    gross = position["qty"] * exit_price
    fee = gross * FEE
    net = gross - fee
    pnl = net - position["cost_total"]
    state["cash"] += net
    trade = {
        "symbol": symbol,
        "entry_ts": position["entry_ts"],
        "exit_ts": now_iso(),
        "entry_price": position["entry_price"],
        "exit_price": exit_price,
        "qty": position["qty"],
        "pnl": pnl,
        "reason": reason,
        "fees": position["entry_fee"] + fee,
    }
    if position.get("agent_entry"):
        trade["agent_entry"] = position["agent_entry"]
    state["trades"].append(trade)
    del state["positions"][symbol]
    log_event(strategy, "SELL", f"{symbol} PAPER SELL: {reason}", trade)


def mark_equity(state: dict, market: dict) -> tuple[float, float]:
    equity = state["cash"]
    for symbol, position in state["positions"].items():
        signal = market.get(symbol, {})
        # Report the cash that would remain after an immediate paper exit,
        # including sell-side execution and taker fee.  Mid-price equity was
        # overstating open-position performance.
        price = signal.get(
            "sell_price",
            signal.get("mark_price", signal.get("close", position["entry_price"])) * (1 - SLIPPAGE),
        )
        equity += position["qty"] * price * (1 - FEE)
    state["max_equity"] = max(float(state.get("max_equity", equity)), equity)
    drawdown = (state["max_equity"] - equity) / state["max_equity"] * 100 if state["max_equity"] else 0.0
    state["max_drawdown_pct"] = max(float(state.get("max_drawdown_pct", 0.0)), drawdown)
    return equity, drawdown


def run_strategy(strategy: Strategy, state: dict, market: dict) -> dict:
    for symbol in list(state["positions"]):
        signal = market.get(symbol)
        if not signal:
            continue
        position = state["positions"][symbol]
        position["holding_cycles"] = int(position.get("holding_cycles", 0)) + 1
        position["high_water"] = max(position.get("high_water", signal["high"]), signal["high"])
        position["trailing_stop"] = max(
            position.get("trailing_stop", 0.0),
            position["high_water"] - strategy.atr_mult * signal["atr"],
        )
        reason = exit_reason(strategy, position, signal)
        if reason:
            sell(strategy, state, symbol, signal, reason)

    equity, _ = mark_equity(state, market)
    if equity <= INITIAL_CAPITAL * (1 - RISK_STOP):
        state["stopped"] = True

    if strategy.active and not state["stopped"]:
        candidates = [
            (symbol, signal) for symbol, signal in market.items()
            if signal["entry_ok"] and state["last_signals"].get(symbol) != signal["candle_ts"]
        ]
        candidates.sort(key=lambda item: (item[1]["score"], item[1].get("quote_volume_eur", 0.0)), reverse=True)
        for symbol, signal in candidates:
            buy(strategy, state, symbol, signal)

    state["last_signals"] = {symbol: signal["candle_ts"] for symbol, signal in market.items()}
    state["cycles"] = int(state.get("cycles", 0)) + 1
    state["last_cycle"] = now_iso()
    equity, drawdown = mark_equity(state, market)
    save_state(strategy, state)

    wins = sum(1 for trade in state["trades"] if trade["pnl"] > 0)
    realized = sum(trade["pnl"] for trade in state["trades"])
    if not strategy.active:
        strategy_status = "RETIRING" if state["positions"] else "RETIRED"
    else:
        strategy_status = "STOP_RISK" if state["stopped"] else "ACTIVE"
    summary = {
        "id": strategy.id,
        "name": strategy.name,
        "description": strategy.description,
        "interval_minutes": strategy.interval,
        "status": strategy_status,
        "active": strategy.active,
        "retired_reason": strategy.retired_reason or None,
        "initial_capital": INITIAL_CAPITAL,
        "trade_size": TRADE_EUR,
        "cash": state["cash"],
        "equity": equity,
        "realized_pnl": realized,
        "open_positions": len(state["positions"]),
        "closed_trades": len(state["trades"]),
        "win_rate": wins / len(state["trades"]) * 100 if state["trades"] else 0.0,
        "max_drawdown_pct": state["max_drawdown_pct"],
        "cycles": state["cycles"],
        "passes": sum(1 for signal in market.values() if signal["entry_ok"]) if strategy.active else 0,
        "positions": [
            {"symbol": symbol, "entry_price": pos["entry_price"], "qty": pos["qty"], "entry_ts": pos["entry_ts"]}
            for symbol, pos in state["positions"].items()
        ],
        "trades": state["trades"][-10:][::-1],
    }
    if strategy.family == "ai_ensemble":
        ranked = sorted(
            market.items(),
            key=lambda item: item[1].get("ai_confidence", 0.0),
            reverse=True,
        )
        top_decisions = [
            {
                "symbol": symbol,
                "confidence": signal.get("ai_confidence", 0.0),
                "regime": signal.get("ai_regime", "UNKNOWN"),
                "votes": signal.get("ai_votes", []),
                "decision": "ENTER" if signal.get("entry_ok") else "WAIT",
            }
            for symbol, signal in ranked[:5]
        ]
        model_weights = next(
            (signal.get("ai_model_weights", {}) for signal in market.values()),
            {},
        )
        summary["agent"] = {
            "type": "adaptive_explainable_ensemble_v1",
            "learning_source": "closed_paper_trades_only",
            "external_api": False,
            "model_weights": model_weights,
            "top_decisions": top_decisions,
        }
    return summary


def render_status(summaries: list[dict]) -> None:
    lines = [
        "# ATLAS — laboratorio PAPER netto dei costi",
        "",
        f"Aggiornato: {now_iso()}",
        "",
        "Solo i modelli attivi usano un conto isolato da **€1.000**, size **€100**, massimo 2 posizioni. I modelli pensionati restano visibili come evidenza.",
        "",
        "| Strategia | TF | Cicli | Pos | Chiusi | Equity | PnL | DD |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in summaries:
        lines.append(
            f"| {item['name']} | {item['interval_minutes']}m | {item['cycles']} | "
            f"{item['open_positions']} | {item['closed_trades']} | €{item['equity']:.2f} | "
            f"€{item['realized_pnl']:+.2f} | {item['max_drawdown_pct']:.2f}% |"
        )
    lines += ["", "PAPER ONLY — nessun ordine reale e nessuna API privata."]
    STATUS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def include_managed_positions(selected: list[str], positions: dict, universe: dict) -> list[str]:
    """Keep every open position observable even when it drops out of a rank slice."""
    result = list(selected)
    for symbol in positions:
        if symbol in universe and symbol not in result:
            result.append(symbol)
    return result


def main() -> None:
    states = {strategy.id: load_state(strategy) for strategy in STRATEGIES}
    ai_weights = learn_ai_weights(states)
    aggregate_positions = {}
    for state in states.values():
        aggregate_positions.update(state.get("positions", {}))
    market_api.MIN_QUOTE_VOLUME_EUR = MIN_VOLUME_EUR_24H
    universe, books, scout_report, scout_rows = run_market_scout(aggregate_positions)
    ranked_symbols = list(universe)

    candles_by_interval: dict[int, dict[str, list[dict]]] = {}
    for interval in sorted({strategy.interval for strategy in STRATEGIES}):
        max_universe = max(strategy.universe_size for strategy in STRATEGIES if strategy.interval == interval)
        interval_symbols = list(ranked_symbols[:max_universe])
        for strategy in (item for item in STRATEGIES if item.interval == interval):
            interval_symbols = include_managed_positions(
                interval_symbols,
                states[strategy.id].get("positions", {}),
                universe,
            )
        candles_by_interval[interval] = {}
        market_api.INTERVAL = interval
        for symbol in interval_symbols:
            info = universe[symbol]
            try:
                candles_by_interval[interval][symbol] = market_api.get_ohlc(info["pair"])
            except Exception as exc:
                log_event(STRATEGIES[0], "SCAN_ERROR", f"{symbol} {interval}m scan failed", {"error": str(exc)})

    summaries = []
    baseline_market = {}
    for strategy in STRATEGIES:
        profile_market = {}
        symbols = include_managed_positions(
            ranked_symbols[:strategy.universe_size],
            states[strategy.id].get("positions", {}),
            universe,
        )
        for symbol in symbols:
            candles = candles_by_interval.get(strategy.interval, {}).get(symbol)
            if not candles:
                continue
            signal = (
                evaluate_ai(candles, ai_weights)
                if strategy.family == "ai_ensemble"
                else evaluate(strategy, candles)
            )
            signal["pair"] = universe[symbol]["pair"]
            signal["quote_volume_eur"] = universe[symbol].get("quote_volume_eur", 0.0)
            signal.update(books.get(symbol, {"book_ok": False, "book_reason": "BOOK_UNAVAILABLE"}))
            signal["technical_entry_ok"] = signal["entry_ok"]
            signal["volume_ok"] = signal["quote_volume_eur"] >= MIN_VOLUME_EUR_24H
            signal["liquidity_ok"] = signal["volume_ok"] and signal.get("book_ok", False)
            signal["estimated_roundtrip_cost_pct"] = (
                FEE * 2 * 100
                + float(signal.get("buy_impact_pct", 0.0))
                + float(signal.get("sell_impact_pct", 0.0))
            )
            signal["required_edge_pct"] = signal["estimated_roundtrip_cost_pct"] * MIN_EDGE_COST_MULTIPLE
            signal["cost_edge_ok"] = signal["atr_pct"] >= signal["required_edge_pct"]
            if not signal["volume_ok"]:
                signal["liquidity_reason"] = "VOLUME"
            else:
                signal["liquidity_reason"] = signal.get("book_reason", "BOOK_UNAVAILABLE")
            signal["entry_ok"] = signal["technical_entry_ok"] and signal["liquidity_ok"] and signal["cost_edge_ok"]
            if signal["technical_entry_ok"] and signal["liquidity_ok"] and not signal["cost_edge_ok"]:
                signal["entry_block_reason"] = "EDGE_BELOW_COST"
            profile_market[symbol] = signal
        summary = run_strategy(strategy, states[strategy.id], profile_market)
        summaries.append(summary)
        if strategy.id == "baseline_breakout":
            baseline_market = profile_market

    market_rows = []
    for row in scout_rows:
        signal = baseline_market.get(row["symbol"], {})
        market_rows.append({
            "symbol": row["symbol"],
            "price": row["price"],
            "volume_eur_24h": row["volume_eur_24h"],
            "slope_pct": signal.get("slope200"),
            "adx": signal.get("adx"),
            "atr_pct": signal.get("atr_pct"),
            "gate": "PASS" if signal.get("entry_ok") else "WAIT",
            "technical_gate": "PASS" if signal.get("technical_entry_ok") else "WAIT",
            "cost_edge": "PASS" if signal.get("cost_edge_ok") else "WAIT",
            "estimated_roundtrip_cost_pct": signal.get("estimated_roundtrip_cost_pct"),
            "required_edge_pct": signal.get("required_edge_pct"),
            "entry_block_reason": signal.get("entry_block_reason"),
            "liquidity": "TRADEABLE" if row["tradeable"] else "BLOCKED",
            "liquidity_reason": row["reason"],
            "scout_score": row["scout_score"],
            "shortlisted": row["symbol"] in universe and row["tradeable"],
            "spread_pct": row["spread_pct"],
            "bid_depth_eur": row["bid_depth_eur"],
            "ask_depth_eur": row["ask_depth_eur"],
            "buy_impact_pct": row["buy_impact_pct"],
            "sell_impact_pct": row["sell_impact_pct"],
        })

    payload = {
        "generated_at": now_iso(),
        "mode": "PAPER",
        "paper_only": True,
        "account_capital": INITIAL_CAPITAL,
        "trade_size": TRADE_EUR,
        "max_positions": MAX_POSITIONS,
        "strategy_count": len(summaries),
        "active_strategy_count": sum(1 for strategy in STRATEGIES if strategy.active),
        "active_capital": sum(INITIAL_CAPITAL for strategy in STRATEGIES if strategy.active),
        "test_plan_id": TEST_PLAN_ID,
        "ai_pipeline": {
            "scout": scout_report,
            "trader": "ATLAS AI Portfolio Trader",
            "handoff": "ranked execution-safe shortlist",
            "real_orders": False,
        },
        "execution_policy": {
            "taker_fee_pct_per_side": FEE * 100,
            "minimum_edge_cost_multiple": MIN_EDGE_COST_MULTIPLE,
            "min_volume_eur_24h": MIN_VOLUME_EUR_24H,
            "max_spread_pct": MAX_SPREAD_PCT,
            "max_execution_impact_pct": MAX_EXECUTION_IMPACT_PCT,
            "min_book_depth_multiple": MIN_BOOK_DEPTH_MULTIPLE,
            "latency_buffer_pct": LATENCY_BUFFER * 100,
            "source": "Kraken public PreTrade top-10 book",
        },
        "strategies": summaries,
        "market": market_rows,
    }
    SUMMARY_FILE.parent.mkdir(parents=True, exist_ok=True)
    SUMMARY_FILE.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    render_status(summaries)
    log_event(
        STRATEGIES[0],
        "MULTI_CYCLE",
        "Ten strategies plus adaptive AI agent PAPER cycle completed",
        {"strategies": len(summaries), "ai_agents": 2, "scout": scout_report},
    )


if __name__ == "__main__":
    main()

