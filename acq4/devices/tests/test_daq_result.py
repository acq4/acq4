import numpy as np
import pytest
from MetaArray import MetaArray

import acq4.util.DataManager as DataManager
from acq4.devices.daq_result import channelRow
from acq4.util.partial_results import Settlement


def _info():
    return [
        {'name': 'Channel', 'cols': [{'name': 'primary', 'units': 'V'}, {'name': 'command', 'units': 'A'}]},
        {'name': 'Time', 'units': 's', 'values': np.arange(6) * 1e-3},
        {'DAQ': {'primary': {'validSamples': 6}}, 'startTime': 12.5},
    ]


def test_channel_row_is_a_plain_view_of_the_named_channel():
    data = np.arange(12.0).reshape(2, 6)
    result = MetaArray(data, info=_info())
    row = channelRow(result, 'command')
    assert type(row) is np.ndarray and np.shares_memory(row, data)
    np.testing.assert_array_equal(row, data[1])
    with pytest.raises(ValueError):
        channelRow(result, 'missing')


def test_result_with_settlement_stores_like_a_plain_metaarray(tmp_path):
    arr = np.random.default_rng(0).normal(size=(2, 6))
    result = MetaArray(arr.copy(), info=_info())
    result.settlement = Settlement({'primary': 6, 'command': 6}, complete=True)

    dh = DataManager.getDirHandle(str(tmp_path))
    fh = dh.writeFile(result, 'clamp1')

    assert fh.shortName().lower() == 'clamp1.ma'
    readBack = fh.read()
    assert type(readBack) is MetaArray and not hasattr(readBack, 'settlement')
    np.testing.assert_array_equal(readBack.asarray(), arr)
    assert readBack.listColumns('Channel') == ['primary', 'command']
    assert readBack.infoCopy()[-1] == _info()[-1]
