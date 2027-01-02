"""The digests of a bundle's evidence, kept outside it, so a late write is not believed (#1289).

A bundle's state is its files (ADR-0003), and the driver compares them before and after each process
that can write there (:mod:`unfinished`). A process that outlives the last of these comparisons
can still write: a gate row that moved to a session of its own, say, or any row once its driver was
killed. Nothing looks at that any more, so an accepted ``SUMMARY.md`` it leaves would read as a
human's.

So the driver keeps, for each bundle such a process was ever started on, a digest of the files that
decide its state and of what ``publish`` pushes (:data:`SEALED`): the *seal*. Two rules make it:

* **One writer.** The driver writes each of these files through :func:`write` (or
  :func:`writing`), or takes in a builder's through :func:`accept`, and these keep the seal. The
  digest is of what the driver has in hand, never of what it finds afterwards. Each changes the
  digest of its own file alone, so none of them can make another file good that was changed.
* **One reader.** ``unfinished.found`` asks :func:`found` too, so a file that appeared, or reads
  otherwise than its digest says, holds the bundle for every command, as an unfinished beat does.

**What never holds.** A file that is gone: each state short of the one it stood for is reached by
work that is done again. Of ``SUMMARY.md``, all but §9, and §9 too until it has an outcome: ticks
and notes there are the operator's. Any file that is not in :data:`SEALED`, ``brief.md`` above all.

**Where there is none.** The seal is made as the first window on the bundle opens (:func:`begin`),
from what is there then, as nothing can tell more of it. A bundle without one, made by an older
harness or cloned, reads as its files say. Nothing else ever takes in what it finds: a file that
differs holds the bundle until it is put right, or the operator deletes the seal.

**One release, not two.** While a window is open, or was left open by a driver that died, the
seal names its record (``window``, the record's token). Should that record then be gone without the
driver having settled it, the operator deleted it to accept the bundle as it stands, and the seal
counts for nothing any more. The next window makes a new one. Beside the record of another window,
the seal stands: the driver that replaced a leftover may have died before it noted that here.

The seal lies beside the record of the window, and is as local to one host. Gate rows run as the
driver's own user, so one that looks for this file can rewrite or remove it. That is not closed
here: it takes confinement of the rows (ADR-0027).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import stat
import time
from collections.abc import Iterator
from pathlib import Path
from typing import IO

from . import unfinished

#: The files of a bundle that decide its state, or are what ``publish`` pushes. Not
#: ``publish.json``: where a PR cannot be told, the driver itself has the operator write it there.
SEALED = ("patch.diff", "close-disposition", "check-gates.json", "SUMMARY.md")
#: What the seal is named, beside the record of the bundle's window (``unfinished._stem``).
SUFFIX = ".seal"
#: The lock that those who change a seal take in turn.
LOCK_SUFFIX = ".sealing"
_VERSION = 1
_MAX = 1024 * 1024
#: How long a reader that sees a difference waits for a write that may be under way, in seconds.
_PATIENCE = 1.0
#: How often a seal that is written again while it is read is read.
_LOOKS = 20


# ----------------------------------------------------------------------------
# What a file reads as.
# ----------------------------------------------------------------------------
def _mark_9(text: str) -> list[str]:
    """Of ``SUMMARY.md``'s ``text``, a digest of §9 once that has an outcome, else of nothing."""
    from . import signoff   # lazy: it writes through this module
    lines = [line.rstrip() for line in signoff.signed_section(text).splitlines()]
    return ["§9", hashlib.sha256("\n".join(lines).strip().encode("utf-8", "surrogatepass"))
            .hexdigest()]


def _mark_of(name: str, text: str) -> list[str]:
    """What file ``name`` reads as once ``Path.write_text`` has put ``text`` there, with the line
    ends of the host."""
    if name == unfinished._SUMMARY:
        return _mark_9(text)
    return ["file", hashlib.sha256(text.replace("\n", os.linesep).encode("utf-8")).hexdigest()]


def _mark_at(at: Path, name: str) -> list[str] | None:
    """What file ``name`` of the bundle at ``at`` reads as now, None where there is none."""
    if name != unfinished._SUMMARY:
        return unfinished._now(at / name, None)
    try:
        if unfinished._absent(at / name):
            return None
        return _mark_9(unfinished.read_summary(at))
    except (OSError, ValueError):
        return unfinished._UNREADABLE


