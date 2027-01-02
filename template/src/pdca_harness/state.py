"""Bundle state derived from files present — no database (docs 03 §state machine).

The state of an issue *is* the set of files in its bundle directory. This module
is the single source of truth for "what state is issue N in"; the driver acts on
the answer. Keeping state in the filesystem is what makes the pipeline resumable
and inspectable (``ls`` answers the question).
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
from collections.abc import Iterable
from pathlib import Path

from . import brief, hold, signoff

# The ordered states a bundle moves through. The terminal/halted states
# (UNPLANNED, AWAITING_SIGNOFF, COMPLETE) are where the driver stops and a human
# acts; the rest the driver advances through unattended.
UNPLANNED = "UNPLANNED"  # no brief — human authors it (Plan)
PLANNED = "PLANNED"  # brief present, ready for Do
BUILT = "BUILT"  # patch present, ready for Check (gates + reviewer)
CHECKED = "CHECKED"  # gates + review present, ready to assemble SUMMARY
AWAITING_SIGNOFF = "AWAITING_SIGNOFF"  # SUMMARY assembled, §9 empty — STOP, human
ITERATE_DO = "ITERATE_DO"  # sign-off chose iterate-to-Do
ITERATE_PLAN = "ITERATE_PLAN"  # sign-off chose iterate-to-Plan
COMPLETE = "COMPLETE"  # sign-off accepted — bundle frozen
DISCONTINUED = "DISCONTINUED"  # sign-off chose discontinue — deliberately abandoned, no transition
RESOLVED = "RESOLVED"  # briefless tracker bundle; notes.json records a terminal tracker resolution
# Never read off the bundle's own files, which are no evidence then (`hold`): what a `pdca flow`
# run reads for a bundle it holds because a Do of that run named it, or the bundle root, as
# changed (#1127); and what every command reads for a bundle whose gate rows, builder, sizer or
# sign-off session were not judged, or left something in it that the driver did not undo, until a
# human puts that right (#1294 to #1296, `unfinished`). No command acts on it until then (#1297).
HELD = "HELD"

# States where the driver does nothing (human work, or done).
HALTED = {UNPLANNED, AWAITING_SIGNOFF, COMPLETE, DISCONTINUED, RESOLVED, HELD}

# Terminal-FINISHED states (issue #317): the cycle is over and the bundle's files are
# final — accepted (COMPLETE), deliberately abandoned (DISCONTINUED), or settled in the
# tracker outside a cycle (RESOLVED). Deliberately NOT the whole HALTED set: UNPLANNED
# and AWAITING_SIGNOFF are halted FOR a human — work is pending and the files still
# change. Defined here, in the one module that owns the state names, so a consumer
# (`record` selects on this) never re-enumerates states and drifts.
TERMINAL = frozenset({COMPLETE, DISCONTINUED, RESOLVED})

# Close-disposition fast path (issue #60): a bundle whose Plan concluded a close /
# no-fix outcome never builds a patch. Its close marker is the Do artifact — the
# symmetric stand-in for patch.diff — so the state machine reads it as "past Do".
CLOSE_MARKER = "close-disposition"

# Do-exit dependency adjudication record (issue #341): how the driver adjudicated a
# builder-declared unmet external dependency at BUILT (confirmed ⇒ the beat rerouted to
# the close fast path; refuted ⇒ full Check ran, the refutation lifted into §6). Named
# here, like CLOSE_MARKER, so `dependency_halt` and the archive list share one spelling.
DEPENDENCY_ADJUDICATION = "dependency-adjudication.json"

# The review remarks a merge-mode stop named (issue #838): `merge._remarks_block` writes it
# and `merge._merge_one` removes it when an attempt starts. Named here, like CLOSE_MARKER, so
# `merge` and the archive list share one spelling.
MERGE_REMARKS = "merge-remarks.json"

# The sign-off session's live carry-forward (issue #331): the FULL multi-line rationale
# the session wrote below its decision token, captured by the driver (flow) at the moment
# the decision is consumed — §9's "Iteration delta" flattens it to one line and the
# decision file itself is unlinked, so without this capture the only structured copy is
# destroyed before the iterate transition reads it. Consumed (merged into the brief's
# carry-forward block) by driver._carry_forward_into_brief, then archived with its
# attempt via DOWNSTREAM_OF_BRIEF below.
SESSION_CARRY = "session-carry-forward"

# An accept the flow refused at sign-off (#782, ``flow._same_wave_refused``): in a wave the
# fold runs after, the bundle's change would conflict with a bundle of its own wave already
# accepted, or the check of that could not complete. Records the §6 row the refusal put in,
# why and the step, and how many sign-off sessions the wave has offered the bundle since —
# so the wave offers it ONE more session, not one every pass (``flow._parked``). Set back to
# none, not deleted, as each run's wave starts. About THIS attempt's patch, so it is archived
# with it via DOWNSTREAM_OF_BRIEF below: a rebuilt attempt starts with no record.
SAME_WAVE_REFUSAL = "same-wave-refusal.json"

# A bundle whose sign-off chose iterate-plan while a refusal of the same-wave check (#782)
# still had its §6 row open: §9 records the iterate-plan, but the flow does not archive or
# re-plan it in that run, where it would be rebuilt beside the bundles it was refused for
# (``flow._apply_decision``). The next run that drives it archives the attempt (UNPLANNED),
# only then removes this marker, and re-plans it before it reads its brief for anything
# (``flow._unpark``); an archive that fails leaves the marker, so that run keeps it parked
# too. Deliberately NOT in DOWNSTREAM_OF_BRIEF: it must outlive the run that wrote it, and
# the archive must not take it.
SAME_WAVE_PARKED = "same-wave-replan-parked"

# The reviewer leaf's captured-error tail (#138): each failed attempt's record is written
# as that attempt happens (#540) and the record is SETTLED once the attempts are spent —
# which makes it, SETTLED, the discriminator (#369) between a reviewer that ran-and-failed
# and one that NEVER ran (an interrupted beat), since neither leaves a check-review.md.
# Named here (like CLOSE_MARKER) so the writer (``leaves``), the CHECKED-resume check
# (``driver``) and the §6 wording split (``assemble``) share one spelling. What a given
# log MEANS is :func:`leaf_ran_and_failed` below — never the path's existence.
REVIEW_ERROR_LOG = "check-review.error.log"

# The settlement marker (#540) — the ONE point of truth for what an ``*.error.log`` means,
# and what makes it safe for one to exist before its leaf has finished.
#
# ``leaves._invoke_leaf_resilient`` writes each failed attempt's record BEFORE the next
# attempt starts, so a run killed inside the retry loop still leaves a post-mortem (it used
# to write nothing until the loop ended, so a mid-retry death lost every attempt's account
# and a leaf observing the bundle during attempt 2 found nothing about attempt 1). The
# file's mere PRESENCE therefore cannot carry the old sentence any more: a record whose
# leaf still has attempts left is emphatically NOT "the leaf ran and FAILED".
#
# So settlement is asserted POSITIVELY: the harness ends a spent leaf's record with this
# line, and :func:`leaf_ran_and_failed` is exactly "the last non-blank line is this marker,
# alone". Every other shape — absent, empty, unreadable, unfinished, a record a dead write
# tore off part-way, one written by an older harness — answers False and the leaf is RE-RUN.
# That direction costs one leaf run; the other one costs the review itself (a reviewer the
# death window merely INTERRUPTED, retired as if it had failed, and a bundle reaching
# sign-off with no review of the diff at all). Four readers, one sentence, so none of them
# can be left speaking the old meaning: ``leaves.review_never_ran``,
# ``leaves.run_advisory_leaves(only_missing=True)``, ``assemble._missing_review_text`` and
# ``driver._resume_interrupted_check``.
ATTEMPTS_SPENT_MARKER = "----- attempts spent: this leaf ran and FAILED -----"

# The line an UNFINISHED record ends with. Prose for whoever opens the file mid-retry, not
# a discriminator: nothing reads it (the question is only ever "does the marker above end
# this file"), so a leaf that prints this line changes nothing.
_UNFINISHED_TRAILER = ("----- attempts NOT yet spent: the leaf was still retrying when this "
                       "record was written -----")

# What a marker-shaped line out of a LEAF's own mouth is rewritten to (see
# :func:`neutralize_leaf_text`). Kept beside the marker: they are one decision.
_QUOTED_SUFFIX = "(quoted from the leaf's own output — not the harness's marker)"

# The per-rule gate evidence logs (issue #370): ``gate-logs/<rule_id>.log`` — the full
# combined output behind each ``check-gates.json`` row, written by a bundle-scoped
# ``gates.run_gates``. Named here (like CLOSE_MARKER / SESSION_CARRY) so ``gates`` (the
# writer) and the archive list below share one spelling.
GATE_LOGS_DIR = "gate-logs"

# The settled round of gate rows (issue #1040). A `[[gates.checks]]` row may declare
# `rounds = "settled"`: a wave-driven Check that auto-iterates records it `pending` instead of
# running it, and the round handed to the human runs it once (``gates.run_settled``) on the
# same tree that round's other rows ran on. SETTLE_PATCH is the byte copy of patch.diff that
# tree was built from; SETTLE_MARKER exists from the start of that settling run (or of a
# `pdca gates` re-run of the round's rows) until the SUMMARY re-assembled from them is
# written, so a run that died part-way is resumed, not trusted.
# Named here, like GATE_LOGS_DIR, so the writers (``gates``, ``driver``) and the archive list
# below share one spelling.
SETTLE_PATCH = "check-settle.patch"
SETTLE_MARKER = "check-settle.inprogress"

# Who filed this round's check-review.md, and who built what it reviewed (issue #710): the
# family each leaf ran on (null for a stub), the `same_family_reason` in force then, and the
# sha256 of the one review it goes with. ``leaves.run_review`` writes it; §6 says from it, never
# from a later configuration, whether the review was independent of the builder.
REVIEWER_RECORD = "check-reviewer.json"

# The Check leaves the harness spawned without confining them (issue #982): each one's family,
# the `[leaves.sandbox] posture_reason` that accepted it, and whether it is known to have
# started. ``leaves._Unconfined`` writes it from just before the spawn on, so §6 says from it how
# the leaf ran, never from a later configuration. One file per role and leaf id, named after the
# leaf's error log (:func:`unconfined_record`), so the reviewer, an advisory called `reviewer`
# and a driver's own note never share one; advisory leaves that share an id do, each with an
# entry of its own (:func:`unconfined_runs`). A Check that starts afresh drops an earlier one's
# (``gates.drop_unconfined_records``).
UNCONFINED_PREFIX = "check-unconfined-"
UNCONFINED_GLOB = f"{UNCONFINED_PREFIX}*.json"

# Everything Do and Check write, i.e. everything downstream of brief.md. Includes the
# close marker (issue #60) so an iterate archives it too — reopening a close bundle to a
# fix path then clears the marker and runs the real Do+Check band.
#
# Lives here rather than in `driver` (#334) because `is_resolved` must read it and
# `driver` already imports this module — the other direction would be a cycle. `driver`
# re-exports the name, so `driver.DOWNSTREAM_OF_BRIEF` still resolves.
DOWNSTREAM_OF_BRIEF = [
    "patch.diff",
    "build-notes.md",
    CLOSE_MARKER,
    "MANUAL-VERIFICATION.md",
    "check-gates.json",
    "check-gates.md",
    "check-review.md",
    REVIEWER_RECORD,   # who reviewed THIS attempt (#710)
    "SUMMARY.md",
    # The rubric snapshot (#314): a Do/Check-era artifact, so an iterate archives it and
    # the rebuild takes a fresh one — a rubric that changed between attempts SHOULD apply
    # to the next.
    "rubric-snapshot.md",
    # The empirical size measurement (#324). Same reasoning, plus a sharper one: it is
    # measured FROM patch.diff, which this list archives. Left behind it would describe an
    # attempt that is no longer there — and the archive of a rejected attempt would lack
    # the very numbers that justified rejecting it. Not in CYCLE_EVIDENCE_ONLY: unlike the
    # auto-iterate budget it does not accumulate, it is rewritten wholesale each Check.
    "size-signal.json",
    # The Do-exit dependency adjudication (#341). A Do/Check-era verdict about THIS
    # attempt's build-notes.md, so an iterate archives it with the attempt and the
    # rebuild is adjudicated fresh — a stale record left behind would describe a
    # declaration the new build-notes.md may no longer make.
    DEPENDENCY_ADJUDICATION,
    # The captured sign-off-session carry-forward (#331): written by flow when the
    # decision is consumed, merged into the brief by _carry_forward_into_brief, and
    # archived here WITH the attempt it describes — never left to leak into the next one.
    SESSION_CARRY,
    # The gate evidence logs (#370): a directory, one <rule_id>.log per configured check.
    # Archived per round WITH the verdict they explain, so each iteration-v<N>/ keeps the
    # full basis of its own gate run — the state-is-files doctrine applied to evidence.
    GATE_LOGS_DIR,
    # The review remarks a merge-mode stop named (#838). Written after sign-off rather than
    # by Do or Check, but it describes THIS attempt's PR: archived with that attempt, so a
    # rebuild never sits beside remarks its new patch may already answer.
    MERGE_REMARKS,
    # A refused accept's record (#782): about THIS attempt's patch, so it goes with it, and
    # the count of sessions offered since starts over for the rebuilt attempt.
    SAME_WAVE_REFUSAL,
    # The settled round's snapshot and its in-progress marker (#1040): both are about THIS
    # attempt's round, so an iterate archives them with the `pending` rows they belong to.
    SETTLE_PATCH,
    SETTLE_MARKER,
]

# Cycle artifacts matched by pattern rather than name. ONE definition, read by both
# `_archive_iteration` (what an iterate moves) and `is_resolved` (what counts as evidence
# a cycle ran), so those two answers cannot drift apart. `*.memory.jsonl` is a leaf run's
# scope telemetry (`leaves._MemoryTelemetry`): per-attempt like its `*.error.log` twin, so
# it archives with the round it describes — and a bundle can only hold one if a leaf ran.
DOWNSTREAM_GLOBS = ("check-advisory-*.md", "*.error.log", "*.memory.jsonl", UNCONFINED_GLOB)

# Cycle evidence that must NOT be archived — the one set where "what the archive moves"
# and "what proves a cycle ran" deliberately differ, so it is deliberately NOT read by
# `_archive_iteration`.
#
# Each file accumulates ACROSS rebuilds by design, and archiving any of them breaks the
# feature that depends on the accumulation:
#   auto-iterate.json      — the round budget; archive it and the count resets every
#                            iterate, so auto-iterate never terminates.
#   loop-telemetry.json    — `leaves._record_loop_attempt`: "The file persists across
#                            iterations (it is not archived), so it accumulates."
#   deferred-findings.json — `autoiterate.DEFERRED_FILE` (#409): the HUMAN findings an
#                            auto-iterate round iterated past. Archive it and every one of
#                            them leaves the live bundle with the SUMMARY that carried it,
#                            so the handover §6 would never show it to the human.
# Yet a bundle cannot hold any of them without having run a cycle, so each is unambiguous
# evidence. Adding them to DOWNSTREAM_OF_BRIEF instead would fix the misclassification
# below and break termination, which is the worse bug.
#
# Not here, though an iterate keeps it too: `usage.jsonl` (#1207). A plan reviewer, the sizer
# and the splitter leave rows in it before any Do, so it is no evidence that a cycle ran.
CYCLE_EVIDENCE_ONLY = ("auto-iterate.json", "loop-telemetry.json", "deferred-findings.json")

# Which beat owns each state-bearing bundle file (#919 / #976). A bundle file counts as
# evidence only if the beat that owns it wrote it (docs 02/03: state is the files present).
# The `do` rows (and the brief's test paths) are what Do's copy-in may bring in
# (`leaves._copy_in`); a `check` / `signoff` file holds Do back (:func:`later_beat_evidence`)
# unless an iterate keeps it on purpose (:data:`SURVIVES_ITERATE`); and no `plan` / `driver`
# file may appear, change or go while the builder runs (`leaves._audit_bundle`). The lists
# above keep their own readers (`_archive_iteration`, `is_resolved`).
#
# Keys are names or `fnmatch` patterns for a bundle's TOP-LEVEL entries, one owner per name.
# The shared `*.error.log` / `*.memory.jsonl` globs are split by writer: Do's are the
# driver's (the retry wrapper writes them), a plan reviewer's are Plan's, and every Check
# leaf's are Check's — so a Plan log never holds Do back. An unmatched name is no state.
OWNER_PLAN = "plan"
OWNER_DO = "do"
OWNER_DRIVER = "driver"
OWNER_CHECK = "check"
OWNER_SIGNOFF = "signoff"

EVIDENCE_OWNERS: dict[str, str] = {
    # Plan: the brief, its tracker thread and sources, a split child's lineage, and the plan
    # review's artifacts, records and logs.
    "brief.md": OWNER_PLAN,
    "notes.json": OWNER_PLAN,
    "sources": OWNER_PLAN,
    "split-lineage.json": OWNER_PLAN,
    "plan-advisory-*.md": OWNER_PLAN,
    "plan-advisory-*.error.log": OWNER_PLAN,
    "plan-advisory-*.memory.jsonl": OWNER_PLAN,
    "plan-advisory-benefit.json": OWNER_PLAN,
    "plan-advisory-cleared.json": OWNER_PLAN,
    # Do: what the builder produces (and the test path(s) the brief names).
    "patch.diff": OWNER_DO,
    "build-notes.md": OWNER_DO,
    # The driver: the close fast path, the rubric snapshot, the Do leaf's logs, the
    # cross-attempt ledgers (CYCLE_EVIDENCE_ONLY: `autoiterate`, `_record_loop_attempt`;
    # never Check's or sign-off's), the sizer's verdict, a wave's stack base, the attempt
    # archives and the publish record, which an iterate keeps (`integrate`, `flow`).
    CLOSE_MARKER: OWNER_DRIVER,
    "MANUAL-VERIFICATION.md": OWNER_DRIVER,
    "rubric-snapshot.md": OWNER_DRIVER,
    "build.error.log": OWNER_DRIVER,
    "build.memory.jsonl": OWNER_DRIVER,
    "auto-iterate.json": OWNER_DRIVER,
    "loop-telemetry.json": OWNER_DRIVER,
    "usage.jsonl": OWNER_DRIVER,   # `usage.USAGE_LOG` (#1207)
    "deferred-findings.json": OWNER_DRIVER,
    "sizing.json": OWNER_DRIVER,
    "stack-base": OWNER_DRIVER,
    "stack-base-tip": OWNER_DRIVER,
    "iteration-v*": OWNER_DRIVER,
    "publish.json": OWNER_DRIVER,
    # Check: gates, reviewers and their logs, the size measured, the dependency verdict, the
    # settled round's snapshot and marker (#1040), SUMMARY.
    "check-gates.json": OWNER_CHECK,
    "check-gates.md": OWNER_CHECK,
    GATE_LOGS_DIR: OWNER_CHECK,
    "check-review.md": OWNER_CHECK,
    REVIEWER_RECORD: OWNER_CHECK,
    UNCONFINED_GLOB: OWNER_CHECK,
    "check-advisory-*.md": OWNER_CHECK,
    "check-*.error.log": OWNER_CHECK,
    "check-*.memory.jsonl": OWNER_CHECK,
    "size-signal.json": OWNER_CHECK,
    DEPENDENCY_ADJUDICATION: OWNER_CHECK,
    SETTLE_PATCH: OWNER_CHECK,
    SETTLE_MARKER: OWNER_CHECK,
    "SUMMARY.md": OWNER_CHECK,
    # Sign-off and after: the decision (applied with no human present when found), its
    # carry-forward, merge-mode remarks, a refused accept's record (#782), the tracker
    # comment `cleanup` posts verbatim, and the two publish artifacts.
    "signoff-decision": OWNER_SIGNOFF,
    SESSION_CARRY: OWNER_SIGNOFF,
    MERGE_REMARKS: OWNER_SIGNOFF,
    SAME_WAVE_REFUSAL: OWNER_SIGNOFF,
    "tracker-comment.md": OWNER_SIGNOFF,
    "commit-msg.txt": OWNER_SIGNOFF,
    "pr-description.md": OWNER_SIGNOFF,
}

#: The owners whose files hold Do back while they sit in a PLANNED bundle (#976).
LATER_BEAT_OWNERS = frozenset({OWNER_CHECK, OWNER_SIGNOFF})

#: Later-beat and driver files an iterate KEEPS (`driver._archive_iteration` moves only
#: DOWNSTREAM_OF_BRIEF / DOWNSTREAM_GLOBS). A legitimate PLANNED bundle can hold any of them,
#: so they never hold Do back; Do checks the builder neither made nor changed one.
SURVIVES_ITERATE = frozenset({"commit-msg.txt", "pr-description.md", "tracker-comment.md",
                              "publish.json", *CYCLE_EVIDENCE_ONLY})


def evidence_owners(name: str) -> set[str]:
    """Every owner whose :data:`EVIDENCE_OWNERS` key matches the bundle entry ``name``,
    without regard to case (a case-insensitive filesystem serves ``summary.md`` as
    ``SUMMARY.md``). A name with more than one owner counts as each one's: fail-closed."""
    folded = name.casefold()
    return {owner for pattern, owner in EVIDENCE_OWNERS.items()
            if fnmatch.fnmatchcase(folded, pattern.casefold())}


