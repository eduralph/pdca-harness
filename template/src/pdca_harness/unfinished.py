"""The on-disk record that gate rows could write a bundle and were not judged yet (#1294).

A bundle's state is its files, so whoever writes the files decides the state. The rows of a
gate run (a settled round's too) can write into the bundle, so the driver compares it before
and after them, and undoes or refuses what it finds (``gates._Watch``, #909). It holds that
comparison in memory: a driver that dies in between leaves nothing to say one was owed, and
the next command would read what a row planted as evidence.

This module is that record. Just before the first row starts, the driver writes one small file
for the bundle (:func:`open_window`): the kind and content digest of each entry the comparison
covers, or the kind alone of a directory that it does not look into. Once the comparison is
done, and the bundle reads as recorded again, the record goes (:meth:`Window.close`). A record
whose window no live run has open says that the bundle was not judged, so it is compared then:

* nothing differs: the bundle is not held, and reads as its files say, as after any crash.
  The record stays all the same, whatever reads, refuses or finds nothing to do: a row the
  dead run started may still be running, and only the record shows what it writes next. The
  first command that goes on to write to the bundle removes it, right before that write
  (:func:`settle`), so the driver's own later files are never compared with it. A gate run
  keeps it until its own record takes its place, so none is missing in between: only the few
  files the driver itself writes on the way there are left out of it (``settle(only=…)``);
* something differs, or that cannot be told: the bundle is held (:func:`found`). It reads
  ``HELD`` for every reader (``hold.held``) until its entries read as recorded again, or a
  human deletes the record to accept the bundle as it stands.

So a command asks :func:`stop_line` first, and :func:`settle` only once nothing is left that
could keep it from writing. One that goes on with several bundles or with none settles them all
or none (:func:`settle_all`), as a session does that picks its bundles itself and so can write
any of them (:func:`before_session`). The record says only whether the bundle's files may be
read as evidence yet, never which state they mean (ADR-0026).

Nor can it say who changed a file: an operator who edits one beside a leftover record has the
bundle held by it. A command that leaves them §6 rows to tick in SUMMARY.md names the record, so
that they can delete it first (:func:`edit_line`). One that keeps a bundle from its Do and asks
for another brief.md does not: there they learn of it only once the bundle is held, by a line
that says that the change can be their own.

**Where.** ``<bundle root>/.unfinished-beats/``, outside every bundle, so a row that clears
its bundle does not take it along, and found from the bundle's path alone. It is keyed by the
bundle's path under that root (``issue_7``, ``completed/issue_7``), so an instance that is
renamed or mounted elsewhere keeps its holds; a bundle that is a link to another one there
answers for that one's record too. It is local to one host, like a drive claim.

**Whether the window is still open** is a lock, never a pid: the run holds an exclusive lock
on the ``.lock`` file beside the record from before the record is written until the comparison
is over, and the OS drops it when that process dies. The handle is not inherited, so a row
that outlives the driver does not keep it. Everyone else takes it SHARED, a command about to
remove a leftover included, so none of them is ever taken for that run. Those that remove or
rewrite a leftover do so one at a time, by an exclusive lock on the ``.settling`` file there,
which no reader asks for: else one of them could write back a record that another had just
removed (:func:`_claim`). A run also knows its own windows without the lock, which it cannot see
where ``flock`` is emulated per process (NFS). As for a drive claim, no lock file is ever
deleted.

Asking (:func:`found`, :func:`stop_line`) changes nothing and prints nothing. Only a path
confirmed to be absent counts as absent: any other failure to look is "cannot be told", and
what cannot be told is held.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import secrets
import stat
import sys
import tempfile
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import IO, NamedTuple

from .worktree import _lock_file, _small_file

#: Where the records live, under the bundle root. Gitignored in the render
#: (``.gitignore.jinja``): keep the two in step (a test asserts it).
RECORD_DIR = ".unfinished-beats"
#: The record's format. One of any other version cannot be read, so it holds its bundle.
_VERSION = 1
#: The window a record names: the rows of a gate run. This version cannot judge any other, so
#: a record that names one holds its bundle too.
_GATES = "gates"
#: The largest record this writes, or reads back.
_RECORD_MAX = 16 * 1024 * 1024
#: How often a record that changes while it is read is read again.
_READ_AGAIN = 5
#: How long a command that is to remove or rewrite leftover records waits, in all, for others
#: that are at the same ones, in seconds.
_PATIENCE = 5.0
#: How an entry reads that could not be read whole.
_UNREADABLE = ["?", ""]
#: What :func:`open_window` is given instead of a fingerprint for a directory of which the run's
#: own comparison sees only that it is one: what a row writes in it is no change then.
DIRECTORY = (("", "dir"),)
#: How the record keeps that: the kind, and no digest.
_DIRECTORY = ["dir", ""]
#: How a bundle that is no longer at its path differs. Nothing is held there (:func:`found`),
#: but the record of it stays.
_GONE = (".", "went")

#: This process's open windows, by record. Weak, so a window that nothing refers to any more
#: is not open, as its lock is then dropped too.
_OPEN: weakref.WeakValueDictionary[str, Window] = weakref.WeakValueDictionary()
#: Guards :data:`_OPEN` and the lock files: closing ANY handle on one drops the process's own
#: lock on it where ``flock`` is emulated, so no probe may run beside an open.
_GUARD = threading.RLock()


class Unrecorded(Exception):
    """The window could not be recorded, so no row may be started. The message says why and
    what to do about it, as a clause."""


class Unsettled(Exception):
    """A bundle may not be written to (:func:`before_write`). The message is the whole line."""


class Held(NamedTuple):
    """Why a bundle is held by its record."""
    record: Path                     # or their directory, when that cannot be looked into
    differ: list[tuple[str, str]]    # each entry that differs, with how
    why: str                         # what stopped the comparison, "" when it was made


# ----------------------------------------------------------------------------
# What a path is. Only a confirmed absence is one: `os.path.lexists`, `Path.exists` and a
# lenient `os.path.realpath` also answer "not there" for a lookup the host denied.
# ----------------------------------------------------------------------------
def _absent(p: Path) -> bool:
    """Is nothing at ``p``? Raises ``OSError`` when that cannot be told."""
    try:
        os.lstat(p)
    except FileNotFoundError:
        return True
    return False


def _resolved(p: str | os.PathLike) -> str:
    """``p`` with every link followed, also when its end is not there (yet). Raises ``OSError``
    when a link or directory on the way cannot be read."""
    try:
        return os.path.realpath(p, strict=True)
    except FileNotFoundError:
        return os.path.realpath(p)


# ----------------------------------------------------------------------------
# What an entry reads as, and what differs from a record.
# ----------------------------------------------------------------------------
def _mark(fingerprint: tuple) -> list[str] | None:
    """A ``do_safety._fingerprint`` as the record keeps it: the entry's kind and a digest of
    its content (none for :data:`DIRECTORY`), or None for no entry there. Permission bits are
    left out: a file the human put back is equal, whatever its mode, inode or times are now."""
    if fingerprint == (("", "gone"),):
        return None
    if fingerprint == DIRECTORY:
        return _DIRECTORY
    nodes = [_bare(node) for node in fingerprint]
    if any(kind == "?" for _, kind, *_ in nodes):
        return _UNREADABLE
    if len(nodes) == 1 and nodes[0][1] == "file":
        return ["file", nodes[0][3]]     # the file's own sha256, as `sha256sum` prints it
    return [nodes[0][1], hashlib.sha256(json.dumps(nodes).encode("ascii")).hexdigest()]


def _bare(node: tuple) -> list:
    """One node of a fingerprint without its permission bits."""
    rel, kind, *rest = node
    if kind == "link":
        target, content = rest
        return [rel, kind, target, *_bare(("", *content))[1:]]
    return [rel, kind, *(rest[:-1] if kind in ("dir", "file", "other") else rest)]


def _now(p: Path, was: list[str] | None) -> list[str] | None:
    """What the entry at ``p``, a path in a bundle that was just listed, reads as now, to compare
    with ``was``, what the record says of it: a directory recorded by its kind alone is looked
    into no further. Nothing can be under something that is no directory, so that is absent too,
    as it is for the gate run's own survey (``gates._node``)."""
    from . import do_safety   # lazy: it imports state, which asks this module through hold
    try:
        mode = os.lstat(p).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return _UNREADABLE
    if was == _DIRECTORY and stat.S_ISDIR(mode):
        return was
    return _mark(do_safety._fingerprint(p))


