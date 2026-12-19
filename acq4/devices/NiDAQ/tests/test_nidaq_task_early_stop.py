"""NiDAQ.Task.stopEarly() and truncated DaqChannelAccumulator.settleAndFill(), on the mock driver."""

import time

import numpy as np
import pytest

from acq4.devices.NiDAQ.accumulator import DaqChannelAccumulator
from acq4.devices.NiDAQ.tests.test_nidaq_task_partial import (
    AI,
    AI2,
    AO,
    DI,
    NPTS,
    RATE,
    expectedResult,
    makeTasks,
    settledAfterReading,
)
from acq4.devices.NiDAQ.tests.test_nidaq_task_partial import daq  # noqa: F401  (pytest fixture)
from acq4.tests.task_fakes import waitUntil
from acq4.util import ptime


@pytest.mark.parametrize(
    "cmd", [{}, {'downsample': 3}, {'downsample': 10}], ids=['plain', 'ds3', 'ds10']
)
def test_stop_early_truncates_every_channel_and_keeps_settled_values(daq, cmd):
    daqTask, rec = makeTasks(daq, **cmd)
    ds = cmd.get('downsample', 1)
    daqTask.configure()
    daqTask.start()
    waitUntil(lambda: settledAfterReading(daqTask, AI) > 0)
    rec.snapshot()
    time.sleep(0.02)
    rec.snapshot()
    info = daqTask.stopEarly()
    assert daqTask.isDone()
    daqTask.stop()
    n = info['numPtsAcquired']
    assert 0 < n < NPTS and n % ds == 0
    assert daqTask.st.startTime < info['stopTime'] <= ptime.time()

    for ch in (AI, AI2, DI, AO):
        result = daqTask.getData(ch)
        expected = expectedResult(daqTask, ch, ds)['data'][: n // ds]
        assert np.array_equal(result['data'], expected), ch
        info = result['info']
        assert info['numPts'] == n // ds and info['stoppedEarly'] is True
        assert info['numPtsAcquired'] == n and info['numPtsRequested'] == NPTS
        assert np.array_equal(daqTask.settledData(ch), result['data'])
        for snap in rec.snapshots:
            k = min(len(snap[ch]), n // ds)
            if ch != AO:  # outputs were settled whole before the run; inputs only up to the stop
                assert len(snap[ch]) <= n // ds
            assert np.array_equal(snap[ch][:k], result['data'][:k]), ch


def test_stop_early_after_completion_returns_none(daq):
    daqTask, rec = makeTasks(daq)
    daqTask.configure()
    daqTask.start()
    waitUntil(daqTask.isDone)
    assert daqTask.stopEarly() is None
    daqTask.stop()
    result = daqTask.getData(AI)
    assert result['data'].shape == (NPTS,) and 'stoppedEarly' not in result['info']


@pytest.mark.parametrize(
    "typ, ds, n, nOut",
    [('ai', 1, 37, 37), ('ai', 4, 37, 9), ('di', 4, 37, 10), ('ao', 4, 37, 9), ('do', 1, 0, 0)],
)
def test_accumulator_settleAndFill_truncated(typ, ds, n, nOut):
    nPts = 100
    acc = DaqChannelAccumulator('/Dev1/x0', typ, {'rate': RATE, 'numPts': nPts, 'downsample': ds})
    dtype = np.uint32 if typ[0] == 'd' else np.float64
    raw = (np.arange(nPts) % 7).astype(dtype)
    if typ in ('ao', 'do'):
        acc.setOutputWaveform(raw)
    else:
        acc.update(raw, (n // 8) * 8)  # a poll before the stop
    settled = acc.output[: acc.nSettled].copy()
    res = acc.settleAndFill(
        {'data': raw[:n], 'info': {'rate': RATE, 'numPts': n, 'stoppedEarly': True}}
    )
    assert res['data'].shape == (nOut,) and res['info']['numPts'] == nOut
    assert acc.nSettled == nOut
    k = min(len(settled), nOut)
    assert np.array_equal(res['data'][:k], settled[:k])
