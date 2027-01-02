---
created: 15.10.2026
type: architecture
status: living
tags:
  - architecture
---
# 8. Cross-cutting concepts

> Living document. The ideas the rest of the design is built on, as of `main` @ `ff0cedb`.
> Terms are also in the glossary ([§12](10-quality-risks-glossary.md#12-glossary)). The
> walkthrough's [`docs/07-crosscutting.md`](../../07-crosscutting.md) covers size, iteration
> and parallel execution in operating detail. Open questions are marked **[OPEN]** inline.

## 8.1 The bundle

One contribution is one directory, `results/issue_<id>/`. Its artifacts — `brief.md`,
`patch.diff`, `build-notes.md`, `check-gates.json`, `check-review.md`, `SUMMARY.md`,
`publish.json` and the iteration archives — are the whole state (ADR-0003).

Every bundle file has exactly one owner: Plan, Do, the driver, Check or sign-off
(`state.EVIDENCE_OWNERS`, `state.py:257`). A file counts as evidence only if its owner wrote
it. The driver enforces that around the four processes that can write a bundle and are not the
driver: the builder, a sizer pass, the gate rows, and the sign-off session for §9. Each has a
record on disk while its comparison is owed, and a bundle that changed meanwhile is held for every
command (ADR-0026, #1294 to #1297).

A process can also write after the last of these comparisons. So the driver keeps a digest of each
file that decides the state, as it wrote it or took it in: `patch.diff`, `close-disposition`,
`check-gates.json` and, once it has an outcome, §9 of `SUMMARY.md` (`evidence.py`, ADR-0027,
#1289). They lie beside the record. A file that differs holds the bundle in the same way. Every
writer of these files goes through `evidence.write`, `writing` or `accept`, and every reader of a
bundle's state asks through `unfinished.found`.

**Known limit, a risk to accept or close:** gate rows run as the driver's own user, so a row that
knows where the record and the digests lie can rewrite or remove them, and then plant an accept
that is believed. Only confined gate rows would close that (R11).

**[OPEN]** a late write to a file that decides no state (a review, `publish.json`, `stack-base`); a
write into another bundle than the one the process was started for, where that one has no digests
(#1331), unless an unconfined builder made it and the Do lived to see it (#1038); and who approved
a §6 tick or a decision that a session wrote (#1332).

## 8.2 Beats and leaves

There are exactly four beats: Plan, Do, Check, Act. Review, sign-off and publish are *steps*
of Check, not beats. A **leaf** is a point inside a beat where a model runs. A beat can hold
several leaves, and a leaf fills an artifact; it never decides what happens next.

| Leaf | Beat, step | Runs | Fills | Configured in |
|---|---|---|---|---|
| planner | Plan | interactive | `brief.md` | `[leaves.planner]` |
| plan advisory (optional pool) | Plan, after the brief | headless | `plan-advisory-<id>.md` | `[[leaves.plan_advisory]]` |
| splitter (optional) | Plan, through `pdca split` | interactive | `split-proposal.md` | `[leaves.splitter]` |
| sizer (optional, a stub by default) | Before Do's builder, called by the pre-dispatch size guard | headless | `sizing.json`, and nothing else | `[leaves.sizer]` |
| builder | Do | headless | `patch.diff`, the test, `build-notes.md`, in its output directory | `[leaves.builder]`, variants, escalation ladder |
| reviewer | Check, review | headless | `check-review.md` | `[leaves.reviewer]` |
| advisory (optional pool) | Check, review | headless | `check-advisory-<id>.md` | `[[leaves.advisory]]` |
| sign-off | Check, sign-off | interactive | the human's decision token; the driver writes §9 | `[leaves.signoff]` |
| publisher | Check, publish | interactive | `commit-msg.txt`, `pr-description.md`; the driver pushes and opens the PR | `[leaves.publisher]` |
| act | Act | interactive | proposed process deltas | `[leaves.act]` |

The six standard leaves are planner, builder, reviewer, sign-off, publisher and act;
"the six leaves" elsewhere means these. Act runs across cycles, at `act_cadence`, not once
per cycle. Each is set to `mode = stub | command`. Stub mode
runs the whole machine without a model, which is how the offline suite and `flow --rehearse`
work. Interactive leaves hand the terminal to a person; headless leaves run unattended.

## 8.3 Evidence and gates

`[[gates.checks]]` rows run in a reconstructed worktree. Exit 0 passes; exit 77, or exit 0
with a line that starts `PDCA-UNVERIFIABLE:`, is unverifiable; any other exit fails, whatever
the output says. Only gating rows block; the
per-fix red→green C4 row gates by default (ADR-0006). A gating row that timed out or declared
itself unverifiable rolls the result up to `unverifiable`, never to `pass` (#1060); a gating
failure takes precedence over it. A gate whose command cannot start (a missing tool, a launch
error) fails; it is unverifiable only if the gate says so. Only what the driver captured from
a run's commands is evidence: it writes `check-gates.json` and the gate logs itself once the
rows are done, and a run during which a row planted, changed or removed a bundle entry a
beat owns records nothing and is refused (#909). The Check rubric is an
11-row matrix, the 5/5/1 (`gates._FIVE_FIVE_ONE`): C1–C5 correctness, T1–T5 conformance and V,
fitness to purpose. Each row is an input, a gate or a judgment, and that kind fixes which
leaf may touch it:

| Rows | Kind | Supplied by | Decided by | Advised on by |
|---|---|---|---|---|
| C1 Spec | input | planner | — | plan advisory, reviewer |
| C3 Change | input | builder | — | reviewer, advisory |
| C2 Reproduction, C4 Verification | gate | builder (the test) | the gate runner | reviewer, advisory |
| T1 Structure, T2 Shape, T3 Runtime | gate | the project's gate rows | the gate runner | reviewer |
| T4 Contribution | gate | publisher, after sign-off | the contribution check, at publish | reviewer |
| C5 Causal adequacy, T5 Judgment | judgment | — | the human at sign-off | reviewer, advisory |
| V Validation | judgment | — | the human at sign-off | reviewer, always `NEEDS-HUMAN` |

No leaf is in the deciding column. The sign-off leaf records the human's decision and the
driver writes §9; the sizer, the splitter and act hold no row. The reviewer writes a verdict
for all eleven rows, and a `NEEDS-HUMAN` one becomes a §6 item ([§8.4](#84-the-sign-off-and-c6)).
The spec has the full account:
[the 5/5/1 by leaf](../../../template/PCDA/quality-cycle/04-validation-tooling.md#the-551-by-leaf).

Prior art (was this fixed, tried or rejected before?) is settled at Plan, the one beat that has
the target's history and the tracker login. The planner records the search in the brief; the
reviewer compares that record with the patch and does not search again. It is never build work:
the driver keeps such a finding for the human on whichever row it is raised (#575).

## 8.4 The sign-off and C6

§6 NEEDS-HUMAN lists what only a person can clear; §9 records the decision. `accept` is refused
while any §6 row is open (ADR-0004). A plan-advisory finding the human ticked stays cleared
across an iterate-do, and a sign-off reason is kept on one line so pasted text cannot pass
for a §6 list (#603, #604). A gate row an auto-iterate round deferred is not listed while that
gate passes cleanly; it stays in `deferred-findings.json` (#1253).
**[OPEN]** roughly 30% of §6 rows are items no leaf can ever
clear (risk R2); the evidence contract in step 1 addresses it (#712).

## 8.5 Decorrelation

The reviewer and advisory leaves run on a different vendor than the builder that actually ran,
without `build-notes.md`, against a disposable copy of base + patch (ADR-0005). Under the
`vendor-complement` advisory selection, a bundle with no different-vendor advisory is still
reviewed, and a §6 note says the review was not independent. `pdca doctor` fails while the
reviewer and the builder share a family, unless `[leaves.reviewer] same_family_reason` records
why, and a Check whose reviewer was not on another family than the builder that actually ran,
or cannot be shown to be, leaves a §6 row saying so (#710).

## 8.6 STOP discipline

No leaf marks a PR ready, merges it or approves it; those are the human's. The rule binds
every leaf. Two safeguards back it for the builder and the publisher: the `builder_guard`
PreToolUse hook for a claude one, a `gh` shim on `PATH` for any other. Both hold `gh` (by any
path, in any case, `gh.exe` too) to the hook's one allow-list (#898) and block every other
`gh` call:

- reads, with any literal flags: `gh pr view|list|checks|diff|status`,
  `gh issue view|list|status`, `gh repo view`, `gh run view|list|watch`, `gh search`,
  `gh release view|list`, `gh label list`, `gh help`, `gh api` with GET and no field, `--input`
  or `--verbose` flag, and `gh auth status` without its token flags;
- `gh pr comment` and `gh issue comment`, with `--body`, `--body-file` and `--repo` only;
- `gh pr create --draft`, with the flags `gh help pr create` shows except `--web`, `--editor`,
  `--recover` and `--help`.

An expansion is allowed only in the `--title` or `--body` value of the last two, when the whole
value is one double-quoted string with no expansion but `$NAME`, `${NAME}`, `$(…)` and
backticks. The hook reads the line through bashwalker (ADR-0024) and judges every command in
it, the code of `sh -c`, `eval` and `trap` included. A line that names `gh` and that it cannot
read is blocked: one over 8 KiB, an unknown option of a wrapper or a shell, code made at run
time, any `alias`. The shim passes the words as `gh` gets them to the hook's `--argv` mode and
runs `gh` only on its allow answer; it is skipped when the hook file or `gh` is not found.
`git` is not judged: keeping a push off a protected branch is the host's job.

The two are a backstop against a confused model, not an authorization boundary. What they do
not see or judge:

- by the hook, `gh` started through `find -exec`, `xargs`, `flock -c`, `env -S`, `source`,
  `mapfile -C`, `complete -C` or `bind -x`, by a shell that reads stdin or a script file, by a
  function or alias of an earlier call, by a script or any other program that runs its
  arguments (`python -c`, `sudo`, `watch`, …), by a command word made at run time on a line
  that does not name `gh`, or through a link to it by another name;
- by the hook, `gh` spelled otherwise (`GH`, or with a backslash or quotes inside it) on a line
  it cannot read, as when a variable hides it, or run with no parser in reach: a line names `gh`
  when it holds the plain lower-case word;
- by the shim, a `gh` run past its `PATH` entry: an absolute path, `command -p gh`,
  `env -i gh`, `PATH=… gh`;
- environment variables that change what an allowed call does: `GH_DEBUG`, `GH_BROWSER`,
  `GH_EDITOR`, `EDITOR`, `GH_PAGER` (#1246);
- what an allowed call sets off: a comment reaches a host that merges on a comment command,
  and `gh api` GET reads whatever the token can;
- a native crash while the launching Python itself imports bashwalker (#1244).

The other way, the hook blocks a harmless `gh` line that bashwalker does not trust: one whose
quoted text has a `[` before a backtick or `$(`, as a Markdown checklist that quotes code does,
one continued with a backslash, one on which `gh` follows `source`, `eval` or `trap`, or one
with arithmetic such as `((i++))`. Run `gh` by itself, on one line, and give such text with
`--body-file`.

The other leaves run under the written rule and the human at the keyboard. Since 0.60 nothing
a claude builder loads can switch the hook off ([§8.10](#810-security)). That holds for an
instance rendered with the guard, the default; one rendered with `ship_merge_guard = false` ships no hook and relies on
the host's own governance. A builder may still push a feature branch and
open a draft PR so CI can exercise its patch. The PR that contributes an accepted bundle is
cut, pushed and opened by the driver; the publisher leaf only drafts its text. Merge mode is
the one path on which the driver itself readies and merges, and it refuses a PR whose head is
on a fork or that it did not open (#658, #806).

## 8.7 Size, iteration and splitting

An a-priori size estimate (and an optional sizer leaf) warns before Do; an empirical size
signal flags oversized patches at Check; the splitter proposes child bundles and `split.accept`
creates them transactionally with lineage. Each iteration archives the previous attempt and
adds a carry-forward block to the brief. **[OPEN]** size controls are advisory; no round has
ever produced a smaller patch than the previous one (risk R6).

## 8.8 Waves, lanes and integration lines

Batches are levelled into waves by declared edges; lanes run bundles in parallel worktrees.
`[driver].wave_mode` has three values, and an unknown one is refused with exit 2 (#842):

| Mode | What a later wave is built on | What the driver does to PRs |
|---|---|---|
| `stack` (default) | A base of the bundle's own, holding only its declared prerequisites; the real base when it declares none; the run's line at a seam | Opens drafts against the real base; merges nothing |
| `merge` | The target base, after the earlier wave merged into it | Readies and merges non-final waves; the final wave stays a draft |
| `none` | The real base; a dependent waits until its prerequisite has merged | Opens one plain draft per fix; an `Onto branch` fix still lands on its existing PR |

The invariants 0.60 settled for stack mode, which step 6 (#715) turns into property tests:

- A PR holds its own work and the work it declares, nothing else from the run (#727). At a
  seam the bundle stays on the run's line, and its PR carries every earlier-wave branch
  there.
- A fold never puts on the line work that would undo other work there, and never keeps the
  commits of a closed or skipped bundle (#623, #673, #672).
- A branch the line took is held to the head it was taken at; a rewrite stops the run (#633,
  #685, #695).
- One bundle's failure holds that bundle and what depends on it, not the run (#674, #738,
  #747).

A brief may also declare `Merges with:` for bundles that must land together. Merge mode
cannot merge such a group as one yet and refuses it; stack mode is unchanged (#412).

**[OPEN]** a base is still a fresh fetch, so a commit that lands on `main` mid-run enters a
dependent's base (#765). ADR-0023 (proposed) pins one base commit per bundle.

## 8.9 Contain and degrade

A failing step of one bundle is contained so the batch continues (`flow._isolate`,
`flow.py:55` at `02a45db`). 0.60 replaced the common silent cases with named holds and a non-zero exit
([§6.2](06-runtime-view.md#62-other-important-paths)). **[OPEN]** the pattern itself remains:
an exception still leaves a bundle behind with only a log line, and outcomes are not typed.
Step 5 replaces it with `Ok / Held / FailedInfra` (#714).

## 8.10 Security

The trust boundary is the accept path: no leaf output, tracker text or gate output may
release a publish on its own (ADR-0004). A leaf is treated as able to leave any file it can
reach in any state, so 0.60 narrowed what each leaf can reach and what the driver believes.

| Leaf | What confines it |
|---|---|
| builder (claude) | Runs in its output directory under a sandbox policy the driver writes and reads back before every launch. Every ambient settings source and MCP server is off. Its sandboxed commands write only to the tree it edits, its lane's git dir and its output directory (#1054). A command the instance lists in `[leaves.sandbox].unsandboxed_commands` is exempt here too, not only in Check. |
| builder (codex) | `--sandbox workspace-write` with cwd in the worktree; it is granted its output directory and the lane's git dirs, never the bundle (#1031). |
| builder (gemini) | The driver holds its sandbox on against a leftover environment variable or `.env`, and reports an `--include-directories` that widens it (#1098, #1099). |
| any builder | The output directory is where a builder is told to write; it is a barrier only where the sandbox withholds the bundle (claude, codex). A gemini builder is granted the bundle, so there the comparison after the build is what refuses a planted file. A builder that runs unconfined says so on every Do, and such a build is refused when another bundle changed under it (#1038); a `pdca flow` run then holds that bundle, and what it scheduled on it, to its end (#1127). Lane git state a builder could have written is never trusted (#1052, #1089). |
| sizer | May leave only `sizing.json`; anything else is removed and the build refused (#918). |
| plan advisory (claude) | Under a smaller seeded policy: sandbox on and fail-closed, the same credential deny, no `[leaves.sandbox]` grant. It is not started when its argv, its keys or the flow's environment could undo that, by the rules a claude Check leaf is held to (#1069). One of another family is seeded nothing, and `pdca doctor` says it is not confined. |
| reviewer, advisory (claude) | Always under the seeded policy: sandbox on and fail-closed, the named credential locations and environment tokens denied to sandboxed commands (#935, #936). A command named in `[leaves.sandbox].unsandboxed_commands` runs outside it; `pdca doctor` flags that. |
| reviewer, advisory (codex) | Codex's own sandbox, under a permission profile the harness puts on the argv: the same credential locations and tokens denied to its commands, no approval asked for. `codex sandbox` must show before each spawn that the profile holds, or the leaf does not run (#981). `[leaves.sandbox].network_access` opens its network; `pdca doctor` flags that. |
| reviewer, advisory (gemini, or another family whose argv the harness has no policy for) | None from the harness, so it is not run until `[leaves.sandbox].posture_reason` records why that is accepted (#982); `pdca doctor` fails its "reviewer sandbox posture" row until then (#917). An accepted one is recorded in the bundle before it is spawned, and §6 says from that record that it ran unconfined. |
| any publisher | The forge and git variables the driver knows of are removed and their config lookups redirected; a copy of the target with no remote (#931, #932). |
| publisher (claude) | Also under a policy the driver writes and reads back for each session, or it is not started (#929): sandbox on and fail-closed, no exemption; every variable off a keep-list withheld from its commands, while the CLI's process keeps them to log in; the named credential locations denied; everything the instance root and the bundle root hold at launch, and the git directory they belong to, denied for writing, but not its two texts and the hand-off state; the operator's own read denies carried over. The instance's tracked settings are loaded beside it, read by an allow-list. `[leaves.publisher].sandbox = false` turns it off, and each publish then says so. **[OPEN]** a file off the named locations can be read; a new name in either root or in the bundle can be made, and a directory above the two texts moved, which can change what publish pushes (#1335) or run later with the operator's environment; unproven on macOS. |
| publisher (codex, gemini, or another family) | Not confined by the harness, and each publish says so: it keeps its model login, other credentials under other names, and the home directory, and it can reach the real checkout by its path. Whatever the family, publish refuses a checkout whose git configuration or hooks changed while a publisher session was open (#933). The driver's other git in that checkout does not check this. |

What a leaf writes into an artifact is bounded by a written rule only: "No private
context", in the instance's `AGENTS.md` and `CLAUDE.md` and in every role prompt
(#1142). A leaf can see more of the operator's machine than any
repository holds, and nothing scans a brief, a review or a PR description for it.

The sign-off session can edit §9, but what it leaves there is never believed: the driver puts
§9 back once the session ends, and only `signoff.record`, after C6, records an outcome
(ADR-0025, #710).

A driver killed outright during the session cannot put §9 back. The record it wrote before the
session then holds the bundle for every later command, if §9 changed (ADR-0026, #1296).

**[OPEN]** known gaps: no interactive leaf but a claude publisher has an OS sandbox (#551);
a gemini, antigravity or custom-family Check leaf an operator accepts runs without harness
confinement, and §6 says so from a bundle file such a leaf could write to as well (#982);
what the digests of a bundle's evidence leave open is in [§8.1](#81-the-bundle).
Proposal 0006 (draft) gives each agent its own least-privilege
identity. A codex Check leaf is not given the read denies the operator wrote into their own
codex or Claude Code configuration (docs 05).
