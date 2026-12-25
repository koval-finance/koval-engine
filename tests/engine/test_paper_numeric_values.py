"""Numeric, condition and level graphs on the built-in paper broker.

Expected trades come from an independent historical run of the same graphs and
candles, not from this engine.
"""

from decimal import Decimal

import numpy as np
import pytest

from koval.engine.backtest_engine import (
    EngineRunSpec,
    ExecutionCapabilities,
    negotiate_execution_capabilities,
)
from koval.engine.execution_proxy import ExecutionLatency, ExecutionProxyConfig
from koval.engine.live_engine import LiveEngine, LiveEngineConfig
from koval.engine.live_feed import ReplayFeed, StopSignal
from koval.engine.paper_broker import PaperBroker
from koval.engine.paper_profile import resolve_paper_profile

HOUR = 3_600_000
START = 1_699_999_200_000
WARMUP = 20
COSTS = {
    "version": "paper_ohlcv_realistic_v2",
    "commission_bps": 10.0,
    "spread_bps": 2.0,
    "slippage_bps": 1.0,
    "leverage": 1.0,
}
# fmt: off
CLOSES = [
    100, 99, 98, 97, 98, 99, 100, 101, 102, 103, 102, 101, 100, 99, 98, 97, 96, 97, 99, 101,
    103, 105, 106, 107, 106, 104, 102, 100, 98, 97, 96, 95, 96, 98, 100, 102, 104, 107, 109, 110,
    109, 107, 105, 103, 101, 99, 97, 96, 97, 99, 102, 105, 108, 110, 111, 112, 110, 107, 104, 101,
    99, 98, 97, 99, 101, 104, 107, 110, 113, 115, 114, 112, 109, 106, 103, 100, 98, 97, 96, 95,
]
# fmt: on


def candles(repeat=1):
    rows, closes = [], CLOSES * repeat
    for i, close in enumerate(closes):
        opened = closes[i - 1] if i else close
        high, low = max(opened, close) + 0.5, min(opened, close) - 0.5
        rows.append([START + i * HOUR, opened, high, low, close, 1000 + (i % 7) * 100])
    return np.array(rows, dtype=float)


def block(node_id, kind, **params):
    return {"id": node_id, "type": kind, "params": params}


def edge(source, source_port, target, target_port):
    return {"from": source, "from_port": source_port, "to": target, "to_port": target_port}


def numeric_graph(name, *, tail=()):
    close = block("close", "source.value", component="close")
    ema = block("ema", "source.value", component="ema", period=5)
    cross = [close, ema, block("cross", "fact.cross", direction="up")]
    cross_edges = [edge("close", "value", "cross", "left"), edge("ema", "value", "cross", "right")]
    to_and = edge("cross", "event", "and", "events")
    blocks, edges = {
        "cross": (cross, [*cross_edges, to_and]),
        "compare_filter": (
            [
                *cross,
                block("adx", "source.value", component="adx", period=5),
                block("strong", "fact.compare", operator="gt", literal=45, unit="dimensionless"),
                block("allow", "policy.from_condition"),
            ],
            [
                *cross_edges,
                to_and,
                edge("adx", "value", "strong", "left"),
                edge("strong", "condition", "allow", "condition"),
                edge("allow", "policy", "gate", "policies"),
            ],
        ),
        "hold_edge": (
            [
                close,
                ema,
                block("above", "fact.compare", operator="gt"),
                block("hold", "state.condition_hold", bars=2),
                block("rise", "fact.condition_edge"),
            ],
            [
                edge("close", "value", "above", "left"),
                edge("ema", "value", "above", "right"),
                edge("above", "condition", "hold", "condition"),
                edge("hold", "condition", "rise", "condition"),
                edge("rise", "event", "and", "events"),
            ],
        ),
        "level_breakout": (
            [
                *cross,
                block("upper", "source.value", component="channel.upper", period=8, offset_bars=1),
                block(
                    "level",
                    "state.level_setup",
                    mode="breakout",
                    expires_after_bars=12,
                    invalidation_buffer_pct=10.0,
                ),
            ],
            [
                *cross_edges,
                edge("cross", "event", "level", "trigger"),
                edge("upper", "value", "level", "lower"),
                edge("level", "event", "and", "events"),
            ],
        ),
    }[name]
    order = block("order", "exec.order_constructor", sl_pct=2.0, risk_reward=1.5, risk_pct=1.0)
    return {
        "blocks": [
            *blocks,
            block("and", "interp.confluence_and"),
            block("gate", "interp.direction_gate", allow_long=True, allow_short=False),
            order,
            *(b for b, _ in tail),
        ],
        "connections": [
            *edges,
            edge("and", "agreement", "gate", "agreement"),
            edge("gate", "intent", "order", "intent"),
            *(c for _, c in tail),
        ],
    }


