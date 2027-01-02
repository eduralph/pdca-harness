"""Do's input safety: what the driver holds, brings in and checks around a builder, so that
the builder cannot redirect git or plant files (#505 §1; out of ``leaves`` since #1197).

A builder runs beside its bundle and the git files of the tree it edits. This module is the
driver's check on both:

* the output directory a command builder writes into (:func:`_new_output_dir`), and the
  copy-in of the Do-owned names from it once the builder exits 0 (:func:`_bring_in`,
  :func:`_copy_in`);
* the bundle listing taken just before launch (:func:`_bundle_listing`), the audit against
  it once the builder stops (:func:`_audit_bundle`), and the scrub of what it planted
  (:func:`_scrub_planted`);
* the hold: each entry there at launch, kept in driver memory and put back when the builder
  changed it (:func:`_take_hold`, :class:`_Hold`);
* the git files that say where the edited tree's repository is: checked before Do
  (:func:`_git_hold_before_do`), recorded at launch (:func:`_git_links`, :func:`_scan_git`),
  and checked and put back once the builder stops (:func:`_git_redirects`,
  :func:`_put_back`);
* the one line a refusal prints (:class:`DoRefused`, :func:`_refuse`).

The dependency runs one way: ``leaves`` imports every name defined here, so each
``leaves.<name>`` a caller read before the move still resolves, and this module never
imports ``leaves``. Do's launch (``do_build``, ``_do_build_launch``), the claude builder's
seed record, the failed-Do report and the choice of the tree the builder edits stay in
``leaves`` and call in here.

A test that patches a name a function here calls patches it on THIS module
(``mock.patch("pdca_harness.do_safety.<name>", …)``): the binding ``leaves`` imports is a
second reference that no call from this module reads. A patch on ``leaves.<name>`` still
reaches the callers that stayed there.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import IO, NamedTuple

from . import brief
from . import evidence
from . import hold
from . import lane
from . import rubric as rubric_mod
from . import state
from . import unfinished
from . import worktree
from .config import Config

# Where a FAILED Do builder leaves its captured error tail (#279) — the Do-side twin of the
# reviewer/advisory `check-*.error.log` (#138), so a failed batch can be post-mortem'd from
# the bundle instead of terminal scrollback.
BUILD_ERROR_LOG = "build.error.log"

# Where the Do builder's memory-telemetry samples land (the #420 bound's observability
# arm): one JSON line per heartbeat tick while the leaf runs inside its scope. The
# reviewer/advisory leaves get the same file derived from their error log —
# `check-review.error.log` → `check-review.memory.jsonl` (`_memory_log_for`).
BUILD_MEMORY_LOG = "build.memory.jsonl"


# ----------------------------------------------------------------------------
# Only the driver brings Do's outputs into the bundle (#976, of #919): a bundle file counts
# as evidence only if the beat that owns it wrote it (`state.EVIDENCE_OWNERS`). A command
# builder writes into an output directory of its own; after it exits 0 the driver copies
# the Do-owned names in (`_bring_in`); a Check- or sign-off-owned file in the bundle stops
# Do. Only a claude builder under its seeded sandbox is kept out of the bundle (#1054); no
# other is (#977), so the driver compares the bundle with a listing taken just before
# launch, takes out what it planted and puts back, from bytes it holds in memory, what it
# changed (#920) — in this bundle. Other bundles are only compared, for an unconfined
# builder, and a change there named and refused, never undone (`_siblings_changed`, #1038).
# ----------------------------------------------------------------------------
#: The environment variable a command builder reads its output directory from.
DO_OUTPUT_ENV = "PDCA_DO_OUTPUT"
#: ``<instance>.pdca-do/<bundle>-XXXXXXXX``, beside the instance root.
DO_OUTPUT_SUFFIX = ".pdca-do"
#: Prefixes of copy-in's temporary/backup files, of an entry being taken out, and of the
#: entry a put-back builds before renaming it into place (#920): unowned.
_COPY_IN_PREFIX = ".pdca-copy-in-"
_REMOVING_PREFIX = ".pdca-removing-"
_PUT_BACK_PREFIX = ".pdca-put-back-"
#: What Do holds in memory to put an entry back (#920): a file over the first is held by
#: its fingerprint only and counts for nothing; past the second, in all, neither is the
#: entry that would cross it nor any entry after it (:func:`_take_hold`).
_HOLD_FILE_MAX = 1 << 20
_HOLD_TOTAL_MAX = 64 << 20
#: What the driver writes into the bundle WHILE the builder runs: the retry wrapper's logs.
_WRAPPER_WRITES = frozenset(name.casefold() for name in (BUILD_ERROR_LOG, BUILD_MEMORY_LOG))
#: The names whose presence makes a bundle read past PLANNED (`state.state`).
_PAST_PLAN = frozenset({"patch.diff", state.CLOSE_MARKER.casefold()})


class DoRefused(RuntimeError):
    """Do would not start, or would not bring the builder's output in (#976). The one line
    naming the files is printed first and kept as ``output``; the message names no path, so
    ``flow._isolate`` prints no second line naming them."""

    def __init__(self, line: str) -> None:
        super().__init__("Do refused — the reason is the 'Do refused' line printed above")
        self.output = line


def _refuse(d: Path, reason: str) -> DoRefused:
    """Print the one line saying why Do will not go on, and return the error to raise."""
    line = f"leaves: {d.name} — Do refused: {reason}"
    print(line, file=sys.stderr, flush=True)
    return DoRefused(line)


def _mine(name: str) -> bool:
    """True if bundle path ``name`` may be Do's: a top-level name no other beat owns, or a
    nested one under a first part no beat owns (:data:`state.EVIDENCE_OWNERS`)."""
    parts = Path(name).parts
    owners = state.evidence_owners(parts[0])
    return not (owners if len(parts) > 1 else owners - {state.OWNER_DO})


def _do_owned_names(d: Path) -> list[str]:
    """What copy-in may bring into bundle ``d``, ``patch.diff`` LAST: the ``do`` rows of
    :data:`state.EVIDENCE_OWNERS` and the brief's test path(s), bundle-relative (one that is
    absolute or climbs out with ``..`` is dropped). Read once per Do, before the builder
    starts: the brief is a bundle file the builder could rewrite. A test path another beat
    owns stays in the list, so copy-in refuses a copy of it (:func:`_dest_refusal`); it
    never leaves that beat's entry out of what Do audits and holds (:func:`_left_to_do`)."""
    names = [n for n, owner in state.EVIDENCE_OWNERS.items() if owner == state.OWNER_DO]
    names += [t.as_posix() for t in brief.test_files(d / "brief.md")
              if not (t.is_absolute() or ".." in t.parts)]
    return [n for n in dict.fromkeys(names) if n != "patch.diff"] + ["patch.diff"]


def _left_to_do(name: str, owned: list[str]) -> bool:
    """True if bundle entry ``name`` is a path of ``owned`` that may be Do's (:func:`_mine`):
    only such a path is left out of what Do audits and holds (#920). A test path the brief
    names that another beat owns — ``./brief.md`` or ``.//notes.json``, which ``owned``
    holds as ``brief.md`` / ``notes.json`` — is still that beat's: audited, held, put back."""
    return name in owned and _mine(name)


def _output_base(cfg: Config) -> Path:
    """``<instance>.pdca-do``: beside the instance root, so outside every bundle in it."""
    root = Path(os.path.abspath(cfg.root))
    return root.parent / f"{root.name}{DO_OUTPUT_SUFFIX}"


def _new_output_dir(d: Path, cfg: Config, wt: Path | None) -> Path:
    """A fresh output directory for this Do, outside the bundle and the worktree; the
    retries of this Do reuse it (#537). Returned as its real path, read before launch:
    copy-in takes files only from there, so a later link in its place leads nowhere."""
    base = _output_base(cfg)
    for _ in range(3):
        try:
            base.mkdir(exist_ok=True)
            out = Path(os.path.realpath(tempfile.mkdtemp(prefix=f"{d.name}-", dir=base)))
            break
        except FileNotFoundError:
            continue  # another Do removed the emptied parent in between: make it again
    else:
        raise RuntimeError(f"could not create the builder's output directory under {base}")
    for label, protected in (("bundle", d), ("worktree", wt)):
        if protected is not None and out.is_relative_to(os.path.realpath(protected)):
            shutil.rmtree(out, ignore_errors=True)
            raise RuntimeError(f"the builder's output directory {out} would lie inside the "
                               f"{label} {protected}; move the instance or the target "
                               "checkout so they do not nest, then re-run")
    return out


class _Seed(NamedTuple):
    """What the driver itself put into a claude builder's output directory before launch
    (#1054), as :func:`_seed_record` read it then: each entry by its path under the
    directory, with what :func:`_content` read there; and the tool cache it made
    (``scratch``), whose contents are what the builder's tools cached, no work of its own."""
    entries: dict[str, tuple]
    scratch: frozenset[str] = frozenset()


def _output_entries(out: Path, skip: frozenset[str] = frozenset()):
    """Every entry under ``out`` as ``(its path under out, its path)``, links not followed,
    none at or under an entry of ``skip``. Raises ``OSError`` when a directory in it cannot be
    listed: what it cannot see is never read as nothing there."""
    stack = [""]
    while stack:
        rel = stack.pop()
        with os.scandir(out / rel if rel else out) as found:
            listed = sorted(found, key=lambda e: e.name)
        for entry in listed:
            name = f"{rel}/{entry.name}" if rel else entry.name
            if name in skip:
                continue
            yield name, Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                stack.append(name)


def _builder_left(out: Path, seed: _Seed | None = None) -> bool:
    """Whether a Do's output directory holds anything the driver did not put there for THIS
    Do (``seed``, #1054): an entry it did not seed, or one it seeded that reads otherwise now —
    but nothing inside the tool cache it made. With no ``seed`` (the driver seeded nothing: a
    builder of any family but claude) every entry is the builder's, a ``.claude/`` of its own
    included. Raises ``OSError`` when a directory in it cannot be listed."""
    entries = seed.entries if seed is not None else {}
    for rel, path in _output_entries(out, seed.scratch if seed is not None else frozenset()):
        if rel not in entries or _content(path, False) != entries[rel]:
            return True
    return False


