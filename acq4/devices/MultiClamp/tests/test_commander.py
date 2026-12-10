"""Automatic start of MultiClamp 700B Commander: executable discovery, command line, and
launch / kill-and-retry behavior."""
import pytest

from acq4.devices.MultiClamp import commander

SERIAL = '00832774'
OTHER = '00111111'


def test_build_command_pads_serial_and_sets_title():
    assert commander.buildCommand('MC700B.exe', '832774', 'A, B') == ['MC700B.exe', '/S00832774', '/TA, B']
    assert commander.buildCommand('MC700B.exe', SERIAL, 'A')[1] == '/S00832774'


def test_find_commander_prefers_configured_path(tmp_path):
    exe = tmp_path / 'MC700B.exe'
    exe.write_text('')
    assert commander.findCommander(str(exe)) == str(exe)
    with pytest.raises(FileNotFoundError, match='Configured'):
        commander.findCommander(str(tmp_path / 'missing.exe'))


def test_find_commander_searches_standard_locations(tmp_path, monkeypatch):
    for var in commander.PROGRAM_FILES_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv('ProgramFiles', str(tmp_path))
    with pytest.raises(FileNotFoundError, match='MC700B.exe was not found.*commanderPath'):
        commander.findCommander()

    exe = tmp_path / commander.COMMANDER_LOCATIONS[1]
    exe.parent.mkdir(parents=True)
    exe.write_text('')
    assert commander.findCommander() == str(exe)


class FakeProc:
    def __init__(self, cmd, clock):
        self.cmd = cmd
        self.clock = clock
        self.startedAt = clock[0]
        self.killedAt = None

    @property
    def killed(self):
        return self.killedAt is not None

    def kill(self):
        self.killedAt = self.clock[0]

    def wait(self, timeout=None):
        pass


@pytest.fixture
def clock():
    """Fake time in seconds; only advances in time.sleep()."""
    return [0.0]


@pytest.fixture
def launched(monkeypatch, clock):
    """List of FakeProc for every Commander launch."""
    procs = []

    def popen(cmd, **kw):
        procs.append(FakeProc(cmd, clock))
        return procs[-1]

    monkeypatch.setattr(commander.subprocess, 'Popen', popen)
    monkeypatch.setattr(commander, 'findCommander', lambda path=None: path or 'C:/mcc/MC700B.exe')
    monkeypatch.setattr(commander.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(commander.time, 'monotonic', lambda: clock[0])
    return procs


def _launchedSerials(procs):
    return lambda: [p.cmd[1][2:] for p in procs]


def test_starts_one_commander_per_missing_amplifier(launched):
    titles = {SERIAL: 'Clamp1, Clamp2', OTHER: 'Clamp3'}
    # A Commander "appears" as soon as it has been launched.
    assert commander.startCommanders(titles, _launchedSerials(launched)) == {}

    assert sorted(p.cmd for p in launched) == [
        ['C:/mcc/MC700B.exe', '/S00111111', '/TClamp3'],
        ['C:/mcc/MC700B.exe', '/S00832774', '/TClamp1, Clamp2'],
    ]
    assert not any(p.killed for p in launched)


def test_uses_configured_path(launched):
    assert commander.startCommanders({SERIAL: 'Clamp1'}, _launchedSerials(launched), 'D:/mcc/MC700B.exe') == {}
    assert launched[0].cmd[0] == 'D:/mcc/MC700B.exe'


def test_does_not_start_running_amplifier(launched):
    # Commander may report the serial with or without leading zeros.
    assert commander.startCommanders({SERIAL: 'Clamp1'}, lambda: ['832774']) == {}
    assert launched == []


def test_nothing_requested_does_nothing(launched):
    assert commander.startCommanders({}, lambda: pytest.fail("should not enumerate amplifiers")) == {}
    assert launched == []


def test_waits_for_slow_commander(launched, clock):
    # Commander takes 5 s to register its amplifier; that is not a reason to kill it.
    assert commander.startCommanders({SERIAL: 'Clamp1'}, lambda: [SERIAL] if clock[0] >= 5 else []) == {}
    assert len(launched) == 1
    assert not launched[0].killed


def test_kills_at_timeout_and_relaunches_after_delay(launched):
    commander.startCommanders({SERIAL: 'Clamp1'}, lambda: [], attempts=2, attemptTimeout=20.0)

    first, second = launched
    assert first.startedAt == 0
    assert first.killedAt == pytest.approx(20.0)
    assert second.startedAt == pytest.approx(20.0 + commander.RELAUNCH_DELAY)
    assert second.killedAt == pytest.approx(40.0 + commander.RELAUNCH_DELAY)


def test_kills_and_restarts_commander_that_never_finds_amplifier(launched):
    # The first Commander gets stuck at its Select Device dialog; the second one works.
    assert commander.startCommanders({SERIAL: 'Clamp1'}, lambda: [SERIAL] if len(launched) == 2 else []) == {}

    assert len(launched) == 2
    assert [p.killed for p in launched] == [True, False]
    assert launched[0].cmd == launched[1].cmd


def test_gives_up_after_all_attempts(launched):
    failures = commander.startCommanders({SERIAL: 'Clamp1', OTHER: 'Clamp3'}, lambda: [OTHER], attempts=3)
    assert list(failures) == [SERIAL]
    assert 'powered and connected' in failures[SERIAL]
    assert len(launched) == 3
    assert all(p.killed for p in launched)


def test_only_restarts_the_amplifier_that_is_missing(launched):
    def running():
        # OTHER starts at once; SERIAL only on its second launch.
        serials = [OTHER] if any(p.cmd[1] == '/S' + OTHER for p in launched) else []
        if sum(p.cmd[1] == '/S' + SERIAL for p in launched) >= 2:
            serials.append(SERIAL)
        return serials

    assert commander.startCommanders({SERIAL: 'Clamp1', OTHER: 'Clamp3'}, running) == {}

    assert [(p.cmd[1], p.killed) for p in launched] == [
        ('/S' + SERIAL, True), ('/S' + OTHER, False), ('/S' + SERIAL, False),
    ]


def test_missing_executable_fails_only_amplifiers_that_are_not_running(launched, monkeypatch):
    def notFound(path=None):
        raise FileNotFoundError("MC700B.exe was not found")

    monkeypatch.setattr(commander, 'findCommander', notFound)
    failures = commander.startCommanders({SERIAL: 'Clamp1', OTHER: 'Clamp3'}, lambda: [OTHER])
    assert failures == {SERIAL: "MC700B.exe was not found"}
    assert launched == []


def test_launch_error_fails_only_that_amplifier(launched, monkeypatch):
    popen = commander.subprocess.Popen

    def failForSerial(cmd, **kw):
        if cmd[1] == '/S' + SERIAL:
            raise OSError("access denied")
        return popen(cmd, **kw)

    monkeypatch.setattr(commander.subprocess, 'Popen', failForSerial)
    failures = commander.startCommanders({SERIAL: 'Clamp1', OTHER: 'Clamp3'}, _launchedSerials(launched))
    assert list(failures) == [SERIAL]
    assert 'access denied' in failures[SERIAL]
    assert [p.cmd[1] for p in launched] == ['/S' + OTHER]
