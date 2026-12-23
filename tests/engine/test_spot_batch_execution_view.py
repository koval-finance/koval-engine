"""Read original batch execution facts without claiming a completed archive."""

import json
import subprocess
import sys
import textwrap
from copy import copy, deepcopy
from dataclasses import replace
from decimal import Decimal
from threading import RLock

import pytest

from koval.engine.spot_batch_observation import PROFILE, verify_spot_batch_archive
from koval.engine.spot_contract import SpotFee
from tests.engine.test_live_spot_batch import new_engine
from tests.engine.test_spot_batch_observation import ArchiveHost
from tests.engine.test_spot_fill_batch import batch, corrupt_containers
from tests.engine.test_spot_production import live


def test_execution_view_is_detached_original_facts_without_an_archive():
    engine, broker, _ = new_engine()
    batch(engine, broker, 16)
    engine.observe_spot_operational_v2()
    archive = engine.export_spot_v2()
    before = list(broker.calls)
    view = engine.spot_execution_state_v2
    assert view == {
        "profile": PROFILE,
        "checkpoint": engine.checkpoint,
        "execution": archive["execution"],
    }
    assert broker.calls == before
    corrupt_containers(view)
    assert engine.export_spot_v2() == archive
    assert engine.spot_execution_state_v2["execution"] == archive["execution"]


def test_entry_and_fill_ack_reads_keep_previous_head_and_precommit_facts():
    engine, broker, records = new_engine()
    witnessed = []

    def sink(raw):
        record = json.loads(raw)
        if record["kind"] in {"order_intent", "spot_fill_batch_v2"}:
            view = engine.spot_execution_state_v2
            witnessed.append((record, deepcopy(view)))
            assert view["checkpoint"]["sequence"] == record["sequence"] - 1
            assert view["checkpoint"]["sha256"] == record["previous_sha256"]
            assert view["execution"]["events"] == []
            if record["kind"] == "order_intent":
                assert view["execution"]["intents"] == []
                assert view["execution"]["cycle_baseline"] == {
                    "realized": "0",
                    "fees": "0",
                    "event_count": 0,
                }
            corrupt_containers(view)
        records.append(raw)

    engine._spot_batch._sink = sink
    batch(engine, broker, 16)
    engine.observe_spot_operational_v2()
    assert [r["kind"] for r, _ in witnessed] == ["order_intent", "spot_fill_batch_v2"]
    assert len(engine.spot_execution_state_v2["execution"]["events"]) == 16
    archive = engine.export_spot_v2()
    verify_spot_batch_archive(archive, engine.spot_batch_context, ArchiveHost(archive))


def test_active_broker_can_read_original_execution_facts():
    engine, broker, _ = new_engine()
    original = broker.reconcile_spot
    reads = []

    def reconcile(*args):
        reads.append(engine.spot_execution_state_v2)
        return original(*args)

    broker.reconcile_spot = reconcile
    engine.reconcile_spot_operational_v2()
    assert len(reads) == 1 and reads[0]["execution"]["session_id"] == "session"


@pytest.mark.parametrize("change", ["spot", "ledger", "cash", "checkpoint", "lock"])
def test_export_copy_hook_cannot_retarget_or_change_the_execution_view(change):
    engine, _, _ = new_engine()
    original_spot, owner = engine._spot, engine._spot_batch
    fired = []

    class Hook(str):
        def __deepcopy__(self, memo):
            if not fired:
                fired.append(True)
                if change == "spot":
                    engine._spot = copy(original_spot)
                elif change == "ledger":
                    original_spot.ledger = copy(original_spot.ledger)
                elif change == "cash":
                    original_spot.ledger.cash += Decimal(1)
                elif change == "checkpoint":
                    owner._sequence += 1
                else:
                    engine._spot_lock = RLock()
            return str(self)

    original_spot.last_report = replace(original_spot.last_report, revision=Hook("hook"))
    with pytest.raises(RuntimeError, match="changed Spot batch"):
        _ = engine.spot_execution_state_v2
    assert not fired and original_spot.persistence_failed and owner._failed
    with pytest.raises(RuntimeError, match="storage failed"):
        _ = engine.spot_execution_state_v2


