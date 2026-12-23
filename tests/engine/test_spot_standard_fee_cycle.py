"""Real-venue fill shapes: multi-trade orders, base-fee dust and capped sizing."""

from copy import deepcopy
from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal

import numpy as np
import pytest

from koval.engine.broker import BrokerOrderAck, BrokerOrderIntent
from koval.engine.live_engine import LiveEngine, LiveEngineConfig
from koval.engine.live_feed import ReplayFeed, StopSignal
from koval.engine.spot_contract import (
    SPOT_TESTNET,
    SpotFee,
    SpotFill,
    SpotIdentity,
    SpotProtection,
    SpotReconciliation,
)
from tests.engine.test_spot_production import IDENTITY, PRODUCTION
from tests.engine.test_spot_production_controls import Host
from tests.engine.test_spot_testnet import spot_graph

BTC_PILOT = {
    "cash": "10",
    "quantity": "0.00009",
    "price": "100000",
    "stop": "90000",
    "target": "120000",
    "fee_rate": "0.001",
}
NO_FEE = {
    "cash": "1000",
    "quantity": "0.5",
    "price": "100",
    "stop": "90",
    "target": "120",
    "fee_rate": "0",
}


class Venue:
    """Stateful offline venue: market BUY in N trades, OCO on step-rounded inventory."""

    target = PRODUCTION
    exchange = "binance"
    market = "spot"
    spot_identity = IDENTITY
    spot_software_binding = "synthetic-software-sha256"
    spot_claim_generation = "synthetic-claim-1"

    def __init__(self, *, cash, fee_rate, trades=1, step="0.00001", tick="0.01", **_):
        self.cash, self.base = Decimal(cash), Decimal(0)
        self.fee_rate, self.step, self.tick = Decimal(fee_rate), Decimal(step), Decimal(tick)
        self.trades = trades
        self.new, self.history, self.open, self.terminal, self.lists = [], [], [], [], []
        self.protection = None
        self.protection_intent = None
        self.calls = []
        self.context = {}
        self.sequence = 0

    def _rounded(self, quantity):
        return (Decimal(quantity) / self.step).to_integral_value(ROUND_DOWN) * self.step

    def _fill(self, client_id, role, quantity, price, status, fee_asset, fee):
        self.sequence += 1
        fill = SpotFill(
            "session",
            client_id,
            "venue-" + client_id,
            "BTCUSDT",
            "buy" if role == "entry" else "sell",
            status,
            role,
            str(quantity),
            str(price),
            1_700_000_000_000 + self.sequence,
            metadata={"spot_context": self.context},
            event_id=f"trade-{self.sequence}",
            fees=(SpotFee(fee_asset, str(fee)),),
        )
        self.new.append(fill)
        self.history.append(fill)

    def _ack(self, intent, status="accepted"):
        return BrokerOrderAck(
            intent.session_id,
            intent.client_order_id,
            "venue",
            status,
            PRODUCTION,
            metadata={"spot_context": self.context},
        )

    def submit_entry(self, intent):
        self.calls.append("entry")
        quantity, price = self._rounded(intent.quantity), Decimal(intent.price)
        part = quantity / self.trades
        for index in range(self.trades):
            status = "filled" if index == self.trades - 1 else "partial"
            fee = part * self.fee_rate
            self._fill(intent.client_order_id, "entry", part, price, status, "BTC", fee)
            self.cash -= part * price
            self.base += part - fee
        self.terminal.append(intent.client_order_id)
        return self._ack(intent)

    def poll_fills(self, session_id):
        fills, self.new = self.new, []
        return fills

    def cancel_entry(self, symbol, session_id, client_order_id):
        self.calls.append("cancel_entry")

    def place_spot_protection(self, intent):
        self.calls.append("protect")
        quantity = self._rounded(intent.quantity)
        dust = Decimal(intent.quantity) - quantity
        stop = (Decimal(intent.stop_price) / self.tick).to_integral_value(ROUND_CEILING) * self.tick
        target = (Decimal(intent.target_price) / self.tick).to_integral_value(
            ROUND_DOWN
        ) * self.tick
        self.protection = SpotProtection(
            "session",
            "BTCUSDT",
            "list",
            intent.stop_client_order_id,
            intent.target_client_order_id,
            str(quantity),
            str(stop),
            str(target),
            str(dust),
            "quantity_step_remainder" if dust else "",
            str(self.step),
            str(self.tick),
            context=self.context,
        )
        self.protection_intent = intent
        self.open = [intent.stop_client_order_id, intent.target_client_order_id]
        return self.protection

    def _retire_protection(self):
        self.terminal += self.open
        self.lists.append(self.protection_intent.metadata["list_client_order_id"])
        self.open, self.protection = [], None

    def trigger(self, leg, *, trades=1):
        protection = self.protection
        client_id = (
            protection.stop_client_order_id if leg == "stop" else protection.target_client_order_id
        )
        price = Decimal(protection.stop_price if leg == "stop" else protection.target_price)
        part = Decimal(protection.quantity) / trades
        for index in range(trades):
            status = "filled" if index == trades - 1 else "partial"
            fee = part * price * self.fee_rate
            self._fill(client_id, leg, part, price, status, "USDT", fee)
            self.cash += part * price - fee
            self.base -= part
        self._retire_protection()

    def cancel_all(self, symbol, session_id):
        self.calls.append("cancel_all")
        if self.open:
            self._retire_protection()
        return []

    def submit_exit(self, intent):
        self.calls.append("exit")
        quantity = self._rounded(intent.quantity)
        self.terminal.append(intent.client_order_id)
        if not quantity:
            raise RuntimeError("below LOT_SIZE: refused before send")
        price = Decimal("100000")
        fee = quantity * price * self.fee_rate
        self._fill(intent.client_order_id, "flatten", quantity, price, "filled", "USDT", fee)
        self.cash += quantity * price - fee
        self.base -= quantity
        return self._ack(intent, "filled")

    def reconcile_spot(self, session_id, intents):
        self.sequence += 1
        return SpotReconciliation(
            IDENTITY,
            "session",
            f"revision-{self.sequence}",
            str(self.cash),
            str(self.base),
            tuple(self.history),
            tuple(self.open),
            (),
            self.protection,
            True,
            "0",
            self.context,
            tuple(self.terminal),
            tuple(self.lists),
            (),
            str(self.base),
            True,
        )


