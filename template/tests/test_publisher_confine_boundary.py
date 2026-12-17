"""The publisher's confinement code is a module of its own (issue #1195, #505 §1).

The publisher leaf's no-remote copy of the target, its environment scrub and its
git-version refusal are the trust boundary of publish (#931, #932). They lived inside
``leaves.py``, so none of it could be reviewed or imported without the whole leaf module.
They now live in ``pdca_harness.publisher_confine``, which ``leaves`` imports them from,
and which depends on neither ``leaves`` nor ``publish`` when it loads.

The move itself is asserted, over all 18 names and not a sample of them:

* the new module defines each name, and ``leaves.py`` binds none of them at module level
  except by importing it, so no second copy can survive;
* each ``leaves.<name>`` is the new module's own object, so a caller that reads one there
  (and ``leaves.run_publish``, which calls them) gets the moved code;
* the new module's source never reaches ``leaves``, a function body included. A lazy
  import sits in a function nothing here calls, so importing the module cannot show it:
  it is read off the source, and that reading is itself shown to catch one in every
  function;
* nothing the module runs while it loads imports ``publish``, and a fresh interpreter
  that imports it has neither ``leaves`` nor ``publish`` loaded.

The module under test is loaded inside each test (``importlib``), never at the top of this
file, so without the move each test fails an assertion rather than the file failing to
import.
"""

from __future__ import annotations

import ast
import contextlib
import importlib
import importlib.util
import json
import os
import re
import subprocess
import symtable
import sys
import types
import unittest
from collections.abc import Iterable, Iterator
from pathlib import Path

MODULE = "pdca_harness.publisher_confine"

#: Every top-level name of the cluster: the 17 that leaves.py:11147-11619 defined on the
#: base (3192c44), and ``_primary_checkout`` (leaves.py:1627 there), which moved with them.
CLUSTER = (
    "_PUBLISHER_DROP_NAMES", "_PUBLISHER_DROP_PREFIXES", "_PUBLISHER_MIN_GIT",
    "_GIT_VERSION_LINE", "_CMD_PATHEXT", "PUBLISH_COPY_INFIX", "PUBLISH_COPY_MARKER",
    "_publisher_drop_keys", "_publisher_scrub_env", "_writable", "_unlink_writable",
    "_rmtree_writable", "_remove_publisher_copy", "_discard_publisher_copy",
    "_publisher_copy", "_publisher_gits", "_publisher_git_refusal",
    "_primary_checkout",
)

#: A string that is a module's name, a relative one included, perhaps with an object in it
#: after a colon: ``pdca_harness.leaves``, ``.leaves``, ``leaves``,
#: ``pdca_harness.leaves:run_publish``. Text with anything else in it (a message that
#: starts ``leaves:``) is not one.
_MODULE_NAME = re.compile(r"\.*[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?::[A-Za-z_]\w*(?:\.\w+)*)?")

#: The built-ins that run source text: an import in that text is the module's own.
_RUNS_SOURCE = ("exec", "eval", "compile")

#: Ways for a module's source to reach ``leaves``. The audit must report every one of them,
#: wherever it sits. The first is the lazy import an earlier audit let through: it read
#: only the module a ``from`` import reads from, never the names it takes. The bare name
#: stands for a ``leaves`` bound out of the audit's sight (``from pdca_harness import *``).
_REACHES_LEAVES = (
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
_PUBLISH_AT_LOAD = (
    "from . import publish",
    "class _Loaded:\n    from . import publish",
    "def _f(publish=importlib.import_module('pdca_harness.publish')):\n    pass",
)


def _source(module: str) -> Path | None:
    """The source file of ``module``, found without importing it (only its package)."""
    spec = importlib.util.find_spec(module)
    return Path(spec.origin).resolve() if spec is not None and spec.origin else None


def _module_scope(path: Path) -> dict[str, symtable.Symbol]:
    """The names the module at ``path`` uses at module level, at any depth of ``if``,
    ``try``, ``for`` or ``with`` there. A symbol ``is_assigned()`` when the module defines
    it there (a def or class, or an assignment of any kind: ``=``, ``+=``, a ``for`` or
    ``with`` target, ``:=``, ``del``) and ``is_imported()`` when an import binds it; an
    import alone does not make it assigned."""
    table = symtable.symtable(path.read_text(encoding="utf-8"), str(path), "exec")
    return {symbol.get_name(): symbol for symbol in table.get_symbols()}


def _reaches(nodes: Iterable[ast.AST], module: str) -> list[str]:
    """Where ``nodes`` reach the harness's module ``module`` (``"leaves"``), one entry
    each: an import statement that names it in the module it reads from OR in a name it
    takes (``from pdca_harness import leaves`` names it only in the latter); a string that
    is its name as a module (``importlib.import_module("pdca_harness.leaves")``,
    ``sys.modules[".leaves"]``); a name or an attribute that is it (``leaves``,
    ``pdca_harness.leaves``); or source text run by ``exec`` / ``eval`` / ``compile`` that
    does one of these."""
    found: list[str] = []
    for node in nodes:
        if isinstance(node, ast.Import):
            named = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            named = [node.module or "", *(alias.name for alias in node.names)]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            named = [node.value] if _MODULE_NAME.fullmatch(node.value) else []
        elif isinstance(node, ast.Name):
            named = [node.id]
        elif isinstance(node, ast.Attribute):
            named = [node.attr]
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id in _RUNS_SOURCE and node.args
              and isinstance(node.args[0], ast.Constant)
              and isinstance(node.args[0].value, str)):
            try:
                ran = ast.parse(node.args[0].value)
            except (SyntaxError, ValueError):       # not source (ValueError: a NUL byte)
                continue
            named = [module] if _reaches(ast.walk(ran), module) else []
        else:
            continue
        if any(module in re.split(r"[.:]", name) for name in named):
            found.append(f"line {node.lineno}: {ast.unparse(node)}")
    return found


