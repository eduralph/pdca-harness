"""The driver's imports between the layers of architecture §5 only get fewer (#1224), and the
modules split out of `leaves` never reach it again (#1210).

The graph, the comparison and the command that updates the baseline are in
`import_ratchet.py`. The first two classes judge this checkout; the rest shows that the
judgement can fail, on sources with an edit planted in them.

    python3 -m unittest tests.test_import_direction -v
"""

from __future__ import annotations

import ast
import contextlib
import io
import os
import sys
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

try:  # `discover -s tests` puts tests/ on sys.path; `-m unittest tests.…` puts the root
    import import_ratchet as ratchet
except ImportError:
    from tests import import_ratchet as ratchet

State = ratchet.State

#: Ways for a module's source to reach ``leaves``. The audit must report every one of them,
#: wherever it sits. The first is the lazy import an earlier audit let through: it read
#: only the module a ``from`` import reads from, never the names it takes. The bare name
#: stands for a ``leaves`` bound out of the audit's sight (``from pdca_harness import *``).
REACHES_LEAVES = (
    "from pdca_harness import leaves",
    "from pdca_harness import publish, leaves as _leaves",
    "from . import leaves",
    "from .leaves import run_publish",
    "from pdca_harness.leaves import run_publish",
    "import pdca_harness.leaves",
    "import pdca_harness.leaves as _leaves",
    "_leaves = importlib.import_module('pdca_harness.leaves')",
    "_leaves = importlib.import_module('.leaves', __package__)",
    "_leaves = __import__('pdca_harness.leaves', fromlist=['run_publish'])",
    "_leaves = sys.modules['pdca_harness.leaves']",
    "_leaves = getattr(sys.modules['pdca_harness'], 'leaves')",
    "_run = pkgutil.resolve_name('pdca_harness.leaves:run_publish')",
    "exec('from pdca_harness import leaves')",
    "import pdca_harness\n_leaves = pdca_harness.leaves",
    "_run = leaves.run_publish",
)

#: An import of ``publish`` in three places that run while a module loads.
PUBLISH_AT_LOAD = (
    "from . import publish",
    "class _Loaded:\n    from . import publish",
    "def _f(publish=importlib.import_module('pdca_harness.publish')):\n    pass",
)


def run_at_load(tree: ast.Module) -> Iterator[ast.AST]:
    """Every node of ``tree`` that runs when the module is imported: all of it but the
    bodies of its functions and lambdas. A class body runs then, and so do a function's
    decorators, default values and (unless postponed) annotations."""
    todo: list[ast.AST] = [tree]
    while todo:
        node = todo.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            todo += [node.args, *node.decorator_list]
            if node.returns:
                todo.append(node.returns)
        elif isinstance(node, ast.Lambda):
            todo.append(node.args)
        else:
            todo += ast.iter_child_nodes(node)


@contextlib.contextmanager
def added(body: list[ast.stmt], snippet: str) -> Iterator[None]:
    """The statements of ``snippet`` at the top of ``body`` (a function's, a class's or
    the module's) while the block runs: the tree an edit that adds them there would leave.
    The tree is put back as it was afterwards."""
    statements = ast.parse(snippet).body
    body[:0] = statements
    try:
        yield
    finally:
        del body[:len(statements)]


class ThisCheckout(unittest.TestCase):
    def test_no_import_is_worse_than_the_baseline(self) -> None:
        imports, now, problems = ratchet.current()
        if problems:
            self.fail("\n".join(["", *problems]))
        allowed = ratchet.load(ratchet.BASELINE.read_text(encoding="utf-8"))
        worse = ratchet.grown(imports, now, allowed)
        if worse:
            self.fail("\n".join(["", *worse, "", ratchet.HOW_TO_FIX]))
        better = ratchet.shrunk(now, allowed)
        if better:      # passes, but asks for the baseline to follow
            said = "; ".join(better) + ". " + ratchet.HOW_TO_LOWER
            lead = "::warning title=import baseline::" if os.environ.get("GITHUB_ACTIONS") else ""
            print(f"\n{lead}{said}", file=sys.stderr)


