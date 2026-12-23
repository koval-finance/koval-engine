"""An explicitly selected host phase may defer closure before any broker work."""

from copy import copy, deepcopy
from dataclasses import replace

import pytest

from koval.engine.live_engine import LiveEngine
from koval.engine.run_identity import content_sha256
from tests.engine.test_spot_production import ProductionBroker, config, spot_graph
from tests.engine.test_spot_production_controls import Host, event, submit

PROFILE = "koval_spot_phase_admission_v1"


class PhaseHost(Host):
    def __init__(self):
        super().__init__()
        self.decisions = []
        self.decision = "pending"
        self.by_phase = {}

    def admit_spot_phase(self, request):
        from koval.engine.spot_control import SpotPhaseAdmission

        self.decisions.append(deepcopy(request))
        return SpotPhaseAdmission(
            request_sha256=content_sha256(request),
            receipt_id=f"phase-{len(self.decisions)}",
            decision=self.by_phase.get(request["phase"], self.decision),
            evidence_sha256=content_sha256({"synthetic_selected_phase": request}),
        )


def admitted(host=None, sink=None, **options):
    records = []
    host = host or PhaseHost()
    broker = ProductionBroker()
    engine = LiveEngine(
        spot_graph(),
        config(),
        broker=broker,
        session_id="session",
        on_record=sink or records.append,
        spot_host=host,
        spot_phase_admission_profile=PROFILE,
        **options,
    )
    broker.context = engine.spot_state["execution"]["context"]
    broker.last_report = replace(broker.last_report, context=broker.context)
    engine.reconcile_spot()
    return engine, broker, records, host


def acquire(engine, broker):
    submit(engine, broker)
    broker.events = [event(broker)]
    broker.last_report = replace(
        broker.last_report,
        quote_balance="800",
        base_quantity="2",
        base_free="2",
        fees_complete=True,
        terminal_order_ids=("entry",),
    )
    engine.observe_spot()


def test_pending_close_acknowledges_state_before_any_broker_read_or_attempt():
    from koval.engine.spot_control import SpotPhasePending

    engine, broker, records, host = admitted()
    acquire(engine, broker)
    before = deepcopy(engine.spot_state["execution"])
    calls = len(broker.calls)
    with pytest.raises(SpotPhasePending):
        engine.close_spot()
    state = engine.spot_state["execution"]
    assert len(broker.calls) == calls
    assert state["close_attempted"] is False and state["close_id"] is None
    assert state["events"] == before["events"]
    assert state["intents"] == before["intents"]
    assert state["protection"] == before["protection"]
    assert state["halted"] is state["uncertain"] is True
    assert state["phase_admission"]["authorization"]["decision"] == "pending"
    assert records[-2]["kind"] == "spot_phase_admission"
    assert records[-1]["kind"] == "spot_state"
    assert records[-1]["payload"] == state
    assert state["binding"]["phase_admission_profile"] == PROFILE
    assert host.decisions[0]["context"] == state["context"]


def test_failed_protection_uses_same_preclose_boundary_without_consuming_attempt():
    from koval.engine.spot_control import SpotPhasePending

    engine, broker, records, host = admitted()
    acquire(engine, broker)

    def reject(_):
        raise RuntimeError("synthetic protection refused")

    broker.protection_response = reject
    with pytest.raises(SpotPhasePending):
        engine.supervise_spot()
    state = engine.spot_state["execution"]
    assert len(host.decisions) == 1
    assert not any(c[0] in {"exit", "cancel_all"} for c in broker.calls)
    assert not any(r["kind"] == "spot_cancel_all" for r in records)
    assert state["close_attempted"] is False and state["close_id"] is None
    assert engine.spot_account["base_quantity"] == "2"
    assert records[-1]["kind"] == "spot_state"
    assert records[-1]["payload"] == state


