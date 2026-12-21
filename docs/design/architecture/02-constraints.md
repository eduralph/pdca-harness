---
created: 15.10.2026
type: architecture
status: living
tags:
  - architecture
---
# 2. Constraints

> Living document. What the design must work within; the decisions that follow from these are
> the ADRs. Open questions are marked **[OPEN]** inline.

## 2.1 Technical constraints

| Constraint | Source |
|---|---|
| Python ≥ 3.11, standard library only for the driver, with one exactly pinned exception: `bashwalker`, the STOP guard's shell reader | ADR-0024 |
| Distributed as a Copier template; instances update with `copier update` | ADR-0007 |
| Models are reached only through their CLIs (`claude`, `codex`, optionally `gemini`) as subprocesses | `families.py` |
| Tracker and PR operations go through `gh`; git operations through `git` | `doctor.py` checks both |
| A confined leaf runs in its vendor CLI's own sandbox. For Claude Code on Linux that needs `bubblewrap`, `socat` and nested user namespaces; a host that restricts those (Ubuntu 24.04 and later) needs the one-time, opt-in `sudo make sandbox-install` | `doctor.py`, #917, #950 |
| A leaf's memory bound is enforced through `systemd-run` on Linux and is skipped where the host cannot enforce it | `leaves.py`, #420 |
| Stack mode needs merge commits on the target: a squash or rebase merge puts a change on the base as new commits, not the ones its dependents carry | [`docs/07`](../../07-crosscutting.md#waves-in-execution), #626 |
| A rendered instance's `main` may be protected; the driver must not need to push to it | `pdca record` pr mode |

## 2.2 Organizational constraints

- One maintainer signs off every bundle; their attention is the scarce resource.
- Apache-2.0 with DCO sign-off on every commit (ADR-0002).
- The harness is developed with itself through the pdca-pdca instance, so a broken driver
  blocks its own fix. Changes therefore land as small strangler steps (ADR-0016).
- A release is a tag on `main`, or on its release branch once that exists. A release may
  start as candidates (`vX.Y.0-rcN`): the first one cuts `release/X.Y`, fixes for the
  candidate land there, and `main` moves on to the next version. Bug fixes for the latest
  release ship from its branch as patch tags ([README](../../../README.md#releases)).

## 2.3 Conventions

- Bundle state lives in files under `results/issue_<id>/` (ADR-0003).
- Every claim in a brief, review or design doc cites `path:line` on a stated commit.
- One logical change per PR; every change ships with a test or a stated reason why none is
  possible (`CONTRIBUTING.md`). Every PR names its issue, and `AGENTS.md` holds the review
  rubric both authors and reviewers work from.
- Diagrams are Mermaid source; no Obsidian `[[wikilinks]]` in `docs/` (checked by
  `docs/publishing/tools/lint_docs.py`).
- Accepted ADRs, accepted proposals and stable specs are frozen (`docs-immutability`); this
  folder is the part that is edited.
