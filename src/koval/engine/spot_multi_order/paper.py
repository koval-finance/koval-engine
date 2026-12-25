"""Dedicated paper driver using the same public reducer and recipe decisions."""

from koval.engine.backtest_engine import ExecutionCapabilities
from koval.engine.spot_numbers import decimal_text, exact, number

from .account import paper_reconciliation
from .journal import STEPS, JournaledSession, candle_processed, next_candle
from .matching import eligible, modeled_event, status_event
from .models import FEATURES, TERMINAL, ZERO
from .retention import open_candle


def _candle_received(state, facts):
    candidate = next_candle(state, facts)
    _, _, high, low, _, volume = candidate.last_candle
    candidate.bar_index += 1
    open_candle(candidate, candidate.bar_index)
    candidate.bar_in_progress = True
    candidate.liquidity_allowance = volume * candidate.policy.maximum_volume_participation
    candidate.liquidity_used = ZERO
    levels = [
        o.intent.limit_price
        for o in candidate.orders.values()
        if eligible(candidate, o)
        and o.intent.limit_price is not None
        and low <= o.intent.limit_price <= high
    ]
    if len(levels) > 1:
        candidate.trace.append(
            {
                "kind": "ambiguity",
                "bar_index": candidate.bar_index,
                "candidates": [decimal_text(p) for p in levels],
                "policy": "open_low_high_close",
                "selected": "chronological_crossings",
            }
        )
    return candidate


def _liquidity_allocation(state, facts):
    # Persist input/capacity before accounting the simulated execution.
    candidate = state.model_copy(deep=True)
    candidate.liquidity_used += number(facts["quantity"])
    return candidate


def _stop_reference_consumed(state, facts):
    candidate = state.model_copy(deep=True)
    candidate.stop_reference_bar = candidate.bar_index
    return candidate


def _end_of_data(state, facts):
    candidate = state.model_copy(deep=True)
    candidate.finished = True
    return candidate


