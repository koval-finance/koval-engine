"""Venue driver: the reducer decides, a host-owned broker makes its book real.

The session holds no transport. It records what must exist at the exchange, hands that
book to the broker and reads executions back; nothing here simulates a trade.
"""

import inspect
from typing import Protocol

from koval.engine.backtest_engine import ExecutionCapabilities
from koval.engine.spot_contract import SpotIdentity
from koval.engine.spot_numbers import decimal_text, exact

from .execution import advance_spot
from .journal import STEPS, JournaledSession, candle_processed, next_candle
from .models import (
    FEATURES,
    TERMINAL,
    VENUE_MODE,
    SpotExecutionEventV1,
    SpotReconciliationV1,
    SpotVenueBookV1,
    SpotVenueStopV1,
    is_stop,
    live_bar,
    withdrawn,
)
from .retention import open_candle

# A broker that never becomes quiet is read again at the next call of the host.
MAXIMUM_ROUNDS = 20


class SpotVenueBroker(Protocol):
    """One account and symbol of an exchange, owned by the host."""

    target: str
    spot_identity: SpotIdentity

    def apply(self, book: SpotVenueBookV1) -> None:
        """Make the exchange match ``book``. Repeating a book sends nothing twice."""
        ...

    def poll(self) -> tuple[SpotExecutionEventV1, ...]:
        """New events in the order of the exchange, numbered after the session's last one."""
        ...

    def reconcile(self) -> SpotReconciliationV1:
        """Everything the exchange knows about this session's orders and balances."""
        ...


def _next_candle_opened(state):
    if live_bar(state) == state.bar_index:
        return state
    candidate = state.model_copy(deep=True)
    candidate.bar_index += 1
    open_candle(candidate, candidate.bar_index)
    return candidate


def _belongs_to_next_candle(state, event):
    """Paper trades between two closes. Only answers to the session belong to the close."""
    order = state.orders.get(event["client_order_id"])
    requested = order is not None and order.cancel_command_id
    return float(event["quantity"]) > 0 or event["status"] in TERMINAL and not requested


def _events(state, facts):
    if any(_belongs_to_next_candle(state, event) for event in facts["payload"]["events"]):
        state = _next_candle_opened(state)
    return advance_spot(state, facts).state


def _with_candle(state, row):
    return _next_candle_opened(next_candle(state, {"candle": row}))


def _candle(state, facts):
    closed = advance_spot(_with_candle(state, facts["candle"]), facts["observation"]).state
    return candle_processed(closed, facts)


def _content(book):
    return {key: value for key, value in book.items() if key != "revision"}


@exact
def venue_book(state):
    """What must exist at the exchange now, numbered after the last recorded book."""
    orders = [
        o for o in state.orders.values() if o.status not in TERMINAL and not withdrawn(state, o)
    ]
    stops = [o.intent for o in orders if is_stop(o.intent)]
    others = [o.intent for o in orders if not is_stop(o.intent)]
    markets = [intent for intent in others if intent.order_type == "market"]
    if len(markets) > 1 or len(stops) > 1:
        raise ValueError("a venue book has at most one market order and one stop")
    limits = [intent for intent in others if intent.order_type == "limit"]
    targets = [intent for intent in limits if intent.side == "sell"]
    return SpotVenueBookV1(
        revision=(state.venue_book or {"revision": 0})["revision"] + 1,
        market=markets[0] if markets else None,
        buys=tuple(intent for intent in limits if intent.side == "buy"),
        targets=tuple(sorted(targets, key=lambda intent: intent.limit_price)),
        stop=SpotVenueStopV1(
            client_order_id=stops[0].client_order_id,
            price=state.controller.stop,
            quantity=stops[0].quantity,
            generation=stops[0].generation,
        )
        if stops
        else None,
    )


def _book(state, facts):
    if facts["book"] != venue_book(state).model_dump(mode="json"):
        raise ValueError("recorded venue book differs from the session's orders")
    candidate = state.model_copy(deep=True)
    candidate.venue_book = facts["book"]
    return candidate


def _admitted(broker, binding):
    """Refuse a foreign broker by static lookups, before any code of it runs."""
    target = inspect.getattr_static(broker, "target", None)
    if type(target) is not str or target != VENUE_MODE:
        raise ValueError("a venue session requires a binance_spot_testnet broker target")
    expected = SpotIdentity(
        binding.account_id, binding.symbol, binding.base_asset, binding.quote_asset
    )
    identity = inspect.getattr_static(broker, "spot_identity", None)
    if type(identity) is not SpotIdentity or identity != expected:
        raise ValueError("incompatible Spot Testnet identity")
    for method in ("apply", "poll", "reconcile"):
        if not callable(inspect.getattr_static(broker, method, None)):
            raise ValueError(f"missing Spot venue broker method: {method}")
    return broker


