"""Reclaim the harness's own worktree/build footprint (issue #297).

The isolation model leaves durable siblings next to every target checkout: per-lane
Do/Check worktrees (``<name>.pdca-wt[-l<slot>]``, reset-and-reused but never removed),
per-base integration worktrees (``<name>.pdca-integ-<base>``, reused across folds,
never removed), and — after a crash — orphaned overflow trees (``<name>.pdca-wt-ovf-*``,
whose sweeper existed but had no caller) and orphaned publisher copies
(``<name>.pdca-publish-<pid>-*``, the clone the publisher leaf cites, issue #932, left by
a killed driver). Their build dirs (``target/``, ``node_modules``,
…) dominate: a long-running instance accumulated >200 GB and its *gating* gates started
false-redding with ``Disk quota exceeded`` — an environment fault misattributed to the
patch until a human traced it.

``sweep()`` reclaims that footprint at the publish/freeze boundary (the flow calls it
after a run's waves complete, when nothing reuses the trees) and on demand via
``pdca sweep``. What it does per target checkout is set by ``[driver].sweep_worktrees``:

* ``"clean"`` (default) — lane worktrees are kept as warm checkouts but stripped of
  build state (the lane's HEAD detached where it is and checked out again by plumbing,
  then ``git clean -ffdxq``: the bulk of the footprint; what is left is hashed against
  HEAD's tree, #1052);
  integration and overflow trees are removed outright (each fold resets its tree to a
  freshly fetched ref — the base, or the run's pushed tip — so their reuse value is nil),
  and so are orphaned publisher copies (nothing ever reuses one).
* ``"remove"`` — lane worktrees are removed too (Do/``pdca try`` recreate on demand).
* ``"off"`` — the flow never sweeps; ``pdca sweep`` still works (explicit mode).

Best-effort throughout: teardown must never fail a run (the ``overflow_remove``
contract). Only harness-named siblings of target checkouts are touched — never the
primary checkout, never bundle artifacts. Must not run while a flow is mid-Do on the
same lanes (the flow's own call sites run after all lane threads join).
"""

from __future__ import annotations

import contextlib
import glob
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# Only the light layer (#1076): neither `leaves` nor `publish` loads with this module or
# with `target_checkouts`, so the doctor can count the footprint without them.
from . import hold, integ_tree, publisher_confine, targets, worktree
from .config import Config

MODES = ("clean", "remove", "off")


def _git(repo: Path, *args: str) -> int:
    """Run ``git -C repo args`` quietly, through ``worktree._git``: with no hook, no
    fsmonitor and ``repo`` as the work tree (#1029). A lane is the tree a builder wrote, and
    its ``clean`` and checkout would otherwise run what the builder planted under a
    relative ``core.hooksPath`` or ``core.fsmonitor``, as the driver, or clean whatever
    directory a planted ``core.worktree`` names. Returns the exit code (no raise)."""
    return worktree._git(repo, *args)


def target_checkouts(cfg: Config, bundles: list[Path] | None = None) -> list[Path]:
    """Every target checkout the harness may have left siblings next to: all configured
    ``[publisher.checkouts]`` entries plus each bundle's resolved target — which covers
    the sibling-convention fallback, the common setup with NO explicit checkout map
    (#297 review). ``bundles=None`` ⇒ every persisted ``issue_*`` bundle, so the manual
    ``pdca sweep`` and the doctor discover targets without an active flow. Only real
    git checkouts qualify."""
    if bundles is None:
        # Archived completed/ bundles (#171) count too (#297 review round 2): an
        # installation that archived everything still has the worktrees on disk, and
        # they may be the ONLY record of the sibling-convention targets.
        roots = (cfg.bundle_root, cfg.bundle_root / "completed")
        bundles = sorted(d for root in roots if root.exists()
                         for d in root.glob("issue_*") if d.is_dir())
    candidates: dict[Path, None] = {}
    for spec in cfg.repo_checkouts:
        candidates.setdefault(targets._checkout_path(cfg, spec), None)
    for d in bundles:
        try:
            repo_spec, _base, _slug = targets._resolve_target(d)
        except Exception:  # noqa: BLE001 — resolution is best-effort here
            continue
        if repo_spec:
            candidates.setdefault(targets._checkout_path(cfg, repo_spec), None)
    return [p for p in candidates if (p / ".git").exists()]


