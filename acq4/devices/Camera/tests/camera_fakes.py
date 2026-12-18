"""Fakes for CameraTask partial-result tests: frames, frame futures, a synthetic DAQ result, a task
builder.
"""

import copy
import logging

import numpy as np

from acq4.devices.Camera.Camera import CameraTask
from acq4.devices.tests.daq_result_fakes import FakeDaqRun

RATE = 10_000.0
NPTS = 2000


class FakeFrame:
    """A camera Frame stand-in: data filled with its *index*, and info with its *time*.

    dataReads counts the calls of data(), so tests can tell whether a result read the image data.
    """

    def __init__(self, index, time, shape=(4, 3)):
        self._data = np.full(shape, index, dtype=np.uint16)
        self._info = {'time': time, 'id': index, 'exposure': 1e-3}
        self.dataReads = 0

    def data(self):
        """Return the image data, counting the call."""
        self.dataReads += 1
        return self._data

    def info(self):
        """Return the frame's info: its time, id and exposure."""
        return self._info


def makeFrames(n, t0=100.0, period=0.011, jitter=0.0013):
    """*n* FakeFrames with camera timestamps t0 + k*period plus a fixed pseudo-random jitter."""
    rng = np.random.default_rng(n)
    return [FakeFrame(k, t0 + k * period + jitter * rng.uniform()) for k in range(n)]


class FakeFuture:
    """FrameAcquisitionFuture stand-in: frames arrive when the test says so."""

    def __init__(self, frames=()):
        self._frames = list(frames)
        self.is_done = False

    def arrive(self, frames):
        """Append *frames* to the acquired frames."""
        self._frames.extend(frames)

    def peekAtResult(self):
        """Return a copy of the list of frames arrived so far, as FrameAcquisitionFuture does."""
        return self._frames[:]

    def stop(self):
        """Mark the acquisition done."""
        self.is_done = True

    def wait(self, timeout=None):
        """Return the frames arrived so far."""
        return self._frames


class FakeFixedFuture:
    """The future of a fixed-count acquisition, its frames all arrived; the task must not peek at
    them.
    """

    def __init__(self, frames):
        self._frames = list(frames)
        self.is_done = False

    def stop(self):
        """Mark the acquisition done."""
        self.is_done = True

    def wait(self, timeout=None):
        """Return every frame."""
        return self._frames


def pulseTrace(pulses, npts=NPTS, startHigh=False):
    """Exposure trace that is 1 on [on, off) for each (on, off) in *pulses*, else 0."""
    trace = np.zeros(npts)
    for on, off in pulses:
        trace[on:off] = 1
    if startHigh:
        trace[0] = 1
    return trace


class SyntheticDaq:
    """A camera task's DAQ results: a real ResultAccumulator (see FakeDaqRun) with a row per channel
    in *channels* ('exposure' holds *exposure*, any other row zeros), whose settled prefix the test
    advances with settle().

    *data* is the accumulator's result buffer, writable (results are read-only views of it), so
    tests can plant garbage in samples already examined. Its unsettled samples hold an alternating
    0/1 pattern, so a task that read them would find exposure edges there. getResult() settles every
    sample; *final* is the result it returned, None before.
    """

    def __init__(self, exposure, channels=('trigger', 'exposure')):
        self.channels = tuple(channels)
        self.full = np.vstack(
            [exposure if ch == 'exposure' else np.zeros_like(exposure) for ch in self.channels]
        )
        self._run = FakeDaqRun(dict(zip(self.channels, self.full)), RATE, units=None)
        self.data = self._run.accumulator._buffer  # nothing settled yet
        self.data[:] = np.arange(self.full.shape[1]) % 2
        self.nSettled = 0
        self.final = None

    def settle(self, n):
        """Settle every channel's first *n* samples (no fewer than already settled)."""
        self.nSettled = max(self.nSettled, min(n, self.full.shape[1]))

    def partialResult(self):
        """Return the accumulator's partial result at the current settled count."""
        return self._run.partial(**dict.fromkeys(self.channels, self.nSettled))

    def getResult(self, buildInfo):
        """Return the accumulator's final result, every sample settled, and keep it in *final*;
        *buildInfo* is ignored.
        """
        self.final = self._run.final()
        return self.final


class NoDaq:
    """The accumulator of a camera task that records no DAQ channels."""

    def partialResult(self):
        """Return None: no DAQ channels."""
        return None

    def getResult(self, buildInfo):
        """Return None: no DAQ channels."""
        return None


class FakeCameraDev:
    """The parts of a Camera that CameraTask.getResult() uses; *calls* records stop(), start()."""

    logger = logging.getLogger('acq4.tests.fakeCamera')

    def __init__(self):
        self.calls = []

    def stop(self, block=False):
        """Record the call."""
        self.calls.append('stop')

    def start(self, block=False):
        """Record the call."""
        self.calls.append('start')


PRECISE = {'params': {'triggerMode': 'TriggerStart'}}
TRIGGER_PROTOCOL = {'params': {'triggerMode': 'Normal'}, 'triggerProtocol': True}
NORMAL = {'params': {'triggerMode': 'Normal'}}


def makeTask(camCmd, daq=None, future=None):
    """A configured-and-started CameraTask over fakes; *daq* is a SyntheticDaq (recording its
    channels) or None.
    """
    camCmd = copy.deepcopy(camCmd)
    channels = () if daq is None else daq.channels
    camCmd.setdefault('channels', {ch: {'record': True} for ch in channels})
    task = CameraTask(FakeCameraDev(), camCmd, None)
    task.bufferedChannels = list(channels)
    task._resultAcc = daq if daq is not None else NoDaq()
    task._future = future
    task._dev_was_running = True  # getResult() leaves the fake camera alone
    return task
