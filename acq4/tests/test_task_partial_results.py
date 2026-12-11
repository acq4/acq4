"""Manager.Task partial-result API and emitter thread, with a stand-in manager and fake device tasks."""

import logging
import threading
import time

import pytest

import acq4.Manager as managerModule
from acq4.Manager import Task
from acq4.devices.Device import DeviceTask
from acq4.tests.task_fakes import FakeDevice, FakeManager, Snapshot, emitterThreads, waitUntil
from acq4.util.partial_results import (
    EMITTER_THREAD_PREFIX,
    PartialRun,
    SettleSpec,
    partialFailureMessage,
)

TIMEOUT = 5.0


class _FakeDeviceTask(DeviceTask):
    """Partial result: cmd['partial'] (a value, or a callable giving one); cmd['partialError'] raises."""

    def __init__(self, dev, cmd, parentTask):
        DeviceTask.__init__(self, dev, cmd, parentTask)
        self.partial = cmd.get('partial')
        self.partialError = cmd.get('partialError')
        self.specs = cmd.get('specs', {})
        self.partialCalls = 0
        self.partialThreads = set()

    def partialResult(self):
        self.partialCalls += 1
        self.partialThreads.add(threading.current_thread().name)
        if self.partialError is not None:
            raise self.partialError
        return self.partial() if callable(self.partial) else self.partial

    def settleSpecs(self):
        if isinstance(self.specs, Exception):
            raise self.specs
        return self.specs

    def getResult(self):
        return 'final'


class _PlainDeviceTask(DeviceTask):
    """Uses DeviceTask's default partialResult() and settleSpecs()."""


def _partial(n=0):
    return Snapshot({'x': n})


def _run(task, handlers, startTime=None):
    """A run of *task*'s devices, emitting when the test calls emit(), as its thread would."""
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
        self.threads = []
        self.fail = fail  # number of upcoming calls that raise

    def __call__(self, result):
        self.calls.append(result)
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
    _run(task, [handler], startTime=12.5).emit()

    assert handler.calls == [{'protocol': {'startTime': 12.5}, 'A': objA}]
    assert handler.calls[0]['A'] is objA


def test_every_handler_called_in_order():
    order = []
    task = _makeTask({'A': {'partial': _partial(1)}})
    _run(task, [lambda r: order.append('first'), lambda r: order.append('second')]).emit()
    assert order == ['first', 'second']


def test_emission_skipped_until_some_settlement_changes():
    counter = _Counter()
    task = _makeTask({'A': {'partial': counter}, 'B': {}})
    handler = _Recorder()
    run = _run(task, [handler])
    for n in (0, 0, 1, 1, 1, 5):
        counter.n = n
        run.emit()
    assert [call['A'].settlement() for call in handler.calls] == [{'x': 0}, {'x': 1}, {'x': 5}]


def test_no_emission_without_device_partials():
    task = _makeTask({'A': {}, 'C': {}}, devClasses={'C': _PlainDeviceTask})
    handler = _Recorder()
    _run(task, [handler]).emit()
    assert handler.calls == []


def test_failing_handler_is_disabled_for_the_run_and_reported_once(caplog):
    counter = _Counter()
    task = _makeTask({'A': {'partial': counter}})
    bad = _Recorder(fail=100)
    good = _Recorder()
    run = _run(task, [bad, good])

    with caplog.at_level(logging.ERROR, logger='acq4'):
        for n in range(4):
            counter.n = n
            run.emit()  # must not raise
    assert len(bad.calls) == 1
    assert len(good.calls) == 4
    assert len(run.errors) == 1
    msg = run.errors[0]
    assert repr(bad) in msg and 'handler failure' in msg
    assert [r.getMessage() for r in caplog.records] == [msg]
    assert caplog.records[0].exc_info is not None


def test_failing_device_is_disabled_for_the_run_and_reported_once(caplog):
    counter = _Counter()
    task = _makeTask(
        {'A': {'partial': counter}, 'B': {'partialError': RuntimeError("broken device")}}
    )
    handler = _Recorder()
    run = _run(task, [handler])

    with caplog.at_level(logging.ERROR, logger='acq4'):
        for n in range(3):
            counter.n = n
            run.emit()

    assert task.tasks['B'].partialCalls == 1
    assert [sorted(c) for c in handler.calls] == [['A', 'protocol']] * 3
    assert len(run.errors) == 1
    assert "device 'B'" in run.errors[0] and 'broken device' in run.errors[0]
    assert len([r for r in caplog.records if 'broken device' in r.getMessage()]) == 1


