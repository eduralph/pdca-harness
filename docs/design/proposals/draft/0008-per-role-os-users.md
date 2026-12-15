---
created: 15.12.2026 10:00
type: proposal
status: draft
author: Eduard Ralph
tracking-issue: https://github.com/eduralph/pdca-harness/issues/1198
tags:
  - proposal
  - security
  - sandbox
---
# Proposal: Per-role OS users for the loop

> Enhancement proposals (KEP/RFC-style) are how larger changes and milestone plans are
> proposed. Move this file from `draft/` to `accepted/` when accepted; an accepted proposal
> is never edited — a later proposal supersedes it, recorded in `../proposals/README.md`.
> If a decision is foundational rather than a change, it may instead warrant an ADR.

## Motivation

Proposal 0006 ([draft](0006-least-privilege-agent-identity.md), #960) uses two OS users for an
unattended loop. The **loop user** holds no GitHub credential. A separate
**`<owner>-keys`** user holds the App keys and runs a token minter, which gives the loop user
one-hour installation tokens over a socket. Inside the loop user, everything shares one UID:

- the **driver**, which owns bundle state, talks to the minter and publishes;
- the **gates**, which run the target repository's tests and builds, and git, which runs its
  hooks, all outside any leaf sandbox;
- the **model leaves** (builder, reviewer, Check, advisory), each confined by bubblewrap where
  the backend supports it (#551, #1000, #1196).

0006 therefore treats the whole loop user as compromised (§5, "What the key user protects").
Code a gate runs can do anything the driver can: ask the minter for a token, rewrite bundle
state, or edit the reviewer's settings before the reviewer starts. The leaf sandbox does not
help here, because gates are not leaves, and a leaf whose backend cannot be confined (#973,
#1097) has the loop user's full reach.

The fences 0006 builds on GitHub's side (rulesets, code owners, CI privilege) stay the real
boundary for what a token can do. This proposal narrows **who on the host can obtain one**,
and what a compromised gate or leaf can change in the loop's own state.

## Threat model

Same adversary as 0006: **whoever controls content the loop reads**, including the target
repository's own code. The difference is that it is assumed to control **one role**: the gate
user once a gate runs hostile code, or one leaf user once a model is misled. It is not assumed
to control the driver. In scope is any way for that role to:

- obtain a token from the minter, or reach the driver's process, environment or files;
- change bundle state, records or results other than its own output;
- change what another role runs or reads: a leaf's settings, prompt or memory, a gate's
  script, or the tree a later gate verifies;
- make the driver run code it supplies: git hooks, git config, a `PATH` entry, a Python
  module on the driver's import path.

Out of scope, as in 0006: the loop host (its hardening is #965), the maintainer, GitHub and the
model provider. The driver **parsing hostile artifacts** is in scope: it is the residual this
design moves risk onto, and section 4 deals with it.

## Design

### 1. Roles and users

Per loop, four users. The names are suffixes of the loop name, which `setup-loop-user.sh`
(0006 §5) creates:

| User | Runs | Reads | Writes | Holds | Network |
|---|---|---|---|---|---|
| `<loop>-driver` | `pdca` driver, publish, records | bundles, results, every role's output dir | bundle state, results, git refs, spool dirs | the minter socket (only member of the loop's minter group) | GitHub |
| `<loop>-build` | the Do leaf | its brief, its Do worktree | its Do worktree | the model key | model API |
| `<loop>-review` | reviewer, Check and advisory leaves | the worktree (read-only), the bundle | its own output dir | the model key | model API |
| `<loop>-gate` | every gate row and every git hook | a private copy of the tree | its gate-log dir, its copy | nothing | none, unless a check opts in |

All four share one group, `<loop>`, for the spool and output directories. Only
`<loop>-driver` is in the minter's per-loop group (0006 §5), so the minter's `SO_PEERCRED`
check already refuses the other three without any change to the minter.

Builder and reviewer are separate users on purpose. ADR-0005 (decorrelated reviewer) asks for
a reviewer that the builder cannot influence except through the artifact under review. With a
shared UID, a builder could write the reviewer's settings or memory files. With separate users,
it cannot.

### 2. Handoff: spool directories, no privilege transition

The driver never switches users. Each role user runs one long-lived systemd service
(`pdca-role@<loop>-<role>.service`) that watches its spool directory. To run a step, the
driver:

1. writes a job file (role, bundle, step, inputs as paths, a nonce) into
   `/var/lib/pdca/<loop>/spool/<role>/`, which the driver can write and the role can read;
2. waits for `/var/lib/pdca/<loop>/out/<role>/<nonce>/done`, in a directory the role can
   write and the driver can read;
3. validates and ingests the output (section 4).

The worker forks a fresh process per job, with a clean environment built from the job file
and nothing inherited from a previous job. Timeouts and cancellation go through the job file
(the driver writes `cancel`). The worker enforces them, and systemd's `RuntimeMaxSec` is the
backstop.

This handoff needs no `sudo` rule, no setuid launcher and no polkit rule for the driver.
The loop-host baseline (#965) forbids all three for the loop user, so the split costs nothing
against it. It also fits ADR-0003 (file-derived bundle state): a job and its result are files
that can be inspected afterwards.

### 3. Git across users

Git is where the roles meet, and where code crosses UIDs unless it is designed out.

- **The driver runs no repository-controlled code.** Every driver git call passes
  `-c core.hooksPath=/dev/null`, `-c core.fsmonitor=false`, an explicit `GIT_CONFIG_GLOBAL`
  and `GIT_CONFIG_NOSYSTEM=1`. It reads no worktree-local config that another role can write.
  `doctor` checks this with a probe hook and a probe `core.fsmonitor` that must not fire.
- **Hooks run as the gate user.** A hook the instance relies on (a pre-commit formatter, for
  example) becomes a gate row run as `<loop>-gate`, never as a side effect of `git commit`.
- **Repository ownership.** The main repository and its `.git` belong to `<loop>-driver`.
  The Do worktree is a separate clone that `<loop>-build` owns, not a `git worktree` sharing
  the driver's `.git`. The driver fetches from that clone into its own repository and never
  checks out the builder's refs in place. `safe.directory` is then never needed across users.
- **Gates verify a copy.** Before a gate round, the driver exports the tree to verify
  (`git archive` of the fetched commit) into the gate user's work directory. A gate cannot
  change the tree that a later gate, the reviewer or publish sees.

### 4. What the driver trusts from a role

Every role output is hostile input to the driver. The rules that already hold for leaf
artifacts (ADR-0004: no model writes the decision) extend to gates:

- outputs are read by path from the role's own output directory, with no symlink followed
  (`O_NOFOLLOW`, checked owner) and a size cap;
- structured outputs (gate rows, verdicts) are parsed by the existing deterministic parsers
  and rejected when they do not parse; nothing is `eval`'d or imported;
- the driver records which role produced each file, so §6 evidence carries provenance
  (milestone 0.61, #854).

### 5. Network per user

nftables matches on `meta skuid`. The same mechanism appears in #965 for blocking SSH to
GitHub:

- `<loop>-driver`: GitHub's API and git endpoints, the minter socket (local);
- `<loop>-build`, `<loop>-review`: the model provider's API only;
- `<loop>-gate`: nothing. A check row can set `network = "registry"` to reach a declared
  package registry, and `doctor` lists every row that does.

Leaf backends that also need a loopback port (#973) get it inside their bubblewrap namespace,
not through the host firewall.

### 6. What stays

- **Bubblewrap stays** inside each role user as defence in depth. The confinement code that
  #1196 moves into `leaf_confine` keeps working unchanged, now under a narrower UID.
- **Attended runs are unchanged.** The maintainer running `pdca flow` from their own account
  uses one process and one UID, as today, and `doctor` keeps warning about it (0006 §5).
- **The stub slice and the offline suite are unchanged.** The split is opt-in through
  `[loop] roles = "split"` in `pdca.toml`, Linux only, and only for loops set up with
  `setup-loop-user.sh`.

### 7. Seams in the code

The split needs one indirection per launch site, "run this step as role R", with an
in-process implementation for attended runs and a spool implementation for split loops:

- gate execution: `gates._run_one` and `gates._run_checks` (`template/src/pdca_harness/gates.py`);
- leaf launch: the builder launch block and `_sandbox_argv` in `leaves.py`, and the
  `leaf_confine` module after #1196;
- worktree creation: `template/src/pdca_harness/worktree.py`, which moves from `git worktree`
  to a builder-owned clone (section 3) in split mode.

### 8. Proof in `doctor`

Run as each role through its own worker, like the probe leaf in 0006 §6:

- the minter socket cannot be opened from `<loop>-build`, `<loop>-review` or `<loop>-gate`;
- no role can read another role's output directory, the driver's state, or the maintainer's
  home;
- no role can write the driver's repository, the spool of another role, or the driver's
  Python environment;
- each role's network reach matches section 5, judged by attempting the connection;
- a probe hook and a probe `core.fsmonitor` placed in the builder's clone do not run when the
  driver fetches from it.

## Alternatives considered

- **Bubblewrap only** (status quo, plus #1000). It needs no new users, but it covers leaves
  and not gates or hooks, and it depends on each backend's sandbox being available and
  correct (#973, #1003, #1097).
- **A root-owned launcher** that runs an argv as a role user on request (a socket service,
  like the minter). It is more flexible than spool workers, but it adds a privileged
  component that parses requests from the driver. The spool design keeps every privileged
  component out of the loop.
- **One disposable VM per job** (proposal 0005, #969). It is the strongest boundary and the
  right one for bug-track jobs, but too heavy for every gate round and leaf call of a local
  loop. The two compose: within a job VM, the same split can still apply.
- **One user per lane or bundle.** It isolates contributions from each other but not roles
  from each other. Gate code in a lane would still reach that lane's driver credentials. It
  can be layered on later if lanes need it.

## Graduation criteria

1. A loop on a pilot host runs a full cycle (Plan advisory, Do, gates, Check, publish) with
   `roles = "split"`, and the bundle's evidence matches an attended run of the same brief.
2. Every check in section 8 passes in `doctor`, and each one is shown to fail on a host
   where its condition is deliberately broken.
3. A planted hostile gate (it tries the minter socket, writes the driver's state and installs
   a hook) is contained, and the bundle records the failure rather than a pass.
4. The offline suite and the stub slice pass unchanged with the split off.
5. An ADR records the accepted design, and implementation issues are filed per section.

## Security impact

- **Removed:** a gate, hook or leaf reaching the minter, the driver's state or another role's
  inputs. This narrows 0006's assumption that the whole loop user is compromised to "one
  role is".
- **Added:** the driver as a parser of four roles' outputs (section 4), the spool and output
  directories as a new interface, and per-role firewall rules that `doctor` must keep
  checking.
- **Unchanged:** what a token can do on GitHub (0006 §§3–4) and the host baseline (#965).

The template ships no `.oss-scanner/threat_model.md`. The threat model this changes is
0006's; on acceptance, 0006's threat model section (or the ADR that succeeds it) names the
role users.

## Backward compatibility

Opt-in, with default off. Existing loops keep one loop user until `setup-loop-user.sh --roles`
adds the role users and `pdca.toml` sets `roles = "split"`. Bundles, records and the evidence
format are unchanged, except for the added provenance field (section 4).

## Open questions

1. **Toolchain caches.** Cargo, pip and npm caches per role user cost disk and cold starts. A
   shared read-only cache that only the driver fills is cheaper, but it lets the driver's
   fetches decide what gates run. Which one, or per toolchain?
2. **Reviewer and Check as one user or two.** They are both read-only, but Check signs off
   on evidence the reviewer may have produced. Is one `<loop>-review` user enough?
3. **Placement.** Keep this as its own proposal, or fold it into the loop-host baseline (#965)
   when that becomes a proposal?