def _over(name: str) -> list[str]:
    """Each directory of the bundle on the way to its path ``name``, the outermost first."""
    return [str(p) for p in reversed(PurePosixPath(name).parents) if p.name]


def _not_directories(at: Path, names: Iterable[str]) -> dict[str, str]:
    """What stands in the bundle at ``at`` on the way to a path of ``names`` (:func:`_over`) and is
    no real directory, in words. The path alone does not show it: through a link to a copy it
    reads as before, while whoever can write the copy decides what it reads next. What is not
    there, or cannot be looked at, is left out: the path itself then reads so."""
    out = {}
    for over in sorted({p for name in names for p in _over(name)}):
        with contextlib.suppress(OSError):
            mode = os.lstat(at / over).st_mode
            if not stat.S_ISDIR(mode):
                out[over] = (f"a link to {json.dumps(os.readlink(at / over))}"
                             if stat.S_ISLNK(mode) else "no directory")
    return out


def _compare(at: Path, rec: dict) -> list[tuple[str, str]]:
    """Each entry of the bundle at ``at`` that differs from ``rec``: those the gate run's own
    comparison covers (``gates._Watch``), so every one some beat owns, and each path the
    record names, also when only the way to it leads through something else than a directory,
    or than what stood there. Raises when the bundle cannot be read."""
    from . import state   # lazy: it asks this module, through hold
    entries = rec["entries"]
    out = ([] if set(rec["leads_to"]) & set(_leads_to(at)) else
           [(".", "is no longer the directory that stood there")])
    names = [n for n in os.listdir(at) if state.evidence_owners(n)]
    swapped = {over: what for over, what in
               _not_directories(at, (*entries, *rec["paths"])).items()
               if what != rec["not_directories"].get(over)}
    for name in sorted({*names, *entries, *rec["paths"]}.difference(rec["left_out"])):
        was = entries.get(name)
        now = _now(at / name, was)
        over = next((p for p in _over(name) if p in swapped), None)
        if now == _UNREADABLE:
            out.append((name, "cannot be read"))
        elif over is not None:
            out.append((name, f"changed with {json.dumps(over)}, which is {swapped[over]} now"))
        elif now != was:
            out.append((name, "went" if now is None else "appeared" if was is None else
                        "is no directory now" if was == _DIRECTORY else "changed"))
    return out


