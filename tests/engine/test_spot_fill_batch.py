"""Per-fill validation must not traverse or copy accumulated execution history."""

from dataclasses import replace
from decimal import Decimal

import pytest

from koval.engine.spot_account import SpotLedger
from koval.engine.spot_contract import SpotFee
from tests.engine.test_spot_production import live
from tests.engine.test_spot_production_controls import event, submit


def batch(engine, broker, count=32):
    submit(engine, broker)
    fills = [
        event(
            broker,
            f"buy-{i}",
            quantity=str(Decimal(2) / count),
            status="filled" if i == count - 1 else "partial",
            fees=(SpotFee("BTC", "0.000001"),),
        )
        for i in range(count)
    ]
    broker.events = fills
    broker.last_report = replace(
        broker.last_report,
        quote_balance="800",
        base_quantity=str(Decimal(2) - count * Decimal("0.000001")),
        fills=tuple(fills),
        terminal_order_ids=("entry",),
        fees_complete=True,
    )
    return fills


def corrupt_containers(value):
    if isinstance(value, dict):
        for child in tuple(value.values()):
            corrupt_containers(child)
        value["__caller_mutation__"] = True
    elif isinstance(value, (tuple, list)):
        for child in tuple(value):
            corrupt_containers(child)
        if isinstance(value, list):
            value.append("__caller_mutation__")


@pytest.mark.parametrize("work", ["copy", "events", "account"])
def test_batch_validation_does_not_repeat_history_work(monkeypatch, work):
    engine, broker, _ = live()
    fills = batch(engine, broker)
    ledger = engine._spot.ledger
    calls = []

    if work == "copy":

        def forbid_copy(*args):
            raise AssertionError("copied the entire Spot ledger")

        monkeypatch.setattr(SpotLedger, "__deepcopy__", forbid_copy, raising=False)
    elif work == "events":

        class CountedEvents(dict):
            def values(self):
                calls.append(None)
                return super().values()

        ledger.events = CountedEvents(ledger.events)
    else:
        snapshot = ledger.account.snapshot

        def counted_snapshot():
            calls.append(None)
            return snapshot()

        monkeypatch.setattr(ledger.account, "snapshot", counted_snapshot)

    state = engine.observe_spot()
    # Two full exports each traverse events for both state and observation hash;
    # one final account synchronization computes the historical cash totals.
    assert len(calls) <= (4 if work == "events" else 1)
    assert len(state["execution"]["events"]) == len(fills)
    assert Decimal(engine.spot_account["base_quantity"]) == Decimal("1.999968")
    assert Decimal(engine.spot_account["valued_fees"]) == Decimal("0.0032")


def test_prepared_fill_does_not_change_exact_or_projected_account():
    engine, broker, _ = live()
    value = batch(engine, broker)[0]
    ledger = engine._spot.ledger
    before = ledger.snapshot("100"), ledger.account.snapshot(), ledger.account.ledger.entries
    prepare = getattr(ledger, "_prepare", None)
    assert callable(prepare), "non-mutating fill preparation is missing"
    plan = prepare(value, stop_price="90")
    assert (
        ledger.snapshot("100"),
        ledger.account.snapshot(),
        ledger.account.ledger.entries,
    ) == before
    assert ledger.events == {}
    assert ledger.entry_quantity("entry") == 0
    ledger._commit(plan)
    assert ledger.entry_quantity("entry") == Decimal("0.0625")
    assert ledger.quantity == Decimal("0.062499")
    assert ledger.events[value.event_id] == value
    assert ledger.account is engine._account
    with pytest.raises(RuntimeError, match="stale Spot fill plan"):
        ledger._commit(plan)


@pytest.mark.parametrize("failure", ["sink", "callback"])
def test_original_fill_ack_failure_leaves_all_live_financial_state_unmodified(failure):
    engine, broker, records = live()
    batch(engine, broker)
    ledger = engine._spot.ledger
    before = ledger.snapshot("100"), ledger.account.snapshot(), ledger.account.ledger.entries

    def fail(value):
        raise OSError("synthetic fill ACK loss")

    if failure == "sink":
        sink = engine._journal.sink

        def fail_fill(record):
            if record["kind"] == "fill":
                fail(record)
            sink(record)

        engine._journal.sink = fail_fill
    else:
        engine._on_fill = engine._record_callback("fill", fail)
    with pytest.raises(OSError, match="ACK loss"):
        engine.observe_spot()
    assert (
        ledger.snapshot("100"),
        ledger.account.snapshot(),
        ledger.account.ledger.entries,
    ) == before
    assert not ledger.events
    assert ledger.entry_quantity("entry") == 0
    assert bool([r for r in records if r["kind"] == "fill"]) == (failure == "callback")
    calls = list(broker.calls)
    with pytest.raises(RuntimeError, match="storage"):
        engine.observe_spot()
    assert broker.calls == calls


