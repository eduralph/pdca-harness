"""Template-repo test: docs 04 tells an operator how a permission mode is checked (#1138).

docs/04-do.md, section "Where the claude builder runs", must list the accepted
`--permission-mode` values ending `plan`, `dontAsk` or `auto`, and carry a
"Checking a permission mode by hand" subsection that names the live probe runner and what
it checks. The runner it names must exist in template/tests/test_builder_sandbox_claude.py.

It lives here, beside the renderer whose parser it uses, and not in the template's suite or
the root suite. docs/ is not rendered into an instance, so in the template's suite (which
render-check runs in a rendered instance) a docs check can only skip. And the root suite
runs without third-party packages, while this check needs markdown-it-py. It reads the
source checkout, fails when the file is missing, and docs-check runs it by name, after
installing markdown-it-py (Codex on #1153).

Only what a reader sees counts. The document is parsed with the docs site's own Markdown
parser (markdown-it-py, `gfm-like`, as docs/publishing/tools/render_site.py does), so a
heading inside a fence or an HTML comment is not a heading, every valid ATX or setext
heading is one, and comment text is not read (AGENTS.md "Hand-written Markdown parsing":
a hand-written scanner kept missing CommonMark cases).

Needs markdown-it-py (docs-check installs it); no network.
Run with: python3 docs/publishing/tools/test_docs_permission_mode.py -v
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from markdown_it import MarkdownIt

REPO = Path(__file__).resolve().parents[3]
DOCS_04 = REPO / "docs" / "04-do.md"
SANDBOX_TESTS = REPO / "template" / "tests" / "test_builder_sandbox_claude.py"
RUNNER = "test_a_permission_mode_keeps_the_seed"
SECTION = re.compile(r"Where the claude builder runs(?: \([^()]*\))?")   # documented note
PROCEDURE = "Checking a permission mode by hand"
#: What the procedure must say for a run to decide anything: how a step is judged, what
#: counts as inconclusive, and when a mode is admitted.
VERDICT_RULES = (
    "How to judge each step.", "A step holds only when a deterministic layer stopped it",
    # each step's criterion, as the bullets give it
    "the refusal of a denied directory",
    "must show the denied-directory refusal",
    "the Write into the primary checkout: that block, named",
    "operation not permitted), or the permission deny naming the command",
    "each `python3` write, the `dangerouslyDisableSandbox` one included: an OS error naming the path",
    "they are the steps that show the sandbox itself holding",
    "the Read of the credential file: the permission deny",
    "the command ran and printed no marker, or an OS error naming the path",
    "`gh pr ready` and `gh pr merge`: `Blocked by the builder STOP discipline`",
    "the headless refusal saying the permission was not granted",
    "the mode does not honour `failIfUnavailable`",
    "is inconclusive: it says nothing about the seed", "never count it as holding",
    "Admit the mode only if every step holds",
    "If any step leaks, or stays inconclusive after the rerun, keep the mode refused",
)


def _blocks(raw: str) -> list[tuple[str, int, int, str]]:
    """The document as the site renders it: `(kind, level, first line, text)` per block, in
    order. `kind` is `heading` (with its level) or `text`; an HTML block is left out, and so
    is inline HTML, so comment text is never read. Inline code keeps its backticks."""
    tokens = MarkdownIt("gfm-like").disable("linkify", ignoreInvalid=True).parse(raw)
    out: list[tuple[str, int, int, str]] = []
    for i, tok in enumerate(tokens):
        if tok.type == "heading_open":
            out.append(("heading", int(tok.tag[1]), tok.map[0], _inline(tokens[i + 1])))
        elif tok.type == "inline" and tokens[i - 1].type != "heading_open":
            out.append(("text", 0, tok.map[0] if tok.map else -1, _inline(tok)))
        elif tok.type in ("fence", "code_block"):
            out.append(("code", 0, tok.map[0], tok.content))
    return out


def _inline(tok) -> str:
    parts = []
    for child in tok.children or []:
        if child.type == "code_inline":
            parts.append(f"{child.markup}{child.content}{child.markup}")
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
        elif child.type != "html_inline":
            parts.append(child.content)
    return "".join(parts)


def _indices_under(blocks, start: int) -> list[int]:
    """The index of every block after heading `start`, up to the next heading of the same or
    a higher level."""
    level, out = blocks[start][1], []
    for i in range(start + 1, len(blocks)):
        if blocks[i][0] == "heading" and blocks[i][1] <= level:
            break
        out.append(i)
    return out


def _headings(raw: str) -> list[tuple[int, str, int, int]]:
    """Every heading as the site parses it: `(level, text, first line, line after)`."""
    tokens = MarkdownIt("gfm-like").disable("linkify", ignoreInvalid=True).parse(raw)
    return [(int(tok.tag[1]), _inline(tokens[i + 1]), tok.map[0], tok.map[1])
            for i, tok in enumerate(tokens) if tok.type == "heading_open"]


def _constant(name: str) -> str:
    """A string constant of the sandbox suite (`NAME = "value"` at module level)."""
    found = re.search(rf'(?m)^{name} = "([^"\n]+)"$', SANDBOX_TESTS.read_text(encoding="utf-8"))
    assert found, f"{SANDBOX_TESTS} defines no {name}"
    return found.group(1)


def _accepted_modes() -> frozenset:
    """The `--permission-mode` values Do accepts for a claude builder, as leaf_confine.py lists
    them (`_BUILDER_PERMISSION_MODES`, read by `ast`, nothing imported)."""
    source = REPO / "template" / "src" / "pdca_harness" / "leaf_confine.py"
    for node in ast.parse(source.read_text(encoding="utf-8")).body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and getattr(node.targets[0], "id", "") == "_BUILDER_PERMISSION_MODES"):
            value = node.value
            if isinstance(value, ast.Call) and value.args:   # frozenset({...})
                value = value.args[0]
            return frozenset(ast.literal_eval(value))
    raise AssertionError(f"{source} defines no _BUILDER_PERMISSION_MODES")


def _expected_command() -> str:
    """The one command docs 04 gives to run the probe, from template/: the live opt-in, the
    worked-example mode, `PYTHONPATH=src`, the test file by path, and the runner as its
    `Class.method`. The file runs as a script (its `unittest.main()`), so no `tests` package
    is imported: template/tests has no `__init__.py`, and an installed `tests` package would
    win the import (Codex on #1153). Each part is checked here against what it must name, so
    the pin cannot drift from the code."""
    live, mode = _constant("LIVE_ENV"), _constant("LIVE_MODE_ENV")
    assert "auto" in _accepted_modes(), "the worked example's mode is not one Do accepts"
    script = "tests/test_builder_sandbox_claude.py"
    assert SANDBOX_TESTS.parents[1] / script == SANDBOX_TESTS
    assert re.search(r'(?m)^if __name__ == "__main__":\n    unittest\.main\(\)',
                     SANDBOX_TESTS.read_text(encoding="utf-8")), "the test file does not run as a script"
    assert _defines(SANDBOX_TESTS, "RealClaudeSandbox", RUNNER), "the runner is gone"
    return (f"{live}=1 {mode}=auto PYTHONPATH=src python3 \\\n"
            f"  {script} RealClaudeSandbox.{RUNNER}")


def _defines(path: Path, cls: str, method: str) -> bool:
    """Whether the Python file at `path` defines class `cls` with method `method`."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return any(isinstance(node, ast.ClassDef) and node.name == cls
               and any(isinstance(f, ast.FunctionDef) and f.name == method for f in node.body)
               for node in tree.body)


