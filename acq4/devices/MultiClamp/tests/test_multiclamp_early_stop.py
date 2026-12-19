"""Manager.Task.stopEarly() with a MultiClampTask on the mock NI-DAQ driver."""

import numpy as np
import pytest

from acq4.devices.DAQGeneric.tests.daq_task_fakes import (
    PartialRecorder,
    WaveDAQ,
    checkTruncatedPartials,
    downsampled,
    runTaskStoppedEarly,
)
from acq4.devices.MultiClamp.tests.test_multiclamp_result import (
    AI0,
    AI1,
    STATES,
    FakeMultiClamp,
    wave,
)
from acq4.tests.task_fakes import FakeManager, emitterThreads, waitUntil

RATE = 50_000.0
NPTS = 50_000  # 1 s; the tests stop it early
INTERVAL = 0.02


class _HoldingRecorderClamp(FakeMultiClamp):
    def __init__(self, dm):
        FakeMultiClamp.__init__(self, dm)
        self.holdingResets = 0

    def setHolding(self, mode=None, value=None):
        if mode is None and value is None:
            self.holdingResets += 1
        FakeMultiClamp.setHolding(self, mode, value)


@pytest.fixture
def rig():
    dm = FakeManager()
    WaveDAQ(dm, waves={AI0: wave(0.0), AI1: wave(2.0)})
    clamp = _HoldingRecorderClamp(dm)
    yield dm, clamp
    waitUntil(lambda: emitterThreads() == [])


def command(mode, daqCmd=None, **clampCmd):
    return {
        'protocol': {'duration': NPTS / RATE, 'updateInterval': INTERVAL},
        'DAQ': {'rate': RATE, 'numPts': NPTS, **(daqCmd or {})},
        'Clamp1': {'mode': mode, **clampCmd},
    }


CASES = {
    'VC': dict(mode='VC', command=-0.065 + 0.01 * ((np.arange(NPTS) // 3000) % 2), holding=-0.065),
    'IC_downsample4': dict(
        mode='IC', daqCmd={'downsample': 4}, command=100e-12 * ((np.arange(NPTS) // 3000) % 2)
    ),
    'I0_noCommand': dict(mode='I=0', recordSecondary=False),
}


@pytest.mark.parametrize('name', list(CASES))
def test_stop_early_truncates_clamp_result(rig, name):
    dm, clamp = rig
    case = dict(CASES[name])
    mode = case['mode']
    ds = case.get('daqCmd', {}).get('downsample', 1)
    rec = PartialRecorder('Clamp1')
    task, truncated, result = runTaskStoppedEarly(dm, command(**case), rec)
    assert truncated is True
    mcTask = task.tasks['Clamp1']
    final = result['Clamp1']
    cols = [c['name'] for c in final._info[0]['cols']]
    assert ('command' in cols) == ('command' in case)

    n = result['protocol']['numPtsAcquired']['DAQ']
    assert n % ds == 0 and 0 < n < NPTS
    m = n // ds
    assert final.shape == (len(cols), m) and len(final.xvals('Time')) == m
    state = STATES[mode]
    expected = {
        'primary': downsampled('ai', wave(0.0)(NPTS, RATE), ds) * state['primaryScaleFactor'],
        'secondary': downsampled('ai', wave(2.0)(NPTS, RATE), ds) * state['secondaryScaleFactor'],
    }
    if 'command' in case:
        expected['command'] = (
            downsampled('ao', case['command'] / state['extCmdScale'], ds) * state['extCmdScale']
        )
    for i, ch in enumerate(cols):
        np.testing.assert_allclose(final.asarray()[i], expected[ch][:m], rtol=1e-12)
        daq = final._info[-1]['DAQ'][ch]
        assert daq['numPts'] == daq['validSamples'] == m
        assert daq['stoppedEarly'] is True
        assert (daq['numPtsRequested'], daq['numPtsAcquired']) == (NPTS, n)
    assert final._info[-1]['ClampState'] is mcTask.state
    assert clamp.holdingResets >= 1

    checkTruncatedPartials(rec, final, NPTS // ds, outputs=('command',))