def test_gross_index_survives_public_restore_and_rejects_overfill_before_ack():
    from tests.engine.test_spot_production_restore import recovered

    engine, broker, _ = live()
    fills = batch(engine, broker)
    state = engine.observe_spot()
    restored, rb = recovered(state)
    restored.restore_spot(state)
    ledger = restored._spot.ledger
    assert ledger.entry_quantity("entry") == 2
    assert ledger.quantity == Decimal("1.999968")
    assert [f.event_id for f in ledger.events.values()] == [f.event_id for f in fills]
    assert "entry_quantities" not in state["execution"]
    rb.events = [event(rb, "overfill", quantity="0.000001")]
    checkpoint = restored.checkpoint
    with pytest.raises(ValueError, match="exceeds requested"):
        restored.observe_spot()
    assert restored.checkpoint == checkpoint
    assert ledger.entry_quantity("entry") == 2
    assert ledger.quantity == Decimal("1.999968")
    assert "overfill" not in ledger.events


def test_duplicate_and_zero_terminal_events_do_not_inflate_gross_index():
    engine, broker, _ = live()
    fills = batch(engine, broker)
    zero = event(broker, "cancel", quantity="0", status="canceled")
    broker.events = [fills[0], fills[0], zero, *fills[1:], zero]
    engine.observe_spot()
    ledger = engine._spot.ledger
    assert ledger.entry_quantity("entry") == 2
    assert len(ledger.events) == len(fills) + 1
    before = engine.checkpoint
    broker.events = [replace(fills[0], price="101")]
    with pytest.raises(ValueError, match="conflicting"):
        engine.observe_spot()
    assert engine.checkpoint == before
    assert ledger.entry_quantity("entry") == 2


def test_successful_fill_callback_observes_ack_before_live_application():
    engine, broker, records = live()
    fills = batch(engine, broker)
    observed = []

    def callback(payload):
        ledger = engine._spot.ledger
        assert payload["event_id"] == fills[len(observed)].event_id
        assert payload["event_id"] not in ledger.events
        assert sum(r["kind"] == "fill" for r in records) == len(observed) + 1
        assert ledger.entry_quantity("entry") == len(observed) * Decimal("0.0625")
        assert ledger.quantity == len(observed) * Decimal("0.062499")
        assert ledger.cash == Decimal(1000) - len(observed) * Decimal("6.25")
        observed.append(payload["event_id"])

    engine._on_fill = engine._record_callback("fill", callback)
    engine.observe_spot()
    assert observed == [f.event_id for f in fills]


def test_invalid_float_position_is_rejected_before_fill_ack_or_cash_mutation():
    engine, broker, records = live()
    batch(engine, broker)
    account = engine._account
    account.on_open(side="buy", entry_price=100, quantity=1, current_stop=float("nan"), margin=1)
    before = account.ledger.entries, account.open_position
    with pytest.raises(ValueError, match="position projection"):
        engine.observe_spot()
    assert account.ledger.entries == before[0]
    assert account.open_position is before[1]
    assert not [r for r in records if r["kind"] == "fill"]
    assert engine._spot.ledger.events == {}
    assert engine._spot.ledger.entry_quantity("entry") == 0


@pytest.mark.parametrize("change", ["owner", "fill", "mark", "position"])
def test_prepared_transition_cannot_commit_against_different_financial_state(change):
    engine, broker, _ = live()
    value = batch(engine, broker)[0]
    ledger = engine._spot.ledger
    ledger.apply(replace(value, event_id="seed"), stop_price="90")
    plan = ledger._prepare(value, stop_price="90")
    if change == "owner":
        ledger = SpotLedger(ledger.identity, "1000")
    elif change == "fill":
        ledger.apply(replace(value, event_id="intervening"), stop_price="90")
    elif change == "mark":
        ledger.mark("110", 1000)
    else:
        ledger.account.on_stop_update(95)
    before = ledger.snapshot("100"), ledger.account.snapshot(), ledger.account.ledger.entries
    with pytest.raises(RuntimeError, match="stale Spot fill plan"):
        ledger._commit(plan)
    assert (
        ledger.snapshot("100"),
        ledger.account.snapshot(),
        ledger.account.ledger.entries,
    ) == before


