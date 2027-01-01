"""Publish — the **closing work of Check**: contribute an accepted fix as a draft PR.

Publishing is NOT a new PDCA beat. Check already owns the gates (including T4
contribution conformance) and the human sign-off; turning the accepted fix into a
draft pull request whose upstream CI the human weighs is the *contribution arm of
the same beat*. Once a bundle is accepted at sign-off (``state.COMPLETE``), this:

    contribution leaf → commit-msg.txt + pr-description.md     (the T4 gate's inputs)
    → T4 gate (must pass)
    → branch from upstream/<base> → git apply → commit → push → ``gh pr create --draft``
    → STOP.

STOP discipline: it never marks a PR ready or merges — that stays the human's
sign-off disposition. The mechanics are deterministic ``git``/``gh`` subprocesses
(no model decides control flow); the prose is written by the *publisher* leaf.

Project-specifics are config-driven (``pdca.toml``): the branch pattern
(``[publisher].fix_branch_pattern`` / ``feature_branch_pattern``) and the
repo→checkout map (``[publisher.checkouts]``, with the sibling convention as the
fallback). The issue trailer the T4 gate enforces is ``[tracker].issue_trailer``.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

from . import (brief, gates, hold, leaves, merged, progress, signoff, state, unfinished, waves,
               worktree)
# Aliased: `publish()` builds a local `record = {...}` (its publish.json payload,
# below) that would shadow the module name at the #317 call-in.
from . import record as record_mod
from . import checkout_baseline
from .config import Config
# A bundle's target and its checkout are resolved in a module of their own (#1076), so the
# footprint sweep and the doctor resolve them without loading this module and `leaves`.
# Each name is bound here too: every `publish.<name>` a caller reads, or a test patches,
# still resolves.
from .targets import _checkout_path, _resolve_target, _slugify

COMMIT_MSG = "commit-msg.txt"
PR_BODY = "pr-description.md"
# The wave driver records the run's integration branch here for a wave>0 bundle, so its
# Do worktree is cut from the prior waves' folded work (#wave-model); its PR targets the
# real base (#593). Absent ⇒ build and cut the PR branch off the target base.
STACK_BASE_FILE = "stack-base"
# Beside it, the line commit the run's last fold pushed (one SHA) — the commit the bundle
# was built on, and the one publish cuts its PR branch from (#593). Ignored without a
# `stack-base`; absent (a dry-run, or a marker older than #593) ⇒ cut from the branch.
STACK_BASE_TIP_FILE = "stack-base-tip"
# The pre-push host-CI record (issue #311): the [gates] host_ci rows as run against the
# pinned base + patch.diff tree, written when the gate REFUSES (so the refusal survives
# for the human, naming the command and the base) and removed again once they pass.
HOST_CI_JSON = "host-ci.json"


class Texts(NamedTuple):
    """A bundle's two contribution texts as the T4 gate passed them (:func:`_through_t4`). These are
    committed and sent, whatever the bundle's files hold by then: what outlived an unfinished beat
    can write there at any time (#1297)."""
    commit_msg: bytes
    pr_body: bytes


#: Of a bundle that had nothing to publish when :func:`draft_texts` looked: T4 passed no text of it.
_NO_TEXTS = Texts(b"", b"")


def _has_texts(d: Path) -> bool:
    return (d / COMMIT_MSG).is_file() and (d / PR_BODY).is_file()


def _read_texts(d: Path) -> Texts | None:
    """What the bundle's files hold now, or None where one of the two cannot be read."""
    try:
        return Texts((d / COMMIT_MSG).read_bytes(), (d / PR_BODY).read_bytes())
    except OSError:
        return None


def _ensure_texts(cfg: Config, d: Path, *, dry_run: bool = False) -> bool:
    """Draft the two contribution artifacts with the publisher leaf if absent (only-if-
    missing, so re-runs never clobber an edited text); False when still missing after.

    The leaf can write git config or hooks into any checkout by its path, and publish's own
    git there would run them (#933). So what git reads in each goes on record before the
    session, and is compared when it ends, however it ends. If it cannot go on record, the
    leaf is not started; a ``dry_run`` then goes on without the texts (True)."""
    if not _has_texts(d):
        print("publish: drafting contribution artifacts "
              f"({COMMIT_MSG} / {PR_BODY})…", file=sys.stderr)
        unrecorded = checkout_baseline.before_session(cfg, d)
        if unrecorded:
            print(f"publish: the publisher leaf is not started: {unrecorded}. Make it writable, "
                  f"or write {d / COMMIT_MSG} and {d / PR_BODY} yourself, and publish again.",
                  file=sys.stderr)
            if dry_run:
                return True
        else:
            try:
                # The leaf writes the two, and nothing else is left out of an unfinished beat's
                # record: that stays until the push is done and the PR is open, and either can
                # fail yet (#1297).
                if not unfinished.may_write(d, "publish", only=(COMMIT_MSG, PR_BODY)):
                    return False
                leaves.run_publish(d, cfg)
            finally:
                checkout_baseline.after_session(cfg, d, dry_run=dry_run)
    if not _has_texts(d):
        print(f"publish: {COMMIT_MSG} / {PR_BODY} still missing — aborting", file=sys.stderr)
        return False
    return True


def draft_texts(cfg: Config, d: Path, *, run_t4: bool = True, draft: bool = True
                ) -> Texts | bool:
    """Pre-pass (issue #295): make bundle ``d`` text-ready for publishing — NO git/gh.

    Drafts the two contribution artifacts (``commit-msg.txt`` / ``pr-description.md``)
    if absent and runs the T4 contribution gate over them, so the flow can generate and
    validate EVERY accepted bundle's publishing texts before any mechanical publishing
    starts — a mid-wave drafting failure then blocks only its bundle, never leaves a
    wave half-pushed.

    ``run_t4=False`` is the flow's DRAFT-ONLY phase (#295 review round 2): publisher
    leaves run from the shared project root, so a later bundle's leaf can touch an
    earlier bundle's artifacts — validation is therefore a separate pass the flow runs
    only after EVERY leaf has finished, so T4 always judges the final contents.

    ``draft=False`` is the flow's VALIDATION-ONLY phase (#295 review round 4): a
    missing artifact there means a later leaf DELETED it, and re-drafting would invoke
    the publisher leaf again mid-validation — reopening the exact shared-root mutation
    window the phase split closes (in a ≥3-bundle wave, the re-draft can mutate a
    bundle T4 already passed). Validation fails on missing files instead.

    Returns True when the draft-only phase succeeded, and once T4 ran the :class:`Texts` it
    passed, for :func:`publish` to take. Where there is legitimately nothing to draft (not
    COMPLETE, a close/no-fix empty patch, no usable target), those are empty, which is no
    failure either: :func:`publish`'s own guards re-decide and report those with their richer
    messages. False = drafting or T4 failed: do not enter the mechanics loop. (The
    ``--no-issue``/pending-id narrow T4 mode stays exclusive to :func:`publish` — the
    flow never publishes pending-id, so this pre-pass always gates in the default
    id-known mode.)
    """
    if state.state(d) != state.COMPLETE:
        return _NO_TEXTS
    patch = d / "patch.diff"
    if not patch.is_file() or not patch.read_text(encoding="utf-8").strip():
        return _NO_TEXTS                             # close/no-fix: nothing to contribute
    repo_spec, base, _slug = _resolve_target(d)
    if not repo_spec or not base:
        return _NO_TEXTS                             # non-contributing cycle
    if draft:
        if not _ensure_texts(cfg, d):
            return False
    elif not ((d / COMMIT_MSG).is_file() and (d / PR_BODY).is_file()):
        print(f"publish: {COMMIT_MSG} / {PR_BODY} missing at validation for {d.name} — "
              "a later draft removed them? NOT re-drafting mid-validation; the bundle "
              "is not ready.", file=sys.stderr)
        return False
    return (_through_t4(cfg, d) or False) if run_t4 else True


def publish(
    cfg: Config,
    issue_id: str,
    *,
    dry_run: bool = False,
    open_pr: bool = True,
    by: str = "",
    today: str | None = None,
    skip_if_no_target: bool = False,
    pending_id: bool = False,
    texts_prevalidated: Texts | bool = False,
) -> int:
    """Contribute an accepted bundle's fix as a draft PR. Return a process code, or
    ``unfinished.UNWRITTEN``: its branch is pushed, but ``publish.json`` could not be written.

    ``skip_if_no_target`` (set by the flow): a bundle whose brief names no upstream
    ``Repo + branch target`` is a non-contributing cycle (e.g. an internal fix) —
    warn and return 0 rather than erroring, so it doesn't fail the continuous flow.

    ``pending_id`` (``--no-issue``): the first-class "no tracker id yet" path. A
    project may need to contribute before a tracker number is assigned; rather than a
    magic ``Fixes #0000`` placeholder, declare it here. The T4 contribution gate then
    runs in the **narrow pending-id mode** (#384): ``$PDCA_PENDING_ID`` is exported so
    the registered checker drops exactly the tracker-id requirement (``contribcheck
    --no-issue``) — every other contribution rule still hard-blocks the push. The
    bundle is recorded ``id_pending`` so the human adds the real id and re-gates T4
    before marking the PR ready. The publisher leaf omits the trailer (no invented
    id) in this case.

    ``texts_prevalidated`` (set by the flow, #295 review): the caller already ran
    :func:`draft_texts` — drafting AND the T4 gate — over this bundle, so this call is
    mechanics-only. Skipping the second T4 run matters beyond cost: a transient or
    stateful T4 command that passed the pre-pass but failed here would recreate the
    half-published wave the pre-pass exists to prevent. Direct ``pdca publish`` never
    sets it, keeping the lazy draft+gate path self-contained. What is committed and sent is
    the :class:`Texts` that call returned; True has none, so the bundle's files are read now.
    """
    d = cfg.bundle(issue_id)
    today = today or datetime.date.today().isoformat()

    # Before anything of it is read: what an unfinished beat left in it is no evidence (#1297).
    # A record that holds nothing stays until the first write below, behind every refusal.
    if unfinished.stopped(d, "publish"):
        return 1

    # Guard — publish is Check's CLOSING act: only on an accepted bundle.
    s = state.state(d)
    if s != state.COMPLETE:
        print(f"publish: {d.name} is {s}, not COMPLETE — accept it at sign-off first",
              file=sys.stderr)
        return 1

    # Close-disposition bundle (issue #60): an accepted close / no-fix outcome has no
    # patch.diff, so there is nothing to `git apply` / open a PR for. This is not a
    # failure — close the tracker item by hand. Return 0 so the continuous flow's
    # publish-on-accept doesn't error (mirrors skip_if_no_target).
    #
    # A 0-byte / whitespace-only patch.diff counts as "no patch" too (issue #95): a
    # verify-first close can leave an empty patch.diff behind, and `is_file()` alone
    # would let it past this guard — after which `git apply` is a no-op and the commit
    # fails with "nothing to commit". Treat empty content the same as a missing file.
    patch = d / "patch.diff"
    if not patch.is_file() or not patch.read_text(encoding="utf-8").strip():
        print(f"publish: {d.name} has no (non-empty) patch.diff (close / no-fix "
              "disposition) — nothing to contribute; close the tracker item by hand.",
              file=sys.stderr)
        return 0

    # Resolve the target from the brief (the contribution's where).
    repo_spec, base, slug = _resolve_target(d)
    if not repo_spec or not base:
        msg = (f"publish: brief has no usable 'Repo + branch target' "
               f"(got repo={repo_spec!r} base={base!r})")
        if skip_if_no_target:
            print(msg + " — skipping publish (no upstream contribution).", file=sys.stderr)
            return 0
        print(msg, file=sys.stderr)
        return 1

    # Artifacts the T4 gate needs — write them with the publisher leaf if absent, then
    # gate them. Skipped wholesale when the flow's pre-pass already drafted AND gated
    # (texts_prevalidated, #295 review) — re-running a transient/stateful T4 here could
    # fail mid-wave AFTER siblings pushed, recreating the half-published state the
    # pre-pass exists to prevent. The lazy path keeps direct `pdca publish`
    # self-contained, and is idempotent — only-if-missing.
    # From here on `texts` is what T4 passed, and the bundle's own files are not read again: what
    # else can write there may do so once T4 is over (#1297).
    texts = texts_prevalidated if isinstance(texts_prevalidated, Texts) else None
    if not texts_prevalidated:
        if not _ensure_texts(cfg, d, dry_run=dry_run):
            return 1

        # T4 contribution gate — the artifacts MUST pass before anything is pushed, in
        # BOTH modes. Under pending_id (--no-issue) the gate itself runs in the narrow
        # pending-id mode (#384): the one thing legitimately missing is the
        # not-yet-assigned tracker id, so exactly that requirement is dropped — by the
        # checker (`contribcheck --no-issue` via $PDCA_PENDING_ID), not by waving the
        # whole failed gate through as a printed flag, which also amnestied a broken PR
        # body / commit message. Whatever still fails here is a real defect that blocks
        # the push. The bundle is still recorded id_pending so the human adds the id
        # and re-gates T4 before ready. A dry run whose session could not start has no texts
        # to gate (:func:`_ensure_texts`).
        if _has_texts(d) or not dry_run:
            texts = _through_t4(cfg, d, pending_id=pending_id)
            if texts is None:
                return 1
    elif texts is None:
        # Defensive: prevalidated promises the texts exist; a vanished artifact means
        # the promise no longer holds — refuse rather than push without a commit message.
        texts = _read_texts(d)
        if texts is None:
            print(f"publish: {COMMIT_MSG} / {PR_BODY} missing despite prevalidation — "
                  "aborting", file=sys.stderr)
            return 1
    if texts is not None and not texts.commit_msg.strip():
        # `_NO_TEXTS`: what there is to publish by now, the flow's T4 run never saw. (An empty
        # message that passed is refused too: git takes none.)
        print(f"publish: no commit message of {d.name} passed the T4 gate — nothing was pushed; "
              f"check {COMMIT_MSG} and retry", file=sys.stderr)
        return 1

    # None mode's edge refusal (#844) — files only, before any git step and before the `Onto
    # branch` hand-off, so it covers an `Onto branch` bundle too and its message is the one
    # shown. Under `[driver].wave_mode = "none"` a dependent waits for its prerequisite's PR to
    # merge into its own base, so an edge no merge could ever release (`waves.never_land`) is
    # never published there: the flow refuses one before it builds it, and this catches one
    # that reaches publish anyway (an edge added mid-run, a bundle published by hand). An edge
    # whose prerequisite could land is not refused, whatever its PR's state: publish asks no
    # host (a hand publish does not wait for that merge). The flow's no-PR hold reads the
    # same refusal (:func:`none_base_refusal`).
    if cfg.wave_mode == "none":
        refusal = _none_edge_refusal(cfg, d)
        if refusal:
            print(refusal, file=sys.stderr)
            return 1
        # A PR a stack-mode publish chained onto a `Stacks on` parent's branch (#844): this
        # publish moves its branch while it is open, so say so before any git step. A warning,
        # not a refusal: the files cannot show whether that PR is still open.
        moved = stacked_pr_warning(cfg, d, _publish_record(d))
        if moved:
            print(f"publish: warning — {moved} Publish asks no host, so it cannot tell whether "
                  "that PR is open, and goes on.", file=sys.stderr)

    # Stack mode (issue #54): the brief names an existing PR's head branch — contribute a
    # commit onto it instead of a new PR. The shared spine above (guard, target, artifacts,
    # T4) already ran; the branch/steps/PR step are what differ.
    onto = brief.onto_branch(d / "brief.md")
    if onto is not None:
        return _publish_stacked(cfg, d, repo_spec, onto, texts,
                                dry_run=dry_run, by=by, today=today, pending_id=pending_id)

    # Auto-stacked chain (issue #123): the brief `Stacks on:` a prereq whose branch was
    # produced earlier in THIS run — build + publish a NEW draft PR based on that branch (a
    # separate stacked PR), not on the target base. Distinct from `Onto branch` (#54), which
    # appends a commit to one existing PR. The base is derived from the prereq's publish.json
    # (never hand-written — it doesn't exist at Plan time). A wave's recorded stack base wins,
    # as in :func:`_stack_base_branch`, where the marker decision applies one
    # (:func:`applied_stack_base`, #927: never under `[driver].wave_mode = "none"`). Under
    # that mode no `Stacks on` chains either (:func:`_stack_parents`, #844): the PR is cut from
    # and opened against the target base.
    marker = applied_stack_base(cfg, d)
    wave_base = marker.branch()
    wave_tip = marker.tip()
    stack_branch = wave_base or _stacks_on_branch(cfg, d)
    parents = _stack_parents(cfg, d)
    if parents and not stack_branch:
        by, release = unfinished.told(cfg.bundle(parents[0]))
        print(f"publish: {d.name} `Stacks on` {parents[0]}{by}, so the branch its PR belongs on is "
              f"not known (#1297). {release}, then re-run." if by else
              f"publish: {d.name} `Stacks on` a prereq with no published branch yet — the "
              "prereq must publish first (the flow schedules this).", file=sys.stderr)
        return 1

    branch = _branch_name(cfg, d, slug)
    summary_line = (f"<the first line of {COMMIT_MSG}>" if texts is None else
                    texts.commit_msg.decode("utf-8").splitlines()[0])
    repo = _checkout_path(cfg, repo_spec)

    git = lambda *a: ["git", "-C", str(repo), *a]
    base_remote = cfg.base_remote
    own_repo = base_remote == "origin"
    # Stacked: cut the dependent's branch off the PARENT / integration branch (on origin) so it
    # carries the predecessors' work; otherwise off the target base (#123). A wave>0 bundle is
    # cut from the line commit it was built on, when the run recorded one (#593): the line
    # keeps growing after its wave, so a held bundle published later off the branch as it is
    # THEN would carry later waves' work into its PR against the real base. That commit IS
    # `checkout_base`, so the host-CI gate below fetches, pins and certifies the same commit
    # (its `host_ci_base` is the recorded tip), and `_line_tip_refusal` first checks the line
    # still holds it. pr_base is what `gh --base` gets — and it MUST be a branch in the
    # upstream (`--repo`) repo. The rule is `_checkout_base`, which the flow's accept-time
    # same-wave check builds a bundle's would-be commit on too (#782, `cut_base`).
    checkout_base, cut_from_tip = _checkout_base(cfg, base, wave_base=wave_base,
                                                 wave_tip=wave_tip, stack_branch=stack_branch)
    # A wave>0 bundle (a recorded `stack-base`) opens its PR against its REAL target base, on
    # the own-repo and fork paths alike (#593): the integration branch is a run-scoped
    # staging line, and a PR merged into it never reaches the target. The PR carries every
    # earlier-wave branch on the line, not only its own predecessors', and shows their
    # changes until they merge. Those are the commits of their own PRs (the fold merges the
    # published branches, never re-applied copies), so merging the stack bottom-up with
    # merge commits lands every wave on the target. Once they have all merged, this PR's diff
    # against the base is its own change when the line is a plain chain (one branch per
    # earlier wave, no newer base taken in). Otherwise a fold merge commit joined histories
    # the base got separately, and the PR can keep showing an already-merged change until its
    # branch is updated from the base (GitHub's "Update branch"); integrate's module docstring
    # has the detail.
    # Only a hand-declared legacy `Stacks on:` parent (no stack-base) keeps the parent branch
    # as the `--base` on own-repo (#123). A fork can never `--base` a branch on origin (the
    # fork), so a fork PR always opens against the upstream base (#185). Merge mode records
    # no stack-base, and its own guard (#411, below) judges the base this picks, unchanged.
    # The rule is `_pr_base`, which the flow's no-PR hold reads too (#926).
    pr_base = _pr_base(cfg, base, wave_base=wave_base, stack_branch=stack_branch)
    # Merge-mode base guard (#411) — fail-closed, BEFORE any branch/push/PR work. Under
    # `[driver].wave_mode = "merge"` the driver merges each accepted bundle's PR "into its
    # base" (merge.py:32-33), unattended, mid-flow — whatever base that PR happens to carry.
    # So a PR opened against a branch THIS run produced silently lands the fix in another
    # bundle's branch instead of the shared target, and the wave still reports success.
    # Refuse here first: the publisher is an interactive step with a human present, and a
    # PR never opened against a run-produced branch leaves the merge nothing wrong to
    # merge. Merge time checks again (`merge._target_base`, issue #500) for a PR this guard
    # never saw — one an earlier run opened, or one whose base was edited on the host since
    # — and retargets it to `base`, or refuses. Same shape as the `Stacks on` refusal above
    # (stderr, return 1, nothing pushed). Stack mode — the default — is untouched: chaining
    # onto a predecessor is correct there, because nothing is ever merged for you.
    # None mode's base guard (#927), the same shape, on the same records as route 2: a target
    # base that is a branch another bundle published builds on that bundle's work, which
    # `[driver].wave_mode = "none"` puts under no bundle (a declared edge waits for the merge
    # into the dependent's base, #844). Matched by the branch name alone
    # (:func:`_none_base_refusal`).
    # Both guards are asked once more right before the push (#1297), as `not_shared`.
    def not_shared() -> str:
        return (_merge_base_refusal(cfg, d, repo_spec, pr_base, base)
                if cfg.wave_mode == "merge" else
                _none_base_refusal(cfg, d, base) if cfg.wave_mode == "none" else "")

    if refusal := not_shared():
        print(refusal, file=sys.stderr)
        return 1
    steps = [
        git("fetch", "origin" if stack_branch else base_remote),
        git("checkout", "-B", branch, checkout_base),
        git("apply", str((d / "patch.diff").resolve())),
        # `commit -a` stages only modified-tracked files and would silently drop the
        # patch's NEW files (the regression test — the most important file in a fix
        # PR). Stage everything the patch did, then commit — the checkout is clean
        # (checkout -B off upstream + the _check_repo guard), so `add --all` picks up
        # exactly the patch's files (modified and added), nothing stray.
        git("add", "--all"),
        # `-s` adds the Signed-off-by trailer (DCO) from the committer identity in the
        # target checkout, so a DCO-gated host accepts the PR by construction; harmless
        # on non-DCO hosts (issue #81). "-": the message comes from `texts`, by stdin.
        git("commit", "-s", "-F", str((d / COMMIT_MSG).resolve()) if dry_run else "-"),
        # `--force-with-lease`, not a plain push: re-publishing a rebuilt bundle (after
        # `signoff --iterate-do`) commits a FRESH `checkout -B branch origin/<base>` off
        # the current base, which is not a fast-forward of the previous attempt already on
        # the PR branch — a plain push is rejected and the re-Done bundle never publishes
        # (#108). The lease is safe: `fetch` above refreshed `origin/<branch>`, so the
        # force refuses if the remote moved unexpectedly, and it still creates the branch
        # on a first publish.
        git("push", "--force-with-lease", "-u", "origin", branch),
    ]
    # Real run: the checkout must exist with the base + push remotes. Do/Check edit the
    # target in place, so the tree is normally dirty — stash it (publish re-applies the
    # fix from patch.diff onto a fresh branch, it doesn't use the working tree) and
    # restore it afterward, so edit-in-place and a clean publish checkout coexist (#83).
    # Before the owner below is looked up: no git command here comes before the #933 guard.
    if not dry_run:
        rc = _check_repo(repo, repo_spec, required_remotes={base_remote, "origin"}, cfg=cfg,
                         base="" if cut_from_tip else checkout_base)
        if rc != 0:
            return rc
    # A fork-based PR's --head must be OWNER:BRANCH — `gh` resolves a bare branch name
    # against the *base* repo (where the fork branch doesn't exist) and fails with
    # "Head ref must be a branch". The branch lives on origin (the fork).
    owner = _fork_owner(repo) or repo_spec.split("/")[0]
    head = f"{owner}:{branch}"
    # Normalize the PR body's tracker refs (#233 + #238 review): bare the closing-keyword
    # trailer so GitHub auto-closes on merge, and deterministically ensure a clickable
    # `[#id](url)` reference off that trailer when a URL pattern is configured. Done AFTER
    # the T4 gate (which sees the model's raw output), on the text that passed it.
    body = b"" if texts is None else _normalize_tracker_refs(cfg, d, issue_id, texts.pr_body)
    if body is None:
        return 1
    pr_cmd = ["gh", "pr", "create", "--draft", "--repo", repo_spec, "--base", pr_base,
              "--head", head, "--title", summary_line,
              "--body-file", str((d / PR_BODY).resolve())]

    if dry_run:
        kind = "draft PR"
        if stack_branch:
            kind = ("stacked draft PR" if pr_base == stack_branch
                    else "stacked draft PR (fork: cumulative diff vs base)" if not own_repo
                    else "stacked draft PR (cumulative diff vs base)")
        print(f"publish --dry-run — {d.name} → {kind} on {repo_spec} ({branch} → {pr_base}):")
        print(f"  # stash the target working tree (Do/Check leave it dirty), restore it after")
        if cut_from_tip:
            print(f"  # line-tip guard (#593): fetch --prune origin and refuse, pushing "
                  f"nothing, unless the recorded tip {wave_tip} is still on "
                  f"origin/{stack_branch} (else re-drive it in a new run)")
        if cfg.host_ci_checks:
            print(f"  # host CI gate (#311): fetch, pin the exact {checkout_base} commit the "
                  f"push will build on, and run {len(cfg.host_ci_checks)} declared command(s) "
                  "against base + patch.diff in an ephemeral worktree — ANY non-zero exit "
                  "blocks the push")
        for c in steps + ([pr_cmd] if open_pr else []):
            print("  " + " ".join(shlex.quote(x) for x in c))
        return 0

    # What the record of the push takes from the bundle is read before that is judged for the last
    # time (right before the push, below). A row that outlived its driver can have written to it
    # once the push is done, and is not to keep that from being recorded (#1297).
    by = by or _signoff_by(d) or cfg.author or "unknown"
    stacks_on = brief.stacks_on(d / "brief.md")

    if cut_from_tip:
        # Never cut from an orphaned tip (#593): once a later run's first fold has replaced
        # the line, the recorded commit is on no line, and a PR cut from it would carry work
        # no fold of this target holds any more. Refuse before anything is pushed.
        refusal = _line_tip_refusal(d, repo, wave_tip, stack_branch)
        if refusal:
            print(refusal, file=sys.stderr)
            return 1
    # A stacked PR, or one others build on, must merge-commit, not squash (#123, #626).
    if stack_branch or _others_build_on(cfg, d):
        _warn_if_squash_only(repo_spec)

    # Host-only CI parity gate ([gates] host_ci, issue #311): the declared commands must
    # pass against the tree the push would publish, before anything is pushed. The T4
    # gate above runs with cwd=cfg.root against the tree BEFORE patch.diff is applied,
    # so it structurally cannot see content that arrives in the patch (the wyrd `typos`
    # class: Check green, PR opens red on a required status). The gate fetches and PINS
    # the exact base commit; the plan's `checkout -B` is then rebased onto that same
    # commit so the certified tree IS the pushed tree even when the base advanced since
    # Check (iteration-1 C5). Undeclared ⇒ ci_base stays "" and the steps run unchanged.
    ci_ok, ci_base = _host_ci_passes(cfg, d, repo,
                                     "origin" if stack_branch else base_remote,
                                     checkout_base)
    if not ci_ok:
        return 1
    if ci_base or cut_from_tip:
        steps = _pin_checkout(steps, git, branch, ci_base or wave_tip)

    # The patch `git apply` below pushes, as a digest on the record (#865): the record outlives
    # an iterate, so a rebuild that never reaches this PR has another digest, and a merge of
    # this PR is not counted as that rebuild's work (`merged.merged_into`).
    digest = merged.patch_hash(d)
    orig_ref = _current_ref(repo)
    stashed = _stash_worktree(repo)
    try:
        for c in steps:
            # Judged once more before what cannot be undone: a row that outlived its driver can
            # have written since. Its record goes only once `publish.json` is written, and stays
            # then too if no PR could be opened (#1297).
            if c[3] == "push" and not unfinished.may_act(d, "publish"):
                return 1
            # Another bundle can be held since the base guard read its publish record.
            if c[3] == "push" and (refusal := not_shared()):
                print(refusal, file=sys.stderr)
                return 1
            print("→ " + " ".join(c[3:]))  # drop the `git -C <repo>` prefix in the echo
            if subprocess.run(c, input=_message(c, texts)).returncode != 0:
                hint = " (patch may not apply against %s/%s — rebase the fix)" % (base_remote, base) \
                    if c[3] == "apply" else ""
                print(f"publish: step failed: {' '.join(c)}{hint}", file=sys.stderr)
                return 1
        # Where the branch was cut from (#723): the parent of the one commit just made on
        # it. A bundle's own base counts this bundle's work above it, so a base moved since
        # (rewound, force-pushed) cannot make that base's old commits look like its own.
        cut = subprocess.run(git("rev-parse", "--verify", "--quiet", f"{branch}^"),
                             capture_output=True, text=True)
        cut_from = (cut.stdout or "").strip() if cut.returncode == 0 else ""
    finally:
        _restore_worktree(repo, orig_ref, stashed)

    pr_url = ""
    pr_failed = False
    if open_pr:
        print("→ gh pr create --draft …")
        # The branch is already on origin, so a `gh pr create` that RAISES (`gh` not
        # installed: FileNotFoundError, or anything else) is a failure after the push,
        # exactly like an rc-1 one (#632): take the same path — record the pushed branch
        # with an empty pr_url, return 1 — so the flow and the fold count it as pushed.
        try:
            with tempfile.TemporaryDirectory(prefix="pdca-pr-body-",
                                             ignore_cleanup_errors=True) as tmp:
                sent = Path(tmp, d.name, PR_BODY)     # `body`, not the bundle's file (above)
                sent.parent.mkdir()
                sent.write_bytes(body)
                r = subprocess.run([*pr_cmd[:-1], str(sent)], capture_output=True, text=True)
        except Exception as exc:  # noqa: BLE001 — any raise here comes after the push
            r = subprocess.CompletedProcess(pr_cmd, 1, "",
                                            f"{type(exc).__name__}: {exc}")
        out = (r.stdout or "").strip()
        if r.returncode != 0:
            print(r.stderr, file=sys.stderr)
            # Under `[driver].wave_mode = "none"` (#928) a failed create, whatever failed, is
            # followed by one look for an open PR from the branch: an iterated bundle's earlier
            # attempt may still be open from it, which the push above updated and for which
            # `gh pr create` opens no second one. A PR found is recorded on the evidence a
            # create that succeeded gives (this push, this branch and owner, `pr_base`), and
            # publish ends as if it had opened it. Any other answer is no PR, as before; other
            # modes never look.
            if cfg.wave_mode == "none":
                pr_url = _one_open_pr(repo_spec, branch, owner, pr_base)
            pr_failed = not pr_url
            if pr_url:
                edit = ["gh", "pr", "edit", pr_url, "--title", summary_line,
                        "--body-file", str((d / PR_BODY).resolve())]
                now = _read_texts(d)     # that file is not `body` where something wrote it since
                first = ("" if now is not None and now.pr_body == body else
                         f"check {PR_BODY} first, as it no longer holds the text that passed T4, "
                         "and ")
                print(f"publish: {pr_url}, the open PR from {branch} into {pr_base}, now holds "
                      "the pushed branch; it is recorded as this bundle's PR.", file=sys.stderr)
                print("publish: its title and body may come from an earlier attempt; to update "
                      f"them, {first}run: " + " ".join(shlex.quote(x) for x in edit),
                      file=sys.stderr)
        else:
            print(out)
            pr_url = out.splitlines()[-1] if out else ""
        if pr_failed:
            # A PR opened by hand, or one already open from this branch (`gh pr create` opens
            # no second one, and the push above updated it), is on no record until its URL is
            # in publish.json, and the flow holds the bundle as on no PR till then (#926).
            # Under `[driver].wave_mode = "none"` (#927) the step is the re-run alone, not a
            # PR opened by hand.
            step = (f"Re-run `pdca publish {issue_id}`. If a PR from {branch} into {pr_base} "
                    f"is already open" if cfg.wave_mode == "none" else
                    f"Open the draft PR by hand, or re-run `pdca publish {issue_id}`. If you "
                    f"open it by hand, or a PR from {branch} into {pr_base} is already open")
            print(f"\n!!! publish: branch {branch} is pushed to origin, but "
                  "`gh pr create` FAILED — no draft PR was opened.\n"
                  f"    {step} (`gh pr create` opens no second one), put that PR's URL in "
                  f"{d / 'publish.json'}'s `pr_url`: until then `pdca flow` holds {d.name} as "
                  "on no PR. This is NOT done.\n",
                  file=sys.stderr)

    record = {
        "mode": "stacked-pr" if stack_branch else "new-pr",
        "branch": branch, "pr_url": pr_url, "base": pr_base, "repo": repo_spec,
        "by": by, "date": today,
        "id_pending": pending_id, merged.PATCH_DIGEST: digest,
    }
    if ci_base:
        # The base commit the host-CI gate certified — and, via _pin_checkout, the exact
        # parent the pushed branch was built on (#311): auditable certified == pushed.
        record["host_ci_base"] = ci_base
    if cut_from:
        record["cut_from"] = cut_from
    if stack_branch:
        record["stacks_on"] = stacks_on
    rc = unfinished.record_step(d, "publish", "publish.json", record, done="the push",
                                again=pr_failed)

    # A requested-but-failed PR is a partial run, not a success — the branch is
    # pushed but the cycle isn't done. Exit non-zero so `flow` doesn't read the
    # empty pr_url as "published".
    if pr_failed:
        return rc or 1

    print(f"\nDraft PR prepared on {repo_spec} ({branch} → {pr_base}).")
    if pr_url:
        print(f"  {pr_url}\n  watch CI:  gh pr checks {pr_url} --watch")
    if pending_id:
        print("  ⚠ id_pending: contributed without a tracker id — add the trailer "
              "(Fixes #N) and re-run T4 before marking the PR ready.")
    print("  STOP: review CI, then mark it ready / merge yourself — the human's step.")
    # Recording call-in (#317): strictly AFTER the publish.json write above — never
    # mid-publish — and best-effort ([records] mode "off", the default, is a no-op).
    record_mod.after_publish(cfg)
    return rc


def _message(step: list[str], texts: Texts | None) -> bytes | None:
    """What a git ``step`` of a push plan reads on stdin: the commit its message, no other one
    anything of ours."""
    return texts.commit_msg if texts is not None and step[3] == "commit" else None


def _publish_stacked(
    cfg: Config, d: Path, repo_spec: str, onto: tuple[str, str], texts: Texts | None, *,
    dry_run: bool, by: str, today: str, pending_id: bool,
) -> int:
    """Stack mode (issue #54): contribute the fix as a commit on an existing PR's branch.

    The work branch IS the PR branch (``<remote>/<branch>`` from the brief's ``Onto
    branch``). No ``gh pr create`` — the PR already exists; it is resolved and recorded.
    Two guards make "tested-against == committed-onto == pushed-to" true before any push:
    ``git apply --check`` against the freshly-fetched branch (fails loudly if it advanced
    since the fix was built and tested), and an existing-open-PR lookup (refuse to push a
    commit to a branch with no PR).
    """
    remote, branch = onto
    base_ref = f"{remote}/{branch}"
    repo = _checkout_path(cfg, repo_spec)
    patch = str((d / "patch.diff").resolve())
    git = lambda *a: ["git", "-C", str(repo), *a]
    # `gh pr list --head` filters on the bare headRefName only — the `owner:branch` form
    # (correct for `gh pr create --head`, #23b) is "not supported" here and never matches
    # (#58). Filter by bare branch; the fork owner is re-checked in code (_existing_pr).
    pr_list = ["gh", "pr", "list", "--repo", repo_spec, "--head", branch,
               "--state", "open", "--json", "url,number,headRefName,headRepositoryOwner"]
    steps = [
        git("fetch", remote),
        git("checkout", "-B", branch, base_ref),
        git("apply", "--check", patch),  # the fix must still fit the branch it was tested on
        git("apply", patch),
        git("add", "--all"),
        # `-s` adds the Signed-off-by trailer (DCO) — same as the new-PR path (issue #81).
        git("commit", "-s", "-F", str((d / COMMIT_MSG).resolve()) if dry_run else "-"),
        git("push", remote, f"HEAD:{branch}"),
    ]

    if dry_run:
        print(f"publish --dry-run — {d.name} → commit stacked onto {repo_spec} "
              f"PR branch {branch} (base {base_ref}):")
        print(f"  # stash the target working tree (Do/Check leave it dirty), restore it after")
        if cfg.host_ci_checks:
            print(f"  # host CI gate (#311): fetch, pin the exact {base_ref} commit the "
                  f"push will build on, and run {len(cfg.host_ci_checks)} declared command(s) "
                  "against base + patch.diff in an ephemeral worktree — ANY non-zero exit "
                  "blocks the push")
        for c in steps:
            print("  " + " ".join(shlex.quote(x) for x in c))
        print("  " + " ".join(shlex.quote(x) for x in pr_list)
              + "   # resolve the existing open PR (no new PR is created)")
        return 0

    rc = _check_repo(repo, repo_spec, required_remotes={remote}, cfg=cfg, base=base_ref)
    if rc != 0:
        return rc

    # Resolve the existing PR BEFORE pushing — never push a commit to a branch with no PR.
    # Its owner is asked of the checkout, so only once `_check_repo` has cleared that (#933).
    owner = _fork_owner(repo, remote) or repo_spec.split("/")[0]
    pr_url = _existing_pr(pr_list, branch, owner)
    if not pr_url:
        print(f"publish: no open PR with head {owner}:{branch} on {repo_spec} — refusing "
              "to push a commit to a branch with no PR. Open the PR first, or drop the "
              "'Onto branch' brief field to use the default new-PR flow.", file=sys.stderr)
        return 1

    # The commit lands on a PR that can be squashed too; others build on it (#626).
    if _others_build_on(cfg, d):
        _warn_if_squash_only(repo_spec)

    # Host-only CI parity gate (#311) — this path pushes too, so it is gated the same
    # way as the new-PR path: fetch, pin the exact PR-branch commit the push builds on,
    # run the declared commands against pinned base + patch.diff, block on ANY non-zero.
    ci_ok, ci_base = _host_ci_passes(cfg, d, repo, remote, base_ref)
    if not ci_ok:
        return 1
    if ci_base:
        steps = _pin_checkout(steps, git, branch, ci_base)

    # The patch `git apply` below pushes, as a digest on the record, as the new-PR path writes
    # it (#865): the record outlives an iterate, so a rebuild never pushed onto this PR's
    # branch has another digest, and the flow holds it as on no PR (#926, `flow._no_pr`).
    digest = merged.patch_hash(d)
    by = by or _signoff_by(d) or cfg.author or "unknown"      # before the push, as in `publish`
    # Stash the (Do/Check-dirtied) tree so checkout -B + apply run clean; restore after (#83).
    orig_ref = _current_ref(repo)
    stashed = _stash_worktree(repo)
    try:
        for c in steps:
            if c[3] == "push" and not unfinished.may_act(d, "publish"):   # as in `publish`
                return 1
            print("→ " + " ".join(c[3:]))  # drop the `git -C <repo>` prefix in the echo
            if subprocess.run(c, input=_message(c, texts)).returncode != 0:
                hint = ""
                if c[3:5] == ["apply", "--check"]:
                    hint = (f" — the patch no longer applies to {base_ref} (it advanced since "
                            "the fix was built and tested; rebuild/re-Check against the PR branch)")
                print(f"publish: step failed: {' '.join(c)}{hint}", file=sys.stderr)
                return 1
    finally:
        _restore_worktree(repo, orig_ref, stashed)

    rec = {
        "mode": "stacked",
        "branch": branch, "pr_url": pr_url, "base": base_ref, "repo": repo_spec,
        "by": by, "date": today,
        "id_pending": pending_id, merged.PATCH_DIGEST: digest,
    }
    if ci_base:
        rec["host_ci_base"] = ci_base  # certified == pushed, auditable (#311)
    rc = unfinished.record_step(d, "publish", "publish.json", rec, done="the push")

    print(f"\nCommit stacked onto {repo_spec} PR branch {branch} ({pr_url}).")
    print(f"  watch CI:  gh pr checks {pr_url} --watch")
    if pending_id:
        print("  ⚠ id_pending: contributed without a tracker id — add the trailer "
              "(Fixes #N) and re-run T4 before marking the PR ready.")
    print("  STOP: review CI, then mark it ready / merge yourself — the human's step.")
    # Recording call-in (#317): same contract as the new-PR path — strictly after
    # this path's publish.json write, best-effort, no-op under mode "off".
    record_mod.after_publish(cfg)
    return rc


def _existing_pr(pr_list_cmd: list[str], branch: str, owner: str) -> str:
    """The URL of the open PR whose head is ``owner:branch`` (via ``gh pr list``), or ``""``.

    The command filters by the bare ``--head <branch> --state open`` (gh does not support
    the ``owner:branch`` form there, #58), so the fork owner is disambiguated HERE: match
    both ``headRefName == branch`` and ``headRepositoryOwner.login == owner`` so a
    same-named branch on a different fork can't loose-match. ``""`` on no PR / gh error /
    unparseable output — the caller fails loudly rather than pushing."""
    r = subprocess.run(pr_list_cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr, file=sys.stderr)
        return ""
    try:
        prs = json.loads(r.stdout or "[]")
    except json.JSONDecodeError:
        return ""
    for pr in prs:
        if (pr.get("headRefName") == branch
                and (pr.get("headRepositoryOwner") or {}).get("login") == owner):
            return pr.get("url", "")
    return ""


#: The row cap of none mode's open-PR lookup (#928, :func:`_one_open_pr`): a list this long
#: may be cut short, so it names no PR.
_PR_LIST_LIMIT = 100
#: The fields that lookup asks for. A row without one of them is output of another shape.
_PR_LIST_FIELDS = ("url", "number", "headRefName", "headRepositoryOwner", "baseRefName")


def _one_open_pr(repo_spec: str, branch: str, owner: str, base: str) -> str:
    """The URL of the one open PR from ``owner``'s ``branch`` into ``base`` on ``repo_spec``,
    or "" (#928). Asked once, by :func:`publish` under ``[driver].wave_mode = "none"`` only,
    after a ``gh pr create`` that failed, for whatever reason, once the branch was pushed.

    One ``gh pr list --head <branch> --state open``: the bare branch name, as
    :func:`_publish_stacked` asks (``gh`` matches no ``owner:branch`` there, #58), so the owner
    is checked here, as :func:`_existing_pr` checks it, and so is the base, which that one
    does not check. A URL only when exactly one row has that head name, owner and base, and
    its ``url`` is a non-empty string, in a list shorter than its ``--limit`` (one that long
    may be cut short). Anything else is "": no such row or two of them, output of another
    shape or that does not parse, a ``gh`` that exits non-zero (its stderr printed, as
    :func:`_existing_pr` prints it) or raises (the exception printed). The caller then records
    no PR, as before. Never raises: the branch is pushed, and losing the record write after
    the push is the #632 failure."""
    cmd = ["gh", "pr", "list", "--repo", repo_spec, "--head", branch, "--state", "open",
           "--limit", str(_PR_LIST_LIMIT), "--json", ",".join(_PR_LIST_FIELDS)]
    print(f"→ gh pr list --head {branch} --state open …")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
    except Exception as exc:  # noqa: BLE001 — any raise here comes after the push (#632)
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return ""
    if r.returncode != 0:
        print(r.stderr, file=sys.stderr)
        return ""
    try:
        rows = json.loads(r.stdout)
    except (TypeError, ValueError, RecursionError):
        return ""
    if (not isinstance(rows, list) or len(rows) >= _PR_LIST_LIMIT
            or not all(isinstance(row, dict) and all(f in row for f in _PR_LIST_FIELDS)
                       for row in rows)):
        return ""
    hits = [row for row in rows
            if row["headRefName"] == branch and row["baseRefName"] == base
            and isinstance(row["headRepositoryOwner"], dict)
            and row["headRepositoryOwner"].get("login") == owner]
    url = hits[0]["url"] if len(hits) == 1 else ""
    return url if isinstance(url, str) and url.strip() else ""


# ----------------------------------------------------------------------------
def _branch_name(cfg: Config, d: Path, slug: str) -> str:
    """The PR branch, from ``cfg.fix_branch_pattern`` / ``feature_branch_pattern``.
    The feature pattern is used when the brief's Kind / disposition marks a feature;
    both are ``.format(id=, slug=)`` strings from ``pdca.toml`` ``[publisher]``."""
    issue_id = d.name.removeprefix("issue_")
    kind = brief.field(d / "brief.md", "kind", "disposition hint").lower()
    is_feature = any(k in kind for k in ("enhanc", "feature", "new-feature", "proposal"))
    pattern = cfg.feature_branch_pattern if is_feature else cfg.fix_branch_pattern
    return pattern.format(id=issue_id, slug=slug)


def _publish_record(d: Path) -> dict | None:
    """The bundle's ``publish.json`` (the recorded PR/branch), or None if absent/unreadable —
    or if the bundle is held, by a running ``pdca flow`` (#1127) or by the record of an
    unfinished beat (#1294): nothing in it is evidence then, so a held ``Stacks on`` parent's
    branch, or a held prerequisite's PR, is unknown."""
    if hold.held(d) is not None:
        return None
    pj = d / "publish.json"
    if not pj.exists():
        return None
    try:
        return json.loads(pj.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def write_stack_base(d: Path, branch: str, tip: str | None = None) -> None:
    """Record the integration branch a wave>0 bundle stacks on, so its Do worktree is cut
    from the prior waves' folded work (read by :func:`_stack_base_branch`).

    ``tip`` (#593) is the line commit the run's last fold pushed: the commit the bundle is
    built on, and the one publish cuts its PR branch from, however much the line grows
    before it is published. It goes to its own file beside ``stack-base``
    (:data:`STACK_BASE_TIP_FILE`), so ``stack-base`` keeps its one-line format for every
    other reader; without a ``tip`` (a dry-run) any earlier tip file is removed."""
    (d / STACK_BASE_FILE).write_text(branch + "\n", encoding="utf-8")
    if tip:
        (d / STACK_BASE_TIP_FILE).write_text(tip + "\n", encoding="utf-8")
    else:
        (d / STACK_BASE_TIP_FILE).unlink(missing_ok=True)


def clear_stack_base(d: Path) -> None:
    """Remove any recorded integration stack base so the bundle builds off its own target
    base. Clears a **stale** marker a prior/resumed run wrote for a target that this run does
    not integrate — otherwise the bundle would build on (and cut its PR branch from) an old
    integration branch (read via :func:`_stack_base_branch`) instead of its own base (#187).
    The recorded line tip goes with it (#593)."""
    (d / STACK_BASE_FILE).unlink(missing_ok=True)
    (d / STACK_BASE_TIP_FILE).unlink(missing_ok=True)


# The stack-base marker, read and judged in ONE place (#927). Whether a bundle's marker counts,
# and what it says, is decided here for every reader of it, in every mode; no other code
# reads the two files (the writers are :func:`write_stack_base` and :func:`clear_stack_base`,
# which the flow never calls under `[driver].wave_mode = "none"`). The answer has two parts:
#
#   (1) applied — the marker a reader builds on (:func:`applied_stack_base`): the branch and
#       the line tip, or no marker. Every reader of a base takes it: publish's cut and
#       `--base`, :func:`cut_base`, :func:`pr_target`, :func:`merge_base_refusal`, the Do
#       worktree and drift (through :func:`_stack_base_branch`), the verifier's
#       `$PDCA_VERIFY_BASE` (gates) and a member's cut point (integrate).
#   (2) recorded — whether a marker path exists at all, mode aside, the file never opened
#       (:func:`stack_base_recorded`), for one reader alone and under "none" only: the
#       no-PR check's second target (:func:`pr_target`'s ``recorded``, ``flow._no_pr``).
#
# Both are read lazily, each file only where a reader asks, so a reader that does not read
# the marker cannot raise on one.


class StackBase:
    """Part (1) of the marker decision for bundle ``d`` (#927, :func:`applied_stack_base`):
    the ``stack-base`` marker as stack and merge mode read it, each file only when a reader
    asks. ``d`` None is no marker: both answers are "", and nothing is read."""

    def __init__(self, d: Path | None) -> None:
        self._d = d

    def branch(self) -> str:
        """The integration branch the marker records, or "": no marker, or an empty one. A
        marker that cannot be read (bytes that are not UTF-8, a directory in its place)
        raises, as ``read_text`` does."""
        if self._d is None:
            return ""
        p = self._d / STACK_BASE_FILE
        return p.read_text(encoding="utf-8").strip() if p.exists() else ""

    def tip(self) -> str:
        """The line commit recorded beside the branch (:func:`write_stack_base`), or "":
        none recorded (a dry-run, or a marker older than #593), or no ``stack-base`` at all
        (a tip file without one is ignored). Only the marker's presence is tested, never
        what it holds. Publish cuts a wave>0 PR branch from it (#593)."""
        if self._d is None:
            return ""
        tip = self._d / STACK_BASE_TIP_FILE
        if not (self._d / STACK_BASE_FILE).exists() or not tip.exists():
            return ""
        return tip.read_text(encoding="utf-8").strip()


#: Part (1) where no marker applies: every base is the brief's own, and nothing is read.
NO_STACK_BASE = StackBase(None)


def applied_stack_base(cfg: Config, d: Path) -> StackBase:
    """Part (1) of the marker decision (#927): the ``stack-base`` marker bundle ``d`` is built
    on and published from, read lazily (:class:`StackBase`). Under ``[driver].wave_mode =
    "stack"`` and ``"merge"`` the marker as its files hold it, so every reader gets what it got
    before #927. Under ``"none"`` no marker, in any state, a tip file or not, readable or not:
    no run of that mode writes one, and one an earlier run left moves no base. Nothing is read
    then, so the answer never raises."""
    return NO_STACK_BASE if cfg.wave_mode == "none" else StackBase(d)


def stack_base_recorded(d: Path) -> bool:
    """Part (2) of the marker decision (#927): whether bundle ``d`` has a ``stack-base``
    marker path at all, whatever the mode. Asked by one reader alone, and only under
    ``[driver].wave_mode = "none"``: the no-PR check's second target (:func:`pr_target`'s
    ``recorded``, ``flow._no_pr``). There part (1) applies no marker, and a PR an earlier
    stack-mode run opened against the real base for a bundle it stacked still holds that
    bundle's patch.

    The path's existence alone (``os.path.lexists``: a directory entry by that name, a
    dangling symlink included); the file is never opened. Only a stack-mode run writes a
    marker, so any one there says that run stacked the bundle: one that names a branch, an
    empty one (a run that died mid-write), one that is not UTF-8, a directory in its place.
    No marker, or a stat that fails, is False, which can only hold a bundle, never release
    one. Never raises."""
    return os.path.lexists(d / STACK_BASE_FILE)


def _read_stack_base(d: Path) -> str:
    """The integration branch ``d``'s marker files record, mode aside (:class:`StackBase`), or
    "". A thin wrapper for a caller that inspects the record; a reader of a base asks
    :func:`applied_stack_base` (#927)."""
    return StackBase(d).branch()


def read_stack_base(d: Path) -> str:
    """Public accessor for the run-scoped integration branch a wave>0 bundle's marker records,
    mode aside, or "" when it has none (wave 0, or a non-wave run).

    The wave driver stamps this per bundle (:func:`write_stack_base`) before Check. Whether a
    gate verifies a dependent against it is decided by :func:`applied_stack_base` (issue
    #273, #927): ``gates`` asks that, lazily imported to avoid the ``gates → publish →
    leaves → gates`` import cycle."""
    return _read_stack_base(d)


def read_stack_base_tip(d: Path) -> str:
    """The line commit recorded with the bundle's stack base, mode aside (:meth:`StackBase.tip`),
    or "". A thin wrapper for a caller that inspects the record; a reader that cuts from it
    asks :func:`applied_stack_base` (#927)."""
    return StackBase(d).tip()


def _line_tip_refusal(d: Path, repo: Path, tip: str, line: str) -> str:
    """Why publish must not cut ``d``'s PR branch from its recorded line tip, or "" (#593).

    The tip is the line commit the bundle was built on (:func:`read_stack_base_tip`). It
    is safe to cut from only while ``origin/<line>`` still holds it: a later run's first
    fold starts a fresh line with a force-push (a re-issued run continues the line instead
    only when it carries a finished prerequisite onto it, #646), and a deleted line holds
    nothing. So fetch ``origin`` (pruned, so a deleted line stops
    resolving here rather than leaving a stale ref) and ask ``git merge-base
    --is-ancestor <tip> origin/<line>``: exit 0 is on the line; exit 1, a tip commit this
    clone does not have, or a line that does not resolve is not. Any other exit, or a
    failed fetch, is git failing, and is refused too, saying so. Nothing has been pushed
    when this refuses."""
    def git(*a: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)

    r = git("fetch", "--prune", "origin")
    if r.returncode != 0:
        tail = (r.stderr or "").strip().splitlines()
        return (f"publish: {d.name} — could not fetch origin to check that its recorded line "
                f"tip {tip} is still on {line} ({tail[-1] if tail else 'no output'}); "
                "nothing was pushed — fix the checkout, then retry")
    have_tip = git("cat-file", "-e", f"{tip}^{{commit}}").returncode == 0
    have_line = git("rev-parse", "--verify", "--quiet",
                    f"origin/{line}^{{commit}}").returncode == 0
    if have_tip and have_line:
        rc = git("merge-base", "--is-ancestor", tip, f"origin/{line}").returncode
        if rc == 0:
            return ""
        if rc != 1:
            return (f"publish: {d.name} — could not tell whether its recorded line tip {tip} "
                    f"is still on {line}: `git merge-base --is-ancestor` exited {rc}, a git "
                    "step failed; nothing was pushed — check the checkout, then retry")
    return (f"publish: {d.name} was built on {tip}, a commit origin's {line} no longer holds "
            f"(a later run's first fold replaced the line, or the branch is gone) — refusing "
            f"to cut its PR branch from it; nothing was pushed. Re-drive it in a new run "
            f"(a re-issued run continues the line only when it carries a finished "
            f"prerequisite onto it).")


def _stack_base_branch(cfg: Config, d: Path) -> str | None:
    """The branch a stacked bundle bases off (its worktree, its PR branch), or None.

    The wave driver's run-scoped integration branch — recorded in the bundle's
    ``stack-base`` file (#wave-model) — wins: a wave>0 bundle builds on, and cuts its PR
    branch from, the prior waves' folded work (its PR targets the real base, #593). Else
    the legacy single-chain ``Stacks on:`` (#123) parent branch from its publish.json, for a
    brief that still hand-declares a stack (also its own-repo ``gh --base``). None when
    neither applies (or the legacy prereq hasn't published yet). The marker is the one the
    marker decision applies (:func:`applied_stack_base`, #927), and the ``Stacks on`` parent
    one that chains (:func:`_stack_parents`): neither under ``[driver].wave_mode = "none"``
    (#844), so there the Do worktree and drift, which read this, use the target base."""
    return applied_stack_base(cfg, d).branch() or _stacks_on_branch(cfg, d)


def _checkout_base(cfg: Config, base: str, *, wave_base: str, wave_tip: str,
                   stack_branch: str | None) -> tuple[str, bool]:
    """``(checkout_base, cut_from_tip)``: what :func:`publish` cuts a new PR's branch from,
    and whether that is a recorded line commit. In stack mode a bundle with a recorded stack
    base and line tip is cut from that tip (#593); else from the stack branch on origin,
    else from the target base on the base remote. The one rule :func:`publish` and
    :func:`cut_base` share (#782). Only stack mode cuts from a tip: merge mode records none,
    and none mode applies no marker (#927)."""
    if cfg.wave_mode == "stack" and wave_base and wave_tip:
        return wave_tip, True
    return (f"origin/{stack_branch}" if stack_branch else f"{cfg.base_remote}/{base}"), False


def _pr_base(cfg: Config, base: str, *, wave_base: str, stack_branch: str | None) -> str:
    """What :func:`publish` opens a new PR against (``gh pr create --base``): ``stack_branch``
    (the branch it cuts the PR's branch from on origin: a recorded stack base, else a
    hand-declared ``Stacks on`` parent's published branch) on own-repo, unless the stack base
    is a stack-mode wave's (#593); else the brief's ``base``. The one rule :func:`publish` and
    :func:`merge_base_refusal` share (#926). Under none mode no stack base applies (#927)."""
    wave_stacked = cfg.wave_mode == "stack" and bool(wave_base)
    return (stack_branch if (stack_branch and cfg.base_remote == "origin" and not wave_stacked)
            else base)


def cut_base(cfg: Config, d: Path) -> tuple[str, str] | None:
    """``(remote, ref)`` for bundle ``d``: the remote :func:`publish` fetches, and the ref or
    commit it puts ``d``'s ``patch.diff`` on — so the flow can build the commit publish would
    push without pushing it (#782, ``integrate.same_wave_clash``). An ``Onto branch`` (#54)
    gets that PR branch, as :func:`_publish_stacked` does; any other bundle
    :func:`_checkout_base`. None where publish cuts nothing: no usable target, or a ``Stacks
    on`` prerequisite with no published branch yet (publish refuses both)."""
    repo_spec, base, _slug = _resolve_target(d)
    if not repo_spec or not base:
        return None
    onto = brief.onto_branch(d / "brief.md")
    if onto is not None:
        return onto[0], f"{onto[0]}/{onto[1]}"
    marker = applied_stack_base(cfg, d)   # the marker publish applies (#927)
    wave_base = marker.branch()
    stack_branch = wave_base or _stacks_on_branch(cfg, d)
    if _stack_parents(cfg, d) and not stack_branch:
        return None
    ref, _tip = _checkout_base(cfg, base, wave_base=wave_base,
                               wave_tip=marker.tip(), stack_branch=stack_branch)
    return ("origin" if stack_branch else cfg.base_remote), ref


def _stack_parents(cfg: Config, d: Path) -> list[str]:
    """The legacy ``Stacks on:`` (#123) parents ``d``'s brief chains its PR onto, or ``[]``:
    the one rule every reader of a ``Stacks on`` chain takes (publish's cut and ``--base``,
    :func:`cut_base`, :func:`pr_target`, the Do worktree and drift through
    :func:`_stack_base_branch`, the flow's no-PR step). Under ``[driver].wave_mode = "none"``
    none (#844): there ``Stacks on`` means what ``Depends on`` means, a prerequisite whose PR
    must merge into ``d``'s own base before ``d`` is built (``flow._runnable``), so ``d`` is
    cut from and opened against that base, as any other bundle."""
    return [] if cfg.wave_mode == "none" else brief.stacks_on(d / "brief.md")


def _stacks_on_branch(cfg: Config, d: Path, *, archived: bool = False) -> str | None:
    """A legacy ``Stacks on:`` (#123) parent's published branch, or None: the ``branch`` its
    ``publish.json`` names, read from the parent's ACTIVE bundle. A ``Stacks on`` parent must
    be active (``waves.check_dep_graph`` keeps an archived-only one rejected), so publish
    chains a PR onto no other. ``archived`` reads an archived parent's record too
    (``cfg.find_bundle``, #171): the branch an earlier publish chained ``d``'s PR onto, which
    archiving the parent does not move (:func:`pr_target`, #926). None under
    ``[driver].wave_mode = "none"``, where nothing chains (:func:`_stack_parents`, #844)."""
    parents = _stack_parents(cfg, d)
    if not parents:
        return None
    rec = _publish_record((cfg.find_bundle if archived else cfg.bundle)(parents[0]))
    branch = rec.get("branch") if isinstance(rec, dict) else None
    return branch if isinstance(branch, str) and branch else None


def pr_target(cfg: Config, d: Path, *,
              recorded: bool = False) -> tuple[str, str, str | None] | None:
    """The PR bundle ``d``'s accepted patch belongs on, as its brief gives it now (#926):
    ``(kind, repo, base)``, or None when the brief names no usable ``Repo + branch target``
    (publish skips it, ``skip_if_no_target``). Files only, never the host. Raises when the
    brief cannot be read.

    ``"stacked"``: an ``Onto branch`` brief, a commit on that PR's branch, ``base``
    ``<remote>/<branch>`` (:func:`_publish_stacked`). ``"stacked-pr"``: an own-repo brief that
    hand-declares ``Stacks on:`` and has no ``stack-base`` marker, whose PR is chained onto the
    parent's published branch (#123, the ``--base`` :func:`publish` gives it). That branch is
    publish's own reader's (:func:`_stacks_on_branch`), with the parent read wherever it is,
    archived to ``completed/`` included: an earlier publish chained the PR there, and
    archiving the parent moves no PR. ``base`` is None when no record of the parent names
    one. ``"new-pr"``: any other brief, a PR against the brief's own base. A wave-stacked
    bundle (a ``stack-base`` marker) is one, though its record says ``"stacked-pr"``, since
    publish opens its PR against the real base (#593).

    The marker is the one publish applies (:func:`applied_stack_base`, #927), read only for an
    own-repo ``Stacks on`` brief, the one kind it can change. Under ``"stack"`` and ``"merge"``
    that is the marker as recorded (merge mode refuses a marker's branch as the base, #411, so
    no record has one). ``recorded`` gives the target an existing marker path gives instead
    (:func:`stack_base_recorded`, the file never opened, so it never raises on the marker).
    Under ``"none"`` no ``Stacks on`` chains (:func:`_stack_parents`, #844), so such a brief
    is ``"new-pr"`` against its own base, whatever its marker and with ``recorded`` too: the
    base publish opens its PR against there, and the one its dependents wait for its merge
    into (``flow._runnable``)."""
    repo_spec, base, _slug = _resolve_target(d)
    if not repo_spec or not base:
        return None
    bp = d / "brief.md"
    onto = brief.onto_branch(bp)
    if onto is not None:
        return "stacked", repo_spec, f"{onto[0]}/{onto[1]}"
    if _stack_parents(cfg, d) and cfg.base_remote == "origin" and not (
            stack_base_recorded(d) if recorded else applied_stack_base(cfg, d).branch()):
        return "stacked-pr", repo_spec, _stacks_on_branch(cfg, d, archived=True)
    return "new-pr", repo_spec, base


def on_pr_target(rec: dict, target: tuple[str, str, str | None]) -> bool:
    """Whether publish record ``rec`` is for ``target`` (:func:`pr_target`) with a known base.
    A ``"new-pr"`` target takes the shape test a merge of that PR counts by
    (:func:`merged.counts_into`: any mode but ``"stacked"``, that repo and base); the other two
    take that exact mode, repo and base. A record with no ``repo`` field (written before
    publish recorded one) is the target's repo's, as :func:`_batch_branch_producer` reads it."""
    kind, repo, base = target
    rec = {**rec, "repo": rec.get("repo", repo)}
    if kind == "new-pr":
        return merged.counts_into(rec, repo, base)
    return (base is not None and rec.get("mode") == kind and rec.get("repo") == repo
            and rec.get("base") == base)


# The way out of a merge-mode refusal of a base this run produced (#411), worded once for
# both places that refuse one: publish (`_merge_base_refusal`) and merge time
# (`merge._target_base`, issue #500). No closing period, so each caller ends the sentence
# its own message needs.
MERGE_BASE_FIX = ('`[driver].wave_mode = "merge"` merges this PR into whatever it targets, '
                  "unattended — so it may only target a base that exists independently of "
                  "this run. Point the brief's `Repo + branch target` at the shared base, or "
                  'use the default wave_mode = "stack", where chaining onto a predecessor is '
                  "correct")


def _merge_base_refusal(cfg: Config, d: Path, repo_spec: str, pr_base: str, base: str) -> str:
    """Why ``pr_base`` is not a base that exists independently of this run — or "" if it is.

    Only consulted under ``[driver].wave_mode = "merge"`` (#411), where the driver merges
    the PR into whatever base it carries. Two routes put another bundle's branch there,
    and the message names BOTH branches in either:

    1. ``pr_base`` differs from the bundle's own resolved target ``base`` — it came from
       the auto-stacked chain (:func:`_stack_base_branch`: a recorded integration branch,
       or the legacy ``Stacks on:`` parent's fix branch). Merge mode records no integration
       branch at all (``flow`` only fills it on the stack path), so in merge mode that
       wiring has no business choosing a base: wave order carries the dependency.
    2. ``pr_base`` IS the bundle's resolved target base, but that base is a branch another
       bundle in this batch produced — a brief whose ``Repo + branch target`` names a
       predecessor's fix branch (the documented stack-mode practice). The two strings match,
       so route 1's comparison sees nothing; the batch's ``publish.json`` records
       (:func:`_publish_record`) are what expose it, offline.

    The bundle's own base is never re-parsed here — it is passed in from
    :func:`_resolve_target`, the one parse (#235/#262/#387).
    """
    fix = MERGE_BASE_FIX + "."
    if pr_base != base:
        return (f"publish: {d.name} would open its PR against `{pr_base}`, not its target "
                f"base `{base}` — that branch is one this run produced (a `Stacks on:` "
                f"prereq's fix branch / a recorded integration branch). {fix}")
    producer = _batch_branch_producer(cfg, d, repo_spec, pr_base)
    if isinstance(producer, HeldProducer):
        return f"publish: {producer}"
    if producer:
        return (f"publish: {d.name} would open its PR against `{pr_base}` — its own target "
                f"base `{base}`, but that base is the branch {producer} produced in this "
                f"batch, not a shared base. {fix}")
    return ""


def merge_base_refusal(cfg: Config, d: Path) -> str:
    """The refusal merge mode's base guard (#411, :func:`_merge_base_refusal`) gives accepted
    bundle ``d`` in :func:`publish`, as publish prints it, or "": not merge mode, a base the
    guard takes, or a bundle publish opens no new PR for (no usable target, an ``Onto
    branch``). The base is publish's own (:func:`_pr_base`), from the files publish reads,
    never the host, so the flow's no-PR hold can say what must change before ``pdca publish
    <id>`` can work (#926). A hand-declared ``Stacks on`` parent is read archived too: publish
    refuses an archived one before this guard, for its own reason (the hold names that one as
    well), and gives this refusal once the parent is active again."""
    if cfg.wave_mode != "merge":
        return ""
    repo_spec, base, _slug = _resolve_target(d)
    if not repo_spec or not base or brief.onto_branch(d / "brief.md") is not None:
        return ""
    wave_base = applied_stack_base(cfg, d).branch()   # the marker publish applies (#927)
    stack_branch = wave_base or _stacks_on_branch(cfg, d, archived=True)
    if brief.stacks_on(d / "brief.md") and not stack_branch:
        return ""   # refused before the guard: no parent's branch on record
    return _merge_base_refusal(
        cfg, d, repo_spec,
        _pr_base(cfg, base, wave_base=wave_base, stack_branch=stack_branch), base)


class HeldProducer(str):
    """What a base guard's scan of the publish records answers while a bundle under the bundle
    root is held (#1127, #1297): not the name of a bundle that produced the branch, but
    the guard's refusal, worded (:func:`held_base_refusal`). It is not empty, so a caller that
    only asks whether some bundle produced the branch refuses on it too."""


def held_base_refusal(cfg: Config, d: Path, branch: str) -> str:
    """Why a base guard (#411 merge mode, #927 none mode) refuses ``branch`` as ``d``'s base
    while a bundle under the bundle root is held, or "": none is. The calling ``pdca flow`` run
    holds it (#1127), or in any command the record of an unfinished beat does (#1297, an
    archived bundle's too). Each guard reads the other bundles' publish records to tell whether
    ``branch`` is one a bundle produced, and a held bundle's record is no evidence: whether it
    produced ``branch`` is unknown. So the guard refuses, fail closed, naming the hold, and
    reads no record at all (:func:`_batch_branch_producer`, :func:`_branch_producer`). How a
    bundle is released that its record on disk holds, the refusal says itself: ``pdca run`` and
    ``pdca publish`` do not find an archived one by its id."""
    by_run = hold.holding()
    on_disk = {b: why for b, why in unfinished.under(cfg.bundle_root).items()
               if b.relative_to(cfg.bundle_root).as_posix() not in by_run}
    if not by_run and not on_disk:
        return ""
    again = f"`pdca publish {d.name.removeprefix('issue_')}` checks the base again."
    if not on_disk:
        return (f"{d.name}'s base `{branch}` may be a branch that a bundle this run holds "
                f"produced: this run holds {', '.join(by_run)} (each hold line says why), and it "
                f"reads no publish record of a held bundle (#1127), so the base guard refuses. "
                f"Once each is checked by hand, {again}")
    named, release = unfinished.told_of_all(on_disk)
    also = f" This run holds {', '.join(by_run)} too (each hold line says why)." if by_run else ""
    return (f"{d.name}'s base `{branch}` may be a branch that a held bundle produced: {named}."
            f"{also} No publish record of a held bundle is read (#1297), so the base guard "
            f"refuses. {release} Once none is held, {again}")


def _batch_branch_producer(cfg: Config, d: Path, repo_spec: str, branch: str) -> str:
    """The name of another bundle in this batch whose published branch is ``branch``
    (in the same repo), or "". Reads the siblings' ``publish.json`` records — no network.
    While a bundle under that root is held (#1127, #1297) it reads none: its answer is the
    refusal, a :class:`HeldProducer`."""
    if refusal := held_base_refusal(cfg, d, branch):
        return HeldProducer(refusal)
    for sub in sorted(cfg.bundle_root.glob("issue_*")):
        if sub.resolve() == d.resolve():
            continue
        rec = _publish_record(sub)
        # A record written before the `repo` field existed (or by a stub) is assumed to be
        # this repo's — fail-closed: the refusal is recoverable, a silent wrong merge is not.
        if rec and rec.get("branch") == branch and rec.get("repo", repo_spec) == repo_spec:
            return sub.name
    return ""


def _none_base_refusal(cfg: Config, d: Path, base: str) -> str:
    """Why ``[driver].wave_mode = "none"`` refuses to publish ``d`` against its target base
    ``base``, or "" (#927): ``base`` is a branch another bundle's publish record names
    (:func:`_branch_producer`). Such a brief builds on that bundle's unmerged work without
    declaring it, and none mode puts no bundle's work under another (a declared edge waits
    for the prerequisite's merge into the dependent's base, #844), so the way out names
    ``Depends on`` and stack mode, not merge mode's text. Only the brief's own base is
    judged: no ``Stacks on`` parent's branch is one there (:func:`_stack_parents`)."""
    producer = _branch_producer(cfg, d, base)
    if isinstance(producer, HeldProducer):
        return f"publish: {producer}"
    if not producer:
        return ""
    return (f"publish: {d.name} targets `{base}`, the branch {producer} published, not a "
            f"shared base. That is a dependency on {producer} the brief does not declare, and "
            f'[driver].wave_mode = "none" builds every bundle on its own target base and puts '
            f"no bundle's work under another. Point the brief's `Repo + branch target` at the "
            f"shared base, or declare `Depends on: {producer.removeprefix('issue_')}` and set "
            f'[driver].wave_mode = "stack", which builds it on {producer}\'s work.')


def _none_edge_refusal(cfg: Config, d: Path) -> str:
    """Why ``[driver].wave_mode = "none"`` refuses to publish ``d`` at all, or "" (#844): an
    edge of its brief (``Depends on``, ``Depends on (merged)``, ``Stacks on``) whose
    prerequisite can never land on ``d``'s base (``waves.never_land``, the judgement the flow
    refuses a run on before it builds anything). From the briefs only, never the host or a
    record: an edge whose prerequisite could land is not refused, whatever its PR's state, so
    a hand ``pdca publish <id>`` does not wait for that merge (the flow holds ``d`` before it
    builds it, ``flow._runnable``). ``d`` was not built on that work, so the way out ends in a
    rebuild once it is on the base, or in dropping the edge."""
    never = waves.never_land(cfg, [d]).get(d.name)
    if not never:
        return ""
    iid = d.name.removeprefix("issue_")
    return (f"publish: {d.name} declares {'; '.join(never)}. No merge can put that work on "
            f"{d.name}'s base, so wave_mode = \"none\" does not publish it. Ways out: "
            f"{waves.NEVER_LAND_WAYS_OUT}; then rebuild {d.name} once that work is on its base "
            f"(`pdca signoff {iid} --iterate-do`).")


def none_base_refusal(cfg: Config, d: Path) -> str:
    """The refusal ``[driver].wave_mode = "none"`` gives accepted bundle ``d`` in
    :func:`publish` (#927), as publish prints it, or "": the edge refusal first
    (:func:`_none_edge_refusal`, an ``Onto branch`` brief's included), else the base guard's
    (:func:`_none_base_refusal`, which no ``Onto branch`` brief reaches). "" outside none
    mode, for a bundle publish refuses neither way, and for one with no usable target, which
    publish skips before either. From the brief and the publish records only, never the host,
    as :func:`merge_base_refusal`, so the flow's lines can say what must change before
    ``pdca publish <id>`` can work: the no-PR hold (``flow._publish_cmd``) and the line for a
    publish that did not complete (``flow._publish_bundle``)."""
    if cfg.wave_mode != "none":
        return ""
    repo_spec, base, _slug = _resolve_target(d)
    if not repo_spec or not base:
        return ""
    edge = _none_edge_refusal(cfg, d)
    if edge or brief.onto_branch(d / "brief.md") is not None:
        return edge
    return _none_base_refusal(cfg, d, base)


def stacked_pr_warning(cfg: Config, d: Path, rec: object) -> str:
    """What a publish of ``d`` under ``[driver].wave_mode = "none"`` does to the PR its record
    ``rec`` names, when a stack-mode publish chained that PR onto a hand-declared ``Stacks on``
    parent's branch (#123): a ``"stacked-pr"`` record into another base than ``d``'s target
    base, from the branch publish pushes now. That mode chains nothing (:func:`_stack_parents`,
    #844), so publish cuts that branch from the target base and force-pushes it, and while the
    PR is open its diff against that other base is no longer ``d``'s change alone; then ``gh pr
    create`` opens a second PR, into the target base. The text says so and gives the steps to
    take first. A stack-mode wave's record (#593, ``"stacked-pr"`` on the real base) whose brief
    now targets another base gets the same text, since the same push and second PR follow. ""
    in any other case: another mode, no usable target, an ``Onto branch`` brief (its commit
    goes onto another branch), a record of another kind, repo or branch, or one on the target
    base (a stack-mode wave's, whose PR the push updates and #928 records).

    From the files alone, never the host, so whether that PR is still open is not known here:
    the flow's no-PR hold (``flow._no_pr``, on its one snapshot of the record) and
    :func:`publish` both give it as a warning. Never raises: a brief or record that cannot be
    read gives no warning. ``flow._no_pr`` names either one itself, and :func:`publish` has
    read the brief before it asks and needs no record of its own to publish."""
    if cfg.wave_mode != "none" or not isinstance(rec, dict) or rec.get("mode") != "stacked-pr":
        return ""
    url, old, branch = rec.get("pr_url"), rec.get("base"), rec.get("branch")
    if not all(isinstance(v, str) and v for v in (url, old, branch)):
        return ""
    try:
        repo_spec, base, slug = _resolve_target(d)
        if (not (repo_spec and base) or old == base or rec.get("repo", repo_spec) != repo_spec
                or brief.onto_branch(d / "brief.md") is not None
                or branch != _branch_name(cfg, d, slug)):
            return ""
    except Exception:  # noqa: BLE001 — the warning's wording never fails its caller
        return ""
    return (f"If {url} (the PR from {branch} into {old} that its publish record names) is still "
            f"open, `pdca publish {d.name.removeprefix('issue_')}` moves that PR's branch: it "
            f"force-pushes {branch}, cut from {base}, so that PR's diff against {old} is no "
            f"longer {d.name}'s change alone, and it opens a second PR, into {base}. Close that "
            f"PR first, or retarget it to {base} (`gh pr edit {url} --base {base}`), which "
            f"publish then records instead of opening a second one.")


def _branch_producer(cfg: Config, d: Path, branch: str) -> str:
    """The name of another bundle whose publish record names ``branch``, or "", for none
    mode's base guard (#927). The records route 2 reads (:func:`_batch_branch_producer`:
    each ``issue_*`` bundle's under the results root but ``d``'s own, across runs), matched
    by the branch name alone, the repository never compared: a PR branch name carries its
    issue id (``[publisher]``'s ``fix_branch_pattern`` / ``feature_branch_pattern``), so a
    same-named branch of another repository is all but impossible, and the refusal is
    recoverable. Two kinds of record do not count. An ``Onto branch`` record (``mode:
    "stacked"``, :func:`_publish_stacked`): its ``branch`` is the head of a PR the human
    chose, not one a bundle produced. And one :func:`_publish_record` cannot read, which
    route 2 skips too: its branch is unknown, so refusing on it would refuse every publish,
    and what it lets through is a draft PR on the wrong base, which nothing readies or
    merges. Likewise a record that reads but is no JSON object (a list, a string, a number),
    skipped, never raised on; and an object whose ``branch`` is missing or not a string names
    no branch. While a bundle under the root is held (#1127, #1297) no record is read: a held
    one's branch is unknown, and the answer is the refusal, a :class:`HeldProducer`."""
    if refusal := held_base_refusal(cfg, d, branch):
        return HeldProducer(refusal)
    for sub in sorted(cfg.bundle_root.glob("issue_*")):
        if sub.resolve() == d.resolve():
            continue
        rec = _publish_record(sub)
        if not isinstance(rec, dict) or rec.get("mode") == "stacked":
            continue
        named = rec.get("branch")
        if isinstance(named, str) and named == branch:
            return sub.name
    return ""


def _others_build_on(cfg: Config, d: Path) -> bool:
    """In stack mode (``[driver].wave_mode``), whether another bundle under the results root
    names ``d`` as a prerequisite, in ``Depends on``, ``Depends on (merged)`` or ``Stacks on``
    (:func:`waves.declared_deps`, #626). Merge mode picks its own merge method, so never there.
    Reads the briefs, no network; one that cannot be read names nothing, as this only decides
    whether to warn. A bundle a running flow holds (#1127) names what the run scheduled it
    with (:func:`waves.declared_deps`): its brief is not read."""
    if cfg.wave_mode != "stack":
        return False
    iid = d.name.removeprefix("issue_")
    for sub in sorted(cfg.bundle_root.glob("issue_*")):
        if sub.name == d.name:
            continue
        try:
            if iid in waves.declared_deps(sub / "brief.md"):
                return True
        except (OSError, ValueError):
            continue
    return False


def _warn_if_squash_only(repo_spec: str) -> None:
    """Warn if the target repo can't merge a PR of a stack with a merge commit (#123, #626):
    one cut from a stack base, or one other bundles build on, an ``Onto branch`` commit's
    included.

    Stacked PRs must be merged bottom-up with a merge commit: a squash or rebase merge puts
    the parent's change on the base as NEW commits, not the ones the child carries, so the
    child keeps showing the parent's diff until its branch is updated from the base (#593),
    and the fold and the re-issue carry can stop on it. Best-effort via ``gh repo view``; any
    failure is silent."""
    try:
        r = subprocess.run(
            ["gh", "repo", "view", repo_spec, "--json", "mergeCommitAllowed,squashMergeAllowed"],
            capture_output=True, text=True)
    except OSError:  # gh not installed — best-effort, never fatal
        return
    if r.returncode != 0:
        return
    try:
        info = json.loads(r.stdout or "{}")
    except ValueError:
        return
    if info.get("mergeCommitAllowed") is False:
        print(f"publish: ⚠ {repo_spec} does not allow merge commits — a stacked PR, or one "
              "others build on, must be merged bottom-up with a MERGE COMMIT (not squash or "
              "rebase), or each child re-shows its parent's diff until its branch is updated "
              "from the base, and the next fold or re-issue can stop on it (#123, #626).",
              file=sys.stderr)


def _fork_owner(repo: Path, remote: str = "origin") -> str:
    """The GitHub owner of ``remote`` (the fork the branch is pushed to), e.g.
    ``"example-user"`` from ``git@github.com:example-user/repo.git`` or the https form.
    Used to form the cross-repo PR ``--head OWNER:BRANCH`` (and the stack-mode existing-PR
    lookup). ``""`` if undetectable."""
    url = subprocess.run(["git", "-C", str(repo), "remote", "get-url", remote],
                         capture_output=True, text=True).stdout.strip()
    m = re.search(r"[:/]([^/]+)/[^/]+?(?:\.git)?$", url)
    return m.group(1) if m else ""


def publish_gates(cfg: Config) -> list[dict]:
    """The T4 rows publish is responsible for running (issue #339).

    The tier alone used to select them, so registering ANY T4-tier check for Check
    silently made publish re-run it before every push. In one instance that check was a
    batched 3x model review of the whole ``patch.diff``: ~6 minutes, re-paid on every
    publish attempt and every retry — and the push and ``gh pr create`` sit downstream of
    it, so retries happen.

    Duplicated cost is the smaller half. **Publish re-samples a nondeterministic reviewer
    after the human has signed off**: a bundle green at Check can be refused at publish
    over a finding that did not exist when §9 was recorded. Observed in both directions on
    one bundle — two findings each seen by only 1 of 3 passes, and a re-run of the
    identical command minutes later reporting none. That is not re-checking a decision
    against a fixed oracle; it is drawing a fresh sample from a distribution, after the
    decision, with the branch push gated on the result.

    What the slot is actually for (this module's own docstring): checks whose subject is
    the contribution artifacts publish just drafted — ``commit-msg.txt`` /
    ``pr-description.md`` — which do not exist at Check time, so Check cannot have
    validated them.

    **The default is keyed on `scope`, not a flat True.** A bundle-scoped T4 row is about
    the bundle's own artifacts, so it defaults to running here — which keeps the shipped
    ``T4-contribution`` row gating publish, unchanged, including for an instance taking a
    ``copier update``. A repo-scoped row cannot be about artifacts publish just drafted, so
    it defaults off; a flat ``True`` would preserve the original defect for exactly those
    rows, and worse, publish's environment carries only ``$PDCA_BUNDLE`` (no
    ``$PDCA_WORKTREE``, which the Check runner exports), so a repo-scoped row depending on
    it passes Check and then falsely blocks the push.

    An explicit ``at_publish`` always wins, in both directions.

    Not modelled here, and worth knowing: a check cannot yet be publish-ONLY. ``_applies``
    knows only ``scope``/``target``, so a row whose subject is ``pr-description.md`` still
    runs at Check — where ``pdca contribcheck`` is deliberately default-open (no
    ``pr-description.md`` yet => pass), which is what lets one registration serve both
    phases. A real ``phase`` property would express it directly; that is the larger change
    #339 records for later.
    """
    return [c for c in cfg.gates_checks
            if c.get("tier") == "T4"
            and c.get("at_publish", c.get("scope", "repo") == "bundle")]


def _t4_passes(cfg: Config, d: Path, *, pending_id: bool = False) -> bool | None:
    """Run every configured T4-tier gate over the bundle. No T4 gate → nothing to
    enforce (True). Keeps publish decoupled from any one project's checker. A refusal is
    False, or None when it is for a configuration error of ``[gates] runner`` (#1293): the
    line saying so is out, and no text was judged.

    ``pending_id`` (``--no-issue``, #384): the gate must be told which mode it runs
    in, or the amnesty for the not-yet-assigned tracker id covers the WHOLE checker.
    The mode is exported as ``$PDCA_PENDING_ID``, derived from THIS run's flag —
    mirroring how the Check runner derives each gate's env from the driver's own
    state (``gates._run_one``: ``PDCA_BRIEF_BASE`` / ``PDCA_LANE``), never inherited:
    an ambient value is scrubbed, so a stray export from an earlier ``--no-issue``
    run cannot relax the tracker-id rule for a ticketed publish. The shipped checker
    honours it as ``contribcheck --no-issue`` (via the env, not an edit to the
    registered row line — that breaks ``copier update`` for instances that appended
    a row beside it)."""
    t4 = publish_gates(cfg)
    if not t4:
        return True
    env = {**os.environ, "PDCA_BUNDLE": str(d)}
    env.pop("PDCA_PENDING_ID", None)          # derived per run — never inherited (#384)
    if pending_id:
        env["PDCA_PENDING_ID"] = "1"
    for chk in t4:
        # Resolve `subcmd` through the SAME helper Check uses (#338). Reading the raw
        # `cmd` ran the empty string for a delegated row — and `subprocess.run("")` exits
        # 0, so a gate an instance believed it had registered passed vacuously at publish
        # while working correctly at Check.
        cmd, _shown, cmd_error = gates._delegated_cmd(chk, cfg.gates_runner, cfg.root)
        label = f"{chk.get('id', '')}: {chk.get('label', '')}".strip(": ")
        if cmd_error:
            print(f"publish: T4 gate '{label}' did not run: a configuration error of `[gates] "
                  f"runner` ({gates.runner_shown(cfg.gates_runner)}) — {cmd_error}. Nothing "
                  "was pushed; fix the runner and retry.", file=sys.stderr)
            return None
        # Heartbeat, not a bare captured run (#338): a T4 gate can be minutes of complete
        # silence — 6m25s measured for three parallel model review passes over a 300 KB
        # patch.diff — and on a bundle whose contribution texts already exist this is the
        # FIRST thing publish does, so the terminal goes quiet immediately and an operator
        # reasonably kills a working run.
        #
        # Deliberately NO `status=progress.bundle_activity`: that probe reports the newest
        # write in the bundle, which suits a Do leaf or an artifact-producing Check gate. A
        # T4 gate reads patch.diff and writes its report once, at the end, so the newest
        # write is whatever Check left hours earlier and every tick would render
        # "no writes 180m" — a stall warning on the very run proving it is not stalled.
        #
        # Announce BEFORE the heartbeat (#384, regression from the #338 rework; the
        # #181 "reads as a hang" finding): the first tick is a full interval away, and
        # on a bundle whose texts already exist this is publish's first action after
        # its guards. Same shape as the peer gate runner (gates._run_one). The
        # heartbeat label stays unprefixed — the announce already says "T4 gate".
        print(f"  · {f'T4 gate {label}'.rstrip()} (this can take minutes)…",
              file=sys.stderr, flush=True)
        try:
            rc, output, _ = progress.run_with_heartbeat(
                cmd, cwd=cfg.root, shell=True, env=env, capture=True,
                label=label or "T4 gate",
            )
        except Exception as exc:  # command not found, etc. — a failing gate, surfaced
            print(f"publish: T4 gate '{label}' could not run — {exc}", file=sys.stderr)
            return False
        if rc != 0:
            print(output.strip(), file=sys.stderr)
            return False
    return True


def _through_t4(cfg: Config, d: Path, *, pending_id: bool = False) -> Texts | None:
    """Bundle ``d``'s contribution texts as the T4 gate passed them (:func:`_t4_passes`), or None,
    with the line out, where it did not. The gate reads the bundle's files itself, for minutes
    maybe, so they are read before it starts and again once it is over: where the two differ,
    nobody can tell which text it judged (#1297). It runs once more then, as a gate that puts the
    texts right itself has nothing left to change."""
    for then in ("running it once more", "check them and retry"):
        texts = _read_texts(d)
        passed = _t4_passes(cfg, d, pending_id=pending_id)
        if not passed:
            if passed is not None:      # None: the runner's fault, and said so (#1293)
                print(f"publish: T4 contribution gate FAILED on {COMMIT_MSG} / {PR_BODY} for "
                      f"{d.name} — fix them and retry", file=sys.stderr)
            return None
        if texts is not None and _read_texts(d) == texts:
            return texts
        if unfinished.stopped(d, "publish"):     # that names what can have changed them
            return None
        print(f"publish: {COMMIT_MSG} / {PR_BODY} of {d.name} changed while the T4 gate ran, so "
              f"it may have passed another text — {then}", file=sys.stderr)
    return None


def _pinned_base(repo: Path, fetch_remote: str, base_ref: str) -> tuple[str, str]:
    """``(sha, error)`` — fetch and resolve the exact base commit the push will build on.

    Runs the SAME fetch the push plan's first step runs, then resolves ``base_ref`` to a
    commit SHA. The SHA — not the moving ref — is what the host-CI gate certifies and
    what :func:`_pin_checkout` rebases the push onto, so "certified tree == pushed tree"
    holds by construction (iteration-1 C5: a warm, no-fetch reconstruction certified a
    stale base while the push fetched afterward). A non-empty ``error`` means the base
    cannot be pinned; the caller fails closed."""
    r = subprocess.run(["git", "-C", str(repo), "fetch", fetch_remote],
                       capture_output=True, text=True)
    if r.returncode != 0:
        tail = (r.stderr or "").strip().splitlines()
        return "", f"`git fetch {fetch_remote}` failed ({tail[-1] if tail else 'no output'})"
    r = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet",
                        base_ref + "^{commit}"], capture_output=True, text=True)
    sha = (r.stdout or "").strip()
    if r.returncode != 0 or not sha:
        return "", f"base ref '{base_ref}' does not resolve after the fetch"
    return sha, ""


