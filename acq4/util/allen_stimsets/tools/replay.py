"""Offline replay of ported analysis functions over recorded MIES stimset cycles.

Plays one recorded SCI (or a whole recording, in order) through an ``AnalysisFunction`` with the
runner's own set driver (`setdriver.SetDriver`), using the recorded sweeps as its sweep source. Data
is always what MIES recorded; the function's requests (DAScale, EarlyStop, ZeroCommand, set end) are
recorded and compared with the labnotebook. Validation tooling: needs recorded MIES NWB files.
"""

from __future__ import annotations

import math
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Mapping, Optional, Sequence

import numpy as np

from ..core import EarlyStop, Epoch, EpochTable, SweepConfig, ZeroCommand
from ..functions.base import AnalysisFunction, RunContext, functionFor
from ..notebook import Notebook
from ..setdriver import PlannedSweep, SetDriver, SetRun, SweepRun, bindFunction
from ..stimset import StimsetDef
from .mies_nwb import LBN_PREFIX, UNKNOWN_MODE, MiesRecording, MiesSet, MiesSweep, userKey

# user-epoch name prefixes MIES adds during MID_SWEEP; a port cannot produce them in preSweep
MID_SWEEP_EPOCH_PREFIXES = ('U_BLC',)


@dataclass
class SweepComparison:
    """One replayed sweep: the driver's record of it (*run*) next to what MIES recorded."""

    run: SweepRun
    miesSetSweepIndex: int  # MIES's stimset sweep index
    miesDascale: float
    miesStoppedEarly: bool
    miesAcquired: float  # ms
    miesStoppedByUser: bool  # MIES DAQ button stopped acquisition during or after this sweep
    miesSweepPassed: Optional[bool]  # None when MIES writes no Sweep QC (e.g. PSQ_Rheobase)
    miesContinued: bool  # MIES acquired another sweep of this SCI
    exhausted: bool  # this was the stimset's last sweep
    dascaleRtol: float = 1e-6
    stopTolerance: float = 100.0  # ms
    userEpochDiffs: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def dascale(self) -> float:
        """The DAScale the function requested."""
        return self.run.planned.config.dascale

    def mismatches(self) -> list[str]:
        out = []
        run = self.run
        decision = run.decision
        if not math.isclose(self.dascale, self.miesDascale, rel_tol=self.dascaleRtol, abs_tol=1e-9):
            out.append(f"DAScale {self.dascale:g} != MIES {self.miesDascale:g}")
        if self.miesSweepPassed is not None and decision.sweepPassed != self.miesSweepPassed:
            out.append(f"sweep QC {int(decision.sweepPassed)} != MIES {int(self.miesSweepPassed)}")
        miesStop = self.miesStoppedEarly and not self.miesStoppedByUser
        if (run.earlyStop is not None) != miesStop:
            ours = f"at {run.earlyStopAt:.1f} ms" if run.earlyStop else "no"
            mies = f"at {self.miesAcquired:.1f} ms" if miesStop else "no"
            out.append(f"early stop {ours}, MIES {mies}")
        elif (
            run.earlyStop is not None
            and abs(run.earlyStopAt - self.miesAcquired) > self.stopTolerance
        ):
            out.append(
                f"early stop at {run.earlyStopAt:.1f} ms, MIES at {self.miesAcquired:.1f} ms"
            )
        ended = decision.action != 'continue'
        if ended and self.miesContinued:
            out.append(f"action {decision.action}, MIES continued")
        elif (
            not ended
            and not self.miesContinued
            and not self.exhausted
            and not self.miesStoppedByUser
        ):
            out.append("action continue, MIES ended the set")
        out.extend(self.userEpochDiffs)
        return out


