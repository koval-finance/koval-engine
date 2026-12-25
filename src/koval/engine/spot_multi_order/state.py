"""State construction, reports and bound, checksummed restoration."""

from decimal import Decimal

from koval.engine.spot_numbers import decimal_text, exact, floor_step, number
from koval.strategy.schemas import SpotDcaParams, SpotGridParams

from .account import free_base, free_quote, reserved_base, reserved_quote
from .models import (
    ROUNDOFF,
    STATE_V1,
    STATE_V2,
    ZERO,
    SpotAccountStateV1,
    SpotBindingV1,
    SpotFillPolicyV1,
    SpotInstrumentEvidenceV1,
    SpotRecipeV1,
    SpotSessionStateV1,
    SpotTotals,
    canonical_json,
    json_copy,
    spot_content_hash,
    text_sha256,
)
from .retention import (
    loose_lots,
    loose_orders,
    open_rows,
    read_past,
    retained_lots,
    retained_orders,
    totals,
)

CONTENT = ("binding", "recipe", "instrument", "policy")
# Written by hand in ``_payload``; every other field is a plain value.
SHAPED = {
    *CONTENT,
    *("version", "account", "orders", "events", "trade_ids", "observations", "trace"),
    *("equity_curve", "valuations", "history", "past", "dropped"),
}
PLAIN = set(SpotSessionStateV1.model_fields) - SHAPED


@exact
def grid_points(params, instrument):
    points = [
        floor_step(
            params.lower_price + (params.upper_price - params.lower_price) * i / params.intervals,
            instrument.price_tick,
        )
        for i in range(params.intervals + 1)
    ]
    if len(set(points)) != len(points) or points[0] <= 0:
        raise ValueError("normalized duplicate or nonpositive Grid levels")
    if not instrument.minimum_price <= points[0] < points[-1] <= instrument.maximum_price:
        raise ValueError("Grid prices outside instrument evidence")
    if params.stop_price >= points[0]:
        raise ValueError("normalized Grid stop must remain below range")
    return points


@exact
def create_spot_session(binding, recipe, instrument, policy):
    binding = SpotBindingV1.model_validate(binding)
    recipe = SpotRecipeV1.model_validate(recipe)
    instrument = SpotInstrumentEvidenceV1.model_validate(instrument)
    policy = SpotFillPolicyV1.model_validate(policy)
    if binding.policy_sha256 != spot_content_hash(
        policy
    ) or binding.instrument_sha256 != spot_content_hash(instrument):
        raise ValueError("Spot policy/instrument content binding mismatch")
    if (binding.symbol, binding.base_asset, binding.quote_asset) != (
        instrument.symbol,
        instrument.base_asset,
        instrument.quote_asset,
    ):
        raise ValueError("Spot instrument identity mismatch")
    if (
        policy.fee_asset == binding.quote_asset
        and max(policy.maker_fee_bps, policy.taker_fee_bps) > policy.buy_quote_fee_cap_bps
    ):
        raise ValueError("BUY fee reserve cap below configured costs")
    if (
        policy.fee_asset == binding.base_asset
        and max(policy.maker_fee_bps, policy.taker_fee_bps) > policy.sell_base_fee_cap_bps
    ):
        raise ValueError("SELL base fee reserve cap below configured costs")
    if policy.fee_asset not in {binding.base_asset, binding.quote_asset} and (
        not policy.third_asset_quote_price or not policy.third_asset_allowance_quote
    ):
        raise ValueError("third-asset paper fees require valuation evidence and allowance")
    cls = SpotDcaParams if recipe.kind == "dca" else SpotGridParams
    p = cls.model_validate(recipe.params)
    if p.budget_quote > binding.initial_quote_cash:
        raise ValueError("recipe exceeds allocated starting cash")
    if recipe.kind == "dca":
        if instrument.maximum_open_orders < max(2, p.max_additions + 1):
            raise ValueError("insufficient owned order capacity for DCA base/target/additions")
        maximum = (p.base_quote + p.max_additions * p.addition_quote) * (
            1 + policy.buy_quote_fee_cap_bps / 10000
        )
        if maximum + p.fee_reserve_quote > p.budget_quote:
            raise ValueError("all-in DCA budget cannot fund BUYs plus fee reserve")
    else:
        grid_points(p, instrument)
        if floor_step(p.quantity_per_slot, instrument.quantity_step) < instrument.minimum_quantity:
            raise ValueError("normalized Grid quantity below minimum")
    return SpotSessionStateV1(
        binding=binding,
        recipe=recipe,
        instrument=instrument,
        policy=policy,
        account=SpotAccountStateV1(
            quote_cash=binding.initial_quote_cash,
            allocation_cash=p.budget_quote,
            cleanup_reserve=p.fee_reserve_quote,
        ),
        peak_equity=binding.initial_peak_equity or binding.initial_quote_cash,
    )


