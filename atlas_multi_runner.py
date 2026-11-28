"""ATLAS staged multi-strategy + adaptive agent forward PAPER test.

Seven isolated EUR accounts share the same public Kraken market reads.  No API
key, authenticated endpoint, or real-order code exists in this module.
"""

from __future__ import annotations

import json
import math
import os
import statistics
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import atlas_runner as market_api
import requests

from atlas_storage import atomic_write_text


INITIAL_CAPITAL = 1000.0
TRADE_EUR = 100.0
MAX_POSITIONS = 2
EXPERIMENTAL_MAX_POSITIONS = 1
FEE = 0.0080  # Conservative Kraken Spot tier-1 taker fee per side.
SLIPPAGE = 0.0005
RISK_STOP = 0.10
RISK_POLICY_VERSION = "global-24h-circuit-and-auto-demotion-v1"
GLOBAL_DRAWDOWN_24H_PCT = float(os.environ.get("ATLAS_GLOBAL_DRAWDOWN_24H_PCT", "7"))
AUTO_DEMOTION_MIN_TRADES = int(os.environ.get("ATLAS_DEMOTION_MIN_TRADES", "5"))
AUTO_DEMOTION_MAX_LOSS_STREAK = int(os.environ.get("ATLAS_DEMOTION_MAX_LOSS_STREAK", "3"))
AUTO_DEMOTION_MIN_PROFIT_FACTOR = float(os.environ.get("ATLAS_DEMOTION_MIN_PROFIT_FACTOR", "0.75"))
AUTO_DEMOTION_MAX_DRAWDOWN_PCT = float(os.environ.get("ATLAS_DEMOTION_MAX_DRAWDOWN_PCT", "5"))
AUTO_DEMOTION_RECOVERY_CYCLES = int(os.environ.get("ATLAS_DEMOTION_RECOVERY_CYCLES", "6"))
MIN_EDGE_COST_MULTIPLE = 1.5
MIN_REPLAY_TRADES = 10
MIN_REPLAY_PROFIT_FACTOR = float(os.environ.get("ATLAS_MIN_PROFIT_FACTOR", "1.15"))
MAX_REPLAY_DRAWDOWN_PCT = float(os.environ.get("ATLAS_MAX_REPLAY_DRAWDOWN_PCT", "12"))
MAX_SINGLE_TRADE_PROFIT_SHARE = float(os.environ.get("ATLAS_MAX_SINGLE_TRADE_SHARE", "0.50"))
MAX_SINGLE_ASSET_CONTRIBUTION_SHARE = float(os.environ.get("ATLAS_MAX_SINGLE_ASSET_SHARE", "0.65"))
MIN_BUY_HOLD_EXCESS_EUR = float(os.environ.get("ATLAS_MIN_BUY_HOLD_EXCESS_EUR", "0"))
REPLAY_CORE_SYMBOLS = ("BTC", "ETH", "XRP", "SOL", "LINK")
AI_LEARNING_VERSION = "delayed-replay-error-learning-v2"
AI_REPLAY_EVIDENCE_WEIGHT = 0.35
AI_MIN_TRUST_WEIGHT = 0.90
AI_REGIME_THRESHOLDS = {
    "TREND": 0.40,
    "RANGE": 1.00,
    "TRANSITION": 0.50,
    "RISK_OFF": None,
}
MIN_VOLUME_EUR_24H = 500000.0
MAX_SPREAD_PCT = 0.25
MAX_EXECUTION_IMPACT_PCT = 0.35
MIN_BOOK_DEPTH_MULTIPLE = 20.0
LATENCY_BUFFER = 0.0002
SCOUT_SHORTLIST_SIZE = 25
SCOUT_BOOK_WORKERS = 6
TEST_PLAN_ID = "definitive-paper-experimental-v1-2026-11"
TEST_UNTIL = os.environ.get("TEST_UNTIL", "2026-12-03T08:00:00+00:00")
PILOT_ARCHIVE_DIR = Path("pilot_archive")
EVENTS_FILE = Path("events_strategies.jsonl")
SUMMARY_FILE = Path("dashboard/strategies.json")
STATUS_FILE = Path("STATUS_STRATEGIES.md")
FAILURES_FILE = Path("failures.jsonl")
NOTIFICATION_FILE = Path("dashboard/notifications.json")
CONTROL_FILE = Path("atlas_control.json")
CHECK_BUCKET_SECONDS = int(os.environ.get("STOP_CHECK_MINUTES", "30")) * 60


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
    Strategy("baseline_breakout", "Donchian Trend 4H", "donchian20", 240, "4h · breakout 20 barre + EMA20/50 + ADX", max_hold=42),
    Strategy("ema_trend", "Trend Pullback 4H", "trend_pullback", 240, "4h · rientro su EMA20 dentro trend confermato", atr_mult=1.8, max_hold=36),
    Strategy("macd_trend", "Volatility Breakout 4H", "volatility_breakout", 240, "4h · espansione sopra Bollinger con trend", max_hold=30),
    Strategy("momentum_12", "Momentum Daily", "momentum_daily", 1440, "1d · momentum 12 giorni dentro trend primario", atr_mult=2.2, max_hold=30),
    Strategy("rsi_pullback", "Trend Daily", "trend_daily", 1440, "1d · EMA20/50 + SMA200 + ADX", atr_mult=2.2, max_hold=45),
    Strategy("mean_reversion", "Daily Pullback", "pullback_daily", 1440, "1d · pullback controllato in trend rialzista", atr_mult=1.8, max_hold=20),
    Strategy("ai_ensemble", "ATLAS Regime Portfolio AI", "ai_ensemble", 240, "IA 4h · seleziona il modello coerente col regime e coi costi", atr_mult=2.0, max_hold=36),
)