def _pin_checkout(steps: list[list[str]], git, branch: str, base_commit: str) -> list[list[str]]:
    """Rebase the push plan's ``checkout -B`` step onto the exact commit host CI certified.

    The plan was built against a moving ref (``<remote>/<base>``), which its own
    ``fetch`` step would re-resolve at push time — re-opening the certified-vs-pushed
    gap on a base that advances mid-publish (#311, iteration-1 C5). Matched on the
    step's verbs, not a list index, so a plan reordering can't silently pin the wrong
    step. ``^0`` is that commit alone: given a bare id, ``checkout`` goes to a branch of that
    name, which a publisher session can have made (#933)."""
    return [git("checkout", "-B", branch, f"{base_commit}^0") if c[3:5] == ["checkout", "-B"]
            else c for c in steps]


def _host_ci_passes(cfg: Config, d: Path, repo: Path, fetch_remote: str,
                    base_ref: str) -> tuple[bool, str]:
    """Run the declared host-only CI commands (``[gates] host_ci``, issue #311) against
    the exact tree the push would publish; ``(False, "")`` blocks the publish before
    anything is pushed.

    The pre-push counterpart of the Check-time host-CI rows (``gates._run_checks``) —
    but NOT the lane reconstruction those trust: the lane is deliberately warm and
    never fetches (``worktree.rebuild_for_gate`` — Check attests the base Do built
    against), while the push builds on the freshly fetched base, so a lane-based run
    can certify a stale base and still let publish push a tree the declared CI never
    saw (iteration-1 C5). So this fetches (the same fetch the push plan runs), PINS
    the resolved base commit, materializes an ephemeral ``base + patch.diff`` tree at
    that commit (``worktree.for_publish``), runs the commands there, and returns the
    pinned SHA so the push's ``checkout -B`` builds on it — certified tree == pushed
    tree, by construction.

    Nothing declared ⇒ ``(True, "")`` with no work at all — an instance that opts out
    is byte-identical to today (criterion c). EVERY command that does not pass blocks
    the push — including exit 77 (a Check gate's "cannot decide" channel) and any row
    hand-marked non-gating: the #311 criterion is literal ("a command that exits
    non-zero … blocks publish — no branch is pushed, no PR is opened"), the host's CI
    will fail the PR on these commands regardless of a carve-out, and sign-off did not
    bless one (iteration-1 C3). A refusal names the command on stderr and records
    every row plus the pinned base in the bundle's ``host-ci.json`` (removed again
    once they pass). Fail CLOSED when the base can't be pinned or no tree can be
    materialized — pushing content the declared CI never saw is the exact blind spot
    this closes. ``host-ci.json`` is no evidence (``state.EVIDENCE_OWNERS``), so the record of an
    unfinished beat is not of it and stays, as a refusal is to leave it; but nothing is written
    to a bundle that one holds by now (#1297)."""
    if not cfg.host_ci_checks:
        return True, ""
    record = d / HOST_CI_JSON

    def _refuse(reason: str, rows: list[dict], base: str = "") -> tuple[bool, str]:
        see = ""
        if not unfinished.stopped(d, "publish"):
            record.write_text(json.dumps({"overall": "fail", "reason": reason,
                                          "base": base, "rows": rows},
                                         indent=2) + "\n", encoding="utf-8")
            see = f"; see {d.name}/{HOST_CI_JSON}"
        print(f"publish: host CI gate — {reason} — nothing was pushed, no PR was "
              f"opened{see}.", file=sys.stderr)
        return False, ""

    sha, err = _pinned_base(repo, fetch_remote, base_ref)
    if not sha:
        return _refuse(f"cannot pin the base commit the push would build on — {err}", [])
    try:
        wt = worktree.for_publish(d, repo, sha)
    except worktree.WorktreeError as exc:
        return _refuse(f"no pushed-tree to run against ({exc})", [], base=sha)
    rows: list[dict] = []
    try:
        for chk in cfg.host_ci_checks:
            rows.append(gates._run_one(chk, cfg=cfg, cwd=wt, bundle=d,
                                       runner=cfg.gates_runner, worktree_path=wt))
    finally:
        worktree.overflow_remove(repo, wt)
    failed = [r for r in rows if r["result"] != "pass"]
    if failed:
        runner = gates.runner_misconfigured(failed)
        if runner:      # nothing was run, so nothing is said of the tree (#1293)
            whys = "; ".join(dict.fromkeys(r["path_line"] for r in failed))
            return _refuse(f"{len(failed)} host CI command(s) did not run: a configuration "
                           f"error of `[gates] runner` ({runner}) — {whys}; fix the runner "
                           "and retry", rows, base=sha)
        for r in failed:
            print(f"publish: host CI '{r['rule_id']}' did NOT pass against the pinned "
                  f"base + patch.diff ({r['result']}) — command: {r['oracle']}\n"
                  f"    {r['path_line']}", file=sys.stderr)
        return _refuse(f"{len(failed)} host CI command(s) did not pass against the "
                       f"tree the push would publish (base {sha[:12]} + patch.diff) — "
                       "fix the tree (or the command) and retry", rows, base=sha)
    if unfinished.stopped(d, "publish"):
        return False, ""
    record.unlink(missing_ok=True)
    return True, sha


