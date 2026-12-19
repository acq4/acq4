"""Stimset actions: run one MIES stimset, or a chain of them, on this pipette's clamp
through StimsetRunner, storing into the current data directory and the cell's notebook.

Amplifier settings an analysis function asks for are undone automatically, and when
depends on their scope:

- Set scope: settings for one stimset only (e.g. PipetteInBath turning holding off,
  Chirp's Bessel filter). Undone as soon as that stimset ends.
- Run scope: settings MIES keeps for the rest of the cell. The one that matters is the
  autobias target that X0NRMP (TrueRestingMembranePotential, "VM") measures: the IC
  stimsets after it (Rheobase, Ramp, Chirp, ...) hold the cell at that target and check
  their baseline against it. Run-scope settings last until the action that made them
  returns -- one `run_stimset` or `run_stimset_chain` call -- and are then undone.

Why per action: between actions the protocol moves the pipette through ACQ4 patch
states (seal, break-in, reseal, ...), and each state sets the amplifier up as it needs
and expects to find it as it left it, not with a stimset's leftover autobias.

The consequence for protocols: stimsets that must share a run-scope setting have to run
in one action. A later `run_stimset_chain("C2CHIRPA180503_DA_0", ...)` starts from the
autobias target as it was before X0NRMP ran, so its baseline checks would compare the
cell against the wrong voltage. Pass the later chains in ``then=`` instead:
``run_stimset_chain(ctx, "X0NRMP_DA_0", "X7RampN3_DA_0",
then=[("C2CHIRPA180503_DA_0", "C2CHIRPB180503_DA_0")])`` runs the chirps in the same run,
at the target VM measured, and undoes it only when the whole call returns.
"""

from __future__ import annotations

from acq4.util.allen_stimsets.notebook import Notebook
from acq4.util.task import check_stop, current_task

from .device import held_pressure


def cell_notebook(ctx):
    """Return this cell's stimset Notebook, loaded from the current data directory.

    The orchestrator makes the cell's directory current for its protocol, so this is
    the cell's ``notebook.yaml``; a retried cell reloads it and continues the same
    notebook. Loaded afresh on every call (each stimset action loads it once).
    """
    return Notebook(ctx.manager.getCurrentDir())


def _loadStimsets(source):
    """Stimset definitions from *source* (a MIES NWB path), or the production set if None."""
    from acq4.util.allen_stimsets import stimset

    if source is None:
        return stimset.loadProductionStimsets()
    return stimset.loadStimsets(source)


def _stopCheck(ctx):
    """Return a callable that is True once this action's task is stopped or the
    operator asked for the next cell. Built on, and polled from, the action's thread."""
    task = current_task()
    return lambda: (task is not None and task.is_stopped) or ctx.next_cell_requested()


def _newRunner(ctx, source, test_pulse, param_overrides, functions=None):
    """Build a StimsetRunner on this pipette's clamp, storing in the current data directory."""
    # Deferred: the runner imports device and Qt code that acq4.experiment does not need.
    from acq4.util.allen_stimsets.runner import StimsetRunner

    return StimsetRunner(
        ctx.pipette.clampDevice,
        _loadStimsets(source),
        cell_notebook(ctx),
        ctx.manager.getCurrentDir(),
        testPulse=test_pulse,
        paramOverrides=param_overrides,
        manager=ctx.manager,
        functions=functions,
        stopCheck=_stopCheck(ctx),
    )


def _raiseIfStopped(ctx) -> None:
    """Raise Stopped, or the next-cell flow signal, if either ended the run early."""
    check_stop()
    if ctx.next_cell_requested():
        ctx.next_cell()


def _resultLines(name, result) -> list[str]:
    lines = [f"{name}: {'passed' if result.passed else 'FAILED'}"]
    lines += [f"  {key}: {value}" for key, value in result.values.items()]
    return lines