@dataclass
class SetComparison:
    """One replayed SCI: the driver's record of it (*run*) next to what MIES recorded."""

    mset: MiesSet
    miesName: str
    run: SetRun
    miesSetPassed: Optional[bool] = None
    miesClampMode: str = ''
    miesSampleInterval: float = float('nan')
    sweeps: list[SweepComparison] = field(default_factory=list)
    unreplayed: list[int] = field(
        default_factory=list
    )  # MIES sweeps after the function ended the set

    @property
    def aborted(self) -> Optional[str]:
        """The AbortSet as 'event: reason' (preSweep with the recorded sweep number); None if none."""
        abort = self.run.abort
        if abort is None:
            return None
        where = abort.label
        if abort.setSweepIndex is not None:
            where += f" sweep {self.mset.sweeps[abort.setSweepIndex]}"
        return f"{where}: {abort.reason}"

    def mismatches(self) -> list[str]:
        out = []
        run = self.run
        if run.abort is not None:
            out.append(f"aborted ({self.aborted}), MIES ran the set")
        if run.setConfig is not None:
            clampMode = run.function.clampMode
            if clampMode != self.miesClampMode:
                out.append(f"clamp mode {clampMode} != MIES {self.miesClampMode}")
            si = run.setConfig.sampleInterval
            if not math.isclose(si, self.miesSampleInterval, rel_tol=1e-9):
                out.append(f"sample interval {si:g} != MIES {self.miesSampleInterval:g} ms")
        if (
            run.abort is None
            and self.miesSetPassed is not None
            and run.result.passed != self.miesSetPassed
        ):
            out.append(f"set QC {int(run.result.passed)} != MIES {int(self.miesSetPassed)}")
        for s in self.sweeps:
            out.extend(f"sweep {s.run.planned.sweep}: {m}" for m in s.mismatches())
        return out


@dataclass
class ReplayResult:
    """Replay of a recording: compared sets and SCIs skipped for lack of a ported function."""

    recording: MiesRecording
    notebook: Notebook
    sets: list[SetComparison] = field(default_factory=list)
    skipped: list[tuple[MiesSet, str]] = field(default_factory=list)  # (set, reason)

    def mismatches(self) -> list[str]:
        return [
            f"{c.mset.stimset} (SCI {c.mset.sci}): {m}" for c in self.sets for m in c.mismatches()
        ]

    def report(self) -> str:
        return formatReport(self.sets, self.skipped)


def unscaledLayout(epochs: EpochTable, dascale: float) -> EpochTable:
    """Return *epochs* with stimset-epoch amplitudes (``E*``) divided by *dascale* (DAScale 1 layout)."""
    out = []
    for ep in epochs:
        if ep.name.startswith('E') and not math.isnan(ep.amplitude):
            amp = ep.amplitude / dascale if dascale != 0 else float('nan')
            ep = Epoch(ep.name, ep.start, ep.end, amp, ep.tags)
        out.append(ep)
    return EpochTable(out)


def stimsetLookup(recording: MiesRecording, stimsets) -> Callable[[str], StimsetDef]:
    """Return a name -> ``StimsetDef`` lookup.

    *stimsets*: 'nwb' (embedded stimsets via ``stimset.loadStimsets``), 'labnotebook'
    (``MiesRecording.labnotebookStimset`` of the first sweep that played the stimset), or a mapping.
    """
    if stimsets == 'nwb':
        table = recording.stimsets()
        return table.__getitem__
    if stimsets == 'labnotebook':
        cache: dict[str, StimsetDef] = {}

        def lookup(name: str):
            if name not in cache:
                for s in recording.sweeps():
                    if s.stimset == name:
                        cache[name] = recording.labnotebookStimset(s.sweep, s.headstage)
                        break
                else:
                    raise KeyError(name)
            return cache[name]

        return lookup
    return stimsets.__getitem__


def labnotebookContext(recording: MiesRecording, current: Callable[[], MiesSweep]) -> RunContext:
    """Return a ``RunContext`` reading autobias and holding from the labnotebook of ``current()``.

    ``commandLimit`` is fixed at the value for the sweep current when this is called.
    """

    def autobiasTarget():
        s = current()  # 'Autobias Vcom' is the panel target, recorded whether or not autobias is on
        return recording.setting(s.sweep, 'Autobias Vcom', s.headstage)

    s0 = current()
    return RunContext(
        autobiasTarget=autobiasTarget,
        holding=lambda: current().holding,
        commandLimit=recording.commandLimit(s0.sweep, s0.headstage),
    )


