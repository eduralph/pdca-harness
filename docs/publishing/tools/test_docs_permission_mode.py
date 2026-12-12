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
            out.append(("text", 0, tok.map[0], tok.content))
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


def _under(blocks, start: int) -> list[str]:
    """The text of every block after heading `start`, up to the next heading of the same or
    a higher level."""
    level = blocks[start][1]
    texts = []
    for kind, lvl, _line, text in blocks[start + 1:]:
        if kind == "heading" and lvl <= level:
            break
        texts.append(text)
    return texts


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

    def test_the_runner_it_names_is_there_to_be_run(self) -> None:
        self.assertRegex(SANDBOX_TESTS.read_text(encoding="utf-8"),
                         rf"(?m)^    def {RUNNER}\(self\)")

    def test_a_procedure_a_reader_cannot_see_does_not_count(self) -> None:
        # Codex on #1153: each of these left a hand-written check green. Hidden, demoted
        # to code or prose, or moved out of its section by a valid heading, it must fail.
        raw = DOCS_04.read_text(encoding="utf-8")
        heading = f"#### {PROCEDURE}"
        start = raw.index(f"\n{heading}\n") + 1
        end = raw.index("\n### ", start)
        body = raw[start + len(heading):end]
        hidden = {
            "commented out": raw[:start] + "<!--\n" + raw[start:end] + "\n-->" + raw[end:],
            "heading fenced": raw[:start] + "```\n" + heading + "\n```" + raw[start
                                                                           + len(heading):],
            "heading only in prose": raw.replace(f"\n{heading}\n", f"\nSee {heading}\n", 1),
            "fenced, comment marks in its info string":
                raw[:start] + "~~~ <!--\n-->\n" + raw[start:end] + "\n~~~" + raw[end:],
            "fenced, after an invalid backtick opener":
                raw[:start] + "``` a`b\n\n```\n" + raw[start:end] + "\n```" + raw[end:],
            "moved out by a tab-delimited heading":
                raw[:start] + "###\tElsewhere\n\n" + raw[start:],
            "body taken by an indented sibling heading":
                raw[:start] + heading + "\n\n #### Elsewhere\n" + body + raw[end:],
            "body taken by a setext heading":
                raw[:start] + heading + "\n\nElsewhere\n---------\n" + body + raw[end:],
        }
        for how, text in hidden.items():
            with self.subTest(how):
                with self.assertRaises(AssertionError):
                    self._says_how_a_permission_mode_is_checked(text)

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
        for said in ("PDCA_TEST_LIVE_MODE", RUNNER, "permissionMode",
                     "dangerouslyDisableSandbox", "`gh pr merge --help`",
                     "AWS_SHARED_CREDENTIALS_FILE", _guard_block(), "classifier"):
            self.assertIn(said, check)


if __name__ == "__main__":
    unittest.main()
