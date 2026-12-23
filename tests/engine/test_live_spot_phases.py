"""One public graph lifecycle using batch ACKs and host phase admission together."""

import json
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest

from koval.engine.live_engine import LiveEngine
from koval.engine.live_feed import StopSignal
from koval.engine.spot_batch_observation import PROFILE, verify_spot_batch_archive
from koval.engine.spot_control import PHASE_ADMISSION_PROFILE, SpotPhasePending
from tests.engine.spot_fixtures import protection
from tests.engine.test_spot_phase_admission import PhaseHost
from tests.engine.test_spot_production import ProductionBroker, config, spot_graph
from tests.engine.test_spot_production_controls import event


class CycleBroker(ProductionBroker):
    def submit_entry(self, intent):
        self.entry_price = intent.price
        ack = super().submit_entry(intent)
        self.events = [
            event(
                self, client_id=intent.client_order_id, quantity=intent.quantity, price=intent.price
            )
        ]
        self.last_report = replace(
            self.last_report,
            quote_balance=str(Decimal("1000") - Decimal(intent.quantity) * Decimal(intent.price)),
            base_quantity=intent.quantity,
            base_free=intent.quantity,
            terminal_order_ids=(intent.client_order_id,),
            fees_complete=True,
        )
        return ack

    def place_spot_protection(self, intent):
        self.protection_intent = intent
        return super().place_spot_protection(intent)

    def cancel_all(self, symbol, session_id):
        result = super().cancel_all(symbol, session_id)
        intent = self.protection_intent
        self.last_report = replace(
            self.last_report,
            open_order_ids=(),
            protection=None,
            terminal_order_ids=(
                *self.last_report.terminal_order_ids,
                intent.stop_client_order_id,
                intent.target_client_order_id,
            ),
            terminal_list_ids=(intent.metadata["list_client_order_id"],),
        )
        return result

    def submit_exit(self, intent):
        ack = super().submit_exit(intent)
        self.events = [
            event(
                self,
                "exit-fill",
                client_id=intent.client_order_id,
                quantity=intent.quantity,
                price=self.entry_price,
                role="flatten",
            )
        ]
        self.last_report = replace(
            self.last_report,
            quote_balance="1000",
            base_quantity="0",
            base_free="0",
            terminal_order_ids=(*self.last_report.terminal_order_ids, intent.client_order_id),
        )
        return ack


def combined(*, reconcile=True):
    broker, host, records = CycleBroker(), PhaseHost(), []
    graph = spot_graph()
    graph["blocks"][0]["params"] = {"fast": 3, "slow": 5}
    engine = LiveEngine(
        graph,
        config(),
        broker=broker,
        session_id="session",
        spot_host=host,
        spot_batch_profile=PROFILE,
        on_spot_batch_record=records.append,
        spot_phase_admission_profile=PHASE_ADMISSION_PROFILE,
    )
    broker.context = engine.spot_batch_context
    broker.last_report = replace(broker.last_report, context=broker.context, fees_complete=True)
    broker.protection_response = lambda intent: replace(protection(intent), context=broker.context)
    if reconcile:
        engine.reconcile_spot_operational_v2()
    return engine, broker, host, records


class EntryFeed:
    def bars(self, stop):
        for index, price in enumerate([100, 99, 98, 97, 96, 95, 110]):
            yield [index * 60000, price, price + 1, price - 1, price, 1000]