def test_legacy_and_poisoned_engines_cannot_supply_batch_execution_view():
    legacy, _, _ = live()
    with pytest.raises(ValueError, match="batch profile"):
        _ = legacy.spot_execution_state_v2
    engine, _, _ = new_engine()
    engine._spot_storage_failed()
    with pytest.raises(RuntimeError, match="restore a fresh engine"):
        _ = engine.spot_execution_state_v2


def test_execution_view_is_not_full_restore_input():
    engine, _, _ = new_engine()
    view = engine.spot_execution_state_v2
    with pytest.raises((KeyError, ValueError)):
        verify_spot_batch_archive(view, engine.spot_batch_context, ArchiveHost(view))


@pytest.mark.parametrize("change", ["observation_hash", "capital"])
def test_execution_view_refuses_opaque_method_or_capital_before_invocation(change):
    engine, _, _ = new_engine()
    spot = engine._spot
    fired = []

    def mutate():
        fired.append(True)
        spot.last_report = replace(spot.last_report, revision="mutated")

    if change == "observation_hash":
        original = spot.observation_hash

        def altered(**kwargs):
            value = original(**kwargs)
            mutate()
            return value

        spot.observation_hash = altered
    else:

        class Capital:
            def __str__(self):
                mutate()
                return "1000"

        spot.ledger.capital = Capital()
    with pytest.raises(RuntimeError, match="changed Spot batch"):
        _ = engine.spot_execution_state_v2
    assert not fired and spot.persistence_failed


def test_execution_view_refuses_dto_inside_an_unprojected_native_field():
    engine, _, _ = new_engine()
    engine._spot.cycle_baseline["opaque_copy"] = SpotFee("BTC", "0.00001")
    with pytest.raises(RuntimeError, match="changed Spot batch"):
        _ = engine.spot_execution_state_v2
    assert engine._spot.persistence_failed


def test_execution_view_has_no_audit_callback_between_capture_and_final_join():
    script = textwrap.dedent("""
        import sys
        from dataclasses import replace
        from tests.engine.test_live_spot_batch import new_engine
        engine, _, _ = new_engine()
        spot = engine._spot
        active, calls = False, []
        def audit(event, args):
            if active and event == "builtins.id":
                calls.append(True)
                spot.last_report = replace(spot.last_report, revision="late-audit")
        sys.addaudithook(audit)
        before = spot.last_report.revision
        active = True
        view = engine.spot_execution_state_v2
        active = False
        assert calls == [], "execution DATA capture invoked audit callback"
        assert view["execution"]["last_report"]["revision"] == spot.last_report.revision == before
    """)
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("change", ["raw_dto", "capital", "method"])
def test_late_class_provenance_callback_cannot_change_previously_admitted_sources(change):
    script = textwrap.dedent("""
        import sys
        from dataclasses import replace
        from koval.engine.spot_contract import SpotFee
        from tests.engine.test_live_spot_batch import new_engine
        engine, _, _ = new_engine()
        spot = engine._spot
        active, injected, copied = False, [], []
        choice = INJECTION
        def audit(event, args):
            if not active:
                return
            if event == "object.__getattr__" and args[1] == "__code__" and not injected:
                frame = sys._getframe(1)
                while frame:
                    if frame.f_code.co_name == "_spot_json_classes_original":
                        injected.append(True)
                        if choice == "raw_dto":
                            spot.cycle_baseline["late_dto"] = SpotFee("BTC", "0.00001")
                        elif choice == "capital":
                            class Capital:
                                def __str__(self):
                                    copied.append("capital")
                                    spot.last_report = replace(spot.last_report, revision="mutated")
                                    return "1000"
                            spot.ledger.capital = Capital()
                        else:
                            original = spot.observation_hash
                            def altered(**kwargs):
                                result = original(**kwargs)
                                copied.append("method")
                                spot.last_report = replace(spot.last_report, revision="mutated")
                                return result
                            spot.observation_hash = altered
                        break
                    frame = frame.f_back
            elif event == "pickle.find_class":
                copied.append(args)
                spot.last_report = replace(spot.last_report, revision="late-pickle")
        sys.addaudithook(audit)
        active = True
        try:
            engine.spot_execution_state_v2
        except RuntimeError:
            pass
        else:
            raise AssertionError("late DTO was not refused")
        finally:
            active = False
        assert injected and not copied and spot.persistence_failed
    """)
    script = script.replace("INJECTION", repr(change))
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