def config(**overrides):
    values = {
        "symbol": "BTCUSDT",
        "timeframe": "1h",
        "initial_capital": 10_000,
        "history": candles()[:WARMUP],
        "exchange": "binance",
        "market": "spot",
        "execution": COSTS,
    }
    return LiveEngineConfig(**(values | overrides))


def run(name, *, rows=None, broker=None, **overrides):
    trades, records = [], []
    engine = LiveEngine(
        numeric_graph(name),
        config(**overrides),
        session_id="numeric-paper",
        broker=broker,
        on_trade=trades.append,
        on_record=records.append,
    )
    feed = candles()[WARMUP:] if rows is None else rows
    engine.run(ReplayFeed(feed, delay_seconds=0.0), StopSignal())
    return trades, records


TP, SL = "tp", "sl"
EXPECTED = {
    "cross": (
        [(98.0196, 100.919812, TP), (99.0198, 101.949606, TP), (101.0202, 104.009194, TP)],
        10374.127779969192,
    ),
    "compare_filter": (
        [(98.0196, 100.919812, TP), (99.0198, 101.949606, TP)],
        10247.888589730106,
    ),
    "hold_edge": (
        [
            (105.021, 102.87942, SL),
            (100.02, 102.9794, TP),
            (102.0204, 105.038988, TP),
            (104.0208, 107.098576, TP),
        ],
        10270.386502169502,
    ),
    "level_breakout": ([(109.0218, 106.798636, SL)], 9900.0),
}


def assert_expected(name, trades, records):
    assert_trades(EXPECTED[name], trades, records)


def assert_trades(expected, trades, records):
    want, balance = expected
    assert [t["reason"] for t in trades] == [reason for _, _, reason in want]
    for trade, (entry, closed, _) in zip(trades, want, strict=True):
        assert trade["entry_price"] == pytest.approx(entry, abs=1e-9)
        assert trade["exit_price"] == pytest.approx(closed, abs=1e-9)
    final = [r["payload"] for r in records if r["kind"] == "account_snapshot"][-1]
    assert final["balance"] == pytest.approx(balance, abs=1e-6)


@pytest.mark.parametrize("name", EXPECTED)
def test_paper_reproduces_the_historical_trades(name):
    assert_expected(name, *run(name))


def test_supplied_paper_broker_gives_the_same_session():
    broker = PaperBroker(
        10_000, profile=resolve_paper_profile(COSTS), market="spot", exchange="binance"
    )
    assert_expected("cross", *run("cross", broker=broker))


def test_rolling_window_keeps_numeric_timing_valid():
    # The window is full before the first decision: its declared start must move every candle.
    rows = candles(repeat=14)
    expected = (
        [
            (99.0198, 101.949606, TP),
            (101.0202, 104.009194, TP),
            (100.02, 97.9804, SL),
            (98.0196, 100.919812, TP),
            (99.0198, 101.949606, TP),
            (98.0196, 100.919812, TP),
            (99.0198, 101.949606, TP),
            (101.0202, 104.009194, TP),
        ],
        10785.879851796168,
    )
    assert_trades(expected, *run("cross", rows=rows[1000:], history=rows[:1000]))


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (
            "hold_edge",
            (
                [
                    (101.0202, 104.009194, TP),
                    (100.02, 102.9794, TP),
                    (102.0204, 105.038988, TP),
                    (104.0208, 107.098576, TP),
                ],
                10501.922055,
            ),
        ),
        ("level_breakout", ([(105.021, 102.87942, SL), (109.0218, 106.798636, SL)], 9801.0)),
    ],
)
def test_graph_state_starts_at_the_first_decision_like_the_historical_run(name, expected):
    # Warmup fills the window without stepping the graph, so its length moves the first entry.
    rows = candles()
    assert_trades(expected, *run(name, rows=rows[12:], history=rows[:12]))


