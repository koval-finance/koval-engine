"""Close Position, disabled take profit and trailing on the built-in paper broker.

Expected fills come from an independent historical run of the same graphs and
candles, not from this engine.
"""

from decimal import Decimal

import numpy as np
import pytest

from koval.engine.execution_proxy import ExecutionLatency, ExecutionProxyConfig
from koval.engine.live_engine import LiveEngine
from koval.engine.live_feed import ReplayFeed, StopSignal
from tests.engine.test_paper_numeric_values import (
    CLOSES,
    HOUR,
    START,
    WARMUP,
    block,
    candles,
    config,
    edge,
    numeric_graph,
)

ZIGZAG = [*CLOSES[:34], 99, 100, 99, 97, 100, 101, 102, 99, 98, 101, 102, 103, 104, 103, 102, 101]
ONE_PERCENT = ExecutionProxyConfig(Decimal("0.01"), "carry", ExecutionLatency())
TINY_SHARE = ExecutionProxyConfig(Decimal("0.0005"), "carry", ExecutionLatency())


def managed_graph(*, leave=None, trail_pct=None, reward=None, sl_pct=2.0):
    """`reward=None` disables take profit; `leave` closes on EMA or RSI."""
    graph = numeric_graph("cross")
    if leave == "ema":
        graph["blocks"] += [
            block("below", "fact.compare", operator="lt"),
            block("leave", "policy.from_condition"),
        ]
        graph["connections"] += [
            edge("close", "value", "below", "left"),
            edge("ema", "value", "below", "right"),
            edge("below", "condition", "leave", "condition"),
        ]
    elif leave == "rsi":
        graph["blocks"].append(block("leave", "policy.rsi", period=3, min_val=0, max_val=45))
    if leave:
        graph["blocks"].append(block("exit", "exec.position_exit"))
        graph["connections"].append(edge("leave", "policy", "exit", "condition"))
    order = next(b for b in graph["blocks"] if b["type"] == "exec.order_constructor")
    order["params"] = {"sl_pct": sl_pct, "risk_pct": 1.0, "risk_reward": reward or 2.0}
    if reward is None:
        order["params"]["take_profit_mode"] = "disabled"
    if trail_pct is not None:
        order["params"]["trail_pct"] = trail_pct
    return graph


def series(closes, gaps=None):
    rows = []
    for i, close in enumerate(closes):
        opened = (gaps or {}).get(i, closes[i - 1] if i else close)
        high, low = max(opened, close) + 0.5, min(opened, close) - 0.5
        rows.append([START + i * HOUR, opened, high, low, close, 1000 + (i % 7) * 100])
    return np.array(rows, dtype=float)


def run(graph, rows, **overrides):
    trades, records = [], []
    engine = LiveEngine(
        graph,
        # The historical run marks an open position at the last close and sells nothing.
        config(
            **{"history": rows[:WARMUP], "end_of_data_policy": "mark_at_last_close"} | overrides
        ),
        session_id="managed-paper",
        on_trade=trades.append,
        on_record=records.append,
    )
    engine.run(ReplayFeed(rows[WARMUP:], delay_seconds=0.0), StopSignal())
    return trades, records


