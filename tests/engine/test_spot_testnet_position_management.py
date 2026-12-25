"""Trailing stop, disabled take profit and Close Position on an injected Spot Testnet broker.

The venue is scripted: it fills the BUY at its decision price and protection at the
candle that trades through it. These tests prove the engine's orders, not a venue.
"""

import json
from copy import deepcopy
from dataclasses import asdict, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext

import pytest

from koval.engine.broker import BrokerOrderIntent, ProtectiveOrderIntent
from koval.engine.live_engine import LiveEngine
from koval.engine.live_feed import StopSignal
from koval.engine.run_identity import content_sha256
from koval.engine.spot_contract import SpotFill, SpotProtection, validate_spot_selection
from tests.engine.spot_fixtures import ScriptedSpotBroker, ack, execution, report
from tests.engine.test_paper_numeric_values import HOUR, START, WARMUP, block, candles, config
from tests.engine.test_paper_position_exit import ZIGZAG, managed_graph, series
from tests.engine.test_spot_testnet_signals import (
    CASH,
    DeclaredProduction,
    SessionBroker,
    intents,
    session,
)

REASONS = {"sl": "stop", "tp": "target", "signal": "signal"}
COMBINATIONS = {
    "trailing_with_target": {"trail_pct": 3.0, "reward": 6.6},
    "trailing": {"trail_pct": 3.0},
    "exit_with_target": {"leave": "ema", "reward": 6.6},
    "exit": {"leave": "ema"},
    "exit_and_trailing_with_target": {"leave": "ema", "trail_pct": 5.0, "reward": 6.6},
    "exit_and_trailing": {"leave": "ema", "trail_pct": 5.0},
}


class Venue(SessionBroker):
    """One account that keeps its orders between engines, as an exchange does."""

    def __init__(self, tick="0.01"):
        super().__init__()
        self.tick = Decimal(tick)
        self.cash, self.base = Decimal(CASH), Decimal(0)
        self.working = None
        self.now, self.price = 0, "0"
        self.sequence, self.executions = 0, []
        self.on_replace = self.on_cancel = None

    def _fill(self, role, client_id, quantity, price):
        self.sequence += 1
        with localcontext() as context:
            context.prec = 256
            value = quantity * Decimal(price)
            self.cash += value if role != "entry" else -value
            self.base += quantity if role == "entry" else -quantity
        fill = execution(f"e{self.sequence}", str(quantity), "filled", role, client_id, str(price))
        self.executions.append(replace(fill, timestamp_ms=self.now))
        if role in {"stop", "target"}:
            self.working = None

    def trade(self, row):
        """The market during one candle, before the engine sees it closed."""
        self.now, opened, high, low, close = int(row[0]) + HOUR - 1, *map(float, row[1:5])
        self.price = str(close)
        if self.working is None:
            return
        if low <= float(self.working.stop_price):
            self.execute("stop", min(opened, float(self.working.stop_price)))
        elif self.working.target_price and high >= float(self.working.target_price):
            self.execute("target", max(opened, float(self.working.target_price)))

    def execute(self, role, price=None):
        working = self.working
        price = getattr(working, f"{role}_price") if price is None else price
        self._fill(role, getattr(working, f"{role}_client_order_id"), self.base, str(price))

    def poll_fills(self, session_id):
        self.calls.append(("poll", session_id))
        return list(self.executions)

    def reconcile_spot(self, session_id, sent):
        self.calls.append(("reconcile",))
        orders = ()
        if self.working is not None:
            orders = (self.working.stop_client_order_id, self.working.target_client_order_id)
        return report(
            str(self.cash),
            str(self.base),
            fills=self.executions,
            protected=self.working,
            orders=tuple(order for order in orders if order is not None),
        )

    def submit_entry(self, intent):
        self.calls.append(("entry", intent))
        self._fill("entry", intent.client_order_id, Decimal(intent.quantity), intent.price)
        return ack(intent)

    def accepted(self, intent):
        def rounded(price, mode):
            steps = (Decimal(price) / self.tick).to_integral_value(mode)
            return str(steps * self.tick)

        single = intent.target_price is None
        return SpotProtection(
            intent.session_id,
            intent.symbol,
            None if single else f"list-{intent.stop_client_order_id}",
            intent.stop_client_order_id,
            intent.target_client_order_id,
            intent.quantity,
            rounded(intent.stop_price, ROUND_CEILING),
            None if single else rounded(intent.target_price, ROUND_FLOOR),
            price_tick=str(self.tick),
        )

    def place_spot_protection(self, intent):
        self.calls.append(("protect", intent))
        self.working = self.accepted(intent)
        return self.working

    def replace_spot_protection(self, intent, previous):
        self.calls.append(("replace", intent, previous))
        if self.on_replace is not None:
            return self.on_replace(intent, previous)
        assert previous == self.working
        self.working = self.accepted(intent)
        return self.working

    def cancel_all(self, symbol, session_id):
        self.calls.append(("cancel_all",))
        if self.on_cancel is not None:
            self.on_cancel()
        self.working = None
        return []

    def submit_exit(self, intent):
        self.calls.append(("exit", intent))
        assert self.working is None, "a sale needs the inventory that protection holds"
        self._fill("flatten", intent.client_order_id, Decimal(intent.quantity), self.price)
        return ack(intent, status="filled")

    def recover(self, state):
        """What a host owes before a resume: send what was recorded but never arrived."""
        execution = state["execution"]
        filled = {fill.client_order_id for fill in self.executions}
        sales = [i for i in execution["intents"] if i["role"] == "flatten"]
        if sales and sales[-1]["client_order_id"] not in filled and self.base:
            self.submit_exit(BrokerOrderIntent(**sales[-1]))
        first = [i for i in execution["protection_intents"] if not i["metadata"]]
        if first and first[-1]["entry_client_order_id"] in filled and self.base:
            known = [call[1].stop_client_order_id for call in self.sent("protect")]
            if first[-1]["stop_client_order_id"] not in known:
                self.place_spot_protection(ProtectiveOrderIntent(**first[-1]))

    def sent(self, name):
        return [call for call in self.calls if call[0] == name]


