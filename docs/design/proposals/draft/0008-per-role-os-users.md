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

Code references are to `main` @ `02a45db`.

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
(0006 §5) creates. That script and the minter are not in the template yet (open question 6).
The table does not place every model leaf (open question 5):

| User | Runs | Reads | Writes | Holds | Network |
|---|---|---|---|---|---|
| `<loop>-driver` | `pdca` driver, publish, records | bundles, results, every role's output dir | bundle state, results, its own repository, the job sockets | the only UID the minter serves for this loop | GitHub |
| `<loop>-build` | the Do leaf | its brief, its own clone | its own clone, its output dir | the model key | model API |
| `<loop>-review` | reviewer, Check and advisory leaves | the staged reviewer inputs only | a disposable per-job clone, its output dir | the model key | model API |
| `<loop>-gate` | every gate row and every git hook | a per-job clone | that clone, its output dir | nothing | none, unless the job's class allows it |

**The minter serves the driver's UID only.** 0006's minter checks the caller's UID with
`SO_PEERCRED` against the UID registered for the loop's socket, not against a group. So
`setup-loop-user.sh --roles` re-registers the loop in the minter's allowlist (a file the key
user owns, written by the root-run setup step) with `<loop>-driver`'s UID, and removes the
former loop user's UID in the same step. The socket's directory group then holds
`<loop>-driver` alone. `doctor` checks both sides: the driver obtains a token, and each
other role is refused (section 8).

Builder and reviewer are separate users on purpose. ADR-0005 (decorrelated reviewer) asks for
a reviewer that the builder cannot influence except through the artifact under review. With a
shared UID, a builder could write the reviewer's settings or memory files. With separate users,
it cannot.

### 2. Handoff: one systemd unit per job

The driver never switches users, and it holds no `sudo` rule, setuid helper or polkit rule
(the loop-host baseline, #965, forbids all three). The user switch is done by systemd, from
unit files that root installs at setup and the loop cannot change.

Each role has one or more **job sockets** (`/run/pdca/<loop>/<role>[-<class>].sock`, owned by
root, group `<loop>-driver`, mode `0660`) with `Accept=yes`. Every connection starts a fresh
instance of a root-owned template unit, `pdca-<role>@.service`, which sets:

- `User=<loop>-<role>`, `NoNewPrivileges=yes`, `KillMode=control-group`;
- `RuntimeMaxSec=` as the hard ceiling for that role's class;
- **isolation from other jobs of the same role**, which share its UID, so file modes cannot
  separate them: `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes`,
  `TemporaryFileSystem=/var/lib/pdca` with `BindPaths=` of that job's own directory only (a
  sibling job's directory does not exist in the namespace, so it can be neither read nor
  written), and `PrivatePIDs=yes` (systemd 257 or later), so the job cannot see, signal or
  ptrace a sibling's processes. A unit that cannot set up these namespaces does not start.
  Nothing from an earlier job survives: stopping the unit kills its whole cgroup;
- the network policy of the class (section 5).

The driver writes a job file (role, bundle, step, inputs, a fresh nonce) into the role's spool,
connects to the socket and sends the nonce. The unit runs a fixed, root-owned runner, which
reads the job file, prepares the job directory and executes the step. Output goes to
`/var/lib/pdca/<loop>/out/<role>/<nonce>/`.

**Timeouts.** `RuntimeMaxSec` bounds every job, whatever the job does to its own runner. The
driver also keeps its own deadline per step. When that deadline passes it records the step as
failed, retires the nonce and ignores any output that arrives later. A per-row timeout
shorter than the class ceiling is enforced by the runner and is therefore best effort against
a hostile job. The ceiling and the driver's deadline are what hold.

**Exit status, observed outside the role.** An `Accept=yes` instance can be unloaded as soon
as it ends, before the driver asks systemd about it. So the unit records its own result. Two
fixed, root-owned helpers run with full privileges (the `+` prefix):