# ----------------------------------------------------------------------------
# Which record is a bundle's.
# ----------------------------------------------------------------------------
def _split(d: object) -> tuple[Path, str]:
    """The bundle root ``d`` lies in, as ``d`` gives it, and the bundle's path under it
    (``issue_7``, ``completed/issue_7``). The path is read as the kernel reads it: a ``..`` in
    it is resolved, never folded by name."""
    p = Path(d).absolute()
    if p.name in ("", os.pardir):
        p = Path(_resolved(p))
    if p.parent.name == "completed":
        return p.parent.parent, f"completed/{p.name}"
    return p.parent, p.name


def _place(d: object) -> tuple[str, str]:
    """:func:`_split`, with the root resolved."""
    root, key = _split(d)
    return _resolved(root), key


def _stem(key: str) -> str:
    """What the files of the bundle at ``key`` are named, less their suffix: its name, for a
    human who reads the directory, and a digest of ``key``, which tells an archived bundle
    from an active one."""
    return (f"{os.path.basename(key)[:100]}-"
            f"{hashlib.sha256(os.fsencode(key)).hexdigest()[:12]}")


def _records(d: object) -> list[tuple[Path, Path]]:
    """Each record bundle ``d`` answers for, there or not, with the bundle's path that it is
    keyed by: the bundle's own and, for a link to another bundle under the same root, that
    one's. Raises ``OSError`` when the paths cannot be followed."""
    root, key = _place(d)
    keys, stands = [key], os.path.join(root, key)
    real = _resolved(stands)
    if real != stands:
        there, other = _place(real)
        if there == root and other != key:
            keys.append(other)
    return [(Path(root, k), Path(root, RECORD_DIR, f"{_stem(k)}.json")) for k in keys]


def _left(d: object) -> list[tuple[Path, Path]]:
    """:func:`_records`, but none where their directory is not there: no gate run was ever
    recorded under this root, so nothing about the bundle is asked. Raises ``OSError`` when it
    cannot be told what is in that directory."""
    root = _split(d)[0] / RECORD_DIR
    try:
        os.listdir(root)
    except FileNotFoundError:
        return []
    return _records(d)


def _recorded(root: Path) -> list[Path]:
    """Each bundle directly under ``root`` that a record can be of, there or not. Told by the
    record's name alone (:func:`_stem`), so for one that cannot be read too; not for a bundle
    whose own name is cut short in it. Raises ``OSError`` when it cannot be told."""
    try:
        names = os.listdir(root / RECORD_DIR)
    except FileNotFoundError:
        return []
    return [root / n.rpartition("-")[0] for n in names if n.endswith(".json")]


def _leads_to(at: Path) -> list[str]:
    """What stands at bundle path ``at``: its own path under the root for a directory that
    stands there itself; for a link, what it leads to, by the path from the root and by the
    whole path. One of the two stays as it was when only the instance moved, so a record
    whose list shares nothing with this one was made of another directory."""
    root, key = _place(at)
    real = _resolved(at)
    if real == os.path.join(_resolved(at.parent), at.name):
        return [key]
    try:
        return [os.path.relpath(real, root), real]
    except ValueError:      # on another drive (Windows)
        return [real]


# ----------------------------------------------------------------------------
# The record on disk, and the lock beside it.
# ----------------------------------------------------------------------------
def _read(record: Path) -> bytes | str | None:
    """The record's bytes, None when there is none, or "?" when it cannot be read."""
    return _small_file(record, _RECORD_MAX)


