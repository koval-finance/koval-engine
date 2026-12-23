# Injected cash Spot production contract

Version 2 is an explicit, host-owned port for `binance_spot_live_internal`,
`environment="production"`, `contract_version=2`. It contains no HTTP transport,
credentials resolver, account discovery or automatic connection. The built-in
factory still accepts exactly `paper` and `binance_sandbox`; production cannot
be selected through that factory or by replacing a sandbox URL. Sandbox origin
and redirect restrictions remain unchanged. Offline conformance is not venue,
account, deployment or permission acceptance.

## Admission and supported strategy

Import `SPOT_PRODUCTION`, `SpotIdentity`, `SpotBroker`,
`spot_execution_capabilities` and `validate_spot_selection` from
`koval.engine.spot_contract`. Existing broker method signatures are unchanged.
`spot_execution_capabilities()` returns a fresh
`koval_spot_execution_capabilities_v2` declaration. Testnet remains explicitly
v1, with its original defaults and generated IDs.

Production requires exact equality of `broker.spot_identity` and
`LiveEngineConfig.spot_identity`: nonempty opaque account ID, Binance Spot,
exact symbol/base/quote, leverage one and the production target/environment/v2.
Config and broker must also explicitly agree on `spot_software_binding` and
`spot_claim_generation`, both nonempty host-assigned strings. The software
binding identifies the accepted complete deployment, not just its version label.
The session ID must be durably allocated and exclusively owned by the host.
Use a synchronous durable `on_record`: returning acknowledges committed bytes.
No-op persistence is invalid for operation.

The supported subset is one primary symbol/timeframe, one cash long MARKET
entry, one fixed linked SELL stop/target bracket. Legacy fixed-bracket and native
order-constructor graphs retain the same evaluator. Trailing, disabled targets,
HTF, position exits, numeric/condition state capabilities, recipes, Grid/DCA,
Futures, margin and other venues are refused. Admission does not rewrite a graph.

Every production intent/ACK/fill has `metadata["spot_context"]` equal to the
public execution state's `context`: identity, session and strategy/timeframe/
software/claim binding. `SpotProtection.context` and `SpotReconciliation.context`
use the same value. Every journal record has a hash-covered `spot_context`.
Generated production client and list IDs include the canonical context hash;
Testnet IDs are unchanged. Preserve `ProtectiveOrderIntent.metadata` including
`list_client_order_id`. Cross-environment/account/software events are refused.

## Broker evidence and mutation permits

The seven `SpotBroker` methods retain their signatures:
`submit_entry`, `poll_fills`, `cancel_entry`, `place_spot_protection`,
`reconcile_spot`, `cancel_all`, `submit_exit`. Their base fill, fee and bracket
semantics follow [the Spot accounting contract](spot_testnet_contract.md).
Each mutating broker method must obtain its own host-owned durable dispatch
permit. Engine journal intent is necessary but is not that permit. The engine
never supplies network authority or retries an unknown request.

Production reconciliation additionally supplies:

- `terminal_order_ids`: all known terminal entry, exit and protective child IDs,
  including previous attempts. Omission is unknown, not terminal.
- `terminal_list_ids`: original list client IDs proved terminal, including a
  submitted list whose response was lost. Active protection instead needs both
  children and its matching linked list evidence.
- `unknown_request_ids`: any unresolved request, including an unknown cancel.
- `fees_complete`: all attributable executions and their fees have reconciled.
- `base_free`: exact session-attributed free base, required for additional disposal.

A complete fresh report covers every saved operation, trade and list, including
cancel/fill races and all pages. Its `revision` identifies the acquisition; the
host verifies freshness. Reported absence alone cannot resolve a saved intent or
list. Unknown outcomes inhibit entries and prevent new mutations. The host must
query original IDs; never resend because a response timed out. Flatness requires
exact zero inventory, no owned/unknown orders and complete fees/terminal proof.

