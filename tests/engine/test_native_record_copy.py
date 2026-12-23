"""Faster native copies keep values, types, mutable aliases and ACK boundaries."""

import math
import sys
from copy import deepcopy
from decimal import Decimal

import pytest

from koval.engine import run_identity, runtime_journal


@pytest.mark.parametrize("missing", ["_deepcopy_atomic", "_deepcopy_dispatch"])
def test_unknown_private_copy_layout_declines_handoff_without_breaking_import(monkeypatch, missing):
    import copy
    import importlib.util

    monkeypatch.delattr(copy, missing)
    spec = importlib.util.spec_from_file_location("native_layout_probe", run_identity.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    assert not module._native_deepcopy_is_source(copy.deepcopy)


@pytest.mark.parametrize("key", [1, True, None, ("tuple",)])
def test_native_json_projection_proof_is_stronger_than_copy_proof(key):
    value = {"nested": {key: "original"}}
    assert run_identity._native_copy_projection(value, finite=True)
    assert not run_identity._native_copy_projection(value, finite=True, json_keys=True)


def test_native_json_projection_keeps_complete_dto_layout_and_finite_leaf_proof():
    from dataclasses import replace

    from koval.engine.spot_contract import SpotFill
    from tests.engine.test_spot_production import live
    from tests.engine.test_spot_production_controls import event

    _, broker, _ = live()
    fill = replace(event(broker, "json-source"), fees=())

    def prove(value):
        return run_identity._native_copy_projection(
            value, record_types=(SpotFill,), finite=True, json_keys=True
        )

    assert prove(fill)
    fill.metadata["nested"] = {"amount": float("inf")}
    assert not prove(fill)
    fill.metadata.pop("nested")
    object.__setattr__(fill, "extra", "unknown layout")
    assert not prove(fill)


def test_native_json_projection_rejects_opaque_keys_without_hooks():
    calls = []

    class Key(str):
        def __str__(self):
            calls.append("str")
            return super().__str__()

    value = {Key("key"): "original"}
    assert not run_identity._native_copy_projection(value, finite=True, json_keys=True)
    assert calls == []


@pytest.mark.parametrize(
    "value,depth",
    [(None, -1), (7, -1), ([], 0), ([1], 0), ({"x": []}, 1), ([{"x": ([],)}], 3)],
)
def test_native_json_source_depth_matches_projected_containers(value, depth):
    assert run_identity._native_json_projection_depth(value) == depth


def test_native_json_depth_covers_dto_fields_aliases_and_complete_source():
    from dataclasses import asdict, replace

    from koval.engine.spot_contract import SpotFill
    from tests.engine.test_spot_production import live
    from tests.engine.test_spot_production_controls import event

    _, broker, _ = live()
    fill = replace(event(broker, "source-depth"), fees=())
    shared = {"nested": [["original"]]}
    fill.metadata.update(first=shared, second=shared)
    projected = asdict(fill)

    def container_depth(value):
        if type(value) not in (dict, list, tuple):
            return -1
        children = value.values() if type(value) is dict else value
        return 1 + max((container_depth(child) for child in children), default=-1)

    assert run_identity._native_json_projection_depth(
        fill, record_types=(SpotFill,)
    ) == container_depth(projected)
    shared["bad"] = {1: "not a JSON string key"}
    assert run_identity._native_json_projection_depth(fill, record_types=(SpotFill,)) is None


@pytest.mark.parametrize("depth", [-1, 0, 1, 5, 32, 33])
def test_json_depth_witness_has_original_selector_depth_boundary(depth):
    value = run_identity._native_json_depth_witness(depth)
    actual = -1
    while type(value) is list:
        actual += 1
        assert len(value) <= 1
        value = value[0] if value else None
    assert actual == depth
    assert run_identity._native_json_encoding(run_identity._native_json_depth_witness(depth)) is (
        depth <= run_identity._NATIVE_JSON_FAST_DEPTH
    )


@pytest.mark.parametrize(
    "change", ["none", "instance_method", "class_method", "subclass", "getter"]
)
def test_native_source_owner_requires_original_methods_and_plain_attribute_access(change):
    calls = []

    class Owner:
        def write(self):
            return None

    original = run_identity._source_function(Owner.write)
    owner = Owner()
    owner.value = "native"
    if change == "instance_method":
        owner.write = lambda: None
    elif change == "class_method":
        Owner.write = lambda self: None
    elif change == "subclass":

        class Other(Owner):
            pass

        owner = Other()
    elif change == "getter":

        def hooked(self, name):
            calls.append(name)
            return object.__getattribute__(self, name)

        Owner.__getattribute__ = hooked
    assert run_identity._source_owned_methods(owner, Owner, (("write", original),)) is (
        change == "none"
    )
    assert calls == []


def test_native_source_owner_rejects_shadowing_fields_and_opaque_attribute_keys():
    calls = []

    class Owner:
        def write(self):
            return None

    original = run_identity._source_function(Owner.write)
    owner = Owner()
    owner.value = "original"
    Owner.value = property(lambda _: calls.append("property") or "replacement")
    assert not run_identity._source_owned_methods(owner, Owner, (("write", original),))
    assert calls == []
    del Owner.value

    class Key(str):
        def __eq__(self, other):
            calls.append("eq")
            return super().__eq__(other)

        __hash__ = str.__hash__

    owner.__dict__[Key("write")] = "opaque marker"
    calls.clear()
    assert not run_identity._source_owned_methods(owner, Owner, (("write", original),))
    assert calls == []


def test_journal_reuses_payload_fact_with_full_current_header_context_and_independent_copies(
    monkeypatch,
):
    shared = {"items": ["original"]}
    payload = {"events": [{"id": i, "value": shared} for i in range(512)]}
    depth = run_identity._native_json_projection_depth(payload)
    records, revisits = [], []
    journal = runtime_journal.RuntimeJournal("session", records.append)
    journal.context = {"shared": shared}
    original = runtime_journal._native_json_encoding

    def inspect_source(value, **kwargs):
        if type(value) is dict and type(value.get("payload")) is dict:
            revisits.append(value)
        return original(value, **kwargs)

    monkeypatch.setattr(runtime_journal, "_native_json_encoding", inspect_source)
    journal.write("custom", 1, payload, _payload_json_depth=depth)
    assert revisits == []
    record = records[0]
    assert record["sha256"] == run_identity.content_sha256(
        {key: value for key, value in record.items() if key != "sha256"}
    )
    assert record["payload"]["events"][0]["value"] is record["payload"]["events"][1]["value"]
    assert record["payload"]["events"][0]["value"] is not record["spot_context"]["shared"]
    shared["items"].append("caller")
    assert record["spot_context"]["shared"]["items"] == ["original"]
    assert record["payload"]["events"][0]["value"]["items"] == ["original"]


@pytest.mark.parametrize("hook", ["clock", "session_format", "sequence_add"])
def test_journal_discards_payload_fact_before_header_hooks(monkeypatch, hook):
    calls, records = [], []
    payload = {"original": "value"}
    depth = run_identity._native_json_projection_depth(payload)
    borrowed = {"borrowed": []}

    class Opaque:
        def __deepcopy__(self, memo):
            calls.append("copy")
            return borrowed

    def mutate():
        calls.append(hook)
        payload["opaque"] = Opaque()

    class Session(str):
        def __format__(self, format_spec):
            mutate()
            return super().__format__(format_spec)

    class Sequence(int):
        def __add__(self, other):
            mutate()
            return super().__add__(other)

    journal = runtime_journal.RuntimeJournal("session", records.append)
    if hook == "clock":

        def timestamp():
            mutate()
            return 1_000_000

        monkeypatch.setattr(runtime_journal.time, "time_ns", timestamp)
    elif hook == "session_format":
        journal.session_id = Session("session")
    else:
        journal.sequence = Sequence(0)

    def forbidden(*args, **kwargs):
        pytest.fail("opaque post-hook payload used transferred native proof")

    monkeypatch.setattr(runtime_journal, "_owned_content_sha256", forbidden)
    journal.write("custom", 1, payload, _payload_json_depth=depth)
    assert calls == [hook, "copy"]
    assert records[0]["payload"]["opaque"] is borrowed
    assert journal.sequence == 1


@pytest.mark.parametrize("selector", ["copy", "json"])
@pytest.mark.parametrize("container", [list, tuple, dict])
def test_native_selection_validates_scalar_leaves_without_recursive_dispatch(selector, container):
    """Large flat receipts still inspect leaves, without a frame per value."""
    values = [None, True, 7, "BTC", 0.25] * 2000
    source = (
        {str(index): value for index, value in enumerate(values)}
        if container is dict
        else container(values)
    )
    calls = 0

    def profile(frame, event, arg):
        nonlocal calls
        if (
            event == "call"
            and frame.f_code.co_filename == run_identity.__file__
            and frame.f_code.co_name in {"visit", "descend"}
        ):
            calls += 1

    previous = sys.getprofile()
    try:
        sys.setprofile(profile)
        accepted = (
            run_identity._native_copy_projection(source, finite=True)
            if selector == "copy"
            else run_identity._native_json_encoding(source)
        )
    finally:
        sys.setprofile(previous)
    assert accepted
    assert calls <= 2, f"flat scalar receipt used {calls} recursive dispatcher calls"


@pytest.mark.parametrize("selector", ["copy", "json"])
def test_native_selection_does_not_skip_an_unsafe_tail(selector):
    source = ["safe"] * 10000 + [Decimal("0.1")]
    assert not (
        run_identity._native_copy_projection(source, finite=True)
        if selector == "copy"
        else run_identity._native_json_encoding(source)
    )


def test_native_record_copy_preserves_values_types_order_and_mutable_aliases():
    shared = {"items": [1, True, None, -0.0, 2**70, "Unicode Коваль"]}
    source = {"first": shared, "second": [shared], "tuple": (shared, []), (1, "k"): "key"}
    expected = deepcopy(source)
    result = run_identity._copy_native_data(source)
    assert result == expected
    assert list(result) == list(expected)
    assert type(result["tuple"]) is tuple
    assert type(result["first"]["items"][0]) is int
    assert type(result["first"]["items"][1]) is bool
    assert math.copysign(1, result["first"]["items"][3]) == -1
    assert result["first"] is result["second"][0] is result["tuple"][0]
    assert result["first"] is not shared
    result["first"]["items"].append("caller")
    assert source["first"] == expected["first"]


def test_native_journal_copies_do_not_repeat_python_deepcopy_dispatch(monkeypatch):
    records = []
    journal = runtime_journal.RuntimeJournal("session", records.append)

    def unnecessary(value):
        raise AssertionError("generic copied a proved native journal graph")

    monkeypatch.setattr(runtime_journal, "deepcopy", unnecessary)
    value = {"quantity": "1", "metadata": {"nested": [1, "BTC"]}}
    journal.write("custom", 1, value)
    assert runtime_journal.verify_runtime_records(records) == journal.sha256
    records[0]["payload"]["metadata"]["nested"].append("caller")
    assert value["metadata"]["nested"] == [1, "BTC"]


def test_native_journal_hash_reuses_complete_original_record_proof(monkeypatch):
    records = []
    journal = runtime_journal.RuntimeJournal("session", records.append, context={"scope": []})
    original = run_identity._native_json_encoding
    proofs = []

    def redundant(value, *, _copy_safe=False):
        assert _copy_safe, "rescanned a completely proved native journal record"
        proofs.append(value)
        return original(value, _copy_safe=True)

    monkeypatch.setattr(run_identity, "_native_json_encoding", redundant)
    monkeypatch.setattr(runtime_journal, "_native_json_encoding", redundant)
    journal.write("custom", 1, {"fills": [{"quantity": "0.1"}]})
    record = dict(records[0])
    digest = record.pop("sha256")
    assert digest == run_identity.content_sha256(record)
    assert journal.sequence == 1 and journal.sha256 == digest
    assert len(proofs) == 1 and proofs[0] == record


def test_journal_unsafe_payload_reads_context_after_original_copy_hook():
    records = []
    journal = runtime_journal.RuntimeJournal("session", records.append, context={"old": []})

    class ChangesContext:
        def __deepcopy__(self, memo):
            journal.context = {"new": []}
            return "copied"

    journal.write("custom", 1, {"value": ChangesContext()})
    assert records[0]["spot_context"] == {"new": []}
    assert records[0]["spot_context"] is not journal.context
    assert runtime_journal.verify_runtime_records(records) == journal.sha256


@pytest.mark.parametrize("container", [list, tuple, dict])
def test_transferred_journal_depth_preserves_full_records_at_recursion_boundary(
    monkeypatch, container
):
    clock = runtime_journal.time.time_ns

    def descend(journal, value, remaining, depth):
        if remaining:
            return descend(journal, value, remaining - 1, depth)
        journal.write("custom", 1, value, _payload_json_depth=depth)

    def capture(value, outer, depth, timestamp=None):
        monkeypatch.setattr(
            runtime_journal.time, "time_ns", clock if timestamp is None else lambda: timestamp
        )
        records = []
        journal = runtime_journal.RuntimeJournal(
            "session", records.append, context={"source": {"value": []}}
        )
        try:
            descend(journal, value, outer, depth)
            return records[0]
        except RecursionError:
            return RecursionError

    previous = sys.getrecursionlimit()
    try:
        sys.setrecursionlimit(220)
        for inner in (0, 1, 2, 5, 10, 20):
            value = "leaf"
            for _ in range(inner):
                value = {"nested": value} if container is dict else container([value])
            for outer in range(175):
                # Deliberately conservative: failure must retry the real selector.
                fast = capture(value, outer, 32)
                timestamp = fast["received_timestamp_ms"] * 1_000_000 if type(fast) is dict else 0
                slow = capture(value, outer, None, timestamp)
                assert fast == slow, (inner, outer)
    finally:
        sys.setrecursionlimit(previous)
        monkeypatch.setattr(runtime_journal.time, "time_ns", clock)


@pytest.mark.parametrize("container", [list, tuple, dict])
def test_journal_proof_retains_original_caller_stack_acceptance(monkeypatch, container):
    original = runtime_journal._native_json_encoding
    monkeypatch.setattr(runtime_journal.time, "time_ns", lambda: 1000000)

    def descend(journal, value, remaining):
        if remaining:
            return descend(journal, value, remaining - 1)
        journal.write("custom", 1, value)
        return journal.sha256

    def capture(value, outer_depth, fast):
        monkeypatch.setattr(
            runtime_journal, "_native_json_encoding", original if fast else lambda *a, **k: False
        )
        journal = runtime_journal.RuntimeJournal("session", None)
        try:
            return descend(journal, value, outer_depth)
        except RecursionError:
            return RecursionError

    previous = sys.getrecursionlimit()
    try:
        sys.setrecursionlimit(200)
        for inner_depth in (0, 1, 2, 5, 10, 20, 40):
            value = "leaf"
            for _ in range(inner_depth):
                value = {"nested": value} if container is dict else container([value])
            for outer_depth in range(160):
                assert capture(value, outer_depth, True) == capture(value, outer_depth, False), (
                    inner_depth,
                    outer_depth,
                )
    finally:
        sys.setrecursionlimit(previous)


@pytest.mark.parametrize("value", [{1: "key"}, {float("nan"): "key"}, {"value": float("inf")}])
def test_native_journal_combined_proof_does_not_change_key_or_float_semantics(value):
    records = []
    journal = runtime_journal.RuntimeJournal("session", records.append)
    if any(type(v) is float and not math.isfinite(v) for v in value.values()):
        with pytest.raises(ValueError):
            journal.write("custom", 1, value)
        assert journal.sequence == 0 and not records
    else:
        journal.write("custom", 1, value)
        assert runtime_journal.verify_runtime_records(records) == journal.sha256


@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), float("-inf"), Decimal("1"), b"raw", {1, 2}]
)
def test_copy_selection_keeps_unsupported_or_nonfinite_shapes_on_legacy(value):
    assert not run_identity._native_copy_projection({"value": value}, finite=True)


