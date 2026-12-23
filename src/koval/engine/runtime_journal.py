"""Synchronous append acknowledgement and tamper-evident runtime records.

The host owns storage, single-writer ownership and fsync/transaction semantics.
A successful sink return acknowledges that record. This is an archive boundary,
not a broker checkpoint or permission to resume exposure after a restart.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from copy import deepcopy
from types import BuiltinFunctionType

from koval.engine.run_identity import (
    _NATIVE_COPY_FAST_DEPTH,
    _copy_native_data,
    _native_copy_projection,
    _native_json_depth_witness,
    _native_json_encoding,
    _owned_content_sha256,
    _source_function,
    _source_owned_methods,
    content_sha256,
)

_RECEIPT_CLOCK = time.time_ns
_JOURNAL_ATTRIBUTES = (
    "session_id",
    "sink",
    "sequence",
    "sha256",
    "accepted_bar",
    "processed_bar",
    "context",
)


def _native_json_source(value):
    # Match the prior hasher -> selector stack depth before skipping its scan.
    return _native_json_encoding(value, _copy_safe=True)


class RuntimeJournal:
    def __init__(
        self, session_id: str, sink: Callable[[dict], None] | None, *, context=None
    ) -> None:
        self.session_id = session_id
        self.sink = sink
        self.sequence = 0
        self.sha256: str | None = None
        self.accepted_bar: int | None = None
        self.processed_bar: int | None = None
        self.context = deepcopy(context)

    def write(
        self, kind: str, timestamp_ms: int, payload: dict, *, _payload_json_depth=None
    ) -> str:
        payload_native = False
        if _payload_json_depth is not None:
            try:
                payload_native = (
                    type(_payload_json_depth) is int
                    and -1 <= _payload_json_depth <= _NATIVE_COPY_FAST_DEPTH
                    and _source_owned_methods(
                        self,
                        RuntimeJournal,
                        (("write", _JOURNAL_WRITE),),
                        attributes=_JOURNAL_ATTRIBUTES,
                    )
                    and type(self.session_id) is str
                    and type(self.sequence) is int
                    and time.time_ns is _RECEIPT_CLOCK
                    and type(_RECEIPT_CLOCK) is BuiltinFunctionType
                )
            except RecursionError:
                pass
        sequence = self.sequence + 1
        record_id = f"{self.session_id}:{sequence}"
        record = {
            "version": "koval_runtime_journal_v1",
            "session_id": self.session_id,
            "record_id": record_id,
            "sequence": sequence,
            "kind": kind,
            "event_timestamp_ms": timestamp_ms,
            "received_timestamp_ms": time.time_ns() // 1_000_000,
            "previous_sha256": self.sha256,
            "payload": None,
        }
        native_record = False
        if type(self) is RuntimeJournal:
            source = {**record, "payload": payload}
            if self.context is not None:
                source["spot_context"] = self.context
            if payload_native:
                try:
                    witness = {**source, "payload": _native_json_depth_witness(_payload_json_depth)}
                    native_record = _native_json_source(witness)
                except RecursionError:
                    pass
            if not native_record:
                native_record = _native_json_source(source)
        if native_record:
            # Independent copies remain at their original boundaries. The
            # complete source proof survives only this callback-free handoff.
            record["payload"] = _copy_native_data(payload)
            if self.context is not None:
                record["spot_context"] = _copy_native_data(self.context)
            digest = _owned_content_sha256(record, _native=True)
        else:
            native = _native_copy_projection(payload, finite=True)
            copier = _copy_native_data if native else deepcopy
            record["payload"] = copier(payload)
            if self.context is not None:
                context_native = _native_copy_projection(self.context, finite=True)
                copier = _copy_native_data if context_native else deepcopy
                record["spot_context"] = copier(self.context)
                native = native and context_native
            hasher = _owned_content_sha256 if native else content_sha256
            digest = hasher(record)
        record["sha256"] = digest
        if self.sink is not None:
            self.sink(record)
        self.sequence, self.sha256 = sequence, digest
        if kind == "bar_received":
            self.accepted_bar = timestamp_ms
        if kind == "bar_processed":
            self.processed_bar = timestamp_ms
        return record_id

    @property
    def checkpoint(self) -> dict:
        return {
            "version": "koval_runtime_checkpoint_v1",
            "session_id": self.session_id,
            "archive_enabled": self.sink is not None,
            "sequence": self.sequence,
            "record_sha256": self.sha256,
            "last_accepted_bar_ms": self.accepted_bar,
            "last_processed_bar_ms": self.processed_bar,
            "recovery": "reconcile_broker_and_replay_required",
        }


_JOURNAL_WRITE = _source_function(RuntimeJournal.write)


def verify_runtime_records(records) -> str | None:
    """Verify a complete prefix and return its last hash for checkpoint comparison.

    A missing final suffix is detectable only against a separately retained
    checkpoint. Hash chaining alone cannot prove the archive has its last record.
    """
    previous, session = None, None
    for expected, record in enumerate(records, 1):
        native = _native_copy_projection(record, finite=True)
        copier = _copy_native_data if native else deepcopy
        value = copier(record)
        digest = value.pop("sha256", None)
        if session is None:
            session = value.get("session_id")
        hasher = _owned_content_sha256 if native else content_sha256
        if (
            value.get("version") != "koval_runtime_journal_v1"
            or not session
            or value.get("session_id") != session
            or value.get("sequence") != expected
            or value.get("record_id") != f"{session}:{expected}"
            or value.get("previous_sha256") != previous
            or digest != hasher(value)
        ):
            raise ValueError(f"runtime journal integrity failure at sequence {expected}")
        previous = digest
    return previous
