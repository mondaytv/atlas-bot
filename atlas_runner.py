import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path

import requests

STATE_FILE = Path("state.json")
STATUS_FILE = Path("STATUS.md")
EVENTS_FILE = Path("events.jsonl")
DASHBOARD_STATE_FILE = Path("dashboard/state.json")

MAX_UNIVERSE = 25
MIN_QUOTE_VOLUME_EUR = 100000.0
EXCLUDED_BASES = {
    "EUR", "USD", "GBP", "CHF", "JPY", "CAD", "AUD",
    "USDT", "USDC", "EURC", "DAI", "PYUSD", "EURT", "TUSD"
}
INTERVAL = 240
TRADE_EUR = 20.0
MAX_POSITIONS = 2
FEE = 0.0026
SLIPPAGE = 0.0005
RISK_STOP = 0.10
ATR_MULT = 2.0
ADX_MIN = 18.0
ATR_PCT_MIN = 1.0
BREAKOUT_LOOKBACK = 40
EXIT_LOOKBACK = 10
SMA_LEN = 200


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def load_state():
    if not STATE_FILE.exists():
        return {
            "version": "cloud-v1",
            "started_at": now_iso(),
            "initial_capital": 200.0,
            "cash": 200.0,
            "positions": {},
            "trades": [],
            "cycles": 0,
            "max_equity": 200.0,
            "max_drawdown_pct": 0.0,
            "last_cycle": None,
            "last_signals": {},
            "stopped": False,
        }
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def log_event(kind, message, data=None):
    row = {"ts": now_iso(), "kind": kind, "message": message}
    if data is not None:
        row["data"] = data
    with EVENTS_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def discover_eur_pairs():
    r = requests.get(
        "https://api.kraken.com/0/public/AssetPairs",
        timeout=20,
        headers={"User-Agent": "ATLAS-Paper-Bot/1.1"},
    )
    r.raise_for_status()
    payload = r.json()
    if payload.get("error"):
        raise RuntimeError(f"Kraken AssetPairs error: {payload['error']}")

    pairs = {}
    for key, meta in payload["result"].items():
        if meta.get("status") not in (None, "online"):
            continue
        wsname = meta.get("wsname") or ""
        altname = meta.get("altname") or key
        if not wsname.endswith("/EUR"):
            continue
        if ".d" in key.lower() or ".d" in altname.lower():
            continue
        base = wsname.split("/")[0].upper()\n        if base == "XBT":\n            base = "BTC"
        if base in EXCLUDED_BASES:
            continue
        pairs[base] = key
    return pairs


def ticker_quote_volumes(pair_map):
    items = list(pair_map.items())
    out = {}
    for i in range(0, len(items), 20):
        chunk = items[i:i + 20]
        query = ",".join(pair for _, pair in chunk)
        r = requests.get(
            "https://api.kraken.com/0/public/Ticker",
            params={"pair": query},
            timeout=20,
            headers={"User-Agent": "ATLAS-Paper-Bot/1.1"},
        )
        r.raise_for_status()
        payload = r.json()
        if payload.get("error"):
            raise RuntimeError(f"Kraken Ticker error: {payload['error']}")
        result = payload["result"]

        for sym, pair in chunk:
            row = None
            if pair in result:
                row = result[pair]
            else:
                # Kraken may normalize the pair key in the response.
                for k, v in result.items():
                    if k.replace("X", "", 1).replace("Z", "", 1).upper().endswith("EUR"):
                        # fallback by matching last price against requested chunk later is unsafe;
                        # use exact altname/wsname lookups only when available.
                        pass
            if row is None:
                continue
            last = float(row["c"][0])
            base_vol_24h = float(row["v"][1])
            out[sym] = {
                "pair": pair,
                "last": last,
                "quote_volume_eur": base_vol_24h * last,
            }
    return out


def build_universe(state):
    pairs = discover_eur_pairs()
    ticker = ticker_quote_volumes(pairs)

    ranked = sorted(
        (
            (sym, data)
            for sym, data in ticker.items()
            if data["quote_volume_eur"] >= MIN_QUOTE_VOLUME_EUR
        ),
        key=lambda x: x[1]["quote_volume_eur"],
        reverse=True,
    )

    universe = {
        sym: {
            "pair": data["pair"],
            "quote_volume_eur": data["quote_volume_eur"],
        }
        for sym, data in ranked[:MAX_UNIVERSE]
    }

    # Never lose management of an already-open position if it falls out of the top liquid universe.
    for sym, pos in state.get("positions", {}).items():
        pair = pos.get("pair") or pairs.get(sym)
        if pair:
            universe.setdefault(sym, {"pair": pair, "quote_volume_eur": ticker.get(sym, {}).get("quote_volume_eur", 0.0)})

    return universe


