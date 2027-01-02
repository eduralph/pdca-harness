---
created: 15.10.2026
type: architecture
status: living
tags:
  - architecture
---
# 6. Runtime view

> Living document. How the components work together on the important paths, as of `main` @
> `02a45db` (2026-12-25). Open questions are marked **[OPEN]** inline.

## 6.1 The main path: one bundle

State is derived from files (ADR-0003); the shaded states are where the driver stops for a
person.

```mermaid
stateDiagram-v2
    direction LR
    classDef human fill:#f3e3b5,stroke:#8a6d1d
    [*] --> UNPLANNED
    UNPLANNED --> PLANNED: planner session writes brief.md
    PLANNED --> BUILT: driver copies in patch.diff + test (or close-disposition)
    BUILT --> CHECKED: gates → check-gates.json, reviewer → check-review.md
    CHECKED --> AWAITING_SIGNOFF: assemble SUMMARY.md
    AWAITING_SIGNOFF --> COMPLETE: accept / merged-wider (C6 guard)
    AWAITING_SIGNOFF --> ITERATE_DO: iterate-do (human or auto-iterate)
    AWAITING_SIGNOFF --> ITERATE_PLAN: iterate-plan
    AWAITING_SIGNOFF --> DISCONTINUED: discontinue
    ITERATE_DO --> BUILT: archive iteration, rebuild
    ITERATE_PLAN --> PLANNED: archive iteration, revise brief
    UNPLANNED --> RESOLVED: tracker settled it
    COMPLETE --> [*]: publish draft PR, record
    DISCONTINUED --> [*]
    RESOLVED --> [*]
    class UNPLANNED,AWAITING_SIGNOFF human
```

On accept, the publisher leaf drafts the commit message and PR description and the driver
opens a **draft** PR. Act runs when its cadence is due, over frozen bundles.

`state.state` has one more answer, which is not in the diagram: `HELD`, for a bundle a
`pdca flow` run holds after a refused Do of that run named a bundle as changed (#1127,
`hold.py`). It is not one of the file-derived states. Nothing in the bundle is opened for
it, and none of the transitions above applies while the hold lasts.

## 6.2 Other important paths

**One Do (`leaves.do_build`).** The builder is never trusted with the bundle.

