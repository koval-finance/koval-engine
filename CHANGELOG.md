# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). While the version is below 1.0, the public API may change in a minor release.

## [Unreleased]

### Documentation

- The README is shorter: Status describes only the current release and has a table of
  what runs on each broker. The details moved to `agents_docs/`.
- The package description and keywords now match the GitHub About panel. The release
  process has rules that keep the README and the panel current.

## [0.12.13] - 2026-12-25

### Added

- `SpotVenueSessionV1` runs `exec.spot_grid` and `exec.spot_dca` on Spot Testnet with the
  decisions of `SpotPaperSessionV1`. The host injects a broker with the protocol
  `SpotVenueBroker` (`apply`, `poll`, `reconcile`); the engine still has no transport.
  The broker gets the complete wanted state as a `SpotVenueBookV1`: one market order,
  the bids, the targets and one stop (`SpotVenueStopV1`) for all sellable coins. An
  unknown result stops all writes until a complete reconciliation. Production is refused.
- Binding mode `binance_spot_testnet`, event status `covered` for a target that is not at
  the exchange because the stop holds its coins, and observation `unknown_outcome`.
- `read_spot_state` and `read_spot_journal` open documents of 0.12.12 and of this version
  for a report.
- `compare_spot_execution_reports` compares the decisions of a paper and a Testnet report.
- `spot_execution_report()["history"]` counts all orders, fills, trace rows and equity
  points of a session and says which rows the report still holds. Orders in the report
  have the new fields `first_fill_price`, `trade_ids` and `closed_bar`; lots have
  `closed_bar`.
- Four shared fixtures: `grid_start_refusal`, `covered_target`, `split_stop` and
  `unknown_apply`. The 16 released files are unchanged.

### Changed

- **A Grid start that cannot be followed is a recorded refusal in paper and in
  backtests.** Before, a start signal outside the range, without a free bid or without
  enough cash ended the run with an error. Now the phase stays `idle`,
  `basket.refusal_reason` is `grid_outside_range`, `grid_no_free_bid` or
  `grid_insufficient_cash`, and the next signal tries again.
- A paper Grid/DCA session is bounded: 1000 candles with 20 slots need about 30 MB of
  journal and 0.03 seconds for the last candle. State and paper reports keep the rows of
  the last 200 candles and everything that is open; totals and money cover the whole
  session. A backtest report stays complete. Older duplicates are refused as stale.
- The paper journal is `koval_spot_paper_journal_v2` and the state is
  `koval_spot_session_state_v2`. `restore_state` also takes a `checkpoint` record. A v1
  state or journal can be read but not continued: finish such a session with 0.12.12.
  The hash of a v2 envelope is not `spot_content_hash(envelope["state"])`; a host verifies
  an envelope of either version with `read_spot_state(envelope)`.
- A closed candle at or below the stop price triggers the stop, and executions that a
  reconciliation delivers count like any other.

### Fixed

- A DCA session or backtest could end with `SELL exceeds attributed lot inventory`, or
  with a validation error for a lot cost of -1e-254, after a target was filled in parts.
  Both were rounding residues of a proportional sale. A lot or basket that is sold whole
  now releases its whole cost.

Limits: the Testnet session is tested with a scripted exchange, which proves no venue
behavior. The stop, the targets and the size limits of a real exchange are arranged by
the host's broker.

## [0.12.12] - 2026-12-25

### Added

- The built-in paper broker runs `exec.position_exit` and
  `take_profit_mode="disabled"`, alone and together with `trail_pct`. An exit is decided
  on a closed candle and sold at the next open, where a stop or target that the open
  already crossed comes first. `LiveEngine.paper_capabilities()` adds
  `optional_take_profit_v1` and `position_exit_v1`. Both need Binance Spot and
  `paper_ohlcv_realistic_v2` with leverage 1; anything else is refused with
  `position management requires`.
- An injected Spot Testnet v1 broker runs `trail_pct`, a disabled take profit and one
  `exec.position_exit`, in every combination. `LiveEngine.spot_testnet_capabilities()`
  adds the same two features.
- `replace_spot_protection(intent, previous)` on the injected Spot broker (protocol
  `TrailingSpotBroker`), required only when the graph has `trail_pct`. A broker without it
  is refused with `missing Spot broker method`.
- `LiveEngine.resume_spot(state, records)` continues a Testnet strategy after a restart.
  It replays the session's records without a broker call and refuses a journal that the
  strategy would not have written, with `strategy state differs from the journal`.
- Journal records `position_exit_intent` and `position_exit_result`. A sale for a signal
  has the fill role `flatten` with `metadata["kind"] == "signal"`, and its trade has the
  reason `signal`. A failed stop replacement is an incident and a trade reason
  `protection_replace_failed`.

### Changed

- `ProtectiveOrderIntent.target_client_order_id` and `target_price`, and
  `SpotProtection.order_list_id`, `target_client_order_id` and `target_price`, are
  `str | None`. All are `None` for a single stop, as is `BrokerOrderIntent.target_price`
  of an entry without a target. Records of graphs with a target do not change.
- `spot_execution_capabilities()["unsupported"]` names `production trailing`,
  `production disabled take profit` and `production position exits` instead of
  `trailing` and `position exits`.

Limits: the Testnet tests use a scripted broker and prove no venue behavior. Production
refuses all three features as before, and `restore_spot` still only supervises.

## [0.12.11] - 2026-12-25

### Added

- An explicitly injected Spot Testnet v1 broker runs every graph that only changes when
  to enter: numeric, condition and level graphs (`numeric_values_v1`), and the scoring
  chain that ends in `interp.signal_emitter`. The order is unchanged: one market BUY,
  then one fixed linked stop/target. `LiveEngine.spot_testnet_capabilities()` reports
  what this path executes. Numeric graphs need the paper scope without its cost profile;
  anything else is refused with `numeric Spot Testnet scope requires`.
