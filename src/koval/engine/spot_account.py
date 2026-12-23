"""Exact, session-attributed Spot cash and inventory from confirmed fill deltas."""

from __future__ import annotations

import math
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, fields, replace
from decimal import Context, Decimal, InvalidOperation, localcontext
from functools import wraps

from koval.engine.account_state import OpenPosition, PlatformAccountState
from koval.engine.run_identity import (
    _copy_native_data,
    _native_copy_projection,
    _source_function,
)
from koval.engine.spot_contract import SpotFee, SpotFill, SpotIdentity

ZERO = Decimal(0)
_FILL_FIELDS = frozenset(f.name for f in fields(SpotFill))
_FILL_SCALARS = tuple(name for name in _FILL_FIELDS if name not in {"metadata", "fees"})
_FEE_FIELDS = frozenset(f.name for f in fields(SpotFee))


def _declared_instance(value, declared):
    attrs = vars(value)
    return (
        type(attrs) is dict and all(type(key) is str for key in attrs) and attrs.keys() == declared
    )


def _native_fill(fill):
    if type(fill) is not SpotFill or not _declared_instance(fill, _FILL_FIELDS):
        return False
    for name in _FILL_SCALARS:
        value = getattr(fill, name)
        kind = type(value)
        if kind is float:
            if not math.isfinite(value):
                return False
        elif kind is not str and kind is not int and kind is not bool and value is not None:
            return False
    if type(fill.fees) is not tuple:
        return False
    for fee in fill.fees:
        if (
            type(fee) is not SpotFee
            or not _declared_instance(fee, _FEE_FIELDS)
            or type(fee.asset) is not str
            or type(fee.quantity) is not str
        ):
            return False
    return _native_copy_projection(fill.metadata, finite=True)


def _snapshot_fill(fill):
    if not _native_fill(fill):
        return deepcopy(fill), False
    # Current exact DTOs have generated frozen constructors/no post-init. Pure
    # builtin metadata cannot alias a fee DTO or another mutable declared field.
    # Copy the whole fee tuple once to preserve repeated fee aliases as before.
    return replace(fill, metadata=_copy_native_data(fill.metadata), fees=deepcopy(fill.fees)), True


def spot_decimal_context(method):
    """Keep host decimal settings out of deterministic execution accounting."""

    @wraps(method)
    def call(*args, **kwargs):
        # Accepted inputs span 18 powers above zero and 72 decimal places below.
        # Preserve small residuals alongside large inventory/notional products.
        with localcontext(Context(prec=256)):
            return method(*args, **kwargs)

    return call


def decimal_value(value, *, positive: bool = False) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("invalid Spot decimal") from exc
    if (
        not number.is_finite()
        or number < 0
        or (positive and number == 0)
        or (number and (number.adjusted() > 18 or number.as_tuple().exponent < -72))
    ):
        raise ValueError("invalid Spot decimal")
    return number


@dataclass(frozen=True)
class _FillPlan:
    owner: SpotLedger
    revision: int
    expected_position: OpenPosition | None
    fill: SpotFill
    price: Decimal | None = None
    cash: Decimal = ZERO
    quantity: Decimal = ZERO
    cost: Decimal = ZERO
    realized: Decimal = ZERO
    valued: Decimal = ZERO
    pnl_amount: float = 0.0
    fee_amount: float = 0.0
    fees: tuple[tuple[str, Decimal], ...] = ()
    position: OpenPosition | None = None
    native: bool = False


