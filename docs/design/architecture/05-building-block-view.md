---
created: 15.10.2026
type: architecture
status: living
tags:
  - architecture
---
# 5. Building block view

> Living document. The modules of `template/src/pdca_harness/` (49,128 lines in 51 files at
> `02a45db`, 2026-12-25; 28,046 at `d6057eb`, when this chapter was first written) and what
> each is responsible for. Open questions are marked **[OPEN]** inline.

## 5.1 Components

Grouped by the layer of the [target architecture](../proposals/accepted/0002-target-architecture.md)
each will move to. Today the three concerns — what the harness *knows*, *decides* and *does* —
are interleaved, mainly in `flow.py`, `leaves.py`, `integrate.py` and `assemble.py`. Every
module is listed once, with its line count at `02a45db`.

| Target layer | Modules today (lines) | Responsibility |
|---|---|---|
| Records | `state.py` (562), `brief.py` (382), `signoff.py` (631), `assemble.py` (1,297), `rubric.py` (282), `record.py` (229), `hold.py` (720) | Read state from files; say which bundles a run or an unfinished beat holds; say which beat owns which bundle file (`state.EVIDENCE_OWNERS`); parse briefs and §6/§9; assemble `SUMMARY.md`; commit finished bundles. |
| Machine | `driver.py` (535), `flow.py` (5,601) | Advance a bundle one beat (`driver`); run whole batches (`flow`). Two drivers exist for one state machine (`flow.flow` and `flow_ids`). |
| Effects | `leaves.py` (8,254), `do_safety.py` (1,961), `leaf_confine.py` (1,678), `publisher_confine.py` (554), `checkout_baseline.py` (824), `gates.py` (2,110), `progress.py` (1,355), `worktree.py` (1,595), `publish.py` (1,823), `targets.py` (55), `sources.py` (324), `families.py` (892), `drive_claim.py` (305), `sweep.py` (431), `lane.py` (28), `guard.py` (91) | Invoke model CLIs with heartbeat and memory caps (`leaves`); stage, copy in and put back what a builder touches (`do_safety`); confine the Check leaves (`leaf_confine`) and the publisher (`publisher_confine`); read a target checkout's git configuration and hooks around a publisher session (`checkout_baseline`); run gates and refuse a run that wrote to its bundle; manage worktrees and lane git; resolve a brief's target and open draft PRs; fetch tracker sources; per-bundle claims; which lane a thread drives; the environment that puts the STOP-discipline guard in front of a leaf. |
| Roles | prompts and stubs inside `leaves.py`; `agents/*.md` in the template | What each leaf is told and what it may see. |
| Records | `unfinished.py` (1,505 at `ac0a9a0`) | The on-disk record of a beat that could write a bundle and was not judged yet (ADR-0026); `hold` and every command that acts on a bundle ask it. |
| Policies | `sizing.py` (565), `size_signal.py` (522), `autoiterate.py` (488), `plan_policy.py` (297), `dependency_halt.py` (270), `split.py` (1,340) | Size estimate and signal, auto-iterate eligibility, Plan-exit checks, external-dependency adjudication, splitting. |
| Orchestration | `waves.py` (657), `integrate.py` (3,371), `integ_tree.py` (57), `merge.py` (1,076), `merged.py` (317), `revert.py` (176), `queue.py` (50), `preflight.py` (55) | Wave levelling; the stack-mode integration line, per-bundle bases, the pre-wave carry and the continued-line refresh; the integration worktree's name and lock; merge mode; merged-prerequisite and revert detection; the order of the sign-off queue; the pre-flight of lane resources. |
| Act and housekeeping | `act.py` (873), `triage.py` (613), `cleanup.py` (676), `handoff.py` (695), `revalidate.py` (146), `drift.py` (116) | Act index and log; PR-review triage into the ledger; tracker cleanup; interactive-session hand-off and exit contracts. |
| Entry and config | `cli.py` (1,676), `config.py` (1,059), `doctor.py` (1,312), `registry.py` (89), `manual_test.py` (104), `__init__.py` (9) | The `pdca` command; `pdca.toml`; environment and sandbox-posture checks; `pdca try`. |

