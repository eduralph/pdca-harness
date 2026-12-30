"""What a ``pdca flow`` run holds once a Do of that run names a bundle (#1127).

A Do whose builder ran unconfined compares everything under the bundle root with what it
recorded at launch, and names each other bundle that changed, or the root itself as not
checked (#1038, ``leaves._siblings_changed``). Nothing in a named bundle is undone, so from
then on its files are no evidence the run can vouch for: a forged set reads ``COMPLETE``.

This module is the run's record of those names, and the one answer to "may this run reach
that bundle?". From the moment a Do names them, the run holds each bundle the Do named; for a
root named as not checked, every bundle under the root but that Do's own; and each bundle the
run scheduled to build on a held one, or beside a named one. That last is a rule, not a list
taken at the naming: it is asked of a bundle each time the run asks about it, from the edges
the run scheduled that bundle with (:func:`capture`). So it holds a bundle that joins the
schedule after the naming (an adopted split child), and one the run accepted or pushed in an
earlier wave, as it holds one still to be built. The bundle whose own Do named them is not
held, but the run stops it: that Do was refused, and another launch of its builder could
write into them again. No bundle is held for a Do that named only the directory in which beats
keep their records (:mod:`unfinished`, #1295), as that says nothing of any: its own is stopped.
The run reaches a held or stopped bundle no more, and it reaches a bundle in these ways, each
asking here once:

* its schedule — the drive set, the waves, the wave being judged or driven, the bundles it
  accepted, the finished ids it carries and its adoption seeds (:func:`schedule`,
  :func:`drives`). After each beat, and before each wave is judged and driven, every held or
  stopped bundle leaves each of them, in place, so no loop over them meets it again,
  whatever that loop reads;
* a bundle's state (``state.state``), which every decision reads first, and which a root
  scan reads before anything else of a bundle: a held or stopped bundle reads
  ``state.HELD``, and nothing of it is opened;
* a step on one bundle (``flow._isolate``): none runs on a held or stopped bundle;
* a bundle's publish record (``publish._publish_record``, ``merged._publish_record``), which
  every reader of another bundle's branch or PR goes through: a held one has none;
* a scan over the bundle root that reads each bundle's files without asking its state
  first: a Plan session's brief snapshot (:func:`unheld`, a held bundle is not among what
  it visits); publish's base guards, which read no record at all while any bundle under the
  root is held, and refuse (``publish.held_base_refusal``); the end-of-run sweep, which leaves a
  lane a held or stopped bundle owns to ``pdca sweep`` (``sweep``);
* the checkouts a publisher session can reach, by the briefs of the scheduled bundles
  (:func:`scheduled`, ``checkout_baseline``);
* an edge to another bundle, by id: a ``Conflicts with`` edge (``waves.conflict_map``) or a
  prerequisite edge (``waves.declared_deps``) of a held bundle is the one the run scheduled
  with, never the held brief as re-read (:func:`scheduled_conflicts`,
  :func:`scheduled_deps`), and a split's lineage child it holds is not followed
  (``flow._child``).

The run's record lives exactly as long as the run (:func:`scoped`, around ``flow.flow_ids``
and ``flow.flow_batch``), in a context variable: only code running in that run's context
reaches it — its lanes run under a copy of that context — and nothing of it is kept on
``Config``, in the environment or on disk. A later command reads a bundle this run held as
its files then stand.

One hold outlives the run, and every command asks for it, in a run or outside one (#1294):
gate rows, a builder, a sizer (#1295) or a sign-off session (#1296) ran on the bundle, the driver
did not get to judge what they left, or did not undo all of it, and the bundle has not read as
before since. That is on disk, beside the bundle (:mod:`unfinished`), and :func:`held` and
:func:`unheld` answer from it too (:data:`UNFINISHED`, #1297). It holds that bundle only, and
nothing is held with it. A bundle whose SUMMARY.md the run could not put right after a sign-off
session is held both ways (:func:`unrestored`). The rest of this module speaks of the run alone:
:func:`holding` and :func:`scheduled` do not see that hold, and :func:`scheduled_conflicts` and
:func:`scheduled_deps` have the brief of such a bundle read as it stands. Only where it does not
read is the first asked for the edges the run scheduled it with (``unread``). A bundle the run
holds itself is held for the run's own cause. Outside a run every function here but
:func:`held` and :func:`unheld` answers "not held" and records nothing.

Asking whether a bundle is held (:func:`held`, :func:`unheld`, :func:`holding`,
:func:`scheduled_conflicts`, :func:`scheduled_deps`) has no side effect: the lines are printed
when a hold begins, or by the command a record on disk stops, never from a query. A question that
cannot be answered answers "held", and nothing here raises.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import os
import sys
import threading
from collections.abc import Callable, Collection, Iterable, Iterator, MutableSequence
from pathlib import Path

from . import unfinished

#: The ``holds`` value of a bundle held because a Do of the run could not check the bundle
#: root after its builder stopped: every bundle under the root but that Do's own is named.
NOT_CHECKED = "not checked"
#: The ``holds`` value of a bundle a Do of the run named as changed: ``named by issue_<A>``.
NAMED_BY = "named by "
#: The ``holds`` value of a bundle held because the run scheduled it to build on, or
#: beside, a held bundle: ``held with issue_<B>``.
HELD_WITH = "held with "
#: The ``holds`` value of a bundle whose ``SUMMARY.md`` the run could not put right after a
#: sign-off session, nor move aside (#710, ``flow._put_back_signoff``): on disk its §9 may read an
#: outcome no ``signoff.record`` wrote, or a §6 row that is still open be hidden from C6.
UNRESTORED = "§9 not put back"
#: The ``holds`` value of a bundle its record on disk holds (#1294, :mod:`unfinished`): gate
#: rows, a builder, a sizer or a sign-off session (#1296) that ran on it were not judged, or not
#: all they left was undone.
UNFINISHED = "a beat on it was left unfinished"
#: What :func:`held` answers for a bundle the run stopped but does not hold: its own Do named
#: another bundle, the root, or the directory of the beats' records in it, and was refused. Never
#: a ``holds`` value.
STOPPED = ("stopped: its own Do named another bundle, the bundle root, or the directory in it "
           "where beats keep their records")

#: :func:`scheduled_conflicts`' answer for a held bundle whose brief did not read when the
#: run scheduled it: unknown, so it is taken to conflict with every bundle it is asked about.
ANY = ("*",)

#: What a Do named when it named the root, or a path this record cannot place; and, among
#: the Dos that named the root, this record's own stand-in when it cannot work out its holds.
_ROOT = ""

#: The edges of a bundle that was never on the run's schedule: it builds on, and sits beside,
#: nothing the run scheduled (``waves.conflict_map`` drops a partner outside the batch).
_UNSCHEDULED: tuple[list[str], list[str]] = ([], [])

_RUN: contextvars.ContextVar[Run | None] = contextvars.ContextVar("pdca_hold", default=None)


def _lexical(p: object) -> str:
    """``p`` absolute, with ``.`` and ``..`` folded by name: how the run's own paths
    (``cfg.bundle``) and #1038's (``Path(cfg.bundle_root).absolute() / name``) compare."""
    return os.path.normpath(os.path.abspath(os.fspath(p)))


