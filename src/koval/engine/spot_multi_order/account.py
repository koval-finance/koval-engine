"""Pure attributed execution accounting and per-order reservations."""

from decimal import Decimal

from koval.engine.spot_numbers import decimal_text, exact, number

from .models import (
    ROUNDOFF,
    TERMINAL,
    VENUE_MODE,
    ZERO,
    SpotAccountingViolation,
    SpotExecutionEventV1,
    SpotFeeValuationV1,
    SpotLotV1,
    SpotOrderIntentV1,
    SpotOrderStateV1,
    SpotReconciliationV1,
    SpotReplaceIntentV1,
    is_stop,
    withdrawn,
)


def reserved_quote(state):
    return sum((o.reserved_quote for o in state.orders.values()), ZERO)


def reserved_base(state):
    return sum((o.reserved_base for o in state.orders.values()), ZERO)


@exact
def free_quote(state):
    return (
        state.account.allocation_cash
        - reserved_quote(state)
        - state.account.cleanup_reserve
        - state.account.cycle_reserve
    )


@exact
def free_base(state):
    return state.account.net_base - reserved_base(state)


def attributed(state, value):
    if (value.account_id, value.session_id) != (state.binding.account_id, state.binding.session_id):
        raise ValueError("Spot account/session mismatch")
    if hasattr(value, "symbol") and value.symbol != state.binding.symbol:
        raise ValueError("Spot symbol mismatch")


def _changed_order(state, order, **changes):
    changed = order.model_copy(update=changes)
    state.orders[order.intent.client_order_id] = changed
    return changed


def _changed_lot(state, lot, **changes):
    changed = lot.model_copy(update=changes)
    if "quantity" in changes:
        closed = None if changed.quantity else state.bar_index
        changed = changed.model_copy(update={"closed_bar": closed})
    state.account.lots[lot.lot_id] = changed
    return changed


def available_lots(state, intent):
    lots = sorted(
        (lot for lot in state.account.lots.values() if lot.quantity),
        key=lambda lot: (lot.creation_sequence, lot.lot_id),
    )
    if state.recipe.kind == "grid" and intent.purpose == "grid_sell":
        lots = [lot for lot in lots if lot.slot_id == intent.slot_id]
        if intent.parent_order_id is not None:
            lots = [lot for lot in lots if lot.lot_id == intent.parent_order_id]
    return lots


def _allocated_base(state):
    used = {}
    for order in state.orders.values():
        for lot_id, quantity in order.allocations.items():
            used[lot_id] = used.get(lot_id, ZERO) + quantity
    return used


