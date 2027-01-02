# Upgrading an instance — what the template owns, what is yours, and `copier update`

← [09 Configuration reference](09-configuration-reference.md) · [Index](README.md) · next: [11 Troubleshooting →](11-troubleshooting.md)

A rendered project is two things in one tree: files the template owns and
re-renders on every update, and files that are yours. Knowing which is which
decides where you make a change, how you carry one you had to make in the wrong
place, and what to check after an upgrade.

## The ownership boundary

**The template owns these.** `copier update` re-renders them from the new
release and merges that against your tree. Edit them only as a last resort, and
mark the edit (below):

| Path | What it is |
|---|---|
| `src/pdca_harness/` | The driver. Never edit; a fix belongs upstream. |
| `agents/*.md`, `.claude/agents/*.md` | The leaves' role prompts (vendor-neutral bodies and their Claude wrappers). |
| `.claude/hooks/builder_guard.py`, `handoff_guard.py` | The STOP-discipline hook and the session exit check. |
| `.claude/settings.json` | The sandbox and permission settings the driver seeds into leaves. |
| `scripts/bootstrap-tools.sh`, `scripts/install.ps1`, `scripts/size-calibrate`, `scripts/checks/` | The bootstrap, the sizing calibrator, the reference checks. |
| `templates/*.tpl` | The artifact templates ([below](#the-templates-folder)). |
| `PCDA/` | The vendored model spec. Reference only. |
| `docs/principles.md`, `docs/fork-discipline.md` | The generic planning principles and the fork contribution rules ([below](#the-documents-a-render-ships)). |
| `README.md`, `CLAUDE.md`, `AGENTS.md`, `CONTRIBUTING.md`, `Makefile`, `pyproject.toml`, `examples/toy/`, `engine/README.md` | Project scaffolding, rendered from your answers. |
| `.github/workflows/check-gates.yml` | The merge re-gate, when `ship_ci_workflow` was on. |

**These are yours.** The template renders a skeleton once and then only merges;
your content is what the update preserves:

| Path | What you put there |
|---|---|
| `pdca.toml` | Every key you set: gate rows, leaf commands, doctor rows, checkouts. The most-edited file, so the most-tested merge path (below). |
| `docs/INTEGRATION.md` | Your repo's concretizations, the 11 items. |
| `engine/` | Your gate runners and verifiers. The template ships a skeleton `run-verify.sh` and a README; everything you add is yours. |
| `scripts/bootstrap-tools.d/*.sh`, `[install].extra_bootstrap` | Your gate toolchain's provisioning. |
| `results/`, `process/` | Bundles, the Act log and ledger. Never touched by an update. |
| `.claude/settings.local.json`, `.venv/`, `.copier-answers.yml` | Machine-local permissions, the install, and the record Copier keeps of your answers and the template commit. `.copier-answers.yml` is committed and never hand-edited, with one exception: a relative `_src_path` ([01](01-render-and-integrate.md#1a-render-the-template)). |

The rendered `CLAUDE.md` tells agents working inside the instance the same
boundary from their side: `agents/*.md` is template machinery, so a prompt change
an Act review wants is filed upstream, not edited locally.

## What `copier update` does

1. It reads `.copier-answers.yml`: `_src_path` (where the template is) and
   `_commit` (the release you are on, `v0.59.0` for Wyrd).
2. It renders the template twice, at your current release and at the new one,
   and applies the difference to your tree as a **three-way merge**, so a key you
   set in `pdca.toml` and a row you appended survive a release that changed the
   lines around them.
3. Where the template and your edit changed the same lines, the merge leaves
   **conflict markers inline** in the file. In `pdca.toml` that means every
   `pdca` command exits 2 at config load until you resolve them
   ([11](11-troubleshooting.md)). The template keeps new `[driver]` keys away
   from the lines instances commonly edit to make this rare.
4. It writes the new `_commit` into `.copier-answers.yml`.

Copier re-asks the render questions with your previous answers pre-filled;
accept them unless the release added a question. A release never switches a
leaf from `stub` to `command` or turns the sizer on: an update must never start
spending model calls an instance did not ask for.

## The procedure

```bash
# 1. never under a live flow — a running pdca imports the code you are about to replace
git worktree add ../my-instance.upgrade main && cd ../my-instance.upgrade

# 2. read what changed: each release tag carries its notes
git -C ../pdca-harness fetch --tags && git -C ../pdca-harness show v0.60.0 --no-patch

# 3. update, then look for markers
copier update
grep -rn '^<<<<<<<\|^>>>>>>>' pdca.toml docs/INTEGRATION.md engine/ || echo "no conflicts"

# 4. prove the result before any real cycle
make install          # re-provisions if pdca.toml or the bootstrap changed
pdca doctor
make check
pdca flow TOY --rehearse

# 5. commit, review the diff as a PR like any other change, merge, then pull into the live checkout
```

Step 1 is the rule from [04](04-do.md#the-harness-checkout-is-not-isolated--dont-do-git-maintenance-under-a-live-flow-issue-130):
a branch switch or `copier update` under a live `pdca flow` rewrites
`src/pdca_harness/*.py` beneath a running interpreter, and any subprocess it
spawns afterward runs mixed-version code.

Step 4's `make install` provisions only the upgrade worktree's `.venv`, so after step 5's
pull run `make install` in the live checkout too: the STOP guard requires `bashwalker`, the
one package the harness pins (ADR-0024), from the environment of the checkout that runs the
cycle, and until it is installed there the guard blocks every `gh` call of the builder and
the publisher.

Releases are tags of the form `vX.Y.0`, one minor per release, each annotated
with its notes; the next version's work is the one open milestone on the
template repo. Bug fixes for the latest release are patch tags, `vX.Y.Z`.
`copier update --vcs-ref vX.Y.Z` moves to a specific release rather than the
newest tag.

A release may be preceded by candidates, `vX.Y.0-rcN`. `copier update` treats
them as pre-releases and skips them, so an instance moves onto a candidate only
when asked: `copier update --vcs-ref vX.Y.0-rcN`. Updating from a candidate to
the final `vX.Y.0` is an ordinary `copier update`.

**A same-family reviewer fails `pdca doctor` (issue #710).** A reviewer of the
builder's own vendor family, which the template allowed as a fallback, is now a
REQUIRED failure of the `reviewer vendor` row, so step 4's `pdca doctor` exits 1 on
it. Either give `[leaves.reviewer]` a different `family` and `argv`, or record why
you accept it with `same_family_reason = "<why>"` in that table; the row is then a
warning, and every Check adds a §6 row saying the review was not independent
([05](05-check.md#the-reviewers-vendor)).

A review an older harness filed has no `check-reviewer.json`, so a bundle in flight
across the upgrade gets one §6 row that blocks accept, whatever the families, the next
time its summary is assembled: "no reviewer record goes with this review". Setting
`family` does not clear it. Confirm by hand which vendors ran, then tick it.

**A bundle whose gate run was killed can now read `HELD` (issue #1294)** if its files
changed, whether a row did that or you did since then, by ticking a box in `SUMMARY.md`, say;
[11](11-troubleshooting.md#a-bundle-stops-where-you-did-not-expect) says how to release it.
So can one whose builder or sizer was killed, and one whose Do was refused with something
left in it that was not undone, which a re-run used to build on or believe (issue #1295).
Every command respects that now (issue #1297). `pdca flow` drives none of the ids if one of
them is held. `publish`, `revert`, `revalidate`, `split`, `try`, `waves` and `cleanup` refuse
such a bundle and exit 1. In merge and none mode, one held bundle keeps the others from being
published until you release it. And `publish` sends only the commit message and the PR body that
passed your contribution check (T4): one that rewrites either of them every time it runs now
stops the publish, so let it leave a text alone that is in order.
Nothing needs migrating, but if you keep your own `.gitignore`, add `.unfinished-beats/`.

**Evidence that changes after the driver's last look at it holds the bundle (issue #1289).**
The driver now keeps digests of `patch.diff`, `close-disposition`, `check-gates.json` and a signed
§9 in `.unfinished-beats/`. Bundles you have get them when a beat next runs on them, and read as
before until then. If a script of yours writes one of these files, or types an outcome into §9,
the bundle reads `HELD` afterwards: use `pdca signoff` for the outcome, and delete the bundle's
`.seal` file after another such edit
([05](05-check.md#evidence-written-after-the-last-comparison)).

**A codex Check leaf that turns its sandbox off is refused (issue #981).** The
harness now runs a codex reviewer or `[[leaves.advisory]]` under a policy of its own,
which keeps your credentials from the commands the leaf runs. The template's `argv`
needs no edit. One that turns the sandbox off or could replace that policy is refused:
`--dangerously-bypass-approvals-and-sandbox`, `--yolo`, `--sandbox danger-full-access`,
`--profile` and others ([05](05-check.md#the-codex-leafs-own-policy) lists what an
`argv` may hold). A refused leaf does not start and never falls back to running
unconfined, so the bundle gets no review from it, and §6 says so. Give the reviewer
this `argv` in `pdca.toml`, and each codex `[[leaves.advisory]]` the same:

```toml
[leaves.reviewer]
argv = ["codex", "exec", "--sandbox", "workspace-write", "--skip-git-repo-check"]
```

What changes for a leaf that ran without a sandbox:

- No command can leave the sandbox, and codex has no exemption for a single command. A
  check that needs Docker or the network needs `[leaves.sandbox] network_access = true`,
  which opens the network to every command the leaf runs
  ([05](05-check.md#the-codex-leaf-reaches-docker-a-different-way)). `pdca doctor` then
  fails the leaf's sandbox posture row until `[leaves.sandbox] posture_reason` records
  why you accept that.
- `gh` has no login inside the sandbox, with or without that key.
- The host needs a codex that knows permission profiles, and must be able to start
  codex's sandbox. On native Windows that means running the flow under WSL2.

Step 4's `pdca doctor` tries the policy with each of these leaves' own codex and exits 1
on one that would be refused, naming the cause; [11](11-troubleshooting.md) says what to
do about each. A `posture_reason` does not accept a refused codex leaf. Run it before the
first real cycle.

**A Check leaf the harness cannot confine is refused, or §6 says it ran unconfined (issue
#982).** This is about a reviewer or `[[leaves.advisory]]` of family `gemini`, and one of
family `generic`, `other` or a name of your own whose `argv` is not a Claude Code command the
harness confines. It used to run with everything you can read, and the bundle did not say so.

- **With no `[leaves.sandbox] posture_reason`** it no longer runs: the bundle gets no review
  from it, and §6 says "leaf did not run". Run it as a claude or codex leaf, or record why you
  accept it. Step 4's `pdca doctor` exits 1 on such a leaf and says that Check will not run it.
- **With a `posture_reason` already set**, for `network_access` say, nothing is refused: that
  reason now also accepts this leaf, and it runs as before. The one sign is an open §6 row per
  such leaf in every Check, naming it, saying it ran unconfined and quoting the reason; accept
  waits until you tick it. If the reason was not meant for that leaf, move the leaf to claude or
  codex, or reword the reason so that it covers both.

A review filed before the upgrade gets no such row, whichever leaf wrote it: nothing recorded
then how it ran ([05](05-check.md#a-leaf-the-harness-does-not-confine)).

**A claude plan reviewer is held to the Check leaves' rules (issue #1069).** A
`[[leaves.plan_advisory]]` leaf with `family = "claude"` no longer runs when its `argv` is not
one of the shapes the harness confines (a wrapper such as `npx`, an option such as
`--settings`), or while the flow's environment sets `NODE_OPTIONS` or
`CLAUDE_CODE_RESTRICTED`: the bundle gets a "NOT COMPLETED" placeholder that says why, and
step 4's `pdca doctor` exits 1 on it. Its `[families.claude]` table is ignored, with a line on
stderr. The template's own example needs no edit ([05](05-check.md#the-leaf-sandbox)).

**A claude publisher runs in a sandbox (issue #929).** What it runs and reads no longer
gets the keys in your environment or the credential files the policy names; the CLI itself
still logs in ([03](03-plan.md#stop-discipline)). The template's `argv` and
`.claude/settings.json` need no edit. Publish stops with the two texts missing, and one line
says why, if:

- the host can't start Claude Code's sandbox: install `bubblewrap` and `socat`, as a claude
  builder already needs, and on native Windows run the flow under WSL2;
- your tracked `.claude/settings.json` holds a key that would merge into the policy:
  `sandbox.excludedCommands`, `permissions.defaultMode` or `hooks`, for example, or an `env`
  that sets a variable the leaf keeps, such as `PATH`. Move it to
  `.claude/settings.local.json`. This leaf does not load that file; your own sessions in the
  instance load both, so they keep the setting;
- an `Edit(…)` or `Write(…)` rule in that file's `permissions.allow`, or in the leaf's
  `--allowedTools`, has a path outside the instance, such as `Edit(~/bin/**)`: move the one, take
  out the other. `Edit` and `Write` with no path can stay;
- a rule in that file's `permissions.deny`, or in the leaf's `--disallowedTools`, is an exception
  to other denies, such as `Read(!sample.env)`: move the one, take out the other;
- its `argv` starts a wrapper script, or holds an option that could widen the sandbox.

Step 4's `pdca doctor` exits 1 on each of these. Five more reasons show at publish only. A
name in the instance root, in `results/` or in the bundle that is not valid UTF-8 or, on
Linux, has `*`, `?`, `[`, `]`, `{`, `}` or `\` in it: rename it. A deny in your own Claude
settings that covers the instance, takes the whole Read tool or names a variable the leaf
keeps: narrow it, or take it out. Your `~/.claude/settings.json` or
`.claude/settings.local.json` being there but not valid settings, or with a read deny in it that
can't be carried over, a `sandbox.filesystem` or `sandbox.credentials` key the driver does not
know, or an `allowRead` that overlaps one of its denies: repair it. One of the two texts already
there as a link to a file the leaf must not write: remove the link. And a `.git` file that
doesn't say where the git directory is, or a git directory that holds the instance. Two more
changes: a Claude login kept only in `~/.claude/settings.json` has to move to the environment,
and what `make setup` wrote to `.claude/settings.local.json` no longer applies to this leaf, so
it may ask before it reads a sibling directory.
`[leaves.publisher] sandbox = false` keeps the old behaviour. A publisher of another family
runs as before, and every publish now says that it is not confined.

**A relative `[gates] runner` is always the instance's file (issue #1293).** It is now looked
up from the instance root in every gate path, and the first word of any runner has to name an
executable. Three kinds of runner that worked are a configuration error now, and their rows fail
([05](05-check.md#the-gates-run-automatically)):

- **A script of the target repo** that only `host_ci` rows used, such as `runner = "./gradlew"`.
  Give the row its own command: `cmd = "./gradlew check"`.
- **A path the shell has to expand**, with a variable or a wildcard in it: `/opt/$ARCH/x.sh`.
  Write the path out, or give the row its own `cmd`.
- **A runner that starts with the shell's `.` command**, such as
  `. ./engine/env.sh && cargo xtask`. The row says `delegated runner '.' not found on PATH`;
  there is nothing to install. Put the line into an executable script of the instance and name
  that as the runner, or give the row its own `cmd`.

**Merge mode refuses fork PRs (issue #806).** An operator who used
`wave_mode = "merge"` to merge fork PRs into an upstream they hold merge rights on
is now refused, and merges those PRs by hand.

**Every brief needs a `Prior-art check` (issue #575).** Plan now settles prior art and
Check no longer searches for it. A brief written before the upgrade that lacks the field
gets one `T5` row in §6 at its next Check: look the paths up yourself and tick it, or
add the field at a re-plan. If you allowed `github.com` and `api.github.com` only for
the reviewer's search, take them out of `allowedDomains`. Put your search commands in
`docs/INTEGRATION.md` §5.

## Carrying a local change to a template-owned file

Sometimes an instance cannot wait: a gate script the template ships has a hole,
a prompt needs a line, a driver fix is open upstream but not released. The
practice Wyrd settled on, written into its INTEGRATION §2:

- **File it upstream first**, as an issue on the template repo, and fix it there
  if you can. An edit that only exists in your instance is a merge conflict
  waiting for the next update and a fix the other instances never get.
- **Mark every local divergence** where it lives with a comment that names the
  upstream issue in full: `INSTANCE DELTA — eduralph/pdca-harness#434`, on the
  marker line or within the two lines after it. The marker is what makes the
  divergence findable at the next update, and what lets the three-way merge show
  you a conflict you expected rather than one you forgot.
- **Check at every update whether a delta can go.** Wyrd runs a doctor row
  (`delta retirement`, level `WARN`) whose command scans the engine, scripts, role
  prompts and `pdca.toml` for the markers, asks `gh` for each named issue's
  state, and names the sites whose issue is now closed. The fix having landed
  upstream does not mean the local code is safe to drop unread; it means a human
  reads both and removes the delta deliberately.
- **Audit every off-default key at an upgrade**, not only the delta you came to
  change. Wyrd's record shows why: a `verifies_base = false` set on the wrong row
  in one upgrade cost a wave's diff-coverage figure for weeks
  ([06](06-act.md#the-779-findings-one-review-later)).

Wyrd's INTEGRATION §2 is also a record of the other direction: a list of local
changes retired at the `v0.59.0` upgrade because upstream shipped the same
(integration branches per batch, stacked PRs that land on the target, the
confirm-once gate run), each named with the issue that retired it. That list is
the instance's upgrade log, and a good shape to copy.

## The documents a render ships

Beside `pdca.toml` and `INTEGRATION.md`, the render puts six documents in your
tree. Which agent reads which:

| File | Who reads it | What it says |
|---|---|---|
| `docs/INTEGRATION.md` | Every leaf, and you | Your repo's answers to the 11 integration questions ([01](01-render-and-integrate.md#1b-concretize-fill-docsintegrationmd)). Yours. |
| `docs/principles.md` | The planner, at Plan | Solution-design discipline for briefs: minimalism is scoped to behavioural fixes; a cost used to reject an alternative must be checkable; a brief states the **invariant**, not a mechanism, quantified over the defect category (the self-test: could a one-module guard satisfy it?); invariants come from citable sources. Sections 5 and 6, the invariant catalogue and the category mapping, are project-provided, and section 8 says what evidence promotes a principle to a gate. Template-owned; add your catalogue in the marked sections. |
| `docs/fork-discipline.md` | Planner, builder, reviewer, publisher under `contribution_model = fork` | The generic fork contract: remote layout, branch from `upstream/<base>`, draft-only and STOP, targeting across maintenance lines, validation against the clean upstream, prior art by affected path. Under `own-repo` the file says so at the top and the agents do not cite it ([09](09-configuration-reference.md#publisher-and-the-contribution-model)). Template-owned; your answers go in INTEGRATION. |
| `CLAUDE.md` | Claude leaves, as project guidance | The four beats and six leaves, the builder's scope (read `brief.md` only; patch, test, notes; never ready or merge), sign-off as the human's, Act as cross-cycle. |
| `AGENTS.md` | Codex leaves, as shared project context | STOP discipline for every leaf, the boundary (write only your role's artifacts into the bundle; ground citations on `$PDCA_TARGET`), and that `agents/<name>.md` is the canonical role. Rendered only when a Codex family is configured. |
| `CONTRIBUTING.md` | Human contributors to the instance | The license, the DCO sign-off, and that the gates must be green before contributing. |

## The templates folder

`templates/` holds the artifact templates the leaves and the driver fill:

| Template | Filled by | Becomes |
|---|---|---|
| `brief.md.tpl` | the planner | `brief.md`; the `- **Label:** value` lines are what the driver parses ([03](03-plan.md#why-each-field-is-there)). |
| `plan-pointer.md.tpl` | the planner | A thin brief that points at a host planning artifact (an ADR, a proposal). |
| `design-proposal.md.tpl` | the planner | The brief form for a change that needs design buy-in (Wyrd's `Kind` and `Goal` labels come from it). |
| `split-proposal.md.tpl` | the splitter | `split-proposal.md`, one full draft brief per child between HTML-comment delimiters. |
| `SUMMARY.md.tpl` | the driver | The ten-section `SUMMARY.md` the human signs. |
| `MANUAL-VERIFICATION.md.tpl` | the driver, for a `manual-verification` close | The stub the human fills after `pdca try`. |
| `commit-msg.txt.tpl`, `pr-description.md.tpl` | the publisher | The commit message and PR body the T4 contribution check lints. |
| `tracker-comment.md.tpl` | the publisher | The comment posted to the tracker issue. |

They are template-owned, so an edit is a delta to mark. The safe way to add a
field is to **append** it: the driver parses only the labels it knows, the
planner and reviewers read everything, and an appended line merges cleanly at
the next update. Wyrd's brief template adds `Verification posture`,
`Production reach` and `Track` this way. Removing or renaming a shipped label is
different: the driver, a gate or a check may read it, so treat that as a change
to propose upstream.

← [09 Configuration reference](09-configuration-reference.md) · [Index](README.md) · next: [11 Troubleshooting →](11-troubleshooting.md)
