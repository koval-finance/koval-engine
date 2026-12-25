"""Live paper and exchange-sandbox strategy engine.

Runs an assembled strategy against a broker and a closed-bar feed while keeping
account state, order journals, fills, protection, and domain callbacks aligned.
The module is host-framework agnostic and contains no production transport; an
injected Spot broker is explicit host-owned infrastructure.
"""

from __future__ import annotations

import datetime as _dt
import inspect
import math
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
from threading import RLock, get_ident
from types import CodeType, CoroutineType, FunctionType

import numpy as np

from koval._version import __version__
from koval.engine.account_ledger import AccountLedger
from koval.engine.account_state import PlatformAccountState
from koval.engine.backtest_engine import ExecutionCapabilities
from koval.engine.broker import (
    Broker,
    BrokerFill,
    BrokerOrderAck,
    BrokerOrderIntent,
    ProtectiveOrderIntent,
)
from koval.engine.client_order_id import make_client_order_id
from koval.engine.engine_events import EngineEvent, EventType
from koval.engine.execution_proxy import ExecutionProxyConfig
from koval.engine.fee_evidence import FeeScheduleEvidence
from koval.engine.funding import FundingSeries
from koval.engine.higher_timeframe import confirmed_higher_timeframe_bars
from koval.engine.history_window import DEFAULT_HISTORY_BARS
from koval.engine.instrument_risk import InstrumentSpecEvidence, MarkPriceSeries
from koval.engine.live_feed import LiveFeed, StopSignal
from koval.engine.market_identity import resolve_market_identity
from koval.engine.paper_broker import Fill, PaperBroker
from koval.engine.paper_profile import (
    PAPER_REALISTIC_VERSION,
    PaperExecutionProfile,
    resolve_paper_profile,
)
from koval.engine.run_boundaries import (
    RUNTIME_BOUNDARIES_CAPABILITY,
    resolve_runtime_boundaries,
)
from koval.engine.run_identity import (
    CandleStreamIdentity,
    _copy_native_data,
    _native_copy_projection,
    _NativeDataSnapshot,
    _source_function,
    _source_owned_methods,
    build_run_identity,
    content_sha256,
    execution_evidence_manifest,
)
from koval.engine.runtime_journal import _JOURNAL_ATTRIBUTES, _JOURNAL_WRITE, RuntimeJournal
from koval.engine.spot_account import SpotLedger, decimal_value, spot_decimal_context
from koval.engine.spot_archive_input import SpotArchiveInput, _RetainedArchiveSegments
from koval.engine.spot_contract import (
    SPOT_PRODUCTION,
    SPOT_TARGETS,
    SPOT_TESTNET,
    SpotIdentity,
    SpotReconciliation,
    validate_spot_selection,
)
from koval.engine.spot_control import SpotControls, SpotPhasePending
from koval.engine.spot_execution import SpotExecution, _declare_native_emitter
from koval.engine.spot_serialization import serialized_spot
from koval.exchanges.auth import safe_exception_message
from koval.exchanges.base import timeframe_ms
from koval.exchanges.execution_compatibility import compatibility_for
from koval.exchanges.markets import canonical_market
from koval.strategy.base.trade_setup import TradeSetup
from koval.strategy.block_assembler import assemble_from_graph
from koval.strategy.graph.execution_capabilities import (
    OPTIONAL_TAKE_PROFIT_CAPABILITY,
    POSITION_EXIT_CAPABILITY,
)
from koval.strategy.graph.values import VALUE_CAPABILITY, graph_required_history_bars

_CONSTRUCTOR_RECORD_SINK = object()
_POSITION_CAPABILITIES = frozenset({OPTIONAL_TAKE_PROFIT_CAPABILITY, POSITION_EXIT_CAPABILITY})
_EXIT_COMPLETION = {
    "signal": "signal",
    "stop_loss": "stop_loss",
    "take_profit": "take_profit",
    "manual_close": "end_of_data",
    # Injected Spot trades name the role or the recorded reason of their last sale.
    "stop": "stop_loss",
    "target": "take_profit",
}


def _synchronous_spot_callback(callback):
    if not callable(callback):
        return False
    call = type(callback).__call__
    return not any(
        check(value)
        for check in (
            inspect.iscoroutinefunction,
            inspect.isasyncgenfunction,
            inspect.isgeneratorfunction,
        )
        for value in (callback, call)
    )


def _note_observation_failure(primary, phase, secondary):
    try:
        BaseException.add_note(primary, phase + ":" + type(secondary).__name__)
    except BaseException:
        # Diagnostics cannot replace the original observation failure.
        pass


@dataclass
class LiveEngineConfig:
    symbol: str
    timeframe: str
    initial_capital: float
    history: np.ndarray | None = None
    max_window: int = DEFAULT_HISTORY_BARS
    execution: dict | None = None
    higher_timeframe: str | None = None
    requires_higher_timeframe: bool = False
    market: str = "future"
    funding: FundingSeries | None = None
    fee_schedule: FeeScheduleEvidence | None = None
    instrument_specs: tuple[InstrumentSpecEvidence, ...] = ()
    mark_prices: MarkPriceSeries | None = None
    execution_proxy: ExecutionProxyConfig | None = None
    daily_baseline_equity: float | None = None
    peak_equity: float | None = None
    exchange: str | None = None
    end_of_data_policy: str = "flatten_at_last_close"
    runtime_contract: dict | None = None
    spot_identity: SpotIdentity | None = None
    spot_software_binding: str | None = None
    spot_claim_generation: str | None = None


def _noop(_x: object) -> None:
    return None


