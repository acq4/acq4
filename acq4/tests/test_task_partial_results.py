"""Manager.Task partial-result API and emitter thread, with a stand-in manager and fake device
tasks.
"""

import contextlib
import logging
import threading
import time

import pytest

from acq4.Manager import EMITTER_THREAD_PREFIX, PartialResultEmitter, Task
from acq4.devices.Device import DeviceTask
from acq4.tests.task_fakes import FakeDevice, FakeManager, Snapshot, emitterThreads, waitUntil

TIMEOUT = 5.0
POLL = 0.01  # s; update interval of the tests that run the emitter


class _FakeDeviceTask(DeviceTask):
    """Partial result: cmd['partial'] (a value, or a callable giving one); cmd['partialError']
    raises.
    """

    def __init__(self, dev, cmd, parentTask):
        DeviceTask.__init__(self, dev, cmd, parentTask)
        self.partial = cmd.get('partial')
        self.partialError = cmd.get('partialError')
        self.partialCalls = 0
        self.partialThreads = set()

    def partialResult(self):
        """Return cmd['partial'] (called if callable) or raise cmd['partialError']; count calls."""
        self.partialCalls += 1
        self.partialThreads.add(threading.current_thread().name)
        if self.partialError is not None:
            raise self.partialError
        return self.partial() if callable(self.partial) else self.partial

    def getResult(self):
        """Return 'final'."""
        return 'final'


class _PlainDeviceTask(DeviceTask):
    """Uses DeviceTask's default partialResult()."""


def _partial(n=0):
    """Return a partial result with *n* values of component 'x' settled."""
    return Snapshot({'x': n})


@contextlib.contextmanager
def _emitter(task, handlers, startTime=None):
    """Yield a started emitter for *task*'s devices whose thread never polls in the test's time, so
    it delivers only when the test calls pollAndDeliver(), as its thread would; stop it on exit.
    """
    emitter = PartialResultEmitter(task.tasks)
    emitter.start(handlers, {'startTime': startTime}, 3600.0, "test")
    try:
        yield emitter
    finally:
        emitter.stop()


def _makeTask(devCmds, protocol=None, devClasses=None):
    """Return a Manager.Task over FakeDevices named as in *devCmds* (task class from *devClasses*,
    default _FakeDeviceTask).
    """
    devClasses = devClasses or {}
    devices = [FakeDevice(name, devClasses.get(name, _FakeDeviceTask)) for name in devCmds]
    command = {'protocol': {'duration': 0.0, **(protocol or {})}, **devCmds}
    return Task(FakeManager(devices), command)


class _Counter:
    """A partial result source whose settlement the test advances."""

    def __init__(self):
        self.n = 0

    def __call__(self):
        """Return a partial result with self.n values settled."""
        return _partial(self.n)


class _Recorder:
    """A partial-result handler recording each call's result, changed set and thread; it can be made
    to raise.
    """

    def __init__(self, fail=0):
        self.calls = []
        self.changed = []
        self.threads = []
        self.fail = fail  # number of upcoming calls that raise

    def __call__(self, result, changed):
        """Record the call; raise if calls to fail remain."""
        self.calls.append(result)
        self.changed.append(changed)
        self.threads.append(threading.current_thread().name)
        if self.fail > 0:
            self.fail -= 1
            raise RuntimeError("handler failure")


@pytest.fixture(autouse=True)
def noLeakedEmitters():
    """Fail a test that leaves an emitter thread running."""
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
    with _emitter(task, [handler], startTime=12.5) as emitter:
        emitter.pollAndDeliver()

    assert handler.calls == [{'protocol': {'startTime': 12.5}, 'A': objA}]
    assert handler.calls[0]['A'] is objA
    assert handler.changed == [frozenset({'A'})]


def test_every_handler_called_in_order():
    order = []
    task = _makeTask({'A': {'partial': _partial(1)}})
    handlers = [lambda r, c: order.append('first'), lambda r, c: order.append('second')]
    with _emitter(task, handlers) as emitter:
        emitter.pollAndDeliver()
    assert order == ['first', 'second']


def test_no_handler_is_called_once_a_handler_stopped_the_run():
    order = []
    task = _makeTask({'A': {'partial': _partial(1)}})

    def stopper(result, changed):
        order.append('stopper')
        emitter.stop()  # e.g. a handler stopping its task

    with _emitter(task, [stopper, lambda r, c: order.append('second')]) as emitter:
        emitter.pollAndDeliver()
    assert order == ['stopper']


