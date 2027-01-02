# Step 03 — Plan: author the brief

← [02 Rehearse offline](02-rehearse-offline.md) · [Index](README.md) · next: [04 Do →](04-do.md)

**Beat: Plan.** Human touch point #1. The output is one artifact — `brief.md` —
the contribution spec the rest of the cycle is measured against. A bundle with no
`brief.md` is `UNPLANNED`; once the brief exists it's `PLANNED` and ready for Do.

Two parts follow: [**how to use**](#how-to-use) it — the commands, and what a
good brief contains — then [**how it works**](#how-it-works) underneath: the
leaves involved, the guards around the beat's exit, and why the brief has the
shape it does.

## How to use

The Plan leaf is **interactive** — it opens Claude in your terminal so you and the
planner co-author the brief from a tracker issue. Wyrd configures it to fetch the
GitHub issue thread for you (`[tracker].notes_cmd` runs a one-line script around
`gh issue view` and writes `notes.json` into the bundle) and to read the target's
design corpus — its ADRs, proposals and specs under `../wyrd/docs/design/` — in
place rather than copied (INTEGRATION §2):

```bash
pdca flow 779             # opens the planner; you converge on a brief, then the
                          # driver continues unattended into Do + Check
```

**This command starts one full cycle, not just Plan.** There's no standalone
command that runs Plan alone and stops. `pdca flow` opens the planner's
interactive session, and the moment a brief exists, that same invocation falls
straight through into the unattended Do → Check band — there's no
`--plan-only` flag to stop it there. `pdca run <id>` doesn't help either: it
never advances an `UNPLANNED` bundle at all (there's nothing for the driver to
do without a brief), so it can't trigger Plan in isolation. The nearest thing
to isolating Plan is to author `brief.md` yourself, outside the harness, and
seed it with `pdca init-issue <id> --from-brief path/to/brief.md` — but that
bypasses the planner leaf entirely rather than running it.

Under the hood the interactive session itself is the `planner` leaf from
[step 01](01-render-and-integrate.md), writing `results/issue_779/brief.md`.

### Planning a specific id list in one session

Pass **several ids** to `pdca flow` to plan + drive exactly that set — e.g. bundles you
seeded from per-bundle triage notes, not a tracker CSV:

```bash
pdca flow 778 779
```

Any UNPLANNED id in the list is briefed in **one shared interactive session** before
the drive; already-briefed ids skip Plan. Ids the planner chooses to skip are left
alone. `--from-csv` seeds the Plan source; with **no ids**, `pdca flow --from-csv PATH`
plans a batch the planner picks from the export.

Each bundle's tracker thread can be fetched automatically: set `[tracker].notes_cmd`
in `pdca.toml` to your scrape tooling (a `{id}` shell template that writes
`issue_<id>/notes.json`; `$PDCA_BUNDLE` is the bundle dir). The harness runs it before
any Plan beat when `notes.json` is absent, so the planner has the comment thread
without you scraping by hand. It's best-effort — a failure just falls back to the
CSV / asking you. Wyrd's is `./engine/scripts/scrape-notes.sh {id}`.

### Composing several sources

A good brief often draws on more than the ticket — a linked design doc, an accepted
proposal, a spec section, a CSV row. Declare a list of `[[plan.source]]` providers in
`pdca.toml` and each contributes context into the bundle's `sources/` dir before Plan,
so the planner briefs from the **full** picture, not one scrape (issue #102). Built-in
types: `github` (`gh`), `gitlab` (`glab`), `csv`, `file` (a path/glob, `{id}`
interpolated), and `command` (the escape hatch — exactly `notes_cmd`, run with
`$PDCA_BUNDLE` / `$PDCA_SOURCES` set). Each is best-effort; the legacy `notes_cmd` still
runs alongside them — **unless** a source sets `role = "tracker"`, which makes that source
the tracker thread (it writes `notes.json` itself) and suppresses `notes_cmd` so the issue
is sourced once, not fetched and stored twice (issue #132). `notes_cmd` and a tracker-role
plan.source are mutually exclusive. For example, "the GitHub issue **and** its linked ADR":

```toml
[[plan.source]]
type = "github"
[[plan.source]]
type = "file"
path = "docs/adr/*{id}*.md"
```

Wyrd deliberately does *not* wire its design corpus this way: INTEGRATION §2
calls the ADRs, proposals and specs "reference foundation, not bundle
artifacts" — the planner reads them live from the `../wyrd` checkout, so nothing
is duplicated into `results/`.

### Placing each change in the target's architecture

A `[[plan.source]]` is per issue. To hand the planner the target's architecture
documents as a **standing** reference, name them once, as paths inside the target
checkout (issue #1227):

```toml
[plan]                       # above any [[plan.source]]
architecture = ["docs/design/architecture/05-building-block-view.md"]
```

Unset, which is the default, nothing changes. Set, every Plan session and the splitter
are told to read the documents, and each brief carries one more field:

```markdown
- **Architecture:**
  - **Layers:** the layer or component each touched module belongs to
  - **Adds:** `none`, or each new module and each new dependency across layers
  - **Migration step:** `none`, or the planned step it serves or works against
  - **Docs update:** `none`, or the path of each architecture document the PR must update
```

The driver checks the field before Do ([below](#the-two-guards)). The field is not in
`templates/brief.md.tpl`: the prompt carries it, and only when the setting is on.

### A second opinion on the brief — plan-advisory leaves (issue #301)

The reviewer in [step 05](05-check.md) reads the *patch*. A wrong brief is
cheaper to catch before a builder, a reviewer and an adversary have each spent a
pass on it, so the same open-list mechanism exists at Plan: each
`[[leaves.plan_advisory]]` leaf reviews the **brief** (brief + tracker notes +
sources — no patch exists yet) as an antagonist of the plan — wrong root-cause
framing, an unverifiable success criterion, hidden scope, a prerequisite that
cannot resolve, ignored tracker context. Its findings are `- NEEDS-HUMAN —`
bullets in `plan-advisory-<id>.md`; the planner then gets **one** bounded
revision pass over them, and the bundle records `plan-advisory-benefit.json` —
the brief's hash before and after, whether it was revised, the finding count —
which surfaces in SUMMARY §10 so Act can judge over cycles whether plan reviews
pay for themselves. A finding left unrevised lands in §6 for you. Always
advisory, never a gate; off by default. A claude leaf runs only with an
`argv` the harness can confine, as at Check
([the leaf sandbox](05-check.md#the-leaf-sandbox)). Wyrd's:

```toml
[[leaves.plan_advisory]]
id = "plan-reviewer"
role = "refute the brief: wrong root cause, untestable success criterion, hidden scope"
mode = "command"
family = "codex"
agent = "plan-reviewer"
model = "gpt-6-astra"
effort = "xhigh"
argv = ["codex", "exec", "--sandbox", "workspace-write", "--skip-git-repo-check"]

[leaves.plan_advisory_selection]
mode = "vendor-complement"   # anchor: the PLANNER family (the brief's author)
```

`vendor-complement` makes the pairing automatic: the driver runs the single leaf
whose `family` differs from the *planner's* (pre-Do there is no builder to anchor
on), so plan validation is cross-vendor without per-brief edits. If no leaf
differs it falls back to the first applicable one and files the lapse as a §6
note.

It earns its keep. The brief below carries a "Plan-review response" section
that records what the review changed — two of four findings were about the
success criterion itself:

```markdown
* **The criterion did not falsify the server-error category** it claims. The invariant names
  four response categories; legs 1-3 exercised three. **Leg 4 above is new** — a signed
  `GET /wyrd-bucket?acl` refused `501` — and the old leg 4 (byte equality) is now leg 5.
  Nothing else changed: no leg was weakened, and the honest limit about a real `500` is
  stated rather than papered over.
* **Equality with the tarball's `VERSION` has no PR-time gate.** True, and already declared
  under Verification posture; what was missing is that it need not wait for a tag. The
  `workflow_dispatch` route and the local `cargo xtask dist` comparison are now named there
  as sign-off options. The binding criterion was NOT widened to include them — a criterion
  no gate can evaluate is worse than a declared deferral.
```

A success criterion that names four response categories and tests three is the
kind of hole a builder would have happily built to — and a Check would have
passed. One revision pass, before Do, closed it.

### Ordering and routing the batch

When a batch has **dependencies**, you don't run it by hand in waves — you *declare* the
shape and the driver schedules it. Optional brief fields, set at Plan:

- **`Depends on:` / `Conflicts with:`** — the batch runs as dependency **waves**
  ([09 parallel lanes](../template/PCDA/quality-cycle/09-parallel-lanes.md)): a bundle
  lands in a later wave than its prerequisites and builds on their *accepted* result (the
  wave driver folds each wave onto the base the next builds on — no human merge between
  them). `Conflicts with` puts two file-overlapping bundles in different waves.
  (`Depends on (merged)` / `Stacks on` still parse but are deprecated — in the wave model
  they are just `Depends on`.) **`Ordering note:`** is the free-text sibling of these two —
  *why* the scheduling is set as it is (e.g. "depends-on 12 because both edit cache.py").
  Not machine-parsed; it just keeps the human's reasoning next to the bare-id fields for
  the next person (including future-you) reading the brief.
- **`Merges with:`** — an *atomic merge group*: bundles that must not land on the base
  separately (a caller-first pair, or issues planned to merge as one unit). Ids only, like
  `Conflicts with`. Declare it on **every** member: the driver only reads the briefs in
  the run, so a group named only by a bundle outside the run is not seen. It changes no
  wave. Under the default `wave_mode = "stack"` you merge the PRs yourself and can take a
  group together, so nothing more happens. Under `wave_mode = "merge"` the driver merges
  each PR on its own, so for now it builds no member it can see: `pdca flow <ids>` refuses
  the run, and the `--from-csv` sweep holds the group and its dependents
  ([07 · Waves in execution](07-crosscutting.md#waves-in-execution); real merge-mode
  support is issue #778).
- **`Difficulty:` / `Do model:`** — route this bundle's Do to the right backend
  ([step 04](04-do.md)): `Difficulty` feeds the `when` routing (and the iterate escalation
  ladder); `Do model` pins a backend by name. So different bundles in one wave can build
  on different models.

Declaring the constraints is a Plan judgment — the planner sets them from the batch's real
dependency/conflict structure; an unschedulable graph (a cycle, or a dep that is neither in
the batch nor already COMPLETE) is rejected up front — `pdca flow` exits 2 before building
anything, naming the bundle and the dependency (or the cycle) and the ways out.
`pdca waves <ids…>` prints the computed wave plan without building.

### What a real brief looks like

This is the **actual** brief the planner produced for Wyrd issue 779 — the S3
gateway sent no `Server` header, so nothing on the wire said which build a
client was talking to. It is the second child of a split ([step 07](07-crosscutting.md#size--split)
tells that story): its sibling, 778, bakes a build identity into the binary;
this slice puts that identity on the wire. Trimmed for length — the real file
is about 320 lines and far more specific in several fields; nothing quoted
below is altered. Read it as a checklist of what a good spec contains for
*this* change.

```markdown
# Brief — issue 779 / s3-server-version-header-stamp

> Plan artifact (docs 02 §PLAN). Do reads ONLY this file (plus the peer callsites cited
> under **Citations expected**). The `- **Label:** value` lines are parsed by the driver.
>
> **Child 2 of 2** from the split of #736 (`results/issue_736/split-proposal.md`). #778 is
> already on your base: it bakes the build identity into the binary, exposes it as
> `wyrd_server::version::BUILD_IDENTITY`, and records it as the `version` field of the `s3`
> role's `role started` log event. This slice puts that identity on the wire. It derives
> nothing.
>
> Plan of record: `docs/design/proposals/draft/0017-blackbox-validation-tool.md`
> §Dependencies ("The gateway advertises no version") and §3 ("The matrix must be keyed to
> the server version"). Read in place in the target checkout — never copied here.

- **Slug:** s3-server-version-header-stamp
- **Kind:** enhancement
- **Defect:** The S3 gateway advertises no version on the wire. Verified on `origin/main`
  at `a801997`: `grep -rn "header::SERVER" crates/gateway-s3/src/` returns nothing, and the
  only header `handle` stamps on every response is `x-amz-request-id`
  (`crates/gateway-s3/src/lib.rs:1552-1556`). Real S3 sends `Server: AmazonS3`; sending
  nothing is the unusual choice. A client cannot tell last month's deployment from today's,
  a captured HTTP exchange does not identify the build that produced it ...
- **Goal:** Every response the S3 front door emits carries `Server: wyrd/<version>`, where
  `<version>` is the identity #778 baked in — success, client error, server error and the
  streaming-GET head alike.
- **Success criterion:** BINDING (demonstrable by C4-verify at Check — no container, no
  cluster, no feature flag): a new integration test spawns the **built `wyrd` binary** as
  an `s3` role (... killed on every exit path) and asserts, against that one child
  process:
  1. **the success plane carries it** — a signed `PUT` that succeeds returns a `Server`
     header;
  2. **the error plane carries it** — an UNSIGNED request refused `403` returns a `Server`
     header. This is the load-bearing leg: an error response is the one most likely to end
     up in a bug report, and it is the leg a per-handler implementation would miss;
  3. **the streaming-GET head carries it** — a signed `GET` of the object just written
     returns a `Server` header. ...
  4. **the SERVER-ERROR class carries it** — a **signed** `GET /wyrd-bucket?acl` is refused
     `501 NotImplemented` by the subresource denylist ... and that response returns a
     `Server` header. ...
  5. **the value is the real build identity, not a placeholder** — each of those four
     header values is EXACTLY `wyrd/` + V, where V is the `version` field of the same child
     process's `role started` JSON event (#778's observable, read from the same stderr
     stream). Byte equality against an independently-observed value, not a shape test: this
     is what makes the criterion unfakeable, and it is why this slice depends on #778.
- **Falsifiability:** RED is producible on the ordinary developer harness Do is pointed at
  — `cargo test -p wyrd-server --test s3_server_version_header`, no Docker, no cluster, no
  feature flag. On the reverted tree there is no `Server` header on any response at all
  ... This instance's `C4-verify` **reverts the production change and keeps the added test**
  (`engine/scripts/run-verify.sh:508-517`), so the test must still COMPILE against the
  reverted tree: drive `env!("CARGO_BIN_EXE_wyrd")` ... Do MUST NOT reference any symbol
  this patch introduces ... from the test file; a test that calls net-new API fails to
  compile on the red leg, which the gate correctly scores `UNVERIFIABLE` (exit 77 →
  SUMMARY §6) rather than as a proven red. ...
- **Invariant to restore:** *Every response the S3 front door emits identifies the build
  that produced it.* Stated over the response CATEGORY — success, client error, server
  error and the streaming-GET head alike — not over one handler and not over one status
  code. SELF-TEST: this cannot be satisfied by touching a single handler, which is the
  point; the gateway already has exactly one place where the property is expressible for
  all of them (`handle`'s single stamp point, `crates/gateway-s3/src/lib.rs:1552-1556`,
  reached by every request because the router is `Router::new().fallback(handle::<G>)`,
  `:205`). ...
- **Repo + branch target:** getwyrd/wyrd @ main
- **Depends on:** 778
- **Conflicts with:** 738, 742
- **Ordering note:** `Depends on: 778` is a genuine build-on dependency, not just
  sequencing: leg 5 asserts byte-equality against the `version` field #778 adds to the
  `role started` event ... Built on a base without #778 this slice cannot go green. ...
  `Conflicts with: 738` — #738 threads `--chunk-size` through `cmd_s3` → `serve_s3_role` →
  `serve_s3_dispatch` → `serve_s3`, and this slice edits `serve_s3`'s body (`cli.rs:2377`).
  `Conflicts with: 742` — #742's scope (f) rewrites the `release.yml` smoke step this slice
  extends, and it is last in the batch, so the overlap is already scheduled apart.
- **Surfaces:** data
- **Difficulty:** medium
- **Scope:** (a) `S3Config` gains a server-identity field, defaulted in `S3Config::new` so
  every existing caller keeps compiling ...; (b) `handle` stamps `Server: wyrd/<v>` at its
  single stamp point, beside the request id; (c) the composition root supplies the real
  value — `serve_s3` sets the field from `wyrd_server::version::BUILD_IDENTITY` ...;
  (d) `docs/design/architecture/14-threat-model.md` records the disclosure decision (see
  Decision 2); (e) `.github/workflows/release.yml`'s existing installer smoke step gains
  the ONE end-to-end check that closes the tracker's "matches `VERSION`" clause ...
  **/ out of scope:** any derivation, build script, normalizer or packaging change — #778
  owns the identity and it is already on your base ...; a configuration knob to suppress or
  coarsen the header (Decision 2 — a follow-up issue if an operator ever asks); ...
- **Repro instruction:** On `origin/main` at `a801997`, in the target checkout:
  `grep -rn "header::SERVER\|\"server\"" crates/gateway-s3/src/` → nothing. ...
- **External dependencies:** none.
- **Test file:** `crates/server/tests/s3_server_version_header.rs` — a NEW file, and the
  patch's **ONLY** added `*/tests/*.rs`. ... Appending to the existing `s3_http_wire.rs`
  would silently degrade the gate to green-only and prove nothing; adding a SECOND
  `*/tests/*.rs` would make it a second discriminator that must also go red with production
  reverted, so do not.
- **Verification posture:** The BINDING criterion above is the default posture — a flippable
  test, red pre-fix and green post-fix at Check. One half IS deferred and is declared here
  so it lands as a pre-declared sign-off item rather than a surprise NEEDS-HUMAN: the
  tracker's "the wire version matches what `cargo xtask dist` stamps into the tarball's
  `VERSION`" clause cannot be observed inside `cargo xtask ci`, because `dist` needs Docker
  and a network ...
- **Citations expected:** Do must cite `path:line` on the base for every change. Peer
  callsites Do MAY open and should mirror: ... the `x-amz-request-id` stamp at the end of
  `handle` ... Stamp the `Server` header there, the same way, for the same reason. ...
- **Prior-art check:** searched by affected path on `origin/main` at
  `a801997`. ... `gh pr list --state all --search "Server header"` → no PR, open or closed,
  has attempted one. The only prior attempt is #736's own four rounds
  (`results/issue_736/iteration-v{1,2,3,4}/`), whose header half was never refuted; this
  brief is that half, re-scoped.
- **Disposition hint:** new-feature
```

Four of those labels — `Kind`, `Goal`, `Verification posture` and
`Production reach` (not shown) — are not in the template's brief. Wyrd's own
templates add them (`Kind` and `Goal` come from its design-proposal form, the
other two sit in its brief template beside a `Track` field); the driver parses
none of them, the planner, builder and reviewers read them. That is the designed
seam: the template fixes the fields the *machine* consumes, and a project adds
what its *reviewers* need. How to add a field without fighting the next
`copier update` is in [step 10](10-upgrading-an-instance.md#the-templates-folder).

Fields from the field table in [How it works](#why-each-field-is-there) below
that **don't** appear here: `Onto branch`, `Do model`, `Merges with`,
`Depends on (merged)` and `Stacks on`. All optional, and this change didn't need
any of them — it opens its own PR rather than landing on an existing one, its
default builder is the right one, and it is scheduled by a plain dependency
rather than an atomic merge group. `External dependencies` is declared `none`
explicitly: the brief even explains why the cargo dependency the build fetches is
not one (a human never installs it). You'll see `Do model` in
[step 04](04-do.md), and `External dependencies` in
[step 01](01-render-and-integrate.md)'s doctor section — they show up when a
brief actually needs them, not by default.

### The Plan can be a pointer

If your project already plans through its own artifacts — an ADR, an enhancement
proposal, a normative spec under change control — you don't restate that here. Use
`templates/plan-pointer.md.tpl`: a thin brief that **references** the host document
(`- **Planning artifact:** docs/adr/0042-thing.md`) and carries only the few fields the
driver parses (slug, success criterion, branch target, test file). Do reads the
referenced artifact as the authoritative plan and cites it; the rest of the cycle is
unchanged. This lets PDCA wrap a host's existing planning process instead of imposing
its own document shape. Wyrd's INTEGRATION §6 says its Plan *is* "a set of existing
artifacts" — the linked ADR, proposal or spec — and the brief above shows the
hybrid in practice: a full brief whose "Plan of record" is proposal 0017, read in
place, with the brief adding only what that proposal leaves to one Do cycle.

---

## How it works

### The leaves Plan uses

Three leaves touch Plan's territory in `pdca.toml`, but only one of them belongs
to the beat outright:

- **`planner`** — Plan's leaf, full stop. Interactive (`interactive = true`): a
  REPL with the human, and the one leaf the model spec itself calls "Plan."
  Everything under [How to use](#how-to-use) above is this leaf running.
- **`splitter`** — also interactive, but the driver never dispatches it —
  **the planner runs it on itself**, inline, mid-session, when the brief it's
  co-authoring turns out to be several slices: `pdca split <id>` drafts
  `split-proposal.md`, then `pdca split <id> --accept` materializes the
  children — both typed by the planner as tool calls in the same REPL the
  human is already sitting in, never a separate command remembered later.
  [Step 07](07-crosscutting.md#size--split) covers the full decomposition
  process, with the split that produced the brief above; the short version is
  that splitting is owned by Plan, not bolted on after it.
- **`sizer`** — headless, and **not** invoked by the planner or by anything in
  this beat directly. It's called automatically by the driver's pre-dispatch
  policy: once right after Plan exits (a freshly-paid call, before Do), and
  again before Check (reading its stored verdict for free, no second opinion
  bought). It judges `{band, independent_outcomes, proposed_seams, confidence}`
  from whatever `brief.md` says at the time, and its `proposed_seams` is what
  the splitter reads as a starting point when a split does happen. See
  [Entry and exit](#entry-and-exit-the-guards-around-plan) below for exactly
  when it fires.

A fourth, the `[[leaves.plan_advisory]]` pool above, is dispatched by the driver
right after the planner exits and before Do — an antagonist of the brief, not a
co-author of it.

One thing worth knowing: the vendored model spec
(`../template/PCDA/quality-cycle/03-cycle-automation.md`) still describes "six"
leaves (planner, builder, reviewer, signoff, publisher, act) — `sizer`,
`splitter` and the advisory pools are newer than that count and haven't been
folded into the spec's own language yet, even though `pdca.toml`'s `[leaves.*]`
tables already ship all of them.

### Entry and exit: the guards around Plan

**Entry.** A bundle arrives at Plan as `UNPLANNED` — no `brief.md` yet — unless the
tracker already settled the question before anyone wrote one, in which case it's
`RESOLVED` instead and Plan never touches it (the states are covered fully in
[step 00](00-introduction.md)).

**Exit** is `PLANNED` — `brief.md` exists — but reaching `PLANNED` does not, by
itself, buy the bundle a builder. Before the driver dispatches Do, it runs a
**pre-dispatch policy check** against the brief it just got. This is the actual
guard layer, and it's separate from anything in `pdca.toml`'s gates: gates
verify the *built artifact* at Check; this verifies the *brief* before Do is
even allowed to spend a builder on it. (The same check fires again at Do's own
exit, before Check dispatches — that firing belongs to Do, not Plan, and is
covered in [step 04](04-do.md#the-leaf-and-the-guards-around-it).)

#### The two guards

Both are evaluated fresh, every beat — never cached, never pinned by a stale
marker — so editing the brief or registering a missing row un-holds the bundle on
the very next attempt, no re-plan required.

- **The dependency guard** (`[driver].dependency_guard`, default `hold`) —
  **blocking**. Checks every backticked token in the brief's
  `External dependencies` field (above) against the registered
  `[[doctor.checks]]` rows from
  [step 01](01-render-and-integrate.md#1d-install--doctor-verify-the-toolchain).
  A token with no matching row **stops the beat**: the driver raises a
  `PolicyHold`, prints the unregistered token(s) plus the fix (`register a detect
  cmd + install hint in pdca.toml, or annotate it (no-check: …)`), and exits
  non-zero — `pdca run` / `pdca flow` report the bundle as held, not done.
  Registration is only half the contract: the guard then **runs** the named
  rows' detect `cmd`s — and only those, never the instance's wider doctor
  inventory — so a registered row whose cmd exits non-zero holds the same way,
  quoting that row's own `hint`. A dependency can't be discharged by
  registration alone on a machine that doesn't have it; keep detect cmds cheap
  and side-effect-free, because they run every beat the policy is consulted,
  not just on `pdca doctor`. This
  isn't a heuristic call: a token either names a registered row or it doesn't,
  and a detect cmd either exits 0 or it doesn't, so
  unlike the size guard below, `hold` here is real and is the default. It also
  isn't a *new* block — it moves an existing one earlier. The same unregistered
  dependency already refuses `signoff --accept` through Check's C6 guard
  ([step 05](05-check.md#the-c6-accept-guard)); catching it here spends a human a minute instead of
  spending a full builder + reviewer + adversary pass first. Set
  `dependency_guard = "warn"` to report and proceed anyway, or `"off"` to disable
  it — both go under `[driver]` in `pdca.toml` (not pre-populated there; add the
  key yourself to change the default).
- **The size guard** (`[driver].size_guard`, default `off`) — **advisory only,
  never blocking** — even set to `"hold"`, which the driver accepts but silently
  treats as `"warn"`. That's a deliberate, evidence-based choice, not a gap:
  calibrated over 86 real bundles, the best structural size signal reaches 62%
  precision — nearly one wrong hold per right one — and a blocking gate at that
  rate trains people to override it rather than trust it. With `size_guard =
  "warn"`, an oversized brief prints a note naming which signal fired (structural
  estimate, or the configured `[[leaves.sizer]]` leaf's verdict) and a remedy —
  `pdca split` — and Do dispatches regardless. This is a **backstop**, not the
  normal path — see [The leaves Plan uses](#the-leaves-plan-uses) above and
  [step 07](07-crosscutting.md#size--split) for the default, Plan-owned split
  flow this only catches when it didn't already happen. (The remedy reads
  differently on the guard's second firing, at Do's exit — see
  [step 04](04-do.md#the-leaf-and-the-guards-around-it).)

With `[plan].architecture` set there is a third check, also **blocking**: the brief's
`Architecture` field must be there with all four parts filled. An empty part, one still
holding its `<…>` placeholder, or a `Docs update` that is neither `none` nor a file path
holds the bundle; a field quoted in a code fence or an HTML comment does not count.
Turning the setting on also holds briefs written before it, until the field is added. A
listed document that is not a file in the target checkout is **reported and holds
nothing**: the checkout may be on another branch, and with several targets not each one
has every document. A close brief is not checked, and under `PDCA_LEAVES_MODE=stub`
(a rehearsal) the setting is off.

#### Where it runs, and why

The check lives inside `driver.advance()` itself, not a hook at the literal end
of the Plan beat. That's deliberate: there are four separate code paths that can
walk a bundle from `PLANNED` into Do (`pdca flow <id>`, `pdca flow <ids…>`, the
zero-id batch sweep, and `pdca run <id>` direct), and only one of them is a true
"Plan just finished" hook. Evaluating inside `advance()` covers all four by
construction instead of by enumeration — the same reason it's the right place
for the second firing at Do's exit too, covered in
[step 04](04-do.md#the-leaf-and-the-guards-around-it).

### Why each field is there

A brief is not free-form. Each labelled field is consumed by a later beat, which
is *why* the harness can automate Do and Check at all:

| Field | Consumed by | What would go wrong without it |
|-------|-------------|--------------------------------|
| **Defect** + root cause | Do (where to fix), Check C5 (causal adequacy) | The builder treats symptoms, not the cause |
| **Success criterion** | Check (the validation oracle), §9 sign-off | "Done" is unfalsifiable |
| **Falsifiability** | Plan itself — a self-check, not machine-enforced (unlike the [two guards](#entry-and-exit-the-guards-around-plan) above) | A criterion nothing can ever make go RED; Do burns a cycle "verifying" the unverifiable |
| **Invariant to restore** | Do (the property to guarantee), Check C5 | The fix guards the one reported case instead of the actual defect *category* |
| **Repo + branch target** | Do (branch from), Publish (where the PR goes) | The fix lands on the wrong branch |
| **Onto branch** | Do (branch from), Publish (stacks a commit onto the named PR instead of opening a new one) | A redundant PR opens instead of landing on the one already under review |
| **Surfaces** | Check (routes which runtime gates apply, e.g. an E2E gate only when `gui`) | A GUI-only regression ships because no gate was ever pointed at the surface |
| **Scope / out-of-scope** | Do (stay in lane), reviewer (scope creep is a FAIL) | Scope creep; an un-reviewable diff |
| **Repro instruction** | Check C2 (red pre-fix) | No way to prove the bug existed |
| **External dependencies** | the [dependency guard](#entry-and-exit-the-guards-around-plan) at Plan exit (blocking, by default) + Check §6 as a backstop, reconciled against registered `[[doctor.checks]]` rows ([step 01](01-render-and-integrate.md)) | A missing build tool or service surfaces mid-cycle instead of preflighted — or worse, Do silently works around it |
| **Test file** | Do (ship it here), C4 gate (run it) | The C4 red→green proof has nothing to run |
| **Citations expected** | reviewer + human sign-off (traceability) | An unreviewable "trust me" diff with no `path:line` anchor |
| **Architecture** (only with [`[plan].architecture`](#placing-each-change-in-the-targets-architecture) set) | the check before Do (blocking), Do (the documents to update), [Check's reviewer](05-check.md#the-patch-against-the-briefs-architecture-field) | Each fix is the smallest local change, and the design erodes one reasonable patch at a time |
| **Prior-art check** | Plan itself and its reviewer; Check's reviewer compares the paths with the patch; sign-off | A duplicate or already-rejected fix reaches Do. Check cannot catch it: it has neither the history nor a `gh` login, so it raises only what this field leaves open |
| **Disposition hint** | sets expectations for sign-off | — |

Notice how the brief **grounds itself in the project's own rules**: the target
`getwyrd/wyrd @ main` is INTEGRATION §2's rule for single-slice work (one trunk,
no maintenance branches to guess at); the plan of record is a proposal in the
target's design corpus, read in place as INTEGRATION §2 asks; and the `Test
file` reasoning quotes the instance's own verifier
(`engine/scripts/run-verify.sh`) to explain why the test must be a *new* file.
That's the payoff of [step 01](01-render-and-integrate.md): the planner resolves
abstract questions ("which branch? where does the test go? what counts as red?")
against your repo's concretizations instead of guessing.

## STOP discipline

Every brief carries the rule that the cycle never ships before sign-off:

> Draft only until Check sign-off. Pushing to a feature/draft branch and opening a
> draft PR MAY happen during the cycle. The PR MUST NOT be marked ready before
> sign-off accepts.

**What the publisher leaf is handed.** The publisher runs after accept and reads text
that comes from the tracker and the builder, so it isn't handed a forge or git
credential, or a git transport, that could make a publish real. The driver pushes the
branch and opens the draft PR itself:

- the forge and git variables it would inherit are removed, not blanked: every name
  that starts `GIT_`, `GH_`, `GITHUB_`, `GITLAB_`, `GLAB_`, `BITBUCKET_`, `GITEA_` or
  `FORGEJO_`; the SSH agent's `SSH_AUTH_SOCK`, `SSH_AGENT_PID`, `SSH_ASKPASS` and
  `SSH_ASKPASS_REQUIRE`; the D-Bus starter's `DBUS_STARTER_ADDRESS` and
  `DBUS_STARTER_BUS_TYPE`; the forge tokens a CI job may carry under other names,
  `GL_TOKEN`, `CI_JOB_TOKEN`, `ACTIONS_ID_TOKEN_REQUEST_TOKEN` and
  `ACTIONS_RUNTIME_TOKEN`; and an inherited `PDCA_TARGET` or `PDCA_WORKTREE`. That is
  the whole list (`_PUBLISHER_DROP_PREFIXES` and `_PUBLISHER_DROP_NAMES` in
  `src/pdca_harness/publisher_confine.py`). Every other variable reaches the leaf's
  process exactly as you have it, including the model CLI's own login (`ANTHROPIC_*`,
  `CLAUDE_*`, `OPENAI_*`, …), a cloud's keys (`AWS_*`, `GOOGLE_*`, `AZURE_*`) and `HOME`.
  What a claude publisher runs does not get them (the sandbox, below);
- `GH_CONFIG_DIR` and `GLAB_CONFIG_DIR` name empty directories; `GIT_CONFIG_GLOBAL` and
  `GIT_CONFIG_SYSTEM` name an empty file and `GIT_CONFIG_COUNT` is `0`;
  `GIT_SSH_COMMAND` and `GIT_ASKPASS` are `false`, a command that fails; and
  `GIT_TERMINAL_PROMPT` is `0`, so git never prompts;
- `DBUS_SESSION_BUS_ADDRESS` names a socket that doesn't exist, so nothing in the leaf
  reaches the session bus, or the OS keyring on it. On a Linux desktop, `gh auth login`
  usually keeps the token there, not in `hosts.yml`, and `gh` asks the keyring whenever
  it finds no token in its environment or config. Removing the variable would not be
  enough: `gh` then finds `/run/user/<uid>/bus` by itself;
- git may use no transport at all: `GIT_ALLOW_PROTOCOL` is set to an empty list, so git
  refuses every protocol by name. Not the network, so it can't send a login from
  `~/.netrc`; not a local path, so `git push <path>` can't write refs into another
  repository on this disk; and no remote helper under any name (`ext::…`,
  `<name>::…`, `remote.<name>.vcs`). The one name an empty list lets through is the
  empty one (`::<address>`), for which git looks for a program `git-remote-` that git
  doesn't ship. The driver builds the copy below with local paths allowed, before the
  leaf starts;
- the leaf isn't handed the target checkout, whose `origin` the driver pushes to.
  `$PDCA_TARGET` is a throwaway clone of it, made beside it, with no remote: the commit
  publish will build the fix on, as the checkout last fetched it, with `patch.diff`
  applied uncommitted on top and nothing staged. Plain `git diff` (`--stat` too) shows
  all of it: the files it adds or renames too, and a submodule it adds or bumps, at the
  patch's commit. The copy holds none of a submodule's own objects, so in its place
  stands a repository that holds only the name of that commit, and the copy's config
  tells `git diff` and `git status` not to look inside it. The clone's objects are
  copied, not hardlinked, so a change made to a file in the copy never lands on the
  checkout's. Nothing is fetched to build it, and publish fetches again before it
  commits, so the copy can be behind the commit the PR is built on. The copy of a shallow
  checkout is grafted where the checkout is; a partial clone missing any file of that
  commit gets no copy. With no copy (no patch, no checkout, no base to cut from, no git
  on the leaf's `PATH`, a base that does not resolve, a checkout git can't read, a patch
  that does not apply, a partial clone missing a file) `$PDCA_TARGET` is unset and the
  leaf gets no target at all, never the real checkout; every case but the first two
  prints one line on stderr naming the base, and what git said if it said anything. The
  clone sits in its own directory, `<checkout>.pdca-publish-<pid>-*`, and the driver
  writes a marker file there before it clones. The driver removes that directory when the
  leaf returns, and also on Ctrl-C, whether that comes while it builds the copy or during
  the session: the clone first, made writable where it is read-only, and the marker
  last. A file that has another name elsewhere (a hard link the leaf made) is never made
  writable, since the change would land on that other file too. If something in it
  won't go (a file another process holds open on Windows), one line on stderr says so,
  and the marker stays with what is left. A driver killed outright (SIGKILL, a closed
  terminal) can't remove the directory, even halfway through the clone;
  [`pdca sweep`](08-command-reference.md#pdca-sweep--reclaim-the-harnesss-worktree-footprint)
  removes a marked one once that pid has exited. This takes the push-capable remote out
  of what the leaf is handed. It doesn't stop the leaf from reaching the real checkout by
  its path: see 6 below;
- on a git older than 2.32, which ignores `GIT_CONFIG_GLOBAL` and `GIT_CONFIG_SYSTEM` and
  so would still read your `~/.gitconfig` and its credential helper, the leaf is not
  started at all, and its copy is not built either: the driver's own clone and checkout
  for it would read your config and run your hooks too. The git checked is the one the
  leaf's shell runs for `git` on the `PATH` the leaf is handed, with a relative entry
  read from the instance root, where the leaf starts: the first file named `git`. On
  Windows it is two: the first `git` with an extension from `PATHEXT` (`git.exe`,
  `git.cmd`), as cmd and PowerShell find it, and the first `git` or `git.exe`, as Git
  Bash finds it. Any other host whose environment has a `PATHEXT` (a Cygwin or MSYS2
  Python) checks those two as well. Without a `PATHEXT` no shell runs a `git.exe` for
  `git`, so none is checked (WSL puts Windows' own `git.exe` on the `PATH`). Each git is
  asked its version from the instance root, with the whole environment the leaf is
  handed, the keys above included, so a wrapper or version-manager shim answers as it
  would answer the leaf. The one key it is asked without is `$PDCA_TARGET`, which names
  the copy, so it is set only once the check has passed. The driver then builds the copy
  with a git it just asked (on Windows, the `git.exe`), run by its full path from the
  instance root, with `git -C` naming the checkout or the copy. So neither a relative
  `PATH` entry nor a version manager's shim that picks git by directory can hand a step
  there another git, the checkout's own or one the patch adds. A model CLI that rebuilds
  `PATH` for its own shell (from your shell profile, say) can still reach a git this
  never asked. A `git --version` that fails, or prints anything but git's own one line
  (`git version 2.53.0`, `git version 2.39.5 (Apple Git-154)`), counts as too old. One
  line on stderr names that git. Publish then stops with the two texts missing: upgrade
  git, or write `commit-msg.txt` and `pr-description.md` yourself and publish again.
  With no git on `PATH` the leaf starts.

This takes forge and git credentials out of the leaf's default reach. It stops a
confused model and raises the bar for an injected one, but it is not a sandbox. A claude
publisher gets one on top.

**The sandbox around a claude publisher (issue #929).** A publisher of family `claude`, or
with no `family` and an `argv` that names Claude Code, runs under a policy the driver writes
for that one session and hands over with `--settings`. What it runs and reads gets no
variable of your environment but those on a short list, and none of the credential files the
policy names. The CLI's own process keeps its variables and logs in as before. The driver
writes the policy, and Claude Code enforces it. What this leaves open is in 9 below. The
policy:

- **The sandbox is on and fails closed.** No command can ask to run outside it, and Claude
  Code refuses to start without it. What `[leaves.sandbox]` exempts or opens is for the
  Check leaves and does not reach this one. The leaf loads the instance's tracked
  `.claude/settings.json` beside the policy, but not `.claude/settings.local.json`, not your
  `~/.claude/settings.json`, and no MCP server.
- **Variables are withheld unless they are on a short list.** Its commands get `PATH`,
  `HOME`, `USER`, `LOGNAME`, `SHELL`, `PWD`, `TERM`, `COLORTERM`, `LANG`, `LANGUAGE`, `LC_*`,
  `TZ`, `TMPDIR`, `TMP`, `TEMP`, `VIRTUAL_ENV`, `PDCA_HANDOFF_ROLE`, `PDCA_HANDOFF_STATE`,
  `PDCA_TARGET`, `PDCA_BUNDLE_ROOT` and the git, `gh`, `glab` and D-Bus settings above. Every
  other variable in the environment the leaf starts with is withheld, whatever its name (any
  other `PDCA_` one too), and so is each one the `env` of the tracked settings sets. A
  variable whose name is no identifier (an exported bash function,
  `npm_config_//…:_authToken`) is taken out of the leaf's process too, because Claude Code
  rejects a policy that lists one.
- **Credential files are denied**, to its commands and to its Read tool: the
  [locations the Check leaves are denied](05-check.md#the-seeded-policy-denies-credential-reads),
  `/proc`, and what your own two settings files above deny reading (next). One difference:
  the CLI saves this leaf's long outputs in the `~/.claude/projects` folder of the instance
  root. That folder is not denied as a whole to the Read tool; what earlier sessions left in it
  is. With `CLAUDE_CODE_PROJECT_DIR_NAME` set, all sessions share one folder. If that one is
  there when the leaf starts, it is denied, whatever its name, and the leaf can't open its own
  saved outputs, as in a Check leaf. If it is made later, the Read tool can open what sessions
  save in it, but for transcripts and memory.
- **Your own read denies come along**, although the leaf doesn't load the files they are in:
  - under `sandbox`: `filesystem.denyRead`; `filesystem.deny`, and `filesystem.ask` as a deny,
    each but for an entry about writing only (`"access": "write"`); and `credentials.files` and
    `credentials.envVars`, a `mask` as a `deny`. A file in `credentials.files` is denied to the
    Read tool as well, the other paths to the leaf's commands only, as in Claude Code itself;
  - under `permissions`: `blockReadsOutsideWorkingDirectories`, and each `Read(…)`, `Grep`,
    `Glob` or `LSP` rule in `deny`. (Claude Code ignores a path given to one of the last three:
    write a `Read(…)` rule for it.)

  Each of these is carried over, or the leaf is not started. Nor is it with a key under
  `sandbox.filesystem` or `sandbox.credentials` that the driver does not know, which may deny
  something too. An `allowRead` comes along as it does for a Check leaf
  ([05](05-check.md#the-leaf-sandbox)), and for the leaf's commands it wins over a `denyRead` or a
  `Read(…)` rule as it does in your own sessions; one that overlaps any other path above stops the
  leaf. An exception, one of these rules whose path starts with `!` or `./!` (`Read(!<path>)`),
  is left out, and a line on stderr names it: the leaf then reads less than you. Not carried
  over are rules of other tools, such as `Bash(cat …)`, the rules in `permissions.ask`, and
  hooks. Claude Code keeps `settings.local.json` at the root of the git repository, and for a
  linked worktree in the main checkout, so the driver looks there too when the instance is a
  directory or a worktree of one.
- **What is there at launch, and later runs or is read outside the sandbox, can't be
  written:** each entry the instance root holds when the leaf starts, by name; `.venv`,
  `.claude` and `pdca.toml` even if they are not there; each other bundle there is then; each
  entry this bundle holds then, but the two texts; each `additionalDirectories` entry of the
  tracked settings; and the git directory that git uses from the instance, the bundle root and
  the bundle, wherever it is. With the instance in a linked worktree that is the main
  repository's `.git`, where Claude Code would let a command write. File tools write nothing
  outside the working directories. A new name is another matter (9).

**When it is not started.** Without the policy there is no leaf. One line on stderr says why
and names the ways out, and publish stops with the two texts missing. `pdca doctor` says the
same beforehand, except for five things found at publish only: your own denies (one that takes
too much or can't be carried over, an `allowRead` that overlaps one, a key the driver doesn't
know, or a file they can't be read from), a name the policy can't deny, a text that is a link, a
git directory the driver can't find or deny, and a policy that can't be built, written or read
back. The reasons:

- its `argv` is not one of [the shapes a claude Check leaf may have](05-check.md#the-leaf-sandbox)
  (`--remote-control [name]` is allowed too), names a `--permission-mode` other than
  `default`, `acceptEdits`, `plan`, `dontAsk` or `auto`, or allows an `mcp__…` tool; or its
  `model`, `effort` or `agent` starts with `-`;
- its `--allowedTools`, or `permissions.allow` in the tracked settings, holds an `Edit(…)` or
  `Write(…)` rule whose path leads outside the instance root, such as `Edit(~/bin/**)`. Claude
  Code adds the path of an `Edit` rule to what its sandbox may write, so a command could
  replace a script you run later. `Edit` and `Write` with no path, as in the template's
  settings, are fine, and so is a path inside the instance;
- its `--disallowedTools`, or `permissions.deny` in the tracked settings, holds an exception: a
  rule whose path starts with `!`, such as `Read(!~/.aws/**)`. It takes a path out of other deny
  rules. Claude Code's documentation says that it reaches only the rules of the same file or
  option, so not the policy's, but the harness has not shown that and doesn't rely on it;
- `CLAUDE_CODE_RESTRICTED`, `NODE_OPTIONS`, `CLAUDE_CODE_SIMPLE` or `CLAUDE_CODE_SAFE_MODE`
  is set in the flow's environment;
- the tracked `.claude/settings.json` can't be read as settings, or holds something that
  could widen the policy. It may hold `$schema`, `model`, `attribution`,
  `includeCoAuthoredBy`; `env`; under `permissions`, `allow`, `deny`, `ask` and
  `additionalDirectories`; under `sandbox`, `enabled`, `failIfUnavailable` and
  `allowUnsandboxedCommands` (the policy's own values win) and, under `network`,
  `allowLocalBinding`, `allowedDomains` and `deniedDomains`. Anything else that is not empty,
  `hooks` for one, has to move to `.claude/settings.local.json`. So does an `env` that sets
  a variable of the short list above (`PATH` or `GIT_CONFIG_GLOBAL`, say), or `HOME`,
  `CLAUDE_CONFIG_DIR` or another one the driver itself finds credential files by, and an
  `additionalDirectories` entry that holds the instance root or the bundles. A name in `env`
  that is no identifier, or a value that is not a string, stops it too;
- a deny in your own `~/.claude/settings.json` or `.claude/settings.local.json`, which the
  policy carries over, takes from the leaf what it needs: a read deny that covers the instance
  root, the bundle or the copy of the target, one of the whole Read tool (`Read`, `Read(*)`), or
  a `sandbox.credentials.envVars` deny of a variable of the short list. Claude Code matches
  `Read(<name>)` and `Read(<name>/**)` at any depth under the instance root, so `Read(results/**)`
  covers the bundles in `work/results` too;
- a read deny there can't be carried over: a `credentials` entry with no path or name, or with a
  `mode` that is neither `deny` nor `mask`; an empty path; a rule with no closing bracket; a NUL
  or a line break in one. The line names the file and the entry;
- `sandbox.filesystem` or `sandbox.credentials` there holds a key that is not empty and that the
  driver does not know, a misspelt `denyread` for one. Claude Code ignores such a key without a
  word, but a newer one may read it as a deny. The line names the file and the key. Besides the
  keys above, the driver knows `allowRead`, `allow`, `allowWrite`, `denyWrite`, `disabled`,
  `allowManagedReadPathsOnly` and `default`, and under `credentials` `preset`,
  `allowPlaintextInject`, `awsPairs` and `sigv4`;
- a `sandbox.filesystem.allowRead` there overlaps a path in `credentials.files`,
  `filesystem.deny` or `filesystem.ask`, of the same file or the other one: it is that path, or
  one above or under it. In the policy it could give back to the leaf's commands what the other
  keeps from them. The line names both: narrow one, or take one out;
- one of those two files is there (or a `settings.json` in `$CLAUDE_CONFIG_DIR`), but your denies
  can't be read from it: it is not valid JSON, you may not read it, it is a link that leads
  nowhere, or a key that holds denies has the wrong type (`"deny": "Read(…)"`, not a list). The
  leaf would run without your denies, as a Check leaf does then;
- the `.git` the instance or the bundles belong to is a file, as in a linked worktree, that
  doesn't say where the git directory is, or git uses a git directory there that holds the
  instance or the bundles itself, as a bare repository does: denying that one would take the two
  texts too;
- the host's sandbox can't start: Linux without `bwrap` or `socat`, or where AppArmor blocks
  it ([05](05-check.md#the-leaf-sandbox)), and native Windows, which has none (run the flow
  under WSL2);
- on Linux, the path of something it must not write holds `*`, `?`, `[`, `]`, `{`, `}` or `\`.
  Claude Code reads such a path as a pattern, and its sandbox there takes no pattern for
  writing: rename it;
- on any platform, the path of something it must not write, or of a credential file it must not
  read, is not valid UTF-8 (`café.sh` written on a Latin-1 host). The policy can't name such a
  file, so nothing would deny it: rename it;
- `commit-msg.txt` or `pr-description.md` is already there as a link to a file the leaf must not
  write (`patch.diff`, or anything outside the instance root and the bundle): remove the link;
- the policy could not be built, written, or read back as it was written.

A login kept in `~/.claude/settings.json` (`apiKeyHelper`, or a key or cloud route in its
`env`) is not loaded, so the CLI can't log in with it: put it in the environment. The login
file and every route set by a variable work as before.

`[leaves.publisher] sandbox = false` runs the leaf without all of this, and every publish says
so. A publisher of another family (codex, gemini, generic) has no such policy: it runs as
before, and every publish says that the harness does not confine it.

**What stays in reach.** 2 to 4 are about a publisher that runs without that sandbox. Of 1,
the policy denies the config directory; whether Claude Code's sandbox also keeps a command
from the keyring and from `systemd-run --user` was not checked:

1. `unset GH_CONFIG_DIR DBUS_SESSION_BUS_ADDRESS; gh …` reaches your own `gh` login
   again, in its config or in the keyring: one deliberate step. So does a command started
   through `systemd-run --user`, which asks your user's service manager to run it outside
   the leaf's environment. On macOS and Windows, `gh` keeps its login in the Keychain or
   the Credential Manager, which this doesn't cut off at all.
2. The driver process still holds its `GH_TOKEN`, readable at `/proc/$PPID/environ` by the
   same user.
3. The leaf keeps Bash and your `HOME`, so a deliberate re-point still works:
   `GIT_CONFIG_GLOBAL=$HOME/.gitconfig`, or `curl` with a token read from `gh`'s
   `hosts.yml` or from `~/.netrc`.
4. Removal goes by name. A forge token under a name the list above doesn't cover (such
   as `HOMEBREW_GITHUB_API_TOKEN`) still reaches the leaf, and so does any credential
   that isn't the forge's or git's: model-provider and cloud keys are left alone on
   purpose.
5. A model CLI that keeps its own login in the OS keyring on the session bus, not in a
   file or a variable, can't reach it in this session either: a Codex or Gemini CLI set
   to keyring credential storage, for one. The default stores are files
   (`~/.claude/.credentials.json`, `~/.codex/auth.json`) and are not affected. Such a
   publisher can't log in and writes no texts; publish then stops with the two texts
   missing. For the publisher, keep the model CLI's login in its file.
6. Planted config. The leaf is granted the copy, not the checkout, but without the sandbox
   it can still reach the real checkout by its path (the copy is named after it). Local
   git needs no transport, so neither "no transport" nor the copy keeps it out: it can set
   `core.fsmonitor`, `core.hooksPath` or a `filter.<name>.clean` command there, or leave a
   hook (`git -C <checkout> config …`), and publish's own git would run that code with your
   forge credential. So publish refuses a checkout whose git configuration or hooks changed
   while a publisher session was open (#933). The ones you had before still run, as always.

   **What counts.** Every key of the configuration git reads in that checkout, at every
   scope (your `~/.gitconfig` too) and in every file an `include` or `includeIf` names,
   whether or not its condition holds just then. Everything in each hooks directory git can
   use there: contents, whether you can run it, what a symlink leads to. (Of one that holds
   the checkout, as `core.hooksPath = ..` does, only the programs directly in it count, and
   of a git directory only the programs.) `info/attributes` and your own attributes file.
   And what can have publish's git write a hook or leave one out: `git replace`,
   `info/sparse-checkout`, an autostash, a link in the git directory and, for hooks or
   configuration in the work tree, what HEAD has there. The same in every repository inside
   the checkout, submodule or not. `branch.<name>.remote`, `.merge` and `.rebase` don't
   count, since publish's own git writes them. Nor does `branch.<name>.vscode-merge-base`:
   VS Code writes it when that git switches branch, and git does nothing with it. Nor does
   another worktree of the checkout, unless it lies inside and has a `config.worktree` or,
   by a relative `core.hooksPath`, hooks of its own.

   **When.** Before the first publisher session of a run, the driver reads all of that in
   every checkout a bundle of the run targets and every one `[publisher.checkouts]` lists.
   It compares when a session ends, however it ends, and again in publish, before any other
   git command in the checkout. Comparing runs nothing a session left. What it can't read
   counts as changed.

   **What you see.** `pdca publish` pushes nothing and exits non-zero. In `pdca flow` the
   bundle stays `COMPLETE` with no PR, so the run exits 3, and bundles for other checkouts
   are published. The message names the checkout, each file that changed and, for
   configuration, the key, never a value.

   **What to do.** Undo the change and publish again. Or, if it is yours, delete the record
   the message names (`process/.publish-baselines/<checkout>-<digest>.json`): that accepts
   the checkout as it is, and no re-run does it for you. The driver writes the record before
   a session starts (if it can't, none starts) and removes it once a comparison made after
   the session finds nothing changed. So a refusal holds in every later process, also when
   the driver was killed during the session. A record holds keys, digests and paths (those
   your configuration names too), and no other value.

   A change of your own counts like any other while a session is open: a
   `git config --global` in another terminal, a hook, a repository you clone into the
   checkout, any other key your editor writes to `.git/config`. Made after the session, it
   doesn't stop a later process. The run that is still going does refuse it, since it
   compares with what it read before its first session. `pdca publish --dry-run` compares
   nothing, even when it has the texts drafted, but what that session changed still counts
   for the publish that follows.

   **What is only staged.** The index is not part of the comparison. Publish asks about it
   next, whether or not there was a session, and refuses while a file is staged that is not
   in the work tree: a new one, deleted again after `git add`, or a change to one that a
   sparse checkout leaves out. Publish stashes your changes and restores them afterwards, so
   git would write such a file out, and run it if it is a hook. The message names the files.
   The index and the work tree stay as they were: commit what is yours, take the rest out
   with `git reset -- <file>`, and publish again.

   Not covered:

   1. The leaf can forge the record, or delete it and kill the driver, and a later process
      then knows of nothing. The run itself compares with its own memory, and puts back a
      record that is gone. No place on this host is out of reach of a leaf without the
      sandbox, and one that does this could plant a shell profile just as well.
   2. Anything planted before the first publisher session, by Do or Check, counts as
      yours. A claude builder is denied a checkout's git config and hooks; no such rule is
      shown for every other leaf.
   3. A hook that comes with a commit, in a hooks directory inside the tree. One that
      `patch.diff` changes you reviewed and accepted, and one in the base is the remote's.
      Publish doesn't see one that the leaf forged in the checkout's own object store (git
      doesn't check what it reads there), one for a submodule that only the base has, or,
      where the file system ignores case, one committed under another spelling.
   4. A hooks directory of yours in the work tree, by way of the index. If it is untracked
      and a session stages it, or drops the rule that ignores it, publish's own stash takes
      it away for the time being, and the commit is made without those hooks. And a session
      can stage another version of a hook there, then put the file back with its size and
      times. Git sees no difference then, and restoring the stash writes out what was
      staged. Where `core.fileMode` is false, the executable bit alone will do.
   5. A script outside the hooks directory that a hook of yours calls, such as husky's
      `.husky/pre-commit` or the secret guard's `.git/secret-guard-run`, or a program your
      configuration names, such as a filter or a credential helper.
   6. A checkout that no bundle of the run targets and `[publisher.checkouts]` doesn't
      list. (A bundle the run holds is one it doesn't read.) And another instance that
      publishes into the same checkout has records of its own: it knows nothing of this.
   7. The driver's other git in that checkout. A refusal is publish's alone: the fold, a
      later wave's per-bundle base, merge mode and `pdca revert` can still read a planted
      setting there, and revert still writes out what is only staged, so look it over before
      you run them. Guarding those is a follow-up issue.
   8. Code planted outside the checkout and its configuration: `PATH`, a shell profile,
      `~/.ssh/config`, the harness's own files, the instance's git repository, or the hooks
      of an `origin` that is a directory on this host.
   9. What is written after publish has compared: by a process the leaf left running, by
      another run's session, by a `[gates] host_ci` command. And a T4 check of yours runs
      before publish compares, so git that it runs in the checkout isn't guarded either.
7. `safe.directory` is lost. The empty `GIT_CONFIG_GLOBAL` / `GIT_CONFIG_SYSTEM` file
   drops your global git config, `safe.directory` included. The driver builds the copy
   with that same config, so where the checkout is owned by another user (a container
   mount, a shared checkout), git refuses it as "dubious ownership", no copy is made (the
   line on stderr quotes git), and the publisher writes its texts without citing the
   target. Run the publisher as the checkout's owner. Your config is not copied into the
   scrub file on purpose: that would reopen the channel the scrub closes.
8. No native Windows run. The tests drive the Windows git lookups on Linux, by handing
   the leaf a Windows `PATHEXT`, and no gate or CI job runs on Windows. So the two steps
   only Windows takes are untested: cmd's default extensions standing in when `PATHEXT`
   is unset, and dropping the POSIX lookup (the first file named `git`), which Git
   Bash's lookup replaces there. So is Windows itself starting a `git.exe` or `git.cmd`.
   A fault in any of these could let an old git through, or stop the leaf over a git
   that is fine. Building the copy with the `git.exe` the check found is untested there
   too, and so is removing the copy: Git for Windows makes its object files read-only,
   which the driver clears before it removes them, and the tests show that only with
   POSIX read-only modes and one delete made to fail. A read-only file the leaf
   hard-linked into its copy from elsewhere stays there, and is reported.

9. What the sandbox around a claude publisher leaves open:

   - **Files that are not on the list.** The credential files are a named list, as for the
     Check leaves, and what is not on it can still be read: `~/.vault-token`,
     `~/.cache/huggingface/token`, Maven's `~/.m2/settings.xml`, Gradle's `gradle.properties`,
     Composer's `auth.json`, `~/.pgpass`, `~/.gitconfig`, a shell profile that exports a key,
     and any other file under your home. To deny one, list it under
     `sandbox.credentials.files` in your `~/.claude/settings.json`: the policy carries that over.
     If a domain is open to the leaf's commands, they can also send such a file there. These
     open one: `sandbox.network.allowedDomains` in the tracked settings; a `WebFetch(domain:…)`
     rule in their `permissions.allow`, which Claude Code adds to the domains its sandbox may
     reach; the same rule in the leaf's own `--allowedTools`; and `--permission-mode auto` in its
     `argv`, even where no domain is allowed. Under `auto`, Claude can name hosts on a command,
     and if Claude Code's classifier approves the list, they are open to that one command. In an
     interactive session you can open one too: with a yes when Claude Code asks about a host, or
     by switching to `auto`.

     The `WebFetch` tool needs no such domain. Claude Code runs it outside the sandbox, so only
     the permission rules and mode limit what it fetches. With a `WebFetch` rule in the tracked
     `permissions.allow` or in the leaf's `--allowedTools`, the model can send what it has read,
     as part of a URL, even where no domain is open to the leaf's commands. A bare `WebFetch`
     allows every site. The harness doesn't refuse such a rule.
   - **What your shell profile sets.** A variable it exports again when Claude Code starts
     its shell is withheld only if one of that name was in the environment at launch.
   - **New names and moved directories.** The denies name what is there at launch. The leaf
     can still make a new file in the instance root, the bundle root or its own bundle, and
     move a directory above its two texts or swap a link there: a deny on any of these would
     take the texts too. So it can still change what publish pushes, with a `stack-base` it
     plants in the bundle, from which publish cuts the PR's branch, or with another directory
     in the bundle's place. And a new file in the instance root can still give your secrets
     away later: a `json.py` there is imported by the next `python -m pdca_harness.cli`
     started from that directory, ahead of `PYTHONPATH` and the standard library, outside the
     sandbox and with your environment. The Makefile starts the driver that way, and so does
     [08](08-command-reference.md); the installed `pdca` command does not. An entry another
     run makes meanwhile, a new bundle for one, is not denied either.
   - **The target's agents and skills.** With a copy of the target, Claude Code also lists
     the agents and skills that copy holds. That none of their hooks runs rests on Claude
     Code's own trust check of a new path, not on the harness.
   - **Enterprise managed settings.** Claude Code always loads them, and they can widen the
     policy. The driver neither looks for them nor can narrow them
     ([05](05-check.md#docker-backed-conformance-gates-opt-in)).
   - **macOS.** The policy is the same, but nobody has shown it to hold there. The driver
     checks nothing on that host: that the leaf is confined rests on Claude Code refusing to
     start without its sandbox.

Closing 2 to 4 for a codex, gemini or other publisher needs a policy of its own for each.

The brief is now written. State: `PLANNED`. The driver advances unattended into
the Do beat — [step 04](04-do.md).

← [02 Rehearse offline](02-rehearse-offline.md) · [Index](README.md) · next: [04 Do →](04-do.md)
