"""SetDriver's end-of-sweep paths, on a scripted sweep source."""

from contextlib import contextmanager

import numpy as np
import pytest

from acq4.util.allen_stimsets.core import (
    EarlyStop,
    EpochTable,
    SetConfig,
    SetResult,
    SweepConfig,
    SweepDecision,
    ZeroCommand,
)
from acq4.util.allen_stimsets.functions.base import AnalysisFunction, RunContext
from acq4.util.allen_stimsets.notebook import Notebook
from acq4.util.allen_stimsets.setdriver import PlannedSweep, SetDriver, bindFunction
from acq4.util.allen_stimsets.stimset import EpochDef, StimsetDef

N = 100  # samples per sweep
DT = 0.1  # ms


class ScriptedAcquisition:
    """Reports the scripted (settled count, done) polls; `finish` reports the whole sweep, not cut
    short, whatever was requested (as a task that finished before a stop reached it)."""

    def __init__(self, sweep: PlannedSweep, polls):
        self.sweep = sweep
        self.polls = iter(polls)
        self.numValid = 0
        self.stopped = []
        self.zeroed = []

    def poll(self):
        self.numValid, done = next(self.polls)
        self.sweep.data[: self.numValid] = 0.0
        return self.numValid, done

    def stopEarly(self, action):
        self.stopped.append(action)

    def zeroCommand(self, action):
        self.zeroed.append(action)
        return self.numValid * DT

    def finish(self):
        self.sweep.data[:] = 0.0
        return N, False


class ScriptedSource:
    numSweeps = 1

    def __init__(self, polls):
        self.polls = polls
        self.acq = None

    def layout(self, setSweepIndex):
        return EpochTable([])

    def plan(self, setSweepIndex, config, stop):
        return PlannedSweep(
            setSweepIndex=setSweepIndex,
            config=config,
            sweep=0,
            clampMode='IC',
            sampleInterval=DT,
            data=np.full(N, np.nan),
            command=np.zeros(N),
            epochs=EpochTable([]),
            dascale=config.dascale,
        )

    @contextmanager
    def acquire(self, sweep):
        self.acq = ScriptedAcquisition(sweep, self.polls)
        yield self.acq

    def sweepFinished(self, sweep):
        pass


def runSweep(polls, actions, stop=lambda: False):
    """Run a one-sweep set whose midSweep returns *actions* in turn (None once they run out).

    Return (the SweepRun, the acquisition, the settled counts midSweep saw); the SetRun is
    ``runSweep.outcome``.
    """
    script = iter(actions)
    seen = []

    class Scripted(AnalysisFunction):
        miesName = 'Scripted'
        analysisType = 'XX'
        clampMode = 'IC'

        def preSet(self):
            return SetConfig(sampleInterval=DT)

        def preSweep(self, setSweepIndex, layout):
            return SweepConfig(dascale=1.0)

        def midSweep(self, data):
            seen.append(data.numValid)
            return next(script, None)

        def postSweep(self, data):
            return SweepDecision(True, 'endSetPassed')

        def postSet(self):
            return SetResult(True)

    stimset = StimsetDef('S', [EpochDef('square', N * DT)], 1, 0.0, None, {})
    context = RunContext(autobiasTarget=lambda: None, holding=lambda: 0.0, commandLimit=1e3)
    fn = bindFunction(Scripted, stimset, {}, Notebook(), context)
    source = ScriptedSource(polls)
    out = SetDriver(fn, stop=stop).run(source)
    runSweep.outcome = out
    return out.sweeps[0], source.acq, seen


def test_stop_arriving_on_the_poll_that_ends_the_sweep_leaves_the_set_passed():
    polls = [(50, False), (N, True)]
    # checks before the sweep, after plan, on the first poll; requested from the done poll on
    checks = iter([False, False, False])
    sweep, acq, seen = runSweep(polls, [], stop=lambda: next(checks, True))
    assert not sweep.stoppedByUser and acq.stopped == []
    out = runSweep.outcome
    assert not out.stopped and out.result.passed


def test_no_midSweep_after_a_carried_out_early_stop_that_did_not_truncate():
    sweep, acq, seen = runSweep([(20, False), (40, False)], [EarlyStop('done')])
    assert len(acq.stopped) == 1
    assert sweep.numValid == N and not sweep.stoppedEarly  # the task finished first
    assert seen == [20]  # no midSweep on the full data after the EarlyStop
    assert sweep.earlyStop == EarlyStop('done') and sweep.earlyStopAt == pytest.approx(20 * DT)


def test_action_on_the_full_data_is_recorded_not_carried_out():
    sweep, acq, seen = runSweep([(50, False), (N, True)], [None, ZeroCommand('late')])
    assert seen == [50, N]
    assert acq.zeroed == [] and sweep.zeroCommand is None and sweep.commandZeroedAt is None
    (result,) = sweep.actions
    assert result.taken is False and result.note == 'sweep complete'


def test_second_zero_command_is_recorded_as_already_zeroed():
    zero = ZeroCommand('spikes')
    sweep, acq, seen = runSweep([(20, False), (40, False), (N, True)], [zero, zero, zero])
    assert seen == [20, 40, N]
    assert acq.zeroed == [zero]
    assert [(a.taken, a.note) for a in sweep.actions] == [
        (True, ''),
        (False, 'already zeroed'),
        (False, 'sweep complete'),
    ]
    assert sweep.zeroCommandAt == pytest.approx(20 * DT)


@pytest.mark.parametrize('action', [EarlyStop('late'), ZeroCommand('late')])
def test_action_on_partial_data_after_acquisition_ended_is_recorded_not_carried_out(action):
    # the source reports the sweep done while its last partial data is still arriving
    sweep, acq, seen = runSweep([(30, False), (60, True)], [None, action])
    assert acq.stopped == [] and acq.zeroed == []
    assert [(a.action, a.taken, a.note) for a in sweep.actions] == [
        (action, False, 'sweep complete')
    ]
    assert sweep.earlyStop is None and sweep.zeroCommand is None
    assert seen == [30, 60, N]  # still called once more on the full data


def test_midSweep_returning_something_else_raises():
    with pytest.raises(TypeError, match='midSweep returned'):
        runSweep([(20, False)], ['stop'])
