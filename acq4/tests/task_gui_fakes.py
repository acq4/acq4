"""Shared stand-ins for device task dock tests: a TaskRunner fake and a wait for throttled repaints."""
from acq4.util import Qt
from acq4.util.repaint_throttle import RepaintThrottle


class FakeTaskRunner(Qt.QObject):
    """The parts of TaskRunner a device task dock uses.

    *devices* maps device names to the docks getDevice() returns (None for others); *params* holds
    the task parameters getParam() returns.
    """

    sigTaskSequenceStarted = Qt.Signal(object)
    sigTaskStarted = Qt.Signal(object)
    sigTaskFinished = Qt.Signal()
    sigTaskPaused = Qt.Signal()
    sigTaskChanged = Qt.Signal(object, object)

    def __init__(self, devices=None, params=None):
        Qt.QObject.__init__(self)
        self.devices = dict(devices or {})
        self.params = dict(params or {})

    def getDevice(self, name):
        return self.devices.get(name)

    def getParam(self, name):
        return self.params[name]


def waitPainted(qtbot, gui):
    """Wait until none of *gui*'s repaint throttles has a repaint pending."""
    throttles = gui.findChildren(RepaintThrottle)
    assert throttles, "gui has no repaint throttles"
    qtbot.waitUntil(lambda: not any(t.isPending() for t in throttles), timeout=1000)
