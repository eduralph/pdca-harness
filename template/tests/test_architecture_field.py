"""The brief's `Architecture` field (#1227): `[plan].architecture` names the target's
architecture documents, the planner is told to place the change in them, and a brief that does
not is held before Do. Unset, no prompt and no verdict changes.

Run from the project root: PYTHONPATH=src python -m unittest discover -s tests
"""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from pdca_harness import architecture, driver, handoff, leaves, plan_policy, state
from pdca_harness.config import Config, LeafConfig

DOC = "docs/design/05-building-blocks.md"
BRIEF = (
    "# Brief\n\n"
    "- **Slug:** a-slug\n"
    "- **Defect:** it is broken\n"
    "- **Success criterion:** it works\n"
    "- **Repo + branch target:** acme/app @ main\n")
FILLED = (
    "- **Architecture:**\n"
    "  - **Layers:** `app/store.py` is Records;\n"
    "    `app/run.py` is Machine\n"
    "  - **Adds:** none\n"
    "  - **Migration step:** serves step 2\n"
    f"  - **Docs update:** `{DOC}`\n")
TAIL = "- **Test file:** tests/test_x.py\n"


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "instance"
        self.d = self.root / "results" / "issue_7"
        self.d.mkdir(parents=True)
        self.target = self.root.parent / "app"     # the sibling checkout of acme/app
        (self.target / DOC).parent.mkdir(parents=True)
        (self.target / DOC).write_text("# Building blocks\n", encoding="utf-8")
        self.cfg = self.config([DOC])

    def config(self, documents: list[str]) -> Config:
        return Config(
            root=self.root, bundle_root=self.root / "results",
            process_dir=self.root / "process", templates_dir=self.root / "templates",
            default_branch="main", tracker_system="github", tracker_url="",
            issue_id_example="#1", builder=LeafConfig(mode="stub"),
            reviewer=LeafConfig(mode="stub"), plan_architecture=documents)

    def brief(self, field: str, tail: str = TAIL) -> Path:
        p = self.d / "brief.md"
        p.write_text(BRIEF + field + tail, encoding="utf-8")
        return p

    def codes(self, cfg: Config | None = None) -> list[str]:
        return [r.code for r in plan_policy.evaluate(self.d, cfg or self.cfg)]


class TheCheck(Base):
    def test_a_filled_field_passes_both_readers(self) -> None:
        self.brief(FILLED)
        self.assertEqual(self.codes(), [])
        self.assertEqual(handoff.check_planner(self.d, self.cfg), [])

    def test_an_unfilled_field_holds_and_fails_handoff(self) -> None:
        cases = {
            "absent": "",
            "empty": "- **Architecture:**\n",
            "the placeholder": architecture.template() + "\n",
            "prose with no parts": "- **Architecture:** it all fits\n",
            "one part still a placeholder": FILLED.replace("serves step 2", "<which step>"),
            "a placeholder in backticks": FILLED.replace("serves step 2", "`<which step>`"),
            "a placeholder in bold": FILLED.replace("serves step 2", "**<which step>**"),
            "docs need an update, a directory named":
                FILLED.replace(f"`{DOC}`", "`docs/design/`"),
            "docs need an update, `N/A`": FILLED.replace(f"`{DOC}`", "`N/A`"),
            "one part empty": FILLED.replace(" serves step 2", ""),
            "one part missing": FILLED.replace("  - **Adds:** none\n", ""),
            "docs need an update, no file named":
                FILLED.replace(f"`{DOC}`", "yes, i.e. the overview"),
            "only in a fence": f"```\n{FILLED}```\n",
            "only in a tilde fence holding backticks": f"~~~\n```\n{FILLED}~~~\n",
            "only in an HTML comment": f"<!--\n{FILLED}-->\n",
            "a file named only in an inline comment":
                FILLED.replace(f"`{DOC}`", "yes <!-- see plan.md -->"),
            "in a comment that opens within a line": f"Example: <!--\n{FILLED}-->\n",
            "in a fence never closed": f"```\n{FILLED}",
        }
        for name, field in cases.items():
            with self.subTest(name):
                self.brief(field)
                self.assertIn("architecture-field", self.codes())
                self.assertTrue(plan_policy.blocking(plan_policy.evaluate(self.d, self.cfg)))
                self.assertTrue(handoff.check_planner(self.d, self.cfg))

    def test_a_quoted_example_does_not_hide_the_real_field(self) -> None:
        self.brief(f"```\n{architecture.template()}\n```\n" + FILLED)
        self.assertEqual(self.codes(), [])

    def test_docs_update_may_be_none_or_any_document(self) -> None:
        for said in ("none", "`none` — nothing it describes changes", "**None**",
                     "adds docs/adr/0009-store.md.", "ARCHITECTURE.rst",
                     "docs/new.mdx", "`docs/ARCHITECTURE`"):
            with self.subTest(said):
                self.brief(FILLED.replace(f"`{DOC}`", said))
                self.assertEqual(self.codes(), [])

    def test_the_hold_stops_the_driver_before_do(self) -> None:
        self.brief("")
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(plan_policy.PolicyHold):
            driver.advance(self.d, self.cfg)
        self.assertEqual(state.state(self.d), state.PLANNED)
        self.assertIn("**Docs update:**", err.getvalue())   # the human sees what to add

    def test_a_close_brief_needs_no_field_until_it_is_reopened(self) -> None:
        self.brief("", "- **Disposition hint:** wontfix\n")
        self.assertEqual(handoff.check_planner(self.d, self.cfg), [])
        (self.d / "iteration-v1").mkdir()      # an iterate sent it to a real build
        self.assertTrue(handoff.check_planner(self.d, self.cfg))


