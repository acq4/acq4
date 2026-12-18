"""MockCamera tasks through a real Manager.Task and NiDAQ on the mock driver."""
import threading

import numpy as np
import pytest

from acq4.Manager import Task as ManagerTask
from acq4.devices.Camera.Camera import Camera, CameraTaskResult
from acq4.devices.Camera.tests.test_camera_partial_results import ORDERS, _checkResult, cameraTimes
from acq4.devices.DAQGeneric.tests.daq_task_fakes import WaveDAQ, runTask
from acq4.devices.NiDAQ.nidaq import Task as NiDAQTask
from acq4.tests.task_fakes import FakeManager, waitUntil
from acq4.Manager import EMITTER_THREAD_PREFIX

RATE = 10_000.0
NPTS = 4000  # 0.4 s
EXPOSE = '/Dev1/port0/line3'


@pytest.fixture
def rig(qtbot):
    """(manager, MockCamera) with a mock-driver DAQ recording the camera's exposure line."""
    from acq4.devices.MockCamera import MockCamera

    dm = FakeManager()
    WaveDAQ(dm)
    cam = MockCamera(dm, {'exposeChannel': {'device': 'DAQ', 'channel': EXPOSE, 'type': 'di'}}, 'Camera')
    yield dm, cam
    Camera.quit(cam)


def cameraCommand(interval=None, triggerMode='Normal'):
    """Return a task command recording the camera and its exposure channel for NPTS DAQ samples."""
    protocol = {'duration': NPTS / RATE}
    if interval is not None:
        protocol['updateInterval'] = interval
    return {
        'protocol': protocol,
        'DAQ': {'rate': RATE, 'numPts': NPTS},
        'Camera': {
            'record': True,
            'triggerProtocol': False,
            'params': {'triggerMode': triggerMode},
            'channels': {'exposure': {'record': True}},
        },
    }


@pytest.mark.parametrize('triggerMode', ['Normal', 'TriggerStart'])
def test_no_update_interval_gives_the_expected_result(rig, triggerMode):
    dm, cam = rig
    task, result = runTask(dm, cameraCommand(triggerMode=triggerMode))
    final = result['Camera']
    assert isinstance(final, CameraTaskResult)
    assert final.settlement.isComplete() and final.settlement.counts == {'exposure': NPTS, 'frames': len(final.frames())}
    assert len(final.frames()) > 0
    assert final.daqResult().hasColumn('Channel', 'exposure')
    _checkResult(
        final, final.frames(), final.daqResult(), *expectedTimes(final, triggerMode), ORDERS[0]
    )


def exposureTrace(result):
    """Return the exposure channel of camera *result*'s DAQ result as an ndarray."""
    return result.daqResult()['Channel':'exposure'].view(np.ndarray)


def onEdges(trace):
    """Return the indices of *trace*'s rising edges."""
    return np.flatnonzero(np.diff(trace.astype(np.int32)) > 0.5) + 1


def expectedTimes(result, triggerMode):
    """(frame times, precise) of a final *result*: camera timestamps when free-running; when triggered,
    frame k at the k-th rising edge of the exposure trace, frames past the last edge following at the
    mean edge interval."""
    frames = result.frames()
    if triggerMode == 'Normal':
        return cameraTimes(frames), False
    on = result.daqResult().xvals('Time')[onEdges(exposureTrace(result))]
    period = (on[-1] - on[0]) / (len(on) - 1)
    extra = on[-1] + period * np.arange(1, len(frames) - len(on) + 1)
    return np.concatenate([on[: len(frames)], extra]), True


