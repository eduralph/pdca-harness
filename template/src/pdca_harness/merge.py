"""Auto-merge mode for wave sequencing (#wave-model, opt-in) — merge each wave's PRs so
the next wave builds on the genuinely-merged base.

The **default** sequencing folds accepted work onto an integration branch without merging
(fork-safe, STOP discipline intact — see :mod:`integrate`). For an own-repo /
continuous-delivery target where "landed in the base" is the deliverable *and* the operator
has merge rights on ``base_remote``, ``[driver].wave_mode = "merge"`` instead merges each
non-final wave's PRs (``gh pr merge``) and fetches the base, so the next wave's Do worktree
(which resets to ``<base_remote>/<base>``) builds on the merged result.

Fail-closed: a PR that does not merge — a conflict, a failing required check, no merge
rights — returns non-zero so the caller STOPs (or, before wave 0, holds the PR's dependents:
issue #839); the next wave must never build on an unmerged base. Idempotent (a resumed run
skips an already-merged PR). Merging is deterministic ``git``/``gh`` (no model); dry-run
(stubbed publisher) prints the plan and merges nothing. The harness's own ``gh pr merge``
runs in the orchestrator, outside the ``builder_guard`` hook that blocks the model leaves
from merging — exactly as publish's ``gh pr create`` does.

"Never on an unmerged base" is only half the rule: the next wave must never build on a
base whose verification was not GREEN either, and ``gh pr merge``'s own refusal cannot
carry that (issue #413). It fails closed only on the checks the HOST repo marks *required*
in branch protection, so on a thinly-protected host a red non-required job — or a run
still in flight — merges anyway. Correctness here must not hinge on per-instance host
config, so ``_merge_one`` reads the PR's FULL check rollup itself (``gh pr checks``) and
refuses on any failing, pending or missing check. The read happens AFTER ``gh pr ready``
and immediately before ``gh pr merge``: marking a draft ready can itself trigger
``ready_for_review`` CI, so a rollup observed only pre-ready cannot promise green at merge
time. Refusing after the ready-mark is safe — a re-run resumes idempotently. An EMPTY
rollup refuses too (absence of evidence is not green); skipped/neutral checks are
completed non-failures and do not block. ``[driver].merge_requires = "required"``
(default ``"all"``) opts back into host-config-only semantics, skipping the gate.

A wave boundary fires SECONDS after the PR was opened (issue #462: getwyrd/wyrd#703, six
seconds between create and ready_for_review), so the FIRST rollup read above is routinely
``pending`` or ``empty`` — not a verdict, just evidence that has not arrived yet.
``_wait_for_green`` re-reads the rollup until it resolves or ``[driver].merge_wait_secs``
(default 300; ``0`` disables the wait — the original immediate-refusal behaviour) of
wall-clock time elapses, through the patchable ``_sleep`` below so a test costs no real
time. A ``green`` read is confirmed once before it is believed (issue #582): the rollup
lists only the checks registered so far, so a fast check that passed can read green while
a slow job has not reported yet. The wait re-reads one full poll interval later and merges
only if that read is green too; a green seen with less than a poll interval of budget left
to confirm it refuses as pending. The confirm read must also list the same checks as the
green it confirms (issue #621), and ``[driver].expected_checks`` can name checks a complete
rollup must contain: a green read missing one counts as pending. With nothing declared, a
slow job that registers more than a poll interval after the fast ones still gets through.
Whichever way ``_merge_one`` declines to merge a PR it already readied — the rollup
never resolving green, a failing ``gh pr merge`` — ``_undo_ready`` marks it back to draft
(``gh pr ready --undo``) before returning, so a stopped wave never leaves a PR advertising
a readiness no human granted (``docs/INTEGRATION.md`` §10).

A green rollup can still be blocked by review remarks (issue #838): unresolved review
threads, or a review that requested changes. That block only shows as a failed ``gh pr
merge``, under either ``merge_requires`` value, so on that failure ``_remarks_block`` reads
the PR's ``mergeStateStatus`` (polled while ``UNKNOWN``, on what the update and rollup waits
left of the one ``merge_wait_secs`` budget) and, for ``BLOCKED``, its unresolved threads
(``gh api graphql`` on the host in the PR's URL, every page) and reviews. When there are any,
the run stops naming them, each thread with its path:line, and writes them to
``merge-remarks.json`` in the bundle, in one step, so a failed write leaves no file rather
than a torn one; a block with none keeps the generic refusal. Threads that could not be read
are ``null`` in that file (unknown, not none) and the stop says so. ``BLOCKED`` does not say
which of the host's rules blocks the merge and the driver does not read those rules, so
remarks on a blocked PR are named as the block even when, say, a missing approval is what
blocks it. The stop therefore also shows the PR's ``reviewDecision``, and the file records
that and the failed merge's own error, for a reader to check the named block against. Each
attempt to merge the bundle removes the file before anything can stop it, and an iterate
archives it with its attempt (``state.DOWNSTREAM_OF_BRIEF``), so it never outlives the stop
it describes.

A green rollup also says nothing about the BASE it was earned against (issue #531). The
wave's PRs merge one after another, so once an earlier member lands, a later member's head
— and its rollup — still describe the old base: merging it lands a combination nothing
verified (on a host whose branch protection does not require up-to-date branches,
``strict`` off), or the host refuses it and the wave stops after its first merge (``strict``
on). Whether that happens must not hinge on ``strict`` any more than on required checks, so
under the default ``merge_requires = "all"`` ``_merge_one`` decides, after the ready-mark,
whether the PR is behind its base, in plain git as ``publish._line_tip_refusal`` does
(#593): read the PR's head from the host, fetch, record the base branch's tip, and ask
``git merge-base --is-ancestor <tip> <head>`` (``_base_read``). A PR that is behind is
brought up to date with a merge-commit update of its own branch (``gh pr update-branch``,
never ``--rebase`` — a rebase rewrites the commits sign-off reviewed — whatever
``merge_method`` is). GitHub may finish that update after the command returns, so
``_wait_for_update`` re-reads the head until it contains the recorded tip, charged to the
same ``merge_wait_secs`` budget the rollup wait then gets for the NEW head. After the green
the head and base are read again: the head must be the one read before the wait (so the
green was that head's) and must not be behind, and ``gh pr merge`` is pinned to it
(``--match-head-commit``), so a head that changes after the green read is refused by the
host instead of merged. Every refusal on that path undoes the ready-mark. The base moving
between the last read and the host executing the merge is a gap no client can close: a
``strict`` host refuses that merge, a non-strict one would merge it.
``merge_requires = "required"`` (trust the host's protection) is unchanged: no behind
check, no update, no pin, except that a remark round's merge (#923, below) is pinned to the
head its reply step read. Only the target-base check below (issue #500) runs under it too.

The head ``_base_read`` asks about lives where publish pushed the PR's branch, read from
the publish record as the fold reads it (``integrate._published_ref``, issue #650), and a
head commit the fetches still did not bring in is refused by name (``_have``) — with the
remotes fetched and where the record puts the branch, not a guess at why — instead of
being left to ``git merge-base`` to fail on with a bare exit 128. An ``Onto branch``
bundle's ``"stacked"`` record names the remote it pushed to, which may be a third one, and
``_remotes`` keeps that remote for a caller passing such a record's ``pub`` directly; it is
not reached from ``_merge_one``, which refuses a ``"stacked"`` record (issue #658) before
it reads the head.

Merge mode readies and merges only a PR opened for the bundle (a ``"new-pr"`` /
``"stacked-pr"`` record) that a merge-mode run opened as a non-final wave: this run's, or one
an earlier run marked (issue #839). ``merge_wave`` writes ``publish.json["merge_eligible"] =
true`` on each PR it attempts that this run pushed, with the hash of its ``patch.diff``
beside it (``merged.MARKED_PATCH``), before the first ``gh pr ready``, and a later merge-mode
run may ready and merge a marked PR that is still open, and whose bundle still holds that
patch, once its gates pass (``flow._merge_prereqs``, before wave 0, for a prerequisite of a
bundle it drives, while it holds that prerequisite's claim). A re-publish writes a fresh
record without either key. An unmarked PR, a final-wave or single-bundle PR waiting for the
human among them, is never readied or merged on that path. A refusal on it holds only the
dependents, so its message says who is held and what clears it (``_next``) instead of "later
waves are NOT run". A ``"stacked"`` record is one commit added to an EXISTING PR — possibly
someone else's, with other work on it and any base — so ``_merge_one`` refuses it (issue
#658) before any ``gh`` call for that PR, in a dry run too, and whether or not the PR already
reads merged, as ``merged.merged_into`` and the fold (``integrate._gone_branch``) never trust
such a record either.

A PR merges only into its bundle's own target base (issue #500), the ``Repo + branch
target`` publish resolves (``publish._resolve_target``), and only when that base exists
independently of the run. Publish enforces that rule when it opens the PR (#411,
``publish._merge_base_refusal``); ``_target_base`` holds it again before the ready-mark,
under either ``merge_requires`` value, for a PR that check never saw: one an earlier run
opened, or one whose base was edited on the host since. A target another bundle of the
batch published is refused. A PR on another base is retargeted (``gh pr edit --base``) and
its base read again, and it goes on only if the host now reports the target. Those
refusals leave the PR draft or ready, as they found it. The base can be edited again while
the checks are read, so under ``"all"`` every later read of it (``_base_read``) is held to
the target as well and refuses, ready-mark undone, rather than merge into another branch.
A base edited after the last read is the same gap as a base tip that moves after it.

A bundle whose remark round is published (issue #923) is merged by the same function. After
the merge marker and before the settings, the target base and the ready-mark,
``_round_replies`` answers the threads the round addressed: it checks that ``remark-round.json``
and ``publish.json`` name the same PR, that the round's ``pushed`` entry and ``publish.json``'s
``round_commits`` name the same commit and that the PR reads OPEN at a head holding it, reads
every comment of each addressed thread, posts one reply naming that commit where the host
shows none of ours, resolves the thread and records each step in ``remark-round.json``. A
thread the host shows on another PR, a person's comment in the thread, or anything it cannot
read, stops it with nothing posted, and held and declined threads get no call. A PR that
already reads MERGED goes straight to the end-of-round check. The merge is pinned, under
either ``merge_requires`` value, to a head holding that commit. After ``gh pr merge`` exits 0,
``_round_end`` ends the round only once the host shows the PR merged into the bundle's target
base at a head (a commit sha) holding that commit (``refs/pull/<n>/head`` fetched where the
shas differ). A merge still queued is recorded (``merge_requested``) and keeps its
ready-mark, and a re-run only waits for it instead of merging again.
"""

from __future__ import annotations

import datetime
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from . import integrate, leaves, merged, publish, remark_round, state
from .config import Config

# Patchable indirection so a test can drive the wait loop below with no real wall-clock
# cost (issue #462) — tests replace this, never `time.sleep` itself.
_sleep = time.sleep

# What `_merge_one` returns for a bundle with a remark round when the merge itself went
# through, or an earlier one was found (`gh pr merge` exited 0, the PR already read MERGED, or
# a queued merge was waited on), but the round's end is not proven (issue #923): still queued,
# merged without proof, or unreadable. Non-zero like every refusal, so every caller still
# stops or holds; the run's one merge path (`flow._merge_rounds`) reads it to open no round,
# since no remark blocked anything.
NOT_ENDED = 2
# What `_merge_one` returns when a published remark round's reply step stopped it (issue
# #923, `_round_replies`): before any merge was asked for or any remark read, on a person's
# comment, a read or a call that failed, or records that disagree — or, in a dry run, would
# stop it on what its record says (`_round_plan`). Non-zero like every refusal; the run's one
# merge path reads it to open no round and to say the reply step stopped the merge, never
# that rounds are used up.
REPLY_STOPPED = 3

# `gh pr checks --json name,bucket` classifies every check into one of five buckets:
# pass | fail | pending | skipping | cancel (`gh pr checks --help`). "pass" and "skipping"
# (skipped/neutral) are completed non-failures and do not block; "pending" (running or
# queued) always blocks; everything else — "fail", "cancel", or a bucket a later gh grows
# that this harness has never heard of — counts as failing, because the fail-safe direction
# is to refuse, never to guess green on a bucket we cannot interpret.
_ROLLUP_OK = frozenset({"pass", "skipping"})
_ROLLUP_PENDING = frozenset({"pending"})


def merge_wave(cfg: Config, bundles: list[Path], *, dry_run: bool = False,
               method: str = "merge", pushed: set[str] | None = None,
               stopped: list[Path] | None = None) -> int:
    """Merge each accepted bundle's PR into its base, then fetch the base. Return 0 iff
    every bundle merged (or had nothing to merge); non-zero (STOP) on the first failure.
    Its only caller runs it for a non-final wave, so each PR it attempts is marked for a
    later merge-mode run (``mark``, issue #839), unless this run pushed no branch for it
    (``pushed``: the names of the bundles that did; ``None``: all of them). The record of
    such a bundle is an earlier attempt's, so the hash marked beside it would name a patch
    its PR does not hold, and a later run would merge that PR's older head for it.

    ``stopped`` (issue #921) is the caller's collector: on a non-zero return the bundle this
    call stopped on is appended to it, so the caller can tell which bundle's remarks, if
    any, belong to this stop. The bundles after it in ``bundles`` were never attempted."""
    fetched: set[str] = set()
    for d in bundles:
        rc = _merge_one(cfg, d, dry_run=dry_run, method=method, fetched=fetched,
                        mark=pushed is None or d.name in pushed)
        if rc:
            if stopped is not None:
                stopped.append(d)
            return rc
    return 0


