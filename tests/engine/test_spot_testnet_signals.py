"""Every signal graph that paper runs sends the same first order to an injected Spot Testnet broker.

The broker is scripted: these tests prove the decision and its order, not a venue.
"""

from dataclasses import replace
from decimal import Decimal, localcontext

import pytest

from koval.engine.backtest_engine import ExecutionCapabilities
from koval.engine.live_engine import LiveEngine
from koval.engine.live_feed import ReplayFeed, StopSignal
from koval.engine.spot_contract import (
    SPOT_PRODUCTION,
    spot_execution_capabilities,
    validate_spot_selection,
)
from koval.strategy.graph.condition_history import condition_capabilities
from koval.strategy.graph.levels import level_capabilities
from tests.engine.spot_fixtures import ScriptedSpotBroker, execution, report
from tests.engine.test_paper_numeric_values import (
    EXPECTED,
    WARMUP,
    block,
    candles,
    config,
    edge,
    numeric_graph,
)

CASH = "10000"


class SessionBroker(ScriptedSpotBroker):
    """The scripted broker with this module's allocation and one pending entry."""

    def __init__(self):
        super().__init__()
        self.last_report = report(CASH)

    def submit_entry(self, intent):
        ack = super().submit_entry(intent)
        self.last_report = report(
            CASH, pending=(intent.client_order_id,), orders=(intent.client_order_id,)
        )
        return ack


def scoring_graph(*, minimum=50):
    sequence = {"event_sequence": ["ema_cross"], "order_policy": "any", "timeout_bars": 5}
    return {
        "blocks": [
            block("cross", "fact.ema_cross", fast=3, slow=8),
            block("chain", "interp.event_aggregator", **sequence),
            block("group", "interp.setup_generator"),
            block("setup", "interp.setup_score", points={"ema_cross": 50}),
            block("trend", "state.trend_bias"),
            block("context", "interp.context_score"),
            block("qualify", "interp.qualification_gate", qualification_threshold=minimum),
            block("emit", "interp.signal_emitter"),
            block("order", "exec.order_constructor", sl_pct=2.0, risk_reward=1.5, risk_pct=1.0),
        ],
        "connections": [
            edge("cross", "event", "chain", "events"),
            edge("chain", "candidate", "group", "candidate"),
            edge("group", "candidate", "setup", "candidate"),
            edge("group", "candidate", "context", "candidate"),
            edge("trend", "state", "context", "states"),
            edge("setup", "scored", "qualify", "setup_score"),
            edge("context", "scored", "qualify", "context_score"),
            edge("qualify", "scored", "emit", "scored"),
            edge("group", "candidate", "emit", "candidate"),
            edge("emit", "intent", "order", "intent"),
        ],
    }


GRAPHS = {name: lambda name=name: numeric_graph(name) for name in EXPECTED}
GRAPHS["scoring"] = scoring_graph


def session(graph, broker=None, **overrides):
    records, events = [], []
    engine = LiveEngine(
        graph,
        config(**({"execution": None} if broker is not None else {}) | overrides),
        session_id="session",
        broker=broker,
        on_record=records.append,
        on_event=events.append,
    )
    return engine, records, events


def intents(records):
    return [r["payload"] for r in records if r["kind"] == "order_intent"]


def until_first_order(graph, rows=None):
    broker = SessionBroker()
    engine, records, events = session(graph, broker)
    engine.reconcile_spot()
    for row in candles()[WARMUP:] if rows is None else rows:
        engine._process_bar(row)
        if any(call[0] == "entry" for call in broker.calls):
            break
    return engine, broker, records, events


