"""MultiClampTask results through a real Manager.Task and NiDAQ on the mock driver."""

import logging

import numpy as np
import pytest

from acq4.devices.DAQGeneric.tests.daq_task_fakes import (
    WaveDAQ,
    PartialRecorder,
    assertResult,
    channelInfo,
    checkPartials,
    downsampled,
    runTask,
)
from acq4.tests.task_fakes import FakeManager
from acq4.devices.MultiClamp.multiclamp import MultiClampTask
from MetaArray import MetaArray

RATE = 50_000.0
NPTS = 12_000  # 0.24 s
INTERVAL = 0.02
AI0, AI1, AO = '/Dev1/ai0', '/Dev1/ai1', '/Dev1/ao0'

STATES = {
    'VC': {
        'primaryScaleFactor': 2e-9,
        'primaryUnits': 'A',
        'secondaryScaleFactor': 0.1,
        'secondaryUnits': 'V',
        'extCmdScale': 0.02,
    },
    'IC': {
        'primaryScaleFactor': 0.1,
        'primaryUnits': 'V',
        'secondaryScaleFactor': 2.5e-9,
        'secondaryUnits': 'A',
        'extCmdScale': 4e-10,
    },
}
STATES['I=0'] = dict(STATES['IC'])
HOLDING = {'VC': -0.065, 'IC': 0.0, 'I=0': 0.0}  # FakeMultiClamp's holding levels


def wave(phase):
    """Return fn(n, rate): a 25 Hz sine at *phase* plus fixed pseudo-random noise, a mock input's
    data.
    """

    def fn(n, rate):
        t = np.arange(n) / rate
        return (
            0.3
            + 0.4 * np.sin(2 * np.pi * 25 * t + phase)
            + 0.01 * np.random.default_rng(n).standard_normal(n)
        )

    return fn


class _FakeMC:
    """The MultiClamp commander connection: keeps set parameters; getParams() returns 0, 1, 2, ...
    in order.

    Its methods stand in for the same-named methods of the real connection.
    """

    def __init__(self):
        self.params = {}

    def setParam(self, name, value):
        self.params[name] = value

    def setParams(self, params):
        self.params.update(params)

    def getParams(self, names):
        return {name: float(i) for i, name in enumerate(names)}


class FakeMultiClamp:
    """The parts of MultiClamp that MultiClampTask uses.

    Its methods stand in for MultiClamp's: setters keep the value, getters return what was set or
    the canned STATES and HOLDING, and the signal setters do nothing.
    """

    def __init__(self, dm, name='Clamp1'):
        self._name = name
        self.logger = logging.getLogger(f'acq4.device.test.{name}')
        self.config = {
            'primaryChannel': {'device': 'DAQ', 'channel': AI0, 'type': 'ai'},
            'secondaryChannel': {'device': 'DAQ', 'channel': AI1, 'type': 'ai', 'mode': 'nrse'},
            'commandChannel': {'device': 'DAQ', 'channel': AO, 'type': 'ao'},
        }
        self.mc = _FakeMC()
        self.mode = 'VC'
        self.holding = dict(HOLDING)
        dm.devices[name] = self

    def name(self):
        return self._name

    def createTask(self, cmd, parentTask):
        return MultiClampTask(self, cmd, parentTask)

    def getDAQName(self, channel):
        return self.config[f'{channel}Channel']['device']

    def setMode(self, mode):
        self.mode = mode

    def setHolding(self, mode=None, value=None):
        if mode is not None and value is not None:
            self.holding[mode] = value

    def getHolding(self, mode):
        return self.holding[mode]

    def setPrimarySignal(self, sig):
        pass

    def setSecondarySignal(self, sig):
        pass

    def getLastState(self):
        return {'mode': self.mode, **STATES[self.mode]}


@pytest.fixture
def rig():
    """Return (FakeManager, FakeMultiClamp 'Clamp1') over a mock-driver DAQ with waves on AI0 and
    AI1.
    """
    dm = FakeManager()
    WaveDAQ(dm, waves={AI0: wave(0.0), AI1: wave(2.0)})
    clamp = FakeMultiClamp(dm)
    return dm, clamp


def command(mode='VC', daqCmd=None, interval=INTERVAL, **clampCmd):
    """Return a Manager.Task command running Clamp1 in *mode* with *clampCmd*, with partial results
    every *interval* s if it is not None; *daqCmd* adds to the DAQ's command."""
    protocol = {'duration': NPTS / RATE}
    if interval is not None:
        protocol['updateInterval'] = interval
    clamp = {'mode': mode, **clampCmd}
    return {
        'protocol': protocol,
        'DAQ': {'rate': RATE, 'numPts': NPTS, **(daqCmd or {})},
        'Clamp1': clamp,
    }


