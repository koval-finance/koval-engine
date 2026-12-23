"""Explicit new-session batch profile at the original LiveEngine boundary."""

import json
from copy import copy, deepcopy
from dataclasses import replace
from decimal import Decimal

import numpy as np
import pytest

from koval.engine.live_engine import LiveEngine
from koval.engine.spot_batch_observation import PROFILE, verify_spot_batch_archive
from tests.engine.test_spot_batch_observation import ArchiveHost
from tests.engine.test_spot_fill_batch import batch
from tests.engine.test_spot_production import ProductionBroker, config, live
from tests.engine.test_spot_testnet import spot_graph


def new_engine(*, sink=None, host=None, history=None, on_fill=lambda _: None):
    records = []
    broker = ProductionBroker()
    engine = LiveEngine(
        spot_graph(),
        replace(config(), history=history),
        broker=broker,
        session_id="session",
        spot_host=host,
        spot_batch_profile=PROFILE,
        on_spot_batch_record=sink or records.append,
        on_fill=on_fill,
    )
    broker.context = engine.spot_batch_context
    broker.last_report = replace(broker.last_report, context=broker.context)
    engine.reconcile_spot_operational_v2()
    return engine, broker, records


def test_public_observation_final_ack_includes_original_position_sync():
    callbacks = []
    engine, broker, records = new_engine(on_fill=callbacks.append)
    batch(engine, broker, 16)
    receipt = engine.observe_spot_operational_v2()
    assert receipt["complete"] and receipt["added_fills"] == 16
    assert receipt["head"] == engine.checkpoint
    assert callbacks == []
    assert engine._account is engine._spot.ledger.account
    assert Decimal(engine.spot_account["base_quantity"]) == Decimal("1.999984")
    values = [json.loads(raw) for raw in records]
    assert all(r["version"] == PROFILE for r in values)
    assert not any(r["kind"] == "fill" for r in values)
    assert values[-1]["kind"] == "spot_state_v2"
    assert values[-1]["payload"]["account"] == receipt["account"]
    bundle = engine.export_spot_v2()
    verify_spot_batch_archive(bundle, engine.spot_batch_context, ArchiveHost(bundle))


def test_new_profile_is_selected_before_constructor_warmup_records():
    history = np.array([[0, 100, 101, 99, 100, 1], [60000, 100, 101, 99, 100, 1]])
    _, _, records = new_engine(history=history)
    values = [json.loads(raw) for raw in records]
    assert any(r["kind"] == "bar_received" for r in values)
    assert values[0]["sequence"] == 1
    assert all(r["version"] == PROFILE for r in values)


@pytest.mark.parametrize(
    "case", ["missing_sink", "unselected_sink", "mixed_sink", "unknown_profile"]
)
def test_new_profile_requires_exact_sink_pair_before_any_work(case):
    broker, writes = ProductionBroker(), []
    kwargs = dict(spot_batch_profile=PROFILE, on_spot_batch_record=writes.append)
    if case == "missing_sink":
        kwargs.pop("on_spot_batch_record")
    elif case == "unselected_sink":
        kwargs.pop("spot_batch_profile")
    elif case == "mixed_sink":
        kwargs["on_record"] = writes.append
    else:
        kwargs["spot_batch_profile"] = "unknown"
    with pytest.raises(ValueError, match="batch"):
        LiveEngine(spot_graph(), config(), broker=broker, **kwargs)
    assert writes == [] and broker.calls == []


def test_legacy_observation_and_archive_remain_unchanged():
    engine, broker, records = live()
    batch(engine, broker, 16)
    bundle = engine.observe_spot()
    assert bundle["execution"]["version"] == 2
    assert len([r for r in records if r["kind"] == "fill"]) == 16
    with pytest.raises(ValueError, match="batch profile"):
        engine.observe_spot_operational_v2()


def test_new_profile_refuses_legacy_archive_paths_before_broker_reads():
    engine, broker, _ = new_engine()
    before = list(broker.calls)
    with pytest.raises(ValueError, match="v2"):
        engine.observe_spot()
    with pytest.raises(ValueError, match="v2"):
        engine.restore_spot({})
    assert broker.calls == before


def test_caught_live_engine_reentry_poisons_batch_ack():
    engine, broker, records = new_engine()
    batch(engine, broker, 16)

    def sink(raw):
        if json.loads(raw)["kind"] == "spot_fill_batch_v2":
            with pytest.raises(RuntimeError, match="reentrant"):
                engine.halt_spot_entries("recursive control")
        records.append(raw)

    engine._spot_batch._sink = sink
    with pytest.raises(RuntimeError):
        engine.observe_spot_operational_v2()
    assert engine._spot.persistence_failed
    assert not engine._spot.ledger.events


