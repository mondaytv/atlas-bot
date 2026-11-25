"""Twenty-year historical test of the blue-chip PAPER rules (research only).

Runs the exact engine in atlas_bluechip_runner (same step(), same costs) on
the longest daily history Yahoo provides, for a few rule variants, and
compares them with two do-nothing alternatives: equal-weight buy & hold of
the same universe, and buy & hold of an S&P 500 fund (SPY), both in EUR.

Nothing here touches account state. Prints a Markdown report and writes JSON.
Caveats: the universe was chosen in 2026 (survivorship bias); prices are
split-adjusted closes without dividends, for strategy and benchmarks alike.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import atlas_bluechip_runner as bc  # noqa: E402

VARIANTS = [
    ("Regole attuali (media 150 giorni)", {}),
    ("Media 200 giorni (fino al 25/11/2026)", {"TREND_SMA": 200}),
    ("Media 100 giorni", {"TREND_SMA": 100}),
    ("Media 50 giorni", {"TREND_SMA": 50}),
    ("Senza filtro della media", {"TREND_FILTER": False}),
    ("5 titoli", {"MAX_POSITIONS": 5}),
    ("Regole attuali con 1.000 €", {"INITIAL_CAPITAL": 1000.0}),
]
CRISES = [
    ("Crisi 2008", "2007-10-01", "2009-03-31"),
    ("Covid 2020", "2020-02-14", "2020-04-30"),
    ("Ribasso 2022", "2022-01-01", "2022-12-31"),
]
BENCH_SYMBOL = "SPY"
HISTORY_FROM = 946684800  # 2000-01-01; Yahoo returns monthly bars for range=max, so ask by dates


def fetch_daily(symbol: str) -> list[dict]:
    """Daily closes since 2000, requested by explicit dates and checked to really be daily."""
    import time

    import requests

    response = requests.get(
        bc.CHART_URL.format(symbol=symbol),
        params={"period1": HISTORY_FROM, "period2": int(time.time()), "interval": "1d", "events": "history"},
        headers=bc.HEADERS,
        timeout=30,
    )
    response.raise_for_status()
    result = (response.json().get("chart", {}).get("result") or [None])[0]
    if not result:
        raise RuntimeError(f"{symbol} history unavailable")
    quote = result["indicators"]["quote"][0]
    bars = [{"ts": int(ts), "close": float(c)} for ts, c in zip(result.get("timestamp") or [], quote["close"])
            if c is not None and c > 0]
    gaps = sorted(b["ts"] - a["ts"] for a, b in zip(bars, bars[1:]))
    if len(bars) < 500 or gaps[len(gaps) // 2] > 4 * 86400:
        raise RuntimeError(f"{symbol} history is not daily ({len(bars)} bars)")
    return bars


def metrics(curve: list[tuple[str, float]], capital: float) -> dict:
    from datetime import date as _date

    final = curve[-1][1]
    years = max((_date.fromisoformat(curve[-1][0]) - _date.fromisoformat(curve[0][0])).days / 365.25, 1e-9)
    peak, peak_date, max_dd, dd_peak, dd_trough = curve[0][1], curve[0][0], 0.0, None, None
    for date, value in curve:
        if value > peak:
            peak, peak_date = value, date
        dd = (peak - value) / peak * 100 if peak else 0.0
        if dd > max_dd:
            max_dd, dd_peak, dd_trough = dd, peak_date, date
    yearly, prev = {}, capital
    for index, (date, value) in enumerate(curve):
        last_of_year = index == len(curve) - 1 or curve[index + 1][0][:4] != date[:4]
        if last_of_year:
            yearly[date[:4]] = (value / prev - 1) * 100
            prev = value
    crises = {}
    for name, start, end in CRISES:
        window = [v for d, v in curve if start <= d <= end]
        if len(window) > 5:
            top, worst = window[0], 0.0
            for v in window:
                top = max(top, v)
                worst = max(worst, (top - v) / top * 100)
            crises[name] = {"return_pct": (window[-1] / window[0] - 1) * 100, "max_drawdown_pct": worst}
    return {
        "final": final,
        "total_return_pct": (final / capital - 1) * 100,
        "annualized_pct": ((final / capital) ** (1 / years) - 1) * 100 if final > 0 else -100.0,
        "max_drawdown_pct": max_dd,
        "max_drawdown_from": dd_peak,
        "max_drawdown_to": dd_trough,
        "yearly_pct": yearly,
        "crises": crises,
    }


def buy_hold_curve(data: dict, symbols: list[str], start: int, n: int, capital: float) -> list[tuple[str, float]]:
    names = [s for s in symbols if data["closes"].get(s) and data["closes"][s][start]]
    slot = capital / len(names)
    qty = {}
    for s in names:
        usd = (slot - bc.COMMISSION_PER_ORDER_EUR) * (1 - bc.FX_FEE_PCT) * data["fx"][start]
        qty[s] = usd / (data["closes"][s][start] * (1 + bc.HALF_SPREAD_PCT))
    curve = []
    for i in range(start, n):
        value = 0.0
        for s in names:
            close = data["closes"][s][i] or data["closes"][s][i - 1]
            value += qty[s] * close * (1 - bc.HALF_SPREAD_PCT) / data["fx"][i] * (1 - bc.FX_FEE_PCT) - bc.COMMISSION_PER_ORDER_EUR
        curve.append((data["dates"][i], value))
    return curve


def simulate(data: dict, start: int, n: int) -> tuple[list[tuple[str, float]], dict]:
    state = bc.blank_state()
    curve, orders, cash_days, run, longest, run_from, longest_from = [], 0, 0, 0, 0, None, None
    for i in range(start, n):
        orders += len(bc.step(state, data, i))
        curve.append((data["dates"][i], bc.liquidation_equity(state, data, i)))
        if state["positions"]:
            run = 0
        else:
            cash_days += 1
            run_from = data["dates"][i] if run == 0 else run_from
            run += 1
            if run > longest:
                longest, longest_from = run, run_from
    trades = state["trades"]
    stats = {
        "orders": orders,
        "closed_trades": len(trades),
        "win_rate_pct": sum(1 for t in trades if t["pnl"] > 0) / len(trades) * 100 if trades else 0.0,
        "stops": sum(1 for t in trades if t["reason"] == "TRAILING_STOP"),
        "commissions_eur": orders * bc.COMMISSION_PER_ORDER_EUR,
        "all_cash_pct": cash_days / max(n - start, 1) * 100,
        "longest_all_cash_days": longest,
        "longest_all_cash_from": longest_from,
    }
    return curve, stats


def load() -> tuple[dict, int, int]:
    charts, missing = {}, []
    for symbol in list(bc.INFO) + [BENCH_SYMBOL]:
        try:
            charts[symbol] = fetch_daily(symbol)
        except Exception as error:  # report, do not hide
            missing.append(f"{symbol}: {error}")
    if missing:
        print("Feed mancanti:", "; ".join(missing))
    data = bc.build_dataset(charts, fetch_daily(bc.FX_SYMBOL))
    n = bc.completed_length(data)
    first_fx = next(i for i in range(n) if data["fx"][i])
    start = max(bc.WARMUP, first_fx + 1)
    return data, start, n


def num1(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def fmt(value: float, suffix: str = "%") -> str:
    return f"{value:+.1f}{suffix}".replace(".", ",")


def main() -> None:
    data, start, n = load()
    defaults = {k: getattr(bc, k) for k in ("MAX_POSITIONS", "TRAILING_STOP_PCT", "INITIAL_CAPITAL", "TREND_SMA", "TREND_FILTER")}
    results = []
    for label, overrides in VARIANTS:
        for key, value in {**defaults, **overrides}.items():
            setattr(bc, key, value)
        curve, stats = simulate(data, start, n)
        results.append({"label": label, "capital": bc.INITIAL_CAPITAL, **stats, **metrics(curve, bc.INITIAL_CAPITAL)})
    for key, value in defaults.items():
        setattr(bc, key, value)
    capital = bc.INITIAL_CAPITAL
    benches = [
        ("Compra e tieni: tutte le 18", buy_hold_curve(data, list(bc.INFO), start, n, capital)),
        ("Compra e tieni: fondo S&P 500 (SPY)", buy_hold_curve(data, [BENCH_SYMBOL], start, n, capital)),
    ]
    bench_rows = [{"label": label, "capital": capital, **metrics(curve, capital)} for label, curve in benches]
    base, spy = results[0], bench_rows[1]
    beaten = sum(1 for y, v in base["yearly_pct"].items() if v > spy["yearly_pct"].get(y, float("inf")))
    available = {s: next((data["dates"][i] for i in range(n) if data["closes"][s][i]), None) for s in bc.INFO}

    lines = [
        f"# Test storico blue chip · {data['dates'][start]} → {data['dates'][n - 1]}",
        "",
        f"Stesse regole e stessi costi del conto Azioni. Capitale {capital:.0f} € (una riga con 1.000 €). "
        "Prezzi senza dividendi per tutti. Elenco titoli scelto nel 2026: risultato ottimista.",
        "",
        "| Strategia | Valore finale | Totale | All'anno | Calo massimo | Ordini | Tutto in contanti | Più lungo senza azioni |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in results:
        lines.append(f"| {r['label']} | {r['final']:.0f} € | {fmt(r['total_return_pct'])} | {fmt(r['annualized_pct'])} | "
                     f"{fmt(-r['max_drawdown_pct'])} | {r['orders']} | {num1(r['all_cash_pct'])}% | "
                     f"{r['longest_all_cash_days']} sedute (circa {num1(r['longest_all_cash_days'] / 21)} mesi)"
                     f"{' dal ' + r['longest_all_cash_from'] if r['longest_all_cash_from'] else ''} |")
    for r in bench_rows:
        lines.append(f"| {r['label']} | {r['final']:.0f} € | {fmt(r['total_return_pct'])} | {fmt(r['annualized_pct'])} | "
                     f"{fmt(-r['max_drawdown_pct'])} | - | 0% | - |")
    lines += ["", f"Calo massimo regole attuali: da {base['max_drawdown_from']} a {base['max_drawdown_to']}. "
              f"Fondo S&P 500: da {spy['max_drawdown_from']} a {spy['max_drawdown_to']}.", "",
              "## Crisi", "", "| Periodo | Regole attuali | Compra e tieni 18 | Fondo S&P 500 |", "|---|---:|---:|---:|"]
    for name, _, _ in CRISES:
        cells = []
        for r in (base, bench_rows[0], spy):
            c = r["crises"].get(name)
            cells.append(f"{fmt(c['return_pct'])} (calo max -{c['max_drawdown_pct']:.0f}%)" if c else "n/d")
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    lines += ["", f"## Anno per anno (regole attuali battono il fondo S&P 500 in {beaten} anni su {len(base['yearly_pct'])})", "",
              "| Anno | Regole attuali | Compra e tieni 18 | Fondo S&P 500 |", "|---|---:|---:|---:|"]
    for year in base["yearly_pct"]:
        lines.append(f"| {year} | {fmt(base['yearly_pct'][year])} | {fmt(bench_rows[0]['yearly_pct'].get(year, 0))} | "
                     f"{fmt(spy['yearly_pct'].get(year, 0))} |")
    lines += ["", "Prima data disponibile per titolo: " + ", ".join(f"{s} {d}" for s, d in available.items())]
    report = "\n".join(lines)
    print(report)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(report + "\n")
    out = Path(os.environ.get("BLUECHIP_HISTORY_OUT", "bluechip_history.json"))
    out.write_text(json.dumps({"from": data["dates"][start], "to": data["dates"][n - 1], "variants": results,
                               "benchmarks": bench_rows, "first_dates": available}, indent=2, ensure_ascii=False),
                   encoding="utf-8")


if __name__ == "__main__":
    main()
