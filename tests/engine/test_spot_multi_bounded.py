"""A session keeps what later decisions need; everything older leaves as counters."""

import json
import random
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest

from tests.engine.spot_multi_host import HistoricalHost
from tests.engine.spot_multi_market import dca_inputs, feed, grid_inputs, paper, wave
from tests.engine.test_spot_multi_contract import api, event, order, session
from tests.engine.test_spot_multi_dca import observe
from tests.engine.test_spot_multi_paper import activate, candle
from tests.engine.test_spot_multi_paper import paper as control

V1 = Path(__file__).parent / "data" / "spot_multi_v1.json"
WINDOW = 200


def size(value):
    return len(json.dumps(value))


def submitted(records):
    """Every intent a journal contains, in order of admission."""
    return [
        row["intent"]
        for record in records
        for row in record.get("records", ())
        if row["kind"] == "submit"
    ]


@pytest.fixture(scope="module")
def long_grid():
    """One bounded paper session and one complete historical host on 260 candles."""
    records, host_records = [], []
    candles = wave(260)
    paper_session = feed(paper(grid_inputs(4), records.append), candles)
    host = feed(HistoricalHost(*grid_inputs(4, mode="historical")), candles)
    host._sink = host_records.append
    return paper_session, records, host, candles


def test_exported_state_stops_growing_after_the_retained_window():
    running = paper(grid_inputs(20, session="growth"))
    candles = wave(460)
    feed(running, candles[:230])
    early = size(running.export_state())
    feed(running, candles[230:])
    assert running.state.order_sequence > 2 * len(running.state.orders)
    # History is a fixed 1000-candle window that is still filling here.
    late = running.export_state()
    history = size(late["state"]["history"][230:])
    assert size(late) - history < early * 1.15


def test_old_closed_orders_leave_and_open_or_latest_ones_stay(long_grid):
    state = long_grid[0].state
    oldest = state.bar_index - WINDOW
    assert len(state.orders) < state.order_sequence
    latest = {}
    for row in state.orders.values():
        latest[row.intent.slot_id, row.intent.purpose] = row.intent.client_order_id
    for key, row in state.orders.items():
        assert (
            not row.terminal_reconciled
            or row.closed_bar >= oldest
            or latest[row.intent.slot_id, row.intent.purpose] == key
        )
    assert {slot for slot, _ in latest} == set(state.controller.slots)


def test_bounded_and_complete_history_give_the_same_orders_and_account(long_grid):
    bounded, records, host, _ = long_grid
    intents = submitted(records)
    assert [i["client_order_id"] for i in intents] == list(host.state.orders)
    assert intents == [o.intent.model_dump(mode="json") for o in host.state.orders.values()]
    expected, actual = host.report(mark="100"), bounded.report(mark="100")
    actual["binding"]["mode"] = "historical"
    for left, right in ((expected, actual), (actual, expected)):
        left.pop("fills", None)
        result = api().compare_spot_execution_reports(left, right)
        assert result.matches, result.differences[:5]


def test_comparison_still_sees_a_difference_that_only_the_complete_report_can_show(long_grid):
    bounded, _, host, _ = long_grid
    actual = bounded.report(mark="100")
    actual["binding"]["mode"] = "historical"
    compare = api().compare_spot_execution_reports
    for change in (
        lambda r: r["history"].update(orders=r["history"]["orders"] + 1),
        lambda r: r["trace"].pop(),
        lambda r: r["equity_curve"][-1].update(net_equity="1"),
        lambda r: r["orders"].pop(list(r["orders"])[-1]),
        lambda r: r["orders"][list(r["orders"])[-1]].update(status="expired"),
    ):
        changed = deepcopy(actual)
        change(changed)
        # The expected side may be partial, so only the actual side is changed.
        assert not compare(host.report(mark="100"), changed).matches


def test_report_counts_what_left_the_state(long_grid):
    bounded, records, host, _ = long_grid
    history = bounded.report(mark="100")["history"]
    fills = [e for e in host.state.events.values() if e.quantity]
    assert history["complete"] is False
    assert history["first_bar"] == bounded.state.bar_index - WINDOW
    assert history["orders"] == len(host.state.orders)
    assert history["fills"] == len(fills)
    assert history["equity_points"] == 260
    assert history["trace_rows"] == sum(len(r["records"]) for r in records)
    assert history["filled_orders"]["grid_sell"] == sum(
        e.purpose == "grid_sell" and e.status == "filled" for e in fills
    )
    assert host.report(mark="100")["history"]["complete"] is True


def replayed(state, observation):
    return api().advance_spot(state, observation).state


def bar(index, close="11", **extra):
    return {"bar_index": index, "close": close, "start": False, **extra}