class SpotPaperSessionV1(JournaledSession):
    """Serialized offline/paper OHLC session; no broker or transport injection."""

    target = "paper"
    mode = "paper"
    journal = "koval_spot_paper_journal_v2"
    steps = {
        **STEPS,
        "candle_received": exact(_candle_received),
        "liquidity_allocation": exact(_liquidity_allocation),
        "stop_reference_consumed": _stop_reference_consumed,
        "candle_processed": candle_processed,
        "end_of_data": _end_of_data,
    }

    @staticmethod
    def capabilities():
        return ExecutionCapabilities((2,), (*FEATURES, "spot_dca_v1", "spot_grid_v1"))

    def _drain(self):
        for _ in range(512):
            if self._state.reconciliation_required or self._state.quarantine:
                return
            pending = next((o for o in self._state.orders.values() if o.status == "pending"), None)
            if pending:
                self._execution(status_event(self._state, pending, "accepted", self._timestamp))
                continue
            canceled = next(
                (o for o in self._state.orders.values() if o.status == "cancel_pending"), None
            )
            if canceled:
                self._execution(status_event(self._state, canceled, "canceled", self._timestamp))
                continue
            if any(
                o.status in TERMINAL and not o.terminal_reconciled
                for o in self._state.orders.values()
            ):
                self._observe(
                    "reconciliation", paper_reconciliation(self._state).model_dump(mode="json")
                )
                continue
            return
        raise RuntimeError("Spot transition drain did not converge")

    def _execution(self, event):
        self._observe("executions", {"events": [event.model_dump(mode="json")]})

    def _price(self, price, phase):
        self._observe(
            "price",
            {"price": decimal_text(price), "bar_index": self._state.bar_index, "phase": phase},
        )
        self._drain()

    def _match(self, key, reference, at_open):
        order = self._state.orders[key]
        event = modeled_event(
            self._state, order, reference, at_open=at_open, timestamp_ms=self._timestamp
        )
        if event is None:
            return
        # Persist input/capacity before accounting the simulated execution.
        if event.quantity:
            self._step("liquidity_allocation", {"quantity": decimal_text(event.quantity)})
        self._execution(event)
        self._drain()

    def _point(self, reference, phase, at_open=False):
        state = self._state
        stop = state.controller.stop
        if (
            stop is not None
            and state.account.net_base
            and reference <= stop
            and state.controller.phase != "stopped_holding"
        ):
            self._price(reference, phase)

        # Sells already working at this point execute before a target-touch
        # observation freezes/cancels any remaining orders.
        def priority(order):
            return (
                0 if order.intent.purpose == "flatten" else 1 if order.intent.side == "sell" else 2,
                order.accepted_sequence,
                order.intent.client_order_id,
            )

        initial = sorted(list(self._state.orders.values()), key=priority)
        for old in initial:
            order = self._state.orders[old.intent.client_order_id]
            if not eligible(self._state, order) or order.intent.side != "sell":
                continue
            if order.intent.order_type == "market":
                emergency = (
                    order.intent.purpose == "flatten"
                    and self._state.controller.terminal_reason == "stop"
                    and self._state.stop_reference_bar != self._state.bar_index
                )
                if not at_open and not emergency:
                    continue
            elif reference < order.intent.limit_price:
                continue
            self._match(order.intent.client_order_id, reference, at_open)
            if order.intent.purpose == "flatten" and not at_open:
                self._step("stop_reference_consumed", {})
        self._price(reference, phase)
        for old in initial:
            order = self._state.orders[old.intent.client_order_id]
            if self._state.controller.terminal_action or self._state.reconciliation_required:
                break
            if not eligible(self._state, order) or order.intent.side != "buy":
                continue
            if (
                order.intent.order_type == "market"
                and not at_open
                or order.intent.limit_price is not None
                and reference > order.intent.limit_price
            ):
                continue
            self._match(order.intent.client_order_id, reference, at_open)
            if (
                self._state.controller.stop is not None
                and self._state.account.net_base
                and reference <= self._state.controller.stop
            ):
                self._point(reference, phase, at_open=False)
                break

    def _leg(self, start, end, phase):
        cursor = start
        descending = end < start
        while cursor != end:
            candidates = [end]
            for order in self._state.orders.values():
                if eligible(self._state, order) and order.intent.limit_price is not None:
                    price = order.intent.limit_price
                    if (
                        descending
                        and order.intent.side == "buy"
                        and end <= price < cursor
                        or not descending
                        and order.intent.side == "sell"
                        and cursor < price <= end
                    ):
                        candidates.append(price)
            stop = self._state.controller.stop
            if (
                descending
                and stop is not None
                and self._state.account.net_base
                and end <= stop < cursor
            ):
                candidates.append(stop)
            following = max(candidates) if descending else min(candidates)
            self._point(following, phase)
            cursor = following

    @exact
    def on_candle(self, candle):
        self._usable()
        if self._state.finished:
            raise ValueError("Spot paper session has reached end of data")
        if self._state.bar_in_progress:
            raise RuntimeError("incomplete candle requires fresh recovery")
        values = self._next_values(candle)
        if values is None:
            return
        timestamp, opening, high, low, close, _ = values
        self._timestamp = int(timestamp)
        self._step("candle_received", {"candle": [decimal_text(value) for value in values]})
        for order in list(self._state.orders.values()):
            if (
                eligible(self._state, order)
                and order.intent.expires_after_bars
                and self._state.bar_index
                >= order.intent.activation_bar + order.intent.expires_after_bars
            ):
                self._execution(status_event(self._state, order, "expired", self._timestamp))
        self._drain()
        self._point(opening, "open", True)
        self._leg(opening, low, "descending")
        self._leg(low, high, "ascending")
        self._leg(high, close, "close")
        self._price(close, "close")
        self._observe("closed_bar", self._decision(self._state))
        self._drain()
        self._step("candle_processed", {"graph_state": self._strategy.export_graph_state()})
        self._checkpoint_after(self._state.bar_index + 1)

    def command(self, command):
        self._observe("command", command)
        self._drain()

    @exact
    def finish(self, *, policy=None):
        action = policy or self._state.binding.end_of_data_policy
        if self._state.finished:
            prior = self._state.commands.get("end-of-data")
            if prior is None or prior["action"] != action:
                raise ValueError("conflicting end-of-data policy")
            return
        self.command({"command_id": "end-of-data", "action": action, "reason": "end_of_data"})
        if action == "stop_and_flatten" and not self._state.reconciliation_required:
            # One synthetic closing observation, sharing the final bar's unused
            # volume. It is never an extra candle or a refreshed allowance.
            for order in list(self._state.orders.values()):
                if (
                    order.intent.purpose == "flatten"
                    and order.status not in TERMINAL
                    and self._state.mark is not None
                ):
                    self._match(order.intent.client_order_id, self._state.mark, False)
        self._step("end_of_data", {})
        self._checkpoint()

    def restore_state(self, document, *, journal_suffix=()):
        """Continue from an exported state or a checkpoint record and the records after it."""
        state = self._restored(document, journal_suffix)
        if state.bar_in_progress or state.pending_observation is not None:
            raise ValueError(
                "incomplete candle checkpoint requires complete committed journal suffix"
            )
        self._adopt(state)