# name: (graph, candles, fills as (candle, side, price, size), exit reasons, final balance)
TP, SL, SIGNAL = "tp", "sl", "signal"
EXPECTED = {
    "trailing_and_target": (
        managed_graph(trail_pct=2.0, reward=6.6),
        candles(),
        None,
        [
            (34, "entry", 98.0196, 45.60278785),
            (41, "exit", 107.77844, 45.60278785),
            (50, "entry", 99.0198, 47.10875054),
            (55, "exit", 112.0455864, 47.10875054),
            (65, "entry", 101.0202, 48.84710664),
            (69, "exit", 114.3091336, 48.84710664),
        ],
        [SL, TP, TP],
        11677.938583024326,
    ),
    "trailing_without_target": (
        managed_graph(trail_pct=3.0),
        candles(),
        None,
        [
            (34, "entry", 98.0196, 45.60278785),
            (41, "exit", 106.67866, 45.60278785),
            (50, "entry", 99.0198, 46.88257534),
            (57, "exit", 108.618272, 46.88257534),
            (65, "entry", 101.0202, 47.90230962),
            (71, "exit", 111.52769, 47.90230962),
        ],
        [SL, SL, SL],
        11318.960448453958,
    ),
    "exit_on_ema_with_target": (
        managed_graph(leave="ema", reward=6.6),
        candles(),
        None,
        [
            (34, "entry", 98.0196, 45.60278785),
            (42, "exit", 106.9786, 45.60278785),
            (50, "entry", 99.0198, 46.94425949),
            (55, "exit", 112.0455864, 46.94425949),
            (65, "entry", 101.0202, 48.67654572),
            (69, "exit", 114.3091336, 48.67654572),
        ],
        [SIGNAL, TP, TP],
        11637.162371207693,
    ),
    "exit_on_ema_without_target": (
        managed_graph(leave="ema"),
        candles(),
        None,
        [
            (34, "entry", 98.0196, 45.60278785),
            (42, "exit", 106.9786, 45.60278785),
            (50, "entry", 99.0198, 46.94425949),
            (58, "exit", 106.9786, 46.94425949),
            (65, "entry", 101.0202, 47.62508316),
            (73, "exit", 108.9782, 47.62508316),
        ],
        [SIGNAL, SIGNAL, SIGNAL],
        11132.155637447042,
    ),
    "exit_on_rsi_without_target": (
        managed_graph(leave="rsi"),
        candles(),
        None,
        [
            (34, "entry", 98.0196, 45.60278785),
            (43, "exit", 104.979, 45.60278785),
            (50, "entry", 99.0198, 46.53303186),
            (58, "exit", 106.9786, 46.53303186),
            (65, "entry", 101.0202, 47.20789157),
            (73, "exit", 108.9782, 47.20789157),
        ],
        [SIGNAL, SIGNAL, SIGNAL],
        11034.638922940381,
    ),
    "exit_and_trailing_without_target": (
        managed_graph(leave="ema", trail_pct=5.0),
        candles(),
        None,
        [
            (34, "entry", 98.0196, 45.60278785),
            (42, "exit", 106.9786, 45.60278785),
            (50, "entry", 99.0198, 46.94425949),
            (58, "exit", 106.9786, 46.94425949),
            (65, "entry", 101.0202, 47.62508316),
            (72, "exit", 109.22815, 47.62508316),
        ],
        [SIGNAL, SIGNAL, SL],
        11144.047623092181,
    ),
    "no_entry_on_the_candle_of_a_signal_exit": (
        managed_graph(leave="ema", sl_pct=5.0),
        series(ZIGZAG),
        None,
        [
            (34, "entry", 98.0196, 19.4957579),
            (38, "exit", 96.9806, 19.4957579),
            (44, "entry", 101.0202, 18.87116668),
            (49, "exit", 101.9796, 18.87116668),
        ],
        [SIGNAL, SIGNAL],
        9990.216385104795,
    ),
    "open_below_the_stop_beats_the_signal": (
        managed_graph(leave="ema"),
        series(CLOSES[:43], {42: 90.0}),
        None,
        [
            (34, "entry", 98.0196, 45.60278785),
            (42, "exit", 89.982, 45.60278785),
        ],
        [SL],
        9624.88963532505,
    ),
    "open_above_the_target_beats_the_signal": (
        managed_graph(leave="ema", reward=8.0),
        series(CLOSES[:43], {42: 118.0}),
        None,
        [
            (34, "entry", 98.0196, 45.60278785),
            (42, "exit", 117.9764, 45.60278785),
        ],
        [TP],
        10900.235696732108,
    ),
    "signal_exit_in_parts": (
        managed_graph(leave="ema"),
        candles(),
        ONE_PERCENT,
        [
            (34, "entry", 98.0196, 16.0),
            (35, "entry", 100.02, 10.0),
            (36, "entry", 102.0204, 3.70494313),
            (42, "exit", 106.9786, 10.0),
            (43, "exit", 104.979, 11.0),
            (44, "exit", 102.9794, 8.70494313),
            (50, "entry", 99.0198, 11.0),
            (51, "entry", 102.0204, 12.0),
            (52, "entry", 105.021, 1.7866834),
            (58, "exit", 106.9786, 12.0),
            (59, "exit", 103.9792, 12.7866834),
            (65, "entry", 101.0202, 12.0),
            (66, "entry", 104.0208, 13.0),
            (67, "entry", 107.0214, 0.8719762),
            (73, "exit", 108.9782, 13.0),
            (74, "exit", 105.9788, 12.8719762),
        ],
        [SIGNAL, SIGNAL, SIGNAL],
        10393.101572817937,
    ),
    "an_exit_cancels_the_rest_of_the_entry": (
        managed_graph(leave="ema"),
        candles()[:46],
        TINY_SHARE,
        [
            (34, "entry", 98.0196, 0.8),
            (35, "entry", 100.02, 0.5),
            (36, "entry", 102.0204, 0.55),
            (37, "entry", 104.0208, 0.6),
            (38, "entry", 107.0214, 0.65),
            (39, "entry", 109.0218, 0.7),
            (40, "entry", 110.022, 0.75),
            (41, "entry", 109.0218, 0.8),
            (42, "exit", 106.9786, 0.5),
            (43, "exit", 104.979, 0.55),
            (44, "exit", 102.9794, 0.6),
            (45, "exit", 100.9798, 0.65),
        ],
        [],
        9996.001750483645,
    ),
    "a_stop_takes_over_a_signal_sold_in_parts": (
        managed_graph(leave="ema", trail_pct=4.0),
        candles(),
        ONE_PERCENT,
        [
            (34, "entry", 98.0196, 16.0),
            (35, "entry", 100.02, 10.0),
            (36, "entry", 102.0204, 5.47331969),
            (42, "exit", 106.9786, 10.0),
            (43, "exit", 104.979, 11.0),
            (44, "exit", 102.9794, 10.47331969),
            (50, "entry", 99.0198, 11.0),
            (51, "entry", 102.0204, 12.0),
            (52, "entry", 105.021, 8.1898492),
            (57, "exit", 107.498496, 11.0),
            (58, "exit", 106.9786, 12.0),
            (59, "exit", 103.9792, 8.1898492),
            (65, "entry", 101.0202, 12.0),
            (66, "entry", 104.0208, 13.0),
            (67, "entry", 107.0214, 6.58468566),
            (72, "exit", 110.37792, 12.0),
            (73, "exit", 108.9782, 13.0),
            (74, "exit", 105.9788, 6.58468566),
        ],
        [SL, SL, SL],
        10470.663163192827,
    ),
}


