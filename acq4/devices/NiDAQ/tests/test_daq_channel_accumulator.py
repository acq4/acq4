"""DaqChannelAccumulator and NiDAQ.Task.getData: settled values, and results' values and info."""

import types
from collections import OrderedDict

import numpy as np
import pytest

from acq4.devices.DAQGeneric.tests.daq_task_fakes import (
    assertSameChannelResult,
    channelInfo,
    downsampled,
)
from acq4.devices.NiDAQ.accumulator import DaqChannelAccumulator, checkCommand
from acq4.devices.NiDAQ.nidaq import Task as NiDAQTask

RATE = 20000.0
START = 12.5
CHAN = '/Dev1/ai3'


# ---- fakes ----


class _FakeSuperTask:
    """getResult(channel) like SuperTask's, over a (nPts, nChans) raw buffer (strided per channel if
    nChans > 1).
    """

    def __init__(self, typ, data, nChans=4):
        self.typ = typ
        self.numPts = len(data)
        self.index = nChans - 1
        self.raw = np.zeros((self.numPts, nChans), dtype=data.dtype)
        self.raw[:, self.index] = data
        self.channelInfo = {CHAN: {'task': ('Dev1', typ), 'index': self.index}}

    def absChanName(self, chan):
        return chan

    def addChannel(self, chan, typ, mode=None, **kwargs):
        assert (chan, typ) == (CHAN, self.typ)

    def rawChannelData(self, chan):
        """Return the channel's raw buffer, as SuperTask does."""
        return self.raw[:, self.index]

    def getResult(self, channel):
        """Return the channel's whole record and info, as SuperTask.getResult(channel) does."""
        return {
            'data': self.raw.T[self.channelInfo[channel]['index']],
            'info': OrderedDict(
                [('startTime', START), ('numPts', self.numPts), ('rate', RATE), ('type', self.typ)]
            ),
        }


class _FakeParent:
    """A parent task with no device tasks."""

    tasks = {}


def makeTask(cmd, typ, data, nChans=4):
    """A NiDAQ.Task over a fake SuperTask whose one channel CHAN, of type *typ*, holds *data*."""
    st = _FakeSuperTask(typ, data, nChans)
    dev = types.SimpleNamespace(
        n=types.SimpleNamespace(createSuperTask=lambda: st),
        config={},
        _defaultAIRange=[-10, 10],
        _defaultAORange=[-10, 10],
    )
    parent = _FakeParent()
    task = NiDAQTask(dev, cmd, parent)
    task._testParent = parent  # DeviceTask keeps only a weakref
    task.addChannel(CHAN, typ)
    if typ in ('ao', 'do'):
        task._accumulators[CHAN].setOutputWaveform(data)  # as configure() does
    return task


# ---- parameters ----

NO_FILTER = {
    'absent': {},
    'None': {'filterMethod': 'None', 'denoiseMethod': 'None'},  # as old saved protocols store it
}
TYPES = ['ai', 'di', 'ao', 'do']

# (nPts, downsample, analog result, digital result) for the analog signal 1, 2, ..., nPts and the
# digital signal 2**31 + (0, 1, ..., nPts - 1), given here as offsets from 2**31
VALUES = [
    (0, 1, [], []),
    (0, 2, [], []),
    (1, 1, [1.0], [0]),
    (1, 2, [], [0]),
    (4, 2, [1.5, 3.5], [0, 2]),
    (5, 1, [1.0, 2.0, 3.0, 4.0, 5.0], [0, 1, 2, 3, 4]),
    (5, 2, [1.5, 3.5], [0, 2, 4]),
    (5, 3, [2.0], [0, 3]),
    (5, 10, [], [0]),
    (11, 3, [2.0, 5.0, 8.0], [0, 3, 6, 9]),
    (10007, 10, np.arange(1000) * 10 + 5.5, np.arange(0, 10007, 10)),
]


def valuesId(p):
    """Return the test id of a VALUES entry."""
    return f"n{p[0]}-ds{p[1]}"


def makeCmd(ds, nPts, extra=None):
    """Return a DAQ task command for *nPts* samples at RATE, downsampled by *ds*, plus *extra*."""
    cmd = {'rate': RATE, 'numPts': nPts, **(extra or {})}
    if ds != 1:
        cmd['downsample'] = ds
    return cmd


