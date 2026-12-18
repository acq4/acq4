"""Sensapex config options that the device no longer honors must fail at startup.

``xPitch`` used to build a non-orthogonal axis transform; nothing reads it now, so a rig that
sets it would silently report wrong global positions.
"""
from __future__ import annotations

import pytest


@pytest.fixture
def sensapex_cls(qapp, monkeypatch):
    pytest.importorskip("sensapex")

    class _StubManager:
        config = {}

    monkeypatch.setattr("acq4.getManager", lambda: _StubManager())
    from acq4.devices.Sensapex import Sensapex

    return Sensapex


def test_nonzero_xpitch_is_rejected(sensapex_cls):
    with pytest.raises(ValueError, match="xPitch"):
        sensapex_cls.rejectRemovedConfig({"xPitch": 30})


def test_zero_xpitch_is_accepted(sensapex_cls):
    sensapex_cls.rejectRemovedConfig({"xPitch": 0})


def test_absent_xpitch_is_accepted(sensapex_cls):
    sensapex_cls.rejectRemovedConfig({})


def test_driver_without_limit_support_is_rejected(sensapex_cls):
    class _OldDriver:
        pass

    with pytest.raises(RuntimeError, match="set_limits"):
        sensapex_cls.requireDriverSupport(_OldDriver())
