"""Per-cycle git worktree isolation for Do/Check (issue #94).

A cycle's Do (builder edits the target in place) and Check (gates run against the
working tree) otherwise mutate the host's **primary checkout**, leaving it dirty and
colliding with any human work there. Instead, the harness runs Do/Check in a
dedicated git **worktree** off the target's base branch, so the primary checkout is
never touched. The worktree path is exposed to the builder and gate commands as
``$PDCA_WORKTREE``.

On by default (``[driver].worktree``). A target that is missing or not a git checkout
gets no worktree (returns ``None``): Do then edits the target checkout in place, never the
harness instance, and refuses a target it cannot edit there (#1029). A git checkout whose
base can't be resolved raises (#235); one whose lane cannot be reset or added returns
``None`` too, and Do refuses it rather than edit the primary checkout. The worktree is
**reset and reused** per cycle (reset to the base before each Do), keyed by lane slot so
concurrent lanes get private worktrees (never ``cp`` a worktree — its ``.git`` is an
absolute pointer; each is created in place by ``git worktree add``).

The lane is a warm *checkout* cache, never a trusted *content* cache: a gating read
(:func:`for_gate`) always reconstructs ``base + patch.diff`` rather than trust what Do
left behind, and fails closed on any mismatch (issue #296).

Nor is the lane's git state trusted (#1052). A builder writes its lane: the tree, the lane's
own git dir (``HEAD``, ``index``, ``ORIG_HEAD``, a rebase or merge under way,
``info/sparse-checkout``, ``logs/``, its ``commondir`` and ``gitdir``), the lane's ``.git``
file, and the object store every lane shares. So every git the driver runs in a lane is
plumbing on state it checked: the lane's ``.git`` must lead to its own git dir and back
(:func:`_lane_git_dir`); a reset, the sweep and a put-back detach ``HEAD`` first
(:func:`detach_at`), then check the tree out from no index or in-progress state the
builder wrote (:func:`_checkout`); a tree a gate, ``pdca try``, a publish or the sweep reads
is hashed against its commit, tree objects and files alike (:func:`_not_base`); and
``patch.diff`` goes on reading no object from that store (:func:`_apply`).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import itertools
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from . import lane
from .config import Config

# Cross-platform advisory file lock (#296 review round 2, same rationale as act.py):
# ``fcntl`` is Unix-only and cli.py imports this module at load time, so a hard import
# would break every installed command on Windows (scripts/install.ps1 is a supported
# bootstrap). ``msvcrt.locking`` is the Windows equivalent; LK_NBLCK raises at once
# when contended, matching flock's LOCK_NB.
if os.name == "nt":  # pragma: no cover — exercised only on Windows
    import msvcrt

    def _lock_file(fh, *, wait: bool) -> None:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)

    def _unlock_file(fh) -> None:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock_file(fh, *, wait: bool) -> None:
        fcntl.flock(fh, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))

    def _unlock_file(fh) -> None:
        fcntl.flock(fh, fcntl.LOCK_UN)


class WorktreeError(Exception):
    """Isolation was requested against a real git checkout but its base can't be
    materialized (issue #235). Raised instead of silently falling back to in-place, which
    would run Do/Check in the operator's primary checkout and violate never-mutate. The
    driver aborts the beat; the operator fixes the brief's base (or fetches it) and retries.
    """


#: What every git :func:`_git` runs is told (#1029): run no hook and no fsmonitor command.
#: A relative ``core.hooksPath`` (husky's ``.husky/_``) or ``core.fsmonitor`` resolves in the
#: worktree git runs in, and a lane worktree is the tree a builder writes: a reset there
#: would run the ``post-index-change`` it planted, with the driver's rights and outside
#: any sandbox. A lane shares the primary checkout's common dir and config, so the primary is
#: told the same (``fetch``, ``worktree add``): an exemption for it would reopen the channel.
#: Nothing this does needs a hook — it fetches, resets, cleans, applies a patch and adds or
#: removes worktrees, and the sweep (``sweep._git``) cleans and resets lanes through it. Git
#: LFS content still arrives (its smudge is ``filter.lfs.*``, no hook); only LFS's
#: ``post-checkout`` read-only bit on lockable files is lost. ``/dev/null`` holds no hook and
#: no one can make one; an EMPTY ``core.fsmonitor`` is "off" to every git (2.36+ reads it as
#: boolean false; older git takes it as "no hook"), where ``false`` would make an older git
#: run a command named ``false``. A command set in the repository's config itself (a
#: ``filter.<driver>.smudge``, a ``core.sshCommand``) is not stopped here: docs/04-do.md
#: lists that residual.
_NO_HOOKS = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=")


def _worktree_verb(args: tuple[str, ...]) -> str:
    """``add`` / ``remove`` / ``prune`` / … when ``args`` is a ``git worktree`` command, past
    any leading ``-c key=value``; else ``""``."""
    while args[:1] == ("-c",):
        args = args[2:]
    return args[1] if len(args) > 1 and args[0] == "worktree" else ""


class _RegistryBusy(Exception):
    """:func:`_registry_lock` could not be had: its sidecar would not open or lock."""


@contextlib.contextmanager
def _registry_lock(primary: Path):
    """Hold ``primary``'s list of worktrees while one is added, removed or pruned (#1218).

    ``git worktree add`` takes no lock of its own. It makes ``.git/worktrees/<name>/`` file by
    file and reads every other entry there, and it dies (``failed to read …/commondir``) on
    one another ``add`` has only half written. So two lanes that made their worktrees at the
    same moment could each lose, and the Do was refused. The lock is a ``flock`` on a sidecar
    beside the checkout, so it holds between threads and between processes.

    Held for one git command and taken last: a lane's own lock (:func:`lane_lock`) is taken
    before it, never under it. Raises :class:`_RegistryBusy` when the sidecar cannot be
    opened or locked.
    """
    real = Path(os.path.realpath(primary))
    sidecar = real.with_name(real.name + WT_SUFFIX + "-registry.lock")
    try:
        fh = sidecar.open("w")
    except OSError as exc:
        raise _RegistryBusy(f"cannot open {sidecar} ({exc})") from exc
    with fh:
        while True:
            try:
                _lock_file(fh, wait=True)
                break
            except OSError as exc:
                if exc.errno != errno.EDEADLK:  # Windows gives up after 10 s: wait again
                    raise _RegistryBusy(f"cannot lock {sidecar} ({exc})") from exc
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                _unlock_file(fh)


def _git(repo: Path, *args: str) -> int:
    """Run ``git -C repo args`` with no hook and no fsmonitor (:data:`_NO_HOOKS`), quietly;
    return the exit code (no raise).

    Git is also told that ``repo`` is the work tree (``--work-tree``, #1029). A
    ``core.worktree`` in the shared ``<common>/config`` (with ``extensions.worktreeConfig``
    on) or in a worktree's ``config.worktree`` would otherwise send git elsewhere: a lane's
    checkout (``read-tree -u``) / ``clean -ffdxq`` would then wipe whatever directory a
    builder named there, no hook involved. ``--work-tree`` overrides any ``core.worktree``.
    Every caller hands in the top of a checkout (a lane, an overflow or pinned tree, the
    primary), so for the primary's ``fetch`` and ``worktree add`` it names the tree they
    already run in."""
    return _git_out(repo, *args)[0]


def _git_out(repo: Path, *args: str, stdin: bytes | None = None, objects: str | None = None,
             index: str | None = None) -> tuple[int, bytes]:
    """The git :func:`_git` runs, with what it wrote to its standard output, as bytes.
    ``objects``: an object directory of the driver's own, which git reads and writes objects
    in instead of the store every lane shares, with no alternate and no fetch of an object it
    lacks (#1052). ``index``: an index file of the driver's own, read and written in place of
    the work tree's.

    A command that changes ``repo``'s list of worktrees runs under :func:`_registry_lock`.
    When that lock cannot be had, an ``add`` is not run (exit code 1). A ``remove`` or
    ``prune`` runs without it: its callers answer a failure by deleting the tree themselves,
    which would leave git's entry for it behind. A failed ``worktree add`` has
    git's own words printed, since its callers only say that it failed (#1218)."""
    env = None if objects is None and index is None else dict(os.environ)
    if objects is not None:
        env.pop("GIT_ALTERNATE_OBJECT_DIRECTORIES", None)
        env.update(GIT_OBJECT_DIRECTORY=objects, GIT_NO_LAZY_FETCH="1")
    if index is not None:
        env["GIT_INDEX_FILE"] = index
    verb = _worktree_verb(args)
    with contextlib.ExitStack() as held:
        if verb in ("add", "remove", "prune"):
            try:
                held.enter_context(_registry_lock(repo))
            except _RegistryBusy as exc:
                print(f"worktree: {exc}; `git worktree {verb}` "
                      f"{'was not run' if verb == 'add' else 'runs without it'}",
                      file=sys.stderr)
                if verb == "add":
                    return 1, b""
        run = subprocess.run(["git", *_NO_HOOKS, "-C", str(repo), "--work-tree",
                              os.path.abspath(repo), *args], input=stdin,
                             capture_output=True, env=env)
    if verb == "add" and run.returncode != 0:
        said = " ".join(run.stderr.decode("utf-8", "replace").split())
        print(f"worktree: `git worktree add` exited {run.returncode}: {said[-500:]}",
              file=sys.stderr)
    return run.returncode, run.stdout


def _commit_id(repo: Path, ref: str) -> str | None:
    """The id of the commit ``ref`` names in ``repo`` (peeled), or None."""
    rc, out = _git_out(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    oid = out.decode("ascii", "replace").strip()
    return oid if rc == 0 and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid) else None


#: The most the driver reads of a lane's ``.git``, ``commondir`` or ``gitdir``: git writes one
#: path on one line there.
_LINK_MAX = 4096


def _small_file(p, cap: int = _LINK_MAX, at: int | None = None) -> bytes | str | None:
    """What ``p`` reads as: its bytes, ``None`` when absent, or ``"?"`` when it is no regular
    file (git follows a link; nothing git writes there is one), is larger than ``cap``, or
    cannot be read. From ONE descriptor opened without following a link, read no further
    than ``cap``, and without waiting for a writer, so a FIFO there does not hold the driver.
    A host with no ``O_NOFOLLOW`` (Windows) gets the same guarantee another way: the path is
    looked at first without following a link, and the descriptor must then be that same
    regular file, so a link put there in between reads ``"?"`` too. The one reader of what a
    builder may have written on the way git finds a repository: #1029's checks
    (``leaves._link_state``) and the lane's own (:func:`_lane_git_paths`, #1052). ``at``: the
    directory ``p`` is in, held open (``do_safety._open_dir``, #1129): the file of that name in
    it is read, whatever stands at its path by now. Never raises."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    name, where = (p, {}) if at is None else (os.path.basename(p), {"dir_fd": at})
    try:
        seen = None if nofollow else os.lstat(name, **where)
        if seen is not None and not stat.S_ISREG(seen.st_mode):
            return "?"
        fd = os.open(name, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0), **where)
    except FileNotFoundError:
        return None
    except Exception:  # noqa: BLE001 — a link (ELOOP), a NUL in a path: not git's file
        return "?"
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_size > cap
                or (seen is not None
                    and (st.st_dev, st.st_ino) != (seen.st_dev, seen.st_ino))):
            return "?"
        data = os.read(fd, cap + 1)
        return data if len(data) <= cap else "?"
    except Exception:  # noqa: BLE001 — never raises
        return "?"
    finally:
        os.close(fd)


def _line(p: str) -> bytes | None:
    """The line regular file ``p`` holds (:func:`_small_file`), its line end taken off as git
    takes it off; None for anything else."""
    data = _small_file(p)
    return data.rstrip(b"\r\n") if isinstance(data, bytes) else None


def _lane_git_paths(wt: Path, *, common: str | os.PathLike | None = None
                    ) -> tuple[str, str] | None:
    """``(git dir, common dir)`` of lane ``wt`` as the files alone say it, no git run in the
    lane (#1052); None unless the lane's ``.git`` leads into ``worktrees/`` of the git dir of
    the checkout the lane was made beside (:func:`_wt_dir`; asked of that checkout, never of
    the lane), that git dir's ``commondir`` leads back to it, and its ``gitdir`` names this
    lane's ``.git``. Both are real paths: a link on the way leads elsewhere, and fails.
    ``common``: that checkout's common dir as the caller recorded it and has checked it
    since, so no git runs in the checkout either — a builder may have put another directory
    or a link in its place (``leaves._lane_head_kept``, #1089)."""
    name, suffix, slot = wt.name.rpartition(WT_SUFFIX)
    if not (name and suffix and re.fullmatch(r"(-l[0-9]+)?", slot)):
        return None
    primary = wt.parent / name
    try:
        if common is not None:
            common = os.path.realpath(common)
        else:
            rc, top = _git_out(primary, "rev-parse", "--git-common-dir")
            if rc != 0 or not top.strip():
                return None
            common = os.path.realpath(os.path.join(primary, os.fsdecode(top.strip())))
        dotgit = _line(os.path.join(wt, ".git"))
        if dotgit is None or not dotgit.startswith(b"gitdir: "):
            return None
        gitdir = os.path.realpath(os.path.join(wt, os.fsdecode(dotgit[len(b"gitdir: "):])))
        commondir = _line(os.path.join(gitdir, "commondir"))
        back = _line(os.path.join(gitdir, "gitdir"))
        if (os.path.dirname(gitdir) != os.path.join(common, "worktrees")
                or commondir is None or back is None
                or os.path.realpath(os.path.join(gitdir, os.fsdecode(commondir))) != common
                or os.path.realpath(os.path.join(gitdir, os.fsdecode(back.strip())))
                != os.path.realpath(os.path.join(wt, ".git"))):
            return None
        return gitdir, common
    except (OSError, ValueError):
        return None


def _lane_settings_ok(gitdir: str) -> bool:
    """Whether the ``config.worktree`` in a lane's git dir ``gitdir`` sets nothing beyond the
    keys ``git sparse-checkout`` writes (#1052; #1029's parser, ``leaves._settings``). With
    ``extensions.worktreeConfig`` on, git applies that file to every git run in the lane, and
    a builder writes it: a ``filter.<driver>.smudge``, or a ``core.attributesFile`` naming a
    file of its own, has the driver's next reset, gate read or sweep run what it names as the
    driver, outside every sandbox. #1029 puts the file back once the builder stops, but a
    driver killed while the builder ran does not, so it is read here, before any git runs in
    the lane. Any other setting fails, whoever wrote it — what ``git worktree add`` copied
    there from the main checkout's own ``config.worktree`` included, for the driver cannot
    tell the two apart. A file that cannot be read as plain settings, or over the cap,
    fails."""
    from . import leaves  # lazy: leaves imports worktree (as `_target` imports publish)
    return leaves._settings(_small_file(os.path.join(gitdir, "config.worktree"),
                                        leaves._CONFIG_READ_MAX)) == ()


def _added_refused(wt: Path) -> str:
    """Why the driver runs no git in lane ``wt``, which ``git worktree add`` has just made, or
    ``""`` when :func:`_lane_git_dir` accepts it (#1052). Git copies the main checkout's own
    ``config.worktree`` into every worktree it adds, so a setting there beyond sparse
    checkout's own keys (a ``user.name``, say) is in the new lane's, and refuses it as one a
    builder wrote there would (:func:`_lane_settings_ok`): this names that file, and where the
    setting came from."""
    if _lane_git_dir(wt) is not None:
        return ""
    found = _lane_git_paths(wt)
    if found is not None and not _lane_settings_ok(found[0]):
        return (f"its git dir's `config.worktree` ({os.path.join(found[0], 'config.worktree')}), "
                "which `git worktree add` copies from the main checkout's own, sets more than "
                "sparse checkout's own keys, and the driver runs no git in such a lane. Take "
                "those settings out of the main checkout's `config.worktree` (`git config "
                "--worktree --list` there lists them), then remove the lane (`git worktree "
                "remove --force <lane>`, from the main checkout)")
    return ("its `.git` and its git dir do not lead to each other, or git cannot read its "
            "HEAD; remove the lane (`git worktree remove --force <lane>`, from the main "
            "checkout)")


def _lane_git_dir(wt: Path, *, common: str | os.PathLike | None = None) -> str | None:
    """Lane ``wt``'s own git dir, or None unless its files lead there and back
    (:func:`_lane_git_paths`, handed ``common``), its ``HEAD`` is a regular file, a
    ``reftable`` there is a directory, its ``config.worktree`` sets nothing beyond sparse
    checkout's own keys (:func:`_lane_settings_ok`), and git, asked only then, finds the same
    git dir and common dir (#1052).

    A builder writes the lane's ``.git`` and its git dir, and may make a repository wherever
    it writes. Git sent there would run what that repository's config names (a
    ``filter.<driver>.smudge`` as files are checked out) as the driver, outside every sandbox;
    sent to the main checkout's git dir or another lane's, it would write that ``HEAD`` and
    index. The lane's own ``config.worktree`` can name such a filter too. Every git opens
    ``HEAD`` to tell a git dir is one, and waits for ever on a FIFO there. Where refs lie in
    a reftable, the lane's own refs — its ``HEAD`` among them — are what its ``reftable/``
    holds, and git reads and writes them wherever that leads: a link there to the main
    checkout's ``reftable/`` has the lane read that checkout's ``HEAD`` and an ``update-ref``
    in the lane write it. So the driver looks at those files itself first, running no git in
    the lane."""
    found = _lane_git_paths(wt, common=common)
    if found is None:
        return None
    gitdir, common = found
    try:
        if not stat.S_ISREG(os.lstat(os.path.join(gitdir, "HEAD")).st_mode):
            return None
        reftable = os.path.join(gitdir, "reftable")
        if os.path.lexists(reftable) and not stat.S_ISDIR(os.lstat(reftable).st_mode):
            return None
        if not _lane_settings_ok(gitdir):
            return None
        rc, out = _git_out(wt, "rev-parse", "--absolute-git-dir", "--git-common-dir")
        seen = [os.fsdecode(line) for line in out.splitlines()]
        if (rc != 0 or len(seen) != 2 or os.path.realpath(seen[0]) != gitdir
                or os.path.realpath(os.path.join(wt, seen[1])) != common):
            return None
        return gitdir
    except (OSError, ValueError):
        return None


def _clear_head_log(gitdir: str) -> bool:
    """Take out what a builder put at lane git dir ``gitdir``'s ``logs`` in place of a
    directory, or at ``logs/HEAD`` in place of a file of its own: a link, a FIFO, a second
    name of another file (#1052). Git appends a line there each time it writes HEAD, through a
    link or a hard link — making or growing a file wherever it leads, outside every sandbox —
    and onto a FIFO it waits for ever. The entry itself goes, never what it leads to; git
    makes the log again. True when nothing else is left there; False when it could not be
    taken out (a directory at ``logs/HEAD``)."""
    logs = os.path.join(gitdir, "logs")
    try:
        for path, kind in ((logs, stat.S_ISDIR), (os.path.join(logs, "HEAD"), stat.S_ISREG)):
            try:
                st = os.lstat(path)
                if kind(st.st_mode) and (kind is stat.S_ISDIR or st.st_nlink == 1):
                    continue
            except FileNotFoundError:
                return True
            os.unlink(path)
            return True
    except OSError:
        return False
    return True


def detach_at(wt: Path, base: str, *, gitdir: str | None = None,
              common: str | os.PathLike | None = None) -> bool:
    """Point lane ``wt``'s HEAD straight at the commit ``base`` names, whatever HEAD names now:
    ``update-ref --no-deref`` writes HEAD itself and moves no ref (#1052), and logs it in the
    lane's own ``logs/HEAD`` alone (:func:`_clear_head_log`). ``gitdir``: the lane's git dir,
    when the caller has just checked it (:func:`_lane_git_dir`); ``common``: as
    :func:`_lane_git_paths` takes it. True when done."""
    gitdir = gitdir or _lane_git_dir(wt, common=common)
    return (gitdir is not None and _clear_head_log(gitdir)
            and _git(wt, "update-ref", "--no-deref", "HEAD", base) == 0)


#: Given to the git that adds a worktree for the driver (#1052); a lane's reset is told so by
#: :func:`_checkout`: every file of the commit is checked out, whatever sparse checkout the
#: repository is set to. A lane's patterns (``info/sparse-checkout``) lie in its own git dir,
#: which a builder writes, so a file they leave out may be one a builder left out, and no
#: check of the files there could tell the two apart.
_FULL = ("-c", "core.sparseCheckout=false")

#: What a lane's own git dir holds of an operation under way — a reset, merge, rebase or
#: ``git am``, cherry-pick, revert, bisect or notes merge — files and directories alike, which
#: porcelain git reads and acts on (#1052). A builder writes that git dir. An ``ORIG_HEAD``
#: naming a branch (``ref: refs/heads/main``) has the next ``git reset`` move that branch to
#: the lane's HEAD; a ``MERGE_AUTOSTASH`` naming a commit has the next ``reset`` or
#: ``checkout`` store it as a stash entry; a ``rebase-merge/`` whose ``head-name`` names
#: ``main`` has the ``git rebase --abort`` that ``git status`` then suggests move ``main`` to
#: the ``orig-head`` the builder wrote; a ``BISECT_START`` naming a branch has ``git bisect
#: reset`` put the lane on it. So the driver runs no porcelain git in a lane, and
#: :func:`_checkout` removes them all, for whoever runs git there next.
_LANE_STATE = ("ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "MERGE_MSG", "MERGE_MODE", "MERGE_RR",
               "MERGE_AUTOSTASH", "AUTO_MERGE", "CHERRY_PICK_HEAD", "REVERT_HEAD",
               "REBASE_HEAD", "SQUASH_MSG", "rebase-merge", "rebase-apply", "sequencer",
               "BISECT_START", "BISECT_LOG", "BISECT_NAMES", "BISECT_TERMS",
               "BISECT_EXPECTED_REV", "BISECT_ANCESTORS_OK", "BISECT_RUN", "BISECT_HEAD",
               "BISECT_FIRST_PARENT", "NOTES_MERGE_PARTIAL", "NOTES_MERGE_REF",
               "NOTES_MERGE_WORKTREE")

#: Of :data:`_LANE_STATE`, the names git keeps as refs (#1052). Where a repository's refs lie
#: in a reftable (``--ref-format=reftable``) they are not files: they live in the lane's own
#: ``reftable/``, so taking out a file of that name removes nothing, and an ``ORIG_HEAD`` there
#: naming ``main`` has a person's next ``git reset`` move ``main``. So :func:`_checkout` also
#: deletes each one as a ref (``update-ref --no-deref``: the name itself, never a branch it
#: names), which works with either ref store. ``FETCH_HEAD`` and ``MERGE_HEAD`` are files with
#: either store; git refuses to write them as refs.
_LANE_REFS = ("ORIG_HEAD", "MERGE_AUTOSTASH", "AUTO_MERGE", "CHERRY_PICK_HEAD", "REVERT_HEAD",
              "REBASE_HEAD", "BISECT_HEAD", "BISECT_EXPECTED_REV", "NOTES_MERGE_PARTIAL",
              "NOTES_MERGE_REF")


def _take_out(path: str) -> None:
    """Remove ``path``: a directory with all it holds, anything else (a link, a FIFO, a file)
    as the entry itself, never what it leads to. Absent is done; raises ``OSError`` when it
    could not be removed (``shutil.rmtree`` refuses a link put there meanwhile)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _tree_paths(wt: Path, rev: str) -> set[bytes] | None:
    """Every path the tree of commit ``rev`` holds, as ``ls-tree`` lists it in ``wt``; None
    when git cannot list it."""
    rc, out = _git_out(wt, "ls-tree", "-r", "-z", "--full-tree", "--name-only", rev)
    return set(filter(None, out.split(b"\0"))) if rc == 0 else None


def _head_paths(wt: Path) -> set[bytes] | None:
    """The paths of the tree lane ``wt``'s HEAD commit holds, read before a reset or a put-back
    moves HEAD (#1052): what the new tree lacks of them goes, as ``reset --hard`` took out a
    tracked file the new tree lacks. Read from that commit's tree, never from the lane's
    index, which a builder writes: an index that leaves a file out keeps none. Empty when
    HEAD names no commit; None when it names one whose tree git cannot list."""
    head = _commit_id(wt, "HEAD")
    return set() if head is None else _tree_paths(wt, head)


def _remove_gone(wt: Path, had: set[bytes], now: set[bytes]) -> bool:
    """Remove from lane ``wt`` each file the previous HEAD's tree ``had`` and the tree just
    checked out (``now``) lacks, ignored or not (#1052). Nothing is removed through a link or
    outside the lane: a path with a directory on it that is a link, or that is a directory
    itself, or that names ``..`` or ``.git``, is left; so is one that is the very file a path
    of ``now`` names (a name that differs only by letter case, on a file system that ignores
    case). False when a file could not be removed."""
    folded: dict[bytes, list[bytes]] = {}
    for path in now:
        folded.setdefault(path.lower(), []).append(path)
    for path in sorted(had - now):
        parts = path.split(b"/")
        if any(p in (b"", b".", b"..") or p.lower() == b".git" for p in parts):
            continue
        at = Path(wt)
        try:
            for part in parts[:-1]:
                at = at / os.fsdecode(part)
                if not stat.S_ISDIR(os.lstat(at).st_mode):
                    break
            else:
                at = at / os.fsdecode(parts[-1])
                st = os.lstat(at)
                if stat.S_ISDIR(st.st_mode) or any(
                        os.path.lexists(wt / os.fsdecode(kept))
                        and os.path.samestat(st, os.lstat(wt / os.fsdecode(kept)))
                        for kept in folded.get(path.lower(), ())):
                    continue
                os.unlink(at)
        except FileNotFoundError:
            continue
        except OSError:
            return False
    return True


def _checkout(wt: Path, oid: str, had: set[bytes] | None = None, *, gitdir: str) -> bool:
    """Make lane ``wt``'s index and files the tree of commit ``oid`` (a full id), every file of
    it, writing no ref (#1052); True when done. ``gitdir``: the lane's own git dir, just
    checked (:func:`_lane_git_dir`). A builder writes that git dir, so the lane's index is
    removed first, and with it any skip-worktree flag, stat data or link to another file the
    builder put there: git writes a new index through a link at ``index``, into the bundle or
    over another lane's index. What :data:`_LANE_STATE` names goes too: as files, and those of
    them git keeps as refs as refs as well (:data:`_LANE_REFS`), in one transaction that must
    succeed. Then plumbing alone (``read-tree --reset -u``, sparse checkout off, its patterns
    unread) checks the tree out. ``had``: the paths of the tree checked out before
    (:func:`_head_paths`); each one ``oid`` lacks is removed (:func:`_remove_gone`). Any other
    file the old index tracked and ``oid`` lacks is left untracked, for the caller's
    ``clean``."""
    try:
        for name in ("index", *_LANE_STATE):
            _take_out(os.path.join(gitdir, name))
    except OSError:
        return False
    if _git_out(wt, "update-ref", "--no-deref", "--stdin",
                stdin=b"".join(b"delete %s\n" % name.encode() for name in _LANE_REFS))[0] != 0:
        return False
    if _git(wt, "read-tree", "--reset", "-u", "--no-sparse-checkout", oid) != 0:
        return False
    if not had:
        return True
    now = _tree_paths(wt, oid)
    return now is not None and _remove_gone(wt, had, now)


def _reset(wt: Path, base: str, *clean: str, record: dict | None = None) -> bool:
    """Reset lane ``wt`` to the commit ``base`` (a full id) and clean it (``clean`` its flags),
    HEAD detached there first (#1052). A builder writes its lane's own git dir, HEAD included.
    Had it pointed HEAD at ``main``, another lane's branch or a new name, ``reset --hard``
    would move or make that branch, outside every sandbox. Detached first (:func:`detach_at`)
    and checked out by :func:`_checkout`, the reset writes no ref but the lane's HEAD, through
    no link the builder left there, and removes what the previous HEAD's tree held and
    ``base`` lacks (:func:`_head_paths`). A lane whose HEAD cannot be detached is left as it
    was: nothing is checked out before HEAD is. ``record``, when given, gets ``base`` as
    ``record["base"]`` the moment HEAD is detached there, and not before: from then on the
    lane is no longer as it was found."""
    gitdir = _lane_git_dir(wt)
    if gitdir is None:
        return False
    had = _head_paths(wt)
    if had is None or not detach_at(wt, base, gitdir=gitdir):
        return False
    if record is not None:
        record["base"] = base
    return _checkout(wt, base, had, gitdir=gitdir) and _git(wt, "clean", *clean) == 0


def _apply(tree: Path, patch: Path) -> int:
    """``git apply`` of ``patch`` in ``tree``, reading no object from the store every lane
    shares (#1052); its exit code. A builder writes that store. A ``GIT binary patch`` hunk
    with a full ``index`` line has ``git apply`` take the postimage from the store, unhashed,
    whenever an object with that id is there — so a builder that stored other bytes under the
    id its own patch names would have them gated. Run with an empty object directory of the
    driver's own instead, ``git apply`` finds no such object, applies the hunk's own data and
    checks the result against that id; a text hunk reads no object at all."""
    with tempfile.TemporaryDirectory(prefix="pdca-objects-") as empty:
        return _git_out(tree, "apply", str(patch.resolve()), objects=empty)[0]


#: The hash of each object format git writes (``extensions.objectFormat``), by the length of
#: the ids it gives.
_OBJECT_HASHES = {40: hashlib.sha1, 64: hashlib.sha256}


def _object_id(new, kind: bytes, body: bytes) -> str:
    """The id git gives an object of ``kind`` holding ``body``, ``new`` the format's hash."""
    return new(kind + b" %d\0" % len(body) + body).hexdigest()


#: What to do about an object in the store every lane shares that does not hold what its id
#: says (#1052): the end of every reason :func:`_not_base` gives for one.
_STORE = ("a builder can write the object store every lane shares (docs 04): `git fsck` in "
          "the main checkout names the object whose content is not its id; remove that object "
          "and fetch it again, then retry")

#: Why :func:`_not_base` refuses a file a checkout filter rewrites when checking its cleaned
#: content out again does not give back its bytes (#1052). The store may hold other content
#: under its id, or the base may commit it in a form the filter does not give back as it is;
#: which of the two cannot be told without the store, and `git fsck` finds nothing in the
#: second, so it is not sent there.
_FILTERED = ("is a file a checkout filter rewrites (an `ident`, `text`, `eol` or `filter` "
             "attribute), and its bytes cannot be verified without the object store: checking "
             "out again, from an object directory of the driver's own, the content it cleans "
             "to does not give back its bytes. Either the store holds other content under its "
             "id, or the base commits it in a form the filter does not give back unchanged (an "
             "`$Id$` already expanded, for one), which the driver does not support: commit it "
             "on the base as `git add --renormalize` writes it, then retry")


def _canon_mode(mode: bytes) -> bytes:
    """The mode of a tree entry stored as ``mode`` once git reads it (git's ``canon_mode``),
    which is what ``read-tree`` writes into the index; ``40000`` for a subtree (#1052). A tree
    written long ago or by another tool may store ``100664`` (read as ``100644``) or a
    zero-padded ``040000``, and git takes both. Raises ``ValueError`` on anything but octal
    digits, which git refuses to read too."""
    if not re.fullmatch(rb"[0-7]+", mode):
        raise ValueError(f"a tree entry's mode {mode!r} is no octal number")
    m = int(mode, 8)
    kind = m & 0o170000
    if kind == 0o100000:
        return b"100755" if m & 0o100 else b"100644"
    if kind == 0o120000:
        return b"120000"
    if kind == 0o040000:
        return b"40000"
    return b"160000"


def _stored_tree(wt: Path, new, root: str) -> tuple[list[tuple[bytes, bytes, bytes]], str]:
    """What the tree ``root`` holds, read from its tree objects as they are stored, each hashed
    against its id from the root down (#1052): ``(entries, "")`` — ``(mode, id, path)`` of
    every entry but a subtree, each mode as git reads it (:func:`_canon_mode`) — or ``([],
    why)`` for the first tree that could not be read or is not its id. A tree is hashed as it
    is stored, so one whose bytes git would no longer write (an old mode) is still its id.
    One ``cat-file --batch`` per level of directories, however many trees a level holds."""
    size = len(root) // 2
    entries: list[tuple[bytes, bytes, bytes]] = []
    level = [(root, b"")]
    while level:
        rc, out = _git_out(wt, "cat-file", "--batch",
                           stdin=b"".join(oid.encode() + b"\n" for oid, _prefix in level))
        if rc != 0:
            return [], "git could not read the trees it checked out"
        at, below = 0, []
        for oid, prefix in level:
            end = out.index(b"\n", at)
            head, at = out[at:end].split(b" "), end + 1
            where = repr(os.fsdecode(prefix)) if prefix else "at the top"
            if len(head) != 3 or head[0] != oid.encode() or head[1] != b"tree":
                return [], f"git could not read the tree {where} ({oid[:12]})"
            body = out[at:at + int(head[2])]
            at += len(body) + 1
            if _object_id(new, b"tree", body) != oid:
                return [], (f"the object stored for the tree {where} ({oid[:12]}) does not "
                            f"hash to that id: {_STORE}")
            i = 0
            while i < len(body):
                space = body.index(b" ", i)
                nul = body.index(b"\0", space)
                mode, name = _canon_mode(body[i:space]), body[space + 1:nul]
                child, i = body[nul + 1:nul + 1 + size].hex(), nul + 1 + size
                if mode == b"40000":
                    below.append((child, prefix + name + b"/"))
                else:
                    entries.append((mode, child.encode(), prefix + name))
        level = below
    return entries, ""


def _c_quoted(path: bytes) -> bytes:
    """``path`` as one C-quoted line, which ``hash-object --stdin-paths`` reads back exactly."""
    return b'"' + b"".join(bytes([c]) if 0x20 <= c < 0x7F and c not in b'"\\' else b"\\%03o" % c
                           for c in path) + b'"'


def _hashes(wt: Path, paths: list[bytes], *, objects: str | None = None) -> list[bytes] | None:
    """The id of each file ``paths`` names in ``wt``, as ``hash-object`` gives it: of its bytes
    as they are or, with ``objects``, through the repository's own filters and end-of-line
    conversion, as ``git add`` would store them, each written into ``objects`` (an object
    directory of the driver's own). None when git could not hash every one."""
    how = ("-w",) if objects is not None else ("--no-filters",)
    rc, out = _git_out(wt, "hash-object", *how, "--stdin-paths",
                       stdin=b"".join(_c_quoted(p) + b"\n" for p in paths), objects=objects)
    got = out.split()
    return got if rc == 0 and len(got) == len(paths) else None


def _same_bytes(a: Path, b: Path) -> bool:
    """Whether files ``a`` and ``b`` hold the same bytes, read a block at a time; False when
    either cannot be read."""
    try:
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                x, y = fa.read(1 << 16), fb.read(1 << 16)
                if x != y:
                    return False
                if not x:
                    return True
    except OSError:
        return False


def _not_as_checked_out(wt: Path, files: list[tuple[bytes, bytes, bytes, bytes]]
                        ) -> list[tuple[bytes, bool]] | None:
    """Of ``files`` — ``(mode, id, path, raw)`` of files in ``wt`` whose bytes as they are hash
    to ``raw``, not to their entry's id — those a checkout of that id would not write as they
    are, each as ``(path, filtered)``: whether a checkout filter rewrites that file (#1052).
    None when git could not tell.

    A file a filter rewrites as it is checked out (``ident``'s ``$Id$``, ``eol=crlf``, an LFS
    pointer) hashes to its id only through the repository's filters. But a filter maps many
    contents to one, so content swapped in under that id can clean back to it too: a CRLF
    ``gate.sh`` under ``*.sh text eol=lf`` cleans to the LF script, and an ``ident`` line the
    filter collapses to ``$Id$`` can carry code. So the cleaned content is written into an
    object directory of the driver's own — never the store every lane shares, which a builder
    writes — and checked out again from there alone, through an index of the driver's own: a
    file matches only when its cleaned content hashes to its id AND checking that content out
    again gives back its bytes on disk. A file that cleans to its bytes as they are is one no
    filter rewrites. One ``hash-object`` and one ``checkout-index`` check every such file,
    however many there are."""
    if not files:
        return []
    with tempfile.TemporaryDirectory(prefix="pdca-objects-") as private:
        objects, index = os.path.join(private, "objects"), os.path.join(private, "index")
        again = os.path.join(private, "again", "")
        os.mkdir(objects)
        got = _hashes(wt, [f[2] for f in files], objects=objects)
        if got is None:
            return None
        same = [f[:3] for f, now in zip(files, got) if now == f[1]]
        odd = [(f[2], now != f[3]) for f, now in zip(files, got) if now != f[1]]
        if same:
            if (_git_out(wt, *_FULL, "update-index", "-z", "--index-info",
                         stdin=b"".join(b"%s %s\t%s\0" % f for f in same),
                         objects=objects, index=index)[0] != 0
                    or _git_out(wt, *_FULL, "checkout-index", "--all", "--force",
                                f"--prefix={again}", objects=objects, index=index)[0] != 0):
                return None
            odd += [(path, True) for _mode, _oid, path in same
                    if not _same_bytes(Path(again, os.fsdecode(path)), wt / os.fsdecode(path))]
        return odd


def _not_base(wt: Path, base: str) -> str:
    """Why the files ``wt`` holds — just checked out at the commit ``base`` names (or added off
    it) and cleaned — are not exactly that commit's tree, or ``""`` (#1052). A reason for an
    object the store holds other content under ends with what to do (:data:`_STORE`), and so
    does one for a file a filter rewrites (:data:`_FILTERED`).

    A builder may write the object store all lanes and the primary checkout share, so an
    object there is not taken for what its id says: a builder can put other content under an
    id that is there, and git checks no object it checks out. So the commit is hashed against
    its id, then each tree object from the root down (:func:`_stored_tree`) — a tree storing a
    mode git reads otherwise (``100664``, a zero-padded ``040000``) is hashed as it is stored
    — and the index the checkout wrote must list exactly what those trees hold, modes as git
    reads them. Every file is hashed against its entry too: a file matches when its bytes
    hash to that id (a CRLF file committed under ``text=auto`` is checked out byte for byte),
    or — a file a filter rewrites as it is checked out — when its cleaned content does AND
    checking that content out again, from an object directory of the driver's own, gives back
    its bytes (:func:`_not_as_checked_out`). A symbolic link is hashed by its target. ``base``
    comes from a ref, which no builder writes. An entry flagged skip-worktree is a mismatch:
    the driver checks every file out (:data:`_FULL`, :func:`_checkout`), so a flag could only
    mean a file was left out. Not read: anything in a submodule's directory (a gitlink, mode
    ``160000``) — no checkout of the commit writes there, and a file a builder put there is
    not seen (docs 04). A check that cannot finish is a mismatch too."""
    try:
        new = _OBJECT_HASHES.get(len(base))
        rc, body = _git_out(wt, "cat-file", "commit", base)
        if new is None or rc != 0:
            return f"git could not read the commit {base}"
        if _object_id(new, b"commit", body) != base:
            return f"the object stored for the commit {base} does not hash to that id: {_STORE}"
        tree = re.match(rb"tree ([0-9a-f]+)\n", body)
        if tree is None:
            return f"git could not read the tree the commit {base} names"
        stored, why = _stored_tree(wt, new, tree.group(1).decode())
        if why:
            return why
        rc, listing = _git_out(wt, "ls-files", "--stage", "-t", "-z")
        if rc != 0:
            return f"git could not list what was checked out at {base}"
        entries = []
        for item in filter(None, listing.split(b"\0")):
            meta, path = item.split(b"\t", 1)
            tag, mode, oid, stage = meta.split(b" ")
            if stage != b"0":
                return f"{os.fsdecode(path)!r} is unmerged after the reset"
            if tag == b"S":
                return (f"{os.fsdecode(path)!r} is flagged skip-worktree, so the file may not "
                        "be there to check")
            entries.append((mode, oid, path))
        if sorted(entries) != sorted(stored):
            off = min(set(entries) ^ set(stored), key=lambda e: e[2])
            return (f"the index the checkout wrote does not list what the tree of {base[:12]} "
                    f"holds, at {os.fsdecode(off[2])!r}")
        files = [entry for entry in entries if entry[0] not in (b"160000", b"120000")]
        got = _hashes(wt, [path for _mode, _oid, path in files])
        if got is None:
            return "git could not hash the files that were checked out"
        odd = _not_as_checked_out(wt, [(*f, now) for f, now in zip(files, got) if now != f[1]])
        if odd is None:
            return ("git could not check out again, from an object directory of the driver's "
                    "own, the files a filter rewrote as they were checked out")
        for mode, oid, path in entries:
            p = wt / os.fsdecode(path)
            if mode == b"120000" and oid != _object_id(
                    new, b"blob", os.fsencode(os.readlink(p)) if os.path.islink(p)
                    else p.read_bytes()).encode():
                odd.append((path, False))
        if not odd:
            return ""
        path, filtered = min(odd)
        if filtered:
            return f"{os.fsdecode(path)!r} {_FILTERED}"
        return (f"{os.fsdecode(path)!r} as checked out does not hash to its id in {base[:12]}, "
                f"and no checkout filter rewrites it, so the object it was read from holds "
                f"other content: {_STORE}")
    except Exception as exc:  # noqa: BLE001 — a check that cannot finish is a mismatch
        return f"the files could not be checked against {base} ({type(exc).__name__}: {exc})"


def _target(d: Path, cfg: Config) -> tuple[Path, str] | None:
    """``(primary_checkout, base_ref)`` for bundle ``d``, or None if it can't be resolved.

    Single-sourced from the brief's "Repo + branch target" via the same resolution
    publish uses; ``base_ref`` is ``<base_remote>/<base>`` (the remote-tracking base the
    worktree branches off), falling back to the bare base / default branch.
    """
    from . import publish  # lazy: publish imports leaves→worktree; avoid an import cycle
    try:
        repo_spec, base, _slug = publish._resolve_target(d)
    except Exception:  # noqa: BLE001 — resolution is best-effort
        return None
    if not repo_spec:
        return None
    primary = publish._checkout_path(cfg, repo_spec)
    if not (primary / ".git").exists():  # not a git checkout → can't worktree
        return None
    base_ref = f"{cfg.base_remote}/{base}" if base else cfg.default_branch
    # Auto-stacked chain (#123): base the dependent's Do worktree on the prereq's produced
    # branch (on origin), not the target base, so Do builds + verifies on top of its diff.
    stack_branch = publish._stack_base_branch(cfg, d)
    if stack_branch:
        base_ref = f"origin/{stack_branch}"
    return primary, base_ref


# The harness-owned sibling-dir suffix for lane worktrees; single-sourced so the
# footprint sweeper (issue #297) globs exactly what this module creates.
WT_SUFFIX = ".pdca-wt"


def _wt_dir(primary: Path) -> Path:
    """The worktree directory for the current lane slot — a sibling of the primary
    checkout (``<name>.pdca-wt`` / ``<name>.pdca-wt-l<lane>`` under concurrency)."""
    slot = lane.current()
    suffix = WT_SUFFIX + (f"-l{slot}" if slot is not None else "")
    return primary.parent / (primary.name + suffix)


def _owner_file(wt: Path) -> Path:
    """Sidecar recording which bundle's Do last populated worktree ``wt``.

    A sibling of the worktree (``<name>.pdca-wt.owner``), so it survives the worktree's
    own ``git clean`` and never shows up as an untracked file inside the tree.
    """
    return wt.with_name(wt.name + ".owner")


def owner_of(wt: Path) -> str | None:
    """The bundle dir name (e.g. ``issue_46``) stamped into ``wt`` by :func:`ensure`.

    None if the worktree carries no marker (created by an older run, or ``ensure`` never
    stamped it). Lets a reader tell whether a reused per-lane worktree still holds *this*
    bundle's build or a later bundle's (issue #94 worktrees are reset-and-reused).
    """
    f = _owner_file(wt)
    return (f.read_text(encoding="utf-8").strip() or None) if f.exists() else None


def _launch_file(wt: Path) -> Path:
    """Sidecar recording a builder launched in lane ``wt`` whose end the driver has not seen
    (#1052): ``<name>.pdca-wt.launch``, beside the owner stamp and the lane lock, outside the
    lane and its git dir, which a builder writes."""
    return wt.with_name(wt.name + ".launch")


def record_launch(wt: Path, commit: str, bundle: str) -> None:
    """Record, before a builder is spawned in lane ``wt``, the commit the lane's HEAD is
    detached at and the bundle's name, on disk (#1052). The check of the lane's HEAD once the
    builder stops (``leaves._lane_head_kept``) settles it (:func:`settle_launch`). A driver
    killed while the builder runs — SIGKILL, or a SIGTERM or SIGHUP no handler catches — runs
    no check and leaves the record, so a branch the lane's HEAD names afterwards may be the
    builder's, and the next Do does not take it for the branch the lane held
    (:func:`launch_unsettled`). Written to a new file of its own and renamed over the
    sidecar, never through a link put there. Raises ``OSError`` when it cannot be written."""
    path = _launch_file(wt)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{os.urandom(4).hex()}")
    try:
        with open(tmp, "x", encoding="utf-8") as fh:
            fh.write(f"{commit} {bundle}\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def launch_unsettled(wt: Path) -> tuple[str, str] | None:
    """``(commit, bundle)`` of the builder launch recorded for lane ``wt`` whose end the driver
    never saw (:func:`record_launch`), or None when there is none (#1052). Whatever is at the
    sidecar's path counts: one that does not read as a record is ``("", "")``."""
    path = _launch_file(wt)
    if not os.path.lexists(path):
        return None
    data = _small_file(path)
    parts = data.decode("utf-8", "replace").split() if isinstance(data, bytes) else []
    return (parts[0], parts[1]) if len(parts) == 2 else ("", "")


def settle_launch(wt: Path) -> None:
    """Clear lane ``wt``'s launch record (:func:`record_launch`): the driver has checked the
    lane's HEAD since its builder stopped, or knows no builder process started (#1052). Raises
    ``OSError`` when it cannot be removed."""
    _take_out(str(_launch_file(wt)))


def path(d: Path, cfg: Config) -> Path | None:
    """The active worktree for this bundle/lane if one exists on disk, else None.

    Read-only (no git): Do calls :func:`ensure` to create/reset it; Check (gates) and
    the builder env read this. Returns None when worktree isolation is off or the target
    isn't resolvable, so callers fall back to the primary checkout.
    """
    if not cfg.worktree:
        return None
    tgt = _target(d, cfg)
    if tgt is None:
        return None
    wt = _wt_dir(tgt[0])
    return wt if (wt / ".git").exists() else None


# A patch that changes a submodule gitlink (mode 160000). Plain `git apply` exits 0
# for these while leaving the submodule checkout untouched, so a reconstruction that
# "succeeded" would still not be base + patch.diff — the exact lie #296 forbids.
# Keyed on the DIFF HEADERS that declare the 160000 mode (index/old mode/new mode/new
# file mode/deleted file mode lines), never on hunk text alone (#296 review round 2):
# an ordinary text file may legitimately contain a `Subproject commit …` line, and
# misclassifying it would fail-close a patch `git apply` materializes correctly.
_GITLINK_RE = re.compile(
    r"^(?:index [0-9a-f]+\.\.[0-9a-f]+|old mode|new mode|new file mode|deleted file mode)"
    r" 160000$",
    re.MULTILINE)


@contextlib.contextmanager
def lane_lock(d: Path, cfg: Config, *, wait: bool):
    """Advisory per-lane exclusive lock (#296 review) — the lane lifecycle guard.

    The owner stamp names which bundle's Do last populated a lane; it cannot say
    whether that Do (or a gate) is STILL RUNNING there. Without a lifecycle guard, an
    out-of-band gate read (``pdca gates <id>``) overlapping an in-flight Do for the
    same bundle would reconstruct the lane under the builder — destroying its
    uncommitted work — and two concurrent gate reads could clean each other's outputs
    mid-run. Both the Do band (ensure → builder invocation) and the gate read
    (reconstruction → gate commands) therefore hold this ``flock`` on a per-lane
    ``.lock`` sidecar for their whole critical section.

    ``wait=True`` blocks (Do waits out a transient gate read); ``wait=False`` raises
    :class:`WorktreeError` when the lane is busy — the gate then fails CLOSED with a
    reason instead of clobbering a live tree. No-op (yields) where isolation doesn't
    apply. flock serializes across processes AND across same-process file handles.
    """
    if not cfg.worktree:
        yield
        return
    tgt = _target(d, cfg)
    if tgt is None:
        yield
        return
    wt = _wt_dir(tgt[0])
    try:
        # The open itself can fail (read-only parent, fd exhaustion) — that too must
        # surface as WorktreeError, not a raw OSError: gates only catch WorktreeError,
        # and a raw escape would abort the run instead of the fail-closed red
        # (#296 review round 3).
        fh = wt.with_name(wt.name + ".lock").open("w")
    except OSError as exc:
        raise WorktreeError(
            f"{d.name}: cannot create the lane lock next to {wt.name} ({exc}) — "
            "failing closed; fix the checkout's parent directory, then retry.") from exc
    try:
        _lock_file(fh, wait=wait)
    except OSError as exc:
        fh.close()
        raise WorktreeError(
            f"{d.name}: lane {wt.name} is busy (another Do or gate run holds it) — "
            "refusing to reconstruct under a live run; retry when it finishes.") from exc
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            _unlock_file(fh)
        fh.close()


def rebuild_for_gate(d: Path, cfg: Config, *, patch_file: Path | None = None,
                     base_commit: str | None = None,
                     record: dict | None = None) -> Path | None:
    """Reconstruct the lane worktree as ``base + patch.diff`` — the tree a gate may trust.

    The per-lane worktree is reset-and-reused, historically swept only before each Do
    (:func:`ensure`) and trusted by content between Do and Check. Issue #296 showed why
    that trust is misplaced: an interrupted re-populate (host standby mid-Do) left the
    PREVIOUS iteration's tree in the lane with a correct-looking owner stamp — the stamp
    names the bundle, and iterate-do reuses the same bundle dir — and a *gating* C4 green
    then attested code that was not the patch under review. There is also no robust
    equality predicate to *verify* the tree against ``patch.diff`` (the builder authors
    the diff directly; context width / hunk order / whitespace legitimately differ from
    ``git diff`` output). So the gate read does not verify the patch — it RECONSTRUCTS:
    reset to the base, clean (``-x`` — ignored build outputs too, issue #237), re-apply
    THIS bundle's ``patch.diff``, re-stamp.

    A reset to the base is not the base by itself, though (#1052). A builder writes its
    lane's git dir and the object store every lane shares, so ``reset --hard`` there could
    move the branch a planted HEAD or ``ORIG_HEAD`` names, leave out what a planted
    skip-worktree flag or sparse pattern names, and check out other bytes under a base blob's
    id. So the reset is plumbing on checked state (:func:`_reset`: HEAD detached at the base
    first, no index or in-progress file of the builder's read, every file checked out), what
    it checked out is then HASHED against the base (:func:`_not_base`: the commit, its tree
    objects and every file against their ids), and ``patch.diff`` goes on reading no
    object from that store (:func:`_apply`: a binary hunk's postimage is its own data,
    checked against its id). A green then attests ``base + patch.diff`` — the same artifact
    publish ships (issue #224 subsumed) — with one exception: what lies in a submodule's
    directory (a gitlink) is neither checked out nor hashed, so a file a builder put there
    is gated with the rest (docs 04 lists it).

    Fail CLOSED (issue #235 precedent): once the target is a real git checkout, any step
    that fails — reset, clean, a ``patch.diff`` that no longer applies — raises
    :class:`WorktreeError` (stamp cleared first) rather than degrade to running the gate
    in the primary checkout or over a mismatched tree; a red with a reason always beats
    a green for the wrong content. Returns ``None`` only where isolation legitimately
    doesn't apply (disabled / unresolved target / non-git checkout — unchanged
    best-effort contract). A missing lane is created off the base (crash/standby
    self-heal: the next gate run rebuilds from scratch). No fetch on the warm path —
    the base ref must stay the one Do built against.

    The settled round (#1040) pins a round's tree; absent, these arguments change nothing.
    ``patch_file`` is applied in place of ``patch.diff``. ``base_commit`` replaces the
    commit ``base_ref`` names, with no fetch, so a base that moved since cannot change the
    tree, and one gone from the object store fails closed like any base. ``record["base"]``
    gets the commit this read built on, once built.
    """
    if not cfg.worktree:
        return None
    tgt = _target(d, cfg)
    if tgt is None:
        return None
    primary, base_ref = tgt
    if base_commit is not None:
        base_ref = base_commit  # resolved below like a ref, read from no ref (#1040)
    wt = _wt_dir(primary)
    # The base is read once, from the primary checkout, so the reset (or the add) and the
    # check below are of one commit (#1052).
    if (wt / ".git").exists():
        # ``-ff``: git-clean(1) preserves an untracked NESTED REPOSITORY under a single -f,
        # so a stale lane carrying one would survive the sweep and the reconstructed tree
        # would still hold files outside base + patch.diff (#296 review round 3).
        base = _commit_id(primary, base_ref)
        if base is None or not _reset(wt, base, "-ffdxq"):
            _owner_file(wt).unlink(missing_ok=True)
            raise WorktreeError(
                f"{d.name}: could not reset {wt} to '{base_ref}' before the gate read. "
                "Failing closed — the tree cannot be shown to match patch.diff. If the "
                "lane's `.git` or its git dir no longer lead to each other, its HEAD "
                "cannot be read, or its git dir's `config.worktree` sets more than sparse "
                "checkout's own keys, remove the lane (`git worktree remove --force <lane>`, "
                "from the main checkout); the next run makes it again.")
    else:
        if base_commit is None:  # a pinned commit is not refreshed: it names itself (#1040)
            _git(primary, "fetch", cfg.base_remote)  # best-effort refresh of the base
            if base_ref.startswith("origin/") and cfg.base_remote != "origin":
                _git(primary, "fetch", "origin")  # a stacked base lives on origin (#123)
        # Off the commit itself, detached: a lane made off a local branch (the
        # default-branch fallback) holds none (#1052); every file is checked out (`_FULL`).
        base = _commit_id(primary, base_ref)
        if base is None or _git(primary, *_FULL, "worktree", "add", "--force", "--detach",
                                str(wt), base) != 0:
            raise WorktreeError(
                f"{d.name}: could not create worktree {wt} off '{base_ref}' for the gate "
                "read. Failing closed — a gate must attest base + patch.diff, never the "
                "primary checkout. Fix the brief's base (or fetch it), then retry.")
        if why := _added_refused(wt):
            _owner_file(wt).unlink(missing_ok=True)
            raise WorktreeError(
                f"{d.name}: {wt} was made off '{base_ref}' for the gate read, but {why}. "
                "Failing closed — the tree cannot be shown to match patch.diff.")
    if why := _not_base(wt, base):
        _owner_file(wt).unlink(missing_ok=True)
        raise WorktreeError(
            f"{d.name}: {wt}, reset to '{base_ref}' ({base[:12]}) before the gate read, is "
            f"not that commit's tree: {why}. Failing closed — a green over it would attest "
            "content that is not base + patch.diff (#296).")
    patch = patch_file if patch_file is not None else d / "patch.diff"
    patch_text = patch.read_text(encoding="utf-8") if patch.is_file() else ""
    if patch_text.strip():
        if _GITLINK_RE.search(patch_text):
            # A submodule gitlink hunk: plain `git apply` exits 0 while ignoring it, so
            # the "reconstructed" tree would carry the wrong submodule revision under a
            # valid owner stamp — precisely the mismatched-green this path exists to
            # prevent. The reconstruction cannot materialize submodule state; fail
            # CLOSED rather than certify it (#296 review).
            _owner_file(wt).unlink(missing_ok=True)
            raise WorktreeError(
                f"{d.name}: patch.diff changes a submodule gitlink (mode 160000), which "
                "this reconstruction cannot materialize — `git apply` would silently "
                "skip it and a green would attest the wrong submodule revision (#296). "
                "Gate this bundle against a checkout with the submodule updated by hand.")
        if _apply(wt, patch) != 0:
            # The patch no longer applies to the base (drifted since Do, or corrupt): the
            # tree is clean base, NOT this bundle's build. Do NOT hand it to the gate (it
            # would test an unpatched tree and could pass) and do NOT claim ownership.
            _owner_file(wt).unlink(missing_ok=True)
            raise WorktreeError(
                f"{d.name}: patch.diff did not apply onto '{base_ref}' in {wt}. Failing "
                "closed — a green over a tree that does not match patch.diff would attest "
                "the wrong code (#296). Rebase/regenerate the patch, then retry.")
    _stamp_owner(wt, d)  # this bundle owns the reconstructed tree
    if record is not None:
        record["base"] = base  # the commit this tree was built on (#1040)
    return wt


def stage(d: Path, cfg: Config) -> Path | None:
    """Materialize bundle ``d``'s patched tree from its ``patch.diff`` — for ``pdca try``.

    Unlike :func:`path` (read-only; hands back a tree only if Do already left it there),
    ``stage`` RECONSTRUCTS the tree on demand: create the per-lane worktree off the base if
    it doesn't exist, reset + clean an existing one, apply THIS bundle's ``patch.diff``, and
    take ownership. So a human reviewing a *batch* can ``pdca try <id>`` any built/parked
    bundle in turn — not just the last one Do populated in the shared, reset-reused per-cycle
    worktree. Deterministic: ``patch.diff`` is Do's canonical output. Best-effort — isolation
    off / unresolved target / non-git checkout / a ``patch.diff`` that no longer applies onto
    the base returns None (``pdca try`` then reports no launchable tree). Mirrors the gate's
    :func:`rebuild_for_gate` reconstruction (issues #224/#296), but stays best-effort — a
    human-paced ``pdca try`` can afford a "nothing to try" where a gating read cannot.

    NB: like Do's :func:`ensure`, it resets the shared per-lane worktree — so it must not
    run while a lane's Do is mid-build on the same tree (``pdca try`` is a between-cycles,
    human-paced action; the normal batch-then-review flow has all Do already done).
    """
    if not cfg.worktree:
        return None
    tgt = _target(d, cfg)
    if tgt is None:
        return None
    primary, base_ref = tgt
    wt = _wt_dir(primary)
    # Reconstruct THIS bundle's build: clean base, then its patch. ``-x`` also removes IGNORED
    # files, so another bundle's ignored build outputs (dist/, caches, generated assets) can't
    # survive and get launched alongside this bundle's source patch — which would defeat the
    # owner check and let a reviewer sign off the wrong build (issue #237). Reset, or added off
    # the commit itself, and checked against the base as the gate read is (#1052).
    if (wt / ".git").exists():
        base = _commit_id(primary, base_ref)
        if base is None or not _reset(wt, base, "-ffdxq"):
            print(f"worktree: could not reset {wt} to {base_ref} for {d.name}; nothing to try",
                  file=sys.stderr)
            _owner_file(wt).unlink(missing_ok=True)
            return None
    else:
        _git(primary, "fetch", cfg.base_remote)  # best-effort refresh of the base
        if base_ref.startswith("origin/") and cfg.base_remote != "origin":
            _git(primary, "fetch", "origin")  # a stacked base lives on origin (#123)
        base = _commit_id(primary, base_ref)
        if base is None or _git(primary, *_FULL, "worktree", "add", "--force", "--detach",
                                str(wt), base) != 0:
            print(f"worktree: could not create {wt} off {base_ref} for {d.name}; nothing to try",
                  file=sys.stderr)
            return None
        if why := _added_refused(wt):
            print(f"worktree: {wt} was made off {base_ref} for {d.name}, but {why}; nothing to "
                  "try", file=sys.stderr)
            _owner_file(wt).unlink(missing_ok=True)
            return None
    if why := _not_base(wt, base):
        print(f"worktree: {wt}, reset to {base_ref} for {d.name}, is not that commit's tree "
              f"({why}); nothing to try", file=sys.stderr)
        _owner_file(wt).unlink(missing_ok=True)
        return None
    patch = d / "patch.diff"
    if patch.is_file() and patch.read_text(encoding="utf-8").strip():
        if _apply(wt, patch) != 0:
            print(f"worktree: {d.name}'s patch.diff did not apply onto {base_ref} in {wt}; "
                  "nothing to try", file=sys.stderr)
            _owner_file(wt).unlink(missing_ok=True)
            return None
    _stamp_owner(wt, d)
    return wt


def ensure(d: Path, cfg: Config, *, record: dict | None = None) -> Path | None:
    """Create or reset the per-cycle worktree off the target base; return its path.

    Reset-and-reused: an existing worktree is reset to the base and cleaned; a new
    one is added off the base. Returns None where isolation legitimately can't apply —
    disabled, unresolved / non-git target — and Do then edits the target checkout in place,
    never the harness instance (#1029). A real git checkout whose **base ref can't be
    resolved** raises :class:`WorktreeError` instead (issue #235), because running Do/Check
    in the operator's primary checkout would violate never-mutate; one whose lane cannot be
    reset or added returns None with a ``worktree:`` line, and Do refuses it for the same
    reason (#1029). The primary checkout is never modified (worktrees are separate trees).

    Either way the lane's HEAD is left detached at the base, every file of it checked out and
    hashed against the base (:func:`_not_base`), and a reset moves no branch (:func:`_reset`,
    #1052): a branch the lane held stays where it was, a commit the builder makes moves the
    lane's own HEAD alone, and Do puts the lane back on that branch if it stops before its
    builder is spawned (:func:`reattach`). A file the previous HEAD's tree held and the base
    lacks is removed, ignored or not, as ``reset --hard`` took it out. ``record``, when given,
    receives the commit a reused lane's HEAD was detached at, as ``record["base"]``, once it
    is: what a put-back must undo, whatever the lane's HEAD names by then. With no
    ``record["base"]``, the driver left a reused lane as it found it.
    """
    if not cfg.worktree:
        return None
    tgt = _target(d, cfg)
    if tgt is None:
        return None
    primary, base_ref = tgt
    wt = _wt_dir(primary)
    try:
        _git(primary, "fetch", cfg.base_remote)  # refresh the base; best-effort
        if base_ref.startswith("origin/") and cfg.base_remote != "origin":
            _git(primary, "fetch", "origin")  # stacked base lives on origin (#123)
        # Fail closed (#235): the target IS a git checkout, so if its intended base doesn't
        # resolve (a mis-parsed / nonexistent base), refuse — never silently run in place and
        # mutate the primary. A resolvable base that then fails to check out is a rarer infra
        # hiccup left as best-effort below. Read once, so the reset and the check below are
        # of one commit (#1052).
        base = _commit_id(primary, base_ref)
        if base is None:
            raise WorktreeError(
                f"{d.name}: base ref '{base_ref}' does not resolve in {primary}. Worktree "
                "isolation refuses to run Do/Check in the operator's primary checkout "
                "(never-mutate). Fix the brief's 'Repo + branch target' base (or fetch it), "
                "then retry.")
        if (wt / ".git").exists():
            # Reuse: drop the prior cycle's edits, return to a clean base.
            if not _reset(wt, base, "-ffdq", record=record):
                print(f"worktree: could not reset {wt} to {base_ref}; no worktree for "
                      f"{d.name}. If the lane's `.git` or its git dir no longer lead to each "
                      "other, its HEAD cannot be read, or its git dir's `config.worktree` "
                      "sets more than sparse checkout's own keys, remove the lane (`git "
                      "worktree remove --force <lane>`, from the main checkout); the next Do "
                      "makes it again.", file=sys.stderr)
                return None
        # Create off the base. --force tolerates the base branch being checked out elsewhere;
        # --detach keeps a lane made off a local branch (the default-branch fallback) off it,
        # so a commit there moves no branch (#1052); every file is checked out (`_FULL`).
        elif _git(primary, *_FULL, "worktree", "add", "--force", "--detach", str(wt),
                  base) != 0:
            print(f"worktree: could not create {wt} off {base_ref}; no worktree for "
                  f"{d.name}", file=sys.stderr)
            return None
        # Made, but git's copy of the main checkout's `config.worktree` may set what no lane
        # may (#1052): then no git runs there, `_not_base`'s included.
        elif why := _added_refused(wt):
            print(f"worktree: {wt} was made off {base_ref}, but {why}. No worktree for "
                  f"{d.name}.", file=sys.stderr)
            _owner_file(wt).unlink(missing_ok=True)
            return None
        if why := _not_base(wt, base):
            print(f"worktree: {wt}, reset to {base_ref} ({base[:12]}), is not that commit's "
                  f"tree: {why}. No worktree for {d.name}.", file=sys.stderr)
            _owner_file(wt).unlink(missing_ok=True)
            return None
        _stamp_owner(wt, d)  # this bundle's Do now owns the tree
        return wt
    except WorktreeError:
        raise  # fail closed (#235) — do NOT degrade an unresolvable base to in-place
    except Exception as exc:  # noqa: BLE001 — isolation is best-effort, never fatal
        print(f"worktree: isolation unavailable for {d.name} ({exc}); no worktree",
              file=sys.stderr)
        return None


def attached(wt: Path, *, common: str | os.PathLike | None = None) -> str | None:
    """The branch lane ``wt``'s HEAD names, as a full ref name (#1052); ``""`` when its HEAD is
    detached; None when there is no lane there, its ``.git`` and git dir do not lead to each
    other (:func:`_lane_git_dir`, so no git runs there), or git cannot read its HEAD.
    ``common``: as :func:`_lane_git_paths` takes it."""
    if not os.path.lexists(wt / ".git") or _lane_git_dir(wt, common=common) is None:
        return None
    rc, out = _git_out(wt, "symbolic-ref", "--quiet", "HEAD")
    if rc == 0:
        return os.fsdecode(out.strip()) or None
    return "" if rc == 1 else None


def head(wt: Path, *, common: str | os.PathLike | None = None) -> str | None:
    """The commit lane ``wt``'s HEAD is at, or None when git cannot say (or the lane's ``.git``
    and git dir do not lead to each other). ``common``: as :func:`_lane_git_paths` takes it."""
    return _commit_id(wt, "HEAD") if _lane_git_dir(wt, common=common) is not None else None


def reattach(wt: Path, ref: str, *, was: str | None = None) -> bool:
    """Put lane ``wt`` back on the branch ``ref`` it held before a Do that stopped before its
    builder's process started (#1052): its HEAD names ``ref`` again, and its index and files
    are that branch's tree (:func:`_checkout`) — with what the tree it was reset to holds and
    that branch lacks removed, ignored or not (:func:`_head_paths`), and untracked files
    cleaned — hashed against that tree (:func:`_not_base`). ``was``: the commit the lane was
    reset to (``ensure``'s ``record``), whose tree is what is checked out even if something has
    pointed HEAD elsewhere since; its paths count with HEAD's. No ref moves, and HEAD's log is
    the lane's own (:func:`_clear_head_log`). True when done.

    HEAD is detached at the branch's commit first, and the checkout, the clean and the hashing
    run while it is; it names the branch again only as the last step, once they all held. So
    a put-back that fails part-way leaves the lane detached — as Do's reset left it, the
    branch unmoved — never on the branch with its index removed or its files unchecked, where
    a ``git commit`` would record whatever the lane then holds on that branch."""
    gitdir = _lane_git_dir(wt)
    if gitdir is None:
        return False
    had = _head_paths(wt)
    if had is not None and was is not None:
        reset_to = _tree_paths(wt, was)
        had = None if reset_to is None else had | reset_to
    tip = _commit_id(wt, ref)
    if had is None or tip is None or not detach_at(wt, tip, gitdir=gitdir):
        return False
    return (_checkout(wt, tip, had, gitdir=gitdir) and _git(wt, "clean", "-ffdq") == 0
            and not _not_base(wt, tip) and _git(wt, "symbolic-ref", "HEAD", ref) == 0)


def sweep_lane(wt: Path) -> tuple[bool, str]:
    """The end-of-flow sweep's clean of lane ``wt`` (``sweep_worktrees = "clean"``, #297):
    ``(changed, why)``. Its HEAD is detached where it is (:func:`detach_at`: a HEAD naming a
    branch — a builder's ``git symbolic-ref HEAD refs/heads/main`` — no longer does, and that
    branch does not move), its tree is checked out again by plumbing (:func:`_checkout`: no
    index, sparse pattern or in-progress file of the builder's read, no ref written), then
    every untracked and ignored file goes (``clean -ffdxq``), and what is left is hashed
    against that tree (:func:`_not_base`, #1052). So no later porcelain git in the lane, and no
    put-back, takes up a branch a builder left the lane on. ``changed`` says whether the sweep
    got as far as changing the lane — from its HEAD detached on, its index then taken out and
    its files checked out again — so that nothing the lane holds any longer is what a Do left
    there; ``why`` is ``""`` when the lane was detached and is exactly HEAD's tree, else what to
    know: the branch it was taken off, why it is not that tree, or that the checkout or the
    clean failed part-way, leaving the lane changed but not clean (#1052: never "as is"). A
    lane whose ``.git`` and git dir do not lead to each other, whose HEAD names no commit, or
    whose HEAD could not be detached gets no checkout and is left as it is; so is one whose
    git dir's ``config.worktree`` sets more than sparse checkout's own keys
    (:func:`_lane_settings_ok`), where git would run what it names."""
    gitdir = _lane_git_dir(wt)
    if gitdir is None:
        return False, ("its `.git` and its git dir do not lead to each other, git cannot "
                       "read its HEAD, or its git dir's `config.worktree` sets more than "
                       "sparse checkout's own keys, so it was not touched")
    tip = _commit_id(wt, "HEAD")
    if tip is None:
        return False, "its HEAD names no commit git can read"
    rc, branch = _git_out(wt, "symbolic-ref", "--quiet", "HEAD")
    if not detach_at(wt, tip, gitdir=gitdir):
        return False, "its HEAD could not be detached, so nothing was checked out there"
    notes = [f"its HEAD named {os.fsdecode(branch.strip())}; it is detached there now, the "
             "branch unmoved"] if rc == 0 else []
    if not _checkout(wt, tip, gitdir=gitdir) or _git(wt, "clean", "-ffdxq") != 0:
        notes.append(f"checking its HEAD ({tip[:12]}) out again, or the clean after, failed "
                     "part-way, so it is left changed but not clean: its index may be gone and "
                     "its files part-way. The next Do or gate read checks it out again; if "
                     "that fails the same way (a `.lock` file left in its git dir, say), "
                     "remove the lane (`git worktree remove --force <lane>`, from the main "
                     "checkout)")
        return True, "; ".join(notes)
    if why := _not_base(wt, tip):
        notes.append(f"cleaned, but it is not its HEAD's tree ({tip[:12]}): {why}")
    return True, "; ".join(notes)


def _stamp_owner(wt: Path, d: Path) -> None:
    """Record that bundle ``d``'s Do now owns ``wt`` (best-effort; never fatal)."""
    try:
        _owner_file(wt).write_text(d.name, encoding="utf-8")
    except OSError:  # a marker we couldn't write just reads back as None (unconfirmed)
        pass


# ----------------------------------------------------------------------------
# Overflow worktrees (issue #226) — ephemeral spillover for a gate read whose cached
# lane is owned by a DIFFERENT bundle. Rather than mutate that lane (the in-lane
# reconstruction), hand the read its OWN throwaway tree, off the base + this bundle's
# patch, removed after.
# Config-gated by ``[driver].overflow`` (0 ⇒ disabled, heal in place as before).
# ----------------------------------------------------------------------------
_OVF_SUFFIX = ".pdca-wt-ovf-"
_ovf_seq = itertools.count()
_ovf_seq_lock = threading.Lock()   # guards the token counter (name uniqueness)
# Serializes the overflow cap RESERVATION — the count-check and the create must be atomic so
# two concurrent Check threads can't both slip past the cap before either dir exists (#241).
# A separate lock from the counter's so `_overflow_create` → `_overflow_path` never re-enters.
_ovf_cap_lock = threading.Lock()


def _overflow_dirs(primary: Path) -> list[Path]:
    """Existing overflow trees for ``primary`` (sibling DIRS ``<name>.pdca-wt-ovf-*``)."""
    return sorted(p for p in primary.parent.glob(primary.name + _OVF_SUFFIX + "*")
                  if p.is_dir())


def _overflow_path(primary: Path) -> Path:
    """A fresh, unique overflow path — pid + a process-local counter, so concurrent lanes
    (threads) never collide and a name is never reused within a run."""
    with _ovf_seq_lock:
        token = f"{os.getpid()}-{next(_ovf_seq)}"
    return primary.parent / (primary.name + _OVF_SUFFIX + token)


def overflow_remove(primary: Path, ovf: Path) -> None:
    """Tear down one overflow tree — ``git worktree remove`` then a hard rmtree + prune
    fallback. Best-effort: teardown must never fail a gate run (issue #226)."""
    if _git(primary, "worktree", "remove", "--force", str(ovf)) != 0:
        shutil.rmtree(ovf, ignore_errors=True)
        _git(primary, "worktree", "prune")
    _owner_file(ovf).unlink(missing_ok=True)  # drop any owner sidecar too


def sweep_overflow(primary: Path) -> None:
    """Reclaim crash-orphaned overflow trees for ``primary``: prune git's admin entries,
    then rmtree any leftover ``*-ovf-*`` dirs. Best-effort; safe to call before a run.
    NB: removes ALL overflow trees — a caller that may overlap other live processes
    (the footprint sweep, #297) must use :func:`orphan_overflow_dirs` instead."""
    _git(primary, "worktree", "prune")
    for d in _overflow_dirs(primary):
        overflow_remove(primary, d)


def _pid_alive(pid: int) -> bool:
    """Non-destructive process-existence probe (#297 review round 5).

    On Windows ``os.kill(pid, 0)`` is NOT the harmless POSIX probe — CPython routes
    non-console signals through ``TerminateProcess``, so probing a live gate process
    would KILL it. ``OpenProcess`` with query-limited rights is the safe equivalent.
    Anything unknowable reads as alive (never reclaim what can't be classified)."""
    if os.name == "nt":  # pragma: no cover — exercised only on Windows
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        ERROR_INVALID_PARAMETER = 87  # "no such process" for OpenProcess
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        # A null handle does not prove absence (#297 review round 10): OpenProcess
        # also fails ACCESS_DENIED for a live protected / other-user process — the
        # exact mistake the POSIX branch's PermissionError arm avoids. Only the
        # nonexistent-pid error proves death; every other failure reads alive, so
        # the sweep leaves that overflow tree for its (possibly live) owner.
        return ctypes.get_last_error() != ERROR_INVALID_PARAMETER
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True  # exists (another user's) / unknowable → treat as live
    return True


def orphan_overflow_dirs(primary: Path) -> list[Path]:
    """Overflow trees whose creating process is provably gone (#297 review).

    The overflow name embeds the creator's pid (``…-ovf-<pid>-<seq>``). A live pid —
    including a process we lack permission to signal — means the tree may be mid-gate
    in another process, and reclaiming it would invalidate that gate's results; only a
    pid that positively no longer exists marks an orphan. An unparseable name proves
    nothing, so it is skipped too (never delete what can't be classified)."""
    out: list[Path] = []
    for p in _overflow_dirs(primary):
        pid_s = p.name.split(_OVF_SUFFIX, 1)[1].split("-", 1)[0]
        if pid_s.isdigit() and not _pid_alive(int(pid_s)):
            out.append(p)  # provably dead → a crash leftover
    return out


def _overflow_create(d: Path, primary: Path, base_ref: str, *,
                     patch_file: Path | None = None, base_commit: str | None = None,
                     record: dict | None = None) -> Path | None:
    """Add a fresh overflow worktree off ``base_ref`` and apply this bundle's patch — the
    exceptional-read equivalent of :func:`rebuild_for_gate`, but on its own tree (never a
    shared lane). Best-effort: a git-add / patch-apply failure returns None (the caller
    falls through to the in-lane reconstruction, which fails closed) and cleans up any
    partial tree. No fetch — the lane's Do already refreshed the base. What the add checked
    out off the shared object store is checked against the base as the in-lane read checks
    it (:func:`_not_base`, #1052), and the patch goes on reading no object from that store
    (:func:`_apply`); a mismatch declines the overflow too, naming the path, and the in-lane
    read then fails closed on it. ``patch_file`` / ``base_commit`` / ``record``: as for
    :func:`rebuild_for_gate` (#1040)."""
    ovf = _overflow_path(primary)
    try:
        _git(primary, "worktree", "prune")  # drop admin entries for any vanished trees first
        base = _commit_id(primary, base_commit or base_ref)
        if base is None or _git(primary, *_FULL, "worktree", "add", "--force", "--detach",
                                str(ovf), base) != 0:
            return None
        if why := _not_base(ovf, base):
            print(f"worktree: {d.name}: the overflow tree off '{base_ref}' ({base[:12]}) is "
                  f"not that commit's tree: {why}; declined", file=sys.stderr)
            overflow_remove(primary, ovf)
            return None
        patch = patch_file if patch_file is not None else d / "patch.diff"
        patch_text = patch.read_text(encoding="utf-8") if patch.is_file() else ""
        if patch_text.strip():
            if _GITLINK_RE.search(patch_text):
                # Same gitlink fail-closed as rebuild_for_gate (#296 review round 2):
                # plain `git apply` exits 0 while skipping the gitlink, so this tree
                # would carry the wrong submodule revision. Decline the overflow; the
                # caller falls through to rebuild_for_gate, which raises the loud
                # WorktreeError → the fail-closed gating red.
                overflow_remove(primary, ovf)
                return None
            if _apply(ovf, patch) != 0:
                overflow_remove(primary, ovf)  # patch didn't apply → not this bundle's build
                return None
        if record is not None:
            record["base"] = base  # the commit this tree was built on (#1040)
        return ovf
    except Exception:  # noqa: BLE001 — overflow is best-effort; fall back to the heal
        overflow_remove(primary, ovf)
        return None


def for_publish(d: Path, primary: Path, base_commit: str) -> Path:
    """Materialize an EPHEMERAL ``base_commit + patch.diff`` tree for the pre-push
    host-CI gate (``[gates] host_ci``, issue #311); the caller MUST tear it down with
    ``overflow_remove(primary, tree)`` once the commands have run.

    Deliberately NOT the lane reconstruction (:func:`rebuild_for_gate`): the lane is
    warm and never fetches — a Check gate must attest the base Do built against —
    while publish's push step fetches and builds the branch on the CURRENT base, so a
    lane-based pre-push run can certify a stale base and let publish push a tree the
    declared CI never saw. Publish therefore fetches, resolves the exact commit its
    push will build on, and hands that SHA here; this only materializes it. An
    ephemeral sibling tree (the #226 overflow shape, uncapped — exactly one exists,
    removed synchronously) also never disturbs a lane a concurrent Do or gate read may
    own, so no lane lock is needed.

    Fail CLOSED (#296 doctrine): every failure raises :class:`WorktreeError` with the
    reason — the pre-push gate must refuse rather than run against the wrong tree or
    let publish push content the declared CI never saw.
    """
    if not (primary / ".git").exists():
        raise WorktreeError(
            f"{d.name}: {primary} is not a git checkout — cannot materialize the "
            "tree the push would publish for the host-CI gate")
    ovf = _overflow_path(primary)
    _git(primary, "worktree", "prune")  # drop admin entries for any vanished trees first
    if _git(primary, *_FULL, "worktree", "add", "--force", "--detach", str(ovf),
            base_commit) != 0:
        raise WorktreeError(
            f"{d.name}: could not create a worktree at {base_commit[:12]} for the "
            "host-CI gate — the pinned base commit must be materializable")
    try:
        # What the add checked out is checked as the gate read checks it, and the patch goes
        # on reading no object from the shared store (#1052): a builder may have put other
        # content under an id the base, or a binary hunk of the patch, names.
        base = _commit_id(primary, base_commit)
        if why := (_not_base(ovf, base) if base is not None
                   else f"{base_commit} names no commit git can read"):
            raise WorktreeError(
                f"{d.name}: the tree at {base_commit[:12]} for the host-CI gate is not that "
                f"commit's tree: {why}")
        patch = d / "patch.diff"
        patch_text = patch.read_text(encoding="utf-8") if patch.is_file() else ""
        if patch_text.strip():
            if _GITLINK_RE.search(patch_text):
                # Same gitlink fail-closed as rebuild_for_gate (#296 review round 2):
                # plain `git apply` exits 0 while skipping the gitlink, so this tree
                # would carry the wrong submodule revision under a green run.
                raise WorktreeError(
                    f"{d.name}: patch.diff changes a submodule gitlink (mode 160000), "
                    "which this reconstruction cannot materialize — `git apply` would "
                    "silently skip it and a green would certify the wrong submodule "
                    "revision (#296)")
            if _apply(ovf, patch) != 0:
                raise WorktreeError(
                    f"{d.name}: patch.diff does not apply onto the fetched base "
                    f"{base_commit[:12]} — the base advanced past the fix; "
                    "rebase/re-Check the bundle, then retry")
    except WorktreeError:
        overflow_remove(primary, ovf)
        raise
    return ovf


def for_gate(d: Path, cfg: Config,
             hold: contextlib.ExitStack | None = None, *, patch_file: Path | None = None,
             base_commit: str | None = None,
             record: dict | None = None) -> tuple[Path | None, Path | None]:
    """Resolve the worktree a gate should read for bundle ``d`` (issues #226, #296).

    Returns ``(worktree_path, overflow_primary)``:
    * ``worktree_path`` is the tree to run the gate in (or None → run in the primary
      checkout, as when isolation is off — same fallback :func:`rebuild_for_gate` uses); and
    * ``overflow_primary`` is non-None ONLY when ``worktree_path`` is an ephemeral overflow
      tree the caller MUST tear down (``overflow_remove(overflow_primary, worktree_path)``)
      once the gate has run.

    The lane is a warm *checkout* cache, never a trusted *content* cache (#296): even when
    this bundle owns it, the gate read reconstructs ``base + patch.diff`` via
    :func:`rebuild_for_gate` — an owner stamp attests what Do intended, not what the tree
    is, and a standby-interrupted re-populate left a stale tree under a correct-looking
    stamp. A lane owned by a DIFFERENT bundle still prefers an overflow tree (with overflow
    enabled and under the cap) over clobbering a lane whose Do may be mid-flight; a failed
    overflow create falls through to the reconstruction, which fails closed
    (:class:`WorktreeError`) rather than hand the gate a mismatched tree.

    Touching the lane requires the :func:`lane_lock` (#296 review) — an in-flight Do (or
    another gate run) holding it means the tree is LIVE, and reconstruction would destroy
    its work; the lock is tried non-blocking and a busy lane raises. Pass ``hold`` (an
    ``ExitStack``) to keep the lock for the whole gate run — gates do, so a concurrent
    reconstruction can't clean their outputs mid-command; without it the lock guards only
    the reconstruction itself (direct/test callers). The overflow spill path never locks
    the lane — it never touches it. ``patch_file`` / ``base_commit`` / ``record`` pin the
    tree on either path (#1040): see :func:`rebuild_for_gate`."""
    if not cfg.worktree:
        return None, None
    tgt = _target(d, cfg)
    if tgt is None:
        return None, None
    primary, base_ref = tgt
    wt = _wt_dir(primary)
    # Handed on only when given, so an unpinned read makes exactly today's calls.
    pin = {k: v for k, v in (("patch_file", patch_file), ("base_commit", base_commit),
                             ("record", record)) if v is not None}
    # Foreign-owned lane: prefer an overflow tree over mutating a lane another bundle may
    # still want — but only up to the configured cap. The count-check and the create are
    # held under one lock so concurrent Check threads can't both pass the cap before either
    # dir exists (#241); the gate itself runs after this returns, so gates still execute
    # concurrently — only the brief reservation serializes.
    lane_owner = owner_of(wt) if (wt / ".git").exists() else None
    if lane_owner is not None and lane_owner != d.name and cfg.overflow > 0:
        with _ovf_cap_lock:
            ovf = (_overflow_create(d, primary, base_ref, **pin)
                   if len(_overflow_dirs(primary)) < cfg.overflow else None)
        if ovf is not None:
            print(f"worktree: {d.name} gate read spilled to an overflow tree {ovf.name} "
                  f"(lane owned by {lane_owner})", file=sys.stderr)
            return ovf, primary
    if hold is not None:
        hold.enter_context(lane_lock(d, cfg, wait=False))
        return rebuild_for_gate(d, cfg, **pin), None
    with lane_lock(d, cfg, wait=False):
        return rebuild_for_gate(d, cfg, **pin), None


def commit_of(d: Path, cfg: Config, ref: str) -> str | None:
    """The commit ``ref`` names in bundle ``d``'s target checkout, or None (no git target,
    or it does not resolve). The settled round (#1040) pins the per-fix verifier to it, so
    both of a round's passes reset to one base however far the ref moves between them."""
    tgt = _target(d, cfg)
    return None if tgt is None else _commit_id(tgt[0], ref)
