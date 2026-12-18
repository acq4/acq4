"""Manager.Task partial-result API and emitter thread, with a stand-in manager and fake device tasks."""

import logging
import threading
import time

import pytest

import acq4.Manager
from acq4.Manager import EMITTER_THREAD_PREFIX, PartialResultEmitter, Task
from acq4.devices.Device import DeviceTask
from acq4.tests.task_fakes import FakeDevice, FakeManager, Snapshot, emitterThreads, waitUntil

TIMEOUT = 5.0
POLL = 0.01  # s; update interval of the tests that run the emitter


class _FakeDeviceTask(DeviceTask):
    """Partial result: cmd['partial'] (a value, or a callable giving one); cmd['partialError'] raises."""

    def __init__(self, dev, cmd, parentTask):
        DeviceTask.__init__(self, dev, cmd, parentTask)
        self.partial = cmd.get('partial')
        self.partialError = cmd.get('partialError')
        self.partialCalls = 0
        self.partialThreads = set()
        self.emittersAtConfigure = []  # number of live emitter threads at each configure()

    def configure(self):
        """Record how many emitter threads are alive."""
        self.emittersAtConfigure.append(len(emitterThreads()))

    def partialResult(self):
        """Return cmd['partial'] (called if callable), or raise cmd['partialError']; count the call."""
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


def _run(task, handlers, startTime=None):
    """An emitter for *task*'s devices, delivering when the test calls pollAndDeliver(), as its thread would."""
    run = PartialResultEmitter(task.tasks, handlers)
    run.startTime = startTime
    return run


def _makeTask(devCmds, protocol=None, devClasses=None):
    """Return a Manager.Task over FakeDevices named as in *devCmds* (task class from *devClasses*, default _FakeDeviceTask)."""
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
    """A partial-result handler recording each call's result, changed set and thread; it can be made to raise."""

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
    _run(task, [handler], startTime=12.5).pollAndDeliver()

    assert handler.calls == [{'protocol': {'startTime': 12.5}, 'A': objA}]
    assert handler.calls[0]['A'] is objA
    assert handler.changed == [frozenset({'A'})]


def test_every_handler_called_in_order():
    order = []
    task = _makeTask({'A': {'partial': _partial(1)}})
    _run(task, [lambda r, c: order.append('first'), lambda r, c: order.append('second')]).pollAndDeliver()
    assert order == ['first', 'second']


def test_no_handler_is_called_once_a_handler_stopped_the_run():
    order = []
    task = _makeTask({'A': {'partial': _partial(1)}})

    def stopper(result, changed):
        order.append('stopper')
        run.stop()  # e.g. a handler stopping its task

    run = _run(task, [stopper, lambda r, c: order.append('second')])
    run.pollAndDeliver()
    assert order == ['stopper']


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
    """Return the log records of partial results ending on an exception."""
    return [r for r in caplog.records if r.getMessage().endswith(": partial results stopped for this run")]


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


def test_the_next_execute_restarts_partial_results_after_a_failure(caplog):
    counter = _Counter()
    task = _makeTask({'A': {'partial': counter}}, protocol={'duration': 10.0, 'updateInterval': POLL})
    flaky = _Recorder(fail=1)
    task.addPartialResultHandler(flaky)

    with caplog.at_level(logging.ERROR, logger='acq4'):
        for run in range(2):
            counter.n = 10 * run + 1
            task.execute(block=False)
            try:
                if run == 0:
                    waitUntil(lambda: emitterThreads() == [])
                else:
                    for n in (11, 12):
                        counter.n = n
                        waitUntil(lambda: flaky.calls[-1]['A'].settlement.counts['x'] == n)
            finally:
                task.stop()
    assert [call['A'].settlement.counts['x'] for call in flaky.calls] == [1, 11, 12]
    assert len(_failureRecords(caplog)) == 1


