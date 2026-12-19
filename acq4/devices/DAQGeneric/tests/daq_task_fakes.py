"""Shared fakes and checks for DAQ device result tests: mock NiDAQ, task runs, expected results."""

import copy
import json
from collections import OrderedDict

import numpy as np
from neuroanalysis.stimuli import Stimulus

from acq4.Manager import Task as ManagerTask
from acq4.devices.NiDAQ.nidaq import NiDAQ, Task as NiDAQTask
from acq4.tests.task_fakes import waitUntil


def aiWave(phase):
    """Return fn(n, rate): a 40 Hz sine at *phase* plus fixed pseudo-random noise, a mock analog
    input's data.
    """

    def fn(n, rate):
        t = np.arange(n) / rate
        return (
            -0.81
            + 0.5 * np.sin(2 * np.pi * 40 * t + phase)
            + 0.02 * np.random.default_rng(n).standard_normal(n)
        )

    return fn


def diWave(n, rate):
    """Return *n* digital input samples with line 1 toggling every 17 samples."""
    return ((np.arange(n) // 17) % 2) * 2


class _WaveTask(NiDAQTask):
    """NiDAQ task whose channels in its device's *waves* get those functions as mock data."""

    def addChannel(self, channel, type, mode=None, **kwargs):
        """Add *channel* as NiDAQTask does, with its wave as mockFunc unless the caller gave one."""
        if channel in self.dev.waves and 'mockFunc' not in kwargs:
            wave = self.dev.waves[channel]

            def mockFunc(nPts, rate, start, stop, clockStart):
                """Return samples *start*:*stop* of the channel's wave."""
                return wave(nPts, rate)[start:stop]

            kwargs['mockFunc'] = mockFunc
        return NiDAQTask.addChannel(self, channel, type, mode, **kwargs)


class WaveDAQ(NiDAQ):
    """Mock-driver NiDAQ that gives input channels in *waves* ({channel: fn(nPts, rate)}) their
    data.
    """

    def __init__(self, dm, name='DAQ', waves=None):
        NiDAQ.__init__(self, dm, {'mock': True}, name)
        self.waves = dict(waves or {})

    def createTask(self, cmd, parentTask):
        """Return a task whose input channels in *waves* get their wave as mock data."""
        return _WaveTask(self, cmd, parentTask)


class PartialRecorder:
    """Partial-result handler that snapshots one device's result: settled prefixes, settlement,
    axes.
    """

    def __init__(self, devName):
        self.devName = devName
        self.calls = []

    def __call__(self, payload, changed):
        """Record the device's partial result in *payload*, with copies of its settled prefixes."""
        res = payload[self.devName]
        data = res.asarray()
        settled = res.settlement.counts
        names = [c['name'] for c in res._info[0]['cols']]
        self.calls.append(
            {
                'obj': res,
                'keys': set(payload),
                'settled': settled,
                'complete': res.settlement.isComplete(),
                'nTime': len(res.xvals('Time')),
                'prefix': {name: data[i, : settled[name]].copy() for i, name in enumerate(names)},
            }
        )


def runTask(dm, command, handler=None):
    """Execute *command* through a real Manager.Task; return (task, result dict)."""
    task = ManagerTask(dm, command)
    if handler is not None:
        task.addPartialResultHandler(handler)
    task.execute(block=False)
    waitUntil(task.isDone)
    result = task.getResult()
    return task, result


def runTaskStoppedEarly(dm, command, recorder, minCalls=3):
    """Execute *command* through a real Manager.Task, and call stopEarly() from this thread once
    *recorder* has *minCalls* calls.

    Returns (task, stopEarly()'s return value, result dict).
    """
    task = ManagerTask(dm, command)
    task.addPartialResultHandler(recorder)
    task.execute(block=False)
    waitUntil(lambda: len(recorder.calls) >= minCalls)
    truncated = task.stopEarly()
    assert task.isDone()
    return task, truncated, task.getResult()


def checkTruncatedPartials(recorder, final, nPlanned, outputs=()):
    """Check *recorder*'s partials of an early-stopped run against the truncated *final* result.

    Partials were views of the planned *nPlanned*-sample buffer that *final* is the start of; their
    settled values equal the final ones wherever both exist; *outputs* were settled whole from the
    first.
    """
    assert recorder.calls
    data = final.asarray()
    names = [c['name'] for c in final._info[0]['cols']]
    m = data.shape[1]
    assert m < nPlanned
    for call in recorder.calls:
        assert call['nTime'] == nPlanned
        assert np.shares_memory(call['obj'].asarray(), data)
        for i, name in enumerate(names):
            s = call['settled'][name]
            if name in outputs:
                assert s == nPlanned
            k = min(s, m)
            assert np.array_equal(call['prefix'][name][:k], data[i, :k]), name
    assert final.settlement.isComplete()
    assert final.settlement.counts == dict.fromkeys(names, m)


def runDeviceCommand(dm, devName, devCmd, rate=10e3, nPts=1000):
    """Run *devCmd* for device *devName* alongside the DAQ through a real Manager.Task; return
    (task, result dict).
    """
    command = {'protocol': {'duration': nPts / rate}, 'DAQ': {'rate': rate, 'numPts': nPts}, devName: devCmd}
    return runTask(dm, command)


def addPulse(gen, amplitudes):
    """Add a Pulse to stim generator *gen*'s tree, its amplitude sequenced over the list *amplitudes*
    (the first is its default); return the pulse.
    """
    gen.stimParams.addNew('Pulse')
    pulse = gen.stimParams.children()[-1]
    pulse['amplitude'] = amplitudes[0]
    amp = pulse.param('amplitude')
    amp['sequence'] = 'list'
    amp['list'] = ', '.join(repr(a) for a in amplitudes)
    return pulse


def checkLegacyGeneratorRestore(gui, setGenState, prefix=''):
    """Check that task dock *gui* reports the sequence renames its restoreState() applies to a legacy
    generator state, and none when it doesn't rename.

    *setGenState(state, genState)* puts a generator state into the dock's saved *state*; *prefix* is
    how the dock prefixes its generator's sequence names.
    """
    legacyPulse = {
        'type': 'pulse',
        'start': {'sequence': 'off', 'value': 0.01},
        'length': {'sequence': 'list', 'list': '1*ms, 2*ms', 'value': 0.001},
    }
    base = gui.saveState()

    def restore(genState):
        state = copy.deepcopy(base)
        setGenState(state, genState)
        gui.restoreState(state)
        return gui.sequenceRenames(), list(gui.listSequence())

    # simple mode: the sequences come from the converted stimulus tree
    renames, seqs = restore({'advancedMode': False, 'stimuli': {'Pulse': dict(legacyPulse)}})
    assert renames == {f"{prefix}Pulse_length": f"{prefix}Pulse_duration"}
    assert seqs == [f"{prefix}Pulse_duration"]

    # no 'advancedMode' (saved before it existed): the saved function and params keep the legacy names
    renames, seqs = restore({
        'stimuli': {'Pulse': dict(legacyPulse)},
        'function': 'pulse(10*ms, Pulse_length, 1)',
        'params': {'Pulse_length': {'default': '1*ms', 'sequence': 'list', 'list': '1*ms, 2*ms'}},
    })
    assert renames == {}
    assert seqs == [f"{prefix}Pulse_length"]

    # a current-format state renames nothing
    gui.restoreState(gui.saveState())
    assert gui.sequenceRenames() == {}


def assertSavedStimulus(saved, stim):
    """Check that *saved*, a result's recorded stimulus, is a JSON-serialisable dict that loads back
    as *stim*.
    """
    assert isinstance(saved, dict)
    json.dumps(saved)
    assert Stimulus.load(saved) == stim


def checkPartials(recorder, final, outputs=()):
    """Check *recorder*'s partials against the *final* result.

    Every partial is full-length in time, with non-decreasing settlement whose values, as
    delivered and as kept until now, equal the final ones exactly; *outputs* are settled from
    the first. Partials wrap the final result's buffer rather than copies of it.
    """

    assert len(recorder.calls) >= 2
    data = final.asarray()
    names = [c['name'] for c in final._info[0]['cols']]
    n = data.shape[1]
    prev = dict.fromkeys(names, 0)
    for call in recorder.calls:
        assert call['nTime'] == n
        assert not call['complete']
        assert set(call['settled']) == set(names)
        for i, name in enumerate(names):
            s = call['settled'][name]
            assert prev[name] <= s <= n
            prev[name] = s
            if name in outputs:
                assert s == n
            assert np.array_equal(call['prefix'][name], data[i, :s]), name
            assert np.array_equal(call['obj'].asarray()[i, :s], data[i, :s]), name
        assert np.shares_memory(call['obj'].asarray(), data)
        # the Time axis is shared too: a copy per poll would cost the whole record (Q3)
        assert np.shares_memory(call['obj'].xvals('Time'), final.xvals('Time'))
    assert final.settlement.isComplete()
    assert final.settlement.counts == dict.fromkeys(names, n)


def downsampled(typ, data, ds):
    """*data* downsampled by *ds* as a DAQ channel of type *typ* is: the mean of each whole bin of
    *ds* samples for ai/ao (a trailing partial bin dropped), every *ds*-th sample for di/do.
    """
    if ds == 1:
        return data
    if typ in ('di', 'do'):
        return data[::ds]
    n = len(data) // ds
    return data[: n * ds].reshape(n, ds).mean(axis=1)


def channelInfo(typ, numPts, rate, startTime, ds=1, **extra):
    """The info of a NiDAQ.Task.getData() result for a channel recorded at *rate* and downsampled by
    *ds* to *numPts* samples, followed by *extra* (e.g. validSamples, holding) as DAQGeneric results
    add them.
    """
    info = OrderedDict(
        [('startTime', startTime), ('numPts', numPts), ('rate', rate / ds), ('type', typ)]
    )
    if ds > 1:
        info['downsampling'] = ds
        info['downsampleMethod'] = 'subsample' if typ in ('di', 'do') else 'mean'
    info.update(extra)
    return info


def assertSameValue(a, b, path='info'):
    """Assert *a* and *b* are equal and of the same type, recursing into dicts, lists and arrays."""
    assert type(a) is type(b), (path, type(a), type(b))
    if isinstance(a, np.ndarray):
        assert a.dtype == b.dtype and a.shape == b.shape, path
        np.testing.assert_array_equal(a, b, err_msg=path)
    elif isinstance(a, dict):
        assert list(a.keys()) == list(b.keys()), (path, list(a.keys()), list(b.keys()))
        for k in a:
            assertSameValue(a[k], b[k], f"{path}[{k!r}]")
    elif isinstance(a, (list, tuple)):
        assert len(a) == len(b), path
        for i, (x, y) in enumerate(zip(a, b)):
            assertSameValue(x, y, f"{path}[{i}]")
    elif callable(a):
        assert a is b, path
    elif isinstance(a, float) and np.isnan(a):
        assert np.isnan(b), path
    else:
        assert a == b, (path, a, b)


def assertResult(result, cols, data, period, last, dtype=np.float64):
    """Assert MetaArray *result* has Channel columns *cols* ({'name', 'units'} dicts) holding *data*
    (one row per column, of *dtype*), a Time axis in seconds stepping by *period*, and last info
    *last* (compared exactly, types included).
    """
    assert type(result).__name__ == 'MetaArray'
    arr = result.asarray()
    assert arr.dtype == dtype and arr.shape == (len(cols), data.shape[1])
    # Expected values are computed here in a different order than the device mapping, so they may
    # differ in the last bits; results are not required to be bit-identical to earlier versions.
    np.testing.assert_allclose(arr, data, rtol=1e-12, atol=0)
    assert len(result._info) == 3
    assert result._info[0] == {'name': 'Channel', 'cols': cols}
    timeAxis = dict(result._info[1])
    times = timeAxis.pop('values')
    assert timeAxis == {'name': 'Time', 'units': 's'}
    np.testing.assert_allclose(times, np.arange(data.shape[1]) * period, rtol=1e-12, atol=1e-15)
    assertSameValue(result._info[-1], last)


def assertSameChannelResult(new, expected):
    """Assert NiDAQ.Task.getData() result *new* equals the {'data', 'info'} dict *expected*, types
    included.
    """
    assert set(new) == {'data', 'info'}
    assert new['data'].dtype == expected['data'].dtype
    assert new['data'].shape == expected['data'].shape
    assert np.array_equal(new['data'], expected['data'])
    assert list(new['info'].items()) == list(expected['info'].items())
    assert type(new['info']) is type(expected['info'])