def _check_repo(repo: Path, repo_spec: str, required_remotes=("upstream", "origin"), *,
                cfg: Config | None = None, base: str = "") -> int:
    """The local checkout must exist and have the remotes this publish path needs.

    A dirty tree is NOT a failure (issue #83): Do/Check edit the target in place, so the
    tree is normally dirty at publish time — :func:`_stash_worktree` cleans it for the
    checkout and :func:`_restore_worktree` puts it back. ``required_remotes`` is the set
    this path actually uses (base + push), so own-repo (no ``upstream``) is accepted.

    With ``cfg`` (both publish paths), a checkout whose git configuration or hooks may have
    changed during a publisher session is refused too, before the first git command here that
    would run what the session left (#933, :func:`checkout_baseline.refusal`). So is one where
    ``base``, the ``<remote>/<branch>`` to cut from, names another ref too: ``checkout -B``
    fails there, but only after it wrote out that ref's files, and ran a hook among them. And
    so is one with a file staged that is not in the work tree (:func:`_only_staged_refusal`).
    """
    hint = (f"create/clone the checkout for '{repo_spec}' at {repo} "
            "(or set [publisher.checkouts] in pdca.toml if it lives elsewhere)")
    if not (repo / ".git").exists():
        print(f"publish: checkout not found: {repo} — {hint}", file=sys.stderr)
        return 1
    refusal = checkout_baseline.refusal(cfg, repo_spec) if cfg is not None else ""
    if refusal:
        print(refusal, file=sys.stderr)
        return 1
    if base:
        named = subprocess.run(["git", "-C", str(repo), "rev-parse", "--symbolic-full-name",
                                base], capture_output=True, text=True)
        if named.returncode == 0 and not named.stdout.startswith("refs/remotes/"):
            print(f"publish: in {repo}, {base} names another ref too, not only the remote's "
                  "branch, so git cannot tell which to cut from. Delete that one and publish "
                  "again.", file=sys.stderr)
            return 1
    refusal = _only_staged_refusal(repo) if cfg is not None else ""
    if refusal:
        print(refusal, file=sys.stderr)
        return 1
    remotes = subprocess.run(["git", "-C", str(repo), "remote"],
                             capture_output=True, text=True).stdout.split()
    for r in required_remotes:
        if r not in remotes:
            print(f"publish: {repo} has no '{r}' remote — {hint}", file=sys.stderr)
            return 1
    return 0


