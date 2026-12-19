"""Manager.Task.stopEarly(), with a stand-in manager and fake device tasks."""

import time

import pytest

from acq4.Manager import Task
from acq4.devices.Device import DeviceTask
from acq4.tests.task_fakes import FakeDevice, FakeManager, Snapshot, emitterThreads, waitUntil

EVENTS = []


class _CountingManager(FakeManager):
    """FakeManager that counts device reservations held."""

    class _Locker:
        def __init__(self, manager):
            self.manager = manager

        def lock(self):
            self.manager.locked += 1

        def unlock(self):
            self.manager.locked -= 1

    def __init__(self, devices):
        FakeManager.__init__(self, devices)
        self.locked = 0

    def reserveDevices(self, devices, timeout=10.0, reserver=None):
        return self._Locker(self)


class _RecordingTask(DeviceTask):
    supportsEarlyStop = True

    def __init__(self, dev, cmd, parentTask):
        DeviceTask.__init__(self, dev, cmd, parentTask)
        self.done = cmd.get('done', False)
        self.polls = 0

    def isDone(self):
        return self.done

    def stop(self, abort=False):
        EVENTS.append(('stop', self.dev.name(), abort))
        self.done = True

    def getResult(self):
        return self.dev.name()

    def partialResult(self):
        self.polls += 1
        return Snapshot({'x': self.polls})


class _TimingTask(_RecordingTask):
    """Stands in for NiDAQ.Task: owns acquisition timing and truncates in stopEarly()."""

    def __init__(self, dev, cmd, parentTask):
        _RecordingTask.__init__(self, dev, cmd, parentTask)
        self.earlyInfo = cmd.get('earlyInfo', {'numPtsAcquired': 123, 'stopTime': 0.0})
        self.error = cmd.get('error')

    def stopEarly(self):
        EVENTS.append(('stopEarly', self.dev.name(), len(emitterThreads())))
        self.done = True
        if self.error is not None:
            raise self.error
        return self.earlyInfo


class _UnsupportedTask(_RecordingTask):
    supportsEarlyStop = False


class _PlainTask(DeviceTask):
    """Inherits DeviceTask's supportsEarlyStop (False)."""


@pytest.fixture(autouse=True)
def clearEvents():
    del EVENTS[:]
    yield
    waitUntil(lambda: emitterThreads() == [])


def makeTask(devs, **protocol):
    devices = [FakeDevice(name, cls) for name, (cls, _) in devs.items()]
    protocol = {'duration': 10.0, **protocol}
    command = {'protocol': protocol, **{name: cmd for name, (_, cmd) in devs.items()}}
    dm = _CountingManager(devices)
    return Task(dm, command), dm


def test_timing_tasks_stop_early_before_any_stop():
    task, dm = makeTask({'DAQ': (_TimingTask, {}), 'Clamp': (_RecordingTask, {})})
    task.execute(block=False)
    assert not task.isDone()
    assert task.stopEarly() is True
    assert EVENTS[0] == ('stopEarly', 'DAQ', 0)
    assert sorted(EVENTS[1:]) == [('stop', 'Clamp', False), ('stop', 'DAQ', False)]
    assert task.isDone()
    result = task.getResult()
    assert result['protocol']['stoppedEarly'] is True
    assert result['protocol']['numPtsAcquired'] == {'DAQ': 123}
    assert result['protocol']['stopTime'] == task.stopTime == 0.0  # the device-reported time
    assert result['DAQ'] == 'DAQ' and result['Clamp'] == 'Clamp'
    assert dm.locked == 0


def test_earliest_device_stop_time_is_published():
    task, dm = makeTask(
        {
            'DAQ': (_TimingTask, {'earlyInfo': {'numPtsAcquired': 10, 'stopTime': 5.0}}),
            'DAQ2': (_TimingTask, {'earlyInfo': {'numPtsAcquired': 12, 'stopTime': 3.0}}),
            'Idle': (_TimingTask, {'earlyInfo': None}),
        }
    )
    task.execute(block=False)
    assert task.stopEarly() is True
    protocol = task.getResult()['protocol']
    assert protocol['numPtsAcquired'] == {'DAQ': 10, 'DAQ2': 12}
    assert protocol['stopTime'] == task.stopTime == 3.0


