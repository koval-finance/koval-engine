"""A Grid start that cannot work is a recorded refusal; the next signal tries again."""

import pytest

from tests.engine.test_spot_multi_contract import api, session
from tests.engine.test_spot_multi_dca import closed, find
from tests.engine.test_spot_multi_paper import activate, candle, paper


@pytest.mark.parametrize(
    "close,params,reason",
    [
        ("12", {}, "grid_outside_range"),
        ("8.5", {}, "grid_outside_range"),
        ("9", {}, "grid_no_free_bid"),
        ("11", {"quantity_per_slot": "20"}, "grid_insufficient_cash"),
    ],
)
def test_impossible_start_is_recorded_and_leaves_the_grid_idle(close, params, reason):
    before = session(**params)
    transition = api().advance_spot(
        before,
        {
            "observation_id": "o1",
            "sequence": 1,
            "timestamp_ms": 1,
            "kind": "closed_bar",
            "payload": {"bar_index": 0, "close": close, "start": True},
        },
    )
    state = transition.state
    assert state.controller.phase == "idle"
    assert state.controller.cycle == 0
    assert state.controller.refusal_reason == reason
    assert state.orders == {}
    assert state.account == before.account
    assert transition.records == [{"kind": "refusal", "reason": reason, "mark": close}]


def test_next_start_signal_tries_again_and_clears_the_refusal():
    state = closed(session(), "12")
    state = closed(state, "12", index=1, start=False)
    assert state.controller.refusal_reason == "grid_outside_range"
    state = closed(state, "11", index=2)
    assert state.controller.phase == "active"
    assert state.controller.refusal_reason is None
    assert len(find(state, "grid_buy")) == 2


def test_paper_session_survives_a_start_outside_the_range():
    running = paper()
    running.on_candle(candle(0, 11))
    running.on_candle(candle(1, 12))
    assert running.report(mark="12")["basket"]["refusal_reason"] == "grid_outside_range"
    assert running.state.orders == {}
    running.on_candle(candle(2, 11))
    assert running.state.orders == {}  # A falling close gives no bullish start signal.
    running.on_candle(candle(3, "11", close="11"))
    fresh = paper()
    activate(fresh)
    assert fresh.state.controller.phase == "active"


def test_run_that_never_enters_the_range_ends_without_trades():
    running = paper()
    for index in range(5):
        running.on_candle(candle(index, 12 + index))
    running.finish(policy="stop_and_flatten")
    report = running.report(mark="16")
    assert report["quote_cash"] == "200"
    assert report["orders"] == {}
    assert report["basket"]["phase"] == "stopped_flat"