def test_full_public_v2_restore_is_inhibited_and_preserves_original_facts():
    engine, broker, _ = new_engine()
    batch(engine, broker, 16)
    engine.observe_spot_operational_v2()
    bundle = engine.export_spot_v2()
    rb = ProductionBroker()
    restored = LiveEngine(
        spot_graph(),
        config(),
        broker=rb,
        session_id="session",
        spot_batch_profile=PROFILE,
        on_spot_batch_record=lambda _: None,
        spot_host=ArchiveHost(bundle),
    )
    restored.restore_spot_v2(bundle)
    assert restored.spot_account["entries_halted"]
    assert restored.spot_account["base_quantity"] == engine.spot_account["base_quantity"]
    assert restored._spot.last_report is None and restored._spot.last_revision is None
    assert restored.export_spot_v2() == bundle
    assert rb.calls == []


@pytest.mark.parametrize("change", ["cash", "caught_reentry", "input"])
def test_restore_host_callback_cannot_change_verified_facts_or_fresh_target(change):
    from koval.engine.run_identity import content_sha256

    engine, broker, _ = new_engine()
    batch(engine, broker, 16)
    engine.observe_spot_operational_v2()
    bundle = engine.export_spot_v2()
    original = deepcopy(bundle)
    restored = None

    class Host(ArchiveHost):
        def verify_spot_restore(self, value):
            verified = super().verify_spot_restore(value)
            if change == "cash":
                restored._spot.ledger.cash += Decimal(7)
            elif change == "caught_reentry":
                with pytest.raises(RuntimeError, match="reentrant"):
                    restored.observe_spot_operational_v2()
            else:
                bundle["records"][-1]["payload"]["mark"] = "999"
                return content_sha256(bundle)
            return verified

    rb, writes = ProductionBroker(), []
    restored = LiveEngine(
        spot_graph(),
        config(),
        broker=rb,
        session_id="session",
        spot_batch_profile=PROFILE,
        on_spot_batch_record=writes.append,
        spot_host=Host(bundle),
    )
    with pytest.raises((RuntimeError, ValueError)):
        restored.restore_spot_v2(bundle)
    assert restored._spot.persistence_failed
    assert not restored._spot.ledger.events and not rb.calls and not writes
    with pytest.raises((RuntimeError, ValueError)):
        restored.restore_spot_v2(original)


def test_restored_public_account_preserves_verified_archived_valuation():
    history = np.array([[0, 110, 111, 109, 110, 1]])
    engine, broker, _ = new_engine(history=history)
    batch(engine, broker, 16)
    engine.observe_spot_operational_v2()
    bundle = engine.export_spot_v2()
    restored = LiveEngine(
        spot_graph(),
        config(),
        broker=ProductionBroker(),
        session_id="session",
        spot_batch_profile=PROFILE,
        on_spot_batch_record=lambda _: None,
        spot_host=ArchiveHost(bundle),
    )
    restored.restore_spot_v2(bundle)
    assert restored.spot_account["equity"] == engine.spot_account["equity"]
    assert restored.export_spot_v2() == bundle


@pytest.mark.parametrize("prefix", [False, True])
@pytest.mark.parametrize("change", ["batch", "spot", "inner_spot", "account", "journal"])
def test_restore_refuses_replaced_live_owners_and_inhibits_every_public_path(prefix, change):
    from koval.engine.live_feed import StopSignal

    engine, broker, _ = new_engine()
    batch(engine, broker, 16)
    engine.observe_spot_operational_v2()
    bundle = engine.export_spot_v2()
    if prefix:
        bundle.pop("execution")

    class Host(ArchiveHost):
        def verify_spot_restore(self, value):
            result = super().verify_spot_restore(value)
            if change == "inner_spot":
                original_owner._spot = None
            else:
                name = {
                    "batch": "_spot_batch",
                    "spot": "_spot",
                    "account": "_account",
                    "journal": "_journal",
                }[change]
                setattr(restored, name, copy(getattr(restored, name)))
            return result

    rb, writes = ProductionBroker(), []
    restored = LiveEngine(
        spot_graph(),
        config(),
        broker=rb,
        session_id="session",
        spot_batch_profile=PROFILE,
        on_spot_batch_record=writes.append,
        spot_host=Host(bundle),
    )
    original_owner, original_spot = restored._spot_batch, restored._spot
    operation = restored.restore_spot_prefix_v2 if prefix else restored.restore_spot_v2
    with pytest.raises(RuntimeError, match="restore target"):
        operation(bundle)
    assert original_owner._failed and original_spot.persistence_failed
    assert not original_spot.ledger.events

    class Feed:
        def bars(self, _):
            pytest.fail("failed restore may not reach a feed")

    for call in (
        restored.watch_orders,
        restored.observe_spot_operational_v2,
        restored.observe_spot,
        lambda: restored.run(Feed(), StopSignal()),
        lambda: restored.spot_account,
    ):
        with pytest.raises(RuntimeError, match="restore"):
            call()
    assert not rb.calls and not writes