def _content(p: Path, follow: bool) -> tuple:
    """A regular file's size, content hash and permission bits, read from ONE open file
    (through a link if ``follow``), so it cannot be swapped between the check and the read;
    else its type and permission bits. The bits count (#920): a ``chmod`` alone — a
    ``0o600`` ``notes.json`` made readable to all — changes what a reader gets."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)  # a FIFO must not block the driver
    flags |= getattr(os, "O_BINARY", 0)  # Windows: the bytes as they are, not text (#920)
    try:
        fd = os.open(p, flags if follow else flags | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return ("?",)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ("other", stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode))
        h = hashlib.sha256()
        while chunk := os.read(fd, 1 << 20):
            h.update(chunk)
        return ("file", st.st_size, h.hexdigest(), stat.S_IMODE(st.st_mode))
    except OSError:
        return ("?",)
    finally:
        os.close(fd)


def _fingerprint(p: Path) -> tuple:
    """What one bundle entry IS, to tell whether the builder changed it: for it and each
    entry under it, a file's size, content hash and permission bits, a link's target AND
    the content a reader gets through it, a directory's mark and permission bits, or
    ``gone`` / ``?``. Walked with a stack, not recursion, so no depth of directories makes
    it raise; it never enters a linked one."""
    found: list[tuple] = []
    todo = [p]
    while todo:
        q = todo.pop()
        rel = str(q)[len(str(p)):]
        try:
            st = os.lstat(q)
            if stat.S_ISDIR(st.st_mode):
                todo += [q / n for n in sorted(os.listdir(q), reverse=True)]
                found.append((rel, "dir", stat.S_IMODE(st.st_mode)))
            elif stat.S_ISLNK(st.st_mode):
                found.append((rel, "link", os.readlink(q), _content(q, True)))
            else:
                found.append((rel, *_content(q, False)))
        except FileNotFoundError:
            found.append((rel, "gone"))
        except OSError:
            found.append((rel, "?"))
    return tuple(found)


def _audited(name: str) -> bool:
    """True for a top-level bundle entry a beat other than Do owns, bar the logs the retry
    wrapper writes while the builder runs: the builder must leave it as it found it."""
    return (name.casefold() not in _WRAPPER_WRITES
            and bool(state.evidence_owners(name) - {state.OWNER_DO}))


def _bundle_listing(d: Path, owned: list[str]) -> dict[str, tuple]:
    """The pre-launch listing: each audited top-level entry of bundle ``d``, and each path
    of ``owned`` that may be Do's, with its :func:`_fingerprint`. Raises ``OSError`` when
    the bundle cannot be listed."""
    listing = {name: _fingerprint(d / name) for name in os.listdir(d) if _audited(name)}
    return listing | {n: _fingerprint(d / n) for n in owned if _mine(n)}


class _Audit(NamedTuple):
    """What :func:`_audit_bundle` found in a bundle the builder had access to."""
    held: list[str]     # Check/sign-off files that hold the next Do back; left in place
    planted: list[str]  # audited entries that appeared; taken out
    changed: list[str]  # audited entries there at launch that changed or went; put back
    direct: list[str]   # Do-owned paths written straight into the bundle; taken out


def _audit_bundle(d: Path, before: dict[str, tuple], owned: list[str],
                  copied: list[str] = ()) -> _Audit:
    """Compare bundle ``d`` with its pre-launch listing ``before`` (#976). *planted*: an
    audited entry not there at launch (no beat that runs during Do writes one), or a
    changed rubric snapshot, which the next Do makes again once it is gone (`rubric.load`);
    *changed*: any other entry there at launch that differs or is gone, which the caller
    puts back from Do's hold (:meth:`_Hold.settle`, #920); *direct*: a path of ``owned``
    that copy-in did not bring (``copied``) and that appeared or changed. Raises ``OSError``
    when the bundle cannot be listed."""
    names = sorted(os.listdir(d))
    held = state.later_beat_evidence(d, names)
    audited = [n for n in names if n not in held and _audited(n)]
    planted = [n for n in audited if n not in before]
    changed = [n for n in audited if n in before and _fingerprint(d / n) != before[n]]
    planted += [n for n in changed if n.casefold() == rubric_mod.SNAPSHOT.casefold()]
    changed = [n for n in changed if n not in planted]
    changed += [n for n in before if not _left_to_do(n, owned) and n not in names]
    direct = [n for n in owned if _mine(n) and n not in copied and os.path.lexists(d / n)
              and _fingerprint(d / n) != before.get(n)]
    return _Audit(held, planted, changed, direct)


def _audit_known(d: Path, before: dict[str, tuple], owned: list[str]) -> _Audit:
    """:func:`_audit_bundle` for a bundle that cannot be listed (#920): each entry of the
    pre-launch listing ``before`` is read again by its name — so what changed there is still
    found, and put back — as are the Do-owned paths and the close marker. A plant or a
    Check/sign-off file under any other name cannot be found without a listing: the caller
    names the bundle as unlisted. Never raises an ``Exception``."""
    changed = [n for n in before
               if not _left_to_do(n, owned) and _fingerprint(d / n) != before[n]]
    planted = [n for n in changed if _is_snapshot(n) and os.path.lexists(d / n)]
    if state.CLOSE_MARKER not in before and os.path.lexists(d / state.CLOSE_MARKER):
        planted.append(state.CLOSE_MARKER)
    direct = [n for n in owned if _mine(n) and os.path.lexists(d / n)
              and _fingerprint(d / n) != before.get(n)]
    return _Audit([], planted, [n for n in changed if n not in planted], direct)


def _audit_or_known(d: Path, before: dict[str, tuple],
                    owned: list[str]) -> tuple[_Audit, Exception | None]:
    """:func:`_audit_bundle`, or — when the bundle cannot be listed — :func:`_audit_known`
    and why it could not be listed (#920). Never raises an ``Exception``."""
    try:
        return _audit_bundle(d, before, owned), None
    except Exception as exc:  # noqa: BLE001 — whatever stops the listing, read by name
        return _audit_known(d, before, owned), exc


def _scrub_planted(d: Path, planted: list[str]) -> tuple[list[str], list[str]]:
    """Take ``planted`` back out of bundle ``d``; returns ``(removed, stuck)``, never raises.
    Each entry is first RENAMED to an unowned ``.pdca-removing-…`` name, so it stops
    counting at once whatever it is, then deleted. ``stuck`` could not even be renamed —
    nor is one under a directory that is a link: the driver never removes through one."""
    removed: list[str] = []
    stuck: list[str] = []
    for name in planted:
        aside = d / f"{_REMOVING_PREFIX}{os.urandom(8).hex()}"
        try:
            if any(not stat.S_ISDIR(_lmode(d / p)) for p in list(Path(name).parents)[:-1]):
                raise PermissionError("a directory above it is a link")
            os.rename(d / name, aside)
        except FileNotFoundError:
            continue
        except OSError:
            stuck.append(name)
            continue
        removed.append(name)
        _delete_aside(aside)
    return removed, stuck


def _lmode(p: Path) -> int:
    """The mode of ``p`` itself (a link's, not its target's); 0 when it cannot be read."""
    try:
        return os.lstat(p).st_mode
    except OSError:
        return 0


def _odd_past_plan(d: Path, names: list[str]) -> list[str]:
    """The ``patch.diff`` / close marker entries of ``names`` that are no regular file — a
    directory, a link — which copy-in must not paper over (fail-closed)."""
    return [n for n in names if n.casefold() in _PAST_PLAN and not stat.S_ISREG(_lmode(d / n))]


# ----------------------------------------------------------------------------
# Putting back what the builder changed (#920). The audit names an entry that was there at
# launch and changed or went; Do's hold puts it back from bytes read into driver memory with
# the pre-launch listing — nothing the builder can write — and counts it put back only once
# it reads as that listing says it did. At the end of Do and before each retry.
# ----------------------------------------------------------------------------
#: One node of a held entry: its path below the entry (``""`` for the entry itself), its
#: mode, and its bytes — ``None`` for a directory. A parent comes before its children.
_HeldNode = tuple[str, int, "bytes | None"]


def _is_snapshot(name: str) -> bool:
    """True for the rubric snapshot, which is never put back: the next Do makes it again."""
    return name.casefold() == rubric_mod.SNAPSHOT.casefold()


def _delete_aside(aside: Path) -> None:
    """Delete an entry moved aside under an unowned name; a leftover is named, never raised."""
    try:
        if stat.S_ISDIR(_lmode(aside)):
            shutil.rmtree(aside)
        else:
            aside.unlink()
    except Exception as exc:  # noqa: BLE001 — e.g. a deep tree's RecursionError (3.11)
        print(f"leaves: {aside.parent.name} — could not delete {json.dumps(aside.name)} "
              f"({json.dumps(str(exc))}); under that name it is not state, delete it by hand.",
              file=sys.stderr)


def _swap_in(tmp: Path, p: Path, stranded: list[Path]) -> None:
    """Rename ``tmp``, beside ``p``, to ``p``: in one step over a file or a link. A directory
    at ``p``, or anything there when ``tmp`` is a directory, is first moved aside to an
    unowned name and deleted once ``tmp`` is in. However the rename is stopped — a failure,
    or an interrupt between the two renames — what was at ``p`` is moved back rather than
    leave it missing. When it cannot be moved back, its aside name goes into ``stranded``,
    so the line can say where the builder's version is (#920). Raises what stopped it."""
    aside = None
    try:
        if os.path.lexists(p) and (stat.S_ISDIR(_lmode(p)) or stat.S_ISDIR(_lmode(tmp))):
            aside = p.with_name(f"{_REMOVING_PREFIX}{os.urandom(8).hex()}")
            os.rename(p, aside)
        os.replace(tmp, p)
    except BaseException:
        if aside is not None and os.path.lexists(aside):
            if os.path.lexists(tmp):  # it never went in: the builder's version goes back
                if not os.path.lexists(p):
                    with contextlib.suppress(OSError):
                        os.rename(aside, p)
                if os.path.lexists(aside):
                    stranded.append(aside)
            else:  # it went in just before an interrupt: the aside is only what it replaced
                _delete_aside(aside)
        raise
    if aside is not None:
        _delete_aside(aside)


def _give_mode(fh, p: Path, mode: int) -> None:
    """Give ``p``, a new file open as ``fh``, the permission bits ``mode``: through the open
    file where there is ``os.fchmod``, else by its path (Windows has no ``os.fchmod``
    before Python 3.13, #920)."""
    if hasattr(os, "fchmod"):
        os.fchmod(fh.fileno(), mode)
    else:
        os.chmod(p, mode)


def _put_back_file(p: Path, want: bytes, mode: int, stranded: list[Path]) -> bool:
    """Make ``p`` the regular file holding ``want`` again (#920), with ``mode``. Written
    under a short name, random per call and never derived from ``p``'s, beside it
    (``open(…, "xb")``, which neither follows nor reuses an entry there), then renamed over
    it with ``os.replace`` (:func:`_swap_in`, which fills ``stranded``). True once it is in
    place; never raises an ``Exception``: a put-back that fails is named, not raised."""
    tmp = p.with_name(f"{_PUT_BACK_PREFIX}{os.urandom(6).hex()}")
    made = False
    try:
        with open(tmp, "xb") as fh:
            made = True
            fh.write(want)
            _give_mode(fh, tmp, mode)
        _swap_in(tmp, p, stranded)
        return True
    except BaseException as exc:
        if made:
            with contextlib.suppress(OSError):
                tmp.unlink()
        if not isinstance(exc, Exception):
            raise
        return False


def _put_back_tree(p: Path, nodes: list[_HeldNode], stranded: list[Path]) -> bool:
    """Make ``p`` the directory ``nodes`` describe again, whole (#920): each directory and
    file in it as held and nothing else, built under a short name, random per call, beside
    it, then renamed into place (:func:`_swap_in`, which fills ``stranded``) — so nothing is
    written through what the builder left there (a link, a file, a changed tree). True once
    it is in place; never raises an ``Exception``."""
    tmp = p.with_name(f"{_PUT_BACK_PREFIX}{os.urandom(6).hex()}")
    made = False
    try:
        dirs: list[tuple[Path, int]] = []
        for rel, mode, data in nodes:  # a parent before its children
            q = tmp / rel
            if data is None:
                q.mkdir(mode=0o700)
                made = True
                dirs.append((q, mode))
            else:
                with open(q, "xb") as fh:
                    fh.write(data)
                    _give_mode(fh, q, mode)
        for q, mode in reversed(dirs):  # innermost first, once nothing more goes into it
            os.chmod(q, mode)
        _swap_in(tmp, p, stranded)
        return True
    except BaseException as exc:
        if made and os.path.lexists(tmp):
            _delete_aside(tmp)
        if not isinstance(exc, Exception):
            raise
        return False


def _entry_nodes(p: Path) -> tuple[list[tuple[str, int, int | None]], bool]:
    """The real directories and regular files of bundle entry ``p`` as ``(path below it,
    mode, size)`` — size ``None`` for a directory — a parent before its children; and
    whether that is all of it: False when something in it is no regular file or real
    directory (a link, a FIFO) or a directory in it cannot be listed. Walked with a stack,
    not recursion, as :func:`_fingerprint` is."""
    nodes: list[tuple[str, int, int | None]] = []
    whole = True
    todo = [""]
    while todo:
        rel = todo.pop()
        try:
            st = os.lstat(p / rel)
            if stat.S_ISDIR(st.st_mode):
                nodes.append((rel, stat.S_IMODE(st.st_mode), None))
                todo += [f"{rel}/{n}" if rel else n
                         for n in sorted(os.listdir(p / rel), reverse=True)]
            elif stat.S_ISREG(st.st_mode):
                nodes.append((rel, stat.S_IMODE(st.st_mode), st.st_size))
            else:
                whole = False
        except OSError:
            whole = False
    return nodes, whole


def _read_held(p: Path) -> bytes:
    """The bytes of regular file ``p``, read from ONE open file that follows no link, does
    not block on a FIFO and, on Windows, is read as bytes, not text. Raises ``OSError`` when
    it cannot be read, or is no longer a regular file of at most :data:`_HOLD_FILE_MAX`
    bytes."""
    fd = os.open(p, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_BINARY", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{p.name} is no longer a regular file")
        chunks: list[bytes] = []
        size = 0
        while chunk := os.read(fd, 1 << 20):
            size += len(chunk)
            if size > _HOLD_FILE_MAX:
                raise OSError(f"{p.name} grew past {_HOLD_FILE_MAX} bytes as it was read")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


class _Hold:
    """What one Do holds to put back what its builder changes in the bundle (#920): the
    launch bytes of each audited entry that can be held (:func:`_take_hold`), in driver
    memory only. ``restored`` / ``lost``: the entries this Do has put back / found changed
    and could not put back so far; ``removed``: what an attempt planted that was taken out
    before a retry. All three are carried to the end of Do — so a Do one attempt of which
    changed or planted anything is refused even when a later attempt was clean.
    ``stranded``: for an entry of ``lost``, the unowned name in the bundle where its put-back
    moved the builder's version and could not move it back from — kept, however many times
    the entry is settled again, until it is back. ``stopped``: an interrupt that landed
    inside a put-back; once the line naming what is left is out, the caller raises it
    (:meth:`raise_stopped`). ``window``: the record on disk that the builder could write the
    bundle and was not judged yet (#1295, :mod:`unfinished`), once it is open."""

    def __init__(self, held: dict[str, list[_HeldNode]]) -> None:
        self.held = held
        self.window: unfinished.Window | None = None
        self.restored: list[str] = []
        self.lost: list[str] = []
        self.removed: list[str] = []
        self.stranded: dict[str, str] = {}
        self.stopped: BaseException | None = None

    def settle(self, d: Path, before: dict[str, tuple], changed: list[str]) -> None:
        """Put back each entry of ``changed`` that is held; it counts as put back only once
        it reads as the pre-launch listing ``before`` says it did, and is ``lost`` otherwise,
        as is an entry held by fingerprint only. The rubric snapshot is not put back: the
        next Do makes it again. An interrupt inside a put-back stops the put-backs: that
        entry is ``lost`` unless it reads as at launch, every one after it is ``lost``, and
        the interrupt is kept in ``stopped``. An entry settled again — at the end of a Do
        whose put-back before a retry stranded the builder's version — keeps that aside's
        name while it is not back; once it is, the aside is deleted, as a put-back that went
        in deletes its own. Never raises an ``Exception``."""
        for name in changed:
            nodes = None if _is_snapshot(name) else self.held.get(name)
            stranded: list[Path] = []
            back = False
            if nodes is not None and self.stopped is None:
                try:
                    back = (_put_back_entry(d / name, nodes, stranded)
                            and _fingerprint(d / name) == before.get(name))
                except BaseException as exc:  # noqa: BLE001 — an interrupt: named, re-raised
                    self.stopped = exc
                    back = _fingerprint(d / name) == before.get(name)
            for seen in (self.restored, self.lost):
                if name in seen:
                    seen.remove(name)
            (self.restored if back else self.lost).append(name)
            if back:  # what an earlier put-back stranded is only the builder's version now
                aside = self.stranded.pop(name, None)
                if aside is not None:
                    _delete_aside(d / aside)
            elif stranded:
                self.stranded[name] = stranded[0].name
            # Else nothing was stranded this time (with the entry missing, nothing is moved
            # aside): an earlier put-back's aside, if any, still holds the builder's version
            # and stays named.

    def judged(self, copied: Iterable[str] = ()) -> str:
        """The driver has judged what the builder left, and put back what it could: its record
        goes, or stays and holds the bundle from here on when not all of it reads as at launch
        (#1295, :meth:`unfinished.Window.close`). To be called before the line about it reads the
        bundle's state. ``copied``: what the driver itself copied in and read back. Returns what
        that line is to add for a record that stays, "" for none; the same each time."""
        return "" if self.window is None else self.window.close(left_out=copied)

    def raise_stopped(self) -> None:
        """Raise the interrupt that landed inside a put-back, if one did (#920)."""
        if self.stopped is not None:
            raise self.stopped

    def before_retry(self, d: Path, before: dict[str, tuple], owned: list[str]) -> bool:
        """Before a retry is spawned: put back what the attempts so far changed and take out
        what they planted, so every entry another beat owns reads as it did at launch —
        there or not there. False — the retry must not be spawned, and the end of Do (run
        next) names what is left — when anything could not be put back or taken out, a
        Check or sign-off file is there (it stays, as the hold of every later Do), the
        bundle cannot be listed, or an interrupt landed inside a put-back (``stopped``: a
        Ctrl-C stops the Do even when the entry it landed in went back in). The rubric
        snapshot waits for the end of Do: each retry is sent the rubric text read before
        attempt 1, so it never reads the snapshot. What an attempt wrote straight into the
        bundle under a Do-owned name is Do's own, and also left for the end of Do
        (:func:`_bring_in`)."""
        try:
            audit = _audit_bundle(d, before, owned)
        except Exception:  # noqa: BLE001 — what cannot be listed cannot be shown as at launch
            return False
        removed, stuck = _scrub_planted(d, [n for n in audit.planted if not _is_snapshot(n)])
        self.removed += [n for n in removed if n not in self.removed]
        self.settle(d, before, [n for n in audit.changed if not _is_snapshot(n)])
        return self.stopped is None and not (self.lost or stuck or audit.held)


def _put_back_entry(p: Path, nodes: list[_HeldNode], stranded: list[Path]) -> bool:
    """Put held entry ``p`` back: a file with :func:`_put_back_file`, a directory whole."""
    _rel, mode, data = nodes[0]
    if data is not None:
        return _put_back_file(p, data, mode, stranded)
    return _put_back_tree(p, nodes, stranded)


def _unreadable(before: dict[str, tuple], owned: list[str]) -> list[str]:
    """What the listing ``before`` (:func:`_bundle_listing`) could not read outside what of
    ``owned`` is left to Do (:func:`_left_to_do`): each path it marks "?" (`_fingerprint`), a
    file it could not open or read or a directory it could not list — named with "/" on
    every host, as `_fingerprint` keeps the path below an entry as ``os.sep`` gives it
    (#920)."""
    return [n + node[0].replace(os.sep, "/") for n in before if not _left_to_do(n, owned)
            for node in before[n] if node[1:] == ("?",)]


def _refuse_unreadable(d: Path, unreadable: list[str], who: str = "builder") -> None:
    """Refuse Do, before the builder starts, when ``unreadable`` names anything audited in
    bundle ``d`` that the driver cannot read (#920). ``who`` is the leaf about to run in
    the bundle: the builder, or a sizer pass, before which neither starts (#918) — and for
    which Do's own paths count too, which are taken out rather than put back."""
    if unreadable:
        undone, started = (("put back", "the builder was not started") if who == "builder" else
                           ("undone", f"neither the {who} nor the builder was started"))
        raise _refuse(d, f"cannot read {json.dumps(sorted(set(unreadable)))} in the bundle, so "
                         f"a change the {who} made to it could be neither seen nor {undone}; "
                         f"{started}. Make it readable, then re-run.")


def _take_hold(d: Path, before: dict[str, tuple], owned: list[str], *,
               who: str = "builder") -> _Hold:
    """Hold, in driver memory, the bytes of each audited entry of bundle ``d`` there at
    launch, so Do can put back what its builder changes (#920). Taken right after the
    pre-launch listing ``before``, against which a put-back is judged.

    An entry is held whole or not at all, and what is held is capped, counted in one fixed
    order and never in listing order, so a bundle holds the same entries on every host:
    ``brief.md``, the other regular files sorted by name, then each real directory sorted by
    name, its files in sorted path order. A file over :data:`_HOLD_FILE_MAX` bytes is held
    by its fingerprint only (named when it changed, never put back) and counts for nothing;
    the first one that would take the running total past :data:`_HOLD_TOTAL_MAX`, and every
    entry after it, is held by its fingerprint only too. A directory with one such file in
    it, or with anything in it that is no regular file or real directory (a link, a FIFO),
    is held by its fingerprint only as a whole — never in part: a partial tree would leave
    out what the builder's version had there. So is a top-level link or FIFO, and so is the
    rubric snapshot, which the next Do makes again.

    Raises :class:`DoRefused`, before the builder starts, when an audited regular file
    cannot be read or an audited directory listed: the builder could change it unseen.
    ``who`` is the leaf the hold is taken for, which that line names (#918)."""
    names = [n for n in before if not _left_to_do(n, owned) and not _is_snapshot(n)]
    unreadable = _unreadable(before, owned)
    files = sorted((n for n in names if stat.S_ISREG(_lmode(d / n))),
                   key=lambda n: (n != "brief.md", n))
    dirs = sorted(n for n in names if stat.S_ISDIR(_lmode(d / n)))
    held: dict[str, list[_HeldNode]] = {}
    total, full = 0, False
    for name in [*files, *dirs]:
        nodes, whole = _entry_nodes(d / name)
        whole = whole and not full  # an entry after the one that crossed the cap
        for _rel, _mode, size in sorted((node for node in nodes if node[2] is not None),
                                        key=lambda node: node[0]):
            if size > _HOLD_FILE_MAX:  # by its fingerprint only; it never counts
                whole = False
                continue
            full = full or total + size > _HOLD_TOTAL_MAX
            if full:
                whole = False
            else:
                total += size
        if not whole:
            continue
        try:
            held[name] = [(rel, mode, None if size is None else _read_held(d / name / rel))
                          for rel, mode, size in nodes]
        except OSError:
            unreadable.append(name)
    _refuse_unreadable(d, unreadable, who)
    return _Hold(held)


def _open_window(d: Path, window: str, entries: dict[str, tuple],
                 owned: list[str]) -> unfinished.Window:
    """Record on disk that the leaf about to run can write bundle ``d`` (#1295): ``entries`` as
    its hold was taken with, of which Do's own paths and the rubric snapshot may go, as the next
    Do makes them again. The last thing before that leaf starts. Raises
    :class:`unfinished.Unrecorded`, and it may not be started then."""
    return unfinished.open_window(d, entries, window=window, may_go=[
        *(n for n in owned if _mine(n)), *(n for n in entries if _is_snapshot(n))])


def _put_back_said(hold: _Hold, who: str = "builder") -> list[str]:
    """The clauses naming each entry there at launch that the builder — or ``who``, the leaf
    that ran in the bundle (the sizer, #918) — changed or removed: put back as it was
    (``hold.restored``), or not (``hold.lost``, #920) — bar a rubric snapshot that went,
    which the next Do makes again — and, for one whose put-back moved that leaf's version
    aside and could not move it back, where that version is now. Names go through
    ``json.dumps``."""
    said = []
    if hold.restored:
        said.append(f"{json.dumps(hold.restored)}, there when the {who} started, changed or "
                    "went while it ran and was put back as it was then")
    snapshot = [n for n in hold.lost if _is_snapshot(n)]
    lost = [n for n in hold.lost if not _is_snapshot(n)]
    if lost:
        said.append(f"{json.dumps(lost)}, there when the {who} started, changed or went "
                    "while it ran and could NOT be put back: put those right by hand now")
    for name, aside in hold.stranded.items():
        said.append(f"to put {json.dumps(name)} back, the {who}'s version of it was moved to "
                    f"{json.dumps(aside)} in the bundle and could not be moved back: it is "
                    f"there now, so move it back to {json.dumps(name)} by hand")
    if snapshot:
        said.append(f"{json.dumps(snapshot)} went while it ran; the next Do makes it again")
    return said


def _planted_line(d: Path, how: str, held: list[str], removed: list[str], stuck: list[str],
                  hold: _Hold, stale: list[str] = (),
                  unlisted: Exception | None = None) -> str:
    """The ONE line naming what the builder left in the bundle that it must not have (#976),
    and each entry there at launch that it changed: put back (``hold.restored``) or not
    (``hold.lost``, #920). ``unlisted``: why the bundle could not be listed, when it could
    not — what was there at launch was then read by its name (:func:`_audit_known`), but
    nothing shows what else is there. Every name goes through ``json.dumps``, so a newline or
    terminal escape in one cannot split the line; the state is read, not assumed, and the
    next step given is the true one: where this Do's record now holds the bundle (#1295), by
    what its files alone read as, and the line ends with the ways out of that hold."""
    stays = hold.judged()   # before the state is read
    said = []
    if unlisted is not None:
        said.append(f"the bundle could not be listed ({json.dumps(repr(unlisted))}), so it "
                    "cannot be shown to hold no Check/sign-off file or other file the "
                    "builder added")
    if held:
        said.append(f"the bundle holds files only Check or sign-off may write: "
                    f"{json.dumps(held)}")
    if removed:
        said.append(f"{json.dumps(removed)}, written straight into the bundle, was taken "
                    "out again")
    if stuck:
        said.append(f"{json.dumps(stuck)}, written straight into the bundle, could NOT be "
                    "taken out")
    said += _put_back_said(hold)
    if stale:
        said.append(f"{json.dumps(stale)}, in the bundle from before this Do, has no copy in "
                    "the builder's output directory, so it is not this Do's")
    try:
        now = files = state.state(d)
        on_record = bool(stays) and now == state.HELD
        if on_record:
            files = state._state(d)
    except Exception:  # noqa: BLE001 — this line must still be printed
        now, files, on_record = "unreadable", "unreadable", False
    if files != state.PLANNED:  # only what the builder did can do that (an unwritable bundle)
        nxt = (f"do NOT trust {f'the {files} its files read as' if on_record else 'that state'}"
               ", which only what the builder did gives it: put right by hand every file this "
               "line names before anything else runs on it.")
    elif held:
        nxt = (f"a re-run is refused until {json.dumps(held)} are moved out of "
               f"{json.dumps(str(d))}.")
    elif stuck or stale:
        nxt = f"move {json.dumps([*stuck, *stale])} out of {json.dumps(str(d))} before a re-run."
    elif unlisted is not None:
        nxt = (f"before a re-run, make {json.dumps(str(d))} listable again and look in it by "
               "hand for anything the builder added.")
    elif on_record:
        nxt = "a re-run is refused until that is put right."
    elif any(not _is_snapshot(n) for n in hold.lost):   # only their permission bits differ
        nxt = "a re-run is not refused for them."
    elif hold.restored or hold.lost:
        nxt = ("a plain re-run builds on the bundle as it was before this Do"
               f"{', once the record named here is gone' if stays else ''}.")
    else:
        nxt = f"a builder writes its outputs only to ${DO_OUTPUT_ENV}."
    return (f"after the builder {how}, {'; '.join(said)}. Nothing was copied in and the "
            f"bundle reads {now}; {nxt}{stays}")


def _dest_refusal(d: Path, name: str) -> str | None:
    """Why copy-in must not write ``name`` into bundle ``d``, or ``None`` (#976). Each part
    already there must be a real directory, the last a regular file, never a link — a
    ``t -> .`` link would turn a test file ``t/SUMMARY.md`` into the bundle's own
    ``SUMMARY.md``. As written and as resolved, the path must be one Do may own."""
    if not _mine(name):
        return f"{json.dumps(name)} is a path another beat owns"
    parts = Path(name).parts
    cur = d
    for i, part in enumerate(parts):
        cur = cur / part
        shown = json.dumps(Path(*parts[:i + 1]).as_posix())
        if os.path.islink(cur):
            return f"{shown} in the bundle is a symbolic link"
        if not os.path.lexists(cur):
            break
        if i == len(parts) - 1 and not stat.S_ISREG(os.lstat(cur).st_mode):
            return f"{shown} in the bundle is not a regular file"
        if i < len(parts) - 1 and not stat.S_ISDIR(os.lstat(cur).st_mode):
            return f"{shown} in the bundle is not a directory"
    real_bundle = Path(os.path.realpath(d))
    real = Path(os.path.realpath(d / name))
    if real == real_bundle or not real.is_relative_to(real_bundle):
        return f"{json.dumps(name)} resolves outside the bundle"
    if not _mine(real.relative_to(real_bundle).as_posix()):
        return f"{json.dumps(name)} resolves to a path another beat owns"
    return None


def _make_parents(d: Path, parent: Path, made: list[Path]) -> None:
    """Create the missing directories from bundle ``d`` down to ``parent`` one by one, each
    added to ``made`` (outermost first) as soon as it exists, so an undo can remove it."""
    cur = d
    for part in parent.relative_to(d).parts:
        cur = cur / part
        if not os.path.lexists(cur):
            cur.mkdir()
            made.append(cur)


#: One file copy-in renamed into the bundle: its name, where it went, and where the file
#: it replaced was moved aside (``None`` when there was none) — what undoing it needs.
_CopiedIn = tuple[str, Path, "Path | None"]


def _undo_copy_in(undo: list[_CopiedIn], copied: list[str], made: list[Path]) -> list[str]:
    """Put back what copy-in replaced and remove what it added — FILES first, ``patch.diff``
    first among them so the bundle reads PLANNED again at once, then the directories it
    made, innermost first. Returns the names it could not undo."""
    failed: list[str] = []
    for name, dest, backup in sorted(undo, key=lambda entry: entry[0] != "patch.diff"):
        try:
            if backup is not None:
                os.replace(backup, dest)
            else:
                dest.unlink(missing_ok=True)
        except OSError:
            failed.append(name)
            continue
        if name in copied:
            copied.remove(name)
    for p in reversed(made):
        with contextlib.suppress(OSError):
            p.rmdir()
    return failed


class _Hashing(NamedTuple):
    """A file to copy into, whose bytes go into ``digest`` too."""
    out: IO[bytes]
    digest: hashlib._Hash

    def write(self, raw: bytes) -> int:
        self.digest.update(raw)
        return self.out.write(raw)


def _new_copy(src: Path, where: Path) -> tuple[Path, str]:
    """A copy of ``src`` under a fresh ``.pdca-copy-in-…`` name in directory ``where``, with
    the mode a new file there gets — ``0o666``, or ``0o777`` when ``src`` is executable,
    less the umask — not ``mkstemp``'s ``0o600``. Neither end follows a symbolic link. With it, the
    sha256 of what was copied (#1289)."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    mode, digest = 0o777 if os.lstat(src).st_mode & stat.S_IXUSR else 0o666, hashlib.sha256()
    for _ in range(100):
        tmp = where / f"{_COPY_IN_PREFIX}{os.urandom(6).hex()}"
        try:
            out_fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, mode)
            break
        except FileExistsError:
            continue
    else:
        raise FileExistsError(f"no free {_COPY_IN_PREFIX}* name in {where}")
    try:
        with os.fdopen(out_fd, "wb") as out, \
                os.fdopen(os.open(src, os.O_RDONLY | nofollow), "rb") as inp:
            shutil.copyfileobj(inp, _Hashing(out, digest))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp, digest.hexdigest()


class _NotCopied(Exception):
    """Why :func:`_copy_in` copied nothing, as a clause for the caller's refusal line."""


def _copy_in(d: Path, staging: Path, owned: list[str],
             copied: list[str]) -> tuple[list[_CopiedIn], list[Path], dict[str, str]]:
    """Copy the names of ``owned`` from the output directory ``staging`` (its real path, read
    before launch) into bundle ``d``, in that order, ``patch.diff`` LAST. Fail-closed: each
    source must be a regular file whose real path is its own place under ``staging`` (no
    link on the way, ``staging`` itself included) and each destination pass
    :func:`_dest_refusal`, or nothing is copied (:class:`_NotCopied`). Each file goes to a
    temporary name, then is renamed into place; a file it replaces is moved aside. A failure
    part-way undoes it all — temporary files, files, then directories — and re-raises.
    ``copied`` collects the names renamed in. Last of what it returns: each name's sha256."""
    plan: list[tuple[str, Path, Path]] = []
    for name in owned:
        src, dest = staging / name, d / name
        if not os.path.lexists(src):
            continue  # a bundle copy of a Do-owned name with none staged refused before
        if not stat.S_ISREG(os.lstat(src).st_mode) or os.path.realpath(src) != str(src):
            raise _NotCopied(f"the builder's {json.dumps(name)} is not a regular file inside "
                             f"its output directory {json.dumps(str(staging))}")
        why = _dest_refusal(d, name)
        if why:
            raise _NotCopied(f"{why}, so the builder's {json.dumps(name)} cannot be copied "
                             "there")
        plan.append((name, src, dest))
    temps: list[Path] = []
    undo: list[_CopiedIn] = []
    made: list[Path] = []
    digests: dict[str, str] = {}
    try:
        for name, src, dest in plan:
            _make_parents(d, dest.parent, made)
            tmp, digests[name] = _new_copy(src, dest.parent)
            temps.append(tmp)
        for (name, _src, dest), tmp in zip(plan, temps):
            backup = None
            if os.path.lexists(dest):
                backup = dest.with_name(f"{_COPY_IN_PREFIX}{os.urandom(6).hex()}")
                os.replace(dest, backup)  # nothing is made under that name if this fails
            undo.append((name, dest, backup))
            os.replace(tmp, dest)
            copied.append(name)
    except BaseException:
        # The temporary copies go FIRST, then the files renamed in, then the directories:
        # a directory copy-in made can only be removed once it is empty.
        for tmp in temps:
            with contextlib.suppress(OSError):
                tmp.unlink()
        _undo_copy_in(undo, copied, made)
        raise
    return undo, made, digests


def _copy_in_left_unsafe(d: Path, before: dict[str, tuple], owned: list[str],
                         copied: list[str]) -> str | None:
    """The bundle read back once copy-in is done: why it must be undone, or ``None`` (#976).
    Copy-in only adds Do's own files, ``patch.diff`` among them, so anything else
    :func:`_audit_bundle` finds, a copied file that resolves elsewhere, or a state other
    than BUILT came from outside it — as does a bundle that cannot be read back."""
    try:
        audit = _audit_bundle(d, before, owned, copied)
        now = state.state(d)
        real_bundle = Path(os.path.realpath(d))
        astray = [n for n in copied if Path(os.path.realpath(d / n)) != real_bundle / n]
    except Exception as exc:  # noqa: BLE001 — unreadable is unsafe
        return f"the bundle could not be read back after copy-in ({json.dumps(repr(exc))})"
    said = []
    if audit.held:
        said.append(f"the bundle held files only Check or sign-off may write: "
                    f"{json.dumps(audit.held)}")
    if audit.planted or audit.direct:
        said.append(f"{json.dumps([*audit.planted, *audit.direct])} had appeared in it")
    if audit.changed:
        said.append(f"{json.dumps(audit.changed)} had changed or gone")
    if astray:
        said.append(f"{json.dumps(astray)} no longer resolved into the bundle")
    if not said and now != state.BUILT:
        said.append(f"the bundle read {now}, not {state.BUILT}")
    return ("once copy-in was done, " + "; ".join(said)) if said else None


def _bring_in(d: Path, staging: Path, before: dict[str, tuple], owned: list[str],
              hold: _Hold, *, refuse_with: str = "", seed: _Seed | None = None) -> bool:
    """After a builder exited 0: take in its Do-owned outputs, or refuse (#976). True once
    they are in; False when it staged no ``patch.diff``: then nothing is copied in, as
    notes or a test alone would sit in a PLANNED bundle with no copy in the next Do's
    output directory, and that Do would refuse over them. ``refuse_with`` (#1029) is a
    reason found outside the bundle — a git redirect — to copy nothing in: what the builder
    planted in the bundle is still taken out first. ``seed`` is what the driver put into
    ``staging`` itself (#1054), which the line on a missing ``patch.diff`` does not count.

    What the builder planted or wrote straight into the bundle is taken back out, and what
    it changed that was there at launch is put back from ``hold`` (#920). Nothing is copied
    in, and Do raises with ONE line naming everything found, while a Check or sign-off file
    is there (it stays, and holds every later Do back), when anything else appeared or
    changed — in this attempt or an earlier one of the same Do (``hold`` carries those) —
    when a plant could not be taken out or was no regular file at ``patch.diff`` / the
    close marker, or when a Do-owned file in the bundle (written straight into it, or there
    from before) has no copy in the output directory to replace it. Otherwise copy-in, then
    the read-back, which takes the copy-in out again. A bundle that cannot be listed fails
    closed: what was there at launch is still read by its name and put back, and Do
    refuses, naming it (#920).

    The record of this Do on disk goes only once all of that is over and the bundle reads as at
    launch, bar what copy-in brought in; else it stays, the bundle is held by it, and Do
    refuses, whatever else it found (#1295, :meth:`_Hold.judged`)."""
    audit, unlisted = _audit_or_known(d, before, owned)
    odd = _odd_past_plan(d, [*audit.planted, *audit.direct])
    removed, stuck = _scrub_planted(d, [*audit.planted, *audit.direct])
    hold.settle(d, before, audit.changed)
    # What a copy from the output directory replaces: a Do-owned name, or the close marker
    # (replaced by the staged patch.diff) — written by the attempt that exited 0. With no
    # such copy staged it fails closed; with no patch.diff staged nothing is copied, so
    # nothing replaces it.
    no_patch = not os.path.lexists(staging / "patch.diff")
    replaced = [n for n in removed if n in audit.direct or n.casefold() in _PAST_PLAN]
    unstaged = [n for n in replaced if no_patch
                or not os.path.lexists(staging / (n if n in audit.direct else "patch.diff"))]
    stale = [n for n in owned if _mine(n) and n not in audit.direct
             and os.path.lexists(d / n) and not os.path.lexists(staging / n)]
    # What an earlier attempt planted was taken out before a retry (#920): no copy replaces
    # it — a close marker included — so it refuses this Do whatever the last attempt staged.
    removed += [n for n in hold.removed if n not in removed]
    if (unlisted is not None or audit.held or hold.removed or hold.restored or hold.lost
            or stuck or odd or unstaged or stale or any(n not in replaced for n in removed)):
        raise _refuse(d, _planted_line(d, "exited", audit.held, removed, stuck, hold, stale,
                                       unlisted)) from unlisted
    if refuse_with:
        raise _refuse(d, f"{refuse_with}. Nothing was copied in; the builder's output stays in "
                         f"{json.dumps(str(staging))}.{hold.judged()}")
    if no_patch:
        try:
            kept = "which is kept" if _builder_left(staging, seed) else (
                "which held nothing of the builder's and is removed")
        except OSError:
            kept = "which is kept"
        none = (f"the builder exited 0 but left no patch.diff in its output directory "
                f"{staging}, {kept}; nothing was copied in")
        stays = hold.judged()
        if stays:
            raise _refuse(d, f"{none}.{stays}")
        print(f"leaves: {d.name} — {none} and the bundle stays {state.PLANNED}.",
              file=sys.stderr)
        return False
    copied: list[str] = []
    try:
        undo, made, digests = _copy_in(d, staging, owned, copied)
    except _NotCopied as exc:
        stays = hold.judged()
        raise _refuse(d, f"{exc}; nothing was copied in" + (
            f".{stays}" if stays else f" and the bundle stays {state.PLANNED}.")) from None
    try:
        unsafe = _copy_in_left_unsafe(d, before, owned, copied)
    except BaseException:
        _undo_copy_in(undo, copied, made)  # stopped before the read-back said it is Do's
        raise
    if unsafe:
        left = _undo_copy_in(undo, copied, made)
        # …and whatever appeared beside it goes too, and what changed is put back (#920) —
        # read by name when the bundle cannot be listed.
        again = _audit_or_known(d, before, owned)[0]
        left += _scrub_planted(d, [*again.planted, *again.direct])[1]
        hold.settle(d, before, again.changed)
        stays = hold.judged()
        undone = ("what copy-in had added, and anything that had appeared, was taken out "
                  "again" if not left else
                  f"{json.dumps(sorted(set(left)))} could NOT be taken out again; move those "
                  "out by hand")
        undone += "".join(f"; {s}" for s in _put_back_said(hold))
        raise _refuse(d, f"{unsafe}; {undone}. The builder's output stays in "
                         f"{json.dumps(str(staging))}.{stays} Move any Check or sign-off file "
                         f"out of {json.dumps(str(d))}, then re-run.")
    try:
        # Before the record goes, so no kill finds neither.
        evidence.accept(d, "patch.diff", digests["patch.diff"])
    except unfinished.Unsettled as exc:
        _undo_copy_in(undo, copied, made)
        raise _refuse(d, f"{exc} The builder's output stays in {json.dumps(str(staging))}."
                         f"{hold.judged(copied)}") from None
    stays = hold.judged(copied)   # what copy-in brought is Do's own; nothing else may differ
    for _name, _dest, backup in undo:
        if backup is not None:
            with contextlib.suppress(OSError):
                backup.unlink()
    if replaced:
        print(f"leaves: {d.name} — the builder also wrote {json.dumps(replaced)} straight "
              "into the bundle; taken out again, and the copies from its output directory "
              "were brought in instead.", file=sys.stderr)
    if stays:   # nothing goes on over a record that stays
        raise _refuse(d, "the builder's output was copied in and read back, and is Do's own, but "
                         f"nothing goes on from it yet.{stays}")
    return True


def _clean_after_builder(d: Path, before: dict[str, tuple], owned: list[str],
                         how: str, hold: _Hold) -> None:
    """After a builder that failed, raised or was stopped (#976): nothing is copied in,
    what it planted is taken out, what it changed is put back (#920), and all it left that
    it must not have is named on ONE line. Never raises an ``Exception``: the caller
    re-raises the builder's own failure."""
    try:
        line = _after_builder_line(d, before, owned, how, hold)
        if line:
            print(f"leaves: {d.name} — {line}", file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001 — the report must not replace what it reports on
        pass


def _after_builder_line(d: Path, before: dict[str, tuple], owned: list[str], how: str,
                        hold: _Hold) -> str | None:
    """:func:`_clean_after_builder`'s clean-up; returns its one line, or ``None`` when the
    builder left nothing to name — in any attempt of this Do (``hold`` carries those). A
    bundle that cannot be listed is read by name (:func:`_audit_known`), so what was there
    at launch is still put back, and the line says the bundle could not be listed. However this
    ends, what is not back by then holds the bundle (#1295, :meth:`_Hold.judged`)."""
    try:
        audit, unlisted = _audit_or_known(d, before, owned)
        removed, stuck = _scrub_planted(d, [*audit.planted, *audit.direct])
        removed += [n for n in hold.removed if n not in removed]  # taken out before a retry
        hold.settle(d, before, audit.changed)
    finally:
        stays = hold.judged()
    if unlisted is not None or audit.held or removed or stuck or hold.restored or hold.lost:
        return _planted_line(d, how, audit.held, removed, stuck, hold, unlisted=unlisted)
    return (f"after the builder {how}, the driver found nothing in the bundle to take out or put "
            f"back.{stays}" if stays else None)


# ----------------------------------------------------------------------------
# The tree the builder edits, and the git files that say where its repository is (#1029, of
# #977). The builder edits the lane worktree or, with no worktree by design, the brief's
# target checkout outside the instance — never the instance root, and never the operator's
# checkout when a worktree was expected and could not be made. A lane's git metadata lives
# under the PRIMARY checkout's `.git` (`worktree._wt_dir`, `worktree.ensure`), outside every
# sandbox, and the driver runs git there next: what tells git where a repository is gets
# checked before Do, recorded before launch, and checked and put back once the builder stops.
# ----------------------------------------------------------------------------
#: Families with a sandbox mechanism the harness configures or reads. Every other one —
#: ``generic``, ``other``, an unknown name — runs with none, and each Do says so once.
_SANDBOX_FAMILIES = frozenset({"claude", "codex", "gemini"})
#: The files of a linked worktree's git dir (``<common>/worktrees/<name>/``) that say where
#: the repository is (``commondir``), where the worktree is (``gitdir``, which ``git worktree
#: prune`` reads) or what git applies there (``config.worktree``).
_GIT_LINK_FILES = ("commondir", "gitdir", "config.worktree")
#: What ``git worktree add`` writes into a new git dir's ``commondir``.
_COMMONDIR = b"../..\n"
#: How much of a git link file is read: git writes a few bytes there, so a larger one is
#: not git's, and is never read whole (a sparse 1 TB ``gitdir`` must not exhaust memory).
_LINK_READ_MAX = 4096
#: How much of a ``config.worktree`` is read, for the same reason: a settings file is larger
#: than a link file, so its cap is too.
_CONFIG_READ_MAX = 1 << 16
#: Why a symbolic link on what git follows to a repository stops Do.
_GIT_LINKED = ("symbolic link(s) on a path git follows to find a repository and its "
               "settings: git never makes one there nor writes a path through one, the driver "
               "checks those paths without following a link, and links there are not "
               "supported. A link you made yourself (a worktree added through a linked "
               "directory): re-create that worktree from its real path with `git worktree "
               "add`; a link the builder made: remove it")
#: Why the check once a builder stops goes no further than a directory that no longer stands
#: as it did when the builder launched (#1089).
_GIT_MOVED = ("each no longer the directory that stood there when the builder launched "
              "(another directory or a symbolic link stands there now, or nothing does, or it "
              "cannot be read), so nothing was put back, removed or run through it, and what "
              "lies beyond it was left as it is. Look at what stands there (a link: where "
              "it leads, and what is there), take it out — a link itself, never what it leads "
              "to — and put back what stood there at launch; for the lane worktree, `git "
              "worktree prune` from the main checkout once nothing stands at its path does "
              "too, and the next Do makes the lane again")
#: A git config section header, alone on its line but for a comment: ``[name]`` or
#: ``[name "subsection"]``. Git also takes a setting after the header on the same line; such
#: a line matches nothing here, so a file holding one is never read past
#: (:func:`_config_lines`).
_CONFIG_HEADER = re.compile(
    rb'\[(?P<name>[A-Za-z0-9.-]+)(?P<sub>[ \t]+"(?:[^"\\]|\\.)*")?\][ \t]*(?:[;#].*)?')
#: A git config setting line: a key, then ``= value`` or nothing (a boolean true).
_CONFIG_KEY = re.compile(rb"(?P<key>[A-Za-z][A-Za-z0-9-]*)[ \t]*(?:=(?P<value>.*))?")
#: The settings ``git sparse-checkout`` writes into a ``config.worktree``.
_SPARSE_KEYS = frozenset({(b"core", b"sparsecheckout"), (b"core", b"sparsecheckoutcone"),
                          (b"index", b"sparse")})
#: A value git reads as boolean true.
_CONFIG_TRUE = re.compile(rb"[ \t]*(?:true|yes|on|1)[ \t]*(?:[;#].*)?", re.IGNORECASE)
#: A config value git reads exactly as written, but for the blanks around it: no quote,
#: backslash or comment character in it. Any other value is never taken apart here.
_CONFIG_PLAIN = re.compile(rb'[ \t]*(?P<value>[^ \t"\\;#](?:[^"\\;#]*[^ \t"\\;#])?)[ \t]*')


def _plain(p: Path) -> list[Path]:
    """``p`` absolute with no ``.`` or ``..`` left in it, in both its spellings: as written
    with them taken out, and as the kernel reads it (its real path). They differ when a link
    comes before a ``..``, and both are kept. ``Path.is_relative_to`` is lexical, so a path
    is never compared with its ``..`` still in it (``root/../bundles`` is not in ``root``)."""
    return [Path(s) for s in dict.fromkeys((os.path.abspath(p), os.path.realpath(p)))]


def _inside(p: Path, parent: Path) -> bool:
    """True if ``p`` is ``parent`` or lies under it, in either spelling of either path."""
    return any(a == b or a.is_relative_to(b) for a in _plain(p) for b in _plain(parent))


def _fenced(d: Path, cfg: Config) -> list[tuple[str, Path]]:
    """What the tree a builder edits may not hold, each with its name for a refusal line: the
    instance root, the bundle root wherever it is configured, this bundle, and the Do output
    base, which holds every Do's output directory (another lane's copy-in reads it)."""
    return [("instance root", Path(cfg.root)), ("bundle root", Path(cfg.bundle_root)),
            ("bundle", d), ("Do output directories", _output_base(cfg))]


def _lane_expected(d: Path, cfg: Config) -> bool:
    """Whether Do is to run in a lane worktree: isolation is on and the target is a
    worktree-capable git checkout (``worktree._target``, which runs no git)."""
    return bool(cfg.worktree) and worktree._target(d, cfg) is not None


def _in_place_target(d: Path, cfg: Config, target: Path) -> Path:
    """``target`` as the tree a builder edits in place, with no worktree by design — or
    :class:`DoRefused`: it must be an existing directory, git checkout or not, that neither
    lies inside nor holds what :func:`_fenced` names."""
    if not target.is_dir():
        raise _refuse(d, f"the brief's target checkout {json.dumps(str(target))} is no "
                         "directory here, so the builder has no tree to edit outside the "
                         "instance; it was not started. Clone the target there (or map it in "
                         "[publisher.checkouts]), or fix the brief's `Repo + branch target`, "
                         "then re-run.")
    for label, protected in _fenced(d, cfg):
        if _inside(target, protected) or _inside(protected, target):
            where = "lies inside" if _inside(target, protected) else "holds"
            raise _refuse(d, f"the brief's target checkout {json.dumps(str(target))} {where} "
                             f"the {label} {json.dumps(str(protected))}, and with no worktree "
                             "the builder edits that checkout in place; it was not started. "
                             "Clone the target outside the instance (or map it in "
                             "[publisher.checkouts]), then re-run.")
    return target


def _link_state(p: Path, cap: int = _LINK_READ_MAX,
                at: int | None = None) -> bytes | str | None:
    """What ``p`` reads as: its bytes, ``None`` when absent, or ``"?"`` when it is no regular
    file (git follows a link; nothing git writes there is one), is larger than ``cap``, or
    cannot be read — read no further than ``cap`` (:data:`_LINK_READ_MAX`;
    :data:`_CONFIG_READ_MAX` for a ``config.worktree``), never through a link, and never
    waiting on a FIFO. ``at``: the directory ``p`` is in, held open (:func:`_open_dir`); the
    file is read there. The one reader the lane's own checks use too
    (``worktree._small_file``, #1052). Never raises."""
    return worktree._small_file(p, cap, at)


def _read_max(name: str) -> int:
    """The read cap of the git file ``name`` (:func:`_link_state`)."""
    return _CONFIG_READ_MAX if name == "config.worktree" else _LINK_READ_MAX


def _lstat_id(p: Path, *, ctime: bool = False, strict: bool = False,
              at: int | None = None) -> tuple | None:
    """Which file ``p`` is and how it stood (device, inode, type, size, mtime), read without
    following a link; ``None`` when it cannot be read. What a ``"?"`` from :func:`_link_state`
    is compared by: its content is never read. ``ctime``: its status-change time too (#1038),
    which no unprivileged process can set back, so a rewrite that restores the size and the
    mtime is still seen. ``strict``: the ``OSError`` is raised instead of ``None``, for a
    caller that must tell a file that is not there from one it cannot read (#1038). ``at``: the
    directory ``p`` is in, held open (:func:`_open_dir`); its name is looked up there."""
    try:
        st = os.lstat(p) if at is None else os.lstat(p.name, dir_fd=at)
    except OSError:
        if strict:
            raise
        return None
    found = (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns)
    return (*found, st.st_ctime_ns) if ctime else found


def _steps(p: Path) -> list[Path]:
    """Each step of the way to ``p`` as it is spelled, from the top down: every directory above
    it and ``p`` itself."""
    return [*reversed(p.parents), p]


def _dir_id(p: Path) -> tuple | None:
    """What stands at ``p`` as the kernel finds it on its way through (#1089): its device,
    inode and type, read by ``lstat`` — the steps above it followed, ``p`` itself not — and,
    for a symbolic link, what it holds and the file it leads to. Not :func:`_lstat_id`: a
    directory's size and mtime change whenever a file is made in it. None when nothing can be
    read there. Never raises."""
    try:
        st = os.lstat(p)
        if not stat.S_ISLNK(st.st_mode):
            return (st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode))
        to = os.stat(p)
        return (st.st_dev, st.st_ino, stat.S_IFLNK, os.readlink(p),
                to.st_dev, to.st_ino, stat.S_IFMT(to.st_mode))
    except Exception:  # noqa: BLE001 — never raises: what cannot be read is never the same
        return None


class _OpenDir(NamedTuple):
    """What stood at ``path`` when it was opened (:func:`_open_dir`)."""
    path: Path
    fd: int | None     # leads to that very directory, whatever stands at ``path`` by now; None
    #                  # for what is no directory, and on a host that opens none (Windows)
    now: tuple | None  # its device, inode and type; None for nothing there


@contextlib.contextmanager
def _open_dir(p: Path, at: int | None = None, *, follow: bool = False):
    """Directory ``p``, held open as an :class:`_OpenDir` (#1129). Git may delete a directory
    and make another of the same name at any moment, so what is asked of a path twice may be
    answered by two of them; what is listed, read and written through one descriptor lies in
    one, and while it is open no other directory is given its inode. ``at``: the directory
    ``p`` is in, held open likewise, where its name is looked up. A link at ``p`` is gone
    through only when ``follow``, and is what stands there otherwise. What cannot be told
    raises ``OSError``."""
    name, where = (p, {}) if at is None else (p.name, {"dir_fd": at})
    fd = now = None
    try:
        with contextlib.suppress(FileNotFoundError):  # nothing there, or no longer
            st = os.stat(name, follow_symlinks=follow, **where)
            if stat.S_ISDIR(st.st_mode) and os.supports_dir_fd:
                # `O_PATH`, where there is one: it takes no more permission than a path does.
                fd = os.open(name, getattr(os, "O_PATH", os.O_RDONLY)
                             | getattr(os, "O_DIRECTORY", 0)
                             | (0 if follow else getattr(os, "O_NOFOLLOW", 0)), **where)
                st = os.fstat(fd)
            now = (st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode))
        yield _OpenDir(p, fd, now)
    finally:
        if fd is not None:
            os.close(fd)


def _plantable(p: Path) -> bool:
    """Whether a builder could have made the link ``p``: the directory it is in is this
    user's, or writable by it. A link in a directory that is neither (macOS's ``/var`` and
    ``/tmp`` in a root-owned ``/``) was made by whoever owns that directory, never by a
    builder running as this user, so it is followed, not reported. Where that cannot be told
    — the directory cannot be read, or the host has no POSIX owner to compare with (Windows
    has no ``os.geteuid``) — every link counts as one a builder could have made, so it is
    reported, never followed. Never raises."""
    geteuid = getattr(os, "geteuid", None)
    try:
        st = os.lstat(p.parent)
        return geteuid is None or st.st_uid == geteuid() or os.access(p.parent, os.W_OK)
    except Exception:  # noqa: BLE001 — unknowable: reported, never followed
        return True


def _is_link(p: Path, links: list[Path], at: int | None = None) -> bool:
    """True when ``p`` is a symbolic link a builder could have made (added to ``links``).
    ``at``: the directory ``p`` is in, held open (:func:`_open_dir`); it is looked up there."""
    there = None if at is None else _lstat_id(p, at=at)
    link = os.path.islink(p) if at is None else there is not None and stat.S_ISLNK(there[2])
    if link and _plantable(p):
        links.append(p)
        return True
    return False


def _walk(base: Path, text: bytes | str | None, links: list[Path]) -> Path | None:
    """Where the path in a git link file's ``text`` leads, read as git reads it (trailing
    CR/LF dropped, relative to ``base``) and worked out one component at a time WITHOUT
    following a link a builder could have made (:func:`_plantable`). None when ``text`` is
    no path, or when such a component is a link: that one is added to ``links``."""
    if not isinstance(text, bytes):
        return None
    try:
        parts = Path(os.fsdecode(text.rstrip(b"\r\n"))).parts
    except Exception:  # noqa: BLE001 — not a path
        return None
    if not parts:
        return None
    here = base
    for part in parts:
        here = here.parent if part == ".." else here / part
        if _is_link(here, links):
            return None
    return here


def _worktree_entries(common: Path, at: int | None = None) -> list[os.DirEntry]:
    """The entries of ``<common>/worktrees``, by name; none when it is absent or a link.
    Raises ``OSError`` when it is there but cannot be listed: every check decides on this
    listing, so what it cannot see is never read as "nothing there". ``at``: that directory,
    held open (:func:`_open_dir`); it is what is listed, and only an entry's ``name`` says
    where it is."""
    wts, listing = common / "worktrees", None
    if at is None and os.path.islink(wts):
        return []
    try:
        if at is not None:  # an `O_PATH` descriptor lists nothing: opened to be read, from it
            listing = os.open(".", os.O_RDONLY, dir_fd=at)
        with os.scandir(wts if listing is None else listing) as entries:
            return sorted(entries, key=lambda e: e.name)
    except FileNotFoundError:
        return []
    finally:
        if listing is not None:
            os.close(listing)


def _git_symlinks(common: Path, entries: list[os.DirEntry],
                  at: int | None = None) -> list[Path]:
    """The links a builder could have made on what git follows from ``common`` to a
    repository and its settings, found without following one: the common dir's ``commondir``,
    ``worktrees/`` and each of its ``entries``, and what lies beyond one
    (:func:`_entry_symlinks`). ``at``: ``common``, held open (:func:`_open_dir`). An error is
    raised, never taken for "no link there": a scan that stopped part-way would otherwise pass
    as a full one."""
    links: list[Path] = []
    for p in (common / "commondir", common / "worktrees"):
        _is_link(p, links, at)
    _walk(common, _link_state(common / "commondir", at=at), links)
    for p in (Path(e.path) for e in entries):
        if not _is_link(p, links) and os.path.isdir(p):
            _entry_symlinks(p, links)
    return list(dict.fromkeys(links))


def _entry_symlinks(p: Path, links: list[Path], at: int | None = None) -> None:
    """:func:`_git_symlinks` for one git dir ``p`` in ``worktrees/``, itself no link, held open
    as ``at`` when that is given: its :data:`_GIT_LINK_FILES`, the paths its ``commondir`` and
    ``gitdir`` name, and the one the ``.git`` file there names back."""
    for name in _GIT_LINK_FILES:
        _is_link(p / name, links, at)
    _walk(p, _link_state(p / "commondir", at=at), links)
    dotgit = _walk(p, _link_state(p / "gitdir", at=at), links)
    body = _link_state(dotgit) if dotgit is not None else None
    if isinstance(body, bytes) and body.startswith(b"gitdir: "):
        _walk(dotgit.parent, body[8:], links)


def _static_common(primary: Path, links: list[Path]) -> tuple[Path | None, Path | None]:
    """The common git dir of checkout ``primary`` and the checkout's own, worked out from the
    files alone — no git is run, since git follows exactly what this is checking. ``.git`` a
    directory: that one is both; a ``gitdir:`` file: it names the checkout's own, whose
    ``commondir`` names the common one, or which is that itself when it has none. None for one
    it cannot tell; a link a builder could have made on the way goes into ``links``."""
    dotgit = Path(primary) / ".git"
    if _is_link(dotgit, links):
        return None, None
    try:
        mode = os.lstat(dotgit).st_mode
    except OSError:
        return None, None
    if stat.S_ISDIR(mode):
        return dotgit, dotgit
    body = _link_state(dotgit)
    if not (isinstance(body, bytes) and body.startswith(b"gitdir: ")):
        return None, None
    own = _walk(dotgit.parent, body[8:], links)
    if own is None:
        return None, None
    pointed = _link_state(own / "commondir")
    return (own if pointed is None else _walk(own, pointed, links)), own


def _same(a: Path | None, b: Path | None) -> bool:
    """Whether ``a`` and ``b`` both exist and are the same file or directory. Never raises."""
    if a is None or b is None:
        return False
    try:
        return os.path.samefile(a, b)
    except (OSError, ValueError):
        return False


def _backlink(entry: Path, gitdir: bytes | str | None) -> str:
    """How the ``gitdir`` of linked worktree git dir ``entry`` stands, given what
    :func:`_link_state` read there — where ``git worktree list`` / ``prune`` / ``remove`` look
    for that worktree:

    * ``"back"`` — it names a ``.git`` file that names ``entry`` back: git's own state;
    * ``"gone"`` — it is missing, or names nothing that exists: the worktree is deleted
      (``git worktree remove`` deletes the tree before its git dir; ``git worktree prune``
      drops such a git dir), or ``git worktree add`` has written ``gitdir`` and not yet the
      tree's ``.git``;
    * ``"astray"`` — anything else: no small regular file, a link a builder could have made
      on the way (:func:`_walk`), or an existing file or directory that does not name
      ``entry`` back. Git never leaves one."""
    if gitdir is None:
        return "gone"
    dotgit = _walk(entry, gitdir, [])
    if dotgit is None:
        return "astray"
    if not os.path.lexists(dotgit):
        return "gone"
    body = _link_state(dotgit)
    back = (_walk(dotgit.parent, body[8:], [])
            if isinstance(body, bytes) and body.startswith(b"gitdir: ") else None)
    return "back" if _same(back, entry) else "astray"


def _lane_git(wt: Path, common: Path, links: list[Path]) -> tuple[bool, Path | None]:
    """The lane worktree ``wt``'s own git dir: ``(False, <dir>)`` when its ``.git`` file names
    a git dir in ``<common>/worktrees`` whose ``gitdir`` names that same ``.git`` back, each
    read without following a link a builder could have made (:func:`_walk`; one found goes
    into ``links``). ``(False, None)`` for a lane not made yet, or an empty one:
    ``worktree.ensure`` makes it. ``(True, None)`` — astray — when the ``.git`` would send git
    anywhere else, or when the lane holds files but no ``.git``, which ``worktree.ensure`` can
    neither reset nor make again."""
    dotgit = wt / ".git"
    if not os.path.lexists(dotgit):
        try:
            with os.scandir(wt) as entries:
                return next(entries, None) is not None, None
        except FileNotFoundError:
            return False, None
        except OSError:
            return True, None
    body = _link_state(dotgit)
    entry = (_walk(wt, body[8:], links)
             if isinstance(body, bytes) and body.startswith(b"gitdir: ") else None)
    back = _walk(entry, _link_state(entry / "gitdir"), links) if entry is not None else None
    if _same(entry.parent if entry is not None else None, common / "worktrees") \
            and _same(back, dotgit):
        return False, entry
    return True, None


def _config_lines(cw: bytes | str | None) -> list[tuple[bytes, bytes | None, bytes,
                                                         bytes | None]] | None:
    """The lines of git config file ``cw`` that set something, each stripped and read with
    the section it is in, as ``(section, key, line, value)``: ``key`` is None for a header
    line; ``section`` and ``key`` are lowercased, a subsection kept with its section
    (``remote "origin"``); ``value`` is None for a key with no ``=``. Comments and blank lines
    are left out; nothing is read for a file that is absent. None when ``cw`` is no bytes or
    holds a line this does not know — a header with more after it, a value continued on the
    next line, a setting before any header, anything that is no header, setting or comment
    — so nothing a file sets is ever read past."""
    if cw is None:
        return []
    if not isinstance(cw, bytes):
        return None
    out: list[tuple[bytes, bytes | None, bytes, bytes | None]] = []
    section = None
    for raw in cw.split(b"\n"):
        line = raw.removesuffix(b"\r").strip()
        if not line or line[:1] in (b"#", b";"):
            continue
        if line.endswith(b"\\"):
            return None
        if line[:1] == b"[":
            if (m := _CONFIG_HEADER.fullmatch(line)) is None:
                return None
            section = m["name"].lower() + (b" " + m["sub"].strip() if m["sub"] else b"")
            out.append((section, None, line, None))
        elif section is not None and (m := _CONFIG_KEY.fullmatch(line)) is not None:
            out.append((section, m["key"].lower(), line, m["value"]))
        else:
            return None
    return out


def _settings(cw: bytes | str | None, *, git_copy: bool = False) -> tuple[bytes, ...] | None:
    """What git config file ``cw`` sets beyond sparse checkout's own keys
    (:data:`_SPARSE_KEYS`): its header and setting lines in order, with those keys and every
    header left with no setting under it taken out, so two files that differ only there read
    the same. ``git_copy``: as ``git worktree add`` copies the ``config.worktree`` of the
    checkout it runs in into a new worktree's git dir — ``core.worktree``, and a ``core.bare``
    that is true, taken out. ``()`` for an absent file; None when :func:`_config_lines`
    cannot read it."""
    lines = _config_lines(cw)
    if lines is None:
        return None
    kept: list[tuple[bool, bytes]] = []
    for section, key, line, value in lines:
        if key is not None and ((section, key) in _SPARSE_KEYS or (
                git_copy and section == b"core"
                and (key == b"worktree"
                     or (key == b"bare" and (value is None or _CONFIG_TRUE.fullmatch(value)))))):
            continue
        kept.append((key is None, line))
    return tuple(line for i, (header, line) in enumerate(kept)
                 if not (header and (i + 1 == len(kept) or kept[i + 1][0])))


def _inert(now: bytes | str | None, was: bytes | str | None,
           copies: tuple[bytes, ...]) -> bool:
    """Whether a ``config.worktree`` that reads ``now`` where it read ``was`` at launch adds no
    setting git itself would not have put there (:func:`_settings`, sparse checkout's own keys
    free to change): none at all, the same ones as at launch, or — for a git dir ``git
    worktree add`` may have filled — those of one of ``copies`` as git copies it. ``copies``
    are the ``config.worktree`` files of the worktrees ``git worktree add`` may run in, as
    each read at launch, never as read after the builder ran: a builder could write the same
    setting into two files."""
    have = _settings(now)
    return have is not None and (have == () or have == _settings(was) or any(
        have == _settings(c, git_copy=True) for c in copies))


def _moves_work_tree(cw: bytes | str | None, git_dir: Path, tree: Path) -> bool:
    """Whether a ``config.worktree`` of git dir ``git_dir`` that reads ``cw``
    (:func:`_link_state`) can send git's work tree anywhere but ``tree``: it holds a
    ``core.worktree`` that does not lead to ``tree`` itself — read as git reads it, relative
    to ``git_dir``, without following a link a builder could have made (:func:`_walk`) — or one
    whose value is not plain (:data:`_CONFIG_PLAIN`), or it cannot be read as plain settings at
    all (:func:`_config_lines`). What cannot be read is never taken for "no work tree set"."""
    lines = _config_lines(cw)
    if lines is None:
        return True
    for section, key, _line, value in lines:
        if (section, key) == (b"core", b"worktree"):
            plain = _CONFIG_PLAIN.fullmatch(value) if value is not None else None
            if plain is None or not _same(_walk(git_dir, plain["value"], []), tree):
                return True
    return False


def _commondir_ok(entry: Path, commondir: bytes | str | None, common: Path, *,
                  missing_ok: bool) -> bool:
    """Whether git dir ``entry``'s ``commondir``, read as ``commondir``, leads git to
    ``common``: what ``git worktree add`` writes (:data:`_COMMONDIR`), or another spelling of
    that same directory (an absolute path) reached without a link a builder could have made
    (:func:`_walk`). A missing one passes when ``missing_ok``: another ``git worktree add`` or
    ``remove`` under way."""
    if commondir is None:
        return missing_ok
    return commondir == _COMMONDIR or _same(_walk(entry, commondir, []), common)


def _read_entries(common: Path, entries: list[os.DirEntry], lane: Path | None,
                  lane_wt: Path | None) -> tuple[
        dict[Path, bytes | str | None], dict[Path, tuple | None], list[Path]]:
    """Every git dir under ``<common>/worktrees`` (its listed ``entries``), read once by the
    same rule for the hold before Do and the record at launch: what each
    :data:`_GIT_LINK_FILES` file reads as (:func:`_link_state`; ``"?"`` for an entry that is no
    directory, where git reads no file), the :func:`_lstat_id` of each file read as ``"?"``,
    and the files that are not git's — a ``commondir`` that does not lead to ``common``
    (:func:`_commondir_ok`), or a ``gitdir`` that is astray (:func:`_backlink`). A missing
    ``commondir`` passes, except in ``lane``: the git dir of the lane worktree ``lane_wt``
    whose git the driver runs next, which with none git reads as a repository itself, its own
    config and hooks included, and whose ``config.worktree`` must send git's work tree
    nowhere but ``lane_wt`` (:func:`_moves_work_tree`). A ``gitdir`` naming nothing that
    exists passes too: git's own state for a deleted worktree, which ``git worktree prune``
    clears."""
    seen: dict[Path, bytes | str | None] = {}
    ids: dict[Path, tuple | None] = {}
    found: list[Path] = []
    for entry in entries:
        p = Path(entry.path)
        if not entry.is_dir(follow_symlinks=False):
            seen[p] = "?"  # a link there is reported by `_git_symlinks`
            continue
        for name in _GIT_LINK_FILES:
            seen[p / name] = now = _link_state(p / name, _read_max(name))
            if now == "?":
                ids[p / name] = _lstat_id(p / name)
        mine = _same(p, lane)
        if not _commondir_ok(p, seen[p / "commondir"], common, missing_ok=not mine):
            found.append(p / "commondir")
        if _backlink(p, seen[p / "gitdir"]) == "astray":
            found.append(p / "gitdir")
        if mine and lane_wt is not None \
                and _moves_work_tree(seen[p / "config.worktree"], p, Path(lane_wt)):
            found.append(p / "config.worktree")
    return seen, ids, found


def _unlistable(d: Path, common: Path, exc: OSError, when: str) -> DoRefused:
    return _refuse(d, f"{json.dumps(str(common / 'worktrees'))} cannot be listed "
                      f"({json.dumps(str(exc))}), so the files there that say where each "
                      "worktree's repository is could not be checked; the builder was not "
                      f"started{when}. Make it readable, then re-run.")


def _not_git_line(found: list[Path], when: str) -> str:
    return (f"{json.dumps([str(p) for p in dict.fromkeys(found)])} would point git at another "
            "repository's config and hooks or at another work tree, or is no file git wrote. "
            f"The builder was not started{when}. To fix each: a `commondir` under "
            "`worktrees/` — write `../..` into it, what `git worktree add` writes; a "
            "`commondir` in the repository's own git dir — delete it, git never writes one "
            "there; a `gitdir` — run `git worktree repair <that worktree>` from the main "
            "checkout, or `git worktree prune` if that worktree is gone; the main checkout's "
            "`config.worktree` (in the repository's own git dir) — take out a `core.worktree` "
            "that names another directory (`git config --file <it> --unset-all "
            "core.worktree`), and write plainly one that cannot be read as plain settings (a "
            "setting on a header's line, a value continued on the next line, over 64 KiB); the "
            "lane worktree's `.git` or `config.worktree` — remove the lane with `git worktree "
            "remove --force <lane>` (or, if git no longer knows it, delete it and run `git "
            "worktree prune`), and the next Do makes it again; a `.git` that cannot be read — "
            "make it readable. Then re-run.")


class _GitLinks(NamedTuple):
    """The git links recorded before a builder starts (:func:`_scan_git`)."""
    common: Path                              # the common dir
    seen: dict[Path, bytes | str | None]      # what each recorded path read as then
    #                                         # (:func:`_link_state`; ``"?"`` for a
    #                                         # ``worktrees/`` entry that was no directory)
    gitfile: Path | None = None               # the lane worktree's own ``.git`` file
    ids: dict[Path, tuple | None] | None = None  # each ``"?"`` file's :func:`_lstat_id`
    lane: Path | None = None                  # the git dir that ``.git`` names back
    dirs: dict[Path, tuple | None] | None = None  # each step of the way to the common dir,
    #                                         # its ``worktrees/`` and each entry there, the
    #                                         # lane worktree, its git dir and ``target``: its
    #                                         # :func:`_dir_id` at launch. Where the driver's
    #                                         # git goes, it must still be so (:func:`_moved`);
    #                                         # any other entry, or a ``worktrees/`` with none
    #                                         # of those in it, is written into only while so
    target: Path | None = None                # the target checkout's own git dir, when it is a
    #                                         # linked worktree itself: the driver's git goes
    #                                         # through it as through ``lane``, and through no
    #                                         # other entry of ``worktrees/`` (#1129)
    kept: contextlib.ExitStack | None = None  # holds the directories recorded open, until it is
    #                                         # closed or dropped with this record (#1129)
    let_go: bool = False                      # too few descriptors to hold them open: git may
    #                                         # have given an entry's inode to the next one


def _scan_git(d: Path, target: Path, lane_wt: Path | None, *, made: bool, when: str,
              kept: contextlib.ExitStack | None = None) -> _GitLinks | None:
    """Read what tells git where the target checkout's repository is, by ONE rule for the
    hold before Do and the record at launch, and return it — or :class:`DoRefused`. ``None``
    for a target that is no git checkout. Runs no git: git follows exactly what this checks.

    It refuses on a link a builder could have made on a path git follows
    (:func:`_git_symlinks`), a ``commondir`` in the repository's own git dir (git never writes
    one there), a git dir under ``worktrees/`` that is not git's — every one, whosever it is
    (:func:`_read_entries`) —, a main checkout's ``config.worktree`` that can send the target
    checkout's work tree elsewhere (:func:`_moves_work_tree`), a ``worktrees/`` that cannot be
    listed (never read as empty), a ``.git`` it cannot follow, and a check that cannot finish
    (never taken for a pass). ``lane_wt``, when given, is the lane worktree whose git the
    driver runs next, checked as well: its ``.git`` must lead to its own git dir and back
    (:func:`_lane_git`), and that git dir needs its ``commondir`` and a ``config.worktree``
    that sends its work tree nowhere else. ``made``: this is the record at launch
    (:func:`_git_links`): ``worktree.ensure`` made that lane, so it must have its ``.git``,
    and what stands at each step of the way to every directory the check once the builder
    stops reads, writes or runs git in is recorded too (:attr:`_GitLinks.dirs`), never
    refused on (#1089), with which of them is the target checkout's own git dir
    (:attr:`_GitLinks.target`, #1129); ``kept`` is then what holds them open. ``when`` ends the
    "was not started" of a refusal line."""
    if not os.path.lexists(target / ".git"):
        return None  # no git checkout (or no checkout): no git metadata, and no lane git
    links: list[Path] = []
    found: list[Path] = []
    entries: list[os.DirEntry] = []
    gitfile = lane = common = own = None
    let_go = False
    dirs: dict[Path, tuple | None] | None = None
    try:
        common, own = _static_common(target, links)
        if common is not None:
            try:
                entries = _worktree_entries(common)
            except OSError as exc:
                raise _unlistable(d, common, exc, when) from exc
            links += _git_symlinks(common, entries)
            if os.path.lexists(common / "commondir"):
                found.append(common / "commondir")
            if lane_wt is not None:
                # The lane `worktree.ensure` resets next: its `.git` names the git dir whose
                # config that reset reads.
                gitfile = Path(lane_wt) / ".git"
                astray, lane = _lane_git(Path(lane_wt), common, links)
                if astray or (made and lane is None):
                    found.append(gitfile)
            if made:
                # Which directory each is, asked before anything in it is read: of one that git
                # replaces meanwhile (#1129), what is read below is then never taken for what
                # was read in the directory that stands there once the builder stops.
                wts, listed, dirs = common / "worktrees", [Path(e.path) for e in entries], {}
                if kept is not None and hasattr(os, "O_PATH"):
                    # Linux: ext4, for one, gives the inode of a directory git deletes to the one
                    # it makes next, which would then pass for it. An open one's goes to none, so
                    # each is held open. With no descriptor left, or elsewhere, its identity
                    # alone has to tell them apart. So too once they go past half of what this
                    # process may open: the builder's launch and the check after it need some,
                    # and so do other lanes. A new descriptor has the lowest free number, so
                    # that number counts what all of them have open.
                    import resource  # POSIX only, as `O_PATH` is

                    most = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
                    try:
                        for p in (common, wts, *listed, *([lane_wt] if lane_wt else ())):
                            held = kept.enter_context(_open_dir(Path(p)))
                            if held.fd is not None:
                                dirs[held.path] = held.now
                                if most != resource.RLIM_INFINITY and held.fd > most // 2:
                                    raise OSError(errno.EMFILE, "too few descriptors left")
                    except OSError:
                        kept.close()
                        let_go = True
                # `worktrees/` is recorded only if it is there: one made since is new (`_moved`).
                for at in (common, wts if os.path.lexists(wts) else None, *listed, lane_wt,
                           lane, own):
                    for step in _steps(Path(at)) if at is not None else ():
                        if step not in dirs:
                            dirs[step] = _dir_id(step)
            seen, ids, bad = _read_entries(common, entries, lane, lane_wt)
            found += bad
            # The main checkout's own settings: git reads them in the target checkout, and
            # `git worktree add` run there copies them into the git dir it adds.
            main = common / "config.worktree"
            seen[main] = _link_state(main, _CONFIG_READ_MAX)
            if seen[main] == "?":
                ids[main] = _lstat_id(main)
            if _moves_work_tree(seen[main], common, target):
                found.append(main)
            if gitfile is not None:
                seen[gitfile] = _link_state(gitfile)
    except DoRefused:
        raise
    except Exception as exc:  # noqa: BLE001 — a check that cannot finish refuses
        raise _refuse(d, f"the git files of {json.dumps(str(target))} that say where each "
                         "worktree's repository is could not all be checked "
                         f"({json.dumps(repr(exc))}); the builder was not started{when}. Fix "
                         "what the error names, then re-run.") from exc
    if links:
        raise _refuse(d, f"{json.dumps([str(p) for p in dict.fromkeys(links)])}: "
                         f"{_GIT_LINKED}; then re-run. The builder was not started{when}.")
    if common is None or found:  # no common dir worked out, with no link to blame: the .git
        raise _refuse(d, _not_git_line(found or [target / ".git"], when))
    return _GitLinks(common, seen, gitfile, ids, lane, dirs, own if own != common else None,
                     let_go=let_go)


def _git_hold_before_do(d: Path, cfg: Config, target: Path, *, lane: bool) -> None:
    """Refuse to start Do — before ``worktree.ensure`` runs the first git command — while the
    target's git metadata holds what would point the driver's own git elsewhere, or what git
    never leaves there (:func:`_scan_git`). What the check after a builder could not put back
    holds every later Do here until it is moved out.

    :func:`do_build` makes it before Do writes anything, with ``lane`` False: the lane's own
    state is left out then, since whoever holds the lane lock may be part-way through making
    or removing it. :func:`_do_build_command` makes it again with ``lane`` True once that lock
    is held, right before ``worktree.ensure``: the lane is checked then, and what the first
    check read may have gone stale while Do waited for the lock."""
    _scan_git(d, target, worktree._wt_dir(target) if lane and cfg.worktree else None,
              made=False, when=" and the driver ran no git")


def _git_links(d: Path, wt: Path | None, target: Path) -> _GitLinks | None:
    """Record, just before the builder starts and after the last git the driver runs before
    launch, what tells git where the edited tree's repository is — by the hold's own rule
    (:func:`_scan_git`), with the lane ``worktree.ensure`` made — for the check once the
    builder stops (:func:`_git_redirects`). ``None`` for a target that is no git checkout.
    The record holds directories open (:attr:`_GitLinks.kept`): the caller closes that once the
    last check is done."""
    with contextlib.ExitStack() as kept:  # let go of here unless there is a record to keep it
        links = _scan_git(d, target, wt, made=True, when="", kept=kept)
        return links and links._replace(kept=kept.pop_all())


def _moved(links: _GitLinks, p: Path) -> Path | None:
    """The first step of the way to directory ``p`` (:func:`_steps`) that no longer stands as
    it did when the builder launched (#1089), or None when each still does. A step recorded
    then (:attr:`_GitLinks.dirs`) must be the same file now (:func:`_dir_id`), so a link on
    the way that was there then is gone through as then; one made since (a new
    ``worktrees/``, or a new git dir there) must be a directory itself, never a link.
    Another directory, a link where a directory was or the reverse, nothing, or a step that
    cannot be read is that step — and with nothing recorded, ``p`` itself. Never raises.

    This refuses copy-in for a directory the driver's own git goes through. Another worktree's
    git dir may no longer stand so because its owner's git made it anew: that one is judged by
    what it holds, and is only never written into (:func:`_git_redirects`, #1129)."""
    dirs = links.dirs
    if dirs is None:
        return p
    for step in _steps(p):
        now = _dir_id(step)
        if (step in dirs and (dirs[step] is None or now != dirs[step])) \
                or (step not in dirs and (now is None or now[2] != stat.S_IFDIR)):
            return step
    return None


def _name_moved(links: _GitLinks, p: Path, moved: list[Path]) -> bool:
    """Whether directory ``p`` is, or lies beyond, one that no longer stands as it did when
    the builder launched (:func:`_moved`); that one goes into ``moved``, once. The test the
    check after the builder applies to each directory the driver's own git goes through,
    before it reads, writes or runs git there (#1089)."""
    step = _moved(links, p)
    if step is not None and step not in moved:
        moved.append(step)
    return step is not None


def _put_back(p: Path, want: bytes | None) -> bool:
    """Make ``p`` read ``want`` again, or be gone when it is ``None``, whatever is there now
    (a file, a link, a directory); True when done. Never raises. A file goes in by one
    rename over what is there, so git never finds the path missing in between."""
    tmp = p.with_name(f"{_COPY_IN_PREFIX}{os.urandom(6).hex()}")
    try:
        if want is not None:
            with open(tmp, "xb") as out:
                out.write(want)
        if (want is None and os.path.lexists(p)) or (os.path.isdir(p)
                                                     and not os.path.islink(p)):
            aside = p.with_name(f"{_REMOVING_PREFIX}{os.urandom(8).hex()}")
            os.rename(p, aside)
            with contextlib.suppress(Exception):
                if aside.is_dir() and not aside.is_symlink():
                    shutil.rmtree(aside)
                else:
                    aside.unlink()
        if want is not None:
            os.replace(tmp, p)
        return True
    except Exception:  # noqa: BLE001 — never raises
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False


def _put_back_in(at: int, name: str, want: bytes | None) -> bool:
    """:func:`_put_back` for file ``name`` in the directory held open as ``at``
    (:func:`_open_dir`): written into that very directory, or — once git has deleted it —
    nowhere, never into one made since at the same path (#1129). Never raises."""
    tmp = f"{_COPY_IN_PREFIX}{os.urandom(6).hex()}"
    try:
        if want is not None:
            with open(tmp, "xb", opener=lambda f, flags: os.open(f, flags, 0o666,
                                                                 dir_fd=at)) as out:
                out.write(want)
        there = _lstat_id(Path(name), at=at)
        if there is not None and (want is None or stat.S_ISDIR(there[2])):
            aside = f"{_REMOVING_PREFIX}{os.urandom(8).hex()}"
            os.rename(name, aside, src_dir_fd=at, dst_dir_fd=at)
            with contextlib.suppress(Exception):
                if stat.S_ISDIR(there[2]):
                    shutil.rmtree(aside, dir_fd=at)
                else:
                    os.unlink(aside, dir_fd=at)
        if want is not None:
            os.replace(tmp, name, src_dir_fd=at, dst_dir_fd=at)
        return True
    except Exception:  # noqa: BLE001 — never raises
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=at)
        return False


def _gitdir_change(entry: Path, now: bytes | str | None, was: bytes | str | None, *,
                   mine: bool, removing: bool) -> str:
    """What the check after the builder does about git dir ``entry``'s ``gitdir`` reading
    ``now`` where it read ``was`` at launch (``None``: no such file, or no such git dir then):
    ``"keep"``, ``"put back"`` (``was``; removed when that was none) or ``"name"`` (copy-in is
    refused and the file left as it is). ``mine``: the git dir of this Do's own lane, which
    nothing but this Do may change while it holds the lane lock. ``removing``: git is removing
    that worktree (:func:`_backlink` reads ``"gone"``).

    What git itself does is kept: ``git worktree move`` or ``repair`` sends a ``gitdir`` to a
    tree that names it back; ``git worktree remove`` / ``prune`` delete it once the tree is
    gone; ``git worktree add`` writes a new one before the tree's ``.git``. Anything else —
    one that is no small regular file, a recorded one sent elsewhere or nowhere, a recorded one
    deleted from a worktree still there — is put back. A new one naming an existing tree
    that does not name it back is only named: there is nothing recorded to put back, and
    removing it could cut short a ``git worktree add`` caught writing its ``.git``."""
    if now == was:
        return "keep"
    if mine or now == "?":
        return "put back"
    if now is None:
        return "put back" if isinstance(was, bytes) and not removing else "keep"
    how = _backlink(entry, now)
    if how == "back":
        return "keep"
    if isinstance(was, bytes):
        return "put back"
    return "keep" if how == "gone" else "name"


def _git_redirects(d: Path, links: _GitLinks | None) -> tuple[list[Path], list[Path]]:
    """Put back, once the builder has stopped and before the driver runs git again, what
    tells git where a repository and its settings are; returns the paths the builder changed
    there (put back or not — copy-in is refused either way) and the links found there.
    Never raises: a check that cannot finish names the common dir as changed.

    The common dir's own ``commondir`` goes first (git never writes one there), then the lane
    worktree's own ``.git`` file, which must read as it did at launch, then the common dir's
    ``config.worktree`` (the main checkout's settings, which ``git worktree add`` copies into
    each new git dir). Then each git dir in ``worktrees/``, none followed through a link a
    builder could have made, every read capped (:func:`_link_state`). Only what git itself
    never does there counts, so another lane's or a person's git running meanwhile is neither
    undone nor refused, and nothing is written into a git dir git is adding or removing:

    * ``commondir`` must read exactly :data:`_COMMONDIR` or as recorded at launch; in another
      worktree's recorded git dir, another spelling of this same repository passes too, as in
      the hold (:func:`_commondir_ok`), and a new git dir's must read exactly
      :data:`_COMMONDIR`. Missing is git's ``worktree add`` (a new git dir, or one still
      missing it at launch) or ``remove`` / ``prune`` (its tree is gone first) under way —
      never in this Do's own lane;
    * ``gitdir`` as :func:`_gitdir_change` says: a ``git worktree move`` or ``repair`` is
      kept;
    * a ``config.worktree`` read as ``"?"`` at launch (too large, or unreadable) must still be
      that same file (or be gone with its worktree); any other may change only as
      :func:`_inert` allows, judged against what was read at launch, so another lane's ``git
      sparse-checkout`` in its own worktree, or — in another worktree's git dir, never the
      lane's or the main checkout's file, which git copies into nothing — a ``git worktree
      add`` copying the settings of the worktree it ran in, is neither put back nor refused.
      Anything else is put back in this Do's own lane only; elsewhere — another worktree, the
      main checkout — it is named and left, since ``git config --worktree`` there may be its
      owner's, and a work tree sent elsewhere holds the next Do (:func:`_scan_git`);
    * this Do's own lane git dir must still be there.

    A link in ``worktrees/`` goes; a ``worktrees/`` that cannot be listed fails the check, so
    copy-in is refused.

    Each directory the driver's own git goes through must stand as it did when the builder
    launched (:func:`_moved`, #1089): the common dir, the lane worktree, the lane's git dir, the
    target's own when the target is itself a linked worktree (:attr:`_GitLinks.target`), and the
    ``worktrees/`` either is in. One replaced by another directory, even one holding the same
    bytes, is named, and copy-in is refused: nothing is put back or removed in or beyond it, and
    nothing in a common dir, a ``worktrees/`` or a git dir replaced so is listed or read. A link
    at the last step — the lane's ``.git``, ``worktrees/``, a git dir in it — is still removed
    or replaced, never followed.

    Any other git dir in ``worktrees/``, and a ``worktrees/`` with neither of those two in it,
    is its owner's: ``git worktree remove`` deletes it — it then holds nothing to read, and is
    left to git — and the next ``add`` makes it anew. So one that is another directory now is
    judged by what it holds, as a git dir made since launch is (#1129): what the one before it
    read as at launch counts neither for nor against it. What git would not have left there is
    named, a link or a file included, and copy-in is refused; nothing is written or removed
    there.

    That git may run while this check does. So each directory is opened once (:func:`_open_dir`)
    and is listed, read and written as that very one, whatever its path leads to by then; what
    was read in one counts only if its path still leads to it afterwards, and otherwise what
    stands there now is looked at. A link or a file found where git keeps a directory is
    unlinked, as no directory can be, so one made in its place since is looked at too. A host
    that opens no directory (Windows) has only the path: it is asked what it leads to before and
    after what is read, so one replaced in between may be read before it is named, and once more
    before each put-back. Files are put back there only where no other git makes a directory
    anew — the common dir, the lane worktree, the lane's git dir and the ``worktrees/`` it is
    in — and are named elsewhere."""
    if links is None:
        return [], []
    common, before, gitfile, lane = links.common, links.seen, links.gitfile, links.lane
    ids, dirs, wts = links.ids or {}, links.dirs or {}, links.common / "worktrees"
    changed: list[Path] = []
    linked: list[Path] = []
    moved: list[Path] = []
    # What `git worktree add` copies into a git dir it adds: the `config.worktree` of the
    # worktree it runs in, any of them — each as read at launch.
    copies = tuple(v for k, v in before.items()
                   if k.name == "config.worktree" and isinstance(v, bytes))
    elsewhere = "in a directory that is not the one that stood there when the builder launched"
    # Git needs far longer to make a directory anew than a look at it takes, so the second look
    # counts, or the third. One replaced under every look is named, never passed over.
    looks, restless = 8, "was replaced by another directory each time it was looked at"

    def listed_as(git_dir: Path | None) -> Path | None:
        """The path at which ``worktrees/`` listed ``git_dir`` at launch, whichever way git
        spells its own; None when it did not."""
        return next((p for p, was in dirs.items() if git_dir is not None and p.parent == wts
                     and (p == git_dir or (was is not None and was == dirs.get(git_dir)))), None)

    # The git dirs in `worktrees/` that the driver's own git goes through.
    lane_entry, target_entry = listed_as(lane), listed_as(links.target)
    driven = {lane_entry, target_entry} - {None}

    def through(where: Path) -> bool:
        """Whether directory ``where`` is, or lies beyond, one that no longer stands as it did
        at launch (:func:`_name_moved`): that one is named, and the check goes no further
        there."""
        return _name_moved(links, where, moved)

    def stands(held: _OpenDir) -> bool:
        """Whether the directory ``held`` open is the one recorded at launch, and its path
        still the way to it; else it is named (:func:`through`)."""
        if through(held.path):
            return False
        if held.now != (dirs.get(held.path) or ())[-3:]:  # another one when it was opened
            moved.append(held.path)
            return False
        return True

    def said(into: _OpenDir, name: str, done: str) -> None:
        """Name ``name`` in directory ``into`` as changed, and say what was ``done`` about it;
        ``done`` empty for nothing."""
        f = into.path / name
        changed.append(f)
        if not done and (_dir_id(into.path) or ())[-3:] != into.now:
            done = "its directory was removed or replaced since, so nothing was put back"
        elif not done:
            done = "it could NOT be put back; move it out by hand before the next Do"
        print(f"leaves: {d.name} — {json.dumps(str(f))}, which git reads to find a repository "
              f"and its settings, was changed while the builder ran; {done}.", file=sys.stderr)

    def fix(into: _OpenDir, name: str, want: bytes | None, *, own: bool = True) -> None:
        """Put file ``name`` of directory ``into`` back (``want``) or remove it (None): in that
        very one, or nowhere. A host that opens no directory has only its path: that is asked
        once more what it leads to, and used only for one that no git but this Do's makes anew
        (``own``)."""
        if into.fd is not None:
            did = _put_back_in(into.fd, name, want)
        else:
            did = own and not through(into.path) and _put_back(into.path / name, want)
        said(into, name, ("put back" if want is not None else "removed") if did else "")

    def take_out(into: _OpenDir, name: str, *, own: bool = True) -> bool:
        """Remove ``name``, a link or a file, from directory ``into``, where git keeps only a
        directory: unlinked, which removes none, so one that its owner's git has made in its
        place since is left alone. False then: that one is to be looked at. ``own`` as in
        ``fix``."""
        f, did = into.path / name, False
        if into.fd is not None or (own and not through(into.path)):
            with contextlib.suppress(OSError):
                with contextlib.suppress(FileNotFoundError):  # gone since: as good as removed
                    os.unlink(f) if into.fd is None else os.unlink(name, dir_fd=into.fd)
                did = True
        if not did and stat.S_ISDIR((_lstat_id(f, at=into.fd) or (0, 0, 0))[2]):
            return False
        said(into, name, "removed" if did else "")
        return True

    def leave(f: Path, what: str) -> None:  # refused, but not this Do's to write
        changed.append(f)
        print(f"leaves: {d.name} — {json.dumps(str(f))} {what}; it was left as it is (not this "
              "Do's lane: its owner may have done it) — check it before git runs there again.",
              file=sys.stderr)

    def settings_kept(held: _OpenDir, was: bytes | str | None, *, removing: bool,
                      copied: bool) -> bool:
        """Whether the config.worktree in ``held`` changed only as git or its owner's sparse
        checkout would have it, against its launch reading ``was`` — and, when ``copied`` (a
        git dir ``git worktree add`` may have filled), against git's copy of each launch
        reading."""
        f = held.path / "config.worktree"
        now = _link_state(f, _CONFIG_READ_MAX, held.fd)
        if was == "?":  # no content was read at launch: the same file, or gone with it
            return ((now == "?" and _lstat_id(f, at=held.fd) == ids.get(f))
                    or (now is None and removing))
        return now == was or _inert(now, was, copies if copied else ())

    def commondir_kept(p: Path, now: bytes | str | None, then: dict[Path, bytes | str | None],
                       *, mine: bool, removing: bool) -> bool:
        """Whether git dir ``p``'s ``commondir`` reads as git leaves it: ``../..``, as it read
        at launch (``then``), missing while git adds or removes another worktree, or — in
        another worktree's recorded git dir — another spelling of this same repository, as the
        hold takes it (:func:`_commondir_ok`). A new git dir's must be exactly ``../..``."""
        f = p / "commondir"
        recorded, was = f in then, then.get(f)
        if now == _COMMONDIR or (recorded and isinstance(now, bytes) and now == was):
            return True
        if now is None:
            return not mine and (was is None or removing)
        return recorded and not mine and _commondir_ok(p, now, common, missing_ok=False)

    def entry_checked(p: Path, within: _OpenDir, *, as_then: bool) -> bool:
        """One look at ``p``, listed in the ``worktrees/`` held as ``within``: what git would not
        have left there is put back, removed or named. ``as_then``: that ``worktrees/`` is the
        one recorded at launch, or was made since; in any other, things are only named. False
        when what was read does not count: ``p`` leads to another directory by now, or to none,
        and that is what is to be looked at."""
        with _open_dir(p, within.fd) as held:
            if held.now is None:
                return True  # `git worktree remove` / `prune`: nothing to read, left to git
            if held.now[2] != stat.S_IFDIR:
                link = held.now[2] == stat.S_IFLNK
                if not as_then:
                    leave(p, f"is no git dir, {elsewhere}")
                elif (link or before.get(p) != "?") \
                        and not take_out(within, p.name, own=lane is not None):
                    return False
                if link and _plantable(p):
                    linked.append(p)
                return True
            if p in driven and not stands(held):
                return True
            mine = p == lane_entry
            as_then = as_then and dirs.get(p, held.now) == held.now
            then = before if as_then else {}  # nothing read in another directory counts here
            f_cd, f_gd, f_cw = (p / n for n in _GIT_LINK_FILES)
            cd, gd = _link_state(f_cd, at=held.fd), _link_state(f_gd, at=held.fd)
            cd_was, gd_was, cw_was = then.get(f_cd), then.get(f_gd), then.get(f_cw)
            # Git deletes a worktree's tree before its git dir, and prunes a git dir only once
            # its tree is gone: a file missing from such a git dir is git's, not the builder's.
            removing = not mine and _backlink(p, gd_was if gd is None else gd) == "gone"
            # Each file that is not as git leaves it, what it is put back to, and, where it is
            # not this Do's to write, what is said of it instead.
            wrong: list[tuple[Path, bytes | str | None, str]] = []
            if not commondir_kept(p, cd, then, mine=mine, removing=removing):
                wrong.append((f_cd, cd_was if isinstance(cd_was, bytes) else _COMMONDIR, ""))
            verdict = _gitdir_change(p, gd, gd_was, mine=mine, removing=removing)
            if verdict != "keep":
                wrong.append((f_gd, gd_was, "" if verdict == "put back" else
                              "was made while the builder ran and names a tree that does not "
                              "name it back (see `git worktree list`)"))
            if not settings_kept(held, cw_was, removing=removing, copied=not mine):
                # `git config --worktree` there is as much its owner's as the builder's.
                wrong.append((f_cw, cw_was, "" if mine else
                              "changed while the builder ran to a setting that is not sparse "
                              "checkout's nor git's copy of a worktree's own (or, unreadable or "
                              "oversized at launch, is no longer that file)"))
            found: list[Path] = []
            _entry_symlinks(p, found, held.fd)
            if (_lstat_id(p, at=within.fd) or ())[:2] != held.now[:2]:
                return False
            linked.extend(found)
            # Not held open since launch, another worktree's entry may be a new one with the
            # old one's inode: nothing read in the old one is written into it.
            unsure = links.let_go and not mine and p in dirs
            for f, want, why in wrong:
                if as_then and unsure and not why:
                    leave(f, "is not as git leaves it, in a directory that may not be the one "
                             "that stood there when the builder launched (too few file "
                             "descriptors were free to hold it open)")
                elif as_then and not why:
                    fix(held, f.name, want if isinstance(want, bytes) else None, own=mine)
                else:
                    leave(f, why or f"is not as git leaves it, {elsewhere}")
        return True

    def entries_checked(top: _OpenDir) -> bool:
        """``worktrees/`` in the common dir held as ``top``, and each git dir in it
        (``entry_checked``). False when another ``worktrees/`` stands there by now: that one is
        to be gone through."""
        with _open_dir(wts, top.fd) as held:
            if held.now is None:
                return True  # git deletes an emptied one: nothing to read, left to git
            if held.now[2] == stat.S_IFLNK:  # removed: git in a lane then fails, closed
                return take_out(top, wts.name)
            if held.now[2] != stat.S_IFDIR:
                return through(wts)  # a file, say: no directory stands there, so it is named
            if driven and not stands(held):
                return True
            as_then = dirs.get(wts, held.now) == held.now
            # Unlistable: raises, so copy-in is refused below.
            for p in (wts / e.name for e in _worktree_entries(common, held.fd)):
                if not any(entry_checked(p, held, as_then=as_then) for _ in range(looks)):
                    leave(p, restless)
            try:  # what cannot be told raises too, and is never taken for the same one
                return _lstat_id(wts, strict=True, at=top.fd)[:2] == held.now[:2]
            except FileNotFoundError:
                return True  # emptied and deleted by git since

    try:
        # The common dir, where all but the lane's `.git` lies, and the lane worktree, where
        # that does.
        with _open_dir(common, follow=True) as top:
            in_common = stands(top)
            if in_common and _lstat_id(common / "commondir", at=top.fd) is not None:
                fix(top, "commondir", None)  # none at launch (`_scan_git` refused one)
            if gitfile is not None:
                with _open_dir(gitfile.parent, follow=True) as tree:
                    was = before.get(gitfile)
                    if stands(tree) and _link_state(gitfile, at=tree.fd) != was:
                        fix(tree, gitfile.name, was if isinstance(was, bytes) else None)
            if in_common:
                main = common / "config.worktree"
                if not settings_kept(top, before.get(main), removing=False, copied=False):
                    leave(main, "— the main checkout's own settings — changed while the "
                                "builder ran to a setting that is not sparse checkout's")
                linked += _git_symlinks(common, [], top.fd)
                if not any(entries_checked(top) for _ in range(looks)):
                    leave(wts, restless)
        # Git goes by path: each directory the driver's own goes through next must still stand
        # at its own, now that all of this is done. The target's git dir comes last, the one of
        # them whose owner's git may be at work: one that is gone is left to it.
        if gitfile is not None:
            through(gitfile.parent)
        through(common)
        if lane is not None and in_common and not through(lane.parent) \
                and not os.path.lexists(lane):
            # Nothing to put back — its HEAD and index went with it — and git finds no
            # repository in the lane now: the next Do holds until the lane is removed.
            changed.append(lane)
            print(f"leaves: {d.name} — {json.dumps(str(lane))}, the git dir of this Do's lane "
                  "worktree, was deleted while the builder ran; git finds no repository in the "
                  "lane any more.", file=sys.stderr)
        elif lane is not None and in_common:
            through(lane)
        if links.target is not None and os.path.lexists(links.target):
            through(links.target)
    except Exception as exc:  # noqa: BLE001 — never raises: an unfinished check is a refusal
        print(f"leaves: {d.name} — could not finish checking the git files under "
              f"{json.dumps(str(common))} after the builder stopped ({json.dumps(repr(exc))}).",
              file=sys.stderr)
        changed.append(common)
    if moved:
        print(f"leaves: {d.name} — {json.dumps([str(p) for p in moved])}: {_GIT_MOVED}.",
              file=sys.stderr)
    linked = list(dict.fromkeys(linked))
    if linked:
        print(f"leaves: {d.name} — {json.dumps([str(p) for p in linked])}: {_GIT_LINKED}.",
              file=sys.stderr)
    return list(dict.fromkeys([*moved, *changed])), linked