def _check_rollup(pr_url: str) -> tuple[str, str, tuple[str, ...]]:
    """Classify PR ``pr_url``'s FULL check rollup (issue #413). Returns
    ``(verdict, detail, names)``; only ``"green"`` may merge. ``names`` (issue #621) is the
    sorted name of every check the read reported, one entry per check (so a name listed
    twice appears twice), or ``()`` when no list was read; ``_wait_for_green`` compares it
    between a green and its confirm read and checks the declared checks against it.

    * ``"green"``      — every reported check completed without failing (pass, or
      skipped/neutral); ``detail`` counts what was verified, for the run log.
    * ``"pending"``    — at least one check is still running or queued.
    * ``"failing"``    — at least one check failed, was cancelled, or reports a bucket
      this harness does not recognise.
    * ``"empty"``      — no checks were reported at all; absence of evidence is not green.
    * ``"unreadable"`` — ``gh`` could not enumerate the checks (auth, network, a ``gh``
      too old for ``--json``). Fail-closed, same as a failing check.

    ``gh pr checks`` prints the JSON *and then* sets an exit code summarising the rollup
    — 0 all passed, 1 something failed, 8 something is pending (``gh help exit-codes``) —
    so the exit code is not evidence of an error and the buckets, not the code, are what
    is classified. This needs a ``gh`` whose ``pr checks`` supports ``--json`` with the
    documented ``bucket`` field; one too old for it exits non-zero printing no JSON, which
    lands in ``unreadable`` and refuses — no version floor to enforce, because the
    degradation is already fail-closed.
    """
    r = subprocess.run(["gh", "pr", "checks", str(pr_url), "--json", "name,bucket"],
                       capture_output=True, text=True)
    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    if not out:
        # No JSON at all. gh reports a rollup with nothing in it as an error ("no checks
        # reported on the '<branch>' branch") rather than an empty list, so recognise that
        # one shape as EMPTY for a truthful message; anything else is unreadable. Both
        # refuse under the default, so a gh that reworded the message costs a message, not
        # a wrong merge.
        if r.returncode == 0 or "no checks reported" in err.lower():
            return "empty", err or "no checks reported", ()
        return "unreadable", err or f"`gh pr checks` exited {r.returncode}", ()
    try:
        checks = json.loads(out)
    except ValueError:
        return "unreadable", f"unparsable `gh pr checks` output: {out[:200]}", ()
    if not isinstance(checks, list):
        return "unreadable", f"unexpected `gh pr checks` payload: {out[:200]}", ()
    if not checks:
        return "empty", "no checks reported", ()
    names = tuple(sorted(_name(c) for c in checks))
    failing = [c for c in checks if _bucket(c) not in _ROLLUP_OK | _ROLLUP_PENDING]
    if failing:
        return "failing", _names(failing), names
    waiting = [c for c in checks if _bucket(c) in _ROLLUP_PENDING]
    if waiting:
        return "pending", _names(waiting), names
    return "green", f"{len(checks)} check{'' if len(checks) == 1 else 's'}", names


def _bucket(check: object) -> str:
    return str(check.get("bucket") or "") if isinstance(check, dict) else ""


def _name(check: object) -> str:
    return str((check.get("name") if isinstance(check, dict) else None) or "?")


def _names(checks: list) -> str:
    return ", ".join(f"{_name(c)} ({_bucket(c) or '?'})" for c in checks)


def _read_rollup(pr_url: str, expected: tuple[str, ...]) -> tuple[str, str, tuple[str, ...]]:
    """``_check_rollup``, then the declared checks (issue #621, ``[driver].expected_checks``):
    a green read that lacks any name in ``expected`` is not the complete rollup, so it is
    returned as ``pending``, naming what is missing. A declared check that reported counts
    when the read is green, i.e. it passed or was skipped/neutral (``_ROLLUP_OK``)."""
    verdict, detail, names = _check_rollup(pr_url)
    if verdict == "green":
        missing = [n for n in expected if n not in names]
        if missing:
            return "pending", (f"expected check{'' if len(missing) == 1 else 's'} "
                               f"{', '.join(missing)} not reported yet ({detail} "
                               "reported)"), names
    return verdict, detail, names


def _wait_for_green(pr_url: str, wait_secs: int, *, poll_interval: int = 15,
                    spent: int = 0, expected: tuple[str, ...] = ()) -> tuple[str, str, int]:
    """Re-read ``pr_url``'s check rollup (``_check_rollup``) until it clears ``pending``/
    ``empty`` or ``wait_secs`` of (patchable) wall-clock time is exhausted (issue #462).
    Returns the final ``(verdict, detail, waited)`` — this never itself decides to merge.
    ``waited`` is how much of ``wait_secs`` is used up, ``spent`` included, so a wait after
    this one can be charged to the same bound (issue #838).

    ``spent`` (issue #531, ``0 <= spent <= wait_secs``) is the part of ``wait_secs`` the
    caller already used waiting for ``gh pr update-branch`` to land (``_wait_for_update``).
    The loop starts with that much already waited, so the two waits share one bound: time
    the update took is time this wait no longer has, and a green it cannot confirm in what
    is left refuses as pending, like any other.

    A ``green`` read is not believed on its own (issue #582): seconds after a PR opens, the
    rollup lists only the checks registered SO FAR, so one fast check that already passed
    reads as ``green`` while a slow job has not created its check run yet. A green is
    therefore re-read once more, one full poll interval later (charged to ``wait_secs``),
    and returned only if that read is ``green`` too. A confirm that reads ``pending``/
    ``empty`` goes back into the wait; ``failing``/``unreadable`` is returned at once. The
    confirm is never shortened to fit the budget: a green first seen with less than one
    poll interval of budget left is returned as ``pending`` (fail-closed), with a detail
    that says so — so a ``wait_secs`` below ``poll_interval`` never returns ``green``.

    The confirm compares check NAMES too (issue #621): it confirms only if it lists the
    same checks as the green it confirms, each name as many times. A green confirm read
    with a different set is itself a new first green, confirmed one poll interval later.
    ``expected`` (``[driver].expected_checks``) names checks a complete rollup must
    contain; a green read missing one reads as ``pending`` (``_read_rollup``), so the wait
    goes on until it registers. Without ``expected`` the harness cannot know about a slow
    job that has not registered within one poll interval: that one still gets through.

    ``wait_secs <= 0`` performs exactly one read and returns its verdict as-is (a missing
    declared check still reads as ``pending``): the original behaviour, for a host whose
    checks are known to already be in by the time the wave boundary fires. Sleeps go
    through the module-level ``_sleep`` so a test can make the whole loop cost no real
    time; their sum never exceeds ``wait_secs``.
    """
    verdict, detail, names = _read_rollup(pr_url, expected)
    if wait_secs <= 0:
        return verdict, detail, spent
    waited = spent
    while True:
        while verdict in ("pending", "empty") and waited < wait_secs:
            step = min(poll_interval, wait_secs - waited)
            _sleep(step)
            waited += step
            verdict, detail, names = _read_rollup(pr_url, expected)
        if verdict != "green":
            return verdict, detail, waited
        # Confirm a full poll interval later or not at all: a re-read squeezed into what is
        # left of the budget is too soon to show a slow job registering, and overrunning
        # the budget would break its bound — so refuse the green as unconfirmed instead.
        left = wait_secs - waited
        if left < poll_interval:
            return "pending", (f"green first seen with {left}s of wait budget left, too "
                               f"little to confirm it {poll_interval}s later ({detail})"), waited
        _sleep(poll_interval)
        waited += poll_interval
        first = names
        verdict, detail, names = _read_rollup(pr_url, expected)
        if verdict == "green" and names == first:
            return verdict, detail, waited
        # A green over a different set of checks confirms nothing (issue #621): it is a new
        # first green, and the loop above confirms it in turn (or refuses for lack of budget).


def _pr_head(pr_url: str) -> tuple[str, str, str]:
    """PR ``pr_url``'s head commit and base branch as the host reports them (issue #531),
    from one ``gh pr view``: ``(head_sha, base_branch, "")``, or ``("", "", why)`` when the
    answer cannot be interpreted. The head is the host's, not a local ref: it is the SHA
    ``gh pr merge --match-head-commit`` is checked against."""
    r = subprocess.run(["gh", "pr", "view", str(pr_url), "--json", "headRefOid,baseRefName"],
                       capture_output=True, text=True)
    try:
        pr = json.loads(r.stdout or "") if r.returncode == 0 else None
    except ValueError:
        pr = None
    head = pr.get("headRefOid") if isinstance(pr, dict) else None
    base = pr.get("baseRefName") if isinstance(pr, dict) else None
    if isinstance(head, str) and head and isinstance(base, str) and base:
        return head, base, ""
    err = (r.stderr or r.stdout or "").strip()[:200]
    return "", "", f"its head and base could not be read (`gh pr view`: {err or 'no output'})"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def _git_failed(repo: Path, what: str, r: subprocess.CompletedProcess) -> str:
    tail = (r.stderr or "").strip().splitlines()
    return (f"git failed: `git {what}` in {repo} exited {r.returncode} "
            f"({tail[-1] if tail else 'no output'})")


def _remotes(cfg: Config, pub: tuple[str, str, bool] | None) -> tuple[str, ...]:
    """The remotes to fetch before reading a PR's head against its base: its base
    (``base_remote``), ``origin``, and the remote its branch is on per its publish record
    (issue #650). ``pub`` is that record as the fold reads it (``integrate._published_ref``:
    ``(remote, ref, onto)``, or None when it names no remote). Deduplicated, in that order,
    so a ``new-pr`` / ``stacked-pr`` record (``origin``) or one naming no remote fetches
    exactly the base remote and ``origin``, as before; an ``Onto branch`` record's remote,
    possibly a third one, comes last. ``_merge_one`` refuses a ``"stacked"`` record before
    it reads the head (issue #658), so that last remote is kept for a caller passing such a
    record's ``pub`` directly; it is not reached from ``_merge_one``."""
    return tuple(dict.fromkeys((cfg.base_remote, "origin", *(pub[:1] if pub else ()))))


def _fetch(cfg: Config, repo: Path, pub: tuple[str, str, bool] | None) -> str:
    """Fetch the PR's base (``base_remote``), ``origin`` and the remote its publish record
    ``pub`` puts its branch on (``_remotes``) into ``repo``. "" or why not: a fetch that
    fails, the record's own remote's included, is a refusal."""
    for remote in _remotes(cfg, pub):
        r = _git(repo, "fetch", remote)
        if r.returncode != 0:
            return _git_failed(repo, f"fetch {remote}", r)
    return ""


def _have(cfg: Config, repo: Path, pub: tuple[str, str, bool] | None, head: str) -> str:
    """"" when the checkout ``repo`` holds commit ``head`` after ``_fetch``; otherwise why
    not (issue #650), so a missing head is refused by name rather than left to ``git
    merge-base`` to fail on with a bare exit 128. ``git cat-file -e`` exits 1 for an object
    the checkout does not have; any other failure is git failing and is said as such.

    The refusal states only what was checked: the commit, the checkout, the remotes
    fetched, and either where the publish record ``pub`` puts the branch (that remote was
    fetched and did not bring the commit in) or that the record names no remote. It never
    guesses why. A fetch refspec that leaves the branch out, a branch moved after the host
    reported its head, and a record naming the wrong remote all look the same from here."""
    r = _git(repo, "cat-file", "-e", head)
    if r.returncode == 0:
        return ""
    if r.returncode != 1:
        return _git_failed(repo, f"cat-file -e {head[:12]}", r)
    why = (f"its head commit {head} is not in the checkout {repo} after fetching "
           f"{', '.join(_remotes(cfg, pub))}")
    if pub is None:
        return (f"{why}; its publish record does not say which remote its branch is on, "
                "so no other remote was fetched")
    return (f"{why}; its publish record puts its branch at {pub[1]}, and fetching "
            f"{pub[0]} did not bring that commit in")


def _contains(repo: Path, tip: str, head: str) -> tuple[bool | None, str]:
    """Whether commit ``head`` contains commit ``tip``: ``git merge-base --is-ancestor <tip>
    <head>`` in ``repo`` — exit 0 yes, exit 1 no. Any other exit is git failing (a commit
    this checkout does not have lands here too) and returns ``(None, why)``."""
    r = _git(repo, "merge-base", "--is-ancestor", tip, head)
    if r.returncode in (0, 1):
        return r.returncode == 0, ""
    return None, _git_failed(repo, f"merge-base --is-ancestor {tip[:12]} {head[:12]}", r)


def _base_read(cfg: Config, repo: Path, pub: tuple[str, str, bool] | None,
               pr_url: str, *, target: str) -> tuple[str, str, bool | None, str]:
    """Whether PR ``pr_url``'s head lacks its base branch's current tip (issue #531), in
    plain git as ``publish._line_tip_refusal`` decides its question (#593), not by a
    host-side comparison: the head and base branch from the host (``_pr_head``), a fetch
    into the checkout ``repo`` (``_fetch``, which reads where the branch is from the publish
    record ``pub``, #650), the base tip recorded from ``<base_remote>/<base>``, a check
    that the head is in the checkout (``_have``), then ``_contains``. Returns ``(head, tip,
    behind, "")``. On any failure — ``gh`` unreadable, a base other than ``target``, a
    failed fetch, a base that does not resolve, a head the fetches did not bring in, ``git
    merge-base`` exiting other than 0/1 — ``behind`` is None and the last item says why:
    the caller refuses, fail-closed, and never guesses "up to date".

    ``target`` (issue #500) is the bundle's own target base, which ``_target_base`` put the
    PR on before the ready-mark. The base can be edited on the host after that, so a read
    that finds the PR on any other base refuses, before anything is fetched or brought up
    to date against it."""
    head, base, why = _pr_head(pr_url)
    if not head:
        return "", "", None, why
    if base != target:
        return head, "", None, (f"its base on the host is now `{base}`, though it was its "
                                f"target base `{target}` when the driver checked it; merging "
                                "now would land it on the wrong branch")
    why = _fetch(cfg, repo, pub)
    if why:
        return head, "", None, why
    ref = f"{cfg.base_remote}/{base}"
    r = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    tip = (r.stdout or "").strip()
    if r.returncode != 0 or not tip:
        return head, "", None, (f"its base {ref} does not resolve in {repo} after the "
                                f"fetch (`git rev-parse` exited {r.returncode})")
    why = _have(cfg, repo, pub, head)
    if why:
        return head, tip, None, why
    contains, why = _contains(repo, tip, head)
    if contains is None:
        return head, tip, None, why
    return head, tip, not contains, ""