def _under(path: str, root: str) -> str | None:
    """The bundle key of ``path`` under ``root`` — ``issue_X``, ``completed/issue_X`` — ""
    for the root itself, None for a path not under it."""
    if path == root:
        return ""
    lead = root if root.endswith(os.sep) else root + os.sep
    if not path.startswith(lead):
        return None
    parts = path[len(lead):].split(os.sep)
    if parts[0] == "completed" and len(parts) > 1:
        return f"completed/{parts[1]}"
    return parts[0]


def _id(key: str) -> str:
    """The id a bundle key names: ``issue_7`` and ``completed/issue_7`` → ``7``."""
    return key.rsplit("/", 1)[-1].removeprefix("issue_")


def _keys(dep: str) -> tuple[str, ...]:
    """The bundle keys prerequisite id ``dep`` may name, as ``cfg.find_bundle`` finds one:
    the active bundle and the archived one; none for an id that is no directory name."""
    if not dep or dep in (".", "..") or "/" in dep or os.sep in dep:
        return ()
    return f"issue_{dep}", f"completed/issue_{dep}"


def is_cause(why: object) -> bool:
    """Whether ``why``, a ``holds`` value, is one this module gives: the bundle's files were
    no evidence for the run that held it, so nothing reads them to report it."""
    return isinstance(why, str) and (why in (NOT_CHECKED, UNRESTORED, UNFINISHED)
                                     or why.startswith((NAMED_BY, HELD_WITH)))