- A short signal on Spot Testnet emits `ORDER_REJECTED` with reason
  `spot_short_unsupported` before the `spot_testnet_entry_admission` callback, an order
  intent or a broker call. The session continues and a later long can enter.

### Changed

- `condition_capabilities()["modes"]` and `level_capabilities()["execution_modes"]`
  are now `["historical", "paper", "binance_spot_testnet"]`, and
  `binance_spot_testnet` left both `unsupported_modes` lists. Hosts that compare these
  two reports must accept the new values.
- `spot_execution_capabilities()["unsupported"]` names `production numeric/state nodes`
  and `production scoring chain` instead of `numeric/state nodes`.

Limits: the engine tests use a scripted broker and prove no venue behavior; Testnet
candles are not real market candles; production still refuses numeric, condition and
level graphs and a scoring chain without a direction gate. Restoring a Testnet session
still only supervises and closes its position.

## [0.12.10] - 2026-12-25

### Added

- The built-in paper broker runs graphs that require `numeric_values_v1`: numeric
  sources, comparisons, crossings, distances, held conditions, condition edges and
  frozen level setups. `LiveEngine.paper_capabilities()` reports what paper executes:
  `numeric_values_v1` and `runtime_boundaries_v1`.
  Numeric paper accepts Binance Spot, the primary timeframe,
  `paper_ohlcv_realistic_v2` with leverage 1, and the default `max_window` of 1000
  candles; anything else is refused with `numeric paper scope`. Testnet,
  sandbox, production and every other injected broker still refuse these graphs
  without accessing the broker.

### Changed

- `condition_capabilities()["modes"]` and `level_capabilities()["execution_modes"]`
  are now `["historical", "paper"]`, and `paper` left both `unsupported_modes` lists.
  Hosts that compare these reports field by field must accept the new values.
- `LiveEngine` gives every strategy its timeframe and the opening timestamp of the
  oldest retained candle. Records of existing graphs do not change.

## [0.12.9] - 2026-12-23

### Added

- Optional `spot_testnet_entry_admission` callback for an explicitly injected
  Spot Testnet broker with a synchronous archive. It receives a detached proposed
  intent before any entry decision or intent is recorded. `False` records
  `no_entry` with reason `entry_market_not_ready` and leaves later bars free to
  enter; a non-bool result or an exception fails closed before any broker call.
- Experimental complete batch archive reconstruction from authoritative native
  records/head through the original financial verifier. Preserves canonical
  archive identity and recorded controls; incomplete prefixes remain separate.
- Experimental batch execution-state DATA port for host baseline and inspection
  reads, including during synchronous byte acknowledgements. It retains the
  original engine's facts and previous acknowledged head, refuses opaque inputs
  and owner/state changes, and does not replace full archive export or restore.
- Experimental optional phase-admission v2 records deferred candles when their
  financial observation budget is pending. Input is retained once, strategy
  decisions are not replayed, entries stay halted and account marks stay stale
  until observation. Original phase v1 and finalization behavior are preserved.
- Experimental, explicitly selected production phase admission before close,
  after protection ACK, and after SELL ACK. Durable inhibited pending results
  preserve original attempts and full archive/restore facts. Host rate allocation
  and app adoption remain separate. The explicit batch-observation combination
  retains native phase heads, mandatory state ACKs, original public controls and
  linked full/prefix recovery with new entries inhibited. Legacy batch-only
  recovery stays read-only; unsupported interrupted control tails stay refused.
- Optional synchronous per-observation production record sink. Its engine,
  thread and invocation lifetime retain original archive/journal ACK ordering;
  old delivery callbacks cannot borrow another call. Constructor defaults and
  Testnet behavior are unchanged; asynchronous acknowledgements are refused.
- Optional paired poll and reconciliation callbacks for the same production
  observation. They run once in order, with the original fill ACKs between
  them, and expire with that serialized invocation. Default broker behavior and
  original financial and report validation remain unchanged.
- Complete immutable production Spot archive input with explicit byte/record/read
  ceilings, original full journal and financial verification, and a separately
  authoritative host hook. Public restore reuses the existing ledger/account,
  retains full original segments and fences callback mutations before replay.
  The dictionary API and entry-inhibited recovery semantics remain unchanged.

### Fixed

- Reuse immediate production JSON source proof across native report/state
  handoffs while retaining complete records, hash definitions and independent
  copies. Original methods, DTO definitions, copy dispatch and callback closure
  checks preserve unsafe fallback and recursion behavior. Replaced handlers
  keep their old signatures; no proof survives an opaque pre-journal hook.
  Individual fills retain the complete original JSON selector: full-workload
  measurements rejected the more expensive per-fill proof transfer.
- Cover native export compatibility at selector audit boundaries, original
  vector/empty-field transformations and projected-region recursion limits.
  Selection and projection remain separate; a fused candidate failed parity.
- Retain selector alias/audit and heap-class lifetime export regressions after
  withdrawing a type-cache experiment. Its initial class retention changed
  fallback output; the corrected candidate showed no useful full-workload gain.
  The original 10000-event full-observe two-second criterion remains unmet.
- Reject opaque typed-restore fence values before truth tests, arithmetic,
  snapshot construction or equality, including journal context/checkpoint
  fields and account state. Inspect owner types before dependent fields and
  poison source-owned stored flags directly, never a rejected owner setter or
  instance callback. The existing dictionary restore path is unchanged.
- Stop treating an injected Spot order filled across several trades as a partial
  fill. Only an order whose last delta in a batch is not `filled` latches entries.
- Finish a trade whose exit leaves only sub-step dust: no further cancel or SELL,
  no closure failure on Stop, an `on_trade` record with `flat_confirmed=False` and
  additive `spot_account["dust_only"]`. Trade record keys are unchanged. Dust still
  halts additions and never satisfies `closed_flat`.
