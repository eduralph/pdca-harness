---
created: 15.10.2026
type: architecture
status: living
tags:
  - architecture
---
# 7. Deployment view

> Living document. Where the harness runs. Open questions are marked **[OPEN]** inline.

## 7.1 What the user gets

`copier copy gh:eduralph/pdca-harness <dir>` renders an instance: the driver under `src/`,
`pdca.toml`, `docs/INTEGRATION.md`, agent prompts and hooks under `.claude/` and `agents/`,
the vendored model spec under `PCDA/`, gate script scaffolds under `engine/`, a secret guard
(`.secret-guard/`) that keeps Claude Code's local settings out of commits, and the offline
tests. `make install` installs the `<instance>` CLI; `copier update` brings later releases.

A running instance also owns two things outside its own tree: per-lane git worktrees of the
target, and `<instance>.pdca-do/` beside the instance root, where each Do's output directory
lives until the driver has copied its files in.

On a Linux host that restricts unprivileged user namespaces (Ubuntu 24.04 and later), a
sandboxed Claude leaf cannot start a shell. `sudo make sandbox-install` is the one-time,
opt-in fix; `pdca doctor` says beforehand whether the sandbox can start, and whether a
reviewer's sandbox is weaker than the harness's own (#950, #917).

Known instances: getwyrd/wyrd-pdca, eduralph/pdca-pdca (develops the harness itself),
Ralphovi/autobook-pdca and eduralph/nl-shell-pdca. Instances are not pinned to a template
version (ADR-0016).

**Releases.** A version is a tag `vX.Y.0`; `release/X.Y` carries its patch tags. A release may
start as candidates `vX.Y.0-rcN`, cut from `release/X.Y`, which `copier update` treats as
pre-releases and skips unless asked (`--vcs-ref`).

**[OPEN]** Instance behaviour that the template does not parameterize has no supported home;
wyrd carries local patches to `src/` that `copier update` overwrites. Milestone 0.61.1
upstreams the ones proven there since its v0.59.0 render, and step 5 adds `pdca_ext/` (#714).

## 7.2 Test matrix

| Suite | Command | Where it runs |
|---|---|---|
| Offline driver suite | `cd template && PYTHONPATH=src python3 -m unittest discover -s tests` | Locally and in every instance's CI |
| Root template suite (render + `copier update` from the prior release on the same line) | `python3 -m tests.run_root_suite` | `.github/workflows/render-check.yml` |
| Workflow rules (pinned actions, no persisted credentials, least permissions) | `python3 -m unittest tests.test_workflows` | `render-check.yml` |
| Docs lint, site link check, relative links and the ADR index | `lint_docs.py`, `render_site.py --check`, `.github/docs-check/` | `.github/workflows/docs-check.yml` |
| Frozen design documents are not edited | — | `.github/workflows/docs-immutability.yml` |
| The countable exit gates of the migration ([§9.4](09-build-order-and-roadmap.md#94-the-migration)), against a baseline that may only get better | `python3 -m unittest tests.test_exit_gates` | `render-check.yml` |
| PR has a linked issue | — | `.github/workflows/require-linked-issue.yml` |
| Every commit is signed off | — | `.github/workflows/dco.yml` |
| Stack mode on real GitHub | `python3 tools/live/stack_mode_live.py …` | By hand, on the private sandbox repository; never in CI |

`main` and the release branches require `require-linked-issue`, `docs-check`, `dco` and
`docs-immutability` (`.github/required-checks.txt`). `render-check` runs on every pull
request and on every push to those branches, but is not in that list, so a red root suite
does not block a merge by itself. Scorecard and Dependabot run beside them, and new issues
are triaged automatically (ADR-0017, proposed).

## 7.3 Development environment

Harness changes are made through the pdca-pdca instance: `pdca-pdca flow <ids>` plans, builds,
checks and publishes draft PRs against eduralph/pdca-harness. Python 3.11+, `git`, `gh`, and
the model CLIs configured in its `pdca.toml`.