@pytest.mark.parametrize("name", GRAPHS)
def test_first_testnet_order_is_the_first_paper_order(name):
    graph = GRAPHS[name]()
    paper, paper_records, _ = session(graph)
    paper.run(ReplayFeed(candles()[WARMUP:], delay_seconds=0.0), StopSignal())
    want = next(i for i in intents(paper_records) if i["side"] == "buy")

    _, broker, records, _ = until_first_order(graph)
    sent = [call[1] for call in broker.calls if call[0] == "entry"]
    assert len(sent) == len(intents(records)) == 1
    for field in ("side", "order_type", "quantity", "price", "stop_price", "target_price"):
        assert getattr(sent[0], field) == want[field]
    assert sent[0].metadata["decision_timestamp_ms"] == want["metadata"]["decision_timestamp_ms"]


def test_testnet_advertises_exactly_what_it_executes():
    assert LiveEngine.spot_testnet_capabilities() == ExecutionCapabilities(
        (1,), ("numeric_values_v1", "optional_take_profit_v1", "position_exit_v1")
    )
    # Runtime boundaries are a paper contract: Testnet does not promise them.
    assert set(LiveEngine.paper_capabilities().features) - set(
        LiveEngine.spot_testnet_capabilities().features
    ) == {"runtime_boundaries_v1"}


def test_a_short_signal_never_reaches_the_venue_and_a_later_long_does():
    engine, broker, records, events = until_first_order(scoring_graph())
    refused = [e["payload"] for e in events if e["event_type"] == "ORDER_REJECTED"]
    assert [r["direction"] for r in refused] == ["short"]
    assert refused[0]["reason"] == "spot_short_unsupported"
    assert [i["side"] for i in intents(records)] == ["buy"]
    assert engine.spot_account["entries_halted"] is False


def test_a_numeric_position_is_restored_for_supervision_only():
    graph = numeric_graph("cross")
    engine, broker, _, _ = until_first_order(graph)
    intent = next(call[1] for call in broker.calls if call[0] == "entry")
    fill = execution(client_id=intent.client_order_id, quantity=intent.quantity, price=intent.price)
    with localcontext() as context:
        context.prec = 60
        cash = str(Decimal(CASH) - Decimal(intent.quantity) * Decimal(intent.price))
    broker.events, broker.reports = [fill], [report(cash, intent.quantity)]
    engine.watch_orders()
    assert engine.spot_account["protection"]

    held = SessionBroker()
    held.last_report = broker.last_report
    recovered, records, _ = session(graph, held)
    recovered.restore_spot(engine.spot_state)
    recovered.reconcile_spot()
    recovered.watch_orders()
    assert recovered.spot_account["entries_halted"] is True
    assert recovered.spot_account["protection"] == engine.spot_account["protection"]
    assert not any(call[0] in {"entry", "exit", "protect"} for call in held.calls)
    assert not any(r["kind"] == "decision" for r in records)


def test_a_computed_target_is_refused_without_running_the_broker():
    class Computed(SessionBroker):
        @property
        def target(self):
            raise AssertionError("an unknown broker must not run before the refusal")

    with pytest.raises(ValueError, match="numeric_values_v1"):
        session(numeric_graph("cross"), Computed())


@pytest.mark.parametrize("overrides", [{"max_window": 500}, {"higher_timeframe": "4h"}])
def test_numeric_testnet_scope_is_the_paper_scope_without_a_cost_profile(overrides):
    broker = SessionBroker()
    with pytest.raises(ValueError, match="numeric Spot Testnet scope requires"):
        session(numeric_graph("cross"), broker, **overrides)
    assert broker.calls == []


@pytest.mark.parametrize("params", [{"entry_type": "limit"}, {"leverage": 2}])
@pytest.mark.parametrize("name", ["cross", "scoring"])
def test_testnet_still_refuses_other_orders(name, params):
    graph = GRAPHS[name]()
    next(b for b in graph["blocks"] if b["id"] == "order")["params"].update(params)
    broker = SessionBroker()
    with pytest.raises(ValueError):
        session(graph, broker)
    assert broker.calls == []