def closed_bars(state, count):
    seen = []
    for index in range(count):
        observation = api().SpotObservationV1(
            observation_id=f"o{index + 1}",
            sequence=index + 1,
            timestamp_ms=index,
            kind="closed_bar",
            payload=bar(index),
        )
        state = replayed(state, observation)
        seen.append(observation)
    return state, seen


def test_observation_of_the_last_200_candles_is_a_duplicate_or_a_conflict_and_older_is_stale():
    state, seen = closed_bars(session(), 260)
    state = api().restore_spot_state(api().export_spot_state(state), expected_binding=state.binding)
    for recent in (seen[-1], seen[-WINDOW]):
        assert replayed(state, recent) == state
        with pytest.raises(ValueError, match="conflicting observation"):
            replayed(state, recent.model_copy(update={"timestamp_ms": 10**9}))
    with pytest.raises(ValueError, match="stale"):
        replayed(state, seen[10])


def traded(state, name, bars, **changes):
    """One filled and reconciled bid, then closed candles."""
    state = api().submit_spot_order(state, order(state, name))
    fill = event(
        state, name, qty="10", price="10", status="filled", seq=state.event_sequence + 1
    ).model_copy(update=changes)
    state = observe(state, "executions", {"events": [fill.model_dump(mode="json")]})
    facts = api().paper_reconciliation(state).model_dump(mode="json")
    state = observe(state, "reconciliation", facts)
    for _ in range(bars):
        state = observe(state, "closed_bar", bar(state.bar_index + 1))
    return state, fill


def test_execution_of_the_last_200_candles_is_neutral_or_a_conflict_and_older_is_stale():
    state, old = traded(session(), "first", 230)
    state, recent = traded(state, "second", 20)
    state = api().restore_spot_state(api().export_spot_state(state), expected_binding=state.binding)
    assert old.event_id not in state.events
    assert api().apply_spot_event(state, recent) == state
    with pytest.raises(ValueError, match="conflicting"):
        api().apply_spot_event(state, recent.model_copy(update={"timestamp_ms": 10**9}))
    for late in (old, old.model_copy(update={"event_id": "renamed"})):
        with pytest.raises(ValueError, match="stale"):
            api().apply_spot_event(state, late)
    assert state.account.net_base == 20


def test_trade_of_a_still_open_order_is_never_counted_again():
    state = api().submit_spot_order(session(), order(session(), "bid"))
    part = event(state, "bid", qty="1", price="10", status="partial")
    state = observe(state, "executions", {"events": [part.model_dump(mode="json")]})
    for index in range(230):
        state = observe(state, "closed_bar", bar(index))
    assert part.event_id not in state.events
    again = event(state, "bid", qty="1", price="10", status="partial", seq=2).model_copy(
        update={"trade_id": part.trade_id}
    )
    with pytest.raises(ValueError, match="trade ID"):
        api().apply_spot_event(state, again)


def test_shared_history_cannot_be_changed_through_a_copy():
    running = control()
    activate(running)
    before = running.export_state()
    copied = running.state
    copied.trace[0]["kind"] = "foreign"
    copied.commands["x"] = {}
    copied.account.quote_cash = Decimal(1)
    next(iter(copied.controller.slots.values()))["paused"] = "foreign"
    with pytest.raises(ValueError, match="frozen"):
        next(iter(copied.orders.values())).status = "filled"
    assert running.export_state() == before


# Journal ------------------------------------------------------------------


def test_v2_records_carry_observation_produced_rows_and_the_resulting_hash():
    records = []
    running = control()
    running._sink = records.append
    activate(running)
    assert {r["version"] for r in records} == {"koval_spot_paper_journal_v2"}
    assert [r["sequence"] for r in records] == list(range(1, len(records) + 1))
    first, *rest = records
    assert first["kind"] == "checkpoint"
    assert first["state"]["version"] == "koval_spot_session_state_v2"
    assert all("state" not in r for r in rest)
    decision = next(r for r in rest if r["kind"] == "closed_bar" and r["records"])
    assert decision["observation"]["payload"]["start"] is True
    assert [row["kind"] for row in decision["records"]] == ["submit", "submit"]
    assert all(len(r["state_sha256"]) == 64 for r in records)


def test_a_full_state_is_written_at_the_start_every_50_candles_and_at_the_end():
    records = []
    running = control()
    running._sink = records.append
    feed(running, [candle(i, 10) for i in range(120)])
    running.finish()
    checkpoints = [r for r in records if r["kind"] == "checkpoint"]
    assert [r["state"]["state"]["bar_index"] for r in checkpoints] == [-1, 49, 99, 119]
    assert records[-1]["kind"] == "checkpoint"
    assert records[-1]["state"]["state"]["finished"] is True