def makeSignal(typ, n, seed=None):
    """ai/ao: random float64 with a DC offset; di/do: random uint32 port values."""
    rng = np.random.default_rng(n if seed is None else seed)
    if typ in ('ai', 'ao'):
        return rng.uniform(-3, 3) + rng.uniform(0.01, 10) * rng.standard_normal(n)
    return rng.integers(0, 2**32, n, dtype=np.uint32) * rng.integers(0, 2, n, dtype=np.uint32)


def schedules(nPts, ds, rng):
    """Chunk-end sample counts to feed update(): per sample, ds-unaligned, ds-aligned, large,
    irregular, none.
    """
    out = {'none': []}
    for name, chunk in [('one', 1), ('seven', 7), ('ds', ds), ('dsPlusOne', ds + 1), ('big', 4096)]:
        if chunk == 1 and nPts > 2000:
            continue
        out[name] = list(range(chunk, nPts, chunk)) + [nPts]
    ends = np.sort(rng.integers(0, nPts + 1, size=min(nPts, 40))) if nPts else []
    out['irregular'] = [int(n) for n in ends] + [nPts]
    out['partialOnly'] = [n for n in out['irregular'] if n < nPts]  # getData() does the rest
    return out


# ---- tests ----


@pytest.mark.parametrize("values", VALUES, ids=valuesId)
@pytest.mark.parametrize("typ", TYPES)
@pytest.mark.parametrize("filt", list(NO_FILTER))
def test_getData_values_and_info(filt, typ, values):
    nPts, ds, analog, digital = values
    cmd = makeCmd(ds, nPts, NO_FILTER[filt])
    if typ in ('ai', 'ao'):
        data = np.arange(1.0, nPts + 1)
        expectedData = np.array(analog, dtype=np.float64)
    else:
        data = np.arange(nPts, dtype=np.uint32) + np.uint32(2**31)
        expectedData = np.array(digital, dtype=np.uint32) + np.uint32(2**31)
    expected = {'data': expectedData, 'info': channelInfo(typ, len(expectedData), RATE, START, ds)}

    task = makeTask(cmd, typ, data)
    result = task.getData(CHAN)
    assertSameChannelResult(result, expected)
    acc = task._accumulators[CHAN]
    assert acc.nSettled == acc.numOutput == len(expectedData)

    again = task.getData(CHAN)  # repeat calls give the same result
    assertSameChannelResult(again, expected)


@pytest.mark.parametrize("nChans", [1, 4], ids=['contiguous', 'strided'])
@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("ds", [1, 2, 3, 8, 10, 37])
@pytest.mark.parametrize("typ", ['ai', 'di'])
def test_settled_values_are_final(typ, ds, seed, nChans):
    """For every chunk schedule: values never change once settled, and equal the downsampled signal
    exactly.
    """
    rng = np.random.default_rng(seed)
    nPts = int(rng.integers(0, 3000)) if seed else 1234
    data = makeSignal(typ, nPts, seed=seed)
    cmd = makeCmd(ds, nPts)
    expectedData = downsampled(typ, data, ds)
    expected = {'data': expectedData, 'info': channelInfo(typ, len(expectedData), RATE, START, ds)}

    for name, ends in schedules(nPts, ds, rng).items():
        task = makeTask(cmd, typ, data, nChans)
        acc = task._accumulators[CHAN]
        raw = task.st.rawChannelData(CHAN)
        published = []  # (start, values) of each newly settled run, copied as published
        prefixes = []
        for n in ends:
            prev = acc.nSettled
            acc.update(raw, n)
            assert acc.nSettled >= prev
            published.append((prev, acc.output[prev : acc.nSettled].copy()))
            prefixes.append(acc.output[: acc.nSettled].copy())
        if ends and ends[-1] == nPts:
            assert acc.nSettled == acc.numOutput

        result = task.getData(CHAN)
        assertSameChannelResult(result, expected)
        final = result['data']
        for start, values in published:
            assert np.array_equal(final[start : start + len(values)], values), name
        for prefix in prefixes:
            assert np.array_equal(final[: len(prefix)], prefix), name