class Run:
    """One flow run's record of the bundles it holds and stops. Thread-safe: names arrive
    from the Do that made them, in whatever lane it ran."""

    def __init__(self, root: Path) -> None:
        self._lock = threading.RLock()
        self._root = _lexical(root)
        try:
            self._root_real: str | None = os.path.realpath(root)
        except Exception:  # noqa: BLE001 — no alias is matched then; names still are
            self._root_real = None
        self._named: dict[str, str] = {}      # key → the Do that named it ("issue_A")
        self._recorded: set[str] = set()      # …those named by the record of a beat only (#1295)
        self._everyone: set[str] = set()      # Dos that named the root (_ROOT: this record)
        # key → what its own Do named (_ROOT: the root; `unfinished.RECORD_DIR`: that directory)
        self._stopped: dict[str, set[str]] = {}
        self._unrestored: dict[str, str] = {}   # key → its SUMMARY.md, not put right (#710)
        self._on_disk: set[str] = set()       # …those their record holds after the run (#1296)
        # Each bundle the run scheduled → its edges as the run scheduled it: (its prerequisite
        # ids, its `Conflicts with` ids), or None where its brief did not read then. A key not
        # here was never on the run's schedule.
        self._edges: dict[str, tuple[list[str], list[str]] | None] = {}
        self._seen: dict[str, None] = {}      # every key the schedule or a root listing showed
        self._listed = 0                      # the root namings the last root listing covers
        self._begun: set[str] = set()         # keys whose hold line is out
        self._said: set[str] = set()          # keys whose stop line is out
        self._last: dict[str, str] = {}       # key → the state the run last read, before a hold
        self._out: dict[str, str] = {}        # name → key, each one taken off the drive set
        # The run's schedule, the lists a hold takes a bundle out of.
        self._drive: MutableSequence[Path] | None = None
        self._waves: MutableSequence[MutableSequence[Path]] | None = None
        self._lists: list[MutableSequence[Path]] = []
        self._driving: list[MutableSequence[Path]] = []
        self._pushed: Collection[str] = ()

    # -- what a key is held or stopped for (no side effect) --------------------------------

    def _key(self, p: object) -> str | None:
        key = _under(_lexical(p), self._root)
        if key is None and self._root_real is not None:
            key = _under(os.path.realpath(os.fspath(p)), self._root_real)
        return key

    def _cause(self, key: str | None) -> str | None:
        """Why the run holds ``key``: a ``holds`` value, or None. Worked out from the record
        as it stands each time it is asked; no answer is kept."""
        if not key:
            return None   # not under the root, or the root itself: no bundle
        if key in self._unrestored:
            return UNRESTORED
        if key in self._named:
            return NAMED_BY + self._named[key]
        if self._everyone - {key}:
            return NOT_CHECKED   # another Do named the root: only a Do's own is excused
        on = self._with(key, frozenset())
        return None if on is None else HELD_WITH + on[0].rsplit("/", 1)[-1]

    def _with(self, key: str, seen: frozenset[str]) -> tuple[str, str] | None:
        """The held bundle ``key`` was scheduled to build on — a prerequisite, by any field
        ``waves.declared_deps`` reads, held for any cause — or beside — a ``Conflicts with``
        edge, declared in either brief, to a named one — with how: read off the edges the run
        scheduled both with, never a held brief as it now reads. None for no such bundle, for
        a bundle the run stopped (its own line says why) and for one never on the schedule,
        which builds on and sits beside nothing of it. A scheduled bundle whose brief did not
        read then may build on, or sit beside, any named one."""
        if not self._named or key in seen or key in self._stopped or key not in self._edges:
            return None
        mine = self._edges[key]
        if mine is None:
            return min(self._named), "it may depend on or `Conflicts with`"
        seen = seen | {key}
        for dep in mine[0]:
            for k in _keys(dep):
                if (k in self._named or self._everyone - {k}
                        or self._with(k, seen) is not None):
                    return k, "it depends on"
        for n in sorted(self._named):
            theirs = self._edges.get(n, _UNSCHEDULED)
            if theirs is None:
                return n, "it may `Conflicts with`"
            if _id(n) in mine[1] or _id(key) in theirs[1]:
                return n, "it `Conflicts with`"
        return None

    def _why(self, key: str | None) -> str | None:
        """Why the run reaches ``key`` no more: its hold, or its stop."""
        why = self._cause(key)
        if why is None and key and key in self._stopped:
            return STOPPED
        return why

    def cause(self, p: object) -> str | None:
        """Why the run reaches ``p`` no more (held or stopped), or None. A path that is a link
        to such a bundle is one too, and so is one under where the root resolves now (a root
        swapped for a link while the run ran). Pure; what cannot be answered answers held."""
        with self._lock:
            if not (self._named or self._everyone or self._stopped or self._unrestored):
                return None
            try:
                lex = _under(_lexical(p), self._root)
                why = self._why(lex)
                if why is not None:
                    return why
                real = os.path.realpath(os.fspath(p))
                key = _under(real, self._root_real) if self._root_real is not None else None
                if key is None:   # not under the root as it resolved at the start: as now?
                    key = _under(real, os.path.realpath(self._root))
                return self._why(key) if key is not None and key != lex else None
            except Exception:  # noqa: BLE001 — unanswerable: held
                return NOT_CHECKED

    def _reached(self) -> list[str]:
        """Every bundle the run reached that it may hold, once each: on its schedule now or
        before, scheduled (its edges read), named, or listed under a root named as not
        checked."""
        return list(dict.fromkeys([*self._seen, *self._edges, *self._named, *self._begun,
                                   *self._unrestored]))

    def holding(self) -> list[str]:
        """What the run holds, for a line: each held bundle it reached, sorted, and every
        other bundle under the root when a Do named the root."""
        with self._lock:
            keys = sorted(k for k in self._reached() if self._cause(k) is not None)
            if self._everyone:
                keys.append(f"every other bundle under {self._root} ({NOT_CHECKED})")
            return keys

    def edges(self, d: object) -> tuple[list[str], list[str]] | None:
        """``d``'s edges as the run scheduled it; none for a bundle never on its schedule, and
        None where its brief did not read then."""
        with self._lock:
            return self._edges.get(self._key(d) or Path(os.fspath(d)).name, _UNSCHEDULED)

    # -- recording -----------------------------------------------------------------------

    def name(self, by: Path, paths: Iterable[object]) -> None:
        """What #1038 named in the Do of bundle ``by``: each changed bundle, or the root. A
        path this cannot place names the root: all of it. The record of a beat (#1295) names the
        bundle it is of, and the directory of the records itself names none. ``by`` is stopped
        from then on."""
        with self._lock:
            mine = by.name
            with contextlib.suppress(Exception):
                mine = self._key(by) or mine
            said: set[str] = set()
            for p in paths:
                record = False
                try:
                    key = self._key(p)
                    if key == unfinished.RECORD_DIR:
                        name = os.path.basename(os.fspath(p))
                        if name == key:
                            said.add(key)
                            continue
                        record, key = True, unfinished.whose(name)   # None: it does not tell
                except Exception:  # noqa: BLE001 — cannot place it: all of it
                    key = None
                if key is None or key == "" or key == "completed":
                    self._everyone.add(mine)   # the root, or a path it cannot place: all of it
                    said.add(_ROOT)
                elif key != mine:
                    if not record:
                        self._recorded.discard(key)
                    elif key not in self._named:
                        self._recorded.add(key)
                    self._named.setdefault(key, mine)
                    said.add(key)
            if said:
                self._stopped.setdefault(mine, set()).update(said)

    def read(self, d: object, s: str) -> None:
        """The run read state ``s`` for ``d`` (``state.state``): kept until a hold or stop
        begins, for the results map, which never reads such a bundle again."""
        with self._lock:
            key = self._key(d)
            if key and self._why(key) is None:
                self._last[key] = s

    def capture(self, bundles: Iterable[Path]) -> None:
        """Read the edges of each bundle the run schedules, once, before a Do of the run can
        name it: its prerequisites (``waves.declared_deps``) and its ``Conflicts with``. One
        the run holds already is not read; one whose brief does not read is recorded so."""
        from . import brief, waves   # lazy: waves asks this module (`conflict_map`)
        for d in list(bundles):
            try:
                with self._lock:
                    key = self._key(d) or d.name
                    if key in self._edges or self.cause(d) is not None:
                        continue
                bp = d / "brief.md"
                try:
                    got: tuple[list[str], list[str]] | None = (
                        (waves.declared_deps(bp), brief.conflicts_with(bp)) if bp.exists()
                        else ([], []))
                except Exception:  # noqa: BLE001 — edges unread: it may build on any one
                    got = None
                with self._lock:
                    if self.cause(d) is not None:   # named while read: what it read is no
                        got = None                  # evidence, so its edges are unknown
                    self._edges.setdefault(key, got)
            except Exception:  # noqa: BLE001 — a bundle it cannot place is no one's edge
                continue

    # -- a hold begins --------------------------------------------------------------------

    def begin(self) -> None:
        """Begin each hold and stop not begun yet — a naming, or a bundle the run scheduled
        on or beside a held one, whenever it joined the schedule: print one line for each,
        and take each held or stopped bundle off the run's schedule. Nothing of a held bundle
        is read to do it."""
        lines: list[str] = []
        with self._lock:
            if not (self._named or self._everyone or self._stopped or self._unrestored):
                return
            try:
                lines = self._begin()
            except Exception as exc:  # noqa: BLE001 — never raised: hold all of it instead
                self._everyone.add(_ROOT)
                lines = [f"flow: could not work out what this run holds ({type(exc).__name__}: "
                         f"{exc}); it holds every bundle under {self._root} instead, for "
                         f"this run only — check them by hand before any later command."]
                for step in (self._reach, lambda: lines.extend(self._lines()), self._prune):
                    with contextlib.suppress(Exception):
                        step()
        _say(lines)

    def _members(self) -> list[Path]:
        """Every bundle on the run's schedule, once each, by name."""
        seen: dict[str, Path] = {}
        for lst in [self._drive or [], *(self._waves or ()), *self._lists, *self._driving]:
            for d in lst:
                seen.setdefault(d.name, d)
        return list(seen.values())

    def _begin(self) -> list[str]:
        self._reach()
        lines = self._lines()
        self._prune()
        return lines

    def _reach(self, *, relist: bool = False) -> None:
        """Note as reached every bundle on the run's schedule now and, while a Do's root
        naming holds every bundle under the root, each one a listing of the root shows: two
        directory listings, nothing of a bundle opened."""
        for d in self._members():
            self._seen.setdefault(self._key(d) or d.name)
        if self._everyone and (relist or self._listed != len(self._everyone)):
            self._listed = len(self._everyone)
            for key in _listing(self._root):
                self._seen.setdefault(key)

    def _lines(self) -> list[str]:
        """One line for each hold, then each stop, that has none yet: the bundles held
        directly first, then those held with one of them."""
        direct: list[str] = []
        withs: list[str] = []
        for key in sorted(self._reached()):
            if key in self._begun:
                continue
            why = self._cause(key)
            if why is None:
                continue
            self._begun.add(key)
            (withs if why.startswith(HELD_WITH) else direct).append(self._hold_line(key, why))
        stops = []
        for key in sorted(self._stopped):   # a stopped one that is held has its hold's line
            if key not in self._said and key not in self._begun and self._cause(key) is None:
                self._said.add(key)
                stops.append(_stop_line(key, self._stopped[key], self._root, self._recorded))
        return direct + withs + stops

    def _hold_line(self, key: str, why: str) -> str:
        name = key.rsplit("/", 1)[-1]
        pushed = name in self._pushed
        if why.startswith(HELD_WITH):
            on, how = (self._with(key, frozenset())
                       or (why[len(HELD_WITH):], "it may depend on or `Conflicts with`"))
            return _held_line(name, on.rsplit("/", 1)[-1], how, pushed=pushed)
        if why == UNRESTORED:
            return _line(key, f"its SUMMARY.md cannot be shown to be right again after a sign-off "
                              f"session (#710), so {self._unrestored[key]} is to be repaired",
                         pushed=pushed, on_disk=key in self._on_disk)
        if why == NOT_CHECKED:
            by = sorted(k for k in self._everyone if k and k != key)
            text = (f"{NOT_CHECKED}: this run could not work out what it holds, so it holds "
                    f"every bundle under {self._root}" if _ROOT in self._everyone or not by
                    else f"{NOT_CHECKED}: {' and '.join(by)}'s Do could not check the bundle "
                         f"root {self._root} once its builder stopped, so every bundle under "
                         f"it but that Do's own counts as named")
        else:
            text = (f"{why}'s Do, as the record of a beat on it changed while its builder ran "
                    "unconfined" if key in self._recorded else
                    f"{why}'s Do as changed while its builder ran unconfined")
        return _line(key, text, pushed=pushed)

    def _prune(self) -> None:
        """Take every held or stopped bundle off the run's schedule, each list in place, and
        only a list that holds one: the run may be walking any of them."""
        def keep(d: Path) -> bool:
            return self._why(self._key(d) or d.name) is None
        if self._drive is not None:
            for d in self._drive:
                if not keep(d):
                    self._out.setdefault(d.name, self._key(d) or d.name)
        for lst in [self._drive or [], *(self._waves or ()), *self._lists, *self._driving]:
            kept = [d for d in lst if keep(d)]
            if len(kept) != len(lst):
                lst[:] = kept

    # -- the end of the run ---------------------------------------------------------------

    def report(self, results: dict[str, str], holds: dict[str, str] | None) -> None:
        """The run's answer for each bundle it holds or stopped: in ``results``, the state
        the run last read for it before that began; in ``holds``, each hold's cause — last,
        so no other hold's value replaces it. Every held key the run reached is in
        ``holds``, and a hold or stop still without its line gets it now."""
        from . import state   # lazy: state asks this module
        lines: list[str] = []
        with self._lock:
            with contextlib.suppress(Exception):
                self._reach(relist=True)   # a bundle made under a root named as not checked
            for name, key in sorted(self._out.items()):
                results[_id(name)] = self._last.get(key, state.HELD)
            for iid in list(results):   # an id the run answers for, driven or not
                key = iid if iid.startswith("issue_") else f"issue_{iid}"
                if self._why(key) is not None:
                    results[iid] = self._last.get(key, state.HELD)
                    self._seen.setdefault(key)
            with contextlib.suppress(Exception):
                lines = self._lines()
            for key in self._reached() if holds is not None else ():
                why = self._cause(key)
                if why is not None:
                    holds[_id(key)] = why
        _say(lines)


