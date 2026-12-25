"""Journaled sessions: each record is one deterministic step from state to state.

A live session and a restore run the same steps, so a journal needs only the input of a
step, the rows it produced and the hash of the state it led to.
"""

from decimal import Decimal

import numpy as np

from koval.engine.history_window import DEFAULT_HISTORY_BARS
from koval.engine.spot_numbers import decimal_text, exact, number
from koval.exchanges.base import timeframe_ms
from koval.strategy.block_assembler import assemble_from_graph
from koval.strategy.graph.execution_capabilities import graph_execution_capabilities

from .execution import advance_spot
from .models import (
    SpotBindingV1,
    SpotObservationV1,
    SpotRecipeV1,
    json_copy,
    spot_content_hash,
)
from .retention import totals, trace_since
from .state import (
    create_spot_session,
    export_spot_state,
    read_spot_state,
    restore_spot_state,
    spot_account_view,
    spot_execution_report,
    spot_state_sha256,
)

CHECKPOINT_CANDLES = 50
JOURNAL_V1 = "koval_spot_paper_journal_v1"


def _observation(state, facts):
    return advance_spot(state, facts).state


def next_candle(state, facts):
    """Put a closed candle into the history window."""
    values = [number(value) for value in facts["candle"]]
    candidate = state.model_copy(deep=True)
    candidate.last_candle = values
    candidate.history = (candidate.history + [values])[-DEFAULT_HISTORY_BARS:]
    return candidate


@exact
def candle_processed(state, facts):
    """Keep the strategy state and one equity point of the candle."""
    candidate = state.model_copy(deep=True)
    candidate.graph_state = facts["graph_state"]
    timestamp, *_, close, _ = candidate.last_candle
    net_equity = spot_account_view(candidate, close)["net_equity"]
    if net_equity is not None:
        equity = Decimal(net_equity)
        peak = candidate.peak_equity = max(candidate.peak_equity, equity)
        candidate.maximum_drawdown = max(candidate.maximum_drawdown, (peak - equity) / peak)
        candidate.equity_curve.append(
            {
                "timestamp_ms": int(timestamp) + timeframe_ms(candidate.binding.timeframe),
                "net_equity": decimal_text(equity),
                "inventory": decimal_text(candidate.account.net_base),
            }
        )
    candidate.bar_in_progress = False
    return candidate


def _checkpoint(state, facts):
    return state


JOURNALS = {}  # Journal version -> steps, filled by the sessions.
OBSERVED = (
    "price",
    "closed_bar",
    "executions",
    "command",
    "reconciliation",
    "fee_valuation",
    "unknown_outcome",
)
STEPS = {"checkpoint": _checkpoint, **dict.fromkeys(OBSERVED, _observation)}


def _signed(record):
    return {**record, "sha256": spot_content_hash(record)}


def _verified(record, state, version):
    unsigned = {key: value for key, value in record.items() if key != "sha256"}
    if (
        record.get("version") != version
        or record.get("session_id") != state.binding.session_id
        or record.get("sequence") != state.journal_sequence + 1
        or record.get("previous_sha256") != state.journal_sha256
        or spot_content_hash(unsigned) != record.get("sha256")
    ):
        raise ValueError("incomplete or conflicting journal suffix")
    return record


def _advanced(state, record):
    state.journal_sequence, state.journal_sha256 = record["sequence"], record["sha256"]
    return state


def replay(state, records, steps, version):
    """Repeat committed steps and require the recorded result of each one."""
    for record in records:
        kind = _verified(record, state, version)["kind"]
        if kind == "observation_failed":
            raise ValueError("journal ends with a failed observation and cannot be continued")
        if kind not in steps:
            raise ValueError("incomplete or conflicting journal suffix")
        before = totals(state).trace
        after = steps[kind](state, record.get("observation", record.get("input")))
        if kind == "checkpoint":
            recorded = record["state"]["sha256"]
            after = after.model_copy(deep=True)
        else:
            recorded = record["state_sha256"]
        if spot_state_sha256(after) != recorded or (
            trace_since(after, before) != record["records"]
        ):
            raise ValueError("journal replay differs from the recorded state")
        state = _advanced(after, record)
    return state