def test_the_only_device_failing_still_reaches_the_handlers(caplog):
    """The error goes out with an emission that holds only 'protocol'."""
    task = _makeTask({'A': {'partialError': RuntimeError("broken device")}})
    handler = _Recorder()
    run = _run(task, [handler], startTime=1.0)
    with caplog.at_level(logging.ERROR, logger='acq4'):
        run.emit()
        run.emit()
    assert handler.calls == [{'protocol': {'startTime': 1.0}}]
    assert len(run.errors) == 1 and [r.getMessage() for r in caplog.records] == run.errors


def test_the_next_execute_reenables_disabled_handlers_and_devices(caplog):
    counter = _Counter()
    task = _makeTask(
        {'A': {'partial': counter}, 'B': {'partialError': RuntimeError("broken device")}},
        protocol={'duration': 10.0, 'updateInterval': 30.0},
    )
    flaky = _Recorder(fail=1)
    good = _Recorder()
    task.addPartialResultHandler(flaky)
    task.addPartialResultHandler(good)

    def goodSaw(n):
        return len(good.calls) > 0 and good.calls[-1]['A'].settlement()['x'] == n

    with caplog.at_level(logging.ERROR, logger='acq4'):
        for run in range(2):
            task.execute(block=False)
            try:
                for n in (1, 2):
                    counter.n = 10 * run + n
                    task.notifyPartialData()
                    waitUntil(lambda: goodSaw(counter.n))
            finally:
                task.stop()
            assert task.tasks['B'].partialCalls == run + 1
            assert len(task.partialResultErrors) == 2 - run  # B's, and in the first run flaky's
    assert [call['A'].settlement()['x'] for call in flaky.calls] == [1, 11, 12]
    assert len(caplog.records) == 3


def test_report_partial_failure(caplog):
    task = _makeTask({'A': {}})
    errors = task.partialResultErrors
    with caplog.at_level(logging.ERROR, logger='acq4'):
        try:
            raise ValueError("bad chunk")
        except ValueError as exc:
            task.reportPartialFailure("DAQ channel /Dev1/ai0", exc)
    assert errors == [
        "Partial results from DAQ channel /Dev1/ai0 disabled for this run: ValueError('bad chunk')"
    ]
    (record,) = caplog.records
    assert record.getMessage() == errors[0] and record.exc_info[1].args == ("bad chunk",)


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
    assert task.updateInterval() == expected


class _SpecTask(_FakeDeviceTask):
    """Records, per settleSpecs() call, the calling thread, live emitters and whether configure() ran."""

    def __init__(self, *args):
        _FakeDeviceTask.__init__(self, *args)
        self.configured = False
        self.specCalls = []

    def configure(self):
        self.configured = True

    def settleSpecs(self):
        self.specCalls.append((threading.current_thread(), emitterThreads(), self.configured))
        return _FakeDeviceTask.settleSpecs(self)


def test_settle_specs_are_collected_once_at_execute_before_the_emitter_starts():
    specA = {'primary': SettleSpec(0.0335, '10x mean downsampling'), 'command': SettleSpec(0.0)}
    task = _makeTask(
        {'A': {'specs': specA, 'partial': _partial(1)}, 'B': {'specs': {}}, 'C': {}},
        protocol={'duration': 10.0, 'updateInterval': 30.0},
        devClasses={'A': _SpecTask, 'C': _PlainDeviceTask},
    )
    task.execute(block=False)
    try:
        specs = task.settleSpecs()
        assert task.settleSpecs() == specs == {'A': specA}
        assert task.tasks['A'].specCalls == [(threading.current_thread(), [], True)]
        specs['A']['primary'] = None
        assert task.settleSpecs() == {'A': specA}
    finally:
        task.stop()


def test_settle_specs_are_empty_without_update_interval():
    task = _makeTask({'A': {'specs': {'x': SettleSpec(0.0)}}}, devClasses={'A': _SpecTask})
    task.execute(block=False)
    task.stop()
    assert task.settleSpecs() == {} and task.tasks['A'].specCalls == []


def test_a_failing_settle_spec_fails_execute(caplog):
    task = _makeTask(
        {'A': {'specs': RuntimeError('bad specs'), 'partial': _partial(1)}},
        protocol={'duration': 10.0, 'updateInterval': 30.0},
    )
    with caplog.at_level(logging.ERROR, logger='acq4'):
        with pytest.raises(RuntimeError, match='bad specs'):
            task.execute(block=False)
    assert [r.getMessage() for r in caplog.records] == [
        "==========  Error in task execution:  =============="
    ]
    assert task.partialResultErrors == [] and emitterThreads() == []