Requested absolute SL/TP remain frozen at decision time. Only the existing
bounded tick tightening is allowed; actual fills never recenter the bracket.
Protection covers confirmed net inventory. ACK alone does not prove an active
list; reconciliation can contain an immediate or partial leg execution. A
partial BUY inhibits additions, cancels its remainder once and reconciles late
fills before protection. A partial exit also latches the entry gate. An order
filled across several trades in one batch is complete, not partial. Dust remains
visible; untradeable inventory is not flat. Sub-step dust after an exit sets
`spot_account["dust_only"]` and closes the trade without another order, as in
[the Spot accounting contract](spot_testnet_contract.md). A retained ACK's step
is eligible only after its identity, frozen prices and quantity coverage pass
the original protection checks against that recorded intent. Rejected ACKs stay
in history and cannot make ordinary exposure dust, including after restore.
Because Binance charges a
BUY's fee in the base asset or a third asset, and each of those halts additions,
expect one completed trade per session unless the net quantity lands on a step.

Base and quote fees use exact Decimal accounting. A third-asset fee remains in
its original asset/quantity, inhibits additions and makes valuation/PnL
incomplete; observation and safe containment remain possible. No conversion
service or invented zero price is supplied. Fills are immutable deltas, not
cumulative quantities, durably recorded before account mutation. Hosts provide
causally ordered deltas; repeated identical events are harmless, conflicting
receipts refuse. A persistence/callback failure poisons the instance, which can
no longer poll, reconcile or mutate; recover a fresh instance from verified facts.

## Public controls

| Method | Behavior |
|---|---|
| `halt_spot_entries(reason: str) -> dict` | Permanently inhibits entries and saves the first reason. Works between bars. Does not cancel, sell or discard an already-sent BUY. |
| `observe_spot(*, record_sink=..., poll_fills=None, reconcile_spot=None) -> dict` | Polls and reconciles attributable fills into the existing ledger. An optional production invocation can supply its synchronous sink and both reads. Omission keeps the constructor sink and broker. No evaluation, place or cancel. Retains partial/unprotected/unknown facts and never clears a halt. |
| `supervise_spot() -> dict` | Bounded protection/containment without evaluating entries. Preserves valid OCO during a pause and obeys per-action host permits. After terminal custody it only observes. |
| `close_spot() -> dict` | Existing single recorded cancel/SELL lifecycle. Never resends its SELL on partial execution or timeout. |
| `retry_spot_close(*, attempt_id: str, expected_state_hash: str) -> dict` | Production-only, separately authorized additional disposal. Returns an immutable attempt receipt, including unknown outcome. |
| `finish_spot(*, disposition: str, evidence_hash: str) -> dict` | Production-only terminal custody acknowledgement with no venue mutation. |

Existing `spot_account`, `spot_state`, `restore_spot(state)` and
`reconcile_spot()` remain public. `watch_orders()` is mutating supervision, never
an alias for read-only observation. State/account snapshots are copied under the
engine work lock. Controls serialize with bar processing and supervision;
mutating callback reentry is rejected. The host still serializes its feed and
worker and provides exclusive account ownership across processes/hosts.

The optional production `record_sink` binds one synchronous observation to its
host-owned storage operation without changing the engine binding or enabling an
absent archive. Explicit `None`, noncallables and asynchronous/generator sinks
refuse before broker work. Each supplied callback must return exactly `None`;
an awaitable or other return cannot acknowledge a record. The original callback,
archive-copy and journal-advance order is retained, with one external callback
per record. This is storage acknowledgement, never a broker dispatch permit.

Its delivery callable is bound to this engine segment, thread and invocation;
closed, foreign-thread and nested delivery refuse before callback/archive work.
The invocation is revoked before the exact previous sink is restored on every
exit. A saved old delivery callable cannot borrow a later observation. Callback
failure retains the original persistence latch; cleanup also runs for
`BaseException` without broadening that latch policy. The host must not hold a
repository/budget lock while waiting for engine entry; record delivery already
holds the engine lock and may acquire its own storage budget. Other public
record-producing methods keep their constructor-sink policy.