def _load(raw: bytes | str) -> dict:
    """The record ``raw`` holds. Raises ``ValueError`` for one this version did not write."""
    if isinstance(raw, str):
        raise ValueError("the record is no regular file the driver can read")
    rec = json.loads(raw)
    if not isinstance(rec, dict) or rec.get("version") != _VERSION:
        raise ValueError("the record is of another version")
    if rec.get("window") != _GATES:
        raise ValueError("the record is of a window this version does not know")
    if not (all(isinstance(rec.get(k), dict) for k in ("entries", "not_directories"))
            and all(isinstance(rec.get(k), list) for k in ("leads_to", "paths", "left_out"))):
        raise ValueError("the record is not whole")
    return rec


def _dump(rec: dict) -> bytes:
    return (json.dumps(rec, indent=1) + "\n").encode("ascii")


def _save(path: Path, raw: bytes) -> None:
    """Write a record in one step, over the one there if there is one: whole or not at all."""
    fd, tmp = tempfile.mkstemp(prefix=".writing-", dir=path.parent)
    try:
        with open(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _lock_shared(fh: IO[bytes]) -> None:
    """Take a lock without waiting that any number of readers can hold at once. Windows has
    none (``msvcrt``), so a reader there can meet another one, and tries again."""
    if os.name == "nt":  # pragma: no cover — exercised only on Windows
        _lock_file(fh, wait=False)
    else:
        import fcntl
        fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)


def _try_lock(fh: IO[bytes], *, shared: bool = False, until: float = 0.0) -> bool:
    """Take a lock; False when somebody else has it, and still has it at ``until`` if that is
    given (as ``time.monotonic`` counts). An exclusive one is tried a few times in any case, as
    a reader may just be holding the lock; a shared one goes with a reader's."""
    from .drive_claim import _PEEK_RETRIES, _contended   # lazy: it imports act, and act state
    tries = 1 if shared and os.name != "nt" else _PEEK_RETRIES
    while True:
        try:
            if shared:
                _lock_shared(fh)
            else:
                _lock_file(fh, wait=False)
            return True
        except OSError as exc:
            if not _contended(exc):
                raise
        tries -= 1
        if tries <= 0 and time.monotonic() >= until:
            return False
        time.sleep(0.005)


def _live(record: Path) -> bool:
    """Is the window of ``record`` still open in a live run, this one included? Where that
    cannot be told it is not: the comparison then decides. Nobody who asks waits for a writer,
    as opening a FIFO would (:func:`worktree._small_file`)."""
    with _GUARD:
        if str(record) in _OPEN:
            return True
        try:
            with open(record.with_suffix(".lock"), "rb", opener=lambda path, flags: os.open(
                    path, flags | getattr(os, "O_NONBLOCK", 0))) as fh:
                return not _try_lock(fh, shared=True)      # closing it gives the lock back
        except OSError:
            return False


# ----------------------------------------------------------------------------
# Judging a record.
# ----------------------------------------------------------------------------
def _against(at: Path, record: Path, raw: bytes | str) -> Held | None:
    """Why ``raw``, read at ``record``, holds the bundle at ``at``, or None: nothing differs."""
    try:
        differ, why = [_GONE] if _absent(at) else _compare(at, _load(raw)), ""
    except Exception as exc:  # noqa: BLE001 — not shown to be as it was: held
        differ, why = [], f"{type(exc).__name__}: {exc}"
    return Held(record, differ, why) if differ or why else None


def _judge(at: Path, record: Path, *, locked: bool = False) -> Held | None:
    """Why the bundle at ``at`` is held by ``record``, or None. ``locked``: the caller holds the
    record's lock, so no run has its window open and none can open one."""
    held = None
    for _ in range(_READ_AGAIN):
        raw = _read(record)
        # The record first, then its lock: a run holds the lock before it writes the record.
        if raw is None or (not locked and _live(record)):
            return None
        held = _against(at, record, raw)
        if held is None or held.differ == [_GONE]:
            return None
        if _read(record) == raw:
            return held
        # Another run settled this record, and wrote to the bundle, while it was compared.
    return held


def _leftover(at: Path, record: Path) -> Held | bool:
    """Judge ``record`` while no window can open or close on it, and so for good: a run that
    had its window open a moment ago (:func:`found` then says nothing) can have closed it
    since with something left. Returns why the bundle is held; else whether a live run has the
    window open. The lock is SHARED: a reader that met an exclusive one would take this run for
    the one with the window open, and read a held bundle as its files say. Raises ``OSError``
    when the record cannot be locked."""
    with open(record.with_suffix(".lock"), "a+b") as fh:
        if not _try_lock(fh, shared=True):
            return True
        return _judge(at, record, locked=True) or False