AI_PEER_IDS = tuple(
    strategy.id for strategy in STRATEGIES
    if strategy.active and strategy.family != "ai_ensemble"
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def completed_candles(candles: list[dict], interval_minutes: int, now_epoch: float | None = None) -> list[dict]:
    """Drop Kraken's still-forming last candle before any signal evaluation."""
    cutoff = datetime.now(timezone.utc).timestamp() if now_epoch is None else now_epoch
    interval_seconds = interval_minutes * 60
    return [row for row in candles if float(row["ts"]) + interval_seconds <= cutoff]


def state_path(strategy: Strategy) -> Path:
    if strategy.id == "baseline_breakout":
        return Path("state.json")
    return Path("strategy_states") / f"{strategy.id}.json"


def blank_state(strategy: Strategy) -> dict:
    return {
        "version": "multi-paper-v4-cost-aware-replay",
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
        "forward_enabled_last_cycle": False,
        "execution_lane_last_cycle": "NONE",
        "replay_learning": {},
        "demotion": {"locked": False, "recovery_passes": 0},
        "unique_market_candles": 0,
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
                atomic_write_text(archive_path, 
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
    state["version"] = "multi-paper-v4-cost-aware-replay"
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
    state.setdefault("forward_enabled_last_cycle", False)
    state.setdefault("execution_lane_last_cycle", "NONE")
    state.setdefault("replay_learning", {})
    state.setdefault("demotion", {"locked": False, "recovery_passes": 0})
    state.setdefault("unique_market_candles", 0)
    state.setdefault("max_equity", INITIAL_CAPITAL)
    state.setdefault("max_drawdown_pct", 0.0)
    state.setdefault("stopped", False)
    return state


def save_state(strategy: Strategy, state: dict) -> None:
    path = state_path(strategy)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def log_event(strategy: Strategy, kind: str, message: str, data: dict | None = None) -> None:
    row = {"ts": now_iso(), "strategy": strategy.id, "kind": kind, "message": message}
    if data is not None:
        row["data"] = data
    with EVENTS_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_control() -> dict:
    control = {"paper_entries_enabled": True, "risk_unlock_nonce": 0}
    if CONTROL_FILE.exists():
        loaded = json.loads(CONTROL_FILE.read_text(encoding="utf-8"))
        control["paper_entries_enabled"] = bool(loaded.get("paper_entries_enabled", True))
        control["risk_unlock_nonce"] = max(0, int(loaded.get("risk_unlock_nonce", 0)))
    return control


def reset_notifications() -> None:
    NOTIFICATION_FILE.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(NOTIFICATION_FILE, "[]\n", encoding="utf-8")


def queue_notification(kind: str, title: str, message: str, priority: str = "default") -> None:
    NOTIFICATION_FILE.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    if NOTIFICATION_FILE.exists():
        try:
            rows = json.loads(NOTIFICATION_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            rows = []
    rows.append({
        "ts": now_iso(),
        "kind": kind,
        "title": title,
        "message": message,
        "priority": priority,
    })
    atomic_write_text(NOTIFICATION_FILE, json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def indicator_snapshot(signal: dict) -> dict:
    keys = (
        "close", "rsi", "atr", "atr_pct", "adx", "slope200", "sma20", "sma50",
        "sma100", "sma200", "ema20", "ema50", "roc3", "roc12", "score",
        "ai_regime", "ai_confidence", "spread_pct", "buy_impact_pct", "sell_impact_pct",
        "estimated_roundtrip_cost_pct", "required_edge_pct",
    )
    return {key: signal[key] for key in keys if signal.get(key) is not None}


def record_failure(strategy: Strategy, symbol: str, position: dict, signal: dict, trade: dict) -> None:
    row = {
        "ts": trade["exit_ts"],
        "test_plan_id": TEST_PLAN_ID,
        "strategy_id": strategy.id,
        "strategy_name": strategy.name,
        "symbol": symbol,
        "pnl": trade["pnl"],
        "reason": trade["reason"],
        "entry_context": position.get("entry_context", {}),
        "exit_context": indicator_snapshot(signal),
    }
    with FAILURES_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def portfolio_equity(states: dict[str, dict], books: dict[str, dict]) -> float:
    equity = sum(float(state.get("cash", 0.0)) for state in states.values())
    for state in states.values():
        for symbol, position in state.get("positions", {}).items():
            book = books.get(symbol, {})
            price = float(book.get("sell_price", position["entry_price"] * (1 - SLIPPAGE)))
            equity += float(position["qty"]) * price * (1 - FEE)
    return equity


def update_global_risk(states: dict[str, dict], books: dict[str, dict], control: dict) -> dict:
    baseline = states["baseline_breakout"]
    risk = baseline.setdefault("global_risk", {})
    risk.setdefault("version", RISK_POLICY_VERSION)
    risk.setdefault("locked", False)
    risk.setdefault("locked_at", None)
    risk.setdefault("lock_reason", None)
    risk.setdefault("history", [])
    risk.setdefault("last_unlock_nonce", 0)
    risk.setdefault("manual_stop_last", False)

    current_nonce = int(control.get("risk_unlock_nonce", 0))
    if current_nonce > int(risk.get("last_unlock_nonce", 0)):
        risk.update({
            "locked": False,
            "locked_at": None,
            "lock_reason": None,
            "history": [],
            "last_unlock_nonce": current_nonce,
        })
        queue_notification(
            "GLOBAL_UNLOCK",
            "ATLAS PAPER risk unlocked",
            "Circuit breaker manually reset after review. PAPER entries may resume if all other gates pass.",
        )

    equity = portfolio_equity(states, books)
    now = datetime.now(timezone.utc)
    cutoff = now.timestamp() - 24 * 60 * 60
    history = [
        row for row in risk.get("history", [])
        if datetime.fromisoformat(row["ts"].replace("Z", "+00:00")).timestamp() >= cutoff
    ]
    history.append({"ts": now.isoformat(), "equity": equity})
    risk["history"] = history[-200:]
    peak = max(float(row["equity"]) for row in risk["history"])
    drawdown = (peak - equity) / peak * 100 if peak else 0.0

    if drawdown >= GLOBAL_DRAWDOWN_24H_PCT and not risk["locked"]:
        risk.update({
            "locked": True,
            "locked_at": now.isoformat(),
            "lock_reason": f"24H_DRAWDOWN_{drawdown:.2f}PCT",
        })
        queue_notification(
            "CIRCUIT_BREAKER",
            "ATLAS PAPER emergency stop",
            f"Global 24h drawdown {drawdown:.2f}% exceeded {GLOBAL_DRAWDOWN_24H_PCT:.2f}%. New entries locked; manual review required.",
            "high",
        )

    manual_stop = not bool(control.get("paper_entries_enabled", True))
    if manual_stop and not risk.get("manual_stop_last", False):
        queue_notification(
            "MANUAL_STOP",
            "ATLAS PAPER manual stop",
            "New PAPER entries disabled by atlas_control.json. Existing positions remain protected by stop checks.",
            "high",
        )
    risk["manual_stop_last"] = manual_stop
    risk["version"] = RISK_POLICY_VERSION
    risk["equity"] = equity
    risk["peak_equity_24h"] = peak
    risk["drawdown_24h_pct"] = drawdown
    risk["threshold_pct"] = GLOBAL_DRAWDOWN_24H_PCT
    risk["updated_at"] = now.isoformat()
    entries_allowed = not risk["locked"] and not manual_stop
    return {
        "version": RISK_POLICY_VERSION,
        "status": "LOCKED" if risk["locked"] else ("MANUAL_STOP" if manual_stop else "ARMED"),
        "locked": bool(risk["locked"]),
        "manual_stop": manual_stop,
        "lock_reason": risk.get("lock_reason"),
        "locked_at": risk.get("locked_at"),
        "equity": equity,
        "peak_equity_24h": peak,
        "drawdown_24h_pct": drawdown,
        "threshold_pct": GLOBAL_DRAWDOWN_24H_PCT,
        "history_points": len(risk["history"]),
        "entries_allowed": entries_allowed,
    }


def update_auto_demotion(strategy: Strategy, state: dict, replay_eligible: bool) -> dict:
    demotion = state.setdefault("demotion", {"locked": False, "recovery_passes": 0})
    trades = state.get("trades", [])
    gross_profit = sum(max(0.0, float(trade["pnl"])) for trade in trades)
    gross_loss = abs(sum(min(0.0, float(trade["pnl"])) for trade in trades))
    profit_factor = gross_profit / gross_loss if gross_loss else (999.0 if gross_profit else 0.0)
    loss_streak = 0
    for trade in reversed(trades):
        if float(trade["pnl"]) >= 0:
            break
        loss_streak += 1

    reasons = []
    if len(trades) >= AUTO_DEMOTION_MIN_TRADES:
        if loss_streak >= AUTO_DEMOTION_MAX_LOSS_STREAK:
            reasons.append(f"LOSS_STREAK_{loss_streak}")
        if profit_factor < AUTO_DEMOTION_MIN_PROFIT_FACTOR:
            reasons.append(f"PROFIT_FACTOR_{profit_factor:.2f}")
        if float(state.get("max_drawdown_pct", 0.0)) >= AUTO_DEMOTION_MAX_DRAWDOWN_PCT:
            reasons.append(f"MAX_DRAWDOWN_{float(state.get('max_drawdown_pct', 0.0)):.2f}PCT")

    just_demoted = False
    fresh_forward_evidence = len(trades) > int(demotion.get("last_evaluated_trade_count", 0))
    if reasons and fresh_forward_evidence and not demotion.get("locked", False):
        demotion.update({
            "locked": True,
            "demoted_at": now_iso(),
            "reason": ",".join(reasons),
            "recovery_passes": 0,
            "last_evaluated_trade_count": len(trades),
        })
        just_demoted = True
        queue_notification(
            "AUTO_DEMOTION",
            f"ATLAS PAPER demoted {strategy.name}",
            f"Forward entries disabled: {demotion['reason']}. Replay validation continues.",
            "high",
        )

    if demotion.get("locked", False) and not just_demoted:
        if replay_eligible and not state.get("positions"):
            demotion["recovery_passes"] = int(demotion.get("recovery_passes", 0)) + 1
        else:
            demotion["recovery_passes"] = 0
        if int(demotion["recovery_passes"]) >= AUTO_DEMOTION_RECOVERY_CYCLES:
            demotion.update({
                "locked": False,
                "recovered_at": now_iso(),
                "reason": None,
                "recovery_passes": 0,
            })
            queue_notification(
                "AUTO_RECOVERY",
                f"ATLAS PAPER recovered {strategy.name}",
                f"Model passed {AUTO_DEMOTION_RECOVERY_CYCLES} consecutive replay checks and may return to forward PAPER.",
            )

    demotion["loss_streak"] = loss_streak
    demotion["profit_factor"] = profit_factor
    demotion["minimum_trades"] = AUTO_DEMOTION_MIN_TRADES
    demotion["recovery_required"] = AUTO_DEMOTION_RECOVERY_CYCLES
    return dict(demotion)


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


def ema_series(values: list[float], length: int) -> list[float | None]:
    """Return the full EMA in one pass; keeps walk-forward replay inexpensive."""
    result: list[float | None] = [None] * len(values)
    if len(values) < length:
        return result
    alpha = 2.0 / (length + 1)
    value = sum(values[:length]) / length
    result[length - 1] = value
    for index in range(length, len(values)):
        value = values[index] * alpha + value * (1 - alpha)
        result[index] = value
    return result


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
    ema12_series = ema_series(closes, 12)
    ema26_series = ema_series(closes, 26)
    macd_series = [
        float(fast) - float(slow)
        for fast, slow in zip(ema12_series, ema26_series)
        if fast is not None and slow is not None
    ]
    macd_line = macd_series[-1] if macd_series else 0.0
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

    if family == "donchian20":
        entry = signal["ema20"] > signal["ema50"] and signal["adx"] >= 16 and signal["atr_pct"] >= 1.4 and close > signal["high20"]
        score = (close / signal["high20"] - 1) * 100 + signal["adx"] / 100
    elif family == "trend_pullback":
        entry = close > signal["sma100"] and signal["ema20"] > signal["ema50"] and 44 <= signal["rsi"] <= 62 and close <= signal["ema20"] * 1.012 and signal["roc3"] > 0
        score = signal["roc3"] + (62 - signal["rsi"]) / 20
    elif family == "volatility_breakout":
        entry = signal["ema20"] > signal["ema50"] and signal["adx"] >= 15 and signal["atr_pct"] >= 1.5 and close > signal["upper20"]
        score = (close / signal["upper20"] - 1) * 100 + signal["atr_pct"] / 10
    elif family == "momentum_daily":
        entry = close > signal["sma200"] and signal["slope200"] >= 0 and signal["roc12"] > 2 and 50 <= signal["rsi"] <= 75
        score = signal["roc12"]
    elif family == "trend_daily":
        entry = close > signal["sma200"] and signal["ema20"] > signal["ema50"] and signal["adx"] >= 15 and close > signal["ema20"] and signal["rsi"] < 76
        score = (signal["ema20"] / signal["ema50"] - 1) * 100 + signal["adx"] / 100
    elif family == "pullback_daily":
        entry = close > signal["sma200"] and signal["ema20"] > signal["ema50"] and 40 <= signal["rsi"] <= 58 and close <= signal["ema20"] * 1.015 and signal["roc3"] > 0
        score = signal["roc3"] + (58 - signal["rsi"]) / 20

    signal["entry_ok"] = bool(entry)
    signal["score"] = float(score)
    return signal


def build_replay_learning_feedback(trades: list[dict], net_pnl: float) -> dict:
    """Compress replay mistakes into delayed, auditable learning evidence."""
    closed = len(trades)
    wins = sum(1 for trade in trades if float(trade.get("pnl", 0.0)) > 0)
    gross_profit = sum(max(0.0, float(trade.get("pnl", 0.0))) for trade in trades)
    gross_loss = abs(sum(min(0.0, float(trade.get("pnl", 0.0))) for trade in trades))
    loss_streak = 0
    max_loss_streak = 0
    stop_losses = 0
    error_reasons: dict[str, int] = {}
    for trade in trades:
        pnl = float(trade.get("pnl", 0.0))
        reason = str(trade.get("reason") or "UNKNOWN")
        if pnl <= 0:
            loss_streak += 1
            max_loss_streak = max(max_loss_streak, loss_streak)
            error_reasons[reason] = error_reasons.get(reason, 0) + 1
            if "STOP" in reason or "FAILED" in reason or "LOST" in reason:
                stop_losses += 1
        else:
            loss_streak = 0
    profit_factor = (
        gross_profit / gross_loss
        if gross_loss > 1e-9
        else (3.0 if gross_profit > 0 else 1.0)
    )
    return {
        "version": AI_LEARNING_VERSION,
        "updated_at": now_iso(),
        "closed_trades": closed,
        "wins": wins,
        "losses": closed - wins,
        "win_rate": wins / closed * 100 if closed else 0.0,
        "net_pnl": float(net_pnl),
        "average_trade_return_pct": float(net_pnl) / (TRADE_EUR * closed) * 100 if closed else 0.0,
        "profit_factor": min(3.0, float(profit_factor)),
        "max_consecutive_losses": max_loss_streak,
        "stop_loss_rate": stop_losses / closed if closed else 0.0,
        "error_reasons": dict(sorted(error_reasons.items(), key=lambda item: (-item[1], item[0]))),
        "used_after_next_cycle": True,
    }


def learn_ai_weights(states: dict[str, dict]) -> dict[str, float]:
    """Learn bounded weights from forward trades plus prior-cycle replay errors.

    Replay evidence is intentionally delayed by one cycle and discounted. This
    prevents the agent from using the same replay result both to choose and to
    grade itself, while allowing losing families to lose influence before they
    qualify for a forward account.
    """
    weights = {}
    for strategy_id in AI_PEER_IDS:
        state = states.get(strategy_id, {})
        trades = state.get("trades", [])
        replay = state.get("replay_learning", {})
        forward_count = len(trades)
        forward_wins = sum(1 for trade in trades if float(trade.get("pnl", 0.0)) > 0)
        forward_return_sum = sum(float(trade.get("pnl", 0.0)) / TRADE_EUR for trade in trades)
        replay_count = int(replay.get("closed_trades", 0))
        replay_wins = int(replay.get("wins", 0))
        effective_count = forward_count + AI_REPLAY_EVIDENCE_WEIGHT * replay_count
        effective_wins = forward_wins + AI_REPLAY_EVIDENCE_WEIGHT * replay_wins
        posterior_win_rate = (effective_wins + 2.0) / (effective_count + 4.0)
        replay_return_sum = (
            float(replay.get("average_trade_return_pct", 0.0)) / 100
            * replay_count
            * AI_REPLAY_EVIDENCE_WEIGHT
        )
        average_return = (
            (forward_return_sum + replay_return_sum) / effective_count
            if effective_count else 0.0
        )
        evidence = min(effective_count / 20.0, 1.0)
        profit_factor = float(replay.get("profit_factor", 1.0))
        quality_adjustment = max(-0.15, min(0.15, (profit_factor - 1.0) * 0.08))
        error_penalty = (
            min(float(replay.get("max_consecutive_losses", 0)) / 5.0, 1.0) * 0.12
            + min(float(replay.get("stop_loss_rate", 0.0)), 1.0) * 0.10
        )
        learned_edge = (
            (posterior_win_rate - 0.5) * 1.2
            + max(-0.25, min(0.25, average_return * 4.0))
            + quality_adjustment
            - error_penalty
        )
        weights[strategy_id] = round(
            max(0.55, min(1.45, 1.0 + evidence * learned_edge)),
            4,
        )
    return weights


def build_ai_learning_report(states: dict[str, dict], weights: dict[str, float]) -> dict:
    names = {strategy.id: strategy.name for strategy in STRATEGIES}
    models = []
    for strategy_id in AI_PEER_IDS:
        replay = states.get(strategy_id, {}).get("replay_learning", {})
        weight = float(weights.get(strategy_id, 1.0))
        if weight >= 1.04:
            status = "PREFERRED"
        elif weight < AI_MIN_TRUST_WEIGHT:
            status = "VETOED"
        elif weight <= 0.92:
            status = "PENALIZED"
        else:
            status = "NEUTRAL"
        models.append({
            "id": strategy_id,
            "name": names.get(strategy_id, strategy_id),
            "weight": round(weight, 4),
            "status": status,
            "replay_closed_trades": int(replay.get("closed_trades", 0)),
            "replay_net_pnl": float(replay.get("net_pnl", 0.0)),
            "max_consecutive_losses": int(replay.get("max_consecutive_losses", 0)),
            "top_error": next(iter(replay.get("error_reasons", {})), None),
        })
    ranked = sorted(models, key=lambda item: (item["weight"], item["replay_net_pnl"]), reverse=True)
    evidenced = [item for item in ranked if item["replay_closed_trades"] > 0]
    return {
        "version": AI_LEARNING_VERSION,
        "method": "previous_cycle_replay_errors_plus_closed_forward_trades",
        "lookahead": False,
        "replay_evidence_weight": AI_REPLAY_EVIDENCE_WEIGHT,
        "minimum_trust_weight": AI_MIN_TRUST_WEIGHT,
        "preferred_model": evidenced[0] if evidenced else None,
        "penalized_models": sum(1 for item in models if item["status"] in {"PENALIZED", "VETOED"}),
        "models": ranked,
    }


def evaluate_ai(candles: list[dict], peer_weights: dict[str, float]) -> dict:
    """Explainable adaptive ensemble; no external model or paid API is used."""
    signal = common_indicators(candles)
    close = signal["close"]
    votes = {
        "baseline_breakout": signal["ema20"] > signal["ema50"] and signal["adx"] >= 16 and signal["atr_pct"] >= 1.4 and close > signal["high20"],
        "ema_trend": close > signal["sma100"] and signal["ema20"] > signal["ema50"] and 44 <= signal["rsi"] <= 62 and close <= signal["ema20"] * 1.012 and signal["roc3"] > 0,
        "macd_trend": signal["ema20"] > signal["ema50"] and signal["adx"] >= 15 and signal["atr_pct"] >= 1.5 and close > signal["upper20"],
        "momentum_12": close > signal["sma200"] and signal["slope200"] >= 0 and signal["roc12"] > 2 and 50 <= signal["rsi"] <= 75,
        "rsi_pullback": close > signal["sma200"] and signal["ema20"] > signal["ema50"] and signal["adx"] >= 15 and close > signal["ema20"] and signal["rsi"] < 76,
        "mean_reversion": close > signal["sma200"] and signal["ema20"] > signal["ema50"] and 40 <= signal["rsi"] <= 58 and close <= signal["ema20"] * 1.015 and signal["roc3"] > 0,
    }

    if close < signal["sma100"] and signal["ema20"] < signal["ema50"]:
        regime = "RISK_OFF"
        regime_models = ("ema_trend", "macd_trend", "momentum_12", "rsi_pullback")
        minimum_votes = 3
    elif signal["adx"] >= 18 and signal["ema20"] > signal["ema50"]:
        regime = "TREND"
        regime_models = ("baseline_breakout", "ema_trend", "macd_trend", "momentum_12", "rsi_pullback")
        minimum_votes = 2
    elif signal["adx"] < 15:
        regime = "RANGE"
        regime_models = ("ema_trend", "mean_reversion")
        minimum_votes = 2
    else:
        regime = "TRANSITION"
        regime_models = ("ema_trend", "momentum_12", "rsi_pullback", "mean_reversion")
        minimum_votes = 2

    configured_threshold = AI_REGIME_THRESHOLDS[regime]
    threshold = configured_threshold if configured_threshold is not None else 1.0

    vetoed_models = [
        model for model in regime_models
        if peer_weights.get(model, 1.0) < AI_MIN_TRUST_WEIGHT
    ]
    active_models = tuple(model for model in regime_models if model not in vetoed_models)
    learning_veto = len(active_models) < minimum_votes
    total_weight = sum(peer_weights.get(model, 1.0) for model in active_models)
    positive_models = [model for model in active_models if votes.get(model, False)]
    positive_weight = sum(peer_weights.get(model, 1.0) for model in positive_models)
    confidence = positive_weight / total_weight if total_weight else 0.0
    entry = (
        regime != "RISK_OFF"
        and not learning_veto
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
        "ai_error_vetoed_models": vetoed_models,
        "ai_learning_veto": learning_veto,
        "ai_model_weights": peer_weights,
        "ai_threshold": configured_threshold,
    })
    return signal


def exit_reason(strategy: Strategy, position: dict, signal: dict) -> str | None:
    close = signal["close"]
    if close <= position.get("trailing_stop", 0.0):
        return "ATR_TRAILING_STOP"
    if close <= position["entry_price"] * 0.94:
        return "HARD_STOP_6PCT"
    if strategy.max_hold and position.get("holding_cycles", 0) >= strategy.max_hold:
        return "TIME_EXIT"
    if strategy.family == "donchian20" and close < signal["low10"]:
        return "DONCHIAN_10_EXIT"
    if strategy.family == "trend_pullback" and signal["ema20"] < signal["ema50"]:
        return "EMA_CROSS_DOWN"
    if strategy.family == "volatility_breakout" and close < signal["sma20"]:
        return "VOLATILITY_BREAKOUT_FAILED"
    if strategy.family == "momentum_daily" and signal["roc12"] <= 0:
        return "MOMENTUM_LOST"
    if strategy.family == "trend_daily" and signal["ema20"] < signal["ema50"]:
        return "DAILY_TREND_LOST"
    if strategy.family == "pullback_daily" and (signal["rsi"] >= 68 or signal["ema20"] < signal["ema50"]):
        return "DAILY_PULLBACK_COMPLETE"
    if strategy.family == "ai_ensemble":
        if signal.get("ai_regime") == "RISK_OFF":
            return "AI_RISK_OFF"
        if position.get("holding_cycles", 0) >= 2 and signal.get("ai_confidence", 0.0) < 0.30:
            return "AI_CONFIDENCE_LOST"
    return None


def buy(
    strategy: Strategy,
    state: dict,
    symbol: str,
    signal: dict,
    max_positions: int = MAX_POSITIONS,
    execution_lane: str = "VALIDATED_FORWARD",
) -> None:
    if symbol in state["positions"] or len(state["positions"]) >= max_positions:
        return
    notional = min(TRADE_EUR, max(0.0, state["cash"] / (1 + FEE)))
    if notional < 5:
        return
    entry = signal.get("buy_price", signal["close"] * (1 + SLIPPAGE))
    fee = notional * FEE
    quantity = notional / entry
    state["cash"] -= notional + fee
    trailing_distance = strategy.atr_mult * signal["atr"]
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
        # Entry occurs after the candle closes: using that candle's earlier high
        # would give the paper engine information unavailable after entry.
        "high_water": entry,
        "trailing_distance": trailing_distance,
        "trailing_stop": entry - trailing_distance,
        "holding_cycles": 0,
        "entry_context": indicator_snapshot(signal),
        "execution_lane": execution_lane,
    }
    if strategy.family == "ai_ensemble":
        state["positions"][symbol]["agent_entry"] = {
            "confidence": signal.get("ai_confidence", 0.0),
            "regime": signal.get("ai_regime"),
            "votes": signal.get("ai_votes", []),
        }
    log_event(strategy, "BUY", f"{symbol} PAPER BUY", {"entry": entry, "notional": notional, "fee": fee})
    queue_notification(
        "BUY",
        f"ATLAS PAPER opened {symbol}",
        f"{strategy.name}: PAPER buy at €{entry:.4f}, notional €{notional:.2f}.",
    )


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
        "execution_lane": position.get("execution_lane", "VALIDATED_FORWARD"),
    }
    if position.get("agent_entry"):
        trade["agent_entry"] = position["agent_entry"]
    state["trades"].append(trade)
    if pnl < 0:
        record_failure(strategy, symbol, position, signal, trade)
    del state["positions"][symbol]
    log_event(strategy, "SELL", f"{symbol} PAPER SELL: {reason}", trade)
    queue_notification(
        "SELL",
        f"ATLAS PAPER closed {symbol}",
        f"{strategy.name}: {reason}, P&L €{pnl:+.2f} after simulated costs.",
        "high" if pnl < 0 else "default",
    )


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


def run_strategy(
    strategy: Strategy,
    state: dict,
    market: dict,
    allow_entries: bool = True,
    validated_assets: set[str] | None = None,
    replay_eligible: bool | None = None,
    execution_lane: str = "VALIDATED_FORWARD",
) -> dict:
    demotion = update_auto_demotion(strategy, state, bool(replay_eligible))
    effective_allow_entries = bool(allow_entries and not demotion.get("locked", False))
    previous_signals = state.get("last_signals", {})
    previous_lane = state.get("execution_lane_last_cycle")
    if previous_lane is None and state.get("forward_enabled_last_cycle", False):
        previous_lane = "VALIDATED_FORWARD"
    lane_max_positions = MAX_POSITIONS if execution_lane == "VALIDATED_FORWARD" else EXPERIMENTAL_MAX_POSITIONS
    newly_enabled = bool(
        strategy.active and effective_allow_entries and previous_lane != execution_lane
    )
    newly_forward_enabled = bool(newly_enabled and execution_lane == "VALIDATED_FORWARD")
    newly_experimental_enabled = bool(newly_enabled and execution_lane == "PAPER_EXPERIMENTAL")
    if newly_forward_enabled:
        queue_notification(
            "PROMOTION",
            f"ATLAS PAPER promoted {strategy.name}",
            "Replay validation passed; forward PAPER entries are now enabled.",
        )
    elif newly_experimental_enabled:
        queue_notification(
            "EXPERIMENTAL_START",
            f"ATLAS PAPER experimental {strategy.name}",
            "Experimental PAPER collection enabled with one position maximum; model is not validated.",
        )
    new_candles = sum(
        1 for symbol, signal in market.items()
        if previous_signals.get(symbol) != signal["candle_ts"]
    )
    for symbol in list(state["positions"]):
        signal = market.get(symbol)
        if not signal:
            continue
        position = state["positions"][symbol]
        if previous_signals.get(symbol) != signal["candle_ts"]:
            position["holding_cycles"] = int(position.get("holding_cycles", 0)) + 1
        position["high_water"] = max(position.get("high_water", signal["high"]), signal["high"])
        trailing_distance = float(position.get(
            "trailing_distance",
            max(position["high_water"] - position.get("trailing_stop", 0.0), strategy.atr_mult * signal["atr"]),
        ))
        position["trailing_distance"] = trailing_distance
        position["trailing_stop"] = max(
            position.get("trailing_stop", 0.0),
            position["high_water"] - trailing_distance,
        )
        reason = exit_reason(strategy, position, signal)
        if reason:
            sell(strategy, state, symbol, signal, reason)

    equity, _ = mark_equity(state, market)
    if equity <= INITIAL_CAPITAL * (1 - RISK_STOP):
        state["stopped"] = True

    if strategy.active and effective_allow_entries and not state["stopped"]:
        candidates = [
            (symbol, signal) for symbol, signal in market.items()
            if signal["entry_ok"] and (
                validated_assets is None or symbol in validated_assets
            ) and (
                newly_enabled
                or state["last_signals"].get(symbol) != signal["candle_ts"]
            )
        ]
        candidates.sort(key=lambda item: (item[1]["score"], item[1].get("quote_volume_eur", 0.0)), reverse=True)
        for symbol, signal in candidates:
            buy(
                strategy,
                state,
                symbol,
                signal,
                max_positions=lane_max_positions,
                execution_lane=execution_lane,
            )

    state["last_signals"] = {symbol: signal["candle_ts"] for symbol, signal in market.items()}
    operational = bool(strategy.active and effective_allow_entries and not state["stopped"])
    forward_enabled = bool(operational and execution_lane == "VALIDATED_FORWARD")
    experimental_enabled = bool(operational and execution_lane == "PAPER_EXPERIMENTAL")
    state["forward_enabled_last_cycle"] = forward_enabled
    state["execution_lane_last_cycle"] = execution_lane if operational else "NONE"
    state["unique_market_candles"] = int(state.get("unique_market_candles", 0)) + new_candles
    state["cycles"] = int(state.get("cycles", 0)) + 1
    state["last_cycle"] = now_iso()
    equity, drawdown = mark_equity(state, market)
    save_state(strategy, state)

    wins = sum(1 for trade in state["trades"] if trade["pnl"] > 0)
    realized = sum(trade["pnl"] for trade in state["trades"])
    if not strategy.active:
        strategy_status = "RETIRING" if state["positions"] else "RETIRED"
    elif demotion.get("locked", False):
        strategy_status = "AUTO_DEMOTED"
    elif state["stopped"]:
        strategy_status = "STOP_RISK"
    elif not effective_allow_entries:
        strategy_status = "REPLAY_ONLY"
    else:
        strategy_status = execution_lane
    summary = {
        "id": strategy.id,
        "name": strategy.name,
        "description": strategy.description,
        "interval_minutes": strategy.interval,
        "status": strategy_status,
        "active": strategy.active,
        "forward_enabled": forward_enabled,
        "experimental_enabled": experimental_enabled,
        "execution_lane": strategy_status,
        "max_positions": lane_max_positions,
        "forward_validated_assets": sorted(validated_assets or []),
        "newly_forward_enabled": newly_forward_enabled,
        "newly_experimental_enabled": newly_experimental_enabled,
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
        "new_candles": new_candles,
        "unique_market_candles": state["unique_market_candles"],
        "passes": sum(
            1 for symbol, signal in market.items()
            if signal["entry_ok"] and (validated_assets is None or symbol in validated_assets)
        ) if strategy.active else 0,
        "positions": [
            {"symbol": symbol, "entry_price": pos["entry_price"], "qty": pos["qty"], "entry_ts": pos["entry_ts"]}
            for symbol, pos in state["positions"].items()
        ],
        "trades": state["trades"][-10:][::-1],
        "demotion": demotion,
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
                "threshold": signal.get("ai_threshold"),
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


def replay_buy_hold_pnl(candles: list[dict]) -> float:
    """Cost-aware €100 buy-and-hold benchmark over the identical replay window."""
    if len(candles) < 220:
        return 0.0
    start = max(210, len(candles) - 240)
    entry_price = float(candles[start - 1]["close"]) * (1 + SLIPPAGE)
    exit_price = float(candles[-1]["close"]) * (1 - SLIPPAGE)
    entry_fee = TRADE_EUR * FEE
    quantity = TRADE_EUR / entry_price
    return quantity * exit_price * (1 - FEE) - (TRADE_EUR + entry_fee)


def replay_risk_metrics(trades: list[dict], asset_contributions: dict[str, float]) -> dict:
    ordered = sorted(trades, key=lambda trade: trade["exit_ts"])
    equity = INITIAL_CAPITAL
    peak = equity
    max_drawdown_pct = 0.0
    for trade in ordered:
        equity += float(trade["pnl"])
        peak = max(peak, equity)
        max_drawdown_pct = max(
            max_drawdown_pct,
            (peak - equity) / peak * 100 if peak else 0.0,
        )
    gross_profit = sum(max(0.0, float(trade["pnl"])) for trade in trades)
    gross_loss = abs(sum(min(0.0, float(trade["pnl"])) for trade in trades))
    profit_factor = gross_profit / gross_loss if gross_loss > 1e-9 else (99.0 if gross_profit > 0 else 0.0)
    single_trade_share = (
        max((max(0.0, float(trade["pnl"])) for trade in trades), default=0.0) / gross_profit
        if gross_profit > 1e-9 else 1.0
    )
    absolute_asset_pnl = sum(abs(value) for value in asset_contributions.values())
    single_asset_share = (
        max((abs(value) for value in asset_contributions.values()), default=0.0) / absolute_asset_pnl
        if absolute_asset_pnl > 1e-9 else 1.0
    )
    return {
        "profit_factor": profit_factor,
        "max_drawdown_pct": max_drawdown_pct,
        "max_single_trade_profit_share": single_trade_share,
        "max_single_asset_contribution_share": single_asset_share,
        "asset_contributions": asset_contributions,
    }


def replay_strategy(
    strategy: Strategy,
    candles_by_symbol: dict[str, list[dict]],
    peer_weights: dict[str, float],
) -> dict:
    """Cost-aware walk-forward evidence, separate from the forward PAPER account."""
    evaluated_candles = 0
    technical_setups = 0
    actionable_setups = 0
    trades: list[dict] = []
    events: list[dict] = []
    unrealized_pnl = 0.0
    unrealized_by_asset: dict[str, float] = {}
    buy_hold_by_asset: dict[str, float] = {}
    open_positions = 0
    required_edge_pct = (FEE * 2 + SLIPPAGE * 2) * 100 * MIN_EDGE_COST_MULTIPLE

    for symbol, candles in list(candles_by_symbol.items())[:5]:
        if len(candles) < 220:
            continue
        buy_hold_by_asset[symbol] = replay_buy_hold_pnl(candles)
        position = None
        last_signal = None
        start = max(210, len(candles) - 240)
        for end in range(start, len(candles) + 1):
            sample = candles[:end]
            signal = (
                evaluate_ai(sample, peer_weights)
                if strategy.family == "ai_ensemble"
                else evaluate(strategy, sample)
            )
            last_signal = signal
            evaluated_candles += 1
            technical_ok = bool(signal["entry_ok"])
            if technical_ok:
                technical_setups += 1
            actionable = technical_ok and signal["atr_pct"] >= required_edge_pct
            if actionable:
                actionable_setups += 1

            sold_this_candle = False
            if position is not None:
                position["holding_cycles"] += 1
                position["high_water"] = max(position["high_water"], signal["high"])
                position["trailing_stop"] = max(
                    position["trailing_stop"],
                    position["high_water"] - strategy.atr_mult * signal["atr"],
                )
                reason = exit_reason(strategy, position, signal)
                if reason:
                    exit_price = signal["close"] * (1 - SLIPPAGE)
                    gross = position["qty"] * exit_price
                    exit_fee = gross * FEE
                    pnl = gross - exit_fee - position["cost_total"]
                    event_time = datetime.fromtimestamp(signal["candle_ts"], tz=timezone.utc).isoformat()
                    trade = {
                        "symbol": symbol,
                        "entry_ts": position["entry_ts"],
                        "exit_ts": event_time,
                        "pnl": pnl,
                        "fees": position["entry_fee"] + exit_fee,
                        "reason": reason,
                    }
                    trades.append(trade)
                    events.append({"ts": event_time, "side": "SELL", **trade})
                    position = None
                    sold_this_candle = True

            if position is None and actionable and not sold_this_candle:
                entry_price = signal["close"] * (1 + SLIPPAGE)
                entry_fee = TRADE_EUR * FEE
                event_time = datetime.fromtimestamp(signal["candle_ts"], tz=timezone.utc).isoformat()
                position = {
                    "entry_price": entry_price,
                    "qty": TRADE_EUR / entry_price,
                    "entry_fee": entry_fee,
                    "cost_total": TRADE_EUR + entry_fee,
                    "entry_ts": event_time,
                    "high_water": signal["high"],
                    "trailing_stop": signal["high"] - strategy.atr_mult * signal["atr"],
                    "holding_cycles": 0,
                }
                if strategy.family == "ai_ensemble":
                    position["agent_entry"] = {
                        "confidence": signal.get("ai_confidence", 0.0),
                        "regime": signal.get("ai_regime"),
                        "votes": signal.get("ai_votes", []),
                    }
                events.append({
                    "ts": event_time,
                    "side": "BUY",
                    "symbol": symbol,
                    "price": entry_price,
                    "qty": position["qty"],
                })

        if position is not None and last_signal is not None:
            open_positions += 1
            exit_price = last_signal["close"] * (1 - SLIPPAGE)
            gross = position["qty"] * exit_price
            asset_unrealized = gross * (1 - FEE) - position["cost_total"]
            unrealized_pnl += asset_unrealized
            unrealized_by_asset[symbol] = asset_unrealized

    realized_pnl = sum(float(trade["pnl"]) for trade in trades)
    fees = sum(float(trade["fees"]) for trade in trades)
    wins = sum(1 for trade in trades if trade["pnl"] > 0)
    net_pnl = realized_pnl + unrealized_pnl
    asset_contributions = {
        symbol: sum(float(trade["pnl"]) for trade in trades if trade["symbol"] == symbol)
        + unrealized_by_asset.get(symbol, 0.0)
        for symbol in candles_by_symbol
    }
    risk_metrics = replay_risk_metrics(trades, asset_contributions)
    buy_hold_net_pnl = sum(buy_hold_by_asset.values())
    buy_hold_excess_eur = net_pnl - buy_hold_net_pnl
    promotion_gates = {
        "minimum_closed_trades": len(trades) >= MIN_REPLAY_TRADES,
        "positive_net_pnl": net_pnl > 0,
        "minimum_profit_factor": risk_metrics["profit_factor"] >= MIN_REPLAY_PROFIT_FACTOR,
        "maximum_drawdown": risk_metrics["max_drawdown_pct"] <= MAX_REPLAY_DRAWDOWN_PCT,
        "single_trade_independence": risk_metrics["max_single_trade_profit_share"] <= MAX_SINGLE_TRADE_PROFIT_SHARE,
        "single_asset_independence": risk_metrics["max_single_asset_contribution_share"] <= MAX_SINGLE_ASSET_CONTRIBUTION_SHARE,
        "beats_buy_hold": buy_hold_excess_eur >= MIN_BUY_HOLD_EXCESS_EUR,
    }
    learning_feedback = build_replay_learning_feedback(trades, net_pnl)
    return {
        "mode": "COST_AWARE_WALK_FORWARD",
        "symbols": min(5, len(candles_by_symbol)),
        "universe": list(candles_by_symbol)[:5],
        "evaluated_candles": evaluated_candles,
        "technical_setups": technical_setups,
        "actionable_setups": actionable_setups,
        "required_edge_pct": required_edge_pct,
        "closed_trades": len(trades),
        "open_positions": open_positions,
        "realized_pnl": realized_pnl,
        "unrealized_pnl": unrealized_pnl,
        "net_pnl": net_pnl,
        "fees": fees,
        "win_rate": wins / len(trades) * 100 if trades else 0.0,
        "profit_factor": risk_metrics["profit_factor"],
        "max_drawdown_pct": risk_metrics["max_drawdown_pct"],
        "max_single_trade_profit_share": risk_metrics["max_single_trade_profit_share"],
        "max_single_asset_contribution_share": risk_metrics["max_single_asset_contribution_share"],
        "asset_contributions": risk_metrics["asset_contributions"],
        "buy_hold_net_pnl": buy_hold_net_pnl,
        "buy_hold_by_asset": buy_hold_by_asset,
        "buy_hold_excess_eur": buy_hold_excess_eur,
        "events": sorted(events, key=lambda event: event["ts"], reverse=True)[:12],
        "learning_feedback": learning_feedback,
        "eligible": all(promotion_gates.values()),
        "promotion_gates": promotion_gates,
        "promotion_thresholds": {
            "minimum_closed_trades": MIN_REPLAY_TRADES,
            "minimum_profit_factor": MIN_REPLAY_PROFIT_FACTOR,
            "maximum_drawdown_pct": MAX_REPLAY_DRAWDOWN_PCT,
            "maximum_single_trade_profit_share": MAX_SINGLE_TRADE_PROFIT_SHARE,
            "maximum_single_asset_contribution_share": MAX_SINGLE_ASSET_CONTRIBUTION_SHARE,
            "minimum_buy_hold_excess_eur": MIN_BUY_HOLD_EXCESS_EUR,
        },
        "validated_assets": list(candles_by_symbol)[:5],
        "minimum_trades_for_forward": MIN_REPLAY_TRADES,
        "note": "Forward consentito solo dopo tutti i gate robusti e solo sugli asset coperti dal replay; €100 per asset, fee e slippage inclusi.",
    }


def render_status(summaries: list[dict]) -> None:
    lines = [
        "# ATLAS — laboratorio PAPER netto dei costi",
        "",
        f"Aggiornato: {now_iso()}",
        "",
        "Ogni modello usa un conto PAPER isolato da **€1.000**. I non validati raccolgono dati nella corsia sperimentale con size **€100** e massimo 1 posizione; i validati possono usarne 2.",
        "",
        "| Strategia | TF | Corsia | Candele nuove | Pos | Equity | Replay chiusi | Replay PnL |",
        "|---|---:|:---:|---:|---:|---:|---:|---:|",
    ]
    for item in summaries:
        lines.append(
            f"| {item['name']} | {item['interval_minutes']}m | "
            f"{item.get('execution_lane', item.get('status', 'REPLAY_ONLY'))} | {item['new_candles']} | "
            f"{item['open_positions']} | €{item['equity']:.2f} | "
            f"{item.get('walk_forward', {}).get('closed_trades', 0)} | "
            f"€{item.get('walk_forward', {}).get('net_pnl', 0.0):+.2f} |"
        )
    lines += ["", "PAPER ONLY — nessun ordine reale e nessuna API privata."]
    atomic_write_text(STATUS_FILE, "\n".join(lines) + "\n", encoding="utf-8")


def include_managed_positions(selected: list[str], positions: dict, universe: dict) -> list[str]:
    """Keep every open position observable even when it drops out of a rank slice."""
    result = list(selected)
    for symbol in positions:
        if symbol in universe and symbol not in result:
            result.append(symbol)
    return result


def build_chart_series(
    strategy: Strategy,
    state: dict,
    profile_market: dict[str, dict],
    interval_candles: dict[str, list[dict]],
    universe: dict[str, dict],
    forward_enabled: bool,
) -> list[dict]:
    """Embed a small fallback chart; the browser refreshes it from Kraken."""
    if not forward_enabled:
        return []
    selected = list(state.get("positions", {}))
    ranked = sorted(
        profile_market,
        key=lambda symbol: (
            bool(profile_market[symbol].get("entry_ok")),
            float(profile_market[symbol].get("score", 0.0)),
        ),
        reverse=True,
    )
    for symbol in ranked:
        if symbol not in selected:
            selected.append(symbol)
        if len(selected) >= 2:
            break

    charts = []
    for symbol in selected[:2]:
        candles = interval_candles.get(symbol) or []
        info = universe.get(symbol)
        if not candles or not info:
            continue
        charts.append({
            "symbol": symbol,
            "pair": info["pair"],
            "interval_minutes": strategy.interval,
            "candles": [
                {
                    "ts": int(candle["ts"]),
                    "open": float(candle["open"]),
                    "high": float(candle["high"]),
                    "low": float(candle["low"]),
                    "close": float(candle["close"]),
                }
                for candle in candles[-60:]
            ],
        })
    return charts


def stale_after_minutes(states: dict) -> int:
    """The public relay runs 30-minute stop checks only while a position is open.

    With a flat book it starts one candle-close cycle every four hours, so the
    data are only stale after that window plus a margin.
    """
    open_positions = sum(len(state.get("positions", {})) for state in states.values())
    return 75 if open_positions else 270


def observe_payload(payload: dict, states: dict) -> None:
    """Add optional telemetry without changing trading state or decisions."""
    try:
        from atlas_observability import enrich_payload
        enrich_payload(
            payload, states, FEE, CHECK_BUCKET_SECONDS,
            lambda kind, message: log_event(STRATEGIES[0], kind, message),
        )
    except Exception:
        # Telemetry must never prevent position management or state publication.
        pass


def run_stop_only_cycle(states: dict[str, dict], control: dict) -> None:
    """Manage existing PAPER stops from public books without rescanning signals."""
    books: dict[str, dict] = {}
    for state in states.values():
        for symbol in state.get("positions", {}):
            if symbol in books:
                continue
            try:
                books[symbol] = get_book_metrics(symbol)
            except Exception as exc:
                books[symbol] = {"book_ok": False, "book_error": str(exc)}

    global_risk = update_global_risk(states, books, control)

    state_summaries: dict[str, dict] = {}
    for strategy in STRATEGIES:
        state = states[strategy.id]
        market: dict[str, dict] = {}
        for symbol in list(state.get("positions", {})):
            book = books.get(symbol, {})
            if not book.get("book_ok"):
                continue
            position = state["positions"][symbol]
            mark = float(book["mark_price"])
            sell_price = float(book["sell_price"])
            distance = float(position.get(
                "trailing_distance",
                max(position.get("high_water", position["entry_price"]) - position.get("trailing_stop", 0.0), position["entry_price"] * 0.01),
            ))
            position["trailing_distance"] = distance
            position["high_water"] = max(float(position.get("high_water", position["entry_price"])), mark)
            position["trailing_stop"] = max(
                float(position.get("trailing_stop", 0.0)),
                position["high_water"] - distance,
            )
            signal = {
                "close": mark,
                "high": mark,
                "low": mark,
                "sell_price": sell_price,
                "mark_price": mark,
                "candle_ts": None,
            }
            market[symbol] = signal
            if sell_price <= position["entry_price"] * 0.94:
                sell(strategy, state, symbol, signal, "INTRABAR_HARD_STOP_6PCT")
            elif sell_price <= position["trailing_stop"]:
                sell(strategy, state, symbol, signal, "INTRABAR_TRAILING_STOP")

        equity, _ = mark_equity(state, market)
        state["last_stop_check"] = now_iso()
        if strategy.id == "baseline_breakout":
            scheduler = state.setdefault("scheduler", {})
            scheduler["last_check_at"] = state["last_stop_check"]
            scheduler["last_check_bucket_30m"] = int(datetime.now(timezone.utc).timestamp() // CHECK_BUCKET_SECONDS)
            scheduler["last_mode"] = "STOP_ONLY"
            scheduler["stop_checks"] = int(scheduler.get("stop_checks", 0)) + 1
        save_state(strategy, state)
        state_summaries[strategy.id] = {
            "cash": state["cash"],
            "equity": equity,
            "realized_pnl": sum(float(trade["pnl"]) for trade in state.get("trades", [])),
            "open_positions": len(state.get("positions", {})),
            "closed_trades": len(state.get("trades", [])),
            "positions": [
                {"symbol": symbol, "entry_price": pos["entry_price"], "qty": pos["qty"], "entry_ts": pos["entry_ts"]}
                for symbol, pos in state.get("positions", {}).items()
            ],
            "trades": state.get("trades", [])[-10:][::-1],
            "demotion": state.get("demotion", {}),
        }

    if SUMMARY_FILE.exists():
        payload = json.loads(SUMMARY_FILE.read_text(encoding="utf-8"))
        payload["generated_at"] = now_iso()
        payload["cycle_mode"] = "STOP_ONLY"
        payload["stale_after_minutes"] = stale_after_minutes(states)
        payload["global_risk"] = global_risk
        for summary in payload.get("strategies", []):
            summary.update(state_summaries.get(summary.get("id"), {}))
        observe_payload(payload, states)
        atomic_write_text(SUMMARY_FILE, json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        render_status(payload.get("strategies", []))
    log_event(STRATEGIES[0], "STOP_CHECK", "Frequent PAPER stop-only check completed", {"books": len(books)})


def main() -> None:
    reset_notifications()
    control = load_control()
    states = {strategy.id: load_state(strategy) for strategy in STRATEGIES}
    cycle_mode = os.environ.get("ATLAS_CYCLE_MODE", "SIGNAL").upper()
    if cycle_mode == "STOP_ONLY":
        run_stop_only_cycle(states, control)
        return
    if cycle_mode != "SIGNAL":
        raise ValueError(f"Unsupported ATLAS_CYCLE_MODE: {cycle_mode}")
    ai_weights = learn_ai_weights(states)
    ai_learning_report = build_ai_learning_report(states, ai_weights)
    aggregate_positions = {}
    for state in states.values():
        aggregate_positions.update(state.get("positions", {}))
    market_api.MIN_QUOTE_VOLUME_EUR = MIN_VOLUME_EUR_24H
    universe, books, scout_report, scout_rows = run_market_scout(aggregate_positions)
    global_risk = update_global_risk(states, books, control)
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
                candles = completed_candles(market_api.get_ohlc(info["pair"]), interval)
                if candles:
                    candles_by_interval[interval][symbol] = candles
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
        interval_candles = candles_by_interval.get(strategy.interval, {})
        replay_symbols = [
            symbol for symbol in REPLAY_CORE_SYMBOLS
            if symbol in interval_candles
        ]
        replay_symbols.extend(
            symbol for symbol in symbols
            if symbol in interval_candles and symbol not in replay_symbols
        )
        replay_candles = {
            symbol: interval_candles[symbol]
            for symbol in replay_symbols[:5]
        }
        replay = replay_strategy(strategy, replay_candles, ai_weights)
        states[strategy.id]["replay_learning"] = replay["learning_feedback"]
        execution_lane = "VALIDATED_FORWARD" if replay["eligible"] else "PAPER_EXPERIMENTAL"
        summary = run_strategy(
            strategy,
            states[strategy.id],
            profile_market,
            allow_entries=bool(global_risk["entries_allowed"]),
            validated_assets=set(replay["validated_assets"]) if replay["eligible"] else None,
            replay_eligible=replay["eligible"],
            execution_lane=execution_lane,
        )
        summary["walk_forward"] = replay
        if strategy.family == "ai_ensemble":
            summary["agent"]["learning"] = ai_learning_report
        summary["charts"] = build_chart_series(
            strategy,
            states[strategy.id],
            profile_market,
            interval_candles,
            universe,
            bool(summary["forward_enabled"] or summary["experimental_enabled"]),
        )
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
        "forward_strategy_count": sum(1 for summary in summaries if summary["forward_enabled"]),
        "forward_capital": sum(INITIAL_CAPITAL for summary in summaries if summary["forward_enabled"]),
        "experimental_strategy_count": sum(1 for summary in summaries if summary["experimental_enabled"]),
        "experimental_capital": sum(INITIAL_CAPITAL for summary in summaries if summary["experimental_enabled"]),
        "test_plan_id": TEST_PLAN_ID,
        "test_until": TEST_UNTIL,
        "cycle_mode": "SIGNAL",
        "last_signal_cycle_at": now_iso(),
        "stale_after_minutes": stale_after_minutes(states),
        "global_risk": global_risk,
        "evaluation_policy": {
            "mode": "experimental_paper_plus_validated_forward_plus_walk_forward",
            "checkpoints_hours": [24, 72, 168, 336, 720],
            "labels": ["technical", "signal_quality", "continue_or_stop", "stability", "final"],
            "wait_full_30_days_for_failed_models": False,
            "minimum_replay_trades_for_forward": MIN_REPLAY_TRADES,
            "forward_requires_positive_net_pnl": True,
            "minimum_profit_factor": MIN_REPLAY_PROFIT_FACTOR,
            "maximum_replay_drawdown_pct": MAX_REPLAY_DRAWDOWN_PCT,
            "maximum_single_trade_profit_share": MAX_SINGLE_TRADE_PROFIT_SHARE,
            "maximum_single_asset_contribution_share": MAX_SINGLE_ASSET_CONTRIBUTION_SHARE,
            "minimum_buy_hold_excess_eur": MIN_BUY_HOLD_EXCESS_EUR,
            "forward_assets_must_be_replay_validated": True,
            "experimental_entries_require_replay_validation": False,
            "experimental_max_positions_per_strategy": EXPERIMENTAL_MAX_POSITIONS,
            "experimental_trade_size_eur": TRADE_EUR,
            "parameter_freeze": True,
            "parameter_freeze_until": TEST_UNTIL,
            "minimum_closed_trades_for_preliminary_review": 30,
            "target_closed_trades_for_model_selection": 50,
            "risk_policy_version": RISK_POLICY_VERSION,
            "global_drawdown_24h_threshold_pct": GLOBAL_DRAWDOWN_24H_PCT,
            "auto_demotion": {
                "minimum_forward_trades": AUTO_DEMOTION_MIN_TRADES,
                "maximum_loss_streak": AUTO_DEMOTION_MAX_LOSS_STREAK,
                "minimum_profit_factor": AUTO_DEMOTION_MIN_PROFIT_FACTOR,
                "maximum_drawdown_pct": AUTO_DEMOTION_MAX_DRAWDOWN_PCT,
                "recovery_replay_passes": AUTO_DEMOTION_RECOVERY_CYCLES,
            },
        },
        "ai_pipeline": {
            "scout": scout_report,
            "trader": "ATLAS AI Portfolio Trader",
            "handoff": "ranked execution-safe shortlist",
            "learning": ai_learning_report,
            "regime_thresholds": AI_REGIME_THRESHOLDS,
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
    observe_payload(payload, states)
    atomic_write_text(SUMMARY_FILE, json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    baseline_state = states["baseline_breakout"]
    scheduler = baseline_state.setdefault("scheduler", {})
    latest_4h = max(
        (int(row[-1]["ts"]) for row in candles_by_interval.get(240, {}).values() if row),
        default=None,
    )
    scheduler["last_signal_bucket_4h"] = latest_4h
    scheduler["last_signal_cycle_at"] = now_iso()
    scheduler["last_check_at"] = scheduler["last_signal_cycle_at"]
    scheduler["last_check_bucket_30m"] = int(datetime.now(timezone.utc).timestamp() // CHECK_BUCKET_SECONDS)
    scheduler["last_mode"] = "SIGNAL"
    save_state(STRATEGIES[0], baseline_state)
    render_status(summaries)
    log_event(
        STRATEGIES[0],
        "MULTI_CYCLE",
        "Cost-aware regime strategies plus adaptive AI PAPER cycle completed",
        {"strategies": len(summaries), "ai_agents": 2, "scout": scout_report},
    )


if __name__ == "__main__":
    from atlas_checkpoint import cli_main
    raise SystemExit(cli_main(["crypto"]))
