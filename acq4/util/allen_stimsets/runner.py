"""Run MIES stimsets with their analysis functions on an ACQ4 patch clamp."""

from __future__ import annotations

import dataclasses
import logging
import queue
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import numpy as np

from acq4.util import Qt, ptime

from . import stimset as stimsetModule
from .amplifier import AmplifierControl, AmplifierScope, commandLimit, testPulseFromClamp
from .core import (
    EarlyStop,
    EpochTable,
    SetConfig,
    SetResult,
    SweepConfig,
    TestPulseSettings,
    ZeroCommand,
    siPerMiesUnit,
)
from .functions.base import AnalysisFunction, RunContext, functionFor, requireClampMode
from .notebook import ASYNC_QC_SKIPPED, Notebook
from .setdriver import PlannedSweep, SetDriver, SetRun, SweepRun, bindFunction
from .stimset import StimsetDef

logger = logging.getLogger(__name__)


_PRIMARY_UNITS = {'VC': 'A', 'IC': 'V'}

# Longest wait on the stop event before the stop check is polled again during an ITI, s.
_STOP_POLL_INTERVAL = 0.05


@dataclass
class _Run:
    """State of one top-level runSet/runChain call."""

    dir: Any  # DirHandle or None
    scope: AmplifierScope
    testPulse: TestPulseSettings  # inserted test pulse
    lastSweepEnd: Optional[float] = (
        None  # ptime.time() at the end of the last sweep's acquired data
    )
    pendingIti: float = 0.0  # s, from the end of the last sweep's data to the next sweep
    pendingExtra: float = 0.0  # s added to the next wait
    sets: list = field(default_factory=list)


class _PartialCopier:
    """Partial-result handler: queues newly settled primary samples as (start, SI array). Runs on
    the task's partial-result emitter thread.
    """

    def __init__(self, devName: str, out: queue.Queue):
        self.devName = devName
        self.out = out
        self.copied = 0
        self.row = None

    def __call__(self, payload, changed):
        if self.devName not in changed:
            return
        res = payload[self.devName]
        n = res.settlement.counts.get('primary', 0)
        if n <= self.copied:
            return
        if self.row is None:
            self.row = res.listColumns(0).index('primary')
            self.out.put(('units', res.columnUnits(0, 'primary')))
        self.out.put((self.copied, np.array(res.asarray()[self.row, self.copied : n])))
        self.copied = n