- Keep entries available after `observe_spot()` reads a valid protected position.
- Refuse an unaffordable injected Spot signal before send with `ORDER_REJECTED`
  `insufficient_margin`, as paper does, instead of ending the session.
- Emit `SIGNAL_DETECTED` and `ORDER_PLACED` for injected Spot entries.
- `koval validate` and `koval backtest` report a non-object JSON document instead
  of raising `AttributeError`. `SECURITY.md` names the supported `0.12.x` series.
- Validate injected Spot fills without copying accumulated ledgers or scanning
  historical fills and cash entries for each delta. Gross entry quantities are
  derived from committed events and rebuilt during the existing restore path.
- Keep fill journal/callback acknowledgement ahead of live account mutation;
  stale or failed prepared commits require restoration into a fresh instance.
  Financial formulas, event/archive schemas and transport boundaries are unchanged.
- Avoid expanding report fills that observation hashes exclude, and avoid
  copying already detached state exports a second time before journal delivery.
- Remove redundant native fill handoff copies while retaining callback/journal
  isolation. Select from original DTO graphs; opaque copy hooks and subclasses
  retain legacy delivery and complete export copying.
- Specialize proved native Spot DTO projections without generic per-leaf copy
  or recursive scalar dispatch, retaining every field, collection type/order,
  atomic identity and independent aliases across supported Python versions.
- Accelerate proved builtin journal/archive copies with a local binary roundtrip;
  retain separate copy/ACK boundaries and legacy deepcopy for custom inputs.
- Retain private native archive snapshots as detached internal bytes until
  export. Public archives still contain every original record; an opaque record
  permanently restores the current segment's original whole-list copy behavior.
- Snapshot exact native Spot fills by copying their metadata and complete fee
  tuple independently; reuse that immediate proof without rescanning the fill.
- Fence prepared fills against ledger changes made by an opaque snapshot copy
  hook, retaining the original revision and position before copying.
- Require complete declared DTO layouts for native projections, including
  nested records; instance field-declaration overrides retain legacy copying.
- Hand detached native reconciliation projections directly to the existing
  journal boundary, retaining its independent copies and acknowledgement.
- Suppress observation-finally event publication after storage acknowledgement
  failure, preserving the last acknowledged journal head and event identities.
- Revalidate a recorded protection receipt before its quantity step can classify
  residual inventory as dust. Rejected receipts remain in the original archive
  and never suppress containment of an ordinary position.
- Reuse complete detached native export vectors within the same observation
  hash calculation, without a retained cache or changed hash/archive definition.
- Avoid redundant JSON normalization for stable owned journal/hash inputs with
  equivalent native encoding; retain the original conversion for custom values.
- Validate native scalar leaves without recursive per-value dispatch, retaining
  complete container/DTO ownership, finite-value checks and unsafe fallbacks.
- Reuse a complete native journal-source proof for the immediate hash, while
  preserving separate payload/context copies and the original hook fallback.

### Compatibility and limits

- The engine protocol remains 2, injected Spot Testnet remains v1 and production
  Spot remains v2. Runtime dependencies, built-in factory modes and the sandbox
  transport allowlist are unchanged. No production transport is added.
- Injected Spot hosts see an additional `spot_account["dust_only"]` field and
  additional `SIGNAL_DETECTED`, `ORDER_PLACED` and `ORDER_REJECTED` events without
  opting in, and `spot_execution_capabilities()` gains
  `production_archive_input_version`. Hosts that check exact key sets or event
  types must admit them.
- The batch-observation and phase-admission profiles are experimental, off unless
  selected at construction, and not advertised by capability discovery. Their
  interfaces may change in a later 0.12.x release.
- Offline conformance does not establish application/plugin adoption,
  authenticated venue acceptance, host crash durability or trading permission.

## [0.12.8] - 2026-10-29

### Added

- Explicit transport-free Binance cash Spot production identity and versioned
  capability declaration, with copied account/state and strict execution context.
- Public entry halt, read-only observation, bounded supervision, separately
  host-authorized residual disposal and immutable terminal custody controls.
- Verified production archive restoration with permanent entry inhibition,
  original IDs/receipts, exact fee accounting and unchanged Testnet defaults.
  Built-in factory modes, sandbox transport restrictions and dependencies are unchanged.

### Compatibility and limits

- The engine protocol remains 2. The injected Spot Testnet contract remains v1;
  production v2 requires explicit matching account, session, software and claim
  bindings, durable host storage and separately verified host authority.
- The production port supports one cash long-only, 1x MARKET entry and one fixed
  linked stop/target bracket. It supplies no transport or credentials and does
  not enable production through the built-in factory or CLI.
- Offline conformance does not establish application/plugin adoption,
  authenticated venue acceptance, host crash durability or trading permission.

## [0.12.7] - 2026-10-25

### Added

- Add strict frozen historical `LevelSnapshotV1` and `state.level_setup` for later
  sweep reclaim, breakout retest and breakout opportunities with inclusive expiry,
  invalidation priority and consume-once lifecycle.
- Add validated bounded post-bar level checkpoints, original arming evidence,
  separate versioned semantic/history reports and portable literal/graph scenarios.
  Adapter execution/resume remains unverified; no operational mode is enabled.
- Primary historical ADX (one shared Wilder calculation) and relative volume
  measurements, strict bounded consecutive-condition hold and rising-edge nodes.
- Versioned historical condition schema/formula/state discovery and DAG replay-prefix reporting
  separate from retained source history, with strict config-bound snapshots and
  portable literal value/hold/edge/evidence/suffix fixtures. Existing scalar
  formulas, graph dumps, host capability negotiation and state envelope remain
  unchanged. Extended physical demand above 1000 rows refuses; temporal latency can
  exceed 1000. No adapter, paper, Testnet or live execution support is certified.