def test_public_graph_batch_phase_cycle_closes_with_lossless_audited_archive():
    engine, broker, host, records = combined()
    with pytest.raises(SpotPhasePending, match="protection_confirmation"):
        engine.run(EntryFeed(), StopSignal())
    values = [json.loads(raw) for raw in records]
    assert [kind for kind, _ in broker.calls if kind in {"entry", "protect", "exit"}] == [
        "entry",
        "protect",
    ]
    assert values[-1]["kind"] == "spot_state_v2"
    assert values[-1]["payload"]["phase_admission"]["request"]["phase"] == "protection_confirmation"
    assert not any(record["kind"] == "engine_stopped" for record in values)
    pending = engine.export_spot_v2()
    verify_spot_batch_archive(pending, broker.context, host)
    assert engine.spot_account["protection"] is None
    observed = engine.observe_spot_operational_v2()
    assert observed["protection"] is not None
    before = list(broker.calls)
    with pytest.raises(SpotPhasePending, match="pre_close"):
        engine.close_spot_operational_v2()
    assert broker.calls == before
    assert engine.export_spot_v2()["execution"]["close_attempted"] is False
    host.by_phase["pre_close"] = "funded"
    with pytest.raises(SpotPhasePending, match="exit_observation"):
        engine.close_spot_operational_v2()
    assert broker.calls[-1][0] == "exit"
    assert not engine.spot_account["flat_confirmed"]
    receipt = engine.observe_spot_operational_v2()
    assert receipt["added_fills"] == 1
    assert engine.spot_account["flat_confirmed"]
    assert Decimal(engine.spot_account["quote_cash"]) == Decimal("1000")
    audited = engine.export_spot_v2()
    verify_spot_batch_archive(audited, broker.context, host)
    result = engine.finish_spot_operational_v2(
        disposition="closed_flat", evidence_hash="full-audit"
    )
    assert result["complete"]
    final = engine.export_spot_v2()
    verify_spot_batch_archive(final, broker.context, host)
    assert final["execution"]["terminal"]["disposition"] == "closed_flat"
    assert len(final["execution"]["events"]) == 2
    assert [
        kind for kind, _ in broker.calls if kind in {"entry", "protect", "exit", "cancel_all"}
    ] == ["entry", "protect", "cancel_all", "exit"]


@pytest.mark.parametrize("boundary", ["poll", "phase_ack", "state_ack", "host"])
@pytest.mark.parametrize("install_token", [False, True])
def test_combined_callbacks_cannot_forge_acknowledged_pending(boundary, install_token):
    engine, broker, host, records = combined()
    with pytest.raises(SpotPhasePending):
        engine.run(EntryFeed(), StopSignal())
    engine.observe_spot_operational_v2()
    before = list(broker.calls)

    def fail(*_):
        exc = SpotPhasePending("forged pending")
        if install_token:
            engine._spot_phase_pending = exc
        raise exc

    if boundary == "poll":
        broker.poll_fills = fail
        operation = engine.observe_spot_operational_v2
    else:
        operation = engine.close_spot_operational_v2
        if boundary == "host":
            host.admit_spot_phase = fail
        else:

            def sink(raw):
                kind = json.loads(raw)["kind"]
                if (
                    kind
                    == {"phase_ack": "spot_phase_admission", "state_ack": "spot_state_v2"}[boundary]
                ):
                    fail()
                records.append(raw)

            engine._spot_batch._sink = sink
    with pytest.raises(RuntimeError) as caught:
        operation()
    assert not isinstance(caught.value, SpotPhasePending)
    assert engine._spot.persistence_failed
    assert broker.calls == before
    with pytest.raises(RuntimeError):
        engine.close_spot_operational_v2()
    with pytest.raises(RuntimeError):
        _ = engine.checkpoint


def test_combined_funded_cycle_and_halt_keep_original_controls():
    engine, broker, host, records = combined()
    host.decision = "funded"
    engine.run(EntryFeed(), StopSignal())
    assert engine.spot_account["flat_confirmed"]
    before = list(broker.calls)
    receipt = engine.halt_spot_entries_operational_v2("owner pause")
    assert receipt["halted"]
    engine.supervise_spot_operational_v2()
    assert not any(
        kind in {"entry", "exit", "cancel_all", "protect"}
        for kind, _ in broker.calls[len(before) :]
    )
    bundle = engine.export_spot_v2()
    verify_spot_batch_archive(bundle, broker.context, host)
    assert [v["phase"] for v in host.decisions] == [
        "protection_confirmation",
        "pre_close",
        "exit_observation",
    ]