def unvalued_fees(state):
    return [
        key
        for key, fee in state.account.fee_records.items()
        if fee["quote_value"] is None and Decimal(fee["quantity"])
    ]


@exact
def spot_account_view(state, mark):
    """Balances and controller facts at ``mark``, without any history."""
    mark = number(mark)
    if mark <= 0:
        raise ValueError("positive mark required")
    a = state.account
    unvalued = unvalued_fees(state)
    order_quote, order_base = reserved_quote(state), reserved_base(state)
    gross = a.quote_cash + a.net_base * mark
    net = None if unvalued or state.quarantine else gross - a.valued_third_fees
    return {
        "quote_cash": decimal_text(a.quote_cash),
        "allocation_cash": decimal_text(a.allocation_cash),
        "quote_reserved": decimal_text(order_quote + a.cycle_reserve + a.cleanup_reserve),
        "order_quote_reserved": decimal_text(order_quote),
        "cycle_quote_reserved": decimal_text(a.cycle_reserve),
        "cleanup_quote_reserved": decimal_text(a.cleanup_reserve),
        "free_quote": decimal_text(free_quote(state)),
        "base_quantity": decimal_text(a.net_base),
        "base_reserved": decimal_text(order_base),
        "free_base": decimal_text(a.net_base - order_base),
        "inventory_cost": decimal_text(a.remaining_cost),
        "gross_bought_base": decimal_text(a.bought_base),
        "gross_buy_notional": decimal_text(a.bought_quote),
        "gross_average": decimal_text(a.bought_quote / a.bought_base) if a.bought_base else None,
        "fee_adjusted_unit_cost": decimal_text(a.remaining_cost / a.net_base)
        if a.net_base
        else None,
        "realized_profit": None if net is None else decimal_text(a.realized_profit),
        "marked_inventory": decimal_text(a.net_base * mark),
        "gross_equity": decimal_text(gross),
        "net_equity": None if net is None else decimal_text(net),
        "unvalued_fees": unvalued,
        "fees_by_asset": {k: decimal_text(v) for k, v in a.fees_by_asset.items()},
        "basket": state.controller.model_dump(mode="json"),
        "terminal_holding": decimal_text(a.net_base),
        "reconciliation_required": state.reconciliation_required,
    }


def spot_execution_report(state, *, mark):
    whole = state.binding.mode == "historical"
    orders = state.orders if whole else retained_orders(state)
    lots = state.account.lots if whole else retained_lots(state)
    now = totals(state)
    return json_copy(
        {
            "version": "koval_spot_execution_report_v1",
            "binding": state.binding.json_row,
            **spot_account_view(state, mark),
            "orders": {key: o.json_row for key, o in orders.items()},
            "lots": {key: lot.json_row for key, lot in lots.items()},
            "quarantine": state.quarantine,
            "trace": state.trace,
            "equity_curve": state.equity_curve,
            "history": {
                "complete": state.dropped.bar < -1,
                "first_bar": state.dropped.bar + 1,
                "orders": state.order_sequence,
                "fills": state.fill_count,
                "filled_orders": state.filled_orders,
                "trace_rows": now.trace,
                "equity_points": now.equity_curve,
                "dropped": {
                    "trace": state.dropped.trace,
                    "equity_curve": state.dropped.equity_curve,
                },
            },
            "maximum_drawdown": decimal_text(state.maximum_drawdown),
            "policy": state.policy.json_row,
            "instrument": state.instrument.json_row,
            "instrument_usage": {
                "status": "approximation"
                if whole and state.instrument.status == "current_snapshot"
                else state.instrument.status,
                "evidence_id": state.instrument.evidence_id,
                "source_status": state.instrument.status,
            },
        }
    )


def _payload(state):
    account = state.account.model_dump(mode="json", exclude={"lots", "fee_records"})
    account["lots"] = [lot.json_row for lot in loose_lots(state)]
    account["fee_records"] = {
        key: fee for key, fee in state.account.fee_records.items() if fee["quote_value"] is None
    }
    payload = {
        "version": STATE_V2,
        **{name: getattr(state, name).json_row for name in CONTENT},
        **state.model_dump(mode="json", include=PLAIN),
        "account": account,
        "orders": [o.json_row for o in loose_orders(state)],
        "open_candle": open_rows(state),
        "history": [row.text for row in state.history],
    }
    known = {row["intent"]["client_order_id"] for row in payload["orders"]}
    payload["replacements"] = {k: v for k, v in payload["replacements"].items() if k in known}
    return payload


