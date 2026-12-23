"""Experimental, explicitly versioned synchronous Spot batch observation.

Explicit LiveEngine profile, not registered by capability discovery. Hosts supply immutable-byte
durable acknowledgement; this module supplies no transport or trading authority.
Accounting and reconciliation stay in SpotExecution and SpotLedger.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import uuid
from collections import ChainMap
from copy import copy, deepcopy
from dataclasses import asdict, fields, replace
from decimal import Decimal
from threading import RLock
from time import perf_counter, time_ns
from types import SimpleNamespace

from koval.engine.broker import BrokerOrderIntent, ProtectiveOrderIntent
from koval.engine.run_identity import (
    _copy_native_data,
    _native_copy_projection,
    _source_function,
    _source_function_matches,
    _source_owned_methods,
    content_sha256,
)
from koval.engine.spot_account import SpotLedger, _native_fill, _snapshot_fill, decimal_value
from koval.engine.spot_archive import _verify_facts
from koval.engine.spot_contract import (
    SPOT_PRODUCTION,
    SpotFee,
    SpotFill,
    SpotIdentity,
    SpotReconciliation,
    _spot_json_classes_original,
)
from koval.engine.spot_control import PHASE_ADMISSION_PROFILES, SpotControls
from koval.engine.spot_execution import _NATIVE_ASDICT, SpotExecution, _projection_is_native

PROFILE = "koval_spot_batch_observation_v2"
MAX_BATCH_FILLS = 256
_VIEW_METHODS = tuple(
    (name, _source_function(vars(SpotExecution)[name]))
    for name in ("export_state", "observation_hash", "_native_state_projection")
)


def _native_execution_view_source(spot):
    """Exact source methods and plain attributes before callback-free projection."""
    if type(spot) is not _BatchExecution:
        return False
    # These provenance probes read function code and can trigger audit hooks.
    # Finish all of them before admitting any instance-owned method or value.
    if not _spot_json_classes_original() or any(
        not _source_function_matches(getattr(_BatchExecution, name), source)
        for name, source in _VIEW_METHODS
    ):
        return False
    for kind in (_BatchExecution, SpotExecution):
        declared = vars(kind)
        if (
            declared.get("__getattribute__", object.__getattribute__) is not object.__getattribute__
            or declared.get("__getattr__") is not None
        ):
            return False
    attrs = SpotExecution.__dict__["__dict__"].__get__(spot)
    if (
        type(attrs) is not dict
        or any(type(key) is not str for key in attrs)
        or any(key in vars(_BatchExecution) or key in vars(SpotExecution) for key in attrs)
    ):
        return False
    return (
        spot.production is True
        and _source_owned_methods(spot.ledger, SpotLedger, (), attributes=("capital", "events"))
        and type(spot.ledger.capital) is Decimal
        and _source_owned_methods(
            spot.controls, SpotControls, (), attributes=("disposals", "terminal", "phase_admission")
        )
    )


def _encode(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def _digest(value):
    return hashlib.sha256(_encode(value)).hexdigest()


class _AppendEntries:
    """Private staged suffix; original AccountLedger still owns every entry."""

    def __init__(self, prefix):
        self.prefix = prefix
        self.added = []

    def __len__(self):
        return len(self.prefix) + len(self.added)

    def __iter__(self):
        yield from self.prefix
        yield from self.added

    def append(self, entry):
        self.added.append(entry)


def _stage_execution(source):
    staged = copy(source)
    staged.ledger = copy(source.ledger)
    ledger = staged.ledger
    ledger.events = ChainMap({}, source.ledger.events)
    ledger._entry_quantities = ChainMap({}, source.ledger._entry_quantities)
    ledger.fees = copy(source.ledger.fees)
    ledger.account = copy(source.ledger.account)
    ledger.account._ledger = copy(source.ledger.account.ledger)
    ledger.account.ledger._entries = _AppendEntries(source.ledger.account.ledger._entries)
    payloads = []

    def collect(kind, payload):
        if kind != "fill":
            raise RuntimeError("unexpected staged Spot event")
        payloads.append(payload)

    staged.emit = staged._emit_owned = collect
    return staged, payloads


def _commit_staged(source, staged):
    ledger, prepared = source.ledger, staged.ledger
    ledger.events.update(prepared.events.maps[0])
    ledger._entry_quantities.update(prepared._entry_quantities.maps[0])
    ledger.account.ledger._entries.extend(prepared.account.ledger._entries.added)
    for name, value in vars(prepared.account).items():
        if name != "_ledger":
            setattr(ledger.account, name, value)
    for name, value in vars(prepared).items():
        if name not in {"events", "_entry_quantities", "account"}:
            setattr(ledger, name, value)
    source.halted = staged.halted
    source._outside_bracket = staged._outside_bracket


class _BatchExecution(SpotExecution):
    def _consume(self, fills, *, _incomplete=None):
        owner = self._batch_owner
        if not any(fills is value for value in owner._frozen_vectors):
            fills = _freeze_fills(fills)
        incomplete = set()
        for offset in range(0, len(fills), owner.batch_size):
            started = perf_counter()
            fence = owner._fence()
            staged, payloads = _stage_execution(self)
            next_incomplete = set(incomplete)
            SpotExecution._consume(
                staged, fills[offset : offset + owner.batch_size], _incomplete=next_incomplete
            )
            owner.timings["prepare"] += perf_counter() - started
            if not payloads:
                continue
            ordinal = owner._batch_ordinal + 1
            digests = [_digest(fill) for fill in payloads]
            record = owner._append(
                "spot_fill_batch_v2",
                {
                    "ordinal": ordinal,
                    "revision_before": self.ledger._revision,
                    "revision_after": staged.ledger._revision,
                    "fills": payloads,
                    "digests": digests,
                },
            )
            try:
                if owner._failed or fence != owner._fence():
                    raise RuntimeError("changed Spot batch commit fence")
                started = perf_counter()
                _commit_staged(self, staged)
                incomplete = next_incomplete
                owner._batch_ordinal = ordinal
                for index, (fill, digest) in enumerate(zip(payloads, digests, strict=True)):
                    owner._refs[fill["event_id"]] = [record["record_id"], index, digest]
                    if decimal_value(fill["quantity"] or "0"):
                        owner._mark = fill["price"]
                owner.timings["commit"] += perf_counter() - started
            except BaseException:
                owner._poison()
                raise
        if incomplete:
            self.halted = True

    def _record_report(self, report):
        owner = self._batch_owner
        payload = _NATIVE_ASDICT(replace(report, fills=()))
        payload.pop("fills")
        payload["fill_refs"] = [owner._refs[fill.event_id] for fill in report.fills]
        owner._report_record = owner._append("spot_reconciliation_v2", payload)["record_id"]
        self.last_report = report

    def _save(self):
        if not self._batch_owner._defer_save:
            self._batch_owner._save()

    def _report(self, reconcile_spot=None):
        if reconcile_spot is not None:
            return super()._report(reconcile_spot)
        report = _freeze_report(
            self._external_call(
                self.broker.reconcile_spot, self.session_id, list(self.intents.values())
            )
        )
        owner = self._batch_owner
        previous = owner._frozen_vectors
        owner._frozen_vectors = (*previous, report.fills)
        try:
            return super()._report(lambda *_: report)
        finally:
            owner._frozen_vectors = previous


class SpotBatchObservation:
    """Unregistered feasibility surface for new, explicitly bound sessions only."""

    def __init__(
        self,
        broker,
        *,
        session_id,
        capital,
        binding,
        sink,
        batch_size=MAX_BATCH_FILLS,
        _account=None,
        _lock=None,
        _emit_delegate=None,
    ):
        identity = getattr(broker, "spot_identity", None)
        if (
            type(identity) is not SpotIdentity
            or identity.target != SPOT_PRODUCTION
            or identity.environment != "production"
            or type(identity.contract_version) is not int
            or identity.contract_version != 2
            or identity.exchange != "binance"
            or identity.market != "spot"
            or type(identity.leverage) is not int
            or identity.leverage != 1
            or type(identity.account_id) is not str
            or not identity.account_id.strip()
            or type(identity.base_asset) is not str
            or not identity.base_asset
            or type(identity.quote_asset) is not str
            or not identity.quote_asset
            or identity.base_asset == identity.quote_asset
            or identity.symbol != identity.base_asset + identity.quote_asset
            or broker.exchange != identity.exchange
            or broker.market != identity.market
        ):
            raise ValueError("incompatible Spot batch identity")
        if (
            broker.target != SPOT_PRODUCTION
            or type(session_id) is not str
            or not session_id
            or not callable(sink)
            or inspect.iscoroutinefunction(sink)
            or type(batch_size) is not int
            or not 0 < batch_size <= MAX_BATCH_FILLS
        ):
            raise ValueError("invalid Spot batch profile")
        phase_profile = binding.get("phase_admission_profile")
        if (
            set(binding)
            != (
                {"strategy_sha256", "timeframe", "software", "claim_generation"}
                | ({"phase_admission_profile"} if phase_profile is not None else set())
            )
            or phase_profile not in {None, *PHASE_ADMISSION_PROFILES}
            or binding["software"] != broker.spot_software_binding
            or binding["claim_generation"] != broker.spot_claim_generation
            or not all(type(v) is str and v for v in binding.values())
        ):
            raise ValueError("invalid Spot batch binding")
        self.batch_size = batch_size
        self._sink = sink
        self._lock = RLock() if _lock is None else _lock
        self._active = False
        self._delivering = False
        self._frozen_vectors = ()
        self._defer_save = False
        self._emit_delegate = _emit_delegate
        self._owner_guard = None
        self._failed = False
        self._records = []
        self._sequence = 0
        self._sha256 = None
        self._segment_id = session_id + ":batch:" + uuid.uuid4().hex
        self._batch_ordinal = 0
        self._refs = {}
        self._report_record = None
        self._mark = "1"
        self._completed = False
        self._restored_bundle = None
        self.timings = dict(prepare=0.0, ack=0.0, commit=0.0, final_ack=0.0)
        self._spot = _BatchExecution(
            broker,
            session_id=session_id,
            capital=capital,
            binding={**binding, "observation_profile": PROFILE},
            emit=self._emit,
            account=_account,
        )
        self._spot._batch_owner = self
        self._context_bytes = _encode(self._spot.context)

    @property
    def context(self):
        return json.loads(self._context_bytes)

    @property
    def checkpoint(self):
        with self._lock:
            return {
                "profile": PROFILE,
                "segment_id": self._segment_id,
                "sequence": self._sequence,
                "sha256": self._sha256,
            }

    @property
    def account(self):
        with self._lock:
            return self._spot.ledger.snapshot(self._mark)

    def _poison(self, *, original_spot=None):
        self._failed = True
        self._completed = False
        target = self._spot if original_spot is None else original_spot
        try:
            values = SpotExecution.__dict__["__dict__"].__get__(target)
        except TypeError:
            return
        if type(values) is not dict:
            return
        # A rejected callback may replace the current owner or its methods.
        # Poison the captured original directly without masking that failure.
        dict.update(
            values,
            persistence_failed=True,
            halted=True,
            uncertain=True,
            ready=False,
            flat_confirmed=False,
        )

    def _check_owner(self):
        if self._owner_guard is not None:
            self._owner_guard()

    def _fence(self):
        spot, ledger = self._spot, self._spot.ledger
        return (
            _encode(spot.context),
            _encode(spot.binding),
            ledger._revision,
            id(ledger),
            id(ledger.account),
            id(spot._admit_phase),
            len(ledger.events),
            len(ledger.account.ledger._entries),
            ledger.cash,
            ledger.quantity,
            ledger.cost,
            ledger.realized,
            ledger.valued_fees,
            dict(ledger.fees),
            {k: v for k, v in vars(ledger.account).items() if k != "_ledger"},
            spot.entry_id,
            spot._close_id,
            _digest([_NATIVE_ASDICT(i) for i in spot.intents.values()]),
            _digest(
                {
                    "identity": asdict(spot.identity),
                    "flags": [
                        spot.halted,
                        spot.uncertain,
                        spot.ready,
                        spot.flat_confirmed,
                        spot.pending,
                        spot.dust_only,
                        spot.close_attempted,
                        spot.persistence_failed,
                        spot._outside_bracket,
                        spot.restored,
                    ],
                    "halt_reason": spot.halt_reason,
                    "revision": spot.last_revision,
                    "reserved": str(spot.quote_reserved),
                    "protection": asdict(spot.protection) if spot.protection else None,
                    "protection_intents": [_NATIVE_ASDICT(i) for i in spot.protection_intents],
                    "protection_acks": spot.protection_acks,
                    "order_acks": spot.order_acks,
                    "disposals": spot.controls.disposals,
                    "terminal": spot.controls.terminal,
                    "phase_admission": spot.controls.phase_admission,
                    "cancel_attempted": sorted(spot.cancel_attempted),
                    "closed_entries": sorted(spot.closed_entries),
                    "cycle_baseline": spot.cycle_baseline,
                }
            ),
        )

    def _append(self, kind, payload, *, event_timestamp_ms=0):
        guard = self._owner_guard
        if guard is not None:
            guard()
        if self._delivering:
            self._poison()
            raise RuntimeError("reentrant Spot batch record delivery")
        if self._failed:
            raise RuntimeError("Spot storage failed; restore a fresh engine")
        previous = self.checkpoint
        fence = self._fence()
        value = {
            "version": PROFILE,
            "segment_id": self._segment_id,
            "record_id": f"{self._segment_id}:{self._sequence + 1}",
            "sequence": self._sequence + 1,
            "previous_sha256": self._sha256,
            "context": self.context,
            "kind": kind,
            "payload": payload,
            "event_timestamp_ms": event_timestamp_ms,
            "received_timestamp_ms": time_ns() // 1_000_000,
        }
        value["sha256"] = _digest(value)
        raw = _encode(value)
        started = perf_counter()
        try:
            self._delivering = True
            result = self._sink(raw)
            if guard is not None:
                guard()
            if inspect.iscoroutine(result):
                result.close()
            if (
                result is not None
                or self._failed
                or self.checkpoint != previous
                or _encode(self._spot.context) != self._context_bytes
                or self._fence() != fence
            ):
                raise RuntimeError("Spot batch ACK or ownership fence failed")
            self._records.append(raw)
            self._sequence, self._sha256 = value["sequence"], value["sha256"]
            self._completed = False
            return value
        except BaseException:
            if guard is not None:
                guard(poison=True)
            self._poison()
            raise
        finally:
            self._delivering = False
            self.timings["ack"] += perf_counter() - started

    def _emit(self, kind, payload):
        if self._emit_delegate is None:
            self._append(kind, payload)
        else:
            try:
                self._emit_delegate(kind, payload)
            except BaseException:
                self._poison()
                raise

    def _compact_state(self):
        spot = self._spot
        state = {
            name: deepcopy(getattr(spot, name))
            for name in (
                "session_id",
                "binding",
                "context",
                "entry_id",
                "halted",
                "uncertain",
                "close_attempted",
                "last_revision",
                "cycle_baseline",
                "halt_reason",
                "pending",
                "protection_acks",
                "order_acks",
            )
        }
        state.update(
            version=3,
            identity=asdict(spot.identity),
            capital=str(spot.ledger.capital),
            intents=[_NATIVE_ASDICT(i) for i in spot.intents.values()],
            protection_intents=[_NATIVE_ASDICT(i) for i in spot.protection_intents],
            cancel_attempted=sorted(spot.cancel_attempted),
            close_id=spot._close_id,
            closed_entries=sorted(spot.closed_entries),
            outside_bracket=spot._outside_bracket,
            protection=asdict(spot.protection) if spot.protection else None,
            disposal_attempts=deepcopy(spot.controls.disposals),
            terminal=deepcopy(spot.controls.terminal),
            event_refs=list(self._refs.values()),
            last_report_ref=self._report_record,
            ledger_revision=spot.ledger._revision,
            account=self.account,
            ready=spot.ready,
            flat_confirmed=spot.flat_confirmed,
            dust_only=spot.dust_only,
            quote_reserved=str(spot.quote_reserved),
            mark=self._mark,
        )
        if spot.binding.get("phase_admission_profile") is not None:
            state["phase_admission"] = deepcopy(spot.controls.phase_admission)
        return state

    def _save(self):
        started = perf_counter()
        self._append("spot_state_v2", self._compact_state())
        self.timings["final_ack"] += perf_counter() - started

    def _run(self, action):
        with self._lock:
            if self._active or self._delivering:
                self._poison()
                raise RuntimeError("reentrant Spot batch operation")
            if self._failed:
                raise RuntimeError("Spot storage failed; restore a fresh engine")
            if self._restored_bundle is not None:
                raise RuntimeError("Spot batch prototype restore is inhibited")
            self._active = True
            self._completed = False
            try:
                return action()
            except BaseException:
                self._spot._halt()
                raise
            finally:
                self._active = False

    def reconcile(self):
        def reconcile():
            spot = self._spot
            report = _freeze_report(
                spot._external_call(
                    spot.broker.reconcile_spot, spot.session_id, list(spot.intents.values())
                )
            )
            self._frozen_vectors = (report.fills,)
            try:
                return spot.reconcile(reconcile_spot=lambda *_: report)
            finally:
                self._frozen_vectors = ()

        self._run(reconcile)

    def submit(self, intent):
        self._run(lambda: self._spot.submit(intent))

    def observe_spot_operational_v2(self, *, _synchronize=None):
        def observe():
            start, count = self.checkpoint, len(self._refs)
            spot = self._spot
            consumed_fills = 0

            def poll(session_id):
                nonlocal consumed_fills
                frozen = _freeze_fills(spot.broker.poll_fills(session_id))
                consumed_fills += len(frozen)
                self._frozen_vectors = (frozen,)
                return frozen

            def reconcile(session_id, intents):
                nonlocal consumed_fills
                frozen = _freeze_report(spot.broker.reconcile_spot(session_id, intents))
                consumed_fills += len(frozen.fills)
                self._frozen_vectors = (*self._frozen_vectors, frozen.fills)
                return frozen

            self._defer_save = _synchronize is not None
            try:
                spot.observe(poll_fills=poll, reconcile_spot=reconcile)
                if _synchronize is not None:
                    _synchronize()
                    self._save()
            finally:
                self._defer_save = False
                self._frozen_vectors = ()
            self._completed = True
            return {
                "profile": PROFILE,
                "observation_id": self._report_record,
                "start_head": start,
                "head": self.checkpoint,
                "complete": True,
                "consumed_fills": consumed_fills,
                "added_fills": len(self._refs) - count,
                "ledger_revision": spot.ledger._revision,
                "account": self.account,
                "halted": spot.halted,
                "uncertain": spot.uncertain,
                "protection": asdict(spot.protection) if spot.protection else None,
            }

        return self._run(observe)

    def export_spot_v2(self):
        with self._lock:
            if self._restored_bundle is not None:
                if "execution" not in self._restored_bundle:
                    raise RuntimeError("incomplete Spot batch prefix has no completed export")
                return deepcopy(self._restored_bundle)
            if self._active or self._failed or not self._completed:
                raise RuntimeError("complete Spot batch observation required")
            execution = self._spot.export_state()
            execution["version"] = 3
            return {
                "profile": PROFILE,
                "checkpoint": self.checkpoint,
                "records": [json.loads(raw) for raw in self._records],
                "execution": execution,
            }

    def restore_spot_v2(self, bundle, *, host):
        self._restore(bundle, host=host, incomplete=False)

    def restore_spot_prefix_v2(self, bundle, *, host):
        """Recover selected batch facts after an interrupted observation, inhibited."""
        self._restore(bundle, host=host, incomplete=True)

    def _restore(self, bundle, *, host, incomplete, owner_guard=None):
        with self._lock:
            if (
                self._failed
                or self._spot.persistence_failed
                or self._active
                or self._sequence
                or self._spot.intents
                or self._spot.ledger.events
            ):
                raise ValueError("Spot batch restore requires a fresh observer")
            spot, ledger = self._spot, self._spot.ledger

            def owners():
                return (
                    self._spot,
                    self._spot.ledger,
                    self._spot.ledger.account,
                    self._spot.ledger.account.ledger,
                    self._spot.controls,
                    self._spot.ledger.events,
                    self._spot.ledger._entry_quantities,
                    self._spot.ledger.fees,
                    self._spot.ledger.account.ledger._entries,
                    self._spot.intents,
                    self._spot.controls.disposals,
                    self._lock,
                    self._sink,
                    self._spot.broker,
                    self._emit_delegate,
                )

            original_owners = owners()
            money = ("capital", "cash", "quantity", "cost", "realized", "valued_fees")
            money_types = {name: type(getattr(ledger, name)) for name in money}
            account_types = {name: type(value) for name, value in vars(ledger.account).items()}
            checkpoint, fence = self.checkpoint, self._fence()
            self._active = True
            try:
                # Capture caller-owned input before the host callback. The host
                # sees another detached copy and cannot retarget retained data.
                captured = deepcopy(bundle)
                verified = _verify_spot_batch(captured, self.context, host, incomplete=incomplete)
                if owner_guard is not None:
                    owner_guard()
                if (
                    self._failed
                    or self._active is not True
                    or self._restored_bundle is not None
                    or any(a is not b for a, b in zip(owners(), original_owners, strict=True))
                    or any(
                        type(getattr(ledger, name)) is not kind
                        for name, kind in money_types.items()
                    )
                    or {name: type(value) for name, value in vars(ledger.account).items()}
                    != account_types
                    or spot.persistence_failed
                    or self.checkpoint != checkpoint
                    or self._fence() != fence
                ):
                    raise RuntimeError("changed Spot batch restore target")
                if incomplete:
                    state, mark = verified["execution"], verified["mark"]
                else:
                    state = verified
                    mark = captured["records"][-1]["payload"]["mark"]
                # The original engine replays all original financial facts. This
                # is its internal state shape, not a fabricated legacy archive.
                self._spot.restore({**state, "version": 2})
                self._mark = mark
                if self._spot.binding.get("phase_admission_profile") is None:
                    self._restored_bundle = captured
                else:
                    # The old segment keeps its original bytes, references and
                    # coordinates. Only a new linked segment may continue it.
                    self._records = [_encode(record) for record in captured["records"]]
                    for record in captured["records"]:
                        if record["kind"] == "spot_fill_batch_v2":
                            payload = record["payload"]
                            self._batch_ordinal = payload["ordinal"]
                            for index, (fill, digest) in enumerate(
                                zip(payload["fills"], payload["digests"], strict=True)
                            ):
                                self._refs[fill["event_id"]] = [record["record_id"], index, digest]
                    # A prior report was audited, but is not a fresh observation
                    # for this instance. Preserve it only in the retained segment.
                    self._report_record = None
                    self._append(
                        "spot_restore_v2",
                        {
                            "source_checkpoint": captured["checkpoint"],
                            "source_sha256": content_sha256(captured),
                            "source_complete": not incomplete,
                        },
                    )
                    self._save()
                    self._completed = True
            except BaseException:
                self._poison(original_spot=spot)
                raise
            finally:
                self._active = False


def _fill(value):
    return SpotFill(**{**value, "fees": tuple(SpotFee(**f) for f in value["fees"])})


def _freeze_report(report):
    if (
        type(report) is not SpotReconciliation
        or not _projection_is_native(report)
        or not all(_native_fill(fill) for fill in report.fills)
    ):
        raise ValueError("Spot batch observation requires native DTOs")
    return deepcopy(report)


def _freeze_fills(fills):
    if type(fills) not in {list, tuple} or not all(_native_fill(fill) for fill in fills):
        raise ValueError("Spot batch observation requires native DTOs")
    return [_snapshot_fill(fill)[0] for fill in fills]


class SpotBatchJournal:
    """Journal port preserving original engine records in the selected v2 stream."""

    def __init__(self, owner):
        self.owner = owner
        self.session_id = owner._segment_id

    @property
    def sink(self):
        return self.owner._sink

    @property
    def sequence(self):
        return self.owner._sequence

    @property
    def checkpoint(self):
        return self.owner.checkpoint

    def write(self, kind, timestamp_ms, payload, **_):
        with self.owner._lock:
            return self.owner._append(kind, payload, event_timestamp_ms=timestamp_ms)["record_id"]


def _expand_state(payload, facts, reports):
    refs = payload["event_refs"]
    events = []
    for ref in refs:
        key, index, digest = ref
        fill = facts[(key, index)]
        if digest != _digest(fill):
            raise ValueError("Spot batch fact reference mismatch")
        events.append(fill)
    report = reports.get(payload["last_report_ref"])
    if payload["last_report_ref"] is not None and report is None:
        raise ValueError("Spot batch report reference missing")
    omitted = {
        "event_refs",
        "last_report_ref",
        "ledger_revision",
        "account",
        "ready",
        "flat_confirmed",
        "dust_only",
        "quote_reserved",
        "mark",
    }
    state = {k: deepcopy(v) for k, v in payload.items() if k not in omitted}
    state.update(events=events, last_report=deepcopy(report))
    normalized_report = (
        None
        if report is None
        else {k: v for k, v in report.items() if k not in {"revision", "fills"}}
    )
    state["observation_hash"] = content_sha256(
        {
            "context": state["context"],
            "report": normalized_report,
            "intents": state["intents"],
            "events": events,
            "protection_intents": state["protection_intents"],
            "close_id": state["close_id"],
            "cancel_attempted": state["cancel_attempted"],
        }
    )
    return state


def verify_spot_batch_archive(bundle, context, host):
    """Verify full v2 records, original financial facts and independent host head."""
    return _verify_spot_batch(deepcopy(bundle), deepcopy(context), host, incomplete=False)


def verify_spot_batch_prefix(bundle, context, host):
    """Verify the full selected prefix; a batch tail never certifies completion."""
    return _verify_spot_batch(deepcopy(bundle), deepcopy(context), host, incomplete=True)


def reconstruct_spot_batch_archive(bundle, context, host):
    """Rebuild a COMPLETE archive from authoritative original records and head.

    The host acknowledges the exact records-only input. The original verifier
    reconstructs all financial facts; this never promotes an incomplete prefix
    or clears its inhibition flags. Full export/restore remains a separate path.
    """
    if not _native_copy_projection(
        (bundle, context), finite=True, json_keys=True, _audit_free=True
    ):
        raise ValueError("Spot batch reconstruction requires native input")
    captured, context = _copy_native_data((bundle, context))
    execution = _verify_spot_batch(captured, context, host, incomplete=False, reconstruct=True)
    return {**captured, "execution": execution}


def _verify_spot_batch(bundle, context, host, *, incomplete, reconstruct=False):
    try:
        if bundle["profile"] != PROFILE or context["binding"]["observation_profile"] != PROFILE:
            raise ValueError("Spot batch archive profile mismatch")
        records, head = bundle["records"], bundle["checkpoint"]
        combined = context["binding"].get("phase_admission_profile") in PHASE_ADMISSION_PROFILES
        if (
            not records
            or (not incomplete and records[-1]["kind"] != "spot_state_v2")
            or head["profile"] != PROFILE
            or (not combined and head["sequence"] != len(records))
        ):
            raise ValueError("incomplete Spot batch archive")
        if incomplete or reconstruct:
            if set(bundle) != {"profile", "checkpoint", "records"}:
                raise ValueError(
                    "Spot batch prefix shape mismatch"
                    if incomplete
                    else "Spot batch complete records-only shape mismatch"
                )
            initial = next((r["payload"] for r in records if r["kind"] == "spot_state_v2"), None)
            if initial is None:
                raise ValueError("Spot batch prefix lacks acknowledged initial state")
            capital = initial["capital"]
        else:
            capital = bundle["execution"]["capital"]
        replay = SpotExecution(
            SimpleNamespace(spot_identity=SpotIdentity(**context["identity"])),
            session_id=context["session_id"],
            capital=capital,
            binding=context["binding"],
            emit=lambda *_: None,
        )
        previous, ordinal, facts, refs, reports, analytical_facts = None, 0, {}, [], {}, []
        state = None
        last_state, tail_kinds, mark = None, [], "1"
        segment, sequence, seen_segments = None, 0, set()
        restore_pending = False
        for index, record in enumerate(records):
            new_segment = record["segment_id"] != segment
            if new_segment:
                if not index and record["kind"] == "spot_restore_v2":
                    raise ValueError("Spot batch initial restore source missing")
                if record["segment_id"] in seen_segments:
                    raise ValueError("Spot batch repeated archive segment")
                if index:
                    if not combined or record["kind"] != "spot_restore_v2":
                        raise ValueError("Spot batch restore link missing")
                    link = record["payload"]
                    prior_head = dict(
                        profile=PROFILE, segment_id=segment, sequence=sequence, sha256=previous
                    )
                    if (
                        type(link) is not dict
                        or link.keys() != {"source_checkpoint", "source_sha256", "source_complete"}
                        or type(link["source_complete"]) is not bool
                        or link["source_checkpoint"] != prior_head
                        or last_state is None
                        or set(tail_kinds) - {"spot_fill_batch_v2", "spot_reconciliation_v2"}
                        or (link["source_complete"] and tail_kinds)
                    ):
                        raise ValueError("Spot batch restore source mismatch")
                    source = dict(profile=PROFILE, checkpoint=prior_head, records=records[:index])
                    if link["source_complete"]:
                        source["execution"] = state
                    if link["source_sha256"] != content_sha256(source):
                        raise ValueError("Spot batch restore source digest mismatch")
                    restore_pending = True
                segment, sequence, previous = record["segment_id"], 0, None
                seen_segments.add(segment)
            elif record["kind"] == "spot_restore_v2":
                raise ValueError("Spot batch restore link must start a new segment")
            elif restore_pending:
                if record["kind"] != "spot_state_v2":
                    raise ValueError("Spot batch restore state ACK missing")
                restore_pending = False
            sequence += 1
            value = {k: v for k, v in record.items() if k != "sha256"}
            if (
                record["version"] != PROFILE
                or record["context"] != context
                or record["record_id"] != f"{segment}:{sequence}"
                or record["sequence"] != sequence
                or record["previous_sha256"] != previous
                or record["sha256"] != _digest(value)
            ):
                raise ValueError("Spot batch record chain mismatch")
            previous = record["sha256"]
            kind, payload = record["kind"], record["payload"]
            tail_kinds.append(kind)
            if kind == "spot_fill_batch_v2":
                ordinal += 1
                if (
                    payload["ordinal"] != ordinal
                    or payload["revision_before"] != replay.ledger._revision
                    or not 0 < len(payload["fills"]) <= MAX_BATCH_FILLS
                    or len(payload["fills"]) != len(payload["digests"])
                ):
                    raise ValueError("Spot batch ordinal or revision mismatch")
                fills = []
                for index, (fill, digest) in enumerate(
                    zip(payload["fills"], payload["digests"], strict=True)
                ):
                    if digest != _digest(fill) or fill["event_id"] in replay.ledger.events:
                        raise ValueError("Spot batch conflicting or duplicate fact")
                    facts[(record["record_id"], index)] = fill
                    refs.append([record["record_id"], index, digest])
                    fills.append(_fill(fill))
                    if decimal_value(fill["quantity"] or "0"):
                        mark = fill["price"]
                    # Domain verification consumes typed facts, never fake legacy
                    # record IDs or a legacy hash-chain/archive identity.
                    analytical_facts.append({"kind": "fill", "payload": fill})
                replay._consume(fills)
                if payload["revision_after"] != replay.ledger._revision:
                    raise ValueError("Spot batch final revision mismatch")
            elif kind == "spot_reconciliation_v2":
                report = {k: deepcopy(v) for k, v in payload.items() if k != "fill_refs"}
                report["fills"] = []
                for key, index, digest in payload["fill_refs"]:
                    fill = facts[(key, index)]
                    if digest != _digest(fill):
                        raise ValueError("Spot batch report fact mismatch")
                    report["fills"].append(fill)
                if (
                    report["context"] != context
                    or report["identity"] != context["identity"]
                    or report["session_id"] != context["session_id"]
                    or report["complete"] is not True
                    or decimal_value(report["quote_balance"]) != replay.ledger.cash
                    or decimal_value(report["base_quantity"]) != replay.ledger.quantity
                ):
                    raise ValueError("Spot batch financial reconciliation mismatch")
                reports[record["record_id"]] = report
            elif kind == "spot_state_v2":
                if (
                    payload["event_refs"] != refs
                    or payload["context"] != context
                    or payload["binding"] != context["binding"]
                    or payload["identity"] != context["identity"]
                    or payload["session_id"] != context["session_id"]
                    or decimal_value(payload["capital"]) != replay.ledger.capital
                    or payload["ledger_revision"] != replay.ledger._revision
                    or payload["account"] != replay.ledger.snapshot(payload["mark"])
                ):
                    raise ValueError("Spot batch state financial/reference mismatch")
                state = _expand_state(payload, facts, reports)
                _verify_facts(state, analytical_facts)
                last_state, tail_kinds, mark = payload, [], payload["mark"]
            else:
                # Retain native coordinates for phase/head joins. Analytical
                # fill facts alone intentionally have no fabricated envelope.
                analytical_facts.append(record)
                if kind == "order_intent":
                    intent = BrokerOrderIntent(
                        **{f.name: payload[f.name] for f in fields(BrokerOrderIntent)}
                    )
                    if (
                        intent.session_id != context["session_id"]
                        or intent.metadata.get("spot_context") != context
                        or intent.target != SPOT_PRODUCTION
                        or intent.client_order_id in replay.intents
                    ):
                        raise ValueError("Spot batch order identity mismatch")
                    replay.intents[intent.client_order_id] = intent
                    if intent.role == "entry":
                        replay.entry_id = intent.client_order_id
                    elif intent.role == "flatten":
                        replay._close_id = intent.client_order_id
                elif kind == "spot_protection_intent":
                    replay.protection_intents.append(ProtectiveOrderIntent(**payload))
        if (
            previous != head["sha256"]
            or segment != head["segment_id"]
            or sequence != head["sequence"]
            or restore_pending
        ):
            raise ValueError("Spot batch exported state/head mismatch")
        if incomplete:
            if last_state is None or set(tail_kinds) - {
                "spot_fill_batch_v2",
                "spot_reconciliation_v2",
            }:
                raise ValueError("Spot batch prefix requires an interrupted observation suffix")
            payload = {
                **last_state,
                "event_refs": refs,
                "last_report_ref": None,
                "last_revision": None,
                "halted": True,
                "uncertain": True,
                "protection": None,
                "outside_bracket": replay._outside_bracket,
            }
            state = _expand_state(payload, facts, reports)
            _verify_facts(state, analytical_facts)
        elif not reconstruct and _digest(state) != _digest(bundle["execution"]):
            raise ValueError("Spot batch exported state/head mismatch")
        verifier = getattr(host, "verify_spot_restore", None)
        expected = content_sha256(bundle)
        if not callable(verifier) or verifier(deepcopy(bundle)) != expected:
            raise ValueError("Spot batch requires authoritative host head")
        if incomplete:
            return {
                "execution": deepcopy(state),
                "mark": mark,
                "complete": False,
                "source_checkpoint": deepcopy(head),
            }
        return deepcopy(state)
    except (KeyError, TypeError, AttributeError, IndexError) as exc:
        raise ValueError("incomplete Spot batch archive") from exc
