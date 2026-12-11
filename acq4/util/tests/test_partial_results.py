import dataclasses
import math
import threading
import time

import numpy as np
import pytest
from MetaArray import MetaArray

import acq4.util.DataManager as DataManager
from acq4.tests.task_fakes import Snapshot, emitterThreads, waitUntil
from acq4.util.partial_results import (
    EMITTER_THREAD_PREFIX,
    PartialRun,
    SettleSpec,
    SettlementMixin,
    TaskResultArray,
)


def _info():
    return [
        {'name': 'Channel', 'cols': [{'name': 'primary', 'units': 'V'}, {'name': 'command', 'units': 'A'}]},
        {'name': 'Time', 'units': 's', 'values': np.arange(6) * 1e-3},
        {'DAQ': {'primary': {'validSamples': 6}}, 'startTime': 12.5},
    ]


def _assertInfoEqual(a, b):
    if isinstance(a, dict):
        assert isinstance(b, dict) and a.keys() == b.keys()
        for k in a:
            _assertInfoEqual(a[k], b[k])
    elif isinstance(a, (list, tuple)):
        assert len(a) == len(b)
        for x, y in zip(a, b):
            _assertInfoEqual(x, y)
    elif isinstance(a, np.ndarray):
        assert np.array_equal(a, b)
    else:
        assert a == b


# SettleSpec


def test_settle_spec_updates():
    assert SettleSpec(0.0).updates
    assert SettleSpec(0.0335, "10x mean downsampling").updates
    assert not SettleSpec(math.inf, "fixed frame count").updates


def test_settle_spec_fields():
    spec = SettleSpec(0.01)
    assert spec.reason == ''
    assert spec == SettleSpec(0.01, '')
    with pytest.raises(dataclasses.FrozenInstanceError):
        spec.delay = 1.0


@pytest.mark.parametrize('delay', [-1.0, math.nan])
def test_settle_spec_rejects_invalid_delay(delay):
    with pytest.raises(ValueError):
        SettleSpec(delay)


# SettlementMixin


class _Result(SettlementMixin):
    def __init__(self, settled=None, complete=False):
        self._initSettlement(settled, complete)


def test_settlement_defaults_to_nothing_settled():
    r = _Result()
    assert r.settlement() == {}
    assert not r.isComplete()


def test_settlement_is_a_snapshot():
    counts = {'primary': np.int64(250), 'command': 1000}
    r = _Result(counts)
    counts['primary'] = 999  # the producer's own counts move on
    s = r.settlement()
    assert s == {'primary': 250, 'command': 1000}
    assert type(s['primary']) is int
    s['primary'] = 1
    s['other'] = 1
    assert r.settlement() == {'primary': 250, 'command': 1000}


def test_is_complete():
    assert _Result({'frames': 3}, complete=True).isComplete()
    assert not _Result({'frames': 3}).isComplete()


# TaskResultArray


def test_task_result_array_constructs_like_metaarray():
    arr = np.arange(12, dtype=float).reshape(2, 6)
    t = TaskResultArray(arr, info=_info())
    m = MetaArray(arr, info=_info())
    assert isinstance(t, MetaArray)
    assert t.implements('MetaArray')
    assert t.asarray() is arr  # wraps without copying
    assert t.shape == m.shape and t.dtype == m.dtype
    _assertInfoEqual(t.infoCopy(), m.infoCopy())
    assert np.array_equal(t['primary'].asarray(), m['primary'].asarray())
    assert np.array_equal(t.xvals('Time'), m.xvals('Time'))
    assert t.settlement() == {}
    assert not t.isComplete()

    shaped = TaskResultArray((2, 3), dtype=np.float32)
    assert shaped.shape == (2, 3) and shaped.dtype == np.float32

    partial = TaskResultArray(arr, info=_info(), settled={'primary': 2, 'command': 6})
    assert partial.asarray() is arr and partial.settlement() == {'primary': 2, 'command': 6}
    assert not partial.isComplete()
    final = TaskResultArray(arr, info=_info(), settled={'primary': 6, 'command': 6}, complete=True)
    assert final.isComplete()
    wrapped = MetaArray(final)
    assert type(wrapped) is MetaArray and wrapped.asarray() is arr


