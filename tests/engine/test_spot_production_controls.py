"""Residual disposal and terminal custody use exact host-authorized evidence."""

from copy import deepcopy
from dataclasses import replace

import pytest

from koval.engine.run_identity import content_sha256
from tests.engine.spot_fixtures import entry, execution
from tests.engine.test_spot_production import PRODUCTION, live

MUTATIONS = {"entry", "exit", "protect", "cancel_all", "cancel_entry"}


def event(broker, *args, **kwargs):
    return replace(execution(*args, **kwargs), metadata={"spot_context": broker.context})


def submit(engine, broker, quantity="2"):
    engine._spot.submit(
        replace(
            entry(), target=PRODUCTION, quantity=quantity, metadata={"spot_context": broker.context}
        )
    )


def acquired(host=None):
    engine, broker, records = live(host=host)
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
    return engine, broker, records


def protected(host=None):
    engine, broker, records = acquired(host)
    from tests.engine.spot_fixtures import protection

    broker.protection_response = lambda intent: replace(protection(intent), context=broker.context)
    engine.supervise_spot()
    return engine, broker, records


class Host:
    def __init__(self):
        self.calls = []
        self.change = {}

    def authorize_spot_control(self, request):
        from koval.engine.spot_control import SpotControlReceipt

        self.calls.append(deepcopy(request))
        return SpotControlReceipt(
            request_sha256=content_sha256(request),
            receipt_id="receipt-" + request["action"],
            grant_id="grant-" + request["action"],
            quantity="1",
            max_quantity="1",
            max_notional="100",
            reference_price="99",
            protection_disposition="retain",
            retained_order_ids=tuple(request["open_order_ids"]),
            **self.change,
        )

    def verify_spot_restore(self, bundle):
        return content_sha256(bundle)


def test_supervision_while_halted_retains_confirmed_oco_and_frozen_prices():
    engine, broker, _ = protected()
    engine.halt_spot_entries("pause")
    before = len(broker.calls)
    engine.supervise_spot()
    assert all(c[0] not in MUTATIONS for c in broker.calls[before:])
    assert engine.spot_account["protection"]["stop_price"] == "90"
    assert engine.spot_account["protection"]["target_price"] == "120"


def test_finish_retains_oco_and_blocks_supervision_close_and_cleanup():
    engine, broker, records = protected(Host())
    engine.halt_spot_entries("custody")
    result = engine.finish_spot(
        disposition="custody_transferred", evidence_hash="synthetic-evidence"
    )
    assert result["execution"]["terminal"]["disposition"] == "custody_transferred"
    assert not engine.spot_account["flat_confirmed"]
    assert engine.spot_account["base_quantity"] == "2"
    before = len(broker.calls)
    engine.supervise_spot()
    engine.close_spot()
    engine._finalize()
    assert all(c[0] not in MUTATIONS for c in broker.calls[before:])
    assert engine.spot_account["protection"] is not None
    assert any(r["kind"] == "spot_finish" for r in records)


def test_finish_persistence_failure_cannot_acknowledge_custody():
    engine, broker, _ = protected(Host())

    def sink(record):
        if record["kind"] == "spot_finish":
            raise OSError("disk")

    engine._journal.sink = sink
    with pytest.raises(OSError):
        engine.finish_spot(disposition="custody_transferred", evidence_hash="evidence")
    assert engine.spot_state["execution"]["terminal"] is None
    assert engine.spot_account["uncertain"]


def test_flat_finish_requires_exact_zero_and_no_orders():
    engine, broker, _ = acquired(Host())
    with pytest.raises(RuntimeError, match="flat"):
        engine.finish_spot(disposition="closed_flat", evidence_hash="evidence")
    assert not [c for c in broker.calls if c[0] in {"exit", "cancel_all"}]


def test_finish_requires_host_verified_receipt_and_matching_request():
    engine, broker, _ = acquired()
    with pytest.raises(RuntimeError, match="host"):
        engine.finish_spot(disposition="custody_transferred", evidence_hash="evidence")
    assert engine.spot_state["execution"]["terminal"] is None


