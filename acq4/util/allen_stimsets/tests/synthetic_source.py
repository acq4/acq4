"""A `setdriver.SweepSource` of synthetic sweeps, for driving analysis functions in tests."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Callable, Optional

import numpy as np

from acq4.util.allen_stimsets.core import EarlyStop, EpochTable, SweepConfig, ZeroCommand
from acq4.util.allen_stimsets.setdriver import PlannedSweep, SweepRun


class SyntheticSource:
    """Plays AD traces computed from each sweep's command, *chunk* ms more per poll.

    Parameters
    ----------
    notebook : Notebook
        Sweeps are numbered from ``notebook.nextSweepNumber()``, or from *firstSweep*.
    numSweeps : int
    clampMode : str
    sampleInterval : float
        ms.
    build : callable
        ``build(setSweepIndex, dascale) -> (command, epochs)``: the command (MIES units, without
        holding) and a new epoch table, at *dascale*; called with 1.0 for ``preSweep``'s layout.
    response : callable
        ``response(planned) -> AD trace``, full length, from the planned sweep's (setSweepIndex,
        config, command, epochs). Called again after a ZeroCommand, with the command zeroed from the
        acquired time on.
    chunk : float
        ms of new data per poll.
    stopAfter : float, optional
        ms after which acquisition ends (cut short, as by a user stop).
    """

    def __init__(
        self,
        notebook,
        numSweeps: int,
        clampMode: str,
        sampleInterval: float,
        build: Callable[[int, float], tuple[np.ndarray, EpochTable]],
        response: Callable[[PlannedSweep], np.ndarray],
        chunk: float = 50.0,
        stopAfter: Optional[float] = None,
        firstSweep: Optional[int] = None,
    ):
        self.notebook = notebook
        self.numSweeps = numSweeps
        self.clampMode = clampMode
        self.sampleInterval = sampleInterval
        self.build = build
        self.response = response
        self.chunk = chunk
        self.stopAfter = stopAfter
        self.nextSweep = firstSweep

    def layout(self, setSweepIndex: int) -> EpochTable:
        return self.build(setSweepIndex, 1.0)[1]

    def plan(self, setSweepIndex: int, config: SweepConfig, stop) -> PlannedSweep:
        command, epochs = self.build(setSweepIndex, config.dascale)
        sweep = self.notebook.nextSweepNumber() if self.nextSweep is None else self.nextSweep
        if self.nextSweep is not None:
            self.nextSweep += 1
        return PlannedSweep(
            setSweepIndex=setSweepIndex,
            config=config,
            sweep=sweep,
            clampMode=self.clampMode,
            sampleInterval=self.sampleInterval,
            data=np.full(len(command), np.nan),
            command=np.array(command, dtype=float),
            epochs=epochs,
            dascale=config.dascale,
        )

    @contextmanager
    def acquire(self, sweep: PlannedSweep):
        yield _SyntheticAcquisition(self, sweep)

    def sweepFinished(self, sweep: SweepRun) -> None:
        pass


class _SyntheticAcquisition:
    def __init__(self, source: SyntheticSource, sweep: PlannedSweep):
        self.sweep = sweep
        self.response = source.response
        self.full = np.asarray(self.response(sweep), dtype=float)
        dt = sweep.sampleInterval
        self.step = max(1, int(round(source.chunk / dt)))
        n = len(self.full)
        self.end = n if source.stopAfter is None else min(n, int(round(source.stopAfter / dt)))
        self.pos = 0

    def poll(self) -> tuple[int, bool]:
        new = min(self.pos + self.step, self.end)
        self.sweep.data[self.pos : new] = self.full[self.pos : new]
        self.pos = new
        return new, new >= self.end

    def stopEarly(self, action: EarlyStop) -> None:
        self.end = self.pos

    def zeroCommand(self, action: ZeroCommand) -> float:
        self.sweep.command[self.pos :] = 0.0
        self.full = np.asarray(self.response(self.sweep), dtype=float)
        return self.pos * self.sweep.sampleInterval

    def finish(self) -> tuple[int, bool]:
        return self.pos, self.pos < len(self.sweep.data)