def survives_iterate(name: str) -> bool:
    """True if ``name`` is one of :data:`SURVIVES_ITERATE` (case-insensitively)."""
    return name.casefold() in {n.casefold() for n in SURVIVES_ITERATE}


def later_beat_evidence(d: Path, names: Iterable[str] | None = None) -> list[str]:
    """The top-level entries of bundle ``d`` that hold Do back (#976), sorted.

    A Check- or sign-off-owned entry that an iterate archives (or, for ``signoff-decision``,
    that ``flow`` clears before any rebuild) is never present at a legitimate PLANNED, and a
    Do beside one could let the bundle read past Check. Its presence is the hold, moving it
    out the release; :data:`SURVIVES_ITERATE` never holds. ``names`` is a listing the caller
    already made. Raises ``OSError`` when the bundle cannot be listed.
    """
    listing = os.listdir(d) if names is None else names
    return sorted(name for name in listing
                  if evidence_owners(name) & LATER_BEAT_OWNERS and not survives_iterate(name))


def unconfined_record(error_log: Path) -> Path:
    """The :data:`UNCONFINED_GLOB` record that pairs with a Check leaf's ``error_log``:
    ``check-review.error.log`` → ``check-unconfined-review.json``, and
    ``check-advisory-<id>.error.log`` → ``check-unconfined-advisory-<id>.json``."""
    leaf = error_log.name.removeprefix("check-").removesuffix(".error.log")
    return error_log.with_name(f"{UNCONFINED_PREFIX}{leaf}.json")


