"""Manager.Task partial-result API and emitter thread, with a stand-in manager and fake device tasks."""

import logging
import threading
import time

import pytest

from acq4.Manager import EMITTER_THREAD_PREFIX, PartialRun, Task
from acq4.devices.Device import DeviceTask
from acq4.tests.task_fakes import FakeDevice, FakeManager, Snapshot, emitterThreads, waitUntil

TIMEOUT = 5.0


class _FakeDeviceTask(DeviceTask):
    """Partial result: cmd['partial'] (a value, or a callable giving one); cmd['partialError'] raises."""

    def __init__(self, dev, cmd, parentTask):
        DeviceTask.__init__(self, dev, cmd, parentTask)
        self.partial = cmd.get('partial')
        self.partialError = cmd.get('partialError')
        self.partialCalls = 0
        self.partialThreads = set()

    def partialResult(self):
        self.partialCalls += 1
        self.partialThreads.add(threading.current_thread().name)
        if self.partialError is not None:
            raise self.partialError
        return self.partial() if callable(self.partial) else self.partial

    def getResult(self):
        return 'final'


class _PlainDeviceTask(DeviceTask):
    """Uses DeviceTask's default partialResult()."""


def _partial(n=0):
    return Snapshot({'x': n})


def _run(task, handlers, startTime=None):
    """A run of *task*'s devices, delivering when the test calls pollAndDeliver(), as its thread would."""
    run = PartialRun(task.tasks, handlers)
    run.startTime = startTime
    return run


def _makeTask(devCmds, protocol=None, devClasses=None):
    devClasses = devClasses or {}
    devices = [FakeDevice(name, devClasses.get(name, _FakeDeviceTask)) for name in devCmds]
    command = {'protocol': {'duration': 0.0, **(protocol or {})}, **devCmds}
    return Task(FakeManager(devices), command)


class _Counter:
    """A partial result source whose settlement the test advances."""

    def __init__(self):
        self.n = 0

    def __call__(self):
        return _partial(self.n)


class _Recorder:
    def __init__(self, fail=0):
        self.calls = []
        self.changed = []
        self.threads = []
        self.fail = fail  # number of upcoming calls that raise

    def __call__(self, result, changed):
        self.calls.append(result)
        self.changed.append(changed)
        self.threads.append(threading.current_thread().name)
        if self.fail > 0:
            self.fail -= 1
            raise RuntimeError("handler failure")


@pytest.fixture(autouse=True)
def noLeakedEmitters():
    yield
    waitUntil(lambda: emitterThreads() == [], timeout=TIMEOUT)


# ---- one emission (called directly, as the run's thread does) --------------------------------


def test_payload_shape():
    objA = _partial(3)
    task = _makeTask(
        {'A': {'partial': objA}, 'B': {}, 'C': {}, 'D': {}},
        devClasses={'C': _PlainDeviceTask, 'D': None},
    )
    assert set(task.tasks) == {'A', 'B', 'C'}
    handler = _Recorder()
    _run(task, [handler], startTime=12.5).pollAndDeliver()

    assert handler.calls == [{'protocol': {'startTime': 12.5}, 'A': objA}]
    assert handler.calls[0]['A'] is objA
    assert handler.changed == [frozenset({'A'})]


def test_every_handler_called_in_order():
    order = []
    task = _makeTask({'A': {'partial': _partial(1)}})
    _run(task, [lambda r, c: order.append('first'), lambda r, c: order.append('second')]).pollAndDeliver()
    assert order == ['first', 'second']


def test_emission_skipped_until_some_settlement_changes():
    counter = _Counter()
    task = _makeTask({'A': {'partial': counter}, 'B': {}})
    handler = _Recorder()
    run = _run(task, [handler])
    for n in (0, 0, 1, 1, 1, 5):
        counter.n = n
        run.pollAndDeliver()
    assert [call['A'].settlement.counts for call in handler.calls] == [{'x': 1}, {'x': 5}]