To attach read credit to the same invocation, supply both
`poll_fills(session_id)` and `reconcile_spot(session_id, intents)` with the
explicit sink. The first returns the original list of fills; the second returns
`SpotReconciliation`. The engine calls them once each in order under the same
serialization, acknowledging the original fills before reconciliation. It
applies its original report validation and ledger transitions. Both read ports
are synchronous and valid only on the same engine segment, session, thread and
invocation. They are revoked alongside the sink before the lock is released.
This supplies no transport, storage budget or venue authority: the host owns
and checks those at each read. Other execution methods use the constructor broker.
Spot run start and end events share the serialization boundary, so a nested
run cannot borrow an observation sink. A competing run uses the constructor
sink after the observation ends. If position synchronization also fails after
a scoped read failed, the original read error remains primary.

## Exact host authorization boundary

Pass `spot_host=...` to `LiveEngine`. The protocol and frozen
`SpotControlReceipt` are in `koval.engine.spot_control`. No app authentication or
grant service is implemented here. The injected host is trusted infrastructure:
it authenticates the human, checks expiry/revocation and exact action/evidence,
atomically consumes a new grant, and returns an immutable saved receipt.
A caller-supplied `verified=True` or an arbitrary evidence string is not proof.

`authorize_spot_control(request: dict) -> SpotControlReceipt` receives a copied
`koval_spot_control_request_v2` containing action, full execution context, current
financial/order state hash, exact base/open orders and action-specific arguments.
The receipt must bind `request_sha256=content_sha256(request)` and unique nonempty
`grant_id`/`receipt_id`. Every new action needs fresh authority. The host must
verify immutable `evidence_hash` content for finish, not merely echo it.

For `retry_close`, engine first performs a fresh observation and compares its
`execution.observation_hash` with `expected_state_hash`. This canonical hash
covers operation/fill/order/account facts, excluding acquisition revision and
repeated fill delivery; fresh acquisition remains required. Every previous
entry/exit/list must be known terminal, with complete fees, no working or unknown
request, a positive partial-exit remainder and exact free managed base. The
receipt specifies positive `quantity`, `max_quantity`, `reference_price` and
`max_notional`. Requested quantity cannot exceed free remainder or either ceiling.
The price is host-verified fresh reference evidence: a MARKET order cannot
promise its eventual price or guaranteed notional. The host still verifies venue
filters, sell fees, executable quantity and its wire permit at dispatch.

Attempt ID determines one new durable SELL identity. Reservation and intent are
committed before dispatch. Same attempt and payload returns the saved receipt
without another send or authority consumption, including after timeout/restore.
Changed expected hash under the same ID refuses. Old close ID and all earlier
attempts/receipts remain intact. No automatic new attempt or dust disposal exists.

For `finish`, allowed dispositions are exactly `closed_flat` and
`custody_transferred`. A fresh observation and terminal/fee proof precede host
authorization. `closed_flat` additionally requires exact zero and no owned or
unknown orders. The receipt specifies `protection_disposition="retain"` or
`"cancel_owned"` and exact `retained_order_ids`. Retain requires verified active
OCO when orders remain; cancel_owned requires cancellation already proved by
reconciliation. Finish itself never cancels protection.

The single-use terminal record includes exact inventory and retained protection;
it is committed before acknowledgement. Persistence failure is not custody
success. Every later Stop, EOF, exception cleanup, finalize, close and supervision
preserves terminal mode and sends no venue mutation. Observation can journal late
attributable fills and update exact balances without changing the original
custody receipt. `custody_transferred` never means flat. Claim release, physical
process exclusion and subsequent owner-managed venue work remain host concerns.
Testnet Stop behavior is unchanged.

