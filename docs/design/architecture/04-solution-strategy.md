---
created: 15.10.2026
type: architecture
status: living
tags:
  - architecture
---
# 4. Solution strategy

> Living document. The shape of the solution and why. Open questions are marked **[OPEN]** inline.

## 4.1 The shape in one paragraph

A deterministic driver advances file-based bundles through four beats. Models fill artifacts
at six leaves inside those beats — planner, builder, reviewer, sign-off assistant, publisher,
Act — plus the optional sizer, splitter and two pools of advisory reviewers
([§8.2](08-crosscutting-concepts.md#82-beats-and-leaves)). The driver owns every transition,
every gate and the accept guard; leaves only produce files. Each bundle file has one owning
beat, and the driver checks that around the builder, the sizer, the gate rows and the sign-off
session (there for §9): what another beat owns must be unchanged after they ran. It writes on disk
beforehand that it owes that check, so a driver that dies before it was made leaves the bundle
held if anything changed, for every command (ADR-0026). Digests of the files that decide the
state, kept beside the bundle, do the same for what is written after that check (ADR-0027). What that does not cover is in
[§8.1](08-crosscutting-concepts.md#81-the-bundle). Batches of
bundles run in waves (ordered by declared `Depends on` / `Conflicts with` edges) across
parallel lanes, each in its own git worktree. Accepted bundles are published as draft PRs,
and `[driver].wave_mode` says how one wave's work reaches the next: stacked on a base built
from only the bundles a PR declares (`stack`, the default), merged wave by wave (`merge`), or
not at all (`none`).

## 4.2 Key strategies

| Strategy | How | Decision |
|---|---|---|
| State is files | No database; state computed from which artifacts exist | ADR-0003 |
| Accept is code | One writer of §9; C6 refuses accept with open §6 rows | ADR-0004 |
| Decorrelated review | Different vendor; no builder notes; reviewer re-runs red→green | ADR-0005 |
| Evidence, not opinion | Only the per-fix red→green gate blocks by default | ADR-0006 |
| Template, not library | Copier render + `copier update` | ADR-0007 |
| Vendor differences are data | `families.py` profiles; one place builds the argv (`leaves._invoke`) | ADR-0005 |
| The builder is code under review | It writes to a staging directory; the driver copies in Do's files, refuses planted Check or sign-off files and puts back every bundle input a build changed | #977 (#976, #920, #918, #1029, #1052) |
| Leaves are kept from host credentials | Seeded leaf policies deny sandboxed commands the named credential locations; the publisher loses the known forge and git logins and works on a copy of the target with no remote, and a claude one runs under a policy that withholds the operator's other variables and the named credential locations from what it runs; only the driver pushes | #935, #936, #931, #932, #929 |
| A PR carries only what it declares | In stack mode a dependent is built on a base made from its declared prerequisites, not on everything the run accepted | #723, #727 |
| Fail closed | A reconstructed worktree before every gate read; a self-reported external dependency counts only if a `doctor` probe confirms it; an unverifiable required gate is never a pass (#1060); a run that held a bundle exits 3, or 1 if another failed, never 0 (#693) | — |

## 4.3 Build strategy

The target is the six-layer architecture of
[proposal 0002](../proposals/accepted/0002-target-architecture.md): records, a pure machine,
effects, roles, policies and orchestration, with typed outcomes. It is reached by a strangler
migration (ADR-0016); [§9](09-build-order-and-roadmap.md) holds the order. None of its six
steps has opened yet: 0.60 fixed behaviour inside today's module shapes, which is why
`leaves.py`, `flow.py` and `integrate.py` grew. 0.61 moved the safety and confinement code
out of `leaves.py` into modules of their own (#1059), still along today's shapes
([§5](05-building-block-view.md)).