def _current_ref(repo: Path) -> str:
    """The checkout's current branch (or commit SHA if detached) — to return to after publish.
    As ``checkout`` can take for no other branch (#933): not ``--short``, which is
    ``heads/<name>`` beside a tag of that name, and ``^0`` as in :func:`_pin_checkout`."""
    r = subprocess.run(["git", "-C", str(repo), "symbolic-ref", "--quiet", "HEAD"],
                       capture_output=True, text=True)
    ref = r.stdout.strip()
    if ref:
        return ref.removeprefix("refs/heads/")
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip() + "^0"


def _only_staged_refusal(repo: Path) -> str:
    """Why publish must not stash ``repo``'s changes now, or "": files are staged there that the
    work tree does not have (#933). Git's stash keeps what is staged, so restoring it writes
    them out, and runs one that is a hook: a publisher session can hide it there from the
    comparison, which never asks about the index. Nor does publish take them out: they can be
    the operator's, with no other copy.

    These are the new files, and the changed ones that git takes for unmodified because they are
    marked ``skip-worktree``, as those a sparse checkout leaves out are. So whether a file is
    there is asked of the work tree. As git has it, a directory in the file's place is not the
    file, nor is what a link above it leads to. One that is there is not compared with what is
    staged: docs/03-plan.md (STOP discipline, residual 6) says what that leaves open.

    ``status`` runs ``core.fsmonitor``, so :func:`_check_repo` asks this after the comparison.
    It writes nothing."""
    git = f"git -C {shlex.quote(str(repo))}"
    r = subprocess.run(["git", "-C", str(repo), "--no-optional-locks", "status", "--porcelain",
                        "-z", "--no-renames", "--untracked-files=no", "--ignore-submodules=all"],
                       capture_output=True)
    if r.returncode != 0:
        return (f"publish: refusing to publish into {repo}: `{git} status` fails (exit "
                f"{r.returncode}), so what is staged there is not known. Nothing was pushed.")
    top = repo.resolve()

    def there(name: str) -> bool:
        at = top / name
        return at.parent.resolve() == at.parent and (os.path.isfile(at) or os.path.islink(at))

    only = [entry[3:] for entry in os.fsdecode(r.stdout).split("\0")[:-1]
            if (entry[0] == "A" or entry[0] in "MT" and entry[1] == " ") and not there(entry[3:])]
    return "" if not only else checkout_baseline.listed(
        f"publish: refusing to publish into {repo}: staged there, but not in its work tree:", only,
        "Publish stashes your changes and restores them afterwards. Git would then write these "
        "files out, and run one that is a hook: a publisher session can hide it there. "
        f"`{git} show :<file>` shows you one. Commit those that are yours, take any other out "
        f"with `{git} reset -- <file>`, and publish again. Nothing was changed or pushed.")


