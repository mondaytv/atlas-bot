"""Independent €200 blue-chip stock demo sleeve for ATLAS (PAPER ONLY).

Universe: large, profitable companies (NVIDIA, Apple, Microsoft, ...).
Approach: few, slow trades. Once a month ATLAS holds the strongest names
that are in an uptrend and still profitable; a close-based trailing stop is
checked every trading day. Fractional shares, EUR account, USD instruments.

This module contains no authenticated broker API and cannot place real orders.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path

from atlas_storage import atomic_write_text


VERSION = "bluechip-demo-v1"
TEST_PLAN_ID = "bluechip-quality-momentum-v1-2026-11"
STATE_FILE = Path("bluechip_demo/state.json")
DASHBOARD_FILE = Path("dashboard/bluechip.json")
CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
FUNDAMENTALS_URL = "https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{symbol}"
FX_SYMBOL = "EURUSD=X"
BENCHMARK_FUND = "SPY"  # S&P 500 fund, only for the forward comparison
HEADERS = {"Accept": "application/json", "User-Agent": "ATLAS-BlueChip-Demo/1.0"}

# Large, profitable companies across several sectors. The live profitability
# guard below removes a name if its trailing-twelve-month net income turns
# negative.
UNIVERSE = [
    {"symbol": "NVDA", "name": "NVIDIA", "sector": "Semiconduttori"},
    {"symbol": "AVGO", "name": "Broadcom", "sector": "Semiconduttori"},
    {"symbol": "TSM", "name": "TSMC", "sector": "Semiconduttori"},
    {"symbol": "ASML", "name": "ASML", "sector": "Semiconduttori"},
    {"symbol": "AAPL", "name": "Apple", "sector": "Big Tech"},
    {"symbol": "MSFT", "name": "Microsoft", "sector": "Big Tech"},
    {"symbol": "GOOGL", "name": "Alphabet (Google)", "sector": "Big Tech"},
    {"symbol": "AMZN", "name": "Amazon", "sector": "Big Tech"},
    {"symbol": "META", "name": "Meta Platforms", "sector": "Big Tech"},
    {"symbol": "JPM", "name": "JPMorgan Chase", "sector": "Finanza"},
    {"symbol": "V", "name": "Visa", "sector": "Finanza"},
    {"symbol": "MA", "name": "Mastercard", "sector": "Finanza"},
    {"symbol": "BRK-B", "name": "Berkshire Hathaway", "sector": "Finanza"},
    {"symbol": "LLY", "name": "Eli Lilly", "sector": "Salute"},
    {"symbol": "JNJ", "name": "Johnson & Johnson", "sector": "Salute"},
    {"symbol": "COST", "name": "Costco", "sector": "Consumi"},
    {"symbol": "WMT", "name": "Walmart", "sector": "Consumi"},
    {"symbol": "XOM", "name": "ExxonMobil", "sector": "Energia"},
]
INFO = {row["symbol"]: row for row in UNIVERSE}

INITIAL_CAPITAL = 200.0
MAX_POSITIONS = 3
MAX_PER_SECTOR = 2
KEEP_RANK = 6                 # a held name survives the monthly review while ranked in the top 6
MOMENTUM_LOOKBACK = 126       # ~6 months
MOMENTUM_SKIP = 21            # skip the most recent ~month
# 150 since 2026-11-25: on 2003-2026 history it beat 200 days on both return (+27.2% vs
# +24.6%/yr) and worst drawdown (-39.7% vs -45.5%). The JSON key stays "sma200" for
# compatibility; policy.trend_sma carries the real length.
TREND_SMA = 150
TREND_SMA_CHANGED_ON = "2026-11-25"
TREND_FILTER = True          # research switch: False ignores the moving-average condition
# No trailing stop since 2026-11-24: on 2003-2026 daily history every stop level
# (15/20/25%) lowered returns and did not reduce the worst drawdown.
# Set a fraction (e.g. 0.20) to re-enable a close-based stop from the highest close.
TRAILING_STOP_PCT: float | None = None
STOP_REMOVED_ON = "2026-11-24"
MIN_ORDER_EUR = 20.0
COMMISSION_PER_ORDER_EUR = 1.0
FX_FEE_PCT = 0.0025           # per EUR<->USD conversion
HALF_SPREAD_PCT = 0.0003
FUNDAMENTALS_MAX_AGE_DAYS = 7
REAL_TRADING_ENABLED = False
BROKER_VERIFIED = False
WARMUP = TREND_SMA + 10
SESSION_FINAL_AFTER_SECONDS = 7 * 3600  # 6.5 h regular session + 30 min


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def day_of(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")


def blank_state() -> dict:
    return {
        "version": VERSION,
        "test_plan_id": TEST_PLAN_ID,
        "mode": "DEMO_ONLY",
        "started_at": now_iso(),
        "initial_capital": INITIAL_CAPITAL,
        "cash": INITIAL_CAPITAL,
        "positions": {},
        "trades": [],
        "cycles": 0,
        "last_date": None,
        "last_rebalance_month": None,
        "max_equity": INITIAL_CAPITAL,
        "max_drawdown_pct": 0.0,
        "fundamentals": {},
    }


def load_state() -> dict:
    if not STATE_FILE.exists():
        return blank_state()
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    for key, value in blank_state().items():
        state.setdefault(key, value)
    state.update(version=VERSION, test_plan_id=TEST_PLAN_ID, mode="DEMO_ONLY", initial_capital=INITIAL_CAPITAL)
    return state


# ---------------------------------------------------------------- market data

def fetch_chart(symbol: str, range_: str = "5y") -> list[dict]:
    import requests  # network only; offline tests never need it

    response = requests.get(
        CHART_URL.format(symbol=symbol),
        params={"range": range_, "interval": "1d", "events": "history"},
        headers=HEADERS,
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    results = payload.get("chart", {}).get("result") or []
    if payload.get("chart", {}).get("error") or not results:
        raise RuntimeError(f"{symbol} market data unavailable")
    result = results[0]
    quote = result["indicators"]["quote"][0]
    bars = []
    for index, ts in enumerate(result.get("timestamp") or []):
        close = quote["close"][index]
        if close is None or not math.isfinite(float(close)) or float(close) <= 0:
            continue
        bars.append({"ts": int(ts), "close": float(close)})
    return bars


def fetch_net_income_ttm(symbol: str) -> dict:
    """Latest trailing-twelve-month net income (sign is all that matters)."""
    import requests

    now = int(datetime.now(timezone.utc).timestamp())
    response = requests.get(
        FUNDAMENTALS_URL.format(symbol=symbol),
        params={"type": "trailingNetIncome", "period1": now - 3 * 365 * 86400, "period2": now},
        headers=HEADERS,
        timeout=20,
    )
    response.raise_for_status()
    rows = []
    for result in response.json().get("timeseries", {}).get("result") or []:
        for item in result.get("trailingNetIncome") or []:
            value = (item or {}).get("reportedValue", {}).get("raw")
            if isinstance(value, (int, float)) and math.isfinite(value):
                rows.append((str(item.get("asOfDate")), float(value)))
    if not rows:
        raise RuntimeError(f"{symbol} fundamentals unavailable")
    as_of, value = max(rows)
    return {"net_income_ttm": value, "as_of": as_of}


def refresh_fundamentals(state: dict, fetcher=fetch_net_income_ttm) -> None:
    cache = state.setdefault("fundamentals", {})
    now = datetime.now(timezone.utc)
    for symbol in INFO:
        row = cache.get(symbol) or {}
        checked = row.get("checked_at")
        if checked and (now - datetime.fromisoformat(checked)).total_seconds() < FUNDAMENTALS_MAX_AGE_DAYS * 86400:
            continue
        try:
            data = fetcher(symbol)
            cache[symbol] = {
                "status": "PROFIT" if data["net_income_ttm"] > 0 else "LOSS",
                "net_income_ttm": data["net_income_ttm"],
                "as_of": data["as_of"],
                "checked_at": now.isoformat(),
            }
        except Exception:  # keep the last known value; unknown never blocks a curated profitable name
            row.setdefault("status", "UNVERIFIED")
            row["last_error_at"] = now.isoformat()
            cache[symbol] = row


def profitable(state: dict, symbol: str) -> bool:
    return (state.get("fundamentals", {}).get(symbol) or {}).get("status") != "LOSS"


def build_dataset(charts: dict[str, list[dict]], fx_bars: list[dict]) -> dict:
    """Align all stocks on one trading calendar; carry the last close forward."""
    by_symbol = {s: {day_of(b["ts"]): b for b in bars} for s, bars in charts.items()}
    stamp = {}
    for rows in by_symbol.values():
        for day, bar in rows.items():
            stamp.setdefault(day, bar["ts"])
    dates = sorted(stamp)
    closes = {}
    for symbol, rows in by_symbol.items():
        series, last = [], None
        for day in dates:
            if day in rows:
                last = rows[day]["close"]
            series.append(last)
        closes[symbol] = series
    fx_sorted = sorted(fx_bars, key=lambda b: b["ts"])
    fx, pointer, last_rate = [], 0, None
    for day in dates:
        cutoff = stamp[day] + 6 * 3600 + 1800  # US close of that session
        while pointer < len(fx_sorted) and fx_sorted[pointer]["ts"] <= cutoff:
            last_rate = fx_sorted[pointer]["close"]
            pointer += 1
        fx.append(last_rate)
    return {"dates": dates, "stamps": [stamp[d] for d in dates], "closes": closes, "fx": fx}


def completed_length(data: dict, now_epoch: float | None = None) -> int:
    """Daily bars are stamped at the US open; a session is final 30 min after the close."""
    cutoff = datetime.now(timezone.utc).timestamp() if now_epoch is None else now_epoch
    return sum(1 for ts in data["stamps"] if ts + SESSION_FINAL_AFTER_SECONDS <= cutoff)


# ------------------------------------------------------------------ signals

def features(data: dict, i: int, state: dict) -> list[dict]:
    rows = []
    for symbol, info in INFO.items():
        series = data["closes"].get(symbol)
        close = series[i] if series else None
        row = {"symbol": symbol, "name": info["name"], "sector": info["sector"], "close_usd": close,
               "sma200": None, "momentum_pct": None, "above_trend": False,
               "profitable": profitable(state, symbol), "eligible": False, "rank": None}
        window = series[i - TREND_SMA + 1:i + 1] if series and i >= TREND_SMA - 1 else []
        start = i - MOMENTUM_SKIP - MOMENTUM_LOOKBACK
        if close and len(window) == TREND_SMA and all(window) and start >= 0 and series[start] and series[i - MOMENTUM_SKIP]:
            row["sma200"] = sum(window) / TREND_SMA
            row["momentum_pct"] = (series[i - MOMENTUM_SKIP] / series[start] - 1) * 100
            row["above_trend"] = close > row["sma200"]
            row["eligible"] = row["profitable"] and (row["above_trend"] or not TREND_FILTER) and row["momentum_pct"] > 0
        rows.append(row)
    ranked = sorted((r for r in rows if r["eligible"]), key=lambda r: r["momentum_pct"], reverse=True)
    for rank, row in enumerate(ranked, start=1):
        row["rank"] = rank
    return rows


# ---------------------------------------------------------------- execution

def close_of(data: dict, symbol: str, i: int) -> float | None:
    series = data["closes"].get(symbol)
    return series[i] if series else None


def sale_value_eur(position: dict, close: float, rate: float) -> float:
    usd = position["qty"] * close * (1 - HALF_SPREAD_PCT)
    return usd / rate * (1 - FX_FEE_PCT) - COMMISSION_PER_ORDER_EUR


def liquidation_equity(state: dict, data: dict, i: int) -> float:
    equity = float(state["cash"])
    for symbol, position in state["positions"].items():
        close = close_of(data, symbol, i) or position["last_close_usd"]
        equity += sale_value_eur(position, close, data["fx"][i])
    return equity


def buy(state: dict, symbol: str, budget_eur: float, close: float, rate: float, day: str) -> bool:
    budget_eur = min(budget_eur, state["cash"])
    if budget_eur < MIN_ORDER_EUR:
        return False
    usd = (budget_eur - COMMISSION_PER_ORDER_EUR) * (1 - FX_FEE_PCT) * rate
    price = close * (1 + HALF_SPREAD_PCT)
    qty = math.floor(usd / price * 1_000_000) / 1_000_000
    if qty <= 0:
        return False
    state["cash"] -= budget_eur
    state["positions"][symbol] = {
        "symbol": symbol,
        "qty": qty,
        "entry_price_usd": price,
        "entry_fx": rate,
        "cost_eur": budget_eur,
        "entry_date": day,
        "high_close_usd": close,
        "last_close_usd": close,
        "stop_usd": close * (1 - TRAILING_STOP_PCT) if TRAILING_STOP_PCT else None,
    }
    return True


def sell(state: dict, symbol: str, close: float, rate: float, day: str, reason: str) -> dict:
    position = state["positions"].pop(symbol)
    proceeds = sale_value_eur(position, close, rate)
    state["cash"] += proceeds
    trade = {
        "symbol": symbol,
        "entry_date": position["entry_date"],
        "exit_date": day,
        "qty": position["qty"],
        "entry_price_usd": position["entry_price_usd"],
        "exit_price_usd": close * (1 - HALF_SPREAD_PCT),
        "cost_eur": position["cost_eur"],
        "proceeds_eur": proceeds,
        "pnl": proceeds - position["cost_eur"],
        "reason": reason,
    }
    state["trades"].append(trade)
    return trade


def step(state: dict, data: dict, i: int) -> list[dict]:
    """Process one completed trading day. Returns the simulated orders."""
    day, rate = data["dates"][i], data["fx"][i]
    events = []
    if not rate:
        return events
    for symbol in list(state["positions"]):
        position = state["positions"][symbol]
        close = close_of(data, symbol, i)
        if not close:
            continue
        position["last_close_usd"] = close
        if not TRAILING_STOP_PCT:
            position["high_close_usd"] = max(position["high_close_usd"], close)
            position["stop_usd"] = None
            continue
        if position.get("stop_usd") is None:
            position["stop_usd"] = position["high_close_usd"] * (1 - TRAILING_STOP_PCT)
        if close <= position["stop_usd"]:
            trade = sell(state, symbol, close, rate, day, "TRAILING_STOP")
            events.append({"date": day, "side": "SELL", **trade})
            continue
        position["high_close_usd"] = max(position["high_close_usd"], close)
        position["stop_usd"] = max(position["stop_usd"], position["high_close_usd"] * (1 - TRAILING_STOP_PCT))

    month = day[:7]
    if state.get("last_rebalance_month") != month:
        rows = {r["symbol"]: r for r in features(data, i, state)}
        for symbol in list(state["positions"]):
            row = rows[symbol]
            if not row["close_usd"]:
                continue  # feed missing today: never sell blind
            if not row["profitable"]:
                reason = "NOT_PROFITABLE"
            elif not row["eligible"]:
                reason = "TREND_LOST"
            elif row["rank"] > KEEP_RANK:
                reason = "RANK_DROPPED"
            else:
                continue
            trade = sell(state, symbol, row["close_usd"], rate, day, reason)
            events.append({"date": day, "side": "SELL", **trade})
        equity = liquidation_equity(state, data, i)
        candidates = sorted((r for r in rows.values() if r["rank"] and r["symbol"] not in state["positions"]),
                            key=lambda r: r["rank"])
        for row in candidates:
            free = MAX_POSITIONS - len(state["positions"])
            if free <= 0:
                break
            sector_count = sum(1 for s in state["positions"] if INFO[s]["sector"] == row["sector"])
            if sector_count >= MAX_PER_SECTOR:
                continue
            budget = min(state["cash"] / free, equity / MAX_POSITIONS)
            if buy(state, row["symbol"], budget, row["close_usd"], rate, day):
                p = state["positions"][row["symbol"]]
                events.append({"date": day, "side": "BUY", "symbol": row["symbol"], "qty": p["qty"],
                               "entry_price_usd": p["entry_price_usd"], "cost_eur": p["cost_eur"]})
        state["last_rebalance_month"] = month
    state["last_date"] = day
    state["cycles"] = int(state.get("cycles", 0)) + 1
    return events


def track_drawdown(state: dict, equity: float) -> None:
    state["max_equity"] = max(float(state.get("max_equity", INITIAL_CAPITAL)), equity)
    drawdown = (state["max_equity"] - equity) / state["max_equity"] * 100 if state["max_equity"] else 0.0
    state["max_drawdown_pct"] = max(float(state.get("max_drawdown_pct", 0.0)), drawdown)


def run_forward(state: dict, data: dict, n: int) -> tuple[str, list[dict]]:
    """Advance the forward account over every completed day it has not seen."""
    last = state.get("last_date")
    if last is None:
        pending = [n - 1]
        state.setdefault("forward_start_date", data["dates"][n - 1])
    else:
        pending = [i for i in range(n) if data["dates"][i] > last]
    events = []
    for i in pending:
        if i < WARMUP:
            continue
        events += step(state, data, i)
        track_drawdown(state, liquidation_equity(state, data, i))
    if not pending:
        return "WAIT_NO_NEW_CANDLE", events
    sides = {e["side"] for e in events}
    if "BUY" in sides:
        return "REBALANCE", events
    if "SELL" in sides:
        return "SELL", events
    return ("HOLD" if state["positions"] else "WAIT"), events


# ------------------------------------------------------------------- replay

def benchmark(data: dict, start: int, end: int) -> dict:
    """Equal-weight buy & hold of the whole universe; FX and spread, no fixed commissions."""
    names = [s for s in INFO if data["closes"].get(s) and data["closes"][s][start] and data["closes"][s][end]]
    if not names:
        return {"mode": "EQUAL_WEIGHT_UNIVERSE", "pnl": 0.0, "return_pct": 0.0, "names": 0}
    slot = INITIAL_CAPITAL / len(names)
    value = 0.0
    for s in names:
        usd = slot * (1 - FX_FEE_PCT) * data["fx"][start]
        qty = usd / (data["closes"][s][start] * (1 + HALF_SPREAD_PCT))
        value += qty * data["closes"][s][end] * (1 - HALF_SPREAD_PCT) / data["fx"][end] * (1 - FX_FEE_PCT)
    return {"mode": "EQUAL_WEIGHT_UNIVERSE_NO_FIXED_FEES", "names": len(names), "pnl": value - INITIAL_CAPITAL,
            "equity": value, "return_pct": (value / INITIAL_CAPITAL - 1) * 100}


def forward_start(state: dict) -> str | None:
    dates = [p["entry_date"] for p in state.get("positions", {}).values()]
    dates += [t["entry_date"] for t in state.get("trades", [])]
    return state.get("forward_start_date") or (min(dates) if dates else None)


def hold_value(data: dict, symbols: list[str], start: int, end: int, fixed_fees: bool) -> float | None:
    """Value in EUR of INITIAL_CAPITAL split equally across symbols at start and held to end."""
    names = [s for s in symbols if data["closes"].get(s) and data["closes"][s][start] and data["closes"][s][end]]
    if not names or not data["fx"][start] or not data["fx"][end]:
        return None
    fee = COMMISSION_PER_ORDER_EUR if fixed_fees else 0.0
    slot = INITIAL_CAPITAL / len(names)
    value = 0.0
    for s in names:
        qty = (slot - fee) * (1 - FX_FEE_PCT) * data["fx"][start] / (data["closes"][s][start] * (1 + HALF_SPREAD_PCT))
        value += qty * data["closes"][s][end] * (1 - HALF_SPREAD_PCT) / data["fx"][end] * (1 - FX_FEE_PCT) - fee
    return value


def forward_benchmarks(state: dict, data: dict, n: int, equity: float) -> dict | None:
    """Same EUR 200, same start day as the forward account, but bought and held."""
    since = forward_start(state)
    if not since or since not in data["dates"]:
        return None
    start, end = data["dates"].index(since), n - 1
    rows = {"atlas": equity}
    rows["equal_weight_18"] = hold_value(data, list(INFO), start, end, fixed_fees=False)
    rows["sp500_fund"] = hold_value(data, [BENCHMARK_FUND], start, end, fixed_fees=True)
    return {
        "since": since,
        "trading_days": end - start,
        **{key: None if value is None else {"equity": value, "pnl": value - INITIAL_CAPITAL,
                                            "return_pct": (value / INITIAL_CAPITAL - 1) * 100}
           for key, value in rows.items()},
        "notes": "Compra e tieni 18: peso uguale, cambio e spread, senza commissioni fisse. "
                 "Fondo S&P 500 (SPY): un acquisto e una vendita con commissione, cambio e spread.",
    }


def run_replay(data: dict, n: int) -> dict:
    replay = blank_state()
    start = next((i for i in range(WARMUP, n) if data["fx"][i]), None)
    if start is None:
        return {"mode": "HISTORICAL_WALK_FORWARD", "available": False}
    curve, events, peak, max_dd = [], [], INITIAL_CAPITAL, 0.0
    for i in range(start, n):
        events += step(replay, data, i)
        equity = liquidation_equity(replay, data, i)
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak * 100)
        curve.append({"date": data["dates"][i], "equity": round(equity, 2)})
    final = curve[-1]["equity"] if curve else INITIAL_CAPITAL
    trades = replay["trades"]
    wins = sum(1 for t in trades if t["pnl"] > 0)
    bench = benchmark(data, start, n - 1)
    years = max((n - start) / 252, 1e-9)
    return {
        "mode": "HISTORICAL_WALK_FORWARD",
        "available": True,
        "uses_future_prices": False,
        "from": data["dates"][start],
        "to": data["dates"][n - 1],
        "equity_liquidation": final,
        "pnl": final - INITIAL_CAPITAL,
        "return_pct": (final / INITIAL_CAPITAL - 1) * 100,
        "annualized_pct": ((final / INITIAL_CAPITAL) ** (1 / years) - 1) * 100 if final > 0 else -100.0,
        "closed_trades": len(trades),
        "orders": len(events),
        "commissions_eur": len(events) * COMMISSION_PER_ORDER_EUR,
        "win_rate": wins / len(trades) * 100 if trades else 0.0,
        "max_drawdown_pct": max_dd,
        "open_positions": sorted(replay["positions"]),
        "benchmark": bench,
        "strategy_vs_benchmark_eur": final - bench.get("equity", INITIAL_CAPITAL),
        "events": [
            {k: e.get(k) for k in ("date", "side", "symbol", "qty", "pnl", "reason")}
            for e in events[-20:][::-1]
        ],
        "equity_curve": curve[::5][-260:] + ([curve[-1]] if curve and (len(curve) - 1) % 5 else []),
        "caveats": [
            "L'elenco dei titoli è stato scelto oggi: aziende che sappiamo essere andate bene (effetto sopravvivenza).",
            "Il filtro sugli utili usa i bilanci attuali, non quelli disponibili in passato.",
            "Il replay è quindi ottimista: conta solo il conto forward da adesso in poi.",
        ],
    }


# ------------------------------------------------------------------- output

def next_rebalance_label(last_month: str | None) -> str | None:
    if not last_month:
        return None
    year, month = map(int, last_month.split("-"))
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return f"{year:04d}-{month:02d}"


def write_outputs(state: dict, data: dict, n: int, decision: str, events: list[dict], replay: dict) -> None:
    i = n - 1
    rate = data["fx"][i]
    equity = liquidation_equity(state, data, i)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(STATE_FILE, json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    holdings = []
    for symbol, p in sorted(state["positions"].items()):
        close = close_of(data, symbol, i) or p["last_close_usd"]
        value = sale_value_eur(p, close, rate)
        holdings.append({
            "symbol": symbol, "name": INFO[symbol]["name"], "sector": INFO[symbol]["sector"],
            "qty": p["qty"], "entry_date": p["entry_date"], "entry_price_usd": p["entry_price_usd"],
            "close_usd": close, "stop_usd": p["stop_usd"], "cost_eur": p["cost_eur"],
            "value_eur": value, "pnl_eur": value - p["cost_eur"],
            "pnl_pct": (value / p["cost_eur"] - 1) * 100 if p["cost_eur"] else 0.0,
        })
    universe = features(data, i, state)
    for row in universe:
        row["held"] = row["symbol"] in state["positions"]
        fundamentals = state.get("fundamentals", {}).get(row["symbol"]) or {}
        row["profit_status"] = fundamentals.get("status", "UNVERIFIED")
        row["net_income_ttm"] = fundamentals.get("net_income_ttm")
    universe.sort(key=lambda r: (r["rank"] is None, r["rank"] or 0, -(r["momentum_pct"] or -1e9)))
    round_trip = 2 * COMMISSION_PER_ORDER_EUR
    slot = INITIAL_CAPITAL / MAX_POSITIONS
    realized = sum(float(t["pnl"]) for t in state["trades"])
    payload = {
        "version": VERSION,
        "test_plan_id": TEST_PLAN_ID,
        "generated_at": now_iso(),
        "mode": "DEMO_ONLY",
        "paper_only": True,
        "real_trading_enabled": REAL_TRADING_ENABLED,
        "broker_verified": BROKER_VERIFIED,
        "capital": INITIAL_CAPITAL,
        "started_at": state["started_at"],
        "cash": state["cash"],
        "equity_liquidation": equity,
        "pnl": equity - INITIAL_CAPITAL,
        "realized_pnl": realized,
        "max_drawdown_pct": state["max_drawdown_pct"],
        "cycles": state["cycles"],
        "last_date": state.get("last_date"),
        "decision": decision,
        "last_events": [{k: e.get(k) for k in ("date", "side", "symbol", "qty", "pnl", "reason")} for e in events],
        "last_rebalance_month": state.get("last_rebalance_month"),
        "next_rebalance_month": next_rebalance_label(state.get("last_rebalance_month")),
        "eurusd": rate,
        "holdings": holdings,
        "positions": state["positions"],
        "trades": state["trades"][-10:][::-1],
        "universe": universe,
        "policy": {
            "max_positions": MAX_POSITIONS,
            "max_per_sector": MAX_PER_SECTOR,
            "keep_rank": KEEP_RANK,
            "momentum": "rendimento 6 mesi escluso l'ultimo mese",
            "trend_sma": TREND_SMA,
            "trend_sma_changed_on": TREND_SMA_CHANGED_ON,
            "trailing_stop_pct": TRAILING_STOP_PCT * 100 if TRAILING_STOP_PCT else None,
            "stop_removed_on": None if TRAILING_STOP_PCT else STOP_REMOVED_ON,
            "rebalance": "primo giorno di borsa del mese",
            "fractional_shares": True,
            "commission_per_order_eur": COMMISSION_PER_ORDER_EUR,
            "fx_fee_pct": FX_FEE_PCT * 100,
            "spread_pct": HALF_SPREAD_PCT * 2 * 100,
            "round_trip_cost_pct_of_slot": (round_trip / slot + 2 * FX_FEE_PCT + 2 * HALF_SPREAD_PCT) * 100,
            "leverage": False,
            "short": False,
            "options": False,
        },
        "forward_benchmarks": forward_benchmarks(state, data, n, equity),
        "historical_replay": replay,
        "data_source": "Yahoo Finance public chart and fundamentals feeds; demo use only",
    }
    DASHBOARD_FILE.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(DASHBOARD_FILE, json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                      encoding="utf-8")


def load_market() -> dict:
    charts, failed = {}, []
    for symbol in INFO:
        try:
            charts[symbol] = fetch_chart(symbol)
        except Exception:
            failed.append(symbol)
    if len(failed) > len(INFO) // 3:
        raise RuntimeError(f"Too many blue-chip feeds unavailable: {', '.join(failed)}")
    try:
        charts[BENCHMARK_FUND] = fetch_chart(BENCHMARK_FUND)
    except Exception:
        failed.append(BENCHMARK_FUND)
    data = build_dataset(charts, fetch_chart(FX_SYMBOL))
    data["failed_feeds"] = failed
    return data


def main() -> None:
    state = load_state()
    data = load_market()
    n = completed_length(data)
    if n < WARMUP + 1 or not data["fx"][n - 1]:
        raise RuntimeError(f"Insufficient completed blue-chip history: {n} days")
    refresh_fundamentals(state)
    decision, events = run_forward(state, data, n)
    write_outputs(state, data, n, decision, events, run_replay(data, n))


if __name__ == "__main__":
    from atlas_checkpoint import cli_main
    raise SystemExit(cli_main(["bluechip"]))
