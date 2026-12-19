"""Coordinate account-scoped inventory invalidation and global Home claims."""

import time

from src.home import harvest
from src.home.execution import verify_home_session
from src.home.terminal import LedgerConflictError, TerminalState, TerminalStore


def invalidate_home_counts(task, store: TerminalStore, state: TerminalState) -> TerminalState:
    """A global claim or board submission may change the backpack even if interrupted."""
    verify_home_session(task)
    if not state.updated or state.stale:
        return state
    with store.edit(account=state.account) as current:
        if not current.matches_visit(state):
            raise LedgerConflictError(task.tr("运行记录已变化，请重新核对。"))
        current.stale = True
    return current


def harvest_production(task, store: TerminalStore, state: TerminalState) -> bool:
    """Return whether a successful global claim released any timed batches."""
    if state.starting or state.interrupted_forge:
        return False
    state = invalidate_home_counts(task, store, state)
    # Work finishing while the claim dialog is closing may still be in the
    # building. Leave it for the next pass without visiting the building.
    cutoff = time.time()
    harvest.claim_home(task)
    if not state.slots and not any(r.in_flight for r in state.equip_requests):
        return False
    verify_home_session(task)
    with store.edit(account=state.account) as current:
        if not current.matches_visit(state):
            raise LedgerConflictError(task.tr("运行记录已变化，请重新核对。"))
        return current.retire_due(cutoff)
