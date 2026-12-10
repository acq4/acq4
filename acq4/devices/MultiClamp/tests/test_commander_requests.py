"""Which Commander windows the MultiClamp devices start, and how a failure to start one affects
each device: channelID parsing, grouping of device channels by amplifier, once-per-session start."""
from types import SimpleNamespace

import pytest

from acq4.devices.MultiClamp import multiclamp
from acq4.devices.MultiClamp.multiclamp import commanderFailure, commanderRequests, serialFromChannelId

CHAN1 = 'model:MC700B,sn:00832774,chan:1'
CHAN2 = 'model:MC700B,sn:00832774,chan:2'
OTHER = 'model:MC700B,sn:00111111,chan:1'
EXTRA = 'model:MC700B,sn:00222222,chan:1'
OLD = 'model:MC700A,com:3,dev:0,chan:1'


def _cfg(channelId, **extra):
    return {'driver': 'MultiClamp', 'channelID': channelId, **extra}


def test_serial_from_channel_id():
    assert serialFromChannelId(CHAN1) == '00832774'
    assert serialFromChannelId(OLD) is None
    assert serialFromChannelId('') is None


def test_channels_of_one_amplifier_share_a_title():
    titles, exePath = commanderRequests({
        'Clamp1': _cfg(CHAN1),
        'Clamp2': _cfg(CHAN2, commanderPath='C:/mcc/MC700B.exe'),
        'Clamp3': _cfg(OTHER, commanderPath='D:/mcc/MC700B.exe'),
    })
    assert titles == {'00832774': 'Clamp1, Clamp2', '00111111': 'Clamp3'}
    assert exePath == 'C:/mcc/MC700B.exe'


def test_ignores_other_devices_and_700a():
    titles, exePath = commanderRequests({
        'Old': _cfg(OLD),
        'DAQ': {'driver': 'NiDAQ'},
        'Nested': {'driver': 'MultiClamp', 'config': {'channelID': OTHER}},
    })
    assert titles == {'00111111': 'Nested'}
    assert exePath is None


@pytest.fixture
def started(monkeypatch):
    """Records calls to startCommanders as (titles, exePath) in .calls; each call returns (or
    raises) .result."""
    state = SimpleNamespace(calls=[], result={})

    def startCommanders(titles, listRunning, exePath=None):
        state.calls.append((titles, exePath))
        if isinstance(state.result, Exception):
            raise state.result
        return state.result

    monkeypatch.setattr(multiclamp, '_commanderFailures', None)
    monkeypatch.setattr(multiclamp, 'startCommanders', startCommanders)
    return state


def _manager(devices, disabled=()):
    return SimpleNamespace(config={'devices': devices}, disableAllDevs=False, disableDevs=list(disabled))


def test_starts_enabled_amplifiers_once_and_fails_only_the_missing_one(started):
    dm = _manager({'Clamp1': _cfg(CHAN1), 'Clamp2': _cfg(CHAN2), 'Off': _cfg(OTHER)}, disabled=['Off'])
    started.result = {'00222222': 'amplifier 00222222 is off'}

    # The loading device is not in the top-level devices section.
    assert commanderFailure(dm, 'Extra', _cfg(EXTRA), list) == 'amplifier 00222222 is off'
    assert commanderFailure(dm, 'Clamp1', _cfg(CHAN1), list) is None
    assert commanderFailure(dm, 'Clamp2', _cfg(CHAN2), list) is None

    assert started.calls == [({'00832774': 'Clamp1, Clamp2', '00222222': 'Extra'}, None)]


def test_start_error_fails_700b_devices_without_retrying(started):
    dm = _manager({'Clamp1': _cfg(CHAN1), 'Clamp3': _cfg(OTHER), 'Old': _cfg(OLD)})
    started.result = OSError("driver unavailable")

    assert 'driver unavailable' in commanderFailure(dm, 'Clamp1', _cfg(CHAN1), list)
    assert 'driver unavailable' in commanderFailure(dm, 'Clamp3', _cfg(OTHER), list)
    assert commanderFailure(dm, 'Old', _cfg(OLD), list) is None
    assert len(started.calls) == 1