def residual(host=None):
    engine, broker, records = acquired(host or Host())
    original = broker.submit_exit

    def sell(intent):
        ack = original(intent)
        broker.events = [
            event(
                broker,
                "partial-close",
                quantity="1",
                price="99",
                role="flatten",
                status="canceled",
                client_id=intent.client_order_id,
            )
        ]
        broker.last_report = replace(
            broker.last_report,
            quote_balance="899",
            base_quantity="1",
            base_free="1",
            terminal_order_ids=("entry", intent.client_order_id),
        )
        return ack

    broker.submit_exit = sell
    with pytest.raises(RuntimeError, match="closure unconfirmed"):
        engine.close_spot()
    broker.submit_exit = original
    observed = engine.observe_spot()
    return engine, broker, records, observed["execution"]["observation_hash"]


def test_residual_disposal_sends_once_preserves_original_close_id_and_replays():
    engine, broker, records, state_hash = residual()
    old = engine.spot_state["execution"]["close_id"]
    first = engine.retry_spot_close(attempt_id="human-attempt-2", expected_state_hash=state_hash)
    second = engine.retry_spot_close(attempt_id="human-attempt-2", expected_state_hash=state_hash)
    assert first == second
    assert engine.spot_state["execution"]["close_id"] == old
    assert len([c for c in broker.calls if c[0] == "exit"]) == 2
    assert records[-1]["kind"] == "spot_state"
    with pytest.raises(ValueError, match="payload"):
        engine.retry_spot_close(attempt_id="human-attempt-2", expected_state_hash="changed")


@pytest.mark.parametrize(
    "change",
    [
        {"unknown_request_ids": ("unknown",)},
        {"terminal_order_ids": ("entry",)},
        {"open_order_ids": ("entry",), "pending_entry_ids": ("entry",)},
        {"fees_complete": False},
        {"base_free": "0"},
    ],
)
def test_residual_refuses_unknown_working_or_incomplete_predecessors(change):
    engine, broker, _, state_hash = residual()
    broker.last_report = replace(broker.last_report, **change)
    before = len([c for c in broker.calls if c[0] == "exit"])
    with pytest.raises((ValueError, RuntimeError)):
        engine.retry_spot_close(attempt_id="next", expected_state_hash=state_hash)
    assert len([c for c in broker.calls if c[0] == "exit"]) == before


def test_residual_refuses_stale_hash():
    engine, broker, _, _ = residual()
    with pytest.raises(ValueError, match="stale"):
        engine.retry_spot_close(attempt_id="next", expected_state_hash="stale")
    assert len([c for c in broker.calls if c[0] == "exit"]) == 1


def test_reentrant_finish_in_intent_callback_cannot_allow_send_after_finish():
    engine, broker, _ = live(host=Host())

    def callback(payload):
        engine.finish_spot(disposition="closed_flat", evidence_hash="evidence")

    engine._on_order_intent = engine._record_callback("order_intent", callback)
    # Exercise the public serialized bar path rather than the coordinator directly.
    engine._strategy.should_long = lambda: True
    from koval.strategy.base.trade_setup import TradeSetup

    engine._strategy.go_long = lambda: TradeSetup(
        direction="long",
        entry_price=100,
        stop_loss=90,
        take_profit=120,
        size=1,
        entry_type="market",
    )
    with pytest.raises(RuntimeError, match="reentrant"):
        engine._process_bar([0, 100, 101, 99, 100, 10])
    assert not [c for c in broker.calls if c[0] in MUTATIONS]


def test_disposal_unknown_send_returns_saved_receipt_on_replay_without_send():
    engine, broker, _, state_hash = residual()
    broker.exit_error = TimeoutError("unknown additional disposal")
    with pytest.raises(TimeoutError):
        engine.retry_spot_close(attempt_id="ambiguous", expected_state_hash=state_hash)
    result = engine.retry_spot_close(attempt_id="ambiguous", expected_state_hash=state_hash)
    assert result["status"] == "unknown"
    assert result["ack"] is None
    assert len([c for c in broker.calls if c[0] == "exit"]) == 2


