---
title: "Cycle Automation (orchestration layer)"
categories: []
managed: false
status: active
---

<!-- Vendored snapshot of the canonical PDCA spec. Obsidian [[wikilinks]] converted to relative Markdown links. The authoritative living source is the project wiki; re-vendor when it changes. -->


> One level below [02 - Cycle Artifacts](02-cycle-artifacts.md). How the PDCA cycle runs as a pipeline. Core principle: **automate where the work is mechanical (Do, plus Check's gates and reviewer), instrument where the work is human (Plan, Check's sign-off step, Act), never automate the human work away.** The pipeline runs unattended from the brief to the sign-off queue (where Check stops for the human) and resumes only when the human signs off Check; Act fires later, on a cadence, across batches of completed cycles. Living document.

> **Continuous-flow extension.** Beyond the unattended `pdca run`, the driver can run the whole cycle as one continuous, Claude-driven flow — `pdca flow <id> [--from-csv …] [--no-publish] [--no-act]` (or batch: `pdca flow --from-csv …`, one Plan session → several issues; Act runs by default after COMPLETE, `--no-act` to skip). This lifts the model from **two** leaves to **eight**, *without* moving any control flow into a model: the planner (Plan — interactive, turns the human's documents into `brief.md`), the sign-off and act leaves (interactive) instrument the human steps the principle above keeps human, and the publisher opens the draft PR on accept (Check's closing step); Do (builder) and Check's reviewer stay **headless**; and two more sit inside Plan's own boundary — the sizer (headless, judges a brief's size) and the splitter (interactive, invoked by the planner on itself when a brief is really several slices — see §Plan below). The state transitions, the gates, and the **C6 accept-guard remain deterministic code** — a leaf only fills an artifact. Leaves are configured in `pdca.toml` (`[leaves.*]`: `mode = stub|command`, `interactive`); set `PDCA_LEAVES_MODE=stub` to force the offline placeholders (CI / `make`).

> **Parallel-lanes extension.** Because the bundle is the unit of isolation, several cycles can run **concurrently** for throughput — see [09 - Parallel Lanes](09-parallel-lanes.md). The key discipline: mechanical isolation (a private working tree per lane) makes concurrent *execution* safe, but correctness *across* the parallel results is a separate problem — handled by **lane planning** (group same-area issues into one lane) and the **merge re-gate** (`gates.run_working_tree` over the merged tree + the draft PR), never by isolation alone. Parallelism stays in the unattended Do + Check band; the human touch points remain serial. Two realizations: N separate workspaces (zero machinery), or the **in-driver worker pool** — `[driver].lanes = N` (`PDCA_LANES` / `--lanes N`) fans the Do + Check band across N workers in one workspace, each exposing its lane slot to gates as `$PDCA_LANE`.

> **Maturity legend** — every major mechanism in this doc is tagged: **[built]** = ships in this template and runs today; **[partial]** = ships but needs per-project wiring (cells in [04 - Validation Tooling](04-validation-tooling.md) §Status today have the breakdown); **[project-provided]** = not shipped by the template — each project supplies it because it is tracker- or repo-specific. The driver (`pdca run` / `flow` / `queue` / `gates` / `act index` / `act log`, in `src/pdca_harness/`), the deterministic gate runner, the headless reviewer, the sign-off queue, and the Act-log tooling are all **[built]**. What each project still supplies: the **Plan-draft scaffolding** — a tracker scraper + handoff generator (the per-repo specification's item-9 tooling, **[project-provided]**); the **real gate check rows** (`pdca.toml`; an all-PASS stub fallback ships, **[partial]**); and the **real leaf commands** (the leaves run as offline stubs until a model is wired, **[partial]**).

## What can and cannot be automated

PDCA has four beats; automation is described per beat. Where a beat has internal components that automate at different levels, the Automation column names each.

| Beat | Owner ([01 - The Quality Cycle](01-the-quality-cycle.md)) | Automation | Maturity | Cadence |
|---|---|---|---|---|
| Plan | human | **instrumented** — a project-provided scraper / handoff generator produces brief drafts; the human authors the spec/verdict | scaffolder **[project-provided]** (tracker-specific); human step is the design | per cycle |
| Do | builder | **full** — headless agent (e.g. `claude -p`), builder subagent scope | builder subagent config **[built]** (`.claude/agents/builder.md`); leaf runs as a stub until a model command is wired | per cycle |
| Check | deterministic gates + advisory reviewer + human sign-off | mixed — **gates: full** (deterministic, unattended); **reviewer: full** (headless, advisory); **sign-off: instrumented** (result document + one-command capture, human completes Check) | gates **[built — partial]** (runner ships; fill real check rows per [04 - Validation Tooling](04-validation-tooling.md) §Status today); reviewer config **[built]**; sign-off queue **[built]** | per cycle |
| Act | human | **instrumented** — process-baseline tooling (bundle index, act-log scaffold) | tooling **[built]** (L4: `pdca act index` / `act log`); manual Act fine indefinitely | **cross-cycle**, batched |

**Human touch points vs beats.** Four rows, four beats — but the human appears at three different places, not four. The three **human touch points** in the cycle are *Plan-authoring*, *Check sign-off*, and *Act* — but these are *not* three beats. Plan and Act are two fully-human beats; Check sign-off is the human-instrumented *step inside* the Check beat (Check's gates and reviewer run unattended; sign-off is the human completion). Do is the fourth beat and has no human touch point. The 4-beat structure is preserved; the three human touches are how humans participate across the three beats that contain human work. The pipeline's job is to make each human touch **rare** (only genuine NEEDS-HUMAN items reach sign-off; Act fires once per batch, not once per cycle) and **fast** (everything pre-assembled, the common confirm-and-close is one keystroke).

The crucial cadence split: **Plan and Check (including sign-off) are per-cycle** (one of each per contribution); **Act is per-batch** (one Act review covers many cycles). The driver's state machine only carries the per-cycle work; Act runs as a separate process.

## The orchestrator is a state machine over the per-cycle bundle

> **Maturity: [built].** The driver described in this section ships in `src/pdca_harness/` and runs today (`pdca run` / `flow`). The `state()` / `advance()` loop below is implemented; each issue's bundle advances unattended to AWAITING_SIGNOFF. What a project supplies *upstream* of the driver is the Plan-draft scaffolding — a tracker scraper + handoff generator (**[project-provided]**) — plus the real gate and leaf wiring.

Do not build a monolith. Each issue's **state is its files** in `results/issue_<id>/`, and a driver advances issues idempotently:

```
(no bundle)        →  PLAN   →  brief.md present
                       tracker settles it first (no brief ever authored) → RESOLVED (terminal; issue #302)
brief.md           →  DO     →  patch.diff + test + build-notes.md present
patch.diff         →  CHECK  →  check-gates + check-review + SUMMARY.md present
SUMMARY.md         →  (AWAITING_SIGNOFF)  ← pipeline STOPS here
SUMMARY.md §9 set  →  sign-off applied:
                       accept           → cycle COMPLETE  (frozen bundle)
                       iterate-to-Do    → driver archives every Do+Check artifact into iteration-v<N>/; state ← PLANNED (re-run Do against same brief)
                       iterate-to-Plan  → driver archives the attempt (incl. brief.md) into iteration-v<N>/; state ← UNPLANNED (human authors a new brief.md, then Do re-runs)
                       discontinue      → state ← DISCONTINUED (no transition, no archive; bundle deliberately abandoned and dropped from the active set)
```

**RESOLVED** is a fifth halted state alongside UNPLANNED / AWAITING_SIGNOFF /
COMPLETE / DISCONTINUED (issue #302): a briefless bundle whose tracker item was
closed — duplicate, wontfix, fixed elsewhere — *before* anyone authored a
brief. It is written by `pdca cleanup`'s tracker reconciliation, never
fabricated by Plan, and is distinct from DISCONTINUED (a human abandoning a
bundle that *did* run a cycle) precisely because a RESOLVED bundle never
entered one.

The driver stops the issue at AWAITING_SIGNOFF every time — including on iteration. After sign-off, an accepted bundle is **frozen**: it becomes input for the *next* Act review (a separate, cross-cycle pass — see below).

Properties this buys, cheaply:

- **Resumable.** A crash mid-batch resumes from file state; nothing re-runs that already produced its artifact.
- **No-clobber, with a named exception.** Idempotent `advance` never destroys an artifact it already produced or a verdict already filled. The iterate transitions are a **deliberate archive**, not an idempotency violation: they *move* everything downstream of the re-entry point into `iteration-v<N>/` so a rebuild starts from clean state while the rejected attempt is preserved, not lost. On iterate-to-Plan the `brief.md` is archived with it (state ← UNPLANNED); the rejected attempts accumulate as `iteration-v1/`, `iteration-v2/`, … — see the case study's CLAUDE_CODE_BRIEF v1/v2/v3 sequence for the precedent the skeleton matches.
- **Inspectable.** "What state is issue N in" is a directory listing, not a database.

The driver is a thin loop: for each issue, look at which files exist, run the next beat's command, write its artifact, advance. Stop the issue when it reaches AWAITING_SIGNOFF.

## Pre-dispatch guards — [built] (issues #321, #333)

Gates verify the *built artifact* at Check; the pre-dispatch guards verify the
*brief* before Do is even allowed to spend a builder on it. They are plain
code inside `advance()` itself — not a hook at the literal end of Plan, since
several distinct code paths (`pdca flow <id>`, `pdca flow <ids…>`, the zero-id
batch sweep, `pdca run <id>`) all converge on `advance()` and only one of them
is a true "Plan just finished" event. Two independent checks, evaluated fresh
every beat (never cached, never pinned by a stale marker) — so editing the
brief or registering a missing row un-holds a bundle on the very next attempt:

- **The dependency guard** (`[driver].dependency_guard`, default `hold`) —
  **blocking**. Every backticked token in the brief's `External dependencies`
  field is checked against the project's registered `[[doctor.checks]]` rows;
  an unmatched one raises a `PolicyHold` and stops the beat before a builder
  runs. This is set membership, not a heuristic — a token either names a
  registered row or it doesn't — so unlike the size guard below, `hold` here
  is real and is the default. It is also not a *new* block: the same
  unregistered dependency already refuses `signoff --accept` through the C6
  guard ([06 - Quality Cycle Guidelines](06-quality-cycle-guidelines.md)); the
  pre-dispatch guard just moves that refusal earlier, so a missing dependency
  costs a human a minute instead of a full builder + reviewer pass.
- **The size guard** (`[driver].size_guard`, default `off`) — **advisory
  only, never blocking**, even set to `hold` (silently treated as `warn`).
  Calibrated over 86 real bundles, the best structural size signal reaches
  62% precision against ≥3 sign-off rounds — nearly one wrong flag for every
  right one, and a blocking gate at that rate trains people to override it.
  With `size_guard = "warn"`, an oversized brief prints the signal that fired
  and a remedy (`pdca split`) and the beat proceeds regardless.

A third check exists only when `[plan].architecture` names the target's
architecture documents (issue #1227), and is **blocking**: the brief's
`Architecture` field must be there with every part filled, and its `Docs update`
part must say `none` or name a file. A listed document the target does not have
is reported and holds nothing.

They fire **twice**: once with the bundle at PLANNED, before Do dispatches
(the size guard pays for a fresh `[leaves.sizer]` verdict here, since a
verdict now can still prevent a build), and again with the bundle at BUILT,
before Check dispatches (the size guard reads the *stored* sizer verdict for
free instead of buying a second opinion on work already done) — because a
bundle can reach BUILT without passing back through a fresh Plan exit (a
resumed run, a builder that wrote `patch.diff` and then crashed), and Check is
a real spend too. The size guard's remedy differs by firing: at PLANNED,
`pdca split` runs directly; at BUILT, the remedy is `iterate-plan` at
sign-off, because splitting means authoring new briefs, and that's Plan's
beat, not something done to a bundle mid-build.

## Per-beat automation

### Plan — instrumented (project scaffolding + human)

Reuse an existing scrape / handoff pipeline as the Plan scaffolder (scrape → emit a `brief.md` with a TRIAGE VERDICT scaffold and auto-flags), drawn from the **current process-baseline spec template** that Act maintains. That *is* the draft `brief.md`. The human fills the spec + success criterion + resolved branch target and confirms/overrides the disposition hint. Automated: everything except the judgment. Not automated: the judgment.

**Splitting is owned by Plan, not a maintenance task run after it (issue
#358).** The design-proposal pattern in [01 - The Quality Cycle](01-the-quality-cycle.md)
§Solution-approach design — "one Plan, many child cycles" — now has a
deterministic tool for the brief-scale case too. When the planner leaf, still
co-authoring `brief.md` with the human, judges the slice to be several
independently-shippable outcomes, it runs `pdca split <id>` **on itself**,
inline, in the same interactive session: the splitter leaf drafts
`split-proposal.md` (seeded by the sizer's `proposed_seams`, if a verdict
exists), the human reads it there, and `pdca split <id> --accept` materializes
one child bundle per proposed slice — filing a real tracker sub-issue per
child itself (`gh issue create --parent`) unless the human already filed them.
Nobody leaves the session to file issues by hand. The parent bundle is then
marked via the same close-disposition fast path a duplicate/wontfix uses, so
it routes to sign-off instead of pretending it still needs a builder, and each
child schedules into [dependency waves](09-parallel-lanes.md) via the
`Depends on` / `Conflicts with` fields the proposal already declared between
siblings.

### Do — full (headless builder, subagent scope)

Driver invokes the builder agent non-interactively with `brief.md` as input, builder subagent scope (read repos, write patch+test, MAY push to feature/draft branches, MAY open draft PRs, **MUST NOT mark a PR ready**). Output: `patch.diff`, the test, `build-notes.md`. Pushing and draft-PR-open are allowed because they let CI exercise the artifact during the cycle without bypassing the sign-off gate.

**The builder is code under review — [built].** A bundle's state is the files in it, so a builder that could write into the bundle could write the gate results and an accepted `SUMMARY.md` next to its patch. It is therefore given somewhere else to write, and the bundle is checked after it ran. How much of that is a barrier depends on the builder: a Claude or Codex builder's sandbox does not grant it the bundle; a Gemini builder's does, and an unconfined builder can write anywhere, so for those the output directory is the expected place and the driver's comparison after the build is what refuses a planted file. Each Do gets a fresh **output directory** outside the bundle and the worktree (`$PDCA_DO_OUTPUT`); the builder writes its three artifacts into it, and when it exits 0 the driver **copies in** exactly those names, `patch.diff` last. Around the build the driver holds the bundle to what it was: Do does not start while a file only Check or sign-off writes is in the bundle (the contribution texts and the ledgers that survive an iterate on purpose, such as `commit-msg.txt` and `pr-description.md`, do not hold it; the builder still may not change them); a bundle input the build changed or removed (the brief, the notes, an earlier iteration) is **put back** and that Do refused; a Check or sign-off file that appeared holds every later Do until a human moves it out. The optional sizer runs under the same comparison and may leave only `sizing.json`. Do edits exactly one tree, chosen before the builder starts, so a brief with no `Repo + branch target` is refused rather than built in the instance root. See §Evidence is owned by the beat that wrote it, below.

**The builder is confined — [built], per vendor.** A Claude builder runs in its output directory under a sandbox policy the driver writes and reads back before every launch, with every ambient settings source and MCP server off: its sandboxed commands write only to the tree it edits, its lane's git directory and its output directory (a command the instance exempts in `[leaves.sandbox].unsandboxed_commands` is exempt in Do as in Check), and nothing it loads can switch off the ready-mark guard. A Codex builder keeps `--sandbox workspace-write` with its cwd in the worktree and is granted its output directory, never the bundle. A Gemini builder's sandbox is held on against a leftover environment variable. A builder that runs unconfined says so on every Do, and such a build is refused when another bundle changed while it ran. The driver trusts no lane git state a builder could have written.

**The ready-mark mechanism — built, mechanically enforced.** The builder subagent (`.claude/agents/builder.md`) registers a PreToolUse hook (`.claude/hooks/builder_guard.py`) that holds the builder's `gh` calls to an allow-list: reads, `gh pr comment` / `gh issue comment` (`--body`, `--body-file` and `--repo` only) and `gh pr create --draft` (without `--web`, `--editor` or `--recover`). Every other `gh` call is blocked, `gh pr ready`, `gh pr merge` and `gh pr review --approve` included. The guard reads the line through a shell parser (`bashwalker`) and judges every command in it, so a `gh` after `&&`, inside `$(…)`, behind `timeout` or in a `sh -c` string is judged like a plain one; a line that names `gh` and that it cannot read is blocked. It does not judge `git`: keeping a push off a protected branch is the host's job. It is a backstop with stated limits, which its docstring lists: it does not see a `gh` that another program or a script starts (`xargs`, `find -exec`, `python -c`, …), a comment reaches a host that merges on a comment command, `gh api` GET reads whatever the token can, and environment variables such as `GH_DEBUG` or `GH_PAGER` are not judged. It is scoped to the builder subagent — **not** a global `settings.json` deny — so the human and the driver's accept step can still mark PRs ready (a global deny can't be overridden and would block the human's legitimate ready-mark). Within those limits the constraint is *enforced*, not merely asked of the builder via the brief.

**Per-bundle model routing — [built].** The builder backend is not fixed: `select_builder` picks one **per bundle** from the brief. A `[[leaves.builder_variant]]` whose `when = {field, substring}` matches a brief field is routed (e.g. `Difficulty: high` → a frontier model, issue #134); a brief may instead pin a backend by name with `- **Do model:** <name>` against a variant's `model` (issue #167 — overrides the `when` routing). On iterate, a `[[leaves.builder_escalation]]` ladder overrides on the attempt number, so a repeatedly-failing bundle climbs to a stronger backend (issue #135). Each layer is default-open — an absent field keeps `[leaves.builder]` — and a variant's `argv` carries the model plus any effort/reasoning flags. Because routing is per bundle, a parallel wave can run different bundles on different backends.

### Check — mixed (gates full, reviewer full, sign-off instrumented)

Check is one beat with three components, each automating at a different level. Components run in order; the blocking logic across all three is **100% deterministic** — no LLM in the gating path.

**1. Deterministic gates → `check-gates.json` (full).** The same checks that run in CI, run locally: the correctness re-runs (repro red / verify green / regression suite) + conformance Tiers 1–4 (structural validator, semgrep, find_spec/runtime, commit-msg + branch-target + version-bump). Each emits pass/fail + rule ID + oracle + path:line. A FAIL with auto-fixable cause (lint/format/genuinely-red) is auto-fixed and re-run; a FAIL needing a decision goes to NEEDS-HUMAN.

**2. Advisory reviewer → `check-review.md` (full).** Different-vendor model (e.g. `codex`) headless, fed `{patch, test, brief, check-gates}` — **not** `build-notes.md`. Re-runs the asserted evidence (stash→red, unstash→green), re-checks cited path:lines ground, emits per-item `PASS/FAIL/NEEDS-HUMAN`. Advisory: annotates, never blocks. The re-run executes the contribution's code on the operator's machine, so a Claude Check leaf (the reviewer and each advisory) always runs under a sandbox policy the driver seeds: sandbox on and failing closed, the credential locations and tokens the policy names denied to sandboxed commands. A command the instance exempts from the sandbox runs outside that policy. A Codex Check leaf runs in Codex's own sandbox under a policy with the same deny, and does not start unless Codex shows, just before, that it keeps to it. A Gemini one rests on its vendor's own sandbox; `pdca doctor` fails its "reviewer sandbox posture" row until the instance records why the weaker posture is accepted.

**3. Human sign-off (instrumented — the second human touch point).** The driver assembles `SUMMARY.md` (the ten sections from [02 - Cycle Artifacts](02-cycle-artifacts.md)) from `brief.md` + `check-gates.json` + `check-review.md`, routes unresolved items into §6, leaves §9 (sign-off) and §10 (Act candidates) empty for the human, and marks the issue AWAITING_SIGNOFF. Then the driver presents a **sign-off queue**: an index of all AWAITING_SIGNOFF bundles, sorted so the cheap ones come first — empty §6 + disposition ∈ {already-fixed, wontfix, by-design, external} are near-instant confirms (typically the most common outcome); non-empty §6 (real adjudication) flagged and ordered last. The human opens each `SUMMARY.md`, clears §6, fills §9 via a one-command capture, completing Check:

- **accept** → driver performs the sign-off-gated transitions: marks the draft PR ready, posts the §8 tracker comment, and (where the project's per-repo spec allows it) merges. The push and draft-PR-open may already have happened during Do or Check assembly — accept only performs the steps that *required* sign-off. Cycle closes; bundle frozen.
- **iterate-to-Do** → driver archives `patch.diff`, the test, and the rest of the Do+Check downstream into `iteration-v<N>/` (preserving `brief.md`), state returns to PLANNED, driver re-invokes the builder. Same cycle.
- **iterate-to-Plan** → driver archives the whole attempt — incl. `brief.md` — into `iteration-v<N>/`, state returns to UNPLANNED; the human authors a new `brief.md`, then Do re-runs. Same cycle.
- **discontinue** → driver records §9 and performs **no** transition or archive; state becomes DISCONTINUED (terminal) and the bundle drops out of the active/pending set. For work that, on inspection, doesn't fit the cycle (e.g. handled out-of-band by hand) — a deliberate abandon, independent of §6 (no C6 accept-guard). The human records why discontinued / where the work goes instead, like the iterate rationale.

Optionally, the human jots §10 Act candidates while at the bundle — these are hints for the next Act review, not gates for this sign-off.

**Publish — contribution shape.** On accept, the closing work contributes the fix. The default shape branches off `upstream/<base>`, applies the patch, and opens a new draft PR. When the brief declares an **`Onto branch:` `<remote>/<branch>`** (issue #54), publish instead runs in **stack mode**: the fix is a commit on that existing PR's branch — Check tested against it (`$PDCA_BASE`), and publish checks out `<remote>/<branch>`, verifies the patch still applies to it (else fails loudly — the branch advanced since the fix was built), confirms an open PR has it as head (else refuses to push), then commits and pushes to that branch. No new PR is created; the existing PR's URL is recorded. The same branch is the test base, the commit base, and the push target — so a fix tested against a PR can only land on that PR.

**The publisher is handed no forge login — [built].** The publisher leaf reads text that comes from the tracker and the builder, so the driver withholds what would make a publish real: it removes the forge and git logins it knows of from the leaf's environment, redirects their default config lookups, and gives the leaf a copy of the target that has no remote. This is scrubbing, not isolation: the leaf keeps its model login, any credential held under a name the driver does not know, and the home directory. Only a Claude publisher is also sandboxed: what it runs and reads gets none of the operator's variables but a short list, and none of the credential files the harness names. The leaf writes the commit message and the PR description; the T4 contribution check judges them; the driver then cuts the branch, pushes it and opens the draft PR.

### Act — instrumented, cross-cycle, batched

Act does not run inside the per-issue state machine. It is a **separate pass**, on a separate cadence (every N completed cycles, weekly, when a pattern surfaces). Its instrumentation:

- **Bundle index.** A read-only generator that lists frozen bundles since the last Act review, surfaces §6/§7/§9/§10 contents, and highlights recurring patterns (same NEEDS-HUMAN class across cycles, same brief-template field flagged in §10).
- **Process-baseline diff tools.** Edit-with-history for the spec template, the conformance ruleset, the gate set, the agent role prompts (`agents/*.md`, with the Claude wrapper `.claude/agents/*.md` / `AGENTS.md`), with diff/preview against current.
- **Act log writer.** Appends a dated entry to `process/act-log.md` ([02 - Cycle Artifacts](02-cycle-artifacts.md) §ACT) recording: which bundles were considered, the patterns found, the concrete deltas applied, and a watch-for-recurrence note used by the next Act review.
- **Process-delta ledger — [built].** `process/act-ledger.json` tracks each recurring signal Act surfaces: `open` when first seen, marked **applied** by `pdca act resolve "<signal>" --location <path:line>` once the fix lands, and re-flagged **ineffective** if the same miss recurs in a cycle frozen *after* the applied date — surfaced as a "⚠ Ineffective deltas" section in `act index` / the `act log` scaffold (issue #150). So Act audits whether its own prescriptions actually worked, instead of writing them and forgetting.

What is *not* instrumented: the judgment of which rule to add, which template field to clarify, which skill to refine. That is Act's irreducible work.

## Independence is enforced by the orchestrator, mechanically

The decorrelation that makes the reviewer worth running is enforced by the driver, not by prompt text:

- **File withholding** — the driver constructs the reviewer's input set and omits `build-notes.md`. The builder's framing cannot anchor the reviewer because the reviewer never receives it.
- **Tool scope** — reviewer gets execute (run tests/validator, git stash/unstash) and **no write to the fix**. It cannot patch what it judges.
- **Vendor split** — reviewer is a different model family from the builder. Different family = decorrelated blind spots.

These three are orchestrator responsibilities. An LLM told "don't look at the rationale" that still has the file is not independent; the driver simply does not pass the file.

**What this enforcement does and does not buy.** The three mechanisms above decorrelate **evidence-integrity** — the reviewer can't be anchored by the builder's narrative, can't edit the artifact it judges, and brings a different model family's blind spots. They do *not* decorrelate **fix-correctness**: the reviewer's input set still includes `brief.md` and the shipped test, so a framing blind spot the brief carries reaches the reviewer too, and stash → red / unstash → green confirms the test's own narrow oracle, not that the test exercises the real defect. The reviewer attempts causal adequacy advisory (correctness step 5) and may flag NEEDS-HUMAN; the actual check on causal adequacy is the **human at sign-off** ([06 - Quality Cycle Guidelines](06-quality-cycle-guidelines.md) C6). The orchestrator's job is to make the reviewer's evidence trustworthy, not to make sign-off optional.

## Evidence is owned by the beat that wrote it — [built]

Independence protects the *review*; ownership protects the *evidence*. Each bundle file belongs to exactly one of Plan, Do, the driver, Check or sign-off (`state.EVIDENCE_OWNERS`), and a file counts as evidence only if its owner wrote it. The driver enforces this around the two leaves that run inside a bundle's working set before Check, the builder and the sizer:

- **Staging.** A builder writes to its output directory, never the bundle; the driver copies in Do's files and nothing else.
- **Hold.** Do does not start while a Check or sign-off file an iterate would archive is present, and one that appears during a build stays as a hold.
- **Put-back.** Every bundle entry another beat owns is listed and read before launch and compared once the leaf stops, however it stopped; what changed or went is restored, and that Do is refused.

Two more processes can write a bundle later on, and the driver compares it around them too: the rows of a gate run, whose changes it undoes or refuses, and the sign-off session, after which it puts §9 back.

**A driver can die before it has compared.** So before it starts any of the four, it writes a small record beside the bundle that a comparison is owed, and removes it once that is made and clean. If a record is left and the bundle differs from it, the bundle reads `HELD`. No command then takes its files for evidence, does anything on the host for it, or changes it. A human releases it, by putting the files right or by deleting the record. If nothing differs, a re-run goes on as after any crash.

**A process can outlive every comparison.** So the driver also keeps, outside the bundle, a digest of the evidence that decides the state and that it wrote or took in itself: the patch, the close marker, the gate result, and §9 once it has an outcome. If one of them appears or changes later, the bundle reads `HELD` too. A human's ticks, notes and brief are not covered, and need no extra step.

What this does not cover: a gate row that edits the record or the digests themselves, since rows run as the driver's own user; a late write to a file that decides no state; a write into another bundle; and who really approved a tick or a decision that a session wrote.

## Where it runs: local driver + CI re-confirmation

Two substrates, used for what each is good at:

- **Local/container driver** **[built]** runs the **contribution body** — Do + Check + assemble — co-located, full control. This is the fast inner loop: `pdca run <id>` advances one issue to AWAITING_SIGNOFF; `pdca flow <ids…>` fans it over many.
- **CI** **[built — partial]** runs the **same deterministic gates** again as the merge-gate, triggered when sign-off accepts and the draft PR is pushed. The workflow ships (`.github/workflows/check-gates.yml`, invoking `pdca gates --working-tree`); it re-runs whatever check rows are configured in `pdca.toml`, so its coverage tracks the gates a project has actually written (partial until they are). The belt-and-suspenders model is the design; the second belt is in place wherever rules exist.

The two agree because the gates are **single-sourced** — the validator(s), semgrep rules, and the runtime/suite checks are one implementation, invoked by both the local driver and CI. CI is not a second opinion; it is the same check re-run at the merge boundary so nothing merges that the body did not clear.

Act has no CI counterpart — process improvement is human work that edits the rules CI enforces, not work CI enforces back.

## Batch selection (upstream of fan-out)

Fan-out (below) starts from a chosen set of issues. Choosing that set is a deliberate Plan-front step, not "take the next N rows" — the distribution of the candidate pool decides the batch's character, so profile before selecting.

1. **Start from a real candidate pool — no fabrication.** A batch begins from an actual tracker export (a CSV, a saved query), never from invented or recalled issue IDs. Re-export when starting a batch so the pool reflects the current tracker; items get fixed and closed between batches.
2. **Profile the pool before selecting.** Tabulate the distribution — status, severity, **item age** (the key evaporation signal: old items predict already-fixed / can't-reproduce on current code; recent items predict live, reproducible defects), and component/category. The distribution, not a target count, decides what the batch can be.
3. **Choose the batch character deliberately.** Two coherent kinds, not to be blended by accident:
   - **Fix-oriented** — recent items; high yield of real patches against code that still largely exists; lower close-count.
   - **Hygiene / long-tail** — oldest items; mostly evidenced can't-reproduce / already-fixed closes. Legitimately valuable (a stale confirmed defect that no longer reproduces *should* be closed) but don't expect patches.
   A blended batch is fine *if chosen*, not as a side effect of sorting.
4. **Drop non-defects before counting.** Exclude items that aren't the reproducible-defect character a fix batch is for (source-comment typos, obsolete translation strings, dead infra links, pure doc cleanups). They may be valid tracker items; they waste triage effort in a fix batch.
5. **Pre-disposition into buckets.** Sort the candidates into starting dispositions before the driver touches them, so the batch is legible (e.g. confirmable-here / lower-confidence / platform-specific / likely-cluster). The bucket *taxonomy* is repo-specific (see the per-repo specification); the discipline of pre-sorting is not.
6. **Size is a soft target.** Pick the natural set, not a round number. Dropping valid items to hit an arbitrary count is waste; padding with weak ones to reach it is worse.

The tracker scrape + handoff generator (the per-repo specification's item-9 tooling) then turns the selected IDs into draft briefs with the triage-verdict scaffold and a batch index. Notes / comment threads are **mandatory** inputs, not the export row alone — root cause and already-fixed signals usually live in the thread, not the title.

**Selection failure modes** (cheap to prevent, expensive to discover late):

- **Wrong export** — confirm the pool actually contains the IDs you expect before building on it.
- **Stale defaults in scaffolds** — a brief generated by a session that didn't know the current branch-target rule carries a wrong default; sweep the batch index before branching.
- **Items falling through buckets** — reconcile bucket membership against the full candidate list; silently omitted items never get a verdict.
- **Count records, not lines** — multi-line descriptions inflate a naive line count; count parsed records.

## Batch fan-out

The contribution-batch case is the per-issue driver under an existing fan-out:

1. A project-provided scraper + handoff generator turns the selected IDs into N draft `brief.md` (Plan scaffolding, **[project-provided]**). **Human fills verdicts** (Plan judgment, the one human step before the body runs).
2. `pdca flow <ids>` loops every issue through Do → Check → assemble, unattended, producing N `results/issue_<id>/` bundles. Resumable via the state machine. Its exit status says how the run ended: **0** every bundle finished and none was held (with a single id, a stop for sign-off counts as finished, so 0 is no proof of an accept); **1** a bundle did not finish and was not held; or an id the run was given reads `HELD`, the run had to stop at a bundle for the record of an unfinished beat, or one of its bundles reads `HELD` at its end ([above](#evidence-is-owned-by-the-beat-that-wrote-it--built), #1297); or a branch the run carried was rewritten after the run's last fold or could not be checked for that (#695): each of these wins over 3; **2** bad input (an unschedulable graph, an unknown `wave_mode`); **3** every bundle finished or was held, and at least one was held: an accepted bundle kept out of its integration line or left with no PR for its accepted patch, or a bundle held before it was built because its base could not be built or, under `wave_mode = "none"`, its prerequisite has not merged ([09 - Parallel Lanes](09-parallel-lanes.md)).
3. `pdca queue` emits the **sign-off queue** (burn-down index, cheap-first). Human works the queue; confirm-and-close items are one keystroke each.

So a contribution-batch is: one human pass at the **Plan** beat to author specs, an unattended run of the **Do** beat and the mechanical portion of the **Check** beat (gates + reviewer) over N issues, then one human pass to complete the **Check** beat (sign-off). Four beats, two human touches inside them.

**An Act batch is separate and slower.** Every K contribution-batches (or on a calendar), the Act tooling presents a cross-cycle bundle index and the human runs one Act review pass covering all bundles since the last review. Cadence is yours; the model only requires that Act fire *eventually* over the records, not that it fire per-cycle.

## Maturity ladder

Build the automation in order. **The three human touch points — Plan authoring, Check sign-off, and Act — stay human at every level.** (Those are three touch points across three beats: Plan and Act are fully human beats; Check is a mixed beat whose sign-off step is its human portion. Do is the fourth beat and has no human touch.)

- **L1 — scripted handoff.** **[project-provided]** A tracker scraper + handoff generator emits draft briefs and bundle directories from a candidate pool (see [Batch selection](#batch-selection-upstream-of-fan-out)). This is tracker-specific, so the template does not ship it; each project supplies it as the per-repo specification's item-9 tooling.
- **L2 — unattended per-issue body.** **[built]** `pdca run <id>` runs Do→Check→assemble→STOP for a single issue: the state machine + the two headless leaf calls + the single-sourced gate runner. (The leaves run as offline stubs until a model command is wired, and the gates use the all-PASS stub fallback until real check rows are filled — fill the gates first, per [Build order](#build-order-restated-as-concrete-deliverables).)
- **L3 — unattended contribution-batch + sign-off queue.** **[built]** `pdca flow <ids…>` produces N bundles; `pdca queue` is the cheap-first sign-off burn-down.
- **L4 — Act review tooling.** **[built]** `pdca act index` is the bundle index across frozen cycles; `pdca act log` scaffolds the dated entry (the deltas are left to the human). L4 is independent of L1–L3 — you can run Act manually against L3 bundles regardless.

The driver, queue, and Act tooling all ship; the gate *runner* ships too but only gates meaningfully once real check rows exist — until a project fills Tiers 1–4 into `pdca.toml`, the body runs on the all-PASS stub fallback. So the per-project build order is: **gates first**, then wire the real leaf commands, then lean on the Act tooling as manual Act becomes the bottleneck.

## What stays human (the honest boundary)

Judgment is irreducible at parts of three beats — Plan, Check, and Act. The fourth beat, **Do**, is fully delegable to the builder: it is production work without an embedded human judgment step.

- **Plan** — the entire beat is human, including any re-entry into Plan triggered by iterate-to-Plan from Check sign-off (the brief revision is Plan work). The project's Plan scaffolding drafts; the human decides what to fix and what "fixed" means.
- **Check, at the sign-off step** — the gates and reviewer run unattended (full automation); the **sign-off step** that completes Check is the human one. The human clears NEEDS-HUMAN and records the per-contribution disposition. The reviewer may attempt all of Check's judgments advisory; the human signs.
- **Act** — the entire beat is human. What rule to add, which template field to revise, whether to retire a check. The bundle index surfaces patterns; the human decides.

Automating any of these would be automating judgment, which the model says is irreducible at those three points. The pipeline does not remove the human; it removes everything around the human so the human only does the parts no oracle can.

## Implementation substrate (what is built from what)

"Maximally scripted" has a precise meaning: **minimise model-in-the-loop at run time.** Every beat that *can* be code *is* code; a model is invoked only at the **leaves** — the two *headless* ones where the sole available oracle is a model (Do builder, Check reviewer), plus the *interactive* ones that instrument the human touch points (Plan, Check sign-off, Check publish, Act). A leaf's instruction file does not reduce the number of model decisions — it makes each one repeatable. So the leaf configs are rows in the table below, not the backbone.

| Beat(s) served | Concern | Vehicle | Rationale |
|---|---|---|---|
| all four (cross-beat) | Orchestration, state machine, `SUMMARY.md` assembly, sign-off queue | **deterministic driver** (e.g. Python; extends an existing batch runner) | control flow must be code, not a model — a model in the control path can skip a gate or reorder steps |
| Check (gates component) | Check gates (correctness re-runs + conformance T1–4) | **plain code, single-sourced** (validator, semgrep, suite, commit-hooks) | this is the *scripting* of Check; the same impl CI invokes |
| Do | Do — build consistency | **Claude Code subagent** (`.claude/agents/builder.md`) | pins how a brief becomes patch+test+build-notes; committed, versioned |
| Check (reviewer component) | Reviewer — review consistency | **Codex `AGENTS.md`** | Codex's instruction vehicle; different vendor by design |
| Do + Check (reviewer) | Independence / tool scope | **Claude Code subagents** (`.claude/agents/`) | builder=write, reviewer=execute-no-write, enforced mechanically |
| Plan (cycle entry) | Human single-issue trigger | **slash command** | thin invocation only |
| Check (gates re-run on the actual PR) | Merge re-gate | **CI** (e.g. GitHub Actions) | re-runs the same single-sourced gates on the real PR |
| Plan + Check (read), Act (maintains) | Persistent rules | **CLAUDE.md / AGENTS.md** | already in place |
| Act | Act tooling (L4) | **separate scripts + the act-log** | runs against frozen bundles; never touches in-flight ones |

**The anti-pattern to avoid:** a single agentic skill/loop that "runs the PDCA cycle." It feels like more automation and is less — it re-inserts a model into the control path the design works to keep deterministic (no LLM in the gating path). The cycle is *run by* a script; the model is *invoked by* the script at its leaves. Hold that inversion and the rest follows.

Each model leaf's instructions live in a canonical, vendor-neutral body `agents/<name>.md` (planner, builder, sign-off, publisher, act); Claude leaves are packaged as `.claude/agents/*.md` subagents (frontmatter wrapper + that body) so `--agent` resolves, while non-Claude leaves read the `agents/` body inline. Each leaf's file pins its own consistency, so don't share one across leaves. The **reviewer** is the one deliberately decorrelated leaf — a *different vendor* from the builder (Codex via `AGENTS.md`), since independence is a Check property.

## Driver skeleton

> **Maturity: [built].** This is the reference shape of the L2 driver;
> the shipped implementation in `src/pdca_harness/` (`state.py`,
> `driver.py`, `gates.py`, `leaves.py`, `assemble.py`) follows it. The
> sketch below is kept as the readable model — read the modules for the
> exact code. Each function corresponds to a piece in the
> [Build order](#build-order-restated-as-concrete-deliverables) below.

The driver is a thin loop: read each issue's file-state, run the next
beat's command, write its artifact, advance, STOP at AWAITING_SIGNOFF.
Gates and agents are called through narrow interfaces so they are
swappable and individually testable.

```python
# states are derived from files present in results/issue_<id>/ — no DB
def state(d):
    if not (d/"brief.md").exists():        return "UNPLANNED"
    if not (d/"patch.diff").exists():      return "PLANNED"        # ready for Do
    if not (d/"check-gates.json").exists():return "BUILT"          # ready for Check
    if not (d/"SUMMARY.md").exists():      return "CHECKED"        # ready to assemble
    if not signoff_set(d/"SUMMARY.md"):    return "AWAITING_SIGNOFF" # STOP — human
    return iterate_or_complete(d/"SUMMARY.md")  # ITERATE_DO | ITERATE_PLAN | COMPLETE

def advance(d):
    s = state(d)
    if s == "PLANNED":
        do_build(d)                 # Claude Code headless — leaf 1
    elif s == "BUILT":
        run_gates(d)                # deterministic; writes check-gates.json
        run_review(d)               # Codex headless — leaf 2 (advisory)
    elif s == "CHECKED":
        assemble_summary(d)         # pure code: brief+gates+review -> SUMMARY.md §1-8
    elif s == "ITERATE_DO":
        archive_iteration(d, include_brief=False)  # MOVE every Do+Check
                                       # artifact into iteration-v<N>/ —
                                       # see implementation below
        # state now == "PLANNED" on next call; do_build re-runs
    elif s == "ITERATE_PLAN":
        archive_iteration(d, include_brief=True)    # archive the attempt
                                       # incl. brief.md into iteration-v<N>/
        # state now == "UNPLANNED"; human authors a new brief.md, then
        # do_build re-runs
    # AWAITING_SIGNOFF and COMPLETE: driver does nothing (human work or done)

def run_issue(d):
    while state(d) not in ("UNPLANNED", "AWAITING_SIGNOFF", "COMPLETE"):
        advance(d)                  # idempotent; resumable; no-clobber
                                    # (iterate transitions archive deliberately —
                                    # see archive_iteration below)

# ---- iterate transitions: ARCHIVE every downstream artifact (move, don't delete) ----
# Files downstream of brief.md (everything Do and Check write):
DOWNSTREAM_OF_BRIEF = [
    "patch.diff",
    "build-notes.md",
    "check-gates.json",
    "check-review.md",
    "SUMMARY.md",
]

def archive_iteration(d, include_brief):
    """Iterate: MOVE the previous attempt into d/iteration-v<N>/ rather than
    deleting it — so a rejected attempt is preserved, not lost — and state()
    returns to the re-entry point.

    iterate-to-Do (include_brief=False) archives the Do+Check downstream + the
    bundle-local test, leaving brief.md → state PLANNED. iterate-to-Plan
    (include_brief=True) archives brief.md too → state UNPLANNED, the human
    re-authors. Preserving history matches the case study's CLAUDE_CODE_BRIEF
    v1/v2/v3 sequence ([07 - Case Study - CI Hardening](07-case-study-ci-hardening.md))."""
    n = next_iteration_no(d)         # 1 for first iterate; counts existing iteration-v*/
    arch = d/f"iteration-v{n}"
    names = list(DOWNSTREAM_OF_BRIEF) + (["brief.md"] if include_brief else [])
    # the shipped test file named in brief.md, if it lives inside the bundle
    names += [str(tf) for tf in test_files_from_brief(d/"brief.md") if within(tf, d)]
    for name in names:
        if (d/name).is_file():
            arch.mkdir(exist_ok=True)
            (d/name).rename(arch/Path(name).name)

# ---- leaf 1: Do (builder) — full write + push + draft-PR (no ready-mark) ----
def do_build(d):
    run(["claude","-p","--agent","builder","--input", d/"brief.md",
         "--cwd", target_repo(d)])  # writes patch.diff, the test, build-notes.md

# ---- leaf 2: Check-review (reviewer) — INDEPENDENCE ENFORCED HERE ----
def run_review(d):
    inputs = [d/"patch.diff", d/"test", d/"brief.md", d/"check-gates.json"]
    # build-notes.md is DELIBERATELY ABSENT from inputs — the driver withholds it
    run(["codex","exec","--config","review.AGENTS.md",
         "--read-only-fix", *inputs])   # execute (stash/run), no write to the fix
                                        # writes check-review.md

# ---- the gate runner: one interface, every check single-sourced ----
def run_gates(d):
    results = []
    results += correctness_reruns(d)      # repro red / verify green / regression
    results += conformance_tier(d, 1)     # structural validator (rule IDs)
    results += conformance_tier(d, 2)     # semgrep             (rule IDs)
    results += conformance_tier(d, 3)     # find_spec / runtime suite
    results += conformance_tier(d, 4)     # commit-msg / branch-target / version-bump
    write_json(d/"check-gates.json", results)   # each row: {check, result, oracle, rule_id, path_line}
    # NOTE: blocking logic reads ONLY this file — the reviewer never gates

# ---- Act review (L4) — SEPARATE process, NOT in run_issue ----
def act_review(since: date):
    bundles = list_frozen_bundles_since(since)            # COMPLETE state only
    patterns = scan_for_recurring_signals(bundles)        # §6, §7, §10 across bundles
    # human reviews patterns, decides concrete deltas, applies them via the
    # process-baseline tools; act_log.append() records the decision and the
    # watch-for-recurrence note used by the next act_review.
```

Four invariants the skeleton encodes, each a design rule from
[01 - The Quality Cycle](01-the-quality-cycle.md) / [02 - Cycle Artifacts](02-cycle-artifacts.md):

1. **No model in control flow.** `run_issue`/`advance`/`state` are pure
   code; `claude` and `codex` are called only inside the two leaf
   functions.
2. **Independence is a missing list element.** `run_review`'s `inputs`
   omit `build-notes.md`. Independence is enforced by what the driver
   *does not pass*, not by instruction.
3. **Gating is deterministic.** Blocking reads `check-gates.json` only;
   `check-review.md` is consumed by `assemble_summary` into §5/§6 as
   advisory annotation, never as a gate.
4. **Act is out-of-band.** `act_review` is not called from `run_issue`.
   Per-contribution control flow finishes at AWAITING_SIGNOFF /
   COMPLETE; Act runs separately, across frozen bundles, on a cadence
   the human picks.

The gate runner is the long pole: `conformance_tier(d, n)` must resolve
to single-sourced implementations (the structural validator, the
semgrep rules, the runtime/suite checks, the Tier-4 hooks) that **CI
calls too**. The runner ships with an all-PASS stub fallback, so the
body runs unattended from day one — but it gates nothing real until a
project fills those rows in, which is why **gates come first** in the
per-project build order. See
[04 - Validation Tooling](04-validation-tooling.md) for the tier × home decomposition that
drives where each gate is built.

## Build order (restated as concrete deliverables)

Status against each step is shown in brackets. The driver, queue, and
Act tooling all **ship**; what each project supplies is the L1 scraper,
the real gate rows, and the real leaf commands.

1. **Gates, single-sourced** **[built — partial]** — the deterministic
   gate runner ships (`pdca gates`, driven by `pdca.toml`
   `[[gates.checks]]`) with an all-PASS stub fallback; each row is
   callable identically by the driver and by CI. Per-project: fill the
   real Tier 1–4 rows (structural validator, semgrep, runtime/suite
   checks, commit-msg + branch-target + version-bump hooks). See
   [04 - Validation Tooling](04-validation-tooling.md) for the tier × home decomposition.
2. **The driver** **[built]** — the shipped state machine in
   `src/pdca_harness/` (state derivation, the iteration paths, the two
   leaf invocations with file-withholding, the gate runner,
   `assemble_summary`); run via `pdca run`.
3. **The contribution-batch queue** **[built]** — `pdca flow <ids…>` fans the
   driver over N issues; `pdca queue` emits the cheap-first sign-off
   burn-down index.
4. **The two leaf instruction files** **[built]** — the builder subagent
   (`.claude/agents/builder.md`) and the reviewer (`AGENTS.md` +
   `.claude/agents/reviewer.md`), with the ready-mark enforced by
   `.claude/hooks/builder_guard.py` (see [Do — full](#do--full-headless-builder-subagent-scope)). The
   configs ship; the leaves run as offline stubs until
   `leaves_mode = "command"` in `pdca.toml` wires a real model.
5. **Act tooling (L4)** **[built]** — `pdca act index` (bundle index
   across frozen cycles) and `pdca act log` (dated entry scaffold; the
   deltas are the human's). Usable anytime; manual Act is also fine
   indefinitely.