@pytest.mark.parametrize(
    'protocol, expected',
    [({}, None), ({'updateInterval': None}, None), ({'updateInterval': 0.05}, 0.05), ({'updateInterval': 1}, 1.0)],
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
        run.stop()  # e.g. a handler stopping its task: returns without joining itself

    run = PartialResultEmitter({'A': _CountingDeviceTask()}, [handler])
    run.start(0.0, POLL, "test")
    waitUntil(lambda: emitterThreads() == [])
    run.stop()  # from another thread: the thread has exited, so this returns at once
    assert calls == [f"{EMITTER_THREAD_PREFIX} (test)"]


def test_emitter_emits_on_its_timer():
    calls = []
    run = PartialResultEmitter({'A': _CountingDeviceTask()}, [lambda result, changed: calls.append(result)])
    run.start(0.0, POLL, "test")
    try:
        waitUntil(lambda: len(calls) >= 3)
    finally:
        run.stop()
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
    run = PartialResultEmitter({'A': dev}, [])
    run.start(0.0, POLL, "test")
    assert dev.entered.wait(TIMEOUT)

    def stopper(name):
        run.stop()
        events.append(f'{name} returned')

    stoppers = [threading.Thread(target=stopper, args=(name,), daemon=True) for name in ('stop1', 'stop2')]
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
    run = PartialResultEmitter({'A': dev}, [])
    run.stop()  # before start(): returns at once
    run.start(0.0, POLL, "test")
    waitUntil(lambda: emitterThreads() == [])
    assert dev.n == 0


class _StartRecordingTask(_FakeDeviceTask):
    """Records in the shared cmd['log'] its start(), and at each partialResult() whether devices A and B had both started."""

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
    """execute()'s error path stops the emitter only after releasing taskLock, which a handler call in progress may need."""
    handlerEntered = threading.Event()
    counter = _Counter()
    counter.n = 1
    task = _makeTask({'A': {'partial': counter}}, protocol={'duration': 10.0, 'updateInterval': POLL})

    def handler(result, changed):
        handlerEntered.set()
        task.isDone()  # takes taskLock

    def failAfterTheHandlerEntered():
        assert handlerEntered.wait(TIMEOUT)
        raise RuntimeError("failure after the emitter started")

    task.addPartialResultHandler(handler)
    monkeypatch.setattr(task, '_warnIfUpdateIntervalTooLong', failAfterTheHandlerEntered)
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


def test_execute_stops_the_previous_runs_emitter_before_configuring():
    counter = _Counter()
    task = _makeTask({'A': {'partial': counter}}, protocol={'duration': 10.0, 'updateInterval': POLL})
    handler = _Recorder()
    task.addPartialResultHandler(handler)
    counter.n = 1
    task.execute(block=False)
    try:
        waitUntil(lambda: handler.calls)
        (first,) = emitterThreads()
        task.execute(block=False)  # the first run was never stopped
        assert not first.is_alive()
        assert len(emitterThreads()) == 1
        assert task.tasks['A'].emittersAtConfigure == [0, 0]
    finally:
        task.stop()


def _runningTask(handler):
    """Return (task, counter): a running task whose device has settled one value, delivering to *handler*."""
    counter = _Counter()
    counter.n = 1
    task = _makeTask({'A': {'partial': counter}}, protocol={'duration': 10.0, 'updateInterval': POLL})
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
    t0 = time.perf_counter()
    task.stop()
    assert time.perf_counter() - t0 < 5.0  # a self-join would hang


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


# ---- the warning when requested partial results cannot arrive ---------------------------------


@pytest.fixture
def noSlowIntervalsWarnedYet(monkeypatch):
    """Forget the (interval, duration) pairs already warned about in this process."""
    monkeypatch.setattr(acq4.Manager, '_warnedSlowUpdateIntervals', set())


def _warningsOfRuns(caplog, protocols):
    """Execute and abort a new task per protocol in *protocols*; return [(task id, warning messages)]."""
    runs = []
    for protocol in protocols:
        task = _makeTask({'A': {}}, protocol=protocol)
        with caplog.at_level(logging.WARNING, logger='acq4'):
            caplog.clear()
            task.execute(block=False)
            task.stop(abort=True)
        runs.append((task.id, [r.getMessage() for r in caplog.records]))
    return runs


def _slowIntervalWarning(taskId, interval, duration):
    """Return the warning logged for Task[*taskId*] whose *interval* is not shorter than its *duration*."""
    return (
        f"Task[{taskId}]: the partial-result update interval ({interval:g} s) is not shorter than"
        f" the task ({duration:g} s); no partial results will arrive before it ends."
    )


@pytest.mark.parametrize('interval, warned', [(0.5, True), (1.0, True), (0.05, False)])
def test_an_update_interval_not_shorter_than_the_task_is_warned_at_start(caplog, noSlowIntervalsWarnedYet, interval, warned):
    ((taskId, messages),) = _warningsOfRuns(caplog, [{'duration': 0.5, 'updateInterval': interval}])
    assert messages == ([_slowIntervalWarning(taskId, interval, 0.5)] if warned else [])


def test_a_loop_or_sequence_is_warned_once_per_interval_and_duration(caplog, noSlowIntervalsWarnedYet):
    slow, other = {'duration': 0.5, 'updateInterval': 1.0}, {'duration': 0.2, 'updateInterval': 1.0}
    runs = _warningsOfRuns(caplog, [slow, slow, other, slow, other])
    assert [messages for _, messages in runs] == [
        [_slowIntervalWarning(runs[0][0], 1.0, 0.5)],
        [],
        [_slowIntervalWarning(runs[2][0], 1.0, 0.2)],
        [],
        [],
    ]
