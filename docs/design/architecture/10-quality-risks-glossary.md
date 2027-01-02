---
created: 15.10.2026
type: architecture
status: living
tags:
  - architecture
---
# 10–13. Quality, risks, glossary, and testing strategy

> Living document. Combines arc42 sections 10 (quality scenarios), 11 (risks and technical
> debt) and 12 (glossary), plus the testing strategy (section 13). Figures marked "review" are
> from [proposal 0001](../proposals/accepted/0001-approach-review-2026-10.md) (2026-10-15);
> the others are from `main` @ `02a45db` (2026-12-25). Open questions are marked **[OPEN]**
> inline.

## 10. Quality scenarios

| # | Goal | Scenario | Expected response |
|---|------|----------|-------------------|
| Q1 | Integrity of the accept | A leaf writes `- Outcome: accepted` into §9 | Refused; the bundle stays AWAITING_SIGNOFF. A builder's or a sizer's write into the bundle is caught since 0.60, with the limits Q8 gives. §9 is put back once the sign-off session ends, so what it writes there never decides state (ADR-0025, #710). If the driver is killed during the session, or during a gate run whose row planted an accept, the bundle reads `HELD` and no command goes on with it until a human releases it (ADR-0026, #1294 to #1297). So it does if a process writes the accept after the driver's last comparison, unless that process also edits the driver's digests (ADR-0027, #1289). |
| Q2 | Integrity of the accept | The human records `accept` while one §6 row is open | Refused by C6 with the open rows listed. |
| Q3 | Independent review | Builder and reviewer resolve to the same vendor | Refused by `doctor`, or a recorded exemption (`[leaves.reviewer] same_family_reason`) makes it a warning; either way each such Check adds a §6 note (#710). |
| Q4 | Resumability | `^C` during a wave; the command is re-run | Every bundle resumes from its files; nothing is redone that has an artifact. |
| Q5 | Maintainer attention | A bundle reaches sign-off | Every §6 row needs a person; the ritual rate is reported. **[OPEN]** #712. |
| Q6 | Cost awareness | Act reviews a window of bundles | Tokens per bundle and per round are reported. **[OPEN]** #711, #718. |
| Q7 | Fail closed | A run finishes every bundle but held one off its line, one accepted fix reached no PR, or a bundle was held before it was built | Exit 3, with one line per held bundle naming the cause and the way out (#693, #926). **[OPEN]** a leaf that exits 0 without its artifact is not a typed failure yet (#714). |
| Q8 | Integrity of the accept | A builder writes `check-gates.json` and an accepted `SUMMARY.md` | In its output directory they are ignored: only Do's files are copied in, and the Do goes on. In the bundle itself the build is refused (#976), and the files are not cleaned up: the bundle reads `HELD` for every command until a human moves them out, or deletes the record that holds it (ADR-0026). The same goes if the driver is killed before it has looked. |
| Q9 | Integrity of the accept | A build rewrites `brief.md` or clears a finding in the bundle | The Do is refused and every bundle input is put back as it was (#920). |
| Q10 | Fail closed | A required gate times out or declares it cannot run its check | `overall` is `unverifiable`, never `pass`, unless another gating row failed (#1060). A gate whose command cannot start is a `fail`. When the cause is `[gates] runner` (unset, not on `PATH`, or a file that is missing or not executable, looked up from the instance root in every gate path), the row says so, and the wave stop, the carry and publish call it a configuration error, not a finding about the code under test, when nothing failed for another reason (#1293). |
| Q11 | Independent review | The reviewer re-runs the contribution's code on the operator's machine | A sandboxed command of a claude or codex Check leaf cannot read the forge, SSH, cloud or registry logins its policy names; a leaf the policy cannot be put on does not run (#935, #936, #981). A Check leaf of a family the harness has no policy for (gemini, a custom one) runs only where the operator recorded why, and §6 then says it ran unconfined (#982). |
| Q12 | Integrity of the accept | The maintainer merges one PR of a stacked batch | For a bundle on a base of its own, only that PR's own work and the work it declares lands on the base (#727). A PR at a seam carries the run's whole line and is merged after the PRs under it. |

Q7 and Q10 name a strategy, not a goal: failing closed ([§4.2](04-solution-strategy.md#42-key-strategies))
serves goal 1, so that nothing unfinished or unjudged reads as done. **[OPEN]** Goal 5,
adaptability, has no scenario yet.

## 11. Risks and technical debt

| # | Risk or debt | Evidence | Addressed by |
|---|---|---|---|
| R1 | Accept-path holes on the interactive path | Closed: a §9 the sign-off session edits is put back (ADR-0025), and `doctor` and §6 check the vendor rule (#710). The third hole of the review, an unconfined claude builder, closed in 0.60 (#1054) | #710 (0.61) |
| R2 | Check produces ritual | `Confidence: medium` hardcoded (`assemble.py:708`); ~30% of 1,263 §6 rows can never be cleared by a leaf (review) | #717, step 1 (#712) |
| R3 | No cost or time bound on leaves | `_invoke` passes no timeout (`leaves.py:1023`); a memory bound exists (#420) but no token record anywhere | step 2 (#711) |
| R4 | Scope and weight | 49,128 driver lines, up from 28,046 at the review; `leaves.py` 8,254, with another 4,193 in the three modules #1059 split out of it; `flow.py` 5,601; `integrate.py` 3,371; cyclic imports; two drivers | steps 2–4; #1219, #1220, #1221 |
| R5 | State lives in model-authored Markdown | Every accept-path reader parses prose; #527/#606/#634/#642 recur | step 1 (#712), #607 |
| R6 | Size is the dominant cost and its controls are soft | Patches over 250 KB take a median of 8.5 rounds; a split child outgrew its parent (review) | step 5 (#714) |
| R7 | Contain-and-degrade hides failures | `flow._isolate` (`flow.py:55`) still swallows an exception into a log line; holds are named and exit 3 since 0.60, but outcomes are not typed | step 5 (#714) |
| R8 | Narrow calibration base | Sizing weights from 86 bundles of one Rust project (review) | autobook and nl-shell data |
| R9 | Instance patches drift from upstream | wyrd carries ~2,300 lines of local `src/` patches (review) | 0.61.1 upstreams the proven ones; step 5 `pdca_ext/` (#714) |
| R10 | Confinement differs per vendor | The harness confines a claude builder, a claude Check leaf and a claude publisher itself; a codex Check leaf runs in the vendor's sandbox under the harness's policy, tried before each spawn; a codex builder and a gemini builder rest on the vendor's sandbox; a Check leaf of any other family is refused, or runs unconfined on a recorded reason and §6 says so (#982); a publisher of any other family runs unconfined and publish says so (#929); the other interactive leaves have none | #551 (0.70) |
| R11 | Evidence has no provenance | File ownership is enforced around Do, the sizer, the gate rows and, for §9, the sign-off session, also after a killed driver (ADR-0026). Digests of the files that decide the state catch a write after the last comparison (ADR-0027). Known limit: a gate row runs as the driver's own user, so it can edit the record or the digests and have a planted accept believed. Open: a write into another bundle, and who approved a tick or a decision | #1331 and #1332 for the open ones; the limit needs confined gate rows, which have no issue yet |
| R12 | A moving `main` | A base is a fresh fetch, so a mid-run commit enters a dependent's base and holds depend on timing | proposal 0007, ADR-0023 (proposed), #765 (0.62) |
| R13 | Stack mode is large and stated in prose | Its rules fill most of `docs/07` "Waves in execution"; each 0.60 fix added a case | step 6 (#715) |

## 12. Glossary

| Term | Meaning |
|---|---|
| Beat | One of Plan, Do, Check, Act. There are exactly four. |
| Step | A stage within a beat. Check has four: gates, review, sign-off, publish. |
| Bundle | One contribution's directory, `results/issue_<id>/`; its files are its state. |
| Leaf | A point where a model runs inside a beat. Six are standard (planner, builder, reviewer, sign-off, publisher, act; act runs at its cadence, not once per cycle); the sizer, the splitter and the two advisory pools are optional. |
| Brief | `brief.md`, the spec every later step is measured against. |
| Evidence owner | The one beat allowed to write a given bundle file (`state.EVIDENCE_OWNERS`). |
| Output directory | Where one Do's builder writes, in `<instance>.pdca-do/`, outside the bundle and the worktree (`$PDCA_DO_OUTPUT`). |
| Copy-in | The driver copying Do's files from the output directory into the bundle. |
| Put-back | The driver restoring a bundle input a build changed or removed. |
| Seeded policy | The sandbox settings the driver writes for a leaf and reads back before it starts. |
| §6 NEEDS-HUMAN | The checklist in `SUMMARY.md` of items only a person can clear. |
| §9 | The sign-off section of `SUMMARY.md` holding the decision. |
| C6 | The accept guard: no `accept` while a §6 row is open. |
| C4 | The per-fix red→green gate: the test fails without the fix and passes with it. |
| Disposition | The §9 outcome: accepted, merged-wider, iterated-to-Do, iterated-to-Plan, discontinued. |
| Wave | A set of bundles with no declared edges between them, run together. |
| Wave mode | How one wave's accepted work reaches the next: `stack`, `merge` or `none`. |
| Lane | A parallel worker running one bundle at a time, in its own worktree. |
| Integration line | `pdca-integration/<base>-r<key>`, the branch stack mode folds accepted waves onto. |
| Fold | Merging a wave's published branches onto the integration line. |
| Per-bundle base | `<line>-b<id>`: the target base plus only the branches a bundle declares; what a stack-mode dependent is built on. |
| Seam | An edge that keeps a bundle on the line instead of a base of its own: a carried prerequisite, an `Onto branch` member, a legacy `Stacks on`. |
| Carry | Putting an earlier run's finished prerequisite onto the line before wave 0. |
| Hold | Leaving one bundle, and what depends on it, out of the run's further work while the rest goes on. A bundle can be held after accept or before it is built. A run that held one exits 3, or 1 if another bundle failed. A bundle that reads `HELD` is held for every command, not one run: its files changed in a beat that was left unfinished. That ends when a human puts them right or deletes the record (ADR-0026). |
| Instance | A project rendered from the template. |
| Release candidate | `vX.Y.0-rcN`, a pre-release tagged on `release/X.Y` ahead of the final `vX.Y.0`. |
| Ritual rate | Share of §6 rows no leaf can clear (planned, #712). |

## 13. Testing strategy

- **Offline first.** Every leaf has a stub, so the whole state machine runs without a model;
  about 4,400 offline tests cover it.
- **Red before green.** A fix ships with a test that fails without it (ADR-0006); the same rule
  applies to harness changes made through pdca-pdca.
- **Real git, stubbed `gh`.** Integration-line, per-bundle base, carry and merge behaviour is
  tested against real repositories with a stubbed `gh`.
- **Real GitHub, by hand.** `tools/live/stack_mode_live.py` runs stack mode on a private
  sandbox repository with fixed patches in place of the model leaves. It is run after a
  change to stack mode, never in CI.
- **Template round-trip.** The root suite renders the template and runs `copier update` from
  the previous release on the same line.
- **Release candidates.** What a candidate turns up is fixed on the release branch and tagged
  as the next candidate; the final tag goes on the last candidate's commit.
- **[OPEN]** Most tests are coupled to module shapes rather than behaviour (about 122
  `subprocess`/`_invoke` patches at the review); step 2 moves them onto one fake runner, and
  step 1 adds golden-file tests against frozen bundles.