## Recovery and public state

Each new fill is validated as an owned prepared transition before its original
journal and public callback acknowledgement. Only then is it applied to the live
exact/projected account. Preparation reads the immutable current position and
derived gross entry quantity without copying or scanning accumulated history.
The prepared transition is bound to its ledger/revision/current position;
an unexpected stale or failed commit after acknowledgement poisons the instance
and requires fresh restoration. Gross entry indexes rebuild from the original
events during restore. Public event, reconciliation and archive schemas, fee
valuation and account formulas are unchanged. Full reports/archives still have
size-dependent serialization and validation costs.

Observation hashes omit acquisition revision and repeated report fills before
converting the native report. Full reports remain in state and journal records.
For exact native DTO graphs, state export detaches borrowed fields individually
and hands off that complete owned projection to the journal. The same proof
allows a per-fill owned handoff without two redundant intermediary copies.
Eligibility is checked on the original whole projection before asdict; opaque
deepcopy hooks can return borrowed native containers. Unknown types, subclasses,
cycles and deep graphs retain legacy export/delivery copying. Default callback
helpers keep copying borrowed inputs; journal records and public archive getters
retain their independent copies. Public callback signatures are unchanged.
Proved native projections specialize standard asdict's recursive conversion,
including all declared fields and independently expanded mutable aliases. The
projector passes exact scalar objects through directly on supported Python
versions, including NaN identity and dictionary-key behavior; only compound
children recurse. Complete original source proof and stdlib fallback remain.
The
full report's proof is acquired after its fill callbacks, immediately before
projection; changed/custom graphs keep standard asdict and legacy copying.
Exact builtin journal/archive graphs can use a local protocol5 pickle roundtrip
at the same copy boundaries. These bytes are produced and consumed in memory,
never accepted from a file, archive, network or API. Mutable aliases, values,
types and order remain; immutable object identities are incidental. Each new
snapshot checks its actual source, including after the host sink callback.
Internally owned native archive bytes can remain encoded until the public getter
decodes every original record. They confer no external validation authority.
An opaque record first materializes the native prefix, then permanently restores
the segment's original whole-list deepcopy behavior and memo semantics. Custom
types, subclasses, cycles, deep or nonfinite inputs retain ordinary deepcopy;
the temporary buffer and full graph remain subject to the host's resource budget.
Prepared exact native fills copy builtin metadata and the complete fee tuple
separately, then reconstruct the exact source-defined DTO. Extra attributes,
subclasses, hooks or cross-field DTO metadata retain whole deepcopy. The private
plan's native hint serves only its immediate projection; source or callback
mutation cannot change that already detached snapshot or financial transition.

Stable owned journal and observation-hash inputs can use equivalent native JSON
encoding without rebuilding a normalized tree. The public content hash still
uses its original conversion. Custom dataclasses/containers/keys and primitive
hooks retain that conversion; cycles and deep inputs retain legacy handling.
The internal fast-depth selector is an optimization fallback, not an input limit.

Production's immediate report/state handoff can carry a stronger, invocation-local
JSON depth fact from the complete original source traversal. This requires
finite native scalars, string mapping keys, unchanged DTO definitions/field
metadata and original owner methods. It
does not transfer across replaced copy routes, arbitrary callbacks, header
formatting hooks or a replaced receipt clock. Unknown handlers retain their
old call signatures and the full existing selector. A module-local source
declaration binds code identity only; it stores no run state or validation cache.
Selected callables retain their original function, code and defaults; the module
definitions and globals themselves remain trusted implementation code. Unknown
private Python copy layouts disable this optimization without breaking imports.
Raw binding/context/ACK/control regions require builtin JSON values; DTOs are
eligible only in regions actually converted by the native projector. All builtin
deepcopy routes used for raw regions must remain original.
At the original JSON selector position a narrow depth witness retains recursive
stack limits while actual headers/context are still checked. A failed witness
uses the real full selector. Allocation failure propagates without ACK.
Individual fills retain their original complete JSON selector and fee-tuple
copy; full-workload measurements rejected per-fill proof-transfer overhead.
The existing owned fill callback still requires source closure provenance.
Cashflow-map writes add no accumulated-ID scan.
Post-sink archive proof and independent payload/context/report copies remain.
Source selection and projection remain separate. Builtin identity reads can
invoke Python audit hooks; constructing output before the selector's final audit
callback changes the original mutation boundary. Preserve original identity-read
calls and subsequent projection, vector/list types and falsey-field behavior.
This optimization does not change Testnet's existing hash-source selection or
establish a latency/resource acceptance result.