@pytest.mark.parametrize("boundary", ["byte_ack", "order_callback"])
def test_outer_ownership_is_checked_before_batch_commit_or_order_dispatch(boundary):
    from tests.engine.test_spot_production_controls import submit

    engine = None
    records = []

    def detach():
        engine._spot = copy(engine._spot)
        engine._spot.ledger = copy(engine._spot.ledger)
        engine._spot.ledger.cash = Decimal(1007)

    def sink(raw):
        records.append(raw)
        if boundary == "byte_ack" and json.loads(raw)["kind"] == "spot_fill_batch_v2":
            detach()

    def callback(_):
        if boundary == "order_callback":
            detach()

    broker = ProductionBroker()
    engine = LiveEngine(
        spot_graph(),
        config(),
        broker=broker,
        session_id="session",
        spot_batch_profile=PROFILE,
        on_spot_batch_record=sink,
        on_order_intent=callback,
    )
    broker.context = engine.spot_batch_context
    broker.last_report = replace(broker.last_report, context=broker.context)
    engine.reconcile_spot_operational_v2()
    original_owner, original_spot = engine._spot_batch, engine._spot
    if boundary == "byte_ack":
        batch(engine, broker, 16)
        operation = engine.observe_spot_operational_v2
    else:

        def operation():
            return submit(engine, broker)

    calls = len(broker.calls)
    with pytest.raises(RuntimeError):
        operation()
    assert original_owner._failed and original_spot.persistence_failed
    assert not original_spot.ledger.events
    assert not any(c[0] == "entry" for c in broker.calls[calls:])
    with pytest.raises(RuntimeError):
        engine.watch_orders()


def test_reader_waiting_before_restore_failure_rechecks_after_lock_acquisition(monkeypatch):
    import threading

    from koval.engine import live_engine as live_module

    source, broker, _ = new_engine()
    batch(source, broker, 16)
    source.observe_spot_operational_v2()
    bundle = source.export_spot_v2()
    waiting, observations = threading.Event(), []

    class Lock:
        def __init__(self):
            self.lock = threading.RLock()

        def __enter__(self):
            if threading.current_thread().name == "batch-reader":
                waiting.set()
            self.lock.acquire()
            return self

        def __exit__(self, *_):
            self.lock.release()

    class Host(ArchiveHost):
        def verify_spot_restore(self, value):
            super().verify_spot_restore(value)
            reader.start()
            assert waiting.wait(5)
            raise ValueError("synthetic host refusal")

    monkeypatch.setattr(live_module, "RLock", Lock)
    engine = LiveEngine(
        spot_graph(),
        config(),
        broker=ProductionBroker(),
        session_id="session",
        spot_batch_profile=PROFILE,
        on_spot_batch_record=lambda _: None,
        spot_host=Host(bundle),
    )

    def read():
        try:
            observations.append(engine.spot_account)
        except RuntimeError:
            observations.append("refused")

    reader = threading.Thread(target=read, name="batch-reader")
    with pytest.raises(ValueError, match="host refusal"):
        engine.restore_spot_v2(bundle)
    reader.join(5)
    assert not reader.is_alive() and observations == ["refused"]
    with pytest.raises(RuntimeError):
        _ = engine.checkpoint


def test_operational_inventory_mark_matches_original_live_bar_semantics():
    history = np.array([[0, 110, 111, 109, 110, 1]])
    engine, broker, _ = new_engine(history=history)
    batch(engine, broker, 16)
    result = engine.observe_spot_operational_v2()
    assert result["account"]["equity"] == engine.spot_account["equity"]
    assert Decimal(result["account"]["equity"]) == Decimal("1019.998240")
    bundle = engine.export_spot_v2()
    verify_spot_batch_archive(bundle, engine.spot_batch_context, ArchiveHost(bundle))


def test_public_run_keeps_session_end_before_final_acknowledged_state():
    from koval.engine.live_feed import StopSignal

    engine, broker, records = new_engine()

    class EmptyFeed:
        def bars(self, stop):
            return iter(())

    engine.run(EmptyFeed(), StopSignal())
    values = [json.loads(raw) for raw in records]
    assert any(
        r["kind"] == "event" and r["payload"].get("event_type") == "SESSION_END" for r in values
    )
    assert values[-1]["kind"] == "spot_state_v2"
    bundle = engine.export_spot_v2()
    verify_spot_batch_archive(bundle, engine.spot_batch_context, ArchiveHost(bundle))
    assert not [c for c in broker.calls if c[0] in {"entry", "exit", "cancel_all"}]