@exact
def submit_spot_order(state, intent):
    """Admit/reserve a local intent only; this function performs no dispatch."""
    intent = SpotOrderIntentV1.model_validate(
        intent.model_dump() if hasattr(intent, "model_dump") else intent
    )
    attributed(state, intent)
    if state.reconciliation_required or state.quarantine:
        raise ValueError("Spot reconciliation required before another write")
    if intent.side == "buy" and (
        state.fee_reconciliation_required
        or any(
            fee["quote_value"] is None and Decimal(fee["quantity"])
            for fee in state.account.fee_records.values()
        )
    ):
        raise ValueError("unvalued fee requires valuation and reconciliation before BUY")
    previous = state.orders.get(intent.client_order_id)
    if previous:
        if previous.intent == intent:
            return state.model_copy(deep=True)
        raise ValueError("conflicting Spot order identity")
    if state.controller.terminal_action and intent.purpose != "flatten":
        raise ValueError("terminal barrier freezes new orders")
    stop = is_stop(intent)
    # The broker fits the stop into the exchange's limits, in one order or in several.
    if (
        not stop
        and sum(not o.terminal_reconciled and not is_stop(o.intent) for o in state.orders.values())
        >= state.instrument.maximum_open_orders
    ):
        raise ValueError("owned open order capacity exhausted")
    for old in state.orders.values():
        if (old.intent.cycle_id, old.intent.slot_id, old.intent.purpose) == (
            intent.cycle_id,
            intent.slot_id,
            intent.purpose,
        ):
            leaving = old.terminal_reconciled or stop and old.cancel_command_id
            if not leaving or old.intent.generation >= intent.generation:
                raise ValueError("stale or overlapping order generation")
    candidate = state.model_copy(deep=True)
    rules = candidate.instrument
    step = rules.market_quantity_step if intent.order_type == "market" else rules.quantity_step
    if intent.quantity is not None:
        if (
            intent.quantity % step
            or intent.quantity
            < (
                rules.market_minimum_quantity or rules.minimum_quantity
                if intent.order_type == "market"
                else rules.minimum_quantity
            )
            or not stop
            and intent.quantity
            > (
                rules.market_maximum_quantity or rules.maximum_quantity
                if intent.order_type == "market"
                else rules.maximum_quantity
            )
        ):
            raise ValueError("order violates quantity evidence")
    if intent.limit_price is not None:
        if (
            intent.limit_price % rules.price_tick
            or not rules.minimum_price <= intent.limit_price <= rules.maximum_price
        ):
            raise ValueError("order violates price evidence")
        if (
            rules.price_band_low is not None
            and not rules.price_band_low <= intent.limit_price <= rules.price_band_high
        ):
            raise ValueError("order violates price-band evidence")
        notional = (
            intent.quantity * intent.limit_price
            if intent.quantity is not None
            else intent.quote_notional_cap
        )
        if not rules.minimum_notional <= notional <= rules.maximum_notional:
            raise ValueError("order violates notional evidence")
    reserves = {}
    if intent.side == "buy":
        notional = (
            intent.quote_notional_cap
            if intent.quote_notional_cap is not None
            else intent.quantity * intent.limit_price
            if intent.limit_price
            else None
        )
        if notional is None:
            raise ValueError("market BUY requires a bounded quote cap")
        reserved = notional * (1 + candidate.policy.buy_quote_fee_cap_bps / 10000)
        reserves["reserved_quote"] = reserved
        transfer = (
            min(candidate.account.cycle_reserve, reserved)
            if intent.purpose in {"base", "addition"}
            else ZERO
        )
        candidate.account.cycle_reserve -= transfer
        if reserved > free_quote(candidate):
            raise ValueError("insufficient reserved quote cash")
    else:
        reserved = intent.quantity * (1 + candidate.policy.sell_base_fee_cap_bps / 10000)
        if stop and reserved > candidate.account.net_base:
            raise ValueError("stop exceeds held base")
        if stop:
            reserved = ZERO
        if reserved > free_base(candidate):
            raise ValueError("SELL exceeds free base inventory")
        remaining, allocations = reserved, {}
        used = _allocated_base(candidate)
        for lot in available_lots(candidate, intent):
            take = min(lot.quantity - used.get(lot.lot_id, ZERO), remaining)
            if take > 0:
                allocations[lot.lot_id] = take
                remaining -= take
        if remaining > ROUNDOFF:
            raise ValueError("SELL exceeds attributed lot inventory")
        reserves.update(reserved_base=reserved, allocations=allocations)
    candidate.order_sequence += 1
    record = SpotOrderStateV1(intent=intent, accepted_sequence=candidate.order_sequence, **reserves)
    candidate.orders[intent.client_order_id] = record
    candidate.trace.append(
        {
            "kind": "submit",
            "intent": intent.model_dump(mode="json"),
            "reserved_quote": decimal_text(record.reserved_quote),
            "reserved_base": decimal_text(record.reserved_base),
        }
    )
    return candidate


def cancel_spot_order(state, client_order_id, *, command_id, generation):
    if state.reconciliation_required or state.quarantine:
        raise ValueError("Spot reconciliation required before cancellation")
    candidate = state.model_copy(deep=True)
    order = candidate.orders[client_order_id]
    if order.intent.generation != generation:
        raise ValueError("stale cancellation generation")
    if order.cancel_command_id and order.cancel_command_id != command_id:
        raise ValueError("conflicting pending cancellation")
    if order.terminal_reconciled or order.cancel_command_id:
        return candidate
    status = order.status if order.status in TERMINAL else "cancel_pending"
    _changed_order(candidate, order, cancel_command_id=command_id, status=status)
    candidate.trace.append(
        {
            "kind": "cancel",
            "client_order_id": client_order_id,
            "generation": generation,
            "command_id": command_id,
        }
    )
    return candidate


