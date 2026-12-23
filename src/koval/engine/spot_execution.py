"""Serialized Spot lifecycle driven exclusively by host-supplied venue evidence."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, fields, replace
from decimal import Decimal
from types import MethodType

from koval.engine.broker import BrokerOrderIntent, ProtectiveOrderIntent
from koval.engine.client_order_id import make_client_order_id
from koval.engine.run_identity import (
    _copy_native_data,
    _native_copy_projection,
    _native_deepcopy_is_source,
    _native_json_projection_depth,
    _owned_content_sha256,
    _source_function,
    _source_function_matches,
    _source_owned_methods,
    content_sha256,
)
from koval.engine.spot_account import (
    _LEDGER_PREPARE,
    SpotLedger,
    decimal_value,
    spot_decimal_context,
)
from koval.engine.spot_contract import (
    SPOT_PRODUCTION,
    SpotFee,
    SpotFill,
    SpotIdentity,
    SpotProtection,
    SpotReconciliation,
    _spot_json_classes_original,
)
from koval.engine.spot_control import SpotControls, SpotPhasePending

_NATIVE_EMITTER_SOURCE = None


def _declare_native_emitter(owner_type, function):
    """Bind the sole source owner along the existing import direction."""
    global _NATIVE_EMITTER_SOURCE
    if _NATIVE_EMITTER_SOURCE is None:
        _NATIVE_EMITTER_SOURCE = (owner_type, _source_function(function))
    elif not (
        _NATIVE_EMITTER_SOURCE[0] is owner_type
        and _source_function_matches(function, _NATIVE_EMITTER_SOURCE[1])
    ):
        raise RuntimeError("native Spot emitter source already declared")


_PROJECTION_RECORDS = (
    SpotIdentity,
    SpotFee,
    SpotFill,
    SpotProtection,
    SpotReconciliation,
    BrokerOrderIntent,
    ProtectiveOrderIntent,
)


def _projection_json_depth(value, *, _audit_free=False):
    # The batch view owner checks class provenance before inspecting any live
    # data. A late function-code audit must not invalidate that data.
    if not _audit_free and not _spot_json_classes_original():
        return None
    return _native_json_projection_depth(
        value, record_types=_PROJECTION_RECORDS, _audit_free=_audit_free
    )


def _projection_is_native(value, *, _audit_free=False):
    """Select detached native projections without invoking unknown copy hooks.

    This is only an optimization selector. Other types, cycles and deep inputs
    keep the original asdict/deepcopy path and its acceptance/error behavior.
    """
    return _native_copy_projection(
        value,
        _audit_free=_audit_free,
        record_types=(
            SpotIdentity,
            SpotFee,
            SpotFill,
            SpotProtection,
            SpotReconciliation,
            BrokerOrderIntent,
            ProtectiveOrderIntent,
        ),
    )


_NATIVE_PROJECTION_SCALARS = frozenset({str, int, float, bool, type(None)})


def _asdict_native(value):
    """Project an already proved native DTO graph with std-asdict semantics.

    No memo: mutable aliases expand independently at every occurrence, just as
    asdict does. All declared fields remain, including inherited/raw fields.
    Unknown graphs must use asdict instead of entering this private helper.
    """
    kind = type(value)
    if kind is str or kind is int or kind is float or kind is bool or value is None:
        return value
    if kind is dict:
        return {
            k if type(k) in _NATIVE_PROJECTION_SCALARS else _asdict_native(k): v
            if type(v) in _NATIVE_PROJECTION_SCALARS
            else _asdict_native(v)
            for k, v in value.items()
        }
    if kind is list:
        return [
            item if type(item) in _NATIVE_PROJECTION_SCALARS else _asdict_native(item)
            for item in value
        ]
    if kind is tuple:
        return tuple(
            item if type(item) in _NATIVE_PROJECTION_SCALARS else _asdict_native(item)
            for item in value
        )
    return {
        f.name: item
        if type(item := getattr(value, f.name)) in _NATIVE_PROJECTION_SCALARS
        else _asdict_native(item)
        for f in fields(value)
    }


# Even atomic-aware stdlib versions recurse per scalar. Only an already proved
# exact native graph may skip those calls; every compound occurrence still gets
# its independent asdict projection, with the original recursion frame shape.
_NATIVE_ASDICT = _asdict_native


class SpotExecution:
    """Internal coordinator; hosts use LiveEngine's public Spot methods.

    All calls must be serialized by the host. There are no automatic mutation
    retries. A reconciliation report is a host attestation, not venue transport.
    """

    def __init__(
        self,
        broker,
        *,
        session_id,
        capital,
        binding,
        emit,
        account=None,
        emit_owned=None,
        admit_phase=None,
    ):
        self.broker = broker
        self.session_id = session_id
        self.identity = broker.spot_identity
        self.production = self.identity.target == SPOT_PRODUCTION
        self.binding = deepcopy(binding)
        self.context = {
            "identity": asdict(self.identity),
            "session_id": session_id,
            "binding": deepcopy(binding),
        }
        self.id_namespace = (
            self.identity.target + ":" + content_sha256(self.context)
            if self.production
            else self.identity.target
        )
        self.halt_reason = None
        self.last_report = None
        self.protection_acks = []
        self.order_acks = []
        self.emit = emit
        self._emit_owned = emit_owned
        self.ledger = SpotLedger(self.identity, capital, account)
        self.intents: dict[str, BrokerOrderIntent] = {}
        self.protection_intents: list[ProtectiveOrderIntent] = []
        self.protection: SpotProtection | None = None
        self.entry_id: str | None = None
        self.pending = False
        self.ready = False
        self.halted = False
        self.uncertain = False
        self.flat_confirmed = False
        self.dust_only = False
        self.close_attempted = False
        self.cancel_attempted: set[str] = set()
        self.persistence_failed = False
        self.last_revision: str | None = None
        self.quote_reserved = decimal_value("0")
        self._outside_bracket = False
        self._close_id = None
        self.closed_entries: set[str] = set()
        self.cycle_baseline = {"realized": "0", "fees": "0", "event_count": 0}
        self.restored = False
        self.controls = SpotControls(self)
        self._admit_phase = admit_phase

    def _write(self, kind, payload, *, _owned_payload=False, _payload_json_depth=None):
        try:
            if _payload_json_depth is not None and (
                _owned_payload is not True or not _json_source_owner(self)
            ):
                _payload_json_depth = None
            if _owned_payload and self._emit_owned is not None:
                emitter = self._emit_owned
                source = _NATIVE_EMITTER_SOURCE
                if (
                    _payload_json_depth is not None
                    and source is not None
                    and type(emitter) is MethodType
                    and _source_function_matches(emitter.__func__, source[1])
                    and _source_owned_methods(
                        emitter.__self__, source[0], (), attributes=("_spot",)
                    )
                    and emitter.__self__._spot is self
                ):
                    emitter(kind, payload, _payload_json_depth=_payload_json_depth)
                else:
                    emitter(kind, payload)
            else:
                self.emit(kind, payload if _owned_payload else deepcopy(payload))
        except Exception:
            self.persistence_failed = True
            self._halt()
            raise

    def _halt(self):
        self.halted = True
        self.uncertain = True
        self.ready = False
        self.flat_confirmed = False

    def _validate_context(self, context):
        if self.production and context != self.context:
            raise ValueError("Spot execution context mismatch")

    def halt_entries(self, reason):
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Spot halt reason is required")
        self.halted = True
        if self.persistence_failed:
            raise RuntimeError("Spot storage failed; restore a fresh engine")
        if self.halt_reason is None:
            self._write("spot_halt", {"reason": reason})
            self.halt_reason = reason
        self._save()

    def _external_call(self, callback, *args):
        """External callbacks cannot certify an engine-acknowledged phase."""
        try:
            return callback(*args)
        except SpotPhasePending as exc:
            if self.binding.get("phase_admission_profile") is not None:
                self.persistence_failed = True
                self._halt()
                raise RuntimeError("external Spot callback cannot acknowledge pending") from exc
            raise

    def observe(self, *, poll_fills=None, reconcile_spot=None):
        """Consume attributable evidence without any place/cancel or evaluation."""
        if self.persistence_failed:
            raise RuntimeError("Spot storage failed; restore a fresh engine")
        try:
            poll = self.broker.poll_fills if poll_fills is None else poll_fills
            self._consume(self._external_call(poll, self.session_id))
            report = self._report() if reconcile_spot is None else self._report(reconcile_spot)
            was_ready = self.ready
            self.protection = None
            self.ready = False
            self.uncertain = bool(report.unknown_request_ids)
            if self.pending or report.unknown_request_ids:
                self.halted = True
            elif self.ledger.quantity:
                try:
                    self._validate_protection(report.protection, report.open_order_ids)
                except RuntimeError:
                    self.halted = True
                else:
                    self.protection = report.protection
                    # Reading a valid position is not a reason to stop trading.
                    self.ready = was_ready
            elif self.flat_confirmed:
                self.ready = True
            self._save()
        except Exception:
            self._halt()
            raise

    def _save(self):
        depth = (
            self._native_state_projection(_json_depth=True) if _json_source_owner(self) else None
        )
        if depth is not None:
            self._write(
                "spot_state",
                self.export_state(_native=True, _json_depth=depth),
                _owned_payload=True,
                _payload_json_depth=depth,
            )
            return
        native = self._native_state_projection()
        self._write("spot_state", self.export_state(_native=native), _owned_payload=native)

    def observation_hash(self, *, _native=None, _vectors=None, _json_depth=None, _audit_free=False):
        if _native is None and _json_source_owner(self):
            _json_depth = self._native_state_projection(_json_depth=True)
            if _json_depth is not None:
                _native = True
        if _native is None:
            _native = (
                self._emit_owned is not None
                and type(self.cancel_attempted) is set
                and _projection_is_native(
                    (
                        self.context,
                        self.last_report,
                        self.intents,
                        self.ledger.events,
                        self.protection_intents,
                        self._close_id,
                        tuple(self.cancel_attempted),
                    )
                )
            )
        report = self.last_report
        project = _NATIVE_ASDICT if _native else asdict
        if _native and type(report) is SpotReconciliation:
            # Project the excluded vector out before asdict traverses it. Keep
            # the original path for subclasses with their own construction rules.
            report = replace(report, fills=())
        report = project(report) if report else None
        if report:
            # Acquisition revision changes on reads, financial/order facts do not.
            report.pop("revision")
            report.pop("fills")
        hasher = _owned_content_sha256 if _native else content_sha256
        preimage = {
            "context": self.context,
            "report": report,
            "intents": _vectors["intents"]
            if _native and _vectors is not None
            else [project(i) for i in self.intents.values()],
            "events": _vectors["events"]
            if _native and _vectors is not None
            else [project(f) for f in self.ledger.events.values()],
            "protection_intents": _vectors["protection_intents"]
            if _native and _vectors is not None
            else [project(i) for i in self.protection_intents],
            "close_id": self._close_id,
            "cancel_attempted": sorted(self.cancel_attempted),
        }
        if _audit_free:
            return hasher(preimage, _native=True)
        if _native and _json_depth is not None:
            return hasher(preimage, _native_depth=_json_depth)
        return hasher(preimage)

    @spot_decimal_context
    def affordable(self, intent: BrokerOrderIntent) -> bool:
        """Local cash check at the decision price; no venue price is implied."""
        quantity = decimal_value(intent.quantity, positive=True)
        return quantity * decimal_value(intent.price, positive=True) <= self.ledger.cash

    @spot_decimal_context
    def submit(self, intent: BrokerOrderIntent):
        if self.halted or not self.ready or self.pending or self.ledger.quantity:
            raise RuntimeError("Spot entries halted or reconciliation required")
        if (
            intent.session_id != self.session_id
            or intent.symbol != self.identity.symbol
            or intent.target != self.identity.target
            or intent.side != "buy"
            or intent.order_type != "market"
            or intent.role != "entry"
            or intent.client_order_id in self.intents
        ):
            raise ValueError("invalid Spot market entry intent")
        self._validate_context(intent.metadata.get("spot_context"))
        quantity = decimal_value(intent.quantity, positive=True)
        price = decimal_value(intent.price, positive=True)
        stop = decimal_value(intent.stop_price, positive=True)
        target = decimal_value(intent.target_price, positive=True)
        if not stop < price < target or quantity * price > self.ledger.cash:
            raise ValueError("invalid Spot bracket or insufficient quote cash")
        self.flat_confirmed = False
        try:
            self.cycle_baseline = {
                "realized": str(self.ledger.realized),
                "fees": str(self.ledger.valued_fees),
                "event_count": len(self.ledger.events),
            }
            self._outside_bracket = False
            self._close_id = None
            self.close_attempted = False
            self._write("order_intent", asdict(intent))
            self.intents[intent.client_order_id] = deepcopy(intent)
            self.entry_id = intent.client_order_id
            self.pending = True
            ack = self._external_call(self.broker.submit_entry, intent)
            self._ack(ack, intent)
            if ack.status == "rejected":
                self._halt()
            self._save()
        except Exception:
            self._halt()
            raise

    def _ack(self, ack, intent):
        if (
            ack.session_id != self.session_id
            or ack.client_order_id != intent.client_order_id
            or ack.target != self.identity.target
            or ack.status not in {"accepted", "filled", "rejected"}
        ):
            raise ValueError("invalid Spot acknowledgement")
        self._validate_context(ack.metadata.get("spot_context"))
        self._write("order_ack", asdict(ack))
        self.order_acks.append(asdict(ack))

    def _known_role(self, client_id):
        if client_id in self.intents:
            return self.intents[client_id].role
        for intent in self.protection_intents:
            if client_id == intent.stop_client_order_id:
                return "stop"
            if client_id == intent.target_client_order_id:
                return "target"
        return None

    @spot_decimal_context
    def _consume(self, fills, *, _incomplete=None):
        # Hosts order execution deltas causally. Zero-quantity OCO terminal
        # events may precede the sibling execution in the same batch.
        # One order commonly fills across several trades. Only an order whose
        # last delta in this batch is not "filled" is actually left incomplete.
        incomplete = set() if _incomplete is None else _incomplete
        for fill in fills:
            if (
                not isinstance(fill, SpotFill)
                or fill.session_id != self.session_id
                or fill.symbol != self.identity.symbol
                or self._known_role(fill.client_order_id) != fill.role
                or not fill.exchange_order_id
            ):
                raise ValueError("unattributed Spot fill")
            self._validate_context(fill.metadata.get("spot_context"))
            if fill.event_id in self.ledger.events:
                if self.ledger.events[fill.event_id] != fill:
                    raise ValueError("conflicting Spot event_id")
                continue
            if decimal_value(fill.quantity or "0"):
                current_ids = {self.entry_id, self._close_id}
                current_ids.update(
                    v["intent"]["client_order_id"] for v in self.controls.disposals.values()
                )
                for protection in self.protection_intents:
                    if protection.entry_client_order_id == self.entry_id:
                        current_ids.update(
                            (protection.stop_client_order_id, protection.target_client_order_id)
                        )
                if fill.client_order_id not in current_ids:
                    raise ValueError("execution belongs to a retired Spot cycle")
            stop = "0"
            if fill.role == "entry":
                intent = self.intents[fill.client_order_id]
                stop = intent.stop_price
                total = self.ledger.entry_quantity(fill.client_order_id) + decimal_value(
                    fill.quantity or "0"
                )
                if total > decimal_value(intent.quantity):
                    raise ValueError("Spot entry exceeds requested quantity")
            # Validate atomically before the durable event and the live account.
            plan = self.ledger._prepare(fill, stop_price=stop)
            # Preparation proved this actual snapshot; no callback or mutable
            # source access intervenes before the immediate native projection.
            native = self._emit_owned is not None and plan.native
            project = _NATIVE_ASDICT if native else asdict
            self._write("fill", project(plan.fill), _owned_payload=native)
            try:
                self.ledger._commit(plan)
            except Exception:
                # An acknowledged fill cannot safely be consumed again after
                # a failed or stale live transition. Recover a fresh instance.
                self.persistence_failed = True
                self._halt()
                raise
            if decimal_value(fill.quantity or "0") and (self.production or fill.role == "entry"):
                if fill.status == "filled":
                    incomplete.discard(fill.client_order_id)
                else:
                    incomplete.add(fill.client_order_id)
            if any(
                fee.asset not in {self.identity.base_asset, self.identity.quote_asset}
                and decimal_value(fee.quantity)
                for fee in fill.fees
            ):
                self.halted = True
            if fill.role == "entry" and decimal_value(fill.quantity or "0"):
                intent = self.intents[fill.client_order_id]
                if (
                    not decimal_value(intent.stop_price)
                    < decimal_value(fill.price)
                    < decimal_value(intent.target_price)
                ):
                    self._outside_bracket = True
        if incomplete and _incomplete is None:
            self.halted = True

    def _only_dust(self, report):
        """Inventory under the venue's verified step cannot be sold; it is not flat.

        The step comes from this cycle's acknowledged protection. Without one,
        a remainder stays ordinary unprotected exposure.
        """
        intent = self.protection_intents[-1] if self.protection_intents else None
        ack = self.protection_acks[-1] if self.protection_acks else None
        if (
            not ack
            or intent is None
            or intent.entry_client_order_id != self.entry_id
            or not self.ledger.quantity
            or report.open_order_ids
            or self.pending
            or report.unknown_request_ids
            or not _native_copy_projection(ack, finite=True)
        ):
            return False
        try:
            protection = SpotProtection(**ack)
            _, _, step = self._protection_terms(
                protection,
                (protection.stop_client_order_id, protection.target_client_order_id),
                coverage_quantity=decimal_value(intent.quantity, positive=True),
            )
        except (KeyError, TypeError, ValueError, RuntimeError):
            # Receipt history includes rejected ACKs. They remain archived but
            # cannot justify skipping ordinary containment of held inventory.
            return False
        return bool(step and self.ledger.quantity < step)

    def _report(self, reconcile_spot=None):
        read = self.broker.reconcile_spot if reconcile_spot is None else reconcile_spot
        report = self._external_call(read, self.session_id, list(self.intents.values()))
        if (
            not isinstance(report, SpotReconciliation)
            or report.identity != self.identity
            or report.session_id != self.session_id
            or not report.complete
            or not report.revision
        ):
            raise RuntimeError("complete Spot reconciliation required")
        self._validate_context(report.context)
        if self.production and (
            set(report.open_order_ids) & set(report.terminal_order_ids)
            or len(set(report.terminal_order_ids)) != len(report.terminal_order_ids)
        ):
            raise ValueError("conflicting Spot terminal evidence")
        self._consume(report.fills)
        if self.production:
            unresolved = (
                set(self.intents) - set(report.open_order_ids) - set(report.terminal_order_ids)
            )
            for intent in self.protection_intents:
                children = {intent.stop_client_order_id, intent.target_client_order_id}
                active = (
                    report.protection is not None
                    and report.protection.stop_client_order_id == intent.stop_client_order_id
                    and report.protection.target_client_order_id == intent.target_client_order_id
                    and children.issubset(report.open_order_ids)
                )
                if not active and not (
                    children.issubset(report.terminal_order_ids)
                    and intent.metadata["list_client_order_id"] in report.terminal_list_ids
                ):
                    unresolved.add(intent.metadata["list_client_order_id"])
            if self.ledger.events and not report.fees_complete:
                unresolved.add("unreconciled-fees")
            report = replace(
                report,
                unknown_request_ids=tuple(sorted(set(report.unknown_request_ids) | unresolved)),
            )
        if (
            decimal_value(report.quote_balance) != self.ledger.cash
            or decimal_value(report.base_quantity) != self.ledger.quantity
        ):
            raise RuntimeError("Spot account reconciliation mismatch")
        if len(set(report.open_order_ids)) != len(report.open_order_ids):
            raise ValueError("duplicate Spot open order identity")
        active_orders = {self.entry_id, self._close_id}
        active_orders.update(
            v["intent"]["client_order_id"] for v in self.controls.disposals.values()
        )
        for intent in self.protection_intents:
            if intent.entry_client_order_id == self.entry_id:
                active_orders.update((intent.stop_client_order_id, intent.target_client_order_id))
        for client_id in report.open_order_ids:
            if self._known_role(client_id) is None or client_id not in active_orders:
                raise RuntimeError("unknown Spot open order")
        if any(
            self._known_role(client_id) != "entry" or client_id not in report.open_order_ids
            for client_id in report.pending_entry_ids
        ):
            raise RuntimeError("invalid pending Spot entry identity")
        if any(
            self._known_role(client_id) == "entry" and client_id not in report.pending_entry_ids
            for client_id in report.open_order_ids
        ):
            raise RuntimeError("pending Spot entry omitted from reconciliation")
        self.pending = bool(report.pending_entry_ids)
        reserved = decimal_value(report.quote_reserved)
        if reserved > self.ledger.cash or (reserved and not self.pending):
            raise RuntimeError("invalid Spot quote reservation")
        self.quote_reserved = reserved
        self.last_revision = report.revision
        self.flat_confirmed = (
            self.ledger.quantity == 0
            and not report.open_order_ids
            and not self.pending
            and not report.unknown_request_ids
        )
        self._record_report(report)
        self.dust_only = self._only_dust(report)
        if self.dust_only:
            self.halted = True
        if self.flat_confirmed or self.dust_only:
            self._complete_trade()
        return report

    def _record_report(self, report):
        # Fill callbacks have finished. Select against the current full report,
        # without reusing a proof acquired before arbitrary callback code.
        depth = _projection_json_depth(report) if _json_source_owner(self) else None
        native = depth is not None or (
            self._emit_owned is not None and _projection_is_native(report)
        )
        project = _NATIVE_ASDICT if native else asdict
        if depth is not None:
            self._write(
                "spot_reconciliation",
                project(report),
                _owned_payload=True,
                _payload_json_depth=depth,
            )
        else:
            self._write("spot_reconciliation", project(report), _owned_payload=native)
        self.last_report = deepcopy(report)

    def reconcile(self, *, reconcile_spot=None):
        """Read-only restoration gate; it never submits or repairs orders."""
        if self.persistence_failed:
            raise RuntimeError("Spot storage failed; restore a fresh engine")
        try:
            report = self._report() if reconcile_spot is None else self._report(reconcile_spot)
            if self.production and report.unknown_request_ids:
                raise RuntimeError("Spot request outcome unknown; observation required")
            if self.pending:
                raise RuntimeError("Spot entry pending; cancel/reconcile before resume")
            if self.dust_only:
                self.protection = None
            elif self.ledger.quantity:
                self._validate_protection(report.protection, report.open_order_ids)
                self.protection = report.protection
            elif report.open_order_ids:
                raise RuntimeError("Spot orders remain after inventory is flat")
            else:
                self.protection = None
            self.uncertain = False
            self.ready = True
            self._save()
            return self.export_state()
        except Exception:
            self._halt()
            raise

    def poll(self):
        if self.persistence_failed:
            raise RuntimeError("Spot storage failed; restore a fresh engine")
        if self.controls.terminal:
            self.observe()
            return
        try:
            self._consume(self._external_call(self.broker.poll_fills, self.session_id))
            report = self._report()
            if self.production and report.unknown_request_ids:
                raise RuntimeError("Spot request outcome unknown; observation required")
            if self.pending and (self.ledger.quantity or (self.production and self.halted)):
                self.halted = True
                for client_id in report.pending_entry_ids:
                    if client_id not in self.cancel_attempted:
                        self._write("spot_cancel_entry", {"client_order_id": client_id})
                        self.cancel_attempted.add(client_id)
                        self._external_call(
                            self.broker.cancel_entry,
                            self.identity.symbol,
                            self.session_id,
                            client_id,
                        )
                report = self._report()
                if self.production and report.unknown_request_ids:
                    raise RuntimeError("Spot cancellation outcome unknown; observation required")
                if self.pending:
                    raise RuntimeError("Spot entry remains pending after cancellation")
            if self.pending:
                self._save()
                return
            if self.ledger.quantity == 0:
                if report.open_order_ids:
                    raise RuntimeError("Spot terminal orders are not reconciled")
                self.protection = None
            elif self.dust_only:
                self.protection = None
            elif self._outside_bracket:
                self.close()
            elif report.protection is not None:
                try:
                    self._validate_protection(report.protection, report.open_order_ids)
                except Exception:
                    self.close()
                    raise
                self.protection = report.protection
            elif self.protection is not None or self.close_attempted:
                self.close()
            else:
                if self.restored or any(
                    p.entry_client_order_id == self.entry_id for p in self.protection_intents
                ):
                    self.close()
                else:
                    self._protect(report)
            self.uncertain = False
            self._save()
        except Exception:
            self._halt()
            raise

    @spot_decimal_context
    def _protection_terms(self, protection, open_order_ids, *, coverage_quantity):
        if not isinstance(protection, SpotProtection) or not self.protection_intents:
            raise RuntimeError("Spot linked protection unavailable")
        self._validate_context(protection.context)
        intent = self.protection_intents[-1]
        if (
            intent.entry_client_order_id != self.entry_id
            or protection.session_id != self.session_id
            or protection.symbol != self.identity.symbol
            or not protection.order_list_id
            or protection.stop_client_order_id != intent.stop_client_order_id
            or protection.target_client_order_id != intent.target_client_order_id
            or protection.stop_client_order_id == protection.target_client_order_id
            or set(open_order_ids) != {intent.stop_client_order_id, intent.target_client_order_id}
        ):
            raise RuntimeError("invalid Spot linked protection identity or prices")
        stop = decimal_value(protection.stop_price, positive=True)
        target = decimal_value(protection.target_price, positive=True)
        tick = decimal_value(protection.price_tick)
        requested_stop = decimal_value(intent.stop_price, positive=True)
        requested_target = decimal_value(intent.target_price, positive=True)
        if tick:
            valid_prices = (
                stop % tick == 0
                and target % tick == 0
                and 0 <= stop - requested_stop < tick
                and 0 <= requested_target - target < tick
            )
        else:
            valid_prices = stop == requested_stop and target == requested_target
        if not valid_prices or not stop < self.ledger.cost / self.ledger.quantity < target:
            raise RuntimeError("Spot protection changes requested price rules")
        quantity = decimal_value(protection.quantity, positive=True)
        dust = decimal_value(protection.dust_quantity)
        step = decimal_value(protection.quantity_step)
        if (
            quantity + dust != coverage_quantity
            or (step and (quantity % step != 0 or dust >= step))
            or (dust and (not protection.dust_reason or not step))
        ):
            raise RuntimeError("Spot protection does not cover confirmed net inventory")
        return stop, dust, step

    def _validate_protection(self, protection, open_order_ids):
        stop, dust, _ = self._protection_terms(
            protection, open_order_ids, coverage_quantity=self.ledger.quantity
        )
        if dust:
            self.halted = True
        current = self.ledger.account.snapshot().open_position
        if current is not None and float(stop) > current.current_stop:
            self.ledger.account.on_stop_update(float(stop))

    def _protect(self, report):
        if self.production and report.unknown_request_ids:
            raise RuntimeError("Spot request outcome unknown; observation required")
        if report.open_order_ids or self.entry_id is None:
            raise RuntimeError("cannot protect Spot inventory with unreconciled orders")
        entry = self.intents[self.entry_id]
        number = len(self.protection_intents) + 1
        intent = ProtectiveOrderIntent(
            self.session_id,
            self.entry_id,
            make_client_order_id(
                self.session_id, f"spot-protection-{number}", self.id_namespace, "stop"
            ),
            make_client_order_id(
                self.session_id, f"spot-protection-{number}", self.id_namespace, "target"
            ),
            self.identity.symbol,
            "sell",
            str(self.ledger.quantity),
            entry.stop_price,
            entry.target_price,
            self.identity.target,
            reduce_only=False,
            metadata={
                "spot_context": deepcopy(self.context),
                "list_client_order_id": make_client_order_id(
                    self.session_id, f"spot-protection-{number}", self.id_namespace, "list"
                ),
            }
            if self.production
            else {},
        )
        self._write("spot_protection_intent", asdict(intent))
        self.protection_intents.append(intent)
        try:
            ack = self._external_call(self.broker.place_spot_protection, intent)
            self._validate_context(ack.context)
            self._write("spot_protection_ack", asdict(ack))
            self.protection_acks.append(asdict(ack))
            self._validate_protection(ack, (ack.stop_client_order_id, ack.target_client_order_id))
            if self._admit_phase is not None:
                self._admit_phase("protection_confirmation")
            # Reconciliation may already contain executions newer than the receipt.
            report = self._report()
            if self.production and report.unknown_request_ids:
                raise RuntimeError("Spot protection outcome unknown; observation required")
            if self.flat_confirmed:
                self.protection = None
                return
            self._validate_protection(report.protection, report.open_order_ids)
            if report.protection.order_list_id != ack.order_list_id:
                raise RuntimeError("Spot protection acknowledgement disagrees with reconciliation")
            self.protection = report.protection
        except SpotPhasePending:
            raise
        except Exception:
            if not self.persistence_failed:
                self.close()
            raise

    def close(self):
        """One recorded emergency/stop attempt; only fresh evidence proves flat."""
        self.halted = True
        self.ready = False
        if self.persistence_failed:
            raise RuntimeError("Spot storage failed; host reconciliation required")
        if self.controls.terminal:
            return
        try:
            if self._admit_phase is not None:
                self._admit_phase("pre_close")
            if self.production:
                # Resolve unknown lists/requests by original identities before
                # allowing any cancellation or SELL.
                before = self._report()
                if before.unknown_request_ids:
                    raise RuntimeError("Spot request outcome unknown; closure unconfirmed")
            if not self.close_attempted and not self.dust_only:
                self._write("spot_cancel_all", {"symbol": self.identity.symbol})
                self.close_attempted = True
                self._external_call(self.broker.cancel_all, self.identity.symbol, self.session_id)
            report = self._report()
            if (
                self.pending
                or report.open_order_ids
                or (self.production and report.unknown_request_ids)
            ):
                raise RuntimeError("Spot cancellation unconfirmed; closure unconfirmed")
            if self.flat_confirmed or self.dust_only:
                self.protection = None
                self.uncertain = False
                self._save()
                return
            # A previously submitted exit is never blindly submitted again.
            if self._close_id is None:
                close_name = f"spot-close-{len(self.intents)}"
                client_id = make_client_order_id(
                    self.session_id, close_name, self.id_namespace, "flatten"
                )
                intent = BrokerOrderIntent(
                    self.session_id,
                    close_name,
                    client_id,
                    self.identity.symbol,
                    "sell",
                    "market",
                    str(self.ledger.quantity),
                    self.identity.target,
                    role="flatten",
                    metadata={"spot_context": deepcopy(self.context)} if self.production else {},
                )
                self._write("order_intent", asdict(intent))
                self.intents[client_id] = intent
                self._close_id = client_id
                self._ack(self._external_call(self.broker.submit_exit, intent), intent)
                if self._admit_phase is not None:
                    self._admit_phase("exit_observation")
            self._consume(self._external_call(self.broker.poll_fills, self.session_id))
            report = self._report()
            if not self.flat_confirmed and not self.dust_only:
                raise RuntimeError("Spot closure unconfirmed")
            self.protection = None
            self.uncertain = False
            self._save()
        except Exception:
            self._halt()
            raise

    @spot_decimal_context
    def _complete_trade(self):
        if self.entry_id is None or self.entry_id in self.closed_entries:
            return
        events = list(self.ledger.events.values())[self.cycle_baseline["event_count"] :]
        buys = [f for f in events if f.role == "entry" and decimal_value(f.quantity or "0")]
        sells = [f for f in events if f.role != "entry" and decimal_value(f.quantity or "0")]
        if not buys or not sells:
            return
        from decimal import Decimal

        gross = self.ledger.realized - Decimal(self.cycle_baseline["realized"])
        fees = self.ledger.valued_fees - Decimal(self.cycle_baseline["fees"])
        unknown = sorted(
            {
                fee.asset
                for f in events
                for fee in f.fees
                if decimal_value(fee.quantity)
                and fee.asset not in {self.identity.base_asset, self.identity.quote_asset}
            }
        )
        bought = sum(decimal_value(f.quantity) for f in buys)
        sold = sum(decimal_value(f.quantity) for f in sells)
        record = {
            "entry_client_order_id": self.entry_id,
            "direction": "long",
            "entry_price": float(
                sum(decimal_value(f.quantity) * decimal_value(f.price) for f in buys) / bought
            ),
            "exit_price": float(
                sum(decimal_value(f.quantity) * decimal_value(f.price) for f in sells) / sold
            ),
            "size": float(sold),
            "gross_entry_quantity": str(bought),
            "pnl": None if unknown else float(gross - fees),
            "gross_pnl": float(gross),
            "commission": float(fees),
            "valuation_complete": not unknown,
            "unvalued_fee_assets": unknown,
            "reason": sells[-1].role,
            "entry_timestamp_ms": buys[0].timestamp_ms,
            "exit_timestamp_ms": sells[-1].timestamp_ms,
            "flat_confirmed": self.flat_confirmed,
        }
        self._write("trade", record)
        self.closed_entries.add(self.entry_id)

    def _native_state_projection(
        self, *, _json_depth=False, _require_legacy_emitter=True, _audit_free=False
    ):
        if (
            (_require_legacy_emitter and self._emit_owned is None)
            or type(self.cancel_attempted) is not set
            or type(self.closed_entries) is not set
        ):
            return None if _json_depth else False
        if _json_depth:
            # These regions remain raw in export/hash. DTO eligibility applies
            # only to fields that actually pass through the native projector.
            raw = (
                self.session_id,
                self.binding,
                self.entry_id,
                self.halted,
                self.uncertain,
                self.close_attempted,
                tuple(self.cancel_attempted),
                self.last_revision,
                self._close_id,
                tuple(self.closed_entries),
                self.cycle_baseline,
                self.context,
                self.halt_reason,
                self.pending,
                self.protection_acks,
                self.order_acks,
                self._outside_bracket,
                self.controls.disposals,
                self.controls.terminal,
            )
            raw_depth = _native_json_projection_depth(raw, _audit_free=_audit_free)
            if raw_depth is None:
                return None
            projected_depth = _projection_json_depth(
                (
                    self.identity,
                    self.intents,
                    self.protection_intents,
                    self.ledger.events,
                    self.protection,
                    self.last_report,
                ),
                _audit_free=_audit_free,
            )
            return None if projected_depth is None else max(raw_depth, projected_depth)
        sources = (
            self.identity,
            self.session_id,
            self.binding,
            self.intents,
            self.protection_intents,
            self.ledger.events,
            self.entry_id,
            self.halted,
            self.uncertain,
            self.close_attempted,
            tuple(self.cancel_attempted),
            self.last_revision,
            self._close_id,
            tuple(self.closed_entries),
            self.cycle_baseline,
        )
        if self.production:
            sources += (
                self.context,
                self.halt_reason,
                self.pending,
                self.protection,
                self.protection_acks,
                self.order_acks,
                self.last_report,
                self._outside_bracket,
                self.controls.disposals,
                self.controls.terminal,
            )
        return (
            _projection_is_native(sources, _audit_free=True)
            if _audit_free
            else _projection_is_native(sources)
        )

    def export_state(self, *, _native=None, _json_depth=None, _audit_free=False):
        # Check original sources before asdict: opaque deepcopy hooks can return
        # borrowed native containers. Unknown shapes retain the complete legacy
        # projection and outer deepcopy, including its hook ordering.
        if _native is None:
            if _json_source_owner(self):
                _json_depth = self._native_state_projection(_json_depth=True)
            _native = _json_depth is not None or self._native_state_projection()
        project = _NATIVE_ASDICT if _native else asdict
        copied = _copy_native_data if _audit_free else deepcopy
        # Only this proved native, callback-free export reuses detached vectors
        # in its own read-only hash preimage. Nothing is cached across calls.
        vectors = (
            {
                "intents": [project(i) for i in self.intents.values()],
                "protection_intents": [project(i) for i in self.protection_intents],
                "events": [project(f) for f in self.ledger.events.values()],
            }
            if _native and self.production
            else None
        )
        state = {
            "version": 2 if self.production else 1,
            "identity": project(self.identity),
            "session_id": self.session_id,
            "capital": str(self.ledger.capital),
            "binding": self.binding,
            "intents": vectors["intents"]
            if vectors is not None
            else [project(i) for i in self.intents.values()],
            "protection_intents": vectors["protection_intents"]
            if vectors is not None
            else [project(i) for i in self.protection_intents],
            "events": vectors["events"]
            if vectors is not None
            else [project(f) for f in self.ledger.events.values()],
            "entry_id": self.entry_id,
            "halted": self.halted,
            "uncertain": self.uncertain,
            "close_attempted": self.close_attempted,
            "cancel_attempted": sorted(self.cancel_attempted),
            "last_revision": self.last_revision,
            "close_id": self._close_id,
            "closed_entries": sorted(self.closed_entries),
            "cycle_baseline": self.cycle_baseline,
            **(
                {
                    "context": self.context,
                    "halt_reason": self.halt_reason,
                    "pending": self.pending,
                    "protection": project(self.protection) if self.protection else None,
                    "protection_acks": self.protection_acks,
                    "order_acks": self.order_acks,
                    "last_report": project(self.last_report) if self.last_report else None,
                    "outside_bracket": self._outside_bracket,
                    "observation_hash": (
                        self.observation_hash(
                            _native=_native, _vectors=vectors, _json_depth=_json_depth
                        )
                        if _json_depth is not None
                        else self.observation_hash(
                            _native=_native, _vectors=vectors, _audit_free=True
                        )
                        if _audit_free
                        else self.observation_hash(_native=_native, _vectors=vectors)
                    ),
                    "disposal_attempts": self.controls.disposals,
                    "terminal": self.controls.terminal,
                    **(
                        {"phase_admission": copied(self.controls.phase_admission)}
                        if self.binding.get("phase_admission_profile") is not None
                        else {}
                    ),
                }
                if self.production
                else {}
            ),
        }
        if not _native:
            return deepcopy(state)
        # asdict projections are detached on this proved native path. Copy only
        # borrowed fields; keep all values and dictionary insertion order.
        for key in (
            "session_id",
            "binding",
            "entry_id",
            "halted",
            "uncertain",
            "close_attempted",
            "last_revision",
            "close_id",
            "cycle_baseline",
            "context",
            "halt_reason",
            "pending",
            "protection_acks",
            "order_acks",
            "outside_bracket",
            "disposal_attempts",
            "terminal",
        ):
            if key in state:
                state[key] = copied(state[key])
        return state

    def restore(self, state):
        """Restore durable facts only. A separate fresh reconcile is mandatory."""
        if (
            state.get("version") != (2 if self.production else 1)
            or state.get("identity") != asdict(self.identity)
            or state.get("session_id") != self.session_id
            or state.get("binding") != self.binding
            or decimal_value(state.get("capital")) != self.ledger.capital
        ):
            raise ValueError("Spot restore binding mismatch")
        if self.intents or self.ledger.events:
            raise ValueError("Spot restore requires a fresh engine")
        self._halt()
        self.restored = True
        if self.production:
            self._validate_context(state["context"])
            self.halt_reason = state["halt_reason"] or "restored instance"
            self.pending = state["pending"]
            self._outside_bracket = state["outside_bracket"]
            self.order_acks = deepcopy(state["order_acks"])
            self.protection_acks = deepcopy(state["protection_acks"])
            self.controls.disposals = deepcopy(state["disposal_attempts"])
            self.controls.terminal = deepcopy(state["terminal"])
            if self.binding.get("phase_admission_profile") is not None:
                self.controls.phase_admission = deepcopy(state["phase_admission"])
            if state["protection"]:
                self.protection = SpotProtection(**state["protection"])
        self._close_id = state["close_id"]
        self.closed_entries = set(state["closed_entries"])
        self.cycle_baseline = deepcopy(state["cycle_baseline"])
        self.intents = {i["client_order_id"]: BrokerOrderIntent(**i) for i in state["intents"]}
        if self.production:
            for intent in self.intents.values():
                self._validate_context(intent.metadata.get("spot_context"))
                if intent.target != self.identity.target or intent.session_id != self.session_id:
                    raise ValueError("Spot restore intent identity mismatch")
        self.protection_intents = [ProtectiveOrderIntent(**i) for i in state["protection_intents"]]
        self.entry_id = state["entry_id"]
        self.close_attempted = state["close_attempted"]
        self.cancel_attempted = set(state["cancel_attempted"])
        for event in state["events"]:
            value = {**event, "fees": tuple(SpotFee(**fee) for fee in event["fees"])}
            fill = SpotFill(**value)
            self._validate_context(fill.metadata.get("spot_context"))
            if (
                self._known_role(fill.client_order_id) != fill.role
                or fill.session_id != self.session_id
            ):
                raise ValueError("Spot restore contains unattributed fill")
            stop = self.intents[fill.client_order_id].stop_price if fill.role == "entry" else "0"
            self.ledger.apply(fill, stop_price=stop)
            if self.production and fill.status == "partial":
                self.halted = True
        # Restart always halts additions. Reconciliation can recover protection;
        # only explicit flat resume can authorize new entries.


_SPOT_JSON_METHODS = tuple(
    (name, _source_function(vars(SpotExecution)[name]))
    for name in ("_write", "export_state", "observation_hash", "_native_state_projection")
)


def _json_source_owner(self):
    return (
        _source_owned_methods(
            self, SpotExecution, _SPOT_JSON_METHODS, attributes=_SPOT_JSON_ATTRIBUTES
        )
        and self._emit_owned is not None
        and self.production is True
        and _native_deepcopy_is_source(deepcopy)
        and _source_owned_methods(
            self.ledger,
            SpotLedger,
            (("_prepare", _LEDGER_PREPARE),),
            attributes=("capital", "events"),
        )
        and type(self.ledger.capital) is Decimal
        and _source_owned_methods(
            self.controls, SpotControls, (), attributes=("disposals", "terminal")
        )
    )


_SPOT_JSON_ATTRIBUTES = (
    "_emit_owned",
    "cancel_attempted",
    "closed_entries",
    "identity",
    "session_id",
    "binding",
    "intents",
    "protection_intents",
    "ledger",
    "entry_id",
    "halted",
    "uncertain",
    "close_attempted",
    "last_revision",
    "_close_id",
    "cycle_baseline",
    "production",
    "context",
    "halt_reason",
    "pending",
    "protection",
    "protection_acks",
    "order_acks",
    "last_report",
    "_outside_bracket",
    "controls",
)