def test_cash_record_validation_precedes_original_fill_ack(monkeypatch):
    from koval.engine import spot_account

    engine, broker, records = live()
    batch(engine, broker)

    def nonfinite_fee(value):
        return float("inf") if value == Decimal("0.0001") else float(value)

    monkeypatch.setattr(spot_account, "float", nonfinite_fee, raising=False)
    with pytest.raises(ValueError, match="ledger amount must be finite"):
        engine.observe_spot()
    assert not [r for r in records if r["kind"] == "fill"]
    assert not engine._spot.ledger.events
    assert not engine._account.ledger.entries


def test_post_ack_commit_error_requires_fresh_restore_before_any_broker_call(monkeypatch):
    engine, broker, records = live()
    batch(engine, broker)

    def fail(position):
        raise OSError("synthetic projection commit loss")

    monkeypatch.setattr(engine._account, "set_position_projection", fail)
    with pytest.raises(OSError, match="projection commit loss"):
        engine.observe_spot()
    assert [r for r in records if r["kind"] == "fill"]
    assert engine._spot.ledger.entry_quantity("entry") == 0
    assert engine._spot.persistence_failed
    calls = list(broker.calls)
    with pytest.raises(RuntimeError, match="storage"):
        engine.observe_spot()
    assert broker.calls == calls


def test_callback_cannot_change_the_owned_fill_acknowledged_and_committed():
    from copy import deepcopy

    from koval.engine.spot_archive import verify_spot_archive
    from tests.engine.test_spot_production_restore import ArchiveHost

    engine, broker, records = live()
    fills = batch(engine, broker)
    broker.last_report = replace(broker.last_report, fills=deepcopy(tuple(fills)))
    original = [deepcopy(value) for value in fills]

    def mutate_caller_copy(payload):
        fills[int(payload["event_id"].split("-")[-1])].metadata["caller_changed"] = True

    engine._on_fill = engine._record_callback("fill", mutate_caller_copy)
    state = engine.observe_spot()
    assert list(engine._spot.ledger.events.values()) == original
    assert all(
        "caller_changed" not in r["payload"]["metadata"] for r in records if r["kind"] == "fill"
    )
    verify_spot_archive(state, broker.context, ArchiveHost(state))


def test_observation_hash_never_materializes_the_excluded_report_fills(monkeypatch):
    from koval.engine import spot_execution
    from koval.engine.spot_contract import SpotReconciliation

    engine, broker, _ = live()
    batch(engine, broker)
    engine.observe_spot()
    original_asdict = spot_execution.asdict

    def no_discarded_fills(value):
        if type(value) is SpotReconciliation:
            assert not value.fills, "materialized the report fill vector only to discard it"
        return original_asdict(value)

    monkeypatch.setattr(spot_execution, "asdict", no_discarded_fills)
    # Golden from the original full-report hash, before this optimization.
    assert engine._spot.observation_hash() == (
        "bfea8b6e27f6395b6fa63b40baca82db596f607ddf907dee5d3c54934bb883eb"
    )


def test_complete_export_and_save_do_not_copy_the_already_detached_whole_tree(monkeypatch):
    from koval.engine import spot_execution
    from koval.engine.run_identity import content_sha256

    engine, broker, _ = live()
    batch(engine, broker)
    engine.observe_spot()
    expected = engine._spot.export_state()
    assert content_sha256(expected) == (
        "fc34884eef30d0f510eda1ef2c2f9b20c6c16b839165136a37b389febd070424"
    )
    original_copy = spot_execution.deepcopy

    def no_whole_export_copy(value):
        if isinstance(value, dict):
            assert not {"events", "intents", "version"}.issubset(value), "recopied full export"
        return original_copy(value)

    monkeypatch.setattr(spot_execution, "deepcopy", no_whole_export_copy)
    assert engine._spot.export_state() == expected
    engine._spot._save()
    assert engine._spot.export_state() == expected


def test_every_returned_export_branch_is_isolated_from_live_state():
    engine, broker, _ = live()
    batch(engine, broker)
    engine.observe_spot()
    expected = engine._spot.export_state()
    returned = engine._spot.export_state()

    corrupt_containers(returned)
    assert engine._spot.export_state() == expected