@pytest.mark.parametrize('triggerMode', ['Normal', 'TriggerStart'])
def test_partials_are_settled_prefixes_of_the_final_result(rig, triggerMode):
    dm, cam = rig
    snaps = []

    def handler(payload, changed):
        res = payload['Camera']
        snaps.append((res, res.settlement.counts['frames'], res.frames(), res.settlement.isComplete()))

    task, result = runTask(dm, cameraCommand(interval=0.05, triggerMode=triggerMode), handler)
    final = result['Camera']
    assert len(snaps) >= 2
    prev = 0
    finalFrames = final.frames()
    for res, settled, frames, complete in snaps:
        assert not complete
        assert len(frames) == settled >= prev
        assert all(a is b for a, b in zip(frames, finalFrames))
        prev = settled
    assert 0 < prev <= len(finalFrames)
    assert final.settlement.isComplete() and final.settlement.counts == {'exposure': NPTS, 'frames': len(finalFrames)}
    _checkResult(
        final, finalFrames, final.daqResult(), *expectedTimes(final, triggerMode), ORDERS[1]
    )


def test_camera_only_task_gets_partials_on_the_timer(rig):
    """The emitter's timer delivers the frames as they arrive.

    The task runs for 8 timer intervals, and the first emission always differs from none, so at
    least one arrives however the frames are batched; how many frames each one holds is not fixed.
    """
    dm, cam = rig
    settled, threads = [], []

    def handler(payload, changed):
        settled.append(payload['Camera'].settlement.counts['frames'])
        threads.append(threading.current_thread().name)

    command = {'protocol': {'duration': NPTS / RATE, 'updateInterval': 0.05}, 'Camera': {'record': True, 'params': {}}}
    task = ManagerTask(dm, command)
    task.addPartialResultHandler(handler)
    task.execute(block=False)
    waitUntil(task.isDone)
    final = task.getResult()['Camera']
    assert len(settled) >= 1 and all(name.startswith(EMITTER_THREAD_PREFIX) for name in threads)
    assert settled == sorted(set(settled))  # an emission only when more frames settled
    assert settled[-1] <= len(final.frames())


@pytest.mark.parametrize('interval', [None, 0.05])
def test_exposure_trace_has_every_frame_pulse(rig, interval, monkeypatch):
    """The recorded exposure trace has a pulse for every frame in the run, read in pieces or not."""
    from acq4.devices.MockCamera.mock_camera import MockCameraTask

    dm, cam = rig
    reads = []  # (start, stop, clockStart) of each mock DAQ read of the exposure channel
    makeExpWave = MockCameraTask.makeExpWave

    def recordedExpWave(self, numPts, sampleRate, start, stop, clockStart):
        reads.append((start, stop, clockStart))
        return makeExpWave(self, numPts, sampleRate, start, stop, clockStart)

    monkeypatch.setattr(MockCameraTask, 'makeExpWave', recordedExpWave)
    task, result = runTask(dm, cameraCommand(interval=interval, triggerMode='TriggerStart'))
    final = result['Camera']
    assert (len(reads) > 1) == (interval is not None)
    (clockStart,) = {r[2] for r in reads}  # the mock exposure trace's sample 0
    starts = [int((f.info()['time'] - clockStart) * RATE) for f in final.frames()]
    expected = [i for i in starts if 0 < i < NPTS]
    assert len(expected) >= 4
    np.testing.assert_array_equal(onEdges(exposureTrace(final)), expected)
    # computed again in one piece now that the run is over: reading in pieces changed nothing
    camTask = task.tasks['Camera']
    camTask._firstPulse = 0  # makeExpWave() skips pulses before earlier calls' samples; start over
    wave = makeExpWave(camTask, NPTS, RATE, 0, NPTS, clockStart)
    np.testing.assert_array_equal(exposureTrace(final), wave)


def pulseWave(numPts, sampleRate, start, stop, clockStart):
    """Samples [start, stop) of six 10 ms exposure pulses, every 50 ms from 20 ms."""
    data = np.zeros(numPts, dtype=np.uint8)
    for k in range(6):
        i0 = int((0.02 + 0.05 * k) * sampleRate)
        data[i0 : i0 + int(0.01 * sampleRate)] = 1
    return data[start:stop]