def replace_spot_order(state, request):
    request = SpotReplaceIntentV1.model_validate(request)
    attributed(state, request)
    if state.reconciliation_required or state.quarantine:
        raise ValueError("Spot reconciliation required before replacement")
    old = state.orders[request.client_order_id]
    new = request.replacement
    attributed(state, new)
    if old.intent.generation != request.generation or new.generation != request.generation + 1:
        raise ValueError("stale replacement generation")
    if (new.cycle_id, new.slot_id, new.purpose, new.side) != (
        old.intent.cycle_id,
        old.intent.slot_id,
        old.intent.purpose,
        old.intent.side,
    ) or new.client_order_id == request.client_order_id:
        raise ValueError("replacement order lineage mismatch")
    prior = state.replacements.get(request.client_order_id)
    if prior and prior != request:
        raise ValueError("conflicting pending replacement")
    candidate = state.model_copy(deep=True)
    candidate.replacements[request.client_order_id] = request
    if old.terminal_reconciled:
        return submit_spot_order(candidate, new)
    return cancel_spot_order(
        candidate,
        request.client_order_id,
        command_id=request.command_id,
        generation=request.generation,
    )


def _stop_executed(state, order):
    """From here to the end of the cycle targets and the stop compete for the same coins."""
    return is_stop(order.intent) or any(
        is_stop(o.intent) and o.filled_quantity and o.intent.cycle_id == order.intent.cycle_id
        for o in state.orders.values()
    )


def _release_sold_reservations(state):
    """The exchange cancels a target whose coins the stop has sold."""
    excess = reserved_base(state) - state.account.net_base
    for order in list(state.orders.values()):
        cut = min(order.reserved_base, excess)
        if cut > 0:
            _changed_order(state, order, reserved_base=order.reserved_base - cut)
            excess -= cut


@exact
def _consume_lots(state, order, removed, sold, shared=False):
    """Release sold base from its lots; returns its cost and the order's remaining claims."""
    lots = available_lots(state, order.intent)
    # DCA's average-cost releases consume each lot in proportion, preserving
    # exact deferred-fee weights. Grid consumes its explicitly reserved lots.
    total, basket_cost = state.account.net_base, state.account.remaining_cost
    if state.recipe.kind == "dca":
        shares = [
            (lot, lot.quantity if removed == total else removed * lot.quantity / total)
            for lot in lots
        ]
        if shares and removed != total:
            shares[-1] = (shares[-1][0], removed - sum((q for _, q in shares[:-1]), ZERO))
    else:
        shares, remaining = [], removed
        if shared:  # Its own lot first, then what the other side has not sold yet.
            others = [lot for lot in state.account.lots.values() if lot.quantity]
            lots = [*lots, *(lot for lot in others if lot not in lots)]
        for lot in lots:
            claim = lot.quantity if shared else order.allocations.get(lot.lot_id, ZERO)
            take = min(claim, remaining)
            if take:
                shares.append((lot, take))
                remaining -= take
        if remaining:
            raise SpotAccountingViolation("SELL exceeds its reserved lot inventory")
    released, rows, left, claims = ZERO, [], [], dict(order.allocations)
    for lot, take in shares:
        ratio = take / lot.quantity
        # A whole lot releases its whole cost: ``cost * q / q`` rounds at the last digit.
        cost = lot.cost if take == lot.quantity else lot.cost * take / lot.quantity
        for key, fee in state.account.fee_records.items():
            if fee["side"] == "buy" and fee["lot_id"] == lot.lot_id:
                weight = Decimal(fee["remaining_weight"]) * (1 - ratio)
                state.account.fee_records[key] = {**fee, "remaining_weight": decimal_text(weight)}
        left.append((lot, lot.quantity - take, lot.cost - cost))
        released += cost
        claims[lot.lot_id] = max(ZERO, claims.get(lot.lot_id, ZERO) - take)
        rows.append(
            {"lot_id": lot.lot_id, "quantity": decimal_text(take), "cost": decimal_text(cost)}
        )
    if state.recipe.kind == "dca" and shares and removed != total:
        # The basket is authoritative. Assign division roundoff to its last lot
        # so repeated proportional releases preserve exact cash/base totals.
        released = basket_cost * removed / total
        *others, (last, _, _) = left
        quantity = (total - removed) - sum((q for _, q, _ in others), ZERO)
        left[-1] = (last, quantity, (basket_cost - released) - sum((c for _, _, c in others), ZERO))
    if removed == total:
        released = basket_cost
    for lot, quantity, cost in left:
        _changed_lot(state, lot, quantity=quantity, cost=cost)
    state.trace.append(
        {
            "kind": "lot_release",
            "client_order_id": order.intent.client_order_id,
            "allocations": rows,
            "sold_base": decimal_text(sold),
        }
    )
    return released, claims


