"""The on-disk record that a process could write a bundle and was not judged yet (#1294).

A bundle's state is its files, so whoever writes the files decides the state. The rows of a
gate run (a settled round's too), a Do's builder, a sizer pass and a sign-off session can write
into the bundle, so the driver compares it before and after them, and undoes or refuses what it
finds (``gates._Watch``, #909; ``do_safety._bring_in``, #976; ``leaves._after_sizer``, #918;
``flow._put_back_signoff``, #710). It holds that comparison in memory: a driver that dies in
between leaves nothing to say one was owed, and the next command would read what such a process
planted as evidence.

This module is that record. Just before the first row, the builder, the sizer or the session
starts, the driver writes one small file for the bundle (:func:`open_window`): which of these
windows it opens (:data:`GATES`, since #1295 :data:`DO` and :data:`SIZER`, since #1296
:data:`SIGNOFF`), and the kind and content digest of each entry the comparison covers, or the
kind alone of a directory that it does not look into. That of a session covers §9 of SUMMARY.md
and nothing else (:func:`signoff_entries`): all else is the session's to write. Once the
comparison is done, and the bundle reads as recorded again, the record goes
(:meth:`Window.close`). A record whose window no live run has open says that the bundle was not
judged, so it is compared then:

* nothing differs: the bundle is not held, and reads as its files say, as after any crash.
  The record stays all the same, whatever reads, refuses or finds nothing to do: a process the
  dead run started may still be running, and only the record shows what it writes next. The
  first command that goes on to write to the bundle removes it, right before that write
  (:func:`settle`), so the driver's own later files are never compared with it. A gate run, a Do
  or a sign-off session keeps it until its own record takes its place, so none is missing in
  between: only the few files the driver itself writes on the way there are left out of it
  (``settle(only=…)``);
* something differs, or that cannot be told: the bundle is held (:func:`found`). It reads
  ``HELD`` for every reader (``hold.held``) until its entries read as recorded again, or a
  human deletes the record to accept the bundle as it stands.

A comparison that found nothing wrong can leave its record too, where that could not be removed
(its directory is not writable, say). It then says that it was judged, and leaves out what the
driver itself brought in (:meth:`Window._drop`), so that a later command, which it stops as any
leftover does, neither calls that beat unfinished nor takes the driver's files for a finding.
Of a sign-off session, no line then says that nothing was wrong: nothing is left to compare once
SUMMARY.md was moved aside too, and the record does not tell the two apart.

The run that ends a sign-off session sees more than the record does: it also opens each §6 row
again that the session hid from C6 (``signoff.hidden_rows``). Where it could not put SUMMARY.md
right, nor move it aside, and cannot show that §9 is all that is wrong, the record that stays says
so (:meth:`Window._mark_unrestored`). It then holds the bundle whatever §9 reads, until SUMMARY.md
is moved away or the record is deleted. The record of a run that died before that is of §9 alone.

So every command that acts on a bundle (#1297: those after the accept too) asks :func:`stop_line`
first, and :func:`settle` only once nothing is left that could keep it from writing. One that goes
on with several bundles or with none settles them all or none (:func:`settle_all`), as a session
does that picks its bundles itself and so can write any of them (:func:`before_session`). Before a
step on the host that cannot be undone a command asks once more, and leaves the record until that
step has worked (:func:`may_act`): what `publish` writes on the way to its push, or merge mode on
the way to a merge, is left out of the record. The command's own record of the step is then written
whatever the bundle reads by now, or its content is in the line that says why not
(:func:`record_step`). Where a later step fails, as when `publish` has pushed and no PR can be
opened, the command is to be run again, so the leftover record stays, without that one file. The
record says only whether the bundle's files may be read as evidence yet, never which state they
mean (ADR-0026).

Nor can it say who changed a file: an operator who edits one beside a leftover record has the
bundle held by it. A command that leaves them §6 rows to tick in SUMMARY.md names the record, so
that they can delete it first (:func:`edit_line`), unless it is that of a sign-off session, which
a tick does not touch. One that keeps a bundle from its Do and asks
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
#: (#1295), a sign-off session (#1296). This version cannot judge any other, so a record that
#: names one holds its bundle too.
GATES, DO, SIZER, SIGNOFF = "gates", "do", "sizer", "sign-off"
#: No window, and in no record: what :class:`Held` says of a bundle that its seal holds, as a file
#: in it was written after every comparison (#1289, :mod:`evidence`).
EVIDENCE = "evidence"
#: The one file a sign-off session's record is of, and only its §9 (:func:`signoff_entries`).
_SUMMARY = "SUMMARY.md"
#: How that differs where §9 was changed since, and where there was none to read before the session:
#: whatever stands there then, nothing shows it to be the driver's.
_CHANGED_9 = "changed in §9 or in a heading beside it"
_NOT_READ_BEFORE = "could not be read before the session, so its §9 may have changed"
#: And where the driver could not put it right after the session, whatever its §9 reads now.
_NOT_PUT_RIGHT = ("may hold an outcome in §9 that the driver did not record, or an open §6 row "
                  "where C6 does not read it")
#: How the name of a record begins while it is being written (:func:`_save`).
_WRITING = ".writing-"
#: How one that stands there ends: a record, the two locks beside it, and the bundle's seal and its
#: lock (:mod:`evidence`).
_SUFFIXES = ("json", "lock", "settling", "seal", "sealing")
#: What a beat names a file in :data:`RECORD_DIR`: a record, while it is being written and after
#: that, or a lock beside one (:func:`_stem`).
_NAME = re.compile(rf"{re.escape(_WRITING)}[^/]*|[^/]*-[0-9a-f]{{12}}\.({'|'.join(_SUFFIXES)})")
#: The largest record this writes, or reads back.
_RECORD_MAX = 16 * 1024 * 1024
#: What :func:`record_step` answers where the command's own record of its step on the host could not
#: be written: the step is done, and no file of the bundle shows it.
UNWRITTEN = 2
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
    SIGNOFF: _Words("a sign-off session was open on it", "the session", "the session",
                    "the session", "sign-off session"),
    EVIDENCE: _Words("something wrote to it after the driver last compared it",
                     "any process", "another process", "what ran", "beat"),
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
    unrestored: bool = False         # it could not put SUMMARY.md right (`_mark_unrestored`)
    shut: bool = False               # not the records, but the way to the bundle, cannot be read


class _Stop(NamedTuple):
    """Why bundles may not be written to (:func:`_settle_all`). Empty: they may."""
    held: list[tuple[Path, Held]]              # each bundle that is held, with why
    stuck: list[tuple[Path, Path, Exception]]  # a bundle, its record that cannot go, and why
    lost: str                                  # what to add of a record not written back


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


def _at_once(path: str, flags: int) -> int:
    """For :func:`open`, with no wait for a writer, as a FIFO would have
    (:func:`worktree._small_file`)."""
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0), 0o666)


def signoff_entries(summary: str | None) -> dict[str, list[str] | None]:
    """What :func:`open_window` is given for a sign-off session, from SUMMARY.md's text before it
    (``flow._signoff_before``): a digest of what the run's own comparison goes by for §9. None:
    there was none to read, so nothing shows what §9 was, and any there is later differs."""
    from . import signoff   # lazy: it asks this module before it writes
    return {_SUMMARY: None if summary is None else ["§9", signoff.signoff_digest(summary)]}


def read_summary(at: Path) -> str:
    """The text of SUMMARY.md in the bundle at ``at``, with no wait for a writer. Raises
    ``OSError`` or ``ValueError`` where there is none, or none that can be read as text."""
    with open(at / _SUMMARY, encoding="utf-8", opener=_at_once) as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise OSError(f"{_SUMMARY} is no regular file")
        return fh.read()


def _section_9(at: Path, was: list[str] | None) -> list[tuple[str, str]]:
    """How §9 of the bundle at ``at`` differs from ``was``, what a session's record says of it.
    Only a SUMMARY.md that is confirmed to be absent has no §9 to believe: raises for one that
    cannot be read, so that is no absence (a bundle that the session shut, say)."""
    try:
        text = read_summary(at)
    except FileNotFoundError:
        return []
    if was is None:
        return [(_SUMMARY, _NOT_READ_BEFORE)]
    return [] if signoff_entries(text)[_SUMMARY] == was else [(_SUMMARY, _CHANGED_9)]


def _compare(at: Path, rec: dict) -> list[tuple[str, str]]:
    """Each entry of the bundle at ``at`` that differs from ``rec``: those the run's own
    comparison covers (:func:`_covers`), and each path the record names, also when only the way
    to it leads through something else than a directory, or than what stood there. One that the
    record says may go (``may_go``) does not differ by being gone. Of a sign-off session, only
    §9 (:func:`_section_9`); of one after which the driver could not put SUMMARY.md right, that
    there is one, whatever it reads. Raises when the bundle cannot be read."""
    entries, may_go = rec["entries"], rec["may_go"]
    out = ([] if set(rec["leads_to"]) & set(_leads_to(at)) else
           [(".", "is no longer the directory that stood there")])
    if rec["window"] == SIGNOFF:
        if rec["unrestored"] is False:
            return out + _section_9(at, entries.get(_SUMMARY))
        return out + ([] if _absent(at / _SUMMARY) else [(_SUMMARY, _NOT_PUT_RIGHT)])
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
            for suffix in map(".{}".format, _SUFFIXES)}


def whose(name: str) -> str | None:
    """For the same check: the bundle, by its path under the root, that the file ``name`` in
    :data:`RECORD_DIR` is the record of, or a lock beside one. None where the name does not tell:
    a bundle's own is cut short in it (:func:`_stem`), or the file is no such one."""
    stem, _, suffix = name.rpartition(".")
    last = stem.rpartition("-")[0]
    if not last or suffix not in _SUFFIXES:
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
    if rec.get("window") not in (GATES, DO, SIZER, SIGNOFF):
        raise ValueError("the record is of a window this version does not know")
    rec.setdefault("may_go", [])        # a gate run's of before #1295 has none
    rec.setdefault("judged", False)     # only one that could not be removed says so
    rec.setdefault("unrestored", False)    # only a sign-off session's does (#1296)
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
    cannot be told it is not: the comparison then decides. Nobody who asks waits for a writer
    (:func:`_at_once`)."""
    with _GUARD:
        if str(record) in _OPEN:
            return True
        try:
            with open(record.with_suffix(".lock"), "rb", opener=_at_once) as fh:
                return not _try_lock(fh, shared=True)      # closing it gives the lock back
        except OSError:
            return False


# ----------------------------------------------------------------------------
# Judging a record.
# ----------------------------------------------------------------------------
def _against(at: Path, record: Path, raw: bytes | str) -> Held | None:
    """Why ``raw``, read at ``record``, holds the bundle at ``at``, or None: nothing differs."""
    rec: dict = {}
    differ: list[tuple[str, str]] = []
    why = ""
    try:
        if _absent(at):
            differ = [_GONE]            # whatever the record says
        rec = _load(raw)
        differ = differ or _compare(at, rec)
    except Exception as exc:  # noqa: BLE001 — not shown to be as it was: held
        why = "" if differ else f"{type(exc).__name__}: {exc}"
    if not (differ or why):
        return None
    return Held(record, differ, why, rec.get("window", ""), rec.get("judged") is True,
                rec.get("unrestored", False) is not False)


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


def _untold(where: Path, exc: Exception) -> Held:
    """Held, as it cannot be told whether a record holds the bundle: the look at ``where``, that
    record or the directory of them all, ended in ``exc``."""
    at = getattr(exc, "filename", None)      # an `OSError` has the path that it is about
    return Held(where, [], f"{type(exc).__name__}: {exc}",
                shut=isinstance(at, str) and at != str(where))


def found(d: object) -> Held | None:
    """Why bundle ``d`` is held by its record, or by its seal (:func:`evidence.found`), or None: no
    record, one whose window a live run still has open, no bundle there, or nothing that differs;
    and for a ``d`` that is no path, so no bundle. No side effect, never raises: any fault in the
    look itself is held."""
    from . import evidence   # lazy: it imports this module
    where = Path(RECORD_DIR)
    try:
        try:
            p = Path(d)
        except TypeError:
            return None
        where = _split(p)[0] / RECORD_DIR
        for at, record in _left(p):
            where = record
            held = _judge(at, record) or evidence.found(at, record)
            if held is not None:
                return held
    except Exception as exc:  # noqa: BLE001 — unanswerable: held
        return _untold(where, exc)
    return None


# ----------------------------------------------------------------------------
# A window this run has open.
# ----------------------------------------------------------------------------
class _Record(NamedTuple):
    """One record of an open window."""
    at: Path              # the bundle's path that it is keyed by
    path: Path
    names: tuple[str, ...]     # the bundle's names, of those the run has, that go by this record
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
    """The window this run has open on a bundle, from :func:`open_window`. ``stuck``, once it is
    closed: each record that stays though nothing was found wrong, as it could not be removed,
    named for the operator, or "" where none does. ``unkept``: the bundle's names that go by a
    record that was to stay, but could not be written as it was to."""

    def __init__(self, window: str) -> None:
        self.stuck = ""
        self.unkept: set[str] = set()
        self._words = _WORDS[window]
        self._open: list[_Record] = []
        self._said = ""

    def close(self, *, keep: bool = False, left_out: Iterable[str] = (),
              only_9: Callable[[], bool] | None = None) -> str:
        """The comparison is over: remove the record if the bundle reads as recorded, and else
        keep it, so the bundle is held from here on, for this run too. ``keep``: the driver
        itself saw that another directory stands there now, or could not put the bundle right
        after a sign-off session, so the record stays whatever there is in it. ``left_out``:
        what the driver itself brought in meanwhile, and read back, so no change; a record that
        stays leaves it out too. ``only_9``, of a sign-off session: whether §9 is all that is wrong
        in SUMMARY.md now (:meth:`_mark_unrestored`), asked only where a record stays.

        Returns "" when nothing here stops what comes next, else what to add to the caller's own
        line: why every later command stops at the bundle, which is not always that something
        in it differs, or that a later one may not (:meth:`_keep`), and the way out. A caller that
        gets one writes nothing more to the bundle. A second call answers as the first did.
        Raises no ``Exception``."""
        if self._open:
            try:
                self._open = [r._replace(raw=_without(r.raw, left_out)) for r in self._open]
                held = self._held()
                if only_9 is not None and (keep or held):
                    self._mark_unrestored(held, only_9)
                    # One with no bundle at its path first: no later look tells of that.
                    held = sorted(self._held(), key=lambda one: one[1].differ != [_GONE])
                if held:
                    by, why = held[0]
                    self._said = self._keep() or _note(why, self._whom([by]))
                elif keep:
                    self._said = self._keep()
                else:
                    self._said = self._drop()
            finally:
                self._release()
        return self._said

    def recorded(self) -> list[Path]:
        """Each bundle path that a record of the open window is of: of a link, both its own and
        that of what it led to when the window was opened."""
        return [r.at for r in self._open]

    def _held(self) -> list[tuple[_Record, Held]]:
        """Each of the window's records that holds the bundle as it stands, with why."""
        return [(r, why) for r in self._open
                if (why := _against(r.at, r.path, r.raw)) is not None]

    def _mark_unrestored(self, held: list[tuple[_Record, Held]],
                         only_9: Callable[[], bool]) -> None:
        """After a sign-off session the bundle is not right, and the driver could not make it so.
        Each record is to say that (:meth:`_keep` writes it), and then holds the bundle whatever §9
        reads: §9 can be as before while an open §6 row stands where C6 does not read it, and the
        decision that the session left would then be applied. Not one of those in ``held`` that
        shows a later command by itself what is wrong, where ``only_9`` tells that §9 is all of
        it: that put back by hand, the bundle is right. One that could not be compared, or with no
        bundle at its path, shows nothing; and where ``only_9`` cannot tell, it is not so."""
        shows = {r.path for r, why in held if why.differ not in ([], [_GONE])}
        try:
            enough = only_9()
        except Exception:  # noqa: BLE001 — a SUMMARY.md that cannot be read, say
            enough = False
        self._open = [r if enough and r.path in shows else
                      r._replace(raw=_dump({**_load(r.raw), "unrestored": True}))
                      for r in self._open]

    def _whom(self, records: list[_Record]) -> str:
        """What a line under each of the bundle's names says that ``records`` stop: the bundle, or
        where one of those names goes by none of them, the names that do."""
        stopped = dict.fromkeys(n for r in records for n in r.names)
        every = {n for r in self._open for n in r.names}
        return "the bundle" if every <= stopped.keys() else " and ".join(stopped)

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
        from . import evidence   # lazy: it imports this module
        stay, why, noted = [], "", ""
        for r in self._open:
            try:
                evidence.settled(r.path)
                r.path.unlink(missing_ok=True)
            except OSError as exc:
                stay.append(r)
                why = why or json.dumps(str(exc))
                try:
                    _put(r, _dump({**_load(r.raw), "judged": True}))
                except OSError:
                    noted = (" What is there may not itself say that this was judged, so until "
                             "then a later command may say that it was not.")
        if not stay:
            return ""
        self.stuck, one = " and ".join(json.dumps(str(r.path)) for r in stay), len(stay) == 1
        clean = "" if self._words is _WORDS[SIGNOFF] else ", and nothing there is wrong"
        return (f" Every later command stops at {self._whom(stay)}: what {self._words.all} left "
                f"in it was judged{clean}, but the record{'' if one else 's'} "
                f"{self.stuck} could not be removed ({why}). Delete "
                f"{'that file' if one else 'those files'} by hand.{noted}")

    def _keep(self) -> str:
        """The record stays; one that was changed or taken away meanwhile, or is to say more now,
        is written again. What to say when that cannot be done, as then nothing on disk holds the
        bundle, or not for what is wrong with it."""
        said = ""
        for r in self._open:
            if _read(r.path) == r.raw:
                continue
            try:
                _put(r, r.raw)
            except OSError as exc:
                self.unkept.update(r.names)
                how = ("is to say that SUMMARY.md was not put right, but" if
                       _load(r.raw)["unrestored"] else
                       f"was changed or taken away while {self._words.all} ran, and")
                said = said or (
                    f" A later command may take what is there for evidence: the record "
                    f"{json.dumps(str(r.path))} {how} could not be written again "
                    f"({json.dumps(str(exc))}). Put right by hand what is named here before you "
                    "run one.")
        return said

    def _take(self, at: Path, path: Path, names: list[str], rec: dict) -> None:
        """Write ``rec`` at ``path``, for the bundle at ``at``, which ``names`` go by. A leftover
        there is judged first and then replaced in one step, so there is no moment without a
        record: what was planted before the caller read its entries differs from the one, what is
        planted later from the other."""
        raw = _dump({**rec, "bundle": _place(at)[1], "leads_to": _leads_to(at)})
        if len(raw) > _RECORD_MAX:
            raise OSError(f"it would be larger than {_RECORD_MAX} bytes")
        path.parent.mkdir(exist_ok=True)
        if str(path) in _OPEN:
            raise BlockingIOError("this run has a window open on the bundle already")
        was = _read(path)
        left = was is not None and _leftover(at, path)
        if isinstance(left, Held):
            raise Unrecorded(_line(names[0], left).removesuffix("."))
        fh = open(path.with_suffix(".lock"), "a+b")
        self._open.append(_Record(at, path, tuple(names), raw, was, fh))
        if left or not _try_lock(fh):
            # A live run keeps readers out too. One who only judges the record lets them in.
            raise BlockingIOError("another live run has a window open on the bundle"
                                  if left or not _try_lock(fh, shared=True) else
                                  "another command is just comparing the bundle with it")
        if _read(path) != was:
            raise BlockingIOError("another run has just left one there")
        _OPEN[str(path)] = self      # first, as an interrupt in the write is to be undone too
        _save(path, raw)
        if os.name != "nt":
            self._open[-1] = self._open[-1]._replace(own=open(path, "r+b"))

    def undo(self) -> None:
        """Nothing is started after all, as not all of the window's records could be written, or
        not those of every bundle one session is for: each that was goes, and what stood there
        before is put back. Where that fails, the one there now would tell of less than it did, so
        it is made one that cannot be read, which holds the bundle, and a line says so. Does
        nothing where all is done already; where an interrupt stopped it, a second call does all
        of it."""
        from . import evidence   # lazy: it imports this module
        for r in self._open:
            if str(r.path) not in _OPEN:
                continue
            with contextlib.suppress(OSError):
                evidence.settled(r.path, r.was)
            if r.was is None:
                with contextlib.suppress(OSError):
                    r.path.unlink(missing_ok=True)
                continue
            try:
                if _read(r.path) != r.was:
                    _put(r, r.was)
            except (OSError, ValueError) as exc:     # ValueError: its handle was closed by then
                try:
                    os.truncate(r.path, 0)
                    then = "It was emptied, which holds the bundle until that file is deleted"
                except OSError as shut:
                    then = (f"Nor could it be emptied ({json.dumps(str(shut))}), so a later command "
                            "may miss what that beat left")
                with contextlib.suppress(Exception):
                    print(f"pdca: {' and '.join(r.names)} — a beat was left unfinished there "
                          f"before, and its record {json.dumps(str(r.path))} could not be put back "
                          f"({json.dumps(str(exc))}). {then}. Check the bundle by hand first.",
                          file=sys.stderr, flush=True)
        self._release()

    def _release(self) -> None:
        with _GUARD:
            records, self._open = self._open, []
            for r in records:
                _OPEN.pop(str(r.path), None)
                for fh in filter(None, (r.own, r.lock)):
                    with contextlib.suppress(OSError):
                        fh.close()                     # the lock file last, and with it the lock