class StimsetRunner:
    """Plays MIES stimsets on one patch clamp, driving their analysis functions, storage and notebook.

    Each top-level ``runSet``/``runChain``/``runChains`` call is one *run*: it creates
    ``AllenStimsets_NNN`` in *storageDir* (None: store nothing) and leaves the test pulse as it found
    it. The test pulse runs during ITIs when both *testPulseDuringIti* and the set's
    ``SetConfig.testPulseDuringIti`` are true, and is paused while the runner configures the amplifier
    or acquires. The blocking methods run the analysis functions on the calling thread, which must not
    be the GUI thread. Each set is driven by `setdriver.SetDriver`, with this runner's DAQ acquisition
    as its sweep source.

    Amplifier settings an analysis function requests are undone automatically, at the end of one of
    two scopes:

    - set scope (``SetConfig.amplifier``): applied before the set's first sweep, restored when the set
      ends. E.g. PipetteInBath's holding off, Chirp's Bessel filter.
    - run scope (``SetConfig.runAmplifier`` and ``SetResult.runAmplifier``): kept for the following
      sets of the same run and restored when the run ends, i.e. when the ``runSet``/``runChain``/
      ``runChains`` call returns. MIES keeps these for the rest of the cell; the main one is the
      autobias target VM measures (``SetResult.runAmplifier.autobiasTarget``), which later IC sets
      (Rheobase, Ramp, Chirp, ...) hold the cell at and check their baseline against.

    Run-scope settings end with the run because each ACQ4 patch state, entered between runs (e.g.
    by reseal), sets the amplifier up as it needs and expects to find it as it left it. So sets that
    must share a run-scope setting have to be in one run: use `runChains` to play several chains in
    one run (the Autopatch ``run_stimset_chain(..., then=[...])`` action does this, so the chirps
    after X0NRMP..X7RampN3 run at the autobias target VM measured). Auto calibrations (``'auto'``
    pipette offset and bridge balance) are never undone.

    Parameters
    ----------
    clamp : PatchClamp or str
        Clamp device or its name.
    stimsets : dict
        {name: StimsetDef}; also the name list used for indexing.
    notebook : Notebook
        Per-cell notebook; saved after every sweep and set.
    storageDir : DirHandle or None
        Cell directory to create run directories in.
    testPulse : TestPulseSettings, optional
        Inserted test pulse; default ``testPulseFromClamp(clamp)`` at the start of each run.
    paramOverrides : dict, optional
        {stimset name: {analysis parameter: value}} applied over the stimset's parameters.
    manager : Manager, optional
        Default ``getManager()``.
    functions : dict, optional
        {stimset name: AnalysisFunction subclass} used instead of the registry lookup.
    updateInterval : float
        Partial-result interval, s.
    testPulseDuringIti : bool
        Run the clamp's test pulse (and its autobias) between sweeps of sets that allow it.
    stopCheck : callable, optional
        Polled on the runner's thread during sweeps and ITIs; returning True has the same effect as
        `stop`. Lets the caller stop a run from its own thread without a second thread.
    """

    def __init__(
        self,
        clamp,
        stimsets: dict[str, StimsetDef],
        notebook: Notebook,
        storageDir,
        *,
        testPulse: Optional[TestPulseSettings] = None,
        paramOverrides: Optional[dict[str, dict]] = None,
        manager=None,
        functions: Optional[dict[str, type[AnalysisFunction]]] = None,
        updateInterval: float = 0.1,
        testPulseDuringIti: bool = True,
        stopCheck: Optional[Callable[[], bool]] = None,
    ):
        if manager is None:
            from acq4.Manager import getManager

            manager = getManager()
        self.manager = manager
        self.clamp = manager.getDevice(clamp) if isinstance(clamp, str) else clamp
        self.daqName = self.clamp.getDAQName('primary')
        self.stimsets = stimsets
        self.notebook = notebook
        self.storageDir = storageDir
        self.testPulse = testPulse
        self.paramOverrides = dict(paramOverrides or {})
        self.functions = dict(functions or {})
        self.updateInterval = updateInterval
        self.testPulseDuringIti = testPulseDuringIti
        self.stopCheck = stopCheck
        self.amp = AmplifierControl(self.clamp, logger)
        self._stopEvent = threading.Event()
        self._running = threading.Lock()

    # ------------------------------------------------------------------ public API

    def stop(self) -> None:
        """Request the run to end: the current sweep stops early, then the set ends. Thread-safe."""
        self._stopEvent.set()

    @property
    def stopRequested(self) -> bool:
        """Whether `stop` was called during this run or *stopCheck* returns True."""
        return self._stopEvent.is_set() or (self.stopCheck is not None and self.stopCheck())

    def runSet(self, name: str) -> SetResult:
        """Run stimset *name* as a run of its own and return its SetResult. Blocks."""
        name = self._stimsetName(name)
        with self._runScope(start=name, end=name) as run:
            return self._runSet(name, run).result

    def runChain(self, start: str, end: Optional[str] = None) -> list[tuple[str, SetResult]]:
        """Run *start*, then follow indexing and NextStimSetName on each pass, up to and including *end*.

        Stops after a failed set, an abort, ``stop()``, *end*, or a set that names no next stimset.
        Indexing plays the stimsets up to an indexing end in case-insensitive name order. It starts
        from a set's NextIndexingEndStimSetName, or from the start when *end* sorts after *start*
        (what MIES does after EXTPBREAKN names X0NRMP and indexing end X7RampN3). Stimset names
        match case-insensitively, as in MIES. Blocks.
        """
        return self.runChains([(start, end)])

    def runChains(self, chains: list[tuple[str, Optional[str]]]) -> list[tuple[str, SetResult]]:
        """Run several chains, each as `runChain` does, in one run, and return all results in order.

        Run-scope settings (e.g. VM's autobias target) carry over between chains and are restored
        at the end. A chain that ends on a failed set does not stop later chains; ``stop()`` does.
        """
        chains = [
            (self._stimsetName(s), None if e is None else self._stimsetName(e)) for s, e in chains
        ]
        results = []
        with self._runScope(start=chains[0][0], end=chains[-1][1]) as run:
            for start, end in chains:
                if self.stopRequested:
                    break
                results += self._chain(start, end, run)
        return results

    def _chain(self, start: str, end: Optional[str], run: _Run) -> list[tuple[str, SetResult]]:
        results = []
        name = start
        indexEnd = end if end is not None and start.lower() < end.lower() else None
        while True:
            outcome = self._runSet(name, run)
            results.append((name, outcome.result))
            if outcome.endChain or self.stopRequested or not outcome.result.passed or name == end:
                break
            name, indexEnd = self._nextStimset(name, outcome.result, indexEnd)
            if name is None:
                break
        return results

    # ------------------------------------------------------------------ run / set

    @contextmanager
    def _runScope(self, start: str, end: Optional[str]):
        _requireWorkerThread()
        if not self._running.acquire(blocking=False):
            raise RuntimeError("StimsetRunner is already running")
        try:
            self._stopEvent.clear()
            if self.testPulse is not None:
                testPulse, tpSource = self.testPulse, 'given'
            else:
                testPulse, tpSource = testPulseFromClamp(self.clamp)
            runDir = None
            if self.storageDir is not None:
                runDir = self.storageDir.mkdir(
                    'AllenStimsets',
                    autoIncrement=True,
                    info={
                        'dirType': 'StimsetRun',
                        'start': start,
                        'end': end,
                        'clamp': self.clamp.name(),
                        'testPulse': _plain(testPulse),
                        'testPulseSource': tpSource,
                        'paramOverrides': _plain(self.paramOverrides),
                        'testPulseDuringIti': self.testPulseDuringIti,
                        'updateInterval': self.updateInterval,
                        'asyncQC': ASYNC_QC_SKIPPED,
                    },
                )
            run = _Run(dir=runDir, scope=AmplifierScope('run'), testPulse=testPulse)
            tpWasEnabled = self.clamp.testPulseEnabled()
            if self.testPulseDuringIti and not tpWasEnabled:
                self.clamp.enableTestPulse(True)
            try:
                yield run
            finally:
                try:
                    with self._exclusive('restoreRun'):
                        self.amp.restore(run.scope)
                finally:
                    if self.testPulseDuringIti and not tpWasEnabled:
                        # stop while paused but not reserved: a pulse waiting on the reservation then aborts
                        with self.clamp.testPulsePaused():
                            self.clamp.enableTestPulse(False, block=True)
                    if runDir is not None:
                        runDir.setInfo(
                            sets=run.sets,
                            stopped=self.stopRequested,
                            runAmplifierChanges=_plain(run.scope.applied),
                        )
        finally:
            self._running.release()

    def _nextStimset(self, name: str, result: SetResult, indexEnd: Optional[str]):
        if indexEnd is not None and name.lower() < indexEnd.lower():
            names = sorted(self.stimsets, key=str.lower)
            return names[names.index(name) + 1], indexEnd
        if result.nextStimset is None:
            return None, None
        nxt = self._stimsetName(result.nextStimset, f"{name} names next stimset")
        indexEnd = result.nextIndexingEnd
        if indexEnd is not None:
            indexEnd = self._stimsetName(indexEnd, f"{name} names indexing end")
        return nxt, indexEnd

    def _stimsetName(self, name: str, what: str = "stimset") -> str:
        """Return the loaded stimset name matching *name* case-insensitively; KeyError if none."""
        if name in self.stimsets:
            return name
        matches = [k for k in self.stimsets if k.lower() == name.lower()]
        if len(matches) != 1:
            raise KeyError(f"{what} {name!r}, which is not loaded")
        return matches[0]

    def _functionClass(self, name: str, stimset: StimsetDef) -> type[AnalysisFunction]:
        if name in self.functions:
            return self.functions[name]
        if stimset.analysisFunction is None:
            raise ValueError(
                f"stimset {name} has no analysis function; pass one in functions={{...}}"
            )
        return functionFor(stimset.analysisFunction)

    def _runSet(self, name: str, run: _Run) -> SetRun:
        stimset = self.stimsets[name]
        cls = self._functionClass(name, stimset)
        mode = requireClampMode(cls)
        params = dict(stimset.params)
        params.update(self.paramOverrides.get(name, {}))
        context = RunContext(
            autobiasTarget=self.amp.autobiasTarget,
            holding=lambda: self.amp.holding(mode),
            commandLimit=commandLimit(self.clamp, mode, self.manager),
            stimsets=self.stimsets.__getitem__,
        )
        fn = bindFunction(cls, stimset, params, self.notebook, context, name)
        setRecord = fn.setRecord
        driver = SetDriver(fn, stop=lambda: self.stopRequested)
        setDir = None
        setInfo = {
            'dirType': 'StimsetSet',
            'stimset': name,
            'analysisFunction': cls.miesName or cls.__name__,
            'analysisType': cls.analysisType,
            'clampMode': mode,
            'params': _plain(params),
            'sci': setRecord.sci,
        }
        if run.dir is not None:
            setDir = run.dir.mkdir(name, autoIncrement=True, info=setInfo)
        setScope = AmplifierScope(f"{name} set")
        try:
            setConfig = driver.preSet()
            if setConfig is not None:
                setInfo['setConfig'] = _plain(setConfig)
                with self._exclusive('preSet'):
                    self.clamp.setMode(mode)
                    self.amp.apply(setConfig.runAmplifier, mode, run.scope)
                    self.amp.apply(setConfig.amplifier, mode, setScope)
                itiTp = self.testPulseDuringIti and setConfig.testPulseDuringIti
                setInfo['testPulseDuringIti'] = itiTp
                with nullcontext() if itiTp else self.clamp.testPulsePaused():
                    driver.runSweeps(_DaqSource(self, name, stimset, mode, setConfig, setDir, run))
            return driver.outcome
        except Exception as exc:
            setInfo['error'] = repr(exc)
            raise
        finally:
            outcome = driver.outcome
            try:
                with self._exclusive('restoreSet'):
                    self.amp.restore(setScope)
                if outcome.result is not None and outcome.result.runAmplifier.changes():
                    with self._exclusive('postSet'):
                        self.amp.apply(outcome.result.runAmplifier, mode, run.scope)
            finally:
                setInfo['amplifierChanges'] = _plain(setScope.applied)
                if outcome.abort is not None:
                    setInfo['abortSet'] = {
                        'event': outcome.abort.label,
                        'reason': outcome.abort.reason,
                    }
                if outcome.result is not None:
                    setInfo['result'] = _plain(outcome.result)
                    setInfo['endChain'] = outcome.endChain
                setInfo['sweeps'] = list(setRecord.sweeps)
                setInfo['stopped'] = self.stopRequested
                if setDir is not None:
                    setDir.setInfo(setInfo)
                self.notebook.save()
                run.sets.append(
                    {
                        'stimset': name,
                        'sci': setRecord.sci,
                        'passed': outcome.result.passed if outcome.result else None,
                    }
                )

    # ------------------------------------------------------------------ helpers

    def _waitIti(self, run: _Run, itiOverride: Optional[float]) -> dict:
        """Wait ITI + extra from the end of the last sweep's acquired data, or until a stop request.

        The ITI is *itiOverride*, else the last SweepDecision.iti, else the stimset ITI. Return
        ``{'iti', 'extra', 'waited'}`` in s, stored in the sweep's metadata.
        """
        iti = itiOverride if itiOverride is not None else run.pendingIti
        extra = run.pendingExtra
        run.pendingExtra = 0.0
        if run.lastSweepEnd is None:
            return {'iti': iti, 'extra': extra, 'waited': 0.0}
        start = ptime.time()
        deadline = run.lastSweepEnd + iti + extra
        while not self.stopRequested:
            remaining = deadline - ptime.time()
            if remaining <= 0:
                break
            # stop() sets the event at once; stopCheck is polled at this interval
            self._stopEvent.wait(min(remaining, _STOP_POLL_INTERVAL))
        return {'iti': iti, 'extra': extra, 'waited': ptime.time() - start}

    def _taskCommand(
        self, command: np.ndarray, mode: str, dt: float, holding: float, sweepDir
    ) -> dict:
        n = len(command)
        protocol = {'duration': n * dt * 1e-3, 'updateInterval': self.updateInterval}
        if sweepDir is not None:
            protocol.update(storeData=True, storageDir=sweepDir)
        return {
            'protocol': protocol,
            self.daqName: {'rate': 1e3 / dt, 'numPts': n, 'downsample': 1},
            self.clamp.name(): {
                'mode': mode,
                'command': command * siPerMiesUnit(mode, 'command') + holding,
                'recordSecondary': False,
                'recordState': True,
            },
        }

    @contextmanager
    def _exclusive(self, label: str):
        """Pause the test pulse and reserve the clamp and DAQ (waits for a pulse in progress)."""
        with self.clamp.testPulsePaused():
            with self.manager.reserveDevices(
                [self.clamp, self.daqName], reserver=f"StimsetRunner.{label}"
            ):
                yield