Production `spot_state` includes v2 `execution`, `archive_checkpoint` and
`archive_segments`, containing complete acknowledged records/checkpoints from
each segment. Persist these with the independently committed host head. Execution
includes all entry/protection intents, ACKs, events, pending/cancel facts, original
close ID, disposal receipts, halt reason, terminal disposition and observation
hash. The list can grow: hosts should archive it durably and budget memory for
this intentionally bounded session contract.

`restore_spot` verifies segment hashes, context and linkage, checkpoint equality,
all durable operation/event identities and terminal/attempt preservation.
`spot_host.verify_spot_restore(bundle: dict) -> str` must independently verify
completeness against authoritative acknowledged storage, exclusive ownership
and exact software/claim identity, then return `content_sha256(bundle)`.
Rehashing the supplied bundle alone is invalid host verification. Missing,
unacknowledged or mixed tails refuse. There is no force restore. Failed production
restore inhibits that instance; construct a fresh one after investigation.

The additive `production_archive_input_version=koval_spot_archive_input_v1`
capability also supports a complete immutable JSON input through the same public
`verify_spot_archive` and `LiveEngine.restore_spot` methods. Import
`SpotArchiveInput`, `SpotArchiveReadLimits` and `SpotArchiveRecordSource` from
`koval.engine.spot_archive`. The dictionary API above remains available unchanged.

`SpotArchiveInput.from_bundle(bundle, limits=...)` owns the entire canonical JSON
input. `from_record_chunks(metadata, sources, limits=...)` accepts the same complete
root/segment metadata with only each segment's `records` field removed. Supply one
ordered iterable of `SpotArchiveRecordSource(byte_length, sha256, chunks)` per
segment, and one descriptor per original record. Chunks are nonempty exact bytes.
The factory checks lengths, hashes, canonical JSON, duplicate keys, record counts
and exact end-of-input. Unknown fields are retained; tuples become JSON arrays.
Neither factory verifies financial facts, ownership or archive authority.

Every factory requires explicit positive `max_logical_bytes`, `max_record_bytes`,
`max_records`, `max_segments`, `max_chunks` and `max_read_seconds`. Logical bytes
charge the complete canonical bundle, including metadata and all records; chunks
count supplied record-body chunks. Time is checked between and after reads and
encoding work. A caller-provided reader must enforce its own I/O timeout because
the factory cannot interrupt a blocked callback. Hosts separately budget physical
metadata reads, verification/replay/export work, memory and elapsed time. These
limits are resource ceilings, not trading rights or a default capacity guarantee.

Each verification owns and checks every original canonical cell and journal
record, applies the original linkage/operation/financial replay checks, then
requires `spot_host.verify_spot_archive_input(descriptor) -> str`. The descriptor
contains `version`, the original complete `content_sha256`, `context`, final
`archive_checkpoint`, `segment_checkpoints`, `logical_bytes` and `record_count`.
The host must independently bind that complete digest to current acknowledged
storage and exclusive ownership/software/claim identity. Echoing the digest or
checking only segment heads is insufficient. Construction or earlier verification
does not provide a reusable verification token, lease, or rate authority.

