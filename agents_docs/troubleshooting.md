# Troubleshooting

Purpose: dated failure memory — symptom, cause, fix. Add an entry whenever a
failure costs someone real time; delete entries that stop being true.

## 2026-11-08 — a restore callback removes the selected phase delegate

**Symptom:** a host-verifier or restore-ACK callback drops the phase-admission
delegate, yet the archive hash it returns is valid and restore proceeds.
**Cause:** restore did not recheck the original owner, profile and delegate after
each callback.
**Fix:** dictionary and immutable-input restore fence all three through
verification and every ACK, and poison the instance on change. A callback-raised
`SpotPhasePending` becomes an ordinary failure; it cannot certify an
unacknowledged phase. Restore without a selected profile is unchanged.

## 2026-11-08 — app budget refusal occurs after automatic close consumes its attempt

**Symptom:** an app-only rate-pending hook in `broker.cancel_all` cannot preserve
the original close attempt; protection failure calls the internal engine close
directly, bypassing the public wrapper and setting the attempt flag first.
**Cause:** the legacy contract has no host phase-admission boundary before that
transition. A failed journal callback is uncertain persistence, not safe pending.
**Fix:** an explicitly selected, experimental three-phase host port
acknowledges pending before close reads/markers, or before the confirmation reads
following original protection/SELL ACKs. Protection-confirmation pending must
bypass the generic emergency-close catch. Full archive joins and callback/sink
fault tests belong to `test_spot_phase_admission.py`. This is not app adoption or
full-rate acceptance.

## 2026-11-02 — cached child types extend an unknown class lifetime

**Symptom:** an export retains an earlier metadata value even though the original
selector observes a weakref callback's update at its final identity audit.
**Cause:** a generator assignment expression stores the child's heap class in
its parent's closure cell. After an audit hook changes the child's class, that
extra reference delays collection and its callback, despite identical id calls.
**Fix:** an experimental explicit clear before recursion restored the original
lifetime and complete export. Withdraw the entire cache anyway: sequential
original 10000-event Linux means were 6.045s original and 6.047s corrected;
the single host pair was 8.709s and 8.847s. Fewer type probes provided no useful
full-observe gain. Retain original traversal/id calls and eleven isolated audit,
alias, failure and actual-export lifetime regressions. The two-second criterion
remains unmet; no financial/copy/ACK/history boundary or workload was relaxed.

## 2026-11-01 — fused projection changes the selector's audit boundary

**Symptom:** a development candidate exports an earlier scalar value after the
original metadata has changed during the selector's final identity read. The
separate original projector observes the new value.
**Cause:** builtin `id()` emits `builtins.id`. An installed audit hook can mutate
the original native dictionary after constructive output was already assembled,
without replacing a DTO or module function. Reducing identity calls also changes
that boundary and is not an equivalent fix.
**Fix:** withdraw constructive projection and retain separate source selection
and projection with original identity calls. An isolated subprocess regression
reproduces the mutation against both native and legacy export. Earlier candidate
vector/list and empty-field regressions, plus projected-region recursion checks,
remain. Full-workload timings did not establish a material benefit or the latency
criterion; a lower traversal count alone did not justify this added machinery.

## 2026-11-01 — an immediate native JSON fact outlives an opaque hook

**Symptom:** an optimized record or hash raises on mixed native keys that the
ordinary normalizer handles, or a replacement fill handler receives an unknown
private keyword. A class property may restore itself after changing the payload.
**Cause:** instance identity/layout alone does not prove original class behavior,
copy dispatch, callback provenance or data access. A proof made before an opaque
operation cannot describe its output.
**Fix:** gate original methods and required stored attributes before access;
verify DTO class/field metadata and raw copy dispatch; prove the actual fill
closure code/globals/owner/kind. Discard the fact before unknown flags, clocks,
formatting, cashflow-map writes or handlers. Keep the original full selector and
copies. Depth witnesses preserve the original selector frames and fall back to
the real source when inconclusive. No accumulated cashflow-key scan is added.

## 2026-11-01 — per-fill proof transfer regresses the complete workload

**Symptom:** the original 10000-event Linux diagnostic rose from 6.122304s to
7.459543s for full observe; its last callback rose from 1.908086s to 3.429517s.
**Cause:** source/DTO/copy provenance checks on every small fill cost more than
the avoided JSON scan. A replaced preparation method could also restore itself
before returning a stale strong hint.
**Fix:** remove that strong fill hint and restore the actual full journal
selector for each fill. Keep large report/state/hash handoffs and all original
copies and ACK boundaries. Retain the restoring-preparation mixed-key regression.
New full-workload measurements remain necessary; these changes do not establish
the two-second criterion or a production resource envelope.

## 2026-10-30 — a normal Spot trade ends in `Spot closure unconfirmed`

**Symptom:** after a stop or target fills, the session raises on every supervision
tick, no trade record appears, and a SELL for a tiny quantity reaches the broker.
**Cause:** the BUY commission in the base asset leaves a remainder below the lot
step. Any inventory without protection was treated as exposure to close, so the
engine tried to sell it, and only exact zero completed a trade.
**Fix:** inventory below the acknowledged step is `dust_only`: no order, trade
emitted with `flat_confirmed=False`. Entries stay halted and it is never flat.

## 2026-10-30 — entries halted with no reason after a normal fill

**Symptom:** `entries_halted` is true and `halt_reason` is null after a BUY that
filled completely, and the strategy never trades again.
**Cause:** hosts mark every non-final trade of an order `partial`, and the engine
latched on any such delta, even when a later delta in the batch completed it.
**Fix:** only an order whose last delta in the batch is not `filled` latches.