def test_public_custody_finish_preserves_original_authority_and_no_venue_mutation():
    from tests.engine.test_spot_production_controls import MUTATIONS, Host

    host = Host()
    engine, broker, records = new_engine(host=host)
    batch(engine, broker, 16)
    engine.observe_spot_operational_v2()
    before = len(broker.calls)
    result = engine.finish_spot_operational_v2(
        disposition="custody_transferred", evidence_hash="proof"
    )
    assert result["complete"] and result["halted"]
    assert host.calls[-1]["action"] == "finish"
    assert not [c for c in broker.calls[before:] if c[0] in MUTATIONS]
    values = [json.loads(raw) for raw in records]
    assert len([r for r in values if r["kind"] == "spot_finish"]) == 1
    assert values[-1]["kind"] == "spot_state_v2"
    bundle = engine.export_spot_v2()
    verify_spot_batch_archive(bundle, engine.spot_batch_context, ArchiveHost(bundle))


def test_non_fill_trade_callback_and_strategy_cleanup_are_delivered_once(monkeypatch):
    engine, _, records = new_engine()
    calls = []
    monkeypatch.setattr(engine._strategy, "on_close_position", lambda *args: calls.append(args))
    engine._open_setup = object()
    engine._trade_id = 7
    engine._spot._write("trade", {"pnl": 1.0})
    assert calls == [(7, {"pnl": 1.0})]
    assert engine._open_setup is None
    assert len([r for r in records if json.loads(r)["kind"] == "trade"]) == 1


@pytest.mark.parametrize("operation", ["watch", "terminal_run"])
def test_restored_batch_instance_refuses_all_public_execution_entry_points(operation):
    from koval.engine.live_feed import StopSignal
    from tests.engine.test_spot_production_controls import Host

    engine, broker, _ = new_engine(host=Host())
    batch(engine, broker, 16)
    engine.observe_spot_operational_v2()
    if operation == "terminal_run":
        engine.finish_spot_operational_v2(disposition="custody_transferred", evidence_hash="proof")
    bundle = engine.export_spot_v2()
    rb, writes = ProductionBroker(), []
    restored = LiveEngine(
        spot_graph(),
        config(),
        broker=rb,
        session_id="session",
        spot_batch_profile=PROFILE,
        on_spot_batch_record=writes.append,
        spot_host=ArchiveHost(bundle),
    )
    restored.restore_spot_v2(bundle)
    rb.context = restored.spot_batch_context
    rb.last_report = replace(broker.last_report, context=rb.context)

    class EmptyFeed:
        def bars(self, stop):
            return iter(())

    with pytest.raises(RuntimeError, match="inhibited"):
        if operation == "watch":
            restored.watch_orders()
        else:
            restored.run(EmptyFeed(), StopSignal())
    assert rb.calls == [] and writes == []


def test_successful_between_bar_watch_keeps_complete_export():
    engine, _, records = new_engine()
    engine.watch_orders()
    assert json.loads(records[-1])["kind"] == "spot_state_v2"
    bundle = engine.export_spot_v2()
    verify_spot_batch_archive(bundle, engine.spot_batch_context, ArchiveHost(bundle))


def test_run_identity_distinguishes_the_batch_protocol():
    legacy, _, _ = live()
    engine, _, _ = new_engine()
    assert legacy._run_identity() != engine._run_identity()
    assert engine._spot_execution_metadata()["observation_profile"] == PROFILE
    assert "observation_profile" not in legacy._spot_execution_metadata()


def test_interrupted_non_fill_callback_poison_prevents_unproved_retry():
    from tests.engine.test_spot_production_controls import submit

    writes = []
    broker = ProductionBroker()

    def interrupted(_):
        raise KeyboardInterrupt("callback interrupted")

    engine = LiveEngine(
        spot_graph(),
        config(),
        broker=broker,
        session_id="session",
        spot_batch_profile=PROFILE,
        on_spot_batch_record=writes.append,
        on_order_intent=interrupted,
    )
    broker.context = engine.spot_batch_context
    broker.last_report = replace(broker.last_report, context=broker.context)
    engine.reconcile_spot_operational_v2()
    with pytest.raises(KeyboardInterrupt):
        submit(engine, broker)
    assert engine._spot_batch._failed and engine._spot.persistence_failed
    assert len([r for r in writes if json.loads(r)["kind"] == "order_intent"]) == 1
    before = list(broker.calls)
    with pytest.raises(RuntimeError, match="storage"):
        engine.observe_spot_operational_v2()
    assert broker.calls == before
