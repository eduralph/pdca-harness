"""What git reads in a target checkout, read before a publisher session and again after it, so
that publish can tell whether anything there changed while the session was open (issue #933).

The publisher leaf runs with Bash (``leaves.run_publish``) and can reach the checkout by its
path; only a confined claude one is in a sandbox (#929). A ``core.fsmonitor``, a
``filter.<name>.clean`` or a hook it leaves there would run under publish's own git, with the
operator's forge credential. So the driver reads what git reads there (:class:`_Reader`):

* **Before a session starts** (:func:`before_session`), in every checkout the session can
  reach and publish may later write to. This baseline is what was there before the FIRST
  session of the run. It is kept in this process's memory and in a record file, one for each
  checkout, under ``<process_dir>/.publish-baselines/``. While that cannot be written, no
  session starts.
* **When the session ends**, however it ends (:func:`after_session`). A checkout found as it
  was takes this run out of its record. Else the record stays, and is put back from memory
  if the session removed it.
* **In publish**, before any other git command there (:func:`refusal`): against this run's
  memory, which no leaf can rewrite, and every other run the record names. A difference
  refuses that checkout, and no other.

**The record is what a later process goes on.** It holds an entry for each run whose session
in reach of the checkout is open, was killed, or ended with a change. A run takes out its own
entry, and another's only when that run is gone and a comparison made since clears it. A run
that finds an entry takes its reading over: a new one could hold what that session planted.
Deleting the file is how the human accepts the checkout as it is; nothing else does.

**The verdict is whether two readings are equal.** The lines that say what changed only
explain it. What cannot be read is no reading, nor is a record that is not whole: the driver
cannot tell then, so it refuses and says why.

A reading holds digests, no contents and no configuration value but a path that git follows,
and a message names files and keys. It runs only ``git config`` reads and ``git rev-parse``,
and that never of the index: so no fsmonitor, hook or filter runs, and nothing is fetched.
What is only staged, publish asks about after this (``publish._only_staged_refusal``).

docs/03-plan.md (STOP discipline, residual 6) says what this does not cover: above all the
driver's OTHER git in a refused checkout (the fold, a later wave's base, merge mode).
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path

from . import hold
from .config import Config
from .drive_claim import _contended
from .handoff import _printable
from .targets import _checkout_place, _resolve_target
from .worktree import _lock_file, _pid_alive, _small_file, _unlock_file

#: Where the records live, under ``cfg.process_dir``. Gitignored in the render
#: (``.gitignore.jinja``): keep the two in step.
RECORD_DIR = ".publish-baselines"
#: The record's format. One of any other version cannot be read, so it refuses.
_VERSION = 1
#: The largest record this writes, or reads back.
_RECORD_MAX = 16 * 1024 * 1024
#: How long one reading of a checkout may take: git waits for ever on an included FIFO.
#: Another run waits twice as long for the record.
_READ_SECONDS = 300
#: This process's entry in a record. Not its pid, which another run can have had.
_TOKEN = secrets.token_hex(16)
#: What the driver's own ``push -u`` writes (``branch.autoSetupRebase`` adds ``.rebase``):
#: never taken for a plant.
_DRIVER_KEYS = re.compile(r"branch\..+\.(?:remote|merge|rebase)")
#: What VS Code writes when it sees the driver's own ``checkout -B`` switch branch: no plant
#: either, since git does nothing with it. No other key is let through.
_VSCODE_KEY = re.compile(r"branch\..+\.vscode-merge-base")
#: The keys whose value is a path that git follows.
_INCLUDE_KEYS = re.compile(r"include\.path|includeif\..+\.path")
#: The keys of a partial clone, where git fetches a missing object when it needs one.
_PARTIAL_KEYS = re.compile(r"extensions\.partialclone|remote\..+\.promisor")
_HOOKS_KEY, _ATTRIBUTES_KEY = "core.hookspath", "core.attributesfile"
#: How many differences a message lists.
_LISTED = 20

#: This process's baselines, by record: each checkout's place, what :func:`_read` made of it
#: before the run's first session, never replaced, and what was last said of it.
_RUN: dict[Path, dict] = {}


class Unreadable(Exception):
    """What a comparison needs cannot be read. The message never quotes git's own words, which
    can hold a configuration value."""


class _GitFails(Unreadable):
    """Git itself cannot work in a repository, so it runs nothing there either."""


# ----------------------------------------------------------------------------
# Reading a checkout.
# ----------------------------------------------------------------------------
class _Reader:
    """One reading of what git reads in the checkout at ``place``, and in every repository
    inside it: git enters a submodule by itself, and any other one that is staged.
    :meth:`state` is the result, in JSON's own types:

    * ``config``: for each configuration file, of any scope, its entries in order (git takes
      the last of two), each as the key and a digest of key and value. An included file counts
      whether or not its condition holds: publish's own ``checkout -B`` can make an
      ``onbranch:`` one hold.
    * ``trees``: for each of these files, and each hooks directory, attributes file and the
      like, what is there and what HEAD has there, by path. Under ``""``, no such path, is the
      rest: where the checkout's own path leads, each repository inside, and what could have
      git write into a hook.
    * ``included``: the files of ``config`` that are read because an include names them.
    """

    def __init__(self, place: Path, root: Path) -> None:
        self.root = os.path.abspath(root)
        self.top = os.path.realpath(place)
        self.config: dict[str, list[list[str]]] = {}
        self.included: set[str] = set()
        # Where the place leads: a checkout swapped for a link to another one shows.
        self.here = {os.path.abspath(place): [f"directory {self.top}", ""]}
        self.trees: dict[str, dict[str, list[str]]] = {"": self.here}
        # The git directories read, and those of submodules, checked out or not.
        self.commons: list[str] = []
        self.modules: list[str] = []
        # Of each file met that has a second name, by inode, the names met.
        self.inodes: dict[tuple[int, int], set[str]] = {}
        self._names: dict[str, list[tuple[str, str]]] = {}
        self._ends = time.monotonic() + _READ_SECONDS

    def state(self) -> dict:
        """The reading. No checkout there reads as one that holds nothing, so one that a
        session creates is a change. Raises when any of it cannot be read."""
        if os.path.lexists(os.path.join(self.top, ".git")):
            self._repository(self.top)
            for tree in self._inside():
                self._inner(tree, ".git")
            for git_dir in self.modules:          # it grows: a submodule can have its own
                if os.path.realpath(git_dir) not in self.commons:
                    self._inner(git_dir, git_dir)
            git_dirs = tuple(os.path.join(common, "") for common in self.commons)
            for names in self.inodes.values():
                for name in names if len(names) > 1 else ():
                    if name.startswith(git_dirs):     # any other can be a value's
                        self.here[name] = ["one file with another", "\n".join(sorted(names))]
            self._committed()
        return {"config": self.config, "trees": self.trees, "included": sorted(self.included)}

    # -- git ---------------------------------------------------------------------------
    def _left(self) -> float:
        left = self._ends - time.monotonic()
        if left <= 0:
            raise Unreadable(f"reading it took longer than {_READ_SECONDS} seconds")
        return left

    def _git(self, where: str, *args: str, git_dir: str | None = None) -> tuple[int, bytes]:
        """``git -C <where> <args>`` in the environment publish's own git has, so that both
        read the same, and from the instance root: a version manager's shim picks its git by
        directory, and two readings must be one git's. ``git_dir``: that of a repository
        inside the checkout, at ``where``."""
        env = dict(os.environ)
        env.pop("GIT_CONFIG", None)      # narrows `git config` to one file, and no other git
        env["GIT_ALLOW_PROTOCOL"] = ""   # a partial clone's fetch runs what a key names
        if git_dir is not None:
            env.pop("GIT_COMMON_DIR", None)
            env.update(GIT_DIR=git_dir, GIT_WORK_TREE=where)
        try:
            done = subprocess.run(["git", "-C", where, *args], env=env, cwd=self.root,
                                  capture_output=True, stdin=subprocess.DEVNULL,
                                  timeout=self._left())
        except subprocess.TimeoutExpired as exc:
            raise Unreadable(f"git in {where} did not answer in time") from exc
        return done.returncode, done.stdout

    def _ask(self, where: str, *args: str, git_dir: str | None = None) -> bytes:
        rc, out = self._git(where, *args, git_dir=git_dir)
        if rc != 0:
            raise _GitFails(f"`git {args[0]}` fails in {where} (exit {rc}); "
                            f"`git -C {where} config --list` shows why")
        return out

    def _listing(self, path: str) -> list[os.DirEntry]:
        """What is in directory ``path``: nothing when it is gone, or closed to this user and
        so to publish's git. Raises for one a leaf can write to that can be entered but not
        listed: git follows a path there, to what no listing shows."""
        self._left()
        try:
            with os.scandir(path) as found:
                return list(found)
        except (FileNotFoundError, NotADirectoryError):
            return []
        except PermissionError:
            own = not hasattr(os, "geteuid") or os.stat(path).st_uid == os.geteuid()
            if os.access(path, os.X_OK) and (own or os.access(path, os.W_OK)):
                raise
            return []

    # -- one repository ----------------------------------------------------------------
    def _repository(self, base: str, git_dir: str | None = None) -> None:
        """Read what git reads in the repository at ``base``."""
        paths = ("hooks/pre-commit", "info/attributes",
                 "info/sparse-checkout", "MERGE_AUTOSTASH")      # what git writes out, or not
        answer = self._ask(base, "rev-parse", "--show-toplevel", "--git-common-dir",
                           *(word for path in paths for word in ("--git-path", path)),
                           git_dir=git_dir).split(b"\n")[:-1]
        listed = self._ask(base, "config", "--list", "--show-origin", "-z",
                           git_dir=git_dir).split(b"\0")[:-1]
        if len(answer) != 2 + len(paths) or len(listed) % 2:
            raise Unreadable(f"git's answer in {base} is not one the driver can read")
        tree, common, hook, *rest = map(os.fsdecode, answer)
        common, *files = (os.path.join(base, path) for path in (common, *rest))
        # The hooks directory in force now; the files below add each one they name. A relative
        # one starts at the work tree, where git runs hooks.
        led_to = [(_HOOKS_KEY, os.path.dirname(hook))]
        configs = []
        for origin in dict.fromkeys(os.fsdecode(o) for o in listed[::2]):
            if origin.startswith("file:"):
                configs.append(os.path.join(base, origin.removeprefix("file:")))
            elif origin != "command line:":       # no file: nothing a leaf can write
                raise Unreadable(f"git in {base} reads configuration from a place the driver "
                                 f"does not know ({origin})")
        seen: set[str] = set()
        while configs:
            path = configs.pop()
            if path in seen:
                continue
            seen.add(path)
            for key, named in self._config_file(path):
                if key in (_HOOKS_KEY, _ATTRIBUTES_KEY):
                    led_to.append((key, named))
                else:
                    configs.append(os.path.join(os.path.dirname(path), named))
                    self.included.add(configs[-1])
        led_to = [(key, os.path.join(tree, path)) for key, path in led_to]
        if git_dir is not None:
            if self._idle_worktree(common, [path for _, path in led_to]):
                return
            self.here[os.path.normpath(os.path.join(base, git_dir))] = [
                f"a repository, its git directory {common}", ""]
        self.commons.append(os.path.realpath(common))
        # `git replace` has git read one object for another, so also a leaf's for a hook that
        # the base brings into the work tree.
        replaced = self._ask(base, "rev-parse", "--glob=refs/replace/*", "--symbolic-full-name",
                             "--glob=refs/replace/*", git_dir=git_dir)
        if replaced:
            self.here[os.path.join(common, "refs", "replace")] = [
                "objects git reads in place of others", hashlib.sha256(replaced).hexdigest()]
        home = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"),
                                                                 ".config")
        self._hooks(os.path.join(common, "hooks"), tree, common)
        for path in (*files, os.path.join(home, "git", "attributes")):
            self._file(path)
        # Of a git directory's other worktrees git reads nothing here.
        for path in dict.fromkeys((common, os.path.dirname(files[-1]))):
            self._links(path)
        for key, path in led_to:
            try:
                self._hooks(path, tree, common) if key == _HOOKS_KEY else self._file(path)
            except OSError as exc:                # its path is the value of that key
                raise Unreadable(f"what {key} names in {base} cannot be read "
                                 f"({exc.strerror})") from exc

    def _config_file(self, path: str) -> list[tuple[str, str]]:
        """Read configuration file ``path``. Returns the paths its entries name, each with its
        key and as git makes it (``~``, ``%(prefix)``, ``:(optional)``). An empty one names no
        file, but as ``core.hooksPath`` it is ``/``: git runs ``/pre-commit``."""
        if path in self._names:
            return self._names[path]
        names = self._names[path] = []
        entries = self.config[path] = []
        try:
            regular = self._met(path, os.stat(path))
        except (FileNotFoundError, NotADirectoryError):
            return names                          # git reads nothing there either
        except OSError:
            regular = False
        rc, out = (self._git(self.top, "config", "--file", path, "--list", "-z")
                   if regular else (1, b""))
        if rc != 0:
            # An include whose condition does not hold names it: git had failed above if not.
            entries.append(["(nothing git can read as configuration)", ""])
            return names
        leads = {}
        for entry in out.split(b"\0")[:-1]:
            key = os.fsdecode(entry.partition(b"\n")[0])
            if _DRIVER_KEYS.fullmatch(key) or _VSCODE_KEY.fullmatch(key):
                continue
            # A URL in a key can carry a login (`url.https://user:token@host/.insteadOf`).
            entries.append([re.sub(r"://[^/]*@", "://***@", key),
                            hashlib.sha256(entry).hexdigest()])
            if _INCLUDE_KEYS.fullmatch(key) or key in (_HOOKS_KEY, _ATTRIBUTES_KEY):
                leads[key] = None
        for key in leads:
            rc, out = self._git(self.top, "config", "--file", path, "--type=path", "-z",
                                "--get-all", key)
            for value in out.split(b"\0")[:-1] if rc == 0 else ():
                if value or key == _HOOKS_KEY:
                    names.append((key, os.fsdecode(value) or "/"))
        return names

    # -- the files git runs or reads ---------------------------------------------------
    def _hooks(self, path: str, tree: str, common: str) -> None:
        """Read hooks directory ``path`` of the repository with its work tree at ``tree`` and
        its git directory at ``common``: everything under it. Two kinds hold more, which
        changes all the time: that git directory itself, where only programs count, and one
        the work tree lies in (``..``, or ``/``), where only those directly in it do."""
        if path in self.trees:
            return
        out = self.trees[path] = {}
        real, work = os.path.realpath(path), os.path.realpath(tree)
        if real != work and os.path.join(work, "").startswith(os.path.join(real, "")):
            for entry in self._listing(path):
                if not os.path.isdir(entry.path):
                    self._look(out, entry.path, programs=True)
        else:
            self._look(out, path, programs=real == os.path.realpath(common))

    def _file(self, path: str) -> None:
        if path not in self.trees:
            out = self.trees[path] = {}
            if not os.path.isdir(path):
                self._look(out, path)

    def _look(self, out: dict[str, list[str]], path: str, *, programs: bool = False) -> None:
        """Record what is at ``path`` in ``out``: nothing where this user, and so publish's
        git, finds nothing; a file by its contents and by whether this user can run it (what
        git asks of a hook, whatever its mode says); a symlink by the path it names and by
        what is there; a directory by everything under it. With ``programs``, and in any git
        directory below, a file that this user cannot run is left out."""
        if path in out:
            return
        self._left()
        try:
            st = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return
        runs = os.access(path, os.X_OK)
        if stat.S_ISDIR(st.st_mode):
            for entry in self._listing(path):
                self._look(out, entry.path, programs=programs or entry.name.lower() == ".git")
        elif programs and not runs:
            return
        elif stat.S_ISLNK(st.st_mode):
            out[path] = [f"a symlink to {os.readlink(path)}", ""]
            self._look(out, os.path.realpath(path), programs=programs)
        elif self._met(path, st):
            try:
                with open(path, "rb") as fh:
                    content = hashlib.file_digest(fh, "sha256").hexdigest()
            except PermissionError:       # an unchanged inode is an unchanged file
                content = f"unread {st.st_ino} {st.st_size} {st.st_ctime_ns}"
            out[path] = ["an executable file" if runs else "a file", content]
        else:
            out[path] = ["a special file", ""]

    def _met(self, path: str, st: os.stat_result) -> bool:
        """Whether ``path`` is a regular file; if so, its name is kept by its inode."""
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            self.inodes.setdefault((st.st_dev, st.st_ino), set()).add(os.path.realpath(path))
        return stat.S_ISREG(st.st_mode)

    def _links(self, path: str) -> None:
        """Note each symlink under ``path``, in a git directory, and have :meth:`_met` see each
        file: git writes a commit's message and its reflogs in place, so through a link or a
        second name into a hook. And find the submodules' git directories."""
        entries = self._listing(path)
        git_dir = {"HEAD", "objects"} <= {entry.name for entry in entries}
        if git_dir:
            self.modules.append(path)
        for entry in entries:
            if git_dir and entry.name in ("objects", "worktrees"):
                continue
            with contextlib.suppress(FileNotFoundError):      # a lock file, gone again
                if entry.is_symlink():
                    self.here[entry.path] = [f"a symlink to {os.readlink(entry.path)}", ""]
                elif entry.is_dir():
                    self._links(entry.path)
                else:
                    self._met(entry.path, os.lstat(entry.path))

    def _committed(self) -> None:
        """Note what HEAD has at each path read above that is in the work tree, beside what is
        there. Publish's own git goes back to HEAD, so a hook that a session committed there,
        and then took away, would come back and run."""
        partial = any(_PARTIAL_KEYS.fullmatch(key)
                      for entries in self.config.values() for key, _ in entries)
        for read in {*self.config, *self.trees} - {""}:
            tree = self.trees.setdefault(read, {})
            links = [path for path, (what, _) in tree.items() if what.startswith("a symlink")]
            for at in {Path(way(path)) for path in (read, *links)
                       for way in (os.path.normpath, os.path.realpath)}:
                if not at.is_relative_to(self.top) or ".git" in at.relative_to(self.top).parts:
                    continue
                ask = ("rev-parse", "--verify", "--quiet")
                rc, has = self._git(self.top, *ask,
                                    f"HEAD:./{at.relative_to(self.top).as_posix()}")
                if rc != 0 and partial:           # not there, or not fetched: git doesn't say
                    rc, has = self._git(self.top, *ask, "HEAD")
                if rc == 0:
                    tree[f"{at} in HEAD"] = ["committed", has.decode("ascii").strip()]

    # -- the repositories inside -------------------------------------------------------
    def _inner(self, base: str, git_dir: str) -> None:
        """:meth:`_repository` for one inside the checkout. Where git cannot work it runs
        nothing either, so that is noted, and publish goes on beside it."""
        try:
            self._repository(base, git_dir)
        except _GitFails:
            at = os.path.normpath(os.path.join(base, git_dir))
            self.here[at] = ["a repository git cannot read", ""]

    def _inside(self) -> Iterator[str]:
        """Each directory of the work tree, the top one aside, with a ``.git`` in it, a link to
        one included: a submodule's, and any other, ignored or not, since what the base has at
        that path is not known yet."""
        todo = [self.top]
        while todo:
            here = todo.pop()
            for entry in self._listing(here):
                if entry.name.lower() == ".git":
                    if here != self.top:
                        yield here
                elif entry.is_dir(follow_symlinks=False):
                    todo.append(entry.path)
                elif entry.is_symlink() and os.path.lexists(os.path.join(entry.path, ".git")):
                    yield entry.path

    def _idle_worktree(self, common: str, led_to: list[str]) -> bool:
        """Whether a repository inside, its git directory at ``common``, is another worktree of
        the checkout's own, which a tool may make at any time (``git worktree add``), with no
        hooks or attributes that are not compared already. ``led_to`` is where its
        configuration has git find them: inside it, by a relative ``core.hooksPath``. Publish's
        own ``add --all`` can stage it, and git enters it then."""
        known = {os.path.realpath(path) for path in self.trees if path}
        return os.path.realpath(common) == self.commons[0] and all(
            os.path.realpath(path) in known or not os.path.lexists(path) for path in led_to)


