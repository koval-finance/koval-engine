"""Versioned batch observation preserves the original financial ledger."""

import json
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest

from koval.engine.spot_contract import SpotFee
from tests.engine.spot_fixtures import entry
from tests.engine.test_spot_fill_batch import batch
from tests.engine.test_spot_production import PRODUCTION, ProductionBroker, live
from tests.engine.test_spot_production_controls import event


def new_session(*, size=8, sink=None):
    from koval.engine.spot_batch_observation import SpotBatchObservation

    broker = ProductionBroker()
    records = []
    session = SpotBatchObservation(
        broker,
        session_id="session",
        capital="1000",
        binding={
            "strategy_sha256": "strategy",
            "timeframe": "1m",
            "software": broker.spot_software_binding,
            "claim_generation": broker.spot_claim_generation,
        },
        sink=sink or records.append,
        batch_size=size,
    )
    broker.context = session.context
    broker.last_report = replace(broker.last_report, context=broker.context)
    session.reconcile()
    session.submit(replace(entry(), target=PRODUCTION, metadata={"spot_context": broker.context}))
    return session, broker, records


def fills_for(session, broker, count=16):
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


def test_batch_complete_receipt_and_original_exact_accounting():
    session, broker, records = new_session()
    fills_for(session, broker)
    receipt = session.observe_spot_operational_v2()
    legacy, lb, _ = live()
    batch(legacy, lb, 16)
    legacy.observe_spot()
    assert session.account == legacy._spot.ledger.snapshot("100")
    assert receipt["complete"] is True
    assert receipt["added_fills"] == 16
    assert receipt["head"] == session.checkpoint
    kinds = [json.loads(raw)["kind"] for raw in records]
    assert kinds.count("spot_fill_batch_v2") == 2
    assert "fill" not in kinds
    assert kinds[-1] == "spot_state_v2"
    exported = session.export_spot_v2()
    assert len(exported["execution"]["events"]) == 16
    assert exported["execution"]["events"][0]["metadata"] == {"spot_context": broker.context}


def test_equal_duplicates_are_noops_and_conflicts_refuse():
    session, broker, records = new_session()
    fills = fills_for(session, broker)
    session.observe_spot_operational_v2()
    before = session.account
    broker.events = list(fills)
    result = session.observe_spot_operational_v2()
    assert result["added_fills"] == 0
    assert session.account == before
    broker.events = [replace(fills[0], quantity="1")]
    with pytest.raises(ValueError, match="conflicting"):
        session.observe_spot_operational_v2()
    assert session.account == before


def test_invalid_mid_batch_has_no_financial_or_batch_ack_effect():
    session, broker, records = new_session()
    fills = fills_for(session, broker)
    broker.events[4] = replace(fills[4], price="0")
    before, count = session.account, len(records)
    with pytest.raises(ValueError):
        session.observe_spot_operational_v2()
    assert session.account == before
    assert len(records) == count


@pytest.mark.parametrize("failure", ["exception", "interrupt", "non_none", "reentry"])
def test_unknown_batch_ack_poison_keeps_previous_batches(failure):
    session, broker, records = new_session()
    fills_for(session, broker)

    def sink(raw):
        value = json.loads(raw)
        if value["kind"] == "spot_fill_batch_v2" and value["payload"]["ordinal"] == 2:
            if failure == "exception":
                raise OSError("lost ACK")
            if failure == "interrupt":
                raise KeyboardInterrupt("lost ACK")
            if failure == "reentry":
                with pytest.raises(RuntimeError, match="reentrant"):
                    session.observe_spot_operational_v2()
                return None
            return True
        records.append(raw)

    session._sink = sink
    with pytest.raises((OSError, KeyboardInterrupt, RuntimeError)):
        session.observe_spot_operational_v2()
    assert Decimal(session.account["base_quantity"]) == Decimal("0.999992")
    calls = list(broker.calls)
    with pytest.raises(RuntimeError, match="storage"):
        session.observe_spot_operational_v2()
    assert broker.calls == calls