def _claim(record: Path, locks: contextlib.ExitStack, until: float) -> bytes | None:
    """Have leftover ``record`` for this command alone, to remove or rewrite it, until ``locks``
    is closed. Returns what it holds, or None: no record, or one whose window a live run, this
    one included, has open. Of the two locks, the one on the ``.settling`` file lets such
    commands in one at a time, each until it is done, also with putting back a record it had
    removed; no reader asks for it. The other keeps windows from opening, SHARED as in
    :func:`_leftover`. Raises ``OSError`` when another command does not make room by the time
    ``until``, or this one cannot lock the record, or cannot read it and so not put it back."""
    turn = record.with_suffix(".settling")
    if str(record) in _OPEN or (_read(record) is None and _absent(turn)):
        return None
    if not _try_lock(locks.enter_context(open(turn, "a+b")), until=until):
        raise BlockingIOError("another command is settling it")
    if not _try_lock(locks.enter_context(open(record.with_suffix(".lock"), "a+b")), shared=True):
        return None
    raw = _read(record)
    if isinstance(raw, str):
        raise OSError("it is no regular file the driver can read")
    return raw


def _without(raw: bytes, names: Iterable[str]) -> bytes:
    """The record ``raw`` with ``names`` left out of what a bundle is compared by, besides what
    it left out already."""
    rec = _load(raw)
    rec["left_out"] = sorted({*rec["left_out"], *names})
    return _dump(rec)


def found(d: object) -> Held | None:
    """Why bundle ``d`` is held by its record, or None: no record, one whose window a live run
    still has open, no bundle there, or nothing that differs; and for a ``d`` that is no path,
    so no bundle. No side effect, never raises: any fault in the look itself is held."""
    where = Path(RECORD_DIR)
    try:
        try:
            p = Path(d)
        except TypeError:
            return None
        where = _split(p)[0] / RECORD_DIR
        for at, record in _left(p):
            where = record
            held = _judge(at, record)
            if held is not None:
                return held
    except Exception as exc:  # noqa: BLE001 — unanswerable: held
        return Held(where, [], f"{type(exc).__name__}: {exc}")
    return None


# ----------------------------------------------------------------------------
# A window this run has open.
# ----------------------------------------------------------------------------
class _Record(NamedTuple):
    """One record of an open window."""
    at: Path              # the bundle's path that it is keyed by
    path: Path
    raw: bytes            # what it holds
    was: bytes | None     # the leftover it took the place of
    lock: IO[bytes]       # the lock file, open and locked


class Window:
    """The window this run has open on bundle ``d``, from :func:`open_window`."""

    def __init__(self, d: Path) -> None:
        self.d = d
        self._open: list[_Record] = []
        self._said = ""

    def close(self, *, keep: bool = False) -> str:
        """The comparison is over: remove the record if the bundle reads as recorded, and else
        keep it, so the bundle is held from here on, for this run too. ``keep``: the driver
        itself saw that another directory stands there now, so the record stays whatever that
        one holds.

        Returns "" when nothing here stops what comes next, else what to add to the caller's own
        line: why every later command stops at the bundle, which is not always that something
        in it differs, and the way out. A caller that gets one writes nothing more to the
        bundle. A second call answers as the first did. Raises no ``Exception``."""
        if self._open:
            try:
                held = next(filter(None, (_against(r.at, r.path, r.raw) for r in self._open)),
                            None)
                if held is None and not keep:
                    self._said = self._drop()
                else:
                    self._said = self._keep() or ("" if held is None else _note(held))
            finally:
                self._release()
        return self._said

    def _drop(self) -> str:
        said = ""
        for r in self._open:
            try:
                r.path.unlink(missing_ok=True)
            except OSError as exc:
                said = said or (
                    f" Every later command stops at the bundle: what the rows left in it was "
                    f"judged, and nothing there is wrong, but the record "
                    f"{json.dumps(str(r.path))} could not be removed ({json.dumps(str(exc))}). "
                    "Delete that file by hand.")
        return said

    def _keep(self) -> str:
        """The record stays; one that was changed or taken away meanwhile is written again. What
        to say when that cannot be done, as then nothing on disk holds the bundle."""
        said = ""
        for r in self._open:
            if _read(r.path) == r.raw:
                continue
            try:
                r.path.parent.mkdir(exist_ok=True)
                _save(r.path, r.raw)
            except OSError as exc:
                said = said or (
                    f" A later command may take what is there for evidence: the record "
                    f"{json.dumps(str(r.path))} was changed or taken away while the rows ran, and "
                    f"could not be written again ({json.dumps(str(exc))}). Put right by hand what "
                    "is named here before you run one.")
        return said

    def _take(self, at: Path, path: Path, rec: dict) -> None:
        """Write ``rec`` at ``path``, for the bundle at ``at``. A leftover there is judged first
        and then replaced in one step, so there is no moment without a record: what was planted
        before the caller read its entries differs from the one, what is planted later from
        the other."""
        raw = _dump({**rec, "bundle": _place(at)[1], "leads_to": _leads_to(at)})
        if len(raw) > _RECORD_MAX:
            raise OSError(f"it would be larger than {_RECORD_MAX} bytes")
        path.parent.mkdir(exist_ok=True)
        if str(path) in _OPEN:
            raise BlockingIOError("this run has a window open on the bundle already")
        was = _read(path)
        left = was is not None and _leftover(at, path)
        if isinstance(left, Held):
            raise Unrecorded(_line(self.d, left).removesuffix("."))
        fh = open(path.with_suffix(".lock"), "a+b")
        self._open.append(_Record(at, path, raw, was, fh))
        if left or not _try_lock(fh):
            # A live run keeps readers out too. One who only judges the record lets them in.
            raise BlockingIOError("another live run has a window open on the bundle"
                                  if left or not _try_lock(fh, shared=True) else
                                  "another command is just comparing the bundle with it")
        if _read(path) != was:
            raise BlockingIOError("another run has just left one there")
        _save(path, raw)
        _OPEN[str(path)] = self

    def _undo(self) -> None:
        """Not all of the window's records could be written, so no row is started: each that was
        goes, and what stood there before is put back."""
        for r in self._open:
            if str(r.path) in _OPEN:
                with contextlib.suppress(OSError):
                    if r.was is None:
                        r.path.unlink(missing_ok=True)
                    else:
                        _save(r.path, r.was)
        self._release()

    def _release(self) -> None:
        with _GUARD:
            records, self._open = self._open, []
            for r in records:
                _OPEN.pop(str(r.path), None)
                with contextlib.suppress(OSError):
                    r.lock.close()                     # and with it the lock