def _stash_worktree(repo: Path) -> bool:
    """Stash the target's dirty tree (incl. untracked) so ``checkout -B`` + ``apply`` run on
    a clean base; return True iff something was stashed (the caller restores it). Publish
    re-applies the fix from ``patch.diff``, so the working-tree edits are not needed here.

    A push that saves nothing (only a submodule is dirty) is no stash: the pop would take an
    older entry, and with it a hook that a publisher session left there (#933). What is staged
    and not in the work tree is stashed too, and written out by the restore: publish has refused
    by then (:func:`_only_staged_refusal`), ``pdca revert`` does not."""
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                              errors="surrogateescape").stdout

    if not git("status", "--porcelain").strip():
        return False
    newest = git("rev-parse", "--verify", "--quiet", "refs/stash")
    git("stash", "push", "--include-untracked", "-m", "pdca-publish")
    return git("rev-parse", "--verify", "--quiet", "refs/stash") != newest


def _restore_worktree(repo: Path, orig_ref: str, stashed: bool) -> None:
    """Return the checkout to where publish found it: back on ``orig_ref`` with the stashed
    edits popped — so Do/Check's edit-in-place survives a publish. Best-effort."""
    subprocess.run(["git", "-C", str(repo), "checkout", "--quiet", orig_ref],
                   capture_output=True, text=True)
    if stashed:
        subprocess.run(["git", "-C", str(repo), "stash", "pop"], capture_output=True, text=True)


