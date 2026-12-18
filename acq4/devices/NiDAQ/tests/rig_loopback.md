# NI-DAQ loopback check on a rig

The NI-DAQ read path (`SuperTask.readAvailable()` during a run, `readInto()` at offsets for the
final read) is otherwise tested only against the mock driver. `test_rig_loopback.py` checks it on
real hardware. It is skipped unless you opt in.

## Setup

1. Pick an analog output and an analog input on one DAQ device that you can wire together and that
   nothing else is connected to. **The test drives that output with a ±2 V sine.** Optionally,
   pick a digital output line and a digital input line to wire together as well.
2. Wire them: AO → AI (and DO → DI). Use RSE, or whatever matches the DAQ's default AI mode.
3. Close ACQ4 and anything else using the DAQ.

## Run

```
ACQ4_RIG_LOOPBACK=/Dev1/ao0:/Dev1/ai0 \
ACQ4_RIG_DIGITAL_LOOPBACK=/Dev1/port0/line0:/Dev1/port0/line1 \
python -m pytest -v -p no:cacheprovider acq4/devices/NiDAQ/tests/test_rig_loopback.py
```

Leave out `ACQ4_RIG_DIGITAL_LOOPBACK` to check only the analog loopback. It runs four 2 s
recordings: with and without partial results (`updateInterval` 0.05 s), at downsample 1 and 10.

## What to check

- All four cases pass. A failure in the case without partial results points at the final read;
  a failure only with partial results points at the reads made while the run goes on.
- Watch for DAQmx errors in the output, especially -200284 ("samples not yet available") and
  -200279 (buffer overwritten). Either means the driver does not behave as the read path assumes.
- Optionally, record the same protocol (AO sine looped back to AI) in TaskRunner with this acq4
  and with a version known to read correctly, and compare the stored traces; they should match
  within noise.

Report failures, with the DAQ model, on the acq4 issue tracker.
