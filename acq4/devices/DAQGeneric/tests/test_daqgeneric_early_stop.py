"""Manager.Task.stopEarly() with DAQGeneric and MockClamp tasks on the mock NI-DAQ driver."""

import threading
import time

import numpy as np
import pytest

from MetaArray import MetaArray
from acq4.Manager import Task as ManagerTask
from acq4.devices.DAQGeneric import DAQGeneric, DAQGenericTask
from acq4.devices.DAQGeneric.tests.daq_task_fakes import (
    PartialRecorder,
    WaveDAQ,
    checkTruncatedPartials,
    runTask,
    runTaskStoppedEarly,
)
from acq4.devices.DAQGeneric.tests.test_daqgeneric_result import (
    AI0,
    AI1,
    AO,
    CHANNELS,
    DI,
    aiWave,
    diWave,
    expectedRow,
    genCommand,
)
from acq4.devices.DAQGeneric.tests.test_daqgeneric_subclass_results import FakeMockClamp
from acq4.tests.task_fakes import FakeManager, emitterThreads, waitUntil

RATE = 100_000.0
NPTS = 99_000  # 0.99 s, divisible by every downsampling factor used; the tests stop it early
INTERVAL = 0.02
ALL = ('In0', 'In1', 'Dig', 'Out', 'DOut')
EARLY_STOP_KEYS = ('stoppedEarly', 'numPtsRequested', 'numPtsAcquired', 'stopTime')


@pytest.fixture
def rig():
    dm = FakeManager()
    WaveDAQ(dm, waves={AI0: aiWave(0.0), AI1: aiWave(1.0), DI: diWave})
    gen = DAQGeneric(dm, {'channels': {k: dict(v) for k, v in CHANNELS.items()}}, 'Gen')
    yield dm, gen
    waitUntil(lambda: emitterThreads() == [])


def taskCommand(daqCmd=None, interval=INTERVAL, channels=ALL, **protocol):
    protocol = {'duration': NPTS / RATE, **protocol}
    if interval is not None:
        protocol['updateInterval'] = interval
    return {
        'protocol': protocol,
        'DAQ': {'rate': RATE, 'numPts': NPTS, **(daqCmd or {})},
        'Gen': genCommand(channels, NPTS),
    }


def assertTruncatedGen(final, n, ds, channels=ALL):
    """Assert *final* is Gen's result for *channels*, cut to the first *n* (before downsampling by
    *ds*) samples.
    """
    m = n // ds
    assert final.shape == (len(channels), m) and len(final.xvals('Time')) == m
    np.testing.assert_allclose(
        final.xvals('Time'), np.arange(m) * ds / RATE, rtol=1e-12, atol=1e-15
    )
    for i, ch in enumerate(channels):
        np.testing.assert_allclose(final.asarray()[i], expectedRow(ch, ds, NPTS)[:m], rtol=1e-12)
        daq = final._info[-1]['DAQ'][ch]
        assert daq['numPts'] == daq['validSamples'] == m
        assert daq['stoppedEarly'] is True
        assert (daq['numPtsRequested'], daq['numPtsAcquired']) == (NPTS, n)