def session(scenario, *, trades=1, host=None, graph=None, **config):
    venue = Venue(trades=trades, **scenario)
    records, closed, events = [], [], []
    engine = LiveEngine(
        graph or spot_graph(),
        LiveEngineConfig(
            "BTCUSDT",
            "1m",
            float(scenario["cash"]),
            exchange="binance",
            market="spot",
            spot_identity=IDENTITY,
            spot_software_binding=Venue.spot_software_binding,
            spot_claim_generation=Venue.spot_claim_generation,
            **config,
        ),
        broker=venue,
        session_id="session",
        on_record=records.append,
        on_trade=closed.append,
        on_event=events.append,
        spot_host=host,
    )
    venue.context = engine.spot_state["execution"]["context"]
    engine.reconcile_spot()
    return engine, venue, closed, events


def enter(engine, venue, scenario, number=1):
    intent = BrokerOrderIntent(
        "session",
        f"intent-{number}",
        f"entry-{number}",
        "BTCUSDT",
        "buy",
        "market",
        scenario["quantity"],
        PRODUCTION,
        price=scenario["price"],
        stop_price=scenario["stop"],
        target_price=scenario["target"],
        metadata={"spot_context": venue.context},
    )
    engine._spot.submit(intent)
    engine.supervise_spot()


def test_order_filled_across_several_trades_keeps_the_entry_gate_open():
    engine, venue, closed, _ = session(NO_FEE, trades=2)
    enter(engine, venue, NO_FEE)
    account = engine.spot_account
    assert not account["entries_halted"]
    assert account["protection"] is not None
    venue.trigger("target")
    engine.supervise_spot()
    assert engine.spot_account["flat_confirmed"] is True
    assert not engine.spot_account["entries_halted"]
    assert len(closed) == 1
    enter(engine, venue, NO_FEE, number=2)
    assert venue.calls.count("entry") == 2


def test_protective_leg_filled_across_several_trades_keeps_the_entry_gate_open():
    engine, venue, closed, _ = session(NO_FEE)
    enter(engine, venue, NO_FEE)
    venue.trigger("target", trades=2)
    engine.supervise_spot()
    assert engine.spot_account["flat_confirmed"] is True
    assert not engine.spot_account["entries_halted"]
    assert len(closed) == 1


