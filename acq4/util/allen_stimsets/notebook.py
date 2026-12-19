"""Per-cell record of sweeps and sets, standing in for the MIES labnotebook."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Optional

import numpy as np


class Keys:
    """Notebook value names that other analysis functions read. Values are in MIES units."""

    SWEEP_QC = 'SweepQC'  # bool, every type
    SET_QC = 'SetQC'  # bool, every type
    BASELINE_QC = 'BaselineQC'  # bool
    SPIKE_DETECT = 'SpikeDetect'  # bool, SP/RB per sweep
    FINAL_SCALE = 'FinalScale'  # pA, SP set result read by RB
    PULSE_DURATION = 'PulseDuration'  # ms, RB set
    OPERATION_MODE = 'OperationMode'  # str, DA set: 'Sub' | 'Supra' | 'AdaptiveSupra'
    RESISTANCE_FROM_FIT = 'ResistanceFromFit'  # MOhm, DA Sub set, read by CR
    FULL_AVERAGE = 'FullAverage'  # mV, VM set, read by CR and autobias
    SPIKE_COUNT = 'SpikeCount'  # int, per sweep
    AP_FREQUENCY = 'APFrequency'  # Hz, DA per sweep
    AP_CROSSINGS = 'APCrossings'  # qc.apCrossings() dict, RB/DA per sweep, read by AdaptiveSupra
    SPIKE_POSITIONS = 'SpikePositions'  # list of ms on the sweep axis
    SAMPLING_QC = 'SamplingQC'  # bool, every type
    ASYNC_QC = 'AsyncQC'  # ASYNC_QC_SKIPPED: async alarm QC is not ported and counts as passed
    DASCALE_OUT_OF_RANGE = 'DAScaleOutOfRange'  # bool, the next DAScale failed the limit check


ASYNC_QC_SKIPPED = 'skipped'

FILE_NAME = 'notebook.yaml'  # in the notebook's DataManager directory, file type YamlFile


@dataclass
class SweepRecord:
    sweep: int
    sci: int
    stimset: str
    analysisType: str  # MIES prefix: PB, SE, AR, VM, DA, SP, RB, RA, CR
    dascale: float
    values: dict[str, Any] = field(default_factory=dict)


@dataclass
class SetRecord:
    sci: int
    stimset: str
    analysisType: str
    sweeps: list[int] = field(default_factory=list)
    values: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        """The set QC (``Keys.SET_QC``), written by the set driver at the set's end; False while
        the set runs."""
        return bool(self.values.get(Keys.SET_QC))


class Notebook:
    """Append-only sweep and set records for one cell, optionally saved in a DataManager directory.

    Sweep numbers are experiment-wide and increase monotonically; ``sci`` (MIES stimset cycle id)
    numbers each pass through a stimset. Queries return records oldest first.

    Parameters
    ----------
    dirHandle : DirHandle, optional
        Directory (the cell's) to load ``notebook.yaml`` from, if it exists, and to save it to. None
        keeps the notebook in memory only.
    """

    def __init__(self, dirHandle=None):
        self.dirHandle = dirHandle
        self._sweeps: dict[int, SweepRecord] = {}
        self._sets: dict[int, SetRecord] = {}
        if dirHandle is not None and dirHandle.exists(FILE_NAME):
            self._load(dirHandle[FILE_NAME].read())

    def nextSweepNumber(self) -> int:
        return max(self._sweeps, default=-1) + 1

    def newSet(self, stimset: str, analysisType: str) -> SetRecord:
        sci = max(self._sets, default=-1) + 1
        rec = SetRecord(sci=sci, stimset=stimset, analysisType=analysisType)
        self._sets[sci] = rec
        return rec

    def addSweep(
        self, sweep: int, sci: int, dascale: float, values: Optional[dict] = None
    ) -> SweepRecord:
        """Record a sweep of set *sci*; raises ValueError if *sweep* already exists."""
        if sweep in self._sweeps:
            raise ValueError(f"sweep {sweep} already recorded")
        s = self._sets[sci]
        rec = SweepRecord(sweep, sci, s.stimset, s.analysisType, dascale, dict(values or {}))
        self._sweeps[sweep] = rec
        s.sweeps.append(sweep)
        return rec

    def sweep(self, sweep: int) -> SweepRecord:
        return self._sweeps[sweep]

    def set(self, sci: int) -> SetRecord:
        return self._sets[sci]

    def setOf(self, sweep: int) -> SetRecord:
        return self._sets[self._sweeps[sweep].sci]

    def sweeps(
        self,
        analysisType: Optional[str] = None,
        sci: Optional[int] = None,
        where: Optional[Callable[[SweepRecord], bool]] = None,
    ) -> list[SweepRecord]:
        out = [
            r
            for r in self._sweeps.values()
            if (analysisType is None or r.analysisType == analysisType)
            and (sci is None or r.sci == sci)
        ]
        out.sort(key=lambda r: r.sweep)
        return [r for r in out if where is None or where(r)]

    def sets(
        self,
        analysisType: Optional[str] = None,
        stimset: Optional[str] = None,
        where: Optional[Callable[[SetRecord], bool]] = None,
    ) -> list[SetRecord]:
        out = [
            r
            for r in self._sets.values()
            if (analysisType is None or r.analysisType == analysisType)
            and (stimset is None or r.stimset == stimset)
        ]
        out.sort(key=lambda r: r.sci)
        return [r for r in out if where is None or where(r)]

    def lastSet(
        self, analysisType: str, where: Optional[Callable[[SetRecord], bool]] = None
    ) -> Optional[SetRecord]:
        """Return the newest set of *analysisType* matching *where*, or None."""
        found = self.sets(analysisType, where=where)
        return found[-1] if found else None

    def lastPassingSet(
        self, analysisType: str, where: Optional[Callable[[SetRecord], bool]] = None
    ) -> Optional[SetRecord]:
        """Return the newest passed set of *analysisType* matching *where*, or None."""
        return self.lastSet(analysisType, lambda s: s.passed and (where is None or where(s)))

    def lastSweepWith(self, key: str, analysisType: Optional[str] = None) -> Optional[SweepRecord]:
        """Return the newest sweep that has a value for *key*, or None (MIES GetLastSweepWithSetting)."""
        found = self.sweeps(analysisType, where=lambda r: key in r.values)
        return found[-1] if found else None

    def save(self) -> None:
        """Write ``notebook.yaml`` through the directory handle; no-op without one.

        numpy values are stored as Python numbers and lists; tuples, non-string dict keys, NaN and
        inf survive the round trip.
        """
        if self.dirHandle is None:
            return
        doc = {
            'sets': [_plainValue(asdict(s)) for s in self.sets()],
            'sweeps': [_plainValue(asdict(s)) for s in self.sweeps()],
        }
        self.dirHandle.writeFile(doc, FILE_NAME, fileType='YamlFile')

    def _load(self, doc: dict) -> None:
        for s in doc['sets']:
            self._sets[s['sci']] = SetRecord(**s)
        for s in doc['sweeps']:
            self._sweeps[s['sweep']] = SweepRecord(**s)


def _plainValue(v):
    """Return *v* with numpy scalars and arrays replaced by Python numbers and lists."""
    if isinstance(v, dict):
        return {_plainValue(k): _plainValue(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_plainValue(x) for x in v]
    if isinstance(v, tuple):
        return tuple(_plainValue(x) for x in v)
    if isinstance(v, np.ndarray):
        return v.tolist()
    if isinstance(v, np.generic):
        return v.item()
    return v
