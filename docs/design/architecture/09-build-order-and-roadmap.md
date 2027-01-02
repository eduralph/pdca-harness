---
created: 15.10.2026
type: architecture
status: living
tags:
  - architecture
---
# 9. Build order and roadmap

> Living document. What is built next and in what order, read from the GitHub milestones as
> of 2026-12-26. [Proposal 0002](../proposals/accepted/0002-target-architecture.md) holds the
> target architecture and the detail of each migration step. Open questions are marked
> **[OPEN]** inline.

## 9.1 Two tracks

Work runs on two tracks, and the roadmap is the order of the first one.

- **Milestones** carry what instances need next: fixes and features, grouped by theme. They
  ship in number order.
- **The migration** to the target architecture is six structural steps (ADR-0016). Each step
  sits in a milestone, opens with its ADR and is done when its exit gate is met.

The plan of 2026-10-15 opened one migration step with each of 0.61, 0.62, 0.64, 0.67 and
0.70. On 2026-12-08, when 0.61 became security and evidence provenance, steps 1 and 2 moved
to 0.70. On 2026-12-17 they came back to 0.61, and step 4 moved from 0.70 to 0.67, so every
step again sits at or after the steps it needs ([§9.4](#94-the-migration)).

## 9.2 Where 0.60 stands

`v0.60.0` was tagged on 2026-12-13 and milestone 0.60.0 is closed. `release/0.60` carries
its patch releases; `main` is on 0.61. What 0.60 changed:

- **Stack mode.** The cluster proposal 0002 listed (#625–#630, #653, #654, #671–#673,
  #693–#695) is closed, except #627 and #628, which moved to 0.63 and 0.62. The invariants
  those fixes settled are in
  [§8.8](08-crosscutting-concepts.md#88-waves-lanes-and-integration-lines).
- **The builder as code under review.** The #977 chain closed the hole a builder could use to
  mark its own work checked ([§8.10](08-crosscutting-concepts.md#810-security)).
- **Holds instead of stopped runs**, with exit 3 for a run that held something (#693, #926).
- **`wave_mode = "none"`**, release candidates and release branches, and the design
  documentation itself.

It opened no migration step. One clause of step 5's exit gate is met all the same: `pdca
flow` exits non-zero when it held a bundle.

0.61 is half done (33 issues closed, 33 open). Closed so far: a sign-off session's §9 is
never believed (#710, ADR-0025); a builder's or a gate row's write into the bundle is
refused (#854, through #976 and #909); the publisher works without the forge and git logins
and publish refuses a checkout its session changed (#853, #933); the STOP guard reads shell
lines with a parser and holds `gh` to an allow-list (#957, #898); a codex Check leaf
is kept from credentials (#981); prior art is settled at Plan (#575); and the safety and
confinement code left `leaves.py` (#1059). `leaves.py` is at 8,254 lines against step 3's
exit gate of 800, and `flow.py` at 5,601.

## 9.3 The milestones

```mermaid
flowchart LR
    M60["0.60<br/>shipped"]
    M61["0.61<br/>security and<br/>evidence provenance,<br/>steps 1 and 2"]
    M61x["0.61.1 – 0.61.6<br/>wyrd upstreaming,<br/>follow-ups"]
    M62["0.62<br/>orchestration"]
    M63["0.63<br/>run robustness,<br/>setup, guards"]
    MUX["0.64 – 0.66<br/>the human side,<br/>step 3"]
    M67["0.67<br/>flow intake<br/>and scope,<br/>steps 4 and 5"]
    M68["0.68<br/>publish targets,<br/>multi-repo"]
    M70["0.70<br/>design release,<br/>step 6"]
    M60 --> M61 --> M61x --> M62 --> M63 --> MUX --> M67 --> M68 --> M70
```

| Milestone | Theme | What it delivers | Why it is where it is |
|---|---|---|---|
| 0.60 | Shipped | `v0.60.0`; bug fixes for it ship from `release/0.60` as patch tags | Closed |
| 0.61 | Security and evidence provenance | Evidence that a run was killed over, or could not put right, holds its bundle for every command (#1287, ADR-0026; #854 before it is closed); what a claude publisher runs and reads gets no variable of the operator's but a few, and none of the named credential files (#929); a codex Check leaf is confined (#981), and one the harness cannot confine is refused, or §6 says it ran unconfined (#982); the prior-art check moves from Check to Plan (#575); the sign-off model cannot write §9 (#710); `leaves.py` is split (#1059); migration steps 1 and 2 (#712, #711) | Quality goal 1; risks R1, R10, R11; the migration starts here |
| 0.61.1 | Upstream what wyrd-pdca proved | Settled-round gates, the round delta for gate rows, concurrent Check leaves, leaf prompts in configurable files, logic-based size advice | Risk R9 |
| 0.61.2 – 0.61.6 | Follow-ups | Lane, worktree and family follow-ups; put-back and advisory-leaf hygiene; integrate-refresh follow-ups; §6/§9 record correctness (#607, #606); hand-off, Act frontier and archive hygiene | Each follows a 0.60 fix |
| 0.62 | Orchestration | The base policy for a moving `main` (#1049, ADR-0023: pin per bundle, catch up at publish and fold); merge-mode remark rounds (#547); flow, merge and integrate bugs | Risks R12, R13 |
| 0.63 | Run robustness, setup and guards | Recovery after a crash, a kill or an out-of-memory (#509, #510); enforced drive claims and instance roots; reaping of leftover worktrees, refs and processes; `doctor` validating the whole instance; `driver_guard` (#471) | Quality goal 3; risk R7 |
| 0.64 | Reach the human remotely | Progress, blocked-on-you and abort notifications over Remote Control; migration step 3 (#716) | Quality goal 4 |
| 0.65 | Sign-off UX | A briefing card, framed §6 questions, closed answer spaces, the publisher continuing in the sign-off session | Quality goal 4 |
| 0.66 | Planner and interview UX | The planner interviews the human; `/interview` and `/abandon`; Do and Check timers | Quality goal 4 |
| 0.67 | Flow intake and scope | Caps on Plan-side intake, `flow --only` for a named chain, a tolerance band for the size backstop; batch selection and consolidation as Plan leaves (#698); migration steps 4 and 5 (#713, #714) | Risk R6 |
| 0.68 | Publish targets and multi-repo | Target checks before the checkout is touched, repo aliases, a configurable PR branch base, per-target trailer and rubric | Quality goal 5 |
| 0.70 | Design release | A shared role-prompt structure and output style, Act guidance and metrics (#718); the interactive-leaf sandbox (#551); migration step 6 (#715); the proposed work of [§9.6](#96-later) that has an issue | The migration ends here |

## 9.4 The migration

A strangler (ADR-0016): each step keeps the suite green, opens with its ADR, and is done only
when its exit gate is met. The arrows are the dependencies between steps.

```mermaid
flowchart LR
    S1["1 · Records + renderer<br/>#712"]
    S2["2 · LeafRunner seam<br/>#711"]
    S3["3 · Role extraction<br/>#716"]
    S4["4 · Pure machine<br/>#713"]
    S5["5 · Policies + outcomes<br/>#714"]
    S6["6 · Orchestration strategies<br/>#715"]
    S2 --> S3
    S1 --> S4
    S1 --> S5
    S4 --> S5
    S5 --> S6
```

| Step | Issue | Milestone | ADR | Exit gate |
|---|---|---|---|---|
| 1 Records + renderer (bundle-format spec first) | #712 | 0.61 | 0009 | No `_section_span`, `_OUTCOME_RE`, `_needs_human_rows` or `_FIELD_RE` call in the accept path. |
| 2 LeafRunner seam (budgets, token ledger) | #711 | 0.61 | 0010 | `leaves.py` has no direct `subprocess` use; every attempt has a token row. |
| 3 Role extraction | #716 | 0.64 | 0011 | `leaves.py` under 800 lines; reviewer verdicts arrive as schema-validated JSON. |
| 4 Pure machine | #713 | 0.67 | 0012 | `flow.flow` deleted; `_drive_and_act` under 120 lines. |
| 5 Policies + outcomes | #714 | 0.67 | 0013, 0014 | wyrd's local patches expressible as `pdca_ext/` policies; `pdca flow` exits non-zero on a held or failed bundle. |
| 6 Orchestration strategies | #715 | 0.70 | 0015 | Every open stack-mode issue closed by an invariant or reproduced by a generated case. |

Where the countable part of each gate stands today is in `tests/exit_gate_baseline.json`: the
uses of the four parsers (step 1) and of `subprocess` (step 2), the lines of `leaves.py`
(step 3) and of `_drive_and_act`, whether `flow.flow` exists (step 4), and the calls of
`_isolate` (step 5). `tests/test_exit_gates.py` fails when one gets worse, and holds a step
whose counts are met to its gate (#1226). Step 6 has nothing to count.

No step has opened; ADRs 0009–0015 are still planned. Steps 1 and 2 are on the current
milestone, and neither has its ADR yet, nor step 1 its bundle-format spec.

Every step's milestone is at or after those of the steps it needs. Step 3 (0.64) follows
step 2 (0.61). Steps 4 and 5 share 0.67, where step 4 lands first. Step 6 (0.70) follows
step 5. ADR-0016 still names the October milestones; of those, step 1's (0.62) and step 4's
(0.70) no longer hold. The strangler decision in it stands.

Proposal 0002 tied each milestone to a step and said what that asked of the milestone's
work. Three of those hold, and one is open:

- Each stack-mode fix writes its invariant down; they are the input to step 6
  ([§8.8](08-crosscutting-concepts.md#88-waves-lanes-and-integration-lines), and 0.62 adds
  to them).
- Crash-resume and signal deaths (#509, #510, now 0.63) are the first cut of the typed
  outcomes of step 5.
- The interactive-leaf work of 0.65 and 0.66 follows step 3 (0.64), as changes to a role's
  folder.
- **[OPEN]** The caps and size-signal tuning of 0.67 were to be `Policy` instances. The
  protocol is step 5, which is on the same milestone, after step 4. Nothing records whether
  it lands before them.

## 9.5 Where to start contributing

- The open 0.61 issues. The claude publisher's sandbox (#929), #710 (sign-off can write §9), the
  hold for an unfinished beat (#1287) and the refusal of an unconfined Check leaf (#982) are
  built; a publisher of another family is still unconfined, and what a claude one leaves in its
  bundle is not compared yet (#1335). A write after the driver's last comparison is still open
  (#1289, on no milestone yet).
- The follow-ups in 0.61.2 – 0.61.6: each names the 0.60 fix it follows.
- #717 (compute or drop `Confidence`) is self-contained.
- Read ADR-0003 to ADR-0006 before touching the accept path, and
  [`docs/04-do.md`](../../04-do.md#where-the-builder-writes-and-what-holds-do-back-issue-976)
  before touching what a builder may write.

## 9.6 Later

- A "lite" profile (brief, gates, red/green, one cross-vendor review, draft PR) for small
  projects — proposal 0001, improvement 9; not needed yet.
- Eval-gated prompt changes — improvement 7; waits for the token ledger of step 2.
- The bug track (ADR-0020, ADR-0021, spec bug-record/v1; #850) and flight claims across
  hosts (ADR-0022, #963): proposed, and parked on 0.70.
- The Act architecture review (proposal 0004, #904) and per-role OS users for the loop
  (proposal 0008, #1198, with the loop-host baseline it needs, #965): drafts, parked on
  0.70.
- Disposable job VMs, a least-privilege agent identity, and the harness as an
  installable package (proposals 0005, 0006, 0009 and 0010): drafts, on no milestone.
