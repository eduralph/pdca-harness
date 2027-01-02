"""Deterministic Check gates → ``check-gates.json`` (docs 02 / 04, the gates path).

The gates are the *only* blocking path in Check — no model in the gating loop.
**Single-sourcing** (docs 04 §Single-sourcing) is the load-bearing property: the
gate *commands* live once in ``pdca.toml`` ``[[gates.checks]]``, and the same
``pdca gates`` entry point runs them for the local driver (over a bundle) and for
CI (over the PR working tree). There is no second implementation to drift.

Each configured check: ``{id, tier, label, cmd, gating, scope, target?}`` where
``scope`` is ``"repo"`` (runs against the working tree — what CI re-runs) or
``"bundle"`` (needs the bundle/patch context — local only), and the optional
``target`` (a project label or list of labels, e.g. ``"core"`` / ``["addon",
"frontend"]``) runs the check only when those labels are a SUBSET of the bundle's
label set (subset = AND). The bundle is classified from its brief: a primary axis
(``[gates] target_default`` + ``[gates.target_match]``) plus additive flags
(``[gates.target_flags]``); unset ⇒ no filtering. A check passes iff its ``cmd``
exits 0, fails on any other exit, and may instead declare itself **unverifiable**
when it genuinely cannot run its mechanical check (issue #46): exit
:data:`UNVERIFIABLE_RC` (77, the automake SKIP convention) **or** *declare* it by printing
a line that STARTS with :data:`UNVERIFIABLE_MARKER` (``PDCA-UNVERIFIABLE: <reason>``;
leading whitespace ignored) **while exiting 0 or 77** — the marker lets a gate that did NOT
fail defer to the human. It counts only on a non-failing exit, because a gate that failed
has failed whatever it printed (#329), and only at the start of a line, because a mid-line
occurrence is text the gate merely RELAYED (a child's log line, a quoted source comment),
not a verdict the gate declared (#428). When
``[[gates.checks]]`` is empty the driver falls back to all-PASS stub rows, so the
offline vertical slice still runs.

The row's **evidence line** follows the same declaration rule (issue #402): a gate states
its verdict summary by printing a line that STARTS with :data:`EVIDENCE_MARKER`
(``PDCA-EVIDENCE: <summary>``), and that summary — the LAST such line, a gate's final word
— becomes the row's ``path_line`` whatever the command relays afterwards. Without a
declaration the evidence falls back to the command's last output line, which is only ever
the gate's verdict by luck: the capture is one merged stdout+stderr stream, so a wrapper
that shells out to a suite files whatever that suite's children happened to flush last
(a scratch ``/tmp`` path from a since-deleted sandbox is not a reconstructable basis). The
marker declares evidence only — it never changes a verdict; the exit code alone decides
pass/fail, and only the ``PDCA-UNVERIFIABLE``/``PDCA-DEFERRED`` declarations can change
a ``result``.

A row: {check, result, oracle, rule_id, path_line, gating}. A row produced by a
bundle-scoped :func:`run_gates` additionally carries ``log`` (the bundle-relative path of
its full-output evidence log, ``gate-logs/<rule_id>.log``) and ``duration_secs`` (issue
#370) — additive keys, existing consumers unchanged. When that evidence log could NOT be
written, the row instead carries ``log_error`` (the reason) so a persistence failure is
never silent — the verdict itself is unaffected either way. The rows of a between-waves
re-gate that is not green carry them too, ``log`` as an absolute path under
:data:`REGATE_LOGS_DIR`, and one of them that never ran a command carries ``no_command``
instead (:func:`run_integration`, #1251). A row that failed because its ``[gates] runner``
cannot be started carries ``runner_error``, the runner as configured or ``unset``: nothing was
run, so it is a configuration error, not a finding (:func:`runner_misconfigured`, #1293).
``result`` ∈
``pass`` / ``fail`` / ``unverifiable`` / ``deferred`` / ``none``. A ``none`` row is a
judgment cell decided by the reviewer + human (docs 04 §judgment cell); it is listed for
matrix alignment and never gates. A **gating** ``unverifiable`` row is not a failure, but
it is not a green either: unless a gating row failed, it makes ``overall``
``unverifiable`` (``fail`` > ``unverifiable`` > ``pass``, :func:`_finalize`, #1060), so no
reader of ``overall`` takes a verdict the gate never reached for a pass. The driver also
routes the row into SUMMARY §6 NEEDS-HUMAN, where the C6 accept-guard forces the human to
clear it before sign-off.

A **``deferred``** row (issue #401) is the fourth member: the gate RAN and found its
subject **absent by design**, because the artifacts it audits are drafted later — the
Check-time run of a bundle-scoped T4 contribution row, whose ``commit-msg.txt`` /
``pr-description.md`` do not exist until publish. It is declared the same way
``unverifiable`` is — a line the gate STARTS with :data:`DEFERRED_MARKER`
(``PDCA-DEFERRED: <reason>``) while exiting 0 — but, unlike ``unverifiable``, it does not
count toward ``overall`` (a gating ``deferred`` row leaves it ``pass``), nor is it lifted
into SUMMARY §6: the condition is by-design and its substantive verdict is owed to a later
gate, so a §6 checkbox on every cycle trains the human to tick §6 unread — the guard C6
depends on. The deferral is honoured only for a row that is genuinely **re-gated later**
(:func:`_deferrable` → ``publish.publish_gates``); a row nothing re-runs has no later
verdict to defer to and keeps its pass/fail.

A **``pending``** row (issue #1040) was NOT RUN this round, by design: it declares
``rounds = "settled"``, and the wave's auto-iterating Check (:func:`run_gates` with
``defer_settled``) skips it on each round the loop may rebuild. The round that stops for the
human runs it once (:func:`run_settled`) on the tree that round PINNED — a byte snapshot of
``patch.diff`` (:data:`SETTLE_PATCH`), the lane's base commit, the verifier's base commit. A
gating ``pending`` row rolls ``overall`` up as ``unverifiable``; it, the in-progress marker
(:data:`SETTLE_MARKER`) or a patch that is not the snapshot refuses accept
(:func:`settle_blockers`).
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from . import (brief, do_safety, evidence, lane, merged, progress, rubric, signoff, state, unfinished,
               worktree)
from .config import Config

# A gate that cannot RUN its mechanical check (vs. running and failing) declares so:
# exit 77 (automake SKIP convention) or a marker line. The marker takes precedence —
# a gate may exit 0 and still defer to the human. Neither makes the ROW a failure, but a
# gating row with no verdict is not green either: it rolls `overall` up to "unverifiable"
# (see _finalize, #1060), and `pdca gates` exits with this same code for it.
UNVERIFIABLE_RC = 77
UNVERIFIABLE_MARKER = "PDCA-UNVERIFIABLE:"

# A gate states the summary that goes into the row's `path_line` the same way it declares
# `unverifiable`: a line that STARTS with this marker (issue #402). Anything else in the
# capture is output the gate RELAYED from what it ran, and must not be filed as its verdict.
EVIDENCE_MARKER = "PDCA-EVIDENCE:"

# A gate that ran and found its subject ABSENT BY DESIGN — the audit it performs has no
# subject yet, because the artifacts it lints are drafted later — declares the deferral
# with this marker while exiting 0 (issue #401). Same declaration rule as the two above:
# only at the start of a line, never a mid-line quotation the gate relayed (#428). Neither
# a pass nor a failure (see _finalize), and NOT routed to §6 (see assemble): the verdict is
# owed to the later gate that re-runs the row (see _deferrable).
DEFERRED_MARKER = "PDCA-DEFERRED:"

# The bundle directory holding one full-output evidence log per gate rule (issue #370).
# Defined in `state` (next to the archive list that moves it per round) — re-exported
# here because gates is the writer.
GATE_LOGS_DIR = state.GATE_LOGS_DIR
# Where, under `process_dir`, each integration re-gate that is not green keeps its rows' output
# in a directory of its own (#1251). For a person to read: the driver never reads it back.
REGATE_LOGS_DIR = "regate-logs"

# The settled round (issue #1040): a deferred row is recorded PENDING with PENDING_EVIDENCE,
# and the round's pin goes under SETTLE_KEY (`lane_base`, `verify_base`, `patch_sha256`). The
# two files are named in `state`, beside the archive list that moves them.
PENDING = "pending"
PENDING_EVIDENCE = ('NOT RUN by design — rounds = "settled": runs once, on the round handed to '
                    "the human (expected; not a finding)")
SETTLE_KEY = "settle"
SETTLE_PATCH = state.SETTLE_PATCH
SETTLE_MARKER = state.SETTLE_MARKER


# ----------------------------------------------------------------------------
# Gate-promotion lifecycle (issue #156): a check may carry ``promote_after = N``; once it
# has PASSED in its N most-recent frozen cycles it has earned promotion from advisory to
# gating. ``pdca gates --promotions`` lists the ready ones — hint-only, the human flips
# ``gating`` (nothing is auto-mutated). De-risks a new (often Act-proposed) gate, which
# should prove itself advisory before it is allowed to block.
# ----------------------------------------------------------------------------
GATES_JSON = "check-gates.json"
_PROMO_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _gates_record(d: Path) -> dict | None:
    """A bundle's frozen ``check-gates.json``, or None if absent/unreadable."""
    p = d / GATES_JSON
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def _signoff_date(d: Path) -> str:
    """A recency key for ordering frozen cycles — the ISO date in the §9 (``Check
    sign-off``) section of SUMMARY.md, or "" when none. Scoped to §9 so an ISO date in an
    earlier section (a brief/citation date) can't mis-order cycles and report a check ready
    whose most-recent sign-off run actually failed."""
    s = d / "SUMMARY.md"
    if not s.exists():
        return ""
    dm = _PROMO_DATE.search(signoff.signoff_section(s.read_text(encoding="utf-8")))
    return dm.group(1) if dm else ""


def _check_result(rec: dict, check_id: str) -> str | None:
    """The result this gate record holds for ``check_id`` (``pass`` / ``fail`` /
    ``unverifiable``), or None when the check didn't run / isn't recorded."""
    for row in rec.get("rows", []):
        if row.get("rule_id") == check_id:
            res = row.get("result")
            return res if res in ("pass", "fail", "unverifiable") else None
    return None


def promotion_candidates(cfg: Config) -> list[dict]:
    """Advisory checks (``gating = false``) carrying ``promote_after = N`` that have PASSED
    in their N most-recent frozen runs — earned promotion to gating. Each:
    ``{id, label, threshold}``. Hint-only; the human flips ``gating``."""
    advisory = [c for c in cfg.gates_checks
                if c.get("promote_after") and not bool(c.get("gating", True))]
    if not advisory or not cfg.bundle_root.exists():
        return []
    frozen = sorted((d for d in cfg.bundle_root.glob("issue_*")
                     if d.is_dir() and state.state(d) == state.COMPLETE),
                    key=_signoff_date, reverse=True)  # newest first
    records = [rec for rec in (_gates_record(d) for d in frozen) if rec]
    out: list[dict] = []
    for chk in advisory:
        try:
            n = int(chk["promote_after"])
        except (TypeError, ValueError):
            continue
        if n < 1:
            continue
        ran: list[str] = []
        for rec in records:
            res = _check_result(rec, chk.get("id", ""))
            if res is not None:
                ran.append(res)
            if len(ran) >= n:
                break
        if len(ran) >= n and all(r == "pass" for r in ran[:n]):
            out.append({"id": chk.get("id", ""), "label": chk.get("label", ""),
                        "threshold": n})
    return out


def run_gates(d: Path, cfg: Config, *, defer_settled: bool = False) -> dict:
    """Run every gate for bundle ``d`` (both repo- and bundle-scoped); write JSON.

    The FULL output of each check is persisted to ``<d>/gate-logs/<rule_id>.log``
    (issue #370): the 120-char ``path_line`` is the right *summary*, but it must not be
    the entire *record* — a gating red that parks the bundle needs its whole basis
    reconstructable from bundle files alone (the state-is-files doctrine). One file per
    rule id, overwritten per Check run.

    ``defer_settled`` (issue #1040) is passed only by the wave's auto-iterating Check
    (``driver.advance`` reads ``cfg.defer_settled_rows``): each applicable ``rounds =
    "settled"`` row (:func:`_settled_ids`, read on every call, so a bad one is always named)
    is then recorded ``pending`` and the round pinned under :data:`SETTLE_KEY`. A Check that
    pins nothing over a round that did (``pdca gates``) cannot clear the accept refusal: it
    keeps the pin — its digest only if its own rows read exactly those bytes (:func:`_attests`),
    none when the record it replaces lost the pin — and, over the record SUMMARY was assembled
    from, writes :data:`SETTLE_MARKER` first, so accept waits for SUMMARY to be re-assembled
    from its rows (``driver.settle``). A snapshot no record or SUMMARY used is a round that died
    before writing its record: a fresh Check drops it, as it drops an earlier Check's records of
    the leaves that ran unconfined (:func:`_start_afresh`, #982).

    Only what the driver captured from this run's commands is evidence (issue #909). A fresh
    run does not start beside a later beat's file it cannot have written
    (:func:`_refuse_leftovers`); the bundle is watched from just before the first row's command
    (:class:`_Watch`); and a run during which an owned entry was planted, changed or removed
    records nothing: what was planted is taken out, what changed is put back, one line names
    it, and :class:`GateRunRefused` is raised. A run that raises otherwise is cleaned up the
    same way before its exception goes on. A bundle whose earlier rows were not judged is refused
    first, with nothing run or written, while it reads otherwise than before them (#1294)."""
    settled = _settled_ids(cfg)
    _refuse_held(d, unfinished.stop_line(d))
    _refuse_leftovers(d)   # before anything is written or removed (#909)
    # A run over a record is no new Check: what its leaves recorded stays (#982).
    earlier = [] if os.path.exists(d / GATES_JSON) else [
        p.name for p in state.unconfined_records(d)]
    # What this writes or removes before the rows; the record of an unfinished run stays until
    # the watch's own takes its place (#1294).
    _refuse_held(d, unfinished.settle(d, only=(SETTLE_PATCH, SETTLE_MARKER, *earlier)))
    if earlier:
        _start_afresh(d)
    if not (d / GATES_JSON).exists() and not (d / "SUMMARY.md").exists():
        with contextlib.suppress(OSError):
            (d / SETTLE_PATCH).unlink(missing_ok=True)
    prior, seen = _gates_record(d), _identity(d)
    pinned = (d / SETTLE_PATCH).exists() or (isinstance(prior, dict) and SETTLE_KEY in prior)
    if pinned and state.state(d) == state.AWAITING_SIGNOFF:
        (d / SETTLE_MARKER).write_text("the gate rows were re-run after SUMMARY was assembled "
                                       "(`pdca gates`, issue #1040)\n", encoding="utf-8")
    record: dict = {}
    watch = _Watch(d)
    try:
        rows = _run_checks(cfg, cwd=cfg.root, bundle=d, scopes=("repo", "bundle"),
                           log_dir=d / GATE_LOGS_DIR, confirm=True,
                           settled=settled if defer_settled else frozenset(), record=record,
                           watch=watch)
    except _Touched as touched:
        raise watch.refused(touched.rule_id)[0] from None
    except BaseException as exc:
        watch.abort(exc)
        raise
    if not record and pinned:
        old = prior.get(SETTLE_KEY) if isinstance(prior, dict) else None
        old = old if isinstance(old, dict) else {}
        digest = old.get("patch_sha256")
        record = {**old, "patch_sha256": digest if _attests(d, seen, digest) else None}
        # A settled row's result here postdates the round's review, as a spliced one's does.
        rows = [{**r, "settled": True} if r.get("rule_id") in settled else r for r in rows]
    _refuse_held(d, unfinished.settle(d))   # still there when no row was run (#1294)
    return _finalize(rows, name=d.name, write_to=d, settle=record or None)