@pytest.mark.parametrize("extended", [False, True])
def test_report_hash_preserves_optional_fields_and_subclass_construction(extended):
    from dataclasses import asdict, dataclass, fields

    from koval.engine.run_identity import content_sha256
    from koval.engine.spot_contract import SpotProtection, SpotReconciliation

    engine, broker, _ = live()
    batch(engine, broker)
    engine.observe_spot()
    spot = engine._spot
    report = replace(
        spot.last_report,
        unknown_request_ids=("unresolved",),
        terminal_list_ids=("terminal-list",),
        base_free="1.999968",
        protection=SpotProtection(
            "session", "BTCUSDT", "list", "stop", "target", "1.999968", "90", "120"
        ),
    )
    if extended:

        @dataclass(frozen=True)
        class ExtendedReport(SpotReconciliation):
            extra: str = "retained host metadata"

            def __post_init__(self):
                if not self.fills:
                    raise ValueError("this subtype requires its fill vector")

        report = ExtendedReport(
            **{field.name: getattr(report, field.name) for field in fields(report)}
        )
    spot.last_report = report
    # The original projection is the compatibility oracle, including every
    # optional/extended field. These typed hash inputs are not venue acceptance.
    metadata = asdict(report)
    metadata.pop("revision")
    metadata.pop("fills")
    expected = content_sha256(
        {
            "context": spot.context,
            "report": metadata,
            "intents": [asdict(value) for value in spot.intents.values()],
            "events": [asdict(value) for value in spot.ledger.events.values()],
            "protection_intents": [asdict(value) for value in spot.protection_intents],
            "close_id": spot._close_id,
            "cancel_attempted": sorted(spot.cancel_attempted),
        }
    )
    assert spot.observation_hash() == expected


def test_populated_protection_control_and_terminal_projection_is_detached():
    from tests.engine.test_spot_production_controls import Host, protected

    engine, _, _ = protected(Host())
    engine.finish_spot(disposition="custody_transferred", evidence_hash="evidence")
    spot = engine._spot
    # Populate this storage branch solely for projection ownership coverage.
    # This is not a disposal ceremony or an accepted execution archive.
    spot.controls.disposals["projection-only"] = {"metadata": {"nested": ["retained"]}}
    expected = spot.export_state()
    returned = spot.export_state()
    for name in ("protection", "protection_acks", "order_acks", "disposal_attempts", "terminal"):
        assert returned[name]
        corrupt_containers(returned[name])
    assert spot.export_state() == expected


def test_testnet_v1_export_keeps_complete_shape_and_mutation_isolation():
    from dataclasses import asdict

    from koval.engine.live_engine import LiveEngine, LiveEngineConfig
    from tests.engine.spot_fixtures import ScriptedSpotBroker, entry, execution, report
    from tests.engine.test_spot_testnet import spot_graph

    broker = ScriptedSpotBroker()
    engine = LiveEngine(
        spot_graph(),
        LiveEngineConfig("BTCUSDT", "1m", 1000, exchange="binance", market="spot"),
        broker=broker,
        session_id="session",
        on_record=lambda value: None,
    )
    engine.reconcile_spot()
    engine._spot.submit(entry())
    value = execution()
    broker.events = [value]
    broker.last_report = report("800", "2", fills=(value,))
    engine.observe_spot()
    expected = engine._spot.export_state()
    assert expected["version"] == 1
    assert expected["events"] == [asdict(value)]
    assert "context" not in expected and "last_report" not in expected
    returned = engine._spot.export_state()
    assert list(returned) == list(expected)
    corrupt_containers(returned)
    assert engine._spot.export_state() == expected


def test_retained_state_sink_record_cannot_mutate_private_archive_or_live_export():
    engine, broker, records = live()
    batch(engine, broker)
    engine.observe_spot()
    expected = engine.spot_state
    held = next(record for record in reversed(records) if record["kind"] == "spot_state")
    corrupt_containers(held["payload"])
    assert engine.spot_state == expected


def test_fresh_fill_payload_is_not_copied_again_at_internal_handoffs(monkeypatch):
    from koval.engine import live_engine, spot_execution

    engine, broker, _ = live()
    fills = batch(engine, broker)
    copies = []
    for module in (spot_execution, live_engine):
        original = module.deepcopy

        def counted(value, original=original):
            if isinstance(value, dict) and {"event_id", "client_order_id"}.issubset(value):
                copies.append(value["event_id"])
            return original(value)

        monkeypatch.setattr(module, "deepcopy", counted)
    state = engine.observe_spot()
    assert copies == [], "recopied the fresh asdict payload before the journal's independent copy"
    assert len(state["execution"]["events"]) == len(fills)
    assert len(state["execution"]["last_report"]["fills"]) == len(fills)


