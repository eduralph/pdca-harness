#!/usr/bin/env python3
"""Check that architecture §5 has a row for every module of the package. Stdlib only.

Run from inside any git checkout (a worktree is fine; only `git` is used):

    python3 -I .github/docs-check/module_rows.py

It compares the tracked `*.py` files under template/src/pdca_harness/ with
docs/design/architecture/05-building-block-view.md and reports, as `file: message`:

- a module that the component table (§5.1, the table with a `Modules today` column) does not
  list. A module is listed where its name in code marks starts an entry of that column: an
  entry such as "prompts inside `leaves.py`" is about a part of a module and lists nothing. A
  module in a subpackage is listed by its path below the package (`roles/reviewer.py`);
- a module that the table lists, or a bare `name.py` in code marks anywhere else in the
  chapter, that does not exist. A name with a directory outside the table is a path in the
  repository, not a module, and is left to the reader;
- a chapter, a component table or a package that is not where this check looks for it.

Only membership is checked. Line counts drift by design, and whether a module sits in the
right layer is a reviewer's question.

Exit status: 0 = consistent, 1 = problems (listed on stdout), 2 = git error.
"""

from __future__ import annotations

import posixpath
import re
import subprocess
import sys

PACKAGE = "template/src/pdca_harness"
CHAPTER = "docs/design/architecture/05-building-block-view.md"
COLUMN = "modules today"  # how the header of the column that lists the modules begins
TABLE = "the component table in §5.1 (column `Modules today`)"
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
ENTRY_RE = re.compile(r"(?:^|[,;])\s*`([\w./-]+\.py)`")
BARE_RE = re.compile(r"`(\w+\.py)`")
TEXT_RE = re.compile(r"(?:(`+)(?!`).*?(?<!`)\1(?!`)|`+|(?!<!--)[^`])*")
ROW_RE = re.compile(r" {0,3}\|")  # indented further, it is a code block
DELIMITER_RE = re.compile(r":?-+:?")
CELL_RE = re.compile(r"(?<!\\)\|")


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout


def visible(text: str) -> list[str]:
    """The lines of `text`, those in a fenced block or an HTML comment blanked."""
    lines = []
    fence = ""
    comment = False
    for line in text.split("\n"):
        if fence:
            m = FENCE_RE.match(line)
            if m and m[1].startswith(fence) and not m[2].strip():
                fence = ""
            lines.append("")
            continue
        out = ""
        while line:
            if comment:
                _, end, line = line.partition("-->")
                comment = not end
            else:
                m = TEXT_RE.match(line)  # up to a comment that opens outside a code span
                out += m[0]
                line = line[m.end():]
                comment = bool(line)
                line = line[4:]
        m = FENCE_RE.match(out)
        if m and not (m[1][0] == "`" and "`" in m[2]):
            fence = m[1]
            out = ""
        lines.append(out)
    return lines


def cells(line: str) -> list[str]:
    """The cells of a table row that starts with a pipe; the closing pipe is optional."""
    row = [c.strip() for c in CELL_RE.split(line.strip())[1:]]
    return row[:-1] if row and not row[-1] else row


def component_tables(lines: list[str]) -> list[list[tuple[int, str]]]:
    """(line, text of the modules column) for the rows of each table that has the column.

    A header without a delimiter row of as many cells below it is no table: it renders as text.
    """
    tables = []
    rows: list[tuple[int, str]] | None = None
    column = -1
    in_table = False
    for n, line in enumerate(lines, 1):
        if not ROW_RE.match(line):
            in_table = False
            rows = None
            continue
        row = cells(line)
        if not in_table:
            in_table = True
            column = next((i for i, c in enumerate(row) if c.lower().startswith(COLUMN)), -1)
            below = cells(lines[n]) if n < len(lines) and ROW_RE.match(lines[n]) else []
            if column >= 0 and len(below) == len(row) and all(map(DELIMITER_RE.fullmatch, below)):
                rows = []
                tables.append(rows)
        elif rows is not None and column < len(row):
            rows.append((n, row[column]))
    return tables


def check(chapter: str, modules: set[str]) -> list[str]:
    """The problems of the chapter's text against the package's module paths."""
    lines = visible(chapter)
    tables = component_tables(lines)
    if len(tables) != 1:
        return [f"{CHAPTER}: {len(tables)} tables with a `Modules today` column, expected one: "
                "the component table in §5.1"]
    problems = []
    listed: dict[str, int] = {}
    for n, cell in tables[0]:
        for name in ENTRY_RE.findall(cell):
            listed.setdefault(name, n)
    for name in sorted(modules - listed.keys()):
        problems.append(f"{PACKAGE}/{name}: no row in {CHAPTER}; add `{name}` to the row of its "
                        f"target layer in {TABLE}")
    for name, n in sorted(listed.items()):
        if name not in modules:
            problems.append(f"{CHAPTER}:{n}: lists `{name}`, which is not a module under "
                            f"{PACKAGE}/; remove it from {TABLE}")
    known = {posixpath.basename(m) for m in modules}
    for n, line in enumerate(lines, 1):
        for name in sorted(set(BARE_RE.findall(line))):
            if name not in known and listed.get(name) != n:
                problems.append(f"{CHAPTER}:{n}: names `{name}`, which is not a module under "
                                f"{PACKAGE}/")
    return problems


def main() -> int:
    try:
        root = git("rev-parse", "--show-toplevel").strip()
        tracked = [p for p in git("-C", root, "ls-files", "-z").split("\0") if p]
        deleted = set(git("-C", root, "ls-files", "-z", "--deleted").split("\0"))
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"module_rows: git failed: {exc}", file=sys.stderr)
        return 2
    modules = {p[len(PACKAGE) + 1:] for p in tracked
               if p.startswith(f"{PACKAGE}/") and p.endswith(".py") and p not in deleted}
    if not modules:
        problems = [f"{PACKAGE}: no tracked module here; has the package moved?"]
    elif CHAPTER not in tracked or CHAPTER in deleted:
        problems = [f"{CHAPTER}: missing; it maps every module to its target layer"]
    else:
        with open(posixpath.join(root, CHAPTER), encoding="utf-8") as fh:
            problems = check(fh.read(), modules)
    for line in problems:
        print(line)
    print(f"module_rows: {len(modules)} modules, {len(problems)} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
