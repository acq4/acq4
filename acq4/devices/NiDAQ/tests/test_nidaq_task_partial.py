"""NiDAQ.Task partial results (readAvailable() and settledData() while the run goes on), driven
through the real NiDAQ device on the mock driver.
"""

import time

import numpy as np
import pytest

from acq4.Manager import Task as ManagerTask
from acq4.devices.DAQGeneric.tests.daq_task_fakes import (
    WaveDAQ,
    aiWave,
    assertSameChannelResult,
    channelInfo,
    diWave,
    downsampled,
)
from acq4.devices.Device import DeviceTask
from acq4.tests.task_fakes import FakeDevice, FakeManager, Snapshot, waitUntil

RATE = 100_000.0
NPTS = 20_000  # 0.2 s
AI = '/Dev1/ai0'
AI2 = '/Dev1/ai1'
DI = '/Dev1/port0/line1'
AO = '/Dev1/ao0'
AO2 = '/Dev1/ao1'
DS10 = {'downsample': 10}


def aoWave(n):
    """Return an *n*-sample output ramp reaching past the +/-10 V clip range."""
    return np.linspace(-12.0, 12.0, n)


TYPES = {AI: 'ai', AI2: 'ai', DI: 'di', AO: 'ao', AO2: 'ao'}


def expectedResult(daqTask, ch, ds=1, wave=None):
    """getData(*ch*) of a run of _RecorderTask's channels: its signal (AO clipped to the ±10 V
    range), downsampled by *ds*; *wave* is the signal, if not the recorder's default.
    """
    if wave is None:
        wave = {
            AI: aiWave(0.0)(NPTS, RATE),
            AI2: aiWave(1.0)(NPTS, RATE),
            DI: diWave(NPTS, RATE).astype(np.uint32),
            AO: np.clip(aoWave(NPTS), -10, 10),
        }[ch]
    data = downsampled(TYPES[ch], wave, ds)
    info = channelInfo(TYPES[ch], len(data), RATE, daqTask.st.startTime, ds)
    return {'data': data, 'info': info}


class _FakeParentTask:
    """The part of Manager.Task a NiDAQ.Task uses: the parent's device tasks."""

    def __init__(self):
        self.tasks = {}


class _RecorderTask(DeviceTask):
    """Device task that records DAQ channels and snapshots their settled data on request, reading
    the DAQ first as a poll does.
    """

    channels = (AI, AI2, DI, AO)

    def __init__(self, dev, cmd, parentTask):
        DeviceTask.__init__(self, dev, cmd, parentTask)
        self.snapshots = []
        self.waves = cmd.get('waves', {AO: aoWave})

    def createChannels(self, daqTask):
        """Add the input channels (the DAQ's waves give their mock signals) and the output channels
        with their waveforms.
        """
        daqTask.addChannel(AI, 'ai')
        daqTask.addChannel(AI2, 'ai')
        daqTask.addChannel(DI, 'di')
        for ch, wave in self.waves.items():
            daqTask.addChannel(ch, 'ao')
            daqTask.setWaveform(ch, wave(daqTask.cmd['numPts']))
        self.daqTask = daqTask

    def snapshot(self):
        """Read the DAQ, then record a copy of every channel's settled data, as a partial-result
        poll does.
        """
        self.daqTask.readAvailable()
        self.snapshots.append({ch: self.daqTask.settledData(ch).copy() for ch in self.channels})

    def partialResult(self):
        """Read the DAQ, then return how much of each channel is settled."""
        self.daqTask.readAvailable()
        return Snapshot({ch: len(self.daqTask.settledData(ch)) for ch in self.channels})


@pytest.fixture
def daq():
    """A NiDAQ device on the mock driver, giving the recorder's input channels their signals."""
    return WaveDAQ(FakeManager(), waves={AI: aiWave(0.0), AI2: aiWave(1.0), DI: diWave})


