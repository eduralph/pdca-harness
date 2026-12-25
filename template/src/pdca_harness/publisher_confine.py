"""The publisher leaf's confinement: the environment it starts with, the git it may run,
and the copy of the target it is handed instead of the checkout (issues #931, #932).

This is the trust boundary of publish, set out in the comment below. It is a module of its
own so that it can be reviewed and imported without the leaf logic around it (#1195, #505
§1): ``leaves`` runs the publisher leaf with it and imports every name back, and ``sweep``
removes the copies a killed driver leaves behind. It depends on neither ``leaves`` nor
``publish`` when it loads: ``publish``, which imports ``leaves``, is imported only inside
the two functions that call it.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from .config import Config


# ----------------------------------------------------------------------------
# The trust boundary is the accept path (issue #931): the driver, not a model, pushes and
# opens the PR, and everything this leaf reads is downstream of tracker text and of the
# builder. So it is not HANDED a forge or git credential that could make a publish real:
# no `gh` login (not in its environment, not in a config file, not in the OS keyring), no
# git credential, and no git transport to push or fetch with. Nor is it handed the target
# checkout, whose `origin` the driver pushes to: it is granted a disposable clone with no
# remote, or nothing (issue #932, :func:`_publisher_copy`). Everything else it inherits
# is left exactly as the parent has it, the model CLI's own login, a cloud's keys and HOME
# among them. This is a narrowing of default reach, not a sandbox: a deliberate re-point
# (`unset GH_CONFIG_DIR DBUS_SESSION_BUS_ADDRESS`, a config path under HOME) still reaches
# the operator's login. Nor does it protect the target checkout: the leaf keeps Bash, so it
# can still reach the real checkout by its path, and local git needs no transport, so it
# can still write config or hooks there. Publish's own later git calls would run those, so
# publish refuses a checkout where they changed while a publisher session was open (#933,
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
#: whole rule: a key under any other name is never dropped. docs/03-plan.md (STOP
#: discipline) spells them out for the operator, who reads them to learn why a key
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

    A name is all there is to go on, so this narrows what the leaf is handed rather than
    proving it clean: a forge token under a name in neither list
    (``HOMEBREW_GITHUB_API_TOKEN``) still reaches it, and so does every credential that is
    not the forge's or git's — the model CLI's own login among them, which the leaf needs.
    """
    return tuple(name for name in os.environ
                 if name in _PUBLISHER_DROP_NAMES
                 or name.startswith(_PUBLISHER_DROP_PREFIXES))


def _publisher_scrub_env(scratch: Path) -> dict[str, str]:
    """The keys that point the publisher's ``gh``, ``glab`` and ``git`` away from the
    operator's login and config, backed by empty directories and an empty file under
    ``scratch``. Set over the drop (:func:`_publisher_drop_keys`), so they are the only
    ``GIT_*`` / ``GH_*`` / ``GLAB_*`` keys the leaf holds."""
    gh_config = scratch / "gh-config"
    gh_config.mkdir()
    glab_config = scratch / "glab-config"
    glab_config.mkdir()
    git_config = scratch / "gitconfig-empty"
    git_config.touch()
    return {
        # A session bus that does not exist. With no token in its environment or config,
        # gh (and glab) asks the OS keyring — the Secret Service on the session bus —
        # which is where `gh auth login` keeps the token on most Linux desktops. Every
        # D-Bus client takes this address first and never falls back, so nothing in the
        # leaf reaches the operator's bus. Dropping the key is not enough: gh then finds
        # /run/user/<uid>/bus by itself, whatever XDG_RUNTIME_DIR says.
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={scratch / 'no-session-bus'}",
        "GH_CONFIG_DIR": str(gh_config),
        "GLAB_CONFIG_DIR": str(glab_config),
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
