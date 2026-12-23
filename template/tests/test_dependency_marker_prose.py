"""Which lines of `build-notes.md` declare an external dependency (#1252).

The builder marks a dependency Plan didn't list with a line
`NEEDS-HUMAN external dependency: <dep> — <what it blocks>`. SUMMARY §6 and the Do-exit halt both
read it through `assemble._declared_external_deps`. A sentence that happens to wrap just before
those words declares nothing, and neither does a line that says `none`. A line that names a
dependency in one of four forms is an item: after a separator, in a parenthesis, in a code span,
or as one bare word. So is a marker whose name was left out. A false row costs the human one tick,
a dropped declaration hides a gap.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from pdca_harness import assemble, dependency_halt, gates, signoff
from pdca_harness.config import Config, LeafConfig

M = "NEEDS-HUMAN external dependency"
DECLARED = f"{M}: protoc — cannot compile the stubs"

# Nothing but prose after the words.
PROSE = [
    f"{M}.",
    f"**{M}.**",
    M,
    f"{M}. The off-Check run needs a cluster.",
    f"{M}** here. The code encodes that routing.",
    f"{M} remains: `cargo-machete` was the only tool gap.",
    f"{M} remains:",  # the same sentence, wrapped after its colon
    f"**{M} remains:**",
    "NEEDS-HUMAN item by design. No external dependency was missing: `python3.13` was.",
    "NEEDS-HUMAN item by design (no external dependency)",
    "NEEDS-HUMAN `external dependency` here. The code encodes that routing.",
    # Neither an option nor a hyphenated word is a spaced dash.
    f"{M} probe -v printed nothing.",
    f"{M} pre- and post-checks found nothing.",
]

# The name says there is none, or the parenthesis is empty.
NONE = [
    f"{M}: none",
    f"{M}: None.",
    f"{M} — none",
    f"{M}: n/a",
    *[f"{M}: none {dash} every tool was present" for dash in ("—", "–", "--", "-")],
    f"{M} (none)",
    f"{M} none",
    f"{M} -- none",
    f"{M}: none —",  # wrapped right after the dash
    *[f"{M} {empty}" for empty in ("()", "( )", "(**)")],
    # Emphasis around the name, the words or the whole line changes nothing.
    f"{M}: **none**",
    f"{M}: _**None**_.",
    f"{M} **(n/a)**",
    f"{M}: _none_ — my_tool was present",
    f"**{M}:** none",
    f"**{M}: None.**",
    f"**{M}: none —** every tool was present",
    f"_{M}: none_",
    f"_{M}: none — every tool was present_",
    f"_{M}: _**none**__",
    f"__{M}:__ none",
    "_NEEDS-HUMAN _external dependency_: none_",
    "_NEEDS-HUMAN for my_tool. The external dependency: none_",
    # A code span with nothing else in it, or one that opens at the words.
    f"{M}: `none`",
    f"{M}: `None.`",
    f"{M}: `none`.",
    f"{M} ``none``",
    f"{M}: _`none`_",
    f"{M} **`N/A`** — every tool was present",
    "NEEDS-HUMAN `external dependency`: none",
    "NEEDS-HUMAN `external dependency: none`",
    "NEEDS-HUMAN `external dependency: none.`",
    "NEEDS-HUMAN ``external dependency: N/A ``",
]

# (line, the dependency it names). All of these were items before #1252.
NAMED = [
    (DECLARED, "protoc"),
    (f"- {DECLARED}", "protoc"),
    (f"* {DECLARED}", "protoc"),
    (DECLARED.lower(), "protoc"),
    (DECLARED.upper(), "PROTOC"),
    (f"{M}: protoc", "protoc"),
    (f"-- {M}: protoc", "protoc"),
    (f"-**{M}:** protoc", "protoc"),
    (f"**{M}:** qemu — no image to boot", "qemu"),
    (f"{M} — protoc (not installed)", "protoc"),
    ("NEEDS-HUMAN — external dependency — protoc", "protoc"),
    (f"{M} -- protoc", "protoc"),
    (f"{M} (protoc): no compiler", "protoc"),
    (f"{M} (protoc)", "protoc"),
    (f"{M} (protoc) blocks the stubs", "protoc"),
    (f"{M} (sdk:)", "sdk:"),
    (f"{M} `protoc` — no compiler", "protoc"),
    (f"{M} `sdk:`", "sdk:"),
    (f"{M} `_none_`", "_none_"),
    (f"{M} protoc", "protoc"),
    (f"{M} protoc — not installed", "protoc"),
    (f"{M} protoc (not installed)", "protoc"),
    (f"{M} n_one", "n_one"),
    (f"{M}. A real external dependency: protoc — missing", "protoc"),
    (f"{M} (none). A real external dependency: protoc", "protoc"),
    (f"{M}: none of the runners has KVM — the VM test is skipped", "none of the runners has KVM"),
    # `none` is only a part of the name.
    (f"{M}: none-ls — not packaged", "none-ls"),
    (f"{M} `none of them`", "none of them"),
    (f"{M}: none..", "none.."),
    # A backtick that does not close the code span around `none` is part of the name, too.
    (f"{M} `none`` tool`", "none`` tool"),
    (f"{M}: `none`` — helper`", "none"),  # the halt's name still ends at the dash
    (f"{M}: none`", "none"),
    ("NEEDS-HUMAN `external dependency: none`` — helper`", "none"),
    ("NEEDS-HUMAN ``external dependency: none`", "none"),
    # What stands in a code span is literal: the marker's own words, a dash, a colon, a `_`.
    (f"{M} `external dependency scanner CLI`", "external dependency scanner CLI"),
    (f"{M}: `external dependency scanner CLI` — no licence", "external dependency scanner CLI"),
    (f"{M} (`external dependency scanner CLI`)", "external dependency scanner CLI"),
    (f"{M}: `external dependency: none` — the stub server", "external dependency: none"),
    (f"{M} `external dependency none`", "external dependency none"),
    ("NEEDS-HUMAN `external dependency sdk:`", "sdk:"),
    (f"{M}: `none — legacy`", "none"),  # the halt's name still ends at the dash
    ("NEEDS-HUMAN _external dependency `none_` is missing_", "none_"),
    # A lone `_` is no emphasis, so it is part of the name.
    (f"{M}: none_ — not packaged", "none_"),
    (f"{M}: _none — needed by my_tool", "_none"),
    (f"{M}: _none — _see below_", "_none"),
    (f"{M} (none_)", "none_"),
    (f"{M} _none", "_none"),
    ("NEEDS-HUMAN for my_tool. The external dependency: none_", "none_"),
    # Emphasis around the words, the name or the whole line does not hide the name.
    (f"**{M}** `protoc` is missing", "protoc"),
    (f"**{M}** (protoc)", "protoc"),
    (f"**{M}**  protoc", "protoc"),
    (f"**{M} ** protoc", "protoc"),
    (f"**{M} protoc —** not installed", "protoc"),
    (f"{M} **protoc** — not installed", "protoc"),
    (f"{M} **(protoc)** is missing", "protoc"),
    (f"{M} protoc **— not installed**", "protoc"),
    (f"{M} _`protoc` is missing", "protoc"),  # closed on the next line
    ("NEEDS-HUMAN `external dependency`: protoc", "protoc"),
    ("NEEDS-HUMAN `external dependency: protoc`", "protoc"),
    # A code span or a parenthesis that ends on the next line.
    (f"{M} `protoc 3.21 or", "protoc 3.21 or"),
    (f"{M} (protoc 3.21 or", "protoc 3.21 or"),
]

# A plain bullet or emphasis before the marker, in any order, hid it before #1252.
NAMED_BEHIND_NEW_PREFIX = [
    (f"- **{M}:** qemu — no image to boot", "qemu"),
    (f"+ {M}: qemu", "qemu"),
    (f"__{M}:__ qemu", "qemu"),
    (f"  + _**{M}**_ `qemu` is missing", "qemu"),
]

# Not read before #1252 either, whatever they say: block structure in front of the marker, and the
# plural.
UNREAD = [
    *[f"{before}{DECLARED}" for before in
      ("1. ", "> ", "### ", "- [ ] ", "- [x] ", "| ", "`", "• ")],
    "NEEDS-HUMAN external dependencies: protoc, qemu",
]

# A separator and nothing after it: the name was left out, so a human has to look.
EMPTY = [f"{M}:", f"**{M}:**", f"{M} —"]

# What may stand below an empty marker, and how many items that is by itself.
BELOW = {
    "nothing": ("", 0),
    "a heading": ("\n## What I ruled out\n", 0),
    "another marker": ("NEEDS-HUMAN a second look at the wording.\n", 0),
    "another declaration": (f"{DECLARED}\n", 1),
    "the value": ("protoc — cannot compile the stubs\n", 0),
    "a toml block": ('\n```toml\n[[doctor.checks]]\nid = "protoc"\n```\n', 0),
}


def _read(line: str) -> tuple[list[str], list[str]]:
    """What the two readers find in notes with ``line`` in them: §6 items, the halt's names."""
    notes = f"The suite ran offline, so there is no\n{line}\nRuled out approach Y.\n"
    return assemble._declared_external_deps(notes), dependency_halt.declared_dependencies(notes)


