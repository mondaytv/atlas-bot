# ATLAS autonomous research — isolated PAPER ONLY

- Separate experiment; cannot read/write original account files, checkpoints or strategy controls.
- Generates a bounded declarative grammar, not arbitrary Python/LLM-generated executable code. No paid AI service, new dependency, authenticated exchange call or real order.
- Four entry families: breakout, trend, trend pullback, reversal. Mutates prior positive-validation parents, skips all previously tested recipe IDs, canonicalizes unused parameters and removes equivalent training trade paths.
- V1: up to 128 recipes/epoch, top 12 by training -> validation -> 3 nominees frozen before holdout. An epoch needs 660+ common closed 4h bars across BTC/ETH/XRP/SOL/LINK EUR. Initial REST history is about 120 days; cache extends it without inventing missing candles.
- Future epochs require at least 140 new holdout bars and free shadow slots. The previous holdout may enter subsequent training; it is never reused as a new holdout. Historical splits are chronological evidence, not genuine future validation.
- Every attempt, recipe ID, data hash, policy hash, periods, rejected gate, behavioral duplicate and pre-holdout nomination is retained in `state.json` on **private branch `research-state`**. No deletion of failed accounts/trades. Git history preserves all checkpoints; in-file candle cache capped at 2160 bars/asset.
- One €1000 diagnostic account per nominee, €100 order, one long-only cash position, no leverage. These balances are NOT part of the original €7000. Exploratory nominees can fail historical gates; label explicitly says NOT VALIDATED. No forced entry.
- Historical execution: previous completed candle -> next open; explicit 0.05% slippage/side, 0.8% fee/side, stop before target if both touched; double-slippage stress. No historical bid/ask, depth or 24h ticker reconstruction is claimed.
- Forward execution: observed public depth VWAP + original 0.02% latency buffer, 0.8% fee/side; no double counting fixed historical slippage. Same original spread/depth/volume/impact entry filters. No fallback fill without a fresh order book. Stops execute only at observed check prices, not retroactive candle prices; checks every 4 hours, not continuous execution.
- Entire future account starts at nomination time. No entry until a candle completes after nomination. Missed runs do not backfill entries. Exit can occur at a fresh observed book even when the entry liquidity filters fail; unavailable book leaves an explicit stale/blocked position. Stops do not guarantee execution or maximum loss.
- Future eligibility requires 28+ days, 10+ closures, positive net, PF≥1.15, max DD≤12%, single winning trade≤50%, winning asset≤65%, same-period equal-weight €100-notional buy&hold comparison, all historical gates and positive double-slippage holdout. `RESEARCH_QUALIFIED` is a research label, never authority for real trading or transfer to frozen models. Multiple testing is disclosed; no significance/profit certainty claimed.
- Separate research-only kill: peak drawdown≥7%, or ≥5 closes and ≥3 consecutive losses; stop fresh entries, close at next available observed book, keep all evidence. Retire after 56 days, without resetting or deleting the account. These criteria do not affect original models.
- Losses preserve entry indicators and reason. Stopped recipes enter permanent failure memory; descendants have new IDs and must repeat validation. An epoch can produce zero qualified strategies.
- Policy is hashed into state; editing it fails closed pending an explicit migration/new experiment, never silently reinterprets old accounts.

## Cloud operation

`../.github/workflows/atlas-research.yml`: own concurrency, every four hours at minute 43, manual and source-change triggers, timeout 8 minutes. Normal runs aim to finish in a minute, roughly 180 Linux billed minutes/30 days at six one-minute runs/day; actual duration, reruns and shared account quota determine cost. No paid service configured. GitHub schedules may be delayed/dropped; snapshot becomes stale after eight hours. This is not a real-time SLA.

1. Checkout code from `main`, private state from `research-state` (or create orphan on first run).
2. Run deterministic offline tests, fetch only public market data, run one idempotent 4h bucket.
3. Atomically replace the complete research `state.json`; commit state + derived reports together.
4. Push the **existing commit** with parent compare, retries and no force/rebase/merge. On uncertain push, never rerun the engine.
5. Mirror only `research.json` and `README.md` to **public dashboard branch `research`**, using the existing `DASHBOARD_TOKEN`. Neither original workflow nor branch `data` is touched.
6. Always upload an independent checkpoint artifact for recovery, retention seven days. Public mirror derives from authoritative private state; mirror failure does not rerun/resimulate private accounts.

Secrets are passed via checkout credential handling, never printed or written into reports. No notifications or Telegram configuration changed.

## Commands

```sh
python -m unittest discover -s research/tests -v
python -m py_compile research/atlas_research.py research/publish.py
python research/atlas_research.py --state-dir /separate/research-state
python research/atlas_research.py --state-dir /separate/research-state --report-only
```

Run only one writer per state directory (workflow concurrency provides this in cloud). Never use the original ATLAS root as `--state-dir`. `--report-only` makes no network calls and does not alter state.

## Autonomous formula discovery

- `discovery_rules.py` defines a declarative indicator vocabulary. `evolve_research.py` visits new combinations of two to four conditions every five-minute pass, with AND/OR composition and simulated exit parameters.
- Entry formulas use an injective catalogue traversal. Persistent `evolution-memory.json` stores the search cursor, training elites, failed trade fingerprints and saved candidates. Retries in the same slot reuse the completed batch. A new dataset context archives the previous search summary.
- Each pass generates up to 512 entry formulas. Equivalent entry paths are collapsed before cost-aware simulations. Up to three new training candidates are rechecked. Failed historical behavior is retained and excluded from subsequent candidate selection.
- Historical rechecks guide this adaptive search and are reused. They are selection evidence. Future PAPER remains the independent operational test.
- The public runner publishes typed proposals. The private engine validates the grammar and dataset/policy hashes, recomputes historical results, and applies the existing screening gates before admission.
- A passing candidate enters the dedicated screening PAPER slot. If its latest closed four-hour candle already signals and the current book passes execution filters, it can enter at the observed book with the actual admission timestamp. Every account and closed trade is retained.
- The relay requests private verification after proposal publication and only while the screening PAPER slot is free. The seven original accounts and their parameters remain separate.