@pytest.mark.parametrize("name", EXPECTED)
def test_paper_reproduces_the_historical_fills(name):
    graph, rows, proxy, fills, reasons, balance = EXPECTED[name]
    trades, records = run(graph, rows, execution_proxy=proxy)
    seen = [r["payload"] for r in records if r["kind"] == "fill"]
    assert len(seen) == len(fills)
    for fill, (candle, side, price, size) in zip(seen, fills, strict=True):
        assert (fill["timestamp_ms"] - START) // HOUR == candle
        assert (fill["role"] == "entry") is (side == "entry")
        assert float(fill["price"]) == pytest.approx(price, abs=1e-8)
        assert float(fill["quantity"]) == pytest.approx(size, abs=1e-8)
    assert [t["reason"] for t in trades] == reasons
    final = [r["payload"] for r in records if r["kind"] == "account_snapshot"][-1]
    assert final["balance"] == pytest.approx(balance, abs=1e-6)


def payloads(records, kind):
    return [r["payload"] for r in records if r["kind"] == kind]


@pytest.mark.parametrize(
    ("name", "outcomes"),
    [
        ("exit_on_ema_with_target", ["signal"]),
        ("exit_on_ema_without_target", ["signal", "signal", "signal"]),
        ("open_below_the_stop_beats_the_signal", ["stop_loss"]),
        ("open_above_the_target_beats_the_signal", ["take_profit"]),
        ("an_exit_cancels_the_rest_of_the_entry", []),
    ],
)
def test_every_accepted_exit_has_one_intent_and_one_result(name, outcomes):
    graph, rows, proxy, *_ = EXPECTED[name]
    _, records = run(graph, rows, execution_proxy=proxy)
    accepted = payloads(records, "position_exit_intent")
    decisions = {r["record_id"] for r in records if r["kind"] == "decision"}
    waiting = 1 if name == "an_exit_cancels_the_rest_of_the_entry" else 0
    assert [i["intent_id"] for i in accepted] == [
        f"position-exit-{n + 1}" for n in range(len(outcomes) + waiting)
    ]
    for intent in accepted:
        assert set(intent) == {"intent_id", "decision_id", "position_id", "status"}
        assert intent["status"] == "accepted"
        assert intent["decision_id"] in decisions
    assert payloads(records, "position_exit_result") == [
        {"intent_id": f"position-exit-{n}", "completion_reason": reason}
        for n, reason in enumerate(outcomes, 1)
    ]


def test_a_signal_fill_names_the_signal():
    graph, rows, *_ = EXPECTED["exit_on_ema_without_target"]
    trades, records = run(graph, rows)
    sales = [f for f in payloads(records, "fill") if f["role"] != "entry"]
    assert {(f["role"], f["metadata"]["kind"]) for f in sales} == {("flatten", "signal")}
    assert {t["exit_reason_text"] for t in trades} == {"Signal"}


def test_a_second_request_while_one_waits_changes_nothing():
    # The close stays below the EMA while the first position is sold over three candles.
    graph, rows, proxy, *_ = EXPECTED["signal_exit_in_parts"]
    _, records = run(graph, rows, execution_proxy=proxy)
    assert [i["position_id"] for i in payloads(records, "position_exit_intent")] == [1, 2, 3]
    assert len(payloads(records, "position_exit_result")) == 3


