"""Lock mode compatibility table for the simulated catalog manager.

The matrix mirrors the familiar PostgreSQL conflicting-lock table (requested
mode rows versus already-held mode columns). It is intentionally self
contained so the validator never depends on a live database.

The conflict relation is symmetric: ``conflicts(requested, held)`` equals
``conflicts(held, requested)`` for every pair.
"""

from typing import Dict, FrozenSet, List

from .models import LockMode

# Weakest -> strongest ordering used for escalation checks.
MODE_ORDER: List[LockMode] = [
    LockMode.ACCESS_SHARE,
    LockMode.ROW_SHARE,
    LockMode.ROW_EXCLUSIVE,
    LockMode.SHARE_UPDATE_EXCLUSIVE,
    LockMode.SHARE,
    LockMode.SHARE_ROW_EXCLUSIVE,
    LockMode.EXCLUSIVE,
    LockMode.ACCESS_EXCLUSIVE,
]

# 1 means the requested row mode conflicts with the existing column mode.
# Column order matches MODE_ORDER. The table is the standard symmetric
# PostgreSQL lock-conflict matrix.
_CONFLICT_MATRIX: List[List[int]] = [
    [0, 0, 0, 0, 0, 0, 0, 1],  # access_share
    [0, 0, 0, 0, 0, 0, 1, 1],  # row_share
    [0, 0, 0, 0, 1, 1, 1, 1],  # row_exclusive
    [0, 0, 0, 1, 1, 1, 1, 1],  # share_update_exclusive
    [0, 0, 1, 1, 0, 1, 1, 1],  # share
    [0, 0, 1, 1, 1, 1, 1, 1],  # share_row_exclusive
    [0, 1, 1, 1, 1, 1, 1, 1],  # exclusive
    [1, 1, 1, 1, 1, 1, 1, 1],  # access_exclusive
]

CONFLICTS_WITH: Dict[LockMode, FrozenSet[LockMode]] = {
    requested: frozenset(
        existing
        for existing, flag in zip(MODE_ORDER, row)
        if flag == 1
    )
    for requested, row in zip(MODE_ORDER, _CONFLICT_MATRIX)
}


def modes_conflict(requested: LockMode, existing: LockMode) -> bool:
    """Return whether ``requested`` cannot be granted alongside ``existing``."""
    return existing in CONFLICTS_WITH[requested]


def mode_strength(mode: LockMode) -> int:
    """Return the ordinal strength of a mode (0 weakest)."""
    return MODE_ORDER.index(mode)


def is_escalation(from_mode: LockMode, to_mode: LockMode) -> bool:
    """A real escalation requests a strictly stronger mode."""
    return mode_strength(to_mode) > mode_strength(from_mode)