@dataclass
class _DaqSweep(PlannedSweep):
    """A planned sweep plus what the DAQ source stores in its ``.index`` info."""

    stimsetStart: float = 0.0  # ms
    iti: Optional[dict] = None  # StimsetRunner._waitIti
    sweepDir: Any = None  # DirHandle or None
    holding: Optional[float] = None  # mV (VC) / pA (IC)
    earlyStopInfo: Optional[dict] = None
    commandZeroInfo: Optional[dict] = None
    endTime: Optional[float] = None  # ptime.time() at the end of the acquired data


class _DaqSource:
    """`setdriver.SweepSource` that acquires each sweep with a Manager task on the clamp and DAQ."""

    def __init__(
        self,
        runner: StimsetRunner,
        name: str,
        stimset: StimsetDef,
        mode: str,
        setConfig: SetConfig,
        setDir,
        run: _Run,
    ):
        self.runner = runner
        self.name = name
        self.stimset = stimset
        self.mode = mode
        self.setConfig = setConfig
        self.setDir = setDir
        self.run = run
        self.testPulse = run.testPulse if setConfig.insertTestPulse else None
        self.numSweeps = stimset.numSweeps

    def _build(self, setSweepIndex: int, dascale: float):
        cfg = self.setConfig
        return stimsetModule.buildSweep(
            self.stimset,
            setSweepIndex,
            dascale,
            cfg.sampleInterval,
            self.mode,
            self.testPulse,
            cfg.userOnsetDelay,
            cfg.terminationDelay,
        )

    def layout(self, setSweepIndex: int) -> EpochTable:
        return self._build(setSweepIndex, 1.0).epochs

    def plan(self, setSweepIndex: int, config: SweepConfig) -> _DaqSweep:
        """Build the sweep, then wait for its ITI."""
        built = self._build(setSweepIndex, config.dascale)
        command = built.command  # a new float array, zeroed in place by a ZeroCommand
        iti = self.runner._waitIti(self.run, config.iti)
        return _DaqSweep(
            setSweepIndex=setSweepIndex,
            config=config,
            sweep=self.runner.notebook.nextSweepNumber(),
            clampMode=self.mode,
            sampleInterval=self.setConfig.sampleInterval,
            data=np.full(len(command), np.nan),
            command=command,
            epochs=built.epochs,
            dascale=config.dascale,
            stimsetStart=built.stimsetStart,
            iti=iti,
        )

    @contextmanager
    def acquire(self, sweep: _DaqSweep):
        runner = self.runner
        clamp = runner.clamp
        mode = sweep.clampMode
        if self.setDir is not None:
            sweep.sweepDir = self.setDir.mkdir('sweep', autoIncrement=True)
        with runner._exclusive('sweep'):
            holding = clamp.getHolding(mode)
            sweep.holding = holding / siPerMiesUnit(mode, 'command')
            task = runner.manager.createTask(
                runner._taskCommand(
                    sweep.command, mode, sweep.sampleInterval, holding, sweep.sweepDir
                )
            )
            acq = _DaqAcquisition(runner, sweep, task)
            task.addPartialResultHandler(_PartialCopier(clamp.name(), acq.queue))
            try:
                task.execute(block=False)
                yield acq
            except BaseException:
                if acq.result is None:
                    task.stop(abort=True)
                raise
            finally:
                if sweep.commandZeroInfo is not None:
                    clamp.setMode(mode)

    def sweepFinished(self, sweep: SweepRun) -> None:
        planned: _DaqSweep = sweep.planned
        decision = sweep.decision
        run = self.run
        run.lastSweepEnd = planned.endTime
        run.pendingIti = decision.iti if decision.iti is not None else self.stimset.iti
        run.pendingExtra += decision.extraIti
        if sweep.earlyStop is not None:
            run.pendingExtra += sweep.earlyStop.extraIti
        info = {
            'dirType': 'StimsetSweep',
            'stimset': self.name,
            'sweep': planned.sweep,
            'sci': sweep.record.sci,
            'setSweepIndex': planned.setSweepIndex,
            'clampMode': planned.clampMode,
            'sampleInterval': planned.sampleInterval,
            'dascale': planned.dascale,
            'stimsetStart': planned.stimsetStart,
            'epochs': _plain(list(planned.epochs)),
            'iti': planned.iti,
            'holding': planned.holding,
            'asyncQC': ASYNC_QC_SKIPPED,
            'midSweep': _plain([a.info() for a in sweep.actions]),
            'earlyStop': planned.earlyStopInfo,
            'commandZero': planned.commandZeroInfo,
            'decision': _plain(decision),
            'numValid': sweep.numValid,
            'stoppedByUser': sweep.stoppedByUser,
            'notebook': _plain(sweep.record.values),
        }
        self.runner.notebook.save()
        if planned.sweepDir is not None:
            planned.sweepDir.setInfo(info)


