"""Read-only pre-intent admission for the explicitly hosted Spot Testnet lane."""

from types import SimpleNamespace

import pytest

from koval.engine.live_engine import LiveEngine, LiveEngineConfig
from koval.engine.spot_contract import SPOT_PRODUCTION
from tests.engine.spot_fixtures import ScriptedSpotBroker, report
from tests.engine.test_live_engine import _AlwaysLongStrategy
from tests.engine.test_spot_testnet import spot_graph

CONFIG = LiveEngineConfig("BTCUSDT", "1m", 1000, exchange="binance", market="spot")


def live(monkeypatch, admission, broker=None):
    monkeypatch.setattr(
        "koval.engine.live_engine.assemble_from_graph", lambda graph: _AlwaysLongStrategy()
    )
    broker = broker or ScriptedSpotBroker()
    records = []
    engine = LiveEngine(
        spot_graph(),
        CONFIG,
        broker=broker,
        session_id="session",
        on_record=records.append,
        spot_testnet_entry_admission=admission,
    )
    engine.reconcile_spot()
    return engine, broker, records


def bar(engine, timestamp):
    engine._process_bar([timestamp, 100, 101, 99, 100, 10])


def test_deferred_signal_keeps_flat_engine_and_later_signal_can_enter(monkeypatch):
    proposed = []
    availability = iter((False, False, True))

    def admit(intent):
        proposed.append(intent.client_order_id)
        assert not any(
            row["kind"] == "order_intent"
            and row["payload"]["client_order_id"] == intent.client_order_id
            for row in records
        )
        intent.metadata["risk_budget"] = "tampered"
        return next(availability)

    class PendingBroker(ScriptedSpotBroker):
        def submit_entry(self, intent):
            ack = super().submit_entry(intent)
            self.last_report = report(
                pending=(intent.client_order_id,), orders=(intent.client_order_id,)
            )
            return ack

    engine, broker, records = live(monkeypatch, admit, PendingBroker())
    for timestamp in (0, 60_000):
        bar(engine, timestamp)
        assert engine.spot_account["flat_confirmed"] is True
        assert engine.spot_account["pending_entry"] is False
        assert engine.spot_account["entries_halted"] is False
        assert engine.spot_state["execution"]["intents"] == []
        assert not any(call[0] == "entry" for call in broker.calls)
    results = [r["payload"] for r in records if r["kind"] == "decision_result"]
    assert len(results) == 2
    assert all(
        r["outcome"] == "no_entry" and r["reason"] == "entry_market_not_ready" for r in results
    )
    assert not any(r["kind"] in {"order_intent", "order_ack"} for r in records)

    bar(engine, 120_000)
    assert engine.spot_account["pending_entry"] is True
    orders = [call[1] for call in broker.calls if call[0] == "entry"]
    assert len(orders) == 1 and orders[0].client_order_id == proposed[-1]
    assert len(set(proposed)) == 3
    assert orders[0].metadata["risk_budget"] == 5
    assert orders[0].metadata["decision_timestamp_ms"] == 180_000
    committed = [r for r in records if r["kind"] == "order_intent"]
    assert len(committed) == 1 and committed[0]["payload"]["client_order_id"] == proposed[-1]

    # Duplicate input and a later bar with a pending order never re-admit.
    bar(engine, 120_000)
    bar(engine, 180_000)
    assert len(proposed) == 3
    assert len([call for call in broker.calls if call[0] == "entry"]) == 1


def test_true_callback_preserves_existing_entry_sequence_on_repeated_flat_signals(monkeypatch):
    proposed = []

    def admit(intent):
        proposed.append(intent.client_order_id)
        return True

    engine, broker, records = live(monkeypatch, admit)
    for timestamp in (0, 60_000):
        bar(engine, timestamp)
    orders = [call[1] for call in broker.calls if call[0] == "entry"]
    assert len(orders) == 2
    assert [intent.client_order_id for intent in orders] == proposed
    assert len(set(proposed)) == 2
    assert [r["payload"]["outcome"] for r in records if r["kind"] == "decision_result"] == [
        "entry",
        "entry",
    ]
    assert [
        r["payload"]["client_order_id"] for r in records if r["kind"] == "order_intent"
    ] == proposed


@pytest.mark.parametrize("value", [None, 0, 1, "yes", {}, []])
def test_admission_result_must_be_an_exact_bool(monkeypatch, value):
    engine, broker, records = live(monkeypatch, lambda intent: value)
    with pytest.raises(ValueError, match="entry admission"):
        bar(engine, 0)
    assert not any(call[0] == "entry" for call in broker.calls)
    assert not any(r["kind"] in {"order_intent", "order_ack"} for r in records)
    assert engine.spot_account["pending_entry"] is False


def test_admission_exception_prevents_any_entry(monkeypatch):
    def fail(intent):
        raise RuntimeError("account proof changed")

    engine, broker, records = live(monkeypatch, fail)
    with pytest.raises(RuntimeError, match="account proof changed"):
        bar(engine, 0)
    assert not any(call[0] == "entry" for call in broker.calls)
    assert not any(r["kind"] in {"order_intent", "order_ack"} for r in records)


@pytest.mark.parametrize(
    "broker",
    [None, SimpleNamespace(target="binance_sandbox"), SimpleNamespace(target=SPOT_PRODUCTION)],
)
def test_admission_cannot_be_enabled_outside_explicit_testnet(broker):
    records = []
    with pytest.raises(ValueError, match="entry admission"):
        LiveEngine(
            spot_graph(),
            CONFIG,
            broker=broker,
            on_record=records.append,
            spot_testnet_entry_admission=lambda intent: True,
        )
    assert records == []


async def async_admit(intent):
    return True


def generator_admit(intent):
    yield True


@pytest.mark.parametrize(
    "admission,on_record",
    [
        (object(), lambda record: None),
        (async_admit, lambda record: None),
        (generator_admit, lambda record: None),
        (lambda intent: True, None),
    ],
)
def test_admission_requires_synchronous_callback_and_durable_archive(admission, on_record):
    broker = ScriptedSpotBroker()
    with pytest.raises(ValueError, match="entry admission"):
        LiveEngine(
            spot_graph(),
            CONFIG,
            broker=broker,
            on_record=on_record,
            spot_testnet_entry_admission=admission,
        )
    assert broker.calls == []