- Versioned primary historical numeric values and conditions, typed comparisons,
  crossings, signed distances and an explicit condition policy bridge, guarded
  by the `numeric_values_v1` host capability.
- Native bounded price-drop Spot DCA with shared average-price target and fixed
  arithmetic buy-first Spot Grid, through separate typed recipe terminals.
- Versioned cash-funded multi-order contracts, per-order and cycle reservations,
  actual fill/fee/lot attribution, cancel/replace and terminal reconciliation
  barriers, checksummed state restore and independent session state.
- Dedicated Spot paper session with explicit causal OHLC/cost policy, shared
  volume limits, partial fills, expiry, visible dust and hold/flatten behavior.
  Legacy broker and Spot Testnet v1 execution remain unchanged and refuse recipes.
- Checksummed JSON acceptance fixtures for independent historical-adapter adoption,
  including accounting controls, nonzero fees, gaps, partial fills and cancel races.
  No transport, real-money route or additional runtime dependency is added.

### Fixed

- Reject incomplete or incoherent crossing history when restoring historical
  level graphs, before mutating state, so the next crossing is not silently lost.
- Reject condition-graph checkpoints whose envelope cursor or complete reducer
  state disagrees with the completed bar, preventing skipped decisions on resume.

## [0.12.6] - 2026-10-21

### Added

- Explicitly injected Binance Spot Testnet broker contract, using the existing
  LiveEngine evaluator with long-only, 1x market entry and fixed linked stop/target
  protection. The built-in broker factory still rejects this target.
- Decimal external Spot cash/inventory accounting, base/quote commissions and
  explicit unavailable third-asset fee valuation; available quote reservations,
  net inventory protection, bounded host rounding and visible residual dust.
- Public Spot account snapshots, durable exposure-state restore and fresh venue
  reconciliation. Recovery supervises/closes exposure with additions halted;
  it does not replay historical entries or resume hidden evaluator state.
- Deterministic coverage for partial fills, OCO/cancellation races, uncertain
  submissions, callback failure and idempotent terminal events. No transport,
  credentials, production execution path or runtime dependency is added.

### Fixed

- Binance Spot OHLCV pagination now caps pages at the venue's 1,000-row limit
  and continues fetching longer ranges instead of treating a full Spot page
  as the end of history.
- Polling feeds propagate order-supervision failures immediately rather than
  retrying them as market-data outages, and stop before emitting more buffered
  candles once a stop is requested.
- Daily risk baselines retain the previous equity mark across UTC midnight,
  including when a full close or commission updates current equity first.
  An older candle delivered after a newer Spot fill cannot rewind the risk day
  and erase its loss. First-bar losses remain visible to strategy risk gates.
- Already-working paper take-profit orders crossed at the opening price execute
  before later intrabar stop touches. Intrabar entries cannot reuse the earlier
  opening price for an exit. Unknown intrabar ordering remains stop-first.
- Injected Spot events reject malformed timestamps, roles and sides before
  durable accounting. Zero-quantity terminal prices never supply equity marks.
- Spot fill archive/callback identifiers include the unique journal segment,
  preventing collisions between distinct executions before and after recovery.
  Paper and Futures fill identifier formats are unchanged.
- Spot position projections now use authoritative Decimal totals after each
  execution. Tiny genuine residual inventory and cost survive near-full sales,
  repeated entry deltas and restore instead of being rejected by float rounding.
  The private Decimal context also preserves residuals at the admitted numeric
  bounds instead of rounding a partial sale to a false flat balance.

### Compatibility and limits

- The engine protocol remains 2, and the six runtime dependencies are unchanged.
  The built-in factory still allows only `paper` and `binance_sandbox`.
- Corrected daily risk baselines and paper protection chronology can change
  simulated results. Reproduction requires the exact engine and plugin builds,
  not only the execution-profile name.
- The injected Spot contract requires a host-owned gateway and durable storage.
  Offline tests do not establish authenticated Testnet acceptance, plugin or
  application adoption, or real-money execution support.

## [0.12.5] - 2026-10-08

### Fixed

- Spot paper account availability and entry affordability now use unspent
  quote cash (`balance - margin_used`), so unrealized base-asset PnL changes
  equity without changing purchase capacity. Affordable carried entry
  remainders no longer fail because of an unrealized loss; unrealized gains
  cannot fund purchases beyond quote cash.
- `PlatformAccountState` accepts a canonicalized `market` keyword, supplied
  by LiveEngine. Its snapshots and reconciliation, PaperBroker reconciliation,
  and `AccountLedger.reconcile(market=...)` use the same Spot cash convention.
  The omitted market retains Futures behavior (`equity - margin_used`).

## [0.12.4] - 2026-10-04

This release includes the previously unpublished 0.12.3 and 0.12.4 candidate
changes. The previous public release is 0.12.2.

### Added

- Historical `exec.position_exit` terminal with one `condition` policy input and
  separate `PositionExitRequest` output on `exit`. It requests a full market
  close of the identified current long, preserving exit evidence independently
  of entry. Position identity and default exit/capability strategy hooks preserve
  old callers. GraphStrategy shares one cached evaluation per candle.
- Explicit `take_profit_mode=bracket|disabled` on the native order constructor,
  `OrderRequest` and `TradeSetup`. Disabled emits no target and rejects a
  conflicting TP. Missing/default bracket keeps RR fallback and is omitted from
  parameter/order dumps to preserve legacy serialized graphs and hashes.
- Graph-derived `position_exit_v1` / `optional_take_profit_v1` requirements in
  historical negotiation. MIT LiveEngine rejects both before feed, broker or
  session effects. Historical plugin execution is required separately; this
  does not enable live paper or sandbox position management.