def test_entry_left_partial_by_a_terminal_event_still_latches_the_gate():
    engine, venue, _, _ = session(NO_FEE)
    original = venue.submit_entry

    def partial_then_canceled(intent):
        ack = original(intent)
        last = venue.history[-1]
        partial = replace(last, status="partial", quantity="0.25")
        terminal = replace(
            last, status="canceled", quantity="0", price=None, fees=(), event_id="terminal"
        )
        venue.history[-1:] = venue.new[-1:] = [partial, terminal]
        venue.cash, venue.base = Decimal("975"), Decimal("0.25")
        return ack

    venue.submit_entry = partial_then_canceled
    enter(engine, venue, NO_FEE)
    assert engine.spot_account["entries_halted"] is True
    assert engine.spot_account["base_quantity"] == "0.25"


def test_only_final_trade_marked_filled_in_a_later_batch_stays_conservative():
    engine, venue, _, _ = session(NO_FEE)
    original = venue.submit_entry

    def split_batches(intent):
        ack = original(intent)
        last = venue.history[-1]
        venue.history[-1:] = venue.new[-1:] = [replace(last, status="partial", quantity="0.25")]
        venue.cash, venue.base = Decimal("975"), Decimal("0.25")
        return ack

    venue.submit_entry = split_batches
    enter(engine, venue, NO_FEE)
    assert engine.spot_account["entries_halted"] is True


def test_base_fee_dust_after_oco_exit_closes_the_trade_without_a_dust_order():
    engine, venue, closed, events = session(BTC_PILOT)
    enter(engine, venue, BTC_PILOT)
    assert venue.protection.quantity == "0.00008"
    assert Decimal(venue.protection.dust_quantity) == Decimal("0.00000991")
    venue.calls.clear()
    venue.trigger("target")

    engine.supervise_spot()

    assert venue.calls == []
    account = engine.spot_account
    assert Decimal(account["base_quantity"]) == Decimal("0.00000991")
    assert account["dust_only"] is True
    assert account["flat_confirmed"] is False
    assert account["entries_halted"] is True
    assert account["uncertain"] is False
    assert account["protection"] is None
    (trade,) = closed
    assert trade["flat_confirmed"] is False
    assert trade["reason"] == "target"
    assert Decimal(str(trade["size"])) == Decimal("0.00008")
    # 0.00009 BUY at 100000 with its BTC fee, 0.00008 SELL at 120000 with its USDT fee.
    expected_cash = Decimal("10") - Decimal("9") + Decimal("9.6") * Decimal("0.999")
    assert Decimal(account["quote_cash"]) == expected_cash
    engine.supervise_spot()
    engine.observe_spot()
    assert venue.calls == []
    assert len(closed) == 1
    types = [e["event_type"] for e in events]
    assert types.count("TRADE_OPENED") == 1 and types.count("TRADE_CLOSED") == 1


def test_stopping_with_only_dust_is_not_a_closure_failure():
    engine, venue, closed, _ = session(BTC_PILOT)
    enter(engine, venue, BTC_PILOT)
    venue.trigger("stop")
    engine.supervise_spot()
    venue.calls.clear()

    engine.run(ReplayFeed(np.empty((0, 6))), StopSignal())
    assert engine.close_spot()["dust_only"] is True

    assert venue.calls == []
    assert len(closed) == 1
    assert engine.spot_account["flat_confirmed"] is False


def test_explicit_close_that_rounds_down_to_dust_is_settled_not_an_error():
    engine, venue, closed, _ = session(BTC_PILOT)
    enter(engine, venue, BTC_PILOT)

    account = engine.close_spot()

    assert venue.calls.count("exit") == 1
    assert account["dust_only"] is True
    assert account["flat_confirmed"] is False
    assert Decimal(account["base_quantity"]) == Decimal("0.00000991")
    assert closed[0]["reason"] == "flatten"


def test_sellable_remainder_is_not_treated_as_dust():
    engine, venue, closed, _ = session(BTC_PILOT)
    enter(engine, venue, BTC_PILOT)
    venue.protection = replace(venue.protection, quantity="0.00004")
    venue.trigger("target")
    venue.calls.clear()

    engine.supervise_spot()

    # A remainder of at least one step is sold; only what rounding leaves is dust.
    assert venue.calls == ["cancel_all", "exit"]
    assert closed[0]["reason"] == "flatten"
    assert Decimal(engine.spot_account["base_quantity"]) == Decimal("0.00000991")


