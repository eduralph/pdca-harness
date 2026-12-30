---
created: 15.10.2026
type: index
tags:
  - proposal
---
# Enhancement proposals

KEP/RFC-style proposals for larger changes and milestone plans. Start one by copying
[`../templates/proposal.md`](../templates/proposal.md) into `draft/`. Accepted proposals move
to `accepted/` and are not edited. A later supersession is recorded here and by the
supersession stamp on the old file, which changes nothing else in it (ADR-0019). What was
decided at acceptance, and what changed since, is recorded below.

An Act delta that changes the architecture (not just a gate, a brief field or a prompt line)
is filed here as a proposal; its acceptance produces an ADR.

## Index

| # | Title | Status | Tracking |
|---|-------|--------|----------|
| [0001](accepted/0001-approach-review-2026-10.md) | pdca-harness — approach review (Oct 2026) | accepted 2026-10-15 | [#709](https://github.com/eduralph/pdca-harness/issues/709) |
| [0002](accepted/0002-target-architecture.md) | Target architecture and migration order | accepted 2026-10-15 | [#709](https://github.com/eduralph/pdca-harness/issues/709); steps [#711](https://github.com/eduralph/pdca-harness/issues/711), [#712](https://github.com/eduralph/pdca-harness/issues/712), [#716](https://github.com/eduralph/pdca-harness/issues/716), [#713](https://github.com/eduralph/pdca-harness/issues/713), [#714](https://github.com/eduralph/pdca-harness/issues/714), [#715](https://github.com/eduralph/pdca-harness/issues/715) |
| [0003](draft/0003-bug-track.md) | Bug track — implementation plan | draft | [#850](https://github.com/eduralph/pdca-harness/issues/850) |
| [0004](draft/0004-act-architecture-review.md) | Act architecture review — a second Act leaf fed by a deterministic collector | draft | [#904](https://github.com/eduralph/pdca-harness/issues/904) |
| [0005](draft/0005-disposable-job-vm.md) | Bug-track jobs run in disposable job VMs on a dedicated host | draft | [#969](https://github.com/eduralph/pdca-harness/issues/969) |
| [0006](draft/0006-least-privilege-agent-identity.md) | Least-privilege identity for the agents | draft | [#960](https://github.com/eduralph/pdca-harness/issues/960) |
| [0007](accepted/0007-moving-main-base-policy.md) | Base policy for a moving `main`: pin per bundle, catch up at publish and fold | accepted 2026-12-05 | [#1049](https://github.com/eduralph/pdca-harness/issues/1049); ADR-0023; steps [#946](https://github.com/eduralph/pdca-harness/issues/946), [#947](https://github.com/eduralph/pdca-harness/issues/947), [#948](https://github.com/eduralph/pdca-harness/issues/948), [#949](https://github.com/eduralph/pdca-harness/issues/949), [#765](https://github.com/eduralph/pdca-harness/issues/765), [#1048](https://github.com/eduralph/pdca-harness/issues/1048) |
| [0008](draft/0008-per-role-os-users.md) | Per-role OS users for the loop (driver / gate / leaf split) | draft | [#1198](https://github.com/eduralph/pdca-harness/issues/1198) |
| [0009](draft/0009-installable-package.md) | Ship pdca-harness as a PyPI package by default, with Copier rendering as an explicit eject | draft | [#1118](https://github.com/eduralph/pdca-harness/issues/1118) |
| [0010](draft/0010-installable-package-instance.md) | The instance surface of a packaged pdca-harness | draft | [#1118](https://github.com/eduralph/pdca-harness/issues/1118) |

The Tracking column names the issue a proposal was written under. For 0005, 0006, 0009 and
0010 that issue is closed (#969, #960, #1118): it asked for the draft, and the draft exists.
These four are still drafts, and no open issue tracks their acceptance.

## Decisions taken at acceptance

Recorded here because accepted proposals are not edited:

- **Cost is measured in tokens, not dollars.** Wherever 0001 and 0002 say "cost", "dollars",
  `total_cost_usd` or `max_budget_usd`, the accepted reading is token counts (input, output,
  cache read, cache write) and a `max_tokens` budget. See #711.
- **Instances are not pinned.** 0002's "instances stay pinned at v0.59 until the step-1
  renderer passes golden tests" is not adopted; instances keep following `main` (ADR-0016).
- **The §6 parser bugs** #606, #608, #634 and #644 moved to 0.62 to land with step 1; #642
  stays in 0.61.

## Changes since acceptance

- **The milestones of 0002's sequencing table no longer hold** (2026-12-08). 0.61 became
  security and evidence provenance, and steps 1 and 2 (#712, #711) moved to 0.70. The §6
  parser bugs no longer wait for step 1: #606 is on 0.61.5, #608 and #634 on 0.61.6, #644
  on 0.63. The steps, their dependencies and their exit gates are unchanged; the current
  order is in [architecture §9](../architecture/09-build-order-and-roadmap.md).
- **Steps 1, 2 and 4 moved again** (2026-12-17). Steps 1 and 2 (#712, #711) are back on
  0.61, and step 4 (#713) moved from 0.70 to 0.67, where it lands before step 5. Every step
  is again at or after the steps it needs.

## Candidates

Documents written elsewhere that belong here once someone moves them: wyrd-pdca's
oversized-slices report (2026-07-31), its backlog-reversal proposal (2026-09-11), and the
restructure outline in #505.