def test_journal_payload_and_context_keep_independent_copy_boundaries():
    shared = {"items": []}
    records = []
    journal = runtime_journal.RuntimeJournal("session", records.append)
    journal.context = shared
    journal.write("custom", 1, {"a": shared, "b": shared})
    record = records[0]
    assert record["payload"]["a"] is record["payload"]["b"]
    assert record["payload"]["a"] is not record["spot_context"]
    assert record["spot_context"] is not shared
    record["payload"]["a"]["items"].append("caller")
    assert shared == record["spot_context"] == {"items": []}


def test_archive_rechecks_record_after_the_original_sink_callback():
    from koval.engine.live_engine import LiveEngine
    from tests.engine.test_spot_production import ProductionBroker, config, spot_graph

    copied, retained = [], []

    class Wrapped(str):
        def __deepcopy__(self, memo):
            copied.append(str(self))
            return str(self)

        def __reduce_ex__(self, protocol):
            raise AssertionError("custom object entered native pickle copy")

    def sink(record):
        retained.append(record)
        if record["kind"] == "custom":
            record["payload"]["value"] = Wrapped("7")

    engine = LiveEngine(
        spot_graph(),
        config(),
        broker=ProductionBroker(),
        session_id="session",
        on_record=sink,
    )
    engine._journal.write("custom", 1, {"value": "7", "nested": []})
    assert copied == ["7"]
    archive = engine.spot_state["archive_segments"][-1]["records"]
    assert type(archive[-1]["payload"]["value"]) is str
    assert runtime_journal.verify_runtime_records(archive) == engine._journal.sha256
    retained[-1]["payload"]["nested"].append("caller")
    assert archive[-1]["payload"]["nested"] == []
    assert engine.spot_state["archive_segments"][-1]["records"][-1]["payload"]["nested"] == []


