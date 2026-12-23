"""Complete immutable JSON input preserves the original public archive identity."""

import hashlib
import json
from copy import deepcopy

import pytest

from koval.engine import spot_archive
from koval.engine.run_identity import content_sha256
from tests.engine.test_spot_production_controls import protected


def api():
    value = getattr(spot_archive, "SpotArchiveInput", None)
    limits = getattr(spot_archive, "SpotArchiveReadLimits", None)
    source = getattr(spot_archive, "SpotArchiveRecordSource", None)
    assert value is not None and limits is not None and source is not None, (
        "complete bounded public archive input is missing"
    )
    return value, limits, source


def encoded(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


@pytest.fixture
def bundle():
    engine, _, _ = protected()
    value = json.loads(encoded(engine.spot_state))
    value["unknown_root"] = {"Unicode": ["Коваль", -0.0, 2**70]}
    value["archive_segments"][0]["unknown_segment"] = {"nested": []}
    return value


def budget(value, **changes):
    _, limits, _ = api()
    records = [r for s in value["archive_segments"] for r in s["records"]]
    fields = dict(
        max_logical_bytes=len(encoded(value)),
        max_record_bytes=max(len(encoded(r)) for r in records),
        max_records=len(records),
        max_segments=len(value["archive_segments"]),
        max_chunks=sum((len(encoded(r)) + 136) // 137 for r in records),
        max_read_seconds=30,
    )
    return limits(**{**fields, **changes})


def readers(value, chunk_size=137):
    _, _, source = api()
    metadata = deepcopy(value)
    groups = []
    for segment in metadata["archive_segments"]:
        records = []
        for record in segment.pop("records"):
            raw = encoded(record)
            records.append(
                source(
                    len(raw),
                    hashlib.sha256(raw).hexdigest(),
                    tuple(raw[i : i + chunk_size] for i in range(0, len(raw), chunk_size)),
                )
            )
        groups.append(records)
    return metadata, groups


@pytest.mark.parametrize("route", ["bundle", "chunks"])
def test_complete_input_preserves_original_hash_unknown_fields_and_detaches_every_output(
    bundle, route
):
    archive, _, _ = api()
    expected = deepcopy(bundle)
    value = (
        archive.from_bundle(bundle, limits=budget(bundle))
        if route == "bundle"
        else archive.from_record_chunks(*readers(bundle), limits=budget(bundle))
    )
    assert value.content_sha256 == content_sha256(expected)
    assert value.logical_bytes == len(encoded(expected))
    assert value.record_count == sum(len(s["records"]) for s in expected["archive_segments"])
    assert value.segment_count == len(expected["archive_segments"])
    assert value.materialize() == expected
    bundle["archive_segments"][0]["records"].clear()
    bundle["execution"]["events"].clear()
    changed = value.materialize()
    changed["unknown_root"]["Unicode"].clear()
    changed["archive_segments"][0]["unknown_segment"]["nested"].append("caller")
    next(value.iter_records(0))["payload"].clear()
    assert value.materialize() == expected


@pytest.mark.parametrize(
    "field", ["max_logical_bytes", "max_record_bytes", "max_records", "max_chunks"]
)
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_original_input_resource_boundaries_are_exact(bundle, field, delta):
    archive, _, _ = api()
    original = budget(bundle)
    limits = budget(bundle, **{field: getattr(original, field) + delta})
    if delta < 0:
        with pytest.raises(ValueError, match="archive input limit"):
            archive.from_record_chunks(*readers(bundle), limits=limits)
    else:
        assert archive.from_record_chunks(*readers(bundle), limits=limits).materialize() == bundle


@pytest.mark.parametrize(
    "damage", ["missing", "extra", "length", "hash", "chunk_type", "json", "stalled"]
)
def test_record_reader_rejects_incomplete_or_corrupt_source(bundle, damage):
    archive, _, source = api()
    metadata, groups = readers(bundle)
    first = groups[0][0]
    if damage == "missing":
        groups[0].pop()
    elif damage == "extra":
        groups[0].append(first)
    elif damage == "length":
        groups[0][0] = source(first.byte_length - 1, first.sha256, first.chunks)
    elif damage == "hash":
        groups[0][0] = source(first.byte_length, "0" * 64, first.chunks)
    elif damage == "chunk_type":
        groups[0][0] = source(first.byte_length, first.sha256, [bytearray(b"bad")])
    elif damage == "stalled":
        groups[0][0] = source(first.byte_length, first.sha256, [b""])
    else:
        raw = b'{"key":1,"key":2}'
        groups[0][0] = source(len(raw), hashlib.sha256(raw).hexdigest(), [raw])
    with pytest.raises(ValueError):
        archive.from_record_chunks(metadata, groups, limits=budget(bundle))


def test_metadata_is_detached_before_reader_callback(bundle):
    archive, _, _ = api()
    metadata, groups = readers(bundle)
    expected = deepcopy(bundle)

    def records():
        metadata["execution"]["events"].clear()
        metadata["unknown_root"]["Unicode"].clear()
        yield from groups[0]

    value = archive.from_record_chunks(metadata, [records()], limits=budget(bundle))
    assert value.materialize() == expected


@pytest.mark.parametrize("value", [True, 0, -1, 1.5, "100"])
def test_read_limits_are_explicit_finite_positive_integer_counts(value):
    _, limits, _ = api()
    with pytest.raises(ValueError, match="archive input limit"):
        limits(
            max_logical_bytes=value,
            max_record_bytes=1,
            max_records=1,
            max_segments=1,
            max_chunks=1,
            max_read_seconds=30,
        )


def test_oversized_metadata_refuses_before_encoding_more_fields(monkeypatch):
    from koval.engine import spot_archive_input

    archive, limits, _ = api()
    original = spot_archive_input.json.dumps

    def encode(value, **kwargs):
        assert value != "do not encode", "encoded metadata after exhausting its budget"
        return original(value, **kwargs)

    monkeypatch.setattr(spot_archive_input.json, "dumps", encode)
    with pytest.raises(ValueError, match="archive input limit"):
        archive.from_record_chunks(
            {"archive_segments": [], "a": "x" * 1000, "z": "do not encode"},
            [],
            limits=limits(100, 100, 1, 1, 1, 30),
        )


def test_slow_reader_refuses_before_consuming_the_next_chunk(bundle, monkeypatch):
    from koval.engine import spot_archive_input

    archive, _, _ = api()
    metadata, groups = readers(bundle)
    clock, entered = [0], []
    monkeypatch.setattr(spot_archive_input, "monotonic", lambda: clock[0])

    def delayed():
        clock[0] = 31
        yield groups[0][0]
        entered.append("next record")

    with pytest.raises(ValueError, match="archive input limit: read time"):
        archive.from_record_chunks(metadata, [delayed()], limits=budget(bundle))
    assert entered == []


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_segment_limit_boundaries_include_all_original_bytes(bundle, delta):
    archive, _, _ = api()
    bundle["archive_segments"].append(deepcopy(bundle["archive_segments"][0]))
    limits = budget(bundle, max_segments=2 + delta)
    if delta < 0:
        with pytest.raises(ValueError, match="archive input limit: segments"):
            archive.from_record_chunks(*readers(bundle), limits=limits)
    else:
        assert archive.from_bundle(bundle, limits=limits).content_sha256 == content_sha256(bundle)


@pytest.mark.parametrize("field", ["max_chunks", "max_record_bytes", "max_logical_bytes"])
def test_reader_cannot_expand_the_original_resource_limits(bundle, field):
    archive, _, _ = api()
    initial = budget(bundle)
    limits = budget(bundle, **{field: getattr(initial, field) - 1})
    metadata, groups = readers(bundle)

    def changed():
        object.__setattr__(limits, field, 10**9)
        yield from groups[0]

    with pytest.raises(ValueError, match="archive input limit"):
        archive.from_record_chunks(metadata, [changed()], limits=limits)


@pytest.mark.parametrize("route", ["bundle", "chunks"])
@pytest.mark.parametrize("location", ["root", "segment"])
def test_opaque_keys_refuse_before_lookup_comparison_or_sorting(bundle, route, location):
    archive, _, _ = api()
    limits = budget(bundle)
    calls = []

    class Key:
        def __hash__(self):
            return hash("archive_segments" if location == "root" else "records")

        def __eq__(self, other):
            calls.append("eq")
            raise AssertionError("opaque key equality ran")

        def __ne__(self, other):
            calls.append("ne")
            raise AssertionError("opaque key inequality ran")

    value = {Key(): []}
    metadata, groups = readers(bundle)
    target = bundle if route == "bundle" else metadata
    if location == "root":
        target = value
    else:
        target["archive_segments"][0] = value
    with pytest.raises(ValueError, match="string JSON keys"):
        if route == "bundle":
            archive.from_bundle(target, limits=limits)
        else:
            archive.from_record_chunks(target, groups, limits=limits)
    assert calls == []


def test_unknown_metaclass_never_runs_equality_during_native_refusal(bundle):
    archive, limits, _ = api()
    original_limits = budget(bundle)
    calls = []

    class Meta(type):
        def __eq__(cls, other):
            calls.append("eq")
            raise AssertionError("unknown metaclass equality ran")

    class Unknown(metaclass=Meta):
        pass

    bundle["unknown"] = Unknown()
    with pytest.raises(ValueError, match="finite native JSON"):
        archive.from_bundle(bundle, limits=original_limits)
    with pytest.raises(ValueError, match="finite positive read time"):
        limits(1, 1, 1, 1, 1, Unknown())
    assert calls == []


def test_native_record_budget_precedes_encoding_the_large_record(monkeypatch):
    from koval.engine import spot_archive_input

    archive, limits, _ = api()
    record = {"value": "x" * 10000}
    bundle = {
        "execution": {},
        "archive_checkpoint": {},
        "archive_segments": [{"checkpoint": {"sequence": 1}, "records": [record]}],
    }
    original = spot_archive_input.json.JSONEncoder.iterencode

    def encode(self, value, *args, **kwargs):
        assert value is not record, "encoded a record exceeding its original budget"
        return original(self, value, *args, **kwargs)

    monkeypatch.setattr(spot_archive_input.json.JSONEncoder, "iterencode", encode)
    with pytest.raises(ValueError, match="archive input limit"):
        archive.from_bundle(bundle, limits=limits(1000, 128, 1, 1, 1, 30))


def test_native_tuple_input_keeps_the_existing_complete_public_json_identity(bundle):
    archive, _, _ = api()
    bundle["unknown_root"]["tuple"] = (1, [2, {"value": "3"}])
    value = archive.from_bundle(bundle, limits=budget(bundle))
    assert value.materialize() == json.loads(encoded(bundle))
    assert value.content_sha256 == content_sha256(bundle)


def test_native_segment_setup_respects_one_aggregate_budget(monkeypatch):
    from koval.engine import spot_archive_input

    archive, limits, _ = api()
    segments = [{"checkpoint": {"sequence": 0}, "records": []} for _ in range(3)]
    segments[-1]["late"] = True
    original = spot_archive_input._require_object

    def checked(value, max_bytes):
        assert type(value) is not dict or "late" not in value, (
            "visited later native metadata after exhausting aggregate budget"
        )
        return original(value, max_bytes)

    monkeypatch.setattr(spot_archive_input, "_require_object", checked)
    with pytest.raises(ValueError, match="archive input limit"):
        archive.from_bundle(
            {"execution": {}, "archive_checkpoint": {}, "archive_segments": segments},
            limits=limits(120, 1, 1, 3, 1, 30),
        )


class InputHost:
    def __init__(self, original):
        self.expected = content_sha256(original)
        self.calls = []

    def verify_spot_archive_input(self, descriptor):
        self.calls.append(deepcopy(descriptor))
        return self.expected


def test_public_verifier_reads_every_original_record_once_without_full_materialization(
    bundle, monkeypatch
):
    archive, _, _ = api()
    source = archive.from_bundle(bundle, limits=budget(bundle))
    host, seen = InputHost(bundle), []
    original = archive.iter_records

    def records(self, index):
        for record in original(self, index):
            seen.append(record["record_id"])
            yield record

    def forbidden(self):
        raise AssertionError("materialized full archive during streamed public verification")

    monkeypatch.setattr(archive, "iter_records", records)
    monkeypatch.setattr(archive, "materialize", forbidden)
    assert spot_archive.verify_spot_archive(source, bundle["execution"]["context"], host) is None
    assert seen == [r["record_id"] for s in bundle["archive_segments"] for r in s["records"]]
    assert len(host.calls) == 1
    descriptor = host.calls[0]
    assert descriptor["content_sha256"] == content_sha256(bundle)
    assert descriptor["archive_checkpoint"] == bundle["archive_checkpoint"]
    assert descriptor["context"] == bundle["execution"]["context"]
    assert descriptor["logical_bytes"] == len(encoded(bundle))


@pytest.mark.parametrize("damage", ["record_hash", "context", "event", "checkpoint", "host"])
def test_streamed_public_verification_rejects_original_archive_faults(bundle, damage):
    archive, _, _ = api()
    host = InputHost(bundle)
    if damage == "record_hash":
        bundle["archive_segments"][0]["records"][-1]["sha256"] = "0" * 64
    elif damage == "context":
        bundle["execution"]["context"]["session_id"] = "foreign"
    elif damage == "event":
        bundle["execution"]["events"][0]["price"] = "999"
    elif damage == "checkpoint":
        bundle["archive_checkpoint"]["record_sha256"] = "0" * 64
    else:
        host.expected = "0" * 64
    source = archive.from_bundle(bundle, limits=budget(bundle))
    context = bundle["archive_segments"][0]["records"][0]["spot_context"]
    with pytest.raises(ValueError):
        spot_archive.verify_spot_archive(source, context, host)


def test_streamed_public_verification_requires_the_separate_host_confirmation(bundle):
    archive, _, _ = api()
    source = archive.from_bundle(bundle, limits=budget(bundle))
    with pytest.raises(ValueError, match="authoritative host head"):
        spot_archive.verify_spot_archive(source, bundle["execution"]["context"], object())


@pytest.mark.parametrize("restored", [False, True])
def test_first_segment_keeps_legacy_semantics_for_an_extra_restore_named_record(bundle, restored):
    from koval.engine.runtime_journal import RuntimeJournal
    from tests.engine.test_spot_production_restore import recovered

    archive, _, _ = api()
    if restored:
        engine, _ = recovered(bundle)
        engine.restore_spot(bundle)
        bundle = json.loads(encoded(engine.spot_state))
    segment = bundle["archive_segments"][-1]
    head = segment["checkpoint"]
    context = bundle["execution"]["context"]
    journal = RuntimeJournal(head["session_id"], segment["records"].append, context=context)
    journal.sequence, journal.sha256 = head["sequence"], head["record_sha256"]
    journal.write("spot_restore", 0, {})
    head.update(sequence=journal.sequence, record_sha256=journal.sha256)
    bundle["archive_checkpoint"] = deepcopy(head)
    host = InputHost(bundle)
    host.verify_spot_restore = lambda value: host.expected
    spot_archive.verify_spot_archive(bundle, context, host)
    source = archive.from_bundle(bundle, limits=budget(bundle))
    spot_archive.verify_spot_archive(source, context, host)


@pytest.mark.parametrize("cell", ["metadata", "record"])
def test_changed_noncanonical_cells_refuse_before_host_confirmation(bundle, cell):
    from koval.engine.spot_archive_input import _bundle_parts

    archive, _, _ = api()
    source = archive.from_bundle(bundle, limits=budget(bundle))
    if cell == "metadata":
        root = tuple(
            (key, b" " + raw if key == "unknown_root" else raw) for key, raw in source._root
        )
        object.__setattr__(source, "_root", root)
    else:
        segments = list(source._segments)
        headers, records = segments[0]
        segments[0] = headers, (b" " + records[0], *records[1:])
        object.__setattr__(source, "_segments", tuple(segments))
    object.__setattr__(
        source,
        "logical_bytes",
        sum(len(part) for part in _bundle_parts(source._root, source._segments)),
    )
    host = InputHost(bundle)
    with pytest.raises(ValueError):
        spot_archive.verify_spot_archive(source, bundle["execution"]["context"], host)
    assert host.calls == []


def test_stream_filter_preserves_legacy_missing_payload_refusal_before_current_entry(bundle):
    archive, _, _ = api()
    segment = bundle["archive_segments"][0]
    records = segment["records"]
    custom = deepcopy(records[0])
    custom["kind"] = "unknown"
    custom.pop("payload")
    records.insert(0, custom)
    previous = None
    for sequence, record in enumerate(records, 1):
        record.pop("sha256", None)
        record.update(
            sequence=sequence,
            record_id=f"{record['session_id']}:{sequence}",
            previous_sha256=previous,
        )
        record["sha256"] = previous = content_sha256(record)
    segment["checkpoint"].update(sequence=len(records), record_sha256=previous)
    bundle["archive_checkpoint"] = deepcopy(segment["checkpoint"])
    host = InputHost(bundle)
    host.verify_spot_restore = lambda value: host.expected
    context = bundle["execution"]["context"]
    with pytest.raises(ValueError):
        spot_archive.verify_spot_archive(bundle, context, host)
    source = archive.from_bundle(bundle, limits=budget(bundle))
    with pytest.raises(ValueError):
        spot_archive.verify_spot_archive(source, context, host)
