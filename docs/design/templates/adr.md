---
created: <DD.MM.YYYY HH:MM>
type: adr
# status: Proposed, then Accepted; Superseded (with superseded-by: NNNN) when a later ADR
# replaces it. Keep comments off the status line: the immutability check reads the whole
# value.
status: Proposed
tags:
  - adr
---
# NNNN. Short title of the decision

<!-- ADRs are Nygard-style and append-only once Accepted: never edit an accepted
     record — supersede it with a new ADR that names it (`supersedes: NNNN`); the old
     file then gets the supersession stamp and nothing else (ADR-0019). Number the file
     NNNN-short-title.md with the next free number, and add a row to ../adr/README.md. -->

## Where this stands

While the ADR is Proposed: what of it is already in force (enforced by code or CI, or the
plan of record of an accepted proposal), since when and where, and what is not built yet.
"Nothing of this is built" is a valid answer. Bring the section up to date in the pull
request that accepts the ADR.

## Context

The forces at play: the problem, the constraints, and what makes this a genuine
decision rather than an obvious one. State the situation neutrally — what is true
regardless of the choice. Reference related decisions by number (e.g. ADR-0003)
in prose, not as links.

## Decision

The decision, in active voice — "We will …". Be specific about what is chosen
*and* what is rejected. Use RFC-2119 keywords (MUST / SHOULD / MAY) only when
this records a normative requirement an implementation must honour.

## Consequences

What becomes easier and what becomes harder as a result. The trade-offs
accepted, the follow-on work created, and what this commits the project to or
forecloses — including the cost of reversing it later.