# ----------------------------------------------------------------------------
# The seal on disk.
# ----------------------------------------------------------------------------
def _load(raw: bytes | str) -> dict:
    """The seal ``raw`` holds. Raises ``ValueError`` for one this version did not write."""
    if isinstance(raw, str):
        raise ValueError("it is no regular file the driver can read")
    seal = json.loads(raw)
    if not isinstance(seal, dict) or seal.get("version") != _VERSION:
        raise ValueError("it is of another version")
    if not (isinstance(seal.get("entries"), dict) and isinstance(seal.get("leads_to"), list)
            and isinstance(seal.get("window"), str | None)
            and all(isinstance(marks, list) for marks in seal["entries"].values())):
        raise ValueError("it is not whole")
    return seal


def _token(raw: bytes | str | None) -> str | None:
    """Which window the record ``raw`` is of, None for no record. Of one that cannot be read, which
    holds the bundle by itself, "?"."""
    if raw is None:
        return None
    try:
        return str(unfinished._load(raw).get("token"))
    except (ValueError, RecursionError):
        return "?"


def _in_force(record: Path) -> dict | None:
    """The seal beside ``record``, or None: there is none, or the operator has released the bundle
    (``window``, in the module's text). Raises ``OSError`` or ``ValueError`` where that cannot be
    told."""
    for _ in range(_LOOKS):
        raw = unfinished._read(record.with_suffix(SUFFIX))
        if raw is None:
            return None
        seal = _load(raw)
        # Another window's record: one that replaced a leftover, by a driver that has yet to note
        # it here, or died before it did.
        if seal["window"] is None or unfinished._read(record) is not None:
            return seal
        if unfinished._read(record.with_suffix(SUFFIX)) == raw:   # not just being settled
            return None
    raise BlockingIOError(f"{record.with_suffix(SUFFIX)}: it changes all the time")


@contextlib.contextmanager
def _turn(record: Path, patience: float, *, shared: bool = False) -> Iterator[None]:
    """Have the seal beside ``record`` to oneself, or (``shared``) with other readers only. Raises
    ``OSError`` where that takes longer than ``patience``."""
    lock = record.with_suffix(LOCK_SUFFIX)
    try:
        fh = open(lock, "rb" if shared else "a+b", opener=unfinished._at_once)
    except PermissionError:      # a process the driver started can have shut it
        fh = open(lock, "rb", opener=unfinished._at_once)
    with fh:
        if not unfinished._try_lock(fh, shared=shared, until=time.monotonic() + patience):
            raise BlockingIOError("another command is at it")
        yield


def _save(record: Path, seal: dict) -> None:
    """Write the seal beside ``record``: in one step, or where a process the driver started has shut
    the directory or the file, over what it holds. A driver killed half-way in that leaves one that
    cannot be read, which holds the bundle. Raises ``OSError`` where neither can be done."""
    path, raw = record.with_suffix(SUFFIX), unfinished._dump(seal)
    tmp = path.with_name(f"{unfinished._WRITING}{secrets.token_hex(8)}")
    try:
        try:
            with open(tmp, "xb") as fh:
                _write_all(fh, raw)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise
        os.chmod(path, 0o600)
        with open(path, "r+b") as fh:
            _write_all(fh, raw)


def _write_all(fh: IO[bytes], raw: bytes) -> None:
    fh.write(raw)
    fh.truncate()
    fh.flush()
    os.fsync(fh.fileno())


def _without_gone(at: Path, entries: dict) -> dict:
    """``entries`` less those of files that are not there now: put back later, one was not put
    there by the driver."""
    return {n: marks for n, marks in entries.items() if _mark_at(at, n) is not None}


