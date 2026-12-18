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


def test_settled_values_are_copied_once_and_never_recomputed():
    """Values already in the buffer are not read from the DAQ task again: garbage written over the
    source's settled prefix after a partial reaches neither later partials nor the final result."""
    records = {'a': np.arange(100.0), 'b': -np.arange(100.0)}
    run = FakeDaqRun({ch: r.copy() for ch, r in records.items()}, 1000.0)
    partials = [run.partial(a=30, b=10)]
    run.daqTask.records['a'][:30] = 7.0
    run.daqTask.records['b'][:10] = 7.0
    partials.append(run.partial(a=60, b=50))
    run.daqTask.records['a'][:60] = 7.0
    run.daqTask.records['b'][:50] = 7.0
    final = run.final()
    for res in partials + [final]:
        for ch, n in res.settlement.counts.items():
            np.testing.assert_array_equal(channelRow(res, ch)[:n], records[ch][:n])
    np.testing.assert_array_equal(channelRow(final, 'a')[60:], records['a'][60:])


def test_partial_results_are_read_only_and_the_final_result_writable():
    run = FakeDaqRun({'a': np.arange(10.0)}, 1000.0)
    partial = run.partial(a=5)
    with pytest.raises(ValueError):
        partial['a'][:] = 0.0
    with pytest.raises(ValueError):
        channelRow(partial, 'a')[0] = 0.0
    final = run.final()
    final['a'][0] = 1.5  # the final result stays writable; it shares the partials' memory
    assert channelRow(partial, 'a')[0] == 1.5


def test_partial_result_reads_each_daq_task_once():
    run = FakeDaqRun({'a': np.arange(10.0), 'b': np.arange(10.0), 'c': np.arange(10.0)}, 1000.0)
    run.partial(a=5)
    run.partial(a=6, b=6, c=6)
    assert run.daqTask.readCalls == 2
