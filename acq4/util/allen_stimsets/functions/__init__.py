"""Ported MIES patch-seq analysis functions, registered by MIES name (``functionFor``).

The port reproduces MIES's per-sweep and per-set decisions, with the MIES bugs found while porting
fixed. Most fixes change only stored values or sample alignment. The four below change a decision
(pass/fail, DAScale, early stop or set end); they are deliberate deviations. The cells are the
recorded cells the replay tests compare against; their expected-difference tables
(``tests/test_functions_vm_da.py`` ``LOST_FILLIN_SETS``, ``tests/test_functions_sp_rb_ra_cr.py``
``EXPECTED``) name the deviation (D1..D4) each difference shows, and fail when one goes stale:
update the entry here when they change.

DEVIATIONS
----------
D1. AdaptiveSupra keeps the fill-in found at preSet (``dascale.DAScale._adaptivePreSet``).
    MIES: when the RhSuAd data already meet the negative-slope criterion at preSet,
    ``PSQ_DS_AdaptiveIsFinished`` adds a fill-in DAScale between the last positive and the negative
    slope, then preSet discards it; its "fill-in added" flag stays set, so the set never measures
    that point. Port: the fill-in stays in the future DAScales and is measured first. Why: the
    flag and the list disagree in MIES, and the f-I curve loses the point the algorithm asked for.
    Fires in cells 1539885953 (SCI 4750219), 1544222282 (SCI 7122419) and 1544221355
    (SCI 5162498): different DAScales and a different set end.

D2. Chirp evaluates bounds over the chirp cycles only (``chirp.Chirp.midSweep``).
    MIES: the response minimum and maximum are taken from the start of the spike window, which
    includes 500 ms of pre-chirp baseline. Port: from the start of the first to the end of the
    last evaluated cycle (``U_CR_CE``). Why: the bounds rate the chirp response; a baseline dip
    before the chirp should not rescale DAScale. Fires in cell 1544261931, C2CHIRPB180503_DA_0
    (SCI 4309349): sweep 81 is inside bounds (``__BA``, pass, no early stop) where MIES saw
    ``__BB`` (decrease, early stop at 7459.1 ms), so sweep 82 plays 30 pA instead of MIES's 16 pA
    (and its pulse duration differs by DAC rounding of that DAScale).

D3. Chirp runs the DAScale limit check on every sweep but the stimset's last
    (``base.AnalysisFunction.nextSweepOutOfRange``). MIES: the last-sweep test reads the previous
    set's sweep count, so it can skip the check on a sweep that is not the last. Port: uses this
    set's stimset sweep index. Why: a DAScale beyond the DAC range must not be played. Fires in cell
    1544261931, C2CHIRPB180503_DA_0 (SCI 4309349), sweep 72: checked (in range) where MIES did
    not check; there the decision is the same, elsewhere an out-of-range DAScale ends the set.

D4. Chirp stops a sweep early once baseline QC has passed (``chirp.Chirp.midSweep``).
    MIES: in cell 1544261931, C2CHIRPA180503_DA_0 (SCI 9215), sweep 71, post-pulse chunk 1
    (ending 23581.5 ms) passed, yet the sweep was acquired to its end. Port: stops at 23600 ms,
    as PSQ_Chirp does when baseline QC passes. Why: the remaining data are not evaluated; the
    recording does not show why MIES carried on.
"""

from . import (
    access_resistance_smoke,
    chirp,
    dascale,
    pipette_in_bath,
    ramp,
    rheobase,
    seal_evaluation,
    square_pulse,
    true_resting_vm,
)
from .base import AnalysisFunction, RunContext, functionFor, register