def open_window(d: Path, entries: Mapping[str, tuple]) -> Window:
    """Record that gate rows may write bundle ``d``: the last thing the driver does before it
    starts the first one. ``entries``: each path the run's own comparison covers, there or not,
    as ``do_safety._fingerprint`` gave it, or :data:`DIRECTORY`. A leftover record that holds
    nothing is replaced; the caller must not have it removed first. Raises :class:`Unrecorded`
    when the window cannot be recorded, and no row may then be started."""
    marks = {n: _mark(fingerprint) for n, fingerprint in entries.items()}
    rec = {"version": _VERSION, "window": _GATES, "bundle": "", "leads_to": [],
           "opened": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
           "token": secrets.token_hex(8),
           "entries": {n: mark for n, mark in sorted(marks.items()) if mark is not None},
           "paths": sorted(n for n, mark in marks.items() if mark is None),
           "not_directories": _not_directories(d, marks), "left_out": []}
    out, where = Window(d), Path(d).parent / RECORD_DIR
    try:
        with _GUARD:
            for at, path in _records(d):
                where = path
                out._take(at, path, rec)
    except BaseException as exc:
        out._undo()
        if not isinstance(exc, OSError):
            raise
        parent = where if where.name == RECORD_DIR else where.parent
        remedy = ("let that one finish" if isinstance(exc, BlockingIOError) else
                  f"make {json.dumps(str(parent))} a writable directory on a filesystem that "
                  "supports file locks")
        raise Unrecorded(
            f"what the bundle held before it could not be recorded in {json.dumps(str(where))} "
            f"({json.dumps(str(exc))}), so if the driver were killed meanwhile, what a row left "
            f"in the bundle would later read as evidence. To go on, {remedy}, then re-run"
        ) from exc
    return out


# ----------------------------------------------------------------------------
# What a command asks before it drives a bundle, and before it writes to one.
# ----------------------------------------------------------------------------
def stop_line(d: object) -> str:
    """What a command asks first: the line for one that would drive bundle ``d`` while its
    record holds it, or "". The caller puts its own name in front."""
    held = found(d)
    return "" if held is None else _line(d, held)


def settle(d: Path, *, only: Iterable[str] | None = None) -> str:
    """What a command does right before the first thing it writes to bundle ``d``, or before it
    makes a bundle there: "" when it may go on, else the line saying why not, for the caller to
    print and stop on. A leftover record that holds nothing is removed, so what the driver
    writes from here on is never compared with it. Never earlier than that write: a command
    that can still refuse, fail, or find nothing to do, would take the record away for nothing,
    while a row of the dead run may yet write.

    ``only``: the record stays, with just these entries left out of it besides. They are what
    the driver writes on the way to a gate run (:func:`open_window`), which can take a while (a
    lane to wait for, a tree to build) and whose record then takes this one's place.

    A window a live run has open is left alone."""
    return next(iter(settle_all([d], only=only)), "")


