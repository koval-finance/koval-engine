"""Recovery refuses incomplete archives and retains terminal single-use facts."""

from copy import deepcopy

import pytest

from koval.engine.run_identity import content_sha256
from tests.engine.test_spot_production import ProductionBroker, live
from tests.engine.test_spot_production_controls import MUTATIONS, Host, protected, residual


class ArchiveHost(Host):
    def __init__(self, bundle):
        super().__init__()
        self.expected = content_sha256(bundle)

    def verify_spot_restore(self, bundle):
        if content_sha256(bundle) != self.expected:
            raise ValueError("authoritative archive head mismatch")
        return self.expected


def recovered(bundle):
    broker = ProductionBroker()
    engine, broker, _ = live(broker=broker, host=ArchiveHost(bundle))
    return engine, broker


def test_every_production_record_has_identity_session_software_context():
    engine, broker, records = protected()
    assert records
    assert all(r["spot_context"] == broker.context for r in records)
    snapshot = engine.spot_state
    assert snapshot["archive_segments"][-1]["records"] == records
    assert snapshot["archive_segments"][-1]["checkpoint"] == snapshot["archive_checkpoint"]


def test_terminal_restore_retains_oco_and_never_mutates_after_stop_eof_exception():
    from koval.engine.live_feed import StopSignal

    engine, broker, _ = protected(Host())
    engine.finish_spot(disposition="custody_transferred", evidence_hash="evidence")
    bundle = engine.spot_state
    for ending in ("stop", "eof", "exception"):
        restored, rb = recovered(bundle)
        restored.restore_spot(bundle)
        rb.last_report = broker.last_report

        class Feed:
            def bars(self, stop, ending=ending):
                if ending == "exception":
                    raise RuntimeError("synthetic feed failure")
                if ending == "stop":
                    stop.set()
                return iter(())

        if ending == "exception":
            with pytest.raises(RuntimeError, match="synthetic feed"):
                restored.run(Feed(), StopSignal())
        else:
            restored.run(Feed(), StopSignal())
        restored.supervise_spot()
        assert restored.spot_account["entries_halted"]
        assert restored.spot_account["base_quantity"] == "2"
        assert restored.spot_account["protection"] is not None
        assert not [c for c in rb.calls if c[0] in MUTATIONS]
        assert restored.spot_state["execution"]["terminal"] == bundle["execution"]["terminal"]


@pytest.mark.parametrize("damage", ["tail", "hash", "context", "execution", "missing", "terminal"])
def test_restore_refuses_incomplete_mixed_or_modified_bundle_before_calls(damage):
    engine, _, _ = protected(Host())
    engine.finish_spot(disposition="custody_transferred", evidence_hash="evidence")
    bundle = engine.spot_state
    restored, broker = recovered(bundle)
    changed = deepcopy(bundle)
    if damage == "tail":
        changed["archive_segments"][-1]["records"].pop()
    elif damage == "hash":
        changed["archive_checkpoint"]["record_sha256"] = "changed"
    elif damage == "context":
        changed["execution"]["identity"]["environment"] = "testnet"
    elif damage == "execution":
        changed["execution"]["intents"] = []
    elif damage == "terminal":
        changed["execution"]["terminal"] = None
    else:
        changed.pop("archive_segments")
    before = list(broker.calls)
    with pytest.raises(ValueError):
        restored.restore_spot(changed)
    assert broker.calls == before


def test_archive_self_consistency_cannot_replace_independent_host_head_check():
    engine, _, _ = protected()
    bundle = engine.spot_state
    restored, broker = recovered(bundle)
    changed = deepcopy(bundle)
    changed["execution"]["halt_reason"] = "forged assembly"
    with pytest.raises(ValueError, match="archive"):
        restored.restore_spot(changed)
    assert not [c for c in broker.calls if c[0] in MUTATIONS]


def test_disposal_replay_after_restore_sends_nothing_and_preserves_receipt():
    engine, _, _, state_hash = residual()
    receipt = engine.retry_spot_close(attempt_id="second", expected_state_hash=state_hash)
    bundle = engine.spot_state
    restored, broker = recovered(bundle)
    restored.restore_spot(bundle)
    assert restored.retry_spot_close(attempt_id="second", expected_state_hash=state_hash) == receipt
    assert not [c for c in broker.calls if c[0] in MUTATIONS]