def test_inputs_are_frozen_before_sink_callbacks():
    session, broker, records = new_session()
    fills = fills_for(session, broker)
    # Fresh broker evidence is a separate acquisition. The callback only owns
    # the original poll vector; it cannot alter its already captured suffix.
    broker.last_report = deepcopy(broker.last_report)

    def sink(raw):
        assert type(raw) is bytes
        if json.loads(raw)["kind"] == "spot_fill_batch_v2":
            fills[-1].metadata["caller_mutation"] = True
        records.append(raw)

    session._sink = sink
    session.observe_spot_operational_v2()
    exported = session.export_spot_v2()
    assert "caller_mutation" not in exported["execution"]["events"][-1]["metadata"]
    original = deepcopy(exported)
    exported["execution"]["events"][-1]["metadata"]["changed"] = True
    assert session.export_spot_v2() == original


def test_changed_duplicate_from_a_later_acquisition_refuses():
    session, broker, records = new_session()
    fills = fills_for(session, broker)

    def sink(raw):
        if json.loads(raw)["kind"] == "spot_fill_batch_v2":
            fills[-1].metadata["changed_before_fresh_read"] = True
        records.append(raw)

    session._sink = sink
    with pytest.raises(ValueError, match="conflicting"):
        session.observe_spot_operational_v2()
    assert (
        "changed_before_fresh_read" not in session._spot.ledger.events[fills[-1].event_id].metadata
    )
    with pytest.raises(RuntimeError, match="complete"):
        session.export_spot_v2()


class ArchiveHost:
    def __init__(self, bundle):
        from koval.engine.run_identity import content_sha256

        self.expected = content_sha256(bundle)

    def verify_spot_restore(self, bundle):
        from koval.engine.run_identity import content_sha256

        if content_sha256(bundle) != self.expected:
            raise ValueError("authoritative host head mismatch")
        return self.expected


def test_full_v2_archive_verification_and_fresh_inhibited_restore():
    from koval.engine.spot_batch_observation import verify_spot_batch_archive

    session, broker, records = new_session()
    fills_for(session, broker)
    session.observe_spot_operational_v2()
    bundle = session.export_spot_v2()
    host = ArchiveHost(bundle)
    verify_spot_batch_archive(bundle, session.context, host)
    from koval.engine.spot_batch_observation import SpotBatchObservation

    other = ProductionBroker()
    fresh = SpotBatchObservation(
        other,
        session_id="session",
        capital="1000",
        binding={k: v for k, v in session.context["binding"].items() if k != "observation_profile"},
        sink=lambda _: None,
    )
    fresh.restore_spot_v2(bundle, host=host)
    assert fresh.account == session.account
    assert fresh._spot.halted and fresh._spot.restored and not fresh._spot.ready
    assert fresh._spot.last_report is None
    assert fresh._spot.last_revision is None
    assert other.calls == []


@pytest.mark.parametrize(
    "damage", ["tail", "reference", "foreign", "order", "duplicate", "state", "fees"]
)
def test_archive_rejects_rehashed_semantic_damage(damage):
    from koval.engine.spot_batch_observation import _digest, verify_spot_batch_archive

    session, broker, _ = new_session()
    fills_for(session, broker)
    session.observe_spot_operational_v2()
    bundle = session.export_spot_v2()
    records = bundle["records"]
    if damage == "tail":
        records.pop()
    elif damage == "reference":
        records[-1]["payload"]["event_refs"][0][1] = 1
    elif damage == "foreign":
        records[-1]["payload"]["event_refs"][0][0] = "foreign:1"
    elif damage == "order":
        records[-1]["payload"]["event_refs"].reverse()
    elif damage == "duplicate":
        records[-1]["payload"]["event_refs"].append(records[-1]["payload"]["event_refs"][0])
    elif damage == "state":
        bundle["execution"]["events"] = []
    else:
        record = next(r for r in records if r["kind"] == "spot_fill_batch_v2")
        record["payload"]["fills"][0]["fees"][0]["quantity"] = "0"
        record["payload"]["digests"][0] = _digest(record["payload"]["fills"][0])
    previous = None
    for record in records:
        record["previous_sha256"] = previous
        record.pop("sha256")
        record["sha256"] = previous = _digest(record)
    bundle["checkpoint"]["sha256"] = previous
    bundle["checkpoint"]["sequence"] = len(records)
    with pytest.raises(ValueError):
        verify_spot_batch_archive(bundle, session.context, ArchiveHost(bundle))