def start(graph, venue=None, **overrides):
    venue = venue or Venue()
    engine, records, _ = session(graph, venue, **overrides)
    engine.reconcile_spot()
    return engine, venue, records


def step(engine, venue, row):
    venue.trade(row)
    engine._process_bar(row)


def play(engine, venue, rows):
    for row in rows:
        step(engine, venue, row)


def until(engine, venue, rows, condition):
    """Play candles until the condition holds; return the ones that are left."""
    for index, row in enumerate(rows):
        step(engine, venue, row)
        if condition():
            return rows[index + 1 :]
    raise AssertionError("the expected state was never reached")


def held(graph, venue=None, *, moves=0, **overrides):
    """An engine that holds a protected position whose stop has moved `moves` times."""
    engine, venue, records = start(graph, venue, **overrides)
    rest = until(
        engine,
        venue,
        candles()[WARMUP:],
        lambda: venue.working is not None and len(venue.sent("replace")) >= moves,
    )
    return engine, venue, records, rest


def payloads(records, kind):
    return [r["payload"] for r in records if r["kind"] == kind]


def paper(graph, rows=None):
    """Trades, order intents and the stop after every candle of the paper session."""
    trades, records, stops = [], [], []

    def status(value):
        position = value["open_position"]
        stops.append(None if position is None else position["current_stop"])

    engine = LiveEngine(
        graph,
        config(end_of_data_policy="mark_at_last_close"),
        on_trade=trades.append,
        on_record=records.append,
        on_status=status,
    )
    for row in candles()[WARMUP:] if rows is None else rows:
        engine._process_bar(row)
    return trades, [i for i in intents(records) if i["role"] == "entry"], stops


def rounded_moves(stops, first, tick):
    """What a venue with this tick must be sent: every step above the working stop."""
    tick, moves, working = Decimal(tick), [], None
    for stop in stops:
        if stop is None:
            working = None
            continue
        if working is None:
            opened = Decimal(first[len([m for m in moves if m is None])])
            working = (opened / tick).to_integral_value(ROUND_CEILING) * tick
            moves.append(None)
        price = (Decimal(str(stop)) / tick).to_integral_value(ROUND_CEILING) * tick
        if price > working:
            working = price
            moves.append(price)
    return [m for m in moves if m is not None]


def test_testnet_moves_the_stop_like_paper():
    graph = managed_graph(trail_pct=3.0)
    _, entries, stops = paper(graph)
    engine, venue, records = start(graph)
    play(engine, venue, candles()[WARMUP:])
    accepted = [Decimal(p["stop_price"]) for p in payloads(records, "spot_protection_ack")]
    moved = [Decimal(call[1].stop_price) for call in venue.sent("replace")]
    assert moved == rounded_moves(stops, [e["stop_price"] for e in entries], "0.01")
    assert len(moved) > 10
    for _, intent, previous in venue.sent("replace"):
        assert Decimal(intent.stop_price) > Decimal(previous.stop_price)
        assert intent.metadata == {"replaces": previous.stop_client_order_id}
    assert sorted(accepted) == sorted(
        moved + [Decimal(venue.accepted(c[1]).stop_price) for c in venue.sent("protect")]
    )
    assert [t["reason"] for t in payloads(records, "trade")] == ["stop"] * 3
    assert engine.spot_account["entries_halted"] is False


def test_the_account_shows_the_moved_stop():
    engine, venue, records, _ = held(managed_graph(trail_pct=3.0), moves=2)
    position = payloads(records, "account_snapshot")[-1]["open_position"]
    assert position["current_stop"] == float(venue.working.stop_price)


def test_a_stop_that_was_not_placed_is_tried_again_on_the_next_candle():
    engine, venue, records, rest = held(managed_graph(trail_pct=3.0))
    venue.on_replace = lambda intent, previous: None
    # The first falling close: the strategy's stop stays, and the venue's is still below it.
    falling = next(i for i in range(1, len(rest)) if rest[i][4] < rest[i - 1][4])
    play(engine, venue, rest[:falling])
    refused = venue.sent("replace")
    venue.on_replace = None
    step(engine, venue, rest[falling])
    assert len(venue.sent("replace")) == len(refused) + 1
    assert venue.working.stop_price == venue.accepted(refused[-1][1]).stop_price