class _DaqAcquisition:
    """`setdriver.Acquisition` of one running Manager task."""

    def __init__(self, runner: StimsetRunner, sweep: _DaqSweep, task):
        self.runner = runner
        self.sweep = sweep
        self.task = task
        self.queue: queue.Queue = queue.Queue()
        self.dataScale = 1.0 / siPerMiesUnit(sweep.clampMode, 'data')
        self.numValid = 0
        self.result = None
        self.stoppedEarly = False

    def poll(self) -> tuple[int, bool]:
        """Block until the next partial result (at most one update interval), then copy it in."""
        done = self.task.isDone()
        self.numValid = _drain(
            self.queue,
            self.sweep.data,
            self.numValid,
            self.dataScale,
            self.sweep.clampMode,
            timeout=0.0 if done else self.runner.updateInterval,
        )
        return self.numValid, done

    def stopEarly(self, action: EarlyStop) -> None:
        task = self.task
        requested = ptime.time()
        truncated = task.stopEarly()
        self.result = task.getResult()
        protocol = self.result['protocol']  # stopTime / numPtsAcquired exist only when truncated
        self.stoppedEarly = truncated
        self.sweep.earlyStopInfo = {
            'reason': action.reason,
            'extraIti': action.extraIti,
            'requestedAt': (requested - task.startTime) * 1e3,
            'stopLatency': (ptime.time() - requested) * 1e3,  # includes storing the result
            'stoppedAt': (protocol['stopTime'] - task.startTime) * 1e3 if truncated else None,
            'numValidAtRequest': self.numValid,
            'numPtsAcquired': _plain(protocol['numPtsAcquired']) if truncated else None,
            'truncated': truncated,
            'plannedPts': len(self.sweep.data),
        }

    def zeroCommand(self, action: ZeroCommand) -> float:
        task = self.task
        sweep = self.sweep
        requested = ptime.time()
        effective = self.runner.clamp.switchToZeroCurrent()
        zeroedAt = (effective - task.startTime) * 1e3
        sweep.command[min(int(zeroedAt / sweep.sampleInterval), len(sweep.command)) :] = 0.0
        sweep.commandZeroInfo = {
            'reason': action.reason,
            'requestedAt': (requested - task.startTime) * 1e3,
            'commandZeroedAt': zeroedAt,
            'mccLatency': (effective - requested) * 1e3,
            'numValidAtRequest': self.numValid,
        }
        logger.info(
            f"ZeroCommand ({action.reason}) took effect at {zeroedAt:.1f} ms, MCC call {(effective - requested) * 1e3:.1f} ms"
        )
        return zeroedAt

    def finish(self) -> tuple[int, bool]:
        """Replace the partial data with the task's result."""
        sweep = self.sweep
        clampName = self.runner.clamp.name()
        if self.result is None:
            self.result = self.task.getResult()
        if self.result.get(clampName) is None:
            raise RuntimeError(f"sweep {sweep.sweep}: task returned no {clampName} result")
        clampResult = self.result[clampName]
        _checkUnits(clampResult.columnUnits(0, 'primary'), sweep.clampMode)
        primary = np.asarray(clampResult['primary'].asarray(), dtype=float)
        n = len(sweep.data)
        nAcq = min(len(primary), n)
        sweep.endTime = self.task.startTime + nAcq * sweep.sampleInterval * 1e-3
        sweep.data[:nAcq] = primary[:nAcq] * self.dataScale
        sweep.data[nAcq:] = np.nan
        return nAcq, self.stoppedEarly


