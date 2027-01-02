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
* a fresh interpreter that imports it has neither ``leaves`` nor ``publish`` loaded. That its
  source never reaches ``leaves``, not even lazily, is checked where the harness is developed:
  the template repository's ``tests/test_import_direction.py`` (#1210).

The module under test is loaded inside each test (``importlib``), never at the top of this
file, so without the move each test fails an assertion rather than the file failing to
import.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import subprocess
import symtable
import sys
import types
import unittest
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