def test_an_ended_session_cancels_the_waiting_sale_and_sells_once():
    # Candle 41 closes below the EMA and is the last one: the sale never sees its next open.
    rows = candles()[:42]
    trades, records = run(
        managed_graph(leave="ema"), rows, end_of_data_policy="flatten_at_last_close"
    )
    sales = [f for f in payloads(records, "fill") if f["role"] != "entry"]
    assert [(f["role"], f["metadata"]["kind"]) for f in sales] == [("flatten", "manual_close")]
    assert [t["reason"] for t in trades] == ["manual"]
    assert float(sales[0]["quantity"]) == pytest.approx(trades[0]["size"])
    assert payloads(records, "position_exit_result") == [
        {"intent_id": "position-exit-1", "completion_reason": "end_of_data"}
    ]
    canceled = [a for a in payloads(records, "order_ack") if a["status"] == "canceled"]
    assert len(canceled) == 1


def test_an_ended_session_sells_the_rest_of_a_partly_sold_position_once():
    graph, rows, proxy, *_ = EXPECTED["an_exit_cancels_the_rest_of_the_entry"]
    trades, records = run(
        graph, rows, execution_proxy=proxy, end_of_data_policy="flatten_at_last_close"
    )
    fills = payloads(records, "fill")
    bought = sum(float(f["quantity"]) for f in fills if f["role"] == "entry")
    kinds = [f["metadata"]["kind"] for f in fills if f["role"] != "entry"]
    assert kinds == ["signal"] * 4 + ["manual_close"]
    assert len(trades) == 1
    assert trades[0]["size"] == pytest.approx(bought)


def test_a_position_without_target_has_none_everywhere():
    statuses, trades, records = [], [], []
    rows = candles()[:46]
    engine = LiveEngine(
        managed_graph(leave="ema", trail_pct=5.0),
        config(history=rows[:WARMUP]),
        session_id="managed-paper",
        on_trade=trades.append,
        on_record=records.append,
        on_status=statuses.append,
    )
    engine.run(ReplayFeed(rows[WARMUP:], delay_seconds=0.0), StopSignal())
    (order,) = payloads(records, "order_intent")
    assert order["target_price"] is None
    held = [s["open_position"] for s in statuses if s["open_position"]]
    assert held and all(p["take_profit"] is None for p in held)
    assert all(p["current_stop"] > 0 for p in held)
    protections = [a for a in payloads(records, "audit") if a["type"] == "protection_intent"]
    assert [p["payload"]["target_client_order_id"] for p in protections] == [None]
    confirmed = [a for a in payloads(records, "audit") if a["type"] == "protection_confirmed"]
    assert [len(c["payload"]["acks"]) for c in confirmed] == [1]
    assert len(trades) == 1
    assert '"None"' not in repr(trades + records) and "'None'" not in repr(trades + records)


def test_a_request_for_another_position_is_ignored():
    rows = candles()[:46]
    trades, records = [], []
    engine = LiveEngine(
        managed_graph(leave="ema"),
        config(history=rows[:WARMUP], end_of_data_policy="mark_at_last_close"),
        on_trade=trades.append,
        on_record=records.append,
    )
    own = engine._strategy.get_position_exit_request

    def foreign():
        request = own()
        return request and request.model_copy(update={"position_id": request.position_id + 1})

    engine._strategy.get_position_exit_request = foreign
    engine.run(ReplayFeed(rows[WARMUP:], delay_seconds=0.0), StopSignal())
    assert trades == []
    assert payloads(records, "position_exit_intent") == []


@pytest.mark.parametrize(
    "graph", [managed_graph(leave="ema", reward=2.0), managed_graph(), managed_graph(leave="rsi")]
)
def test_futures_paper_still_refuses_position_management(graph):
    # Numeric values are refused there too, so these graphs enter without them.
    graph = {
        "blocks": [b for b in graph["blocks"] if b["type"] not in {"source.value", "fact.compare"}],
        "connections": graph["connections"],
    }
    kept = {b["id"] for b in graph["blocks"]}
    graph["blocks"] = [
        block("cross", "fact.ema_cross", fast=3, slow=8) if b["id"] == "cross" else b
        for b in graph["blocks"]
        if b["type"] != "policy.from_condition"
    ]
    kept = {b["id"] for b in graph["blocks"]}
    if "leave" not in kept and "exit" in kept:
        graph["blocks"].append(block("leave", "policy.ema_trend", period=5, direction="bearish"))
        kept.add("leave")
    graph["connections"] = [
        c
        for c in graph["connections"]
        if {c["from"], c["to"]} <= kept and c["to"] != "cross" and c["to_port"] != "left"
    ]
    LiveEngine(graph, config())
    with pytest.raises(ValueError, match="position management requires market spot"):
        LiveEngine(graph, config(market="future"))
