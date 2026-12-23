"""One serialized production observation owns the read and ACK callbacks."""

import inspect
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event, get_ident
from uuid import UUID

import pytest

from koval.engine import live_engine, runtime_journal
from tests.engine.test_spot_fill_batch import batch
from tests.engine.test_spot_production import live


def test_scoped_observation_preserves_complete_fill_and_archive(monkeypatch):
    monkeypatch.setattr(live_engine.uuid, "uuid4", lambda: UUID(int=1))
    monkeypatch.setattr(runtime_journal.time, "time_ns", lambda: 1704067981000000000)

    def run(scoped):
        records, sources = [], []

        def acknowledge(record):
            records.append(deepcopy(record))

        engine, broker, _ = live(sink=acknowledge)
        batch(engine, broker, count=2)
        constructor = engine._journal.sink

        def poll(session):
            sources.append(("poll", session))
            return broker.poll_fills(session)

        def reconcile(session, intents):
            sources.append(("reconcile", session, [intent.client_order_id for intent in intents]))
            return broker.reconcile_spot(session, intents)

        options = (
            {"record_sink": acknowledge, "poll_fills": poll, "reconcile_spot": reconcile}
            if scoped
            else {}
        )
        state = engine.observe_spot(**options)
        if scoped:
            assert sources == [("poll", "session"), ("reconcile", "session", ["entry"])]
        assert engine._journal.sink is constructor
        assert (
            runtime_journal.verify_runtime_records(state["archive_segments"][-1]["records"])
            == (state["archive_checkpoint"]["record_sha256"])
        )
        return state, engine.spot_account, records, broker.calls

    assert run(True) == run(False)


def only_read(*args):
    raise AssertionError("invalid observation callback must not run")


async def async_read(*args):
    raise AssertionError("invalid observation callback must not run")


def generator_read(*args):
    yield only_read(*args)


@pytest.mark.parametrize(
    "options",
    [
        {"poll_fills": only_read},
        {"reconcile_spot": only_read},
        {"poll_fills": only_read, "reconcile_spot": only_read},
        {"poll_fills": async_read, "reconcile_spot": only_read, "record_sink": only_read},
        {"poll_fills": only_read, "reconcile_spot": generator_read, "record_sink": only_read},
        {"poll_fills": False, "reconcile_spot": only_read, "record_sink": only_read},
    ],
)
def test_scoped_observation_refuses_incomplete_or_unsafe_ports_before_work(options):
    engine, broker, records = live()
    state, calls, original = engine.spot_state, list(broker.calls), deepcopy(records)
    with pytest.raises(ValueError, match="observation ports"):
        engine.observe_spot(**options)
    assert engine.spot_state == state and records == original and broker.calls == calls


def test_scoped_observation_ports_refuse_wrong_thread_session_and_late_use(monkeypatch):
    engine, broker, original = live()
    count = len(original)
    baseline_calls = list(broker.calls)
    observe = engine._spot.observe
    captured = []

    def probe(**ports):
        poll, reconcile = ports["poll_fills"], ports["reconcile_spot"]
        captured.append((poll, reconcile))
        if len(captured) > 1:
            with pytest.raises(RuntimeError, match="observation port closed"):
                captured[0][0]("session")
        with ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises(RuntimeError, match="observation port thread mismatch"):
                pool.submit(poll, "session").result(timeout=2)
        with pytest.raises(RuntimeError, match="observation port session mismatch"):
            reconcile("foreign-session", [])
        return observe(**ports)

    def poll(session):
        with pytest.raises(RuntimeError, match="nested observation port"):
            captured[-1][1](session, [])
        return broker.poll_fills(session)

    monkeypatch.setattr(engine._spot, "observe", probe)
    for _ in range(2):
        engine.observe_spot(
            poll_fills=poll, reconcile_spot=broker.reconcile_spot, record_sink=lambda record: None
        )
    assert len(original) == count
    assert broker.calls[: len(baseline_calls)] == baseline_calls
    assert [call[0] for call in broker.calls[len(baseline_calls) :]] == ["poll", "reconcile"] * 2
    for poll, reconcile in captured:
        with pytest.raises(RuntimeError, match="observation port closed"):
            poll("session")
        with pytest.raises(RuntimeError, match="observation port closed"):
            reconcile("session", [])


def test_scoped_observation_rejects_returned_coroutine_without_running_it():
    engine, broker, records = live()
    before = engine.checkpoint
    original, calls = deepcopy(records), list(broker.calls)
    returned = []

    def poll(session):
        returned.append(async_read())
        return returned[-1]

    with pytest.raises(RuntimeError, match="observation port result"):
        engine.observe_spot(
            poll_fills=poll, reconcile_spot=broker.reconcile_spot, record_sink=only_read
        )
    assert inspect.getcoroutinestate(returned[0]) == inspect.CORO_CLOSED
    assert engine.checkpoint == before and records == original and broker.calls == calls
    assert engine.spot_state["execution"]["uncertain"] is True


