"""Optional v2 phase receipts preserve candles while financial work is pending."""

import json
from dataclasses import replace

import pytest

from koval.engine.live_engine import LiveEngine
from koval.engine.live_feed import StopSignal
from tests.engine.test_spot_phase_admission import PhaseHost
from tests.engine.test_spot_production import ProductionBroker, config, spot_graph

PROFILE = "koval_spot_phase_admission_v2"


def admitted(*, batch=False, reconcile=True, sink=None):
    from koval.engine.spot_batch_observation import PROFILE as BATCH_PROFILE

    broker, host, records = ProductionBroker(), PhaseHost(), []

    def acknowledge(record):
        records.append(record)
        if sink is not None:
            sink(record)

    callbacks = (
        dict(
            spot_batch_profile=BATCH_PROFILE,
            on_spot_batch_record=lambda raw: acknowledge(json.loads(raw)),
        )
        if batch
        else dict(on_record=acknowledge)
    )
    engine = LiveEngine(
        spot_graph(),
        config(),
        broker=broker,
        session_id="session",
        spot_host=host,
        spot_phase_admission_profile=PROFILE,
        **callbacks,
    )
    broker.context = (
        engine.spot_batch_context if batch else engine.spot_state["execution"]["context"]
    )
    broker.last_report = replace(broker.last_report, context=broker.context)
    if reconcile:
        (engine.reconcile_spot_operational_v2 if batch else engine.reconcile_spot)()
    return engine, broker, host, records


def test_pending_bars_are_retained_once_without_financial_or_strategy_evaluation():
    engine, broker, host, records = admitted()
    before = len(broker.calls)
    strategy_calls = []
    engine._strategy.on_bar = lambda: strategy_calls.append(True)

    class Feed:
        def bars(self, stop):
            for index in range(3):
                yield [index * 60000, 100, 101, 99, 100, 1000]

    # EOF retains the original refusal: deferred work cannot establish flatness.
    with pytest.raises(RuntimeError, match="Spot closure unconfirmed"):
        engine.run(Feed(), StopSignal())
    assert len(broker.calls) == before
    assert strategy_calls == []
    assert engine.spot_state["execution"]["halted"]
    assert [r["phase"] for r in host.decisions] == ["bar_observation"] * 3
    processed = [r for r in records if r["kind"] == "bar_processed"]
    assert len(processed) == 3
    assert all(
        r["payload"] == {"phase": "evaluation", "evaluation": "deferred_rate_pending"}
        for r in processed
    )
    assert len([r for r in records if r["kind"] == "bar_received"]) == 3
    assert engine.checkpoint["last_processed_bar_ms"] == 120000


@pytest.mark.parametrize("kind", ["spot_state", "bar_processed"])
def test_pending_bar_ack_failure_is_not_treated_as_a_successful_deferred_bar(kind):
    engine, broker, host, records = admitted()
    before = len(broker.calls)

    def fail(record):
        if record["kind"] == kind:
            raise OSError("deferred ACK failed")
        records.append(record)

    engine._journal.sink = fail
    with pytest.raises(OSError, match="deferred ACK failed"):
        engine._process_bar([0, 100, 101, 99, 100, 1000])
    assert len(broker.calls) == before
    assert not any(r["kind"] == "bar_processed" for r in records)
    with pytest.raises(RuntimeError, match="storage failed"):
        engine._process_bar([60000, 100, 101, 99, 100, 1000])


def test_next_funded_bar_observes_without_replaying_prior_deferred_decision():
    engine, broker, host, records = admitted()
    engine._process_bar([0, 100, 101, 99, 100, 1000])
    before = len(broker.calls)
    host.decision = "funded"
    strategy_calls = []
    engine._strategy.on_bar = lambda: strategy_calls.append(True)
    engine._process_bar([60000, 100, 101, 99, 100, 1000])
    assert len(broker.calls) > before
    assert strategy_calls == [True]
    assert engine.spot_state["execution"]["halted"]
    processed = [r for r in records if r["kind"] == "bar_processed"]
    assert len(processed) == 2
    assert processed[-1]["payload"] == {"phase": "evaluation"}


