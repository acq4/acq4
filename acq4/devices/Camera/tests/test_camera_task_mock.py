"""MockCamera tasks through a real Manager.Task and NiDAQ on the mock driver."""
import numpy as np
import pytest

from acq4.devices.Camera.Camera import Camera, CameraTaskResult
from acq4.devices.Camera.tests.camera_fakes import quietMeans  # noqa: F401 (used by pytestmark)
from acq4.devices.Camera.tests.legacy_camera_result import legacyGetResult
from acq4.devices.Camera.tests.test_camera_partial_results import ORDERS, _checkSameAsLegacy
from acq4.devices.DAQGeneric.tests.daq_task_fakes import WaveDAQ, runTask
from acq4.tests.task_fakes import FakeManager, waitUntil

RATE = 10_000.0
NPTS = 4000  # 0.4 s
EXPOSE = '/Dev1/port0/line3'


@pytest.fixture
def rig(qtbot):
    from acq4.devices.MockCamera import MockCamera

    dm = FakeManager()
    WaveDAQ(dm)
    cam = MockCamera(dm, {'exposeChannel': {'device': 'DAQ', 'channel': EXPOSE, 'type': 'di'}}, 'Camera')
    yield dm, cam
    Camera.quit(cam)


def cameraCommand(interval=None, triggerMode='Normal'):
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


pytestmark = pytest.mark.usefixtures('quietMeans')


@pytest.mark.parametrize('triggerMode', ['Normal', 'TriggerStart'])
def test_no_update_interval_matches_original(rig, triggerMode):
    dm, cam = rig
    task, result = runTask(dm, cameraCommand(triggerMode=triggerMode))
    final = result['Camera']
    assert isinstance(final, CameraTaskResult)
    assert final.isComplete() and final.settlement() == {'frames': len(final.frames())}
    assert len(final.frames()) > 0
    assert final.daqResult().hasColumn('Channel', 'exposure')
    camTask = task.tasks['Camera']
    legacy = legacyGetResult(final.frames(), final.daqResult(), camTask)
    _checkSameAsLegacy(final, legacy, ORDERS[0])


def exposureTrace(result):
    return result.daqResult()['Channel':'exposure'].view(np.ndarray)


def onEdges(trace):
    return np.flatnonzero(np.diff(trace.astype(np.int32)) > 0.5) + 1


@pytest.mark.parametrize('triggerMode', ['Normal', 'TriggerStart'])
def test_partials_are_settled_prefixes_of_the_final_result(rig, triggerMode):
    dm, cam = rig
    snaps = []

    def handler(payload):
        res = payload['Camera']
        snaps.append((res, res.settlement()['frames'], res.frames(), res.isComplete()))

    task, result = runTask(dm, cameraCommand(interval=0.05, triggerMode=triggerMode), handler)
    final = result['Camera']
    assert task.partialResultErrors == []
    assert len(snaps) >= 2
    prev = 0
    finalFrames = final.frames()
    for res, settled, frames, complete in snaps:
        assert not complete
        assert len(frames) == settled >= prev
        assert all(a is b for a, b in zip(frames, finalFrames))
        prev = settled
    assert 0 < prev <= len(finalFrames)
    assert final.isComplete() and final.settlement() == {'frames': len(finalFrames)}
    _checkSameAsLegacy(final, legacyGetResult(finalFrames, final.daqResult(), task.tasks['Camera']), ORDERS[1])


def test_camera_only_task_gets_partials_on_the_timer(rig):
    """No DAQ task notifies the emitter, so its timer delivers the frames as they arrive."""
    dm, cam = rig
    settled = []
    command = {'protocol': {'duration': NPTS / RATE, 'updateInterval': 0.05}, 'Camera': {'record': True, 'params': {}}}
    task, result = runTask(dm, command, lambda payload: settled.append(payload['Camera'].settlement()['frames']))
    final = result['Camera']
    assert task.partialResultErrors == []
    assert settled == sorted(set(settled))
    assert len([s for s in settled if 0 < s < len(final.frames())]) >= 2


@pytest.mark.parametrize('interval', [None, 0.05])
def test_exposure_trace_has_every_frame_pulse(rig, interval):
    """The recorded exposure trace has a pulse for every frame in the run, read in chunks or not."""
    dm, cam = rig
    task, result = runTask(dm, cameraCommand(interval=interval, triggerMode='TriggerStart'))
    final = result['Camera']
    starts = [int((f.info()['time'] - task.startTime) * RATE) for f in final.frames()]
    expected = [i for i in starts if 0 < i < NPTS]
    assert len(expected) >= 4
    np.testing.assert_array_equal(onEdges(exposureTrace(final)), expected)
    wave = task.tasks['Camera'].makeExpWave(NPTS, RATE)  # evaluated again now that the run is over
    np.testing.assert_array_equal(exposureTrace(final), wave)


def pulseWave(numPts, sampleRate):
    """Six 10 ms exposure pulses, every 50 ms from 20 ms."""
    data = np.zeros(numPts, dtype=np.uint8)
    for k in range(6):
        i0 = int((0.02 + 0.05 * k) * sampleRate)
        data[i0 : i0 + int(0.01 * sampleRate)] = 1
    return data


def test_precise_frame_times_do_not_depend_on_update_interval(rig, monkeypatch):
    from acq4.devices.MockCamera.mock_camera import MockCameraTask

    monkeypatch.setattr(MockCameraTask, 'makeExpWave', staticmethod(pulseWave))
    dm, cam = rig
    _, plain = runTask(dm, cameraCommand(triggerMode='TriggerStart'))
    partials = []
    _, chunked = runTask(
        dm, cameraCommand(interval=0.05, triggerMode='TriggerStart'), lambda payload: partials.append(payload['Camera'])
    )
    settled = [res.settlement()['frames'] for res in partials]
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

    # frames settle as their pulses start: several distinct counts while running, each with its final time
    assert settled == sorted(settled)
    assert len({s for s in settled if 0 < s < 6}) >= 2
    for res, n in zip(partials, settled):
        if n > 0:
            times, precise = res.frameTimes()
            assert precise
            np.testing.assert_array_equal(times, chunkedTimes[:n])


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

    assert second is not first and second.isComplete()
    assert first.frames() == firstFrames
    assert len(second.frames()) > 0
    firstEnd = max(f.info()['time'] for f in firstFrames)
    assert min(f.info()['time'] for f in second.frames()) > firstEnd
