<!-- Maintained by the `architecture-friction` agent skill. Humans welcome. -->

# Architecture friction

Places where this codebase's structure made a change harder than it should have
been, and the refactors that would relieve them.

This is **not** a bug tracker or a TODO list. Every entry answers one question:
*what would have made a change we actually made easy?*

- `## <a refactor direction>` — states a direction ("rework device locking so it
  can span threads"), not a specific design and not a place. Under it, one dated
  bullet per time that friction was felt.
- An occurrence may sit under several headings if any of those refactors would
  have relieved it. Its `(slug)` is identical in each, so all copies can be
  found and removed together when one lands.
- `## Unfiled` — raw notes captured mid-work, not yet sorted. An unsorted note
  still beats a forgotten one.
- `## Done` — refactors that landed, with dates, so the same friction doesn't
  get re-logged from scratch.

**Three bullets under one heading means the refactor is due.**

Adding an entry costs one line. Please add them.

## Give the orchestrator a boundary between a protocol's actions

P1.5 traded the `Protocol` DAG (`_walk`/`_runAction`) for plain-function
protocols. Worth it — but the orchestrator lost every per-action boundary with
it, and now regains control only when `run()` returns. Each time it needs to
interpose something mid-cell, that something has to be injected onto
`ExecutionContext` and called by whatever the author happens to run.

- [2026-07-28] (autopatch-next-cell-midpoll) "Next cell" was dropped for the
  whole duration of a cell; had to inject `next_cell_requested` onto ctx and
  poll it from inside actions.fsm, because there is no boundary the orchestrator
  can check at. Still no checkpoint at all for a protocol that never enters an
  FSM-driving action.
- [2026-09-04] (autopatch-pause-checkpoint) Same for Pause. Ended up triggering
  `ctx.checkpoint()` from `ctx.log_action()` — a *reporting* seam — because
  opening a log entry is the only thing present at every action boundary, plus a
  `pausable` flag there for the two gaps the rig cannot hold at. A third
  occurrence, or a second per-action policy (retry, timeout, skip), means the
  boundary should become a declared thing again.
- [2026-11-10] (seal-economics-outcome-record) A cell's patch outcome record --
  terminal state, seal episode duration, clamp quality -- is produced inside
  `actions.fsm._drive_fsm`, but the cell's lifecycle is the orchestrator's. Wrote
  it from the action via `setInfo` (following `_recordNucleusTube`) because
  nothing lets the orchestrator see an action's *result*: the two occurrences
  above are about interposing control, this one about collecting a value back.
  Third occurrence, so the tally this heading set for itself has fired --
  direction recorded in acq4/acq4#647, not scheduled.

## Unfiled

- [2026-10-27] (tile-detector-deferred-seed) Deferring tracker seeding meant
  stashing a fifth undeclared attribute on acq4_automation's `Cell`
  (`seed_tracking`, after `volume`/`tile_center`/`detection_prefix`/
  `detection_models`) and reading it back across the detector-producer seam with
  `getattr`. The four before it were write-only provenance; this one is a
  contract between two modules that exists only as prose in `CellProducer`'s
  docstring, so nothing checks that a detector supplies it or that a cell can
  accept it.
- [2026-12-15] (seed-whole-tile-stack) Seeding a survey cell's tracker from its
  tile stack (#697) reads the whole stack from disk for every cell, even when
  several cells share a tile, because `CameraCellTracker.initialize_from_stack`
  only accepts a list of whole-plane Frames. The tracker's cut no longer copies
  the stack (it builds only the reference box), so the cost is one stack in
  memory per cell while it is seeded. Fine at mini-rig sizes. The fix would be a
  seeding API that takes a memory-mapped stack plus a transform and slices the
  search box itself.
- [2026-12-15] (survey-edge-margin) Survey-time edge screening
  (`_at_stack_edge`) asks `can_cut_reference`, which checks only the reference
  margin. A cell 20-40 µm from a stack face passes it, then seeds with no
  re-centring source (the wider search-margin cut fails) until its first
  refresh; only an info log records that. Accepted in review of #697 (D7) rather
  than screening at the wider margin, which would discard cells that track fine.
