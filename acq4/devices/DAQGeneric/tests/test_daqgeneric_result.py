"""DAQGenericTask results through a real Manager.Task and NiDAQ on the mock driver."""

import logging
import threading
from collections import OrderedDict

import numpy as np
import pytest

from MetaArray import MetaArray
from acq4.Manager import Task as ManagerTask
from acq4.devices.DAQGeneric import DAQGeneric
from acq4.devices.DAQGeneric.tests.daq_task_fakes import (
    WaveDAQ,
    PartialRecorder,
    assertResult,
    assertSameValue,
    channelInfo,
    checkPartials,
    downsampled,
    runTask,
)
from acq4.tests.task_fakes import FakeManager, emitterThreads, readerThreads, waitUntil
from acq4.devices.NiDAQ.accumulator import ChannelLayout
from acq4.devices.daq_result import ResultAccumulator, ResultColumn
from acq4.util.partial_results import SettleSpec, TaskResultArray

RATE = 100_000.0
NPTS = 18_000  # 0.18 s; divisible by every downsampling factor used here
INTERVAL = 0.02

AI0, AI1, DI, AO, DO = '/Dev1/ai0', '/Dev1/ai1', '/Dev1/port0/line1', '/Dev1/ao0', '/Dev1/port0/line2'

BESSEL = {'filterMethod': 'Bessel', 'besselCutoff': 2000.0, 'besselOrder': 4, 'besselBidirectional': True}
DENOISE = {'denoiseMethod': 'Pointwise', 'denoiseWidth': 1, 'denoiseThreshold': 3.0}

DAQ_VARIANTS = {
    'plain': {},
    'noneMethods': {'filterMethod': 'None', 'denoiseMethod': 'None'},
    'downsample3': {'downsample': 3},
    'downsample4': {'downsample': 4},
    'downsample10': {'downsample': 10},
}


def aiWave(phase):
    def fn(n, rate):
        t = np.arange(n) / rate
        return -0.81 + 0.5 * np.sin(2 * np.pi * 40 * t + phase) + 0.02 * np.random.default_rng(n).standard_normal(n)
    return fn


