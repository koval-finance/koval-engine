"""Continue a Spot Testnet strategy after a restart by replaying its own records.

The replay never asks the broker and never writes a record. It feeds the recorded
candles, fills and protection to a fresh engine at their recorded place, decides
again, and compares every decision with the recorded one. Only a journal that the
same strategy would have written again is continued.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict
from itertools import groupby

import numpy as np

from koval.engine.engine_events import EventType
from koval.engine.run_identity import content_sha256
from koval.engine.runtime_journal import verify_runtime_records

DIFFERENCE = "strategy state differs from the journal"

_EXECUTION_KINDS = {
    "order_intent",
    "order_ack",
    "fill",
    "trade",
    "spot_protection_intent",
    "spot_protection_ack",
    "spot_reconciliation",
    "spot_cancel_entry",
    "spot_cancel_all",
    "spot_halt",
    "spot_state",
}
# Consequences and evidence of the facts above; they carry nothing to replay.
_INFORMATIVE_KINDS = {
    "audit",
    "bar_conflict",
    "bar_duplicate",
    "bar_gap",
    "incident",
    "spot_restore",
}


def _same(left, right) -> bool:
    return content_sha256(left) == content_sha256(right)


class SpotReplay:
    """One pass over a session's records, then what its last candle still owes."""

    def __init__(self, engine, records: Iterable[dict]) -> None:
        self._engine = engine
        self._records = list(records)
        self._row: np.ndarray | None = None
        self._processed = True
        self._decided = False
        self._exit_checked = False
        self._acted = False
        # An entry decided without a recorded order: (intent, setup).
        self._entry = None
        # A trade whose accepted exit has no recorded result: (reason, timestamp).
        self._closed: tuple[str, int] | None = None

    def run(self, state: dict) -> None:
        """Rebuild and compare. A failure leaves this engine instance unusable."""
        spot = self._engine._spot
        emit, emit_owned = spot.emit, spot._emit_owned
        spot.emit, spot._emit_owned = lambda *_args, **_kwargs: None, None
        try:
            for record in self._verified(state["archive_checkpoint"]):
                self._apply(record["kind"], record["payload"], record)
            spot.adopt(state["execution"])
        except BaseException as exc:
            spot.persistence_failed = True
            spot._halt()
            if not isinstance(exc, Exception):
                raise
            raise ValueError(f"{DIFFERENCE}: {exc}") from exc
        finally:
            spot.emit, spot._emit_owned = emit, emit_owned

    def finish(self) -> None:
        """Evaluate or complete the last candle, once and on fresh evidence."""
        engine = self._engine
        if self._closed is not None:
            engine._complete_position_exit(*self._closed)
        if self._processed:
            return
        ts, close = int(self._row[0]), float(self._row[4])
        if not self._decided:
            engine._mark_bar(self._row)
            engine._begin_decision(ts)
            engine._step_strategy()
        if not self._exit_checked:
            engine._act_on_decision(ts, close)
        elif self._entry is not None and not engine._broker_entries_halted:
            engine._submit_spot_entry(*self._entry)
        engine._close_bar(self._row, "evaluation")

    # -- the journal itself ----------------------------------------------------------------
    def _verified(self, checkpoint: dict) -> list[dict]:
        engine = self._engine
        config = engine._config
        known = [] if config.history is None else np.asarray(config.history, float).tolist()
        kept, heads = [], {(checkpoint["session_id"], 0, None)}
        for segment, group in groupby(self._records, key=lambda record: record["session_id"]):
            records = list(group)
            if not segment.startswith(f"{engine._session_id}:segment:"):
                raise ValueError("a record belongs to another session")
            verify_runtime_records(records)
            heads.update((segment, r["sequence"], r["sha256"]) for r in records)
            # Every engine instance first records the warmup it was built with.
            warmup = [r for r in records if r["payload"].get("phase") == "warmup"]
            rows = [r["payload"]["ohlcv"] for r in warmup if r["kind"] == "bar_received"]
            whole = len(warmup) < len(records)
            if rows[: len(known)] != known[: len(rows)] or (whole and len(rows) < len(known)):
                raise ValueError("another warmup history")
            for row in rows[len(known) :]:
                self._receive(row, "warmup")
            kept += [r for r in records if r["payload"].get("phase") != "warmup"]
        head = (checkpoint["session_id"], checkpoint["sequence"], checkpoint["record_sha256"])
        if head not in heads:
            raise ValueError("the saved state is newer than the records")
        return kept

    def _receive(self, values, phase: str) -> None:
        engine = self._engine
        row = engine._validated_row(values)
        if phase == "warmup" and engine._window.ts and row[0] <= engine._window.ts[-1]:
            return
        engine._advance(engine._next_row(values), phase)
        engine._last_input = row.copy()
        engine._journal.accepted_bar = int(row[0])
        if phase == "evaluation":
            self._row, self._processed = row, False
            self._decided = self._exit_checked = self._acted = False

    # -- one record ------------------------------------------------------------------------
    def _apply(self, kind: str, payload: dict, record: dict) -> None:
        if kind == "bar_received":
            self._receive(payload["ohlcv"], payload["phase"])
        elif kind == "decision":
            self._decide(payload, record["record_id"])
        elif kind == "event":
            self._event(payload)
        elif kind == "decision_result":
            self._act(kind, payload)
        elif kind in {"position_exit_intent", "position_exit_result"}:
            self._position_exit(kind, payload)
        elif kind == "cashflow":
            self._engine._ledger_cursor = payload["sequence"]
        elif kind in {"account_snapshot", "bar_processed"}:
            self._act(kind, payload)
            if kind == "bar_processed":
                self._processed = True
                self._engine._journal.processed_bar = int(self._row[0])
        elif kind in _EXECUTION_KINDS:
            self._execution(kind, payload)
        elif kind not in _INFORMATIVE_KINDS:
            raise ValueError(f"unknown record {kind}")

    def _execution(self, kind: str, payload: dict) -> None:
        engine = self._engine
        if kind == "spot_protection_intent" and "replaces" in payload["metadata"]:
            self._act(kind, payload)
        if kind == "order_intent" and payload["role"] == "entry":
            self._entry_order(payload)
        engine._spot.apply_record(kind, payload)
        if kind == "trade":
            engine._close_spot_position(payload)
            if engine._position_exit_id is not None:
                self._closed = engine._exit_completion(payload)

    def _event(self, payload: dict) -> None:
        engine, event = self._engine, payload["event_type"]
        if event == EventType.TRADE_OPENED.value:
            engine._open_spot_position(engine._account.snapshot().open_position)
        elif event == EventType.FILTER_REJECTED.value:
            self._act(event, payload["payload"])
        elif event == EventType.ORDER_REJECTED.value:
            self._entry = None

    def _decide(self, payload: dict, record_id: str) -> None:
        engine = self._engine
        if self._processed or self._decided or payload["bar_timestamp_ms"] != int(self._row[0]):
            raise ValueError("a decision without its candle")
        engine._mark_bar(self._row)
        facts = engine._decision_facts(int(self._row[0]))
        if not _same(facts, payload):
            names = [name for name in facts if not _same(facts[name], payload.get(name))]
            raise ValueError(f"another decision context at {self._row[0]:.0f}: {names}")
        engine._decision_context = {**facts, "decision_id": record_id}
        engine._decision_id = record_id
        engine._step_strategy()
        self._decided, self._entry = True, None

    # -- what the strategy asked for -------------------------------------------------------
    def _act(self, kind: str, payload: dict) -> None:
        """Repeat the actions of the open decision up to the one that wrote this record."""
        engine = self._engine
        if not self._decided or self._acted:
            if kind in {"account_snapshot", "bar_processed"}:
                return
            raise ValueError(f"{kind} without a decision")
        if not self._exit_checked:
            self._exit_checked = True
            request = engine._position_exit_request() if engine._exits_on_signal else None
            if request is not None:
                if kind != "position_exit_intent":
                    raise ValueError("a position exit was not recorded")
                if not _same(engine._exit_intent(request), payload):
                    raise ValueError("another position exit")
                return
        if kind == "position_exit_intent":
            raise ValueError("a recorded position exit was not decided")
        self._acted = True
        if engine._broker_position() is not None:
            self._compare_stop(kind, payload)
        elif kind == "spot_protection_intent":
            raise ValueError("a moved stop without a position")
        elif kind not in {"account_snapshot", "bar_processed"}:
            self._compare_entry(kind, payload)

    def _compare_stop(self, kind: str, payload: dict) -> None:
        engine = self._engine
        stop = engine._moved_spot_stop()
        recorded = None
        if kind == "spot_protection_intent":
            recorded = (payload["stop_price"], payload["metadata"]["replaces"])
        elif kind not in {"account_snapshot", "bar_processed"}:
            raise ValueError(f"{kind} while a position is open")
        working = engine._spot.protection
        wanted = None if stop is None else (stop, working.stop_client_order_id)
        if wanted != recorded:
            raise ValueError(f"another stop: {recorded} is recorded, {wanted} follows")

    def _compare_entry(self, kind: str, payload: dict) -> None:
        engine, ts = self._engine, int(self._row[0])
        direction, setup = engine._decide_entry()
        if direction is not None and setup is None:
            if (kind, payload) != (EventType.FILTER_REJECTED.value, {"direction": direction}):
                raise ValueError("another entry filter result")
            return
        intent = None if setup is None else engine._entry_intent(setup, ts)
        result = engine._entry_result(intent, setup)
        if intent is not None and payload.get("outcome") == "no_entry":
            result = engine._deferred_entry_result()  # the host's hook had refused it
        if kind != "decision_result" or not _same(result, payload):
            raise ValueError("another entry decision")
        if payload["outcome"] == "entry":
            self._entry = intent, setup

    def _entry_order(self, payload: dict) -> None:
        if self._entry is None:
            raise ValueError("an entry order without its decision")
        wanted = asdict(self._entry[0])
        if not _same(wanted, {name: payload.get(name) for name in wanted}):
            raise ValueError("another entry order")
        self._entry = None

    def _position_exit(self, kind: str, payload: dict) -> None:
        engine = self._engine
        if kind == "position_exit_intent":
            self._act(kind, payload)
            engine._position_exit_count += 1
            engine._position_exit_id = payload["intent_id"]
            return
        if self._closed is None or not _same(
            payload,
            {"intent_id": engine._position_exit_id, "completion_reason": self._closed[0]},
        ):
            raise ValueError("another position exit result")
        self._closed = engine._position_exit_id = None
        engine._position_exit_bar = engine._bar_index