def settle_all(bundles: Iterable[Path], *, only: Iterable[str] | None = None,
               skip_held: bool = False) -> list[str]:
    """:func:`settle` for a command that goes on with all of ``bundles`` or with none: no record
    is gone when it stops. So it first has every record for itself (:func:`_claim`), which shows
    whether each can go, and only then removes the first. When one does not go all the same, or
    the command is interrupted there, those before it are written again. Returns the lines to
    stop on, none when it may go on: one for each bundle that is held, and one that names every
    record in the way. ``skip_held``: a bundle that is held stays so, and does not stop this
    command."""
    names = None if only is None else sorted(set(only))
    held: list[str] = []
    stuck: list[tuple[Path, Path, Exception]] = []
    left: dict[Path, tuple[Path, Path]] = {}      # a bundle and a link to it share a record
    mine: dict[Path, tuple[Path, Path, bytes]] = {}
    lost = ""
    with _GUARD, contextlib.ExitStack() as locks:
        for d in sorted(bundles):         # all before the first lock: the look opens those files
            line = stop_line(d)
            if line:
                held += [] if skip_held else [line]
                continue
            try:
                for at, record in _left(d):
                    left.setdefault(record, (d, at))
            except OSError as exc:        # only since that look
                held.append(_line(d, Held(Path(d).parent / RECORD_DIR, [],
                                          f"{type(exc).__name__}: {exc}")))
        until = time.monotonic() + _PATIENCE
        for record, (d, at) in sorted(left.items()):     # so no two commands wait for each other
            try:
                raw = _claim(record, locks, until)
            except OSError as exc:
                # Where no record is, none is in the way, unless one is just being put back.
                if isinstance(exc, BlockingIOError) or _read(record) is not None:
                    stuck.append((d, record, exc))
                continue
            if raw is not None:
                mine[record] = (d, at, raw)
        gone: list[Path] = []             # to be written again, unless all of them went
        try:
            for record, (d, at, raw) in ({} if held or stuck else mine).items():
                why = _judge(at, record, locked=True)   # once more: a row can have written since
                if why is not None:
                    held += [] if skip_held else [_line(d, why)]
                    continue
                gone.append(record)
                try:
                    if names is None:
                        record.unlink(missing_ok=True)
                    else:
                        _save(record, _without(raw, names))
                except (OSError, ValueError) as exc:
                    gone.pop()
                    stuck.append((d, record, exc))
            if not (held or stuck):
                gone = []
        finally:
            for record in gone:
                try:
                    _save(record, mine[record][2])
                except OSError as exc:
                    lost += (f" And {json.dumps(str(record))}, which was gone by then, could not "
                             f"be written again ({json.dumps(str(exc))}): nothing holds that "
                             "bundle now, whatever a row of that run still writes to it.")
    lines = [*held, *([_in_the_way(stuck, rewrite=names is not None)] if stuck else [])]
    return [*lines[:-1], lines[-1] + lost] if lines else []


def stopped(d: object, who: str) -> bool:
    """Whether bundle ``d``'s record stops command ``who`` at its intake (:func:`stop_line`):
    the line is then out, on stderr."""
    return _tell(stop_line(d), who)


def may_write(d: Path, who: str, *, only: Iterable[str] | None = None) -> bool:
    """Whether command ``who`` may write to bundle ``d`` now (:func:`settle`): the line is
    out, on stderr, when it may not."""
    return not _tell(settle(d, only=only), who)


def may_write_all(bundles: Iterable[Path], who: str) -> bool:
    """:func:`may_write` for all of ``bundles`` or for none (:func:`settle_all`)."""
    lines = settle_all(bundles)
    for line in lines:
        _tell(line, who)
    return not lines


def before_write(d: Path, *, only: Iterable[str] | None = None) -> None:
    """:func:`settle` for a writer further down a command, right before its write and behind its
    own refusals: raises :class:`Unsettled` with the line when that write may not be made."""
    line = settle(d, only=only)
    if line:
        raise Unsettled(line)


def before_session(root: Path, *, leave: Callable[[Path], bool]) -> None:
    """:func:`before_write` for a session that picks its bundles itself (the Plan session of a
    CSV batch): it can write any under ``root``, or make one again that was removed, so every
    leftover record there that holds nothing goes first, or none does (:func:`settle_all`). Not
    that of a bundle ``leave`` answers for: the command has no business with it, so nothing is
    settled for it. A bundle that is held stays held, and stops what would drive it, not the
    session. Raises :class:`Unsettled` when a record cannot be removed, or their directory cannot
    be read: every bundle is held then."""
    try:
        bundles = _recorded(root)
    except OSError as exc:
        where = Held(root / RECORD_DIR, [], "")
        raise Unsettled(f"{json.dumps(str(where.record))}, where unfinished gate runs leave their "
                        f"records, cannot be read ({json.dumps(str(exc))}), so every bundle beside "
                        f"it is held, and no session was started. {_ways_out(where)}, then "
                        "re-run.") from exc
    lines = settle_all([d for d in bundles if not leave(d)], skip_held=True)
    if lines:
        raise Unsettled(f"{lines[0]} No session was started, as it could write any bundle.")


