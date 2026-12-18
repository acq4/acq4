"""CameraTask partial and final results over fake frames and a synthetic exposure trace."""

import numpy as np
import pytest

from acq4.devices.Camera.Camera import CameraTaskResult
from acq4.devices.Camera.tests.camera_fakes import (
    NORMAL,
    PRECISE,
    TRIGGER_PROTOCOL,
    NPTS,
    RATE,
    FakeFixedFuture,
    FakeFuture,
    SyntheticDaq,
    makeFrames,
    makeTask,
    pulseTrace,
)
from acq4.devices.DAQGeneric.tests.daq_task_fakes import assertSameValue

# 12 pulses, 40 samples high, every 150 samples, starting at 60
PULSES = [(60 + 150 * k, 100 + 150 * k) for k in range(12)]

# exposure samples a DAQ could still record after a settled prefix
TAILS = [
    lambda n: np.zeros(n),
    lambda n: np.ones(n),
    lambda n: np.arange(n) % 2,
    lambda n: (np.arange(n) + 1) % 2,
]


def fullySettled(channels, n=NPTS):
    """The DAQ part of a camera result's settlement: *n* samples of each of *channels*."""
    return dict.fromkeys(channels, n)


def framesWithFinalTimes(camCmd, daq, frames, n):
    """How many leading *frames* have final frame times that no exposure samples from *n* on can
    change.
    """
    expRow = daq.channels.index('exposure') if 'exposure' in daq.channels else 0
    outcomes = []
    for tail in TAILS:
        exposure = daq.full[expRow].copy()
        exposure[n:] = tail(len(exposure) - n)
        task = makeTask(camCmd, SyntheticDaq(exposure, channels=daq.channels), FakeFuture(frames))
        outcomes.append(task.getResult().frameTimes())
    if len({precise for _, precise in outcomes}) > 1:
        return 0
    k = 0
    while k < len(frames) and len({times[k] for times, _ in outcomes}) == 1:
        k += 1
    return k


def chunkSchedule(seed, npts=NPTS):
    """Increasing settled counts below *npts* in random chunks, including 1-sample chunks and
    edge-aligned boundaries; at least one exposure sample is always still to come.
    """
    rng = np.random.default_rng(seed)
    edges = sorted({e + d for p in PULSES for e in p for d in (-1, 0, 1)})
    points = set(rng.integers(1, npts - 1, size=40).tolist()) | set(
        rng.choice(edges, size=10).tolist()
    )
    points |= set(range(PULSES[2][0] - 3, PULSES[2][0] + 3))
    return sorted(points) + [npts - 1]


MODES = {
    'precise': (PRECISE, ('trigger', 'exposure'), False),
    'triggerProtocol': (TRIGGER_PROTOCOL, ('trigger', 'exposure'), True),
    'normal': (NORMAL, ('trigger', 'exposure'), False),  # exposure recorded but camera free-running
    'noExposure': (PRECISE, ('trigger',), False),  # triggered but exposure not recorded
}


