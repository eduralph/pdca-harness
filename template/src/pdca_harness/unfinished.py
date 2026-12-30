"""The on-disk record that a process could write a bundle and was not judged yet (#1294).

A bundle's state is its files, so whoever writes the files decides the state. The rows of a
gate run (a settled round's too), a Do's builder and a sizer pass can write into the bundle, so
the driver compares it before and after them, and undoes or refuses what it finds
(``gates._Watch``, #909; ``do_safety._bring_in``, #976; ``leaves._after_sizer``, #918). It holds
that comparison in memory: a driver that dies in between leaves nothing to say one was owed, and
the next command would read what such a process planted as evidence.

This module is that record. Just before the first row, the builder or the sizer starts, the
driver writes one small file for the bundle (:func:`open_window`): which of these windows it
opens (:data:`GATES`, or since #1295 :data:`DO`, :data:`SIZER`), and the kind and content digest
of each entry the comparison covers, or the kind alone of a directory that it does not look
into. Once the comparison is done, and the bundle reads as recorded again, the record goes
(:meth:`Window.close`). A record whose window no live run has open says that the bundle was not
judged, so it is compared then:

* nothing differs: the bundle is not held, and reads as its files say, as after any crash.
  The record stays all the same, whatever reads, refuses or finds nothing to do: a process the
  dead run started may still be running, and only the record shows what it writes next. The
  first command that goes on to write to the bundle removes it, right before that write
  (:func:`settle`), so the driver's own later files are never compared with it. A gate run or
  a Do keeps it until its own record takes its place, so none is missing in between: only the
  few files the driver itself writes on the way there are left out of it (``settle(only=…)``);
* something differs, or that cannot be told: the bundle is held (:func:`found`). It reads
  ``HELD`` for every reader (``hold.held``) until its entries read as recorded again, or a
  human deletes the record to accept the bundle as it stands.

A comparison that found nothing wrong can leave its record too, where that could not be removed
(its directory is not writable, say). It then says that it was judged, and leaves out what the
driver itself brought in (:meth:`Window._drop`), so that a later command, which it stops as any
leftover does, neither calls that beat unfinished nor takes the driver's files for a finding.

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

**Where.** ``<bundle root>/.unfinished-beats/``, outside every bundle, so a process that clears
its bundle does not take it along, and found from the bundle's path alone. It is keyed by the
bundle's path under that root (``issue_7``, ``completed/issue_7``), so an instance that is
renamed or mounted elsewhere keeps its holds; a bundle that is a link to another one there
answers for that one's record too. It is local to one host, like a drive claim.

**Whether the window is still open** is a lock, never a pid: the run holds an exclusive lock
on the ``.lock`` file beside the record from before the record is written until the comparison
is over, and the OS drops it when that process dies. The handle is not inherited, so a row or
builder that outlives the driver does not keep it. Everyone else takes it SHARED, a command about to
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
import re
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
#: The windows a record can name: the rows of a gate run, a Do's builder, one sizer pass
#: (#1295). This version cannot judge any other, so a record that names one holds its bundle too.
GATES, DO, SIZER = "gates", "do", "sizer"
#: How the name of a record begins while it is being written (:func:`_save`).
_WRITING = ".writing-"
#: What a beat names a file in :data:`RECORD_DIR`: a record, while it is being written and after
#: that, or a lock beside one (:func:`_stem`).
_NAME = re.compile(rf"{re.escape(_WRITING)}[^/]*|[^/]*-[0-9a-f]{{12}}\.(json|lock|settling)")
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


class _Words(NamedTuple):
    """How the operator is told of what a window was open for."""
    ran: str      # what could write the bundle, as a clause
    who: str      # the process that may still be running
    one: str      # whose doing a change can be
    all: str      # what the comparison was of
    beat: str     # what left the record


_WORDS = {
    GATES: _Words("gate rows ran on it", "the row", "a row", "the rows", "gate run"),
    DO: _Words("a builder ran on it", "the builder", "the builder", "the builder", "Do"),
    SIZER: _Words("a sizer ran on it", "the sizer", "the sizer", "the sizer", "sizer pass"),
}
#: The same where the window is not known, or not one alone.
_ANY = _Words("something that can write it ran", "what", "something else", "what ran", "beat")


class Unrecorded(Exception):
    """The window could not be recorded, so nothing it is for may be started. The message says
    why and what to do about it, as a clause."""


class Unsettled(Exception):
    """A bundle may not be written to (:func:`before_write`). The message is the whole line."""


class Held(NamedTuple):
    """Why a bundle is held by its record."""
    record: Path                     # or their directory, when that cannot be looked into
    differ: list[tuple[str, str]]    # each entry that differs, with how
    why: str                         # what stopped the comparison, "" when it was made
    window: str = ""                 # what the record is of, "" when that cannot be told
    judged: bool = False             # the driver had found nothing wrong before (`Window._drop`)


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


def _covers(window: str, name: str) -> bool:
    """Whether the run's own comparison in ``window`` covers top-level bundle entry ``name``,
    there before or not: any that some beat owns, for the rows of a gate run (``gates._Watch``)
    and, bar its verdict, for a sizer (``leaves._sizer_audited``); any that a beat other than Do
    owns, bar the logs the driver writes meanwhile, for a builder (``do_safety._audited``)."""
    from . import do_safety, state   # lazy: state asks this module, through hold
    if window == DO:
        return do_safety._audited(name)
    if window == SIZER:
        from . import leaves
        return leaves._sizer_audited(name)
    return bool(state.evidence_owners(name))


def _compare(at: Path, rec: dict) -> list[tuple[str, str]]:
    """Each entry of the bundle at ``at`` that differs from ``rec``: those the run's own
    comparison covers (:func:`_covers`), and each path the record names, also when only the way
    to it leads through something else than a directory, or than what stood there. One that the
    record says may go (``may_go``) does not differ by being gone. Raises when the bundle cannot
    be read."""
    entries, may_go = rec["entries"], rec["may_go"]
    out = ([] if set(rec["leads_to"]) & set(_leads_to(at)) else
           [(".", "is no longer the directory that stood there")])
    names = [n for n in os.listdir(at) if _covers(rec["window"], n)]
    swapped = {over: what for over, what in
               _not_directories(at, (*entries, *rec["paths"])).items()
               if what != rec["not_directories"].get(over)}
    for name in sorted({*names, *entries, *rec["paths"]}.difference(rec["left_out"])):
        was = entries.get(name)
        now = _now(at / name, was)
        if now is None and name in may_go:
            continue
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
    """:func:`_records`, but none where their directory is not there: no beat was ever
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