- `exec.order_constructor` accepts an optional `trail_pct` (`> 0` and `< 100`).
  When it is set on a native typed graph, `GraphStrategy.on_sl_update` trails the
  stop from the bar close with the existing `trailing_stop_price` helper: a long
  stop only rises, a short stop only falls, and the hook returns `None` when the
  stop does not move. The initial stop still comes from `sl_pct`, and position
  size and the take-profit are unchanged. The order carries the value in
  `OrderRequest.metadata["trail_pct"]`, and decision evidence records it in the
  node's params. With `trail_pct` unset, serialized parameters, order metadata
  and evidence are unchanged, so saved graphs keep their hashes.
- A graph that sets `trail_pct` and also carries a legacy `dynamic_exit` block
  is rejected with `GraphValidationError`. Legacy `exit.trailing_stop` and
  `exit.breakeven` graphs and `compile_legacy` behave as before.

- `policy.cooldown` node (`bars >= 1`): blocks entries while a position is open
  and for `bars` flat bars after it closes, with reason `cooldown_active`. The
  exit bar is flat bar 1, so entries resume on flat bar `bars + 1`; a strategy
  that has never held a position is always allowed. The count lives in the
  node's own state and is recorded in decision evidence and `why_entry`. The
  node sees exits only through `BarContext.position_size` at bar close, so an
  entry and exit inside one bar are invisible to it. It has no legacy `filter.*`
  counterpart.
- `policy.atr_volatility` and `filter.atr_volatility` accept an optional
  `max_atr_pct` (`> 0` and `> min_atr_pct`). A bar above the cap is blocked with
  reason `volatility_too_high`; the floor keeps `volatility_too_low`. A cap-only
  filter sets `min_atr_pct` to `0`. With the cap unset, serialized parameters,
  evidence values and the evidence predicate are identical to 0.12.2, so saved
  graphs keep their hashes.

### Changed

- The `policy.atr_volatility` display name is now `ATR Volatility Band`
  (previously `ATR Floor`).

### Compatibility and limits

- `ENGINE_PROTOCOL_VERSION` remains 2, and protocol 1 remains accepted without
  explicit runtime boundaries. Existing fill profiles, execution modes and the
  six runtime dependencies are unchanged.
- Position exits and disabled take-profit require a separately distributed
  historical plugin that implements the negotiated capabilities. This engine
  release does not establish adapter publication, app adoption, historical
  performance, or paper/sandbox support for either feature.

## [0.12.2] - 2026-09-26

### Fixed

- OHLCV cache: a venue hole outside the requested range no longer fails later
  requests; holes inside the range still fail closed.

## [0.12.1] - 2026-09-20

### Execution correctness

- Strict MIT execution-evidence JSON transport and per-run unmeasured-accuracy
  disclosure. Preserve exact decimal strings and reject unsupported nested fields.
- Remove future-close influence from partial-entry margin. Anchor protection
  latency to actual first fill. Reject non-quote collateral and off-grid funding
  in the full runtime instead of silently producing inconsistent cashflows.

### Fixed

- Convert WhiteBIT public `makerFee` and `takerFee` percentages to basis points
  with the documented multiplier of 100. The previous multiplier overstated a
  documented `0.1%` fee by 100 times.

### Performance

- Graph strategies offer an optional `prepare_backtest(candles, history_bars=...)`
  hook for hosts with archived primary candles. EMA crosses, RSI crosses, trend
  bias, volatility regime, EMA trend policy and ATR policy consume prepared
  scalars while graph/account/order state still advances once per closed bar.
- Pure NumPy kernels batch independent finite history windows, preserving each
  SMA seed, recurrence operation order and previous value within the current
  window. Growing prefixes are calculated once; rolling windows use bounded
  tiles. No new dependency, shorter history, approximate continuous EMA, or
  cached simulation output is involved. Unsupported nodes keep scalar execution.
- Prepared prices normalize to the host's float64 history convention. Timestamp
  and window checks prevent applying a table row to a different context. Nonfinite
  or unordered feeds disable preparation; no price/history rows are discarded.

### Compatibility and limits

- `ENGINE_PROTOCOL_VERSION`, `EngineRunSpec`, fill profiles and scalar indicator
  helpers are unchanged. Hosts that never call the hook keep the previous path.

## [0.12.0] - 2026-09-12

### Added

- Protocol 2 with optional `koval_runtime_boundaries_v1`: explicit warmup and
  evaluation intervals, bar-close decision clock, initial account/risk baselines
  and ending policy. Plugins must offer `runtime_boundaries_v1` to accept it.
  A public graph fixture specifies independent account expectations.
- `LiveEngine(on_record=...)` synchronous input/execution journal with full OHLCV,
  stable record/decision/fill/cashflow IDs, receipt and event times, account
  snapshots, hash verification and an acknowledged processing checkpoint.
- WhiteBIT current public fee evidence with source, market and capture interval;
  Binance historical candle-open mark samples with exact coverage checks.

### Fixed

- WhiteBIT OHLCV requests now bound both page ends, avoid forming-minute requests,
  reject truncated/gapped data and conflicting duplicates, and report requested,
  closed and actual coverage separately. Synthetic response regressions cover
  the previously failing current-window request.
- Funding coverage validates instrument and bounds even on direct construction.
  Empty windows require a sourced settlement anchor; calculation time is not a
  settlement interval. Repeated WhiteBIT funding pages fail promptly.
- Fee evidence can be bound to venue/market/symbol; mark-series constructors
  reject false complete-coverage claims.
- Sandbox entries are refused while existing orders or exposure require
  reconciliation, including after an uncertain timeout.
- Narratives calculate price movement from entry/exit independently of net PnL;
  missing facts remain unrecorded. Decision context survives trade projection.

### Compatibility and limits

- Protocol 1 specs without the new contract retain their previous warmup/ending
  semantics. Existing fill profiles remain explicit and unchanged.
- Archive retention, durable broker recovery, plugin/app adoption, authenticated
  testnet acceptance and production-fill calibration remain separate gates.

