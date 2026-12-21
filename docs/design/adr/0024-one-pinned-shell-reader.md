---
created: 21.12.2026
type: adr
status: Accepted
decided: 2026-11-14
supersedes: 0008
tags:
  - adr
  - security
  - deployment
---
# 0024. The driver stays stdlib-only, with one exactly pinned exception: bashwalker, the STOP guard's shell reader

## Context

ADR-0008 keeps the driver to the Python standard library: `dependencies = []` in
`template/pyproject.toml.jinja`. The STOP guard (`.claude/hooks/builder_guard.py`, and the
`gh` shim that runs it for the other families) is what makes the block on marking a pull
request ready or merging it mechanical (ADR-0004). It judges a Bash command line, so it must
read that line as bash does: words, quoting, separators, wrappers, assignments and
substitutions. Today it does so with regular expressions, and it misreads lines both ways:
`gh pr comment 5 --body 'x; gh pr merge 5'` is blocked, and `FOO=1 gh pr merge 5` is
allowed.

Five build rounds of #898 wrote that reader by hand, and each round was refuted by a line it
misread. A bash reader correct to the bar the guard needs cannot be written by hand and kept
correct by this project.

bashwalker (getwyrd/bashwalker, Apache-2.0, on PyPI) reads a line with tree-sitter-bash into
facts about each simple command. It marks what the grammar may misread as `untrusted`, and
it raises `ParseRefused` on what it cannot prove. Release 0.2.1 pins `tree-sitter==0.27.0`
and `tree-sitter-bash==0.25.1` itself and requires Python 3.11, the template's floor.

A guard that cannot load its reader must not switch itself off. Claude Code reads every
PreToolUse exit other than 2 as "allow", so a hook that dies on an `ImportError` lets the
command through.

## Decision

The driver stays stdlib-only, with ONE named exception: `bashwalker==0.2.1`, pinned exactly
in `template/pyproject.toml.jinja` and installed from PyPI into the instance's environment.
It is the reader behind the STOP guard and nothing else. Any other dependency needs an ADR of
its own.

- **The hook is the only reader.** The driver never imports bashwalker or tree-sitter. It
  asks `importlib.util.find_spec("bashwalker")` once per process and, on a hit, names its own
  interpreter to every leaf it spawns in `PDCA_GUARD_PYTHON`.
- **No verdict without the parser.** The hook judges only in a process that has imported
  bashwalker. Started by a Python that lacks it, the hook re-runs itself once, isolated
  (`-I`), under the first of these that exists: `$PDCA_GUARD_PYTHON`, the instance root's
  `.venv`, then the `.venv` under `$CLAUDE_PROJECT_DIR`. When no Python in reach has the
  parser, it blocks every line that names `gh` and allows the rest. It exits nothing but 0 or
  2.
- **The rules do not change here.** #957 delivers the dependency and makes the guard require
  it; what the guard blocks is unchanged. #898 switches the guard's reading to `walk()`,
  together with its allow-list.

## Consequences

An instance must install its environment (`make install`, or `scripts/install.ps1` on
Windows) before its builder or publisher can run `gh`. An instance upgraded to this release
that skips that step has every `gh` call of those leaves blocked until it runs it. The guard
costs one interpreter start more per Bash call whenever the Python that starts it lacks the
parser, as the system `python3` of the stock hook command does.

The suites keep running without the dependency: a test cell that needs the parser skips,
naming it, under an interpreter that cannot import it. The gates' `.venv` and CI install the
pin, so there every cell runs. `render-check.yml` installs the same pin as the template, and
`tests/test_workflows.py` holds the two equal.

Everything else ADR-0008 decided holds: Python ≥ 3.11, external tools invoked as subprocesses
and checked by `pdca doctor`, anything a library would give written by hand, and the docs site
renderer under `docs/publishing/` outside the driver with its own pinned packages. Reversing
this decision means giving the guard back a hand-written reader, which is what #898's five
rounds refuted.