def _read(cfg: Config, place: Path) -> dict:
    """What git reads in the checkout at ``place`` now, as a baseline holds it: ``since`` when,
    and the ``state``, or None and ``why`` it cannot be read. Never raises an ``Exception``."""
    since = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    try:
        return {"since": since, "state": _Reader(place, cfg.root).state(), "why": ""}
    except (OSError, Unreadable) as exc:
        why = str(exc)
    except Exception as exc:  # noqa: BLE001 — anything else is no reading either
        why = type(exc).__name__
    return _unknown(why, since)


def _unknown(why: str, since: str = "") -> dict:
    """What a baseline holds when there is no reading to go by."""
    return {"since": since, "state": None, "why": why}


# ----------------------------------------------------------------------------
# Comparing two readings.
# ----------------------------------------------------------------------------
def _found(base: dict, now: dict) -> list[str]:
    """Why the driver cannot tell that the checkout, read as ``now``, is as ``base`` has it, a
    line each; none when the two readings are equal."""
    if base["state"] is None:
        return [f"what git read there before the session is not known: {base['why']}"]
    if now["state"] is None:
        return [f"what git reads there now is not known: {now['why']}"]
    if base["state"] == now["state"]:
        return []
    return _changes(base["state"], now["state"]) or ["what git reads there is not the same"]