def test_an_unchanged_stop_sends_nothing():
    graph = managed_graph(trail_pct=3.0)
    _, entries, stops = paper(graph)
    engine, venue, records = start(graph, Venue(tick="1"))
    play(engine, venue, candles()[WARMUP:])
    moved = [Decimal(call[1].stop_price) for call in venue.sent("replace")]
    assert moved == rounded_moves(stops, [e["stop_price"] for e in entries], "1")
    assert len(moved) < len(rounded_moves(stops, [e["stop_price"] for e in entries], "0.01"))
    recorded = [i for i in payloads(records, "spot_protection_intent") if i["metadata"]]
    assert len(recorded) == len(moved)


def test_every_replacement_is_recorded_before_the_call():
    graph = managed_graph(trail_pct=3.0)
    engine, venue, records, rest = held(graph)

    def recorded(intent, previous):
        assert records[-1]["kind"] == "spot_protection_intent"
        assert records[-1]["payload"] == asdict(intent)
        assert intent.metadata["replaces"] == previous.stop_client_order_id
        venue.working = venue.accepted(intent)
        return venue.working

    venue.on_replace = recorded
    rest = until(engine, venue, rest, lambda: venue.sent("replace"))
    count = len(venue.sent("replace"))

    write = engine._journal.sink

    def full(record):
        if record["kind"] == "spot_protection_intent":
            raise OSError("storage is full")
        write(record)

    engine._journal.sink = full
    with pytest.raises(OSError, match="storage is full"):
        play(engine, venue, rest)
    assert len(venue.sent("replace")) == count
    assert not venue.sent("exit") and not venue.sent("cancel_all")


def test_a_stop_executed_during_replacement_is_not_sold_twice():
    engine, venue, records, rest = held(managed_graph(trail_pct=3.0))
    venue.on_replace = lambda intent, previous: venue.execute("stop")
    until(engine, venue, rest, lambda: venue.sent("replace"))
    assert [t["reason"] for t in payloads(records, "trade")] == ["stop"]
    assert not venue.sent("exit") and not venue.sent("cancel_all")
    account = engine.spot_account
    assert account["flat_confirmed"] is True and account["entries_halted"] is False
    assert payloads(records, "spot_protection_ack")[-1]["stop_price"] == "96.04"


def test_nothing_placed_keeps_the_previous_protection_until_the_host_closes():
    engine, venue, records, rest = held(managed_graph(trail_pct=3.0, reward=6.6))
    before = engine.spot_account["protection"]
    venue.on_replace = lambda intent, previous: None
    until(engine, venue, rest, lambda: venue.sent("replace"))
    assert engine.spot_account["protection"] == before
    assert engine.spot_account["uncertain"] is False
    assert not venue.sent("exit")
    engine.supervise_spot()
    assert engine.spot_account["protection"] == before
    engine.close_spot()
    assert len(venue.sent("exit")) == len(venue.sent("cancel_all")) == 1
    assert [t["reason"] for t in payloads(records, "trade")] == ["flatten"]


def test_a_previous_protection_that_is_gone_without_an_execution_is_closed_once():
    engine, venue, records, rest = held(managed_graph(trail_pct=3.0))

    def lost(intent, previous):
        venue.working = None

    venue.on_replace = lost
    until(engine, venue, rest, lambda: venue.sent("replace"))
    assert len(venue.sent("exit")) == 1
    assert engine.spot_account["flat_confirmed"] is True


def raising(venue, intent):
    raise ConnectionError("no reply")


@pytest.mark.parametrize(
    "answer",
    [
        raising,
        lambda venue, intent: replace(venue.accepted(intent), stop_price="1.00"),
        lambda venue, intent: replace(venue.accepted(intent), stop_client_order_id="other"),
        lambda venue, intent: replace(venue.accepted(intent), order_list_id="list"),
        lambda venue, intent: replace(venue.accepted(intent), target_price="150.00"),
        lambda venue, intent: replace(venue.accepted(intent), quantity="1"),
        lambda venue, intent: "accepted",
    ],
    ids=["error", "lower_stop", "other_order", "a_list", "a_target", "less", "no_contract"],
)
def test_a_refused_replacement_sells_at_market(answer):
    engine, venue, records, rest = held(managed_graph(trail_pct=3.0))
    venue.on_replace = lambda intent, previous: answer(venue, intent)
    until(engine, venue, rest, lambda: venue.sent("replace"))
    assert len(venue.sent("cancel_all")) == len(venue.sent("exit")) == 1
    assert [t["reason"] for t in payloads(records, "trade")] == ["protection_replace_failed"]
    assert payloads(records, "spot_cancel_all")[0]["reason"] == "protection_replace_failed"
    assert [i["type"] for i in payloads(records, "incident")] == ["protection_replace_failed"]
    account = engine.spot_account
    assert account["flat_confirmed"] is True and account["entries_halted"] is True


