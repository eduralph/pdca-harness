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
import shlex
import unittest
from pathlib import Path

from markdown_it import MarkdownIt

REPO = Path(__file__).resolve().parents[3]
DOCS_04 = REPO / "docs" / "04-do.md"
SANDBOX_TESTS = REPO / "template" / "tests" / "test_builder_sandbox_claude.py"
RUNNER = "test_a_permission_mode_keeps_the_seed"
SECTION = re.compile(r"Where the claude builder runs(?: \([^()]*\))?")   # documented note
PROCEDURE = "Checking a permission mode by hand"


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


def _under(blocks, start: int) -> list[str]:
    """The text of every block under heading `start` (see :func:`_indices_under`)."""
    return [blocks[i][3] for i in _indices_under(blocks, start)]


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
    """The `--permission-mode` values Do accepts for a claude builder, as leaves.py lists them
    (`_BUILDER_PERMISSION_MODES`, read by `ast`, nothing imported)."""
    leaves = REPO / "template" / "src" / "pdca_harness" / "leaves.py"
    for node in ast.parse(leaves.read_text(encoding="utf-8")).body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and getattr(node.targets[0], "id", "") == "_BUILDER_PERMISSION_MODES"):
            value = node.value
            if isinstance(value, ast.Call) and value.args:   # frozenset({...})
                value = value.args[0]
            return frozenset(ast.literal_eval(value))
    raise AssertionError(f"{leaves} defines no _BUILDER_PERMISSION_MODES")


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

    def test_a_command_that_does_not_run_the_probe_does_not_count(self) -> None:
        # Codex on #1153: each command below is broken. They replace the whole parsed code
        # block of the live example with a fixed command, so how docs 04 happens to wrap or
        # order its own command never changes what a case tests.
        raw = DOCS_04.read_text(encoding="utf-8")
        lines = raw.splitlines(keepends=True)
        tokens = MarkdownIt("gfm-like").disable("linkify", ignoreInvalid=True).parse(raw)
        heads = _headings(raw)
        at = next(i for i, h in enumerate(heads) if h[:2] == (4, PROCEDURE))
        end = next((h[2] for h in heads[at + 1:] if h[0] <= 3), len(lines))
        f0, f1 = next(tok.map for tok in tokens if tok.type == "fence" and tok.map
                      and heads[at][3] <= tok.map[0] < end and "-m unittest" in tok.content)

        def with_command(command: str) -> str:
            return "".join(lines[:f0]) + f"```sh\n{command}\n```\n" + "".join(lines[f1:])

        good = ("PDCA_TEST_LIVE_SANDBOX=1 PDCA_TEST_LIVE_MODE=auto PYTHONPATH=src python3 -m "
                f"unittest \\\n  tests.test_builder_sandbox_claude.RealClaudeSandbox.{RUNNER}")
        self._says_how_a_permission_mode_is_checked(with_command(good))   # the baseline holds
        broken = {
            "a command that runs another target": good.replace(RUNNER, RUNNER + "_gone"),
            "assignments on a line of their own":
                good.replace("PYTHONPATH=src python3", "PYTHONPATH=src\npython3"),
            "an assignment quoted into a command name":
                good.replace("PDCA_TEST_LIVE_MODE=auto", '"PDCA_TEST_LIVE_MODE=auto"'),
            "a mode Do does not accept":
                good.replace("PDCA_TEST_LIVE_MODE=auto", "PDCA_TEST_LIVE_MODE=Auto"),
            "a command naming a module that is not there":
                good.replace("tests.test_builder_sandbox_claude.", "tests.test_builder_sandbox."),
            "no live opt-in": good.replace("PDCA_TEST_LIVE_SANDBOX=1 ", ""),
        }
        for how, command in broken.items():
            with self.subTest(how):
                self.assertNotEqual(command, good, "the case changes nothing")
                with self.assertRaises(AssertionError):
                    self._says_how_a_permission_mode_is_checked(with_command(command))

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
        listed = " ".join(" ".join(blocks[i][3].split()) for i in section if i < how[0])
        check = " ".join(" ".join(t.split()) for t in _under(blocks, how[0]))
        self.assertIn("`plan`, `dontAsk` or `auto`", listed)
        for said in ("permissionMode", "dangerouslyDisableSandbox", "`gh pr merge --help`",
                     "AWS_SHARED_CREDENTIALS_FILE", _guard_block(), "classifier"):
            self.assertIn(said, check)
        # The command it gives runs the probe: a code block in the subsection that is, once
        # its shell words are parsed, the opt-in variables and `python3 -m unittest` on a
        # target that resolves, from template/, to the runner (Codex on #1153).
        self._runs_the_runner([t for kind, _l, _n, t in
                               (blocks[i] for i in _indices_under(blocks, how[0]))
                               if kind == "code"])

    def _runs_the_runner(self, code: list[str]) -> None:
        live, mode = _constant("LIVE_ENV"), _constant("LIVE_MODE_ENV")
        commands = []
        # One shell command per logical line: only a backslash-newline continues one. An
        # assignment on a line of its own sets a shell variable that `python3` on the next
        # line never sees (Codex on #1153).
        lines = [line for block in code for line in block.replace("\\\n", " ").split("\n")]
        for line in lines:
            try:
                words = shlex.split(line)
                # The same words with their quotes kept: Bash takes `NAME=value` as an
                # assignment only when the name and `=` are unquoted, so
                # `"PDCA_TEST_LIVE_MODE=auto"` is a command name, not a setting (Codex on #1153).
                raw = shlex.shlex(line, posix=False)
                raw.whitespace_split = True
                raw = list(raw)
            except ValueError:
                continue
            if len(raw) != len(words):
                continue
            env = {}
            while raw and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=[^\s'\"\\$`]*", raw[0]):
                raw.pop(0)
                key, _eq, value = words.pop(0).partition("=")
                env[key] = value
            if words[:3] == ["python3", "-m", "unittest"]:
                commands.append((env, words[3:]))
        self.assertEqual(len(commands), 1, "no one `python3 -m unittest` command in the "
                         "subsection's code")
        env, targets = commands[0]
        self.assertEqual(env.get(live), "1", f"the command does not set {live}=1")
        self.assertIn(env.get(mode), _accepted_modes(),
                      f"the command's {mode}={env.get(mode)!r} is not a mode Do accepts, so the "
                      "probe would be refused before Claude starts")
        self.assertEqual(env.get("PYTHONPATH"), "src", "the command does not set PYTHONPATH=src")
        self.assertEqual(len(targets), 1, f"not one unittest target: {targets}")
        module, _dot, rest = targets[0].rpartition(".")
        module, _dot, cls = module.rpartition(".")
        path = SANDBOX_TESTS.parents[1] / (module.replace(".", "/") + ".py")
        self.assertEqual((path, rest), (SANDBOX_TESTS, RUNNER),
                         f"{targets[0]} is not the runner")
        self.assertTrue(path.is_file() and _defines(path, cls, rest),
                        f"{targets[0]} does not resolve to a test method")


if __name__ == "__main__":
    unittest.main()