- `ExecStartPre=+` reads one line from the connection: the nonce, which must match a strict
  pattern and name an existing job file in the spool. The helper binds it to this invocation
  by writing `$INVOCATION_ID` to `/run/pdca/<loop>/status/<nonce>.start`.
- `ExecStopPost=+` writes `$SERVICE_RESULT`, `$EXIT_CODE` and `$EXIT_STATUS`, which systemd
  passes to it, to `/run/pdca/<loop>/status/<nonce>.result`.

The status directory belongs to root, and the driver can read it but no role can. The driver
reads the result from there, never from anything the role wrote (section 4). These two
helpers are the only privileged code that sees input from the loop, and that input is one
line, checked against a pattern.

### 3. Git across users

Git is where the roles meet, and where code crosses UIDs unless it is designed out.

- **The driver runs no repository-controlled code.** Every driver git call passes
  `-c core.hooksPath=/dev/null`, `-c core.fsmonitor=false`, an explicit `GIT_CONFIG_GLOBAL`
  and `GIT_CONFIG_NOSYSTEM=1`. `doctor` checks this with a probe hook and a probe
  `core.fsmonitor`, neither of which may fire.
- **No user opens another user's repository.** Commits cross users only as **git bundle
  files**. The driver makes a bundle of the base (and the pinned refs) for the builder, which
  clones its own repository from it. When Do ends, the builder writes a bundle of its result
  to its output dir. The driver opens that file as in section 4 and copies the size-bounded
  bytes into a driver-owned staging directory. `git bundle verify` and `git fetch` both run
  against that copy, so the commit the driver records comes from the bytes it checked, even
  if the builder's file changes afterwards. Reading a bundle file opens no foreign
  repository, so neither side needs a `safe.directory` exception, and git's ownership check
  never fires.
- **Hooks run as the gate user.** A hook the instance relies on (a pre-commit formatter, for
  example) becomes a gate row run as `<loop>-gate`, never as a side effect of `git commit`.
- **One pinned commit for everyone.** After the fetch, the driver pins the candidate commit
  ID. Gates, the reviewer, Check and publish all receive that commit, and the bundle records
  it. The builder's clone can keep changing afterwards without effect: nothing reads it again.
- **The driver derives the patch.** `patch.diff`, which the per-fix verifier and the reviewer
  apply, is written by the driver as the diff from the pinned base to the pinned candidate,
  in its own repository. A patch the builder wrote is ignored. So the tree C4 proves
  red→green on is the tree that review and publish use.
- **Each gate job gets its own clone.** For every gate job the driver makes a bundle holding
  the candidate commit and the base the row needs. The base is the **commit recorded for the
  bundle** (ADR-0023, pinned base per bundle; open question 6), never the named ref resolved
  again at dispatch. Today `gates._run_one` hands the per-fix verifier its base in one of
  `PDCA_BASE`, `PDCA_VERIFY_BASE` or `PDCA_BRIEF_BASE`, as a symbolic ref, and as a commit
  only in a round that defers a settled row
  (`template/src/pdca_harness/gates.py:1541-1555`, `:1622-1629`). In split mode the same
  variable names the recorded commit. The job clones from the bundle into its private job
  directory. A per-fix verifier following `engine/scripts/run-verify.sh` can
  reset to its base and prove red→green in a real repository. `export-ignore` paths are
  present, unlike in a `git archive`, and no row can change what a later row verifies. The
  bug track's verify jobs take the archive instead (open question 10).
- **The reviewer gets a disposable, writable clone.** Per review job, the driver makes a
  bundle of the pinned base, and the job clones it into its private job directory and applies
  the driver-derived `patch.diff` uncommitted. That is the state the reviewer's own red→green
  rerun expects today (`git stash`, run, `git stash pop`; ADR-0005), and the job can change it
  freely without reaching the driver's repository. The contract `leaves._reviewer_target`
  holds today (the reviewer sees the tree that is gated and published) carries over.