def _changes(before: dict, after: dict) -> list[str]:
    """What differs between two states, a line for each file; for configuration its keys, never
    a value. A path that only a changed value leads to IS that value, so it is not listed
    unless nothing else says that something changed."""
    said: list[str] = []
    led_to: list[str] = []
    for path in sorted({*before["config"], *after["config"]}):
        old, new = before["config"].get(path, []), after["config"].get(path, [])
        if old != new:
            both = path in before["config"] and path in after["config"]
            by_value = path in before["included"] or path in after["included"]
            (led_to if by_value and not both else said).append(
                f"{path}: {_keys(old, new)}")
    for root in sorted({*before["trees"], *after["trees"]}):
        old, new = before["trees"].get(root, {}), after["trees"].get(root, {})
        lines = [f"{path}: {_what(old.get(path), new.get(path))}"
                 for path in sorted({*old, *new}) if old.get(path) != new.get(path)]
        both = root in before["trees"] and root in after["trees"]
        (said if both else led_to).extend(lines)
    return list(dict.fromkeys(said or led_to))


def _keys(old: list[list[str]], new: list[list[str]]) -> str:
    """How two lists of one file's entries differ, by key."""
    was, now = Counter(map(tuple, old)), Counter(map(tuple, new))
    touched = dict.fromkeys(key for key, _ in (*(now - was), *(was - now)))
    if not touched:                               # the same entries: git takes the last one
        return "reordered " + ", ".join(dict.fromkeys(
            key for pair in zip(old, new) if pair[0] != pair[1] for key, _ in pair))
    had, has = {key for key, _ in old}, {key for key, _ in new}
    return "; ".join(f"{how} {', '.join(keys)}" for how, keys in (
        ("set", [k for k in touched if k not in had]),
        ("removed", [k for k in touched if k not in has]),
        ("changed", [k for k in touched if k in had and k in has])) if keys)