def _say(lines: Iterable[str]) -> None:
    for line in lines:
        with contextlib.suppress(Exception):
            print(line, file=sys.stderr, flush=True)


def _listing(root: str) -> list[str]:
    """Every bundle key a listing of ``root`` shows — ``issue_*``, ``completed/issue_*`` —
    or what it showed before a listing failed. Only the root and its ``completed/`` are
    listed: nothing of a bundle is opened."""
    keys: list[str] = []
    for sub, prefix in (("", ""), ("completed", "completed/")):
        with contextlib.suppress(Exception), os.scandir(os.path.join(root, sub)) as it:
            for entry in it:
                if entry.name.startswith("issue_"):
                    keys.append(prefix + entry.name)
    return sorted(keys)


def _line(key: str, why: str, *, pushed: bool, on_disk: bool = False) -> str:
    """The stderr line a bundle's hold begins with. It reads nothing of the bundle, so it
    holds whatever state the Do left it in. ``on_disk``: a record holds the bundle once the run
    is over too, and the line that follows this one names it (``flow._unrestored``)."""
    name, iid = key.rsplit("/", 1)[-1], _id(key)
    head = (f"flow: {name} held — {why}: its state must not be trusted, so this run reads, "
            f"builds, signs off, publishes, folds and reports nothing more from it")
    if on_disk:
        return (f"{head}. Its record on disk holds it for later commands too; the next line says "
                f"how to release it.{_stands(pushed)} `pdca sweep` reclaims any worktree this run "
                f"left for it.")
    return (f"{head} (this run "
            f"only: nothing on disk records the hold).{_stands(pushed)} Check it by hand before "
            f"any later command touches it, `pdca publish {iid}` included: each reads it as its "
            f"files now stand, so a later `pdca flow` may skip it as complete, build it from "
            f"its brief as it now reads, or apply a `signoff-decision` found in it, and "
            f"`pdca publish {iid}`, a later `pdca act` and a later run's due Act read it as it "
            f"stands too. `pdca sweep` reclaims any worktree this run left for it.")


