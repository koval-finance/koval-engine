"""Rebuild complete public archives through the original financial verifier."""

import json
from copy import deepcopy

import pytest

from koval.engine import spot_batch_observation as module
from koval.engine.live_feed import StopSignal
from koval.engine.run_identity import content_sha256
from koval.engine.spot_control import SpotPhasePending
from tests.engine.test_live_spot_batch import new_engine
from tests.engine.test_live_spot_phases import EntryFeed, combined
from tests.engine.test_spot_batch_observation import ArchiveHost
from tests.engine.test_spot_fill_batch import batch


def records_only(archive):
    return {key: deepcopy(value) for key, value in archive.items() if key != "execution"}


def filled():
    engine, broker, _ = new_engine()
    batch(engine, broker, 16)
    engine.observe_spot_operational_v2()
    return engine.export_spot_v2(), engine.spot_batch_context


def assert_original(archive, context):
    source = records_only(archive)
    result = module.reconstruct_spot_batch_archive(source, context, ArchiveHost(source))
    assert result == json.loads(json.dumps(archive))
    assert content_sha256(result) == content_sha256(archive)
    module.verify_spot_batch_archive(result, context, ArchiveHost(archive))
    result["execution"]["events"].clear()
    result["records"].clear()
    assert source == records_only(archive)


def test_reconstruction_keeps_original_fills_fee_assets_and_financial_state():
    assert_original(*filled())


@pytest.mark.parametrize("state", ["protected", "closed", "restored_complete", "restored_prefix"])
def test_reconstruction_keeps_protection_terminal_and_original_restore_segments(state):
    engine, broker, host, _ = combined()
    with pytest.raises(SpotPhasePending):
        engine.run(EntryFeed(), StopSignal())
    engine.observe_spot_operational_v2()
    assert engine.spot_account["protection"] is not None
    if state == "closed":
        host.by_phase["pre_close"] = "funded"
        with pytest.raises(SpotPhasePending, match="exit_observation"):
            engine.close_spot_operational_v2()
        engine.observe_spot_operational_v2()
        engine.finish_spot_operational_v2(disposition="closed_flat", evidence_hash="proof")
    elif state.startswith("restored"):
        source = engine.export_spot_v2()
        if state == "restored_prefix":
            source = records_only(source)
        restored, venue, _, _ = combined(reconcile=False)
        venue.last_report = deepcopy(broker.last_report)
        if state == "restored_prefix":
            restored.restore_spot_prefix_v2(source)
        else:
            restored.restore_spot_v2(source)
        engine = restored
    assert_original(engine.export_spot_v2(), engine.spot_batch_context)


@pytest.mark.parametrize("defect", ["final_state", "head", "context", "execution", "extra"])
def test_reconstruction_refuses_invalid_complete_input_before_host_ack(defect):
    archive, context = filled()
    source = records_only(archive)
    if defect == "final_state":
        source["records"].pop()
    elif defect == "head":
        source["checkpoint"]["sha256"] = "0" * 64
    elif defect == "context":
        context["session_id"] = "foreign"
    else:
        source[defect] = {}

    class Host:
        def verify_spot_restore(self, _):
            pytest.fail("invalid input must not reach the authoritative host")

    with pytest.raises(ValueError):
        module.reconstruct_spot_batch_archive(source, context, Host())


def test_reconstruction_requires_exact_independent_host_ack():
    archive, context = filled()
    source = records_only(archive)
    with pytest.raises(ValueError):
        module.reconstruct_spot_batch_archive(source, context, ArchiveHost(archive))


def test_reconstruction_captures_input_and_detaches_host_callback_argument():
    archive, context = filled()
    source = records_only(archive)
    original = deepcopy(archive)
    expected = content_sha256(source)

    class Host:
        def verify_spot_restore(self, value):
            assert content_sha256(value) == expected
            source["records"].clear()
            context.clear()
            value["records"].clear()
            return expected

    assert module.reconstruct_spot_batch_archive(source, context, Host()) == json.loads(
        json.dumps(original)
    )


def test_reconstruction_rejects_opaque_input_before_copy_hooks():
    archive, context = filled()
    source, calls = records_only(archive), []

    class Opaque(str):
        def __deepcopy__(self, memo):
            calls.append(True)
            return str(self)

    source["profile"] = Opaque(source["profile"])
    with pytest.raises(ValueError, match="native"):
        module.reconstruct_spot_batch_archive(source, context, ArchiveHost(archive))
    assert calls == []