def replaySet(
    recording: MiesRecording,
    mset: MiesSet,
    cls: Optional[type[AnalysisFunction]] = None,
    notebook: Optional[Notebook] = None,
    stimsets='nwb',
    chunk: float = 100.0,
    stopTolerance: Optional[float] = None,
    dascaleRtol: float = 1e-6,
) -> SetComparison:
    """Replay one recorded SCI through an analysis function.

    Parameters
    ----------
    cls : function class; defaults to ``functionFor(mset.analysisFunction)``.
    notebook : notebook the set is recorded in (a new one when None).
    stimsets : see ``stimsetLookup``; a callable lookup is used as is.
    chunk : ms of new data per ``midSweep`` call; the last call has all recorded samples.
    stopTolerance : allowed |our EarlyStop time - MIES acquired time| in ms; defaults to *chunk*.

    The set runs through `setdriver.SetDriver`, so sequencing and notebook bookkeeping are the
    runner's. The source feeds the recorded AD in *chunk* ms steps up to the last recorded sample;
    ``postSweep`` gets every recorded sample, whatever the function requested: an EarlyStop ends the
    ``midSweep`` calls but not the data, and after a ZeroCommand ``commandZeroedAt`` is the acquired
    time at the request while ``command`` stays as recorded. ``SweepData.dascale`` is the recorded
    DAScale; the notebook records the function's. An aborted set has ``run.abort`` set.
    """
    notebook = Notebook() if notebook is None else notebook
    cls = functionFor(mset.analysisFunction) if cls is None else cls
    lookup = stimsets if callable(stimsets) else stimsetLookup(recording, stimsets)
    source = _RecordedSource(recording, mset, chunk)
    context = labnotebookContext(recording, source.inProgress)
    miesName = mset.analysisFunction or cls.miesName
    first = source.recorded(0)
    af = bindFunction(cls, lookup(mset.stimset), mset.params, notebook, context, mset.stimset)
    run = SetDriver(af).run(source)
    cmp = SetComparison(
        mset=mset,
        miesName=miesName,
        run=run,
        miesClampMode=first.clampMode,
        miesSampleInterval=first.sampleInterval,
        miesSetPassed=_miesSetPassed(recording, mset, miesName),
        unreplayed=mset.sweeps[len(run.sweeps) :],
    )

    tol = chunk if stopTolerance is None else stopTolerance
    numSweeps = recording.stimWaveNote(first.sweep, mset.headstage)['numSweeps']
    hs = mset.headstage
    for k, sweep in enumerate(run.sweeps):
        ms = recording.sweep(sweep.planned.sweep, hs)
        comp = SweepComparison(
            run=sweep,
            miesSetSweepIndex=ms.setSweepIndex,
            miesDascale=ms.dascale,
            miesStoppedEarly=ms.stoppedEarly,
            miesAcquired=ms.acquiredDuration,
            miesStoppedByUser=ms.stoppedByUser,
            miesSweepPassed=(
                _bool(recording.setting(ms.sweep, userKey(miesName, 'Sweep QC'), hs, UNKNOWN_MODE))
                if miesName in LBN_PREFIX
                else None
            ),
            miesContinued=k < len(mset.sweeps) - 1,
            exhausted=ms.setSweepIndex >= numSweeps - 1,
            dascaleRtol=dascaleRtol,
            stopTolerance=tol,
        )
        comp.userEpochDiffs = _userEpochDiffs(recording, ms, sweep.planned.config.userEpochs)
        if ms.setSweepIndex != k:
            comp.notes.append(f"stimset sweep {ms.setSweepIndex} played as set sweep {k}")
        if ms.clampMode != cls.clampMode:
            comp.notes.append(f"MIES clamp mode {ms.clampMode}")
        if ms.stoppedByUser:
            comp.notes.append("MIES DAQ stopped by user")
        cmp.sweeps.append(comp)
    return cmp


def replayRecording(
    recording: MiesRecording,
    functions: Optional[Mapping[str, type[AnalysisFunction]]] = None,
    notebook: Optional[Notebook] = None,
    stimsets='nwb',
    include: Optional[Callable[[MiesSet], bool]] = None,
    **kwargs,
) -> ReplayResult:
    """Replay every SCI that has a ported analysis function, in acquisition order, into one notebook.

    *functions* maps MIES names to classes (default: ``functionFor``; unported names are skipped).
    *include* filters SCIs. Other keyword arguments go to ``replaySet``.
    """
    result = ReplayResult(recording, Notebook() if notebook is None else notebook)
    lookup = stimsetLookup(recording, stimsets)
    for mset in recording.sets():
        if mset.analysisFunction is None:
            result.skipped.append((mset, 'no analysis function'))
            continue
        if include is not None and not include(mset):
            result.skipped.append((mset, 'excluded'))
            continue
        if functions is not None:
            cls = functions.get(mset.analysisFunction)
        else:
            try:
                cls = functionFor(mset.analysisFunction)
            except KeyError:
                cls = None
        if cls is None:
            result.skipped.append((mset, f'{mset.analysisFunction} not ported'))
            continue
        result.sets.append(replaySet(recording, mset, cls, result.notebook, lookup, **kwargs))
    return result