# ----------------------------------------------------------------------------
# For :mod:`unfinished`: the one reader, and what a window does to the seal.
# ----------------------------------------------------------------------------
def found(at: Path, record: Path) -> unfinished.Held | None:
    """Why the seal beside ``record`` holds the bundle at ``at``, or None: there is no seal, or
    nothing differs, or this very run has a window open on the bundle, and compares it as that
    closes. Another run that has one open answers for no change to these files, which an earlier
    beat's process can make meanwhile. Changes nothing. Raises ``OSError`` where that cannot be
    told."""
    if unfinished._absent(record.with_suffix(SUFFIX)) or str(record) in unfinished._OPEN:
        return None
    held, until = _against(at, record), time.monotonic() + _PATIENCE
    # Do copies a patch in before it takes its digest in, and a row's change is put back.
    while held is not None and unfinished._live(record) and time.monotonic() < until:
        time.sleep(0.05)
        held = _against(at, record)
    if held is not None:
        # A write of the driver's own may be half-way: look again once it is done. Where the lock
        # cannot be had, what was seen stands.
        with contextlib.suppress(OSError), _turn(record, _PATIENCE, shared=True):
            held = _against(at, record)
    return held


def _against(at: Path, record: Path) -> unfinished.Held | None:
    differ: list[tuple[str, str]] = []
    try:
        seal = _in_force(record)
        if seal is None or unfinished._absent(at):
            return None
        if not set(seal["leads_to"]) & set(unfinished._leads_to(at)):
            differ.append((".", "is no longer the directory that stood there"))
        for name in SEALED:
            now, was = _mark_at(at, name), seal["entries"].get(name)
            if now is None or (was is not None and now in was):
                continue
            differ.append((name, "cannot be read" if now == unfinished._UNREADABLE else
                           "appeared" if was is None else
                           "changed in §9" if now[0] == "§9" else "changed"))
    except (ValueError, RecursionError) as exc:
        return unfinished.Held(record.with_suffix(SUFFIX), [], f"{type(exc).__name__}: {exc}",
                               unfinished.EVIDENCE)
    return (unfinished.Held(record.with_suffix(SUFFIX), differ, "", unfinished.EVIDENCE)
            if differ else None)


def begin(at: Path, record: Path, was: bytes | None) -> None:
    """A window is open on the bundle at ``at``, by ``record``, which took the place of the leftover
    ``was``: make the seal from what is there, unless one was in force until then. That one takes in
    nothing. Raises ``OSError`` where this fails, and what the window is for may not be started
    then."""
    with _turn(record, unfinished._PATIENCE):
        raw = unfinished._read(record.with_suffix(SUFFIX))
        seal = None if raw is None else _told(record, raw)
        if seal is None or (seal["window"] is not None and was is None):
            marks = {n: _mark_at(at, n) for n in SEALED}
            seal = {"version": _VERSION, "leads_to": unfinished._leads_to(at),
                    "entries": {n: [mark] for n, mark in marks.items() if mark is not None}}
        _save(record, {**seal, "entries": _without_gone(at, seal["entries"]),
                       "window": _token(unfinished._read(record))})


def settled(record: Path, was: bytes | None = None) -> None:
    """The window of ``record`` is over and judged, or undone, and that record about to go: the seal
    stays in force without it, or beside the leftover ``was`` that is put back. Raises ``OSError``
    where that cannot be noted; the record has to stay then."""
    if unfinished._absent(record.with_suffix(SUFFIX)):
        return
    with _turn(record, unfinished._PATIENCE):
        try:
            seal = _in_force(record)
        except ValueError as exc:
            raise OSError(f"{record.with_suffix(SUFFIX)}: {exc}") from exc
        if seal is not None and seal["window"] != _token(was):
            _save(record, {**seal, "window": _token(was)})


def forget_bundle(at: Path, record: Path) -> None:
    """A command is about to write where the bundle at ``at`` was: if none is there now, the one it
    makes starts with no seal. One that cannot be removed stays, and can hold what is made there."""
    with contextlib.suppress(OSError):
        if unfinished._absent(at) and not unfinished._live(record):
            record.with_suffix(SUFFIX).unlink(missing_ok=True)


def _told(record: Path, raw: bytes | str) -> dict:
    """:func:`_load`, for a caller that goes no further where it fails: raises ``OSError``."""
    try:
        return _load(raw)
    except ValueError as exc:
        raise OSError(f"{record.with_suffix(SUFFIX)}: {exc}") from exc


