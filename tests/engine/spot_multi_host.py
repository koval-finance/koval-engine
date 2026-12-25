"""A host written against the 0.12.7-0.12.12 public API, as a historical adapter is.

It keeps one state object in memory, copies and changes it with public functions and
assignments, journals a full state in each record and builds its final result from
``state.events``, ``state.orders``, ``state.trace`` and ``state.equity_curve``. It must
keep working without edits while those releases of an adapter are supported.
"""

from copy import deepcopy
from decimal import Decimal

import numpy as np

from koval.engine.spot_multi_order import (
    SpotObservationV1,
    SpotRecipeV1,
    advance_spot,
    create_spot_session,
    export_spot_state,
    paper_reconciliation,
    restore_spot_state,
    spot_content_hash,
    spot_execution_report,
)
from koval.engine.spot_multi_order.matching import eligible, modeled_event, status_event
from koval.engine.spot_numbers import decimal_text, exact, number
from koval.strategy.block_assembler import assemble_from_graph

TERMINAL = {"filled", "canceled", "expired", "rejected"}


class HistoricalHost:
    def __init__(self, binding, graph, instrument, policy, *, on_record=lambda record: None):
        block = graph["blocks"][-1]
        recipe = SpotRecipeV1(kind=block["type"].removeprefix("exec.spot_"), params=block["params"])
        self._state = create_spot_session(binding, recipe, instrument, policy)
        self._strategy = assemble_from_graph(graph)
        self._strategy.config = {"symbol": "BTCUSDT", "timeframe": "1m"}
        self._sink = on_record
        self._timestamp = 0

    @property
    def state(self):
        return self._state.model_copy(deep=True)

    def _persist(self, candidate, kind):
        record = {
            "version": "host_journal",
            "session_id": candidate.binding.session_id,
            "sequence": self._state.journal_sequence + 1,
            "previous_sha256": self._state.journal_sha256,
            "kind": kind,
            "state": export_spot_state(candidate),
        }
        record["sha256"] = spot_content_hash(record)
        self._sink(deepcopy(record))
        candidate.journal_sequence = record["sequence"]
        candidate.journal_sha256 = record["sha256"]
        self._state = candidate

    def _observe(self, kind, payload):
        sequence = self._state.observation_sequence + 1
        observation = SpotObservationV1(
            observation_id=f"paper-o{sequence}",
            sequence=sequence,
            timestamp_ms=self._timestamp,
            kind=kind,
            payload=payload,
        )
        candidate = self._state.model_copy(deep=True)
        candidate.pending_observation = observation.model_dump(mode="json")
        self._persist(candidate, "observation_received")
        transition = advance_spot(self._state, observation)
        transition.state.pending_observation = None
        self._persist(transition.state, kind)

    def _execution(self, event):
        self._observe("executions", {"events": [event.model_dump(mode="json")]})

    def _drain(self):
        while not (self._state.reconciliation_required or self._state.quarantine):
            orders = self._state.orders.values()
            waiting = next((o for o in orders if o.status in {"pending", "cancel_pending"}), None)
            if waiting:
                status = "accepted" if waiting.status == "pending" else "canceled"
                self._execution(status_event(self._state, waiting, status, self._timestamp))
            elif any(o.status in TERMINAL and not o.terminal_reconciled for o in orders):
                facts = paper_reconciliation(self._state)
                self._observe("reconciliation", facts.model_dump(mode="json"))
            else:
                return

    def _price(self, price, phase):
        bar = self._state.bar_index
        self._observe("price", {"price": decimal_text(price), "bar_index": bar, "phase": phase})
        self._drain()

    def _match(self, key, reference, at_open):
        event = modeled_event(
            self._state,
            self._state.orders[key],
            reference,
            at_open=at_open,
            timestamp_ms=self._timestamp,
        )
        if event is None:
            return
        if event.quantity:
            candidate = self._state.model_copy(deep=True)
            candidate.liquidity_used += event.quantity
            self._persist(candidate, "liquidity_allocation")
        self._execution(event)
        self._drain()

    def _point(self, reference, phase, at_open=False):
        controller = self._state.controller
        held = self._state.account.net_base and controller.phase != "stopped_holding"
        if controller.stop is not None and held and reference <= controller.stop:
            self._price(reference, phase)
        rank = {"flatten": 0, "target": 1, "grid_sell": 1}
        working = sorted(
            self._state.orders.values(),
            key=lambda o: (rank.get(o.intent.purpose, 2), o.accepted_sequence),
        )
        keys = [o.intent.client_order_id for o in working]
        for key in keys:
            order = self._state.orders[key]
            if not eligible(self._state, order) or order.intent.side != "sell":
                continue
            if order.intent.order_type == "market":
                protective = (
                    self._state.controller.terminal_reason == "stop"
                    and self._state.stop_reference_bar != self._state.bar_index
                )
                if not at_open and not protective:
                    continue
            elif reference < order.intent.limit_price:
                continue
            self._match(key, reference, at_open)
            if order.intent.purpose == "flatten" and not at_open:
                candidate = self._state.model_copy(deep=True)
                candidate.stop_reference_bar = candidate.bar_index
                self._persist(candidate, "stop_reference_consumed")
        self._price(reference, phase)
        for key in keys:
            if self._state.controller.terminal_action:
                break
            order = self._state.orders[key]
            if not eligible(self._state, order) or order.intent.side != "buy":
                continue
            limit = order.intent.limit_price
            if (limit is None and not at_open) or (limit is not None and reference > limit):
                continue
            self._match(key, reference, at_open)
            stop = self._state.controller.stop
            if stop is not None and self._state.account.net_base and reference <= stop:
                self._point(reference, phase)
                break

    def _leg(self, start, end, phase):
        cursor, falling = start, end < start
        while cursor != end:
            points = [end]
            for order in self._state.orders.values():
                price = order.intent.limit_price
                if price is None or not eligible(self._state, order):
                    continue
                side = order.intent.side
                if falling and side == "buy" and end <= price < cursor:
                    points.append(price)
                if not falling and side == "sell" and cursor < price <= end:
                    points.append(price)
            stop = self._state.controller.stop
            if falling and stop is not None and self._state.account.net_base:
                if end <= stop < cursor:
                    points.append(stop)
            cursor = max(points) if falling else min(points)
            self._point(cursor, phase)

    @exact
    def on_candle(self, candle):
        values = [number(value) for value in candle]
        timestamp, opening, high, low, close, volume = values
        self._timestamp = int(timestamp)
        candidate = self._state.model_copy(deep=True)
        candidate.bar_index += 1
        candidate.bar_in_progress = True
        candidate.last_candle = values
        candidate.history = (candidate.history + [values])[-1000:]
        candidate.liquidity_allowance = volume * candidate.policy.maximum_volume_participation
        candidate.liquidity_used = Decimal(0)
        crossed = [
            o.intent.limit_price
            for o in candidate.orders.values()
            if eligible(candidate, o)
            and o.intent.limit_price is not None
            and low <= o.intent.limit_price <= high
        ]
        if len(crossed) > 1:
            candidate.trace.append(
                {
                    "kind": "ambiguity",
                    "bar_index": candidate.bar_index,
                    "candidates": [decimal_text(price) for price in crossed],
                    "policy": "open_low_high_close",
                    "selected": "chronological_crossings",
                }
            )
        self._persist(candidate, "candle_received")
        self._drain()
        self._point(opening, "open", True)
        self._leg(opening, low, "descending")
        self._leg(low, high, "ascending")
        self._leg(high, close, "close")
        self._price(close, "close")
        request = self._evaluate(values)
        self._observe(
            "closed_bar",
            {
                "bar_index": self._state.bar_index,
                "close": decimal_text(close),
                "start": bool(request and request.start),
                "stop_hold": bool(request and request.stop_hold),
                "stop_flatten": bool(request and request.stop_flatten),
                "decision_timestamp_ms": int(timestamp) + 60000,
            },
        )
        self._drain()
        candidate = self._state.model_copy(deep=True)
        candidate.graph_state = self._strategy.export_graph_state()
        equity = Decimal(self.report(mark=close)["net_equity"])
        peak = candidate.peak_equity = max(candidate.peak_equity, equity)
        candidate.maximum_drawdown = max(candidate.maximum_drawdown, (peak - equity) / peak)
        candidate.equity_curve.append(
            {
                "timestamp_ms": int(timestamp) + 60000,
                "net_equity": decimal_text(equity),
                "inventory": decimal_text(candidate.account.net_base),
            }
        )
        candidate.bar_in_progress = False
        self._persist(candidate, "candle_processed")

    def _evaluate(self, values):
        strategy, state = self._strategy, self._state
        strategy.timestamp_ms = self._timestamp
        strategy.decision_timestamp_ms = self._timestamp + 60000
        strategy.bar_index = state.bar_index
        (strategy.open, strategy.high, strategy.low, strategy.close, strategy.volume) = map(
            float, values[1:]
        )
        rows = np.array([[float(value) for value in row] for row in state.history])
        (
            strategy.opens,
            strategy.highs,
            strategy.lows,
            strategy.closes,
            strategy.volumes,
        ) = rows[:, 1:].T
        strategy.position_size = float(state.account.net_base)
        strategy.position_direction = "long" if strategy.position_size else None
        strategy.spot_runtime = self.report(mark=values[4])
        strategy.on_bar()
        return strategy.get_spot_recipe_request()

    def report(self, *, mark):
        report = spot_execution_report(self._state, mark=mark)
        report["fills"] = [
            event.model_dump(mode="json") for event in self._state.events.values() if event.quantity
        ]
        return report

    def restore(self, document, records=()):
        state = restore_spot_state(document, expected_binding=self._state.binding)
        for record in records:
            unsigned = {key: value for key, value in record.items() if key != "sha256"}
            assert spot_content_hash(unsigned) == record["sha256"]
            assert record["previous_sha256"] == state.journal_sha256
            state = restore_spot_state(record["state"], expected_binding=self._state.binding)
            state.journal_sequence = record["sequence"]
            state.journal_sha256 = record["sha256"]
        if state.graph_state:
            self._strategy.restore_graph_state(state.graph_state)
        self._state = state
        self._timestamp = int(state.last_candle[0]) if state.last_candle else 0
        return self