def test_a_position_without_target_has_one_stop_order():
    engine, venue, records, _ = held(managed_graph(leave="ema"))
    (sent,) = venue.sent("protect")
    assert sent[1].target_price is None and sent[1].target_client_order_id is None
    held_by = engine.spot_account["protection"]
    assert held_by["stop_price"] == "96.04"
    state = engine.spot_state["execution"]
    for value in (held_by, *payloads(records, "spot_protection_ack")):
        assert value["order_list_id"] is None
        assert value["target_client_order_id"] is value["target_price"] is None
    for value in (
        *intents(records),
        *state["intents"],
        *state["protection_intents"],
        *payloads(records, "spot_protection_intent"),
    ):
        assert value["target_price"] is None
    placed = next(e for e in payloads(records, "event") if e["event_type"] == "SIGNAL_DETECTED")
    assert placed["payload"]["take_profit"] is None
    assert "'None'" not in repr(records)


def test_a_signal_exit_sells_once():
    rows = series(ZIGZAG)[WARMUP:]
    engine, venue, records = start(managed_graph(leave="ema", sl_pct=5.0))
    seen = []

    def cancel():
        seen.append(records[-2]["kind"])
        assert records[-1]["kind"] == "spot_cancel_all"

    venue.on_cancel = cancel
    rest = until(engine, venue, rows, lambda: venue.sent("exit"))
    assert seen == ["position_exit_intent"]
    names = [call[0] for call in venue.calls if call[0] in {"cancel_all", "exit"}]
    assert names == ["cancel_all", "exit"]
    (accepted,) = payloads(records, "position_exit_intent")
    decision = [r for r in records if r["kind"] == "decision"][-1]
    assert accepted == {
        "intent_id": "position-exit-1",
        "decision_id": decision["record_id"],
        "position_id": 1,
        "status": "accepted",
    }
    assert payloads(records, "position_exit_result") == [
        {"intent_id": "position-exit-1", "completion_reason": "signal"}
    ]
    assert [t["reason"] for t in payloads(records, "trade")] == ["signal"]
    sale = payloads(records, "fill")[-1]
    assert (sale["role"], sale["metadata"]["kind"]) == ("flatten", "signal")

    # The candle of the exit decides no entry; a later one can.
    decided = {r["decision_id"] for r in payloads(records, "decision_result")}
    assert decision["record_id"] not in decided
    account = engine.spot_account
    assert account["flat_confirmed"] is True and account["entries_halted"] is False
    assert engine.spot_state["execution"]["close_attempted"] is False
    venue.on_cancel = None
    play(engine, venue, rest)
    assert len(venue.sent("entry")) == len(venue.sent("exit")) == 3


@pytest.mark.parametrize(("role", "completion"), [("stop", "stop_loss"), ("target", "take_profit")])
def test_protection_beats_a_signal_exit(role, completion):
    engine, venue, records, rest = held(managed_graph(leave="ema", reward=6.6))
    venue.on_cancel = lambda: venue.execute(role)
    until(engine, venue, rest, lambda: venue.sent("cancel_all"))
    assert not venue.sent("exit")
    assert [t["reason"] for t in payloads(records, "trade")] == [role]
    assert payloads(records, "position_exit_result") == [
        {"intent_id": "position-exit-1", "completion_reason": completion}
    ]
    assert engine.spot_account["entries_halted"] is False


def test_an_unconfirmed_signal_exit_is_finished_by_supervision():
    engine, venue, records, rest = held(managed_graph(leave="ema"))

    def unreachable():
        raise ConnectionError("no reply")

    venue.on_cancel = unreachable
    with pytest.raises(ConnectionError):
        play(engine, venue, rest)
    assert not venue.sent("exit")
    venue.on_cancel, venue.working = None, None
    engine.supervise_spot()
    assert len(venue.sent("exit")) == 1
    assert [t["reason"] for t in payloads(records, "trade")] == ["signal"]
    assert payloads(records, "position_exit_result")[0]["completion_reason"] == "signal"


@pytest.mark.parametrize("name", COMBINATIONS)
def test_all_combinations_run(name):
    graph = managed_graph(**COMBINATIONS[name])
    trades, entries, _ = paper(graph)
    engine, venue, records = start(graph)
    play(engine, venue, candles()[WARMUP:])
    sent = [i for i in intents(records) if i["role"] == "entry"]

    def decision(intent):
        fields = ("side", "order_type", "price", "stop_price", "target_price")
        return intent["metadata"]["decision_timestamp_ms"], *(intent[f] for f in fields)

    assert [decision(i) for i in sent] == [decision(i) for i in entries]
    assert len(trades) == 3
    assert [t["reason"] for t in payloads(records, "trade")] == [
        REASONS[t["reason"]] for t in trades
    ]


def test_a_broker_without_replacement_is_refused_only_for_a_trailing_stop():
    broker = SessionBroker()
    with pytest.raises(ValueError, match="missing Spot broker method: replace_spot_protection"):
        session(managed_graph(trail_pct=3.0), broker)
    assert broker.calls == []
    session(managed_graph(leave="ema"), broker)