def _run_at_load(tree: ast.Module) -> Iterator[ast.AST]:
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
def _added(body: list[ast.stmt], snippet: str) -> Iterator[None]:
    """The statements of ``snippet`` at the top of ``body`` (a function's, a class's or
    the module's) while the block runs: the tree an edit that adds them there would leave.
    The tree is put back as it was afterwards."""
    statements = ast.parse(snippet).body
    body[:0] = statements
    try:
        yield
    finally:
        del body[:len(statements)]


class PublisherConfineBoundary(unittest.TestCase):
    def _module_source(self) -> Path:
        path = _source(MODULE)
        if path is None:
            self.fail(f"{MODULE} does not exist")
        return path

    def test_the_module_defines_every_name_of_the_cluster(self) -> None:
        scope = _module_scope(self._module_source())
        missing = [name for name in CLUSTER if name not in scope
                   or not scope[name].is_assigned() or scope[name].is_imported()]
        self.assertEqual(missing, [], f"{MODULE} does not define these")

    def test_leaves_binds_none_of_them_but_by_importing_them(self) -> None:
        leaves_py = _source("pdca_harness.leaves")
        if leaves_py is None:
            self.fail("pdca_harness.leaves does not exist")
        scope = _module_scope(leaves_py)
        second = [name for name in CLUSTER if name in scope and scope[name].is_assigned()]
        self.assertEqual(second, [], "leaves.py still defines these: a second copy")
        unbound = [name for name in CLUSTER
                   if name not in scope or not scope[name].is_imported()]
        self.assertEqual(unbound, [], "leaves.py does not import these")

    def test_each_leaves_name_is_the_modules_own_object(self) -> None:
        # Asked of `leaves` itself, for all 18, and not through any module that reads them
        # there (sweep.py reads three at this commit): such a caller may import them from
        # the new module instead (#1076) without this test changing.
        self._module_source()
        from pdca_harness import leaves
        confine = importlib.import_module(MODULE)
        for name in CLUSTER:
            with self.subTest(name=name):
                ours = getattr(confine, name, None)
                self.assertIsNotNone(ours, f"{MODULE} has no {name}")
                self.assertIs(getattr(leaves, name, None), ours)
                if isinstance(ours, types.FunctionType):
                    self.assertEqual(ours.__module__, MODULE)

    def test_its_source_never_reaches_leaves_not_even_lazily(self) -> None:
        tree = ast.parse(self._module_source().read_text(encoding="utf-8"))
        self.assertEqual(_reaches(ast.walk(tree), "leaves"), [],
                         f"{MODULE} reaches leaves, which imports it")

    def test_the_audit_catches_a_leaves_import_in_every_function(self) -> None:
        """``_reaches`` is all that stands between a lazy ``leaves`` import and a green
        run, so it must be able to fail on one. Each way to reach ``leaves``, added to the
        real module's tree at the top of every function's body (nested ones included) and
        at module level, is reported."""
        tree = ast.parse(self._module_source().read_text(encoding="utf-8"))
        functions = [node for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        top_level = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
        self.assertGreater(len(functions), len(top_level),
                           "fixture check: no function sits in another")
        bodies = {f"{node.name}() at line {node.lineno}": node.body for node in functions}
        bodies["module level"] = tree.body
        for snippet in _REACHES_LEAVES:
            for where, body in bodies.items():
                with self.subTest(snippet=snippet, where=where), _added(body, snippet):
                    self.assertNotEqual(_reaches(ast.walk(tree), "leaves"), [])

    def test_nothing_it_runs_at_load_imports_publish(self) -> None:
        tree = ast.parse(self._module_source().read_text(encoding="utf-8"))
        self.assertEqual(_reaches(_run_at_load(tree), "publish"), [],
                         f"{MODULE} imports publish, which imports leaves, while it loads")
        # It does import publish, lazily (_primary_checkout, _publisher_copy): only the
        # bodies those imports sit in are left out. Added where it runs at load, the same
        # import is reported, in a class body and in a default value too.
        lazy = [node for node in ast.walk(tree)
                if isinstance(node, (ast.Import, ast.ImportFrom))
                and _reaches([node], "publish")]
        self.assertNotEqual(lazy, [], "fixture check: it imports publish nowhere")
        for snippet in _PUBLISH_AT_LOAD:
            with self.subTest(snippet=snippet), _added(tree.body, snippet):
                self.assertNotEqual(_reaches(_run_at_load(tree), "publish"), [])

    def test_a_fresh_import_loads_neither_leaves_nor_publish(self) -> None:
        path = self._module_source()
        root = str(path.parent.parent)      # the directory the pdca_harness package is in
        probe = ("import importlib, json, sys\n"
                 "module = importlib.import_module(sys.argv[1])\n"
                 "print(json.dumps([module.__file__, sorted(sys.modules)]))\n")
        ran = subprocess.run([sys.executable, "-c", probe, MODULE], cwd=root,
                             env={**os.environ, "PYTHONPATH": root}, capture_output=True,
                             text=True, timeout=120)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        file, loaded = json.loads(ran.stdout.strip().splitlines()[-1])
        self.assertEqual(Path(file).resolve(), path,
                         "the fresh interpreter imported another copy of the module")
        harness = [name for name in loaded if name.split(".")[0] == "pdca_harness"]
        for name in ("pdca_harness.leaves", "pdca_harness.publish"):
            self.assertNotIn(name, harness, f"importing {MODULE} loaded {harness}")


if __name__ == "__main__":
    unittest.main()