@pytest.mark.parametrize("restored", [False, True])
def test_native_archive_export_reuses_owned_snapshots_without_reproving_history(
    monkeypatch, restored
):
    from koval.engine import live_engine
    from tests.engine.test_spot_production import live
    from tests.engine.test_spot_production_restore import recovered

    engine, _, _ = live()
    engine._journal.write("custom", 1, {"values": [{"i": i} for i in range(10000)]})
    original = engine.spot_state
    if restored:
        engine, _ = recovered(original)
        engine.restore_spot(original)
    expected = engine.spot_state

    def redundant(value, **kwargs):
        if type(value) is list and not value:
            return True
        raise AssertionError("reproved an owned native archive snapshot")

    monkeypatch.setattr(live_engine, "_native_copy_projection", redundant)
    result = engine.spot_state
    assert result == expected
    result["archive_segments"][0]["records"][-1]["payload"]["values"].clear()
    original["archive_segments"][0]["records"][-1]["payload"]["values"].clear()
    assert engine.spot_state == expected


def test_unsafe_archive_retains_original_whole_list_memo_and_later_native_records():
    from koval.engine.live_engine import LiveEngine
    from tests.engine.test_spot_production import ProductionBroker, config, spot_graph

    class MemoProbe:
        def __deepcopy__(self, memo):
            result = MemoProbe()
            result.memo_size = len(memo)
            return result

    def sink(record):
        if record["kind"] == "opaque":
            record["payload"]["probe"] = MemoProbe()

    engine = LiveEngine(spot_graph(), config(), broker=ProductionBroker(), on_record=sink)
    engine._journal.write("native", 1, {"nested": [{"values": [1, 2]}]})
    engine._journal.write("opaque", 2, {})
    engine._journal.write("native", 3, {"nested": [{"values": [3, 4]}]})
    assert all(type(record) is dict for record in engine._spot_records)
    expected = deepcopy(engine._spot_records)
    result = engine.spot_state["archive_segments"][-1]["records"]
    assert result[-2]["payload"]["probe"].memo_size == expected[-2]["payload"]["probe"].memo_size
    assert result[-1] == expected[-1]


