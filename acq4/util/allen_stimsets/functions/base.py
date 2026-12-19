"""Base class and registry for ported MIES patch-seq analysis functions."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Optional

from .. import qc
from ..core import (
    MIN_SAMPLE_INTERVAL,
    AbortSet,
    EpochTable,
    MidSweepAction,
    SetConfig,
    SetResult,
    SweepConfig,
    SweepData,
    SweepDecision,
)
from ..notebook import ASYNC_QC_SKIPPED, Keys, Notebook, SetRecord, SweepRecord

if TYPE_CHECKING:
    from ..stimset import StimsetDef


_REQUIRED = object()

NO_STIMSET = '- none -'  # MIES NONE: a stimset-name parameter naming no stimset
SAMPLING_MULTIPLIERS = (1, 2, 4, 8, 16, 32, 64)


@dataclass
class RunContext:
    """Read-only rig state an analysis function may consult.

    Callables are evaluated when called, so they reflect settings applied earlier in the run.
    ``commandLimit`` is fixed for the set: it depends only on the function's clamp mode.
    """

    autobiasTarget: Callable[[], Optional[float]]  # mV, also while autobias is off; None if unknown
    holding: Callable[[], float]  # pA (IC) or mV (VC), holding command in the function's mode
    commandLimit: float  # largest |command| the DA channel can output, pA (IC) / mV (VC)


class AnalysisFunction:
    """One MIES patch-seq analysis function bound to one set (one pass through one stimset).

    `setdriver.SetDriver` calls, in order: ``preSet`` once; for each sweep ``preSweep``, ``midSweep``
    zero or more times on growing partial data, ``postSweep`` once; then ``postSet`` once, also after
    a sweep decision of 'abort'. An AbortSet from ``preSet`` or ``preSweep`` ends the set without
    ``postSet`` (see `setdriver`). A function never touches hardware or the notebook's other sets
    except through return values and reads.

    The set record: ``preSet`` and ``postSweep`` may write it directly; ``postSet`` returns its set
    values in ``SetResult.values``, which the driver merges into the record, and the driver writes
    ``SET_QC`` from ``SetResult.passed`` (False after a stop or AbortSet).

    Subclasses set ``miesName`` (e.g. 'PSQ_DAScale'), ``analysisType`` (MIES prefix, e.g. 'DA') and
    ``clampMode`` ('VC' or 'IC': every sweep of the set is played in it), and register with
    ``@register``.
    """

    miesName: str = ''
    analysisType: str = ''
    clampMode: str = ''

    def __init__(
        self, stimset: 'StimsetDef', params: dict[str, Any], notebook: Notebook, context: RunContext
    ):
        self.stimset = stimset
        self.params = params
        self.notebook = notebook
        self.context = context
        self.setRecord: Optional[SetRecord] = None  # assigned by setdriver.bindFunction

    def param(self, name: str, default: Any = _REQUIRED) -> Any:
        """Return analysis parameter *name*; AbortSet when absent and no *default* is given."""
        if name in self.params:
            return self.params[name]
        if default is _REQUIRED:
            raise AbortSet(f"{self.miesName}: required parameter {name!r} missing")
        return default

    def stimsetParam(self, name: str) -> Optional[str]:
        """Return stimset-name parameter *name* (e.g. NextStimSetName); None when unset or NONE."""
        v = self.param(name, NO_STIMSET)
        return None if v in ('', NO_STIMSET) else v

    def sampleInterval(self) -> float:
        """Return ms per sample: MIN_SAMPLE_INTERVAL x ``SamplingMultiplier``; AbortSet if invalid."""
        mult = self.param('SamplingMultiplier')
        if mult not in SAMPLING_MULTIPLIERS:
            raise AbortSet(
                f"{self.miesName}: SamplingMultiplier {mult} not in {SAMPLING_MULTIPLIERS}"
            )
        return MIN_SAMPLE_INTERVAL * mult

    def samplingPassed(self, data: SweepData) -> bool:
        """Return sampling QC of *data* against ``SamplingFrequency`` (MIES default per type)."""
        expected = self.param('SamplingFrequency', qc.defaultSamplingFrequency(self.analysisType))
        return qc.samplingQC(data.sampleInterval, expected)

    def recordSamplingQC(self, values: dict[str, Any], data: SweepData) -> bool:
        """Write ``SAMPLING_QC`` and ``ASYNC_QC`` (skipped, counts as passed) into the sweep
        *values*; return the sampling QC."""
        sampling = self.samplingPassed(data)
        values[Keys.SAMPLING_QC] = sampling
        values[Keys.ASYNC_QC] = ASYNC_QC_SKIPPED
        return sampling

    def sweepValues(self, data: SweepData) -> dict[str, Any]:
        """Return the notebook values of the sweep being post-processed (added by the set driver)."""
        return self.notebook.sweep(data.sweep).values

    def setSweeps(self) -> list[SweepRecord]:
        """Return the notebook records of this set's sweeps, oldest first.

        In ``postSweep`` this includes the sweep being post-processed.
        """
        return [self.notebook.sweep(sw) for sw in self.setRecord.sweeps]

    def passingSweepCount(self) -> int:
        """Return how many of this set's sweeps have a true ``SWEEP_QC`` in the notebook.

        Every sweep must have ``SWEEP_QC`` written (KeyError otherwise). In ``postSweep``, write the
        current sweep's ``SWEEP_QC`` before calling this: the driver fills it in only after
        ``postSweep`` returns.
        """
        return sum(bool(r.values[Keys.SWEEP_QC]) for r in self.setSweeps())

    def nextStimsetResult(self, passed: bool, **kwargs) -> SetResult:
        """Return a SetResult with ``NextStimSetName``/``NextIndexingEndStimSetName`` on pass.

        *kwargs* are the other SetResult fields.
        """
        return SetResult(
            passed=passed,
            nextStimset=self.stimsetParam('NextStimSetName') if passed else None,
            nextIndexingEnd=self.stimsetParam('NextIndexingEndStimSetName') if passed else None,
            **kwargs,
        )

    def checkStimsetLength(self, minLength: float) -> None:
        """Raise AbortSet when the stimset is shorter than *minLength* ms."""
        length = len(self.stimset.gridWave(0)) * MIN_SAMPLE_INTERVAL
        if length < minLength:
            raise AbortSet(f"{self.stimset.name} is {length:g} ms, needs at least {minLength:g} ms")

    def requireAutobiasTarget(self) -> float:
        """Return the autobias target (mV); raises AbortSet when it is unknown, non-finite or 0."""
        target = self.context.autobiasTarget()
        if target is None or not math.isfinite(target) or abs(target) < 1e-8:
            raise AbortSet(f"{self.miesName}: autobias target is {target}")
        return target

    def dascaleOutOfRange(self, dascale: float, setSweepIndex: int) -> bool:
        """Return whether *dascale* fails the DAC limit check for stimset sweep *setSweepIndex*."""
        lo, hi = self.stimset.extremes(setSweepIndex)
        return qc.dascaleOutOfRange(
            dascale, lo, hi, self.context.commandLimit, self.context.holding()
        )

    def isLastSweep(self, setSweepIndex: int) -> bool:
        """Return whether *setSweepIndex* is the stimset's last sweep."""
        return setSweepIndex >= self.stimset.numSweeps - 1

    def outOfRange(self, dascale: float, setSweepIndex: int) -> Optional[bool]:
        """Return whether *dascale* fails the limit check for the sweep after *setSweepIndex*.

        Returns None (not checked) when *setSweepIndex* is the stimset's last sweep, as MIES does.
        For Chirp this is a deliberate deviation (``functions`` DEVIATIONS D3): MIES's last-sweep
        test there reads the previous set's sweep count.
        """
        if self.isLastSweep(setSweepIndex):
            return None
        return self.dascaleOutOfRange(dascale, setSweepIndex + 1)

    def baselineQC(self, **thresholds) -> qc.BaselineQC:
        """Return a BaselineQC with the ``BaselineRMS*Threshold`` and ``BaselineTargetVThreshold``
        parameters (defaults from qc), overridden by *thresholds*."""
        args = dict(
            rmsShortThreshold=self.param('BaselineRMSShortThreshold', qc.RMS_SHORT_THRESHOLD),
            rmsLongThreshold=self.param('BaselineRMSLongThreshold', qc.RMS_LONG_THRESHOLD),
            targetVThreshold=self.param('BaselineTargetVThreshold', qc.TARGETV_THRESHOLD),
        )
        args.update(thresholds)
        return qc.BaselineQC(self.analysisType, **args)

    def preSet(self) -> SetConfig:
        raise NotImplementedError

    def preSweep(self, setSweepIndex: int, layout: EpochTable) -> SweepConfig:
        """Return the next sweep's settings; *layout* holds its stimset and TP epochs (DAScale 1)."""
        raise NotImplementedError

    def midSweep(self, data: SweepData) -> MidSweepAction:
        return None

    def postSweep(self, data: SweepData) -> SweepDecision:
        raise NotImplementedError

    def postSet(self) -> SetResult:
        raise NotImplementedError


def requireClampMode(cls: type[AnalysisFunction]) -> str:
    """Return ``cls.clampMode``; ValueError unless it is 'VC' or 'IC'."""
    if cls.clampMode not in ('VC', 'IC'):
        raise ValueError(f"{cls.__name__}.clampMode is {cls.clampMode!r}; must be 'VC' or 'IC'")
    return cls.clampMode


_registry: dict[str, type[AnalysisFunction]] = {}


def register(cls: type[AnalysisFunction]) -> type[AnalysisFunction]:
    _registry[cls.miesName] = cls
    return cls


def functionFor(miesName: str) -> type[AnalysisFunction]:
    """Return the class for MIES analysis function *miesName*; KeyError if not ported."""
    return _registry[miesName]
