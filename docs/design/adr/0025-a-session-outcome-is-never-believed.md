---
created: 23.12.2026 12:00
type: adr
status: Proposed
tags:
  - adr
  - check
  - signoff
---
# 0025. An outcome a sign-off session leaves in §9 is never believed; only `signoff.record`, after C6, changes a bundle's state

## Where this stands

In force since 2026-12-24 (#710). The driver reads §9 of each bundle before a sign-off
session, single-issue or batch, and puts it back when the session ends
(`flow._signoff_before`, `flow._put_back_signoff` in `template/src/pdca_harness/flow.py`).
`template/tests/test_signoff_session_outcome.py` holds the cases. What is still open is
listed under Consequences.

## Context

ADR-0004 makes `signoff.record` the one writer of `SUMMARY.md` §9, behind the C6 accept-guard,
and ADR-0003 derives a bundle's state from its files, so `state.state` reads COMPLETE straight
from §9's text. The interactive sign-off session holds `Edit`, `Write` and `Bash` on the
bundle, and it must: its contract is to tick §6 rows with the human and to write
`signoff-decision`. Nothing checked §9 once the session ended. A session that wrote
`- Outcome: accepted` with a §6 row still open left the bundle COMPLETE, and the flow then
published it (#710).

ADR-0004's "Known gap" and proposal 0001 (improvement 3) expected a hook on `Edit`/`Write` to
close this.

## Decision

We will not rely on blocking the session's writes. An outcome a sign-off session leaves in §9
is never believed; only one recorded by `signoff.record`, after C6, changes a bundle's state.

- When a sign-off session ends, single-issue or batch, however it ends (a raise or `^C`
  included), the driver puts §9's own lines back as they were before it. The §6 ticks, the row
  notes and the §10 lines the session wrote are kept. The decision it left in
  `signoff-decision` is then applied as before: refused by C6 while a §6 row is open, recorded
  by `signoff.record` otherwise.
- Every outcome token is treated alike. So is an outcome recorded by `pdca signoff` from
  another shell while the session is open: it cannot be told apart from one the session wrote.
  The driver's stderr line names the bundle, says the outcome was not the driver's, and says to
  sign off again.
- If the driver cannot show that §9 reads as it did before the session (§9 was removed or
  doubled, it no longer stands between the headings it stood between, or the write fails), it
  moves `SUMMARY.md` aside so the bundle reassembles. If that fails too, the run holds the
  bundle: it applies no decision to it and does not publish, fold or accept it. It does not
  report success, and stderr names the file to repair. The record written before the session
  stays, so later runs hold the bundle too (ADR-0026). If the run saw that §9 is all that is
  wrong, they do so until §9 reads as it did before the session. If not, the run notes in the
  record that the file was not put right, and they do so whatever §9 reads. In both cases, moving
  `SUMMARY.md` away or deleting the record releases the bundle.
- One rule says which §9 is the driver's own: read as Markdown from the `## 6.` heading on, the
  only one that no code fence or HTML comment quotes. The comparison above, `state.state`,
  `signoff.record` and every later reader of an outcome, a signer or a sign-off date take it from
  there. So a §9 quoted in a note, or pasted with a review, is not it. When that leaves none or
  several, or a fence too many may have turned the quotes around, there is no outcome.
- C6 counts the rows of §6, not a box in an example there, unless §6 leaves a fence or comment
  open: then every open box in it counts. A row that was open before the session, and that the
  session only moved out of C6's sight, is opened again. If that fails, the bundle goes the same
  way as one whose §9 could not be put back.

Bundle state stays a pure function of the files present and §9 (ADR-0003): what is made right is
§9 on disk. The one side record `state.state` consults, ADR-0026's, says only whether a bundle's
files may be read as evidence yet, never which state they mean.

This adds to ADR-0004 and does not supersede it: its decision (one writer of §9, C6) is what this
enforces. Only the mechanism its "Known gap" named is replaced.

Rejected: that hook, or deny rules, on `SUMMARY.md` and `signoff-decision`. They bind neither the
session's `Bash` nor a non-claude session, and blocking those files would stop sign-off itself.

## Consequences

A sign-off session can no longer decide a bundle's state by editing §9, whatever tool or vendor
it uses. Sign-off works as before: the session ticks §6 and writes its decision.

A `pdca signoff` from another shell during a session is undone and must be repeated.

ADR-0026 closes two gaps that this decision alone left open (#1296): a driver killed outright
(SIGKILL), or interrupted once more, before it has put §9 back; and a bundle directory the driver
can neither write nor move a file in, where a later run read the outcome from disk. In both, the
record written before the session holds the bundle.

These stay open (#854): an open §6 row that the session moved out of C6's sight, if the driver was
killed before it could open that again, as the record of a run that died covers §9 alone; a process
the session leaves running, which writes §9 after the driver has put it back, or after a later
command has settled the record (#1289); a bundle the session was not opened for; and who really
approved a tick or a decision the session wrote.
