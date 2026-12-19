"""Apply AmplifierSettings to a PatchClamp device and restore them afterwards."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

from .core import AmplifierSettings, ClampMode, TestPulseSettings, siPerMiesUnit

logger = logging.getLogger(__name__)

# AmplifierSettings field -> the MCC parameter it sets, in the current mode, with the same value
_SETTING_PARAMS = {
    'bridgeBalanceEnabled': 'BridgeBalEnable',
    'capNeutralizationEnabled': 'NeutralizationEnable',
    'besselFilter': 'PrimarySignalLPF',  # Hz
}
# Every MCC parameter (MultiClamp getParam/setParam name) that AmplifierControl reads or changes
MCC_PARAMS = ('HoldingEnable', 'PipetteOffset', *_SETTING_PARAMS.values())
# The MCC_PARAMS that exist only in IC (and I=0), not in VC
MCC_IC_ONLY_PARAMS = frozenset({'BridgeBalEnable', 'NeutralizationEnable'})


@dataclass
class _Entry:
    kind: str  # 'mcc' | 'holding' | 'autobiasEnabled' | 'autobiasTarget'
    name: str  # MCC parameter, or the kind
    mode: Optional[str]  # clamp mode the value belongs to; None if mode-independent
    value: Any  # original value, SI


class AmplifierScope:
    """Original values of the settings changed within one scope (a set or a run).

    The first change of a setting records its original; later changes of the same setting do not.
    """

    def __init__(self, label: str):
        self.label = label
        self.entries: list[_Entry] = []
        self.applied: list[dict] = []  # applied changes, for storage

    def remember(self, kind: str, name: str, mode: Optional[str], value: Any) -> None:
        if not any(e.kind == kind and e.name == name and e.mode == mode for e in self.entries):
            self.entries.append(_Entry(kind, name, mode, value))


class AmplifierControl:
    """Reads and changes the amplifier and clamp-device settings named in AmplifierSettings.

    MCC parameters go through ``clamp.getParam``/``setParam`` (MultiClamp); clamps without them raise
    NotImplementedError for those settings. Holding is ACQ4's holding command (``getHolding``/
    ``setHolding``), which ACQ4 autobias adjusts; changing autobias also records the IC holding for
    restore. Every method may block on MCC calls and device reservations; call from the runner thread.
    """

    def __init__(self, clamp, log: Optional[logging.Logger] = None):
        self.clamp = clamp
        self.log = log or logger

    def holding(self, mode: ClampMode) -> float:
        """Return the holding command of *mode* in MIES units (mV VC, pA IC)."""
        return self.clamp.getHolding(mode) / siPerMiesUnit(mode, 'command')

    def autobiasTarget(self) -> Optional[float]:
        """Return the autobias target in mV, also while autobias is off (MIES reads the panel value)."""
        target = self.clamp.autoBiasTarget()
        return None if target is None else target * 1e3

    def apply(self, settings: AmplifierSettings, mode: ClampMode, scope: AmplifierScope) -> None:
        """Apply *settings* with the clamp in *mode*, recording originals in *scope* before each change.

        The auto pipette offset calibration is not recorded: it is kept. Raises RuntimeError if the
        clamp is not in *mode*; ValueError for settings that do not exist in *mode*, that conflict,
        or for holdingEnabled=True (only False is supported).
        """
        changes = settings.changes()
        if not changes:
            return
        current = self.clamp.getMode()
        if current != mode:
            raise RuntimeError(
                f"amplifier settings for {mode} requested while the clamp is in {current}"
            )
        if mode != 'IC':
            for name in changes:
                if _SETTING_PARAMS.get(name) in MCC_IC_ONLY_PARAMS:
                    raise ValueError(f"{name} exists only in IC, not {mode}")
        if settings.holdingEnabled is True:
            # ACQ4 holding always applies; re-enabling MCC holding is not implemented
            raise ValueError("holdingEnabled=True is not supported; only False (or None)")
        if settings.holdingEnabled is False and settings.holding is not None:
            raise ValueError("holdingEnabled=False conflicts with a holding value")

        if settings.holdingEnabled is False:
            if self.clamp.getParam('HoldingEnable'):
                self._setMcc('HoldingEnable', False, mode, scope)
            self._setHolding(mode, 0.0, scope)
        if settings.holding is not None:
            self._setHolding(mode, settings.holding * siPerMiesUnit(mode, 'command'), scope)

        for name, param in _SETTING_PARAMS.items():
            value = changes.get(name)
            if value is not None:
                self._setMcc(param, value, mode, scope)

        if settings.pipetteOffset == 'auto':
            self._runAuto('PipetteOffset', self.clamp.autoPipetteOffset, mode, scope)

        if settings.autobiasTarget is not None or settings.autobiasEnabled is not None:
            # autobias moves the IC holding; restore it with the autobias settings
            scope.remember('holding', 'holding', 'IC', self.clamp.getHolding('IC'))
        if settings.autobiasTarget is not None:
            before = self.clamp.autoBiasTarget()
            scope.remember('autobiasTarget', 'autobiasTarget', None, before)
            self.clamp.setAutoBiasTarget(settings.autobiasTarget * 1e-3)
            self._logChange(scope, 'autobiasTarget', None, before, settings.autobiasTarget * 1e-3)
        if settings.autobiasEnabled is not None:
            before = self.clamp.autoBiasEnabled()
            scope.remember('autobiasEnabled', 'autobiasEnabled', None, before)
            self.clamp.enableAutoBias(settings.autobiasEnabled)
            self._logChange(scope, 'autobiasEnabled', None, before, settings.autobiasEnabled)

    def restore(self, scope: AmplifierScope) -> None:
        """Restore every setting in *scope* to its original, newest change first, then empty *scope*.

        MCC parameters of another mode are restored by switching to that mode and back. Each restore
        is logged; a failed restore is logged and the rest still run, then the first error is raised.
        """
        errors = []
        for entry in reversed(scope.entries):
            try:
                self._restoreEntry(entry, scope.label)
            except Exception as exc:
                self.log.exception(
                    f"{scope.label}: failed to restore {entry.name} ({entry.mode}) to {entry.value!r}"
                )
                errors.append(exc)
        scope.entries.clear()
        if errors:
            raise errors[0]

    def _restoreEntry(self, entry: _Entry, label: str) -> None:
        if entry.kind == 'holding':
            before = self.clamp.getHolding(entry.mode)
            self.clamp.setHolding(entry.mode, entry.value)
        elif entry.kind == 'autobiasTarget':
            before = self.clamp.autoBiasTarget()
            self.clamp.setAutoBiasTarget(entry.value)
        elif entry.kind == 'autobiasEnabled':
            before = self.clamp.autoBiasEnabled()
            self.clamp.enableAutoBias(entry.value)
        else:
            current = self.clamp.getMode()
            if current != entry.mode:
                self.clamp.setMode(entry.mode)
            try:
                before = self.clamp.getParam(entry.name)
                self.clamp.setParam(entry.name, entry.value)
            finally:
                if current != entry.mode:
                    self.clamp.setMode(current)
        self.log.info(
            f"{label}: restored {entry.name} ({entry.mode}): {before!r} -> {entry.value!r}"
        )

    def _setMcc(self, param: str, value, mode: str, scope: AmplifierScope) -> None:
        before = self.clamp.getParam(param)
        scope.remember('mcc', param, mode, before)
        self.clamp.setParam(param, value)
        self._logChange(scope, param, mode, before, value)

    def _setHolding(self, mode: str, value: float, scope: AmplifierScope) -> None:
        before = self.clamp.getHolding(mode)
        scope.remember('holding', 'holding', mode, before)
        self.clamp.setHolding(mode, value)
        self._logChange(scope, 'holding', mode, before, value)

    def _runAuto(self, param: str, fn, mode: str, scope: AmplifierScope) -> None:
        before = self.clamp.getParam(param)
        fn()
        self._logChange(scope, param, mode, before, self.clamp.getParam(param), auto=True)

    def _logChange(self, scope: AmplifierScope, name, mode, before, after, auto=False) -> None:
        scope.applied.append(
            {'name': name, 'mode': mode, 'before': before, 'after': after, 'auto': auto}
        )
        how = 'auto-set' if auto else 'set'
        self.log.info(f"{scope.label}: {how} {name} ({mode}): {before!r} -> {after!r}")


def commandLimit(clamp, mode: ClampMode, manager) -> float:
    """Return the largest |command| the clamp's DA channel can output in *mode*, MIES units.

    From ``clamp.commandRange(mode)`` (PatchClamp.commandRange). inf (e.g. MockClamp) disables the
    DAScale limit checks and DAC-step rounding; a clamp that does not implement it raises
    NotImplementedError. *manager* is unused; it goes once the runner stops passing it.
    """
    return clamp.commandRange(mode) / siPerMiesUnit(mode, 'command')


# MIES DAEphys defaults: 10 ms pulse, 35 % baseline, 10 mV VC, -50 pA IC.
DEFAULT_TEST_PULSE = TestPulseSettings(
    pulseDuration=10.0, baselineFraction=0.35, amplitudeVC=10.0, amplitudeIC=-50.0
)


def testPulseFromClamp(clamp) -> tuple[TestPulseSettings, dict[str, str]]:
    """Return the inserted-TP settings taken from *clamp*'s test pulse, and each field's source.

    Durations come from the VC test pulse. The baseline fraction comes from its pre/post durations
    when they are equal; otherwise (MIES has a single baseline fraction) DEFAULT_TEST_PULSE's is used.
    Sources are 'clamp:<parameter>' or 'default'.
    """
    p = clamp.getTestPulseParameter
    pulse, pre, post = (p(f'vc{k}Duration') for k in ('Pulse', 'Pre', 'Post'))
    sources = {
        'pulseDuration': 'clamp:vcPulseDuration',
        'amplitudeVC': 'clamp:vcAmplitude',
        'amplitudeIC': 'clamp:icAmplitude',
    }
    if abs(pre - post) < 1e-9:
        baselineFraction = pre / (pre + pulse + post)
        sources['baselineFraction'] = 'clamp:vcPreDuration/vcPostDuration'
    else:
        baselineFraction = DEFAULT_TEST_PULSE.baselineFraction
        sources['baselineFraction'] = 'default'
    tp = TestPulseSettings(
        pulseDuration=pulse * 1e3,
        baselineFraction=baselineFraction,
        amplitudeVC=p('vcAmplitude') * 1e3,
        amplitudeIC=p('icAmplitude') * 1e12,
    )
    return tp, sources