def _iso(ts_ms: int | None) -> str:
    if not ts_ms:
        return ""
    return _dt.datetime.fromtimestamp(int(ts_ms) / 1000, tz=_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _intent_to_dict(intent: BrokerOrderIntent) -> dict:
    return {
        "session_id": intent.session_id,
        "intent_id": intent.intent_id,
        "client_order_id": intent.client_order_id,
        "symbol": intent.symbol,
        "side": intent.side,
        "order_type": intent.order_type,
        "quantity": intent.quantity,
        "price": intent.price,
        "stop_price": intent.stop_price,
        "target_price": intent.target_price,
        "target": intent.target,
        "role": intent.role,
        "metadata": dict(intent.metadata),
    }


def _ack_to_dict(ack: BrokerOrderAck) -> dict:
    return {
        "session_id": ack.session_id,
        "client_order_id": ack.client_order_id,
        "exchange_order_id": ack.exchange_order_id,
        "status": ack.status,
        "target": ack.target,
        "metadata": dict(ack.metadata),
    }


def _broker_fill_to_dict(fill: BrokerFill) -> dict:
    return {
        "session_id": fill.session_id,
        "client_order_id": fill.client_order_id,
        "exchange_order_id": fill.exchange_order_id,
        "symbol": fill.symbol,
        "side": fill.side,
        "status": fill.status,
        "role": fill.role,
        "quantity": fill.quantity,
        "price": fill.price,
        "timestamp_ms": fill.timestamp_ms,
        "realized_pnl": fill.realized_pnl,
        "metadata": dict(fill.metadata),
    }


def _venue_commission(fill: BrokerFill) -> float:
    """The quote-asset commission a venue reported, or 0 when it is unconverted."""
    if fill.metadata.get("commission_unconverted"):
        return 0.0
    try:
        return float(fill.metadata.get("commission") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _broker_fill_to_paper_fill(fill: BrokerFill) -> Fill | None:
    if fill.quantity is None or fill.price is None:
        return None
    return Fill(
        kind="entry" if fill.role == "entry" else fill.role,
        side=fill.side,
        price=float(fill.price),
        quantity=float(fill.quantity),
        timestamp_ms=fill.timestamp_ms,
        realized_pnl=float(fill.realized_pnl or 0.0),
        commission=_venue_commission(fill),
        reference_price=float(fill.price),
    )


def _validate_ohlcv_row(
    row: object,
    *,
    previous_timestamp_ms: int | None,
    timeframe: str,
) -> np.ndarray:
    try:
        values = np.asarray(row, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise ValueError("OHLCV row must contain exactly six numeric values") from exc
    if values.shape != (6,):
        raise ValueError("OHLCV row must contain exactly six numeric values")
    if not np.isfinite(values).all():
        raise ValueError("OHLCV row values must be finite")

    timestamp = float(values[0])
    if timestamp < 0 or not timestamp.is_integer():
        raise ValueError("OHLCV timestamp must be a non-negative integer")
    open_price, high, low, close, volume = (float(value) for value in values[1:])
    if any(price <= 0 for price in (open_price, high, low, close)):
        raise ValueError("OHLCV prices must be positive")
    if volume < 0:
        raise ValueError("OHLCV volume must be non-negative")
    if high < max(open_price, low, close) or low > min(open_price, high, close):
        raise ValueError("OHLCV high/low bounds are invalid")

    timestamp_ms = int(timestamp)
    interval_ms = timeframe_ms(timeframe)
    if timestamp_ms % interval_ms != 0:
        raise ValueError("OHLCV timestamp must align to the configured timeframe boundary")
    if previous_timestamp_ms is not None:
        expected = previous_timestamp_ms + interval_ms
        if timestamp_ms != expected:
            raise ValueError(
                "OHLCV continuity violation: "
                f"expected timestamp {expected}, received {timestamp_ms}"
            )
    return values


def _validate_live_config(config: LiveEngineConfig) -> None:
    if config.end_of_data_policy not in {"flatten_at_last_close", "mark_at_last_close"}:
        raise ValueError("unsupported end_of_data_policy")
    if not isinstance(config.symbol, str) or not config.symbol.strip():
        raise ValueError("live engine symbol must be non-empty")
    timeframe_ms(config.timeframe)
    if isinstance(config.initial_capital, bool):
        raise ValueError("live engine initial_capital must be positive and finite")
    try:
        initial_capital = float(config.initial_capital)
    except (TypeError, ValueError) as exc:
        raise ValueError("live engine initial_capital must be positive and finite") from exc
    if not math.isfinite(initial_capital) or initial_capital <= 0:
        raise ValueError("live engine initial_capital must be positive and finite")
    if (
        isinstance(config.max_window, bool)
        or not isinstance(config.max_window, int)
        or config.max_window <= 0
    ):
        raise ValueError("live engine max_window must be a positive integer")
    if config.higher_timeframe is not None:
        primary_ms = timeframe_ms(config.timeframe)
        higher_ms = timeframe_ms(config.higher_timeframe)
        if higher_ms <= primary_ms or higher_ms % primary_ms:
            raise ValueError(
                "live engine higher_timeframe must be a larger integer multiple of timeframe"
            )
    if config.requires_higher_timeframe and config.higher_timeframe is None:
        raise ValueError("live engine graph requires a configured higher_timeframe")


def _validate_numeric_scope(
    graph: dict, config: LiveEngineConfig, profile: PaperExecutionProfile | None
) -> None:
    """Admit numeric graphs only where the historical engine defines their result.

    Spot Testnet passes no profile: its costs come from the venue.
    """
    scope = "numeric Spot Testnet scope" if profile is None else "numeric paper scope"
    for accepted, requirement in (
        (str(config.exchange or "").strip().lower() == "binance", "exchange binance"),
        (str(config.market or "").strip().lower() == "spot", "market spot"),
        (config.higher_timeframe is None, "no higher_timeframe"),
        (
            profile is None
            or (profile.version == PAPER_REALISTIC_VERSION and profile.leverage == 1),
            f"execution profile {PAPER_REALISTIC_VERSION} with leverage 1",
        ),
        # Recursive indicators are seeded from the whole window, so any other size
        # changes their values and the trades.
        (config.max_window == DEFAULT_HISTORY_BARS, f"max_window of {DEFAULT_HISTORY_BARS}"),
        (
            graph_required_history_bars(graph) <= DEFAULT_HISTORY_BARS,
            f"a graph that needs at most {DEFAULT_HISTORY_BARS} bars of history",
        ),
    ):
        if not accepted:
            raise ValueError(f"{scope} requires {requirement}")


def _validate_position_scope(config: LiveEngineConfig, profile: PaperExecutionProfile) -> None:
    """Admit managed exits on paper only where the historical engine defines them."""
    for accepted, requirement in (
        (str(config.exchange or "").strip().lower() == "binance", "exchange binance"),
        (str(config.market or "").strip().lower() == "spot", "market spot"),
        (
            profile.version == PAPER_REALISTIC_VERSION and profile.leverage == 1,
            f"execution profile {PAPER_REALISTIC_VERSION} with leverage 1",
        ),
    ):
        if not accepted:
            raise ValueError(f"position management requires {requirement}")


def _setup_target(setup: TradeSetup) -> float | None:
    """The target price, or None when the graph disabled take profit."""
    if getattr(setup, "take_profit_mode", "bracket") == "disabled":
        return None
    return float(setup.take_profit)


def _validate_live_setup(setup: TradeSetup, *, expected_direction: str) -> None:
    if setup.direction != expected_direction:
        raise ValueError("invalid live trade setup: direction does not match the strategy signal")
    if setup.entry_type not in {"market", "limit", "stop"}:
        raise ValueError("invalid live trade setup: unsupported entry type")
    try:
        entry_price = float(setup.entry_price)
        stop_loss = float(setup.stop_loss)
        take_profit = _setup_target(setup)
        size = float(setup.size)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "invalid live trade setup: entry, stop, target, and size are required"
        ) from exc
    if any(
        value is not None and (not math.isfinite(value) or value <= 0)
        for value in (entry_price, stop_loss, take_profit, size)
    ):
        raise ValueError(
            "invalid live trade setup: entry, stop, target, and size must be positive and finite"
        )
    if expected_direction == "long" and not _between(stop_loss, entry_price, take_profit):
        raise ValueError(
            "invalid live trade setup: long protection must satisfy stop < entry < target"
        )
    if expected_direction == "short" and not _between(take_profit, entry_price, stop_loss):
        raise ValueError(
            "invalid live trade setup: short protection must satisfy target < entry < stop"
        )


def _between(low: float | None, value: float, high: float | None) -> bool:
    return (low is None or low < value) and (high is None or value < high)


def _validate_fill_against_protection(
    setup: TradeSetup, fill: Fill, *, paper_matched: bool = False
) -> None:
    try:
        fill_price = float(fill.price)
        fill_quantity = float(fill.quantity)
        stop_loss = float(setup.stop_loss)
        take_profit = _setup_target(setup)
    except (TypeError, ValueError) as exc:
        raise ValueError("entry fill is invalid or outside configured protection") from exc
    expected_side = "buy" if setup.direction == "long" else "sell"
    if (
        fill.side != expected_side
        or any(
            value is not None and (not math.isfinite(value) or value <= 0)
            for value in (fill_price, fill_quantity, stop_loss, take_profit)
        )
        or (
            not paper_matched
            and fill.side == "buy"
            and not _between(stop_loss, fill_price, take_profit)
        )
        or (
            not paper_matched
            and fill.side == "sell"
            and not _between(take_profit, fill_price, stop_loss)
        )
    ):
        raise ValueError("entry fill is invalid or outside configured protection")


@dataclass
class _Window:
    max_len: int
    ts: list[int] = field(default_factory=list)
    o: list[float] = field(default_factory=list)
    h: list[float] = field(default_factory=list)
    low: list[float] = field(default_factory=list)
    c: list[float] = field(default_factory=list)
    v: list[float] = field(default_factory=list)

    def append(self, row: np.ndarray) -> None:
        self.ts.append(int(row[0]))
        self.o.append(float(row[1]))
        self.h.append(float(row[2]))
        self.low.append(float(row[3]))
        self.c.append(float(row[4]))
        self.v.append(float(row[5]))
        if len(self.c) > self.max_len:
            for lst in (self.ts, self.o, self.h, self.low, self.c, self.v):
                del lst[0]


class LiveEngine:
    def __init__(
        self,
        graph: dict,
        config: LiveEngineConfig,
        *,
        on_event: Callable[[dict], None] = _noop,
        on_trade: Callable[[dict], None] = _noop,
        on_bar: Callable[[dict], None] = _noop,
        on_status: Callable[[dict], None] = _noop,
        session_id: str = "",
        broker: Broker | None = None,
        on_order_intent: Callable[[dict], None] = _noop,
        on_order_ack: Callable[[dict], None] = _noop,
        on_fill: Callable[[dict], None] = _noop,
        on_audit: Callable[[dict], None] = _noop,
        on_incident: Callable[[dict], None] = _noop,
        on_record: Callable[[dict], None] | None = None,
        spot_testnet_entry_admission: Callable[[BrokerOrderIntent], bool] | None = None,
        spot_host=None,
        spot_batch_profile: str | None = None,
        on_spot_batch_record: Callable[[bytes], None] | None = None,
        spot_phase_admission_profile: str | None = None,
    ) -> None:
        if spot_testnet_entry_admission is not None and (
            broker is None
            or broker.target != SPOT_TESTNET
            or not _synchronous_spot_callback(on_record)
            or not _synchronous_spot_callback(spot_testnet_entry_admission)
        ):
            raise ValueError("Spot Testnet entry admission requires a synchronous archived host")
        self._spot_testnet_entry_admission = spot_testnet_entry_admission
        self._spot_batch = None
        self._spot_batch_failed = False
        if spot_phase_admission_profile is not None:
            from koval.engine.spot_control import PHASE_ADMISSION_PROFILES

            if (
                spot_phase_admission_profile not in PHASE_ADMISSION_PROFILES
                or not _synchronous_spot_callback(
                    on_record if spot_batch_profile is None else on_spot_batch_record
                )
                or not _synchronous_spot_callback(getattr(spot_host, "admit_spot_phase", None))
                or broker is None
                or broker.target != SPOT_PRODUCTION
            ):
                raise ValueError("explicit archived production phase admission required")
        self._spot_phase_admission_profile = spot_phase_admission_profile
        if spot_batch_profile is not None or on_spot_batch_record is not None:
            from koval.engine.spot_batch_observation import (
                PROFILE,
                SpotBatchJournal,
                SpotBatchObservation,
            )

            if (
                spot_batch_profile != PROFILE
                or on_record is not None
                or not _synchronous_spot_callback(on_spot_batch_record)
                or broker is None
                or broker.target != SPOT_PRODUCTION
            ):
                raise ValueError("explicit Spot batch profile and byte sink required")
        self._boundaries = resolve_runtime_boundaries(config.runtime_contract)
        if self._boundaries is not None:
            self._boundaries.validate_inputs(
                timeframe=config.timeframe, initial_capital=config.initial_capital
            )
            for name in ("daily_baseline_equity", "peak_equity"):
                value = getattr(config, name)
                if value is not None and value != getattr(self._boundaries, name):
                    raise ValueError(f"runtime contract conflicts with {name}")
            config = replace(
                config,
                daily_baseline_equity=self._boundaries.daily_baseline_equity,
                peak_equity=self._boundaries.peak_equity,
                end_of_data_policy=self._boundaries.end_of_data_policy,
                runtime_contract=self._boundaries.as_dict(),
            )
        _validate_live_config(config)
        self._strategy = assemble_from_graph(graph)
        required = getattr(self._strategy, "required_execution_capabilities", lambda: frozenset())()
        # Support belongs to the built-in paper broker and to a declared Spot Testnet
        # broker. The exact type check and the static lookup refuse every other
        # transport without running the unknown object. The declaration selects only
        # this report: validate_spot_selection checks the full identity below.
        builtin_paper = broker is None or type(broker) is PaperBroker
        declared = None if builtin_paper else inspect.getattr_static(broker, "target", None)
        if builtin_paper:
            supported = self.paper_capabilities().features
        elif type(declared) is str and declared == SPOT_TESTNET:
            supported = self.spot_testnet_capabilities().features
        else:
            supported = ()
        missing = required - set(supported)
        if missing:
            raise ValueError(
                "live engine does not support execution capabilities: " + ", ".join(sorted(missing))
            )
        if not builtin_paper:
            profile = None
        elif broker is None:
            profile = resolve_paper_profile(config.execution)
        else:
            profile = broker.profile
        if VALUE_CAPABILITY in required:
            _validate_numeric_scope(graph, config, profile)
        if builtin_paper and required & _POSITION_CAPABILITIES:
            _validate_position_scope(config, profile)
        self._exits_on_signal = POSITION_EXIT_CAPABILITY in required
        # The accepted exit request of the open position, until that position is flat.
        self._position_exit_id: str | None = None
        self._position_exit_count = 0
        self._position_exit_bar: int | None = None
        self._strategy.config = {"symbol": config.symbol, "timeframe": config.timeframe}
        self._config = config
        self._terminal_policy: str | None = None
        self._session_id = session_id or uuid.uuid4().hex
        self._spot_host = spot_host
        self._spot_lock = RLock()
        self._spot_work_depth = 0
        self._spot_records = []
        self._spot_records_encoded = True
        self._spot_archive_segments = []
        is_spot = broker is not None and broker.target in SPOT_TARGETS

        def make_archive_sink(acknowledge):
            def spot_archive(record):
                try:
                    expected_record_hash = (
                        content_sha256(record) if spot_phase_admission_profile is not None else None
                    )
                    acknowledgement = acknowledge(record)
                    if spot_phase_admission_profile is not None and acknowledgement is not None:
                        raise RuntimeError("Spot phase record requires synchronous None ACK")
                    if (
                        expected_record_hash is not None
                        and content_sha256(record) != expected_record_hash
                    ):
                        raise RuntimeError("Spot phase record changed during ACK")
                    if broker.target == SPOT_PRODUCTION:
                        # The sink may have changed this record. Select from its
                        # actual current graph, after the callback, for this copy.
                        native = _native_copy_projection(record, finite=True)
                        if self._spot_records_encoded and not native:
                            # Opaque deepcopy hooks can observe the whole-list memo.
                            # Restore the original representation before such a hook
                            # runs, then retain that representation for this segment.
                            prefix = [deepcopy(value) for value in self._spot_records]
                            self._spot_records = prefix
                            self._spot_records_encoded = False
                        copier = (
                            _NativeDataSnapshot
                            if self._spot_records_encoded
                            else _copy_native_data
                            if native
                            else deepcopy
                        )
                        self._spot_records.append(copier(record))
                except Exception:
                    self._spot_storage_failed()
                    raise

            return spot_archive

        self._spot_archive_sink_factory = make_archive_sink
        self._journal = RuntimeJournal(
            f"{self._session_id}:segment:{uuid.uuid4().hex}" if is_spot else self._session_id,
            make_archive_sink(on_record) if is_spot and on_record is not None else on_record,
            context={
                "identity": asdict(broker.spot_identity),
                "session_id": self._session_id,
                "binding": {
                    "strategy_sha256": content_sha256(graph),
                    "timeframe": config.timeframe,
                    "software": config.spot_software_binding,
                    "claim_generation": config.spot_claim_generation,
                    **(
                        {"phase_admission_profile": spot_phase_admission_profile}
                        if spot_phase_admission_profile is not None
                        else {}
                    ),
                },
            }
            if broker is not None
            and broker.target == SPOT_PRODUCTION
            and isinstance(getattr(broker, "spot_identity", None), SpotIdentity)
            else None,
        )
        self._last_input: np.ndarray | None = None
        self._ledger_cursor = 0
        self._cashflow_fill_ids: dict[int, str] = {}
        self._decision_id: str | None = None
        self._decision_context: dict | None = None
        self._open_decision_context: dict | None = None
        self._pending_decision_context: dict | None = None
        self._profile = resolve_paper_profile(config.execution)
        self._broker = (
            broker
            if broker is not None
            else PaperBroker(
                config.initial_capital,
                profile=self._profile,
                market=config.market,
                funding=config.funding,
                fee_schedule=config.fee_schedule,
                instrument_specs=config.instrument_specs,
                mark_prices=config.mark_prices,
                execution_proxy=config.execution_proxy,
                exchange=config.exchange,
            )
        )
        if self._broker.target in SPOT_TARGETS:
            validate_spot_selection(
                self._broker,
                config,
                graph,
                archive_enabled=on_record is not None or spot_batch_profile is not None,
            )
        if canonical_market(config.market) == "spot" and self._broker.target not in {
            "paper",
            *SPOT_TARGETS,
        }:
            raise ValueError("unsupported Spot execution target")
        self._validate_broker_config(config)
        if self._broker.target != "paper" and config.end_of_data_policy != "flatten_at_last_close":
            raise ValueError("mark_at_last_close is available only for paper replay")
        exchange = config.exchange or getattr(self._broker, "exchange", None)
        self._market_identity = (
            resolve_market_identity(exchange=exchange, market=config.market, symbol=config.symbol)
            if exchange is not None
            else None
        )
        if exchange is not None:
            compatibility_for(exchange, config.market, self._broker.target)
        self._strategy_sha256 = content_sha256(graph)
        self._primary_identity = CandleStreamIdentity(config.timeframe)
        self._warmup_identity = CandleStreamIdentity(config.timeframe)
        broker_ledger = (
            getattr(self._broker, "ledger", None) if self._broker.target == "paper" else None
        )
        self._uses_broker_ledger = broker_ledger is not None
        self._account = PlatformAccountState(
            starting_balance=config.initial_capital,
            daily_baseline_equity=config.daily_baseline_equity,
            peak_equity=config.peak_equity,
            ledger=broker_ledger,
            market=canonical_market(config.market),
        )
        bind_account = getattr(self._strategy, "bind_account", None)
        if bind_account is not None:
            bind_account(self._account.snapshot)
        self._window = _Window(max_len=config.max_window)
        if spot_batch_profile is not None:
            self._spot_batch = SpotBatchObservation(
                self._broker,
                session_id=self._session_id,
                capital=str(config.initial_capital),
                binding={
                    "strategy_sha256": self._strategy_sha256,
                    "timeframe": config.timeframe,
                    "software": config.spot_software_binding,
                    "claim_generation": config.spot_claim_generation,
                    **(
                        {"phase_admission_profile": spot_phase_admission_profile}
                        if spot_phase_admission_profile is not None
                        else {}
                    ),
                },
                sink=on_spot_batch_record,
                _account=self._account,
                _lock=self._spot_lock,
                _emit_delegate=self._spot_emit,
            )
            self._spot = self._spot_batch._spot
            if spot_phase_admission_profile is not None:
                self._spot._admit_phase = self._admit_spot_phase
            self._journal = SpotBatchJournal(self._spot_batch)
            self._bind_spot_batch_owner()
        if config.history is not None:
            try:
                history = np.asarray(config.history, dtype=np.float64)
            except (TypeError, ValueError) as exc:
                raise ValueError("OHLCV history must have shape (N, 6)") from exc
            if history.ndim != 2:
                raise ValueError("OHLCV history must have shape (N, 6)")
            previous_timestamp_ms: int | None = None
            for row in history:
                validated = _validate_ohlcv_row(
                    row,
                    previous_timestamp_ms=previous_timestamp_ms,
                    timeframe=config.timeframe,
                )
                if self._boundaries is not None:
                    expected = (
                        previous_timestamp_ms + timeframe_ms(config.timeframe)
                        if previous_timestamp_ms is not None
                        else self._boundaries.warmup_start_ms
                    )
                    if (
                        validated[0] != expected
                        or validated[0] >= self._boundaries.evaluation_start_ms
                    ):
                        raise ValueError("runtime warmup coverage does not match history")
                self._accept_input(validated, phase="warmup")
                self._window.append(validated)
                self._journal.write("bar_processed", int(validated[0]), {"phase": "warmup"})
                previous_timestamp_ms = int(validated[0])
            warmup = history if self._boundaries is not None else history[-config.max_window :]
            for row in warmup:
                self._warmup_identity.append(row)
        self._on_event = self._record_callback("event", on_event)
        self._on_trade = self._record_callback("trade", on_trade)
        self._on_bar = on_bar
        self._on_status = on_status
        self._on_order_intent = self._record_callback("order_intent", on_order_intent)
        self._on_order_ack = self._record_callback("order_ack", on_order_ack)
        self._on_fill = self._record_callback("fill", on_fill)
        self._spot_fill_delivery = self._on_fill
        self._on_audit = self._record_callback("audit", on_audit)
        self._on_incident = self._record_callback("incident", on_incident)
        self._bar_index = (
            self._warmup_identity.as_dict()["row_count"]
            if self._boundaries
            else len(self._window.c)
        )
        self._trade_id = 0
        self._pending_setup: TradeSetup | None = None
        self._open_setup: TradeSetup | None = None
        self._wanted_stop: float | None = None
        self._open_entry_ts: int = 0
        self._open_entry_fill: Fill | None = None
        self._partial_exit_realized_pnl = 0.0
        self._partial_exit_commission = 0.0
        self._partial_exit_quantity = 0.0
        self._partial_exit_notional = 0.0
        self._partial_exit_spread_cost = 0.0
        self._partial_exit_slippage_cost = 0.0
        self._higher_timeframe_available = False
        self._last_entry_client_order_id = ""
        self._entries_halted = False
        self._broker_entries_halted = False
        self._external_entry_pending = False
        self._containment_attempted = False
        self._containment_in_progress = False
        self._containment_confirmed: bool | None = None
        self._spot = (
            self._spot_batch._spot
            if self._spot_batch is not None
            else SpotExecution(
                self._broker,
                session_id=self._session_id,
                capital=str(config.initial_capital),
                binding={
                    "strategy_sha256": self._strategy_sha256,
                    "timeframe": config.timeframe,
                    **(
                        {
                            "software": config.spot_software_binding,
                            "claim_generation": config.spot_claim_generation,
                            **(
                                {"phase_admission_profile": spot_phase_admission_profile}
                                if spot_phase_admission_profile is not None
                                else {}
                            ),
                        }
                        if self._broker.target == SPOT_PRODUCTION
                        else {}
                    ),
                },
                emit=self._spot_emit,
                emit_owned=self._spot_emit_owned,
                account=self._account,
                admit_phase=(
                    self._admit_spot_phase if spot_phase_admission_profile is not None else None
                ),
            )
            if self._broker.target in SPOT_TARGETS
            else None
        )

    def _admit_spot_phase(self, phase):
        """Bind one trusted host selection before the original engine continuation."""
        from dataclasses import asdict

        from koval.engine.spot_control import (
            SpotPhaseAdmission,
            SpotPhasePending,
            phase_admission_phases,
            validate_phase_admission,
        )

        spot, host, journal, broker = self._spot, self._spot_host, self._journal, self._broker
        controls, ledger, lock = spot.controls, spot.ledger, self._spot_lock
        phase_delegate, emit, emit_owned = spot._admit_phase, spot.emit, spot._emit_owned
        profile = self._spot_phase_admission_profile
        if phase not in phase_admission_phases(profile):
            raise ValueError("unsupported Spot phase admission")
        batch = self._spot_batch
        state = spot.export_state if batch is None else batch._compact_state
        state_hash = content_sha256(state())
        checkpoint = journal.checkpoint
        ack = (
            spot.protection_acks[-1]
            if phase == "protection_confirmation"
            else spot.order_acks[-1]
            if phase == "exit_observation"
            else None
        )
        request = dict(
            schema=profile,
            phase=phase,
            context=deepcopy(spot.context),
            checkpoint=checkpoint,
            state_sha256=state_hash,
            entry_id=spot.entry_id,
            close_id=spot._close_id,
            ack_sha256=content_sha256(ack) if ack is not None else None,
            previous_receipt_id=(
                controls.phase_admission["authorization"]["receipt_id"]
                if controls.phase_admission is not None
                else None
            ),
        )

        sink = journal.sink

        def same_owner():
            return (
                self._spot is spot
                and self._spot_batch is batch
                and self._spot_host is host
                and self._journal is journal
                and self._broker is broker
                and self._spot_lock is lock
                and spot.controls is controls
                and spot.ledger is ledger
                and spot.broker is broker
                and spot._admit_phase is phase_delegate
                and spot.emit is emit
                and spot._emit_owned is emit_owned
                and journal.sink is sink
                and self._spot_phase_admission_profile == profile
                and not getattr(self, "_spot_phase_failed", False)
                and not spot.persistence_failed
            )

        def acknowledged(previous, expected_state_hash):
            current = journal.checkpoint
            if (
                not same_owner()
                or content_sha256(state()) != expected_state_hash
                or current["sequence"] != previous["sequence"] + 1
                or any(
                    current[k] != previous[k]
                    for k in current
                    if k not in {"sequence", "record_sha256", "sha256"}
                )
            ):
                raise RuntimeError("Spot phase admission changed during ACK")
            return current

        try:
            receipt = host.admit_spot_phase(deepcopy(request))
            if (
                not same_owner()
                or journal.checkpoint != checkpoint
                or content_sha256(state()) != state_hash
            ):
                raise RuntimeError("Spot phase admission owner changed")
            if (
                type(receipt) is not SpotPhaseAdmission
                or type(receipt.request_sha256) is not str
                or receipt.request_sha256 != content_sha256(request)
                or type(receipt.receipt_id) is not str
                or not 0 < len(receipt.receipt_id) <= 256
                or type(receipt.decision) is not str
                or receipt.decision not in {"funded", "pending"}
                or type(receipt.evidence_sha256) is not str
                or len(receipt.evidence_sha256) != 64
                or any(c not in "0123456789abcdef" for c in receipt.evidence_sha256)
            ):
                raise ValueError("Spot phase admission receipt mismatch")
            packet = dict(request=request, authorization=asdict(receipt))
            validate_phase_admission(packet, spot.context)
            spot._write("spot_phase_admission", packet)
            receipt_checkpoint = acknowledged(checkpoint, state_hash)
            controls.phase_admission = packet
            if receipt.decision == "pending":
                spot._halt()
            pending_hash = content_sha256(state())
            # A selected phase must ACK its state even while an outer batch
            # control coalesces ordinary intermediate saves.
            (spot._save if batch is None else batch._save)()
            acknowledged(receipt_checkpoint, pending_hash)
        except BaseException as exc:
            if any(
                (
                    self._spot is not spot,
                    self._spot_host is not host,
                    self._journal is not journal,
                    self._broker is not broker,
                    self._spot_lock is not lock,
                    spot.controls is not controls,
                    spot.ledger is not ledger,
                    spot.broker is not broker,
                )
            ):
                self._spot_phase_failed = True
            spot.persistence_failed = True
            spot._halt()
            if isinstance(exc, SpotPhasePending):
                raise RuntimeError("Spot phase pending was not acknowledged") from exc
            raise
        if receipt.decision == "pending":
            pending = SpotPhasePending("Spot phase pending: " + phase)
            self._spot_phase_pending = pending
            raise pending

    @property
    @serialized_spot()
    @spot_decimal_context
    def spot_account(self) -> dict:
        """Exact Spot balances and explicit valuation/closure status, read-only."""
        if self._spot is None:
            raise ValueError("Spot Testnet broker required")
        prices = [
            f.price for f in self._spot.ledger.events.values() if decimal_value(f.quantity or "0")
        ]
        mark = str(self._window.c[-1]) if self._window.c else (prices[-1] if prices else "1")
        if self._spot_batch is not None and self._spot.restored:
            mark = self._spot_batch._mark
        return {
            **self._spot.ledger.snapshot(mark),
            "entries_halted": self._spot.entries_halted,
            "pending_entry": self._spot.pending,
            "quote_reserved": str(self._spot.quote_reserved),
            "available_quote_cash": None
            if self._spot.uncertain or not self._spot.ready
            else str(self._spot.ledger.cash - self._spot.quote_reserved),
            "equity_scope": "allocated_quote_and_base",
            "uncertain": self._spot.uncertain,
            "flat_confirmed": self._spot.flat_confirmed,
            "dust_only": self._spot.dust_only,
            "protection": asdict(self._spot.protection) if self._spot.protection else None,
            "risk_metrics_continuity": not self._spot.restored,
        }

    @property
    @serialized_spot()
    def spot_state(self) -> dict:
        """Host-persistable exposure facts; restore still requires fresh venue proof."""
        self._require_legacy_spot()
        if self._spot is None:
            raise ValueError("Spot Testnet broker required")
        return {
            "execution": self._spot.export_state(),
            "archive_checkpoint": self.checkpoint,
            **(
                {
                    "archive_segments": (
                        deepcopy
                        if type(self._spot_archive_segments) is _NativeDataSnapshot
                        or type(self._spot_archive_segments) is _RetainedArchiveSegments
                        else _copy_native_data
                        if _native_copy_projection(self._spot_archive_segments, finite=True)
                        else deepcopy
                    )(self._spot_archive_segments)
                    + [
                        {
                            "checkpoint": self.checkpoint,
                            "records": (
                                [deepcopy(record) for record in self._spot_records]
                                if self._spot_records_encoded
                                else (
                                    _copy_native_data
                                    if _native_copy_projection(self._spot_records, finite=True)
                                    else deepcopy
                                )(self._spot_records)
                            ),
                        }
                    ]
                }
                if self._spot.production
                else {}
            ),
        }

    @serialized_spot(control=True)
    def reconcile_spot(self) -> dict:
        """Perform the fresh, read-only Spot preflight/recovery gate."""
        self._require_legacy_spot()
        if self._spot is None:
            raise ValueError("Spot Testnet broker required")
        self._spot.reconcile()
        self._sync_spot_position()
        return self.spot_state

    @serialized_spot(control=True)
    def halt_spot_entries(self, reason: str) -> dict:
        """Permanently inhibit entries, preserving exposure and supervision."""
        self._require_legacy_spot()
        if self._spot is None:
            raise ValueError("injected Spot broker required")
        try:
            self._spot.halt_entries(reason)
        finally:
            self._sync_spot_position()
        return self.spot_state

    @serialized_spot(control=True)
    def observe_spot(
        self, *, record_sink=_CONSTRUCTOR_RECORD_SINK, poll_fills=None, reconcile_spot=None
    ) -> dict:
        """Observe fills/orders with optional production callbacks for this call.

        Omission retains the constructor sink. A supplied sink must acknowledge
        each record by returning None before its archive and journal advance.
        A scoped observation may bind both broker reads with its own sink.
        """
        self._require_legacy_spot()
        if self._spot is None:
            raise ValueError("injected Spot broker required")
        ports = None
        if poll_fills is not None or reconcile_spot is not None:
            if (
                not self._spot.production
                or record_sink is _CONSTRUCTOR_RECORD_SINK
                or not _synchronous_spot_callback(poll_fills)
                or not _synchronous_spot_callback(reconcile_spot)
            ):
                raise ValueError("observation ports require production Spot, both reads and a sink")
            ports = (poll_fills, reconcile_spot)
        if record_sink is not _CONSTRUCTOR_RECORD_SINK:
            return self._observe_spot_with_record_sink(record_sink, ports)
        try:
            self._spot.observe()
        finally:
            self._sync_spot_position()
        return self.spot_state

    def _observe_spot_with_record_sink(self, record_sink, ports):
        # Called only while observe_spot owns the serialized engine boundary.
        if not self._spot.production:
            raise ValueError("scoped record sink requires production Spot")
        journal = self._journal
        if type(journal) is not RuntimeJournal or journal.sink is None:
            raise ValueError("scoped record sink requires an existing archive")
        segment_id = journal.session_id
        if type(segment_id) is not str or not segment_id:
            raise ValueError("scoped record sink requires an existing archive")
        if not callable(record_sink):
            raise ValueError("scoped record sink required")
        if not _synchronous_spot_callback(record_sink):
            raise ValueError("scoped record sink must be synchronous")

        def acknowledge(record):
            result = record_sink(record)
            if result is not None:
                if (
                    type(result) is CoroutineType
                    and inspect.getcoroutinestate(result) == inspect.CORO_CREATED
                ):
                    result.close()
                raise RuntimeError("scoped record sink must acknowledge synchronously with None")

        archived = self._spot_archive_sink_factory(acknowledge)
        thread, active, delivering = get_ident(), True, False

        def scoped(record):
            nonlocal delivering
            if not active:
                raise RuntimeError("record sink closed")
            if get_ident() != thread:
                raise RuntimeError("record sink thread mismatch")
            if (
                type(record) is not dict
                or type(record.get("session_id")) is not str
                or record["session_id"] != segment_id
            ):
                raise RuntimeError("record sink engine mismatch")
            if delivering:
                raise RuntimeError("nested record sink delivery")
            delivering = True
            try:
                return archived(record)
            finally:
                delivering = False

        observation_session = self._session_id
        next_read, reading = 0, False

        def bind_reader(reader, result_type, ordinal):
            def read(session_id, *args):
                nonlocal next_read, reading
                if not active:
                    raise RuntimeError("observation port closed")
                if get_ident() != thread:
                    raise RuntimeError("observation port thread mismatch")
                if type(session_id) is not str or session_id != observation_session:
                    raise RuntimeError("observation port session mismatch")
                if self._journal is not journal or journal.session_id != segment_id:
                    raise RuntimeError("observation port segment mismatch")
                if reading or delivering:
                    raise RuntimeError("nested observation port")
                if next_read != ordinal:
                    raise RuntimeError("observation port out of order")
                next_read += 1
                reading = True
                try:
                    result = reader(session_id, *args)
                    if type(result) is not result_type:
                        if (
                            type(result) is CoroutineType
                            and inspect.getcoroutinestate(result) == inspect.CORO_CREATED
                        ):
                            result.close()
                        raise RuntimeError("observation port result invalid")
                    return result
                finally:
                    reading = False

            return read

        reads = (
            {
                "poll_fills": bind_reader(ports[0], list, 0),
                "reconcile_spot": bind_reader(ports[1], SpotReconciliation, 1),
            }
            if ports is not None
            else {}
        )
        previous, primary = journal.sink, None
        journal.sink = scoped
        try:
            try:
                self._spot.observe(**reads)
            except BaseException as exc:
                try:
                    self._sync_spot_position()
                except BaseException as secondary:
                    _note_observation_failure(exc, "observation_position_sync", secondary)
                raise
            else:
                self._sync_spot_position()
            return self.spot_state
        except BaseException as exc:
            primary = exc
            raise
        finally:
            active = False
            try:
                journal.sink = previous
            except BaseException as secondary:
                self._spot_storage_failed()
                if primary is None:
                    raise
                _note_observation_failure(primary, "record_sink_restore", secondary)

    @serialized_spot(control=True)
    def supervise_spot(self) -> dict:
        """Supervise bounded protection/containment without evaluating entries."""
        self._require_legacy_spot()
        if self._spot is None:
            raise ValueError("injected Spot broker required")
        try:
            self._spot.poll()
        finally:
            self._sync_spot_position()
        return self.spot_state

    @serialized_spot(control=True)
    def retry_spot_close(self, *, attempt_id: str, expected_state_hash: str) -> dict:
        """Request a separately authorized disposal of a proved terminal remainder."""
        self._require_legacy_spot()
        if self._spot is None:
            raise ValueError("injected Spot broker required")
        try:
            return self._spot.controls.retry_close(
                self._spot_host, attempt_id=attempt_id, expected_state_hash=expected_state_hash
            )
        finally:
            self._sync_spot_position()

    @serialized_spot(control=True)
    def finish_spot(self, *, disposition: str, evidence_hash: str) -> dict:
        """Journal host-verified terminal custody without a venue mutation."""
        self._require_legacy_spot()
        if self._spot is None:
            raise ValueError("injected Spot broker required")
        try:
            self._spot.controls.finish(
                self._spot_host, disposition=disposition, evidence_hash=evidence_hash
            )
        finally:
            self._sync_spot_position()
        return self.spot_state

    @serialized_spot(control=True)
    def resume_spot(self, state: dict, records: Iterable[dict]) -> None:
        """Continue a Spot Testnet strategy after a restart, on a fresh engine.

        ``state`` is what ``restore_spot`` takes and ``records`` are all engine records of
        the session in their order, from every earlier instance. The strategy is replayed
        without a broker call or a new record. A decision, exit or stop that differs from
        the recorded one raises ``ValueError`` and leaves this instance unusable; build
        another one for ``restore_spot``. Then the account is reconciled, a recorded close
        is finished, and an unfinished last candle is completed. No recorded order is
        sent again. Entries stay halted while a sent entry is not closed.
        """
        from koval.engine.spot_resume import SpotReplay

        self._require_legacy_spot()
        if self._spot is None or self._spot.production:
            raise ValueError("Spot Testnet broker required")
        if not self._spot.untouched or self._primary_identity.as_dict()["row_count"]:
            raise ValueError("Spot resume requires a fresh engine")
        replay = SpotReplay(self, records)
        replay.run(state)
        self._journal.write("spot_restore", 0, {"source_checkpoint": state["archive_checkpoint"]})
        try:
            self._spot.resume(exiting=self._position_exit_id is not None)
        finally:
            self._sync_spot_position()
        replay.finish()

    @serialized_spot(control=True)
    def restore_spot(self, state: dict | SpotArchiveInput) -> None:
        """Restore into a fresh engine for supervision/closure with entries halted.

        The host verifies the durable archive, ownership, and complete intent/fill
        suffix first. Each engine instance has a distinct archive segment.
        Start a new session after confirmed flatness to evaluate new entries.
        """
        self._require_legacy_spot()
        if self._spot is None:
            raise ValueError("Spot Testnet broker required")
        if self._spot_phase_admission_profile is None and type(state) is SpotArchiveInput:
            self._restore_spot_input(state, phase_guard=lambda: None)
            return
        spot, journal, host, broker = self._spot, self._journal, self._spot_host, self._broker
        profile = self._spot_phase_admission_profile
        delegate, controls, ledger = spot._admit_phase, spot.controls, spot.ledger
        sink, emit, emit_owned, lock = journal.sink, spot.emit, spot._emit_owned, self._spot_lock
        binding, context = deepcopy(spot.binding), deepcopy(spot.context)

        def phase_guard():
            if profile is not None and not (
                self._spot is spot
                and self._journal is journal
                and self._spot_host is host
                and self._broker is broker
                and self._spot_lock is lock
                and self._spot_phase_admission_profile == profile
                and spot._admit_phase is delegate
                and spot.controls is controls
                and controls.execution is spot
                and spot.ledger is ledger
                and spot.broker is broker
                and spot.emit is emit
                and spot._emit_owned is emit_owned
                and journal.sink is sink
                and spot.binding == binding
                and spot.context == context
                and journal.context == context
                and not getattr(self, "_spot_phase_failed", False)
                and not spot.persistence_failed
            ):
                raise RuntimeError("Spot phase admission changed during restore")

        try:
            if type(state) is SpotArchiveInput:
                self._restore_spot_input(state, phase_guard=phase_guard)
                return
            if self._spot.production:
                from koval.engine.spot_archive import verify_spot_archive

                verify_spot_archive(state, self._spot.context, self._spot_host)
                phase_guard()
            self._spot.restore(state["execution"])
            if self._spot.production:
                segments = state["archive_segments"]
                copier = (
                    _NativeDataSnapshot
                    if _native_copy_projection(segments, finite=True)
                    else deepcopy
                )
                self._spot_archive_segments = copier(segments)
            self._journal.write(
                "spot_restore", 0, {"source_checkpoint": state["archive_checkpoint"]}
            )
            phase_guard()
            if self._spot.production:
                self._spot._save()
                phase_guard()
                self._sync_spot_position()
        except BaseException as exc:
            if profile is not None:
                self._spot_phase_failed = True
                for target in (spot, self._spot):
                    try:
                        values = SpotExecution.__dict__["__dict__"].__get__(target)
                    except TypeError:
                        continue
                    dict.update(
                        values,
                        persistence_failed=True,
                        halted=True,
                        uncertain=True,
                        ready=False,
                        flat_confirmed=False,
                    )
                from koval.engine.spot_control import SpotPhasePending

                if isinstance(exc, SpotPhasePending):
                    raise RuntimeError(
                        "Spot phase pending was not acknowledged during restore"
                    ) from exc
            elif isinstance(exc, Exception) and self._spot.production:
                self._spot.persistence_failed = True
                self._spot._halt()
            raise

    def _restore_spot_input(self, bundle: SpotArchiveInput, *, phase_guard) -> None:
        from koval.engine.spot_archive import _verify_archive_input

        spot = self._spot

        def poison(target):
            # Use the trusted base storage descriptor, not a rejected owner's
            # getter, setter, _halt override or overridden __dict__ property.
            # Retain all financial/history fields and replace only halt flags.
            try:
                values = SpotExecution.__dict__["__dict__"].__get__(target)
            except TypeError:
                return  # An unrelated replacement is not a Spot owner.
            dict.update(
                values,
                persistence_failed=True,
                halted=True,
                uncertain=True,
                ready=False,
                flat_confirmed=False,
            )

        # Inspect each owner type before dereferencing its dependent fields.
        # The existing dictionary route remains available to Python extensions.
        if (
            type(spot) is not SpotExecution
            or type(spot.ledger) is not SpotLedger
            or type(spot.ledger.account) is not PlatformAccountState
            or type(spot.ledger.account._ledger) is not AccountLedger
            or type(spot.controls) is not SpotControls
            or type(self._journal) is not RuntimeJournal
        ):
            poison(spot)
            raise ValueError("Spot archive restore requires fresh native owners")
        if spot.production is not True:
            poison(spot)
            raise ValueError("complete archive input requires production Spot")
        ledger, journal, host = spot.ledger, self._journal, self._spot_host
        account, position = ledger.account, ledger.account.open_position
        account_ledger, controls = account.ledger, spot.controls
        fees, quantities = ledger.fees, ledger._entry_quantities
        sink, emit, emit_owned = journal.sink, spot.emit, spot._emit_owned
        broker = spot.broker

        def native_owners():
            return (
                type(spot) is SpotExecution
                and type(ledger) is SpotLedger
                and type(account) is PlatformAccountState
                and type(account_ledger) is AccountLedger
                and type(controls) is SpotControls
                and type(journal) is RuntimeJournal
            )

        def native_fields(owner, excluded):
            values = vars(owner)
            return (
                type(values) is dict
                and all(type(key) is str for key in values)
                and _native_copy_projection(
                    {key: value for key, value in values.items() if key not in excluded},
                    finite=True,
                )
            )

        def native_fence():
            # Prove original values before truth tests, arithmetic, snapshots
            # or equality. A final comparison hook could otherwise mutate an
            # already checked owner/fee map while returning equality.
            if not native_owners():
                return False
            money = ("capital", "cash", "quantity", "cost", "realized", "valued_fees")
            return (
                all(
                    type(value := getattr(ledger, key)) is Decimal and value.is_finite()
                    for key in money
                )
                and type(spot.quote_reserved) is Decimal
                and spot.quote_reserved.is_finite()
                and type(ledger._revision) is int
                and type(spot.id_namespace) is str
                and all(
                    type(getattr(spot, key)) is bool
                    for key in (
                        "production",
                        "persistence_failed",
                        "restored",
                        "ready",
                        "halted",
                        "uncertain",
                        "flat_confirmed",
                        "dust_only",
                        "close_attempted",
                    )
                )
                and type(spot.intents) is dict
                and type(ledger.events) is dict
                and type(fees) is defaultdict
                and fees.default_factory is Decimal
                and type(quantities) is dict
                and type(account_ledger._entries) is list
                and not account_ledger._entries
                and type(controls.disposals) is dict
                and type(spot.protection_intents) is list
                and type(spot.cancel_attempted) is set
                and ledger.identity is spot.identity
                and native_fields(journal, {"sink"})
                and native_fields(account, {"_ledger"})
                and native_fields(account_ledger, {"_entries"})
                and native_fields(ledger, {*money, "identity", "account", "fees"})
                and all(type(key) is str for key in vars(spot))
                and not any(
                    key in vars(spot)
                    for key in ("restore", "_save", "_halt", "_native_state_projection")
                )
            )

        def fresh():
            return not (
                spot.persistence_failed
                or spot.restored
                or spot.intents
                or ledger.events
                or fees
                or quantities
                or account_ledger.entries
                or controls.disposals
                or controls.terminal is not None
                or spot.protection is not None
                or spot.protection_intents
                or spot.close_attempted
                or spot.cancel_attempted
                or spot.dust_only
                or spot.quote_reserved
                or account.open_position is not None
                or ledger.cash != ledger.capital
                or ledger.quantity
                or ledger.cost
                or ledger.realized
                or ledger.valued_fees
                or account_ledger.starting_balance != float(ledger.capital)
                or type(self._spot_archive_segments) is not list
                or self._spot_archive_segments
            )

        def native_target():
            # The typed route never invokes opaque target projection hooks.
            # Such Python extensions retain the existing dictionary API.
            return (
                native_fence()
                and SpotExecution._native_state_projection(spot)
                and type(self._spot_records) is list
                and (
                    (
                        self._spot_records_encoded is True
                        and all(
                            type(record) is _NativeDataSnapshot for record in self._spot_records
                        )
                    )
                    or (
                        self._spot_records_encoded is False
                        and _native_copy_projection(self._spot_records, finite=True)
                    )
                )
            )

        def facts():
            return (
                ledger._revision,
                journal.checkpoint,
                spot.persistence_failed,
                spot.restored,
                spot.ready,
                spot.halted,
                spot.uncertain,
                spot.flat_confirmed,
                spot.dust_only,
                spot.quote_reserved,
                spot.id_namespace,
                len(spot.intents),
                len(ledger.events),
                ledger.capital,
                ledger.cash,
                ledger.quantity,
                ledger.cost,
                ledger.realized,
                ledger.valued_fees,
                account.snapshot(),
            )

        def unchanged():
            return (
                native_owners()
                and self._spot is spot
                and spot.ledger is ledger
                and ledger.account is account
                and self._account is account
                and account.ledger is account_ledger
                and account.open_position is position
                and ledger.fees is fees
                and ledger._entry_quantities is quantities
                and spot.controls is controls
                and controls.execution is spot
                and self._broker is broker
                and spot.broker is broker
                and self._journal is journal
                and journal.sink is sink
                and spot.emit is emit
                and spot._emit_owned is emit_owned
                and self._spot_host is host
                and native_target()
                and fresh()
                and facts() == before
                and spot.context == context
                and journal.context == context
            )

        try:
            if not native_target() or not fresh():
                raise ValueError("Spot archive restore requires a fresh native unpoisoned engine")
            # Capture owner/revision/head before any source or host callback.
            # Public controls are serialized; a callback can still alter a
            # directly held ledger or replace one of the target owners.
            before = facts()
            # Compare the complete existing public execution/history, including
            # report and control fields that financial replay does not replace.
            # The digest is an invocation-local mutation fence, not authority.
            before_state = content_sha256(self.spot_state)
            context = deepcopy(spot.context)
            source, state, checkpoint = _verify_archive_input(bundle, context, host)
            phase_guard()
            segments = _RetainedArchiveSegments(source)
            if (
                not unchanged()
                or not native_target()
                or content_sha256(self.spot_state) != before_state
                or not unchanged()
            ):
                raise ValueError("Spot archive restore target changed during verification")
            # Keep the original financial replay on the actual owning account.
            # Archive allocation precedes replay; its public materialization is
            # still charged to the ordinary full export getter.
            spot.restore(state)
            self._spot_archive_segments = segments
            journal.write("spot_restore", 0, {"source_checkpoint": checkpoint})
            phase_guard()
            spot._save()
            phase_guard()
            self._sync_spot_position()
        except Exception:
            poison(spot)
            if self._spot is not spot:
                poison(self._spot)
            raise

    @serialized_spot(control=True)
    def close_spot(self) -> dict:
        """Request one recorded close attempt and require confirmed flatness."""
        self._require_legacy_spot()
        if self._spot is None:
            raise ValueError("Spot Testnet broker required")
        try:
            self._spot.close()
        finally:
            self._sync_spot_position()
        return self.spot_account

    def _spot_storage_failed(self) -> None:
        batch = getattr(self, "_spot_batch", None)
        if batch is not None:
            batch._poison()
        spot = getattr(self, "_spot", None)
        if spot is not None:
            spot.persistence_failed = True
            spot.halted = True
            spot.uncertain = True
            spot.ready = False
            spot.flat_confirmed = False

    def _require_legacy_spot(self):
        if self._spot_batch is not None:
            raise ValueError("use explicit Spot v2 methods for a batch profile")

    def _require_spot_batch(self):
        if self._spot_batch is None:
            raise ValueError("explicit Spot batch profile required")
        return self._spot_batch

    def _require_active_spot_batch(self):
        self._check_spot_batch_owner()
        if self._spot_batch is not None:
            if self._spot_batch._restored_bundle is not None:
                raise RuntimeError("Spot batch prototype restore is inhibited")
            if self._spot_batch._failed or self._spot.persistence_failed:
                raise RuntimeError("Spot storage failed; restore a fresh engine")

    def _check_spot_batch_owner(self):
        if self._spot_batch_failed:
            raise RuntimeError("Spot storage failed; restore a fresh engine")
        if self._spot_batch is not None:
            self._spot_batch._check_owner()

    def _bind_spot_batch_owner(self):
        """Bind the shared financial owners before any external byte/callback ACK."""
        owner, spot, account = self._spot_batch, self._spot, self._account
        ledger, account_ledger = spot.ledger, account.ledger
        journal, broker, host, lock = self._journal, self._broker, self._spot_host, self._spot_lock
        phase_profile, phase_delegate = self._spot_phase_admission_profile, spot._admit_phase

        def guard(*, poison=False):
            intact = (
                self._spot_batch is owner
                and self._spot is spot
                and owner._spot is spot
                and self._account is account
                and spot.ledger is ledger
                and ledger.account is account
                and account.ledger is account_ledger
                and self._journal is journal
                and journal.owner is owner
                and self._broker is broker
                and self._spot_host is host
                and self._spot_lock is lock
                and self._spot_phase_admission_profile == phase_profile
                and spot._admit_phase is phase_delegate
                and owner._owner_guard is guard
                and not owner._failed
                and not self._spot_batch_failed
            )
            if poison or not intact:
                self._spot_batch_failed = True
                owner._poison(original_spot=spot)
                if not poison:
                    raise RuntimeError("changed Spot batch owner; restore a fresh engine")

        owner._owner_guard = guard

    @property
    @serialized_spot()
    def spot_batch_context(self):
        return self._require_spot_batch().context

    @property
    @serialized_spot()
    @spot_decimal_context
    def spot_execution_state_v2(self):
        """Detached current execution DATA, without the complete retained archive.

        During an ACK callback the checkpoint is the previous acknowledged
        head; current fields can include pre-dispatch changes. This is neither
        a completed observation receipt nor valid full-restore input. Reading
        it inside an operation remains part of that operation's measured work.
        """
        owner = self._require_spot_batch()
        spot, guard = self._spot, owner._owner_guard
        checkpoint = owner.checkpoint
        try:
            from koval.engine.spot_batch_observation import _native_execution_view_source

            # This new DATA port admits only original native execution facts.
            # Legacy export keeps its fallback behavior; invoking an opaque
            # copy hook here could mutate fields outside a compact commit fence.
            if (
                not _native_execution_view_source(spot)
                or SpotExecution._native_state_projection(
                    spot, _json_depth=True, _require_legacy_emitter=False, _audit_free=True
                )
                is None
                or not _native_copy_projection(
                    spot.controls.phase_admission, finite=True, _audit_free=True
                )
            ):
                raise RuntimeError("changed Spot batch execution view: non-native facts")
            guard()
            # Admitted original methods copy only native data. In particular,
            # no id(), copy hook or replaced observation hash runs after capture.
            execution = SpotExecution.export_state(spot, _native=True, _audit_free=True)
            guard()
            if owner.checkpoint != checkpoint:
                raise RuntimeError("changed Spot batch execution view")
            execution["version"] = 3
            return {
                "profile": checkpoint["profile"],
                "checkpoint": checkpoint,
                "execution": execution,
            }
        except BaseException:
            self._spot_batch_failed = True
            owner._poison(original_spot=spot)
            raise

    def _sync_spot_batch(self):
        self._sync_spot_position()
        if self._window.c:
            self._spot_batch._mark = str(self._window.c[-1])

    @serialized_spot(control=True)
    def observe_spot_operational_v2(self):
        """Return a new-profile receipt after all fills, sync and final state ACK."""
        owner = self._require_spot_batch()
        return owner.observe_spot_operational_v2(_synchronize=self._sync_spot_batch)

    def _spot_batch_control(self, action):
        owner = self._require_spot_batch()

        def control():
            owner._defer_save = True
            try:
                pending = None
                try:
                    action()
                except SpotPhasePending as exc:
                    pending = exc
                self._sync_spot_batch()
                owner._save()
                owner._completed = True
                if pending is not None:
                    raise pending
                return {
                    "profile": owner.checkpoint["profile"],
                    "head": owner.checkpoint,
                    "complete": True,
                    "account": owner.account,
                    "halted": self._spot.halted,
                    "uncertain": self._spot.uncertain,
                }
            finally:
                owner._defer_save = False

        return owner._run(control)

    @serialized_spot(control=True)
    def reconcile_spot_operational_v2(self):
        """Fresh read-only reconciliation in an explicitly selected batch session."""
        return self._spot_batch_control(self._spot.reconcile if self._spot is not None else None)

    @serialized_spot(control=True)
    def halt_spot_entries_operational_v2(self, reason: str):
        """Inhibit new entries through the original controls and durable batch state."""
        self._require_spot_batch()
        return self._spot_batch_control(lambda: self._spot.halt_entries(reason))

    @serialized_spot(control=True)
    def supervise_spot_operational_v2(self):
        """Continue original protection/supervision with explicit phase admission."""
        self._require_spot_batch()
        return self._spot_batch_control(self._spot.poll)

    @serialized_spot(control=True)
    def close_spot_operational_v2(self):
        """Run the original close attempt; pending never certifies flatness."""
        self._require_spot_batch()
        return self._spot_batch_control(self._spot.close)

    @serialized_spot(control=True)
    def retry_spot_close_operational_v2(self, *, attempt_id: str, expected_state_hash: str):
        """Retain the original separate authorization for residual disposal."""
        self._require_spot_batch()
        return self._spot_batch_control(
            lambda: self._spot.controls.retry_close(
                self._spot_host, attempt_id=attempt_id, expected_state_hash=expected_state_hash
            )
        )

    @serialized_spot(control=True)
    def finish_spot_operational_v2(self, *, disposition, evidence_hash):
        """Use original host authority for terminal custody, then acknowledge state."""
        self._require_spot_batch()
        return self._spot_batch_control(
            lambda: self._spot.controls.finish(
                self._spot_host, disposition=disposition, evidence_hash=evidence_hash
            )
        )

    @serialized_spot()
    def export_spot_v2(self):
        """Materialize the complete lossless v2 archive, separately from observation."""
        return self._require_spot_batch().export_spot_v2()

    @serialized_spot(control=True)
    def restore_spot_v2(self, bundle):
        """Full independent verification and original-ledger inhibited replay."""
        self._restore_spot_batch(bundle, incomplete=False)

    @serialized_spot(control=True)
    def restore_spot_prefix_v2(self, bundle):
        """Recover selected original facts after a lost ACK, with all work inhibited."""
        self._restore_spot_batch(bundle, incomplete=True)

    def _restore_spot_batch(self, bundle, *, incomplete):
        owner = self._require_spot_batch()
        spot, account, journal = self._spot, self._account, self._journal
        host, broker, lock = self._spot_host, self._broker, self._spot_lock

        def unchanged():
            if (
                self._spot_batch is not owner
                or self._spot is not spot
                or owner._spot is not spot
                or self._account is not account
                or spot.ledger.account is not account
                or self._journal is not journal
                or self._spot_host is not host
                or self._broker is not broker
                or self._spot_lock is not lock
            ):
                raise RuntimeError("changed Spot batch restore target")

        try:
            owner._restore(bundle, host=host, incomplete=incomplete, owner_guard=unchanged)
        except BaseException:
            self._spot_batch_failed = True
            owner._poison(original_spot=spot)
            raise
        self._entries_halted = self._broker_entries_halted = True

    def _spot_emit(self, kind: str, payload: dict, *, _payload_json_depth=None) -> None:
        if _payload_json_depth is not None and not _source_owned_methods(
            self,
            LiveEngine,
            _LIVE_JSON_METHODS,
            attributes=_LIVE_JSON_ATTRIBUTES,
        ):
            _payload_json_depth = None
        callbacks = {
            "order_intent": self._on_order_intent,
            "order_ack": self._on_order_ack,
            "fill": self._on_fill,
            "trade": self._on_trade,
        }
        if kind in callbacks:
            callbacks[kind](payload)
        else:
            if (
                _payload_json_depth is not None
                and type(kind) is str
                and _source_owned_methods(
                    self, LiveEngine, _LIVE_JSON_METHODS, attributes=_LIVE_JSON_ATTRIBUTES
                )
                and _source_owned_methods(
                    self._journal,
                    RuntimeJournal,
                    (("write", _JOURNAL_WRITE),),
                    attributes=_JOURNAL_ATTRIBUTES,
                )
                and type(payload.get("timestamp_ms", 0)) is int
            ):
                self._journal.write(
                    kind,
                    int(payload.get("timestamp_ms", 0)),
                    payload,
                    _payload_json_depth=_payload_json_depth,
                )
            else:
                self._journal.write(kind, int(payload.get("timestamp_ms", 0)), payload)
        if kind == "trade":
            self._close_spot_position(payload)
            self._emit(EventType.TRADE_CLOSED, payload)
            if self._position_exit_id is not None:
                self._complete_position_exit(*self._exit_completion(payload))

    def _spot_emit_owned(self, kind: str, payload: dict, *, _payload_json_depth=None) -> None:
        # Only SpotExecution's proved native projection uses this per-call
        # handoff. Replaced/private callbacks retain ordinary delivery.
        if _payload_json_depth is not None and not _source_owned_methods(
            self, LiveEngine, _LIVE_JSON_METHODS, attributes=_LIVE_JSON_ATTRIBUTES
        ):
            _payload_json_depth = None
        if (
            type(kind) is str
            and kind == "fill"
            and self._on_fill is self._spot_fill_delivery
            and _source_fill_delivery(self, self._on_fill)
        ):
            # Individual fills keep the complete original journal selector.
            self._on_fill(payload, _owned_payload=True)
        elif (
            _payload_json_depth is not None
            and type(kind) is str
            and _source_owned_methods(
                self, LiveEngine, _LIVE_JSON_METHODS, attributes=_LIVE_JSON_ATTRIBUTES
            )
        ):
            self._spot_emit(kind, payload, _payload_json_depth=_payload_json_depth)
        else:
            self._spot_emit(kind, payload)

    def _sync_spot_position(self) -> None:
        spot = self._spot
        self._entries_halted = self._broker_entries_halted = spot.entries_halted
        self._external_entry_pending = spot.pending
        self._containment_attempted = spot.close_attempted
        self._containment_confirmed = spot.flat_confirmed if spot.close_attempted else None
        if spot.persistence_failed:
            # A failed ACK leaves the next record identity uncertain. Do not
            # publish a different event from an observation's finally block.
            return
        position = self._account.snapshot().open_position
        if (
            position is not None
            and self._open_setup is None
            and spot.entry_id
            and spot.entry_id not in spot.closed_entries
        ):
            self._open_spot_position(position)
            self._emit(
                EventType.TRADE_OPENED,
                {
                    "direction": "long",
                    "entry_price": position.entry_price,
                    "size": position.quantity,
                },
            )
        if position is None:
            self._open_setup = None

    def _close_spot_position(self, trade: dict) -> None:
        self._strategy.on_close_position(self._trade_id, {"pnl": trade["pnl"]})
        self._open_setup = None

    def _open_spot_position(self, position) -> None:
        intent = self._spot.intents[self._spot.entry_id]
        target = intent.target_price
        setup = TradeSetup(
            "long",
            position.entry_price,
            float(intent.stop_price),
            None if target is None else float(target),
            size=position.quantity,
            entry_type="market",
            take_profit_mode="bracket" if target is not None else "disabled",
        )
        self._trade_id += 1
        self._open_setup = setup
        self._wanted_stop = None
        self._strategy.on_open_position(self._trade_id, setup)

    @property
    def checkpoint(self) -> dict:
        """Last acknowledged archive boundary; never an exposure-resume token."""
        if self._spot_batch is not None or self._spot_batch_failed:
            self._check_spot_batch_owner()
            with self._spot_lock:
                self._check_spot_batch_owner()
                return self._journal.checkpoint
        return self._journal.checkpoint

    def _record_callback(self, kind: str, callback: Callable[[dict], None]):
        def deliver(payload: dict, *, _owned_payload=False) -> None:
            batch = self._spot_batch
            guard = batch._owner_guard if batch is not None else None
            if guard is not None:
                guard()
            value = payload if _owned_payload else deepcopy(payload)
            raw_timestamp = value.get("timestamp_ms")
            timestamp = int(
                raw_timestamp
                if raw_timestamp is not None
                else (self._window.ts[-1] if self._window.ts else 0)
            )
            if kind == "order_intent":
                value["decision_id"] = self._decision_id
                decision_time = value.get("metadata", {}).get("decision_timestamp_ms")
                if decision_time is not None:
                    timestamp = int(decision_time)
                    value["timestamp_basis"] = "decision_clock"
            if kind == "fill":
                value["fill_id"] = f"{self._journal.session_id}:fill:{self._journal.sequence + 1}"
                for sequence in value.get("metadata", {}).get("cashflow_sequences", []):
                    self._cashflow_fill_ids[sequence] = value["fill_id"]
            self._journal.write(kind, timestamp, value)
            try:
                callback(value)
                if guard is not None:
                    guard()
            except BaseException as exc:
                if guard is not None:
                    guard(poison=True)
                if isinstance(exc, Exception) or self._spot_batch is not None:
                    self._spot_storage_failed()
                raise

        return deliver

    def _accept_input(self, row: np.ndarray, *, phase: str) -> None:
        ts = int(row[0])
        self._journal.write(
            "bar_received",
            ts,
            {
                "bar_id": f"{self._session_id}:{self._config.timeframe}:{ts}",
                "ohlcv": row.tolist(),
                "phase": phase,
                "available_timestamp_ms": ts + timeframe_ms(self._config.timeframe),
            },
        )
        self._last_input = row.copy()

    def _record_account(self) -> None:
        for entry in self._account.ledger.entries[self._ledger_cursor :]:
            payload = asdict(entry)
            payload["cashflow_id"] = f"{self._session_id}:cashflow:{entry.sequence}"
            payload["fill_id"] = self._cashflow_fill_ids.get(entry.sequence)
            self._journal.write("cashflow", entry.timestamp_ms, payload)
            self._ledger_cursor = entry.sequence
        ts = self._window.ts[-1] if self._window.ts else 0
        self._journal.write("account_snapshot", ts, asdict(self._account.snapshot()))

    def _validate_broker_config(self, config: LiveEngineConfig) -> None:
        if not isinstance(self._broker, PaperBroker):
            return
        self._broker.validate_market_context(exchange=config.exchange, symbol=config.symbol)
        self._broker.validate_execution_grid(timeframe_ms(config.timeframe))
        if self._broker.market != canonical_market(config.market):
            raise ValueError("paper broker market does not match live config")
        if config.execution is not None and self._broker.profile != self._profile:
            raise ValueError("paper broker profile does not match live config")
        self._profile = self._broker.profile
        if config.exchange is not None and self._broker.exchange is not None:
            if self._broker.exchange != config.exchange.strip().lower():
                raise ValueError("paper broker exchange does not match live config")
        requested = execution_evidence_manifest(
            funding=config.funding,
            fee_schedule=config.fee_schedule,
            instrument_specs=config.instrument_specs,
            mark_prices=config.mark_prices,
            execution_proxy=config.execution_proxy,
        )
        for name, evidence in requested.items():
            if (
                evidence["status"] == "supplied"
                and evidence != self._broker.execution_evidence[name]
            ):
                raise ValueError(f"paper broker evidence does not match live config: {name}")

    def _spot_execution_metadata(self) -> dict:
        return {
            "version": f"{self._spot.identity.target}_v{self._spot.identity.contract_version}",
            "identity": asdict(self._spot.identity),
            **(
                {"observation_profile": self._spot_batch.checkpoint["profile"]}
                if self._spot_batch is not None
                else {}
            ),
            **(
                {"phase_admission_profile": self._spot_phase_admission_profile}
                if self._spot_phase_admission_profile is not None
                else {}
            ),
        }

    def _run_identity(self) -> dict:
        return build_run_identity(
            market_identity=self._market_identity,
            primary=self._primary_identity.as_dict(),
            warmup=self._warmup_identity.as_dict(),
            execution_profile=(
                self._profile.as_config()
                if self._broker.target == "paper"
                else self._spot_execution_metadata()
                if self._spot is not None
                else getattr(self._broker, "resolved_metadata", {"version": "unavailable"})
            ),
            execution_evidence=getattr(
                self._broker, "execution_evidence", execution_evidence_manifest()
            ),
            strategy_sha256=self._strategy_sha256,
            run_parameters={
                **({"runtime_contract": self._boundaries.as_dict()} if self._boundaries else {}),
                "initial_capital": self._config.initial_capital,
                "max_window": self._config.max_window,
                "higher_timeframe": self._config.higher_timeframe,
                "requires_higher_timeframe": self._config.requires_higher_timeframe,
                "daily_baseline_equity": self._config.daily_baseline_equity,
                "peak_equity": self._config.peak_equity,
                "end_of_data_policy": self._terminal_policy or self._config.end_of_data_policy,
            },
            engine_version=__version__,
            execution_mode=self._broker.target,
        )

    @staticmethod
    def paper_capabilities() -> ExecutionCapabilities:
        """Execution capabilities the built-in paper broker honors.

        Hosts decide paper admission from this report. It says nothing about an
        injected broker: ``spot_testnet_capabilities`` reports Spot Testnet, and
        every other transport refuses graphs that need a capability.
        """
        return ExecutionCapabilities(
            (1,),
            (
                VALUE_CAPABILITY,
                OPTIONAL_TAKE_PROFIT_CAPABILITY,
                POSITION_EXIT_CAPABILITY,
                RUNTIME_BOUNDARIES_CAPABILITY,
            ),
        )

    @staticmethod
    def spot_testnet_capabilities() -> ExecutionCapabilities:
        """Execution capabilities an injected Spot Testnet v1 broker session honors.

        Hosts decide Testnet admission from this report. It describes the engine
        path, not a venue: the broker identity and order shape are checked separately.
        """
        return ExecutionCapabilities(
            (1,), (VALUE_CAPABILITY, OPTIONAL_TAKE_PROFIT_CAPABILITY, POSITION_EXIT_CAPABILITY)
        )

    @property
    def profile(self):
        return self._profile

    @property
    def history_tail_ms(self) -> int | None:
        """Opening timestamp of the last preloaded bar, or None when there is none.

        A polling feed resumes from here so the session continues after the
        history it warmed up on instead of replaying it.
        """
        return self._window.ts[-1] if self._window.ts else None

    def _emit_session_start(self):
        self._emit(
            EventType.SESSION_START,
            {
                "symbol": self._config.symbol,
                "warmup_range": {
                    "start_ms": self._window.ts[0] if self._window.ts else None,
                    "end_ms": self._window.ts[-1] if self._window.ts else None,
                    "bars": len(self._window.ts),
                },
                "timeframes": {
                    "primary": self._config.timeframe,
                    "higher": self._config.higher_timeframe,
                    "higher_status": (
                        "configured" if self._config.higher_timeframe else "unavailable"
                    ),
                },
            },
        )

    @serialized_spot(control=True)
    def _begin_spot_run(self):
        self._require_active_spot_batch()
        if self._spot_batch is not None and self._spot.restored:
            raise RuntimeError("restored Spot batch entries are inhibited; use control/observation")
        if not self._spot.ready and not self._spot.controls.terminal:
            raise RuntimeError("Spot Testnet requires reconcile_spot before run")
        self._emit_session_start()
        self._finish_spot_batch_boundary()

    @serialized_spot()
    def _end_spot_run(self):
        if self._spot_batch is not None and self._spot.persistence_failed:
            return
        self._emit(EventType.SESSION_END, {})
        self._finish_spot_batch_boundary()

    def _finish_spot_batch_boundary(self):
        if self._spot_batch is not None:
            self._sync_spot_batch()
            self._spot_batch._save()
            self._spot_batch._completed = True

    def run(self, feed: LiveFeed, stop: StopSignal) -> None:
        if self._spot is None:
            self._emit_session_start()
        else:
            self._begin_spot_run()

        def phase_bars():
            # Feed construction and iteration are external callbacks too. Only
            # the engine phase port may raise acknowledged pending to the host.
            call = self._spot._external_call
            iterator = call(iter, call(feed.bars, stop))
            while True:
                try:
                    row = call(next, iterator)
                except StopIteration:
                    return
                yield row

        try:
            try:
                bars = (
                    phase_bars()
                    if self._spot_phase_admission_profile is not None
                    else feed.bars(stop)
                )
                for row in bars:
                    if (
                        self._boundaries is not None
                        and float(row[0]) >= self._boundaries.evaluation_end_ms
                    ):
                        break
                    self._process_bar(row)
                if self._boundaries is not None and not stop.is_set():
                    expected = self._boundaries.evaluation_end_ms - timeframe_ms(
                        self._config.timeframe
                    )
                    if not self._window.ts or self._window.ts[-1] != expected:
                        raise ValueError("runtime evaluation coverage is incomplete")
            except Exception as exc:
                if (
                    isinstance(exc, SpotPhasePending)
                    and self._spot_phase_admission_profile is not None
                ):
                    raise
                if self._broker.target != "paper" and self._containment_confirmed is not True:
                    self._contain_exposure("session_error")
                try:
                    self._finalize(require_confirmation=False)
                except Exception as cleanup_exc:
                    self._on_incident(
                        {
                            "session_id": self._session_id,
                            "type": "finalization_failed",
                            "payload": {
                                "error": safe_exception_message(cleanup_exc),
                            },
                        }
                    )
                raise
            else:
                self._finalize(end_of_data=not stop.is_set())
        finally:
            if self._spot is None:
                self._emit(EventType.SESSION_END, {})
            else:
                self._end_spot_run()

    def _admit_spot_bar(self, ts, phase):
        """Fence the accepted candle across host and deferred-record callbacks."""
        spot, batch, journal = self._spot, self._spot_batch, self._journal
        host, broker, lock = self._spot_host, self._broker, self._spot_lock
        window, primary, warmup = self._window, self._primary_identity, self._warmup_identity
        strategy, config = self._strategy, self._config
        controls, ledger, sink = spot.controls, spot.ledger, journal.sink
        phase_delegate, emit, emit_owned = spot._admit_phase, spot.emit, spot._emit_owned
        profile = self._spot_phase_admission_profile

        def runtime_input():
            return (
                tuple(tuple(getattr(window, key)) for key in ("ts", "o", "h", "low", "c", "v")),
                window.max_len,
                self._bar_index,
                tuple(self._last_input),
                primary.as_dict(),
                warmup.as_dict(),
            )

        accepted_input = runtime_input()

        def check():
            if not (
                self._spot is spot
                and self._spot_batch is batch
                and self._journal is journal
                and self._spot_host is host
                and self._broker is broker
                and self._spot_lock is lock
                and self._window is window
                and self._primary_identity is primary
                and self._warmup_identity is warmup
                and self._strategy is strategy
                and self._config is config
                and spot.controls is controls
                and controls.execution is spot
                and spot.ledger is ledger
                and spot.broker is broker
                and spot._admit_phase is phase_delegate
                and spot.emit is emit
                and spot._emit_owned is emit_owned
                and journal.sink is sink
                and self._spot_phase_admission_profile == profile
                and not spot.persistence_failed
                and runtime_input() == accepted_input
            ):
                raise RuntimeError("Spot bar admission source changed")

        try:
            try:
                self._admit_spot_phase("bar_observation")
            except SpotPhasePending as exc:
                if exc is not self._spot_phase_pending:
                    raise
                pending = exc
            else:
                check()
                return True
            check()
            state = spot.export_state if batch is None else batch._compact_state
            state_hash, ready = content_sha256(state()), spot.ready

            def acknowledged(previous, count):
                check()
                current = journal.checkpoint
                expected = dict(previous, sequence=previous["sequence"] + count)
                if "last_processed_bar_ms" in expected:
                    expected["last_processed_bar_ms"] = ts
                if (
                    self._spot_phase_pending is not pending
                    or spot.ready is not ready
                    or content_sha256(state()) != state_hash
                    or any(
                        current[key] != value
                        for key, value in expected.items()
                        if key not in {"record_sha256", "sha256"}
                    )
                ):
                    raise RuntimeError("Spot bar admission source changed")
                return current

            checkpoint = journal.checkpoint
            journal.write(
                "bar_processed", ts, {"phase": phase, "evaluation": "deferred_rate_pending"}
            )
            checkpoint = acknowledged(checkpoint, 1)
            if batch is not None:
                # A deferred candle does not refresh the account's market mark.
                # Persist the unchanged financial state with its deferred input.
                batch._save()
                batch._completed = True
            acknowledged(checkpoint, 1 if batch is not None else 0)
            return False
        except BaseException:
            self._spot_phase_failed = True
            spot.persistence_failed = True
            spot._halt()
            if batch is not None:
                batch._poison(original_spot=spot)
            raise

    @serialized_spot()
    def _process_bar(self, row: object) -> None:
        from koval.engine.spot_control import BAR_PHASE_ADMISSION_PROFILE

        bar_admission = self._spot_phase_admission_profile == BAR_PHASE_ADMISSION_PROFILE
        if bar_admission and self._spot.persistence_failed:
            raise RuntimeError("Spot storage failed; restore a fresh engine")
        if self._spot is not None and self._spot.controls.terminal:
            return
        candidate = self._validated_row(row)
        if self._last_input is not None and candidate[0] == self._last_input[0]:
            same = np.array_equal(candidate, self._last_input)
            self._journal.write(
                "bar_duplicate" if same else "bar_conflict",
                int(candidate[0]),
                {"ohlcv": candidate.tolist()},
            )
            if same:
                self._finish_spot_batch_boundary()
                return
            raise ValueError("conflicting OHLCV reconnect duplicate")
        if self._window.ts and candidate[0] != self._window.ts[-1] + timeframe_ms(
            self._config.timeframe
        ):
            self._journal.write(
                "bar_gap",
                int(candidate[0]),
                {
                    "expected_timestamp_ms": self._window.ts[-1]
                    + timeframe_ms(self._config.timeframe),
                    "received_timestamp_ms": int(candidate[0]),
                },
            )
        row = self._next_row(row)
        ts, o, h, low, c, v = (int(row[0]), *(float(x) for x in row[1:6]))
        if self._boundaries is not None and not self._window.ts:
            if ts != self._boundaries.warmup_start_ms:
                raise ValueError("runtime warmup coverage is incomplete")
        phase = (
            "warmup"
            if self._boundaries and ts < self._boundaries.evaluation_start_ms
            else "evaluation"
        )
        self._accept_input(row, phase=phase)
        if not self._advance(row, phase):
            self._journal.write("bar_processed", ts, {"phase": phase})
            self._finish_spot_batch_boundary()
            return
        if bar_admission and not self._admit_spot_bar(ts, phase):
            # Input is retained; financial/strategy evaluation was deferred.
            return
        process_bar = getattr(self._broker, "process_bar", None) if self._spot is None else None
        paper_fills = (
            process_bar(ts_ms=ts, open=o, high=h, low=low, close=c, volume=v)
            if process_bar is not None
            else []
        )
        for fill in paper_fills:
            self._apply_paper_fill(fill)
        consume_rejection = getattr(self._broker, "consume_entry_rejection", None)
        entry_rejected = False
        rejection = consume_rejection() if consume_rejection is not None else None
        if rejection is not None:
            self._on_paper_entry_rejected(rejection)
            entry_rejected = True
        self._poll_broker_fills()
        self._mark_bar(row)
        self._begin_decision(ts)
        self._step_strategy()
        self._act_on_decision(ts, c, entry_rejected=entry_rejected)
        self._close_bar(row, phase)

    def _validated_row(self, row: object) -> np.ndarray:
        return _validate_ohlcv_row(
            row, previous_timestamp_ms=None, timeframe=self._config.timeframe
        )

    def _next_row(self, row: object) -> np.ndarray:
        return _validate_ohlcv_row(
            row,
            previous_timestamp_ms=self._window.ts[-1] if self._window.ts else None,
            timeframe=self._config.timeframe,
        )

    def _advance(self, row: np.ndarray, phase: str) -> bool:
        """Add one accepted candle to the window; False when it is only warmup."""
        self._bar_index += 1
        self._window.append(row)
        evaluated = phase == "evaluation"
        (self._primary_identity if evaluated else self._warmup_identity).append(row)
        return evaluated

    def _mark_bar(self, row: np.ndarray) -> None:
        ts, o, h, low, c, v = (int(row[0]), *(float(x) for x in row[1:6]))
        self._account.on_bar(equity=self._broker_equity(), timestamp_ms=ts)
        self._inject_state(ts, o, h, low, c, v)

    def _step_strategy(self) -> None:
        on_bar = getattr(self._strategy, "on_bar", None)
        if on_bar is not None:
            on_bar()

    def _act_on_decision(self, ts: int, c: float, *, entry_rejected: bool = False) -> None:
        if self._exits_on_signal:
            self._handle_position_exit(ts)
        entry_canceled = False
        if (
            self._broker_position() is None
            and self._broker_pending()
            and self._spot is None
            and getattr(self._strategy, "should_cancel_entry", lambda: False)()
        ):
            if not self._cancel_working_orders():
                self._contain_exposure("entry_cancel_failed")
                raise RuntimeError("working entry order could not be canceled")
            self._external_entry_pending = False
            self._pending_setup = None
            entry_canceled = True
        if (
            not entry_canceled
            and not entry_rejected
            # The historical engine decides no entry on the candle that ends an exit.
            and self._position_exit_bar != self._bar_index
            and self._broker_position() is None
            and not self._broker_pending()
            and not self._broker_entries_halted
            and (not self._config.requires_higher_timeframe or self._higher_timeframe_available)
        ):
            self._try_enter(ts, c)
        elif self._broker_position() is not None:
            self._update_protection()

    def _close_bar(self, row: np.ndarray, phase: str) -> None:
        ts, o, h, low, c, v = (int(row[0]), *(float(x) for x in row[1:6]))
        self._emit_bar(ts, o, h, low, c, v)
        self._emit_status()
        self._journal.write("bar_processed", ts, {"phase": phase})
        self._finish_spot_batch_boundary()

    def _position_exit_request(self):
        """The strategy's request to sell the open position, unless one already waits."""
        if self._position_exit_id is not None or self._broker_position() is None:
            return None
        if self._spot is not None and self._spot.protection is None:
            return None  # only dust is left
        request = self._strategy.get_position_exit_request()
        return request if request is not None and request.position_id == self._trade_id else None

    def _handle_position_exit(self, ts: int) -> None:
        """Accept at most one closed-candle request to sell the open position."""
        request = self._position_exit_request()
        if request is None:
            return
        decided = ts + timeframe_ms(self._config.timeframe)
        accepted = self._exit_intent(request)
        self._position_exit_count += 1
        self._position_exit_id = accepted["intent_id"]
        self._journal.write("position_exit_intent", decided, accepted)
        if self._spot is not None:
            self._sell_on_signal()
            return
        if self._broker.pending_entry and not self._cancel_working_orders():
            raise RuntimeError("the rest of the entry order could not be canceled")
        self._broker.submit_exit(
            BrokerOrderIntent(
                session_id=self._session_id,
                intent_id=self._position_exit_id,
                client_order_id=make_client_order_id(
                    self._session_id, self._position_exit_id, self._broker.target, "flatten"
                ),
                symbol=self._config.symbol,
                side="sell",
                order_type="market",
                quantity=str(self._broker.position.quantity),
                target=self._broker.target,
                role="flatten",
                metadata={"decision_timestamp_ms": decided},
            )
        )

    def _exit_intent(self, request) -> dict:
        return {
            "intent_id": f"position-exit-{self._position_exit_count + 1}",
            "decision_id": self._decision_id,
            "position_id": request.position_id,
            "status": "accepted",
        }

    @staticmethod
    def _exit_completion(trade: dict) -> tuple[str, int]:
        """The reason and time that a Spot trade record gives to an accepted exit."""
        return _EXIT_COMPLETION.get(trade["reason"], "end_of_data"), trade["exit_timestamp_ms"]

    def _sell_on_signal(self) -> None:
        try:
            self._spot.close("signal")
        finally:
            self._sync_spot_position()

    def _complete_position_exit(self, reason: str, timestamp_ms: int) -> None:
        """Record what closed a position whose sale the strategy had asked for."""
        if self._position_exit_id is None:
            return
        self._journal.write(
            "position_exit_result",
            timestamp_ms,
            {"intent_id": self._position_exit_id, "completion_reason": reason},
        )
        self._position_exit_id = None
        self._position_exit_bar = self._bar_index

    def _moved_spot_stop(self) -> str | None:
        """Advance the trailing stop; None when the venue already holds that price."""
        if self._spot.production:
            return None
        price = self._strategy.on_sl_update(self._trade_id)
        if price is not None:
            self._wanted_stop = price
        # The strategy names a new stop once; a venue that did not take it is asked again.
        return None if self._wanted_stop is None else self._spot.next_stop(self._wanted_stop)

    def _raise_spot_stop(self, stop_price: str) -> None:
        try:
            failure = self._spot.raise_stop(stop_price)
        finally:
            self._sync_spot_position()
        if failure is not None:
            self._on_incident(
                {
                    "session_id": self._session_id,
                    "type": "protection_replace_failed",
                    "payload": {"error": safe_exception_message(failure)},
                }
            )

    def _update_protection(self) -> None:
        if self._spot is not None:
            stop_price = self._moved_spot_stop()
            if stop_price is not None:
                self._raise_spot_stop(stop_price)
            return
        # Snapshot both hooks before touching either leg of a possible OCO pair.
        new_sl = self._strategy.on_sl_update(self._trade_id)
        new_tp = getattr(self._strategy, "on_tp_update", lambda _: None)(self._trade_id)
        if new_sl is None and new_tp is None:
            return
        reason = "dynamic_protection" if new_tp is not None else "dynamic_stop"
        method = getattr(
            self._broker, "modify_protection" if new_tp is not None else "modify_stop", None
        )
        if method is None:
            self._contain_exposure(f"{reason}_unsupported")
            raise RuntimeError("broker cannot apply a dynamic protection update")
        try:
            ack = (
                method(stop_price=new_sl, target_price=new_tp)
                if new_tp is not None
                else method(new_sl)
            )
        except Exception:
            self._contain_exposure(f"{reason}_failed")
            raise
        if ack is not None and ack.status not in {"accepted", "filled"}:
            self._contain_exposure(f"{reason}_rejected")
            raise RuntimeError("broker rejected the dynamic protection update")
        if new_sl is not None:
            position = self._broker_position()
            actual_stop = getattr(position, "stop_price", new_sl)
            if ack is not None:
                actual_stop = float(ack.metadata.get("stop_price", actual_stop))
            self._account.on_stop_update(actual_stop)
        if self._open_setup is not None:
            if new_tp is not None:
                actual_target = getattr(self._broker_position(), "target_price", new_tp)
                if ack is not None:
                    actual_target = ack.metadata.get("target_price", actual_target)
                self._open_setup.take_profit = float(actual_target)

    def _decision_facts(self, ts: int) -> dict:
        return {
            "version": "koval_decision_context_v1",
            "bar_timestamp_ms": ts,
            "decision_timestamp_ms": ts + timeframe_ms(self._config.timeframe),
            "history_start_ms": self._window.ts[0] if self._window.ts else None,
            "history_end_ms": ts + timeframe_ms(self._config.timeframe),
            "history_bars": len(self._window.ts),
            "account": asdict(self._account.snapshot()),
            "indicators": None,
        }

    def _begin_decision(self, ts: int) -> None:
        self._decision_context = self._decision_facts(ts)
        self._decision_id = self._journal.write(
            "decision", ts + timeframe_ms(self._config.timeframe), self._decision_context
        )
        self._decision_context["decision_id"] = self._decision_id

    def _try_enter(self, ts: int, close: float) -> None:
        if self._decision_context is None or self._decision_context["bar_timestamp_ms"] != ts:
            self._begin_decision(ts)
        direction, setup = self._decide_entry()
        if direction is None:
            self._journal.write(
                "decision_result",
                ts + timeframe_ms(self._config.timeframe),
                self._entry_result(None, None),
            )
            return
        if setup is None:
            self._emit(EventType.FILTER_REJECTED, {"direction": direction})
            return
        intent = self._entry_intent(setup, ts)
        if self._spot_testnet_entry_admission is not None and not self._refused_short(setup):
            # This host hook has read-only authority. A deferred signal is not
            # a persisted order intent, reservation, or attempted venue mutation.
            admitted = self._spot_testnet_entry_admission(deepcopy(intent))
            if type(admitted) is not bool:
                raise ValueError("Spot Testnet entry admission must return a bool")
            if not admitted:
                self._journal.write(
                    "decision_result",
                    ts + timeframe_ms(self._config.timeframe),
                    self._deferred_entry_result(),
                )
                return
        self._journal.write(
            "decision_result",
            ts + timeframe_ms(self._config.timeframe),
            self._entry_result(intent, setup),
        )
        if self._spot is not None:
            self._submit_spot_entry(intent, setup)
        else:
            self._submit_entry(intent, setup, ts, close)

    def _decide_entry(self) -> tuple[str | None, TradeSetup | None]:
        """Ask the strategy for a direction and its setup; a filter refuses the setup."""
        direction = None
        if self._strategy.should_long():
            direction = "long"
        elif self._strategy.should_short():
            direction = "short"
        self._entries_halted = self._strategy.was_blocked()
        if direction is None or not self._strategy._execute_filters():  # noqa: SLF001 - own brain, mirrors bt_adapter
            return direction, None
        setup = self._strategy.go_long() if direction == "long" else self._strategy.go_short()
        if not self._refused_short(setup):
            _validate_live_setup(setup, expected_direction=direction)
        return direction, setup

    def _refused_short(self, setup: TradeSetup) -> bool:
        # Cash Spot cannot open a short, and the scoring chain has no direction gate.
        # A short with a wide target has no valid bracket, so refuse it unchecked.
        return setup.direction == "short" and self._broker.target == SPOT_TESTNET

    def _entry_result(self, intent: BrokerOrderIntent | None, setup: TradeSetup | None) -> dict:
        if intent is None or setup is None:
            return {"decision_id": self._decision_id, "outcome": "no_entry"}
        return {
            "decision_id": self._decision_id,
            "outcome": "entry",
            "direction": setup.direction,
            "intent_id": intent.intent_id,
            "why_entry": list(setup.why_entry),
        }

    def _deferred_entry_result(self) -> dict:
        return {
            "decision_id": self._decision_id,
            "outcome": "no_entry",
            "reason": "entry_market_not_ready",
        }

    def _entry_intent(self, setup: TradeSetup, ts: int) -> BrokerOrderIntent:
        side = "buy" if setup.direction == "long" else "sell"
        intent_id = f"entry-{self._bar_index}-{self._trade_id + 1}"
        client_order_id = make_client_order_id(
            self._session_id,
            intent_id,
            self._spot.id_namespace if self._spot is not None else self._broker.target,
            "entry",
        )
        return BrokerOrderIntent(
            session_id=self._session_id,
            intent_id=intent_id,
            client_order_id=client_order_id,
            symbol=self._config.symbol,
            side=side,
            order_type=setup.entry_type,
            quantity=str(setup.size),
            price=str(setup.entry_price),
            stop_price=str(setup.stop_loss),
            target_price=None if setup.take_profit is None else str(setup.take_profit),
            target=self._broker.target,
            metadata={
                "risk_budget": abs(float(setup.entry_price) - float(setup.stop_loss))
                * float(setup.size),
                "decision_timestamp_ms": ts + timeframe_ms(self._config.timeframe),
            },
        )

    def _submit_spot_entry(self, intent: BrokerOrderIntent, setup: TradeSetup) -> None:
        if self._refused_short(setup):
            self._emit_entry_rejected(setup, "spot_short_unsupported")
            return
        if self._spot.production:
            intent = replace(
                intent, metadata={**intent.metadata, "spot_context": self._spot.context}
            )
        if not self._spot.affordable(intent):
            # Refused before any venue effect, with the same outcome as paper.
            self._emit_entry_rejected(setup, "insufficient_margin")
            return
        try:
            self._spot.submit(intent)
            if not self._spot.halted:
                self._emit_entry_placed(setup)
            self._spot.poll()
        finally:
            self._sync_spot_position()

    def _submit_entry(
        self, intent: BrokerOrderIntent, setup: TradeSetup, ts: int, close: float
    ) -> None:
        self._on_order_intent(_intent_to_dict(intent))
        self._decision_context["why_entry"] = list(setup.why_entry)
        self._pending_decision_context = deepcopy(self._decision_context)
        self._pending_setup = setup
        self._external_entry_pending = True
        self._last_entry_client_order_id = intent.client_order_id
        try:
            ack = self._broker.submit_entry(intent)
        except Exception:
            self._contain_exposure("entry_state_unknown")
            raise
        self._on_order_ack({**_ack_to_dict(ack), "intent_id": intent.intent_id})
        if (
            self._broker.target == "paper"
            and ack.status == "rejected"
            and ack.metadata.get("reason") in {"insufficient_margin", "spot_short_unsupported"}
        ):
            # Deterministic paper refusals leave the strategy free to submit a
            # later affordable/permitted entry. Unknown venue state still halts.
            self._external_entry_pending = False
            self._pending_setup = None
            self._emit_entry_rejected(setup, ack.metadata["reason"])
            return
        if ack.status not in {"accepted", "filled"}:
            self._external_entry_pending = False
            self._pending_setup = None
            self._broker_entries_halted = True
            self._entries_halted = True
            self._on_incident(
                {
                    "session_id": self._session_id,
                    "type": "entry_rejected",
                    "payload": {"ack": _ack_to_dict(ack), "intent_id": intent.intent_id},
                }
            )
            return
        self._emit_entry_placed(setup)
        if self._broker.target != "paper":
            try:
                self._poll_broker_fills()
            except Exception:
                self._contain_exposure("immediate_fill_processing_failed")
                raise
            if ack.status == "filled" and self._account.snapshot().open_position is None:
                self._contain_exposure("filled_entry_state_missing")
                raise RuntimeError("filled entry was not available for immediate protection")
        fill_market = getattr(self._broker, "fill_market_if_pending", None)
        fill = fill_market(ts_ms=ts, price=close) if fill_market is not None else None
        if fill is not None:
            self._on_open(fill)
            self._poll_broker_fills()

    def _emit_entry_rejected(self, setup: TradeSetup, reason: str) -> None:
        self._emit(
            EventType.ORDER_REJECTED,
            {
                "direction": setup.direction,
                "entry_type": setup.entry_type,
                "size": setup.size,
                "price": setup.entry_price,
                "reason": reason,
            },
        )

    def _emit_entry_placed(self, setup: TradeSetup) -> None:
        self._emit(
            EventType.SIGNAL_DETECTED,
            {
                "direction": setup.direction,
                "entry_price": setup.entry_price,
                "stop_loss": setup.stop_loss,
                "take_profit": setup.take_profit,
                "why_entry": list(setup.why_entry),
            },
        )
        self._emit(
            EventType.ORDER_PLACED,
            {"direction": setup.direction, "entry_type": setup.entry_type, "size": setup.size},
        )

    @serialized_spot(control=True)
    def watch_orders(self) -> None:
        """Poll the broker between bars so a limit or stop entry is protected
        within seconds of its fill rather than at the next bar close.

        Wire it into a live session by passing it as the polling feed's
        between-bars hook: ``PollingFeed(adapter, ..., between_bars=engine.watch_orders)``.
        A no-op for the paper broker, whose fills are resolved bar-by-bar."""
        self._require_active_spot_batch()
        if self._broker.target == "paper":
            return
        try:
            self._poll_broker_fills()
        except Exception as exc:
            if isinstance(exc, SpotPhasePending) and self._spot_phase_admission_profile is not None:
                self._finish_spot_batch_boundary()
                raise
            self._contain_exposure("order_watch_failed")
            raise
        self._finish_spot_batch_boundary()

    def _poll_broker_fills(self) -> None:
        if self._spot is not None:
            try:
                self._spot.poll()
            finally:
                self._sync_spot_position()
            return
        for fill in self._broker.poll_fills(self._session_id):
            self._on_fill(_broker_fill_to_dict(fill))
            if self._broker.target != "paper":
                self._process_external_fill(fill)

    def _on_paper_entry_rejected(self, detail: str) -> None:
        """Report a stable fill-time rejection reason and keep the session live."""
        setup = self._pending_setup
        self._external_entry_pending = False
        self._pending_setup = None
        reason = str(detail).partition(":")[0].strip() or "paper_entry_rejected"
        self._emit(
            EventType.ORDER_REJECTED,
            {
                "direction": setup.direction if setup is not None else None,
                "entry_type": setup.entry_type if setup is not None else None,
                "size": setup.size if setup is not None else None,
                "price": setup.entry_price if setup is not None else None,
                "reason": reason,
            },
        )

    def _on_open(self, fill: Fill) -> None:
        self._external_entry_pending = False
        self._trade_id += 1
        setup = self._pending_setup
        self._open_setup = setup
        self._open_decision_context = deepcopy(self._pending_decision_context)
        self._open_entry_ts = fill.timestamp_ms
        self._open_entry_fill = fill
        self._pending_setup = None
        if setup is not None:
            try:
                _validate_fill_against_protection(
                    setup, fill, paper_matched=isinstance(self._broker, PaperBroker)
                )
            except ValueError:
                self._entries_halted = True
                self._broker_entries_halted = True
                self._on_incident(
                    {
                        "session_id": self._session_id,
                        "type": "protection_unconfirmed",
                        "payload": {"reason": "fill_outside_configured_protection"},
                    }
                )
                if self._broker.target == "paper":
                    self._broker.flatten(ts_ms=fill.timestamp_ms, price=fill.price)
                    self._poll_broker_fills()
                else:
                    self._contain_exposure("fill_outside_configured_protection")
                raise
            actual_setup = copy(setup)
            actual_setup.entry_price = fill.price
            actual_setup.size = fill.quantity
            if isinstance(self._broker, PaperBroker):
                reference = self._broker.protection_reference
                if reference is not None:
                    actual_setup.stop_loss = reference.stop_price
                    actual_setup.take_profit = reference.target_price
            self._account.on_open(
                side=fill.side,
                entry_price=fill.price,
                quantity=fill.quantity,
                current_stop=actual_setup.stop_loss,
                margin=fill.margin or float(getattr(self._broker, "margin_used", 0.0)),
            )
            if fill.commission and not self._uses_broker_ledger:
                self._account.on_fee(
                    fill.commission,
                    timestamp_ms=fill.timestamp_ms,
                    reference_id=self._last_entry_client_order_id,
                )
            self._strategy.on_open_position(self._trade_id, actual_setup)
            self._place_protection(actual_setup, fill)
        self._emit(
            EventType.TRADE_OPENED,
            {
                "direction": "long" if fill.side == "buy" else "short",
                "entry_price": fill.price,
                "size": fill.quantity,
                "why_entry": list(setup.why_entry) if setup else [],
            },
        )

    def _apply_paper_fill(self, fill: Fill) -> None:
        """Apply one paper fill delta without treating a partial as terminal."""
        if fill.kind == "entry":
            if self._account.snapshot().open_position is None:
                self._on_open(fill)
            else:
                self._on_entry_fill_delta(fill)
            return
        if fill.status == "partial":
            self._on_partial_close(fill)
        else:
            self._on_close(fill)

    def _on_entry_fill_delta(self, fill: Fill) -> None:
        setup = self._open_setup
        current = self._open_entry_fill
        if setup is None or current is None:
            raise RuntimeError("additional entry fill has no open setup to resize")
        _validate_fill_against_protection(
            setup, fill, paper_matched=isinstance(self._broker, PaperBroker)
        )
        total_quantity = current.quantity + fill.quantity
        average_price = (
            current.price * current.quantity + fill.price * fill.quantity
        ) / total_quantity
        aggregate = replace(
            current,
            price=average_price,
            quantity=total_quantity,
            realized_pnl=current.realized_pnl + fill.realized_pnl,
            commission=current.commission + fill.commission,
            spread_cost=current.spread_cost + fill.spread_cost,
            slippage_cost=current.slippage_cost + fill.slippage_cost,
            margin=current.margin + fill.margin,
            status=fill.status,
            cumulative_quantity=fill.cumulative_quantity,
        )
        self._open_entry_fill = aggregate
        self._account.on_entry_fill(
            entry_price=fill.price,
            quantity=fill.quantity,
            margin=fill.margin,
        )
        if fill.commission and not self._uses_broker_ledger:
            self._account.on_fee(
                fill.commission,
                timestamp_ms=fill.timestamp_ms,
                reference_id=self._last_entry_client_order_id,
            )
        broker_position = getattr(self._broker, "position", None)
        self._place_protection(
            setup,
            aggregate,
            stop_price=getattr(broker_position, "stop_price", setup.stop_loss),
            target_price=getattr(broker_position, "target_price", setup.take_profit),
        )

    def _on_partial_close(self, fill: Fill) -> None:
        gross = fill.realized_pnl + fill.commission
        self._account.on_partial_close(
            quantity=fill.quantity,
            realized_pnl=gross,
            timestamp_ms=fill.timestamp_ms,
            reference_id=self._last_entry_client_order_id,
            record_ledger=not self._uses_broker_ledger,
        )
        if fill.commission and not self._uses_broker_ledger:
            self._account.on_fee(
                fill.commission,
                timestamp_ms=fill.timestamp_ms,
                reference_id=self._last_entry_client_order_id,
            )
        self._partial_exit_realized_pnl += fill.realized_pnl
        self._partial_exit_commission += fill.commission
        self._partial_exit_quantity += fill.quantity
        self._partial_exit_notional += fill.price * fill.quantity
        self._partial_exit_spread_cost += fill.spread_cost
        self._partial_exit_slippage_cost += fill.slippage_cost

    def _process_external_fill(self, fill: BrokerFill) -> None:
        if fill.role == "entry":
            if fill.status in {"canceled", "expired"}:
                self._external_entry_pending = False
                if _positive_float(fill.quantity) is not None:
                    self._on_incident(
                        {
                            "session_id": self._session_id,
                            "type": "terminal_entry_fill",
                            "payload": _broker_fill_to_dict(fill),
                        }
                    )
                    self._contain_exposure("terminal_entry_fill")
                    raise RuntimeError("terminal entry fill reported additional executed quantity")
                return
            if fill.status not in {"partial", "filled"}:
                return
            if self._account.snapshot().open_position is not None:
                self._on_incident(
                    {
                        "session_id": self._session_id,
                        "type": "unexpected_additional_entry_fill",
                        "payload": _broker_fill_to_dict(fill),
                    }
                )
                self._contain_exposure("unexpected_additional_entry_fill")
                raise RuntimeError("additional entry fill arrived after position protection")
            if fill.status == "partial":
                self._on_incident(
                    {
                        "session_id": self._session_id,
                        "type": "partial_entry_fill",
                        "payload": _broker_fill_to_dict(fill),
                    }
                )
                self._contain_exposure("partial_entry_fill")
                raise RuntimeError("partial entry fill requires confirmed containment")
            synthetic = _broker_fill_to_paper_fill(fill)
            if synthetic is not None:
                self._on_open(synthetic)
            return
        if fill.role not in {"stop", "target", "flatten"}:
            return
        if fill.status in {"canceled", "expired"}:
            incident_type = (
                "protection_lost" if fill.role in {"stop", "target"} else "flatten_unconfirmed"
            )
            self._on_incident(
                {
                    "session_id": self._session_id,
                    "type": incident_type,
                    "payload": _broker_fill_to_dict(fill),
                }
            )
            self._contain_exposure(incident_type)
            raise RuntimeError(f"{fill.role} protective order became {fill.status}")
        if fill.status not in {"partial", "filled"}:
            return
        if fill.status == "partial":
            self._contain_exposure("partial_protective_fill")
            raise RuntimeError("partial protective fill requires reconciliation")
        synthetic = self._external_close_fill(fill)
        if synthetic is None:
            self._contain_exposure("invalid_protective_fill")
            raise RuntimeError("protective fill omitted price or quantity")
        self._cancel_working_orders()
        if fill.role == "flatten" and self._account.snapshot().open_position is None:
            self._pending_setup = None
            self._open_setup = None
            return
        self._on_close(synthetic)

    def _external_close_fill(self, fill: BrokerFill) -> Fill | None:
        if fill.quantity is None or fill.price is None:
            return None
        position = self._account.snapshot().open_position
        quantity = float(fill.quantity)
        price = float(fill.price)
        realized_pnl = fill.realized_pnl
        if realized_pnl is None and position is not None:
            sign = 1.0 if position.side == "buy" else -1.0
            realized_pnl = str((price - position.entry_price) * quantity * sign)
        kind = {
            "stop": "stop_loss",
            "target": "take_profit",
            "flatten": "manual_close",
        }[fill.role]
        return Fill(
            kind=kind,
            side=fill.side,
            price=price,
            quantity=quantity,
            timestamp_ms=fill.timestamp_ms,
            realized_pnl=float(realized_pnl or 0.0),
            commission=_venue_commission(fill),
            reference_price=price,
        )

    def _place_protection(
        self,
        setup: TradeSetup,
        fill: Fill,
        *,
        stop_price: float | None = None,
        target_price: float | None = None,
    ) -> None:
        stop_client_order_id = make_client_order_id(
            self._session_id,
            f"protect-{self._trade_id}",
            self._broker.target,
            "stop",
        )
        target_price = setup.take_profit if target_price is None else target_price
        target_client_order_id = (
            None
            if target_price is None
            else make_client_order_id(
                self._session_id,
                f"protect-{self._trade_id}",
                self._broker.target,
                "target",
            )
        )
        intent = ProtectiveOrderIntent(
            session_id=self._session_id,
            entry_client_order_id=self._last_entry_client_order_id,
            stop_client_order_id=stop_client_order_id,
            target_client_order_id=target_client_order_id,
            symbol=self._config.symbol,
            side=fill.side,
            quantity=str(fill.quantity),
            stop_price=str(setup.stop_loss if stop_price is None else stop_price),
            target_price=None if target_price is None else str(target_price),
            target=self._broker.target,
        )
        self._on_audit(
            {
                "session_id": self._session_id,
                "type": "protection_intent",
                "payload": {
                    "entry_client_order_id": intent.entry_client_order_id,
                    "stop_client_order_id": intent.stop_client_order_id,
                    "target_client_order_id": intent.target_client_order_id,
                    "target": intent.target,
                },
            }
        )
        try:
            acks = self._broker.place_protection(intent)
        except Exception:
            self._entries_halted = True
            self._broker_entries_halted = True
            self._on_incident(
                {
                    "session_id": self._session_id,
                    "type": "protection_unconfirmed",
                    "payload": {"acks": [], "reason": "submission_failed"},
                }
            )
            self._contain_exposure("protection_submission_failed")
            raise
        expected_client_order_ids = {
            intent.stop_client_order_id,
            intent.target_client_order_id,
        } - {None}
        confirmed_client_order_ids = {
            ack.client_order_id for ack in acks if ack.status in {"accepted", "filled"}
        }
        if (
            len(acks) != len(expected_client_order_ids)
            or confirmed_client_order_ids != expected_client_order_ids
        ):
            self._entries_halted = True
            self._broker_entries_halted = True
            self._on_incident(
                {
                    "session_id": self._session_id,
                    "type": "protection_unconfirmed",
                    "payload": {"acks": [_ack_to_dict(ack) for ack in acks]},
                }
            )
            self._contain_exposure("protection_unconfirmed")
            raise RuntimeError("protection could not be confirmed")
        self._on_audit(
            {
                "session_id": self._session_id,
                "type": "protection_confirmed",
                "payload": {"acks": [_ack_to_dict(ack) for ack in acks]},
            }
        )

    def _on_close(self, fill: Fill) -> None:
        record = self._trade_record(self._open_setup, fill)
        self._account.on_close(
            realized_pnl=fill.realized_pnl + fill.commission + fill.liquidation_fee,
            timestamp_ms=fill.timestamp_ms,
            reference_id=self._last_entry_client_order_id,
            record_ledger=not self._uses_broker_ledger,
        )
        if fill.commission and not self._uses_broker_ledger:
            self._account.on_fee(
                fill.commission,
                timestamp_ms=fill.timestamp_ms,
                reference_id=self._last_entry_client_order_id,
            )
        if fill.liquidation_fee and not self._uses_broker_ledger:
            self._account.on_liquidation_fee(
                fill.liquidation_fee,
                timestamp_ms=fill.timestamp_ms,
                reference_id=self._last_entry_client_order_id,
            )
        self._strategy.on_close_position(self._trade_id, {"pnl": record["pnl"]})
        self._complete_position_exit(_EXIT_COMPLETION.get(fill.kind, fill.kind), fill.timestamp_ms)
        self._open_setup = None
        self._open_entry_fill = None
        self._partial_exit_realized_pnl = 0.0
        self._partial_exit_commission = 0.0
        self._partial_exit_quantity = 0.0
        self._partial_exit_notional = 0.0
        self._partial_exit_spread_cost = 0.0
        self._partial_exit_slippage_cost = 0.0
        self._emit(
            EventType.TRADE_CLOSED,
            {
                "pnl": record["pnl"],
                "exit_price": fill.price,
                "exit_reason": record["reason"],
                "entry_price": record["entry_price"],
                "size": record["size"],
            },
        )
        self._on_trade(record)

    def _trade_record(self, setup: TradeSetup | None, fill: Fill) -> dict:
        direction = "long" if fill.side == "buy" else "short"
        reason = {
            "stop_loss": "sl",
            "take_profit": "tp",
            "signal": "signal",
            "manual_close": "manual",
            "liquidation": "liquidation",
        }.get(fill.kind, "other")
        # The record reports what actually filled, never the setup's request.
        entry = self._open_entry_fill
        entry_price = (
            entry.price if entry is not None else (setup.entry_price if setup else fill.price)
        )
        entry_commission = entry.commission if entry is not None else 0.0
        exit_quantity = self._partial_exit_quantity + fill.quantity
        exit_price = (
            (self._partial_exit_notional + fill.price * fill.quantity) / exit_quantity
            if exit_quantity
            else fill.price
        )
        exit_commission = self._partial_exit_commission + fill.commission
        exit_realized = self._partial_exit_realized_pnl + fill.realized_pnl
        sign = 1.0 if fill.side == "buy" else -1.0
        gross = (exit_price - entry_price) * exit_quantity * sign
        net = exit_realized - entry_commission
        return {
            "trade_id": f"{self._session_id}:trade:{self._trade_id}",
            "entry_order_id": self._last_entry_client_order_id,
            "decision_context": deepcopy(self._open_decision_context),
            "entry_time": _iso(self._open_entry_ts),
            "exit_time": _iso(fill.timestamp_ms),
            "direction": direction,
            "entry_price": entry_price,
            "entry_reference_price": entry.reference_price if entry is not None else None,
            "exit_price": exit_price,
            "exit_reference_price": fill.reference_price,
            "size": exit_quantity,
            "pnl": net,
            "gross_price_pnl": gross,
            "commission": entry_commission + exit_commission,
            "liquidation_fee": fill.liquidation_fee,
            "execution_costs": {
                "spread_cost": (entry.spread_cost if entry is not None else 0.0)
                + fill.spread_cost
                + self._partial_exit_spread_cost,
                "slippage_cost": (entry.slippage_cost if entry is not None else 0.0)
                + fill.slippage_cost
                + self._partial_exit_slippage_cost,
                "commission": entry_commission + exit_commission,
                "liquidation_fee": fill.liquidation_fee,
            },
            "pnl_pct": (net / (entry_price * exit_quantity) * 100.0)
            if entry_price and exit_quantity
            else 0.0,
            "reason": reason,
            "exit_reason_text": {
                "stop_loss": "Stop Loss",
                "take_profit": "Take Profit",
                "signal": "Signal",
                "manual_close": "Session stop",
                "liquidation": "Liquidation",
            }.get(fill.kind, "Other"),
            "execution_profile": getattr(
                self._broker, "resolved_metadata", self._profile.as_config()
            ),
            "run_identity": self._run_identity(),
        }

    @serialized_spot()
    def _finalize(self, *, require_confirmation: bool = True, end_of_data: bool = False) -> None:
        if self._spot is not None:
            if self._spot.controls.terminal:
                self._emit_status(terminal=True)
                return
            # On any prior uncertainty the host must reconcile; finalization
            # must never turn an exception into another automatic mutation.
            if not self._spot.uncertain and not self._spot.flat_confirmed:
                self._spot.close()
                self._sync_spot_position()
            self._emit_status(terminal=True)
            if require_confirmation and not self._spot.flat_confirmed and not self._spot.dust_only:
                raise RuntimeError("Spot closure unconfirmed")
            return
        retain = end_of_data and self._config.end_of_data_policy == "mark_at_last_close"
        self._terminal_policy = "mark_at_last_close" if retain else "flatten_at_last_close"
        position = self._broker_position()
        if self._broker.target != "paper":
            if (
                self._broker_pending()
                or position is not None
                or (self._containment_attempted and self._containment_confirmed is not True)
            ):
                self._contain_exposure("session_finalize", retry=True)
            self._emit_status(terminal=True)
            if require_confirmation and self._containment_confirmed is False:
                raise RuntimeError("sandbox containment could not be confirmed")
            return

        if self._broker_pending():
            self._cancel_working_orders()
            self._external_entry_pending = False
            self._pending_setup = None
        if position is not None and not retain:
            ts = self._window.ts[-1] if self._window.ts else 0
            price = self._window.c[-1] if self._window.c else 0.0
            fill = self._broker.flatten(ts_ms=ts, price=price)
            if fill is not None:
                self._on_close(fill)
        self._poll_broker_fills()
        self._emit_status(terminal=True)

    def _cancel_working_orders(self) -> bool:
        broker_pending_before = bool(getattr(self._broker, "pending", False))
        engine_pending_before = self._external_entry_pending
        protected_position_before = (
            self._broker.target != "paper" and self._account.snapshot().open_position is not None
        )
        try:
            acks = self._broker.cancel_all(self._config.symbol, self._session_id)
            for ack in acks:
                self._on_order_ack(_ack_to_dict(ack))
        except Exception as exc:
            self._on_incident(
                {
                    "session_id": self._session_id,
                    "type": "cancel_failed",
                    "payload": {"error": safe_exception_message(exc)},
                }
            )
            return False
        if any(ack.status not in {"canceled", "filled"} for ack in acks):
            return False
        if bool(getattr(self._broker, "pending", False)):
            return False
        if (
            (engine_pending_before and not broker_pending_before) or protected_position_before
        ) and not acks:
            return False
        return True

    @serialized_spot()
    def _contain_exposure(self, reason: str, *, retry: bool = False) -> None:
        if self._spot is not None:
            if self._spot.controls.terminal:
                return
            self._spot.halted = True
            self._spot.uncertain = True
            self._spot.ready = False
            self._sync_spot_position()
            return
        if (
            self._containment_confirmed is True
            or self._containment_in_progress
            or (self._containment_attempted and not retry)
        ):
            return
        self._containment_attempted = True
        self._containment_in_progress = True
        self._entries_halted = True
        self._broker_entries_halted = True
        try:
            cancel_confirmed = self._cancel_working_orders()
            self._external_entry_pending = False
            flatten_confirmed = False
            try:
                ack = self._broker.flatten(self._config.symbol, self._session_id)
                if isinstance(ack, BrokerOrderAck):
                    self._on_order_ack(_ack_to_dict(ack))
                    flatten_confirmed = ack.status == "filled"
                close_fill_confirmed = self._drain_containment_fills()
                flat_after_drain = self._broker_position() is None
                if ack is None:
                    flatten_confirmed = flat_after_drain
                elif close_fill_confirmed:
                    flatten_confirmed = True
            except Exception as exc:
                self._on_incident(
                    {
                        "session_id": self._session_id,
                        "type": "flatten_failed",
                        "payload": {
                            "reason": reason,
                            "error": safe_exception_message(exc),
                        },
                    }
                )
            flat = self._broker_position() is None
            self._containment_confirmed = cancel_confirmed and flatten_confirmed and flat
            if not self._containment_confirmed:
                self._on_incident(
                    {
                        "session_id": self._session_id,
                        "type": "containment_unconfirmed",
                        "payload": {
                            "reason": reason,
                            "cancel_confirmed": cancel_confirmed,
                            "flatten_confirmed": flatten_confirmed,
                            "flat": flat,
                        },
                    }
                )
        finally:
            self._containment_in_progress = False

    def _drain_containment_fills(self) -> bool:
        close_fill_confirmed = False
        for fill in self._broker.poll_fills(self._session_id):
            self._on_fill(_broker_fill_to_dict(fill))
            if fill.role not in {"stop", "target", "flatten"} or fill.status != "filled":
                continue
            synthetic = self._external_close_fill(fill)
            if synthetic is None:
                continue
            close_fill_confirmed = True
            if self._account.snapshot().open_position is not None:
                self._on_close(synthetic)
        return close_fill_confirmed

    def _inject_state(self, ts, o, h, low, c, v) -> None:
        s = self._strategy
        s.close, s.high, s.low, s.open, s.volume = c, h, low, o, v
        s.bar_index = self._bar_index
        s.timestamp_ms = ts
        s.decision_timestamp_ms = ts + timeframe_ms(self._config.timeframe)
        s.history_start_ms = self._window.ts[0]
        s.closes = np.array(self._window.c, dtype=float)
        s.highs = np.array(self._window.h, dtype=float)
        s.lows = np.array(self._window.low, dtype=float)
        s.opens = np.array(self._window.o, dtype=float)
        s.volumes = np.array(self._window.v, dtype=float)
        if self._config.higher_timeframe is None:
            self._higher_timeframe_available = False
            s.htf_closes = s.htf_highs = s.htf_lows = s.htf_opens = s.htf_volumes = None
        else:
            source = np.column_stack(
                (
                    self._window.ts,
                    self._window.o,
                    self._window.h,
                    self._window.low,
                    self._window.c,
                    self._window.v,
                )
            )
            higher = confirmed_higher_timeframe_bars(
                source,
                source_timeframe=self._config.timeframe,
                target_timeframe=self._config.higher_timeframe,
                decision_time_ms=ts + timeframe_ms(self._config.timeframe),
            )
            if higher.size == 0:
                self._higher_timeframe_available = False
                s.htf_closes = s.htf_highs = s.htf_lows = s.htf_opens = s.htf_volumes = None
            else:
                self._higher_timeframe_available = True
                s.htf_opens = higher[:, 1].copy()
                s.htf_highs = higher[:, 2].copy()
                s.htf_lows = higher[:, 3].copy()
                s.htf_closes = higher[:, 4].copy()
                s.htf_volumes = higher[:, 5].copy()
        s.account_value = self._broker_equity()
        pos = self._broker_position()
        s.position_size = float(pos.quantity) if pos else 0.0
        s.position_direction = None if pos is None else ("long" if pos.side == "buy" else "short")

    def _emit(self, event_type: EventType, payload: dict) -> None:
        ts = self._window.ts[-1] if self._window.ts else 0
        ev = EngineEvent(
            event_type=event_type,
            bar_index=self._bar_index,
            timestamp_ms=ts,
            payload=payload,
        )
        self._on_event(
            {
                "event_type": ev.event_type.value,
                "bar_index": ev.bar_index,
                "timestamp_ms": ev.timestamp_ms,
                "payload": ev.payload,
            }
        )

    def _emit_bar(self, ts, o, h, low, c, v) -> None:
        self._on_bar(
            {
                "ts": ts,
                "open": o,
                "high": h,
                "low": low,
                "close": c,
                "volume": v,
                "equity": self._broker_equity(),
                "unrealized_pnl": self._broker_equity() - self._broker_balance(),
            }
        )

    def _emit_status(self, *, terminal: bool = False) -> None:
        self._record_account()
        snap = self._account.snapshot()
        pos = self._broker_position()
        complete_valuation = self._spot is None or self.spot_account["valuation_complete"]
        risk_continuity = self._spot is None or not self._spot.restored
        self._on_status(
            {
                "entries_halted": self._entries_halted,
                "metrics": {
                    "equity": snap.equity,
                    "balance": snap.balance,
                    "realized_pnl": snap.realized_pnl if complete_valuation else None,
                    "unrealized_pnl": snap.unrealized_pnl,
                    "daily_pnl": snap.daily_pnl if risk_continuity and complete_valuation else None,
                    "daily_loss_pct": snap.daily_loss_pct
                    if risk_continuity and complete_valuation
                    else None,
                    "drawdown_pct": snap.drawdown_pct
                    if risk_continuity and complete_valuation
                    else None,
                    "fees": snap.fees if complete_valuation else None,
                    "funding": snap.funding,
                    "trade_realized_pnl": snap.trade_realized_pnl,
                },
                "open_position": None
                if pos is None
                else {
                    "side": pos.side,
                    "entry_price": pos.entry_price,
                    "quantity": pos.quantity,
                    "current_stop": getattr(pos, "stop_price", getattr(pos, "current_stop", None)),
                    "take_profit": getattr(
                        pos,
                        "target_price",
                        self._open_setup.take_profit if self._open_setup is not None else None,
                    ),
                },
                "bars_processed": self._bar_index,
                "run_identity": self._run_identity(),
                "execution_profile": self._spot_execution_metadata()
                if self._spot is not None
                else getattr(self._broker, "resolved_metadata", self._profile.as_config()),
                "margin_used": snap.margin_used,
                "free_margin": self.spot_account["available_quote_cash"]
                if self._spot is not None
                else snap.free_margin,
                "higher_timeframe": {
                    "configured": self._config.higher_timeframe,
                    "required": self._config.requires_higher_timeframe,
                    "available": self._higher_timeframe_available,
                },
                "containment_attempted": self._containment_attempted,
                "containment_confirmed": self._containment_confirmed,
                "terminal": terminal,
                **({"spot_account": self.spot_account} if self._spot is not None else {}),
            }
        )

    def _broker_equity(self) -> float:
        if self._broker.target == "paper":
            return float(self._broker.equity)
        snap = self._account.snapshot()
        position = snap.open_position
        if position is None or not self._window.c:
            return snap.balance
        close = self._window.c[-1]
        sign = 1.0 if position.side == "buy" else -1.0
        return snap.balance + (close - position.entry_price) * position.quantity * sign

    def _broker_balance(self) -> float:
        if self._broker.target == "paper":
            return float(self._broker.balance)
        return self._account.snapshot().balance

    def _broker_position(self):
        if self._spot is not None:
            return self._account.snapshot().open_position
        broker_position = getattr(self._broker, "position", None)
        return broker_position or self._account.snapshot().open_position

    def _broker_pending(self) -> bool:
        if self._spot is not None:
            return self._spot.pending
        return self._external_entry_pending or bool(getattr(self._broker, "pending", False))


_LIVE_JSON_ATTRIBUTES = (
    "_spot",
    "_journal",
    "_on_fill",
    "_spot_fill_delivery",
    "_on_order_intent",
    "_on_order_ack",
    "_on_trade",
    "_cashflow_fill_ids",
)
_LIVE_JSON_METHODS = tuple(
    (name, _source_function(vars(LiveEngine)[name]))
    for name in ("_spot_emit", "_spot_emit_owned", "_record_callback")
)
_FILL_DELIVERY_CODE = next(
    value
    for value in LiveEngine._record_callback.__code__.co_consts
    if type(value) is CodeType and value.co_name == "deliver"
)
_FILL_DELIVERY_GLOBALS = globals()


def _source_fill_delivery(owner, delivery):
    if not _source_owned_methods(
        owner, LiveEngine, _LIVE_JSON_METHODS, attributes=_LIVE_JSON_ATTRIBUTES
    ):
        return False
    if (
        type(delivery) is not FunctionType
        or delivery.__code__ is not _FILL_DELIVERY_CODE
        or delivery.__globals__ is not _FILL_DELIVERY_GLOBALS
    ):
        return False
    try:
        cells = dict(zip(_FILL_DELIVERY_CODE.co_freevars, delivery.__closure__, strict=True))
        return (
            cells["self"].cell_contents is owner
            and type(cells["kind"].cell_contents) is str
            and cells["kind"].cell_contents == "fill"
        )
    except (TypeError, ValueError, RecursionError):
        return False


_declare_native_emitter(LiveEngine, LiveEngine._spot_emit_owned)


def _positive_float(value: object) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed
