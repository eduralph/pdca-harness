"""The countable exit gates of the migration only get nearer (#1226).

The measures, the comparison and the command that updates the baseline are in
`exit_gates.py`. The first class judges this checkout; the rest shows that the judgement can
fail.

    python3 -m unittest tests.test_exit_gates -v
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:  # `discover -s tests` puts tests/ on sys.path; `-m unittest tests.…` puts the root
    import exit_gates as gates
except ImportError:
    from tests import exit_gates as gates


class ThisCheckout(unittest.TestCase):
    def test_no_measure_is_worse_than_the_baseline(self) -> None:
        baseline = json.loads(gates.BASELINE.read_text(encoding="utf-8"))
        values, problems = gates.measure(gates.read_sources())
        problems += gates.check_shape(baseline)
        if problems:
            self.fail("\n".join(["", *problems]))
        bad = gates.worse(values, baseline)
        if bad:
            self.fail("\n".join(["", *bad, "", gates.HOW_TO_FIX]))
        good = gates.better(values, baseline)
        if good:        # passes, but asks for the baseline to follow
            said = "; ".join(good) + ". " + gates.HOW_TO_LOWER
            lead = "::warning title=exit-gate baseline::" if os.environ.get("GITHUB_ACTIONS") else ""
            print(f"\n{lead}{said}", file=sys.stderr)


class Measures(unittest.TestCase):
    """What each measure counts, and what it does not."""

    def test_uses_of_the_markdown_parsers(self) -> None:
        sources = {"signoff.py": "_OUTCOME_RE = 1\ndef _section_span(x): ...\n"
                                 "def f():\n    '''_section_span'''\n    # _OUTCOME_RE\n"
                                 "    return _section_span(_OUTCOME_RE)\n",
                   "act.py": "from .brief import _FIELD_RE\nfrom . import assemble\n"
                             "rows = assemble._needs_human_rows\n"}
        self.assertEqual(gates.markdown_parser_uses(sources), 4)

    def test_uses_of_subprocess(self) -> None:
        for code, count in (("import subprocess\nsubprocess.run([subprocess.PIPE])\n", 3),
                            ("def f():\n    import subprocess as sp\n    sp.run([])\n", 2),
                            ("from subprocess import run, PIPE as P\nrun(P)\n", 3),
                            ("'''subprocess.run'''  # subprocess\nx.subprocess\n", 0)):
            with self.subTest(code):
                self.assertEqual(gates.leaves_subprocess_uses({"leaves.py": code}), count)

    def test_the_lines_of_leaves(self) -> None:
        self.assertEqual(gates.leaves_lines({"leaves.py": "a\n\n# b\n"}), 3)

    def test_the_two_of_flow(self) -> None:
        sources = {"flow.py": "def flow_ids(): ...\n@scoped\ndef _drive_and_act(\n    a,\n):\n"
                              "    def flow(): ...\n    return _isolate(a)\n\n# _isolate(\n"
                              "x = _isolate\n"}
        self.assertEqual(gates.flow_flow_defined(sources), 0)
        self.assertEqual(gates.flow_flow_defined({"flow.py": "def flow(): ...\n"}), 1)
        for code in ("async def flow(): ...", "from .machine import flow", "flow = flow_ids",
                     "from .machine import run as flow"):
            with self.subTest(code):
                self.assertEqual(gates.flow_flow_defined({"flow.py": code}), 1)
        self.assertEqual(gates.drive_and_act_lines(sources), 5)
        self.assertEqual(gates.drive_and_act_lines(
            {"flow.py": "async def _drive_and_act():\n    pass\n"}), 2)
        self.assertEqual(gates.isolate_calls(sources), 1)
        self.assertEqual(gates.isolate_calls({"flow.py": "helper._isolate(a)\n"}), 1)

    def test_code_that_is_not_where_it_was_is_no_zero(self) -> None:
        values, problems = gates.measure({"flow.py": "def flow(): ...\n"})
        self.assertNotIn("lines of leaves.py", values)
        self.assertNotIn("lines of flow._drive_and_act", values)
        said = "\n".join(problems)
        self.assertIn("leaves.py is gone", said)
        self.assertIn("flow.py has no function _drive_and_act", said)


class Comparison(unittest.TestCase):
    def baseline(self, met: bool = False, now: int = 10, second: int = 1) -> dict:
        return {"steps": {"4 (#713)": {"met": met, "measures": {
            "lines": {"now": now, "at_most": 5}, "defined": {"now": second, "at_most": 0}}}}}

    def test_a_worse_measure_names_itself_its_step_and_its_gate(self) -> None:
        self.assertEqual(
            gates.worse({"lines": 11, "defined": 1}, self.baseline()),
            ["step 4 (#713): `lines` got worse: 11, was 10; its gate is at most 5"])
        self.assertEqual(gates.worse({"lines": 10, "defined": 1}, self.baseline()), [])

    def test_a_better_measure_passes_and_is_reported(self) -> None:
        values = {"lines": 9, "defined": 1}
        self.assertEqual(gates.worse(values, self.baseline()), [])
        self.assertEqual(gates.better(values, self.baseline()),
                         ["step 4 (#713): `lines` got better: 9, was 10"])

    def test_a_step_is_met_only_when_all_its_measures_are(self) -> None:
        for values, met in (({"lines": 5, "defined": 1}, False), ({"lines": 5, "defined": 0}, True)):
            with self.subTest(values):
                new = gates.updated(values, self.baseline())["steps"]["4 (#713)"]
                self.assertIs(new["met"], met)
                said = "step 4 (#713): every counted gate is met"
                self.assertIs(said in gates.better(values, self.baseline()), met)

    def test_once_met_the_gate_is_the_limit(self) -> None:
        met = self.baseline(met=True, now=3, second=0)
        self.assertEqual(gates.worse({"lines": 5, "defined": 0}, met), [])
        self.assertEqual(gates.better({"lines": 1, "defined": 0}, met), [])
        said = gates.worse({"lines": 6, "defined": 0}, met)
        self.assertEqual(len(said), 1)
        self.assertIn("the step is met, so the gate holds", said[0])

    def test_an_update_takes_over_only_what_is_better(self) -> None:
        values = {"lines": 12, "defined": 0}
        was = self.baseline()
        kept = copy.deepcopy(was)
        new = gates.updated(values, was)["steps"]["4 (#713)"]["measures"]
        self.assertEqual((new["lines"]["now"], new["defined"]["now"]), (10, 0))
        grown = gates.updated(values, was, growth=True)
        self.assertEqual(grown["steps"]["4 (#713)"]["measures"]["lines"], {"now": 12, "at_most": 5})
        self.assertEqual(was, kept, "the baseline handed in was changed")

    def test_growth_does_not_reopen_a_step_that_is_met(self) -> None:
        values = {"lines": 6, "defined": 0}
        new = gates.updated(values, self.baseline(met=True, now=3, second=0), growth=True)
        self.assertEqual(len(gates.worse(values, new)), 1)

    def test_a_measure_on_one_side_only_is_a_problem(self) -> None:
        baseline = json.loads(gates.BASELINE.read_text(encoding="utf-8"))
        self.assertEqual(gates.check_shape(baseline), [])
        del baseline["steps"]["3 (#716)"]["measures"]["lines of leaves.py"]
        self.assertEqual(gates.check_shape(baseline),
                         ["step 3 (#716): `lines of leaves.py` is in MEASURES only"])


class TheCommand(unittest.TestCase):
    def test_growth_is_refused_until_it_is_asked_for(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        file = Path(tmp.name) / "baseline.json"
        baseline = json.loads(gates.BASELINE.read_text(encoding="utf-8"))
        # Whatever the migration has reached: step 3 is open here, and its measure worse.
        baseline["steps"]["3 (#716)"] = {"met": False, "measures": {
            "lines of leaves.py": {"now": 1, "at_most": 1}}}
        file.write_text(gates.dump(baseline), encoding="utf-8")

        def run(*argv: str) -> tuple[int, str]:
            out = io.StringIO()
            with mock.patch.object(gates, "BASELINE", file), contextlib.redirect_stdout(out):
                return gates.main(list(argv)), out.getvalue()

        for argv in ((), ("--update",)):
            rc, said = run(*argv)
            self.assertEqual(rc, 1, said)
            self.assertIn("step 3 (#716): `lines of leaves.py` got worse", said)
            self.assertIn("--allow-growth", said)
        self.assertEqual(run("--update", "--allow-growth")[0], 0)
        self.assertEqual(run()[0], 0)


if __name__ == "__main__":
    unittest.main()