def unconfined_records(d: Path) -> list[Path]:
    """Bundle ``d``'s :data:`UNCONFINED_GLOB` entries, sorted. Raises ``OSError`` when the
    bundle cannot be listed, which a glob would report as none."""
    return [d / name for name in sorted(os.listdir(d))
            if fnmatch.fnmatchcase(name, UNCONFINED_GLOB)]


def unconfined_runs(record: Path) -> list[dict]:
    """The leaves ``record`` (:func:`unconfined_record`) is about, one entry each: ``family``,
    ``nth`` (which of the advisory leaves that share this id and family it is, from 1),
    ``posture_reason`` and ``started``. Empty when nothing is there. Raises ``OSError`` or
    ``ValueError`` when what is there cannot be read as that: it is never taken for "none"."""
    try:
        text = record.read_text(encoding="utf-8")
    except FileNotFoundError:
        if os.path.lexists(record):   # a link that leads nowhere
            raise
        return []
    kinds = {"family": str, "nth": int, "posture_reason": str, "started": bool}
    try:
        runs = json.loads(text)
        if runs and all(type(run[key]) is kind for run in runs for key, kind in kinds.items()):
            return runs
    except (ValueError, LookupError, TypeError, RecursionError):
        pass
    raise ValueError("it does not hold what Check writes there")