def _held_line(name: str, on: str, how: str, *, pushed: bool) -> str:
    """The stderr line of a bundle held because the run scheduled it on or beside ``on``."""
    return (f"flow: {name} held — {how} {on}, which this run holds (its line says why), so "
            f"this run builds, signs off, publishes, folds and reports nothing more of it, on "
            f"work it cannot vouch for (this run only).{_stands(pushed)} Once {on} is checked "
            f"by hand, re-run `pdca flow {name.removeprefix('issue_')}`.")


def _stands(pushed: bool) -> str:
    """What a hold line says of a branch the run pushed for the bundle before the hold."""
    return (" Its branch, pushed earlier in this run, stands: it was not re-checked."
            if pushed else "")


def _stop_line(key: str, said: Collection[str], root: str, recorded: Collection[str]) -> str:
    """The stderr line of a bundle the run stops because its own Do named ``said``: those of
    ``recorded`` by the record of a beat on them only, and the directory of the records itself."""
    name, iid = key.rsplit("/", 1)[-1], _id(key)
    others = sorted(k for k in said if k not in (_ROOT, unfinished.RECORD_DIR)
                    and k not in recorded)
    what = [f"named {', '.join(others)} as changed"] if others else []
    records = sorted(k for k in said if k in recorded)
    if records:
        what.append(f"named the record of a beat on {', '.join(records)} as changed")
    if unfinished.RECORD_DIR in said:
        what.append(f"named {os.path.join(root, unfinished.RECORD_DIR)}, the directory in which "
                    "beats keep their records, as changed")
    if _ROOT in said:
        what.append(f"could not check the bundle root {root} once the builder stopped")
    return (f"flow: {name} is not driven again in this run — its Do, whose builder ran "
            f"unconfined, {' and '.join(what)}, and was refused (#1038). Another launch of "
            f"that builder could write there again, so this run builds, publishes and reports "
            f"nothing more from {name}: its result is the state read before that Do. `pdca "
            f"sweep` reclaims any worktree this run left for it. Once what it named is checked "
            f"by hand, `pdca flow {iid}` builds it again.")


