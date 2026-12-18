import numpy as np
import pytest

from acq4.util.partial_results import Settlement


def test_settlement_defaults_to_nothing_settled():
    s = Settlement()
    assert s.counts == {}
    assert not s.isComplete()


def test_settlement_is_a_snapshot():
    counts = {'primary': np.int64(250), 'command': 1000}
    s = Settlement(counts)
    counts['primary'] = 999  # the producer's own counts move on
    assert s.counts == {'primary': 250, 'command': 1000}
    assert type(s.counts['primary']) is int
    with pytest.raises(TypeError):
        s.counts['primary'] = 1
    with pytest.raises(AttributeError):
        s.extra = 1
    assert s.counts == {'primary': 250, 'command': 1000}


def test_is_complete():
    assert Settlement({'frames': 3}, complete=True).isComplete()
    assert not Settlement({'frames': 3}).isComplete()


def test_settlements_compare_by_counts_and_completeness():
    assert Settlement({'x': 1}) == Settlement({'x': np.int64(1)})
    assert hash(Settlement({'x': 1})) == hash(Settlement({'x': 1}))
    assert Settlement({'x': 1}) != Settlement({'x': 2})
    assert Settlement({'x': 1}) != Settlement({'x': 1}, complete=True)
    assert Settlement({'x': 1}) != Settlement({'x': 1, 'y': 0})
    assert Settlement() != {}