def test_task_result_array_in_place_fill_is_visible():
    t = TaskResultArray(np.zeros((2, 6)), info=_info())
    t.asarray()[0, :3] = [1, 2, 3]
    t[1, 2] = 7
    assert list(t['primary'].asarray()[:3]) == [1, 2, 3]
    assert t[1, 2] == 7


@pytest.mark.parametrize('index', [
    0,
    'primary',
    slice(0, 1),
    (slice(None), slice(1, 4)),
    ('Time', slice(0, 3)),
])
def test_task_result_array_slices_are_plain_metaarray(index):
    t = TaskResultArray(np.ones((2, 6)), info=_info(), settled={'primary': 3})
    if isinstance(index, tuple) and isinstance(index[0], str):
        sub = t[index[0]:index[1]]
    else:
        sub = t[index]
    assert type(sub) is MetaArray
    assert not hasattr(sub, 'settlement')


def test_task_result_array_derived_objects_are_plain_metaarray():
    t = TaskResultArray(np.ones((2, 6)), info=_info())
    assert type(t.copy()) is MetaArray
    assert type(t * 2) is MetaArray
    assert type(abs(t)) is MetaArray


def test_task_result_array_storage_round_trip(tmp_path):
    arr = np.random.default_rng(0).normal(size=(2, 6))
    t = TaskResultArray(arr.copy(), info=_info(), settled={'primary': 6, 'command': 6}, complete=True)

    dh = DataManager.getDirHandle(str(tmp_path))
    fh = dh.writeFile(t, 'clamp1')
    plainFh = dh.writeFile(MetaArray(arr.copy(), info=_info()), 'plain')

    assert fh.shortName().lower() == 'clamp1.ma'
    assert fh.info()['__object_type__'] == plainFh.info()['__object_type__'] == 'MetaArray'

    readBack = fh.read()
    plainReadBack = plainFh.read()
    assert type(readBack) is MetaArray
    assert np.array_equal(readBack.asarray(), arr)
    assert readBack.dtype == arr.dtype
    _assertInfoEqual(readBack.infoCopy(), plainReadBack.infoCopy())
    _assertInfoEqual(readBack.infoCopy(), _info())


def test_task_result_array_row_is_a_plain_view_of_the_named_channel():
    data = np.arange(12.0).reshape(2, 6)
    arr = TaskResultArray(data, info=_info(), settled={'primary': 3})
    row = arr.row('command')
    assert type(row) is np.ndarray and np.shares_memory(row, data)
    np.testing.assert_array_equal(row, data[1])
    with pytest.raises(ValueError):
        arr.row('missing')


# PartialRun's thread


class _CountingDeviceTask:
    """A device task whose partial result settles one more value at each call."""

    def __init__(self):
        self.n = 0

    def partialResult(self):
        self.n += 1
        return Snapshot({'x': self.n})


def test_partial_run_stopped_by_its_own_handler_ends_its_thread():
    calls = []

    def handler(result):
        calls.append(threading.current_thread().name)
        run.stop(30.0)  # e.g. a handler stopping its task: returns without joining itself

    run = PartialRun({'A': _CountingDeviceTask()}, [handler])
    run.start(0.0, 30.0, f"{EMITTER_THREAD_PREFIX} (test)")
    run.notify()
    waitUntil(lambda: emitterThreads() == [])
    run.notify()
    run.stop(30.0)  # from another thread: the thread has exited, so this returns at once
    assert calls == [f"{EMITTER_THREAD_PREFIX} (test)"]


def test_partial_run_emits_on_its_timer():
    calls = []
    run = PartialRun({'A': _CountingDeviceTask()}, [calls.append])
    run.start(0.0, 0.01, EMITTER_THREAD_PREFIX)
    try:
        waitUntil(lambda: len(calls) >= 3)
    finally:
        run.stop(5.0)
    assert emitterThreads() == []