class _RecordedSource:
    """`setdriver.SweepSource` playing the recorded sweeps of one SCI, in order."""

    def __init__(self, recording: MiesRecording, mset: MiesSet, chunk: float):
        self.recording = recording
        self.mset = mset
        self.chunk = chunk
        self.numSweeps = len(mset.sweeps)
        self.finished = 0  # sweeps the driver has finished (sweepFinished calls)
        self._epochs: Optional[tuple[int, EpochTable]] = None  # (set sweep, its recorded layout)

    def recorded(self, setSweepIndex: int) -> MiesSweep:
        """Return the recorded sweep played as set sweep *setSweepIndex*."""
        return self.recording.sweep(self.mset.sweeps[setSweepIndex], self.mset.headstage)

    def inProgress(self) -> MiesSweep:
        """Return the recorded sweep the driver is on: the one after those it finished (from
        preSweep through postSweep), the last once all are finished. The RunContext reads it."""
        return self.recorded(min(self.finished, self.numSweeps - 1))

    def _plannedEpochs(self, setSweepIndex: int) -> EpochTable:
        if self._epochs is None or self._epochs[0] != setSweepIndex:
            ms = self.recorded(setSweepIndex)
            self._epochs = (setSweepIndex, self.recording.plannedEpochs(ms.sweep, ms.headstage))
        return self._epochs[1]

    def layout(self, setSweepIndex: int) -> EpochTable:
        return unscaledLayout(
            self._plannedEpochs(setSweepIndex), self.recorded(setSweepIndex).dascale
        )

    def plan(self, setSweepIndex: int, config: SweepConfig, stop) -> PlannedSweep:
        ms = self.recorded(setSweepIndex)
        return PlannedSweep(
            setSweepIndex=setSweepIndex,
            config=config,
            sweep=ms.sweep,
            clampMode=ms.clampMode,
            sampleInterval=ms.sampleInterval,
            data=np.full(ms.numPoints, np.nan),
            command=ms.command,  # read-only here: zeroCommand leaves the recorded command as is
            epochs=self._plannedEpochs(setSweepIndex).copy(),
            dascale=ms.dascale,
        )

    @contextmanager
    def acquire(self, sweep: PlannedSweep):
        yield _RecordedAcquisition(self.recorded(sweep.setSweepIndex), sweep, self.chunk)

    def sweepFinished(self, sweep: SweepRun) -> None:
        self.finished += 1


class _RecordedAcquisition:
    """`setdriver.Acquisition` of a recorded sweep: *chunk* ms more data per poll, as recorded."""

    def __init__(self, ms: MiesSweep, sweep: PlannedSweep, chunk: float):
        self.ms = ms
        self.recorded = ms.data
        self.sweep = sweep
        self.step = max(1, int(round(chunk / ms.sampleInterval)))
        self.pos = 0

    def poll(self) -> tuple[int, bool]:
        """Report the end only on a poll that brings no new data.

        A recording MIES stopped early ends at the chunk on which MIES's function stopped it, while
        MIES was still acquiring, so a matching EarlyStop on that chunk must reach a live acquisition
        to be carried out, as MIES's was. (The rig's DAQ source can instead report done on a poll
        that still brings the final data; SetDriver's record-only midSweep rule exists for that.)
        """
        new = min(self.pos + self.step, self.ms.numValid)
        if new == self.pos:
            return new, True
        self.sweep.data[self.pos : new] = self.recorded[self.pos : new]
        self.pos = new
        return new, False

    def stopEarly(self, action: EarlyStop) -> None:
        pass  # the recording is what it is; the request is compared with MIES's

    def zeroCommand(self, action: ZeroCommand) -> float:
        return self.pos * self.ms.sampleInterval

    def finish(self) -> tuple[int, bool]:
        # the recording's cached trace (planned length, NaN after the last acquired sample) replaces
        # the acquisition buffer, so a kept comparison holds no copy of it
        self.sweep.data = self.recorded
        return self.ms.numValid, self.ms.stoppedEarly


