import numpy as np
import pytest
from neuroanalysis import stimuli

from acq4.devices.PatchClamp.testpulse import clampCommand


@pytest.mark.parametrize('rate, pre, dur, post, average, downsample', [
    (500e3, 5e-3, 10e-3, 5e-3, 1, 1),
    (500e3, 5e-3, 10e-3, 5e-3, 4, 1),
    (100e3, 3.3e-3, 7.7e-3, 2.1e-3, 3, 1),
    (100e3, 1.23456e-3, 2.34567e-3, 3.45678e-3, 5, 7),  # durations off the sample grid
    (33333.0, 1e-3, 1e-3, 1e-3, 6, 3),
    (20e3, 10.01e-3, 20.03e-3, 10.07e-3, 2, 4),
])
@pytest.mark.parametrize('mode, holding', [('VC', -65e-3), ('IC', 0.0)])
def test_test_pulse_command_is_tiled_pulse_plus_holding(rate, pre, dur, post, average, downsample, mode, holding):
    # the command is the stimulus evaluated whole, and equals one pulse tiled per repeat plus the holding
    numPts = int(float((pre + dur + post) * rate) * downsample) // downsample
    amp = -10e-3
    pulses = [stimuli.SquarePulse(start_time=pre + i * numPts / rate, duration=dur, amplitude=amp)
              for i in range(average)]
    stimulus, command = clampCommand('test pulse', mode, holding, pulses, numPts * average, rate)
    one = stimuli.SquarePulse(start_time=pre, duration=dur, amplitude=amp).eval(n_pts=numPts, t0=0, sample_rate=rate).data
    np.testing.assert_array_equal(command, np.tile(one, average) + holding)
    assert stimulus.units == ('V' if mode == 'VC' else 'A')
    if holding:
        assert stimulus.items[0] == stimuli.Offset(holding, description='holding')
    assert list(stimulus.items[-average:]) == pulses
