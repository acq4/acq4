"""The Imager's mock PMT waveform, as the mock NI-DAQ driver calls it (a mockFunc)."""

import numpy as np

from acq4.modules.Imager.Imager import Imager

RATE = 100_000.0
N = 1000


def test_windows_have_their_length_and_join_into_one_sine(monkeypatch):
    monkeypatch.setattr(np.random, 'normal', lambda loc, scale, size: np.zeros(size))
    windows = [(0, 300), (300, 301), (301, 1000)]
    pieces = [Imager._mock_PMT_waveform(None, N, RATE, start, stop, 0.0) for start, stop in windows]
    assert [len(p) for p in pieces] == [stop - start for start, stop in windows]
    np.testing.assert_allclose(
        np.concatenate(pieces), np.sin(2 * np.pi * 500 * np.arange(N) / RATE), atol=1e-12
    )