def test_protection_ack_can_defer_only_its_following_confirmation_read():
    from koval.engine.spot_control import SpotPhasePending
    from tests.engine.spot_fixtures import protection

    engine, broker, records, host = admitted()
    acquire(engine, broker)
    broker.protection_response = lambda intent: replace(protection(intent), context=broker.context)
    with pytest.raises(SpotPhasePending):
        engine.supervise_spot()
    assert [request["phase"] for request in host.decisions] == ["protection_confirmation"]
    state = engine.spot_state["execution"]
    assert len(state["protection_acks"]) == 1
    assert not any(c[0] in {"exit", "cancel_all"} for c in broker.calls)
    assert state["close_attempted"] is False
    assert state["phase_admission"]["request"]["phase"] == "protection_confirmation"
    assert state["protection"] is None  # The second confirmation has not happened.
    assert records[-1]["kind"] == "spot_state"
    assert records[-1]["payload"] == state
    before = sum(c[0] == "protect" for c in broker.calls)
    engine.observe_spot()
    assert engine.spot_account["protection"] is not None
    assert sum(c[0] == "protect" for c in broker.calls) == before == 1


def test_sell_ack_can_defer_first_fill_read_without_another_sell():
    from koval.engine.spot_control import SpotPhasePending

    engine, broker, records, host = admitted()
    acquire(engine, broker)
    host.by_phase["pre_close"] = "funded"
    with pytest.raises(SpotPhasePending):
        engine.close_spot()
    assert [r["phase"] for r in host.decisions] == ["pre_close", "exit_observation"]
    state = engine.spot_state["execution"]
    assert state["close_attempted"] is True and state["close_id"]
    assert state["order_acks"][-1]["client_order_id"] == state["close_id"]
    assert sum(c[0] == "exit" for c in broker.calls) == 1
    assert records[-1]["payload"] == state
    engine.observe_spot()
    assert sum(c[0] == "exit" for c in broker.calls) == 1


@pytest.mark.parametrize("kind", ["spot_phase_admission", "spot_state"])
def test_pending_ack_failure_poison_prevents_broker_work_and_resume(kind):
    from koval.engine.spot_control import SpotPhasePending

    engine, broker, _, _ = admitted()
    acquire(engine, broker)
    before = len(broker.calls)

    def fail(record):
        if record["kind"] == kind:
            raise OSError("synthetic lost ACK")

    engine._journal.sink = fail
    with pytest.raises(OSError, match="lost ACK"):
        engine.close_spot()
    with pytest.raises(RuntimeError, match="storage failed") as caught:
        engine.close_spot()
    assert not isinstance(caught.value, SpotPhasePending)
    assert len(broker.calls) == before
    assert engine.spot_state["execution"]["close_attempted"] is False


def test_pending_restore_preserves_receipt_but_never_reuses_funding():
    from koval.engine.spot_control import SpotPhasePending

    engine, broker, _, _ = admitted()
    acquire(engine, broker)
    with pytest.raises(SpotPhasePending):
        engine.close_spot()
    saved = engine.spot_state
    restored, next_broker, _, host = admitted()
    # Full restore requires a fresh instance, with no admission/reconcile I/O.
    fresh_records = []
    restored = LiveEngine(
        spot_graph(),
        config(),
        broker=next_broker,
        session_id="session",
        on_record=fresh_records.append,
        spot_host=host,
        spot_phase_admission_profile=PROFILE,
    )
    before = len(next_broker.calls)
    restored.restore_spot(saved)
    assert len(next_broker.calls) == before
    assert (
        restored.spot_state["execution"]["phase_admission"] == saved["execution"]["phase_admission"]
    )
    with pytest.raises(SpotPhasePending):
        restored.close_spot()
    assert len(host.decisions) == 1
    assert len(next_broker.calls) == before


def test_legacy_close_never_calls_optional_host_phase_method():
    from tests.engine.test_spot_production_controls import acquired

    host = PhaseHost()
    engine, broker, _ = acquired(host)
    with pytest.raises(RuntimeError, match="closure unconfirmed"):
        engine.close_spot()
    assert not host.decisions
    assert "phase_admission" not in engine.spot_state["execution"]
    assert "phase_admission_profile" not in engine.spot_state["execution"]["binding"]
    assert any(c[0] == "cancel_all" for c in broker.calls)


