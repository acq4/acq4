"""SuperTask reads (readAvailable() while running, read() at the end), driven through the mock NI-DAQ driver."""
import time

import numpy as np
import pytest

from acq4.drivers.nidaq.mock import MockNIDAQ
from acq4.tests.task_fakes import waitUntil

RATE = 100_000.0
AI_CHANS = ["/Dev1/ai0", "/Dev1/ai1"]
DI_CHANS = ["/Dev1/port0/line0", "/Dev1/port0/line1"]
AO_CHAN = "/Dev1/ao0"
AI_KEY = ("Dev1", "ai")
DI_KEY = ("Dev1", "di")
AO_KEY = ("Dev1", "ao")


def aiWave(chan, n):
    """Return the first *n* samples of input channel *chan*'s mock analog signal."""
    i = AI_CHANS.index(chan)
    return np.sin(np.arange(n) * 0.001 * (i + 1)) + i


def diWave(chan, n):
    """Return the first *n* samples of input line *chan*'s mock digital signal."""
    period = (7, 13)[DI_CHANS.index(chan)]
    return (np.arange(n) // period) % 2


def aoWave(n):
    """Return an *n*-sample output waveform reaching past the +/-10 V clip range."""
    return np.linspace(-12.0, 12.0, n)


def makeSuperTask(nPts, daq=None):
    """Return a configured SuperTask with AI_CHANS, DI_CHANS and AO_CHAN on the mock driver."""
    daq = MockNIDAQ() if daq is None else daq
    st = daq.createSuperTask()
    for ch in AI_CHANS:
        st.addChannel(ch, "ai", mockFunc=lambda n, rate, i0, i1, t0, ch=ch: aiWave(ch, i1)[i0:])
    for ch in DI_CHANS:
        st.addChannel(ch, "di", mockFunc=lambda n, rate, i0, i1, t0, ch=ch: diWave(ch, i1)[i0:])
    st.addChannel(AO_CHAN, "ao")
    st.setWaveform(AO_CHAN, aoWave(nPts))
    st.configureClocks(rate=RATE, nPts=nPts)
    return st


def runToCompletion(st, poll=None):
    """Run *st* to the end and return its getResult(); *poll* is called after each readAvailable() while it runs."""
    st.start()
    while not st.isDone():
        nRead = st.readAvailable()
        if poll is not None:
            poll(nRead)
        time.sleep(1e-3)
    st.stop()
    return st.getResult()


def recordReads(st):
    """Wrap each input task's readInto(); return a list of (task key, offset, samples, timeout) appended per call."""
    reads = []
    for key in (AI_KEY, DI_KEY):
        def readInto(out, offset, timeout, orig=st.tasks[key].readInto, key=key):
            reads.append((key, offset, out.shape[0], timeout))
            return orig(out, offset, timeout)
        st.tasks[key].readInto = readInto
    return reads


def assertMatchesMockData(result, nPts):
    """Check every task's data in SuperTask *result* against the mock signals."""
    ai = result[AI_KEY]["data"]
    assert ai.shape == (2, nPts) and ai.dtype == np.float64
    np.testing.assert_array_equal(ai, np.array([aiWave(ch, nPts) for ch in AI_CHANS]))
    di = result[DI_KEY]["data"]
    assert di.shape == (2, nPts) and di.dtype == np.uint32
    np.testing.assert_array_equal(di, np.array([diWave(ch, nPts) for ch in DI_CHANS]))
    ao = result[AO_KEY]["data"]
    assert ao.shape == (1, nPts)
    np.testing.assert_array_equal(ao[0], np.clip(aoWave(nPts), -10, 10))


def test_unpolled_run_reads_the_whole_record_at_the_end():
    nPts = 1003
    st = makeSuperTask(nPts)
    reads = recordReads(st)
    st.start()
    waitUntil(st.isDone)
    st.stop()
    result = st.getResult()

    assertMatchesMockData(result, nPts)
    assert set(result) == {AI_KEY, DI_KEY, AO_KEY}
    assert sorted(r[:3] for r in reads) == [(AI_KEY, 0, nPts), (DI_KEY, 0, nPts)]
    chan = st.getResult(AI_CHANS[1])
    np.testing.assert_array_equal(chan["data"], aiWave(AI_CHANS[1], nPts))
    assert list(chan["info"]) == ["startTime", "numPts", "rate", "type"]
    assert (chan["info"]["numPts"], chan["info"]["rate"], chan["info"]["type"]) == (nPts, RATE, "ai")


def test_polled_run_matches_unpolled_run():
    nPts = 20_000  # 0.2 s
    plain = makeSuperTask(nPts)
    plainResult = runToCompletion(plain)

    st = makeSuperTask(nPts)
    reads = recordReads(st)
    prefixes = []

    def poll(nRead):
        prefixes.append((nRead, {ch: st.rawChannelData(ch)[:nRead].copy() for ch in AI_CHANS + DI_CHANS}))

    result = runToCompletion(st, poll)

    counts = [n for n, _ in prefixes]
    assert counts == sorted(counts) and any(0 < n < nPts for n in counts)
    for n, data in prefixes:
        for ch in AI_CHANS:
            np.testing.assert_array_equal(data[ch], aiWave(ch, nPts)[:n])
        for ch in DI_CHANS:
            np.testing.assert_array_equal(data[ch], diWave(ch, nPts)[:n])
    # each task's reads tile the record: every sample read once, in order
    for key in (AI_KEY, DI_KEY):
        spans = [(offset, n) for k, offset, n, _ in reads if k == key]
        assert [offset for offset, _ in spans] == list(np.cumsum([0] + [n for _, n in spans[:-1]]))
        assert sum(n for _, n in spans) == nPts

    assertMatchesMockData(result, nPts)
    assert set(result) == set(plainResult)
    for key in result:
        assert result[key]["data"].dtype == plainResult[key]["data"].dtype
        np.testing.assert_array_equal(result[key]["data"], plainResult[key]["data"])
    for ch in AI_CHANS + DI_CHANS + [AO_CHAN]:
        a, b = st.getResult(ch), plain.getResult(ch)
        assert a["data"].dtype == b["data"].dtype
        np.testing.assert_array_equal(a["data"], b["data"])
        assert {k: v for k, v in a["info"].items() if k != "startTime"} == {
            k: v for k, v in b["info"].items() if k != "startTime"
        }
    for ch in AI_CHANS + DI_CHANS:
        np.testing.assert_array_equal(st.rawChannelData(ch), plain.getResult(ch)["data"])
        assert np.shares_memory(st.rawChannelData(ch), st.getResult(ch)["data"])


def test_readAvailable_reads_only_acquired_samples_without_waiting():
    nPts = 20_000
    st = makeSuperTask(nPts)
    reads = recordReads(st)
    st.start()
    nRead = 0
    while nRead < nPts:
        nRead = st.readAvailable()
        assert nRead <= min(st.tasks[key].GetReadTotalSampPerChanAcquired() for key in (AI_KEY, DI_KEY))
        time.sleep(2e-3)
    st.stop()
    assert all(timeout == 0.0 for *_, timeout in reads)
    assert st.readAvailable() == nPts and st.read()[AI_KEY][1] == nPts  # nothing is read again
    assert len(reads) == len({r[:2] for r in reads})


def test_readAvailable_before_the_clock_starts_reads_nothing():
    daq = MockNIDAQ()
    daq.startClock = lambda clock, duration: None  # clock never runs, as for a task awaiting its trigger
    st = makeSuperTask(5000, daq)
    reads = recordReads(st)
    assert st.readAvailable() == 0  # before start(): no buffers yet
    st.start()
    assert st.readAvailable() == 0
    assert reads == []
    t0 = time.perf_counter()
    st.stop(abort=True)
    assert time.perf_counter() - t0 < 5.0  # well short of the 10 s final read timeout


def test_configure_clocks_forgets_the_previous_run():
    nPts = 1000
    st = makeSuperTask(nPts)
    first = runToCompletion(st)[AI_KEY]["data"]
    firstCopy = first.copy()
    st.configureClocks(rate=RATE, nPts=nPts)
    assert st.readAvailable() == 0  # the previous run's samples are not this run's
    with pytest.raises(ValueError):
        st.rawChannelData(AI_CHANS[0])
    np.testing.assert_array_equal(first, firstCopy)


def test_read_error_while_polling_is_raised_again_by_the_final_read():
    nPts = 20_000
    st = makeSuperTask(nPts)
    task = st.tasks[DI_KEY]
    reads = []

    def readInto(out, offset, timeout, orig=task.readInto):
        reads.append(offset)
        if len(reads) > 1:
            raise RuntimeError("boom")
        orig(out, offset, timeout)

    task.readInto = readInto
    stops = []
    for t in st.tasks.values():
        t.stop = lambda orig=t.stop: (stops.append(None), orig())
    st.start()
    waitUntil(lambda: st.tasks[DI_KEY].GetReadTotalSampPerChanAcquired() > 0)
    st.readAvailable()
    time.sleep(0.01)
    with pytest.raises(RuntimeError, match="boom"):
        st.readAvailable()
    waitUntil(st.isDone)
    with pytest.raises(RuntimeError, match="boom"):
        st.stop()
    assert len(stops) == len(st.tasks), "NI tasks must be stopped even when the final read fails"
    with pytest.raises(RuntimeError, match="boom"):
        st.getResult(AI_CHANS[0])


def test_mock_asks_each_mockFunc_for_each_sample_once():
    nPts = 20_000
    st = MockNIDAQ().createSuperTask()
    calls = []

    def mockFunc(n, rate, start, stop, clockStart):
        calls.append((n, rate, start, stop, clockStart))
        return np.arange(start, stop, dtype=float)

    st.addChannel(AI_CHANS[0], "ai", mockFunc=mockFunc)
    st.configureClocks(rate=RATE, nPts=nPts)
    result = runToCompletion(st)
    np.testing.assert_array_equal(result[AI_KEY]["data"][0], np.arange(nPts))
    assert len(calls) >= 2
    assert {c[:2] for c in calls} == {(nPts, RATE)} and len({c[4] for c in calls}) == 1
    assert [c[2] for c in calls] == [0] + [c[3] for c in calls[:-1]] and calls[-1][3] == nPts
    assert abs(calls[0][4] - st.startTime) < 0.1  # the clock started when the SuperTask started


@pytest.mark.parametrize("out", [np.zeros((2, 8))[:, ::2], np.zeros((4, 3)), np.zeros(8)])
def test_mock_readInto_rejects_bad_buffers_as_the_driver_does(out):
    st = makeSuperTask(100)
    with pytest.raises(ValueError):
        st.tasks[AI_KEY].readInto(out, 0, 0.0)


def test_output_channel_data_and_channel_errors():
    nPts = 1000
    st = makeSuperTask(nPts)
    out = st.outputChannelData(AO_CHAN)
    np.testing.assert_array_equal(out, np.clip(aoWave(nPts), -10, 10))
    assert np.shares_memory(st.outputChannelData("ao0"), out)
    with pytest.raises(ValueError):
        st.outputChannelData(AI_CHANS[0])

    result = runToCompletion(st)
    assert np.shares_memory(st.getResult(AO_CHAN)["data"], out)  # the data written, not a copy
    np.testing.assert_array_equal(result[AO_KEY]["data"][0], out)
    with pytest.raises(ValueError):
        st.rawChannelData(AO_CHAN)
    assert st.rawChannelData(AI_CHANS[0]).shape == (nPts,)


def test_output_channel_data_matches_the_result_for_mixed_dtypes():
    """Waveforms of different dtypes on one task: each channel's outputChannelData() is its result row."""
    nPts = 1000
    st = MockNIDAQ().createSuperTask()
    st.addChannel("/Dev1/ai0", "ai")
    st.addChannel("/Dev1/ao0", "ao")
    st.addChannel("/Dev1/ao1", "ao")
    st.setWaveform("/Dev1/ao0", np.arange(nPts, dtype=np.int16) % 7)
    st.setWaveform("/Dev1/ao1", np.linspace(-12.0, 3.0, nPts, dtype=np.float32))
    st.configureClocks(rate=RATE, nPts=nPts)
    before = {ch: st.outputChannelData(ch) for ch in ("/Dev1/ao0", "/Dev1/ao1")}
    runToCompletion(st)
    for ch, data in before.items():
        row = st.getResult(ch)["data"]
        assert data.dtype == row.dtype == np.float32
        assert np.shares_memory(data, row)


def test_rerun_keeps_previous_result():
    nPts = 1000
    st = makeSuperTask(nPts)
    first = runToCompletion(st)[AI_KEY]["data"]
    firstCopy = first.copy()
    second = runToCompletion(st)[AI_KEY]["data"]
    assert not np.shares_memory(first, second)
    np.testing.assert_array_equal(first, firstCopy)
    np.testing.assert_array_equal(second, firstCopy)
