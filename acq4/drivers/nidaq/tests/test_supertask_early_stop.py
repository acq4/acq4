"""SuperTask.stopEarly(), driven through the mock NI-DAQ driver."""

import time

import numpy as np

from acq4.drivers.nidaq.mock import MockNIDAQ
from acq4.drivers.nidaq.tests.test_supertask_reads import (
    AI_CHANS,
    AI_KEY,
    AO_CHAN,
    AO_KEY,
    DI_CHANS,
    DI_KEY,
    RATE,
    aiWave,
    aoWave,
    diWave,
    makeSuperTask,
)
from acq4.tests.task_fakes import waitUntil
from acq4.util import ptime

NPTS = 60_000  # 0.6 s


def assertTruncated(st, n):
    """Check that every channel of *st*'s result is its mock data cut to *n* samples."""
    result = st.getResult()
    ai, di, ao = (result[k]["data"] for k in (AI_KEY, DI_KEY, AO_KEY))
    assert ai.shape == (2, n) and di.shape == (2, n) and ao.shape == (1, n)
    np.testing.assert_array_equal(ai, np.array([aiWave(ch, NPTS)[:n] for ch in AI_CHANS]))
    np.testing.assert_array_equal(di, np.array([diWave(ch, NPTS)[:n] for ch in DI_CHANS]))
    np.testing.assert_array_equal(ao[0], np.clip(aoWave(NPTS), -10, 10)[:n])
    for ch in AI_CHANS + DI_CHANS + [AO_CHAN]:
        chan = st.getResult(ch)
        assert chan["data"].shape == (n,)
        info = chan["info"]
        assert info["numPts"] == info["numPtsAcquired"] == n
        assert info["stoppedEarly"] is True and info["numPtsRequested"] == NPTS
        assert st.startTime < info["stopTime"] <= ptime.time()


def test_early_stop_mid_run_keeps_acquired_samples_without_waiting():
    st = makeSuperTask(NPTS)
    st.start()
    time.sleep(0.2)
    polled = st.readAvailable()
    t0 = time.time()
    earlyStop = st.stopEarly()
    assert time.time() - t0 < 0.05  # nothing waits for samples not yet acquired
    assert earlyStop is st.earlyStop and st.isDone()
    n = earlyStop["numPtsAcquired"]
    assert polled <= n < 0.45 * RATE
    st.stop()
    assertTruncated(st, n)


def test_outputs_stop_first_and_bound_the_samples_kept():
    st = makeSuperTask(NPTS)
    order = []
    for key, task in st.tasks.items():
        task.stop = lambda orig=task.stop, key=key: (order.append(key), orig())[1]
    st.start()
    time.sleep(0.1)
    st.stopEarly()
    assert order == [AO_KEY]  # inputs are read, not stopped, before stop()
    # the output generated nothing after it was stopped, and nothing past the samples kept
    generated = st.tasks[AO_KEY].GetWriteTotalSampPerChanGenerated()
    time.sleep(0.02)
    assert st.tasks[AO_KEY].GetWriteTotalSampPerChanGenerated() == generated
    assert 0 < st.earlyStop["numPtsAcquired"] <= generated
    st.stop()
    assert order[1] == AO_KEY and set(order[2:]) == {AI_KEY, DI_KEY}


def test_kept_samples_round_down_to_the_multiple():
    st = makeSuperTask(NPTS)
    st.start()
    time.sleep(0.05)
    n = st.stopEarly(multiple=7)["numPtsAcquired"]
    assert n % 7 == 0
    st.stop()
    assertTruncated(st, n)


def test_early_stop_after_completion_is_a_normal_stop():
    st = makeSuperTask(5000)
    st.start()
    waitUntil(st.isDone)
    assert st.stopEarly() is None and st.earlyStop is None
    st.stop()
    result = st.getResult()
    assert result[AI_KEY]["data"].shape == (2, 5000) and result[AO_KEY]["data"].shape == (1, 5000)
    assert "stoppedEarly" not in st.getResult(AI_CHANS[0])["info"]


def test_early_stop_while_awaiting_trigger_gives_empty_result():
    daq = MockNIDAQ()
    daq.startClock = lambda clock, duration: None  # clock never runs
    st = makeSuperTask(NPTS, daq)
    st.start()
    assert st.stopEarly()["numPtsAcquired"] == 0
    st.stop()
    result = st.getResult()
    assert result[AI_KEY]["data"].shape == (2, 0) and result[AO_KEY]["data"].shape == (1, 0)


def test_rerun_after_early_stop_is_full_length():
    st = makeSuperTask(5000)
    st.start()
    st.stopEarly()
    st.stop()
    assert st.earlyStop is not None and st.getResult()[AI_KEY]["data"].shape[1] < 5000
    st.start()
    assert st.earlyStop is None
    waitUntil(st.isDone)
    st.stop()
    assert st.getResult()[AI_KEY]["data"].shape == (2, 5000)
