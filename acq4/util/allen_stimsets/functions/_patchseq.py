"""Helpers shared by the current-clamp patch-seq functions SP, RB, RA and CR.

Notebook value names below are written in MIES units (ms, pA, mV, MOhm); names other functions
read are in ``notebook.Keys``.
"""

from __future__ import annotations

import dataclasses
import math
from typing import Any, Literal, Optional

import numpy as np

from .. import qc
from ..core import EpochTable, SweepData, truncPoints
from ..notebook import Keys, SetRecord
from .base import AnalysisFunction

STEP_SIZE = 'StepSize'  # pA; SP: step after this sweep's update, RB: this sweep's step
INITIAL_SCALE = 'InitialScale'  # pA, set value (RB, CR)

DAC_STEPS = 32768  # 16-bit DAC: steps from 0 to full scale
DASCALE_ZERO_TOL = 1e-2  # pA; MIES CheckIfSmall(DAScale, tol=1e-14 A)


def lastSetValue(setRecord: SetRecord, notebook, key: str) -> Any:
    """Return *key* from the set's values, else from its newest sweep with it; None if absent."""
    if key in setRecord.values:
        return setRecord.values[key]
    for sweep in reversed(setRecord.sweeps):
        values = notebook.sweep(sweep).values
        if key in values:
            return values[key]
    return None


class PatchSeqIC(AnalysisFunction):
    """Base for SP, RB, RA, CR: parameter checks, DAScale limit check, planned command, pulse
    duration, notebook access.

    Subclasses call ``checkCommonParams`` in ``preSet`` and set ``self.sweepIndex`` and
    ``self.dascale`` (pA) in ``preSweep``.
    """

    clampMode = 'IC'

    sweepIndex: int = 0
    dascale: float = 0.0
    _plannedCache: Optional[tuple] = None  # (key, planned command) of the last plannedCommand call
    _pulseCache: Optional[tuple] = None  # (key, duration) of the last pulseDuration call

    def checkCommonParams(self) -> None:
        """Raise AbortSet when ``AsyncQCChannels`` is missing (MIES requires it; the async QC
        itself is skipped)."""
        self.param('AsyncQCChannels')

    def isLastSweep(self) -> bool:
        return self.sweepIndex >= self.stimset.numSweeps - 1

    def outOfRange(self, dascale: float) -> Optional[bool]:
        """Return whether *dascale* (pA) fails the limit check for the next stimset sweep.

        Returns None (not checked) on the stimset's last sweep, as MIES does. For Chirp this is a
        deliberate deviation (``functions`` DEVIATIONS D3): MIES's last-sweep test there reads the
        previous set's sweep count.
        """
        if self.isLastSweep():
            return None
        return self.dascaleOutOfRange(dascale, self.sweepIndex + 1)

    def plannedCommand(
        self, epochs: EpochTable, length: int, dt: float, zeroedAt=None
    ) -> np.ndarray:
        """Return the stimset part of the command (pA): wave x DAScale from ``E0``, 0 elsewhere.

        Values are rounded to the 16-bit DAC step (``commandLimit / DAC_STEPS``), as the DA output
        that MIES measures pulse edges on; with an infinite command limit they are not rounded.
        Samples from *zeroedAt* (ms) on are 0. The inserted test pulse is not included.
        """
        key = (self.sweepIndex, dt, self.dascale, length, zeroedAt)
        cached = self._plannedCache
        if cached is not None and cached[0] == key:
            return cached[1]
        wave = self.stimset.wave(self.sweepIndex, dt).astype(np.float64) * self.dascale
        out = np.zeros(length)
        start = truncPoints(qc.totalOnsetDelay(epochs), dt)
        stop = min(length, start + len(wave))
        lsb = self.context.commandLimit / DAC_STEPS
        planned = wave[: stop - start]
        out[start:stop] = np.round(planned / lsb) * lsb if math.isfinite(lsb) else planned
        if zeroedAt is not None:
            out[min(length, truncPoints(zeroedAt, dt)) :] = 0.0
        self._plannedCache = (key, out)
        return out

    def withPlannedCommand(self, data: SweepData) -> SweepData:
        """Return *data* with ``command`` set to ``plannedCommand``, zeroed from commandZeroedAt."""
        cmd = self.plannedCommand(
            data.epochs, len(data.data), data.sampleInterval, data.commandZeroedAt
        )
        return dataclasses.replace(data, command=cmd)

    def pulseDuration(self, data: SweepData, kind: Literal['square', 'ramp']) -> float:
        """Return the stimset pulse duration (ms) on the planned command (``qc.pulseDuration``).

        Cached per sweep and ``commandZeroedAt``: after a ZeroCommand a ramp ends where it was
        zeroed.
        """
        key = (data.sweep, self.sweepIndex, self.dascale, kind, data.commandZeroedAt)
        cached = self._pulseCache
        if cached is None or cached[0] != key:
            planned = self.withPlannedCommand(data)
            dur = qc.pulseDuration(
                planned.command, data.sampleInterval, qc.totalOnsetDelay(data.epochs), kind
            )
            self._pulseCache = cached = (key, dur)
        return cached[1]

    def lastPassingSet(self, analysisType: str, where=None) -> Optional[SetRecord]:
        """Return the newest set of *analysisType* with a true ``SET_QC`` that matches *where*."""
        return self.notebook.lastSet(
            analysisType,
            where=lambda s: bool(lastSetValue(s, self.notebook, Keys.SET_QC))
            and (where is None or where(s)),
        )