@exact
def _account_fill(state, event, order):
    """Account one execution; returns what remains reserved for its order."""
    account = state.account
    fees = {}
    for fee in event.fees:
        fees[fee.asset] = fees.get(fee.asset, ZERO) + fee.quantity
    base_fee = fees.get(state.binding.base_asset, ZERO)
    quote_fee = fees.get(state.binding.quote_asset, ZERO)
    rate_cap = max(state.policy.maker_fee_bps, state.policy.taker_fee_bps)
    if (
        event.side == "buy"
        and base_fee > event.quantity * rate_cap / 10000
        or event.side == "sell"
        and quote_fee > event.quote_notional * rate_cap / 10000
    ):
        raise SpotAccountingViolation("execution fee exceeds declared cost policy")
    if (
        event.side == "buy"
        and quote_fee > event.quote_notional * state.policy.buy_quote_fee_cap_bps / 10000
    ):
        raise SpotAccountingViolation("BUY quote fee exceeds policy cap")
    if (
        event.side == "sell"
        and base_fee > event.quantity * state.policy.sell_base_fee_cap_bps / 10000
    ):
        raise SpotAccountingViolation("SELL base fee exceeds policy cap")
    if event.side == "buy":
        debit = event.quote_notional + quote_fee
        net = event.quantity - base_fee
        if net <= 0 or debit > order.reserved_quote or debit > account.allocation_cash:
            raise SpotAccountingViolation("BUY exceeds reserved cash or acquired base")
        account.quote_cash -= debit
        account.allocation_cash -= debit
        account.net_base += net
        account.remaining_cost += debit
        account.bought_base += event.quantity
        account.bought_quote += event.quote_notional
        lot = account.lots.get(event.client_order_id) or SpotLotV1(
            lot_id=event.client_order_id,
            slot_id=order.intent.slot_id,
            creation_sequence=event.source_sequence,
        )
        _changed_lot(
            state,
            lot,
            quantity=lot.quantity + net,
            cost=lot.cost + debit,
            bought_base=lot.bought_base + event.quantity,
            bought_quote=lot.bought_quote + event.quote_notional,
        )
        remaining = {"reserved_quote": order.reserved_quote - debit}
    else:
        removed = event.quantity + base_fee
        shared = _stop_executed(state, order)
        if (removed > order.reserved_base and not shared) or removed > account.net_base:
            raise SpotAccountingViolation("SELL exceeds reserved base inventory")
        released, claims = _consume_lots(state, order, removed, event.quantity, shared)
        proceeds = event.quote_notional - quote_fee
        if proceeds < 0:
            raise SpotAccountingViolation("SELL quote fee exceeds proceeds")
        account.quote_cash += proceeds
        account.allocation_cash += proceeds
        account.net_base -= removed
        account.remaining_cost -= released
        account.realized_profit += proceeds - released
        left = max(ZERO, order.reserved_base - removed)
        remaining = {"reserved_base": left, "allocations": claims}
    order = _changed_order(state, order, **remaining)
    if event.side == "sell" and shared:
        _release_sold_reservations(state)
        remaining["reserved_base"] = state.orders[event.client_order_id].reserved_base
    for index, fee in enumerate(event.fees):
        account.fees_by_asset[fee.asset] = account.fees_by_asset.get(fee.asset, ZERO) + fee.quantity
        fee_id = f"{event.event_id}:{index}"
        third = fee.asset not in {state.binding.base_asset, state.binding.quote_asset}
        account.fee_records[fee_id] = {
            "asset": fee.asset,
            "quantity": decimal_text(fee.quantity),
            "side": event.side,
            "lot_id": event.client_order_id if event.side == "buy" else None,
            "remaining_weight": "1" if event.side == "buy" else "0",
            "quote_value": None
            if third
            else decimal_text(
                fee.quantity * (event.price if fee.asset == state.binding.base_asset else 1)
            ),
        }
        if third and fee.quantity:
            if fee.quote_value is None:
                state.controller.refusal_reason = "unvalued_fee"
                state.fee_reconciliation_required = True
            else:
                if not fee.source:
                    raise ValueError("valued third-asset fee requires provenance")
                _value_fee(state, fee_id, fee.quote_value)
    if free_quote(state) < 0 or free_base(state) < 0:
        raise SpotAccountingViolation("fill violates another order's reservation")
    return remaining


