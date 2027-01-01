"""The continuous orchestrator — Plan → Do → Check(gates → review → sign-off →
publish) → Act as one flow.

``flow`` drives a single issue; ``flow_batch`` handles the case where one Plan
session briefs several issues from the same documents: it plans them all, builds +
gates + reviews them all unattended, then walks the **cheap-first sign-off queue**
(:func:`queue.awaiting_signoff`) interactively, and runs Act once across the batch.

On an **accept** (the bundle reaches ``state.COMPLETE``) the flow runs **publish** —
the closing step of Check — which contributes the fix as a draft PR (``--no-publish``
to skip). When the leaves are stubbed (offline ``rehearse`` / CI) publish dry-runs, so
the continuous flow never pushes without a live model. Act is opt-in and runs last.

Control flow stays deterministic code: :mod:`driver` advances the state machine,
the gates gate, and the C6 accept-guard (in :func:`_signoff_and_apply`) governs
accept — models only fill leaf artifacts. Iteration is native (``iterate-do``
rebuilds; ``iterate-plan`` re-opens Plan) and bounded so a cycle can't spin forever.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import datetime
import json
import re
import sys
import threading
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import NamedTuple

from . import (act, assemble, autoiterate, brief, drive_claim, driver, gates, hold, integrate,
               lane, leaves, merge, merged, preflight, publish, queue, signoff, size_signal,
               sources, split, state, sweep, unfinished, waves)
from .config import Config


class PreflightError(RuntimeError):
    """A ``lanes > 1`` fan-out was refused because a declared per-lane preflight failed
    (issue #213) — the resources a lane's gates need aren't present, so the batch is not
    driven (it would only produce false-red bundles)."""


def _wave_pools(cfg: Config, runnable: list[Path]) -> bool:
    """True iff driving this wave's ``runnable`` bundles fans out across lanes — ``lanes > 1``
    AND more than one runnable bundle (``_beat_sweep`` takes the serial path, setting no
    ``$PDCA_LANE``, for a single bundle). Keyed on the RESOLVED runnable set, not the raw
    wave: a wave ``_runnable`` filters down to one bundle (e.g. one blocked on an unmerged
    out-of-batch prereq) never pools, so it must not trip the preflight (issue #213 / PR #214
    / PR #215 reviews)."""
    return cfg.lanes > 1 and len(runnable) > 1


def _isolate(d: Path, what: str, fn):
    """Run one bundle's step; contain any error so it can't kill the whole sweep.

    A leaf with Write/Bash can leave a bundle in any state (a deleted SUMMARY.md, a
    truncated check-gates.json); the deterministic spine treats every bundle file as
    possibly-absent. When a per-bundle step still raises, skip + flag *that* bundle
    and let the others proceed — never lose a batch's progress to one bad bundle
    (testbed issue #3). KeyboardInterrupt / SystemExit propagate (only ``Exception``
    is contained), so a human ^C still stops the run.

    The one way the run takes a step on one bundle, so the one place that step is not taken
    on a bundle the run holds (#1127, :mod:`hold`): None, with nothing run or read.
    """
    if hold.held(d) is not None:
        return None
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 — deliberately broad: isolate the bundle
        try:
            left = state.state(d)
        except Exception:  # noqa: BLE001 — even state-read must not raise here
            left = "unreadable"
        print(f"flow: {d.name} — {what} failed ({type(exc).__name__}: {exc}); "
              f"skipping this bundle (left {left})", file=sys.stderr)
        return None


# How many bundles one interactive sign-off session covers — bounds context + blast
# radius (a dropped session loses at most one chunk's un-applied decisions).
SIGNOFF_BATCH_SIZE = 5


def _signoff_chunks(bundles: list[Path], n: int) -> list[list[Path]]:
    """``bundles`` in sign-off sessions of up to ``n``, in order, but all names of one bundle, as
    a link to it is one, in the same session, beside the first of them: what the run may not do
    under one name it may not do under another (:func:`_open_signoff`), and it can only tell
    within a session (#1296). Only a bundle with more than ``n`` names makes a longer one."""
    same: dict[Path, list[Path]] = {}
    for d in bundles:
        same.setdefault(_real(d) or d, []).append(d)
    out: list[list[Path]] = []
    for names in same.values():
        if out and len(out[-1]) + len(names) <= n:
            out[-1] += names
        else:
            out.append(list(names))
    return out


# ----------------------------------------------------------------------------
# Shared: the deterministic record/transition for one already-decided bundle, and
# the single-issue "run the sign-off leaf then apply" convenience.
# ----------------------------------------------------------------------------
#: :func:`_apply_decision` outcome meaning "nothing was recorded, but the bundle was returned
#: to a state a later beat can act on". Distinct from ``None`` (nothing to do — stop) and from
#: ``"blocked"`` (C6 refused an accept — stop) precisely because the caller must NOT stop: the
#: bundle is mid-repair, and breaking would strand it one beat short of a fresh SUMMARY.
REASSEMBLE = "reassemble"


def _quarantine_summary(d: Path, today: str) -> Path | None:
    """Move a malformed ``SUMMARY.md`` aside so the bundle can reassemble; ``None`` on failure.

    Renamed rather than deleted: it may carry §6 boxes the human ticked, and it is the
    evidence about whichever leaf produced it. Date-stamped like ``revalidation-<date>.json``,
    with a counter so a second incident on the same day cannot overwrite the first.
    """
    for n in range(1, 100):
        suffix = "" if n == 1 else f"-{n}"
        dest = d / f"SUMMARY.malformed-{today}{suffix}.md"
        if dest.exists():
            continue
        try:
            (d / "SUMMARY.md").rename(dest)
        except OSError:
            return None
        return dest
    return None


def _repair_unsignable(d: Path, *, action: str, today: str, why: str) -> str | None:
    """Move an unsignable ``SUMMARY.md`` aside and drop the stale decision; the caller's
    return value.

    Leaving the file in place would NOT re-drive: with SUMMARY.md present the bundle sits at
    AWAITING_SIGNOFF, a HALTED state, so no beat reassembles it — the single-issue flow stops
    and the batch sweep re-presents the same unusable summary every pass until the budget
    runs out. Moving it aside drops the bundle to CHECKED, which the next beat rebuilds from
    the check artifacts.
    """
    unfinished.before_write(d)   # (#1294)
    (d / leaves.SIGNOFF_DECISION).unlink(missing_ok=True)
    kept = _quarantine_summary(d, today)
    where = f"kept as {kept.name}" if kept else "could not be moved aside"
    print(f"flow: {d.name} — decision '{action}' not recorded ({why}); unsignable "
          f"SUMMARY.md {where}; bundle returned to {state.state(d)} to reassemble",
          file=sys.stderr)
    return REASSEMBLE if kept else None


#: What :func:`_put_back_all` answers when §9 reads as it did before the sign-off session,
#: or there is no SUMMARY.md: the session's decision is applied as usual. Otherwise it is
#: :data:`REASSEMBLE` (the file was moved aside) or :data:`UNRESTORED`.
PUT_BACK = "put-back"
#: Neither put back nor moved aside: the run applies, publishes, folds and accepts nothing of
#: the bundle (#710), whatever ``state.state`` reads from disk.
UNRESTORED = "unrestored"
#: :func:`_apply_decision` outcome meaning "nothing was recorded, and the decision stays on
#: disk": the record of an unfinished gate run (#1294) kept the run from its first write to the
#: bundle, and a line has said so. The run does not try again. So too where the record of the
#: bundle's own sign-off session could not be written, or not removed (#1296); but with
#: SUMMARY.md moved aside by then, the decision is gone with it (:func:`_end_signoff`).
UNSETTLED = "unsettled"
#: What a line about an outcome found in §9 after a session says of it.
_NOT_BELIEVED = ("that outcome was not the driver's (only `signoff.record`, after the C6 guard, "
                 "records one), so it is not believed; if you recorded it with `pdca signoff` from "
                 "another shell while the session was open, sign off again")


class _Offered(NamedTuple):
    """One bundle that a sign-off session is offered (:func:`_open_signoff`)."""
    names: tuple[Path, ...]              # what the session has it by: itself, and a link to it
    before: str | None                   # its SUMMARY.md until then (:func:`_signoff_before`)
    window: unfinished.Window | None     # the record of that on disk; None for a stub sign-off


def _signoff_before(d: Path) -> str | None:
    """``d``'s SUMMARY.md before a sign-off session: what :func:`_put_back_all` restores §9 from
    once it ends (#710). None: there was none to read, so nothing shows what §9 was."""
    with contextlib.suppress(Exception):
        return (d / "SUMMARY.md").read_text(encoding="utf-8")
    return None


def _open_signoff(cfg: Config, bundles: list[Path], unsettled: set[str]
                  ) -> tuple[list[Path], dict[str, _Offered]]:
    """The last thing before a sign-off session over ``bundles``: record on disk, for each, what
    its §9 was before (#1296, :func:`unfinished.open_window`), so that a later command holds the
    bundle where this run dies before it has compared that itself. In one step that record takes
    the place of one an unfinished beat left. Returns those that the session may be offered, and
    by name what of each; the names of one bundle, as a link to it is one, share an entry. A bundle
    for which that fails, in whatever way, is not among them: it has a line for each of its names,
    and these go into ``unsettled``. The others go on. A stub sign-off starts no process, so there
    it is only the leftover record that goes, before the stub writes (#1294).

    An interrupt in here undoes it for all of them, as no session is started then: each record
    goes, and what stood there before is put back."""
    opened: list[unfinished.Window] = []
    # The `try` is around one call, as CPython can miss a ^C that lands where a loop in it jumps
    # back: what gets out of the loops in there lands here all the same.
    try:
        return _open_each(cfg, bundles, unsettled, opened)
    except BaseException:
        for window in opened:
            window.undo()
        raise


def _open_each(cfg: Config, bundles: list[Path], unsettled: set[str],
               opened: list[unfinished.Window]) -> tuple[list[Path], dict[str, _Offered]]:
    """:func:`_open_signoff`, but for the interrupt: each window is in ``opened`` from before its
    first record is written."""
    same: dict[Path, list[Path]] = {}      # the directory they lead to → a bundle's names
    for d in bundles:
        same.setdefault(_real(d) or d, []).append(d)
    offered: dict[str, _Offered] = {}
    for names in same.values():
        before, window = _signoff_before(names[0]), None
        try:
            if cfg.signoff.mode == "command":
                window = unfinished.open_window(
                    names[0], unfinished.signoff_entries(before), window=unfinished.SIGNOFF,
                    also=names[1:], opened=opened)
            elif not unfinished.may_write_all(names, "flow"):
                continue
        except Exception as exc:  # noqa: BLE001 — its own bundle's alone, as in `_isolate`
            why = (str(exc) if isinstance(exc, unfinished.Unrecorded) else
                   f"what its §9 is now could not be recorded on disk ({type(exc).__name__}: "
                   f"{exc}), so no session is started over it")
            for d in names:
                print(f"flow: {d.name} — not offered for sign-off: {why}.", file=sys.stderr)
            continue
        offered.update(dict.fromkeys((d.name for d in names),
                                     _Offered(tuple(names), before, window)))
    # In here, so that nothing is left to do between the records and the session.
    unsettled.update(d.name for d in bundles if d.name not in offered)
    return [d for d in bundles if d.name in offered], offered


def _put_back_all(offered: Mapping[str, _Offered], *, today: str) -> dict[str, str]:
    """:func:`_end_signoff` for each bundle a session was ``offered``, by name. Never raises: it
    runs in a ``finally``, where a raise would replace the session's own exception."""
    out: dict[str, str] = {}
    for one in offered.values():
        if one.names[0].name not in out:     # not once more for a bundle's other name
            out.update(dict.fromkeys((d.name for d in one.names), _end_signoff(one, today=today)))
    return out


def _end_signoff(one: _Offered, *, today: str) -> str:
    """The sign-off session over bundle ``one`` has ended: put §9 back
    (:func:`_put_back_signoff`), and then end its window (:func:`_open_signoff`). Its record goes
    once §9 reads as before or the file is aside, so before any decision is applied. It stays with
    a bundle that is :data:`UNRESTORED`, and holds that for every later command too: whatever §9
    reads then, unless §9 is all that is wrong (:func:`_only_section_9`). So is one in which it
    shows a difference that :func:`signoff.put_back_signoff` did not: a process the session left
    running can have written §9 once more, and in a bundle the session shut that one finds no
    SUMMARY.md (``Path.exists`` from Python 3.14 on). Where nothing differs, but the record cannot
    be removed, the run neither applies a decision nor reassembles the bundle beside it
    (:data:`UNSETTLED`).

    One answer for all the names of the bundle, with a line for each where the run stops at it:
    what it may not do under one, it may not do under another. §9 is put back under each, as the
    session can have made a link lead elsewhere."""
    after, what = PUT_BACK, ""
    for d in one.names:
        try:
            now, what = _put_back_signoff(d, one.before, today=today)
        except Exception as exc:  # noqa: BLE001 — not shown to be as before: apply nothing
            now, what = UNRESTORED, (f"could not {_PUTS_BACK} ({type(exc).__name__}: {exc}), nor "
                                     "move the file aside")
        after = after if now == PUT_BACK else now
        if after == UNRESTORED:
            break
    stays = "" if one.window is None else one.window.close(
        keep=after == UNRESTORED, only_9=lambda: _only_section_9(one, what))
    if after != UNRESTORED:
        if not stays:
            return after
        if one.window.stuck:
            stops, then = (("does not reassemble the bundle", "the bundle reassembles then")
                           if after == REASSEMBLE else
                           ("applies nothing of it", "a decision it left is applied then"))
            for d in one.names:
                with contextlib.suppress(Exception):
                    print(f"flow: {d.name} — the sign-off session has ended, and this run "
                          f"{stops}.{stays} Then re-run: {then}.", file=sys.stderr)
            return UNSETTLED
        what = "SUMMARY.md §9 cannot be shown to read as it did before the sign-off session"
        if len(one.names) > 1:
            what += f" under each name of the bundle ({', '.join(d.name for d in one.names)})"
    for d in one.names:
        _unrestored(d, what, stays, kept=one.window is not None and d.name not in one.window.unkept)
    return UNRESTORED


def _only_section_9(one: _Offered, what: str) -> bool:
    """Is §9 all that is wrong in SUMMARY.md, under each name of bundle ``one`` and at each path its
    records are of, after the sign-off session (:func:`signoff.only_signoff_differs`)? The session
    can have made a link lead elsewhere, and what it led to is held as well. Not where ``what``
    could not be done is to open a §6 row again: one that the session moved into §9 went as that
    was put back, so SUMMARY.md does not show it any more. Raises where one cannot be read."""
    before = one.before
    return before is not None and _OPENS_AGAIN not in what and all(
        signoff.only_signoff_differs(before, unfinished.read_summary(d))
        for d in dict.fromkeys((*one.names, *one.window.recorded())))


#: What :func:`_put_back_signoff` is to do, for a line that says it could not.
_PUTS_BACK = "put SUMMARY.md §9 back as it was before the sign-off session"
_OPENS_AGAIN = "open each §6 row again that the sign-off session hid"


def _put_back_signoff(d: Path, before: str | None, *, today: str) -> tuple[str, str]:
    """Once a sign-off session over ``d`` has ended, however it ended, make §9 read as it did
    before the session (ADR-0025, #710); :data:`PUT_BACK`, :data:`REASSEMBLE` or
    :data:`UNRESTORED`, the last with what could not be done.

    ``state.state`` reads COMPLETE straight from §9, and the session can write there. So an
    outcome it left in §9 — or one ``pdca signoff`` recorded from another shell while it was
    open, which cannot be told apart — is never believed: §9 is put back, and the decision in
    ``signoff-decision`` is then applied by :func:`_apply_decision` exactly as it would have
    been, with every §6 row the session only hid open again for C6. When §9 cannot be shown to
    read as before, the file is moved aside so the bundle reassembles, its decision dropped; when
    that fails too, the caller holds the bundle (:func:`_unrestored`).
    """
    summary = d / "SUMMARY.md"
    left, why, reopened, does = "", "", [], _PUTS_BACK
    changed: bool | None = None
    try:
        left = signoff.outcome_token(summary)
        # Read first: putting §9 back drops a §6 row the session moved into it.
        after = summary.read_text(encoding="utf-8") if summary.exists() else ""
        changed = signoff.put_back_signoff(summary, before)
        if changed is None:
            why = "it cannot be shown to read as it did"
        elif before is not None and summary.exists():
            does = _OPENS_AGAIN
            reopened = signoff.reopen_hidden_rows(summary, before, after)
    except Exception as exc:  # noqa: BLE001 — not shown to be as before
        changed, why = None, f"{type(exc).__name__}: {exc}"
    refused = changed is not False and left in signoff.VALID_OUTCOMES
    if refused:
        print(f"flow: {d.name} — the sign-off session ended with outcome '{left}' in SUMMARY.md "
              f"§9; {_NOT_BELIEVED}.", file=sys.stderr)
    if not why:
        if changed:
            print(f"flow: {d.name} — SUMMARY.md §9 put back as it was before the sign-off "
                  f"session; nothing written there since is kept.", file=sys.stderr)
        for row in reopened:
            print(f"flow: {d.name} — the sign-off session left this open §6 row where C6 does not "
                  f"read it, so it is open again: {row}", file=sys.stderr)
        return PUT_BACK, ""
    kept = _quarantine_summary(d, today)
    if kept is None:
        return UNRESTORED, f"could not {does} ({why}), nor move the file aside"
    # The file is aside already, so a decision that cannot be removed is no reason to hold the
    # bundle: it reassembles, and C6 guards that decision like any other.
    decision = "the session's decision dropped"
    try:
        (d / leaves.SIGNOFF_DECISION).unlink(missing_ok=True)
    except OSError as exc:
        decision = (f"the session's {leaves.SIGNOFF_DECISION} could not be removed "
                    f"({type(exc).__name__}: {exc}), so remove it by hand or it is applied to "
                    f"the reassembled summary")
    print(f"flow: {d.name} — could not {does} ({why}). SUMMARY.md kept as {kept.name}; {decision}; "
          f"the bundle goes back to be reassembled and signed off again."
          + ("" if refused else f" If a §9 in it holds an outcome, {_NOT_BELIEVED}."),
          file=sys.stderr)
    return REASSEMBLE, ""


def _unrestored(d: Path, what: str, stays: str, *, kept: bool) -> None:
    """Hold ``d`` for the rest of the run: on disk its SUMMARY.md may hold an outcome in §9 that the
    driver did not record, or hide an open §6 row. The line says ``what`` went wrong and names the
    file to repair, the record that holds the bundle for later commands too (#1296), and the ways
    out; or, where none does or it was not ``kept`` as it was to be, what the end of its window said
    (``stays``)."""
    summary = d / "SUMMARY.md"
    # First, as the run's own hold line says whether a record is there for later commands.
    held = kept and (unfinished.held_too(d) or stays)
    hold.unrestored(d, summary, on_disk=bool(held))
    with contextlib.suppress(Exception):
        print(f"flow: {d.name} — {what}: this run applies no decision to it "
              f"and will not publish, fold or accept it. Repair {summary} by hand"
              + (f".{held or stays}" if held or stays else
                 " (put §9 back as the driver assembled it, or move the file away so the bundle "
                 "reassembles) before any later command reads it."), file=sys.stderr)


@dataclasses.dataclass(frozen=True)
class _SameWave:
    """What an accept is checked against in a wave the fold runs after (#782,
    :func:`_same_wave_refused`). :func:`_drive_and_act` builds one for exactly the waves its
    non-dry ``held_out`` fold follows — not the last wave, publishing on, stack mode, a
    publisher that is not stubbed — and :func:`_drive_wave` hands it to both accept routes.
    ``wave``: the bundles that ``_drive_wave`` call drives (its ``runnable``); ``k``: the
    wave's index; ``folded_tips``: each target's tip this run last pushed (or carried), where
    the fold after the wave starts that target's line; ``batch``: the ids that name the
    run's line (:func:`integrate.integration_branch`)."""
    wave: tuple[Path, ...]
    k: int
    folded_tips: Mapping[tuple[str, str], str | None]
    batch: tuple[str, ...]


def _apply_decision(
    cfg: Config, d: Path, *, by: str, today: str, apply_now: bool,
    same_wave: _SameWave | None = None,
) -> str | None:
    """:func:`_record_decision`, with :data:`UNSETTLED` where the record of an unfinished gate
    run stops the first write that makes to the bundle (#1294): the line is out."""
    try:
        return _record_decision(cfg, d, by=by, today=today, apply_now=apply_now,
                                same_wave=same_wave)
    except unfinished.Unsettled as exc:
        print(f"flow: {exc}", file=sys.stderr)
        return UNSETTLED


def _record_decision(
    cfg: Config, d: Path, *, by: str, today: str, apply_now: bool,
    same_wave: _SameWave | None = None,
) -> str | None:
    """Record the bundle's written sign-off decision under the C6 guard.

    Reads the ``signoff-decision`` token a sign-off session (single or batch) left,
    records §9, and (if ``apply_now``) advances the transition. Returns the action
    applied, ``None`` if no decision / unrecordable, :data:`REASSEMBLE` if a malformed
    SUMMARY was moved aside so a later beat can rebuild it, or ``"blocked"`` if an accept
    was refused because §6 NEEDS-HUMAN is still open. Pure deterministic code — no leaf.

    ``same_wave`` (#782): the bundle is in a wave the fold runs after. An accept C6 lets
    through is then refused the same way — ``"blocked"``, the bundle left AWAITING_SIGNOFF
    with an open §6 row — when its change would conflict with a bundle of its wave already
    accepted, or when that check cannot complete (:func:`_same_wave_refused`). And an
    ``iterate-plan`` for a bundle with such a row still open is recorded in §9 but NOT
    applied in this run (:func:`_park_replan`): re-planned now, it would be rebuilt in this
    wave beside the bundle it was refused for. ``None`` (the single-issue flow, the last
    wave, a dry-run, ``--no-publish``, merge mode): C6 alone, as before.

    ``apply_now`` advances the bundle immediately (single-issue ``flow``). The batch
    sweep passes ``apply_now=False`` so an ``iterate-do`` does NOT rebuild on the spot —
    the human reviews the whole cheap-first queue first, and the next pass's build-all
    rebuilds. An ``iterate-plan`` re-open is applied **even then** (it only archives →
    UNPLANNED — no rebuild), so the next pass's serial Plan pre-pass re-plans it BEFORE
    those deferred rebuilds, not a pass later (issue #174). (``accept`` is final at
    ``record`` — ``state`` becomes COMPLETE without a re-drive.)
    """
    action = leaves.signoff_decision(d)
    if not action:
        print(f"flow: {d.name} — sign-off recorded no decision", file=sys.stderr)
        return None
    # The session must only write the decision + clear §6 — the driver owns the
    # transition. But an over-reaching leaf can clear the bundle's downstream
    # (deleting SUMMARY.md); don't let that crash the whole sweep. If there's no
    # SUMMARY.md to record into, the bundle isn't in a recordable state — drop the
    # stale decision and let the next build-all pass re-drive it.
    if not (d / "SUMMARY.md").exists():
        print(f"flow: {d.name} — decision '{action}' but no SUMMARY.md (bundle left "
              f"{state.state(d)}); skipping record, will re-drive", file=sys.stderr)
        unfinished.before_write(d)
        (d / leaves.SIGNOFF_DECISION).unlink(missing_ok=True)
        return None
    # BEFORE the C6 guard, deliberately. `open_needs_human` is the lenient side of
    # `_section`, so on a summary with no §6 heading it scans the whole document and can
    # return "blocked" for an accept — which would stop here and never reach the repair
    # below, stranding the bundle exactly as an unrepaired malformed summary does (#330
    # review). Whether the artifact can be written to at all is a property of the artifact,
    # not of the decision, so it is settled first. C6 is not weakened: reassembly rebuilds §6
    # from the review artifacts with every box unticked, so the guard fires on the next pass.
    problem = signoff.unrecordable(d / "SUMMARY.md")
    if problem:
        return _repair_unsignable(d, action=action, today=today, why=problem)
    if action == "accept" and accept_blockers(d):
        print(f"flow: {d.name} — cannot accept, §6 NEEDS-HUMAN still open (C6)", file=sys.stderr)
        return "blocked"
    # After C6, so the rows the human must clear are cleared first; before the record, so an
    # accept whose change would conflict with an accepted sibling's — or one whose check did
    # not complete — is refused, never recorded and undone (#782). The decision file stays,
    # as for a C6 refusal.
    if action == "accept" and same_wave is not None and _same_wave_refused(cfg, d, same_wave):
        return "blocked"
    # Read before anything below changes the bundle: an iterate-plan for a bundle that check
    # refused, its row still open, is parked to the next run (#782).
    park = (action == "iterate-plan" and same_wave is not None and _refusal_open(d))
    # The iterate rationale ("why rejected / what to change") rides §9 → the driver
    # folds it into the brief's carry-forward so the next iteration isn't blind.
    # §9's "Iteration delta" is a single line, so flatten a multi-line rationale.
    rationale = " ".join(leaves.signoff_rationale(d).split())
    try:
        signoff.record(d / "SUMMARY.md", action=action, by=by or cfg.author or "unknown",
                       date=today, delta=rationale)
    except ValueError as exc:
        # The `unrecordable` pre-check above catches the ordinary shapes; this stays as the
        # backstop for the ones only the write can detect (a §9 with no `- By / date:` field
        # to record the attribution in). Contained HERE rather than left to
        # `_isolate` because the single-issue flow has no `_isolate` around this call, and a
        # traceback would abandon the run instead of reporting one bad bundle.
        return _repair_unsignable(d, action=action, today=today, why=str(exc))
    # Driver-side capture of the session's carry-forward (issue #331). The rationale
    # lines below the token are the LIVE channel — the sign-off session writes them as
    # each decision is made — and the unlink below destroys the only full copy while §9
    # keeps a single flattened line. Captured for the iterate paths, where
    # driver._carry_forward_into_brief consumes and merges it (the registering and the
    # consuming of this channel ship together); the file is OUTSIDE the reviewer's
    # inputs and is archived with its attempt (state.DOWNSTREAM_OF_BRIEF).
    if action in ("iterate-do", "iterate-plan"):
        full = leaves.signoff_rationale(d)
        if full:
            (d / state.SESSION_CARRY).write_text(full + "\n", encoding="utf-8")
    (d / leaves.SIGNOFF_DECISION).unlink(missing_ok=True)
    # The one exception to applying an iterate-plan at once (#782): a bundle the same-wave
    # check refused, its row still open. §9 holds the decision; the next run applies it.
    if park:
        _park_replan(d, same_wave)
        return action
    # Apply now for single-issue flow; in the batch sweep apply an ``iterate-plan`` re-open
    # too — it only archives → UNPLANNED (no rebuild), so it can't interrupt the cheap-first
    # queue review, and the next pass's Plan pre-pass then re-plans it BEFORE the deferred
    # iterate-do rebuilds (issue #174). ``iterate-do`` (a headless rebuild) stays deferred.
    if apply_now or action == "iterate-plan":
        driver.run_issue(d, cfg)  # COMPLETE | ITERATE_* → re-loop (iterate-plan: archive → UNPLANNED)
    return action


def accept_blockers(d: Path) -> list[str]:
    """The open §6 rows that refuse an accept (C6) — read the same way on every accept path.

    There are two, and both take their C6 check from here: :func:`_apply_decision` (every
    ``flow`` sign-off — single, batch, a decision already recorded in the bundle) and
    ``cli._signoff`` (``pdca signoff <id> --accept``). While the CLI ran a check of its own,
    the ledger rule below held on one path and not the other.

    Before reading §6 it puts an unreadable deferred-findings ledger (#409) into §6 as an open
    row. Assembly already renders that row when the ledger is unreadable at assembly time;
    this covers a ledger that became unreadable AFTER the SUMMARY was assembled, whose
    findings the SUMMARY on disk may not carry — whether or not auto-iterate is on, since a
    ledger written by an earlier run outlives the setting that wrote it. A row the human has
    already ticked is their clearance and is left alone, as C6 honours every other tick.

    The row is written to, and C6 read from, the same §6: the one ``assemble`` wrote, never a
    ``## 6. NEEDS-HUMAN`` block a leaf quoted into §5 (``signoff._needs_human_section``).
    Read from the quote, a block of ticked rows passed an accept over open rows below it.

    The settled round (#1040) refuses before §6 is read, from the files alone: a gate row
    still ``pending``, the marker of a settling run that did not finish, or a ``patch.diff``
    that is not the snapshot the round's rows ran on (``gates.settle_blockers``). No tick
    waives one. Each is also put into §6 as above, so the human reads why and what to run; a
    mismatch can arise after assembly, so only this read can carry it there.
    """
    problem = autoiterate.ledger_problem(d)
    if problem and signoff.ensure_needs_human_item(d / "SUMMARY.md",
                                                  autoiterate.UNREADABLE_LEDGER_ITEM):
        print(f"{d.name} — {problem}; added it to §6 NEEDS-HUMAN", file=sys.stderr)
    unsettled = gates.settle_blockers(d)
    for why in unsettled:
        if signoff.ensure_needs_human_item(d / "SUMMARY.md", why):
            print(f"{d.name} — {why}; added it to §6 NEEDS-HUMAN", file=sys.stderr)
    open_items = signoff.open_needs_human(d / "SUMMARY.md")
    # Each blocker once: as its open §6 row while that row is open, bare once it is ticked.
    shown = {" ".join(it.removeprefix("- [ ]").split()).casefold() for it in open_items}
    return [w for w in unsettled if " ".join(w.split()).casefold() not in shown] + open_items


def _same_wave_refused(cfg: Config, d: Path, same_wave: _SameWave) -> bool:
    """Whether bundle ``d``'s accept is refused because its change would conflict with a
    bundle of its own wave already accepted, or because that check could not complete (#782)
    — refused as C6 refuses one: an open §6 row, the bundle left AWAITING_SIGNOFF, so it is
    not published, and nothing is accepted on a check that did not complete.

    The siblings are the bundles of ``same_wave.wave`` that are COMPLETE now and have a patch
    on ``d``'s target (:func:`_same_wave_siblings`); with none, nothing is checked and the
    accept goes on. "Would conflict" is the fold's own rule, in the fold's order, on the
    commits publish would push, merged onto the line the fold after the wave starts from
    (:func:`integrate.same_wave_clash`). A sibling publish can never push (its would-be
    commit cannot be built where publish cuts it) is no partner: that check leaves it out
    and names it on stderr, and nothing here records it. A row already there and ticked for
    that same conflict is the human's override, as C6 honours every tick: the accept goes on,
    and the fold holds one of the two (#674). A check that does not complete — whatever
    failed but a sibling's own unbuildable commit, the integration worktree left broken
    included — refuses with a row of its own, whose tick means only "run the check again"
    (:func:`_refuse_unchecked`). Neither row is a Check artifact: both live in SUMMARY §6
    alone, so a SUMMARY reassembled later drops them and the next accept checks again."""
    try:
        siblings = _same_wave_siblings(d, same_wave)
        if not siblings:
            return False
        target = publish._resolve_target(d)[:2]
        clash = integrate.same_wave_clash(cfg, d, siblings,
                                          tip=same_wave.folded_tips.get(target),
                                          batch=same_wave.batch)
    except Exception as exc:  # noqa: BLE001 — a check that did not complete never accepts
        return _refuse_unchecked(d, exc)
    if clash is None:
        return False
    return _refuse_conflict(d, same_wave, *clash)


def _same_wave_siblings(d: Path, same_wave: _SameWave) -> list[Path]:
    """The accepted siblings ``d``'s accept is checked against (#782): each other bundle of
    the same :func:`_drive_wave` call's wave that is COMPLETE now and has a patch on ``d``'s
    own ``(repo, base)`` target — what the fold carries (:func:`integrate._fold_candidates`)
    — in name order. Nothing else: a finished id the pre-wave carry put on the line is part
    of the line the check merges onto, never a sibling. Empty when ``d`` has no patch or no
    target: the fold carries nothing of it."""
    mine = integrate._fold_candidates([d])
    if not mine:
        return []
    target = mine[0][1:3]
    others = sorted((s for s in same_wave.wave
                     if s.name != d.name and state.state(s) == state.COMPLETE),
                    key=lambda p: p.name)
    return [s for s, repo, base, _slug, _ref in integrate._fold_candidates(others)
            if (repo, base) == target]


def _same_wave_conflict_row(d: Path, partners: list[str], files: list[str]) -> str:
    """The §6 row of a same-wave conflict (#782): keyed by its kind, the partners and the
    files alone, so the same conflict found again is the same row."""
    ids = ", ".join(p.removeprefix("issue_") for p in partners)
    return (f"same-wave conflict: {d.name}'s change conflicts with "
            f"{_conflict_partners(partners)}, accepted in its own wave, in {', '.join(files)} "
            f"— not accepted, so it is not published. Either declare "
            f"`Conflicts with: {ids}` in its brief and iterate-plan it (`pdca signoff "
            f"{d.name.removeprefix('issue_')} --iterate-plan`, or in its sign-off session): "
            f"the next `pdca flow` run re-plans it, so start that run once "
            f"{_on_your_base(partners)}; or tick this row and accept it again to "
            f"publish it anyway, and the fold holds one of them out of its line")


def _same_wave_unchecked_row(d: Path) -> str:
    """The §6 row of a same-wave check that could not complete (#782): keyed by its kind
    alone — never by what failed, which stderr says — so every failure of it is one row."""
    return (f"same-wave conflict check could not complete for {d.name} — not accepted, as "
            f"nothing is accepted on a check that did not complete (stderr says what "
            f"failed). Fix that, then tick this row and accept it again to run the check "
            f"again: a tick here never accepts it without the check")


def _on_your_base(partners: list[str]) -> str:
    """``issue_10's change is on your base`` / ``the changes of issue_10, issue_12 are on your
    base`` — when a re-planned bundle can be started (#782). Never a partner's PR: the
    partner's publish may have failed, so it may have none (the 2026-11-04 ruling)."""
    if len(partners) == 1:
        return f"{partners[0]}'s change is on your base"
    return f"the changes of {', '.join(partners)} are on your base"


def _row_state(summary: Path, row: str) -> str:
    """``"open"`` / ``"ticked"`` / ``""`` (absent) for ``row`` in the §6 C6 reads, matched as
    :func:`signoff.ensure_needs_human_item` matches a row."""
    want = " ".join(row.split()).casefold()

    def has(rows: list[str]) -> bool:
        return any(" ".join(r[len("- [ ]"):].split()).casefold() == want for r in rows)

    if has(signoff.open_needs_human(summary)):
        return "open"
    return "ticked" if has(signoff.cleared_needs_human(summary)) else ""


def _refuse_conflict(d: Path, same_wave: _SameWave, partners: list[str],
                     files: list[str]) -> bool:
    """Refuse bundle ``d``'s accept for a same-wave conflict with ``partners`` in ``files``
    (#782): add the row saying so to §6, record the refusal for :func:`_drive_wave`, say so
    on stderr. False — the accept goes on — only when that row is there and ticked: the
    human's override."""
    row = _same_wave_conflict_row(d, partners, files)
    summary = d / "SUMMARY.md"
    signoff.ensure_needs_human_item(summary, row)
    why = (f"same-wave conflict: its change conflicts with {_conflict_partners(partners)}, "
           f"accepted in wave {same_wave.k}, in {', '.join(files)}")
    if _row_state(summary, row) == "ticked":
        print(f"flow: {d.name} — {why}; accepted anyway, as its §6 row for that is ticked: "
              f"the fold after wave {same_wave.k} holds one of them out of its line (#674)",
              file=sys.stderr)
        return False
    ids = ", ".join(p.removeprefix("issue_") for p in partners)
    step = (f"declare `Conflicts with: {ids}` in {d.name}'s brief and iterate-plan it (`pdca "
            f"signoff {d.name.removeprefix('issue_')} --iterate-plan`, or in its sign-off "
            f"session): the next `pdca flow` run re-plans it, so start that run once "
            f"{_on_your_base(partners)}; or tick its §6 row and accept it again to "
            f"publish it anyway")
    _write_refusal(d, {"kind": "conflict", "row": row, "why": why, "step": step,
                       "partners": partners, "files": files, "offered": 0})
    print(f"flow: {d.name} — cannot accept: {why}; added that to §6 NEEDS-HUMAN, and it is "
          f"not published. To go on: {step}.", file=sys.stderr)
    return True


def _refuse_unchecked(d: Path, exc: Exception) -> bool:
    """Refuse bundle ``d``'s accept because the same-wave check could not complete (#782),
    whatever failed — a fetch, a would-be commit, the integration worktree left broken. No
    fallback lets it through: always True. The row is keyed by kind alone
    (:func:`_same_wave_unchecked_row`), so a second failure with other words is the same
    row; added if missing, and RE-OPENED if the human had ticked it
    (:func:`signoff.reopen_needs_human_item`) — that tick asked for this retry, which failed
    too. What failed goes to stderr only, the first failure of its chain included
    (:func:`_failure`). A broken tree does not stop the run here, which would leave the
    accepted siblings unpublished: the fold after the wave stops on it, as before, if it is
    still broken then."""
    row = _same_wave_unchecked_row(d)
    summary = d / "SUMMARY.md"
    if signoff.ensure_needs_human_item(summary, row):
        how = "added that to §6 NEEDS-HUMAN"
    elif signoff.reopen_needs_human_item(summary, row):
        how = ("re-opened its §6 row: the tick asked for the check again, and it did not "
               "complete again")
    else:
        how = "its §6 row stays open"
    why = "the same-wave conflict check could not complete"
    step = (f"fix what failed, then tick its §6 row and accept {d.name} again to run the "
            f"check again")
    _write_refusal(d, {"kind": "unchecked", "row": row, "why": why, "step": step,
                       "partners": [], "files": [], "offered": 0})
    broken = isinstance(exc, (integrate.IntegrationTreeError, integrate._LineBroken))
    print(f"flow: {d.name} — cannot accept: {why} ({_failure(exc)}); nothing is accepted on "
          f"a check that did not complete; {how}."
          + (" The integration worktree was left in a state it could not put back: the fold "
             "after this wave stops the run on it if it still is." if broken else "")
          + f" To go on: {step}.", file=sys.stderr)
    return True


def _failure(exc: BaseException) -> str:
    """What failed, on one line (#782): ``exc``'s words — an
    :class:`integrate.IntegrationError`'s message, else the error's type and words — and,
    when ``exc`` was raised while an earlier error was (a reset that failed after a failed
    step, at any depth), the error that chain started with (``integrate._first_of``), unless
    ``exc``'s words already end with it (``integrate._put_back_after`` adds them)."""
    def words(e: BaseException) -> str:
        said = " ".join((str(e) or "").split())
        return said if isinstance(e, integrate.IntegrationError) else (
            f"{type(e).__name__}: {said}" if said else type(e).__name__)

    text = words(exc)
    first = integrate._first_of(exc)
    if first is not exc:
        key = " ".join(str(getattr(first, "cause", None) or first).split())
        if not key or key not in text:
            text += f"; what failed first: {words(first)}"
    return text


def _write_refusal(d: Path, record: dict) -> None:
    """Write bundle ``d``'s refused-accept record (#782, ``state.SAME_WAVE_REFUSAL``). One
    that cannot be written is left out: the bundle is then offered a session every pass, as
    after a plain C6 refusal. So is one an unfinished gate run's record would take for a row's
    (#1294)."""
    if not unfinished.may_write(d, "flow", only=(state.SAME_WAVE_REFUSAL,)):
        return
    with contextlib.suppress(OSError):
        (d / state.SAME_WAVE_REFUSAL).write_text(json.dumps(record, indent=2) + "\n",
                                                 encoding="utf-8")


def _refusal(d: Path) -> dict | None:
    """Bundle ``d``'s refused-accept record (#782), or None: none, or one that does not
    read as one (a hand-edited file is no record)."""
    try:
        rec = json.loads((d / state.SAME_WAVE_REFUSAL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not (isinstance(rec, dict)
            and all(isinstance(rec.get(k), str) for k in ("row", "why", "step"))
            and type(rec.get("offered")) is int):
        return None
    return rec


def _refusal_open(d: Path) -> bool:
    """Whether bundle ``d`` has an open §6 row of the same-wave check (#782): its refusal
    record's row is there, unticked."""
    rec = _refusal(d)
    try:
        return rec is not None and _row_state(d / "SUMMARY.md", rec["row"]) == "open"
    except Exception:  # noqa: BLE001 — a bundle that cannot be read has no open row here
        return False


def _session_offered(d: Path) -> None:
    """Count, in ``d``'s refused-accept record, one sign-off session it was offered that ran
    (#782): :func:`_drive_wave` calls this only once ``run_signoff_batch`` returned, so a
    session that raised is not counted. No record: nothing to count."""
    rec = _refusal(d)
    if rec is not None:
        _write_refusal(d, {**rec, "offered": rec["offered"] + 1})


def _parked(d: Path) -> bool:
    """Whether the wave offers bundle ``d`` no more sign-off sessions (#782): the same-wave
    check refused its accept, the wave has offered it a session since, and it is still
    AWAITING_SIGNOFF with that refusal's row open — the session recorded nothing that
    settles it. A row the human ticked, or a new refusal (its count back at none), leaves it
    offered; a plain C6 refusal has no record and is offered every pass, as before."""
    rec = _refusal(d)
    if rec is None or rec["offered"] < 1:
        return False
    try:
        return state.state(d) == state.AWAITING_SIGNOFF and _refusal_open(d)
    except Exception:  # noqa: BLE001 — a bundle that cannot be read is not parked
        return False


def _park_replan(d: Path, same_wave: _SameWave) -> None:
    """Park bundle ``d``'s iterate-plan to the next run (#782). §9 has recorded it, so the
    bundle is ITERATE_PLAN; it is not archived or re-planned here: the waves are set when
    the run starts, so it would be rebuilt in this wave, beside the bundles it was refused
    for, and checked again. The marker (``state.SAME_WAVE_PARKED``) keeps :func:`_drive_wave`
    from building it and from waiting on it. The next run that drives it applies the
    iterate-plan and re-plans it before it sets anything from its brief (:func:`_unpark`),
    so the new brief sets that run's waves. A marker that cannot be written parks nothing:
    the bundle is then re-planned in this run, as before."""
    try:
        (d / state.SAME_WAVE_PARKED).write_text(f"wave {same_wave.k}\n", encoding="utf-8")
    except OSError:
        return
    print(f"flow: {d.name} — iterate-plan recorded, but not applied in this run: its accept "
          f"was refused by the same-wave check and that §6 row is still open, so re-planned "
          f"now it would be rebuilt in wave {same_wave.k} and checked again. The next `pdca "
          f"flow` run that drives it re-plans it first, so its new brief sets that run's "
          f"waves.", file=sys.stderr)


def _unpark(cfg: Config, d: Path) -> bool:
    """Apply bundle ``d``'s iterate-plan an earlier run parked (#782, :func:`_park_replan`)
    as a run takes it on, before that run plans anything: the attempt archived
    (``driver.run_issue``), so ``d`` is UNPLANNED and the run's Plan step re-plans it before
    the run reads its brief — for its wave (``waves.compute_waves``), a merged prerequisite
    it waits for (#647, :func:`_runnable`) and a base of its own (#727,
    :func:`_bundle_bases`). True iff ``d`` is UNPLANNED now for that reason.

    The marker is removed only once ``d`` is UNPLANNED. A re-open that fails (``run_issue``
    raised, which :func:`_isolate` reports) leaves ``d`` ITERATE_PLAN with its marker, so it
    stays parked: this run does not re-plan, build or wait on it (:func:`_replan_parked`), as
    in the run that parked it, and the next run that drives it tries again. Removed
    before the re-open, a failed one left ``d`` ITERATE_PLAN with no marker, and the wave's
    build then re-planned and rebuilt it in a wave its OLD brief had set — what the park
    exists to prevent. A marker on a bundle that is no longer ITERATE_PLAN when the run takes
    it on (its iterate-plan applied another way since) is just removed; nothing in a held
    bundle is changed (#1294). The caller holds ``d``'s claim (#565)."""
    if state.state(d) == state.HELD:
        return False
    marker = d / state.SAME_WAVE_PARKED
    if not marker.exists():
        return False
    if state.state(d) != state.ITERATE_PLAN:
        with contextlib.suppress(OSError):
            marker.unlink()
        return False
    print(f"flow: {d.name} — applying the iterate-plan an earlier run recorded and parked "
          f"(its accept was refused by the same-wave check): re-opening it for Plan before "
          f"this run sets its waves", file=sys.stderr)
    _isolate(d, "re-opening for Plan", lambda: driver.run_issue(d, cfg))
    left = state.state(d)
    if left != state.UNPLANNED:
        if left == state.ITERATE_PLAN:
            print(f"flow: {d.name} — not re-opened for Plan, so its iterate-plan stays parked: "
                  f"this run does not re-plan, build or publish it, and the next `pdca flow` "
                  f"run that drives it tries again", file=sys.stderr)
        return False
    with contextlib.suppress(OSError):
        marker.unlink()
    return True


def _replan_unparked(cfg: Config, bundles: list[Path], *, csv: str | None,
                     claims: drive_claim.Run | None) -> list[Path]:
    """``bundles`` with each iterate-plan an earlier run parked among them applied
    (:func:`_unpark`) and re-planned in ONE Plan session over those (#782) — for the intake
    paths with no Plan pre-pass of their own: :func:`flow_batch`'s sweep and a split's
    adopted children (:func:`_adopt_split_children`). :func:`flow_ids` un-parks its ids
    before its own pre-pass instead, which re-plans them with the rest. Called once the run
    holds their claims (#565) and before anything is levelled from their briefs. One the
    planner leaves UNPLANNED has no brief: named, let go and left out, as an intake path
    leaves out any bundle with no brief. A Plan session that raises leaves them all so, and
    never stops the run — adoption can call this after earlier waves have published. One
    whose re-open fails stays in, parked (:func:`_unpark`): the run neither builds nor waits
    on it."""
    reopened = [d for d in bundles if _unpark(cfg, d)]
    if not reopened:
        return bundles
    ids = [d.name.removeprefix("issue_") for d in reopened]
    try:
        leaves.do_plan_batch(cfg, csv, ids=ids)
    except Exception as exc:  # noqa: BLE001 — one failed Plan session never stops the run
        print(f"flow: the Plan session re-planning {', '.join(d.name for d in reopened)} "
              f"failed ({type(exc).__name__}: {exc})", file=sys.stderr)
    left = [d for d in reopened if state.state(d) == state.UNPLANNED]
    for d in left:
        print(f"flow: {d.name} — no brief.md after its re-plan, NOT driven (brief it at Plan, "
              f"then `pdca flow {d.name.removeprefix('issue_')}`)", file=sys.stderr)
        if claims is not None:
            claims.release(d)
    return [d for d in bundles if d not in left]


def _replan_parked(d: Path) -> bool:
    """Whether bundle ``d``'s iterate-plan is parked to the next run (#782,
    :func:`_park_replan`): the marker is there and it is still ITERATE_PLAN."""
    try:
        return (d / state.SAME_WAVE_PARKED).exists() and state.state(d) == state.ITERATE_PLAN
    except Exception:  # noqa: BLE001 — a bundle that cannot be read is not parked
        return False


def _settled(d: Path) -> bool:
    """Whether the wave has done all it will for bundle ``d``, which is not terminal (#782):
    parked after its one more session (:func:`_parked`), or its iterate-plan parked to the
    next run (:func:`_replan_parked`)."""
    return _parked(d) or _replan_parked(d)


def _same_wave_starts(wave: list[Path]) -> None:
    """Ready the refused bundles of a wave for this run (#782), before anything is built: a
    refused-accept record (``state.SAME_WAVE_REFUSAL``) has its count of sessions set back
    to none, not deleted. So each run offers a refused bundle one session, then names it
    with its step (:func:`_parked`); deleted, a later run would offer it one every pass. A
    parked iterate-plan is applied earlier, as the run takes the bundle on (:func:`_unpark`)."""
    for d in wave:
        rec = _refusal(d)
        if rec is not None and rec["offered"]:
            _write_refusal(d, {**rec, "offered": 0})


def _report_same_wave(wave: list[Path]) -> None:
    """At the end of a wave, one stderr line per bundle of it the wave has done all it will
    for (#782, :func:`_settled`), and that it is not published — never the pass budget,
    which is not why it stopped: one parked after its one more session, with why its accept
    was refused and the step; one whose iterate-plan is parked, with when it is re-planned."""
    for d in wave:
        rec = _refusal(d)
        if _parked(d) and rec is not None:
            print(f"flow: {d.name} [{state.AWAITING_SIGNOFF}] — not accepted: {rec['why']}; "
                  f"the sign-off session it was offered since recorded nothing that settled "
                  f"it, so this run offers it no more and it is NOT published. To go on: "
                  f"{rec['step']}.", file=sys.stderr)
        elif _replan_parked(d):
            why = f": {rec['why']}" if rec is not None else ""
            print(f"flow: {d.name} [{state.ITERATE_PLAN}] — not accepted{why}; its sign-off "
                  f"chose iterate-plan, which this run does not apply, so it is NOT "
                  f"published. The next `pdca flow` run that drives it re-plans it first.",
                  file=sys.stderr)


#: :func:`_apply_recorded_decision` outcome meaning "the bundle carries no decision, so it
#: still owes a sign-off session". Deliberately distinct from every other outcome, because
#: only this one may open a session: ``None`` means a decision WAS on disk but could not be
#: recorded (the bundle was repaired / dropped to a state a later beat re-drives — asking
#: again would ask about an artifact that no longer exists), :data:`REASSEMBLE` likewise,
#: and ``"blocked"`` is the one case that DOES fall through (C6 refused an accept).
UNDECIDED = "undecided"


def _apply_recorded_decision(
    cfg: Config, d: Path, *, by: str, today: str, apply_now: bool,
    same_wave: _SameWave | None = None,
) -> str | None:
    """Consume the decision the bundle **already carries**, before any session is offered.

    Read-before-asking (issue #453). ``signoff-decision`` is a bundle file, so it is
    durable, un-consumed *input* to the driver — not an in-process by-product of the
    session that wrote it. A run that dies between the leaf's write and the apply (a ``^C``:
    :func:`_isolate` deliberately does not contain ``KeyboardInterrupt``) leaves that
    decision orphaned on disk with §9 unrecorded and the bundle still AWAITING_SIGNOFF.
    Every later pass and every later run then re-presents it, opens a **fresh session for a
    bundle the human already judged**, and that session's write destroys their decision.
    The state of an issue *is* the files in its bundle (:mod:`state` module docstring) —
    a file read only through the variable of the call that produced it is not state.

    Returns :data:`UNDECIDED` when there is nothing recorded (the caller must ask); anything
    else is :func:`_apply_decision`'s own outcome, so the callers keep the single
    C6-guarded record/transition path and handle ``REASSEMBLE`` / ``"blocked"`` / ``None``
    exactly as they already do after a session. Never silent: an apply with no session
    names the bundle and the action on stderr — printed AFTER the apply, and only when the
    decision was genuinely recorded. ``_apply_decision`` returns the action itself in that
    one case and a sentinel in every other, and ``leaves.VALID_DECISIONS`` holds none of the
    sentinels, so ``outcome == action`` IS "it was applied" and cannot collide with a token
    named after one. Announced up front instead, the notice claimed an outcome nothing had
    decided yet, and each of the other outcomes is a later step withdrawing it one line
    later: the C6 accept-guard refuses and a fresh session follows (:func:`_apply_decision`),
    or the record is dropped / the summary repaired and the bundle goes back to reassemble
    (:func:`_repair_unsignable`). Those paths stay reported — each already prints its own
    line naming this bundle and this action — but they must not be reported as an apply.

    ``same_wave`` is handed to :func:`_apply_decision` (#782): an accept recorded before the
    session is checked against the bundle's wave exactly as one written in it.
    """
    action = leaves.signoff_decision(d)
    if not action:
        return UNDECIDED
    outcome = _apply_decision(cfg, d, by=by, today=today, apply_now=apply_now,
                              same_wave=same_wave)
    if outcome == action:
        print(f"flow: {d.name} — applied the '{action}' sign-off decision already recorded "
              f"in the bundle; no new session", file=sys.stderr)
    return outcome


def _signoff_and_apply(
    cfg: Config, d: Path, *, by: str, today: str, apply_now: bool = True
) -> str | None:
    """Single-issue: apply the decision the bundle already carries (issue #453); only when
    there is none — or when C6 refuses it, so the human genuinely must come back — run the
    interactive sign-off leaf and apply the decision it writes."""
    applied = _apply_recorded_decision(cfg, d, by=by, today=today, apply_now=apply_now)
    if applied not in (UNDECIDED, "blocked"):
        return applied
    # What the session leaves in §9 is never believed (#710): §9 is put back however the
    # session ends, a raise or ^C included, before anything reads it. If this run is killed
    # first, the record of what §9 was says so (#1296); without that there is no session.
    over, offered = _open_signoff(cfg, [d], set())
    if not over:
        return UNSETTLED
    try:
        leaves.run_signoff(d, cfg)
    finally:
        after = _put_back_all(offered, today=today)[d.name]
    if after != PUT_BACK:
        return after
    return _apply_decision(cfg, d, by=by, today=today, apply_now=apply_now)


def _maybe_auto_iterate(
    cfg: Config, d: Path, *, by: str, today: str, apply_now: bool
) -> bool:
    """Rebuild without asking while Check still finds implementation work (#264, #409).

    Returns True iff the bundle was routed to ITERATE_DO. HUMAN findings beside the IMPL ones
    do not stop it: ``autoiterate.write_decision`` defers them to the ledger, and assembly
    returns them to §6 at handover — all but a review or gate that gave no verdict, which the
    next Check runs again (``autoiterate.defer``). Every other outcome — auto-iterate off,
    the bundle not halted at AWAITING_SIGNOFF, a decision already recorded in the bundle and
    not yet consumed, a §6 with no IMPL item (empty, or HUMAN only), the size backstop's
    item, the per-bundle budget spent, or a deferred ledger it cannot read — returns False
    and leaves the bundle exactly where it was, for the human.

    Deliberately routed through the existing ``_apply_decision`` rather than calling
    ``signoff.record`` directly: §9 then stays authored solely by ``signoff.record``, and the
    C6 accept-guard stays on the accept path even though this decision can only ever be
    ``iterate-do``. ``by="auto-iterate"`` attributes §9 to the driver, not to a human who
    never looked.

    Not in ``driver.advance``: its contract is to STOP at AWAITING_SIGNOFF, it has no
    ``by``/``today``, and ``_beat_sweep_serial`` loops with no pass cap — an auto-iterate
    firing from inside a beat would have no budget to bound it.
    """
    if not cfg.auto_iterate or state.state(d) != state.AWAITING_SIGNOFF:
        return False
    # Never author a decision over one this driver did not write (issue #453).
    # ``autoiterate.write_decision`` below is unconditional, so a `signoff-decision` still on
    # disk — an earlier session's call, orphaned when that run died before the driver applied
    # it — would be silently replaced by an `iterate-do` the human never gave. Declining also
    # spends no budget on a bundle that is already decided: the sign-off paths apply it.
    recorded = leaves.signoff_decision(d)
    if recorded:
        print(f"flow: {d.name} — not auto-iterating: a '{recorded}' sign-off decision is "
              f"already recorded in the bundle, waiting to be applied", file=sys.stderr)
        return False
    try:
        items = assemble.collect_needs_human(d, cfg)
    except (OSError, ValueError) as exc:
        # An over-reaching leaf can clear a bundle's downstream (a deleted / truncated
        # check-gates.json). Never let that crash the single-issue flow, which — unlike the
        # wave sweep — has no `_isolate` around this: decline to auto-iterate and let the
        # ordinary sign-off path deal with the bundle.
        print(f"flow: {d.name} — cannot classify Check findings ({type(exc).__name__}: {exc}); "
              f"not auto-iterating", file=sys.stderr)
        return False
    if not autoiterate.eligible(items):
        # The loop has exactly two stops while implementation work remains (#409): the size
        # backstop here and the hard cap below. Say WHY when it was the size backstop
        # (#324). It fires at 2 rounds while `max_auto_iters` defaults to 3, so it
        # deliberately stops the loop with a round still nominally available — and an
        # operator who set that number and sees the loop halt early has to be able to read
        # the reason, or their setting simply appears not to work. Every other decline is a
        # §6 with no implementation work at all, which the human is about to read anyway.
        for item in items:
            if size_signal.is_size_item(item.text):
                print(f"flow: {d.name} — not auto-iterating: {item.text}",
                      file=sys.stderr)
                break
        return False
    spent = autoiterate.count(d)
    if spent >= cfg.max_auto_iters:
        print(f"flow: {d.name} — auto-iterate budget spent ({spent}/{cfg.max_auto_iters}); "
              f"handing the implementation findings to the human", file=sys.stderr)
        return False
    try:
        autoiterate.write_decision(d, items)
    except (autoiterate.DeferredLedgerUnreadable, unfinished.Unsettled) as exc:
        # Raised before any budget is spent or decision written. Rebuilding now would
        # archive this SUMMARY while the ledger could not record its HUMAN findings, so hand
        # over instead. The unreadable-ledger row blocks accept: assembly renders it, and
        # `accept_blockers` adds it if the ledger broke after assembly. (Or an unfinished gate
        # run's record keeps the run from writing to the bundle, #1294. The sign-off that comes
        # next then names it, once. A bundle that is held gets none, so its line is said here.)
        if not isinstance(exc, unfinished.Unsettled) or state.state(d) == state.HELD:
            print(f"flow: {d.name} — not auto-iterating: {exc}", file=sys.stderr)
        return False
    impl = sum(1 for item in items if item.kind == assemble.IMPL)
    held = len(autoiterate.deferrable(items))
    rerun = sum(1 for item in items if item.no_verdict)
    deferred = (f"; {held} finding(s) needing human judgment deferred to handover "
                f"({autoiterate.DEFERRED_FILE})" if held else "")
    rechecked = (f"; {rerun} row(s) about this Check's own run left for the next Check to "
                 "re-check" if rerun else "")
    print(f"flow: {d.name} — auto-iterate {spent + 1}/{cfg.max_auto_iters}: rebuilding for "
          f"{impl} implementation-level finding(s){deferred}{rechecked}", file=sys.stderr)
    return _apply_decision(cfg, d, by="auto-iterate", today=today,
                           apply_now=apply_now) == "iterate-do"


def _maybe_run_act(cfg: Config, today: str, *, any_complete: bool) -> None:
    """Run the Act beat after a flow only when it's *due* by cadence (issue #109).

    Act is a cross-cycle beat that yields a real delta only once enough cycles have
    frozen to show a pattern, so auto-running it after every small flow spends an
    interactive leaf on insufficient signal. Run it only when ``act_cadence`` cycles have
    frozen SINCE the last Act (counted from a durable marker, so it holds across separate
    flow invocations — five one-bundle flows trip it on the fifth). Below the threshold,
    skip with a hint; ``--no-act`` (``do_act=False``) still forces skip upstream.
    """
    if not any_complete:
        return
    held = hold.holding()
    if held:
        # Act, and the cadence check before it, read every frozen bundle as it stands
        # (``act.frozen_bundles``): a held one too (#1127).
        print(f"flow: Act not run — this run holds {', '.join(held)} (each hold line says "
              f"why), and Act and its cadence check would read it as it stands. Once each is "
              f"checked by hand, run `pdca act`.", file=sys.stderr)
        return
    if act.act_due(cfg):
        leaves.run_act(cfg, today)
    else:
        n = act.cycles_since_review(cfg)
        print(f"flow: Act skipped — {n} cycle(s) frozen since the last Act "
              f"(cadence {cfg.act_cadence}); run `pdca act log` when the backlog is "
              f"worth a review.", file=sys.stderr)


def _plan_if_unplanned(cfg: Config, d: Path, csv: str | None) -> bool:
    """If the bundle has no brief, run the (single) Plan leaf. Return True if planned."""
    if state.state(d) != state.UNPLANNED:
        return True
    leaves.do_plan(d, cfg, csv)
    if state.state(d) == state.UNPLANNED:
        print(f"flow: Plan produced no brief.md in {d}", file=sys.stderr)
        return False
    return True


# ----------------------------------------------------------------------------
# Single-issue flow.
# ----------------------------------------------------------------------------
def flow(
    cfg: Config,
    issue_id: str,
    *,
    csv: str | None = None,
    do_publish: bool = True,
    do_act: bool = False,
    by: str = "",
    today: str | None = None,
    max_iters: int | None = None,
) -> str:
    """Drive one issue through the whole cycle; return its final state.

    **Not a CLI route** (issue #468). ``pdca flow <id>`` and ``pdca flow <id> <id>`` both go
    through :func:`flow_ids` and the one results map it returns; this is the single-bundle
    library driver (used by the offline slices, which inject a per-bundle
    ``leaves.run_signoff`` the wave path does not call). Anything that must report or exit
    on a bundle's disposition belongs on ``flow_ids`` — a state STRING cannot carry the
    per-id map both CLI shapes derive their report and exit code from, and giving one shape
    its own drive path is exactly the asymmetry #468 removed. ``cli._flow`` calling this
    again is a regression a test pins (``test_flow_entrypoint_parity``).

    For the same reason this does **not** adopt the children of a split (#469): adoption
    lives once on the shared wave path (:func:`_drive_and_act`), which every CLI shape and
    ``flow_batch`` reach, and a second copy here — driving a bundle that is not in a
    ``wave_list`` and keeps no run-scoped budget — is precisely the divergence #468 removed
    and #449 spent five iterations chasing. A caller that wants a split driven wants
    ``flow_ids([id])``.

    ``max_iters`` defaults to ``cfg.max_passes`` (``[driver].max_passes``). Exhausting it
    with the bundle still iterating is NOT silent (issue #260) — the ``for``/``else`` names
    it with a resume hint. The ``break`` paths are the ordinary halts (COMPLETE, a human
    stop, a blocked accept), which report themselves."""
    max_iters = cfg.max_passes if max_iters is None else max_iters
    d = cfg.bundle(issue_id)
    today = today or datetime.date.today().isoformat()

    for _ in range(max_iters):
        if not _plan_if_unplanned(cfg, d, csv):
            break
        if driver.run_issue(d, cfg) != state.AWAITING_SIGNOFF:
            break  # reached COMPLETE, or halted somewhere the human must look at
        # Implementation-only findings? Rebuild without spending the human's attention
        # (#264). The `for` bounds this, and so does the per-bundle auto budget.
        if _maybe_auto_iterate(cfg, d, by=by, today=today, apply_now=True):
            continue
        applied = _signoff_and_apply(cfg, d, by=by, today=today)
        if applied == REASSEMBLE:
            # A malformed SUMMARY was moved aside; the bundle is back at CHECKED. Loop so
            # this pass's `run_issue` rebuilds §1–8 and offers sign-off again, rather than
            # stopping one beat short of a usable summary. Bounded by `max_iters` like every
            # other retry here, and reassembly is deterministic code, so it cannot spin.
            continue
        if applied == UNRESTORED:
            return state.HELD   # on disk it may read COMPLETE: nothing below reads it (#710)
        if applied in (None, "blocked", UNSETTLED):
            break
        if state.state(d) == state.COMPLETE:
            break
    else:  # loop ran to exhaustion — the bundle never reached a halt of its own
        _warn_abandoned([d], why=f"iteration budget exhausted after {max_iters} iteration(s); "
                                 f"raise [driver].max_passes / PDCA_MAX_PASSES / --max-passes")

    final = state.state(d)
    if do_publish and final == state.COMPLETE:
        # Closing step of Check. Dry-run when the publisher leaf is stubbed (offline
        # rehearse / CI) so the flow never pushes without a live model. A real failure
        # is LOUD (#97) — never silently leave a COMPLETE bundle unpublished.
        rc = publish.publish(cfg, issue_id, dry_run=cfg.publisher.mode == "stub",
                             by=by, today=today, skip_if_no_target=True)
        if rc and not unfinished.said(d, rc):   # by publish's own line (#1297)
            print(f"flow: issue_{issue_id} is COMPLETE but publish did not complete "
                  f"(rc {rc}) — NOT published; run `pdca publish {issue_id}`.", file=sys.stderr)
    _sweep_quietly(cfg, [d])  # publish/freeze boundary — reclaim footprint (#297)
    if do_act:
        _maybe_run_act(cfg, today, any_complete=(final == state.COMPLETE))
    return final


# ----------------------------------------------------------------------------
# The unattended band: advance every bundle through Do + Check (docs 09), **one beat at
# a time across the wave** — all Dos, then all Checks, then all SUMMARY assembles —
# mirroring the batched Plan (one session) and sign-off (chunked sessions), instead of
# driving each bundle end-to-end before the next (issue #104). This is **ordering only**:
# every per-bundle leaf, its worktree (#94) and the reviewer sandbox (#75) stay intact —
# the beats are just synchronised, never merged into one shared session.
# ----------------------------------------------------------------------------
def _advance_one(cfg: Config, d: Path) -> bool:
    """Advance bundle ``d`` by ONE beat (``driver.advance``), isolated; return whether its
    file-state changed = it progressed. A raising leaf is contained → state unchanged →
    ``False``, so the bundle drops out of the sweep (a later ``_drive_and_act`` pass
    re-drives it) and no round can spin forever. Progress is the termination condition.

    Its return is the naming moment (#1127): a Do this beat ran that named other bundles, or
    the bundle root, as changed handed the names to the run before it ended, however it
    ended (``leaves._after_builder``), so each hold begins here (:func:`hold.begin`)."""
    before = state.state(d)
    _isolate(d, "build/check", lambda: driver.advance(d, cfg))
    hold.begin()
    return state.state(d) != before


def _running(d: Path) -> bool:
    """True while the bundle is still inside the unattended Do+Check band (not halted) —
    i.e. PLANNED / BUILT / CHECKED / ITERATE_* — so the beat sweep keeps advancing it."""
    return state.state(d) not in state.HALTED


def _build_all(cfg: Config, bundles: list[Path]) -> None:
    """Beat-synchronise one wave through Do+Check to AWAITING_SIGNOFF / COMPLETE.

    A serial Plan pre-pass runs first (an ``iterate-plan`` may have re-opened a bundle to
    UNPLANNED, and the Plan leaf is **interactive** — it must never enter the sweep/pool).
    Then advance one beat per still-running bundle per round until nothing progresses:
    serial by default, or fanned across ``cfg.lanes`` workers when configured. Every bundle
    in a wave is eligible — the wave holds only mutually-independent work
    (:func:`waves.compute_waves`), so there is no in-wave dependency to gate on; a prior
    wave's accepted work has already been folded onto the base this wave builds on.
    """
    # Serial Plan pre-pass — the interactive Plan beat must never enter the sweep/pool.
    for d in bundles:
        _isolate(d, "plan", lambda d=d: _plan_if_unplanned(cfg, d, None))
    if cfg.lanes <= 1 or len(bundles) <= 1:
        _beat_sweep_serial(cfg, bundles)
    else:
        _beat_sweep_pooled(cfg, bundles)


def _beat_sweep_serial(cfg: Config, bundles: list[Path]) -> None:
    """Round-robin one beat per still-running bundle (sort-by-name) until no bundle
    progresses — so the wave advances all Dos, then all Checks, then all assembles. A
    bundle whose beat raises drops out (isolated); progress is the termination condition."""
    while True:
        progressed = False
        for d in bundles:
            if _running(d) and _advance_one(cfg, d):
                progressed = True
        if not progressed:
            return


def _beat_sweep_pooled(cfg: Config, bundles: list[Path]) -> None:
    """Pooled beat sweep: each round fans one beat across ``min(lanes, n)`` lane-pinned
    workers, then **joins (a barrier per beat)** before the next round.

    Each bundle is pinned to a **stable lane slot for the whole sweep**, so its per-cycle
    worktree (#94, keyed by slot) is the same across its Do and Check beats even though
    beats are in different rounds — a bundle must not change slots between beats. The
    conflict map (#36) still serialises any two bundles that name each other in
    ``Conflicts with``; within a wave that map is normally empty (conflicts are split into
    separate waves by :func:`waves.compute_waves`), so the pool fans freely."""
    conflicts = waves.conflict_map(cfg, bundles)
    n_lanes = min(cfg.lanes, len(bundles))
    slot_of: dict[str, int] = {}  # bundle name → its fixed lane slot (worktree affinity)
    while True:
        eligible = [d for d in bundles if _running(d)]
        if not eligible:
            return
        if not _run_beat_round_pooled(cfg, eligible, conflicts, slot_of, n_lanes):
            return  # nothing progressed (all failing) — leave for a later pass


def _run_beat_round_pooled(
    cfg: Config, eligible: list[Path], conflicts: dict[str, set[str]],
    slot_of: dict[str, int], n_lanes: int,
) -> bool:
    """Advance each eligible bundle exactly ONE beat this round, ≤ ``n_lanes`` at a time,
    never two conflicting bundles concurrently; join all before returning. Returns whether
    any bundle progressed."""
    for d in eligible:  # assign a stable slot on first sight (round-robin), keep it after
        slot_of.setdefault(d.name, len(slot_of) % n_lanes)
    by_slot: dict[int, list[Path]] = {}
    for d in eligible:
        by_slot.setdefault(slot_of[d.name], []).append(d)

    inflight: set[str] = set()
    progressed = [False]
    cond = threading.Condition()

    def run_slot(slot: int, ds: list[Path]) -> None:
        lane.set_current(slot)
        for d in ds:
            with cond:  # hold off while a conflicting bundle is advancing on any slot
                while not conflicts[d.name].isdisjoint(inflight):
                    cond.wait()
                inflight.add(d.name)
            changed = False  # if _advance_one raises, the finally must not UnboundLocalError
            try:
                # Still running, asked as the serial sweep asks it: one beat of a bundle
                # queued behind another on this slot may have ended its run (#1127).
                changed = _running(d) and _advance_one(cfg, d)
            finally:
                with cond:
                    if changed:
                        progressed[0] = True
                    inflight.discard(d.name)
                    cond.notify_all()

    # Each lane runs in a copy of the run's context, so what the run keeps there (its hold,
    # #1127) is the lane's too: a thread otherwise starts with an empty one.
    threads = [threading.Thread(target=contextvars.copy_context().run, args=(run_slot, s, ds),
                                name=f"pdca-lane{s}")
               for s, ds in by_slot.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return progressed[0]


def _sweep_quietly(cfg: Config, bundles: list[Path]) -> None:
    """Reclaim the harness's worktree/build footprint at the end of a run (issue #297).

    Runs only after every lane thread has joined (the callers sit past the drive loops),
    so it never races a live Do. Best-effort by contract: a sweep failure must never
    fail a run that already produced its results — one stderr summary, never a raise.
    """
    try:
        lines = sweep.sweep(cfg, bundles)
        if lines:
            print(f"flow: footprint sweep — {len(lines)} action(s) "
                  f"([driver].sweep_worktrees = {cfg.sweep_worktrees}):", file=sys.stderr)
            for line in lines:
                print(f"  {line}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 — teardown must never fail the run
        print(f"flow: footprint sweep failed ({type(exc).__name__}: {exc}); "
              "run `pdca sweep` manually", file=sys.stderr)


def _publish_said(d: Path, unsettled: set[str] | None, *, rc: int = 1,
                  pushed: bool = False) -> bool:
    """Whether publish did not complete for bundle ``d`` (``rc``) with the record of an unfinished
    beat in its way, whatever it stopped for, or with a push that it could not record
    (``unfinished.said``, #1297). The line for that is then out, and sends nobody to `pdca publish`:
    that refuses until the bundle is released, and the push can be done. ``d`` joins ``unsettled``,
    so it fails the run whatever state it reads: it does not only wait for a publish, as one on no
    PR does."""
    if not unfinished.said(d, rc):
        return False
    if unsettled is not None:
        unsettled.add(d.name)
    why = ("its branch was pushed, but publish.json could not be written"
           if rc == unfinished.UNWRITTEN else
           "the record of an unfinished beat is in the way of its publish, and its branch was "
           f"{'' if pushed else 'not '}pushed")
    print(f"flow: {d.name}{unfinished.short(d)} — {why}; see its `publish:` line above.",
          file=sys.stderr)
    return True


def _publish_bundle(cfg: Config, d: Path, *, by: str, today: str,
                    texts_prevalidated: publish.Texts | bool = False,
                    unsettled: set[str] | None = None) -> bool:
    """Publish one COMPLETE bundle (Check's closing step), isolated so a single failure
    can't abort the batch (testbed #3); a non-zero return is loud, never silent (#97).
    ``texts_prevalidated`` (#295 review): the wave pre-pass already drafted + T4-gated
    the texts, so publish runs mechanics-only (no second T4 run mid-wave), on those it
    passed (#1297).

    Returns whether this call pushed the bundle's branch, so the wave fold has it to merge
    (#593). Read off ``publish.json``: both publish paths write it only once every step,
    the push included, has succeeded — also when ``gh pr create`` then fails (rc 1, e.g. an
    iterated bundle whose old draft PR is still open), and that pushed branch is folded. So
    True iff, after the call, the record exists and either did not exist before it or its
    ``st_mtime_ns`` changed. An earlier run's record, which an iterate keeps, never counts,
    nor does a call that raised (``_isolate`` logged it): that errs toward holding. Nor does
    a push whose record could not be written, as no fold finds its branch (#1297).

    ``unsettled``: the run's names of bundles that it had to stop at for the record of an
    unfinished beat, to which this adds ``d`` where publish did (:func:`_publish_said`)."""
    before = _record_mtime(d)
    rc = _isolate(d, "publish", lambda: publish.publish(
        cfg, d.name.removeprefix("issue_"),
        dry_run=cfg.publisher.mode == "stub", by=by, today=today, skip_if_no_target=True,
        texts_prevalidated=texts_prevalidated))
    after = _record_mtime(d)
    pushed = after is not None and after != before and rc != unfinished.UNWRITTEN
    # rc None ⇒ _isolate already logged an exception
    if rc not in (0, None) and not _publish_said(d, unsettled, rc=rc, pushed=pushed):
        iid = d.name.removeprefix("issue_")
        # A bundle none mode refuses (an edge that can never land on its base, #844, or a
        # target base another bundle's record names, #927) is refused again by a bare re-run,
        # so the line gives the refusal itself, with its way out: publish printed nothing of it
        # when an earlier step of publish (its texts) stopped it first. The run's no-PR hold
        # repeats it.
        try:
            refusal = publish.none_base_refusal(cfg, d)
        except Exception:  # noqa: BLE001 — the line's wording never fails the run
            refusal = ""
        step = (f"`pdca publish {iid}` refuses it as it stands: "
                f"{refusal.removeprefix('publish: ').rstrip('.')}" if refusal
                else f"run `pdca publish {iid}`")
        print(f"flow: {d.name} is COMPLETE but publish did not complete (rc {rc}) — NOT "
              f"published; {step}.", file=sys.stderr)
    return rc is not None and pushed


def _record_mtime(d: Path) -> int | None:
    """``publish.json``'s ``st_mtime_ns``, or None when there is none — to tell a record the
    publish call just wrote from one an earlier run left (#593)."""
    try:
        return (d / "publish.json").stat().st_mtime_ns
    except OSError:
        return None


# ----------------------------------------------------------------------------
# Shared multi-bundle driver: compute waves → per wave (drive → cheap-first sign-off →
# publish → fold onto the integration branch the next wave builds on) → Act once (docs 09).
# ----------------------------------------------------------------------------
@hold.drives
def _runnable(cfg: Config, wave: list[Path], batch_names: set[str], *,
              held: set[str] | frozenset[str] = frozenset(),
              requested: Collection[str] | None = None,
              hold_unmerged: bool = False,
              unpushed: Collection[str] = frozenset(),
              conflicts: Mapping[str, Collection[str]] | None = None,
              conflict_held: Mapping[str, Collection[str]] | None = None,
              lines: Mapping[tuple[str, str], tuple[str, str | None]] | None = None,
              on_line: Collection[str] | None = None,
              unbuilt: Collection[str] = frozenset(),
              merge_notes: Mapping[tuple[str, str, str], str] | None = None,
              merge_busy: Collection[tuple[str, str, str]] = frozenset(),
              noted: set[str] | None = None,
              rerun: integrate.Rerun | None = None,
              unmerged_holds: dict[str, list[str]] | None = None,
              accepted_now: Collection[str] = frozenset(),
              pushed: Collection[str] = frozenset()
              ) -> list[Path]:
    """Drop a wave bundle whose declared prerequisite isn't ready to build on top of.

    A prerequisite that is not COMPLETE on disk (archived ``completed/`` too, #171) is never
    ready, whichever field names it — e.g. a prereq DISCONTINUED earlier never gets there,
    and its dependent is skipped loudly. A prerequisite **in this run's batch** is carried
    into the dependent's base by the wave fold once it reaches COMPLETE (it sits in an
    earlier wave), so COMPLETE is the bar. An in-batch prerequisite named in ``held``
    (bundle dir names, #593) is not ready either: it is COMPLETE, but this run pushed no
    branch of it (its texts or its publish failed before the push), so the fold has nothing
    of it to carry — or, in merge mode, a wave boundary held it out of the merge for the same
    reason (#864) — or a fold held its branch out of the line for a conflict with a bundle
    of its own wave (#674) — its dependents are held while the rest of the run goes on. A
    prerequisite **outside this batch** (a prior run's) is gated on its COMPLETE state —
    **except** an out-of-batch ``Depends on (merged)`` prereq, which keeps its stricter #107
    merge-gate (#186): nothing in *this* run carries an out-of-batch prereq's diff into the
    base (a finished named id aside, below), and COMPLETE means only "a draft PR was
    opened", so a dependent built on a COMPLETE-but-unmerged base would miss the
    prerequisite. It must wait until the PR is genuinely merged into the DEPENDENT's target
    base — its repo and branch (``publish._resolve_target``), not just some branch
    (``merged.merged_into``, #647) — a later ``pdca flow`` run then picks it up. With
    ``hold_unmerged`` (publishing on, not a dry-run, #647; in merge mode too, #839) a plain
    ``Depends on`` prerequisite the run was NOT asked for — not in ``requested`` (bundle dir
    names; ``None``: ``batch_names``) — waits the same way when a line would carry it (a
    non-empty patch and a usable target, ``integrate._fold_candidates``): no line of this run
    does. Either way the dependent is named on ONE stderr line, with what to do: in stack
    mode, for a prerequisite squash- or rebase-merged into that base whose record never counts
    as merged there (:func:`_uncounted_squash`, #626), to drop the edge, since no wait ends
    that hold, and, when the bundle is cut from a line of this run that lacks the merge
    (:func:`_line_lacks_merge`), to delete that line too, since with the edge gone nothing
    checks it. Where no such line was judged (no recorded tip, the carry or fold failed, the
    line was not trusted, a re-gate red or with no verdict, #1060) but a re-run may continue
    one — the bundle is on the run's line by any seam, or held for a prerequisite this run
    left unbuilt — it is told that line was not checked, and to delete it if it is there,
    held for anything else or not (#911).
    "Not judged" and "not on the line" are separate facts. It is told the same
    of the line of a re-run naming a prerequisite it is told to name, which is another line.
    The lines it names are those of the re-run the run's advice prescribes (#912): ``rerun``,
    the run's record of it (:class:`integrate.Rerun`; ``None``: one of the batch asked for,
    for this call alone), read as it stands when the line prints — the batch without every id
    a line asks to re-issue without, on every target, naming none of the ids a line asks to
    name, then all of them (:func:`integrate.rerun_lines`). It names each line such a re-run
    may build the bundle on: the bundle is on a line now, or held for something else with no
    line judged, or it has an edge to a bundle of that re-run's batch
    (:func:`_rerun_puts_on_line`). The run's own line, judged for it, is that re-run's only
    when no line asks to leave an id out: then the judgement above stands for it, and any
    other re-run's line is named. A line that asks to name ids records them, and, on each
    base where a line of the run asked an edge dropped, names the line of the re-run naming
    them, which nothing checks for that merge (:func:`integrate.lines_unchecked`).
    ``merge_notes`` is not ``None`` in merge mode (#839), where the run has no line at all, so
    no prerequisite is on one: a plain ``Depends on`` one waits whether or not the run was
    asked for it, whatever its brief says, unless it ships nothing. It maps ``(prerequisite,
    repo, base)`` to what the pre-wave merge found (:func:`_merge_prereqs`); the line gives
    that, or the way out the prerequisite's record leaves (:func:`_merge_way_out`), never a
    line's. ``merge_busy`` is those of its keys whose prerequisite that step could not claim
    (another live run holds it, or no claim can be recorded): nothing has judged it, so
    whatever its record says it holds the dependent on a line of its own, with no ``gh`` read
    and no way out read off the record. A merge counts only when the prerequisite's record
    shows its PR was published from the ``patch.diff`` it holds now (``merged.merged_into``,
    #865). One whose record counts for d's base but carries a digest of another patch (or a
    patch that cannot be read) is an older attempt, whatever its PR's state: no merge of that PR
    and no carry of its branch puts the accepted patch under d. In stack mode d is then named on
    its own line with the step that can release it, to re-publish that prerequisite (closing an
    open PR first, or rebuilding it on the base first when a merged older attempt changed the
    same lines), never to name it in the run or to wait for that PR; in merge mode
    :func:`_merge_way_out` gives the same step. A record with no digest at all is counted as
    before, noted once per prerequisite in ``noted`` (:func:`_note_no_digest`; ``None``: each
    time). A dependent with no usable target of its own (publish skips it) has no base to
    wait for: no #647 hold, and its ``Depends on (merged)`` keeps #186's answer — any merge
    counts, but not one of an older attempt. A finished named
    id (an id the run was asked for that an earlier run finished, #646) is carried onto the
    line before wave 0 when it is clean (:func:`_carry_finished`); when it is not, it is
    named in ``held``, and a bundle whose plain ``Depends on`` names it is not ready (a
    ``Stacks on`` edge to it is not held). A bundle tied by a ``Conflicts with`` edge
    (``conflicts``, either direction: :func:`waves.conflict_map` of the run's live bundles)
    to one in ``unpushed`` — accepted, but no branch pushed this run (#593) — is held the
    same way (#629): the scheduler put it in a later wave so it builds on a line holding
    that bundle's work, and no line of this run does. It is named on its own stderr line,
    not as a prerequisite, and told to wait until that bundle's PR merges into its own
    base: a re-run's carry (:func:`_carry_finished`) starts only from a plain ``Depends
    on`` edge, never a ``Conflicts with`` one, so a re-run before then can build it on a
    base without that work. ``conflict_held`` (#674) maps each bundle a fold of this run held
    out of the line, for a conflict with bundles of its own wave, to those bundles. A bundle
    tied by a ``Conflicts with`` edge to one of them is held the same way, for the same
    reason — one stderr line per such bundle, naming the conflict — and waits until that
    bundle, rebuilt on a base holding them, has its PR merged. ``unbuilt`` (#738) names each
    bundle this run held before building it, because its own base could not be built
    (:func:`_bundle_bases`): it never completes, so a prerequisite edge to it is not ready
    as above, and a bundle tied to it by a ``Conflicts with`` edge is held the same way as
    a partner of ``unpushed``, for the same reason — one stderr line per such partner,
    naming it — and waits until that bundle is built (once what its own hold line names is
    fixed) and its PR merges into its own base. A skipped bundle never completes, so its
    own dependents fall out of later waves the same way (the skip cascades).

    ``lines`` maps a target ``(repo, base)`` to the run's line for it — ``(branch, the tip
    the run recorded)`` — once the run has folded (or carried) that target. ``on_line``
    names the bundles built on that line — those a seam keeps there (#727, the answer
    :func:`_base_plans` gives) — and ``None`` is every bundle, as where none gets a base of
    its own. Such a d is cut from the line, not from the freshly fetched base (#655), and
    within a run the line does not follow the base: only a re-run's carry merges the base
    into a line it continues, before wave 0 (#893). So for it an out-of-batch prerequisite
    judged merged into d's base above counts only when the line has its work: the commit its
    PR merge put on the base, or the PR's head, which the carry may have put on the line
    (:func:`_line_lacks_merge`). Else d is held, named on ONE stderr line with the line's
    tip and the way out. Where the line is known to lack it: a re-run with the same ids,
    which brings the line up to date with the base before wave 0 and builds d once the line
    has the merge, or, where that run reports the refresh dropped, the step its warning
    gives (or deleting the line on origin). Where it is not known to: once the run ends,
    delete the line on origin, then re-run, since a re-run whose carry finds the line
    continues it and may hold d again. Any other d — on a
    base of its own (:func:`integrate.build_bundle_base`) or on the real base — is built
    from the base as fetched, so the line is not read (#729): the base as this check
    fetches it, failing closed, must have the merge (:func:`_base_lacks_merge`), since Do
    and Check refresh it only best-effort. Else d is held, named on ONE stderr line. A
    target with no line (or no recorded tip: a dry-run) is judged as before.

    Under ``[driver].wave_mode = "none"`` (#844) no line exists, and every prerequisite, in
    the batch or out of it and whichever field names it, is judged by :func:`_none_prereqs`
    instead of all of the above, once, before d is built: d is built only once each one's
    accepted work has merged into d's own target base and the base as fetched has it, and each
    prerequisite that stops it gets its own stderr line. ``unmerged_holds`` is the run's
    ``"unmerged"`` holds (bundle name → the prerequisites it waits for): d joins it when every
    cause that stops it is a wait for a merge, so the run exits 3, and an in-batch
    prerequisite in it holds its own dependents the same way, down a chain. Any other cause
    leaves d out of it, so the run exits 1. A prerequisite this run accepted
    (``accepted_now``) is judged with ``pushed``, the bundles whose publish pushed this run,
    as the no-PR check judges it at the end of the run (:func:`_no_pr`)."""
    asked = set(requested) if requested is not None else set(batch_names)
    none_mode = cfg.wave_mode == "none"
    rerun = rerun if rerun is not None else integrate.Rerun(sorted(asked))
    in_merge_mode = merge_notes is not None
    unpushed_set = set(unpushed)
    unbuilt_set = set(unbuilt)
    views: dict[str, Path | str] = {}   # repo → its fetched checkout, or why not (#655)
    lacks: dict[tuple[str, str, str], tuple[str, bool] | None] = {}  # (prereq, repo, ref)
    runnable: list[Path] = []
    for d in wave:
        # A `Conflicts with` partner the fold left out (#629): its work is on no line.
        partners = (sorted(set(conflicts.get(d.name, ())) & unpushed_set)
                    if conflicts and unpushed_set else [])
        # … or held out for a conflict with a bundle of its own wave (#674): on no line either.
        clashed = (sorted(set(conflicts.get(d.name, ())) & set(conflict_held))
                   if conflicts and conflict_held else [])
        # … or held before it was built, its own base not buildable (#738): never built.
        unbuilt_partners = (sorted(set(conflicts.get(d.name, ())) & unbuilt_set)
                            if conflicts and unbuilt_set else [])
        bp = d / "brief.md"
        deps = waves.declared_deps(bp) if bp.exists() else []
        merged_deps = set(brief.depends_on_merged(bp)) if deps else set()
        plain_deps = set(brief.depends_on(bp)) if deps else set()
        # "Merged" means merged into d's OWN target (#647) — none usable: ("", "").
        repo, base = (publish._resolve_target(d)[:2]
                      if deps or partners or clashed or unbuilt_partners else ("", ""))
        targeted = bool(repo and base)
        unmet: list[str] = []
        unmerged: list[str] = []   # COMPLETE, but not merged into d's base: wait (#647)
        off_line: list[tuple[str, str, bool]] = []  # merged, not on d's line (#655)
        off_base: list[tuple[str, str, bool]] = []  # merged, not on the base as fetched (#729)
        carryable: list[str] = []  # … of those, ones a line of d's target would carry
        squashed: list[tuple[str, str]] = []   # … not those: merged there, never counted (#626)
        stale: list[tuple[str, str, bool]] = []  # … of those, not on d's line: off_line's shape
        unjudged = False                         # … of those, no line was judged for d
        unchecked = False                        # … d is on a line now, and it was not judged
        judged = False                           # … d is on a line now, and it was (#912)
        older: list[tuple[str, str]] = []  # … not those: their PR is another patch's (#865)
        busy: list[str] = []       # could not be claimed before wave 0, so not judged (#839)
        # None mode (#844): every prerequisite is judged by `_none_prereqs`, not by this loop.
        hold_lines: list[str] = []  # … a line each: a wait for a merge, d held "unmerged"
        fail_lines: list[str] = []  # … a line each: a failure, d not built and not held
        held_on: list[str] = []     # … the prerequisites the waits are for
        if none_mode and deps:
            hold_lines, fail_lines, unmet, held_on = _none_prereqs(
                cfg, d, deps, merged_deps, repo, base, judge=hold_unmerged,
                unmerged_holds=unmerged_holds or {}, views=views, lacks=lacks, noted=noted,
                accepted_now=accepted_now, pushed=pushed)
        for dep in ([] if none_mode else deps):
            p = cfg.find_bundle(dep)
            out_of_batch = p.name not in batch_names
            if state.state(p) != state.COMPLETE:  # archived prereq too (#171)
                unmet.append(dep)  # not ready, whichever field names it
                continue
            # A plain `Depends on` prereq the run was not asked for, which a line would
            # carry: no line of this run does (#647). Merge mode has no line to ask about, so
            # there every one waits, asked for or not, with no brief or target of its own to
            # read: `merged_into` judges it by its record, and one that ships nothing is
            # merged, with no `gh` call (#839).
            waits = (hold_unmerged and targeted and out_of_batch and dep in plain_deps
                     and (in_merge_mode or p.name not in asked))
            cand = integrate._fold_candidates([p]) if waits and not in_merge_mode else []
            if out_of_batch and (dep in merged_deps or cand or (waits and in_merge_mode)):
                if (p.name, repo, base) in merge_busy:
                    busy.append(p.name)
                    continue
                # Only a merge INTO d's base puts it there (#186 for `Depends on (merged)`,
                # #647 for the plain edge above), and only of the patch it holds now (#865).
                # With no target of d's own, #186's answer and its "not ready" line stand.
                if _released(cfg, dep, repo, base, noted):
                    # … and when d is cut from this run's line, that line must have it too
                    # (#655); a d on a base of its own, or on the real base, is built from
                    # the base as fetched, which must have it (#729). A close/no-fix prereq
                    # merged nothing.
                    line = (lines or {}).get((repo, base)) if targeted else None
                    if line is None or line[1] is None or not integrate._has_patch(p):
                        continue
                    if on_line is None or d.name in on_line:
                        key = (p.name, repo, base)
                        if key not in lacks:
                            lacks[key] = _line_lacks_merge(cfg, dep, repo, line, views)
                        lack = lacks[key]
                        if lack is not None:
                            off_line.append((p.name, *lack))
                    else:
                        key = (p.name, repo, f"{cfg.base_remote}/{base}")
                        if key not in lacks:
                            lacks[key] = _base_lacks_merge(cfg, dep, repo, base, views)
                        lack = lacks[key]
                        if lack is not None:
                            off_base.append((p.name, *lack))
                    continue
                if not targeted:
                    unmet.append(dep)
                    continue
                oid = _uncounted_squash(cfg, p, repo, base, views)
                if oid:
                    squashed.append((p.name, oid))
                    # The way out drops this edge, and only an edge makes a run check its
                    # line for the merge (above), so the line is judged here, once.
                    line = (lines or {}).get((repo, base))
                    # On a line now: one a seam keeps there (`on_line`), or, where none gets a
                    # base of its own, every one once the target has a line.
                    here = d.name in on_line if on_line is not None else line is not None
                    if line and line[1] and here:
                        judged = True
                        key = (p.name, repo, base)
                        if key not in lacks:
                            lacks[key] = _line_lacks_merge(cfg, dep, repo, line, views)
                        lack = lacks[key]
                        if lack is not None:
                            stale.append((p.name, *lack))
                    else:
                        unjudged = True
                        # No recorded tip, a failed carry or fold, an untrusted line, a re-gate
                        # red or with no verdict (#1060): d is on a line this run did not
                        # check (#911).
                        unchecked = unchecked or here
                    continue
                # Its PR is another patch's (#865): a carry would fold that older head, and a
                # wait ends with a merge that does not count. Merge mode names it in the way
                # out (`_merge_way_out`), on the plain line below.
                way = "" if in_merge_mode else _older_attempt(
                    p, repo, base, then=f"re-run once the new PR has merged into {base}")
                if way:
                    older.append((p.name, way))
                    continue
                unmerged.append(p.name)
                if cand and dep not in merged_deps and cand[0][1:3] == (repo, base):
                    carryable.append(p.name)  # named in the run, the carry puts it on (#646)
            elif p.name in held and (not out_of_batch or dep in plain_deps):
                # In batch: accepted, but no branch pushed this run: nothing to fold (#593).
                # Out of batch: a finished named id the carry could not put on the line (#646).
                unmet.append(dep)
        if unmerged and in_merge_mode:
            ways = "; ".join(f"{n}: " + (merge_notes.get((n, repo, base))
                                         or _merge_way_out(cfg, n, d.name, repo, base))
                             for n in unmerged)
            print(f"flow: {d.name} held — prerequisite(s) {', '.join(unmerged)} not merged "
                  f"into {base} ({repo}); not built on a base missing them. {ways}.",
                  file=sys.stderr)
        elif unmerged:
            todo = (f"name {', '.join(carryable)} in the same `pdca flow <ids>` command so "
                    f"the run's line carries them, or wait" if carryable else "wait")
            # Naming them changes the re-run the run's advice prescribes, and so its line on
            # every base (#912): where an edge is dropped, nothing checks that line.
            rerun.name_too(carryable)
            more = integrate.lines_unchecked(
                cfg, rerun, f"Naming {', '.join(rerun.adds())} too gives the re-run",
                repo=repo, naming=True) if carryable else ""
            print(f"flow: {d.name} held — prerequisite(s) {', '.join(unmerged)} not merged "
                  f"into {base} ({repo}), and no line of this run carries them; not built "
                  f"on a base missing them. To build it, {todo} until their PR merges into "
                  f"{base}, then re-run." + (f" {more}." if more else ""), file=sys.stderr)
        if older:
            ways = "; ".join(f"{n}: {way}" for n, way in older)
            print(f"flow: {d.name} held — prerequisite(s) {', '.join(n for n, _w in older)} not "
                  f"merged into {base} ({repo}); not built on a base missing them. {ways}.",
                  file=sys.stderr)
        if busy:
            ways = "; ".join(f"{n}: {(merge_notes or {})[n, repo, base]}" for n in busy)
            print(f"flow: {d.name} held — prerequisite(s) {', '.join(busy)} not known to be "
                  f"merged into {base} ({repo}); not built on a base that may be missing them. "
                  f"{ways}.", file=sys.stderr)
        if squashed:
            # The edges this line asks dropped (#912): a later line that changes the re-run
            # names its line on this base too.
            rerun.drop_on((repo, base), [n for n, _oid in squashed])
            drop = f"drop {', '.join(n for n, _oid in squashed)} from {d.name}'s brief"
            step = f"{drop}, then re-run"
            after = (f"and with the edge gone nothing checks that. A re-run that finds the line "
                     f"on origin continues it and merges {base} into it before wave 0; only if "
                     f"it reports that refresh dropped does it build {d.name} there without "
                     f"that merge; one that does not find it starts from {base}, which has the "
                     f"merge commit")
            # The lines of the re-run the run's advice prescribes (#912) that may build d with
            # nothing checking for that merge: each one that re-run may put d on — d is on a
            # line now, or held for something else with no line judged, or has an edge to a
            # bundle of that re-run's batch (`_rerun_puts_on_line`) — but the run's own line,
            # judged for d: that re-run's when no line asks to leave an id of the batch out.
            now = judged or unchecked or (unjudged and bool(unmet))
            mine = (lines or {})[(repo, base)][0] if judged else ""
            reruns = [(x, naming) for x, names, naming in integrate.rerun_lines(cfg, base, rerun)
                      if (naming or not judged or (rerun.without and x != mine))
                      and (now or _rerun_puts_on_line(cfg, d, names))]
            if stale:
                branch, tip = (lines or {})[(repo, base)]  # stale: only when d has one
                has = ("does not have" if all(known for _n, _w, known in stale)
                       else "is not known to have")
                which = ", ".join(n if known else f"{n} ({why})" for n, why, known in stale)
                step = (f"{drop} and, once this run ends, delete {branch} on origin, then "
                        f"re-run: the line {d.name} would build on, {branch} at "
                        f"{(tip or '')[:12]}, {has} the merge of {which}, {after}")
                # Each other line of that re-run: the batch's own line is the one just named.
                more = [(x, _rerun_how(rerun, naming)) for x, naming in reruns if x != branch]
                if more:
                    first, *rest = more
                    step += (f". {first[1][:1].upper()}{first[1][1:]} gives the re-run another "
                             f"line" + "".join(f", and {how} another" for _x, how in rest)
                             + f": delete {' and '.join(x for x, _h in more)} on origin as well "
                             f"if {'they are' if rest else 'it is'} there")
            elif reruns:
                one = len(reruns) == 1
                hows = [_rerun_how(rerun, naming) for _x, naming in reruns]
                of = ((f", the line of a re-run {hows[0]}," if hows[0] else "") if one else
                      ", the lines of " + " and of ".join(f"a re-run {h}" if h else "this batch"
                                                          for h in hows) + ",")
                step = (f"{drop} and, once this run ends, delete "
                        f"{' and '.join(x for x, _n in reruns)} on origin if "
                        f"{'it is' if one else 'they are'} there, then re-run: this run did not "
                        f"check {'that line' if one else 'those lines'}{of} for that merge, "
                        f"{after}")
            rule = integrate.all_or_none(rerun) if any(n for _x, n in reruns) else ""
            if rule:
                step += f". {rule[:1].upper()}{rule[1:]}"
            print(f"flow: {d.name} held — prerequisite(s) "
                  f"{', '.join(f'{n} (merge commit {oid[:12]})' for n, oid in squashed)}: their "
                  f"PR was squash- or rebase-merged into {base} ({repo}), but their publish "
                  f"record (publish.json) never counts as merged into {base}, so waiting for a "
                  f"merge will not build it. To build it, {step}.", file=sys.stderr)
        if off_line:
            branch, tip = (lines or {})[(repo, base)]  # off_line: only when d has one
            has = ("does not have" if all(known for _n, _w, known in off_line)
                   else "is not known to have")
            # Known to lack it: a re-run's carry merges the base into the line (#893).
            way = (f"re-run with the same ids once this run ends: that run brings {branch} up "
                   f"to date with {base} before wave 0 and builds {d.name} once the line has "
                   f"the merge. If it reports the refresh dropped, its warning gives the step "
                   f"(or delete {branch} on origin, then re-run)" if has == "does not have" else
                   f"once this run ends delete {branch} on origin, then re-run: a re-run that "
                   f"finds the line on origin may continue it and hold {d.name} again, and one "
                   f"that does not starts from {base}, which has the merge")
            print(f"flow: {d.name} held — prerequisite(s) "
                  f"{', '.join(f'{n} ({why})' for n, why, _k in off_line)}: their PR merged "
                  f"into {base} ({repo}), but the line {d.name} would build on, {branch} at "
                  f"{(tip or '')[:12]}, {has} that merge; not built on a base missing them. "
                  f"To build it, {way}.", file=sys.stderr)
        if off_base:
            has = ("does not have" if all(known for _n, _w, known in off_base)
                   else "is not known to have")
            print(f"flow: {d.name} held — prerequisite(s) "
                  f"{', '.join(f'{n} ({why})' for n, why, _k in off_base)}: their PR merged "
                  f"into {base} ({repo}), but {cfg.base_remote}/{base} as fetched here, which "
                  f"{d.name} would be built from, {has} that merge; not built on a base "
                  f"missing them. To build it, make sure {repo}'s checkout can fetch "
                  f"{cfg.base_remote}, then re-run.", file=sys.stderr)
        for msg in hold_lines + fail_lines:
            print(msg, file=sys.stderr)
        if unmet:
            waiting, release = _naming_held(cfg, unmet)
            print(f"flow: {d.name} skipped — prerequisite(s) not ready "
                  f"({waiting}); not built on a base missing them.{release}"
                  f"{' Then re-run.' if release else ''}", file=sys.stderr)
        if partners:
            ids = " ".join(p.removeprefix("issue_") for p in partners)
            into = f" into {base} ({repo})" if repo and base else ""
            # A held one can have pushed, but nothing in it is evidence of that (#1297).
            named, release = _naming_held(cfg, partners)
            why = "with no branch on record" if release else "which pushed no branch this run"
            first = f"{release} Then" if release else " To build it,"
            if in_merge_mode:   # merge mode has no line (#864): a wave boundary held them
                print(f"flow: {d.name} held — it `Conflicts with` {named}, "
                      f"{why}, so no PR of this run carries that "
                      f"work; not built on a base missing it.{first} publish them "
                      f"(`pdca publish <id>` for {ids}) and let a merge-mode run merge them, "
                      f"or merge by hand{into}, then re-run.", file=sys.stderr)
            else:
                print(f"flow: {d.name} held — it `Conflicts with` {named}, "
                      f"{why}, so no line of this run holds that "
                      f"work; not built on a base missing it.{first} publish them "
                      f"(`pdca publish <id>` for {ids}) and wait until their PR "
                      f"merges{into}, then re-run.", file=sys.stderr)
        for p in clashed:
            into = f" into {base} ({repo})" if repo and base else ""
            print(f"flow: {d.name} held — it `Conflicts with` {p}, which this run's fold held "
                  f"out of the line (its change conflicts with "
                  f"{_conflict_partners(conflict_held[p])}), so no line of this run holds that "
                  f"work; not built on a base missing it. To build it, wait until {p} is "
                  f"rebuilt on a base that holds {', '.join(conflict_held[p])} and its PR "
                  f"merges{into}, then re-run.", file=sys.stderr)
        for p in unbuilt_partners:
            into = f" into {base} ({repo})" if repo and base else ""
            print(f"flow: {d.name} held — it `Conflicts with` {p}, which this run held before "
                  f"building it (its own base could not be built: see its hold line above), so "
                  f"no line or base of this run holds that work; not built on a base missing "
                  f"it. To build it, wait until {p} is built, once what its hold line names is "
                  f"fixed, and its PR merges{into}, then re-run.", file=sys.stderr)
        others = (unmet or unmerged or older or busy or squashed or off_line or off_base
                  or partners or clashed or unbuilt_partners or fail_lines)
        if not others and not hold_lines:
            runnable.append(d)
            if unmerged_holds:
                unmerged_holds.pop(d.name, None)   # judged again, and released this time
        elif hold_lines and not others and unmerged_holds is not None:
            unmerged_holds[d.name] = held_on   # every cause is a wait for a merge (#844)
    return runnable


def _naming_held(cfg: Config, names: Collection[str]) -> tuple[str, str]:
    """The bundles ``names``, each by its id or name, as another bundle's line names them: one that
    is held by its record with that record. And how each of those is released, as sentences that
    begin with a space, or "": no run finishes one before (#1297)."""
    told = [(n, *unfinished.told(cfg.find_bundle(n.removeprefix("issue_")))) for n in names]
    return (", ".join(f"{n}{by}" for n, by, _ in told),
            "".join(f" {release}." for *_, release in told if release))


def _none_prereqs(cfg: Config, d: Path, deps: list[str], merged_deps: Collection[str],
                  repo: str, base: str, *, judge: bool,
                  unmerged_holds: Mapping[str, list[str]], views: dict[str, Path | str],
                  lacks: dict[tuple[str, str, str], tuple[str, bool] | None],
                  noted: set[str] | None, accepted_now: Collection[str] = frozenset(),
                  pushed: Collection[str] = frozenset()
                  ) -> tuple[list[str], list[str], list[str], list[str]]:
    """What stops bundle ``d`` from being built under ``[driver].wave_mode = "none"`` (#844),
    one entry per prerequisite in ``deps``, whichever field names it (``merged_deps``: those
    ``Depends on (merged)`` names) and whether the run builds it or not: ``(waits, fails,
    unmet, waits_on)``. ``waits`` and ``fails`` are stderr lines, ``unmet`` the ids
    :func:`_runnable` names "not ready", ``waits_on`` the prerequisites the waits are for.
    Judged once, before ``d`` is built, from the briefs and records as they stand then. That
    mode carries nothing between bundles: ``d`` is built from ``<base_remote>/<base>``
    (``repo`` @ ``base``, its own target; ``("", "")``: none usable), and a prerequisite
    releases it once that base holds its accepted work:

    - it is COMPLETE and ships nothing (``merged.has_patch`` False, a close/no-fix), or its
      brief names no usable target and the edge is not ``Depends on (merged)``: nothing of it
      can reach the base;
    - else its record passes the no-PR check (:func:`_no_pr`, #926, the one record test: a PR
      on record for the patch it holds now, on the target its brief gives now, which the
      run's refusal of an edge that can never land made ``d``'s base, ``waves.never_land``; a
      record with no patch digest is trusted, with that check's one note); the PR it names
      reads MERGED (``merged.pr_state``, so a PR that cannot be read is told apart from an
      open one); and ``<base_remote>/<base>`` as fetched has its merge commit or its head
      (:func:`_base_lacks_merge`), so a merge, squash or rebase merge all release.

    A ``d`` with no usable target of its own (publish skips it) keeps the answer it has in
    every mode (#186, #647): a plain ``Depends on`` or ``Stacks on`` prerequisite releases it
    once COMPLETE, a ``Depends on (merged)`` one once its PR merged into any branch
    (``merged.merged_into``), else it is not ready; no base is checked.

    A wait (``d`` held ``"unmerged"`` when every cause is one): the PR is open; it is closed
    (merge mode's way out, :func:`_merge_way_out`: reopen it and merge it, or land the work and
    drop the edge); it merged but the fetched base is known not to have it; or the
    prerequisite is in ``unmerged_holds`` itself, held so by this run, so a hold passes down a
    chain. A failure (``d`` not built and not held, the run exits 1): no record of its
    accepted work for that base, so publish it first, or record the PR it merged through, or
    drop the edge; a ``patch.diff``, bundle or brief that cannot be read; a PR state that
    cannot be read, or is none this knows; a base that could not be checked. A prerequisite
    not COMPLETE for any other reason (its build failed, it was not accepted, the run stopped,
    a failure cause left it PLANNED), or with no bundle, is ``unmet``. Fail-closed: no other
    state releases ``d``. A prerequisite this run accepted (``accepted_now``) is judged with
    ``pushed``, as :func:`_no_pr` judges it at the end of the run. ``judge`` False (a dry run
    or ``--no-publish``) asks no host and holds nothing: a COMPLETE prerequisite is ready.
    ``views`` and ``lacks`` are :func:`_runnable`'s caches; ``noted`` the run's no-digest
    notes."""
    waits: list[str] = []
    fails: list[str] = []
    unmet: list[str] = []
    waits_on: list[str] = []
    into = f"{base} ({repo})"
    ref = f"{cfg.base_remote}/{base}"

    def hold(p: Path, cause: str, todo: str) -> None:
        waits_on.append(p.name)
        waits.append(f"flow: {d.name} held — prerequisite {p.name}{cause}; not built on a base "
                     f"missing it. To build it, {todo}, then re-run.")

    def fail(p: Path, cause: str, todo: str = "Fix that") -> None:
        fails.append(f"flow: {d.name} not built — prerequisite {p.name}{cause}; this is not a "
                     f"hold. {todo}, then re-run.")

    for dep in dict.fromkeys(deps):
        p = cfg.find_bundle(dep)
        iid = p.name.removeprefix("issue_")
        try:
            complete = state.state(p) == state.COMPLETE
        except (OSError, ValueError) as exc:   # ValueError covers a bad decode
            fail(p, f"'s bundle cannot be read ({type(exc).__name__}: {exc}), so whether it is "
                    f"COMPLETE is not known")
            continue
        if not complete:
            if p.name in unmerged_holds:     # held so this run: the hold passes down a chain
                hold(p, f" is not built: this run held it until "
                        f"{', '.join(unmerged_holds[p.name])} merges into its base (its line "
                        f"above)", f"do what that line says, and once {p.name} is built and its "
                        f"work has merged into {base}")
            else:
                unmet.append(dep)
            continue
        if not judge:
            continue       # a dry run asks no host and holds nothing
        if not (repo and base):    # no target of d's own: #186's answer, any merge counts
            if dep in merged_deps and not merged.merged_into(cfg, dep, "", ""):
                unmet.append(dep)
            continue
        ships = merged.has_patch(p)
        if ships is False:
            continue       # a close/no-fix merged nothing, and needs nothing merged
        if ships is None:
            fail(p, "'s patch.diff cannot be read, so whether it ships work is not known, and "
                    "it is not taken as a close/no-fix", "Restore that file")
            continue
        own = _own_target(p)
        if own is None:
            fail(p, " has no brief.md that can be read, so the base its work lands on cannot be "
                    "judged", "Restore it")
            continue
        if not all(own):
            if dep in merged_deps:
                fail(p, f" names no usable `Repo + branch target`, so publish opens it no PR and "
                        f"it never merges into {into}",
                     f"Give it that target, or drop the edge from {d.name}'s brief")
            continue       # nothing of it can reach the base: ready
        # The one record test (#926), on the target p's brief gives, which is d's (above).
        why = _no_pr(cfg, p, pushed=pushed if p.name in accepted_now else None, noted=noted)
        # The URL that "" judged, read again. With p COMPLETE, shipping and targeted, _no_pr
        # returns "" only for a record that names a PR, so the check below fires only when the
        # record changed between the two reads (#1026's case): a fail-closed backstop.
        rec = publish._publish_record(p) if not why else None
        url = rec.get("pr_url") if isinstance(rec, dict) else None
        if not why and not (isinstance(url, str) and url):
            why = f"its publish record names no PR. Publish it with `pdca publish {iid}`."
        if why:
            # The second way out edits the record by hand. A patch digest in it is of what an
            # earlier publish pushed, not of the PR now named: one of another patch fails
            # _no_pr's digest test (`merged.for_this_patch`) whatever the URL, so the step
            # deletes it too, and a record with none is trusted with _no_pr's one note.
            fail(p, f" has no PR on record that holds its accepted work for {into}, so publish "
                    f"it first: {why} If that work already merged into {base} through a PR its "
                    f"record does not name, put that PR's URL in {p / 'publish.json'}'s "
                    f"`pr_url`, with `base` {base}, and delete any `{merged.PATCH_DIGEST}` or "
                    f"`{merged.MARKED_PATCH}` it has: each is a digest of what an earlier publish "
                    f"pushed, and one of another patch fails this check",
                 f"Or drop the edge to {iid} from {d.name}'s brief once the work is on {base}")
            continue
        pr = merged.pr_state(str(url))
        st = pr[0] if pr is not None else None
        if st == "OPEN":
            hold(p, f" is not merged into {into}: its PR ({url}) is open",
                 f"merge that PR into {base}")
        elif st == "CLOSED":
            hold(p, f" is not merged into {into}: its PR ({url}) is closed",
                 f"reopen it and merge it by hand, or get its work onto {base} and remove the "
                 f"edge to {iid} from {d.name}'s brief")
        elif st is None:
            fail(p, f"'s PR ({url}) state could not be read (`gh pr view` failed, or gave output "
                    f"that cannot be parsed), so whether it merged into {into} is not known")
        elif st != "MERGED":
            fail(p, f"'s PR ({url}) reads {st!r}, a state this run does not know, so whether it "
                    f"merged into {into} is not known", "Wait until it reads MERGED")
        else:
            key = (p.name, repo, ref)
            if key not in lacks:
                lacks[key] = _base_lacks_merge(cfg, dep, repo, base, views)
            lack = lacks[key]
            if lack is not None and lack[1]:
                hold(p, f"'s PR ({url}) merged into {into}, but {ref} as fetched here, which "
                        f"{d.name} would be built from, does not have that merge ({lack[0]})",
                     f"wait until {ref} has it")
            elif lack is not None:
                fail(p, f"'s PR ({url}) merged into {into}, but whether {ref}, which {d.name} "
                        f"would be built from, has that merge could not be checked: {lack[0]}")
    return waits, fails, unmet, waits_on


def _released(cfg: Config, dep: str, repo: str, base: str, noted: set[str] | None) -> bool:
    """``merged.merged_into``'s answer for prerequisite ``dep`` on ``repo`` @ ``base``, the one
    release rule; on a yes, :func:`_note_no_digest` (#865)."""
    if not merged.merged_into(cfg, dep, repo, base):
        return False
    _note_no_digest(cfg.find_bundle(dep), noted)
    return True


def _note_no_digest(p: Path, noted: set[str] | None) -> None:
    """Note on stderr that prerequisite ``p``'s merged PR was counted without checking which
    patch it holds, when its record carries no patch digest at all (``merged.for_this_patch``
    ``None``) — once per prerequisite in ``noted`` (the names noted this run, by the no-PR
    check's own note for such a record too, #926; ``None``: every time). Asked only after a
    yes: a prerequisite that ships nothing merged nothing, so it gets no note. Its own
    prefix, so a dependent's ``held`` line count is the same with it or without it. A
    record written before #865 also gets the step for a ``p`` rebuilt after its
    PR was published: re-publish it, or, when publish refuses that patch (it changes what the
    merged PR changed, or cannot be read), rebuild ``p`` on its base, as :func:`_older_attempt`
    words it for a hold. An ``Onto branch`` record (``"stacked"``) has no digest when it was
    written before publish recorded one for it (#926), and counts only for a dependent with no
    target of its own (``merged.merged_into``), so its note says that instead, with no step:
    publish adds a commit only to a PR that is still open (``publish._publish_stacked``)."""
    if noted is not None and p.name in noted:
        return
    rec = publish._publish_record(p)
    if (merged.has_patch(p) is False or not isinstance(rec, dict) or not rec.get("pr_url")
            or merged.for_this_patch(p, rec) is not None):
        return
    if noted is not None:
        noted.add(p.name)
    iid = p.name.removeprefix("issue_")
    if rec.get("mode") == "stacked":
        print(f"flow: note — {p.name}'s publish record is an `Onto branch` commit on another "
              f"PR's branch ({rec.get('branch') or '?'}) with no patch digest (publish recorded "
              f"none for one before #926), so whether that merged PR ({rec['pr_url']}) holds "
              f"the accepted patch.diff is not checked; it counts as merged only for a "
              f"dependent with no target of its own. "
              f"If {p.name} was rebuilt after that commit was pushed, that PR holds an older "
              f"attempt.", file=sys.stderr)
        return
    print(f"flow: note — {p.name}'s publish record carries no patch digest (it predates #865), "
          f"so whether its merged PR ({rec['pr_url']}) holds the accepted patch.diff is not "
          f"checked, and it counts as merged. If {p.name} was rebuilt after that PR was "
          f"published, re-publish it (`pdca publish {iid}`); if publish refuses it (the accepted "
          f"patch changes what that PR changed, or its patch.diff cannot be read), rebuild "
          f"{p.name} on its base (`pdca signoff {iid} --iterate-do`), then accept and publish "
          f"the rebuild.", file=sys.stderr)


def _older_attempt(p: Path, repo: str, base: str, *, then: str) -> str:
    """The way out for a dependent of prerequisite ``p`` whose PR is not known to hold the
    ``patch.diff`` ``p`` holds now (#865), or "" when that is not why it is not merged: its
    record counts for ``repo`` @ ``base`` (``merged.counts_into``) and carries a patch digest
    that ``merged.for_this_patch`` rejects. Such a PR is an older attempt, whatever its state:
    merging it does not release the dependent, so the step is to re-publish ``p`` and then
    ``then`` (what releases the dependent once the new PR is up: a hand merge in merge mode,
    the merge in stack mode). One ``gh`` read of the PR's state, made only for such a record,
    words the step. An open one is closed first, as ``gh pr create`` fails while it is open. A
    merged one stays on the base, so the re-publish adds the accepted patch on top of it, never
    in its place; that patch was made on a base without it, so where the two change the same
    lines, as a revised fix usually does, it no longer applies and publish refuses it. So the
    step also says to rebuild ``p`` on the base first then (an iterate, whose Do is cut from
    the base as it is now), and accept and publish that. A state that cannot be read may be
    either, and gets both. A ``patch.diff`` that cannot be read (``merged.has_patch`` ``None``,
    or no hash) is named as that, with no read. Publish could not push that file, so the step
    is to restore it, which may be all it takes, or, if it is lost, to rebuild ``p`` the same
    way."""
    rec = publish._publish_record(p)
    if (not isinstance(rec, dict) or not rec.get("pr_url")
            or not merged.counts_into(rec, repo, base)
            or merged.for_this_patch(p, rec) is not False):
        return ""
    iid = p.name.removeprefix("issue_")
    again = f"re-publish (`pdca publish {iid}`)"
    rebuild = f"(`pdca signoff {iid} --iterate-do`), then accept and publish the rebuild"
    if merged.has_patch(p) is None or merged.patch_hash(p) is None:
        return (f"its patch.diff cannot be read, so its PR is not known to hold the accepted "
                f"patch and does not count as merged; restore that file, then re-run, or, if it "
                f"is lost, close the PR if it is open, rebuild {p.name} on {base} {rebuild}, and "
                f"{then}")
    pr = merged.pr_state(str(rec["pr_url"]))
    st = pr[0] if pr is not None else None
    other = "its PR was published for a different patch.diff"
    none = "and the accepted patch.diff has no PR"
    applies = (f"the accepted patch no longer applies to {base} (it changes what the older "
               f"attempt changed), publish refuses it: rebuild {p.name} on {base} first "
               f"{rebuild}")
    if st == "MERGED":
        return (f"{other}, so its merge put an older attempt on {base}, which does not count, "
                f"{none}; {again} so the accepted patch lands on {base} as well, and {then}. "
                f"If {applies}")
    if st == "OPEN":
        return (f"{other}, so its head is an older attempt, whose merge would not count, {none}; "
                f"close it, {again} and {then}")
    if st == "CLOSED":
        return f"{other} and is closed, so it is an older attempt, {none}; {again} and {then}"
    return (f"{other}, so it is an older attempt, whose merge would not count, {none}; close it "
            f"if it is open, {again} and {then}. If it has merged and {applies}")


def _uncounted_squash(cfg: Config, p: Path, repo_spec: str, base: str,
                      views: dict[str, Path | str]) -> str:
    """The merge commit of prerequisite ``p``'s PR when :func:`merged.merged_into` will never
    count it for ``repo_spec`` @ ``base``, though it merged there (#626): its record does not
    count there (:func:`merged.counts_into`), and it was squash- or rebase-merged into the
    base (:func:`integrate._squash_merged`, asked of the checkout ``views`` caches). That shows
    the merge commit is on the base, not that the base still has the change: it cannot see a
    later revert. Else "". Stack mode only: merge mode picks its own merge method. Not in a
    dry-run, which fetches nothing here. The caller asks once :func:`merged.merged_into` has
    said no, so a record that counts means a PR not merged, or one merged but published for
    another patch.diff (#865), and either costs no read: "" leaves the second to the caller's
    older-attempt hold (:func:`_older_attempt`), since dropping the edge would build the
    dependent on that older attempt. Fail-closed: a checkout that cannot be fetched or a git
    failure is "", and the caller's plain hold stands."""
    rec = publish._publish_record(p)
    if (cfg.wave_mode != "stack" or cfg.publisher.mode == "stub" or not isinstance(rec, dict)
            or merged.counts_into(rec, repo_spec, base)):
        return ""
    ref = f"{cfg.base_remote}/{base}"
    view = _carry_checkout(cfg, repo_spec, ref, views)
    if isinstance(view, str):
        return ""
    try:
        return integrate._squash_merged(cfg, p, view, ref)
    except integrate.IntegrationError:
        return ""


def _base_lacks_merge(cfg: Config, dep: str, repo_spec: str, base: str,
                      views: dict[str, Path | str]) -> tuple[str, bool] | None:
    """Why ``<base_remote>/<base>`` on ``repo_spec``, as fetched now, lacks the work of
    prerequisite ``dep``'s merged PR, or ``None`` when it has it (#729), as
    :func:`_line_lacks_merge` judges the line, in the same checkout (``views``). For a
    bundle built from the base as fetched — a base of its own, or the real base — instead
    of the run's line: Do and Check refresh that base best-effort (``worktree.ensure``), so
    after a failed fetch they would build on an older base without the merge ``gh``
    reports. The fetch here fails closed, and once it succeeds the base ref those steps
    read holds the merge. A base that does not resolve after it is a reason, never "has
    it"."""
    ref = f"{cfg.base_remote}/{base}"
    view = _carry_checkout(cfg, repo_spec, ref, views)
    if isinstance(view, str):
        return view, False
    tip = integrate._rev(view, ref)
    if tip is None:
        return f"{ref} does not resolve in its checkout", False
    return _line_lacks_merge(cfg, dep, repo_spec, (ref, tip), views)


def _carry_checkout(cfg: Config, repo_spec: str, branch: str,
                    views: dict[str, Path | str]) -> Path | str:
    """``repo_spec``'s checkout as the carry reads it (``integrate.carry_view``: fetched
    first), or why it could not be fetched, cached per repo in ``views``."""
    if repo_spec not in views:
        try:
            views[repo_spec] = integrate.carry_view(cfg, repo_spec, branch)[0]
        except integrate.IntegrationError as exc:
            views[repo_spec] = f"its checkout could not be fetched to check: {exc}"
    return views[repo_spec]


def _line_lacks_merge(cfg: Config, dep: str, repo_spec: str, line: tuple[str, str | None],
                      views: dict[str, Path | str]) -> tuple[str, bool] | None:
    """Why the run's ``line`` — ``(branch, recorded tip)`` on ``repo_spec`` — lacks the work
    of prerequisite ``dep``'s merged PR, or ``None`` when the tip has it (#655). The reason
    comes with whether it is KNOWN to lack it (True) or could not be checked (False).

    The tip has the work when it has the commit the PR merge put on the base, or the PR's
    head (:func:`merged.merge_and_head`). The merge commit — one for a merge, squash or
    rebase merge alike — is on a line started from a base that has it; the head is on a
    line a fold or the pre-wave carry (:func:`_carry_finished`) put the PR's branch on.
    Both are asked of ``repo_spec``'s checkout as the carry reads it
    (``integrate.carry_view``: fetched first, read-only, so no integration lock); ``views``
    caches that checkout — or why it could not be fetched — per repo for one
    :func:`_runnable` call. Fail-closed: a failed fetch, a merge commit that cannot be read
    (a head not on the line cannot rule out a squash or rebase merge that is) or a git
    failure is a reason, never "on the line". A commit the clone lacks is not on the line
    (``integrate._carries``)."""
    branch, tip = line
    view = _carry_checkout(cfg, repo_spec, branch, views)
    if isinstance(view, str):
        return view, False
    found = merged.merge_and_head(cfg, dep)
    oid, head = found or ("", "")
    try:
        if any(c and integrate._carries(view, c, f"{dep}'s PR {what} {c[:12]}", branch,
                                        of=str(tip))
               for c, what in ((oid, "merge commit"), (head, "head"))):
            return None
    except integrate.IntegrationError as exc:
        return str(exc), False
    if not oid:
        return "its PR's merge commit could not be read", False
    return f"merge commit {oid[:12]}", True


def _point_at_integration(integ: dict[tuple[str, str], str], runnable: list[Path],
                          tips: Mapping[tuple[str, str], str | None] | None = None) -> None:
    """Reconcile each runnable bundle's stack base with THIS run's integration state (#187).

    ``integ`` maps each integrated target to its run-scoped integration branch. A bundle is
    pointed at the branch for **its own** ``(repo, base)`` target only — never a sibling
    target's, which is absent on that repo or carries unrelated patches. A bundle whose target
    wasn't integrated this run has any **stale** stack base (left by a prior/resumed run)
    cleared, so it builds off its own target base rather than an old integration branch.

    ``tips`` maps a target to the line commit the run's last fold pushed (#593; ``None`` in
    a dry-run): the commit the bundle is built on. It is recorded beside the branch
    (``stack-base-tip``), so publish cuts the PR branch from it even after later waves have
    grown the line (a held bundle published late)."""
    for d in runnable:
        target = publish._resolve_target(d)[:2]
        branch = integ.get(target)
        if branch:
            publish.write_stack_base(d, branch, (tips or {}).get(target))
        else:
            publish.clear_stack_base(d)


def _closure_members(cfg: Config, d: Path, *, built: Mapping[str, tuple[Path, int]],
                     on_target: Collection[str], finished: Mapping[str, Path],
                     conflicts: Mapping[str, Collection[str]],
                     seams: Collection[str]) -> list[Path] | str:
    """What bundle ``d`` is built on in stack mode (#727): the members of a base of its own
    (``[]``: the real base), or, as a str, the seam that keeps it on the run's line.

    ``d`` is ordered after a bundle by ``Depends on`` / ``Depends on (merged)``,
    transitively, and by a ``Conflicts with`` partner (``conflicts``) built in an earlier
    wave. The walk follows those edges from ``d`` and from each bundle it reaches, only
    through bundles this run built (``built``: accepted → ``(directory, wave)``, in wave
    then name order) — one with no patch as one with a patch, so ``d`` holds what that one
    was built on — and never to a partner built after the bundle it is reached from (that
    one's base did not hold it). Another edge out of the drive set is an out-of-batch
    prerequisite, on the real base once merged (:func:`_runnable`). A bundle kept off the
    line (no branch pushed, a same-wave conflict) is never reached: :func:`_runnable` holds
    each bundle with an edge to one. The members are those reached whose branch the fold
    carries on ``d``'s target (``on_target``), in ``built``'s order. A seam: a walked bundle
    declaring ``Stacks on`` or ``Onto branch``; an edge to one of ``finished`` (finished
    named ids, name → directory) with a patch, which the carry puts on the line; a
    prerequisite edge to one with no patch whose own plain ``Depends on`` reaches one with a
    patch, directly or through more with no patch (#728, :func:`_reached`, as the carry
    walks it); a member pointed at a seam itself (``seams``). A finished id with no patch
    that reaches none adds nothing to any line, so an edge to it, or a ``Conflicts with``
    one, is no seam and adds no member.

    Of a bundle that is held by now (``hold.held``) no brief is read, nor of one that is gone,
    and what a held one says of its patch and target decides nothing (#1297), or ``d`` could be
    built without its work. Reached, it is a member, with which no base is built
    (:func:`integrate.build_bundle_base`); a finished one is on the line, as the carry read it."""
    bare = {n: p for n, p in finished.items()
            if not integrate._has_patch(p) and hold.held(p) is None}
    found: set[str] = set()
    todo = [d]
    while todo:
        m = todo.pop()
        if hold.held(m) is not None or not m.is_dir():
            continue
        bp = m / "brief.md"
        legacy = next((f for f, on in (("Stacks on", brief.stacks_on(bp)),
                                       ("Onto branch", brief.onto_branch(bp))) if on), None)
        if legacy:
            return f"{m.name} declares `{legacy}`"
        wave = built[m.name][1] if m.name in built else None   # None: d, after every one
        edges = [(cfg.bundle(x).name, True)
                 for x in brief.depends_on(bp) + brief.depends_on_merged(bp)]
        for n, prereq in edges + [(n, False) for n in sorted(conflicts.get(m.name, ()))]:
            if n in bare:
                reach = _reached(cfg, bare[n], finished.keys() - bare.keys(), bare) \
                    if prereq else {}
                if not reach:
                    continue           # nothing of it, or of what it builds on, is carried
                first, via = next(iter(reach.items()))
                return (f"{m.name} depends on {n}, finished in an earlier run with no patch, "
                        f"whose `Depends on` reaches {first}"
                        + (f" through {', '.join(via)}" if via else "")
                        + ", finished in an earlier run")
            if n in finished:
                how = "depends on" if prereq else "`Conflicts with`"
                return f"{m.name} {how} {n}, finished in an earlier run"
            if n not in built or n in found:
                continue
            if not prereq and wave is not None and built[n][1] >= wave:
                continue               # a partner built after m: m's base did not hold it
            found.add(n)
            todo.append(built[n][0])
    members = [p for n, (p, _w) in built.items()
               if n in found and (n in on_target or hold.held(p) is not None)]
    seam = next((m.name for m in members if m.name in seams), None)
    return f"{seam} was pointed at a seam itself" if seam else members


def _rerun_puts_on_line(cfg: Config, d: Path, names: Collection[str]) -> bool:
    """Whether a re-run of the batch ``names`` may build ``d`` on its line (#912). It holds
    wherever :func:`_closure_members` on that re-run could find a seam for ``d``, and may hold
    where it would not: ``d`` declares ``Stacks on`` or ``Onto branch``, or it has an edge to
    another bundle of that batch — its own ``Depends on``, ``Depends on (merged)`` or ``Stacks
    on``, or a ``Conflicts with`` either of the two declares (:func:`waves.conflict_map`, the
    map that walk reads). That walk starts at ``d`` and finds a seam only past such an edge:
    from ``d`` it goes on only to a bundle the re-run builds or carries, which is one of that
    batch. Past it, any bundle of the batch may be finished by then (a seam) or built (walked
    on), so no edge further on is read. With none, that re-run builds ``d`` from the base."""
    bp = d / "brief.md"
    if not bp.exists():
        return False
    if brief.stacks_on(bp) or brief.onto_branch(bp):
        return True
    others = [p for p in (cfg.find_bundle(str(n).removeprefix("issue_")) for n in names)
              if p.name != d.name]
    them = {p.name for p in others}
    if {cfg.bundle(x).name for x in waves.declared_deps(bp)} & them:
        return True
    return bool(waves.conflict_map(cfg, [d, *others])[d.name] & them)


def _rerun_how(rerun: integrate.Rerun, naming: Collection[str]) -> str:
    """How a re-run ``rerun`` prescribes, naming the ids ``naming``, differs from the run's
    batch (#912): ``leaving out issue_X``, ``naming issue_O too``, both, or "" for none."""
    return " and ".join(([f"leaving out {', '.join(rerun.without)}"] if rerun.without else [])
                        + ([f"naming {', '.join(naming)} too"] if naming else []))


def _base_plans(cfg: Config, ds: list[Path], *, built: Mapping[str, tuple[Path, int]],
                finished: list[Path], bundles: list[Path], seams: Collection[str]
                ) -> dict[str, tuple[set[str], list[Path] | str]]:
    """What each bundle of ``ds`` is built on in stack mode (#727), by name: the names of
    the bundles of ``built`` whose branch the fold carries on its target, and
    :func:`_closure_members`' answer — the members of a base of its own, ``[]`` for the
    real base, or a str, the seam that keeps it on the run's line. ``seams``: the bundles
    pointed at a seam so far. A wave asks it once, so :func:`_runnable` judges a merged
    prerequisite on the line for exactly the bundles :func:`_bundle_bases` points there
    (#729)."""
    conflicts = waves.conflict_map(cfg, [*bundles, *finished])
    cands = integrate._fold_candidates([p for p, _w in built.values()])
    plans: dict[str, tuple[set[str], list[Path] | str]] = {}
    for d in ds:
        target = publish._resolve_target(d)[:2]
        mine = {m.name for m, repo, base, _s, _r in cands if (repo, base) == target}
        plans[d.name] = (mine, _closure_members(
            cfg, d, built=built, on_target=mine, finished={f.name: f for f in finished},
            conflicts=conflicts, seams=set(seams)))
    return plans


def _bundle_bases(cfg: Config, runnable: list[Path], *,
                  plans: Mapping[str, tuple[set[str], list[Path] | str]],
                  integ: dict[tuple[str, str], str],
                  folded_tips: Mapping[tuple[str, str], str | None],
                  carried_heads: Mapping[str, str], batch: list[str],
                  bases: dict[str, tuple[str, dict[str, str]]],
                  line_cut: dict[str, dict[str, str]],
                  taken: tuple[integrate.Bases, integrate.LinePrs],
                  held: dict[str, tuple[str, integrate.IntegrationError]],
                  rerun: integrate.Rerun | None = None) -> None:
    """Point each bundle of ``runnable`` at what its plan says it is built on (#727,
    ``plans``: :func:`_base_plans`): a base of its own, the real base, or — a seam — the
    run's line, as before (:func:`_point_at_integration`). A base of its own is
    :func:`integrate.build_bundle_base` of the members, held to the heads the line took
    (``carried_heads``) and the run's PRs hold (``taken``, :func:`_heads_taken`). Every base
    of the wave is built before any bundle is pointed. A base that cannot be built is that
    bundle's failure alone (#738): ``held`` gets, under the bundle's name, the words saying
    whose base it is (the bundle and its members) and the
    :class:`integrate.IntegrationError` the build raised, and that bundle is not pointed —
    the caller holds it — while every other bundle is. A broken shared integration worktree
    is not one bundle's: an :class:`integrate.IntegrationTreeError` (the tree could not be
    put back to a known commit, #631) or an :class:`integrate._LineBroken` (the branch
    checked out in it could not be put back, #623), and every later build and fold would
    run in it. So, as in the carry (:func:`integrate.fold`'s ``skipped``), it propagates,
    its message naming the bundle and its members (the caller stops the run), and ``held``
    keeps each bundle held before it. Then ``bases`` gets ``(branch, {member: head})`` per
    base, and ``line_cut`` the heads of its target's branches the line held (none: no line
    yet) per bundle pointed at a seam. ``rerun`` (#912): the run's record of the re-run its
    advice prescribes, which a member gone by a squash or rebase merge records itself in
    before its build raises, naming that re-run's lines, as a fold's stop does. Every such
    failure is printed (:func:`_announce_base_holds`, in either case above), so the build
    gets the run's own record."""
    made: dict[str, tuple[str, str, dict[str, str]]] = {}
    for d in runnable:
        members = plans[d.name][1]
        if isinstance(members, str) or not members:
            continue
        took: dict[str, str] = {}
        try:
            branch, tip = integrate.build_bundle_base(
                cfg, d, members, batch=batch, carried=carried_heads, excluded=carried_heads,
                merged_heads=took, bases=taken[0], line_prs=taken[1], rerun=rerun)
        except integrate.IntegrationError as exc:
            whose = (f"could not build {d.name}'s own base from "
                     f"{', '.join(m.name for m in members)}")
            if isinstance(exc, (integrate.IntegrationTreeError, integrate._LineBroken)):
                exc.args = (f"{whose}: {exc}",)   # the same error, saying whose base it is
                raise
            held[d.name] = (whose, exc)
            continue
        made[d.name] = (branch, tip, took)
    for d in runnable:
        if d.name in held:
            continue
        mine, plan = plans[d.name]
        if isinstance(plan, str):      # a seam: the run's line, as before #727
            _point_at_integration(integ, [d], folded_tips)
            line_cut[d.name] = {n: h for n, h in carried_heads.items() if n in mine}
        elif d.name in made:
            branch, tip, took = made[d.name]
            publish.write_stack_base(d, branch, tip)
            bases[d.name] = (branch, took)
        else:
            publish.clear_stack_base(d)


#: The step a base hold's line names (#738) for a failure of :func:`integrate.build_bundle_base`
#: whose message gives none, or gives a fold's, keyed on the start of the error's ``cause``:
#: a fetch that failed (the ``cause`` :func:`integrate._fetch` gives it, #695, without the
#: words it says to a fold); then three whose ``cause`` is their whole message — no checkout
#: where the target maps it (``_fetch`` too), an integration worktree
#: :func:`integrate._prepare_worktree` could not make, and a git step that failed in that
#: worktree (the base's branch not started off the base, its tip not read). Every other
#: refusal names its own step, and the line keeps it.
_BASE_HOLD_STEPS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("could not fetch ",), "check the remote (its URL, the network, credentials), then re-run"),
    (("checkout not found at ",),
     "clone the target's checkout there, or map the target to where it is in "
     "[publisher.checkouts] in pdca.toml, then re-run"),
    (("could not create the integration worktree at ",),
     "check that path (a directory left there that is not a git worktree blocks it), then "
     "re-run"),
    (("could not start ", "could not read the folded tip in "),
     "a git step failed: check that checkout, then re-run"),
)


def _base_hold_why(exc: integrate.IntegrationError) -> str:
    """What a base hold's line says failed and the step that fixes it (#738), from the error
    :func:`integrate.build_bundle_base` raised: its ``cause`` and the step
    :data:`_BASE_HOLD_STEPS` gives for that cause, or else its message, which names its own
    step — the remedy a rewrite's refusal gives (:class:`integrate._Rewritten`) included."""
    step = next((s for starts, s in _BASE_HOLD_STEPS if exc.cause.startswith(starts)), None)
    return str(exc) if step is None else f"{exc.cause} — {step}"


def _announce_base_holds(cfg: Config,
                         held: Mapping[str, tuple[str, integrate.IntegrationError]], *,
                         fold_next: bool, stopping: bool = False) -> None:
    """One stderr line per bundle held because its own base could not be built (#738),
    ``held`` as :func:`_bundle_bases` fills it: whose base it is, what failed and the step
    that fixes it (:func:`_base_hold_why`), then what the hold does — a bundle that depends
    on it is skipped and one tied to it by ``Conflicts with`` is held (:func:`_runnable`
    names each), and the rest of the wave goes on. Printed before the rest of the wave
    builds. With ``stopping`` a broken shared worktree stops the run at this wave instead
    (:func:`_bundle_bases`): the line says only that the bundle is not built this run, and
    comes before the line that stops the run, so that stop never hides a hold's cause.

    A member's branch rewritten after the line took it (:class:`integrate._Rewritten`) is
    still on the line, and a fold refuses such a branch (#633). So with ``fold_next`` — the
    fold after this wave runs: something of the wave is left to build, and a later wave
    remains — the line says the next fold stops the run unless that branch is restored
    first. Without it no fold follows this wave, and the line warns of none."""
    for name, (whose, exc) in held.items():
        if stopping:
            print(f"flow: {name} held — {whose}: {_base_hold_why(exc)}. {name} is not built "
                  f"this run.", file=sys.stderr)
            continue
        then = ""
        if fold_next and isinstance(exc, integrate._Rewritten):
            ref = integrate._published_ref(cfg.find_bundle(exc.name.removeprefix("issue_")))
            branch = ref[1] if ref else f"{exc.name}'s branch"
            then = (f" But the next fold stops the run unless {branch} is restored first: a "
                    f"fold refuses a branch rewritten after the line took it (#633).")
        print(f"flow: {name} held — {whose}: {_base_hold_why(exc)}. {name} is not built this "
              f"run: a bundle that depends on it is skipped, one tied to it by `Conflicts "
              f"with` is held, and the rest of this wave goes on.{then}", file=sys.stderr)


def _heads_taken(bases: Mapping[str, tuple[str, Mapping[str, str]]],
                 line_cut: Mapping[str, Mapping[str, str]], pushed: Collection[str]
                 ) -> tuple[integrate.Bases, integrate.LinePrs]:
    """What the run's published PRs hold beside the line (#727), which each check holds the
    branches to (#633, #695): each one's own base (:data:`integrate.Bases`), and each one
    cut from its target's line, with the head of each branch that line held then
    (:data:`integrate.LinePrs`). A bundle that pushed no branch (``pushed``) has no PR."""
    prs: dict[str, list[tuple[str, str]]] = {}
    for owner, had in line_cut.items():
        for name, head in had.items():
            if owner in pushed:
                prs.setdefault(name, []).append((owner, head))
    return {n: b for n, b in bases.items() if n in pushed}, prs


def _fold_lines(cfg: Config, bundles: list[Path], *, dry: bool,
                folded_this_run: Mapping[tuple[str, str], str | None], batch: list[str],
                skipped: dict[str, str] | None = None,
                carried: dict[str, str] | None = None,
                held_out: dict[str, tuple[list[str], list[str]]] | None = None,
                wave: Collection[str] = (),
                pr_heads: Mapping[str, str] | None = None,
                holds: dict[str, str] | None = None,
                clashes: dict[str, tuple[str, dict[str, list[str]], list[str]]] | None = None,
                moved: dict[str, str] | None = None,
                bases: integrate.Bases | None = None,
                line_prs: integrate.LinePrs | None = None,
                finished_heads: Mapping[str, str] | None = None,
                rerun: integrate.Rerun | None = None,
                refresh: set[tuple[str, str]] | None = None,
                regates: dict[tuple[str, str], dict] | None = None,
                ) -> tuple[dict[tuple[str, str], tuple[str, Path | None]],
                           dict[tuple[str, str], str | None],
                           tuple[tuple[str, str], str | None] | None]:
    """ONE :func:`integrate.fold` of ``bundles`` and, with ``[driver].regate_between_waves``,
    the re-gate of each line it pushed, under ONE lock scope (#297 review round 10): the
    locks stack keeps every target's integ lock held from the fold through the tip read and
    the re-gate, so no gap exists in which another flow's publish-boundary sweep could
    remove the tree — or another fold rewrite it — before the re-gate attests it. The in-run
    fold and the pre-wave carry (#646) share it; only what they do with the result differs.
    ``carried`` is the run's record of the head each bundle's branch had when a fold of
    this run put it on the line (:func:`integrate.fold`, #633): the in-run folds pass the
    run's one mapping, so a carried branch rewritten mid-run stops the fold; the carry
    passes an empty mapping of its own, so it checks nothing and gets back the head it put
    on the line for each finished id it folded (#747). ``held_out`` / ``wave`` (#674): the
    in-run folds pass the wave just published, so a bundle of it whose branch conflicts
    with ones of its own wave merged before it (and not with the line as the wave found
    it), or whose conflict bundles already on the line explain (#747), is left out and
    recorded in ``held_out``, not stopped on; the carry passes none. ``finished_heads``
    (#747): the in-run folds pass the heads the carry put on the line, so such a conflict
    can be pinned on a finished id there too; the carry passes none. ``pr_heads`` /
    ``holds`` (#672): the carry passes each finished id's PR head, so a skipped id's work
    counts from it too, and gets back, for each id left out for holding a skipped id's
    work, that id; the in-run folds pass neither. ``clashes`` (#694): the carry gets back
    what each id skipped for a textual conflict conflicts with (:func:`integrate._clash`);
    the in-run folds pass none. ``moved`` (#653): the carry gets back each id skipped because
    its branch tip was not the PR head it judged, with that head; the in-run folds pass none.
    ``bases`` / ``line_prs`` (#727): the in-run folds pass what the run's PRs hold
    (:func:`_heads_taken`), which the same check holds each branch to
    too. ``rerun`` (#912): the re-run the run's advice prescribes, which a stop on a squash or
    rebase merge records its bundle in and names the lines of (:class:`integrate.Rerun`); the
    in-run folds pass the run's, whose stop always reaches the operator, the carry a copy.
    ``refresh`` (#893): the carry passes a set, so a line its fold continues takes the base in
    as its last merge, and gets back each target whose pushed line now has the base where
    the line it continued did not; the in-run folds pass none, so they never take it in.
    ``regates`` (#1251): both callers pass a mapping, and get back the result of each re-gate
    that was not green, in the order run, for the line that reports it (:func:`_regate_facts`).

    Returns ``(folded, tips, red)``: the fold's result, each folded target's pushed tip
    (None in a dry-run, which pushes nothing), and ``(target, overall)`` for the target whose
    re-gate is not green (None: every re-gate passed, or none ran). ``overall`` is the
    re-gate's verdict as :func:`gates.run_integration` rolled it up: ``"fail"``, or
    ``"unverifiable"`` when a gating row reached no verdict (#1060) — not green either, so
    the caller stops on it as on a failure, under its own message. Across targets the
    verdicts rank as :func:`gates._finalize` ranks rows, ``fail`` > ``unverifiable``: the
    first target that failed, else the first that reached no verdict, so a red combination
    is never reported as one with no verdict. Fail closed: any value other than ``"pass"``
    is not green, and any other than ``"unverifiable"`` ranks as a failure. An
    :class:`integrate.IntegrationError` from the fold or the tip read propagates."""
    with contextlib.ExitStack() as locks:
        folded = integrate.fold(cfg, bundles, dry_run=dry, locks=locks,
                                folded_this_run=folded_this_run, batch=batch, skipped=skipped,
                                carried=carried, held_out=held_out, wave=wave,
                                pr_heads=pr_heads, holds=holds, clashes=clashes,
                                bases=bases, line_prs=line_prs, finished_heads=finished_heads,
                                rerun=rerun, moved=moved, refresh=refresh)
        tips = {tgt: integrate.pushed_tip(wt) if wt is not None else None
                for tgt, (_branch, wt) in folded.items()}
        # hold_lock=False: the locks stack already holds each tree's lock (re-acquiring
        # would deadlock on our own flock). The first failed re-gate ends the scan, as it
        # always has. An "unverifiable" one (#1060) does not: it reached no verdict on its
        # combination, so no later wave may build on it, but a later target's failure
        # outranks it (fail > unverifiable), and those re-gates ran before #1060 too.
        red: tuple[tuple[str, str], str | None] | None = None
        if cfg.regate_between_waves and not dry:
            for tgt, (_branch, wt) in folded.items():
                if wt is None:
                    continue
                result = gates.run_integration(cfg, wt, hold_lock=False)
                overall = result.get("overall")
                if overall == "pass":
                    continue
                if regates is not None:   # the commit it says it tested, else the tip read
                    regates[tgt] = {"commit": tips[tgt], **result}
                if overall != "unverifiable":   # a failure (fail closed): nothing outranks it
                    red = (tgt, overall)
                    break
                red = red or (tgt, overall)     # the first with no verdict, unless one fails
    return folded, tips, red


def _regate_facts(tgt: tuple[str, str], line: str, overall: str | None,
                  result: Mapping[str, object]) -> str:
    """What a line reporting a re-gate that is not green says of it (#1251): the target, the
    line and the commit tested; each gating row that failed or reached no verdict, with its
    evidence line; each advisory row that never ran a command, with its own, which no log
    holds; and where the rows' output is. ``result`` is :func:`gates.run_integration`'s, read
    tolerantly: a fact it lacks is said to be missing, never left out."""
    def said(value: object) -> str:
        return " ".join(str(value or "").split())

    def gate(row: Mapping[str, object]) -> str:
        return f"gate {said(row.get('rule_id')) or said(row.get('check')) or '(no id)'}"

    commit = said(result.get("commit")) or "an unknown commit"
    parts = [f"{tgt[0]} @ {tgt[1]}, line {line} at {commit}"]
    if overall not in ("fail", "unverifiable"):
        parts.append(f"its verdict could not be read ({overall!r})")
    rows = result.get("rows") or []
    bad = [r for r in rows if r.get("gating")
           and r.get("result") in ("fail", "unverifiable", gates.PENDING)]
    if not bad:
        parts.append("no gate is on record as the cause")
    lost = [r for r in rows if r.get("no_command") and not r.get("gating")]
    parts += [f"{'' if r.get('gating') else 'advisory '}{gate(r)} "
              f"{'failed' if r.get('result') == 'fail' else 'reached no verdict'}"
              f"{' without running a command' if r.get('no_command') else ''}: "
              f"{said(r.get('path_line')) or 'no output'}" for r in bad + lost]
    note = said(result.get("log_note"))
    if result.get("log_dir"):
        parts.append(f"output kept in {result['log_dir']}{f' ({note})' if note else ''}")
    else:
        parts.append(f"no output kept: {note or 'the reason is not known'}")
    parts += [f"no log of {gate(r)}: {said(r['log_error'])}" for r in rows if r.get("log_error")]
    return "; ".join(parts)


def _regate_runner_error(overall: str | None, result: Mapping[str, object]) -> str:
    """The runner as configured when a red re-gate is red through a configuration error of
    ``[gates] runner`` alone: each gating row that failed is one (#1293). Else ""."""
    if overall != "fail":
        return ""
    return gates.runner_misconfigured(r for r in result.get("rows") or []
                                      if r.get("gating") and r.get("result") == "fail")


def _fixes_on_line(cfg: Config, tgt: tuple[str, str], accepted: Collection[Path],
                   carried: Mapping[str, str], finished: Collection[str]) -> int:
    """How many fixes the run's folds report on ``tgt``'s line (#1251): the accepted bundles
    a fold put there (``carried``) and the finished ids the carry did (``finished``). One held
    out of the fold is in neither, and other work on the line (the base, a skipped id's
    commits) is no fix. 0 when it cannot be told: the caller then claims no combination."""
    try:
        on = [d for d in accepted if d.name in carried]
        on += [cfg.find_bundle(name.removeprefix("issue_")) for name in finished]
        return len({d.name for d, repo, base, _slug, _ref in integrate._fold_candidates(on)
                    if (repo, base) == tgt})
    except Exception:  # noqa: BLE001 — it words the stop; it must never replace it
        return 0


def _announce_regate_stop(k: int, red: tuple[tuple[str, str], str | None],
                          folded: Mapping[tuple[str, str], tuple[str, Path | None]],
                          regates: Mapping[tuple[str, str], Mapping[str, object]],
                          fixes: int) -> None:
    """The wave loop's stop line for a re-gate that is not green (#1251), then one line per
    other target whose re-gate was not. The scan ends at the first failure, so each of those
    reached no verdict. ``fixes`` (:func:`_fixes_on_line`): only a line holding two or more is
    called a combination. A red that is a configuration error of the runner says nothing of
    the fixes, so it is called that, with the step (#1293)."""
    tgt, overall = red
    runner, then = _regate_runner_error(overall, regates.get(tgt, {})), ""
    if runner:
        word, what = "FAILED", (f"a configuration error of `[gates] runner` ({runner}), not a "
                                "finding about the fixes")
        then = "; fix the runner, then re-issue"
    elif overall == "unverifiable":
        word, what = "UNVERIFIABLE", ("the re-gate of a combination reached no verdict"
                                      if fixes > 1 else "it reached no verdict")
    else:
        word, what = "FAILED", ("a combination is red though each fix was green alone"
                                if fixes > 1 else "the integration line is red")
    print(f"flow: wave {k} integration re-gate {word} — {what}: "
          f"{_regate_facts(tgt, folded[tgt][0], overall, regates.get(tgt, {}))}{then}; "
          f"STOPPING (later waves not run).", file=sys.stderr)
    for other, result in regates.items():
        if other != tgt:
            facts = _regate_facts(other, folded[other][0], result.get("overall"), result)
            print(f"flow: wave {k} integration re-gate UNVERIFIABLE on another target: "
                  f"{facts}.", file=sys.stderr)


def _finished_named(cfg: Config, batch: Collection[str] | None,
                    drive_names: set[str]) -> list[Path]:
    """The run's finished named ids (#646): each id it was asked for (``batch``) that is
    COMPLETE and not in the drive set — the caller skipped it as terminal — once, in the
    order asked for. None without a ``batch``."""
    found: dict[str, Path] = {}
    for iid in batch or ():
        d = cfg.bundle(str(iid).removeprefix("issue_"))
        if d.name not in drive_names and state.state(d) == state.COMPLETE:
            found.setdefault(d.name, d)
    return list(found.values())


def _finished_head(cfg: Config, d: Path, ref: tuple[str, str, bool] | None, repo: Path,
                   base_ref: str, tip: str | None) -> str | tuple[str, str]:
    """Finished bundle ``d``'s PR head when it is state-clean (#646): its PR reads OPEN, or
    MERGED with the head already on ``base_ref`` or on the line at ``tip``, and the head
    resolves in ``repo``, and its published branch (``ref``), where it still resolves in
    ``repo``, is at that head (#653): the fold merges the branch's tip, so a tip past the
    judged head would carry commits nobody reviewed. Else ``(reason, hint)`` — fail-closed:
    no recorded PR or branch, a state that cannot be read, or a branch tip other than the
    head is not clean. A ``tip:<head>`` hint names the judged head for the advice. A MERGED
    PR whose head is on neither, in ``repo`` or not, is named as a squash or rebase merge
    when ``base_ref`` has its merge commit (:func:`integrate._squash_merged`, #626), which
    only then is read."""
    rec = publish._publish_record(d) if ref else None
    pr_url = rec.get("pr_url") if isinstance(rec, dict) else None
    if not pr_url:
        return "no PR with a pushed branch on record (publish.json)", "open"
    st = merged.pr_state(str(pr_url))
    if st is None:
        return f"its PR state could not be read (`gh pr view {pr_url}` failed)", "open"
    pr, head = st
    if pr not in ("OPEN", "MERGED"):
        return f"its PR is {pr}", "open"
    off_both = pr == "MERGED" and bool(head) and not any(
        integrate._carries(repo, head, f"{d.name}'s head", r, of=r)
        for r in (base_ref, tip) if r)
    if off_both:
        oid = integrate._squash_merged(cfg, d, repo, base_ref)
        if oid:
            counts = merged.counts_into(rec, *publish._resolve_target(d)[:2])
            return (f"its PR was squash- or rebase-merged: {base_ref} has its merge commit "
                    f"{oid[:12]}, but its head {head[:12]} is on neither {base_ref} nor the "
                    f"line", "squashed" if counts else "squashed_drop")
    if not head or integrate._rev(repo, head) is None:
        return f"its PR head {head or '(none reported)'} is not in {repo}", "open"
    if off_both:
        return f"its PR merged at {head[:12]}, which neither {base_ref} nor the line has", "edge"
    branch_tip = integrate._rev(repo, ref[1]) if ref else None   # what the fold would merge
    if branch_tip is not None and branch_tip != head:
        return (f"its branch {ref[1]} is at {branch_tip[:12]}, which is not the PR head that "
                f"was judged ({head[:12]})", f"tip:{head[:12]}")
    return head


# The step for a bundle whose branch conflicts with finished bundles of its batch,
# ``{partners}`` (``{ids}``: their ids): a proposal for the human, no brief is written. The
# same whichever step reports it (#694): the end of the run, for a conflict hold
# (:func:`_report_conflict_holds`, #674 — there ``{ids}`` leaves out a partner that is the
# held bundle's own prerequisite, which ``{partners}`` keeps, #747), and the carry of a
# re-issue (``_CARRY_HINTS``).
_CONFLICT_STEP = ("declare `Conflicts with: {ids}` in {name}'s brief, then rebuild {name} "
                  "on a base that holds {partners}")

# A squash- or rebase-merged prerequisite (#626), for one that names it. The hold goes by the
# edge alone, so this says nothing of what {name}'s branch holds now: it may already have been
# rebuilt from the base, or merged.
_BUILT_ON_SQUASHED = ("{cause} was squash- or rebase-merged, so a branch built on it holds "
                      "commits {base} never got: update {name}'s branch from {base} (GitHub's "
                      "\"Update branch\") or rebuild {name} from {base} if you have not, then "
                      "re-issue without {cause}")

_CARRY_HINTS = {
    "open": "get {name}'s PR open with its branch on origin (re-open it, `pdca publish {iid}`, "
            "or re-drive {name}), then re-issue",
    # The re-gate of the carried line failed on `[gates] runner` alone (#1293).
    "runner": "fix the runner, then re-issue",
    "edge": "remove the `Depends on: {iid}` edge from the dependent's brief, then re-issue",
    "line": "delete {line} on origin unless this run's own fold already replaced it, then "
            "re-issue",
    "built_on": "{name} was built on {cause}, which is not carried (see its line): get "
                "{cause} carried, or re-drive {name} on a base without it, then re-issue",
    # A squash- or rebase-merged prerequisite (#626) and whatever names it; `_drop`: one whose
    # record never counts as merged, so a run without it still holds a bundle naming it.
    "squashed": integrate.SQUASH_STEP,
    "squashed_drop": integrate.SQUASH_STEP + integrate.DROP_PREREQ,
    "built_on_squashed": _BUILT_ON_SQUASHED,
    "built_on_squashed_drop": _BUILT_ON_SQUASHED + integrate.DROP_PREREQ.format(
        name="{cause}", next_line="{next_line}"),
    # A branch that conflicts with the line (#694, :func:`_clash_why`): with finished ids
    # of the batch the line carries, or ones it does not; the base; or other work on it.
    "conflict": "proposed, for you to confirm: " + _CONFLICT_STEP + ", then re-issue",
    "conflict_off": "proposed, for you to confirm, once a line carries {partners}: "
                    + _CONFLICT_STEP + ", then re-issue",
    "off_line": "re-issue once those bundles are carried, or out of the batch",
    "retry": "re-issue: the carry tries it again on that line",
    "base_conflict": "update {name}'s branch from {base}, resolving the conflict (or re-drive "
                     "{name}), then re-issue",
    "line_conflict": "rebuild {name} on a base that holds the work it conflicts with, then "
                     "re-issue",
    # No PR holds its accepted patch (#926, `_NO_PR_CARRY`): its hold line gives the step.
    "no_pr": "take the step that line gives, then re-issue",
    "tip": "reset or delete {name}'s branch to {head} (the PR head that was judged), or open "
           "a PR for the commit(s) after it, then re-issue",
}
# Why the carry holds a finished id the run's no-PR check held (#926): the hold line
# `flow_ids` printed for it before the run began says why, and gives the step.
_NO_PR_CARRY = "no PR holds its accepted patch (its hold line above says why)"
# Each hint above that names a squash or rebase merge (#626) → the one its dependents get.
_SQUASH_HINTS = {"squashed": "built_on_squashed", "squashed_drop": "built_on_squashed_drop",
                 "built_on_squashed": "built_on_squashed",
                 "built_on_squashed_drop": "built_on_squashed_drop"}


def _hold_all(ids: list[Path], why: Mapping[str, tuple[str, str]], reason: str,
              hint: str) -> dict[str, tuple[str, str]]:
    """``why`` once something holds all of ``ids``, an untrusted line or a failed read: each
    gets ``(reason, hint)``. One squash- or rebase-merged, or held for one, keeps its own
    (#626): its way out is a run without that id, which is on another line, so this line's
    state does not change that advice."""
    kept = {name: w for name, w in why.items() if w[1] in _SQUASH_HINTS}
    return {d.name: kept.get(d.name, (reason, hint)) for d in ids}


def _clash_why(clash: tuple[str, dict[str, list[str]], list[str]], ref: str,
               base_ref: str) -> tuple[str, str]:
    """``(reason, hint)`` for a finished id the carry's fold skipped because its branch
    ``ref`` does not merge cleanly onto the line (#694), from what
    :func:`integrate._clash` found it conflicts with: finished ids of the batch the line
    carries, each named with its files; the base, ``base_ref``; other work on the line,
    with no id named; work the fold took back off the line — the finished ids it does not
    carry, each named with its files, so the step waits until a line carries them (never
    a rebuild on a base no line is), else none named; or nothing on the line it pushes (a
    later merge changed it), so a re-issue tries it again there."""
    kind, partners, paths = clash
    lead = f"its branch {ref} does not merge cleanly onto the line — its change conflicts with"
    then = f"its branch {ref} did not merge cleanly onto the line as the fold had it then"
    each = ", ".join(f"{p}'s ({', '.join(fs)})" for p, fs in partners.items())
    if kind == "batch":
        return f"{lead} {each}, finished in this batch", "conflict"
    if kind == "base":
        return f"{lead} {base_ref} itself ({', '.join(paths)})", "base_conflict"
    if kind == "off" and partners:
        see = "its line" if len(partners) == 1 else "their lines"
        return (f"{then} — its change conflicts with {each}, finished in this batch, which "
                f"this run does not carry (see {see})", "conflict_off")
    if kind == "off":
        return (f"{then} ({', '.join(paths)}), but merges onto the line it pushes: its change "
                f"conflicts with work that bundles the fold then took back off the line "
                f"brought onto it (see their lines)", "off_line")
    if kind == "moved":
        return f"{then} ({', '.join(paths)}), but merges onto the line it pushes", "retry"
    return (f"{lead} work already on the line ({', '.join(paths)}) that no other finished "
            f"bundle of this batch was found to account for", "line_conflict")


def _reached(cfg: Config, d: Path, stops: Collection[str],
             through: Mapping[str, Path]) -> dict[str, list[str]]:
    """The ids of ``stops`` that bundle ``d``'s plain ``Depends on`` reaches (#728), each
    mapped to the ids of ``through`` on the way there (``[]``: named directly), in the order
    reached. ``through`` are finished named ids with no patch: no fold carries one, but it
    is still a node of the graph, so the walk goes on along its own plain ``Depends on``,
    as the in-run walk goes through a bundle built with no patch (:func:`_closure_members`,
    #727). The walk stops at an id of ``stops``. An edge to any other id is not followed,
    and neither is a ``Stacks on``, ``Depends on (merged)`` or ``Conflicts with`` edge."""
    found: dict[str, list[str]] = {}
    seen = {d.name}
    todo: list[tuple[Path, list[str]]] = [(d, [])]
    while todo:
        m, via = todo.pop(0)            # breadth first: d's own edges, in brief order, first
        bp = m / "brief.md"
        for dep in (brief.depends_on(bp) if bp.exists() else []):
            n = cfg.bundle(dep).name
            if n in stops:
                found.setdefault(n, via)
            elif n in through and n not in seen:
                seen.add(n)
                todo.append((through[n], [*via, n]))
    return found


def _cascade_not_clean(cfg: Config, ids: list[Path], why: dict[str, tuple[str, str]],
                       through: Mapping[str, Path] | None = None) -> dict[str, str]:
    """Spread "not clean" along the plain ``Depends on`` edges between one target's finished
    ``ids``, as judged before the fold (#652). A finished id whose brief names a not-clean
    one (in ``why``) was built on it, so its branch carries that work: it is not clean
    either, through any number of finished ids. The edge may run through finished ids with
    no patch (``through``, #728, :func:`_reached`): one built on such an id was built on
    what that id builds on. Each one goes into ``why`` with the ``built_on`` hint. Returns
    name → the not-clean id its ``Depends on`` reaches (the cause its held line gives). An
    edge to an id outside ``ids`` and ``through`` is not followed, and neither is a ``Stacks
    on`` or ``Depends on (merged)`` edge. Where that id was squash- or rebase-merged (#626),
    directly or further down the chain, the hint is :data:`_SQUASH_HINTS`'s and the cause is
    the merged id: the way out is the same all along the chain, and it names that id."""
    names = {d.name for d in ids}
    prereqs = {d.name: _reached(cfg, d, names, through or {}) for d in ids}
    causes: dict[str, str] = {}
    grew = True
    while grew:                     # to a fixed point: a chain of any length, in any order
        grew = False
        for d in ids:
            cause = next((n for n in prereqs[d.name] if n in why), None)
            if cause and d.name not in why:
                via = prereqs[d.name][cause]
                how = (f"reaches {cause}, whose work its branch carries, through "
                       f"{', '.join(via)} (finished with no patch)" if via else
                       f"names {cause}, whose work its branch carries")
                built_on = _SQUASH_HINTS.get(why[cause][1])
                why[d.name] = (f"its `Depends on` {how}", built_on or "built_on")
                causes[d.name] = causes.get(cause, cause) if built_on else cause
                grew = True
    return causes


def _own_target(p: Path) -> tuple[str, str] | None:
    """Bundle ``p``'s own ``(repo, base)`` from its brief (``("", "")``: the brief names no
    usable target), or None when it has no brief that can be read. A bundle past Do needs no
    brief for its state (``state.state``, #481), and ``publish._resolve_target`` raises
    without one."""
    try:
        return publish._resolve_target(p)[:2]
    except (OSError, ValueError):   # gone, or not text: ValueError covers a bad decode
        return None


def _merge_way_out(cfg: Config, name: str, dependent: str, repo: str, base: str) -> str:
    """Merge mode's way out for ``dependent``, on ``repo`` @ ``base``, held for prerequisite
    ``name`` when the pre-wave merge left no note on it (#839), read from its record and its
    brief, plus one ``gh`` read of the state of a PR on record for this base.
    ``merged.merged_into`` judges the record, so the advice follows what it will answer. An
    ``Onto branch`` record never counts as merged, and a record for another base or repo does
    not count on this one, whatever becomes of the PR: merging by hand cannot release the
    dependent, so the way out is to land the work and drop the edge. A PR on record for this
    base that was published for another patch.diff (#865) is an older attempt: its merge never
    counts either, open, closed or merged, so the way out is to re-publish and merge the new PR
    by hand (:func:`_older_attempt`: the old one closed first, since ``gh pr create`` fails
    while it is open and the record would then name no PR at all; a merged one rebuilt on the
    base first when the accepted patch no longer applies on top of it), never to merge or
    reopen this one, and re-publishing writes a record with no marker. So is a record with a
    digest whose ``patch.diff`` cannot be read: the step there is to restore that file, or
    rebuild. For such a patch only a record with no digest (or one whose digest is the file's
    bytes, which are just not text) reaches the hand merge below, since
    ``merged.merged_into`` counts that merge. Only another PR on record for
    this base can be merged out of the hold, a closed one once it is reopened, and only a
    marked, open one the walk would take (:func:`_merge_prereqs`) can be left to a later run.
    A prerequisite of a prerequisite may not have finished its own cycle at all, so that comes
    first."""
    iid = name.removeprefix("issue_")
    p = cfg.find_bundle(iid)
    st = state.state(p)
    if st != state.COMPLETE:
        by, release = unfinished.told(p)     # its own files say nothing then (#1297)
        first = f"{by}. {release}, then" if by else ";"
        return f"it is {st}, not COMPLETE{first} finish its cycle, merge its PR, then re-run"
    rec = publish._publish_record(p)
    rec = rec if isinstance(rec, dict) else {}
    own = _own_target(p)
    land = (f"get its work onto {base}, remove the edge to {iid} from {dependent}'s brief, "
            f"then re-run")
    if rec.get("mode") == "stacked":
        return (f"it is an `Onto branch` commit on another PR, which never counts as merged "
                f"into {base}; {land}")
    if not rec.get("pr_url"):
        if own is None:
            return (f"it has no PR on record and no readable brief.md to publish one from; "
                    f"restore its brief, publish it (`pdca publish {iid}`), merge the PR by hand, "
                    f"then re-run")
        if own != (repo, base):
            return f"it has no PR on record and its brief does not target {base} ({repo}); {land}"
        return (f"it has no PR on record; publish it (`pdca publish {iid}`), merge the PR by "
                f"hand, then re-run")
    if not merged.counts_into(rec, repo, base):
        return (f"its PR is on record for {rec.get('base') or '?'} ({rec.get('repo') or '?'}), "
                f"so its merge does not count as one into {base}; {land}")
    older = _older_attempt(p, repo, base, then="merge the new PR by hand, then re-run")
    if older:
        return older
    pr = merged.pr_state(str(rec["pr_url"]))
    if pr is not None and pr[0] == "CLOSED":
        return (f"its PR is closed, so no merge-mode run merges it; reopen it and merge it by "
                f"hand, or {land}")
    by_hand = "merge the PR by hand, then re-run"
    if rec.get("merge_eligible") is not True:
        return f"no merge-mode run may merge it (it is not marked), so {by_hand}"
    if own != (repo, base):
        why = "it has no readable brief.md" if own is None else f"its brief does not target {base}"
        return f"no merge-mode run merges it for {dependent} ({why}), so {by_hand}"
    if merged.has_patch(p) is None:
        # A record with no digest, or with the digest of these very bytes (not text, but what
        # its PR was published from): a hand merge counts for it (#865). Any other digest is
        # an older attempt, above, which a hand merge does not release.
        return (f"no merge-mode run merges it for {dependent} (its patch.diff cannot be read), "
                f"so {by_hand}")
    if not merged.marked_for_this_patch(p, rec):
        # A marker with no hash: a hash for another patch is an older attempt, above.
        return (f"no merge-mode run merges it for {dependent} (its mark names no patch.diff), "
                f"so {by_hand}")
    return f"let a merge-mode run merge it (it is marked), or {by_hand}"


def _no_branch(d: Path, unsettled: Collection[str]) -> str:
    """Why a wave's fold or merge leaves bundle ``d`` out, as a clause: this run pushed no branch
    of it (#593, #864). One that is held by now says nothing of that, and the push of one in
    ``unsettled`` can be done with no record of it (#1297)."""
    if hold.held(d) is not None:
        return f"is held by now{unfinished.short(d)}"
    return ("has no branch of this run on record" if d.name in unsettled else
            "pushed no branch this run")


def _unpushed_way_out(d: Path, unsettled: Collection[str]) -> str:
    """The way out for merge-mode bundle ``d``, held out of a wave boundary because this run
    pushed no branch of it (#864), worded as :func:`_merge_way_out` words the same records. A
    brief with no usable target comes first: publish skips it, so no record will ever name a
    PR. A record with a PR is an earlier attempt's, and ``gh pr create`` fails while that PR is
    open (the record would then name no PR at all), so it is closed before the re-publish. In a
    bundle that the record of an unfinished beat holds, neither is evidence (#1297); and of one in
    ``unsettled`` the lines that are out say what to do first."""
    iid = d.name.removeprefix("issue_")
    if d.name in unsettled:
        return "do what its lines above say, merge its PR by hand, then re-run"
    if held := unfinished.short(d):
        return (f"release it{held}, publish it (`pdca publish {iid}`), merge the PR by hand, "
                f"then re-run")
    repo, base = publish._resolve_target(d)[:2]
    if not (repo and base):
        return (f"its brief names no usable `Repo + branch target`; fix the "
                f"brief, publish it (`pdca publish {iid}`), merge the PR by hand, then re-run")
    rec = publish._publish_record(d)
    if not (isinstance(rec, dict) and rec.get("pr_url")):
        return (f"it has no PR on record; publish it (`pdca publish {iid}`), "
                f"merge the PR by hand, then re-run")
    return (f"its PR on record is an earlier attempt's, so its head may not hold "
            f"this patch; close it, re-publish (`pdca publish {iid}`) and merge the new PR by "
            f"hand, or merge that PR by hand as it stands, then re-run")


def _merge_prereqs(cfg: Config, bundles: list[Path], claims: drive_claim.Run | None = None,
                   noted: set[str] | None = None
                   ) -> tuple[dict[tuple[str, str, str], str], set[tuple[str, str, str]]]:
    """Before wave 0 of a publishing merge-mode run, merge the marked prerequisites the drive
    set waits for (#839) — the merge-mode analogue of :func:`_carry_finished`. Returns what
    happened to each one left unmerged, ``(prerequisite name, repo, base)`` → the way out for
    the hold line of its dependents on that base (:func:`_runnable`, which alone decides, with
    ``merged.merged_into``, whether a dependent is released; a return code never does), and
    which of those keys it could not claim (``claims`` below).

    The walk starts at each drive-set bundle with a usable target, along its plain ``Depends
    on`` and ``Depends on (merged)`` edges (those :func:`_runnable` holds on), then along
    every edge kind of a prerequisite it takes, deepest first. It takes a COMPLETE bundle (so
    never one of the drive set, which holds none), a finished named id included, whose record
    carries the marker (``merge_eligible``, the only licence to ready or merge a PR) written
    for the ``patch.diff`` it holds now (``merged.marked_for_this_patch``), for a PR opened for
    it on the dependent's repo, and whose own brief targets the dependent's base, since a merge
    goes to that target (a bundle with no brief has none, and ``_merge_one`` would refuse it),
    while that PR reads OPEN. It does not take, or go past, anything else: one that ships
    nothing has nothing to merge, a patch that cannot be read cannot say what it ships, a PR
    published for another patch may hold an older attempt, which no gate here would catch, a
    merged PR has nothing left to merge, and a human who closed a PR meant it to be left alone
    (one whose state cannot be read is not touched either). Nothing the run may not merge can
    release the dependent, so nothing under it is merged for that dependent.
    :func:`_runnable` then holds on whatever is left. Each ``gh`` read waits until the cheaper
    reasons have been ruled out, so an unmarked prerequisite costs none here, and each bundle
    is read once however many dependents reach it.

    Each edge of a dependent is judged on its own, so a prerequisite can merge while its
    dependent stays held for another one: any later run could merge it the same way, and the
    other edge may clear by then. Each one taken is merged (``merge._merge_one``, gates and
    all) when its own declared prerequisites are each merged into that base. A refusal, or
    anything ``_merge_one`` raises, holds only its dependents: the run goes on, each message
    ending with who is held. It runs once, before the waves: a split child adopted later is
    held, not merged for.

    ``claims`` is the CLI run's claim scope (#565). The walk claims each prerequisite it reaches
    before it reads it, so two runs cannot update one PR, undo each other's ready-mark or
    rewrite its record at once. A prerequisite it cannot claim, because another live run holds
    it or no claim can be recorded, is not judged, gone past or merged, and its dependents
    hold (:func:`_runnable`), even if its PR has merged: that run may be part-way through it,
    and all the hold costs is a re-run. Claims the walk took are let go when it ends, because
    this run writes nothing to those bundles again and must not hold up another run's
    dependents of them for the rest of its life. A bundle this run already held (the drive
    set) stays held. ``None`` — a library call — claims nothing.

    A prerequisite's own prerequisite counts as merged by the same rule as a dependent's
    (:func:`_released`, #865): the merge of an older attempt does not, and the note names it
    with the re-publish step (:func:`_merge_way_out`). ``noted`` is the run's, as
    :func:`_runnable` takes it."""
    order: dict[str, tuple[Path, tuple[str, str]]] = {}     # deepest first: name → …
    reach: dict[str, list[str]] = {}    # prerequisite name → the drive-set bundles waiting
    taken: dict[tuple[str, tuple[str, str]], bool] = {}     # (name, target) → takes()'s answer
    notes: dict[tuple[str, str, str], str] = {}
    busy: set[tuple[str, str, str]] = set()     # keys of `notes` whose bundle it could not claim
    claimed: dict[str, drive_claim.Refusal | None] = {}     # name → `take`'s answer, asked once
    ours: list[Path] = []                       # what this walk claimed, to let go of at its end

    def refusal(p: Path) -> drive_claim.Refusal | None:
        if claims is None:
            return None
        if p.name not in claimed:
            already = claims.holds(p)
            claimed[p.name] = claims.take(p)
            if claimed[p.name] is None and not already:
                ours.append(p)
        return claimed[p.name]

    def takes(p: Path, target: tuple[str, str]) -> bool:
        if (p.name, target) not in taken:
            rec = publish._publish_record(p)
            may = (state.state(p) == state.COMPLETE
                   and merged.has_patch(p) is True and isinstance(rec, dict)
                   and rec.get("merge_eligible") is True
                   and merged.marked_for_this_patch(p, rec) and bool(rec.get("pr_url"))
                   and rec.get("mode") != "stacked" and rec.get("repo") == target[0]
                   and _own_target(p) == target)
            pr = merged.pr_state(str(rec["pr_url"])) if may else None
            taken[p.name, target] = pr is not None and pr[0] == "OPEN"
        return taken[p.name, target]

    def visit(iid: str, target: tuple[str, str], who: str, seen: set[str]) -> None:
        p = cfg.find_bundle(iid)
        if p.name in seen:
            return
        seen.add(p.name)
        why = refusal(p)
        if why is not None:
            key = (p.name, *target)
            busy.add(key)
            notes[key] = (f"it is {why.reason}, so this run did not judge or merge it; "
                          f"{why.remedy}, then re-run")
            return
        if not takes(p, target):
            return
        for dep in waves.declared_deps(p / "brief.md"):
            visit(dep, target, who, seen)
        reach.setdefault(p.name, []).append(who)
        order.setdefault(p.name, (p, target))

    for b in bundles:
        bp = b / "brief.md"
        target = _own_target(b)
        if not target or not all(target):
            continue
        seen: set[str] = set()
        for dep in [*brief.depends_on(bp), *brief.depends_on_merged(bp)]:
            visit(dep, target, b.name, seen)

    fetched: set[str] = set()
    for name, (p, (repo, base)) in order.items():
        blockers = list(dict.fromkeys(
            cfg.find_bundle(dep).name for dep in waves.declared_deps(p / "brief.md")
            if (cfg.find_bundle(dep).name, repo, base) in busy
            or not _released(cfg, dep, repo, base, noted)))
        if blockers:
            ways = "; ".join(f"{q}: " + (notes.get((q, repo, base))
                                         or _merge_way_out(cfg, q, name, repo, base))
                             for q in blockers)
            known = ("not known to be merged" if any((q, repo, base) in busy for q in blockers)
                     else "not merged")
            notes[name, repo, base] = (f"it was not merged, because its own prerequisite(s) "
                                       f"{', '.join(blockers)} are {known} into {base} — "
                                       f"{ways}")
            continue
        who = reach[name]
        print(f"flow: before wave 0, merging {name}: it is marked and unmerged, and "
              f"{', '.join(who)} {'waits' if len(who) == 1 else 'wait'} for it.",
              file=sys.stderr)
        held = f"{', '.join(who)} {'is' if len(who) == 1 else 'are'} held"
        rc = _isolate(p, "merge before wave 0", lambda: merge._merge_one(
            cfg, p, dry_run=False, method=cfg.merge_method, fetched=fetched, held=held))
        if rc is None:      # `_isolate` caught and named an error: `_merge_one` decided nothing
            notes[name, repo, base] = ("its merge stopped on an error, see its `flow:` line "
                                       "above; fix that, then re-run")
        elif rc and cfg.expected_checks_error:  # no PR can pass: nothing at this one clears it
            notes[name, repo, base] = ("[driver].expected_checks is malformed, so no PR can be "
                                       "merged, see the `merge:` line above; fix the setting in "
                                       "pdca.toml, then re-run")
        elif rc:
            notes[name, repo, base] = ("its PR did not pass the merge gates, see the `merge:` "
                                       "lines above; resolve that, then re-run")
    if claims is not None:
        for p in ours:
            claims.release(p)
    return notes, busy


def _carry_finished(cfg: Config, bundles: list[Path], finished: list[Path], *,
                    batch: list[str], integ: dict[tuple[str, str], str],
                    folded_tips: dict[tuple[str, str], str | None], held: set[str],
                    finished_heads: dict[str, str] | None = None,
                    rerun: integrate.Rerun | None = None,
                    no_pr: Collection[str] = frozenset()) -> None:
    """Before wave 0, put a re-issued run's finished named ids on its line (#646).

    ``finished`` (:func:`_finished_named`) are ids the run was asked for that an earlier run
    of the batch finished. Nothing happens unless a drive-set bundle's plain ``Depends on``
    names one the fold can carry (:func:`integrate._fold_candidates`), directly or through
    finished ids with no patch (#728, below); then every carryable
    finished id of THAT target is judged, in the order asked for. Clean — its PR state
    clean (:func:`_finished_head`), origin's line holding nothing else it cannot account for
    (:func:`integrate.foreign_commit`), merged without error, re-gate passed — it is folded
    by ONE fold per target (:func:`_fold_lines`), which continues origin's line from the
    tip checked here (no force; refused if it moved) or starts it when absent. A line it
    continues then takes the base in, as that fold's last merge (#893,
    :func:`integrate.fold`'s ``refresh``), unless the merge conflicts or would remove work
    on the line: then the line is pushed without it and one stderr line says why, with the
    step. A re-gate that is red, or that reached no verdict (#1060), holds each carried id,
    its stderr line saying which; when the fold put the base on the line, that stderr line
    also says the base itself may be red, with the ``line`` hint. One that is red through a
    configuration error of ``[gates] runner`` alone (#1293) holds them too, called that, with
    the ``runner`` hint in place of both. Otherwise the target is
    seeded into ``integ`` / ``folded_tips``: wave 0 is pointed at the line and every
    later fold continues it. Any other finished id goes into ``held``, so its plain
    ``Depends on`` dependents wait (:func:`_runnable`), named with its reason on ONE stderr
    line; the run goes on. One judged not clean BEFORE the fold, from its PR state and head,
    makes every finished id built on it not clean too — its plain ``Depends on`` names it,
    directly or through others, so its branch carries that work (:func:`_cascade_not_clean`,
    #652): none of them is folded or accounts for a commit on origin's line, and their
    dependents wait too, each named with the cause. One squash- or rebase-merged into the
    base, with its head on neither the base nor the line, is named as that, and the finished
    ids held for it say so too, with the way out: update them from the base and re-issue
    without it, dropping it from the briefs in that batch that name it where its record never
    counts as merged and deleting the line that re-issue would continue, which with the edge
    gone nothing checks (#626). An untrusted line does not replace those reasons
    (:func:`_hold_all`).
    With its head on the line it is clean, like any other merged PR. One the fold skips —
    its merge fails DURING the fold, whatever the error — spreads by commit instead
    (:func:`integrate.fold`, #672): a finished id whose branch holds any of its work, with
    a ``Depends on`` edge or without, merged before the skip or after, is held for it too
    (the ``built_on`` hint), and so on through the ids held this way, their dependents with
    them; the fold takes them off the line before its one push. So the carry adds none of a
    skipped id's commits to the line; ones an earlier run already put on a line it continues
    stay there. One skipped because its branch conflicts with the line is named with what it
    conflicts with (:func:`integrate._clash`, #694), judged on the line the fold pushes:
    the finished ids it carries whose own change it conflicts with, each with its files,
    and the step the end of a run gives a same-wave conflict hold (``_CONFLICT_STEP``,
    #674); else the base, or other work on the line, with no id named; else, when it merges
    onto that line, the ids the fold took back off it that it conflicts with, said not to
    be carried, with that step for once a line carries them (or, when it took none off, a
    plain re-issue) — never the ``open`` hint, which cannot change the outcome. A target
    the carry did not put to use is not seeded, so the run's first fold of it starts
    fresh, as today. A dry-run (stub publisher) asks no host and holds nothing: it prints
    the plan. A prerequisite that is no requested id, such as a split child an earlier run
    adopted, is not carried: :func:`_runnable` holds its plain ``Depends on`` dependents
    until its PR merges into their base (#647).

    A finished id with no patch (a close / no-fix disposition, #728) is no fold candidate,
    but it is still a node of the graph, as a bundle built with no patch is for the in-run
    walk (:func:`_closure_members`, #727): each decision above follows plain ``Depends
    on`` edges through it (:func:`_reached`) — which finished ids are carried for which
    drive-set bundles, which are not clean because what they build on is not (the cause
    is the not-clean id reached, :func:`_cascade_not_clean`), and which bundles wait. One
    that reaches a held id goes into ``held`` too, so its own plain ``Depends on``
    dependents wait, but it has no line of its own (it has no PR to judge): the held id's
    line names, among the bundles it holds, those that reach it through one.

    ``no_pr`` (#926) names the finished ids the run's no-PR check held (:func:`_no_pr`): no
    PR holds their accepted patch, so the branch on record may hold an earlier attempt. Such
    an id is not clean, whatever its PR's state, which is not read: it is never carried, and
    it holds what any not-clean id holds — its plain ``Depends on`` dependents and the
    finished ids built on it — as an ``"unpushed"`` bundle holds its dependents in the run
    that accepted it (#593). Its line points at its hold line, which gives the step.

    ``finished_heads`` (#747), filled in place: each finished id carried onto a line the
    run uses → the head the fold put there. The in-run folds may pin a conflict on one of
    them (:func:`integrate.fold`); they never merge it or check it for a rewrite.

    ``rerun`` (#912): the run's record of the re-run its advice prescribes
    (:class:`integrate.Rerun`; ``None``: one of ``batch``, for this call alone). Every line
    that asks to delete the line a re-issue continues names that re-run's, so the carry
    first judges every target, then records every id its lines ask to re-issue without, on
    every target, then folds, and only then prints any line. A stop of a target's fold (a
    branch gone by a squash or rebase merge since its PR was read) records into a copy, taken
    into the record only while that id's line still gives the stop's message: the fold, or
    this carry, may replace it with a later failure, and a line that never says to re-issue
    without an id must not change the re-run the others name. Once every fold is over, each
    stop taken is made again from the record as it then stands
    (:meth:`integrate.Rerun.again`), so it names the re-run every other line of the carry
    names: made as it raised, it knew no later stop, and it counted each earlier stop of its
    fold, one whose message the fold then replaced among them."""
    rerun = rerun if rerun is not None else integrate.Rerun(batch)
    cands = {d.name: (d, (repo, base), ref)
             for d, repo, base, _slug, ref in integrate._fold_candidates(finished)}
    # No fold candidate, still a node (#728): each walk below goes through one of these.
    bare = {d.name: d for d in finished if not integrate._has_patch(d)}
    dependents: dict[str, list[str]] = {}
    for b in bundles:
        for name in _reached(cfg, b, cands, bare):
            dependents.setdefault(name, []).append(b.name)
    # 1. Each target's finished ids, judged from their PR state and origin's line.
    judged: list[tuple[tuple[str, str], list[Path], str, str, str | None,
                       dict[str, tuple[str, str]], dict[str, str], dict[str, str]]] = []
    for tgt in sorted({cands[name][1] for name in dependents}):
        ids = [d for d, t, _ref in cands.values() if t == tgt]          # in the order asked for
        line = integrate.integration_branch(cfg, tgt[1], batch)
        if cfg.publisher.mode == "stub":    # dry-run: ask no host, hold nothing
            print(f"flow: dry-run — before wave 0, carry {', '.join(d.name for d in ids)} "
                  f"(finished in an earlier run) onto {line} if clean:", file=sys.stderr)
            integrate.fold(cfg, ids, dry_run=True, batch=batch, refresh=set())   # #893
            continue
        why: dict[str, tuple[str, str]] = {}    # not clean: name → (reason, hint)
        heads: dict[str, str] = {}              # state-clean: name → its PR head
        causes: dict[str, str] = {}             # built on a not-clean id: name → that id
        base_ref, tip, bad = f"{cfg.base_remote}/{tgt[1]}", None, None
        try:
            repo, tip = integrate.carry_view(cfg, tgt[0], line, [
                cands[d.name][2][0] for d in ids if cands[d.name][2]])
            for d in ids:
                if d.name in no_pr:     # no PR holds its accepted patch (#926): not clean
                    why[d.name] = (_NO_PR_CARRY, "no_pr")
                    continue
                try:
                    v = _finished_head(cfg, d, cands[d.name][2], repo, base_ref, tip)
                except integrate.IntegrationError as exc:
                    v = (str(exc), "open")
                if isinstance(v, str):
                    heads[d.name] = v
                else:
                    why[d.name] = v
            # One built on a not-clean id carries its work (#652): not clean either, so its
            # head accounts for nothing on origin's line. Through finished ids with no patch
            # too (#728).
            causes = _cascade_not_clean(cfg, ids, why, bare)
            bad = integrate.foreign_commit(repo, tip, base_ref, [
                h for n, h in heads.items() if n not in why]) if tip else None
        except integrate.IntegrationError as exc:
            why = _hold_all(ids, why, str(exc), "open")
        if bad:   # an untrusted line: carry nothing onto it, point nothing at it
            why = _hold_all(ids, why, f"origin's {line} holds {bad[:12]}, which neither "
                            f"{base_ref} nor a clean finished prerequisite's PR accounts for",
                            "line")
        judged.append((tgt, ids, line, base_ref, tip, why, heads, causes))
    # 2. Every id their lines ask to re-issue without, on every target, recorded before any
    # line names the line that re-issue continues (#912), with each edge one asks dropped.
    for tgt, ids, _line, _ref, _tip, why, _heads, _causes in judged:
        for d in ids:
            hint = why.get(d.name, ("", ""))[1]
            if hint in ("squashed", "squashed_drop"):
                rerun.leave_out(d.name)
            if hint == "squashed_drop":
                rerun.drop_on(tgt, [d.name])
    # 3. One fold per target, of its clean ids.
    partners: dict[str, list[str]] = {}         # conflicts with these finished ids (#694)
    carried_on: dict[tuple[str, str], str] = {}  # target → the line saying what it carried
    kept: list[tuple[dict[str, tuple[str, str]], str]] = []   # each stop taken: (why, name)
    for tgt, ids, line, base_ref, tip, why, heads, causes in judged:
        clean = [d for d in ids if d.name not in why]
        if not clean:
            continue
        skipped: dict[str, str] = {}
        holds: dict[str, str] = {}      # left out for a skipped id's work → that id
        # skipped for a textual conflict → (kind, partners, files) (#694)
        clashes: dict[str, tuple[str, dict[str, list[str]], list[str]]] = {}
        put: dict[str, str] = {}        # carried → the head the fold put on the line (#747)
        moved: dict[str, str] = {}      # skipped: its tip moved past its judged head (#653)
        stops = rerun.copy()            # what a stop of this fold records (#912)
        based: set[tuple[str, str]] = set()   # the base put on the line by this fold (#893)
        regates: dict[tuple[str, str], dict] = {}   # what a re-gate not green says (#1251)
        try:
            folded, tips, red = _fold_lines(cfg, clean, dry=False, batch=batch,
                                            folded_this_run={tgt: tip} if tip else {},
                                            skipped=skipped, pr_heads=heads, holds=holds,
                                            clashes=clashes, carried=put, rerun=stops,
                                            moved=moved, refresh=based, regates=regates)
        except integrate.IntegrationError as exc:
            folded, tips, red = {}, {}, None
            skipped.update({d.name: str(exc) for d in clean})
            holds.clear()
            clashes.clear()
            moved.clear()
        carried = [d.name for d in clean if d.name not in skipped]
        why.update({name: (msg, "open") for name, msg in skipped.items()})
        # One whose branch moved past its judged PR head after the carry's read (#653): the
        # same reason and advice as a tip that had moved by the read (`_finished_head`).
        why.update({name: (skipped[name], f"tip:{head[:12]}") for name, head in moved.items()
                    if name in skipped and name not in holds})
        # One whose branch conflicts with the line (#694): named with what it conflicts
        # with — finished ids of the batch the line carries, or ones it does not, the
        # base, or other work on the line — and the step that resolves that. The `open`
        # hint cannot: its PR is open already. The fold judges no id it held (#672).
        why.update({name: _clash_why(clash, cands[name][2][1], base_ref)
                    for name, clash in clashes.items()})
        partners.update({name: list(clash[1]) for name, clash in clashes.items()})
        # One whose branch holds a skipped id's work never reached the push (#672): held
        # for that id, as one built on it, and its dependents wait.
        why.update({name: (skipped[name], "built_on") for name in holds})
        causes.update(holds)
        if red:
            # A line this fold merged the base into (#893): the base may be what is red, and
            # the line keeps that merge, so the step is the line's, not a PR's.
            took_base = tgt in based
            said = (f" (this run merged {base_ref} into {line} before the re-gate — {base_ref} "
                    f"itself may be red)" if took_base else "")
            # A re-gate that reached no verdict (#1060) is not green either, so the carry
            # holds the same way, under words that do not call the line red.
            verdict = ("reached no verdict" if red[1] == "unverifiable" else "is red")
            facts = _regate_facts(tgt, line, red[1], regates.get(tgt, {}))
            hint = "line" if took_base else "open"
            runner = _regate_runner_error(red[1], regates.get(tgt, {}))
            if runner:      # nothing was run: neither the line nor the base is at fault (#1293)
                verdict, said, hint = "failed", (" on a configuration error of `[gates] runner` "
                                                 f"({runner}), not on the line"), "runner"
            why.update({name: (f"the re-gate of {line} carrying it {verdict}{said}: {facts}",
                               hint) for name in carried})
        elif tgt in folded:
            integ[tgt], folded_tips[tgt] = folded[tgt][0], tips[tgt]
            if finished_heads is not None:
                finished_heads.update({n: put[n] for n in carried if n in put})
            carried_on[tgt] = (f"flow: carried {', '.join(carried)} (finished in an earlier "
                               f"run) onto {line} at {tips[tgt]} before wave 0 — this run's "
                               f"{tgt[0]} @ {tgt[1]} bundles build on it.")
        # A stop of this fold asked to re-issue without its id (#912): recorded only while
        # that id's line still gives the stop's message, which a later failure replaces.
        for name, said in stops.said.items():
            if name not in rerun.said and why.get(name, ("", ""))[0] == said:
                rerun.take(stops, name)
                kept.append((why, name))
    # Each stop taken, made again from the record as it now stands (#912): made as it raised,
    # it knew no later stop, of its fold or another target's, and it counted every earlier
    # stop of its fold, one whose message the fold then replaced among them.
    for why, name in kept:
        why[name] = (rerun.again(name), why[name][1])
    # 4. Every target's lines, each naming the lines of the re-run as now recorded.
    for tgt, ids, line, base_ref, _tip, why, _heads, causes in judged:
        if tgt in carried_on:
            print(carried_on[tgt], file=sys.stderr)
        for d in ids:
            if d.name in why:
                held.add(d.name)
                reason, hint = why[d.name]
                hint, _, head = hint.partition(":")     # "tip:<judged head>" carries it
                with_ = partners.get(d.name, [])
                advice = _CARRY_HINTS[hint].format(
                    name=d.name, line=line, iid=d.name.removeprefix("issue_"),
                    cause=causes.get(d.name, ""), base=base_ref, partners=", ".join(with_),
                    ids=", ".join(p.removeprefix("issue_") for p in with_), head=head,
                    next_line=integrate.reissue_line(cfg, tgt[1], rerun))
                print(f"flow: {d.name} (finished in an earlier run) is not carried onto "
                      f"{line}: {reason} — holding "
                      f"{', '.join(dependents.get(d.name, [])) or 'no bundle'} this run; "
                      f"{advice}.", file=sys.stderr)
    # A finished id with no patch that reaches a held one waits with it (#728), so its own
    # plain `Depends on` dependents wait too (`_runnable`). No line of its own: the held
    # one's line above names the bundles that reach it through this one.
    held.update([n for n, d in bare.items()
                 if any(c in held for c in _reached(cfg, d, cands, bare))])


def _audit_wave_overlap(wave: list[Path]) -> None:
    """Advisory (#wave-model): flag two bundles in one wave whose patches touch a shared
    file. A wave holds only non-conflicting work by construction, so any overlap is a
    conflict the planner did not declare (it would otherwise have split them into separate
    waves). Loud, but never a stop — the integration fold (and the optional re-gate) is the
    hard check."""
    touched = {d.name: waves.diff_files(d / "patch.diff") for d in wave}
    touched = {n: fs for n, fs in touched.items() if fs}
    names = sorted(touched)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            shared = touched[a] & touched[b]
            if shared:
                print(f"flow: ⚠ {a} and {b} both touch {', '.join(sorted(shared))} but "
                      f"neither declares `Conflicts with` the other — a likely undeclared "
                      f"conflict; review before merge.", file=sys.stderr)


def _conflict_partners(partners: Collection[str]) -> str:
    """``issue_10's`` / ``issue_10's, issue_12's`` — whose change a held bundle's clashes with."""
    return ", ".join(f"{p}'s" for p in partners)


def _own_prereqs(cfg: Config, name: str, partners: Collection[str]) -> list[str]:
    """The bundles of ``partners`` that held bundle ``name`` says it builds on, as the fold
    judged them (#747, :func:`integrate._prerequisites`): a clash with one is fixed by
    rebuilding ``name``'s branch on that one's, never by a ``Conflicts with`` edge to it."""
    own = integrate._prerequisites(cfg, cfg.find_bundle(name.removeprefix("issue_")))
    return [p for p in partners if p in own]


def _prerequisite(name: str, own: list[str]) -> str:
    """``issue_10 is issue_21's own prerequisite``: held bundle ``name``'s partners ``own``
    that it says it builds on (#747, :func:`_own_prereqs`)."""
    return (f"{', '.join(own)} {'is' if len(own) == 1 else 'are'} {name}'s own "
            f"prerequisite{'' if len(own) == 1 else 's'}")


def _rebuild_on(name: str, own: list[str]) -> str:
    """The step for held bundle ``name`` whose partners ``own`` are its own prerequisites
    (#747, :func:`_own_prereqs`)."""
    return f"{_prerequisite(name, own)}: rebuild {name}'s branch on {_conflict_partners(own)}"


def _announce_conflict_holds(cfg: Config, held: Mapping[str, tuple[list[str], list[str]]],
                             names: Collection[str], k: int, *, wave: Collection[str] = (),
                             finished: Collection[str] = ()) -> None:
    """One stderr line per bundle of ``names`` the wave-``k`` fold just held out of the line:
    its branch conflicts with the bundles named, with the files. Each is said to be where it
    is: one of ``wave``, merged before it in the same wave (#674); or already on the line
    (#747), from an earlier wave, or a finished id the carry put there (``finished``). A
    partner the held bundle says it builds on comes with the step: rebuild its branch on
    that one's (:func:`_own_prereqs`). Printed before the next wave builds."""
    for name in names:
        partners, paths = held[name]
        groups = ((f"merged before it in the same wave {k}", [p for p in partners if p in wave]),
                  ("already on the line from an earlier wave",
                   [p for p in partners if p not in wave and p not in finished]),
                  ("already on the line, finished in an earlier run",
                   [p for p in partners if p not in wave and p in finished]))
        whose = ", and ".join(f"{_conflict_partners(ps)}, {where}" for where, ps in groups if ps)
        own = _own_prereqs(cfg, name, partners)
        fix = f"{_rebuild_on(name, own)}; " if own else ""
        print(f"flow: {name} held out of the integration fold — its change conflicts with "
              f"{whose} (conflicts in {', '.join(paths)}); {fix}bundles that depend on it or "
              f"are its `Conflicts with` partners are held this run.", file=sys.stderr)


def _report_conflict_holds(cfg: Config,
                           held: Mapping[str, tuple[list[str], list[str]]]) -> None:
    """At the end of the run, one stderr line per bundle a fold held out of the line for a
    conflict (#674, #747), with the step to take: a ``Conflicts with`` declaration of the
    partners that are not its own prerequisites (:func:`_own_prereqs`), proposed for the
    human — no brief is written — then a rebuild on a base that holds every partner; with
    only its own prerequisites, the rebuild of its branch on theirs."""
    for name, (partners, paths) in held.items():
        own = _own_prereqs(cfg, name, partners)
        others = [p for p in partners if p not in own]
        if others:
            step = _CONFLICT_STEP.format(ids=", ".join(p.removeprefix("issue_") for p in others),
                                         name=name, partners=", ".join(partners))
            step = (f"{_prerequisite(name, own)}. " if own else "") + (
                f"Proposed, for you to confirm: {step}.")
        else:
            step = f"{_rebuild_on(name, own)}, then re-run."
        print(f"flow: {name} was held out of this run's integration line — its change "
              f"conflicts with {_conflict_partners(partners)} ({', '.join(paths)}). {step}",
              file=sys.stderr)


# Terminal: finished (COMPLETE), deliberately abandoned (DISCONTINUED), or settled in the
# tracker outside a cycle (RESOLVED, #302). A bundle left in ANY other state when the driver
# stops driving it is work in flight — it will not be published, and nothing else advances
# it this run.
_TERMINAL = (state.COMPLETE, state.DISCONTINUED, state.RESOLVED)


def _lineage_children(record: dict) -> list[str]:
    """The child ids a lineage record's ``children`` edge names, or ``[]`` — never raises.

    The value-level half of the tolerance :func:`split.read_lineage` gives the FILE
    (``split.py:373``), mirroring :func:`split._recorded_depth` (``split.py:405``): the
    reader abstains on a file it cannot parse, this abstains on a VALUE it cannot format
    with. ``{"children": 7}`` and ``{"children": [1, null]}`` are valid JSON with a valid
    ``version``, so the reader hands them straight back — and ``" ".join(...)`` on either
    raises ``TypeError`` out of :func:`flow_ids`, aborting the run on a hand-edited
    provenance file exactly as a raising reader would. Tolerating the file but not its
    contents would only move the throw one line down.
    """
    value = record.get("children")
    if not isinstance(value, list):
        return []
    # Stripped, so a hand-added space cannot render an uncopyable `pdca flow " 469 "` hint;
    # `split.validate` only ever writes `[A-Za-z0-9._-]+` tokens (``split.py:281``).
    return [c.strip() for c in value if isinstance(c, str) and c.strip()]


def _terminal_hint(d: Path, s: str, *, no_pr: bool = False) -> str:
    """What an operator can DO about a bundle the drive set skipped as terminal, or ``""``.

    One hint, on the one shared path (issue #468). Both ``pdca flow <id>`` and ``pdca flow
    <id> <id>`` reach a terminal bundle through :func:`flow_ids`'s filter below, so the
    recovery advice cannot differ by CLI arity — which is exactly how the single-id route
    came to print ``rm -rf`` at a SPLIT PARENT while the batch route printed a bare skip.

    Deleting a split parent is destructive: its ``split-lineage.json`` (``split.py:47``) is
    the only on-disk record of the split's edges, so ``rm -rf`` there orphans the children
    the parent already produced. A record carrying a ``children`` key IS a split parent
    (independent optional edges, ``children`` iff split — ``split.py:392``), so the key's
    mere PRESENCE suppresses the destructive advice; only the ability to NAME the children
    depends on the value being usable (:func:`_lineage_children`).

    ``no_pr`` (#926): :func:`flow_ids` has just held ``d`` because its accepted patch is on
    no PR, and printed the hold line with the way out (:func:`_check_no_pr`). The ``rm -rf``
    advice is then dropped, since the fix is to publish the accepted work, not to delete it.
    """
    record = split.read_lineage(d) or {}
    if "children" in record:
        kids = _lineage_children(record)
        if kids:
            return (f"split into children — nothing to run here; drive them instead with "
                    f"`pdca flow {' '.join(kids)}`. Do not delete this bundle: its "
                    f"{split.LINEAGE} is the only on-disk record of the split.")
        return (f"split into children, but its {split.LINEAGE} names none readably — "
                f"nothing to run here. Do not delete this bundle; read that file (or the "
                f"parent's tracker issue) to find the child bundles.")
    if s == state.RESOLVED:
        # Verbatim from the single-id CLI short-circuit this shared path replaces
        # (`cli.py:631-635` on f7876f2). The remediation names the WHOLE file (#302
        # review round 15): deleting only the `resolved` key would leave the closure-era
        # notes.json in place, and ensure_notes refuses to re-fetch while it exists — so
        # Plan would brief from the pre-reopen thread.
        return ("tracker item resolved outside a cycle — nothing to run. Reopen it in the "
                "tracker (a reachable GitHub tracker is then picked up here automatically; "
                "otherwise rename notes.json away — e.g. to notes.superseded-by-reopen.json "
                "— so the next Plan re-fetches the fresh thread) to plan it again.")
    if s == state.COMPLETE:
        return "" if no_pr else f"already complete — nothing to run. To redo it: rm -rf {d}"
    return ""


#: The ``holds`` reason of an accepted bundle whose accepted patch is on no PR against its
#: target (#926, :func:`_no_pr`). ``cli._results_rc`` reads it as a hold: exit 3.
NO_PR_HOLD = "no-pr"

#: The ``holds`` reason of a bundle held before it was built, under ``[driver].wave_mode =
#: "none"``, because a prerequisite's accepted work has not merged into its base (#844,
#: :func:`_none_prereqs`). ``cli._results_rc`` reads it as held before it was built, like
#: ``"base"``: exit 3, not a failure, though the bundle is not COMPLETE.
UNMERGED_HOLD = "unmerged"


@dataclasses.dataclass
class _NoPrCheck:
    """One run's no-PR check (#926), shared by every reader of the run that reaches a bundle:
    :func:`flow_ids`' terminal filter, :func:`_adoptable` and the end of
    :func:`_drive_and_act`, each through :func:`_check_no_pr`. ``answers`` maps each bundle
    name the check has read to :func:`_no_pr`'s answer ("" = on its PR), so a bundle two
    readers reach is read and held once. ``noted`` is the run's set of bundles whose record
    with no patch digest stderr has had a note about: the one set :func:`_note_no_digest`
    keeps too (#865), so such a record gets one ``flow: note`` line a run, from whichever
    reader reaches it first."""
    answers: dict[str, str] = dataclasses.field(default_factory=dict)
    noted: set[str] = dataclasses.field(default_factory=set)


def _publish_cmd(cfg: Config, d: Path, target: tuple[str, str, str | None]) -> str:
    """``pdca publish <id>`` for accepted bundle ``d``, as a no-PR hold gives it (#926), with
    what publish needs first where the files show it would refuse ``d`` as it stands, in the
    order publish refuses:

    - none mode's refusals (``publish.none_base_refusal``), its text alone, with its way out:
      a brief with an edge that can never land on its base (#844), which publish refuses
      before any other step, an ``Onto branch`` brief's included; else a target base that is
      a branch another bundle's record names (#927), which no ``Onto branch`` brief reaches.
    - a hand-declared ``Stacks on`` parent with no branch publish can chain onto
      (``publish._stack_base_branch``, the reader publish's refusal uses): one archived to
      ``completed/``, as publish reads an active parent only (``publish._stacks_on_branch``,
      as the scheduler takes no archived ``Stacks on`` parent, ``waves.check_dep_graph``),
      though the check judges ``d``'s PR against the branch that parent published
      (``publish.pr_target``); or one whose record names no branch at all. Never under none
      mode, where no ``Stacks on`` chains (``publish._stack_parents``, #844).
    - merge mode's base guard (#411, ``publish.merge_base_refusal``), which opens no PR
      against a branch another bundle produced: a ``Stacks on`` parent's, a recorded stack
      base, or a target base another bundle published.

    For an ``Onto branch`` it says what publish needs that only the host can show: an open PR
    whose head is that branch, which publish adds its commit to and refuses without
    (``publish._publish_stacked``). Never raises: a precondition that cannot be read is left
    out, and publish's own refusal then names it."""
    cmd = f"`pdca publish {d.name.removeprefix('issue_')}`"
    kind, _repo, base = target
    try:
        none_refusal = publish.none_base_refusal(cfg, d)   # "" outside none mode
        if none_refusal:
            return (f"{cmd} (publish refuses it as it stands: "
                    f"{none_refusal.removeprefix('publish: ').rstrip('.')})")
        if kind == "stacked":
            onto = brief.onto_branch(d / "brief.md")
            return (f"{cmd} (it adds a commit to the open PR whose head is "
                    f"{onto[1] if onto else base}, and refuses while none is: open that PR "
                    f"first, or drop the `Onto branch` from the brief for a PR of its own)")
        parents = publish._stack_parents(cfg, d)
        unchained = bool(parents) and not publish._stack_base_branch(cfg, d)
        archived = unchained and bool(publish._stacks_on_branch(cfg, d, archived=True))
        refusal = publish.merge_base_refusal(cfg, d)
    except Exception:  # noqa: BLE001 — the step's wording never fails the check
        return cmd
    drop = "or drop that `Stacks on` from the brief"
    needs: list[str] = []       # each refusal, in publish's order, with its way out
    if unchained:
        p = parents[0]
        needs.append(f"its `Stacks on` parent {p} is archived, and publish chains a PR only onto "
                     f"an active parent's branch: move {cfg.find_bundle(p)} back to "
                     f"{cfg.bundle(p)}, {drop}" if archived else
                     f"no publish record of its `Stacks on` parent {p} names a branch: publish "
                     f"{p} (or restore its publish.json), {drop}")
    if refusal:
        # A `Stacks on` PR chained onto its parent's branch, or else publish's own refusal as
        # it prints it, with its way out (`publish.MERGE_BASE_FIX`).
        needs.append("merge mode opens no PR against a `Stacks on` parent's branch (#411): set "
                     f'`[driver].wave_mode = "stack"`, {drop}' if kind == "stacked-pr" else
                     refusal.removeprefix("publish: ").rstrip("."))
    return f"{cmd} (publish refuses it as it stands: {'; and '.join(needs)})" if needs else cmd


def _no_pr(cfg: Config, d: Path, *, pushed: Collection[str] | None = None,
           noted: set[str] | None = None) -> str:
    """Why accepted bundle ``d``'s accepted patch is on no PR against its target (#926), and
    the step to take, or "" when it is, or when there is nothing to put on one: ``d`` is not
    COMPLETE, ships no patch (a close / no-fix, ``publish.py``'s own early exit) or names no
    usable target (publish skips it). Reads files only — never ``gh``.

    ``pushed`` is the run's set of bundles whose publish pushed this run (``_publish_bundle``,
    #593), for a bundle the run accepted; ``None`` for one an earlier run accepted (a re-run).
    A bundle the run accepted and did not push has no PR of this patch, whatever its record
    says: an iterate keeps the earlier attempt's ``publish.json``. Otherwise the record
    (``publish.json``) must exist, name a PR (``pr_url``), be for the target the brief gives
    now (``publish.pr_target``) and be for the ``patch.diff`` the bundle holds now: every
    patch digest it carries must be that patch's (``merged.for_this_patch``, #865 — the PR's
    own ``patch_digest``, and a merge-mode marker's, #839). A record with no digest at all was
    written before publish recorded one: trusted, and on a re-run said on stderr, once a run
    when ``noted`` is the run's set (:class:`_NoPrCheck`). That is the one exception.
    Fail-closed: a brief, record or ``patch.diff`` that cannot be read is held, and so is a
    hand-declared ``Stacks on`` whose parent has no branch on record, since the base its PR
    belongs on is then not known (never under ``[driver].wave_mode = "none"``, where no
    ``Stacks on`` chains and the target is the brief's own base, #844).

    Under ``[driver].wave_mode = "none"`` only (#927), a record is also on target when it is
    for the target an existing ``stack-base`` marker path gives (``publish.pr_target``'s
    ``recorded``, the check's one read of the marker in that mode); since #844 that is the
    same target, the brief's own base. In stack and merge mode the one target is the marker's
    as publish applies it. The record is parsed once a call, and every part of the check (the
    PR, both targets, the patch digest) judges that one snapshot. Under none mode this is also
    the record test a dependent's prerequisite must pass before the dependent is built
    (:func:`_none_prereqs`).

    The step a hold gives is ``pdca publish <id>``, with what publish needs first where the
    files show it would refuse ``d`` as it stands (:func:`_publish_cmd`), or none, for a
    parent with no branch, which publish refuses. A record that names no PR may still be on
    one this check cannot see (it never asks the host): a PR opened by hand, or an earlier
    attempt's PR still open on the same branch, for which ``gh pr create`` opens no second
    one. Its line says so, and that the step then is to put that PR's URL in the record's
    ``pr_url``. Under none mode a PR a stack-mode publish chained onto a ``Stacks on`` parent's
    branch is on no target (none chains, #844): its line warns that the step moves that PR's
    branch and opens a second PR while it is open, and says to close or retarget it first
    (``publish.stacked_pr_warning``, which :func:`publish.publish` prints too). A refusal only
    the host, the target checkout or a gate can show (T4, host CI, a line tip a later run
    replaced, a patch that no longer applies) is publish's own line to name."""
    iid = d.name.removeprefix("issue_")
    try:
        if state.state(d) != state.COMPLETE:
            return ""
        shipped = merged.has_patch(d)
        target = publish.pr_target(cfg, d) if shipped is not False else None
        if target is None:
            return ""
        # The record, parsed once (#927): every part of the check below judges this one
        # snapshot, so a record replaced while the check runs cannot answer two parts apart.
        rec = publish._publish_record(d)
        # Under "none" alone, the target an existing marker path gives (#927), and a record on
        # it is judged against it. Since #844 that is the brief's own base, the same as the
        # target above (no `Stacks on` chains there), so this block changes nothing in that
        # mode; it stays as #927 wrote it. Stack and merge mode take the one target, the
        # marker's as publish applies it.
        if cfg.wave_mode == "none" and isinstance(rec, dict):
            other = publish.pr_target(cfg, d, recorded=True)
            if other is not None and other != target and publish.on_pr_target(rec, other):
                target = other
        kind, repo, base = target
        parent = brief.stacks_on(d / "brief.md")[0] if kind == "stacked-pr" else ""
    except Exception as exc:  # noqa: BLE001 — a bundle that cannot be read is not clean
        return (f"it could not be checked ({type(exc).__name__}: {exc}). Fix what that names, "
                f"then re-run.")
    if shipped is None:
        return ("its patch.diff cannot be read, so no PR is known to hold it. Restore that "
                "file, then re-run.")

    def step() -> str:
        return f"Publish it with {_publish_cmd(cfg, d, target)}, then re-run."

    if base is None:
        by, release = unfinished.told(cfg.find_bundle(parent))
        if by:       # that record is no evidence then, whatever it names (#1297)
            return (f"its brief stacks it on {parent}{by}, so the base its PR belongs on is "
                    f"not known. {release}, then re-run.")
        lost = (f"its brief stacks it on {parent} (`Stacks on`), but no publish record of "
                f"{parent} names a branch, so the base its PR belongs on is not known")
        return (f"{lost}, and publish refuses it. Publish {parent} (or restore its "
                f"publish.json), or drop that `Stacks on` from the brief, then re-run.")
    if pushed is not None and d.name not in pushed:
        return f"this run accepted it, but no publish of it completed this run. {step()}"
    if not isinstance(rec, dict):
        if rec is None and not (d / "publish.json").exists():
            return f"it has no publish record (publish.json). {step()}"
        return f"its publish record (publish.json) cannot be read. {step()}"
    url = rec.get("pr_url")
    if not isinstance(url, str) or not url:
        if kind == "stacked":     # publish records an `Onto branch` commit only with its PR
            return f"its publish record names no PR. {step()}"
        branch = rec.get("branch")
        branch = branch if isinstance(branch, str) and branch else "its branch"
        opened = (f"a PR from {branch} into {base} is open (one opened by hand, or an earlier "
                  f"attempt's)")
        if merged.for_this_patch(d, rec):
            return (f"its publish pushed the accepted patch.diff to {branch}, but its record "
                    f"names no PR. If {opened}, `gh pr create` opens no second one, and that "
                    f"PR holds the patch: put its URL in publish.json's `pr_url`, then re-run. "
                    f"If none is, publish it with {_publish_cmd(cfg, d, target)}, then re-run.")
        return (f"its publish record names no PR. {step()} If {opened}, `gh pr create` opens no "
                f"second one, but the publish pushes the accepted patch.diff to {branch} "
                f"first: then put that PR's URL in publish.json's `pr_url`, and re-run.")
    if not publish.on_pr_target(rec, target):
        where = {"stacked": " (its `Onto branch`)",
                 "stacked-pr": " (the branch its `Stacks on` parent published)"}.get(kind, "")
        # Under "none", a PR stack mode chained onto a `Stacks on` parent's branch: what the step
        # does to it while it is open, from this one snapshot of the record (#844).
        moved = publish.stacked_pr_warning(cfg, d, rec)
        return (f"its PR ({url}) is for {rec.get('repo', repo) or '?'} @ "
                f"{rec.get('base') or '?'}, but its brief now targets {repo} @ {base}{where}. "
                f"{step()}" + (f" {moved}" if moved else ""))
    fits = merged.for_this_patch(d, rec)
    if fits is False:
        if kind == "stacked":
            return (f"the PR its commit went onto ({url}) holds an earlier attempt, not the "
                    f"accepted patch.diff. {step()}")
        return (f"its PR ({url}) was published from another patch.diff than the accepted one "
                f"(an earlier attempt). {step()} While that PR is open, the publish pushes the "
                f"accepted patch.diff to its branch, but `gh pr create` opens no second PR for "
                f"it: then put that PR's URL back in publish.json's `pr_url`, and re-run (or "
                f"close that PR first, for a new one). If that PR has merged and publish "
                f"refuses the accepted patch (it changes what the earlier attempt changed), "
                f"rebuild {d.name} on its base first (`pdca signoff {iid} --iterate-do`), then "
                f"accept and publish the rebuild.")
    if fits is None and pushed is None and (noted is None or d.name not in noted):
        if noted is not None:
            noted.add(d.name)
        cmd = _publish_cmd(cfg, d, target)
        again = (f"If {d.name} was rebuilt after its commit went onto that PR, publish it with "
                 f"{cmd}." if kind == "stacked" else
                 f"If {d.name} was rebuilt after that PR was published, re-publish it with "
                 f"{cmd}; if publish refuses it (the accepted patch changes what that PR "
                 f"changed), rebuild {d.name} on its base (`pdca signoff {iid} --iterate-do`), "
                 f"then accept and publish the rebuild.")
        print(f"flow: note — {d.name}'s publish record ({url}) has no patch digest (it was "
              f"written before publish recorded one), so whether that PR holds the accepted "
              f"patch.diff cannot be confirmed; it is trusted. {again}", file=sys.stderr)
    return ""


def _check_no_pr(cfg: Config, d: Path, run: _NoPrCheck, *,
                 pushed: Collection[str] | None = None) -> str:
    """:func:`_no_pr` for ``d``, once per run: ``run`` is the run's one :class:`_NoPrCheck`,
    which every reader shares, so a bundle two of them reach is read, held and noted once. A
    bundle on no PR gets its hold line here, the first time."""
    if d.name not in run.answers:
        why = run.answers[d.name] = _no_pr(cfg, d, pushed=pushed, noted=run.noted)
        if why:
            print(f"flow: {d.name} held — its accepted patch is on no PR against its target: "
                  f"{why}", file=sys.stderr)
    return run.answers[d.name]


def _no_pr_holds(holds: dict[str, str] | None, run: _NoPrCheck | None) -> None:
    """Write each bundle :func:`_check_no_pr` held into the caller's ``holds`` (#926), keyed as
    the results map is: the one writer of a ``"no-pr"`` hold."""
    if holds is not None and run is not None:
        holds.update({n.replace("issue_", ""): NO_PR_HOLD
                      for n, why in sorted(run.answers.items()) if why})


def _warn_abandoned(bundles: list[Path], *, why: str) -> None:
    """Name every bundle the driver is walking away from un-terminal (issue #260).

    ``_drive_wave`` stops at two points that are NOT "everything finished": the pass budget
    ran out, and a pass made no progress. A bundle left non-terminal at either is never
    advanced and never published (the caller publishes only COMPLETE), so the run would
    otherwise report as though it had finished cleanly while a bundle's next iteration was
    silently dropped. Say which, say why, say how to resume.

    The predicate is **"not terminal"**, not a hand-listed set of iterate states — that is
    exactly what the issue asks for, and the difference is load-bearing. ``UNPLANNED`` must be
    included: an ``iterate-plan`` recorded on the LAST allowed pass is applied immediately
    even under ``apply_now=False`` (it only archives → UNPLANNED, no rebuild), so the cap
    fall-through finds that bundle UNPLANNED — and ``flow_batch``'s resume set *excludes*
    UNPLANNED, so it would silently drop out of the next unattended sweep as well. Inside
    ``_drive_wave`` an UNPLANNED bundle can only mean "re-opened by iterate-plan": both
    ``flow_batch`` and ``flow_ids`` filter never-briefed bundles out (loudly) before driving,
    so this can never mis-flag an issue the planner simply skipped. PLANNED / BUILT / CHECKED
    likewise mean ``_build_all`` could not advance the bundle — also in flight.
    """
    stranded = [(d, state.state(d)) for d in bundles if state.state(d) not in _TERMINAL]
    if not stranded:
        return
    print(f"flow: {why} — {len(stranded)} bundle(s) left un-terminal and NOT published:",
          file=sys.stderr)
    for d, st in stranded:
        issue_id = d.name.removeprefix("issue_")
        held = unfinished.short(d)   # by its record: a `pdca flow` alone resumes nothing (#1297)
        # …"once this run has ended" (#565): the run still HOLDS every bundle it names here
        # — it walked away from driving them, not from the run — and goes on to sweep,
        # publish and Act. A second `pdca flow` over one of them, typed while this run is
        # alive, is refused; the command is the right one, its time is after this run.
        print(f"flow:   {d.name} [{st}]{held} — {'release it, then ' if held else ''}resume "
              f"with `pdca flow {issue_id}` once this run has ended (it still holds this "
              f"bundle)", file=sys.stderr)


def _report_held(held: dict[str, str]) -> None:
    """The per-name "held this run" report of the resume path's tolerance (#191).

    ONE definition, read by :func:`flow_batch`'s resume sweep and by split adoption
    (#469), so the two cannot drift: a bundle whose declared dependency cannot be resolved
    is named, left in-flight, and the run carries on — an unschedulable bundle never aborts
    a run.

    What the hold COSTS the run is the CALLER's, and this line promises nothing about it: a
    held ADOPTED CHILD is dropped from the drive set and the results map (work this run
    created and could not schedule is not work it did, :func:`_adopt_split_children`), while
    a held id the operator NAMED stays in the map as PLANNED and the run FAILS, because a run
    owes an answer for every id it was given
    (``test_a_named_id_in_the_re_scheduled_tail_is_held_not_lost``).
    """
    for name, reason in sorted(held.items()):
        print(f"flow: {name} held this run — {reason}; left in-flight (resolve it, then "
              f"re-run).", file=sys.stderr)


def _excluded(d: Path, what: str, why: drive_claim.Refusal) -> None:
    """The one line for a bundle this run reached IMPLICITLY — the CSV sweep, a split's
    children — and may not drive (#565): another live run holds it, or this run could not
    record a claim on it. Exclusion, not refusal: nobody named it, so the run goes on with
    the rest. ``what`` is how it was reached, in the shape of :func:`_report_refused`'s own
    "NOT adopted: …" reports."""
    iid = d.name.removeprefix("issue_")
    if why.held:
        print(f"flow: {d.name} — {what}: {why.reason}, so it is that run's to drive (if it "
              f"ends without finishing it, resume it with `pdca flow {iid}`)", file=sys.stderr)
    else:
        print(f"flow: {d.name} — {what}: {why.reason}. To drive it, {why.remedy}, then "
              f"resume it with `pdca flow {iid}`", file=sys.stderr)


# ----------------------------------------------------------------------------
# Split adoption (issue #469, mechanics from #449) — a bundle that reaches
# ``close-disposition = split`` WHILE THIS RUN IS DRIVING IT hands its children back to the
# run, instead of stranding them PLANNED for a hand-typed ``pdca flow <child-ids>``.
#
# Implemented ONCE, on the shared drive path (#468): ``cli._flow`` routes BOTH CLI shapes
# through :func:`flow_ids` → :func:`_drive_and_act`, and ``flow_batch``'s drive phase is
# that same call — so entry-point parity here is structural, not something two
# implementations have to be kept in step about (which is exactly what five iterations of
# #449 could not do).
#
# Adoption follows the LINEAGE EDGE, never the disk: a run adopts the children of the
# bundles IT IS DRIVING (transitively — an adopted child that splits in its turn is adopted
# in ITS wave), so the deliberate difference between ``flow_ids`` and the CSV resume sweep
# survives. It is bounded by ADOPTION, not by arithmetic (#473): a bundle already in the
# drive set is never adopted again, a candidate is examined at most once per splice, and
# every adopted child is a bundle already on disk — so each splice consumes a finite set and
# a chain of splits stops. The pass pool then funds every wave that chain produced
# (:func:`_pass_pool`) instead of truncating a schedule the run itself created.
#
# A bundle ALREADY terminal on a split when the run STARTS is the RECOVERY case (#473) — the
# children an earlier run (a crash, a ``^C``, a split accepted in another session) left
# PLANNED. ``flow_ids`` still SKIPS such an id, because a terminal bundle has nothing to
# build, and still prints :func:`_terminal_hint`'s non-destructive advice; what is new is
# that it hands the bundle on as an adoption SEED. The seed's children are spliced by this
# same code at ``k = -1`` ("the wave before wave 0"), under the same guards, the same
# reschedule and the same announcements a mid-run split gets — recovery is one more USE of
# the adoption path, never a second mechanism beside it.
# ----------------------------------------------------------------------------
#: The close-disposition ``split.accept`` writes into a parent it has decomposed
#: (``split.py:635``). Spelled here rather than imported because the split command owns
#: that write; this module only READS the marker it leaves.
SPLIT_DISPOSITION = "split"

#: The only id shape a lineage record can legitimately name. ``split.validate`` refuses
#: anything else at WRITE time — "ids may hold letters, digits, dot, underscore and hyphen
#: only" (``split.py:297``) — so this is the reader's half of that rule, mirrored rather
#: than imported (the split command owns what it writes; this module owns what it is
#: willing to drive, and the record between them is a file an operator can hand-edit).
#: Enforcing it here is what lets every branch below interpolate the id and the bundle name
#: into a report unquoted: a value containing a newline would otherwise break one stderr
#: line into two, the same "uncopyable hint" hazard :func:`_lineage_children`'s strip
#: (``flow.py:694``) exists to close. ``.`` / ``..`` need no special case (the writer
#: excludes them, ``split.py:297``): ``cfg.bundle`` prefixes ``issue_``, so they can only
#: ever name the ordinary directories ``issue_.`` / ``issue_..``, never a parent.
_PLAIN_ID = re.compile(r"[A-Za-z0-9._-]+")


def _real(p: Path) -> Path | None:
    """``p`` with every symlink resolved, or ``None`` if it will not resolve (a symlink loop,
    a permission wall). ONE resolver, so adoption's two questions about a path — really
    inside the bundle root (:func:`_inside_bundle_root`)? really a directory this run already
    drives (:func:`_adoptable`)? — cannot answer with different notions of "really". Both
    callers refuse a ``None``; neither ever raises."""
    try:
        return p.resolve()
    except Exception:  # noqa: BLE001 — a path that will not resolve is not one this can
        # vouch for. Refuse it; never raise.
        return None


def _child(cfg: Config, cid: str) -> Path | None:
    """The bundle a split's lineage names as its child ``cid`` (``cfg.bundle``), or None
    when that bundle is held (:mod:`hold`), by this run (#1127) or by its record on disk
    (#1294): the one way a lineage walk reaches a child, so no walk adopts, walks through or
    reads a held one. What it is, its own hold line has said for the first; for the second the
    walk says it (:func:`_held_on_disk`, #1297)."""
    d = cfg.bundle(cid)
    return None if hold.held(d) is not None else d


def _held_on_disk(cfg: Config, cid: str) -> Path | None:
    """The bundle that a split's lineage names as its child ``cid`` where its record on disk is
    what holds it (#1297), so that a walk :func:`_child` keeps from it can name it; else None."""
    d = cfg.bundle(cid)
    return d if _PLAIN_ID.fullmatch(cid) and hold.held(d) == hold.UNFINISHED else None


def _inside_bundle_root(cfg: Config, d: Path) -> bool:
    """True iff ``d`` is REALLY a direct child of the bundle root — symlinks resolved.

    Containment has to be decided on the RESOLVED path. ``cfg.bundle`` builds
    ``<bundle_root>/issue_<id>``, whose ``.parent`` is the bundle root by construction, so a
    lexical comparison answers "inside" for an ``issue_<id>`` that is a **symlink** to a
    directory anywhere on the filesystem — and the run would then drive, sign off and
    publish from a bundle outside the instance. Both sides are resolved, so an instance
    whose own root is reached through a symlink (a symlinked checkout, ``/tmp`` →
    ``/private/tmp``) still compares equal, and a child with no bundle yet resolves to its
    own canonical path — the "no brief.md" report is the one that names that case.

    Lexical traversal (``"../../etc"``) is NOT this guard's job and must not be left to it:
    ``realpath`` NORMALISES ``results/issue_../../etc`` back to ``results/etc``, which is
    inside the root by this test. :data:`_PLAIN_ID` rejects those ids before a path is ever
    built; the two guards are complementary, neither is redundant.

    A link that stays INSIDE the root (one ``issue_<id>`` aliasing another bundle) passes THIS
    test, and should: it names a bundle this instance owns. The hazard it carries — one
    DIRECTORY entering the run twice under two names — takes the run's drive set to see, so it
    is refused in :func:`_adoptable`, not by re-keying that run's sets by resolved path.
    """
    real, root = _real(d), _real(cfg.bundle_root)
    return real is not None and root is not None and real.parent == root


def _is_split_parent(d: Path) -> bool:
    """True iff ``d`` is terminal AND its close marker records a ``split``.

    Terminal is part of the predicate on purpose. ``split.accept`` writes the marker
    (``split.py:635``), but the human still confirms the decomposition at sign-off — the
    close fast path raises a §6 NEEDS-HUMAN for exactly that — so a parent still
    AWAITING_SIGNOFF (or sent back with ``iterate-do``) is a split nobody has accepted yet,
    and driving its children would spend whole cycles on work the next sign-off may reopen.
    Same predicate as :func:`_warn_abandoned`'s (``flow.py:759``): "not terminal" means
    "still in flight".

    The catch is TOTAL, for the reason the sibling reader this builds on spells out
    (:func:`split.read_lineage`, ``split.py:382-390``): a ``close-disposition`` whose bytes
    are not UTF-8 raises ``UnicodeDecodeError`` out of the *read*, where only ``OSError``
    was expected. A marker that cannot be read is not a split; it is never a verdict on the
    run.
    """
    if state.state(d) not in _TERMINAL:
        return False
    try:
        return (d / state.CLOSE_MARKER).read_text(
            encoding="utf-8").strip() == SPLIT_DISPOSITION
    except Exception:  # noqa: BLE001 — a hint that cannot be read must never end a run
        return False


def _has_plan_artifact(cfg: Config, d: Path) -> bool:
    """True iff ``d`` may enter this run's drive set: it has a ``brief.md`` — or is given one
    here, when it is a split parent a pre-#481 ``split --accept`` left without one (#597).

    The flow never drives a bundle with no Plan artifact: Do, Check, sign-off and publish
    all read the brief, and the first read (``_point_at_integration`` →
    ``publish._resolve_target``) raised ``FileNotFoundError`` out of the whole run. The
    intake filters only ever asked "UNPLANNED?", and a briefless bundle carrying a close
    marker or a ``patch.diff`` is past Do by :func:`state.state`'s own contract (#481), so
    it slipped through as BUILT. Called by every intake path — :func:`flow_ids`,
    :func:`flow_batch`'s sweep and :func:`_adopt_split_children` — and only AFTER the run
    holds the bundle's claim (#565), so a bundle another live run drives is never written.

    * A bundle with its own ``brief.md`` is never opened, let alone rewritten.
    * A split parent with none gets exactly what ``split --accept`` writes since #481
      (``split.py:937-939``): :func:`split._parent_plan` over its iterate-to-Plan archive,
      rendered by :func:`split._split_parent_brief` with the lineage record's children as
      bundle names, in record order. Reused, never re-implemented, so the two cannot drift.
    * Everything else — no usable archive, no usable children record, a briefless bundle
      that is not a split parent, a write that fails — is named on stderr with what to do,
      and kept out of the run. Never raises.
    """
    if (d / "brief.md").exists():
        return True
    iid = d.name.removeprefix("issue_")
    try:
        marker = (d / state.CLOSE_MARKER).read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001 — absent or unreadable: not a split parent
        marker = ""
    if marker != SPLIT_DISPOSITION:
        print(f"flow: {d.name} — no brief.md, NOT driven: it is past Do (a close marker or "
              f"patch.diff) with no Plan artifact, and a bundle is never driven without one. "
              f"Restore {d.name}/brief.md (an iterate-to-Plan archives it as "
              f"iteration-v<N>/brief.md), then `pdca flow {iid}`", file=sys.stderr)
        return False
    try:
        plan = split._parent_plan(d, cfg)
    except Exception as exc:  # noqa: BLE001 — skips this bundle, never the run
        # A SplitError is worded for `split --accept`: its reason, then "— refusing to
        # split" and that command's own retry. Only the reason belongs in a flow run; the
        # one remedy is the flow's.
        why = (str(exc).partition(" — refusing to split")[0]
               if isinstance(exc, split.SplitError) else f"{type(exc).__name__}: {exc}")
        print(f"flow: {d.name} — split parent NOT driven: {why}. Write {d.name}/brief.md "
              f"(slug, success criterion, repo + branch target), then `pdca flow {iid}`",
              file=sys.stderr)
        return False
    if plan is None:
        # `_parent_plan`'s "it has its own brief.md" (split.py:805-806): written since the
        # check at the top, by a writer the claim does not fence (drive_claim.py:42-46).
        return True
    children = _lineage_children(split.read_lineage(d) or {})
    if not children:
        print(f"flow: {d.name} — split parent with no brief.md, NOT driven: its "
              f"{split.LINEAGE} is missing, unreadable or names no children, so the brief "
              f"`split --accept` writes (which lists them) cannot be rebuilt. Write "
              f"{d.name}/brief.md (slug, success criterion, repo + branch target), then "
              f"`pdca flow {iid}`", file=sys.stderr)
        return False
    if not unfinished.may_write(d, "flow"):   # an unfinished gate run's record (#1294)
        return False
    text = split._split_parent_brief(d, plan, [cfg.bundle(c).name for c in children])
    tmp = d / ".brief.md.rebuild"
    try:
        # Whole or not at all: a half-written brief.md would read as the bundle's OWN brief
        # on the next run, and is never rewritten again.
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(d / "brief.md")
    except Exception as exc:  # noqa: BLE001 — a failed write skips this bundle, never the run
        with contextlib.suppress(OSError):
            tmp.unlink()
        print(f"flow: {d.name} — split parent with no brief.md, NOT driven: rebuilding it "
              f"from {plan[0]} failed ({exc}). Write {d.name}/brief.md, then "
              f"`pdca flow {iid}`", file=sys.stderr)
        return False
    print(f"flow: {d.name} — split parent had no brief.md (its split was accepted before "
          f"#481); rebuilt it from {plan[0]}, as `pdca split --accept` writes it",
          file=sys.stderr)
    return True


def _admit(cfg: Config, d: Path, claims: drive_claim.Run | None) -> bool:
    """:func:`_has_plan_artifact` for one intake path, letting go of the claim on a bundle
    it keeps out — this run will not drive it, so the ``pdca flow <id>`` it was told to run
    must not be refused by this very run (#565). Before that, a bundle the record of an
    unfinished beat holds is kept out with its line (#1294): nothing in it is read. The run was
    not given its name, or it was not held when the run began (:func:`unfinished_named`), so the
    rest goes on."""
    if not unfinished.stopped(d, "flow") and _has_plan_artifact(cfg, d):
        return True
    if claims is not None:
        claims.release(d)
    return False


def unfinished_named(cfg: Config, ids: list[str]) -> list[str]:
    """Which of ``ids``, that the operator named, are bundles that the record of an unfinished
    beat holds (#1297). Each one's line is out, and the run then drives none of ``ids``, as for a
    bundle that another run drives (#565): asked for by name, it is not to be left out in
    passing."""
    lines = {iid: line for iid in dict.fromkeys(ids)
             if (line := unfinished.stop_line(cfg.bundle(iid)))}
    for line in lines.values():
        print(f"flow: {line} No bundle was driven.", file=sys.stderr)
    return list(lines)


def _adoptable(cfg: Config, parent: Path, *, known: set[str],
               refused: list[tuple[str, str, str]],
               no_pr: _NoPrCheck | None = None) -> tuple[list[Path], list[Path]]:
    """The children of ``parent`` this run can drive, and the ones to WALK THROUGH —
    ``([], [])`` unless it split.

    Detect and validate in ONE step: a bundle that is not terminal on a ``split``
    (:func:`_is_split_parent`) has no adoptable children, so no caller can decide "is this a
    split" a second way.

    The ids come from the parent's ``split-lineage.json`` (:func:`split.read_lineage`,
    ``split.py:373``), read through the same tolerant :func:`_lineage_children` the terminal
    hint uses (``flow.py:679``) — a READ of a machine-readable record, never a parse of the
    prose breadcrumb ``accept`` leaves in ``build-notes.md`` (``split.py:627-634``), which
    is written for a human and is not a contract. A parent carrying the marker but no
    readable record is reported and skipped: that degrades to the operator's ``pdca flow
    <child-ids>``, never a crash and never a guess.

    EVERY entry is accounted for out loud, including the ones that never reach the loop:
    ``_lineage_children`` drops what it cannot format with (a non-string, an empty string)
    before this sees it, and a child dropped THERE would be stranded in silence — never
    adopted, never named, the operator left reading a sibling's ``unresolved dependency
    (601)`` as if 601 did not exist while a briefed bundle sits in the next directory. So what
    it refused is counted here from its own answer, never a second copy of its predicate.

    Each id is then filtered exactly as :func:`flow_ids` filters an explicitly named one: a
    bundle that does not exist or has no brief, and one already terminal, is named and
    dropped. An id LISTED TWICE yields one child, and an id that is not a plain tracker id
    (:data:`_PLAIN_ID`) or whose bundle is not really inside the bundle root
    (:func:`_inside_bundle_root`) is dropped as well, and so, with its line, is one that the
    record of an unfinished beat holds (#1297) — the lineage record is a file an operator can
    hand-edit, and ``cfg.bundle`` would happily build a path outside the root (the hazard
    ``split.validate`` guards at write time, ``split.py:297-311``) or the same bundle twice
    (which would enter the wave computation, the drive set and the announcement twice over).

    "The same bundle" is decided on the RESOLVED directory, not the name alone, because two
    names can be one bundle: an ``issue_<id>`` symlinked to another inside the root passes
    :func:`_inside_bundle_root` by design, and adopting it beside the bundle it aliases puts
    one directory in one wave twice — under ``lanes > 1``, two lanes on one bundle.

    One skip is NOT reported here: a child already in ``known`` — this run's drive set plus
    what a sibling parent has just claimed — is appended to ``refused`` for the caller to
    report AFTER the splice (:func:`_report_refused`), with the name the run holds that
    DIRECTORY under (the child's own, except for an alias), since that is the name whose
    disposition the report looks up. What is true about such a child is not yet decided at
    this point in the run, and the eager line said the wrong one of the two.

    One dropped child is not a dead end (#473). A child that is terminal **on a split of its
    own** cannot be driven — but the generation below it can still be sitting where an
    earlier run left it (a 500 → 601 → 701 chain abandoned part-way down). Those come back
    as the SECOND return value, for the caller's queue, so the walk continues by re-entering
    this reader under that child's name — with these same guards, and its grandchildren
    attributed to the parent that actually declared them — rather than by a second reader of
    the same lineage record. It is a pair, not one list, because the two are different
    claims: the first is work this run takes on, the second is a bundle to ASK about.

    A child already terminal is not adopted, but with ``no_pr`` (the run's no-PR check, where
    it publishes for real) a COMPLETE one is checked as a named id is (:func:`_check_no_pr`,
    #926): one whose accepted patch is on no PR is held, as ``pdca flow <child>`` would hold
    it, since re-running the parent is how that child is reached.
    """
    if not _is_split_parent(parent):
        return [], []
    record = split.read_lineage(parent) or {}  # tolerant by contract: never raises
    ids = _lineage_children(record)
    entries = record.get("children")
    entries = entries if isinstance(entries, list) else []
    if len(entries) > len(ids):
        # The record is echoed so the operator can recognise the child it failed to name —
        # bounded, and `repr`-quoted so a newline inside an entry cannot break the line in two.
        head, more = entries[:8], (f" (first 8 of {len(entries)})" if len(entries) > 8 else "")
        print(f"flow: {parent.name} — {len(entries) - len(ids)} of the {len(entries)} "
              f"entries in {split.LINEAGE}'s `children` name no usable child id, so they "
              f"were NOT adopted: the record reads {head!r}{more}. Repair that file (or "
              f"drive them by hand with `pdca flow <child-ids>`) — a child it fails to name "
              f"is a bundle nothing in this run will drive.", file=sys.stderr)
    if not ids:
        print(f"flow: {parent.name} — close-disposition '{SPLIT_DISPOSITION}' but no "
              f"readable children record ({split.LINEAGE}); its children were NOT adopted "
              f"— drive them with `pdca flow <child-ids>`", file=sys.stderr)
        return [], []
    # The run's drive set as DIRECTORIES: `known` is keyed by name, and the name a bundle is
    # driven under is not the only one that can reach it. First name wins, sorted, so the one
    # reported does not depend on set iteration order.
    driven: dict[Path, str] = {}
    for name in sorted(known):
        root_real = _real(cfg.bundle_root / name)
        if root_real is not None:
            driven.setdefault(root_real, name)
    out: list[Path] = []
    walk: list[Path] = []          # terminal on a split of their own — asked, not driven
    seen: set[str] = set()
    seen_real: set[Path] = set()
    for cid in ids:
        d = _child(cfg, cid)
        if d is None:
            held = _held_on_disk(cfg, cid)
            if held is not None and held.name not in seen:
                seen.add(held.name)
                print(f"flow: {unfinished.stop_line(held)} As a child of {parent.name} it was "
                      "NOT adopted.", file=sys.stderr)
            continue
        if d.name in seen:
            # One bundle, one adoption. A hand-edited record listing a child twice (or twice
            # in two spellings that resolve to one bundle) would otherwise be adopted twice:
            # duplicated into `remaining + children` for the reschedule, counted twice in the
            # drive set, and announced twice. Deduped on the resolved bundle name, not on the
            # raw id, because that is what every downstream set is keyed by.
            continue
        seen.add(d.name)
        if not _PLAIN_ID.fullmatch(cid):
            print(f"flow: {parent.name} — ignoring child id {cid!r} in {split.LINEAGE}: it "
                  f"is not a plain tracker id (letters, digits, dot, underscore and hyphen "
                  f"only — the one shape `pdca split --accept` writes), so it names no "
                  f"bundle under {cfg.bundle_root}", file=sys.stderr)
            continue
        real = _real(d)
        if real is None or not _inside_bundle_root(cfg, d):
            print(f"flow: {parent.name} — ignoring child id {cid!r} in {split.LINEAGE}: "
                  f"{d.name} resolves outside {cfg.bundle_root} (a symlinked bundle is not "
                  f"this instance's to drive)", file=sys.stderr)
            continue
        if real in seen_real:
            # The alias half of "one bundle, one adoption": a second entry in THIS record
            # reaching the same directory through a link. Silent like the duplicate name above
            # and for its reason — that directory IS adopted, under the first name that
            # reached it, so nothing is stranded and there is nothing to resume.
            continue
        seen_real.add(real)
        owner = d.name if d.name in known else driven.get(real, "")
        if owner:
            # Named, not silent — but named by the CALLER, once the splice has run. `known`
            # is `batch_names | taken`, and a child a sibling parent `taken` a moment ago can
            # still be HELD by the reschedule that follows: "already in this run's drive set"
            # would then be a false statement about the run at exactly the moment an operator
            # is reading the log to find out who owns that child. `owner` is that child's own
            # name, except through a link — then it is the name the run drives the directory
            # under, the one with a disposition to report.
            refused.append((parent.name, d.name, owner))
            continue
        s = state.state(d)
        if not d.exists() or s == state.UNPLANNED:
            print(f"flow: {d.name} — child of {parent.name} NOT adopted: no brief.md "
                  f"(brief it at Plan, then `pdca flow {cid}`)", file=sys.stderr)
            continue
        if s in _TERMINAL:
            if _is_split_parent(d):
                # Terminal AND split: nothing to drive HERE, but this is the only route to
                # a generation an earlier run may have stranded below it. Handed back to
                # the caller's queue instead of dropped, so recovery reaches the whole brood
                # rather than stopping at the first child that already closed.
                print(f"flow: {d.name} — child of {parent.name} is itself terminal on a "
                      f"split; examining it for children to adopt", file=sys.stderr)
                walk.append(d)
            else:
                print(f"flow: {d.name} — child of {parent.name} NOT adopted: already "
                      f"terminal ({s})", file=sys.stderr)
                if no_pr is not None:
                    _check_no_pr(cfg, d, no_pr)     # accepted, on no PR: held (#926)
            continue
        out.append(d)
    return sorted(out, key=lambda p: p.name), sorted(walk, key=lambda p: p.name)


def _reschedule(cfg: Config, remaining: list[Path]) -> list[list[Path]] | None:
    """Wave-order what is LEFT of the run together with the newly adopted children.

    The resume path's TOLERANCE (:func:`waves.partition_schedulable` + the per-name
    :func:`_report_held`), not :func:`waves.compute_waves`' strictness: a child whose
    declared dependency cannot be resolved — or that sits in a cycle — is held, reported
    and left in-flight while the run carries on. A split must never be able to abort the
    flow that caused it. ``None`` iff not even that could be computed, which leaves the
    caller with today's waves (and says so) rather than a half-spliced run.
    """
    try:
        schedulable, held = waves.partition_schedulable(cfg, remaining)
        _report_held(held)
        # partition_schedulable's contract: the remainder is a valid DAG compute_waves
        # levels without raising. The try still covers it — adoption is an enhancement,
        # and no enhancement may take down a run that is already producing results.
        return waves.compute_waves(cfg, schedulable) if schedulable else []
    except Exception as exc:  # noqa: BLE001 — deliberately broad: never abort the run
        print(f"flow: could not re-wave the run after a split "
              f"({type(exc).__name__}: {exc})", file=sys.stderr)
        return None


def _report_refused(refused: list[tuple[str, str, str]], batch_names: set[str]) -> None:
    """Say what became of each child adoption refused as a duplicate — AFTER the splice.

    A refusal is only half an answer when it is made. ``known`` is ``batch_names | taken``
    (:func:`_adopt_split_children`), and the ``taken`` half is a claim, not a schedule: the
    reschedule that follows can HOLD that child (:func:`_reschedule`), and a later one can
    drop a child adopted earlier back out of the run. Reported eagerly, one child then drew
    two lines that contradict each other — ``already in this run's drive set`` beside
    ``held this run — …; left in-flight`` — while it sat in neither the drive set nor the
    results map, which is precisely the "one situation, two report shapes" this feature
    exists to end.

    So the line is written here, against the drive set as it FINALLY stands after the
    splice, and there is exactly one shape per outcome: it IS in the run (skip it, the
    other parent has it), or it is not (nobody in this run owns it — resume it by hand).
    Pinned by ``test_a_shared_child_the_reschedule_holds_is_not_reported_as_driven``.

    The disposition looked up is the OWNER's — the name the run holds that directory under,
    the child's own except through a symlinked ``issue_<id>`` (pinned by
    ``test_a_symlinked_alias_of_a_bundle_this_run_drives_is_driven_once``). Looking the alias
    up instead finds nothing and says the run does not own a bundle it is driving under its
    other name; the line names both, so one directory under two names reads as that.
    """
    for parent_name, child, owner in refused:
        alias = "" if owner == child else f" (the same directory as {owner})"
        if owner in batch_names:
            print(f"flow: {child} — child of {parent_name} not adopted again: already in "
                  f"this run's drive set{alias}", file=sys.stderr)
        else:
            print(f"flow: {child} — child of {parent_name} NOT adopted: another parent in "
                  f"this run claimed it first and it is not scheduled — it is NOT in this "
                  f"run's drive set or its results; resume it with `pdca flow "
                  f"{child.removeprefix('issue_')}`{alias}", file=sys.stderr)


def _refused_child(claims: drive_claim.Run, parent: Path, child: Path) -> bool:
    """Claim ``child`` for this run's adoption (#565); True — and the child named — when
    this run may not drive it."""
    why = claims.take(child)
    if why is not None:
        _excluded(child, f"child of {parent.name} NOT adopted", why)
    return why is not None


def _adopt_split_children(cfg: Config, candidates: list[Path], *, k: int,
                          wave_list: list[list[Path]], bundles: list[Path],
                          batch_names: set[str], named: frozenset[str],
                          claims: drive_claim.Run | None = None,
                          no_pr: _NoPrCheck | None = None) -> None:
    """Splice the children of any bundle in ``candidates`` that has split into the waves
    AFTER ``k``, and announce each child's REAL wave. ``k`` is the wave just driven; ``-1``
    is the pre-pass over the run's adoption SEEDS (#473) — ids the operator named whose
    bundles were ALREADY terminal on a split when the run started — whose children are
    levelled in front of the whole schedule (``wave_list[-1 + 1:]`` is ``wave_list[0:]``).

    ``candidates`` seeds a work QUEUE, not a list read once: a child that is itself terminal
    on a split comes back from :func:`_adoptable` and is examined in its turn, under its own
    name, so a chain an earlier run abandoned part-way down (500 → 601 → 701, with 601
    already split) hands over the descendants that are ACTUALLY stranded instead of stopping
    at the first closed generation. Each bundle leaves the queue at most once, so a
    hand-edited record naming an ancestor drains rather than spins.

    Mutates the run's state in place: ``wave_list[k+1:]`` is replaced by the recomputed
    remainder (so the children join a wave AFTER the one their parent was in — never the
    wave being driven, whose fold has a base about to move, and never one that has already
    folded), and the scheduled children join ``bundles`` / ``batch_names``, the sets the
    results map, the final :func:`_sweep_quietly` and :func:`_runnable`'s in-batch prereq
    rule already cover. They are pointed at this run's per-target integration branch by the
    ordinary :func:`_point_at_integration` call at the top of their wave (``flow.py:1424``),
    and driven by the ordinary :func:`_drive_wave` out of the run's own pass budget — one
    mechanism, not a second.

    The announced wave is READ BACK from the recomputed schedule, never assumed to be the
    parent's index + 1: the children are levelled by their own ``Depends on`` /
    ``Conflicts with``, so two children of one parent routinely land in different waves and
    a hardcoded ``k + 1`` names a wave the second one is not in. A child the reschedule
    HELD is not announced as adopted at all, and never joins the results map —
    :func:`_report_held` has already named it as left in-flight.

    ``named`` is the set of bundles the run SET OUT to drive, and it is what makes that
    exclusion hold whenever the hold happens rather than only the first time. Each splice
    re-levels the WHOLE un-driven tail, so a child adopted into a later wave can be held by
    a LATER call — its prerequisite ended the run un-terminal, or its brief was re-planned
    onto one this run cannot resolve. Held is held: such a child is taken back out of
    ``bundles`` / ``batch_names`` and its adoption announcement RETRACTED on stderr, so the
    same situation ("this run created work it could not schedule") cannot produce two
    different report shapes — and two different exit codes — depending only on WHICH
    reschedule first saw it (``test_a_child_held_by_a_later_reschedule_leaves_the_run``).
    An id the operator NAMED is never dropped that way: the run owes an answer for every id
    it was given, so a held one stays in the map (``flow.py:1370-1379``,
    ``test_a_named_id_in_the_re_scheduled_tail_is_held_not_lost``).

    Adoption is bounded, and since #473 it is what bounds the RUN: a child already in the
    drive set is never re-adopted (``known``), a candidate leaves the queue once
    (``examined``), and every adopted child is a bundle already on disk — so each splice
    strictly consumes a finite set, and the schedule :func:`_pass_pool` funds cannot grow
    forever. (A child RETRACTED above is no longer in the set, so a later parent naming it
    may take it up again; each such round still needs a fresh split.) An adopted child that
    splits LATER, while this run drives it, is picked up by this same call in ITS wave — a
    recursion bound, not a recursion reset: nothing gives the run back what it has already
    spent, and no wave ever gets a second allowance. Either way the scope stays "the children
    of the bundles this run is driving, transitively" and never becomes a glob of
    ``results/``.

    ``known`` is ``batch_names | taken``, and it needs both halves: ``taken`` dedupes WITHIN
    one call — two parents that split in the SAME wave, the second's record also naming the
    first's child (``test_two_parents_splitting_in_one_wave_adopt_a_shared_child_once``) —
    while ``batch_names``, which this call grows, is the only thing that carries an adoption
    ACROSS calls, so a later wave's parent whose record names a child an earlier wave
    already adopted is skipped rather than scheduling, driving and announcing one bundle
    twice (``test_a_child_adopted_earlier_is_not_re_adopted_by_a_later_parent``).

    The two halves differ in one respect that is invisible in the dedup and load-bearing in
    the REPORT: ``batch_names`` is a schedule, ``taken`` is only a claim — the reschedule
    below can still hold that child. So a refusal is collected, not printed, and answered
    by :func:`_report_refused` once the splice has settled which of the two it was.

    ``claims`` (#565) is the CLI run's. A child is adopted only once this run has CLAIMED
    it, right after :func:`_adoptable` has vouched for it — so a child another live run
    drives, or one whose claim cannot be recorded, is named (:func:`_excluded`) and left
    alone while the rest of the adoption goes on. The claim covers the children the run
    DRIVES, so one this splice does not schedule — held, retracted, or left over by a
    reschedule that failed — is let go again at the end: it is left in flight with a
    command to resume it, and that command must not be refused by the run that has just
    stopped driving it. ``None`` (a library call) claims nothing.

    ``no_pr`` is the run's no-PR check (#926), handed to :func:`_adoptable` for the children
    it finds already COMPLETE; ``None`` checks none.

    Two things this deliberately does NOT do, both visible in a run and neither a
    consequence anyone should have to rediscover from the code:

    * A bundle that declared ``Depends on <parent>`` is levelled by its OWN edges, not
      re-pointed at the children the parent decomposed into — so it can share a wave with
      them. Its base is no worse than before adoption existed (a split parent closes with no
      patch either way), but the fold grouping is new. Re-pointing a dependent is a
      ``waves`` semantics change, deliberately out of this scope.
    * A child the reschedule HELD is excluded from the results map — on the call that
      adopts it, and equally on a later one that holds it again (it is dropped back out) —
      so a run whose only unfinished work is a held child still exits 0. That is the
      contract asked for: a held CHILD — work this run created, not work it was asked for —
      is not counted as work the run did (a held NAMED id stays in the map instead), and the
      hold itself is loud (:func:`_report_held`). But it does mean "this run created work it
      could not schedule" is reported on stderr rather than in the exit code.
    """
    adopted: list[tuple[Path, list[Path]]] = []
    taken: set[str] = set()
    # (parent, child, the name the run holds that child's DIRECTORY under) — skipped as
    # already-claimed, answered by `_report_refused` once the splice has settled which.
    refused: list[tuple[str, str, str]] = []
    # A work queue (not the `queue` MODULE this file imports): a child terminal on a split
    # of its own re-enters it under its own name, and `examined` lets each bundle leave it
    # once — so the walk drains on any record, including a hand-edited one naming an
    # ancestor. `pop(0)` keeps it breadth-first, so a generation is examined before the one
    # below it and the announcements read in lineage order.
    to_examine = list(candidates)
    examined: set[str] = set()
    while to_examine:
        parent = to_examine.pop(0)
        if parent.name in examined:
            continue
        examined.add(parent.name)
        # `_isolate` returns None iff the read RAISED: that candidate then contributes
        # neither children nor a walk-through, and the run carries on (its own report).
        got = _isolate(parent, "split adoption", lambda parent=parent: _adoptable(
            cfg, parent, known=batch_names | taken, refused=refused, no_pr=no_pr))
        kids, onward = got or ([], [])
        if claims is not None:
            # Claimed only now, once `_adoptable` has vouched for each child (#565): a
            # child this run may not drive is named here and left out of `taken`.
            kids = [c for c in kids if not _refused_child(claims, parent, c)]
        # Only now, with the claim held: a child adopted into the run has a brief (#597).
        kids = [c for c in kids if _admit(cfg, c, claims)]
        # …and one whose iterate-plan an earlier run parked (#782) is re-planned before the
        # reschedule below levels it, so its new brief sets its wave.
        kids = _replan_unparked(cfg, kids, csv=None, claims=claims)
        to_examine += onward      # a generation that already closed is walked THROUGH
        if kids:
            taken |= {c.name for c in kids}
            adopted.append((parent, kids))
    # One exit, so every refusal is answered on every path — including the two where nothing
    # is spliced (nothing adoptable; the reschedule failed). `wave_of` stays empty there, so
    # the announcement below prints nothing and `_report_refused` reads an unchanged drive
    # set: a child refused against a claim that never became a schedule is reported as the
    # run's non-owner, not as work in flight.
    wave_of: dict[str, int] = {}
    dropped: list[Path] = []     # claimed for this run, then not scheduled — let go below
    if adopted:
        children = [c for _parent, kids in adopted for c in kids]
        remaining = [d for w in wave_list[k + 1:] for d in w]
        tail = _reschedule(cfg, remaining + children)
        if tail is None:
            # Not spliced at all: this run drives none of them, and the line below hands
            # the operator a `pdca flow <child-ids>` that must not be refused by it (#565).
            dropped = children
            parents = ", ".join(p.name for p, _kids in adopted)
            print(f"flow: the children of {parents} could not be scheduled; they are left "
                  f"in-flight — drive them with `pdca flow "
                  f"{' '.join(c.name.removeprefix('issue_') for c in children)}`",
                  file=sys.stderr)
        else:
            wave_list[k + 1:] = tail      # the enumerate() in _drive_and_act picks the tail up
            wave_of = {d.name: k + 1 + j for j, w in enumerate(tail) for d in w}
            scheduled = [c for c in children if c.name in wave_of]
            bundles += scheduled
            batch_names |= {c.name for c in scheduled}
            # The other end of that rule: a child an EARLIER call adopted, still un-driven,
            # that THIS reschedule holds. It is gone from the schedule (it is not in `tail`),
            # so leaving it in the drive set would report a bundle this run neither drove nor
            # intends to — the very "excluded from the results map" the held report promises,
            # honoured only when the FIRST reschedule happened to be the one that held it.
            # Dropped from both sets, and the earlier announcement retracted by name, next to
            # `_report_held`'s reason.
            retracted = sorted(d.name for d in remaining
                               if d.name not in named and d.name not in wave_of)
            gone = set(retracted)
            # Everything this splice claimed or had claimed and is NOT driving after all
            # (#565): a child this reschedule held on the way in, and one an EARLIER call
            # adopted that this one retracts. Both are left in flight under a resume
            # command, so both stop being this run's.
            dropped = ([c for c in children if c.name not in wave_of]
                       + [d for d in remaining if d.name in gone])
            if retracted:
                bundles[:] = [d for d in bundles if d.name not in gone]
                batch_names -= gone
                for name in retracted:
                    print(f"flow: {name} — adopted earlier this run, now held: it is NOT "
                          f"scheduled and NOT in this run's results (the earlier adoption "
                          f"line no longer stands)", file=sys.stderr)
    if claims is not None:
        for d in dropped:
            claims.release(d)
    _report_refused(refused, batch_names)
    for parent, kids in adopted:
        by_wave: dict[int, list[str]] = {}
        for c in kids:
            if c.name in wave_of:
                by_wave.setdefault(wave_of[c.name], []).append(c.name)
        for idx in sorted(by_wave):
            print(f"flow: {parent.name} split → adopted children "
                  f"{', '.join(sorted(by_wave[idx]))} into wave {idx}", file=sys.stderr)


def _pass_pool(allowance: int, wave_list: list[list[Path]]) -> int:
    """The run's pass pool: one wave ``allowance`` for every wave the schedule holds RIGHT
    NOW — the waves the run set out to drive AND the ones adoption has spliced in (#473).

    Sized ONCE, before the loop, the pool was a promise the run could not keep: a splice
    pushes work into waves the arithmetic never counted, and the run then abandons bundles it
    had SCHEDULED with "the run's pass budget is spent". Two reproductions, at both ends of
    the feature: ``pdca flow 500 810 --max-passes 2``, with 500 splitting into 601 and 810
    declaring ``Conflicts with: 601``, left **810 — an id the operator typed** — PLANNED and
    exited 1; and a pure RECOVERY run, whose own drive set is empty, sized a pool off nothing
    at all however many children the seed then handed over.

    So it is read off the LIVE ``wave_list`` at each wave, which is the same thing as
    recomputing it at every splice — a splice is the only thing that changes that list — and
    the run's ceiling moves to somewhere it can be honoured: each wave gets the allowance the
    operator set, no wave gets two (:func:`_drive_wave`'s own cap), and nothing gives back
    what the run has already spent. What stops a chain of splits is that ADOPTION is bounded
    — a bundle is adopted once, a candidate examined once, the disk is finite
    (:func:`_adopt_split_children`) — not an arithmetic that starves whatever the schedule
    grew past.
    """
    return allowance * len(wave_list)


@hold.drives
def _drive_wave(cfg: Config, wave: list[Path], *, by: str, today: str,
                max_passes: int | None = None, same_wave: _SameWave | None = None,
                unsettled: set[str] | None = None) -> int:
    """Drive ONE wave's bundles to all-terminal (COMPLETE / DISCONTINUED) with iteration,
    then the cheap-first sign-off restricted to the wave. Publishing and folding are the
    caller's. The pass loop mirrors the prior single-batch driver: build-all
    (beat-synchronised, isolated), then — before anything is offered a session — a
    pre-apply of every pending bundle that already carries a decision from an earlier,
    interrupted session (issue #453), then a chunked sign-off over the bundles still
    undecided, whose decisions are recorded (``apply_now=False``) so an iterate-do doesn't
    rebuild mid-review — looping until the wave makes no progress (an iterate-plan re-open
    #105 still counts as progress) or every bundle is terminal.

    Neither non-terminal exit is silent (issue #260): a bundle still iterating when the
    budget runs out, or when a pass stops making progress, is named with a resume hint.
    ``max_passes`` is this wave's ALLOWANCE, and the count of passes actually consumed
    comes back to the caller (#469) — so :func:`_drive_and_act` can draw every wave of a
    run, including the ones split adoption adds, from ONE pool. Every exit reports it, and
    the two UN-finished ones matter most: a wave that ran its allowance out, or one that
    stopped making progress, is precisely the wave that spent the most, so reporting 0 there
    would hand the next (possibly adopted) wave a budget the operator never allowed. Both
    are pinned — ``test_a_wave_that_runs_its_allowance_out_still_charges_the_run_pool``,
    ``test_a_wave_that_stalls_charges_the_run_pool_for_what_it_spent``. Defaults to
    ``cfg.max_passes`` (``[driver].max_passes``).

    ``same_wave`` (#782): this is a wave the fold runs after (:func:`_drive_and_act` builds
    it). Both accept routes — the pre-apply and the post-session apply — then refuse an
    accept whose change would conflict with an accepted bundle of the wave, or whose check
    did not complete (:func:`_same_wave_refused`). Whether or not it is given, a bundle such
    a refusal left with its row open is offered ONE more session; when that one records
    nothing that settles it, the wave stops offering it (:func:`_parked`), ends once its
    other bundles are terminal, and names it with the refusal and its step
    (:func:`_report_same_wave`) — never with the pass budget, which it would otherwise spin
    to. A session is counted only once ``run_signoff_batch`` returns, and the count is set
    back to none as each run's wave starts (:func:`_same_wave_starts`), so each run offers it
    one. A plain C6 refusal has no such record and is offered a session every pass, as
    before. An iterate-plan its session records instead is parked to the next run
    (:func:`_park_replan`): the wave neither builds nor waits on it, and the next run that
    drives it re-plans it before it sets that run's waves (:func:`_unpark`).

    ``unsettled`` (#1294): the run's names of bundles it may not write to because of the record
    an unfinished gate run left, or whose sign-off session has a record that could not be written
    or removed (#1296). Each has had its line, which says what to do about it. It is not taken up
    again, and the wave neither waits for it nor names it with the pass budget."""
    max_passes = cfg.max_passes if max_passes is None else max_passes
    unsettled = set() if unsettled is None else unsettled

    def left(d: Path) -> bool:
        return d.name in unsettled or _settled(d)

    names = {b.name for b in wave}
    _same_wave_starts(wave)
    used = 0
    # Bundles whose settled round did not finish in this run (#1040): not retried in it, and
    # never offered to sign-off while unsettled; `pdca run <id>` settles them.
    settle_failed: set[str] = set()
    for _ in range(max_passes):
        used += 1
        # By name: a bundle may leave `wave` during the pass (#1127, a hold), and a shorter
        # list is no progress of the bundles still on it.
        before = {d.name: state.state(d) for d in wave}
        # A bundle whose iterate-plan is parked to the next run is not planned, so not
        # built, in this one (#782): it would be rebuilt beside the bundles it was refused for.
        # While this wave auto-iterates, the Check it drives records `rounds = "settled"` gate
        # rows `pending` (#1040): a round the loop may rebuild cannot use their verdict. The
        # flag is this build-all's alone — no other Check reads it set.
        cfg.defer_settled_rows = cfg.auto_iterate
        try:
            _build_all(cfg, [d for d in wave if not _replan_parked(d) and d.name not in unsettled])
        finally:
            cfg.defer_settled_rows = False
        # Before the human sees the queue, take the bundles whose findings are purely
        # implementation-level off it (#264): they become ITERATE_DO, drop out of
        # `awaiting_signoff`, and the next pass's build-all rebuilds them — exactly as a
        # deferred human `iterate-do` would. Isolated: an auto-iterate that raises must not
        # kill the sweep.
        auto_iterated = False
        if cfg.auto_iterate:
            for d in wave:
                if d.name not in unsettled and _isolate(
                        d, "auto-iterate", lambda d=d: _maybe_auto_iterate(
                            cfg, d, by=by, today=today, apply_now=False)):
                    auto_iterated = True
        # The settled round (#1040), whatever `cfg.auto_iterate` says now: a bundle that stops
        # for the human with gate rows still `pending` (or a settling run's marker, from a run
        # that died) runs them once on the round's pinned tree and re-assembles, before any
        # session is offered (`driver.settle`). Its verdict may be implementation work, so the
        # auto-iterate decision is taken once more on the settled SUMMARY. One that raises, or
        # whose patch.diff is no longer the round's bytes, is named and left unsettled for this
        # run, never retried in it.
        for d in wave:
            if (d.name in settle_failed or d.name in unsettled
                    or state.state(d) != state.AWAITING_SIGNOFF or not gates.unsettled(d)):
                continue
            if not _isolate(d, "settling the `pending` gate rows",
                            lambda d=d: driver.settle(d, cfg)):
                settle_failed.add(d.name)
                if state.state(d) == state.HELD:   # the line above says why, and what to do
                    continue
                why = "; ".join(gates.settle_blockers(d)) or "its settled round did not finish"
                print(f"flow: {d.name} is not offered for sign-off: its gate rows (rounds = "
                      f"\"settled\") are not settled — {why}. Once this run has ended, `pdca "
                      f"run {d.name.removeprefix('issue_')}` settles it.", file=sys.stderr)
            elif cfg.auto_iterate and _isolate(d, "auto-iterate", lambda d=d: _maybe_auto_iterate(
                    cfg, d, by=by, today=today, apply_now=False)):
                auto_iterated = True
        # A bundle the same-wave check refused that has had its one more session is left
        # out (#782, `_parked`): nothing it carries can settle it this wave. Nor is one that
        # still owes its settled round (#1040): no session is opened over `pending` rows.
        pending = [e.bundle for e in queue.awaiting_signoff(cfg)
                   if e.bundle.name in names and not _parked(e.bundle)
                   and e.bundle.name not in unsettled and not gates.unsettled(e.bundle)]
        if not pending:
            # A fired auto-iterate IS progress, even though it leaves the bundle in the state
            # the pass began in (PR #270 review). A bundle already ITERATE_DO gets rebuilt by
            # `_build_all` to AWAITING_SIGNOFF, re-Checked, then routed straight back to
            # ITERATE_DO — so the before/after snapshots match while a rebuild, a fresh
            # review, a recorded §9 iteration and one unit of `max_auto_iters` were all spent.
            # Comparing states alone declared the wave stuck on the SECOND consecutive auto
            # round and stranded the bundle with budget to spare. Termination still holds:
            # `max_auto_iters` (clamped below `max_passes`) bounds how many passes this can
            # consume, after which `_maybe_auto_iterate` declines, the bundle stays
            # AWAITING_SIGNOFF, and it reaches the human through `pending`.
            if not auto_iterated and all(state.state(d) == before.get(d.name) for d in wave):
                # Genuinely stuck (all terminal / planner declined an UNPLANNED) — but an
                # ITERATE_* bundle here is progress the driver can no longer make. One the
                # same-wave check settled is named with its own step instead (#782).
                _warn_abandoned([d for d in wave if not left(d)],
                                why="a full pass made no progress")
                _report_same_wave(wave)
                return used
            continue    # progress (e.g. an iterate-plan re-open) — give it another pass
        # Read before asking (issue #453). A pending bundle may already carry a decision from
        # an earlier session whose run died before the driver applied it (a `^C`, which
        # `_isolate` deliberately does not contain) — durable, un-consumed input, not a
        # by-product of that session. Record + transition it HERE, isolated and deferred
        # exactly like the post-session apply below, so the queue never re-presents a bundle
        # the human already judged and no session overwrites their decision. Only two
        # outcomes still owe a session: nothing was recorded, and an `accept` C6 refused (§6
        # NEEDS-HUMAN still open, so that human really must come back). A pre-apply that
        # RAISED is `_isolate`'s None — loudly skipped for this pass, like any other
        # per-bundle step that fails, rather than handed a session over an unread decision.
        needing_session: list[Path] = []
        for d in pending:
            applied = _isolate(d, "applying the recorded sign-off decision",
                               lambda d=d: _apply_recorded_decision(
                                   cfg, d, by=by, today=today, apply_now=False,
                                   same_wave=same_wave))
            if applied in (UNDECIDED, "blocked"):
                needing_session.append(d)
            elif applied == UNSETTLED:
                unsettled.add(d.name)
        for chunk in _signoff_chunks(needing_session, SIGNOFF_BATCH_SIZE):
            # As before a single sign-off (`_signoff_and_apply`), with a record for each bundle
            # (#1296): one that has none is kept out of the session, and its line is out.
            chunk, offered = _open_signoff(cfg, chunk, unsettled)
            try:   # §9 is put back however it ends (#710)
                leaves.run_signoff_batch(cfg, chunk)
            except Exception as exc:  # noqa: BLE001 — a dropped session is not fatal
                print(f"flow: sign-off session over {[b.name for b in chunk]} failed "
                      f"({type(exc).__name__}: {exc}); applying decisions written so far",
                      file=sys.stderr)
            else:
                # A session that ran is the one more a same-wave refusal is offered (#782); a
                # dropped one is not, and is offered again. Counted before the apply below,
                # so a new refusal it brings gets one more session of its own.
                for d in chunk:
                    _session_offered(d)
            finally:
                after = _put_back_all(offered, today=today)
            for d in chunk:
                applied = after[d.name]   # or moved aside, so it reassembles next pass, or held
                if applied == PUT_BACK:
                    applied = _isolate(d, "sign-off", lambda d=d: _apply_decision(
                        cfg, d, by=by, today=today, apply_now=False, same_wave=same_wave))
                if applied == UNSETTLED:
                    unsettled.add(d.name)
        if all(state.state(d) in _TERMINAL or left(d) for d in wave):
            _report_same_wave(wave)
            return used
    # Budget spent with work still in flight. An `iterate-do` recorded on the last allowed
    # pass defers its rebuild to "the next pass's build-all" — which never comes. The
    # allowance is named as THIS WAVE's (#469): once a run adopts, a later wave gets what is
    # left of the run's pool, and "exhausted after 1 pass(es); raise [driver].max_passes"
    # while that setting reads 20 is a contradiction to the operator it is addressed to.
    # A bundle the same-wave check settled is not waiting on the budget (#782).
    _warn_abandoned([d for d in wave if not left(d)],
                    why=f"pass budget exhausted after {max_passes} pass(es) — this "
                        f"wave's allowance out of the run's pool; raise "
                        f"[driver].max_passes / PDCA_MAX_PASSES / --max-passes")
    _report_same_wave(wave)
    return used


def _split_marked(d: Path) -> bool:
    """True iff ``d`` carries the ``close-disposition = split`` breadcrumb, REGARDLESS of
    whether ``state.state(d)`` has caught up to a terminal value (#566) — unlike
    :func:`_is_split_parent`, which :func:`_adopt_split_children` and
    :func:`_terminal_hint` both gate on confirmed-terminal ON PURPOSE, because DRIVING a
    child before the human has confirmed the decomposition at sign-off would spend cycles
    on work the next sign-off might reopen.

    This predicate schedules and drives nothing, so that guard does not apply to it: a
    parent split from another shell, while a live run still holds it un-terminal
    (:func:`_warn_abandoned` — nothing left in THIS run will ever drive that parent's own
    close-disposition through to a sign-off, since only the run that holds it could, and it
    has already moved on), never becomes confirmed-terminal this run at all. Its children
    are materialised on disk the moment :func:`split.accept` returns, well before any
    confirmation — an orphaned, undriven bundle is exactly what this reports, so it must
    not wait on a confirmation nothing in this run will ever produce.

    Not a held one: its marker and the children it names are no evidence (#1297), and once it is
    released a re-run names them.
    """
    if hold.held(d) is not None:
        return False
    try:
        return (d / state.CLOSE_MARKER).read_text(
            encoding="utf-8").strip() == SPLIT_DISPOSITION
    except Exception:  # noqa: BLE001 — a marker that cannot be read is not a split here
        return False


def _warn_stranded_split_children(cfg: Config, bundles: list[Path],
                                  adopt_seeds: list[Path] | None) -> None:
    """The end-of-run half of the "never silent" invariant for a split (#566):
    :func:`_adopt_split_children` only ever examines a bundle in the wave it was driven or
    recovered in (``k=k`` at ``flow.py:1626-1627``, ``k=-1`` at ``flow.py:1546-1548``), so a
    parent that reaches ``close-disposition = split`` AFTER its own examination has already
    run — accepted from another shell while this run has already walked away from it
    un-terminal (:func:`_warn_abandoned`), or moved on to drive a later, unrelated wave —
    is never re-examined, and its children would otherwise sit PLANNED with nothing on this
    run's stderr naming them.

    Read-only: it claims nothing and schedules nothing. It walks through a child that is
    itself split (:func:`_split_marked`) exactly as :func:`_adopt_split_children`'s own
    queue walks through one already terminal on a split of its own
    (``flow.py:1264-1271``), through the same lineage reader (:func:`_lineage_children`) —
    so a chain abandoned part-way down is named all the way, not just at its first
    generation.

    Named only if it is IN FLIGHT: a child already terminal (``_TERMINAL`` — COMPLETE,
    DISCONTINUED, RESOLVED) is finished work, not work this run stranded, so it is skipped
    exactly as :func:`_adoptable` skips it ("already terminal", ``flow.py:1064-1076``).
    Without that test the report named a decomposition an earlier run had already carried
    all the way to COMPLETE as "left in-flight", handing the operator a ``pdca flow`` over
    work that is done — the opposite of the invariant, which is about children NOTHING will
    drive. The two tests are in :func:`_adoptable`'s order and for its reason: split FIRST,
    terminal second, because a split parent is terminal BY DESIGN once its decomposition is
    confirmed, and a terminal-first skip would stop the walk at exactly the generation whose
    own children this exists to reach.

    Examined over the run's FINAL drive set (``bundles``, after every splice) plus its
    adoption seeds (a seed is never added to ``bundles`` — it is terminal, so this run never
    drives it, only whatever of its children could be adopted): between them these are
    every bundle the run's own accounting calls its own, so nothing already reflected in
    ``bundles`` is named twice.
    """
    driven = {d.name for d in bundles}
    candidates: list[Path] = list(bundles)
    for seed in adopt_seeds or []:
        if seed.name not in driven and all(seed.name != c.name for c in candidates):
            candidates.append(seed)
    reported: set[str] = set()
    for parent in candidates:
        if parent.name in reported or not _split_marked(parent):
            continue
        reported.add(parent.name)
        stranded: list[str] = []     # as the line names them
        ids: list[str] = []          # as the command takes them
        to_examine = [parent]
        examined = {parent.name}
        while to_examine:
            p = to_examine.pop(0)
            record = split.read_lineage(p) or {}
            for cid in _lineage_children(record):
                if not _PLAIN_ID.fullmatch(cid):
                    continue
                cd = _child(cfg, cid)
                if cd is None:
                    # In flight, whatever its files read, where its record holds it (#1297).
                    held = _held_on_disk(cfg, cid)
                    if held is not None and held.name not in examined | driven:
                        examined.add(held.name)
                        stranded.append(f"{cid}{unfinished.short(held)}")
                        ids.append(cid)
                    continue
                if cd.name in examined:
                    continue
                real = _real(cd)
                if real is None or not _inside_bundle_root(cfg, cd) or not cd.exists():
                    continue
                examined.add(cd.name)
                if cd.name in driven:
                    continue
                if _split_marked(cd):
                    # Walked through, not named: it has nothing of its own to build — but
                    # ITS children, an earlier run may have stranded, still might be
                    # (#473's own recovery walk, mirrored). Tested BEFORE the terminal skip
                    # below, since a confirmed split parent IS terminal and skipping it
                    # there would cut the walk off above its own children.
                    to_examine.append(cd)
                    continue
                if state.state(cd) in _TERMINAL:
                    # Finished, not stranded (`_adoptable`'s "already terminal",
                    # `flow.py:1064-1076`): naming it would point `pdca flow` at work that
                    # is already done.
                    continue
                stranded.append(cid)
                ids.append(cid)
        if stranded:
            # "did not drive ALL of its children", not "its children were not driven": the
            # list is now the in-flight ones only, so the old preamble asserted something
            # untrue about the finished siblings it no longer names.
            released = ", once each held one is released," if stranded != ids else ""
            print(f"flow: {parent.name} split; this run did not drive all of its children "
                  f"— {', '.join(stranded)} left in-flight; drive them{released} with `pdca flow "
                  f"{' '.join(ids)}`", file=sys.stderr)


def _offered_by_seeds(cfg: Config, seeds: list[Path]) -> frozenset[str]:
    """The bundle names the adoption seeds will OFFER this run (#590) — read silently.

    The strict levelling of the named batch runs before the ``k=-1`` seed splice, so a
    named id with ``Depends on`` a seed's child was refused as "neither in this batch nor
    COMPLETE" one statement before that child would have been scheduled ahead of it. The
    child IS part of the request — the operator named its parent as a recovery seed — so
    :func:`waves.check_dep_graph` takes these names as resolvable.

    "Offered" is: a lineage child, reached transitively through children that are
    themselves terminal on a split (:func:`_is_split_parent`, the walk-through
    :func:`_adoptable` hands back), whose bundle has a brief and is not terminal. A child
    already COMPLETE resolves on its own; one DISCONTINUED / RESOLVED, or with no brief, is
    not offered, so an edge to it still refuses up front. Same reader as adoption
    (:func:`split.read_lineage` + :func:`_lineage_children`) and the same id / containment
    guards, but NOTHING is printed or recorded: :func:`_adoptable` reports every skip, and
    the adoption pass that follows still reports them, once. A child offered here that
    adoption then does not take (another run holds it, …) is held at the re-level or
    skipped by :func:`_runnable` at its dependent's wave — never a raise.

    Never raises: a seed whose read fails contributes nothing, which leaves today's strict
    answer for any edge into it.
    """
    offered: set[str] = set()
    to_examine = list(seeds)
    examined: set[str] = set()
    while to_examine:
        parent = to_examine.pop(0)
        if parent.name in examined:
            continue
        examined.add(parent.name)
        try:
            if not _is_split_parent(parent):
                continue
            for cid in _lineage_children(split.read_lineage(parent) or {}):
                if not _PLAIN_ID.fullmatch(cid):
                    continue
                d = _child(cfg, cid)
                if d is None or not _inside_bundle_root(cfg, d):
                    continue
                s = state.state(d)
                if s in _TERMINAL:
                    if _is_split_parent(d):
                        to_examine.append(d)   # walked through, not offered (#473)
                    continue
                if s == state.UNPLANNED or not (d / "brief.md").exists():
                    continue
                offered.add(d.name)
        except Exception:  # noqa: BLE001 — quiet by contract; the strict check stands
            continue
    return frozenset(offered)


@hold.scoped
def _drive_and_act(
    cfg: Config,
    bundles: list[Path],
    *,
    do_publish: bool,
    do_act: bool,
    by: str,
    today: str,
    max_passes: int | None = None,
    adopt_seeds: list[Path] | None = None,
    claims: drive_claim.Run | None = None,
    batch: Collection[str] | None = None,
    holds: dict[str, str] | None = None,
    no_pr_checked: _NoPrCheck | None = None,
) -> dict[str, str]:
    """Drive a set of in-flight bundles through the full cycle to Act, in waves.

    The shared body of both batch entry points. :func:`waves.compute_waves` orders the
    batch into dependency waves (rejecting a cycle / unresolved dep up front); each wave is
    driven to sign-off, its accepted bundles published, and — in the default ``stack``
    mode — its cumulative accepted work folded onto a run-scoped integration branch
    (:func:`integrate.fold`) the **next** wave builds on. So a dependent builds on its
    prerequisite's accepted result within one run, as a reviewable PR stack the human
    merges (the harness never merges). Act runs **once** across the batch at the end.
    In ``none`` mode (#927) nothing is folded, merged or carried, and no bundle's
    ``stack-base`` marker is written or removed: each accepted bundle gets a draft PR against
    its own target base, and the waves only order the builds. A dependent is built only once
    its prerequisite's accepted work has merged into its own base, judged before each wave
    (:func:`_runnable`, #844): until then it is held, and the human merges, then re-runs. An
    edge that can never land on its base is refused up front (``waves.never_land``), held at
    an adoption.

    The drive set is no longer frozen (#469): a bundle that reaches
    ``close-disposition = split`` while this run is driving it hands its children back to
    the run, spliced into the waves after its own (:func:`_adopt_split_children`).
    ``adopt_seeds`` extends that to bundles the caller is NOT driving but wants examined for
    stranded children (#473) — an id the operator named whose bundle was ALREADY terminal on
    a split when the run started, which is how a run that stopped before its children were
    driven is recovered. They are spliced by the same call at ``k=-1``, so recovery is one
    more use of the adoption path rather than a second mechanism beside it.

    ``max_passes`` (``[driver].max_passes``) keeps its meaning — the allowance ONE wave gets
    — and sizes the run's **pool** at one allowance per wave the schedule holds, read LIVE so
    that a splice which grows it re-sizes it (:func:`_pass_pool`, #473). So a wave the run
    acquired mid-flight is funded like any other, and no bundle the run has SCHEDULED — an
    adopted child, or an id the operator typed that a splice pushed further back — is
    abandoned to arithmetic done before that wave existed. What bounds a chain of splits is
    that adoption itself is bounded; ``spent`` is never reset, and a wave still gets no more
    than one allowance. Running the pool out stops the run and names what it walked away
    from (#260's discipline).

    ``--no-publish`` (``do_publish=False``) drives every wave to COMPLETE but sequences
    nothing — no publish, no fold — so a later wave builds on the unchanged base.

    ``claims`` is the CLI run's claim scope (#565). The caller has already claimed
    ``bundles``; adoption claims each child as it takes it on and skips one this run may not
    drive (:func:`_adopt_split_children`). An adoption SEED is let go once the pre-pass over
    it has run: it is terminal, so this run never drives it — only its children, which the
    pre-pass has claimed in their own right. ``None`` — a library call — claims nothing.

    ``batch`` (#591) is the bundles the run was ASKED to drive — ``flow_ids``' id list as
    given (ids it skips as terminal or briefless included), ``flow_batch``'s sweep as taken
    at run start. It scopes the run's integration branches (:func:`integrate.fold`), so a
    concurrent run on the same base that drives a different batch never folds onto — and
    never replaces — this run's line, while the same batch re-issued (its finished bundles
    now skipped) lands on the same line. Before wave 0 such a re-issued run puts those
    finished bundles on that line when a bundle it drives depends on one, or holds that
    bundle, loudly (:func:`_carry_finished`, #646). ``None`` — a library call — scopes by
    the drive set as passed.

    ``holds`` (#693) is the caller's collector for the bundles this run held: filled at the
    end of the run with ``{id: reason}``. A fold held an accepted bundle out of the
    integration line: ``"unpushed"`` for one that pushed no branch (#593) — or a merge-mode
    wave boundary held it out of the merge for that (#864) — and ``"conflict"``
    for one whose branch conflicts with a same-wave bundle merged before it (#674), or with
    bundles already on the line that explain the whole clash (#747). Such a bundle is
    COMPLETE in the returned map, which therefore cannot say it was held. On a wave the
    fold runs after, the same-wave kind is found at sign-off instead (#782,
    :func:`_same_wave_refused`): such a bundle is not accepted, so it is AWAITING_SIGNOFF in
    the map — unfinished, not held — and the fold holds one only when the human overrode
    that refusal, or a branch changed after its accept.
    ``"base"`` (#738) for one held before it was built, because its own base could not be
    built (:func:`_bundle_bases`): not driven this run — PLANNED in the map, for one not
    built yet — and named on stderr with the cause and the fix. ``"unmerged"`` (#844,
    :data:`UNMERGED_HOLD`), in none mode only, for one held before it was built because a
    prerequisite's accepted work has not merged into its base, every cause a wait for a merge
    (:func:`_runnable`): not driven this run, left as it was, and named on stderr, one line
    per prerequisite, with the merge to make.
    ``"no-pr"`` (#926, :func:`_no_pr`) for an accepted bundle whose accepted patch is on no
    PR against its target, judged at the end of the run for each bundle it accepted (with
    the run's ``pushed`` set), in any wave mode, and for each COMPLETE split child an
    adoption reaches: no record, no ``pr_url``, a record for another patch or target, or —
    for one this run accepted — no push this run. A bundle the fold held ``"unpushed"`` keeps
    that one hold. Only where the run publishes for real: ``--no-publish`` and a stub
    publisher check nothing. ``no_pr_checked`` is the check the caller has begun
    (:func:`flow_ids`' terminal filter, :class:`_NoPrCheck`): the run goes on with that same
    one (:func:`_check_no_pr`), so a bundle the caller checked is not read, held or noted
    again, and its ``noted`` set is the run's (:func:`_note_no_digest`). ``None``: the run
    starts its own. A finished named id that check held is not carried before wave 0: the
    bundles whose plain ``Depends on`` names it wait (:func:`_carry_finished`).
    ``cli._flow`` reads this to exit 3 instead of 0 (``cli._results_rc``). It also names each
    bundle whose carried branch was rewritten after the run's last fold read it (#695,
    :func:`_report_late_rewrites`), a branch a base's refusal named included:
    ``"rewritten"``, or ``"unchecked"`` for each carried branch that end-of-run check could
    not judge — either one makes ``cli._flow`` exit 1, ahead of any hold. ``None`` — nobody
    listens.
    """
    bundles = list(bundles)          # the drive set — split adoption extends it (#469)
    allowance = cfg.max_passes if max_passes is None else max_passes
    spent = 0                        # passes this RUN has consumed, across every wave
    batch_names = {b.name for b in bundles}  # in-batch prereqs ride the fold; #186 gates the rest
    # The ids this run SET OUT to drive, frozen (#469). The drive set grows and shrinks with
    # adoption; this does not — it is what separates "an id the operator named", which is
    # answered for even when held, from "a child this run adopted", which is dropped again
    # if a later reschedule holds it (:func:`_adopt_split_children`).
    named = frozenset(batch_names)
    # What scopes this run's integration line (#591): the request, frozen before adoption
    # grows the drive set, so every fold of the run lands on one batch-scoped branch.
    run_batch = sorted(batch) if batch is not None else sorted(named)
    published: set[str] = set()
    # Bundles whose publish pushed their branch THIS run (`_publish_bundle` True, #593). An
    # iterate keeps an earlier attempt's publish.json, so a record on disk cannot tell.
    pushed: set[str] = set()
    # Accepted bundles the fold has no branch of to carry (#593): left out of every fold,
    # their in-batch dependents held by `_runnable`, instead of stopping the run.
    held_unpushed: set[str] = set()
    # Accepted bundles a fold left out because their branch conflicts with a bundle of their
    # own wave merged before it (#674), or with bundles already on the line that explain the
    # whole clash (#747): name → (those bundles, the files). Left out of every later fold,
    # their in-batch dependents and `Conflicts with` partners held by `_runnable`, as
    # `held_unpushed`'s are.
    held_conflict: dict[str, tuple[list[str], list[str]]] = {}
    # Bundles the run stopped at because an unfinished gate run's record did not go (#1294), or
    # that of their own sign-off session could not be written or removed (#1296), or at which
    # publish stopped for one or could not write its own, or that one holds as the run ends
    # (#1297): each is named on stderr with what to do about it.
    unsettled: set[str] = set()
    accepted: list[Path] = []        # cumulative COMPLETE bundles, wave then name order
    integ: dict[tuple[str, str], str] = {}  # per-target (repo, base) → integration branch (#187)
    # Per-target (repo, base) → the tip this run's last fold pushed (None in a dry-run), so
    # each later fold continues THIS run's line, append-only (`integrate.fold`, #593).
    folded_tips: dict[tuple[str, str], str | None] = {}
    # Bundle name → the head of its branch an in-run fold put on the line (#633), filled by
    # `integrate.fold`: a later fold refuses a carried branch rewritten since.
    carried_heads: dict[str, str] = {}
    # What each bundle's PR holds (#727, `_bundle_bases`): a base of its own → (its branch,
    # {member: head}); the run's line (a seam) → the heads that line had taken.
    bases_took: dict[str, tuple[str, dict[str, str]]] = {}
    line_cut: dict[str, dict[str, str]] = {}
    wave_of: dict[str, int] = {}     # accepted bundle → the wave it was built in (#727)
    preflighted = False              # per-lane preflight runs at most once, before the first pool
    # The batch the caller NAMED is levelled first and strictly: `compute_waves` raises on a
    # cycle or an unresolvable dependency. That contract belongs to the request
    # (`waves.partition_schedulable`'s own docstring calls raising "right for an explicit
    # `flow <ids>`"). Since #590 it has one relaxation, set out at the `offered` line below:
    # a `Depends on` / `Depends on (merged)` edge to a child a recovery seed offers.
    #
    # It is not a promise about the RE-levelling, and the difference is worth stating
    # plainly (PR review): a splice re-waves `remaining + children` through the tolerant
    # path, and `remaining` is the un-driven tail of the operator's own id list. So a named
    # id whose prerequisite this run left un-terminal is HELD and reported there, where an
    # un-spliced run would have reached its wave and let `_runnable` skip it. Same end state
    # — PLANNED, in the results map, the run fails — one different line, and never a raise
    # mid-run (`_reschedule`). Pinned by
    # `test_a_named_id_in_the_re_scheduled_tail_is_held_not_lost`. An ADOPTED child held by
    # that same re-levelling goes the other way — out of the drive set again, so it is not
    # reported as this run's work (`_adopt_split_children`, `named` above).
    #
    # The #590 relaxation: the request is the named ids AND the in-flight children their
    # recovery seeds offer (`_offered_by_seeds`). A `Depends on` / `Depends on (merged)`
    # edge to such a child is resolvable here instead of raising, but adds NO edge in
    # `compute_waves`, so a loop through the child is not seen here either. The child joins
    # the schedule only at the seed's `k=-1` splice below, which re-levels with it in place:
    # that splice is what orders the edge, and it holds such a loop instead of raising. A
    # `Stacks on` edge to such a child still refuses (`waves.check_dep_graph`), as does any
    # other unresolvable dependency. Pinned by
    # `test_a_named_id_depending_on_a_seeds_child_is_driven_after_it` and the other #590
    # cases beside it.
    offered = _offered_by_seeds(cfg, list(adopt_seeds)) if adopt_seeds else frozenset()
    # validates (raises) + levels the batch
    wave_list = waves.compute_waves(cfg, bundles, offered=offered)
    # The no-PR check (#926): each bundle it has read → why its accepted patch is on no PR
    # ("" = it is not). Only where the run publishes for real: a dry run (stub publisher) and
    # --no-publish ask nothing and report nothing missing. The caller's own check when it has
    # one (`flow_ids`' terminal filter), so each bundle is read, held and noted once a run.
    no_pr = ((no_pr_checked if no_pr_checked is not None else _NoPrCheck())
             if do_publish and cfg.publisher.mode != "stub" else None)
    # Recovery (#473): a seed is an id the operator named whose bundle was ALREADY terminal
    # on a split, so an earlier run's children may still be sitting where it left them.
    # `k=-1` makes `wave_list[k+1:]` the WHOLE schedule — the children are levelled in front
    # of everything else, by the same splice, the same guards and the same report a mid-run
    # split gets. With no seeds this is not even entered and the waves above stand.
    if adopt_seeds:
        _adopt_split_children(cfg, list(adopt_seeds), k=-1, wave_list=wave_list,
                              bundles=bundles, batch_names=batch_names, named=named,
                              claims=claims, no_pr=no_pr)
        # The seed itself is terminal — nothing here drives it — and this is the ONE point
        # at which this run reads it. Held until now so no second run could split or
        # re-parent it half-way through the read; let go the moment the read is done, so
        # the operator's own `pdca flow <parent>` recovery is not refused by this run
        # while it drives the children it just took (#565).
        if claims is not None:
            for d in adopt_seeds:
                claims.release(d)
        if not bundles:
            # A recovery run whose seeds offered nothing adoptable (the brood was already
            # driven, or every child was refused and named above). There is no schedule, so
            # there is nothing to drive, sweep, publish or Act on — the quiet no-op naming a
            # finished bundle has always been. The seeds' own dispositions are `flow_ids`'
            # `skipped` map, which is what the caller reports. A COMPLETE child the pre-pass
            # found on no PR is still the run's hold (#926).
            _no_pr_holds(holds, no_pr)
            return {}
    # A re-issued run's finished named ids (#646): carried onto the line before wave 0 when
    # clean, else named in `held_finished`, which holds only their plain `Depends on`
    # dependents. Only where a fold would run: stack mode, publishing on — never in merge or
    # none mode (#927), which push no line. One the no-PR check held (#926) is not clean: no
    # PR holds its accepted patch, so its branch is no base.
    held_finished: set[str] = set()
    # Each finished id the carry put on the line → the head it put there (#747): an in-run
    # fold may pin a bundle's conflict on one, as on a bundle it took itself.
    finished_heads: dict[str, str] = {}
    # The re-run this run's printed advice prescribes, as far as it has printed it (#912): the
    # carry, each dependent's hold and the stop of a fold or of a bundle's own base record what
    # they ask into it, and every line that names a line to delete names that re-run's, on
    # every target.
    rerun = integrate.Rerun(run_batch)
    finished = _finished_named(cfg, batch, batch_names)
    # The run's schedule, as its hold takes a bundle off it (#1127, :mod:`hold`): once a Do
    # of the run names a bundle, it leaves every one of these lists, and so does each bundle
    # scheduled to build on or beside it. Nothing below asks the hold about a bundle.
    hold.schedule(drive=bundles, waves=wave_list, lists=(accepted, finished, adopt_seeds),
                  pushed=pushed)
    if do_publish and cfg.wave_mode == "stack":
        _carry_finished(cfg, bundles, finished,
                        batch=run_batch, integ=integ, folded_tips=folded_tips,
                        held=held_finished, finished_heads=finished_heads, rerun=rerun,
                        no_pr=({n for n, why in no_pr.answers.items() if why}
                               if no_pr is not None else frozenset()))
    # `wave_list` is iterated by a LIST iterator on purpose (#469): adoption splices the
    # recomputed remainder into `wave_list[k+1:]` after wave k drives, and the iterator —
    # which simply indexes forward — picks the new tail up. So "how many waves are left" is
    # read live below (never cached in a `last`), and an adopted child's wave is driven,
    # published and folded by exactly the code every other wave goes through.
    # A plain `Depends on` prerequisite the run was not asked for is on no line of this run,
    # so its dependent waits for its merge into the dependent's base (#647). Only with
    # publishing on, and not in a dry-run, which asks no host and holds nothing. The ids
    # asked for are normalised as `_finished_named` does. Merge mode has no line at all, so
    # there a prerequisite the run did ask for (a finished named id) waits the same way (#839).
    merge_mode = cfg.wave_mode == "merge"
    hold_unmerged = do_publish and cfg.publisher.mode != "stub"
    # Where a bundle can get a base of its own (#727): where the line folds for real — the
    # same conditions, in stack mode only. Elsewhere every bundle is pointed as before, and in
    # none mode (#927) not at all: no marker is written or removed there.
    own_bases = hold_unmerged and cfg.wave_mode == "stack"
    # Merge mode's pre-wave step (#839), not in `_runnable`, which runs for every wave and
    # only reads state: a merge can wait `merge_wait_secs` and changes the host.
    merge_notes: dict[tuple[str, str, str], str] | None = None
    merge_busy: set[tuple[str, str, str]] = set()
    # Prerequisites whose merge this run counted with no patch digest to check, each noted
    # once however many dependents it releases (#865, `_note_no_digest`). Where the no-PR
    # check runs, its own set (#926): a record with no digest that it trusted has had its one
    # note, and one this set already holds gets none from the check.
    noted: set[str] = no_pr.noted if no_pr is not None else set()
    if merge_mode:
        merge_notes, merge_busy = (_merge_prereqs(cfg, bundles, claims, noted) if hold_unmerged
                                   else ({}, set()))
    requested = set(named) | {cfg.bundle(str(i).removeprefix("issue_")).name
                              for i in (batch or ())}
    # The loop stopped on a fold error or a re-gate red or with no verdict (#1060): that run
    # already ends non-zero, and a rewrite the fold refused is reported there — so no
    # end-of-run check (#695).
    line_stopped = False
    # Bundles held before they were built because their own base could not be built (#738),
    # each named on stderr with the cause and the fix: never COMPLETE, so their dependents
    # are not ready, and their `Conflicts with` partners are held by `_runnable` too. Such a
    # hold leaves the end-of-run check (#695) every carried branch, so a member's branch a
    # base refused as rewritten is judged there too (#695 wins: still carried at the end of
    # the run, it fails the run). Only a broken shared worktree stops the loop at a base.
    held_base: set[str] = set()
    # None mode (#844): each bundle `_runnable` held before it was built because a
    # prerequisite's accepted work has not merged into its base, every cause a wait for that
    # merge → the prerequisites it waits for. Read again by each later wave's `_runnable`, so a
    # bundle whose in-batch prerequisite is held here is held too, down a chain. None in the
    # other modes, which judge no prerequisite this way.
    unmerged_holds: dict[str, list[str]] | None = {} if cfg.wave_mode == "none" else None
    for k, wave in enumerate(wave_list):
        # What each bundle of the wave is built on (#727), asked once: `_bundle_bases` points
        # it there below, and `_runnable` judges a merged prerequisite on the run's line for
        # just the bundles a seam keeps on it (#729). Where no bundle gets a base of its own,
        # every one is on the line (`on_line` None).
        built = {d.name: (d, wave_of[d.name]) for d in accepted}
        plans = (_base_plans(cfg, wave, built=built, finished=finished, bundles=bundles,
                             seams=line_cut) if own_bases else {})
        on_line = ({n for n, (_mine, plan) in plans.items() if isinstance(plan, str)}
                   if own_bases else None)
        # `Conflicts with` partners of `held_unpushed` are held too (#629), and so are those
        # of `held_conflict` (#674) and of `held_base` (#738). The relation is read off the
        # LIVE `bundles` each wave: an adopted split child adds its edges.
        runnable = _runnable(cfg, wave, batch_names,
                             held=held_unpushed | held_finished | set(held_conflict)
                             | held_base,
                             requested=requested, hold_unmerged=hold_unmerged,
                             merge_notes=merge_notes, merge_busy=merge_busy,
                             unpushed=held_unpushed,
                             conflicts=(waves.conflict_map(cfg, bundles)
                                        if held_unpushed or held_conflict or held_base
                                        else None),
                             conflict_held={n: ps for n, (ps, _paths) in held_conflict.items()},
                             # The line each target's bundles are cut from, if any (#655),
                             # and the bundles cut from it (#729).
                             lines={tgt: (branch, folded_tips.get(tgt))
                                    for tgt, branch in integ.items()},
                             on_line=on_line, unbuilt=held_base, noted=noted, rerun=rerun,
                             unmerged_holds=unmerged_holds,
                             accepted_now={d.name for d in accepted}, pushed=pushed)
        if not runnable:
            continue
        # The pool, read off the schedule as it stands NOW — so a splice below has already
        # re-sized it by the time the wave it created asks to open (#473).
        budget = _pass_pool(allowance, wave_list)
        if spent >= budget:
            # No wave opens on budget the pool does not hold (#469) — the pool's ADMISSION
            # rule, which is not the same statement as the arithmetic that feeds it. Since
            # #473 the pool covers the LIVE schedule, so a run whose waves each spend
            # ≤ `allowance` no longer reaches this, and that is the point: the wave adoption
            # added is funded instead of abandoned. The rule stays because it still has to
            # hold when the arithmetic does not — a wave that came to spend more than it was
            # handed must stop the run here rather than overspend silently. The one input
            # that still reaches it is an allowance of 0, which no operator can type
            # (`config.py` clamps `[driver].max_passes` / `PDCA_MAX_PASSES`, `cli.py:572`
            # clamps `--max-passes`) but a `Config` built in-process can hold.
            # Never silent (#260): everything still in flight is named with a hint.
            _warn_abandoned([d for w in wave_list[k:] for d in w],
                            why=f"the run's pass budget is spent ({budget} pass(es) over "
                                f"{k} wave(s)); raise [driver].max_passes / "
                                f"PDCA_MAX_PASSES / --max-passes")
            break
        # Per-lane resource preflight (issue #213): the FIRST wave that will actually pool —
        # lanes>1 AND >1 *runnable* bundle (a wave _runnable filters down to one bundle, e.g.
        # one blocked on an unmerged out-of-batch prereq, takes the serial path and sets no
        # $PDCA_LANE) — verifies the instance's declared per-lane resources before it fans
        # out, and aborts the run if they're missing rather than produce false-red bundles.
        # Gating on the resolved runnable set (not the raw wave) avoids false-gating a wave
        # that never pools (PR #214 / #215 reviews); runs at most once.
        if not preflighted and _wave_pools(cfg, runnable):
            preflighted = True
            ok, msgs = preflight.lane_preflight(cfg)
            if not ok:
                for m in msgs:
                    print(f"  {m}", file=sys.stderr)
                raise PreflightError(
                    f"lane preflight failed for a lanes={cfg.lanes} batch — not fanning out "
                    "(fix the per-lane resources above, then re-run)")
        # The stack base below is the first thing the run writes to a bundle of the wave. The
        # record of an unfinished gate run stays until the bundle's own next beat writes, so it
        # is told to leave those files out; a bundle whose record cannot be is not driven, and
        # its line is out (#1294).
        if cfg.wave_mode != "none":
            stuck = {d.name for d in runnable if not unfinished.may_write(
                d, "flow", only=(publish.STACK_BASE_FILE, publish.STACK_BASE_TIP_FILE))}
            unsettled |= stuck
            runnable = [d for d in runnable if d.name not in stuck]
            if not runnable:
                continue
        # Reconcile each runnable bundle's stack base with this run's integration state:
        # point it at its OWN (repo, base) target's branch, and the line commit it builds on
        # (#593), or clear a stale marker a prior/resumed run left so it builds off its own
        # base (#187). Unconditional — the stale-clear must run even before any wave has
        # folded (integ still empty). Where the line folds for real, a bundle gets the line
        # only at a seam (#727): else a base of its own holding exactly what it declares, or
        # the real base. A base that cannot be built holds that bundle, named on one line
        # with the cause and the fix, and the rest of the wave goes on (#738), as an
        # unpushed bundle is held (#593). A broken shared worktree — the tree, or the branch
        # checked out in it, not put back — is no one bundle's: it stops the run, as a failed
        # fold does (#631, #623), after naming each bundle held before it. In none mode
        # (#927) no bundle is pointed anywhere: the marker is never written or removed there,
        # so one an earlier run left stays as it is, and the marker decision applies none
        # (`publish.applied_stack_base`).
        if own_bases:
            failed: dict[str, tuple[str, integrate.IntegrationError]] = {}
            try:
                _bundle_bases(cfg, runnable, plans=plans, integ=integ,
                              folded_tips=folded_tips, carried_heads=carried_heads,
                              batch=run_batch, bases=bases_took, line_cut=line_cut,
                              taken=_heads_taken(bases_took, line_cut, pushed), held=failed,
                              rerun=rerun)
            except (integrate.IntegrationTreeError, integrate._LineBroken) as exc:
                _announce_base_holds(cfg, failed, fold_next=False, stopping=True)
                held_base.update(failed)
                print(f"flow: wave {k} — {exc}; STOPPING — wave {k} and later waves not run.",
                      file=sys.stderr)
                break
            held_base.update(failed)
            runnable = [d for d in runnable if d.name not in failed]
            # The fold after this wave runs only if something of it is left to build and a
            # later wave remains (the fold below reads `k < len(wave_list) - 1` the same way).
            _announce_base_holds(cfg, failed,
                                 fold_next=bool(runnable) and k < len(wave_list) - 1)
            if not runnable:   # nothing of this wave left to build, publish or fold
                continue
        elif cfg.wave_mode != "none":
            _point_at_integration(integ, runnable, folded_tips)
        # This wave's allowance is its own cap AND what is left of the run's pool, whichever
        # is smaller — the second term is the admission rule again, applied to the wave that
        # was let in (#469); with the pool covering the live schedule (#473) it can only bite
        # if a wave came to spend more than it was handed.
        # On a wave the fold below runs after — its own condition for a non-dry `held_out`:
        # not the last wave, publishing on, stack mode, a publisher that is not stubbed — an
        # accept that would add a same-wave hold to that fold, or whose check of that did not
        # complete, is refused at sign-off (#782), so no accepted bundle of the wave goes
        # without a PR for that reason. The check merges onto the line as that fold will
        # find it: `folded_tips` (the carry's, or an earlier wave's fold), else the base.
        # The fold keeps its own hold (#674) for an override, or a branch that changed after
        # its accept. Never in merge or none mode (#927): no fold runs there.
        same_wave = (_SameWave(wave=tuple(runnable), k=k, folded_tips=dict(folded_tips),
                               batch=tuple(run_batch))
                     if (k < len(wave_list) - 1 and do_publish and cfg.wave_mode == "stack"
                         and cfg.publisher.mode != "stub") else None)
        spent += _drive_wave(cfg, runnable, by=by, today=today,
                             max_passes=min(allowance, budget - spent), same_wave=same_wave,
                             unsettled=unsettled)
        # A bundle that SPLIT during this wave hands its children back to the run that
        # caused the split (#469), spliced into the waves AFTER this one — instead of
        # ending with the parent terminal, the children PLANNED, and the operator
        # restarting by hand with `pdca flow <child-ids>`. The waves it adds are funded by
        # the `_pass_pool` read at the top of the NEXT iteration (#473); `spent` is untouched
        # here and never anywhere else — a bound, not a reset.
        _adopt_split_children(cfg, runnable, k=k, wave_list=wave_list, bundles=bundles,
                              batch_names=batch_names, named=named, claims=claims,
                              no_pr=no_pr)
        complete = [d for d in sorted(runnable, key=lambda p: p.name)
                    if state.state(d) == state.COMPLETE]
        _audit_wave_overlap(complete)
        if do_publish:
            to_publish = [d for d in complete if d.name not in published]
            # #295: draft ALL publishing texts (commit-msg.txt + pr-description.md) and
            # gate them (T4) BEFORE any git/gh mechanics run, so text generation and
            # mechanical publishing are two distinct phases — a mid-wave drafting/T4
            # failure can no longer leave half the wave pushed. Isolated per bundle
            # (testbed #3): one bundle's weak texts block only that bundle, never a
            # sibling's accepted green work.
            # Two sub-phases (#295 review round 2): every publisher leaf finishes BEFORE
            # any T4 runs. The leaves execute from the shared project root, so a later
            # bundle's leaf can touch an earlier bundle's artifacts — interleaving
            # draft→T4 per bundle would let post-validation edits reach mechanics
            # unvalidated. T4 over the final contents only.
            drafted = {d.name: _isolate(d, "draft publish texts",
                                        lambda d=d: publish.draft_texts(cfg, d,
                                                                        run_t4=False))
                       for d in to_publish}
            # Validation-only (draft=False, #295 review round 4): a text missing HERE
            # means a later leaf deleted it — re-drafting would invoke a publisher
            # leaf mid-validation, reopening the mutation window; fail that bundle.
            ready = {d.name: drafted.get(d.name)
                             and _isolate(d, "validate publish texts (T4)",
                                          lambda d=d: publish.draft_texts(cfg, d, draft=False))
                     for d in to_publish}
            for d in to_publish:
                if texts := ready.get(d.name):
                    # Mechanics-only: the pre-pass drafted AND T4-gated the texts — a
                    # second T4 run here could transiently fail AFTER siblings pushed,
                    # recreating the half-published wave (#295 review). They go along, as
                    # the bundle's files can hold others by now (#1297).
                    if _publish_bundle(cfg, d, by=by, today=today, texts_prevalidated=texts,
                                       unsettled=unsettled):
                        pushed.add(d.name)   # its branch is this run's to fold (#593)
                elif not _publish_said(d, unsettled):
                    print(f"flow: {d.name} — publish texts not ready (the draft or T4 "
                          f"did not pass, as said above); NOT published this run; fix that "
                          f"and run `pdca publish "
                          f"{d.name.removeprefix('issue_')}`.", file=sys.stderr)
                published.add(d.name)
        accepted += complete
        wave_of.update({d.name: k for d in complete})
        # Carry this wave's accepted work to the NEXT wave's base (skipped on the final
        # wave, and by --no-publish). Default "stack": fold onto a run-scoped integration
        # branch the next wave builds on (fork-safe, no merge). Opt-in "merge": gh-merge the
        # wave's PRs so the next wave builds on the genuinely-merged base. Dry-run (stubbed
        # publisher: offline rehearse / CI) prints the plan and changes nothing. "none"
        # (#927): nothing — no fold, no merge, no "unpushed" hold; each bundle's PR is its
        # own, and one that reached none is the no-PR check's at the end of the run.
        if k < len(wave_list) - 1 and do_publish:
            dry = cfg.publisher.mode == "stub"
            if cfg.wave_mode == "merge":
                # A patched member whose branch this run did not push (#864) — its re-publish
                # failed before the push, its texts failed draft/T4, or publish skipped it for
                # want of a target — is held out of the boundary, as stack mode holds it out of
                # the fold (#593): its record, if any, is an earlier attempt's, whose PR may hold
                # an older head. Never readied nor merged here; its dependents and partners are
                # held via `_runnable`, and the run goes on. A patch.diff that cannot be read
                # counts as patched (fail closed). Not in a dry-run: the stub pushes nothing.
                attempt = complete
                if not dry:
                    attempt = []
                    for d in complete:
                        if d.name in pushed or merged.has_patch(d) is False:
                            attempt.append(d)
                            continue
                        if d.name not in held_unpushed:
                            held_unpushed.add(d.name)
                            print(f"flow: {d.name} {_no_branch(d, unsettled)}, so this wave "
                                  f"boundary did not ready or merge it and its PR (if any) is "
                                  f"left as it is; bundles that depend on it or are its "
                                  f"`Conflicts with` partners are held this run; "
                                  f"{_unpushed_way_out(d, unsettled)}.", file=sys.stderr)
                if merge.merge_wave(cfg, attempt, dry_run=dry, method=cfg.merge_method,
                                    pushed=pushed):
                    print(f"flow: wave {k} did not merge; STOPPING — later waves not run.",
                          file=sys.stderr)
                    break
            elif cfg.wave_mode == "stack":  # default — fold onto a per-target integration branch
                # An accepted, patched, targeted bundle whose branch was not pushed this run
                # (texts failed draft/T4, or publish failed before or at its push — an
                # earlier attempt's publish.json may still name the old, rejected branch)
                # leaves the fold nothing to carry (#593). Hold it, and via `_runnable` its
                # dependents, rather than stop the run. A branch pushed this run is folded
                # even if `gh pr create` failed after it. Not in a dry-run: the stub pushes
                # nothing and records no branch.
                if not dry:
                    for d in integrate.unpublished(accepted, pushed=pushed):
                        if d.name not in held_unpushed:
                            held_unpushed.add(d.name)
                            print(f"flow: {d.name} {_no_branch(d, unsettled)} — left out "
                                  f"of the integration fold; bundles that depend on it or "
                                  f"are its `Conflicts with` partners are held this run.",
                                  file=sys.stderr)
                # ONE lock scope covers fold, tip read AND re-gate (#297 review round 10),
                # shared with the pre-wave carry (`_fold_lines`, #646). A bundle of this wave
                # whose branch conflicts with ones of the wave the fold merged before it, not
                # with the line the wave found, is held, not stopped on (#674): left out of
                # this and every later fold. So is one whose conflict bundles already on the
                # line explain, a finished id the carry put there included (#747).
                had = set(held_conflict)
                taken = _heads_taken(bases_took, line_cut, pushed)   # #727
                wave_names = [d.name for d in complete]
                regates: dict[tuple[str, str], dict] = {}   # each one not green (#1251)
                try:
                    folded, tips, red = _fold_lines(
                        cfg, [d for d in accepted
                              if d.name not in held_unpushed and d.name not in held_conflict],
                        dry=dry, folded_this_run=dict(folded_tips), batch=run_batch,
                        carried=carried_heads, held_out=None if dry else held_conflict,
                        wave=wave_names, bases=taken[0], line_prs=taken[1],
                        finished_heads=finished_heads, rerun=rerun, regates=regates)
                except integrate.IntegrationError as exc:
                    _announce_conflict_holds(cfg, held_conflict,
                                             [n for n in held_conflict if n not in had], k,
                                             wave=wave_names, finished=finished_heads)
                    print(f"flow: wave {k} did not integrate ({exc}); STOPPING — "
                          f"later waves not run.", file=sys.stderr)
                    line_stopped = True
                    break
                _announce_conflict_holds(cfg, held_conflict,
                                         [n for n in held_conflict if n not in had], k,
                                         wave=wave_names, finished=finished_heads)
                # The next fold continues from exactly each pushed tip and refuses a line
                # another run moved (#593). A dry-run pushes nothing (None).
                folded_tips.update(tips)
                if folded and not dry:
                    # Update, not replace: a target only the carry folded keeps its line.
                    integ.update({tgt: branch for tgt, (branch, _wt) in folded.items()})
                # Optional re-gate (#wave-model): EACH folded combination is validated over
                # its integration tip before the next wave builds on it; any red ⇒ STOP. So
                # does a re-gate that reached no verdict (#1060): not green, so no later wave
                # builds on it, under its own message. Either names its cause and where the
                # output is (#1251).
                if red:
                    _announce_regate_stop(k, red, folded, regates, _fixes_on_line(
                        cfg, red[0], accepted, carried_heads, finished_heads))
                    line_stopped = True
                    break

    _sweep_quietly(cfg, bundles)  # publish/freeze boundary — reclaim footprint (#297)
    results = {d.name.replace("issue_", ""): state.state(d) for d in bundles}
    if do_act:
        _maybe_run_act(cfg, today,
                       any_complete=any(s == state.COMPLETE for s in results.values()))
    # Never silent about a split children this run never reached (#566) — the end-of-run
    # half of the invariant `cli._split`'s conditional line promises: every child a split
    # produced is either driven by this run or named, with the command that drives it, by
    # the time it ends.
    _warn_stranded_split_children(cfg, bundles, adopt_seeds)
    # Each bundle a fold held for a conflict, again, with the step to take (#674, #747).
    _report_conflict_holds(cfg, held_conflict)
    # Each bundle this run accepted whose accepted patch is on no PR against its target
    # (#926): its `gh pr create` failed after the push, it was not pushed at all (its texts
    # failed T4 — in the last wave, where no fold holds it, too), or it was published for
    # another patch or target. In any wave mode: merge mode's merge runs only for a non-final
    # wave. One the fold already held "unpushed" keeps that one hold and its one line.
    if no_pr is not None:
        for d in accepted:
            # What publish stopped for is named already, with the way out, and fails the run by
            # itself (#1297).
            if d.name not in held_unpushed and d.name not in unsettled:
                _check_no_pr(cfg, d, no_pr, pushed=pushed)
    # A carried branch rewritten after the run's last fold read it (#695) — after Act on
    # purpose, so the window covers it too (Act never re-decides a bundle's disposition).
    # Only where a fold ran: `carried_heads` is filled by a stack-mode fold that pushed, so
    # it is empty with publishing off, in merge mode and in a dry-run. Not after the loop
    # stopped on the line: that run already ends non-zero, and reported the rewrite a fold
    # refused. What the run's PRs hold is checked too (#727). Every branch the line carries
    # is judged, one a base's refusal named on a hold line too (#738): that line said why a
    # bundle was not built, this one says what the line and the run's PRs still hold.
    taken = _heads_taken(bases_took, line_cut, pushed)
    late = (_report_late_rewrites(cfg, accepted, carried_heads, run_batch, bases=taken[0],
                                  line_prs=taken[1])
            if carried_heads and not line_stopped else {})
    # Last of all the checks, so that nothing between the sweep and here is missed.
    _report_held_by_now(bundles, results, unsettled)
    # The run's holds, for the caller's exit code (#693): a bundle a fold held reads COMPLETE
    # above, and one held before it was built (#738) reads as it was left (PLANNED). Keyed
    # exactly as `results` is, so each held id is a key of the map returned beside it.
    # A late rewrite ("rewritten", or "unchecked" for a branch the check could not judge)
    # fails the run (exit 1, `cli._results_rc`), so it is written last: it outranks a hold.
    # So does a bundle the run stopped at for its record (#1294), whatever state it reads.
    if holds is not None:
        holds.update({n.replace("issue_", ""): "unpushed" for n in sorted(held_unpushed)})
        _no_pr_holds(holds, no_pr)
        holds.update({n.replace("issue_", ""): "conflict" for n in held_conflict})
        holds.update({n.replace("issue_", ""): "base" for n in sorted(held_base)})
        holds.update({n.replace("issue_", ""): UNMERGED_HOLD
                      for n in sorted(unmerged_holds or {})})
        holds.update({n.replace("issue_", ""): hold.UNFINISHED for n in sorted(unsettled)})
        holds.update({n.replace("issue_", ""): why for n, why in late.items()})
    return results


def _report_held_by_now(bundles: list[Path], results: dict[str, str],
                        unsettled: set[str]) -> None:
    """At the end of the run, one stderr line per bundle of it that the record of an unfinished
    beat holds by now, with that record and the way out (#1297). What outlived such a beat can write
    at any time, so a bundle that read COMPLETE when the last wave ended can be held since, by the
    sweep or while Act ran. It then fails the run, and reads ``HELD`` in ``results``, and no other
    line says why. One that was held before that is named again, as its line can be far up. Not one
    that the run itself holds: the run's own cause was given (``hold.held``). One that ``results``
    has as held, but that was released since, counts as what it reads now."""
    for d in bundles:
        iid = d.name.replace("issue_", "")
        by, release = (unfinished.told(d) if hold.held(d) == hold.UNFINISHED else ("", ""))
        if by:
            unsettled.add(d.name)
            results[iid] = state.HELD
            print(f"flow: {d.name} reads {state.HELD} at the end of this run{by}, so the run "
                  f"fails. {release}, then re-run.", file=sys.stderr)
        elif results[iid] == state.HELD:
            results[iid] = state.state(d)


def _report_late_rewrites(cfg: Config, accepted: list[Path], carried: Mapping[str, str],
                          batch: Collection[str], *, bases: integrate.Bases | None = None,
                          line_prs: integrate.LinePrs | None = None) -> dict[str, str]:
    """Check, once more at the end of the run, every branch a fold of this run carried
    (#695), and name each one rewritten since on stderr — one line per bundle, the facts
    and remedy :func:`integrate.rewritten_carried` gives. A fold checks the branches it
    carried only before the NEXT fold, so a rewrite during the run's last fold or after it
    left the line with commits no PR holds any more, and the run ended as if all was well.

    Returns ``{name: "rewritten"}`` for those, for the caller's exit code, and
    ``{name: "unchecked"}`` for each branch the check could not judge (its checkout's fetch
    failed twice, a git step failed): the run cannot say its line matches that PR, so it
    does not end as a success either. Those are named after the rewrites, one line per
    cause, with each branch and the commit the line took from it, to check by hand, and what
    to do for one that no longer holds it. The cause is what failed
    (``integrate.IntegrationError.cause``), never the step a fold's error gives (re-run):
    this run has already pushed its line. Each target and each branch is judged on its own,
    so a branch that cannot be checked never hides a rewrite found on another.

    ``bases`` / ``line_prs`` (#727, :func:`_heads_taken`): what the run's PRs hold is checked
    too; a bundle's own base is named on lines of its own, and the line's name the PRs cut
    from it holding a lost head (unchecked: any head) of the branch. A branch both rewritten
    and unchecked (two heads) is "rewritten"."""
    rewritten, unchecked = integrate.rewritten_carried(cfg, accepted, carried, batch,
                                                       bases=bases, line_prs=line_prs)
    for name in sorted(rewritten):
        for report in rewritten[name]:
            print(f"flow: {report}.", file=sys.stderr)
    on_line: dict[str, list[str]] = {}   # what failed → the line's branches it left unchecked
    cut: dict[str, list[str]] = {}       # … → the PRs cut from the line holding one of them
    on_base: dict[str, list[str]] = {}   # … → the heads bundles' own bases took (#727)
    for name, items in sorted(unchecked.items()):
        for ref, why, took, by in items:
            if by is None:
                on_line.setdefault(why, []).append(f"{name}'s {ref} ({took[:12]})")
                cut.setdefault(why, []).extend(o for o, _h in (line_prs or {}).get(name, ()))
            else:
                on_base.setdefault(why, []).append(
                    f"{name}'s {ref} ({took[:12]}), which {by[0]}'s own base {by[1]} took")
    for why, branches in on_line.items():
        prs = ", ".join(dict.fromkeys(cut[why]))
        print(f"flow: could not check whether a branch this run folded onto its line was "
              f"rewritten since ({why}), so the line may carry commits no PR holds any "
              f"more. Check by hand that each of these branches still contains the commit "
              f"the line took from it: {'; '.join(branches)}. Restore one that does not to "
              f"that commit or a commit that contains it"
              + (f", or rebuild on that branch every PR this run cut from the line while it "
                 f"held a commit of that branch ({prs}), before any of them merges." if prs
                 else "; no PR this run cut from the line holds a commit of these branches."),
              file=sys.stderr)
    for why, branches in on_base.items():
        print(f"flow: could not check whether a branch a bundle's own base took a commit "
              f"from was rewritten since ({why}), so that bundle's PR may hold commits the "
              f"branch no longer has. Check by hand that each of these branches still "
              f"contains the commit named with it: {'; '.join(branches)}. Restore one that "
              f"does not to that commit or a commit that contains it, or rebuild on that "
              f"branch the PR of the bundle whose base took it, before it merges.",
              file=sys.stderr)
    return ({name: "unchecked" for name in sorted(unchecked)}
            | {name: "rewritten" for name in sorted(rewritten)})


# ----------------------------------------------------------------------------
# Batch flow — one Plan session briefs several issues; build all, then sign off.
# ----------------------------------------------------------------------------
@hold.scoped
def flow_batch(
    cfg: Config,
    *,
    csv: str | None = None,
    do_publish: bool = True,
    do_act: bool = False,
    by: str = "",
    today: str | None = None,
    max_passes: int | None = None,
    claims: drive_claim.Run | None = None,
    holds: dict[str, str] | None = None,
) -> dict[str, str]:
    """Plan many → drive every in-flight bundle to sign-off → publish → Act once. **Resumable.**

    Runs the batch Plan session, then builds / checks / signs off EVERY bundle that
    has work left — the ones this session briefed AND any already in flight — so
    re-running ``flow --from-csv`` picks up where it left off instead of failing on
    "no new briefs". COMPLETE bundles (done), DISCONTINUED ones (abandoned) and UNPLANNED
    ones (no brief — e.g. an issue the planner chose to skip) are left alone. Returns
    ``{issue_id: state}``.

    With ``claims`` (the CLI run's, #565) the sweep is the run's IMPLICIT reach, so it
    excludes rather than refuses: an in-flight bundle this run may not drive — another live
    run holds it, or its claim cannot be recorded — is named and left alone, and the rest of
    the batch is driven. One the scheduler then holds is let go again at once, since this
    run will not drive it. The Plan session itself runs BEFORE any of this, and is not
    fenced: see :mod:`drive_claim`. A swept bundle whose iterate-plan an earlier run parked
    (#782) is re-planned once it is claimed, in a Plan session of its own, before the sweep
    is scheduled (:func:`_replan_unparked`).

    ``claims`` also holds :func:`drive_claim.sweep_marker` for the SPAN of this call (#566):
    from here until every in-flight bundle has been claimed or excluded, so
    ``cli._split``'s live-holder check can tell "a live CSV batch has not swept yet" — this
    Plan session (above) can itself run a ``pdca split --accept`` on a bundle nothing has
    claimed yet, since the sweep pulls in EVERY in-flight bundle, that includes whatever it
    just split. Best-effort and never gates the batch: a marker this cannot record still
    leaves the ordinary per-bundle claims to refuse or exclude correctly, exactly as before.

    ``holds`` is handed to :func:`_drive_and_act` unchanged (#693).

    Raises :class:`unfinished.Unsettled`, before the Plan session, when a record an unfinished
    gate run left for a bundle that session may write cannot be removed (#1294); it names every
    such record, and none is gone then.
    """
    today = today or datetime.date.today().isoformat()
    marker = drive_claim.sweep_marker(cfg) if claims is not None else None
    if claims is not None:
        claims.take(marker)   # best-effort (#566): informational only, see above.
    try:
        # The planner picks its bundles itself and has no record of its own on disk, so one that
        # an unfinished gate run left would take the brief it writes, or revises, for a row's
        # (#1294). A finished bundle, or one another live run drives, is none of this run's.
        unfinished.before_session(cfg.bundle_root, leave=lambda d: (
            state.state(d) in (state.COMPLETE, state.DISCONTINUED) or drive_claim.held(cfg, d)))
        leaves.do_plan_batch(cfg, csv)
        # Resume set: every bundle with a brief that isn't finished. UNPLANNED (skipped /
        # un-briefed), COMPLETE (done), DISCONTINUED (deliberately abandoned) and RESOLVED
        # (settled in the tracker, #302) are excluded, so a re-run is idempotent and a
        # discontinued or resolved bundle stays out of the sweep.
        bundles = sorted(
            (cfg.bundle_root / name for name in _bundle_dirs(cfg)
             if state.state(cfg.bundle_root / name)
             not in (state.COMPLETE, state.UNPLANNED, state.DISCONTINUED, state.RESOLVED)),
            key=lambda p: p.name,
        )
        # The batch identity (#591): the sweep as taken at run start, before the claim /
        # `_admit` / scheduling trims below — it scopes this run's integration line. No
        # resume stability: finished bundles leave the sweep, so a re-run gets a fresh line
        # of its own — never another run's.
        swept = [d.name for d in bundles]
        if not bundles:
            print("flow: nothing to do — no in-flight briefs (all COMPLETE or none authored; "
                  "brief new issues to add work).", file=sys.stderr)
            return {}
        if claims is not None:
            bundles = _claim_swept(claims, bundles)
            if not bundles:
                print("flow: nothing to drive — this run could not claim any in-flight "
                      "bundle (each is named above).", file=sys.stderr)
                return {}
        # After the claim too (#565), and before anything below reads a brief: an
        # iterate-plan an earlier run parked (#782) is applied and re-planned now, so the
        # new brief is the one the run schedules.
        bundles = _replan_unparked(cfg, bundles, csv=csv, claims=claims)
        # After the claim, never in the state filter above (#565): a briefless bundle past Do
        # is given its brief or named and left out — never written while another run holds
        # it, and never driven without one (#597). So is one that the record of an unfinished
        # gate run holds, whatever its files read (#1294).
        bundles = [d for d in bundles if _admit(cfg, d, claims)]
        if not bundles:
            print("flow: nothing to drive — every in-flight bundle is held or has no brief.md "
                  "(each is named above).", file=sys.stderr)
            return {}
        # Resume tolerance (#191): the sweep pulls in EVERY in-flight bundle, so a stale /
        # misconfigured `Depends on` in an unrelated leftover must not abort the whole run.
        # Hold (skip this run, leave in-flight) any bundle with an unresolvable dependency or
        # in a cycle — plus its in-batch dependents — and drive the schedulable remainder.
        bundles, held = waves.partition_schedulable(cfg, bundles)
        _report_held(held)  # one report shape, shared with split adoption (#469)
        if claims is not None:
            # Claimed to be driven, then held: this run will not drive them after all, and
            # the line above has just told the operator to resolve it and re-run — which
            # must not be refused by this run (#565). Let go at once, as adoption lets go of
            # a child it drops, and BEFORE the "nothing schedulable" return below, which is
            # the same decision taken over every swept bundle at once.
            for name in held:
                claims.release(cfg.bundle_root / name)
        if not bundles:
            # None mode resolves no edge to a bundle outside the batch (#844): it holds an edge
            # that can never land on its dependent's base, a cycle, or a dependent of either.
            why = ("is held on an edge that can never land on its base, or a cycle"
                   if cfg.wave_mode == "none" else
                   "is held on an unresolved dependency or a cycle")
            print(f"flow: nothing schedulable — every in-flight bundle {why}.", file=sys.stderr)
            return {}
        return _drive_and_act(cfg, bundles, do_publish=do_publish, do_act=do_act, by=by,
                              today=today, max_passes=max_passes, claims=claims,
                              batch=swept, holds=holds)
    finally:
        # The sweep is fully decided by every return above (and by a raise, which leaves
        # nothing further for `cli._split` to promise about either) — released here so the
        # marker's life is exactly "this batch has not yet finished deciding what it drives".
        if claims is not None:
            claims.release(marker)


def _claim_swept(claims: drive_claim.Run, bundles: list[Path]) -> list[Path]:
    """The swept bundles this run could claim (#565); each one it may not drive is named
    (:func:`_excluded`) and left alone. Claimed BEFORE the scheduler partitions the sweep,
    so a bundle whose prerequisite another run is driving is held by the partition rather
    than scheduled against a base that lacks it."""
    out: list[Path] = []
    for d in bundles:
        why = claims.take(d)
        if why is None:
            out.append(d)
        else:
            _excluded(d, "NOT driven", why)
    return out


# ----------------------------------------------------------------------------
# Id-seeded flow — drive specific already-briefed bundles, no Plan beat.
# ----------------------------------------------------------------------------
@hold.scoped
def flow_ids(
    cfg: Config,
    ids: list[str],
    *,
    plan_missing: bool = False,
    csv: str | None = None,
    do_publish: bool = True,
    do_act: bool = False,
    by: str = "",
    today: str | None = None,
    max_passes: int | None = None,
    claims: drive_claim.Run | None = None,
    holds: dict[str, str] | None = None,
) -> dict[str, str]:
    """Drive specific bundles by id through the FULL cycle to Act.

    Like :func:`flow_batch` but seeded by explicit ids. By default there is **no Plan
    beat** — the bundles must already have a brief. With ``plan_missing`` (issue #65) a
    **Plan pre-pass** first briefs any UNPLANNED id in the list in ONE shared interactive
    session (``do_plan_batch`` over those ids, reading each bundle's ``notes.json``), making
    this the id-seeded analogue of ``flow_batch``. Ids still UNPLANNED after the pre-pass
    (planner skipped them) and terminal ids (COMPLETE / DISCONTINUED) are left alone —
    except that an id terminal on a ``split`` is ALSO handed to :func:`_drive_and_act` as an
    **adoption seed** (#473), so a run named after a parent whose children an earlier run
    stranded drives those children instead of only re-printing the hint at them. An id
    whose iterate-plan an earlier run parked (#782) is re-opened for Plan just before the
    pre-pass (:func:`_unpark`), so the pre-pass re-plans it with the rest and its new brief
    sets the run.

    Returns ``{issue_id: state}`` for **every id it was given** (issue #468), driven or
    skipped — a skipped id's disposition is its state on disk, the same value
    ``_drive_and_act`` records for a bundle it DID drive. TOTAL, because this map is the
    single authority both ``pdca flow <id>`` and ``pdca flow <id> <id>`` report and derive
    their exit code from (``cli._flow``): a map that silently omitted the ids it skipped
    would force each caller to fill the gaps itself, which is precisely how the two CLI
    shapes came to disagree — the same DISCONTINUED bundle exited 1 alone and 0 next to a
    completing sibling, because only one shape could see it. Unlike ``flow_batch``, whose
    caller passes no id list and can therefore only be told what was driven, every id here
    was ASKED FOR by name and so gets an answer.

    ``claims`` is the CLI run's claim scope (#565), and the CLI has ALREADY claimed every id
    in ``ids`` with it — before this function's first write, the revalidation below — or
    refused the run (``cli._flow``). An id the filter below SKIPS is let go there: this run
    will not drive it, so a run that names it next is not refused. The one exception is a
    split parent handed on as an adoption SEED, which is held until its adoption pre-pass
    has read it (:func:`_drive_and_act`). The rest reach adoption through
    :func:`_drive_and_act`.

    ``holds`` is handed to :func:`_drive_and_act` (#693). An id skipped here is held in one
    case (#926): COMPLETE, where the run publishes for real, with its accepted patch on no PR
    against its target (:func:`_no_pr`) — ``"no-pr"``, its hold line printed in place of
    :func:`_terminal_hint`, written to ``holds`` with the run's other no-PR holds
    (:func:`_no_pr_holds`). So the same ``pdca flow <ids>`` that left it there exits 3 on
    every re-run until it is published.

    Where the record of an unfinished beat holds one of ``ids``, none is driven and nothing is
    written (:func:`unfinished_named`, #1297): the map then has that one as ``HELD``, and the
    others as they stand.
    """
    today = today or datetime.date.today().isoformat()

    # Before the first write below (#1297). The CLI has asked already; a caller of its own has
    # not, and another gate run can have been killed over one of them since.
    held = unfinished_named(cfg, ids)
    if held:
        return {iid: state.HELD if iid in held else state.state(cfg.bundle(iid)) for iid in ids}

    # A cached RESOLVED marker may be stale (#302 review round 5): revalidate the
    # explicitly listed ids against the live tracker, exactly like the single-id CLI
    # path — a REOPENED issue clears its marker (and sets the closure-era notes aside)
    # BEFORE the plan-missing set is computed, so the bundle re-enters this very run
    # instead of being skipped as terminal forever.
    for iid in ids:
        b = cfg.bundle(iid)
        if (b.exists() and state.state(b) == state.RESOLVED
                and sources.tracker_issue_reopened(cfg, iid)):
            if sources.clear_resolved_marker(b):
                print(f"flow: issue_{iid} — the tracker issue is OPEN again; cleared "
                      "the resolved marker and planning it.", file=sys.stderr)
            # else: clear_resolved_marker printed the failure (#302 review round 11);
            # the bundle stays RESOLVED and the drive-set filter below skips it with
            # its own terminal note — loud, never a silent "planned" claim.

    # An iterate-plan an earlier run parked (#782) is applied first: the bundle is then
    # UNPLANNED, so the pre-pass below re-plans it with the rest, and its new brief is the one
    # `_drive_and_act` sets the run's waves, merge waits (#647) and own bases (#727) from.
    for iid in ids:
        _unpark(cfg, cfg.bundle(iid))
    # Optional Plan pre-pass (#65): brief the UNPLANNED ids in one shared session, before
    # the drive set is filtered, so the un-briefed ones become drivable. A csv enables it too.
    if plan_missing or csv:
        # Not one where an unfinished gate run's record would take the brief for a row's, and
        # cannot be removed (#1294): a bundle that stood there before can have left it.
        plan_targets = [iid for iid in ids
                        if state.state(cfg.bundle(iid)) == state.UNPLANNED
                        and unfinished.may_write(cfg.bundle(iid), "flow")]
        if plan_targets:
            for iid in plan_targets:
                cfg.bundle(iid).mkdir(parents=True, exist_ok=True)
            leaves.do_plan_batch(cfg, csv, ids=plan_targets)

    bundles: list[Path] = []
    skipped: dict[str, str] = {}   # asked for, not driven — still gets a disposition (#468)
    seeds: list[Path] = []       # terminal on a split — examined for stranded kids (#473)
    # The no-PR check of a finished id (#926), where the run publishes for real: each bundle
    # it read → why it is on no PR ("" = it is not), and the run's set of no-digest notes.
    # Handed on to `_drive_and_act`, which goes on with it, so a bundle read here is not read
    # or noted again by an adoption or a prerequisite's merge (#865).
    no_pr = _NoPrCheck() if do_publish and cfg.publisher.mode != "stub" else None
    for iid in ids:
        d = cfg.bundle(iid)
        s = state.state(d)
        if not d.exists() or s == state.UNPLANNED:
            print(f"flow: {d.name} — no brief.md, skipped (brief it at Plan first)", file=sys.stderr)
            skipped[iid] = s
            if claims is not None:
                claims.release(d)          # not driven by this run after all (#565)
            continue
        if s in _TERMINAL:
            print(f"flow: {d.name} — already terminal ({s}), skipped", file=sys.stderr)
            # An accepted bundle whose accepted patch is on no PR is held, not finished
            # (#926): its hold line, with the way out, stands in for the hint's `rm -rf`. The
            # hold reaches the caller's exit code through `holds` (`_no_pr_holds`).
            held = no_pr is not None and bool(_check_no_pr(cfg, d, no_pr))
            hint = _terminal_hint(d, s, no_pr=held)   # the ONE recovery advice (#468)
            if hint:
                print(f"  {hint}", file=sys.stderr)
            skipped[iid] = s
            seed = _is_split_parent(d)
            if claims is not None and not seed:
                # Nothing to drive here, and nothing left to read either — which is the one
                # thing a SEED is still held for (its adoption pre-pass, released in
                # `_drive_and_act`). Let this one go now, so the next run that names it is
                # not refused by a run that has already finished with it (#565).
                claims.release(d)
            if seed:
                # Terminal on a `split` is nothing to DRIVE — but its children may still be
                # sitting PLANNED where the split left them, and naming the parent again is
                # the operator's recovery (#473). Dropping the id HERE, with nothing else
                # done about it, is precisely what stranded them; the run is handed the
                # parent as an adoption seed instead. Its own disposition stays in
                # `skipped`, so the results map both CLI shapes report still answers for
                # every id it was given (#468), and each child gets its own line from the
                # adoption report. The hint above still stands for whatever this run cannot
                # adopt, which is why it is qualified rather than replaced.
                print("  its children are examined for adoption into THIS run — that "
                      "command is only needed for whatever cannot be adopted, which is "
                      "named below.", file=sys.stderr)
                seeds.append(d)
            continue
        if not _admit(cfg, d, claims):
            # Past Do with no brief.md and none to rebuild (#597): named by `_admit`, and
            # still answered for in the map (#468), so the run cannot exit 0 over it.
            skipped[iid] = s
            continue
        bundles.append(d)
    if not bundles and not seeds:
        _no_pr_holds(holds, no_pr)    # nothing to drive: the filter's holds are the run's
        return skipped
    bundles.sort(key=lambda p: p.name)
    # The batch is the ids AS ASKED FOR (#591), skipped ones included, so a re-issued run
    # whose finished bundles are now skipped still folds onto the same integration line
    # (`integrate.batch_key` normalises `500` / `issue_500`, order and repeats).
    return skipped | _drive_and_act(cfg, bundles, adopt_seeds=seeds, do_publish=do_publish,
                                    do_act=do_act, by=by, today=today,
                                    max_passes=max_passes, claims=claims,
                                    batch=list(ids), holds=holds, no_pr_checked=no_pr)


def _bundle_dirs(cfg: Config) -> set[str]:
    """Names of the existing ``issue_*`` bundle directories."""
    if not cfg.bundle_root.exists():
        return set()
    return {p.name for p in cfg.bundle_root.glob("issue_*") if p.is_dir()}