def test_unsafe_archive_conversion_keeps_shared_aliases_across_records():
    from koval.engine.live_engine import LiveEngine
    from tests.engine.test_spot_production import ProductionBroker, config, spot_graph

    shared = {"nested": []}

    class Shared:
        def __deepcopy__(self, memo):
            return shared

    def sink(record):
        if record["kind"] == "opaque":
            record["payload"]["value"] = Shared()

    engine = LiveEngine(spot_graph(), config(), broker=ProductionBroker(), on_record=sink)
    engine._journal.write("native", 1, {"nested": []})
    engine._journal.write("opaque", 2, {})
    engine._journal.write("opaque", 3, {})
    archive = engine.spot_state["archive_segments"][-1]["records"]
    assert archive[-1]["payload"]["value"] is archive[-2]["payload"]["value"]
    assert archive[-1]["payload"]["value"] is not shared
    archive[-1]["payload"]["value"]["nested"].append("caller")
    assert shared == {"nested": []}


def test_unsafe_archive_prefix_decode_failure_preserves_ack_and_live_money(monkeypatch):
    from koval.engine import live_engine
    from tests.engine.test_spot_fill_batch import batch
    from tests.engine.test_spot_production import live

    records, hooks = [], []

    class Wrapped(str):
        def __deepcopy__(self, memo):
            hooks.append("copied")
            return str(self)

    def sink(record):
        records.append(record)
        if record["kind"] == "fill":
            record["payload"]["event_id"] = Wrapped(record["payload"]["event_id"])

    engine, broker, _ = live(sink=sink)
    batch(engine, broker, count=1)
    before = engine._journal.sequence
    prefix = engine._spot_records

    def failed(self, memo):
        raise MemoryError("native prefix decode failed")

    monkeypatch.setattr(live_engine._NativeDataSnapshot, "__deepcopy__", failed)
    with pytest.raises(MemoryError, match="native prefix decode failed"):
        engine.observe_spot()
    assert records[-1]["kind"] == "fill" and records[-1]["sequence"] == before + 1
    assert engine._journal.sequence == before
    assert engine._spot_records is prefix and engine._spot_records_encoded
    assert hooks == []
    assert not engine._spot.ledger.events
    assert engine._spot.ledger.cash == Decimal("1000")
    assert engine._spot.ledger.quantity == 0
    assert engine._spot.persistence_failed