def _lane_dirs(primary: Path) -> list[Path]:
    """The per-lane Do/Check worktrees for ``primary`` — EXACTLY the names the harness
    creates (``<name>.pdca-wt`` / ``<name>.pdca-wt-l<slot>``), never a loose prefix
    match (#297 review): a sibling like ``<name>.pdca-wt-backup`` is not ours and must
    never be touched, let alone rmtree'd by the removal fallback."""
    exact = re.compile(re.escape(primary.name + worktree.WT_SUFFIX) + r"(-l\d+)?$")
    return sorted(p for p in primary.parent.glob(primary.name + worktree.WT_SUFFIX + "*")
                  if p.is_dir() and exact.fullmatch(p.name))


def _integ_dirs(primary: Path) -> list[Path]:
    """The integration worktrees for ``primary`` (``<name>.pdca-integ-<base>``)."""
    return sorted(p for p in primary.parent.glob(primary.name + integ_tree.INTEG_INFIX + "*")
                  if p.is_dir())


def _publisher_copies(primary: Path) -> tuple[list[Path], int, list[Path]]:
    """The publisher leaf's copies of ``primary``
    (``publisher_confine._publisher_copy``), as (proven orphans, how many a live process
    still holds, those not provably ours).

    A copy is a standalone clone, not a worktree, so registration cannot vouch for it.
    The marker file the harness writes into the copy's directory BEFORE it clones, and
    removes after everything else (``publisher_confine._remove_publisher_copy``), does:
    a driver killed halfway through the clone, or a removal that stopped partway, leaves
    a marked directory. An orphan needs that marker AND a creator pid
    (``<name>.pdca-publish-<pid>-*``) that positively no longer exists: a live pid may be
    another process's publisher session, still citing from it. An EMPTY directory with
    such a pid counts as marked: the driver died between creating it and writing the
    marker (or removed the marker and then could not remove the directory), and removing
    an empty directory loses nothing. A symlink, a name with no pid (or a number no pid
    can be), or a non-empty directory with no marker proves nothing, so it is never
    removed. Files are not trees and are skipped."""
    prefix = primary.name + publisher_confine.PUBLISH_COPY_INFIX
    named = re.compile(re.escape(prefix) + r"([1-9][0-9]{0,9})-.+")
    orphans: list[Path] = []
    unowned: list[Path] = []
    live = 0
    for p in sorted(primary.parent.glob(glob.escape(prefix) + "*")):
        if not (p.is_dir() or p.is_symlink()):
            continue
        m = named.fullmatch(p.name)
        # A pid past a C int is no process's: os.kill would raise OverflowError there.
        if m is None or p.is_symlink() or int(m.group(1)) > 0x7FFFFFFF:
            unowned.append(p)
            continue
        marker = p / publisher_confine.PUBLISH_COPY_MARKER
        try:
            ours = ((marker.is_file() and not marker.is_symlink())
                    or not any(p.iterdir()))
        except OSError:                      # unreadable: nothing proves it is ours
            ours = False
        if not ours:
            unowned.append(p)
        elif worktree._pid_alive(int(m.group(1))):
            live += 1
        else:
            orphans.append(p)
    return orphans, live, unowned


def _registered_worktree(primary: Path, wt: Path) -> bool:
    """True iff ``wt`` is a worktree REGISTERED to ``primary`` (`git worktree list
    --porcelain`). A ``.git`` entry alone proves nothing (#297 review round 2): a
    standalone clone that merely matches our sibling naming has a ``.git`` DIRECTORY,
    fails ``git worktree remove``, and the rmtree fallback would eat an unrelated
    repository. Registration is the authoritative "the harness created this here".

    A SYMLINK on the harness path is rejected outright (#297 review round 5): resolving
    it would compare the TARGET's path — a link aliasing the primary checkout or another
    registered worktree would pass, and the destructive git commands would follow the
    link into a tree the harness must never touch."""
    if wt.is_symlink():
        return False
    proc = subprocess.run(["git", *worktree._NO_HOOKS, "-C", str(primary), "worktree", "list",
                           "--porcelain"], capture_output=True, text=True)
    if proc.returncode != 0:
        return False
    registered = {line[len("worktree "):].strip()
                  for line in proc.stdout.splitlines() if line.startswith("worktree ")}
    try:
        target = str(wt.resolve())
    except OSError:
        return False
    return any(target == str(Path(p).resolve()) for p in registered)