@pytest.mark.parametrize(
    "changed",
    [
        {"quantity": "2"},
        {"max_notional": "98"},
        {"request_sha256": "other"},
        {"grant_id": ""},
        {"max_quantity": "0"},
    ],
)
def test_disposal_refuses_invalid_authority_or_ceilings(changed):
    class BadHost(Host):
        def authorize_spot_control(self, request):
            valid = super().authorize_spot_control(request)
            return replace(valid, **changed)

    engine, broker, _, state_hash = residual(BadHost())
    with pytest.raises(ValueError):
        engine.retry_spot_close(attempt_id="bounded", expected_state_hash=state_hash)
    assert len([c for c in broker.calls if c[0] == "exit"]) == 1
    assert not engine.spot_state["execution"]["disposal_attempts"]


def test_terminal_observation_journals_late_fills_without_mutation_or_lost_custody():
    engine, broker, records = protected(Host())
    engine.finish_spot(disposition="custody_transferred", evidence_hash="evidence")
    terminal = deepcopy(engine.spot_state["execution"]["terminal"])
    p = engine._spot.protection
    broker.events = [
        event(
            broker,
            "late-sale",
            role="target",
            client_id=p.target_client_order_id,
            quantity="2",
            price="110",
        )
    ]
    list_id = engine._spot.protection_intents[-1].metadata["list_client_order_id"]
    broker.last_report = replace(
        broker.last_report,
        quote_balance="1020",
        base_quantity="0",
        base_free="0",
        protection=None,
        open_order_ids=(),
        terminal_order_ids=("entry", p.stop_client_order_id, p.target_client_order_id),
        terminal_list_ids=(list_id,),
    )
    before = len(broker.calls)
    engine.observe_spot()
    engine.supervise_spot()
    engine._finalize()
    assert engine.spot_account["base_quantity"] == "0"
    assert engine.spot_state["execution"]["terminal"] == terminal
    assert any(r["kind"] == "fill" and r["payload"]["event_id"] == "late-sale" for r in records)
    assert all(c[0] not in MUTATIONS for c in broker.calls[before:])


def test_closed_flat_finish_and_replay_do_not_dispatch():
    engine, broker, _ = live(host=Host())
    broker.last_report = replace(broker.last_report, fees_complete=True)
    result = engine.finish_spot(disposition="closed_flat", evidence_hash="flat-evidence")
    engine.finish_spot(disposition="closed_flat", evidence_hash="flat-evidence")
    engine.close_spot()
    assert result["execution"]["terminal"]["inventory"] == "0"
    assert not [c for c in broker.calls if c[0] in MUTATIONS]


def test_residual_grant_cannot_use_an_exit_from_a_previous_completed_cycle():
    from tests.engine.spot_fixtures import protection

    engine, broker, _ = live(host=Host())
    submit(engine, broker)
    broker.events = [event(broker)]
    broker.last_report = replace(
        broker.last_report,
        quote_balance="800",
        base_quantity="2",
        terminal_order_ids=("entry",),
        fees_complete=True,
    )
    broker.protection_response = lambda intent: replace(protection(intent), context=broker.context)
    engine.supervise_spot()
    p = engine._spot.protection
    list_id = engine._spot.protection_intents[-1].metadata["list_client_order_id"]
    broker.events = [
        event(
            broker,
            "first-cycle-sale",
            quantity="2",
            role="target",
            client_id=p.target_client_order_id,
            price="110",
        )
    ]
    terminal_ids = ("entry", p.stop_client_order_id, p.target_client_order_id)
    broker.last_report = replace(
        broker.last_report,
        quote_balance="1020",
        base_quantity="0",
        open_order_ids=(),
        protection=None,
        terminal_order_ids=terminal_ids,
        terminal_list_ids=(list_id,),
    )
    engine.supervise_spot()
    assert not engine.spot_account["entries_halted"]
    engine._spot.submit(
        replace(
            entry(),
            target=PRODUCTION,
            client_order_id="entry2",
            intent_id="next",
            metadata={"spot_context": broker.context},
        )
    )
    broker.events = [event(broker, "second-cycle-buy", client_id="entry2")]
    broker.last_report = replace(
        broker.last_report,
        quote_balance="820",
        base_quantity="2",
        base_free="2",
        terminal_order_ids=(*terminal_ids, "entry2"),
    )
    observed = engine.observe_spot()
    with pytest.raises(RuntimeError, match="partial-exit"):
        engine.retry_spot_close(
            attempt_id="wrong-cycle", expected_state_hash=observed["execution"]["observation_hash"]
        )
    assert not [c for c in broker.calls if c[0] == "exit"]