def test_testnet_archive_cannot_default_to_production():
    from koval.engine.live_engine import LiveEngine, LiveEngineConfig
    from tests.engine.spot_fixtures import ScriptedSpotBroker
    from tests.engine.test_spot_testnet import spot_graph

    testnet = LiveEngine(
        spot_graph(),
        LiveEngineConfig("BTCUSDT", "1m", 1000, market="spot"),
        broker=ScriptedSpotBroker(),
        on_record=lambda r: None,
    )
    production, broker, _ = live(host=Host())
    with pytest.raises(ValueError):
        production.restore_spot(testnet.spot_state)
    assert not [c for c in broker.calls if c[0] in MUTATIONS]


def test_json_roundtrip_recovery_preserves_durable_receipts():
    import json

    engine, _, _ = protected(Host())
    engine.finish_spot(disposition="custody_transferred", evidence_hash="evidence")
    bundle = json.loads(json.dumps(engine.spot_state))
    restored, _ = recovered(bundle)
    restored.restore_spot(bundle)
    again = restored.spot_state
    second, _ = recovered(again)
    second.restore_spot(again)
    assert second.spot_account["entries_halted"]
    assert second.spot_state["execution"]["terminal"] == bundle["execution"]["terminal"]


def test_failed_restore_inhibits_engine_instead_of_resuming_empty_session():
    engine, _, _ = protected()
    bundle = engine.spot_state
    restored, _ = recovered(bundle)
    changed = deepcopy(bundle)
    changed["execution"]["identity"]["account_id"] = "foreign"
    with pytest.raises(ValueError):
        restored.restore_spot(changed)
    assert restored.spot_account["entries_halted"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("close_id", None),
        ("close_attempted", False),
        ("entry_id", None),
        ("order_acks", []),
    ],
)
def test_restore_verifies_derived_attempt_facts_against_unchanged_durable_journal(field, value):
    engine, _, _, _ = residual()
    bundle = engine.spot_state

    class HeadOnlyHost(Host):
        def verify_spot_restore(self, proposed):
            assert proposed["archive_segments"] == bundle["archive_segments"]
            assert proposed["archive_checkpoint"] == bundle["archive_checkpoint"]
            return content_sha256(proposed)

    restored, broker, _ = live(host=HeadOnlyHost())
    changed = deepcopy(bundle)
    changed["execution"][field] = value
    before = list(broker.calls)
    with pytest.raises(ValueError, match="archive"):
        restored.restore_spot(changed)
    assert broker.calls == before


class InputArchiveHost(ArchiveHost):
    def __init__(self, bundle):
        super().__init__(bundle)
        self.verified = 0
        self.before_return = lambda descriptor: None

    def verify_spot_archive_input(self, descriptor):
        assert descriptor["content_sha256"] == self.expected
        self.verified += 1
        self.before_return(descriptor)
        return self.expected


def archive_input(bundle, route="bundle"):
    from koval.engine.spot_archive import SpotArchiveInput
    from tests.engine.test_spot_archive_input import budget, readers

    if route == "chunks":
        return SpotArchiveInput.from_record_chunks(*readers(bundle), limits=budget(bundle))
    return SpotArchiveInput.from_bundle(bundle, limits=budget(bundle))