## [0.11.1] - 2026-09-12

### Fixed

- Mark remaining paper exposure at the candle close after a partial exit.
- Reapply instrument quantity steps and minima after risk and volume caps;
  debit shared bar liquidity only for actual fills. Partial protective exits
  respect quantity steps without leaving floating-point lot dust.
- Reconcile same-bar paper entries and protective exits without restoring exited
  quantity or treating a broker-matched gap as an external protection failure.
  Preserve normalized protective prices in account snapshots and callbacks.
- Bind graph account reads to the runtime ledger. Opening hooks receive actual
  fill price and quantity; requested setup callbacks cannot book cashflows twice.

### Added

- Public `DeclarativeStrategy.bind_account(provider)` and `account_snapshot()`
  hooks for independent runtimes; standalone graph fallback remains supported.
- Optional `LiveEngineConfig.end_of_data_policy="mark_at_last_close"` for paper
  replay comparisons. The default remains `flatten_at_last_close`; stops/errors
  still flatten and record the applied policy. Sandbox sessions cannot retain
  exposure through this option.
- Expanded runtime-contract and execution-review documentation for the 0.11.1
  fixes and cross-runtime acceptance scope.

Protocol version 1, existing profile names, execution modes and runtime
dependencies are unchanged. Reproduce older runs with their recorded package
versions. This patch does not claim order-book or production-fill fidelity.

## [0.11.0] - 2026-09-11

### Added

- `scripts/check_dist.py` — a release gate that fails when a built wheel or
  source distribution does not carry this tree's `src/koval` sources, or names
  a version the tree is not at. The release workflow runs it between
  `python -m build` and the artifact upload; the default test suite runs it
  against a local `dist/`, so a stale build cannot be installed or measured as
  if it were the release.

### Changed

- Publish the MIT `koval_runtime_v2` and `koval_run_identity_v1` contracts,
  canonical market identity (`spot` / `future`, with `spot` / `perpetual`
  contract types), streaming identities for actual candles and warm-up, and
  content hashes for execution evidence. Paper statuses and trades record
  identity and a reproducibility grade; an unknown venue stays not comparable.
- `SandboxBrokerConfig` accepts and forwards funding, fees, instrument specs,
  mark prices and the execution proxy. Injected paper brokers are checked
  against explicit live configuration before a session starts.
- Binance sandbox defaults to the current conditional Algo Service API.
  Conditional triggers are followed to their actual child orders for fills and
  fees; cancellation is verified, and reconciliation includes algo open orders.
  The previous wire protocol remains an explicit `conditional_order_api="legacy"`
  option. No production origin or execution mode was added.
- Release source verification now requires artifacts in CI; local empty `dist/`
  checks remain allowed. The roadmap and public runtime/review documentation
  ship in the source distribution.

### Fixed

- Honor `on_tp_update` alongside stop updates. Validate both requested legs
  before replacement; targets may move either way while stops cannot widen risk.
  Paper applies changes after the current bar; sandbox accepts a replacement
  pair before canceling the previous reduce-only pair and contains uncertainty.
- Normalize stop-only paper updates against instrument evidence. Sandbox stop
  updates report the accepted price and require confirmed replacement/cancellation;
  an immediate fill or uncertain cancellation retains identifiers for containment.
- Reject spot shorts with `spot_short_unsupported` and continue the paper
  session, allowing later permitted entries. Reject spot leverage at the direct
  broker boundary as well as the factory.
- Enforce candle evidence request bounds, timeframe alignment, venue and source.
  Reject a run that outlives its supplied funding coverage, non-unit contract
  multipliers in base-quantity accounting, mismatched named-symbol fee currency,
  and fee evidence on a cost-free legacy profile.
- Reject nonzero cancellation/replacement latency, which previously appeared in
  metadata without changing execution. Other supported timing assumptions remain
  available in the OHLCV execution proxy.
- Preserve spread and slippage attribution across all partial-exit deltas.
- Publish three additional shared regression fixtures: long/short target
  replacement and spot-short refusal; extend the deterministic conformance matrix.
  Existing fixture bytes and v1 matching arithmetic are unchanged.

### Compatibility and validation

- `ENGINE_PROTOCOL_VERSION` remains 1. Existing paper profile names and the
  legacy default remain. Runtime defect fixes are identified by package 0.11.0
  and `koval_runtime_v2`; replay older results with their recorded package version.
- The engine remains MIT with the same six runtime dependencies. No application
  or GPL plugin implementation is included. Read
  [the runtime contract](agents_docs/runtime_contract.md) for plugin migration and
  [the review](agents_docs/realism_review.md) for sources and remaining acceptance.
- Automated verification uses mocked HTTP. A compatible plugin release and a
  supervised authenticated Binance testnet acceptance run remain separate gates;
  an OHLCV simulation does not guarantee production exchange fills or returns.

## [0.10.0] - 2026-09-10

### Added

- **Koval execution contract v1 for paper trading.** `paper_ohlcv_fixed_v1`
  (`koval.engine.paper_profile`) fills market entries at the next bar's open,
  makes protection eligible from the bar after the fill, applies an explicit
  spread, slippage and commission to every fill, treats take-profit as a
  market-on-touch order, debits `notional / leverage` of margin, and rejects an
  entry it cannot afford. `paper_legacy_v1` keeps the previous semantics and
  stays the default.
- **Public parity fixtures** shipped in the wheel (`koval.examples.parity_fixtures`)
  with a checksum manifest. Every runtime — this paper broker, a backtest plugin,
  and the application — must reproduce the same fills and the same final equity.
- `koval.engine.history_window.DEFAULT_HISTORY_BARS` — the one candle window
  every runtime injects into a strategy, now also the `LiveEngineConfig`
  default (previously 2000 in live sessions and 300 in the plugin).