@pytest.mark.parametrize(
    "change",
    [
        lambda order, blocks: order.update(entry_type="limit"),
        lambda order, blocks: order.update(leverage=2),
        lambda order, blocks: blocks.append(block("trail", "dynamic_exit.trailing_stop")),
        lambda order, blocks: blocks.append(block("second", "exec.position_exit")),
        lambda order, blocks: blocks.append(block("grid", "exec.spot_grid")),
        lambda order, blocks: blocks.append(block("dca", "exec.spot_dca")),
    ],
    ids=["limit", "leverage", "dynamic_exit", "two_exits", "grid", "dca"],
)
def test_testnet_still_refuses_everything_else(change):
    graph = managed_graph(leave="ema", trail_pct=3.0)
    order = next(b for b in graph["blocks"] if b["type"] == "exec.order_constructor")
    change(order["params"], graph["blocks"])
    with pytest.raises(ValueError, match="Spot Testnet supports only long-only"):
        validate_spot_selection(Venue(), config(execution=None), graph, archive_enabled=True)


# -- restart ---------------------------------------------------------------------------------
SEGMENT_KINDS = {"spot_restore", "spot_reconciliation", "spot_state", "bar_processed"}
IDENTITIES = {"decision_id", "fill_id", "cashflow_id"}


def facts(records):
    """What a session decided and did, without the identities of its archive segment."""
    values = []
    for record in records:
        payload = record["payload"]
        if record["kind"] in SEGMENT_KINDS or payload.get("phase") == "warmup":
            continue
        payload = {k: v for k, v in payload.items() if k not in IDENTITIES}
        values.append((record["kind"], record["event_timestamp_ms"], payload))
    return values


def folded(records):
    """The state a host saves: the last snapshot and every engine record after it."""
    last = max(i for i, r in enumerate(records) if r["kind"] == "spot_state")
    state = deepcopy(records[last]["payload"])

    def only(kind, payload):
        return {k: deepcopy(v) for k, v in payload.items() if k in kind.__dataclass_fields__}

    for record in records[last + 1 :]:
        kind, payload = record["kind"], record["payload"]
        if kind == "order_intent":
            state["intents"].append(only(BrokerOrderIntent, payload))
            name = "entry_id" if payload["role"] == "entry" else "close_id"
            state[name] = payload["client_order_id"]
        elif kind == "fill":
            state["events"].append(only(SpotFill, payload))
        elif kind == "spot_protection_intent":
            state["protection_intents"].append(only(ProtectiveOrderIntent, payload))
        elif kind == "spot_cancel_all":
            state["close_attempted"] = True
        elif kind == "trade":
            state["closed_entries"].append(payload["entry_client_order_id"])
    return {"execution": state, "archive_checkpoint": checkpoint(records[last])}


def checkpoint(record):
    return {
        "session_id": record["session_id"],
        "sequence": record["sequence"],
        "record_sha256": record["sha256"],
    }


def resumed(graph, venue, state, history):
    # A host reads both back from its own storage.
    state, history = json.loads(json.dumps([state, history]))
    engine, records, _ = session(graph, venue)
    engine.resume_spot(state, history)
    return engine, records


def test_resume_continues_the_strategy():
    graph, rows = managed_graph(leave="ema", trail_pct=5.0), candles()[WARMUP:]
    engine, venue, records = start(graph)
    cuts = [deepcopy((venue, engine.spot_state, len(records)))]
    for row in rows:
        step(engine, venue, row)
        cuts.append(deepcopy((venue, engine.spot_state, len(records))))
    want = facts(records)
    assert len(venue.sent("entry")) == 3

    for cut, (venue, state, count) in enumerate(cuts):
        calls = len(venue.calls)
        engine, after = resumed(graph, venue, state, records[:count])
        assert not [c for c in venue.calls[calls:] if c[0] not in {"poll", "reconcile"}]
        assert engine.spot_account["entries_halted"] is (venue.working is not None)
        # Every tenth cut plays to the end; the others far enough to pass the next actions.
        play(engine, venue, rows[cut:] if cut % 10 == 0 else rows[cut : cut + 12])
        got = facts(records[:count]) + facts(after)
        assert got == (want if cut % 10 == 0 else want[: len(got)]), cut


def test_a_supervised_session_can_be_resumed_again_and_again():
    graph, rows = managed_graph(leave="ema", trail_pct=5.0), candles()[WARMUP:]

    def supervised(engine, venue, row):
        # A host also polls between candles, so protection may execute there.
        venue.trade(row)
        engine.supervise_spot()
        engine._process_bar(row)
        engine.watch_orders()

    engine, venue, whole = start(graph)
    for row in rows:
        supervised(engine, venue, row)

    engine, venue, records = start(graph)
    for index, row in enumerate(rows):
        supervised(engine, venue, row)
        if index % 7 == 3:
            state = folded(records)
            engine, more = resumed(graph, venue, state, records)
            records = _linked(engine, records, more)
    assert facts(records) == facts(whole)


def _linked(engine, before, after):
    """One growing list of all engine records, as a host keeps them."""
    records = before + after
    write = engine._journal.sink

    def both(record):
        write(record)
        records.append(record)

    engine._journal.sink = both
    return records