def _settled_ids(cfg: Config) -> frozenset[str]:
    """The ids of the ``[[gates.checks]]`` rows declaring ``rounds = "settled"`` (#1040), read
    trimmed and case-insensitively. Any value but those two, or a ``"settled"`` row whose
    ``id`` is empty or shared (:func:`run_settled` finds a row by it; ``config.py:607`` does not
    uniquify it), runs every round with a stderr line naming the row: the safe side, as for a
    malformed ``confirm_gating_fail`` (``config.py:620-624``). ``host_ci`` rows never defer."""
    ids = [c.get("id") for c in [*cfg.gates_checks, *cfg.host_ci_checks]]
    out: set[str] = set()
    for chk in cfg.gates_checks:
        if "rounds" not in chk:
            continue
        raw, rid = chk["rounds"], chk.get("id", "")
        word = raw.strip().lower() if isinstance(raw, str) else None
        if word == "every":
            continue
        if word != "settled":
            print(f"gates: row {rid!r} declares rounds = {raw!r}, which is neither \"every\" "
                  "nor \"settled\" — running it every round", file=sys.stderr, flush=True)
        elif not isinstance(rid, str) or not rid.strip() or ids.count(rid) > 1:
            print(f"gates: row {rid!r} declares rounds = \"settled\" but its id is empty or "
                  "shared with another configured row — running it every round (the settled "
                  "round finds a row by its id)", file=sys.stderr, flush=True)
        else:
            out.add(rid)
    return frozenset(out)


def run_settled(d: Path, cfg: Config) -> dict | None:
    """Settle a round that deferred rows (issue #1040): run each ``pending`` row of ``d``'s
    ``check-gates.json`` once, on the tree the round pinned, and splice the results over them
    in ONE write (:func:`_finalize`), so a run that dies part-way leaves them all ``pending``.

    No ref is read: with a lane the tree is rebuilt from the recorded ``lane_base`` and
    :data:`SETTLE_PATCH` (only while that still holds the recorded bytes), and the verifier gets
    the recorded ``verify_base``; with none (``lane_base`` null) the rows run in the primary
    checkout, as every round does there. A row reads ``$PDCA_BUNDLE/patch.diff`` itself, so
    nothing runs while that is not the recorded bytes (:func:`snapshot_mismatch`). The rows run
    under the gate run's provenance rule (#909, :class:`_Watch`): once a command plants,
    changes or removes an owned bundle entry — either file among them, even with the same
    bytes put back — no further row runs, what was planted is taken out, what changed is put
    back, one line says so, and nothing is spliced: the rows stay ``pending``. A write to
    either file outside the watched commands discards their results the same way. Otherwise
    every pending id is resolved, so no caller loops on one. A tree that cannot be rebuilt, or
    a pin that cannot be read, gives the gating ``worktree-mismatch`` red
    (:func:`_mismatch_row`) and each row ``unverifiable``, as does an id no longer configured
    (or now shared). Any other runs as configured now, with ``confirm=True``; one whose
    ``target`` no longer applies is dropped. ``gate-logs/`` is kept, the spliced rows' logs are
    written into it once they are done, and spliced rows carry ``settled: true``. Returns the
    record as written, or as found when nothing was spliced; None when it cannot be read.
    Raises :class:`GateRunRefused` when the bundle is held by the record of an unfinished run
    (#1294), when it cannot be listed, written to or read before the first row, or when what a
    row changed cannot all be taken out and put back, so ``driver.settle`` neither assembles
    SUMMARY nor removes its marker."""
    rec = _gates_record(d)
    if not isinstance(rec, dict) or not isinstance(rec.get("rows"), list):
        return None
    rows = [r for r in rec["rows"] if isinstance(r, dict)]
    pending = [i for i, r in enumerate(rows) if r.get("result") == PENDING]
    seen = _identity(d)   # before a byte is read: any write from here on shows
    if not pending or _mismatch(d, rec) is not None:
        return rec
    pin = rec.get(SETTLE_KEY)
    if not (isinstance(pin, dict) and all(isinstance(pin.get(k), (str, type(None)))
                                          for k in ("lane_base", "verify_base"))):
        pin = None
    lane = pin is not None and pin.get("lane_base") is not None
    tree = contextlib.ExitStack()
    run = broken = None
    watch = _Watch(d, settled=True)
    logs: list = []   # each row's log, written once the rows are shown to have left d alone
    try:
        if pin is None:
            raise worktree.WorktreeError(
                f"{d.name}: the round's pin ({SETTLE_KEY!r}) is missing from {GATES_JSON} or "
                "cannot be read, so the tree its rows ran on cannot be rebuilt")
        if lane and merged.patch_hash(d, SETTLE_PATCH) != pin.get("patch_sha256"):
            raise worktree.WorktreeError(
                f"{d.name}: {SETTLE_PATCH} is missing or is not the bytes the round "
                "recorded, so the tree its rows ran on cannot be rebuilt")
        wt, run = tree.enter_context(_rows_on(
            cfg, d, None, build=lane, logs=logs, confirm=True, observe=watch.observe,
            **({"patch_file": d / SETTLE_PATCH, "base_commit": pin["lane_base"]} if lane
               else {})))
        if lane and wt is None:
            raise worktree.WorktreeError(f"{d.name}: no lane can be rebuilt any more for "
                                         "the round's rows, which ran on one")
    except (worktree.WorktreeError, OSError, ValueError) as exc:
        tree.close()
        broken = exc
        print(f"gates: {exc} — failing closed, no settled row was run", file=sys.stderr)
    labels = _bundle_target(d, cfg.gate_target_match, cfg.gate_target_default,
                            cfg.gate_target_flags)
    ran: dict[int, dict | None] = {}   # index of a pending row → its result (None: dropped)
    try:
        with tree:
            if broken is None:
                watch.arm()   # the tree is built: right before the first row's command (#909)
            for i in pending:
                found = [c for c in cfg.gates_checks if c.get("id") == rows[i].get("rule_id")]
                if broken is not None or len(found) != 1:
                    why = (_reason(broken) if broken is not None
                           else "row no longer configured" if not found
                           else "row id now shared by several configured rows")
                    ran[i] = {**rows[i], "result": "unverifiable",
                              "path_line": f"settled round could not run it: {why}"[:160]}
                elif not _applies(found[0], ("repo", "bundle"), labels):
                    ran[i] = None   # its `target` no longer applies: skipped, as a skip is today
                else:
                    ran[i] = run(found[0], cfg.root, pin.get("verify_base"))
        watch.close()
    except _Touched as touched:
        # Nothing is spliced and the rows stay pending (#909); a run whose clean-up left
        # anything behind raises, so its caller assembles nothing over it.
        refusal, whole = watch.refused(touched.rule_id)
        if not whole:
            raise refusal from None
        return rec
    except BaseException as exc:
        watch.abort(exc)
        raise
    if _identity(d) != seen or _mismatch(d, rec) is not None:
        print(f"gates: {d.name}: patch.diff or {SETTLE_PATCH} was written while the settled "
              "round ran — its results are discarded and the rows stay pending",
              file=sys.stderr, flush=True)
        return rec
    _refuse_held(d, unfinished.settle(d))   # still there when no row was run (#1294)
    _write_logs(d / GATE_LOGS_DIR, logs)   # before the splice copies each row (key order)
    configured: list[dict] = []
    for i, r in enumerate(rows):
        if i in ran:
            if ran[i] is not None:
                configured.append({**ran[i], "settled": True})
        elif r.get("result") != "none" or r.get("rule_id"):   # `_assemble_matrix` re-adds
            configured.append(r)                              # its own placeholders
    if broken is not None:
        configured.append(_mismatch_row(broken))
    # The pin is kept as the round recorded it, readable or not: the accept guard compares the
    # patch with it (:func:`snapshot_mismatch`), and an unreadable one must still refuse.
    return _finalize(_assemble_matrix(configured, stub=False), name=d.name, write_to=d,
                     settle=rec.get(SETTLE_KEY))


def _pending_in(rec: object) -> list[dict]:
    """The rows a ``check-gates.json`` record holds ``pending`` (#1040) — none when it cannot
    be read (:func:`settle_blockers` refuses that case itself)."""
    rows = rec.get("rows") if isinstance(rec, dict) else None
    return ([r for r in rows if isinstance(r, dict) and r.get("result") == PENDING]
            if isinstance(rows, list) else [])


def pending_item(d: Path, row: dict) -> str:
    """The one wording of a ``pending`` row (#1040) as a §6 item and as an accept blocker, so
    the blocker ``flow.accept_blockers`` puts into §6 is the row assembly already rendered."""
    return (f"{row.get('check', '')} NOT RUN on this patch — gate `{row.get('rule_id') or '?'}` "
            "is `pending` (rounds = \"settled\"): accept is refused until it runs. Run "
            f"`pdca run {d.name.removeprefix('issue_')}`.")


def unsettled(d: Path) -> bool:
    """Does bundle ``d`` still owe its settled round (#1040) — a ``pending`` row, or the marker
    of a SUMMARY not yet re-assembled from the rows on record (a settling run that has not
    finished, or a ``pdca gates`` re-run)? Read by the wave's settle step and sign-off filter
    and by the ``pdca run`` backstop; the files are the state."""
    return bool(_pending_in(_gates_record(d))) or (d / SETTLE_MARKER).exists()


def snapshot_mismatch(d: Path) -> str | None:
    """Why bundle ``d``'s ``patch.diff`` is not the bytes its round's rows ran on (#1040), or
    None when it is or no round pinned it (:func:`_mismatch`)."""
    return _mismatch(d, _gates_record(d))


def settle_due(d: Path) -> tuple[bool, str | None]:
    """:func:`unsettled` and :func:`snapshot_mismatch` of bundle ``d`` from ONE read of its
    record, so ``driver.settle`` decides on one view of it."""
    rec = _gates_record(d)
    return bool(_pending_in(rec)) or (d / SETTLE_MARKER).exists(), _mismatch(d, rec)


def _mismatch(d: Path, rec: object) -> str | None:
    """:func:`snapshot_mismatch` of the record ``rec`` already read from ``d``, compared as
    :func:`merged._is_this_patch` compares, so an unreadable patch never matches; nor does an
    unreadable pin, one with no digest (its rows read other bytes), or none at all beside a
    surviving :data:`SETTLE_PATCH` (the round's record lost it). Copying the snapshot back is
    offered only while it still holds the recorded bytes."""
    if not isinstance(rec, dict) or (SETTLE_KEY not in rec and not (d / SETTLE_PATCH).exists()):
        return None
    pin = rec.get(SETTLE_KEY)
    digest = pin.get("patch_sha256") if isinstance(pin, dict) else None
    if merged._is_this_patch(d, digest):
        return None
    iterate = (f"`pdca signoff {d.name.removeprefix('issue_')} --iterate-do` so the patch is "
               "Checked again")
    if digest is None:
        return ("the gate rows on record attest no one patch.diff (rounds = \"settled\"): it was "
                "written while they ran, they were re-run (`pdca gates`) on other bytes, or the "
                f"round's record of it was lost or cannot be read — {iterate}")
    restore = (f"copy {SETTLE_PATCH} (those bytes) back over patch.diff, or "
               if merged.patch_hash(d, SETTLE_PATCH) == digest else "")
    return (f"patch.diff is not the patch the gate rows ran on (rounds = \"settled\") — "
            f"{restore}{iterate}")


def settle_blockers(d: Path) -> list[str]:
    """Why accept is refused on bundle ``d`` whatever §6 says (#1040): each ``pending`` row,
    the marker of a SUMMARY not yet assembled from the rows on record, a ``patch.diff`` that is
    not the snapshot the round's rows ran on, and — failing closed — a ``check-gates.json`` that
    cannot be read while a snapshot exists. Read from the files alone, so no §6 tick clears one
    — the record once, each file's digest at most once. Empty for a bundle no round deferred a
    row of."""
    iid = d.name.removeprefix("issue_")
    rec = _gates_record(d)
    out: list[str] = []
    if not isinstance(rec, dict) or not isinstance(rec.get("rows"), list):
        if (d / SETTLE_PATCH).exists():
            out.append(f"{GATES_JSON} cannot be read while {SETTLE_PATCH} exists, so it cannot "
                       "be shown that every gate row ran on this patch — `pdca signoff "
                       f"{iid} --iterate-do` so it is Checked again")
    else:
        out.extend(pending_item(d, r) for r in _pending_in(rec))
    if (d / SETTLE_MARKER).exists():
        out.append(f"{SETTLE_MARKER}: SUMMARY.md is not yet assembled from the gate rows on "
                   "record (a run settling them did not finish, or `pdca gates` re-ran them) — "
                   f"`pdca run {iid}` assembles it")
    if (why := _mismatch(d, rec)) is not None:
        out.append(why)
    return out


def _close_matrix_rows() -> list[dict]:
    """The 5/5/1 for a close-disposition bundle: every gate element N/A (no patch to
    verify). Each gate element is a non-gating ``none`` row, so ``overall`` = pass."""
    rows = _assemble_matrix([], stub=False)
    for r in rows:
        if r["oracle"] == "(no gate configured)":
            r["path_line"] = "N/A — close disposition (no patch to verify)"
    return rows


def run_close_gates(d: Path, cfg: Config) -> dict:
    """Write a Check matrix for a close-disposition bundle WITHOUT running any gate.

    A close / no-fix bundle (issue #60) has no patch.diff, so every gate element is
    N/A: there is nothing to verify. No gate command is executed — the gate
    *definitions* are unchanged (C4-verify is simply inapplicable). The human confirms
    the close at sign-off, not a gate. No leaf is run either, so none runs unconfined (#982).
    """
    _start_afresh(d)
    return _finalize(_close_matrix_rows(), name=d.name, write_to=d)


def run_close_gates_dry(d: Path, cfg: Config) -> dict:
    """The close matrix WITHOUT writing the frozen file — the revalidate counterpart of
    :func:`run_close_gates` (so re-gating a frozen close bundle confirms, not drifts)."""
    return _finalize(_close_matrix_rows(), name=d.name, write_to=None)


def run_working_tree(cfg: Config) -> dict:
    """Run only repo-scoped gates against the working tree (the CI merge re-gate)."""
    rows = _run_checks(cfg, cwd=cfg.root, bundle=None, scopes=("repo",))
    return _finalize(rows, name="working-tree", write_to=None)