def _what(old: list[str] | None, new: list[str] | None) -> str:
    if old is None or new is None:
        return f"new, {new[0]}" if old is None else f"gone, it was {old[0]}"
    return "contents changed" if old[0] == new[0] else f"was {old[0]}, is now {new[0]}"


# ----------------------------------------------------------------------------
# The record.
# ----------------------------------------------------------------------------
def _record(cfg: Config, place: Path) -> Path:
    """The record of the checkout at ``place``: its name, for a human reading the directory,
    and a digest of its path, with ``..`` folded. Not of where that path leads: a session could
    swap the checkout for a link to one with no record."""
    path = os.path.abspath(place)
    digest = hashlib.sha256(os.fsencode(path)).hexdigest()[:12]
    name = re.sub(r"[^\w.-]", "_", os.path.basename(path), flags=re.ASCII)[:50]
    return cfg.process_dir / RECORD_DIR / f"{name}-{digest}.json"


def _to_delete(record: Path) -> Path:
    """What a human deletes to be rid of ``record``: the file, or whatever stands where its
    directory belongs."""
    folder = record.parent
    return folder if os.path.lexists(folder) and not folder.is_dir() else record


@contextlib.contextmanager
def _locked(record: Path) -> Iterator[None]:
    """Hold ``record`` against every other run. Its lock file is never deleted, or two runs
    could each hold one."""
    lock = record.with_suffix(".lock")
    record.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a+", encoding="utf-8") as fh:
        ends = time.monotonic() + 2 * _READ_SECONDS
        while True:
            try:
                _lock_file(fh, wait=False)
                break
            except OSError as exc:
                if not _contended(exc):
                    raise
                if time.monotonic() > ends:
                    raise OSError(f"another run keeps {lock} locked") from exc
                time.sleep(0.05)
        try:
            yield
        finally:
            _unlock_file(fh)