def test_constructor_fill_callback_mutation_isolated_from_ledger_source_and_archive():
    from copy import deepcopy

    from koval.engine.live_engine import LiveEngine
    from koval.engine.spot_archive import verify_spot_archive
    from tests.engine.test_spot_production import ProductionBroker, config, spot_graph
    from tests.engine.test_spot_production_restore import ArchiveHost

    records, callbacks = [], []

    def mutate(payload):
        callbacks.append(payload["event_id"])
        corrupt_containers(payload)
        payload["quantity"] = "999"
        payload["fees"][0]["quantity"] = "999"

    broker = ProductionBroker()
    engine = LiveEngine(
        spot_graph(),
        config(),
        broker=broker,
        session_id="session",
        on_record=records.append,
        on_fill=mutate,
    )
    broker.context = engine.spot_state["execution"]["context"]
    broker.last_report = replace(broker.last_report, context=broker.context)
    engine.reconcile_spot()
    fills = batch(engine, broker)
    original = deepcopy(fills)
    state = engine.observe_spot()
    assert callbacks == [value.event_id for value in fills]
    assert fills == original == list(engine._spot.ledger.events.values())
    assert Decimal(engine.spot_account["base_quantity"]) == Decimal("1.999968")
    assert Decimal(engine.spot_account["valued_fees"]) == Decimal("0.0032")
    verify_spot_archive(state, broker.context, ArchiveHost(state))


def test_legacy_callback_helper_still_copies_its_borrowed_input():
    from copy import deepcopy
    from dataclasses import asdict

    engine, broker, _ = live()
    value = asdict(event(broker, "helper-only"))
    expected = deepcopy(value)
    # This exercises only the helper's original borrowed-input behavior.
    callback = engine._record_callback("fill", corrupt_containers)
    callback(value)
    assert value == expected


def test_opaque_asdict_hook_cannot_leak_a_borrowed_native_container():
    class Borrowing:
        def __init__(self):
            self.calls = 0
            self.cached = {"values": ["original"]}

        def __deepcopy__(self, memo):
            self.calls += 1
            return self if self.calls == 1 else self.cached

    engine, broker, _ = live()
    fills = batch(engine, broker)
    leaf = Borrowing()
    fills[0].metadata["opaque"] = leaf
    state = engine.observe_spot()
    state["execution"]["events"][0]["metadata"]["opaque"]["values"].append("caller")
    assert leaf.cached == {"values": ["original"]}
    current = engine.spot_state
    assert current["execution"]["events"][0]["metadata"]["opaque"] == leaf.cached


def test_native_projection_selection_never_probes_unknown_hooks():
    from koval.engine.spot_execution import _projection_is_native

    class Opaque:
        def __getattribute__(self, name):
            raise AssertionError("unknown instance was inspected")

    class Number(int):
        def __deepcopy__(self, memo):
            raise AssertionError("unknown copy hook was invoked")

    class Mapping(dict):
        def items(self):
            raise AssertionError("unknown mapping was traversed")

    for value in (Opaque(), Number(1), Mapping(a=1)):
        assert not _projection_is_native({"value": value})
    assert _projection_is_native({"value": [1, None, True, ("text", 1.5)]})
    cyclic = []
    cyclic.append(cyclic)
    assert not _projection_is_native(cyclic)
    deep = None
    for _ in range(100):
        deep = [deep]
    assert not _projection_is_native(deep)


@pytest.mark.parametrize("retain_self_until", [1, 2])
def test_opaque_fill_handoff_preserves_legacy_callback_isolation(retain_self_until):
    from koval.engine.live_engine import LiveEngine
    from koval.engine.spot_archive import verify_spot_archive
    from tests.engine.test_spot_production import ProductionBroker, config, spot_graph
    from tests.engine.test_spot_production_restore import ArchiveHost

    class Borrowing:
        def __init__(self):
            self.calls = 0
            self.cached = {"values": ["original"]}

        def __deepcopy__(self, memo):
            self.calls += 1
            return self if self.calls <= retain_self_until else self.cached

    def mutate(payload):
        payload["metadata"]["opaque"]["values"].append("caller")

    records = []
    broker = ProductionBroker()
    engine = LiveEngine(
        spot_graph(),
        config(),
        broker=broker,
        session_id="session",
        on_record=records.append,
        on_fill=mutate,
    )
    broker.context = engine.spot_state["execution"]["context"]
    broker.last_report = replace(broker.last_report, context=broker.context)
    engine.reconcile_spot()
    fills = batch(engine, broker, count=1)
    leaf = Borrowing()
    fills[0].metadata["opaque"] = leaf
    state = engine.observe_spot()
    assert leaf.cached == {"values": ["original"]}
    assert state["execution"]["events"][0]["metadata"]["opaque"] == leaf.cached
    verify_spot_archive(state, broker.context, ArchiveHost(state))