def get_ohlc(pair):
    r = requests.get(
        "https://api.kraken.com/0/public/OHLC",
        params={"pair": pair, "interval": INTERVAL},
        timeout=20,
        headers={"User-Agent": "ATLAS-Paper-Bot/1.1"},
    )
    r.raise_for_status()
    payload = r.json()
    if payload.get("error"):
        raise RuntimeError(f"Kraken error: {payload['error']}")
    result = payload["result"]
    key = next(k for k in result if k != "last")
    rows = result[key]
    if len(rows) < SMA_LEN + 5:
        raise RuntimeError(f"Not enough candles for {pair}: {len(rows)}")
    rows = rows[:-1]  # exclude current/incomplete candle
    return [
        {
            "ts": int(x[0]),
            "open": float(x[1]),
            "high": float(x[2]),
            "low": float(x[3]),
            "close": float(x[4]),
            "vwap": float(x[5]),
            "volume": float(x[6]),
        }
        for x in rows
    ]


def sma(values, n):
    if len(values) < n:
        return None
    return sum(values[-n:]) / n


def true_ranges(candles):
    out = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        out.append(max(h - l, abs(h - pc), abs(l - pc)))
    return out


def atr(candles, n=14):
    trs = true_ranges(candles)
    if len(trs) < n:
        return None
    return sum(trs[-n:]) / n


def adx(candles, n=14):
    if len(candles) < n + 2:
        return None
    tr, plus_dm, minus_dm = [], [], []
    for i in range(1, len(candles)):
        cur, prev = candles[i], candles[i - 1]
        up = cur["high"] - prev["high"]
        down = prev["low"] - cur["low"]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
        tr.append(max(cur["high"] - cur["low"], abs(cur["high"] - prev["close"]), abs(cur["low"] - prev["close"])))

    if len(tr) < n * 2:
        return None

    dxs = []
    for end in range(n, len(tr) + 1):
        trn = sum(tr[end - n:end])
        if trn == 0:
            continue
        pdi = 100 * sum(plus_dm[end - n:end]) / trn
        mdi = 100 * sum(minus_dm[end - n:end]) / trn
        denom = pdi + mdi
        if denom:
            dxs.append(100 * abs(pdi - mdi) / denom)

    if len(dxs) < n:
        return None
    return sum(dxs[-n:]) / n


def indicators(candles):
    closes = [x["close"] for x in candles]
    s200 = sma(closes, SMA_LEN)
    prev_s200 = sma(closes[:-1], SMA_LEN)
    slope = ((s200 / prev_s200) - 1) * 100 if s200 and prev_s200 else 0.0
    a = atr(candles, 14)
    a_pct = (a / closes[-1]) * 100 if a else 0.0
    a_dx = adx(candles, 14) or 0.0

    prev_highs = [x["high"] for x in candles[-(BREAKOUT_LOOKBACK + 1):-1]]
    breakout_level = max(prev_highs)
    lower_exit = min(x["low"] for x in candles[-(EXIT_LOOKBACK + 1):-1])

    return {
        "close": closes[-1],
        "high": candles[-1]["high"],
        "low": candles[-1]["low"],
        "candle_ts": candles[-1]["ts"],
        "sma200": s200,
        "slope_pct": slope,
        "atr": a,
        "atr_pct": a_pct,
        "adx": a_dx,
        "breakout_level": breakout_level,
        "exit_level": lower_exit,
        "entry_ok": (
            closes[-1] > s200
            and slope >= 0.0
            and a_dx >= ADX_MIN
            and a_pct >= ATR_PCT_MIN
            and closes[-1] > breakout_level
        ),
    }


def mark_equity(state, market):
    equity = state["cash"]
    for sym, pos in state["positions"].items():
        px = market.get(sym, {}).get("close", pos["entry_price"])
        equity += pos["qty"] * px
    state["max_equity"] = max(state.get("max_equity", equity), equity)
    dd = 0.0 if state["max_equity"] <= 0 else (state["max_equity"] - equity) / state["max_equity"] * 100
    state["max_drawdown_pct"] = max(state.get("max_drawdown_pct", 0.0), dd)
    return equity, dd