@pytest.mark.parametrize(
    "cmd",
    [
        {'filterMethod': 'Bessel', 'besselCutoff': 1000.0, 'besselOrder': 4},
        {
            'filterMethod': 'Butterworth',
            'butterworthPassband': 1000.0,
            'butterworthStopband': 2000.0,
        },
        {'filterMethod': 'gaussian'},
        {'filterMethod': None},
        {'denoiseMethod': 'Pointwise', 'denoiseWidth': 2, 'denoiseThreshold': 4.0},
        {'filterMethod': 'None', 'denoiseMethod': 'median'},
    ],
    ids=['bessel', 'butterworth', 'unknownFilter', 'pyNone', 'pointwise', 'unknownDenoise'],
)
def test_filter_commands_raise(cmd):
    cmd = {'rate': RATE, 'numPts': 1000, **cmd}
    with pytest.raises(ValueError, match="filtering was removed"):
        checkCommand(cmd)
    with pytest.raises(ValueError, match="filtering was removed"):
        makeTask(cmd, 'ai', makeSignal('ai', 1000))


def test_non_integer_downsampling_raises():
    cmd = {'rate': RATE, 'numPts': 1000, 'downsample': 2.5}
    with pytest.raises(ValueError, match="whole number"):
        checkCommand(cmd)
    with pytest.raises(ValueError, match="whole number"):
        makeTask(cmd, 'ai', makeSignal('ai', 1000))
    acc = DaqChannelAccumulator(CHAN, 'ai', {**cmd, 'downsample': 4.0})
    assert acc.numOutput == 250


@pytest.mark.parametrize(
    "typ, ds, expected",
    [
        ('ao', 1, np.arange(1.0, 1002) ** 2),
        # means of (1, 4, 9), (16, 25, 36), ... (nonlinear, so mean != median); 1000², 1001² dropped
        ('ao', 3, (27 * np.arange(333.0) ** 2 + 36 * np.arange(333.0) + 14) / 3),
        ('do', 1, np.arange(1001, dtype=np.uint32)),
        ('do', 4, np.arange(0, 1001, 4, dtype=np.uint32)),
    ],
)
def test_output_waveform_settles_up_front(typ, ds, expected):
    nPts = 1001
    cmd = makeCmd(ds, nPts)
    wave = np.arange(1.0, nPts + 1) ** 2 if typ == 'ao' else np.arange(nPts, dtype=np.uint32)
    acc = DaqChannelAccumulator('/Dev1/ao0', typ, cmd)
    acc.setOutputWaveform(wave)
    assert acc.nSettled == acc.numOutput
    assert np.shares_memory(acc.output, wave) == (
        typ == 'do' or ds == 1
    )  # only mean-binning copies
    settled = acc.output.copy()

    task = makeTask(cmd, typ, wave)
    assert np.array_equal(settled, expected) and settled.dtype == expected.dtype
    acc.update(task.st.rawChannelData(CHAN), nPts)  # no-op for outputs
    assert np.array_equal(acc.output, settled)


@pytest.mark.parametrize("typ", ['ai', 'di'])
def test_input_without_downsampling_settles_into_the_raw_buffer(typ):
    """Without downsampling, settled values are the raw buffer itself, not a copy of it."""
    nPts = 1000
    task = makeTask(makeCmd(1, nPts), typ, makeSignal(typ, nPts))
    acc = task._accumulators[CHAN]
    raw = task.st.rawChannelData(CHAN)
    acc.update(raw, 300)
    assert np.shares_memory(task.settledData(CHAN), raw) and len(task.settledData(CHAN)) == 300
    assert np.shares_memory(task.getData(CHAN)['data'], raw)


@pytest.mark.parametrize('typ', ['ai', 'di'])
def test_settled_values_are_never_recomputed_from_the_raw_buffer(typ):
    """With downsampling, update() and getData() compute only bins not yet settled: garbage written
    over the raw samples behind settled bins changes none of the settled values."""
    nPts, ds = 1000, 4
    signal = makeSignal(typ, nPts)
    task = makeTask(makeCmd(ds, nPts), typ, signal)
    acc = task._accumulators[CHAN]
    raw = task.st.rawChannelData(CHAN)
    expected = downsampled(typ, signal, ds)
    for nRead in (101, 457, 802):
        acc.update(raw, nRead)
        raw[: acc.nSettled * ds] = raw.dtype.type(7)  # behind the settled bins only
    result = task.getData(CHAN)['data']
    np.testing.assert_array_equal(result, expected)
