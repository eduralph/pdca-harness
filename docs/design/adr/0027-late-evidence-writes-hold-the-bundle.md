---
created: 02.01.2027 12:00
type: adr
status: Proposed
tags:
  - adr
  - orchestration
---
# 0027. Evidence that reads otherwise than the driver's digest of it holds the bundle; gate rows that edit the digests are a known limit

## Context

ADR-0003 derives a bundle's state from its files. ADR-0026 covers a write made while a comparison
by the driver is still owed. It does not cover one made after the last comparison, and three ways
lead there (#1289): a gate row's or a session's process that left its process group, so the driver
did not end it; an ordinary row that outlived a killed driver, once a re-run had compared and gone
on; and such a row that changes `patch.diff` after a `publish` that worked. In the first two a
planted accept read `COMPLETE`. In the third the next `publish` pushed the row's patch.

A human edits a bundle too: ticks and notes in §6, `brief.md`, a file taken away. That has to go on
working with no extra step. So do bundles of an older harness, or of a clone.

## Decision

We will keep, outside the bundle, a digest of each file that decides a bundle's state, as the driver
wrote it or took it in. A file that appeared, or reads otherwise, holds the bundle as an unfinished
beat does (ADR-0026).

- **Which files.** `patch.diff`, `close-disposition` and `check-gates.json` whole. Of `SUMMARY.md`,
  that the driver put one there, and §9 once it has an outcome.
- **One writer.** Every write of one of these files goes through one module (`evidence.py`). The
  digest is of what the driver has in hand, not of what it finds on disk afterwards; of a
  builder's patch, what Do copied in. A write changes the digest of its own file alone. It notes the new digest beside the old one before it writes, so a driver killed in between
  holds nothing.
- **One reader.** The digests are compared where ADR-0026's record is asked, so every command that
  respects the one respects the other. They are also compared while another run has a beat open on
  the bundle, as that run does not answer for what an earlier beat left behind.
- **No self-heal.** Nothing but a write by the driver changes a digest. The bundle is released by
  putting the file right, or by deleting the digests, which accepts it as it stands.
- **When they are made.** As the driver first starts a process of ADR-0026 on the bundle, from what
  is there then. Without digests a bundle reads as its files say.
- **A file that is gone** never holds: its beat is done again. Its digest is then dropped, so an
  archived file that is put back does. An iterate drops the digests before it moves the files: a
  driver killed in between leaves the bundle held, which is the safe side.
- **One release.** Where a human deletes ADR-0026's record to accept the bundle, the digests made
  before that count for nothing, and are made again.

**Known limit.** Gate rows run as the driver's own user. One that looks for the digests can rewrite
or delete them, and plant an accept that is then believed. We do not close that here. No place on
the host is out of reach of a process of the same user, and a key to sign the digests with would be
as readable as they are. Only confined gate rows, or rows under another user (proposal 0008), close
it. Until the maintainer accepts this ADR, that risk is not accepted.

Rejected:

- **Digests of all evidence.** The reviews, notes and logs decide no state, and a late process can
  write the same text into `SUMMARY.md`, where a human's notes must stay free. `publish.json` is
  left out because the driver itself tells the operator to put a PR's URL there.
- **Recording the process group of what was started, and waiting for it.** A process that left the
  group is not found, and that is the first of the three ways.
- **A digest inside the bundle.** What writes the bundle can write it as well, even by accident.
- **Taking the digest from disk at the end of each command.** One place instead of several, but it
  takes in what was planted just before.

## Consequences

The three ways no longer lead to a believed accept or a pushed patch, unless the process also edits
the digests. This stops a stray process and a simple forger, not one written against the harness.

An operator who edits `patch.diff`, or types an outcome into §9, has to delete the digests, or to
use `pdca signoff`. So has one who pulls a bundle that changed on another host over one with digests
on this host.

New code that writes one of the four files has to go through `evidence.py`. Forgetting that holds a
bundle for nothing; it never releases one.

These stay open: a late write to any other file, `publish.json` and `stack-base` among them; a write
into another bundle (#1331); and who made a tick or a decision (#1332).