@pytest.mark.parametrize(
    ("name", "proxy", "expected"),
    [
        (
            "hold_edge",
            ExecutionProxyConfig(Decimal("0.01"), "carry", ExecutionLatency()),
            (
                [
                    (105.9173068197016, 102.41781461832461, SL),
                    (100.02, 102.9794, TP),
                    (102.0204, 105.038988, TP),
                    (104.0208, 107.098576, TP),
                ],
                9984.365352229366,
            ),
        ),
        (
            "cross",
            ExecutionProxyConfig(
                Decimal("1"), "cancel", ExecutionLatency(decision_to_submission_ms=HOUR)
            ),
            (
                [(100.02, 100.919812, TP), (102.0204, 101.9796, TP), (104.0208, 104.009194, TP)],
                10007.78239153714,
            ),
        ),
    ],
)
def test_execution_proxy_reproduces_the_historical_trades(name, proxy, expected):
    assert_trades(expected, *run(name, execution_proxy=proxy))


def test_paper_advertises_exactly_what_it_executes():
    assert LiveEngine.paper_capabilities() == ExecutionCapabilities(
        (1,),
        (
            "numeric_values_v1",
            "optional_take_profit_v1",
            "position_exit_v1",
            "runtime_boundaries_v1",
        ),
    )


def test_paper_report_admits_the_runtime_contract_that_paper_runs():
    contract = {
        "version": "koval_runtime_boundaries_v1",
        "warmup_start_ms": START,
        "evaluation_start_ms": START + WARMUP * HOUR,
        "evaluation_end_ms": START + len(CLOSES) * HOUR,
        "decision_clock": "bar_close",
        "initial_balance": 10_000.0,
        "daily_baseline_equity": 10_000.0,
        "peak_equity": 10_000.0,
        "end_of_data_policy": "flatten_at_last_close",
    }
    spec = EngineRunSpec(numeric_graph("cross"), {}, 10_000.0, runtime_contract=contract)
    negotiated = negotiate_execution_capabilities(spec, LiveEngine.paper_capabilities())
    assert set(negotiated.features) == {"numeric_values_v1", "runtime_boundaries_v1"}
    assert_expected("cross", *run("cross", runtime_contract=contract))


def test_injected_transport_refuses_numeric_graphs_without_touching_the_broker():
    touched = []

    class BrokerTrap:
        def __getattribute__(self, name):
            touched.append(name)
            raise AssertionError("unsupported graph must not access an injected broker")

    with pytest.raises(ValueError, match="numeric_values_v1"):
        LiveEngine(numeric_graph("cross"), config(execution=None), broker=BrokerTrap())
    assert touched == []


def test_a_numeric_position_exit_is_admitted_only_on_binance_spot():
    leave = [
        (block("below", "fact.compare", operator="lt"), edge("close", "value", "below", "left")),
        (block("leave", "policy.from_condition"), edge("ema", "value", "below", "right")),
        (block("exit", "exec.position_exit"), edge("below", "condition", "leave", "condition")),
    ]
    graph = numeric_graph("cross", tail=leave)
    graph["connections"].append(edge("leave", "policy", "exit", "condition"))
    LiveEngine(graph, config())
    for overrides in ({"exchange": "whitebit"}, {"market": "future"}):
        with pytest.raises(ValueError, match="requires (exchange binance|market spot)"):
            LiveEngine(graph, config(**overrides))


@pytest.mark.parametrize(
    "overrides",
    [
        {"market": "future"},
        {"exchange": "whitebit"},
        {"exchange": None},
        {"execution": {**COSTS, "version": "paper_ohlcv_fixed_v1"}},
        {"execution": {**COSTS, "leverage": 2.0}},
        {"execution": None},
        {"higher_timeframe": "4h"},
        {"max_window": 4},
        {"max_window": 30},
        {"max_window": 999},
        {"max_window": 1001},
    ],
)
def test_numeric_paper_scope_is_refused_outside_the_historical_scope(overrides):
    with pytest.raises(ValueError, match="numeric paper scope"):
        LiveEngine(numeric_graph("cross"), config(**overrides))


def test_history_demand_beyond_the_historical_window_is_refused():
    graph = numeric_graph("cross")
    graph["blocks"][0]["params"]["offset_bars"] = 1000
    with pytest.raises(ValueError, match="numeric paper scope.*1000 bars"):
        LiveEngine(graph, config())


def test_missing_candle_stops_the_session_instead_of_trading_on_a_hole():
    rows = np.delete(candles()[WARMUP:], 5, axis=0)
    records = []
    engine = LiveEngine(numeric_graph("cross"), config(), on_record=records.append)
    with pytest.raises(ValueError, match="continuity"):
        engine.run(ReplayFeed(rows, delay_seconds=0.0), StopSignal())
    gap = next(i for i, r in enumerate(records) if r["kind"] == "bar_gap")
    assert not [r for r in records[gap:] if r["kind"] == "order_intent"]
