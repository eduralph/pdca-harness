# pdca-harness

A [Copier](https://copier.readthedocs.io/) template for spinning up an
**AI-driven PDCA quality-cycle harness** in a new project.

One contribution turns one PDCA cycle: **Plan** (author the spec) → **Do**
(implement) → **Check** (verify the built artifact against the spec —
correctness, conformance, *and* validation) → **Act** (improve the process so
the issues this cycle exposed don't recur) → back to Plan with a better
baseline. The cycle keeps a human at three irreducible touch points
(Plan-authoring, Check sign-off, Act) and automates everything around them.

This repo packages the project-agnostic parts of that cycle — the bundle
state machine (the driver), the artifact templates, the generic model docs,
and the 11-item integration scaffold each repo fills in — so a new project
starts from a prepared harness instead of tribal knowledge.

## Learn by example

New here? **[`docs/`](docs/README.md)** is a step-by-step walkthrough that drives
one real contribution through every beat of the cycle, using a live project
([Wyrd PDCA](docs/README.md), the instance that contributes to the Wyrd
distributed file storage system) as the worked example. Start with the
**[introduction](docs/00-introduction.md)** for the why-and-what, then follow
steps 01–07 from rendering the template to publishing a change and the
cross-cycle Act review.

## What you get when you render it

```
<your project>/
  pdca.toml                 # driver config: bundle paths, the model-leaf commands
  PCDA/
    quality-cycle.md        # the generic model (Plan/Do/Check/Act, 5/5/1) — reference
    quality-cycle/          # the full vendored spec (00–10), plain Markdown
  docs/
    INTEGRATION.md          # YOUR repo's concretizations — fill the TODOs
  src/pdca_harness/         # the deterministic driver (state machine over bundles)
  agents/                   # the leaf role prompts, one per leaf (vendor-neutral)
  engine/                   # YOUR verification engine: the runners the gates invoke
  templates/                # brief / SUMMARY / tracker-comment / pr-description tpls
  examples/toy/             # a worked brief the driver can advance offline
  results/                  # per-cycle bundles land here
  process/act-log.md        # cross-cycle process deltas (Act)
```

## Prerequisites

The harness itself has **one runtime dependency**, `bashwalker`: the exactly pinned shell
reader of its STOP guard, which `make install` installs (ADR-0024). The rest of the driver is
pure Python stdlib, but a real cycle shells out to a few host tools. `make install-check` (or
`pdca doctor` once installed) reports the harness-universal tools and the configured leaf CLIs
and prints the exact fix for anything missing. (Your project **gate toolchain** is only checked
if you declare it — see the last bullet.)

**To render the template**
- **Python ≥ 3.11** — the driver parses config with stdlib `tomllib` (3.11+).
- **[Copier](https://copier.readthedocs.io/)** — the template engine; `pipx install copier`
  (or `pip install copier`).

**To run the offline slice** (`make install`, then `pdca flow TOY`)
- **git** — per-cycle worktree isolation and publish.
- **make** — the front-door target runner (on Windows use `scripts/install.ps1` instead).
- a **pip-capable venv** — `python3-venv` (a clean Debian/Ubuntu lacks `ensurepip`); `make
  install` installs it via `apt` where it can, else falls back to `get-pip.py` (needs **curl**).

**To contribute for real** (wire live leaves + publish PRs)
- **[gh](https://github.com/cli/cli)** — draft-PR publish/merge and the tracker scrape; run
  `gh auth login` after installing.
- the **leaf-backend CLI(s)** you configure — `claude` and/or `codex` (only when
  `leaves_mode = "command"`; the stub slice needs none). `make install` auto-installs a backend
  that has an official installer (currently `claude`); for others (e.g. `codex`) it reports the
  CLI as missing with an install hint — you install it yourself.
- **bubblewrap** and **socat** on Linux — the sandbox a Claude builder and a Claude Check
  leaf run in. `pdca doctor` reports them; on a host whose AppArmor blocks unprivileged user
  namespaces (Ubuntu 24.04 and later), `sudo make sandbox-install` lets the sandbox start.
- your project's **gate toolchain** (e.g. `cargo`, `pytest`, `npm`) — instance-owned, never
  hardcoded in the harness. `[install].extra_bootstrap` in `pdca.toml` provisions it, but
  `make install-check` doesn't run that command; declare the tools as `[[doctor.checks]]` rows
  (which `pdca doctor` runs) to have them verified too.

Automatic provisioning of the system-package tier (git, gh, `python3-venv`) is **apt +
Debian/Ubuntu + sudo**; on any other host `make install` prints the exact install command and
stops rather than guess. Everything else it bootstraps idempotently — see [Use](#use).

## Use

### 1. Render the harness into a new project

```bash
copier copy gh:<you>/pdca-harness ../my-new-project   # answer the prompts
cd ../my-new-project
```

Render from a `gh:`/`https:` URL or an **absolute** path — not a relative local
path like `../pdca-harness`. Copier stores the source as given, and resolves it
from the *project* directory on the next run, so a relative source breaks
`copier update` later (issue #373). Already rendered that way? Fix it once:
edit `_src_path` in `.copier-answers.yml` to the absolute path or URL.

Re-apply template updates later, from inside the rendered project:

```bash
copier update
```

Then bootstrap the tools a real cycle needs — `make install` (issue #207) provisions the
harness-universal tools (git, gh, a pip-capable venv with a get-pip.py fallback) **and** the
leaf backends your `[leaves.*].family` configures, idempotently, on a host of unknown state:

```bash
make install         # bootstrap every tool + install the console script (re-run = no-op)
make install-check   # report each tool's status, install nothing (non-zero iff a REQUIRED one is missing)
```

The bootstrap hardcodes **no** project gate toolchain — that stays instance-owned via
`[install].extra_bootstrap` in `pdca.toml` (or `scripts/bootstrap-tools.d/*.sh`), so a Rust
instance drops in `rustup` there and a Python one its `pip` extras, surviving `copier update`.

### 2. Drive a contribution cycle

`pdca` is the entry point once the package is installed; otherwise prefix any
command with `PYTHONPATH=src python -m pdca_harness.cli …`.

```bash
pdca init-issue TOY --from-brief examples/toy/brief.md   # seed a bundle from a brief
pdca flow TOY            # the whole cycle: Plan→Do→Check(gates→review→sign-off→publish)→Act
pdca flow A B C          # several ids → batch fan-out + cheap-first sign-off queue
pdca status              # all bundle states (cheap-first); bare `pdca` does the same
pdca queue               # the cheap-first sign-off burn-down
pdca gates TOY           # the deterministic gates (CI runs `pdca gates --working-tree`)
pdca try TOY             # launch the patched build from its worktree for hands-on manual testing
pdca signoff TOY --accept --by you   # standalone accept (publishes on accept; --no-publish to skip), refused while §6 NEEDS-HUMAN is open (C6)
```

The vertical slice runs **offline** out of the box (stub Do/gates/reviewer
leaves), so `pdca flow TOY` drives a full cycle to COMPLETE before you wire
anything real; `pdca flow --rehearse <id>` dry-runs the whole control flow in an
isolated bundle root.

### 3. Make it yours

1. Read `PCDA/quality-cycle.md` (the model) and fill `docs/INTEGRATION.md` —
   tracker, branch targets, fixtures, and the conformance ruleset.
2. Fill real gate tiers in `pdca.toml` `[[gates.checks]]` (the long pole).
3. Wire the real model leaves: set `leaves_mode = "command"` in `pdca.toml`.

## What's built

- **Driver** — the deterministic state machine over result bundles (doc 03),
  end-to-end with **stubbed** Do/gates/reviewer leaves so the loop runs offline.
- **Single-sourced gates** — defined once in `pdca.toml` `[[gates.checks]]`, run by
  both the driver and CI via one `pdca gates` command (stub fallback until filled).
- **Registered dependencies, not cryptic build failures** — a brief's `External
  dependencies` are reconciled against the render's `[[doctor.checks]]` rows at Check.
  If a declared dependency has no row that detects it, that becomes a §6 item and the
  accept-guard holds until the row exists — so `pdca doctor` prompts you with its install
  hint up front, rather than the dependency surfacing mid-cycle as a build failure. A
  topology nothing can detect is exempt (doc 05).
- **Publish on accept** — an accepted bundle opens a draft PR on the target branch as
  the closing step of Check; `pdca flow` and a standalone `pdca signoff --accept` do
  this by default (`--no-publish` to skip), and `pdca status` shows each COMPLETE
  bundle's publish state (doc 07).
- **Batch fan-out + sign-off queue** — `pdca flow A B C` over N issues, `pdca queue`
  cheap-first burn-down. A run's pass budget is `[driver].max_passes` (`PDCA_MAX_PASSES` /
  `pdca flow --max-passes N`); a bundle still iterating when it runs out is named with a
  `pdca flow <id>` resume hint, never silently dropped.
- **Dependency waves, three ways** — several ids run as waves ordered by each brief's
  `Depends on` / `Conflicts with`. `[driver].wave_mode` picks how one wave's work reaches the
  next: `stack` (the default) opens draft PRs stacked on a base that holds only the
  prerequisites each one declares, so merging a PR lands only what was reviewed in it
  (at a seam, such as a prerequisite carried from an earlier run or a legacy `Stacks on`
  chain, the PR carries the run's whole line instead);
  `merge` (own-repo) merges each non-final wave before the next builds; `none` opens one
  plain draft PR per fix (an `Onto branch` fix still lands on the PR it names), and a
  dependent waits for its prerequisite to merge. A bundle the
  run cannot place is held and named instead of stopping the run, and the run then exits 3
  (1 if another bundle failed)
  ([walkthrough 07](docs/07-crosscutting.md#waves-in-execution)).
- **Auto-iterate on implementation findings** — `[driver].auto_iterate`
  (`PDCA_AUTO_ITERATE` / `pdca flow --auto-iterate`, **off by default**) lets the driver
  record `iterate-do` and rebuild unattended while §6 still carries a `gate` cell of the
  5/5/1 (C2/C4/T1–T4) — the bugs a builder can fix. A judgment cell (C5 causal adequacy,
  T5, validation), an external dependency, or anything it can't classify is held for you
  and put back into §6 at handover; a gate that couldn't run or a review that came back
  empty shows up again only while it still fails. It never auto-accepts, and the size
  backstop or `[driver].max_auto_iters` stops it (doc 07).
- **In-driver lane concurrency** — `[driver].lanes = N` (`PDCA_LANES` /
  `pdca flow --lanes N`) fans the unattended Do + Check band across N workers in
  one workspace; each gate sees its worker slot as `$PDCA_LANE` to keep checkouts /
  runners lane-private (doc 09).
- **Per-cycle worktree isolation** — a cycle's Do/Check run in a git worktree off the
  target base (`[driver].worktree`, on by default), so the host's primary checkout is
  never mutated; the builder + gates see it as `$PDCA_WORKTREE` (doc 04).
- **The builder is code under review** — a build writes to a staging directory outside the
  bundle. The driver copies in only Do's own files, puts back any bundle input the build
  changed, and refuses gate results, a review or a sign-off it did not produce itself. A
  Claude builder runs in a sandbox the driver seeds, with your own settings, hooks and MCP
  servers off; Codex and Gemini builders are held in theirs, and a build that runs
  unconfined says so ([walkthrough 04](docs/04-do.md#where-the-builder-writes-and-what-holds-do-back-issue-976)).
- **Leaves kept from your logins** — the driver removes the forge and git logins it knows of
  from the publisher leaf's environment and gives it a copy of the target with no remote.
  A Claude publisher also runs in a sandbox: its CLI logs in with your keys, but what it runs
  and reads gets neither them nor the credential files the policy names; what that leaves
  open is written down. A publisher of another family is not sandboxed, and each publish
  says so ([walkthrough 03](docs/03-plan.md#stop-discipline)). A Claude Check leaf always runs under
  a seeded policy whose sandbox denies the credential locations it names; a command you
  exempt from the sandbox is outside that. A Codex one runs under the same deny in Codex's
  own sandbox, or not at all. `pdca doctor` reports a reviewer whose sandbox is weaker
  ([walkthrough 05](docs/05-check.md#the-leaf-sandbox)).
- **Mechanical STOP discipline** — `.claude/agents/builder.md` + a PreToolUse hook
  block the builder from marking a PR ready/merging; `reviewer.md` has execute-only
  scope; the decorrelated reviewer path is cross-vendor Codex via `AGENTS.md`. The
  contributing PR is cut, pushed and opened as a draft by the driver, never by a leaf.
- **Act tooling (L4)** — `pdca act index` is a read-only index of frozen cycles
  that surfaces §6/§7/§10 and recurring signals; `pdca act log` scaffolds a dated
  act-log entry with the considered bundles + patterns pre-filled (the deltas stay
  the human's). All four L-rungs of the maturity ladder are now present.
- **Full spec** vendored under `template/PCDA/quality-cycle/` (reference docs,
  kept separate from a rendered project's own `docs/`).

## Still ahead

Real gate-tier implementations for your project (the long pole) and wiring the
real model leaves (swap `leaves_mode = "command"` in `pdca.toml`). The
scaffolding for every rung exists; what remains is project-specific gate code and
the model-command wiring.

See `template/PCDA/quality-cycle.md` for the model and the maturity ladder. What the
harness itself builds next is in the
[roadmap](docs/design/architecture/09-build-order-and-roadmap.md); why the driver is shaped
the way it is, in the [design documentation](docs/design/README.md).

## Releases

Versions are git tags of the form `vX.Y.0` — a minor bump per release; each tag is
annotated with its release notes (`git show vX.Y.0`). Bug fixes for the latest release ship
from its release branch, `release/X.Y`, as patch tags (`vX.Y.Z`); the branch is retired when
the next `vX.Y.0` ships.

A release may start with **release candidates**, tagged `vX.Y.0-rcN` and published as GitHub
pre-releases. The first candidate cuts `release/X.Y` from `main`; later candidates and the
final `vX.Y.0` are tagged on that branch, and fixes for a candidate land there (in either
direction, as ADR-0020 §4 allows). `main` moves on to the next version meanwhile, and the
previous release branch stays live until `vX.Y.0` ships.

Work is planned in **GitHub milestones**, one per theme, several open at a time:

- The **lowest-numbered open milestone is the one in work**. Between a release's first candidate and its final tag, that milestone holds only what
  blocks the final tag, and the next one is already in work on `main`.
- **A new issue starts with no milestone** and the `new` label. A maintainer sets its
  milestone, by theme and not by date, and the label comes off.
- **A milestone closes when its version is released** — cut as a `vX.Y.0` tag, not a
  candidate. A tag need not match a milestone: a release can be cut from part of one.

The milestones and their order are in the
[roadmap](docs/design/architecture/09-build-order-and-roadmap.md).

Each change ships as its own pull request with a linked issue (one logical change per PR).

## License

Copyright © 2026 Eduard Ralph.

pdca-harness is licensed under the **Apache License, Version 2.0**
([LICENSE](LICENSE), [NOTICE](NOTICE)) — a permissive license. The driver code and
templates this project copies into a rendered repo are Apache-2.0, so the rendered
output carries no copyleft and is compatible with a permissive license policy (e.g. a
`cargo-deny`-style allowlist); a host repo keeps its own license. A rendered project
declares its own license via the `project_license` copier question (default
`Apache-2.0`).

Contributions are accepted under Apache-2.0 and gated on the
[Developer Certificate of Origin](DCO) — sign off commits with `git commit -s`. See
[CONTRIBUTING.md](CONTRIBUTING.md).
