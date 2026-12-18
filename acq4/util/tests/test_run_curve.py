import numpy as np
import pytest

from acq4.util.run_curve import TraceEnvelope


def _bins(env):
    """Each bin's (first, last) sample, read from an envelope built over time = sample indices."""
    return list(zip(env.x[0::2].astype(int), env.x[1::2].astype(int)))


def _checkEnvelope(env, data, nSettled, nBins):
    """*env* is the min/max of data[:nSettled] in nBins bins partitioning the record."""
    bins = _bins(env)
    assert len(bins) == nBins
    assert bins[0][0] == 0 and bins[-1][1] == len(data) - 1
    assert all(last + 1 == nextFirst for (_, last), (nextFirst, _) in zip(bins, bins[1:]))
    for (first, last), ymax, ymin in zip(bins, env.y[0::2], env.y[1::2]):
        settled = data[first:min(last + 1, nSettled)]
        if len(settled) == 0:
            assert np.isnan(ymax) and np.isnan(ymin)
        else:
            assert (ymax, ymin) == (settled.max(), settled.min())


@pytest.mark.parametrize('nSettled', [0, 1, 99, 100, 101, 5000, 10007])
def test_envelope_is_the_min_max_of_the_settled_data_per_bin(nSettled):
    data = np.random.default_rng(0).normal(size=10007)
    env = TraceEnvelope(np.arange(len(data), dtype=float), nBins=100)
    env.update(data, nSettled)
    _checkEnvelope(env, data, nSettled, 100)


def test_envelope_folded_in_chunks_equals_one_fold():
    data = np.random.default_rng(1).normal(size=10007)
    time = np.arange(len(data), dtype=float)
    whole = TraceEnvelope(time, nBins=100)
    whole.update(data, len(data))

    chunked = TraceEnvelope(time, nBins=100)
    rng = np.random.default_rng(2)
    nSettled = 0
    while nSettled < len(data):
        # chunks that end mid-bin, on bin edges, span several bins, or add nothing
        nSettled = min(len(data), nSettled + int(rng.choice([0, 1, 7, 100, 333, 2500])))
        chunked.update(data, nSettled)
        _checkEnvelope(chunked, data, nSettled, 100)
    np.testing.assert_array_equal(chunked.x, whole.x)
    np.testing.assert_array_equal(chunked.y, whole.y)


def test_envelope_reads_only_settled_samples():
    data = np.arange(1000, dtype=float)
    env = TraceEnvelope(np.arange(1000, dtype=float), nBins=10)
    data[300:] = np.inf  # unsettled: undefined
    env.update(data, 300)
    assert np.nanmax(env.y) == 299


def test_record_shorter_than_the_bin_count_gets_a_bin_per_sample():
    data = np.array([3.0, -1.0, 2.0])
    env = TraceEnvelope(np.array([0.0, 0.5, 1.0]), nBins=100)
    env.update(data, 2)
    np.testing.assert_array_equal(env.x, [0.0, 0.0, 0.5, 0.5, 1.0, 1.0])
    np.testing.assert_array_equal(env.y, [3.0, 3.0, -1.0, -1.0, np.nan, np.nan])