@pytest.mark.parametrize("route", ["bundle", "chunks"])
def test_complete_input_restores_original_money_history_and_second_segment(route):
    import json

    source, _, _ = protected(Host())
    source.finish_spot(disposition="custody_transferred", evidence_hash="evidence")
    bundle = json.loads(json.dumps(source.spot_state))
    bundle["archive_segments"][0]["unknown_segment"] = {"retained": [1, 2]}
    host = InputArchiveHost(bundle)
    engine, broker, records = live(host=host)
    before = list(broker.calls)
    account = engine._account
    engine.restore_spot(archive_input(bundle, route))
    assert host.verified == 1
    assert engine._spot.ledger.account is account is engine._account
    assert engine._spot.ledger.snapshot("100") == source._spot.ledger.snapshot("100")
    assert engine.spot_account["base_quantity"] == "2"
    assert engine.spot_account["quote_cash"] == "800"
    assert engine.spot_account["entries_halted"]
    assert engine._spot.restored and not engine._spot.ready
    assert broker.calls == before
    assert [r["kind"] for r in records[-3:]] == ["spot_restore", "spot_state", "event"]
    restored = engine.spot_state
    assert restored["archive_segments"][:-1] == bundle["archive_segments"]
    assert restored["execution"]["terminal"] == bundle["execution"]["terminal"]
    restored["archive_segments"][0]["records"].clear()
    restored["archive_segments"][0]["unknown_segment"]["retained"].clear()
    again = json.loads(json.dumps(engine.spot_state))
    assert again["archive_segments"][:-1] == bundle["archive_segments"]
    second_host = InputArchiveHost(again)
    second, second_broker, _ = live(host=second_host)
    second_before = list(second_broker.calls)
    second.restore_spot(archive_input(again, route))
    assert second.spot_state["archive_segments"][:-1] == again["archive_segments"]
    assert second._spot.ledger.snapshot("100") == source._spot.ledger.snapshot("100")
    assert second_broker.calls == second_before


def test_input_restore_visits_every_record_once_and_uses_existing_financial_restore(monkeypatch):
    from koval.engine.spot_archive import SpotArchiveInput
    from koval.engine.spot_execution import SpotExecution

    source, _, _ = protected()
    bundle = source.spot_state
    value = archive_input(bundle)
    host = InputArchiveHost(bundle)
    engine, broker, _ = live(host=host)
    records, targets, metadata_calls = [], [], []
    original_records, original_restore = SpotArchiveInput.iter_records, SpotExecution.restore
    original_metadata = SpotArchiveInput.metadata

    def visit(self, index):
        for record in original_records(self, index):
            records.append(record["record_id"])
            yield record

    def restore(self, state):
        targets.append(self)
        return original_restore(self, state)

    def metadata(self):
        metadata_calls.append(self)
        return original_metadata(self)

    def forbidden(self):
        pytest.fail("restore eagerly materialized the complete archive")

    monkeypatch.setattr(SpotArchiveInput, "iter_records", visit)
    monkeypatch.setattr(SpotArchiveInput, "materialize", forbidden)
    monkeypatch.setattr(SpotArchiveInput, "metadata", metadata)
    monkeypatch.setattr(SpotExecution, "restore", restore)
    before = list(broker.calls)
    engine.restore_spot(value)
    assert targets == [engine._spot]
    assert len(metadata_calls) == 1
    assert records == [r["record_id"] for s in bundle["archive_segments"] for r in s["records"]]
    assert broker.calls == before


def test_input_restore_owns_source_before_host_can_replace_caller_cells():
    import json

    source, _, _ = protected()
    bundle = json.loads(json.dumps(source.spot_state))
    value = archive_input(bundle)
    host = InputArchiveHost(bundle)
    engine, _, _ = live(host=host)

    def change(descriptor):
        object.__setattr__(value, "_segments", ())
        object.__setattr__(value, "_root", ())
        descriptor["context"].clear()
        descriptor["archive_checkpoint"].clear()

    host.before_return = change
    engine.restore_spot(value)
    assert engine._spot.ledger.snapshot("100") == source._spot.ledger.snapshot("100")
    assert engine.spot_state["archive_segments"][:-1] == bundle["archive_segments"]


