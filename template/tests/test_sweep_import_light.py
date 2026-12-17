"""``sweep`` and doctor's footprint probes stay off the leaf machinery (issue #1076).

``doctor`` imports ``sweep`` lazily "so doctor stays import-light", but importing ``sweep``
loaded ``leaves`` (11.8k lines) and ``publish``, on three paths:

* directly: ``sweep`` imported ``leaves`` for the publisher copy's name infix, marker and
  removal, which live in ``publisher_confine`` since #1195;
* through ``integrate``, for the integration tree's infix and lock: ``integrate`` imports
  ``publish`` when it loads, and ``publish`` imports ``leaves``;
* when called: ``sweep.target_checkouts`` imported ``publish`` for its two target helpers,
  on every call, so both doctor probes loaded it even with no target to resolve.

Each check runs in a fresh interpreter (``sys.executable``) and reads back its
``sys.modules``, so a module this suite has already loaded cannot hide one, and the child
is shown to import the package from this checkout, not another copy on the path. The
fixture is a project whose bundle root holds ONE ``issue_*`` bundle naming a
``Repo + branch target``; its checkout (found by the sibling convention, with no
``[publisher.checkouts]``) has a lane and an integration tree beside it. Each probe's
result shows that it resolved that target, so ``_resolve_target`` and ``_checkout_path``
ran, and the footprint count shows the integration tree was found by its infix.

Nothing from ``pdca_harness`` is imported in this process, so without the fix each check
fails an assertion rather than the file failing to import.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

#: What none of the probes may load: the leaf machinery, and publish, which imports it.
HEAVY = ("pdca_harness.leaves", "pdca_harness.publish")

#: The modules the light layer was moved into: #1195's, and this issue's two.
LIGHT = ("pdca_harness.publisher_confine", "pdca_harness.targets", "pdca_harness.integ_tree")

#: Wraps a probe's body in the child: ``ROOT`` is the fixture project (``argv[1]``), and the
#: last line printed is the package's file, the probe's ``result`` and every loaded
#: ``pdca_harness`` module.
_PROLOGUE = ("import json, sys\n"
             "from pathlib import Path\n"
             "ROOT = Path(sys.argv[1])\n"
             "result = None\n")
_EPILOGUE = ("\nimport pdca_harness\n"
             "print(json.dumps([pdca_harness.__file__, result,\n"
             "                  sorted(m for m in sys.modules\n"
             "                         if m.split('.')[0] == 'pdca_harness')]))\n")


class SweepImportLight(unittest.TestCase):

    def setUp(self) -> None:
        spec = importlib.util.find_spec("pdca_harness")   # found, not imported
        self.assertIsNotNone(spec)
        self.assertTrue(spec.submodule_search_locations)
        self.package = Path(next(iter(spec.submodule_search_locations))).resolve()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / "proj"
        d = self.root / "results" / "issue_1076"
        d.mkdir(parents=True)
        (self.root / "pdca.toml").write_text('[project]\ndefault_branch = "main"\n',
                                             encoding="utf-8")
        (d / "brief.md").write_text("- **Slug:** sweep-import-light\n"
                                    "- **Repo + branch target:** org/checkout @ main\n",
                                    encoding="utf-8")
        # <root>/../checkout, the sibling convention, with one lane and one integration
        # tree beside it.
        self.checkout = self.tmp / "checkout"
        (self.checkout / ".git").mkdir(parents=True)
        (self.tmp / "checkout.pdca-wt").mkdir()
        (self.tmp / "checkout.pdca-integ-main").mkdir()

    def _child(self, body: str, *args: str) -> tuple[object, list[str]]:
        """Run ``body`` in a fresh interpreter; return its ``result`` and the
        ``pdca_harness`` modules loaded when it ended."""
        # Config.load honours PDCA_* overrides (PDCA_BUNDLE_ROOT moves the bundle root), and
        # a gate runs this with the driver's set: the child reads the fixture alone.
        env = {k: v for k, v in os.environ.items() if not k.startswith("PDCA_")}
        env["PYTHONPATH"] = str(self.package.parent)
        ran = subprocess.run([sys.executable, "-c", _PROLOGUE + body + _EPILOGUE,
                              str(self.root), *args],
                             cwd=self.package.parent, env=env, capture_output=True,
                             text=True, timeout=120)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        package, result, loaded = json.loads(ran.stdout.strip().splitlines()[-1])
        self.assertEqual(Path(package).resolve().parent, self.package,
                         "the fresh interpreter imported another copy of the package")
        return result, loaded

    def _assert_light(self, what: str, loaded: list[str]) -> None:
        for name in HEAVY:
            self.assertNotIn(name, loaded, f"{what} loaded {name}: {loaded}")

    def test_importing_sweep_loads_neither_leaves_nor_publish(self) -> None:
        _result, loaded = self._child("import pdca_harness.sweep\n")
        self.assertIn("pdca_harness.sweep", loaded)
        self._assert_light("importing sweep", loaded)

    def test_target_checkouts_resolves_without_publish(self) -> None:
        result, loaded = self._child(
            "from pdca_harness import sweep\n"
            "from pdca_harness.config import Config\n"
            "result = [str(p) for p in sweep.target_checkouts(Config.load(ROOT))]\n")
        self.assertEqual(result, [str(self.checkout)],
                         "the bundle's target was not resolved to its checkout")
        self._assert_light("sweep.target_checkouts", loaded)

    def test_footprint_counts_load_neither_leaves_nor_publish(self) -> None:
        result, loaded = self._child(
            "from pdca_harness import doctor\n"
            "from pdca_harness.config import Config\n"
            "result = list(doctor._footprint_counts(Config.load(ROOT)))\n")
        self.assertEqual(result, [1, 1, 0], "(lanes, integration trees, orphaned overflow)")
        self._assert_light("doctor._footprint_counts", loaded)

    def test_space_roots_load_neither_leaves_nor_publish(self) -> None:
        # `dev` is the probe's own default (`p.stat().st_dev`), recorded: the roots it
        # returns are what a plain call returns, and the paths it was asked about show
        # the target was resolved (one filesystem here, so the roots alone cannot).
        result, loaded = self._child(
            "from pdca_harness import doctor\n"
            "from pdca_harness.config import Config\n"
            "asked = []\n"
            "def dev(p):\n"
            "    asked.append(str(p))\n"
            "    return p.stat().st_dev\n"
            "roots = doctor._space_roots(Config.load(ROOT), dev=dev)\n"
            "result = [asked, [str(p) for p in roots]]\n")
        asked, roots = result
        self.assertEqual(asked, [str(self.root), str(self.checkout.parent)])
        self.assertEqual(roots, [str(self.root)])
        self._assert_light("doctor._space_roots", loaded)

    def test_the_light_modules_load_neither_leaves_nor_publish(self) -> None:
        for module in LIGHT:
            with self.subTest(module=module):
                _result, loaded = self._child("import importlib\n"
                                              "importlib.import_module(sys.argv[2])\n",
                                              module)
                self.assertIn(module, loaded)
                self._assert_light(f"importing {module}", loaded)

    def test_the_old_homes_bind_the_moved_objects(self) -> None:
        """``integrate`` and ``publish`` re-bind what moved, never a copy of it, so a patch
        of ``integrate.integ_lock`` still reaches ``fold`` and every ``publish.<name>``
        caller gets the moved code."""
        result, _loaded = self._child(
            "from pdca_harness import integ_tree, integrate, publish, targets\n"
            "result = {f'integrate.{n}': getattr(integrate, n) is getattr(integ_tree, n)\n"
            "          for n in ('INTEG_INFIX', 'integ_lock')}\n"
            "result.update({f'publish.{n}': getattr(publish, n) is getattr(targets, n)\n"
            "               for n in ('_checkout_path', '_resolve_target', '_slugify')})\n")
        self.assertEqual(result, dict.fromkeys(result, True))
        self.assertEqual(len(result), 5)


if __name__ == "__main__":
    unittest.main()