def edit_line(d: object) -> str:
    """What a command adds where it lists §6 rows for the operator to tick in bundle ``d`` (C6
    does) and writes nothing itself, so that a leftover record which holds nothing stays: the
    edit would read as a row's and hold the bundle, so that file has to go first. "" when there is
    none, or a live run has its window open."""
    held = found(d)
    if held is not None:
        return _line(d, held)
    try:
        left = [json.dumps(str(r)) for _, r in _left(d) if _read(r) is not None and not _live(r)]
    except OSError:          # only since that look: the next command that asks says so
        left = []
    if not left:
        return ""
    return (f"{Path(os.fspath(d)).name} — an unfinished gate run left the record "
            f"{' and '.join(left)}. The bundle reads as it did before that run, but the record "
            "cannot tell your own edit from a gate row's: tick a box in SUMMARY.md while it is "
            "there, and the bundle is held. So first make sure that the row that run had started "
            f"has ended, then delete {'that file' if len(left) == 1 else 'those files'}, and only "
            "then edit.")


def say_before_edit(d: object, who: str) -> None:
    """:func:`edit_line`, said by command ``who`` on stderr."""
    _tell(edit_line(d), who)


def _tell(line: str, who: str) -> bool:
    if line:
        print(f"{who}: {line}", file=sys.stderr, flush=True)
    return bool(line)


# ----------------------------------------------------------------------------
# What the operator is told.
# ----------------------------------------------------------------------------
def _what(held: Held) -> str:
    """Each entry that differs, with how: every name through ``json.dumps``, so none can split
    the line, and every name, as each one is to be put right."""
    if held.why:
        return f"what changed since cannot be told ({json.dumps(held.why)})"
    by: dict[str, list[str]] = {}
    for name, how in held.differ:
        by.setdefault(how, []).append(name)
    return "; ".join(f"{'the bundle itself' if names == ['.'] else json.dumps(names)} {how}"
                     for how, names in by.items())


def _ways_out(held: Held) -> str:
    record = json.dumps(str(held.record))
    if held.record.name == RECORD_DIR:       # not one bundle's: deleting it would release all
        return (f"Make {record} a directory the driver can read again, or take away what "
                "stands there if it holds no record")
    right = ("Put each entry named here right by hand (take out what appeared, restore what "
             "changed or went)" if held.differ else
             "Make the bundle and the record readable to the driver again, so that it can be "
             "told")
    return f"{right}, or delete {record} to accept the bundle as it now stands"


def _line(d: object, held: Held) -> str:
    # What a record that cannot be read is about is not known: it can be a later version's.
    ran, that = (("gate rows ran on it", "the row") if held.differ else
                 ("something that can write it ran", "what"))
    own = (" An edit of your own since then (a box ticked in SUMMARY.md, a revised brief.md) reads "
           "as a row's change too: if that is all that changed, delete the record, as putting the "
           "file back would undo your edit." if held.differ else "")
    return (f"{Path(os.fspath(d)).name} is held — {ran}, and the driver died before it could "
            f"check what that left, or could not undo all of it or remove its record "
            f"afterwards: {_what(held)}. None of it is evidence, so the command goes no further "
            f"with the bundle. First make sure that {that} the driver had started has ended, as it "
            f"can still be running and write to the bundle. {_ways_out(held)}, then re-run.{own}")


def _in_the_way(stuck: list[tuple[Path, Path, Exception]], *, rewrite: bool) -> str:
    """The line for bundles that nothing holds, but whose records this command cannot settle:
    each record, with why."""
    names, one = ", ".join(dict.fromkeys(Path(d).name for d, *_ in stuck)), len(stuck) == 1
    could_not = f"which could not be {'rewritten' if rewrite else 'removed'}"
    records = ", and ".join(f"the record {json.dumps(str(record))}, {could_not} "
                            f"({json.dumps(str(exc))})" for _, record, exc in stuck)
    remedy = ("Let that command finish" if any(isinstance(exc, BlockingIOError)
                                               for *_, exc in stuck) else
              f"Delete {'that file' if one else 'those files'} by hand")
    return (f"{names} — an unfinished gate run left {records}. Nothing in {names} was seen to "
            f"differ from {'it' if one else 'them'}, but whatever this command wrote would later "
            "read as a change a row made, so it goes no further with "
            f"{'the bundle' if one else 'any of them'}. {remedy}, then re-run.")


def _note(held: Held) -> str:
    if held.differ == [_GONE]:
        return (f" No bundle is found at its path now, so none is held there. The record "
                f"{json.dumps(str(held.record))} stays: a bundle put there by hand is held unless "
                "it reads as this one did before. Delete the record to accept it as it is.")
    return (f" Every later command holds the bundle too, by its record: {_what(held)}. "
            f"{_ways_out(held)}.")