@contextlib.contextmanager
def _lane_busy_guard(wt: Path):
    """The lane lifecycle lock, tried NON-BLOCKING (#297 review round 5); yields
    whether it was acquired. The flow only joins its OWN lane threads — an
    out-of-process Do or `pdca gates` holds the per-lane ``.lock`` for its whole
    critical section (worktree.lane_lock), and cleaning/removing the lane under it
    would reset the checkout mid-command and corrupt that run's result. A busy lane
    is left untouched, in every mode."""
    from . import worktree as wt_mod
    try:
        fh = wt.with_name(wt.name + ".lock").open("w")
    except OSError:
        yield False
        return
    try:
        try:
            wt_mod._lock_file(fh, wait=False)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            with contextlib.suppress(OSError):
                wt_mod._unlock_file(fh)
    finally:
        fh.close()


def _lock_busy(wt: Path) -> bool:
    """Non-mutating contention probe for ``--dry-run`` (#297 review round 9): report
    whether a lifecycle ``.lock`` sidecar is currently held WITHOUT creating or
    truncating it — the dry run promises to touch nothing, and ``open("w")`` would
    create a missing sidecar (or truncate an existing one) in the target workspace.
    A missing sidecar means no holder (every holder creates it on acquire); an
    unopenable one reads as busy — the same conservative answer the real sweep's
    guard would give."""
    from . import worktree as wt_mod
    lockp = wt.with_name(wt.name + ".lock")
    if not lockp.exists():
        return False
    try:
        fh = lockp.open("r+")
    except OSError:
        return True
    try:
        try:
            wt_mod._lock_file(fh, wait=False)
        except OSError:
            return True
        with contextlib.suppress(OSError):
            wt_mod._unlock_file(fh)
        return False
    finally:
        fh.close()


def _held_lane(cfg: Config, wt: Path) -> str:
    """Why the end-of-run sweep of a ``pdca flow`` run leaves lane ``wt`` as it is, for an
    explicit ``pdca sweep`` (#1127): its owner stamp (:func:`worktree.owner_of`, beside the
    lane, outside every bundle) names a bundle that run holds or stopped, or names none it
    can tell while the run holds any. "" otherwise, and outside a flow run: ``pdca sweep``
    itself sweeps it."""
    if not hold.holding():
        return ""
    try:
        owner = worktree.owner_of(wt)
    except Exception:  # noqa: BLE001 — unreadable: it may be a held bundle's
        owner = None
    if not owner or not owner.startswith("issue_") or "/" in owner or os.sep in owner:
        return ("its owner cannot be told, and this run holds a bundle (#1127): left for "
                "`pdca sweep`")
    if hold.held(cfg.bundle_root / owner) is None:
        return ""
    return (f"it holds the build of {owner}, which this run holds or stopped (#1127): left "
            f"for `pdca sweep`, once {owner} is checked by hand")


def _remove_tree(primary: Path, wt: Path) -> bool:
    """``git worktree remove`` with the rmtree + prune fallback (the drift.py pattern),
    plus the owner sidecar. Refuses (False) anything not REGISTERED as a worktree of
    ``primary`` — whatever it is (a plain dir, a standalone clone that matches our
    naming), the harness did not create it and the rmtree fallback must never eat it
    (#297 review). Best-effort otherwise."""
    if not _registered_worktree(primary, wt):
        return False
    if _git(primary, "worktree", "remove", "--force", str(wt)) != 0:
        shutil.rmtree(wt, ignore_errors=True)
        _git(primary, "worktree", "prune")
    worktree._owner_file(wt).unlink(missing_ok=True)
    # A lane's launch record goes with the lane it describes (#1052) — once it is gone: a
    # removal that left part of the lane keeps it, so no later Do takes a branch the lane
    # names for one it held.
    if not os.path.lexists(wt):
        with contextlib.suppress(OSError):
            worktree.settle_launch(wt)
    return True