# -- the module's face: each answers for the run of the calling context ----------------------

def held(d: object) -> str | None:
    """Why nothing may be read from bundle ``d``: the current run holds it, or stopped it, or
    its record on disk holds it, in a run or outside one (:data:`UNFINISHED`, #1294); else
    None. No side effect, never raises: what cannot be answered answers held."""
    run = _RUN.get()
    why = None if run is None else run.cause(d)
    if why is None and unfinished.found(d) is not None:
        why = UNFINISHED
    return why


def unheld(paths: Iterable[Path]) -> list[Path]:
    """``paths`` — what a scan of the bundle root found — without each one that :func:`held`
    answers for: the current run holds or stopped it, or its record on disk holds it, in a run
    or outside one (#1297). No side effect, never raises for a path: one whose hold cannot be
    answered is left out."""
    return [p for p in paths if held(p) is None]


def holding() -> list[str]:
    """What the current run holds, sorted; ``[]`` outside a run or while it holds none."""
    run = _RUN.get()
    return [] if run is None else run.holding()


def scheduled() -> list[Path]:
    """Every bundle on the current run's schedule that it neither holds nor stopped; ``[]``
    outside a run. One that its record on disk holds is among them: the run scheduled it.
    No side effect."""
    run = _RUN.get()
    if run is None:
        return []
    with run._lock:
        members = run._members()
    return [d for d in members if run.cause(d) is None]


