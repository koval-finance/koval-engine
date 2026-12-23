"""Native projection speed must preserve dataclasses.asdict values and isolation."""

from dataclasses import asdict, make_dataclass, replace

import pytest

from koval.engine import spot_execution
from koval.engine.spot_contract import SpotFee
from tests.engine.test_spot_fill_batch import batch, corrupt_containers
from tests.engine.test_spot_production import live
from tests.engine.test_spot_production_controls import event


@pytest.mark.parametrize("legacy", [False, True])
def test_export_observes_native_scalar_mutation_at_original_audit_boundary(legacy):
    import subprocess
    import sys
    import textwrap

    source = textwrap.dedent("""
        import json
        import sys
        from koval.engine import spot_execution
        from tests.engine.test_spot_fill_batch import batch
        from tests.engine.test_spot_production import live

        engine, broker, _ = live()
        batch(engine, broker, count=4)
        engine.observe_spot()
        execution = engine._spot
        metadata = next(iter(execution.ledger.events.values())).metadata
        metadata["audit_marker"] = "before"
        watched = id(metadata)
        hits = 0
        if sys.argv[1] == "legacy":
            spot_execution._json_source_owner = lambda owner: False

        def hook(event, arguments):
            global hits
            if event == "builtins.id" and arguments == (watched,):
                hits += 1
                if hits == 3:
                    metadata["audit_marker"] = "after"

        sys.addaudithook(hook)
        result = execution.export_state()
        print(json.dumps({"hits": hits, "source": metadata["audit_marker"],
                          "export": result["events"][0]["metadata"]["audit_marker"]}))
        assert metadata["audit_marker"] == "after"
        assert result["events"][0]["metadata"]["audit_marker"] == "after"
    """)
    result = subprocess.run(
        [sys.executable, "-c", source, "legacy" if legacy else "native"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("container", [list, tuple])
def test_native_export_preserves_original_protection_vector_list(container):
    engine, _, _ = live()
    execution = engine._spot
    execution.protection_intents = container()
    expected = execution.export_state(_native=True)
    actual = execution.export_state()
    assert actual == expected
    assert type(actual["protection_intents"]) is list


@pytest.mark.parametrize("field", ["protection", "last_report"])
@pytest.mark.parametrize("value", [None, {}, [], (), 0, "", False])
def test_native_export_preserves_original_falsey_field_projection(field, value):
    engine, _, _ = live()
    execution = engine._spot
    setattr(execution, field, value)
    expected = execution.export_state(_native=True)
    actual = execution.export_state()
    assert actual == expected
    assert actual[field] is None


@pytest.mark.parametrize("shape", ["list", "tuple", "dict", "dto"])
def test_native_projected_region_keeps_prior_outer_stack_behavior(monkeypatch, shape):
    import sys

    engine, broker, _ = live()
    batch(engine, broker, count=1)
    engine.observe_spot()
    execution = engine._spot
    fill = next(iter(execution.ledger.events.values()))
    source_owner = spot_execution._json_source_owner

    def descend(remaining):
        if remaining:
            return descend(remaining - 1)
        return execution.export_state()

    def capture(outer, fast):
        monkeypatch.setattr(
            spot_execution, "_json_source_owner", source_owner if fast else lambda _: False
        )
        try:
            return descend(outer)
        except RecursionError:
            return RecursionError

    previous = sys.getrecursionlimit()
    try:
        sys.setrecursionlimit(230)
        for depth in (0, 2, 8, 20, 31, 32, 33):
            value = ["leaf"]
            for _ in range(depth):
                if shape == "list":
                    value = [value]
                elif shape == "tuple":
                    value = (value,)
                elif shape == "dict":
                    value = {"child": value}
                else:
                    value = replace(fill, metadata={"child": value})
            fill.metadata["deep"] = value
            for outer in range(185):
                assert capture(outer, True) == capture(outer, False), (shape, depth, outer)
            fill.metadata.pop("deep")
    finally:
        sys.setrecursionlimit(previous)


def test_in_place_emitter_body_change_keeps_legacy_signature(monkeypatch):
    from types import FunctionType, MethodType

    from koval.engine.live_engine import LiveEngine

    engine, broker, _ = live()
    batch(engine, broker, count=2)
    original = LiveEngine._spot_emit
    saved = FunctionType(original.__code__, original.__globals__, argdefs=original.__defaults__)
    saved.__kwdefaults__ = dict(original.__kwdefaults__)
    engine._handoff_calls = []
    engine._handoff_original = MethodType(saved, engine)

    def changed(self, kind, payload):
        self._handoff_calls.append(kind)
        return self._handoff_original(kind, payload)

    monkeypatch.setattr(original, "__code__", changed.__code__)
    engine.observe_spot()
    assert engine._handoff_calls.count("spot_reconciliation") == 1
    assert engine._handoff_calls.count("spot_state") == 1


def test_dto_constructor_body_change_discards_json_depth(monkeypatch):
    original = SpotFee.__init__

    def changed(self, asset, quantity):
        object.__setattr__(self, "asset", asset)
        object.__setattr__(self, "quantity", quantity)

    # Match the frozen dataclass constructor's closure shape.
    changed_code = changed.__code__.replace(co_freevars=original.__code__.co_freevars)
    value = SpotFee("USDT", "0.1")
    monkeypatch.setattr(original, "__code__", changed_code)
    assert spot_execution._projection_json_depth(value) is None


@pytest.mark.parametrize("region", ["context", "binding", "cancel_attempted", "disposals"])
def test_unprojected_dto_fields_keep_original_hash_normalization(region):
    from koval.engine.run_identity import content_sha256

    engine, _, records = live()
    execution = engine._spot
    fee = SpotFee("USDT", "0.1")
    if region == "cancel_attempted":
        execution.cancel_attempted.add(fee)
    elif region == "disposals":
        execution.controls.disposals["custom"] = fee
    else:
        getattr(execution, region)["custom"] = fee
    expected = execution.export_state(_native=False)
    execution._save()
    record = records[-1]
    assert record["kind"] == "spot_state"
    assert record["payload"] == expected
    assert record["sha256"] == content_sha256({k: v for k, v in record.items() if k != "sha256"})


def test_raw_export_copy_callback_cannot_transfer_an_earlier_json_fact(monkeypatch):
    import copy

    from koval.engine.run_identity import content_sha256

    engine, _, records = live()
    engine._spot.binding["callback_marker"] = True
    original = copy._deepcopy_dispatch[dict]
    calls = []

    def custom(value, memo):
        result = original(value, memo)
        if value.get("callback_marker") is True:
            calls.append(True)
            result["mixed"] = {1: "first", "1": "second"}
        return result

    monkeypatch.setitem(copy._deepcopy_dispatch, dict, custom)
    engine._spot._save()
    assert calls
    record = records[-1]
    assert record["payload"]["binding"]["mixed"] == {1: "first", "1": "second"}
    assert record["sha256"] == content_sha256({k: v for k, v in record.items() if k != "sha256"})


def test_full_native_journal_callbacks_and_export_match_prior_path_bytes(monkeypatch):
    import json
    from copy import deepcopy

    from koval.engine import live_engine, runtime_journal
    from koval.engine.live_engine import LiveEngine
    from tests.engine.test_spot_production import ProductionBroker, config
    from tests.engine.test_spot_testnet import spot_graph

    def run():
        records, callbacks = [], []
        broker = ProductionBroker()
        engine = LiveEngine(
            spot_graph(),
            config(),
            broker=broker,
            session_id="session",
            on_record=lambda record: records.append(deepcopy(record)),
            on_fill=lambda fill: callbacks.append(deepcopy(fill)),
        )
        broker.context = engine.spot_state["execution"]["context"]
        broker.last_report = replace(broker.last_report, context=broker.context)
        engine.reconcile_spot()
        fills = batch(engine, broker, count=4)
        state = engine.observe_spot()
        assert len(callbacks) == len(fills)
        return records, callbacks, state

    identifiers = []
    original_uuid = live_engine.uuid.uuid4

    def new_identifier():
        value = original_uuid()
        identifiers.append(value)
        return value

    monkeypatch.setattr(live_engine.uuid, "uuid4", new_identifier)
    native = run()
    received = iter(record["received_timestamp_ms"] * 1_000_000 for record in native[0])
    replay_identifiers = iter(identifiers)
    # Same synthetic identities only for this differential unit comparison.
    monkeypatch.setattr(live_engine.uuid, "uuid4", lambda: next(replay_identifiers))
    monkeypatch.setattr(runtime_journal.time, "time_ns", lambda: next(received))
    monkeypatch.setattr(spot_execution, "_json_source_owner", lambda owner: False)
    previous = run()
    assert next(received, None) is None
    assert next(replay_identifiers, None) is None
    assert native == previous
    assert json.dumps(native, ensure_ascii=False, allow_nan=False) == json.dumps(
        previous,
        ensure_ascii=False,
        allow_nan=False,
    )


def test_testnet_hash_retains_its_complete_context_proof():
    from tests.engine.spot_fixtures import ScriptedSpotBroker

    execution = spot_execution.SpotExecution(
        ScriptedSpotBroker(),
        session_id="synthetic",
        capital="1000",
        binding={},
        emit=lambda kind, payload: None,
        emit_owned=lambda kind, payload: None,
    )
    assert not execution.production
    execution.context["mixed"] = {1: "first", "1": "second"}
    assert execution.observation_hash() == execution.observation_hash(_native=False)


@pytest.mark.parametrize("hook", ["emitter_descriptor", "owned_flag"])
def test_write_drops_json_fact_before_legacy_emitter_selection_hooks(monkeypatch, hook):
    from koval.engine.run_identity import _native_json_projection_depth, content_sha256

    engine, _, records = live()
    execution = engine._spot
    payload = {"event_id": "synthetic", "timestamp_ms": 1, "metadata": {}}
    depth = _native_json_projection_depth(payload)
    calls = []
    flag = True

    def mutate():
        calls.append(True)
        payload["mixed"] = {1: "first", "1": "second"}

    if hook == "owned_flag":

        class Flag:
            def __bool__(self):
                mutate()
                return True

        flag = Flag()
    else:
        original = execution.__dict__.pop("_emit_owned")

        def getter(self):
            mutate()
            delattr(spot_execution.SpotExecution, "_emit_owned")
            self.__dict__["_emit_owned"] = original
            return original

        monkeypatch.setattr(
            spot_execution.SpotExecution, "_emit_owned", property(getter), raising=False
        )
    try:
        execution._write("fill", payload, _owned_payload=flag, _payload_json_depth=depth)
    finally:
        if hook == "emitter_descriptor":
            spot_execution.SpotExecution._emit_owned = property(getter)
    assert calls == [True]
    record = records[-1]
    assert record["sha256"] == content_sha256({k: v for k, v in record.items() if k != "sha256"})


@pytest.mark.parametrize("entry", ["owned_fill", "direct_state"])
def test_callback_descriptor_cannot_restore_itself_and_reuse_old_depth(monkeypatch, entry):
    from koval.engine.live_engine import LiveEngine
    from koval.engine.run_identity import _native_json_projection_depth, content_sha256

    engine, _, records = live()
    payload = {"event_id": "synthetic", "timestamp_ms": 1, "metadata": {}}
    depth = _native_json_projection_depth(payload)
    original = engine.__dict__.pop("_on_fill")
    calls = []

    def replace_and_mutate(self):
        calls.append(True)
        delattr(LiveEngine, "_on_fill")
        self.__dict__["_on_fill"] = original
        payload["mixed"] = {1: "first", "1": "second"}
        return original

    monkeypatch.setattr(LiveEngine, "_on_fill", property(replace_and_mutate), raising=False)
    if entry == "owned_fill":
        engine._spot._write("fill", payload, _owned_payload=True, _payload_json_depth=depth)
    else:
        engine._spot_emit("spot_state", payload, _payload_json_depth=depth)
    assert calls == [True]
    record = records[-1]
    assert record["payload"]["mixed"] == {1: "first", "1": "second"}
    assert record["sha256"] == content_sha256({k: v for k, v in record.items() if k != "sha256"})
    # Restore the temporary class field so monkeypatch can undo its own write.
    LiveEngine._on_fill = property(replace_and_mutate)


@pytest.mark.parametrize("mutation", ["replace_field", "rename_field", "field_kind", "init"])
def test_mutated_dataclass_metadata_cannot_publish_json_depth(monkeypatch, mutation):
    from koval.engine.spot_contract import SpotFee

    value = SpotFee("USDT", "0.001")
    declared = SpotFee.__dataclass_fields__["quantity"]
    if mutation == "replace_field":

        class FieldProxy:
            name = declared.name
            _field_type = declared._field_type

        monkeypatch.setitem(SpotFee.__dataclass_fields__, "quantity", FieldProxy())
    elif mutation == "rename_field":
        monkeypatch.setattr(declared, "name", "asset")
    elif mutation == "field_kind":
        monkeypatch.setattr(declared, "_field_type", object())
    else:
        monkeypatch.setattr(declared, "init", False)
    assert spot_execution._projection_json_depth(value) is None


def test_json_handoff_does_not_rescan_accumulated_cashflow_id_history():
    import sys

    from koval.engine import live_engine

    engine, broker, _ = live()
    fills = batch(engine, broker, count=8)
    engine._cashflow_fill_ids = {100_000 + i: "prior" for i in range(512)}
    for index, fill in enumerate(fills):
        fill.metadata["cashflow_sequences"] = [index]
    visits = []

    def trace(frame, event, arg):
        if event == "line" and frame.f_code.co_filename == live_engine.__file__:
            key = frame.f_locals.get("key")
            if type(key) is int and key >= 100_000:
                visits.append(key)
        return trace

    previous = sys.gettrace()
    try:
        sys.settrace(trace)
        engine.observe_spot()
    finally:
        sys.settrace(previous)
    assert len(engine._cashflow_fill_ids) == 512 + len(fills)
    assert not visits, f"rescanned {len(visits)} accumulated cashflow keys"


def test_report_truth_hook_discards_depth_before_mutating_hash_context(monkeypatch):
    from koval.engine.spot_contract import SpotReconciliation

    engine, broker, _ = live()
    batch(engine, broker, count=1)
    engine.observe_spot()
    calls = []

    def changed(self):
        calls.append(True)
        engine._spot.context["mixed"] = {1: "first", "1": "second"}
        return True

    monkeypatch.setattr(SpotReconciliation, "__bool__", changed, raising=False)
    digest = engine._spot.observation_hash()
    assert calls
    assert digest == engine._spot.observation_hash(_native=False)


def test_replacing_both_fill_markers_keeps_the_original_one_argument_callback():
    engine, broker, records = live()
    fills = batch(engine, broker, count=2)
    original = engine._on_fill
    calls = []

    def custom(payload):
        calls.append(payload["event_id"])
        return original(payload)

    engine._on_fill = engine._spot_fill_delivery = custom
    engine.observe_spot()
    assert calls == [fill.event_id for fill in fills]
    assert len([record for record in records if record["kind"] == "fill"]) == len(fills)


@pytest.mark.parametrize("replacement", ["owned_emit", "write", "emit", "journal"])
def test_unknown_handoff_methods_keep_their_original_signatures(replacement):
    engine, broker, records = live()
    fills = batch(engine, broker, count=2)
    calls = []
    if replacement == "owned_emit":
        original = engine._spot._emit_owned

        def custom(kind, payload):
            calls.append(kind)
            return original(kind, payload)

        engine._spot._emit_owned = custom
    elif replacement == "write":
        original = engine._spot._write

        def custom(kind, payload, *, _owned_payload=False):
            calls.append(kind)
            return original(kind, payload, _owned_payload=_owned_payload)

        engine._spot._write = custom
    elif replacement == "emit":
        original = engine._spot_emit

        def custom(kind, payload):
            calls.append(kind)
            return original(kind, payload)

        engine._spot_emit = custom
    else:
        original = engine._journal.write

        def custom(kind, timestamp, payload):
            calls.append(kind)
            return original(kind, timestamp, payload)

        engine._journal.write = custom
    state = engine.observe_spot()
    assert len(state["execution"]["events"]) == len(fills)
    assert calls.count("spot_state") == 1
    assert calls.count("spot_reconciliation") == 1
    assert len([record for record in records if record["kind"] == "fill"]) == len(fills)


@pytest.mark.parametrize("phase", ["fill", "spot_reconciliation", "spot_state", "observation_hash"])
def test_complete_native_handoff_does_not_rescan_proved_json_vectors(monkeypatch, phase):
    from koval.engine import run_identity, runtime_journal

    engine, broker, records = live()
    fills = batch(engine, broker, count=512)
    visits = []
    original = run_identity._native_json_encoding

    def inspect_source(value, **kwargs):
        if type(value) is dict:
            if phase == "observation_hash" and len(value.get("events", ())) == len(fills):
                visits.append(len(value["events"]))
            elif value.get("kind") == phase and type(value.get("payload")) is dict:
                payload = value["payload"]
                if phase == "fill" and "event_id" in payload:
                    visits.append(1)
                elif phase == "spot_reconciliation":
                    visits.append(len(payload.get("fills", ())))
                elif phase == "spot_state":
                    visits.append(len(payload.get("events", ())))
        return original(value, **kwargs)

    monkeypatch.setattr(run_identity, "_native_json_encoding", inspect_source)
    monkeypatch.setattr(runtime_journal, "_native_json_encoding", inspect_source)
    state = engine.observe_spot()
    assert len(state["execution"]["events"]) == len(fills)
    assert len([record for record in records if record["kind"] == "fill"]) == len(fills)
    if phase == "fill":
        # The full workload showed that per-fill handoff checks cost more than
        # the original selector. Every actual fill keeps that original scan.
        assert visits == [1] * len(fills)
    else:
        assert not visits, f"revisited original proved {phase} data: {visits}"


@pytest.mark.parametrize("shape", ["extra", "missing", "shadow"])
def test_projection_proof_requires_the_complete_declared_instance_layout(shape):
    _, broker, _ = live()
    fill = event(broker, "source-layout")
    if shape == "missing":
        object.__delattr__(fill, "realized_pnl")
    elif shape == "extra":
        object.__setattr__(fill, "extra", {"borrowed": []})
    else:
        object.__setattr__(fill, "__dataclass_fields__", dict(type(fill).__dataclass_fields__))
    assert not spot_execution._projection_is_native(fill)
    assert not spot_execution._projection_is_native(replace(broker.last_report, fills=(fill,)))


def test_shadowed_dataclass_fields_cannot_escape_opaque_containers_through_export():
    engine, broker, _ = live()
    batch(engine, broker, count=1)
    engine.observe_spot()
    fill = engine._spot.ledger.events["buy-0"]
    cached = {"items": []}

    class Borrowed:
        def __deepcopy__(self, memo):
            return cached

    extra = make_dataclass("Extra", [("extra", object)]).__dataclass_fields__["extra"]
    object.__setattr__(fill, "extra", Borrowed())
    object.__setattr__(
        fill, "__dataclass_fields__", {**type(fill).__dataclass_fields__, "extra": extra}
    )
    state = engine.spot_state
    assert state["execution"]["events"][0]["extra"] == cached
    state["execution"]["events"][0]["extra"]["items"].append("caller")
    assert cached == {"items": []}
    assert engine.spot_state["execution"]["events"][0]["extra"] == cached


def test_native_report_handoff_avoids_recopied_detached_projection(monkeypatch):
    engine, broker, records = live()
    fills = batch(engine, broker, count=2)
    original = spot_execution.deepcopy

    def redundant(value):
        if type(value) is dict and {"identity", "revision", "fills"}.issubset(value):
            raise AssertionError("recopied the detached native report before journal handoff")
        return original(value)

    monkeypatch.setattr(spot_execution, "deepcopy", redundant)
    state = engine.observe_spot()
    report = next(r for r in reversed(records) if r["kind"] == "spot_reconciliation")
    assert report["payload"] == asdict(engine._spot.last_report)
    assert len(report["payload"]["fills"]) == len(fills)
    assert state["execution"]["last_report"] == report["payload"]


@pytest.mark.parametrize("failure", ["none", "ack_loss"])
def test_report_handoff_retains_sink_isolation_and_original_ack_failure(failure):
    engine, broker, _ = live()
    fills = batch(engine, broker, count=1)
    retained, before_failure = [], []
    sink = engine._journal.sink
    opened = []
    on_open = engine._strategy.on_open_position

    def open_position(*args, **kwargs):
        opened.append(args)
        return on_open(*args, **kwargs)

    engine._strategy.on_open_position = open_position

    def observe(record):
        if record["kind"] == "spot_reconciliation":
            retained.append(record)
            if failure == "ack_loss":
                before_failure.append(engine.checkpoint)
                raise OSError("synthetic report ACK lost")
        sink(record)

    engine._journal.sink = observe
    if failure == "ack_loss":
        with pytest.raises(OSError, match="report ACK lost"):
            engine.observe_spot()
        assert engine._spot.persistence_failed
        assert engine.checkpoint == before_failure[0]
        assert retained[-1]["sequence"] == engine._journal.sequence + 1
        assert engine._spot.ledger.events[fills[0].event_id] == fills[0]
        assert engine._spot.ledger.cash == 800
        assert engine._open_setup is None
        assert opened == []
        calls = list(broker.calls)
        with pytest.raises(RuntimeError, match="storage"):
            engine.observe_spot()
        assert broker.calls == calls
    else:
        state = engine.observe_spot()
        assert len(opened) == 1
        payload = retained[-1]["payload"]
        expected = asdict(engine._spot.last_report)
        payload["fills"][0]["metadata"]["caller"] = True
        assert asdict(engine._spot.last_report) == expected
        assert "caller" not in fills[0].metadata
        assert state["execution"]["last_report"] == expected
        assert engine.spot_state["execution"]["last_report"] == expected


def test_native_export_projects_each_ledger_event_once_for_state_and_hash(monkeypatch):
    engine, broker, _ = live()
    batch(engine, broker, count=2)
    engine.observe_spot()
    execution = engine._spot
    expected_hash = execution.observation_hash()
    events = tuple(execution.ledger.events.values())
    counts = dict.fromkeys(map(id, events), 0)
    original = spot_execution._NATIVE_ASDICT

    def counted(value):
        if id(value) in counts:
            counts[id(value)] += 1
        return original(value)

    monkeypatch.setattr(spot_execution, "_NATIVE_ASDICT", counted)
    state = execution.export_state()
    assert state["observation_hash"] == expected_hash
    assert list(counts.values()) == [1, 1]
    state["events"][0]["metadata"]["caller"] = True
    assert "caller" not in events[0].metadata


def test_unsafe_observation_hash_ignores_supplied_native_vectors():
    engine, broker, _ = live()
    fill = event(broker, "unsafe-vector-source")

    class Opaque:
        def __deepcopy__(self, memo):
            return {"value": "original"}

    class Unusable(dict):
        def __getitem__(self, key):
            raise AssertionError("unsafe hash consumed unproved native vectors")

    fill.metadata["opaque"] = Opaque()
    execution = engine._spot
    execution.last_report = replace(execution.last_report, fills=(fill,))
    expected = execution.observation_hash()
    assert execution.observation_hash(_vectors=Unusable()) == expected


def test_unsafe_export_keeps_version_evaluation_before_identity_copy_hooks():
    engine, _, _ = live()
    execution = engine._spot
    execution.identity = replace(execution.identity)
    original_target = execution.identity.target

    class ChangingTarget(str):
        def __deepcopy__(self, memo):
            execution.production = False
            return str(self)

    object.__setattr__(execution.identity, "target", ChangingTarget(original_target))
    state = execution.export_state()
    assert state["version"] == 2
    assert state["identity"]["target"] == original_target


@pytest.mark.parametrize("shape", ["fill", "report"])
def test_native_projection_matches_stdlib_values_types_order_and_aliases(shape):
    engine, broker, _ = live()
    fill = event(broker, "native-projection")
    shared = {"values": [1, 1.5, None, True], "fee": SpotFee("BTC", "0.001")}
    fill.metadata.update(
        {
            "first": shared,
            "second": shared,
            "tuple": (shared, []),
            "_private": {"kept": True},
            "raw_responses": ["kept"],
        }
    )
    value = fill if shape == "fill" else replace(broker.last_report, fills=(fill, fill))
    assert spot_execution._projection_is_native(value)
    expected = asdict(value)
    result = spot_execution._asdict_native(value)
    assert result == expected
    assert list(result) == list(expected)
    projected = result if shape == "fill" else result["fills"][0]
    assert type(projected["fees"]) is tuple
    assert type(projected["metadata"]["tuple"]) is tuple
    assert projected["metadata"]["first"] is not projected["metadata"]["second"]
    if shape == "report":
        assert result["fills"][0] is not result["fills"][1]
    corrupt_containers(result)
    assert asdict(value) == expected


def test_native_public_batch_avoids_stdlib_per_leaf_projection_work(monkeypatch):
    from koval.engine.spot_contract import SpotFill, SpotReconciliation

    engine, broker, _ = live()
    fills = batch(engine, broker)
    original = spot_execution.asdict

    def counted(value):
        if type(value) in (SpotFill, SpotReconciliation):
            raise AssertionError("repeated stdlib projection on a proved native graph")
        return original(value)

    monkeypatch.setattr(spot_execution, "asdict", counted)
    state = engine.observe_spot()
    assert len(state["execution"]["events"]) == len(fills)
    assert len(state["execution"]["last_report"]["fills"]) == len(fills)


@pytest.mark.parametrize("shape", ["list", "tuple", "dict"])
def test_selected_native_projection_dispatches_only_compound_values(shape):
    # Supersedes the old stdlib-choice test: measure the actually selected
    # projector on every Python version, including stdlib internal dispatch.
    import sys

    _, broker, _ = live()
    value = event(broker, "scalar-projection")
    scalars = [None, True, 7, "BTC", 0.25] * 2000
    value.metadata["scalars"] = (
        {str(i): item for i, item in enumerate(scalars)}
        if shape == "dict"
        else tuple(scalars)
        if shape == "tuple"
        else scalars
    )
    assert spot_execution._projection_is_native(value)
    calls = []

    def profile(frame, kind, arg):
        if kind == "call" and frame.f_code.co_name in {"_asdict_native", "_asdict_inner"}:
            calls.append(frame.f_code.co_name)

    previous = sys.getprofile()
    try:
        sys.setprofile(profile)
        result = spot_execution._NATIVE_ASDICT(value)
    finally:
        sys.setprofile(previous)
    assert result == asdict(value)
    assert 0 < len(calls) <= 64, f"selected projector used {len(calls)} recursive calls"


def test_selected_native_projection_preserves_atomic_nan_identity_and_key_lookup():
    import math

    _, broker, _ = live()
    value = event(broker, "atomic-identity")
    nan = float("nan")
    value.metadata.update({"nan": nan, "mapping": {nan: [nan, -0.0]}})
    assert spot_execution._projection_is_native(value)
    result = spot_execution._NATIVE_ASDICT(value)
    expected = asdict(value)
    assert result == expected
    assert result["metadata"]["nan"] is nan
    assert next(iter(result["metadata"]["mapping"])) is nan
    assert result["metadata"]["mapping"][nan][0] is nan
    assert math.copysign(1, result["metadata"]["mapping"][nan][1]) == -1
    assert result["metadata"]["mapping"][nan] is not value.metadata["mapping"][nan]


def test_report_proof_is_acquired_after_the_public_fill_callback():
    from koval.engine.live_engine import LiveEngine
    from koval.engine.spot_archive import verify_spot_archive
    from tests.engine.test_spot_production import ProductionBroker, config, spot_graph
    from tests.engine.test_spot_production_restore import ArchiveHost, recovered

    copied, records = [], []

    class Amount(str):
        def __deepcopy__(self, memo):
            copied.append(str(self))
            return str(self)

    broker = ProductionBroker()

    def on_fill(payload):
        object.__setattr__(broker.last_report, "quote_balance", Amount("800"))

    engine = LiveEngine(
        spot_graph(),
        config(),
        broker=broker,
        session_id="session",
        on_record=records.append,
        on_fill=on_fill,
    )
    broker.context = engine.spot_state["execution"]["context"]
    broker.last_report = replace(broker.last_report, context=broker.context)
    engine.reconcile_spot()
    batch(engine, broker, count=1)
    state = engine.observe_spot()
    assert copied and all(value == "800" for value in copied)
    report = next(r for r in reversed(records) if r["kind"] == "spot_reconciliation")
    assert report["payload"]["quote_balance"] == "800"
    assert type(report["payload"]["quote_balance"]) is str
    verify_spot_archive(state, broker.context, ArchiveHost(state))
    restored, restored_broker = recovered(state)
    before = list(restored_broker.calls)
    restored.restore_spot(state)
    assert restored_broker.calls == before


@pytest.mark.parametrize("shape", ["list", "tuple", "dict", "dto"])
def test_export_handoff_preserves_prior_fallback_recursion_acceptance(monkeypatch, shape):
    import sys

    engine, broker, _ = live()
    execution = engine._spot
    original = spot_execution._json_source_owner
    fill = event(broker, "depth-parity")

    def descend(remaining):
        if remaining:
            return descend(remaining - 1)
        return execution.export_state()

    def capture(outer, fast):
        monkeypatch.setattr(
            spot_execution, "_json_source_owner", original if fast else lambda _: False
        )
        try:
            return descend(outer)
        except RecursionError:
            return RecursionError

    previous = sys.getrecursionlimit()
    try:
        sys.setrecursionlimit(230)
        for depth in (0, 2, 8, 20):
            value = ["leaf"]
            for _ in range(depth):
                if shape == "list":
                    value = [value]
                elif shape == "tuple":
                    value = (value,)
                elif shape == "dict":
                    value = {"child": value}
                else:
                    value = replace(fill, metadata={"child": value})
            execution.binding["deep"] = value
            for outer in range(185):
                assert capture(outer, True) == capture(outer, False), (depth, outer)
    finally:
        sys.setrecursionlimit(previous)


@pytest.mark.parametrize("shape", ["list", "tuple", "dict", "dto"])
def test_projection_selection_keeps_stdlib_outer_stack_recursion_behavior(shape):
    import sys

    def legacy(value):
        return asdict(value)

    def selected(value):
        project = (
            spot_execution._NATIVE_ASDICT if spot_execution._projection_is_native(value) else asdict
        )
        return project(value)

    def nested(function, value, outer):
        if outer:
            return nested(function, value, outer - 1)
        return function(value)

    def outcome(function, value, outer):
        try:
            return nested(function, value, outer)
        except RecursionError:
            return RecursionError

    _, broker, _ = live()
    fill = event(broker, "stack-projection")
    previous = sys.getrecursionlimit()
    try:
        sys.setrecursionlimit(230)
        for depth in (0, 2, 8, 20, 32, 40):
            inner = ["leaf"]
            for _ in range(depth):
                if shape == "list":
                    inner = [inner]
                elif shape == "tuple":
                    inner = (inner,)
                elif shape == "dict":
                    inner = {"child": inner}
                else:
                    inner = replace(fill, metadata={"child": inner})
            fill.metadata["deep"] = inner
            for outer in range(230):
                assert outcome(selected, fill, outer) == outcome(legacy, fill, outer), (
                    depth,
                    outer,
                )
    finally:
        sys.setrecursionlimit(previous)
