"""A scripted exchange: it fills the orders of a book as the paper model would.

It keeps its own orders and its own cash and base, so its reconciliation report checks
the session's accounting instead of repeating it.
"""

from collections import Counter
from decimal import Decimal
from types import SimpleNamespace

from koval.engine.spot_contract import SpotIdentity
from koval.engine.spot_multi_order import SpotExecutionEventV1, SpotOrderIntentV1
from koval.engine.spot_multi_order.matching import modeled_event
from koval.engine.spot_numbers import exact
from tests.engine.test_spot_multi_contract import api

DONE = {"filled", "canceled", "expired", "rejected"}


class ScriptedVenue:
    target = "binance_spot_testnet"

    def __init__(self, inputs, *, near=None):
        self.binding, _, self.instrument, self.policy = inputs
        self.spot_identity = SpotIdentity(
            self.binding.account_id,
            self.binding.symbol,
            self.binding.base_asset,
            self.binding.quote_asset,
        )
        self.cash, self.base = self.binding.initial_quote_cash, Decimal(0)
        self.rows, self.events, self.books = {}, [], []
        self.read, self.revision, self.bar = 0, 0, 0
        self.near = near  # How many targets rest at the exchange; None means all.
        self.placed = Counter()  # Exchange orders created for each client order ID.
        self.calls, self.faults = Counter(), {}
        self.allowance, self.used = Decimal(0), Decimal(0)

    # Broker port ----------------------------------------------------------

    def apply(self, book):
        late = self._call("apply")
        self.books.append(book)
        self.book = book
        wanted = [i for i in (book.market, *book.buys, *book.targets) if i]
        if book.stop:
            wanted.append(self._stop_intent(book.stop))
        names = {intent.client_order_id for intent in wanted}
        for name, row in self.rows.items():
            if row.status not in DONE and name not in names:
                life = row.intent.expires_after_bars
                ended = life and self.bar + 1 >= row.intent.activation_bar + life
                self.report(name, "expired" if ended else "canceled")
        for intent in wanted:
            row = self.rows.get(intent.client_order_id)
            if row is None:
                self._place(intent)
            elif row.status not in DONE:
                row.intent = intent  # Only the stop changes, in its quantity.
        self._cover(book)
        if late:
            raise ConnectionError("apply: the answer was lost")

    def poll(self):
        self._call("poll")
        fresh = tuple(self.events[self.read :])
        self.read = len(self.events)
        return fresh

    def reconcile(self):
        self._call("reconcile")
        self.revision += 1
        return api().SpotReconciliationV1(
            account_id=self.binding.account_id,
            session_id=self.binding.session_id,
            symbol=self.binding.symbol,
            revision=self.revision,
            complete=True,
            source_sequence=len(self.events),
            quote_cash=self.cash,
            net_base=self.base,
            orders={name: self._facts(row) for name, row in self.rows.items()},
            working_order_ids=tuple(
                name for name, row in self.rows.items() if row.status not in {*DONE, "covered"}
            ),
            events=tuple(self.events[-8:]),
        )

    def reconnect(self, sequence):
        """A new process reads again everything after the session's last event."""
        self.read = sequence

    def _call(self, name):
        self.calls[name] += 1
        fault = self.faults.get(name, {}).get(self.calls[name])
        if fault == "before":
            raise ConnectionError(f"{name}: no connection")
        return fault == "after"

    @staticmethod
    def _facts(row):
        return {
            "generation": row.intent.generation,
            "status": row.status,
            "cumulative_quantity": str(row.filled_quantity),
            "cumulative_quote": str(row.filled_quote),
        }

    # Exchange -------------------------------------------------------------

    def _stop_intent(self, stop):
        return SpotOrderIntentV1(
            account_id=self.binding.account_id,
            session_id=self.binding.session_id,
            symbol=self.binding.symbol,
            intent_id=stop.client_order_id,
            client_order_id=stop.client_order_id,
            cycle_id="any",
            slot_id="stop",
            generation=stop.generation,
            side="sell",
            order_type="market",
            purpose="flatten",
            quantity=stop.quantity,
            activation_bar=0,
        )

    def _place(self, intent):
        self.rows[intent.client_order_id] = SimpleNamespace(
            intent=intent,
            status="new",
            exchange_order_id=None,
            filled_quantity=Decimal(0),
            filled_quote=Decimal(0),
        )
        covered = self.near is not None and intent.purpose in {"target", "grid_sell"}
        if not covered:
            self._rest(intent.client_order_id)

    def _rest(self, name):
        self.placed[name] += 1
        self.rows[name].exchange_order_id = f"x{self.placed[name]}-{name}"
        self.report(name, "accepted")

    def _cover(self, book):
        if self.near is None:
            return
        for index, intent in enumerate(book.targets):
            name = intent.client_order_id
            status = self.rows[name].status
            if status in DONE:
                continue
            if index < self.near and status in {"new", "covered"}:
                self._rest(name)
            elif index >= self.near and status != "covered":
                self.rows[name].exchange_order_id = None
                self.report(name, "covered")

    def report(self, name, status, **delta):
        row = self.rows[name]
        event = SpotExecutionEventV1(
            event_id=f"v{len(self.events) + 1}",
            account_id=self.binding.account_id,
            session_id=self.binding.session_id,
            symbol=self.binding.symbol,
            client_order_id=name,
            exchange_order_id=delta.pop("exchange_order_id", row.exchange_order_id),
            generation=row.intent.generation,
            source_sequence=len(self.events) + 1,
            timestamp_ms=self.bar * 60000,
            side=row.intent.side,
            purpose=row.intent.purpose,
            status=status,
            cumulative_quantity=row.filled_quantity,
            cumulative_quote=row.filled_quote,
            **delta,
        )
        row.status = status
        self.events.append(event)

    @exact
    def fill(self, name, reference, *, at_open=False, part=None, exchange_order_id=None):
        """Execute an order at a reference price with the paper cost model."""
        row = self.rows[name]
        account = SimpleNamespace(
            policy=self.policy,
            instrument=self.instrument,
            binding=self.binding,
            liquidity_allowance=self.allowance if part is None else self.used + Decimal(part),
            liquidity_used=self.used,
            event_sequence=0,
        )
        model = modeled_event(account, row, Decimal(reference), at_open=at_open, timestamp_ms=0)
        if model is None:
            return False
        self.used += model.quantity
        fee = sum(f.quantity for f in model.fees if f.asset == self.binding.quote_asset)
        base_fee = sum(f.quantity for f in model.fees if f.asset == self.binding.base_asset)
        if model.side == "buy":
            self.cash -= model.quote_notional + fee
            self.base += model.quantity - base_fee
        else:
            self.cash += model.quote_notional - fee
            self.base -= model.quantity + base_fee
        assert self.cash >= 0 and self.base >= 0, "the exchange never lends"
        row.filled_quantity, row.filled_quote = model.cumulative_quantity, model.cumulative_quote
        self.report(
            name,
            model.status,
            exchange_order_id=exchange_order_id or row.exchange_order_id,
            trade_id=f"vt{len(self.events) + 1}",
            quantity=model.quantity,
            price=model.price,
            quote_notional=model.quote_notional,
            fees=model.fees,
        )
        return True

    def open_orders(self):
        return [n for n, row in self.rows.items() if row.status not in DONE]

    def _live(self, side):
        return [
            name
            for name, row in self.rows.items()
            if row.status not in {*DONE, "covered"}
            and row.intent.side == side
            and row.intent.slot_id != "stop"
            and row.intent.activation_bar <= self.bar
        ]

    # Market path ----------------------------------------------------------

    @exact
    def trade(self, index, candle, react):
        """Walk one candle as paper does and let the host react to every execution."""
        self.bar, self.react = index, react
        _, opening, high, low, close, volume = map(Decimal, candle)
        self.allowance = volume * self.policy.maximum_volume_participation
        self.used = Decimal(0)
        self._point(opening, True)
        self._leg(opening, low)
        self._leg(low, high)
        self._leg(high, close)

    def _stop(self):
        stop = self.book.stop if self.books else None
        return stop if stop and self.base else None

    def _point(self, reference, at_open=False):
        stop = self._stop()
        if stop and reference <= stop.price:
            self.fill(stop.client_order_id, reference, at_open=at_open)
            self.react()
        for name in self._live("sell"):
            row = self.rows[name]
            limit = row.intent.limit_price
            if row.status in DONE or (reference < limit if limit else not at_open):
                continue
            if self.fill(name, reference, at_open=at_open):
                self.react()
        for name in self._live("buy"):
            row = self.rows[name]
            limit = row.intent.limit_price
            if row.status in DONE or (reference > limit if limit else not at_open):
                continue
            if self.fill(name, reference, at_open=at_open):
                self.react()
            stop = self._stop()
            if stop and reference <= stop.price:
                self._point(reference)
                return

    def _leg(self, start, end):
        cursor, falling = start, end < start
        while cursor != end:
            points = [end]
            for name in self._live("buy" if falling else "sell"):
                limit = self.rows[name].intent.limit_price
                if limit and (end <= limit < cursor if falling else cursor < limit <= end):
                    points.append(limit)
            stop = self._stop()
            if falling and stop and end <= stop.price < cursor:
                points.append(stop.price)
            cursor = max(points) if falling else min(points)
            self._point(cursor)


class Host:
    """Drives one venue session through candles and survives a crash of its process."""

    def __init__(self, inputs, venue=None, *, sink=None):
        self.inputs, self.venue = inputs, venue or ScriptedVenue(inputs)
        self.records, self.sink, self.restarts = [], sink or self.store, 0
        self.session = self.start()

    def store(self, record):
        self.records.append(record)

    def start(self):
        return api().SpotVenueSessionV1(*self.inputs, self.venue, on_record=self.sink)

    def guarded(self, action, *args):
        try:
            getattr(self.session, action)(*args)
        except Crash:
            self.restart()
            getattr(self.session, action)(*args)

    def restart(self):
        self.restarts += 1
        self.session = self.start()
        if self.records:
            self.session.restore_state(self.records[0], journal_suffix=self.records[1:])
        self.venue.reconnect(self.session.state.event_sequence)

    def run(self, candles, start=0):
        for index, candle in enumerate(candles, start):
            self.venue.trade(index, candle, lambda: self.guarded("poll"))
            self.guarded("on_candle", candle)
        return self


class Crash(RuntimeError):
    """The process died at a write."""