def test_final_state_callback_cannot_change_live_revision_and_still_get_receipt():
    session, broker, records = new_session()
    fills_for(session, broker)

    def sink(raw):
        if json.loads(raw)["kind"] == "spot_state_v2":
            session._spot.ledger.mark("99", 100)
        records.append(raw)

    session._sink = sink
    with pytest.raises(RuntimeError, match="fence"):
        session.observe_spot_operational_v2()
    assert session._failed


def test_reconcile_freezes_every_fill_before_batch_ack():
    session, broker, records = new_session()
    fills = fills_for(session, broker)

    def sink(raw):
        if json.loads(raw)["kind"] == "spot_fill_batch_v2":
            fills[-1].metadata["changed"] = True
        records.append(raw)

    session._sink = sink
    # There is no protection yet, so reconciliation correctly refuses readiness.
    with pytest.raises(RuntimeError, match="protection"):
        session.reconcile()
    assert "changed" not in session._spot.ledger.events[fills[-1].event_id].metadata


def test_reconcile_refuses_opaque_fill_before_any_ack():
    session, broker, records = new_session()
    fills = fills_for(session, broker)
    fills[0].metadata["opaque"] = object()
    before = len(records)
    with pytest.raises(ValueError, match="native"):
        session.reconcile()
    assert len(records) == before and not session._spot.ledger.events


def test_final_state_ack_cannot_change_control_flags():
    session, broker, records = new_session()
    fills_for(session, broker)

    def sink(raw):
        if json.loads(raw)["kind"] == "spot_state_v2":
            session._spot.halted = False
        records.append(raw)

    session._sink = sink
    with pytest.raises(RuntimeError, match="fence"):
        session.observe_spot_operational_v2()
    assert session._failed


def test_receipt_counts_use_frozen_inputs():
    session, broker, records = new_session()
    fills = fills_for(session, broker)

    def sink(raw):
        fills.clear()
        records.append(raw)

    session._sink = sink
    receipt = session.observe_spot_operational_v2()
    assert receipt["consumed_fills"] == 32
    assert receipt["added_fills"] == 16


def test_crossed_identity_refused_before_broker_calls():
    from koval.engine.spot_batch_observation import SpotBatchObservation

    broker = ProductionBroker()
    broker.spot_identity = replace(
        broker.spot_identity,
        target="binance_spot_testnet",
        environment="testnet",
        contract_version=1,
    )
    with pytest.raises(ValueError, match="identity"):
        SpotBatchObservation(
            broker,
            session_id="session",
            capital="1000",
            binding={
                "strategy_sha256": "strategy",
                "timeframe": "1m",
                "software": broker.spot_software_binding,
                "claim_generation": broker.spot_claim_generation,
            },
            sink=lambda _: None,
        )
    assert broker.calls == []