def vcCommand():
    """Return a VC command: -65 mV with 10 mV steps every 3000 samples."""
    return -0.065 + 0.01 * ((np.arange(NPTS) // 3000) % 2)


def icCommand():
    """Return an IC command: 0 with 100 pA steps every 3000 samples."""
    return 100e-12 * ((np.arange(NPTS) // 3000) % 2)


CASES = {
    'VC': dict(mode='VC', command=vcCommand(), holding=-0.065),
    'VC_downsample10_recordState': dict(
        mode='VC', daqCmd={'downsample': 10}, command=vcCommand(), recordState=True, primaryGain=2
    ),
    'IC_downsample4': dict(mode='IC', daqCmd={'downsample': 4}, command=icCommand(), holding=0.0),
    'IC_noSecondary': dict(mode='IC', command=icCommand(), recordSecondary=False),
    'I0_primaryOnly': dict(mode='I=0', recordSecondary=False),
}


def expectedColumns(case):
    """Return the result's column names for *case*, in order."""
    cols = ['primary']
    if case.get('recordSecondary', True):
        cols.append('secondary')
    if 'command' in case:
        cols.append('command')
    return cols


def assertClampResult(result, mcTask, case):
    """Assert *result* is *mcTask*'s result for a run of *case*: each signal downsampled and scaled
    by the clamp state's factor (the command to DAQ volts by 1 / extCmdScale and back), and the
    result info.
    """
    mode = case['mode']
    state = STATES[mode]
    ds = case.get('daqCmd', {}).get('downsample', 1)
    n = NPTS // ds
    cols = expectedColumns(case)
    rows = {
        'primary': lambda: downsampled('ai', wave(0.0)(NPTS, RATE), ds)
        * state['primaryScaleFactor'],
        'secondary': lambda: downsampled('ai', wave(2.0)(NPTS, RATE), ds)
        * state['secondaryScaleFactor'],
        'command': lambda: downsampled('ao', case['command'] / state['extCmdScale'], ds)
        * state['extCmdScale'],
    }
    units = {
        'primary': state['primaryUnits'],
        'secondary': state['secondaryUnits'],
        'command': 'V' if mode == 'VC' else 'A',
    }
    types = {'primary': 'ai', 'secondary': 'ai', 'command': 'ao'}
    daq = {}
    for ch in cols:
        daq[ch] = channelInfo(
            types[ch], n, RATE, mcTask.daqTasks[ch].st.startTime, ds, validSamples=n
        )
    daq.setdefault('command', {})['holding'] = HOLDING[mode]
    clampState = {'mode': mode, **state}
    if case.get('recordState'):
        clampState['ClampParams'] = {k: float(i) for i, k in enumerate(MultiClampTask.recordParams)}
    protocol = {k: v for k, v in case.items() if k not in ('daqCmd', 'command')}
    protocol.update(primary=None, secondary=None)
    last = {
        'ClampState': clampState,
        'DAQ': daq,
        'Protocol': protocol,
        'startTime': daq['primary']['startTime'],
    }
    data = np.array([rows[ch]() for ch in cols])
    assertResult(result, [{'name': ch, 'units': units[ch]} for ch in cols], data, ds / RATE, last)


@pytest.mark.parametrize('name', list(CASES))
def test_partials_are_settled_prefixes_of_the_expected_final_result(rig, name):
    dm, clamp = rig
    case = dict(CASES[name])
    rec = PartialRecorder('Clamp1')
    task, result = runTask(dm, command(**case), rec)
    mcTask = task.tasks['Clamp1']
    final = result['Clamp1']
    cols = expectedColumns(case)

    assert isinstance(final, MetaArray)
    assert [c['name'] for c in final._info[0]['cols']] == cols
    checkPartials(rec, final, outputs=['command'] if 'command' in cols else ())
    assert any(0 < call['settled']['primary'] < final.shape[1] for call in rec.calls)

    assertClampResult(final, mcTask, case)
    assert final._info[-1]['ClampState'] is mcTask.state


@pytest.mark.parametrize('name', ['VC', 'IC_downsample4'])
def test_no_update_interval_is_inert_and_gives_the_expected_result(rig, name):
    dm, clamp = rig
    case = dict(CASES[name])
    rec = PartialRecorder('Clamp1')
    task, result = runTask(dm, command(interval=None, **case), rec)
    mcTask = task.tasks['Clamp1']
    final = result['Clamp1']
    assert rec.calls == []
    assert final.settlement.isComplete()
    assertClampResult(final, mcTask, case)


def test_channels_on_two_daqs(rig):
    """Secondary and command on a second DAQ, configured after the clamp like the primary's."""
    dm, clamp = rig
    WaveDAQ(dm, name='DAQ2', waves={AI1: wave(2.0)})
    for ch in ('secondary', 'command'):
        clamp.config[f'{ch}Channel']['device'] = 'DAQ2'
    cmd = command(**CASES['VC'])
    cmd = {
        'protocol': cmd['protocol'],
        'DAQ2': dict(cmd['DAQ']),
        **cmd,
    }  # DAQ2 listed before the clamp
    rec = PartialRecorder('Clamp1')
    task, result = runTask(dm, cmd, rec)
    mcTask = task.tasks['Clamp1']
    final = result['Clamp1']

    assert {ch: t.devName() for ch, t in mcTask.daqTasks.items()} == {
        'primary': 'DAQ',
        'secondary': 'DAQ2',
        'command': 'DAQ2',
    }
    checkPartials(rec, final, outputs=['command'])
    for ch in ('primary', 'secondary'):
        assert any(0 < call['settled'][ch] < final.shape[1] for call in rec.calls), ch
    assertClampResult(final, mcTask, CASES['VC'])


def test_partial_result_shows_the_primary_column_for_the_dock(rig):
    """The MultiClamp dock reads result['primary'], settlement.counts['primary'], xvals('Time')."""
    dm, clamp = rig
    seen = []

    def handler(payload, changed):
        res = payload['Clamp1']
        n = res.settlement.counts['primary']
        seen.append((n, res['primary'].view(np.ndarray)[:n].copy(), len(res.xvals('Time'))))

    task, result = runTask(dm, command(**CASES['VC']), handler)
    final = result['Clamp1']
    assert len(seen) >= 2
    primary = final['primary'].view(np.ndarray)
    for n, prefix, nTime in seen:
        assert nTime == NPTS
        assert np.array_equal(prefix, primary[:n])