def test_each_emission_names_the_devices_that_settled_more():
    a, b = _Counter(), _Counter()
    task = _makeTask({'A': {'partial': a}, 'B': {'partial': b}})
    handler = _Recorder()
    run = _run(task, [handler])
    for na, nb in ((1, 0), (2, 0), (2, 3), (4, 5), (4, 5), (4, 6)):
        a.n, b.n = na, nb
        run.pollAndDeliver()
    assert handler.changed == [{'A'}, {'A'}, {'B'}, {'A', 'B'}, {'B'}]
    assert all(set(call) == {'protocol', 'A', 'B'} for call in handler.calls)  # changed or not


def test_no_emission_without_device_partials():
    task = _makeTask({'A': {}, 'C': {}}, devClasses={'C': _PlainDeviceTask})
    handler = _Recorder()
    _run(task, [handler]).pollAndDeliver()
    assert handler.calls == []


def _failureRecords(caplog):
    return [r for r in caplog.records if r.getMessage() == "Partial results stopped for this run"]


@pytest.mark.parametrize('failure', ['handler', 'device'])
def test_a_failure_is_logged_and_ends_partial_results_for_the_run(caplog, failure):
    counter = _Counter()
    devCmds = {'A': {'partial': counter}}
    if failure == 'device':
        devCmds['B'] = {'partialError': RuntimeError("broken")}
    task = _makeTask(devCmds, protocol={'duration': 10.0, 'updateInterval': 30.0})
    bad = _Recorder(fail=100 if failure == 'handler' else 0)
    later = _Recorder()
    task.addPartialResultHandler(bad)
    task.addPartialResultHandler(later)

    with caplog.at_level(logging.ERROR, logger='acq4'):
        task.execute(block=False)
        try:
            counter.n = 1
            task.notifyPartialData()
            waitUntil(lambda: emitterThreads() == [])  # the emitter exits after logging
            counter.n = 2
            task.notifyPartialData()
            time.sleep(0.05)
        finally:
            task.stop()

    (record,) = _failureRecords(caplog)
    expected = {'protocol': {'startTime': task.startTime}, 'A': 'final'}
    if failure == 'handler':
        assert len(bad.calls) == 1 and later.calls == []
        assert str(record.exc_info[1]) == "handler failure"
    else:
        assert bad.calls == [] and later.calls == []
        assert str(record.exc_info[1]) == "broken"
        expected['B'] = 'final'
    assert task.getResult() == expected  # the final result is unaffected


def test_the_next_execute_restarts_partial_results_after_a_failure(caplog):
    counter = _Counter()
    task = _makeTask(
        {'A': {'partial': counter}}, protocol={'duration': 10.0, 'updateInterval': 30.0}
    )
    flaky = _Recorder(fail=1)
    task.addPartialResultHandler(flaky)

    with caplog.at_level(logging.ERROR, logger='acq4'):
        for run in range(2):
            task.execute(block=False)
            try:
                for n in (1, 2):
                    counter.n = 10 * run + n
                    task.notifyPartialData()
                    if run == 0:
                        waitUntil(lambda: emitterThreads() == [])
                    else:
                        waitUntil(lambda: flaky.calls[-1]['A'].settlement.counts['x'] == counter.n)
            finally:
                task.stop()
    assert [call['A'].settlement.counts['x'] for call in flaky.calls] == [1, 11, 12]
    assert len(_failureRecords(caplog)) == 1


@pytest.mark.parametrize(
    'protocol, expected',
    [
        ({}, None),
        ({'updateInterval': None}, None),
        ({'updateInterval': 0}, None),
        ({'updateInterval': -0.05}, None),
        ({'updateInterval': 0.05}, 0.05),
        ({'updateInterval': 1}, 1.0),
    ],
)
def test_update_interval(protocol, expected):
    task = _makeTask({'A': {}}, protocol=protocol)
    assert task.updateInterval == expected


# ---- the emitter thread ----------------------------------------------------------------------


class _CountingDeviceTask:
    """A device task whose partial result settles one more value at each call."""

    def __init__(self):
        self.n = 0

    def partialResult(self):
        self.n += 1
        return Snapshot({'x': self.n})