def diWave(n, rate):
    return ((np.arange(n) // 17) % 2) * 2


CHANNELS = {
    'In0': {'device': 'DAQ', 'channel': AI0, 'type': 'ai', 'units': 'A', 'scale': 2.5e-9, 'offset': 0.1},
    'In1': {'device': 'DAQ', 'channel': AI1, 'type': 'ai', 'units': 'V'},
    'Dig': {'device': 'DAQ', 'channel': DI, 'type': 'di'},
    'Out': {'device': 'DAQ', 'channel': AO, 'type': 'ao', 'units': 'V', 'scale': 0.5, 'offset': -0.2, 'holding': 0.1},
    'DOut': {'device': 'DAQ', 'channel': DO, 'type': 'do', 'holding': 0},
}


@pytest.fixture
def rig():
    dm = FakeManager()
    WaveDAQ(dm, waves={AI0: aiWave(0.0), AI1: aiWave(1.0), DI: diWave})
    gen = DAQGeneric(dm, {'channels': {k: dict(v) for k, v in CHANNELS.items()}}, 'Gen')
    return dm, gen


def genCommand(channels=('In0', 'In1', 'Dig', 'Out', 'DOut'), npts=NPTS):
    cmd = {}
    for ch in channels:
        if CHANNELS[ch]['type'] in ('ai', 'di'):
            cmd[ch] = {'record': True}
        elif CHANNELS[ch]['type'] == 'ao':
            cmd[ch] = {'command': np.linspace(-1.0, 1.0, npts), 'holding': 0.1}
        else:
            cmd[ch] = {'command': ((np.arange(npts) // 100) % 2).astype(float)}
    return cmd


def taskCommand(daqCmd=None, interval=None, channels=('In0', 'In1', 'Dig', 'Out', 'DOut'), npts=NPTS):
    protocol = {'duration': npts / RATE}
    if interval is not None:
        protocol['updateInterval'] = interval
    return {
        'protocol': protocol,
        'DAQ': {'rate': RATE, 'numPts': npts, **(daqCmd or {})},
        'Gen': genCommand(channels, npts),
    }


def expectedRow(ch, ds, npts):
    """Column *ch* of a result: its DAQ-side signal downsampled by *ds*, then mapped from DAQ units as
    (x + offset) * scale; an output's DAQ-side signal is its command mapped as c * scale - offset, and
    a digital output's 1 is written as a port sample with every line high (0xFFFFFFFF)."""
    command = genCommand((ch,), npts)[ch].get('command')
    rows = {
        'In0': lambda: (downsampled('ai', aiWave(0.0)(npts, RATE), ds) + 0.1) * 2.5e-9,
        'In1': lambda: downsampled('ai', aiWave(1.0)(npts, RATE), ds),
        'Dig': lambda: downsampled('di', diWave(npts, RATE), ds),
        'Out': lambda: (downsampled('ao', command * 0.5 + 0.2, ds) - 0.2) * 0.5,
        'DOut': lambda: downsampled('do', command, ds) * 0xFFFFFFFF,
    }
    return rows[ch]()


def assertGenResult(
    result,
    devTask,
    channels,
    ds=1,
    npts=NPTS,
    config=tuple(CHANNELS),
    order=None,
    dtype=np.float64,
    extra=None,
    stored=False,
):
    """Assert *result* is *devTask*'s result for a genCommand(*channels*) run downsampled by *ds*, on a
    device with *config* channels; its columns are *order* (default *channels*), of *dtype*. *extra* adds
    {channel: {key: value}} to the channels' DAQ info; a *stored* result, read back from a file, has its
    dicts as dict with sorted keys and its numbers and bools as numpy scalars."""
    n = npts // ds
    order = channels if order is None else order
    cols = [{'name': ch, 'units': CHANNELS[ch].get('units')} for ch in order]
    data = np.array([expectedRow(ch, ds, npts) for ch in order])
    daq = OrderedDict()
    for ch in config:
        typ = CHANNELS[ch]['type']
        if ch in channels:
            startTime = devTask.daqTasks[ch].st.startTime
            extraInfo = (extra or {}).get(ch, {})
            daq[ch] = channelInfo(typ, n, RATE, startTime, ds, **extraInfo, validSamples=n)
        else:
            daq[ch] = {}
        if typ in ('ao', 'do'):
            daq[ch]['holding'] = CHANNELS[ch]['holding']
    command = genCommand(channels, npts)
    protocol = {ch: {k: v for k, v in command[ch].items() if k != 'command'} for ch in channels}
    last = {'DAQ': daq, 'Protocol': protocol}
    if stored:
        last = asStored(last)
    assertResult(result, cols, data, ds / RATE, last, dtype)


def asStored(obj):
    """*obj* as a MetaArray file reads it back: dicts, nested too, as dict with sorted keys; numbers and
    bools as numpy scalars."""
    if isinstance(obj, dict):
        return {k: asStored(obj[k]) for k in sorted(obj)}
    if isinstance(obj, (bool, int, float)):
        return np.array(obj)[()]
    return obj


@pytest.mark.parametrize('variant', list(DAQ_VARIANTS))
def test_partials_are_settled_prefixes_of_the_expected_final_result(rig, variant):
    dm, gen = rig
    rec = PartialRecorder('Gen')
    task, result = runTask(dm, taskCommand(DAQ_VARIANTS[variant], interval=INTERVAL), rec)
    genTask = task.tasks['Gen']
    final = result['Gen']

    assert isinstance(final, TaskResultArray)
    assert task.partialResultErrors == []
    checkPartials(rec, final, outputs=('Out', 'DOut'))
    assert all(call['keys'] == {'protocol', 'Gen'} for call in rec.calls)

    specs = genTask.settleSpecs()
    assert set(specs) == {'In0', 'In1', 'Dig'}
    assert all(spec.updates for spec in specs.values())
    assert any(0 < call['settled']['In0'] < final.shape[1] for call in rec.calls)

    ds = DAQ_VARIANTS[variant].get('downsample', 1)
    assertGenResult(final, genTask, tuple(CHANNELS), ds)

    again = genTask.getResult()  # equal, with info of its own
    np.testing.assert_array_equal(again.asarray(), final.asarray())
    again._info[0]['cols'].append({'name': 'extra'})
    again._info[-1]['extra'] = True
    assert len(final._info[0]['cols']) == 5 and 'extra' not in final._info[-1]


@pytest.mark.parametrize('variant', ['plain', 'downsample3', 'downsample10'])
def test_no_update_interval_is_inert_and_gives_the_expected_result(rig, variant):
    dm, gen = rig
    rec = PartialRecorder('Gen')
    task, result = runTask(dm, taskCommand(DAQ_VARIANTS[variant]), rec)
    genTask = task.tasks['Gen']
    final = result['Gen']
    assert rec.calls == []
    assert isinstance(final, TaskResultArray) and final.isComplete()
    assert final.settlement() == dict.fromkeys(['In0', 'In1', 'Dig', 'Out', 'DOut'], final.shape[1])
    assert rec.calls == [] and emitterThreads() == []
    ds = DAQ_VARIANTS[variant].get('downsample', 1)
    assertGenResult(final, genTask, tuple(CHANNELS), ds)


@pytest.mark.parametrize('channels', [('In0',), ('Out',), ('Dig', 'DOut'), ('In1', 'Out')])
def test_channel_subsets(rig, channels):
    dm, gen = rig
    rec = PartialRecorder('Gen')
    task, result = runTask(dm, taskCommand(interval=INTERVAL, channels=channels), rec)
    genTask = task.tasks['Gen']
    final = result['Gen']
    inputs = [ch for ch in channels if CHANNELS[ch]['type'] in ('ai', 'di')]
    if inputs:
        checkPartials(rec, final, outputs=[ch for ch in channels if ch not in inputs])
    assert set(genTask.settleSpecs()) == set(inputs)
    dtype = (
        np.uint32 if channels == ('Dig', 'DOut') else np.float64
    )  # digital columns alone stay uint32
    assertGenResult(final, genTask, channels, dtype=dtype)


def test_no_buffered_channels_returns_none(rig):
    dm, gen = rig
    DAQGeneric(dm, {'channels': {'P': dict(CHANNELS['In1'])}}, 'Probe')
    command = taskCommand(interval=INTERVAL, channels=())
    command['Gen'] = {'In0': {'record': False}, 'Out': {'holding': 0.3}}
    command['Probe'] = {'P': {'record': True}}
    rec = PartialRecorder('Probe')
    task, result = runTask(dm, command, rec)
    genTask = task.tasks['Gen']
    assert result['Gen'] is None
    assert genTask.partialResult() is None
    assert genTask.settleSpecs() == {}
    assert all('Gen' not in call['keys'] for call in rec.calls)
    assert len(rec.calls) >= 2


def test_mismatched_lengths_fail_execute_with_partials_and_the_result_without(rig, caplog):
    """ai is mean-downsampled to floor(n/3) samples but di is subsampled to ceil(n/3): getResult() raises.

    With partial results, the settle specs collected at execute() raise before the recording starts.
    """
    dm, gen = rig
    command = taskCommand(
        {'downsample': 3}, interval=INTERVAL, channels=('In0', 'Dig'), npts=NPTS + 1
    )
    task = ManagerTask(dm, command)
    with caplog.at_level(logging.ERROR, logger='acq4'):
        with pytest.raises(ValueError, match='different lengths'):
            task.execute(block=False)
    assert [r.getMessage() for r in caplog.records] == [
        "==========  Error in task execution:  =============="
    ]
    assert readerThreads() == [] and emitterThreads() == []
    caplog.clear()

    del command['protocol']['updateInterval']
    with caplog.at_level(logging.ERROR, logger='acq4'):
        task, result = runTask(dm, command)
    genTask = task.tasks['Gen']
    assert result['Gen'] is None  # Manager.Task logged the error
    assert [r.getMessage() for r in caplog.records] == [
        "Error getting result for task Gen (will set result=None for this task)"
    ]
    with pytest.raises(ValueError, match='different lengths'):
        genTask.getResult()


def test_channels_on_two_daqs(rig):
    """One device's channels split over two DAQ devices, each with its own chunk reader."""
    dm, gen = rig
    WaveDAQ(dm, name='DAQ2', waves={AI1: aiWave(1.0)})
    channels = {
        'In0': dict(CHANNELS['In0']),
        'In1': dict(CHANNELS['In1'], device='DAQ2'),
        'Out': dict(CHANNELS['Out']),
    }
    DAQGeneric(dm, {'channels': channels}, 'Split')
    command = taskCommand({'downsample': 3}, interval=INTERVAL, channels=())
    del command['Gen']
    command['DAQ2'] = dict(command['DAQ'])
    command['Split'] = genCommand(('In0', 'In1', 'Out'))
    rec = PartialRecorder('Split')
    task, result = runTask(dm, command, rec)
    final = result['Split']
    splitTask = task.tasks['Split']

    assert {ch: t.devName() for ch, t in splitTask.daqTasks.items()} == {'In0': 'DAQ', 'In1': 'DAQ2', 'Out': 'DAQ'}
    assert task.partialResultErrors == []
    checkPartials(rec, final, outputs=('Out',))
    for ch in ('In0', 'In1'):
        assert any(0 < call['settled'][ch] < final.shape[1] for call in rec.calls), ch
    config = ('In0', 'In1', 'Out')
    order = ('In0', 'Out', 'In1')  # columns grouped by DAQ device
    kw = dict(config=config, order=order)
    assertGenResult(final, splitTask, config, 3, **kw)


def test_get_result_leaves_the_command_intact(rig):
    """The result's 'Protocol' info omits waveforms without removing them from the task's command."""
    dm, gen = rig
    command = taskCommand(interval=INTERVAL, channels=('In0', 'Out'))
    wave = command['Gen']['Out']['command']
    results = []
    for _ in range(2):  # a second task from the same command
        task, result = runTask(dm, command)
        task.tasks['Gen'].getResult()  # as storeResult() does
        results.append(result['Gen'])
        assert command['Gen']['Out']['command'] is wave
    first, second = results
    assert 'command' not in first._info[-1]['Protocol']['Out']
    assert first.listColumns('Channel') == second.listColumns('Channel') == ['In0', 'Out']
    np.testing.assert_array_equal(second['Out'].asarray(), first['Out'].asarray())


def test_failed_partials_are_flagged_and_final_is_complete(rig):
    dm, gen = rig
    rec = PartialRecorder('Gen')
    task = ManagerTask(dm, taskCommand({'downsample': 3}, interval=INTERVAL, channels=('In0', 'In1', 'Out')))
    task.addPartialResultHandler(rec)
    daqTask = task.tasks['DAQ']
    calls = []
    origAddChannel = daqTask.addChannel

    def addChannel(channel, *args, **kwargs):
        origAddChannel(channel, *args, **kwargs)
        acc = daqTask._accumulators[daqTask.st.absChanName(channel)]
        if acc.channel == AI1:
            def flakyUpdate(raw, n, orig=acc.update):
                calls.append(n)
                if len(calls) == 3:
                    raise RuntimeError("transient accumulator failure")
                return orig(raw, n)
            acc.update = flakyUpdate

    daqTask.addChannel = addChannel
    task.execute(block=False)
    waitUntil(task.isDone)
    final = task.getResult()['Gen']
    waitUntil(lambda: readerThreads() == [])
    genTask = task.tasks['Gen']

    assert (
        len(calls) == 4 and calls[-1] == NPTS
    )  # three chunks, then getData() completing the channel
    daq = final._info[-1]['DAQ']
    assert daq['In1']['partialsFailed'] is True
    assert 'partialsFailed' not in daq['In0'] and 'partialsFailed' not in daq['Out']
    assert len(task.partialResultErrors) == 1 and AI1 in task.partialResultErrors[0]
    assert max(c['settled']['In1'] for c in rec.calls) < max(c['settled']['In0'] for c in rec.calls)
    checkPartials(rec, final, outputs=('Out',))
    flagged = {'In1': {'partialsFailed': True}}
    channels = ('In0', 'In1', 'Out')
    assertGenResult(final, genTask, channels, 3, extra=flagged)
    unfailed = runTask(dm, taskCommand({'downsample': 3}, interval=INTERVAL, channels=('In0', 'In1', 'Out')))[1]
    np.testing.assert_array_equal(final.asarray(), unfailed['Gen'].asarray())


def test_store_result_writes_the_final_result(rig, tmp_path):
    from acq4.util import DataManager
    dm, gen = rig
    task, result = runTask(dm, taskCommand({'downsample': 3}, interval=INTERVAL, channels=('In0', 'Out')))
    genTask = task.tasks['Gen']
    final = result['Gen']

    written = []

    class _Dir:
        def writeFile(self, obj, name):
            written.append((obj, name))

    genTask.storeResult(_Dir())
    ((obj, name),) = written
    assert name == 'Gen'
    np.testing.assert_array_equal(obj.asarray(), final.asarray())
    assertSameValue(obj.infoCopy(), final.infoCopy())

    dh = DataManager.getDirHandle(str(tmp_path))
    dh.writeFile(final, 'Gen')
    stored = MetaArray(file=str(tmp_path / 'Gen.ma'))
    assertGenResult(stored, genTask, ('In0', 'Out'), 3, stored=True)


def test_settle_specs_are_known_once_executed(rig):
    dm, gen = rig
    task = ManagerTask(dm, taskCommand({'downsample': 10}, interval=INTERVAL))
    task.execute(block=False)
    try:
        specs = task.settleSpecs()['Gen']
    finally:
        task.stop(abort=True)
    assert set(specs) == {'In0', 'In1', 'Dig'}
    assert specs['In0'].delay == specs['In1'].delay == 9 / RATE and specs['Dig'].delay == 0
    assert task.tasks['Gen'].settleSpecs() == specs
    waitUntil(lambda: readerThreads() == [])


@pytest.mark.parametrize('daqCmd', [BESSEL, DENOISE], ids=['bessel', 'denoise'])
def test_filter_commands_are_refused(rig, daqCmd):
    dm, gen = rig
    with pytest.raises(ValueError, match="filtering was removed"):
        ManagerTask(dm, taskCommand(daqCmd, interval=INTERVAL))


class _TelegraphUnitsGeneric(DAQGeneric):
    """DAQGeneric whose getChanUnits() stands in for a hardware read; records the calling threads."""

    def __init__(self, *args, **kwargs):
        self.unitThreads = []
        DAQGeneric.__init__(self, *args, **kwargs)

    def getChanUnits(self, ch):
        self.unitThreads.append(threading.current_thread())
        return 'A' if ch == 'In0' else DAQGeneric.getChanUnits(self, ch)


def test_device_units_are_only_read_on_the_task_thread():
    dm = FakeManager()
    WaveDAQ(dm, waves={AI0: aiWave(0.0)})
    gen = _TelegraphUnitsGeneric(dm, {'channels': {'In0': dict(CHANNELS['In0'], units=None)}}, 'Gen')
    rec = PartialRecorder('Gen')
    task, result = runTask(dm, taskCommand(interval=INTERVAL, channels=('In0',)), rec)
    final = result['Gen']
    checkPartials(rec, final)
    assert gen.unitThreads and set(gen.unitThreads) == {threading.current_thread()}
    assert final._info[0]['cols'] == [{'name': 'In0', 'units': 'A'}]
    assert all(call['obj']._info[0]['cols'] == final._info[0]['cols'] for call in rec.calls)
    assertGenResult(final, task.tasks['Gen'], ('In0',), config=('In0',))


# ---- ResultAccumulator over a fake DAQ task ----------------------------------------------------


class _FakeDaqTask:
    """Columns of *n* samples settled as far as *settled* says; getData() settles them all unless *finalizes* is False."""

    def __init__(self, n, finalizes=True):
        self.data = np.arange(float(n))
        self.n = n
        self.settled = 0
        self.finalizes = finalizes
        self.blockSettledData = None  # (entered, release) events: settledData() waits on release

    def channelLayout(self, channel):
        return ChannelLayout(self.n, RATE, np.dtype(np.float64), SettleSpec(0.0))

    def settledData(self, channel):
        if self.blockSettledData is not None:
            entered, release = self.blockSettledData
            entered.set()
            assert release.wait(5)
        return self.data[: self.settled]

    def getData(self, channel):
        if self.finalizes:
            self.settled = self.n
        return {'data': self.data, 'info': {}}


def _accumulator(daqTask, names=('a', 'b')):
    columns = lambda: [ResultColumn(name, 'V', daqTask, name, lambda x: x * 2) for name in names]
    return ResultAccumulator(columns, lambda infos: {})


def test_get_result_waits_for_a_partial_result_in_progress():
    """A partial result still running when getResult() is called (an emitter stop() stopped waiting for) completes first."""
    daqTask = _FakeDaqTask(100)
    acc = _accumulator(daqTask)
    acc.settleSpecs()
    daqTask.settled = 40
    entered, release = threading.Event(), threading.Event()
    daqTask.blockSettledData = (entered, release)
    partials = []
    emitter = threading.Thread(target=lambda: partials.append(acc.partialResult()), daemon=True)
    emitter.start()
    assert entered.wait(5)
    daqTask.blockSettledData = None
    results = []
    getter = threading.Thread(target=lambda: results.append(acc.getResult()), daemon=True)
    getter.start()
    getter.join(0.1)
    assert getter.is_alive()  # waits for the partial result...
    release.set()
    emitter.join(5)
    getter.join(5)
    (partial,), (final,) = partials, results
    assert partial.settlement() == {'a': 40, 'b': 40}
    np.testing.assert_array_equal(final.asarray(), np.tile(daqTask.data * 2, (2, 1)))
    assert final.isComplete() and final.settlement() == {'a': 100, 'b': 100}


def test_get_result_raises_if_get_data_does_not_settle_every_column():
    daqTask = _FakeDaqTask(100, finalizes=False)
    daqTask.settled = 60
    acc = _accumulator(daqTask, names=('a',))
    with pytest.raises(RuntimeError, match="column 'a'.*60 of 100"):
        acc.getResult()