@pytest.mark.parametrize("inputs", [grid_inputs, dca_inputs])
def test_checkpoint_and_later_records_restore_the_same_state(inputs):
    records = []
    original = feed(paper(inputs(), records.append), wave(120, low="100"))
    start = max(i for i, r in enumerate(records) if r["kind"] == "checkpoint")
    early = next(i for i, r in enumerate(records) if r["kind"] == "checkpoint")
    for document, suffix in (
        (records[start], records[start + 1 :]),
        (records[start]["state"], records[start:]),
        (records[early], records[early + 1 :]),
        (original.export_state(), ()),
    ):
        restored = paper(inputs())
        restored.restore_state(json.loads(json.dumps(document)), journal_suffix=suffix)
        assert restored.export_state() == original.export_state()
        assert restored.report(mark="100") == original.report(mark="100")
    later = [[c[0] + 120 * 60000, *c[1:]] for c in wave(20, start=str(wave(120, low="100")[-1][4]))]
    feed(original, later)
    feed(restored, later)
    assert restored.export_state() == original.export_state()


def test_restored_session_continues_past_the_window_with_the_same_state(long_grid):
    bounded, _, _, candles = long_grid
    restored = paper(grid_inputs(4))
    restored.restore_state(bounded.export_state())
    assert restored.export_state() == bounded.export_state()
    assert restored.report(mark="100") == bounded.report(mark="100")


def test_changed_missing_foreign_and_interrupted_journals_are_refused():
    records = []
    running = control()
    running._sink = records.append
    activate(running)
    running.on_candle(candle(2, 10))

    def restore(document, suffix):
        control().restore_state(document, journal_suffix=suffix)

    start, rest = records[0], records[1:]
    restore(start, rest)
    changed = deepcopy(rest)
    changed[3]["records"].append({"kind": "foreign"})
    resigned = deepcopy(rest)
    last = resigned[-1]
    last["state_sha256"] = "0" * 64
    last["sha256"] = api().spot_content_hash({k: v for k, v in last.items() if k != "sha256"})
    old_version = deepcopy(rest)
    old_version[0]["version"] = "koval_spot_paper_journal_v1"
    for suffix, reason in (
        (changed, "incomplete or conflicting"),
        (rest[:5] + rest[6:], "incomplete or conflicting"),
        (rest[1:], "incomplete or conflicting"),
        (old_version, "incomplete or conflicting"),
        (resigned, "replay"),
        (rest[:-1], "incomplete candle"),
    ):
        with pytest.raises(ValueError, match=reason):
            restore(start, suffix)
    tampered = deepcopy(start)
    tampered["state"]["state"]["account"]["quote_cash"] = "1000000"
    with pytest.raises(ValueError, match="integrity"):
        restore(tampered, rest)


def test_changed_retained_history_is_refused(long_grid):
    document = json.loads(json.dumps(long_grid[0].export_state()))
    past = document["state"]["past"]
    index = next(i for i, text in enumerate(past) if '"filled"' in text)
    past[index] = past[index].replace('"filled"', '"expired"', 1)
    with pytest.raises(ValueError, match="integrity"):
        paper(grid_inputs(4)).restore_state(document)


def test_a_failed_observation_is_kept_for_investigation_and_cannot_be_continued():
    records = []
    running = control()
    running._sink = records.append
    activate(running)
    with pytest.raises(ValueError, match="terminal command"):
        running.command({"command_id": "x", "action": "unknown"})
    assert records[-1]["kind"] == "observation_failed"
    assert records[-1]["observation"]["payload"]["action"] == "unknown"
    assert "terminal command" in records[-1]["error"]
    with pytest.raises(RuntimeError, match="fresh"):
        running.on_candle(candle(2, 10))
    with pytest.raises(ValueError, match="failed observation"):
        control().restore_state(records[0], journal_suffix=records[1:])


def test_v1_state_and_records_are_readable_for_reports_and_cannot_be_continued():
    old = json.loads(V1.read_text())
    spot = api()
    for state in (
        spot.read_spot_state(old["document"]),
        spot.read_spot_journal([old["last_record"]]),
    ):
        report = spot.spot_execution_report(state, mark="11")
        for key in old["report"].keys() - {"orders", "lots"}:
            assert report[key] == old["report"][key], key
        for key, row in old["report"]["orders"].items():
            assert row.items() <= report["orders"][key].items()
    with pytest.raises(ValueError, match="v1.*report"):
        spot.restore_spot_state(
            old["document"], expected_binding=old["document"]["state"]["binding"]
        )
    changed = deepcopy(old["document"])
    changed["state"]["account"]["quote_cash"] = "9"
    with pytest.raises(ValueError, match="integrity"):
        spot.read_spot_state(changed)


def test_journal_can_be_read_for_a_report_without_a_session():
    records = []
    running = feed(paper(grid_inputs(4, session="read"), records.append), wave(70))
    start = max(i for i, r in enumerate(records) if r["kind"] == "checkpoint")
    for rows in (records, records[start:]):
        state = api().read_spot_journal(rows)
        assert api().spot_execution_report(state, mark="100") == running.report(mark="100")
    with pytest.raises(ValueError, match="checkpoint"):
        api().read_spot_journal(records[1:start])


