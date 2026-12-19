"""Rig smoke test for StimsetRunner: one VC and one IC production stimset with a pass-through function.

Run inside ACQ4, off the GUI thread::

    from acq4.util.allen_stimsets.tools import runner_smoke
    report = runner_smoke.run(man)

Stimulates whatever is on the headstage (VC smoke test pulses; IC steps of *icDascale* pA), changes
and restores amplifier settings, switches to I=0 mid-sweep and stops one sweep early. Does not move
anything or change pressure.
"""

from __future__ import annotations

import time

import numpy as np

from ..core import (
    AmplifierSettings,
    EarlyStop,
    SetConfig,
    SetResult,
    SweepConfig,
    SweepDecision,
    ZeroCommand,
)
from ..functions.base import AnalysisFunction
from ..notebook import Notebook
from ..runner import StimsetRunner
from .. import stimset as stimsetModule

VC_STIMSET = 'EXTPSMOKET180424_DA_0'
IC_STIMSET = 'X1PS_SubThresh_DA_0'


def passThrough(
    clamp,
    mode,
    sampleInterval,
    numSweeps,
    dascale=1.0,
    amplifier=None,
    runAmplifier=None,
    mid=None,
    iti=None,
):
    """Return an AnalysisFunction class that plays *numSweeps* sweeps and records what it saw.

    *mid* is {set sweep index: (time ms, action)}: midSweep returns action once data reaches time.
    It also records *clamp*'s test pulse count before each sweep's ITI and after the sweep.
    """
    mid = mid or {}

    class PassThrough(AnalysisFunction):
        miesName = 'PassThrough'
        analysisType = 'PT'
        clampMode = mode
        seen = []

        def preSet(self):
            return SetConfig(
                sampleInterval=sampleInterval,
                amplifier=amplifier or AmplifierSettings(),
                runAmplifier=runAmplifier or AmplifierSettings(),
            )

        def preSweep(self, i, layout):
            self.i = i
            self.acted = False
            self.calls = []
            self.tpBefore = clamp._testPulseHistorySize
            return SweepConfig(dascale=dascale)

        def midSweep(self, data):
            self.calls.append((time.perf_counter(), data.numValid))
            when, action = mid.get(self.i, (None, None))
            if action is not None and not self.acted and data.acquiredDuration >= when:
                self.acted = True
                return action
            return None

        def postSweep(self, data):
            valid = data.data[: data.numValid]
            self.seen.append(
                {
                    'sweep': data.sweep,
                    'numValid': data.numValid,
                    'planned': len(data.data),
                    'finite': bool(np.all(np.isfinite(valid))),
                    'nanTail': bool(np.all(np.isnan(data.data[data.numValid :]))),
                    'stoppedEarly': data.stoppedEarly,
                    'commandZeroedAt': data.commandZeroedAt,
                    'midSweepCalls': len(self.calls),
                    'partialCounts': [n for _, n in self.calls],
                    'mean': float(np.mean(valid)) if len(valid) else None,
                    'testPulsesBefore': self.tpBefore,  # test pulses run so far, before the ITI
                    'testPulsesAfter': clamp._testPulseHistorySize,
                }
            )
            last = self.i + 1 >= numSweeps
            return SweepDecision(True, 'endSetPassed' if last else 'continue', iti=iti)

        def postSet(self):
            return SetResult(passed=True)

    return PassThrough


def storedRun(runDir) -> list[dict]:
    """Return, per sweep of the stored run *runDir*, what the runner recorded in its ``.index``."""
    keys = (
        'stimset',
        'sweep',
        'iti',
        'holding',
        'earlyStop',
        'commandZero',
        'midSweep',
        'numValid',
    )
    out = []
    for setName in runDir.ls():
        setDir = runDir[setName]
        if not setDir.isDir():
            continue
        for sweepName in setDir.ls():
            if setDir[sweepName].isDir():
                info = setDir[sweepName].info()
                out.append({k: info.get(k) for k in keys})
    return out


def ampState(clamp):
    """Return the amplifier settings the runner may touch, per mode, plus holding and autobias."""
    state = {'mode': clamp.getMode(), 'holding': dict(clamp.holding)}
    params = ['HoldingEnable', 'PrimarySignalLPF', 'PipetteOffset']
    icParams = ['BridgeBalEnable', 'BridgeBalResist', 'NeutralizationEnable', 'NeutralizationCap']
    original = clamp.getMode()
    for mode in ('VC', 'IC'):
        clamp.setMode(mode)
        state[mode] = clamp.mc.getParams(params + (icParams if mode == 'IC' else []))
    clamp.setMode(original)
    state['autobias'] = (clamp.autoBiasEnabled(), clamp.autoBiasTarget())
    state['testPulse'] = clamp.testPulseEnabled()
    return state


def run(man, clampName='Clamp1', storageDir=None, icDascale=20.0, vcIti=2.0, icIti=6.0):
    """Run the VC and IC smoke sets; return a report dict. Blocks for about half a minute.

    *vcIti*/*icIti* are the ITIs after each sweep, s; the test pulse and autobias run during them.
    """
    clamp = man.getDevice(clampName)
    stimsets = stimsetModule.loadProductionStimsets()
    if storageDir is None:
        storageDir = man.getCurrentDir()
    notebook = Notebook()
    report = {'before': ampState(clamp)}

    vc = passThrough(
        clamp,
        'VC',
        0.005,
        numSweeps=2,
        amplifier=AmplifierSettings(besselFilter=5000.0, holding=-20.0),
        iti=vcIti,
    )
    ic = passThrough(
        clamp,
        'IC',
        0.02,
        numSweeps=3,
        dascale=icDascale,
        amplifier=AmplifierSettings(
            bridgeBalanceEnabled=False,
            bridgeBalance=10.0,
            capNeutralizationEnabled=False,
            capNeutralization=1.0,
            besselFilter=6000.0,
        ),
        runAmplifier=AmplifierSettings(autobiasEnabled=True, autobiasTarget=-65.0),
        mid={1: (1000.0, ZeroCommand('smoke')), 2: (1000.0, EarlyStop('smoke', extraIti=0.5))},
        iti=icIti,
    )
    runner = StimsetRunner(
        clamp,
        stimsets,
        notebook,
        storageDir,
        manager=man,
        functions={VC_STIMSET: vc, IC_STIMSET: ic},
    )
    runDirs = []
    for name, fn in [(VC_STIMSET, vc), (IC_STIMSET, ic)]:
        t0 = time.time()
        before = set(storageDir.ls())
        result = runner.runSet(name)
        (runName,) = set(storageDir.ls()) - before
        report[name] = {
            'passed': result.passed,
            'duration': time.time() - t0,
            'sweeps': list(fn.seen),
            'during': ampStateAfterSet(clamp),
        }
        runDirs.append(storageDir[runName])
    report['after'] = ampState(clamp)
    report['stored'] = [storedRun(d) for d in runDirs]
    report['notebook'] = [(r.sweep, r.stimset) for r in notebook.sweeps()]
    report['storage'] = storageDir.name()
    return report


def ampStateAfterSet(clamp):
    return {
        'mode': clamp.getMode(),
        'holding': dict(clamp.holding),
        'autobias': (clamp.autoBiasEnabled(), clamp.autoBiasTarget()),
    }
