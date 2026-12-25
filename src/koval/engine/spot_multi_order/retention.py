"""Bounded session memory: 200 closed candles, the open one and what is still needed.

Append-only tables are cut into candles. A closed candle becomes one immutable text, so
a document or a hash of a long session costs as much as one of a short session.
"""

import json
from itertools import islice

from .models import (
    RETAINED_CANDLES,
    SpotPastCandle,
    SpotTotals,
    canonical_json,
    text_sha256,
)


def totals(state) -> SpotTotals:
    return SpotTotals(
        bar=state.opened.bar,
        observations=state.observation_sequence,
        events=state.event_sequence,
        trace=state.dropped.trace + len(state.trace),
        equity_curve=state.dropped.equity_curve + len(state.equity_curve),
        valuations=state.dropped.valuations + len(state.valuations),
    )


def trace_since(state, count):
    """Rows added after the trace had ``count`` rows, whatever left the memory since."""
    added = totals(state).trace - count
    return state.trace[-added:] if added else []


def _last(items, count):
    return list(islice(reversed(items), count))[::-1]


def open_rows(state) -> dict:
    """Rows recorded since the open candle began."""
    start, end = state.opened, totals(state)
    return {
        "observations": [
            list(row)
            for row in _last(state.observations.items(), end.observations - start.observations)
        ],
        "events": [e.json_row for e in _last(state.events.values(), end.events - start.events)],
        "trace": _last(state.trace, end.trace - start.trace),
        "equity_curve": _last(state.equity_curve, end.equity_curve - start.equity_curve),
        "valuations": _last(state.valuations.values(), end.valuations - start.valuations),
    }


def _packed_bar(state):
    return state.past[-1].end.bar if state.past else state.floor.bar


def _latest_ids(state):
    """The controllers read the last order of each slot and purpose in the current cycle."""
    cycle = f"c{state.controller.cycle}"
    return set(
        {
            (o.intent.slot_id, o.intent.purpose): key
            for key, o in state.orders.items()
            if o.intent.cycle_id == cycle
        }.values()
    )


def retained_orders(state) -> dict:
    latest, oldest = _latest_ids(state), state.floor.bar
    return {
        key: o
        for key, o in state.orders.items()
        if o.closed_bar is None or o.closed_bar > oldest or key in latest
    }


def retained_lots(state) -> dict:
    return {
        key: lot
        for key, lot in state.account.lots.items()
        if lot.quantity or lot.closed_bar is None or lot.closed_bar > state.floor.bar
    }


def _inside_past(state, closed_bar):
    return closed_bar is not None and state.floor.bar < closed_bar <= _packed_bar(state)


def loose_orders(state):
    """Retained orders that no closed candle contains."""
    return [o for o in retained_orders(state).values() if not _inside_past(state, o.closed_bar)]


def loose_lots(state):
    lots = retained_lots(state).values()
    return [lot for lot in lots if lot.quantity or not _inside_past(state, lot.closed_bar)]


def open_candle(state, bar):
    """Close the candle that ended, then forget what left the retained window."""
    if bar <= state.opened.bar:
        return
    before, end = _packed_bar(state), totals(state)
    rows = open_rows(state)
    rows["orders"] = [
        o.json_row
        for o in state.orders.values()
        if o.closed_bar is not None and before < o.closed_bar <= end.bar
    ]
    rows["lots"] = [
        lot.json_row
        for lot in state.account.lots.values()
        if lot.closed_bar is not None and before < lot.closed_bar <= end.bar
    ]
    rows = {name: values for name, values in rows.items() if values}
    if rows:
        text = canonical_json({"bar": end.bar, **rows})
        state.past.append(SpotPastCandle(text, text_sha256(text), end))
    state.opened = end._replace(bar=bar)
    if len(state.past) > RETAINED_CANDLES:
        state.floor = state.past.pop(0).end
        _forget(state)


def _forget(state):
    # Direct writes: validation would rebuild every shared row.
    fields, account, floor = state.__dict__, state.account.__dict__, state.floor
    kept = state.observation_sequence - floor.observations
    fields["observations"] = dict(_last(state.observations.items(), kept))
    recent = _last(state.events.values(), state.event_sequence - floor.events)
    fields["trade_ids"] = {e.trade_id: e.event_id for e in recent if e.trade_id}
    account["fee_records"] = {
        key: fee for key, fee in account["fee_records"].items() if fee["quote_value"] is None
    }
    if state.binding.mode == "historical":
        return
    fields["orders"] = retained_orders(state)
    account["lots"] = retained_lots(state)
    fields["replacements"] = {k: v for k, v in state.replacements.items() if k in state.orders}
    fields["events"] = {e.event_id: e for e in recent}
    gone = {name: count - getattr(state.dropped, name) for name, count in floor._asdict().items()}
    fields["trace"] = state.trace[gone["trace"] :]
    fields["equity_curve"] = state.equity_curve[gone["equity_curve"] :]
    fields["valuations"] = dict(islice(state.valuations.items(), gone["valuations"], None))
    state.dropped = floor


def read_past(texts, floor):
    """Parse closed candles and count their rows from ``floor``."""
    candles, parsed, end = [], [], floor
    for text in texts:
        rows = json.loads(text)
        end = SpotTotals(
            rows["bar"],
            *(
                count + len(rows.get(name, ()))
                for name, count in end._asdict().items()
                if name != "bar"
            ),
        )
        candles.append(SpotPastCandle(text, text_sha256(text), end))
        parsed.append(rows)
    return candles, parsed
