"""The publisher leaf's confinement: the environment it starts with, the git it may run,
the copy of the target it is handed instead of the checkout (issues #931, #932), and the
Claude Code sandbox policy a claude publisher runs under (issue #929).

This is the trust boundary of publish, set out in the comment below. It is a module of its
own so that it can be reviewed and imported without the leaf logic around it (#1195, #505
§1): ``leaves`` runs the publisher leaf with it and imports every name back, and ``sweep``
removes the copies a killed driver leaves behind. It depends on neither ``leaves`` nor
``publish`` when it loads: ``publish``, which imports ``leaves``, is imported only inside
the two functions that call it.
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

from . import handoff, leaf_confine
from .config import Config, LeafConfig
from .do_safety import _inside, _plain


# ----------------------------------------------------------------------------
# The trust boundary is the accept path (issue #931): the driver, not a model, pushes and
# opens the PR, and everything this leaf reads is downstream of tracker text and of the
# builder. So it is not HANDED a forge or git credential that could make a publish real:
# no `gh` login (not in its environment, not in a config file, not in the OS keyring), no
# git credential, and no git transport to push or fetch with. Nor is it handed the target
# checkout, whose `origin` the driver pushes to: it is granted a disposable clone with no
# remote, or nothing (issue #932, :func:`_publisher_copy`). Everything else the CLI PROCESS
# inherits is left exactly as the parent has it, its own login, a cloud's keys and HOME
# among them: that is how it logs in.
#
# What the model runs or reads is another matter (issue #929). A claude publisher runs under
# a seeded, fail-closed Claude Code sandbox (:func:`_publisher_policy`, the end of this file)
# that withholds every inherited variable not on a short keep-list from its commands, denies
# the credential files the harness names to them and to the Read tool, and denies writing to
# what is there at launch and later runs with the operator's environment. Not to a NEW file
# that something later runs, nor to a credential file the named list misses
# (docs/03-plan.md, "The sandbox around a claude publisher"). A publisher the driver cannot
# show to be confined is not started; `[leaves.publisher] sandbox = false` is the way out.
#
# Any other family, and a claude one with that way out taken, runs under none of it. For
# those the drop and the scrub below are a narrowing of default reach, not a sandbox: a
# deliberate re-point (`unset GH_CONFIG_DIR DBUS_SESSION_BUS_ADDRESS`, a config path under
# HOME) still reaches the operator's login. Nor is the target checkout protected from them:
# such a leaf can still reach it by its path, and local git needs no transport, so it can
# write config or hooks there. Publish's own later git calls would run those, so publish
# refuses a checkout where they changed while a publisher session was open (#933,
# ``checkout_baseline``). docs/03-plan.md, STOP discipline.
# ----------------------------------------------------------------------------
#: Inherited keys the publisher leaf never holds: the SSH agent's; the D-Bus starter's,
#: whose address can name the session bus :func:`_publisher_scrub_env` cuts off; the forge
#: tokens a CI job may carry under names outside the prefixes below (GitLab's `GL_TOKEN`
#: and job token, a GitHub Actions runner's OIDC-request and runtime tokens), which the
#: reviewer's sandbox denies as well (:data:`_DENIED_ENV_VARS`); and an inherited
#: `PDCA_TARGET` / `PDCA_WORKTREE`, which the operator's shell may carry and which could
#: name the real checkout (:func:`run_publish` sets `PDCA_TARGET` to the copy, if any).
_PUBLISHER_DROP_NAMES = frozenset({"SSH_AUTH_SOCK", "SSH_AGENT_PID", "SSH_ASKPASS",
                                   "SSH_ASKPASS_REQUIRE", "DBUS_STARTER_ADDRESS",
                                   "DBUS_STARTER_BUS_TYPE", "GL_TOKEN", "CI_JOB_TOKEN",
                                   "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_RUNTIME_TOKEN",
                                   "PDCA_TARGET", "PDCA_WORKTREE"})
#: Whole groups it never holds: each forge CLI's settings and tokens, and all of git's.
#: `GIT_CONFIG_COUNT` / `GIT_CONFIG_PARAMETERS` could name a credential helper behind the
#: empty config files, and `GIT_DIR` could re-point a `git -C` call at another repository.
#: :func:`_publisher_scrub_env` sets back the few it wants set. These two lists are the
#: whole rule for a name that is an identifier: one under any other name is never dropped,
#: only withheld from a claude publisher's commands (:func:`_publisher_policy`). docs/03-plan.md
#: (STOP discipline) spells them out for the operator, who reads them to learn why a key
#: vanished: change the two together.
_PUBLISHER_DROP_PREFIXES = ("GIT_", "GH_", "GITHUB_", "GITLAB_", "GLAB_", "BITBUCKET_",
                            "GITEA_", "FORGEJO_")
#: The oldest git that honours ``GIT_CONFIG_GLOBAL`` / ``GIT_CONFIG_SYSTEM`` (2.32.0;
#: ``GIT_CONFIG_COUNT`` came in 2.31.0). An older git ignores them and reads the operator's
#: ``~/.gitconfig``, credential helper included, so the publisher leaf is not started on
#: one (:func:`_publisher_git_refusal`).
_PUBLISHER_MIN_GIT = (2, 32)
#: The one line ``git --version`` prints, whole: ``git version`` and the version git's build
#: stamps in. That is MAJOR.MINOR.PATCH, each of one to nine ASCII digits, then any
#: dot-separated words a release candidate, a dev build or a vendor adds
#: (``2.53.0.rc1.12.gabcdef0``, ``2.47.1.windows.1``), then at most one note in parentheses
#: (``2.39.5 (Apple Git-154)``). Anything else (``2.53garbage``, ``2.53``, a second line, a
#: number of ten digits or more) is a version that can't be read. No git prints a longer
#: number, and the bound keeps each one far under the digit limit Python's ``int()`` has
#: (4,300 by default, 640 at the lowest it can be set): past it ``int()`` raises, and
#: publish would crash instead of refusing.
_GIT_VERSION_LINE = re.compile(
    r"git version ([0-9]{1,9})\.([0-9]{1,9})\.[0-9]{1,9}"
    r"(?:\.[0-9A-Za-z]+)*(?: \([^()\n]+\))?")
#: The extensions cmd.exe tries for a bare command name when Windows has no ``PATHEXT``.
_CMD_PATHEXT = ".COM;.EXE;.BAT;.CMD"
#: The publisher's copy (:func:`_publisher_copy`) is a clone inside a directory of its own,
#: ``<checkout>.pdca-publish-<pid>-<random>``, beside the checkout; ``<pid>`` is the driver
#: that made it. The driver writes the marker file into that directory BEFORE it clones,
#: and removes it LAST (:func:`_remove_publisher_copy`). Both are single-sourced for the
#: footprint sweep (``sweep._publisher_copies``): a driver killed outright (SIGKILL, a
#: closed terminal) cannot remove its copy, even halfway through the clone, and one whose
#: removal stops partway leaves the rest, so the sweep removes a marked directory once
#: that pid is gone.
PUBLISH_COPY_INFIX = ".pdca-publish-"
PUBLISH_COPY_MARKER = "pdca-publish-copy"


def _publisher_drop_keys() -> tuple[str, ...]:
    """The inherited keys a publisher leaf must not hold: each one named in
    :data:`_PUBLISHER_DROP_NAMES` or under :data:`_PUBLISHER_DROP_PREFIXES`, and nothing
    else.

    A name is all there is to go on, so this narrows what the leaf's process is handed rather
    than proving it clean: a forge token under a name in neither list
    (``HOMEBREW_GITHUB_API_TOKEN``) still reaches it, and so does every credential that is
    not the forge's or git's — the model CLI's own login among them, which the leaf needs.
    What a claude publisher's COMMANDS get of all that is not decided here: its policy
    withholds every one of those names from them (:func:`_publisher_policy`, #929).
    """
    return tuple(name for name in os.environ
                 if name in _PUBLISHER_DROP_NAMES
                 or name.startswith(_PUBLISHER_DROP_PREFIXES))


def _publisher_scrub_env(scratch: Path) -> dict[str, str]:
    """The keys that point the publisher's ``gh``, ``glab`` and ``git`` away from the
    operator's login and config, backed by empty directories and an empty file under
    ``scratch``. Set over the drop (:func:`_publisher_drop_keys`), so they are the only
    ``GIT_*`` / ``GH_*`` / ``GLAB_*`` keys the leaf holds."""
    env = _publisher_scrub_values(scratch)
    for name in ("GH_CONFIG_DIR", "GLAB_CONFIG_DIR"):
        Path(env[name]).mkdir()
    Path(env["GIT_CONFIG_GLOBAL"]).touch()
    return env


def _publisher_scrub_values(scratch: Path) -> dict[str, str]:
    """What :func:`_publisher_scrub_env` sets, with nothing made on disk: a confined
    publisher's policy asks which keys these are (:func:`_publisher_keeps`)."""
    git_config = scratch / "gitconfig-empty"
    return {
        # A session bus that does not exist. With no token in its environment or config,
        # gh (and glab) asks the OS keyring — the Secret Service on the session bus —
        # which is where `gh auth login` keeps the token on most Linux desktops. Every
        # D-Bus client takes this address first and never falls back, so nothing in the
        # leaf reaches the operator's bus. Dropping the key is not enough: gh then finds
        # /run/user/<uid>/bus by itself, whatever XDG_RUNTIME_DIR says.
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={scratch / 'no-session-bus'}",
        "GH_CONFIG_DIR": str(scratch / "gh-config"),
        "GLAB_CONFIG_DIR": str(scratch / "glab-config"),
        "GIT_CONFIG_GLOBAL": str(git_config),
        "GIT_CONFIG_SYSTEM": str(git_config),
        "GIT_CONFIG_COUNT": "0",
        "GIT_SSH_COMMAND": "false",
        "GIT_ASKPASS": "false",
        "GIT_TERMINAL_PROMPT": "0",
        # An empty allow-list, so git refuses every transport by name. Not the network:
        # git's HTTP layer reads $HOME/.netrc itself, with no config to turn that off, and
        # HOME stays (the model CLI's own login lives there). Not `file`: a local path is a
        # transport too, so `git push <path> …` cannot write refs into another repository
        # on this disk. And no remote helper under any name (`ext::<command>`,
        # `<name>::<address>`, a URL scheme git does not know, `remote.<name>.vcs`), so an
        # installed helper with a login of its own is out of reach as well. Not "none":
        # git reads the list as names and would look up a helper called `none`. The one
        # name an empty list lets through is the empty one (`::<address>`), for which git
        # runs `git-remote-`; git ships no such program, and one the leaf writes there is
        # its own code, handed nothing by git. Reading the granted copy (log, diff, blame,
        # show) is local git and uses no transport; the driver builds that copy with
        # `file` allowed before the leaf starts (:func:`_publisher_copy`). Local writes
        # need no transport either, so this does NOT protect the real checkout, which the
        # leaf can still reach by its path, from `git -C <checkout> config …` or a
        # planted hook. Publish refuses one where that happened (#933).
        "GIT_ALLOW_PROTOCOL": "",
    }


def _writable(path: str) -> None:
    """Make ``path`` its owner's to remove again: no BSD file flags (``chflags``, where
    there are any) and mode 0700, which on Windows clears the read-only attribute.

    Never a symlink (it would change the link's target), and never a file with another
    name elsewhere: a hard link shares its mode and flags, so the change would land on
    that other file too (a checkout's object, should a leaf link one into its copy). An
    unlink on POSIX asks only the directory, so such a file still goes there; on Windows a
    read-only one stays, and the caller reports it."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or (not stat.S_ISDIR(st.st_mode) and st.st_nlink > 1):
        return
    with contextlib.suppress(AttributeError, OSError):
        os.chflags(path, 0)
    os.chmod(path, stat.S_IRWXU)


def _unlink_writable(path: str) -> None:
    """``os.unlink`` of a file or a symlink (never followed). Refused, it makes its
    directory and the entry writable (:func:`_writable`) and unlinks once more."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except PermissionError:
        _writable(os.path.dirname(path))
        _writable(path)
        os.unlink(path)


def _rmtree_writable(path: str) -> None:
    """:func:`shutil.rmtree` of the directory ``path``, which follows no symlink. Refused
    (Git for Windows makes its object files read-only, and a leaf can make anything in
    its copy read-only), it makes what is left writable (:func:`_writable`), as
    :class:`tempfile.TemporaryDirectory` does for its own, and removes it once more.
    Any other failure, or a second refusal, is raised."""
    try:
        shutil.rmtree(path)
    except PermissionError:
        _writable(path)
        for root, dirs, files in os.walk(path):     # top-down: a directory is opened up
            for name in dirs + files:               # before os.walk reads it
                with contextlib.suppress(OSError):
                    _writable(os.path.join(root, name))
        shutil.rmtree(path)


def _remove_publisher_copy(holder: Path) -> str | None:
    """Remove ``holder``, the directory a publisher copy sits in (:func:`_publisher_copy`),
    with everything in it: the clone and whatever else a leaf left there first, the marker
    (:data:`PUBLISH_COPY_MARKER`) LAST. So a removal that stops partway (an entry that will
    not go, as a file another process holds open on Windows; a process killed mid-removal)
    leaves the marker beside what is left, and the sweep can still prove the directory the
    harness's and finish the job. None once ``holder`` is gone; else what stopped it, for
    the caller to report. Nothing is followed: in ``holder``'s place a symlink (or a file)
    is unlinked itself, and inside it :func:`_rmtree_writable` follows none."""
    try:
        if holder.is_symlink() or not holder.is_dir():
            holder.unlink(missing_ok=True)
            return None
        _writable(str(holder))                    # mkdtemp's 0700, should a leaf change it
        with os.scandir(holder) as entries:
            rest = [entry for entry in entries if entry.name != PUBLISH_COPY_MARKER]
        for entry in rest:
            if entry.is_dir(follow_symlinks=False):
                _rmtree_writable(entry.path)
            else:
                _unlink_writable(entry.path)
        _unlink_writable(str(holder / PUBLISH_COPY_MARKER))
        holder.rmdir()
    except OSError as exc:
        return str(exc) or type(exc).__name__
    return None


def _discard_publisher_copy(holder: Path) -> None:
    """:func:`_remove_publisher_copy`, saying on stderr what it could not remove."""
    left = _remove_publisher_copy(holder)
    if left:
        print(f"leaves: could not remove all of {holder}, the publisher leaf's copy "
              f"({left}); `pdca sweep` removes what is left once this process (pid "
              f"{os.getpid()}) has exited, as its marker is the last thing removed",
              file=sys.stderr)


def _publisher_copy(d: Path, cfg: Config, env: dict[str, str] | None,
                    git_exe: str | None, workdir: Path) -> Path | None:
    """A disposable local clone of ``d``'s target checkout for the publisher leaf to cite,
    or None (issue #932).

    ``git clone --no-checkout --no-hardlinks`` of the primary checkout into a fresh
    ``mkdtemp`` directory BESIDE it, every remote removed, and HEAD detached at the commit
    that the ref :func:`publish.cut_base` names resolves to in the primary. The objects are
    copied, not hardlinked as a local clone would have them: a hard link is the same file,
    so a mode the leaf (or the removal below) set on the copy's would be set on the
    checkout's. Nothing is fetched from a remote: that is the base as the primary last
    fetched it. Publish fetches again before it commits, so the copy can be behind the
    commit the PR is built on. A shallow primary clones over git's transport, which carries
    its branches but not a remote-tracking ref that has moved past them, so a commit the
    clone lacks is fetched from the primary by its hash, grafted where the primary is:
    never deeper than the primary holds it. A partial-clone primary can lack objects of
    that commit's tree (blobs it never needed), and git's checkout reports a missing blob
    yet exits 0, so a copy missing any object of the commit is refused, never handed over.
    ``patch.diff`` is applied UNCOMMITTED on top, with nothing staged, so plain ``git diff``
    (``--stat`` too) shows the whole change: every path it adds is intent-to-add, and in
    the place of a submodule it adds or bumps stands a repository that names the patch's
    commit and holds nothing else. Identity and signing are pinned in the copy's own
    config, as :func:`_reviewer_repo` pins its copy.

    The clone is ``<holder>/<checkout name>``. ``<holder>`` is
    ``<checkout>.pdca-publish-<pid>-<random>`` and holds :data:`PUBLISH_COPY_MARKER`,
    written before git touches the disk and removed after everything else
    (:func:`_remove_publisher_copy`), so whenever this process stops, what it leaves is
    provably the harness's and the sweep can remove it. The caller removes ``<holder>``
    (the returned path's parent) once the leaf returns. A copy this function does not
    return (a failed step, or Ctrl-C mid-build) it removes itself.

    None means the leaf is handed no target at all. A bundle with no patch, or whose target
    is not checked out on this disk, has nothing to ground on: None, silently. Every other
    None fails closed with one stderr note naming the ref: publish cuts no branch for the
    bundle, there is no git to build with, the ref does not resolve, git cannot read the
    checkout (in git's own words), the copy is incomplete, or the patch does not apply.
    Unlike :func:`_reviewer_repo`, there is no fallback to the real checkout.

    Every step runs ``git_exe``, the git the caller's version check asked, by its absolute
    path (None: there is none), and from ``workdir``, where the check asked it and the
    leaf starts, with ``-C`` naming the directory the step works in. Never a bare ``git``,
    and never from the checkout or the copy: a relative PATH entry is read in a program's
    own directory, and a version manager's shim picks its git by that directory, so either
    could hand a step there another program, the checkout's own or one the patch adds.
    And each runs under ``env``, the environment the leaf starts with (None: this
    process's own), so the operator's git config, hooks and credential helpers play no
    part, with one difference: `file`, the transport the clone and the shallow fetch read
    the primary through, is allowed here and not in the leaf (:func:`_publisher_scrub_env`).
    That holds only for a git that honours the scrub's empty config files, so the caller
    refuses an older one before this runs (:func:`run_publish`,
    :func:`_publisher_git_refusal`).
    """
    patch = d / "patch.diff"
    try:
        if not patch.is_file() or not patch.read_text(encoding="utf-8").strip():
            return None
    except (OSError, UnicodeDecodeError):
        return None
    primary = _primary_checkout(d, cfg)
    if primary is None:
        return None
    from . import publish  # lazy: publish imports leaves, avoid an import cycle
    # Every path handed to git below is a path, never a pattern (`*`, `:(glob)`).
    build_env = {**(os.environ if env is None else env), "GIT_ALLOW_PROTOCOL": "file",
                 "GIT_LITERAL_PATHSPECS": "1"}

    def run(where: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([str(git_exe), "-C", str(where), *args],
                              cwd=os.path.abspath(workdir), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace",
                              env=build_env)

    def said(done: subprocess.CompletedProcess) -> str:
        # What git says went wrong: its first `fatal:` / `error:` line, else its first
        # line. The lines after it are advice for another setup (`git config --global …`,
        # a file the empty config here never reads), and the note stays one line.
        lines = [line.strip() for line in done.stderr.splitlines() if line.strip()]
        return next((line for line in lines if line.startswith(("fatal:", "error:"))),
                    lines[0] if lines else "")

    def git(where: Path, *args: str) -> str:
        done = run(where, *args)
        if done.returncode != 0:
            raise OSError(f"git {args[0]}: {said(done) or 'failed'}")
        return done.stdout

    ref = "the base publish cuts from"
    holder: Path | None = None
    built = False
    try:
        cut = publish.cut_base(cfg, d)
        if cut is None:
            raise OSError("publish cuts no branch for this bundle: no usable target base, "
                          "or a `Stacks on` prerequisite with no published branch yet")
        ref = cut[1]
        if git_exe is None:
            raise OSError("there is no git on the leaf's PATH to build it with")
        if not (primary / ".git").exists():
            raise OSError("not a git checkout")
        resolved = run(primary, "rev-parse", "--verify", "--quiet", "--end-of-options",
                       f"{ref}^{{commit}}")
        sha = resolved.stdout.strip()
        if resolved.returncode != 0 or not sha:
            # `--quiet` keeps a ref that is not there silent, so anything git says is
            # another failure: a checkout owned by another user, one git cannot read.
            raise OSError(f"git rev-parse: {said(resolved)}" if said(resolved) else
                          "that ref does not resolve to a commit in the checkout")
        holder = Path(tempfile.mkdtemp(
            prefix=f"{primary.name}{PUBLISH_COPY_INFIX}{os.getpid()}-", dir=primary.parent))
        # Marked as the harness's before the clone, so the sweep can tell it from a
        # stranger's directory however early this process is killed.
        (holder / PUBLISH_COPY_MARKER).write_text(
            f"publisher leaf's copy of {primary} for {d.name}, made by pid {os.getpid()}\n",
            encoding="utf-8")
        dest = holder / primary.name
        git(primary.parent, "clone", "-q", "--no-checkout", "--no-hardlinks", str(primary),
            str(dest))
        for remote in git(dest, "remote").split():
            git(dest, "remote", "remove", remote)
        if run(dest, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}").returncode:
            # A shallow primary's clone holds its branches only. Fetch the one commit by
            # its hash, from the primary, never a remote: no deeper than the primary has
            # it, and `--update-shallow` records the graft, or its history is unreadable.
            git(dest, "fetch", "-q", "--no-tags", "--update-shallow", str(primary), sha)
        # Every object of the commit, or no copy. `--missing=print` lists what the copy
        # lacks as `?<id>` and fetches nothing; the copy has no remote to fetch from.
        missing = [line[1:] for line in git(dest, "rev-list", "--objects", "--no-walk",
                                            "--missing=print", sha).splitlines()
                   if line.startswith("?")]
        if missing:
            raise OSError(f"the checkout lacks {len(missing)} object(s) of {sha}, such as "
                          f"{missing[0]} (a partial clone that never fetched them)")
        git(dest, "checkout", "-q", "--detach", sha)
        for key, value in (("user.name", "pdca-publisher"),
                           ("user.email", "pdca-publisher@localhost"),
                           ("commit.gpgsign", "false")):
            git(dest, "config", key, value)
        # Uncommitted, and whole in plain `git diff`: `--index` stages the patch, then the
        # mixed reset unstages it, keeping every path the patch ADDS (a new file, a
        # rename's new name) in the index as intent-to-add. A plain work-tree apply leaves
        # those untracked, so `git diff` would show only the files the patch edits.
        git(dest, "apply", "--index", str(patch.resolve()))
        # A submodule the patch adds or bumps is a gitlink, a commit, which `git diff`
        # reads off the work tree as the commit the repository at its path has checked
        # out. The copy has none of the submodule's objects, and the reset would leave an
        # added one an intent-to-add FILE, which `git diff` shows deleted, and a bumped one
        # at the base's commit, which it does not show at all. So in each one's place
        # stands a repository holding just a HEAD that names the patch's commit, and an
        # added one is marked intent-to-add as what it is. Each gitlink the patch staged is
        # read first (`diff-index -z`: `:<old mode> <new mode> <old> <new> <status>`, then
        # the path).
        raw = git(dest, "diff-index", "--cached", "-z", "HEAD").split("\0")
        links = [(meta.split(), path) for meta, path in zip(raw[0::2], raw[1::2])
                 if meta.split()[1:2] == ["160000"]]
        git(dest, "reset", "-q", "--intent-to-add")
        hashes = git(dest, "rev-parse", "--show-object-format").strip() if links else ""
        for meta, path in links:
            added = meta[0] == ":000000"
            if added:              # the reset's intent-to-add file, which `add -N` keeps
                git(dest, "update-index", "--force-remove", "--", path)
            git(dest, "init", "-q", "--template=", f"--object-format={hashes}",
                str(dest / path))
            (dest / path / ".git" / "HEAD").write_text(meta[3] + "\n", encoding="utf-8")
            if added:
                git(dest, "add", "-N", "-f", "--", path)
        if links:
            # Nothing is inside a stand-in to look at, and git asked to look (a status
            # inside it) fails outright, so diff and status are told not to, here and over
            # what `.gitmodules` says for each stand-in (`ignore = none`, say).
            git(dest, "config", "diff.ignoreSubmodules", "dirty")
            named = run(dest, "config", "-f", ".gitmodules", "-z", "--get-regexp",
                        r"^submodule\..*\.path$")
            stood = {path for _meta, path in links}
            for entry in named.stdout.split("\0") if named.returncode == 0 else []:
                key, _, value = entry.partition("\n")
                if value in stood:
                    git(dest, "config", key.removesuffix(".path") + ".ignore", "dirty")
        built = True
        return dest
    except Exception as exc:  # noqa: BLE001 — no copy is a grounding loss, never fatal
        print(f"leaves: no copy of {primary} at {ref} for the publisher leaf ({exc}); it "
              "runs with no target grant and no $PDCA_TARGET, never on the real checkout",
              file=sys.stderr)
        return None
    finally:
        # A copy that is not handed back goes here, whatever stopped it: a failed step, or
        # Ctrl-C during the clone, checkout or apply. KeyboardInterrupt is not an
        # Exception, so the handler above lets it through and it carries on up once this
        # has run.
        if holder is not None and not built:
            _discard_publisher_copy(holder)


def _publisher_gits(env: dict[str, str] | None, cwd: str) -> list[str]:
    """Each program the publisher leaf's shell may run for a bare ``git``: for each way a
    shell looks that name up on the leaf's PATH, the first match, none listed twice.
    ``env`` and ``cwd`` are as for :func:`_publisher_git_refusal`; a relative or empty PATH
    entry is read against ``cwd``, as the leaf's own lookup reads it.

    A POSIX shell takes the first file named ``git``, as exec does. Windows has two other
    lookups: cmd and PowerShell take the first ``git`` plus an extension from ``PATHEXT``,
    tried in its order (``git.exe``, ``git.cmd``), and Git Bash, the shell Claude Code runs
    commands in there, takes the first ``git`` or ``git.exe``. Which shell the leaf gets is
    up to its CLI, so the git each lookup finds is asked. This keys on the environment's
    ``PATHEXT``, which Windows always sets (cmd's own default stands in if it is unset),
    rather than on ``os.name``: a Cygwin or MSYS2 Python calls itself POSIX and still runs
    Windows' ``git.exe`` for ``git``. Without a ``PATHEXT`` no shell runs a ``git.exe`` for
    ``git``, so none is asked. That matters under WSL, which puts Windows' own ``git.exe``
    on the PATH: refusing over it (old, or not runnable with interop off) would stop
    publish for a git the leaf never runs. The tests drive the Windows lookups on a POSIX
    host by handing the leaf a Windows ``PATHEXT``; the two ``os.name == "nt"`` branches
    have no native Windows run behind them (docs/03-plan.md lists that residual)."""
    dirs = [os.path.join(cwd, entry) for entry in os.get_exec_path(env)]
    pathext = ((os.environ if env is None else env).get("PATHEXT")
               or (_CMD_PATHEXT if os.name == "nt" else ""))
    exts = [ext for ext in pathext.split(";") if ext]
    lookups = [] if os.name == "nt" else [("git",)]
    if exts:
        # Windows ignores case, and PATHEXT spells `.EXE` where the file is `git.exe`: try
        # both spellings, so a case-sensitive file system matches as well.
        lookups += [tuple(dict.fromkeys(f"git{c}" for ext in exts
                                        for c in (ext.lower(), ext))),
                    ("git", "git.exe")]

    def first(names: tuple[str, ...]) -> str | None:
        for found in (os.path.join(d, name) for d in dirs for name in names):
            if (os.path.exists(found) and os.access(found, os.X_OK)
                    and not os.path.isdir(found)):
                return found
        return None

    return list(dict.fromkeys(git for git in map(first, lookups) if git))


def _publisher_git_refusal(env: dict[str, str] | None, cwd: Path) -> str | None:
    """Why the publisher leaf must not start with the git it would run, or None when it
    may. ``env`` is the whole environment the leaf starts with (:func:`_leaf_env`: the
    drop, the scrub keys and the handoff keys included; None is this process's own, as the
    leaf inherits it then) and ``cwd`` the directory it starts in. Its git is what the
    leaf's shell runs for a bare ``git`` on that PATH — on Windows, ``git.exe`` and its kin
    (:func:`_publisher_gits`) — and each one is asked for its version there, with that
    environment: a wrapper or a version manager's shim (asdf, mise) that picks the git by
    its directory or by its environment answers as it will answer the leaf. What this
    cannot see is a change the leaf's own CLI makes for the shell it runs commands in (a
    PATH rebuilt from the operator's shell profile, a variable of its own): a git reached
    only that way is not asked.

    A git older than 2.32 ignores ``GIT_CONFIG_GLOBAL`` / ``GIT_CONFIG_SYSTEM``, so it
    would still read the operator's ``~/.gitconfig`` — and ``git credential fill`` would
    reach the credential helper named there. Fails closed: a ``git --version`` that fails,
    or that prints anything but git's own one line (:data:`_GIT_VERSION_LINE`), counts as
    too old. No git at all is fine: there is no git to reach a helper with."""
    base = os.path.abspath(cwd)
    for git in _publisher_gits(env, base):
        try:
            ran = subprocess.run([git, "--version"], cwd=base, env=env,
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                 errors="replace", timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            said = f"could not be asked its version ({exc})"
        else:
            out = ran.stdout.removesuffix("\n")
            line = _GIT_VERSION_LINE.fullmatch(out)
            if (ran.returncode == 0 and line
                    and (int(line[1]), int(line[2])) >= _PUBLISHER_MIN_GIT):
                continue
            shown = repr(out if len(out) <= 80 else out[:80] + "...")
            if ran.returncode != 0:
                said = f"--version failed (exit {ran.returncode})"
            elif not out:
                said = "--version printed nothing"
            elif not line:
                said = f"reports {shown}, which is not a version git prints"
            else:
                said = f"reports {shown}"
        return (f"{git} {said}. A git before {'.'.join(map(str, _PUBLISHER_MIN_GIT))} "
                "ignores GIT_CONFIG_GLOBAL and GIT_CONFIG_SYSTEM, so the leaf's git would "
                "still read your ~/.gitconfig and reach the credential helper it names, and "
                "a version that can't be read counts as older")
    return None


# The checkout :func:`_publisher_copy` clones. ``leaves`` resolves the interactive leaves'
# workspace grants with it as well (``_bundle_targets``, ``_known_targets``), so the rule
# that finds a bundle's checkout is written once, here.
def _primary_checkout(d: Path, cfg: Config) -> Path | None:
    """The primary target checkout bundle ``d``'s brief names, or ``None``.

    Resolved the way :func:`_plan_fallback_target` resolves it (``publish._resolve_target``
    → ``publish._checkout_path``, guarded) — deliberately NOT :func:`_reviewer_target`,
    which the interactive band must not reuse: it prefers ``worktree.path()``, and these
    leaves run SERIALLY, so ``lane.current()`` is ``None`` (lane.py:26-28) and
    ``worktree._wt_dir`` (worktree.py:107-112) names the *unsuffixed* ``<name>.pdca-wt``
    — a harness-owned tree left at whatever commit its last user built, owned by no
    bundle, and not the checkout the human has open in front of them.
    :func:`_reviewer_target` also ``git fetch``es for a grounding freshness these leaves
    do not need, against the human's own checkout, on every spawn.

    Best-effort, like every other grounding resolution here: no brief yet, an
    unresolvable target field, or a checkout that is not a directory on this disk ⇒
    ``None``, contributing nothing. The grant is never faked or guessed.
    """
    from . import publish  # lazy: publish imports leaves, avoid an import cycle
    try:
        repo_spec, _base, _slug = publish._resolve_target(d)
        if not repo_spec:
            return None
        p = publish._checkout_path(cfg, repo_spec)
    except Exception:  # noqa: BLE001 — admission is best-effort, never fatal
        return None
    return p if p.is_dir() else None


# ----------------------------------------------------------------------------
# The policy a claude publisher runs under (issue #929). What the model runs and reads is
# downstream of tracker text, and what it writes is published, so nothing it runs or reads may
# hand it a variable of the operator's environment that is not on a short keep-list, or a
# credential file the harness names. Taking a key out of the leaf's process would take it from
# the CLI too, which logs in with one of them, so no list of names to drop can be complete.
# Claude Code's sandbox separates the two: the CLI keeps its environment, its commands do
# not get it. So for variables the rule is deny by default, and no name has to be known as a
# secret. For files it is a named minimum, as for the Check leaves.
# ----------------------------------------------------------------------------
#: What a confined publisher's commands keep of the environment the leaf starts with: what a
#: shell and git need, what `/handoff` finds the session and the bundles by, and the copy of
#: the target. Every other name is withheld from them, any other `PDCA_` one too. Beside
#: these, the keys :func:`_publisher_scrub_env` sets, read off it (:func:`_publisher_keeps`).
_PUBLISHER_KEEP_NAMES = frozenset({"PATH", "HOME", "USER", "LOGNAME", "SHELL", "PWD", "TERM",
                                   "COLORTERM", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TMP",
                                   "TEMP", "VIRTUAL_ENV", handoff.ENV_ROLE, handoff.ENV_STATE,
                                   "PDCA_TARGET", "PDCA_BUNDLE_ROOT"})
_PUBLISHER_KEEP_PREFIXES = ("LC_",)
_PUBLISHER_SCRUB_KEYS = frozenset(_publisher_scrub_values(Path()))
#: A name the policy can list. Claude Code (2.1.358) rejects a whole settings file that lists
#: another, so one like the ``BASH_FUNC_x%%`` of an exported bash function is taken out of the
#: leaf's process instead (:func:`_publisher_unlistable`) and never written.
_ENV_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: Options a publisher's argv may have beside a confined Check leaf's: docs INTEGRATION
#: recommends this one for an interactive leaf. It takes a name or nothing.
_PUBLISHER_OPTIONS = frozenset({"--remote-control"})
#: The sandbox on, and fail-closed: Claude Code refuses to start without a working one, and
#: ignores a command's own request to run outside it.
_PUBLISHER_SANDBOX = {"enabled": True, "allowUnsandboxedCommands": False,
                      "failIfUnavailable": True}
#: The two files the leaf writes: all it may write of its bundle.
_PUBLISHER_TEXTS = ("commit-msg.txt", "pr-description.md")
#: Entries of the instance root denied for writing whether they are there or not: the guard
#: hook runs outside the sandbox on the first's Python and out of the second, and the driver
#: reads the third.
_PUBLISHER_ALWAYS_DENIED = (".venv", ".claude", "pdca.toml")
#: The ALLOW-LIST for the instance's tracked ``.claude/settings.json``, which the leaf loads
#: beside the policy (``--setting-sources project``, which its agent, its guard hook and
#: `/handoff` need). Claude Code merges arrays across the two and runs a hook outside the
#: sandbox, so a setting not listed here could widen the policy. Each name with the type it
#: must have; a dict is an object with only those keys, ``None`` any object, ``[str]`` a list of
#: strings, ``{str: str}`` an object of any keys whose values are strings. What ``env``, ``allow``,
#: ``deny`` and ``additionalDirectories`` hold is looked at beside this
#: (:func:`_publisher_settings`).
_TRACKED_SETTINGS = {
    "$schema": str, "model": str, "attribution": None, "includeCoAuthoredBy": bool,
    "env": {str: str},
    "hooks": {},
    "permissions": {"allow": [str], "deny": [str], "ask": [str], "additionalDirectories": [str]},
    "sandbox": {"enabled": bool, "failIfUnavailable": bool, "allowUnsandboxedCommands": bool,
                "filesystem": {},
                "network": {"allowLocalBinding": bool, "allowedDomains": [str],
                            "deniedDomains": [str]}},
}
#: Names that file's ``env`` may not set, beside those the policy keeps: Claude Code applies it
#: after the driver has read its own environment to check that the policy holds (the first two)
#: and to find the credential files and config dirs it denies (the rest).
_TRACKED_ENV_REFUSED = frozenset({
    *leaf_confine._REFUSED_ENV, *leaf_confine._UNHOOKED_ENV, "HOME", "CLAUDE_CONFIG_DIR",
    leaf_confine._KUBECONFIG_VAR, *(var for var, _, _ in leaf_confine._CREDENTIAL_ENV_PATHS)})
_MOVE_SETTING = ("take it out, or move it to .claude/settings.local.json, which this leaf does "
                 "not load")


class _TrackedSettings(NamedTuple):
    """What the policy takes from the tracked settings (:func:`_publisher_settings`)."""
    env: dict[str, str] = {}         # its `env`: each name is withheld from the commands
    dirs: tuple[Path, ...] = ()      # its `additionalDirectories`: denied for writing


def _claude_publisher(leaf: LeafConfig) -> bool:
    """Whether the driver reads this publisher as Claude Code: family ``claude``, or none and an
    argv that names it, as a Check leaf with no family is read."""
    family = (leaf.family or "").strip().lower()
    return family == "claude" or (not family and leaf_confine._names_claude_code(leaf.argv))


def _publisher_unconfined(cfg: Config) -> str:
    """Why the driver does not confine this publisher, or ``""`` when it does: the opt-out, or a
    family it has no policy for. ``pdca doctor`` and the spawn both ask here."""
    leaf = cfg.publisher
    if _claude_publisher(leaf):
        return "" if cfg.publisher_sandbox else "[leaves.publisher] sandbox = false"
    family = (leaf.family or "").strip()
    why = ("the harness does not confine a publisher "
           + (f"of family {leaf_confine._quoted(family)}" if family else "with no `family` set"))
    if leaf_confine._names_claude_code(leaf.argv):
        why += "; its argv runs Claude Code: set `family = \"claude\"` to have it confined"
    return why


def _publisher_unlistable() -> tuple[str, ...]:
    """The inherited names the policy cannot list (:data:`_ENV_IDENTIFIER`): a confined
    publisher's process does not get them, so its commands do not either."""
    return tuple(name for name in os.environ if not _ENV_IDENTIFIER.fullmatch(name))


def _publisher_keeps(name: str) -> bool:
    """Whether the policy leaves the variable ``name`` to a confined publisher's commands: it is
    on the keep-list, or the scrub sets it. Nothing else may set or withhold such a name. To
    withhold ``GIT_CONFIG_GLOBAL`` would send git back to ``~/.gitconfig``, and another value
    for it would replace the scrub's."""
    return (name in _PUBLISHER_KEEP_NAMES or name.startswith(_PUBLISHER_KEEP_PREFIXES)
            or name in _PUBLISHER_SCRUB_KEYS)


def _beyond(value, allowed, name: str) -> str:
    """Why ``value``, the setting ``name``, is not what ``allowed`` (:data:`_TRACKED_SETTINGS`)
    says it may be, or ``""``. A setting that is not listed passes only when it is empty."""
    if allowed is None or isinstance(allowed, dict):
        if not isinstance(value, dict):
            return f"`{name}` is not an object"
        if allowed == {str: str}:
            odd = next((key for key, held in value.items() if not isinstance(held, str)), None)
            return "" if odd is None else (
                f"its `{name}` sets {leaf_confine._quoted(odd)} to a value that is not a string")
        for key, held in value.items() if allowed is not None else ():
            path = f"{name}.{key}" if name else key
            if key in allowed:
                if why := _beyond(held, allowed[key], path):
                    return why
            elif not leaf_confine._empty(held):
                return (f"it sets {leaf_confine._quoted(path)}, which could widen what the leaf "
                        f"may do: {_MOVE_SETTING}")
        return ""
    if isinstance(allowed, list):
        fits = isinstance(value, list) and all(isinstance(item, str) for item in value)
        return "" if fits else f"`{name}` is not a list of strings"
    return "" if isinstance(value, allowed) else (
        f"`{name}` is not a {'boolean' if allowed is bool else 'string'}")


def _publisher_settings(cfg: Config) -> _TrackedSettings:
    """What the policy takes from the instance's tracked ``.claude/settings.json``, or
    ``ValueError`` / ``OSError`` saying why the leaf cannot run beside that file: it cannot be
    read as settings (:func:`leaf_confine._settings_object`; a missing one is fine), it holds
    something :data:`_TRACKED_SETTINGS` does not list, its ``env`` sets a name the policy keeps
    (:func:`_publisher_keeps`), cannot withhold or depends on, an ``allow`` rule lets the leaf's
    commands write outside the instance root (:func:`leaf_confine._rule_writing_outside`), a
    ``deny`` rule is an exception to others (:func:`leaf_confine._exception_rule`), or an
    ``additionalDirectories`` entry holds the instance root or the bundles, which its write deny
    would cover."""
    src = Path(cfg.root) / ".claude" / "settings.json"
    settings = leaf_confine._settings_object(src)
    if settings is None:
        return _TrackedSettings()
    if why := _beyond(settings, _TRACKED_SETTINGS, ""):
        raise ValueError(f"{src}: {why}")
    env = settings.get("env", {})
    for name in env:
        if not _ENV_IDENTIFIER.fullmatch(name):
            raise ValueError(f"{src}: its `env` sets {leaf_confine._quoted(name)}, which is no "
                             "identifier, so the policy cannot withhold it from the leaf's "
                             f"commands: {_MOVE_SETTING}")
        if name in _TRACKED_ENV_REFUSED:
            raise ValueError(f"{src}: its `env` sets `{name}`, which the driver reads in its own "
                             "environment to build the policy or to check that it holds: "
                             f"{_MOVE_SETTING}")
        if _publisher_keeps(name):
            raise ValueError(f"{src}: its `env` sets `{name}`, which the leaf's commands need as "
                             "the driver has it, so the policy can neither withhold it nor let "
                             f"that file set it: {_MOVE_SETTING}")
    permissions = settings.get("permissions", {})
    if rule := leaf_confine._rule_writing_outside(permissions.get("allow", []), Path(cfg.root)):
        raise ValueError(f"{src}: its `permissions.allow` lists {leaf_confine._quoted(rule)}, "
                         f"{leaf_confine._WRITES_OUTSIDE.format(cfg.root)}: {_MOVE_SETTING}")
    if rule := leaf_confine._exception_rule(permissions.get("deny", [])):
        raise ValueError(f"{src}: its `permissions.deny` lists {leaf_confine._quoted(rule)}, "
                         f"{leaf_confine._TAKES_OUT}: {_MOVE_SETTING}")
    dirs: list[Path] = []
    for entry in permissions.get("additionalDirectories", []):
        found = ([home / entry[2:] for home in leaf_confine._credential_homes()]
                 if entry == "~" or entry.startswith("~/") else [Path(cfg.root) / entry])
        for what, held in (("instance root", cfg.root), ("bundles", cfg.bundle_root)):
            if any(_inside(Path(held), p) for p in found):
                raise ValueError(
                    f"{src}: `permissions.additionalDirectories` lists "
                    f"{leaf_confine._quoted(entry)}, which holds the {what} ({held}). The policy "
                    "denies writing to each directory listed there, and the leaf could not "
                    f"write its two texts: {_MOVE_SETTING}")
        dirs += found
    return _TrackedSettings(env, tuple(dirs))


def _publisher_refusal(cfg: Config) -> str:
    """Why a claude publisher must not start with this configuration, or ``""``: its argv or
    keys (:func:`leaf_confine._seed_undoing_argv`), a variable of the flow's environment (named,
    never its value) or the instance's tracked settings (:func:`_publisher_settings`) could undo
    its policy. Read before anything is built, and by ``pdca doctor``."""
    if why := leaf_confine._seed_undoing_argv(cfg.publisher, _PUBLISHER_OPTIONS, Path(cfg.root)):
        return why
    if why := leaf_confine._unconfinable_env(os.environ):
        return why
    for name, why in leaf_confine._UNHOOKED_ENV.items():
        if os.environ.get(name):
            return (f"the flow's environment sets `{name}`, {why}, so the leaf's guard hook would "
                    "not run; unset it for the flow")
    try:
        _publisher_settings(cfg)
    except (OSError, ValueError) as exc:
        return str(exc)
    return ""


def _publisher_platform_problem(platform: str | None = None) -> str:
    """Why this platform has no Claude Code sandbox at all, or ``""``: it has one on Linux and on
    macOS. Whether Linux's can start here is asked separately (``pdca doctor``'s checks)."""
    platform = platform or sys.platform
    if platform.startswith(("linux", "darwin")):
        return ""
    return f"Claude Code has no sandbox on this platform ({platform})"


def _publisher_not_started(d: Path, why: str) -> None:
    """Say on stderr, in one line, why a claude publisher was not started and the ways out.
    Publish then stops with the two texts missing."""
    said = " ".join(why.split()).rstrip(".")
    print(f"leaves: the publisher leaf is not started: the harness cannot confine it: {said}. "
          "Fix that and publish again. Or write "
          f"{' and '.join(str(d / name) for name in _PUBLISHER_TEXTS)} yourself and publish "
          "again. Or set `[leaves.publisher] sandbox = false` in pdca.toml: the leaf then runs "
          "with no sandbox, and can read your keys and credential files.", file=sys.stderr)


def _publisher_write_denies(d: Path, cfg: Config, policy: Path, state: str,
                            dirs: tuple[Path, ...]) -> list[Path]:
    """Every path a confined publisher's policy denies writing to: ``policy`` itself, each entry
    the instance root, the bundle root and this bundle ``d`` hold now, by name, ``dirs``,
    :data:`_PUBLISHER_ALWAYS_DENIED`, and the git dir and the common one git finds from each of
    those three directories (:func:`leaf_confine._repositories`): in a linked worktree both are in
    the main repository, where Claude Code lets the leaf's commands write to the common one. Left
    out: the two texts, this session's ``/handoff`` state file (``state``, ``""`` for none) and
    every directory above one of them, which is opened up instead: a deny wins over any allow, so
    none of those could be given back.

    So the leaf cannot rewrite what is there now and something with the operator's environment
    runs or reads later: the guard hook, the driver, a gate, publish's ``host_ci`` rows on
    ``patch.diff``. It CAN still make a new name in the instance root, the bundle root or this
    bundle, and move a directory left out or swap a link to one: a ``json.py`` in the instance
    root is imported by the next driver started from there, a ``stack-base`` in the bundle
    changes what publish pushes. No deny here can cover that, as one on the directory would take
    the two texts too (docs 03). A link that leads to a path left out, or above one, is left out
    too: Claude Code applies a rule where the link leads. What it leads to is denied under its
    own name.

    Raises ``ValueError`` when a deny would cover a path left out all the same (a name that
    differs from it only by case or by a glob character, one of
    :data:`_PUBLISHER_ALWAYS_DENIED` that holds one, a link to one, a git dir that holds the
    instance root), when one of the two texts is itself a link to where the leaf may not write, when
    a ``.git`` file does not say where it leads, or when a deny would not hold
    (:func:`_undeniable`), and ``OSError`` when a directory cannot be listed: what is in it could
    not be denied."""
    root, bundles = Path(cfg.root), Path(cfg.bundle_root)
    kept = [s / name for s in _plain(d) for name in _PUBLISHER_TEXTS]
    if state:
        kept += [s / Path(state).name for s in _plain(Path(state).parent)]
    spelled = [str(path) for path in kept]
    denied = [policy, *(root / name for name in _PUBLISHER_ALWAYS_DENIED), *dirs]
    opened: set[str] = set()

    def open_up(directory: Path) -> None:
        if (physical := os.path.realpath(directory)) in opened:
            return
        opened.add(physical)
        for name in sorted(os.listdir(directory)):
            path = directory / name
            if os.path.abspath(path) in spelled:
                continue                                   # one of the files left out
            if not any(leaf_confine._holds(str(s), spelled) for s in _plain(path)):
                denied.append(path)
            elif not path.is_symlink():
                open_up(path)

    for directory in (root, bundles, d):
        open_up(directory)
        for repository in leaf_confine._repositories(directory):
            denied += [repository.own, repository.common]
    denied = list(dict.fromkeys(denied))
    for text in (d / name for name in _PUBLISHER_TEXTS):
        target = Path(os.path.realpath(text))
        if text.is_symlink() and (
                not (_inside(target, root) or _inside(target, d))
                or any(leaf_confine._reaches(leaf_confine._rule_path(str(s)), str(target))
                       for path in denied for s in _plain(path))):
            raise ValueError(f"{text} is a link to {target}, which the policy does not let the "
                             "leaf write, so it could not write that text: remove the link")
    for path in denied:
        for s in _plain(path):
            written = leaf_confine._rule_path(str(s))
            for held in spelled:
                if leaf_confine._reaches(written, held):
                    raise ValueError(f"denying {path} for writing would deny {held} too, which "
                                     "the leaf must write")
    if why := _undeniable(denied):
        raise ValueError(why)
    return denied


def _not_utf8(path: str) -> bool:
    """Whether ``path`` holds a byte that is not valid UTF-8, which Python reads as a lone
    surrogate. JSON can carry one, but a program that encodes the path again, as Claude Code has
    to, gets another name: a deny written for it matches nothing there."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _undeniable(denied: list[Path]) -> str:
    """Why the policy could not deny writing to one of ``denied`` on this host, naming the first
    such path, or ``""``. It lists each one literally, as the claude builder's does. A name that is
    not valid UTF-8 matches nothing on any platform (:func:`_not_utf8`). And on Linux Claude Code's
    sandbox leaves out a write path with a glob character (:data:`leaf_confine._PATH_GLOB`); on
    macOS it takes patterns, and has the one in the path's ``Edit`` rule."""
    for path in (str(s) for path in denied for s in _plain(path)):
        if _not_utf8(path):
            return (f"{path} must not be written, and its path is not valid UTF-8, so a deny of it "
                    "would match nothing: rename it")
        if sys.platform.startswith("linux") and leaf_confine._PATH_GLOB.search(path):
            return (f"{path} must not be written, and its path holds a character that Claude Code "
                    "reads as a pattern. On Linux its sandbox takes no pattern for writing, so the "
                    "leaf's commands could still write there: rename it")
    return ""


def _covers(pattern: str, path: str) -> bool:
    """Whether a read deny for ``pattern`` (absolute, a gitignore pattern as Claude Code matches
    one, case aside) takes all of the directory ``path``: it names it or a directory above it,
    or everything in one of those (``/**``, ``/*``). A pattern that takes only some of what is in
    it (``<path>/**/.env``) does not."""
    rule = [re.sub(r"\\(.)", r"[\1]", part) for part in pattern.casefold().split("/") if part]
    parts = [part for part in path.casefold().split("/") if part]
    if rule and not rule[-1].strip("*"):    # each entry in a directory: all of it
        rule.pop()
    while rule and rule[-1] == "**":
        rule.pop()

    def match(r: int, p: int) -> bool:
        if r == len(rule):
            return True
        if rule[r] == "**":
            return any(match(r + 1, q) for q in range(p, len(parts) + 1))
        return p < len(parts) and fnmatch.fnmatchcase(parts[p], rule[r]) and match(r + 1, p + 1)

    return match(0, 0)


def _read_patterns(rule: str, root: Path) -> list[str]:
    """The absolute patterns a ``Read(...)`` deny stands for in a leaf that runs in ``root``:
    ``//abs`` as it is, ``~/x`` under each home, anything else from ``root``, where in a deny one
    name alone matches at any depth, and so does one with only ``/**`` after it
    (code.claude.com/docs/en/permissions, "How deep a pattern matches"). ``.`` and ``..`` are no
    names: they stand for ``root`` and the directory above it."""
    found = re.fullmatch(r"(?s)\s*Read\((.+)\)\s*", rule)
    if found is None:
        return []
    spec = found[1]
    if spec.startswith("//"):
        return ["/" + spec.lstrip("/")]
    if spec == "~" or spec.startswith("~/"):
        return [f"{leaf_confine._rule_path(str(s)).rstrip('/')}{spec[1:]}"
                for home in leaf_confine._credential_homes() for s in _plain(home)]
    spec = spec.removeprefix("./")
    name = spec.rstrip("/").removesuffix("/**")
    if "/" not in name and name not in (".", ".."):
        spec = f"**/{spec}"
    return [f"{leaf_confine._rule_path(str(s)).rstrip('/')}/{spec.lstrip('/')}"
            for s in _plain(root)]


def _as_applied(pattern: str) -> list[str]:
    """``pattern``, and with the part before its first wildcard where links lead: Claude Code
    applies a rule there too (:func:`leaf_confine._physical_twin`)."""
    parts = pattern.split("/")
    cut = next((i for i, part in enumerate(parts) if leaf_confine._PATH_GLOB.search(part)),
               len(parts))
    head = os.path.realpath("/".join(parts[:cut]) or "/").rstrip("/")
    return [pattern, "/".join([head, *parts[cut:]])]


def _unreadable_to_leaf(policy: dict, carried: list[str], root: Path,
                        needs: list[tuple[str, Path]]) -> str:
    """Why the leaf could not read one of the directories it ``needs`` under ``policy``, or
    ``""``: a rule of ``carried`` (the ``Read`` denies from the operator's own settings) or a
    ``denyRead`` path, theirs or the harness's, takes all of it (:func:`_covers`). A ``denyRead``
    one does not where an ``allowRead`` gives it back, which wins in Claude Code."""
    box = policy["sandbox"]["filesystem"]
    denies = [(rule, pattern, False) for rule in carried for pattern in _read_patterns(rule, root)]
    denies += [(path, path, True) for path in box["denyRead"]]
    applied = [(shown, spelled, commands) for shown, pattern, commands in denies
               for spelled in _as_applied(pattern)]
    for what, where in needs:
        for spelling in leaf_confine._spellings_along(where):
            given_back = any(leaf_confine._holds(path, [spelling])
                             for path in box.get("allowRead", []))
            for shown, pattern, commands in applied:
                if not (commands and given_back) and _covers(pattern, spelling):
                    return (f"the read deny {leaf_confine._quoted(shown)} covers {what} ({where}), "
                            "which the leaf has to read; if it is one of your own, narrow it in "
                            f"{_operator_files(root)}")
    return ""


def _operator_files(root: Path) -> str:
    """The settings files of the operator's own whose denies the policy carries, for a message:
    those that are there, as a deny can only stand in one of them."""
    files = [str(src) for src, _ in leaf_confine._operator_settings(
        leaf_confine._credential_homes(), root) if os.path.exists(src)]
    return " or ".join(files) or "your own Claude Code settings"


def _publisher_policy(d: Path, cfg: Config, *, env: dict[str, str], dest: Path, state: str,
                      copy: Path | None) -> dict:
    """The Claude Code settings a claude publisher runs under (#929), to be handed over as
    ``dest``. It grants nothing:

    * the sandbox on and fail-closed (:data:`_PUBLISHER_SANDBOX`), with no exemption and no
      network grant, whatever ``[leaves.sandbox]`` says: those are for the Check leaves;
    * ``sandbox.credentials.envVars`` — every name in ``env``, the environment the leaf starts
      with, but those the policy keeps (:func:`_publisher_keeps`);
      :data:`leaf_confine._DENIED_ENV_VARS`; and what the tracked settings' ``env`` sets. The
      CLI's own process keeps them all;
    * the credential files, for the commands and the Read tool, and what the operator's own
      settings, which the leaf does not load, deny reading (:func:`leaf_confine._deny_credentials`,
      :func:`leaf_confine._carry_operator_denies`; not a best effort here: a file or a read deny of
      theirs that cannot be carried over stops the leaf). The folder the CLI saves this leaf's
      oversized outputs in is not denied by name, since the leaf's cwd is the instance root, where
      earlier sessions may have made it, unless every session shares one
      (:data:`leaf_confine._SHARED_FOLDER_VAR`);
    * ``Edit`` rules and ``denyWrite`` for what :func:`_publisher_write_denies` lists, and no
      file tool writing outside the working directories.

    Raises ``ValueError`` when a deny covers what the leaf needs, names a variable the policy
    keeps or would match nothing (:func:`_not_utf8`), and whatever building one raises: the caller
    starts no leaf without this policy."""
    root = Path(cfg.root)
    tracked = _publisher_settings(cfg)
    policy: dict = {"sandbox": dict(_PUBLISHER_SANDBOX)}
    shared = leaf_confine._SHARED_FOLDER_VAR
    leaf_confine._deny_credentials(            # an empty value shares nothing
        policy, own_cwd=None if env.get(shared) or tracked.env.get(shared) else root)
    ours = set(policy["permissions"]["deny"])
    leaf_confine._carry_operator_denies(policy, root)
    needs = [("the instance root", root), ("this bundle", d)]
    if copy is not None:
        needs.append(("the copy of the target", copy))
    if why := _unreadable_to_leaf(
            policy, [rule for rule in policy["permissions"]["deny"] if rule not in ours],
            root, needs):
        raise ValueError(why)
    if odd := next(filter(_not_utf8, policy["sandbox"]["filesystem"]["denyRead"]), ""):
        raise ValueError(f"{odd} must not be read, and its path is not valid UTF-8, so a deny of "
                         "it would match nothing: rename it")

    listed = [var["name"] for var in policy["sandbox"]["credentials"]["envVars"]]
    for name in listed:                       # the harness's own list names none the policy keeps
        if _publisher_keeps(name):
            raise ValueError(f"a deny of your own in `sandbox.credentials.envVars` names `{name}`, "
                             "which the leaf's commands need as the driver has it; "
                             f"take it out of {_operator_files(root)}")
    withheld = [name for name in env if not _publisher_keeps(name)]
    policy["sandbox"]["credentials"]["envVars"] = [
        {"name": name, "mode": "deny"}
        for name in dict.fromkeys([*listed, *sorted(withheld), *tracked.env])
        if _ENV_IDENTIFIER.fullmatch(name)]

    denied = _publisher_write_denies(d, cfg, dest, state, tracked.dirs)
    policy["sandbox"]["filesystem"]["denyWrite"] = list(dict.fromkeys(
        str(s) for path in denied for s in _plain(path)))   # no pattern here (`_undeniable`)
    permissions = policy["permissions"]
    permissions["deny"] = list(dict.fromkeys(
        [*permissions["deny"], *(rule for path in denied
                                 for rule in leaf_confine._edit_rules(path))]))
    permissions["blockWritesOutsideWorkingDirectories"] = True
    return policy


def _write_publisher_policy(dest: Path, data: bytes) -> None:
    """Write the policy. Apart from its read-back, so each can be shown to fail on its own."""
    dest.write_bytes(data)


def _publisher_policy_argv(d: Path, cfg: Config, *, env: dict[str, str], dest: Path, state: str,
                           copy: Path | None) -> list[str]:
    """Build the policy (:func:`_publisher_policy`), write it to ``dest``, read it back, and
    return the flags that put it in force: only the instance's tracked settings beside it, never
    the operator's own, and no MCP server, whose tools act outside the sandbox. ``--settings``
    is last, as it takes one value: an option taking a list there would eat the seed prompt.

    :class:`leaf_confine._LeafNotSpawned` when any of it fails, whatever the failure is. Older
    Claude Code versions ignore, without a word, a settings file they cannot load under ``-p``,
    so the leaf is never started on one the driver has not read back as it wrote it."""
    step = "build"
    try:
        policy = _publisher_policy(d, cfg, env=env, dest=dest, state=state, copy=copy)
        data = (json.dumps(policy, indent=2) + "\n").encode("utf-8")
        step = "write"
        _write_publisher_policy(dest, data)
        step = "read back"
        if dest.read_bytes() != data:
            raise ValueError("it does not hold what the driver wrote")
    except Exception as exc:  # noqa: BLE001 — whatever it is: no policy, no leaf
        raise leaf_confine._LeafNotSpawned(
            f"the driver could not {step} its sandbox policy ({type(exc).__name__}: {exc})"
            if not (step == "build" and isinstance(exc, ValueError)) else str(exc)) from exc
    return [*leaf_confine._CLAUDE_SCOPE_ARGV, "--strict-mcp-config", "--settings", str(dest)]
