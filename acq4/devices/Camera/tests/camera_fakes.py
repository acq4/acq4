"""Fakes for CameraTask partial-result tests: frames, frame futures, a synthetic DAQ result, a task builder."""
import copy
import logging
import warnings

import numpy as np
import pytest

from MetaArray import axis
from acq4.devices.Camera.Camera import CameraTask
from acq4.util.partial_results import SettleSpec, TaskResultArray

RATE = 10_000.0
NPTS = 2000


@pytest.fixture
def quietMeans():
    """Silence RuntimeWarnings: the legacy frameTimes() oracle takes means of empty slices for short traces."""
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', RuntimeWarning)
        yield


class FakeFrame:
    def __init__(self, index, time, shape=(4, 3)):
        self._data = np.full(shape, index, dtype=np.uint16)
        self._info = {'time': time, 'id': index, 'exposure': 1e-3}
        self.dataReads = 0

    def data(self):
        self.dataReads += 1
        return self._data

    def info(self):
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
        self._frames.extend(frames)

    def peekAtResult(self):
        return self._frames[:]

    def stop(self):
        self.is_done = True

    def wait(self, timeout=None):
        return self._frames


class FakeFixedFuture:
    """The future of a fixed-count acquisition, its frames all arrived; the task must not peek at them."""

    def __init__(self, frames):
        self._frames = list(frames)
        self.is_done = False

    def peekAtResult(self):
        return self._frames[:]

    def stop(self):
        self.is_done = True

    def wait(self, timeout=None):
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
    """Stands in for a DAQ device task's ResultAccumulator: a row per channel in *channels* ('exposure'
    holds *exposure*, any other row zeros) whose settled prefix the test advances.

    partialResult() wraps the one buffer, *data*, with the current settlement; unsettled samples are
    undefined (here an alternating 0/1 pattern). getResult() settles everything and returns *final*, a
    complete result over the same buffer.
    """

    def __init__(self, exposure, specs=None, channels=('trigger', 'exposure')):
        self.channels = tuple(channels)
        self.full = np.vstack([exposure if ch == 'exposure' else np.zeros_like(exposure) for ch in self.channels])
        self.data = np.empty_like(self.full)
        self.data[:] = np.arange(self.full.shape[1]) % 2
        self.nSettled = 0
        self.final = self.complete(self.data)
        if specs is None:
            specs = {ch: SettleSpec(0.0) for ch in self.channels}
        self.specs = specs

    def complete(self, data):
        """A complete result over *data*, laid out as this DAQ's results."""
        return TaskResultArray(data, info=self._info(), settled=self._settlement(data.shape[1]), complete=True)

    def _info(self):
        n = self.full.shape[1]
        return [
            axis(name='Channel', cols=[(ch, None) for ch in self.channels]),
            axis(name='Time', units='s', values=np.linspace(0, float(n - 1) / RATE, n)),
            {'DAQ': {ch: {} for ch in self.channels}},
        ]

    def _settlement(self, n):
        return {ch: n for ch in self.channels}

    def settle(self, n):
        n = min(n, self.full.shape[1])
        if n > self.nSettled:
            self.data[:, self.nSettled:n] = self.full[:, self.nSettled:n]
            self.nSettled = n

    # ResultAccumulator interface used by DAQGenericTask
    def partialResult(self):
        return TaskResultArray(self.data, info=self._info(), settled=self._settlement(self.nSettled))

    def getResult(self):
        self.settle(self.full.shape[1])
        return self.final

    def settleSpecs(self):
        return dict(self.specs)


class NoDaq:
    def partialResult(self):
        return None

    def getResult(self):
        return None

    def settleSpecs(self):
        return {}


class FakeCameraDev:
    logger = logging.getLogger('acq4.tests.fakeCamera')

    def __init__(self):
        self.calls = []

    def stop(self, block=False):
        self.calls.append('stop')

    def start(self, block=False):
        self.calls.append('start')


PRECISE = {'params': {'triggerMode': 'TriggerStart'}}
TRIGGER_PROTOCOL = {'params': {'triggerMode': 'Normal'}, 'triggerProtocol': True}
NORMAL = {'params': {'triggerMode': 'Normal'}}


def makeTask(camCmd, daq=None, future=None):
    """A configured-and-started CameraTask over fakes; *daq* is a SyntheticDaq (recording its channels) or None."""
    camCmd = copy.deepcopy(camCmd)
    channels = () if daq is None else daq.channels
    camCmd.setdefault('channels', {ch: {'record': True} for ch in channels})
    task = CameraTask(FakeCameraDev(), camCmd, None)
    task.bufferedChannels = list(channels)
    task._resultAcc = daq if daq is not None else NoDaq()
    task._future = future
    task._dev_was_running = True  # getResult() leaves the fake camera alone
    return task
