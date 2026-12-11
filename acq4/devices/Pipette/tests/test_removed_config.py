"""A Pipette config written for the idle-position behavior must fail at startup, not run with defaults.

``idleHeight`` and ``idleDistance`` were replaced by ``parkHeight`` and ``parkRadius``. Left
unread they would silently put the tip at the new defaults instead of where the rig's config
asked for.
"""
from __future__ import annotations

import pytest

from acq4.devices.Pipette import Pipette


@pytest.mark.parametrize("key", ["idleHeight", "idleDistance"])
def test_removed_idle_options_are_rejected(key):
    with pytest.raises(ValueError, match=key):
        Pipette.rejectRemovedConfig({key: 1e-3})


def test_error_points_at_the_replacement_options():
    with pytest.raises(ValueError, match="parkHeight"):
        Pipette.rejectRemovedConfig({"idleHeight": 1e-3})


def test_current_config_is_accepted():
    Pipette.rejectRemovedConfig({"parkHeight": 1e-3, "parkRadius": 4e-4})
