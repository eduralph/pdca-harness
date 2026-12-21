---
created: 16.12.2026 05:13
type: proposal
status: draft
author: Eduard Ralph
tracking-issue: https://github.com/eduralph/pdca-harness/issues/1118
tags:
  - proposal
  - distribution
  - security
---
# Proposal: Ship pdca-harness as a PyPI package by default, with Copier rendering as an explicit eject

> Enhancement proposals (KEP/RFC-style) are how larger changes and milestone plans are
> proposed. Move this file from `draft/` to `accepted/` when accepted; an accepted proposal
> is never edited — a later proposal supersedes it, recorded in `../proposals/README.md`.
> If a decision is foundational rather than a change, it may instead warrant an ADR.

## Motivation

Today every instance is rendered from the Copier template and receives fixes, driver source
included, through `copier update` ([ADR-0007](../../adr/0007-copier-template-distribution.md)):
`copier.yml:13` sets `_subdirectory: template`, and the driver is rendered "into each
instance under `src/`" (`0007-copier-template-distribution.md:21-22`). That costs:

- **A fix waits on every instance's `copier update`,** so an Act item raised there cannot be
  judged until a release with the fix is rendered in.
- **A large update diff.** `template/src/pdca_harness/leaves.py` alone is 11,797 lines on
  this base ([#1059](https://github.com/eduralph/pdca-harness/issues/1059), now split into
  [#1195](https://github.com/eduralph/pdca-harness/issues/1195),
  [#1196](https://github.com/eduralph/pdca-harness/issues/1196) and
  [#1197](https://github.com/eduralph/pdca-harness/issues/1197)), and every update merges
  driver source that an instance must never edit (`docs/10-upgrading-an-instance.md:18`).
- **A split that already exists.** Act sends a problem in the harness machinery
  (`src/pdca_harness/**`, the agents, the `pdca.toml` leaf/gate schema, `CLAUDE.md`)
  upstream and keeps an instance's config values in the instance
  (`template/agents/act.md.jinja:37-42`): close to a package/config split.

ADR-0007 chose a template because "A library dependency cannot ship agent prompts, hooks, CI
files and docs" (`0007-copier-template-distribution.md:14-15`), but a wheel can carry them
as data for an installed command to write into an instance. This proposal settles items 4,
5 and 7 of [#1118](https://github.com/eduralph/pdca-harness/issues/1118); items 1, 2, 3 and
6 belong to a companion draft (see "Instance surface").

## Design

### Core decision: a package by default, Copier rendering as an explicit eject

**Decision.** pdca-harness is distributed as a PyPI-installable package by default: a new
instance installs it and runs it against its own configuration, with no driver source.
Copier rendering stays only as an explicit, named choice, the **eject**: no default path
produces one, and where the package is not supported (item 5) the operator chooses the eject
by name.

**What an eject is.** An ejected instance renders the full template into its own repository,
as every instance does today, and then **owns that source**: it may edit
`src/pdca_harness/**`, the agents and the hooks, with no compatibility promise for those
edits. **Its update path** is `copier update`, as today, gated by the render suites (item
5); it never runs the installed package. **Invariant:** an instance runs exactly one copy of
the driver, the package (a *package instance*) or its rendered source (an *ejected
instance*), and `pdca doctor` reports which, and where it was loaded from.

**Supersession.** Once accepted, this proposal supersedes ADR-0007 in part: Copier stays as
the eject, not as the default. A superseding ADR is written at acceptance by the process of
[ADR-0019](../../adr/0019-supersession.md) ("How a frozen document is superseded",
`status: Proposed`; `0019-supersession.md:21-33`): it restates what of ADR-0007 still holds,
and ADR-0007 receives only the supersession stamp.

**Package identity.** Instances build `{{ project_slug }}-pdca-harness` today
(`template/pyproject.toml.jinja:6`), with the licence and console-script name taken from
Copier answers (`:9`, `:17`; `copier.yml:90-97` asks to namespace the script per project).
One wheel has one of each, so the package fixes them: distribution `pdca-harness`, import
name `pdca_harness`, licence `Apache-2.0` ([ADR-0002](../../adr/0002-apache-2-and-dco.md)),
and **one console script, `pdca`**, `cli_name`'s default (`copier.yml:97`).

### Item 4: install modes, tamper detection and confinement

Today the driver lies in the instance root, which the claude builder's seed denies to it
(`template/src/pdca_harness/leaves.py:6288-6301`), and a leaf is treated as able to leave
any file it can reach (`docs/design/architecture/08-crosscutting-concepts.md:160-161`). An
installed package lies outside the instance, where no seed names it.

**Install modes (decided).** The operator chooses. The default is **user mode**: a venv,
`pipx` or `uv` install made by the operator, so installing and upgrading need no
administrator step. The opt-in **hardened modes** are a service-account install, owned by a
dedicated account that no leaf runs as, and a root-owned install. Both take the release
wheel only (Install source, below), since building an sdist runs its build backend with
that account's rights.

**Tamper detection, every mode (decided).** The release workflow's approved run (item 7)
records the hashes of a release's package files and publishes the record on the tag's
GitHub release, outside PyPI. *A package file that differs from the hash the release
recorded stops the driver in every install mode*: `doctor` and the driver check the
installed files against the record, and a mismatch fails `doctor`'s row and starts no model
leaf. A file that replaces the checker could pass its own check, so the first check is made
**before install**, by a verifier that did not come from the files: the supported install
and upgrade path refuses a file that does not match. A file uploaded to PyPI outside the
workflow thus fails at first use instead of being trusted until someone finds it, within
the trust bound under Security impact.

**Confinement, by mode (decided).** In a hardened mode the driver's code lies outside every
leaf's write roots, and neither it nor any directory above it is writable by any user a leaf
runs as ([#1079](https://github.com/eduralph/pdca-harness/issues/1079)). That code is its
interpreter and standard library, the package and the virtual environment it is installed
in, every other directory on its import path, its launcher, and any code an extension point
makes it load or run (item 1). `doctor` fails this row closed when it cannot show that, and
the driver applies the verdict before any model leaf, as it trusts its copy of `bwrap` only
while it can prove it root-owned and unwritable (`leaves.py:668-678`, `:693-718`). In user
mode the row **warns** and does not fail: a user install is supported and runs cycles, and
there detection is not prevention (Security impact).

**Scope (decided).** Today's rule, in which the seeds deny the instance root to the leaves
the harness confines (`leaves.py:6288-6301` for the claude builder), still judges an ejected
instance's driver, installed into its own `.venv` (`template/scripts/bootstrap-tools.sh:79-88`)
and covered by no release record; and, in both shapes, the instance's own files, such as
`pdca.toml`, its gate commands and the hook the `gh` guard shim consults
(`template/src/pdca_harness/guard.py:56`). The rule keeps its known gap
(`docs/design/architecture/10-quality-risks-glossary.md:46`): an interactive leaf, which
nothing confines, or a builder run with `sandbox = false`, whose commands run unsandboxed
(`docs/04-do.md:1220-1222`), can write those files.

**States each decided invariant covers (decided).** What the driver does in each state is
decided here; how it detects the state is deferred to implementation.

- **Hash record, every mode.** A *mismatch*, an *absent* record (none on the release, or the
  release deleted), an *unreachable* one (offline, an API failure) and an *unverifiable* one
  all fail closed, as the driver already treats what it cannot prove ("Any error ⇒ False:
  an unprovable path is not trusted", `leaves.py:668-670`). The `doctor` warning that a
  package instance is behind the newest final fails open instead: it reads an optional
  freshness input, and the record is a trust input.
- **Trust anchor and origin.** The record is published as an asset of an **immutable**
  GitHub release that the approved run creates for the tag (item 7). This proposal requires
  both itself rather than through draft [0006](0006-least-privilege-agent-identity.md)
  (`docs/design/proposals/README.md:26`). Nothing trusts a record, not the supported
  install and not the driver, until its **origin** is established: that the approved run
  for that tag made it and published it, which that run does only after the release's
  suites have passed. Those suites are the one place that needs only the first: inside the
  approved run, before it publishes, they check the record that same run made (Install
  source, next). A check that cannot establish that it runs in those suites requires both.
  A record whose origin cannot be established is unverifiable and fails closed in every
  mode. That covers a record on a mutable release, whose assets `Contents: write` can
  replace (`0006-least-privilege-agent-identity.md:559-561`); one on a release that
  `Contents: write` created on the tag before the workflow did (`:526-529`); and one that an
  approved run made but never published, as when a suite failed. That a release exists,
  even an immutable one, never establishes origin.
- **Install source.** Tamper detection applies to an install of a **release wheel**: the one
  wheel file that a release tag's approved run built and listed in its record (item 7). It
  is that file wherever it was fetched from: from PyPI, or, before the upload, from the
  approved run itself, whose suites install it in each mode and check it against that run's
  record (item 5); there too it is a release source, and a verified hardened install of it
  passes. Unless a hardened mode is declared (next state), every other source is judged by
  today's seed-denial rule. An ejected instance's driver is its own rendered source, the
  eject itself (Scope above), which `doctor` names as such without a warning. Any other
  source has no record and is treated **as an eject**, with an unverified-source WARN row:
  an editable or source-checkout install, as contributors and the driver's own suites run
  (`template/Makefile:24`), or a wheel or sdist built locally or by any run but an approved
  one. A source the driver cannot positively identify fails closed.
- **Install mode.** An install counts as hardened only when `doctor` positively verifies the
  hardened properties; without a hardened declaration it is user mode, and the row warns. A
  declared hardened mode that `doctor` cannot verify fails and is never quietly downgraded
  to a warning. That covers a service-account install whose venv a leaf's user can write,
  and any source but a release wheel, which both hardened modes require: **a hardened
  declaration takes precedence over the eject treatment**, so a wheel built locally and
  installed root-owned under one fails, while the approved run's own wheel, so installed by
  its suites, meets that requirement. The declaration lives with the install, where no leaf
  can withdraw it. The user-mode warning is an ordinary WARN row, which `doctor --strict`
  escalates (`template/src/pdca_harness/doctor.py:38`).
- **Any other state** fails closed in a hardened mode and warns in user mode.

**Fitness to purpose (decided stance).** Today `make install` creates `.venv` inside the
instance and runs `pip install -e .` as the user (`template/Makefile:16`, `:53-61`); user
mode keeps that operator-owned shape, with no `sudo`. Support (item 5) is a promise, not a
gate: wherever the wheel installs, the rows above decide whether a model leaf starts.

- **Linux:** the package is supported in user mode and in both hardened modes.
- **macOS:** the package is not supported in any mode until a macOS runner joins the release
  suites (Open question 3); a user install may run, with no promise. A macOS host runs the
  eject as today, best-effort, with no CI promise.
- **Native Windows:** the package is not supported (Open question 2): the hardened modes
  rest on POSIX ownership, and no gate or CI job runs on Windows (`docs/03-plan.md:622-623`).
  A Windows host runs the eject as today, best-effort, through the rendered
  `scripts/install.ps1`, a user `.venv` with an editable install
  (`template/scripts/install.ps1:1-14`). Under WSL2, which the docs name for the flow on
  Windows (`docs/05-check.md:1039-1040`), the Linux stance applies.
- **The Copier path** continues as the eject, with today's confinement and support.

### Item 5: support shape and test matrix

**Decision.** Both shapes are supported on Linux, each on the Python minor versions its
suites run on: the package, in each install mode, on those of suites 2 and 3; the eject on
those of suite 1, where rendering and `copier update` are exercised today
(`.github/workflows/render-check.yml:26`, Python 3.12 at `:38`). Other platforms are as
"Fitness to purpose" states.

**Invariant.** A shape, and for the package an install mode, is supported on a platform and
a Python version only while the release CI runs its suites there: no release ships a
supported path that its CI did not exercise. Every release candidate and every final runs,
on the exact tagged commit, on Linux, today's only CI runner (`render-check.yml:26`):

1. **The eject suites, as today** (`render-check.yml:49-61`): render the template and run
   the generated slice, `copier update` from the previous release (guarding
   [#342](https://github.com/eduralph/pdca-harness/issues/342) and
   [#495](https://github.com/eduralph/pdca-harness/issues/495)), and the workflow and
   secret-guard checks.
2. **The wheel suite:** the driver's offline suite and `doctor`, with its tamper and
   confinement rows, against the run's own release wheel before the upload, installed as
   each supported mode installs it and checked against the run's own record (item 4), not
   run from the source tree.
3. **The package-upgrade suite**, new: an instance on the newest earlier *packaged final* (a
   final release on PyPI) is upgraded to the run's own release wheel through the supported
   path, then `doctor` and the offline suite run. Like `tests/test_update_compat.py` for
   the eject, it carries ADR-0016's promise that every step keeps rendered output and
   bundle files compatible (`0016-strangler-migration.md:34-36`).

**The first packaged release (decided)** has no packaged predecessor, so it requires suites
1 and 2, and suite 3 is required from the second packaged release on. No evidence is lost:
until then no instance runs the package, and every existing instance is ejected, which suite
1 checks. Once moving a rendered instance onto the package (item 6) is supported, this
invariant covers that path too.

### Item 7: PyPI distribution

**Names (decided).** `pdca-harness`, `pdca_harness` and `pdca` were all unregistered on PyPI
on 2026-12-16 (the JSON API returned 404 for each). The distribution is `pdca-harness` and
the import name stays `pdca_harness`; the workflow's first upload registers the name. If it
is taken first, the name becomes an open question and acceptance waits on it.

**Release workflow (decided).** `.github/workflows/` has no release workflow today. A new
one builds an sdist and a wheel from a release tag and publishes them with PyPI **trusted
publishing** (OIDC), so no PyPI token is stored anywhere. Its actions are pinned and its
checkouts keep no credentials, as `tests/test_workflows.py` requires of every workflow
(`tests/test_workflows.py:1-13`, `:79-83`). Only its publishing job holds a credential that
PyPI accepts, and only that job and the job that makes the hash record hold one that
item 4's origin check accepts (below); neither builds the files or runs the suites, so no
build backend and no code under test ever holds one. **Only tested files are published**:
the wheel is built from the sdist, its only build input, and the publishing job uploads
exactly those two files, the ones the record lists, once every suite item 5 requires has
passed on that commit, never a rebuild. The suites install that wheel, the package's one
supported install file. The sdist is published as its source, not as an install path, so
its evidence is that it is the tested wheel's only build input, and a wheel built from it
anywhere else is a non-release source (item 4).

**Publishing authorization (decided).** Only a release tag can publish, and settings outside
the workflow enforce it. The publishing job runs in a GitHub environment whose deployment
rule admits only release tags and which requires a maintainer's approval, and the PyPI
trusted publisher is registered with that environment's name. The job that makes the hash
record runs in a second environment with the same rule and approval, which no publisher
names, so its tokens cannot upload. A run on a release tag whose record job that second
environment admitted is the tag's **approved run**: a release is approved before its record
is made, and its publishing job waits for the suites and for its own admission. A branch
run of the workflow, even in this repository, therefore can neither publish nor make a
record whose origin item 4 accepts: both environments refuse the branch, and a job outside
them holds no credential that the publisher or that check accepts. Repository and
workflow filename alone would not establish that (PyPI's
[trusted-publisher security model](https://docs.pypi.org/trusted-publishers/security-model/#github-actions)).
The control lives in settings, never in the workflow file, because a push runs the pushed
branch's workflow (`0006-least-privilege-agent-identity.md:572-580`).

**Hash record (decided).** The approved run's record job makes the record before the run's
suites, so they check the record the release will carry, in a form whose origin item 4 can
establish. After the suites pass, its publishing job creates and publishes the tag's GitHub
release, immutable, with the record as one of its assets. The record is trusted for one
thing, which files make up the release: the files it publishes and those an install of its
wheel holds. Immutability leaves the release deletable and its notes editable
(`0006-least-privilege-agent-identity.md:567-570`), so the record is never read from the
notes, and deletion leaves it absent (item 4).

**Upload rights on PyPI (decided).** A trusted publisher does not close token uploads: every
owner and maintainer can still upload with an API token
([collaborator roles](https://docs.pypi.org/project-management/managing-collaborators/#collaborator-roles);
[Warehouse](https://github.com/pypi/warehouse/blob/cdf1d771afffa87a0b465587346c517a7a5b0bf9/warehouse/forklift/legacy.py#L897-L926)).
So the PyPI collaborators are trusted parties, and only someone who can already push a
release tag becomes one. They keep the project's settings, including the yanks and
deletions the release-candidate rule governs, **never upload**, not even to create the
project, which the workflow's first upload does through a pending trusted publisher
([PyPI](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)), and
keep no API token that can upload to `pdca-harness`.

**Version mapping (decided).** A tag `vX.Y.Z`, a maintenance tag cut from `release/X.Y`
included, publishes `X.Y.Z`; a tag `vX.Y.0-rcN` publishes `X.Y.0rcN`, a PEP 440
pre-release. A tag that fits neither is not published.

**Release-candidate invariant (decided, narrowed).** Nothing the project does, whether an
upload, a yank or a deletion, ever leaves a release candidate as what a plain
`pip install pdca-harness` selects: one that names no version, does not ask for
pre-releases (no `--pre`) and runs where no candidate is installed. pip takes a pre-release
when no final it can install satisfies the request
([PEP 440](https://peps.python.org/pep-0440/#handling-of-pre-releases)), and an unpinned
install skips yanked files ([PEP 592](https://peps.python.org/pep-0592/)), so two
constraints make up the policy:

- the **first publication** on the name is a final, and no candidate is uploaded while the
  name has no non-yanked final;
- the project never yanks or deletes the **last non-yanked final**: a broken final is first
  superseded by a new final, and only then yanked.

Both are counted per interpreter version, as releases can differ in `Requires-Python`: every
interpreter a candidate admits is admitted by a non-yanked final too. Every release uploads
one shape, its sdist and one `py3-none-any` wheel (which ADR-0008's stdlib-only rule
allows), and its files are deleted together or not at all, so a final reaches every install
a candidate reaches. A removal PyPI makes on its own, such as of the last final, is outside
the guarantee: an accepted residual.

**Source of the version (decided).** Today `template/pyproject.toml.jinja:7` holds a static
`version = "0.1.0"`, unrelated to the tags. The published version is **written into the
release commit**, and the release workflow refuses to publish when it differs from the tag's
mapping. A tag-derived build plugin would not break ADR-0008, which governs the runtime
(`0008-stdlib-only-python.md:19-20`), but the static value needs none and fails closed.

**Build source (decided invariant).** The repository root has no `pyproject.toml`; the only
one, `template/pyproject.toml.jinja`, holds Copier answers (`:6`, `:9`, `:17`), and the
package source is under `template/src/pdca_harness/`, so today's tree cannot build the
release. **The published distribution is built from a tree with no Copier placeholder, and
its metadata (name, licence, console script) is the same for every instance.** Where that
build root lives is Open question 1.

**Wheel contents.** **The driver**, the `pdca_harness` package; **instance assets**, the
agents, hooks, commands and templates that the companion's `pdca init` and `pdca sync`
write into an instance; and **host tooling**, such as the leaf-sandbox installer, offered as
`pdca` subcommands. The file-by-file classification is the companion's.
[#1118](https://github.com/eduralph/pdca-harness/issues/1118) places host tooling here
because `make sandbox-install` exists "only in `template/Makefile:77`, not in a rendered
instance", but `template/Makefile` is rendered (`copier.yml:13`), so every instance has the
target. The reason is another: a package instance need not carry a rendered `Makefile`, and
a subcommand needs neither Make nor a render.

### Constraints this design keeps

- **[ADR-0024](../../adr/0024-one-pinned-shell-reader.md), stdlib only but for one pin.** The
  wheel declares `dependencies = ["bashwalker==0.2.1"]`, the STOP guard's shell reader and
  the one exception ADR-0024 makes to ADR-0008, and `requires-python = ">=3.11"`, as the
  template does (`template/pyproject.toml.jinja:10`, `:14`). The driver fetches and checks
  the hash record and its origin with no third-party package: the standard library, or an
  external tool run as a subprocess, as ADR-0008 already allows for `gh`
  (`0008-stdlib-only-python.md:21-22`).
- **[ADR-0016](../../adr/0016-strangler-migration.md), instances are not pinned**
  (`0016-strangler-migration.md:27`).
  [#1118](https://github.com/eduralph/pdca-harness/issues/1118) expects an instance to pin
  the package "like any other dependency"; this proposal adds no such pin. A package
  instance upgrades to the newest final, as `copier update` moves to the newest release tag
  today (`docs/10-upgrading-an-instance.md:92-96`), and `doctor` warns when it is behind:
  the installed version is a record, not a hold. ADR-0016's compatibility promise
  (`0016-strangler-migration.md:34-36`) becomes a release gate through suite 3.
- **[ADR-0018](../../adr/0018-proposal-and-spec-process.md), proposal process.** This draft
  is not the plan of record until it is accepted (`0018-proposal-and-spec-process.md:36-38`),
  and its acceptance produces an ADR, as the index asks of a proposal that changes the
  architecture (`docs/design/proposals/README.md:14-15`). ADR-0018 is `status: Proposed`
  (`0018-proposal-and-spec-process.md:4`) and followed by convention.

### Instance surface

Items 1 (extension points), 2 (instance files and `init`/`sync`/`doctor`), 3 (schema
migration) and 6 (migration of rendered instances) are specified in the companion draft
tracked by [#1201](https://github.com/eduralph/pdca-harness/issues/1201). This proposal
places one constraint on each:

- **Item 1:** an extension point, such as one for the task prompts that
  [#1058](https://github.com/eduralph/pdca-harness/issues/1058) reports hard-coded in the
  driver, never writes into the installed package, and any code it makes the driver load or
  run, the planned `pdca_ext/` home for instance behaviour included
  (`0007-copier-template-distribution.md:29-30`), is held to item 4's confinement row.
- **Item 2:** `init` and `sync` write only instance assets shipped in the wheel they run
  from and work within its one console script, `pdca`, so the companion decides how an
  instance whose `cli_name` differs gets its own command (a shim `pdca init` writes, or an
  alias), and such a shim is a launcher that item 4's confinement row covers.
- **Item 3:** a schema migration of `pdca.toml` or of bundle files runs from the installed
  package and is gated by the package-upgrade suite (item 5).
- **Item 6:** moving a rendered instance onto the package is an opt-in step off the eject,
  an instance that does not move keeps `copier update` as its supported update path, and
  once the move is a supported path the release CI exercises it (item 5).

## Alternatives considered

- **(a) The status quo: a Copier render plus `copier update`.** No new infrastructure, and
  instances can edit everything, but every cost in the Motivation stays. Not chosen as the
  default; it survives as the eject.
- **(b) A package by default, with an explicit eject (chosen).** The machinery has one owner
  and one update channel, the instance carries only what is its own, and an instance that
  needs the source can still own it. The costs are a release workflow and its environments,
  a hash record and its check, new CI suites, and user mode's residual (item 4).
- **(c) A hybrid: package the driver, keep rendering the instance files.** The driver and
  the agent prompts it runs are released together and must match, but (c) gives them two
  update channels and nothing that moves them together, and Copier stays a requirement for
  every instance. Not chosen: (b) ships the same files in the wheel, at the version of the
  driver that will run them.
- **An administrator-owned install as the default (item 4).** Every package instance would
  get prevention, not only detection. Not chosen: every install and upgrade would become an
  administrator action, and the default would not work without `sudo`. The operator's choice
  of mode plus tamper detection keeps upgrades operator actions and the default free of
  `sudo`, and leaves prevention to the operators who opt into a hardened mode.
- **Keeping release candidates off public PyPI (item 7),** on TestPyPI or the GitHub release
  only. Not chosen: a tester would fetch a candidate from somewhere other than where its
  final comes from, while the two constraints of the release-candidate rule already keep the
  project's own actions from exposing one to a plain install.

## Graduation criteria

The work is done when all of these hold:

- a final `pdca-harness` is on PyPI, published from a release tag by the release workflow's
  approved run in the tag-only environments, with no stored token, as the wheel its suites
  installed and the sdist that wheel was built from, with its hash record on the tag's
  immutable GitHub release; a branch run of the workflow cannot publish, and no PyPI
  collaborator holds an upload token;
- suite 2 shows every mode and state item 4 decides behaving as decided, on the run's own
  release wheel before the upload: a user install warns, a verified hardened install
  passes, and a mismatch, a missing or unusable record, a record whose origin is not
  established, an unidentified source, an unverified hardened declaration, or a hardened
  declaration over a non-release source, such as a wheel built locally, starts no model
  leaf;
- the supported install refuses a file that does not match the record, and the release
  workflow refuses a candidate upload that would break the release-candidate rule;
- every release runs the suites item 5 requires of it and does not publish when one fails
  or does not run, and the eject path still renders and updates from the previous release;
- the superseding ADR for ADR-0007 is written and ADR-0007 is stamped (ADR-0019).

Quality scenarios: the integrity-of-the-accept and fail-closed scenarios of
[architecture §10](../../architecture/10-quality-risks-glossary.md) (Q1 and Q7–Q10,
`10-quality-risks-glossary.md:20`, `:26-29`) hold unchanged for a package instance.

## Security impact

This proposal adds four inputs and changes what the driver trusts about its own code.

**The PyPI package** becomes a trusted input: a package instance runs what the index served
for `pdca-harness`, not code it held and reviewed in its own `copier update` merge. It
trusts those files only once they match the release's hash record, checked by the supported
install before they are installed and by the driver at every start (item 4), and trusts the
index no further. The PyPI collaborators stay trusted parties but never upload (item 7), and
a file uploaded outside the workflow matches no record; it is removed when found. A
look-alike name, or an unregistered short one such as `pdca`, is open to an attacker, so
the documentation names only `pdca-harness`. A hardened install is wheel-only, so
installing runs none of the package's code, and `dependencies = []` keeps every install to
one distribution.

**The release workflow with OIDC trusted publishing and its tag-only environments** becomes
the only way a release reaches the index, with no stored secret: PyPI exchanges a run's
short-lived OIDC token for an upload token only when it names this repository, the
registered workflow file and the publishing environment, which admits only release tags and
waits for a maintainer's approval (item 7). Only the publishing job runs there; the record
job runs in a second tag-only environment that no publisher names. Neither job builds the
files or runs the suites, so the build backend, which is third-party code, never holds a
token PyPI accepts, and only the publishing job, after the suites, can upload. The two
other workflows that request `id-token: write` today (`scorecard.yml:23`,
`triage-priority.yml:87`) get tokens that name another file and no environment, so they
cannot publish, and neither can a branch run of the release workflow. A repository
administrator, who can change release and environment settings, is a trusted party. A
compromised maintainer account, an action pinned to a malicious commit, or a build backend
that alters what it builds can still get files published through the workflow, which then
records them as they are, so tamper detection does not catch it; pinning, review of
workflow changes, the suites and the approval bound that residual.

**The hash record on the GitHub release** is a new trusted input: tamper detection trusts it
to say which files a release holds, and only once its origin in the approved run is
established (item 4). Detection holds against anyone who can put a file on PyPI or into the
installed tree but cannot change the immutable GitHub release that holds the record. It does
not hold against a repository administrator, a trusted party (above); against whoever can
approve a release run or act inside one, the maintainer, an action the workflow pins or its
build backend (above); or against whoever can also change the checker, which in user mode
includes a leaf that can write the venv (below). Being able to create a release, as
`Contents: write` allows, is not enough: a record on a release the approved run did not
publish has no established origin, even when that run made it, and fails closed (item 4).
Creating such a release first, like deleting the release, which makes the record absent, is
therefore a denial of service, not a bypass. Before publication only the approved run's own
suites check its record, which only the files that run built match. The record vouches for
which files a release holds, not for the tagged source being sound.

**Package files that live outside the instance** are the largest change: the driver loads
code from a directory that no seed names. In a hardened mode item 4 trusts that code,
extension code included, only while the confinement row shows that no user a leaf runs as
can write it, and `doctor` and the driver fail closed otherwise; against a leaf nothing
confines this is stronger than today, as such a leaf can write an instance root but not a
root-owned or service-account install. In user mode, the default, **detection is not
prevention**: the row only warns, and a leaf that can write the venv, which includes any
leaf nothing confines, can also change the checker, so the hash check catches accidental and
out-of-band changes, not a deliberate leaf. That is the default's accepted residual; an
operator who needs prevention takes a hardened mode.

Further accepted residuals:

- the instance's own files and an ejected instance's driver stay under today's rule, so a
  leaf nothing confines can still rewrite them, `pdca.toml`, a gate command or the `gh`
  guard shim's hook included (`10-quality-risks-glossary.md:46-47`); a non-release install
  outside the instance root is not covered even by that rule, which is why `doctor` flags it
  as unverified;
- an install made outside the supported path, such as a plain `pip install` of a file
  uploaded outside the workflow, gets only the driver's own check, which a file that
  replaces the checker defeats;
- a leaf that can write the operator's shell startup files, or a directory early on the
  operator's `PATH`, can still run code as the operator, and a leaf that can run `sudo`
  without a password holds root's rights, in any mode;
- a removal PyPI makes on its own, such as of the last final, is outside the
  release-candidate guarantee (item 7).

## Backward compatibility

- **Existing rendered instances** keep working unchanged: they are ejected instances by
  definition, judged by today's rule (item 4), and `copier update` keeps working for them,
  `cli_name` included. `doctor` reports their driver as the eject, without a warning, so a
  `pdca doctor --strict` run, which the docs recommend for CI
  (`docs/01-render-and-integrate.md:506`), is unaffected. Whether and how they move to the
  package is item 6.
- **`pdca.toml` and bundles** are unchanged; any schema change is item 3, gated by suite 3.
- **The operator's install step** changes for package instances: a user install of the
  wheel through the supported path replaces `make install`'s editable install, still with no
  `sudo`; the hardened modes are opt-in, and the command is `pdca`. macOS and native Windows
  hosts stay on the eject path, unaffected.
- **A run from any other source checkout**, such as a contributor's, keeps working under
  today's rule and gains `doctor`'s unverified-source WARN row, which `--strict` escalates.
- **ADR-0007** is superseded at acceptance through a new ADR that carries its surviving part
  forward; the frozen file receives only the supersession stamp.

## Open questions

1. **Where the build root lives.** The invariant is decided (item 7). Options: (a) a static
   root `pyproject.toml` that builds `template/src/pdca_harness/` and the asset classes
   directly; (b) render the template at release time with fixed answers and build from the
   render; (c) move the package source out of `template/` and have the template render it.
2. **Native Windows on the package path.** Options: (a) stay unsupported, the stance this
   draft takes; (b) define hardened modes on Windows ACLs and add a Windows runner to suites
   2 and 3.
3. **macOS on the package path.** Options: (a) stay unsupported until a macOS runner joins
   suites 2 and 3, the stance this draft takes; (b) add that runner now and name hardened
   locations whose parents are root's too, which on a Homebrew Mac rules out the directories
   under `/usr/local` that Homebrew gives to the user.

### Deferred to implementation

Mechanism findings from earlier reviews, kept so they are not lost; this proposal does not
decide them.

- **Confinement and tamper detection.**
  - Hash only the wheel's own files, not the host-dependent installed `RECORD` (the
    launcher shebang, `direct_url.json`, `INSTALLER`), and detect files added under
    `pdca_harness/` that `RECORD` does not list, such as a dropped `.pth` file.
  - Include a bundle root outside the instance (`[paths].bundle_root`, `PDCA_BUNDLE_ROOT`)
    in the refused write roots, as the builder's fence already names it
    (`leaves.py:4532-4537`).
  - Positively identify the driver's location and install mode before applying either rule
    of item 4: how it detects its install mode and source, how it tells a release wheel
    from a wheel built elsewhere and an ejected instance's own rendered source from any
    other, where the hardened declaration is kept, and how often it re-checks. What happens
    when it cannot tell is decided.
  - Reuse `_root_owned_unwritable` (`leaves.py:668`) rather than re-deriving it, applied to
    each parent as [#1079](https://github.com/eduralph/pdca-harness/issues/1079) asks of the
    sandbox copy.
  - How the driver gets the release's hash record and when it checks. Options: fetched at
    install and stored beside the package, or fetched per check over `urllib` (ADR-0008).
    Also open: whether a stored copy lets an offline check succeed. The policy for an
    absent or unreachable record is decided (item 4).
  - How the record's origin is established: that the approved run made it, and that its
    publishing job published it. Options: build-provenance attestations by those two
    admitted jobs at the tag, with release tags reserved to the maintainer, as draft 0006
    lays out for its own release assets (`0006-least-privilege-agent-identity.md:510-511`,
    `:518-557`), checked with `gh`; or signatures by a key that only the two tag-only
    environments' admitted jobs receive (`:585-591`), checked against a public key kept
    outside PyPI. Either is made in an admitted job, the only kind that holds such a
    credential (item 7). Also open: how a check establishes that it runs inside the
    approved run's suites. What a check does when it cannot establish either is decided
    (item 4).
  - How the supported install and upgrade path checks a file before installing it. Options:
    pip's hash-checking mode fed from the record; download, compare and install the wheel
    file; an upgrade command of the already verified driver.
  - How the import-path clause is checked: every entry of the running interpreter's path,
    or an interpreter started so that its path holds only the environment and the stdlib.
  - Where a hardened install lives. Options: one root-owned environment per host under
    `/usr/local/lib/pdca-harness/` (`template/scripts/install-leaf-sandbox.sh:36`) beside
    `sandbox-bin`, which must hold `bwrap` alone (`leaves.py:693-718`); one per release
    behind a stable link, so an upgrade does not change code under a running flow
    (`docs/10-upgrading-an-instance.md:87-90`); or the service account's own home.
- **Release and CI.**
  - A shared re-gate run as `python -m` can be shadowed by a root-level `pdca_harness/`
    directory. Options: isolated mode (`-P` or `-I`), or a layout probe.
  - Candidate CI needs inputs that exist when it runs: a built wheel rather than a published
    asset, for the candidate and for suite 3's predecessor, and the run's own record
    (item 7), handed to the suites without an admitted job's credential.
  - An upgrade fixture for the first release on a new line, which has no earlier release on
    that line to upgrade from.
  - How the release workflow refuses a candidate upload while the name has no non-yanked
    final, and the fixture that proves it; the policy is decided (item 7). Also where the
    first packaged release's candidates go instead: TestPyPI, the GitHub release, or CI only.
  - How the two tag-only environments' settings and the publisher's environment binding are
    audited. Options: draft 0006's settings auditor (its sections 4 and 6), or a scheduled
    check of this repository's own.
  - Item 5 ties eject support to the Python versions suite 1 runs (3.12 only,
    `render-check.yml:38`), while the template declares `requires-python = ">=3.11"`
    (`template/pyproject.toml.jinja:10`). Options: add 3.11 to the matrix, or state that
    suite 1 sets the support floor. The same choice sets the versions suites 2 and 3 run on.
  - The sdist's evidence is bounded (item 7): it is the tested wheel's only build input in
    the release run's own build, so a rebuild elsewhere, for example with another
    build-backend version, is not covered. Whether to add a reproducibility check is open;
    graduation does not wait on it.
  - The `doctor` warning that a package instance is behind the newest final reads the PyPI
    index. It is an optional input, so it warns and fails open when the index cannot be
    reached.
  - Predecessor selection must exclude the release under test: on a commit that already
    carries its final tag, `prior_release_ref` returns that tag
    (`tests/test_update_compat.py:55-69`), so suite 1, or a suite 3 that reuses it, would
    update a release onto itself.