class SpotVenueSessionV1(JournaledSession):
    """Serialized Spot Testnet session. The host calls it from one thread."""

    target = "binance_spot_testnet"
    mode = VENUE_MODE
    journal = "koval_spot_venue_journal_v1"
    steps = {
        **STEPS,
        "executions": _events,
        "reconciliation": _events,
        "candle": _candle,
        "venue_book": _book,
    }
    del steps["price"]

    def __init__(self, binding, graph, instrument, policy, broker, *, on_record):
        super().__init__(binding, graph, instrument, policy, on_record=on_record)
        self._broker = _admitted(broker, self._state.binding)
        # Whether the exchange is known to have received the last recorded book.
        self._applied = True

    @staticmethod
    def capabilities():
        return ExecutionCapabilities((2,), (*FEATURES, "spot_dca_v1", "spot_grid_v1"))

    @property
    def book(self):
        return SpotVenueBookV1.model_validate(self._state.venue_book or {})

    @exact
    def on_candle(self, candle):
        """Take one closed candle; an exact repetition only settles what is still open."""
        self._usable()
        values = self._next_values(candle)
        self._settle()  # Executions before the close come before its decision.
        if values is not None:
            self._timestamp = int(values[0])
            row = [decimal_text(value) for value in values]
            decision = self._decision(_with_candle(self._state, row))
            facts = {
                "candle": row,
                "graph_state": self._strategy.export_graph_state(),
                "observation": self._observation("closed_bar", decision),
            }
            self._step("candle", facts)
        self._settle()
        if values is not None:
            self._checkpoint_after(live_bar(self._state))

    def poll(self):
        """Read the exchange and do what follows from it."""
        self._usable()
        self._settle()

    def command(self, command):
        self._usable()
        # A mistyped command must not end a session that holds coins.
        advance_spot(self._state, self._observation("command", command))
        self._observe("command", command)
        self._settle()

    def restore_state(self, document, *, journal_suffix=()):
        """Continue from an exported state or a checkpoint record and the records after it.

        It calls nothing at the broker. The last recorded book may not have reached the
        exchange, so the next call applies it again.
        """
        self._adopt(self._restored(document, journal_suffix))
        self._applied = self._state.venue_book is None

    # Settlement -----------------------------------------------------------

    def _settle(self):
        """Read, reconcile and apply until the exchange has nothing new to say."""
        failures = 0
        for _ in range(MAXIMUM_ROUNDS):
            news = self._read()
            if self._must_reconcile() and not self._reconcile():
                return
            changed = self._write()
            failures += (news is None) + (changed is None)
            if failures > 1:
                return
            if not news and changed is False and not self._ended_unseen_orders():
                return

    def _must_reconcile(self):
        return self._state.reconciliation_required or any(
            o.status in TERMINAL and not o.terminal_reconciled for o in self._state.orders.values()
        )

    def _read(self):
        """True for new events, False for none and ``None`` when the result is unknown."""
        try:
            events = [SpotExecutionEventV1.model_validate(e) for e in self._broker.poll()]
        except Exception as exc:
            self._unknown("poll", exc)
            return None
        fresh = self._unread(events)
        if not fresh:
            return False
        return self._accept("executions", {"events": fresh}, "poll") or None

    def _write(self):
        """True after an apply, False when nothing changed and ``None`` when it is unknown."""
        if self._state.reconciliation_required or self._state.quarantine:
            return False
        book = venue_book(self._state).model_dump(mode="json")
        recorded = self._state.venue_book or SpotVenueBookV1().model_dump(mode="json")
        if _content(book) != _content(recorded):
            self._step("venue_book", {"book": book})
            self._applied = False
        if self._applied:
            return False
        try:
            self._broker.apply(self.book)
        except Exception as exc:
            self._unknown("apply", exc)
            return None
        self._applied = True
        return True

    def _reconcile(self, wanted=lambda report: True):
        try:
            report = SpotReconciliationV1.model_validate(self._broker.reconcile())
        except Exception as exc:
            self._unknown("reconcile", exc)
            return False
        if not wanted(report):
            return False
        payload = report.model_dump(mode="json")
        payload["events"] = self._unread(report.events)
        payload["orders"] = {
            key: facts for key, facts in payload["orders"].items() if not self._settled(key, facts)
        }
        return self._accept("reconciliation", payload, "reconcile")

    def _settled(self, key, facts):
        """Closed at the exchange, and closed or already forgotten here."""
        order = self._state.orders.get(key)
        return facts.get("status") in TERMINAL and (order is None or order.terminal_reconciled)

    def _ended_unseen_orders(self):
        """End cancelled orders that never reached the exchange."""
        unseen = {
            key
            for key, o in self._state.orders.items()
            if not o.terminal_reconciled
            and not o.exchange_order_id
            and o.status not in TERMINAL
            and withdrawn(self._state, o)
        }
        absent = {"status": "pending"}
        return bool(unseen) and self._reconcile(
            lambda report: any(
                report.orders.get(key, absent).get("status") == "pending" for key in unseen
            )
        )

    def _unread(self, events):
        """Leave out what the session already accounted, or accounted and forgot."""
        known = {**self._state.events, **self._state.buffered_events}
        return [
            event.model_dump(mode="json")
            for event in events
            if event.source_sequence > self._state.floor.events
            and known.get(event.event_id) != event
        ]

    def _accept(self, kind, payload, operation):
        """Record what the broker reported, or that its report cannot be true."""
        try:
            self.steps[kind](self._state, self._observation(kind, payload))
        except Exception as exc:
            self._unknown(operation, exc)
            return False
        self._observe(kind, payload)
        return True

    def _unknown(self, operation, error):
        if not self._state.reconciliation_required:
            text = f"{type(error).__name__}: {error}"
            self._observe("unknown_outcome", {"operation": operation, "error": text})