def run_integration(cfg: Config, worktree_path: Path, *, hold_lock: bool = True) -> dict:
    """Run the repo-scoped gates against a wave integration worktree (#wave-model re-gate).

    Like :func:`run_working_tree`, but targeted at an explicit tree — the folded
    integration tip the *next* wave will build on. The gate commands run from it and see it
    as ``$PDCA_WORKTREE``, so a project's repo-scoped gate validates the *combination* of
    the waves so far: a result that is red though each fix was green alone means the
    caller STOPs before building the next wave on it, and so does one with no verdict
    (``overall`` ``unverifiable``, #1060). Never writes a frozen record.

    A re-gate that is not green keeps its evidence (#1251, :func:`_keep_regate_logs`): the
    caller stops or holds on it and the tree is swept, so its rows' output is written under
    ``cfg.process_dir`` once the verdict is known, after the last row's command. The result
    then carries, besides the record's own keys, ``commit`` (the tree's HEAD before the first
    row, None when unknown), ``log_dir`` (the absolute directory, None when nothing was kept)
    and ``log_note`` (why nothing was, or what else is left there). A configured row that never
    ran a command (a misconfigured delegation) has no output to keep, so it is marked
    ``no_command``: its evidence line is all there is of it. A green re-gate writes nothing.

    Runs under the tree's lifecycle lock (#297 review round 6): a concurrent
    ``pdca sweep`` — or another flow's publish-boundary sweep — must not remove the
    worktree mid-gate and invalidate this re-gate's result. ``hold_lock=False`` is
    for a caller that ALREADY holds this tree's lock continuously across fold and
    re-gate (the flow's ``locks`` stack, #297 review round 10) — re-acquiring here
    would deadlock against our own held flock, and releasing between fold and
    re-gate was exactly the gap another flow's sweep could remove the tree in."""
    from . import integrate  # lazy: gates is imported by integrate's callers
    with contextlib.ExitStack() as scope:
        if hold_lock:
            held = scope.enter_context(integrate.integ_lock(worktree_path))
            if not held:
                # Fail CLOSED (#297 review round 7): an unserialized re-gate could
                # read a tree a concurrent fold is rewriting — it would attest nothing.
                raise integrate.IntegrationError(
                    f"could not take the integration lock next to {worktree_path.name} "
                    f"— the re-gate cannot attest an unserialized tree")
        # Read before the first row: a row's shell could move HEAD (#1251).
        line, commit = _line_and_commit(worktree_path)
        started = datetime.now(timezone.utc)
        logs: list = []
        rows = _run_checks(cfg, cwd=worktree_path, bundle=None, scopes=("repo",),
                           worktree_override=worktree_path, collect=logs)
    result = _finalize(rows, name="integration", write_to=None)
    if result["overall"] != "pass":
        log_dir, note = _keep_regate_logs(cfg, logs, line=line, commit=commit, started=started)
        result.update({"commit": commit, "log_dir": log_dir, "log_note": note})
        ran = {id(row) for row, _label, _kw in logs}
        for row in rows:
            if row["result"] != "none" and id(row) not in ran:   # `none`: no gate configured
                row["no_command"] = True
    return result


def _line_and_commit(tree: Path) -> tuple[str | None, str | None]:
    """The branch checked out in ``tree`` and its commit, each None when it cannot be told:
    ``tree`` is not itself the top of a git checkout (one that merely lies inside another is
    not that one's), or git cannot read it. Never raises."""
    try:
        r = subprocess.run(["git", "-C", str(tree), "rev-parse", "--show-toplevel", "HEAD",
                            "--symbolic-full-name", "HEAD"], capture_output=True)
        *top, commit, ref = os.fsdecode(r.stdout).splitlines()
        if r.returncode != 0 or not os.path.samefile("\n".join(top), tree):
            return None, None
    except Exception:  # noqa: BLE001 — no git, no such tree, too few lines: it is unknown
        return None, None
    head = "refs/heads/"
    return (ref.removeprefix(head) if ref.startswith(head) else None), commit


def _keep_regate_logs(cfg: Config, logs: list, *, line: str | None, commit: str | None,
                      started: datetime) -> tuple[str | None, str]:
    """Write the output of a re-gate's rows (``logs``, as :func:`_run_one` collects them) into
    a new directory under ``process_dir``, never one that exists (#1251): the same line
    re-gated at the same commit keeps both samples. Returns ``(absolute directory, note)``, or
    ``(None, why)`` when no file was kept; the note is empty unless what was only staged could
    not be removed. A row whose own log could not be written carries ``log_error``. No failure
    here may touch the verdict or the caller's stop, so no ``Exception`` leaves it."""
    if not logs:
        return None, "no row ran a command, so there was no output to keep"
    name = "-".join((re.sub(r"[^A-Za-z0-9._-]", "_", line or "unknown-line")[-100:],
                     commit[:12] if commit else "unknown-commit",
                     started.strftime("%Y%m%dT%H%M%SZ")))
    try:
        root = Path(os.path.abspath(cfg.process_dir / REGATE_LOGS_DIR))
        root.mkdir(parents=True, exist_ok=True)
        for n in itertools.count(1):
            log_dir = root / (name if n == 1 else f"{name}-{n}")
            try:
                log_dir.mkdir()
                break
            except FileExistsError:   # an earlier re-gate's, same second: never reused
                continue
    except Exception as exc:  # noqa: BLE001 — evidence never breaks the re-gate
        return None, f"its output could not be kept: {_reason(exc)}"
    # Each log is written aside and moved in whole: a write that fails part-way (a full disk)
    # leaves no cut-off file among the kept ones, nor harms an earlier row's of the same name.
    part = log_dir / ".part"
    for entry in logs:
        row = entry[0]
        try:
            _write_logs(part, [entry], shown=str(log_dir))
            if row.get("log"):
                os.replace(part / Path(row["log"]).name, row["log"])
        except Exception as exc:  # noqa: BLE001 — this row's log only; the others are written
            row.pop("log", None)
            row["log_error"] = f"could not write its log: {_reason(exc)}"
    kept = any(row.get("log") for row, _label, _kw in logs)
    # What is kept is settled now. The rest is tidying: whatever it raises is only said. (Not
    # ``ignore_errors``: it hides why, and does not cover all that rmtree raises.)
    spent, left = part if kept else log_dir, ""   # made above, and holding no log that is kept
    try:
        shutil.rmtree(spent)
    except Exception as exc:  # noqa: BLE001 — neither the verdict nor the stop waits on it
        left = (f"what is left in {spent} may be incomplete and could not be removed: "
                f"{_reason(exc)}")
    if kept:
        return str(log_dir), left
    return None, "no row's log could be written" + (f"; {left}" if left else "")


def run_gates_dry(d: Path, cfg: Config) -> dict:
    """Run every gate for bundle ``d`` against the CURRENT engine WITHOUT writing the
    frozen ``check-gates.json`` — the gate runner behind ``pdca revalidate`` (issue #11).

    Same single-sourced ``_run_checks`` as :func:`run_gates`, but ``write_to=None`` so a
    re-gate of an already-COMPLETE bundle never mutates its frozen record. For the same
    reason no ``log_dir`` is passed (issue #370): ``gate-logs/`` is the frozen evidence
    behind the frozen verdict, and a later dry re-gate must not overwrite it either.
    ``confirm=True`` as in :func:`run_gates` (issue #371), so a re-gate applies the same
    confirm-once rule the frozen verdict was recorded under."""
    rows = _run_checks(cfg, cwd=cfg.root, bundle=d, scopes=("repo", "bundle"),
                       confirm=True)
    return _finalize(rows, name=d.name, write_to=None)


# ----------------------------------------------------------------------------
def _bundle_target(
    bundle: Path | None,
    match: dict[str, str],
    default: str,
    flags: dict[str, dict[str, str]] | None = None,
) -> frozenset[str] | None:
    """The bundle's gate-target label SET, or ``None`` when filtering doesn't apply.

    Two config-driven axes, both keyed off the bundle's brief:
      * **primary** — ``match`` maps a label → substring matched case-insensitively
        against the "Repo + branch target" field; first hit wins, else ``default``.
        Mutually-exclusive (e.g. core vs addon).
      * **flags** — additive labels: ``flags`` maps a label → ``{field, substring}``
        matched against any brief field (e.g. ``frontend`` ← a "Surfaces" field). Each
        match adds its label.

    Returns ``None`` when there's no bundle (CI working-tree re-gate) or no config at all
    — so an unconfigured project keeps running every gate. Filtering only ever *removes*
    an inapplicable gate, never adds one.
    """
    flags = flags or {}
    if bundle is None or (not match and not flags):
        return None
    brief_path = bundle / "brief.md"
    labels: set[str] = set()

    primary = None
    if match:
        target_field = brief.field(brief_path, "repo + branch target", "repo + branch").lower()
        for label, needle in match.items():
            if needle and needle.lower() in target_field:
                primary = label
                break
        primary = primary or default
    if primary:
        labels.add(primary)

    for label, rule in flags.items():
        field_name = rule.get("field", "repo + branch target")
        needle = rule.get("substring", "")
        if needle and needle.lower() in brief.field(brief_path, field_name).lower():
            labels.add(label)

    return frozenset(labels) or None


def _applies(chk: dict, scopes: tuple[str, ...], labels: frozenset[str] | None) -> bool:
    """True iff ``chk`` should run for this scope set and bundle label set. A check with
    no ``target`` always applies; a ``target`` (a label or list of labels) runs iff its
    labels are a SUBSET of ``labels`` (subset = AND). ``labels is None`` ⇒ unknown ⇒ run,
    never over-skip."""
    if chk.get("scope", "repo") not in scopes:
        return False
    tgt = chk.get("target")
    if not tgt or labels is None:
        return True
    want = {tgt} if isinstance(tgt, str) else set(tgt)
    return want <= labels


def _run_checks(cfg: Config, *, cwd: Path, bundle: Path | None, scopes: tuple[str, ...],
                worktree_override: Path | None = None,
                log_dir: Path | None = None, confirm: bool = False,
                settled: frozenset[str] = frozenset(),
                record: dict | None = None, watch: _Watch | None = None,
                collect: list | None = None) -> list[dict]:
    # ``collect`` (issue #1251): without a ``log_dir``, gets each row's evidence log for the
    # caller to write (or not) once it knows the verdict (:func:`run_integration`).
    # ``confirm`` (issue #371): re-run a failed gating row once before recording it. Only
    # the Check matrix passes it (:func:`run_gates` / :func:`run_gates_dry`); the
    # working-tree and integration re-gates keep one run per row, so a red there blocks
    # exactly as before.
    # ``watch`` (issue #909): only :func:`run_gates` passes it. It is armed right before the
    # first row's command, after every write of the driver's own (the settle snapshot, the
    # tree), takes the survey again after each command, and raises ``_Touched`` — no further
    # row runs — once the bundle differs; ``log_dir``'s logs are written only after the last
    # row, once the watch is closed.
    # No configured gates → the offline stub: the full 5/5/1 with the mechanical
    # gate elements stub-passed (so the offline slice runs green). A declared
    # [gates] host_ci row counts as real configuration too (#311).
    if not cfg.gates_checks and not cfg.host_ci_checks:
        return _assemble_matrix([], stub=True)

    labels = _bundle_target(bundle, cfg.gate_target_match, cfg.gate_target_default, cfg.gate_target_flags)
    # The settled round (issue #1040): ``settled`` names the rows the caller defers
    # (:func:`run_gates`). Each one that applies here is recorded `pending` instead of run,
    # and the round's tree is PINNED for the run that settles it (:func:`run_settled`): the
    # rows run on a byte snapshot of patch.diff, and ``record`` gets the lane's base commit
    # (resolved by the gate read itself, after its own fetch — never a separate earlier
    # read), the commit the per-fix verifier resets to, and the snapshot's digest. A round
    # either file was written in (:func:`_attests`) records nothing (#909): a row's write is
    # the watch's to put back, and one outside the rows refuses the round here. A round that
    # defers nothing — every caller but the wave's auto-iterating Check — takes today's path:
    # no snapshot, no record, the verifier's symbolic base ref.
    defer = frozenset(
        chk.get("id") for chk in cfg.gates_checks
        if isinstance(chk.get("id"), str) and chk.get("id") in settled
        and _applies(chk, scopes, labels)
    ) if bundle is not None and worktree_override is None else frozenset()
    snap = _snapshot_patch(bundle) if defer else None
    if snap is None:
        defer = frozenset()   # no snapshot, no pin: run every row (fail toward running it)
    pin: dict = {}
    # Worktree isolation (issue #94): if Do ran in an isolated worktree, gates test THAT
    # tree — expose it as $PDCA_WORKTREE so a gate cmd targets it, not the host checkout.
    # ``worktree_override`` (the wave integration re-gate, #wave-model) points the
    # repo-scoped gates at an explicit tree (the folded integration tip) instead.
    # Resolve the tree the gates read. `for_gate` (issues #226/#296) RECONSTRUCTS the lane
    # as base + patch.diff on every gating read — the lane is a warm checkout cache, never a
    # trusted content cache — and, when a DIFFERENT bundle owns the lane, spills to an
    # ephemeral OVERFLOW tree (when `[driver].overflow` > 0) instead. An overflow tree
    # is torn down by :func:`_rows_on` once the gates run. A tree that
    # cannot be made to match patch.diff raises WorktreeError: fail CLOSED with a synthetic
    # gating red — never run gates over mismatched content, never emit green for it (#296).
    # The lane lock (#296 review) is entered via `hold` and kept for the WHOLE gate run,
    # not just the reconstruction — so a concurrent reconstruction can't clean this run's
    # outputs mid-command; released by :func:`_rows_on`. A busy lane (an in-flight Do, another
    # gate run) raises WorktreeError → the same fail-closed red as a mismatched tree.
    rows_on = contextlib.ExitStack()
    logs: list | None = [] if log_dir is not None else collect   # written after the rows
    try:
        wt, run = rows_on.enter_context(_rows_on(
            cfg, bundle, worktree_override,
            build=worktree_override is None and bundle is not None, logs=logs,
            confirm=confirm, observe=watch.observe if watch is not None else None,
            **({"patch_file": bundle / SETTLE_PATCH, "record": pin} if defer else {})))
    except worktree.WorktreeError as exc:
        if snap is not None:
            with contextlib.suppress(OSError):  # nothing ran, so nothing was deferred
                (bundle / SETTLE_PATCH).unlink(missing_ok=True)
        print(f"gates: {exc} — failing closed, no gate was run", file=sys.stderr)
        return _assemble_matrix([_mismatch_row(exc)], stub=False)
    configured: list[dict] = []
    verify_pin = None
    with rows_on:   # from here on, whatever raises releases the lane and any overflow tree
        if defer and any(_verifies_base(c) for c in cfg.gates_checks
                         if _applies(c, scopes, labels)):
            # After the tree is built, before any row runs (#1040): the commit the verifier's
            # ladder ref names now. Exported in place of the ref in both of the round's passes,
            # so the verifier resets to one base however far the ref moves meanwhile. A ref
            # that does not resolve (no git target) is not pinned: the verifier gets the ref.
            verify_pin = worktree.commit_of(bundle, cfg, _base_ladder(cfg, bundle)[1])
        if watch is not None:
            watch.arm()   # right before the first row's command (#909)
        for chk in cfg.gates_checks:
            if not _applies(chk, scopes, labels):
                if chk.get("scope", "repo") in scopes and chk.get("target") and labels is not None:
                    print(f"  · gate {chk.get('id', '')} skipped "
                          f"(target={chk.get('target')}, bundle labels {set(labels)})",
                          file=sys.stderr, flush=True)
                continue
            if defer and isinstance(chk.get("id"), str) and chk.get("id") in defer:
                print(f"  · gate {chk.get('id')} scheduled for the settled round "
                      "(rounds = \"settled\") — recorded pending", file=sys.stderr, flush=True)
                configured.append(_pending_row(chk))
                continue
            configured.append(run(chk, cwd, verify_pin))
        # Host-only CI parity rows ([gates] host_ci, issue #311): commands the host's CI
        # runs on every PR but the delegated gate runner does not cover (a spell-checker,
        # a docs lint). Unlike the rows above (cwd=cfg.root; each command must target
        # $PDCA_WORKTREE itself), these run FROM the reconstructed base + patch.diff
        # tree: the point of the feature is that the HARNESS guarantees the tree under
        # test is the patched one — the T4 slot runs pre-apply, so it structurally cannot
        # see content that arrives in the patch. No bundle (the CI working-tree /
        # integration re-gate) ⇒ skipped: there the host's own CI runs these for real.
        # No patched tree (isolation off / target not a git checkout) ⇒ an UNVERIFIABLE
        # row (→ SUMMARY §6 NEEDS-HUMAN), never a run against the wrong tree — a green
        # over unpatched content is the exact lie this feature closes (#296 doctrine).
        if bundle is not None:
            for chk in cfg.host_ci_checks:
                if wt is None:
                    configured.append(_row(
                        f"{chk.get('tier', 'T4')} {chk.get('label', chk.get('id', ''))}",
                        "unverifiable",
                        oracle=chk.get("cmd", "") or chk.get("subcmd", ""),
                        rule_id=chk.get("id", ""),
                        path_line="host CI needs the patched tree — no worktree "
                                  "([driver].worktree off or target not a git checkout)",
                        gating=bool(chk.get("gating", True)),
                        element=chk.get("tier", "T4")))
                else:
                    configured.append(run(chk, wt))
        if watch is not None:
            watch.close()   # the final comparison: after the last row, before any write (#909)
    if defer and record is not None:
        digest, seen = snap
        if not _attests(bundle, seen, digest):
            # Not by a row — the watch saw none — so nothing here is a row's to put back; but
            # the rows read bytes no one digest names, so the round records nothing (#909).
            raise _refusal(bundle, f"patch.diff or {SETTLE_PATCH} was written while the "
                                   "round's tree was built or its rows ran, though by no row's "
                                   "command, so the round's rows read no one patch "
                                   "(rounds = \"settled\"). None of it is evidence: no verdict "
                                   f"was recorded — {GATES_JSON}, check-gates.md and "
                                   f"{GATE_LOGS_DIR}/ were not written by this run — and the "
                                   f"bundle reads {_state_of(bundle)}. Re-run once nothing "
                                   "else writes to the bundle.")
        record.update({"lane_base": pin.get("base"), "verify_base": verify_pin,
                       "patch_sha256": digest})
    if log_dir is not None:
        # One evidence set per Check run (issue #370): clear the previous run's logs, so
        # gate-logs/ holds exactly THIS run's files — a check since removed from the config
        # leaves no stale log masquerading as current evidence. Written only now, after both
        # row loops, so no row's command can overwrite or add to them (#909). A non-directory
        # squatting on the path survives this (ignore_errors) and is surfaced per row as
        # ``log_error`` by _write_gate_log — visibly, never silently (#370 iteration 2).
        shutil.rmtree(log_dir, ignore_errors=True)
        _write_logs(log_dir, logs)
    # Overlay the configured gate results onto the complete 5/5/1 matrix.
    return _assemble_matrix(configured, stub=False)


