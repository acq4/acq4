"""Results of DAQGenericTask subclasses (Laser, MockClamp, AxoPatch200) on the mock NiDAQ."""

import threading
from collections import OrderedDict

import numpy as np
import pytest

from MetaArray import MetaArray
from acq4.devices.DAQGeneric import DAQGeneric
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
from acq4.devices.Laser.Laser import LaserTask
from acq4.devices.MockClamp.MockClamp import MockClampTask, ivModes

RATE = 50_000.0
NPTS = 10_000  # 0.2 s
INTERVAL = 0.02
AI0, AI1, AO, SHUTTER = '/Dev1/ai0', '/Dev1/ai1', '/Dev1/ao0', '/Dev1/port0/line3'


def wave(n, rate):
    """Return *n* samples at *rate* of a 30 Hz sine plus fixed pseudo-random noise: a mock input
    channel's data.
    """
    t = np.arange(n) / rate
    return (
        0.2 + 0.3 * np.sin(2 * np.pi * 30 * t) + 0.01 * np.random.default_rng(n).standard_normal(n)
    )


class FakeLaser(DAQGeneric):
    """DAQGeneric with the Laser methods LaserTask uses, and one DAQ-driven control channel.

    The control is a digital 'shutter' by default, or an analog 'pCell' with *control* = 'pCell'.
    """

    def __init__(self, dm, name='Laser1', control='shutter'):
        chan = {'shutter': (SHUTTER, 'do'), 'pCell': (AO, 'ao')}[control]
        self.control = control
        config = {control: {'device': 'DAQ', 'channel': chan[0], 'type': chan[1]}}
        DAQGeneric.__init__(
            self, dm, {control: dict(config[control]), 'power': {'type': 'ao', 'units': 'W'}}, name
        )
        self.config = config
        self.params = {'currentPower': 0.5, 'expectedPower': 0.55}
        self.lastResult = None

    def createTask(self, cmd, parentTask):
        return LaserTask(self, cmd, parentTask)

    def getDAQName(self, channel=None):
        if channel is None:
            return DAQGeneric.getDAQName(self, self.control), self.control
        return DAQGeneric.getDAQName(self, channel)

    def getParam(self, name):
        return self.params[name]

    def getChannelCmds(self, cmd, rate):
        """Return the control command: the shutter open wherever the switch or power waveform is
        above 0, or the pCell following it.
        """
        waveform = cmd.get('switchWaveform', cmd.get('powerWaveform'))
        if self.control == 'pCell':
            return {'pCell': waveform * 1e3}
        return {'shutter': (waveform > 0).astype(float)}


@pytest.fixture
def dm():
    """A FakeManager with a mock-driver DAQ (wave() on AI0 and AI1) and a DAQGeneric 'Probe'
    recording AI1.
    """
    dm = FakeManager()
    WaveDAQ(dm, waves={AI0: wave, AI1: wave})
    DAQGeneric(
        dm,
        {'channels': {'P': {'device': 'DAQ', 'channel': AI1, 'type': 'ai', 'units': 'V'}}},
        'Probe',
    )
    return dm