@pytest.mark.parametrize(
    "change",
    [
        "revision",
        "ledger",
        "account",
        "spot",
        "journal",
        "host",
        "head",
        "poison",
        "restored",
        "fees",
        "entry_quantities",
        "account_entry",
        "account_ledger",
        "sink",
        "session",
        "accepted_bar",
        "processed_bar",
        "protection",
        "emit",
        "emit_owned",
        "dust",
        "reserved",
        "namespace",
        "report",
    ],
)
def test_input_restore_refuses_target_changes_during_host_verification(change):
    from dataclasses import replace
    from decimal import Decimal

    source, _, _ = protected()
    bundle = source.spot_state
    host = InputArchiveHost(bundle)
    engine, broker, records = live(host=host)
    alternate, _, _ = live()
    spot, ledger = engine._spot, engine._spot.ledger

    def mutate(descriptor):
        if change == "revision":
            ledger.mark("100", 60_000)
        elif change == "ledger":
            spot.ledger = alternate._spot.ledger
        elif change == "account":
            ledger.account = alternate._account
        elif change == "spot":
            engine._spot = alternate._spot
        elif change == "journal":
            engine._journal = alternate._journal
        elif change == "host":
            engine._spot_host = alternate._spot_host
        elif change == "head":
            engine._journal.write("host_callback", 0, {})
        elif change == "poison":
            spot.persistence_failed = True
        elif change == "restored":
            spot.restored = True
        elif change == "fees":
            ledger.fees["BNB"] = Decimal("1")
        elif change == "entry_quantities":
            ledger._entry_quantities["entry"] = Decimal("1")
        elif change == "account_entry":
            ledger.account.ledger.record(
                timestamp_ms=0, kind="commission", amount=0, reference_id="hidden"
            )
        elif change == "account_ledger":
            ledger.account._ledger = alternate._account.ledger
        elif change == "sink":
            engine._journal.sink = None
        elif change == "session":
            engine._journal.session_id = "foreign"
        elif change == "accepted_bar":
            engine._journal.accepted_bar = 123
        elif change == "processed_bar":
            engine._journal.processed_bar = 123
        elif change == "protection":
            spot.protection = source._spot.protection
        elif change == "emit":
            spot.emit = lambda *args: None
        elif change == "emit_owned":
            spot._emit_owned = lambda *args: None
        elif change == "dust":
            spot.dust_only = True
        elif change == "reserved":
            spot.quote_reserved = Decimal("1")
        elif change == "namespace":
            spot.id_namespace = "foreign"
        else:
            spot.last_report = replace(spot.last_report, revision="changed")

    host.before_return = mutate
    before = list(broker.calls)
    with pytest.raises(ValueError, match="changed"):
        engine.restore_spot(archive_input(bundle))
    assert host.verified == 1
    assert not ledger.events and not engine._spot.ledger.events
    assert spot.persistence_failed and engine._spot.persistence_failed
    assert not spot.ready and not engine._spot.ready
    assert not any(r["kind"] == "spot_restore" for r in records)
    assert broker.calls == before


@pytest.mark.parametrize("kind", ["spot_restore", "spot_state", "event"])
def test_input_restore_ack_loss_preserves_replayed_money_and_poison_without_retry(kind):
    source, _, _ = protected()
    bundle = source.spot_state
    host = InputArchiveHost(bundle)
    records, armed = [], False

    def sink(record):
        records.append(deepcopy(record))
        if armed and record["kind"] == kind:
            raise OSError("restore ACK lost")

    engine, broker, _ = live(host=host, sink=sink)
    before, head = list(broker.calls), engine.checkpoint
    armed = True
    value = archive_input(bundle)
    with pytest.raises(OSError, match="ACK lost"):
        engine.restore_spot(value)
    assert engine._spot.ledger.snapshot("100") == source._spot.ledger.snapshot("100")
    assert engine._spot.persistence_failed and not engine._spot.ready
    assert records[-1]["kind"] == kind
    assert (
        engine.checkpoint["sequence"]
        == head["sequence"] + {"spot_restore": 0, "spot_state": 1, "event": 2}[kind]
    )
    count = len(records)
    with pytest.raises(ValueError, match="fresh"):
        engine.restore_spot(value)
    assert len(records) == count and host.verified == 1
    assert broker.calls == before


def test_input_archive_allocation_failure_precedes_financial_replay_and_journal(monkeypatch):
    import koval.engine.live_engine as live_module

    source, _, _ = protected()
    bundle = source.spot_state
    host = InputArchiveHost(bundle)
    engine, broker, records = live(host=host)
    before, count = list(broker.calls), len(records)

    def fail(source):
        raise MemoryError("retained segments allocation")

    monkeypatch.setattr(live_module, "_RetainedArchiveSegments", fail, raising=False)
    with pytest.raises(MemoryError, match="retained segments"):
        engine.restore_spot(archive_input(bundle))
    assert not engine._spot.ledger.events and not engine._spot.intents
    assert engine._spot.persistence_failed and not engine._spot.ready
    assert len(records) == count and broker.calls == before