1. The pre-dispatch guards run: the dependency guard, with `[plan].architecture` set the check
   of the brief's `Architecture` field (#1227), and with `size_guard` on the sizer, which may
   leave only `sizing.json` behind (#918).
2. Do does not start while a file only Check or sign-off writes is in the bundle. Files that
   survive an iterate on purpose (`commit-msg.txt`, `pr-description.md`, the driver's
   ledgers) do not hold it; the builder still may not change them. It also
   refuses a brief with no `Repo + branch target`: there is no tree to build in (#1029).
3. The driver lists the bundle, keeps the bytes of every file another beat owns, checks the
   lane's git metadata and creates an output directory in `<instance>.pdca-do/`.
4. The builder runs confined ([§8.10](08-crosscutting-concepts.md#810-security)) and writes
   `patch.diff`, the test and `build-notes.md` into that directory.
5. Once it stops, however it stopped, the driver compares the bundle with its listing. An
   input that changed or went is put back (#920); a planted Check or sign-off file holds
   every later Do; an unconfined build that changed another bundle is refused (#1038), and
   a `pdca flow` run holds that bundle, with what it scheduled on it, to its end (#1127).
6. Only then are Do's files copied in, `patch.diff` last, and the bundle reads `BUILT`.

**One publish.** The publisher leaf works on a copy of the target that has no remote, with
the forge and git logins the driver knows of removed from its environment (#931, #932). A claude
one runs under a sandbox policy the driver writes into its scratch directory, reads back and
hands over with `--settings`; if any of that fails, or something could undo the policy, the
leaf is not started and publish stops with both texts missing (#929). No policy can keep that
leaf from a new file in its bundle, or from moving a directory above its texts, and the driver
does not look for either yet (#1335). The leaf writes
`commit-msg.txt` and `pr-description.md`; the T4 contribution check judges them; the driver
then cuts the branch, pushes it and opens the draft PR. A leaf without that sandbox can still
reach the checkout itself by its path. So the driver reads the git configuration and hooks
there before the session starts, and compares when it ends and again before publish's first
git command in the checkout (`checkout_baseline.py`, #933). If they changed, or it cannot
tell, publish refuses that checkout. A record outside every bundle has later processes refuse
too, until the change is undone or the human deletes the record. Publish also refuses while a
file is staged there that is not in the work tree: restoring its stash would write that file
out.

**A batch (`pdca flow <id> …`).** Unplanned ids share one planner session. The driver levels
the bundles into waves by their `Depends on` / `Conflicts with` edges (`waves.py`), runs each
wave across lanes in per-bundle worktrees, and stops at sign-off cheapest-first. What a later
wave is built on depends on `[driver].wave_mode`:

- **`stack`** (default). Each accepted wave is folded onto the run's integration line
  `pdca-integration/<base>-r<key>` (`integrate.fold`). A later-wave bundle is not built on
  that line. Before each wave the driver works out what the bundle declares, directly or
  through other bundles (`flow._base_plans`, `flow.py:2183`): its `Depends on` and in-batch
  `Depends on (merged)` prerequisites, plus an earlier-wave `Conflicts with` partner. It
  then builds a base holding the fetched target base and exactly those branches
  (`integrate.build_bundle_base`, `integrate.py:1141`), on the branch `<line>-b<id>`. A
  bundle that declares nothing is built on the real base. A bundle that reaches a *seam*
  keeps the line: a prerequisite carried from an earlier run, an `Onto branch` member, a
  legacy `Stacks on` bundle. Every PR opens against the real base. A finished prerequisite
  from an earlier run is carried onto the line before wave 0 (`flow._carry_finished`), and a
  line a re-run continues is first brought up to date with the base (#893).
- **`merge`**. Accepted PRs of a non-final wave are readied and merged in wave order
  (`merge.py`), each only into its bundle's own target base. By default (`merge_requires = "all"`) a PR
  merges only on a complete green check rollup; `"required"` reads no rollup and leaves the
  decision to the host's branch protection. The final wave stays a draft.
- **`none`**. Waves only order the builds. Each accepted fix gets a plain draft PR off the
  real base (an `Onto branch` fix still lands on its existing PR), with no line and nothing
  readied or merged; a dependent is held until its
  prerequisite has merged (#927, #844).

**A held bundle.** One bundle's problem no longer stops the run. A bundle is held, named on
one stderr line with the cause and the way out, and the run continues, when its prerequisite
is not on its line, pushed no branch or moved past its judged head; when its own base cannot
be built; when it clashes with earlier-wave work or with a bundle of its own wave; or when
its accepted patch reached no PR. A same-wave conflict is found at accept, before either PR
is opened (#782); that check runs only for a stack-mode wave that will fold, so not for the
final wave, in merge mode, in a dry run or under a standalone `pdca signoff --accept`. A run
that held a bundle, accepted or not yet built, exits 3; a bundle that failed exits 1, which
wins over 3 (#693, #926).

A second kind of hold outlives the run: a bundle that reads `HELD`, because a beat was left
unfinished in it and its files changed (ADR-0026), or its evidence changed after the driver's last
comparison (ADR-0027, next paragraphs). No command reads its files as evidence, does anything on
the host for it or changes it (#1294, #1297). If the operator named it, the command exits 1, and
`pdca flow` drives none of the ids it was given; if a run only comes across it, that bundle is
named and left out. What depends on it waits, and merge and none mode open no new PR meanwhile,
since a held bundle's `publish.json` cannot show whether it produced their base
(`publish.held_base_refusal`).

**A stopped run.** The run still stops when going on would build on work nobody reviewed: a
fold whose base or bundle branch would undo work on the line (#623, #673), a carried branch
rewritten mid-run (#685, #695), or a broken shared integration worktree. With
`[driver].regate_between_waves`, so it does when the repo-scoped gates, run on the folded line,
fail or reach no verdict (#1060). A re-gate of the line that carries finished prerequisites holds
their dependents instead. In both cases the message names the gates and the commit, and the full
output of the rows that ran is under `process/regate-logs/`, in a directory of its own per re-gate
(#1251). When no row ran a command, or no log could be written, none is kept: the message says
why, and is the only evidence. The logs are kept for a person; the driver never reads them. A
`[gates] runner` that cannot be started stops or holds in the same way, but when no gating row
failed for another reason the message calls it a configuration error (#1293).

**An interrupted run.** Running the same command again resumes every bundle from its files. Around
the builder, a sizer pass, the gate rows and the sign-off session those files are not trusted
until the driver has compared them, and a record beside the bundle says so on disk
(`unfinished.py`, ADR-0026). If the driver died in between, the next command compares them. If
nothing differs, it goes on, and it removes the record right before its own first write to the
bundle (`publish` only once its push is done and its PR is open, merge mode once the PR has
merged). A command that refuses, fails or finds nothing to do leaves the record, as what the dead
run had started may still be writing. If something differs, the bundle reads `HELD` until a human
puts it right or deletes the record. What such a process writes after the last comparison is
caught by digests the driver keeps of the files that decide the state (`evidence.py`, ADR-0027):
the bundle then reads `HELD` too, until a human puts the file right or deletes the digests.
**[OPEN]** a gate row that edits them (§8.1).

Per-bundle claims (`drive_claim.py`) stop two runs on one host driving the same bundle.
**[OPEN]** two hosts are not kept apart yet; ADR-0022 (proposed) puts the claim in the
instance repository.

**Auto-iterate.** When Check finds implementation-level problems only, the driver may record
`iterate-do` itself, up to `max_auto_iters`; findings that need a person are deferred to the
hand-over, never ticked.
