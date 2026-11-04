"""Independent €200 S&P 500 UCITS ETF demo sleeve for ATLAS.

The instrument is provisional until a real broker and its fees are verified.
This module contains no authenticated broker API and cannot place real orders.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path

import requests

from atlas_storage import atomic_write_text


SYMBOL = "SP5A.MI"
TICKER = "SP5A"
ISIN = "IE000XZSV718"
NAME = "State Street SPDR S&P 500 UCITS ETF (Acc)"
DATA_URL = f"https://query1.finance.yahoo.com/v8/finance/chart/{SYMBOL}"
STATE_FILE = Path("sp500_demo/state.json")
DASHBOARD_FILE = Path("dashboard/sp500.json")

INITIAL_CAPITAL = 200.0
RISK_PER_TRADE_EUR = 2.0
MAX_EXPOSURE_PCT = 0.35
COMMISSION_PER_ORDER_EUR = 1.0
ROUND_TRIP_COMMISSION_EUR = COMMISSION_PER_ORDER_EUR * 2
HALF_SPREAD_PCT = 0.0005
ATR_MULTIPLIER = 2.0
HARD_STOP_PCT = 0.05
BROKER_VERIFIED = False
REAL_TRADING_ENABLED = False
TEST_PLAN_ID = "sp500-cost-audit-trailing-fix-v2-2026-11"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def blank_state() -> dict:
    return {
        "version": "sp500-demo-v2-cost-audit",
        "test_plan_id": TEST_PLAN_ID,
        "mode": "DEMO_ONLY",
        "started_at": now_iso(),
        "initial_capital": INITIAL_CAPITAL,
        "cash": INITIAL_CAPITAL,
        "position": None,
        "trades": [],
        "cycles": 0,
        "last_candle_ts": None,
        "max_equity": INITIAL_CAPITAL,
        "max_drawdown_pct": 0.0,
    }


def load_state() -> dict:
    if not STATE_FILE.exists():
        return blank_state()
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    state["version"] = "sp500-demo-v2-cost-audit"
    state["test_plan_id"] = TEST_PLAN_ID
    state["mode"] = "DEMO_ONLY"
    state["initial_capital"] = INITIAL_CAPITAL
    state.setdefault("cash", INITIAL_CAPITAL)
    state.setdefault("position", None)
    state.setdefault("trades", [])
    state.setdefault("cycles", 0)
    state.setdefault("last_candle_ts", None)
    state.setdefault("max_equity", INITIAL_CAPITAL)
    state.setdefault("max_drawdown_pct", 0.0)
    return state


def fetch_daily_bars() -> list[dict]:
    response = requests.get(
        DATA_URL,
        params={"range": "5y", "interval": "1d", "events": "history"},
        headers={"Accept": "application/json", "User-Agent": "ATLAS-SP500-Demo/1.0"},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    error = payload.get("chart", {}).get("error")
    results = payload.get("chart", {}).get("result") or []
    if error or not results:
        raise RuntimeError(f"SP5A market data unavailable: {error}")
    result = results[0]
    quote = result["indicators"]["quote"][0]
    bars = []
    for index, ts in enumerate(result.get("timestamp") or []):
        values = {
            "open": quote["open"][index],
            "high": quote["high"][index],
            "low": quote["low"][index],
            "close": quote["close"][index],
            "volume": quote["volume"][index],
        }
        if any(values[key] is None for key in ("open", "high", "low", "close")):
            continue
        bars.append({"ts": int(ts), **{key: float(value or 0.0) for key, value in values.items()}})
    if len(bars) < 220:
        raise RuntimeError(f"Insufficient SP5A daily history: {len(bars)} bars")
    return bars


def sma(values: list[float], length: int) -> float:
    return sum(values[-length:]) / length


def atr(bars: list[dict], length: int = 14) -> float:
    ranges = []
    for index in range(len(bars) - length, len(bars)):
        current, previous = bars[index], bars[index - 1]
        ranges.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"]),
        ))
    return sum(ranges) / length


def rsi(values: list[float], length: int = 14) -> float:
    changes = [values[index] - values[index - 1] for index in range(len(values) - length, len(values))]
    gains = sum(max(change, 0.0) for change in changes) / length
    losses = sum(max(-change, 0.0) for change in changes) / length
    if losses == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + gains / losses)


def analyze(bars: list[dict]) -> dict:
    closes = [bar["close"] for bar in bars]
    close = closes[-1]
    current_atr = atr(bars)
    avg20, avg50, avg200 = sma(closes, 20), sma(closes, 50), sma(closes, 200)
    current_rsi = rsi(closes)
    high10 = max(bar["high"] for bar in bars[-11:-1])
    previous_sma20 = sum(closes[-21:-1]) / 20
    trend_reentry = close > avg20 and closes[-2] <= previous_sma20
    risk_on = close > avg200 and avg50 > avg200
    breakout = close > high10
    entry_ok = risk_on and 45 <= current_rsi <= 75 and (breakout or trend_reentry)
    return {
        "candle_ts": bars[-1]["ts"],
        "close": close,
        "open": bars[-1]["open"],
        "high": bars[-1]["high"],
        "low": bars[-1]["low"],
        "sma20": avg20,
        "sma50": avg50,
        "sma200": avg200,
        "atr": current_atr,
        "atr_pct": current_atr / close * 100,
        "rsi": current_rsi,
        "high10": high10,
        "trend_reentry": trend_reentry,
        "breakout": breakout,
        "regime": "RISK_ON" if risk_on else "RISK_OFF",
        "entry_ok": entry_ok,
    }


def liquidation_equity(state: dict, close: float) -> float:
    equity = float(state["cash"])
    position = state.get("position")
    if position:
        sell_price = close * (1 - HALF_SPREAD_PCT)
        equity += position["qty"] * sell_price - COMMISSION_PER_ORDER_EUR
    return equity


def cost_viability() -> dict:
    ratio = ROUND_TRIP_COMMISSION_EUR / RISK_PER_TRADE_EUR
    return {
        "structurally_unfavorable": ROUND_TRIP_COMMISSION_EUR >= RISK_PER_TRADE_EUR,
        "round_trip_commission_eur": ROUND_TRIP_COMMISSION_EUR,
        "risk_budget_eur": RISK_PER_TRADE_EUR,
        "commission_to_risk_ratio": ratio,
        "forward_entries_allowed": ROUND_TRIP_COMMISSION_EUR < RISK_PER_TRADE_EUR,
        "reason": "Le sole commissioni round-trip consumano il 100% del budget di rischio; il forward resta bloccato, il replay di ricerca continua.",
    }


def buy(state: dict, signal: dict, research_override: bool = False) -> bool:
    if cost_viability()["structurally_unfavorable"] and not research_override:
        return False
    entry_price = signal["close"] * (1 + HALF_SPREAD_PCT)
    stop_distance = max(ATR_MULTIPLIER * signal["atr"], entry_price * HARD_STOP_PCT)
    risk_quantity = math.floor(RISK_PER_TRADE_EUR / stop_distance)
    exposure_quantity = math.floor((INITIAL_CAPITAL * MAX_EXPOSURE_PCT) / entry_price)
    affordable_quantity = math.floor((state["cash"] - COMMISSION_PER_ORDER_EUR) / entry_price)
    quantity = max(0, min(risk_quantity, exposure_quantity, affordable_quantity))
    if quantity < 1:
        return False
    notional = quantity * entry_price
    state["cash"] -= notional + COMMISSION_PER_ORDER_EUR
    state["position"] = {
        "symbol": TICKER,
        "qty": quantity,
        "entry_price": entry_price,
        "entry_notional": notional,
        "entry_commission": COMMISSION_PER_ORDER_EUR,
        "entry_ts": now_iso(),
        "entry_candle_ts": signal["candle_ts"],
        # The trade is entered at the close. The earlier daily high cannot be
        # used to ratchet a stop on the same candle without look-ahead.
        "high_water": entry_price,
        "trailing_distance": stop_distance,
        "trailing_stop": entry_price - stop_distance,
        "market_risk_eur": quantity * stop_distance,
        "risk_eur": quantity * stop_distance + ROUND_TRIP_COMMISSION_EUR,
        "research_cost_override": research_override,
    }
    return True


def sell(state: dict, signal: dict, reason: str, execution_price: float | None = None) -> None:
    position = state["position"]
    exit_price = (execution_price if execution_price is not None else signal["close"]) * (1 - HALF_SPREAD_PCT)
    gross = position["qty"] * exit_price
    net = gross - COMMISSION_PER_ORDER_EUR
    cost = position["entry_notional"] + position["entry_commission"]
    pnl = net - cost
    state["cash"] += net
    state["trades"].append({
        "symbol": TICKER,
        "entry_ts": position["entry_ts"],
        "exit_ts": now_iso(),
        "entry_price": position["entry_price"],
        "exit_price": exit_price,
        "qty": position["qty"],
        "pnl": pnl,
        "reason": reason,
        "costs": position["entry_commission"] + COMMISSION_PER_ORDER_EUR,
    })
    state["position"] = None


def run_cycle(state: dict, signal: dict, research_override: bool = False) -> str:
    fresh_candle = state.get("last_candle_ts") != signal["candle_ts"]
    if not fresh_candle:
        state["last_cycle"] = now_iso()
        return "WAIT_NO_NEW_CANDLE"
    position = state.get("position")
    if position:
        # Test the stop carried into this candle before using this candle's
        # high. This avoids assuming the intraday high occurred before the low.
        existing_stop = float(position["trailing_stop"])
        if signal["low"] <= existing_stop:
            stop_fill = min(existing_stop, float(signal["open"]))
            sell(state, signal, "ATR_TRAILING_STOP", stop_fill)
            decision = "SELL"
        elif signal["close"] < signal["sma50"]:
            sell(state, signal, "SMA50_EXIT")
            decision = "SELL"
        else:
            position["high_water"] = max(position["high_water"], signal["high"])
            position["trailing_stop"] = max(
                existing_stop,
                position["high_water"] - float(position.get("trailing_distance", ATR_MULTIPLIER * signal["atr"])),
            )
            decision = "HOLD"
    else:
        if signal["entry_ok"] and buy(state, signal, research_override=research_override):
            decision = "BUY"
        else:
            decision = "WAIT"
    state["last_candle_ts"] = signal["candle_ts"]
    state["cycles"] = int(state.get("cycles", 0)) + 1
    state["last_cycle"] = now_iso()
    return decision


def candle_iso(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()


def completed_daily_bars(bars: list[dict], now_epoch: float | None = None) -> list[dict]:
    cutoff = datetime.now(timezone.utc).timestamp() if now_epoch is None else now_epoch
    return [bar for bar in bars if float(bar["ts"]) + 86400 <= cutoff]


def buy_and_hold_benchmark(bars: list[dict], start_index: int) -> dict:
    entry_price = float(bars[start_index]["close"]) * (1 + HALF_SPREAD_PCT)
    budget = INITIAL_CAPITAL * MAX_EXPOSURE_PCT
    quantity = max(0, math.floor((budget - COMMISSION_PER_ORDER_EUR) / entry_price))
    entry_cost = quantity * entry_price + COMMISSION_PER_ORDER_EUR if quantity else 0.0
    exit_price = float(bars[-1]["close"]) * (1 - HALF_SPREAD_PCT)
    exit_value = quantity * exit_price - COMMISSION_PER_ORDER_EUR if quantity else 0.0
    pnl = exit_value - entry_cost
    return {
        "mode": "BUY_AND_HOLD_SAME_WINDOW",
        "quantity": quantity,
        "entry_price": entry_price,
        "exit_price": exit_price,
        "costs": ROUND_TRIP_COMMISSION_EUR if quantity else 0.0,
        "pnl": pnl,
        "equity_liquidation": INITIAL_CAPITAL + pnl,
        "return_pct": pnl / INITIAL_CAPITAL * 100,
    }


def run_historical_replay(bars: list[dict]) -> dict:
    """Walk forward one completed daily candle at a time with no look-ahead."""
    replay = blank_state()
    replay["started_at"] = candle_iso(bars[200]["ts"])
    equity_curve = []
    events = []
    replay_max_equity = INITIAL_CAPITAL
    replay_max_drawdown = 0.0

    for index in range(200, len(bars)):
        signal = analyze(bars[: index + 1])
        decision = run_cycle(replay, signal, research_override=True)
        candle_time = candle_iso(signal["candle_ts"])
        if decision == "BUY":
            replay["position"]["entry_ts"] = candle_time
            events.append({
                "ts": candle_time,
                "side": "BUY",
                "price": replay["position"]["entry_price"],
                "qty": replay["position"]["qty"],
            })
        elif decision == "SELL":
            replay["trades"][-1]["exit_ts"] = candle_time
            events.append({
                "ts": candle_time,
                "side": "SELL",
                "price": replay["trades"][-1]["exit_price"],
                "qty": replay["trades"][-1]["qty"],
                "pnl": replay["trades"][-1]["pnl"],
                "reason": replay["trades"][-1]["reason"],
            })
        equity = liquidation_equity(replay, signal["close"])
        replay_max_equity = max(replay_max_equity, equity)
        drawdown = (
            (replay_max_equity - equity) / replay_max_equity * 100
            if replay_max_equity else 0.0
        )
        replay_max_drawdown = max(replay_max_drawdown, drawdown)
        equity_curve.append({"ts": candle_time, "equity": equity})

    final_close = bars[-1]["close"]
    final_equity = liquidation_equity(replay, final_close)
    realized = sum(float(trade["pnl"]) for trade in replay["trades"])
    commission_costs = sum(float(trade["costs"]) for trade in replay["trades"])
    wins = sum(1 for trade in replay["trades"] if trade["pnl"] > 0)
    closed = len(replay["trades"])
    benchmark = buy_and_hold_benchmark(bars, 200)
    return {
        "mode": "HISTORICAL_WALK_FORWARD",
        "uses_future_data": False,
        "from": candle_iso(bars[200]["ts"]),
        "to": candle_iso(bars[-1]["ts"]),
        "initial_capital": INITIAL_CAPITAL,
        "equity_liquidation": final_equity,
        "realized_pnl": realized,
        "commission_costs": commission_costs,
        "pnl_before_commissions": realized + commission_costs,
        "return_pct": (final_equity / INITIAL_CAPITAL - 1) * 100,
        "closed_trades": closed,
        "open_position": replay.get("position"),
        "win_rate": wins / closed * 100 if closed else 0.0,
        "max_drawdown_pct": replay_max_drawdown,
        "buy_hold_benchmark": benchmark,
        "strategy_vs_buy_hold_eur": final_equity - benchmark["equity_liquidation"],
        "events": events[-20:][::-1],
        "equity_curve": equity_curve[-180:],
        "note": "Replay storico separato dal conto forward; ogni decisione usa solo candele già disponibili.",
    }


def write_outputs(state: dict, signal: dict, decision: str, replay: dict) -> None:
    equity = liquidation_equity(state, signal["close"])
    state["max_equity"] = max(float(state.get("max_equity", INITIAL_CAPITAL)), equity)
    drawdown = (state["max_equity"] - equity) / state["max_equity"] * 100 if state["max_equity"] else 0.0
    state["max_drawdown_pct"] = max(float(state.get("max_drawdown_pct", 0.0)), drawdown)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(STATE_FILE, json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    realized = sum(float(trade["pnl"]) for trade in state["trades"])
    payload = {
        "generated_at": now_iso(),
        "mode": "DEMO_ONLY",
        "paper_only": True,
        "real_trading_enabled": REAL_TRADING_ENABLED,
        "broker_verified": BROKER_VERIFIED,
        "capital": INITIAL_CAPITAL,
        "cash": state["cash"],
        "equity_liquidation": equity,
        "realized_pnl": realized,
        "max_drawdown_pct": state["max_drawdown_pct"],
        "cycles": state["cycles"],
        "decision": decision,
        "instrument": {
            "status": "PROVISIONAL_DEMO",
            "name": NAME,
            "ticker": TICKER,
            "data_symbol": SYMBOL,
            "isin": ISIN,
            "venue": "Borsa Italiana",
            "currency": "EUR",
            "ucits": True,
            "leverage": False,
            "minimum_quantity": 1,
        },
        "risk_policy": {
            "risk_per_trade_eur": RISK_PER_TRADE_EUR,
            "max_exposure_pct": MAX_EXPOSURE_PCT * 100,
            "commission_per_order_eur": COMMISSION_PER_ORDER_EUR,
            "simulated_full_spread_pct": HALF_SPREAD_PCT * 2 * 100,
            "futures": False,
            "cfd": False,
            "options": False,
            "cost_viability": cost_viability(),
        },
        "goal_policy": {
            "daily_profit_target_eur": None,
            "rejected_target_note": "€30 al giorno su €200 richiederebbero il 15% giornaliero; nessun segnale viene forzato.",
        },
        "signal": signal,
        "position": state.get("position"),
        "trades": state["trades"][-10:][::-1],
        "historical_replay": replay,
        "data_source": "Yahoo Finance public chart feed; demo use only",
    }
    DASHBOARD_FILE.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(DASHBOARD_FILE, json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> None:
    state = load_state()
    bars = completed_daily_bars(fetch_daily_bars())
    if len(bars) < 220:
        raise RuntimeError(f"Insufficient completed SP5A daily history: {len(bars)} bars")
    signal = analyze(bars)
    decision = run_cycle(state, signal)
    write_outputs(state, signal, decision, run_historical_replay(bars))


if __name__ == "__main__":
    from atlas_checkpoint import cli_main
    raise SystemExit(cli_main(["sp500"]))