def _digest(body: dict) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("ascii")).hexdigest()


def _load(record: Path) -> dict[str, dict]:
    """The runs ``record`` names, by token; none when it is not there. Raises
    :class:`Unreadable` for anything but a whole record of this version, as its digest shows."""
    data = _small_file(record, _RECORD_MAX)
    if data is None:
        return {}
    with contextlib.suppress(Exception):          # "?" (no regular file) is no JSON either
        body = json.loads(data)
        if body.pop("sha256") == _digest(body) and body["version"] == _VERSION:
            return body["runs"]
    raise Unreadable(f"its record cannot be read: {_to_delete(record)} is there, but it is "
                     "not one this version wrote, or not all of it")


def _save(record: Path, place: Path, runs: dict[str, dict]) -> None:
    """Write ``runs`` as the record of the checkout at ``place``, whole or not at all."""
    body = {"version": _VERSION, "checkout": os.path.abspath(place), "runs": runs, "note": (
        "What git read in this checkout before a publisher session (pdca, #933). Publish "
        "compares with it, and refuses on a difference. Deleting this file accepts the "
        "checkout's git configuration and hooks as they are.")}
    data = json.dumps({**body, "sha256": _digest(body)}, indent=1).encode("ascii") + b"\n"
    if len(data) > _RECORD_MAX:
        raise OSError(f"{record} would be larger than {_RECORD_MAX} bytes")
    fd, tmp = tempfile.mkstemp(prefix=f"{record.stem}.", suffix=".tmp", dir=record.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, record)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _update(record: Path, place: Path, change: Callable[[dict[str, dict]], object]) -> None:
    """Let ``change`` edit the runs ``record`` names. The file goes with the last of them."""
    with _locked(record):
        runs = _load(record)
        was = dict(runs)
        change(runs)
        if not runs:
            record.unlink(missing_ok=True)
        elif runs != was:
            _save(record, place, runs)