def run_stimset(
    ctx,
    name: str,
    source=None,
    test_pulse=None,
    param_overrides: dict | None = None,
    pressure: float | None = None,
    pausable: bool = False,
    clamp_mode: str | None = None,
):
    """Run one stimset with its analysis function and return its SetResult.

    Blocks until the set ends. A failed set is returned, not raised; the caller decides.
    The runner runs on this action's thread. Stopping the run or requesting the next
    cell stops the current sweep early and ends the set (its data and notebook entries
    are kept); then Stopped or the next-cell flow signal is raised.

    Amplifier settings the stimset's analysis function requests are undone when this
    call returns, run-scope ones (e.g. VM's autobias target) included; see the module
    docstring for what that means for the stimsets that follow.

    Parameters
    ----------
    name : str
        Stimset name, e.g. ``'EXTPBREAKN180424_DA_0'``.
    source : str or Path, optional
        MIES NWB to read stimsets from; default the production stimsets.
    test_pulse : TestPulseSettings, optional
        Inserted test pulse; default the runner's.
    param_overrides : dict, optional
        ``{stimset name: {analysis parameter: value}}``.
    pressure : float, optional
        Pressure (Pa) held from the regulator during the set, then restored.
    pausable : bool
        Honor a pause request before starting. Default False: most stimsets run with the
        tip on a cell.
    clamp_mode : str, optional
        'VC' or 'IC': play the stimset as a plain recording in this mode instead of with an
        analysis function. Required for stimsets without one (e.g. EXTPEXPEND).
    """
    with ctx.log_action(f"Stimset {name}", pausable=pausable) as action_entry:
        action_entry.set_status(f"running {name}")
        functions = None
        if clamp_mode is not None:
            from acq4.util.allen_stimsets.functions.plain import plainRecording

            functions = {name: plainRecording(clamp_mode)}
        runner = _newRunner(ctx, source, test_pulse, param_overrides, functions)
        with held_pressure(ctx.pipette, pressure, action_entry.name):
            result = runner.runSet(name)
        _raiseIfStopped(ctx)
        lines = _resultLines(name, result)
        action_entry.set_status(lines[0])
        action_entry.set_details("text", {"lines": lines})
        ctx.log(lines[0])
        return result


def run_stimset_chain(
    ctx,
    start: str,
    end: str | None = None,
    source=None,
    test_pulse=None,
    param_overrides: dict | None = None,
    pausable: bool = False,
    then: list[tuple[str, str | None]] = (),
):
    """Run stimsets from *start* through *end* and return ``[(name, SetResult), ...]``.

    Chaining and where the chain stops are StimsetRunner.runChain's; results are in run
    order. *then* lists further ``(start, end)`` chains run afterwards in the same run; a
    failed chain does not skip them.

    Use *then* whenever a later chain depends on a run-scope setting an earlier one made:
    all chains of one call share run-scope amplifier settings, and they are undone only
    when the call returns. The production case is the chirps, which must run at the
    autobias target X0NRMP (VM) measured, so they go in ``then`` of the X0NRMP..X7RampN3
    chain rather than in a call of their own (see the module docstring). Other behavior
    and parameters as for run_stimset(), without `pressure`.
    """
    chains = [(start, end), *then]
    title = " ; ".join(f"{s} -> {e}" if e is not None else f"from {s}" for s, e in chains)
    title = f"Stimsets {title}"
    with ctx.log_action(title, pausable=pausable) as action_entry:
        action_entry.set_status(f"running from {start}")
        runner = _newRunner(ctx, source, test_pulse, param_overrides)
        results = runner.runChains(chains)
        _raiseIfStopped(ctx)
        lines = []
        for setName, result in results:
            lines += _resultLines(setName, result)
        passed = sum(1 for _, r in results if r.passed)
        summary = f"{passed}/{len(results)} sets passed"
        action_entry.set_status(summary)
        action_entry.set_details("text", {"lines": [summary] + lines})
        ctx.log(f"{title}: {summary}")
        return results