def test_scoped_record_sink_preserves_archive_and_restores_constructor_sink():
    from koval.engine.runtime_journal import verify_runtime_records

    engine, broker, original = live()
    prior_sink, count = engine._journal.sink, len(original)
    received = []

    def acknowledge(record):
        received.append(deepcopy(record))

    observed = engine.observe_spot(record_sink=acknowledge)
    assert received and len(original) == count
    assert engine._journal.sink is prior_sink
    archived = observed["archive_segments"][-1]["records"]
    assert archived[-len(received) :] == received
    assert verify_runtime_records(archived) == observed["archive_checkpoint"]["record_sha256"]
    assert all(call[0] in {"poll", "reconcile"} for call in broker.calls)
    assert observed["execution"] == engine.spot_state["execution"]
    engine.observe_spot()
    assert len(original) > count and engine._journal.sink is prior_sink


@pytest.mark.parametrize("sink", [None, False, 0, object()])
def test_scoped_record_sink_invalid_callback_refuses_before_broker_work(sink):
    engine, broker, records = live()
    before, calls, count = engine.spot_state, list(broker.calls), len(records)
    prior = engine._journal.sink
    with pytest.raises(ValueError, match="record sink"):
        engine.observe_spot(record_sink=sink)
    assert broker.calls == calls and len(records) == count
    assert engine.spot_state == before and engine._journal.sink is prior


def test_scoped_record_sink_cannot_enable_missing_archive():
    engine, broker, _ = live()
    engine._journal.sink = None
    before = list(broker.calls)
    with pytest.raises(ValueError, match="archive"):
        engine.observe_spot(record_sink=lambda record: None)
    assert broker.calls == before and engine._journal.sink is None


def test_scoped_record_sink_is_production_only_and_preserves_testnet_default():
    from koval.engine.live_engine import LiveEngine, LiveEngineConfig
    from tests.engine.test_spot_testnet import IdentityBroker, spot_graph

    broker, records = IdentityBroker(), []
    broker.last_report = replace(broker.last_report, identity=broker.spot_identity)
    engine = LiveEngine(
        spot_graph(),
        LiveEngineConfig("BTCUSDT", "1h", 1000, exchange="binance", market="spot"),
        broker=broker,
        on_record=records.append,
        session_id="session",
    )
    before = list(broker.calls)
    with pytest.raises(ValueError, match="production"):
        engine.observe_spot(record_sink=records.append)
    assert broker.calls == before
    engine.reconcile_spot()
    engine.observe_spot()
    assert records


def test_scoped_record_sink_old_reference_cannot_borrow_later_call():
    engine, _, _ = live()
    saved, first, second = [], [], []

    def acknowledge(record):
        saved.append(engine._journal.sink)
        first.append(deepcopy(record))

    engine.observe_spot(record_sink=acknowledge)
    assert saved and first
    before = engine.spot_state
    with pytest.raises(RuntimeError, match="closed"):
        saved[0](deepcopy(first[0]))
    assert engine.spot_state == before

    def later(record):
        with pytest.raises(RuntimeError, match="closed"):
            saved[0](deepcopy(record))
        second.append(deepcopy(record))

    old_count = len(first)
    engine.observe_spot(record_sink=later)
    assert second and len(first) == old_count
    assert not engine.spot_account["uncertain"]


def test_scoped_record_sink_foreign_thread_and_nested_delivery_refuse_before_callback():
    from threading import Thread

    engine, _, _ = live()
    delivered, failures = [], []

    def acknowledge(record):
        current = engine._journal.sink

        def foreign():
            try:
                current(deepcopy(record))
            except RuntimeError as exc:
                failures.append(str(exc))

        worker = Thread(target=foreign)
        worker.start()
        worker.join(1)
        assert not worker.is_alive()
        with pytest.raises(RuntimeError, match="reentrant|nested"):
            current(deepcopy(record))
        delivered.append(deepcopy(record))

    engine.observe_spot(record_sink=acknowledge)
    assert delivered and len(failures) == len(delivered)
    assert all("thread" in failure for failure in failures)
    assert not engine.spot_account["uncertain"]