# ----------------------------------------------------------------------------
# For the driver: the one writer.
# ----------------------------------------------------------------------------
@contextlib.contextmanager
def _sealing(d: Path, name: str) -> Iterator[tuple[Path, Path, dict] | None]:
    """Have the seal of bundle ``d`` to oneself, for a change to ``name``: the bundle's path, the
    record the seal lies beside, and the seal; None where none is in force. Raises
    :class:`unfinished.Unsettled` where that cannot be had."""
    try:
        records = unfinished._left(d)
        if not records or unfinished._absent(records[-1][1].with_suffix(SUFFIX)):
            yield None
            return
        at, record = records[-1]      # of a link, what it leads to: the one file there is
        with _turn(record, unfinished._PATIENCE):
            seal = _in_force(record)
            yield None if seal is None else (at, record, seal)
    except (OSError, ValueError) as exc:
        raise unfinished.Unsettled(
            f"{Path(d).name} — the digest of its {name} could not be kept beside the bundle "
            f"({json.dumps(str(exc))}), and without it a later command would hold the bundle for "
            f"that file. Make {json.dumps(str(Path(d).parent / unfinished.RECORD_DIR))} a "
            "directory the driver can write in, the files in it included, then re-run.") from exc


@contextlib.contextmanager
def writing(d: Path, name: str, text: str) -> Iterator[None]:
    """Around the driver's own write of ``text`` to file ``name`` of bundle ``d``, one of
    :data:`SEALED`, in whatever way the caller makes it. The digest goes in first, beside that of
    what stood there, so a driver killed in between leaves a file that reads as one of the two.
    Raises :class:`unfinished.Unsettled`, with nothing written, where the seal cannot be kept. What
    the write itself raises goes on as it is."""
    failed: BaseException | None = None
    with _sealing(d, name) as sealed:
        if sealed is not None:
            at, record, seal = sealed
            mark, entries = _mark_of(name, text), _without_gone(at, seal["entries"])
            sealed = None if seal["entries"].get(name) == [mark] else sealed
        if sealed is not None:
            _save(record, {**seal, "entries": {**entries, name: [*entries.get(name, []), mark]}})
        try:
            yield
        except BaseException as exc:  # noqa: BLE001 — raised again, outside what words the seal's
            failed = exc
        if sealed is not None:
            # Of a write that failed, what stood there, unless the text is there all the same.
            if failed is None or _mark_at(at, name) == mark:
                entries = {**entries, name: [mark]}
            with contextlib.suppress(OSError):     # what stands there reads as it says already
                _save(record, {**seal, "entries": entries})
    if failed is not None:
        raise failed


def write(d: Path, name: str, text: str) -> None:
    """Write ``text`` to file ``name`` of bundle ``d``, and keep the seal (:func:`writing`)."""
    with writing(d, name, text):
        (d / name).write_text(text, encoding="utf-8")


def accept(d: Path, name: str, sha256: str) -> None:
    """Take in file ``name`` of bundle ``d``, which a builder made and the driver has just copied
    there and judged: ``sha256`` is of what it copied, so a change since then is none of it. Raises
    :class:`unfinished.Unsettled` where the seal cannot be kept."""
    with _sealing(d, name) as sealed:
        if sealed is not None:
            at, record, seal = sealed
            _save(record, {**seal, "entries": {**_without_gone(at, seal["entries"]),
                                               name: [["file", sha256]]}})


@contextlib.contextmanager
def archiving(d: Path) -> Iterator[list[str]]:
    """Around the driver's moving files of bundle ``d`` away. It adds the name of each it has moved
    to the list this gives. Their digests go first: one that is put back, at any time from then on,
    was not put there by the driver. So a driver killed in between leaves the bundle held, where
    some are still there. Raises :class:`unfinished.Unsettled`, with nothing moved, where the
    digests cannot be dropped."""
    failed: BaseException | None = None
    moved: list[str] = []
    with _sealing(d, "archived files") as sealed:
        if sealed is not None:
            _save(sealed[1], {**sealed[2], "entries": {}})
        try:
            yield moved
        except BaseException as exc:  # noqa: BLE001 — raised again, as in `writing`
            failed = exc
        if sealed is not None:
            at, record, seal = sealed
            left = {n: m for n, m in seal["entries"].items() if n not in moved}
            if left:
                _save(record, {**seal, "entries": _without_gone(at, left)})
    if failed is not None:
        raise failed