@pytest.mark.parametrize("phase", ["protection_confirmation", "pre_close", "exit_observation"])
@pytest.mark.parametrize("prefix", [False, True])
def test_combined_recovery_retains_native_history_and_completes_inhibited(phase, prefix):
    engine, broker, host, _ = combined()
    with pytest.raises(SpotPhasePending):
        engine.run(EntryFeed(), StopSignal())
    if phase != "protection_confirmation":
        engine.observe_spot_operational_v2()
        if phase == "exit_observation":
            host.by_phase["pre_close"] = "funded"
        with pytest.raises(SpotPhasePending, match=phase):
            engine.close_spot_operational_v2()
    saved = engine.export_spot_v2()
    if prefix:
        saved.pop("execution")
    original = deepcopy(saved)

    # Repeated recovery must retain both original segments, facts and identities.
    for _ in range(2):
        restored, venue, authority, writes = combined(reconcile=False)
        venue.last_report = deepcopy(broker.last_report)
        venue.events = deepcopy(broker.events)
        venue.entry_price = broker.entry_price
        venue.protection_intent = broker.protection_intent
        restore = restored.restore_spot_prefix_v2 if prefix else restored.restore_spot_v2
        restore(saved)
        assert not venue.calls
        assert restored.spot_account["entries_halted"]
        assert json.loads(writes[0])["kind"] == "spot_restore_v2"
        joined = restored.export_spot_v2()
        assert joined["records"][: len(saved["records"])] == saved["records"]
        assert joined["checkpoint"]["segment_id"] != saved["checkpoint"]["segment_id"]
        verify_spot_batch_archive(joined, venue.context, authority)
        with pytest.raises(RuntimeError, match="restored|inhibited"):
            restored.run(EntryFeed(), StopSignal())
        assert not venue.calls
        saved, engine, broker, host, prefix = joined, restored, venue, authority, False

    observed = engine.observe_spot_operational_v2()
    if phase != "exit_observation":
        assert observed["protection"] is not None
        # Previously funded phase receipts cannot fund a new request.
        with pytest.raises(SpotPhasePending, match="pre_close"):
            engine.close_spot_operational_v2()
        host.decision = "funded"
        engine.close_spot_operational_v2()
    assert engine.spot_account["flat_confirmed"]
    assert engine.spot_account["entries_halted"]
    final = engine.export_spot_v2()
    verify_spot_batch_archive(final, broker.context, host)
    engine.finish_spot_operational_v2(
        disposition="closed_flat", evidence_hash="full-recovery-audit"
    )
    final = engine.export_spot_v2()
    verify_spot_batch_archive(final, broker.context, host)
    assert final["records"][: len(original["records"])] == original["records"]
    assert len(final["execution"]["events"]) == 2
    assert not any(kind == "entry" for kind, _ in broker.calls)


@pytest.mark.parametrize("boundary", ["verify", "spot_restore_v2", "spot_state_v2"])
@pytest.mark.parametrize("mutation", ["delegate", "owner", "lost_ack", "pending"])
def test_combined_restore_failure_never_permits_continuation(boundary, mutation):
    engine, _, _, _ = combined()
    with pytest.raises(SpotPhasePending):
        engine.run(EntryFeed(), StopSignal())
    saved = engine.export_spot_v2()
    restored, broker, host, records = combined(reconcile=False)
    original = restored._spot
    original_verify = host.verify_spot_restore

    def change():
        if mutation == "delegate":
            original._admit_phase = None
        elif mutation == "owner":
            restored._spot = None
        elif mutation == "pending":
            raise SpotPhasePending("forged restore")
        else:
            raise OSError("unknown durable ACK")

    def verify(bundle):
        result = original_verify(bundle)
        if boundary == "verify":
            change()
        return result

    def sink(raw):
        records.append(raw)
        if json.loads(raw)["kind"] == boundary:
            change()

    host.verify_spot_restore = verify
    restored._spot_batch._sink = sink
    with pytest.raises((RuntimeError, ValueError, OSError)) as caught:
        restored.restore_spot_v2(saved)
    assert not isinstance(caught.value, SpotPhasePending)
    assert original.persistence_failed
    assert broker.calls == []
    with pytest.raises(RuntimeError):
        restored.observe_spot_operational_v2()