@pytest.mark.parametrize("field", ["missing", "decision", "evidence", "phase", "checkpoint"])
def test_full_archive_refuses_changed_or_missing_phase_receipt(field):
    from koval.engine.spot_archive import verify_spot_archive
    from koval.engine.spot_control import SpotPhasePending

    engine, broker, _, host = admitted()
    acquire(engine, broker)
    with pytest.raises(SpotPhasePending):
        engine.close_spot()
    saved = engine.spot_state
    # This assertion distinguishes a corrupted receipt refusal from an unrelated
    # archive/context defect.
    verify_spot_archive(saved, broker.context, host)
    corrupt = deepcopy(saved)
    packet = corrupt["execution"]["phase_admission"]
    if field == "missing":
        corrupt["execution"]["phase_admission"] = None
    elif field == "decision":
        packet["authorization"]["decision"] = "funded"
    elif field == "evidence":
        packet["authorization"]["evidence_sha256"] = "0" * 64
    elif field == "phase":
        packet["request"]["phase"] = "exit_observation"
    else:
        packet["request"]["checkpoint"]["sequence"] -= 1
    with pytest.raises(ValueError, match="phase"):
        verify_spot_archive(corrupt, broker.context, host)


@pytest.mark.parametrize(
    "boundary,change",
    [
        (boundary, change)
        for boundary in ("host", "spot_phase_admission", "spot_state")
        for change in ("owner", "state", "record")
        if (boundary, change) != ("host", "record")
    ],
)
def test_phase_callback_mutation_cannot_dispatch_or_acknowledge_pending(boundary, change):
    engine, broker, _, host = admitted()
    acquire(engine, broker)
    host.decision = "funded"
    original_spot = engine._spot
    before = len(broker.calls)

    def mutate(record=None):
        if change == "owner":
            engine._spot = copy(original_spot)
        elif change == "state":
            original_spot.close_attempted = True
        else:
            record["payload"]["tampered"] = True

    if boundary == "host":
        prior = host.admit_spot_phase

        def admit(request):
            result = prior(request)
            mutate()
            return result

        host.admit_spot_phase = admit
    else:

        def sink(record):
            if record["kind"] == boundary:
                mutate(record)

        engine._journal.sink = engine._spot_archive_sink_factory(sink)
    from koval.engine.spot_control import SpotPhasePending

    with pytest.raises(RuntimeError) as caught:
        engine.close_spot()
    assert not isinstance(caught.value, SpotPhasePending)
    assert original_spot.persistence_failed
    assert len(broker.calls) == before
    with pytest.raises(RuntimeError, match="storage failed"):
        engine.observe_spot()
    assert len(broker.calls) == before


@pytest.mark.parametrize("selection", ["profile", "host", "sink", "batch", "testnet"])
def test_invalid_phase_selection_refuses_before_any_broker_call(selection):
    from tests.engine.spot_fixtures import ScriptedSpotBroker

    broker = ProductionBroker()
    kwargs = dict(
        broker=broker,
        on_record=lambda _: None,
        spot_host=PhaseHost(),
        spot_phase_admission_profile=PROFILE,
    )
    if selection == "profile":
        kwargs["spot_phase_admission_profile"] = "unsupported"
    elif selection == "host":
        kwargs["spot_host"] = Host()
    elif selection == "sink":
        kwargs["on_record"] = None
    elif selection == "batch":
        kwargs["spot_batch_profile"] = "koval_spot_fill_batch_v1"
    else:
        broker = ScriptedSpotBroker()
        kwargs["broker"] = broker
    with pytest.raises(ValueError, match="phase admission"):
        LiveEngine(spot_graph(), config(), **kwargs)
    assert broker.calls == []