A module's layer is the one its row names, for the whole module. Three modules hold a part that
belongs elsewhere, or import what the migration takes out of them. Their imports count from
the layer in the table until the code has moved (imports as of `ac0a9a0`, function-local ones
included). An import of `config` is never counted as upward: every layer may read the parsed
`pdca.toml`, as #1224 assumes.

| Module and its layer | What has to move | Where to | Issue |
|---|---|---|---|
| `hold.py`, Records: `state` and the effects ask it whether a bundle is held | The scheduling side (`capture`, `schedule`, `drives`, `scheduled_conflicts`, `scheduled_deps`), which reads a bundle's edges through `waves`. The record and its queries (`held`, `unheld`, `holding`, `scheduled`, `read`) stay. | Orchestration | #1347 |
| `doctor.py`, Entry and config: the report `pdca doctor` prints | The registry of checks (`registered_ids`, `unregistered_dependencies`, `failing_dependencies`, `probe`, `_expand_checks`), a facility of its own that `assemble`, `plan_policy`, `dependency_halt`, `preflight` and `handoff` use; and the sandbox probes that `leaves` uses. The report stays and is built on both. | Effects | #1348 |
| `assemble.py`, Records: it writes `SUMMARY.md`, and the effects and policies read its rows | Its eight imports from higher layers: `gates`, `leaves`, `leaf_confine` and `families` (Effects), `autoiterate`, `size_signal` and `dependency_halt` (Policies), `doctor` (Entry and config). A record is handed the rows that it composes from them today. | The callers that hand it the rows | step 1, #712; `dependency_halt` first, #1301 |

`lane.py` and `guard.py` need no move: `lane` imports nothing from the package and `guard` only
`config`.

`tests/test_import_direction.py` reads the layers from the table at the top of this section, so a
new module needs a row there. It takes them in this order, lowest first: Records, Roles,
Effects, Policies, Machine, Orchestration, Act and housekeeping, Entry and config. An import is
upward when it goes from a module to one in a higher layer. The upward imports and the import
cycles that exist today are listed in `tests/import_baseline.json`; that list may only shrink
(#1224).

`leaves.py` grew from 4,706 lines at `d6057eb` to 11,470 at `ff0cedb` (2026-12-11), with the
builder's staging, the per-family builder sandboxes and the seeded Check-leaf policies. #1059
then moved the safety and confinement code out of it, into `do_safety.py`,
`leaf_confine.py` and `publisher_confine.py`. `leaves` imports each, and none imports
`leaves` when it loads; two still reach it at run time through `publish` (#1211). That is
a split along today's shapes, not a migration step; `leaves.py` still holds the runner, the
prompts and the stubs. `integrate.py` (990 → 3,371) took the
per-bundle bases, the fold's revert and rewrite checks and the continued-line refresh;
`flow.py` (2,834 → 5,601) the holds that replace a stopped run; `gates.py` doubled since
`ff0cedb` (1,045 → 2,110) with the gate rows that run once, on the round that reaches
sign-off, and the rule that a gate run records only what the driver captured (#909). #1219, #1220 and #1221 ask for the same kind of split of
`flow.py`, `integrate.py` and `do_safety.py`.

**[OPEN]** The module graph is cyclic: twelve lazy imports carry a comment that they avoid an
import cycle, most of them of `publish`, which imports `leaves` when it loads. Calls also run
against the layers: `rubric` (Records) calls `publish` and `worktree` (Effects). Steps 2–4 of the
migration remove the cycles by giving each layer one direction of call; #1224 asks for a
check that the upward imports can only shrink, and #1223 for one that fails when a module
has no row in the table above.

## 5.2 Build-time components

| Component | Responsibility |
|---|---|
| `copier.yml`, `template/**/*.jinja` | The template and its questions. |
| `template/PCDA/quality-cycle/` | The model specification, vendored into every instance. |
| `template/tests/` (about 4,400 tests in 171 files) | Offline driver suite; runs every leaf as a stub. |
| `tests/` (root) | Renders the template with Copier, runs `copier update` from the previous release on the same line, and checks the workflow rules. |
| `tools/live/stack_mode_live.py` | Runs stack mode against a private GitHub sandbox with fixed patches; started by hand, never by CI. |
| `.github/` | Workflows, the docs checks (`docs-check/`), the triage job (`triage/`) and the list of required checks. |
| `docs/publishing/` | Builds the pdca.dev site from `docs/*.md`, `docs/design/` and the spec. |
