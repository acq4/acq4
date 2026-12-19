"""TestPulseThread pause()/resume() and PatchClamp.testPulsePaused(), with fake devices and tasks."""

import logging
import threading
import time
from types import SimpleNamespace

import pytest

from acq4.devices.PatchClamp import testpulse
from acq4.devices.PatchClamp.patchclamp import PatchClamp
from acq4.tests.task_fakes import waitUntil
from acq4.util import Qt


class _FakeClamp:
    """The parts of PatchClamp that TestPulseThread.__init__ and runOnce() use."""

    logger = logging.getLogger(__name__)
    testPulseConfig = {}

    def name(self):
        return 'Clamp1'

    def getDAQName(self, channel):
        return 'DAQ'

    def getMode(self):
        return 'VC'

    def getHolding(self, mode):
        return 0.0

    def testPulsePostProcessing(self, tp):
        return tp


class _FakeTask:
    """Stands in for the test pulse's Manager.Task, recording the calls runOnce() makes."""

    def __init__(self, events, onReserve=None):
        self.events = events
        self.onReserve = onReserve
        self.done = threading.Event()

    def reserveDevices(self, reserver=None):
        self.events.append('reserve')
        if self.onReserve is not None:
            self.onReserve()

    def releaseDevices(self):
        self.events.append('release')

    def execute(self):
        self.events.append('execute')

    def isDone(self):
        return self.done.is_set()


@pytest.fixture
def thread(monkeypatch):
    Qt.QApplication.instance() or Qt.QApplication([])
    monkeypatch.setattr(testpulse, 'getManager', lambda: None)
    thread = testpulse.TestPulseThread(_FakeClamp(), {'autoBiasEnabled': False})
    yield thread
    thread.stop()


def startLoop(thread, runs):
    """Run *thread*'s run() loop on a Python thread, with a runOnce() that appends to *runs*."""
    thread.runOnce = lambda checkStop=False: (runs.append(1), time.sleep(0.005))
    worker = threading.Thread(target=thread.run, daemon=True)
    worker.start()
    return worker


def test_pause_holds_the_loop_until_every_pause_is_resumed(thread):
    runs = []
    worker = startLoop(thread, runs)
    waitUntil(lambda: len(runs) > 2)
    thread.pause()
    thread.pause()
    count = len(runs)
    time.sleep(0.1)
    assert len(runs) == count
    thread.resume()
    time.sleep(0.05)
    assert len(runs) == count and thread.isPaused()
    thread.resume()
    waitUntil(lambda: len(runs) > count)
    with pytest.raises(RuntimeError, match='not paused'):
        thread.resume()
    thread.stop()
    worker.join(5)
    assert not worker.is_alive()


def test_stop_ends_a_paused_loop(thread):
    runs = []
    worker = startLoop(thread, runs)
    waitUntil(lambda: runs)
    thread.pause()
    thread.stop()
    worker.join(5)
    assert not worker.is_alive()


def test_pulse_reserving_after_a_pause_began_gives_the_devices_up_unused(thread):
    """A pause() that lands while runOnce() waits for its reservation wins the race."""
    events = []
    task = _FakeTask(events, onReserve=thread.pause)
    thread.createTask = lambda params: task
    thread.runOnce()
    assert events == ['reserve', 'release']  # never executed
    assert thread._testPulsesToProcess.empty()
    assert not thread._pulseRunning
    thread.resume()


def test_test_pulse_paused_waits_for_a_running_pulse(thread):
    events = []
    task = _FakeTask(events)
    thread.createTask = lambda params: task
    thread._makeTpResult = lambda t: events.append('result') or 'tp'
    pulse = threading.Thread(target=thread.runOnce, daemon=True)
    pulse.start()
    waitUntil(lambda: 'execute' in events)

    clamp = SimpleNamespace(_testPulseThread=thread)
    entered = threading.Event()

    def pauseAndRecord():
        with PatchClamp.testPulsePaused(clamp):
            events.append('paused')
            entered.set()

    pauser = threading.Thread(target=pauseAndRecord, daemon=True)
    pauser.start()
    time.sleep(0.05)
    assert not entered.is_set()  # the pulse is still running
    task.done.set()
    assert entered.wait(5)
    pauser.join(5)
    pulse.join(5)
    assert events == ['reserve', 'execute', 'release', 'result', 'paused']
    assert thread._testPulsesToProcess.get_nowait() == 'tp'
    assert not thread.isPaused()
