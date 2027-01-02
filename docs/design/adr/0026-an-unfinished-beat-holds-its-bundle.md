---
created: 27.12.2026 12:00
type: adr
status: Proposed
tags:
  - adr
  - orchestration
---
# 0026. A bundle whose files changed while a beat was left unfinished in it is held, by a record beside it, until a human releases it

## Context

ADR-0003 derives a bundle's state from its files, so whoever writes the files decides the
state. Four times in a cycle a process that is not the driver can write them: a Do's builder, a
sizer pass, the rows of a gate run and a sign-off session. The driver compares the bundle before
and after each, and undoes or refuses what it finds (#976, #918, #909, and ADR-0025 for §9).

It holds that comparison in memory. When the driver dies in between (an out-of-memory kill, a
closed terminal), nothing on disk says a comparison was owed, and the next command reads what was
planted as the bundle's state: a planted accept reads as if a human had given it. The same
happens after a refusal that names a change the driver could not undo, since the refusal holds
for that run only.

ADR-0003 also promises that any crash is resumable by running the command again. Most crashes
change nothing they should not, so a hold after every one would break that promise for no gain.

## Decision

From the moment such a process is started until the driver's own comparison afterwards is made
and clean, the bundle's files are not evidence, in that run or any later one. We call that time a
window.

- Just before the driver starts one of the four, it writes one small record for the bundle under
  `<bundle root>/.unfinished-beats/`: which of the four it is, the kind and content digest of
  each entry that comparison covers (for a sign-off session, of §9), and what on the way to one
  of them is no directory. A link is recorded with what is read through it, so a change there
  holds the bundle too, although the driver's own comparison sees only the link. A directory
  which that comparison does not look into, as when the brief names one as the test, is recorded
  by its kind alone, since a test runner may write in it. If the record cannot be written, the
  process is not started.
- Once the comparison is done and the bundle reads as recorded again, the driver removes the
  record, before it writes that beat's own evidence. Otherwise the record stays.
- While the run that opened a window lives, the window is that run's business, and everyone else
  reads the bundle as before. That is told by a lock the OS drops when the run dies, never by a
  process id.
- A record whose window no live run has open is compared with the bundle whenever its state is
  asked. If anything differs, or that cannot be told, the bundle reads `HELD`: no command drives it
  on, publishes, reverts, splits or cleans it up, and each says which files differ. A file differs
  too when something on the way to it in the bundle is no longer a directory. Through a link there
  it may read as before, but what it reads next is decided elsewhere. A record that cannot be read,
  or is of another version, holds its bundle too.
- If nothing differs, the bundle is not held. The first command that goes on to write to it
  removes the record, right before that write, and judges it once more as it does. A command
  that refuses, fails or finds nothing to do leaves the record: what the dead run started may
  still be running, and only the record shows what it writes next. For the same reason a beat
  that starts one of the four again keeps the old record until its own takes its place.
- A held bundle that the operator named fails the command, and `pdca flow` then drives none of the
  ids it was given. One that a run only comes across is named and left out. That is the drive
  claim's rule. While one is held, merge and none mode refuse a base that they judge by the other
  bundles' publish records.
- A line that stops one bundle for another that is held says how to release that one, by its path
  under the bundle root. It can be an archived one, which most commands do not find by its id.
- Before a step on the host that cannot be undone, a command judges the bundle once more and shows
  that the record can go; it removes it only once the step has worked. What it sends to the host
  after that, it has read before: of the two texts of a contribution, those that passed the
  contribution check. If the bundle is held by then, the command still writes its own record of the
  step (`publish.json`, `revert.json`), and says that the step is done and that this file is the
  driver's own. It puts that file in the place of what stands there, so a link that a row left does
  not lead it into another bundle. If it cannot be written, the line holds its content. Where a
  later step of the command fails, it is to be run again, so the record stays: if `publish` has
  pushed but could open no PR, only its `publish.json` is left out from then on.
- A command can have to write to the bundle before such a step. `publish` drafts or corrects the
  two texts of the contribution. Merge mode writes the remarks of a PR it does not merge, and marks
  the PR it is about to merge. The record stays, and leaves those files out from then on. So a later
  change to one of them alone does not hold the bundle, and the command goes by what it read of
  them before.
- Known limit: the next command does not notice such a change. If the first one failed, the next
  acts on what stands in those files by then, whoever wrote it: after a failed merge attempt, or
  a `publish` that could open no PR, on `publish.json`, which names the PR that merge mode merges
  and `revert` closes; after a failed `publish`, on the two texts, which it sends if they pass the
  contribution check. To notice it, the record would have to keep a digest of what the driver
  wrote instead of leaving the file out. That changes the record's format, and is left open.
- `pdca flow` looks at each of its bundles once more as it ends, since what a killed run started can
  write at any time. One that is held by then fails the run, and is named with its way out.
- A command that goes on with several bundles or with none removes all their records or none: it
  first makes sure that each can go, and names every one that cannot. Commands that remove or
  rewrite a leftover record take turns, by a lock that no reader asks for: else one could write
  back what another had just removed, and hold a bundle that was accepted meanwhile.
- The Plan session of a CSV batch picks its bundles itself and has no window of its own. So the
  records that hold nothing go before it starts, all but those of a finished bundle and of one
  that another live run drives. If one cannot be removed, the session is not started, and the
  others stay.
- The record shows what differs, not who changed it. So an operator's own edit beside a leftover
  record (a box ticked in `SUMMARY.md`, a `brief.md` revised before its Do) holds the bundle, as
  a row's would. The way out is then to delete the record, since putting the file back undoes
  the edit, and the line for a held bundle says so. A command that leaves the operator open §6
  rows to tick, C6's refusal of an accept above all, names a leftover record with them and says
  to delete it before the edit.
- The record is found by the bundle's path under the bundle root, so an instance that is renamed
  or mounted elsewhere keeps its holds. A bundle swapped for a link is held.
- A human releases it: by putting the named files right, or by deleting the record, which
  accepts the bundle as it stands.

A bundle's state stays a pure function of its files (ADR-0003). The record says only whether
those files may be read as evidence yet, never which state they mean. This adds to ADR-0003 and
does not supersede it. A crash stays resumable by re-running, except when a file changed in an
open window: a human must then release the bundle.

The record belongs to one host, like a drive claim. It is no part of the flight claim ADR-0022
proposes, and a clone of the instance repository has none.

It is built in four slices of #1287:

| Slice | What it brings |
|---|---|
| #1294 | The record, the window of a gate run (a settled round's too), and the hold in every command up to the accept |
| #1295 | The windows of a Do and of a sizer pass |
| #1296 | The window of a sign-off session |
| #1297 | The hold in the commands after the accept, in `pdca split` and in `pdca init-issue`, and what `flow` says of held bundles and of those that wait for them |

Rejected:

- **A marker inside the bundle.** The process being watched can delete it, even by accident.
- **A signal handler that cleans up.** SIGKILL and the out-of-memory killer run none.
- **Holding on any leftover record, without comparing.** Every crash would then need a human.
- **Taking a changed `SUMMARY.md` or `brief.md` for the operator's edit.** A row can tick a §6 box
  or rewrite a brief as well, and that is what the record is there to catch.
- **Removing the record as C6 refuses, so that the operator can edit.** What the dead run started
  may still be running then, and what it plants next would read as evidence.
- **A digest of all evidence the driver writes.** It would also cover a write made after the last
  comparison, but every place the driver writes evidence would have to keep it, and it needs
  rules for a human's own edits and for bundles that have none. ADR-0027 builds one
  on this record, for the files that decide the state (#1289).

## Consequences

With a window in place, what a killed driver leaves in a bundle can no longer be taken for its
state without a human having looked. An ordinary crash still needs nothing but the same command
again.

A bundle that read `BUILT` or `COMPLETE` after a killed driver can now read `HELD`. So can one
whose `SUMMARY.md` or `brief.md` the operator edited after a gate run was killed, since that edit
cannot be told from a row's. The same goes for a Do and its builder.

Every reader of a bundle's state now depends on one file outside the bundle. Code that writes
to a bundle must first settle a leftover record, or what it writes will later read as a change
made in that window. Forgetting that holds a bundle for nothing; it never releases one. A new
command that acts on a bundle has to ask for the hold itself as well.

One held bundle can stop work on others: a `pdca flow` that names it, and every publish in merge
or none mode. That is on purpose, and ends when a human releases the bundle.

These stay open: a process that writes after the driver's last comparison, to a file that the
digests of ADR-0027 do not cover. While the driver lives, only one that detached itself can. After a SIGKILL it is any process the driver had
started, since nothing stops it: once a re-run has made its own comparison, only those digests show what
the old one still writes. So the line for a held bundle tells the operator to make sure that it has
ended before they release the bundle or re-run. Also open: a write into a bundle other than the
one the process was started for; a gate row that finds the record and rewrites or removes it, as
rows run as the driver's own user; who really approved a tick or a decision a session wrote; and
the leaves the driver makes no such comparison around (the planner, the reviewers and the
publisher).
