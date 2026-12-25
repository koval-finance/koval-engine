"""Time and size budgets of a long session: 1000 candles, a Grid of 20 slots."""

import json
import statistics
import time

import pytest

from tests.engine.spot_multi_market import feed, grid_inputs, paper, wave

pytestmark = pytest.mark.slow


def test_a_1000_candle_grid_of_20_slots_stays_within_its_budgets():
    lines, executed, seconds = [], set(), []

    def write(record):
        lines.append(json.dumps(record))
        if record["kind"] == "liquidity_allocation":
            executed.add(record["timestamp_ms"])

    running = paper(grid_inputs(20), write)
    *candles, last = wave(1000, start="115.4")
    for candle in candles:
        started = time.perf_counter()
        running.on_candle(candle)
        seconds.append(time.perf_counter() - started)
    assert len(running.state.controller.slots) == 20
    assert len(executed) >= 500

    assert seconds[-1] <= 0.5
    assert sum(map(len, lines)) <= 50_000_000
    # Medians over neighbours keep one scheduler pause from deciding the result.
    assert statistics.median(seconds[-49:]) <= 2 * statistics.median(seconds[75:125])

    records = [json.loads(line) for line in lines]
    start = max(i for i, record in enumerate(records) if record["kind"] == "checkpoint")
    restored = paper(grid_inputs(20))
    started = time.perf_counter()
    restored.restore_state(records[start], journal_suffix=records[start + 1 :])
    assert time.perf_counter() - started <= 30
    assert len(records) - start > 400  # 49 candles after the last full state.
    assert restored.export_state() == running.export_state()
    assert feed(restored, [last]).export_state() == feed(running, [last]).export_state()
