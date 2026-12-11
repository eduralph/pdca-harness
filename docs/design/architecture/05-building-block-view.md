---
created: 15.10.2026
type: architecture
status: living
tags:
  - architecture
---
# 5. Building block view

> Living document. The modules of `template/src/pdca_harness/` (43,718 lines at `ff0cedb`;
> 28,046 at `d6057eb`, when this chapter was first written) and what each is responsible for.
> Open questions are marked **[OPEN]** inline.

## 5.1 Components

Grouped by the layer of the [target architecture](../proposals/accepted/0002-target-architecture.md)
each will move to. Today the three concerns — what the harness *knows*, *decides* and *does* —
are interleaved, mainly in `flow.py`, `leaves.py`, `integrate.py` and `assemble.py`.

| Target layer | Modules today (lines) | Responsibility |
|---|---|---|
| Records | `state.py` (522), `brief.py` (382), `signoff.py` (423), `assemble.py` (1,081), `rubric.py` (282), `record.py` (229) | Read state from files; say which beat owns which bundle file (`state.EVIDENCE_OWNERS`); parse briefs and §6/§9; assemble `SUMMARY.md`; commit finished bundles. |
| Machine | `driver.py` (494), `flow.py` (5,382) | Advance a bundle one beat (`driver`); run whole batches (`flow`). Two drivers exist for one state machine (`flow.flow` and `flow_ids`). |
| Effects | `leaves.py` (11,470), `gates.py` (1,045), `progress.py` (1,125), `worktree.py` (1,563), `publish.py` (1,708), `sources.py` (324), `families.py` (713), `drive_claim.py` (303), `sweep.py` (404) | Invoke model CLIs with heartbeat and memory caps; confine each leaf and stage, copy in and put back what a builder touches; run gates; manage worktrees and lane git; open draft PRs; fetch tracker sources; per-bundle claims. |
| Roles | prompts and stubs inside `leaves.py`; `agents/*.md` in the template | What each leaf is told and what it may see. |
| Policies | `sizing.py` (565), `size_signal.py` (522), `autoiterate.py` (472), `plan_policy.py` (297), `dependency_halt.py` (270), `split.py` (1,340) | Size estimate and signal, auto-iterate eligibility, Plan-exit checks, external-dependency adjudication, splitting. |
| Orchestration | `waves.py` (630), `integrate.py` (3,408), `merge.py` (1,073), `merged.py` (311), `revert.py` (176), `lane.py`, `queue.py`, `preflight.py` | Wave levelling; the stack-mode integration line, per-bundle bases, the pre-wave carry and the continued-line refresh; merge mode; merged-prerequisite and revert detection; lanes. |
| Act and housekeeping | `act.py` (873), `triage.py` (613), `cleanup.py` (676), `handoff.py` (695), `revalidate.py`, `drift.py` | Act index and log; PR-review triage into the ledger; tracker cleanup; interactive-session hand-off and exit contracts. |
| Entry and config | `cli.py` (1,606), `config.py` (1,006), `doctor.py` (1,068), `guard.py`, `registry.py`, `manual_test.py` | The `pdca` command; `pdca.toml`; environment and sandbox-posture checks; the STOP-discipline guard; `pdca try`. |

Three modules took most of the growth since `d6057eb`. `leaves.py` (4,706 → 11,470) gained the
builder's staging, the per-family builder sandboxes and the seeded Check-leaf policies;
`integrate.py` (990 → 3,408) the per-bundle bases, the fold's revert and rewrite checks and
the continued-line refresh; `flow.py` (2,834 → 5,382) the holds that replace a stopped run.
#1059 (0.70) splits `leaves.py`.

**[OPEN]** The module graph is cyclic (eighteen `# avoid an import cycle` sites). Steps 2–4 of
the migration remove the cycles by giving each layer one direction of call.

## 5.2 Build-time components

| Component | Responsibility |
|---|---|
| `copier.yml`, `template/**/*.jinja` | The template and its questions. |
| `template/PCDA/quality-cycle/` | The model specification, vendored into every instance. |
| `template/tests/` (about 3,900 tests in 154 files) | Offline driver suite; runs every leaf as a stub. |
| `tests/` (root) | Renders the template with Copier, runs `copier update` from the previous release on the same line, and checks the workflow rules. |
| `tools/live/stack_mode_live.py` | Runs stack mode against a private GitHub sandbox with fixed patches; started by hand, never by CI. |
| `.github/` | Workflows, the docs checks (`docs-check/`), the triage job (`triage/`) and the list of required checks. |
| `docs/publishing/` | Builds the pdca.dev site from `docs/*.md`, `docs/design/` and the spec. |
