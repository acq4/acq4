"""Shared stand-ins and waits for tests that run tasks: a Manager fake, polling, reader and emitter threads."""
import threading
import time

from acq4.drivers.nidaq.SuperTask import READER_THREAD_PREFIX
from acq4.Manager import EMITTER_THREAD_PREFIX
from acq4.util.partial_results import SettlementMixin

TIMEOUT = 10.0


class Snapshot(SettlementMixin):
    """A partial result that is only its settlement: {component: settled values}."""

    def __init__(self, settled, complete=False):
        self._initSettlement(settled, complete)


class FakeDevice:
    """A device whose createTask() makes a *taskClass*(dev, cmd, parentTask); None for no task interface."""

    def __init__(self, name, taskClass):
        self._name = name
        self.taskClass = taskClass

    def name(self):
        return self._name

    def createTask(self, cmd, parentTask):
        if self.taskClass is None:
            return None
        return self.taskClass(self, cmd, parentTask)


class FakeManager:
    """The parts of Manager used by Device.__init__, device tasks and Manager.Task."""

    class _Halt:
        def check(self):
            pass

        def add_abort_callback(self, *args, **kwargs):
            pass

    class _Locker:
        def lock(self):
            pass

        def unlock(self):
            pass

    def __init__(self, devices=()):
        self.devices = {d.name(): d for d in devices}
        self.globalHalt = self._Halt()

    def declareInterface(self, name, interfaces, obj):
        if 'device' in interfaces or name not in self.devices:
            self.devices[name] = obj

    def getDevice(self, name):
        return self.devices[name]

    def reserveDevices(self, devices, timeout=10.0, reserver=None):
        return self._Locker()

    def _taskStarted(self, task):
        pass

    def _taskFinished(self, task):
        pass


def waitUntil(condition, timeout=TIMEOUT):
    deadline = time.time() + timeout
    while not condition():
        assert time.time() < deadline, "timed out waiting"
        time.sleep(1e-3)


def readerThreads():
    """Live SuperTask chunk reader threads."""
    return [t for t in threading.enumerate() if t.name.startswith(READER_THREAD_PREFIX)]


def emitterThreads():
    """Live Manager.Task partial-result emitter threads."""
    return [t for t in threading.enumerate() if t.name.startswith(EMITTER_THREAD_PREFIX)]