@pytest.mark.parametrize("replacement", [None, lambda _: None])
def test_host_cannot_disable_or_replace_selected_continuation_delegate(replacement):
    engine, broker, _, host = admitted()
    acquire(engine, broker)
    host.decision = "funded"
    prior = host.admit_spot_phase

    def admit(request):
        result = prior(request)
        engine._spot._admit_phase = replacement
        return result

    host.admit_spot_phase = admit
    before = len(broker.calls)
    with pytest.raises(RuntimeError, match="phase admission"):
        engine.close_spot()
    assert engine._spot.persistence_failed
    assert len(broker.calls) == before


def test_swallowed_mutating_reentry_cannot_continue_funded_phase():
    engine, broker, _, host = admitted()
    acquire(engine, broker)
    host.decision = "funded"
    prior = host.admit_spot_phase

    def admit(request):
        with pytest.raises(RuntimeError, match="reentrant"):
            engine.close_spot()
        return prior(request)

    host.admit_spot_phase = admit
    before = len(broker.calls)
    with pytest.raises(RuntimeError, match="phase admission|storage failed"):
        engine.close_spot()
    assert len(broker.calls) == before


@pytest.mark.parametrize("boundary", ["host", "spot_phase_admission", "spot_state"])
def test_callback_cannot_manufacture_acknowledged_pending_exception(boundary):
    from koval.engine.spot_control import SpotPhasePending

    engine, broker, _, host = admitted()
    acquire(engine, broker)
    before = len(broker.calls)
    if boundary == "host":

        def admit(_):
            raise SpotPhasePending("forged pending")

        host.admit_spot_phase = admit
    else:

        def sink(record):
            if record["kind"] == boundary:
                raise SpotPhasePending("forged pending")

        engine._journal.sink = engine._spot_archive_sink_factory(sink)
    with pytest.raises(RuntimeError) as caught:
        engine.close_spot()
    assert not isinstance(caught.value, SpotPhasePending)
    assert engine._spot.persistence_failed
    assert len(broker.calls) == before


@pytest.mark.parametrize("boundary", ["spot_phase_admission", "spot_state"])
@pytest.mark.parametrize("result_kind", ["coroutine", "generator", "future", "false"])
def test_deferred_or_non_none_sink_result_is_not_a_phase_ack(boundary, result_kind):
    from concurrent.futures import Future

    from koval.engine.spot_control import SpotPhasePending

    engine, broker, _, _ = admitted()
    acquire(engine, broker)
    before = len(broker.calls)
    entered = []

    async def persist():
        entered.append(True)

    values = dict(
        coroutine=persist, generator=lambda: (v for v in (1,)), future=Future, false=lambda: False
    )
    returned = []

    def sink(record):
        if record["kind"] == boundary:
            value = values[result_kind]()
            returned.append(value)
            return value

    engine._journal.sink = engine._spot_archive_sink_factory(sink)
    try:
        with pytest.raises(RuntimeError) as caught:
            engine.close_spot()
        assert not isinstance(caught.value, SpotPhasePending)
        assert engine._spot.persistence_failed
        assert len(broker.calls) == before
        assert not entered
    finally:
        for value in returned:
            close = getattr(value, "close", None)
            if close:
                close()


@pytest.mark.parametrize("phase", ["pre_close", "protection_confirmation", "exit_observation"])
@pytest.mark.parametrize("route", ["bundle", "input"])
def test_complete_phase_archive_joins_ack_and_checkpoint_for_each_public_input(phase, route):
    from koval.engine.spot_archive import SpotArchiveInput, verify_spot_archive
    from koval.engine.spot_control import SpotPhasePending
    from tests.engine.spot_fixtures import protection
    from tests.engine.test_spot_archive_input import InputHost, budget

    engine, broker, _, host = admitted()
    acquire(engine, broker)
    if phase == "protection_confirmation":
        broker.protection_response = lambda intent: replace(
            protection(intent), context=broker.context
        )
        action = engine.supervise_spot
    else:
        action = engine.close_spot
        if phase == "exit_observation":
            host.by_phase["pre_close"] = "funded"
    with pytest.raises(SpotPhasePending):
        action()
    saved = engine.spot_state
    assert saved["execution"]["phase_admission"]["request"]["phase"] == phase
    if route == "input":
        host = InputHost(saved)
        saved = SpotArchiveInput.from_bundle(saved, limits=budget(saved))
    verify_spot_archive(saved, broker.context, host)