def test_emission_skipped_until_some_settlement_changes():
    counter = _Counter()
    task = _makeTask({'A': {'partial': counter}, 'B': {}})
    handler = _Recorder()
    with _emitter(task, [handler]) as emitter:
        for n in (0, 0, 1, 1, 1, 5):
            counter.n = n
            emitter.pollAndDeliver()
    assert [call['A'].settlement.counts for call in handler.calls] == [{'x': 1}, {'x': 5}]


def test_each_emission_names_the_devices_that_settled_more():
    a, b = _Counter(), _Counter()
    task = _makeTask({'A': {'partial': a}, 'B': {'partial': b}})
    handler = _Recorder()
    with _emitter(task, [handler]) as emitter:
        for na, nb in ((1, 0), (2, 0), (2, 3), (4, 5), (4, 5), (4, 6)):
            a.n, b.n = na, nb
            emitter.pollAndDeliver()
    assert handler.changed == [{'A'}, {'A'}, {'B'}, {'A', 'B'}, {'B'}]
    assert all(set(call) == {'protocol', 'A', 'B'} for call in handler.calls)  # changed or not


def test_no_emission_without_device_partials():
    task = _makeTask({'A': {}, 'C': {}}, devClasses={'C': _PlainDeviceTask})
    handler = _Recorder()
    with _emitter(task, [handler]) as emitter:
        emitter.pollAndDeliver()
    assert handler.calls == []


def _failureRecords(caplog):
    """Return the log records of partial results ending on an exception."""
    return [
        r
        for r in caplog.records
        if r.getMessage().endswith(": partial results stopped for this run")
    ]


@pytest.mark.parametrize('failure', ['handler', 'device'])
def test_a_failure_is_logged_and_ends_partial_results_for_the_run(caplog, failure):
    counter = _Counter()
    counter.n = 1
    devCmds = {'A': {'partial': counter}}
    if failure == 'device':
        devCmds['B'] = {'partialError': RuntimeError("broken")}
    task = _makeTask(devCmds, protocol={'duration': 10.0, 'updateInterval': POLL})
    bad = _Recorder(fail=100 if failure == 'handler' else 0)
    later = _Recorder()
    task.addPartialResultHandler(bad)
    task.addPartialResultHandler(later)

    with caplog.at_level(logging.ERROR, logger='acq4'):
        task.execute(block=False)
        try:
            waitUntil(lambda: emitterThreads() == [])  # the emitter exits after logging
            counter.n = 2
            time.sleep(10 * POLL)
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


def test_a_second_execute_during_the_run_raises_and_leaves_the_run_going():
    task = _makeTask({'A': {}}, protocol={'duration': 10.0})
    task.execute(block=False)
    try:
        with pytest.raises(RuntimeError, match="already executed"):
            task.execute(block=False)
        assert not task.stopped and task.deviceLock is not None
    finally:
        task.stop()
    assert task.getResult() == {'protocol': {'startTime': task.startTime}, 'A': 'final'}


def test_a_handler_registered_after_execute_raises():
    task = _makeTask({'A': {}})
    task.execute(block=False)
    task.stop()
    with pytest.raises(RuntimeError, match="register handlers before execute"):
        task.addPartialResultHandler(lambda result, changed: None)


@pytest.mark.parametrize(
    'protocol, expected',
    [
        ({}, None),
        ({'updateInterval': None}, None),
        ({'updateInterval': 0.05}, 0.05),
        ({'updateInterval': 1}, 1.0),
    ],
)
def test_update_interval(protocol, expected):
    task = _makeTask({'A': {}}, protocol=protocol)
    assert task.updateInterval == expected


@pytest.mark.parametrize('interval', [0, -0.05])
def test_a_non_positive_update_interval_raises(interval):
    with pytest.raises(ValueError, match="updateInterval"):
        _makeTask({'A': {}}, protocol={'updateInterval': interval})


# ---- the emitter thread ----------------------------------------------------------------------


class _CountingDeviceTask:
    """A device task whose partial result settles one more value at each call."""

    def __init__(self):
        self.n = 0

    def partialResult(self):
        """Return a partial result with one more value settled than the previous call's."""
        self.n += 1
        return Snapshot({'x': self.n})