Typed restore requires a fresh unpoisoned target with pristine financial maps,
cashflow history and account, and native builtin/declared DTO execution/archive
data. Opaque Python target extensions use the existing dictionary API. Owner,
revision, complete journal checkpoint, sink/callback identity and existing public
state/history checks reject target changes during host verification before replay.
Owner classes and the original values used by freshness/snapshot/equality checks
must be native too, including journal context and checkpoint fields, exact finite
Decimal amounts and ordinary account fields. These proofs precede any comparison
or truth test; rejection writes source-owned halt flags through the trusted base
storage descriptor, without invoking rejected owner setters or halt callbacks.
The engine invokes its existing financial restore on the actual owning account,
retains original segment cells, then requires the original `spot_restore` journal
ACK, state ACK and event callback sequence. Failures poison the target; possibly
acknowledged writes are never rolled back or retried on that instance. No broker
request is introduced. Ordinary `spot_state` still materializes every inherited
record into independent dictionaries; no handle substitutes for the full export.

Hosts assembling a snapshot after an interrupted callback must retain every
newer committed intent, fill, attempt and terminal record, and replay those
facts into the public execution fields before submitting the bundle for
verification. They must never drop an unknown request. The engine reuses its
existing ledger to replay confirmed events; it does not resume strategy history.
Successful restore always inhibits entries, preserves terminal mode and saved
IDs/receipts, and requires fresh observation/reconciliation for exposure work.
Risk-history continuity remains unavailable, as in Testnet recovery.

Offline tests exercise injected broker evidence; they do not establish current
Binance filters, transport correctness, authenticated account acceptance or
cross-platform/process durability. Each host must independently verify its
adopted package bytes and its own composition.

The 2026-11-02 native child-type cache experiment was withdrawn. Its first form
retained an unknown heap class across recursive identity audits, delaying a
weakref mutation of the original source. The corrected form retained parity
but showed no useful full-observe gain: two Linux trials per variant averaged
6.045s for the original selector and 6.047s for the candidate; the single host
pair was 8.709s and 8.847s. All used the complete original 10000-event workload,
public export/verification and fresh inhibited restore. Original selector bytes
and all identity calls remain; alias/audit/lifetime regressions are retained.
The two-second full-observe criterion remains unmet, with no acceptance or
operational permission established by these source diagnostics.

## Experimental batch observation profile

The experimental `koval_spot_batch_observation_v2` profile is selected explicitly
at `LiveEngine` construction with `spot_batch_profile` and an
`on_spot_batch_record` immutable-byte sink. It is not yet advertised by capability
discovery. Mixed legacy and batch sinks are refused before warmup or broker work.
Legacy sessions retain their callbacks, journal, full observation and restore
interfaces. An existing session cannot switch profiles.

The new profile stages at most 256 fills per batch using the original Spot
ledger. The sink must durably store the exact bytes, select and independently
read back the authoritative head, then return `None` synchronously. Only then
does the engine commit that batch. An unknown write, interrupted ACK, caught
re-entry or changed commit fence poisons further work; earlier selected batches
remain facts. There are no legacy per-fill callbacks in this profile. Other
order and trade callbacks, including strategy position cleanup, retain their
original roles.

Each acquired native input vector is frozen before its callbacks. Observation
retains poll → fill acknowledgement/application → fresh reconciliation ordering.
Changes to a duplicate in a later acquisition refuse. Canonical fills are stored
once; versioned reconciliation and state records reference the selected facts.
All original bar, decision, account, order, acknowledgement and control records
remain in the versioned stream. The operational observation returns only after
position synchronization and final state acknowledgement. Materializing the
complete archive is an explicit, separately timed `export_spot_v2()` operation.