# ---- the emitter thread ----------------------------------------------------------------------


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

    def handler(result):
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
    assert task.partialResultErrors == [] and caplog.records == []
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
    counts = [c['A'].settlement()['x'] for c in handler.calls]
    assert counts == sorted(set(counts))


def test_notifications_during_an_emission_merge_into_one_wake():
    """Two DAQ boards notifying while a handler runs give one more emission, with both boards' data."""
    counter = _Counter()
    task = _makeTask(
        {'A': {'partial': counter}}, protocol={'duration': 10.0, 'updateInterval': 30.0}
    )
    entered, release = threading.Event(), threading.Event()
    seen = []

    def handler(result):
        seen.append(result['A'].settlement()['x'])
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


def test_a_failure_reported_while_nothing_settles_reaches_the_handlers_during_the_run(caplog):
    """Like a DAQ-only task whose chunked reads failed: nothing settles again, yet errors go out."""
    counter = _Counter()
    task = _makeTask(
        {'A': {'partial': counter}}, protocol={'duration': 10.0, 'updateInterval': 30.0}
    )
    seen = []
    task.addPartialResultHandler(
        lambda result: seen.append((result['A'].settlement()['x'], list(task.partialResultErrors)))
    )
    exc = RuntimeError("read failed")
    task.execute(block=False)
    try:
        counter.n = 1
        task.notifyPartialData()
        waitUntil(lambda: len(seen) == 1, timeout=TIMEOUT)
        with caplog.at_level(logging.ERROR, logger='acq4'):
            task.reportPartialFailure("DAQ 'Dev1' chunked reads", exc)
        waitUntil(lambda: len(seen) == 2, timeout=TIMEOUT)
        assert not task.isDone()
    finally:
        task.stop()
    msg = partialFailureMessage("DAQ 'Dev1' chunked reads", exc)
    assert seen == [(1, []), (1, [msg])]
    assert [r.getMessage() for r in caplog.records] == [msg]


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

    def handler(result):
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

    def handler(result):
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


def test_a_hung_handler_does_not_stall_stop_and_its_emitter_calls_nothing_more(monkeypatch, caplog):
    monkeypatch.setattr(managerModule, '_EMITTER_JOIN_TIMEOUT', 0.05)
    counter = _Counter()
    task = _makeTask(
        {'A': {'partial': counter}}, protocol={'duration': 10.0, 'updateInterval': 30.0}
    )
    entered, release = threading.Event(), threading.Event()
    hung = []

    def hangingHandler(result):
        hung.append(result['A'].settlement()['x'])
        entered.set()
        assert release.wait(TIMEOUT)

    later = _Recorder()
    task.addPartialResultHandler(hangingHandler)
    task.addPartialResultHandler(later)
    task.execute(block=False)
    try:
        counter.n = 1
        task.notifyPartialData()
        assert entered.wait(TIMEOUT)
        with caplog.at_level(logging.ERROR, logger='acq4'):
            t0 = time.perf_counter()
            task.stop()
            stopTime = time.perf_counter() - t0
            t0 = time.perf_counter()
            assert task.getResult() == {'protocol': {'startTime': task.startTime}, 'A': 'final'}
            assert time.perf_counter() - t0 < 0.04  # no second wait
        assert stopTime < 1.0
        errors = task.partialResultErrors
        assert errors == [
            "Partial results from the emitter thread disabled for this run: TimeoutError('a partial-result handler"
            " or device did not return within 0.05 s; the task was stopped without waiting for it')"
        ]
        assert [r.getMessage() for r in caplog.records] == errors
        assert len(emitterThreads()) == 1  # still in the handler

        task.execute(block=False)  # the next run, while the old emitter is still in its handler
        counter.n = 2
        task.notifyPartialData()
    finally:
        release.set()
    waitUntil(
        lambda: len(later.calls) == 1
    )  # the new run's emitter; the old one has returned and exited
    waitUntil(lambda: len(emitterThreads()) == 1)
    task.stop()
    assert hung == [1, 2]  # the old emitter called nothing more once its handler returned
    assert [c['A'].settlement()['x'] for c in later.calls] == [2]
    assert task.partialResultErrors == [] and len(errors) == 1
