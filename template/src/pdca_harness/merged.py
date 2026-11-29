"""Is a prerequisite's contribution merged into its base? (issue #107)

``Depends on`` gates a dependent until its prerequisite reaches **COMPLETE** — but
COMPLETE means "a draft PR was opened", not merged. A dependent's Do runs in a worktree
off the target base (``origin/<base>``), which does **not** contain a prereq whose PR is
still open, so file-overlapping work is built without the predecessor's diff and its PR
conflicts at merge. The stricter ``Depends on (merged):`` field gates the dependent until
the prereq is genuinely merged; this module answers "is it merged yet?".

Merge state is read from the prerequisite bundle's recorded PR (``publish.json``) via
``gh pr view --json state``. It is **best-effort and fail-closed**: anything we cannot
confirm as merged (no PR yet, or a ``gh`` failure) returns ``False`` so the dependent
stays safely blocked rather than building off an unmerged base — the dependent is then
picked up by a later ``pdca flow`` run, after the prereq's PR is merged.

:func:`merged_head` answers the integration fold's narrower question (#593): which commit
did a merged PR's branch end at? The fold compares that SHA with its line when the branch
itself is gone (deleted on merge), so the answer is a commit, never a commit message.
:func:`pr_state` answers the flow's pre-wave carry (#646): is a finished prerequisite's PR
open, merged or closed, and at which head commit?
:func:`merged_into` answers the flow's readiness question for a prerequisite no line of the
run carries (#647): is it merged into the DEPENDENT's target base — that repo and branch,
not just some branch?
:func:`merge_and_head` answers the follow-up when the dependent is cut from the run's line
for that base (#655): which commit did the merge put on the base, and which head did it
merge — so the flow can ask whether the line has either? Only a dependent built on the line
— one a seam keeps there (#727) — is asked it (#729): one on a base of its own, or on the
real base, is built from the base as fetched, so :func:`merged_into` is the whole answer.
The fold and the pre-wave carry ask it too, for a merged PR whose head is on neither the base
nor the line: a merge commit on the base then means a squash or rebase merge
(``integrate._squash_merged``, #626). So does the flow's readiness check, for a merge whose
record does not count (:func:`counts_into`): only a drop of the edge ends that hold.
:func:`has_patch` answers what comes before all of these (#839): does a bundle ship anything
to merge, and can that even be read? :func:`marked_for_this_patch` answers the one after it:
is that still the patch a PR's merge marker was written for? :func:`marked_for_merge` is the
one marker rule every merge-mode reader uses (#923): that answer for a bundle with no remark
round, and for one with a round record, whether the current round's publish is done and
recorded the hash of the ``patch.diff`` the bundle holds now.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from . import remark_round, state
from .config import Config

# The record's key beside ``merge_eligible`` (#839): :func:`patch_hash` of the patch that
# marker was written for.
MARKED_PATCH = "merge_eligible_patch"


def is_merged(cfg: Config, dep_id: str) -> bool:
    """True iff prerequisite ``dep_id``'s contribution is merged into its base.

    A close/no-fix prereq (COMPLETE with no patch) ships nothing to merge ⇒ ``True``. A
    prereq not yet COMPLETE, or accepted-but-unpublished, ⇒ ``False`` (wait). Otherwise
    the recorded PR's ``state`` is queried; ``MERGED`` ⇒ ``True``, and any ``gh`` failure
    is treated as not-merged. A prereq with a remark round that has not ended (#921, #923) ⇒
    ``False``, before any of that: the round's work (its ``patch.diff``, a delta on the PR's
    head, empty or not) is not shown merged anywhere until a merge-mode run has seen its PR
    merged into its target base at a head holding it (``remark_round.ended``), so not even a
    merged PR counts as holding what the prereq now ships. An ended round's PR is read like
    any other, and its ``patch.diff`` (the last round's delta) is never read as a close/no-fix.
    """
    d = cfg.find_bundle(dep_id)  # a merged prereq may be archived to completed/ (#171)
    if state.state(d) != state.COMPLETE:
        return False  # prereq hasn't even finished its own cycle
    in_round = remark_round.live(d)
    if in_round and not remark_round.ended(d):
        return False  # a round not ended: its work is not shown merged anywhere (#921, #923)
    patch = d / "patch.diff"
    if not in_round and (not patch.is_file() or not patch.read_text(encoding="utf-8").strip()):
        return True  # close/no-fix disposition — no contribution to wait on
    rec = _publish_record(d)
    pr_url = rec.get("pr_url") if rec else None
    if not pr_url:
        return False  # accepted but no PR published yet
    r = subprocess.run(["gh", "pr", "view", str(pr_url), "--json", "state"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(f"merged: could not read PR state for {dep_id} ({pr_url}); "
              "treating as not merged", file=sys.stderr)
        return False
    try:
        return json.loads(r.stdout or "{}").get("state") == "MERGED"
    except ValueError:
        return False


def merged_into(cfg: Config, dep_id: str, repo: str, base: str) -> bool:
    """True iff prerequisite ``dep_id``'s contribution is merged into ``repo`` @ ``base`` —
    the DEPENDENT's target, as ``publish._resolve_target`` resolves it (#647).

    :func:`is_merged` answers "did its PR merge?", into whatever branch the PR targeted. A
    ``"stacked-pr"`` record's PR may target an integration line, and an ``Onto branch``
    record (``"stacked"``) is a commit on another PR's branch, so either can read MERGED
    while ``base`` lacks the work. Here a merge counts only when the record says so
    (:func:`counts_into`). With no target to compare against (``repo`` or ``base`` empty: a
    dependent with no usable ``Repo + branch target``, which publish skips), any merge
    counts — :func:`is_merged`'s answer.

    Otherwise as :func:`is_merged`: a close/no-fix prereq (COMPLETE, empty or no patch, and
    no remark round record) ⇒ ``True``; not COMPLETE, no recorded PR, or a remark round that
    has not ended (#921, #923, whatever its PR reads), or ended on another base, ⇒ ``False``.
    An ended round's PR is read, never its ``patch.diff``. Fail-closed: a ``gh`` failure, ``gh``
    missing included (:func:`pr_state` guards it), is "not merged", said on stderr — never a
    traceback; a ``patch.diff`` that cannot be read is no close/no-fix, so its record
    decides (:func:`has_patch`, #839). Only ``flow._runnable`` and the pre-wave merge
    (``flow._merge_prereqs``, #839) call it; :func:`is_merged` and its callers keep their
    answer."""
    d = cfg.find_bundle(dep_id)  # a merged prereq may be archived to completed/ (#171)
    if state.state(d) != state.COMPLETE:
        return False
    in_round = remark_round.live(d)
    end = remark_round.end_of(d)[0] if in_round else None
    if in_round and end is None:
        return False  # a round not ended: its work is not shown merged anywhere (#921, #923)
    if end is not None and repo and base and end["base"] != base:
        print(f"merged: {dep_id}'s remark round ended with its PR merged into {end['base']}, "
              f"not {base}; treating as not merged into {repo} @ {base}", file=sys.stderr)
        return False
    if not in_round and has_patch(d) is False:
        return True  # close/no-fix disposition — no contribution to wait on
    rec = _publish_record(d)
    pr_url = rec.get("pr_url") if isinstance(rec, dict) else None
    if not pr_url:
        return False  # accepted but no PR published yet
    targeted = bool(repo and base)
    into = f" into {repo} @ {base}" if targeted else ""
    st = pr_state(str(pr_url))
    if st is None:
        print(f"merged: could not read PR state for {dep_id} ({pr_url}); "
              f"treating as not merged{into}", file=sys.stderr)
        return False
    if st[0] != "MERGED":
        return False
    if targeted and not counts_into(rec, repo, base):
        onto = " (an `Onto branch` commit)" if rec.get("mode") == "stacked" else ""
        print(f"merged: {dep_id}'s PR ({pr_url}) merged, but into "
              f"{rec.get('repo') or '?'} @ {rec.get('base') or '?'}{onto}; "
              f"treating as not merged{into}", file=sys.stderr)
        return False
    return True


def counts_into(rec: dict, repo: str, base: str) -> bool:
    """Whether a merge of the PR on publish record ``rec`` counts as a merge into ``repo`` @
    ``base`` (#647): the record's ``repo`` and ``base`` are those, and its mode is not
    ``"stacked"``. The one definition: :func:`merged_into` goes by it, and a squash or rebase
    merge whose record fails it needs its edge dropped, since no later merge will count
    (#626: ``integrate.DROP_PREREQ``)."""
    return (rec.get("mode") != "stacked" and rec.get("repo") == repo
            and rec.get("base") == base)


# Where :func:`merged_head` says that it could not read a PR's state: on stderr, unless a
# caller keeping its stderr lines back has set a function here (#893: the integration fold,
# while it runs one of a refresh's two attempts, ``integrate._said_into``). A context
# variable, so another thread's line never goes to it.
SAY: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "SAY", default=None)


def merged_head(cfg: Config, dep_id: str) -> str | None:
    """The head commit bundle ``dep_id``'s recorded PR merged with, or ``None`` (#593).

    Asks ``gh pr view <pr_url> --json state,headRefOid`` for the PR in ``publish.json``
    and returns ``headRefOid`` only when ``state`` is ``MERGED``. Fail-closed, as
    :func:`is_merged` is: no recorded PR, a PR not merged, a ``gh`` failure (``gh``
    missing included) or output it cannot parse all return ``None``, which the caller
    treats as "not known to be merged". A ``gh`` failure is said on stderr, or to the
    function in :data:`SAY` when one is set (#893).
    """
    rec = _publish_record(cfg.find_bundle(dep_id))
    pr_url = rec.get("pr_url") if isinstance(rec, dict) else None
    if not pr_url:
        return None
    try:
        r = subprocess.run(["gh", "pr", "view", str(pr_url), "--json", "state,headRefOid"],
                           capture_output=True, text=True)
    except OSError:
        r = None
    if r is None or r.returncode != 0:
        line = f"merged: could not read PR state for {dep_id} ({pr_url}); treating as not merged"
        say = SAY.get()
        if say is None:
            print(line, file=sys.stderr)
        else:
            say(line)
        return None
    try:
        info = json.loads(r.stdout or "{}")
    except ValueError:
        return None
    if not isinstance(info, dict) or info.get("state") != "MERGED":
        return None
    head = info.get("headRefOid")
    return head if isinstance(head, str) and head else None


def merge_and_head(cfg: Config, dep_id: str) -> tuple[str, str] | None:
    """``(merge commit, head)`` of bundle ``dep_id``'s recorded PR once it has merged, or
    ``None`` (#655): the commits a line can hold that show the merged work is on it.

    Asks ``gh pr view <pr_url> --json state,headRefOid,mergeCommit`` for the PR in
    ``publish.json``, and answers only when ``state`` is ``MERGED``. The merge commit
    (``mergeCommit.oid``) is the commit the merge put on the base, for a merge, squash or
    rebase merge alike. The head (``headRefOid``, as :func:`merged_head` reads it) is on
    the base only after a merge with a merge commit, but it is on any line a fold carried
    the PR's branch onto. Either is "" when ``gh`` reports none. Fail-closed and silent, as
    :func:`pr_state` is: no recorded PR, a PR not merged, a ``gh`` failure (``gh`` missing
    included) or output it cannot parse all return ``None``; the caller names the bundle and
    the reason."""
    rec = _publish_record(cfg.find_bundle(dep_id))
    pr_url = rec.get("pr_url") if isinstance(rec, dict) else None
    info = _pr_view(str(pr_url), "state,headRefOid,mergeCommit") if pr_url else None
    if info is None or info.get("state") != "MERGED":
        return None
    mc, head = info.get("mergeCommit"), info.get("headRefOid")
    oid = mc.get("oid") if isinstance(mc, dict) else None
    return (oid if isinstance(oid, str) else "", head if isinstance(head, str) else "")


def pr_state(pr_url: str) -> tuple[str, str] | None:
    """``(state, head)`` of the PR at ``pr_url`` (``gh pr view --json state,headRefOid``):
    ``OPEN`` / ``CLOSED`` / ``MERGED`` and its head commit ("" when none is reported), or
    ``None`` when it cannot be read — a ``gh`` failure (``gh`` missing included, guarded as
    :func:`merged_head` guards it) or output it cannot parse (#646). Silent: the caller
    names the bundle and the reason."""
    info = _pr_view(pr_url, "state,headRefOid")
    if info is None or not isinstance(info.get("state"), str):
        return None
    head = info.get("headRefOid")
    return info["state"], head if isinstance(head, str) else ""


def _pr_view(pr_url: str, fields: str) -> dict | None:
    """``gh pr view <pr_url> --json <fields>`` read as a JSON object, or ``None`` when it
    cannot be: ``gh`` missing (``OSError``), ``gh`` failing, or output that is not a JSON
    object. Silent — :func:`pr_state` and :func:`merge_and_head` share it (#655; the latter
    is asked only for a dependent built on the run's line, #729, and to recognise a squash or
    rebase merge, #626)."""
    try:
        r = subprocess.run(["gh", "pr", "view", pr_url, "--json", fields],
                           capture_output=True, text=True)
    except OSError:
        return None
    if r.returncode != 0:
        return None
    try:
        info = json.loads(r.stdout or "{}")
    except ValueError:
        return None
    return info if isinstance(info, dict) else None


def has_patch(d: Path) -> bool | None:
    """Does bundle ``d`` ship a contribution? ``True``: a non-empty ``patch.diff``. ``False``:
    none, or an empty one (a close/no-fix). ``None``: one that cannot be read (not text, or a
    read that failed), which may hold anything, so it is neither: merge mode waits on it and
    never merges it for a dependent (#839). A bundle file can be in any state, so this never
    raises, and a run is not lost to one bad bundle."""
    patch = d / "patch.diff"
    try:
        return patch.is_file() and bool(patch.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):   # ValueError covers a bad decode
        return None


def patch_hash(d: Path) -> str | None:
    """The sha256 of bundle ``d``'s ``patch.diff`` as it is now, every byte counting, or
    ``None`` when it cannot be read (#839)."""
    try:
        return hashlib.sha256((d / "patch.diff").read_bytes()).hexdigest()
    except OSError:
        return None


def marked_for_this_patch(d: Path, rec: dict) -> bool:
    """Was the merge marker in ``d``'s record ``rec`` written for the ``patch.diff`` ``d`` holds
    now (#839)? The record survives an iterate, so after a rebuild that never reached the PR
    (a publish that failed before its push, or ``--no-publish``) the marker is still there and
    the PR's head is still the older attempt. A marker with no hash says nothing about that
    head, so it is not trusted either."""
    now = patch_hash(d)
    return now is not None and rec.get(MARKED_PATCH) == now


def marked_for_merge(d: Path, rec: dict) -> bool:
    """Does ``d``'s publish record ``rec`` mark its PR for a merge-mode run, for the patch ``d``
    holds now (#839, #923)? The one rule every merge-mode reader of the marker uses: the
    pre-wave walk and the way out of a dependent held for it (``flow._merge_prereqs``,
    ``flow._merge_way_out``).

    ``merge_eligible`` must be ``true``. Then, for a bundle with no remark round record,
    :func:`marked_for_this_patch`. For a bundle with one (``remark_round.live``, ended or not)
    ``patch.diff`` is only the last round's delta, so the marker's own hash says nothing about
    what the PR holds: the current round's publish must be done (``remark_round.pushed_entry``)
    and the sha256 of today's ``patch.diff`` must be the hash that publish recorded for that
    round (``remark_round.round_patch``), a missing ``patch.diff`` read as an empty delta, as
    that publish reads it. A record that cannot be read, or one with no hash for its current
    round, is not marked (fail closed). Nothing here reads an ``iteration-v*/`` archive."""
    if rec.get("merge_eligible") is not True:
        return False
    rr = remark_round.read(d)
    if rr is None:
        return marked_for_this_patch(d, rec)
    entry, bad = remark_round.pushed_entry(rr)
    try:
        now: str | None = hashlib.sha256((d / "patch.diff").read_bytes()).hexdigest()
    except FileNotFoundError:
        now = hashlib.sha256(b"").hexdigest()
    except OSError:
        now = None
    return (entry is not None and not bad and now is not None
            and remark_round.round_patch(rr) == now)


def _publish_record(d: Path) -> dict | None:
    """The bundle's ``publish.json`` (the recorded PR), or ``None`` if absent/unreadable."""
    pj = d / "publish.json"
    if not pj.exists():
        return None
    try:
        return json.loads(pj.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