`reconstruct_spot_batch_archive(records_only, context, host)` materializes the
complete canonical JSON archive from an exact `{profile, checkpoint, records}`
input. It requires a final acknowledged `spot_state_v2` and all original chain,
context, reference, fill/fee/account and restored-segment checks. The original
financial verifier obtains capital from the first acknowledged state and returns
its verified execution projection. The host must acknowledge the exact frozen
records-only input; its hash differs from the returned full archive hash.
Persisted archive/execution references must match the reconstructed output.
Input is captured without opaque copy hooks; host callbacks receive detached
facts. This operation preserves recorded halt, uncertainty and protection facts;
it never turns an incomplete prefix into a complete observation. Existing full
archive verification and inhibited restore remain separate requirements. Native
Python tuples in a live export become their equivalent JSON arrays in recovered
records; canonical bytes/hashes and financial values remain equal. Full
reconstruction resource use must be measured separately from operational ACKs.

`spot_execution_state_v2` is a read-only batch-profile property containing the
original engine's complete current execution facts and its native acknowledged
checkpoint, without the retained archive. It requires native execution data,
returns detached containers and rejoins the original owners and checkpoint.
All callback-capable provenance checks precede the final plain source/data
admission; projection then invokes no copy hooks or identity audit callbacks.
Opaque data, method shadowing and non-native capital are refused and poisoned;
legacy export behavior is unchanged. During a byte-sink callback the checkpoint
is the previous acknowledged head: the current cycle baseline may already have
changed while the pending intent or fill is not yet committed. This DATA is not
a completed observation, persisted snapshot, restore input or dispatch permit.
The projection grows with retained execution history. Reads inside an observation
callback count toward that operation's complete duration; only separate reads
may be timed separately. Full lossless archive export and verification remain
mandatory at their original boundaries.

`verify_spot_batch_archive` checks the complete record chain, reference order,
original financial facts and a separately verified host head. Full restore
replays every fill through the original ledger. Explicit records-only prefix
recovery supports selected fill/reconciliation tails and a lost final-state ACK
without fabricating a completed export. Standalone batch-profile restored
instances remain read-only and inhibited. The explicit combined phase profile
below adds linked control continuation; other interrupted control tails remain
unsupported. Clearing an inhibition flag never authorizes continuation.

Restore captures the archive before invoking the host verifier and checks the
fresh target's original shared owners before replay. A changed target or a caught
reentrant call poisons the original instance; failed instances cannot be reused.
The restored public account uses the verified archived valuation mark. Byte ACKs
and other order callbacks also verify the original engine, ledger, account and
journal ownership before financial commit or dispatch. Waiting readers recheck
failure state after taking the lock; a failed instance cannot publish an account,
checkpoint or completed export through its public interfaces.

These experimental interfaces are still undergoing full lifecycle and acceptance
verification. Component timings and synthetic durability fixtures establish
neither a stable interface nor host/venue adoption. The legacy full-export
two-second failure remains a separate result; deferred export is not a pass of
that original criterion.

## Experimental explicit pending phases

The additive, experimental `koval_spot_phase_admission_v2` profile also admits
`bar_observation` after accepting each evaluation candle and before any fill
poll, account observation or strategy callback. It retains all v1 phases below.
If this admission is durably pending, the candle remains in the bounded input
history and receives a `bar_processed` record with
`evaluation="deferred_rate_pending"`. That marker means input handling completed;
it does not claim financial observation or strategy evaluation. No decision is
replayed when a later candle is funded, entries remain halted, and deferred batch
work does not refresh the account market mark. The engine may continue reading
the feed; EOF and stop retain the original closure/uncertainty checks.

The accepted input window, input identity, original execution owners and
acknowledged financial state are rejoined across host and deferred-record ACK
callbacks. Failure poisons the original instance even if a callback replaced it.
Both archive formats retain and independently verify the selected profile;
restore retains pending receipts as data with trading inhibited. The host must
serialize a fresh capacity scope around startup, each delivered candle and
finalization, releasing its service lock while waiting for the next input.
This profile supplies no rate allocator, credentials, transport or execution
authorization. Its application integration and complete verification are pending.

