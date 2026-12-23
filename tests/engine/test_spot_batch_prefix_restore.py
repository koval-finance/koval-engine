"""An acknowledged batch without a completed observation remains recoverable."""

import json
from decimal import Decimal

import pytest

from tests.engine.test_spot_batch_observation import ArchiveHost, fills_for, new_session
from tests.engine.test_spot_production import ProductionBroker


def selected_prefix(records):
    from koval.engine.spot_batch_observation import PROFILE

    values = [json.loads(raw) for raw in records]
    last = values[-1]
    return {
        "profile": PROFILE,
        "checkpoint": {
            "profile": PROFILE,
            "segment_id": last["segment_id"],
            "sequence": last["sequence"],
            "sha256": last["sha256"],
        },
        "records": values,
    }


def fresh_for(context):
    from koval.engine.spot_batch_observation import SpotBatchObservation

    broker = ProductionBroker()
    fresh = SpotBatchObservation(
        broker,
        session_id=context["session_id"],
        capital="1000",
        binding={k: v for k, v in context["binding"].items() if k != "observation_profile"},
        sink=lambda _: None,
    )
    return fresh, broker


@pytest.mark.parametrize("selected", [False, True])
def test_interrupted_batch_restore_uses_independent_selected_prefix(selected):
    session, broker, records = new_session()
    fills_for(session, broker)

    def sink(raw):
        value = json.loads(raw)
        failing = value["kind"] == "spot_fill_batch_v2" and value["payload"]["ordinal"] == 2
        if not failing or selected:
            records.append(raw)
        if failing:
            raise OSError("synthetic lost ACK")

    session._sink = sink
    with pytest.raises(OSError):
        session.observe_spot_operational_v2()
    assert Decimal(session.account["base_quantity"]) == Decimal("0.999992")
    prefix = selected_prefix(records)
    fresh, rb = fresh_for(session.context)
    fresh.restore_spot_prefix_v2(prefix, host=ArchiveHost(prefix))
    expected = Decimal("1.999984") if selected else Decimal("0.999992")
    assert Decimal(fresh.account["base_quantity"]) == expected
    assert len(fresh._spot.ledger.events) == (16 if selected else 8)
    assert fresh._spot.halted and fresh._spot.uncertain and not fresh._spot.ready
    assert fresh._spot.last_report is None and fresh._spot.last_revision is None
    assert rb.calls == []
    with pytest.raises(RuntimeError, match="inhibited"):
        fresh.observe_spot_operational_v2()
    with pytest.raises(RuntimeError, match="incomplete"):
        fresh.export_spot_v2()


def test_selected_prefix_cannot_replace_the_independent_authoritative_head():
    session, broker, records = new_session()
    fills_for(session, broker)
    session.observe_spot_operational_v2()
    full = selected_prefix(records)
    prefix = selected_prefix(records[:-2])
    fresh, rb = fresh_for(session.context)
    with pytest.raises(ValueError, match="host head"):
        fresh.restore_spot_prefix_v2(prefix, host=ArchiveHost(full))
    assert rb.calls == []
    assert fresh._failed


def test_full_archive_verifier_does_not_silently_accept_an_incomplete_prefix():
    from koval.engine.spot_batch_observation import verify_spot_batch_archive

    session, broker, records = new_session()
    fills_for(session, broker)
    session.observe_spot_operational_v2()
    prefix = selected_prefix(records[:-2])
    with pytest.raises(ValueError, match="incomplete"):
        verify_spot_batch_archive(prefix, session.context, ArchiveHost(prefix))


def test_lost_final_state_ack_recovers_from_selected_records_without_export():
    session, broker, records = new_session()
    fills_for(session, broker)

    def sink(raw):
        records.append(raw)
        if json.loads(raw)["kind"] == "spot_state_v2":
            raise OSError("selected final state ACK lost")

    session._sink = sink
    with pytest.raises(OSError, match="final state"):
        session.observe_spot_operational_v2()
    with pytest.raises(RuntimeError, match="complete"):
        session.export_spot_v2()
    prefix = selected_prefix(records)
    fresh, rb = fresh_for(session.context)
    fresh.restore_spot_prefix_v2(prefix, host=ArchiveHost(prefix))
    assert fresh.account == session.account
    assert len(fresh._spot.ledger.events) == 16
    assert fresh._spot.halted and fresh._spot.uncertain and not fresh._spot.ready
    assert fresh._spot.last_report is None and rb.calls == []
    with pytest.raises(RuntimeError, match="incomplete"):
        fresh.export_spot_v2()
