"""The integration worktree's name infix and its lifecycle lock (issue #1076, #505 §1).

``integrate`` assembles the integration line in a worktree beside the target checkout
(``integrate._integ_worktree``) and holds the lock while it does. The footprint sweep finds
those trees by the infix and takes the same lock before it removes one, and the doctor
counts them. The two live in a module of their own so that the sweep and the doctor take
them without loading ``integrate``, which imports ``publish`` (and so ``leaves``) when it
loads. ``integrate`` imports both back, and ``fold`` and the re-gate look ``integ_lock`` up
there, so a patch of ``integrate.integ_lock`` still reaches them. This module loads nothing
of the harness; ``worktree`` is imported only when the lock is taken.
"""

from __future__ import annotations

import contextlib
from pathlib import Path

# The harness-owned sibling-dir infix for integration worktrees; single-sourced so the
# footprint sweeper (issue #297) globs exactly what ``integrate._integ_worktree`` creates.
INTEG_INFIX = ".pdca-integ-"


@contextlib.contextmanager
def integ_lock(wt: Path, *, wait: bool = True):
    """Advisory exclusive lock on an integration worktree's LIFECYCLE (#297 review
    round 6); yields whether it was acquired. :func:`integrate.fold`'s build (prepare →
    apply/commit → push) and the between-waves re-gate hold it for their whole
    critical section, and the footprint sweeper tries it non-blocking — without it, a
    flow finishing on one base could force-remove the worktree where ANOTHER process
    is mid-fold or mid-re-gate, failing that run or invalidating its re-gate result
    (`_sweep_quietly` only joins its own lane threads). The ``.lock`` sidecar lives
    NEXT TO the worktree (same convention as the lane lock), so it survives worktree
    removal and two processes racing over a recreated tree still serialize. Blocking
    for users (concurrent folds of the same target serialize instead of clobbering
    each other's ``checkout -B``); never raises itself — an unopenable/untakeable
    lock yields False and the CALLER decides (#297 review round 7): fold and the
    re-gate fail CLOSED with :class:`integrate.IntegrationError`, the sweeper leaves
    the tree alone."""
    from . import worktree  # lazy: keep integ_tree importable without the lock helpers
    try:
        fh = wt.with_name(wt.name + ".lock").open("w")
    except OSError:
        yield False
        return
    try:
        try:
            worktree._lock_file(fh, wait=wait)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            with contextlib.suppress(OSError):
                worktree._unlock_file(fh)
    finally:
        fh.close()