@contextlib.contextmanager
def _rows_on(cfg: Config, bundle: Path | None, tree: Path | None, *, build: bool,
             logs: list | None, confirm: bool,
             observe: Callable[[str], None] | None = None, **pin):
    """Hold the tree a Check's rows read and run them on it, the one way: a round's rows and
    the settled round's (#1040) run only through here, so neither drifts from the other.
    ``build``: :func:`worktree.for_gate` builds it (``pin``: a snapshot and a commit) under
    the lane lock, held until the rows are done, then an overflow tree is removed; one it
    cannot build raises ``WorktreeError``, nothing held. Otherwise ``tree`` is used as it is.
    Yields ``(tree, run)``: ``run(chk, cwd, base_pin=None)`` runs one row on it. ``logs``
    collects each row's evidence log for the caller to write once the rows are done, and
    ``observe`` is called after each of a row's commands (#909, :meth:`_Watch.observe`)."""
    with contextlib.ExitStack() as hold:
        ovf = None
        if build:
            tree, ovf = worktree.for_gate(bundle, cfg, hold=hold, **pin)

        def run(chk: dict, cwd: Path, base_pin: str | None = None) -> dict:
            return _run_one(chk, cfg=cfg, cwd=cwd, bundle=bundle, runner=cfg.gates_runner,
                            worktree_path=tree, default_timeout=cfg.gates_default_timeout_secs,
                            logs=logs, confirm=confirm, base_pin=base_pin, observe=observe)
        try:
            yield tree, run
        finally:
            if ovf is not None and tree is not None:
                worktree.overflow_remove(ovf, tree)


def _mismatch_row(exc: BaseException) -> dict:
    """The synthetic gating red for a tree that could not be made to match the patch (#296):
    no gate ran, so nothing may read green. Shared by the Check run and the run that settles
    a round (:func:`run_settled`, #1040)."""
    return _row("C4 Verification (worktree mismatch)", "fail",
                oracle="worktree reconstruction (base + patch.diff)",
                rule_id="worktree-mismatch", path_line=_reason(exc)[:160],
                gating=True, element="C4")


def _reason(exc: BaseException) -> str:
    """The first line of ``exc``'s message, or its type's name when it has none: the one read
    of an error into a row's evidence, so an empty message cannot raise there (#1040)."""
    return next((ln for ln in str(exc).splitlines() if ln.strip()), type(exc).__name__)


def _pending_row(chk: dict) -> dict:
    """A ``rounds = "settled"`` row this round did not run (#1040), built as the host-CI
    ``unverifiable`` row is, with the row's own rule id, gating, element and label."""
    return _row(f"{chk.get('tier', '?')} {chk.get('label', chk.get('id', ''))}", PENDING,
                oracle=chk.get("cmd", "") or chk.get("subcmd", ""), rule_id=chk.get("id", ""),
                path_line=PENDING_EVIDENCE, gating=bool(chk.get("gating", True)),
                element=chk.get("tier", ""))


def _snapshot_patch(d: Path) -> tuple[str, tuple] | None:
    """Copy ``d``'s ``patch.diff`` byte for byte to :data:`SETTLE_PATCH` — the patch a round
    that defers a row builds its tree from (#1040). Returns the copy's digest and the two
    files' :func:`_identity`, patch.diff's taken before it is read so that a write racing the
    copy shows; None when it cannot be copied, which defers nothing."""
    before, snapshot = _identity(d)[0], d / SETTLE_PATCH
    try:
        snapshot.write_bytes((d / "patch.diff").read_bytes())
        seen = (before, _identity(d)[1])
        digest = merged.patch_hash(d, SETTLE_PATCH)
        if digest is None:
            raise OSError("the copy cannot be read back")
    except OSError as exc:
        print(f"gates: {d.name}: could not snapshot patch.diff to {SETTLE_PATCH} ({exc}) — "
              "running every row this round", file=sys.stderr, flush=True)
        with contextlib.suppress(OSError):
            snapshot.unlink(missing_ok=True)
        return None
    return digest, seen


