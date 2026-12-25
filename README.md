# koval-engine

An open-source Python engine for trading strategies. You describe a strategy as a JSON graph of typed blocks. The engine validates the graph, runs it on a simulated broker or an exchange testnet, and hands it to a pluggable backtester.

[![CI](https://github.com/koval-finance/koval-engine/actions/workflows/ci.yml/badge.svg)](https://github.com/koval-finance/koval-engine/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/koval-engine.svg)](https://pypi.org/project/koval-engine/)
[![Python](https://img.shields.io/pypi/pyversions/koval-engine.svg)](https://pypi.org/project/koval-engine/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/koval-finance/koval-engine/blob/main/LICENSE)
[![OpenSSF Scorecard](https://api.securityscorecards.dev/projects/github.com/koval-finance/koval-engine/badge)](https://scorecard.dev/viewer/?uri=github.com/koval-finance/koval-engine)

The package itself cannot place real-money orders. Its built-in brokers are a simulator and the Binance Futures testnet.

## Status

Beta. The current release is `0.12.13`, part of the `0.12.x` series. The public API may change before 1.0, so pin the exact version if you need to reproduce a run.

What runs where:

| | Paper | Binance Futures testnet | Binance Spot Testnet | Binance Spot production |
|---|---|---|---|---|
| Connection to the exchange | Not needed | Built in | Your application provides it | Your application provides it |
| Direction | Long and short; Spot is long only | Long and short | Long only | Long only |
| Entry orders | Market, limit, stop | Market, limit, stop | Market | Market |
| Fixed stop and target | Yes | Yes | Yes | Yes |
| Trailing stop | Yes | Yes | Yes | No |
| Exit on a signal, or no target | Yes (Spot) | No | Yes | No |
| Numeric, condition and level graphs | Yes (Spot) | No | Yes | No |
| Spot DCA and Grid | Yes | No | Yes | No |

- On Binance Spot, Testnet and production, the engine runs the strategy and decides on the orders, protection and accounting. Your application provides the broker object that signs requests and calls the exchange API, because this package ships no Spot client. The interface is in the [Testnet contract](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/spot_testnet_contract.md).
- The Spot Testnet paths are tested with a scripted broker, which proves nothing about how the venue behaves.
- WhiteBIT is supported for market data only.
- Backtests need a separate plugin. See the Backtesting section below.

Release history is in the [changelog](https://github.com/koval-finance/koval-engine/blob/main/CHANGELOG.md).

## Quick start

Requires Python 3.11 or newer.

```bash
python -m pip install koval-engine
```

```bash
koval blocks
koval examples --copy .
koval validate koval-examples/graphs/ema_cross_trend.json
```

`koval blocks` lists the block catalogue. `koval examples --copy .` writes the bundled examples to `./koval-examples/`, so you do not need a checkout. The last command prints `graph is valid`.

## What a strategy looks like

This is the graph you just validated. It goes long when the fast EMA crosses above the slow one and the price is above the 200-period EMA, with a 2% stop, a target at twice the risk, and 1% of equity at risk per trade.

```json
{
  "blocks": [
    {"id": "sig",   "type": "signal.ema_cross", "params": {"fast": 9, "slow": 21}},
    {"id": "trend", "type": "filter.ema_trend", "params": {"period": 200, "direction": "bullish"}},
    {"id": "ent",   "type": "entry.long_only",  "params": {"entry_type": "market"}},
    {"id": "ex",    "type": "exit.fixed_sl_tp", "params": {"sl_pct": 2.0, "risk_reward": 2.0}},
    {"id": "rsk",   "type": "risk.pct_risk",    "params": {"risk_pct": 1.0}}
  ],
  "connections": [
    {"from": "sig",   "to": "trend"},
    {"from": "trend", "to": "ent"},
    {"from": "ent",   "to": "ex"},
    {"from": "ex",    "to": "rsk"}
  ]
}
```

## Features

- Strategies are data. The catalogue has 26 blocks for signals, filters, entries, exits and risk. Under them are 47 typed nodes that you can also wire directly.
- Graph structure and port types are checked before the first bar runs, and the type of every value a node emits is checked while it runs.
- Paper trading fills orders by a documented, versioned rule set and books every cash movement in an append-only ledger.
- A trade can carry the evidence behind it: the indicator values, conditions and signal times that the strategy saw when it decided.
- The optional session journal records candles, decisions, orders, fills and account snapshots with integrity hashes.
- Read-only REST adapters load Binance and WhiteBIT candles into a local Parquet cache.

## Backtesting

This package defines the backtest protocol and does not include a backtester. [koval-backtrader](https://github.com/koval-finance/koval-backtrader) is one, built on Backtrader and licensed under GPL-3.0:

```bash
python -m pip install koval-backtrader
```

The bundled candles are synthetic, so this run works offline:

```bash
koval backtest koval-examples/graphs/ema_cross_trend.json --data koval-examples/data/sample-1h.csv --timeframe 1h
```

[`examples/run_backtest.py`](https://github.com/koval-finance/koval-engine/blob/main/examples/run_backtest.py) does the same through the Python API. Without a plugin, `koval backtest` exits with a message that tells you what to install.

### Writing your own engine

Implement `BacktestEngineProtocol` from `koval.engine.backtest_engine` and advertise a factory in the `koval.backtest_engines` entry-point group:

```toml
[project.entry-points."koval.backtest_engines"]
my-engine = "my_package.engine:create_engine"
```

Select it by its registered name in Python:

```python
from koval.engine.backtest_engine import load_backtest_engine

engine = load_backtest_engine("my-engine")
```

On the command line, the override is a module path whose module exposes `create_engine`:

```bash
KOVAL_BACKTEST_ENGINE=my_package.engine koval backtest graph.json --data candles.csv --timeframe 1h
```

An engine advertises the features it implements. If a graph needs a feature that the engine does not have, the run is refused before it starts. The [runtime and plugin contract](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/runtime_contract.md) has the details.

## Limits

Read this before trusting a number the engine prints.

**Paper simulation.** `PaperBroker` has three versioned profiles:

| Profile | What it does |
|---|---|
| `paper_legacy_v1` (default) | No fees, spread or slippage. Kept so that old runs reproduce. |
| `paper_ohlcv_fixed_v1` | Adds configured costs. Market entries fill at the next open, and protection starts one bar later. |
| `paper_ohlcv_realistic_v2` | Adds configured costs and protects the position from the entry bar. If one bar touches both the stop and the target, the stop wins and the ambiguity is recorded. |

The realistic profile also accepts historical funding, fee schedules, instrument rules, mark prices and a volume budget for partial fills. Evidence you do not supply is reported as `unavailable`, not as an observed zero. Even with all of it, the result is an approximation from OHLCV bars. It does not model the order book or your place in the queue, so real execution can be better or worse.

**Backtest plugins.** Plugins are separate packages with their own licences. The shared fixtures show that two runtimes follow the same rules. They do not show that a simulation matches what an exchange would have filled.

**Sandbox execution.** The Binance USD-M Futures testnet broker accepts market, limit and stop entries, and every entry must have a stop and a target. A partial fill triggers containment: the engine closes what filled and does not keep it as a position. Automated tests use mocked HTTP; an authenticated testnet run is a separate step.

**Fees.** If a venue and market have no built-in fee schedule, you must pass the fees yourself. The engine raises an error and does not assume zero.

**Production.** The built-in broker factory accepts only `paper` and `binance_sandbox`. The `binance_spot_live_internal` contract lets a host application inject its own Spot broker. The host then owns the transport, credentials, durable storage and the decision to trade. Passing the offline tests is not permission to trade. The boundary is enforced in code and pinned by [`tests/safety/`](https://github.com/koval-finance/koval-engine/tree/main/tests/safety).

Nothing here is a forecast or a guarantee of returns.

## Architecture

The core is MIT. Backtest engines are found at runtime through a Python entry-point group, so each one chooses its own dependencies and licence:

```
koval-engine (MIT)  ──entry-point group "koval.backtest_engines"──▶  backtest engine plugin
```

Nothing in this repository imports Backtrader, and [a test](https://github.com/koval-finance/koval-engine/blob/main/tests/test_license_boundary.py) fails the build if that changes.

```
src/koval/
├── engine/      backtest protocol, live engine, paper broker, metrics, account state
├── strategy/
│   ├── base/        DeclarativeStrategy ABC, TradeSetup, EntryConfig
│   ├── helpers/     pure block functions: no framework, no state, no I/O
│   ├── graph/       typed dataflow engine: entities, domains, ports, executor
│   ├── nodes/       typed nodes wrapping the pure helpers
│   ├── presets/     preset graph builders
│   ├── registry.py  BLOCK_CATALOG and STRATEGY_REGISTRY
│   └── schemas.py   Pydantic parameter models per block
├── exchanges/   data adapters, OHLCV cache, sandbox brokers
└── cli/         the `koval` console script
```

## Documentation

| Topic | Document |
|---|---|
| How a bar flows through the system | [Architecture](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/architecture.md) |
| Nodes, ports, position exits, trade evidence | [Graph contracts](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/graph_contracts.md) |
| Numeric values and conditions | [Numeric values](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/numeric_values.md) |
| Level setups: sweep, retest, breakout | [Historical levels](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/historical_levels.md) |
| Spot DCA and Grid | [Spot multi-order](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/spot_multi_order.md) |
| Session journal, run identity, plugin migration | [Runtime contract](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/runtime_contract.md) |
| Injecting a Spot broker | [Testnet contract](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/spot_testnet_contract.md), [production contract](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/spot_production_contract.md) |
| Market data, cache and sandbox brokers | [Exchanges and data](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/exchanges_and_data.md) |
| How realistic the simulation is | [Realism review](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/realism_review.md) |
| Adding a block | [Adding a block](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/adding_a_block.md) |

The [full index](https://github.com/koval-finance/koval-engine/blob/main/agents_docs/README.md) lists the rest.

## Why this engine is open source

A backtest result is a claim about money. When the engine behind it is closed, you have to trust the number without checking what filled, at what price, on which bar and with what fees. With the source open, you can check.

Blocks, exchanges, data sources and the backtest engine are meant to be swappable. That needs public contracts that anyone can implement without asking permission.

The same goes for safety. The transport allowlists and the tests that enforce them are in this repository, so you can verify the limits yourself.

[koval.finance](https://koval.finance) is a separate commercial product built on this engine. It sells hosting, accounts and scale. The engine here is complete without it.

## Contributing

Start with [CONTRIBUTING.md](https://github.com/koval-finance/koval-engine/blob/main/CONTRIBUTING.md). Contributions are accepted under the DCO, so sign your commits with `git commit -s`. Maintainer response is best-effort. If you work with a coding agent, point it at [AGENTS.md](https://github.com/koval-finance/koval-engine/blob/main/AGENTS.md).

Questions, bugs and ideas go to [GitHub issues](https://github.com/koval-finance/koval-engine/issues).

## Security

Report vulnerabilities privately through GitHub, as described in [SECURITY.md](https://github.com/koval-finance/koval-engine/blob/main/SECURITY.md). Please do not open a public issue. A built-in code path that reaches a production trading endpoint is the most serious report this project accepts.

## Licence

MIT. See [LICENSE](https://github.com/koval-finance/koval-engine/blob/main/LICENSE).