# §9 outcome token → bundle state. state owns the state names, so the mapping
# lives here; signoff knows only the tokens (no import cycle).
_OUTCOME_TO_STATE = {
    "merged-wider": COMPLETE,
    "accepted": COMPLETE,
    "iterated-to-Do": ITERATE_DO,
    "iterated-to-Plan": ITERATE_PLAN,
    "discontinued": DISCONTINUED,
}


def leaf_ran_and_failed(error_log: Path) -> bool:
    """True iff ``error_log`` is the SETTLED account of a leaf that SPENT its attempts.

    The engine's one failed-leaf discriminator (#138 / #369 / #540) — see
    :data:`ATTEMPTS_SPENT_MARKER` for why every reader asks this instead of testing the
    path's existence, and why every ambiguous shape answers False: absent, empty,
    unreadable, unfinished, torn off part-way by a dead write, or written by an older
    harness all fail towards RE-RUNNING the leaf. A needless re-run costs a leaf; the
    opposite error costs the review of the diff.
    """
    try:
        text = error_log.read_text(encoding="utf-8", errors="replace")
    except OSError:  # absent, unreadable, a directory — no settled account either way
        return False
    return _last_nonblank(text) == ATTEMPTS_SPENT_MARKER


def _last_nonblank(text: str) -> str:
    """``text``'s last non-blank line, stripped — ``""`` when it has none.

    The marker is read here and nowhere else, and only as a WHOLE final line:
    deliberately not a substring or mid-line test, because these records embed each failed
    attempt's captured stderr verbatim, so a looser rule would let a leaf's own output
    settle the harness's account of the leaf's own run. The writer side of that pair is
    :func:`neutralize_leaf_text`.
    """
    for line in reversed(text.splitlines()):
        if line.strip():
            return line.strip()
    return ""