def scheduled_conflicts(d: Path, *, unread: bool = False
                        ) -> list[str] | tuple[str, ...] | None:
    """For a bundle the current run holds or stopped, the ``Conflicts with`` ids it was
    scheduled with (none if it never was; :data:`ANY` when its brief did not read then);
    None — read its brief — for any other bundle, or outside a run. ``unread``: that brief was
    to be read and cannot be, so these ids are given for a bundle the run does not hold too: one
    that its record on disk holds (#1297). No side effect."""
    run = _RUN.get()
    if run is None or not unread and run.cause(d) is None:
        return None
    try:
        edges = run.edges(d)
    except Exception:  # noqa: BLE001 — unanswerable: its edges are unknown
        edges = None
    return ANY if edges is None else list(edges[1])


def scheduled_deps(bp: object) -> list[str] | None:
    """For the brief ``bp`` of a bundle the current run holds or stopped, the prerequisite
    ids it was scheduled with (``Depends on``, ``Depends on (merged)``, ``Stacks on``), none
    when it never was or its brief did not read then: no question the run decides by reaches
    such a bundle, and what still asks (the end-of-run conflict advice, publish's squash
    warning) only words a line from it. None — read its brief — for any other bundle,
    outside a run, and for a brief stand-in that is no path and holds its text already read
    (``sizing.AprioriBrief``, which opens nothing). No side effect, never raises."""
    run = _RUN.get()
    if run is None or not isinstance(bp, (str, os.PathLike)):
        return None
    try:
        d = Path(os.fspath(bp)).parent
        if run.cause(d) is None:
            return None
        edges = run.edges(d)
    except Exception:  # noqa: BLE001 — no path to place: reading it fails as it did before
        return None
    return [] if edges is None else list(edges[0])


def capture(bundles: Iterable[Path]) -> None:
    """Record, for the current run, the edges of each of ``bundles`` its scheduler is about
    to level or hold (``waves.compute_waves``, ``waves.partition_schedulable``): read once,
    before a Do of the run can name it, and the edges every later question about it is
    answered from — a split child adopted after a naming included. Never raises."""
    with contextlib.suppress(Exception):
        run = _RUN.get()
        if run is not None:
            run.capture(bundles)


def named(d: Path, paths: Iterable[object]) -> None:
    """Hand what #1038 named in the Do of bundle ``d`` to the run driving it, the moment it
    is named — before the Do ends, however it ends. Outside a run: nothing. Never raises:
    names it cannot record hold every bundle but ``d``, and stop ``d``."""
    run = _RUN.get()
    if run is None:
        return
    try:
        run.name(d, list(paths))
    except Exception:  # noqa: BLE001 — unrecorded is unanswerable: held
        with contextlib.suppress(Exception), run._lock:
            run._everyone.add(d.name)
            run._stopped.setdefault(d.name, set()).add(_ROOT)