`LiveEngine(..., spot_phase_admission_profile="koval_spot_phase_admission_v1")`
selects a transport-free host admission port for exactly three continuations:
`pre_close` before any internal close read or attempt marker,
`protection_confirmation` after the original validated protection ACK and before
its extra report, and `exit_observation` after the original SELL ACK and before
its first fill poll. Selection requires archived production execution and a
synchronous `spot_host.admit_spot_phase(request)`. It may also be selected with
the explicit experimental batch-observation profile and its synchronous byte sink.
The two selections are bound before warmup and included in execution identity.
Omission retains legacy behavior.

The host returns an exact `SpotPhaseAdmission` with the request hash, receipt
identity, `funded` or `pending` decision, and the SHA-256 of its durable selection
evidence. The request binds the execution context, actual acknowledged journal
checkpoint, current state hash, entry/close identities and the relevant original
ACK. The host must join these to current exclusive ownership, original command
authority and an acknowledged account-wide phase allocation. A receipt is not a
wire permit: every original rate, freshness and pre-send authorization check
remains required. Credits are never inferred from elapsed time or a restored
receipt.

The engine acknowledges the receipt and its profile's state before funded work
or a typed `SpotPhasePending` result. Pending inhibits entries and sets uncertain,
non-flat gating without changing money, protection objects or attempt IDs. The
protection handler passes this typed result through instead of invoking an
emergency close. A callback cannot manufacture acknowledged pending; invalid,
deferred or uncertain ACKs, changed owners/state/records and mutating reentry
refuse and poison execution. Selected-profile record sinks must return exactly
`None` synchronously. The legacy callback contract is unchanged.

The combined profile uses actual batch checkpoints and compact reference-based
state hashes. It does not manufacture legacy record IDs or checkpoints. Phase
state ACKs are mandatory even when an outer control coalesces ordinary saves.
Public `halt_spot_entries_operational_v2`, `supervise_spot_operational_v2`,
`close_spot_operational_v2` and `retry_spot_close_operational_v2` use the original
controls, shared ledger and byte journal. Operational boundaries synchronize the
position and acknowledge final state before returning or propagating genuine
pending. Run/watch pending does not finalize a completed stop. Callback-supplied
pending exceptions are failures unless they are the new engine-acknowledged
result from that invocation.

`execution.phase_admission` retains the last receipt as audit data, not current
funding or a completed phase. Full archive verification joins its original
request/checkpoint/ACK chain; full restore preserves history and entry inhibition.
Later protection/exit continuation uses original public read-only observation
under a newly acknowledged host phase. It must not blindly repeat supervision,
close, OCO or SELL, and an ACK alone never establishes protected or flat state.
Known new inventory still needs its original funded initial protection attempt;
this profile does not authorize parking before that attempt to refill a budget.

Combined-profile full/prefix restore verifies the entire source and independent
host head, replays all original fills/fees, retains the old native segments and
rehydrates their exact fill references and batch ordinal. A distinct new segment
first acknowledges `spot_restore_v2`, binding the original checkpoint, full
source digest and full/prefix input kind, then acknowledges inhibited state.
The complete verifier checks every original envelope and each link; all older
records remain unchanged. A prior report is retained as history but is not a
fresh current observation. Two successive recoveries are supported. Restored
instances refuse `run` before reading a feed; public observation and original
controls may continue with fresh host/venue evidence and newly selected phases.
Unknown or unsupported control tails, changed owners/delegates, lost restore
ACKs and forged pending results refuse and poison the instance. An acknowledged
pending/flat balance alone does not release custody or waive a full terminal
audit.

Shipping this profile in a release is not app adoption, a complete rate
scheduler, a 6,000/min public cycle or operational acceptance. Exact app adoption
and lifecycle acceptance remain separate gates.

Update this file when: production identity, public controls, evidence, host
authorization, archive verification or terminal custody behavior changes.