@exact
def _value_fee(state, fee_id, value):
    record = state.account.fee_records[fee_id]
    if state.account.valued_third_fees + value > state.policy.third_asset_allowance_quote:
        raise SpotAccountingViolation("third-asset economic fee allowance exceeded")
    state.account.fee_records[fee_id] = {**record, "quote_value": decimal_text(value)}
    state.account.valued_third_fees += value
    weight = Decimal(record["remaining_weight"])
    if record["side"] == "buy":
        remaining = value * weight
        state.account.remaining_cost += remaining
        if remaining:
            lot = state.account.lots[record["lot_id"]]
            _changed_lot(state, lot, cost=lot.cost + remaining)
        state.account.realized_profit -= value - remaining
    else:
        state.account.realized_profit -= value


@exact
def apply_spot_fee_valuation(state, valuation):
    valuation = SpotFeeValuationV1.model_validate(valuation)
    attributed(state, valuation)
    payload = valuation.model_dump(mode="json")
    if valuation.valuation_id in state.valuations:
        if state.valuations[valuation.valuation_id] != payload:
            raise ValueError("conflicting fee valuation ID")
        return state.model_copy(deep=True)
    record = state.account.fee_records.get(valuation.fee_id)
    if (
        not record
        or record["quote_value"] is not None
        or (record["asset"], Decimal(record["quantity"])) != (valuation.asset, valuation.quantity)
    ):
        raise ValueError("unattributed or already valued fee")
    candidate = state.model_copy(deep=True)
    _value_fee(candidate, valuation.fee_id, valuation.quote_value)
    candidate.valuations[valuation.valuation_id] = payload
    candidate.trace.append({"kind": "fee_valuation", "valuation": payload})
    return candidate