def _wait_for_update(cfg: Config, repo: Path, pub: tuple[str, str, bool] | None,
                     pr_url: str, stale: str, tip: str, wait_secs: int, *,
                     poll_interval: int = 5) -> tuple[str, int, str]:
    """Wait for ``gh pr update-branch`` to land on PR ``pr_url`` (issue #531). GitHub may
    apply the update after the command returns, so a read straight after it can still see
    the old head ``stale``: re-read the head (``_pr_head``) until it contains the recorded
    base tip ``tip`` (``_fetch`` of the remotes the publish record ``pub`` names, #650, +
    ``_have`` + ``_contains``) or ``wait_secs`` of (patchable) wall-clock time is spent.
    Returns ``(head, waited, "")`` for the first head that contains ``tip`` — ``waited`` is
    then charged to the rollup wait (``_wait_for_green(spent=waited)``) — or ``("", waited,
    why)`` to refuse: the bound ran out, or a read failed (``gh`` unreadable, a failed
    fetch, a head the fetches did not bring in, ``git merge-base`` exiting other than 0/1).
    Only a head not seen before is fetched and checked. ``wait_secs <= 0`` reads once; the
    sleeps go through ``_sleep`` and never sum past ``wait_secs``."""
    waited = 0
    seen = stale
    while True:
        head, _, why = _pr_head(pr_url)
        if not head:
            return "", waited, why
        if head != seen:
            why = _fetch(cfg, repo, pub) or _have(cfg, repo, pub, head)
            if why:
                return "", waited, why
            contains, why = _contains(repo, tip, head)
            if contains is None:
                return "", waited, why
            if contains:
                return head, waited, ""
            seen = head
        if waited >= wait_secs:
            return "", waited, (f"its update had not landed after {wait_secs}s — its head "
                                f"{head[:12]} still lacks base commit {tip[:12]}; raise "
                                "[driver] merge_wait_secs if the host is slow to apply it")
        step = min(poll_interval, wait_secs - waited)
        _sleep(step)
        waited += step


def _undo_ready(pr_url: str) -> None:
    """Return ``pr_url`` to draft (issue #462): the documented inverse of the ``gh pr
    ready`` call in ``_merge_one``, run on every path where that function declines to merge
    a PR it already readied, so a stopped wave never leaves a PR advertising a readiness no
    human granted. Its own failure is reported — never masking the real reason the wave
    stopped — but does not change the caller's already-decided non-zero return."""
    print(f"→ gh pr ready {pr_url} --undo")
    undo = subprocess.run(["gh", "pr", "ready", str(pr_url), "--undo"],
                          capture_output=True, text=True)
    if undo.returncode != 0:
        print((undo.stderr or undo.stdout).strip(), file=sys.stderr)
        print(f"!!! merge: could not return {pr_url} to draft after declining to merge it "
              "— it is left marked ready; a human must re-draft it.", file=sys.stderr)


# What clears a refusal before wave 0 (issue #839): the PR's own problem, or one whose reason
# may lie elsewhere (a failed fetch, a head missing from the checkout), which the reason names.
_AT_THE_PR = "resolve at the PR, then re-run"
_THAT = "resolve that, then re-run"


def _next(held: str | None, wave_text: str, todo: str = _AT_THE_PR) -> str:
    """What a ``_merge_one`` refusal ends with. At a wave boundary (``held`` None) the run
    stops: ``wave_text``. Before wave 0 (issue #839) the run goes on, so it says who waits
    for this PR (``held``, "<dependent> is held") and ``todo``, what clears this refusal."""
    return wave_text if held is None else f"{held}; {todo}."


def _refuse(d: Path, pr_url: str, why: str, held: str | None = None,
            todo: str = _AT_THE_PR) -> int:
    """Decline to merge ``d``'s already-readied PR (issue #531): say why, STOP (or who is held
    and what clears it, ``_next``), and undo the ready-mark (``_undo_ready``), as every other
    refusal in ``_merge_one`` does."""
    end = _next(held, "STOP: later waves are NOT run; resolve at the PR, then re-run (the run "
                      "resumes idempotently).", todo)
    print(f"\n!!! merge: {d.name} ({pr_url}) was NOT merged — {why}. {end}\n", file=sys.stderr)
    _undo_ready(pr_url)
    return 1


# The unresolved review threads of a PR, read generically (any reviewer, human or bot) by
# its URL: GraphQL `resource(url:)` takes the URL `publish.json` records, so no owner /
# repo / number has to be parsed out of it (only the host, to send the query there). The
# first comment of a thread is its remark. The host serves the threads at most 100 a page;
# `$cursor` asks for the page after one. `__typename` is the kind of account the author is
# (`User`, `Bot`, …), which a remark round reads (issue #922).
_THREADS_QUERY = """\
query($url: URI!, $cursor: String) {
  resource(url: $url) {
    ... on PullRequest {
      reviewThreads(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id isResolved isOutdated path line originalLine
          comments(first: 1) {
            nodes { body url authorAssociation author { __typename login } }
          }
        }
      }
    }
  }
}"""

# The reviews of a PR that still stand (issue #922): `latestOpinionatedReviews` keeps each
# reviewer's latest review that approved or requested changes, so a COMMENTED review — which
# a reply in a thread is stored as — does not hide an earlier CHANGES_REQUESTED, as it does
# in `latestReviews` (one entry per reviewer, whatever its state). No `writersOnly`: a change
# request from someone who cannot write to the repo holds a remark round too.
_CHANGE_REQUESTS_QUERY = """\
query($url: URI!) {
  resource(url: $url) {
    ... on PullRequest {
      latestOpinionatedReviews(first: 100) {
        pageInfo { hasNextPage }
        nodes { state author { __typename login } }
      }
    }
  }
}"""


def _merge_state(pr_url: str, wait_secs: int, *, poll_interval: int = 5) -> dict | None:
    """``gh pr view --json mergeStateStatus,reviewDecision,latestReviews`` of ``pr_url``
    (``merged._pr_view``), or None when it cannot be read. GitHub computes
    ``mergeStateStatus`` in the background, so straight after ``gh pr ready`` it can read
    ``UNKNOWN``: that read is polled through ``_sleep``, bounded by ``wait_secs`` (what the
    update and #462 rollup waits left of the ``[driver].merge_wait_secs`` budget they
    share; with none left it is read once), and a state still ``UNKNOWN`` when that is spent
    is returned as it is: not blocked by remarks."""
    waited = 0
    while True:
        info = merged._pr_view(pr_url, "mergeStateStatus,reviewDecision,latestReviews")
        if info is None or info.get("mergeStateStatus") != "UNKNOWN" or waited >= wait_secs:
            return info
        step = min(poll_interval, wait_secs - waited)
        _sleep(step)
        waited += step


def _login(node: dict) -> str:
    """The login of ``node``'s ``author``, or "" when it has none (a deleted account)."""
    author = node.get("author")
    return str(author.get("login") or "") if isinstance(author, dict) else ""


def _author_type(node: dict) -> str | None:
    """The kind of account ``node``'s ``author`` is (GraphQL ``__typename``: ``User``,
    ``Bot``, …), or None when the host gives none (a deleted account, an older answer)."""
    author = node.get("author")
    kind = author.get("__typename") if isinstance(author, dict) else None
    return kind if isinstance(kind, str) else None


def _review_threads(pr_url: str, *, every: bool = False) -> list[dict] | None:
    """PR ``pr_url``'s UNRESOLVED review threads (``gh api graphql``), one dict per thread
    — ``id``, ``path``, ``line``, ``outdated``, ``body``, ``author``, ``url``,
    ``association`` (the ``authorAssociation`` of its first comment, issue #921) and
    ``author_type`` (the kind of account that comment's author is, issue #922) — or None when
    a query fails or its answer cannot be read, whatever earlier pages held: None means
    unknown, and a list always means all of them. ``every`` (issue #923) keeps the resolved
    ones too: every thread the PR still has, the list that shows a thread gone. So it reads
    each page strictly: an answer that carries any GraphQL ``errors`` (``gh`` can exit 0 on
    a partial one), a page with no ``hasNextPage`` to say whether more follow, or a thread
    with no id is None too, never a list that leaves a thread out. It never raises, because
    it runs while the PR is still marked ready. Every page is read, each one asked for with
    the end cursor of
    the page before it: an unresolved thread can sit behind a full page of resolved ones. A
    next page claimed with no cursor, or with one already followed, cannot be read to the
    end, so that is None too, never an endless read. An outdated thread has no ``line`` (it
    is ``null`` once the code under it changed), so its ``originalLine`` is reported; a
    thread on a whole file has neither.

    Every query goes to the host in ``pr_url``: ``gh pr`` commands take the host from the
    URL, but ``gh api`` asks ``gh``'s default host unless ``--hostname`` says otherwise, and
    a PR on another host does not resolve there. A URL with no host to ask is None too."""
    threads: list[dict] = []
    cursor = None
    followed: set[str] = set()
    try:
        host = urlsplit(pr_url).hostname
        if not host:
            return None
        while True:
            cmd = ["gh", "api", "graphql", "--hostname", host,
                   "-f", f"query={_THREADS_QUERY}", "-f", f"url={pr_url}"]
            if cursor:
                cmd += ["-f", f"cursor={cursor}"]
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                return None
            answer = json.loads(r.stdout or "")
            conn = answer["data"]["resource"]["reviewThreads"]
            if every and (answer.get("errors") or not isinstance(conn["nodes"], list)
                          or not isinstance(conn["pageInfo"].get("hasNextPage"), bool)
                          or not all(isinstance(t, dict) and isinstance(t.get("id"), str)
                                     and t["id"] for t in conn["nodes"])):
                return None
            for t in conn["nodes"]:
                if t.get("isResolved") and not every:
                    continue
                first = ((t.get("comments") or {}).get("nodes") or [{}])[0] or {}
                line = t.get("line")
                threads.append({
                    "id": t.get("id"),
                    "path": t.get("path"),
                    "line": line if line is not None else t.get("originalLine"),
                    "outdated": bool(t.get("isOutdated")),
                    "body": first.get("body") or "",
                    "author": _login(first),
                    "url": first.get("url") or "",
                    # Issue #921: the first comment's author's relation to the repo, as
                    # the host reports it (OWNER, MEMBER, COLLABORATOR, CONTRIBUTOR, …),
                    # or None when it gave none. Kept for the reader of the file; no
                    # remark round decides on it (issue #922).
                    "association": (first.get("authorAssociation")
                                    if isinstance(first.get("authorAssociation"), str)
                                    else None),
                    # Issue #922: a remark round opens only for a thread whose author the
                    # host reports as a Bot and `[driver].review_bots` lists.
                    "author_type": _author_type(first),
                })
            more, cursor = conn["pageInfo"].get("hasNextPage"), conn["pageInfo"].get("endCursor")
            if not more:
                return threads
            if not isinstance(cursor, str) or not cursor or cursor in followed:
                return None
            followed.add(cursor)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # A URL that cannot be parsed, `gh` missing, or an answer that is not the shape the
        # query asks for.
        return None


def _standing_review(node: object) -> tuple[str, dict] | None:
    """``(state, {"login", "type"})`` of one ``latestOpinionatedReviews`` node, or None when
    it cannot be read: not an object, a ``state`` that is not a string, no ``author``, or an
    author that is neither null (a deleted account: ``login`` "", ``type`` None) nor an
    object with a string ``login`` and ``__typename`` — the fields the query asks for."""
    if not (isinstance(node, dict) and isinstance(node.get("state"), str)
            and "author" in node):
        return None
    author = node["author"]
    if author is None:
        return node["state"], {"login": "", "type": None}
    if not (isinstance(author, dict) and isinstance(author.get("login"), str)
            and isinstance(author.get("__typename"), str)):
        return None
    return node["state"], {"login": author["login"], "type": author["__typename"]}


