"""The reviewer compares a patch with the brief's `Architecture` field (#1228). The row is asked
for only when the brief carries the field, and a mismatch is the human's: it reaches §6 and
never starts an automatic rebuild.

Run from the project root: PYTHONPATH=src python -m unittest discover -s tests
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pdca_harness import architecture, assemble, autoiterate, leaves, rubric
from pdca_harness.config import Config, LeafConfig

FIELD = ("- **Architecture:**\n"
         "  - **Layers:** `app/store.py` is Records\n"
         "  - **Adds:** none\n"
         "  - **Migration step:** none\n"
         "  - **Docs update:** none\n")
MISMATCH = "the patch makes Records import Machine, the brief declares no new dependency"


class TheRowIsAskedFor(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.d = root / "results" / "issue_7"
        self.d.mkdir(parents=True)
        # `[plan].architecture` is not set: the brief alone decides.
        self.cfg = Config(
            root=root, bundle_root=root / "results", process_dir=root / "process",
            templates_dir=root / "templates", default_branch="main", tracker_system="github",
            tracker_url="", issue_id_example="#1", builder=LeafConfig(mode="stub"),
            reviewer=LeafConfig(mode="stub"))

    def prompt(self, field: str) -> str:
        (self.d / "brief.md").write_text("- **Slug:** x\n" + field, encoding="utf-8")
        with mock.patch.object(rubric, "for_reviewer", return_value="\n\nRUBRIC"):
            return leaves._reviewer_prompt(self.d, self.cfg)

    def test_with_the_field(self) -> None:
        prompt = self.prompt(FIELD)
        block = prompt.removeprefix(leaves._REVIEW_PROMPT).split("\n\nRUBRIC")[0]
        for said in ("exactly `Architecture`", "NEEDS-HUMAN", "never FAIL", "`Docs update`",
                     "never tag it `[impl]`"):
            self.assertIn(said, block)
        self.assertTrue(prompt.rstrip().endswith("Nothing may follow it."))

    def test_without_a_filled_field_the_prompt_is_as_it_was(self) -> None:
        was = (leaves._REVIEW_PROMPT + "\n\nRUBRIC"
               + leaves._COMPLETION_INSTRUCTION.format(artifact="check-review.md"))
        for name, field in {"absent": "", "empty": "- **Architecture:**\n",
                            "a placeholder": "- **Architecture:** <the layers>\n",
                            "the template": architecture.template() + "\n",
                            "every part empty": "- **Architecture:**\n" + "".join(
                                f"  - **{name}:**\n" for name, _hint in architecture.PARTS),
                            "quoted": f"```\n{FIELD}```\n"}.items():
            with self.subTest(name):
                self.assertEqual(self.prompt(field), was)

    def test_a_field_in_prose_is_compared_too(self) -> None:
        for rest in ("", "  - **Adds:** <none or dependencies>\n"):
            with self.subTest(rest):
                self.assertIn("One more row",
                              self.prompt("- **Architecture:** all in Records\n" + rest))

    def test_the_offline_stub_writes_the_same_table(self) -> None:
        for field, rows in ((FIELD, 1), ("", 0)):
            self.prompt(field)
            leaves._stub_review(self.d, self.cfg)
            review = (self.d / "check-review.md").read_text(encoding="utf-8")
            self.assertEqual(review.count("\n| Architecture | PASS |"), rows)

    def test_no_brief_asks_for_no_row(self) -> None:
        self.assertEqual(architecture.for_reviewer(self.d / "brief.md"), "")


class AMismatchIsTheHumans(unittest.TestCase):
    def items(self, verdict: str, c4: str = "PASS") -> list[assemble.NeedsHumanItem]:
        return assemble._items_from_artifact(
            "# Review\n\n| Item | Verdict | Basis |\n|---|---|---|\n"
            f"| C4 Verification (red→green) | {c4} | the retry path |\n"
            "| T5 Judgment | PASS | in scope |\n"
            "| Validation — fitness-to-purpose | NEEDS-HUMAN | yours |\n"
            f"| Architecture | {verdict} | {MISMATCH} |\n", allow_standing=True)

    def test_it_reaches_section_6_as_the_humans_and_starts_no_rebuild(self) -> None:
        # `[impl]` is not honoured on this row either, in the cell or in front of the basis.
        for verdict in ("NEEDS-HUMAN", "**NEEDS-HUMAN**", "NEEDS-HUMAN [impl]"):
            with self.subTest(verdict):
                items = self.items(verdict)
                self.assertIn((f"Architecture — {MISMATCH}", assemble.HUMAN),
                              [(i.text, i.kind) for i in items])
                self.assertFalse(autoiterate.eligible(items))

    def test_beside_a_build_defect_it_is_kept_for_the_handover(self) -> None:
        items = self.items("NEEDS-HUMAN", c4="NEEDS-HUMAN")
        self.assertTrue(autoiterate.eligible(items))     # for C4, not for this row
        self.assertEqual(autoiterate.deferrable(items), [f"Architecture — {MISMATCH}"])

    def test_the_rows_label_does_not_make_two_findings_one(self) -> None:
        # An edited tick retires the deferred finding it matches, and no other (#409).
        self.assertFalse(autoiterate._same_finding("Architecture — missing docs/api.md:1",
                                                   "Architecture — missing tests/db.py:9"))

    def test_a_match_raises_nothing(self) -> None:
        self.assertEqual([i.kind for i in self.items("PASS")], [assemble.STANDING])


if __name__ == "__main__":
    unittest.main()