@pytest.mark.parametrize(
    "field",
    ["cash", "quantity", "cost", "realized", "valued_fees", "account_start", "dust", "reserved"],
)
def test_input_restore_requires_pristine_financial_state_before_host_verification(field):
    from decimal import Decimal

    source, _, _ = protected()
    bundle = source.spot_state
    host = InputArchiveHost(bundle)
    engine, broker, records = live(host=host)
    if field == "account_start":
        engine._account.ledger._starting_balance = 999
    elif field == "dust":
        engine._spot.dust_only = True
    elif field == "reserved":
        engine._spot.quote_reserved = Decimal("1")
    else:
        setattr(engine._spot.ledger, field, Decimal("1"))
    before, count = list(broker.calls), len(records)
    with pytest.raises(ValueError, match="fresh"):
        engine.restore_spot(archive_input(bundle))
    assert host.verified == 0
    assert not engine._spot.ledger.events
    assert engine._spot.persistence_failed and not engine._spot.ready
    assert len(records) == count and broker.calls == before


def test_input_restore_keeps_partial_batch_gross_net_and_both_fee_assets():
    from dataclasses import replace
    from decimal import Decimal

    from koval.engine.spot_contract import SpotFee
    from tests.engine.test_spot_production_controls import event, submit

    source, broker, _ = live()
    submit(source, broker)
    broker.events = [
        event(
            broker,
            event="partial",
            quantity="0.5",
            status="partial",
            fees=(SpotFee("USDT", "0.10"), SpotFee("BTC", "0.0005")),
        ),
        event(
            broker,
            event="completed",
            quantity="1.5",
            fees=(SpotFee("USDT", "0.20"), SpotFee("BTC", "0.0015")),
        ),
    ]
    broker.last_report = replace(
        broker.last_report,
        quote_balance="799.70",
        base_quantity="1.9980",
        base_free="1.9980",
        fees_complete=True,
        terminal_order_ids=("entry",),
    )
    bundle = source.observe_spot()
    legacy, _ = recovered(bundle)
    legacy.restore_spot(bundle)
    host = InputArchiveHost(bundle)
    restored, rb, _ = live(host=host)
    before = list(rb.calls)
    restored.restore_spot(archive_input(bundle))
    ledger = restored._spot.ledger
    assert (
        ledger.snapshot("100")
        == legacy._spot.ledger.snapshot("100")
        == source._spot.ledger.snapshot("100")
    )
    assert list(ledger.events) == ["partial", "completed"]
    assert ledger.events == source._spot.ledger.events
    assert ledger.entry_quantity("entry") == Decimal("2")
    assert ledger.quantity == Decimal("1.9980")
    assert ledger.cash == Decimal("799.70")
    assert ledger.fees == {"USDT": Decimal("0.30"), "BTC": Decimal("0.0020")}
    assert ledger.valued_fees == Decimal("0.50")
    assert rb.calls == before


def test_input_restore_event_callback_failure_keeps_acknowledged_head_and_poison():
    source, _, _ = protected()
    bundle = source.spot_state
    engine, broker, records = live(host=InputArchiveHost(bundle))

    def fail(event):
        raise RuntimeError("event delivery failed")

    engine._on_event = engine._record_callback("event", fail)
    head, before = engine.checkpoint, list(broker.calls)
    with pytest.raises(RuntimeError, match="event delivery"):
        engine.restore_spot(archive_input(bundle))
    assert engine.checkpoint["sequence"] == head["sequence"] + 3
    assert engine.checkpoint["record_sha256"] == records[-1]["sha256"]
    assert records[-1]["kind"] == "event"
    assert engine._spot.ledger.snapshot("100") == source._spot.ledger.snapshot("100")
    assert engine._spot.persistence_failed and not engine._spot.ready
    assert broker.calls == before


