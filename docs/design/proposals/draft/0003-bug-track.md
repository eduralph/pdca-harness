---
created: 31.10.2026 18:45
type: proposal
status: draft
author: Eduard Ralph
tracking-issue: https://github.com/eduralph/pdca-harness/issues/850
tags:
  - proposal
  - triage
  - security
---
# Proposal: Bug track — implementation plan

> Enhancement proposals (KEP/RFC-style) are how larger changes and milestone plans are
> proposed. Move this file from `draft/` to `accepted/` when accepted; an accepted proposal
> is never edited — a later proposal supersedes it, recorded in `../proposals/README.md`.
> If a decision is foundational rather than a change, it may instead warrant an ADR.

Code references are to `main` @ `02a45db`.

## Motivation

ADR-0020 decides what the bug track does, ADR-0021 where its jobs run and what the driver
holds, and the `bug-record/v1` spec what passes between its stages. None of them says in
which order to build it, what can ship before the migration steps it depends on (the
`LeafRunner` seam, step 2, #711; the grouped bundle layout, #856), or how to know each part
works. This proposal does.

The order follows three rules. Nothing that runs a leaf on stranger-shaped input ships
before it can run in a container on a runner that holds no credential. No verdict is
produced anywhere but in a verify container, from the first day a verdict exists. And the
track meets real public issues only after it has run on inputs nobody outside wrote: an
instance's own failing simulation seeds.

## Design

Four phases. Each ends with something an instance can turn on. ADR-0020, ADR-0021 and the
spec (as draft) must be Accepted before phase 1 starts; phase 0 may proceed while they are
Proposed, because nothing in it executes a stranger's code. Whether that gate can be met as
written is open (open question "The phase gate"), and so is how much of the plan waits for
the proposals that would replace parts of ADR-0021 (open question "ADR-0021 as written").

### Phase 0 — record, intake and the driver container (no runner)

1. **Triage mark.** ADR-0017's bot sets a visible label for a possible undisclosed
   vulnerability (#852). That bot runs on this repository only (open question "Triage on
   the target").
2. **Bug record module.** A stdlib-only reader, validator and writer for `bug-record/v1`
   (ADR-0024): structure, ownership, leaf-output files, sanitization of summary and
   questions, and the detached HMAC. Its tests run the spec's conformance vectors.
3. **Configuration.** The `pdca.toml` keys of the track: on/off, poll schedule, per-batch
   limit, `track:go` required or not, job limit, intake cutoff and lifetime, `runs`,
   attempts, test directories, the runner command per test kind, protected paths,
   supported releases, the fix direction (main first or release first, ADR-0020 section 4),
   the area list and the byte limit at which issue text is cut (spec §3 and §2), the
   redaction list, the MAC key's location. They move behind the
   `Policy` protocol when step 5 (#714) lands.
4. **`doctor` checks.** Private vulnerability reporting enabled on the target repository;
   `job_limit ≤ lifetime − intake_cutoff`; the `track:*` labels present; the MAC key present
   and readable only by the driver's user.
5. **Poll and batch commands.** Eligibility (labels, `track:go`, the vulnerability mark,
   `track:paused`), label state, the per-batch limit, job claims under `process/` with
   leases, reclaiming and retry counting (ADR-0020 §2, §11, §12). In this phase a batch
   runs Summarize only, on the driver's host, since Summarize executes nothing; it moves
   to the runner in phase 1. The harness has no sandbox of its own to put that leaf in:
   what confines a Check leaf today is the leaf CLI's own sandbox, set up through seeded
   settings or argv (`template/src/pdca_harness/leaf_confine.py`), and it confines the
   commands a leaf runs, so it adds nothing for a leaf with no tools. Whether Summarize
   may run there at all in this phase is open (open question "Summarize in phase 0").
6. **Summarize.** A role (data, per ADR-0011 once it exists; a prompt file until then)
   with no tools beyond the issue text it is given. Output through `summarize.out.json`
   only.
7. **Bundles.** The README renderer, the allowlist, the redaction check, the record and
   MAC beside the bundle, under the grouped layout once #856 lands and under `results/`
   before.
8. **Driver image.** `deploy/driver/` rendered into instances: a container image of the
   rendered instance plus the driver, started by a schedule, reporting back by webhook. No
   leaf runs in it, which item 5 does not yet square with (open question "Summarize in
   phase 0").

At the end of phase 0 an instance can run the poller in its driver container and get a
sanitized, MAC-protected record and a readable README for each eligible bug, and nothing
else.

### Phase 1 — reproduction and verification on the runner (after step 2, #711)

1. **Runner backend.** The one-runner-per-batch `LeafRunner` of ADR-0021 for Google Cloud,
   talking to the provider through `gcloud`; the reference infrastructure in
   `deploy/bug-track/gcp/`; the runner image (Packer) with the job agent, gVisor and
   rootless Podman; the dependency-cache job on the target's `main`. This is ADR-0021 as it
   stands (open question "ADR-0021 as written").
2. **Job kinds.** Produce containers (gVisor, egress to the model endpoint only) and verify
   containers (plain, no network, `git archive` export, fresh tree per run); the fixed
   member list of result bundles and the driver's filtered extraction.
3. **Reproduce.** The role, on the runner; the test-directory rule; the driver takes the
   test bytes by hash.
4. **Verify.** The verify job for the red leg: `runs` per candidate ref, the
   red / green / flaky rule, the `PDCA-FAILURE-AT:` marker and its parser, `check-gates.json`
   and counts written by the driver (ADR-0020 §9, ADR-0021 §1).
5. **Candidate refs.** `main` and declared release branches, plus the validated reported
   version as a verify-only input; bisection within one job limit; the target decision
   (§4).
6. **Links and answers.** Signature links between open tracks; the reporter-answer loop
   with its attempt limit; the taint rule for a batch with an anomaly.
7. **Summarize moves to the runner.**

At the end of phase 1 every eligible bug has a verified red test or a verified reason it
has none, a target ref and a routing decision, and the bundle pull request opens with the
test only (ADR-0020 §7); no fix is built yet. The bundle pull request itself is item 3 of
phase 2 (open question "The bundle pull request in phase 1").

### Phase 2 — the fix, the bundle pull request and publish

1. **Fix.** The builder as a produce job with the record and the test; the diff taken by
   hash; verify of base plus diff, green on every run; the test-file-unchanged rule as an
   unverifiable C4 row.
2. **Review.** The reviewer as a produce job adjudicating from the verify log (#403 path),
   no re-execution.
3. **Bundle pull request.** Branch `bug/<n>` on the pdca repository, the body rendered from
   the record (description, impact, verdicts, findings, §6 checklist), the required check
   that reads the record and the checklist; `Outcome: accepted` and `rejected` written by
   the driver from the pull request's state at the next batch.
4. **Publish as code.** Apply the recorded diff to the recorded base, write the recorded
   test's bytes at its path (hash checked against the record) so the published tree is the
   verified one, commit both with the publisher leaf's text, push `bugfix/<n>` (a
   backport: `bugfix/<n>-r<X.Y>`), open the draft pull request on the target;
   `pdca try` refused for bug bundles. Publish runs in the driver container or, by
   configuration, only from a maintainer's checkout.
5. **Backports.** One cycle per supported release branch, with the same test, published
   with it, id `issue_<n>-r<X.Y>` and branch `bugfix/<n>-r<X.Y>` for `release/X.Y`. An
   instance can set release first instead (ADR-0020 section 4): the release cycle comes first
   and merges forward to `main`, with the same ids and branches.
6. **Delegation.** `track:needs-plan` on budget exhaustion and on protected paths; the
   bundle pull request with the test only.

### Phase 3 — pilot and widening

1. **Internal sources only.** On getwyrd/wyrd-pdca, the track takes only failing tests from
   the instance's own scheduled runs (`source.kind` `"scheduled-run"`): no stranger wrote
   any of the input. Cold and warm build times are measured here, before the job limit is
   treated as a budget. No earlier phase builds this intake (open question "The
   scheduled-run intake").
2. **Public issues, `track:go` required.** The poller is opened to public issues the
   maintainer has marked, with automatic Fix allowed only outside protected paths.
3. **Review.** After the first 20 bugs, or two months, whichever comes first, the telemetry
   of ADR-0020 §13 is reviewed: reproduction rate, flaky and linked counts, bundle pull
   requests merged and closed, reverts, delegations, runner hours. Budgets, `runs`, the
   protected list and whether `track:go` stays are decided from it.

Once the pattern holds on Wyrd, other instances turn the track on through `copier update`
and their own configuration.

## Alternatives considered

- **Build the whole track before shipping any of it.** Rejected: phase 0 alone gives
  readable, safe bug records and exercises the poller, the labels and the recording rules
  on real issues with nothing executing.
- **Run Reproduce or Verify on the driver's host until step 2 lands.** Rejected: it would
  run stranger-shaped code where credentials live, which ADR-0021 exists to prevent.
- **Pilot on public issues directly.** Rejected: the first runs should test the machinery,
  not the sanitization, on inputs that are hostile by assumption.
- **Let bug cycles take precedence over milestone waves.** Rejected: the milestone carries
  the planned work. A bug cycle whose published pull request conflicts with `main` goes
  back to the track for a re-verify on the new base in the next batch; it never holds up a
  wave.
- **A separate repository for the track.** Rejected for now: the track reuses the harness's
  roles, gates, records and publish, and a second repository with its own governance and
  release cadence would cost more than the seam it would buy. The provider adapter and the
  driver image keep the parts an outside repository would want portable.

## Graduation criteria

- **Phase 0.** The record module passes every conformance vector (valid, invalid,
  sanitization, integrity), in the offline suite and in CI. The poller's tests cover:
  skipped issues (marked, paused, `needs-triage`, no priority, no `track:go`), the
  per-batch limit, and a batch killed mid-run that resumes without starting a stage twice
  (quality scenario Q4). The bundle tests show that a file outside the allowlist, and a
  planted secret or internal identifier, block a commit with a NEEDS-HUMAN item. The
  driver image builds from a rendered instance and runs a batch against a stub tracker.
- **Phase 1.** On the runner: a produce job that exits without its output file fails the
  stage (Q7); a result bundle with an unexpected member is refused; a job that attempts a
  connection outside the allowlist taints the batch; a test that reads refs sees none
  (`git archive` export); a flaky test is classified flaky, not red; a shared signature
  links and does not stop; runner tokens and hours are recorded per job (Q6); a runner is
  deleted at its lifetime whether or not the driver is alive.
- **Phase 2.** A diff that edits the test file yields an unverifiable C4 row, not a pass; a
  forged `check-gates.json` inside a produce container has no effect on the recorded
  verdict (#854); the required check on a bundle pull request stays red with one unticked
  §6 item (Q2); merging writes `accepted` and closing writes `rejected` (Q1); publish pushes
  exactly the recorded bytes; `pdca try` on a bug bundle is refused; a Fix exceeding its
  limit opens the bundle pull request with `track:needs-plan`.
- **Phase 3.** The review above is done and its adjustments recorded in an Act report.

Done means all four phases graduated, the spec stamped stable, and the living architecture
updated: §5 building blocks, §7 deployment (the driver container and the runner backend),
§8.10 security (the path from an issue to a container, and the produce / verify / decide
rule), §11 risks, and the glossary (bug track, bug record, batch, runner, workflow host).

## Security impact

The track adds one untrusted input path: issue text from anyone, reaching the harness on a
schedule rather than when a maintainer picks an issue. Architecture §8.10 already treats
tracker text as hostile. What keeps it contained is decided in ADR-0020 (record-only
downstream, `track:go`, protected paths, vulnerabilities kept out, the bundle pull request
as the accept), ADR-0021 (produce / verify / decide, credential-free containers, a driver
container with scoped credentials) and the spec (ownership, sanitization as hygiene, MAC).
Three weaknesses of the ordinary cycle that the track would otherwise inherit were filed
against the harness independently, and 0.60 and 0.61 closed them. The publisher leaf now
works on a copy of the target with no remote, without the forge and git variables (#853).
What a builder writes into the bundle is refused or ignored, and a gate row whose command
touches evidence voids the run (#854). A claude or codex reviewer's re-run is sandboxed and
denied the credential locations (#855). Still open for ordinary cycles: bundle evidence has no
lasting provenance (#1287), the interactive leaves have no OS sandbox (#551), and a
gemini, antigravity or custom-family Check leaf is not confined (#982).
The repository has no separate threat-model file; §8.10 is updated in phase 2, when the
path exists.

## Backward compatibility

- **Existing data.** None: bug bundles are new bundles; existing bundles are untouched.
- **Configuration.** The track is off unless an instance turns it on; all new keys have
  defaults that keep it off.
- **Instances.** Delivered through `copier update`. Instances that do not use the track see
  new, unused configuration keys, commands and a `deploy/driver/` directory, nothing else.
- **Records across upgrades.** A record written by one driver release is read or refused by
  the next per the spec's versioning rules, so a track open across an update either
  finishes or stops with a NEEDS-HUMAN item.
- **Accept path.** For bug bundles the accept is the bundle pull request's merge; `pdca
  signoff` keeps working on them and on every other bundle as today.

## Open questions

- **[OPEN]** Whether phase 0 waits for step 1 (#712) and #856, so that bug bundles use the
  bundle-format records and the grouped layout from the start, or ships first and migrates.
- **[OPEN]** Where the MAC key lives in the driver container and how it is rotated, beyond
  "readable only by the driver's user".
- **[OPEN]** Whether the phase-3 thresholds (20 bugs, two months) suit instances with far
  fewer bug reports than Wyrd.
- **[OPEN]** Whether the required check on the bundle pull request is a workflow in the
  pdca repository that reads the branch, or a status the driver posts (ADR-0020 open item).
- **[OPEN]** **The accept and C6.** ADR-0020 §7 makes the merge of the bundle pull request
  the §9 decision and lets a required check stand in for the C6 guard. ADR-0004's guard
  reads the open rows of §6 in `SUMMARY.md`, whereas the maintainer ticks a checklist in
  the pull request body, the record has no member for §6 items (spec §1), and spec §10
  forbids reading state back from rendered Markdown. Phase 2's criteria test that the
  check stays red; they do not say what the driver records when a pull request is merged
  with an item unticked, or how `doctor` knows the check is required on the pdca
  repository.
- **[OPEN]** **The phase gate.** The gate before phase 1 asks for ADR-0020 and ADR-0021 to
  be Accepted. An ADR is accepted only when no **[OPEN]** item is left (ADR index, step 6),
  and ADR-0021 leaves the model-key gateway to the pilot's spend data (§3), which phase 3
  produces, and the seam's contract to ADR-0010 (§5), which step 2 (#711) writes. The spec
  has no Accepted state either: ADR-0018 gives it draft and stable, and this plan stamps
  it stable only when all four phases are done. Either the gate names another condition,
  or those open items are settled or moved before phase 1.
- **[OPEN]** **ADR-0021 as written.** This plan builds on ADR-0021 as it stands: one
  runner per batch, the taint rule, the driver container with a deploy key. Proposal 0005
  (draft) replaces the runner with one job VM per job on a dedicated job host, drops the
  taint rule, adds a collect margin to the `doctor` inequality and leaves open where the
  driver runs; it asks for phase 1 of this plan to be rewritten before it starts. Proposal
  0006 (draft) replaces the deploy key with tokens from a minter. Phase 0 items 4 and 8
  and phase 2 item 4 rest on the same decisions, so which items of this plan wait for
  them is open.
- **[OPEN]** **Summarize in phase 0.** Phase 0 runs Summarize on the driver's host for
  every eligible issue, and eligible issues are public ones a stranger wrote. That is
  against two of this plan's own rules (no leaf on stranger-shaped input before it can run
  in a container that holds no credential; real public issues only after inputs nobody
  outside wrote), against ADR-0021 §4 (the driver container runs no leaf, and its
  credential table has no model credential) and against item 8 of the phase. Either
  phase 0 stops before Summarize, or runs it on the instance's own inputs only, or the
  rules state the exception and what holds a tool-less leaf next to the driver's
  credentials.
- **[OPEN]** **The scheduled-run intake.** Phase 3 starts on `source.kind`
  `"scheduled-run"` only, but no item of phases 0 to 2 builds that intake: the poll of
  phase 0 lists issues. ADR-0020 §2 speaks of issues filed by the instance's own scheduled
  runs, while spec §2 requires `issue` to be `null` for that kind and identifies it by
  `run`. ADR-0020 §1 has such failures enter at stage 4, and the spec names only the
  Summarize and Reproduce leaves as writers of the mandatory `summary` and
  `reproduction.test` (§1, §7), so who writes them for a scheduled run is undecided. A
  pilot on this path also never runs Summarize or Reproduce, so those two stages would
  first run on public issues.
- **[OPEN]** **Triage on the target.** Eligibility needs a `priority:*` label, and the
  vulnerability filter needs the mark of #852; ADR-0017's triage sets both. That bot is
  tooling of this repository (`.github/triage/`, `.github/workflows/triage-priority.yml`).
  The template renders one workflow, `template/.github/workflows/check-gates.yml.jinja`,
  and the issues the track reads are on the target repository, which is not rendered at
  all. Who runs triage on a target, and with which credential, is undecided; ADR-0020's
  open item on Summarize and the classification touches it.
- **[OPEN]** **The bundle pull request in phase 1.** Phase 1 ends with the bundle pull
  request opened with the test only, but the bundle pull request, its body and its
  required check are item 3 of phase 2, and delegation (item 6 there) lists the test-only
  pull request again. Phase 1's graduation criteria do not mention it. Either that item
  moves to phase 1, or phase 1 ends with the test recorded in the bundle and no pull
  request.