@exact
def apply_spot_event(state, event):
    event = SpotExecutionEventV1.model_validate(
        event.model_dump() if hasattr(event, "model_dump") else event
    )
    attributed(state, event)
    if event.source_sequence <= state.floor.events:
        raise ValueError("stale Spot execution is older than the retained candles")
    previous = state.events.get(event.event_id) or state.buffered_events.get(event.event_id)
    if previous is None:
        previous = next(
            (
                SpotExecutionEventV1.model_validate(record["event"])
                for record in state.quarantine
                if record["event"]["event_id"] == event.event_id
            ),
            None,
        )
    if previous:
        if previous != event:
            raise ValueError("conflicting Spot event_id")
        return state.model_copy(deep=True)
    order = state.orders.get(event.client_order_id)
    if order is None or (event.generation, event.side, event.purpose) != (
        order.intent.generation,
        order.intent.side,
        order.intent.purpose,
    ):
        raise ValueError("Spot account/order/generation mismatch")
    moves = is_stop(order.intent) or event.status == "covered"
    if order.exchange_order_id and event.exchange_order_id != order.exchange_order_id and not moves:
        raise ValueError("Spot exchange order mismatch")
    if event.trade_id and (event.trade_id in state.trade_ids or event.trade_id in order.trade_ids):
        raise ValueError("conflicting/reused trade ID")
    candidate = state.model_copy(deep=True)
    if event.source_sequence != state.event_sequence + 1 or order.terminal_reconciled:
        if len(candidate.buffered_events) >= 1024:
            raise ValueError("execution reorder buffer exhausted")
        if event.source_sequence <= state.event_sequence or any(
            e.source_sequence == event.source_sequence for e in candidate.buffered_events.values()
        ):
            raise ValueError("conflicting execution sequence")
        candidate.buffered_events[event.event_id] = event
        candidate.reconciliation_required = True
        return candidate
    record = candidate.orders[event.client_order_id]
    if (
        event.cumulative_quantity != record.filled_quantity + event.quantity
        or event.cumulative_quote != record.filled_quote + event.quote_notional
    ):
        raise ValueError("execution cumulative totals mismatch")
    # A stop changes its quantity while it works; held base is its limit.
    overfill = (
        not is_stop(record.intent)
        and record.intent.quantity is not None
        and event.cumulative_quantity > record.intent.quantity
        or record.intent.quote_notional_cap is not None
        and event.cumulative_quote > record.intent.quote_notional_cap
    )
    if record.status in TERMINAL:
        raise ValueError("new execution after terminal watermark")
    changes = {}
    try:
        if overfill:
            raise SpotAccountingViolation("attributed order overfill exceeds reservation")
        if event.quantity:
            changes = _account_fill(candidate, event, record)
    except SpotAccountingViolation as exc:
        quarantined = state.model_copy(deep=True)
        quarantined.quarantine.append({"event": event.model_dump(mode="json"), "reason": str(exc)})
        quarantined.reconciliation_required = True
        return quarantined
    unknown = record.unknown_outcome
    if event.status == "unknown":
        candidate.reconciliation_required = True
        unknown = "cancel" if record.cancel_command_id else "submit"
    elif event.status in TERMINAL or unknown == "submit":
        unknown = None
    # A partial execution during cancel does not clear the pending cancellation.
    canceling = record.cancel_command_id and event.status not in TERMINAL
    changes.update(
        filled_quantity=event.cumulative_quantity,
        filled_quote=event.cumulative_quote,
        exchange_order_id=event.exchange_order_id,
        unknown_outcome=unknown,
        status="unknown" if unknown else "cancel_pending" if canceling else event.status,
    )
    if event.status in TERMINAL:
        changes["terminal_bar"] = candidate.bar_index
    if event.quantity:
        candidate.fill_count += 1
        if record.first_fill_price is None:
            changes["first_fill_price"] = event.price
    if event.trade_id:
        changes["trade_ids"] = (*record.trade_ids, event.trade_id)
    if event.status == "filled":
        done = candidate.filled_orders.get(event.purpose, 0) + 1
        candidate.filled_orders[event.purpose] = done
    _changed_order(candidate, record, **changes)
    candidate.events[event.event_id] = event
    if event.trade_id:
        candidate.trade_ids[event.trade_id] = event.event_id
    candidate.event_sequence = event.source_sequence
    candidate.trace.append({"kind": "execution", "event": event.model_dump(mode="json")})
    return candidate


def _order_facts(order):
    return {
        "generation": order.intent.generation,
        "status": order.status,
        "cumulative_quantity": decimal_text(order.filled_quantity),
        "cumulative_quote": decimal_text(order.filled_quote),
        "reserved_quote": decimal_text(order.reserved_quote),
        "reserved_base": decimal_text(order.reserved_base),
    }


def _at_exchange(status):
    return status not in TERMINAL and status not in {"pending", "covered"}


@exact
def _venue_facts(state, report):
    """Prove a complete exchange report against the open orders of the session.

    An exchange knows nothing about reservations or requested cancellations. An order
    that it lacks and never named did not reach it: it is offered again or it ends.
    """
    rows = {
        key: facts
        for key, facts in report.orders.items()
        if key in state.orders or facts.get("status") not in TERMINAL
    }
    if not set(rows) <= set(state.orders):
        raise ValueError("Spot reconciliation found an unknown working order")
    if set(report.working_order_ids) != {k for k, f in rows.items() if _at_exchange(f["status"])}:
        raise ValueError("Spot reconciliation working order mismatch")
    for key, order in list(state.orders.items()):
        facts = rows.get(key)
        if order.terminal_reconciled and facts is None:
            continue
        if facts is None or facts["status"] == "pending":
            if order.exchange_order_id or order.filled_quantity or order.status in TERMINAL:
                raise ValueError("Spot reconciliation lacks a known order")
            ended = {"status": "canceled" if order.cancel_command_id else "expired"}
            ended["terminal_bar"] = state.bar_index
            change = ended if withdrawn(state, order) else {"status": "pending"}
            _changed_order(state, order, unknown_outcome=None, **change)
            continue
        if (
            facts["generation"] != order.intent.generation
            or number(facts["cumulative_quantity"]) != order.filled_quantity
            or number(facts["cumulative_quote"]) != order.filled_quote
            or (facts["status"] in TERMINAL or order.status in TERMINAL)
            and facts["status"] != order.status
        ):
            raise ValueError("Spot reconciliation order mismatch")
        if order.unknown_outcome is not None:
            status = "cancel_pending" if order.cancel_command_id else facts["status"]
            _changed_order(state, order, unknown_outcome=None, status=status)