- `EventType.ORDER_REJECTED`, emitted when an entry cannot be afforded. The
  session continues; it is an event, not a halt.
- `PlatformAccountState.on_fee` — commissions debit the wallet.
- `VenueCapabilities` (`koval.exchanges.capabilities`): the market an adapter
  serves, its data environment, the venue's entry order types, and the
  provenance class of its fee schedule, funding history and symbol spec.
- Market-aware adapters and factory: `get_exchange_adapter(name, exchange_type=...)`,
  `BinanceAdapter(market="spot"|"future")`, `WhiteBITAdapter(market=...)` with
  `*_PERP` symbols for futures.
- Sandbox limit and stop entries, venue commissions read from `userTrades`, and
  `PollingFeed(between_bars=...)` with `LiveEngine.watch_orders()` so a working
  entry is protected within seconds of its fill.
- `paper_ohlcv_realistic_v2`, a successor execution profile with entry-bar
  protection, conservative stop-first ambiguity reporting, explicit
  equal-timestamp ordering, and favorable long/short limit-gap fills.
- An append-only account ledger for trade PnL, fees, funding and liquidation
  fees, with reconciliation against balance, unrealized PnL, equity and margin.
- Evidence contracts for immutable canonical OHLCV datasets, historical
  perpetual funding, maker/taker fee schedules, instrument constraints,
  maintenance-margin tiers and mark-price series.
- An opt-in calibrated OHLCV execution proxy with one shared bar-volume budget,
  incremental partial fills, stable order identity, remainder policies,
  protection resizing, latency timestamps and restart reconciliation.
- Confirmed-only higher-timeframe aggregation and live-session metadata for
  warm-up coverage and required timeframe availability.
- Versioned backtest execution-capability negotiation and a deterministic
  cross-runtime conformance matrix with reason-coded difference waivers.
- Public parity fixtures for favorable long/short limit gaps and conservative
  same-bar entry/protection ambiguity.
- `koval backtest --exchange-type {spot,future}` threads the venue market
  through the data adapter, the OHLCV cache and the fee model. Omitted, it
  keeps each adapter's native market (binance: future, whitebit: spot).
- Built-in WhiteBIT **spot** fee schedule (0.10% maker / 0.10% taker). A
  `whitebit`/`future` run still raises for explicit `maker_fee_bps` /
  `taker_fee_bps` — the public perpetual figure was not pinned to a primary
  source.
- Public parity fixture `long_leverage_spread_rejected_v1`: an entry that
  clears the nominal affordability check but not its adverse-adjusted fill.

### Changed

- The OHLCV cache key is `(exchange, market, symbol, timeframe)` and its layout
  is `<root>/<exchange>/<market>/<SYMBOL>_<timeframe>.parquet`. A pre-market
  file is adopted once, under the market its adapter used to serve.
- `resolve_execution_settings` raises for a venue and market with no built-in
  fee schedule instead of resolving to 0 bps. Pass `maker_fee_bps` and
  `taker_fee_bps` explicitly.
- A take-profit whose bar opens beyond the target now uses that open as the
  fill reference in both paper profiles. Legacy results improve slightly for
  that case; every other legacy number is unchanged.
- Risk gates distinguish daily loss from all-time peak drawdown, use an explicit
  prior-equity daily baseline, and consume actual fill quantities, prices and
  costs from the broker's authoritative ledger.
- Paper execution can normalize orders against time-valid instrument evidence,
  settle funding before same-timestamp orders, evaluate liquidation from mark
  price, and carry fee evidence on fills and ledger entries.
- `PollingFeed` supervises sandbox orders while market-data requests block or
  back off, and stops after a bounded consecutive-failure budget. Binance
  sandbox signed requests support measured midpoint clock-skew correction.
- Adapter and broker factories enforce one venue/market/mode matrix. Binance
  futures is the only sandbox execution path; spot paper rejects shorts and
  leverage above one, and WhiteBIT execution remains disabled.
- `PaperBroker` re-checks affordability against the actual adverse-adjusted
  fill price inside `process_bar`, not only the nominal price at submission.
  An entry that can no longer be afforded at fill time is dropped and reported
  as `ORDER_REJECTED`; the session keeps running.
- `LiveEngine._on_open` records the position's real debited margin in
  `PlatformAccountState`, so `snapshot().margin_used` / `.free_margin` and the
  status report reflect a leveraged position for its whole life. The paper
  broker carries it on the entry `Fill`; the Binance sandbox derives it from
  `/fapi/v2/positionRisk` leverage, refreshed right after an entry fills.
- The `insufficient_margin` "keep trading" soft-rejection is now scoped to the
  paper broker. Any other broker's rejected entry ack halts entries and raises
  an incident, as before.

### Fixed

- Live trade records report the prices that actually filled, not the setup's
  requested prices, and carry `entry_reference_price`, `exit_reference_price`,
  `gross_price_pnl`, `commission`, `execution_costs` and `exit_reason_text`.
  `pnl` is net of both commissions.
- A live session with a configured `higher_timeframe` no longer aborts when the
  rolling window does not begin on a higher-timeframe boundary — which is every
  real feed, and every window once it starts sliding. A bucket the window only
  partly spans is a coverage boundary and is skipped; a hole inside a fully
  spanned bucket still fails.
- `MarkPriceSeries.at` is indexed instead of scanning, so mark-price liquidation
  no longer makes a run quadratic in its own length: one lookup per bar over 30
  days of one-minute marks cost ~40s before, and is now constant-time.
- `PaperBroker` resumes funding settlement from a cursor rather than rescanning
  every record on every bar.
- Funding coverage is validated against the phase the records reveal instead of
  an assumed epoch-aligned grid, so a venue settling at an offset is no longer
  rejected. A window narrower than one interval may declare `interval_ms` and
  hold no settlement; a window spanning a whole interval with no record is still
  incomplete evidence.
