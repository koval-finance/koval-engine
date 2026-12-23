"""Versioned content identities; archive retention and promotion belong to the host."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import pickle
from dataclasses import fields, is_dataclass
from decimal import Decimal
from itertools import chain
from types import FunctionType, GetSetDescriptorType, MappingProxyType

import numpy as np

from koval.engine.market_data import canonical_candle_bytes
from koval.engine.market_identity import MarketIdentity
from koval.exchanges.base import timeframe_ms

RUN_IDENTITY_VERSION = "koval_run_identity_v1"
RUNTIME_CONTRACT_VERSION = "koval_runtime_v2"

# This selects an optimization, never a new input limit. Deep trees retain the
# original normalizer and its existing recursion/acceptance behavior.
_NATIVE_JSON_FAST_DEPTH = 32
_NATIVE_COPY_FAST_DEPTH = 32


def _source_function(function):
    """Capture selected code/signature identity, never payload or run state."""
    if type(function) is not FunctionType:
        return None
    keywords = function.__kwdefaults__
    if keywords is not None and (
        type(keywords) is not dict or any(type(key) is not str for key in keywords)
    ):
        return None
    return (
        function,
        function.__code__,
        function.__defaults__,
        None if keywords is None else tuple(keywords.items()),
    )


def _source_function_matches(function, source):
    if source is None or type(function) is not FunctionType:
        return False
    if (
        function is not source[0]
        or function.__code__ is not source[1]
        or function.__defaults__ is not source[2]
    ):
        return False
    keywords = function.__kwdefaults__
    if source[3] is None:
        return keywords is None
    return (
        type(keywords) is dict
        and all(type(key) is str for key in keywords)
        and len(keywords) == len(source[3])
        and all(key in keywords and keywords[key] is value for key, value in source[3])
    )


_SOURCE_DEEPCOPY = _source_function(copy.deepcopy)
# Newer Python copy layouts may remove these private helpers. Unknown layouts
# retain ordinary copying; importing the engine must never depend on them.
_NATIVE_COPY_ROUTES = tuple(
    (kind, _source_function(getattr(copy, name, None)))
    for kind, name in (
        (dict, "_deepcopy_dict"),
        (list, "_deepcopy_list"),
        (tuple, "_deepcopy_tuple"),
        *((kind, "_deepcopy_atomic") for kind in (str, int, float, bool, type(None), type)),
    )
)
_CONTENT_JSON_OPTIONS = MappingProxyType(
    {
        "sort_keys": True,
        "separators": (",", ":"),
        "ensure_ascii": False,
        "allow_nan": False,
    }
)


def _json_value(value):
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _json_value(getattr(value, field.name))
            for field in fields(value)
            if not field.name.startswith("_") and field.name != "raw_responses"
        }
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def content_sha256(value: object) -> str:
    """Hash normalized JSON (sorted keys, UTF-8, compact, no non-finite values).

    Dataclass private caches and raw transport responses are excluded. Decimal
    values are strings; callers archive normalized evidence alongside raw pages.
    """
    # Encoding remains inline to preserve the legacy caller-stack headroom.
    payload = json.dumps(_json_value(value), **_CONTENT_JSON_OPTIONS).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _native_copy_projection(
    value, *, record_types=(), finite=False, json_keys=False, _depth=None, _audit_free=False
):
    """Select native copy/asdict sources without running unknown object hooks.

    This selects an optimization, not accepted input. Callers explicitly name
    exact source-defined DTO types whose fields they convert through asdict.
    """
    active = [] if _audit_free else set()
    record_fields = {kind: fields(kind) for kind in record_types}
    record_layouts = {
        kind: frozenset(f.name for f in declared) for kind, declared in record_fields.items()
    }

    def visit(item, depth):
        kind = type(item)
        if kind is float:
            return not finite or math.isfinite(item)
        if kind is str or kind is int or kind is bool or item is None:
            return True
        if depth > _NATIVE_COPY_FAST_DEPTH or (
            any(item is parent for parent in active) if _audit_free else id(item) in active
        ):
            return False
        if kind is not dict and kind is not list and kind is not tuple:
            if type(kind) is not type or kind not in record_types:
                return False
            # asdict reads fields from the instance. An extra attribute can
            # shadow that declaration and expose objects this proof never saw.
            attrs = vars(item)
            if (
                type(attrs) is not dict
                or any(type(key) is not str for key in attrs)
                or attrs.keys() != record_layouts[kind]
            ):
                return False
        if _depth is not None:
            _depth[0] = max(_depth[0], depth)
        if _audit_free:
            active.append(item)
        else:
            active.add(id(item))
        try:
            if kind is dict:
                if json_keys:
                    if any(type(key) is not str for key in item):
                        return False
                    children = item.values()
                else:
                    children = chain.from_iterable(item.items())
            elif kind is list or kind is tuple:
                children = item
            else:
                children = (getattr(item, f.name) for f in record_fields[kind])
            # Validate every scalar in this frame. Compound and unknown values
            # retain recursive proof, including the original generator frame.
            return all(
                type(child) is str
                or type(child) is int
                or type(child) is bool
                or child is None
                or (type(child) is float and (not finite or math.isfinite(child)))
                or visit(child, depth + 1)
                for child in children
            )
        finally:
            if _audit_free:
                active.pop()
            else:
                active.remove(id(item))

    try:
        return visit(value, 0)
    except RecursionError:
        return False


def _native_json_projection_depth(value, *, record_types=(), _audit_free=False):
    """Prove original JSON-safe DTO sources and report projected container depth.

    None declines the optimization; -1 denotes an exact native scalar. The
    invocation-local depth describes the original source, never copied output.
    """
    depth = [-1]
    try:
        eligible = _native_copy_projection(
            value,
            record_types=record_types,
            finite=True,
            json_keys=True,
            _depth=depth,
            _audit_free=_audit_free,
        )
    except RecursionError:
        return None
    return depth[0] if eligible else None


def _native_json_depth_witness(depth):
    """Create a narrow builtin graph for an already proved source's depth."""
    if depth < 0:
        return None
    value = []
    for _ in range(depth):
        value = [value]
    return value