def test_finalization_cannot_emit_stopped_after_acknowledged_pending_close():
    from koval.engine.spot_control import SpotPhasePending

    engine, broker, records, _ = admitted()
    acquire(engine, broker)
    before = len(broker.calls)
    mark = len(records)
    with pytest.raises(SpotPhasePending):
        engine._finalize()
    assert len(broker.calls) == before
    assert not any(r["kind"] == "engine_stopped" for r in records[mark:])
    assert engine.spot_state["execution"]["close_attempted"] is False


@pytest.mark.parametrize("boundary", ["host", "spot_phase_admission", "spot_state"])
def test_phase_interruption_never_dispatches_or_returns_pending_success(boundary):
    engine, broker, _, host = admitted()
    acquire(engine, broker)
    before = len(broker.calls)
    if boundary == "host":

        def admit(_):
            raise KeyboardInterrupt("synthetic interruption")

        host.admit_spot_phase = admit
    else:

        def sink(record):
            if record["kind"] == boundary:
                raise KeyboardInterrupt("synthetic interruption")

        engine._journal.sink = engine._spot_archive_sink_factory(sink)
    with pytest.raises(KeyboardInterrupt, match="synthetic interruption"):
        engine.close_spot()
    assert engine._spot.persistence_failed
    with pytest.raises(RuntimeError, match="storage failed"):
        engine.observe_spot()
    assert len(broker.calls) == before


@pytest.mark.parametrize("route", ["bundle", "input"])
@pytest.mark.parametrize("boundary", ["verify", "spot_restore", "spot_state"])
@pytest.mark.parametrize("mutation", ["delegate", "profile", "owner", "pending"])
def test_restore_callbacks_cannot_disable_selected_phase_contract(route, boundary, mutation):
    from koval.engine.spot_archive import SpotArchiveInput
    from koval.engine.spot_control import SpotPhasePending
    from tests.engine.test_spot_archive_input import budget

    original, original_broker, _, _ = admitted()
    acquire(original, original_broker)
    with pytest.raises(SpotPhasePending):
        original.close_spot()
    bundle = original.spot_state
    host, broker = PhaseHost(), ProductionBroker()
    engine = LiveEngine(
        spot_graph(),
        config(),
        broker=broker,
        session_id="session",
        on_record=lambda _: None,
        spot_host=host,
        spot_phase_admission_profile=PROFILE,
    )
    owner = engine._spot
    broker.context = owner.context
    broker.last_report = replace(broker.last_report, context=broker.context)

    def mutate():
        if mutation == "pending":
            raise SpotPhasePending("callback forged pending")
        elif mutation == "delegate":
            owner._admit_phase = None
        elif mutation == "profile":
            engine._spot_phase_admission_profile = None
        else:
            engine._spot = copy(owner)

    def verify(_):
        if boundary == "verify":
            mutate()
        return content_sha256(bundle)

    def sink(record):
        if record["kind"] == boundary:
            mutate()

    host.verify_spot_restore = verify
    host.verify_spot_archive_input = verify
    engine._journal.sink = engine._spot_archive_sink_factory(sink)
    source = (
        bundle if route == "bundle" else SpotArchiveInput.from_bundle(bundle, limits=budget(bundle))
    )
    with pytest.raises((RuntimeError, ValueError)) as caught:
        engine.restore_spot(source)
    assert not isinstance(caught.value, SpotPhasePending)
    assert owner.persistence_failed
    assert broker.calls == []
    with pytest.raises(RuntimeError, match="storage failed"):
        engine.close_spot()
    assert broker.calls == []
