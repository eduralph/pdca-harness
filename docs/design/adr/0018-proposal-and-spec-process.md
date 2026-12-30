---
created: 29.10.2026 22:21
type: adr
status: Proposed
tags:
  - adr
  - process
  - proposals
  - specs
---
# 0018. Proposal and specification process, lifecycle, and immutability

## Where this stands

In force since 2026-10-29. `docs-immutability`, a required check on `main` and the release
branches, reads `status:` from the pull request's base and rejects a change, deletion or
rename of an ADR that is not `Proposed` and of a proposal or spec that is not `draft`
(`.github/workflows/docs-immutability.yml`).

- **Proposals.** 0001, 0002 and 0007 are frozen as `accepted`; the others are drafts.
- **Specs.** One spec exists, `bug-record/v1`, and it is a draft. No spec is `stable`, so
  the rules for stable specs and their conformance vectors have not been exercised.
- **Not in force.** `implemented` and `withdrawn` for a proposal that is already accepted:
  the check does not allow that edit (the **[OPEN]** item under Consequences). Nothing
  compares the proposal index or the spec index with the files, as `docs-check` does for
  the ADR index.

## Context

ADR-0001 defines the process for ADRs only. Proposals and specifications need their own,
because they carry review history, implementation scope, compatibility contracts or
conformance requirements, and an accepted plan or a stable contract that can still be
edited in place is not a reliable record.

The classes still differ: the architecture overview is living and changes with the system;
ADRs are historical decisions; proposals are accepted implementation plans; specifications
are normative compatibility contracts.

## Decision

Proposals and specifications use YAML frontmatter as their lifecycle source of truth, as
ADRs do. Their accepted or stable states are frozen and change by supersession, replacement
or a new version, never by rewriting the file.

### Proposals

Proposals live in `docs/design/proposals/`, named `NNNN-kebab-title.md` with a number that is
never reused. Drafts live in `draft/`; accepted, implemented, superseded or withdrawn
proposals live in `accepted/`. Valid `status:` values:

- **draft**: a working proposal; edit freely.
- **accepted**: ratified as the plan of record. The file moves from `draft/` to `accepted/`
  and `status:` becomes `accepted` in the same change.
- **implemented**: the scoped work has landed. Terminal.
- **superseded**: a later proposal replaces it (ADR-0019).
- **withdrawn**: explicitly abandoned. Terminal.

After a proposal leaves `draft`, its body is not rewritten. If the plan changes materially,
write a new proposal that supersedes or rescopes it. Small implementation facts go in the
living architecture or in code comments. What was decided differently at acceptance, and
what has changed since, is recorded in the proposal index (`proposals/README.md`,
"Decisions taken at acceptance" and "Changes since acceptance").

### Specifications

Specifications live in `docs/design/specs/<domain>/v<N>.md` and use
`../templates/spec.md`. Valid `status:` values:

- **draft**: under development; edit freely; must carry an instability marker.
- **stable**: a ratified contract for its `version:`. `status:` and `stability:` both
  become `stable` in the same change.
- **superseded**: a later version or spec replaces it (ADR-0019).
- **withdrawn**: abandoned before it became stable.

Any normative change to a stable spec (fields, wire behavior, bytes on disk, compatibility
guarantees, required errors, reader or writer behavior) needs a new version or a
superseding spec. Conformance vectors under a version directory are part of that spec:
changing, deleting or adding one for a stable version is a spec change.

The quality-cycle model under `template/PCDA/` is not under this lifecycle. It is vendored
into every rendered project, its files carry `status: active`, and it changes in the pull
request that changes the behaviour it describes; its overview lists the changes per
release. The spec index points to it and says so.

### CI enforcement

`docs-immutability` covers ADRs, proposals and specs with one rule: it reads `status:` from
the pull request's base, lets draft/Proposed documents be edited or ratified, allows new
documents and index/README edits, and rejects modifying, deleting or renaming anything
already accepted, implemented, stable, superseded or withdrawn. The one exception is the
supersession stamp in ADR-0019.

Three details of the check as it runs:

- It reads the whole value after `status:`, so that line carries no comment.
- Under `specs/`, a page whose frontmatter says `type: index` is an index. Every other file
  there takes the status of its spec; a conformance asset takes that of the spec of its
  version directory.
- A document with no YAML frontmatter is outside the check until it has one.

## Consequences

- Accepted proposals and stable specs are records people can rely on.
- Changes after acceptance need a new document, a small and intended cost.
- One CI check covers all three ratified classes.

Left open:

- **[OPEN]** How `implemented` and `withdrawn` are recorded for a proposal that is already
  `accepted`. Both are named above as later states of an accepted proposal, but the check
  allows one edit to an accepted document, the supersession stamp of ADR-0019, so neither
  can be written into the file. Either the check allows these two status changes as it
  allows the stamp, or they are recorded in `proposals/README.md` only, as the index already
  does for decisions taken at acceptance.
