"""Drive one analysis-function set without touching hardware: the event sequence and its bookkeeping.

`SetDriver` is the one place that calls an `AnalysisFunction` and keeps the notebook in step with it.
Where sweeps come from is an injected `SweepSource`: the runner acquires them with Manager tasks
(`runner.StimsetRunner`), ``tools.replay`` plays recorded MIES sweeps, and the tests synthesize them.
So the replay of recorded cells exercises the same sequencing the rig runs.

The sequence for one set:

1. ``preSet``. AbortSet ends the set here: no sweeps and no ``postSet``, ``SetQC`` False, the result
   fails and ends the chain.
2. For each sweep of the source, while no stop is requested:

   - ``preSweep`` on the source's DAScale-1 layout (AbortSet ends the set as above);
   - ``source.plan`` builds the sweep (and may block, e.g. for the ITI, returning promptly on a stop
     request); the driver adds the function's user epochs;
   - acquisition: ``midSweep`` each time more data has settled, on growing partial data. EarlyStop
     stops acquiring and keeps what was acquired; ZeroCommand (IC only) zeroes the command while
     recording continues; a stop request while the sweep is still recording stops it early. Only the
     first ZeroCommand of a sweep is carried out. Once the source reports that acquisition ended, an
     action returned on data still arriving is recorded but not carried out (the sweep is over);
   - ``midSweep`` once more on the complete data, unless an EarlyStop was taken or the sweep was cut
     short; an action returned then is likewise recorded only;
   - the notebook sweep record (with the function's DAScale), ``postSweep``, then ``SweepQC`` filled
     from the decision if the function did not write it;
   - the decision: 'continue' plays the next sweep, 'endSetPassed'/'endSetFailed' end the set,
     'abort' ends the set and the chain. A sweep stopped by a stop request also ends the set.

3. ``postSet``. If a stop request ended the set (``SetRun.stopped``), the result fails. The driver
   owns the post-set writes: ``SetResult.values`` are merged into the set record, then ``SetQC`` is
   set from the result.
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, ContextManager, Optional, Protocol

import numpy as np

from .core import (
    AbortSet,
    ClampMode,
    EarlyStop,
    EpochTable,
    SetConfig,
    SetResult,
    SweepConfig,
    SweepData,
    SweepDecision,
    ZeroCommand,
)
from .functions.base import AnalysisFunction, RunContext, requireClampMode
from .notebook import Keys, Notebook, SweepRecord

logger = logging.getLogger(__name__)


@dataclass
class PlannedSweep:
    """A sweep a source is about to acquire, with the buffers acquisition fills.

    A source may replace ``data`` at ``finish`` (replay hands over the recording's cached trace),
    so read ``data`` after ``finish``. Functions must not write into ``data``/``command``.
    """

    setSweepIndex: int
    config: SweepConfig  # what preSweep returned
    sweep: int  # experiment-wide sweep number; the notebook key
    clampMode: ClampMode
    sampleInterval: float  # ms
    data: np.ndarray  # pA (VC) / mV (IC), planned length, NaN until acquired
    command: np.ndarray  # mV (VC) / pA (IC), without holding
    epochs: EpochTable  # owned by this sweep: the driver adds the function's user epochs
    dascale: float


class Acquisition(Protocol):
    """One sweep being acquired. Fills ``PlannedSweep.data``/``command``; ``finish`` may replace
    ``data``."""

    def poll(self) -> tuple[int, bool]:
        """Wait briefly for more data; return (settled sample count, whether acquisition ended)."""

    def stopEarly(self, action: EarlyStop) -> None:
        """Stop acquiring now, keeping what was acquired."""

    def zeroCommand(self, action: ZeroCommand) -> float:
        """Stop stimulating for the rest of the sweep; return when that took effect, ms."""

    def finish(self) -> tuple[int, bool]:
        """Write or replace the final ``PlannedSweep.data``; return (settled sample count, whether
        the sweep was cut short)."""


class SweepSource(Protocol):
    """Where a set's sweeps come from."""

    numSweeps: int  # sweeps the set may play

    def layout(self, setSweepIndex: int) -> EpochTable:
        """Return the stimset and test-pulse epochs of set sweep *setSweepIndex* at DAScale 1."""

    def plan(
        self, setSweepIndex: int, config: SweepConfig, stop: Callable[[], bool]
    ) -> PlannedSweep:
        """Return set sweep *setSweepIndex* to acquire with *config*; may block until it can start
        (e.g. the ITI), but must return promptly once *stop* (the driver's stop check) returns True
        (the driver then ends the set without acquiring the sweep)."""

    def acquire(self, sweep: PlannedSweep) -> ContextManager[Acquisition]:
        """Start acquiring *sweep*; leaving the context on an exception abandons the acquisition."""

    def sweepFinished(self, sweep: SweepRun) -> None:
        """Called after ``postSweep`` and the notebook bookkeeping of *sweep*."""


@dataclass(frozen=True)
class MidSweepResult:
    """A ``midSweep`` result other than None, and what the driver did with it."""

    action: EarlyStop | ZeroCommand
    at: float  # ms of acquired data when it was returned
    taken: bool  # carried out
    note: str = ''  # why not, when not taken

    def info(self) -> dict:
        """Return this result as plain values for storage."""
        return {
            'action': type(self.action).__name__,
            'reason': self.action.reason,
            'at': self.at,
            'taken': self.taken,
            'note': self.note,
        }


@dataclass
class SweepRun:
    """What happened in one sweep. Mutable while the sweep runs."""

    planned: PlannedSweep
    numValid: int = 0
    stoppedEarly: bool = False  # acquisition was cut short
    commandZeroedAt: Optional[float] = None  # ms, from Acquisition.zeroCommand
    midSweepCalls: int = 0
    actions: list[MidSweepResult] = field(default_factory=list)  # every non-None midSweep result
    stoppedByUser: bool = False  # a stop request stopped this sweep
    record: Optional[SweepRecord] = None
    decision: Optional[SweepDecision] = None

    def taken(self, kind: type[EarlyStop | ZeroCommand]) -> Optional[MidSweepResult]:
        """Return the *kind* action carried out in this sweep (at most one of each), or None."""
        return next((a for a in self.actions if a.taken and isinstance(a.action, kind)), None)

    @property
    def earlyStop(self) -> Optional[EarlyStop]:
        """The EarlyStop carried out."""
        a = self.taken(EarlyStop)
        return None if a is None else a.action

    @property
    def earlyStopAt(self) -> Optional[float]:
        """ms of acquired data when the carried-out EarlyStop was returned."""
        a = self.taken(EarlyStop)
        return None if a is None else a.at

    @property
    def zeroCommand(self) -> Optional[ZeroCommand]:
        """The ZeroCommand carried out."""
        a = self.taken(ZeroCommand)
        return None if a is None else a.action

    @property
    def zeroCommandAt(self) -> Optional[float]:
        """ms of acquired data when the carried-out ZeroCommand was returned."""
        a = self.taken(ZeroCommand)
        return None if a is None else a.at

    def sweepData(self) -> SweepData:
        p = self.planned
        return SweepData(
            sweep=p.sweep,
            clampMode=p.clampMode,
            sampleInterval=p.sampleInterval,
            data=p.data,
            command=p.command,
            numValid=self.numValid,
            epochs=p.epochs,
            dascale=p.dascale,
            stoppedEarly=self.stoppedEarly,
            commandZeroedAt=self.commandZeroedAt,
        )


@dataclass(frozen=True)
class SetAbort:
    """An AbortSet raised by ``preSet`` (setSweepIndex None) or ``preSweep``."""

    event: str  # 'preSet' or 'preSweep'
    setSweepIndex: Optional[int]
    reason: str

    @property
    def label(self) -> str:
        return self.event if self.setSweepIndex is None else f"{self.event}({self.setSweepIndex})"


@dataclass
class SetRun:
    """Outcome of one set."""

    function: AnalysisFunction
    setConfig: Optional[SetConfig] = None  # None until preSet returned
    sweeps: list[SweepRun] = field(default_factory=list)
    result: Optional[SetResult] = None  # None until the set ended normally or by AbortSet
    endChain: bool = False  # 'abort' decision or AbortSet
    abort: Optional[SetAbort] = None
    stopped: bool = False  # a stop request ended the sweep loop (the result then fails)


def bindFunction(
    cls: type[AnalysisFunction],
    stimset,
    params: dict[str, Any],
    notebook: Notebook,
    context: RunContext,
    name: Optional[str] = None,
) -> AnalysisFunction:
    """Return a *cls* instance for one set, bound to a new set record for stimset *name*.

    *name* defaults to ``stimset.name``.
    """
    fn = cls(stimset, params, notebook, context)
    fn.setRecord = notebook.newSet(stimset.name if name is None else name, cls.analysisType)
    return fn


class SetDriver:
    """Runs the event sequence of one set of a bound analysis function (see the module docstring).

    Parameters
    ----------
    function : AnalysisFunction
        Bound with `bindFunction`; its ``clampMode`` must be 'VC' or 'IC'.
    stop : callable, optional
        Returns True once the set should stop: the current sweep then stops early and the set ends
        with a failed result. Polled between sweeps, by ``SweepSource.plan`` while it blocks, and on
        every ``Acquisition.poll`` that does not report the end of acquisition.
    """

    def __init__(self, function: AnalysisFunction, stop: Callable[[], bool] = lambda: False):
        requireClampMode(type(function))
        self.fn = function
        self.stop = stop
        self.outcome = SetRun(function)

    def run(self, source: SweepSource) -> SetRun:
        """Run the whole set from *source*."""
        if self.preSet() is not None:
            self.runSweeps(source)
        return self.outcome

    def preSet(self) -> Optional[SetConfig]:
        """Call ``preSet``; return its SetConfig, or None when it aborted the set."""
        try:
            self.outcome.setConfig = self.fn.preSet()
        except AbortSet as exc:
            self._abort('preSet', None, exc)
            return None
        return self.outcome.setConfig

    def runSweeps(self, source: SweepSource) -> SetRun:
        """Play the sweeps from *source*, then ``postSet``; call after `preSet` returned a config."""
        out = self.outcome
        for i in range(source.numSweeps):
            if self.stop():
                out.stopped = True
                break
            try:
                config = self.fn.preSweep(i, source.layout(i))
            except AbortSet as exc:
                self._abort('preSweep', i, exc)
                return out
            planned = source.plan(i, config, self.stop)
            if self.stop():
                out.stopped = True
                break
            planned.epochs.add(*config.userEpochs)
            sweep = self._sweep(source, planned)
            out.sweeps.append(sweep)
            source.sweepFinished(sweep)
            out.stopped = sweep.stoppedByUser
            if sweep.decision.action == 'abort':
                out.endChain = True
                break
            if sweep.decision.action != 'continue' or sweep.stoppedByUser:
                break
        self._postSet()
        return out

    def _sweep(self, source: SweepSource, planned: PlannedSweep) -> SweepRun:
        sweep = SweepRun(planned)
        n = len(planned.data)
        lastCalled = 0
        with source.acquire(planned) as acq:
            while True:
                sweep.numValid, done = acq.poll()
                if not done and self.stop():
                    sweep.stoppedByUser = True
                    acq.stopEarly(EarlyStop('stopped by user'))
                    break
                if lastCalled < sweep.numValid < n:
                    lastCalled = sweep.numValid
                    # once acquisition ended, actions are recorded only
                    if self._midSweep(sweep, None if done else acq):
                        break
                if done:
                    break
            sweep.numValid, sweep.stoppedEarly = acq.finish()
        if sweep.earlyStop is None and not sweep.stoppedEarly and lastCalled < sweep.numValid:
            self._midSweep(sweep, None)
        sweep.record = self.fn.notebook.addSweep(
            planned.sweep, self.fn.setRecord.sci, planned.config.dascale
        )
        sweep.decision = self.fn.postSweep(sweep.sweepData())
        sweep.record.values.setdefault(Keys.SWEEP_QC, bool(sweep.decision.sweepPassed))
        return sweep

    def _midSweep(self, sweep: SweepRun, acq: Optional[Acquisition]) -> bool:
        """Call ``midSweep`` and carry out its action (*acq* None: the sweep is over, record only).

        Return whether an EarlyStop was carried out.
        """
        action = self.fn.midSweep(sweep.sweepData())
        sweep.midSweepCalls += 1
        if action is None:
            return False
        if not isinstance(action, (EarlyStop, ZeroCommand)):
            raise TypeError(f"midSweep returned {action!r}")
        at = sweep.numValid * sweep.planned.sampleInterval
        if acq is None:
            sweep.actions.append(MidSweepResult(action, at, False, 'sweep complete'))
            return False
        if isinstance(action, EarlyStop):
            sweep.actions.append(MidSweepResult(action, at, True))
            acq.stopEarly(action)
            return True
        if sweep.zeroCommand is not None:
            sweep.actions.append(MidSweepResult(action, at, False, 'already zeroed'))
            return False
        if sweep.planned.clampMode != 'IC':
            raise ValueError(f"ZeroCommand requires IC, not {sweep.planned.clampMode}")
        sweep.commandZeroedAt = acq.zeroCommand(action)
        sweep.actions.append(MidSweepResult(action, at, True))
        return False

    def _postSet(self) -> None:
        out = self.outcome
        result = self.fn.postSet()
        if out.stopped:
            result = dataclasses.replace(result, passed=False)
        values = self.fn.setRecord.values
        values.update(result.values)
        values[Keys.SET_QC] = bool(result.passed)
        out.result = result

    def _abort(self, event: str, setSweepIndex: Optional[int], exc: AbortSet) -> None:
        out = self.outcome
        out.abort = SetAbort(event, setSweepIndex, str(exc))
        logger.warning(f"{self.fn.setRecord.stimset}: {out.abort.label} aborted the set: {exc}")
        self.fn.setRecord.values[Keys.SET_QC] = False
        out.result = SetResult(passed=False, values={'abortSet': str(exc)})
        out.endChain = True