class NeverReachLeaves(unittest.TestCase):
    def tree(self, module: str) -> ast.Module:
        path = ratchet.PACKAGE / f"{module}.py"
        self.assertTrue(path.is_file(), f"{module}.py is gone; take it out of "
                        "NEVER_REACH_LEAVES in tests/import_ratchet.py")
        return ast.parse(path.read_text(encoding="utf-8"))

    def test_no_extracted_module_reaches_leaves(self) -> None:
        for module in ratchet.NEVER_REACH_LEAVES:
            with self.subTest(module=module):
                self.assertEqual(ratchet.reaches(ast.walk(self.tree(module)), "leaves"), [],
                                 f"{module} reaches leaves, which it was split out of")

    def test_the_audit_catches_one_planted_in_every_function(self) -> None:
        for module in ratchet.NEVER_REACH_LEAVES:
            tree = self.tree(module)
            bodies = {f"{node.name}() at line {node.lineno}": node.body for node in ast.walk(tree)
                      if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
            self.assertNotEqual(bodies, {}, f"fixture check: {module} has no function")
            bodies["module level"] = tree.body
            for snippet in REACHES_LEAVES:
                # `bodies` came from a walk of the whole tree, so one of each body is enough.
                for where, body in bodies.items():
                    with added(body, snippet):
                        nodes = [n for statement in body for n in ast.walk(statement)]
                        self.assertNotEqual(ratchet.reaches(nodes, "leaves"), [],
                                            (module, snippet, where))

    def test_publisher_confine_does_not_import_publish_while_it_loads(self) -> None:
        # `publish` imports `leaves` when it loads. publisher_confine does import it lazily.
        tree = self.tree("publisher_confine")
        self.assertEqual(ratchet.reaches(run_at_load(tree), "publish"), [])
        self.assertNotEqual(ratchet.reaches(ast.walk(tree), "publish"), [],
                            "fixture check: it imports publish nowhere")
        for snippet in PUBLISH_AT_LOAD:
            with self.subTest(snippet=snippet), added(tree.body, snippet):
                self.assertNotEqual(ratchet.reaches(run_at_load(tree), "publish"), [])


class PlantedInTheRealSource(unittest.TestCase):
    """One edit to this package's own source, judged against the graph without it."""

    def judge(self, edits: dict[str, str]) -> tuple[list[str], list[str]]:
        sources = ratchet.read_sources()
        _, before, problems = ratchet.current(sources)
        self.assertEqual(problems, [])
        for module, code in edits.items():
            sources[module] = sources.get(module, "") + code
        imports, now, problems = ratchet.current(sources)
        self.assertEqual(problems, [])
        return ratchet.grown(imports, now, before), ratchet.shrunk(now, before)

    def test_a_lazy_upward_import_is_named(self) -> None:
        worse, _ = self.judge({"brief": "\ndef _planted():\n    from . import cli\n"})
        self.assertIn("new upward import: brief -> cli", worse)

    def test_a_module_that_joins_the_cycle_is_named_with_the_import(self) -> None:
        # Nothing upward here but `brief -> state` within a layer: only the cycle shows it.
        worse, _ = self.judge({"config": "\nfrom .brief import parse_fields\n",
                               "brief": "\nfrom .state import state\n"})
        joined = [w for w in worse if "joined the import cycle" in w]
        self.assertEqual(len(joined), 1, worse)
        self.assertIn("brief -> state", joined[0])

    def test_an_import_of_config_is_not_upward(self) -> None:
        worse, _ = self.judge({"lane": "\nfrom .config import Config\n"})
        self.assertEqual(worse, [])


class Rules(unittest.TestCase):
    LAYERS = {"a": "Records", "b": "Effects", "c": "Machine", "d": "Records"}

    def state(self, **sources: str) -> tuple[ratchet.Graph, State]:
        imports = ratchet.graph(sources)
        return imports, State(ratchet.upward(imports, self.LAYERS), ratchet.cycles(imports))

    def test_every_form_of_import_is_an_edge(self) -> None:
        for code in ("from . import b", "from .b import x", "import pdca_harness.b",
                     "from pdca_harness import b", "from pdca_harness.b import x",
                     "def f():\n    from . import b", "class C:\n    def f(self):\n        from .b import x",
                     "if 1:\n    from . import a, b as _b"):
            with self.subTest(code):
                self.assertEqual(ratchet.graph({"a": code, "b": ""})["a"], {"b"})
        for code in ("import b", "from b import x", "import os.b", "'from . import b'"):
            with self.subTest(code):
                self.assertEqual(ratchet.graph({"a": code, "b": ""})["a"], set())

    def test_modules_of_a_subpackage(self) -> None:
        got = ratchet.graph({"roles.reviewer": "from ..state import x\nfrom . import stub\n",
                             "roles.stub": "", "roles.__init__": "", "state": "from .roles import y"})
        self.assertEqual(got["roles.reviewer"], {"state", "roles.stub"})
        self.assertEqual(got["state"], {"roles.__init__"})

    def test_upward_grows_shrinks_and_stays(self) -> None:
        up = self.state(a="from . import b", b="", c="from . import a")
        none = self.state(a="", b="", c="from . import a")
        self.assertEqual(ratchet.grown(*up, none[1]), ["new upward import: a -> b"])
        self.assertEqual(ratchet.grown(*none, up[1]), [])
        self.assertEqual(ratchet.shrunk(none[1], up[1]), ["upward import gone: a -> b"])
        self.assertEqual((ratchet.grown(*up, up[1]), ratchet.shrunk(up[1], up[1])), ([], []))

    def test_a_cycle_grows_shrinks_and_falls_apart(self) -> None:
        two = self.state(a="from . import d", d="from . import a", b="from . import a", c="")
        three = self.state(a="from . import d, b", d="from . import a", b="from . import a", c="")
        none = self.state(a="from . import d", d="", b="", c="")
        self.assertIn("b joined the import cycle of 2 modules; held in it by: a -> b, b -> a",
                      ratchet.grown(*three, two[1]))
        self.assertEqual(ratchet.grown(*two, none[1]),
                         ["new import cycle: a, d; held in it by: a -> d, d -> a"])
        self.assertIn("out of every import cycle: b", ratchet.shrunk(two[1], three[1]))
        self.assertEqual(ratchet.grown(*two, three[1]), [])
        apart = State(set(), [{"a", "b"}, {"c", "d"}])
        whole = State(set(), [{"a", "b", "c", "d"}])
        self.assertEqual(ratchet.shrunk(apart, whole), ["an import cycle fell apart into smaller ones"])
        self.assertEqual(ratchet.lowered(apart, whole), apart)

    def test_lowering_takes_out_and_never_adds(self) -> None:
        now = State({("a", "b"), ("a", "c")}, [{"a", "b", "c"}])
        allowed = State({("a", "b"), ("b", "c")}, [{"a", "b", "d"}])
        self.assertEqual(ratchet.lowered(now, allowed), State({("a", "b")}, [{"a", "b"}]))
        self.assertEqual(ratchet.load(ratchet.dump(now)), now)

    def test_two_cycles_that_merge_both_stay_in_a_lowered_baseline(self) -> None:
        merged, apart = State(set(), [{"a", "b", "c", "d"}]), State(set(), [{"a", "b"}, {"c", "d"}])
        self.assertEqual(ratchet.lowered(merged, apart), apart)


class TheTable(unittest.TestCase):
    HEAD = "| Target layer | Modules today (lines) | Responsibility |\n|---|---|---|\n"

    def read(self, *rows: str, modules: tuple[str, ...] = ("state", "leaves")):
        return ratchet.read_layers("text\n\n" + self.HEAD + "\n".join(rows) + "\n\nafter\n", modules)

    def test_a_row_gives_each_module_its_layer(self) -> None:
        layers, problems = self.read(
            "| Records | `state.py` (1,562), `a.py` (3) | x |", "| Effects | `leaves.py` (9) | x |",
            "| Roles | prompts inside `leaves.py`; `roles/r.py` (1) | x |")
        self.assertEqual(problems, [])
        self.assertEqual(layers, {"state": "Records", "a": "Records", "leaves": "Effects",
                                  "roles.r": "Roles"})

    def test_what_is_wrong_is_said(self) -> None:
        state, leaves = "| Records | `state.py` (1) | x |", "| Effects | `leaves.py` (9) | x |"
        for rows, said in (((state,), "`leaves.py` has no row in the component table"),
                           ((state, leaves, "| Policies | `state.py` | x |"), "under both"),
                           ((state, "| Engine | `leaves.py` | x |"), "has a layer `Engine`")):
            with self.subTest(said):
                _, problems = self.read(*rows)
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(said, problems[0])
        self.assertIn("was not found", ratchet.read_layers("no table", ["state"])[1][0])

    def test_a_table_that_does_not_show_gives_no_layer(self) -> None:
        table = self.HEAD + "| Records | `state.py` (1) | x |\n"
        for hidden in (f"<!--\n{table}-->\n", f"```\n{table}```\n", f"````md\n```\n{table}````\n",
                       f"~~~\n```\n{table}~~~\n", f"<!--\n```\n{table}-->\n",
                       f"```\n<!--\n{table}```\n"):
            with self.subTest(hidden):
                self.assertIn("was not found", ratchet.read_layers(hidden, ["state"])[1][0])
                self.assertEqual(ratchet.read_layers(hidden + "\n" + table, ["state"]),
                                 ({"state": "Records"}, []))
        self.assertIn("was not found", ratchet.read_layers(f"<!--\n{table}", ["state"])[1][0])
        self.assertEqual(ratchet.read_layers(f"`<!--` opens one.\n\n{table}", ["state"])[1], [])

    def test_a_new_module_without_a_row_fails_by_name(self) -> None:
        sources = {**ratchet.read_sources(), "planted_module": "from . import cli\n"}
        _, _, problems = ratchet.current(sources)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("`planted_module.py` has no row", problems[0])


class TheCommand(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "baseline.json"
        # An upward import of our own, so the test outlives the last one of the package.
        self.sources = {**ratchet.read_sources(), "brief": "from . import cli\n"}
        self.real = ratchet.current(self.sources)[1]

    def run_it(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(ratchet, "BASELINE", self.file), \
                mock.patch.object(ratchet, "read_sources", return_value=self.sources), \
                contextlib.redirect_stdout(out):
            return ratchet.main(list(argv)), out.getvalue()

    def test_update_lowers_and_only_allow_growth_adds(self) -> None:
        gone, missing = ("state", "cli"), ("brief", "cli")
        self.file.write_text(ratchet.dump(State(
            self.real.upward - {missing} | {gone}, self.real.cycles)), encoding="utf-8")
        rc, said = self.run_it("--update")
        self.assertEqual(rc, 1, said)
        self.assertIn(f"new upward import: {ratchet.edge(missing)}", said)
        self.assertIn("--allow-growth", said)
        self.assertEqual(ratchet.load(self.file.read_text(encoding="utf-8")),
                         State(self.real.upward - {missing}, self.real.cycles))
        self.assertEqual(self.run_it("--update", "--allow-growth")[0], 0)
        self.assertEqual(ratchet.load(self.file.read_text(encoding="utf-8")), self.real)
        self.assertEqual(self.run_it()[0], 0)


if __name__ == "__main__":
    unittest.main()