class SpotLedger:
    """Base fees are expensed at fill price; unknown assets remain unvalued.

    The platform account is a float projection for the existing evaluator.
    Decimal cash/inventory remains the reconciliation authority.
    """

    def __init__(self, identity: SpotIdentity, capital: str, account=None):
        self.identity = identity
        self.capital = decimal_value(capital, positive=True)
        self.cash = self.capital
        self.quantity = ZERO
        self.cost = ZERO
        self.realized = ZERO
        self.valued_fees = ZERO
        self.fees: dict[str, Decimal] = defaultdict(Decimal)
        self.events: dict[str, SpotFill] = {}
        self._entry_quantities: dict[str, Decimal] = {}
        self._revision = 0
        self.account = account or PlatformAccountState(float(self.capital), market="spot")

    @spot_decimal_context
    def apply(self, fill: SpotFill, *, stop_price: str = "0") -> bool:
        plan = self._prepare(fill, stop_price=stop_price)
        if plan is None:
            return False
        self._commit(plan)
        return True

    def entry_quantity(self, client_order_id: str) -> Decimal:
        """Derived gross quantity; base commissions do not reduce order execution."""
        return self._entry_quantities.get(client_order_id, ZERO)

    @spot_decimal_context
    def _prepare(self, fill: SpotFill, *, stop_price: str = "0") -> _FillPlan | None:
        if not isinstance(fill, SpotFill) or not fill.event_id:
            raise ValueError("Spot fill requires an immutable event_id")
        if (
            isinstance(fill.timestamp_ms, bool)
            or not isinstance(fill.timestamp_ms, int)
            or fill.timestamp_ms < 0
        ):
            raise ValueError("Spot timestamp_ms must be a non-negative integer")
        if any(key.startswith("commission") for key in fill.metadata):
            raise ValueError("Spot commissions must use explicit SpotFee records")
        if fill.symbol != self.identity.symbol:
            raise ValueError("Spot fill symbol mismatch")
        if fill.event_id in self.events:
            if self.events[fill.event_id] != fill:
                raise ValueError("conflicting Spot event_id")
            return None
        if fill.status not in {"partial", "filled", "canceled", "expired"}:
            raise ValueError("invalid Spot event status")
        if fill.role not in {"entry", "stop", "target", "flatten"}:
            raise ValueError("invalid Spot fill role")
        if fill.side != ("buy" if fill.role == "entry" else "sell"):
            raise ValueError("invalid Spot execution side")
        quantity = decimal_value(fill.quantity or "0")
        if quantity == 0:
            if fill.status not in {"canceled", "expired"} or fill.fees:
                raise ValueError("zero quantity is only valid for fee-free terminal events")
            revision, current = self._revision, self.account.open_position
            owned, native = _snapshot_fill(fill)
            return _FillPlan(self, revision, current, owned, native=native)
        price = decimal_value(fill.price, positive=True)
        fees: dict[str, Decimal] = defaultdict(Decimal)
        for fee in fill.fees:
            if not fee.asset or fee.asset != fee.asset.strip().upper():
                raise ValueError("invalid Spot fee asset")
            fees[fee.asset] += decimal_value(fee.quantity)
        base_fee = fees[self.identity.base_asset]
        quote_fee = fees[self.identity.quote_asset]
        valued = base_fee * price + quote_fee
        realized = ZERO
        if fill.role == "entry":
            delta = quantity - base_fee
            if delta <= 0:
                raise ValueError("base fee consumes acquired inventory")
            cash = self.cash - quantity * price - quote_fee
            new_quantity = self.quantity + delta
            new_cost = self.cost + delta * price
        else:
            delta = quantity + base_fee
            if delta > self.quantity:
                raise ValueError("Spot sell exceeds confirmed inventory")
            released = self.cost * delta / self.quantity
            realized = delta * price - released
            cash = self.cash + quantity * price - quote_fee
            new_quantity = self.quantity - delta
            new_cost = self.cost - released
        if cash < 0:
            raise ValueError("Spot fill exceeds allocated quote cash")
        # Validate everything before mutating either the exact or projected ledger.
        stop = float(decimal_value(stop_price))
        current = self.account.open_position
        position = None
        if new_quantity:
            position = self.account._validated_position_projection(
                OpenPosition(
                    side="buy",
                    entry_price=float(new_cost / new_quantity),
                    quantity=float(new_quantity),
                    margin=float(new_cost),
                    current_stop=current.current_stop if current is not None else stop,
                )
            )
        pnl_amount = float(realized) if fill.role != "entry" else 0.0
        fee_amount = float(valued) if valued else 0.0
        # Preserve AccountLedger.record's native finite-amount rule before ACK.
        # Timestamp validation above is stricter than the cash ledger's check.
        if not math.isfinite(pnl_amount) or not math.isfinite(fee_amount):
            raise ValueError("ledger amount must be finite")
        # An opaque copy hook may reenter the ledger. Keep the original plan
        # fence from before copying, so it cannot bless that intervening change.
        revision = self._revision
        owned, native = _snapshot_fill(fill)
        return _FillPlan(
            owner=self,
            revision=revision,
            expected_position=current,
            fill=owned,
            price=price,
            cash=cash,
            quantity=new_quantity,
            cost=new_cost,
            realized=realized,
            valued=valued,
            pnl_amount=pnl_amount,
            fee_amount=fee_amount,
            fees=tuple(fees.items()),
            position=position,
            native=native,
        )

    @spot_decimal_context
    def _commit(self, plan: _FillPlan) -> None:
        # The coordinator prepares and commits under one serialized operation,
        # with only the original durable journal/callback acknowledgement between.
        if (
            plan.owner is not self
            or plan.revision != self._revision
            or plan.expected_position is not self.account.open_position
        ):
            raise RuntimeError("stale Spot fill plan")
        fill = plan.fill
        if plan.price is None:
            self.events[fill.event_id] = fill
            self._revision += 1
            return
        if fill.role != "entry":
            if plan.quantity:
                self.account.ledger.record(
                    timestamp_ms=fill.timestamp_ms,
                    kind="trade_pnl",
                    amount=plan.pnl_amount,
                    reference_id=fill.event_id,
                )
            else:
                self.account.on_close(
                    realized_pnl=plan.pnl_amount,
                    timestamp_ms=fill.timestamp_ms,
                    reference_id=fill.event_id,
                )
        if plan.position is not None:
            self.account.set_position_projection(plan.position)
        if plan.valued:
            self.account.on_fee(
                plan.fee_amount, timestamp_ms=fill.timestamp_ms, reference_id=fill.event_id
            )
        self.cash, self.quantity, self.cost = plan.cash, plan.quantity, plan.cost
        self.realized += plan.realized
        self.valued_fees += plan.valued
        for asset, amount in plan.fees:
            if amount:
                self.fees[asset] += amount
        self.events[fill.event_id] = fill
        self._revision += 1
        if fill.role == "entry":
            self._entry_quantities[fill.client_order_id] = self.entry_quantity(
                fill.client_order_id
            ) + decimal_value(fill.quantity)
        self.mark(str(plan.price), fill.timestamp_ms)

    @spot_decimal_context
    def mark(self, price: str, timestamp_ms: int) -> None:
        mark = decimal_value(price, positive=True)
        self.account.on_bar(
            equity=float(self.cash + self.quantity * mark), timestamp_ms=timestamp_ms
        )
        self._revision += 1

    @spot_decimal_context
    def snapshot(self, mark_price: str) -> dict:
        mark = decimal_value(mark_price, positive=True)
        unknown = sorted(set(self.fees) - {self.identity.base_asset, self.identity.quote_asset})
        return {
            "quote_cash": str(self.cash),
            "base_quantity": str(self.quantity),
            "inventory_cost": str(self.cost),
            "equity": str(self.cash + self.quantity * mark),
            "gross_realized_pnl": str(self.realized),
            "valued_fees": str(self.valued_fees),
            "net_realized_pnl": None if unknown else str(self.realized - self.valued_fees),
            "fees_by_asset": {asset: str(value) for asset, value in sorted(self.fees.items())},
            "valuation_complete": not unknown,
            "unvalued_fee_assets": unknown,
        }


_LEDGER_PREPARE = _source_function(SpotLedger._prepare)
