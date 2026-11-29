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
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import brief, gates, leaves, merged, progress, remark_round, state, waves, worktree
# Aliased: `publish()` builds a local `record = {...}` (its publish.json payload,
# below) that would shadow the module name at the #317 call-in.
from . import record as record_mod
from .config import Config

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


def _ensure_texts(cfg: Config, d: Path) -> bool:
    """Draft the two contribution artifacts with the publisher leaf if absent (only-if-
    missing, so re-runs never clobber an edited text); False when still missing after."""
    if not ((d / COMMIT_MSG).is_file() and (d / PR_BODY).is_file()):
        print("publish: drafting contribution artifacts "
              f"({COMMIT_MSG} / {PR_BODY})…", file=sys.stderr)
        leaves.run_publish(d, cfg)
    if not ((d / COMMIT_MSG).is_file() and (d / PR_BODY).is_file()):
        print(f"publish: {COMMIT_MSG} / {PR_BODY} still missing — aborting", file=sys.stderr)
        return False
    return True


def draft_texts(cfg: Config, d: Path, *, run_t4: bool = True, draft: bool = True) -> bool:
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

    Returns True when the phase succeeded — including the cases where there is
    legitimately nothing to draft (not COMPLETE, a close/no-fix empty patch, no usable
    target): :func:`publish`'s own guards re-decide and report those with their richer
    messages. False = drafting or T4 failed: do not enter the mechanics loop. (The
    ``--no-issue``/pending-id narrow T4 mode stays exclusive to :func:`publish` — the
    flow never publishes pending-id, so this pre-pass always gates in the default
    id-known mode.)
    """
    if state.state(d) != state.COMPLETE:
        return True
    patch = d / "patch.diff"
    if not patch.is_file() or not patch.read_text(encoding="utf-8").strip():
        return True                                  # close/no-fix: nothing to contribute
    repo_spec, base, _slug = _resolve_target(d)
    if not repo_spec or not base:
        return True                                  # non-contributing cycle
    if draft:
        if not _ensure_texts(cfg, d):
            return False
    elif not ((d / COMMIT_MSG).is_file() and (d / PR_BODY).is_file()):
        print(f"publish: {COMMIT_MSG} / {PR_BODY} missing at validation for {d.name} — "
              "a later draft removed them? NOT re-drafting mid-validation; the bundle "
              "is not ready.", file=sys.stderr)
        return False
    if run_t4 and not _t4_passes(cfg, d):
        print(f"publish: T4 contribution gate FAILED on {COMMIT_MSG} / {PR_BODY} for "
              f"{d.name} — fix them and retry", file=sys.stderr)
        return False
    return True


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
    texts_prevalidated: bool = False,
) -> int:
    """Contribute an accepted bundle's fix as a draft PR. Return a process code.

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
    sets it, keeping the lazy draft+gate path self-contained.

    A bundle with a live remark round goes to :func:`_publish_round` before anything else,
    which reads none of ``texts_prevalidated``, ``open_pr`` or ``skip_if_no_target``: a
    round is pushed onto the PR it answers, and gates its own texts once.
    """
    d = cfg.bundle(issue_id)
    today = today or datetime.date.today().isoformat()

    # A live remark round (issue #921): patch.diff is a delta built on the PR's own head, and
    # the paths below cut a fresh branch off the base and force-push it over the PR (the
    # `--force-with-lease` push), which would replace the PR's work with the delta alone. So
    # a round is published its own way (#922), before anything below is drafted, cut or
    # pushed: one commit on top of the PR's head, pushed onto its branch with a plain push.
    if remark_round.live(d):
        return _publish_round(cfg, d, issue_id, dry_run=dry_run, pending_id=pending_id)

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
    if not texts_prevalidated:
        if not _ensure_texts(cfg, d):
            return 1

        # T4 contribution gate — the artifacts MUST pass before anything is pushed, in
        # BOTH modes. Under pending_id (--no-issue) the gate itself runs in the narrow
        # pending-id mode (#384): the one thing legitimately missing is the
        # not-yet-assigned tracker id, so exactly that requirement is dropped — by the
        # checker (`contribcheck --no-issue` via $PDCA_PENDING_ID), not by waving the
        # whole failed gate through as a printed flag, which also amnestied a broken PR
        # body / commit message. Whatever still fails here is a real defect that blocks
        # the push. The bundle is still recorded id_pending so the human adds the id
        # and re-gates T4 before ready.
        if not _t4_passes(cfg, d, pending_id=pending_id):
            print(f"publish: T4 contribution gate FAILED on {COMMIT_MSG} / {PR_BODY} — "
                  "fix them and retry", file=sys.stderr)
            return 1
    elif not ((d / COMMIT_MSG).is_file() and (d / PR_BODY).is_file()):
        # Defensive: prevalidated promises the texts exist; a vanished artifact means
        # the promise no longer holds — refuse rather than push without a commit message.
        print(f"publish: {COMMIT_MSG} / {PR_BODY} missing despite prevalidation — "
              "aborting", file=sys.stderr)
        return 1

    # Stack mode (issue #54): the brief names an existing PR's head branch — contribute a
    # commit onto it instead of a new PR. The shared spine above (guard, target, artifacts,
    # T4) already ran; the branch/steps/PR step are what differ.
    onto = brief.onto_branch(d / "brief.md")
    if onto is not None:
        return _publish_stacked(cfg, d, repo_spec, onto,
                                dry_run=dry_run, by=by, today=today, pending_id=pending_id)

    # Auto-stacked chain (issue #123): the brief `Stacks on:` a prereq whose branch was
    # produced earlier in THIS run — build + publish a NEW draft PR based on that branch (a
    # separate stacked PR), not on the target base. Distinct from `Onto branch` (#54), which
    # appends a commit to one existing PR. The base is derived from the prereq's publish.json
    # (never hand-written — it doesn't exist at Plan time). A wave's recorded stack base wins,
    # as in :func:`_stack_base_branch`.
    wave_base = _read_stack_base(d)
    wave_tip = read_stack_base_tip(d)
    stack_branch = wave_base or _stacks_on_branch(cfg, d)
    if brief.stacks_on(d / "brief.md") and not stack_branch:
        print(f"publish: {d.name} `Stacks on` a prereq with no published branch yet — the "
              "prereq must publish first (the flow schedules this).", file=sys.stderr)
        return 1

    branch = _branch_name(cfg, d, slug)
    summary_line = (d / COMMIT_MSG).read_text(encoding="utf-8").splitlines()[0]
    repo = _checkout_path(cfg, repo_spec)

    git = lambda *a: ["git", "-C", str(repo), *a]
    base_remote = cfg.base_remote
    own_repo = base_remote == "origin"
    wave_stacked = cfg.wave_mode != "merge" and bool(wave_base)
    # Stacked: cut the dependent's branch off the PARENT / integration branch (on origin) so it
    # carries the predecessors' work; otherwise off the target base (#123). A wave>0 bundle is
    # cut from the line commit it was built on, when the run recorded one (#593): the line
    # keeps growing after its wave, so a held bundle published later off the branch as it is
    # THEN would carry later waves' work into its PR against the real base. That commit IS
    # `checkout_base`, so the host-CI gate below fetches, pins and certifies the same commit
    # (its `host_ci_base` is the recorded tip), and `_line_tip_refusal` first checks the line
    # still holds it. pr_base is what `gh --base` gets — and it MUST be a branch in the
    # upstream (`--repo`) repo.
    cut_from_tip = wave_stacked and bool(wave_tip)
    if cut_from_tip:
        checkout_base = wave_tip
    else:
        checkout_base = f"origin/{stack_branch}" if stack_branch else f"{base_remote}/{base}"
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
    pr_base = stack_branch if (stack_branch and own_repo and not wave_stacked) else base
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
    if cfg.wave_mode == "merge":
        refusal = _merge_base_refusal(cfg, d, repo_spec, pr_base, base)
        if refusal:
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
        # on non-DCO hosts (issue #81).
        git("commit", "-s", "-F", str((d / COMMIT_MSG).resolve())),
        # `--force-with-lease`, not a plain push: re-publishing a rebuilt bundle (after
        # `signoff --iterate-do`) commits a FRESH `checkout -B branch origin/<base>` off
        # the current base, which is not a fast-forward of the previous attempt already on
        # the PR branch — a plain push is rejected and the re-Done bundle never publishes
        # (#108). The lease is safe: `fetch` above refreshed `origin/<branch>`, so the
        # force refuses if the remote moved unexpectedly, and it still creates the branch
        # on a first publish.
        git("push", "--force-with-lease", "-u", "origin", branch),
    ]
    # A fork-based PR's --head must be OWNER:BRANCH — `gh` resolves a bare branch name
    # against the *base* repo (where the fork branch doesn't exist) and fails with
    # "Head ref must be a branch". The branch lives on origin (the fork).
    head = f"{_fork_owner(repo) or repo_spec.split('/')[0]}:{branch}"
    # Normalize the PR body's tracker refs (#233 + #238 review): bare the closing-keyword
    # trailer so GitHub auto-closes on merge, and deterministically ensure a clickable
    # `[#id](url)` reference off that trailer when a URL pattern is configured. Done AFTER
    # the T4 gate (which sees the model's raw output) and just before `--body-file` reads it.
    _normalize_tracker_refs(cfg, d, issue_id)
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

    # Real run: the checkout must exist with the base + push remotes. Do/Check edit the
    # target in place, so the tree is normally dirty — stash it (publish re-applies the
    # fix from patch.diff onto a fresh branch, it doesn't use the working tree) and
    # restore it afterward, so edit-in-place and a clean publish checkout coexist (#83).
    rc = _check_repo(repo, repo_spec, required_remotes={base_remote, "origin"})
    if rc != 0:
        return rc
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
    if ci_base:
        steps = _pin_checkout(steps, git, branch, ci_base)

    orig_ref = _current_ref(repo)
    stashed = _stash_worktree(repo)
    try:
        for c in steps:
            print("→ " + " ".join(c[3:]))  # drop the `git -C <repo>` prefix in the echo
            if subprocess.run(c).returncode != 0:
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
            r = subprocess.run(pr_cmd, capture_output=True, text=True)
        except Exception as exc:  # noqa: BLE001 — any raise here comes after the push
            r = subprocess.CompletedProcess(pr_cmd, 1, "",
                                            f"{type(exc).__name__}: {exc}")
        out = (r.stdout or "").strip()
        if r.returncode != 0:
            pr_failed = True
            print(r.stderr, file=sys.stderr)
            print(f"\n!!! publish: branch {branch} is pushed to origin, but "
                  "`gh pr create` FAILED — no draft PR was opened.\n"
                  f"    Open the draft PR by hand, or re-run `pdca publish {issue_id}`. "
                  "This is NOT done.\n",
                  file=sys.stderr)
        else:
            print(out)
            pr_url = out.splitlines()[-1] if out else ""

    record = {
        "mode": "stacked-pr" if stack_branch else "new-pr",
        "branch": branch, "pr_url": pr_url, "base": pr_base, "repo": repo_spec,
        "by": by or _signoff_by(d) or cfg.author or "unknown", "date": today,
        "id_pending": pending_id,
    }
    if ci_base:
        # The base commit the host-CI gate certified — and, via _pin_checkout, the exact
        # parent the pushed branch was built on (#311): auditable certified == pushed.
        record["host_ci_base"] = ci_base
    if cut_from:
        record["cut_from"] = cut_from
    if stack_branch:
        record["stacks_on"] = brief.stacks_on(d / "brief.md")
    (d / "publish.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")

    # A requested-but-failed PR is a partial run, not a success — the branch is
    # pushed but the cycle isn't done. Exit non-zero so `flow` doesn't read the
    # empty pr_url as "published".
    if pr_failed:
        return 1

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
    return 0


def _publish_stacked(
    cfg: Config, d: Path, repo_spec: str, onto: tuple[str, str], *,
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
    owner = _fork_owner(repo, remote) or repo_spec.split("/")[0]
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
        git("commit", "-s", "-F", str((d / COMMIT_MSG).resolve())),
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

    rc = _check_repo(repo, repo_spec, required_remotes={remote})
    if rc != 0:
        return rc

    # Resolve the existing PR BEFORE pushing — never push a commit to a branch with no PR.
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

    # Stash the (Do/Check-dirtied) tree so checkout -B + apply run clean; restore after (#83).
    orig_ref = _current_ref(repo)
    stashed = _stash_worktree(repo)
    try:
        for c in steps:
            print("→ " + " ".join(c[3:]))  # drop the `git -C <repo>` prefix in the echo
            if subprocess.run(c).returncode != 0:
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
        "by": by or _signoff_by(d) or cfg.author or "unknown", "date": today,
        "id_pending": pending_id,
    }
    if ci_base:
        rec["host_ci_base"] = ci_base  # certified == pushed, auditable (#311)
    (d / "publish.json").write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")

    print(f"\nCommit stacked onto {repo_spec} PR branch {branch} ({pr_url}).")
    print(f"  watch CI:  gh pr checks {pr_url} --watch")
    if pending_id:
        print("  ⚠ id_pending: contributed without a tracker id — add the trailer "
              "(Fixes #N) and re-run T4 before marking the PR ready.")
    print("  STOP: review CI, then mark it ready / merge yourself — the human's step.")
    # Recording call-in (#317): same contract as the new-PR path — strictly after
    # this path's publish.json write, best-effort, no-op under mode "off".
    record_mod.after_publish(cfg)
    return 0


def _git_says(r: subprocess.CompletedProcess) -> str:
    """What a failed git (or gh) step said, on one line: its ``error:`` / ``fatal:`` lines,
    a push's ``! [rejected]`` line and what the remote said, else its last line on stderr
    (where git puts a failing hook's own output: ``worktree add`` prints "HEAD is now at …"
    on stdout even when its post-checkout hook fails), else on stdout, else its exit code."""
    err = [ln.strip() for ln in (r.stderr or "").splitlines() if ln.strip()]
    out = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    said = [ln for ln in err + out if ln.startswith(("error:", "fatal:", "!", "remote:"))]
    return " / ".join(said or err[-1:] or out[-1:]) or f"exit {r.returncode}"


def _publish_round(cfg: Config, d: Path, issue_id: str, *, dry_run: bool,
                   pending_id: bool) -> int:
    """Publish bundle ``d``'s accepted remark round (issue #922): its ``patch.diff``, the
    round's delta on the PR's head, as ONE commit whose only parent is the round's
    ``pinned_head``, pushed onto the PR's existing branch with a plain push. Return a process
    code.

    In order: the round is accepted; ``remark-round.json`` and ``publish.json`` are readable
    and name the same PR and branch, and the round's ``contribution`` ends in its archive; a
    round already done (its ``pushed`` entry, ``remark_round.pushed_entry``) pushes nothing.
    ``patch.diff`` is then read once (the snapshot): everything after uses those bytes, host
    CI included, and the bundle's file is compared with them just before the push, so a
    publisher leaf or a hook that edits it stops the push. An empty delta is recorded as
    ``no-change`` and pushes nothing; a gitlink change is refused. A dry run prints the plan.
    Then: the open PR for the branch must be the recorded one; the first publish's texts
    move into the round's archive and fresh ones are drafted and T4-gated, once; the
    expected tree is computed from ``pinned_head`` + the snapshot in a temporary index (no
    working tree, no hook); host CI runs on ``pinned_head`` + the snapshot, once its
    worktree's files are found to make the expected tree; the branch is
    fetched; the commit is made in a throwaway detached worktree at ``pinned_head`` (the
    repo's hooks run there), checked — its tree is the expected tree, its only parent is
    ``pinned_head``, ``patch.diff`` is unchanged — and pushed from there, never forced. Only
    once the push succeeded are the records written: ``remark-round.json``'s ``pushed`` entry
    and the snapshot's sha256 for the round (``remark_round.PATCHES``, #923) first, in one
    write, then ``publish.json`` (``round_commits`` appended; the merge marker's hash moved to
    the snapshot only where the PR is already marked). The no-change path records that sha256
    beside its ``no-change`` entry the same way and leaves ``publish.json`` as it is.

    The operator's checkout is never touched: against it run only ``remote``, ``fetch``,
    ``rev-parse``, the temporary-index commands and ``worktree add`` / ``remove`` / ``prune``
    — never ``stash``, ``checkout``, ``reset``, ``add`` or ``commit``. Any failing step stops
    with one line naming the bundle, the step and what the tool said, records nothing, and
    removes the worktree (one whose post-checkout hook failed included) and the snapshot;
    ``pdca publish <id>`` is the retry. Nothing tries to work out why a step failed (a branch
    someone else moved on surfaces as git's own refusal of the push; one rewound to an
    ancestor of ``pinned_head`` is not refused, as the push fast-forwards it). A record write
    that fails after the push is the one failure not to retry: its line says the commit is
    already on the PR and lists what to record by hand, with the values — the ``pushed``
    entry unless that write succeeded, ``round_commits``, and the merge marker's hash where
    the PR is marked."""
    retry = f"pdca publish {issue_id}"
    record_name = remark_round.RECORD

    def fail(step: str, why: str) -> int:
        print(f"publish: {d.name} — the round publish stopped at {step}: {why}. Nothing was "
              f"pushed or recorded; retry with `{retry}`.", file=sys.stderr)
        return 1

    # 1. Only an accepted round is published.
    if state.state(d) != state.COMPLETE:
        print(f"publish: {d.name} — {remark_round.line(d)}; nothing was pushed.",
              file=sys.stderr)
        return 1

    # 2. Both records readable, and naming the same PR, before anything else is done.
    rec = remark_round.read(d) or {}
    pinned, branch, pr_url = rec.get("pinned_head"), rec.get("branch"), rec.get("pr_url")
    rounds = rec.get("rounds")
    done, unread = remark_round.pushed_entry(rec)
    # The round's archive, where the first publish's texts go (step 8): the last entry of
    # `contribution`, an `iteration-v<n>` directory of the bundle. Anything else (none, "",
    # ".") would name the bundle itself, so the round would commit with those texts.
    names = rec.get("contribution")
    archive = names[-1] if isinstance(names, list) and names else None
    pub = _publish_record(d)
    commits = pub.get("round_commits", []) if isinstance(pub, dict) else []
    bad = ""
    if not rec:
        bad = f"{record_name} cannot be read as a JSON object"
    elif not (isinstance(pinned, str) and remark_round._SHA.fullmatch(pinned)):
        bad = f"{record_name}'s `pinned_head` is {pinned!r}, not a 40- or 64-hex commit"
    elif not (isinstance(branch, str) and branch):
        bad = f"{record_name}'s `branch` is {branch!r}, not a branch name"
    elif not (isinstance(pr_url, str) and pr_url):
        bad = f"{record_name}'s `pr_url` is {pr_url!r}, not a PR URL"
    elif isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1:
        bad = f"{record_name}'s `rounds` is {rounds!r}, not a round number of 1 or more"
    elif unread:
        bad = f"{record_name}'s {unread}"
    elif not (isinstance(archive, str) and remark_round._ARCHIVE.fullmatch(archive)
              and (d / archive).is_dir()):
        bad = (f"{record_name}'s `contribution` is {names!r}: its last entry must be the "
               "round's archive, an `iteration-v<n>` directory of the bundle")
    elif not isinstance(pub, dict):
        bad = "publish.json cannot be read as a JSON object"
    elif pub.get("mode") == "stacked":
        bad = ("publish.json's `mode` is \"stacked\" (an `Onto branch` commit on an existing "
               "PR), which no remark round is opened for")
    elif pub.get("pr_url") != pr_url:
        bad = f"publish.json's `pr_url` {pub.get('pr_url')!r} is not the round's {pr_url!r}"
    elif pub.get("branch") != branch:
        bad = f"publish.json's `branch` {pub.get('branch')!r} is not the round's {branch!r}"
    elif not isinstance(commits, list):
        bad = f"publish.json's `round_commits` is {commits!r}, not a list"
    if bad:
        return fail("its records", bad)

    # 3. This round is done already: nothing to push.
    if done is not None:
        print(f"publish: {d.name} — {remark_round.line(d)}.")
        return 0

    # 3a. The snapshot: patch.diff read once. A missing one is an empty delta, as everywhere a
    # round's patch is read (`merged.has_patch`, `remark_round._changed_files`).
    try:
        snap = (d / "patch.diff").read_bytes()
    except FileNotFoundError:
        snap = b""
    except OSError as exc:
        return fail("reading patch.diff", str(exc))
    key = str(rounds)
    history = rec.get(remark_round.PUSHED) or {}
    # Issue #923 (E): what the PR holds for this round, recorded beside `pushed` in the same
    # write: the sha256 of the bytes this publish read. A round bundle's merge marker is read
    # against it (`merged.marked_for_merge`), never against an archive.
    hashes = rec.get(remark_round.PATCHES)
    hashes = {**(hashes if isinstance(hashes, dict) else {}),
              key: hashlib.sha256(snap).hexdigest()}

    # 4. An accepted round that changed nothing (every thread declined): nothing to commit.
    if not snap.strip():
        if dry_run:
            print(f"publish --dry-run — {d.name}: remark round {rounds} changed nothing "
                  f"(patch.diff is empty): would record {remark_round.PUSHED}[\"{key}\"] = "
                  f"\"{remark_round.NO_CHANGE}\" in {record_name}; no commit, no push")
            return 0
        rec[remark_round.PUSHED] = {**history, key: remark_round.NO_CHANGE}
        rec[remark_round.PATCHES] = hashes
        try:
            remark_round._write(d / record_name, rec)
        except OSError as exc:
            return fail(f"writing {record_name}", str(exc))
        print(f"publish: {d.name} — {remark_round.line(d)}.")
        return 0

    # 5. A submodule gitlink change, refused as `worktree.for_publish` refuses it: `git apply`
    # would leave the submodule as it is and still exit 0.
    if worktree._GITLINK_RE.search(snap.decode("utf-8", "replace")):
        return fail("the submodule check", "patch.diff changes a submodule gitlink (mode "
                    "160000), which `git apply` skips without a word, so the commit would not "
                    "be pinned_head + patch.diff (#296)")

    repo_spec = _resolve_target(d)[0]
    repo = _checkout_path(cfg, repo_spec) if repo_spec else None
    pr_list = ["gh", "pr", "list", "--repo", repo_spec or "?", "--head", branch,
               "--state", "open", "--json", "url,number,headRefName,headRepositoryOwner"]

    # 6. The plan, and nothing else.
    if dry_run:
        at = repo if repo is not None else "<the target checkout>"
        tmp = f"{at}{worktree._OVF_SUFFIX}<n>"
        print(f"publish --dry-run — {d.name} → remark round {rounds}: one commit onto "
              f"{branch} ({pr_url}), on top of pinned_head {pinned}:")
        print("  " + " ".join(shlex.quote(x) for x in pr_list)
              + f"   # the open PR for {branch} must be {pr_url}")
        print(f"  # texts: the first publish's {COMMIT_MSG} / {PR_BODY} move into {archive}/; "
              "fresh ones are drafted and T4-gated, once")
        print(f"  # expected tree: {pinned} + patch.diff in a temporary index (read-tree, apply "
              "--cached, write-tree): no working tree, no hook")
        if cfg.host_ci_checks:
            print(f"  # host CI gate (#311): {len(cfg.host_ci_checks)} declared command(s) "
                  f"against {pinned} + patch.diff as read in an ephemeral worktree — ANY "
                  "non-zero exit blocks the push")
        print(f"  git -C {shlex.quote(str(at))} fetch origin {shlex.quote(branch)}")
        print(f"  git -C {shlex.quote(str(at))} worktree add --force --detach {tmp} {pinned}"
              "   # a throwaway worktree: the checkout itself is not touched")
        print(f"  git -C {tmp} apply --index <patch.diff as read>")
        print(f"  git -C {tmp} commit -s -F {shlex.quote(str((d / COMMIT_MSG).resolve()))}")
        print(f"  # check: the commit's tree is the expected tree, its only parent is {pinned}, "
              "and patch.diff is unchanged")
        print(f"  git -C {tmp} push origin HEAD:refs/heads/{shlex.quote(branch)}"
              "   # a plain push, never forced: the host takes only a fast-forward")
        print(f"  git -C {shlex.quote(str(at))} worktree remove --force {tmp}")
        return 0

    # 7. The checkout, and the PR: the open one for the branch must be the one recorded.
    if repo is None:
        return fail("the checkout", "the brief names no `Repo + branch target`, so there is "
                    "no checkout to publish the round from")
    if _check_repo(repo, repo_spec, required_remotes={"origin"}) != 0:
        return fail("the checkout", "see the line above")
    owner = _fork_owner(repo) or repo_spec.split("/")[0]
    try:
        found = _existing_pr(pr_list, branch, owner)
    except OSError as exc:
        return fail("the open-PR lookup", f"`gh pr list` could not run ({exc})")
    if found != pr_url:
        return fail("the open-PR lookup", f"`gh pr list --head {branch} --state open` finds "
                    f"{found or 'no open PR'} for {owner}:{branch}, not the round's {pr_url}")

    tmp_dir = Path(tempfile.mkdtemp(prefix="pdca-round-"))
    wt: Path | None = None
    try:
        snapshot = tmp_dir / "patch.diff"
        snapshot.write_bytes(snap)

        # 8. The texts: the first publish's go with the attempt they described (the round's
        # archive, checked at step 2), unless it holds them already (a retry); then fresh
        # ones, T4-gated once.
        try:
            for name in (COMMIT_MSG, PR_BODY):
                src, dst = d / name, d / archive / name
                if src.is_file() and not (dst.exists() or dst.is_symlink()):
                    src.rename(dst)
        except OSError as exc:
            return fail("the texts", f"the first publish's texts could not be moved into "
                        f"{archive}/ ({exc})")
        if not _ensure_texts(cfg, d):
            return fail("the texts", f"{COMMIT_MSG} / {PR_BODY} could not be drafted")
        if not _t4_passes(cfg, d, pending_id=pending_id):
            return fail("the T4 gate", f"{COMMIT_MSG} / {PR_BODY} did not pass it (its output "
                        "is above); fix them")

        # 9. The expected tree, from pinned_head + the snapshot in a temporary index.
        env = {**os.environ, "GIT_INDEX_FILE": str(tmp_dir / "index")}
        for args in (("read-tree", pinned), ("apply", "--cached", str(snapshot)),
                     ("write-tree",)):
            r = subprocess.run(["git", "-C", str(repo), *args], env=env,
                               capture_output=True, text=True)
            if r.returncode != 0:
                return fail("the expected tree", f"`git {' '.join(args[:2])}` on {pinned}: "
                            f"{_git_says(r)}")
        expected = r.stdout.strip()

        # 10. Host CI, certifying pinned_head + the snapshot: the tree the commit must have,
        # whatever the bundle's patch.diff holds by now (never the fetched branch either).
        # Its worktree's files are checked against that tree before any command runs.
        ci_ok, _certified = _host_ci_passes(cfg, d, repo, "origin", pinned, patch=snapshot,
                                            expect_tree=expected)
        if not ci_ok:
            return fail("the host CI gate", f"see the lines above and {d.name}/{HOST_CI_JSON}")

        # 11. The branch must still be on origin: nothing here recreates it.
        r = subprocess.run(["git", "-C", str(repo), "fetch", "origin", branch],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return fail("the fetch", f"`git fetch origin {branch}`: {_git_says(r)}")

        # 12. The commit, in a throwaway worktree at pinned_head (`worktree.for_publish`'s
        # shape: a crash leftover is reclaimed by the overflow sweep), checked, then pushed.
        def in_wt(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True)

        path = worktree._overflow_path(repo)
        subprocess.run(["git", "-C", str(repo), "worktree", "prune"], capture_output=True)
        # Removed in the `finally` whatever the add returns: git keeps the worktree it made
        # when only the post-checkout hook failed.
        wt = path
        r = subprocess.run(["git", "-C", str(repo), "worktree", "add", "--force", "--detach",
                            str(path), pinned], capture_output=True, text=True)
        if r.returncode != 0:
            return fail("the throwaway worktree", f"`git worktree add --detach` at {pinned}: "
                        f"{_git_says(r)}")
        r = in_wt("apply", "--index", str(snapshot))
        if r.returncode != 0:
            return fail("the apply", f"patch.diff does not apply onto {pinned}: {_git_says(r)}")
        r = in_wt("commit", "-s", "-F", str((d / COMMIT_MSG).resolve()))
        if r.returncode != 0:
            return fail("the commit", f"`git commit` (the repo's hooks run): {_git_says(r)}")
        tree = in_wt("rev-parse", "--verify", "HEAD^{tree}").stdout.strip()
        parents = in_wt("rev-list", "--parents", "-n", "1", "HEAD").stdout.split()
        try:
            now = (d / "patch.diff").read_bytes()
        except OSError:
            now = None
        if tree != expected:
            return fail("the tree check", "the commit's tree is not pinned_head + patch.diff — "
                        "a commit hook changed it")
        if parents[1:] != [pinned]:
            return fail("the tree check", f"the commit's parents are {parents[1:]}, not "
                        f"pinned_head {pinned} alone")
        if now != snap:
            return fail("the tree check", "patch.diff in the bundle is not what this publish "
                        "read and committed — the publisher leaf or a hook edited it")
        sha = parents[0]
        print(f"→ git push origin HEAD:refs/heads/{branch}   (round {rounds}, {sha})")
        r = in_wt("push", "origin", f"HEAD:refs/heads/{branch}")
        if r.returncode != 0:
            return fail("the push", f"`git push origin HEAD:refs/heads/{branch}`: "
                        f"{_git_says(r)}")
    finally:
        if wt is not None:
            worktree.overflow_remove(repo, wt)
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # 13. The records, only now, in this order: the round's first, then publish.json. Each
    # write that fails leaves its own edit and every later one to the human, so its line
    # lists them all, with the values to write.
    marked = pub.get("merge_eligible") is True
    by_hand = [f"in {record_name}, set `{remark_round.PUSHED}[\"{key}\"]` to \"{sha}\" and "
               f"`{remark_round.PATCHES}[\"{key}\"]` to \"{hashes[key]}\"",
               f"in publish.json, append \"{sha}\" to `round_commits`"]
    if marked:
        by_hand.append(f"in publish.json, set `{merged.MARKED_PATCH}` to "
                       f"\"{hashlib.sha256(snap).hexdigest()}\" (the sha256 of the patch.diff "
                       "pushed), so the PR stays marked for it")

    def unrecorded(name: str, exc: OSError, todo: list[str]) -> int:
        print(f"publish: {d.name} — round commit {sha} is pushed to {branch} ({pr_url}), but "
              f"writing {name} failed ({exc}). The commit is already on the PR: do NOT re-run "
              f"`{retry}`. Record it by hand: {'; '.join(todo)}.", file=sys.stderr)
        return 1

    rec[remark_round.PUSHED] = {**history, key: sha}
    rec[remark_round.PATCHES] = hashes
    try:
        remark_round._write(d / record_name, rec)
    except OSError as exc:
        return unrecorded(record_name, exc, by_hand)
    pub["round_commits"] = [*commits, sha]
    if marked:
        # The marker stays tied to the patch the PR now holds the commit of (#839).
        pub[merged.MARKED_PATCH] = hashlib.sha256(snap).hexdigest()
    try:
        leaves._replace_record(d / "publish.json", json.dumps(pub, indent=2) + "\n")
    except OSError as exc:
        return unrecorded("publish.json", exc, by_hand[1:])
    record_mod.after_publish(cfg)
    print(f"publish: {d.name} — {remark_round.line(d)}.")
    return 0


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


# ----------------------------------------------------------------------------
def _resolve_target(d: Path) -> tuple[str, str, str]:
    """``(repo_spec, base_branch, slug)`` from the brief, e.g.
    ``("example-org/example-repo", "main", "fix-the-thing")``.

    The target field is commonly written with markdown backticks and/or trailing prose
    after the branch; ``brief.repo_target`` isolates the ref on each side of ``@`` so that
    style doesn't corrupt the resolved checkout/base (see #25). That parse lives in
    ``brief`` — with the other per-field accessors — rather than here (issue #387): the
    same value has to reach a bundle-scoped gate command as ``$PDCA_BRIEF_BASE``, and a
    second implementation of it is exactly what #235 and #262 were."""
    bp = d / "brief.md"
    repo_spec, base = brief.repo_target(bp)
    slug = brief.field(bp, "slug") or d.name.removeprefix("issue_")
    return repo_spec, base, _slugify(slug)


def _slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.strip().lower()).strip("-")


def _branch_name(cfg: Config, d: Path, slug: str) -> str:
    """The PR branch, from ``cfg.fix_branch_pattern`` / ``feature_branch_pattern``.
    The feature pattern is used when the brief's Kind / disposition marks a feature;
    both are ``.format(id=, slug=)`` strings from ``pdca.toml`` ``[publisher]``."""
    issue_id = d.name.removeprefix("issue_")
    kind = brief.field(d / "brief.md", "kind", "disposition hint").lower()
    is_feature = any(k in kind for k in ("enhanc", "feature", "new-feature", "proposal"))
    pattern = cfg.feature_branch_pattern if is_feature else cfg.fix_branch_pattern
    return pattern.format(id=issue_id, slug=slug)


def _checkout_path(cfg: Config, repo_spec: str) -> Path:
    """Local checkout for an upstream ``repo_spec``. A configured ``[publisher.checkouts]``
    entry wins (relative paths resolve against the project root); otherwise the sibling
    convention ``<root>/../<last-segment>`` (e.g. 'org/foo' → ../foo)."""
    mapped = cfg.repo_checkouts.get(repo_spec)
    if mapped:
        p = Path(mapped)
        return (p if p.is_absolute() else cfg.root / p).resolve()
    return (cfg.root.parent / repo_spec.split("/")[-1]).resolve()


def _publish_record(d: Path) -> dict | None:
    """The bundle's ``publish.json`` (the recorded PR/branch), or None if absent/unreadable."""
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


def _read_stack_base(d: Path) -> str:
    """The recorded integration branch for a wave>0 bundle, or "" (absent ⇒ build off base)."""
    p = d / STACK_BASE_FILE
    return p.read_text(encoding="utf-8").strip() if p.exists() else ""


def read_stack_base(d: Path) -> str:
    """Public accessor for the run-scoped integration branch a wave>0 bundle stacks on, or
    "" when the bundle builds off its own target base (wave 0, or a non-wave run).

    The wave driver stamps this per bundle (:func:`write_stack_base`) before Check, so a
    gate that must verify a dependent against the folded base — not the brief's origin base —
    can read it (issue #273). Lazily imported by ``gates`` to avoid the
    ``gates → publish → leaves → gates`` import cycle."""
    return _read_stack_base(d)


def read_stack_base_tip(d: Path) -> str:
    """The line commit recorded with the bundle's stack base (:func:`write_stack_base`), or
    "" — none recorded (a dry-run, or a marker older than #593), or no ``stack-base`` at all
    (a tip file without one is ignored). Publish cuts a wave>0 PR branch from it (#593)."""
    tip = d / STACK_BASE_TIP_FILE
    if not (d / STACK_BASE_FILE).exists() or not tip.exists():
        return ""
    return tip.read_text(encoding="utf-8").strip()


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
    neither applies (or the legacy prereq hasn't published yet)."""
    return _read_stack_base(d) or _stacks_on_branch(cfg, d)


def _stacks_on_branch(cfg: Config, d: Path) -> str | None:
    """A legacy ``Stacks on:`` (#123) parent's published branch, or None."""
    parents = brief.stacks_on(d / "brief.md")
    if not parents:
        return None
    rec = _publish_record(cfg.bundle(parents[0]))
    return rec.get("branch") if rec else None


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
    if producer:
        return (f"publish: {d.name} would open its PR against `{pr_base}` — its own target "
                f"base `{base}`, but that base is the branch {producer} produced in this "
                f"batch, not a shared base. {fix}")
    return ""


def _batch_branch_producer(cfg: Config, d: Path, repo_spec: str, branch: str) -> str:
    """The name of another bundle in this batch whose published branch is ``branch``
    (in the same repo), or "". Reads the siblings' ``publish.json`` records — no network."""
    for sub in sorted(cfg.bundle_root.glob("issue_*")):
        if sub.resolve() == d.resolve():
            continue
        rec = _publish_record(sub)
        # A record written before the `repo` field existed (or by a stub) is assumed to be
        # this repo's — fail-closed: the refusal is recoverable, a silent wrong merge is not.
        if rec and rec.get("branch") == branch and rec.get("repo", repo_spec) == repo_spec:
            return sub.name
    return ""


def _others_build_on(cfg: Config, d: Path) -> bool:
    """In stack mode (``[driver].wave_mode``), whether another bundle under the results root
    names ``d`` as a prerequisite, in ``Depends on``, ``Depends on (merged)`` or ``Stacks on``
    (:func:`waves.declared_deps`, #626). Merge mode picks its own merge method, so never there.
    Reads the briefs, no network; one that cannot be read names nothing, as this only decides
    whether to warn."""
    if cfg.wave_mode != "stack":
        return False
    iid = d.name.removeprefix("issue_")
    for bp in sorted(cfg.bundle_root.glob("issue_*/brief.md")):
        if bp.parent.name == d.name:
            continue
        try:
            if iid in waves.declared_deps(bp):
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


def _t4_passes(cfg: Config, d: Path, *, pending_id: bool = False) -> bool:
    """Run every configured T4-tier gate over the bundle. No T4 gate → nothing to
    enforce (True). Keeps publish decoupled from any one project's checker.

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
        cmd, cmd_error = gates._delegated_cmd(chk, cfg.gates_runner)
        label = f"{chk.get('id', '')}: {chk.get('label', '')}".strip(": ")
        if cmd_error:
            print(f"publish: T4 gate '{label}' is misconfigured — {cmd_error}",
                  file=sys.stderr)
            return False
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
    step."""
    return [git("checkout", "-B", branch, base_commit) if c[3:5] == ["checkout", "-B"]
            else c for c in steps]


def _host_ci_passes(cfg: Config, d: Path, repo: Path, fetch_remote: str,
                    base_ref: str, *, patch: Path | None = None,
                    expect_tree: str | None = None) -> tuple[bool, str]:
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
    tree, by construction. ``patch`` is the patch that tree is made of, the bundle's
    ``patch.diff`` by default; a remark round's publish passes the copy it read once and
    commits (``_publish_round``), so a ``patch.diff`` edited after that read and put back
    before the commit cannot have been what CI certified (#922). It passes ``expect_tree``
    too, the tree its commit must have: the materialized files are checked against it before
    any command runs, so a post-checkout hook that edits one is refused, not certified.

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
    this closes."""
    if not cfg.host_ci_checks:
        return True, ""
    record = d / HOST_CI_JSON

    def _refuse(reason: str, rows: list[dict], base: str = "") -> tuple[bool, str]:
        record.write_text(json.dumps({"overall": "fail", "reason": reason,
                                      "base": base, "rows": rows},
                                     indent=2) + "\n", encoding="utf-8")
        print(f"publish: host CI gate — {reason} — nothing was pushed, no PR was "
              f"opened; see {d.name}/{HOST_CI_JSON}.", file=sys.stderr)
        return False, ""

    sha, err = _pinned_base(repo, fetch_remote, base_ref)
    if not sha:
        return _refuse(f"cannot pin the base commit the push would build on — {err}", [])
    # Only a remark round names a patch and a tree; every other path's call is the one it was.
    named = {k: v for k, v in (("patch", patch), ("expect_tree", expect_tree))
             if v is not None}
    try:
        wt = worktree.for_publish(d, repo, sha, **named)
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
        for r in failed:
            print(f"publish: host CI '{r['rule_id']}' did NOT pass against the pinned "
                  f"base + patch.diff ({r['result']}) — command: {r['oracle']}\n"
                  f"    {r['path_line']}", file=sys.stderr)
        return _refuse(f"{len(failed)} host CI command(s) did not pass against the "
                       f"tree the push would publish (base {sha[:12]} + patch.diff) — "
                       "fix the tree (or the command) and retry", rows, base=sha)
    record.unlink(missing_ok=True)
    return True, sha


def _check_repo(repo: Path, repo_spec: str, required_remotes=("upstream", "origin")) -> int:
    """The local checkout must exist and have the remotes this publish path needs.

    A dirty tree is NOT a failure (issue #83): Do/Check edit the target in place, so the
    tree is normally dirty at publish time — :func:`_stash_worktree` cleans it for the
    checkout and :func:`_restore_worktree` puts it back. ``required_remotes`` is the set
    this path actually uses (base + push), so own-repo (no ``upstream``) is accepted.
    """
    hint = (f"create/clone the checkout for '{repo_spec}' at {repo} "
            "(or set [publisher.checkouts] in pdca.toml if it lives elsewhere)")
    if not (repo / ".git").exists():
        print(f"publish: checkout not found: {repo} — {hint}", file=sys.stderr)
        return 1
    remotes = subprocess.run(["git", "-C", str(repo), "remote"],
                             capture_output=True, text=True).stdout.split()
    for r in required_remotes:
        if r not in remotes:
            print(f"publish: {repo} has no '{r}' remote — {hint}", file=sys.stderr)
            return 1
    return 0


def _current_ref(repo: Path) -> str:
    """The checkout's current branch (or commit SHA if detached) — to return to after publish."""
    r = subprocess.run(["git", "-C", str(repo), "symbolic-ref", "--quiet", "--short", "HEAD"],
                       capture_output=True, text=True)
    ref = r.stdout.strip()
    if ref:
        return ref
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()


def _stash_worktree(repo: Path) -> bool:
    """Stash the target's dirty tree (incl. untracked) so ``checkout -B`` + ``apply`` run on
    a clean base; return True iff something was stashed (the caller restores it). Publish
    re-applies the fix from ``patch.diff``, so the working-tree edits are not needed here."""
    dirty = bool(subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                                capture_output=True, text=True).stdout.strip())
    if dirty:
        subprocess.run(["git", "-C", str(repo), "stash", "push", "--include-untracked",
                        "-m", "pdca-publish"], capture_output=True, text=True)
    return dirty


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
    m = _BY_RE.search(summary.read_text(encoding="utf-8"))
    return m.group(1).strip() if m else ""


# GitHub's auto-close parser fires only on a BARE `#<id>` right after a closing keyword
# (`Fixes #123`); a Markdown link (`Fixes [#123](url)`) is NOT recognised, so the issue
# silently stays open on merge (#233). So the closing trailer must stay bare — and the
# clickable tracker reference lives on a SEPARATE (non-closing) line.
_CLOSING_VERB_RE = re.compile(r"(?i)^\s*(fix(e[sd])?|close[sd]?|resolve[sd]?)\b")
_SUMMARY_RE = re.compile(r"(?i)^\s*#+\s*summary\b")


def _normalize_tracker_refs(cfg: Config, d: Path, issue_id: str) -> None:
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

    Idempotent; a no-op for a non-numeric (slug / ``--no-issue``) id or a missing body.
    """
    if not issue_id.isdigit():
        return
    body_path = d / PR_BODY
    if not body_path.is_file():
        return
    linked = re.compile(r"\[#" + re.escape(issue_id) + r"\]\([^)]*\)")   # `[#123](…)`
    bare = re.compile(r"(?<!\[)#" + re.escape(issue_id) + r"\b")         # bare `#123`
    lines = body_path.read_text(encoding="utf-8").splitlines(keepends=True)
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
        body_path.write_text("".join(lines), encoding="utf-8")