def _native_deepcopy_is_source(copier):
    """Native builtin graphs must not cross a replaced deepcopy route."""
    try:
        table = getattr(copy, "_deepcopy_dispatch", None)
        return (
            _source_function_matches(copier, _SOURCE_DEEPCOPY)
            and type(table) is dict
            and all(type(key) is type for key in table)
            and all(
                _source_function_matches(table.get(kind), source)
                for kind, source in _NATIVE_COPY_ROUTES
            )
        )
    except RecursionError:
        return False


def _source_owned_methods(owner, kind, methods, *, attributes=()):
    """Select source methods without invoking instance attribute hooks.

    Source aliases are supplied by defining modules, never instance markers.
    This describes plain code/attribute access, not data validity or authority.
    """
    if type(owner) is not kind or type(kind) is not type:
        return False
    try:
        declared = vars(kind)
        descriptor = declared.get("__dict__")
        if (
            type(descriptor) is not GetSetDescriptorType
            or descriptor.__objclass__ is not kind
            or declared.get("__getattribute__", object.__getattribute__)
            is not object.__getattribute__
            or declared.get("__getattr__") is not None
            or declared.get("__setattr__", object.__setattr__) is not object.__setattr__
        ):
            return False
        attrs = descriptor.__get__(owner, kind)
        return (
            type(attrs) is dict
            and all(type(key) is str for key in attrs)
            and all(name in attrs for name in attributes)
            and not any(key in declared for key in attrs)
            and all(
                _source_function_matches(declared.get(name), source) for name, source in methods
            )
        )
    except RecursionError:
        return False


class _NativeDataSnapshot:
    """Private detached bytes made only from an immediately proved native graph.

    The bytes never come from storage or a caller. Public exports receive a new
    decoded graph, not this representation or a claim that external data passed
    validation. Retaining the bytes avoids decoding and reproving an unchanged
    private archive before the next export.
    """

    __slots__ = ("_encoded",)

    def __init__(self, value):
        self._encoded = pickle.dumps(value, protocol=5)

    def __deepcopy__(self, memo):
        return pickle.loads(self._encoded)


def _copy_native_data(value):
    """Copy a proved exact builtin graph; never decode externally supplied bytes.

    The caller selects from the original full source immediately before copying.
    Mutable aliases/types/order remain; immutable object identity is incidental.
    DTOs, hooks, subclasses, cycles, deep/nonfinite data keep std deepcopy.
    """
    return pickle.loads(pickle.dumps(value, protocol=5))


def _native_json_encoding(value: object, *, _copy_safe=False) -> bool:
    active: set[int] = set()
    scalar_types: dict[type, bool] = {}

    def scalar(kind):
        # Do not probe an unknown instance or run metaclass attribute hooks.
        if type(kind) is not type:
            return False
        if kind not in scalar_types:
            eligible = issubclass(kind, (str, int, float))
            for base in kind.__mro__:
                if base in (str, int, float, object):
                    continue
                if any(
                    name in vars(base)
                    for name in (
                        "__dataclass_fields__",
                        "__class__",
                        "__getattribute__",
                        "__getattr__",
                    )
                ):
                    eligible = False
            scalar_types[kind] = eligible
        return scalar_types[kind]

    def descend(item, depth):
        # Keep more scan frames per level than legacy normalization. Near the
        # recursion boundary selection unwinds and falls back to the old path.
        return visit(item, depth)

    def visit(item, depth):
        kind = type(item)
        if kind is float:
            return not _copy_safe or math.isfinite(item)
        if kind is str or kind is int or kind is bool or item is None:
            return True
        if kind is not dict and kind is not list and kind is not tuple:
            return not _copy_safe and scalar(kind)
        if depth > _NATIVE_JSON_FAST_DEPTH or id(item) in active:
            return False
        active.add(id(item))
        try:
            if kind is dict:
                return all(
                    type(key) is str
                    and (
                        type(child) is str
                        or type(child) is int
                        or (type(child) is float and (not _copy_safe or math.isfinite(child)))
                        or type(child) is bool
                        or child is None
                        or descend(child, depth + 1)
                    )
                    for key, child in item.items()
                )
            return all(
                type(child) is str
                or type(child) is int
                or (type(child) is float and (not _copy_safe or math.isfinite(child)))
                or type(child) is bool
                or child is None
                or descend(child, depth + 1)
                for child in item
            )
        finally:
            active.remove(id(item))

    try:
        return visit(value, 0)
    except RecursionError:
        return False