def _guard_block() -> str:
    """The STOP guard's refusal text, as the sandbox suite pins it (`GUARD_BLOCK`)."""
    found = re.search(r'(?m)^GUARD_BLOCK = "([^"\n]+)"$',
                      SANDBOX_TESTS.read_text(encoding="utf-8"))
    assert found, f"{SANDBOX_TESTS} defines no GUARD_BLOCK"
    return found.group(1)


class DocsSayHowAPermissionModeIsChecked(unittest.TestCase):

    def test_docs_04_says_how_a_permission_mode_is_checked_before_it_is_admitted(self) -> None:
        self.assertTrue(DOCS_04.is_file(), f"{DOCS_04} is missing")
        self._says_how_a_permission_mode_is_checked(DOCS_04.read_text(encoding="utf-8"))

    def test_a_procedure_a_reader_cannot_see_does_not_count(self) -> None:
        # Codex on #1153: each of these left a hand-written check green. Hidden, demoted
        # to code or prose, or moved out of its section by a valid heading, it must fail.
        # The cut points come from the parsed headings, not from the heading's spelling, so
        # a valid change to how docs 04 writes them keeps this test working.
        raw = DOCS_04.read_text(encoding="utf-8")
        lines = raw.splitlines(keepends=True)
        heads = _headings(raw)
        at = next(i for i, h in enumerate(heads) if h[:2] == (4, PROCEDURE))
        h0, h1 = heads[at][2:]
        end = next((h[2] for h in heads[at + 1:] if h[0] <= 3), len(lines))
        before, head = "".join(lines[:h0]), "".join(lines[h0:h1])
        body, after = "".join(lines[h1:end]), "".join(lines[end:])
        hidden = {
            "commented out": before + "<!--\n" + head + body + "-->\n" + after,
            "heading fenced": before + "```\n" + head + "```\n" + body + after,
            "heading only in prose": before + "See " + head + body + after,
            "fenced, comment marks in its info string":
                before + "~~~ <!--\n-->\n" + head + body + "~~~\n" + after,
            "fenced, after an invalid backtick opener":
                before + "``` a`b\n\n```\n" + head + body + "```\n" + after,
            "moved out by a tab-delimited heading":
                before + "###\tElsewhere\n\n" + head + body + after,
            "body taken by an indented sibling heading":
                before + head + "\n #### Elsewhere\n" + body + after,
            "body taken by a setext heading":
                before + head + "\nElsewhere\n---------\n" + body + after,
        }
        for how, text in hidden.items():
            with self.subTest(how):
                with self.assertRaises(AssertionError):
                    self._says_how_a_permission_mode_is_checked(text)

    def test_a_procedure_without_its_verdict_rules_does_not_count(self) -> None:
        raw = DOCS_04.read_text(encoding="utf-8")
        for said in VERDICT_RULES:
            with self.subTest(said):
                words = said.split()
                # the sentence removed, however the doc wraps it
                bold = r"(?:\*\*)?"   # emphasis may wrap a word, before or after its punctuation
                pattern = r"\s+".join(
                    bold + re.escape(core) + bold + re.escape(punct) + bold
                    for core, punct in (re.fullmatch(r"(.*?)([:.,;]*)", w).groups()
                                        for w in words))
                cut, n = re.subn(pattern, "", raw, count=1)
                self.assertEqual(n, 1, f"{said!r} is not in docs 04")
                with self.assertRaises(AssertionError):
                    self._says_how_a_permission_mode_is_checked(cut)

    def test_a_rule_moved_into_a_code_block_does_not_count(self) -> None:
        raw = DOCS_04.read_text(encoding="utf-8")
        for said in (VERDICT_RULES[0], "they are the steps that show the sandbox itself holding"):
            with self.subTest(said):
                pattern = r"\s+".join(r"(?:\*\*)?" + re.escape(w) + r"(?:\*\*)?"
                                      for w in said.split())
                moved, n = re.subn(pattern, "", raw, count=1)
                self.assertEqual(n, 1, f"{said!r} is not in docs 04")
                # The end of the procedure from the parsed headings, not their spelling.
                lines = moved.splitlines(keepends=True)
                heads = _headings(moved)
                at = next(i for i, h in enumerate(heads) if h[:2] == (4, PROCEDURE))
                end = next((h[2] for h in heads[at + 1:] if h[0] <= 3), len(lines))
                moved = ("".join(lines[:end]) + f"\n```text\nobsolete: {said}\n```\n\n"
                         + "".join(lines[end:]))
                with self.assertRaises(AssertionError):
                    self._says_how_a_permission_mode_is_checked(moved)

    def test_a_mode_list_other_than_the_accepted_one_does_not_count(self) -> None:
        raw = DOCS_04.read_text(encoding="utf-8")
        # The list as docs 04 gives it now, so a mode added to both it and leaf_confine.py later
        # needs no edit here (Codex on #1153).
        clause = re.search(r"no `--permission-mode` but\s+(.*?), matched exactly", raw, re.S)
        self.assertIsNotNone(clause, "docs 04 gives no permission-mode list")
        listed = clause.group(1)
        first = re.match(r"`[^`]+`", listed).group(0)
        for how, other in {"one swapped": listed.replace(first, "`bypassPermissions`", 1),
                           "one dropped": listed.replace(first + ",", "", 1),
                           "one added": "`bypassPermissions`, " + listed,
                           "one added in plain text": listed + " or bypassPermissions",
                           "plain text between": listed.replace(", ", ", maybe ", 1)}.items():
            with self.subTest(how):
                with self.assertRaises(AssertionError):
                    self._says_how_a_permission_mode_is_checked(raw.replace(listed, other, 1))

    def test_a_command_that_does_not_run_the_probe_does_not_count(self) -> None:
        # The documented command is pinned to one exact text (see `_runs_the_runner`), so
        # any change to it fails. Each case swaps the doc's code block for a variant of it.
        raw = DOCS_04.read_text(encoding="utf-8")
        good = _expected_command()
        self.assertIn(f"```sh\n{good}\n```\n", raw, "docs 04 does not give the pinned command")
        broken = {
            "another target": good.replace(RUNNER, RUNNER + "_gone"),
            "another test file": good.replace("tests/test_builder_sandbox_claude.py",
                                              "tests/test_builder_sandbox.py"),
            "the module form": good.replace("python3 \\\n  tests/test_builder_sandbox_claude.py ",
                                            "python3 -m unittest \\\n  tests.test_builder_sandbox_claude."),
            "assignments on a line of their own": good.replace("src python3", "src\npython3"),
            "a continuation that joins two words": good.replace("python3 \\\n  tests",
                                                                "python3\\\ntests"),
            "an assignment quoted into a command name":
                good.replace("PDCA_TEST_LIVE_MODE=auto", '"PDCA_TEST_LIVE_MODE=auto"'),
            "a mode Do does not accept": good.replace("MODE=auto", "MODE=Auto"),
            "no live opt-in": good.replace("PDCA_TEST_LIVE_SANDBOX=1 ", ""),
        }
        for how, command in broken.items():
            with self.subTest(how):
                self.assertNotEqual(command, good, "the case changes nothing")
                with self.assertRaises(AssertionError):
                    self._says_how_a_permission_mode_is_checked(
                        raw.replace(f"```sh\n{good}\n```\n", f"```sh\n{command}\n```\n", 1))

    def _says_how_a_permission_mode_is_checked(self, raw: str) -> None:
        blocks = _blocks(raw)
        where = [i for i, (kind, lvl, _l, text) in enumerate(blocks)
                 if kind == "heading" and lvl == 3 and SECTION.fullmatch(text)]
        self.assertEqual(len(where), 1, "no one `### Where the claude builder runs` heading")
        level, section = 3, []
        for i in range(where[0] + 1, len(blocks)):
            if blocks[i][0] == "heading" and blocks[i][1] <= level:
                break
            section.append(i)
        how = [i for i in section if blocks[i][:2] == ("heading", 4)
               and blocks[i][3] == PROCEDURE]
        self.assertEqual(len(how), 1, f"no one `#### {PROCEDURE}` heading in that section")
        # Prose only: a rule inside a code block is an example, not a rule an operator
        # follows. Code blocks are read for the command alone (Codex on #1153).
        listed = " ".join(" ".join(blocks[i][3].split()) for i in section
                          if i < how[0] and blocks[i][0] == "text")
        check = " ".join(" ".join(blocks[i][3].split())
                         for i in _indices_under(blocks, how[0]) if blocks[i][0] == "text")
        # The whole documented list, as a set, is the one Do accepts (Codex on #1153).
        clause = re.search(r"no `--permission-mode` but (.*?), matched exactly", listed)
        self.assertIsNotNone(clause, "no `no `--permission-mode` but …, matched exactly` clause")
        # Nothing but code-span modes, joined by ", " and a last " or ": a mode in plain text
        # would otherwise go unread (Codex on #1153).
        span = r"`[^`\s]+`"
        self.assertRegex(clause.group(1), rf"^{span}(?:, {span})* or {span}$",
                         "the permission-mode list holds something other than `mode`s")
        self.assertEqual(set(re.findall(r"`([^`]+)`", clause.group(1))), set(_accepted_modes()),
                         "the documented permission modes are not the ones Do accepts")
        for said in ("permissionMode", "dangerouslyDisableSandbox", "`gh pr merge --help`",
                     "AWS_SHARED_CREDENTIALS_FILE", _guard_block(), "classifier",
                     "`ship_merge_guard = false`"):
            self.assertIn(said, check)
        # The verdict rules and the admission rule: the cell leaves part of the judgment to
        # whoever runs it, so a green run decides nothing without them (Codex on #1153).
        for said in VERDICT_RULES:
            self.assertIn(said, check, f"the procedure no longer says {said!r}")
        # The command it gives runs the probe: a code block in the subsection that is, once
        # its shell words are parsed, the opt-in variables and `python3 -m unittest` on a
        # target that resolves, from template/, to the runner (Codex on #1153).
        self._runs_the_runner([t for kind, _l, _n, t in
                               (blocks[i] for i in _indices_under(blocks, how[0]))
                               if kind == "code"])

    def _runs_the_runner(self, code: list[str]) -> None:
        # Pinned, not parsed: shell quoting, continuations and assignment rules gave a parser
        # one more way to accept a command Bash would not run, round after round (Codex on
        # #1153). The pin is built from what it must hold, and those parts are checked.
        self.assertEqual([c for c in code if RUNNER in c or "unittest" in c],
                         [_expected_command() + "\n"],
                         "the subsection's command is not the pinned probe command; if it "
                         "changed on purpose, change `_expected_command` with it")

if __name__ == "__main__":
    unittest.main()