def test_host_cannot_forge_acknowledged_bar_pending():
    from koval.engine.spot_control import SpotPhasePending

    engine, broker, host, records = admitted()
    before = len(broker.calls)

    def forge(request):
        raise SpotPhasePending("not acknowledged")

    host.admit_spot_phase = forge
    with pytest.raises(RuntimeError, match="pending was not acknowledged"):
        engine._process_bar([0, 100, 101, 99, 100, 1000])
    assert len(broker.calls) == before
    assert not any(r["kind"] == "bar_processed" for r in records)


def test_deferred_batch_bar_exports_complete_archive_with_explicit_non_evaluation():
    from koval.engine.spot_batch_observation import verify_spot_batch_archive

    engine, broker, host, records = admitted(batch=True)
    before = len(broker.calls)
    original_mark = engine._spot_batch._mark
    engine._process_bar([0, 100, 101, 99, 100, 1000])
    assert len(broker.calls) == before
    archive = engine.export_spot_v2()
    assert records[-1]["payload"]["mark"] == original_mark
    verify_spot_batch_archive(archive, broker.context, host)
    assert archive["execution"]["phase_admission"]["request"]["schema"] == PROFILE
    assert records[-1]["kind"] == "spot_state_v2"
    assert (
        next(r for r in records if r["kind"] == "bar_processed")["payload"]["evaluation"]
        == "deferred_rate_pending"
    )
    restored, next_broker, next_host, _ = admitted(batch=True, reconcile=False)
    before = list(next_broker.calls)
    restored.restore_spot_v2(archive)
    assert next_broker.calls == before
    retained = restored.export_spot_v2()["execution"]
    assert retained["phase_admission"] == archive["execution"]["phase_admission"]
    assert retained["halted"] and retained["uncertain"]
    assert next_host.decisions == []  # Retained receipt is data, never fresh funding.


@pytest.mark.parametrize(
    "change",
    [
        "flags",
        "replace",
        "replace_and_raise",
        "phase_delegate",
        "broker",
        "emit",
        "emit_owned",
        "control_execution",
    ],
)
def test_deferred_bar_ack_cannot_change_owner_or_acknowledged_financial_state(change):
    replacement, _, _, _ = admitted()

    def attack(record):
        if record["kind"] != "bar_processed":
            return
        if change == "flags":
            engine._spot.halted = engine._spot.uncertain = False
            engine._spot.ready = True
        elif change in {"phase_delegate", "broker", "emit", "emit_owned"}:
            attribute = {"phase_delegate": "_admit_phase", "emit_owned": "_emit_owned"}.get(
                change, change
            )
            setattr(engine._spot, attribute, None)
        elif change == "control_execution":
            engine._spot.controls.execution = replacement._spot
        else:
            engine._spot = replacement._spot
            if change == "replace_and_raise":
                raise OSError("replacement ACK failed")

    engine, broker, _, _ = admitted(sink=attack)
    original = engine._spot
    before = len(broker.calls)
    with pytest.raises((RuntimeError, OSError)):
        engine._process_bar([0, 100, 101, 99, 100, 1000])
    assert original.persistence_failed and original.halted
    assert len(broker.calls) == before
    with pytest.raises(RuntimeError, match="storage failed"):
        engine._process_bar([60000, 100, 101, 99, 100, 1000])


@pytest.mark.parametrize("decision", ["pending", "funded"])
@pytest.mark.parametrize("batch", [False, True])
def test_bar_phase_callback_cannot_change_archived_input_history(decision, batch):
    engine, broker, host, _ = admitted(batch=batch)
    host.decision = decision
    original = host.admit_spot_phase
    before = len(broker.calls)

    def change_window(request):
        engine._window.c[-1] = 777
        return original(request)

    host.admit_spot_phase = change_window
    with pytest.raises(RuntimeError, match="bar admission source changed"):
        engine._process_bar([0, 100, 101, 99, 100, 1000])
    assert engine._spot.persistence_failed
    assert len(broker.calls) == before
