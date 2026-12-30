---
created: 16.12.2026 07:57
type: proposal
status: draft
author: Eduard Ralph
tracking-issue: https://github.com/eduralph/pdca-harness/issues/1118
tags:
  - proposal
  - distribution
---
# Proposal: The instance surface of a packaged pdca-harness

> Enhancement proposals (KEP/RFC-style) are how larger changes and milestone plans are
> proposed. Move this file from `draft/` to `accepted/` when accepted; an accepted proposal
> is never edited — a later proposal supersedes it, recorded in `../proposals/README.md`.
> If a decision is foundational rather than a change, it may instead warrant an ADR.

Code references (`path:line`) are to `main` @ `02a45db`. Architecture chapters, ADRs 0017
and later and other drafts are still edited, so they are cited by section, not by line.

## Motivation

Draft [0009](0009-installable-package.md) decides that pdca-harness ships as a PyPI package
by default, with a Copier render kept only as an explicit eject (0009, "Core decision").
This draft builds on that decision without re-deciding it. It settles items 1, 2, 3 and 6
of [#1118](https://github.com/eduralph/pdca-harness/issues/1118), which 0009 leaves to a
companion with one constraint each (0009, "Instance surface"):

- **What an instance holds.** A rendered instance is "two things in one tree: files the
  template owns and re-renders on every update, and files that are yours"
  (`docs/10-upgrading-an-instance.md:5-8`). Without the render, that line is drawn anew.
- **What replaces a fork.** Today a template-owned file is edited and marked
  `INSTANCE DELTA` (`docs/10-upgrading-an-instance.md:174-178`); wyrd carries about 2,300
  lines of such patches (`docs/design/adr/0007-copier-template-distribution.md:27-29`).
- **What replaces `copier update`'s three-way merge,** the way a new `pdca.toml` key or a
  changed agent reaches an instance today (`docs/10-upgrading-an-instance.md:47-58`).
- **How an instance moves:** pdca-pdca onto the package; wyrd-pdca stays rendered by choice.

## Design

The decisions below hold for a **package instance** (0009, "Core decision"); an ejected
instance keeps today's shape and `copier update` (0009, "Instance surface", item 6). One
rule runs through them: **a file that a model, a vendor CLI, a gate or a human reads at a
path inside the instance is written into the instance; code that only the package runs
ships inside it.** Claude Code discovers the agents on disk by walking up from its working
directory (`template/src/pdca_harness/leaf_confine.py:52-67`), and the inline families read
the role body at `agents/<name>.md` under the instance root
(`template/src/pdca_harness/leaves.py:208-215`).

### Item 1: extension points instead of forks

**Decision.** An instance adapts the harness without ejecting in three instance-owned ways:

- **Config** in `pdca.toml`, as vendor profiles already are: "an instance can override or
  extend any profile from `pdca.toml` via `[families.<name>]` tables"
  (`template/src/pdca_harness/families.py:10-16`; read at
  `template/src/pdca_harness/config.py:540-543`, `:988-989`).
- **Overlays**, instance-owned text the package composes with a shipped default it names.
  Three surfaces take one, and no other: *role bodies* (`template/agents/*.md.jinja`, which
  the Claude wrappers include, `template/.claude/agents/builder.md.jinja:25`); *artifact
  templates* (`templates/*.tpl`, which instances already extend by appending a field,
  `docs/10-upgrading-an-instance.md:225-229`); and *task prompts*, hard-coded in the driver
  today ([#1058](https://github.com/eduralph/pdca-harness/issues/1058); how these surfaces
  sit against that issue and migration step 3 is open question 11). An overlay **adds
  to** its default and **replaces** it only when it says so by name; `doctor` lists every
  replacement as a WARN row, since a replaced default stops following the package's
  version (`doctor --strict` escalates such a row: open question 9). Where the default is
  a package-owned file (a role body, the Claude wrapper that
  carries one, an artifact template), `pdca sync` writes the composed result, so the
  overlays are an input of what `sync` writes (item 2). A task prompt is no file: the
  driver composes its overlay when it builds the prompt.
- **Instance code and gate scripts**, already the instance's: `engine/` ("What's in here is
  yours", `template/engine/README.md.jinja:8-11`) and the toolchain hooks
  `scripts/bootstrap-tools.d/*.sh` (`template/scripts/bootstrap-tools.sh:12-13`,
  `:257-261`). Further code the driver loads for an instance, the planned `pdca_ext/`
  included (`docs/design/adr/0007-copier-template-distribution.md:29-30`), is held to
  0009's confinement row (0009, "Instance surface", item 1; open question 11).

**Not extension points (decided).** The guards are package-owned and take no overlay: the
STOP-discipline hook `builder_guard.py`, the `gh` shim that consults it
(`template/src/pdca_harness/guard.py:77`), and the interactive leaves' exit check
`handoff_guard.py` (`template/.claude/hooks/handoff_guard.py:2-10`). An instance hook is no
way round them: one in `.claude/settings.json` or `settings.local.json` already refuses Do
(`leaves.py:3662-3665`).

**Invariant.** An extension point never writes into the installed package (0009, "Instance
surface", item 1). `pdca sync` leaves the instance's config, overlays and code byte for
byte; an upgrade changes them only through a schema migration the operator runs (item 3).

**What still forces an eject (decided).** A change to the driver's control flow, state
machine, gate runner or guards; any edit to `src/pdca_harness/**`; a change to a
package-owned file or part that no overlay covers, such as a hook or `PCDA/`, that cannot
wait for an upstream release; and a platform where 0009 supports only the eject (0009,
"Fitness to purpose": macOS and native Windows).

### Item 2: the instance files, `pdca init`, `pdca sync` and the `doctor` drift check

**Decision.** `pdca init` creates an instance; `pdca sync` brings its package-owned files
in step with the installed package and the instance's inputs. Both run from the installed
package and write only instance assets shipped in its wheel (0009, "Instance surface",
item 2), filled in with the instance's answers and composed with its overlays. The driver
never writes a package-owned file itself: an upgrade, a changed answer or a changed overlay
reaches those files only when the operator runs `pdca sync`, as a change the operator
commits.

**The five classes.**

- **P, package-owned:** written by `init`, `sync` and migration, never edited in the
  instance.
- **S, shipped inside the package:** read from the installed package, never written into
  the instance.
- **I, instance-owned:** written once, as a skeleton by `init` or, for the answers record
  (below), by migration (item 6); after that only the instance changes it, `pdca.toml` also
  through a schema migration the operator runs (item 3). `sync` never writes one.
- **M, a merge of both:** the package owns delimited parts of the file, the instance the
  rest.
- **D, dropped:** a package instance does not carry it.

**Conditional rows (decided).** No package-owned file or part depends on which family runs
a leaf. `pdca.toml` decides that, per leaf and per brief: each interactive leaf names its
own `family` (`template/pdca.toml.jinja:651-653`, `:752-808`), and a builder variant
carries its own (`leaves.py:2312`) and is picked by the brief at run time
(`leaves.py:3229-3231`). So `sync` writes every Claude wrapper and `AGENTS.md` whatever the
families, as the template already ships the builder and reviewer wrappers because it
"can't see runtime pdca.toml variants" (`copier.yml:39-44`). A conditional row is a whole
package-owned file gated on an answer in the answers record (below), never on `pdca.toml`;
no merge file is conditional.

**Classification of `template/`**: every top-level entry at `main` @ `02a45db`, plus the
entries under `template/.claude/`, `template/scripts/` and `template/docs/`. A row that is
conditional today names the answer that decides it (`copier.yml:33-54`).

| Entry | Class | Note |
|---|---|---|
| `.claude/agents/*.md` | P | Every shipped Claude wrapper, each carrying its composed role body; Claude Code discovers them on disk (`leaf_confine.py:52-67`). |
| `.claude/agents/{planner,signoff,act,publisher}.md` | P, whatever the families | Today rendered only when `interactive_family` is `claude` (`copier.yml:46-52`), though each of these leaves names its own family in `pdca.toml` (`template/pdca.toml.jinja:752-808`). |
| `.claude/hooks/builder_guard.py` | P, if `ship_merge_guard` | Conditional today (`copier.yml:34`); the hook the `gh` shim consults (`guard.py:77`). Today's file looks for its parser in the instance's `.venv` (open question 6). |
| `.claude/hooks/handoff_guard.py`, `.claude/commands/handoff.md` | P | The interactive leaves' exit check and the `/handoff` command that runs it (`template/.claude/hooks/handoff_guard.py:2-10`). Today's file imports the driver from the instance's `src/` (open question 6). |
| `.claude/settings.json` | M | The package's sandbox and permission rules plus the instance's, whose `deny` and `ask` rules the driver merges into a builder's seed (`leaves.py:3662-3665`). The machine-local `settings.local.json` is not in `template/` and stays the instance's. |
| `.github/workflows/check-gates.yml` | P, if `ship_ci_workflow` | Conditional today (`copier.yml:33`). Today's file installs the driver with `pip install -e .` (open question 6). |
| `.gitignore` | M | The harness's patterns, such as what the driver creates at run time (`template/.gitignore.jinja:15-54`), plus the instance's own. |
| `.pre-commit-config.yaml` | M | The secret guard's hooks (`template/.pre-commit-config.yaml:14-38`) plus the instance's own. |
| `.secret-guard/` | P | The guard's activation script, run from the default branch (`template/.pre-commit-config.yaml:2-5`). |
| `AGENTS.md` | M, whatever the families | Codex's project context. Today rendered only when an answer names `codex` (`copier.yml:53-54`), though a builder variant can run `codex` without one; `CLAUDE.md` is already unconditional. |
| `CLAUDE.md` | M | The harness's project context plus the instance's. |
| `CONTRIBUTING.md`, `DCO`, `LICENSE`, `NOTICE`, `README.md` | I | The instance repository's own scaffolding and terms; the harness's licence ships in the wheel (0009, "Package identity"). |
| `Makefile`, `pyproject.toml` | D | A package instance needs no rendered `Makefile` and builds no distribution (0009, "Wheel contents", "Package identity"). What takes over `make setup` is open question 12. |
| `PCDA/` | P | The vendored model spec, which agents read by instance path. |
| `agents/*.md` | P | Canonical role bodies, composed with their overlays; inline families read them at the instance root (`leaves.py:208-215`). |
| `docs/INTEGRATION.md` | I | The instance's concretizations. |
| `docs/fork-discipline.md` | P | The generic fork rules the agents cite (`docs/10-upgrading-an-instance.md:205`). |
| `docs/principles.md` | M | The generic principles around the two project-provided sections (`template/docs/principles.md.jinja:87`, `:110`). |
| `engine/` | I | The skeleton `README.md` and `scripts/run-verify.sh`, then the instance's gate runners. |
| `examples/` | I | The toy brief, which the first steps after a render name by instance path (`copier.yml:65-69`). |
| `pdca.toml` | I | The package owns no line of it (item 3). |
| `process/` | I | The Act log and ledger. |
| `scripts/bootstrap-tools.sh`, `scripts/size-calibrate`, `scripts/install-leaf-sandbox.sh` | S | Host tooling, offered as `pdca` subcommands (0009, "Wheel contents"). |
| `scripts/bootstrap-tools.d/` | I | Not in `template/`: the instance's toolchain hooks (`bootstrap-tools.sh:257-261`). |
| `scripts/checks/` | P | Reference gate scripts, which a gate row names by instance path (`template/pdca.toml.jinja:1160`). |
| `scripts/install.ps1` | D | Native Windows runs the eject only (0009, "Fitness to purpose"). |
| `src/` | S | The driver, the `pdca_harness` package. |
| `templates/*.tpl` | P | Artifact templates the driver and the agents fill (`config.py:915`), composed with their overlays (item 1). |
| `tests/` | D | The driver's suite, which runs in the release suites against the wheel (0009, "Item 5", suite 2). |
| answers file (`.copier-answers.yml`) | D | Replaced by the answers record (below). |

A file the instance adds at a path that `sync` does not write for its inputs is the
instance's own (I) wherever it lies, such as an agent of its own under `.claude/agents/`.

**Parameterization without Jinja.** The wrappers use `{{ project_name }}`, `{{ cli_name }}`
and `{% if ship_merge_guard %}` (`template/.claude/agents/builder.md.jinja:4`, `:10-22`;
`template/.claude/agents/publisher.md.jinja:6`), the role bodies branch on
`contribution_model` (`template/agents/builder.md.jinja:38-41`), and `CLAUDE.md`,
`AGENTS.md`, `pdca.toml` and `docs/INTEGRATION.md` are `.jinja` too. A stdlib-only package
([ADR-0024](../../adr/0024-one-pinned-shell-reader.md), which supersedes ADR-0008) cannot
run Jinja. *Decided:* a
package-owned file, and the package's part of a merge file, is a **pure function of three
inputs**: the installed package version, the instance's answers and its overlays (item 1).
The answers live in an **answers record**, an instance-owned file of its own and not
`pdca.toml`, which stays wholly the instance's (item 3): `init` writes it, migration
creates it (item 6), and an operator who changes an answer there then runs `pdca sync`. It
keeps only the answers those files are written from; an answer that only seeds an
instance-owned file, such as a leaf's family in `pdca.toml`, is used by `init` and not
kept. A value that both hold, such as the bundle root (`template/pdca.toml.jinja:26`, named
in `template/CLAUDE.md.jinja:14`), is two settings after `init`: `sync` writes the
record's, and the drift row does not compare the two (Deferred). *Open:* how the shipped
files carry their parameters (Open question 1).

**Drift check (decided invariant).** *The package's content in the instance is exactly what
`pdca sync` from the installed version would write for the instance's three inputs: each
package-owned file, and the package's part of each merge file, is present and
byte-identical, and no package-owned file or part that the package wrote earlier and these
inputs no longer call for remains. The instance's part of a merge file is outside the
check.* A conditional row whose answer is off is therefore absent; where a release stops
calling for a merge file's package part, the instance's part stays, as a file of the
instance's own. `doctor` checks the invariant in one row, which names each failing file,
its class and the fix: `pdca sync` for a file behind its inputs (an upgrade, a changed
answer or overlay); for a change made in a package-owned file or part, moving it to what
the instance owns (an overlay, a merge file's instance part, a file of its own) or upstream
(item 1); for a file the instance added where its inputs now call for a package-owned or
merge file, moving it aside or turning the answer back off. As 0009 makes the driver and
the prompts it runs one release (0009, "Alternatives considered", (c)), the driver starts
no model leaf while the row fails, as for 0009's tamper row (0009, "Item 4"). Which other
commands the row stops is open question 8, and what the row means for an instance whose
installed package moves is open question 7.

**Sync invariant (decided).** *`pdca sync` writes only package-owned files and the
package's part of merge files, and removes only those its inputs no longer call for. It
never overwrites or deletes a file or part the instance changed, a file the instance added,
or the instance's part of a merge file, and it refuses before its first write when it
would, naming each one.* Changed means different from what the package last wrote there,
by `init`, `sync` or migration; added means the package never wrote it.

### Item 3: `pdca.toml` schema migration

Today `pdca.toml` has no schema version (`template/pdca.toml.jinja` holds no such key), and
the loader reads every table and key with a default (`Config.load`, `config.py:634-997`;
`templates_dir` at `:915`, for one). `copier update` merges changed template lines in, and
a conflict marker it leaves stops every `pdca` command at config load
(`docs/10-upgrading-an-instance.md:53-57`).

**Decision: a versioned schema with a migration command.** `pdca.toml` carries a schema
number. A release that only adds keys with defaults keeps it, as most releases do today. A
release that renames, removes or reinterprets a key raises it and ships a migration from
the previous number, run by an explicit `pdca` command from the installed package (0009,
"Instance surface", item 3).

**Invariants.**

- The driver never runs on a `pdca.toml` whose schema it cannot read: one newer than the
  package, or older than it can still read, fails closed, naming the migration command.
- A schema migration changes only the keys its step names, preserves every other key,
  value and comment the instance wrote, and refuses before its first write when it cannot.
- The package owns no line of `pdca.toml`, the answers included (item 2), and no release
  depends on a three-way merge into it: new behaviour arrives through defaults in code or
  through a schema migration.

**What replaces the three-way merge elsewhere.** Nothing needs to: `sync` rewrites a
package-owned file whole, never touches an instance-owned one, and replaces only the
package's part of a merge file (item 2). That leaves the stock rows and leaf commands an
instance's `pdca.toml` took from the template with no way to follow a release (open
question 12). A change to the `docs/INTEGRATION.md` skeleton
reaches an instance through the release notes (Backward compatibility). **Bundle files**
stay under ADR-0016's rule that every step keeps them compatible
(`docs/design/adr/0016-strangler-migration.md:34-36`); rewriting one would be a migration
under the invariants above.

### Item 6: migration of existing rendered instances

**Decision.** Moving a rendered instance onto the package is an opt-in step off the eject
(0009, "Instance surface", item 6). pdca-pdca takes it; as its command is not `pdca`, its
move waits on open question 3 (open question 10). wyrd-pdca stays rendered by choice and
keeps `copier update`. Once the move is a supported path, the release CI exercises it
(0009, "Item 5").

**Migration invariant (decided).** *Migration never deletes, overwrites or edits a file the
instance changed or added, and it refuses before its first write when it would.* Changed
means different from the **reference render**, the template at the release the instance
records rendered with its recorded answers; added means absent from that render.

**What migration writes.** These writes, each within the invariant, and no others:

- it removes a dropped or shipped entry (D, S) only where it equals the reference render;
- it writes each package-owned file as `sync` would, only over one that equals the
  reference render or at a path that neither the reference render nor the instance uses,
  such as an interactive wrapper the render left out;
- it writes each merge file as its package part, as `sync` would write it, and an empty
  instance part, under the same two conditions, so `AGENTS.md` too where no answer named
  `codex`. It never decides which lines of a changed file are whose, so a changed merge
  file is refused like any other;
- it creates the answers record from the answers the instance records today that
  package-owned files are written from, at a path the instance does not use.

It writes no other instance-owned file. `pdca.toml` stays byte-identical: the package owns
no line of it, so a schema number it may need is a schema step under item 3, not this move.

**Migration success (decided invariant).** *Migration reports success only when no command
it reads names something the move takes away, and it refuses before its first write when
one does.* The guarantee reaches exactly as far as that reading:

- **What it reads:** each command `pdca.toml` holds that the driver runs from the instance
  root, as Check runs a gate row (`template/src/pdca_harness/gates.py:253`); and the text,
  as the move leaves it, of each file in the instance that such a command names by path,
  and in turn of each instance file named by path in that text.
- **What the move takes away:** each entry migration removes (D, S), and what those entries
  provided: the `Makefile`'s targets, whose self-test runs the rendered driver and its tests
  (`template/Makefile:24-25`, `:85-95`); and the console script the rendered install names
  after `cli_name` (`template/pyproject.toml.jinja:16-17`; installed by
  `template/Makefile:16`, `:53-61`), unless that name is `pdca` and resolves, on migration's
  `PATH`, to the installed package's one console script (0009, "Package identity"). The
  stock gating T4 row names it, as it runs `{{ cli_name }} contribcheck`
  (`template/pdca.toml.jinja:1252`).
- **Where it stops:** a command migration does not read is outside the guarantee. That is a
  `pdca.toml` command the driver runs elsewhere, as a `host_ci` row runs from the target's
  patched tree (`gates.py:736-738`); a command nothing in `pdca.toml` leads to, such as the
  instance's own CI workflows, its commit and toolchain hooks or the operator's shell; the
  text of a program reached other than by a path in the instance, as through `PATH`; and a
  name a script assembles at run time, as from a variable. Such a command may still name a
  removed entry after migration reports success, and that shows only when it next runs.

**What the operator runs.** The operator installs the package and runs one `pdca` command
from it inside the instance: the step off the eject (0009, "Instance surface", item 6), not
a cycle: it starts no leaf and runs no gate. It refuses before its first write when the
working tree has uncommitted changes, so the pre-migration state is always a commit; when a
write above would land on a changed or added file; and when a command it reads names
something the move takes away; listing each one. A refusal names the way out: an
`INSTANCE DELTA` (`docs/10-upgrading-an-instance.md:174-178`) in a package-owned file
becomes an overlay, an upstream fix or a dropped change; the instance's own lines in a
merge file are set aside, for its instance part once migrated; a change in a dropped or
shipped entry goes upstream or is dropped; and a command it names comes out for the move,
as the next paragraph decides. The operator commits that and runs it again. On success it
leaves a working-tree change that the operator reviews and commits.

**A command the move would break (decided).** It comes out before the move, and any
re-adding waits until the move is committed. The way out never points it at the installed
package while the instance is still rendered, since an ejected instance never runs the
installed package (0009, "Core decision"). The operator takes out the `pdca.toml` row or
the script line that runs the command, and commits that before migrating. Once the
migration is committed, the operator re-adds it through `pdca`, or through the `cli_name`
command of Open question 3 once the instance has one. A command that tested the rendered
driver, such as a `make check` gate row, is not re-added, as the release suites now test
the driver (0009, "Item 5", suite 2). From its removal to its re-adding the instance runs
without that command, and where it is a gate row, a cycle run in between is checked
without it.

**Recovery (decided).** Migration writes nothing into the instance before every check has
passed, changes nothing outside it but its own scratch render, and commits nothing, so a
failed or unwanted run is undone by restoring the pre-migration commit. An instance that
committed a migration becomes ejected again by reverting that commit and the re-adds after
it, and by removing its `cli_name` shim or alias where it has one (Open question 3). Either
way, reverting the commit that took a command out for the move restores that command.

**The reference render** needs Copier and Jinja. Copier runs as an external tool, as
ADR-0008 allowed (`docs/design/adr/0008-stdlib-only-python.md:22-23`) and ADR-0024, which
supersedes it, keeps ("Consequences"); the package imports neither.

### Constraints this design keeps

- **[ADR-0024](../../adr/0024-one-pinned-shell-reader.md), stdlib only but for one pin**
  (it supersedes ADR-0008): `init`, `sync`, the drift check and migration import no
  third-party package. What ADR-0024 decides about where the pinned parser is installed and
  how the STOP guard finds it does not hold as written for a package instance (open
  question 6).
- **[ADR-0016](../../adr/0016-strangler-migration.md), instances are not pinned**
  (`0016-strangler-migration.md:27`): `sync` writes what the installed version holds, which
  follows 0009's upgrade rule (0009, "Constraints this design keeps"); a version the
  package records of its own writes is a record, not a hold. The drift row still ties the
  instance's files to one installed version (open question 7).
- **[ADR-0018](../../adr/0018-proposal-and-spec-process.md), proposal process** (`status:
  Proposed`): this draft is not the plan of record until accepted (ADR-0018, "Proposals").
  At acceptance it feeds, with 0009, the ADR that supersedes ADR-0007 under
  [ADR-0019](../../adr/0019-supersession.md) (0009, "Core decision").

## Alternatives considered

- **Item 2: read package-owned files from the package at run time.** Nothing could drift
  and `sync` would not exist. Not chosen: Claude Code discovers agents on disk
  (`leaf_confine.py:52-67`), a gate row names its script by instance path
  (`template/pdca.toml.jinja:1160`), and an operator could not see what an upgrade changed.
- **Item 2: keep the instance files rendered by Copier, package only the driver.** 0009's
  alternative (c), rejected there and not re-opened here.
- **Item 2: keep today's family conditions for `AGENTS.md` and the interactive wrappers.**
  An instance would carry no file for a family it does not use. Not chosen, whichever
  source the condition reads. On the recorded answers, a leaf that `pdca.toml` routes to
  another family runs without its file, which the template already avoids for the builder
  and reviewer (`copier.yml:39-44`). On `pdca.toml`'s routing, what `sync` writes would turn
  on instance config, and on a variant picked per brief at run time
  (`leaves.py:3229-3231`), which no `sync` can foresee.
- **Item 2: record the answers in `pdca.toml`.** One file fewer. Not chosen: it is the file
  instances edit most (`docs/10-upgrading-an-instance.md:34`), so migration would have to
  edit a changed file, which its invariant forbids, and the package would own lines of it.
- **Item 3: strict backwards compatibility, no schema number.** No migration command and no
  refusal path. Not chosen as the only rule: a renamed or reinterpreted key could never be
  retired, and a wrong reading of an old key would fail silently. It stays the common case.
- **Item 3: a three-way merge for `pdca.toml`.** Not chosen: it brings back the conflict
  markers that stop every command (`docs/10-upgrading-an-instance.md:53-57`), and a merge
  in the stdlib means writing one.
- **Item 6: rewrite changed files and leave the check to the operator's diff review.** Fewer
  refusals. Not chosen: a lost line is then caught only if someone reads every rewritten
  file, while a refusal names each one before anything is written.
- **Item 6: remove the rendered entries and let a command that needed one fail when it next
  runs.** No reference check. Not chosen: migration would report success on an instance
  whose gate rows name a removed entry, and the red row would show in a later cycle, away
  from its cause.
- **Item 6: run the instance's gates once after the move, and report success only if they
  pass.** It would also catch a name assembled at run time. Not chosen: it runs after
  migration's writes rather than before them, a gate red for a reason of its own would block
  the move, and a command no gate runs, such as a CI workflow's, would still be outside it.
- **Item 6: rewrite a command the move would break, in migration's own change.** One commit,
  and no interval without the command. Not chosen: it would edit `pdca.toml`, the file
  instances edit most (`docs/10-upgrading-an-instance.md:34`), as an exception to the
  migration invariant, and a command such as `make check` has no rewrite, as what it tests
  leaves the instance.
- **Item 6: keep each removed entry a command still names, as the instance's own.** Fewer
  refusals. Not chosen: the `Makefile`'s self-test runs the rendered driver from `src/`
  (`template/Makefile:24-25`, `:85-95`), so keeping what it needs keeps a second copy of the
  driver, which 0009's one-copy invariant rules out (0009, "Core decision").
- **Item 6: migrate wyrd-pdca too.** Not chosen: it stays rendered by choice, the case
  0009 keeps the eject supported for.

## Graduation criteria

The work is done when all of these hold:

- `pdca init` creates a package instance whose files match the classification table, and
  `pdca sync` brings one from one release's package-owned files to the next's;
- an equivalence test shows that, for the same answers and no overlays, the P files and
  merge-file package parts `init` writes match a Copier render on the outputs both produce;
- `doctor`'s drift row passes on a synced instance and fails on a missing, stale or changed
  package-owned file and on an overlay changed since the last `sync`, and the driver then
  starts no model leaf;
- the files `sync` writes are the same for every family routing in `pdca.toml`; turning an
  answer off removes only the file it gates, and a release that drops a merge file's
  package part leaves the instance's part in place;
- `sync` and migration each refuse, before any write, on a fixture with a changed and an
  added file and leave it byte-identical; migration also refuses, naming the row, on one
  whose gate row runs `make check`, directly or through an instance script, or a `cli_name`
  other than `pdca`, and its way out re-adds no such row before the move is committed; a
  successful migration leaves every instance-owned file but the new answers record
  byte-identical;
- the driver refuses a `pdca.toml` with an unknown or too-old schema number, and a schema
  migration runs in 0009's package-upgrade suite (0009, "Item 5", suite 3);
- pdca-pdca runs as a package instance, wyrd-pdca still updates with `copier update`, and
  every overlay replacement shows as a WARN row in `doctor`.

Quality scenarios: the fail-closed scenarios of
[architecture §10](../../architecture/10-quality-risks-glossary.md) (Q7 and Q10) hold
unchanged for a package instance. Which of the criteria above a test can show is open
question 13.

## Security impact

This proposal adds three inputs, and makes the answers record and the overlays inputs of
what the package writes.

**Package-owned files that `pdca sync` writes into the instance** come from the installed
package, which 0009 trusts only once its files match the release's hash record (0009, "Item
4"), filled in from the answers record and composed with the overlays. Once written they
are instance files under today's rule (0009, "Item 4", "Scope"): a leaf nothing confines can
rewrite them, as it can `pdca.toml` (0009, "Security impact"). The drift row detects that
and stops model leaves, but detection is not prevention: such a leaf can also rewrite the
answers record or an overlay the check composes from, and in user mode the package itself.
The answers record also holds `ship_merge_guard`, which a host turns off where its own
governance enforces the STOP discipline (`copier.yml:237-239`). With it off, `sync` writes
no guard hook and no registration of one, the shape a render with the answer off has today
(`copier.yml:34`; `template/.claude/agents/builder.md.jinja:10-22`): the Claude builder
launches with no hook (`template/tests/test_builder_sandbox_claude.py:1080-1081`), and a
builder of another family gets no `gh` shim (`guard.py:79-80`). That goes further than
deleting the hook alone does today, which also leaves the other families without the shim
but makes the Claude builder refuse Do while its wrapper still registers the hook
(`leaves.py:4390-4395`; `test_builder_sandbox_claude.py:1240-1242`). It goes no further
than a leaf nothing confines reaches today by deleting the hook and editing its
registration out of the wrappers. A changed answer alone changes no file: the drift row
fails, and model leaves stop, until `sync` runs, which removes the guard as a diff for the
operator to review and commit. A leaf nothing confines can run `sync` as well, so here too
the row detects and does not prevent. `sync` writes only what the verified package holds,
and never overwrites an instance change. Writing every Claude wrapper whatever the
families adds no input, and a leaf that `pdca.toml` moves to Claude finds its wrapper and
the wrapper's hooks, such as the publisher's STOP hook under `ship_merge_guard`
(`template/.claude/agents/publisher.md.jinja:11-28`).

**Instance overlays** are instance-owned text that becomes part of a leaf's prompt or of an
artifact a leaf fills, so whoever can write the instance can change what a leaf is told, as
by editing a role body today. Two limits hold: no overlay reaches the guards, which are
package-owned hooks and the `gh` shim (item 1); and an overlay is text, while code an
instance makes the driver load or run is held to 0009's confinement row (0009, "Instance
surface", item 1). A replaced default is visible in `doctor`.

**The migration's reference render** is trusted to say which files the instance changed.
An external Copier renders it from the template source and release the instance records,
and the source path is a value an operator may edit by hand
(`docs/10-upgrading-an-instance.md:39`). A wrong or hostile reference could make a changed
file look unchanged, so that migration rewrites or removes it. Two bounds hold. Migration
renders without trusting the template, so a template that needs tasks, migrations or Jinja
extensions is refused rather than run; the harness's own declares none
(`copier.yml:13-59`). And the clean-tree rule keeps everything migration touches
recoverable from the pre-migration commit, while the operator reviews the change before
committing it. The render is made outside the instance and never written into it.

## Backward compatibility

- **Rendered instances** are unaffected until they opt in: they are ejected instances (0009,
  "Backward compatibility") and keep `copier update`, `cli_name`, the `INSTANCE DELTA`
  practice and their `Makefile`.
- **A migrated instance** loses its rendered `src/`, `tests/`, `pyproject.toml`, `Makefile`,
  `scripts/install.ps1`, host tooling and answers file. It gains an answers record, and
  `AGENTS.md` and the interactive Claude wrappers where its answers left them out
  (`copier.yml:46-54`). Its `pdca.toml` and other instance-owned files stay as they were.
  Its deltas in package-owned files must first become overlays, upstream fixes or dropped
  changes, and a command migration reads that names something the move takes away must
  first come out, to be re-added once the move is committed; migration refuses until they
  have.
- **`docs/INTEGRATION.md`** no longer receives skeleton changes by merge; a release that
  adds an integration item says so in its notes.
- **Commands** keep their names and arguments (Open question 3; 0009 says the command is
  `pdca`, open question 10); **bundles** are unchanged.

## Open questions

1. **How shipped files carry parameters without Jinja.** The invariant is decided (item 2).
   Options: (a) `string.Template` substitution of a fixed set of named answers; (b) a
   one-time re-templating pass that removes every conditional and include from the shipped
   files, so a conditional becomes a row `sync` writes or not, or a run-time decision of
   the driver; (c) a run-time lookup, with no parameters in the files and the driver or the
   agent reading the answers record. *Leaning:* (b) then (a). Conditionals become rows, as
   Copier's `_exclude` already makes the two that stay (`copier.yml:33-34`); the wrappers'
   includes become the composition `sync` does for overlays (item 1); the names left, such
   as `project_name` and `cli_name`, go through `string.Template`.
2. **The schema number's form.** The decision is a versioned schema (item 3). Options:
   (a) one integer for the file; (b) one per table. *Leaning:* (a), since a migration may
   move a key between tables.
3. **A namespaced `cli_name`.** 0009 fixes one console script, `pdca` (0009, "Package
   identity"), and leaves to this draft how an instance whose `cli_name` differs gets its
   own command, naming a shim that `pdca init` writes or an alias, and holds a shim to its
   confinement row (0009, "Instance surface", item 2). The name exists so instances on one
   machine do not collide on one global command (`copier.yml:90-93`). Plain `pdca` works
   in every package instance regardless, as it finds the instance by walking up from the
   working directory to `pdca.toml` (`config.py:1051-1059`). Options:
   - (a) a shim named `cli_name` that runs the installed `pdca`, written beside the install
     and never inside the instance, so 0009's confinement row covers it. It is present only
     while the instance is a package instance: from `pdca init`, or from the commit that
     records its move, until Recovery ejects it again (item 6), since in an ejected
     instance a command of that name could resolve to it and run the installed package
     (0009, "Core decision"). `--help` can show the shim's name, as the CLI takes it from
     `argv[0]` (`template/src/pdca_harness/cli.py:28-40`);
   - (b) a shell alias the operator keeps;
   - (c) no own command, only plain `pdca`, which departs from 0009's expectation that such
     an instance gets one and so would reopen that point with 0009.

   *Leaning:* (a), so the command an instance's operator and scripts use survives the move.
   Under each option a row that runs `cli_name`, such as the stock T4 row, comes out before
   the move and goes back once it is committed (item 6): under (a) by that name, once the
   shim exists; under (b) or (c) as `pdca`, since a gate runs its command with `shell=True`
   (`template/src/pdca_harness/gates.py:1706`), a non-interactive `/bin/sh -c` that reads
   no alias of the operator's own shell.
4. **Where overlays live.** Options: (a) one instance-owned directory mirroring the shipped
   paths; (b) a `pdca.toml` table naming each overlay file. *Leaning:* (a), so an overlay is
   found by the path of what it changes.
5. **The wheel's instance assets.** 0009's "Wheel contents" names the agents, hooks,
   commands and templates and leaves the classification here; the table adds `PCDA/`, the
   generic docs, the reference checks, the secret guard, the merge files' package parts and
   the instance-owned skeletons. If 0009 is accepted with a closed list, the two must agree.
6. **[OPEN] Package-owned files that assume the rendered layout.** Three files the table
   classes P cannot be written as they stand today. `handoff_guard.py` imports the driver
   from `src/` under the instance root (`template/.claude/hooks/handoff_guard.py:36-43`),
   and `/handoff` runs it with `python3` (`template/.claude/commands/handoff.md.jinja:16`).
   `builder_guard.py` looks for its parser in the instance's `.venv` and tells the operator
   to run `make install` (`template/.claude/hooks/builder_guard.py:640-652`, `:248`).
   `check-gates.yml` installs the driver with `pip install -e .`
   (`template/.github/workflows/check-gates.yml.jinja:30`). A package instance has no
   `src/`, `Makefile` or `pyproject.toml` (item 2), and ADR-0024 decides those `.venv`
   lookups and an install into "the instance's environment" ("Decision"), while 0009 names
   only ADR-0007 for supersession (0009, open question 5). Not decided: what each file
   holds in a package instance, how its CI installs the package and at which version, and
   how the equivalence test under "Graduation criteria" treats a file that must differ from
   a render.
7. **[OPEN] Upgrade, rollback, version skew and a bundle in flight.** The drift invariant
   ties the package's content in the instance to "the installed version", and the driver
   starts no model leaf while the two differ, while 0009 adds no pin and has a package
   instance follow the newest final (0009, "Constraints this design keeps"; 0009, open
   question 6). Not decided here: what a second instance on the host, a second operator or
   CI does when the installed package and the committed files are of different versions;
   whether `sync` from an earlier version can take back what a later one wrote, as each
   version knows only its own files; how an instance returns from a schema migration when
   the earlier package refuses the newer `pdca.toml` (item 3) and no step runs backwards;
   and what an upgrade or a `sync` does to a bundle in flight, which
   `docs/10-upgrading-an-instance.md:117-120` covers for a rendered instance today.
8. **[OPEN] What a failed drift row stops, and what `sync`, `init` and migration
   require.** Item 2 says the driver starts no model leaf while the drift row fails, and
   "Security impact" says `sync` writes only what the verified package holds. Neither says
   whether the commands that start no model leaf (recording a sign-off, `publish`, merge
   mode, `gates`) run while the row fails, nor whether `init`, `sync` and migration, which
   write the guards into the instance, refuse while 0009's tamper row fails (0009, open
   question 7). Not decided: both.
9. **[OPEN] `doctor --strict` and the WARN rows of a package instance.** Every overlay
   replacement is a WARN row (item 1), and so is 0009's user-mode confinement row;
   `doctor --strict`, which the docs recommend for CI
   (`docs/01-render-and-integrate.md:507`), escalates both. An instance that replaces one
   default, or runs in the default install mode, then never passes `--strict` (0009, open
   question 8). Not decided: whether a replacement is meant to fail a strict run, or is
   reported at a level that `--strict` leaves alone.
10. **[OPEN] Open question 3 decides a graduation criterion.** 0009 leaves the command of
    an instance whose `cli_name` is not `pdca` to this draft (0009, "Instance surface",
    item 2), and open question 3 holds it open. "Graduation criteria" needs pdca-pdca to
    run as a package instance; its command is `pdca-pdca` (architecture §7.3), and the
    stock gating T4 row runs `{{ cli_name }} contribcheck`
    (`template/pdca.toml.jinja:1252`). The leaning, a shim beside the install, is not in
    the instance's repository, so another clone or CI has no such command. 0009's "Backward
    compatibility" says the command is `pdca`; this draft's says commands keep their names.
    Not decided: the mechanism, and which of the two statements holds.
11. **[OPEN] `pdca_ext/`, migration steps 3 and 5, and #1058.** Proposal 0002 places
    instance policies in "an instance's `pdca_ext/` package" (its step 5;
    `accepted/0002-target-architecture.md:52`, `:86`), and item 1 holds such code to 0009's
    confinement row, which a directory inside the instance cannot meet in a hardened mode
    while leaves run as its owner (0009, open question 10). Item 1 also fixes three overlay
    surfaces, while step 3 (role extraction, planned ADR-0011) and
    [#1058](https://github.com/eduralph/pdca-harness/issues/1058) (on milestone 0.61.1) are
    to change how role bodies and task prompts are held, and architecture §9 puts packaging
    on no milestone. Not decided: whether the overlay surfaces are defined before or after
    those changes, and what `pdca_ext/` is in a package instance.
12. **[OPEN] How `pdca.toml` stock rows and `make setup` reach a package instance.**
    `pdca.toml` is instance-owned and `sync` never writes it, yet the template's file
    carries live stock rows, such as the gating T4 row (`template/pdca.toml.jinja:1252`),
    and each leaf's command line (`:558-559`, `:752-808`), which a rendered instance
    receives by merge (`docs/10-upgrading-an-instance.md:34`). Item 3 routes new behaviour
    through defaults in code or a schema migration, and names release notes only for
    `docs/INTEGRATION.md`. The `Makefile` is dropped, and its `setup` target, which writes
    the local read permissions and activates the secret guard (`template/Makefile:33-45`),
    is not among the scripts classed S. Not decided: how a corrected stock row or leaf
    command reaches an instance, and what replaces `make setup`.
13. **[OPEN] Graduation criteria that cannot be checked.** "pdca-pdca runs as a package
    instance, wyrd-pdca still updates with `copier update`" names two other repositories,
    which no test of this one can show. The equivalence test compares P files with a Copier
    render, but some P files must differ from it (open question 6). "Hold unchanged for a
    package instance" names scenarios (Q7, Q10) and no test that shows it. Not decided: the
    evidence each of these takes.

### Deferred to implementation

Mechanism findings from earlier reviews, kept so they are not lost; this proposal does not
decide them.

- **Parameterization.** Escaping a literal `$` such as `$PDCA_WORKTREE`
  (`template/agents/builder.md.jinja:46`) or `$CLAUDE_PROJECT_DIR`
  (`template/.claude/agents/builder.md.jinja:21`) under `string.Template`, `substitute`
  versus `safe_substitute`, and how the same rule applies to instance overlays.
- **Sync and drift.**
  - The exact delimiting of the package's parts in a merge file, for each format the table
    holds (Markdown, `.gitignore`, YAML, JSON), and whether a merge file left with only an
    empty instance part is removed.
  - Detecting stale package-owned merge content after an answer changes.
  - Claude wrappers that lag a changed overlay, which fail the drift row until `pdca sync`
    runs: whether `doctor` tells that case apart from a package upgrade.
  - The common outputs the render ↔ package equivalence test compares.
  - How the package knows what it last wrote, to tell an instance change from a file behind
    its inputs, and a stale file from one the instance added.
  - A value that both the answers record and `pdca.toml` hold, or that `init` derives from
    an answer: the bundle root (`template/pdca.toml.jinja:26`), the tracker (`:446-448`,
    named in `template/templates/tracker-comment.md.tpl.jinja:4-6`), `base_remote` from
    `contribution_model` (`template/pdca.toml.jinja:509`). Options: a `doctor` row that
    reports a disagreement, or shipped text that names the `pdca.toml` key, not its value.
  - How host tooling run from the package finds the instance: `bootstrap-tools.sh` uses its
    own location (`template/scripts/bootstrap-tools.sh:22`), `size-calibrate` the working
    directory (`template/scripts/size-calibrate:591-592`).
  - Whether `[paths].templates_dir` (`config.py:915`) stays a way to swap every artifact
    template at once: the driver's prompts name that directory (`leaves.py:1933-1935`,
    `:3097`, `:8171`), but role bodies name `templates/…` literally
    (`template/agents/planner.md.jinja:9`, `template/agents/publisher.md.jinja:11`).
- **Schema.**
  - The range check versus the command the refusal names to recover.
  - Writing `schema = CURRENT` on migration. Item 6 leaves `pdca.toml` alone, so this is a
    schema step's choice: the current number at once, or each step in turn.
  - The fix path for a pre-packaged `pdca.toml` with no `schema` key, where every migrated
    instance starts. Options: read it as the first packaged schema, or refuse naming the
    command that adds the key.
- **Migration.**
  - The order of the local-change check versus the first write.
  - Files an instance added under an entry the package drops, such as `src/` or `tests/`.
  - Exempting `.copier-answers.yml` from the changed-file check, since `_src_path` is a
    documented hand-edit (`docs/10-upgrading-an-instance.md:39`). Until an exemption is
    decided and squared with the migration invariant, a hand-edited file is refused.
  - Write collisions, where a package-owned file or the answers record would land on a
    path the instance already uses.
  - Keeping a `Makefile` wrapper an operator asks for.
  - Whether migration also accepts a merge file the operator split beforehand, whose
    package part equals the reference render.
  - How migration matches what a command it reads names, for its success invariant: the
    program and paths a `pdca.toml` row names, resolved as `doctor` resolves the
    `notes_cmd` tool (`template/src/pdca_harness/doctor.py:1194-1198`); and a command a
    script runs from another directory, such as the target's worktree, where `make` uses
    the target's `Makefile`, not the instance's.
  - Instance-owned prose that names a removed entry, such as the rendered `README.md`'s
    `make install` (`template/README.md.jinja:46-48`, `:110-112`): nothing runs it, so the
    success invariant leaves it alone; whether migration lists it too.
- **`cli_name`.** Where the shim lives in each install mode; how `pdca init` writes it for
  a new instance, how a migrated instance gets it once its move is committed, since
  migration changes nothing outside the instance, and how it goes on a revert (item 6);
  and the rendered install's script of that name, which stays in the instance's `.venv`
  (`template/.gitignore.jinja:5`), no entry of `template/`, and stops working once `src/`
  is removed.