def makeTasks(daq, recCmd=None, **cmd):
    """Return (NiDAQ task, recorder task) under one fake parent task, for DAQ command *cmd*."""
    parent = _FakeParentTask()
    daqCmd = {'rate': RATE, 'numPts': NPTS, **cmd}
    daqTask = daq.createTask(daqCmd, parent)
    rec = _RecorderTask(FakeDevice('Recorder', _RecorderTask), recCmd or {}, parent)
    parent.tasks = {'DAQ': daqTask, 'Recorder': rec}
    daqTask._testParent = parent  # DeviceTask keeps only a weakref
    return daqTask, rec


def settledAfterReading(daqTask, ch):
    """Read *daqTask*'s newly acquired samples, as a partial-result poll does; return *ch*'s settled
    count.
    """
    daqTask.readAvailable()
    return len(daqTask.settledData(ch))


def run(daqTask, poll=None):
    """Run *daqTask* to the end and stop it, calling *poll* every few ms while it runs."""
    daqTask.start()
    while not daqTask.isDone():
        if poll is not None:
            poll()
        time.sleep(5e-3)
    daqTask.stop()


@pytest.mark.parametrize(
    "cmd", [DS10, {'downsample': 3}, {}], ids=['downsample10', 'downsample3', 'plain']
)
def test_polled_run_settles_prefixes_and_final_is_the_downsampled_signal(daq, cmd):
    daqTask, rec = makeTasks(daq, **cmd)
    daqTask.configure()
    layout = daqTask.channelLayout(AO)
    assert (
        len(daqTask.settledData(AO)) == layout.numOutput
    )  # outputs are settled before the run starts
    run(daqTask, rec.snapshot)
    assert len(rec.snapshots) >= 2

    finals = {}
    for ch in (AI, AI2, DI, AO):
        result = daqTask.getData(ch)
        assertSameChannelResult(result, expectedResult(daqTask, ch, cmd.get('downsample', 1)))
        finals[ch] = result['data'].copy()
        assert np.array_equal(daqTask.settledData(ch), finals[ch])
    assert finals[AO].shape == (
        layout.numOutput,
    )  # the clipped waveform, processed like every channel
    assert daqTask.getData(AO)['info']['startTime'] == daqTask.st.startTime is not None

    for ch in (AI, AI2, DI, AO):
        prev = 0
        for snap in rec.snapshots:
            part = snap[ch]
            assert len(part) >= prev
            prev = len(part)
            assert part.dtype == finals[ch].dtype and np.array_equal(part, finals[ch][: len(part)])
    assert len(rec.snapshots[0][AO]) == layout.numOutput
    assert any(0 < len(snap[AI]) < daqTask.channelLayout(AI).numOutput for snap in rec.snapshots)