class ConfiguredDocuments(Base):
    def test_a_missing_document_is_reported_and_does_not_hold(self) -> None:
        self.brief(FILLED)
        for path in ("docs/gone.md", "docs"):
            with self.subTest(path):
                reasons = plan_policy.evaluate(self.d, self.config([DOC, path]))
                self.assertEqual([r.code for r in reasons], ["architecture-document"])
                self.assertIn(repr(path), reasons[0].detail)
                self.assertEqual(plan_policy.blocking(reasons), [])

    def test_an_unresolvable_target_is_reported(self) -> None:
        p = self.brief(FILLED)
        p.write_text(p.read_text(encoding="utf-8").replace("acme/app", "acme/none"),
                     encoding="utf-8")
        self.assertEqual(self.codes(), ["architecture-document"])


class Unset(Base):
    def test_nothing_is_checked(self) -> None:
        self.brief("")
        off = self.config([])
        self.assertEqual(self.codes(off), [])
        self.assertEqual(handoff.check_planner(self.d, off), [])

    def test_every_prompt_is_the_configured_one_less_the_block(self) -> None:
        self.brief("")
        off = self.config([])
        for name, build in {
            "plan": lambda c: leaves._plan_prompt(c, None, self.d),
            "batch": lambda c: leaves._plan_batch_prompt(c, None),
            "batch by id": lambda c: leaves._plan_batch_prompt(c, None, ["7"]),
            "revision": lambda c: leaves._plan_revision_prompt(c, [self.d]),
            "split": lambda c: leaves._split_prompt(self.d, c),
        }.items():
            with self.subTest(name):
                unset, configured = build(off), build(self.cfg)
                self.assertNotIn("rchitecture document", unset)
                self.assertNotIn(architecture.template(), unset)
                self.assertTrue(configured.startswith(unset))
                self.assertIn(f"- {DOC}\n", configured)
                self.assertIn(architecture.template(), configured)


class TheSetting(unittest.TestCase):
    def load(self, text: str, **env: str) -> Config:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env):
            if "PDCA_LEAVES_MODE" not in env:
                os.environ.pop("PDCA_LEAVES_MODE", None)
            (Path(tmp) / "pdca.toml").write_text(text, encoding="utf-8")
            return Config.load(Path(tmp))

    def test_loads_beside_plan_sources(self) -> None:
        cfg = self.load(f'[plan]\narchitecture = ["{DOC}"]\n'
                        '[[plan.source]]\ntype = "file"\npath = "x.md"\n')
        self.assertEqual(cfg.plan_architecture, [DOC])
        self.assertEqual(len(cfg.plan_sources), 1)
        self.assertEqual(self.load("").plan_architecture, [])

    def test_a_value_that_is_no_list_of_paths_is_refused(self) -> None:
        for raw in (f'"{DOC}"', "true", "[1]", '[""]', "{ a = 1 }",
                    '["/abs/x.md"]', '["../x.md"]'):
            with self.subTest(raw), self.assertRaisesRegex(ValueError, "architecture"):
                self.load(f"[plan]\narchitecture = {raw}\n")

    def test_an_offline_rehearsal_is_not_held_for_it(self) -> None:
        cfg = self.load(f'[plan]\narchitecture = ["{DOC}"]\n', PDCA_LEAVES_MODE="stub")
        self.assertEqual(cfg.plan_architecture, [])


if __name__ == "__main__":
    unittest.main()