def unrestored(d: Path, summary: Path, *, on_disk: bool = False) -> None:
    """Hold bundle ``d`` for the rest of the current run, for :data:`UNRESTORED` (#710): its
    line names ``summary``. ``on_disk``: its record holds it for later commands too (#1296), so
    the line does not say otherwise. Outside a run: nothing, the caller stops on its own. Never
    raises: a bundle whose key cannot be worked out is held under its own name."""
    run = _RUN.get()
    if run is None:
        return
    key = d.name
    with contextlib.suppress(Exception):
        key = run._key(d) or key
    with run._lock:
        run._unrestored.setdefault(key, str(summary))
        if on_disk:
            run._on_disk.add(key)
    run.begin()


def read(d: object, s: str) -> None:
    """``state.state`` read ``s`` for ``d`` in the current run. Never raises."""
    with contextlib.suppress(Exception):
        run = _RUN.get()
        if run is not None:
            run.read(d, s)


def begin() -> None:
    """Begin each hold and stop of the current run not begun yet (``flow._advance_one``,
    once the beat that ran a Do returns: the naming moment). Never raises."""
    with contextlib.suppress(Exception):
        run = _RUN.get()
        if run is not None:
            run.begin()


def schedule(*, drive: MutableSequence[Path], waves: MutableSequence[MutableSequence[Path]],
             lists: Iterable[MutableSequence[Path] | None] = (),
             pushed: Collection[str] = ()) -> None:
    """Give the current run's hold its schedule: the drive set, the waves, and every other
    list of bundles the run keeps across waves (``lists``); ``pushed`` names the bundles
    whose branch the run pushed. A hold takes a bundle out of each, in place. Each bundle on
    it has its edges read now, before any Do of the run has run."""
    run = _RUN.get()
    if run is None:
        return
    with run._lock:
        run._drive, run._waves, run._pushed = drive, waves, pushed
        run._lists = [lst for lst in lists if lst is not None]
        members = run._members()
    run.capture(members)


def drives(fn: Callable) -> Callable:
    """Decorate a function that judges or drives one wave (``flow._runnable(cfg, wave,
    ...)``, ``flow._drive_wave(cfg, wave, ...)``): each bundle of the run's schedule has its
    edges read; each hold that has begun since the last beat takes its bundles out of the
    schedule, ``wave`` included, before the wave is judged or driven; and a hold that begins
    while it is driven takes them out of ``wave`` too."""
    @functools.wraps(fn)
    def drive(cfg, wave, *a, **kw):
        run = _RUN.get()
        if run is None:
            return fn(cfg, wave, *a, **kw)
        with run._lock:
            members = [*run._members(), *wave]
        run.capture(members)
        with _driving(run, wave):
            with contextlib.suppress(Exception):
                run.begin()
            return fn(cfg, wave, *a, **kw)
    return drive


@contextlib.contextmanager
def _driving(run: Run, wave: MutableSequence[Path]) -> Iterator[None]:
    with run._lock:
        run._driving.append(wave)
    try:
        yield
    finally:
        with run._lock:
            # By identity: two waves can compare equal (both pruned to []), and the one
            # left behind would be pruned in place of the live one.
            at = next((i for i, w in enumerate(run._driving) if w is wave), None)
            if at is not None:
                del run._driving[at]


def scoped(fn: Callable) -> Callable:
    """Decorate a flow run (``flow.flow_ids`` / ``flow.flow_batch``, and the body both call,
    ``flow._drive_and_act``; each ``(cfg, ..., holds=)``): a record of its own for the run,
    from its first read of a bundle to its return, gone then; then each hold in the results
    it returns and in its ``holds``. Called inside a run, it is part of that run: it shares
    the run's record and leaves the report to it."""
    @functools.wraps(fn)
    def run_scoped(cfg, *a, **kw):
        if _RUN.get() is not None:
            return fn(cfg, *a, **kw)
        run = Run(cfg.bundle_root)
        token = _RUN.set(run)
        try:
            results = fn(cfg, *a, **kw)
            run.begin()   # names a Do left outside a beat's return
        finally:
            _RUN.reset(token)
        with contextlib.suppress(Exception):   # a report never raises out of the run
            run.report(results, kw.get("holds"))
        return results
    return run_scoped