_BY_RE = re.compile(r"^- By / date:\s*(.+?)\s*/", re.MULTILINE)


def _signoff_by(d: Path) -> str:
    """The name from §9 'By / date', for the publish record."""
    summary = d / "SUMMARY.md"
    if not summary.exists():
        return ""
    m = _BY_RE.search(signoff.signoff_section(summary.read_text(encoding="utf-8")))
    return m.group(1).strip() if m else ""


# GitHub's auto-close parser fires only on a BARE `#<id>` right after a closing keyword
# (`Fixes #123`); a Markdown link (`Fixes [#123](url)`) is NOT recognised, so the issue
# silently stays open on merge (#233). So the closing trailer must stay bare — and the
# clickable tracker reference lives on a SEPARATE (non-closing) line.
_CLOSING_VERB_RE = re.compile(r"(?i)^\s*(fix(e[sd])?|close[sd]?|resolve[sd]?)\b")
_SUMMARY_RE = re.compile(r"(?i)^\s*#+\s*summary\b")


def _normalize_tracker_refs(cfg: Config, d: Path, issue_id: str,
                            body: bytes | None = None) -> bytes | None:
    """Make ``pr-description.md`` auto-close-safe AND keep a deterministic clickable link.

    Two guarantees, neither relying on the model complying with the prompt:

    * **Auto-close (#233):** the closing-keyword trailer stays a BARE ``#<id>`` — strip any
      ``[#<id>](url)`` wrapper off a ``Fixes/Closes/Resolves`` line back to ``#<id>``, since
      GitHub auto-closes only on the bare form.
    * **Click-through (#238 review):** when ``issue_url_pattern`` is configured for a real
      (numeric) ticket, a clickable ``[#<id>](url)`` reference must exist somewhere OTHER
      than that closing trailer — so a weak/omitting model can't drop it. An existing such
      link is kept; else a bare non-closing ``#<id>`` (e.g. a Summary ``Reported in #<id>``)
      is linked; else a ``Reported in [#<id>](url).`` line is inserted at the end of the
      Summary section (or the top of the body if there is no Summary heading).

    ``body``: the text to go by, the one T4 passed, whatever the file holds by now (#1297); None:
    the file's. Returns the text to send, which goes into the file too where it changed.

    Idempotent; a no-op for a non-numeric (slug / ``--no-issue``) id or a missing body. None,
    with the line out, only where the body is to change and the record of an unfinished beat
    stands in the way (#1297).
    """
    body_path = d / PR_BODY
    if body is None:
        body = body_path.read_bytes() if body_path.is_file() else b""
    if not issue_id.isdigit() or not body:
        return body
    linked = re.compile(r"\[#" + re.escape(issue_id) + r"\]\([^)]*\)")   # `[#123](…)`
    bare = re.compile(r"(?<!\[)#" + re.escape(issue_id) + r"\b")         # bare `#123`
    lines = body.decode("utf-8").splitlines(keepends=True)
    changed = False

    # (1) Auto-close: bare the closing-keyword trailer (strip any link wrapper).
    for i, line in enumerate(lines):
        if _CLOSING_VERB_RE.match(line) and linked.search(line):
            new = linked.sub(f"#{issue_id}", line)
            if new != line:
                lines[i], changed = new, True

    # (2) Click-through: guarantee a clickable reference off the closing trailer.
    url = cfg.issue_url_pattern.format(id=issue_id) if cfg.issue_url_pattern else ""
    if url:
        def non_closing(i: int) -> bool:
            return not _CLOSING_VERB_RE.match(lines[i])
        if not any(non_closing(i) and linked.search(lines[i]) for i in range(len(lines))):
            # Prefer linking a bare `#id` already in prose (e.g. Summary "Reported in #123").
            for i in range(len(lines)):
                if non_closing(i) and bare.search(lines[i]):
                    lines[i] = bare.sub(f"[#{issue_id}]({url})", lines[i], count=1)
                    changed = True
                    break
            else:
                # No reference outside the trailer → insert one at the end of the Summary.
                ref = f"Reported in [#{issue_id}]({url}).\n"
                s = next((i for i, ln in enumerate(lines) if _SUMMARY_RE.match(ln)), None)
                if s is not None:
                    end = next((k for k in range(s + 1, len(lines))
                                if lines[k].lstrip().startswith("#")), len(lines))
                    last = max((k for k in range(s + 1, end) if lines[k].strip()), default=s)
                    lines.insert(last + 1, ref)
                else:
                    lines[0:0] = [ref, "\n"]
                changed = True

    if changed:
        # The body alone is left out of the record, which then still tells of a commit message
        # that something else changed meanwhile.
        if not unfinished.may_write(d, "publish", only=(PR_BODY,)):
            return None
        leaves._replace_record(body_path, "".join(lines))
        return "".join(lines).encode("utf-8")
    return body
