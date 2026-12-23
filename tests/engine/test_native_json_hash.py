"""Canonical identity bytes must survive a native JSON normalization fast path."""

import hashlib
import json
import sys
from collections import defaultdict, namedtuple
from dataclasses import dataclass
from decimal import Decimal

import pytest

from koval.engine import run_identity


def legacy_hash(value):
    payload = json.dumps(
        run_identity._json_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def owned_hash(value):
    implementation = getattr(run_identity, "_owned_content_sha256", None)
    assert callable(implementation), "private owned-input hash path is missing"
    return implementation(value)


def test_owned_hash_reuses_current_source_depth_without_rescanning_vector(monkeypatch):
    value = {"events": [{"id": i, "amount": "0.000001"} for i in range(512)]}
    expected = legacy_hash(value)
    depth = run_identity._native_json_projection_depth(value)
    visited = []
    original = run_identity._native_json_encoding

    def scan(source, **kwargs):
        visited.append(source is value)
        return original(source, **kwargs)

    monkeypatch.setattr(run_identity, "_native_json_encoding", scan)
    assert run_identity._owned_content_sha256(value, _native_depth=depth) == expected
    assert visited and not any(visited)


def test_owned_hash_drops_depth_fact_before_opaque_existing_selector_flag():
    calls = []
    value = {"amount": "1"}
    depth = run_identity._native_json_projection_depth(value)

    class Flag:
        def __bool__(self):
            calls.append("flag")
            value["amount"] = Decimal("1.25")
            return False

    assert run_identity._owned_content_sha256(
        value, _native=Flag(), _native_depth=depth
    ) == legacy_hash({"amount": Decimal("1.25")})
    assert calls == ["flag"]


@pytest.mark.parametrize("container", [list, tuple, dict])
def test_owned_hash_depth_witness_falls_back_to_actual_selector_with_original_headroom(container):
    def descend(value, outer, selected):
        if outer:
            return descend(value, outer - 1, selected)
        return run_identity._owned_content_sha256(value, _native_depth=32 if selected else None)

    def capture(value, outer, selected):
        try:
            return descend(value, outer, selected)
        except RecursionError:
            return "recursion"

    previous = sys.getrecursionlimit()
    try:
        sys.setrecursionlimit(220)
        for inner in (0, 1, 2, 5, 10, 20):
            value = "leaf"
            for _ in range(inner):
                value = {"child": value} if container is dict else container([value])
            for outer in range(160):
                assert capture(value, outer, True) == capture(value, outer, False), (inner, outer)
    finally:
        sys.setrecursionlimit(previous)


class Integer(int):
    pass


class Text(str):
    def __str__(self):
        return "custom str conversion"


@dataclass
class Metadata:
    value: object
    raw_responses: object = None
    _private: str = "excluded"


@pytest.mark.parametrize("operation", ["write", "verify"])
def test_journal_opaque_copy_hooks_retain_original_hashing(monkeypatch, operation):
    from koval.engine import runtime_journal

    class Borrowed:
        def __deepcopy__(self, memo):
            return {"cached": ["stable"]}

    def forbidden(value):
        raise AssertionError("opaque original source used the owned hash path")

    monkeypatch.setattr(runtime_journal, "_owned_content_sha256", forbidden)
    if operation == "write":
        assert (
            runtime_journal.RuntimeJournal("session", None).write(
                "custom", 1, {"opaque": Borrowed()}
            )
            == "session:1"
        )
    else:
        record = {
            "version": "koval_runtime_journal_v1",
            "session_id": "session",
            "record_id": "session:1",
            "sequence": 1,
            "kind": "custom",
            "event_timestamp_ms": 1,
            "received_timestamp_ms": 2,
            "previous_sha256": None,
            "payload": {"opaque": {"cached": ["stable"]}},
        }
        digest = run_identity.content_sha256(record)
        record["sha256"] = digest
        record["payload"]["opaque"] = Borrowed()
        assert runtime_journal.verify_runtime_records([record]) == digest


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        1,
        1.0,
        -0.0,
        "Unicode \u041a\u043e\u0432\u0430\u043b\u044c \U0001f525",
        Integer(2**45),
        Text("text"),
        {
            "fills": [{"quantity": "0.00001", "timestamp_ms": Integer(1700000000000)}],
            "fees": (0, 0.1),
        },
        {1: "integer key", "True": "string key"},
        {True: "bool key"},
        {Text("key"): "subclass key"},
        {"value": Decimal("1.20")},
        Metadata(Decimal("1.20"), raw_responses={"excluded": True}),
    ],
)
def test_canonical_hash_matches_legacy_normalization(value):
    assert owned_hash(value) == run_identity.content_sha256(value) == legacy_hash(value)


@pytest.mark.parametrize(
    "value",
    [
        {"data": [None, True, 1, 1.0, -0.0, "text"], "fees": ("BTC", "0.0001")},
        {"timestamp_ms": Integer(1700000000000), "text": Text("original value")},
    ],
)
def test_native_payload_does_not_build_a_second_normalized_tree(monkeypatch, value):
    expected = legacy_hash(value)

    def unnecessary(value):
        raise AssertionError("normalized an already native JSON payload")

    monkeypatch.setattr(run_identity, "_json_value", unnecessary)
    assert owned_hash(value) == expected


def test_opaque_container_hooks_are_not_called_by_eligibility_scan():
    calls = []

    class Values(list):
        def __iter__(self):
            calls.append("iter")
            return super().__iter__()

    value = {"value": Values([1, 2])}
    expected = legacy_hash(value)
    expected_calls = list(calls)
    calls.clear()
    assert owned_hash(value) == expected
    assert calls == expected_calls


