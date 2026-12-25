"""Rules of the venue session: admission, book, stop, unknown results, exchange first."""

import json
from decimal import Decimal

import pytest

import koval.engine.spot_multi_order.matching as matching
from koval.engine.spot_contract import SPOT_PRODUCTION, SpotIdentity
from tests.engine.spot_multi_market import dca_inputs, grid_inputs
from tests.engine.spot_venue_script import DONE, Host, ScriptedVenue
from tests.engine.test_spot_multi_bounded import path
from tests.engine.test_spot_multi_contract import api

VENUE = "binance_spot_testnet"
GRID = {"lower_price": "80", "upper_price": "120", "stop_price": "70"}


def grid(slots=4, **params):
    return grid_inputs(slots, mode=VENUE, **{**GRID, **params})


def dca(**params):
    return dca_inputs(mode=VENUE, **params)


def held_grid():
    """Two of three slots hold coins; the third bid rests."""
    host = Host(grid()).run(path("104", "105", "99", "89"))
    assert host.session.state.account.net_base == 2
    return host


def held_dca():
    host = Host(dca()).run(path("100", "101", "101", "97"))
    assert host.session.state.controller.phase == "active"
    return host


def after(host, *closes):
    """The next candles of the same market."""
    last = host.session.state.last_candle
    rows = path(str(last[4]), *closes)[1:]
    return [[int(last[0]) + row[0], *row[1:]] for row in rows]


def go_on(host, *closes):
    return host.run(after(host, *closes), start=host.session.state.bar_index + 1)


# Admission ----------------------------------------------------------------


def test_only_the_bound_testnet_account_is_admitted():
    inputs = grid()
    binding = inputs[0]
    good = SpotIdentity(binding.account_id, "BTCUSDT", "BTC", "USDT")
    bad = [
        {"account_id": "other"},
        {"symbol": "ETHUSDT", "base_asset": "ETH"},
        {"target": SPOT_PRODUCTION},
        {"environment": "production"},
        {"exchange": "whitebit"},
        {"market": "futures"},
        {"leverage": 2},
        {"contract_version": 2},
    ]
    for change in bad:
        venue = ScriptedVenue(inputs)
        venue.spot_identity = SpotIdentity(**{**good.__dict__, **change})
        with pytest.raises(ValueError, match="identity"):
            Host(inputs, venue)
        assert not venue.calls
    for target in (SPOT_PRODUCTION, "paper", None):
        venue = ScriptedVenue(inputs)
        venue.target = target
        with pytest.raises(ValueError, match="target"):
            Host(inputs, venue)


def test_admission_never_runs_code_of_the_broker():
    inputs = grid()

    class Loud(ScriptedVenue):
        @property
        def target(self):
            raise AssertionError("executed")

    venue = object.__new__(Loud)
    with pytest.raises(ValueError, match="target"):
        api().SpotVenueSessionV1(*inputs, venue, on_record=lambda r: None)
    for method in ("apply", "poll", "reconcile"):
        venue = ScriptedVenue(inputs)
        setattr(venue, method, None)
        with pytest.raises(ValueError, match=method):
            Host(inputs, venue)


def test_modes_do_not_mix():
    with pytest.raises(ValueError, match="mode"):
        Host(grid_inputs(4))
    with pytest.raises(ValueError, match="mode"):
        api().SpotPaperSessionV1(*grid(), on_record=lambda r: None)
    with pytest.raises(ValueError):
        grid_inputs(4)[0].model_validate({**grid()[0].json_row, "mode": SPOT_PRODUCTION})


# Candles and records --------------------------------------------------------