def test_partial_run_stopped_by_its_own_handler_ends_its_thread():
    calls = []

    def handler(result, changed):
        calls.append(threading.current_thread().name)
        run.stop()  # e.g. a handler stopping its task: returns without joining itself

    run = PartialRun({'A': _CountingDeviceTask()}, [handler])
    run.start(0.0, 30.0, f"{EMITTER_THREAD_PREFIX} (test)")
    run.notify()
    waitUntil(lambda: emitterThreads() == [])
    run.notify()
    run.stop()  # from another thread: the thread has exited, so this returns at once
    assert calls == [f"{EMITTER_THREAD_PREFIX} (test)"]


def test_partial_run_emits_on_its_timer():
    calls = []
    run = PartialRun({'A': _CountingDeviceTask()}, [lambda result, changed: calls.append(result)])
    run.start(0.0, 0.01, EMITTER_THREAD_PREFIX)
    try:
        waitUntil(lambda: len(calls) >= 3)
    finally:
        run.stop()
    assert emitterThreads() == []


class _NeverDoneTask(_FakeDeviceTask):
    def __init__(self, *args):
        _FakeDeviceTask.__init__(self, *args)
        self.stops = []

    def isDone(self):
        return False

    def stop(self, abort=False):
        self.stops.append(abort)


def test_timeout_aborts_promptly_while_a_handler_calls_isDone(caplog):
    counter = _Counter()
    task = _makeTask(
        {'A': {'partial': counter}},
        protocol={'duration': 0.0, 'timeout': 0.2, 'updateInterval': 0.01},
        devClasses={'A': _NeverDoneTask},
    )
    seen = []

    def handler(result, changed):
        try:
            seen.append(task.isDone())
        except RuntimeError as exc:
            seen.append(exc)

    task.addPartialResultHandler(handler)
    task.execute(block=False)
    counter.n = 1
    task.notifyPartialData()
    waitUntil(lambda: seen)
    assert seen[0] is False
    time.sleep(0.25)
    with caplog.at_level(logging.ERROR, logger='acq4'):
        t0 = time.perf_counter()
        with pytest.raises(RuntimeError, match=r"timed out \(>0.20s\)"):
            while True:
                counter.n += 1  # keeps the emitter calling the handler
                task.isDone()
                time.sleep(0.005)
        assert time.perf_counter() - t0 < 1.0
    with pytest.raises(RuntimeError, match="timed out"):
        task.isDone()  # repeats its outcome
    assert task.tasks['A'].stops == [True]
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert emitterThreads() == []


def test_no_emitter_without_update_interval():
    task = _makeTask({'A': {'partial': _partial(1)}}, protocol={'duration': 0.2})
    handler = _Recorder()
    task.addPartialResultHandler(handler)
    task.execute(block=False)
    try:
        assert emitterThreads() == []
        task.notifyPartialData()
        time.sleep(0.05)
    finally:
        task.stop()
    assert handler.calls == [] and task.tasks['A'].partialCalls == 0


def test_emitter_delivers_on_the_timer_without_data_notifications():
    """Like a camera-only task: nothing calls notifyPartialData(), settlement grows on its own."""
    start = time.perf_counter()
    task = _makeTask(
        {'A': {'partial': lambda: _partial(int((time.perf_counter() - start) / 0.01))}},
        protocol={'duration': 0.3, 'updateInterval': 0.02},
    )
    handler = _Recorder()
    task.addPartialResultHandler(handler)
    task.execute(block=False)
    try:
        waitUntil(lambda: len(handler.calls) >= 3)
    finally:
        task.stop()
    assert all(name.startswith(EMITTER_THREAD_PREFIX) for name in handler.threads)
    assert task.tasks['A'].partialThreads == {handler.threads[0]}
    counts = [c['A'].settlement.counts['x'] for c in handler.calls]
    assert counts == sorted(set(counts))


def test_notifications_during_an_emission_merge_into_one_wake():
    """Two DAQ boards notifying while a handler runs give one more emission, with both boards' data."""
    counter = _Counter()
    task = _makeTask(
        {'A': {'partial': counter}}, protocol={'duration': 10.0, 'updateInterval': 30.0}
    )
    entered, release = threading.Event(), threading.Event()
    seen = []

    def handler(result, changed):
        seen.append(result['A'].settlement.counts['x'])
        entered.set()
        assert release.wait(TIMEOUT)

    task.addPartialResultHandler(handler)
    task.execute(block=False)
    try:
        counter.n = 1
        task.notifyPartialData()
        assert entered.wait(TIMEOUT)
        counter.n = 2
        task.notifyPartialData()  # board 1
        counter.n = 3
        task.notifyPartialData()  # board 2
        release.set()
        waitUntil(lambda: len(seen) == 2)
        time.sleep(0.1)
        assert seen == [1, 3]
    finally:
        release.set()
        task.stop()