def open_window(d: Path, entries: Mapping[str, tuple | list[str] | None], *, window: str = GATES,
                may_go: Iterable[str] = (), also: Iterable[Path] = (),
                opened: list[Window] | None = None) -> Window:
    """Record that what ``window`` is for may write bundle ``d``: the last thing the driver does
    before it starts that (of gate rows, the first one). ``entries``: each path the run's own
    comparison covers, there or not, as ``do_safety._fingerprint`` gave it, or :data:`DIRECTORY`;
    for a sign-off session, :func:`signoff_entries`. ``may_go``: the paths whose going is no
    change to that comparison. ``also``: the other names that one session has the bundle by, as a
    link to it is one. It is one window all the same, so whatever stays of it stays for each of
    them, and a record that two of them go by is written once. ``opened``: where the window goes
    before its first record is written, for a caller that undoes it (:meth:`Window.undo`) where an
    interrupt lands before it has what this returns. A leftover record that holds nothing
    is replaced, whichever window it is of; the caller must not have it removed first. Raises
    :class:`Unrecorded` when the window cannot be recorded, and nothing it is for may then be
    started."""
    from . import evidence   # lazy: it imports this module
    marks = {n: mark if window == SIGNOFF else _mark(mark) for n, mark in entries.items()}
    rec = {"version": _VERSION, "window": window, "bundle": "", "leads_to": [],
           "opened": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
           "token": secrets.token_hex(8),
           "entries": {n: mark for n, mark in sorted(marks.items()) if mark is not None},
           "paths": sorted(n for n, mark in marks.items() if mark is None),
           "not_directories": _not_directories(d, marks), "left_out": [],
           "may_go": sorted(set(may_go)), "judged": False, "unrestored": False}
    out, where = Window(window), Path(d).parent / RECORD_DIR
    if opened is not None:
        opened.append(out)
    try:
        with _GUARD:
            names: dict[tuple[Path, Path], list[str]] = {}
            for name in (d, *also):
                for r in _records(name):
                    names.setdefault(r, []).append(Path(name).name)
            for (at, path), by in names.items():
                where = path
                out._take(at, path, by, rec)
            # The seal of each directory there is, and last: a link's own record names no other.
            for at, path in dict.fromkeys(_records(name)[-1] for name in (d, *also)):
                where = path.with_suffix(evidence.SUFFIX)
                evidence.begin(at, path, next(r.was for r in out._open if r.path == path))
    except BaseException as exc:
        # One that holds nothing (`_take` has just judged it), and could not be replaced.
        leftover = any(r.path == where and r.was is not None for r in out._open)
        out.undo()
        if not isinstance(exc, OSError):
            raise
        parent = where if where.name == RECORD_DIR else where.parent
        remedy = ("let that one finish, then re-run" if isinstance(exc, BlockingIOError) else
                  f"make {json.dumps(str(parent))} a writable directory on a filesystem that "
                  "supports file locks, then re-run" + (
                      ". The record that stands there holds nothing. Delete that file by hand if "
                      "it still cannot be replaced" if leftover else ""))
        raise Unrecorded(
            f"what the bundle held before it could not be recorded in {json.dumps(str(where))} "
            f"({json.dumps(str(exc))}), so if the driver were killed meanwhile, what "
            f"{_WORDS[window].one} left in the bundle would later read as evidence. To go on, "
            f"{remedy}"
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


def held_too(d: object) -> str:
    """For the line of a run that holds bundle ``d``: that every later command does so too, by its
    record, and the ways out. "" when no record holds it."""
    held = found(d)
    return "" if held is None else _note(held)


def short(d: object) -> str:
    """For another bundle's line, which names bundle ``d``: " (held by …)" with the record that
    holds it, or with the directory of the records where that is as much as can be told; or ""
    when none does."""
    return told(d)[0]


def told(d: object) -> tuple[str, str]:
    """:func:`short`, and how bundle ``d`` is released ("Release completed/issue_7 …", with no
    full stop), by one look at it. The second is whole in itself and names no command that would
    say it, as ``pdca run`` and ``pdca publish`` do not find an archived bundle by its id. Two ""
    when no record holds it."""
    held = found(d)
    return ("", "") if held is None else (_by(held), _release(_called(d), held))


def told_of_all(bundles: Mapping[Path, Held]) -> tuple[str, str]:
    """:func:`told` for ``bundles``, with why each is held (:func:`under`): their names, with what
    holds them, and how they are released, as sentences. By record: where their directory cannot be
    read, it holds every bundle there is, and is told of once."""
    by: dict[Path, list[Path]] = {}
    for d, held in bundles.items():
        by.setdefault(held.record, []).append(d)
    names = [(", ".join(map(_called, those)), bundles[those[0]]) for those in by.values()]
    return (", ".join(f"{name}{_by(held)}" for name, held in names),
            " ".join(f"{_release(name, held)}." for name, held in names))


def _by(held: Held) -> str:
    at = json.dumps(str(held.record))
    if held.window == EVIDENCE:
        return f" (held by the digests of its evidence in {at}: {_what(held)})"
    return (f" (held by what is recorded in {at}: {_what(held)})"
            if held.record.name == RECORD_DIR else
            f" (held by the record {at} that {_words([held.record])[1]} left)")


def _release(name: str, held: Held) -> str:
    words, out = _WORDS.get(held.window, _ANY) if held.differ else _ANY, ways_out(held)
    return (f"Release {name} ({_what(held)}): first make sure that {words.who} the driver had "
            f"started has ended, as it can still be running and write to the bundle; then "
            f"{out[:1].lower()}{out[1:]}")


def under(root: Path) -> dict[Path, Held]:
    """Each bundle under bundle root ``root``, archived ones included, that a record holds, with
    why, in a run or outside one. By the records there as well as by the bundles: one in an archive
    that cannot be listed is held too. (Where the records cannot be, every bundle is:
    :func:`found`.)"""
    from .hold import _listing   # lazy: it imports this module
    keys = dict.fromkeys(_listing(str(root)))
    with contextlib.suppress(OSError):
        keys.update(dict.fromkeys(filter(None, map(whose, os.listdir(Path(root, RECORD_DIR))))))
    asked = ((d, found(d)) for d in (Path(root, key) for key in sorted(keys)))
    return {d: held for d, held in asked if held is not None}


def settle(d: Path, *, only: Iterable[str] | None = None) -> str:
    """What a command does right before the first thing it writes to bundle ``d``, or before it
    makes a bundle there: "" when it may go on, else the line saying why not, for the caller to
    print and stop on. A leftover record that holds nothing is removed, so what the driver
    writes from here on is never compared with it. Never earlier than that write: a command
    that can still refuse, fail, or find nothing to do, would take the record away for nothing,
    while what the dead run started may yet write.

    ``only``: the record stays, with just these entries left out of it besides. They are what
    the driver writes on the way to a gate run or a builder (:func:`open_window`), which can take
    a while (a lane to wait for, a tree to build) and whose record then takes this one's place. Or
    on the way to a step on the host that can still fail: `publish` its texts, merge mode the
    remarks and the mark of a PR.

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
    held, stuck, lost = _settle_all(bundles, only=only, skip_held=skip_held)
    lines = [*(_line(d, why) for d, why in held),
             *([_in_the_way(stuck, rewrite=only is not None)] if stuck else [])]
    return [*lines[:-1], lines[-1] + lost] if lines else []


def _settle_all(bundles: Iterable[Path], *, only: Iterable[str] | None = None,
                skip_held: bool = False) -> _Stop:
    """:func:`settle_all`, before anything is worded."""
    from . import evidence   # lazy: it imports this module
    names = None if only is None else sorted(set(only))
    held: list[tuple[Path, Held]] = []
    stuck: list[tuple[Path, Path, Exception]] = []
    left: dict[Path, tuple[Path, Path]] = {}      # a bundle and a link to it share a record
    mine: dict[Path, tuple[Path, Path, bytes]] = {}
    lost = ""
    with _GUARD, contextlib.ExitStack() as locks:
        for d in sorted(bundles):         # all before the first lock: the look opens those files
            why = found(d)
            if why is not None:
                held += [] if skip_held else [(d, why)]
                continue
            try:
                for at, record in _left(d):
                    left.setdefault(record, (d, at))
            except OSError as exc:        # only since that look
                held.append((d, _untold(Path(d).parent / RECORD_DIR, exc)))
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
                    held += [] if skip_held else [(d, why)]
                    continue
                gone.append(record)
                try:
                    if names is None:
                        evidence.settled(record)
                        record.unlink(missing_ok=True)
                    else:
                        _save(record, _without(raw, names))
                except (OSError, ValueError) as exc:
                    gone.pop()
                    stuck.append((d, record, exc))
            if not (held or stuck):
                gone = []
                if names is None:         # one made where a bundle was begins with no seal
                    for record, (_, at) in left.items():
                        evidence.forget_bundle(at, record)
        finally:
            for record in gone:
                try:
                    _save(record, mine[record][2])
                except OSError as exc:
                    lost += (f" And {json.dumps(str(record))}, which was gone by then, could not "
                             f"be written again ({json.dumps(str(exc))}): nothing holds that "
                             "bundle now, whatever that run started and still writes to it.")
    return _Stop(held, stuck, lost)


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


def may_act(d: Path, who: str) -> bool:
    """Whether command ``who`` may now take a step on the host for bundle ``d`` that nothing here
    can undo (a push, a PR closed or merged, an issue filed), after which it writes to ``d``: the
    bundle is judged once more, and a leftover record shown to be one that can go, by writing it
    again as it is. It stays, for that step can still fail (:func:`settle`). The line is out, on
    stderr, when the command may not."""
    return may_write(d, who, only=())


def in_the_way(d: Path) -> bool:
    """Whether bundle ``d``'s record stops what a command would write to it, or do on the host for
    it, now (:func:`may_act`): for a run that is to answer for a bundle whose own line is out."""
    return bool(settle(d, only=()))


def said(d: Path, rc: int) -> bool:
    """Whether a command that ended with ``rc`` for bundle ``d`` has the record of an unfinished
    beat in its way, or could not write its own (:data:`UNWRITTEN`). A caller that then added "not
    done, run it again" would be wrong: the step on the host can be done, and that command refuses
    until the record is out of the way, which its own line says how to do. Not asked where nothing
    failed: this is no mere question, it takes the record's locks and writes it again
    (:func:`in_the_way`)."""
    return rc == UNWRITTEN or rc != 0 and in_the_way(d)


def record_step(d: Path, who: str, name: str, record: dict, *, done: str,
                again: bool = False) -> int:
    """Write ``name`` (``publish.json``, ``revert.json``), command ``who``'s own ``record`` of a
    step on the host that is ``done`` ("the push"). That step cannot be taken back, so this is
    written whatever has become of bundle ``d`` since: without it nothing would tell of the step.
    A leftover record that holds nothing goes once it is (:func:`settle`). Where the command is to
    be run ``again``, as a later step of it failed, it stays, with just ``name`` left out: what a
    row writes until then would be read as evidence once more.

    0, or with the line out, on stderr, that the step is done: 1 when the bundle is held by now, or
    that leftover does not go. The line then says that ``name`` is the driver's own, as a later one
    names it among what differs. :data:`UNWRITTEN` when ``name`` could not be written: the line
    then holds what it was to say, for the operator to put it there by hand."""
    path = Path(d, name)
    held, stuck, lost = _settle_all([d], only=(name,))
    why_not = _replace_entry(path, json.dumps(record, indent=2) + "\n", held)
    if not (why_not or held or stuck):
        held, stuck, lost = _settle_all([d], only=() if again else None)
        if not (held or stuck):
            return 0
    if not why_not:
        _tell(f"{Path(d).name} — {done} is done, and {json.dumps(name)} is the driver's own record "
              f"of it: keep that file, whatever a later line says of it. "
              f"{_after_step(d, held, stuck, name=name)}{lost}", who)
        return 1
    stops = f"{_after_step(d, held, stuck)} " if held or stuck else ""
    # Written by hand beside a leftover record, that file would be one more change to it.
    left = " and ".join(json.dumps(str(record)) for record in dict.fromkeys(
        [*(why.record for _, why in held), *(record for _, record, _ in stuck)])
        if record.name != RECORD_DIR)
    _tell(f"{Path(d).name} — {done} is done, but the driver's own record of it could not be "
          f"written to {json.dumps(str(path))} ({why_not}). {stops}Nothing else says what was "
          f"done, so put this there by hand{f', once {left} is gone' if left else ''}: "
          f"{json.dumps(record)}{lost}", who)
    return UNWRITTEN


def step_done(d: Path, who: str, *, done: str) -> None:
    """:func:`record_step` for a step of which command ``who`` writes nothing into bundle ``d``:
    a merge. Its leftover record goes now, or the line, on stderr, says why not."""
    held, stuck, lost = _settle_all([d])
    if held or stuck:
        _tell(f"{Path(d).name} — {done} is done. {_after_step(d, held, stuck)}{lost}", who)


def _replace_entry(path: Path, text: str, held: list[tuple[Path, Held]]) -> str:
    """Have ``path`` hold the driver's own ``text``, in one step and in place of the entry that
    stands there: where a row left a link, what it leads to can be another bundle's record. "", or
    why that cannot be. Nor is it done where the record in ``held`` says that another directory
    stands at the bundle's path by now, as that can be another bundle."""
    if any(entry == "." for _, why in held for entry, _ in why.differ):
        return "another directory stands at the bundle's path by now"
    tmp = path.with_name(f"{_WRITING}{secrets.token_hex(8)}")
    try:
        try:
            with open(tmp, "x", encoding="utf-8") as fh:     # "x" follows no link either
                fh.write(text)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError as exc:
        return exc.strerror or str(exc)
    return ""


def _after_step(d: Path, held: list[tuple[Path, Held]],
                stuck: list[tuple[Path, Path, Exception]], *, name: str = "") -> str:
    """What stops every later command at bundle ``d`` once a step on the host is done, and what to
    do about it. ``name``: what the driver has just written of that step, over whatever was there,
    so no way out has the operator take it out or restore it. Where the leftover record is of that
    file too, only deleting that record releases the bundle."""
    now = found(d)
    own = now is not None and any(n == name for n, _ in now.differ)
    if not held:
        words, beat = _words(record for _, record, _ in stuck)
        left = " and ".join(json.dumps(str(record)) for _, record, _ in stuck)
        why = "; ".join(json.dumps(str(exc)) for *_, exc in stuck)
        stops = (f"A later command takes {json.dumps(name)} for a change {words.one} made, and "
                 "stops at the bundle. " if own else "")
        return (f"But {beat} left {left}, which held nothing and could not be removed ({why}). "
                f"{stops}Make sure that {words.who} that run had started has ended, then delete "
                f"{'that record' if len(stuck) == 1 else 'those records'} by hand, nothing else.")
    by = held[0][1]
    rest = by._replace(differ=[(n, how) for n, how in by.differ if n != name])
    what = (_what(rest) if rest.differ or rest.why else
            f"{json.dumps(name)} had changed before this was written")
    words = _WORDS.get(by.window, _ANY) if by.differ else _ANY
    out = ways_out(rest)
    if own and by.record.name != RECORD_DIR:
        first = "Put right by hand what else is named here, then delete"
        out = (f"{first if rest.differ else 'Delete'} {json.dumps(str(by.record))}, which is of "
               f"{json.dumps(name)} too")
    return (f"But the bundle is held by now, and every later command stops at it: {words.ran}, "
            f"and what that left was not judged: {what}. None of that is evidence. First make "
            f"sure that {words.who} the driver had started has ended, as it can still be running "
            f"and write to the bundle. {out}.")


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
    first. "" when there is none, or a live run has its window open; nor is that of a sign-off
    session named, as a tick is no change to §9."""
    held = found(d)
    if held is not None:
        return _line(d, held)
    try:
        records = [r for _, r in _left(d) if _read(r) is not None and not _live(r)
                   and _words([r])[0] is not _WORDS[SIGNOFF]]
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
def _called(d: object) -> str:
    """How a line names bundle ``d`` where its files are to be put right: by its path under the
    bundle root, as an active bundle can have the id of an archived one."""
    try:
        return _split(d)[1]
    except Exception:  # noqa: BLE001 — its name will do, as the line has to come out
        return Path(os.fspath(d)).name


def _words(records: Iterable[Path]) -> tuple[_Words, str]:
    """What to call what left ``records``, by the window they all name; and that beat, as a line
    begins with it: one that was judged (:meth:`Window._drop`) is not unfinished."""
    windows, judged = set(), set()
    for record in records:
        try:
            rec = _load(_read(record) or b"")
        except (ValueError, RecursionError):
            rec = {"window": "", "judged": False, "unrestored": False}
        windows.add(rec["window"])
        judged.add(rec["judged"] is True or rec["unrestored"] is True)
    clean = "" if SIGNOFF in windows else ", with nothing found wrong,"
    words = _WORDS.get(windows.pop(), _ANY) if len(windows) == 1 else _ANY
    if judged == {False}:
        return words, f"an unfinished {words.beat}"
    if judged == {True}:
        return words, f"a {words.beat} that was judged{clean}"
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
        if held.shut:                        # it lies in an archive that is, say (#1297)
            return "Make what this error names readable to the driver again, so that it can be told"
        return (f"Make {record} a directory the driver can read and write, the files in it "
                "included, or take away what stands there if it holds no record (the next beat "
                "makes it again)")
    if held.window == SIGNOFF:
        return _ways_out_of_signoff(held, record)
    if held.window == EVIDENCE and (_SUMMARY in dict(held.differ) or held.why):
        right = ("make that file readable to the driver again; or " if held.why else
                 f"put each file named {named} right by hand: take out what appeared, restore what "
                 "changed, or move SUMMARY.md away, so that the bundle reassembles; or ")
        return (f"Do one of these: {right}delete {record} to accept the bundle as it now stands, a "
                "forged accept included")
    right = (f"Put each entry named {named} right by hand (take out what appeared, restore what "
             "changed or went)" if held.differ else
             "Make the bundle and the record readable to the driver again, so that it can be "
             "told")
    return f"{right}, or delete {record} to accept the bundle as it now stands"


def _ways_out_of_signoff(held: Held, record: str) -> str:
    """:func:`ways_out` for a sign-off session's record. What deleting it does with a forged accept
    is said plainly, as that is what is at stake there. Putting §9 back is no way out where none was
    read before the session, as the record cannot show that it is the driver's; nor where the driver
    could not put SUMMARY.md right, as §9 may not be all that is wrong in it."""
    accepts = (f"delete {record}, which accepts §9 as it now stands, a forged accept included"
               if not held.unrestored else
               "put right by hand what the session changed there (§9 as the driver assembled it, "
               f"and each §6 row open that the session hid), and then delete {record}, which "
               "accepts SUMMARY.md as it then stands, a forged accept or a hidden row included")
    aside = ("move SUMMARY.md away, so that the bundle reassembles, and remove a signoff-decision "
             "the session left, which would otherwise be applied to the new summary")
    by_9 = not held.unrestored and (_SUMMARY, _NOT_READ_BEFORE) not in held.differ
    if any(name == "." for name, _ in held.differ):
        there = "Put the directory that stood at the bundle's path back there"
        return (f"{there}, with §9 of its SUMMARY.md as the driver assembled it, or {accepts}"
                if by_9 else f"{there}, and {aside}; or {accepts}")
    right = ("" if not by_9 else
             "make the bundle, its SUMMARY.md and the record readable to the driver again, so that "
             "it can be told; or " if not held.differ else
             "put §9 of SUMMARY.md back as the driver assembled it, and the headings beside it; "
             "or ")
    return f"Do one of these: {right}{aside}; or {accepts}"


def _line(d: object, held: Held) -> str:
    if held.window == EVIDENCE:
        return _line_of_evidence(d, held)
    # What a record that cannot be read is about is not known: it can be a later version's.
    words = _WORDS.get(held.window, _ANY) if held.differ else _ANY
    own = (" An outcome you wrote into §9 by hand since then reads as the session's too: put §9 "
           "back, and record it with `pdca signoff`." if (_SUMMARY, _CHANGED_9) in held.differ else
           " An edit of your own since then (a box ticked in SUMMARY.md, a revised brief.md) reads "
           f"as {words.one}'s change too: if that is all that changed, delete the record, as "
           "putting the file back would undo your edit."
           if held.differ and held.window != SIGNOFF else "")
    how = (("judged" if held.window == SIGNOFF else "found nothing wrong in")
           + " what that left, but could not remove its record. Since then, " if held.judged else
           "could not put right what that left: " if held.unrestored else
           "died before it could check what that left, or did not undo all of it or remove its "
           "record afterwards: ")
    return (f"{_called(d)} is held — {words.ran}, and the driver {how}"
            f"{_what(held)}. None of it is evidence, so the command goes no further "
            f"with the bundle. First make sure that {words.who} the driver had started has ended, "
            f"as it can still be running and write to the bundle. {ways_out(held)}, then "
            f"re-run.{own}")


def _line_of_evidence(d: object, held: Held) -> str:
    """:func:`_line` for a bundle that its seal holds (#1289)."""
    own = ("An outcome you wrote into §9 by hand reads the same: take it out, and record it with "
           "`pdca signoff`." if _SUMMARY in dict(held.differ) else
           "An edit of your own reads the same: if that is all that changed, delete that file.")
    return (f"{_called(d)} is held — {_WORDS[EVIDENCE].ran}, so that is not what the driver wrote "
            f"or took in: {_what(held)}. None of it is evidence, so the command goes no further "
            f"with the bundle. First make sure that nothing a gate row, a builder or a session "
            f"started is still running, as it can write to the bundle again. {ways_out(held)}, "
            f"then re-run. {own}")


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


def _note(held: Held, whom: str = "the bundle") -> str:
    if held.differ == [_GONE]:
        its = "its path" if whom == "the bundle" else f"the path of {whom}"
        unless = ("if it has a SUMMARY.md" if held.unrestored else
                  "unless it reads as this one did before")
        return (f" No bundle is found at {its} now, so none is held there. The record "
                f"{json.dumps(str(held.record))} stays: a bundle put there by hand is held "
                f"{unless}. Delete the record to accept it as it is.")
    return (f" Every later command holds {whom} too, by its record: {_what(held)}. "
            f"{ways_out(held)}.")
