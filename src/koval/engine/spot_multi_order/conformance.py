"""Public adapter acceptance runner and strict ordered Decimal comparison."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from koval.engine.spot_numbers import exact

from .account import cancel_spot_order, paper_reconciliation, replace_spot_order, submit_spot_order
from .execution import advance_spot
from .models import VENUE_MODE, SpotObservationV1
from .paper import SpotPaperSessionV1
from .state import create_spot_session, export_spot_state, restore_spot_state, spot_execution_report


@dataclass(frozen=True)
class SpotConformanceResultV1:
    matches: bool
    differences: tuple[str, ...]


def _without(row, *names):
    return {key: value for key, value in row.items() if key not in names}


def _decisions(report):
    """What paper and an exchange must share: decisions, executions and money.

    Acknowledgements, exchange identities and the protective stop exist only at an
    exchange, where the stop closes a basket that paper closes with a market order.
    """

    def shared(row):
        if row["kind"] == "refusal":
            return row
        if row["kind"] == "submit" and row["intent"]["purpose"] != "flatten":
            return row
        if row["kind"] != "execution" or Decimal(row["event"]["quantity"]) == 0:
            return None
        event = _without(
            row["event"],
            *("event_id", "trade_id", "exchange_order_id", "source_sequence", "timestamp_ms"),
        )
        if event["purpose"] == "flatten":
            event = _without(event, "client_order_id", "generation")
        return {"kind": "execution", "event": event}

    protocol = ("exchange_order_id", "accepted_sequence", "cancel_command_id", "trade_ids")
    # A covered target rests as well, and a book does not say why an order must leave.
    same = {"covered": "accepted", "expired": "canceled"}
    orders = {
        key: {**_without(row, *protocol), "status": same.get(row["status"], row["status"])}
        for key, row in report["orders"].items()
        if row["intent"]["purpose"] != "flatten"
    }
    return {
        **report,
        "binding": _without(report["binding"], "mode"),
        "basket": _without(
            report["basket"], "last_close_observation", "close_generation", "terminal_command_id"
        ),
        "orders": orders,
        "order_sequence": list(orders),
        "lots": {k: _without(row, "creation_sequence") for k, row in report["lots"].items()},
        "trace": [row for row in map(shared, report["trace"]) if row],
        "history": _without(report["history"], "orders", "trace_rows", "dropped"),
    }


def _comparable(expected, actual):
    """Reduce a paper and an exchange report to what they share."""
    pair = [expected, actual]
    if not all(isinstance(r, dict) and {"binding", "history", "trace"} <= set(r) for r in pair):
        return pair
    modes = [r["binding"].get("mode") for r in pair]
    if modes.count(VENUE_MODE) != 1:
        return _aligned(expected, actual)
    return [_decisions(report) for report in pair]


def _aligned(expected, actual):
    """Limit a complete report to what a bounded one still holds; totals stay compared."""
    pair = [expected, actual]
    if expected["history"]["complete"] == actual["history"]["complete"]:
        return pair
    whole = 0 if expected["history"]["complete"] else 1
    part = pair[1 - whole]
    first_bar = part["history"]["first_bar"]
    shortened = dict(pair[whole])
    for name, gone in part["history"]["dropped"].items():
        shortened[name] = shortened[name][gone:]
    for name in ("orders", "lots"):
        shortened[name] = {
            key: row
            for key, row in shortened[name].items()
            if key in part[name] or row["closed_bar"] is None or row["closed_bar"] >= first_bar
        }
    pair[whole] = shortened
    scope = {"complete", "first_bar", "dropped"}
    return [
        {**r, "history": {k: v for k, v in r["history"].items() if k not in scope}} for r in pair
    ]


@exact
def compare_spot_execution_reports(expected, actual, *, absolute_tolerance="0.000000000000000001"):
    tolerance = Decimal(absolute_tolerance)
    if not tolerance.is_finite() or not 0 <= tolerance <= Decimal("1e-18"):
        raise ValueError("fixture tolerance must be finite, nonnegative and <=1e-18")
    differences = []

    def compare(left, right, path):
        if isinstance(left, dict):
            if not isinstance(right, dict):
                differences.append(f"{path}: expected object")
                return
            for key, value in left.items():
                if key not in right:
                    differences.append(f"{path}.{key}: missing")
                else:
                    compare(value, right[key], f"{path}.{key}")
        elif isinstance(left, list):
            if not isinstance(right, list) or len(left) != len(right):
                differences.append(f"{path}: ordered list length mismatch")
            else:
                for i, (a, b) in enumerate(zip(left, right, strict=True)):
                    compare(a, b, f"{path}[{i}]")
        elif isinstance(left, str) and isinstance(right, str):
            field = path.rsplit(".", 1)[-1]
            tolerant = {
                "cash",
                "quote_cash",
                "allocation_cash",
                "net_equity",
                "gross_equity",
                "realized_profit",
                "gross_average",
                "fee_adjusted_unit_cost",
                "inventory_cost",
                "marked_inventory",
                "cost",
            }
            exact_numbers = {
                "base_quantity",
                "base_reserved",
                "free_base",
                "quote_reserved",
                "order_quote_reserved",
                "cycle_quote_reserved",
                "cleanup_quote_reserved",
                "free_quote",
                "quantity",
                "price",
                "limit_price",
                "quote_notional_cap",
                "quote_notional",
                "cumulative_quantity",
                "cumulative_quote",
                "reserved_base",
                "reserved_quote",
                "gross_bought_base",
                "gross_buy_notional",
                "terminal_holding",
            }
            if field not in tolerant | exact_numbers:
                if left != right:
                    differences.append(f"{path}: identity/status mismatch {left!r} != {right!r}")
                return
            try:
                a, b = Decimal(left), Decimal(right)
            except InvalidOperation:
                if left != right:
                    differences.append(f"{path}: {left!r} != {right!r}")
            else:
                difference = abs(a - b)
                allowed = tolerance if field in tolerant else Decimal(0)
                if (
                    not a.is_finite()
                    or not b.is_finite()
                    or a >= 0 > b
                    or difference
                    and (not allowed or difference >= allowed)
                ):
                    differences.append(f"{path}: {left} != {right}")
        elif type(left) is not type(right) or left != right:
            differences.append(f"{path}: {left!r} != {right!r}")

    compare(*_comparable(expected, actual), "report")
    return SpotConformanceResultV1(not differences, tuple(differences))


def acceptance_snapshot(state, mark):
    report = spot_execution_report(state, mark=mark)
    report["phase"] = state.controller.phase
    report["order_states"] = [
        {
            "client_order_id": key,
            "generation": o.intent.generation,
            "status": o.status,
            "unknown_outcome": o.unknown_outcome,
            "filled_quantity": str(o.filled_quantity),
            "reserved_quote": str(o.reserved_quote),
            "reserved_base": str(o.reserved_base),
        }
        for key, o in state.orders.items()
    ]
    report["fills"] = [
        {
            "client_order_id": e.client_order_id,
            "purpose": e.purpose,
            "side": e.side,
            "quantity": str(e.quantity),
            "price": str(e.price),
            "fees": [f.model_dump(mode="json") for f in e.fees],
        }
        for e in state.events.values()
        if e.quantity
    ]
    report["intents"] = [
        {
            "client_order_id": o.intent.client_order_id,
            "purpose": o.intent.purpose,
            "slot_id": o.intent.slot_id,
            "generation": o.intent.generation,
            "quantity": None if o.intent.quantity is None else str(o.intent.quantity),
            "quote_notional_cap": None
            if o.intent.quote_notional_cap is None
            else str(o.intent.quote_notional_cap),
            "limit_price": None if o.intent.limit_price is None else str(o.intent.limit_price),
        }
        for o in state.orders.values()
    ]
    return report


def run_spot_fixture(fixture):
    if (
        fixture.get("version") != "koval_spot_fixture_v1"
        or fixture.get("ordering_policy") != "open_low_high_close"
    ):
        raise ValueError("unsupported Spot fixture version/ordering")
    paper = None
    if fixture["driver"] == "paper":
        paper = SpotPaperSessionV1(
            fixture["binding"],
            fixture["graph"],
            fixture["instrument"],
            fixture["policy"],
            on_record=lambda record: None,
        )
        state = paper.state
    elif fixture["driver"] == "controller_events":
        state = create_spot_session(
            fixture["binding"], fixture["recipe"], fixture["instrument"], fixture["policy"]
        )
    else:
        raise ValueError("unsupported fixture driver")
    differences = []
    for index, step in enumerate(fixture["observations"]):
        if paper is not None:
            if step["kind"] == "candle":
                paper.on_candle(step["candle"])
            elif step["kind"] == "command":
                paper.command(step["payload"])
            else:
                raise ValueError("unsupported paper fixture observation")
            state = paper.state
        else:
            payload = step.get("payload", {})
            kind = step["kind"]
            if kind == "simulator_reconciliation":
                kind = "reconciliation"
                payload = paper_reconciliation(state).model_dump(mode="json")
            if kind == "restore":
                state = restore_spot_state(export_spot_state(state), expected_binding=state.binding)
            else:
                try:
                    if kind == "submit_request":
                        next_state = submit_spot_order(state, payload)
                    elif kind == "cancel_request":
                        next_state = cancel_spot_order(
                            state,
                            payload["client_order_id"],
                            command_id=payload["command_id"],
                            generation=payload["generation"],
                        )
                    elif kind == "replace_request":
                        next_state = replace_spot_order(state, payload)
                    else:
                        observation = SpotObservationV1(
                            observation_id=f"fixture-{index}",
                            sequence=state.observation_sequence + 1,
                            timestamp_ms=index,
                            kind=kind,
                            payload=payload,
                        )
                        next_state = advance_spot(state, observation).state
                except ValueError as exc:
                    import re

                    if not step.get("expect_error") or not re.search(
                        step["expect_error"], str(exc)
                    ):
                        raise
                else:
                    if step.get("expect_error"):
                        differences.append(
                            f"observation[{index}]: expected refusal {step['expect_error']}"
                        )
                    state = next_state
        result = compare_spot_execution_reports(
            step["expected"], acceptance_snapshot(state, step["mark"])
        )
        differences.extend(f"observation[{index}]: {d}" for d in result.differences)
    return SpotConformanceResultV1(not differences, tuple(differences))
