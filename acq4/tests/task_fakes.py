"""Shared stand-ins and waits for tests that run tasks: a Manager fake, polling, emitter threads."""

import threading
import time

from acq4.Manager import EMITTER_THREAD_PREFIX
from acq4.util.partial_results import Settlement

TIMEOUT = 10.0


class Snapshot:
    """A partial result that is only its settlement: {component: settled values}."""

    def __init__(self, settled, complete=False):
        self.settlement = Settlement(settled, complete)


class FakeDevice:
    """A device whose createTask() makes a *taskClass*(dev, cmd, parentTask); None for no task
    interface.
    """

    def __init__(self, name, taskClass):
        self._name = name
        self.taskClass = taskClass

    def name(self):
        """Return the device name."""
        return self._name

    def createTask(self, cmd, parentTask):
        """Return a new *taskClass* task for *cmd*, or None if the device has no task interface."""
        if self.taskClass is None:
            return None
        return self.taskClass(self, cmd, parentTask)


class FakeManager:
    """The parts of Manager used by Device.__init__, device tasks and Manager.Task."""

    class _Halt:
        """A global halt (Panic Lock) that is never engaged."""

        def check(self):
            """Do nothing: the halt is never engaged."""

        def add_abort_callback(self, *args, **kwargs):
            """Do nothing: no abort ever happens."""

    class _Locker:
        """A device reservation that holds nothing."""

        def lock(self):
            """Do nothing."""

        def unlock(self):
            """Do nothing."""

    def __init__(self, devices=()):
        self.devices = {d.name(): d for d in devices}
        self.globalHalt = self._Halt()

    def declareInterface(self, name, interfaces, obj):
        """Register *obj* under *name*, as Device.__init__ does through the Manager."""
        if 'device' in interfaces or name not in self.devices:
            self.devices[name] = obj

    def getDevice(self, name):
        """Return the device registered as *name*."""
        return self.devices[name]

    def reserveDevices(self, devices, timeout=10.0, reserver=None):
        """Return a reservation that holds nothing."""
        return self._Locker()

    def _taskStarted(self, task):
        """Do nothing: no task registry."""

    def _taskFinished(self, task):
        """Do nothing: no task registry."""


def waitUntil(condition, timeout=TIMEOUT):
    """Poll *condition* every millisecond until it is true; fail the test after *timeout* s."""
    deadline = time.time() + timeout
    while not condition():
        assert time.time() < deadline, "timed out waiting"
        time.sleep(1e-3)


def emitterThreads():
    """Live Manager.Task partial-result emitter threads."""
    return [t for t in threading.enumerate() if t.name.startswith(EMITTER_THREAD_PREFIX)]