def change_requests(pr_url: str) -> list[dict] | None:
    """The change requests that still stand on PR ``pr_url`` (issue #922): one
    ``{"login", "type"}`` per CHANGES_REQUESTED review in its ``latestOpinionatedReviews``
    (``login`` "" for a deleted account, ``type`` its ``__typename`` or None), read with
    ``gh api graphql`` on the host in ``pr_url`` as :func:`_review_threads` reads the threads.
    ``[]`` when none stands. None when it is unknown: the query fails, its answer cannot be
    read (``nodes`` not a list, or any node :func:`_standing_review` cannot read, whatever its
    state may have been), or it reports a next page, which this does not follow — never
    "none".

    Only a remark round asks (``remark_round.open_round``, at its hold, and nowhere before
    it), so a merge with rounds off makes no such call; ``_remarks_block`` and the
    ``merge-remarks.json`` it writes go on reading ``latestReviews``. Never raises."""
    try:
        host = urlsplit(pr_url).hostname
        if not host:
            return None
        r = subprocess.run(["gh", "api", "graphql", "--hostname", host,
                            "-f", f"query={_CHANGE_REQUESTS_QUERY}", "-f", f"url={pr_url}"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return None
        conn = json.loads(r.stdout or "")["data"]["resource"]["latestOpinionatedReviews"]
        if conn["pageInfo"].get("hasNextPage") is not False:
            return None
        nodes = conn["nodes"]
        if not isinstance(nodes, list):
            return None
        read = [_standing_review(n) for n in nodes]
        if any(x is None for x in read):
            return None
        return [who for st, who in read if st == "CHANGES_REQUESTED"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _remarks_block(d: Path, pr_url: str, wait_secs: int, merge_error: str) -> str:
    """Why ``pr_url``'s failed ``gh pr merge`` (its error: ``merge_error``) is a block by
    review remarks, or "" when it is not one this can name (issue #838). Only a ``BLOCKED``
    merge state is looked into; one that could not be read or stayed ``UNKNOWN`` is reported
    on stderr, so "not blocked by remarks" and "not checked" can be told apart. A block with
    no unresolved thread and no CHANGES_REQUESTED review (a required approval still missing,
    a ruleset) returns "" so the caller keeps its generic refusal. When it is a remarks
    block, the threads and the reviews requesting changes are written to
    ``d/merge-remarks.json`` and the reason names each thread's path:line. ``_merge_one``
    removes that file when an attempt starts, so it only ever names the remarks the attempt
    that wrote it stopped on.

    The named block is an inference: ``BLOCKED`` does not say which of the host's rules
    blocks the merge, and this does not read them, so a PR short of an approval that also
    has an open thread is named as blocked by the thread. The reason therefore shows the
    PR's ``reviewDecision``, and the file records it as ``reviewDecision`` (``""`` when the
    host reports none) beside ``merge_error``, for a reader to check the block against.

    In that file ``threads`` is a list when the threads were read (``[]``: there are none)
    and ``null`` when they could not be, beside a review requesting changes: unknown, so
    nothing reading the file may take it for none. ``changes_requested_by`` holds the
    reviewers' logins (``""`` for one with no account any more, as a thread's ``author``
    does), and is empty when only ``reviewDecision`` says changes were requested. The file
    appears in one step (``leaves._replace_record``), so a write that fails or dies part-way
    leaves no file, never a torn one. Whichever way this ends the caller still has the PR to
    return to draft, so a file that cannot be written is reported in the reason, not raised."""
    info = _merge_state(pr_url, wait_secs) or {}
    status = info.get("mergeStateStatus")
    if status != "BLOCKED":
        if status in (None, "UNKNOWN"):
            seen = "still UNKNOWN" if status else "unreadable (`gh pr view`)"
            print(f"   merge: the merge state of {pr_url} is {seen}, so it was not checked for "
                  "review remarks", file=sys.stderr)
        return ""
    threads = _review_threads(pr_url)
    decision = info.get("reviewDecision")
    decision = decision if isinstance(decision, str) else ""
    reviews = info.get("latestReviews")
    changes = sorted({_login(r) for r in (reviews if isinstance(reviews, list) else [])
                      if isinstance(r, dict) and r.get("state") == "CHANGES_REQUESTED"})
    requested = bool(changes) or decision == "CHANGES_REQUESTED"
    if not threads and not requested:
        if threads is None:
            print(f"   merge: {pr_url} is BLOCKED, and its review threads could not be read "
                  "(`gh api graphql`)", file=sys.stderr)
        return ""
    try:
        leaves._replace_record(d / state.MERGE_REMARKS, json.dumps({
            "pr_url": pr_url,
            "mergeStateStatus": "BLOCKED",
            "reviewDecision": decision,
            "merge_error": merge_error,
            "threads": threads,
            "changes_requested_by": changes,
        }, indent=2) + "\n")
        written = f"The remarks are written to {d / state.MERGE_REMARKS}"
    except OSError as e:
        written = f"The remarks could not be written to {d / state.MERGE_REMARKS} ({e})"
    parts = []
    if threads:
        where = "; ".join(f"{t['path']}{'' if t['line'] is None else ':' + str(t['line'])}"
                          f"{' (outdated)' if t['outdated'] else ''} by {t['author'] or '?'}"
                          for t in threads)
        parts.append(f"{len(threads)} unresolved review thread(s) — {where}")
    if requested:
        who = ", ".join(login or "?" for login in changes) or "?"
        parts.append(f"a CHANGES_REQUESTED review by {who}")
    unread = ("" if threads is not None else " Its review threads could not be read (`gh api "
              "graphql`), so there may be unresolved ones too.")
    return (f"the host blocks its merge: it is blocked by {' and by '.join(parts)}. "
            f"reviewDecision: {decision or 'none'}.{unread} {written}")


# -- a remark round's replies and its end (issue #923) ------------------------------------

# One review thread, by its node id: the PR it is on, whether the host reports it resolved,
# and every comment on it, page by page under `_review_threads`' paging rule. Each comment's
# author is read as `_THREADS_QUERY` reads a thread's first one. A thread the host no longer
# finds comes back as a null `node`.
_THREAD_COMMENTS_QUERY = """\
query($id: ID!, $cursor: String) {
  node(id: $id) {
    ... on PullRequestReviewThread {
      isResolved
      pullRequest { url }
      comments(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { body author { __typename login } }
      }
    }
  }
}"""

# The account our replies are posted as: the authenticated `gh` user on the PR's host, by
# its login and its kind (`User`, `Bot`).
_VIEWER_QUERY = "query { viewer { login __typename } }"

# The two mutations. Each asks for what shows it took effect (the new comment's id, the
# thread's `isResolved`); an answer without it counts as a failed call.
_REPLY_MUTATION = """\
mutation($thread: ID!, $body: String!) {
  addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: $thread, body: $body}) {
    comment { id }
  }
}"""

_RESOLVE_MUTATION = """\
mutation($thread: ID!) {
  resolveReviewThread(input: {threadId: $thread}) { thread { id isResolved } }
}"""

# How often the end-of-round check reads a PR again while it still reads OPEN after its merge.
_END_POLL = 5


def _ask(host: str, query: str, **fields: str) -> tuple[int | None, dict | None, str]:
    """One ``gh api graphql`` call on ``host`` (``--hostname``, as :func:`_review_threads`
    sends its queries): ``(exit code, answer, said)``. ``answer`` is ``gh``'s stdout read as a
    JSON object whatever it exited with (``gh`` prints an answer carrying GraphQL ``errors``
    and exits 1, or 0), or None; ``said`` is its last line on stderr, for a message. The exit
    code is None when ``gh`` could not run at all. Never raises."""
    cmd = ["gh", "api", "graphql", "--hostname", host, "-f", f"query={query}"]
    for k, v in fields.items():
        cmd += ["-f", f"{k}={v}"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
    except OSError as exc:
        return None, None, f"`gh` could not run ({exc})"
    try:
        answer = json.loads(r.stdout or "")
    except ValueError:
        answer = None
    said = (r.stderr or "").strip().splitlines()
    return (r.returncode, answer if isinstance(answer, dict) else None,
            said[-1] if said else ((r.stdout or "").strip()[:200] or "no output"))


def _errors(answer: dict | None) -> str:
    """The first GraphQL error ``answer`` carries, as text, or "" when it carries none."""
    errors = (answer or {}).get("errors")
    if not errors:
        return ""
    first = errors[0] if isinstance(errors, list) else errors
    return str(first.get("message") if isinstance(first, dict) else first)[:200] or "?"


def _field(data: object, *path: str) -> object:
    """``data[path[0]][path[1]]…``, or None where the answer stops short of it."""
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _answered(rc: int | None, answer: dict | None, said: str) -> tuple[dict | None, str]:
    """One :func:`_ask` answer, read: ``(data, "")``, or ``(None, why)`` when the call failed
    — ``gh`` exiting non-zero OR an answer carrying GraphQL ``errors`` (either one), or an
    answer with no ``data`` object. The caller still checks that ``data`` holds what it asked
    for."""
    if rc is None:
        return None, said
    if rc != 0:
        return None, f"`gh api graphql` exited {rc} ({_errors(answer) or said})"
    if answer is None:
        return None, f"the answer is not JSON ({said})"
    if _errors(answer):
        return None, f"the answer carries GraphQL errors ({_errors(answer)})"
    data = answer.get("data")
    if not isinstance(data, dict):
        return None, "the answer carries no `data`"
    return data, ""


def _graphql(host: str, query: str, **fields: str) -> tuple[dict | None, str]:
    """One call through :func:`_ask`, read by :func:`_answered`."""
    return _answered(*_ask(host, query, **fields))


def _gone(answer: dict | None) -> bool:
    """Whether ``answer``, a :data:`_THREAD_COMMENTS_QUERY` read, says the host finds no such
    thread: its ``node`` is null, with no GraphQL error or only NOT_FOUND ones (GitHub's answer
    for an id that resolves to nothing — and for one the `gh` account may not see, so
    :func:`_still_listed` decides whether it is gone). Any other error is not that."""
    data = (answer or {}).get("data")
    if not (isinstance(data, dict) and "node" in data and data["node"] is None):
        return False
    errors = answer.get("errors")
    return not errors or (isinstance(errors, list) and all(
        isinstance(e, dict) and e.get("type") == "NOT_FOUND" for e in errors))


def _still_listed(pr_url: str, tid: str, rc: int, answer: dict | None) -> str:
    """"" when review thread ``tid``, whose node read found nothing (:func:`_gone`, ``gh``
    exiting ``rc`` with ``answer``), is shown gone from PR ``pr_url``; else why that is not
    shown. The node read alone never shows it: GitHub answers NOT_FOUND for an id the `gh`
    account may not see as well. So the PR's whole thread list is read (:func:`_review_threads`
    with ``every``: resolved threads included, every page, and only answers of the shape
    asked for — no GraphQL error, a ``hasNextPage`` on each page, an id on every thread) and
    must not list ``tid``. A list that cannot be read so, or that lists it, fails closed."""
    said = (f"the host answered that it finds no such thread (`gh api graphql` exited {rc}"
            f"{f': {_errors(answer)}' if _errors(answer) else ''})")
    listed = _review_threads(pr_url, every=True)
    if listed is None:
        return (f"{said}, and the PR's whole thread list could not be read to the end, with "
                "an id on every thread and no error, to show that it is gone")
    if any(t.get("id") == tid for t in listed):
        return (f"{said}, yet the PR still lists it, so the `gh` account may only be unable "
                "to see it")
    return ""


def _viewer(host: str) -> tuple[str, str, str]:
    """The account of the authenticated ``gh`` user on ``host`` (GraphQL ``viewer``), which our
    replies are posted as: ``(login, kind, "")``, ``kind`` its ``__typename``. ``("", "",
    why)`` when it cannot be read, or names a login no comment could be matched against
    (``remark_round._bare`` of it is "")."""
    data, why = _graphql(host, _VIEWER_QUERY)
    login, kind = _field(data, "viewer", "login"), _field(data, "viewer", "__typename")
    if (isinstance(login, str) and remark_round._bare(login) and isinstance(kind, str)
            and kind):
        return login, kind, ""
    return "", "", why or "the answer names no login and account kind"


def _thread_state(pr_url: str, host: str, tid: str, sha: str, viewer: tuple[str, str],
                  bots: set[str]) -> tuple[dict | None, str]:
    """Review thread ``tid`` of PR ``pr_url`` (on ``host``) as the host shows it, for round
    commit ``sha``, whatever the round's record says. Every comment on it is read first, page
    by page, under :func:`_review_threads`' paging rule.

    ``({"gone": True}, "")`` when the host no longer has it: its read finds no such thread
    (:func:`_gone`) and that is shown (:func:`_still_listed`). ``({"on": url}, "")`` when the
    host shows it on another PR than ``pr_url`` (its ``pullRequest``), read no further: no
    thread of another PR is this round's to answer. Otherwise
    ``({"resolved": …, "ours": …, "person": …}, "")``: whether the host reports it resolved;
    whether it holds our reply — a comment whose text ends with exactly `` (addressed in
    <sha>)`` and whose author is ``viewer`` (``(login, kind)``: ``remark_round._bare`` of both
    logins equal, and the same ``__typename``); and the login of the first comment on it that
    is neither ours nor a listed review bot's (``remark_round._is_bot``), or None. Ours is
    told first, so our reply is never skipped as a bot's, even when the viewer's login is a
    listed one; a comment ending in our suffix by anyone else, a listed bot included, is a
    person's. ``(None, why)`` when that cannot be told: a call that failed or carried any
    other error, a thread not found that is not shown gone, an answer of another shape, or a
    next page that cannot be read to the end — claimed with no cursor, or with one already
    followed (never an endless read)."""
    suffix = f" (addressed in {sha})"
    me, my_kind = remark_round._bare(viewer[0]), viewer[1]
    cursor: str | None = None
    followed: set[str] = set()
    unread = "its comments could not be read"
    ours = False
    person: str | None = None
    while True:
        fields = {"id": tid, **({"cursor": cursor} if cursor else {})}
        rc, answer, said = _ask(host, _THREAD_COMMENTS_QUERY, **fields)
        if rc is not None and _gone(answer):
            why = _still_listed(pr_url, tid, rc, answer)
            return (None, f"{unread}: {why}") if why else ({"gone": True}, "")
        data, why = _answered(rc, answer, said)
        if why:
            return None, f"{unread}: {why}"
        node = _field(data, "node")
        on = _field(node, "pullRequest", "url")
        resolved = _field(node, "isResolved")
        nodes = _field(node, "comments", "nodes")
        more = _field(node, "comments", "pageInfo", "hasNextPage")
        if not (isinstance(on, str) and isinstance(resolved, bool) and isinstance(nodes, list)
                and isinstance(more, bool)):
            return None, f"{unread}: the answer is not the shape asked for"
        if on != pr_url:
            return {"on": on}, ""
        for c in nodes:
            body = _field(c, "body")
            if not isinstance(body, str):
                return None, f"{unread}: a comment on it has no text to read"
            author = _field(c, "author")
            login = author.get("login") if isinstance(author, dict) else None
            kind = author.get("__typename") if isinstance(author, dict) else None
            signed = body.endswith(suffix)
            if (signed and isinstance(login, str) and remark_round._bare(login) == me
                    and kind == my_kind):
                ours = True
            elif not signed and remark_round._is_bot(login, kind, bots):
                continue
            elif person is None:
                person = login if isinstance(login, str) and login else "a deleted account"
        if not more:
            return {"resolved": resolved, "ours": ours, "person": person}, ""
        cursor = _field(node, "comments", "pageInfo", "endCursor")
        if not isinstance(cursor, str) or not cursor or cursor in followed:
            return None, (f"{unread} to the end: a next page with no cursor, or with one "
                          "already followed")
        followed.add(cursor)


def _holds(cfg: Config, rec: dict | None, what: str, head: str, commit: str,
           fetch: Callable[[Path], str]) -> str:
    """"" when ``head``, the commit the host names as the PR's ``what`` (its head, or the head
    it merged), contains commit ``commit`` (#923); else why not. Equal shas need no git;
    otherwise ``git merge-base --is-ancestor`` decides (``_contains``) in the checkout publish
    record ``rec`` names, once ``fetch(repo)`` has brought the commits in ("" or why not). A
    head the host names that is not a commit sha (a branch name, say) is no head, before
    anything is fetched: git would read it as a ref of the checkout's own."""
    if not head:
        return f"the host names no {what}"
    if not remark_round._SHA.fullmatch(head):
        return f"the host names its {what} as {head!r}, which is not a commit sha"
    if head == commit:
        return ""
    repo_spec = rec.get("repo") if isinstance(rec, dict) else None
    if not repo_spec:
        return (f"its publish record names no repo, so there is no checkout to check its {what} "
                f"{head} for {commit} in")
    repo = publish._checkout_path(cfg, repo_spec)
    why = fetch(repo)
    if why:
        return why
    contains, why = _contains(repo, commit, head)
    if contains is None:
        return why
    return "" if contains else f"its {what} {head} does not contain {commit}"


def _round_commit(rec: dict, pub: dict | None) -> tuple[str, str, str]:
    """The commit a bundle's remark round ``rec`` put on its PR (#923, B), with ``pub`` its
    ``publish.json`` (None when it cannot be read): ``(commit, sha, "")``. Both records must
    name the same PR (``pr_url``), as the round's publish requires them to
    (``publish._publish_round``): the replies go to the round's PR and the merge to the one
    ``pub`` names, so records that name two PRs would answer one and merge the other. ``sha``
    is the round commit its replies name, read from ONE place, its ``pushed`` entry
    (``remark_round.pushed_entry``, the record #922 writes first), and ``pub``'s
    ``round_commits`` must end in it too. A round that changed nothing (``no-change``) has no
    ``sha``: ``commit`` is then its ``pinned_head``, which the PR head must hold. ``("", "",
    why)`` when the records cannot say, or disagree."""
    url = rec.get("pr_url")
    named = pub.get("pr_url") if isinstance(pub, dict) else None
    if not (isinstance(url, str) and url and named == url):
        return "", "", (f"publish.json's `pr_url` {named!r} is not the round's {url!r} in "
                        f"{remark_round.RECORD}, so the two records disagree about which PR "
                        "holds the round: its replies would go to one PR and its merge to the "
                        "other. Check at the host which PR holds the round's commit, make both "
                        "records name it, then re-run")
    entry, bad = remark_round.pushed_entry(rec)
    if entry is None:
        return "", "", bad or f"{remark_round.RECORD} has no `{remark_round.PUSHED}` entry"
    n = rec.get("rounds", "?")
    if entry == remark_round.NO_CHANGE:
        pinned = remark_round._pinned(rec)
        if not pinned:
            return "", "", (f"{remark_round.RECORD} names no usable `pinned_head` for round "
                            f"{n}, which changed nothing, so there is no commit to check its "
                            "PR for")
        return pinned, "", ""
    commits = pub.get("round_commits") if isinstance(pub, dict) else None
    last = commits[-1] if isinstance(commits, list) and commits else None
    if last != entry:
        ends = (f"ends in {last}" if isinstance(last, str) and last
                else "is empty or absent")
        return "", "", (f"{remark_round.RECORD}'s `{remark_round.PUSHED}[\"{n}\"]` names "
                        f"{entry}, but publish.json's `round_commits` {ends}, so the two "
                        "records disagree about what the PR holds. Record the commit by hand, "
                        f"as the round's publish line said (append \"{entry}\" to "
                        "`round_commits` in publish.json), then re-run")
    return entry, entry, ""


def _judge(threads: list[tuple[str, dict]],
           sha: str) -> tuple[list[tuple[str, dict, str]], str, str]:
    """What the reply step does with each thread of the current round (#923, C), judged from
    the record alone before any call: the one reading that the step (:func:`_round_replies`)
    and a dry run's plan of it (:func:`_round_plan`) both use. ``sha`` is the round commit, ""
    for a round that changed nothing.

    ``(plan, "", "")``: one ``(thread id, entry, act)`` per thread, in the order given.
    ``"act"`` — an ``open`` thread whose verdict is ``addressed``, in a round that pushed a
    commit, or one recorded ``replied:<sha>`` — is read on the host, then replied on and
    resolved as that shows. ``"decline"`` — any other ``open`` thread whose verdict is
    addressed, held or declined — is recorded ``declined`` with no call. ``"done"`` —
    ``resolved:<sha>``, ``resolved-elsewhere`` or ``declined`` — gets no call. Or ``(plan so
    far, thread id, why)`` for the first thread the step stops on, with nothing posted on this
    PR: a verdict or status it does not know (``replied:`` or ``resolved:`` with another sha
    among them), or a thread it would reply on whose reply text is empty."""
    plan: list[tuple[str, dict, str]] = []
    mine = f"{remark_round.REPLIED}:{sha}"
    finished = f"{remark_round.RESOLVED}:{sha}"
    for tid, e in threads:
        status, verdict = e.get("status"), e.get("verdict")
        if sha and ((status == remark_round.OPEN and verdict == "addressed") or status == mine):
            reply = e.get("reply")
            if not (isinstance(reply, str) and reply.strip()):
                return plan, tid, (f"its reply in {remark_round.RECORD} is empty, so there is "
                                   "nothing to post; nothing was posted on this PR. Write the "
                                   "reply into the record, then re-run")
            plan.append((tid, e, "act"))
        elif status == remark_round.OPEN:
            if verdict not in ("addressed", "held", "declined"):
                return plan, tid, (f"its verdict in {remark_round.RECORD} is {verdict!r}, none "
                                   "of addressed / held / declined, so nothing more is posted "
                                   "on this PR this run")
            plan.append((tid, e, "decline"))
        elif (sha and status == finished) or status in (remark_round.RESOLVED_ELSEWHERE,
                                                         remark_round.DECLINED):
            plan.append((tid, e, "done"))
        else:
            return plan, tid, (f"its status in {remark_round.RECORD} is {status!r}, which this "
                               "round's merge step does not act on, so nothing more is posted "
                               "on this PR this run")
    return plan, "", ""


def _round_replies(cfg: Config, d: Path, pr_url: str, *,
                   held: str | None) -> tuple[str, str, dict | None]:
    """Reply on and resolve the review threads bundle ``d``'s published remark round
    addressed (issue #923). Returns ``(step, commit, read)``: ``"go"`` to go on to the merge
    gates; ``"merged"`` when the PR already reads MERGED (nothing posted: the end-of-round
    check comes next, :func:`_round_end`, on ``read``, the host's answer); ``"queued"`` when the
    record has a :data:`remark_round.MERGE_REQUESTED` entry and the PR reads OPEN (that
    check's wait only, on ``read``: no reply step, no second ``gh pr merge``); or ``"stop"``
    after a refusal it has printed. A refusal is a plain stop through ``_next``: the PR is
    still the draft #838's refusal left, with no ready-mark to undo. ``commit`` is the commit
    every later head read must hold (:func:`_round_commit`).

    Before anything is posted (B): the round commit, from the records, which must name the
    same PR (:func:`_round_commit`); a host in the PR's URL; then one ``gh pr view``
    (``merged._pr_view``) for the PR's state, head and base:
    MERGED returns ``"merged"``, CLOSED or a read that fails stops; the record's threads must
    be readable (a record that cannot say which threads the round has stops, never "nothing
    to do"); and the head must hold ``commit``. Then (C) every thread of the current round
    (``remark_round.reply_threads``, in thread-id order, whatever its status) is judged by
    :func:`_judge`, as a dry run's plan judges it, still with no call that changes anything:
    ``open`` by its verdict (``addressed`` acts in a round that pushed a commit; ``held`` /
    ``declined``, or any thread of a ``no-change`` round, is recorded ``declined``);
    ``replied:<sha>`` acts again (the host decides whether the reply is there);
    ``resolved:<sha>``, ``resolved-elsewhere`` and ``declined`` get no call; any other status,
    or a reply to post that is empty, stops, nothing more posted on this PR. Each thread that
    acts is read on the host (:func:`_thread_state`, the ``gh`` viewer read once first): a
    read that cannot be finished stops the step, and so does a thread the host shows on
    another PR, or a person's comment on a thread the host shows unresolved — a person's
    word there is the human's to answer, and once the human resolves the thread at the PR
    that resolve is the answer. Only then, thread by thread: gone, or resolved with no reply
    of ours (a person's comment on it or not), gets no call and is recorded
    ``resolved-elsewhere``; our reply there is recorded ``replied:<sha>`` and is not posted
    again; otherwise our reply is posted as one ``addPullRequestReviewThreadReply`` of
    ``<reply> (addressed in <sha>)``, recorded ``replied:<sha>``; then one
    ``resolveReviewThread`` unless the host shows it resolved already, recorded
    ``resolved:<sha>``. Each record is written before the next call. The first call that fails
    (``gh`` non-zero, GraphQL ``errors``, or an answer that does not show the change), or
    record write that fails, stops the step; the threads after it stay as they are for the
    re-run."""
    rec = remark_round.read(d) or {}
    n = rec.get("rounds", "?")
    record = d / remark_round.RECORD
    named = [""]        # the round's commit, once the records have named it

    def stop(why: str, tid: str = "") -> tuple[str, str, None]:
        end = _next(held, "STOP: later waves are NOT run; resolve that, then re-run (the run "
                          "resumes idempotently).", _THAT)
        print(f"\n!!! merge: {d.name} ({pr_url}) was NOT merged — remark round {n}"
              f"{f' ({named[0]})' if named[0] else ''}{f', thread {tid}' if tid else ''}: "
              f"{why}. {end}\n", file=sys.stderr)
        return "stop", "", None

    def write(tid: str, done: str) -> bool:
        try:
            remark_round._write(record, rec)
        except OSError as exc:
            stop(f"{done}, but writing {record} failed ({exc}); nothing more was posted, and "
                 "a re-run reads the thread's comments before it posts anything", tid)
            return False
        return True

    pub = publish._publish_record(d)
    commit, sha, why = _round_commit(rec, pub)
    if why:
        return stop(f"{why}. Nothing was posted")
    named[0] = (f"round commit {sha}" if sha else
                f"it changed nothing; its PR must hold pinned_head {commit}")
    try:
        host = urlsplit(pr_url).hostname
    except ValueError:
        host = None
    if not host:
        return stop("its PR URL names no host to reply on; nothing was posted")
    info = merged._pr_view(pr_url, "state,headRefOid,baseRefName")
    st = info.get("state") if info else None
    head = info.get("headRefOid") if info else None
    head = head if isinstance(head, str) else ""
    queued = remark_round.MERGE_REQUESTED in rec
    if st == "MERGED":
        print(f"   merge: {d.name} ({pr_url}) already reads MERGED — nothing is posted for "
              f"remark round {n} and its thread records stay as they are; checking that it "
              f"merged into its target base with {commit}")
        return "merged", commit, info
    if not isinstance(st, str):
        return stop("its PR's state could not be read (`gh pr view`); nothing was posted")
    if st != "OPEN":
        way = (f" Its `{remark_round.MERGE_REQUESTED}` entry stays in {remark_round.RECORD}: "
               "reopen the PR, or remove the entry once the PR is closed for good"
               if queued else "")
        return stop(f"its PR reads {st}, not OPEN; nothing was posted.{way}")
    threads, unreadable = remark_round.reply_threads(rec)
    if queued:
        entry = rec.get(remark_round.MERGE_REQUESTED)
        # Read whole or not, the entry means wait; one that is not whole for this round (its
        # `round`, a commit `head`, a `date`) may be stale, and the line says so.
        ok = remark_round.requested_entry(rec) is not None
        done = {remark_round.RESOLVED_ELSEWHERE, remark_round.DECLINED,
                *([f"{remark_round.RESOLVED}:{sha}"] if sha else [])}
        # str(): a status that is no string (a list, say) is not done, and never a crash.
        left = [tid for tid, e in threads or () if str(e.get("status")) not in done]
        print(f"   merge: {d.name} ({pr_url}) — its merge was requested "
              f"(`{remark_round.MERGE_REQUESTED}` in {remark_round.RECORD}), so this run only "
              "waits for the PR to read MERGED: no reply step, no second `gh pr merge`, and "
              "its ready-mark stays"
              + ("" if ok else f". The entry, {json.dumps(entry)}, is not a whole request for "
                               f"round {n} (its `round`, a commit `head` and a `date`); it "
                               "still counts, so remove it if it is stale")
              + (f". Thread(s) {', '.join(left)} of the round are not resolved, resolved "
                 f"elsewhere or declined; nothing is posted on them this run" if left else "")
              + (f". Its threads cannot be read ({unreadable}); nothing is posted on them this "
                 "run" if threads is None else ""),
              file=sys.stderr)
        return "queued", commit, info
    if threads is None:
        # A record whose threads cannot be read never says "nothing to do": which thread to
        # answer, and whether every one is answered, is unknown, so the merge is held.
        return stop(f"its threads in {remark_round.RECORD} cannot be read — {unreadable} — so "
                    "which of them to reply on cannot be told; nothing was posted. Correct the "
                    "record, then re-run")
    ref = integrate._published_ref(d)       # the fetch `_base_read` makes, then `_have`
    why = _holds(cfg, pub, "head", head, commit,
                 lambda repo: _fetch(cfg, repo, ref) or _have(cfg, repo, ref, head))
    if why:
        return stop(f"{why}; nothing was posted")

    # Judged first, with nothing posted: a status this step does not know, a verdict it does
    # not know, a reply with no text, a thread that cannot be read, or a person's comment on
    # an unresolved thread stops it before any call that changes anything.
    plan, tid, why = _judge(threads, sha)
    if why:
        return stop(why, tid)
    mine = f"{remark_round.REPLIED}:{sha}"
    finished = f"{remark_round.RESOLVED}:{sha}"
    seen: dict[str, dict] = {}
    if any(act == "act" for _t, _e, act in plan):
        login, kind, why = _viewer(host)
        if not login:
            return stop(f"the `gh` account on {host} could not be read ({why}), so our reply "
                        "cannot be told from anyone else's; nothing was posted")
        bots = remark_round._bots(cfg)
        for tid, _e, act in plan:
            if act != "act":
                continue
            where, why = _thread_state(pr_url, host, tid, sha, (login, kind), bots)
            if where is None:
                return stop(f"{why}, so it is not shown that our reply is not on it; nothing "
                            "was posted", tid)
            if "on" in where:       # any other PR URL, "" included, is not this one
                return stop(f"the host shows it on {where['on'] or 'a PR with an empty URL'}, "
                            f"not on {pr_url}, the PR both records name, so it is not this "
                            "round's to answer; no call was made and nothing was posted. Check "
                            f"the round's `threads` in {remark_round.RECORD}, and both records' "
                            "`pr_url`, against the PR at the host, then re-run", tid)
            if where.get("person") and not where.get("resolved"):
                # A thread the host shows resolved goes on below, a person's comment on it or
                # not: whoever resolved it gave the answer.
                return stop(f"a comment on it is by {where['person']} and is neither a listed "
                            f"review bot's nor our reply (by {login}, ending in \" (addressed "
                            f"in {sha})\"), and the host shows the thread unresolved: a "
                            "person's word in the thread is the human's to answer at the PR. "
                            "No call was made on it and nothing was posted. Answer it and "
                            "resolve the thread at the PR: a re-run then records it "
                            f"{remark_round.RESOLVED_ELSEWHERE}, with no call, and goes on", tid)
            seen[tid] = where

    for tid, e, act in plan:
        if act == "done":
            continue
        if act == "decline":
            e["status"] = remark_round.DECLINED
            if not write(tid, "it was recorded declined"):
                return "stop", "", None
            print(f"   merge: thread {tid} of {pr_url} — verdict {e.get('verdict')}: no reply, "
                  f"no resolve (recorded {remark_round.DECLINED})")
            continue
        where = seen[tid]
        if where.get("gone") or (where["resolved"] and not where["ours"]):
            said = "no longer finds it" if where.get("gone") else "reports it resolved"
            e["status"] = remark_round.RESOLVED_ELSEWHERE
            if not write(tid, f"the host {said}"):
                return "stop", "", None
            print(f"   merge: thread {tid} of {pr_url} — the host {said}; no call (recorded "
                  f"{remark_round.RESOLVED_ELSEWHERE})")
            continue
        if where["ours"]:
            if e.get("status") != mine:
                e["status"] = mine
                if not write(tid, "our reply was found on the host"):
                    return "stop", "", None
                print(f"   merge: thread {tid} of {pr_url} already holds our reply naming "
                      f"{sha} — not posted again")
        else:
            if e.get("status") == mine:
                # The record says replied and the host shows no reply of ours (it was
                # deleted): the host decides, so the record says what it shows until the
                # reply is posted again.
                e["status"] = remark_round.OPEN
                if not write(tid, "the host shows no reply of ours on it"):
                    return "stop", "", None
                print(f"   merge: thread {tid} of {pr_url} — {remark_round.RECORD} said it was "
                      "replied to, but the host shows no reply of ours; posting it again")
            print(f"→ gh api graphql addPullRequestReviewThreadReply {tid}")
            data, why = _graphql(host, _REPLY_MUTATION, thread=tid,
                                 body=f"{e['reply']} (addressed in {sha})")    # `_judge` read it
            cid = _field(data, "addPullRequestReviewThreadReply", "comment", "id")
            if not why and not (isinstance(cid, str) and cid):
                why = "the answer names no comment it posted"
            if why:
                return stop(f"the reply failed ({why}); it stays {e.get('status')}, nothing "
                            "more was posted, and a re-run reads its comments before it posts "
                            "again", tid)
            e["status"] = mine
            if not write(tid, "our reply was posted"):
                return "stop", "", None
        if where["resolved"]:
            # Our reply is there and the thread is resolved: we resolved it, and the write
            # after that failed. No call; the record now says so.
            e["status"] = finished
            if not write(tid, "the host shows it resolved with our reply"):
                return "stop", "", None
            print(f"   merge: thread {tid} of {pr_url} — resolved with our reply; no call "
                  f"(recorded {finished})")
            continue
        print(f"→ gh api graphql resolveReviewThread {tid}")
        data, why = _graphql(host, _RESOLVE_MUTATION, thread=tid)
        if not why and _field(data, "resolveReviewThread", "thread", "isResolved") is not True:
            why = "the answer does not show the thread resolved"
        if why:
            return stop(f"our reply is on it, and the resolve failed ({why}); it stays {mine}",
                        tid)
        e["status"] = finished
        if not write(tid, "it was resolved"):
            return "stop", "", None
    return "go", commit, info


def _merged_holds(cfg: Config, pub: dict | None, pr_url: str, commit: str, head: str) -> str:
    """:func:`_holds` for the head ``head`` the PR merged at (#923, D), in the checkout the
    bundle's publish record ``pub`` names. Where the shas differ, ``refs/pull/<n>/head``
    (``<n>`` from the ``/pull/<n>`` in ``pr_url``) is fetched from ``base_remote``: the host
    keeps that ref after a merge, a deleted head branch and a squash or rebase merge, where
    ``headRefOid`` is still the PR's own head. A ``pr_url`` with no ``<n>``, a fetch that
    fails, or either commit missing after it is no proof, said with the object that is
    missing."""

    def fetch(repo: Path) -> str:
        try:
            m = re.search(r"/pull/(\d+)/?$", urlsplit(pr_url).path)
        except ValueError:
            m = None
        if not m:
            return (f"its PR URL has no `/pull/<n>` to fetch `refs/pull/<n>/head` by, so its "
                    f"merged head {head} cannot be fetched to check it for {commit}")
        ref = f"refs/pull/{m.group(1)}/head"
        r = _git(repo, "fetch", cfg.base_remote, ref)
        if r.returncode != 0:
            return (f"{_git_failed(repo, f'fetch {cfg.base_remote} {ref}', r)}: the object "
                    f"missing is {ref} on {cfg.base_remote}, so its merged head {head} could "
                    f"not be checked for {commit}")
        for what, obj in (("its merged head", head), ("the round's commit", commit)):
            if _git(repo, "cat-file", "-e", f"{obj}^{{commit}}").returncode != 0:
                return (f"the object missing is {what} {obj}: it is not in {repo} after "
                        f"fetching {ref} from {cfg.base_remote}")
        return ""

    return _holds(cfg, pub, "merged head", head, commit, fetch)


def _round_end(cfg: Config, d: Path, pr_url: str, commit: str, wait_secs: int, *,
               held: str | None, requested: bool, again: bool = False,
               first: dict | None = None, at: str = "") -> int:
    """End bundle ``d``'s remark round on proof only (#923, D): after a ``gh pr merge`` that
    exited 0, under either ``merge_requires`` (``requested``), when a re-run waits for a merge
    an earlier run requested (``again``), or when the reply step found the PR already MERGED
    (``first``, its read). An exit 0 proves nothing: ``gh`` also exits 0 on its already-merged
    path without applying ``--match-head-commit``, and a merge queue only queues.

    It does prove the host took the request, so a fresh one (``requested``, not ``again``) is
    recorded first, before the PR is read: a :data:`remark_round.MERGE_REQUESTED` entry naming
    the round, ``at`` (the head the merge was asked for) and the date. A read that then fails,
    or a run stopped while it waits, still leaves it, so the next run only waits: it never
    asks for a second merge, and never undoes the ready-mark, which would pull the PR out of a
    merge queue. A write of it that fails says so on the stop line, with the manual step.

    The read is one ``gh pr view --json state,headRefOid,baseRefName`` (``merged._pr_view``,
    ``first`` standing in for the first one). While it reads OPEN it is read again through
    ``_sleep`` for ``wait_secs`` (what is left of ``merge_wait_secs``), and then, whatever is
    left (zero included), once more a poll interval later, so a host that reports MERGED a
    moment after the merge call is never taken for a queue. MERGED into the bundle's own
    target base (``publish._resolve_target``, and ``merged.counts_into`` of its publish record)
    at a head holding ``commit`` (:func:`_merged_holds`) → an :data:`remark_round.ENDED` entry
    naming the round, the merged head, the base and the date is written into the record, which
    stays, and 0; in the same write a fresh request's entry is dropped (the end says the rest),
    while one an earlier run left stays beside it. Still OPEN (queued), MERGED into another
    base, at a head without ``commit``, anything that cannot be read, or a write that fails →
    the round not ended, and the ready-mark is NOT undone: a queue needs it. Each of those says
    why on one line, ending as ``_next`` ends it, and returns :data:`NOT_ENDED`."""
    rec = remark_round.read(d) or {}
    n = rec.get("rounds", "?")
    record = d / remark_round.RECORD
    today = datetime.date.today().isoformat()

    def put(key: str, value: dict) -> str:
        """``value`` under ``key`` in the record, written at once: "" or why it was not."""
        if not rec:
            return f"{record} cannot be read as a round record, so nothing was written to it"
        rec[key] = value
        try:
            remark_round._write(record, rec)
        except OSError as exc:
            del rec[key]
            return f"writing `{key}` into {record} failed ({exc})"
        return ""

    asked = {"round": rec.get("rounds"), "head": at or commit, "date": today}
    unwritten = put(remark_round.MERGE_REQUESTED, asked) if requested and not again else ""
    manual = (f"{unwritten}. Do not re-run until the PR reads MERGED at the host, or add the "
              f"entry by hand (`\"{remark_round.MERGE_REQUESTED}\": {json.dumps(asked)}` in "
              f"{record}): a re-run without it takes the ordinary merge path, whose failure "
              "undoes the ready-mark and pulls the PR out of the queue") if unwritten else ""

    def read() -> dict | None:
        return merged._pr_view(pr_url, "state,headRefOid,baseRefName")

    info = first if first is not None else read()
    waited = 0
    while info is not None and info.get("state") == "OPEN" and waited < wait_secs:
        step = min(_END_POLL, wait_secs - waited)
        _sleep(step)
        waited += step
        info = read()
    if requested and info is not None and info.get("state") == "OPEN":
        _sleep(_END_POLL)       # the one more read, a poll interval later
        info = read()

    def stop(why: str, wave_text: str = "STOP: later waves are NOT run; check the merge at "
                                        "the PR, then re-run.", todo: str = _THAT) -> int:
        print(f"\n!!! merge: {d.name} ({pr_url}) — remark round {n} is not ended: {why}. Its "
              f"dependents stay held. {_next(held, wave_text, todo)}\n", file=sys.stderr)
        return NOT_ENDED

    st = info.get("state") if info else None
    head = info.get("headRefOid") if info else None
    head = head if isinstance(head, str) else ""
    base = info.get("baseRefName") if info else None
    base = base if isinstance(base, str) else ""
    later = ("STOP: later waves are NOT run; re-run once the PR has merged.",
             "re-run once the PR has merged")
    if not isinstance(st, str):
        if not requested or again:
            return stop("the PR's state could not be read (`gh pr view`), so its merge is not "
                        "shown")
        unread = ("its merge was requested (`gh pr merge` exited 0), but the PR's state could "
                  "not be read after it (`gh pr view`), so its merge is not shown. Its "
                  "ready-mark stays (a merge queue needs it)")
        if manual:
            return stop(f"{unread}, and {manual}", *later)
        return stop(f"{unread}; `{remark_round.MERGE_REQUESTED}` is recorded in {record}, so a "
                    "re-run only waits for the PR to read MERGED, with no second `gh pr merge`, "
                    "and ends the round once it does", *later)
    if st == "OPEN" and requested:
        if again:
            return stop(f"its merge was requested and the PR still reads OPEN after "
                        f"{wait_secs}s and one more read, so it is still queued. Its ready-mark "
                        "stays; a re-run ends the round once the PR reads MERGED. If the queue "
                        "dropped it, re-queue it at the PR, or remove the "
                        f"`{remark_round.MERGE_REQUESTED}` entry from {record} so the next run "
                        "merges it again", *later)
        queued = (f"its merge is queued: `gh pr merge` was accepted and the PR still reads OPEN "
                  f"after {wait_secs}s and one more read, so it is not merged yet. Its "
                  "ready-mark stays (a queue needs it)")
        if manual:
            return stop(f"{queued}, but {manual}", *later)
        return stop(f"{queued}; `{remark_round.MERGE_REQUESTED}` is recorded in {record}, and a "
                    "re-run ends the round once the PR reads MERGED", *later)
    if st != "MERGED":
        return stop(f"it reads {st}, not MERGED, so its merge is not shown")
    try:
        repo_spec, target = publish._resolve_target(d)[:2]
    except (OSError, ValueError):
        repo_spec, target = "", ""
    pub = publish._publish_record(d)
    if not (target and base == target):
        return stop(f"it reads MERGED at {head or '?'} into `{base or '?'}`, but its target "
                    f"base is `{target or '?'}` ({repo_spec or '?'}, the brief's `Repo + branch "
                    f"target`), so the round's work, {commit}, is not shown on its target base. "
                    "That is the human's to check at the PR")
    if not (isinstance(pub, dict) and merged.counts_into(pub, repo_spec, target)):
        rec_at = (f"{pub.get('repo') or '?'} @ {pub.get('base') or '?'}"
                  f"{' (an `Onto branch` commit)' if pub.get('mode') == 'stacked' else ''}"
                  if isinstance(pub, dict) else "nothing it can read")
        return stop(f"it reads MERGED at {head or '?'} into `{base}`, its target base, but its "
                    f"publish record names {rec_at}, so the merge does not count as one into "
                    f"{repo_spec or '?'} @ {target} (`merged.counts_into`), as no dependent "
                    f"would count it; the round's work, {commit}, is not shown on its target "
                    "base. That is the human's to check at the PR")
    why = _merged_holds(cfg, pub, pr_url, commit, head)
    if why:
        return stop(f"it reads MERGED into `{base}` at {head or '?'}, but {why}; so the round's "
                    f"work, {commit}, is not shown on its target base. That is the human's to "
                    "check at the PR")
    # Only an end every reader can read back is written (`remark_round.end_entry`, which
    # `ended` asks): one it could not read would let this merge go on as the round's end
    # while every dependent stays held for a round that never ends.
    end = {"round": rec.get("rounds"), "head": head, "base": base, "date": today}
    if remark_round.end_entry({**rec, remark_round.ENDED: end}) is None:
        return stop(f"it reads MERGED into `{base}` at {head}, which holds {commit}, but its "
                    f"end, {json.dumps(end)}, would not read back as round {n}'s from "
                    f"{record} (its `rounds` is {json.dumps(rec.get('rounds'))}), so nothing "
                    "was written. Correct the record, then re-run")
    if requested and not again:
        rec.pop(remark_round.MERGE_REQUESTED, None)     # this run's own: the end says the rest
    why = put(remark_round.ENDED, end)
    if why:
        return stop(f"its PR merged into `{base}` at {head}, which holds {commit}, but {why}; "
                    "a re-run that names it ends the round", todo="re-run")
    print(f"   merge: {d.name} ({pr_url}) merged into `{base}` at {head}, which holds "
          f"{commit}: remark round {n} ended ({remark_round.RECORD} stays)")
    return 0


def _round_plan(d: Path, pr_url: str) -> str:
    """A dry run's account of the reply step for ``d``'s published round (#923), from its
    record alone, judged as the step judges it — the same record reads and the same
    :func:`_round_commit` and :func:`_judge` — so it never plans what the step would refuse:
    each read and mutation the step would make, one line each. Nothing is sent and nothing is
    written. Returns ``"go"`` when the step would go on to the merge gates (the caller prints
    its ``gh pr merge`` line); ``"wait"`` when the record has a merge request, so the step
    would only wait for the PR to read MERGED, with no second ``gh pr merge``; or ``"stop"``
    when the record alone makes it refuse, said on one line, with no merge."""
    rec = remark_round.read(d) or {}
    n = rec.get("rounds", "?")

    def say(what: str) -> None:
        print(f"merge --dry-run — {d.name}: {what}")

    def refuse(why: str, tid: str = "") -> str:
        say(f"would refuse — remark round {n}{f', thread {tid}' if tid else ''}: {why} (no "
            "`gh pr merge` would be asked for)")
        return "stop"

    commit, sha, why = _round_commit(rec, publish._publish_record(d))
    if why:
        return refuse(f"{why}. Nothing would be posted")
    try:
        host = urlsplit(pr_url).hostname
    except ValueError:
        host = None
    if not host:
        return refuse("its PR URL names no host to reply on; nothing would be posted")
    say(f"would read {pr_url} (`gh pr view --json state,headRefOid,baseRefName`): MERGED goes "
        f"to the end-of-round check alone; otherwise it must read OPEN, at a head holding "
        f"{commit}")
    if remark_round.MERGE_REQUESTED in rec:
        say(f"its merge was requested ({remark_round.MERGE_REQUESTED}): it would only wait for "
            "the PR to read MERGED, with no reply step, no second `gh pr merge` and its "
            "ready-mark kept")
        return "wait"
    threads, unreadable = remark_round.reply_threads(rec)
    if threads is None:
        return refuse(f"its threads in {remark_round.RECORD} cannot be read — {unreadable}; "
                      "nothing would be posted")
    plan, tid, why = _judge(threads, sha)
    if why:
        return refuse(why, tid)
    if any(act == "act" for _t, _e, act in plan):
        say(f"would read the `gh` account on {host} (`gh api graphql`: viewer)")
    for tid, e, act in plan:
        if act == "act":
            body = json.dumps(f"{e['reply']} (addressed in {sha})", ensure_ascii=False)
            say(f"would read every comment on thread {tid} (`gh api graphql`, page by page): on "
                f"a PR other than {pr_url}, or with a person's comment on it while it is "
                "unresolved, it would stop the step; resolved "
                f"with no reply of ours, or gone, it would be recorded "
                f"{remark_round.RESOLVED_ELSEWHERE} with no call")
            say(f"would post addPullRequestReviewThreadReply on thread {tid} with {body}, "
                "unless our reply is already on it")
            say(f"would post resolveReviewThread on thread {tid}, unless it is resolved already")
        elif act == "decline":
            say(f"would record thread {tid} {remark_round.DECLINED} (verdict "
                f"{e.get('verdict')}): no call")
        else:
            say(f"thread {tid} is {e.get('status')}: no call")
    return "go"


def _refresh_base(cfg: Config, repo_spec: str | None, fetched: set[str]) -> None:
    """Refresh the base after a merge, so the NEXT wave's worktree resets to the merged
    result; once per checkout (``fetched``)."""
    if repo_spec and repo_spec not in fetched:
        repo = publish._checkout_path(cfg, repo_spec)
        subprocess.run(["git", "-C", str(repo), "fetch", cfg.base_remote],
                       capture_output=True, text=True)
        fetched.add(repo_spec)


def _target_base(cfg: Config, d: Path, pr_url: str) -> tuple[str, str]:
    """Put ``d``'s PR on its bundle's own target base before it is readied (issue #500):
    ``(target, "")`` once the host reports the PR on ``target``, or ``("", why)`` to refuse.
    The merge-time half of the #411 rule (``publish._merge_base_refusal``), for a PR that
    rule never saw: one an earlier run opened, or one whose base was edited on the host since.

    ``target`` is ``publish._resolve_target``'s, the one parse publish uses; with no brief,
    or no usable ``Repo + branch target`` in it, there is no target and the PR is refused. A
    target that is a branch another bundle of this batch published (#411 route 2,
    ``publish._batch_branch_producer``) is refused before the host is asked anything,
    whatever base the PR is on. Otherwise the PR's base is read (``_pr_head``); a PR on
    another base is retargeted (``gh pr edit --base``) and its base read again, and only a
    read that reports ``target`` lets the merge go on. ``_merge_one`` calls this before the
    ready-mark, so a refusal leaves the PR draft or ready, as it found it: nothing to undo."""
    if not (d / "brief.md").is_file():
        return "", ("it has no brief.md, so there is no target base to check its PR's base "
                    "against")
    repo_spec, target = publish._resolve_target(d)[:2]
    if not repo_spec or not target:
        return "", (f"its brief has no usable `Repo + branch target` (repo {repo_spec!r}, base "
                    f"{target!r}), so there is no target base to check its PR's base against")
    producer = publish._batch_branch_producer(cfg, d, repo_spec, target)
    if producer:
        return "", (f"its target base `{target}` is the branch {producer} produced in this "
                    f"batch, not a shared base. {publish.MERGE_BASE_FIX}")
    _, base, why = _pr_head(pr_url)
    if not base:
        return "", f"its base could not be checked against its target base `{target}`: {why}"
    if base == target:
        return target, ""
    # From here the brief is right and the PR is not, so the way out is on the host.
    fix = (f"Retarget the PR to `{target}` on the host, or check that this `gh` login may "
           "edit it")
    print(f"   PR base `{base}` is not its target base `{target}` — retargeting it")
    print(f"→ gh pr edit {pr_url} --base {target}")
    edit = subprocess.run(["gh", "pr", "edit", pr_url, "--base", target],
                          capture_output=True, text=True)
    if edit.returncode != 0:
        print((edit.stderr or edit.stdout).strip(), file=sys.stderr)
        return "", (f"its PR targets `{base}`, not its target base `{target}`, and `gh pr edit "
                    f"--base {target}` failed. {fix}")
    _, now, why = _pr_head(pr_url)
    if now != target:
        seen = f"the host reports its base as `{now}`" if now else why
        return "", (f"its PR targeted `{base}`, not its target base `{target}`, and after "
                    f"`gh pr edit --base {target}` {seen}. {fix}")
    print(f"   retargeted {pr_url} from `{base}` to `{target}`")
    return target, ""


def _merge_one(cfg: Config, d: Path, *, dry_run: bool, method: str,
               fetched: set[str], mark: bool = False, held: str | None = None) -> int:
    """Merge one bundle's recorded PR (idempotent, fail-closed). ``fetched`` dedupes the
    post-merge base fetch across bundles that share a checkout. ``mark`` (``merge_wave``
    only, issue #839) records that a merge-mode run opened this PR as a non-final wave.
    ``held`` ("<dependent> is held") is the pre-wave merge of a prerequisite, where the run
    goes on: each refusal says that and what clears it, in place of its "STOP" (``_next``).
    A bundle whose remark round is published and has not ended (issue #923) has its threads
    answered first (``_round_replies``) and returns 0 only once ``_round_end`` has ended the
    round; :data:`REPLY_STOPPED` when the reply step stopped it, and :data:`NOT_ENDED` when the
    merge went through but its end is not proven. A dry run prints the reply step's plan
    (``_round_plan``) instead, and returns :data:`REPLY_STOPPED` where the record alone would
    stop the step."""
    if state.state(d) != state.COMPLETE:
        return 0  # not accepted — nothing of this bundle's to merge
    # Issue #921: a bundle with a live remark round holds, as its patch.diff, a delta built
    # on its PR's head. Until the round's publish pushes it (#922) the PR's head is the
    # pre-round one: readying or merging that PR would land a head the remarks still block,
    # so it is refused before any `gh` call, in a dry run too, and before the remarks file is
    # touched. Once the round's publish is done (its `pushed` entry: a commit, or no-change),
    # the reply step below answers the threads it addressed (#923) and the PR goes on to the
    # merge gates; an ended round is over and is read like any other bundle. A bundle with a
    # round record, ended or not, is never a close / no-fix below: a round that changed
    # nothing (every thread declined) has an empty delta, yet its PR holds the accepted work.
    rr = remark_round.read(d)
    in_round = rr is not None and not remark_round.ended(d)
    if in_round and remark_round.pushed_entry(rr)[0] is None:
        end = _next(held, "STOP: later waves are NOT run.",
                    "it is held until the round ends")
        print(f"\n!!! merge: {d.name} was NOT merged — it has a live remark round "
              f"({state.state(d)}): {remark_round.line(d)}. {end}\n", file=sys.stderr)
        return 1
    patch = d / "patch.diff"
    if rr is None and (not patch.is_file() or not patch.read_text(encoding="utf-8").strip()):
        return 0  # close / no-fix disposition — no contribution to merge
    # Issue #838: `merge-remarks.json` names the review remarks an attempt stopped on. Each
    # attempt removes one an earlier run left before anything below can stop it, so a PR
    # merged since, refused for another reason, or no longer blocked by remarks never leaves
    # a stale file to act on; only `_remarks_block` writes it, for this attempt's own stop.
    # A dry run attempts nothing, so it leaves the file alone.
    if not dry_run:
        (d / state.MERGE_REMARKS).unlink(missing_ok=True)
    rec = publish._publish_record(d)
    pr_url = rec.get("pr_url") if rec else None
    repo_spec = rec.get("repo") if rec else None
    if not pr_url:
        end = _next(held, "cannot merge a wave whose member wasn't published. STOP.",
                    "publish it, then re-run")
        print(f"merge: {d.name} is COMPLETE but has no recorded PR — {end}", file=sys.stderr)
        return 1
    # Issue #658: an `Onto branch` bundle's `"stacked"` record is one commit added to an
    # EXISTING PR (`publish._publish_stacked`), which may be someone else's, carry other
    # work, and target any base. Merge mode readies and merges only the PRs a merge-mode
    # run opened (issue #839), so it refuses such a record here, before any `gh` call for
    # it (nothing to undo), and above the dry-run plan and the `is_merged` skip: a dry run
    # prints no merge for it, and a PR that already reads merged is refused all the same, as
    # `merged.merged_into` never counts a `"stacked"` record merged either.
    if rec.get("mode") == "stacked":
        end = _next(held, "STOP: later waves are NOT run. Run this batch in the "
                          "default [driver] wave_mode = \"stack\", or take this bundle out of "
                          "this merge-mode batch, then re-run. The PR itself stays the human's "
                          "to ready or merge, but doing so does not let this merge-mode run "
                          "continue: its record is refused the same way merged or not.",
                    "merging that PR does not count, so get its work onto the base, remove the "
                    "edge to it from the dependent's brief, then re-run")
        print(f"\n!!! merge: {d.name} ({pr_url}) was NOT merged — it is an `Onto branch` "
              "commit added to an existing PR, and merge mode does not ready or merge a PR "
              f"this run did not open. {end}\n", file=sys.stderr)
        return 1

    cmd = ["gh", "pr", "merge", str(pr_url), f"--{method}"]
    if dry_run:
        # Issue #923: what the reply step would do, judged as it judges: a refusal the record
        # alone makes is said and stops here, as the step would; a merge an earlier run
        # requested is only waited for, with no second `gh pr merge`.
        step = _round_plan(d, str(pr_url)) if in_round else "go"
        if step == "stop":
            return REPLY_STOPPED
        if step == "go":
            print(f"merge --dry-run — {d.name}: {' '.join(cmd)}")
        return 0
    iid = d.name.removeprefix("issue_")
    if merged.is_merged(cfg, iid):
        return 0  # already merged (a resumed run) — idempotent
    # Issue #839: the marker goes on before anything below can refuse, so a PR stopped at
    # the settings, its base, the ready-mark, the rollup or the merge is still marked: a
    # later merge-mode run may try it again. It grants nothing by itself; the gates still
    # run each time. The hash of patch.diff goes beside it, tying it to the patch this PR
    # was published from: a later rebuild that never reaches the PR does not inherit it
    # (`flow._merge_prereqs`), and a record already marked keeps the hash it has. In one
    # step, so a failed write cannot tear the record the rest of this function and every
    # later run read; a PR left unmarked by one is the safe default (its dependents hold
    # until it merges), so it stops nothing.
    if mark and rec.get("merge_eligible") is not True:
        rec["merge_eligible"] = True
        rec[merged.MARKED_PATCH] = merged.patch_hash(d)
        try:
            leaves._replace_record(d / "publish.json", json.dumps(rec, indent=2) + "\n")
        except OSError as e:
            print(f"   merge: could not mark {d.name} in publish.json ({e}); if it does not "
                  "merge now, a later run will not merge it for you", file=sys.stderr)
    # Issue #923: a published remark round's threads are answered here, after the marker
    # (so a refusal here leaves the PR marked, as #839 intends) and before the settings, the
    # target base and the ready-mark. Every caller reaches it: `merge_wave` and the pre-wave
    # merge (`flow._merge_prereqs`) alike. The PR is still the draft #838's refusal left, so a
    # refusal is a plain stop with nothing to undo. A PR that already reads MERGED, or whose
    # merge an earlier run requested, goes straight to the end-of-round check, with no
    # setting, base edit, ready-mark, rollup or second `gh pr merge`. `round_commit` is the
    # commit the head the merge is pinned to must hold too ("" outside a round).
    round_commit = pin = ""
    seen: dict | None = None
    if in_round:
        step, round_commit, seen = _round_replies(cfg, d, str(pr_url), held=held)
        if step == "stop":
            return REPLY_STOPPED
        if step in ("merged", "queued"):
            rc = _round_end(cfg, d, str(pr_url), round_commit,
                            cfg.merge_wait_secs if step == "queued" else 0, held=held,
                            requested=step == "queued", again=step == "queued", first=seen)
            if rc == 0:
                _refresh_base(cfg, repo_spec, fetched)
            return rc
    # Issue #621: a malformed [driver].expected_checks fails closed. Config.load keeps the
    # list empty and records why; merging on that empty list would be the weakest reading
    # of a setting the operator wrote to be stricter. Refused before the ready-mark, so the
    # PR stays a draft with nothing to undo.
    if cfg.expected_checks_error:
        end = _next(held, "STOP: later waves are NOT run; fix the setting in pdca.toml, then "
                          "re-run (the run resumes idempotently).",
                    "fix the setting in pdca.toml, then re-run")
        print(f"\n!!! merge: {d.name} ({pr_url}) was NOT merged — "
              f"{cfg.expected_checks_error}. {end}\n", file=sys.stderr)
        return 1
    # Issue #500: merge only into the bundle's own target base, and only when that base
    # exists independently of this run (#411) — never into whatever base the PR carries.
    # Under either merge_requires value, after the refusals above (a malformed setting stops
    # the run before any `gh pr edit`) and before the ready-mark, so a refusal here has no
    # ready-mark to undo: not `_refuse`, which always undoes one.
    target, why = _target_base(cfg, d, str(pr_url))
    if why:
        end = _next(held, "STOP: later waves are NOT run, and the PR is left draft or ready, "
                          "as it was. Re-run once that is resolved (the run resumes "
                          "idempotently).",
                    "the PR is left draft or ready, as it was; re-run once that is resolved")
        print(f"\n!!! merge: {d.name} ({pr_url}) was NOT merged — {why}. {end}\n",
              file=sys.stderr)
        return 1
    # The host now reports the PR on `target`, so the record must too: `merged.merged_into`
    # compares the record's `base` with a dependent's target, and a record still naming the
    # base the PR was published against (an integration line, say) would hold every
    # dependent of this PR once it merges, in this run and later ones.
    if rec.get("base") != target:
        rec["base"] = target
        (d / "publish.json").write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")

    # The publisher opens every PR as a draft (STOP discipline), but `gh pr merge` refuses a
    # draft — so in merge mode a non-final wave's PRs must be readied before they can advance
    # the base (issue #279). `merge_wave` is only called for non-final waves, and the pre-wave
    # merge only for a PR one of those calls marked (issue #839), so this readies exactly the
    # PRs about to be merged; a final-wave PR never reaches here, in this run or a later one,
    # and keeps its draft for the human's ready-mark. Idempotent: `gh pr ready` on an
    # already-ready PR is a no-op. Fail-closed like the merge itself — if it can't be readied,
    # it can't be merged.
    print(f"→ gh pr ready {pr_url}")
    ready = subprocess.run(["gh", "pr", "ready", str(pr_url)], capture_output=True, text=True)
    if ready.returncode != 0:
        print((ready.stderr or ready.stdout).strip(), file=sys.stderr)
        end = _next(held, "STOP: later waves are NOT run; resolve at the PR, then re-run.")
        print(f"\n!!! merge: {d.name} ({pr_url}) could not be marked ready to merge. {end}\n",
              file=sys.stderr)
        return 1

    # Issue #838: `waited` is what is used of the one merge_wait_secs budget every wait from
    # here to the merge's outcome shares (the update, the rollup, the merge state after a
    # failed merge), so the PR stays marked ready no longer than that bound on their account.
    waited = 0

    # Full check-rollup gate (issue #413), read AFTER the ready-mark and immediately before
    # the merge: `gh pr ready` can itself trigger `ready_for_review` CI, so only a rollup
    # read here says anything about green AT MERGE TIME. `gh pr merge` below fails closed
    # only on the checks the host repo marks required in branch protection; this refuses on
    # ANY failing, pending or missing check, whatever that host's protection happens to be.
    # `!= "required"` rather than `== "all"` so an unexpected value gates rather than
    # merging (Config.load already coerces one, but this module is the one that must not
    # merge past a red rollup).
    if cfg.merge_requires != "required":
        # Issue #531: the rollup below describes the PR's head as it stands — tested on the
        # base that head was built on, not the base it merges into once an earlier member of
        # this wave (or anything else) moved it. So read whether the head is behind its base
        # and, if it is, bring it up to date first (a merge-commit update of its own branch,
        # never a rebase of the reviewed commits): the rollup waited on below is then the
        # rollup of the combination that merges.
        if not repo_spec:
            return _refuse(d, pr_url, "its publish record names no repo, so there is no "
                                      "checkout to read its base in", held, _THAT)
        repo = publish._checkout_path(cfg, repo_spec)
        # Issue #650: the head is read where publish put the branch, from the record as the
        # fold reads it. A `"stacked"` record (whose remote may be neither the base remote
        # nor `origin`) never gets here: it was refused above before the head was read
        # (issue #658); `_remotes` keeps its remote for a caller passing such a `pub`.
        pub = integrate._published_ref(d)
        # Issue #500: every read is held to the target base `_target_base` put the PR on, so
        # a base edited on the host since is refused before anything is updated against it.
        head, tip, behind, why = _base_read(cfg, repo, pub, str(pr_url), target=target)
        if behind is None:
            return _refuse(d, pr_url, why, held, _THAT)
        if behind:
            print(f"   head {head[:12]} lacks base commit {tip[:12]} — bringing it up to date")
            print(f"→ gh pr update-branch {pr_url}")
            up = subprocess.run(["gh", "pr", "update-branch", str(pr_url)],
                                capture_output=True, text=True)
            if up.returncode != 0:
                print((up.stderr or up.stdout).strip(), file=sys.stderr)
                return _refuse(d, pr_url, "it is behind its base and could not be brought up "
                               "to date (`gh pr update-branch` failed: a conflict with the "
                               "base, the update refused, or a `gh` too old for it)", held)
            # GitHub may apply the update after the command returns: poll for it, charged
            # to the same merge_wait_secs budget the rollup wait below then gets.
            head, waited, why = _wait_for_update(cfg, repo, pub, str(pr_url), head, tip,
                                                 cfg.merge_wait_secs)
            if not head:
                return _refuse(d, pr_url, why, held, _THAT)
            print(f"   updated: head {head[:12]} contains base commit {tip[:12]}")
        else:
            print(f"   head {head[:12]} contains base commit {tip[:12]} — up to date")
        print(f"→ gh pr checks {pr_url}")
        # A wave boundary fires seconds after the PR opened (issue #462), so the first read
        # is routinely pending/empty — not a verdict yet. Wait for it to resolve, bounded by
        # [driver].merge_wait_secs, before treating an unresolved rollup as a refusal.
        # Issue #621: the green must also be the complete rollup — every declared check in
        # it, and a confirm read over the same checks.
        verdict, detail, waited = _wait_for_green(str(pr_url), cfg.merge_wait_secs, spent=waited,
                                                  expected=cfg.expected_checks)
        if verdict != "green":
            why = {
                "failing": f"a check is FAILING — {detail}",
                "pending": f"a check has not finished within {cfg.merge_wait_secs}s — "
                           f"{detail}",
                "empty": f"the check rollup was still EMPTY after {cfg.merge_wait_secs}s "
                         f"— {detail}; absence of evidence is not green",
                "unreadable": f"the check rollup could not be read — {detail}",
            }[verdict]
            end = _next(held, "The host's required-checks config is not enough: this wave's "
                              "base must be green before the next wave builds on it. STOP: "
                              "later waves are NOT run; re-run once the checks are green (the "
                              "run resumes idempotently), or set [driver] merge_requires = "
                              "\"required\" to merge on the host's required checks alone, or "
                              "raise [driver] merge_wait_secs if the checks just take longer "
                              "than that to report.",
                        f"{_AT_THE_PR} once the checks are green, or set [driver] "
                        "merge_requires = \"required\" to merge on the host's required checks "
                        "alone, or raise [driver] merge_wait_secs if the checks just take "
                        "longer than that to report")
            print(f"\n!!! merge: {d.name} ({pr_url}) was NOT merged — {why}. {end}\n",
                  file=sys.stderr)
            _undo_ready(pr_url)
            return 1
        # Positive evidence in the run log that this merge was gated, not merged blind.
        print(f"   check rollup green ({detail})")
        # Issue #531: `gh pr checks` does not say which head it read, so read the head and
        # base again: the head must be the one read before the wait (the green rollup is
        # then that head's) and must still contain its base's tip. The merge is pinned to
        # it, so a head that changes after this read is refused by the host, not merged.
        # Issue #500: and the base must still be the target, or the merge would land on
        # whatever branch the PR was moved to during the wait.
        after, _, behind, why = _base_read(cfg, repo, pub, str(pr_url), target=target)
        if behind is None:
            return _refuse(d, pr_url, why, held, _THAT)
        if after != head:
            return _refuse(d, pr_url, f"its head changed from {head[:12]} to {after[:12]} "
                           "while its checks were being read, so the green rollup may not "
                           "be that head's", held)
        if behind:
            return _refuse(d, pr_url, "its base moved while its checks were being read, so "
                           "the green rollup is not of the combination it would merge; "
                           "re-run to bring it up to date and verify it again", held)
        # Issue #923: the head the merge is pinned to must hold the round's commit, which the
        # reply step just named in its replies: a branch rewritten since is refused here. The
        # read above fetched that head into `repo`, so git answers from there.
        if round_commit and head != round_commit:
            holds, why = _contains(repo, round_commit, head)
            if not holds:
                why = why or f"its head {head} does not contain {round_commit}"
                return _refuse(d, pr_url, f"{why}, though its head held it when its threads "
                               "were answered, so merging it would not land the round's work",
                               held, _THAT)
        cmd += ["--match-head-commit", head]
        pin = head
    elif in_round:
        # Issue #923: under "required" nothing above reads the head again, so a round's merge
        # is pinned to the head its reply step read and found holding the round's commit (a
        # commit sha, `_holds`): a branch rewritten since is refused by the host, not
        # merged under replies that name a commit it does not hold. `_round_end` still proves
        # what merged.
        pin = str((seen or {}).get("headRefOid") or "")
        cmd += ["--match-head-commit", pin]

    print(f"→ {' '.join(cmd)}")
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        merge_error = (r.stderr or r.stdout).strip()
        print(merge_error, file=sys.stderr)
        # Issue #838: a green rollup can still be blocked by review remarks (unresolved
        # threads, a CHANGES_REQUESTED review). Under either merge_requires value that
        # block shows only here, as a failed merge, so name it and write the remarks, with
        # the host's own error, into the bundle; any other failure keeps the generic refusal
        # below.
        why = _remarks_block(d, str(pr_url), cfg.merge_wait_secs - waited, merge_error)
        if why:
            return _refuse(d, pr_url, why, held)
        end = _next(held, "STOP: later waves are NOT run; resolve at the PR, then re-run.")
        print(f"\n!!! merge: {d.name} ({pr_url}) did not merge — a conflict, no merge "
              "rights on the base, a host-required check that failed or started after the "
              "rollup gate above, a head that changed after that gate read it green (the "
              "merge is pinned to it), or a base that moved after the last read on a host "
              f"that requires up-to-date branches. {end}\n", file=sys.stderr)
        _undo_ready(pr_url)
        return 1
    # Issue #923: for a remark round, `gh pr merge` exiting 0 proves nothing (a merge queue
    # only queues; gh's already-merged path exits 0 too): the round ends only once the host
    # shows the PR merged into its target base at a head holding its work, and until then
    # this bundle has not merged for its dependents. The request itself is recorded first
    # (`merge_requested`, naming the head the merge was pinned to), so whatever happens after
    # it a re-run only waits. A queued merge keeps its ready-mark.
    if in_round:
        rc = _round_end(cfg, d, str(pr_url), round_commit, max(0, cfg.merge_wait_secs - waited),
                        held=held, requested=True, at=pin)
        if rc:
            return rc
    # Refresh the base so the NEXT wave's worktree resets to the merged result.
    _refresh_base(cfg, repo_spec, fetched)
    return 0