def sweep(cfg: Config, bundles: list[Path] | None = None, *,
          mode: str | None = None, dry_run: bool = False) -> list[str]:
    """Reclaim harness worktree/build footprint; return human-readable report lines.

    ``bundles=None`` discovers targets from every persisted ``issue_*`` bundle (the
    manual command / sibling-convention setups, #297 review); the flow passes its
    run's bundles. ``mode`` overrides ``cfg.sweep_worktrees`` (the CLI passes it
    explicitly, so the manual command works even under ``"off"``). ``dry_run``
    reports without touching. Never raises: a failing target is reported and skipped
    (teardown must not fail a run); sizes are deliberately not computed (no ``du``
    over a 200 GB tree).
    """
    mode = mode or cfg.sweep_worktrees
    if mode not in MODES:  # defensive: config.load already normalizes
        mode = "clean"
    if mode == "off":
        return []
    lines: list[str] = []
    verb = "would " if dry_run else ""
    for primary in target_checkouts(cfg, bundles):
        try:
            # Overflow trees: reclaim only PROVEN orphans (creator pid gone, #297
            # review) — a live pid may be another process's in-flight gate read, and
            # deleting its working directory mid-command invalidates that gate. And
            # only REGISTERED worktrees (#297 review round 4): overflow_remove's
            # rmtree fallback would otherwise eat an unrelated dir that merely
            # matches the `…-ovf-<pid>-*` pattern — the same guard lanes/integs get.
            candidates = worktree.orphan_overflow_dirs(primary)
            orphans = [o for o in candidates if _registered_worktree(primary, o)]
            for unowned in (o for o in candidates if o not in orphans):
                lines.append(f"sweep: left {unowned.name} (not a worktree registered "
                             f"to {primary.name} — not ours to remove)")
            live = len(worktree._overflow_dirs(primary)) - len(candidates)
            if orphans:
                lines.append(f"sweep: {verb}remove {len(orphans)} orphaned overflow "
                             f"tree(s) next to {primary.name}")
            if live:
                lines.append(f"sweep: left {live} overflow tree(s) next to "
                             f"{primary.name} (owner process still alive)")
            if not dry_run:
                for ovf in orphans:
                    worktree.overflow_remove(primary, ovf)
            # Publisher copies (#932): the run that made one removes it, but a driver
            # killed while it built the copy or while its leaf ran (SIGKILL, a closed
            # terminal) runs no cleanup, and one whose removal stopped partway leaves the
            # rest. In clean and remove mode alike a proven orphan goes; nothing reuses a
            # copy.
            copies, live_copies, unowned_copies = _publisher_copies(primary)
            for unowned in unowned_copies:
                lines.append(f"sweep: left {unowned.name} (not a marked publisher copy — "
                             "not ours to remove)")
            if copies:
                lines.append(f"sweep: {verb}remove {len(copies)} orphaned publisher "
                             f"copy tree(s) next to {primary.name}")
            if live_copies:
                lines.append(f"sweep: left {live_copies} publisher copy tree(s) next to "
                             f"{primary.name} (owner process still alive)")
            if not dry_run:
                for copy in copies:
                    # The marker goes last, so whatever a removal that stops partway
                    # leaves, the next sweep can still prove ours.
                    left = publisher_confine._remove_publisher_copy(copy)
                    if left:
                        lines.append(f"sweep: could not remove all of {copy.name} "
                                     f"({left}); the next sweep tries again")
            for integ in _integ_dirs(primary):
                if not _registered_worktree(primary, integ):
                    lines.append(f"sweep: left {integ.name} (not a worktree registered "
                                 f"to {primary.name} — not ours to remove)")
                    continue
                # The integ lifecycle guard, non-blocking (#297 review round 6): the
                # flow only joins its OWN lane threads, so another process may be
                # mid-fold or mid-re-gate in this tree (integrate.fold /
                # gates.run_integration hold integ_lock for their critical section) —
                # removing it under them fails that run or invalidates its re-gate.
                # Dry-run probes WITHOUT opening the sidecar for write (#297 review
                # round 9): "reports without touching" must not create lock files.
                if dry_run:
                    lines.append(f"sweep: left {integ.name} (busy — another flow "
                                 "holds its integration lock)" if _lock_busy(integ)
                                 else f"sweep: would remove integration tree {integ.name}")
                    continue
                with integ_tree.integ_lock(integ, wait=False) as held:
                    if not held:
                        lines.append(f"sweep: left {integ.name} (busy — another flow "
                                     "holds its integration lock)")
                        continue
                    lines.append(f"sweep: remove integration tree {integ.name}")
                    _remove_tree(primary, integ)
            for lane_wt in _lane_dirs(primary):
                # The registration guard applies to CLEAN too (#297 review round 3):
                # `clean` + checking HEAD out again are as destructive as removal, and an
                # unrelated clone/symlink squatting on the exact lane path must never
                # have its work stripped by them.
                if not _registered_worktree(primary, lane_wt):
                    lines.append(f"sweep: left {lane_wt.name} (not a worktree "
                                 f"registered to {primary.name} — not ours to touch)")
                    continue
                # A lane a held bundle's build is in stays as the run found it (#1127).
                if held := _held_lane(cfg, lane_wt):
                    lines.append(f"sweep: left {lane_wt.name} ({held})")
                    continue
                # Dry-run probes contention without opening the sidecar for write
                # (#297 review round 9) — see the integ loop above.
                if dry_run:
                    if _lock_busy(lane_wt):
                        lines.append(f"sweep: left {lane_wt.name} (busy — another "
                                     "Do/gate run holds its lane lock)")
                    elif mode == "remove":
                        lines.append(f"sweep: would remove lane worktree {lane_wt.name}")
                    else:
                        lines.append(f"sweep: would clean lane worktree {lane_wt.name} "
                                     "(build artifacts dropped, checkout kept)")
                    continue
                with _lane_busy_guard(lane_wt) as held:
                    if not held:
                        lines.append(f"sweep: left {lane_wt.name} (busy — another "
                                     "Do/gate run holds its lane lock)")
                        continue
                    if mode == "remove":
                        lines.append(f"sweep: remove lane worktree {lane_wt.name}")
                        _remove_tree(primary, lane_wt)
                    else:
                        lines.append(f"sweep: clean lane worktree {lane_wt.name} "
                                     "(build artifacts dropped, checkout kept)")
                        # HEAD is detached where it is and checked out again by
                        # plumbing, from no index, as every driver reset in a lane is
                        # (#1052): `reset --hard` would read the lane's index and sparse
                        # patterns, which a builder writes, and write the old HEAD
                        # through an ORIG_HEAD it pointed at a branch, moving that
                        # branch; and a HEAD left naming a branch would have a later
                        # porcelain git, or a put-back, take that branch up. A lane whose
                        # `.git` or `commondir` leads to another repository gets no git
                        # at all. It moves no ref. Then `clean -ffdxq` (``-ff``: a single
                        # -f preserves untracked NESTED REPOSITORIES, git-clean(1) —
                        # vendor checkouts would survive every sweep and keep the disk,
                        # #297 review r5), and what is left is hashed against HEAD's tree:
                        # a builder writes the object store the checkout read. A lane
                        # that does not match is named, with what to do; so is one the
                        # checkout or the clean left part-way, which is not "as is".
                        changed, why = worktree.sweep_lane(lane_wt)
                        if why:
                            lines.append(f"sweep: {lane_wt.name}: {why}"
                                         + ("" if changed else " (left as is)"))
                        if changed:
                            # The checkout stripped the bundle's patch — wholly, or
                            # part-way when it failed — so the owner stamp no longer
                            # describes the tree's CONTENT: a later gate read trusting
                            # it would false-green against the unpatched base (#297
                            # review round 2), and it would steer that read to an
                            # overflow tree as if the lane still held a build (#1052).
                            worktree._owner_file(lane_wt).unlink(missing_ok=True)
            if not dry_run:
                _git(primary, "worktree", "prune")
        except Exception as exc:  # noqa: BLE001 — teardown must never fail a run
            lines.append(f"sweep: {primary.name}: {type(exc).__name__}: {exc} (skipped)")
    return lines