@pytest.mark.parametrize("early", [True, False])
def test_scoped_observation_ports_cannot_reorder_or_repeat_original_reads(monkeypatch, early):
    engine, broker, _ = live()
    observe, calls = engine._spot.observe, []

    def poll(session):
        calls.append("poll")
        return broker.poll_fills(session)

    def reconcile(session, intents):
        calls.append("reconcile")
        return broker.reconcile_spot(session, intents)

    def probe(**ports):
        if early:
            with pytest.raises(RuntimeError, match="observation port out of order"):
                ports["reconcile_spot"]("session", [])
        result = observe(**ports)
        if not early:
            with pytest.raises(RuntimeError, match="observation port out of order"):
                ports["poll_fills"]("session")
        return result

    monkeypatch.setattr(engine._spot, "observe", probe)
    engine.observe_spot(poll_fills=poll, reconcile_spot=reconcile, record_sink=lambda record: None)
    assert calls == ["poll", "reconcile"]


def test_scoped_observation_acks_original_fill_before_reconciliation():
    engine, broker, _ = live()
    batch(engine, broker, count=2)
    trace = []

    def poll(session):
        trace.append("poll")
        return broker.poll_fills(session)

    def acknowledge(record):
        trace.append(record["kind"])

    def reconcile(session, intents):
        assert trace == ["poll", "fill", "fill"]
        trace.append("reconcile")
        return broker.reconcile_spot(session, intents)

    observed = engine.observe_spot(
        poll_fills=poll, reconcile_spot=reconcile, record_sink=acknowledge
    )
    assert trace[:4] == ["poll", "fill", "fill", "reconcile"]
    assert observed["execution"]["events"]


def test_scoped_read_failure_survives_original_position_sync_callback_failure(monkeypatch):
    engine, broker, _ = live()
    batch(engine, broker, count=2)
    constructor = engine._journal.sink
    primary, secondary = (
        RuntimeError("original read failed"),
        ValueError("position callback failed"),
    )
    recorded, trace = [], []

    def acknowledge(record):
        recorded.append(deepcopy(record))

    def reconcile(session, intents):
        trace.append("reconcile")
        assert [record["kind"] for record in recorded] == ["fill", "fill"]
        raise primary

    def fail_event(event):
        trace.append("position_sync")
        raise secondary

    monkeypatch.setattr(engine, "_on_event", engine._record_callback("event", fail_event))
    with pytest.raises(RuntimeError, match="original read failed") as caught:
        engine.observe_spot(
            poll_fills=broker.poll_fills, reconcile_spot=reconcile, record_sink=acknowledge
        )
    assert caught.value is primary and trace == ["reconcile", "position_sync"]
    assert primary.__notes__ == ["observation_position_sync:ValueError"]
    assert engine._journal.sink is constructor
    assert len(engine.spot_state["execution"]["events"]) == 2


def test_scoped_read_cannot_reenter_public_run_before_any_feed_or_record():
    engine, broker, original = live()
    received = []

    class Feed:
        def bars(self, stop):
            raise AssertionError("nested run reached feed")

    def poll(session):
        assert not received
        with pytest.raises(RuntimeError, match="reentrant Spot control"):
            engine.run(Feed(), Event())
        assert not received
        return broker.poll_fills(session)

    count = len(original)
    engine.observe_spot(
        poll_fills=poll, reconcile_spot=broker.reconcile_spot, record_sink=received.append
    )
    assert len(original) == count and received
    assert all(record["kind"] not in {"event", "bar_processed"} for record in received)


def test_competing_spot_run_start_uses_constructor_sink_after_scoped_read(monkeypatch):
    engine, broker, constructor_records = live()
    before, scoped_records = len(constructor_records), []
    polling, release, run_progress = Event(), Event(), Event()
    run_threads, serialized = [], []
    original_lock = engine._spot_lock

    class LockProbe:
        def __enter__(self):
            if run_threads and get_ident() == run_threads[0]:
                serialized.append(True)
                run_progress.set()
            original_lock.acquire()

        def __exit__(self, *_):
            original_lock.release()

    class EmptyFeed:
        def bars(self, stop):
            return iter(())

    def poll(session):
        polling.set()
        assert release.wait(4)
        return broker.poll_fills(session)

    def observe():
        return engine.observe_spot(
            poll_fills=poll, reconcile_spot=broker.reconcile_spot, record_sink=scoped_records.append
        )

    def run():
        run_threads.append(get_ident())
        try:
            engine.run(EmptyFeed(), Event())
        finally:
            run_progress.set()

    monkeypatch.setattr(engine, "_spot_lock", LockProbe())
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(observe)
        try:
            assert polling.wait(4)
            second = pool.submit(run)
            assert run_progress.wait(4) and serialized
            assert not scoped_records and len(constructor_records) == before
        finally:
            release.set()
        first.result(timeout=5)
        second.result(timeout=5)
    assert all(record["kind"] != "event" for record in scoped_records)
    observed = [
        record["payload"]["event_type"]
        for record in constructor_records[before:]
        if record["kind"] == "event"
    ]
    assert observed[0] == live_engine.EventType.SESSION_START.value
    assert observed[-1] == live_engine.EventType.SESSION_END.value