def buy(state, sym, sig):
    if sym in state["positions"] or len(state["positions"]) >= MAX_POSITIONS:
        return
    entry = sig["close"] * (1 + SLIPPAGE)
    notional = min(TRADE_EUR, max(0.0, state["cash"] / (1 + FEE)))
    if notional < 5:
        return
    fee = notional * FEE
    qty = notional / entry
    state["cash"] -= notional + fee
    state["positions"][sym] = {
        "symbol": sym,
        "pair": sig.get("pair"),
        "qty": qty,
        "entry_price": entry,
        "entry_notional": notional,
        "entry_fee": fee,
        "cost_total": notional + fee,
        "entry_ts": now_iso(),
        "entry_candle_ts": sig["candle_ts"],
        "high_water": sig["high"],
        "trailing_stop": sig["high"] - ATR_MULT * sig["atr"],
    }
    log_event("BUY", f"{sym} paper BUY", {"entry": entry, "qty": qty, "notional": notional, "fee": fee})


def sell(state, sym, sig, reason):
    pos = state["positions"].get(sym)
    if not pos:
        return
    exit_price = sig["close"] * (1 - SLIPPAGE)
    gross = pos["qty"] * exit_price
    fee = gross * FEE
    net = gross - fee
    pnl = net - pos["cost_total"]
    state["cash"] += net
    trade = {
        "symbol": sym,
        "entry_ts": pos["entry_ts"],
        "exit_ts": now_iso(),
        "entry_price": pos["entry_price"],
        "exit_price": exit_price,
        "qty": pos["qty"],
        "pnl": pnl,
        "reason": reason,
        "fees": pos["entry_fee"] + fee,
    }
    state["trades"].append(trade)
    del state["positions"][sym]
    log_event("SELL", f"{sym} paper SELL: {reason}", trade)