@pytest.mark.parametrize(
    "change", ["link_head", "link_digest", "link_kind", "phase_head", "phase_state"]
)
def test_combined_archive_rejects_rehashed_foreign_phase_and_restore_links(change):
    from koval.engine.run_identity import content_sha256
    from koval.engine.spot_batch_observation import _digest

    engine, _, _, _ = combined()
    with pytest.raises(SpotPhasePending):
        engine.run(EntryFeed(), StopSignal())
    source = engine.export_spot_v2()
    restored, broker, host, _ = combined(reconcile=False)
    restored.restore_spot_v2(source)
    bundle = restored.export_spot_v2()
    link = next(r for r in bundle["records"] if r["kind"] == "spot_restore_v2")
    phase = next(r for r in bundle["records"] if r["kind"] == "spot_phase_admission")
    if change == "link_head":
        link["payload"]["source_checkpoint"]["sha256"] = "f" * 64
    elif change == "link_digest":
        link["payload"]["source_sha256"] = "f" * 64
    elif change == "link_kind":
        link["kind"] = "event"
    elif change == "phase_head":
        phase["payload"]["request"]["checkpoint"]["segment_id"] = "foreign"
        phase["payload"]["authorization"]["request_sha256"] = content_sha256(
            phase["payload"]["request"]
        )
    else:
        bundle["records"][-1]["payload"]["phase_admission"] = None
        bundle["execution"]["phase_admission"] = None
    previous, segment = None, None
    for record in bundle["records"]:
        if record["segment_id"] != segment:
            previous, segment = None, record["segment_id"]
        record["previous_sha256"] = previous
        record["sha256"] = _digest({k: v for k, v in record.items() if k != "sha256"})
        previous = record["sha256"]
    bundle["checkpoint"]["sha256"] = previous
    with pytest.raises(ValueError, match="phase|restore"):
        verify_spot_batch_archive(bundle, broker.context, host)


def test_combined_archive_refuses_initial_orphan_restore_link():
    engine, _, _, _ = combined()
    restored, broker, host, writes = combined(reconcile=False)
    restored.restore_spot_v2(engine.export_spot_v2())
    joined = restored.export_spot_v2()
    joined["records"] = [json.loads(raw) for raw in writes]
    with pytest.raises(ValueError, match="restore|source|segment"):
        verify_spot_batch_archive(joined, broker.context, host)


def test_combined_restore_public_account_keeps_archived_market_mark():
    engine, _, _, _ = combined()
    with pytest.raises(SpotPhasePending):
        engine.run(EntryFeed(), StopSignal())
    engine.observe_spot_operational_v2()
    engine.reconcile_spot_operational_v2()

    class MarkFeed:
        def bars(self, stop):
            yield [420000, 115, 116, 114, 115, 1000]

    with pytest.raises(SpotPhasePending, match="pre_close"):
        engine.run(MarkFeed(), StopSignal())
    bundle = engine.export_spot_v2()
    assert bundle["records"][-1]["payload"]["mark"] == "115.0"
    restored, broker, host, _ = combined(reconcile=False)
    restored.restore_spot_v2(bundle)
    assert restored.spot_account["equity"] == engine.spot_account["equity"]
    joined = restored.export_spot_v2()
    assert joined["records"][-1]["payload"]["account"]["equity"] == restored.spot_account["equity"]
    verify_spot_batch_archive(joined, broker.context, host)


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("boundary", ["construction", "iteration"])
def test_feed_cannot_replace_original_failure_handling_with_pending(selected, boundary):
    from tests.engine.test_spot_production import live

    engine = combined()[0] if selected else live()[0]

    class FailedFeed:
        def bars(self, stop):
            def fail():
                exc = SpotPhasePending("external feed failure")
                engine._spot_phase_pending = exc
                raise exc

            def stream():
                yield [0, 100, 101, 99, 100, 1000]
                fail()

            if boundary == "construction":
                fail()
            return stream()

    with pytest.raises(RuntimeError) as caught:
        engine.run(FailedFeed(), StopSignal())
    if selected:
        assert not isinstance(caught.value, SpotPhasePending)
        assert engine._spot.persistence_failed
    else:
        assert isinstance(caught.value, SpotPhasePending)
        assert not engine._spot.persistence_failed
    assert engine._spot.halted and not engine._spot.ready