def pulses(n=NPTS):
    """Return an *n*-sample waveform alternating between 0 and 0.8 every 1000 samples."""
    return 0.8 * ((np.arange(n) // 1000) % 2)


@pytest.mark.parametrize(
    'laserCmd, ds, column, npts',
    [
        ({'switchWaveform': pulses()}, 1, {'name': 'switch'}, NPTS),
        ({'powerWaveform': pulses() * 1e-3}, 2, {'name': 'power', 'units': 'W'}, NPTS),
        # not a multiple of ds: the subsampled shutter row has one sample more than whole bins
        ({'powerWaveform': pulses(NPTS + 1) * 1e-3}, 2, {'name': 'power', 'units': 'W'}, NPTS + 1),
    ],
)
def test_laser_appends_its_column_once(dm, laserCmd, ds, column, npts):
    laser = FakeLaser(dm)
    rec = PartialRecorder('Probe')
    command = {
        'protocol': {'duration': npts / RATE, 'updateInterval': INTERVAL},
        'DAQ': {'rate': RATE, 'numPts': npts, 'downsample': ds},
        'Laser1': laserCmd,
        'Probe': {'P': {'record': True}},
    }
    task, result = runTask(dm, command, rec)
    laserTask = task.tasks['Laser1']
    final = result['Laser1']

    # LaserTask overrides getResult() but not partialResult(), so DAQGenericTask gives it no
    # partials
    assert len(rec.calls) >= 2 and all('Laser1' not in call['keys'] for call in rec.calls)
    assert laserTask.partialResult() is None
    assert type(final) is MetaArray
    assert laser.lastResult is final

    written = []

    class _Dir:
        def writeFile(self, obj, name):
            written.append(obj)

    laserTask.storeResult(_Dir())  # calls getResult() again: the same result, column appended once
    for res in (final, written[0]):
        assert res._info[0]['cols'] == [{'name': 'shutter', 'units': None}, column]
        assert res.shape == (2, -(-npts // ds))
    np.testing.assert_array_equal(written[0].asarray(), final.asarray())
    waveform = laserCmd.get('switchWaveform', laserCmd.get('powerWaveform'))
    assertLaserResult(final, laserTask, waveform, ds, column)


@pytest.mark.parametrize('npts', [NPTS, NPTS + 1])  # NPTS + 1: not a multiple of ds
def test_laser_power_row_is_downsampled_like_an_analog_pcell(dm, npts):
    FakeLaser(dm, control='pCell')
    ds = 3
    waveform = pulses(npts) * 1e-3
    command = {
        'protocol': {'duration': npts / RATE},
        'DAQ': {'rate': RATE, 'numPts': npts, 'downsample': ds},
        'Laser1': {'powerWaveform': waveform},
    }
    _, result = runTask(dm, command)
    final = result['Laser1']
    assert [c['name'] for c in final._info[0]['cols']] == ['pCell', 'power']
    pCellRow, powerRow = final.asarray()
    assert len(powerRow) == len(pCellRow)
    np.testing.assert_allclose(powerRow, downsampled('ao', waveform, ds))


def assertLaserResult(result, laserTask, waveform, ds, column):
    """The shutter opened wherever *waveform* > 0 (a digital 1 is a port sample with every line
    high), then *waveform* itself as the appended column, both downsampled by *ds* as the shutter's
    digital channel is; then DAQ and Laser info.
    """
    shutter = downsampled('do', (waveform > 0).astype(float), ds) * 0xFFFFFFFF
    n = len(shutter)
    data = np.array([shutter, downsampled('do', waveform, ds)])
    startTime = laserTask.daqTasks['shutter'].st.startTime
    daq = OrderedDict(
        [
            ('shutter', channelInfo('do', n, RATE, startTime, ds, validSamples=n, holding=0.0)),
            ('power', {'holding': 0.0}),
        ]
    )
    laserInfo = {
        'currentPower': 0.5,
        'expectedPower': 0.55,
        'requestedWavelength': None,
        'shutterMode': 'auto',
        'powerCheckRequested': False,
        'pulsesCmd': None,
    }
    last = {'DAQ': daq, 'Protocol': {'shutter': {}}, 'Laser': laserInfo}
    assertResult(result, [{'name': 'shutter', 'units': None}, column], data, ds / RATE, last)


class _FakeSimJob:
    """A simulator job over *params*; result() returns a response to its command data and records
    the calling threads.
    """

    def __init__(self, params):
        self.params = params
        self.resultThreads = []

    def result(self, timeout=None):
        self.resultThreads.append(threading.current_thread().name)
        data = self.params['data']
        return 1e-1 * data + 2e-2 * np.sin(np.arange(len(data)) / 50.0)


class _FakeSimulator:
    """The MockClamp simulator: run() starts a _FakeSimJob, kept in *jobs*."""

    def __init__(self):
        self.jobs = []

    def run(self, params, _sync='sync'):
        """Return a new _FakeSimJob for *params*; MockClampTask must ask for an asynchronous run."""
        assert _sync == 'async'
        self.jobs.append(_FakeSimJob(params))
        return self.jobs[-1]


class FakeMockClamp:
    """The parts of MockClamp that MockClampTask uses, with an in-process simulator."""

    def __init__(self, dm, name='Clamp1'):
        self._name = name
        self.daqDev = DAQGeneric(
            dm,
            {
                'command': {
                    'device': 'DAQ',
                    'channel': AO,
                    'type': 'ao',
                    'units': 'V',
                    'scale': 50.0,
                },
                'primary': {
                    'device': 'DAQ',
                    'channel': AI0,
                    'type': 'ai',
                    'units': 'A',
                    'scale': 1e-9,
                },
            },
            f'{name}Daq',
        )
        self.simulator = _FakeSimulator()
        self.mode = 'VC'
        self.holding = {'VC': -0.05, 'IC': 0.0}
        dm.devices[name] = self

    def name(self):
        return self._name

    def createTask(self, cmd, parentTask):
        return MockClampTask(self, cmd, parentTask)

    def getHolding(self, mode):
        return self.holding[ivModes[mode]]

    def setMode(self, mode):
        self.mode = mode

    def getMode(self):
        return self.mode


@pytest.mark.parametrize('interval', [INTERVAL, None])
def test_mock_clamp_partials_and_result(dm, interval):
    clamp = FakeMockClamp(dm)
    rec = PartialRecorder('Clamp1')
    protocol = {'duration': NPTS / RATE}
    if interval is not None:
        protocol['updateInterval'] = interval
    command = {
        'protocol': protocol,
        'DAQ': {'rate': RATE, 'numPts': NPTS},
        'Clamp1': {'mode': 'VC', 'command': -0.05 + 0.01 * ((np.arange(NPTS) // 2000) % 2)},
    }
    task, result = runTask(dm, command, rec)
    clampTask = task.tasks['Clamp1']
    final = result['Clamp1']

    assert isinstance(final, MetaArray)
    assert final._info[-1]['ClampState'] is clampTask.ampState
    assert (
        final._info[-1]['startTime'] == final._info[-1]['DAQ']['command']['startTime'] is not None
    )
    if interval is None:
        assert rec.calls == []
    else:
        checkPartials(rec, final, outputs=['command'])
    # one simulation per run; the mock DAQ reads its result at each read
    (job,) = clamp.simulator.jobs
    assert job.resultThreads
    cmd = command['Clamp1']['command']
    assertMockClampResult(final, clampTask, cmd)


def assertMockClampResult(result, clampTask, cmd):
    """The command, to DAQ volts by its scale of 50 and back; the simulated primary (0.1 times the
    DAQ-side command plus a sine, as _FakeSimJob gives) in A by its scale of 1e-9; then DAQ, clamp
    and start info.
    """
    primary = (1e-1 * (cmd * 50.0) + 2e-2 * np.sin(np.arange(NPTS) / 50.0)) * 1e-9
    data = np.array([cmd * 50.0 * 50.0, primary])
    startTime = clampTask.daqTasks['command'].st.startTime
    daq = OrderedDict(
        [
            ('command', channelInfo('ao', NPTS, RATE, startTime, validSamples=NPTS, holding=-0.05)),
            ('primary', channelInfo('ai', NPTS, RATE, startTime, validSamples=NPTS)),
        ]
    )
    last = {
        'DAQ': daq,
        'Protocol': {'command': {'holding': -0.05}, 'primary': {'record': True, 'units': 'A'}},
        'startTime': startTime,
        'ClampState': {'mode': 'VC', 'primaryUnits': 'A', 'ClampParams': {}},
    }
    cols = [{'name': 'command', 'units': 'V'}, {'name': 'primary', 'units': 'A'}]
    assertResult(result, cols, data, 1 / RATE, last)


def test_axopatch200_partials_and_result(qtbot, dm):
    from acq4.devices.AxoPatch200.AxoPatch200 import AxoPatch200

    dm.getDevice('DAQ').waves['/Dev1/ai5'] = wave
    tel = {'device': 'DAQ', 'type': 'ai'}
    axo = AxoPatch200(
        dm,
        {
            'version': '200B',
            'ModeChannel': dict(tel, channel='/Dev1/ai13'),
            'GainChannel': dict(tel, channel='/Dev1/ai14'),
            'LPFChannel': dict(tel, channel='/Dev1/ai15'),
            'Command': {'device': 'DAQ', 'channel': AO, 'type': 'ao'},
            'ScaledSignal': {'device': 'DAQ', 'channel': '/Dev1/ai5', 'type': 'ai'},
        },
        'Axo',
    )
    rec = PartialRecorder('Axo')
    command = {
        'protocol': {'duration': NPTS / RATE, 'updateInterval': INTERVAL},
        'DAQ': {'rate': RATE, 'numPts': NPTS},
        'Axo': {'command': 1e-10 * ((np.arange(NPTS) // 2000) % 2)},
    }
    task, result = runTask(dm, command, rec)
    axoTask = task.tasks['Axo']
    final = result['Axo']

    assert isinstance(final, MetaArray)
    checkPartials(rec, final, outputs=['command'])
    cmd = command['Axo']['command']
    # I-Clamp Fast with a gain of 0.05 (the mock telegraphs read 0 V): primary in V scaled by 1 /
    # 0.05
    data = np.array([wave(NPTS, RATE) * 20.0, cmd])
    startTime = axoTask.daqTasks['primary'].st.startTime
    daq = OrderedDict(
        [
            ('GainChannel', {}),
            ('LPFChannel', {}),
            ('ModeChannel', {}),
            ('primary', channelInfo('ai', NPTS, RATE, startTime, validSamples=NPTS)),
            ('command', channelInfo('ao', NPTS, RATE, startTime, validSamples=NPTS, holding=0.0)),
        ]
    )
    last = {'DAQ': daq, 'Protocol': {'command': {}, 'primary': {'record': True}}}
    cols = [{'name': 'primary', 'units': 'V'}, {'name': 'command', 'units': 'A'}]
    assertResult(final, cols, data, 1 / RATE, last)

    written = []

    class _Dir:
        def writeFile(self, obj, name):
            written.append(obj)

    axoTask.storeResult(_Dir())
    (stored,) = written
    np.testing.assert_array_equal(stored.asarray(), final.asarray())
    assert (
        stored._info[-1]['ClampState']
        == axoTask.ampState
        == {'mode': 'I-Clamp Fast', 'LPF': 1.0, 'gain': 0.05}
    )
    assert stored._info[0]['cols'] == final._info[0]['cols']
    axo.modeDialog.close()