def test_scoped_record_sink_failure_keeps_original_exception_and_checkpoint():
    engine, _, _ = live()
    prior, checkpoint = engine._journal.sink, deepcopy(engine._journal.checkpoint)
    error = OSError("record acknowledgement lost")

    def failing(record):
        raise error

    with pytest.raises(OSError) as caught:
        engine.observe_spot(record_sink=failing)
    assert caught.value is error and engine._journal.sink is prior
    assert engine._journal.checkpoint == checkpoint
    assert engine.spot_account["uncertain"]
    with pytest.raises(RuntimeError):
        engine.observe_spot()


def test_scoped_record_sink_baseexception_revokes_and_restores_without_new_latch_policy():
    engine, _, _ = live()
    prior, checkpoint, saved = engine._journal.sink, deepcopy(engine._journal.checkpoint), []

    class Cancelled(BaseException):
        pass

    error = Cancelled()

    def failing(record):
        saved.append(engine._journal.sink)
        raise error

    with pytest.raises(Cancelled) as caught:
        engine.observe_spot(record_sink=failing)
    assert caught.value is error and engine._journal.sink is prior
    assert engine._journal.checkpoint == checkpoint
    with pytest.raises(RuntimeError, match="closed"):
        saved[0]({})
    assert engine._spot.persistence_failed is False


def test_scoped_record_sink_control_reentry_preserves_current_binding_and_read_access():
    engine, _, _ = live()
    records = []

    def acknowledge(record):
        current = engine._journal.sink
        assert engine.spot_account["base_quantity"] == "0"
        with pytest.raises(RuntimeError, match="reentrant"):
            engine.observe_spot(record_sink=lambda value: None)
        assert engine._journal.sink is current
        records.append(deepcopy(record))

    engine.observe_spot(record_sink=acknowledge)
    assert records


@pytest.mark.parametrize(
    "kind", ["async", "async_object", "generator", "generator_object", "async_generator"]
)
def test_scoped_record_sink_rejects_known_async_before_broker_work(kind):
    engine, broker, _ = live()
    entered = []

    async def asynchronous(record):
        entered.append(record)

    class AsyncSink:
        async def __call__(self, record):
            entered.append(record)

    def generator(record):
        entered.append(record)
        yield None

    class GeneratorSink:
        def __call__(self, record):
            entered.append(record)
            yield None

    async def async_generator(record):
        entered.append(record)
        yield None

    sink = {
        "async": asynchronous,
        "async_object": AsyncSink(),
        "generator": generator,
        "generator_object": GeneratorSink(),
        "async_generator": async_generator,
    }[kind]
    before = list(broker.calls)
    with pytest.raises(ValueError, match="synchronous"):
        engine.observe_spot(record_sink=sink)
    assert broker.calls == before and not entered


@pytest.mark.parametrize("returned", [True, {}, "acknowledged"])
def test_scoped_record_sink_requires_none_before_archive_or_journal_ack(returned):
    engine, _, _ = live()
    before = deepcopy(engine._journal.checkpoint)
    with pytest.raises(RuntimeError, match="synchronous|acknowledge"):
        engine.observe_spot(record_sink=lambda record: returned)
    assert engine._journal.checkpoint == before and engine.spot_account["uncertain"]


def test_scoped_record_sink_closes_returned_coroutine_without_running_it():
    from inspect import CORO_CLOSED, getcoroutinestate

    engine, _, _ = live()
    entered, pending = [], []

    async def delayed():
        entered.append(True)

    def mistaken(record):
        pending.append(delayed())
        return pending[-1]

    before = deepcopy(engine._journal.checkpoint)
    with pytest.raises(RuntimeError, match="synchronous|acknowledge"):
        engine.observe_spot(record_sink=mistaken)
    assert pending and not entered and getcoroutinestate(pending[0]) == CORO_CLOSED
    assert engine._journal.checkpoint == before


def test_scoped_record_sink_rejects_other_engine_record_before_first_delivery():
    engine, broker, _ = live()
    _, _, foreign = live()
    received = []
    original = broker.poll_fills

    def poll(*args, **kwargs):
        current = engine._journal.sink
        with pytest.raises(RuntimeError, match="engine"):
            current(deepcopy(foreign[-1]))
        assert not received
        return original(*args, **kwargs)

    broker.poll_fills = poll
    engine.observe_spot(record_sink=lambda record: received.append(deepcopy(record)))
    assert received and not engine.spot_account["uncertain"]