def test_unknown_report_fill_hooks_keep_original_projection_order(monkeypatch):
    from koval.engine import spot_execution
    from koval.engine.run_identity import content_sha256

    engine, broker, _ = live()
    calls = []
    later = {"observed": False}

    class Hook:
        def __deepcopy__(self, memo):
            calls.append("report-fill")
            later["observed"] = True
            return "stable-value"

    fill = event(broker, "report-hook")
    fill.metadata["opaque"] = Hook()
    execution = engine._spot
    execution.last_report = replace(execution.last_report, fills=(fill,))
    # The report hook precedes subsequent projected fields in legacy asdict.
    execution.context["later_projection"] = later

    def forbidden(value):
        raise AssertionError("unsafe original projection used the owned hash path")

    monkeypatch.setattr(spot_execution, "_owned_content_sha256", forbidden)
    result = execution.observation_hash()
    assert calls == ["report-fill"]
    report = spot_execution.asdict(replace(execution.last_report, fills=()))
    report.pop("revision")
    report.pop("fills")
    assert result == content_sha256(
        {
            "context": execution.context,
            "report": report,
            "intents": [],
            "events": [],
            "protection_intents": [],
            "close_id": None,
            "cancel_attempted": [],
        }
    )


def test_source_view_does_not_iterate_unknown_sets_before_fallback():
    engine, _, _ = live()

    class UnknownSet(set):
        def __iter__(self):
            raise AssertionError("unknown set iterated by native source selection")

    engine._spot.cancel_attempted = UnknownSet()
    assert not engine._spot._native_state_projection()


def test_projection_selection_rejects_dto_subclasses_and_metaclass_hooks():
    from koval.engine.spot_contract import SpotFill
    from koval.engine.spot_execution import _projection_is_native

    class Child(SpotFill):
        def __getattribute__(self, name):
            raise AssertionError("DTO subclass was inspected")

    class Meta(type):
        def __getattribute__(cls, name):
            raise AssertionError("custom metaclass was inspected")

    class Number(int, metaclass=Meta):
        pass

    assert not _projection_is_native(object.__new__(Child))
    assert not _projection_is_native(Number(7))


def test_constructor_owned_fill_callback_failure_keeps_live_money_uncommitted():
    from koval.engine.live_engine import LiveEngine
    from tests.engine.test_spot_production import ProductionBroker, config, spot_graph

    acknowledged, owned = [], []

    def fail(payload):
        assert acknowledged[-1]["kind"] == "fill"
        assert acknowledged[-1]["payload"]["event_id"] == payload["event_id"]
        assert not engine._spot.ledger.events
        raise RuntimeError("constructor callback failed after journal ACK")

    broker = ProductionBroker()
    engine = LiveEngine(
        spot_graph(),
        config(),
        broker=broker,
        session_id="session",
        on_record=acknowledged.append,
        on_fill=fail,
    )
    broker.context = engine.spot_state["execution"]["context"]
    broker.last_report = replace(broker.last_report, context=broker.context)
    engine.reconcile_spot()
    batch(engine, broker, count=1)
    original = engine._spot._emit_owned

    def track(kind, payload):
        if kind == "fill":
            owned.append(payload["event_id"])
        return original(kind, payload)

    engine._spot._emit_owned = track
    with pytest.raises(RuntimeError, match="constructor callback failed"):
        engine.observe_spot()
    assert owned == ["buy-0"]
    assert not engine._spot.ledger.events
    assert engine._spot.ledger.cash == Decimal("1000")
    assert engine._spot.ledger.quantity == 0
    assert engine._spot.persistence_failed
    before = list(broker.calls)
    with pytest.raises(RuntimeError, match="storage failed"):
        engine.observe_spot()
    assert broker.calls == before