def test_unsafe_archive_hook_observes_installed_legacy_prefix_before_reentry():
    from koval.engine.live_engine import LiveEngine
    from tests.engine.test_spot_production import ProductionBroker, config, spot_graph

    observed = []

    class Reentrant(str):
        def __deepcopy__(self, memo):
            assert not engine._spot_records_encoded
            assert all(type(record) is dict for record in engine._spot_records)
            observed.append(engine.spot_state["archive_segments"][-1]["records"])
            return str(self)

    def sink(record):
        if record["kind"] == "opaque":
            record["payload"]["value"] = Reentrant("same")

    engine = LiveEngine(spot_graph(), config(), broker=ProductionBroker(), on_record=sink)
    engine._journal.write("native", 1, {"nested": []})
    expected = engine.spot_state["archive_segments"][-1]["records"]
    engine._journal.write("opaque", 2, {"value": "same"})
    assert observed == [expected]
    assert engine.spot_state["archive_segments"][-1]["records"][:-1] == expected


def test_native_copy_selector_rejects_unknown_hooks_and_cycles_without_probing():
    from collections import defaultdict, namedtuple

    class Unknown:
        def __getattribute__(self, name):
            raise AssertionError("unknown instance inspected")

    class Meta(type):
        def __getattribute__(cls, name):
            raise AssertionError("unknown metaclass inspected")

    class Number(int, metaclass=Meta):
        pass

    for value in (Unknown(), Number(1), defaultdict(list), namedtuple("Point", "x")(1)):
        assert not run_identity._native_copy_projection({"value": value}, finite=True)
    cyclic = []
    cyclic.append(cyclic)
    assert not run_identity._native_copy_projection(cyclic, finite=True)
    deep = None
    for _ in range(100):
        deep = [deep]
    assert not run_identity._native_copy_projection(deep, finite=True)