def render_dashboard_state(state, market, equity, dd):
    DASHBOARD_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    realized = sum(t["pnl"] for t in state["trades"])
    wins = sum(1 for t in state["trades"] if t["pnl"] > 0)
    payload = {
        "generated_at": now_iso(),
        "bot": {
            "status": "STOP_RISK" if state.get("stopped") else "ACTIVE",
            "mode": "PAPER",
            "cycles": state.get("cycles", 0),
            "initial_capital": state.get("initial_capital", 200.0),
            "cash": state.get("cash", 0.0),
            "equity": equity,
            "realized_pnl": realized,
            "max_drawdown_pct": state.get("max_drawdown_pct", 0.0),
            "closed_trades": len(state.get("trades", [])),
            "win_rate": (wins / len(state["trades"]) * 100) if state.get("trades") else 0.0,
            "open_positions": len(state.get("positions", {})),
            "max_positions": MAX_POSITIONS,
        },
        "markets": [
            {
                "symbol": sym,
                "price": sig["close"],
                "volume_eur_24h": sig.get("quote_volume_eur", 0.0),
                "sma200": sig.get("sma200"),
                "slope_pct": sig.get("slope_pct", 0.0),
                "adx": sig.get("adx", 0.0),
                "atr_pct": sig.get("atr_pct", 0.0),
                "breakout_level": sig.get("breakout_level"),
                "gate": "PASS" if sig.get("entry_ok") else "WAIT",
            }
            for sym, sig in sorted(market.items(), key=lambda kv: kv[1].get("quote_volume_eur", 0), reverse=True)
        ],
        "positions": [
            {
                "symbol": sym,
                "entry_price": p.get("entry_price"),
                "qty": p.get("qty"),
                "trailing_stop": p.get("trailing_stop"),
                "entry_ts": p.get("entry_ts"),
            }
            for sym, p in state.get("positions", {}).items()
        ],
        "trades": state.get("trades", [])[-20:][::-1],
    }
    DASHBOARD_STATE_FILE.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def render_status(state, market, equity, dd):
    realized = sum(t["pnl"] for t in state["trades"])
    wins = sum(1 for t in state["trades"] if t["pnl"] > 0)
    wr = (wins / len(state["trades"]) * 100) if state["trades"] else 0.0

    lines = [
        "# ATLAS BOT — Cloud Paper Status",
        "",
        f"**Ultimo ciclo:** {state.get('last_cycle')}",
        f"**Stato:** {'STOP RISK' if state.get('stopped') else 'ATTIVO'}",
        f"**Capitale iniziale:** €{state['initial_capital']:.2f}",
        f"**Cash:** €{state['cash']:.2f}",
        f"**Equity:** €{equity:.2f}",
        f"**PnL realizzato:** €{realized:+.2f}",
        f"**Max drawdown:** {state.get('max_drawdown_pct', 0):.2f}%",
        f"**Trade chiusi:** {len(state['trades'])}",
        f"**Win rate:** {wr:.1f}%",
        "",
        "## Mercati / Gate",
        "",
        "| Asset | Prezzo | Vol 24h EUR | SMA200 | Slope % | ADX | ATR % | Breakout | Gate |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for sym, s in sorted(market.items(), key=lambda kv: kv[1].get("quote_volume_eur", 0), reverse=True):
        lines.append(
            f"| {sym} | €{s['close']:.4f} | €{s.get('quote_volume_eur', 0):,.0f} | "
            f"€{s['sma200']:.4f} | {s['slope_pct']:.3f}% | "
            f"{s['adx']:.1f} | {s['atr_pct']:.2f}% | €{s['breakout_level']:.4f} | "
            f"{'PASS' if s['entry_ok'] else 'WAIT'} |"
        )

    lines += ["", "## Posizioni aperte", ""]
    if not state["positions"]:
        lines.append("_Nessuna posizione aperta._")
    else:
        lines += ["| Asset | Entry | Qty | Trailing stop |", "|---|---:|---:|---:|"]
        for sym, p in state["positions"].items():
            lines.append(f"| {sym} | €{p['entry_price']:.4f} | {p['qty']:.8f} | €{p['trailing_stop']:.4f} |")

    lines += ["", "## Ultimi trade", ""]
    if not state["trades"]:
        lines.append("_Nessun trade chiuso._")
    else:
        lines += ["| Asset | PnL | Motivo | Uscita |", "|---|---:|---|---|"]
        for t in state["trades"][-10:][::-1]:
            lines.append(f"| {t['symbol']} | €{t['pnl']:+.3f} | {t['reason']} | {t['exit_ts']} |")

    lines += [
        "",
        "---",
        "Modalità **PAPER ONLY**. Nessun ordine reale e nessuna API privata.",
    ]
    STATUS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    state = load_state()
    market = {}
    universe = build_universe(state)

    for sym, info in universe.items():
        try:
            candles = get_ohlc(info["pair"])
            sig = indicators(candles)
            sig["pair"] = info["pair"]
            sig["quote_volume_eur"] = info.get("quote_volume_eur", 0.0)
            market[sym] = sig
        except Exception as exc:
            log_event("SCAN_ERROR", f"{sym} scan failed", {"error": str(exc)})

    # Manage open positions first
    for sym in list(state["positions"].keys()):
        sig = market.get(sym)
        if sig is None:
            log_event("POSITION_WARN", f"{sym} missing market data; position left untouched")
            continue
        pos = state["positions"][sym]
        pos["high_water"] = max(pos.get("high_water", sig["high"]), sig["high"])
        pos["trailing_stop"] = max(
            pos.get("trailing_stop", 0.0),
            pos["high_water"] - ATR_MULT * sig["atr"],
        )

        if sig["close"] <= pos["trailing_stop"]:
            sell(state, sym, sig, "ATR_TRAILING_STOP")
        elif sig["close"] < sig["exit_level"]:
            sell(state, sym, sig, "DONCHIAN_10_EXIT")

    equity, dd = mark_equity(state, market)
    if equity <= state["initial_capital"] * (1 - RISK_STOP):
        state["stopped"] = True
        log_event("RISK", "Risk stop capitale raggiunto", {"equity": equity, "drawdown_pct": dd})

    # New entries only if risk stop not active
    if not state.get("stopped"):
        for sym, sig in market.items():
            last_sig = state.get("last_signals", {}).get(sym)
            fresh_candle = last_sig != sig["candle_ts"]
            if sig["entry_ok"] and fresh_candle:
                buy(state, sym, sig)

    state["last_signals"] = {sym: sig["candle_ts"] for sym, sig in market.items()}
    state["cycles"] = state.get("cycles", 0) + 1
    state["last_cycle"] = now_iso()

    equity, dd = mark_equity(state, market)
    save_state(state)
    render_dashboard_state(state, market, equity, dd)
    render_status(state, market, equity, dd)
    log_event("CYCLE", "Cloud cycle completed", {"equity": equity, "drawdown_pct": dd})


if __name__ == "__main__":
    main()