@pytest.mark.parametrize("name", ["exit_and_trailing", "trailing_with_target"])
def test_a_crash_after_any_record_repeats_no_order(name):
    graph, rows = managed_graph(**COMBINATIONS[name]), candles()[WARMUP:]
    engine, venue, records = start(graph)
    write, crashes, done = engine._journal.sink, [], 0

    def sink(record):
        write(record)
        # What a host finds when the process dies right after this record is stored.
        crashes.append((len(records), done, deepcopy(venue)))

    engine._journal.sink = sink
    for row in rows:
        venue.trade(row)
        done += 1
        engine._process_bar(row)
    want = payloads(records, "trade")

    # Candles that write the same kinds of records differ only in numbers: take one of each.
    shapes = {}
    for crash in crashes:
        shapes.setdefault(crash[1], []).append(crash)
    candle_kinds = {
        tuple(records[cut - 1]["kind"] for cut, _, _ in group): group
        for group in reversed(shapes.values())
    }
    assert len(candle_kinds) >= 5

    for cut, done, venue in [crash for group in candle_kinds.values() for crash in group]:
        before = records[:cut]
        state = folded(before)
        venue.recover(state)
        engine, after = resumed(graph, venue, state, before)
        played = rows[: done + 15]
        play(engine, venue, played[done:])
        everything = before + after
        trades = [(t["reason"], t["entry_client_order_id"]) for t in payloads(everything, "trade")]
        end = played[-1][0] + HOUR
        due = [t for t in want if t["exit_timestamp_ms"] < end]
        if before[-1]["kind"] == "order_intent" and before[-1]["payload"]["role"] == "entry":
            # Recorded but never sent: it is not bought later, and the session trades on.
            unsent = before[-1]["payload"]["client_order_id"]
            assert unsent not in [t[1] for t in trades], cut
            assert unsent not in [c[1].client_order_id for c in venue.sent("entry")], cut
            assert engine.spot_account["uncertain"] is False
        else:
            expected = [(t["reason"], t["entry_client_order_id"]) for t in due]
            assert trades == expected, (cut, before[-1]["kind"])
        for sent in ("entry", "exit"):
            ids = [call[1].client_order_id for call in venue.sent(sent)]
            assert len(ids) == len(set(ids)), cut
        evaluated = [r["bar_timestamp_ms"] for r in payloads(everything, "decision")]
        assert evaluated == [int(row[0]) for row in played], cut


def test_resume_before_the_entry_still_buys():
    graph, rows = managed_graph(leave="ema"), candles()[WARMUP:]
    engine, venue, records = start(graph)
    play(engine, venue, rows)
    want = intents(records)[0]["metadata"]["decision_timestamp_ms"]
    waited = [int(row[0]) + HOUR for row in rows].index(want)
    assert waited > 5

    for cut in (0, 1, waited - 1, waited):
        engine, venue, before = start(graph)
        play(engine, venue, rows[:cut])
        engine, after = resumed(graph, venue, engine.spot_state, before)
        assert engine.spot_account["entries_halted"] is False
        play(engine, venue, rows[cut : waited + 1])
        assert [i["metadata"]["decision_timestamp_ms"] for i in intents(after)] == [want]


def test_a_failed_replacement_stays_halted_after_a_resume():
    graph = managed_graph(trail_pct=3.0)
    engine, venue, records, rest = held(graph)
    venue.on_replace = lambda intent, previous: raising(venue, intent)
    rest = until(engine, venue, rest, lambda: venue.sent("replace"))
    engine, _ = resumed(graph, venue, engine.spot_state, records)
    play(engine, venue, rest)
    assert engine.spot_account["entries_halted"] is True
    assert len(venue.sent("entry")) == 1


def test_a_rejected_entry_stays_halted_after_a_resume():
    graph, rows = managed_graph(leave="ema"), candles()[WARMUP:]
    engine, venue, records = start(graph)
    buy = venue.submit_entry
    venue.submit_entry = lambda intent: ack(intent, status="rejected")
    rest = until(engine, venue, rows, lambda: intents(records))
    assert engine.spot_account["entries_halted"] is True
    venue.submit_entry = buy
    engine, _ = resumed(graph, venue, engine.spot_state, records)
    play(engine, venue, rest)
    assert not venue.sent("entry")


class Killed(BaseException):
    pass


@pytest.mark.parametrize("closed_by_host", [False, True])
def test_a_resumed_engine_runs_its_feed(closed_by_host):
    graph, rows = managed_graph(leave="ema", trail_pct=5.0), candles()[WARMUP:]

    class Feed:
        def __init__(self, venue, rows, killed=False):
            self.venue, self.rows, self.killed = venue, rows, killed

        def bars(self, stop):
            for row in self.rows:
                self.venue.trade(row)
                yield row
            if self.killed:
                raise Killed

    engine, venue, whole = start(graph)
    engine.run(Feed(venue, rows), StopSignal())

    cut = 16
    engine, venue, records = start(graph)
    with pytest.raises(Killed):
        engine.run(Feed(venue, rows[:cut], killed=True), StopSignal())
    assert venue.working is not None
    if closed_by_host:
        engine.close_spot()
    engine, after = resumed(graph, venue, engine.spot_state, records)
    engine.run(Feed(venue, rows[cut:]), StopSignal())
    trades = payloads(records + after, "trade")
    if closed_by_host:
        assert [t["reason"] for t in trades] == ["flatten"]
    else:
        assert trades == payloads(whole, "trade")