@pytest.mark.parametrize("boundary", ["fill_copy", "report_witness"])
def test_native_handoff_allocation_failure_preserves_its_last_ack(monkeypatch, boundary):
    from tests.engine.test_spot_fill_batch import batch
    from tests.engine.test_spot_production import live

    engine, broker, records = live()
    fills = batch(engine, broker, count=1)
    if boundary == "report_witness":
        # Fill records now use the original full selector. A report witness
        # can fail only after those independently acknowledged fills commit.
        engine._spot._consume(fills)
    before = engine.checkpoint
    record_count = len(records)
    ledger = engine._spot.ledger
    account_before = ledger.snapshot("100")
    events_before = deepcopy(ledger.events)

    def fail(depth):
        raise MemoryError("depth witness allocation failed")

    monkeypatch.setattr(
        runtime_journal,
        "_copy_native_data" if boundary == "fill_copy" else "_native_json_depth_witness",
        fail,
    )
    with pytest.raises(MemoryError, match="depth witness allocation failed"):
        engine.observe_spot()
    assert engine.checkpoint == before
    assert len(records) == record_count
    assert ledger.events == events_before
    assert ledger.snapshot("100") == account_before
    assert engine._spot.persistence_failed
    calls = list(broker.calls)
    with pytest.raises(RuntimeError, match="storage"):
        engine.observe_spot()
    assert broker.calls == calls