def test_emitter_stopped_by_its_own_handler_ends_its_thread():
    calls = []

    def handler(result, changed):
        calls.append(threading.current_thread().name)
        emitter.stop()  # e.g. a handler stopping its task: returns without joining itself

    emitter = PartialResultEmitter({'A': _CountingDeviceTask()})
    emitter.start([handler], {}, POLL, "test")
    waitUntil(lambda: emitterThreads() == [])
    emitter.stop()  # from another thread: the thread has exited, so this returns at once
    assert calls == [f"{EMITTER_THREAD_PREFIX} (test)"]


def test_emitter_emits_on_its_timer():
    calls = []
    emitter = PartialResultEmitter({'A': _CountingDeviceTask()})
    emitter.start([lambda result, changed: calls.append(result)], {}, POLL, "test")
    try:
        waitUntil(lambda: len(calls) >= 3)
    finally:
        emitter.stop()
    assert emitterThreads() == []


class _BlockingDeviceTask:
    """A device task whose partialResult() blocks until released, recording when each call ends."""

    def __init__(self, events):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.events = events

    def partialResult(self):
        """Block until released; record the call's end."""
        self.entered.set()
        assert self.release.wait(TIMEOUT)
        self.events.append('device call ended')
        return None


def test_concurrent_stops_each_wait_for_the_call_in_progress():
    events = []
    dev = _BlockingDeviceTask(events)
    emitter = PartialResultEmitter({'A': dev})
    emitter.start([], {}, POLL, "test")
    assert dev.entered.wait(TIMEOUT)

    def stopper(name):
        emitter.stop()
        events.append(f'{name} returned')

    stoppers = [
        threading.Thread(target=stopper, args=(name,), daemon=True) for name in ('stop1', 'stop2')
    ]
    for t in stoppers:
        t.start()
    time.sleep(0.2)
    assert all(t.is_alive() for t in stoppers) and events == []  # both still waiting
    dev.release.set()
    for t in stoppers:
        t.join(TIMEOUT)
    assert events[0] == 'device call ended'
    assert sorted(events[1:]) == ['stop1 returned', 'stop2 returned']


def test_stop_before_start_returns_and_the_emitter_started_later_polls_nothing():
    """A Panic abort can stop the emitter while execute() is still starting it."""
    dev = _CountingDeviceTask()
    emitter = PartialResultEmitter({'A': dev})
    emitter.stop()  # before start(): returns at once
    emitter.start([], {}, POLL, "test")
    waitUntil(lambda: emitterThreads() == [])
    assert dev.n == 0


class _StartRecordingTask(_FakeDeviceTask):
    """Records in the shared cmd['log'] its start(), and at each partialResult() whether devices A
    and B had both started.
    """

    def __init__(self, dev, cmd, parentTask):
        _FakeDeviceTask.__init__(self, dev, cmd, parentTask)
        self.log = cmd['log']

    def start(self):
        """Record the start."""
        self.log['started'].add(self.dev.name())

    def partialResult(self):
        """Record whether both devices had started, then return a partial result."""
        self.log['allStartedAtPartial'].append(self.log['started'] == {'A', 'B'})
        return _FakeDeviceTask.partialResult(self)


def test_partial_results_are_requested_only_after_every_device_task_started():
    log = {'started': set(), 'allStartedAtPartial': []}
    counter = _Counter()
    counter.n = 1
    task = _makeTask(
        {'A': {'partial': counter, 'log': log}, 'B': {'log': log}},
        protocol={'duration': 10.0, 'updateInterval': POLL, 'leadTime': 10 * POLL},
        devClasses={'A': _StartRecordingTask, 'B': _StartRecordingTask},
    )
    task.execute(block=False)
    try:
        waitUntil(lambda: len(log['allStartedAtPartial']) >= 4)
    finally:
        task.stop()
    assert all(log['allStartedAtPartial'])