def _owned_content_sha256(value: object, *, _native=False, _native_depth=None) -> str:
    """Hash stable owned input; preserve legacy conversion for other shapes.

    No external callbacks may run between selection and encoding. This is an
    internal data-copy optimization, without a new public hash definition.
    """
    # A private per-call proof must cover the complete original record, exact
    # string keys and native leaves, with no callback before encoding.
    selected = bool(_native)
    if (
        not selected
        and type(_native) is bool
        and type(_native_depth) is int
        and -1 <= _native_depth <= _NATIVE_COPY_FAST_DEPTH
    ):
        try:
            witness = _native_json_depth_witness(_native_depth)
            selected = _native_json_encoding(witness)
        except RecursionError:
            pass
    normalized = value if selected or _native_json_encoding(value) else _json_value(value)
    # An encoder/helper wrapper would narrow the original recursion boundary.
    payload = json.dumps(normalized, **_CONTENT_JSON_OPTIONS).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def execution_evidence_manifest(
    *,
    funding=None,
    fee_schedule=None,
    instrument_specs=(),
    mark_prices=None,
    execution_proxy=None,
) -> dict[str, dict]:
    values = dict(
        funding=funding,
        fee_schedule=fee_schedule,
        instrument_specs=instrument_specs,
        mark_prices=mark_prices,
        execution_proxy=execution_proxy,
    )
    return {
        name: {
            "status": "supplied" if value else "unavailable",
            "sha256": content_sha256(value) if value else None,
        }
        for name, value in values.items()
    }


class CandleStreamIdentity:
    """Constant-memory identity of chronological closed candles actually consumed.

    The preimage is ``b'KOVAL-CANDLE-STREAM-V1\\n'`` followed by each row encoded
    using ``canonical_candle_bytes(row.reshape(1, 6))``. This streaming encoding
    is explicitly distinct from a batch CandleDataset's encoding and hash.
    """

    def __init__(self, timeframe: str) -> None:
        self._step = timeframe_ms(timeframe)
        self._timeframe = timeframe
        self._hash = hashlib.sha256(b"KOVAL-CANDLE-STREAM-V1\n")
        self._count = 0
        self._start: int | None = None
        self._end: int | None = None

    def append(self, row) -> None:
        values = np.asarray(row, dtype=np.float64)
        if values.shape != (6,):
            raise ValueError("stream candle must have six values")
        payload = canonical_candle_bytes(values.reshape(1, 6))
        timestamp = int(values[0])
        if timestamp % self._step or (self._end is not None and timestamp != self._end):
            raise ValueError("stream candle continuity or alignment violation")
        self._hash.update(payload)
        if self._start is None:
            self._start = timestamp
        self._end = timestamp + self._step
        self._count += 1

    def as_dict(self) -> dict:
        return {
            "encoding_version": "koval_candle_stream_sha256_v1",
            "sha256": self._hash.hexdigest(),
            "timeframe": self._timeframe,
            "row_count": self._count,
            "actual_start_ms": self._start,
            "actual_end_ms": self._end,
        }


def build_run_identity(
    *,
    market_identity: MarketIdentity | None,
    primary: dict,
    warmup: dict,
    execution_profile: dict,
    execution_evidence: dict,
    strategy_sha256: str,
    run_parameters: dict,
    engine_version: str,
    execution_mode: str,
) -> dict:
    """Identify a simulation, never certify archival completeness or venue parity."""
    identified = (
        market_identity is not None and primary["row_count"] > 0 and execution_mode == "paper"
    )
    execution = {
        "profile": execution_profile,
        "evidence": execution_evidence,
        "runtime_contract_version": RUNTIME_CONTRACT_VERSION,
    }
    return {
        "schema_version": RUN_IDENTITY_VERSION,
        "engine_version": engine_version,
        "execution_mode": execution_mode,
        "market_identity": None if market_identity is None else market_identity.as_dict(),
        "dataset_identity": {"primary": primary, "warmup": warmup},
        "execution_identity": {**execution, "sha256": content_sha256(execution)},
        "strategy_sha256": strategy_sha256,
        "run_parameters": run_parameters,
        "reproducibility_grade": "identified_simulation" if identified else "not_comparable",
        "unavailable_effects": sorted(
            name for name, item in execution_evidence.items() if item["status"] == "unavailable"
        ),
    }


__all__ = [
    "RUN_IDENTITY_VERSION",
    "RUNTIME_CONTRACT_VERSION",
    "CandleStreamIdentity",
    "build_run_identity",
    "content_sha256",
    "execution_evidence_manifest",
]