def _entry(base: dict) -> dict:
    """This run's entry in a record, for its baseline ``base``."""
    return {"pid": os.getpid(), **{key: base[key] for key in ("since", "state", "why")}}


def _settled(run: dict) -> bool:
    """Whether the entry ``run`` stands for nothing any more: the reading a dry run makes after
    its session (:func:`after_session`) equals the first one."""
    return run.get("closing") is not None and run["closing"] == run["state"]


def _gone(run: dict) -> bool:
    """Whether another run, by its entry ``run``, has ended. One with this process's pid has."""
    return run["pid"] == os.getpid() or not _pid_alive(run["pid"])


def _clear(record: Path, place: Path, tokens: list[str]) -> None:
    """Take the runs ``tokens`` out of ``record``. One left there only refuses more."""
    if tokens:
        with contextlib.suppress(OSError, Unreadable):
            _update(record, place, lambda runs: [runs.pop(token, None) for token in tokens])


def _keep(record: Path, base: dict, **closing: dict | None) -> str:
    """Have this run's entry in ``record``, even if the session took it out, with its
    ``closing`` reading if one is given. ``""``, or why there is none."""
    entry = {**_entry(base), **closing}
    try:
        if _load(record).get(_TOKEN) != entry:
            _update(record, base["place"], lambda runs: runs.update({_TOKEN: entry}))
    except Unreadable:
        pass                                      # that one refuses as it stands
    except OSError as exc:
        return str(exc)
    return ""


