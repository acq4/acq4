"""SuperTask chunked reads, driven through the mock NI-DAQ driver."""
import logging
import threading
import time

import numpy as np
import pytest

from acq4.drivers.nidaq import SuperTask as superTaskModule
from acq4.drivers.nidaq.mock import MockNIDAQ
from acq4.tests.task_fakes import readerThreads, waitUntil

RATE = 100_000.0
AI_CHANS = ["/Dev1/ai0", "/Dev1/ai1"]
DI_CHANS = ["/Dev1/port0/line0", "/Dev1/port0/line1"]
AO_CHAN = "/Dev1/ao0"
AI_KEY = ("Dev1", "ai")
DI_KEY = ("Dev1", "di")
AO_KEY = ("Dev1", "ao")


def aiWave(chan, n):
    i = AI_CHANS.index(chan)
    return np.sin(np.arange(n) * 0.001 * (i + 1)) + i


def diWave(chan, n):
    period = (7, 13)[DI_CHANS.index(chan)]
    return (np.arange(n) // period) % 2


def aoWave(n):
    return np.linspace(-12.0, 12.0, n)


def makeSuperTask(nPts, daq=None):
    daq = MockNIDAQ() if daq is None else daq
    st = daq.createSuperTask()
    for ch in AI_CHANS:
        st.addChannel(ch, "ai", mockFunc=lambda n, rate, ch=ch: aiWave(ch, n))
    for ch in DI_CHANS:
        st.addChannel(ch, "di", mockFunc=lambda n, rate, ch=ch: diWave(ch, n))
    st.addChannel(AO_CHAN, "ao")
    st.setWaveform(AO_CHAN, aoWave(nPts))
    st.configureClocks(rate=RATE, nPts=nPts)
    return st


def raiseError(exc):
    raise exc


def runToCompletion(st, chunkSize=None, handler=None):
    if handler is not None:
        st.setChunkHandler(chunkSize, handler, raiseError)
    st.start()
    waitUntil(st.isDone)
    st.stop()
    return st.getResult()


def recordTaskStops(st, reader=None):
    """Wrap each NI task's stop(); return a list of (time, readerAlive) appended per call."""
    events = []
    for task in st.tasks.values():
        def stop(orig=task.stop):
            events.append((time.time(), reader is not None and reader.is_alive()))
            orig()
        task.stop = stop
    return events


@pytest.fixture
def superTaskLog():
    records = []
    handler = logging.Handler(logging.ERROR)
    handler.emit = records.append
    logger = logging.getLogger("acq4.drivers.nidaq.SuperTask")
    logger.addHandler(handler)
    yield records
    logger.removeHandler(handler)


def assertMatchesMockData(result, nPts):
    ai = result[AI_KEY]["data"]
    assert ai.shape == (2, nPts) and ai.dtype == np.float64
    np.testing.assert_array_equal(ai, np.array([aiWave(ch, nPts) for ch in AI_CHANS]))
    di = result[DI_KEY]["data"]
    assert di.shape == (2, nPts) and di.dtype == np.uint32
    np.testing.assert_array_equal(di, np.array([diWave(ch, nPts) for ch in DI_CHANS]))
    ao = result[AO_KEY]["data"]
    assert ao.shape == (1, nPts)
    np.testing.assert_array_equal(ao[0], np.clip(aoWave(nPts), -10, 10))


def test_no_chunk_handler_no_reader_and_whole_record_result():
    nPts = 1003
    st = makeSuperTask(nPts)
    assert st.samplesRead() == 0
    st.start()
    assert readerThreads() == []
    waitUntil(st.isDone)
    st.stop()
    result = st.getResult()

    assertMatchesMockData(result, nPts)
    assert set(result) == {AI_KEY, DI_KEY, AO_KEY}
    chan = st.getResult(AI_CHANS[1])
    np.testing.assert_array_equal(chan["data"], aiWave(AI_CHANS[1], nPts))
    assert list(chan["info"]) == ["startTime", "numPts", "rate", "type"]
    assert (chan["info"]["numPts"], chan["info"]["rate"], chan["info"]["type"]) == (nPts, RATE, "ai")
    assert st.samplesRead() == nPts


def test_chunked_run_matches_unchunked_run():
    nPts, chunk = 5003, 700
    plain = makeSuperTask(nPts)
    plainResult = runToCompletion(plain)

    st = makeSuperTask(nPts)
    calls = []
    prefixes = []

    def onChunk(nRead):
        calls.append((nRead, st.samplesRead()))
        prefixes.append(
            (nRead, {ch: st.rawChannelData(ch)[:nRead].copy() for ch in AI_CHANS + DI_CHANS})
        )

    result = runToCompletion(st, chunk, onChunk)

    counts = [n for n, _ in calls]
    assert counts == sorted(set(counts)), "nRead must strictly increase"
    assert counts[-1] == nPts
    assert all(n % chunk == 0 or n == nPts for n in counts)
    assert all(n == acquired for n, acquired in calls)
    assert st.samplesRead() == nPts

    for n, data in prefixes:
        for ch in AI_CHANS:
            np.testing.assert_array_equal(data[ch], aiWave(ch, nPts)[:n])
        for ch in DI_CHANS:
            np.testing.assert_array_equal(data[ch], diWave(ch, nPts)[:n])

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
    assert readerThreads() == []


def test_failing_handler_stops_chunked_reads_and_is_reported_once():
    nPts, chunk = 5000, 500
    st = makeSuperTask(nPts)
    calls, errors = [], []

    def onChunk(nRead):
        calls.append(nRead)
        raise RuntimeError("handler broke")

    st.setChunkHandler(chunk, onChunk, errors.append)
    st.start()
    waitUntil(lambda: readerThreads() == [])
    assert st.samplesRead() == chunk
    waitUntil(st.isDone)
    st.stop()

    assert calls == [chunk]
    assert [str(e) for e in errors] == ["handler broke"]
    assertMatchesMockData(st.getResult(), nPts)  # the final read gets the rest


def test_reader_outliving_the_join_timeout_is_logged_and_exits_at_its_next_check(superTaskLog, monkeypatch):
    monkeypatch.setattr(superTaskModule, "_READER_JOIN_TIMEOUT", 0.05)
    st = makeSuperTask(60_000)  # 0.6 s
    entered, release = threading.Event(), threading.Event()
    calls = []

    def onChunk(nRead):
        calls.append(nRead)
        entered.set()
        release.wait(5)

    st.setChunkHandler(1000, onChunk, raiseError)
    st.start()
    (reader,) = readerThreads()
    try:
        assert entered.wait(2)
        st.stop(abort=True)  # returns although the reader is still in its handler
        assert reader.is_alive()
        assert [r.getMessage() for r in superTaskLog] == [
            "NI-DAQ chunk reader did not exit within 0.05 s; continuing without it"
        ]
    finally:
        release.set()
    reader.join(2)
    assert not reader.is_alive()
    assert calls == [1000]  # stopped at its next check, without reading on


def test_slow_handler_loses_no_data():
    nPts, chunk = 5000, 500
    st = makeSuperTask(nPts)
    calls = []

    def onChunk(nRead):
        calls.append(nRead)
        time.sleep(0.02)

    result = runToCompletion(st, chunk, onChunk)
    assert calls == sorted(set(calls)) and calls[-1] == nPts
    assertMatchesMockData(result, nPts)


def test_abort_mid_run_joins_reader_before_stopping_tasks():
    nPts = 60_000  # 0.6 s
    st = makeSuperTask(nPts)
    firstChunk = threading.Event()
    calls = []

    def onChunk(nRead):
        calls.append(nRead)
        firstChunk.set()

    st.setChunkHandler(1000, onChunk, raiseError)
    st.start()
    (reader,) = readerThreads()
    stops = recordTaskStops(st, reader)
    assert firstChunk.wait(2.0)

    t0 = time.time()
    st.stop(abort=True)
    assert stops, "NI tasks were not stopped"
    assert stops[0][0] - t0 < 0.5, "reader join was not prompt"
    assert not any(alive for _, alive in stops), "an NI task was stopped while the reader ran"
    assert not reader.is_alive() and readerThreads() == []
    nCalls = len(calls)
    assert calls[-1] < nPts

    st.stop(abort=True)
    st.stop()
    time.sleep(0.02)
    assert len(calls) == nCalls
    assert len(stops) == 3 * len(st.tasks)


def test_reader_waits_on_unstarted_clock_and_stops_promptly():
    daq = MockNIDAQ()
    daq.startClock = lambda clock, duration: None  # clock never runs, as for a task awaiting its trigger
    st = makeSuperTask(5000, daq)
    attempts = []
    for key in (AI_KEY, DI_KEY):
        def readInto(out, offset, timeout, orig=st.tasks[key].readInto, key=key):
            attempts.append(key)
            return orig(out, offset, timeout)
        st.tasks[key].readInto = readInto
    calls = []
    st.setChunkHandler(500, calls.append, raiseError)
    st.start()
    (reader,) = readerThreads()

    time.sleep(0.35)
    assert reader.is_alive()
    assert len(attempts) >= 2, "reader should keep retrying after read timeouts"
    assert calls == [] and st.samplesRead() == 0

    t0 = time.time()
    st.stop(abort=True)
    assert time.time() - t0 < 0.5
    assert not reader.is_alive()


def test_read_error_ends_reader_and_is_reported_by_final_read():
    nPts = 5000
    st = makeSuperTask(nPts)
    task = st.tasks[DI_KEY]
    reads, errors = [], []

    def readInto(out, offset, timeout, orig=task.readInto):
        reads.append(offset)
        if len(reads) > 1:
            raise RuntimeError("boom")
        orig(out, offset, timeout)

    task.readInto = readInto
    stops = recordTaskStops(st)
    st.setChunkHandler(500, lambda n: None, errors.append)
    st.start()
    waitUntil(lambda: readerThreads() == [])
    assert [str(e) for e in errors] == ["boom"]
    nReads = len(reads)

    waitUntil(st.isDone)
    with pytest.raises(RuntimeError, match="boom"):
        st.stop()
    assert len(reads) == nReads + 1, "final read should retry only the unread remainder"
    assert len(stops) == len(st.tasks), "NI tasks must be stopped even when the final read fails"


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
    first = runToCompletion(st, 300, lambda n: None)[AI_KEY]["data"]
    firstCopy = first.copy()
    second = runToCompletion(st, 300, lambda n: None)[AI_KEY]["data"]
    assert not np.shares_memory(first, second)
    np.testing.assert_array_equal(first, firstCopy)
    np.testing.assert_array_equal(second, firstCopy)


def test_chunk_size_validation():
    st = makeSuperTask(100)
    with pytest.raises(ValueError):
        st.setChunkHandler(0, lambda n: None, raiseError)


def test_reader_outliving_its_run_touches_nothing_of_the_next_run(superTaskLog, monkeypatch):
    """A reader abandoned inside a read returns into its own run's buffers and calls no handler."""
    monkeypatch.setattr(superTaskModule, "_READER_JOIN_TIMEOUT", 0.05)
    nPts = 5000
    st = makeSuperTask(nPts)
    diTask = st.tasks[DI_KEY]
    entered, release = threading.Event(), threading.Event()
    hang = [True]

    def readInto(out, offset, timeout, orig=diTask.readInto):
        if hang[0]:
            hang[0] = False
            entered.set()
            assert release.wait(5)
            return  # the read completes once the run is long gone
        orig(out, offset, timeout)

    diTask.readInto = readInto
    calls = []
    st.setChunkHandler(500, lambda n: calls.append((threading.current_thread(), n)), raiseError)
    st.start()
    (oldReader,) = readerThreads()
    try:
        assert entered.wait(2)
        st.stop(abort=True)
        assert len(superTaskLog) == 1 and oldReader.is_alive()
        st.start()  # the next run, while the old reader is still in its read
        waitUntil(st.isDone)
    finally:
        release.set()
    oldReader.join(2)
    assert not oldReader.is_alive()
    st.stop()
    assert [n for thread, n in calls if thread is oldReader] == []
    assert st.samplesRead() == nPts
    assertMatchesMockData(st.getResult(), nPts)


def test_reader_abandoned_in_a_read_that_then_fails_reports_nothing(superTaskLog, monkeypatch):
    """A failure after its run was stopped is not reported: it would be filed under the next run."""
    monkeypatch.setattr(superTaskModule, "_READER_JOIN_TIMEOUT", 0.05)
    st = makeSuperTask(5000)
    diTask = st.tasks[DI_KEY]
    entered, release = threading.Event(), threading.Event()
    hang = [True]

    def readInto(out, offset, timeout, orig=diTask.readInto):
        if hang[0]:
            hang[0] = False
            entered.set()
            assert release.wait(5)
            raise RuntimeError("device went away")
        orig(out, offset, timeout)

    diTask.readInto = readInto
    errors = []
    st.setChunkHandler(500, lambda n: None, errors.append)
    st.start()
    (reader,) = readerThreads()
    try:
        assert entered.wait(2)
        st.stop(abort=True)
        assert len(superTaskLog) == 1 and reader.is_alive()
    finally:
        release.set()
    reader.join(2)
    assert not reader.is_alive()
    assert errors == []


@pytest.mark.parametrize("chunkSize", [None, 300])
def test_ranged_channels_get_one_column_per_daqmx_channel(chunkSize):
    nPts = 1000
    pair = np.array([aiWave(ch, nPts) for ch in AI_CHANS])
    lines = np.array([(np.arange(nPts) // (3 + i)) % 2 for i in range(4)])
    st = MockNIDAQ().createSuperTask()
    st.addChannel("/Dev1/ai0:1", "ai", mockFunc=lambda n, rate: pair)
    st.addChannel("/Dev1/ai2", "ai", mockFunc=lambda n, rate: np.full(n, 7.0))
    st.addChannel("/Dev1/port0/line0:3", "di", mockFunc=lambda n, rate: lines)
    st.configureClocks(rate=RATE, nPts=nPts)
    result = runToCompletion(st, chunkSize, None if chunkSize is None else (lambda n: None))

    ai = result[AI_KEY]["data"]
    assert ai.shape == (3, nPts)
    np.testing.assert_array_equal(ai[:2], pair)
    np.testing.assert_array_equal(st.getResult("/Dev1/ai2")["data"], np.full(nPts, 7.0))
    np.testing.assert_array_equal(st.rawChannelData("/Dev1/ai2"), np.full(nPts, 7.0))
    np.testing.assert_array_equal(st.getResult("/Dev1/ai0:1")["data"], pair[1])
    np.testing.assert_array_equal(result[DI_KEY]["data"], lines)
    np.testing.assert_array_equal(st.getResult("/Dev1/port0/line0:3")["data"], lines[3])
