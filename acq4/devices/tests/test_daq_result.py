import numpy as np
import pytest
from MetaArray import MetaArray

import acq4.util.DataManager as DataManager
from acq4.devices.daq_result import channelRow
from acq4.devices.tests.daq_result_fakes import FakeDaqRun


def _final(seed=0):
    """Return the final result of a FakeDaqRun of channels 'primary' and 'command', 6 samples each."""
    data = np.random.default_rng(seed).normal(size=(2, 6))
    info = {'DAQ': {'primary': {'validSamples': 6}}, 'startTime': 12.5}
    return FakeDaqRun({'primary': data[0], 'command': data[1]}, 1000.0, info=info).final()


def test_channel_row_is_a_plain_view_of_the_named_channel():
    result = _final()
    row = channelRow(result, 'command')
    assert type(row) is np.ndarray and np.shares_memory(row, result.asarray())
    np.testing.assert_array_equal(row, result.asarray()[1])
    with pytest.raises(ValueError):
        channelRow(result, 'missing')


def test_result_with_settlement_stores_like_a_plain_metaarray(tmp_path):
    result = _final()
    assert result.settlement.isComplete()

    dh = DataManager.getDirHandle(str(tmp_path))
    fh = dh.writeFile(result, 'clamp1')

    assert fh.shortName().lower() == 'clamp1.ma'
    readBack = fh.read()
    assert type(readBack) is MetaArray and not hasattr(readBack, 'settlement')
    np.testing.assert_array_equal(readBack.asarray(), result.asarray())
    assert readBack.listColumns('Channel') == ['primary', 'command']
    assert readBack.infoCopy()[-1] == result.infoCopy()[-1]