# ----------------------------------------------------------------------------
# What publish calls.
# ----------------------------------------------------------------------------
def _places(cfg: Config, d: Path) -> dict[Path, Path]:
    """Every checkout a publisher session for bundle ``d`` can reach and publish may later
    write to, by its record: those of the run's earlier sessions, those that
    ``[publisher.checkouts]`` lists, and the target of ``d`` and of every other bundle on the
    run's schedule, but of none the run holds: it reads nothing of those (#1127)."""
    folder = cfg.process_dir / RECORD_DIR
    places = {record: base["place"] for record, base in _RUN.items() if record.parent == folder}
    specs = list(cfg.repo_checkouts)
    for bundle in (d, *hold.scheduled()):
        with contextlib.suppress(Exception):      # one bad brief must not cost the others
            specs.append(_resolve_target(bundle)[0])
    for spec in filter(None, specs):
        place = _checkout_place(cfg, spec)
        places.setdefault(_record(cfg, place), place)
    return places


def _mine(record: Path, place: Path) -> dict | None:
    """This run's baseline of the checkout at ``place``; None before its first session. For one
    that only turns up later (a session can rewrite a brief) it is that the driver cannot
    tell."""
    if (record not in _RUN and any(other.parent == record.parent for other in _RUN)
            and os.path.lexists(place / ".git")):
        _RUN[record] = {"place": place, **_unknown(
            "no bundle of the run and no [publisher.checkouts] entry named this checkout then")}
    return _RUN.get(record)


def before_session(cfg: Config, d: Path) -> str:
    """Put every checkout a publisher session for bundle ``d`` can reach on record, before it
    starts. ``""`` when it may start; else why not, and nothing of the attempt is kept.

    A record that cannot be written stops it: a later process would know of nothing. A
    checkout or a record that cannot be read does not: every comparison there refuses until
    the human deletes the record, and publish into the others goes on."""
    if cfg.publisher.mode != "command":           # a stub: no session, so nothing to compare
        return ""
    new: dict[Path, dict] = {}
    wrote: list[Path] = []
    record = cfg.process_dir / RECORD_DIR
    try:
        for record, place in _places(cfg, d).items():
            # Held until it is written: a run that starts meanwhile waits, so what is read
            # here holds nothing that its session planted.
            with _locked(record):
                base = _mine(record, place)
                try:
                    runs = _load(record)
                except Unreadable as exc:         # it refuses as it is, never written over
                    new[record] = base or {"place": place, **_unknown(str(exc))}
                    continue
                if base is None:
                    owed = [run for run in runs.values() if not _settled(run)]
                    base = {**(owed[0] if owed else _read(cfg, place)), "place": place}
                new[record] = base
                if runs.get(_TOKEN) != _entry(base):
                    if _TOKEN not in runs:
                        wrote.append(record)
                    _save(record, place, {**runs, _TOKEN: _entry(base)})
    except BaseException as exc:
        for done in wrote:
            _clear(done, new[done]["place"], [_TOKEN])
        if not isinstance(exc, Exception):
            raise
        return _printable(f"what git reads in each target checkout must be on record first, "
                          f"and {record} cannot be written ({exc})")
    _RUN.update(new)
    return ""