def test_a_connection_error_ends_with_the_resume():
    graph = managed_graph(leave="ema")
    engine, venue, records, rest = held(graph)
    working, poll = venue.working, venue.poll_fills

    def unreachable(session_id):
        raise ConnectionError("no reply")

    venue.poll_fills = unreachable
    with pytest.raises(ConnectionError):
        step(engine, venue, rest[0])
    assert engine.spot_account["entries_halted"] is True
    venue.poll_fills = poll
    engine, after = resumed(graph, venue, engine.spot_state, records)
    assert [d["bar_timestamp_ms"] for d in payloads(after, "decision")] == [int(rest[0][0])]
    assert venue.working == working
    assert engine.spot_account["entries_halted"] is True
    play(engine, venue, rest[1:])
    assert len(venue.sent("entry")) > 1


def test_a_deferred_entry_and_late_exits_replay():
    graph, rows = managed_graph(leave="ema", trail_pct=5.0), candles()[WARMUP:]
    ready = [True]

    def build(venue):
        records = []
        engine = LiveEngine(
            graph,
            config(execution=None),
            session_id="session",
            broker=venue,
            on_record=records.append,
            spot_testnet_entry_admission=lambda intent: ready[0],
        )
        return engine, records

    venue = Venue()
    engine, records = build(venue)
    engine.reconcile_spot()
    rest = until(engine, venue, rows, lambda: venue.working is not None)
    ready[0] = False
    play(engine, venue, rest)
    reasons = [r.get("reason") for r in payloads(records, "decision_result")]
    assert "entry_market_not_ready" in reasons
    # A late candle still moves the stop and sells; it only buys nothing.
    assert venue.sent("replace")
    assert len(venue.sent("entry")) == len(venue.sent("exit")) == 1
    state = engine.spot_state
    engine, _ = build(venue)
    engine.resume_spot(state, records)
    assert engine.spot_account["entries_halted"] is False


@pytest.mark.parametrize("lost", ["spot_protection_intent", "order_intent"])
def test_resume_records_orders_that_only_the_host_found(lost):
    # Storage lost its end, and the host found the order at the venue by its derived ID.
    graph = managed_graph(leave="ema")
    engine, venue, records, rest = held(graph)
    if lost == "order_intent":
        until(engine, venue, rest, lambda: venue.sent("exit"))
    cut = max(i for i, r in enumerate(records) if r["kind"] == lost)
    state = folded(records[:cut])
    found, group = records[cut]["payload"], "protection_intents"
    if lost == "order_intent":
        group = "intents"
        found = {k: v for k, v in found.items() if k in BrokerOrderIntent.__dataclass_fields__}
    # The host rebuilds the order from its ID and does not know why the engine sold.
    state["execution"][group].append({**found, "metadata": {}})
    engine, after = resumed(graph, venue, state, records[:cut])
    (recorded,) = payloads(after, lost)
    assert {k: recorded[k] for k in found} == found
    assert len(venue.sent("protect")) == 1
    if lost == "order_intent":
        assert len(venue.sent("exit")) == 1
        assert [t["reason"] for t in payloads(after, "trade")] == ["signal"]
        assert engine.spot_account["entries_halted"] is False
    else:
        assert engine.spot_account["protection"] == asdict(venue.working)
    # The new journal explains itself.
    resumed(graph, venue, engine.spot_state, records[:cut] + after)


def test_an_explicit_halt_survives_a_resume():
    graph, rows = managed_graph(leave="ema"), candles()[WARMUP:]
    engine, venue, before = start(graph)
    play(engine, venue, rows[:3])
    engine.halt_spot_entries("operator")
    engine, after = resumed(graph, venue, engine.spot_state, before)
    play(engine, venue, rows[3:])
    assert engine.spot_account["entries_halted"] is True
    assert not venue.sent("entry")


def rehashed(records):
    """A journal whose author also repaired the hash chain."""
    previous = None
    for record in records:
        record["previous_sha256"] = previous
        value = {k: v for k, v in record.items() if k != "sha256"}
        previous = record["sha256"] = content_sha256(value)
    return records


def change_candle(records):
    rows = [r for r in records if r["kind"] == "bar_received"]
    rows[-3]["payload"]["ohlcv"][4] += 0.25


def change_warmup(records):
    records[0]["payload"]["ohlcv"][4] += 0.25


def change_stop(records):
    moved = [r for r in records if r["kind"] == "spot_protection_intent"]
    price = Decimal(moved[-1]["payload"]["stop_price"])
    moved[-1]["payload"]["stop_price"] = str(price + Decimal("0.01"))


def drop_stop(records):
    moved = [r for r in records if r["kind"] == "spot_protection_intent"]
    records.remove(moved[-1])


def change_entry(records):
    order = next(r for r in records if r["kind"] == "order_intent")
    order["payload"]["stop_price"] = "90.0"