def _paper_facts(state, report, open_ids):
    working = {key for key in open_ids if _at_exchange(state.orders[key].status)}
    working |= {key for key in open_ids if state.orders[key].status == "pending"}
    if set(report.working_order_ids) != working or any(
        facts != _order_facts(state.orders[key]) for key, facts in report.orders.items()
    ):
        raise ValueError("Spot reconciliation order/reservation mismatch")


def paper_reconciliation(state):
    """Complete deterministic simulator facts; never venue reconciliation proof."""
    open_orders = {key: o for key, o in state.orders.items() if not o.terminal_reconciled}
    return SpotReconciliationV1(
        account_id=state.binding.account_id,
        session_id=state.binding.session_id,
        symbol=state.binding.symbol,
        revision=state.reconciliation_revision + 1,
        complete=True,
        source_sequence=state.event_sequence,
        quote_cash=state.account.quote_cash,
        net_base=state.account.net_base,
        orders={key: _order_facts(o) for key, o in open_orders.items()},
        working_order_ids=tuple(
            key for key, o in open_orders.items() if o.status not in {*TERMINAL, "covered"}
        ),
    )


@exact
def reconcile_spot_state(state, report):
    report = SpotReconciliationV1.model_validate(report)
    attributed(state, report)
    if not report.complete or report.revision <= state.reconciliation_revision or state.quarantine:
        raise ValueError("complete newer reconciliation required; unresolved quarantine")
    candidate = state.model_copy(deep=True)
    buffered = {**candidate.buffered_events}
    candidate.buffered_events = {}
    for event in sorted((*report.events, *buffered.values()), key=lambda e: e.source_sequence):
        candidate = apply_spot_event(candidate, event)
    for valuation in report.fee_valuations:
        candidate = apply_spot_fee_valuation(candidate, valuation)
    venue = candidate.binding.mode == VENUE_MODE
    # Orders already proven closed may be left out; every other one must be proven now.
    open_ids = {key for key, o in candidate.orders.items() if not o.terminal_reconciled}
    if (
        candidate.buffered_events
        or report.source_sequence != candidate.event_sequence
        or report.quote_cash != candidate.account.quote_cash
        or report.net_base != candidate.account.net_base
        or not venue
        and not open_ids <= set(report.orders) <= set(candidate.orders)
    ):
        raise ValueError("Spot reconciliation account/order mismatch")
    if len(set(report.working_order_ids)) != len(report.working_order_ids):
        raise ValueError("duplicate reconciled order identity")
    if venue:
        _venue_facts(candidate, report)
    else:
        _paper_facts(candidate, report, open_ids)
    for key in [key for key in candidate.orders if key in open_ids]:
        order = candidate.orders[key]
        if order.unknown_outcome is not None:
            raise ValueError("unknown submit/cancel outcome remains unreconciled")
        if order.status in TERMINAL:
            _changed_order(
                candidate,
                order,
                reserved_quote=ZERO,
                reserved_base=ZERO,
                allocations={},
                terminal_reconciled=True,
                closed_bar=candidate.bar_index,
            )
        elif order.status == "unknown":
            raise ValueError("unknown intent outcome remains unreconciled")
    candidate.reconciliation_required = False
    if not any(
        fee["quote_value"] is None and Decimal(fee["quantity"])
        for fee in candidate.account.fee_records.values()
    ):
        candidate.fee_reconciliation_required = False
        if candidate.controller.refusal_reason == "unvalued_fee":
            candidate.controller.refusal_reason = None
    candidate.reconciliation_revision = report.revision
    candidate.trace.append({"kind": "reconciliation", "revision": report.revision})
    return candidate