@pytest.mark.parametrize("control", [False, True])
def test_input_restore_host_can_read_but_cannot_reenter_controls(control):
    source, _, _ = protected()
    bundle = source.spot_state
    host = InputArchiveHost(bundle)
    engine, broker, records = live(host=host)
    reads = []

    def callback(descriptor):
        reads.append(engine.spot_state)
        if control:
            engine.observe_spot()

    host.before_return = callback
    before, count = list(broker.calls), len(records)
    if control:
        with pytest.raises(RuntimeError, match="reentrant"):
            engine.restore_spot(archive_input(bundle))
        assert not engine._spot.ledger.events
        assert engine._spot.persistence_failed and len(records) == count
    else:
        engine.restore_spot(archive_input(bundle))
        assert engine._spot.ledger.snapshot("100") == source._spot.ledger.snapshot("100")
    assert len(reads) == 1 and broker.calls == before


@pytest.mark.parametrize("where", ["report", "archive"])
def test_input_restore_refuses_opaque_target_projection_before_it_can_change_surviving_report(
    where,
):
    from dataclasses import replace

    source, _, _ = protected()
    bundle = source.spot_state
    host = InputArchiveHost(bundle)
    engine, broker, records = live(host=host)
    original = engine._spot.last_report
    calls = []
    if where == "archive":
        engine._spot_records = engine.spot_state["archive_segments"][-1]["records"]
        engine._spot_records_encoded = False

    class ChangeReport:
        def __deepcopy__(self, memo):
            calls.append("opaque projection")
            engine._spot.last_report = replace(original, revision="changed")
            return original.revision if where == "report" else None

    def mutate(descriptor):
        if where == "report":
            engine._spot.last_report = replace(original, revision=ChangeReport())
        else:
            assert engine._spot_records[0]["payload"]["protection"] is None
            engine._spot_records[0]["payload"]["protection"] = ChangeReport()

    host.before_return = mutate
    before, count = list(broker.calls), len(records)
    with pytest.raises(ValueError, match="changed"):
        engine.restore_spot(archive_input(bundle))
    assert calls == []
    assert not engine._spot.ledger.events
    assert engine._spot.persistence_failed and not engine._spot.ready
    assert len(records) == count and broker.calls == before


def test_complete_archive_input_has_explicit_production_capability():
    from koval.engine.spot_contract import spot_execution_capabilities

    capabilities = spot_execution_capabilities()
    assert capabilities["production_archive_input_version"] == "koval_spot_archive_input_v1"
    capabilities["production_archive_input_version"] = "changed"
    assert (
        spot_execution_capabilities()["production_archive_input_version"]
        == "koval_spot_archive_input_v1"
    )


@pytest.mark.parametrize("placement", ["initial", "host"])
@pytest.mark.parametrize(
    "slot",
    [
        "journal_context",
        "journal_nested",
        "journal_session",
        "journal_sequence",
        "ledger_revision",
        "namespace",
        "cash",
        "reserved",
        "account_market",
        "account_snapshot",
        "production_flag",
        "halt_method",
    ],
)
def test_input_restore_rejects_opaque_fence_values_before_any_hook(slot, placement):
    from decimal import Decimal

    source, _, _ = protected()
    bundle = source.spot_state
    host = InputArchiveHost(bundle)
    engine, broker, records = live(host=host)
    spot, journal = engine._spot, engine._journal
    calls = []

    def compared(*args):
        calls.append("comparison")
        if len(calls) == 2:
            journal.sink = None
            spot.ledger.fees["BNB"] = Decimal("1")
        return True

    class EqualDict(dict):
        __eq__ = compared

    class EqualStr(str):
        __eq__ = compared
        __hash__ = str.__hash__

    class EqualInt(int):
        __eq__ = compared
        __hash__ = int.__hash__

    class EqualDecimal(Decimal):
        __eq__ = compared

        def __ne__(self, other):
            compared()
            return False

        def __bool__(self):
            compared()
            return False

    original_snapshot = engine._account.snapshot()

    def snapshot():
        calls.append("snapshot")
        return original_snapshot

    def mutate(*args):
        if slot == "journal_context":
            journal.context = EqualDict(journal.context)
        elif slot == "journal_nested":
            journal.context["session_id"] = EqualStr(journal.context["session_id"])
        elif slot == "journal_session":
            journal.session_id = EqualStr(journal.session_id)
        elif slot == "journal_sequence":
            journal.sequence = EqualInt(journal.sequence)
        elif slot == "ledger_revision":
            spot.ledger._revision = EqualInt(spot.ledger._revision)
        elif slot == "namespace":
            spot.id_namespace = EqualStr(spot.id_namespace)
        elif slot == "cash":
            spot.ledger.cash = EqualDecimal(spot.ledger.cash)
        elif slot == "reserved":
            spot.quote_reserved = EqualDecimal(spot.quote_reserved)
        elif slot == "account_market":
            engine._account._market = EqualStr(engine._account._market)
        elif slot == "account_snapshot":
            engine._account.snapshot = snapshot
        elif slot == "production_flag":

            class Flag:
                def __bool__(self):
                    calls.append("truth")
                    return True

            spot.production = Flag()
        else:
            spot._halt = lambda: calls.append("rejected halt")

    if placement == "initial":
        mutate()
    else:
        host.before_return = mutate
    calls.clear()
    before, count = list(broker.calls), len(records)
    sink = journal.sink
    with pytest.raises(ValueError):
        engine.restore_spot(archive_input(bundle))
    assert calls == []
    assert not spot.ledger.events and not spot.ledger.fees
    assert journal.sink is sink
    assert spot.persistence_failed and not spot.ready
    assert len(records) == count and broker.calls == before