def _userEpochDiffs(
    recording: MiesRecording, ms: MiesSweep, ours: Sequence[Epoch], tol: float = 1e-3
) -> list[str]:
    """Compare the function's user epochs with MIES's; MIES mid-sweep epochs and epochs past an early
    stop are not compared."""
    acquiredEnd = ms.acquiredDuration
    mies = {
        ep.name: ep
        for ep in recording.epochs(ms.sweep, ms.headstage)
        if ep.tags.get('TreeLevel') == '-1' and not ep.name.startswith(MID_SWEEP_EPOCH_PREFIXES)
    }
    out = []
    for ep in ours:
        if ms.stoppedEarly and ep.start >= acquiredEnd:
            mies.pop(ep.name, None)
            continue
        m = mies.pop(ep.name, None)
        if m is None:
            out.append(f"user epoch {ep.name} not in MIES")
        elif abs(m.start - ep.start) > tol or (
            abs(m.end - ep.end) > tol and not (ms.stoppedEarly and m.end <= ep.end)
        ):
            out.append(
                f"user epoch {ep.name} {ep.start:g}-{ep.end:g} != MIES {m.start:g}-{m.end:g} ms"
            )
    out.extend(f"MIES user epoch {name} missing" for name in mies)
    return out


def _miesSetPassed(recording: MiesRecording, mset: MiesSet, miesName: str) -> Optional[bool]:
    if miesName not in LBN_PREFIX:
        return None
    key = userKey(miesName, 'Set QC')
    for sw in reversed(mset.sweeps):
        v = recording.setting(sw, key, mset.headstage, UNKNOWN_MODE)
        if v is not None:
            return _bool(v)
    return None


def _bool(v) -> Optional[bool]:
    return None if v is None else bool(v)


def _fmt(v, spec='g') -> str:
    if v is None:
        return '-'
    if isinstance(v, bool):
        return str(int(v))
    return format(v, spec)


def formatReport(sets: Sequence[SetComparison], skipped: Sequence[tuple[MiesSet, str]] = ()) -> str:
    """Return a text table of replayed sets and sweeps; mismatching rows end with their mismatches."""
    lines = []
    for c in sets:
        ours = 'abort' if c.run.abort is not None else _fmt(c.run.result.passed)
        lines.append(
            f"SCI {c.mset.sci}  {c.mset.stimset}  {c.miesName}  HS{c.mset.headstage}  "
            f"set QC {ours}/{_fmt(c.miesSetPassed)}"
        )
        lines.extend(f"  !! {m}" for m in c.mismatches() if not m.startswith('sweep '))
        lines.append(
            f"  {'sweep':>5} {'idx':>3} {'DAScale ours/MIES':>20} {'stop ms ours/MIES':>21} "
            f"{'QC':>5} {'action':>14} {'MIES':>5}"
        )
        for s in c.sweeps:
            miesStop = f"{s.miesAcquired:.1f}" if s.miesStoppedEarly else '-'
            ourStop = f"{s.run.earlyStopAt:.1f}" if s.run.earlyStop else '-'
            miesNext = 'cont' if s.miesContinued else ('user' if s.miesStoppedByUser else 'end')
            decision = s.run.decision
            row = (
                f"  {s.run.planned.sweep:>5} {s.miesSetSweepIndex:>3} {_fmt(s.dascale):>9} / {_fmt(s.miesDascale):<8} "
                f"{ourStop:>9} / {miesStop:<9} {_fmt(decision.sweepPassed)}/{_fmt(s.miesSweepPassed)}   "
                f"{decision.action:>14} {miesNext:>5}"
            )
            mm = s.mismatches()
            if mm:
                row += '  !! ' + '; '.join(mm)
            if s.notes:
                row += '  (' + '; '.join(s.notes) + ')'
            lines.append(row)
        if c.unreplayed:
            lines.append(f"  not replayed (function ended the set): {c.unreplayed}")
    for mset, reason in skipped:
        lines.append(
            f"skipped SCI {mset.sci} {mset.stimset} sweeps {mset.sweeps[0]}-{mset.sweeps[-1]}: {reason}"
        )
    return '\n'.join(lines)