def settled_record(records: str) -> str:
    """``records`` marked SETTLED — the form that reads as "the leaf ran and FAILED",
    written once the attempts are spent."""
    return records + ATTEMPTS_SPENT_MARKER + "\n"


def unfinished_record(records: str) -> str:
    """The attempts SO FAR — what a leaf's error log holds BETWEEN attempts. It carries no
    settlement marker, so every reader treats it exactly as it treats an absent log."""
    return records + _UNFINISHED_TRAILER + "\n"


def neutralize_leaf_text(text: str) -> str:
    """A leaf's captured output with any line that would read as
    :data:`ATTEMPTS_SPENT_MARKER` defused, so a leaf cannot settle the harness's account of
    the leaf's own run.

    The records embed captured stderr verbatim; the marker is only ever read as a record's
    last non-blank line, so the exposure is narrow but real — a record cut short right
    after such a line (a torn write, an older harness's file) would read as spent and
    retire a leaf that was only interrupted. Only a line that IS the marker (bar
    surrounding whitespace) can be read as one, so only such a line is rewritten — and it
    is rewritten, never dropped: the text stays in the post-mortem, including anything
    riding the same channel (the #420 memory telemetry), it simply can no longer BE the
    marker.
    """
    if ATTEMPTS_SPENT_MARKER not in text:
        return text
    out = "\n".join(f"{line} {_QUOTED_SUFFIX}" if line.strip() == ATTEMPTS_SPENT_MARKER
                    else line
                    for line in text.splitlines())
    return out + "\n" if text.endswith("\n") else out


