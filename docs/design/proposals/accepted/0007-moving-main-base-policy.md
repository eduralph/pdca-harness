---
created: 05.12.2026 12:00
type: proposal
status: accepted
accepted: 05.12.2026
author: Eduard Ralph
tracking-issue: https://github.com/eduralph/pdca-harness/issues/1049
tags:
  - proposal
  - orchestration
  - publish
---
# Proposal: Base policy for a moving `main`: pin per bundle, catch up at publish and fold

> Enhancement proposals (KEP/RFC-style) are how larger changes and milestone plans are
> proposed. Move this file from `draft/` to `accepted/` when accepted; an accepted proposal
> is never edited — a later proposal supersedes it, recorded in `../proposals/README.md`.
> If a decision is foundational rather than a change, it may instead warrant an ADR.

## Motivation

A flow run takes hours. While it runs, other people merge into the target's `main`:
Dependabot bumps, workflow pins, a human's own PR. The harness has no rule for this. **No
step of a run records which commit of `main` it used.** Each step reads the ref name
`<base_remote>/<base>` again and gets whatever that name points to at that moment.

What the user sees when `main` moves mid-run:

- **A spurious red at Check.** Check rebuilds base + `patch.diff` in a lane worktree. A
  fetch by another lane can move the shared remote-tracking ref between Do and Check. If
  the new commit touches a file the patch edits, the patch no longer applies and the gate
  fails closed, though the fix itself is fine.
- **A verdict about the wrong base.** Verify gets the base as a ref name
  (`PDCA_VERIFY_BASE`, `PDCA_BRIEF_BASE`). A target's `run-verify.sh` that resets to that
  name runs red→green on a `main` the build never saw.
- **No PR at all.** Publish runs `checkout -B <branch> <base>` and then `git apply`. If
  `main` changed a file the patch edits, the apply fails and nothing is pushed: a bundle
  with a green Check gets no PR.
- **A conflict blamed on the wrong owner.** A stack-mode line never follows `main`, but a
  wave branch cut from a newer `main` brings `main`'s new commits onto the line. A
  `Cargo.lock` bump that overlaps a line bundle is reported as an "undeclared cross-wave
  overlap" between bundles, and the run stops or the bundle is held. On getwyrd/wyrd the
  issue_1011 line was 13 commits behind `main` when six Dependabot PRs merged.

This was handled one cycle at a time: #626 (squash/rebase merges), #655 (hold when the
line lacks a merged prerequisite), #765 (per-bundle bases take mid-run `main` commits),
#893/#894 (refresh a continued line), #756/#757 (blame and advice under a moved base).
Each fix was right where it was found, but none stated a rule, so the next case needed a
new one. Proposal 0004 (`draft/0004-act-architecture-review.md`) uses this cluster as its
example. The shared cause was filed as #946–#949. This proposal makes the rule explicit
so those four issues, #765 and later cases are built against one policy.

## Design

The rule, in one line: **build, check and verify on a pinned commit; meet the current
`main` only at the edges where work leaves the bundle (publish, fold), and meet it with a
merge that never stops the run.**

### 1. Pin the base per bundle (#946)

When Do starts a bundle, it fetches once, resolves `<base_remote>/<base>` to a commit and
records it in the bundle as `base_sha` (next to the other bundle records, and shown in
`SUMMARY.md`). From then on:

- Do builds on `base_sha` (`worktree.ensure`, `template/src/pdca_harness/worktree.py:375`).
- Check's `rebuild_for_gate` (`worktree.py:245`) resets to `base_sha`, not the ref name.
  Its docstring already promises "the base ref must stay the one Do built against"; the
  pin makes it true.
- Verify exports `base_sha` in `PDCA_BASE` / `PDCA_VERIFY_BASE` / `PDCA_BRIEF_BASE`
  (`gates.py:535-572`): a commit, not a name.
- An iterate (`--iterate-do`) takes a fresh pin. Each build round records its own
  `base_sha`, archived with the round.

The pin is **per bundle**, not per run. Two bundles of one run may build on different
commits of `main`. Each is consistent with itself, and none waits for a run-wide snapshot.

### 2. Catch up at publish (#947)

Publish creates the branch from `base_sha` and applies `patch.diff` there, where the
patch is known to fit (`publish.py:298-301` today uses the fresh base). Then it merges the
current `<base_remote>/<base>` into the branch:

- **Clean merge:** push it. The PR is up to date with `main`.
- **Real conflict:** abort the merge and push the branch on `base_sha`. Say once, in
  stderr and in the PR body, that the PR is behind `main` and needs "Update branch" or a
  rebuild. The PR is never dropped.

`_pinned_base` (`publish.py:1042`), today the only pinned commit in the harness and used
only for host CI, reads the published result as before.

### 3. Catch up at the fold (#948)

Before each in-run wave fold, if `<base_remote>/<base>` is not an ancestor of the line,
merge it into the line as **one append-only merge commit**. This uses the same mechanism
#893 uses for a continued line: `_take_in_base` (`integrate.py:2099`), the
`_undone_paths` judgement (`:2266`) and `_reset_line` (`:2332`).

- **Clean:** keep the merge, then fold the wave as today.
- **Conflict:** drop the catch-up with one warning naming the paths and the line bundles
  whose changes conflict with `main` there, and fold onto the line as it was. The run
  does not stop. The bundles named are recorded for the run, for #756 and #757 to use.

Then, when `[driver].regate_between_waves` is on (off by default), the existing re-gate runs
on the result. A conflict that only `main`
brings in is reported as `main`'s, not as an overlap between two bundles.

### 4. A run's PR merged mid-run counts as done (#949)