def test_custom_primitive_metaclass_is_not_probed_twice():
    calls = []

    class Meta(type):
        def __getattribute__(cls, name):
            if name == "__dataclass_fields__":
                calls.append(name)
            return super().__getattribute__(name)

    class Number(int, metaclass=Meta):
        pass

    value = {"value": Number(7)}
    expected = legacy_hash(value)
    expected_calls = list(calls)
    calls.clear()
    assert owned_hash(value) == expected
    assert calls == expected_calls


@pytest.mark.parametrize("value", [float("nan"), float("inf"), {"value": float("-inf")}])
def test_nonfinite_values_keep_original_rejection(value):
    with pytest.raises(ValueError):
        owned_hash(value)


def test_cycles_are_not_converted_into_a_successful_hash():
    value = []
    value.append(value)
    with pytest.raises(RecursionError):
        owned_hash(value)


def test_deep_alias_paths_retain_legacy_success_or_recursion_refusal():
    def capture(function, value):
        try:
            return function(value)
        except RecursionError:
            return RecursionError

    previous = sys.getrecursionlimit()
    try:
        sys.setrecursionlimit(180)
        implementation = run_identity._owned_content_sha256
        for depth in range(160):
            shared = [["leaf"]]
            deep = shared
            for _ in range(depth):
                deep = {"nested": deep}
            value = [shared, deep]
            assert capture(implementation, value) == capture(legacy_hash, value), depth
    finally:
        sys.setrecursionlimit(previous)


def test_hooked_primitive_still_takes_legacy_error_path():
    class HookedInt(int):
        def __getattribute__(self, name):
            if name == "__class__":
                raise RuntimeError("legacy class lookup hook")
            return super().__getattribute__(name)

    class Child(HookedInt):
        pass

    for value in (HookedInt(7), Child(7)):
        with pytest.raises(RuntimeError, match="legacy class lookup hook"):
            legacy_hash({"number": value})
        with pytest.raises(RuntimeError, match="legacy class lookup hook"):
            owned_hash({"number": value})


def test_eligibility_is_hook_free_and_not_cached_between_calls():
    calls = []

    class Number(int):
        pass

    value = {"number": Number(7)}
    assert run_identity._native_json_encoding(value)

    def lookup(self, name):
        if name == "__class__":
            calls.append(name)
            raise RuntimeError("changed class lookup")
        return int.__getattribute__(self, name)

    Number.__getattribute__ = lookup
    assert not run_identity._native_json_encoding(value)
    assert calls == []
    with pytest.raises(RuntimeError, match="changed class lookup"):
        owned_hash(value)
    assert calls == ["__class__"]


def test_primitive_class_descriptor_is_never_probed_by_selection():
    calls = []

    class Number(int):
        @property
        def __class__(self):
            calls.append("descriptor")
            raise RuntimeError("class descriptor hook")

    value = {"number": Number(7)}
    assert not run_identity._native_json_encoding(value)
    assert calls == []
    with pytest.raises(RuntimeError, match="class descriptor hook"):
        owned_hash(value)
    assert calls == ["descriptor"]


def test_dataclass_primitive_retains_field_normalization():
    @dataclass
    class TaggedInt(int):
        tag: str

    value = int.__new__(TaggedInt, 7)
    value.tag = "retained dataclass field"
    assert owned_hash({"value": value}) == legacy_hash({"value": value})
    assert not run_identity._native_json_encoding({"value": value})


def test_nonnative_containers_keep_legacy_conversion():
    pair = namedtuple("Pair", "first second")
    for value in (pair(1, "two"), defaultdict(list, {"values": [1, 2]})):
        assert not run_identity._native_json_encoding(value)
        assert owned_hash(value) == legacy_hash(value)


def test_invalid_utf8_retains_legacy_refusal():
    for function in (legacy_hash, owned_hash):
        with pytest.raises(UnicodeEncodeError):
            function({"text": "\ud800"})


def test_shared_native_values_are_read_again_on_the_next_operation():
    shared = {"counter": 1}
    value = {"first": shared, "second": shared}
    before = owned_hash(value)
    shared["counter"] = 2
    assert owned_hash(value) == legacy_hash(value) != before


def test_mutual_cycles_keep_legacy_recursion_refusal():
    first, second = [], []
    first.append(second)
    second.append(first)
    for function in (legacy_hash, owned_hash):
        with pytest.raises(RecursionError):
            function(first)


def test_public_and_owned_hash_keep_legacy_outer_stack_headroom():
    def descend(function, value, remaining):
        if remaining:
            return descend(function, value, remaining - 1)
        return function(value)

    def capture(function, value, outer_depth):
        try:
            return descend(function, value, outer_depth)
        except RecursionError:
            return RecursionError

    previous = sys.getrecursionlimit()
    try:
        sys.setrecursionlimit(200)
        for inner_depth in (0, 1, 2, 5, 10, 20, 40, 70):
            value = "leaf"
            for _ in range(inner_depth):
                value = {"nested": value}
            for outer_depth in range(170):
                expected = capture(legacy_hash, value, outer_depth)
                for function in (run_identity.content_sha256, run_identity._owned_content_sha256):
                    assert capture(function, value, outer_depth) == expected, (
                        function.__name__,
                        inner_depth,
                        outer_depth,
                    )
    finally:
        sys.setrecursionlimit(previous)