def is_resolved(d: Path) -> bool:
    """Briefless-tracker terminal marker (issue #302): notes.json carries a top-level
    dict ``resolved`` (e.g. ``{github_state, state_reason, closed_at, note}``) — the
    question was settled in the tracker, outside a cycle. Defensive: absent /
    unreadable / malformed notes.json, or a non-object ``resolved``, is False — never
    a crash (testbed issue #3). Callers scope this to BRIEFLESS bundles only, so a
    real cycle bundle is never reclassified by a stray key; note that a brief archived
    by iterate-plan makes the bundle briefless again — a ``resolved`` written then
    deliberately means "stop re-planning, the tracker settled it"."""
    notes = d / "notes.json"
    if not notes.exists():
        return False
    try:
        data = json.loads(notes.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return False
    if not (isinstance(data, dict) and isinstance(data.get("resolved"), dict)):
        return False
    # RESOLVED is terminal: the bundle leaves the resume set and `do_plan` returns early
    # rather than briefing it (#302). So a marker arriving while a cycle is IN FLIGHT —
    # a stale scrape, a tracker item closed as a duplicate, a human closing the ticket
    # while the fix is being built — must not settle it. The docstring's "callers scope
    # this to BRIEFLESS bundles" is not a guard the caller can honour: an iterate-to-Plan
    # ARCHIVES brief.md, so a bundle mid-cycle with a full iteration history is briefless
    # too. Decide it here, from evidence on disk (#334).
    return not has_cycle_evidence(d)


def has_cycle_evidence(d: Path) -> bool:
    """True if anything in the bundle proves a cycle actually ran (issue #334).

    Only a genuinely notes-only bundle can be RESOLVED. Every other artifact class means
    work happened that a terminal marker would silently abandon — and the failure is
    silent in the direction that costs most: the bundle drops out of the resume set and
    Plan skips it, so a cycle with real iteration history ends with nothing reported.
    """
    bp = d / "brief.md"
    if bp.exists() and not brief.is_placeholder(bp):
        # An AUTHORED brief only. An unfilled template copy is "never authored" — the same
        # standing as no brief at all — so the tracker's resolution still wins there
        # (#302 review), which `test_placeholder_brief_does_not_unresolve_a_resolved_tracker`
        # locks. Read via `whole_field`, so a Slug written beneath its label is recognised
        # as authored rather than mistaken for a template (#336).
        return True
    if any((d / name).exists() for name in DOWNSTREAM_OF_BRIEF):
        return True
    if any((d / name).exists() for name in CYCLE_EVIDENCE_ONLY):
        return True
    if any(next(d.glob(pattern), None) for pattern in DOWNSTREAM_GLOBS):
        return True
    return next(d.glob("iteration-v*"), None) is not None


#: `iteration-v<N>` — the directory `driver._archive_iteration` moves an attempt into.
_ITERATION_DIR = re.compile(r"^iteration-v(\d+)$")


def iteration_archives(d: Path) -> list[tuple[int, Path]]:
    """``(N, d / "iteration-v<N>")`` for each attempt archive, oldest first.

    The one place an archive's name is parsed for its N (#481 review):
    `size_signal.iteration_rounds` and `split` both read the archives here and through
    :func:`replan_archives`, because a private copy in each could drift apart unnoticed.
    Ordered by N as a NUMBER — as text, ``iteration-v10`` sorts before ``iteration-v2`` —
    and only a directory counts: a stray file with an archive's name is not one.
    """
    found = []
    for a in d.glob("iteration-v*"):
        m = _ITERATION_DIR.match(a.name)
        if m and a.is_dir():
            found.append((int(m.group(1)), a))
    return sorted(found)


def replan_archives(d: Path) -> list[tuple[int, Path]]:
    """The archives an iterate-to-Plan wrote — those holding a ``brief.md`` — oldest first.

    An iterate-to-Do archives the attempt and keeps the brief; an iterate-to-Plan archives
    the brief with it (``driver._archive_iteration(include_brief=True)``). So each of these
    marks a re-plan, and the LAST one holds the brief the bundle was last planned from:
    the boundary `size_signal.iteration_rounds` counts rounds after, and the brief `split`
    rebuilds a briefless parent's Plan artifact from (#481).
    """
    return [(n, a) for n, a in iteration_archives(d) if (a / "brief.md").is_file()]


def state(d: Path) -> str:
    """Return the bundle's state from the files present (docs 03 §state) — or
    :data:`HELD`, whatever they say, for a bundle the calling ``pdca flow`` run holds
    (#1127) or its record on disk does (#1294): every decision reads a bundle's state here
    first."""
    if hold.held(d) is not None:
        return HELD
    s = _state(d)
    hold.read(d, s)
    return s


def _state(d: Path) -> str:
    bp = d / "brief.md"
    # Do is done when there's a patch — OR, on the close-disposition fast path, the
    # close marker that stands in for it (a close bundle never builds a patch.diff).
    #
    # Asked BEFORE the brief is looked at (issue #481). A bundle carrying either artifact
    # is past Do (the CLOSE_MARKER contract above), and a missing brief.md cannot move it
    # back before Plan: briefless is not "never planned" (#334 — `is_resolved` reads cycle
    # evidence the same way). Asked the other way round, a split parent whose brief an
    # iterate-to-Plan had archived read UNPLANNED while already terminal, and every flow
    # reopened a Plan session with nothing left to decide.
    if not (d / "patch.diff").exists() and not (d / CLOSE_MARKER).exists():
        if not bp.exists():
            # No brief ever authored — pending Plan, unless the tracker itself settled
            # the question (a notes-only bundle with a `resolved` record is terminal, #302).
            return RESOLVED if is_resolved(d) else UNPLANNED
        # Pre-Do only: a brief that's still an unfilled template (Slug missing / a `<…>`
        # placeholder) means the planner never authored it, so treat it as UNPLANNED and
        # let the Plan beat re-plan it instead of being skipped (issue #113). Scoped to
        # the pre-Do boundary so a real, progressed bundle is never reclassified.
        # A placeholder is "never authored" — the same standing as no brief at all — so
        # the tracker's terminal `resolved` marker still wins there (#302 review): a
        # resolved notes-only bundle that picked up a stray template copy must not
        # reappear as pending. An AUTHORED brief keeps its normal PLANNED path.
        if brief.is_placeholder(bp):
            return RESOLVED if is_resolved(d) else UNPLANNED
        return PLANNED
    if not (d / "check-gates.json").exists():
        return BUILT
    if not (d / "SUMMARY.md").exists():
        return CHECKED
    if not signoff.is_set(d / "SUMMARY.md"):
        return AWAITING_SIGNOFF
    # is_set() guarantees the token is one of VALID_OUTCOMES, but stay defensive: a
    # token without a mapping (a future outcome added to signoff but not here) means
    # "not validly complete" → AWAITING_SIGNOFF, never a KeyError out of the one
    # primitive the whole driver depends on (testbed issue #3).
    return _OUTCOME_TO_STATE.get(signoff.outcome_token(d / "SUMMARY.md"), AWAITING_SIGNOFF)
