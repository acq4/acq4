"""NiDAQ.Task partial-result wiring, driven through the real NiDAQ device on the mock driver."""

import math

import numpy as np
import pytest

from acq4.Manager import Task as ManagerTask
from acq4.devices.DAQGeneric.tests.daq_task_fakes import (
    assertSameChannelResult,
    channelInfo,
    downsampled,
)
from acq4.devices.Device import DeviceTask
from acq4.devices.NiDAQ.nidaq import NiDAQ
from acq4.tests.task_fakes import FakeDevice, FakeManager, Snapshot, readerThreads, waitUntil
from acq4.util.partial_results import SettleSpec

RATE = 100_000.0
NPTS = 20_000  # 0.2 s
AI = '/Dev1/ai0'
AI2 = '/Dev1/ai1'
DI = '/Dev1/port0/line1'
AO = '/Dev1/ao0'
AO2 = '/Dev1/ao1'
DS10 = {'downsample': 10}


def aiWave(n, rate=RATE, phase=0.0):
    t = np.arange(n) / rate
    return (
        -0.81
        + 0.5 * np.sin(2 * np.pi * 40 * t + phase)
        + 0.02 * np.random.default_rng(n).standard_normal(n)
    )


def diWave(n, rate=RATE):
    return ((np.arange(n) // 17) % 2) * 2


def aoWave(n):
    return np.linspace(-12.0, 12.0, n)


TYPES = {AI: 'ai', AI2: 'ai', DI: 'di', AO: 'ao', AO2: 'ao'}


def expectedResult(daqTask, ch, ds=1, wave=None):
    """getData(*ch*) of a run of _RecorderTask's channels: its signal (AO clipped to the ±10 V range),
    downsampled by *ds*; *wave* is the signal, if not the recorder's default."""
    if wave is None:
        wave = {
            AI: aiWave(NPTS),
            AI2: aiWave(NPTS, phase=1.0),
            DI: diWave(NPTS).astype(np.uint32),
            AO: np.clip(aoWave(NPTS), -10, 10),
        }[ch]
    data = downsampled(TYPES[ch], wave, ds)
    info = channelInfo(TYPES[ch], len(data), RATE, daqTask.st.startTime, ds)
    return {'data': data, 'info': info}


class _FakeParentTask:
    """The parts of Manager.Task a NiDAQ.Task uses; records notifications and reported failures."""

    def __init__(self, interval=None, events=None):
        self.tasks = {}
        self.interval = interval
        self.events = [] if events is None else events
        self.failures = []
        self.onNotify = None

    def updateInterval(self):
        return self.interval

    def notifyPartialData(self):
        self.events.append('notify')
        if self.onNotify is not None:
            self.onNotify()

    def reportPartialFailure(self, source, exc):
        self.failures.append((source, exc))


class _RecorderTask(DeviceTask):
    """Device task that records DAQ channels and snapshots their settled data at each notification."""

    channels = (AI, AI2, DI, AO)

    def __init__(self, dev, cmd, parentTask):
        DeviceTask.__init__(self, dev, cmd, parentTask)
        self.snapshots = []
        self.waves = cmd.get('waves', {AO: aoWave})

    def createChannels(self, daqTask):
        daqTask.addChannel(AI, 'ai', mockFunc=lambda n, rate: aiWave(n, rate))
        daqTask.addChannel(AI2, 'ai', mockFunc=lambda n, rate: aiWave(n, rate, phase=1.0))
        daqTask.addChannel(DI, 'di', mockFunc=lambda n, rate: diWave(n, rate))
        for ch, wave in self.waves.items():
            daqTask.addChannel(ch, 'ao')
            daqTask.setWaveform(ch, wave(daqTask.cmd['numPts']))
        self.daqTask = daqTask

    def snapshot(self):
        self.snapshots.append({ch: self.daqTask.settledData(ch).copy() for ch in self.channels})

    def partialResult(self):
        return Snapshot({ch: len(self.daqTask.settledData(ch)) for ch in self.channels})


@pytest.fixture
def daq():
    return NiDAQ(FakeManager(), {'mock': True}, 'DAQ')


def makeTasks(daq, interval=None, recCmd=None, **cmd):
    parent = _FakeParentTask(interval)
    daqCmd = {'rate': RATE, 'numPts': NPTS, **cmd}
    daqTask = daq.createTask(daqCmd, parent)
    rec = _RecorderTask(FakeDevice('Recorder', _RecorderTask), recCmd or {}, parent)
    parent.tasks = {'DAQ': daqTask, 'Recorder': rec}
    parent.onNotify = rec.snapshot
    chunkCalls = []
    origSet = daqTask.st.setChunkHandler

    def setChunkHandler(chunkSize, handler, onError):
        chunkCalls.append(chunkSize)
        return origSet(chunkSize, handler, onError)

    daqTask.st.setChunkHandler = setChunkHandler
    return parent, daqTask, rec, chunkCalls


def instrumentUpdates(daqTask, events):
    for ch, acc in daqTask._accumulators.items():

        def update(raw, n, orig=acc.update, ch=ch):
            events.append(('update', ch))
            return orig(raw, n)

        acc.update = update


def run(daqTask):
    daqTask.start()
    waitUntil(daqTask.isDone)
    daqTask.stop()


@pytest.mark.parametrize(
    "cmd", [DS10, {'downsample': 3}, {}], ids=['downsample10', 'downsample3', 'plain']
)
def test_partial_run_settles_prefix_and_final_is_the_downsampled_signal(daq, cmd):
    parent, daqTask, rec, chunkCalls = makeTasks(daq, interval=0.01, **cmd)
    daqTask.configure()
    assert chunkCalls == [{1: 1000, 3: 1002, 10: 1000}[cmd.get('downsample', 1)]]
    assert daqTask.settleSpecs() == {}

    layout = daqTask.channelLayout(AO)
    assert layout.settleSpec is None  # outputs are settled before the run starts
    assert len(daqTask.settledData(AO)) == layout.numOutput
    assert len(daqTask.settledData(AI)) == 0
    instrumentUpdates(daqTask, parent.events)
    run(daqTask)

    # per chunk: every input accumulator, then one notification
    inputs = {('update', ch) for ch in (AI, AI2, DI)}
    nChunks = len(rec.snapshots)
    assert nChunks >= 2
    assert len(parent.events) == nChunks * 4
    for i in range(nChunks):
        chunk = parent.events[4 * i : 4 * i + 4]
        assert set(chunk[:3]) == inputs and chunk[3] == 'notify'
    assert parent.failures == []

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
        assert prev == len(finals[ch])  # the last chunk settles everything
    assert len(rec.snapshots[0][AO]) == layout.numOutput
    assert 0 < len(rec.snapshots[0][AI]) < daqTask.channelLayout(AI).numOutput


def test_channel_layout(daq):
    parent, daqTask, rec, chunkCalls = makeTasks(daq, interval=0.01, **DS10)
    daqTask.configure()
    ai, di, ao = (daqTask.channelLayout(ch) for ch in (AI, DI, 'ao0'))
    assert (ai.numOutput, ai.rate, ai.dtype) == (NPTS // 10, RATE / 10, np.float64)
    assert ai.settleSpec == SettleSpec(9 / RATE, "10x mean downsampling")
    assert (di.numOutput, di.dtype, di.settleSpec) == (NPTS // 10, np.uint32, SettleSpec(0.0))
    assert (ao.numOutput, ao.dtype, ao.settleSpec) == (NPTS // 10, np.float64, None)
    with pytest.raises(KeyError):
        daqTask.channelLayout('/Dev1/ai3')
    daqTask.stop(abort=True)


def test_no_update_interval_is_inert(daq):
    parent, daqTask, rec, chunkCalls = makeTasks(daq, interval=None, **DS10)
    daqTask.configure()
    daqTask.start()
    assert readerThreads() == []
    waitUntil(daqTask.isDone)
    daqTask.stop()
    assert chunkCalls == []
    assert parent.events == [] and rec.snapshots == []
    assert len(daqTask.settledData(AI)) == 0
    for ch in (AI, DI, AO):
        assertSameChannelResult(daqTask.getData(ch), expectedResult(daqTask, ch, 10))
    assert len(daqTask.settledData(AI)) == NPTS // 10


def test_chunk_spanning_the_record_disables_updates(daq):
    parent, daqTask, rec, chunkCalls = makeTasks(daq, interval=NPTS / RATE)
    daqTask.configure()
    assert chunkCalls == []
    specs = daqTask.settleSpecs()
    assert list(specs) == ['']
    assert specs[''] == SettleSpec(
        math.inf,
        f"update interval {NPTS / RATE:g} s needs {NPTS}-sample chunks; the record is only {NPTS} samples",
    )
    run(daqTask)
    assert parent.events == []
    assertSameChannelResult(daqTask.getData(AI), expectedResult(daqTask, AI))


def test_chunk_rounded_up_to_the_record_disables_updates(daq):
    """An interval just shorter than the record whose whole-bin chunk is not: the reason names the chunk."""
    parent, daqTask, rec, chunkCalls = makeTasks(daq, interval=0.19999, downsample=3)
    daqTask.configure()
    assert chunkCalls == []
    assert daqTask.settleSpecs() == {
        '': SettleSpec(
            math.inf,
            "update interval 0.19999 s needs 20001-sample chunks; the record is only 20000 samples",
        )
    }
    daqTask.stop(abort=True)


@pytest.mark.parametrize(
    "interval, ds, chunkSize",
    [(0.0105, 3, 1050), (0.0101, 3, 1011), (0.003, 10, 300), (0.00301, 10, 310)],
)
def test_chunk_size_is_a_whole_number_of_bins(daq, interval, ds, chunkSize):
    parent, daqTask, rec, chunkCalls = makeTasks(daq, interval=interval, downsample=ds)
    daqTask.configure()
    assert chunkCalls == [chunkSize]
    daqTask.stop(abort=True)


def fillRaw(daqTask):
    daqTask.st._allocateRaw()  # as start() does
    for ch in (AI, AI2):
        daqTask.st.rawChannelData(ch)[:] = aiWave(NPTS)
    daqTask.st.rawChannelData(DI)[:] = diWave(NPTS)


def test_failing_accumulator_is_reported_once_and_the_others_carry_on(daq):
    parent, daqTask, rec, chunkCalls = makeTasks(daq, interval=0.01)
    daqTask.configure()
    error = RuntimeError("accumulator failure")

    def badUpdate(raw, n):
        raise error

    daqTask._accumulators[AI].update = badUpdate
    fillRaw(daqTask)
    for n in range(1000, NPTS + 1, 1000):
        daqTask._onChunk(n)  # must not raise
    assert parent.failures == [(f"DAQ channel {AI}", error)]
    assert parent.events.count('notify') == 20
    assert len(daqTask.settledData(AI)) == 0
    assert len(daqTask.settledData(AI2)) == NPTS  # the others carry on
    daqTask.stop(abort=True)


@pytest.mark.parametrize("failAt", [1, 4, None], ids=['first', 'fourth', 'never'])
@pytest.mark.parametrize("cmd", [{}, {'downsample': 3}], ids=['plain', 'downsample3'])
def test_failed_partials_complete_from_the_raw_buffer(daq, cmd, failAt):
    """A channel whose update() raised gets the values a run without the failure gives, flagged partialsFailed."""
    parent, daqTask, rec, chunkCalls = makeTasks(daq, interval=0.01, **cmd)
    daqTask.configure()
    acc = daqTask._accumulators[AI]
    calls = []

    def flakyUpdate(raw, n, orig=acc.update):
        calls.append(n)
        if len(calls) == failAt:
            raise RuntimeError("transient accumulator failure")
        return orig(raw, n)

    acc.update = flakyUpdate
    run(daqTask)
    failed = failAt is not None
    assert len(calls) == (failAt if failed else len(rec.snapshots))
    for ch in (AI, AI2, DI):
        result = daqTask.getData(ch)
        expected = expectedResult(daqTask, ch, cmd.get('downsample', 1))
        flagged = failed and ch == AI
        assert result['info'].pop('partialsFailed', False) is flagged
        assertSameChannelResult(result, expected)
        for snap in rec.snapshots:
            assert np.array_equal(snap[ch], result['data'][: len(snap[ch])])
    assert [source for source, exc in parent.failures] == ([f"DAQ channel {AI}"] if failed else [])


def test_read_error_is_reported_and_the_final_read_completes(daq):
    parent, daqTask, rec, chunkCalls = makeTasks(daq, interval=0.01)
    daqTask.configure()
    mockTask = daqTask.st.tasks[('Dev1', 'di')]
    reads = []

    def readInto(out, offset, timeout, orig=mockTask.readInto):
        reads.append(offset)
        if len(reads) == 2:
            raise RuntimeError("DAQmx read failed")
        orig(out, offset, timeout)

    mockTask.readInto = readInto
    run(daqTask)
    assert [(source, str(exc)) for source, exc in parent.failures] == [
        ("DAQ 'DAQ' chunked reads", "DAQmx read failed")
    ]
    assert len(rec.snapshots) == 1
    for ch in (AI, DI):
        assertSameChannelResult(daqTask.getData(ch), expectedResult(daqTask, ch))


def test_output_channels_of_mixed_dtypes_settle_as_their_final_values(daq):
    """Two AO waveforms of different dtypes: each channel's settled data is getData()'s, and getData() succeeds."""
    waves = {
        AO: lambda n: (np.arange(n) % 7).astype(np.int16),
        AO2: lambda n: np.linspace(-12, 3, n, dtype=np.float32),
    }
    parent, daqTask, rec, chunkCalls = makeTasks(
        daq, interval=0.01, recCmd={'waves': waves}, downsample=4
    )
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
    task.addPartialResultHandler(lambda result: payloads.append(dict(result)))
    task.execute(block=False)
    waitUntil(task.isDone)
    result = task.getResult()

    assert len(payloads) >= 2
    assert all(set(p) == {'protocol', 'Recorder'} for p in payloads)
    settled = [p['Recorder'].settlement()[AI] for p in payloads]
    assert settled == sorted(settled) and any(0 < s < NPTS // 10 for s in settled)
    for prev, p in zip(payloads, payloads[1:]):  # each emission settles more of some channel
        assert p['Recorder'].settlement() != prev['Recorder'].settlement()
    assert result['DAQ'] is None and result['Recorder'] is None
    assertSameChannelResult(
        task.tasks['DAQ'].getData(AI), expectedResult(task.tasks['DAQ'], AI, 10)
    )
    assert task.partialResultErrors == []
    assert readerThreads() == []