def _drain(
    q: queue.Queue, data: np.ndarray, numValid: int, scale: float, mode: str, timeout: float
) -> int:
    """Copy queued partial chunks into *data* (MIES units); return the new settled count.

    Waits up to *timeout* s for the first chunk.
    """
    block = timeout > 0
    while True:
        try:
            item = q.get(block=block, timeout=timeout if block else None)
        except queue.Empty:
            return numValid
        block = False
        if item[0] == 'units':
            _checkUnits(item[1], mode)
            continue
        start, chunk = item
        end = min(start + len(chunk), len(data))
        data[start:end] = chunk[: end - start] * scale
        numValid = max(numValid, end)


def _checkUnits(units: str, mode: str) -> None:
    if units != _PRIMARY_UNITS[mode]:
        raise ValueError(f"primary signal is in {units!r}; {mode} needs {_PRIMARY_UNITS[mode]!r}")


def _requireWorkerThread() -> None:
    app = Qt.QCoreApplication.instance()
    if app is not None and Qt.QThread.currentThread() == app.thread():
        raise RuntimeError("StimsetRunner blocks; run it on a worker thread, not the GUI thread")


def _plain(obj):
    """Return *obj* as nested dict/list/str/number for .index metadata."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _plain(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, EpochTable):
        return [_plain(ep) for ep in obj]
    if isinstance(obj, dict) or hasattr(obj, 'items') and callable(obj.items):
        return {str(k): _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, np.generic):
        return _plain(obj.item())
    if isinstance(obj, float) and not np.isfinite(obj):
        return None  # .index files cannot read nan/inf back
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    return repr(obj)