def test_native_copy_allocation_failure_never_falls_back_or_acknowledges(monkeypatch):
    records = []
    journal = runtime_journal.RuntimeJournal("session", records.append)

    def failed(value):
        raise MemoryError("native allocation failed")

    monkeypatch.setattr(runtime_journal, "_copy_native_data", failed)
    with pytest.raises(MemoryError, match="native allocation failed"):
        journal.write("custom", 1, {"value": []})
    assert records == []
    assert journal.sequence == 0 and journal.sha256 is None


def test_private_archive_copy_failure_after_sink_ack_keeps_live_money_uncommitted(monkeypatch):
    from koval.engine import live_engine
    from tests.engine.test_spot_fill_batch import batch
    from tests.engine.test_spot_production import live

    engine, broker, records = live()
    batch(engine, broker, count=1)
    before = engine._journal.sequence
    original = live_engine._NativeDataSnapshot

    def failed(value):
        if type(value) is dict and value.get("kind") == "fill":
            raise MemoryError("private archive allocation failed")
        return original(value)

    monkeypatch.setattr(live_engine, "_NativeDataSnapshot", failed)
    with pytest.raises(MemoryError, match="private archive allocation failed"):
        engine.observe_spot()
    assert records[-1]["kind"] == "fill"
    assert records[-1]["sequence"] == before + 1
    assert engine._journal.sequence == before
    assert not engine._spot.ledger.events
    assert engine._spot.ledger.cash == Decimal("1000")
    assert engine._spot.ledger.quantity == 0
    assert engine._spot.persistence_failed


def test_legacy_archive_getter_does_not_probe_opaque_metaclass_equality():
    from tests.engine.test_spot_production import live

    calls = []

    class OpaqueMeta(type):
        __hash__ = type.__hash__

        def __eq__(self, other):
            calls.append(other)
            return False

    class Segments(list, metaclass=OpaqueMeta):
        pass

    engine, _, _ = live()
    engine._spot_archive_segments = Segments()
    assert engine.spot_state["archive_segments"]
    assert calls == []


def test_missing_journal_field_cannot_hide_a_mutating_class_descriptor(monkeypatch):
    from koval.engine.run_identity import _native_json_projection_depth, content_sha256
    from koval.engine.runtime_journal import RuntimeJournal

    payload = {"amount": "1"}
    depth = _native_json_projection_depth(payload)
    records = []
    journal = RuntimeJournal("synthetic", records.append, context={})
    del journal.__dict__["context"]
    reads = []

    def context(self):
        reads.append(True)
        if len(reads) == 2:
            payload["mixed"] = {1: "first", "1": "second"}
        return {"lane": "synthetic"}

    monkeypatch.setattr(RuntimeJournal, "context", property(context), raising=False)
    journal.write("synthetic", 1, payload, _payload_json_depth=depth)
    record = records[0]
    assert record["payload"]["mixed"] == {1: "first", "1": "second"}
    assert record["sha256"] == content_sha256({k: v for k, v in record.items() if k != "sha256"})