## Unfiltered exploratory future PAPER

- `explore_research.py` adds a separate `UNFILTERED_EXPLORATORY_PAPER` lane in the public five-minute runner. It uses the new entry formulas and sampled exit combinations in catalogue order, independent of historical profitability, regime, admission gates and drawdown/loss-streak kill criteria.
- Up to 64 independent diagnostic accounts run concurrently on the five configured public Kraken/EUR feeds. Each starts with EUR 1,000 and uses the existing EUR 100 position size and frozen execution costs. These accounts are excluded from the original seven-account equity and the qualified screening lane.
- Each formula still needs a genuine signal on a fresh completed 4h candle. Entries and exits use the observed current book with volume-weighted depth, latency buffer and 0.8% fee per side. Risk-filter reasons are recorded but do not veto entry. Invalid/stale books, insufficient executable depth and insufficient virtual cash prevent fabricated/unfunded fills.
- Position exits remain the sampled stop, target and time limit. A declining account continues without a performance kill switch; no losses or balances are reset. A sampling slot becomes reusable after 10 closes or 28 days, only when flat. Completed/exhausted accounts and all closed trades stay in `exploration-state.json` on `research-monitor`.
- Book/exit monitoring occurs every five minutes, so intervening market touches are not assumed to have filled. The state has per-slot idempotency and a frozen separate contract; incompatible changes fail without resetting the ledger.
- `screening-5m.json.exploration` publishes the report. The Agent IA and Laboratory pages show the same report, fresh/stale status, separate net P&L, entries, closes, risk diagnostics and exact formulas. Observed execution losses are evidence, never automatic validation or an instruction to trade real capital.
- Historical screening continues across the finite indicator/exit catalogue; 64 live samples are not exhaustive concurrent forward tests. Results from repeated historical search remain subject to selection bias.

## Laboratory V2: separate diversified protocol

- New files `lab_v2_rules.py`, `lab_v2.py`; separate `lab-v2-state.json` on `research-monitor`, exposed as `screening-5m.json.lab_v2`. No migration/reset of V1, original accounts, existing positions or their policies. Both versions keep running for comparison.
- The explicit versioned protocol caps V2 at 64 independent EUR 1,000 diagnostic accounts, EUR 100 per position, at most four admissions per five-minute check and 16 per completed four-hour signal cohort. Caps of 13 per asset and 16 per strategy family reserve diversity. Resource limits do not authorize shared capital or real trading. Those features and measured-correlation gating remain disabled.
- Four generation pools (trend, breakout, pullback, reversion) receive equal proposal budgets. When usable parents exist, half of that family's proposals refine prior observations and half explore new formulas. Parent selection uses closed V1 results and **completed** V2 cohorts; ongoing V2 future outcomes are sealed from optimization. Parent scores are explicitly shrunk for small samples and are not profitability claims. Mutations create a new identity and never edit a nominated formula.
- Semantic normalization removes dominated predicates and rejects contradictory AND / tautological OR formulas and rules reduced to a single redundant predicate. Training-only frequency checks remove constant/near-constant paths; behavior fingerprints deduplicate equivalent training entry paths. Exit combinations use the unchanged cost-aware simulator. Forward sampling additionally avoids identical observed entry histories with the same asset and exits.
- Search uses only the private artifact's authorized training prefix, independent of appended future cache values. A first chronological training segment selects proposals; three disjoint subsequent windows diagnose temporal consistency. All these historical windows are reused, are affected by multiple selection, and are **not** called an untouched final holdout. Historical performance does not veto exploratory PAPER admission.
- The final evaluator starts with each actual V2 observed-book admission. Recipe hash and nomination timestamp are fixed. No backdated fill, unfinished candle or live-regime veto; missing executable books block invented fills. V2 keeps 0.8% fee per side, depth-weighted fills, spread and the existing latency buffer. Only fresh quotes observed **after** historical computation are used in production.
- Each account needs the unchanged future criteria (28 days and ten closed trades minimum) before assessment; criteria met is not a statistical guarantee. Flat accounts with insufficient samples after 56 days are retained as incomplete; insufficient virtual cash is recorded without resetting losses. The existing stop, target and sampled time exit govern open positions. No performance kill is introduced into this exploratory lane.
- V2 records entry/exit observed mids. Accounting identity per close: `net = mid_market_component - execution_drag - fees`; `gross_fill_pnl = net + fees`. These components are accounting attribution, not proof of economic causality. V1 lacks historical observed mids: its market/impact components stay unknown; only recorded fee and gross/net fill figures are available.
- Same-start, same-EUR-100-notional buy-and-hold benchmark uses observed entry and current liquidation costs; cash assumes zero return without interest. UI separates V1/V2 totals, sampling, generation vs refinement, rejected formula categories, historical diagnostics, sealed future gates, closed trade attribution and benchmark comparisons.
- Offline: `python -m unittest discover -s research/tests -v`. Optional NumPy/Numba tests skip in the dependency-free private job; the public runner uses the existing pinned dependencies. Running V2 requires a **separate** state/output directory and the restricted read-only checkpoint artifact. A changed protocol/policy fails without resetting accounts.