- **The reviewer sees only its allowlisted inputs.** The driver stages the files the reviewer
  sandbox is seeded with today into the job directory. The review user has no read access to
  the bundle itself, so the builder's `build-notes.md` and anything else ADR-0005 keeps from
  the reviewer stays out of reach, even under a backend with no sandbox of its own.

### 4. What the driver trusts from a role

Every role output is hostile input to the driver. The rules that already hold for leaf
artifacts (ADR-0004: no model writes the decision) extend to gates, and to the files
themselves:

- **Reading an output.** The driver walks the path from its own fixed root, one component at
  a time with `dir_fd`. Every directory is opened `O_NOFOLLOW | O_DIRECTORY`, and the file
  `O_NOFOLLOW | O_NONBLOCK`. It then `fstat`s the open file and requires a regular file owned
  by the expected role user, and reads at most a fixed size. A symlink anywhere in the path, a
  FIFO, a device or an oversized file fails the step. This is all stdlib (ADR-0024).
- **Parsing.** Structured outputs (gate rows, verdicts) go through the existing deterministic
  parsers and are rejected when they do not parse. Nothing is `eval`'d or imported.
- **A result file is not proof that a step ran.** The driver first checks the recorded
  service result (section 2). If the job did not complete (a timeout, a signal, a core dump,
  a failed start or a missing result record), the row fails. If it did complete, its exit
  status is classified by today's rules (`template/src/pdca_harness/gates.py:99-105`): 0 is
  a pass candidate, 77 from any gate row is UNVERIFIABLE and becomes `NEEDS-HUMAN`
  (ADR-0006), and any other status fails. A row counts
  as `pass` only when the status is 0 **and** the row file parses as a pass. UNVERIFIABLE is
  never a pass. A missing or unreadable file, or a file that disagrees with the status, fails
  the row closed (AGENTS.md: a gate fails closed). The gate UID controls the file, and it can still forge a pass of code it was asked
  to run: a hostile target can always make its own tests pass. That is the red→green
  evidence's job (ADR-0006), not this design's. What this design rules out is a pass recorded
  for a job that never ran, crashed, or was killed.
- **Provenance.** The driver records which role, job unit and commit produced each file, so
  §6 evidence carries provenance. #854 closed in 0.61 with the driver refusing or ignoring
  what a builder writes into the bundle and voiding a gate run that touches evidence; a
  lasting record of who wrote a file is what #1287 still asks for.

### 5. Network per role and per job

- **Leaves** (`<loop>-build`, `<loop>-review`) have one fixed policy each: the model
  provider's API only. nftables matches their UID (`meta skuid`), the same mechanism #965
  uses to block SSH to GitHub.
- **The driver** reaches GitHub's API and git endpoints, and the minter socket locally.
- **Gates** are isolated by **job unit, not by UID**, because the gate UID runs both kinds of
  job. Every boundary here makes the unit fail to start when it cannot be applied, rather than
  start without it. The default gate socket's units set `PrivateNetwork=yes`, a namespace
  with loopback only. A check row that sets `network = "registry"` is sent to a separate
  socket, `gate-registry.sock`, whose units join a prepared network namespace
  (`NetworkNamespacePath=`) whose only route leads through nftables rules allowing the
  declared package registry. If that namespace is missing, the unit does not start. Opening
  the registry for one job never opens it for another, and `doctor` lists every row that opts
  in. A gate that starts containers, or relies on an incremental build, has no stated path
  yet (open question 7).
- **Leaves fail closed too.** The leaf units' `ExecStartPre=+` helper checks that the loop's
  nftables table is loaded, and refuses to start the job when it is not. A host where the
  firewall was flushed after `doctor` last ran does not run leaves without it.

