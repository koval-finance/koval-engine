# koval-engine

An open engine for building and validating trading strategies as dataflow graphs. Validate strategies, run paper simulations, and integrate a pluggable backtest engine. Built-in brokers provide no production trading transport.

[![CI](https://github.com/koval-finance/koval-engine/actions/workflows/ci.yml/badge.svg)](https://github.com/koval-finance/koval-engine/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/koval-engine.svg)](https://pypi.org/project/koval-engine/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/koval-finance/koval-engine/blob/main/LICENSE)
[![OpenSSF Scorecard](https://api.securityscorecards.dev/projects/github.com/koval-finance/koval-engine/badge)](https://scorecard.dev/viewer/?uri=github.com/koval-finance/koval-engine)

## Status

Beta. This is the `0.12.x` series and the public API may change before 1.0.

Version 0.12 adds protocol 2 with explicit warmup/evaluation boundaries and a
synchronous runtime journal for auditable host archives. It also strengthens
WhiteBIT acquisition coverage, execution-evidence validation, uncertain sandbox
entry containment, and trade narratives.
The 0.12.1 patch adds an optional backtest preparation hook that computes exact
finite-window EMA/RSI/ATR values for built-in graph nodes in batch. It also
hardens evidence decoding, fill causality, funding-grid validation and WhiteBIT
fee conversion without changing the engine protocol or fill profiles.
The 0.12.2 patch stops a venue hole outside the requested range from failing
later OHLCV cache reads; holes inside the range still fail closed.
The 0.12.4 release adds the `policy.cooldown` node, which blocks re-entry for a
configured number of bars after a position closes, and an optional `max_atr_pct`
cap on the ATR volatility policy. Graphs that do not set the cap serialize
exactly as before.
It adds an optional `trail_pct` to `exec.order_constructor`, which
trails the stop behind the bar close on native typed graphs. Graphs that do not
set it serialize exactly as before. It also provides a historical position-exit
intent and explicit disabled take-profit, guarded by plugin capabilities.
The engine protocol remains 2; MIT paper and sandbox execution remain
bracket-only. These changes include the earlier unpublished 0.12.3 candidate.
The 0.12.5 patch makes Spot paper cash availability and entry affordability use
unspent quote cash (`balance - margin_used`). Unrealized PnL changes equity
without changing purchase capacity; Futures accounting remains unchanged.
Version 0.12.6 adds a transport-free, explicitly injected Binance Spot Testnet
contract for market BUY and fixed linked SELL stop/target protection, with exact
Spot accounting and public exposure recovery. It requires a host-owned gateway;
the built-in factory still refuses this target. See the
[Spot Testnet contract](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/spot_testnet_contract.md).
It also fixes Spot history pagination, polling-feed failure/stop handling,
UTC daily risk baselines, paper protection chronology and exact Spot residuals.
These accounting and simulation corrections can change prior results; retain
the exact engine and plugin versions when reproducing a run.
Version 0.12.7 adds bounded Spot DCA/Grid contracts and a dedicated paper lane,
historical numeric values, ADX/relative volume, condition hold/edge nodes, and
frozen historical level setups. Historical features require independently
verified plugin support; graph fixtures and checkpoints do not certify adapter
execution or resume. The engine protocol remains 2, and the existing sandbox
and injected Spot Testnet execution boundaries remain unchanged.
Version 0.12.8 adds an explicit host-owned `binance_spot_live_internal` v2 port,
with bound account/session/software identity, entry halt, observation, bounded
supervision, host-authorized residual disposal, terminal custody and verified
archive restore. It provides no transport or credentials; the built-in factory
still accepts only `paper` and `binance_sandbox`, and Spot Testnet retains v1.
Hosts must independently validate durable storage, authority and venue behavior;
offline conformance does not authorize trading. See the
[Spot production contract](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/spot_production_contract.md).
Version 0.12.9 corrects injected Spot trades that end with sub-step dust or fill
across several venue trades, and refuses unaffordable entries without ending the
session. It adds immutable production archive input, per-observation record and
read callbacks, and an optional Spot Testnet entry-admission callback. Batch
observation and phase admission ship as experimental profiles that a host must
select explicitly. Transport boundaries and the engine protocol are unchanged.
Version 0.12.10 runs historical numeric, condition and level graphs on the built-in
paper broker, for Binance Spot with `paper_ohlcv_realistic_v2` and the default
1000-candle window. `LiveEngine.paper_capabilities()` reports what paper executes.
Sandbox and production brokers still refuse these graphs. The condition and level
capability reports now list `paper`; hosts that compare them exactly must update.
Version 0.12.11 runs the same graphs and the scoring chain on an explicitly injected
Spot Testnet broker, still with one market BUY and one fixed linked stop/target.
`LiveEngine.spot_testnet_capabilities()` reports it, and both capability reports list
`binance_spot_testnet`. This is tested with a scripted broker, not against a venue, and
Testnet candles are not real market candles.
Version 0.12.12 adds position management to paper and to an injected Spot Testnet broker:
`trail_pct`, `exec.position_exit` and a disabled take-profit, in every combination.
`LiveEngine.resume_spot` continues a Testnet strategy after a restart. Production still
refuses all three.
Version 0.12.13 runs the bounded Spot DCA/Grid recipes for long sessions on paper and,
with `SpotVenueSessionV1` and a broker that the host injects, on Spot Testnet. The engine
still ships no exchange transport, and the Testnet session is tested with a scripted
exchange. A Grid start that cannot be followed is now a recorded refusal instead of an
error, also in backtests.
See the [runtime and plugin migration contract](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/runtime_contract.md)
and the [execution realism review](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/realism_review.md).

## Quick start

```bash
python -m pip install koval-engine
```

From a source checkout, use `python -m pip install -e ".[dev]"` instead.

```bash
koval blocks
koval examples --copy .
koval validate koval-examples/graphs/ema_cross_trend.json
```

The examples ship inside the package, so this works straight from a `pip install` with no checkout. `koval examples --copy .` writes an editable copy into `./koval-examples/`; `koval examples` on its own just prints where the bundled originals live.

## Backtesting

`koval blocks` and `koval validate` are provided entirely by this MIT package. Backtesting requires a separately installed engine that implements the public plugin protocol. After installing a compatible engine, an offline run uses the bundled synthetic candles:

```bash
koval backtest koval-examples/graphs/ema_cross_trend.json --data koval-examples/data/sample-1h.csv --timeframe 1h
```

The same run through the Python API is in [`examples/run_backtest.py`](https://github.com/koval-finance/koval-engine/blob/main/examples/run_backtest.py).

## Position exits and optional targets

A compatible backtest plugin must implement and advertise `position_exit_v1` and/or
`optional_take_profit_v1`. MIT LiveEngine runs both on the built-in paper broker, for
Binance Spot with `paper_ohlcv_realistic_v2` and leverage 1, and on an explicitly
injected Spot Testnet broker. Every other broker is refused before opening execution
resources.

This minimal exit branch uses the existing strict bearish EMA policy:

```json
{
  "blocks": [
    {"id": "ema_exit", "type": "policy.ema_trend", "params": {"period": 50, "direction": "bearish"}},
    {"id": "close_long", "type": "exec.position_exit", "params": {}}
  ],
  "connections": [
    {"from": "ema_exit", "from_port": "policy", "to": "close_long", "to_port": "condition"}
  ]
}
```

Add this branch beside a native entry graph. The terminal's output port is
`exit`. Only an identified current long with `close < EMA` emits a request;
equality or insufficient history emits none. The host calls existing
`on_open_position(trade_id, setup)` / `on_close_position(trade_id, result)` hooks,
injects size/direction, and calls `on_bar()` while open.
`get_position_exit_request()` reads the cached evaluation without stepping again.
The separate request is:

```python
from koval.strategy.graph.entities import PositionExitRequest

request = PositionExitRequest(
    bar_index=100,
    timestamp_ms=1_800_000_000_000,
    source_node_id="close_long",
    symbol="ETHUSDT",
    position_id=7,
    position_side="long",
    quantity_fraction=1.0,
    order_type="market",
    reason="signal",
    decision_context=None,  # Actual observations are supplied when recorded.
)
```

The actual quantity is position 7's remaining inventory, resolved by the host.
`StepResult.position_exits` is independent of entry orders. Exit evidence
preserves consumed EMA/close values, source IDs and clocks independently of
original entry evidence. The host owns pending-close deduplication and
next-open execution; a request is not a fill.

To disable a native constructor's target, use these parameters:

```json
{"sl_pct": 2.0, "risk_reward": 2.0, "tp_pct": null, "risk_pct": 1.0, "leverage": 1.0, "entry_type": "market", "take_profit_mode": "disabled"}
```

With close 100 and account value 10,000, the long `OrderRequest` has stop 98,
quantity 50, `target_price=None` and `take_profit_mode="disabled"`.
GraphStrategy passes the same mode to:

```python
from koval.strategy.base.trade_setup import TradeSetup

setup = TradeSetup(
    direction="long",
    entry_price=100,
    stop_loss=98,
    take_profit=None,
    size=50,
    entry_type="market",
    take_profit_mode="disabled",
)
```

Non-null TP conflicts with disabled and fails validation. Missing/default
`bracket` retains explicit TP or RR fallback (target 104 here);
`tp_pct=null` alone does not disable it. Default bracket is omitted from
parameter/order dumps, preserving old saved graphs and normalized hashes.
`required_execution_capabilities()` returns a `frozenset` of graph requirements,
empty for legacy strategies. MIT negotiation derives requirements even without
explicit run flags. See [graph contracts](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/graph_contracts.md)
for schemas and host requirements. Plugin adoption and published package
availability must be verified separately.

## Why this engine is open source

A backtest result is a claim about money. When the engine that produced it is closed, the reader is asked to trust the number without being able to check how it was computed — what filled, at what price, on which bar, with what fees. Publishing the engine turns that claim into something a skeptic can audit.

The platform's premise is pluggability: blocks, exchanges, data sources, and the backtest engine itself are meant to be swappable. That only works if the contracts are public and a third party can implement one without asking permission. A closed engine with a plugin API is a plugin API in name only.

The built-in transport restriction is worth something only if it is verifiable. This repository publishes the allowlists and the tests that enforce them ([`tests/safety/`](https://github.com/koval-finance/koval-engine/tree/main/tests/safety)), so the guarantee is evidence rather than a promise.

Finally, keeping the engine separate from the hosted product keeps the open version complete. The commercial product sells hosting, accounts, and scale — not the ability to compute a moving average.

## What it does

- **Strategies as graphs.** A strategy is a JSON graph of typed nodes, not a subclass. 26 blocks in the compatibility catalogue compile onto 37 typed nodes across the FACT / STATE / POLICY / INTERPRETATION / EXECUTION domains.
- **Validated dataflow execution.** Graph structure, port compatibility, and emitted entity types are checked at their execution boundaries.
- **Backtesting** through a pluggable engine protocol.
- **Paper trading** against a simulated broker with a documented fill ruleset.
- **Non-production execution.** Binance Futures testnet is supported. WhiteBIT market data is read-only; execution is disabled because WhiteBIT has no verified public sandbox.
- **Market data** via read-only REST adapters with a local Parquet OHLCV cache.

## What it does not do

Read this before trusting a number it prints.

- **Paper simulation.** `PaperBroker` ships three versioned profiles. `paper_legacy_v1` (the default) preserves the original cost-free behavior. `paper_ohlcv_fixed_v1` preserves execution contract v1, including next-open market entries and one-bar-delayed protection. `paper_ohlcv_realistic_v2` activates protection on the entry bar, records unresolved same-bar ambiguity, resolves it stop-first, and handles favorable limit gaps at the favorable open without violating the limit after costs. A market fill already beyond its bracket is contained at the same market reference rather than an unreachable stop or target. The broker sizes and reconciles from actual fills through an append-only cash ledger.
- **Optional execution evidence.** A v2 paper run can receive historical funding, fee schedules, instrument constraints, mark prices, and a lagged impact calibration. Supplied evidence is identified on fills and in resolved metadata; missing evidence is reported as `unavailable`, not silently treated as observed zero. Instrument rules can quantize or reject orders, mark prices can trigger maintenance-margin liquidation under the currently supported single-position cross-margin model, and one shared bar-volume budget can produce partial fills with explicit remainder and protection policies.
- **Auditable runtime inputs.** An optional explicit runtime contract separates warmup from evaluation and fixes initial risk baselines and replay endings. A synchronous host archive callback exports full OHLCV, decisions, executions, cashflows and account snapshots with ordered IDs and integrity hashes. Archive storage and broker restart recovery remain the host's responsibility.
- **Backtest plugins.** Plugins remain separate packages. `EngineRunSpec` can request an execution-contract version and named capabilities; negotiation fails closed when a plugin cannot honor them. Passing the same public fixtures and archived evidence proves that runtimes followed the same declared deterministic rules. It does not prove that an OHLCV simulation reproduced a real exchange's order-book queue or historical account fill.

- **Sandbox execution.** The built-in Binance USD-M Futures testnet broker accepts market, limit and stop entries. Conditional orders use Algo Service by default and fills are read from the triggered child order. Every entry requires a full stop-loss/take-profit bracket, and protection is confirmed immediately after a full fill; a working entry is supervised independently of blocked or retrying market-data requests. Venue commissions are read from `userTrades` and are never converted from another asset. A partial fill triggers containment instead of being adopted as a running strategy position. Signed requests support measured server-time skew; excessive skew and exhausted market-data retries fail with stable reasons.
- **Execution scope.** The CLI and built-in Binance sandbox broker target futures. Data adapters serve both spot and futures, selected by `exchange_type`. Fees for a venue and market without a built-in schedule must be passed explicitly — `resolve_execution_settings` raises rather than defaulting to zero. Paper supports long-only spot at leverage one; the built-in exchange sandbox does not execute spot orders.
- **No built-in production trading transport.** The built-in factory allows only `paper` and `binance_sandbox`; explicit host-owned `binance_spot_testnet` injection follows the narrow published contract. The explicit host-owned `binance_spot_live_internal` port follows the
  [production contract](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/spot_production_contract.md)
  and provides no transport or credentials. WhiteBIT execution fails closed. These boundaries are enforced in code and pinned by safety tests.

Paper session metadata includes content identities for actual primary/warm-up
candles and supplied execution evidence. Set `LiveEngineConfig.exchange` (or use
a factory-built broker) to name the venue. Unknown-venue runs are explicitly not
comparable. `identified_simulation` means the inputs are identified, not that
all evidence was available or archived. The host must retain the exact inputs.
Nonzero cancellation/replacement latency and non-unit contract multipliers are
rejected by the current paper broker. Authenticated testnet acceptance is
separate from the automated HTTP-mock suite.

Even the richest paper profile is a calibrated OHLCV proxy, not an order-book or queue-position simulator. Latency values are deterministic assumptions, and a bar's volume does not show which liquidity was available at a particular price. Results may overstate or understate actual execution. Treat them as reproducible research evidence, not as a forecast or guarantee of returns.

## Architecture

The core is MIT. Backtest engines are separate plugins discovered at runtime through a Python entry-point group, so implementations can choose their own dependencies and licence:

```
koval-engine (MIT)  ──entry-point group "koval.backtest_engines"──▶  compatible engine plugin
```

Nothing in this repository imports Backtrader, and a test ([`tests/test_license_boundary.py`](https://github.com/koval-finance/koval-engine/blob/main/tests/test_license_boundary.py)) fails the build if that ever changes. The separation lets the core stay MIT while supporting independently distributed engines.

```
src/koval/
├── engine/      backtest protocol, live engine, paper broker, metrics, account state
├── strategy/
│   ├── base/        DeclarativeStrategy ABC, TradeSetup, EntryConfig
│   ├── helpers/     pure block functions — no framework, no state
│   ├── graph/       typed dataflow engine: entities, domains, ports, executor
│   ├── nodes/       typed nodes wrapping the pure helpers
│   └── registry.py  BLOCK_CATALOG and STRATEGY_REGISTRY
├── exchanges/   data adapters, OHLCV cache, sandbox brokers
└── cli/         the `koval` console script
```

## Installing a backtest engine

`koval blocks` and `koval validate` work standalone. `koval backtest` needs a separately installed engine. Without one, the CLI exits with an actionable error rather than a traceback.

To write your own, implement `BacktestEngineProtocol` from `koval.engine.backtest_engine` and advertise a factory in the `koval.backtest_engines` entry-point group:

```toml
[project.entry-points."koval.backtest_engines"]
my-engine = "my_package.engine:create_engine"
```

Python callers can select that registered name explicitly:

```python
from koval.engine.backtest_engine import load_backtest_engine

engine = load_backtest_engine("my-engine")
```

The command-line override is instead an importable module path whose module exposes `create_engine`, for example:

```bash
KOVAL_BACKTEST_ENGINE=my_package.engine koval backtest graph.json --data candles.csv --timeframe 1h
```

Because the protocol is public, an engine written this way needs no coordination with this project.

## Contributing

See [CONTRIBUTING.md](https://github.com/koval-finance/koval-engine/blob/main/CONTRIBUTING.md). Contributions are accepted under the DCO — sign commits with `git commit -s`. Maintainer response is best-effort. Working with a coding agent? Point it at [AGENTS.md](https://github.com/koval-finance/koval-engine/blob/main/AGENTS.md) — most tools read it automatically.

## Security

See [SECURITY.md](https://github.com/koval-finance/koval-engine/blob/main/SECURITY.md). Report vulnerabilities privately through GitHub, not in a public issue. Any code path that could reach a real-money endpoint is the highest-severity report this project accepts.

## Licence

MIT — see [LICENSE](https://github.com/koval-finance/koval-engine/blob/main/LICENSE).

## Hosted product

[koval.finance](https://koval.finance) is a separate commercial hosted product built on this engine.

## Historical trade explanations

Graph strategies can attach an optional versioned `decision_context` to each
`TradeSetup`: actual observed indicator values, checked conditions, original
signal times, and initial risk sizing. Supported founder blocks record these
during evaluation; missing observations remain explicit. Execution plugins can
preserve this snapshot alongside their own order/fill ledger. Historical price
bars alone cannot prove a live fill or profitability.

For charting, `koval.strategy.graph.series.strategy_indicator_series` returns
timestamped **derived** RSI, EMA, MACD and ATR series from saved graph parameters
and supplied candles. This is separate from the recorded decision snapshot.
See [the graph contract](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/graph_contracts.md) for timing and history
semantics.

### Historical numeric graph primitives

Historical condition gates add `source.value(component="adx")` (Wilder, default 14,
dimensionless) and `component="relative_volume"` (current volume / preceding 20
confirmed bars, ratio). Existing `bb.width_pct` supplies BB compression.
`state.condition_hold(bars=N)` requires 1..400 consecutive ready true conditions;
`fact.condition_edge` emits one bullish event on consecutive ready false -> true.
Hold3 emits false/false/true on three true inputs and its edge fires on the third.
Unavailable input stays null and resets state. These gates do not change fills,
fees, budgets or order priorities.

`koval.strategy.graph.condition_history.condition_capabilities()` exposes
versioned historical condition schemas/formulas/state. `graph_condition_history_requirements(graph)`
separates physical retained rows from temporal replay latency. Extended source
demand >1000 refuses at graph assembly; streamed hold latency can exceed 1000.
Plugin negotiation remains `numeric_values_v1`; new schema discovery certifies
engine semantics only. Adapter execution/resume and app adoption still require
independent verification. Live and alternate contexts remain closed.
The packaged `examples/graphs/historical_condition_hold_edge.json` graph and
`examples/runtime/historical_conditions_v1.json` literal replay fixtures show
the public interfaces without an execution terminal.

Primary-feed OHLCV, EMA, ATR, Bollinger and previous-channel values can feed typed
comparisons, signed distance and consecutive crossings. The explicit condition
policy bridge can feed existing entry/position-exit consumers. These new graphs
require `numeric_values_v1` from the historical host. MIT LiveEngine runs them on the
built-in paper broker for Binance Spot with `paper_ohlcv_realistic_v2`, using
candle-close availability; receive time is evidence kept by the host. An injected Spot
Testnet broker runs them in the same scope without a cost profile; sandbox and
production brokers still refuse them. `LiveEngine.paper_capabilities()` and
`LiveEngine.spot_testnet_capabilities()` report what each executes.
See [numeric contracts](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/numeric_values.md) for readiness, exact APIs,
ideal-close timing, history budgets and execution limitations.

## Frozen historical level setups

One `state.level_setup` owner freezes causal price bounds at a trigger close and
consumes at most one later bullish opportunity after sweep reclaim, breakout retest
or breakout. Strict schemas, inclusive expiry, primary-gap/price invalidation,
bounded validated checkpoints and semantic/history discovery are documented in
[the level contract](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/historical_levels.md).
This is primary historical ideal-close semantics; plugin execution and resume are
not certified by the semantic report. No new order, stop, sizing or detector exists.