def test_a_candle_only_sends_the_closed_bar_and_never_simulates(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("simulated")

    for name in ("modeled_event", "status_event", "execution_price", "eligible"):
        monkeypatch.setattr(matching, name, refuse)
    host = Host(grid())
    for candle in path("104", "105", "60", "130"):
        host.session.on_candle(candle)
    assert host.session.state.fill_count == 0
    kinds = {record["kind"] for record in host.records}
    assert kinds == {"checkpoint", "candle", "venue_book", "executions"}


def test_candle_rules_are_those_of_paper():
    host = Host(grid()).run(path("104", "105"))
    rows = path("104", "105", "106", "107")
    before = host.session.export_state()
    host.session.on_candle(rows[1])
    assert host.session.export_state() == before
    with pytest.raises(ValueError, match="conflicting reconnect"):
        host.session.on_candle([*rows[1][:5], "7"])
    with pytest.raises(ValueError, match="gap"):
        host.session.on_candle(rows[3])
    host.session.on_candle(rows[2])


def test_every_book_is_recorded_before_it_is_applied():
    inputs = grid()
    order = []
    venue = ScriptedVenue(inputs)
    host = Host(inputs, venue, sink=lambda r: order.append((r["kind"], r.get("input"))))
    apply = venue.apply
    venue.apply = lambda book: (order.append(("apply", book)), apply(book))
    host.run(path("104", "105", "99", "111"))
    applied = [i for i, (kind, _) in enumerate(order) if kind == "apply"]
    assert len(applied) == 3  # Three bids; a target and the stop; neither of them.
    for index in applied:
        kind, facts = order[index - 1]
        assert kind == "venue_book"
        assert facts["book"] == order[index][1].model_dump(mode="json")
    revisions = [book.revision for book in venue.books]
    assert revisions == list(range(1, len(revisions) + 1))


def test_a_failed_write_stops_the_session_before_the_exchange_sees_the_book():
    inputs = grid()
    venue = ScriptedVenue(inputs)

    def write(record):
        if record["kind"] == "venue_book":
            raise OSError("disk full")

    session = api().SpotVenueSessionV1(*inputs, venue, on_record=write)
    rows = path("104", "105", "106")
    session.on_candle(rows[0])
    with pytest.raises(OSError, match="disk full"):
        session.on_candle(rows[1])
    assert venue.calls["apply"] == 0
    for action in (lambda: session.on_candle(rows[2]), session.poll):
        with pytest.raises(RuntimeError, match="fresh"):
            action()


def test_an_invalid_command_is_refused_without_ending_the_session():
    host = held_grid()
    count = len(host.records)
    with pytest.raises(ValueError, match="terminal command"):
        host.session.command({"command_id": "x", "action": "sell_everything"})
    assert len(host.records) == count
    host.session.poll()


# Book -----------------------------------------------------------------------


def test_book_holds_one_market_order_resting_bids_and_targets_nearest_first():
    host = Host(dca()).run(path("100", "101"))
    book = host.session.book
    assert (book.market.purpose, book.buys, book.targets, book.stop) == ("base", (), (), None)
    host = held_grid()
    book = host.session.book
    assert book.market is None
    assert [o.limit_price for o in book.buys] == [80]
    assert [o.limit_price for o in book.targets] == [100, 110]
    assert (book.stop.price, book.stop.quantity) == (70, 2)
    assert host.venue.book == book


def test_stop_covers_all_sellable_base_from_the_first_partial_buy():
    host = Host(dca())
    rows = path("100", "101", "101")
    for index, candle in enumerate(rows[:2]):
        host.venue.trade(index, candle, host.session.poll)
        host.session.on_candle(candle)
    base = host.session.book.market.client_order_id
    host.venue.bar, host.venue.used = 2, Decimal(0)
    host.venue.fill(base, "101", part="0.3")
    host.session.poll()
    stop = host.session.book.stop
    assert stop.quantity == Decimal("0.3")
    assert host.session.book.market.client_order_id == base
    order = host.session.state.orders[stop.client_order_id]
    assert (order.intent.purpose, order.reserved_base) == ("flatten", 0)
    host.venue.fill(base, "101", part="0.2")
    host.session.poll()
    assert host.session.book.stop == stop.model_copy(update={"quantity": Decimal("0.5")})


def test_targets_and_the_stop_share_the_same_coins():
    host = held_grid()
    report = host.session.report(mark="90")
    assert (report["base_reserved"], report["free_base"]) == ("2", "0")


def test_covered_targets_reserve_base_and_come_back_with_a_new_exchange_order():
    inputs = grid()
    host = Host(inputs, ScriptedVenue(inputs, near=1)).run(path("104", "105", "99", "89"))
    state = host.session.state
    near, far = (state.orders[o.client_order_id] for o in host.session.book.targets)
    assert (near.status, far.status) == ("accepted", "covered")
    assert far.exchange_order_id is None
    assert far.reserved_base == near.reserved_base == 1
    go_on(host, "101")
    far = host.session.state.orders[far.intent.client_order_id]
    assert far.status == "accepted"
    assert far.exchange_order_id.startswith("x2-")


def test_covered_is_only_a_state_of_a_resting_target():
    host = held_grid()
    venue = host.venue
    buy = venue.book.buys[0].client_order_id
    for name, change in (
        (buy, {}),
        (venue.book.stop.client_order_id, {}),
        (venue.book.targets[0].client_order_id, {"exchange_order_id": "x"}),
    ):
        with pytest.raises(ValueError, match="covered"):
            venue.report(name, "covered", **{"exchange_order_id": None, **change})


# Stop -----------------------------------------------------------------------


def test_first_stop_execution_empties_the_book_and_the_rest_is_sold_after_the_cancellations():
    host = held_grid()
    venue, session = host.venue, host.session
    stop = session.book.stop.client_order_id
    venue.bar, venue.used = 4, Decimal(0)
    venue.fill(stop, "70", part="0.4", exchange_order_id="part-1")
    withheld = venue.report
    venue.report = lambda *a, **k: None  # The exchange has not confirmed anything yet.
    session.poll()
    state = session.state
    assert (state.controller.terminal_reason, state.controller.phase) == ("stop", "stopping")
    book = session.book
    assert (book.market, book.buys, book.targets, book.stop) == (None, (), (), None)
    venue.report = withheld
    for name in venue.open_orders():
        venue.report(name, "canceled")
    session.poll()
    market = session.book.market
    assert (market.purpose, market.quantity) == ("flatten", Decimal("1.6"))
    assert market.client_order_id != stop
    venue.fill(market.client_order_id, "69", part="5")
    session.poll()
    assert session.state.account.net_base == venue.base == 0
    assert session.state.controller.phase == "stopped_flat"
    assert venue.open_orders() == []


def test_split_stop_reports_every_part_under_one_client_order_id():
    host = held_grid()
    venue, stop = host.venue, host.session.book.stop.client_order_id
    venue.bar, venue.used = 4, Decimal(0)
    venue.fill(stop, "70", part="0.5", exchange_order_id="part-1")
    venue.fill(stop, "69", part="1.5", exchange_order_id="part-2")
    host.session.poll()
    order = host.session.state.orders[stop]
    assert (order.status, order.filled_quantity) == ("filled", 2)
    assert host.session.state.controller.phase == "stopped_flat"
    assert venue.open_orders() == []


def test_a_closed_candle_at_the_stop_is_the_second_line():
    host = held_grid()
    host.session.on_candle(after(host, "69")[0])  # The exchange's stop did not work.
    state = host.session.state
    assert (state.controller.terminal_reason, state.controller.terminal_action) == (
        "stop",
        "stop_and_flatten",
    )
    market = host.session.book.market
    assert (market.purpose, market.quantity) == ("flatten", 2)
    assert host.venue.open_orders() == [market.client_order_id]


def test_a_closed_candle_at_the_stop_does_nothing_without_coins():
    host = Host(grid()).run(path("104", "105"))
    host.session.on_candle(after(host, "69")[0])
    assert host.session.state.controller.terminal_action is None


def test_stop_leaves_when_all_coins_are_sold_and_a_new_one_protects_the_next_buy():
    host = Host(grid()).run(path("104", "105", "99"))
    first = host.session.book.stop.client_order_id
    go_on(host, "111", "111", "111", "99")
    second = host.session.book.stop
    assert host.session.state.orders[first].status == "canceled"
    assert second.client_order_id != first
    assert second.quantity == 1


def test_a_rejected_stop_sells_the_coins_that_cannot_be_protected():
    host = held_grid()
    host.venue.report(host.session.book.stop.client_order_id, "rejected")
    host.session.poll()
    state = host.session.state
    assert state.controller.terminal_reason == "stop_rejected"
    assert host.session.book.market.quantity == 2
    assert host.session.book.stop is None


def test_a_close_decides_with_the_executions_that_came_before_it():
    host = held_grid()
    target = host.session.book.targets[0]
    host.venue.bar, host.venue.used = host.venue.bar + 1, Decimal(0)
    host.venue.fill(target.client_order_id, target.limit_price)
    host.session.on_candle(after(host, "99")[0])  # Nobody called poll() in between.
    assert target.slot_id not in {order.slot_id for order in host.session.book.buys}
    # A slot sold in one candle bids again at the close of the next one, not later.
    host.session.on_candle(after(host, "99")[0])
    assert target.slot_id in {order.slot_id for order in host.session.book.buys}


@pytest.mark.parametrize("build", [held_grid, held_dca])
def test_a_rejected_target_is_offered_again_only_after_the_next_closed_candle(build):
    host = build()
    venue, target = host.venue, host.session.book.targets[0]
    slot = (target.slot_id, target.purpose)
    venue.report(target.client_order_id, "rejected")
    for _ in range(3):
        host.session.poll()
    assert slot not in {(o.slot_id, o.purpose) for o in host.session.book.targets}
    assert host.session.book.stop is not None
    host.session.on_candle(after(host, "97")[0])
    again = next(o for o in host.session.book.targets if (o.slot_id, o.purpose) == slot)
    assert again.generation == target.generation + 1
    assert again.limit_price == target.limit_price


def test_stop_and_hold_keeps_the_coins_and_removes_every_order():
    host = held_grid()
    host.session.command({"command_id": "hold", "action": "stop_and_hold"})
    assert host.session.state.controller.phase == "stopped_holding"
    assert host.session.state.account.net_base == 2
    assert host.venue.open_orders() == []


# Exchange first ---------------------------------------------------------------


def test_stop_executed_while_a_new_book_is_being_prepared():
    host = held_grid()
    venue, stop = host.venue, host.session.book.stop.client_order_id
    apply = venue.apply
    fired = []

    def race(book):
        if not fired:
            fired.append(book)
            venue.used = Decimal(0)
            venue.fill(stop, "70")
        apply(book)

    venue.apply = race
    # The last bid fills, so the session prepares a larger stop and one more target.
    venue.bar, venue.used = 4, Decimal(0)
    venue.fill(venue.book.buys[0].client_order_id, "80")
    host.session.poll()
    assert fired[0].stop.quantity == 3
    state = host.session.state
    assert state.controller.terminal_reason == "stop"
    assert state.account.net_base == venue.base == 1
    assert host.session.book.market.quantity == 1
    venue.used = Decimal(0)
    venue.fill(host.session.book.market.client_order_id, "69")
    host.session.poll()
    assert host.session.state.account.net_base == venue.base == 0
    assert venue.open_orders() == []


@pytest.mark.parametrize("first", ["target", "stop"])
@pytest.mark.parametrize("build", [held_grid, held_dca])
def test_target_and_stop_in_the_same_poll(build, first):
    host = build()
    venue, book = host.venue, host.session.book
    target, stop = book.targets[0], book.stop
    venue.bar, venue.used = 5, Decimal(0)
    sold = Decimal("0.4")
    parts = {
        "target": lambda: venue.fill(target.client_order_id, target.limit_price, part=sold),
        "stop": lambda: venue.fill(stop.client_order_id, stop.price, part=stop.quantity - sold),
    }
    parts.pop(first)()
    next(iter(parts.values()))()
    host.session.poll()
    state = host.session.state
    assert state.controller.terminal_reason == "stop"
    assert not state.quarantine and not state.reconciliation_required
    assert state.account.net_base == venue.base
    assert state.account.quote_cash == venue.cash
    assert venue.open_orders() == []
    assert state.controller.phase in {"stopped_flat", "stopped_with_dust"}


def test_target_executed_after_the_stop_is_closed_but_before_its_own_cancellation():
    host = held_grid()
    venue, session, book = host.venue, host.session, host.session.book
    # The stop sells the oldest coins first: all of this target's and a part of the other's.
    target, stop = book.targets[1], book.stop.client_order_id
    venue.bar, venue.used = 5, Decimal(0)
    venue.fill(stop, "70", part="1.4")
    apply, venue.apply = venue.apply, lambda book: venue.report(stop, "canceled")
    session.poll()
    assert session.state.orders[stop].terminal_reconciled
    assert session.state.orders[target.client_order_id].reserved_base == 0
    venue.apply = apply
    venue.used = Decimal(0)
    venue.fill(target.client_order_id, target.limit_price, part="0.6")
    session.poll()
    assert not session.state.quarantine
    assert session.state.account.net_base == venue.base == 0
    assert session.state.account.quote_cash == venue.cash


def test_buy_executed_after_its_cancellation_was_requested():
    host = held_grid()
    venue, session = host.venue, host.session
    bid = venue.book.buys[0].client_order_id
    apply = venue.apply

    def race(book):
        if venue.rows[bid].status not in DONE:
            venue.used = Decimal(0)
            venue.fill(bid, "80")
        apply(book)

    venue.apply = race
    venue.bar = 4
    session.command({"command_id": "end", "action": "stop_and_flatten"})
    assert session.state.orders[bid].status == "filled"
    assert session.book.market.quantity == 3
    venue.used = Decimal(0)
    venue.fill(session.book.market.client_order_id, "80")
    session.poll()
    assert session.state.account.net_base == venue.base == 0
    assert session.state.account.quote_cash == venue.cash
    assert venue.open_orders() == []


# Unknown results --------------------------------------------------------------


@pytest.mark.parametrize("method", ["apply", "poll"])
def test_unknown_result_blocks_new_books_until_a_complete_report(method):
    host = held_grid()
    venue, session = host.venue, host.session
    reserved = session.report(mark="90")["quote_reserved"]
    calls = venue.calls
    venue.faults = {
        method: {calls[method] + 1: "before"},
        "reconcile": {calls["reconcile"] + n: "before" for n in range(1, 4)},
    }
    books = len(venue.books)
    session.command({"command_id": "end", "action": "stop_and_flatten"})
    assert session.state.reconciliation_required
    assert session.report(mark="90")["quote_reserved"] == reserved
    session.poll()
    assert session.state.reconciliation_required
    assert len(venue.books) == books
    unknown = [r for r in host.records if r["kind"] == "unknown_outcome"]
    assert len(unknown) == 1
    assert unknown[0]["observation"]["payload"]["operation"] == method
    session.poll()
    session.poll()
    assert not session.state.reconciliation_required
    assert session.book.market.quantity == 2


def test_incomplete_or_wrong_reconciliation_is_never_accepted():
    for change in (
        {"complete": False},
        {"quote_cash": "1"},
        {"net_base": "1"},
        {"source_sequence": 1},
        {"orders": {}},
        {"orders": {"manual": {"generation": 0}}},
        {"revision": 0},
    ):
        host = held_grid()
        venue, session = host.venue, host.session
        honest = venue.reconcile
        venue.reconcile = lambda h=honest, c=change: h().model_copy(update=c)
        venue.faults = {"poll": {venue.calls["poll"] + 1: "before"}}
        session.poll()
        session.poll()
        assert session.state.reconciliation_required, change
        venue.reconcile = honest
        session.poll()
        assert not session.state.reconciliation_required


def test_unknown_order_of_the_account_blocks_the_session():
    host = held_grid()
    venue, session = host.venue, host.session
    foreign = venue.rows[venue.book.buys[0].client_order_id]
    venue.rows["manual"] = foreign
    venue.faults = {"poll": {venue.calls["poll"] + 1: "before"}}
    session.poll()
    assert session.state.reconciliation_required
    del venue.rows["manual"]
    session.poll()
    assert not session.state.reconciliation_required


def test_order_that_never_reached_the_exchange_is_offered_again():
    inputs = grid()
    venue = ScriptedVenue(inputs)
    venue.faults = {"apply": {1: "before"}}
    host = Host(inputs, venue).run(path("104", "105"))
    assert venue.calls["apply"] == 2
    assert len(venue.open_orders()) == 3
    assert set(venue.placed.values()) == {1}
    assert not host.session.state.reconciliation_required


def test_cancelling_an_order_that_never_reached_the_exchange_ends_it():
    inputs = grid()
    venue = ScriptedVenue(inputs)
    venue.faults = {"apply": {1: "before"}, "reconcile": {1: "before"}}
    host = Host(inputs, venue).run(path("104", "105"))
    host.session.command({"command_id": "end", "action": "stop_and_flatten"})
    host.session.poll()
    state = host.session.state
    assert venue.placed == {}
    assert {o.status for o in state.orders.values()} == {"canceled"}
    assert state.controller.phase == "stopped_flat"
    assert state.account.quote_cash == state.account.allocation_cash == 20000


def test_withdrawn_order_that_the_broker_never_sent_ends_as_well():
    inputs = grid()
    venue = ScriptedVenue(inputs)
    host = Host(inputs, venue)
    venue.report = lambda name, status, **k: None  # Accepted by the broker, not by the exchange.
    host.run(path("104", "105"))
    assert {row.status for row in venue.rows.values()} == {"new"}
    honest = venue._facts
    venue._facts = lambda row: {**honest(row), "status": "pending"}
    venue.reconcile = lambda real=venue.reconcile: real().model_copy(
        update={"working_order_ids": ()}
    )
    host.session.command({"command_id": "end", "action": "stop_and_flatten"})
    state = host.session.state
    assert {o.status for o in state.orders.values()} == {"canceled"}
    assert state.controller.phase == "stopped_flat"


def test_reconciliation_record_holds_only_orders_that_are_still_open():
    host = held_grid()
    go_on(host, "101", "111", "111", "111", "99", "99", "111")
    closed = [o for o in host.session.state.orders.values() if o.terminal_reconciled]
    assert len(closed) > 6
    reports = [r for r in host.records if r["kind"] == "reconciliation"]
    assert max(len(r["observation"]["payload"]["orders"]) for r in reports) <= 5


def test_repeated_and_conflicting_events():
    host = held_grid()
    venue, session = host.venue, host.session
    before = session.export_state()
    venue.read = 0
    session.poll()
    assert session.export_state() == before
    account = {**session.report(mark="90"), "trace": None, "history": None}
    genuine = venue.events[-1]
    venue.poll = lambda: (genuine.model_copy(update={"timestamp_ms": 77}),)
    venue.faults = {"reconcile": {venue.calls["reconcile"] + 1: "before"}}
    session.poll()
    assert session.state.reconciliation_required
    assert "conflicting Spot event_id" in host.records[-1]["observation"]["payload"]["error"]
    del venue.poll
    session.poll()
    assert not session.state.reconciliation_required
    assert {**session.report(mark="90"), "trace": None, "history": None} == account


def test_state_and_journal_of_a_venue_session_can_be_read_and_restored():
    host = held_grid()
    document = json.loads(json.dumps(host.session.export_state()))
    fresh = Host(grid(), host.venue).session
    fresh.restore_state(document)
    assert fresh.export_state() == document
    assert fresh.book == host.session.book
    read = api().read_spot_journal(host.records)
    assert api().spot_execution_report(read, mark="90") == host.session.report(mark="90")
    with pytest.raises(ValueError):
        api().SpotPaperSessionV1(*grid_inputs(4, **GRID), on_record=print).restore_state(document)


# Boundaries -------------------------------------------------------------------


def test_live_engine_still_refuses_recipes_even_with_a_venue_broker():
    from koval.engine.live_engine import LiveEngine, LiveEngineConfig

    inputs = grid()
    for broker in (None, ScriptedVenue(inputs)):
        records = []
        with pytest.raises(ValueError, match="capabilit"):
            LiveEngine(
                inputs[1],
                LiveEngineConfig("BTCUSDT", "1m", 20000, market="spot"),
                broker=broker,
                on_record=records.append,
            )
        assert records == []


def test_the_session_has_no_transport_and_paper_has_no_broker():
    import inspect

    from koval.engine.spot_multi_order import SpotPaperSessionV1, venue

    source = inspect.getsource(venue)
    for name in ("matching", "requests", "exchanges", "time.sleep", "Thread"):
        assert name not in source
    assert SpotPaperSessionV1.target == "paper"
    assert "broker" not in inspect.signature(SpotPaperSessionV1).parameters