Leaf backends that also need a loopback port (#973) get it inside their bubblewrap namespace,
not through the host firewall.

### 6. What stays

- **Bubblewrap stays** inside each role user as defence in depth. The confinement code, in
  `leaf_confine` since #1196, keeps working unchanged, now under a narrower UID. Which copy
  of it a role user runs is open question 8.
- **Attended runs are unchanged.** The maintainer running `pdca flow` from their own account
  uses one process and one UID, as today, and `doctor` keeps warning about it (0006 §5).
- **The stub slice and the offline suite are unchanged.** The split is opt-in through
  `[loop] roles = "split"` in `pdca.toml`, Linux with systemd 257 or later only, and only for loops set up
  with `setup-loop-user.sh --roles`.

### 7. Seams in the code

The split needs one indirection per launch site, "run this step as role R and return its
recorded status and output paths". There is an in-process implementation for attended runs
and a job-socket implementation for split loops:

- gate execution: `gates._run_one` and `gates._run_checks` (`template/src/pdca_harness/gates.py`);
- leaf launch: the builder launch block in `leaves.py`, and `_reviewer_target` there
  (`template/src/pdca_harness/leaves.py:6143`) for the pinned snapshot; `_sandbox_argv`
  (`template/src/pdca_harness/leaf_confine.py:1330`) and the rest of the confinement in
  the `leaf_confine` module (#1196);
- worktree creation: `template/src/pdca_harness/worktree.py`, which in split mode moves from
  `git worktree` to bundle-seeded clones (section 3).

### 8. Proof in `doctor`

Run as each role through its own job socket, like the probe leaf in 0006 §6:

- the driver obtains a token from the minter, and `<loop>-build`, `<loop>-review` and
  `<loop>-gate` are refused, as is the former loop user's UID;
- no role can read another role's output directory, the driver's state, or the maintainer's
  home;
- no role can write the driver's repository, another role's spool, or the driver's Python
  environment;
- two concurrent jobs of the same role can neither read nor write each other's job
  directory, nor see, signal or ptrace each other's processes, and no process of a job
  survives its unit;
- a job's result is still readable after its unit has been unloaded, and a fast job that
  exits 0 is recorded as completed;
- a gate job does not start when its network namespace is missing, and a leaf job does not
  start when the loop's nftables table is not loaded;
- a default gate job cannot connect anywhere, a registry-class job reaches only the
  registry, and each leaf reaches only the model API, judged by attempting the connection;
- a probe hook and a probe `core.fsmonitor` in the builder's clone do not run when the driver
  fetches the builder's bundle;
- a probe gate that writes a `pass` row and exits non-zero is recorded as a failure, as is a
  probe that replaces its output with a symlink or a FIFO, and a probe verifier that exits 77
  is recorded as `NEEDS-HUMAN`;
- a probe review job cannot read the bundle's `build-notes.md`.

## Alternatives considered

- **Bubblewrap only** (status quo, plus #1000). It needs no new users, but it covers leaves
  and not gates or hooks, and it depends on each backend's sandbox being available and
  correct (#973, #1003, #1097).
- **Long-lived worker services**, one per role user, polling a spool. They are simpler, but
  every job of a role shares one process tree and one network policy. Timeouts, cleanup and
  exit status are then enforced by the role itself, which the threat model assumes may be
  compromised. Per-job units move all three to systemd.
- **A custom root-owned launcher** that runs an argv as a role user on request. It adds a
  privileged component that parses requests from the driver. Socket activation gets the same
  user switch from root-owned unit files, with no privileged parser.
- **One disposable VM per job** (proposal 0005, #969). It is the strongest boundary and the
  right one for bug-track jobs, but too heavy for every gate round and leaf call of a local
  loop. The two compose: within a job VM, the same split can still apply (open question 10
  names one place where the two differ).
- **One user per lane or bundle.** It isolates contributions from each other but not roles
  from each other. Gate code in a lane would still reach that lane's driver credentials. It
  can be layered on later if lanes need it.

## Graduation criteria

1. A loop on a pilot host runs a full cycle (Plan advisory, Do, gates, Check, publish) with
   `roles = "split"`, and the bundle's evidence matches an attended run of the same brief
   (what "matches" means is open question 9).
2. Every check in section 8 passes in `doctor`, and each one is shown to fail on a host
   where its condition is deliberately broken.
3. A planted hostile gate (it tries the minter socket, writes the driver's state and installs
   a hook) is contained, and the bundle records the failure rather than a pass.
4. The offline suite and the stub slice pass unchanged with the split off.
5. An ADR records the accepted design, and implementation issues are filed per section.

## Security impact

- **Removed:** a gate, hook or leaf reaching the minter, the driver's state or another role's
  inputs. This narrows 0006's assumption that the whole loop user is compromised to "one
  role is". It holds for the leaves the role table places; for the others see open
  question 5.
- **Added:** the driver as a parser of four roles' outputs (section 4), the job sockets,
  spool and output directories as a new interface, root-owned unit files, a runner and the two
  privileged status helpers (section 2) that setup installs, and per-role and per-slice firewall rules that `doctor` must keep checking.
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
3. **`DynamicUser=` for gate jobs.** systemd can give each gate job a fresh, ephemeral UID,
   which would add a UID boundary between jobs on top of the namespaces section 2 requires.
   Does handing output back to the driver stay simple enough to be worth it?
4. **Placement.** Keep this as its own proposal, or fold it into the loop-host baseline (#965)
   when that becomes a proposal?
5. **[OPEN] Leaves with no user.** The role table places the Do leaf, the reviewer, Check
   and the advisory leaves. It does not place the publisher leaf, the sizer, the splitter
   or the Plan advisory leaves, and graduation step 1 runs a cycle with Plan advisory and
   publish in it. Only a claude publisher is sandboxed today (architecture §8.10). If it ran
   as `<loop>-driver`, a model leaf would hold the one UID the minter serves, and the
   "Removed" line under Security impact would not hold for it. Which user runs each?
6. **[OPEN] What must exist first.** `setup-loop-user.sh` and the minter are proposal
   0006's (draft) and are not in the template. The host baseline the design leans on is
   #965, an issue and not yet a proposal. The base commit recorded per bundle is ADR-0023
   (Proposed, #946). Graduation names none of them: does this proposal wait for all three,
   or state what it needs from each and start with stand-ins?
7. **[OPEN] Container-backed and incremental gates.** Every gate job gets a fresh clone in
   a private namespace, and nothing of it survives the job. A gate that starts containers
   has no path here: the driver expects such gates
   (`template/src/pdca_harness/gates.py:1642`), #965 fails a loop user in the `docker`
   group, and the units as described say nothing of rootless containers. Build output is
   cold for every row and every review job as well, which question 1 does not cover; it
   is about download caches.
8. **[OPEN] Which copy of the driver a role runs.** Leaf launch and confinement are Python
   in the instance's rendered `src/` (ADR-0007), owned by the driver's user and at
   whatever version the instance was last updated to. Section 2's runner is fixed and
   root-owned. Does a role user run the instance's copy read-only, or a copy root
   installed, and who keeps that one in step after `copier update`?
9. **[OPEN] "Matches an attended run".** Graduation step 1 compares a split run's evidence
   with an attended run of the same brief. Two runs of a model leaf do not produce the
   same patch or review, so "matches" needs a definition: the same files and record
   fields present, the same gate verdicts with a stubbed leaf, or something else.
10. **[OPEN] A repository for gates, an archive for the bug track.** Section 3 gives each
    gate job a clone because a per-fix verifier resets to its base in a real repository
    and `export-ignore` paths are missing from a `git archive`. The bug track's verify
    jobs run from a `git archive` export with no `.git` (ADR-0021 §1, proposal 0005
    section 1). A target whose tests need either would fail there for a reason that is
    not the bug, and a test that fails on every run counts as red. If the split applies
    inside a job VM, as Alternatives says, which of the two does a verify job get?
