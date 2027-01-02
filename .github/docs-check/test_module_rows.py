"""Tests for the §5 module check (module_rows.py next to this file).

Each case builds a throwaway git repo from a small package and a chapter plus one change, runs
the check as a subprocess and looks for the expected problem in its output. The script is
never imported, so a missing script fails each test instead of breaking collection.

    python3 -I -m unittest discover -s .github/docs-check -v
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "module_rows.py"
PACKAGE = "template/src/pdca_harness"
CHAPTER = "docs/design/architecture/05-building-block-view.md"

HEADER = "| Target layer | Modules today (lines) | Responsibility |\n|---|---|---|\n"
ROWS = [
    "| Records | `state.py` (1,562), `brief.py` (382) | Read state; `state.EVIDENCE` says whose. |",
    "| Effects | `leaves.py` (8,254) | Run models. |",
    "| Roles | prompts inside `leaves.py`; `agents/*.md` in the template | What a leaf is told. |",
    "| Entry | `cli.py` (9), `__init__.py` (9) | The command. |",
]
PROSE = ("\n`leaves.py` grew. `tools/live/elsewhere.py` is a path, not a module.\n\n"
         "| Component | Responsibility |\n|---|---|\n| `tools/live/elsewhere.py` | Live runs. |\n")


def chapter(rows: list[str] = ROWS, prose: str = PROSE, header: str = HEADER) -> str:
    return "# 5. Building block view\n\n## 5.1 Components\n\n" + header + "\n".join(rows) + "\n" + prose


def repo(text: str | None, *extra: str, drop: str = "") -> dict[str, str]:
    names = {"state.py", "brief.py", "leaves.py", "cli.py", "__init__.py", *extra} - {drop}
    files = {f"{PACKAGE}/{n}": "" for n in names}
    files["template/tests/test_state.py"] = ""  # outside the package: needs no row
    if text is not None:
        files[CHAPTER] = text
    return files


MUST_FAIL = {
    "module without a row": (
        repo(chapter(), "bundle_watch.py"),
        f"{PACKAGE}/bundle_watch.py: no row in {CHAPTER}; add `bundle_watch.py` to the row of "
        "its target layer in the component table in §5.1"),
    "row for a module that is gone": (
        repo(chapter(), drop="brief.py"),
        f"{CHAPTER}:7: lists `brief.py`, which is not a module"),
    "module in a subpackage without a row": (
        repo(chapter(), "roles/reviewer.py"), f"{PACKAGE}/roles/reviewer.py: no row"),
    "subpackage module listed by its bare name": (
        repo(chapter(ROWS + ["| Roles | `reviewer.py` (3) | x |"]), "roles/reviewer.py"),
        f"{PACKAGE}/roles/reviewer.py: no row"),
    "module named only as a part": (
        repo(chapter([ROWS[0], *ROWS[2:]])), "leaves.py: no row"),
    "module named only in the responsibility column": (
        repo(chapter([ROWS[0], "| Effects | none | `leaves.py` runs models. |", *ROWS[2:]])),
        "leaves.py: no row"),
    "module named only in the prose": (
        repo(chapter(prose=PROSE + "\n`extra.py` is new.\n"), "extra.py"), "extra.py: no row"),
    "row in a fenced block": (
        repo(chapter(prose=f"\n````\n```\n{HEADER}| X | `extra.py` (1) | x |\n````\n"), "extra.py"),
        "extra.py: no row"),
    "row in an HTML comment": (
        repo(chapter(ROWS + ["<!-- | X | `extra.py` (1) | x | -->"]), "extra.py"),
        "extra.py: no row"),
    "prose names a module that is gone": (
        repo(chapter(prose=PROSE + "\n`integrate.py` took the bases.\n")),
        "names `integrate.py`, which is not a module"),
    "component table without its column": (
        repo(chapter(header=HEADER.replace("Modules today (lines)", "Files"))),
        "0 tables with a `Modules today` column"),
    "component table without its delimiter row": (
        repo(chapter(header=HEADER.replace("|---|---|---|\n", ""))),
        "0 tables with a `Modules today` column"),
    "delimiter row of too few cells": (
        repo(chapter(header=HEADER.replace("|---|---|---|", "|---|---|"))),
        "0 tables with a `Modules today` column"),
    "component table indented as a code block": (
        repo(chapter(["    " + r for r in ROWS],
                     header="".join(f"    {h}\n" for h in HEADER.splitlines()))),
        "0 tables with a `Modules today` column"),
    "stale name after a comment opener in code marks": (
        repo("Write `<!--` or ``<!-- ` `` to open one.\n\n" + chapter(prose="\n`gone.py` x\n")),
        "names `gone.py`, which is not a module"),
    "two component tables": (
        repo(chapter(prose=f"\n{HEADER}{ROWS[0]}\n")), "2 tables with a `Modules today` column"),
    "no chapter": (repo(None), f"{CHAPTER}: missing"),
    "no package": ({CHAPTER: chapter()}, f"{PACKAGE}: no tracked module here"),
}

MUST_PASS = {
    "every module has a row": repo(chapter()),
    "line counts are not checked": repo(chapter([r.replace("382", "1") for r in ROWS])),
    "no line count at all": repo(chapter([r.replace(" (382)", "") for r in ROWS])),
    "second row of a layer": repo(
        chapter(ROWS + ["| Records | `extra.py` (12 at `abc1234`) | More. |"]), "extra.py"),
    "module in a subpackage": repo(
        chapter(ROWS + ["| Roles | `roles/reviewer.py` (3) | x |"]), "roles/reviewer.py"),
    "aligned columns, no closing pipe": repo(
        chapter(header=HEADER.replace("|---|---|---|", "| :--- | --- | ---:"))),
    "a comment opener in code marks before the table": repo("Write `<!--`.\n\n" + chapter()),
    "a comment before the table": repo("<!-- draft\n| `gone.py` | -->\n" + chapter()),
    "file that is no Python module": repo(chapter(), "data.json"),
}


class ModuleRows(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.env = {**os.environ, "HOME": str(self.tmp), "GIT_CONFIG_NOSYSTEM": "1"}
        self.count = 0

    def check(self, files: dict[str, str], *delete: str) -> subprocess.CompletedProcess[str]:
        self.count += 1
        root = self.tmp / f"repo{self.count}"
        root.mkdir()

        def run(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(args, cwd=root, capture_output=True, text=True,
                                  env=self.env, timeout=60)

        run("git", "init", "-q").check_returncode()
        for name, body in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        run("git", "add", "-A").check_returncode()
        for name in delete:
            (root / name).unlink()
        return run(sys.executable, "-I", str(SCRIPT))

    def test_problem_fails_and_is_named(self) -> None:
        for name, (files, expected) in MUST_FAIL.items():
            with self.subTest(name):
                result = self.check(files)
                out = result.stdout + result.stderr
                self.assertEqual(result.returncode, 1, out)
                self.assertIn(expected, result.stdout, out)

    def test_complete_table_passes(self) -> None:
        for name, files in MUST_PASS.items():
            with self.subTest(name):
                result = self.check(files)
                out = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, out)
                self.assertIn(" 0 problems", result.stdout, out)

    def test_a_module_deleted_but_not_staged_is_gone(self) -> None:
        result = self.check(repo(chapter()), f"{PACKAGE}/brief.py")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("lists `brief.py`, which is not a module", result.stdout)


if __name__ == "__main__":
    unittest.main()