@pytest.mark.parametrize("name", GRAPHS)
def test_production_still_refuses_signal_graphs(name):
    class ProductionBroker(SessionBroker):
        target = SPOT_PRODUCTION
        spot_identity = replace(
            ScriptedSpotBroker.spot_identity,
            target=SPOT_PRODUCTION,
            environment="production",
            contract_version=2,
        )
        spot_software_binding = spot_claim_generation = "x"

    broker = ProductionBroker()
    identity = {
        "spot_identity": broker.spot_identity,
        "spot_software_binding": "x",
        "spot_claim_generation": "x",
    }
    with pytest.raises(ValueError, match="numeric_values_v1|Spot production supports only"):
        session(GRAPHS[name](), broker, **identity)
    assert broker.calls == []


def test_reports_name_testnet():
    conditions, levels = condition_capabilities(), level_capabilities()
    assert conditions["modes"] == ["historical", "paper", "binance_spot_testnet"]
    assert conditions["unsupported_modes"] == ["binance_sandbox", "live"]
    assert levels["execution_modes"] == ["historical", "paper", "binance_spot_testnet"]
    assert levels["unsupported_modes"] == [
        "binance_sandbox",
        "live",
        "recipes",
        "htf",
        "cross_symbol",
    ]
    unsupported = spot_execution_capabilities()["unsupported"]
    assert "numeric/state nodes" not in unsupported
    assert {
        "production numeric/state nodes",
        "production scoring chain",
        "production trailing",
        "production disabled take profit",
        "production position exits",
    } <= {*unsupported}
    assert not {"trailing", "position exits"} & {*unsupported}


def test_a_short_signal_is_refused_before_the_host_admission_callback():
    proposed, records, events = [], [], []

    def admit(intent):
        proposed.append(intent.side)
        return True

    broker = SessionBroker()
    engine = LiveEngine(
        scoring_graph(),
        config(execution=None),
        session_id="session",
        broker=broker,
        on_record=records.append,
        on_event=events.append,
        spot_testnet_entry_admission=admit,
    )
    engine.reconcile_spot()
    for row in candles()[WARMUP:]:
        engine._process_bar(row)
        if proposed:
            break
        assert engine.spot_account["entries_halted"] is False
        assert engine.spot_state["execution"]["intents"] == []
    assert [e["event_type"] for e in events].count("ORDER_REJECTED") == 1
    assert proposed == ["buy"]
    assert [i["side"] for i in intents(records)] == ["buy"]


def test_a_refused_short_leaves_the_same_decision_record_as_paper():
    def shorts(records):
        return [
            {k: v for k, v in r["payload"].items() if k != "decision_id"}
            for r in records
            if r["kind"] == "decision_result" and r["payload"].get("direction") == "short"
        ]

    paper, paper_records, paper_events = session(scoring_graph())
    for row in candles()[WARMUP:]:
        paper._process_bar(row)
        if any(i["side"] == "buy" for i in intents(paper_records)):
            break
    _, _, records, events = until_first_order(scoring_graph())
    assert len(shorts(records)) == 1
    assert shorts(records) == shorts(paper_records)

    def refusals(rows):
        return [e["payload"] for e in rows if e["event_type"] == "ORDER_REJECTED"]

    assert refusals(events) == refusals(paper_events)


def gate_blocks(**params):
    return (
        [block("and", "interp.confluence_and"), block("gate", "interp.direction_gate", **params)],
        [edge("cross", "event", "and", "events"), edge("and", "agreement", "gate", "agreement")],
    )


@pytest.mark.parametrize(
    "params", [{}, {"allow_long": True, "allow_short": True}, {"allow_long": False}]
)
def test_every_direction_gate_beside_the_scoring_chain_must_be_long_only(params):
    graph = scoring_graph()
    blocks, edges = gate_blocks(**params)
    graph["blocks"] += blocks
    graph["connections"] += edges
    broker = SessionBroker()
    with pytest.raises(ValueError, match="Spot Testnet supports only long-only"):
        session(graph, broker)
    assert broker.calls == []