@pytest.mark.parametrize("primary_failure", [False, True])
def test_scoped_record_sink_restore_failure_revokes_and_preserves_primary(
    monkeypatch, primary_failure
):
    from koval.engine.runtime_journal import RuntimeJournal

    engine, _, _ = live()
    journal, previous, saved = engine._journal, engine._journal.sink, []
    primary, secondary = OSError("original sink failed"), RuntimeError("restore failed")
    setter = RuntimeJournal.__setattr__

    def fail_restore(owner, name, value):
        if owner is journal and name == "sink" and value is previous:
            raise secondary
        return setter(owner, name, value)

    monkeypatch.setattr(RuntimeJournal, "__setattr__", fail_restore)

    def acknowledge(record):
        saved.append(journal.sink)
        if primary_failure:
            raise primary

    with pytest.raises(OSError if primary_failure else RuntimeError) as caught:
        engine.observe_spot(record_sink=acknowledge)
    assert caught.value is (primary if primary_failure else secondary)
    if primary_failure:
        assert primary.__notes__ == ["record_sink_restore:RuntimeError"]
    assert saved and engine.spot_account["uncertain"]
    with pytest.raises(RuntimeError, match="closed"):
        saved[0]({})


@pytest.mark.parametrize("broken_annotation", ["override", "descriptor"])
def test_scoped_record_sink_annotation_failure_never_masks_primary(monkeypatch, broken_annotation):
    from koval.engine.runtime_journal import RuntimeJournal

    engine, _, _ = live()
    journal, previous, saved = engine._journal, engine._journal.sink, []
    before = deepcopy(journal.checkpoint)
    annotations = []

    class FailedOverride(OSError):
        def add_note(self, note):
            annotations.append(note)
            raise RuntimeError("annotation override failed")

    class FailedDescriptor(OSError):
        @property
        def __notes__(self):
            raise RuntimeError("annotation descriptor failed")

    primary = (FailedOverride if broken_annotation == "override" else FailedDescriptor)("original")
    setter = RuntimeJournal.__setattr__

    def fail_restore(owner, name, value):
        if owner is journal and name == "sink" and value is previous:
            raise RuntimeError("restore failed")
        return setter(owner, name, value)

    monkeypatch.setattr(RuntimeJournal, "__setattr__", fail_restore)

    def acknowledge(record):
        saved.append(journal.sink)
        raise primary

    caught = None
    try:
        engine.observe_spot(record_sink=acknowledge)
    except BaseException as exc:
        caught = exc
    assert caught is primary
    assert annotations == []
    assert journal.checkpoint == before and engine.spot_account["uncertain"]
    with pytest.raises(RuntimeError, match="closed"):
        saved[0]({})


