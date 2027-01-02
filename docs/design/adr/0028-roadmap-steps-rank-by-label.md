---
created: 02.01.2027 12:00
type: adr
status: Proposed
tags:
  - adr
  - governance
  - triage
---
# 0028. Work the roadmap waits for is ranked by a label a maintainer sets, not by the defect table

## Where this stands

In force from the merge of the pull request that adds this record (#1225):
`.github/triage/triage_priority.py` reads the label (`LABEL_FLOORS`), and
`.github/triage/labels.json` defines it in a group the bot may create but not apply.

Not done by that merge: #711 and #712 were triaged before this rule and keep `priority:P2`
until a maintainer re-triages them. The bot does not do it, because it skips an issue that
already has a priority or its own triage comment.

## Context

ADR-0017 derives a priority from severity and reach. Its severity scale describes defects:
what goes wrong, and how badly. Structural work breaks nothing today, so it comes out as
`sev:minor` × `reach:common`, which is P2. Migration steps 1 and 2 (#712, #711) were both
ranked that way on 2026-10-23.

In the weeks that followed, the issues closed included 35 `sev:critical` and 41 `priority:P1`,
and each of those ranked above every P2 by construction. The two steps never came up, while
the modules they are meant to replace kept growing (the numbers are from #1225).

The table does what it was written for. What it cannot say is "other planned work waits for
this". Three facts limit how that can be added:

- The bot triages an issue once, when it is opened. At that point an issue normally has no
  milestone, and the bot never sets one (ADR-0017 section 4).
- Issue text is written by strangers, and the model that reads it must not be able to raise a
  priority on the text's word alone beyond what ADR-0017 already lets it classify.
- Which work the roadmap waits for is a planning decision. It is recorded in architecture §9,
  not in the issue's text.

## Decision

We will add one override to those of ADR-0017 section 3: **an issue with the label `roadmap`
gets at least P1.**

- **What the label means.** The issue is a step of the plan in architecture §9, and other
  planned work waits for it: a migration step that its milestone opens with, or one that later
  steps need. Useful structural work that nothing waits for does not get the label; the table
  ranks it.
- **Who sets it.** A person with triage rights. The bot MUST NOT add or remove it, the model
  MUST NOT be asked whether it applies, and the word "roadmap" in an issue's text counts for
  nothing. GitHub does not let an author without triage rights choose a label.
- **How it is applied.** In code, as a floor, after the table and after a deferred review
  finding's priority, like the security and decision-integrity floors. It never lowers a
  priority. Severity and reach are still set and keep their ADR-0017 meaning, so a step can
  read `sev:minor`, `reach:common`, `priority:P1`; the triage comment names this rule.
- **When severity or reach cannot be placed,** the issue gets `needs-triage` and no priority,
  as in ADR-0017.
- **What P1 means here.** The milestone still says when the work happens, and the label does
  not move it. Within its milestone, the step ranks with the P1 defects instead of behind them.
- **When the label changes while the bot is at work,** between its model call and its write, it
  writes nothing and logs a warning. The issue still has no priority, so an edit or a manual
  run triages it.
- **An issue that is already triaged** is not triaged again. Whoever adds the label to it, or
  takes it off, also corrects the `priority:*` label by hand, as ADR-0017 provides for any
  correction.

The rest of ADR-0017 stands.

We reject:

- **Ranking by the milestone.** It is just as deterministic, but the milestone is empty when
  the bot runs, so the rule would almost never apply. It would also lift every issue on the
  current milestone, not only the one the others wait for, and a priority would go stale
  whenever a milestone moved.
- **A list of issue numbers, or reading the table in architecture §9.4.** Both need a pull
  request for each change of plan, and the second makes the bot parse prose.
- **A flag the model sets,** as for security. The model sees only the issue's text, so the
  rank would rest on how the author describes the work, and anyone could ask for it.
- **New severity wording for structural work.** It would mix two questions, how bad a defect
  is and what the plan needs first, in one scale that ADR-0017 uses for risk.
- **A separate queue or a fixed share of capacity for the roadmap.** It needs a second order
  beside the priority and someone to keep it; the label can be replaced by it later.

## Consequences

A roadmap step can come up next to P1 defects, and the label says why it is there. The rule
costs no model call and can be read in one line of code.

It depends on a maintainer setting the label, best while opening the issue, since the bot looks
once. A forgotten label leaves the step at P2, as today. A label used too freely would push
real P1 defects back; the definition above and the small number of steps in §9.4 are the only
guard against that. P0 work still comes before a step, and the order among P1 issues stays the
maintainer's.

The rule exists here, in the script and in `labels.json`; the script's tests pin it. The
repositories that run a copy of the bot do not get the rule unless they want it: an empty
`LABEL_FLOORS` turns it off.

Undoing it means removing the label and its one entry in `LABEL_FLOORS`, and correcting the
priorities it set, which are the issues that carry the label.