@pytest.mark.parametrize("connected", [True, False])
def test_an_emitter_that_does_not_drive_the_order_is_not_a_signal(connected):
    graph = scoring_graph()
    if connected:
        graph["blocks"].append(block("other", "custom.intent"))
        graph["connections"][-1] = edge("other", "intent", "order", "intent")
    else:
        del graph["connections"]
    with pytest.raises(ValueError, match="Spot Testnet supports only long-only"):
        validate_spot_selection(
            SessionBroker(), config(execution=None), graph, archive_enabled=True
        )


def test_a_target_of_another_type_is_refused_without_comparing_it():
    class Hostile:
        def __eq__(self, other):
            raise AssertionError("an unknown target must not run before the refusal")

        __hash__ = None

    class Unknown(SessionBroker):
        target = Hostile()

    with pytest.raises(ValueError, match="numeric_values_v1"):
        session(numeric_graph("cross"), Unknown())


@pytest.mark.parametrize("overrides", [{"exchange": None}, {"exchange": "whitebit"}])
def test_numeric_testnet_scope_needs_an_explicit_binance_exchange(overrides):
    broker = SessionBroker()
    with pytest.raises(ValueError, match="numeric Spot Testnet scope requires exchange binance"):
        session(numeric_graph("cross"), broker, **overrides)
    assert broker.calls == []


def test_numeric_testnet_history_demand_is_limited_to_the_window():
    graph = numeric_graph("cross")
    graph["blocks"][0]["params"]["offset_bars"] = 1000
    with pytest.raises(ValueError, match="numeric Spot Testnet scope requires.*1000 bars"):
        session(graph, SessionBroker())


class DeclaredProduction(SessionBroker):
    target = SPOT_PRODUCTION
    spot_identity = replace(
        ScriptedSpotBroker.spot_identity,
        target=SPOT_PRODUCTION,
        environment="production",
        contract_version=2,
    )
    spot_software_binding = spot_claim_generation = "x"


@pytest.mark.parametrize("name", EXPECTED)
def test_production_numeric_graphs_are_refused_by_the_capability_check(name):
    with pytest.raises(ValueError, match="execution capabilities: numeric_values_v1"):
        session(numeric_graph(name), DeclaredProduction())


@pytest.mark.parametrize("target", ["testnet", "production"])
def test_a_scoring_chain_without_state_blocks_is_for_testnet_only(target):
    # Production refuses every state block, so a chain with one never reaches this rule.
    graph = scoring_graph()
    context = {"trend", "context"}
    graph["blocks"] = [b for b in graph["blocks"] if b["id"] not in context]
    graph["connections"] = [c for c in graph["connections"] if not context & {c["from"], c["to"]}]
    if target == "testnet":
        session(graph, SessionBroker())
        return
    broker = DeclaredProduction()
    identity = {
        "spot_identity": broker.spot_identity,
        "spot_software_binding": "x",
        "spot_claim_generation": "x",
    }
    with pytest.raises(ValueError, match="Spot production supports only long-only"):
        session(graph, broker, **identity)
    assert broker.calls == []


@pytest.mark.parametrize("params", [{"tp_pct": 100.0}, {"sl_pct": 10.0, "risk_reward": 10.0}])
def test_a_short_whose_target_would_be_below_zero_does_not_end_the_session(params):
    # The same settings are valid for a long, so they must not stop a long-only session.
    graph = scoring_graph()
    next(b for b in graph["blocks"] if b["id"] == "order")["params"].update(params)
    engine, broker, records, events = until_first_order(graph)
    refused = [e["payload"] for e in events if e["event_type"] == "ORDER_REJECTED"]
    assert [(r["direction"], r["reason"]) for r in refused] == [("short", "spot_short_unsupported")]
    assert [i["side"] for i in intents(records)] == ["buy"]
    assert engine.spot_account["entries_halted"] is False