@pytest.mark.parametrize("opaque_callback", [False, True])
def test_scoped_record_sink_matches_default_complete_fill_archive(monkeypatch, opaque_callback):
    import json
    from uuid import UUID

    from koval.engine import live_engine, runtime_journal
    from tests.engine.test_spot_fill_batch import batch

    monkeypatch.setattr(live_engine.uuid, "uuid4", lambda: UUID(int=1))
    monkeypatch.setattr(runtime_journal.time, "time_ns", lambda: 1704067981000000000)

    def run(scoped):
        received, copied = [], []

        class Wrapped(str):
            def __deepcopy__(self, memo):
                copied.append(str(self))
                return str(self)

            def __reduce_ex__(self, protocol):
                raise AssertionError("opaque value used native pickle")

        def acknowledge(record):
            if opaque_callback and record["kind"] == "fill":
                record["kind"] = Wrapped(record["kind"])
            received.append(deepcopy(record))

        engine, broker, _ = live(sink=acknowledge)
        batch(engine, broker, count=2)
        state = engine.observe_spot(record_sink=acknowledge) if scoped else engine.observe_spot()
        expected, account = deepcopy(state), engine.spot_account
        original_receipts = deepcopy(received)
        if opaque_callback:
            assert copied == ["fill"] * (2 * sum(r["kind"] == "fill" for r in received))
        received[-1]["payload"]["caller_mutation"] = True
        state["archive_segments"][-1]["records"][-1]["payload"]["public_mutation"] = True
        assert engine.spot_state == expected and engine.spot_account == account
        # Full bytes include all original journal headers, hashes and callbacks.
        return (
            json.dumps(
                {
                    "state": expected,
                    "account": account,
                    "records": original_receipts,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            copied,
            [call[0] for call in broker.calls],
        )

    assert run(False) == run(True)


def test_scoped_record_sink_preserves_constructor_success_return_semantics():
    delivered = []

    def constructor(record):
        delivered.append(deepcopy(record))
        return True

    engine, _, _ = live(sink=constructor)
    before = len(delivered)
    engine.observe_spot()
    assert len(delivered) > before and not engine.spot_account["uncertain"]


def test_scoped_record_sink_archive_failure_after_ack_does_not_apply_fill(monkeypatch):
    from decimal import Decimal

    from koval.engine import live_engine
    from tests.engine.test_spot_fill_batch import batch

    engine, broker, _ = live()
    batch(engine, broker, count=1)
    checkpoint, received = deepcopy(engine._journal.checkpoint), []
    original = live_engine._NativeDataSnapshot

    def failed(value):
        if type(value) is dict and value.get("kind") == "fill":
            raise MemoryError("archive copy failed after ACK")
        return original(value)

    monkeypatch.setattr(live_engine, "_NativeDataSnapshot", failed)
    with pytest.raises(MemoryError, match="archive copy failed after ACK"):
        engine.observe_spot(record_sink=lambda record: received.append(deepcopy(record)))
    assert received[-1]["kind"] == "fill"
    assert received[-1]["sequence"] == checkpoint["sequence"] + 1
    assert engine._journal.checkpoint == checkpoint
    assert not engine._spot.ledger.events
    assert engine._spot.ledger.cash == Decimal("1000") and engine._spot.ledger.quantity == 0
    assert engine._spot.persistence_failed


@pytest.mark.parametrize("second_scoped", [False, True])
def test_scoped_record_sink_serializes_competing_public_entry(second_scoped):
    from copy import copy
    from threading import Event, Thread, get_ident

    from koval.engine.runtime_journal import verify_runtime_records

    entered, release, attempted = Event(), Event(), Event()
    first, second, default, errors, old = [], [], [], [], []

    def default_sink(record):
        if old:
            with pytest.raises(RuntimeError, match="closed"):
                old[0](deepcopy(record))
        default.append((get_ident(), deepcopy(record)))

    engine, broker, _ = live(sink=default_sink)
    count, previous = len(default), engine._journal.sink
    poll = broker.poll_fills

    def gated(*args, **kwargs):
        if not entered.is_set():
            old.append(copy(engine._journal.sink))
            entered.set()
            assert release.wait(5)
        return poll(*args, **kwargs)

    broker.poll_fills = gated

    def first_sink(record):
        first.append((get_ident(), deepcopy(record)))

    def second_sink(record):
        with pytest.raises(RuntimeError, match="closed"):
            old[0](deepcopy(record))
        second.append((get_ident(), deepcopy(record)))

    def invoke(is_second):
        try:
            if is_second:
                attempted.set()
                if second_scoped:
                    engine.observe_spot(record_sink=second_sink)
                else:
                    engine.observe_spot()
            else:
                engine.observe_spot(record_sink=first_sink)
        except BaseException as exc:
            errors.append(exc)

    one, two = Thread(target=invoke, args=(False,)), Thread(target=invoke, args=(True,))
    one.start()
    try:
        assert entered.wait(5)
        two.start()
        assert attempted.wait(5)
        assert engine._journal.sink is old[0] and not first and not second
    finally:
        release.set()
        one.join(5)
        if two.ident is not None:
            two.join(5)
    assert not one.is_alive() and not two.is_alive() and not errors
    assert first and all(thread == one.ident for thread, _ in first)
    later = second if second_scoped else default[count:]
    assert later and all(thread == two.ident for thread, _ in later)
    assert first[-1][1]["sequence"] < later[0][1]["sequence"]
    if second_scoped:
        assert len(default) == count
    else:
        assert len(default) > count
    assert engine._journal.sink is previous and not engine.spot_account["uncertain"]
    state = engine.spot_state
    assert (
        verify_runtime_records(state["archive_segments"][-1]["records"])
        == state["archive_checkpoint"]["record_sha256"]
    )