def own_entries(d: object) -> set[str]:
    """What the records bundle ``d`` answers for put under the bundle root, by path there: for a
    Do's check of all that lies beside ``d`` (``leaves._siblings_changed``, #1038), to which the
    driver's own record of that Do is no change. Raises ``OSError`` as :func:`_records` does."""
    return {f"{RECORD_DIR}/{record.with_suffix(suffix).name}" for _, record in _records(d)
            for suffix in (".json", ".lock", ".settling")}


def whose(name: str) -> str | None:
    """For the same check: the bundle, by its path under the root, that the file ``name`` in
    :data:`RECORD_DIR` is the record of, or a lock beside one. None where the name does not tell:
    a bundle's own is cut short in it (:func:`_stem`), or the file is no such one."""
    stem, _, suffix = name.rpartition(".")
    last = stem.rpartition("-")[0]
    if not last or suffix not in ("json", "lock", "settling"):
        return None
    return next((key for key in (last, f"completed/{last}") if _stem(key) == stem), None)


def of_a_beat(name: str) -> bool:
    """For the same check: whether ``name``, a path in :data:`RECORD_DIR`, is one that a beat
    gives a file there: a record's, that of one still being written, or of a lock beside one."""
    return _NAME.fullmatch(name) is not None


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
    if rec.get("window") not in (GATES, DO, SIZER):
        raise ValueError("the record is of a window this version does not know")
    rec.setdefault("may_go", [])        # a gate run's of before #1295 has none
    rec.setdefault("judged", False)     # only one that could not be removed says so
    if not (all(isinstance(rec.get(k), dict) for k in ("entries", "not_directories"))
            and all(isinstance(rec.get(k), list)
                    for k in ("leads_to", "paths", "left_out", "may_go"))):
        raise ValueError("the record is not whole")
    return rec