## 2026-10-30 — large injected Spot fill batches slow down progressively

**Symptom:** later fills in one externally supplied batch take progressively
longer even when each fill has the same size and fees.
**Cause:** validation copied the entire accumulated exact/projected ledger,
scanned all prior events for requested entry quantity, and recomputed historical
cash totals just to read the current position.
**Fix:** prepare one owned fill transition before journal/callback acknowledgement
and commit it afterward, derive gross entry totals at commit/restore, and read
the immutable current position without computing a full account snapshot.
AccountLedger float sums and the original cash/inventory formulas are unchanged.
The complete events, reconciliation and archive still incur batch-sized work;
this optimization does not promise a particular host's latency or capacity.

## 2026-10-30 — opaque copy hooks can escape a detached export

**Symptom:** mutating a returned execution event changes the next live export
when an opaque metadata deepcopy hook returns a cached native container.
**Cause:** asdict creates new dataclass/container projections but delegates
opaque members to deepcopy; its result alone does not prove ownership.
**Fix:** select native fast paths from the original whole DTO graph before
conversion. Unknown shapes keep legacy complete export and delivery copying;
only proved native fills use the per-call owned callback handoff. Journal
acknowledgement still precedes live application, with independent record copies.

## 2026-10-30 — an opaque fill copy changes the ledger during preparation

**Symptom:** a metadata copy hook can mark the ledger or accept a terminal event
while an outer fill is being prepared. Capturing the revision after the hook
allows stale calculations to commit, including overwriting that event ID.
**Fix:** capture the revision and expected position before the snapshot copy in
both zero and nonzero branches. The original commit fence then refuses the stale
plan without changing the intervening event, cash, inventory or position.

## 2026-10-30 — an instance field override escapes native projection proof

**Symptom:** a returned export can expose a borrowed opaque container when an
exact DTO instance overrides `__dataclass_fields__` with extra fields.
**Cause:** selection read the class declaration, while projection read the
instance declaration and invoked an unproved opaque copy hook.
**Fix:** prove the complete declared instance layout for every nested known DTO.
Extra, missing and overridden fields retain whole legacy projection/copy order.

## 2026-10-30 — a lost report ACK is followed by a different event with its ID

**Symptom:** a failed reconciliation sink leaves an uncertain record identity,
then observation's `finally` emits a trade-open event under that same identity.
**Fix:** synchronization still updates halt flags but stops before strategy/event
publication when storage has failed. Already acknowledged fills stay committed;
the original acknowledged journal head remains and a fresh restore is required.

## 2026-10-30 — a rejected protection ACK suppresses inventory containment

**Symptom:** a receipt with an invalid large quantity step fails protection
validation but later classifies an ordinary position as dust, skipping its exit.
**Cause:** raw receipt history is retained before validation, and dust eligibility
trusted the latest receipt's step without proving its protection terms.
**Fix:** recheck the original identity, prices and coverage against the recorded
intent quantity before using its step. Pure historical validation has no halt or
stop-update side effects. Rejected ACKs remain archived; normal containment and
inhibited recovery preserve the actual inventory and original uncertainty.

## 2026-08-03 — "deselected" tests in every run

**Symptom:** pytest reports deselected tests no matter what you do.
**Cause:** tests marked `backtrader` need `koval-backtrader`, a separately
distributed GPL plugin.
**Fix:** nothing — the default command excludes them on purpose. Never
install that plugin into this repository's virtualenv; to run those tests,
use the throwaway environment described in [testing.md](testing.md).

## 2026-08-03 — a guard test fails and the fix is not obvious

**Symptom:** one of the repository-level guards is red.
**Cause and fix, by guard:**

- `test_license_boundary.py` — something imports the GPL plugin. Remove the
  import; the dependency direction only points the other way.
- `test_public_surface.py` — a maintainer-private path got staged. Unstage
  it (`git restore --staged <path>`); nothing under an ignored directory may
  be tracked.
- `test_public_language.py` — a published file contains internal planning
  vocabulary. Reword the file; never widen the guard to pass.
- `test_agents_docs.py` — a pointer file, the docs index, a relative link, or
  the verify script drifted. The assertion message names the exact file.
- `tests/safety/` — stop. Nothing lands until the no-real-money invariant is
  green again; see [exchanges_and_data.md](exchanges_and_data.md).

## 2026-08-03 — `.gitignore` edits break the sdist test

**Symptom:** `test_sdist_contents.py` fails, or the built sdist is
mysteriously empty, after an innocent-looking `.gitignore` change.
**Cause:** that test builds its copy-exclusion set from the **basename** of
every `.gitignore` line. A glob line like `dir/*` becomes `*` and excludes
everything.
**Fix:** the hazard is any path-glob line whose basename resolves to
something broad (`dir/*` becomes `*` and excludes everything). Plain names
and the existing suffix globs (`*.py[cod]`, `*.egg-info/`) are fine because
their basename is the whole pattern, not a bare wildcard; no negations.

## 2026-08-03 — `koval backtest` says no engine is installed

**Symptom:** the CLI refuses to backtest.
**Cause:** this package ships the protocol, not an engine; discovery uses
the `koval.backtest_engines` entry-point group.
**Fix:** install a compatible plugin, then rerun. `koval validate` and
`koval blocks` work without one.

## 2026-08-03 — stale candles in a backtest

**Symptom:** fetched data does not reflect the venue.
**Cause:** the Parquet cache under `data_cache/` serves what it has.
**Fix:** delete `data_cache/` and rerun; see
[exchanges_and_data.md](exchanges_and_data.md).

Update this file when: a failure costs anyone more than ten minutes, or a
listed entry goes stale.