@pytest.mark.parametrize("exit_fills", [True, False])
def test_rejected_protection_ack_cannot_classify_ordinary_inventory_as_dust(exit_fills):
    engine, venue, _, _ = session(NO_FEE)
    original = venue.place_spot_protection

    def invalid_ack(intent):
        return replace(original(intent), quantity_step="10")

    venue.place_spot_protection = invalid_ack
    if not exit_fills:

        def uncertain_exit(intent):
            venue.calls.append("exit")
            raise OSError("synthetic exit uncertainty")

        venue.submit_exit = uncertain_exit
    with pytest.raises((RuntimeError, OSError)) as failure:
        enter(engine, venue, NO_FEE)
    assert venue.calls.count("cancel_all") == 1
    assert venue.calls.count("exit") == 1
    assert str(failure.value) == (
        "Spot protection does not cover confirmed net inventory"
        if exit_fills
        else "synthetic exit uncertainty"
    )
    assert engine.spot_account["dust_only"] is False
    # The propagated invalid protection ACK still leaves the original halt and
    # uncertainty latch, even when its containment exit actually filled.
    assert engine.spot_account["flat_confirmed"] is False
    assert bool(Decimal(engine.spot_account["base_quantity"])) is not exit_fills
    state = engine.spot_state
    assert state["execution"]["protection_acks"][-1]["quantity_step"] == "10"
    records = state["archive_segments"][-1]["records"]
    ack = next(r for r in records if r["kind"] == "spot_protection_ack")
    assert ack["payload"] == state["execution"]["protection_acks"][-1]
    recovered, fresh_venue, _, _ = session(NO_FEE, host=Host())
    before = list(fresh_venue.calls)
    recovered.restore_spot(state)
    assert fresh_venue.calls == before
    assert (
        recovered.spot_state["execution"]["protection_acks"]
        == state["execution"]["protection_acks"]
    )
    assert recovered.spot_account["base_quantity"] == engine.spot_account["base_quantity"]
    assert recovered.spot_account["dust_only"] is False
    assert recovered.spot_account["entries_halted"] is True


def test_dust_never_satisfies_closed_flat_and_transfers_to_custody():
    host = Host()
    engine, venue, _, _ = session(BTC_PILOT, host=host)
    enter(engine, venue, BTC_PILOT)
    venue.trigger("target")
    engine.supervise_spot()

    with pytest.raises(RuntimeError, match="closed_flat"):
        engine.finish_spot(disposition="closed_flat", evidence_hash="evidence")
    engine.finish_spot(disposition="custody_transferred", evidence_hash="evidence")

    terminal = engine.spot_state["execution"]["terminal"]
    assert Decimal(terminal["inventory"]) == Decimal("0.00000991")


def test_restored_production_dust_passes_the_restore_gate_with_entries_inhibited():
    host = Host()
    engine, venue, closed, _ = session(BTC_PILOT, host=host)
    enter(engine, venue, BTC_PILOT)
    venue.trigger("target")
    engine.supervise_spot()
    bundle = engine.spot_state

    recovered = LiveEngine(
        spot_graph(),
        LiveEngineConfig(
            "BTCUSDT",
            "1m",
            float(BTC_PILOT["cash"]),
            exchange="binance",
            market="spot",
            spot_identity=IDENTITY,
            spot_software_binding=Venue.spot_software_binding,
            spot_claim_generation=Venue.spot_claim_generation,
        ),
        broker=venue,
        session_id="session",
        on_record=lambda record: None,
        spot_host=host,
    )
    recovered.restore_spot(bundle)
    recovered.reconcile_spot()

    assert recovered.spot_account["dust_only"] is True
    assert recovered.spot_account["entries_halted"] is True
    assert venue.calls.count("exit") == 0


def test_observing_a_protected_position_does_not_disable_later_entries():
    engine, venue, _, _ = session(NO_FEE)
    enter(engine, venue, NO_FEE)

    engine.observe_spot()
    assert engine.spot_account["entries_halted"] is False
    assert engine.spot_account["available_quote_cash"] == "950.0"
    venue.trigger("target")
    engine.supervise_spot()

    assert engine.spot_account["flat_confirmed"] is True
    assert engine.spot_account["entries_halted"] is False