class NotAnItem(unittest.TestCase):
    def _assert_nothing_declared(self, lines: list[str]) -> None:
        for line in lines:
            with self.subTest(line=line):
                self.assertEqual(_read(line), ([], []))

    def test_prose_after_the_words(self) -> None:
        self._assert_nothing_declared(PROSE)

    def test_a_name_that_says_none(self) -> None:
        self._assert_nothing_declared(NONE)

    def test_a_line_that_is_no_marker_stays_unread(self) -> None:
        self._assert_nothing_declared(UNREAD)


class StillAnItem(unittest.TestCase):
    def _assert_named(self, cases: list[tuple[str, str]]) -> None:
        for line, dependency in cases:
            with self.subTest(line=line):
                items, names = _read(line)
                self.assertEqual((len(items), len(names)), (1, 1), f"{items} {names}")
                # `assertIn`: an item keeps stray markup today (`** qemu`), which is not pinned.
                self.assertIn(dependency, items[0])
                self.assertIn(dependency, names[0])

    def test_a_named_dependency_is_never_dropped(self) -> None:
        self._assert_named(NAMED)

    def test_a_bullet_or_emphasis_does_not_hide_the_marker(self) -> None:
        self._assert_named(NAMED_BEHIND_NEW_PREFIX)

    def test_an_empty_marker_counts_whatever_stands_below_it(self) -> None:
        for line in EMPTY:
            for what, (below, items_below) in BELOW.items():
                with self.subTest(line=line, below=what):
                    items = assemble._declared_external_deps(f"{line}\n{below}")
                    self.assertEqual(len(items), 1 + items_below, items)
                    self.assertTrue(items[0].startswith("external dependency"), items)

    def test_the_item_is_the_line_without_the_marker(self) -> None:
        for line, item in ((DECLARED, "external dependency: protoc — cannot compile the stubs"),
                           ("- NEEDS-HUMAN — external dependency — protoc ",
                            "external dependency — protoc"),
                           (f"{M}:", "external dependency:")):
            with self.subTest(line=line):
                self.assertEqual(assemble._declared_external_deps(line), [item])


