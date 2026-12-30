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
check, no update, no pin. Only the target-base check below (issue #500) runs under it too.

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

Merge mode also readies and merges only a PR whose head is in its base repository (issue
#806). A PR on a fork is a contribution to someone else's project, so its ready-mark and merge
stay the human's. ``_merge_one`` asks the host on every attempt (``_own_repo``), since
``contribution_model`` can be wrong, and goes on only on the JSON boolean ``false`` for
``isCrossRepository``: any other answer, or a read that fails, refuses too. It asks before
``_target_base`` can retarget the PR, so a refused PR is left as found, with nothing to undo.
Its marker stays, since that grants nothing by itself; a later run asks again.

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
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import integrate, leaves, merged, publish, state, unfinished
from .config import Config

# Patchable indirection so a test can drive the wait loop below with no real wall-clock
# cost (issue #462) — tests replace this, never `time.sleep` itself.
_sleep = time.sleep

# `gh pr checks --json name,bucket` classifies every check into one of five buckets:
# pass | fail | pending | skipping | cancel (`gh pr checks --help`). "pass" and "skipping"
# (skipped/neutral) are completed non-failures and do not block; "pending" (running or
# queued) always blocks; everything else — "fail", "cancel", or a bucket a later gh grows
# that this harness has never heard of — counts as failing, because the fail-safe direction
# is to refuse, never to guess green on a bucket we cannot interpret.
_ROLLUP_OK = frozenset({"pass", "skipping"})
_ROLLUP_PENDING = frozenset({"pending"})


def merge_wave(cfg: Config, bundles: list[Path], *, dry_run: bool = False,
               method: str = "merge", pushed: set[str] | None = None) -> int:
    """Merge each accepted bundle's PR into its base, then fetch the base. Return 0 iff
    every bundle merged (or had nothing to merge); non-zero (STOP) on the first failure.
    Its only caller runs it for a non-final wave, so each PR it attempts is marked for a
    later merge-mode run (``mark``, issue #839), unless this run pushed no branch for it
    (``pushed``: the names of the bundles that did; ``None``: all of them). The record of
    such a bundle is an earlier attempt's, so the hash marked beside it would name a patch
    its PR does not hold, and a later run would merge that PR's older head for it. That
    caller never hands it such a patched bundle outside a dry-run (#864): ``flow`` holds it
    out of the wave boundary, so this never readies or merges an earlier attempt's PR for
    it. The unmarked attempt is left for a dry-run's plan, which pushes nothing, and for a
    caller that passes a ``pushed`` of its own."""
    fetched: set[str] = set()
    for d in bundles:
        rc = _merge_one(cfg, d, dry_run=dry_run, method=method, fetched=fetched,
                        mark=pushed is None or d.name in pushed)
        if rc:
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


def _own_repo(pr_url: str) -> tuple[bool | None, str]:
    """Whether the host says PR ``pr_url``'s head is in its base repository (issue #806), from
    one ``gh pr view``: ``(True, "")`` only on the JSON boolean ``false`` for
    ``isCrossRepository``, ``(False, why)`` on ``true``, and ``(None, why)`` when the answer
    cannot be interpreted. The host's answer rather than ``contribution_model``, which can be
    wrong. A caller goes on only on ``True``, so a read that failed refuses as a fork does."""
    r = subprocess.run(["gh", "pr", "view", str(pr_url), "--json", "isCrossRepository"],
                       capture_output=True, text=True)
    try:
        pr = json.loads(r.stdout or "") if r.returncode == 0 else None
    except ValueError:
        pr = None
    cross = pr.get("isCrossRepository") if isinstance(pr, dict) else None
    if cross is False:
        return True, ""
    rule = "merge mode readies and merges only PRs whose head is in the base repository"
    if cross is True:
        return False, f"its head is on a fork, and {rule}"
    # `gh`'s errors run over several lines (a bad token's advice, every field it knows): joined,
    # so the refusal that quotes one stays a single line with its way out at the end.
    err = " ".join((r.stderr or r.stdout or "").split())[:200]
    return None, (f"whether its head is in the base repository could not be read (`gh pr "
                  f"view`: {err or 'no output'}), and {rule}")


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
# `$cursor` asks for the page after one.
_THREADS_QUERY = """\
query($url: URI!, $cursor: String) {
  resource(url: $url) {
    ... on PullRequest {
      reviewThreads(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id isResolved isOutdated path line originalLine
          comments(first: 1) { nodes { body url author { login } } }
        }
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


def _review_threads(pr_url: str) -> list[dict] | None:
    """PR ``pr_url``'s UNRESOLVED review threads (``gh api graphql``), one dict per thread
    — ``id``, ``path``, ``line``, ``outdated``, ``body``, ``author``, ``url`` — or None when
    a query fails or its answer cannot be read, whatever earlier pages held: None means
    unknown, and a list always means all of them. It never raises, because it runs while the
    PR is still marked ready. Every page is read, each one asked for with the end cursor of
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
            conn = json.loads(r.stdout or "")["data"]["resource"]["reviewThreads"]
            for t in conn["nodes"]:
                if t.get("isResolved"):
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
        unfinished.before_write(d, only=(state.MERGE_REMARKS,))    # nothing was merged (#1297)
        leaves._replace_record(d / state.MERGE_REMARKS, json.dumps({
            "pr_url": pr_url,
            "mergeStateStatus": "BLOCKED",
            "reviewDecision": decision,
            "merge_error": merge_error,
            "threads": threads,
            "changes_requested_by": changes,
        }, indent=2) + "\n")
        written = f"The remarks are written to {d / state.MERGE_REMARKS}"
    except (OSError, unfinished.Unsettled) as e:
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


def _target_base(cfg: Config, d: Path, pr_url: str) -> tuple[str, str]:
    """Put ``d``'s PR on its bundle's own target base before it is readied (issue #500):
    ``(target, "")`` once the host reports the PR on ``target``, or ``("", why)`` to refuse.
    The merge-time half of the #411 rule (``publish._merge_base_refusal``), for a PR that
    rule never saw: one an earlier run opened, or one whose base was edited on the host since.

    ``target`` is ``publish._resolve_target``'s, the one parse publish uses; with no brief,
    or no usable ``Repo + branch target`` in it, there is no target and the PR is refused. A
    target that is a branch another bundle of this batch published (#411 route 2,
    ``publish._batch_branch_producer``) is refused before this asks the host anything,
    whatever base the PR is on; so is every target while a bundle under the bundle root is held
    (#1127, #1297), whose record it does not read. Otherwise the PR's base is read (``_pr_head``); a
    PR on another base is retargeted (``gh pr edit --base``) and its base read again, and only
    a read that reports ``target`` lets the merge go on. ``_merge_one`` calls this before the
    ready-mark, so a refusal leaves the PR draft or ready, as it found it: nothing to undo."""
    if line := unfinished.stop_line(d):   # by now: the host was asked since (#1297)
        return "", line.removesuffix(".")
    if not (d / "brief.md").is_file():
        return "", ("it has no brief.md, so there is no target base to check its PR's base "
                    "against")
    repo_spec, target = publish._resolve_target(d)[:2]
    if not repo_spec or not target:
        return "", (f"its brief has no usable `Repo + branch target` (repo {repo_spec!r}, base "
                    f"{target!r}), so there is no target base to check its PR's base against")
    producer = publish._batch_branch_producer(cfg, d, repo_spec, target)
    if isinstance(producer, publish.HeldProducer):   # a held bundle may be it (#1127)
        return "", producer.removesuffix(".")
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
    if line := unfinished.settle(d, only=()):   # the new base is to go into publish.json (#1297)
        return "", line.removesuffix(".")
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

    A bundle held by the record of an unfinished beat (:mod:`unfinished`) is refused first, as
    its files do not show what was accepted (#1297). A record that holds nothing goes only once
    the PR has merged, so an attempt that ends in any other way leaves it, and it still shows what
    a row that outlived its driver writes. Each write here to the bundle asks for itself, and leaves
    the one file it writes out of that record. Before the ready-mark and before the merge the bundle
    is judged once more."""
    st = state.state(d)    # before the record is asked, so what it is held by is not missed
    if unfinished.stopped(d, "merge"):
        return 1
    if st != state.COMPLETE:
        return 0  # not accepted — nothing of this bundle's to merge
    patch = d / "patch.diff"
    if not patch.is_file() or not patch.read_text(encoding="utf-8").strip():
        return 0  # close / no-fix disposition — no contribution to merge
    # Issue #838: `merge-remarks.json` names the review remarks an attempt stopped on. Each
    # attempt removes one an earlier run left before anything below can stop it, so a PR
    # merged since, refused for another reason, or no longer blocked by remarks never leaves
    # a stale file to act on; only `_remarks_block` writes it, for this attempt's own stop.
    # A dry run attempts nothing, so it leaves the file alone.
    if not dry_run and os.path.lexists(d / state.MERGE_REMARKS):
        if not unfinished.may_write(d, "merge", only=(state.MERGE_REMARKS,)):
            return 1
        (d / state.MERGE_REMARKS).unlink(missing_ok=True)
    rec = publish._publish_record(d)
    pub = integrate._published_ref(d)    # now too: once marked below, no record covers that file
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
        if not unfinished.may_write(d, "merge", only=("publish.json",)):
            return 1
        rec["merge_eligible"] = True
        rec[merged.MARKED_PATCH] = merged.patch_hash(d)
        try:
            leaves._replace_record(d / "publish.json", json.dumps(rec, indent=2) + "\n")
        except OSError as e:
            print(f"   merge: could not mark {d.name} in publish.json ({e}); if it does not "
                  "merge now, a later run will not merge it for you", file=sys.stderr)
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
    # Issue #806: merge mode is own-repo only. A PR whose head is on a fork is a contribution
    # to someone else's project, so its ready-mark and merge stay the human's. Asked on every
    # attempt, before `_target_base` can run `gh pr edit`, so a refused PR is left as found
    # with nothing to undo. Any marker written above stays: it grants nothing by itself, and
    # a later run asks again.
    own, why = _own_repo(str(pr_url))
    if not own:
        # What clears it depends on why. A read that failed has not shown the PR is on a fork,
        # so it is not sent to a merge by hand. A fork contributor may hold no merge rights on
        # the base, so a stopped run also names the wave mode that needs none.
        stop, todo = (("Fix what stopped the read", "fix what stopped the read")
                      if own is None else
                      ("Merge the PR by hand, or run this batch in the default [driver] "
                       "wave_mode = \"stack\"", "merge the PR by hand"))
        end = _next(held, "STOP: later waves are NOT run, and the PR is left draft or ready, "
                          f"as it was. {stop}, then re-run (the run resumes idempotently).",
                    f"the PR is left draft or ready, as it was; {todo}, then re-run")
        print(f"\n!!! merge: {d.name} ({pr_url}) was NOT merged — {why}. {end}\n",
              file=sys.stderr)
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
    # dependent of this PR once it merges, in this run and later ones. Held by now, the bundle
    # stops this attempt even where the PR was just moved: the next one reads that base from the
    # host again, and records it (#1297).
    if rec.get("base") != target:
        if not unfinished.may_write(d, "merge", only=("publish.json",)):
            return 1
        rec["base"] = target
        try:
            leaves._replace_record(d / "publish.json", json.dumps(rec, indent=2) + "\n")
        except OSError as e:
            end = _next(held, "STOP: later waves are NOT run, and the PR is left draft or ready, "
                              "as it was. Fix that, then re-run (the run resumes idempotently).",
                        "the PR is left draft or ready, as it was; fix that, then re-run")
            print(f"\n!!! merge: {d.name} ({pr_url}) was NOT merged — its target base `{target}` "
                  f"could not be written to publish.json ({e}). {end}\n", file=sys.stderr)
            return 1

    # The publisher opens every PR as a draft (STOP discipline), but `gh pr merge` refuses a
    # draft — so in merge mode a non-final wave's PRs must be readied before they can advance
    # the base (issue #279). `merge_wave` is only called for non-final waves, and the pre-wave
    # merge only for a PR one of those calls marked (issue #839), so this readies exactly the
    # PRs about to be merged; a final-wave PR never reaches here, in this run or a later one,
    # and keeps its draft for the human's ready-mark. Idempotent: `gh pr ready` on an
    # already-ready PR is a no-op. Fail-closed like the merge itself — if it can't be readied,
    # it can't be merged.
    if not unfinished.may_act(d, "merge"):   # nothing on the host was readied yet
        return 1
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
        cmd += ["--match-head-commit", head]

    # Once more, as the waits above can take long (#1297). The PR is readied by now, so this
    # returns it to draft like any refusal here.
    if line := unfinished.settle(d, only=()):
        return _refuse(d, pr_url, line.removesuffix("."), held, _THAT)
    # And of every other bundle: `_target_base` found the target to be no bundle's branch from
    # their publish records, and one that is held since is no evidence of that.
    if line := publish.held_base_refusal(cfg, d, target):
        return _refuse(d, pr_url, line.removesuffix("."), held, _THAT)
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
    # Only now does the record go (#1297). A bundle that is held by then stops no wave: its PR is
    # merged, and whatever depends on it waits until it is released, as it is not COMPLETE.
    unfinished.step_done(d, "merge", done="the merge")
    # Refresh the base so the NEXT wave's worktree resets to the merged result.
    if repo_spec and repo_spec not in fetched:
        repo = publish._checkout_path(cfg, repo_spec)
        subprocess.run(["git", "-C", str(repo), "fetch", cfg.base_remote],
                       capture_output=True, text=True)
        fetched.add(repo_spec)
    return 0
