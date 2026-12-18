"""A WaterSensor config written for 60 Hz detection must fail at startup, not be reinterpreted.

The sensor now compares a voltage against ``threshold`` in volts. An old config's
``threshold`` was a z-score, so loading it unchanged would silently mis-set the detector.
"""
from __future__ import annotations

import pytest

from acq4.devices.WaterSensor import WaterSensor


@pytest.mark.parametrize("key", ["method", "recordDuration"])
def test_removed_60hz_options_are_rejected(key):
    with pytest.raises(ValueError, match=key):
        WaterSensor.rejectRemovedConfig({"channel": {}, key: "x"})


def test_error_says_threshold_is_now_volts():
    with pytest.raises(ValueError, match="volts"):
        WaterSensor.rejectRemovedConfig({"method": "60hz_ground", "threshold": 2.0})


def test_current_config_is_accepted():
    WaterSensor.rejectRemovedConfig({"channel": {}, "threshold": 2.5, "interval": 5.0})