- `sandbox_factory.build_broker` measures Binance server-time skew when it builds
  the session's broker, so signed requests are corrected without a caller
  remembering to call `synchronize_clock`. Skew beyond the supported bound raises
  `ClockSkewExceeded`; an unreachable time endpoint does not block the session.
- `compare_execution_results` compares numbers within a documented relative
  tolerance instead of demanding bit-identical floats. Two runtimes computing the
  same fee in a different operation order disagree in the last bits for roughly
  half of realistic inputs, which the cross-runtime gate was reporting as a
  parity difference. Pass `relative_tolerance=0.0` for bit equality.
- Realistic-v2 market entries that gap completely beyond their bracket are
  contained at the contemporaneous market reference instead of receiving an
  impossible fill at an unreachable protective level.
- Confirmed dynamic stops remain tightened when a later partial entry fill
  resizes protection, and account snapshots mirror the confirmed stop.
- Manual closes without bar-volume evidence retain the disclosed fixed
  slippage fallback instead of receiving zero calibrated impact.
- Protection activation latency remains in force across multiple bars, and a
  final strategy callback receives aggregate net PnL after partial exits.
- `WhiteBITAdapter` futures symbol resolution: `BTCUSDT`, `BTC/USDT` and
  `BTC_USDT` all map to `BTC_PERP`; an unparseable pair raises instead of
  querying the wrong venue symbol.
- The Binance sandbox reads a fill's quote asset from the cached `exchangeInfo`
  `quoteAsset` field instead of guessing from a `USDT`/`USDC`/`BUSD` suffix, so
  a non-USDT quote (FDUSD, TUSD, …) no longer misattributes commission or
  corrupts `venue_realized_pnl`.
- Fee resolution rejects an unrecognised market string the same way the
  adapter factory and cache do, instead of silently treating it as spot.

## [0.9.0] - 2026-07-30

First public release.

### Added

- **Typed dataflow strategy engine.** Strategies are JSON graphs of nodes across the FACT, STATE, POLICY, INTERPRETATION, and EXECUTION domains, with structural and entity validation.
- **Block catalogue** of 26 blocks — signals, filters, entries, exits, dynamic exits, and risk — compiled onto 35 typed nodes. Block helpers are pure functions over numpy with no framework dependency.
- **Pluggable backtest engine.** `BacktestEngineProtocol` plus discovery of independently distributed implementations through the `koval.backtest_engines` entry-point group, keeping this package MIT.
- **Paper broker** with a documented bracket/OCO fill ruleset and pessimistic resolution of ambiguous bars.
- **Non-production execution.** Binance Futures testnet supports fail-closed, market-entry-only execution with immediate bracket confirmation. WhiteBIT market data is read-only; execution is disabled because WhiteBIT has no verified public sandbox.
- **Market data adapters** for Binance and WhiteBIT (read-only REST) with a local Parquet OHLCV cache.
- **`koval` command-line interface** — `blocks`, `validate`, and `backtest`, the last against either a local CSV or fetched candles.
- **Runnable examples** with bundled synthetic OHLCV data, so the quickstart works offline and deterministically.
- **Typing.** The package ships a `py.typed` marker.
- **Version introspection.** `koval.__version__` reports the installed distribution version, read from distribution metadata so that `pyproject.toml` stays the only source of truth.
- **Agent-facing documentation.** A root `AGENTS.md` (read natively by most coding agents) with thin pointers for Claude Code, Gemini CLI, Cursor, and GitHub Copilot; a topic-per-file `agents_docs/` knowledge base; and `scripts/verify.sh`, the single command that reproduces CI. Cross-file consistency is pinned by `tests/test_agents_docs.py`.

### Security

- No code path reaches a real-money trading endpoint. Only `paper` and `binance_sandbox` are allowlisted execution modes; WhiteBIT execution fails closed. The invariant is pinned by `tests/safety/`.
- The MIT/GPL boundary is enforced by a test rather than by convention: no file in this package may import Backtrader.
- Releases are published to PyPI through Trusted Publishing (OIDC) with PEP 740 attestations. No long-lived PyPI credential is used in CI.

[Unreleased]: https://github.com/koval-finance/koval-engine/compare/v0.12.13...HEAD
[0.12.13]: https://github.com/koval-finance/koval-engine/compare/v0.12.12...v0.12.13
[0.12.12]: https://github.com/koval-finance/koval-engine/compare/v0.12.11...v0.12.12
[0.12.11]: https://github.com/koval-finance/koval-engine/compare/v0.12.10...v0.12.11
[0.12.10]: https://github.com/koval-finance/koval-engine/compare/v0.12.9...v0.12.10
[0.12.9]: https://github.com/koval-finance/koval-engine/compare/v0.12.8...v0.12.9
[0.12.8]: https://github.com/koval-finance/koval-engine/compare/v0.12.7...v0.12.8
[0.12.7]: https://github.com/koval-finance/koval-engine/compare/v0.12.6...v0.12.7
[0.12.6]: https://github.com/koval-finance/koval-engine/compare/v0.12.5...v0.12.6
[0.12.5]: https://github.com/koval-finance/koval-engine/compare/v0.12.4...v0.12.5
[0.12.4]: https://github.com/koval-finance/koval-engine/compare/v0.12.2...v0.12.4
[0.12.2]: https://github.com/koval-finance/koval-engine/compare/v0.12.1...v0.12.2
[0.12.1]: https://github.com/koval-finance/koval-engine/compare/v0.12.0...v0.12.1
[0.12.0]: https://github.com/koval-finance/koval-engine/compare/v0.11.1...v0.12.0
[0.11.1]: https://github.com/koval-finance/koval-engine/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/koval-finance/koval-engine/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/koval-finance/koval-engine/releases/tag/v0.10.0
[0.9.0]: https://github.com/koval-finance/koval-engine/releases/tag/v0.9.0