def checkpoint_state(document, version, expected_binding=None):
    """Open an exported state, or a journal checkpoint together with its place in the journal."""

    def opened(value):
        if expected_binding is None:
            return read_spot_state(value)
        return restore_spot_state(value, expected_binding=expected_binding)

    if document.get("kind") != "checkpoint":
        return opened(document)
    state = opened(document["state"])
    return _advanced(state, _verified(document, state, version))


class JournaledSession:
    """Graph, state and write-ahead journal shared by the paper and venue sessions."""

    mode: str
    journal: str
    steps: dict

    def __init_subclass__(cls):
        JOURNALS[cls.journal] = cls.steps

    def __init__(self, binding, graph, instrument, policy, *, on_record):
        binding = SpotBindingV1.model_validate(binding)
        required = graph_execution_capabilities(graph)
        if (
            binding.mode != self.mode
            or "spot_multi_order_v1" not in required
            or required - set(self.capabilities().features)
        ):
            raise ValueError(f"unsupported Spot {self.mode} execution capabilities/mode")
        if binding.graph_sha256 != spot_content_hash(graph) or not callable(on_record):
            raise ValueError("graph binding and synchronous on_record required")
        self._strategy = assemble_from_graph(graph)
        recipes = [b for b in graph["blocks"] if b["type"] in {"exec.spot_dca", "exec.spot_grid"}]
        if len(recipes) != 1:
            raise ValueError("exactly one Spot recipe required")
        recipe = SpotRecipeV1(
            kind=recipes[0]["type"].removeprefix("exec.spot_"), params=recipes[0]["params"]
        )
        self._state = create_spot_session(binding, recipe, instrument, policy)
        self._sink = on_record
        self._failed = False
        self._timestamp = 0
        self._fresh = True
        self._strategy.config = {"symbol": binding.symbol, "timeframe": binding.timeframe}

    @property
    def state(self):
        detached = self._state.model_copy(deep=True)
        for name in ("trace", "equity_curve", "quarantine", "commands", "valuations"):
            detached.__dict__[name] = json_copy(getattr(detached, name))
        return detached

    def _usable(self):
        if self._failed:
            raise RuntimeError("Spot storage failed; restore a fresh session")

    def _append(self, candidate, kind, **content):
        record = _signed(
            {
                "version": self.journal,
                "session_id": candidate.binding.session_id,
                "sequence": self._state.journal_sequence + 1,
                "previous_sha256": self._state.journal_sha256,
                "timestamp_ms": self._timestamp,
                "kind": kind,
                **content,
            }
        )
        self._fresh = False
        try:
            self._sink(json_copy(record))
        except Exception:
            self._failed = True
            raise
        self._state = _advanced(candidate, record)

    def _checkpoint(self):
        document = export_spot_state(self._state)
        self._append(
            self._state.model_copy(deep=True),
            "checkpoint",
            records=[],
            state_sha256=document["sha256"],
            state=document,
        )

    def _step(self, kind, facts):
        """Compute one step, store it, and only then adopt its state."""
        self._usable()
        if self._state.journal_sequence == 0:
            self._checkpoint()
        name = "observation" if kind in OBSERVED else "input"
        before = totals(self._state).trace
        try:
            candidate = self.steps[kind](self._state, facts)
        except Exception as exc:
            digest = spot_state_sha256(self._state)
            self._append(
                self._state.model_copy(deep=True),
                "observation_failed",
                **{name: facts},
                error=str(exc),
                records=[],
                state_sha256=digest,
            )
            self._failed = True
            raise
        self._append(
            candidate,
            kind,
            **{name: facts},
            records=trace_since(candidate, before),
            state_sha256=spot_state_sha256(candidate),
        )

    def _observation(self, kind, payload):
        sequence = self._state.observation_sequence + 1
        return SpotObservationV1(
            observation_id=f"{self.target}-o{sequence}",
            sequence=sequence,
            timestamp_ms=self._timestamp,
            kind=kind,
            payload=payload,
        ).model_dump(mode="json")

    def _observe(self, kind, payload):
        self._step(kind, self._observation(kind, payload))

    def _next_values(self, candle):
        """Validate a candle against the last one; ``None`` means an exact repetition."""
        if len(candle) != 6 or isinstance(candle[0], bool):
            raise ValueError("Spot candle must have six OHLCV values")
        values = [number(x) for x in candle]
        timestamp, opening, high, low, close, volume = values
        interval = timeframe_ms(self._state.binding.timeframe)
        if (
            timestamp < 0
            or timestamp != int(timestamp)
            or int(timestamp) % interval
            or min(opening, high, low, close) <= 0
            or volume < 0
            or not low <= min(opening, close) <= max(opening, close) <= high
        ):
            raise ValueError("invalid Spot OHLCV candle")
        if self._state.last_candle is not None:
            if timestamp == self._state.last_candle[0]:
                if values == self._state.last_candle:
                    return None
                raise ValueError("conflicting reconnect candle")
            if timestamp != self._state.last_candle[0] + interval:
                raise ValueError("Spot candle gap or out-of-order input")
        b, rules = self._state.binding, self._state.instrument
        if b.evaluation_end_ms is not None and timestamp >= b.evaluation_end_ms:
            raise ValueError("candle outside evaluation interval")
        if (
            rules.status == "historical"
            and not rules.effective_from_ms <= timestamp <= rules.effective_to_ms
        ):
            raise ValueError("historical instrument evidence does not cover candle")
        return values

    @exact
    def _decision(self, state):
        """Evaluate the graph on the last candle; returns the closed-bar payload."""
        timestamp, opening, high, low, close, volume = state.last_candle
        interval = timeframe_ms(state.binding.timeframe)
        s = self._strategy
        s.timestamp_ms = int(timestamp)
        s.decision_timestamp_ms = int(timestamp) + interval
        s.bar_index = state.bar_index
        s.open, s.high, s.low, s.close, s.volume = map(float, (opening, high, low, close, volume))
        data = np.array([row.floats for row in state.history])
        s.opens, s.highs, s.lows, s.closes, s.volumes = (data[:, i] for i in range(1, 6))
        s.account_value = float(state.account.quote_cash + state.account.net_base * close)
        s.position_size = float(state.account.net_base)
        s.position_direction = "long" if s.position_size else None
        s.spot_runtime = spot_account_view(state, close)
        s.on_bar()
        request = s.get_spot_recipe_request()
        start_ms = state.binding.evaluation_start_ms
        return {
            "bar_index": state.bar_index,
            "close": decimal_text(close),
            "start": bool(
                request and request.start and (start_ms is None or timestamp >= start_ms)
            ),
            "stop_hold": bool(request and request.stop_hold),
            "stop_flatten": bool(request and request.stop_flatten),
            "decision_timestamp_ms": int(timestamp) + interval,
        }

    def _checkpoint_after(self, candles):
        if candles % CHECKPOINT_CANDLES == 0:
            self._checkpoint()

    def report(self, *, mark):
        return spot_execution_report(self._state, mark=mark)

    def export_state(self):
        return export_spot_state(self._state)

    def _restored(self, document, journal_suffix):
        if not self._fresh or self._failed:
            raise ValueError(f"restore requires a fresh {self.mode} session")
        state = checkpoint_state(document, self.journal, self._state.binding)
        return replay(state, journal_suffix, self.steps, self.journal)

    def _adopt(self, state):
        if state.graph_state:
            self._strategy.restore_graph_state(state.graph_state)
        self._state = state
        self._timestamp = int(state.last_candle[0]) if state.last_candle else 0
        self._fresh = False


def read_spot_journal(records):
    """The state after the last record, for reports. Needs a v2 checkpoint or any v1 record."""
    records = list(records)
    if records and records[-1].get("version") == JOURNAL_V1:
        return read_spot_state(records[-1]["state"])
    if records and records[-1].get("kind") == "observation_failed":
        records.pop()  # It changed nothing.
    start = max((i for i, r in enumerate(records) if r.get("kind") == "checkpoint"), default=None)
    if start is None:
        raise ValueError("a Spot journal is read from a checkpoint record")
    version = records[start].get("version")
    if version not in JOURNALS:
        raise ValueError("unsupported Spot journal version")
    state = checkpoint_state(records[start], version)
    return replay(state, records[start + 1 :], JOURNALS[version], version)