def _payload_sha256(payload, past):
    return text_sha256(canonical_json({**payload, "past": [candle.sha256 for candle in past]}))


def spot_state_sha256(state):
    """The hash that ``export_spot_state`` writes, without building the document."""
    return _payload_sha256(_payload(state), state.past)


def export_spot_state(state):
    payload = _payload(state)
    digest = _payload_sha256(payload, state.past)
    past = [candle.text for candle in state.past]
    return {
        "version": STATE_V2,
        "state": {**json_copy(payload), "past": past},
        "sha256": digest,
    }


def _load(payload):
    """Rebuild one flat state from its closed candles and its open candle."""
    payload = dict(payload)
    floor = SpotTotals(*payload["floor"])
    past, candles = read_past(payload.pop("past"), floor)
    digest = _payload_sha256(payload, past)
    if not past and tuple(floor) != tuple(SpotTotals(bar=-2)):
        raise ValueError("Spot restore retained history mismatch")
    start = past[-1].end if past else floor
    if tuple(payload["opened"])[1:] != tuple(start)[1:]:
        raise ValueError("Spot restore retained history mismatch")
    account = dict(payload["account"])
    loose = {**payload.pop("open_candle"), "orders": payload["orders"], "lots": account["lots"]}
    rows = {
        name: [row for candle in (*candles, loose) for row in candle.get(name, ())]
        for name in loose
    }
    events = {event["event_id"]: event for event in rows["events"]}
    orders = sorted(rows["orders"], key=lambda order: order["accepted_sequence"])
    account["lots"] = {
        lot["lot_id"]: lot for lot in sorted(rows["lots"], key=lambda lot: lot["creation_sequence"])
    }
    controller = dict(payload["controller"])
    controller["slots"] = dict(sorted(controller["slots"].items(), key=lambda slot: int(slot[0])))
    return digest, SpotSessionStateV1.model_validate(
        {
            **payload,
            "account": account,
            "controller": controller,
            "past": past,
            "dropped": floor,
            "orders": {order["intent"]["client_order_id"]: order for order in orders},
            "events": events,
            "trade_ids": {e["trade_id"]: key for key, e in events.items() if e["trade_id"]},
            "observations": dict(rows["observations"]),
            "trace": rows["trace"],
            "equity_curve": rows["equity_curve"],
            "valuations": {row["valuation_id"]: row for row in rows["valuations"]},
        }
    )


@exact
def read_spot_state(document):
    """Read a v1 or v2 state for reports. It proves integrity, not permission to continue."""
    if set(document) != {"version", "state", "sha256"} or document["version"] not in {
        STATE_V1,
        STATE_V2,
    }:
        raise ValueError("Spot state version or integrity mismatch")
    if document["version"] == STATE_V2:
        digest, state = _load(json_copy(document["state"]))
    else:
        digest = spot_content_hash(document["state"])
        state = SpotSessionStateV1.model_validate(document["state"])
        fills = [event for event in state.events.values() if event.quantity]
        state.order_sequence = len(state.orders)
        state.fill_count = len(fills)
        done = [event.purpose for event in state.events.values() if event.status == "filled"]
        state.filled_orders = {purpose: done.count(purpose) for purpose in sorted(set(done))}
    if digest != document["sha256"]:
        raise ValueError("Spot state version or integrity mismatch")
    return state


@exact
def restore_spot_state(document, *, expected_binding):
    if document.get("version") == STATE_V1:
        raise ValueError("a v1 Spot state is readable for reports only and cannot be continued")
    state = read_spot_state(document)
    if state.binding != SpotBindingV1.model_validate(expected_binding):
        raise ValueError("Spot restore binding/software mismatch")
    create_spot_session(state.binding, state.recipe, state.instrument, state.policy)
    lots = state.account.lots.values()
    if (
        free_quote(state) < 0
        or free_base(state) < 0
        or abs(state.account.net_base - sum((lot.quantity for lot in lots), ZERO)) > ROUNDOFF
        or abs(state.account.remaining_cost - sum((lot.cost for lot in lots), ZERO)) > ROUNDOFF
    ):
        raise ValueError("Spot restore account/reservation mismatch")
    if state.liquidity_used > state.liquidity_allowance or state.event_sequence != (
        state.dropped.events + len(state.events)
    ):
        raise ValueError("Spot restore execution/liquidity mismatch")
    owner = (state.binding.account_id, state.binding.session_id, state.binding.symbol)
    if any(
        (o.intent.account_id, o.intent.session_id, o.intent.symbol) != owner
        for o in state.orders.values()
    ):
        raise ValueError("Spot restore order identity mismatch")
    return state