When a bundle's branch is gone because its PR merged into `main` with a merge commit, and
the merged head is in the base, the bundle counts as satisfied. `_gone_branch`
(`integrate.py:1799`) stops merging all of `main` and stopping on conflicts from unrelated
commits. Bringing the rest of `main` in follows rule 3. Squash and rebase merges stay out
of scope (#626: stack mode requires merge commits).

### 5. Per-bundle bases (#765)

`build_bundle_base` (`integrate.py:1139`) starts a dependent's own base from that bundle's
`base_sha` instead of a freshly fetched base. #765's question is settled as "per bundle".
The `flow.py` comment that says the line does not follow the base (`flow.py:1216`) is
rewritten to state rules 3 and 4.

### 6. Unchanged

- **Merge mode** already catches up correctly (`gh pr update-branch`, then
  `gh pr merge --match-head-commit`; `merge.py:799 _merge_one`). The gap when
  `merge_requires = "required"` stays a documented limit: branch protection's "require
  up to date" closes it.
- **No rebase anywhere.** The line and PR branches stay append-only (#591).
- The #655 holds (`flow.py:1104 _runnable`, `_line_lacks_merge` `:1655`,
  `_base_lacks_merge` `:1622`) stay. They decide whether a *prerequisite* is present, which
  pinning does not change.
- **`Onto branch` publishes** (`_publish_stacked`, `publish.py`, #54) keep their
  `git apply --check` against the freshly fetched PR branch, and keep failing loudly
  when that branch moved. The base there is someone's PR branch, not `main`. Merging its
  new tip in would mix unreviewed PR commits into what was tested. This is a decided
  exception to rule 2.
- **`pdca drift`** (`drift.py:73`) stays a manual command. `flow` does not call it:
  publish's catch-up and its "behind main" note already cover what it would report.

### 7. Turning catch-up off: `[driver].catch_up_base`

Some targets do not allow merge commits on PR branches (for example, branch protection
that requires linear history). For them, a new `[driver].catch_up_base` setting
(default `true`) turns off the catch-up merges of rules 2 and 3, leaving the pin only:

- Publish opens the PR on `base_sha` with the "behind main" note whenever `main` has
  moved.
- The fold skips the catch-up merge and folds onto the line as it is. A conflict that
  only `main` brings in is then reported as today.

Pinning (rule 1) and rule 4 do not depend on the setting.

### Today vs proposed

| Step | Today | Proposed |
|---|---|---|
| Do | resets to the ref name; nothing recorded | records and builds on `base_sha` |
| Check | re-reads the ref name; a fetch from another lane can move it | rebuilds on `base_sha` |
| Verify | `PDCA_*_BASE` = ref name | `PDCA_*_BASE` = `base_sha` |
| Publish | fresh base + `git apply`; fails if `main` moved under the patch | apply on `base_sha`, merge current base; on conflict publish behind with a note |
| Fold (stack) | line never follows `main`; `main`-only conflicts blamed on bundles, run stops | one append-only catch-up merge per fold; on conflict warn and go on |
| Merged mid-run | merges all of `main`, may stop on unrelated conflicts | counts as done; rest of `main` per fold rule |
| Per-bundle base | fresh `main` per dependent | that bundle's `base_sha` |
| Merge mode | `update-branch` + `--match-head-commit` | unchanged |

## Alternatives considered

- **Pin once per run.** One `main` commit for every bundle and the line. All bundles share
  one base, which is simple to reason about. But long runs fall further behind, every PR
  needs a manual "Update branch", and an iterate hours later still builds on an old `main`.
  Rejected: it just moves the problem to merge time.
- **Pin only, no automatic catch-up.** Do #946 alone: each bundle is consistent, and
  publish and fold keep refusing with a better message. Rejected: the failed publish and
  the spurious fold stop, the two costliest symptoms, would remain.
- **Rebase onto the current `main` at publish/fold.** Gives a linear history, but rewrites
  pushed commits, breaks the append-only line (#591) and invalidates the commits stacked
  dependents carry. Rejected.
- **Wire `drift` into the flow** (`drift.py:73 check_bundle`, `needs-rebase`). That only
  detects the problem, and once publish catches up there is little left for it to
  report. Rejected (see §6).
- **Detect merge-commit restrictions automatically** (read the repository's merge
  settings or branch protection, as #626 does for squash) instead of a setting. That
  needs no configuration, but needs more code and host-specific reads. Rejected in favour
  of the explicit `catch_up_base` setting (§7).

## Graduation criteria

- #946–#949 and #765 each land with the test their issue names.
- One real-git scenario, through `flow`, where `main` gains a commit touching a path in a
  bundle's patch **between Do and Check**, **between Check and publish** and **between two
  folds**:
  - Check stays green and attests `base_sha`;
  - publish opens a PR, up to date when the merge is clean, behind with a note when not;
  - the fold does not stop, and no bundle is blamed for `main`'s commit.
- `SUMMARY.md` shows the `base_sha` each build round used.
- With `[driver].catch_up_base = false`, the same scenario publishes on `base_sha` with
  the note and folds without a catch-up merge.
- #1048 rewrites the documented limits in `docs/07-crosscutting.md` and the `flow.py`
  comment to state the rule.

## Security impact

No new untrusted input. `base_sha` is resolved from the target's own remote, the same
source the ref name comes from today. Catch-up merges bring in only commits already on the
target's base branch, which publish and fold take in today as well. The catch-up merge
commit is made by the driver and signed off (`--signoff`), as fold merges already are
(`integrate.py:2367`).

## Backward compatibility

- Bundles recorded before this change have no `base_sha`. Check and publish fall back to
  the ref name for them with one stderr note, which is today's behaviour.
- The bundle record gets one new field. Nothing is removed.
- Stack-mode lines get extra merge commits from `main`. PR diffs on GitHub are unaffected,
  since the merge-base moves along with them.
- One new, optional `pdca.toml` key, `[driver].catch_up_base` (default `true`).
  Existing configurations get the catch-up without any change.

## Open questions

Decided 2026-12-05 (Eduard Ralph):

- **Drift in `flow`:** no. `pdca drift` stays manual (§6).
- **`apply --check` on `Onto branch` publishes:** keeps failing loudly. A decided
  exception to rule 2 (§6).
- **Turning catch-up off:** a `[driver].catch_up_base` setting, default `true` (§7).

Follow-ups this proposal does not settle:

- None of the rules in the Design section removes #756 or #757 (0.67.0). Both arise when a
  bundle on the line no longer merges onto the moved `main`. That is exactly the case
  where rule 3 drops the catch-up, so the line stays on the old `main` and the held
  bundle is still blamed (#756), or advised onto a base that cannot be built (#757).
  Rule 3's dropped catch-up is, however, the first point where the run knows *which*
  line bundles no longer fit `main`. #948 should record them (not only the paths) in
  its warning, and #756 and #757 build on that result: they depend on #948.

Decided at acceptance (05.12.2026):

- **ADR:** yes. The rule that "the base" is a pinned commit per bundle, met with the
  current `main` only at publish and fold, is recorded as ADR-0023 (Proposed).
