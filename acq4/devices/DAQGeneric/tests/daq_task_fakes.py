"""Shared fakes and checks for DAQ device result tests: the mock NiDAQ, task runs, comparisons."""
import copy

import numpy as np

from acq4.Manager import Task as ManagerTask
from acq4.devices.NiDAQ.nidaq import NiDAQ, Task as NiDAQTask
from acq4.tests.task_fakes import readerThreads, waitUntil


class _WaveTask(NiDAQTask):
    def addChannel(self, channel, type, mode=None, **kwargs):
        if channel in self.dev.waves and 'mockFunc' not in kwargs:
            kwargs['mockFunc'] = self.dev.waves[channel]
        return NiDAQTask.addChannel(self, channel, type, mode, **kwargs)


class WaveDAQ(NiDAQ):
    """Mock-driver NiDAQ that gives input channels in *waves* ({channel: fn(nPts, rate)}) their data."""

    def __init__(self, dm, name='DAQ', waves=None):
        NiDAQ.__init__(self, dm, {'mock': True}, name)
        self.waves = dict(waves or {})

    def createTask(self, cmd, parentTask):
        return _WaveTask(self, cmd, parentTask)


class PartialRecorder:
    """Partial-result handler that snapshots one device's result: settled prefixes, settlement, axes."""

    def __init__(self, devName):
        self.devName = devName
        self.calls = []

    def __call__(self, payload):
        res = payload[self.devName]
        data = res.asarray()
        settled = res.settlement()
        names = [c['name'] for c in res._info[0]['cols']]
        self.calls.append({
            'obj': res,
            'keys': set(payload),
            'settled': settled,
            'complete': res.isComplete(),
            'nTime': len(res.xvals('Time')),
            'prefix': {name: data[i, :settled[name]].copy() for i, name in enumerate(names)},
        })


def runTask(dm, command, handler=None):
    """Execute *command* through a real Manager.Task; return (task, result dict)."""
    task = ManagerTask(dm, command)
    if handler is not None:
        task.addPartialResultHandler(handler)
    task.execute(block=False)
    waitUntil(task.isDone)
    result = task.getResult()
    waitUntil(lambda: readerThreads() == [])
    return task, result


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
    assert final.isComplete()
    assert final.settlement() == dict.fromkeys(names, n)


def stripValidSamples(info):
    """Return a deep copy of MetaArray *info* without info[-1]['DAQ'][ch]['validSamples']."""
    info = copy.deepcopy(info)
    for state in info[-1].get('DAQ', {}).values():
        state.pop('validSamples', None)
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


def assertSameResult(new, old, buffered):
    """Assert *new* equals the legacy MetaArray *old*, plus validSamples for each *buffered* channel."""
    assert type(old).__name__ == 'MetaArray'
    newArr, oldArr = new.asarray(), old.asarray()
    assert newArr.dtype == oldArr.dtype and newArr.shape == oldArr.shape
    np.testing.assert_array_equal(newArr, oldArr)
    daq = new._info[-1]['DAQ']
    for ch in buffered:
        assert daq[ch]['validSamples'] == newArr.shape[1]
        assert isinstance(daq[ch]['validSamples'], int)
    for ch in daq:
        if ch not in buffered:
            assert 'validSamples' not in daq[ch]
    assertSameValue(stripValidSamples(new._info), old._info)


def assertSameChannelResult(new, old):
    """Assert NiDAQ.Task.getData() result *new* equals the legacy result *old*, types included."""
    assert set(new) == {'data', 'info'}
    assert new['data'].dtype == old['data'].dtype
    assert new['data'].shape == old['data'].shape
    assert np.array_equal(new['data'], old['data'])
    assert list(new['info'].items()) == list(old['info'].items())
    assert type(new['info']) is type(old['info'])
