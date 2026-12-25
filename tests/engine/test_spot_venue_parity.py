"""Paper and the venue session take the same decisions on the same candles."""

import json

import pytest

from koval.engine.spot_multi_order import compare_spot_execution_reports, spot_content_hash
from tests.engine.spot_multi_market import dca_inputs, feed, grid_inputs, paper, wave
from tests.engine.spot_venue_script import Crash, Host, ScriptedVenue
from tests.engine.test_spot_multi_bounded import path


def halting(inputs):
    """The same recipe with a stop signal while the close is below its slow average."""
    binding, graph, instrument, policy = inputs
    graph = {
        "blocks": [
            {
                "id": "halt",
                "type": "policy.ema_trend",
                "params": {"period": 8, "direction": "bearish"},
            },
            *graph["blocks"],
        ],
        "connections": [
            *graph["connections"],
            {"from": "halt", "from_port": "policy", "to": "recipe", "to_port": "stop_flatten"},
        ],
    }
    bound = binding.model_copy(update={"graph_sha256": spot_content_hash(graph)})
    return bound, graph, instrument, policy


def expiring(inputs, bars):
    binding, graph, instrument, policy = inputs
    policy = policy.model_copy(update={"expires_after_bars": bars})
    bound = binding.model_copy(update={"policy_sha256": spot_content_hash(policy)})
    return bound, graph, instrument, policy


GRID = {"lower_price": "80", "upper_price": "120", "stop_price": "70"}
CASES = {
    "dca_target_and_second_cycle": (
        lambda **k: dca_inputs(**k),
        ("100", "101", "101", "105", "106", "107", "111", "112", "113"),
        {"base": 3, "target": 2},
    ),
    "dca_additions_then_target": (
        lambda **k: dca_inputs(**k),
        ("100", "101", "101", "97", "94", "100", "101", "102", "103"),
        {"base": 2, "addition": 2, "target": 1},
    ),
    "dca_additions_then_stop": (
        lambda **k: dca_inputs(**k),
        ("100", "101", "101", "97", "94", "85", "75", "76", "77"),
        {"base": 1, "addition": 2, "flatten": 1},
    ),
    "dca_gap_below_the_stop": (
        lambda **k: dca_inputs(**k),
        ("100", "101", "101", "101", "101", "101", "102"),
        {"base": 1, "flatten": 1},
    ),
    "grid_round_trips_and_rearm": (
        lambda **k: grid_inputs(4, **GRID, **k),
        ("104", "105", "99", "111", "111", "99", "89", "101", "111", "112", "112", "99"),
        {"grid_buy": 4, "grid_sell": 3},
    ),
    "grid_stop": (
        lambda **k: grid_inputs(4, **GRID, **k),
        ("104", "105", "99", "89", "79", "69", "75", "76"),
        {"grid_buy": 3, "flatten": 1},
    ),
    "grid_paused_above_the_range": (
        lambda **k: grid_inputs(4, **GRID, **k),
        ("104", "105", "99", "121", "122", "123", "119", "118", "109", "99", "111", "111"),
        {"grid_buy": 2, "grid_sell": 2},
    ),
    "grid_stop_signal": (
        lambda **k: halting(grid_inputs(4, **GRID, **k)),
        ("104", "105", "106", "107", "108", "99", "98", "97", "97", "98"),
        {"grid_buy": 1, "flatten": 1},
    ),
    "grid_expiry": (
        lambda **k: expiring(grid_inputs(4, **GRID, **k), 2),
        ("104", "105", "105", "105", "105", "105", "99", "99", "111", "111"),
        {"grid_buy": 1, "grid_sell": 1},
    ),
}


def candles_of(name):
    rows = path(*CASES[name][1])
    if name == "dca_gap_below_the_stop":
        for index, price in ((5, "78"),):
            rows[index] = [rows[index][0], price, "79", "77", "78", "1000"]
    return rows


def both(name, venue_options=None):
    build, _, _ = CASES[name]
    candles = candles_of(name)
    model = feed(paper(build()), candles)
    inputs = build(mode="binance_spot_testnet")
    host = Host(inputs, ScriptedVenue(inputs, **(venue_options or {}))).run(candles)
    return model, host, candles[-1][4]


def assert_same(model, live, mark):
    for expected, actual in (
        (model.report(mark=mark), live.report(mark=mark)),
        (live.report(mark=mark), model.report(mark=mark)),
    ):
        result = compare_spot_execution_reports(expected, actual)
        assert result.matches, result.differences[:6]


@pytest.mark.parametrize("near", [None, 1], ids=["all_rest", "one_target_rests"])
@pytest.mark.parametrize("name", CASES)
def test_paper_and_venue_take_the_same_decisions(name, near):
    model, host, mark = both(name, {"near": near})
    filled = {k: v for k, v in host.session.state.filled_orders.items() if v}
    assert filled == CASES[name][2] == model.state.filled_orders
    assert_same(model, host.session, mark)
    assert host.venue.cash == host.session.state.account.quote_cash
    assert host.venue.base == host.session.state.account.net_base


