---
created: 05.12.2026 14:00
type: adr
status: Proposed
tags:
  - adr
  - orchestration
  - publish
---
# 0023. The base is a pinned commit per bundle; the current main is met only at publish and fold, by merge

## Context

A flow run takes hours, and the target's base branch (`main`) keeps moving while it runs:
Dependabot bumps, workflow pins, other people's merges. Until now the harness had no rule
for this. Each step named the base by its ref, `<base_remote>/<base>`, and read whatever
commit that ref pointed to at the time. Do, Check, verify and publish could each see a
different `main`.

The symptoms were handled one cycle at a time: squash and rebase merges (#626), holding a
bundle whose line lacks a merged prerequisite (#655), per-bundle bases picking up mid-run
commits (#765), refreshing a continued line (#893, #894), and blame and advice after the
base moved (#756, #757). Each fix was right where it was found. Without a rule the next
case needed a new fix: a spurious red at Check, a publish that pushed nothing, or a fold
that stopped the run and blamed a bundle for a conflict only `main` brought in. Proposal
0004 cites this cluster as its example, and the shared cause was filed as #946–#949.

The forces:

- A check is only worth something if it judged the exact tree that was built. That calls
  for a fixed base.
- A PR is only useful to a reviewer if it applies to `main` as it is now. That calls for
  following the base.
- The integration line and pushed PR branches are append-only (#591). Stacked dependents
  carry their prerequisites' commits, so nothing pushed may be rewritten.
- Some targets don't allow merge commits on PR branches.

Proposal 0007 weighed one pin per run, a pin with no catch-up, and rebasing onto the
current `main`, and chose the rule below.

## Decision

We will treat the base of a bundle as a **commit, pinned once per bundle**, not as a ref
name. We will meet the current `main` only where work leaves the bundle: at publish and
before a wave fold, and only by merge.

- **Pin.** When Do starts a build round, it MUST resolve `<base_remote>/<base>` to a
  commit and record it in the bundle as `base_sha`. Do, Check's rebuild, verify
  (`PDCA_BASE`, `PDCA_VERIFY_BASE`, `PDCA_BRIEF_BASE`) and the publish apply MUST use that
  commit. Each round, including an iterate, takes its own pin. A dependent's own base
  starts from its pinned commit.
- **Catch up at publish.** Publish applies the patch on `base_sha`, then merges the current
  base in. On a conflict it publishes on `base_sha` with one "behind main" note. An
  accepted bundle MUST NOT be left without a PR because `main` moved.
- **Catch up at the fold.** Before each in-run wave fold, the line takes one append-only
  merge of the current base. On a conflict the catch-up is dropped with one warning naming
  the paths and the line bundles that conflict with `main`, and the fold goes on. A
  conflict that only `main` brings in MUST NOT stop the run or be blamed on a bundle.
- **Merged mid-run counts as done.** A run's own PR that is already merged into the base,
  by merge commit, counts as satisfied.
- **No rebase.** Catching up never rewrites a pushed commit.
- **Opt-out.** `[driver].catch_up_base` (default `true`) turns the two catch-up merges off
  for targets that forbid merge commits on PR branches. The pin and the merged-mid-run
  rule still apply.
- **Exceptions.** Publishing onto an existing PR's branch (`Onto branch`) keeps failing
  loudly when that branch moved: its base is someone's PR branch, not `main`. Merge mode
  keeps its own catch-up (`gh pr update-branch`, `--match-head-commit`). `pdca drift`
  stays a manual command.

We reject one pin per run (long runs go stale), a pin with no catch-up (publish still
refuses and folds still stop), and rebasing (it rewrites history that dependents carry).

## Consequences

- Check and verify always attest the tree Do built. A mid-run merge to `main` no longer
  causes a red Check or a failed publish.
- Two bundles of one run can be built on different `main` commits. Each is consistent
  with itself, but a run no longer has a single base it can name.
- PR branches and the integration line get merge commits from `main`. History is less
  linear, and targets that require linear history have to set `catch_up_base = false`
  and live with PRs that open behind `main`.
- When the catch-up merge conflicts, the PR or line stays behind `main`. A human resolves
  it with "Update branch" or a rebuild. The run reports this but doesn't fix it.
- The bundle record gains `base_sha`. Bundles recorded before it have none and fall back
  to the ref name with a note.
- Follow-on work: #946, #947, #948, #949, #765, and the docs in #1048. #756 and #757 still
  apply and build on the line bundles a dropped catch-up names (#948).
- Reversing this later means going back to ref names in every step. The `base_sha`
  records would stay, harmless.