def test_channel_layout(daq):
    daqTask, rec = makeTasks(daq, **DS10)
    daqTask.configure()
    ai, di, ao = (daqTask.channelLayout(ch) for ch in (AI, DI, 'ao0'))
    assert (ai.numOutput, ai.rate, ai.dtype) == (NPTS // 10, RATE / 10, np.float64)
    assert (di.numOutput, di.dtype) == (NPTS // 10, np.uint32)
    assert (ao.numOutput, ao.dtype) == (NPTS // 10, np.float64)
    with pytest.raises(KeyError):
        daqTask.channelLayout('/Dev1/ai3')
    daqTask.stop(abort=True)


def test_unpolled_run_gives_the_downsampled_signal(daq):
    daqTask, rec = makeTasks(daq, **DS10)
    daqTask.configure()
    assert len(daqTask.settledData(AI)) == 0  # inputs settle from start() on
    run(daqTask)
    for ch in (AI, DI, AO):
        assertSameChannelResult(daqTask.getData(ch), expectedResult(daqTask, ch, 10))
    assert len(daqTask.settledData(AI)) == NPTS // 10


def test_read_error_while_polling_is_raised_by_readAvailable_and_again_by_getData(daq):
    daqTask, rec = makeTasks(daq)
    daqTask.configure()
    mockTask = daqTask.st.tasks[('Dev1', 'di')]
    reads = []

    def readInto(out, offset, timeout, orig=mockTask.readInto):
        """Read as the mock does the first time; raise from the second read on."""
        reads.append(offset)
        if len(reads) >= 2:
            raise RuntimeError("DAQmx read failed")
        orig(out, offset, timeout)

    mockTask.readInto = readInto
    daqTask.start()
    waitUntil(lambda: settledAfterReading(daqTask, DI) > 0)
    with pytest.raises(RuntimeError, match="DAQmx read failed"):
        waitUntil(lambda: settledAfterReading(daqTask, DI) == NPTS)
    waitUntil(daqTask.isDone)
    with pytest.raises(RuntimeError, match="DAQmx read failed"):
        daqTask.stop()
    with pytest.raises(RuntimeError, match="DAQmx read failed"):
        daqTask.getData(AI2)


def test_accumulator_error_while_polling_leaves_the_final_result_exact(daq):
    daqTask, rec = makeTasks(daq, downsample=3)
    daqTask.configure()
    acc = daqTask._accumulators[AI]
    calls = []

    def flakyUpdate(raw, n, orig=acc.update):
        """Update as the accumulator does, except raise at the second call."""
        calls.append(n)
        if len(calls) == 2:
            raise RuntimeError("accumulator failure")
        return orig(raw, n)

    acc.update = flakyUpdate
    daqTask.start()
    with pytest.raises(RuntimeError, match="accumulator failure"):
        waitUntil(lambda: settledAfterReading(daqTask, AI) == NPTS // 3)
    waitUntil(daqTask.isDone)
    daqTask.stop()
    assertSameChannelResult(daqTask.getData(AI), expectedResult(daqTask, AI, 3))


def test_output_channels_of_mixed_dtypes_settle_as_their_final_values(daq):
    """Two AO waveforms of different dtypes: each channel's settled data is getData()'s, and
    getData() succeeds.
    """
    waves = {
        AO: lambda n: (np.arange(n) % 7).astype(np.int16),
        AO2: lambda n: np.linspace(-12, 3, n, dtype=np.float32),
    }
    daqTask, rec = makeTasks(daq, recCmd={'waves': waves}, downsample=4)
    daqTask.configure()
    settled = {ch: daqTask.settledData(ch).copy() for ch in waves}
    run(daqTask)
    for ch in waves:
        result = daqTask.getData(ch)
        wave = np.clip(waves[ch](NPTS), -10, 10).astype(
            np.float32
        )  # the channels' common raw dtype
        assertSameChannelResult(result, expectedResult(daqTask, ch, 4, wave))
        assert settled[ch].dtype == np.float32
        np.testing.assert_array_equal(settled[ch], result['data'])


def test_manager_task_delivers_partials_and_final(daq):
    """Manager.Task + real NiDAQ on the mock: handler payloads, then the normal final result."""
    dm = daq.dm
    dm.devices['Recorder'] = FakeDevice('Recorder', _RecorderTask)
    command = {
        'protocol': {'duration': NPTS / RATE, 'updateInterval': 0.02},
        'DAQ': {'rate': RATE, 'numPts': NPTS, **DS10},
        'Recorder': {},
    }
    task = ManagerTask(dm, command)
    payloads = []
    task.addPartialResultHandler(lambda result, changed: payloads.append(dict(result)))
    task.execute(block=False)
    waitUntil(task.isDone)
    result = task.getResult()

    assert len(payloads) >= 2
    assert all(set(p) == {'protocol', 'Recorder'} for p in payloads)
    settled = [p['Recorder'].settlement.counts[AI] for p in payloads]
    assert settled == sorted(settled) and any(0 < s < NPTS // 10 for s in settled)
    for prev, p in zip(payloads, payloads[1:]):  # each emission settles more of some channel
        assert p['Recorder'].settlement.counts != prev['Recorder'].settlement.counts
    assert result['DAQ'] is None and result['Recorder'] is None
    assertSameChannelResult(
        task.tasks['DAQ'].getData(AI), expectedResult(task.tasks['DAQ'], AI, 10)
    )