def _runningTask(handler):
    counter = _Counter()
    task = _makeTask(
        {'A': {'partial': counter}}, protocol={'duration': 10.0, 'updateInterval': 30.0}
    )
    task.addPartialResultHandler(handler)
    task.execute(block=False)
    counter.n = 1
    task.notifyPartialData()
    return task, counter


def test_handler_may_stop_its_task():
    calls = []

    def handler(result, changed):
        calls.append(result)
        task.stop()

    task, counter = _runningTask(handler)
    waitUntil(lambda: task.stopped)
    waitUntil(lambda: emitterThreads() == [])
    assert len(calls) == 1
    assert task.result == {'protocol': {'startTime': task.startTime}, 'A': 'final'}
    t0 = time.perf_counter()
    task.stop()
    assert time.perf_counter() - t0 < 0.5


def test_handler_calling_isDone_and_getResult_does_not_stall_stop():
    entered, release = threading.Event(), threading.Event()
    got = []

    def handler(result, changed):
        entered.set()
        assert release.wait(TIMEOUT)
        got.append(task.isDone())
        got.append(task.getResult())

    task, counter = _runningTask(handler)
    assert entered.wait(TIMEOUT)
    stopper = threading.Thread(target=task.stop, daemon=True)
    stopper.start()
    time.sleep(0.05)
    assert stopper.is_alive()  # waits for the handler call in progress...
    assert task.taskLock.tryLock()  # ...without holding taskLock
    task.taskLock.unlock()
    t0 = time.perf_counter()
    release.set()
    stopper.join(TIMEOUT)
    assert not stopper.is_alive() and time.perf_counter() - t0 < 1.0
    assert got == [
        False,
        {'protocol': {'startTime': task.startTime}, 'A': 'final'},
    ]  # duration not elapsed


def test_no_emission_after_stop_returns():
    handler = _Recorder()
    task, counter = _runningTask(handler)
    waitUntil(lambda: len(handler.calls) == 1)
    task.stop()
    assert emitterThreads() == []
    counter.n = 2
    task.notifyPartialData()
    time.sleep(0.05)
    assert len(handler.calls) == 1


# ---- warnings when requested partial results do not arrive -----------------------------------


@pytest.mark.parametrize('interval, warned', [(0.5, True), (1.0, True), (0.05, False)])
def test_an_update_interval_not_shorter_than_the_task_is_warned_at_start(caplog, interval, warned):
    task = _makeTask({'A': {}}, protocol={'duration': 0.5, 'updateInterval': interval})
    with caplog.at_level(logging.WARNING, logger='acq4'):
        task.execute(block=False)
        task.stop(abort=True)
    expected = (
        f"Task[{task.id}]: the partial-result update interval ({interval:g} s) is not shorter than"
        " the task (0.5 s); no partial results will arrive before it ends."
    )
    assert [r.getMessage() for r in caplog.records] == ([expected] if warned else [])


@pytest.mark.parametrize('abort', [False, True])
def test_devices_whose_partial_results_settled_nothing_are_warned_at_the_end(caplog, abort):
    counter = _Counter()
    task = _makeTask(
        {'A': {'partial': counter}, 'B': {'partial': _partial(0)}, 'C': {}, 'D': {}},
        protocol={'duration': 60.0, 'updateInterval': 30.0},
        devClasses={'C': _PlainDeviceTask},
    )
    handler = _Recorder()
    task.addPartialResultHandler(handler)
    with caplog.at_level(logging.WARNING, logger='acq4'):
        task.execute(block=False)
        counter.n = 1
        task.notifyPartialData()
        waitUntil(lambda: handler.calls)
        task.stop(abort=abort)
    # C and D return no partial results at all; an aborted run is not reported
    expected = [] if abort else [f"Task[{task.id}]: no partial results with data during the run from B."]
    assert [r.getMessage() for r in caplog.records] == expected