def test_long_grid_makes_the_same_decisions_as_paper():
    candles = wave(230)
    model = feed(paper(grid_inputs(8)), candles)
    host = Host(grid_inputs(8, mode="binance_spot_testnet")).run(candles)
    assert model.state.fill_count > 60
    assert_same(model, host.session, "100")


def test_arrangement_at_the_exchange_is_not_a_different_decision():
    """Three targets rest in paper; the exchange holds one and covers two by the stop."""
    candles = path("104", "105", "99", "89", "81", "79.5", "80.5")
    model = feed(paper(grid_inputs(4, **GRID)), candles)
    inputs = grid_inputs(4, mode="binance_spot_testnet", **GRID)
    host = Host(inputs, ScriptedVenue(inputs, near=1)).run(candles)
    statuses = [o.status for o in host.session.state.orders.values() if o.reserved_base]
    assert sorted(statuses) == ["accepted", "covered", "covered"]
    assert_same(model, host.session, "80.5")


def test_an_order_whose_life_is_over_may_leave_as_canceled():
    model, _, mark = both("grid_expiry")
    inputs = CASES["grid_expiry"][0](mode="binance_spot_testnet")
    venue = ScriptedVenue(inputs)
    report = venue.report
    venue.report = lambda name, status, **k: report(
        name, "canceled" if status == "expired" else status, **k
    )
    host = Host(inputs, venue).run(candles_of("grid_expiry"))
    assert "expired" in {o.status for o in model.state.orders.values()}
    assert_same(model, host.session, mark)


def test_comparison_of_paper_and_venue_sees_a_different_decision():
    model, host, mark = both("grid_round_trips_and_rearm")
    expected, actual = model.report(mark=mark), host.session.report(mark=mark)

    def last(rows, kind):
        return next(r for r in reversed(rows) if r["kind"] == kind)

    changes = (
        lambda r: r.update(quote_cash="1"),
        lambda r: r["equity_curve"].pop(),
        lambda r: r["trace"].remove(last(r["trace"], "submit")),
        lambda r: next(
            t for t in r["trace"] if t["kind"] == "execution" and t["event"]["trade_id"]
        )["event"].update(price="1"),
        lambda r: r["basket"]["slots"]["2"].update(paused="outside_upper"),
        lambda r: r["history"].update(fills=99),
    )
    for change in changes:
        changed = json.loads(json.dumps(actual))
        change(changed)
        assert not compare_spot_execution_reports(expected, changed).matches


# Restart ------------------------------------------------------------------


@pytest.mark.parametrize("stored", [True, False], ids=["after_write", "before_write"])
@pytest.mark.parametrize("name", ["dca_additions_then_stop", "grid_round_trips_and_rearm"])
def test_a_restart_at_every_record_changes_nothing_and_sends_nothing_twice(name, stored):
    model, reference, mark = both(name)
    build, candles = CASES[name][0], candles_of(name)
    total = len(reference.records)
    assert total > 30
    for crash_at in range(1, total + 1):
        inputs = build(mode="binance_spot_testnet")
        host = Host(inputs, ScriptedVenue(inputs), sink=lambda record: write(record))

        def write(record, host=host, crash_at=crash_at):
            crash = host.restarts == 0 and len(host.records) + 1 == crash_at
            if stored or not crash:
                host.records.append(record)
            if crash:
                raise Crash

        host.run(candles)
        assert host.restarts == 1, crash_at
        assert_same(model, host.session, mark)
        assert host.venue.placed == reference.venue.placed, crash_at
        assert host.venue.cash == reference.venue.cash
        assert host.venue.open_orders() == reference.venue.open_orders()


# Failures -----------------------------------------------------------------


def settle(host):
    for _ in range(4):
        host.session.poll()


@pytest.mark.parametrize(
    "method,when",
    [("apply", "before"), ("apply", "after"), ("poll", "before"), ("reconcile", "before")],
)
@pytest.mark.parametrize("name", ["dca_additions_then_target", "grid_stop"])
def test_one_failure_at_any_call_ends_with_the_same_inventory_and_no_order_left(name, method, when):
    build, candles = CASES[name][0], candles_of(name)

    def finished(faults):
        inputs = build(mode="binance_spot_testnet")
        host = Host(inputs)
        host.venue.faults = faults
        host.run(candles)
        settle(host)
        host.session.command({"command_id": "end", "action": "stop_and_flatten"})
        for _ in range(2):  # A failure may leave the closing order to the second one.
            host.venue.trade(len(candles), [0, *[candles[-1][4]] * 4, "1000"], host.session.poll)
            settle(host)
        return host

    reference = finished({})
    assert reference.venue.calls[method] > 4
    for call in range(1, reference.venue.calls[method] + 1):
        host = finished({method: {call: when}})
        state = host.session.state
        assert not state.reconciliation_required, call
        assert host.venue.open_orders() == [], call
        assert all(order.terminal_reconciled for order in state.orders.values())
        assert state.account.net_base == host.venue.base == reference.venue.base == 0
        assert state.account.quote_cash == host.venue.cash == reference.venue.cash
        assert max(host.venue.placed.values()) == 1