@pytest.mark.parametrize('done', [False, True], ids=['running', 'finished'])
def test_stop_by_another_thread_after_is_done_leaves_the_task_stopped(done, monkeypatch):
    """stop()/abort() landing between stopEarly()'s isDone() and its taskLock wins."""
    task, dm = makeTask({'DAQ': (_TimingTask, {})})
    task.execute(block=False)

    def isDone():
        task.abort()
        return done

    monkeypatch.setattr(task, 'isDone', isDone)
    assert task.stopEarly() is False
    assert not any(e[0] == 'stopEarly' for e in EVENTS)
    assert task.result is None and dm.locked == 0


def test_partial_results_end_before_devices_stop_early():
    task, dm = makeTask({'DAQ': (_TimingTask, {})}, updateInterval=0.005)
    calls = []
    task.addPartialResultHandler(lambda result, changed: calls.append(result))
    task.execute(block=False)
    waitUntil(lambda: len(calls) >= 2)
    assert task.stopEarly() is True
    assert EVENTS[0] == ('stopEarly', 'DAQ', 0)  # the emitter thread had exited
    n = len(calls)
    time.sleep(0.03)
    assert len(calls) == n


def test_untruncated_timing_task_records_stopped_early_false():
    task, dm = makeTask({'DAQ': (_TimingTask, {'earlyInfo': None})})
    task.execute(block=False)
    assert task.stopEarly() is False
    assert task.getResult()['protocol'] == {'startTime': task.startTime, 'stoppedEarly': False}


@pytest.mark.parametrize('cls', [_UnsupportedTask, _PlainTask])
@pytest.mark.parametrize('done', [False, True], ids=['running', 'finished'])
def test_unsupported_device_raises_before_stopping_anything(cls, done):
    task, dm = makeTask(
        {'DAQ': (_TimingTask, {'done': done}), 'Camera': (cls, {})},
        duration=0.0 if done else 10.0,
        updateInterval=0.005,
    )
    task.execute(block=False)
    with pytest.raises(RuntimeError, match=r"\['Camera'\] cannot truncate"):
        task.stopEarly()
    assert EVENTS == []
    assert not task.stopped and dm.locked == 1
    assert len(emitterThreads()) == 1  # partial results go on
    task.abort()
    assert dm.locked == 0


def test_not_started_raises():
    task, dm = makeTask({'DAQ': (_TimingTask, {})})
    with pytest.raises(RuntimeError, match="not been started"):
        task.stopEarly()


def test_finished_task_is_stopped_normally():
    task, dm = makeTask(
        {'DAQ': (_TimingTask, {'done': True}), 'Clamp': (_RecordingTask, {'done': True})},
        duration=0.0,
    )
    task.execute(block=False)
    assert task.isDone()
    assert task.stopEarly() is False
    assert not any(e[0] == 'stopEarly' for e in EVENTS)
    assert task.getResult()['protocol']['stoppedEarly'] is False


def test_stopped_task_is_left_as_it_is():
    task, dm = makeTask({'DAQ': (_TimingTask, {})})
    task.execute(block=False)
    task.abort()
    del EVENTS[:]
    assert task.stopEarly() is False
    assert EVENTS == [] and task.result is None


def test_timed_out_task_raises_and_is_aborted():
    task, dm = makeTask({'DAQ': (_TimingTask, {})}, timeout=0.001)
    task.execute(block=False)
    time.sleep(0.01)
    with pytest.raises(RuntimeError, match="timed out"):
        task.stopEarly()
    assert EVENTS == [('stop', 'DAQ', True)]
    assert task.result is None and dm.locked == 0


def test_failing_stop_early_aborts_the_task():
    task, dm = makeTask(
        {'DAQ': (_TimingTask, {'error': OSError("DAQ gone")}), 'Clamp': (_RecordingTask, {})}
    )
    task.execute(block=False)
    with pytest.raises(OSError, match="DAQ gone"):
        task.stopEarly()
    assert ('stop', 'Clamp', True) in EVENTS and ('stop', 'DAQ', True) in EVENTS
    assert task.result is None and dm.locked == 0


def test_stop_early_inside_a_partial_handler_raises():
    task, dm = makeTask({'DAQ': (_TimingTask, {})}, updateInterval=0.005)
    errors = []

    def handler(result, changed):
        try:
            task.stopEarly()
        except RuntimeError as exc:
            errors.append(exc)

    task.addPartialResultHandler(handler)
    task.execute(block=False)
    waitUntil(lambda: errors)
    assert 'partial-result handler' in str(errors[0])
    assert EVENTS == [] and not task.stopped
    assert task.stopEarly() is True