def _dump(rec: dict) -> bytes:
    return (json.dumps(rec, indent=1) + "\n").encode("ascii")


def _save(path: Path, raw: bytes) -> None:
    """Write a record in one step, over the one there if there is one: whole or not at all."""
    fd, tmp = tempfile.mkstemp(prefix=_WRITING, dir=path.parent)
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
    window, judged = "", False
    try:
        if _absent(at):
            differ, why = [_GONE], ""
        else:
            rec = _load(raw)
            window, judged = rec["window"], rec["judged"] is True
            differ, why = _compare(at, rec), ""
    except Exception as exc:  # noqa: BLE001 — not shown to be as it was: held
        differ, why = [], f"{type(exc).__name__}: {exc}"
    return Held(record, differ, why, window, judged) if differ or why else None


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
    own: IO[bytes] | None = None   # the record itself, open since it was written (`_put`)


def _put(r: _Record, raw: bytes) -> None:
    """Have open record ``r`` hold ``raw``: in one step where it can be replaced, and else written
    over what it holds, through the handle this run has had on it since it wrote it. No mode set
    since stops that, and it cannot end up in another file that stands at the path now. (Windows
    lets nobody remove a file that is open, so there it is opened only then.) The window's lock
    is still held, so nobody takes it for whole half-way; a driver killed there leaves a record
    that cannot be read, which holds the bundle. Raises ``OSError`` when the path does not read
    as ``raw`` after that."""
    try:
        r.path.parent.mkdir(exist_ok=True)
        _save(r.path, raw)
    except OSError:
        with r.own or open(r.path, "r+b") as fh:
            fh.write(raw)
            fh.truncate()
            fh.flush()
            os.fsync(fh.fileno())
        if _read(r.path) != raw:
            raise