# Hosts of released adapters -----------------------------------------------


def test_released_host_keeps_complete_results_while_its_documents_stay_bounded(long_grid):
    _, _, host, candles = long_grid
    state = host.state
    fills = host.report(mark="100")["fills"]
    assert len(state.equity_curve) == len(candles)
    assert len(state.orders) == state.order_sequence
    assert len(state.events) == state.event_sequence
    cash = Decimal(20000)
    for fill in fills:
        fee = sum(Decimal(row["quantity"]) for row in fill["fees"])
        value = Decimal(fill["quote_notional"])
        cash += value - fee if fill["side"] == "sell" else -value - fee
    assert cash == state.account.quote_cash
    document = api().export_spot_state(host._state)
    bounded = api().restore_spot_state(document, expected_binding=state.binding)
    assert len(bounded.orders) < len(state.orders)
    assert api().export_spot_state(bounded) == document


def test_released_host_restores_from_its_own_full_state_records():
    inputs = grid_inputs(4, mode="historical")
    records = []
    host = HistoricalHost(*inputs, on_record=records.append)
    candles = wave(40)
    feed(host, candles[:20])
    checkpoint = api().export_spot_state(host._state)
    count = len(records)
    feed(host, candles[20:])
    restored = HistoricalHost(*inputs).restore(
        json.loads(json.dumps(checkpoint)), json.loads(json.dumps(records[count:]))
    )
    assert api().export_spot_state(restored._state) == api().export_spot_state(host._state)
    assert restored.report(mark="100") == host.report(mark="100")


# Cycles longer than the window ----------------------------------------------


def path(*legs):
    """Candles through closing prices; an integer repeats the last price that many times."""
    closes = []
    for leg in legs:
        closes += [closes[-1]] * leg if isinstance(leg, int) else [leg]
    rows, last = [], closes[0]
    for index, close in enumerate(closes):
        prices = Decimal(last), Decimal(close)
        rows.append([index * 60000, last, str(max(prices)), str(min(prices)), close, "1000"])
        last = close
    return rows


@pytest.mark.parametrize(
    "inputs,legs,expected",
    [
        # Base and one addition, 230 quiet candles, the second addition, target, next cycle.
        (
            dca_inputs,
            ("100", "101", "101", "97", 230, "94", 230, "105", "106", "107", "108", "120"),
            {"base": 2, "addition": 2, "target": 2},
        ),
        # A stop after every ladder order left the window.
        (
            dca_inputs,
            ("100", "101", "101", "97", "94", 230, "70", "71", "72", "73"),
            {"base": 1, "addition": 2, "flatten": 1},
        ),
        # A slot that sleeps for 230 candles between two round trips.
        (
            lambda **k: grid_inputs(4, lower_price="80", upper_price="120", **k),
            ("104", "105", "99", "111", "111", 230, "99", "111", "111", 230, "79", "91", "91"),
            {"grid_buy": 5, "grid_sell": 3},
        ),
    ],
    ids=["dca_target", "dca_stop", "grid"],
)
def test_a_cycle_longer_than_the_window_decides_as_with_complete_history(inputs, legs, expected):
    records = []
    bounded = feed(paper(inputs(), records.append), path(*legs))
    host = feed(HistoricalHost(*inputs(mode="historical")), path(*legs))
    assert bounded.state.filled_orders == expected
    assert submitted(records) == [
        o.intent.model_dump(mode="json") for o in host.state.orders.values()
    ]
    assert bounded.state.account == host.state.account.model_copy(
        update={"lots": bounded.state.account.lots}
    )
    result = api().compare_spot_execution_reports(
        {**host.report(mark="100"), "binding": {}, "fills": []},
        {**bounded.report(mark="100"), "fills": []},
    )
    assert result.matches, result.differences[:5]


@pytest.mark.parametrize("seed", [3, 11])
def test_every_state_of_a_long_dca_session_can_be_opened_again(seed):
    """Both markets left a lot cost of -1E-254 after a basket was sold."""
    rng, price = random.Random(seed), 100.0
    session = paper(dca_inputs(stop_loss_pct="9", take_profit_pct="1"))
    for index in range(150):
        opening = price
        price = max(88.0, min(114.0, opening * (1 + rng.gauss(0, 0.012))))
        high, low = max(opening, price) * 1.003, min(opening, price) * 0.997
        row = [f"{value:.2f}" for value in (opening, high, low, price)]
        price = float(row[-1])
        session.on_candle([index * 60_000, *row, rng.choice(["1000", "0.7"])])
        api().read_spot_state(session.export_state())
    assert session.state.controller.cycle >= 3
