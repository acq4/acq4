"""Start MultiClamp 700B Commander for amplifiers that do not have a running instance.

Commander is launched once per amplifier serial number as ``MC700B.exe /S<serial> /T<title>``.
This runs in the ACQ4 process (not the driver's remote process in ``pythonExecutable`` mode), so it
does not need the Windows-only driver and its blocking retries are not subject to proxy timeouts.
"""
import os
import subprocess
import time

from acq4.logging_config import get_logger

logger = get_logger(__name__)

__all__ = ['findCommander', 'buildCommand', 'startCommanders']

# Relative to each Program Files folder
COMMANDER_LOCATIONS = [
    os.path.join('Molecular Devices', 'MultiClamp_64', 'MC700B.exe'),
    os.path.join('Molecular Devices', 'MultiClamp 700B Commander', 'MC700B.exe'),
]
PROGRAM_FILES_VARS = ['ProgramW6432', 'ProgramFiles', 'ProgramFiles(x86)']
RELAUNCH_DELAY = 2.0  # seconds between killing a stuck Commander and starting it again


def findCommander(configured=None):
    """Return the path to MC700B.exe: *configured* if given, otherwise the first standard
    installation location that exists. Raises FileNotFoundError if none is found.
    """
    if configured is not None:
        if not os.path.isfile(configured):
            raise FileNotFoundError(f"Configured MultiClamp Commander path does not exist: {configured}")
        return configured

    candidates = []
    for var in PROGRAM_FILES_VARS:
        folder = os.environ.get(var)
        if folder:
            candidates.extend(os.path.join(folder, loc) for loc in COMMANDER_LOCATIONS)
    for path in candidates:
        if os.path.isfile(path):
            return path
    raise FileNotFoundError(
        "MultiClamp Commander is not running and MC700B.exe was not found in any of: "
        + "; ".join(dict.fromkeys(candidates))
        + ". Set the commanderPath option of the MultiClamp device to use a different location."
    )


def buildCommand(exe, serial, title):
    """Return the argument list that starts Commander for amplifier *serial* with window *title*.

    Serial numbers are used exactly as in the channelID: that is the form Commander reports, and
    ``/S`` needs it with its leading zeros.
    """
    return [exe, f"/S{serial}", f"/T{title}"]


def _terminate(proc):
    proc.kill()
    proc.wait(timeout=10)


def startCommanders(titles, listRunning, exePath=None, attempts=3, attemptTimeout=20.0):
    """Start Commander for each amplifier in *titles* (serial number -> window title) that is not
    already running, and return {serial: reason} for the amplifiers that are still not running.

    listRunning returns the serial numbers of running amplifiers. *exePath* is the MC700B.exe to
    start, or None to search the standard locations.

    Commander sometimes fails to find its amplifier at startup and stops at its "Select Device"
    dialog, so a Commander that has not registered its amplifier within *attemptTimeout* seconds
    is killed and started again, up to *attempts* times in total.
    """
    def missing(serials):
        running = set(listRunning())
        return [sn for sn in serials if sn not in running]

    pending = missing(titles) if titles else []
    if not pending:
        return {}
    try:
        exe = findCommander(exePath)
    except FileNotFoundError as exc:
        return dict.fromkeys(pending, str(exc))

    failures = {}
    procs = {}
    for attempt in range(1, attempts + 1):
        for serial in pending:
            cmd = buildCommand(exe, serial, titles[serial])
            logger.info("Starting MultiClamp Commander (attempt %d of %d): %s", attempt, attempts, cmd)
            try:
                procs[serial] = subprocess.Popen(cmd, cwd=os.path.dirname(exe))
            except OSError as exc:
                failures[serial] = f"Could not start MultiClamp Commander for amplifier {serial}: {exc}"
        pending = [sn for sn in pending if sn not in failures]

        deadline = time.monotonic() + attemptTimeout
        while pending and time.monotonic() < deadline:
            time.sleep(0.5)
            pending = missing(pending)
        if not pending:
            break

        for serial in pending:
            logger.warning(
                "MultiClamp Commander did not find amplifier %s within %gs; killing it", serial, attemptTimeout)
            _terminate(procs[serial])
        if attempt < attempts:
            time.sleep(RELAUNCH_DELAY)
    else:
        for serial in pending:
            failures[serial] = (
                f"MultiClamp Commander did not find amplifier {serial} after {attempts} attempts of "
                f"{attemptTimeout:g}s. Check that the amplifier is powered and connected by USB.")
            logger.error(failures[serial])
    return failures