class Window:
    """The window this run has open on bundle ``d``, from :func:`open_window`. ``stuck``, once it
    is closed: each record that stays though nothing was found wrong, as it could not be removed,
    named for the operator, or "" where none does."""

    def __init__(self, d: Path, window: str = GATES) -> None:
        self.d = d
        self.stuck = ""
        self._words = _WORDS[window]
        self._open: list[_Record] = []
        self._said = ""

    def close(self, *, keep: bool = False, left_out: Iterable[str] = ()) -> str:
        """The comparison is over: remove the record if the bundle reads as recorded, and else
        keep it, so the bundle is held from here on, for this run too. ``keep``: the driver
        itself saw that another directory stands there now, so the record stays whatever that
        one holds. ``left_out``: what the driver itself brought in meanwhile, and read back, so
        no change; a record that stays leaves it out too.

        Returns "" when nothing here stops what comes next, else what to add to the caller's own
        line: why every later command stops at the bundle, which is not always that something
        in it differs, and the way out. A caller that gets one writes nothing more to the
        bundle. A second call answers as the first did. Raises no ``Exception``."""
        if self._open:
            try:
                self._open = [r._replace(raw=_without(r.raw, left_out)) for r in self._open]
                held = next(filter(None, (_against(r.at, r.path, r.raw) for r in self._open)),
                            None)
                if held is None and not keep:
                    self._said = self._drop()
                else:
                    self._said = self._keep() or ("" if held is None else _note(held))
            finally:
                self._release()
        return self._said

    def stands(self) -> str:
        """Before what the window is for is started once more in it: the record is on disk as it
        was opened. One that was changed or taken away meanwhile is written again. Why that could
        not be done, or "": it may not be started then, as nothing on disk would hold the bundle
        if the driver were killed."""
        for i, r in enumerate(self._open):
            if _read(r.path) == r.raw:
                continue
            try:
                _put(r, r.raw)
                if r.own is not None:      # what this run has open is the file that stands there
                    own = open(r.path, "r+b")
                    r.own.close()
                    self._open[i] = r._replace(own=own)
            except OSError as exc:
                return (f"{json.dumps(str(r.path))} was changed or taken away while "
                        f"{self._words.all} ran, and could not be written again "
                        f"({json.dumps(str(exc))})")
        return ""

    def _drop(self) -> str:
        """The record goes. One that cannot be removed says from here on that it was judged, and
        leaves out what the driver brought in: as it was opened, a later command would call this
        beat unfinished, and name the driver's own files as what is to be taken out."""
        stay, why, noted = [], "", ""
        for r in self._open:
            try:
                r.path.unlink(missing_ok=True)
            except OSError as exc:
                stay.append(json.dumps(str(r.path)))
                why = why or json.dumps(str(exc))
                try:
                    _put(r, _dump({**_load(r.raw), "judged": True}))
                except OSError:
                    noted = (" What is there may not itself say that this was judged, so until "
                             "then a later command may say that it was not.")
        if not stay:
            return ""
        self.stuck, one = " and ".join(stay), len(stay) == 1
        return (f" Every later command stops at the bundle: what {self._words.all} left in it "
                f"was judged, and nothing there is wrong, but the record{'' if one else 's'} "
                f"{self.stuck} could not be removed ({why}). Delete "
                f"{'that file' if one else 'those files'} by hand.{noted}")

    def _keep(self) -> str:
        """The record stays; one that was changed or taken away meanwhile is written again. What
        to say when that cannot be done, as then nothing on disk holds the bundle."""
        said = ""
        for r in self._open:
            if _read(r.path) == r.raw:
                continue
            try:
                _put(r, r.raw)
            except OSError as exc:
                said = said or (
                    f" A later command may take what is there for evidence: the record "
                    f"{json.dumps(str(r.path))} was changed or taken away while {self._words.all} "
                    f"ran, and could not be written again ({json.dumps(str(exc))}). Put right by "
                    "hand what is named here before you run one.")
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
        if os.name != "nt":
            self._open[-1] = self._open[-1]._replace(own=open(path, "r+b"))

    def _undo(self) -> None:
        """Not all of the window's records could be written, so nothing is started: each that was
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
                for fh in filter(None, (r.own, r.lock)):
                    with contextlib.suppress(OSError):
                        fh.close()                     # the lock file last, and with it the lock


def open_window(d: Path, entries: Mapping[str, tuple], *, window: str = GATES,
                may_go: Iterable[str] = ()) -> Window:
    """Record that what ``window`` is for may write bundle ``d``: the last thing the driver does
    before it starts that (of gate rows, the first one). ``entries``: each path the run's own
    comparison covers, there or not, as ``do_safety._fingerprint`` gave it, or :data:`DIRECTORY`.
    ``may_go``: the paths whose going is no change to that comparison. A leftover record that
    holds nothing is replaced, whichever window it is of; the caller must not have it removed
    first. Raises :class:`Unrecorded` when the window cannot be recorded, and nothing it is for
    may then be started."""
    marks = {n: _mark(fingerprint) for n, fingerprint in entries.items()}
    rec = {"version": _VERSION, "window": window, "bundle": "", "leads_to": [],
           "opened": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
           "token": secrets.token_hex(8),
           "entries": {n: mark for n, mark in sorted(marks.items()) if mark is not None},
           "paths": sorted(n for n, mark in marks.items() if mark is None),
           "not_directories": _not_directories(d, marks), "left_out": [],
           "may_go": sorted(set(may_go)), "judged": False}
    out, where = Window(d, window), Path(d).parent / RECORD_DIR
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
            f"({json.dumps(str(exc))}), so if the driver were killed meanwhile, what "
            f"{_WORDS[window].one} left in the bundle would later read as evidence. To go on, "
            f"{remedy}, then re-run"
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
    while what the dead run started may yet write.

    ``only``: the record stays, with just these entries left out of it besides. They are what
    the driver writes on the way to a gate run or a builder (:func:`open_window`), which can take
    a while (a lane to wait for, a tree to build) and whose record then takes this one's place.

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
                             "bundle now, whatever that run started and still writes to it.")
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
        raise Unsettled(f"{json.dumps(str(where.record))}, where unfinished beats leave their "
                        f"records, cannot be read ({json.dumps(str(exc))}), so every bundle beside "
                        f"it is held, and no session was started. {ways_out(where)}, then "
                        "re-run.") from exc
    lines = settle_all([d for d in bundles if not leave(d)], skip_held=True)
    if lines:
        raise Unsettled(f"{lines[0]} No session was started, as it could write any bundle.")


def edit_line(d: object) -> str:
    """What a command adds where it lists §6 rows for the operator to tick in bundle ``d`` (C6
    does) and writes nothing itself, so that a leftover record which holds nothing stays: the
    edit would read as what the record is of made it and hold the bundle, so that file has to go
    first. "" when there is none, or a live run has its window open."""
    held = found(d)
    if held is not None:
        return _line(d, held)
    try:
        records = [r for _, r in _left(d) if _read(r) is not None and not _live(r)]
    except OSError:          # only since that look: the next command that asks says so
        records = []
    if not records:
        return ""
    (words, beat), left = _words(records), [json.dumps(str(r)) for r in records]
    return (f"{Path(os.fspath(d)).name} — {beat} left the record "
            f"{' and '.join(left)}. The bundle reads as it did before that run, but the record "
            f"cannot tell your own edit from one {words.one} made: tick a box in SUMMARY.md while "
            f"it is there, and the bundle is held. So first make sure that {words.who} that run "
            f"had started has ended, then delete "
            f"{'that file' if len(left) == 1 else 'those files'}, and only then edit.")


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
def _words(records: Iterable[Path]) -> tuple[_Words, str]:
    """What to call what left ``records``, by the window they all name; and that beat, as a line
    begins with it: one that was judged (:meth:`Window._drop`) is not unfinished."""
    windows, judged = set(), set()
    for record in records:
        try:
            rec = _load(_read(record) or b"")
        except (ValueError, RecursionError):
            rec = {"window": "", "judged": False}
        windows.add(rec["window"])
        judged.add(rec["judged"] is True)
    words = _WORDS.get(windows.pop(), _ANY) if len(windows) == 1 else _ANY
    if judged == {False}:
        return words, f"an unfinished {words.beat}"
    if judged == {True}:
        return words, f"a {words.beat} that was judged, with nothing found wrong,"
    return words, f"a {words.beat}"      # some of each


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


def ways_out(held: Held, *, named: str = "here") -> str:
    """How bundle ``held`` is released, as a clause: ``named``, where its line names what
    differs."""
    record = json.dumps(str(held.record))
    if held.record.name == RECORD_DIR:       # not one bundle's: deleting it would release all
        return (f"Make {record} a directory the driver can read and write, the files in it "
                "included, or take away what stands there if it holds no record (the next beat "
                "makes it again)")
    right = (f"Put each entry named {named} right by hand (take out what appeared, restore what "
             "changed or went)" if held.differ else
             "Make the bundle and the record readable to the driver again, so that it can be "
             "told")
    return f"{right}, or delete {record} to accept the bundle as it now stands"


def _line(d: object, held: Held) -> str:
    # What a record that cannot be read is about is not known: it can be a later version's.
    words = _WORDS.get(held.window, _ANY) if held.differ else _ANY
    own = (" An edit of your own since then (a box ticked in SUMMARY.md, a revised brief.md) reads "
           f"as {words.one}'s change too: if that is all that changed, delete the record, as "
           "putting the file back would undo your edit." if held.differ else "")
    how = ("found nothing wrong in what that left, but could not remove its record. Since then, "
           if held.judged else
           "died before it could check what that left, or did not undo all of it or remove its "
           "record afterwards: ")
    return (f"{Path(os.fspath(d)).name} is held — {words.ran}, and the driver {how}"
            f"{_what(held)}. None of it is evidence, so the command goes no further "
            f"with the bundle. First make sure that {words.who} the driver had started has ended, "
            f"as it can still be running and write to the bundle. {ways_out(held)}, then "
            f"re-run.{own}")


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
    words, beat = _words(record for _, record, _ in stuck)
    return (f"{names} — {beat} left {records}. Nothing in {names} was seen to "
            f"differ from {'it' if one else 'them'}, but whatever this command wrote would later "
            f"read as a change {words.one} made, so it goes no further with "
            f"{'the bundle' if one else 'any of them'}. {remedy}, then re-run.")


def _note(held: Held) -> str:
    if held.differ == [_GONE]:
        return (f" No bundle is found at its path now, so none is held there. The record "
                f"{json.dumps(str(held.record))} stays: a bundle put there by hand is held unless "
                "it reads as this one did before. Delete the record to accept it as it is.")
    return (f" Every later command holds the bundle too, by its record: {_what(held)}. "
            f"{ways_out(held)}.")