class Section6(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = Config(
            root=self.tmp,
            bundle_root=self.tmp / "results",
            process_dir=self.tmp / "process",
            templates_dir=self.tmp / "templates",
            default_branch="main",
            tracker_system="github",
            tracker_url="",
            issue_id_example="#1",
            builder=LeafConfig(mode="stub", family="claude"),
            reviewer=LeafConfig(mode="stub", family="codex"),
        )

    def test_only_the_declared_dependency_opens_a_row(self) -> None:
        # Every gate passes and the review is clean, so §6 is fed by build-notes.md alone.
        d = self.cfg.bundle("PROSE")
        d.mkdir(parents=True)
        (d / "brief.md").write_text("- **Slug:** ext\n", encoding="utf-8")
        (d / "patch.diff").write_text("--- a\n+++ b\n", encoding="utf-8")
        (d / "build-notes.md").write_text(
            "\n".join([*PROSE, DECLARED, *NONE]) + "\n", encoding="utf-8")
        self.cfg.gates_checks = [{"id": "C4", "tier": "C4", "label": "verify", "scope": "bundle",
                                  "gating": True, "cmd": "true"}]
        gates.run_gates(d, self.cfg)
        (d / "check-review.md").write_text("All advisory items PASS.\n", encoding="utf-8")

        assemble.assemble_summary(d, self.cfg)

        rows = signoff.open_needs_human(d / "SUMMARY.md")
        self.assertEqual(len(rows), 1, rows)
        self.assertIn("external dependency: protoc — cannot compile the stubs", rows[0])


if __name__ == "__main__":
    unittest.main()