def test_a_failure_after_the_emitter_started_aborts_without_holding_taskLock(monkeypatch):
    """execute()'s error path stops the emitter only after releasing taskLock, which a handler call
    in progress may need.
    """
    handlerEntered = threading.Event()
    counter = _Counter()
    counter.n = 1
    task = _makeTask(
        {'A': {'partial': counter}}, protocol={'duration': 10.0, 'updateInterval': POLL}
    )

    def handler(result, changed):
        handlerEntered.set()
        task.isDone()  # takes taskLock

    startEmitter = task._partialEmitter.start

    def failAfterTheHandlerEntered(*args):
        startEmitter(*args)
        assert handlerEntered.wait(TIMEOUT)
        raise RuntimeError("failure after the emitter started")

    task.addPartialResultHandler(handler)
    monkeypatch.setattr(task._partialEmitter, 'start', failAfterTheHandlerEntered)
    errors = []

    def execute():
        try:
            task.execute(block=False)
        except RuntimeError as exc:
            errors.append(exc)

    executor = threading.Thread(target=execute, daemon=True)
    executor.start()
    executor.join(TIMEOUT)
    assert not executor.is_alive()  # a join of the emitter under taskLock would deadlock
    assert [str(e) for e in errors] == ["failure after the emitter started"]
    assert task.stopped and emitterThreads() == []


class _NeverDoneTask(_FakeDeviceTask):
    """A device task that never finishes and records its stop() calls."""

    def __init__(self, *args):
        _FakeDeviceTask.__init__(self, *args)
        self.stops = []

    def isDone(self):
        """Return False: the task never finishes."""
        return False

    def stop(self, abort=False):
        """Record the call's *abort*."""
        self.stops.append(abort)


def test_timeout_aborts_promptly_while_a_handler_calls_isDone(caplog):
    counter = _Counter()
    counter.n = 1
    task = _makeTask(
        {'A': {'partial': counter}},
        protocol={'duration': 0.0, 'timeout': 0.2, 'updateInterval': POLL},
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
        assert time.perf_counter() - t0 < 5.0  # a deadlock would hang; nothing else takes seconds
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
        time.sleep(0.05)
    finally:
        task.stop()
    assert handler.calls == [] and task.tasks['A'].partialCalls == 0


def test_emitter_delivers_on_its_timer():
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


def test_blocking_execute_returns_while_a_handler_calls_isDone():
    calls = []
    task = _makeTask(
        {'A': {'partial': _partial(1)}}, protocol={'duration': 0.3, 'updateInterval': POLL}
    )

    def handler(result, changed):
        calls.append(task.isDone())  # takes taskLock, which the blocking execute() must not hold

    task.addPartialResultHandler(handler)
    errors = []

    def execute():
        try:
            task.execute(processEvents=False)
        except Exception as exc:
            errors.append(exc)

    executor = threading.Thread(target=execute, daemon=True)
    executor.start()
    executor.join(TIMEOUT)
    assert not executor.is_alive()
    assert errors == []
    assert calls and calls[0] is False
    assert task.result == {'protocol': {'startTime': task.startTime}, 'A': 'final'}
    assert emitterThreads() == []


def _runningTask(handler):
    """Return (task, counter): a running task whose device has settled one value, delivering to
    *handler*.
    """
    counter = _Counter()
    counter.n = 1
    task = _makeTask(
        {'A': {'partial': counter}}, protocol={'duration': 10.0, 'updateInterval': POLL}
    )
    task.addPartialResultHandler(handler)
    task.execute(block=False)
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
    assert calls[0]['protocol'] == task.result['protocol']  # partial and final agree
    t0 = time.perf_counter()
    task.stop()
    assert time.perf_counter() - t0 < 5.0  # a self-join would hang


def test_handler_calling_isDone_and_stop_does_not_stall_stop():
    entered, release = threading.Event(), threading.Event()
    got = []

    def handler(result, changed):
        entered.set()
        assert release.wait(TIMEOUT)
        got.append(task.isDone())
        task.stop()
        got.append(task.result)

    task, counter = _runningTask(handler)
    assert entered.wait(TIMEOUT)
    stopper = threading.Thread(target=task.stop, daemon=True)
    stopper.start()
    time.sleep(0.05)
    assert stopper.is_alive()  # waits for the handler call in progress...
    assert task.taskLock.tryLock()  # ...without holding taskLock
    task.taskLock.unlock()
    release.set()
    stopper.join(TIMEOUT)
    assert not stopper.is_alive()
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
    time.sleep(10 * POLL)
    assert len(handler.calls) == 1