@pytest.mark.parametrize('seed', [0, 1, 2])
@pytest.mark.parametrize('mode', list(MODES))
def test_settled_frames_are_exactly_those_with_final_times(mode, seed):
    camCmd, channels, startsHigh = MODES[mode]
    pulses = [(0, 30)] + PULSES[1:] if startsHigh else PULSES
    daq = SyntheticDaq(pulseTrace(pulses), channels=channels)
    future = FakeFuture()
    task = makeTask(camCmd, daq, future)
    frames = makeFrames(len(pulses) + 2)  # two frames with no pulse
    schedule = [0] + chunkSchedule(seed)
    arrivals = {0: frames[:3], len(schedule) // 3: frames[3:9], 2 * len(schedule) // 3: frames[9:]}

    snaps = []
    for i, n in enumerate(schedule):
        future.arrive(arrivals.get(i, []))
        daq.settle(n)
        res = task.partialResult()
        settled = res.settlement.counts['frames']
        nArrived = len(future.peekAtResult())
        assert settled == min(nArrived, framesWithFinalTimes(camCmd, daq, frames, n)), n
        assert res.frames() == frames[:settled] and not res.settlement.isComplete()
        snaps.append((settled, res))

    final = task.getResult()
    assert final.frames() == frames
    assert final.settlement.isComplete() and final.settlement.counts == {
        **fullySettled(channels),
        'frames': len(frames),
    }
    finalTimes, finalPrecise = final.frameTimes()
    published = [(settled, res.frameTimes()) for settled, res in snaps if settled > 0]
    assert len({settled for settled, _ in published}) >= 3
    for settled, (times, precise) in published:
        assert precise == finalPrecise
        np.testing.assert_array_equal(times, finalTimes[:settled])


def test_frame_settles_on_its_rising_edge():
    daq = SyntheticDaq(pulseTrace(PULSES))
    future = FakeFuture(makeFrames(3))
    task = makeTask(PRECISE, daq, future)
    on, off = PULSES[0]
    for n, expected in [(on, 0), (on + 1, 1), (off, 1), (PULSES[1][0], 1), (PULSES[1][0] + 1, 2)]:
        daq.settle(n)
        assert task.partialResult().settlement.counts['frames'] == expected, n


def test_edge_detection_never_rescans_settled_samples():
    def settledCounts(scribble):
        daq = SyntheticDaq(pulseTrace(PULSES))
        task = makeTask(PRECISE, daq, FakeFuture(makeFrames(len(PULSES))))
        expRow = daq.channels.index('exposure')
        counts = []
        for n in range(97, NPTS, 97):
            daq.settle(n)
            counts.append(task.partialResult().settlement.counts['frames'])
            if scribble:
                daq.data[expRow, :n] = 7  # garbage in already-examined samples must not matter
        return counts

    assert settledCounts(True) == settledCounts(False)


def test_frames_arriving_after_their_pulses_settle_when_they_arrive():
    trace = pulseTrace(PULSES)
    daq = SyntheticDaq(trace)
    future = FakeFuture()
    task = makeTask(PRECISE, daq, future)
    frames = makeFrames(len(PULSES))
    daq.settle(NPTS)
    assert task.partialResult().settlement.counts['frames'] == 0
    future.arrive(frames[:5])
    assert task.partialResult().settlement.counts['frames'] == 5
    future.arrive(frames[5:])
    assert task.partialResult().settlement.counts['frames'] == len(PULSES)


@pytest.mark.parametrize('mode', ['normal', 'noExposure'])
def test_camera_timestamp_mode_settles_every_arrived_frame(mode):
    camCmd, channels, _ = MODES[mode]
    daq = SyntheticDaq(pulseTrace(PULSES), channels=channels)
    future = FakeFuture()
    task = makeTask(camCmd, daq, future)
    frames = makeFrames(6)
    for k in range(6):
        future.arrive([frames[k]])
        res = task.partialResult()  # no DAQ data settled at all
        assert res.settlement.counts['frames'] == k + 1
        assert res.frames() == frames[: k + 1]


def test_no_daq_channels_settles_every_arrived_frame():
    future = FakeFuture(makeFrames(4))
    task = makeTask(NORMAL, None, future)
    res = task.partialResult()
    assert res.settlement.counts == {'frames': 4} and res.daqResult() is None
    final = task.getResult()
    assert final.frames() == res.frames() and final.settlement.isComplete()


def test_no_partial_before_acquisition_exists():
    task = makeTask(NORMAL, SyntheticDaq(pulseTrace(PULSES)), None)
    assert task.partialResult() is None


def test_fixed_frame_count_has_no_partial_frames():
    daq = SyntheticDaq(pulseTrace(PULSES))
    frames = makeFrames(3)
    task = makeTask({**PRECISE, 'minFrames': 3}, daq, FakeFixedFuture(frames))
    daq.settle(NPTS // 2)
    res = task.partialResult()
    assert (
        res.settlement.counts == {**fullySettled(daq.channels, NPTS // 2), 'frames': 0}
        and res.frames() == []
    )
    assert np.shares_memory(res.daqResult().asarray(), daq.data)
    final = task.getResult()
    assert final.frames() == frames and res.frames() == []


def cameraTimes(frames):
    """The frames' camera timestamps, relative to the first frame's."""
    return np.array([f.info()['time'] for f in frames]) - frames[0].info()['time']


def _checkResult(result, frames, daqResult, times, precise, callOrder):
    """Check a final camera *result* of *frames* (the very objects), with frame times *times*
    (precise or not) and DAQ result *daqResult*, calling its accessors in *callOrder*.

    info() has the first frame's info and preciseTiming, whatever was called before it.
    """
    stack = np.stack([f.data() for f in frames])
    info = {**frames[0].info(), 'preciseTiming': precise}
    for name in callOrder:
        value = getattr(result, name)()
        if name == 'frames':
            assert len(value) == len(frames) and all(x is y for x, y in zip(value, frames))
        elif name == 'info':
            value = dict(value)
            assert value.pop('validFrames') == len(frames)
            assertSameValue(value, info, 'info')
        elif name == 'asMetaArray':
            assert type(value).__name__ == 'MetaArray'
            np.testing.assert_array_equal(value.asarray(), stack)
            assert value.dtype == stack.dtype == np.uint16 and value.shape == stack.shape
            timeAxis, xAxis, yAxis, last = (dict(x) for x in value._info)
            np.testing.assert_allclose(timeAxis.pop('values'), times, rtol=0, atol=1e-12)
            assert (timeAxis, xAxis, yAxis) == (
                {'name': 'Time', 'units': 's'},
                {'name': 'x'},
                {'name': 'y'},
            )
            assert last.pop('validFrames') == len(frames)
            assertSameValue(last, info, 'marr._info[-1]')
        elif name == 'frameTimes':
            assert value[1] is precise
            np.testing.assert_allclose(value[0], times, rtol=0, atol=1e-12)
        elif name == 'asArray':
            np.testing.assert_array_equal(value, stack)
            assert value.dtype == stack.dtype == np.uint16
        elif name == 'daqResult':
            assert value is daqResult


ORDERS = [
    ['frames', 'info', 'asArray', 'asMetaArray', 'frameTimes', 'info', 'daqResult'],
    ['frameTimes', 'asMetaArray', 'info', 'asArray', 'frames', 'daqResult'],
]


@pytest.mark.parametrize('order', [0, 1])
@pytest.mark.parametrize('mode', ['precise', 'triggerProtocol', 'normal', 'noDaq'])
@pytest.mark.parametrize('usePartialCaches', [False, True])
def test_final_result(mode, order, usePartialCaches):
    startsHigh = mode == 'triggerProtocol'
    pulses = [(0, 30)] + PULSES[1:] if startsHigh else PULSES
    camCmd = {'precise': PRECISE, 'triggerProtocol': TRIGGER_PROTOCOL}.get(mode, NORMAL)
    daq = None if mode == 'noDaq' else SyntheticDaq(pulseTrace(pulses))
    future = FakeFuture()
    task = makeTask(camCmd, daq, future)
    frames = makeFrames(len(pulses) + 2)

    for i, n in enumerate(range(0, NPTS, 230)):
        future.arrive(frames[2 * i : 2 * i + 2])
        if daq is not None:
            daq.settle(n)
        res = task.partialResult()
        if usePartialCaches:  # fill every lazy cache on the growing partial
            settled = res.settlement.counts['frames']
            assert len(res.frames()) == settled
            times, precise = res.frameTimes()
            arr = res.asArray()
            marr = res.asMetaArray()
            if settled == 0:
                assert times is None and arr is None and marr is None and res.info() == {}
            else:
                assert (
                    arr.shape[0] == settled and marr.shape[0] == settled and len(times) == settled
                )
                assert res.info()['validFrames'] == settled

    final = task.getResult()
    assert isinstance(final, CameraTaskResult) and task.getResult() is final
    finalTimes = {
        # each frame at its pulse's rising edge (sample 60 + 150 k); the two frames after the last
        # pulse
        # follow at the mean pulse interval, 150 samples
        'precise': ((60 + 150 * np.arange(14)) / RATE, True),
        # the trace starts high: frame 0 at sample 0, then the rising edges 210, 360, ..., 1710; the
        # mean
        # interval of those 12 edges, 1710 / 11 samples, places the last two frames
        'triggerProtocol': (
            np.r_[0, 60 + 150 * np.arange(1, 12), 1710 + 1710 / 11 * np.arange(1, 3)] / RATE,
            True,
        ),
        'normal': (cameraTimes(frames), False),  # free-running: camera timestamps
        'noDaq': (cameraTimes(frames), False),
    }[mode]
    _checkResult(final, frames, None if daq is None else daq.final, *finalTimes, ORDERS[order])
    channels = () if daq is None else daq.channels
    assert (
        final.settlement.counts == {**fullySettled(channels), 'frames': len(frames)}
        and final.settlement.isComplete()
    )


def test_frames_after_a_single_exposure_edge_follow_at_the_camera_period():
    daq = SyntheticDaq(pulseTrace([(60, 100)]))
    frames = makeFrames(3)
    task = makeTask(PRECISE, daq, FakeFuture(frames))
    daq.settle(NPTS)
    times, precise = task.getResult().frameTimes()
    camTimes = cameraTimes(frames)
    period = camTimes[-1] / (len(frames) - 1)  # mean period of the camera timestamps
    assert precise
    np.testing.assert_allclose(times, 60 / RATE + period * np.arange(3))


def test_partials_are_snapshots():
    daq = SyntheticDaq(pulseTrace(PULSES))
    future = FakeFuture(makeFrames(2))
    task = makeTask(NORMAL, daq, future)
    first = task.partialResult()
    future.arrive(makeFrames(5)[2:])
    second = task.partialResult()
    assert first.settlement.counts == {**fullySettled(daq.channels, 0), 'frames': 2}
    assert len(first.frames()) == 2 and not first.settlement.isComplete()
    assert second.settlement.counts == {**fullySettled(daq.channels, 0), 'frames': 5}
    assert second.frames()[:2] == first.frames()


def test_settlement_includes_the_daq_channels():
    """A partial changes when DAQ data settles, even when no frame does."""
    daq = SyntheticDaq(pulseTrace(PULSES))
    task = makeTask(PRECISE, daq, FakeFuture(makeFrames(len(PULSES))))
    settlements = []
    for n in (10, 20):
        daq.settle(n)
        settlements.append(task.partialResult().settlement.counts)
    assert settlements == [{**fullySettled(daq.channels, n), 'frames': 0} for n in (10, 20)]


def test_frame_times_never_rescan_settled_samples():
    """Partial and final frame times use the run's edges found as samples settled; settled
    samples are never read again."""

    def frameTimes(scribble):
        daq = SyntheticDaq(pulseTrace(PULSES))
        task = makeTask(PRECISE, daq, FakeFuture(makeFrames(len(PULSES) + 2)))
        expRow = daq.channels.index('exposure')
        times = []
        for n in range(97, NPTS, 97):
            daq.settle(n)
            res = task.partialResult()
            if scribble:
                daq.data[expRow, :n] = 7  # garbage in already-examined samples must not matter
            times.append(res.frameTimes())
        times.append(task.getResult().frameTimes())
        return times

    clean, scribbled = frameTimes(False), frameTimes(True)
    assert clean[-1][1] and len(clean[-1][0]) == len(PULSES) + 2
    for (a, aPrecise), (b, bPrecise) in zip(clean, scribbled):
        assert aPrecise == bPrecise
        np.testing.assert_array_equal(a, b)


def test_early_partials_keep_their_frame_times_as_edges_accumulate():
    """Partial results taken while more than a few dozen exposure edges are found keep their own
    frame times, read only later."""
    pulses = [(10 + 19 * k, 15 + 19 * k) for k in range(100)]
    daq = SyntheticDaq(pulseTrace(pulses))
    task = makeTask(PRECISE, daq, FakeFuture(makeFrames(len(pulses))))
    partials = []
    for n in range(50, NPTS, 50):
        daq.settle(n)
        partials.append(task.partialResult())
    finalTimes, finalPrecise = task.getResult().frameTimes()
    assert finalPrecise and len(finalTimes) == len(pulses)
    for res in partials:
        times, precise = res.frameTimes()
        if times is not None:
            assert precise
            np.testing.assert_array_equal(times, finalTimes[: len(times)])


def test_get_result_without_partials():
    daq = SyntheticDaq(pulseTrace(PULSES))
    future = FakeFuture(makeFrames(len(PULSES)))
    task = makeTask(PRECISE, daq, future)
    final = task.getResult()
    assert final.settlement.isComplete() and final.settlement.counts == {
        **fullySettled(daq.channels),
        'frames': len(PULSES),
    }
    times = (60 + 150 * np.arange(len(PULSES))) / RATE  # each frame at its pulse's rising edge
    _checkResult(final, future.wait(), daq.final, times, True, ORDERS[0])


def test_directly_constructed_result_is_complete():
    frames = makeFrames(3)
    res = CameraTaskResult(frames, None)
    assert res.settlement.isComplete() and res.settlement.counts == {'frames': 3}
    assert res.info()['validFrames'] == 3