@pytest.mark.parametrize("repaired", [False, True])
@pytest.mark.parametrize(
    ("change", "difference"),
    [
        (change_candle, "decision"),
        (change_warmup, "warmup"),
        (change_stop, "stop"),
        (drop_stop, "stop"),
        (change_entry, "entry"),
    ],
)
def test_resume_refuses_a_changed_journal(change, difference, repaired):
    graph = managed_graph(leave="ema", trail_pct=5.0)
    engine, venue, records, _ = held(graph, moves=3)
    state, records = engine.spot_state, deepcopy(records)
    change(records)
    if repaired:
        for number, record in enumerate(records, 1):
            record["sequence"] = number
            record["record_id"] = f"{record['session_id']}:{number}"
        decisions = iter([r["record_id"] for r in records if r["kind"] == "decision"])
        current = None
        for record in records:
            if record["kind"] == "decision":
                current = next(decisions)
            elif "decision_id" in record["payload"]:
                record["payload"]["decision_id"] = current
        rehashed(records)
        state["archive_checkpoint"] = checkpoint(records[-1])
    else:
        difference = "integrity"
    venue.calls.clear()
    fresh, written, _ = session(graph, venue)
    count = len(written)
    with pytest.raises(ValueError, match=f"^strategy state differs from the journal.*{difference}"):
        fresh.resume_spot(state, records)
    assert venue.calls == []
    assert len(written) == count


def test_resume_refuses_a_journal_without_its_end():
    graph = managed_graph(leave="ema", trail_pct=5.0)
    engine, venue, records, _ = held(graph, moves=3)
    venue.calls.clear()
    fresh, _, _ = session(graph, venue)
    with pytest.raises(ValueError, match="^strategy state differs from the journal"):
        fresh.resume_spot(engine.spot_state, records[:-30])
    assert venue.calls == []


def test_resume_refuses_a_state_that_the_journal_does_not_explain():
    graph = managed_graph(leave="ema", trail_pct=5.0)
    engine, venue, records, _ = held(graph, moves=1)
    state = engine.spot_state
    state["execution"]["intents"] = []
    venue.calls.clear()
    fresh, _, _ = session(graph, venue)
    with pytest.raises(ValueError, match="^strategy state differs from the journal"):
        fresh.resume_spot(state, records)
    assert venue.calls == []


def test_resume_needs_a_fresh_testnet_engine():
    graph = managed_graph(leave="ema")
    engine, venue, records = start(graph)
    play(engine, venue, candles()[WARMUP : WARMUP + 2])
    with pytest.raises(ValueError, match="fresh"):
        engine.resume_spot(engine.spot_state, records)
    live = LiveEngine(graph, config())
    with pytest.raises(ValueError, match="Spot Testnet"):
        live.resume_spot({}, [])


def test_a_restored_moved_stop_is_supervised_without_a_strategy():
    graph = managed_graph(trail_pct=3.0)
    engine, venue, _, _ = held(graph, moves=2)
    want = engine.spot_account["protection"]
    restored, records, _ = session(graph, venue)
    restored.restore_spot(engine.spot_state)
    restored.reconcile_spot()
    restored.supervise_spot()
    assert restored.spot_account["protection"] == want
    assert restored.spot_account["entries_halted"] is True
    assert not venue.sent("exit")
    assert not payloads(records, "decision")


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"trail_pct": 3.0, "reward": 6.6}, "Spot production supports only"),
        ({"reward": None}, "optional_take_profit_v1"),
        ({"leave": "rsi", "reward": 6.6}, "position_exit_v1"),
    ],
    ids=["trailing", "disabled_target", "position_exit"],
)
def test_production_keeps_every_refusal(params, message):
    # The entry uses no numeric block, so only the named feature can be refused.
    graph = managed_graph(**params)
    keep = {"order", "exit", "leave"}
    graph["blocks"] = [b for b in graph["blocks"] if b["id"] in keep] + [
        block("event", "fact.ema_cross", fast=3, slow=8),
        block("agree", "interp.confluence_and"),
        block("only_long", "interp.direction_gate", allow_long=True, allow_short=False),
    ]
    graph["connections"] = [
        {"from": "event", "from_port": "event", "to": "agree", "to_port": "events"},
        {"from": "agree", "from_port": "agreement", "to": "only_long", "to_port": "agreement"},
        {"from": "only_long", "from_port": "intent", "to": "order", "to_port": "intent"},
        *(c for c in graph["connections"] if c["from"] == "leave"),
    ]
    broker = DeclaredProduction()
    broker.replace_spot_protection = lambda intent, previous: None
    identity = {
        "spot_identity": broker.spot_identity,
        "spot_software_binding": "x",
        "spot_claim_generation": "x",
    }
    with pytest.raises(ValueError, match=message):
        session(graph, broker, **identity)
    with pytest.raises(ValueError, match="Spot production supports only"):
        validate_spot_selection(
            broker, config(execution=None, **identity), graph, archive_enabled=True
        )
    assert broker.calls == []

    order = next(b for b in graph["blocks"] if b["id"] == "order")
    order["params"] = {"sl_pct": 2.0, "risk_pct": 1.0, "risk_reward": 2.0}
    graph["blocks"] = [b for b in graph["blocks"] if b["id"] not in {"exit", "leave"}]
    graph["connections"] = [c for c in graph["connections"] if c["from"] != "leave"]
    session(graph, broker, **identity)


def test_the_scripted_venue_starts_where_the_shared_fixture_does():
    assert Venue.spot_identity == ScriptedSpotBroker.spot_identity
    assert START < candles()[WARMUP][0]