def after_session(cfg: Config, d: Path, *, dry_run: bool = False) -> None:
    """Read every checkout the publisher session for bundle ``d`` could reach again, now that
    it has ended, and compare. One that is as it was takes this run out of its record. For
    any other the record stays, and stderr says what changed. Never raises an ``Exception``.

    ``dry_run``: nothing is compared or said. The reading goes into the record beside the
    first one, for the next publish to judge (:func:`_settled`): a plant still refuses then,
    and what the operator changes after this session does not."""
    if cfg.publisher.mode != "command":
        return
    try:
        for record, place in _places(cfg, d).items():   # again: a session can rewrite a brief
            base = _mine(record, place)
            if base is None:                      # named only now, and no checkout is there
                continue
            now = _read(cfg, place)
            found = [] if dry_run else _found(base, now)
            if dry_run:
                kept = _keep(record, base, closing=now["state"])
                if kept:
                    print(_printable(f"publish: {record} cannot be written ({kept}), so a later "
                                     "publish will not know of this publisher session"),
                          file=sys.stderr)
            elif found:
                kept = _keep(record, base)
                if found != base.get("said"):     # not again after each session that follows
                    base["said"] = found
                    print(_said("publish: the publisher session has ended, and publish will "
                                f"refuse {os.path.normpath(place)}: the driver cannot tell that "
                                "its git configuration and hooks are as they were before it.",
                                found, record, in_run=True, kept=kept), file=sys.stderr)
            else:
                _clear(record, place, [_TOKEN])
    except Exception as exc:  # noqa: BLE001 — the records stay, and publish compares again
        print("publish: after the publisher session, the driver could not compare every target "
              f"checkout ({type(exc).__name__}); publish compares again.", file=sys.stderr)


def refusal(cfg: Config, repo_spec: str) -> str:
    """Why publish must not run its git in ``repo_spec``'s checkout now; ``""`` when it may.

    With no session of this run and no record there is nothing to compare. Otherwise the
    checkout is read again and compared with this process's baseline and that of every other
    run on record. Never raises an ``Exception``."""
    place = _checkout_place(cfg, repo_spec)
    record = _record(cfg, place)
    mine = _mine(record, place)
    kept = ""
    try:
        runs = _load(record)
        others = [run for token, run in runs.items() if token != _TOKEN and not _settled(run)]
        now = _read(cfg, place) if mine or others else None
        found = _found(mine, now) if mine else []
        if found:
            kept = _keep(record, mine)
        for run in others:
            found += _found(run, now)
        if not found:
            # That clears every run it was compared with, but for a live one: its session may
            # still be open.
            _clear(record, place, [token for token, run in runs.items()
                                   if token == _TOKEN or _gone(run)])
            return ""
    except Unreadable as exc:
        found = [str(exc)]
    except Exception as exc:  # noqa: BLE001 — whatever it is, the driver cannot tell
        found = [f"the comparison failed ({type(exc).__name__})"]
    return _said(f"publish: refusing to publish into {os.path.normpath(place)}: the driver "
                 "cannot tell that its git configuration and hooks are as they were before the "
                 "publisher session. Publish's own git there has your forge credential and "
                 "would run what a session left. It ran none of it and pushed nothing.",
                 found, record, in_run=mine is not None, kept=kept)


def _said(head: str, found: list[str], record: Path, *, in_run: bool, kept: str) -> str:
    """What was ``found``, with the way out."""
    if kept:
        way_out = (f"Undo the change before you publish again: {record} cannot be written "
                   f"({kept}), so a later process knows of none of this and will not refuse.")
    else:
        # This run goes on by its own memory, so deleting the record tells it nothing.
        once = " once this run has ended" if in_run else ""
        way_out = ("Undo the change and publish again. Or, if it is yours or you have looked "
                   f"it over, delete {_to_delete(record)}{once}: that accepts the checkout's "
                   "git configuration and hooks as they then are. No re-run does that for you.")
    return listed(head, found, way_out)


def listed(head: str, found: list[str], way_out: str) -> str:
    """A refusal as printed: ``head``, what was ``found``, a line each, and the ``way_out``. Each
    line is escaped: a leaf can have chosen a name in it."""
    found = list(dict.fromkeys(found))
    lines = [head, *(f"  - {line}" for line in found[:_LISTED])]
    if len(found) > _LISTED:
        lines.append(f"  - and {len(found) - _LISTED} more")
    return "\n".join(map(_printable, (*lines, way_out)))