def test_account_reader_cannot_observe_a_partially_committed_batch(monkeypatch):
    import threading

    from koval.engine.spot_account import SpotLedger

    session, broker, _ = new_session()
    fills_for(session, broker)
    ready, release, reading, done = [threading.Event() for _ in range(4)]
    errors, observed = [], []
    ledger = session._spot.ledger

    def changed(self, name, value):
        object.__setattr__(self, name, value)
        if self is ledger and name == "cash" and not ready.is_set():
            ready.set()
            assert release.wait(5)

    monkeypatch.setattr(SpotLedger, "__setattr__", changed)

    def observe():
        try:
            session.observe_spot_operational_v2()
        except BaseException as exc:
            errors.append(exc)

    def read():
        reading.set()
        observed.append(session.account)
        done.set()

    worker = threading.Thread(target=observe)
    reader = threading.Thread(target=read)
    worker.start()
    try:
        assert ready.wait(5)
        reader.start()
        assert reading.wait(5)
        assert not done.wait(0.05)
    finally:
        release.set()
        worker.join(5)
        if reader.ident is not None:
            reader.join(5)
    assert not worker.is_alive() and not reader.is_alive() and not errors
    assert observed == [session.account]


def test_reconciliation_is_acquired_after_all_polled_fill_acks_and_application():
    session, broker, records = new_session()
    fills_for(session, broker)
    original = broker.reconcile_spot

    def read(*args):
        assert len(session._spot.ledger.events) == 16
        assert len([raw for raw in records if json.loads(raw)["kind"] == "spot_fill_batch_v2"]) == 2
        return original(*args)

    broker.reconcile_spot = read
    assert session.observe_spot_operational_v2()["complete"]


@pytest.mark.parametrize("container", [list, tuple])
def test_reconciliation_capture_detaches_header_and_fill_values_before_ack(container):
    session, broker, records = new_session()
    fills = fills_for(session, broker)
    broker.events = []
    broker.last_report = replace(broker.last_report, fills=container(fills))
    context = deepcopy(broker.last_report.context)

    def sink(raw):
        if json.loads(raw)["kind"] == "spot_fill_batch_v2":
            broker.last_report.context["changed"] = True
            fills[-1].metadata["changed"] = True
        records.append(raw)

    session._sink = sink
    receipt = session.observe_spot_operational_v2()
    assert receipt["added_fills"] == 16
    frozen = session._spot.last_report
    assert frozen.context == context
    assert type(frozen.fills) is container
    assert "changed" not in frozen.fills[-1].metadata


@pytest.mark.parametrize("location", ["extra", "context", "fill"])
def test_reconciliation_capture_rejects_unknown_values_without_copy_hooks(location):
    session, broker, records = new_session()
    fills = fills_for(session, broker)
    broker.events = []
    calls = []

    class Opaque:
        def __deepcopy__(self, memo):
            calls.append(True)
            raise AssertionError("opaque hook must not run")

    if location == "extra":
        object.__setattr__(broker.last_report, "extra", Opaque())
    elif location == "context":
        broker.last_report.context["opaque"] = Opaque()
    else:
        fills[-1].metadata["opaque"] = Opaque()
    before = len(records)
    with pytest.raises(ValueError, match="native"):
        session.observe_spot_operational_v2()
    assert not calls and len(records) == before and not session._spot.ledger.events


@pytest.mark.parametrize("depth", [0, 28, 29, 30, 31, 32, 33, 100])
def test_reconciliation_capture_preserves_whole_report_depth_admission(depth):
    from koval.engine.spot_account import _native_fill
    from koval.engine.spot_batch_observation import _freeze_report
    from koval.engine.spot_execution import _projection_is_native

    session, broker, _ = new_session()
    fills = fills_for(session, broker, 1)
    value = {"leaf": "retained"}
    for _ in range(depth):
        value = {"nested": value}
    fills[0].metadata["nested"] = value
    report = broker.last_report
    expected = _projection_is_native(report) and all(_native_fill(f) for f in report.fills)
    if expected:
        frozen = _freeze_report(report)
        assert frozen == report and frozen is not report
        assert frozen.fills[0].metadata is not report.fills[0].metadata
    else:
        with pytest.raises(ValueError, match="native"):
            _freeze_report(report)
