"""Complete owned JSON archive input; construction confers no verification rights."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from itertools import chain
from time import monotonic

from koval.engine.run_identity import _CONTENT_JSON_OPTIONS


@dataclass(frozen=True, slots=True)
class SpotArchiveReadLimits:
    """Explicit input resource ceilings, separate from host/trading authority."""

    max_logical_bytes: int
    max_record_bytes: int
    max_records: int
    max_segments: int
    max_chunks: int
    max_read_seconds: float

    def __post_init__(self):
        for value in (
            self.max_logical_bytes,
            self.max_record_bytes,
            self.max_records,
            self.max_segments,
            self.max_chunks,
        ):
            if type(value) is not int or value <= 0:
                raise ValueError("archive input limit must be a positive integer")
        value = self.max_read_seconds
        if type(value) is not int and type(value) is not float:
            raise ValueError("archive input limit requires finite positive read time")
        try:
            valid = math.isfinite(value) and value > 0
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError("archive input limit requires finite positive read time")


@dataclass(frozen=True, slots=True)
class SpotArchiveRecordSource:
    """One original canonical JSON record split into nonempty byte chunks.

    Readers must provide their own bounded I/O timeout. The input factory also
    checks elapsed time before and after callbacks; it cannot preempt a blocking
    Python callback. This descriptor and its digest are untrusted input.
    """

    byte_length: int
    sha256: str
    chunks: object


def _canonical(value, max_bytes, check_time):
    # Inspect exact builtins without invoking unknown container/primitive hooks.
    # No fast-path depth threshold becomes a new accepted-input constraint.
    stack, active, minimum = [(iter((value,)), None)], set(), 0
    while stack:
        check_time()
        iterator, owner = stack[-1]
        try:
            item = next(iterator)
        except StopIteration:
            stack.pop()
            if owner is not None:
                active.remove(owner)
            continue
        kind = type(item)
        if item is None or kind is bool:
            minimum += 5 if item is False else 4
        elif kind is str:
            minimum += len(item) + 2
        elif kind is int:
            minimum += max(1, (item.bit_length() - 1) * 3 // 10) + (item < 0)
        elif kind is float and math.isfinite(item):
            minimum += len(repr(item))
        else:
            if (kind is not dict and kind is not list and kind is not tuple) or id(item) in active:
                raise ValueError("archive input requires finite native JSON values")
            count = len(item)
            minimum += 2 + max(count - 1, 0) + (count if kind is dict else 0)
            if minimum + count * (3 if kind is dict else 1) > max_bytes:
                raise ValueError("archive input limit: canonical bytes")
            if kind is dict:
                if any(type(key) is not str for key in item):
                    raise ValueError("archive input requires string JSON keys")
                children = chain.from_iterable(item.items())
            else:
                children = iter(item)
            active.add(id(item))
            stack.append((children, id(item)))
        if minimum > max_bytes:
            raise ValueError("archive input limit: canonical bytes")
    parts, size = [], 0
    for part in json.JSONEncoder(**_CONTENT_JSON_OPTIONS).iterencode(value):
        check_time()
        raw = part.encode("utf-8")
        size += len(raw)
        if size > max_bytes:
            raise ValueError("archive input limit: canonical bytes")
        parts.append(raw)
    check_time()
    return b"".join(parts)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("archive input duplicate JSON key")
        result[key] = value
    return result


def _decode_canonical(raw):
    value = json.loads(raw, object_pairs_hook=_unique_object)
    # json.loads creates exact JSON builtins, so this encoder cannot execute
    # caller hooks. A frozen/exact input instance alone is not a source proof.
    if json.dumps(value, **_CONTENT_JSON_OPTIONS).encode("utf-8") != raw:
        raise ValueError("archive input requires canonical original JSON cells")
    return value


class _RetainedArchiveSegments:
    """Private owned canonical cells, retained after same-call full verification.

    This keeps original segment headers and records, not verification authority.
    The caller supplies only the verifier's detached source. Every public export
    decodes the complete history into new independent ordinary containers.
    """

    __slots__ = ("_segments",)

    def __init__(self, source):
        self._segments = source._segments

    def __deepcopy__(self, memo):
        return [
            {
                **{key: json.loads(value) for key, value in headers},
                "records": [json.loads(record) for record in records],
            }
            for headers, records in self._segments
        ]


def _items(value, omitted, max_bytes, check_time):
    _require_object(value, max_bytes)
    items = []
    # Reserve braces and the special empty array before capturing other values.
    used = 5 + len(json.dumps(omitted, **_CONTENT_JSON_OPTIONS).encode("utf-8"))
    if used > max_bytes or len(value) * 4 > max_bytes:
        raise ValueError("archive input limit: metadata bytes")
    for key in sorted(value):
        if key != omitted:
            key_bytes = _canonical(key, max_bytes - used, check_time)
            used += len(key_bytes) + 2  # colon and comma next to the special field
            raw = _canonical(value[key], max_bytes - used, check_time)
            used += len(raw)
            items.append((key, raw))
    return tuple(items)


def _require_object(value, max_bytes):
    if type(value) is not dict:
        raise ValueError("archive input requires a JSON object")
    if len(value) * 4 > max_bytes:
        raise ValueError("archive input limit: metadata keys")
    if any(type(key) is not str for key in value):
        raise ValueError("archive input requires string JSON keys")


def _limit_values(limits):
    if type(limits) is not SpotArchiveReadLimits:
        raise ValueError("archive input requires explicit supported limits")
    values = (
        limits.max_logical_bytes,
        limits.max_record_bytes,
        limits.max_records,
        limits.max_segments,
        limits.max_chunks,
        limits.max_read_seconds,
    )
    SpotArchiveReadLimits(*values)  # Revalidate original exact primitive values.
    return values


def _object_parts(items, special_key, special_parts):
    yield b"{"
    for ordinal, (key, value) in enumerate(sorted((*items, (special_key, None)))):
        if ordinal:
            yield b","
        yield json.dumps(key, **_CONTENT_JSON_OPTIONS).encode("utf-8")
        yield b":"
        if key == special_key:
            yield from special_parts
        else:
            yield value
    yield b"}"


def _bundle_parts(root, segments):
    def records_parts(records):
        yield b"["
        for index, record in enumerate(records):
            if index:
                yield b","
            yield record
        yield b"]"

    def segment_parts():
        yield b"["
        for index, (metadata, records) in enumerate(segments):
            if index:
                yield b","
            yield from _object_parts(metadata, "records", records_parts(records))
        yield b"]"

    yield from _object_parts(root, "archive_segments", segment_parts())


@dataclass(frozen=True, slots=True, init=False)
class SpotArchiveInput:
    """Owned complete canonical JSON source, never a verified-state token.

    Factories retain every original field, including unknown root/segment keys.
    Tuples in native Python input follow the existing public JSON normalization
    to arrays. The legacy dict/list verification and restore path is unchanged.
    Public access returns detached values; no caller reader is retained.
    """

    _root: tuple
    _segments: tuple
    logical_bytes: int
    record_count: int
    source_chunks: int

    @classmethod
    def from_bundle(cls, bundle, *, limits):
        if cls is not SpotArchiveInput:
            raise ValueError("archive input requires the exact supported input type")
        start, values = monotonic(), _limit_values(limits)
        return cls._capture(bundle, None, values, start, native_records=True)

    @classmethod
    def from_record_chunks(cls, metadata, sources, *, limits):
        if cls is not SpotArchiveInput:
            raise ValueError("archive input requires the exact supported input type")
        return cls._capture(metadata, sources, _limit_values(limits), monotonic())

    @classmethod
    def _capture(cls, metadata, sources, values, start, *, native_records=False):
        max_bytes, max_record_bytes, max_records, max_segments, max_chunks, max_seconds = values

        def check_time():
            if not 0 <= monotonic() - start <= max_seconds:
                raise ValueError("archive input limit: read time")

        def take(iterator):
            check_time()
            value = next(iterator, sentinel)
            check_time()
            return value

        sentinel = object()
        _require_object(metadata, max_bytes)
        if type(metadata.get("archive_segments")) is not list:
            raise ValueError("archive input requires complete segment metadata")
        if len(metadata["archive_segments"]) > max_segments:
            raise ValueError("archive input limit: segments")
        root = _items(metadata, "archive_segments", max_bytes, check_time)
        logical = sum(len(part) for part in _bundle_parts(root, ()))
        segment_headers, counts, native_groups = [], [], []
        for segment in metadata["archive_segments"]:
            _require_object(segment, max_bytes - logical)
            if native_records and type(segment.get("records")) is not list:
                raise ValueError("archive input requires complete original records")
            if not native_records and "records" in segment:
                raise ValueError("archive input metadata must not contain record bodies")
            headers = _items(segment, "records", max_bytes - logical, check_time)
            logical += sum(len(p) for p in _object_parts(headers, "records", (b"[]",)))
            logical += bool(segment_headers)
            if logical > max_bytes:
                raise ValueError("archive input limit: logical bytes")
            head = json.loads(dict(headers).get("checkpoint", b"null"))
            count = head.get("sequence") if type(head) is dict else None
            if type(count) is not int or count < 0:
                raise ValueError("archive input requires exact record counts")
            if native_records:
                if count != len(segment["records"]):
                    raise ValueError("archive input record count mismatch")
                native_groups.append(segment["records"])
            segment_headers.append(headers)
            counts.append(count)
        if sum(counts) > max_records:
            raise ValueError("archive input limit: records")
        segments = [(headers, []) for headers in segment_headers]
        check_time()
        groups, chunks_used = iter(native_groups if native_records else sources), 0
        for (_, records), count in zip(segments, counts, strict=True):
            group = take(groups)
            if group is sentinel:
                raise ValueError("archive input missing segment source")
            group = iter(group)
            for index in range(count):
                source = take(group)
                if native_records:
                    if type(source) is not dict:
                        raise ValueError("archive input missing or invalid native record")
                    raw = _canonical(
                        source, min(max_record_bytes, max_bytes - logical - bool(index)), check_time
                    )
                    logical += len(raw) + bool(index)
                    chunks_used += 1
                    if chunks_used > max_chunks:
                        raise ValueError("archive input limit: source chunks")
                    records.append(raw)
                    continue
                if type(source) is not SpotArchiveRecordSource:
                    raise ValueError("archive input missing or unsupported record source")
                length, digest, chunks = source.byte_length, source.sha256, source.chunks
                if type(length) is not int or length <= 0:
                    raise ValueError("archive input invalid record length")
                if length > max_record_bytes:
                    raise ValueError("archive input limit: record bytes")
                logical += length + bool(index)
                if logical > max_bytes:
                    raise ValueError("archive input limit: logical bytes")
                if (
                    type(digest) is not str
                    or len(digest) != 64
                    or any(char not in "0123456789abcdef" for char in digest)
                ):
                    raise ValueError("archive input invalid record digest")
                parts, size, chunk_iterator = [], 0, iter(chunks)
                while (chunk := take(chunk_iterator)) is not sentinel:
                    chunks_used += 1
                    if chunks_used > max_chunks:
                        raise ValueError("archive input limit: source chunks")
                    if type(chunk) is not bytes or not chunk:
                        raise ValueError("archive input invalid or stalled chunk")
                    size += len(chunk)
                    if size > length:
                        raise ValueError("archive input record length mismatch")
                    parts.append(chunk)
                if size != length:
                    raise ValueError("archive input incomplete record bytes")
                raw = b"".join(parts)
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise ValueError("archive input record digest mismatch")
                value = json.loads(raw, object_pairs_hook=_unique_object)
                if type(value) is not dict or _canonical(value, length, check_time) != raw:
                    raise ValueError("archive input requires canonical original JSON records")
                records.append(raw)
                check_time()
            if take(group) is not sentinel:
                raise ValueError("archive input extra record source")
        if take(groups) is not sentinel:
            raise ValueError("archive input extra segment source")
        result = object.__new__(cls)
        object.__setattr__(result, "_root", root)
        object.__setattr__(result, "_segments", tuple((h, tuple(r)) for h, r in segments))
        object.__setattr__(result, "logical_bytes", logical)
        object.__setattr__(result, "record_count", sum(counts))
        object.__setattr__(result, "source_chunks", chunks_used)
        return result

    @property
    def segment_count(self):
        return len(self._segments)

    @property
    def content_sha256(self):
        self.metadata()
        for index in range(self.segment_count):
            for _ in self.iter_records(index):
                pass
        return self._proved_content_sha256()

    def _proved_content_sha256(self):
        """Same-invocation use only, after decoding every owned canonical cell."""
        digest = hashlib.sha256()
        for part in _bundle_parts(self._root, self._segments):
            digest.update(part)
        return digest.hexdigest()

    def iter_records(self, segment_index):
        for record in self._segments[segment_index][1]:
            yield _decode_canonical(record)

    def metadata(self):
        """Detached complete root/segment metadata, excluding only record bodies."""
        result = {key: _decode_canonical(value) for key, value in self._root}
        result["archive_segments"] = [
            {key: _decode_canonical(value) for key, value in headers}
            for headers, _ in self._segments
        ]
        return result

    def _owned_copy(self):
        # Capture immutable cells before a host callback can replace attributes
        # on the caller's object. This is source ownership, not verification.
        root, segments = self._root, self._segments

        def validate_items(items, omitted):
            if type(items) is not tuple:
                raise ValueError("invalid owned archive input")
            keys = set()
            for item in items:
                if (
                    type(item) is not tuple
                    or len(item) != 2
                    or type(item[0]) is not str
                    or type(item[1]) is not bytes
                    or item[0] == omitted
                    or item[0] in keys
                ):
                    raise ValueError("invalid owned archive input")
                keys.add(item[0])

        validate_items(root, "archive_segments")
        if type(segments) is not tuple:
            raise ValueError("invalid owned archive input")
        count = 0
        for segment in segments:
            if type(segment) is not tuple or len(segment) != 2:
                raise ValueError("invalid owned archive input")
            headers, records = segment
            validate_items(headers, "records")
            if type(records) is not tuple or any(type(record) is not bytes for record in records):
                raise ValueError("invalid owned archive input")
            count += len(records)
        logical = sum(len(part) for part in _bundle_parts(root, segments))
        if (
            type(self.logical_bytes) is not int
            or self.logical_bytes != logical
            or type(self.record_count) is not int
            or self.record_count != count
            or type(self.source_chunks) is not int
            or self.source_chunks < 0
        ):
            raise ValueError("invalid owned archive input counters")
        result = object.__new__(SpotArchiveInput)
        for key, value in (
            ("_root", root),
            ("_segments", segments),
            ("logical_bytes", logical),
            ("record_count", count),
            ("source_chunks", self.source_chunks),
        ):
            object.__setattr__(result, key, value)
        return result

    def materialize(self):
        result = {key: _decode_canonical(value) for key, value in self._root}
        result["archive_segments"] = [
            {
                **{key: _decode_canonical(value) for key, value in headers},
                "records": list(self.iter_records(index)),
            }
            for index, (headers, _) in enumerate(self._segments)
        ]
        return result