def _identity(d: Path) -> tuple:
    """What any write to ``d``'s ``patch.diff`` or :data:`SETTLE_PATCH` changes, one that puts
    the same bytes back included (#1040): each file's inode, size and timestamps. A write
    moves the ctime, and nothing can set that back. None for a file that is not there."""
    out: list[tuple | None] = []
    for name in ("patch.diff", SETTLE_PATCH):
        try:
            st = (d / name).stat()
        except OSError:
            out.append(None)
        else:
            out.append((st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    return tuple(out)


def _attests(d: Path, seen: tuple, digest: object) -> bool:
    """Did every row that ran since ``seen`` (:func:`_identity`) read the bytes ``digest``
    names (#1040)? Only if neither file was written meanwhile — the bytes at either end
    would miss an edit put back before the last row ended — and patch.diff is those bytes."""
    return _identity(d) == seen and merged._is_this_patch(d, digest)


# ----------------------------------------------------------------------------
# The gate run under the provenance rule (#909; the sizer is held to it the same way, #918,
# `leaves.py:2615-2634`). A bundle file counts as evidence only if the beat that owns it wrote
# it (`state.EVIDENCE_OWNERS`), and every gate command runs with `$PDCA_BUNDLE` as the
# driver's own user — the test the patch ships among them. So the driver records only what it
# captured from this run's commands, and only once nothing else is shown to have changed an
# owned bundle entry while they ran:
#
# * a fresh run never starts beside a Check or sign-off file it cannot have written
#   (:func:`_refuse_leftovers`): a run that died before its clean-up leaves one;
# * just before the first row's command — after the driver's own pre-row writes — the bundle
#   is surveyed and held (:meth:`_Watch.arm`): each owned top-level entry and every path under
#   it, and each input a row reads, by ``lstat`` identity (:func:`_node`; a write that puts the
#   same bytes back still moves the ctime); the inputs (:func:`_gate_inputs`) whole and
#   uncapped by their own paths, every other owned entry by Do's capped hold
#   (`do_safety._take_hold`, labelled "gate run");
# * after each row command and each confirm-once attempt the survey is taken again
#   (:meth:`_Watch.observe`), so a short-lived plant shows too; the first difference stops the
#   run, and no further row runs;
# * such a run is cleaned up as a sizer pass is (`leaves._after_sizer`): what was planted is
#   taken out, what changed or went is put back, ONE line names all of it, and
#   :class:`GateRunRefused` is raised — no log, no record. A bundle the command shut is opened
#   to its owner for the clean-up and its mode set back (`leaves._opened_to_owner`); one moved
#   or swapped away is cleaned through nothing. A run that raises otherwise (a Ctrl-C, a row
#   that raises) is cleaned up the same way before its exception goes on;
# * from the first row's command until that comparison is over, a record on disk says it is owed
#   (:mod:`unfinished`, #1294), so a driver killed in between leaves the bundle held if a row
#   changed it. It goes once the bundle reads as recorded again, and stays when it does not;
# * only then does the driver write ``gate-logs/`` (:func:`_write_logs`) and the record.
#
# An unowned name (`bases.txt`, a gate's scratch file) is no state and is left alone, bar a
# test path the brief names, which is Do's wherever it lies (`do_safety._do_owned_names`).
# ----------------------------------------------------------------------------
class GateRunRefused(RuntimeError):
    """A gate run recorded nothing (#909): at launch, beside later-beat evidence it cannot have
    written (:func:`_refuse_leftovers`); before its first row, over a bundle it cannot list,
    write or read; or once a row command planted, changed or removed an owned bundle entry
    (:class:`_Watch`). The one line naming the entries is printed first and kept as
    ``output``; the message names no path, so no caller (``flow._isolate``) prints them a
    second time. Shaped like ``do_safety.DoRefused``."""

    def __init__(self, line: str) -> None:
        super().__init__("gate run refused — the reason is the 'gate run refused' line "
                         "printed above")
        self.output = line


def _refusal(d: Path, reason: str) -> GateRunRefused:
    """Print the one line saying why the gate run of bundle ``d`` records nothing (#909), and
    return the error to raise."""
    line = f"gates: {d.name} — gate run refused: {reason}"
    print(line, file=sys.stderr, flush=True)
    return GateRunRefused(line)


def _refuse_held(d: Path, stop: str) -> None:
    """Refuse the gate run for ``stop``, what :mod:`unfinished` says of an unfinished run on
    bundle ``d`` (#1294); nothing when it says nothing."""
    if stop:
        raise _refusal(d, stop)


def _state_of(d: Path) -> str:
    """The state bundle ``d`` reads, for a line that must still be printed."""
    try:
        return state.state(d)
    except Exception:  # noqa: BLE001 — the line must still be printed
        return "unreadable"


#: What a fresh gate run may start beside (#909): the files the driver itself writes before
#: the rows — the settled round's snapshot and marker (#1040), the dependency verdict
#: `dependency_halt.record` writes just before the Check (`driver.py:85-87`) — and the two a
#: clean run rewrites whole (`gate-logs/`, `check-gates.md`). By their exact names: another
#: spelling is not the file the driver writes. A `state.SURVIVES_ITERATE` file is never among
#: what `state.later_beat_evidence` returns.
_LEFTOVERS_KEPT = frozenset({SETTLE_PATCH, SETTLE_MARKER, state.DEPENDENCY_ADJUDICATION,
                             GATE_LOGS_DIR, "check-gates.md"})


def _refuse_leftovers(d: Path) -> None:
    """Refuse a fresh gate run — one with no ``check-gates.json`` to re-run over — in a bundle
    that already holds a Check or sign-off file this run cannot have written (#909): what
    :func:`state.later_beat_evidence` names, bar :data:`_LEFTOVERS_KEPT` and the records a fresh
    Check drops before its rows (:func:`_start_afresh`, #982). A run that died
    before its clean-up leaves such a plant, and one clean run would make it the bundle's
    state: an accepted ``SUMMARY.md`` beside a new record reads COMPLETE. No row is run and
    nothing is written or removed: what is there is the human's to inspect. Raises
    :class:`GateRunRefused`; a bundle that cannot be listed is refused too."""
    if os.path.exists(d / GATES_JSON):   # as `state.state` reads it: a re-run over a record
        return
    try:
        dropped = {p.name for p in state.unconfined_records(d)}
        left = [n for n in state.later_beat_evidence(d) if n not in _LEFTOVERS_KEPT | dropped]
    except OSError as exc:
        raise _refusal(d, f"cannot list the bundle ({json.dumps(str(exc))}), so it cannot be "
                          "shown to hold no Check or sign-off file this run could not have "
                          "written; no row was run and nothing was written or removed. Make it "
                          "listable, then re-run.") from None
    if left:
        raise _refusal(d, f"the bundle holds {json.dumps(left)}, which only Check or sign-off "
                          f"writes, but no {GATES_JSON}, so no gate run of this Check wrote "
                          "them — a run that died before its clean-up, or a hand, did — and "
                          "one clean run would make them the bundle's state. No row was run "
                          "and nothing was written or removed; the bundle reads "
                          f"{_state_of(d)}. Inspect each of them, remove it from "
                          f"{json.dumps(str(d))} by hand, then re-run.")


def drop_unconfined_records(d: Path) -> dict[str, str]:
    """Remove what an EARLIER Check of bundle ``d`` recorded of the leaves it ran unconfined
    (:func:`state.unconfined_records`, #982): §6 would show it as this one's. Returns each that
    would not go, by name, with why; the rest are gone. Raises ``OSError`` when the bundle
    cannot be listed."""
    stuck = {}
    for record in state.unconfined_records(d):
        try:
            record.unlink(missing_ok=True)
        except OSError as exc:
            stuck[record.name] = exc.strerror or type(exc).__name__
    return stuck


def _start_afresh(d: Path) -> None:
    """:func:`drop_unconfined_records` as a Check of bundle ``d`` starts, before anything of its
    own is there. One that stays stops no row: ``leaves.run_check_leaves`` does not run its leaf."""
    for name, why in drop_unconfined_records(d).items():
        print(f"gates: {d.name} — could not remove {name}, which an earlier Check left of a "
              f"leaf that ran unconfined ({why}); §6 will show it", file=sys.stderr, flush=True)


def _gate_inputs(d: Path) -> list[str]:
    """The bundle paths a gate row reads as its input (#909), each put back by its own path
    whatever its size: ``brief.md``, the rubric snapshot the reviewer reads right after the
    gates, the settled round's snapshot (#1040), and Do's paths — ``build-notes.md``, each test
    path the brief names, top-level or nested under any entry, owned or not, and
    ``patch.diff`` (`do_safety._do_owned_names`, read before the first row). Raises ``OSError``
    or ``ValueError`` when the brief cannot be read for its test paths."""
    try:
        owned = do_safety._do_owned_names(d)
    except FileNotFoundError:
        owned = ["build-notes.md", "patch.diff"]   # no brief: it names no test path
    return list(dict.fromkeys(["brief.md", rubric.SNAPSHOT, SETTLE_PATCH, *owned]))


def _owned_names(d: Path) -> list[str]:
    """Each top-level entry of bundle ``d`` some beat owns (#909) — the driver's and Check's
    own included, as none is written while the rows run. Raises ``OSError`` when the bundle
    cannot be listed."""
    return sorted(n for n in os.listdir(d) if state.evidence_owners(n))


def _writable(d: Path) -> bool:
    """Whether the driver may add, rename and remove entries in bundle ``d`` itself."""
    return os.access(d, os.W_OK | os.X_OK)


def _root_node(d: Path) -> tuple:
    """Bundle ``d`` itself, for the survey (#909): what stands at its path (``lstat``) and what
    that leads to (``stat``), each by device and inode — a bundle moved away, or swapped for a
    link or another directory, is no longer the one the run started in — and whether the
    driver may still write to it."""
    try:
        lst, st = os.lstat(d), os.stat(d)
    except OSError:
        return ("?",)
    return (stat.S_IFMT(lst.st_mode), lst.st_dev, lst.st_ino, st.st_dev, st.st_ino,
            _writable(d))


def _node(p: Path) -> tuple | None:
    """What one bundle path IS for the gate run's survey (#909), read with ``lstat``, so no
    link is followed, nothing is opened and no read a row does changes it: its type and
    permission bits and, for anything but a directory, its device, inode, size, mtime and
    ctime — a write that puts the same bytes back moves the ctime, and nothing sets that back
    (:func:`_identity`). A directory's times move with each entry added in it, unowned ones
    too, so they are left out: what is added or replaced in it shows as a path of its own.
    None when nothing is there, nor can be under something that is no directory; ``("?",)``
    when that cannot be seen (a lookup the host denied)."""
    try:
        st = os.lstat(p)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return ("?",)
    kind = stat.S_IFMT(st.st_mode)
    if kind == stat.S_IFDIR:
        return (kind, stat.S_IMODE(st.st_mode), st.st_dev, st.st_ino)
    return (kind, stat.S_IMODE(st.st_mode), st.st_dev, st.st_ino, st.st_size,
            st.st_mtime_ns, st.st_ctime_ns)


#: The survey key of a directory that could not be listed (a NUL is in no file name).
_UNLISTED = "/\0"


def _survey(d: Path, names: Iterable[str], inputs: Iterable[str]) -> dict[str, tuple | None]:
    """The gate run's view of bundle ``d`` (#909), with no file read: ``"."`` — the bundle
    itself (:func:`_root_node`) — each top-level entry of ``names`` and every path under it,
    and each path of ``inputs``, by :func:`_node`. Walked with a stack, never into a link. A
    directory in an entry that cannot be listed adds ``<its path>/\\0`` (:data:`_UNLISTED`)."""
    out: dict[str, tuple | None] = {".": _root_node(d)}
    for name in names:
        todo = [name]
        while todo:
            rel = todo.pop()
            node = out[rel] = _node(d / rel)
            if node is not None and node[0] == stat.S_IFDIR:
                try:
                    todo += [f"{rel}/{n}" for n in os.listdir(d / rel)]
                except OSError:
                    out[rel + _UNLISTED] = ("?",)
    for rel in inputs:
        if rel not in out:
            out[rel] = _node(d / rel)
    return out


def _under(view: dict, name: str, skip: frozenset[str]) -> dict:
    """The part of a survey ``view`` at and under top-level entry ``name``, bar the paths
    below it in ``skip`` (the inputs, each put back by its own path)."""
    return {k: v for k, v in view.items()
            if k == name or (k.startswith(name + "/") and k not in skip)}


def _read_whole(p: Path) -> tuple[int, bytes]:
    """The permission bits and bytes of regular file ``p``, whatever its size, read from ONE
    open file that follows no link and does not block on a FIFO (#909). Raises ``OSError``
    when it cannot be read or is no regular file."""
    fd = os.open(p, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_BINARY", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"{p.name} is not a regular file")
        chunks: list[bytes] = []
        while chunk := os.read(fd, 1 << 20):
            chunks.append(chunk)
        return stat.S_IMODE(st.st_mode), b"".join(chunks)
    finally:
        os.close(fd)


def _open_tree(p: Path) -> None:
    """Give the owner every permission bit on each real directory in bundle entry ``p``
    (#909), as the bundle itself is opened to its owner: a non-empty directory a row left
    read-only could not otherwise be moved aside and deleted. Run only on an entry the
    clean-up takes out or replaces whole. Never into a link; never raises an ``Exception``."""
    todo = [p]
    while todo:
        q = todo.pop()
        try:
            st = os.lstat(q)
            if not stat.S_ISDIR(st.st_mode):
                continue
            if st.st_mode & stat.S_IRWXU != stat.S_IRWXU:
                os.chmod(q, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
            todo += [q / n for n in os.listdir(q)]
        except OSError:
            continue


def _parents_ready(d: Path, rel: str) -> bool:
    """Make each missing directory above bundle path ``rel``, one by one (#909). False when one
    there is no real directory — a link, a file — so nothing is put back through it, or one
    cannot be made. Never raises an ``Exception``."""
    cur = d
    for part in Path(rel).parts[:-1]:
        cur = cur / part
        try:
            if not stat.S_ISDIR(os.lstat(cur).st_mode):
                return False
        except FileNotFoundError:
            try:
                cur.mkdir()
            except OSError:
                return False
        except OSError:
            return False
    return True


class _Touched(Exception):
    """A row's command changed the bundle (#909): no further row runs. ``rule_id`` is the row
    after whose command the change was first seen (None: after the last one)."""

    def __init__(self, rule_id: str | None) -> None:
        super().__init__(rule_id or "")
        self.rule_id = rule_id


class _Cleaned(NamedTuple):
    """What the clean-up after a touched gate run found and did (#909)."""
    moved: bool = False            # the bundle is no longer the one the run started in
    sealed: bool = False           # it could not be written to once the rows had run
    unlisted: Exception | None = None   # why it could not be listed once the rows had run
    opened: bool = False           # the driver opened it to itself for the clean-up
    set_back: bool = True          # and set its mode back as the row left it
    unlisted_now: Exception | None = None  # it could not be listed for the clean-up either
    unseen: list[str] = []         # entries whose lookup is denied: neither shown nor undone
    removed: list[str] = []        # planted, taken out
    stuck: list[str] = []          # planted, could NOT be taken out
    restored: list[str] = []       # there at the first row, changed or went: put back
    lost: list[str] = []           # there at the first row, changed or went: NOT put back
    stranded: dict[str, str] = {}  # entry → where its put-back left the row's version
    stopped: BaseException | None = None  # an interrupt that landed inside a put-back

    @property
    def whole(self) -> bool:
        """Is every owned entry back as the first row found it, in a bundle the driver can list
        and write to — so a caller may go on over it?"""
        return not (self.moved or self.sealed or self.unlisted is not None or self.unseen
                    or self.stuck or self.lost or self.stranded or self.stopped is not None
                    or self.unlisted_now is not None)


class _Watch:
    """The gate run's watch over bundle ``d`` (#909): armed just before the first row's
    command (:meth:`arm`), it takes the survey again after each command (:meth:`observe`) and
    once the last row is done (:meth:`close`), and cleans up a run that differs
    (:meth:`refused`, :meth:`abort`). ``settled``: the run settles a round (#1040,
    :func:`run_settled`), which the line names."""

    def __init__(self, d: Path, *, settled: bool = False) -> None:
        self.d = d
        self.settled = settled
        self.armed = False
        self.names: list[str] = []      # the owned top-level entries at the first row
        self.inputs: list[str] = []     # what a row reads (:func:`_gate_inputs`)
        self.base: dict = {}            # the survey at the first row
        self.held: dict[str, tuple[int, bytes]] = {}   # each input there then, whole
        self.before: dict[str, tuple] = {}             # every other owned entry's fingerprint
        self.hold: do_safety._Hold | None = None       # their launch bytes, capped
        self.window: unfinished.Window | None = None   # on disk: this comparison is owed (#1294)
        self.state0 = ""

    def arm(self) -> None:
        """Survey and hold the bundle, right before the first row's command. Raises
        :class:`GateRunRefused` — no row runs — when the bundle cannot be listed or written to,
        or an owned entry or input in it read: a change a row made there could be neither seen
        nor undone; or when what it holds cannot be recorded on disk (:mod:`unfinished`), the
        last thing done here."""
        d = self.d
        how = "no row was run and nothing was recorded"
        try:
            names = _owned_names(d)
        except OSError as exc:
            raise _refusal(d, f"cannot list the bundle ({json.dumps(str(exc))}) before the "
                              f"first row, so a change a row made in it could not be seen; {how}. "
                              "Make it listable, then re-run.") from None
        if not _writable(d):
            raise _refusal(d, f"cannot write to the bundle {json.dumps(str(d))}, so nothing a "
                              f"row changed in it could be taken out or put back; {how}. Make "
                              "it writable, then re-run.")
        try:
            inputs = _gate_inputs(d)
        except (OSError, ValueError) as exc:
            raise _refusal(d, f"cannot read brief.md ({json.dumps(str(exc))}) for the test "
                              "path(s) it names, so a change a row made to them could be "
                              f"neither seen nor undone; {how}. Make it readable, then "
                              "re-run.") from None
        base = _survey(d, names, inputs)
        unreadable = [k.removesuffix(_UNLISTED) for k, v in base.items() if v == ("?",)]
        held: dict[str, tuple[int, bytes]] = {}
        for rel in inputs:
            node = base.get(rel)
            if node is not None and node[0] == stat.S_IFREG:
                try:
                    held[rel] = _read_whole(d / rel)
                except OSError:
                    unreadable.append(rel)
        before = {n: do_safety._fingerprint(d / n) for n in names if n not in held}
        # An input that is no regular file is held by nothing, but the record on disk tells what
        # it is, so that has to be read (#1294). Of a directory it tells only that it is one: the
        # survey sees no more of it either, and a row may write in it, as a test runner does.
        rest = {rel: unfinished.DIRECTORY if base[rel][0] == stat.S_IFDIR else
                do_safety._fingerprint(d / rel) for rel in inputs
                if rel not in held and rel not in before and base.get(rel) is not None}
        unreadable += do_safety._unreadable(before | rest, [])
        if unreadable:
            raise _refusal(d, f"cannot read {json.dumps(sorted(set(unreadable)))} in the "
                              "bundle, so a change a row made to it could be neither seen nor "
                              f"undone; {how}. Make it readable, then re-run.")
        try:
            # Only a race gets a DoRefused here: every entry it reads was read just above.
            hold = do_safety._take_hold(d, before, [], who="gate run")
            same = _survey(d, _owned_names(d), inputs) == base
        except (do_safety.DoRefused, OSError):
            same = False
        if not same:
            raise _refusal(d, "the bundle changed while the driver read it, before the first "
                              f"row, so what a row changed could not be told from it; {how}. "
                              "Re-run once nothing else writes to the bundle.")
        self.names, self.inputs, self.base = names, inputs, base
        self.held, self.before, self.hold = held, before, hold
        self.state0 = _state_of(d)
        absent = {rel: (("", "gone"),) for rel in inputs if base.get(rel) is None}
        whole = {rel: (("", "file", len(data), hashlib.sha256(data).hexdigest(), mode),)
                 for rel, (mode, data) in held.items()}
        try:
            self.window = unfinished.open_window(d, absent | rest | before | whole)
        except unfinished.Unrecorded as exc:
            raise _refusal(d, f"{how}: {exc}.") from None
        self.armed = True

    def _differs(self) -> bool:
        """Does the bundle differ from the survey the first row found?"""
        try:
            return _survey(self.d, _owned_names(self.d), self.inputs) != self.base
        except OSError:   # a bundle that can no longer be listed
            return True

    def observe(self, rule_id: str) -> None:
        """After a row's command: raise :class:`_Touched` once the bundle differs."""
        if self.armed and self._differs():
            raise _Touched(rule_id)

    def close(self) -> None:
        """The final comparison, once the last row is done and before the driver writes
        anything; the watch is over after it, and its record gone (#1294). Raises
        :class:`GateRunRefused` when that stays: it shows what the survey does not (a directory
        over a test path swapped for a link to a copy, or a change to what a link that stood in
        the bundle leads to), or it cannot be removed, and what the driver wrote next would later
        read as a row's."""
        if not self.armed:
            return
        if self._differs():
            raise _Touched(None)
        self.armed = False
        stays = self._judged()
        if stays:
            raise _refusal(self.d, "the rows are done, but the record that they ran stays, so "
                                   f"nothing was recorded.{stays}")

    def _judged(self, *, moved: bool = False) -> str:
        """The comparison is over: the record goes, or stays and holds the bundle when that is
        not as the first row found it (:meth:`unfinished.Window.close`), and when it was
        ``moved``. What the line is to say of that; the same each time it is asked."""
        return "" if self.window is None else self.window.close(keep=moved)

    def refused(self, rule_id: str | None) -> tuple[GateRunRefused, bool]:
        """Clean up a run a row touched, print the one line, and return the error to raise and
        whether everything is back (:attr:`_Cleaned.whole`) and the run's record gone. An
        interrupt that landed inside a put-back goes on once the line is out."""
        found = self._clean()
        exc = _refusal(self.d, self._line(found, rule_id, None))
        if found.stopped is not None:
            raise found.stopped
        return exc, found.whole and not self._judged()

    def abort(self, failed: BaseException) -> None:
        """A run that raised (``failed``: a Ctrl-C, a row that raised) is cleaned up the same
        way when the bundle differs, and the line printed; the caller raises ``failed`` on.
        Raises no ``Exception`` of its own."""
        if not self.armed:
            return
        try:
            if not self._differs():
                self.armed = False
                stays = self._judged()
                if stays:
                    _refusal(self.d, f"it was stopped ({type(failed).__name__}), and the record "
                                     f"that rows ran stays.{stays}")
                return
            found = self._clean()
            _refusal(self.d, self._line(found, None, failed))
        except Exception:  # noqa: BLE001 — what stopped the run is what goes on
            return
        if found.stopped is not None:
            raise found.stopped

    def _clean(self) -> _Cleaned:
        """Take out what was planted and put back what changed or went (#909), as
        ``leaves._after_sizer`` does: through nothing when the bundle was moved or swapped
        away, and in a bundle shut to its owner only once it is opened to itself and with its
        mode then set back. Never raises an ``Exception``."""
        self.armed = False
        d = self.d
        if _root_node(d)[:5] != self.base["."][:5]:
            self._judged(moved=True)
            return _Cleaned(moved=True)
        sealed = not _writable(d)
        unlisted: Exception | None = None
        try:
            os.listdir(d)
        except Exception as exc:  # noqa: BLE001 — whatever stops the listing is named
            unlisted = exc
        shut = sealed or unlisted is not None
        from . import leaves   # lazy: leaves imports gates
        try:
            with leaves._opened_to_owner(d) if shut else contextlib.nullcontext() as was:
                found = self._undo()
        finally:
            self._judged()   # as a later command finds the bundle, its mode set back
        opened = was is not None
        return found._replace(
            sealed=sealed, unlisted=unlisted, opened=opened,
            set_back=not opened or leaves._mode_of(d) == was,
            unlisted_now=found.unlisted_now if opened or not shut else
            (found.unlisted_now or unlisted))

    def _undo(self) -> _Cleaned:
        """The clean-up itself, in a bundle that is the one the run started in."""
        d, base, inputs = self.d, self.base, frozenset(self.inputs)
        unlisted_now: Exception | None = None
        try:
            names = _owned_names(d)
        except Exception as exc:  # noqa: BLE001 — look up by name what can be
            unlisted_now = exc
            literal = [n for n in state.EVIDENCE_OWNERS if not any(c in n for c in "*?[")]
            names = sorted(n for n in dict.fromkeys([*self.names, *literal])
                           if _node(d / n) is not None)
        now = _survey(d, names, self.inputs)
        # What cannot be looked up now is neither shown gone nor taken out or put back: a
        # top-level entry, or an input outside every owned entry. Anything below an owned
        # entry makes that entry differ, and the entry is put back whole.
        unseen = sorted(k for k, v in now.items() if v == ("?",) and k != "."
                        and ("/" not in k or (k in inputs
                                              and not state.evidence_owners(k.split("/")[0]))))
        planted = [n for n in names if n not in self.names and n not in unseen]
        planted += [rel for rel in self.inputs if base.get(rel) is None
                    and now.get(rel) not in (None, ("?",))
                    and rel.split("/")[0] not in planted]
        changed = [n for n in self.names if n not in self.held and n not in unseen
                   and _under(now, n, inputs) != _under(base, n, inputs)]
        for name in planted:
            _open_tree(d / name)
        removed, stuck = do_safety._scrub_planted(d, planted)
        hold = self.hold
        settle = [n for n in changed if n in hold.held and not do_safety._is_snapshot(n)]
        for name in settle:
            _open_tree(d / name)   # the rows' version is moved aside and deleted
        hold.settle(d, self.before, settle)
        restored, lost = list(hold.restored), list(hold.lost)
        lost += [n for n in changed if n not in settle]   # held by its fingerprint only
        stranded = dict(hold.stranded)
        stopped = hold.stopped
        # Each input whose identity moved is written back whole, whatever its bytes read now:
        # the same bytes under a second name (a hard link) are not the file Do left.
        for rel, (mode, data) in self.held.items():
            if now.get(rel) == base.get(rel) or rel in unseen:
                continue
            want = ("file", len(data), hashlib.sha256(data).hexdigest(), mode)
            aside: list[Path] = []
            back = False
            if stopped is None and _parents_ready(d, rel):
                _open_tree(d / rel)   # a directory a row left there is moved aside, deleted
                try:
                    back = (do_safety._put_back_file(d / rel, data, mode, aside)
                            and do_safety._content(d / rel, False) == want)
                except BaseException as exc:  # noqa: BLE001 — an interrupt: named, re-raised
                    stopped = exc
                    back = do_safety._content(d / rel, False) == want
            (restored if back else lost).append(rel)
            if aside and not back:
                stranded[rel] = aside[0].name
        return _Cleaned(unlisted_now=unlisted_now, unseen=unseen, removed=removed,
                        stuck=stuck, restored=sorted(set(restored)), lost=sorted(set(lost)),
                        stranded=stranded, stopped=stopped)

    def _line(self, found: _Cleaned, rule_id: str | None,
              failed: BaseException | None) -> str:
        """The ONE line naming what the rows left in the bundle and what became of it (#909),
        as ``leaves._after_sizer`` words it for a sizer pass: every name through
        ``json.dumps``, so no name can split it; the state read, not assumed; the next step
        the true one."""
        d = self.d
        now = _state_of(d)
        said: list[str] = []
        if found.moved:
            said.append(f"the bundle at {json.dumps(str(d))} is no longer the directory that "
                        "stood there when the first row started (moved away, or swapped for a "
                        "link or another directory), so nothing was taken out or put back "
                        "through that path")
        elif found.opened:
            denied = " or ".join(w for w, on in (("listed", found.unlisted is not None),
                                                  ("written to", found.sealed)) if on)
            why = (f" ({json.dumps(repr(found.unlisted))})" if found.unlisted is not None
                   else "")
            back = ("then set its mode back as the rows left it" if found.set_back else
                    "and its mode could NOT be shown set back as the rows left it")
            said.append(f"the bundle itself, which the driver could list and write to when "
                        f"the first row started, could not be {denied} after the rows{why}, so "
                        "the driver opened it to itself for the clean-up named here alone, "
                        f"{back}")
        elif found.sealed:
            said.append("the bundle itself, which the driver could write to when the first row "
                        "started, can no longer be written to")
        if found.unlisted_now is not None:
            said.append(f"the bundle could not be listed after the rows "
                        f"({json.dumps(repr(found.unlisted_now))}), so it cannot be shown to "
                        "hold nothing else a row added")
        if found.unseen:
            said.append(f"{json.dumps(found.unseen)} can no longer be looked up in the bundle, "
                        "so whether a row changed it cannot be seen, and it was neither put "
                        "back nor taken out")
        if found.removed:
            said.append(f"{json.dumps(found.removed)}, written into the bundle while the rows "
                        "ran, was taken out again")
        if found.stuck:
            said.append(f"{json.dumps(found.stuck)}, written into the bundle while the rows "
                        "ran, could NOT be taken out")
        if found.restored:
            said.append(f"{json.dumps(found.restored)}, there when the first row started, "
                        "changed or went while the rows ran and was put back as it was then")
        if found.lost:
            said.append(f"{json.dumps(found.lost)}, there when the first row started, changed "
                        "or went while the rows ran and could NOT be put back: put those right "
                        "by hand now" + ("" if now == state.HELD else
                                         " — the next Check gates them as they are"))
        for name, aside in found.stranded.items():
            said.append(f"to put {json.dumps(name)} back, the rows' version of it was moved to "
                        f"{json.dumps(aside)} in the bundle and could not be moved back: it is "
                        f"there now, so move it back to {json.dumps(name)} by hand")
        if not said:
            said.append("what changed was gone again before the driver could name it")
        if failed is not None:
            how = (f"the gate run was stopped ({type(failed).__name__})"
                   if not isinstance(failed, Exception)
                   else f"the gate run failed ({json.dumps(f'{type(failed).__name__}: {failed}')})")
            head = f"{how} after its rows had changed owned bundle entries"
        elif rule_id is None:
            head = "the rows changed owned bundle entries, seen once the last row was done"
        else:
            head = (f"a gate command changed owned bundle entries, seen once row "
                    f"{json.dumps(rule_id)} had run, so no row after it was run")
        if self.settled:
            kept = (f"the settled round's results are discarded and nothing was spliced into "
                    f"{GATES_JSON}: its rows stay {PENDING}, so accept stays refused")
        else:
            kept = (f"no verdict was recorded — {GATES_JSON}, check-gates.md and "
                    f"{GATE_LOGS_DIR}/ were not written by this run")
        distrust = ""
        if not found.whole or now != self.state0:
            distrust = (" Do NOT trust that state or this bundle until every entry named here "
                        "is put right by hand.")
        iid = d.name.removeprefix("issue_")
        again = f"`pdca run {iid}`" + ("" if self.settled else f" (or `pdca gates {iid}`)")
        if found.moved:
            rerun = (f" Look in {json.dumps(str(d))} by hand before anything else runs on it; "
                     "a fresh Check refuses to start beside a Check or sign-off file left "
                     "there.")
        elif found.sealed or found.unlisted is not None or found.unlisted_now is not None:
            rerun = f" Once the bundle can be listed and written to again, re-run {again}."
        else:
            rerun = (" A re-run runs the rows again under the same rule, and is refused again "
                     "while a row writes an owned bundle entry: fix the row, or the test it "
                     "runs, so it writes outside the bundle or under a name no beat owns, then "
                     f"re-run {again}.")
        return (f"{head}: {'; '.join(said)}. None of it is evidence: {kept}, and the bundle "
                f"reads {now}.{distrust}{rerun}{self._judged()}")


def _write_logs(log_dir: Path, logs: list, *, shown: str = GATE_LOGS_DIR) -> None:
    """Write each row's evidence log (#370) — only once its rows are done and nothing else is
    shown to have changed the bundle (#909) — and give the row its ``duration_secs`` and then
    ``log`` or ``log_error`` key, as each row has always had them. A log that could not be
    written is named on stderr, never silently (#370 iteration 2). ``shown`` is how a reader
    reaches ``log_dir``: Check's bundle-relative name, or a re-gate's absolute path (#1251)."""
    for row, label, kw in logs:
        rel, log_error = _write_gate_log(log_dir, shown=shown, **kw)
        row["duration_secs"] = kw["duration"]  # additive keys — existing consumers unchanged
        if log_error is None:
            row["log"] = rel                   # under ``shown``
        else:
            row["log_error"] = log_error
            print(f"  ! gate {label}: evidence log {shown}/ not written — "
                  f"{log_error}", file=sys.stderr, flush=True)


def runner_shown(runner: object) -> str:
    """``[gates] runner`` as a message names it: as configured, or that it is unset (#1293)."""
    if runner is None or (isinstance(runner, str) and not runner.strip()):
        return "unset"
    return f"'{runner}'" if isinstance(runner, str) else repr(runner)


#: One piece of a shell word: plain characters, one escaped by ``\``, or a quoted run.
_WORD_PIECE = re.compile(
    r"""([^ \t\n|&;()<>'"\\]+)|\\(.)|'([^']*)'|"((?:[^"\\]|\\.)*)\"""", re.DOTALL)


def _first_word(text: str) -> tuple[str, str]:
    """``(word, rest)``: the first word of ``text`` as ``/bin/sh`` delimits and unquotes it, but
    with nothing expanded, and what follows, as written. ``shlex.split`` is not that: to it an
    operator does not end a word, so ``/x.sh>log`` would be a file of that name (#1293)."""
    word, at = "", re.match(r"(?:[ \t\n]|\\\n)*", text).end()
    while piece := _WORD_PIECE.match(text, at):
        plain, escaped, single, double = piece.groups(default="")
        # An escaped newline is a line continuation: it stands for nothing.
        word += plain + escaped.strip("\n") + single + re.sub(
            r'\\([$`"\\\n])', lambda m: m[1].strip("\n"), double)
        at = piece.end()
    return word, text[at:]


def _runner_cmd(runner: object, root: Path) -> tuple[str, str]:
    """``(runner, error)``: the runner as the shell is to start it, or why it cannot be (#1293).

    A first word with a ``/`` is one file: a relative one is looked up from ``root``, the
    instance root, whatever directory the row runs in and wherever this process does, so one
    value names one script in every gate path. It must exist, be a file and be executable; that
    is the whole rule, the content is not looked at. A bare name is looked up on PATH. All that
    follows the first word is the shell's, as configured. Fail closed: a first word that is no
    command to the shell, or resolves to no executable file, is an error, and nothing is run
    in its place."""
    shown = runner_shown(runner)
    if shown == "unset":
        return "", "check declares 'subcmd' but [gates] runner is unset"
    if not isinstance(runner, str):
        return "", f"[gates] runner {shown} is not a string"
    try:
        shlex.split(runner)         # only to refuse an unbalanced quote, wherever it is
    except ValueError as exc:
        return "", f"[gates] runner {shown} cannot be read: {exc}"
    # Unquoted, a comment and a variable assignment are no command to the shell, also when a
    # file has that very path (`#/x.sh`, `A=/x.sh`): it would run nothing, or the next word.
    no_command = re.match(r"(#)|[A-Za-z_][A-Za-z0-9_]*=",
                          runner.replace("\\\n", "").lstrip(" \t\n"))
    if no_command:
        return "", (f"[gates] runner {shown} starts with a "
                    f"{'comment' if no_command[1] else 'variable assignment'}, which names no "
                    "program to the shell")
    first, rest = _first_word(runner)
    if "/" not in first:
        # A clear error beats a cryptic shell failure when the host runner isn't installed.
        if shutil.which(first) is None:
            return "", (f"delegated runner '{first or runner}' not found on PATH — install it "
                        "or fix [gates].runner")
        return runner, ""
    # Joined as text, which leaves an absolute one as spelled: its script sees that in `$0`. A
    # `Path` would drop a `/./`, and a last `/`, which asks for a directory. Only the `./` a
    # relative one starts with goes, to keep it out of the messages.
    at = os.path.join(Path(root).absolute(), re.sub(r"^(\./+)+", "", first))
    why = ("not found" if not os.path.exists(at) else "not a file" if not os.path.isfile(at)
           else "" if os.access(at, os.X_OK) else "not executable")
    if why:
        notes = [] if os.path.isabs(first) else ["a relative runner is looked up from the "
                                                 "instance root"]
        if re.search(r"^~|[$`*?[]", first):
            notes.append("`~`, variables and wildcards are not expanded")
        return "", (f"[gates] runner {shown} is {why}: {at}"
                    + (f" ({'; '.join(notes)})" if notes else ""))
    # Only the first word is replaced, by the very path that was checked.
    return shlex.quote(at) + rest, ""


def _delegated_cmd(chk: dict, runner: object, root: Path) -> tuple[str, str, str]:
    """Resolve a check's command. A check may declare a bare ``subcmd`` (issue #67)
    delegated to the host's single-sourced ``[gates] runner`` (e.g. ``cargo xtask``),
    so PDCA orchestrates the host runner without re-declaring the gate; or a full ``cmd``
    (which may itself be ``cargo xtask ci`` — wholesale delegation). Returns
    ``(cmd, shown, error)``: the command to run; the one to record, which is as configured, so
    that a record names no path of this machine; and, when non-empty, a misconfiguration of the
    runner to surface as a fail row (:func:`_runner_cmd`, looked up from ``root``), with
    nothing to run."""
    subcmd = chk.get("subcmd", "")
    if not subcmd:
        return chk.get("cmd", ""), chk.get("cmd", ""), ""
    usable = isinstance(runner, str) and runner.strip()
    shown = f"{runner} {subcmd}" if usable else subcmd
    start, error = _runner_cmd(runner, root)
    return "" if error else f"{start} {subcmd}", shown, error


def runner_misconfigured(rows: Iterable[Mapping[str, object]]) -> str:
    """The runner as configured (:func:`runner_shown`) when each of ``rows``, at least one, is
    a configuration error of ``[gates] runner`` (#1293); else ""."""
    named = [str(r.get("runner_error") or "") for r in rows]
    return named[0] if named and all(named) else ""


def _gate_timeout(chk: dict, default: int | None) -> int | None:
    """The wall-clock bound (seconds) for one ``[[gates.checks]]`` row (issue #368).

    The row's own ``timeout_secs`` wins; else the ``[gates] default_timeout_secs``
    fallback; else ``None`` (unbounded — today's behaviour, unchanged). ``0`` or a
    negative value means "explicitly unbounded", so one long row can opt out of a
    configured default. A non-numeric value is treated as unconfigured rather than
    crashing the gate run.
    """
    raw = chk.get("timeout_secs", default)
    try:
        secs = int(raw)
    except (TypeError, ValueError):
        return None
    return secs if secs > 0 else None


def _verifies_base(chk: dict) -> bool:
    """True iff ``chk`` is **the per-fix verifier** — the one row the base ladder
    (``PDCA_BASE`` / ``PDCA_VERIFY_BASE`` / ``PDCA_BRIEF_BASE``, :func:`_run_one` below)
    is exported to (issue #474).

    Declared explicitly, either direction, via ``verifies_base`` on the ``[[gates.checks]]``
    row — the same shape :func:`_deferrable`'s ``at_publish`` already uses for a row-level
    override. Undeclared, it defaults to ``tier == "C4"``: not scope, because scope alone
    does not separate the verifier from an ordinary bundle-scoped row (a repo's own T3
    row can be bundle-scoped too), and tier because ``"C4"`` is already, by convention,
    reserved for exactly this row — the skeleton's own comment names it "the per-fix
    CORRECTNESS gate" (``template/pdca.toml.jinja:908-917``) and every shipped example row
    (there and in ``tests/test_verify_base.py``'s ``_ECHO_BASES``) tags it ``tier = "C4"``.

    **Compatibility rule (issue #474):** an instance whose C4 row predates this change
    carries no ``verifies_base`` key at all, so it falls through to the ``tier == "C4"``
    default and keeps receiving the base with NO config edit — the tier it already
    declares is the declaration. Only a row that is NEITHER tagged ``tier = "C4"`` NOR
    explicitly opted in with ``verifies_base = true`` loses the export; a row that used to
    (wrongly) receive it only because it happened to be bundle-scoped never had a
    contractual claim to it in the first place.
    """
    return bool(chk.get("verifies_base", chk.get("tier") == "C4"))


def _base_ladder(cfg: Config, bundle: Path) -> tuple[str, str]:
    """``(variable, ref)``: the one base export the per-fix verifier gets — the ladder
    :func:`_run_one` documents, resolved in its order. Read there and by the settled round's
    pin (#1040), so the commit a round pins is the one this ref names."""
    onto = brief.onto_branch(bundle / "brief.md")
    if onto is not None:
        return "PDCA_BASE", f"{onto[0]}/{onto[1]}"
    from . import publish  # lazy: publish imports leaves→gates; avoid an import cycle
    # The stack base publish applies (#927): none under `[driver].wave_mode = "none"`,
    # where publish commits onto the brief's base, so the gate is told that (rung 3).
    stack_base = publish.applied_stack_base(cfg, bundle).branch()
    if stack_base:
        return "PDCA_VERIFY_BASE", f"origin/{stack_base}"
    base = brief.base_branch(bundle / "brief.md", cfg.default_branch)
    return "PDCA_BRIEF_BASE", f"{cfg.base_remote}/{base}"


def _run_one(chk: dict, *, cfg: Config, cwd: Path, bundle: Path | None, runner: object = "",
             worktree_path: Path | None = None,
             default_timeout: int | None = None,
             logs: list | None = None, confirm: bool = False,
             base_pin: str | None = None,
             observe: Callable[[str], None] | None = None) -> dict:
    # ``cfg`` is required (issue #387): the bundle-scoped base export resolves the brief's
    # own base as `<cfg.base_remote>/<branch or cfg.default_branch>` — the same ref publish
    # commits against — so it cannot be derived from the check row alone.
    # ``observe`` (issue #909) is called with the row's id after each of its commands — the
    # first run and a confirm-once re-run alike — and raises to stop the gate run once the
    # bundle differs (:meth:`_Watch.observe`); ``logs`` gets the row's evidence log to write
    # once every row is done (:func:`_write_logs`).
    cmd, shown_cmd, cmd_error = _delegated_cmd(chk, runner, cfg.root)
    gating = bool(chk.get("gating", True))
    label = f"{chk.get('id', '')}: {chk.get('label', '')}".strip(": ")
    if cmd_error:
        # Misconfigured delegation — surface as a failing row with a fix hint, never crash.
        # Its evidence is one line but not cut: it names the path looked up. ``runner_error``
        # (#1293) tells it from a finding about the code (:func:`runner_misconfigured`).
        print(f"  · gate {label}: {cmd_error}", file=sys.stderr, flush=True)
        row = _row(
            f"{chk.get('tier', '?')} {chk.get('label', chk.get('id', ''))}",
            "fail", oracle=shown_cmd, rule_id=chk.get("id", ""),
            path_line=" ".join(cmd_error.splitlines()), gating=gating,
            element=chk.get("tier", ""),
        )
        row["runner_error"] = " ".join(runner_shown(runner).splitlines())
        return row
    env = {"PDCA_BUNDLE": str(bundle)} if bundle is not None else None
    # Worktree isolation (issue #94): the tree Do edited; a gate cmd targets $PDCA_WORKTREE.
    if worktree_path is not None:
        env = {**(env or {}), "PDCA_WORKTREE": str(worktree_path)}
    # The base a per-fix verifier must reset to before applying patch.diff. The governing
    # invariant (issue #54): the TEST base and the DEPLOY base must not diverge — the gate has
    # to establish red→green on the very branch publish will commit to. So these three exports
    # are MUTUALLY EXCLUSIVE, resolved in the same order publish resolves its own base:
    #
    #   1. `Onto branch` (#54) → PDCA_BASE. The brief names an existing PR's head; publish
    #      appends a commit to THAT branch (`publish.publish` takes the Onto path and returns
    #      before it ever reads the stack-base marker), so it is also the test base.
    #   2. else the wave's folded integration branch (#273) → PDCA_VERIFY_BASE. A wave>0
    #      bundle's Do worktree is cut off the run-scoped integration branch (prior waves'
    #      published PR branches, merged onto it and pushed to origin), and publish cuts its
    #      PR branch from the line commit it was built on (the PR targets the real base,
    #      #593). A verifier that instead reset to the brief's origin base would, for a
    #      dependent sharing a file with its prereq, either false-fail "patch does not apply
    #      — stale" or measure red→green against a tree LACKING the prereq.
    #   3. else the brief's own `Repo + branch target` base (#387) → PDCA_BRIEF_BASE, as
    #      `<base_remote>/<branch>` — the very ref publish checks the fix out against
    #      (`publish.publish`'s `checkout_base`: `f"{base_remote}/{base}"`), or
    #      `<base_remote>/<default>`
    #      when the brief names no target. This is the last rung of the ladder
    #      `engine/scripts/run-verify.sh` publishes to every instance, and it used to be the
    #      one the driver never supplied: a shell gate had to re-derive the ANCHORED parse
    #      (`brief._clean_ref`, got wrong and fixed twice in Python — #235, #262) from a
    #      comment, and the two implementations then disagreed on the very briefs that need
    #      the base most. Exported unconditionally at this rung so the gate reads a resolved
    #      ref rather than `brief.md`; a script composing `origin/$VAR` over it would double
    #      the remote, so the value is always fully qualified, like the other two.
    #
    # Exporting more than one would tell the gate to verify against the integration branch
    # while publish commits to the Onto branch — exactly the divergence #54 exists to prevent
    # (PR #282 review). Exactly one is set for every bundle-scoped gate invocation of the
    # per-fix VERIFIER row — and, since issue #474, of that row alone: a repo-scoped
    # whole-suite row, a docs-lint row, or ANY OTHER bundle-scoped row (scope does not
    # separate them — this project's own T3 row is bundle-scoped too) never asked to
    # reconstruct a base and must not observe one (see :func:`_verifies_base`).
    #
    # ``base_pin`` (issue #1040): in a round that defers a `rounds = "settled"` row, the
    # commit that ref resolved to when the round's tree was built, exported in the same
    # variable in place of the ref — in both of the round's passes, so the verifier resets to
    # one base however far the ref moves between them. A commit id is a valid reset target
    # for the shipped `run-verify.sh`. Unset (every other round), the symbolic ref, as before.
    if bundle is not None and _verifies_base(chk):
        var, ref = _base_ladder(cfg, bundle)
        env = {**(env or {}), var: base_pin or ref}
    # Under in-driver lane concurrency, expose the worker-slot id so a gate command can
    # scope its checkout / container name / port / scratch per lane (docs 09). Absent
    # (serial driver) → no PDCA_LANE, so gates run exactly as before.
    lane_id = lane.current()
    if lane_id is not None:
        env = {**(env or {}), "PDCA_LANE": str(lane_id)}
    watch = bundle or cwd
    bound = _gate_timeout(chk, default_timeout)
    # May this row declare itself `deferred` (issue #401)? Only if a later gate re-runs it,
    # so the deferred verdict is genuinely owed rather than waived — resolved here, where
    # both the row and the config are in hand (`_classify` sees neither).
    deferrable = _deferrable(chk, cfg)
    print(f"  · gate {label} (a Docker-backed gate can take minutes)…", file=sys.stderr, flush=True)
    attempts = [_attempt(cmd, cwd=cwd, env=env, label=label, bound=bound, watch=watch,
                         deferrable=deferrable)]
    if observe is not None:
        observe(chk.get("id") or label)
    if confirm and gating and attempts[0]["result"] == "fail" \
            and attempts[0]["rc"] is not None and _confirm_enabled(chk, cfg):
        # Confirm-once (issue #371): a gating row is ONE sample, and a single transient
        # red used to park the bundle as if the patch were broken. Re-run the same command
        # (same env / cwd / bound) exactly once and keep both samples. Only a red with a
        # real exit code is confirmed — a command that raised before producing one (or a
        # misconfigured delegation, returned above) is not a sample of the patch.
        print(f"  · gate {label} FAILED — confirming with one re-run (issue #371)…",
              file=sys.stderr, flush=True)
        attempts.append(_attempt(cmd, cwd=cwd, env=env, label=label, bound=bound,
                                 watch=watch, deferrable=deferrable))
        if observe is not None:
            observe(chk.get("id") or label)
    result, evidence, flaky = _combine_attempts(attempts)
    duration = round(sum(a["duration"] for a in attempts), 2)
    row = _row(
        f"{chk.get('tier', '?')} {chk.get('label', chk.get('id', ''))}",
        result, oracle=shown_cmd, rule_id=chk.get("id", ""),
        path_line=evidence[0][:120], gating=gating, element=chk.get("tier", ""),
    )
    if len(attempts) > 1:
        # Additive keys (issue #371): every sample's own classification, in order, and
        # `flaky` on a fail→pass — the record `size_signal._environment_attributed` and
        # `assemble._flaky_items` (→ SUMMARY §6, HUMAN) read.
        row["attempts"] = [_attempt_outcome(a) for a in attempts]
        if flaky:
            row["flaky"] = True
    if logs is not None:
        # Persist the FULL evidence (issue #370): the truncated path_line above stays the
        # summary, but the verdict's whole basis — including the partial capture of a
        # timed-out gate, and BOTH samples of a confirmed row (#371) — must be
        # reconstructable from bundle files alone. Kept here and written by the driver once
        # every row is done (#909, :func:`_write_logs`), so no later row's command can
        # overwrite it: a persistence failure must never break the gate run or alter the
        # verdict — but it must NOT be silent either (#370 iteration 2), so the row then
        # carries the reason as ``log_error`` and stderr says so.
        logs.append((row, label, {"chk": chk, "cmd": cmd, "cwd": cwd,
                                  "worktree_path": worktree_path, "duration": duration,
                                  "result": result, "timeout": bound, "attempts": attempts,
                                  "flaky": flaky}))
    return row


def _attempt(cmd: str, *, cwd: Path, env: dict | None, label: str, bound: int | None,
             watch: Path, deferrable: bool) -> dict:
    """Run a gate command ONCE and classify it — one sample of the row (issue #371).

    Returns ``{rc, output, result, evidence, started, duration}``. ``rc`` is ``None``
    when the command raised before producing an exit code."""
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    t0 = time.monotonic()
    rc: int | None = None
    output = ""
    try:
        # Output is captured for the evidence line; the heartbeat ticks meanwhile so
        # a long, silent gate (e.g. a Docker-backed test suite) doesn't look hung.
        # `bound` (issue #368) caps the wall-clock when configured: on expiry the
        # process group is killed and TIMEOUT_RC comes back instead of an exit code.
        rc, output, _ = progress.run_with_heartbeat(
            cmd, cwd=cwd, shell=True, env=_merged_env(env), capture=True, label=label,
            timeout=bound, status=lambda: progress.bundle_activity(watch),
        )
        if rc == progress.TIMEOUT_RC:
            # The oracle did not answer (#368): a timed-out gate is `unverifiable`
            # (the #46 outcome — routed to SUMMARY §6 NEEDS-HUMAN; a gating one rolls
            # `overall` up to `unverifiable`, #1060), never a pass/fail verdict the
            # command did not reach.
            result, evidence = "unverifiable", [f"gate exceeded its {bound}s timeout"]
        else:
            result, evidence = _classify(rc, output, deferrable=deferrable)
    except Exception as exc:  # command not found, etc. — a failing gate, surfaced
        result, evidence = "fail", [str(exc)]
        output = f"{exc}\n"  # the exception IS the run's whole output — log it (#370)
    return {"rc": rc, "output": output, "result": result, "evidence": evidence,
            "started": started, "duration": round(time.monotonic() - t0, 2)}


def _attempt_outcome(a: dict) -> str:
    """One sample's own classification for the row's ``attempts`` list (issue #371):
    the run's result, except a command that raised (no exit code) reads ``error``."""
    return "error" if a["rc"] is None else a["result"]


def _confirm_enabled(chk: dict, cfg: Config) -> bool:
    """Project switch AND row switch for confirm-once (issue #371).

    ``[gates] confirm_gating_fail`` (``cfg.gates_confirm_gating_fail``, default on) and the
    row's own ``confirm_fail`` (on a ``[[gates.checks]]`` or a ``[gates] host_ci`` entry,
    default on). Only an absent key or a literal ``true`` enables it: confirmation off is
    today's behaviour, so a malformed value fails toward it."""
    return cfg.gates_confirm_gating_fail is True and chk.get("confirm_fail", True) is True


def _combine_attempts(attempts: list[dict]) -> tuple[str, list[str], bool]:
    """The row's recorded ``(result, evidence, flaky)`` from its samples (issue #371).

    One sample: itself. Two (a confirmed ``fail``): fail→pass ⇒ ``pass`` + flaky, with the
    passing run's evidence; fail→fail ⇒ ``fail`` with the confirm run's evidence; fail→
    anything else (timeout / unverifiable / deferred / an exception) gave no clean answer,
    so the FIRST ``fail`` stands with the first run's evidence. Only a clean ``pass``
    turns the row green."""
    first = attempts[0]
    if len(attempts) == 1:
        return first["result"], first["evidence"], False
    second = attempts[1]
    outcome = _attempt_outcome(second)
    if outcome == "pass":
        return "pass", second["evidence"], True
    if outcome == "fail":
        return "fail", second["evidence"], False
    return "fail", first["evidence"], False


def _write_gate_log(log_dir: Path, chk: dict, *, cmd: str, cwd: Path,
                    worktree_path: Path | None, duration: float, result: str,
                    timeout: int | None, attempts: list[dict], flaky: bool = False,
                    shown: str = GATE_LOGS_DIR) -> tuple[str | None, str | None]:
    """Write ``<log_dir>/<rule_id>.log`` — a small header, then the combined
    stdout+stderr VERBATIM (issue #370). Returns ``(<shown>/<rule_id>.log, None)`` on
    success, or ``(None, reason)`` on a write failure: evidence persistence is
    best-effort and must never break the gate run (the verdict itself is already in the
    row) — but the failure is returned, not swallowed, so the caller surfaces it as the
    row's ``log_error`` (#370 iteration 2).

    ``attempts`` are the row's samples (:func:`_attempt`), first run first. One sample is
    the #370 format, unchanged. A confirmed row (issue #371) has two: the top-level header
    then carries the row's recorded (combined) ``# outcome:``, and each sample follows in
    its own block with its attempt number, ``# exit:``, ``# outcome:`` and verbatim
    output — one file, both runs, so the whole basis of a fail→pass (or fail→fail) is
    readable from the bundle."""
    name = f"{re.sub(r'[^A-Za-z0-9._-]', '_', chk.get('id', '')) or 'gate'}.log"
    header = [
        f"# gate: {chk.get('id', '')} — {chk.get('label', '')}",
        f"# cmd: {cmd}",
        f"# cwd: {cwd}",
        f"# PDCA_WORKTREE: {worktree_path if worktree_path is not None else '(none)'}",
        f"# start: {attempts[0]['started']}",
        f"# duration_secs: {duration}",
    ]
    if len(attempts) == 1:
        only = attempts[0]
        body = "\n".join(header + [
            f"# exit: {_exit_line(only['rc'], timeout)}",
            f"# outcome: {result}",
            "# ---- combined stdout+stderr (verbatim) ----",
            "",
        ]) + only["output"]
    else:
        body = "\n".join(header + [
            f"# outcome: {result}",
            f"# flaky: {'true' if flaky else 'false'}",
            f"# attempts: {', '.join(_attempt_outcome(a) for a in attempts)} "
            "(a failed gating row is re-run once, issue #371)",
            "",
        ])
        for n, a in enumerate(attempts, 1):
            out = a["output"]
            if out and not out.endswith("\n"):
                out += "\n"
            body += "\n".join([
                f"# ==== attempt {n} of {len(attempts)} ====",
                f"# start: {a['started']}",
                f"# duration_secs: {a['duration']}",
                f"# exit: {_exit_line(a['rc'], timeout)}",
                f"# outcome: {_attempt_outcome(a)}",
                "# ---- combined stdout+stderr (verbatim) ----",
                "",
            ]) + out
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / name).write_text(body, encoding="utf-8")
    except OSError as exc:
        return None, f"could not write {shown}/{name}: {exc}"
    return f"{shown}/{name}", None


def _exit_line(rc: int | None, timeout: int | None) -> str:
    """The ``# exit:`` value of a gate log for one run (issues #368 / #370)."""
    if rc == progress.TIMEOUT_RC:
        # (#368 × #370) the bound expired: attach what the gate DID say before the kill,
        # so a hung gate's log shows where it hung instead of nothing.
        return f"timeout — killed after its {timeout}s bound (partial output below)"
    if rc is None:
        return "exception — the command could not be run"
    return str(rc)


def _declarations(output: str, marker: str) -> list[str]:
    """Every line of ``output`` the gate **declared** with ``marker``, in order — the text
    after the marker (possibly empty).

    A **declaration** is a line whose first text is the marker (leading whitespace ignored)
    — how every documented emitter writes it: the shipped advisory check
    (``scripts/checks/test_exercises_production.py``) prints ``f"{UNVERIFIABLE} {reason}"``,
    and the gate wrappers ``echo`` the marker at the start of the line.

    A mid-line occurrence is NOT a declaration: it is text the gate merely **relayed** from
    something it ran (#428) — see :func:`_classify`. One notion of "the gate said this",
    shared by both markers (#402)."""
    out: list[str] = []
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith(marker):
            out.append(stripped[len(marker):].strip())
    return out


def _declared_unverifiable(output: str) -> str | None:
    """The gate's OWN ``unverifiable`` declaration in ``output`` — its reason — or ``None``.

    The FIRST declaration wins: the reason a gate gives for deferring is the one it gave
    when it stopped being able to verify, and later output cannot retract it."""
    declared = _declarations(output, UNVERIFIABLE_MARKER)
    return declared[0] if declared else None


def _declared_evidence(output: str) -> str | None:
    """The gate's OWN verdict summary in ``output`` — the row's evidence line — or ``None``.

    The LAST non-empty declaration wins (issue #402): a wrapper with several legs declares
    per leg, and its final word is the summary of the run as a whole — where the last
    *output* line is merely whatever flushed last, usually a child's. A bare
    ``PDCA-EVIDENCE:`` with no text is no summary and falls back with the undeclared case."""
    declared = [text for text in _declarations(output, EVIDENCE_MARKER) if text]
    return declared[-1] if declared else None


def _declared_deferred(output: str) -> str | None:
    """The gate's OWN ``deferred`` declaration in ``output`` — the reason its substantive
    audit is owed later — or ``None`` (issue #401).

    The FIRST declaration wins, as for :func:`_declared_unverifiable`: the reason a gate
    gives when it finds its subject absent is the one it gave at that moment."""
    declared = _declarations(output, DEFERRED_MARKER)
    return declared[0] if declared else None


def _deferrable(chk: dict, cfg: Config) -> bool:
    """True iff ``chk`` is **re-gated later**, so a ``deferred`` row has a later verdict to
    defer to (issue #401).

    Deferral is legitimate only where the substantive audit actually happens afterwards:
    the row must be one ``publish`` re-runs before it pushes anything
    (:func:`publish.publish_gates` — a bundle-scoped T4 row, or an explicit
    ``at_publish = true``). A row nothing re-gates owes its verdict to nobody, so its
    declaration is ignored and it keeps today's ``pass``/``fail``. This is the guard that
    keeps ``PDCA-DEFERRED:`` from becoming a way for any gate to opt out of scrutiny: a
    deferral is a *hand-off* to a named later gate, not a waiver.
    """
    from . import publish  # lazy: publish imports leaves→gates; avoid an import cycle
    return any(c is chk or c == chk for c in publish.publish_gates(cfg))


def _classify(rc: int, output: str, *, deferrable: bool = False) -> tuple[str, list[str]]:
    """Map a gate command's exit code + output to (result, evidence-lines).

    ``unverifiable`` (issue #46) lets a gate that did NOT fail defer to the human: it may
    exit 0 and still declare the marker. The text after the marker is the reason; otherwise
    the evidence is the gate's declared summary, and failing that the command's last output
    line (as for pass/fail).

    The evidence line obeys the same declaration rule as the verdict (#402): the row records
    what the gate declared with :data:`EVIDENCE_MARKER`, and only where it declared nothing
    does it fall back to ``output``'s last line. That fallback is what made a GREEN gate's
    frozen record read like a failure path: the capture is one merged stdout+stderr stream
    (``progress.run_with_heartbeat``), so a wrapper that shells out to a test suite files
    whatever that suite's children flushed last — a ``/tmp`` scratch path from a sandbox
    that no longer exists was recorded as a passing C4's whole evidence, which is neither
    the *basis* of the verdict nor *reconstructable* (the invariant :func:`_write_gate_log`
    exists to keep, #370). Declaring is the only way a gate can be sure what gets filed, so
    the marker is the convention gate authors write to (docs 04 §Gate result vocabulary);
    the undeclared fallback stays defined, and the full basis stays in ``row["log"]``.
    The evidence marker never changes the verdict — a declaring gate that exits non-zero
    still FAILS, with its declaration as the evidence.

    The marker is honoured only for an exit code that is not a failure — 0, or the dedicated
    ``UNVERIFIABLE_RC``. A gate that exits non-zero FAILED, whatever its output happens to
    contain, and saying otherwise masked real red (#329): the marker is a plain substring, so
    a suite where one check deferred and a *different* test failed carried both the marker and
    a non-zero exit, and the whole gate read ``unverifiable`` — which is not a gating failure,
    so ``_finalize`` reported ``overall = "pass"``. Per bundle that still stops for a human
    (``assemble._unverifiable_items`` → §6 → C6), but three consumers read ``overall`` with no
    §6 in the path: the between-waves integration re-gate (``flow``) would not stop and later
    waves would build on a red tip, ``revalidate`` would not count it as a PASS→FAIL
    regression, and ``cli`` would exit 0. A gate with no possible verdict has its own channel;
    it must use it rather than piggy-backing on a failure.

    The same reason narrows *whose* marker counts (#428, the exit-0 half of #329). The
    verdict is the GATE's to declare, so only a line the gate started with the marker is one
    (:func:`_declared_unverifiable`); an occurrence anywhere else on a line is text the gate
    **relayed** from what it ran — a child's log, an assertion diff, a source comment a test
    read back — and it used to convert the gate's real verdict. It is structural for any project
    whose tests exercise this machinery: a green C4 whose captured output quoted the
    documented contract line (``... Emit `PDCA-UNVERIFIABLE: <reason>` and exit 77 ...``) was
    recorded ``unverifiable``, so a real green stopped counting toward ``overall`` and a real
    red would equally have been laundered into "defer to the human".

    ``deferred`` (issue #401) is the same family with a different addressee: the gate RAN,
    found its subject absent BY DESIGN, and owes its substantive verdict to a later gate —
    a bundle-scoped T4 contribution row at Check time, whose ``pr-description.md`` publish
    has not drafted yet. Recording that non-event as ``pass`` asserted a green no reviewer
    could reproduce (the artifacts the row names are not among its inputs), so every cycle
    escalated the by-design condition to §6 NEEDS-HUMAN; recording it ``unverifiable``
    would route it to §6 too. It is honoured only on exit **0** — 77 is the ``unverifiable``
    channel and a non-zero exit is a failure whatever the gate printed (#329) —
    ``unverifiable`` wins when both are declared (the safer channel: it stops for a human),
    and only when ``deferrable`` says a later gate actually re-runs this row
    (:func:`_deferrable`)."""
    if rc in (0, UNVERIFIABLE_RC):
        reason = _declared_unverifiable(output)
        if reason is not None:
            return "unverifiable", [reason or "gate declared itself unverifiable"]
        if rc == 0 and deferrable:
            owed = _declared_deferred(output)
            if owed is not None:
                return "deferred", [owed or "substantive audit runs at publish"]
    evidence = _declared_evidence(output)
    if evidence is None:
        evidence = (output.strip().splitlines()[-1:] or [""])[0]
    if rc == UNVERIFIABLE_RC:
        return "unverifiable", [evidence or f"gate exited unverifiable (rc {UNVERIFIABLE_RC})"]
    return ("pass" if rc == 0 else "fail"), [evidence]


def _merged_env(extra: dict | None) -> dict | None:
    if extra is None:
        return None
    import os
    return {**os.environ, **extra}


# ----------------------------------------------------------------------------
def _finalize(rows: list[dict], *, name: str, write_to: Path | None,
              settle: dict | None = None) -> dict:
    # `overall` is the conjunction over the GATING rows of a three-valued verdict,
    # fail > unverifiable > pass (#1060). `unverifiable` (#46) is a verdict the gate did NOT
    # reach — neither a green nor a gating red — so it rolls up as its own value, never as
    # green: a reader of `overall` with no §6 in its path (the CLI's exit code, the flow's
    # between-waves re-gate) must see that no verdict was reached; the row is also routed to
    # §6 NEEDS-HUMAN. `deferred` (#401) owes its verdict to the later re-gate that re-runs
    # the row, so it does not count; nor do `none` rows or advisory rows. A gating `pending`
    # row (#1040) has not reached a verdict either, so it rolls up as `unverifiable` — no new
    # value for a reader of `overall` to learn — and never as a pass.
    gating = {r["result"] for r in rows if r["gating"]}
    overall = ("fail" if "fail" in gating
               else "unverifiable" if gating & {"unverifiable", PENDING}
               else "pass")
    result = {"issue_dir": name, "overall": overall, "rows": rows}
    if settle is not None:
        result[SETTLE_KEY] = settle   # the round's pin (#1040), kept for the accept guard
    if write_to is not None:
        # Each file is replaced in one step (temp sibling + os.replace, as
        # autoiterate._write_ledger does), JSON last: a write that dies part-way leaves the
        # previous record whole, never a torn one. The run that settles a round resumes from
        # it (#1040), and a torn record would strand the rows it still owes.
        for fname, text in (("check-gates.md", render_md(result)),
                            (GATES_JSON, json.dumps(result, indent=2) + "\n")):
            tmp = write_to / f".{fname}.{os.getpid()}.tmp"
            try:
                tmp.write_text(text, encoding="utf-8")
                with (evidence.writing(write_to, fname, text) if fname == GATES_JSON else
                      contextlib.nullcontext()):
                    os.replace(tmp, write_to / fname)
            except unfinished.Unsettled as exc:
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)
                raise _refusal(write_to, str(exc)) from exc
            except BaseException:
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)
                raise
    return result


def _row(check, result, oracle, rule_id="", path_line="", gating=False, element="") -> dict:
    return {
        "check": check, "result": result, "oracle": oracle,
        "rule_id": rule_id, "path_line": path_line, "gating": gating, "element": element,
    }


# ----------------------------------------------------------------------------
# The Check 5/5/1 — 5 correctness + 5 conformance + 1 validation. Every
# validation output enumerates all eleven so the matrix is always complete:
# configured gates fill their element (matched by tier); the rest show as input
# (C1/C3), judgment (C5/T5/validation — reviewer + human), or not-configured.
# (docs 04 §The 5/5/1 × tooling-shape matrix)
# ----------------------------------------------------------------------------
_FIVE_FIVE_ONE = [
    # (element, label, kind, default-oracle)   kind ∈ input | gate | judgment
    ("C1", "C1 Spec",                         "input",    "brief.md"),
    ("C2", "C2 Reproduction (red pre-fix)",   "gate",     "fixture + repro runner"),
    ("C3", "C3 Change",                       "input",    "patch.diff"),
    ("C4", "C4 Verification (red→green)",     "gate",     "shipped test + regression suite"),
    ("C5", "C5 Causal adequacy",              "judgment", "reviewer + human sign-off"),
    ("T1", "T1 Structure",                    "gate",     "structural validator"),
    ("T2", "T2 Shape",                        "gate",     "semgrep / AST scanner"),
    ("T3", "T3 Runtime",                      "gate",     "dependency resolution + clean-env suite"),
    ("T4", "T4 Contribution",                 "gate",     "commit-msg / branch-target / version-bump"),
    ("T5", "T5 Judgment",                     "judgment", "reviewer + human sign-off"),
    ("V",  "Validation — fitness-to-purpose", "judgment", "human at sign-off"),
]


def canonical_elements() -> list[tuple[str, str, str, str]]:
    """The 11 elements of the 5/5/1 matrix — ``(element, label, kind, oracle)`` in
    canonical order. Public so the Check reviewer leaf can mandate a verdict table
    that mirrors exactly the matrix the gates assemble (single source of truth)."""
    return list(_FIVE_FIVE_ONE)


def _assemble_matrix(configured: list[dict], *, stub: bool) -> list[dict]:
    """Overlay configured gate rows onto the complete 5/5/1, in canonical order.

    A 5/5/1 element with one or more configured gates (matched by tier) shows
    those gate rows; an uncovered *gate* element shows a stub-pass row (offline
    slice) or a 'no gate configured' row; input and judgment elements always show
    their non-gating placeholder.
    """
    by_elem: dict[str, list[dict]] = {}
    for r in configured:
        by_elem.setdefault(r.get("element", ""), []).append(r)

    rows: list[dict] = []
    for elem, label, kind, oracle in _FIVE_FIVE_ONE:
        if elem in by_elem:
            rows.extend(by_elem[elem])
        elif kind in ("input", "judgment"):
            rows.append(_row(label, "none", oracle, element=elem))
        elif stub:
            rows.append(_row(f"{label} (stub)", "pass", f"{oracle} (stub)",
                             rule_id=f"{elem}-stub", gating=True, element=elem))
        else:
            rows.append(_row(label, "none", "(no gate configured)", element=elem))
    return rows


def render_md(result: dict) -> str:
    """Render the validation output as the Check 5/5/1 — Correctness, Conformance,
    Validation — so every element of the matrix is visible (docs 04)."""
    lines = [
        f"# Check gates — {result['issue_dir']}",
        "",
        f"**Overall (gating): {result['overall']}**",
        "",
        "The Check 5/5/1: 5 correctness · 5 conformance · 1 validation.",
    ]

    def section(title: str, keep) -> None:
        rows = [r for r in result["rows"] if keep(r["check"])]
        if not rows:
            return
        lines.extend(["", f"## {title}", "",
                      "| Check | Result | Oracle | Rule | Evidence | Gating |",
                      "|---|---|---|---|---|---|"])
        for r in rows:
            # A `pending` row (#1040) did not run, by design — shown so, for the reviewer and
            # the human alike, rather than as a result a reader might take for a verdict.
            shown = ("NOT RUN — scheduled for the settled round (expected; not a finding)"
                     if r["result"] == PENDING else r["result"])
            lines.append(
                f"| {r['check']} | {shown} | {r['oracle']} | "
                f"{r['rule_id'] or '—'} | {r['path_line'] or '—'} | "
                f"{'yes' if r['gating'] else 'no'} |"
            )

    section("Correctness (5)", lambda c: c.startswith("C"))
    section("Conformance (5)", lambda c: c.startswith("T"))
    section("Validation (1)", lambda c: not (c.startswith("C") or c.startswith("T")))
    return "\n".join(lines) + "\n"