@pytest.mark.parametrize(
    "owner_name,attribute",
    [
        ("spot", "production"),
        ("ledger", "account"),
        ("account", "ledger"),
        ("journal", "sink"),
        ("account_ledger", "entries"),
        ("controls", "disposals"),
    ],
)
def test_input_restore_rejects_custom_owner_before_reading_its_fields(owner_name, attribute):
    source, _, _ = protected()
    bundle = source.spot_state
    engine, broker, records = live(host=InputArchiveHost(bundle))
    spot = engine._spot
    owners = dict(
        spot=spot,
        ledger=spot.ledger,
        account=engine._account,
        journal=engine._journal,
        account_ledger=engine._account.ledger,
        controls=spot.controls,
    )
    owner = owners[owner_name]
    original_type = type(owner)
    calls = []

    class Extension(original_type):
        def __getattribute__(self, key):
            if key == attribute:
                calls.append(key)
            return super().__getattribute__(key)

    owner.__class__ = Extension
    before, count = list(broker.calls), len(records)
    try:
        with pytest.raises(ValueError):
            engine.restore_spot(archive_input(bundle))
        assert calls == []
    finally:
        owner.__class__ = original_type
    assert spot.persistence_failed and not spot.ready
    assert not spot.ledger.events and len(records) == count and broker.calls == before


@pytest.mark.parametrize("placement", ["initial", "host_same", "host_replaced"])
def test_input_restore_poisons_rejected_owner_without_its_setter(placement):
    source, _, _ = protected()
    bundle = source.spot_state
    host = InputArchiveHost(bundle)
    engine, broker, records = live(host=host)
    replacement, _, _ = live()
    original = engine._spot
    target = replacement._spot if placement == "host_replaced" else original
    original_type = type(target)
    calls = []

    class Extension(original_type):
        def __setattr__(self, key, value):
            if key in {"persistence_failed", "halted", "uncertain", "ready", "flat_confirmed"}:
                calls.append(key)
                return  # A rejected extension must not swallow poisoning.
            super().__setattr__(key, value)

    def mutate(*args):
        target.__class__ = Extension
        if placement == "host_replaced":
            engine._spot = target

    if placement == "initial":
        mutate()
    else:
        host.before_return = mutate
    before, count = list(broker.calls), len(records)
    try:
        with pytest.raises(ValueError):
            engine.restore_spot(archive_input(bundle))
        assert calls == []
        assert original.persistence_failed and target.persistence_failed
        assert not original.ready and not target.ready
    finally:
        target.__class__ = original_type
    assert not original.ledger.events and not target.ledger.events
    assert len(records) == count and broker.calls == before
