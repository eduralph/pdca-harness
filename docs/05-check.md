# Step 05 — Check: gates, reviewer, sign-off, and publish

← [04 Do](04-do.md) · [Index](README.md) · next: [06 Act →](06-act.md)

**Beat: Check.** The substance of the harness, and the biggest beat by far —
because Check isn't just gates and a reviewer. Per the model, **sign-off and
publish are steps of Check too**: gates and the reviewer run unattended
(**full** automation); sign-off is the human completing Check (**instrumented**
— touch point #2); publish is Check's closing work, turning an accepted bundle
into a contribution. One beat, four parts, only one of them human.

```mermaid
flowchart LR
    BUILT --> gates["gates (deterministic)<br/><small>check-gates.{md,json}</small>"]
    gates --> reviewer["reviewer (advisory)<br/><small>check-review.md</small>"]
    reviewer --> assemble["assemble SUMMARY"]
    assemble --> AWAITING_SIGNOFF["AWAITING_SIGNOFF<br/><small>driver stops here</small>"]
    AWAITING_SIGNOFF --> signoff["sign-off (§9)<br/><small>human — touch point #2</small>"]
    signoff --> COMPLETE
    COMPLETE --> publish["publish<br/><small>draft PR</small>"]
```

Two parts follow: [**how to use**](#how-to-use) it — the commands, and two
real worked examples (an unattended iterate round followed by an accept, and a
human reject) — then [**how it works**](#how-it-works) underneath: the 5/5/1
model, the leaves involved, gate mechanics, the reviewer's isolation sandbox,
SUMMARY assembly, the C6 accept-guard, and how a batch publishes as waves.

## How to use

### The gates run automatically

The gates you wired in [step 01](01-render-and-integrate.md) run as part of
`pdca flow` — nothing to type. Each emits a row: check, result, oracle, the rule
it belongs to, its evidence, and whether it's gating. Here is the real
`results/issue_779/check-gates.md`, from the round that was accepted:

```markdown
# Check gates — issue_779

**Overall (gating): pass**

The Check 5/5/1: 5 correctness · 5 conformance · 1 validation.

## Correctness (5)

| Check | Result | Oracle | Rule | Evidence | Gating |
|---|---|---|---|---|---|
| C1 Spec | none | brief.md | — | — | no |
| C2 Reproduction (red pre-fix) | none | (no gate configured) | — | — | no |
| C3 Change | none | patch.diff | — | — | no |
| C4 Wyrd gate: cargo xtask ci (fmt/clippy/build/test/deny/conformance) | pass | ./engine/xtask.sh ci | C4-ci | xtask ci: all checks passed | yes |
| C4 per-fix red->green: this patch's test red pre-fix, green post-fix | pass | ./engine/scripts/run-verify.sh | C4-verify | run-verify.sh: PASS — red without the fix, green with it (1 test(s) ran red). | no |
| C4 diff coverage: changed lines executed by the patch's tests | unverifiable | ./engine/scripts/run-diff-cov.sh | C4-diff-cov | the -p wyrd-server --test s3_server_version_header target executed 0 tests, so diff coverage was not measured | no |
| C5 surviving mutants on the bundle diff (cargo mutants --in-diff) | pass | scripts/mutants-in-diff | C5-mutants | 10 mutants tested in 2m: 8 caught, 2 unviable | no |

## Conformance (5)

| Check | Result | Oracle | Rule | Evidence | Gating |
|---|---|---|---|---|---|
| T1 Structure | none | (no gate configured) | — | — | no |
| T2 Shape | none | (no gate configured) | — | — | no |
| T3 Runtime | none | (no gate configured) | — | — | no |
| T4 batched multi-pass rubric review (3x codex, union, triaged) | pass | scripts/review-branch --bundle | T4-batch-review | review-branch: 0 blocking, 0 recorded-rejected, 0 noise-dropped -> /home/eddie/wyrd/wyrd-pdca/results/issue_779/review-b | yes |
| T4 contribution artifacts complete (user-impact opener + tracker id in both) | deferred | scripts/pdca contribcheck | T4-contribution | pr-description.md not drafted yet — the substantive T4 audit of the contribution artifacts runs at publish | yes |
| T4 tikv feature compiles (crate + server selection arms) | pass | WYRD_TIKV_TOOLCHAIN=1 sh -c 'cargo clippy -p wyrd-metadata-tikv --features tikv --tests && cargo clippy -p wyrd-server --features tikv,etcd --tests' | host-tikv |     Finished `dev` profile [unoptimized + debuginfo] target(s) in 13.14s | yes |
| T5 Judgment | none | reviewer + human sign-off | — | — | no |

## Validation (1)

| Check | Result | Oracle | Rule | Evidence | Gating |
|---|---|---|---|---|---|
| Validation — fitness-to-purpose | none | human at sign-off | — | — | no |
```

**`Overall (gating): pass`, with one row `unverifiable` and one `deferred`.**
Every gating row passed: the whole-tree `cargo xtask ci`, the batched rubric
review, the host-CI `tikv` build. The per-fix red→green proof passed too, and
says *how* — "1 test(s) ran red" — because a red leg in which no test ran would
prove nothing (that is a lesson Wyrd's Act log paid for, [step 06](06-act.md)).
The two rows that didn't say `pass` are telling you two different things. The
`deferred` row is normal: the contribution check audits a commit message and a
PR body that don't exist yet, so its verdict is owed at publish, not to you. The
`unverifiable` row is not: the diff-coverage run compiled a test target that
executed zero tests, so it could *measure nothing* — which is neither pass nor
fail, and becomes a NEEDS-HUMAN item below. Hold on to that row; it turns out to
be the most instructive line on this page.

You can also run the gate set standalone, the same code the driver and CI both
call:

```bash
pdca gates 779                  # this bundle's gates, printed; SUMMARY untouched
pdca gates --working-tree       # repo-scoped gates only — the CI merge re-gate
pdca gates --promotions         # advisory checks clean for their promote_after cycles
```

`--promotions` is the **promote-a-check** workflow: give a check
`promote_after = N` in `pdca.toml` and this lists the advisory checks that have
**passed in their N most-recent frozen cycles** — earned promotion from
advisory to gating. It's a hint; you flip `gating = true` yourself, nothing is
auto-mutated. That's the Act "promote a check" delta, with a concrete trigger
(issue #156). Wyrd's `C4-verify` row carries `promote_after = 3` for exactly
this.

If your project already single-sources its gates in its own runner (`cargo
xtask`, `make`, `just`, …), don't re-declare them in `pdca.toml` —
**delegate**. Set a runner and give each check a bare `subcmd`; that is what
Wyrd's `C4-ci` row is:

```toml
[gates]
runner = "./engine/xtask.sh"     # cd's into $PDCA_WORKTREE and execs `cargo xtask "$@"`
checks = [
  { id = "C4-ci", tier = "C4", label = "Wyrd gate: cargo xtask ci (fmt/clippy/build/test/deny/conformance)", subcmd = "ci", gating = true, scope = "repo" },
  # ...
]
```

PDCA runs `./engine/xtask.sh ci` — `cargo xtask ci` in the cycle's worktree —
and maps the result onto the 5/5/1; the host runner stays the single source of
truth, and PDCA only orchestrates it. A row with its own `cmd` (every other Wyrd
row) runs as written. Set the runner at render time with the `gates_runner`
copier question, or later in `pdca.toml`.

A runner given as a relative path (`./engine/xtask.sh`, `engine/xtask.sh`,
`../tools/x.sh`) is **relative to the instance root**, the directory of
`pdca.toml`, in every place a gate runs: Check, `gates --working-tree`, the
re-gate between waves, publish, and `host_ci` rows (issue #1293). An absolute
path is used as it is, and a name with no `/` is looked up on `PATH`. A few
things follow for a relative one:

- **The script must test `$PDCA_WORKTREE`**, not its own directory. The re-gate
  and `host_ci` rows also start it in that tree; Check's other rows start it in
  the instance root. `gates --working-tree` sets no `$PDCA_WORKTREE`: there the
  tree is the working directory.
- **The instance root's copy is the one that runs**, also where the tree under
  test has a file at the same path, as it does when the instance lives inside
  its target repo. Before #1293 the re-gate ran the tree's own copy.
- **A script of the target repo is a `cmd`, not a runner.** `runner =
  "./gradlew"` for `host_ci` rows used to find the target's file and is a
  configuration error now. Write the row as `{ cmd = "./gradlew check" }`: a
  `host_ci` row's `cmd` still runs from the patched tree.
- **Only the first word is looked up.** The rest is passed on as written, so
  `sh ./engine/xtask.sh` does not work in the re-gate or a `host_ci` row: make
  the script executable and the first word.

The first word of any runner has to name the program itself. `~`, variables and
wildcards are not expanded in it, also not in an absolute path: `/opt/$ARCH/x.sh`
is looked up as written. Nor can it be a command of the shell, as in
`. ./engine/env.sh && cargo xtask`, a variable assignment
(`CI=1 ./engine/xtask.sh`) or a comment. Put such a command into a script and
name that as the runner, or give the row its own `cmd`.

A runner that is unset, not on `PATH`, missing, not a file or not executable is
a **configuration error**: nothing is run, and the row fails with the runner as
you wrote it and the path it was looked up at. When that is all that failed, the
line that stops a wave or holds a carried prerequisite, and publish's refusal,
say `configuration error of [gates] runner` instead of blaming the fixes: fix
the runner and run the same command again. A script that does start and exits
non-zero is an ordinary red, also with a broken `#!` line, for which the shell
reports 127.

### Adding a second opinion

The `reviewer` leaf is configured for you already ([step 01](01-render-and-integrate.md)).
For **other lenses** — correctness bugs the patch introduces,
reuse/simplification/efficiency cleanups — add **advisory reviewer leaves**
(issue #64): an open `[[leaves.advisory]]` list in `pdca.toml`, each a
role-distinct, model-agnostic (`family` + `argv`) leaf. Each writes
`check-advisory-<id>.md`; its `- NEEDS-HUMAN —` findings fold into §6 like the
reviewer's, and they're **always advisory** (never gate). Condition one on a
brief field with `when = { field = …, substring = … }` (e.g. run a deeper
review only when the brief says so). A shipped `code-review` agent realizes
the correctness+cleanup lens; a second shipped agent, `adversary` (issue #151),
is a **refutation** lens — it tries to *disprove* the red→green evidence and the
reviewer's verdict, defaulting to "refuted" when uncertain. Wyrd runs both, on
every bundle, from opposite vendors to its reviewer and builder respectively:

```toml
[[leaves.advisory]]
id = "adversary"
role = "refute the red→green evidence and the reviewer's verdict; find the input that breaks the fix"
mode = "command"
family = "claude"
model = "opus"
effort = "xhigh"
argv = ["claude", "-p", "--agent", "adversary", "--permission-mode", "acceptEdits", "--allowedTools", "Read,Bash,Grep,Glob"]

[[leaves.advisory]]
id = "code-review"
role = "correctness bugs the patch introduces; reuse, simplification and efficiency cleanups"
mode = "command"
family = "codex"
agent = "code-review"
model = "gpt-6-astra"
effort = "xhigh"
argv = ["codex", "exec", "--sandbox", "workspace-write", "--skip-git-repo-check"]
```

The adversary used to be conditional on `Difficulty: high`, and the code-review
lens did not run at all. An Act review made both always-on after a post-merge
review found three defects on a `medium` bundle that had got no adversary pass
([step 06](06-act.md)). Here is how the adversary
opened on 779 — note that it *re-ran* the proof and then attacked it:

```markdown
**Verdict: I could not refute the fix.** I re-ran the red→green myself, wrote four mutants of
partial fixes, sent edge-case requests to the real binary, and ran the release-step
comparison against crafted inputs. Everything held. The two NEEDS-HUMAN items below are
about the gate evidence (diff coverage, batch review), not about the patch.
```

**Automatic vendor complement (issue #200).** Cross-vendor decorrelation is the
ideal, but the builder that *actually* runs isn't fixed — an explicit `Do
model` (#167), difficulty routing (#134), or escalation (#135) can pick Codex
for one bundle and Claude for the next, which can leave a statically-configured
advisory *same-vendor* as the builder. Opt into
`[leaves.advisory_selection] mode = "vendor-complement"` to let the driver do
the pairing: it treats the `[[leaves.advisory]]` list as a **vendor pool** and
runs the single leaf whose `family` differs from the builder that ran. Declare
one leaf per vendor (same `role`, different `family`) and a Codex-built bundle
gets the Claude advisory while a Claude-built bundle gets the Codex one, with
no per-brief edits. If no leaf differs from the builder it falls back to the
first applicable leaf and files the lapse as a §6 `NEEDS-HUMAN` so you can see
decorrelation didn't hold. Wyrd uses this mode for its *plan* reviewer
([step 03](03-plan.md)) and declares its two Check lenses explicitly instead, one
per vendor, so every patch is read by both.

### Trying the build by hand — `pdca try <id>`

Some §6 rows are irreducibly a **run-it-yourself** call — a GUI/visual repro,
or the validation act ("is this the right thing?") for a change no headless
test can exercise. `pdca try <id>` closes that gap: it **materializes the
patched build on demand from the bundle's `patch.diff`** and hands you the
terminal so you can drive the app and see the fix for yourself:

```bash
pdca try 779
```

It runs the project's `[manual_test].cmd` — for Wyrd,
`cargo run -p wyrd-server --bin wyrd -- demo` — from `$PDCA_WORKTREE`, and
imposes no timeout — you quit the app to return. It's **advisory**: it decides
nothing and mutates nothing in the bundle; you record what you saw in a
Manual-verification note and carry it into the §9 sign-off, below. It works for
**any built/parked bundle in turn** — exactly the batch-then-review cadence,
where you `pdca try` each bundle as you sign it off. Needs `[driver].worktree`
on and a configured `[manual_test].cmd`; otherwise it prints a one-line hint
and changes nothing.

### What a real §6 looks like, and clearing it

The driver folds brief + gates + review into `SUMMARY.md`. Here is the real
§6 from issue 779's accepted round — the gate row that measured nothing, the
reviewer's one open judgment, and the adversary's two findings, turned into
explicit, adjudicable questions (shown already cleared, `- [x]`; one further
row, which restates the diff-coverage finding in the first round's wording, is
omitted here):

```markdown
## 6. NEEDS-HUMAN — items the human must clear before sign-off
- [x] Validation — fitness-to-purpose — Decide whether the native evidence suffices for client version-keying now and accept release-time observation, or require an out-of-band distribution run — Docker packaging and the installed tarball's VERSION equality were not exercised (`brief.md:192`; `target/.github/workflows/release.yml:112`).
- [x] **The `C4-diff-cov` row gives the wrong reason.** `check-gates.json` says the target "executed 0 tests" and the log guesses at a compiled-out cfg. The real cause is in `gate-logs/C4-diff-cov.log`: `error[E0433]: cannot find 'version' in 'crate'` at `crates/server/src/cli.rs:2657`, compiled in `/home/eddie/wyrd/wyrd-cov`. That coverage checkout is on a base without #778. The module exists on the real base (`crates/server/src/version.rs:48`), and the patch builds there (C4-ci, C4-verify, and my own run). So this is a stale harness worktree, not a patch defect. Diff coverage has not been measured for this round. Refresh the coverage checkout onto the bundle base if you want a coverage figure.
- [x] **The `T4-batch-review` pass looks thin. Check it before counting it as the rubric's "one deep, multi-pass review".** `gate-logs/T4-batch-review.log` shows "3x codex" finishing in 26.8 s with `0 blocking, 0 recorded-rejected, 0 noise-dropped`. Zero findings of any kind, not even dropped noise, from three passes over a ~650-line diff fits an empty or cached result just as well as a clean one. I can't open `results/issue_779/review-batch.md` from here. Confirm it holds three real passes over this diff.
- [x] C4 diff coverage: changed lines executed by the patch's tests unverifiable — the -p wyrd-server --test s3_server_version_header target executed 0 tests, so diff coverage was not measured
```

This is the harness working as designed: the deterministic gates proved
correctness (`C4-ci` and `C4-verify` green, the adversary unable to refute) and
*surfaced* everything they couldn't adjudicate — the one question only a
maintainer can answer (is native evidence enough, or do we spend a Docker run
before shipping?), and two findings that are **about the harness, not the
patch**: a gate row whose stated reason was wrong, and a gating review whose
26-second clean pass looked like no review at all. You aren't re-reading the
whole diff; you're answering four pointed questions. And those two
harness-shaped findings don't stop here — [step 06](06-act.md) shows what the
next Act review made of them.

### Signing off — the four dispositions

```bash
pdca signoff <id> --accept        # the fix is good → COMPLETE, ready to publish
pdca signoff <id> --iterate-do    # right spec, wrong build → rebuild against same brief
pdca signoff <id> --iterate-plan  # the spec itself was wrong → re-author the brief
pdca signoff <id> --discontinue   # this doesn't belong in the cycle → abandon
```

Add `--by "Name"` to set attribution and `--delta "…"` to record the rationale
on an iterate. `--accept` is refused while any §6 item is unchecked (the C6
guard, below); the other three are not — you can redirect or abandon a bundle
with §6 still open.

**The simple case.** For 779's second round, the gates proved correctness and
the §6 items above were all cleared, so the maintainer accepted. The real
`results/issue_779/SUMMARY.md` §9:

```markdown
## 9. Check sign-off                     ← human completes Check here
- Disposition confirmed / overridden:
- Outcome: merged-wider
- Iteration delta (if iterating):
- By / date: Eduard Ralph / 2026-10-10
```

`Outcome: merged-wider` ⇒ state `COMPLETE`. The bundle is frozen and ready for
publish, below.

**The instructive case.** Acceptance is the boring path — the cycle earns its
keep on **iteration**, when something is caught that the gates can't see. 779's
*first* round went red→green just as cleanly, and the adversary couldn't refute
it either. But the review leaves found two things in the patch that no gate
owns: a sentence the patch added to the threat model claimed something false about what
a release binary discloses, and the release workflow's new shell comparison
could pass without comparing anything (two unquoted operands). Wyrd runs
`[driver].auto_iterate = true`, so the driver didn't wait for a human: both
findings are implementation work, so it recorded `iterate-do` itself and rebuilt,
while the one finding that needs human judgment was held back in
`deferred-findings.json` and re-surfaced in the next round's §6. The real
`iteration-v1/SUMMARY.md` §9, trimmed:

```markdown
## 9. Check sign-off                     ← human completes Check here
- Disposition confirmed / overridden:
- Outcome: iterated-to-Do
- Iteration delta (if iterating): Auto-iterate (round 1): rebuilding for the implementation-level findings — ... `docs/design/architecture/14-threat-model.md:89` says the identity an anonymous caller learns is "(a commit, never a claim about the working tree)". That is false for the binaries operators actually run. `cargo xtask dist` derives the release version with `git describe --tags --always --dirty` ... Fix: reword the parenthetical to match `crates/server/src/version.rs:26-30` ...; `.github/workflows/release.yml:122` ...: the release version comparison can falsely pass because `$wire` and `$shipped` are unquoted. Duplicate `Server` headers yield newline-separated values, so `[` receives extra operands and errors; inside an `if` condition, `set -e` does not stop execution, and the mismatch branch is skipped. ... Quote both operands, escaping the quotes for the outer Docker command, update the pinned fixture, and verify malformed/duplicate values fail.. Deferred, not addressed here: 1 finding(s) that need human judgment, held in deferred-findings.json for the human at handover — not build work
- By / date: auto-iterate / 2026-10-10
```

What happened mechanically:

1. **Round 1** built a fix whose *production change was correct* — `C4-ci` green,
   `C4-verify` red→green, "no builder-fixable defect" from the adversary's
   mutants — but whose *prose and release check* were wrong in ways only a
   reader catches: a doc row overstating a security property, and a shell test
   that would never fail.
2. The driver recorded `iterate-do` (`By / date: auto-iterate`), archived the
   attempt into `iteration-v1/`, carried the rationale into `brief.md` as an
   `## Iteration 1 — carry-forward` section, and re-ran the builder — which the
   escalation ladder moved to `opus` at `xhigh` effort for attempt 2
   ([step 04](04-do.md)'s `loop-telemetry.json`).
3. **Round 2** carried the production change over unchanged, reworded the
   threat-model row to what a release binary really discloses, quoted the shell
   operands and extended the pinned fixture. Every row of the reviewer's table
   came back `PASS` (or `N/A` for the contribution text not yet drafted) except
   fitness-to-purpose; the human cleared §6 and accepted.

The lesson: **the deterministic gates said "correct," and they were right — but
"correct fix" is not "good contribution."** A patch whose code is right and
whose documentation lies about it is not shippable; only a reader of the
diff caught that. The harness didn't prevent the mistake — it **surfaced it
cheaply**, classified it as rebuild work, and **carried the reason forward** so
the rebuild started smarter, without a human pressing a button or clearing a
box it was never asked to clear.

**When the judgment is the human's.** Not every reject is mechanical. Issue 576
added gRPC health probes to Wyrd's storage server; its first round went green
on every gate, and the maintainer rejected it anyway. The real `--iterate-do`
rationale, now in that brief's carry-forward:

```markdown
- Sign-off rationale: Rejected per advisory review C3/C5: the health service binds a second,
  ephemeral port exposed only via the in-process `health_endpoint()` getter, so a real
  supervisor (systemd/k8s/LB) has no stable or configurable address to dial — the operational
  root cause is not removed. Next attempt: keep the health semantics (mapping, fail-closed,
  admission bypass — all reviewed as sound) but give the health listener a stable/configurable
  bind address ...
```

The test proved the probe answered. Whether anything *operational* could ever
dial it was the brief's actual goal, and that is C5 — causal adequacy — which no
gate adjudicates. The second round shipped with a configurable bind address and
was accepted.

### Publishing the accepted change

**Accept publishes by default everywhere** (#97): both `pdca flow` and a
standalone `pdca signoff <id> --accept` run publish on an accept, so "approved"
doesn't silently stay "unpublished"; pass `--no-publish` to opt out (then it's
*deliberately* unpublished, not by accident). You can also run it standalone:

```bash
pdca publish 779                # open the draft PR
pdca publish 779 --dry-run      # print the git/gh plan without pushing
```

A fix whose tracker issue doesn't exist yet takes `--no-issue` (issue #384): it
amnesties exactly one requirement — the not-yet-assigned tracker id — and
records `id_pending` in `publish.json` instead of inventing a magic `#0000`.
Every *other* contribution check still blocks the push in both modes; the mode
travels to the T4 gate as `$PDCA_PENDING_ID`, so the checker knows precisely
what it is excusing.

`pdca status` (and bare `pdca`) shows each `COMPLETE` bundle's publish state —
`[PR <url>]` when a PR was opened, `[unpublished]` when it wasn't (dry-run /
no-target / failed / not-yet-run), `[close: no PR]` for a close/no-fix bundle —
so an accepted-but-unpublished cycle is visible at a glance. It writes
`publish.json` into the bundle. 779's records that this PR was **stacked**:

```json
{
  "mode": "stacked-pr",
  "branch": "enhancement/779-s3-server-version-header-stamp",
  "pr_url": "https://github.com/getwyrd/wyrd/pull/886",
  "base": "main",
  "repo": "getwyrd/wyrd",
  "by": "Eduard Ralph",
  "date": "2026-10-10",
  "id_pending": false,
  "host_ci_base": "6032ff5c9da8703e7339733f5ca853ae12f1d48d",
  "stacks_on": []
}
```

779 depends on 778, so its branch was cut from the run's integration line (the
`host_ci_base` above is the fold commit `pdca-integrate: issue_778`) and its PR
opened against the real base, `main`. The publisher said so in the PR body it
drafted, following the project's PR conventions from INTEGRATION §8 (a Root
cause / Fix / Verification / Known limits shape, `Fixes #779` as the trailer, a
DCO sign-off on the commit, and no tool attribution anywhere):

```markdown
**Depends on #885** (#778), which bakes the build identity into the binary. This branch
is stacked on it, so the diff shows #885's commits until that PR merges.
```

This is also where the `deferred` T4 row from the gate table gets its verdict:
`scripts/pdca contribcheck` runs against the commit message and PR body publish
just drafted — a user-impact opener, the tracker id in both — and refuses the
push if they fall short. The maintainer merged #885 and then #886, bottom-up,
on 2026-10-14.

Those result bundles don't have to be committed by hand. **`pdca record [<ids>…]`**
(issue #317) commits every bundle whose cycle is *over* —
`COMPLETE` / `DISCONTINUED` / `RESOLVED`, never one in motion or halted for a
human — to the instance repo as **one batch commit**, so a bundle's provenance
stops living on the machine that ran it. Enable it via the `[records]` table in
`pdca.toml` (`mode = "commit"` or `"pr"`, which pushes a `records/{date}` branch
and opens one draft PR for the batch); once enabled, publish also triggers it,
strictly after its `publish.json` write. Off by default — turn it on only if
the instance versions its `results/` bundle root. Wyrd does, which is why every
artifact quoted in this walkthrough is a committed file; its history reads:

```
8a48843 chore(records): record the result bundles completed 2026-10-19 to 2026-10-29
c683d7a chore(records): record the result bundles completed 2026-10-19
e0d2c11 chore(records): record the result bundles completed 2026-10-10 to 2026-10-18
```

That's one full cycle, [steps 03–05](03-plan.md), from tracker issue to merged,
recorded change.

**Undoing one.** If a landed fix turns out wrong, `pdca revert <id>` undoes the
contribution from its recorded `publish.json`: a **merged** PR gets a draft
**revert PR** (reverse-applying the bundle's own `patch.diff` onto the base —
no guessing the merge commit), and an **open** one is **withdrawn**
(`gh pr close --delete-branch`). STOP discipline holds — the revert PR opens as
a draft for you to merge (issue #158).

---

## How it works

### The leaves Check uses

Three leaves, plus an optional pool:

- **`reviewer`** — headless, the decorrelated second opinion. Covered in full
  below — what it reads, its isolation sandbox, and the security model around
  it.
- **`signoff`** — interactive, touch point #2. There's no model judgment here;
  the leaf just instruments the human recording §9. `pdca signoff` (above) is
  the one-command capture.
- **`publisher`** — interactive, Check's closing work. Drafts the commit
  message and the PR description for an accepted bundle per your project's
  conventions (INTEGRATION §8), on a copy of the target that has no remote and
  without the forge and git logins the driver removes from its environment
  (the list and its limits: [03](03-plan.md#stop-discipline)). The driver, not the leaf, then cuts the
  branch, pushes it and opens the draft PR.
- **`[[leaves.advisory]]`** (optional) — any number of extra reviewer-shaped
  leaves for other lenses (correctness, cleanup, refutation). Never gate.

### The 5/5/1

Check asks three different *kinds* of question, and the 5/5/1 names their
shape as much as their content: correctness is a **chain** (five ordered,
dependent steps — you can't verify without a reproduction), conformance is a
**stack** (five independent layers checked in parallel — Tier 1 passing
doesn't gate Tier 3), and validation is one **indivisible act** — it doesn't
decompose, because judgment of fitness-to-purpose isn't a checklist. That
shape is exactly the deterministic/human boundary: what can be a chain or a
stack can be automated; what's irreducibly one judgment call can't.

#### Correctness — is it *right*, relative to the spec?

| Step | What it asks | Who answers it |
|---|---|---|
| `C1` Spec | What does "fixed" mean? | **Input** from Plan (`brief.md`'s Success criterion) — not work Check performs |
| `C2` Reproduction | Can the defect be made to fail, on demand? | **Gate** — the red proof, pre-fix |
| `C3` Change | What did Do actually write? | **Input** from Do (`patch.diff`) — not work Check performs |
| `C4` Verification | Does the shipped test now pass? | **Gate** — the green proof, post-fix |
| `C5` Causal adequacy | Does the fix address the *root cause*, or just this symptom? | **Judgment** — reviewer (advisory) + you at sign-off |

`C1` and `C3` carry no tooling of their own — they're listed to keep the chain
complete, but they're artifacts Check *receives*, not artifacts Check
*produces*. `C2` and `C4` are the two gates you've already seen: they're what
`C4-verify` in the real gate table above actually is — one runner asserting
red-without-the-fix and green-with-it. `C5` is where "the test passed" stops
being enough: a fix can make `C2`→`C4` go red→green by patching the symptom
one call site at a time and still be structurally wrong — `C5` is the reviewer
(and, if it can't settle it, you) asking whether the *class* of defect named in
the brief's `Invariant to restore` ([step 03](03-plan.md)) is actually gone.
Issue 576's reject above is a `C5` verdict in the wild.

#### Conformance — is it *well-formed*, independent of whether it's right?

| Tier | What it asks | Who answers it |
|---|---|---|
| `T1` Structure | Is the change shaped where the project expects it — right directory, right registration, required files present? | **Gate** |
| `T2` Shape | Does the code follow the project's own style/pattern rules — the ones a linter or a semgrep rule can catch? | **Gate** |
| `T3` Runtime | Does it actually *run* — dependencies resolve, no crash on load, existing suite still green? | **Gate** |
| `T4` Contribution | Does the commit/PR itself follow convention — message format, branch target, tracker trailer? | **Gate** |
| `T5` Judgment | Is it good code *as a contribution* — idiom fit, one logical fix, scope creep? | **Judgment** — reviewer (advisory) + you at sign-off |

In the real gate table earlier on this page, the `T1`–`T3` rows read `(no gate
configured)` — not because Wyrd skips them, but because its format conformance,
`rustfmt`/`clippy` and test suite all run *inside* `cargo xtask ci`, which is
the gating `C4-ci` row (INTEGRATION §4 maps the tiers that way on purpose, so
nothing double-runs). `T4` has two rows of its own: the batched rubric review
and the contribution-artifact check. Notice conformance says nothing about
whether the fix *works* — a change can be perfectly well-formed (right
directory, clean style, green suite, conventional commit) and still be the
wrong fix, or vice versa. That independence is why they're a stack, not a
chain: a `T2` failure never blocks on a `T1` result, and neither has anything
to do with `C4`.

#### Validation — is it the *right thing*, at all?

One question, never split further: given everything the cycle has produced —
the spec, the report, the fix — should this ship *at all*? A conformant,
causally-adequate fix can still be validation-`FAIL` if it solves a problem
nobody has, scopes wider than the report warranted, or the "root cause" it
targeted isn't actually what the user meant by the bug. There's no tier
ladder here because fitness-to-purpose isn't decomposable into independent
checks the way conformance is — it's always the reviewer attempting it,
advisory, and always you confirming it at sign-off; no gate ever touches it.

#### Why the shape matters

Every cell above is exactly one of three things: an **input** (`C1`, `C3` —
not Check's work), a **gate** (`C2`, `C4`, `T1`–`T4` — deterministic,
mechanical, blocks accept on fail), or **judgment** (`C5`, `T5`, validation —
always routes to the reviewer first and you last, never gates). That
three-way split is the same one [auto-iterate](07-crosscutting.md#auto-iterate-the-driver-deciding-for-itself)
reads to decide whether a rebuild without asking you has anything to do: only
a §6 item tagged `gate` is work for the builder — the driver can plausibly fix a
`C2`/`C4`/`T1`–`T4` finding by rebuilding, but it can never settle a
`C5`/`T5`/validation finding that way, because those were never mechanical
questions to begin with. Those are held for you instead; step 07 has how, and
779's first round above is what it looks like. A gate
can also come back **`unverifiable`** — it genuinely couldn't run its check
(a missing fixture, a skipped environment, a coverage build that compiled no
test) rather than having run and failed —
which is neither pass nor fail; it routes to §6 like a judgment cell would,
because "we don't know" and "we checked and it's wrong" need different
responses from you. And it can come back **`deferred`** — it ran, but the thing
it audits doesn't exist yet (the contribution check lints the PR body and commit
message, which get drafted at publish, after Check). That one is *not* routed to
§6: its real verdict is owed to the gate that re-runs the row before anything is
pushed, not to you, so it shows in the matrix and §5 with its reason and nothing
lands on your checklist.

The same split says which leaf may touch a cell. A leaf **supplies** what a cell
is about: the planner the spec (`C1`), the builder the patch (`C3`) and the test
behind `C2` and `C4`, the publisher the commit message and PR description `T4`
checks. No leaf **decides** a cell: the gate runner decides the six gate cells,
and you decide `C5`, `T5` and validation at sign-off. The reviewer and the
advisory leaves only **advise**, on every cell, and the sign-off leaf only
records what you decided. The spec lays this out cell by cell and leaf by leaf:
[the 5/5/1 by leaf](../template/PCDA/quality-cycle/04-validation-tooling.md#the-551-by-leaf).

The three mechanisms — gates, reviewer, assembly — run in that order, next.

### Gates — the deterministic oracles

Gates are deterministic Check commands with a pass/fail result, each tagged
**gating** (blocks a sign-off) or **advisory** (informs only). `Overall
(gating)` is rolled up from the gating rows alone: `fail` if any of them
failed, else `unverifiable` if any of them reached no verdict, else `pass` (a
`deferred` row doesn't count). So a gating row that couldn't run is never read
as green, not by `pdca gates`' exit code (77) and not by the flow's re-gate
between waves, which stops on it. Any advisory row can fail without
touching `Overall (gating)`. That split is the whole point: it's why a pre-existing
environmental failure never blocks a correct fix, and why a real regression
still can't slip through as an advisory footnote — a **gating** row that
hard-FAILS also lands in §6 (issue #166), covered under the C6 guard below.

Three properties every row has, learned from rows that lacked them:

- **A wall clock** (issue #368). A row can set `timeout_secs = N`, and
  `[gates].default_timeout_secs` bounds every row without its own (measured
  before the bound existed: one hung advisory row held a Check beat for 19
  hours, and the heartbeat's "still working" made it never *look* hung). On
  expiry the whole process group is killed and the row records UNVERIFIABLE —
  the oracle didn't answer, which is not a pass or a fail — landing in §6.
  Wyrd's `default_timeout_secs = 7200` dates from that 19-hour row.
- **Its full output is kept** (issue #370). Each check's complete stdout/stderr
  lands in `gate-logs/<id>.log` inside the bundle, so a red row is
  diagnosable after the fact — the matrix keeps its one-line summary, the log
  keeps the reason. That is how 779's adversary could read
  `gate-logs/C4-diff-cov.log` and show the row's one-line reason was wrong.
- **Host-CI parity** (issue #311). CI jobs the host repo runs on every PR but
  the gate ladder doesn't know about (a `typos` pass, a docs linter, a feature
  build) used to surface only after the draft PR opened red. Declare them in
  `[gates].host_ci` and they run against the patched tree at Check like any
  other row — and again right before publish pushes, where a failure refuses
  the push. A row may delegate with `subcmd`, but the runner is the
  [instance's](#the-gates-run-automatically), not the target's.
- **A red is confirmed once** (issue #371). A gating row is one sample, and a
  single transient red used to park a bundle as if the patch were broken. At
  Check, a gating row that fails with a real exit code is re-run once with the
  same command, environment and timeout. Fail then pass records `pass` with
  `flaky = true` and lands in §6 as a human item naming both outcomes, so you
  still see the red sample before accepting that round. (If an auto-iterate
  round deferred the item instead, §6 stops listing it once the gate passes
  cleanly: [step 07](07-crosscutting.md#auto-iterate-the-driver-deciding-for-itself).)
  Fail then fail records `fail` with
  the second run's evidence. If the second run gives no clean answer (timeout,
  unverifiable, deferred, or the command could not start), the first `fail`
  stands. The row's `attempts` lists both outcomes and its log holds both runs.
  Only Check confirms: the publish host-CI gate and the integration and
  working-tree re-gates run a failing row once, as before. Turn it off for the
  project with `[gates] confirm_gating_fail = false`, or for one row with
  `confirm_fail = false` on its `[[gates.checks]]` or `host_ci` entry — do that
  for a model-backed row, where a second run is a fresh sample rather than a
  re-check. Wyrd's `T4-batch-review` row carries exactly that `confirm_fail =
  false`, since its three passes are model runs.

#### Only the driver's capture is evidence

Every row's command runs as the driver's own user with `$PDCA_BUNDLE` pointing
at the bundle, and the commands include the test the patch ships, so a row can
write the bundle while the gates run (issue #909). A bundle file counts as
evidence only if the beat that owns it wrote it (`state.EVIDENCE_OWNERS`), so
the gate run is held to the rule the sizer is held to (#918):

- **The driver writes the evidence, after the rows.** `check-gates.json`,
  `check-gates.md` and `gate-logs/` are written by the driver from what it
  captured, only once both row loops (the configured rows, then `host_ci`) are
  done and nothing else is shown to have changed the bundle. No row can
  overwrite another row's log, or leave one for a rule that did not run.
- **The bundle is watched while the rows run.** Just before the first row's
  command, after the driver's own writes (the settle snapshot and marker), the
  driver lists every owned top-level entry and every path under it, and each
  input a row reads: `patch.diff`, `brief.md`, `build-notes.md`, each test path
  the brief names wherever it lies (`template/tests/…` too), the rubric snapshot
  and the settle snapshot. It records each one's inode, size and timestamps, and
  holds the bytes it needs to put it back. After each row's command and each
  confirm-once re-run it looks again, so a write that puts the same bytes back
  is seen, and so is a short-lived plant. A name no beat owns (a gate's
  `bases.txt` scratch file) is not evidence, and is left alone.
- **A run that touched owned evidence records nothing.** At the first
  difference no further row runs. What was planted is taken out, what changed
  or went is put back (Do's and Plan's files and the test paths whatever their
  size, every other entry within the hold caps Do uses), and ONE line,
  `gates: <issue> — gate run refused: …`, names every entry, put back or not,
  and the state the bundle reads. No record, matrix or log from that run is
  written, so the bundle stays BUILT and the next Check runs every row again.
  `pdca gates`, `pdca run` and `pdca signoff --iterate-do` exit 1 with that
  line and no traceback; `pdca flow` skips the bundle, left BUILT, and its own
  skip line names no entry a second time. A command that shut the bundle
  (`chmod 555 "$PDCA_BUNDLE"`) is cleaned up all the same: the driver opens the
  bundle to itself for the clean-up, then sets its mode back. A Ctrl-C or a row
  that raises gets the same clean-up before it goes on.
- **A fresh run never starts on a leftover.** A Check with no
  `check-gates.json` yet refuses, before any row, when the bundle already holds
  a Check or sign-off file it cannot have written: what a run that died before
  its clean-up leaves, which one clean run would make the bundle's state (an
  accepted `SUMMARY.md` beside a new record reads COMPLETE). It runs nothing,
  writes and removes nothing, and names each file: inspect it, remove it by
  hand, re-run. The files the driver writes before the rows
  (`check-settle.patch`, `check-settle.inprogress`,
  `dependency-adjudication.json`), the two a clean run rewrites (`gate-logs/`,
  `check-gates.md`), the records it removes first
  ([`check-unconfined-*.json`](#a-leaf-the-harness-does-not-confine)) and the
  files an iterate keeps (`state.SURVIVES_ITERATE`, such as
  `tracker-comment.md`, `commit-msg.txt` and `pr-description.md`) do not refuse
  it.
- **`pdca gates <id>` takes the bundle's drive claim first**, without waiting,
  as `pdca run` does to settle a round, and runs nothing while another run
  holds it: the watch takes every change to an owned entry for a row's, and
  would take out or put back what a live `flow` writes there.

Where the driver cannot finish this itself, what the rows left stays in the
bundle, but no later command takes it for evidence: the bundle is
[held](#an-unfinished-gate-run-holds-the-bundle) until a human has looked. That
covers

1. the driver dying before its clean-up (SIGKILL, OOM, SIGTERM, SIGHUP, a closed
   terminal, a lane worker thread whose process exits), as no signal handler is
   installed. Unlike the launch refusal above, this also covers a bundle that
   already has a record (a killed `pdca gates` re-run at CHECKED or awaiting
   sign-off), and a leftover file of the kind an iterate keeps;
2. a changed entry the hold caps leave unheld (not a Do or Plan file): named and
   refused, but left changed;
3. a row that swaps the bundle for a link, or for a directory that holds anything
   else: refused and named, with nothing cleaned up through that path. If no
   bundle is left at the path, there is nothing to hold;
4. a row that puts a link, or a file, where the directory of a test file is or
   could be made (`tests/`): refused and named, with nothing put back through it.
   The test file may read as before, but behind a link it lies outside the bundle,
   where anything can change it. The same goes for a test path that is itself a
   directory;
5. a row that changes the file a link in the bundle leads to, where the test file or
   `notes.json` is a link, say: refused and named once the rows are done, and left
   changed, since that file lies outside the bundle;
6. a put-back the host refuses even with the bundle opened to its owner (a bundle
   another user owns, an immutable file): named, with the state the bundle reads.

What this rule does not close is stated here, not built:

1. A process a row started that writes, after the driver's last comparison, a file
   that [the digests](#evidence-written-after-the-last-comparison) do not cover: a
   box in §6, `brief.md`, a review. A driver that lives ends what is left of a
   row's processes when the row ends, so only one that moved to a session of its
   own gets away. A driver that is killed (SIGKILL, OOM) ends nothing: any plain
   row runs on. So make sure the old process has ended
   [before you re-run](#an-unfinished-gate-run-holds-the-bundle).
2. A row writing outside the bundle, another bundle included
   (`$PDCA_BUNDLE/../<id>/…`): that needs gate confinement.
3. A row that looks for the record of its own gate run, or for the digests, and
   rewrites or removes them: rows run as the driver's own user. A driver that lives writes it again if
   it has to hold the bundle, or says that it could not; one that was killed
   cannot.

#### An unfinished gate run holds the bundle

So that a driver that dies while rows run leaves more than the files themselves,
it writes a small record just before the first row starts, in a settled round too
(issue #1294, ADR-0026): what kind of entry each watched file is, a digest of its
content, and what on the way to it is no directory. Of a test path that is a
directory it notes only that it is one, as the driver's own comparison sees no more
of it either: a test runner may write in it. The record lies in
`<bundle root>/.unfinished-beats/`, outside every bundle, and is gitignored. If it
cannot be written, no row is started. Once the comparison is done and the bundle
reads as recorded again, the record is removed. Otherwise it stays, and the next
command compares the bundle with it:

- **Nothing differs.** The bundle reads as its files say, and a re-run resumes
  it, as after any crash. The record stays while no command writes to the bundle:
  one that refuses, fails or finds nothing to do leaves it, and it still shows
  what an old row writes next. The first command that goes on to write removes
  the record, right before that write; a new gate run puts its own in its place.
  `publish` keeps it until its push is done and its PR, if it opens one, is there, and
  merge mode until the PR has merged, as each can still fail. What the driver itself
  writes to the bundle before that is left out of the record from then on: a text that
  `publish` drafts or corrects, its `publish.json` if no PR could be opened, and for a
  merge `merge-remarks.json` and `publish.json`.
  The Plan session of `pdca flow --from-csv` picks its bundles itself, so the
  records of all it may write go before it starts, bar those of finished bundles
  and of bundles another live run drives. If one of them cannot be removed, none
  is: one line names each that is in the way, no session is started, and the
  command exits 1. `--from-briefs` does the same before it makes the first bundle.
- **Something differs.** The bundle reads `HELD`. `pdca status` shows that, and
  [no command](#what-commands-do-with-a-held-bundle) changes anything in it, or
  pushes, merges, files or closes anything for it. Each one that is given it
  prints one line that names every file that differs, the record and the two ways
  out, and says to make sure first that the old row has ended. A record
  that cannot be read, or a bundle that cannot be compared with it, holds the
  bundle too.

**After a killed driver, first make sure that the row it had started has ended.**
It is not killed with the driver, and can still write to the bundle. Look for its
command in the process list (`ps -ef`), and stop it or let it finish before you
re-run or release the bundle. Once a re-run has made its own comparison, only
[the digests](#evidence-written-after-the-last-comparison) show what the old row still
writes, and they do not cover every file.

Release a held bundle in one of two ways, then re-run:

- **Put each file the line names right**: take out what appeared, restore what
  changed or went. Files are compared by kind and content, so a restored copy
  counts as equal whatever its time stamps or mode. If the line says that a file
  changed with a directory above it, which is a link now, or that a test path is no
  directory now, put the directory back.
- **Delete the record** the line names. That accepts the bundle as it now stands,
  so look at each file first.

**An edit of your own counts as a change too.** The record shows what differs, not
who changed it. While it is there, a box you tick in `SUMMARY.md` holds the bundle,
and so does a `brief.md` you revise before its Do. So when `pdca signoff --accept`,
`pdca run` or `pdca flow` leaves you open §6 rows and such a record is there, it
names that file too. Once the old row has ended, delete the file first, and tick
after that. No command tells you so before you revise a `brief.md`: if a gate run
or a Do was killed on a bundle that is still to be built, look in
`.unfinished-beats/` first. If you have already made the edit and nothing else
changed, deleting the record is the way out: putting the file back would undo your
edit.

If the driver judged the rows' work and found nothing wrong, and only the record
could not be removed (its directory is not writable, say), nothing goes on from
there either, and the line says so: delete the file it names by hand. The driver
notes in the record that it was judged, so the bundle reads as its files say, and
each later command says the same of it until it is gone. Only what changes after
that holds the bundle.

**A Do's builder and a sizer pass have such a record too** (issue #1295). Each lies in the
same place, holds the bundle in the same way and is released in the same way; its line names
the builder or the sizer where this section says the row. A Do has one for each sizer pass,
then one for its builder. What each of them covers, and when a refused Do leaves its record
behind, is in [04](04-do.md#where-the-builder-writes-and-what-holds-do-back-issue-976).

**A sign-off session has one too** (issue #1296), one for each bundle of a batch. It
covers §9 of `SUMMARY.md` and nothing else. So a session that ticked §6, wrote notes or
left a `signoff-decision` before its driver was killed holds nothing: all of that stays,
and the next `pdca flow` applies the decision without asking you. If the session left an
open §6 row where C6 does not read it, that row is not
[opened again](#the-c6-accept-guard) then, and an `accept` goes through. So read §6 before
you re-run `pdca flow`, or remove `signoff-decision`: then you are asked again.

A box that you tick beside this record holds nothing. But a change to §9 holds the bundle,
an outcome above all, and `pdca signoff` then changes nothing in it. So does a `SUMMARY.md`
that is there and cannot be read. The line gives three ways out:

- **Put §9 back** as the driver assembled it. The line leaves this one out where it is
  not enough: if the driver could not read §9 before the session either, as nothing
  shows what it was then, and in the case below.
- **Move `SUMMARY.md` away**, so that the bundle reassembles. Remove a
  `signoff-decision` the session left as well: it would otherwise be applied to the
  new summary.
- **Delete the record** the line names. That accepts §9 as it now stands, a forged
  accept included.

If the driver lived but could neither put `SUMMARY.md` right after the session nor move it
aside, §9 may not be all that is wrong: an open §6 row that the session hid can still be
where C6 does not read it, and the next `pdca flow` would apply the session's `accept`. So
the driver notes in the record that the file was not put right, unless it saw that only §9
is wrong. With that note, the bundle is held whatever §9 reads. Move `SUMMARY.md` away as
above; or put the file right by hand, each hidden row included, and only then delete the
record.

A session is not killed with its driver either, so end the old one before you release
the bundle or re-run. The next session's record takes the place of any that an
unfinished beat left. It covers §9 alone, so of what a dead run's row plants outside §9 while that session
is open, only what [the digests](#evidence-written-after-the-last-comparison) cover is
seen. A bundle whose record cannot be
written is left out of the session: a line says so, the run goes on with the others
and exits 1. A session treats a bundle and a link to it as one: if the run cannot write
or remove the record of one, or put its §9 back, it goes on with neither.

The record belongs to one host, as a drive claim does: a clone has none. It is
found by the bundle's path under the bundle root, so renaming the instance
directory, or mounting it elsewhere, releases nothing. The record of
a live run holds nothing for another shell: the run holds a lock that the OS drops when it
dies. Only [the digests](#evidence-written-after-the-last-comparison) are compared then too.
Commands that remove or rewrite a leftover record take turns by a lock of their own,
which holds nothing; one that has waited five seconds for its turn stops and says so.
The empty `.lock` and `.settling` files beside a record are never deleted. A held
bundle you move away by hand, to `completed/` too, leaves its record behind and is
released, as by deleting the record.

#### Evidence written after the last comparison

A process can outlive every comparison: a gate row's that moved to a session of its
own, one that a sign-off session left behind, or any row whose driver was killed, once
a re-run has gone on. So the driver also keeps a digest of the evidence it wrote or
took in (issue #1289, ADR-0027), in
`<bundle root>/.unfinished-beats/<bundle>-….seal`, beside the records above. It covers
the files that decide the bundle's state, and the patch that `publish` pushes:

| File | What is compared |
|---|---|
| `patch.diff`, `close-disposition`, `check-gates.json` | the whole file |
| `SUMMARY.md` | that the driver put one there, and §9 once it has an outcome |

Each command compares them as it reads the bundle's state, and `publish` and merge mode
once more right before they push or merge. If one of these files appeared, or reads
otherwise than the driver left it, the bundle reads `HELD`, and the line names the file:
`issue_7 is held — something wrote to it after the driver last compared it, …`.
To release it, first make sure that nothing an earlier beat started is still running.
Then **put the file right** (take out what appeared, restore what changed, or move
`SUMMARY.md` away so that the bundle reassembles), or **delete the `.seal` file** the
line names, which accepts the bundle as it stands, a forged accept included. Nothing
else takes in a file that differs: no command does it by itself.

What you do yourself needs no extra step:

- ticks and notes in §6, and anything else in `SUMMARY.md` outside §9. In §9 too, as
  long as it has no outcome. Record the outcome with `pdca signoff`: one written by hand
  reads the same as a forged one, and holds the bundle;
- a changed `brief.md`, commit message, PR body or `publish.json`;
- a file you take away: the bundle goes back to the beat that makes it.

A driver killed in the moment it archives an attempt for an iterate can leave the bundle held
with nothing wrong in it. Delete the `.seal` file, as above.

A `patch.diff` you edit by hand does hold the bundle. Delete the `.seal` file if you
mean it.

**A bundle without digests reads as its files say.** That is one an older harness made,
or one you cloned. It gets them when the driver next starts a gate row, a builder, a
sizer or a sign-off session on it, from what is there then. The digests belong to one
host, like the records. So if you pull a bundle that changed on another host over one
that has digests here, it is held: delete its `.seal` file once you have looked at it.

**What the digests do not cover:**

- **A process that edits the digests too.** Gate rows run as the driver's own user, so
  one that looks for the `.seal` file can change or delete it, and plant an accept that
  is then believed. This is a known limit, not closed: it needs confined gate rows. The
  digests stop a stray or a simple late write, not a row that knows the harness.
- **A tick in §6, or a `signoff-decision`**: neither shows who wrote it (#1332). A late
  process can also change or hide a §6 row.
- **The files that inform you but decide no state**: the reviews, `build-notes.md`,
  `gate-logs/`, `check-gates.md`, the commit message and the PR body. And
  `publish.json` and `stack-base`, which name the PR and the base: merge mode merges the
  PR that `publish.json` names, and `revert` closes it.
- **Another bundle** than the one the process was started for, where that one has no
  digests (#1331).

#### What commands do with a held bundle

- **A held bundle that you name stops the command**, which then exits 1 (issue
  #1297). That goes for `pdca run`, `flow`, `gates`, `signoff`, `publish`, `revert`,
  `revalidate`, `split`, `try`, `waves` and `cleanup`. `pdca flow 7 8` with bundle 7
  held drives neither of the two. `pdca record` commits every finished bundle you
  name but a held one, and says why it left that one out.
- **One that a command only comes across is left out**, and the rest goes on: by
  `pdca flow --from-csv`, by a run that takes on a split's children and by
  `pdca cleanup` with no ids, each with that line. `pdca waves` and `pdca record`
  with no ids pass over it without one.
- **A bundle that depends on it waits**, as for any prerequisite that is not
  `COMPLETE`. The line that says so names the record. In stack mode, one that builds
  on it only through another bundle waits too, as its base is to hold the work of
  both. None mode does not read the held bundle's brief to see where its work lands.
  A `Conflicts with` partner does not wait, unless the same run built the held bundle
  before it, in stack or merge mode.
- **In merge and none mode no new PR is opened, and none merged**, while any bundle
  under the bundle root is held, archived ones included. Those modes first look in
  the other bundles' `publish.json` for one that produced the base of the PR, and a
  held bundle's is no evidence. The refusal names the held bundle and its record.

The lines of the last two points stop one bundle for another. So they also say how to
release that other one: `Release completed/issue_7 (…)`. They name it by its path under
the bundle root, as it can be an archived one. `pdca run 7` or `pdca publish 7` would
not help you then: they look for bundle 7 among the active ones.

Each command asks again before a step on the host that it cannot take back: a push,
a merge, a PR or an issue it closes, the first issue `split --accept` files. A row
can still write after that. If it does so while `publish` pushes, or while `revert`
closes a PR or opens one, that step is done. The command then writes `publish.json`
or `revert.json` all the same, says that the step is done and that this file is its
own, and exits 1. Keep that file when you release the bundle. If it could not be written
(a directory stands in its place, or the bundle is gone), the line holds the text to put
there by hand. If the parent is held once `split --accept` has filed the first issue, it
files the others too, makes no child bundle, and prints the `--ids` command that goes on
once the parent is released.

`publish` commits and sends the commit message and the PR body that passed the contribution
check, not what a row wrote there since. If one of the two changes while that check runs, it
runs once more. If that happens again, nothing is pushed.

As `pdca flow` ends, it looks at each of its bundles once more, since a row can also have
written while the Act step ran. One that is held by then fails the run: a line names the
bundle, its record and the way out, and the exit code is 1.

A bundle that the driver makes where a held one used to be starts fresh: `pdca
init-issue`, `--from-briefs`, a `--from-csv` plan and `split --accept` remove the
record first, or make nothing. One that you make there by hand is held until you
delete the record.

#### Settled rows

A slow row whose verdict cannot change what the auto-iterate loop does next can
declare `rounds = "settled"` (issue #1040; the default is `"every"`, and no
shipped row opts in). In a `pdca flow` wave with auto-iterate on, Check then
runs in two passes. **Pass A**, every round, does not run the row: it is
recorded `pending` with its reason, and shown to the reviewer and to you as
not run by design. A gating `pending` row rolls `Overall (gating)` up as
`unverifiable`, never `pass`, and a round the loop rebuilds archives it with the
attempt. **Pass B** runs it once, on the round that stops for you, before the
wave offers you the bundle; then SUMMARY is re-assembled and auto-iterate
decides once more (a gating settled `fail` is implementation work like any
other). `pdca run`, `pdca gates` and a wave with auto-iterate off run every row
on every round.

Both passes run on one **pinned** tree. Pass A copies `patch.diff` to
`check-settle.patch` and builds the round's tree from that copy; with a lane it
records the base commit the tree was built on, and Pass B rebuilds from that
commit and that copy without reading a ref, so a base that moves between the
passes changes nothing. Every per-fix verifier row (`verifies_base`) of that
round, the every-round C4 row included, is handed in both passes the commit its
base ref resolved to — a commit id, not a `<remote>/<branch>` ref. A verify
script that resets to the value as it is takes either; one that parses a remote
or a branch out of it needs updating before its instance opts a row in. A base
ref that does not resolve is passed on as before, and the pin does not cover it.
With no patched tree (`[driver].worktree = false`, or a target that is not a git
checkout) both passes run in the primary checkout, as every round does there,
and only the snapshot is pinned.

A row reads `$PDCA_BUNDLE/patch.diff` itself (a verifier re-applies it), so
both passes are also held to the bytes the round recorded, under the rule above:
neither `patch.diff` nor the snapshot may be written while the rows run, and a
write that puts the same bytes back counts, since a row may have read the others
in between. A row that writes either one in Pass A refuses the gate run: the
round records nothing, the file is put back, and the bundle stays BUILT, so the
next Check runs every row again. (Before issue #909 such a round was recorded as
attesting no one patch, which only iterate-do cleared.) A write by no row's
command refuses the round the same way. Pass B runs nothing while `patch.diff`
is not the snapshot. When one of its rows writes either file, or any other owned
entry, it splices nothing, so the rows stay `pending`, and puts the entry back;
when it cannot put everything back, it raises, so `check-settle.inprogress`
stays and SUMMARY is not re-assembled. It rebuilds a lane only from a snapshot
that still holds the recorded bytes, and otherwise fails closed, as for any tree
it cannot rebuild. A `pdca gates` run afterwards cannot clear a refusal.
It writes `check-gates.json` but not SUMMARY, so on a bundle awaiting sign-off it
first writes `check-settle.inprogress`: accept is refused until `pdca run <id>`,
or the wave before it offers you the bundle, re-assembles SUMMARY from the rows
it ran. It keeps the round's pin; if its rows ran on other bytes, accept stays
refused until iterate-do, even once the snapshot is copied back. Accept is
refused the same way while the snapshot outlives the pin, in a record that lost
it or that cannot be read.

SUMMARY is not final until Pass B has run: an edit you make to it meanwhile is
overwritten by the re-assembly, as any Check re-assembly overwrites one. The
review ran in Pass A, before the settled rows, and is not re-run; when one of
them is not green, §5 says that the review did not see it. Accept is refused on
both accept paths, whatever §6 says, while a row is `pending`, while
`check-settle.inprogress` (SUMMARY not yet re-assembled from the rows on
record) exists, or when `patch.diff` is no longer the snapshot the rows ran
on — copy `check-settle.patch` back, or iterate-do. A `pending` row a run left
behind is settled by `pdca run <id>`, which takes the bundle's drive claim
first and settles nothing while a live run holds it, or while `patch.diff` is
not the snapshot.

### Reviewer — the decorrelated second opinion

The `reviewer` leaf runs against `{patch.diff, test, brief.md,
check-gates.json}` — **not** `build-notes.md` ([step 04](04-do.md) explained
why). It re-runs the asserted evidence (stash → confirm red, unstash → confirm
green), re-checks that cited `path:line`s exist on the target branch, and flags
scope creep. Its output, `check-review.md`, is **advisory** — it annotates, it
never gates. The blocking path contains no LLM at all.

The reviewer runs in an isolation sandbox (only `{patch.diff, brief.md,
check-gates.json}` plus the round's `gate-logs/` are present — the frozen gate
evidence, so a row it cannot re-run is adjudicated from the log its `log` key
names rather than escalated, issue #403). For the stash → red → unstash → green
re-run itself the sandbox carries a throwaway, git-writable copy of the target
(issue #419) — the C4 reproduction needs a working git index, and the real
checkout must receive no writes. For grounding citations the driver hands it a
read-only target as **`$PDCA_TARGET`** (for a `claude` reviewer also via `--add-dir`).
That target is the **per-cycle worktree** ([step 04](04-do.md)) — pinned to the
*same* base the gates ran against and carrying the patch — so a stale or
unreadable sibling checkout can't drift the reviewer's grounding (issue #120);
when worktree isolation is off it falls back to the brief's target checkout,
freshly fetched (refs only — never resetting your working tree). The reviewer
grounds every citation there and is told **not** to wander into other
checkouts on the machine — without this it can't ground, or hunts the
filesystem for "the target" (issue #75).

#### The reviewer's vendor

The reviewer is meant to run on a different vendor from the builder
(ADR-0005), and two things check that (issue #710). Both compare the `family`
names, trimmed and case-folded. An unset reviewer family is `claude`; an unset
builder family, or `other` or `generic` on both sides, cannot be told apart.

- **`pdca doctor`** prints a `reviewer vendor` row when both are command
  leaves. Different families are `OK`. The same family is a REQUIRED `MISSING`,
  so doctor exits 1, until you record why; it is then a `WARN` quoting you:

  ```toml
  [leaves.reviewer]
  same_family_reason = "single-vendor org; the maintainer re-reads every review"
  ```

  Families that cannot be told apart are a `WARN`, never required. So is a
  `[[leaves.builder_variant]]` or `[[leaves.builder_escalation]]` rung that is
  not known to be another vendor than the reviewer, while the base builder is.
- **Every Check** whose reviewer ran on the family of the builder that actually
  ran (a routed variant or an escalation rung counts) adds one open §6 row
  saying the review was not independent, quoting `same_family_reason` when it
  is set. When the families cannot be told apart, the row says that instead.
  Check records both leaves in `check-reviewer.json` beside the review, so a
  later re-assembly under another configuration gives the same row. A review no
  such record goes with (an older harness filed it, or the record was not
  written) gets a row saying so, and only a new review takes that row away, not
  a change of configuration. There is no row when no reviewer filed a review (a
  close, a confirmed missing dependency, a reviewer that failed) or either leaf
  is a stub. Each Check decides the row again: it blocks `--accept` until you
  tick it, but it never stops an auto-iterate rebuild and is never deferred.

#### Runtime tests that bind a loopback socket

That isolation sandbox is a *temp working directory*, not an OS jail. The jail
a leaf actually runs under is **Claude Code's own** (bubblewrap + seccomp on
Linux), and by default it refuses `bind()` on a loopback socket — so a runtime
test that does `TcpListener::bind("127.0.0.1:0")` (a loopback-gRPC server, a
test HTTP listener) panics with `Operation not permitted` *before its
assertion runs*. Compile and non-socket unit legs pass; only the socket-backed
path fails, so C2/C4/T3 can never earn an automated red→green (issue #261).
Wyrd hit exactly this: its reviewer's early reports carried a standing
NEEDS-HUMAN that the loopback test "could not be independently rerun because
this sandbox denies loopback bind".

The rendered project's `.claude/settings.json` therefore sets:

```json
{ "sandbox": { "network": { "allowLocalBinding": true } } }
```

and the driver **seeds that one setting into the leaf's temp cwd**, because
Claude Code loads project settings relative to the subprocess cwd — the same
walk-up that finds `.claude/agents`.

What travels is an **allow-list of named `sandbox.network` keys** — never a
copy of the `sandbox` block, and never your project's `permissions` (whose
allow-list carries `Edit`/`Write`). In particular `sandbox.excludedCommands`,
covered just below for your **gates**, makes a command bypass the sandbox
*entirely*: carrying it into the reviewer's cwd would let the reviewer run
your test runner unconfined, so it is never seeded however you configure it.
Widening the seed means adding a key to that list, deliberately.

Beside whatever is granted, the seeded file also carries the harness's own
credential deny ([below](#the-seeded-policy-denies-credential-reads)). Its
`Read(...)` rules are the only `permissions` the seed writes, and they only
take away.

#### The seeded policy denies credential reads

The reviewer's red→green re-run executes the bundle's patch and tests **on
this host**. The vendor sandbox confines what those tests may *write* and
which hosts they may reach — not what they may *read*. On its own, a test
could read your `gh` token, your SSH keys or the CLI's own login and send it
to any host in `allowedDomains`. So **every** sandbox policy the harness
seeds into a leaf's temp cwd — the Check seed above and the plan reviewer's
— also carries a credential deny (issue #935):

- **credential reads denied**: every location below, in
  `sandbox.filesystem.denyRead` *and* as a `Read(...)` permission deny (the
  model's own Read tool runs outside the sandbox and answers to the
  permission rules instead), absolute, in both the given and the
  symlink-resolved spelling. A denied file reads `Permission denied`; a
  denied directory reads as empty. A location that does not exist yet is
  listed too: the Read tool is refused it once it exists, and the sandbox,
  which places its denies as each command starts, denies it to every
  command started after that (a path written as a pattern, below, has a
  gap here). An entry of a denied directory that is itself
  a symlink out of it (a key linked into `~/.ssh` from a secrets store, a
  `~/.claude/projects` moved to another disk) is denied where it points as
  well; that is one level deep, and a link further down is not followed.
  The exception is a link to `/` or to a directory that holds your home
  (`~/.ssh/r` → `/`, `~/.ssh/h` → `~`): denied where it points, it would
  take every file there from the leaf, its toolchain and the target
  included. The harness leaves such a link out and says so on stderr; the
  locations below that it leads to stay denied under their own names. A
  glob character in a path (`*`, `?`, `[`, `]`, `{`, `}`, `\`) is written
  as `?` (one character, any), so the rule still matches the path: a home
  named `home[1]` is written `home?1?`, where `[1]` would match only
  `home1`. Every other character is written as it is
  (`/home/jdoe@corp.example` stays as it is), so the sandbox reads the path
  as a plain path, not a pattern; it handles a pattern its own way,
  skipping a link that does not resolve and denying a matched directory
  only where it finds files in it. A name read off the disk (an entry of
  the config dir below) is written stricter: each character other than a
  letter, a digit, `.`, `_` and `-` as `?`, and a character above U+FFFF
  (an emoji, say) as `??`, because Claude Code counts it as two UTF-16
  units and its `?` matches one. The Read tool is also denied
  `/proc` (another process's environment). The harness writes that rule
  for the Read tool only, but Claude Code merges `Read(...)` deny rules
  into the sandbox's own read deny, so sandboxed commands may be denied
  `/proc` as well, and a tool that finds itself through `/proc/self/exe`
  could then fail in the re-run. Claude Code's own config dir is the one
  location denied differently to the two (below);
- **credential variables unset** for every sandboxed command
  (`sandbox.credentials.envVars`, `mode: "deny"`).

Nothing is *masked* (shown to the command as a stand-in value and swapped
back in on the way out): a masked token still leaves with the leaf's
traffic, which is the thing this exists to stop.

**Where it holds.** The deny rides in every seeded file:

| Leaf | Seeded file | The deny |
|---|---|---|
| plan reviewer (claude) | always, sandbox on, `--setting-sources project` | enforced |
| claude or no-family Check leaf ([below](#the-leaf-sandbox)) | always, sandbox on, `--setting-sources project` | enforced |
| codex Check leaf ([below](#the-codex-leafs-own-policy)) | with a network grant (`allowLocalBinding`, `allowedDomains`); codex does not read it | enforced by codex's own sandbox: the same locations and variables go on its `argv` |
| gemini Check leaf with a network grant ([when it runs](#a-leaf-the-harness-does-not-confine)) | yes | none: the CLI does not read the file |
| other Check leaf the harness does not confine ([when it runs](#a-leaf-the-harness-does-not-confine)) | always; a grant only for a family with a `settings_scope_argv` | the `Read(...)` rules bind the Read tool; the `sandbox` blocks bind only when the sandbox is on |

A claude Check leaf whose policy cannot be put in place is not run at all
([below](#the-leaf-sandbox)), and neither is a codex one, which gets the
policy another way ([below](#the-codex-leafs-own-policy)). The plan reviewer
runs no bundle code, so there the deny is defence in depth.

Outside this table the same deny covers only a claude builder
([04](04-do.md#where-the-builder-writes-and-what-holds-do-back-issue-976)) and
a claude publisher ([03](03-plan.md#stop-discipline)), each while its sandbox
is on, and it **never covers the gates**: a C4 or T3 row runs your gate
command, and the patch's tests with it, on the host as your user and with your
whole environment, so unless that command confines them, those tests can read
your credentials.

**The locations denied.** A named minimum, not the whole rule: a credential
location missing here is a gap in "the re-run holds none of your
credentials", and the fix is to add it. A `$VAR` entry counts only when the
variable is set and non-empty. Its value is denied as written and, when it
holds a `~` or a `$VARIABLE` (a systemd `Environment=` line or a
`docker --env-file` leaves them in), also with those expanded:
`AWS_SHARED_CREDENTIALS_FILE='~/work/creds'` is `~/work/creds` to the AWS
tools, which expand it. `~` is your `$HOME` **and** your home as the
system records it (the password database, which is what OpenSSH reads):
both are denied when they differ, and an empty or relative `$HOME` counts as
none. When no home can be found at all, only the locations a variable names
and the `/run` ones are denied, and the harness says so on stderr.

| Tool | Locations |
|---|---|
| Claude Code | `~/.claude.json`; `~/.claude` and `$CLAUDE_CONFIG_DIR` in their own way (below) |
| Codex | `~/.codex`, `$CODEX_HOME` |
| Gemini | `~/.gemini` |
| GitHub CLI | `~/.config/gh`, `$GH_CONFIG_DIR`, `$XDG_CONFIG_HOME/gh` |
| GitLab CLI | `~/.config/glab-cli`, `$GLAB_CONFIG_DIR`, `$XDG_CONFIG_HOME/glab-cli` |
| SSH | `~/.ssh` |
| git credential store | `~/.git-credentials`, `~/.config/git/credentials`, `$XDG_CONFIG_HOME/git/credentials` |
| netrc | `~/.netrc`, `$NETRC` |
| AWS | `~/.aws`, `$AWS_SHARED_CREDENTIALS_FILE`, `$AWS_CONFIG_FILE`, `$AWS_WEB_IDENTITY_TOKEN_FILE`, `$AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE` |
| Kubernetes | `~/.kube`, each path in `$KUBECONFIG` |
| Docker | `~/.docker/config.json`, `$DOCKER_CONFIG/config.json`, `~/.dockercfg` |
| Podman, Buildah, Skopeo (registry logins) | `$REGISTRY_AUTH_FILE`, `$XDG_RUNTIME_DIR/containers/auth.json`, `/run/user/<uid>/containers/auth.json`, `/run/containers/<uid>/auth.json`, `~/.config/containers/auth.json`, `$XDG_CONFIG_HOME/containers/auth.json` |
| npm | `~/.npmrc`, `$NPM_CONFIG_USERCONFIG` |
| Cargo | `~/.cargo/credentials.toml`, `~/.cargo/credentials`, `$CARGO_HOME/credentials.toml`, `$CARGO_HOME/credentials` |
| PyPI | `~/.pypirc` |
| RubyGems | `~/.gem/credentials`, `~/.local/share/gem/credentials`, `$XDG_DATA_HOME/gem/credentials` |
| Hugging Face | `~/.cache/huggingface/stored_tokens`, `$HF_HOME/stored_tokens`, `$XDG_CACHE_HOME/huggingface/stored_tokens` (not the `token` file beside it — below) |
| Terraform | `~/.terraform.d/credentials.tfrc.json`, `~/.terraformrc`, `$TF_CLI_CONFIG_FILE` |
| gcloud | `~/.config/gcloud`, `$XDG_CONFIG_HOME/gcloud`, `$CLOUDSDK_CONFIG`, `$GOOGLE_APPLICATION_CREDENTIALS` |
| Azure | `~/.azure`, `$AZURE_CONFIG_DIR`, `$AZURE_CLIENT_CERTIFICATE_PATH`, `$AZURE_FEDERATED_TOKEN_FILE` |

The two `/run/...` paths are denied whether or not `$XDG_RUNTIME_DIR` is set:
a flow started from cron, a systemd service or a plain ssh session may not
have it, while a desktop `podman login` still wrote to `/run/user/<uid>`.

**The Claude Code config dir** (`~/.claude`, `$CLAUDE_CONFIG_DIR`) is
denied two ways. To the leaf's commands it is denied whole: the re-run sees
an empty directory. To the model's Read tool it is denied entry by entry —
every entry except `projects` (those present when the policy is written,
plus the CLI's own by name: `.credentials.json`, `settings.json`,
`settings.local.json`, `history.jsonl`, `daemon.json`, `file-history`,
`paste-cache`, `session-env`, `shell-snapshots`, `sessions`, `todos`,
`plans`, `ide`, `debug`, `backups`, `jobs`, `daemon`); under `projects`,
every folder present when the policy is written, by name, and in any folder
every session transcript (`projects/*/*.jsonl`), the sub-agent transcripts
and the project's `memory`. A `projects` that is a symlink is denied the
same way where it points; one that exists but cannot be listed is denied
whole. The reason: when a tool output is too large,
Claude Code saves it under `projects/<project>/<session>/tool-results/` and
the model opens it with Read. A deny of the whole directory refused the leaf
its own saved outputs. Claude Code names a session's folder after its
working directory, and each leaf runs in a fresh temporary one, so the
leaf's own folder does not exist yet when the policy is written, and every
folder that does is another session's. What stays readable to the Read tool
(never to the leaf's commands) is the saved outputs in a folder made after
the policy was written: the leaf's own, and those of another session started
in a new directory while the leaf runs. The policy carries one rule per
folder: on a host with 900 past sessions, about 900 rules. If you set
`CLAUDE_CODE_PROJECT_DIR_NAME` (Claude Code reads it beside
`$CLAUDE_CONFIG_DIR`), every session shares that one folder; once it exists
it is denied, and the leaf cannot open its own saved outputs. The leaf's
commands cannot read its saved outputs either, so a `grep` over one fails;
the model reads it with Read.

A config dir inside another (a `$CLAUDE_CONFIG_DIR` of
`~/.claude/profiles/work`, say) keeps its own rules: no Read rule written
for the outer dir reaches the inner one's `projects`, as Claude Code
matches a rule. Claude Code checks a path under more than one spelling,
reads a `?` as any one character, ignores case, and also applies each rule
with the plain part of its path resolved through symlinks. So the outer
dir's entry that holds the inner one (`profiles`) is denied entry by entry
in turn, and so is any entry whose rule would match the inner one: a
sibling `prod@us` (written `prod?us`) or `PROD-US` beside an active
`prod-us`, or `profiles` by way of a symlinked `$HOME` when
`$CLAUDE_CONFIG_DIR` gives the real path. The other profiles stay denied.
An entry made in such a directory during the run is not denied to the Read
tool. One that cannot be opened up this way (it cannot be listed, is a
file, or does not exist yet) is denied whole, the inner dir's saved outputs
with it. A symlink met on the way that leads back to a config dir
(`~/.claude/alias` → `~/.claude`), to a directory already being opened up
or to one above it (`~/.claude/r` → `/`), or to a directory that holds your
home, gets no rule of its own: what it leads to is denied under its own
name, and the Read tool checks a path in its resolved spelling too.
Followed instead, a link back would be walked again on every visit, and
the policy would never be written; and a rule for a link to `/` or to your
home would refuse the leaf every file there, because Claude Code also
applies a rule to the path it resolves to.

**Known gaps.** `~/.gitconfig` is deliberately **not** listed: git treats an
existing but unreadable global config as a fatal error, which would break
the re-run's own `git stash`. Keep tokens in a credential store listed
above, not in `.gitconfig`. The same goes for Maven (`~/.m2/settings.xml`,
`settings-security.xml`), Gradle (`gradle.properties` in `~/.gradle` or
`$GRADLE_USER_HOME`) and Composer (`auth.json` in `~/.config/composer`,
`~/.composer`, `$COMPOSER_HOME` or `$XDG_CONFIG_HOME/composer`): each tool
reads its file every time it starts and stops when it cannot, so denying it
would break every re-run that builds with that tool. Likewise Hugging Face's
`token` file (`~/.cache/huggingface/token`, `$HF_HOME/token`,
`$HF_TOKEN_PATH`) and Vault's `~/.vault-token`: with `HF_TOKEN` and
`VAULT_TOKEN` unset for the leaf's commands (below), each tool reads its
file on every call, and an unreadable one is an error to it, not a missing
token. **A token kept in one of these files stays readable to the re-run.**
On a host that runs Check leaves, keep such tokens out of them (Composer,
for instance, reads `COMPOSER_AUTH`, which is unset for the leaf's
commands).

A home, or a path a variable names, that holds one of `*`, `?`, `[`, `]`,
`{`, `}` or `\` is written as a pattern (above), and the sandbox denies a
pattern only as far as it matches when each command starts. It hides a
matched directory whole only when a file sits directly in it, otherwise
denies the files it finds one by one, and skips a link that does not
resolve. So under such a path, a credential file that appears while a
command runs is not denied to that command, and the names inside a denied
directory can stay visible to it. The Read tool's rules match the pattern
whenever they are checked, so the Read tool is not affected. A home or
variable path without those characters is denied as a plain path, with no
such gap.

**The variables unset** (a named minimum too): `ANTHROPIC_API_KEY`,
`ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`, `OPENAI_API_KEY`,
`CODEX_API_KEY`, `CODEX_ACCESS_TOKEN`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`,
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`,
`AWS_CONTAINER_AUTHORIZATION_TOKEN`, `NPM_TOKEN`, `CARGO_REGISTRY_TOKEN`,
`DOCKER_AUTH_CONFIG`, `SSH_AUTH_SOCK`, `GH_TOKEN`, `GITHUB_TOKEN`,
`GH_ENTERPRISE_TOKEN`, `GITHUB_ENTERPRISE_TOKEN`,
`ACTIONS_ID_TOKEN_REQUEST_TOKEN`, `ACTIONS_RUNTIME_TOKEN`, `GITLAB_TOKEN`,
`GITLAB_ACCESS_TOKEN`, `GL_TOKEN`, `CI_JOB_TOKEN`, `TWINE_PASSWORD`,
`GEM_HOST_API_KEY`, `COMPOSER_AUTH`, `HF_TOKEN`, `HUGGING_FACE_HUB_TOKEN`,
`VAULT_TOKEN`, `AZURE_CLIENT_SECRET`, `AZURE_CLIENT_CERTIFICATE_PASSWORD`,
`AZURE_PASSWORD`. The leaf *process* keeps them — its own auth is read
there — so this moves nobody's auth; only the commands it runs lose them. A
variable known only by a pattern (`CARGO_REGISTRIES_<NAME>_TOKEN`,
`TF_TOKEN_<host>`) cannot be listed this way and stays set.

#### The leaf sandbox

Every Claude Code Check leaf, the reviewer and each advisory, runs under the
policy the harness seeds into its temp cwd, whether or not `[leaves.sandbox]`
sets anything (issue #936): the sandbox on and failing closed
(`enabled: true`, `allowUnsandboxedCommands: false`,
`failIfUnavailable: true`), the credential deny
[above](#the-seeded-policy-denies-credential-reads), and any grant you opted
into. It runs with `--setting-sources project`, exactly once, so it loads
that file and none of your own settings files. When the harness cannot put
the policy in place, or cannot tell that the leaf will load it, the leaf
does not run.

**Which leaves this covers.** Claude Code Check leaves; a Check leaf with no
`family` is one. Each family, at a glance:

| `family` | Confined | Otherwise |
|---|---|---|
| `claude`, or none | by the seeded policy, when its `argv` is one of the shapes below | refused |
| `codex` | by [a policy of its own](#the-codex-leafs-own-policy), with the same deny | refused |
| `gemini` | never: its `argv` is not read | runs only with a [`posture_reason`](#a-leaf-the-harness-does-not-confine) |
| `generic`, `other`, a name of your own | by the seeded policy, when its `argv` is one of the shapes below | runs only with a `posture_reason` |

A CLI with no profile here, such as antigravity, is in the last row: the
harness has no confinement for it.

**The shapes the harness confines.** It reads the leaf's configured `argv`
word by word, with no shell parsing:

1. `claude`, or an absolute path whose last part is `claude`
   (`/usr/local/bin/claude`);
2. `node`, or an absolute path whose last part is `node`, then at once an
   absolute path ending in `/@anthropic-ai/claude-code/cli.js`, with no node
   options;
3. a bare `env`, then at once shape 1 or 2, with no `env` options and no
   `NAME=value` words: a variable set there (`PATH`, `HOME`, `LD_PRELOAD`,
   `CLAUDE_*`, `NODE_*`) could move what the harness relies on, so set it in
   the flow's environment instead.

A bare name is looked up on the flow's `PATH`; a relative path such as
`target/node_modules/.bin/claude` is never a shape, as it would run a Claude
Code from the tree under review. After the command, only these options:
`-p` / `--print`, `--verbose`, `--agent V`, `--permission-mode V`,
`--model V`, `--effort V`, `--output-format V`, `--max-turns V`,
`--append-system-prompt V`, and `--allowedTools` / `--allowed-tools` /
`--disallowedTools` / `--disallowed-tools` with one or more values. Each is
spelled `--opt V` or `--opt=V`; the `=` form holds exactly one value, so
write `--allowedTools=Read,Write` (in `--allowedTools=Read Write`, Claude
Code would read `Write` as the prompt). A value may not be empty or start
with `-`; there are no positional words, no `--`, and no option left at the
end without its value. `--add-dir` is not allowed: it widens what the leaf
may touch (the harness adds its own for grounding).

Under `family = "claude"`, or with no `family`, any other launcher or option
is **refused, by design**: an unlisted wrapper such as `npx`, `sudo`,
`bash -c` or `ionice` is not taken to be "probably fine". The leaf is not
run, its error log names the word and its position in `argv`, and §6 shows
"leaf did not run". The npm launchers (`npx`, `npm exec`, `pnpm dlx`, `bunx`,
`yarn dlx`) stay refused for now.

Under `generic`, `other` or a family name of your own, a leaf in one of
these shapes is confined as a claude one is. Anything else, an unlisted
wrapper around Claude Code included, is not confined, and runs only if you
accept that ([below](#a-leaf-the-harness-does-not-confine)).

A confined leaf spawns with a **built-in** profile, claude's under
`family = "claude"` or no family, the generic one otherwise (the role prompt
inlined, no stream). Its `[families.<name>]` table is ignored, and one
stderr line names each field it sets (even to the built-in's value) and the
profile it runs on: every field that adds flags (`stream_argv`,
`agent_flag`, `effort_argv`, `settings_scope_argv`, …) lands after the
`argv` read above, so an override could slip a `--settings` or a second
`--setting-sources` past it. For the same reason a leaf's `model`, `effort`
or `agent` may not start with `-`.

**The trust boundary.** The harness trusts the `claude` and `node` on the
flow's `PATH`, and the flow's environment, except two variables that refuse
the leaf: a non-empty `CLAUDE_CODE_RESTRICTED`, and any non-empty
`NODE_OPTIONS`. The error log names the variable, never its value.

**A claude plan reviewer is held to the same rules** (issue #1069): a
`[[leaves.plan_advisory]]` leaf with `family = "claude"`, or with a family
of your own whose table sets `settings_scope_argv`, runs only in one of the
shapes above, on the built-in profile, with no `model`, `effort` or `agent`
that starts with `-`, and in an environment that sets neither variable.
Otherwise it is not run: `plan-advisory-<id>.error.log` says why, and its
artifact is a `startup-empty` placeholder. A plan reviewer of any other
family, or with none, is seeded no policy, so none of this reads it; `pdca
doctor` reports that it is not confined.

**When a leaf is not run.** The settled `check-review.error.log` (or
`check-advisory-<id>.error.log`) says why, and the placeholder files it as
`startup-empty`, like a missing binary: §6 shows "leaf did not run".

**Your own settings.** The flag is on for every claude Check leaf, so the
leaf no longer reads your user settings:

- authentication kept there (`apiKeyHelper`, `env.ANTHROPIC_API_KEY`) is not
  seen. Move it into the environment, or the leaf fails at start (the error
  lands in the bundle's `*.error.log`);
- only your denies are carried over, from `~/.claude/settings.json` (and
  `$CLAUDE_CONFIG_DIR/settings.json`): the `sandbox.filesystem.denyRead`
  paths, the `permissions.deny` `Read(...)` rules and the
  `sandbox.credentials.envVars` entries with `mode: "deny"`. An `allowRead`
  of yours is carried only when it lies inside one of your own denies and,
  with `..` folded and symlinks resolved, reaches nothing the harness
  denies, in `denyRead` or by a `Read(...)` rule: `~/src/../.ssh` is
  dropped, as is `~/keys/pub` when `~/keys` links to `~/.ssh`, `/proc/self`
  (the harness denies `/proc` by a rule alone), and any entry through a link
  that cannot be followed. A rule also counts where its path resolves to,
  since Claude Code applies it there too. Entries are read as written,
  spaces included, and a dropped one is named on stderr. Nothing else is
  carried.

**Write and network confinement now apply.** A reviewer that ran with no
sandbox now gets its write and network confinement, so a red→green that
fetches packages needs those hosts in `allowedDomains`
([below](#giving-a-leaf-network-hosts-opt-in)) or its
command in `unsandboxed_commands`
([below](#docker-backed-conformance-gates-opt-in)).

**A host where the sandbox cannot start.** `failIfUnavailable` is on for
every claude Check leaf, so where Claude Code's sandbox cannot start, the
leaf comes back as a placeholder review and a §6 item, never an unconfined
review. That sandbox runs on macOS, Linux and WSL2 only: on native Windows
it is every claude Check leaf, so run the flow under WSL2. On Ubuntu 24.04
and later it includes the stock `/usr/bin/bwrap`: with
`kernel.apparmor_restrict_unprivileged_userns = 1` (the default), Ubuntu's
`bwrap-userns-restrict` profile lets `bwrap` create one user namespace but
runs what it starts under `unpriv_bwrap`, which denies every capability. Claude
Code's seccomp helper needs a capability inside a *nested* namespace, so every
sandboxed Bash call fails with `apply-seccomp: write /proc/self/setgroups …
Permission denied`. A local AppArmor override cannot loosen that `deny`.

`pdca doctor` reports it before a run. It prints `== leaf sandbox ==` for
every claude Check leaf the harness confines, whether or not `[leaves.sandbox]`
sets anything, and for a claude plan reviewer. There it looks up `bwrap` and
`socat` on the `PATH` a claude leaf gets, the installed copy below included.
It skips both on macOS, whose sandbox needs neither, and prints the header alone.
On Linux, with a `bwrap` there, the REQUIRED row `nested user
namespaces (bwrap)` runs `<bwrap> --ro-bind / / --dev /dev --proc /proc
--unshare-user unshare --user --map-root-user true` with the `bwrap` that leaf
would run. `MISSING` names the fix:

```bash
scripts/install-leaf-sandbox.sh --print   # every file it would install, with contents; no root
make sandbox-install                      # runs sudo scripts/install-leaf-sandbox.sh
make sandbox-uninstall                    # unload the profile, remove every installed file
```

The installer is opt-in; `make install` never runs it. It copies
`/usr/bin/bwrap` to `/usr/local/lib/pdca-harness/sandbox-bin/bwrap`, alone in
that directory, and loads an AppArmor profile that grants `userns` to that one
path and nothing else:

```text
profile pdca-harness-bwrap /usr/local/lib/pdca-harness/sandbox-bin/bwrap flags=(unconfined) {
  userns,
}
```

It also installs a refresh script,
`/usr/local/lib/pdca-harness/refresh-sandbox-bwrap` (outside `sandbox-bin/`),
and an apt `DPkg::Post-Invoke` hook that runs it, so a bubblewrap upgrade
refreshes the copy. A refresh that fails never fails apt. It removes a copy it
cannot refresh. If it can neither refresh nor remove the copy, it withdraws the
copy's grant instead: it unloads the profile and removes its file, so the grant
does not return at the next boot. `pdca doctor` then reports `MISSING` until
you re-run the installer. Removing bubblewrap removes the copy too.

Before it writes anything, the installer checks every path it will use: a
directory there must be root's and writable by root alone, and `sandbox-bin/`
may hold nothing but `bwrap`. It also refuses when the profile is loaded but
its file is gone, and names `--uninstall` as the fix. Then it runs the nested
check as the user who ran `sudo` (`$SUDO_USER`; root is not restricted, so a
root check proves nothing). A run that fails puts the host back as it found it.
What it added is removed. What it replaced is restored, including a working
earlier install, the owner and mode of a directory it reused, and the profile
the kernel had loaded. On a host where `/usr/bin/bwrap` already passes, it says
"not needed" and installs nothing. Re-running it is safe: identical files are
left alone. `--uninstall` unloads the profile first; when the profile will not
unload, it exits non-zero and removes nothing.

One run at a time: an install, an `--uninstall` and the apt refresh each take
one lock, a `flock` on `/run/pdca-harness-leaf-sandbox.lock`, before they read
what they will change, and keep it until they exit, a rollback included. So an
`--uninstall` started during a reinstall that then fails waits for its
rollback, and then removes everything. A run that is still waiting after 60
seconds stops with nothing changed. The lock file is root's alone (`0600`), so
no other user can hold it. It stays until the next boot, `--uninstall`
included: removing it while a run waits on it would let two runs lock two
different files.

The harness puts `sandbox-bin/` first on the `PATH` of every claude leaf,
interactive or headless, also when the rest of that `PATH` has no `bwrap`,
only while all of these hold:

- that directory, the `/usr/local/lib/pdca-harness` it is in and its `bwrap`
  are owned by root, not group- or other-writable, and not symlinks;
- the directory holds nothing else;
- the leaf can execute that `bwrap`;
- that `bwrap` has the same bytes as `/usr/bin/bwrap`, so a stale copy is
  never used.

A directory on `PATH` that someone else can write would let them plant any
command; if they can write its parent, they can replace it whole. Anything
beside `bwrap` would shadow a command of that name. If a leaf has the `gh`
guard shim, the shim stays first. That applies only to a directory the harness
made for the shim; a directory that is merely named like one gets no place
ahead of the copy. codex and generic leaves are never changed.

**The cost.** One program on the host, the copy, may create user namespaces
under an unconfined profile. That is what the stock restriction exists to
limit: anyone who can run that path can use the kernel's user-namespace
surface. `/usr/bin/bwrap` and every other program keep Ubuntu's restriction.
The alternative, `sudo sysctl kernel.apparmor_restrict_unprivileged_userns=0`,
lifts the restriction for every program on the host. Both are your decision,
not the harness's.

#### A leaf the harness does not confine

A gemini Check leaf, or one of another family outside the shapes
[above](#the-leaf-sandbox), re-runs the bundle's code with nothing of the
harness's between that code and your credentials. So it is **not run** unless
you accept that (issue #982). Its error log names the family and both ways
out:

- run the reviewer or advisory as a claude or codex leaf, which the harness
  confines;
- or record why you accept it, once for the instance:

  ```toml
  [leaves.sandbox]
  posture_reason = "Check runs on a throwaway VM that holds no credentials"
  ```

This is the same key that accepts a widened sandbox
([below](#the-codex-leaf-reaches-docker-a-different-way)), so a reason you
recorded for Docker also lets such a leaf run. It accepts nothing else: a
claude or codex leaf the harness refuses stays refused.

**An accepted leaf runs, and §6 says so.** Each one adds an open §6 row that
names it and its family, says it ran unconfined and quotes your reason. It
blocks `--accept` until you tick it. Like the
[reviewer's vendor](#the-reviewers-vendor) row it is about this Check, not the
patch: it never stops an auto-iterate rebuild, is never deferred, and each
Check decides it again.

The harness seeds such a leaf the credential deny, with no grant, the sandbox
not turned on and no `--setting-sources`. A family whose `[families.<name>]`
table sets a `settings_scope_argv` keeps its grants and flag. A gemini leaf is
seeded only when you set a network grant, and its CLI does not read that file.

The row comes from a record, `check-unconfined-review.json` or
`check-unconfined-advisory-<id>.json`, which holds the family, the reason and
whether the leaf started. Check writes it just before it starts the leaf, and
does not start a leaf it cannot write one for. Once the leaf's command runs, it
records that too. So:

- a `posture_reason` or `family` you change afterwards does not change the row;
- a leaf killed part-way keeps its row, even when the resumed Check refuses to
  run it again;
- a leaf whose command could not be started has no such row, only "leaf did not
  run";
- a leaf on record as about to start, but not as started, has a row saying that
  it may have run unconfined: the driver was killed in between, or the wrapper
  of a [memory bound](07-crosscutting.md#bounding-what-a-leaf-may-use) failed
  before the leaf's command ran;
- advisories that share an `id` share the record too, and each has its own row;
- a record that cannot be read gives a row saying that the leaf's confinement
  is not known.

A record speaks for one Check only. An iterate archives it with the attempt,
and a Check that starts afresh removes what an earlier one left before its
first gate runs. A leaf whose earlier record cannot be removed is not run. The
record is a file in the bundle, so an unconfined leaf can write to it. Check
writes the leaf's entry again when the leaf is done, but nothing guards the
file after that: the [digests](#evidence-written-after-the-last-comparison) do not cover
it.

When a piece of such a leaf's `argv` names Claude Code (a word whose last part
is `claude`, or one holding `@anthropic-ai/claude-code`), a stderr warning says
it is not confined and should set `family = "claude"`. The warning changes
nothing else.

#### The codex leaf's own policy

A **codex** Check leaf, the reviewer or an advisory, re-runs the same
untrusted tests, and reads none of the seeded file. So the harness puts the
same deny on its `argv` (issue #981): a codex permission profile under which
its commands read everything but the credential locations
[above](#the-seeded-policy-denies-credential-reads). The same variables are
unset for them, and no login shell is started, whose profile could set one
again. What they may write follows the sandbox mode in the leaf's configured
`argv`:

- `workspace-write`, the template's, or none: what that mode lets them write,
  which is the cwd (the target's copy is in it), a target handed over with
  `--add-dir`, `$TMPDIR` and `/tmp`;
- `read-only`: nothing.

The harness then takes `--sandbox` off the `argv` it spawns. codex lets a
sandbox mode there win over a permission profile without a word, and the
credentials would be readable again. The template's `argv` needs no edit.

**What its `argv` may hold.** `codex`, or an absolute path whose last part is
`codex`, then `exec`, then only these options, in any spelling codex reads:
`--sandbox` once, with one of the two modes above; `--skip-git-repo-check`,
`--json`, `--ephemeral`, `--ignore-rules`, `--strict-config`, `--oss`;
`--model V`, `--color V`, `--local-provider V`; and `--config KEY=V`,
`--enable V`, `--disable V`, unless the key or the feature is about the
sandbox, permissions, approvals, `shell_environment_policy`,
`allow_login_shell`, project trust (`projects`) or a config profile. Anything
else is **refused, by design**: `danger-full-access`,
`--dangerously-bypass-approvals-and-sandbox`, `--yolo`, `--profile`,
`--ask-for-approval`, `--remote`, `--cloud`, `--add-dir`, `--`, a prompt, an
option the harness does not know, and a command that is not codex under
`family = "codex"`. The leaf is not run, and its error log names the word and
its position in `argv`, never a value. A `[families.codex]` table is ignored,
with the stderr line a claude leaf's gets.

**The policy is tried before each spawn.** Neither the `argv` nor a version
number shows that codex keeps to a policy: one too old to know permission
profiles may ignore them and say nothing. So before every spawn, a retry
included, the harness has `codex sandbox` run one command under the same
policy, with the leaf's own codex, configuration, environment, shell and cwd,
and no model call. That command must not be able to read a file of the
harness's own that the policy denies beside the credentials, must be able to
read one in the cwd, and must find none of the variables set. Otherwise, or
when it has not ended after 60 seconds, the leaf is not run. The error log
says what was seen, and quotes codex when its sandbox failed: the cause can be
a codex too old for permission profiles, a host where its sandbox cannot start
(on Linux it needs a `bwrap` that can create a user namespace), or a location
it cannot deny ([11](11-troubleshooting.md#a-gate-or-review-did-not-say-pass-or-fail)).

**What else refuses the leaf.**

- A variable in the flow's environment whose name starts with
  `CODEX_EXEC_SERVER_` and whose value is not empty, or an `environments.toml`
  in codex's home (`$CODEX_HOME`, else `~/.codex`). Either can have the leaf's
  commands run somewhere else, while `codex sandbox` still runs here and finds
  the policy in force. codex 0.179.0 reads `CODEX_EXEC_SERVER_URL`, which names
  an executor, and `CODEX_EXEC_SERVER_NOISE_REGISTRY_URL`,
  `CODEX_EXEC_SERVER_NOISE_ENVIRONMENT_ID` and
  `CODEX_EXEC_SERVER_NOISE_AUTH_TOKEN`, which find one through a registry. The
  harness goes by the start of the name, so one that a later codex adds is
  refused too. The error log names the variables, never their values.
- A denied location that holds the leaf's cwd or its target.
- A denied variable that is set again by your codex config
  (`shell_environment_policy.set`) or by a file your shell reads whenever it
  starts (`$BASH_ENV`, `~/.bashrc`, `~/.zshenv`). The error log names the
  variable.

The two variables that refuse a claude leaf do not refuse a codex one: the
harness tries the policy in the environment the leaf gets.

**A command that asks to leave the sandbox is refused**, also when your codex
config names an `approvals_reviewer` that would let it out. Commands inside
the policy run without asking. So a confined codex reviewer cannot do what
needed an escalation before; the one grant it can be given is
[`network_access`](#the-codex-leaf-reaches-docker-a-different-way).

**Known gaps.** Beside those of [the locations](#the-seeded-policy-denies-credential-reads):

- **Your own codex denies do not apply to the leaf.** The harness's
  permission profile replaces the one your codex `config.toml` picks, its
  denies with it, and nothing is carried over. Nor are the denies in Claude
  Code's `settings.json`, which a claude leaf does get. A
  `[sandbox_workspace_write]` table and a `shell_environment_policy.exclude`
  of your own have no effect on it either.
- The MCP servers and hooks in your codex config run as they did, outside
  this policy.
- Managed codex settings, your organisation's, can overrule the policy. If they
  replace its permission profile, or set a denied variable again, the leaf is
  refused. If they forbid `approval_policy = "never"` and also require a
  reviewing model, that model can let a command out of the sandbox, and nothing
  shows it beforehand. Such a command can write wherever you can; codex 0.179.0
  still denies it the credential locations.
- A location is denied to a command as it stands when that command starts: a
  credential file that appears during a command is not denied to it, only to
  the next one. Under a path written as a pattern (one holding `*`, `?`, `[`
  and the like), codex denies the files it finds, so their names stay visible.
- A location that is not there is denied by its first missing part: with no
  `~/.cargo`, all of `~/.cargo`. In a home the leaf may write in (one below
  `/tmp` or `$TMPDIR`), codex puts an empty file there while a command runs and
  removes it afterwards. A codex that is killed leaves such files in that home
  (an empty `~/.cargo`, `~/.config` or `~/.ssh`): delete them.
- A home that is itself `/tmp` or `$TMPDIR` must hold a `~/.aws` and a
  `~/.codex`, empty or not. codex guards both names there in a way that
  collides with the deny of a missing one, and the leaf is refused.
- A codex installed inside a denied location cannot start its own sandbox, so
  the leaf is refused. Its standalone installer does that: it installs into
  `~/.codex`. Install it elsewhere, with npm for example.
- On native Windows every codex Check leaf is refused: the command that tries
  the policy needs a POSIX shell. Run the flow under WSL2.

#### Prior art is settled at Plan

Whether a fix was already merged, tried or rejected is the planner's to find
out ([03](03-plan.md#why-each-field-is-there)). It runs where the target's
history and your `gh` login are, and records in the brief's `Prior-art check`
the paths it searched, the base commit and date, and what merged history, open
PRs and closed PRs hold for them.

The reviewer does not search again. Its copy of the target is one commit with
no remote, and its sandbox holds no `gh` login
([above](#the-seeded-policy-denies-credential-reads)), so it could only ask you
the same question on every bundle (issue #575). It compares the field with the
patch, and raises prior art on `T5` in three cases:

- the field is missing or unfilled, or one of the three searches was not run;
- the patch changes an existing file outside the paths searched;
- the field names earlier work the brief does not answer.

Prior art never starts a rebuild. If a reviewer raises it on a gate row such as
`T4` all the same, the driver keeps it for you, since a builder cannot answer it.

#### The patch against the brief's Architecture field

When the brief carries an `Architecture` field
([03](03-plan.md#placing-each-change-in-the-targets-architecture)), the reviewer's
table gets one more row, `Architecture` (issue #1228). It compares the patch with
what the field declared: the modules touched, the modules and cross-layer
dependencies added, and the architecture documents the PR was to update.

A mismatch is `NEEDS-HUMAN`, never `FAIL`, because either side can be the wrong
one. It becomes a §6 item for you and never starts a rebuild; when auto-iterate
rebuilds for another finding, the item is kept for the handover. A brief without
the field gets no such row.

#### Giving a leaf network hosts (opt-in)

A red→green re-run that fetches packages needs the network, which the sandbox
blocks by default. The shipped `.claude/settings.json` documents the grant but
leaves it **off**:

```json
{ "sandbox": { "network": { "allowLocalBinding": true, "allowedDomains": [] } } }
```

Opt in by naming the hosts, for example:

```json
"allowedDomains": ["registry.npmjs.org"]
```

An **empty list seeds nothing** — that is what "off" means here — so this is
an explicit choice, not a default. Scoped to the hosts you name;
`deniedDomains` is carried too. An allowed host is one a test under review can
send data to, so name only what the re-run needs. `gh` has no login there
whatever you allow.

Domain scoping is **claude** only. A `codex` leaf has no `allowedDomains`
equivalent — its sandbox denies the network wholesale — so
it takes the all-or-nothing `network_access` grant described under
[Docker gates](#docker-backed-conformance-gates-opt-in) below.

#### Docker-backed conformance gates (opt-in)

A conformance gate that brings up a live cluster (`docker compose` → etcd /
TiKV / FDB) is **denied the Docker socket inside the leaf sandbox — even on a
Docker-capable host**. The runtime leg skips, its evidence can never be earned
at Check, and it defers to a human-run confirmer on *every* bundle. That is the
harness failing at its own purpose: the maintainer becomes the bottleneck for
a check that ought to be mechanical (issue #276).

Name the commands that need Docker, and **only those** run outside the
sandbox:

```toml
[leaves.sandbox]
unsandboxed_commands = ["cargo xtask fdb-conformance", "cargo xtask etcd-conformance"]
```

Every other Bash line the leaf writes stays fully confined. Empty (the
default) means no exemption at all, and a Docker-backed leg goes on deferring
to a human.

**"Only those" is enforced, not merely intended** — and a list of names on its
own enforces nothing. It takes three things, because there are three ways the
boundary evaporates that the list doesn't cover:

0. **No sandbox at all** — two ways, both closed by seeding `enabled: true`
   *and* `failIfUnavailable: true`.

   `sandbox.enabled` **defaults to false**, and (2) below deliberately drops
   your *user-scope* settings — which is exactly where an operator's
   `sandbox.enabled: true` normally lives. So without seeding it, bounding the
   exemption would **remove the very sandbox it claims to bound**, and every
   command would escape.

   And the sandbox does not fail closed on its own: if `enabled` is true but
   its dependencies (`bubblewrap`, `socat`) are missing, Claude Code *disables*
   it, warns, and runs every command unconfined. `failIfUnavailable` — which
   has effect **only when `enabled` is true** — makes the leaf **refuse to
   start** instead. A bounded exemption on top of no sandbox is not bounded; it
   is nothing. `pdca doctor` checks the same dependencies *before* a run (they
   are **required** rows); this catches the operator who skipped it.
1. **The escape hatch.** The harness seeds `allowUnsandboxedCommands: false`
   beside the list. Claude Code defaults that key to **true**, and while it is
   true the model may retry *any* sandbox-denied command with the
   `dangerouslyDisableSandbox` parameter and have it run unconfined. With it
   false, that parameter is ignored outright.
2. **Scope concatenation.** The leaf runs with `--setting-sources project`, so
   it loads *only* the settings the harness seeds. Array-valued settings
   **concatenate** across scopes (user → project → local → managed), and the
   union is **monotonic** — no scope, not even managed policy, can remove what
   a lower one added. So your own `~/.claude/settings.json`
   `excludedCommands` (your *interactive* exemptions — a broad `docker *`)
   would merge straight into the leaf, and nothing the harness writes could
   subtract them. The list would be a *floor*, not a ceiling. The only fix is
   to not load that scope.

> **The one scope the harness cannot bound: enterprise managed policy.**
> `--setting-sources` excludes *user* and *local* settings, but Claude Code
> **always** loads managed policy (`managed-settings.json`) regardless. Since
> array settings only ever concatenate, a managed policy carrying
> `sandbox.excludedCommands` widens the leaf's exemption and **nothing the
> harness can do will narrow it** — the list stays a ceiling with respect to
> *your* settings, but not with respect to *your organisation's*. That is by
> design on Claude Code's side: managed policy is meant to outrank everything.
> If your org sets one, read it before relying on the boundary below. The
> harness cannot, and does not, override it.

> **The cost of (2).** The leaf no longer reads your user-scope settings at
> all. If your **auth** lives there (`apiKeyHelper`, or `env.ANTHROPIC_API_KEY`),
> move it into the environment or the leaf will fail to start. It fails
> loudly, and the error lands in the bundle's `*.error.log`.

(0) to (2) apply to every claude Check leaf, exemption or not, and the
exemption adds just its `excludedCommands` ([the leaf sandbox](#the-leaf-sandbox)). And this
is **claude-family only** — a family that cannot be confined to the harness's
own settings (codex) cannot have a bounded exemption, so the harness
**refuses** the grant there rather than hand out an unbounded one.

**Why a named command, and not a socket grant.** The sandbox schema *does*
offer `allowAllUnixSockets`, which would reach the Docker socket too — but it
hands **every** command the leaf runs access to **every** unix socket. And the
Docker socket on a root-owned daemon is effectively root on the host: anything
that can talk to it can start a container with `-v /:/host`. Check which you
have:

```bash
ls -l /var/run/docker.sock      # root:docker  → the daemon runs as root
```

The reviewer leaf has `Bash`. Giving it a root-adjacent socket for *any*
command it cares to write is a far larger grant than letting *one command you
wrote* run unconfined. So the harness does not seed `allowAllUnixSockets` at
all — it is not in the allow-list, and setting it has no effect on a leaf.

**Hardening.** A **rootless** daemon (podman, or rootless `dockerd`) makes
socket access user-level instead of root-level, which de-fangs this entire
class of risk. Prefer it where you can. Match the command precisely, too —
this is a capability, so `docker *` hands the leaf far more than
`cargo xtask fdb-conformance` does.

**The exemption list is harness-owned, on purpose.** The driver never inherits
your project's own `.claude/settings.json` `sandbox.excludedCommands` — that
is *your* gate workaround, and a leaf must not silently acquire whatever you
exempted for CI. A leaf's exemption is declared once, deliberately, in
`pdca.toml`. A claude publisher does load that file, since it runs in the
instance root, and takes no exemption at all: it is not started while the file
sets such a key ([03](03-plan.md#stop-discipline)).

#### The codex leaf reaches Docker a different way

Everything above is the **claude** shape. A `codex` leaf's sandbox
([its own policy](#the-codex-leafs-own-policy)) denies the Docker socket too,
but it cannot take *any* of it: it does not read the settings the harness
seeds, and codex has no per-command exemption to give it. The harness
therefore **refuses** `unsandboxed_commands` on codex rather than hand out an
unbounded grant, and points you here.

Its denial is **not a filesystem denial** — a relayed socket in a directory
codex *can* write is refused just the same. It is the seccomp/network layer.
So no path grant fixes it, and only one thing does:

```toml
[leaves.sandbox]
network_access = true       # codex: open the leaf's socket/network layer
```

The driver then opens the network in the permission profile a codex leaf runs
under (`-c permissions.pdca-harness-check-leaf.network={enabled=true}`); the
credential deny stays as it is. That reaches the Docker socket, and every host
on the network. This is the one line Wyrd's `pdca.toml` carries under
`[leaves.sandbox]`.

**The two grants have different shapes, and neither is strictly tighter.**
Read them together:

| | what escapes | what stays confined | reads | env |
|---|---|---|---|---|
| **claude** — `unsandboxed_commands` | a **named command**, fully (filesystem too) | every *other* command | credential locations **denied** to every other command ([the seeded policy](#the-seeded-policy-denies-credential-reads)); the named command can read them | credential variables **unset** for every other command; the named command inherits them |
| **codex** — `network_access` | the **socket/network layer**, for *every* command (no per-domain scoping) | the **filesystem**, for every command | credential locations **denied** to every command ([its own policy](#the-codex-leafs-own-policy)) | credential variables **unset** for every command |

So they are deliberately **separate keys**. `unsandboxed_commands` promises
*"only these commands leave the sandbox"* — a promise codex's grant would not
keep, since it frees the network for every command the leaf writes. Naming a
command therefore never implies the network grant; you opt into each
explicitly.

**`pdca doctor` shows each leaf's posture before a run.** Under
`== reviewer sandbox posture ==` it prints one
`reviewer sandbox posture (<role>)` row per command-mode reviewer,
`[[leaves.advisory]]` and `[[leaves.plan_advisory]]` leaf, judged the way the
run will spawn it. `OK` means the leaf is confined, with the
[named-minimum deny](#the-seeded-policy-denies-credential-reads) and its
credential variables unset, and nothing widens it: a claude Check leaf with
no `unsandboxed_commands`, a codex one with no `network_access` (doctor
[tries its policy](#the-codex-leafs-own-policy) as the run does), or a claude
plan reviewer. Your domain grants (`allowedDomains`, `allowLocalBinding`) do
not count against it, nor does an `unsandboxed_commands` a codex leaf never
gets. Anything weaker is a REQUIRED `MISSING` that names what is weaker:
either row of the table above, or a gemini or other leaf the harness does not
confine, which has no read deny at all: as a reviewer or advisory it is
[not run](#a-leaf-the-harness-does-not-confine). If you accept that, record
why, once for the instance:

```toml
[leaves.sandbox]
posture_reason = "Docker conformance gate needs the socket; see ADR-0007"
```

The row is then a `WARN` quoting your reason, and `pdca doctor --strict` still
fails on it: a recorded reason accepts a weaker sandbox, it does not make it
OK. A non-string or blank `posture_reason` counts as absent, with a `config:`
line on stderr. A claude or codex leaf the harness will not spawn stays
`MISSING` whatever the reason says, a claude plan reviewer
([the same rules](#the-leaf-sandbox)) included.

Both are moot against a **root-owned** daemon, mind: anything that can talk to
that socket can start a container with `-v /:/host`, so the filesystem
confinement codex retains buys little there. The rootless hardening above is
the real answer for either family.

This covers the **reviewer and advisory leaves**. It does *not* cover the
**gates**: gate commands are plain subprocesses of `pdca`, so they inherit
whatever sandbox the operator's own shell already has. If you launch
`pdca flow` from inside a sandboxed agent shell, a gate that binds loopback
still fails. Run `pdca` from an unsandboxed shell, or exempt the test runner
via `sandbox.excludedCommands` in your own settings (that exemption stays in
*your* settings — the driver never seeds it into a leaf).

### Assembly — the SUMMARY the human signs

The driver folds brief + gates + review into `SUMMARY.md`, a 10-section
document. The two sections that drive the human decision are **§6
NEEDS-HUMAN** (what you must clear) and **§9 Check sign-off** (where you
record the verdict). When `SUMMARY.md` exists with an empty §9, the bundle is
`AWAITING_SIGNOFF` and the driver **stops**.

#### An unregistered dependency is a §6 item (issue #263)

§6 is also where an **unregistered dependency** surfaces. When a slice needs
something a human must install or provide — a build tool (`protoc`), a runtime
service (Docker, a live etcd) — the brief's `External dependencies` names it
as a **backticked token equal to the `id` of a `[[doctor.checks]]` row** in
your `pdca.toml`:

```toml
[[doctor.checks]]
id   = "protoc"                          # ← the brief writes `protoc`
cmd  = "protoc --version"                # how to detect it
hint = "apt install protobuf-compiler"   # how a human provides it
```

At Check the driver reconciles the two. A declared dependency with **no row
that detects it** becomes a §6 item, and the C6 guard below holds `--accept`
until the row exists. That makes registration a *forcing function* rather than
advice: `pdca doctor` prompts you with the install hint up front, instead of
the dependency surfacing mid-cycle as a cryptic build failure. This is the
Check-time backstop for the same reconciliation the [dependency guard](03-plan.md#entry-and-exit-the-guards-around-plan)
already runs at Plan exit and again at Do's own exit
([step 04](04-do.md#the-leaf-and-the-guards-around-it)) — three chances to
catch it, never a fourth path to a verdict.

The reviewer can't do this — its sandbox has no `pdca.toml`, so it cannot know
which rows exist — and it isn't a judgment call anyway; it's set membership,
so the driver decides it deterministically. Two consequences worth knowing:

- **A row without a `cmd` registers nothing.** `pdca doctor` skips it, so it
  would never detect anything; it does not silence the §6 item.
- **A dependency nothing can detect is exempt.** A required *topology* — a
  ≥3-replica cluster, a partition-capable stack — goes in plain prose
  (unbackticked), or as a backticked token annotated
  `` `x` (no-check: <why>) ``.

Rows are read from `pdca.toml` as it stands when Check runs, so a row that
Plan registered — or that you pasted in from the builder's proposal at Do —
counts within the same cycle.

### The C6 accept-guard

One rule connects §6 to sign-off: **you cannot `--accept` while any §6 item
is unchecked.** That's the `C6` guard. It's why the §6 items above are `- [x]`
in the accepted example — the human worked them before accepting.
(`--iterate-*` and `--discontinue` are *not* guarded — you can redirect or
abandon a bundle with §6 still open.) A **gating** gate that hard-FAILS
(`overall = fail`, not just an advisory row) also lands in §6 (issue #166), so
the guard blocks accept on a red gate too — you clear it with a conscious
override, `--iterate`, or `--discontinue`, never by it slipping silently to
COMPLETE. The guard reads the §6 the driver assembled, the last
`## 6. NEEDS-HUMAN` heading in the file: a reviewer that quotes a §6 block in
its report puts that quote in §5, above the real one, and a box ticked in the
quote doesn't count.

If the refusal also names the record of an unfinished gate run, delete that file
before you tick anything. With it there, your tick
[holds the bundle](#an-unfinished-gate-run-holds-the-bundle).

**What the sign-off session leaves in §9 is never believed** (ADR-0025, issue
#710). The session needs `Edit`, `Write` and `Bash` on the bundle to tick §6
and write `signoff-decision`, so nothing stops it writing an outcome into §9.
Instead, the driver puts §9's own lines back as they were once the session
ends, however it ends. If the driver is killed before that, a §9 that changed
[holds the bundle](#an-unfinished-gate-run-holds-the-bundle).
Your §6 ticks and notes and your §10 lines are kept.
The decision in `signoff-decision` is then applied as usual: C6 refuses an
accept while a §6 row is open, and `signoff.record` writes §9 otherwise. A
stderr line names the bundle and says the outcome was not the driver's. A
`pdca signoff` you run from another shell while the session is open is undone
the same way, so sign off again.

If §9 cannot be put back (it was removed or doubled, another section's lines
ended up in it, or the file cannot be written), or an open §6 row that the session
hid cannot be opened again, `SUMMARY.md` is moved aside and the bundle reassembles.
If that fails too, the run publishes, folds and accepts nothing of the bundle, exits
1, and names the file to repair. The record of the session stays, so later commands
[hold the bundle too](#an-unfinished-gate-run-holds-the-bundle), until you release it
in one of the ways that the line gives.

Only the driver's own §9 counts: the one `## 9. Check sign-off` heading, from
`## 6.` on, that no code fence or HTML comment quotes. So a §6 or §10 note can
quote a filled-in §9: the quote is kept, is not the outcome and is no second
§9. When it isn't clear which §9 is the driver's, none counts, and the file is
moved aside. A comment opens at the start of a line or list item, or after a
block-level tag such as `<div>`; a `<!--` after other text quotes nothing. It
isn't clear, for example, when

- a second one stands there unquoted;
- a fence opened in §6 is closed only below §9;
- a note copies all four closing headings, `## 7.` to `## 10.`, and there is a
  quote in §6, be it that copy or another one.

A `## 6. NEEDS-HUMAN` or `## 9. Check sign-off` line in the text assembly pastes
above §6, such as the review, goes down a level.

A box in a code fence or an HTML comment in §6 is an example, not a row, so a
note's `- [ ] example only` holds no accept back. A fence or comment that is
never closed quotes nothing there. While §6 has one, every open box in it
counts, an example's too, since one fence too many turns the pairs around. A
row that was open before the session, and that the session left open in such an
example or outside §6, is open in §6 again once the session ends; a stderr line
names it.

### The four dispositions, mechanically

Each disposition maps to a state transition the driver applies the instant
you record it:

| Disposition | §9 outcome | New state | What the driver does |
|-------------|-----------|-----------|----------------------|
| `--accept` | `merged-wider` | `COMPLETE` | Freezes the bundle; publish can run |
| `--iterate-do` | `iterated-to-Do` | → `PLANNED` | Archives Do+Check into `iteration-v<N>/`, keeps the brief, re-runs the builder |
| `--iterate-plan` | `iterated-to-Plan` | → `UNPLANNED` | Archives the **whole attempt incl. brief**, you re-spec |
| `--discontinue` | `discontinued` | `DISCONTINUED` | Records §9, no transition, drops from the pending set |

> `--discontinue` is the disposition this harness version
> ([v0.18.0](https://github.com/eduralph/pdca-harness/releases)) unified — the
> action, the `discontinued` §9 outcome, and the terminal `DISCONTINUED` state
> now all share one word. Use it for work that, on inspection, doesn't fit the
> cycle (handled out-of-band, duplicate, won't-fix) — a deliberate abandon,
> independent of §6.

**Auto-iterate** — `[driver].auto_iterate = true` lets the driver record
`iterate-do` for you while Check's §6 still has implementation findings, so
Do→Check keeps iterating while the reviewer keeps finding things only Do can
fix. Findings that need your judgment are held and handed to you in §6 when it
stops. It never accepts and never ticks a `- [ ]` — the eligibility rule, the
deferred findings, what stops the loop, and its guarantees are all in
[step 07](07-crosscutting.md#auto-iterate-the-driver-deciding-for-itself).
779's first round above is one of its rounds.

### Publish's STOP discipline, and batches

The PR opens as a *draft*, and on the normal single-cycle and `stack`-mode
paths a human marks it ready — the harness never does. Wyrd's governance makes
this explicit (INTEGRATION §10): *"PRs open as draft; the human re-reads and
marks ready. The builder/publisher leaves never `gh pr ready` / `gh pr merge`
(mechanically blocked by `builder_guard.py`). Under `wave_mode = "stack"` this
gate holds for EVERY PR, non-final waves included: the driver merges nothing."*
(`builder_guard.py` holds those leaves' `gh` calls to an allow-list — reads,
comments (`--body`, `--body-file` and `--repo` only) and a draft PR — and does not
judge `git`; the host's branch protection keeps pushes off protected branches. It is a
backstop with stated limits: it does not see a `gh` that another program or a script
starts, the `gh` shim misses one run past its `PATH` entry, a comment reaches a host
that merges on a comment command, `gh api` GET reads whatever the token can, and
environment variables such as `GH_DEBUG` or `GH_PAGER` are not judged (#1246);
[architecture §8.6](design/architecture/08-crosscutting-concepts.md#86-stop-discipline)
lists them all.)
The one carve-out is the opt-in `wave_mode = "merge"`, where the driver readies
and merges each *non-final* wave's PRs to advance the base; even there the
**final** wave's PR stays a draft for your ready-mark.

This holds for a **batch**, too. A multi-id `pdca flow` runs the batch as
dependency waves ([09 parallel lanes in the spec](../template/PCDA/quality-cycle/09-parallel-lanes.md);
mechanics in [step 07](07-crosscutting.md#waves-in-execution)); in the default
`stack` mode each wave's published PR branches are folded onto a run-scoped
integration branch, each dependent is built on a base holding only the
prerequisites it declares (at a seam, such as a prerequisite carried from an
earlier run, on the run's whole line, so its PR carries every earlier-wave
branch), and it opens a **stacked** draft PR against the real
base — the harness still never merges, so you review and merge the stack
bottom-up yourself, with merge commits. That is how #885 and #886 landed.
`[driver].wave_mode = "none"` keeps the wave order but stacks nothing: each
accepted fix gets a plain draft PR off the real base, and a dependent waits
until its prerequisite has merged. Only the opt-in `[driver].wave_mode =
"merge"` (own-repo / CD, where you hold merge rights on the base) relaxes the
discipline, `gh pr merge`-ing each wave before the next builds.

State: `COMPLETE`, published. On to the cross-cycle beat — [step 06](06-act.md).

← [04 Do](04-do.md) · [Index](README.md) · next: [06 Act →](06-act.md)
