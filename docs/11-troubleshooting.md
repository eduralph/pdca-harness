# Troubleshooting — by symptom

← [10 Upgrading an instance](10-upgrading-an-instance.md) · [Index](README.md)

The walkthrough explains each failure where it belongs; this page collects them
by what you see. The quoted text is what the driver prints. Every command's
exit codes are in the [command reference](08-command-reference.md).

## Nothing runs

**`no pdca.toml found … — run inside a rendered project`, exit 2.** Every
command loads `pdca.toml` from the current directory. Change into the rendered
project, not the target checkout.

**`pdca: invalid pdca.toml — …`, exit 2.** The file does not parse or a value is
wrong. The usual causes, in order of frequency:

- conflict markers (`<<<<<<<`) left by a `copier update`
  ([10](10-upgrading-an-instance.md#what-copier-update-does));
- a table declared twice, most often a second `[leaves.sandbox]` header
  ("Cannot declare ('leaves','sandbox') twice");
- a bare `[driver]` key written below `[driver.sizing]` or
  `[driver.size_signal]`, which TOML files under the sub-table. The symptom is
  subtler: no error, the key is simply ignored ([09](09-configuration-reference.md));
- a quoted boolean: `dependency_halt = "true"` or `network_access = "true"` is a
  string and stays off.

**`config: … — merge mode will refuse every PR until …`.** `[driver].expected_checks`
is malformed. It takes a list of check names or one bare name; merge mode fails
closed on anything else.

**`pdca flow: no working systemd-inhibit/caffeinate …`.** The flow could not hold
a suspend inhibitor. Pass `--no-inhibit` or set `PDCA_NO_INHIBIT=1`; the run is
otherwise unaffected.

**`copier update` fails on the first run after rendering.** `_src_path` in
`.copier-answers.yml` is a relative path; Copier resolves it from the project
directory. Hand-edit it to the template URL or an absolute path
([01](01-render-and-integrate.md#1a-render-the-template)).

## A bundle stops where you did not expect

**`PolicyHold` with an unregistered token, before Do.** The brief's
`External dependencies` names a token that matches no `[[doctor.checks]]` row,
or the row's command exits non-zero on this machine. Register the row (its
`cmd` must detect the tool, its `hint` must say how to install it), or annotate
the token `(no-check: <why>)` for a dependency nothing can detect. The guard is
re-evaluated every beat, so no re-plan is needed
([03](03-plan.md#the-two-guards)). `signoff: <bundle> is held at <state>` after
an iterate is the same guard firing on the way back to Do.

**A bundle reads `HELD`**, and `pdca run`, `flow`, `publish` or any other command says
**`<bundle> is held — gate rows ran on it, and the driver died before it could check
what that left, or did not undo all of it or remove its record afterwards: …`**. Where
a Do was not finished it says `a builder ran on it`, or `a sizer ran on it`.
The files the line names read otherwise than before that ran. The driver was killed
meanwhile (out of memory, a closed terminal, a reboot), or an earlier line, a
`Do refused` say, named something that could not be put back, or a Check or sign-off
file that the builder had written and Do left where it was. A row, the builder or the
sizer made the change, or you did since then: a box ticked in `SUMMARY.md` or a revised
`brief.md` counts too. None of those files is evidence, and nothing was run. If the line says
instead that the driver `found nothing wrong in what that left, but could not remove its
record. Since then, …`, only what it names changed, and after that beat.

1. Make sure that the row, builder or sizer the killed driver had started has ended
   (`ps -ef`), as it can still write to the bundle.
2. Look at each file the line names. Put it right (take out what appeared, restore what
   changed or went), or delete the record the line names
   (`<bundle root>/.unfinished-beats/<bundle>-….json`) to accept the bundle as it stands.
   If all that changed is your own edit, delete the record: putting the file back would
   undo the edit. If the line says that a file changed with a directory above it
   (`changed with "tests", which is a link to "…" now`), put that directory back, even if the
   file reads as before. Do the same for a test path that `is no directory now`. If the line
   says that what changed cannot be told, first make the bundle and the record readable again.
3. Re-run.

**`<bundle> is held — something wrote to it after the driver last compared it`.** A gate row, a
builder or a session left a process running, or outlived a killed driver, and that wrote one
of the files that decide the bundle's state; or you did: an edited `patch.diff`, an outcome typed
into §9, or a `git pull` that brought another host's version. Make sure that nothing of that kind
is still running. Then put the named file right, or delete the `.seal` file the line names, which
accepts the bundle as it stands, and re-run
([05](05-check.md#evidence-written-after-the-last-comparison)).

Moving a held bundle away by hand, to `completed/` too, releases it as deleting the record
does, so look at its files first. The record stays behind: a bundle you then make by
hand at the old path is held while it differs from that record, until you delete it
([05](05-check.md#an-unfinished-gate-run-holds-the-bundle); for a Do,
[04](04-do.md#where-the-builder-writes-and-what-holds-do-back-issue-976)).

Until you have released it, `pdca flow` drives nothing if you name that bundle among others,
the bundles that depend on it wait, and in merge or none mode **`… may be a branch that a held
bundle produced`** stops the publish of the others
([05](05-check.md#what-commands-do-with-a-held-bundle)). Go by what that line says after
**`Release <bundle> (…)`**, with `<bundle>` as a path under the bundle root: the held one can
be archived (`completed/issue_7`), and `pdca run` and `pdca publish` do not find it there.

**`<bundle> — the push is done, and "publish.json" is the driver's own record of it`** (or
`the withdrawal of the PR`, `the revert PR`, and `"revert.json"`). The command did what you
asked on the host. It exits 1 because the bundle was held by the time it wrote that down, or
because a leftover record could not be removed. Do not run it again for that, and do not
delete the file it names, even if a later line lists it among what changed. Look at the other
files the line names, then delete the record it names.

**`<bundle> — the push is done, but the driver's own record of it could not be written to
"…/publish.json" (…)`** (or `the withdrawal of the PR`, `the revert PR`, and `revert.json`).
This too was done on the host, but the bundle does not say so: after a push, `pdca status` names
no PR for it, and `pdca revert` has nothing to go by. The line gives the cause in brackets, such
as a directory in the place of that file, or a bundle that is gone. Put that right. If the line
says `once "…" is gone`, look at the files it names and delete that record. Then save the JSON at
the end of the line under the path it names. Do not run the command again for that.

**`flow: <bundle> reads HELD at the end of this run (held by the record "…"), so the run
fails`.** Something changed the bundle after the run had last read it, for example a gate row that
outlived a killed driver and wrote while the Act step ran. What the run did for the bundle
before that stands: a PR it opened is on the host. Release the bundle as above, then run the same
command again.

**`publish: commit-msg.txt / pr-description.md of <bundle> changed while the T4 gate ran, so it
may have passed another text`.** The check runs once more on what stands there then. If the line
ends in `check them and retry`, that changed too, and nothing was pushed: make sure that no
process still writes to the bundle, read both files, and publish again. A contribution
check that rewrites a text on every run has to be changed so that it leaves one alone that is
in order.

**`… left the record "…", which could not be removed`** (or `could not be rewritten`), with
**`Delete that file by hand`**. Nothing was seen to be wrong in the bundle. But the driver
could not lock the record or write in `<bundle root>/.unfinished-beats/`, and whatever it
wrote to the bundle next would later read as a change a row, builder or sizer made, so it
stopped. `an unfinished Do left the record` (or gate run, or sizer pass) means that its driver
was killed before it could check what that left. `a Do that was judged, with nothing found
wrong, left the record` means that the driver did check, and only the record could not be
removed: what that Do copied into the bundle is not at fault, so leave it there. A command for
several bundles (`pdca flow` with `--from-csv` or `--from-briefs`) names each such record, and
has removed none of the others. Delete every file the line names, make that directory and the
files in it writable for the user the driver runs as, and re-run.

If the line says **`another command is settling it`**, or a refused gate run says **`another
command is just comparing the bundle with it`**, nothing is wrong: let that command finish,
then re-run.

**`cannot accept — §6 NEEDS-HUMAN still open (C6)`.** Tick every `- [ ]` in
the §6 the driver assembled, which is the **last** `## 6. NEEDS-HUMAN` heading in
`SUMMARY.md`. A §6 block a reviewer quoted sits in §5 and does not count. A
gating row that failed also lands in §6, so a red gate blocks accept until you
override it consciously or choose `--iterate-*` or `--discontinue`
([05](05-check.md#the-c6-accept-guard)).

If the refusal goes on with **`<bundle> — an unfinished gate run left the record "…"`**,
do not tick yet: a gate run on this bundle was killed, and the record it left takes your
tick for a change a row made, so the bundle would read `HELD`. Make sure that the row the
killed driver had started has ended (`ps -ef`), delete the file the line names, and only
then edit `SUMMARY.md`. `pdca run` and `pdca flow` print the same line where they list
open §6 rows.

**`flow: <bundle> — auto-iterate budget spent`, or a `size backstop` item in §6.**
Auto-iterate hit `[driver].max_auto_iters`, or the patch crossed a
`[driver.size_signal]` threshold. Either way the bundle waits for you; the second
case recommends `iterate-plan`, since rebuilding an oversized slice produces
implementation-shaped findings every round
([07](07-crosscutting.md#auto-iterate-the-driver-deciding-for-itself)).

**`revalidate refuses <bundle>: not COMPLETE`** or
**`split: <bundle> is <state> — refusing to split a frozen bundle`.** Both act
only on the state they name. `--accept` on a bundle two splits deep is refused
too, unless `--force`.

**`pdca act log` exits 1.** No frozen (`COMPLETE`) cycle exists yet, or none
since the last review; `--all` widens the scope.

## A batch run stops, holds, or exits 3

**`unschedulable: …`** (`pdca waves`, exit 1) or **`pdca flow` exit 2 before any
build.** The dependency graph cannot be scheduled: a cycle, a `Depends on` that
is neither in the batch nor `COMPLETE`, or a `Merges with` group under
`wave_mode = "merge"`. The message names the bundle and the edge
([03](03-plan.md#ordering-and-routing-the-batch)). Under `wave_mode = "none"`
only an edge that can never land on the dependent's base is refused this way:
the prerequisite's brief targets another repo or branch or declares `Onto
branch`, a `Depends on (merged)` prerequisite names no usable target, a
prerequisite with a `patch.diff` has a `brief.md` that cannot be read, or the
dependent declares `Onto branch` itself while the prerequisite has work to land
on its base (not a finished close/no-fix, nor a plain `Depends on` or `Stacks
on` prerequisite with no usable target, which has nothing to land). The
message names the bundle, the edge and why. Give the prerequisite's brief the
dependent's `Repo + branch target`, or drop the edge once that work is on the
dependent's base. That mode does not resolve an edge to a bundle outside the
batch here: one that is not `COMPLETE`, or does not exist, is "not ready" at
its wave (exit 1). A named id the run skips (already finished, or with no
brief) is not read. A `--from-csv` sweep and split adoption hold a bundle with
an edge that can never land instead (`flow: <bundle> held this run`) and drive
the rest ([07](07-crosscutting.md#waves-in-execution)).

**`flow: <bundle> is <reason> — refusing to drive it`** or
**`refusing to start a second driver over …`.** A live `pdca flow` already holds
that bundle's claim (`process/.drive-claims/`). One driver per bundle; wait for
that run to end, or pin lanes with `PDCA_LANE` for runs that share a workspace
([07](07-crosscutting.md#lanes)).

**`flow: <bundle> held — prerequisite(s) … not merged`.** A plain `Depends on`
names a bundle this run is not driving, and its PR has not merged into the
dependent's base. Name the prerequisite in the same `pdca flow <ids>` so the run
carries it onto its line, or wait for the merge and re-run
([07](07-crosscutting.md#waves-in-execution)). In merge mode there is no line, so
naming it does not help. The hold line gives the way out that fits that PR, and
it holds for a `Depends on (merged)` edge or a named prerequisite too. When it
says `not known to be merged`, another live `pdca flow` holds that prerequisite's
claim, so this run did not read it: let that run finish (or stop it), then re-run.

**`flow: <bundle> held — prerequisite <id> …; not built on a base missing it`**
under `wave_mode = "none"`, and a run that **exits 3**. That mode builds a
dependent only once its prerequisite's PR has merged into the dependent's own
target base and that base, as fetched, has the merge; until then the dependent
stays `PLANNED`, and a bundle of the same run that depends on it is held the
same way. The line names what it waits for and the step: most often, merge the
PR it names, then re-run. For a closed PR it says to reopen and merge it, or to
land the work on the base and drop the edge
([07](07-crosscutting.md#waves-in-execution)).

**`flow: <bundle> not built — prerequisite <id> …; this is not a hold`** under
`wave_mode = "none"`, and a run that **exits 1**. Whether the prerequisite's
work is on the base could not be judged. For example: it has no PR on record
for that base (publish it first with `pdca publish <id>`; or, if its work merged
through a PR its record does not name, put that PR's URL in its `publish.json`
as `pr_url`, with `base`, and delete any `patch_digest` or
`merge_eligible_patch` it has: a digest of another patch fails the check
whatever the URL), its PR state or merge commit could not be read, its
`patch.diff` cannot be read, or the base could not be checked (its fetch failed,
or it does not resolve). The line names what was read and the step. Each
prerequisite gets its own line, and one such line beside a hold still fails the
dependent.

**`flow: <bundle> held — it `Conflicts with` …`**, **`held out of this run's
integration line`**, and a run that **exits 3** with every bundle `COMPLETE`.
A fold left a bundle off the line: its publish pushed no branch, or its branch
conflicts with a same-wave bundle that merged before it. The run names the pair
and the files, and the step: declare `Conflicts with: <the other id>` in the held
bundle's brief and rebuild it on a base that holds the other one, once that PR
has merged. Exit 3 is the signal that a hold happened with nothing else wrong.

**`flow: <bundle> held — its accepted patch is on no PR against its target`**,
and a run that **exits 3** with every bundle `COMPLETE`, or a re-run of the same
`pdca flow <ids>` that exits 3 again. The bundle was accepted, but no PR holds
the patch you accepted: its branch was pushed and `gh pr create` failed, it was
not pushed at all (its texts failed T4, or publish refused it), or its
`publish.json` names no PR, was
written for an earlier attempt's patch, or names another repo or base than its
brief targets now. The line gives the cause and the step. Most often that is to
publish the bundle with `pdca publish <id>`, then re-run.

`gh pr create` opens no second PR from a branch into the same base. So while a
PR for the bundle's branch is open (one you opened by hand, or an earlier
attempt's PR still in review), `pdca publish <id>` pushes the accepted patch to
that branch and then fails, every time. That open PR then holds the patch: put
its URL in the bundle's `publish.json` as `pr_url`, then re-run (or close that
PR and publish again, for a new one). The line says this whenever the record
names no PR, or an earlier attempt's PR. Under `"none"`, `pdca publish <id>`
puts that PR's URL in the record itself, and does not fail, when that PR is the
only open PR from the branch's owner into the bundle's base.

Under `"none"` a bundle is held this way too when its `publish.json` names a PR
that `"stack"` chained onto its `Stacks on` parent's branch: none mode chains
nothing, so that PR is not on the bundle's target. The line warns that while
that PR is open, `pdca publish <id>` moves its branch (it force-pushes the
bundle's branch, cut from the base) and opens a second PR into the base. Close
that PR first, or retarget it to the base, which publish then records instead
of opening a second one. `pdca publish <id>` prints the same warning, and goes
on: it asks no host, so it cannot tell whether that PR is still open.

When publish would refuse the bundle as it stands, the line says what to do
first. A `Stacks on` parent archived in `completed/`: the bundle is judged
against the branch that parent published, but publish chains a PR only onto an
active parent's branch, so move the parent back out of `completed/` (or drop
that `Stacks on`). Merge mode opens no PR against another bundle's branch: for a
`Stacks on` bundle, set `[driver].wave_mode = "stack"` or drop the `Stacks on`;
for a target base another bundle published, point the target at the shared
base, or use stack mode. None mode refuses, before anything else, a brief with
an edge that can never land on its base (see `pdca flow` exit 2 above; an edge
an iterate-plan added after the run started, or a bundle published by hand), an
`Onto branch` brief's too: give the prerequisite the brief's `Repo + branch
target`, or drop the edge once that work is on the base, then rebuild the
bundle (`pdca signoff <id> --iterate-do`). An edge whose prerequisite could
land is not refused there: publish asks no host, so it does not wait for that
merge.
None mode also refuses a target base that is a branch another bundle's
`publish.json` records, whatever repository either names: point the target at
the shared base, or declare `Depends on` that bundle and use stack mode. An
`Onto branch` bundle needs an open PR on that
branch: open it first, or drop the `Onto branch`. A bundle that `Stacks on` a
parent with no branch on record cannot be published until that branch is known:
publish the parent (or restore its `publish.json`), or drop that `Stacks on`,
then re-run. A `patch.diff` that cannot be read is held too: restore that file,
then re-run.

Do not delete the bundle: it holds the accepted work. A re-run that names the
bundle checks it again, as does `pdca flow <split parent>` for its COMPLETE
children; a `--from-csv` sweep does not, since it skips COMPLETE bundles
([07](07-crosscutting.md#waves-in-execution)). A `flow: note` saying a record
has no patch digest is not a hold: the record predates digests and is trusted.

**`flow: wave k did not integrate … STOPPING`.** The integration line could not
be advanced: a carried PR branch was rewritten (force-pushed, re-published, or
"Update with rebase"), the base would undo work a bundle put on the line, or the
line on origin holds a commit the run cannot account for. The message says which
and what to do; the common fix is to restore the branch or delete the stale
`pdca-integration/<base>-r<key>` on origin, then re-issue the same command.

**`flow: wave k integration re-gate FAILED — …; STOPPING`**, or
**`… UNVERIFIABLE — …; STOPPING`**, and **`flow: <bundle> … is not carried onto
<line>: the re-gate of <line> carrying it is red`** (or `reached no verdict`).
With `[driver].regate_between_waves`, a repo-scoped gate did not pass on the
integration line, so nothing more is built on it. The line names each gate with
its evidence line, the commit tested, and `output kept in <directory>`: open
`<id>.log` there (under `process/regate-logs/`). The run removes the worktree,
but the commit is on the named line on origin, so you can check it out and run
the gate again. An earlier directory for the same commit holds an earlier
re-gate of it. If the line says `no output kept`, there is no log to open, and
the line is the only evidence: copy it. It gives the reason, usually an unwritable
`process/`, or that no gate ran a command. `no log of gate <id>` and `gate <id>
failed without running a command` mean that this gate alone has no file; the
second is a `subcmd` with no usable `[gates].runner`. `a configuration error of
[gates] runner` means that this is all that failed: the fixes were not judged, so
fix the runner and re-issue the same command. `a combination is
red` means that two or more fixes are on the line; otherwise look at the one fix
and at the base first ([07](07-crosscutting.md#waves-in-execution)).

**`merge: <bundle> … was NOT merged — … STOP`** (merge mode). The driver read a
red, pending or empty check rollup, the branch update failed, or the PR's base
was not the bundle's target base. The PR is returned to draft; fix CI or the
base and re-run. Raise `[driver].merge_wait_secs` if your checks are slow to
register. The same refusal of a prerequisite merged before wave 0 says who is
held instead of `STOP`, and the rest of the run goes on.

## A gate or review did not say pass or fail

**A row reads `unverifiable`.** The oracle did not answer: the command exceeded
its wall clock (`timeout_secs` or `[gates].default_timeout_secs`), a tool it
needs is missing, or the test target ran zero tests. Read
`gate-logs/<id>.log` in the bundle, then `pdca doctor`. A per-fix verifier that
cannot compile the test on the red leg reports it this way on purpose: a test
that calls a symbol the fix adds does not prove a red
([03](03-plan.md#what-a-real-brief-looks-like)).

**`runner '…' not found on PATH`.** `[gates].runner` names a command that is not on
the `PATH` the driver runs under. Install it or fix that `PATH`; `make install`
puts the console script on it. For a script of the instance, write its path with a
`/`: `./engine/x.sh`. If the name is `.`, the runner starts with the shell's command
for reading a file (`. ./engine/env.sh && cargo xtask`), which cannot be a runner:
put that line into a script and name the script.

**`[gates] runner '…' starts with a comment`** (or `a variable assignment`).
Nothing was run. The first word has to name the program. For `CI=1
./engine/x.sh`, put that line into a script and name the script.

**`[gates] runner '…' is not found: <path>`** (or `not a file`, `not executable`).
Nothing was run. A relative runner is looked up from the instance root, whatever
directory the row runs in. `~`, variables and wildcards are not expanded in the
first word.
Put the script at the path the line names, `chmod +x` it, or fix `runner` in
`pdca.toml`. If the script belongs to the target repo, as `./gradlew` does, give
the `host_ci` row `cmd = "./gradlew check"` instead of a `subcmd`
([05](05-check.md#the-gates-run-automatically)).

**A row reads `deferred`.** Normal for the contribution check at Check: the
commit message and PR body do not exist yet. Publish runs it for real
([05](05-check.md#the-gates-run-automatically)).

**A row reads `pass` with `flaky = true`, and §6 has an item for it.** The
gating row failed once and passed on the confirm run. Look at both runs in the
log before accepting; turn the re-run off per row with `confirm_fail = false` for
model-backed rows ([05](05-check.md#gates--the-deterministic-oracles)).

**The reviewer says it "could not independently rerun" the test, with
`Operation not permitted` on a loopback bind.** The leaf sandbox refuses
`bind()` on 127.0.0.1 unless `allowLocalBinding` is seeded; the shipped
`.claude/settings.json` sets it, so check it was not removed. If a **gate** fails
the same way, you launched `pdca` from a sandboxed shell: gates inherit your
shell's sandbox, not the leaf's ([05](05-check.md#runtime-tests-that-bind-a-loopback-socket)).

**A Docker-backed gate skips inside the reviewer on a Docker-capable host.** The
leaf sandbox denies the Docker socket. Name the command in
`[leaves.sandbox] unsandboxed_commands` (Claude) or set `network_access = true`
(Codex) ([05](05-check.md#docker-backed-conformance-gates-opt-in)).

**A claude Check leaf fails to start.** Every claude reviewer and advisory
loads project settings only, the policy the harness seeds, exemption or not
([05](05-check.md#the-leaf-sandbox)). Authentication kept in your user
settings (`apiKeyHelper`, `env.ANTHROPIC_API_KEY`) is not seen. Move it into
the environment. The error is in the bundle's `*.error.log`.

**A claude or codex leaf failed and you want the cause.** Open its `*.error.log`
in the bundle. Each attempt holds the end of the CLI's stderr and, under
`----- leaf stream report -----`, the last failure the CLI reported on its event
stream, cut at 500 characters. For codex that is its `turn.failed` event, or its
last `error` event when there was none. Codex passes on the provider's message
but can drop its error code. The text is not redacted: read it before you share it.

**§6 says a claude (or no-family) Check leaf did not run, and its error log
says "not spawned".** The harness did not start it. The log names why: a word
of its `argv` outside the shapes the harness can confine, with its position
(a relative path to `claude` or `cli.js` is one), an option missing its
value, `CLAUDE_CODE_RESTRICTED` or any `NODE_OPTIONS` in the flow's
environment, a `model` or `effort` that starts with `-`, or a sandbox policy
that could not be written. Fix that, then re-run
([05](05-check.md#the-leaf-sandbox)).

**§6 says a codex Check leaf did not run, and its error log says "not
spawned".** The harness could not put its policy on the leaf, or `codex
sandbox` did not show that codex keeps to it. The log says which, and `pdca
doctor` shows the same before a run
([05](05-check.md#the-codex-leafs-own-policy)):

- a word of its `argv` with its position
  (`--dangerously-bypass-approvals-and-sandbox`,
  `--sandbox danger-full-access`, `--profile`, a `-c` on the sandbox, on
  approvals or on the login shell): take it out
- `does not put the leaf's policy in force`: codex ran and ignored the policy.
  Update it, or look for a managed configuration that overrides it
- `could not run a command under the leaf's policy`: read what codex said, which
  the log quotes. If it is about a configuration key, such as
  `default_permissions`, codex is too old for the policy: update it. If it is
  about a namespace, its sandbox cannot start on this host (see the AppArmor
  entry below). If it is about a path (`Can't bind mount`, `Can't create file`,
  `Symbolic link loop`), codex cannot deny one of the credential locations: look
  for one that is a symlink to itself; and if your home is itself `/tmp` or
  `$TMPDIR`, create `~/.aws` and `~/.codex`, or give the flow another home
- `codex itself is installed in …`: codex lies in a location the policy
  denies. Install it elsewhere, with npm for example
- `leaves GH_TOKEN set`: take the variable out of `shell_environment_policy`
  in your codex config, or out of the file your shell reads at every start
- a variable whose name starts with `CODEX_EXEC_SERVER_` (such as
  `CODEX_EXEC_SERVER_URL` or `CODEX_EXEC_SERVER_NOISE_REGISTRY_URL`), or an
  `environments.toml`: the leaf's commands could run elsewhere. Unset the
  variable, or move the file, for the flow

**A codex reviewer's command is refused because it asked to leave the
sandbox.** That is by design: a confined codex leaf is granted no escalation.
For Docker or `api.github.com` set `[leaves.sandbox] network_access = true`
([05](05-check.md#the-codex-leaf-reaches-docker-a-different-way)).

**§6 says a gemini, generic or custom-family Check leaf did not run, and its
error log says "the harness cannot confine a leaf of family".** It would have
re-run the bundle's code with your credentials in reach, and nothing records
that you accept that. Run it as a claude or codex leaf, or set
`[leaves.sandbox] posture_reason`, then re-run
([05](05-check.md#a-leaf-the-harness-does-not-confine)). A log that says the
harness "could not record" in a `check-unconfined-*.json`, or "could not
remove" one, gives the cause, usually a permission. Fix that, remove the file,
then re-run.

**§6 says a Check leaf "ran unconfined".** The harness could not confine it,
and your `posture_reason`, which the row quotes, accepted that. Check that the
reason holds for this patch, then tick the row. It comes back in every Check
until that leaf is a claude or codex one
([05](05-check.md#a-leaf-the-harness-does-not-confine)). "May have run
unconfined" means that Check recorded that it was about to start the leaf, and
nothing says whether it did. "Its confinement is not known" means that the
leaf's record could not be read. Read both as a leaf that ran unconfined.

**A Check leaf runs Claude Code but is not confined.** Under `generic`,
`other` or a family name of your own, the harness detects only the shapes
docs 05 lists. An unlisted wrapper around Claude Code is not one, so without a
`posture_reason` the leaf is refused, and with one it runs unconfined. A
stderr warning says so when its `argv` names Claude Code. Set
`family = "claude"` on it, or drop its `family`
([05](05-check.md#the-leaf-sandbox)).

**Every claude Check review comes back as a sandbox placeholder.** The
sandbox cannot start. On Ubuntu 24.04 and later AppArmor denies the stock
`/usr/bin/bwrap` the user namespace it needs: put a copy of `bwrap` with an
AppArmor profile that grants `userns` first on the flow's `PATH`, prepending
rather than replacing it. On native Windows it cannot start at all (Claude
Code's sandbox supports macOS, Linux and WSL2 only): run the flow under WSL2
([05](05-check.md#the-leaf-sandbox)).

**`leaves: memory bound … is configured but this host cannot enforce it`.** No
usable `systemd-run --user --scope` (no systemd, a container, macOS). The leaves
run unbounded; the note is the only effect.

**An advisory review came back empty or as a placeholder.** The leaf did not
deliver (a missing CLI, a sandbox that could not start). §6 shows it only while
it lasts: the next Check runs the leaf again.

## The run died or the machine ran out of something

**The driver vanished mid-Check with nothing in any log.** `systemd-oomd` killed
the whole terminal cgroup for memory pressure, usually two reviewer leaves
building cold trees at once. Set `[driver].leaf_memory_max` so a leaf that
overruns dies alone and the run records it
([07](07-crosscutting.md#bounding-what-a-leaf-may-use)).

**A gating gate goes red with `Disk quota exceeded` or `No space left`.** Lane
worktrees have accumulated build state. `pdca sweep` reclaims it;
`[driver].sweep_worktrees` controls the automatic sweep; `[doctor].min_free_gb`
makes the doctor warn before it happens
([07](07-crosscutting.md#housekeeping-sweep--cleanup)).

If the path in the error is under `/tmp` or your `TMPDIR`, the cause is the temp
filesystem, not the worktrees. It shows up as `[Errno 28]` from pip unpacking a
package, a docs render that fails, `mktemp -d failed` in a gate, or an advisory leaf
that can't write its sandbox policy, often several at once. It is often out of inodes
with bytes to spare, so look at both: `df -h "${TMPDIR:-/tmp}"` and
`df -i "${TMPDIR:-/tmp}"`. [07](07-crosscutting.md#temporary-files) says how to move or
trim it.

**A leaked test process is still running after the gate finished.** The driver
sweeps each gate's process group on exit and prints one note naming the
command. If something survives, it was started outside that group; kill it and
report it.

**A bundle's Check artifacts were overwritten by older ones.** Someone ran
`git stash` (or switched branches) in the harness checkout under a live flow.
Bundles are untracked files while in flight; a stash sweeps them up. Do
harness-repo maintenance in a separate worktree
([04](04-do.md#the-harness-checkout-is-not-isolated--dont-do-git-maintenance-under-a-live-flow-issue-130)).

## Publishing

**`publish: checkout not found: <repo> — …`.** The target repo's checkout is not
at the sibling default `../<repo-last-segment>`. Map it in
`[publisher.checkouts]` ([09](09-configuration-reference.md#publisher-and-the-contribution-model)).

**`leaves: the publisher leaf is not started: the harness cannot confine it: …`** A
claude publisher runs only under its sandbox policy, and something would keep the policy
from holding. The line says what: a word of its `argv`, a variable in the flow's
environment, a key, an `Edit(<path>)` rule or a `Read(!<path>)` exception in the tracked
`.claude/settings.json` (move it to `.claude/settings.local.json`), a deny in your own
settings that covers the instance, takes the whole Read tool or names a variable the leaf
needs, a settings file of your own that your denies can't be read from, one in it that can't
be carried over, a key in it the driver does not know or an `allowRead` that overlaps a deny
(repair it), a name with a `[` or `*` in it or one that is not valid UTF-8 (rename it), one of
the two texts being a link (remove it), a git directory the driver can't find or deny, or a
sandbox that can't start on this host. Fix that and publish again, or write the two texts it
names yourself, or set
`[leaves.publisher] sandbox = false` ([03](03-plan.md#stop-discipline)). `pdca doctor` shows
most of these before a run.

**A claude publisher says it is not logged in.** It doesn't load your
`~/.claude/settings.json`, so an `apiKeyHelper`, a key or a cloud route set there is not
seen. Put it in the environment.

**`publish: refusing to publish into <checkout>: the driver cannot tell that its
git configuration and hooks are as they were before the publisher session.`**
Something changed them while a publisher session was open: the leaf, or you in
another terminal. The lines below name each file and, for configuration, the
key. Undo the change and publish again. If it is yours, delete the record the
message names instead ([03](03-plan.md#stop-discipline), 6). Look it over first:
after that, publish's own git runs what is there with your forge credential.

**`publish: refusing to publish into <checkout>: staged there, but not in its work
tree:`** The files listed are in the index only: deleted again after `git add`, or a
change to one that a sparse checkout leaves out. You may have staged them, or a
publisher session. Publish stashes your changes and restores them afterwards, so git
would write these out, and run one that is a hook. `git show :<file>` shows you one.
Commit those that are yours, take any other out with `git reset -- <file>`, and
publish again ([03](03-plan.md#stop-discipline), 6).

**Publish refused the push on a host-CI row or the contribution check.** A
`[gates].host_ci` command failed against the exact base to be pushed, or the PR
body lacks a `**User impact:**` opener, or the commit message or PR body lacks
the tracker id. Fix the drafted texts and publish again; `--no-issue` drops only
the tracker-id rule for a ticketless change. If the line says `configuration error
of [gates] runner`, neither the tree nor the texts were judged: fix the runner.

**`publish: no open PR with head <owner>:<branch> on <repo> — refusing`.**
Publish expected to update an existing PR (an `Onto branch` or a re-publish) and
found none; check the branch name and the fork owner.

**A `COMPLETE` bundle shows `[unpublished]` in `pdca status`.** Publish did not
run or did not complete (dry run, `--no-publish`, a refused push). Run
`pdca publish <id>`. If a later run's fold has replaced the integration line the
bundle was built on, publish refuses and pushes nothing; re-drive the bundle in
a new run ([07](07-crosscutting.md#waves-in-execution)).

**The stacked PR shows its prerequisite's commits.** Expected until the
prerequisite merges; afterwards press "Update branch" on the host and the diff
is the bundle's own change ([05](05-check.md#publishing-the-accepted-change)).

## Interactive leaves

**The planner or sign-off REPL opened with no prompt, and Remote Control
reported an error.** `--remote-control` sits last in the leaf's `argv`; the
driver appends the seed prompt after the argv and the flag swallowed it as a
session name. Move the flag anywhere but last
([01](01-render-and-integrate.md#the-leaves--one-command-per-model-step)).

**The leaf prompts you for permission file by file.** Run `make setup` once; it
grants the interactive leaves read of the sibling workspace. Folder trust is
separate and global: the first interactive flow asks once
([01](01-render-and-integrate.md#make-setup--grant-the-interactive-claude-leaves-workspace-read)).

**The session ended and the driver printed a FAIL from the exit check.** The
session did not leave its expected artifact well-formed. The report lists the
items; fix them and re-run the beat. `/handoff <id>` inside the session shows the
same check before you leave. A deliberate walk-away is recorded with
`handoff_guard.py --abandon "<why>"`.

**`pdca try` prints a configure-me hint.** `[manual_test].cmd` is empty or
`[driver].worktree` is off ([09](09-configuration-reference.md#manual_test)).

← [10 Upgrading an instance](10-upgrading-an-instance.md) · [Index](README.md)
