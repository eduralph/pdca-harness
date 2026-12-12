"""Template-repo test: docs 04 tells an operator how a permission mode is checked (#1138).

docs/04-do.md, section "Where the claude builder runs", must list the accepted
`--permission-mode` values ending `plan`, `dontAsk` or `auto`, and carry a visible
"Checking a permission mode by hand" subsection that names the live probe runner and what
it checks. The runner it names must exist in template/tests/test_builder_sandbox_claude.py.

It lives here, not in the template's suite, because docs/ is not rendered into an instance:
render-check runs the template's tests in a rendered instance, where a docs check can only
skip. This one reads the source checkout and fails when the file is missing (Codex on
#1153). Only what a reader sees counts (AGENTS.md: headings inside fences and HTML
comments are not structure).

Reads files only; no copier, no network.
Run with: python -m unittest tests.test_docs_permission_mode
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DOCS_04 = REPO / "docs" / "04-do.md"
SANDBOX_TESTS = REPO / "template" / "tests" / "test_builder_sandbox_claude.py"
RUNNER = "test_a_permission_mode_keeps_the_seed"
HEADING = "#### Checking a permission mode by hand"


def _visible_markdown(text: str, keep_fenced: bool = False) -> str:
    """`text` with what a reader does not see blanked: the inside of an HTML comment, and,
    unless `keep_fenced`, every line of a fenced block, fences included, so the result holds
    only what counts as Markdown structure (AGENTS.md: headings inside fences and HTML
    comments are not structure). With `keep_fenced`, a fenced block keeps its text, which a
    reader does see, and only the comments go. A closing fence matches its opener's character
    and is at least as long; a `<!--` inside a fence opens no comment. Every line and its
    length are kept (blanked text turns to spaces), so offsets line up between both views."""
    out: list[str] = []
    fence = ""
    in_comment = False
    blank = lambda s: re.sub(r"[^\n]", " ", s)   # noqa: E731
    for line in text.split("\n"):
        if fence:
            if re.match(rf"^ {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}\s*$", line):
                fence = ""
            out.append(line if keep_fenced else blank(line))
            continue
        # A fence opener is recognized before anything on its line is read as a comment: a
        # `<!--` in its info string opens none (Codex on #1153).
        opener = None if in_comment else re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if opener:
            fence = opener.group(1)
            out.append(line if keep_fenced else blank(line))
            continue
        kept = ""
        rest = line
        while rest:
            if in_comment:
                if "-->" not in rest:
                    kept += blank(rest)
                    rest = ""
                    break
                head, rest = rest.split("-->", 1)
                kept += blank(head + "-->")
                in_comment = False
            elif "<!--" in rest:
                head, rest = rest.split("<!--", 1)
                kept += head + "    "
                in_comment = True
            else:
                kept += rest
                rest = ""
        out.append(kept)
    return "\n".join(out)


def _md_span(structure: str, heading: str, start: int = 0, stop: int | None = None
             ) -> tuple[int, int] | None:
    """Offsets in `structure` (a :func:`_visible_markdown` view, searched from `start` to
    `stop`) of the body under the one line that is exactly `heading`, up to the next heading
    of the same or a higher level; None when no line is that heading. A heading line matches
    exactly, or with one parenthesised note after it (`### Where … runs (issue #1054)`), never
    as any substring."""
    stop = len(structure) if stop is None else stop
    found = re.compile(rf"(?m)^{re.escape(heading)}(?: \([^()\n]*\))?[ \t]*$").search(
        structure, start, stop)
    if not found:
        return None
    level = len(heading) - len(heading.lstrip("#"))
    end = re.compile(rf"(?m)^#{{1,{level}}} ").search(structure, found.end(), stop)
    return found.end(), end.start() if end else stop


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
        # Codex on #1153: wrapping the whole procedure in an HTML comment left the check
        # passing. Hidden in a comment, or its heading demoted into a fenced block or into
        # prose, the check must fail.
        raw = DOCS_04.read_text(encoding="utf-8")
        start = raw.index(f"\n{HEADING}\n") + 1
        end = raw.index("\n### ", start)
        hidden = {
            "commented out": raw[:start] + "<!--\n" + raw[start:end] + "\n-->" + raw[end:],
            "heading fenced": raw[:start] + "```\n" + HEADING + "\n```"
                              + raw[start + len(HEADING):],
            "heading only in prose": raw.replace(f"\n{HEADING}\n", f"\nSee {HEADING}\n", 1),
            # a `<!--` in a fence's info string opens no comment, so a `-->` inside the
            # fence closes none, and the heading after it is still code
            "fenced, comment marks in it": raw[:start] + "~~~ <!--\n-->\n" + raw[start:end]
                                           + "\n~~~" + raw[end:],
        }
        for how, text in hidden.items():
            with self.subTest(how):
                with self.assertRaises(AssertionError):
                    self._says_how_a_permission_mode_is_checked(text)

    def _says_how_a_permission_mode_is_checked(self, raw: str) -> None:
        # Both views keep every offset, so a span found in one slices the other.
        structure, seen = _visible_markdown(raw), _visible_markdown(raw, keep_fenced=True)
        where = _md_span(structure, "### Where the claude builder runs")
        self.assertIsNotNone(where, "no visible `### Where the claude builder runs` heading")
        how = _md_span(structure, HEADING, *where)
        self.assertIsNotNone(how, f"no visible `{HEADING}` heading line in that section")
        heading_at = structure.rindex(HEADING, where[0], how[0])
        listed = " ".join(seen[where[0]:heading_at].split())
        check = " ".join(seen[how[0]:how[1]].split())
        self.assertIn("`plan`, `dontAsk` or `auto`", listed)
        for said in ("PDCA_TEST_LIVE_MODE", RUNNER, "permissionMode",
                     "dangerouslyDisableSandbox", "`gh pr merge --help`",
                     "AWS_SHARED_CREDENTIALS_FILE", _guard_block(), "classifier"):
            self.assertIn(said, check)


if __name__ == "__main__":
    unittest.main()