def test_observing_cannot_arm_a_restored_or_halted_engine():
    engine, venue, _, _ = session(NO_FEE)
    enter(engine, venue, NO_FEE)
    engine.halt_spot_entries("operator pause")
    engine.observe_spot()
    venue.trigger("target")
    engine.supervise_spot()
    assert engine.spot_account["entries_halted"] is True


CAPPED_GRAPH = {
    "blocks": [
        {"id": "sig", "type": "signal.ema_cross", "params": {"fast": 2, "slow": 3}},
        {"id": "ent", "type": "entry.long_only", "params": {"entry_type": "market"}},
        {"id": "ex", "type": "exit.fixed_sl_tp", "params": {"sl_pct": 1.0, "risk_reward": 2.0}},
        {"id": "rsk", "type": "risk.pct_risk", "params": {"risk_pct": 5.0}},
    ],
    "connections": [
        {"from": "sig", "to": "ent"},
        {"from": "ent", "to": "ex"},
        {"from": "ex", "to": "rsk"},
    ],
}


def crossing_bars():
    start = 1_700_000_040_000
    closes = [100, 99, 98, 97, 96, 95, 96, 97.13, 98.37, 99.91, 101.3]
    return np.array(
        [[start + i * 60_000, c, c * 1.001, c * 0.999, c, 10] for i, c in enumerate(closes)],
        dtype=float,
    )


def test_unaffordable_signal_is_refused_before_send_as_in_paper(monkeypatch):
    from koval.engine import spot_execution

    engine, venue, _, events = session({**NO_FEE, "cash": "1000"}, graph=CAPPED_GRAPH)
    # Deterministic stand-in for the capped-size float rounding this guards.
    monkeypatch.setattr(spot_execution.SpotExecution, "affordable", lambda self, intent: False)

    engine.run(ReplayFeed(crossing_bars()), StopSignal())

    assert "entry" not in venue.calls
    rejected = [e for e in events if e["event_type"] == "ORDER_REJECTED"]
    assert rejected and rejected[0]["payload"]["reason"] == "insufficient_margin"
    assert engine.spot_account["uncertain"] is False
    assert engine.spot_account["entries_halted"] is False


def test_spot_signal_and_order_are_visible_on_the_event_stream():
    uncapped = deepcopy(CAPPED_GRAPH)
    uncapped["blocks"][3]["params"]["risk_pct"] = 0.5
    engine, venue, _, events = session({**NO_FEE, "cash": "1000"}, graph=uncapped)
    engine.run(ReplayFeed(crossing_bars()), StopSignal())
    types = [e["event_type"] for e in events]
    assert "entry" in venue.calls
    assert types.index("SIGNAL_DETECTED") < types.index("ORDER_PLACED")
    signal = next(e for e in events if e["event_type"] == "SIGNAL_DETECTED")
    assert signal["payload"]["why_entry"]


class VenueOnTestnet(Venue):
    target = SPOT_TESTNET
    spot_identity = SpotIdentity("account", "BTCUSDT", "BTC", "USDT")

    def _retire_protection(self):
        self.terminal += self.open
        self.open, self.protection = [], None

    def _ack(self, intent, status="accepted"):
        return replace(super()._ack(intent, status), target=SPOT_TESTNET, metadata={})

    def reconcile_spot(self, session_id, intents):
        report = super().reconcile_spot(session_id, intents)
        return replace(report, identity=self.spot_identity)


def test_testnet_shares_dust_and_multi_trade_handling():
    venue = VenueOnTestnet(trades=2, **BTC_PILOT)
    closed = []
    engine = LiveEngine(
        spot_graph(),
        LiveEngineConfig("BTCUSDT", "1m", 10.0, exchange="binance", market="spot"),
        broker=venue,
        session_id="session",
        on_record=lambda record: None,
        on_trade=closed.append,
    )
    engine.reconcile_spot()
    engine._spot.submit(
        BrokerOrderIntent(
            "session",
            "intent",
            "entry",
            "BTCUSDT",
            "buy",
            "market",
            BTC_PILOT["quantity"],
            SPOT_TESTNET,
            price=BTC_PILOT["price"],
            stop_price=BTC_PILOT["stop"],
            target_price=BTC_PILOT["target"],
        )
    )
    engine.watch_orders()
    venue.calls.clear()
    venue.trigger("target")

    engine.watch_orders()

    assert venue.calls == []
    assert engine.spot_account["dust_only"] is True
    assert closed[0]["flat_confirmed"] is False