def test_precise_frame_times_do_not_depend_on_update_interval(rig, monkeypatch):
    from acq4.devices.MockCamera.mock_camera import MockCameraTask

    monkeypatch.setattr(MockCameraTask, 'makeExpWave', staticmethod(pulseWave))
    dm, cam = rig
    _, plain = runTask(dm, cameraCommand(triggerMode='TriggerStart'))
    # (frames arrived before, frames arrived after, result) of each camera partialResult()
    observed = []
    partialResult = MockCameraTask.partialResult

    def observedPartialResult(self):
        """Call partialResult(), recording the frames arrived before and after it and its result."""
        before = len(self._future.peekAtResult())
        res = partialResult(self)
        observed.append((before, len(self._future.peekAtResult()), res))
        return res

    monkeypatch.setattr(MockCameraTask, 'partialResult', observedPartialResult)
    _, chunked = runTask(dm, cameraCommand(interval=0.05, triggerMode='TriggerStart'), lambda payload, changed: None)
    settled = [res.settlement.counts['frames'] for _, _, res in observed]
    plain, chunked = plain['Camera'], chunked['Camera']

    np.testing.assert_array_equal(exposureTrace(chunked), exposureTrace(plain))
    assert len(onEdges(exposureTrace(plain))) == 6
    plainTimes, plainPrecise = plain.frameTimes()
    chunkedTimes, chunkedPrecise = chunked.frameTimes()
    assert plainPrecise and chunkedPrecise
    n = min(len(plainTimes), len(chunkedTimes))
    assert n >= 6
    np.testing.assert_allclose(chunkedTimes[:n], plainTimes[:n], rtol=0, atol=1e-12)
    np.testing.assert_allclose(chunkedTimes[:6], np.arange(6) * 0.05 + 0.02, rtol=0, atol=1e-9)

    # A frame settles once it has arrived and its pulse has started in the settled exposure samples,
    # with its final time. Which of the two bounds a partial depends on thread timing (the frame
    # future collects arrived frames every 0.1 s), so each partial is checked against both.
    assert settled == sorted(settled)
    assert any(n > 0 for n in settled)
    for (before, after, res), n in zip(observed, settled):
        pulses = len(onEdges(exposureTrace(res)[: res.settlement.counts['exposure']]))
        assert min(before, pulses) <= n <= min(after, pulses)
        if n > 0:
            times, precise = res.frameTimes()
            assert precise
            np.testing.assert_array_equal(times, chunkedTimes[:n])


def test_task_failing_before_the_camera_starts_leaves_no_exposure_log(rig, monkeypatch, caplog):
    """A camera task configured but never started (here the DAQ fails to configure) is never
    stopped, so it must not be logging the camera's frame exposures."""
    dm, cam = rig

    def failingConfigure(self):
        """Fail as a DAQ configure() might."""
        raise RuntimeError('DAQ configure failed')

    monkeypatch.setattr(NiDAQTask, 'configure', failingConfigure)
    task = ManagerTask(dm, cameraCommand(triggerMode='TriggerStart'))
    with pytest.raises(RuntimeError, match='DAQ configure failed'):
        task.execute(block=False)
    task.tasks['Camera']._future.stop()
    assert cam._exposureLog is None
    assert [r.levelname for r in caplog.records if 'Error in task execution' in r.getMessage()] == ['ERROR']


def test_reexecuted_task_returns_the_new_run(rig):
    # camera only: a re-executed NiDAQ task would create its DAQmx channels a second time
    dm, cam = rig
    command = {'protocol': {'duration': NPTS / RATE}, 'Camera': {'record': True, 'params': {}}}
    task, result = runTask(dm, command)
    first = result['Camera']
    firstFrames = first.frames()
    assert len(firstFrames) > 0

    task.execute(block=False)
    waitUntil(task.isDone)
    second = task.getResult()['Camera']

    assert second is not first and second.settlement.isComplete()
    assert first.frames() == firstFrames
    assert len(second.frames()) > 0
    firstEnd = max(f.info()['time'] for f in firstFrames)
    assert min(f.info()['time'] for f in second.frames()) > firstEnd