@pytest.mark.parametrize(
    'daqCmd', [{}, {'downsample': 3}, {'downsample': 10}], ids=['plain', 'ds3', 'ds10']
)
def test_stop_early_truncates_every_channel_consistently(rig, daqCmd):
    dm, gen = rig
    rec = PartialRecorder('Gen')
    t0 = time.time()
    task, truncated, result = runTaskStoppedEarly(dm, taskCommand(daqCmd), rec)
    assert truncated is True
    assert time.time() - t0 < 0.7 * NPTS / RATE
    final = result['Gen']
    ds = daqCmd.get('downsample', 1)

    prot = result['protocol']
    assert prot['stoppedEarly'] is True
    n = prot['numPtsAcquired']['DAQ']
    assert 0 < n < NPTS and n % ds == 0
    assert prot['startTime'] < prot['stopTime'] == task.stopTime
    assert task.runTime() < NPTS / RATE
    assert final._info[-1]['DAQ']['In0']['stopTime'] == prot['stopTime']

    assertTruncatedGen(final, n, ds)
    checkTruncatedPartials(rec, final, NPTS // ds, outputs=('Out', 'DOut'))


def test_stop_early_on_two_daqs_cuts_to_the_shorter_board(rig):
    """One device's channels on two DAQ devices, stopped one after the other: the result is cut to
    the board that kept fewer samples, and the earlier board's stop time is published.
    """
    dm, gen = rig
    WaveDAQ(dm, name='DAQ2', waves={AI1: aiWave(1.0)})
    channels = {
        'In0': dict(CHANNELS['In0']),
        'In1': dict(CHANNELS['In1'], device='DAQ2'),
        'Out': dict(CHANNELS['Out']),
    }
    DAQGeneric(dm, {'channels': channels}, 'Split')
    command = taskCommand(channels=())
    del command['Gen']
    command['DAQ2'] = dict(command['DAQ'])
    command['Split'] = genCommand(('In0', 'In1', 'Out'), NPTS)
    rec = PartialRecorder('Split')
    task, truncated, result = runTaskStoppedEarly(dm, command, rec)
    assert truncated is True
    final = result['Split']
    prot = result['protocol']
    boards = {'In0': 'DAQ', 'In1': 'DAQ2', 'Out': 'DAQ'}

    acquired = prot['numPtsAcquired']
    assert set(acquired) == {'DAQ', 'DAQ2'}
    assert all(0 < n < NPTS for n in acquired.values())
    m = min(acquired.values())
    assert final.shape[1] == m == len(final.xvals('Time'))
    names = final.listColumns('Channel')
    assert sorted(names) == sorted(boards)
    daqInfo = final._info[-1]['DAQ']
    for i, ch in enumerate(names):
        np.testing.assert_allclose(final.asarray()[i], expectedRow(ch, 1, NPTS)[:m], rtol=1e-12)
        assert daqInfo[ch]['numPtsAcquired'] == acquired[boards[ch]]
    assert prot['stopTime'] == min(daqInfo['In0']['stopTime'], daqInfo['In1']['stopTime'])
    assert prot['stopTime'] == task.stopTime
    checkTruncatedPartials(rec, final, NPTS, outputs=('Out',))


def test_outputs_return_to_holding(rig, monkeypatch):
    dm, gen = rig
    daq = dm.getDevice('DAQ')
    sets = []
    orig = daq.setChannelValue

    def setChannelValue(chan, value, **kwargs):
        sets.append((chan, value))
        return orig(chan, value, **kwargs)

    monkeypatch.setattr(daq, 'setChannelValue', setChannelValue)
    rec = PartialRecorder('Gen')
    task = ManagerTask(dm, taskCommand(channels=('In0', 'Out')))
    task.addPartialResultHandler(rec)
    task.execute(block=False)
    waitUntil(lambda: len(rec.calls) >= 2)
    del sets[:]
    task.stopEarly()
    assert sets == [(AO, gen.mapToDAQ('Out', 0.1))]


def test_no_partial_results(rig):
    dm, gen = rig
    task = ManagerTask(dm, taskCommand(interval=None))
    task.execute(block=False)
    time.sleep(0.1)
    assert task.stopEarly() is True
    result = task.getResult()
    n = result['protocol']['numPtsAcquired']['DAQ']
    assert 0 < n < NPTS
    assertTruncatedGen(result['Gen'], n, 1)
    assert result['Gen'].settlement.counts == dict.fromkeys(ALL, n)


def test_stored_data_is_truncated(rig, tmp_path):
    from acq4.util import DataManager

    dm, gen = rig
    dh = DataManager.getDirHandle(str(tmp_path))
    rec = PartialRecorder('Gen')
    task, truncated, result = runTaskStoppedEarly(
        dm, taskCommand({'downsample': 3}, storeData=True, storageDir=dh), rec
    )
    final = result['Gen']
    stored = MetaArray(file=str(tmp_path / 'Gen.ma'))
    np.testing.assert_array_equal(stored.asarray(), final.asarray())
    assert stored.shape[1] == final.shape[1] < NPTS // 3
    for k in EARLY_STOP_KEYS:
        assert stored._info[-1]['DAQ']['In0'][k] == final._info[-1]['DAQ']['In0'][k]
    info = dh.info()
    assert info['stoppedEarly'] is True
    assert info['numPtsAcquired'] == result['protocol']['numPtsAcquired']
    assert info['stopTime'] == result['protocol']['stopTime']


def test_stop_early_after_completion_is_a_normal_stop(rig):
    dm, gen = rig
    command = taskCommand(channels=('In0', 'Out'))
    command['protocol']['duration'] = 0.05  # finished (by duration and DAQ) once the DAQ is done
    command['DAQ']['numPts'] = 5000
    command['Gen'] = {'In0': {'record': True}, 'Out': {'command': np.zeros(5000), 'holding': 0.1}}
    task = ManagerTask(dm, command)
    task.execute(block=False)
    waitUntil(task.isDone)
    assert task.stopEarly() is False
    result = task.getResult()
    final = result['Gen']
    assert result['protocol']['stoppedEarly'] is False
    assert 'numPtsAcquired' not in result['protocol']
    assert final.shape == (2, 5000)
    assert not any(k in final._info[-1]['DAQ']['In0'] for k in EARLY_STOP_KEYS)
    assert task.stopEarly() is False  # already stopped: left as it is


def test_stop_early_unblocks_a_blocking_execute(rig):
    dm, gen = rig
    rec = PartialRecorder('Gen')
    task = ManagerTask(dm, taskCommand(channels=('In0',)))
    task.addPartialResultHandler(rec)
    done = threading.Event()

    def run():
        task.execute(block=True, processEvents=False)
        done.set()

    t0 = time.time()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    waitUntil(lambda: len(rec.calls) >= 2)
    assert task.stopEarly() is True
    assert done.wait(0.3 * NPTS / RATE)
    assert time.time() - t0 < 0.7 * NPTS / RATE
    assert task.getResult()['Gen'].shape[1] < NPTS


class _ExtraDataTask(DAQGenericTask):
    """A DAQGenericTask subclass that does not opt in to early stop."""


class _ExtraDataGeneric(DAQGeneric):
    def createTask(self, cmd, parentTask):
        return _ExtraDataTask(self, cmd, parentTask)


def test_unsupported_subclass_raises_before_stopping_anything(rig):
    dm, gen = rig
    _ExtraDataGeneric(dm, {'channels': {'In1': dict(CHANNELS['In1'])}}, 'Extra')
    command = taskCommand(channels=('In0',))
    command['Extra'] = {'In1': {'record': True}}
    task = ManagerTask(dm, command)
    assert not task.tasks['Extra'].supportsEarlyStop and task.tasks['Gen'].supportsEarlyStop
    task.execute(block=False)
    time.sleep(0.05)
    with pytest.raises(RuntimeError, match=r"\['Extra'\] cannot truncate"):
        task.stopEarly()
    assert not task.isDone() and not task.stopped
    task.abort()


def test_mock_clamp_stop_early():
    dm = FakeManager()
    WaveDAQ(dm)
    FakeMockClamp(dm)
    rec = PartialRecorder('Clamp1')
    cmd = -0.05 + 0.01 * ((np.arange(NPTS) // 2000) % 2)
    command = {
        'protocol': {'duration': NPTS / RATE, 'updateInterval': INTERVAL},
        'DAQ': {'rate': RATE, 'numPts': NPTS},
        'Clamp1': {'mode': 'VC', 'command': cmd},
    }
    task, truncated, result = runTaskStoppedEarly(dm, command, rec)
    assert truncated is True
    clampTask = task.tasks['Clamp1']
    final = result['Clamp1']
    n = result['protocol']['numPtsAcquired']['DAQ']
    assert final.shape == (2, n)
    np.testing.assert_allclose(final.asarray()[0], (cmd * 50.0 * 50.0)[:n], rtol=1e-12)
    primary = (1e-1 * (cmd * 50.0) + 2e-2 * np.sin(np.arange(NPTS) / 50.0)) * 1e-9
    np.testing.assert_allclose(final.asarray()[1], primary[:n], rtol=1e-12)
    assert final._info[-1]['ClampState'] is clampTask.ampState
    assert final._info[-1]['DAQ']['primary']['stoppedEarly'] is True
    checkTruncatedPartials(rec, final, NPTS, outputs=('command',))


def test_full_run_after_early_stop(rig):
    dm, gen = rig
    rec = PartialRecorder('Gen')
    runTaskStoppedEarly(dm, taskCommand(channels=('In0', 'Out')), rec)
    command = taskCommand(channels=('In0', 'Out'))
    command['DAQ']['numPts'] = 5000
    command['protocol']['duration'] = 0.05
    command['Gen'] = {'In0': {'record': True}, 'Out': {'command': np.zeros(5000), 'holding': 0.1}}
    task, result = runTask(dm, command)
    assert result['Gen'].shape == (2, 5000)
    assert 'stoppedEarly' not in result['protocol']
