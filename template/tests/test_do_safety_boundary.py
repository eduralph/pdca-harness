"""Do's input safety is a module of its own (#1197, #505 §1).

The bundle input hold, the copy-in of the builder's output, the bundle audit and planted-file
scrub, and the git-link safety around the builder's checkout (``_scan_git``,
``_git_redirects``, ``_put_back``) lived inside ``leaves.py``. That code is the check that a
builder could not redirect git or plant files, and it could not be reviewed or tested apart
from the leaf logic around it. These tests pin the boundary:

* ``pdca_harness.do_safety`` defines every name of the cluster, and ``leaves.py`` defines
  none of them; the leaf / launch logic in the Stay list remains defined in ``leaves``;
* the module never imports ``leaves``, and a fresh interpreter importing it does not load it;
* every ``leaves.<name>`` a caller read before the move still resolves, to the same object,
  ``DoRefused`` included as the same class;
* a patch on a moved name intercepts the call it intercepted before: on ``do_safety`` for a
  caller that moved (``_bring_in`` → ``_copy_in``), on ``leaves`` for a caller that stayed
  (``_sizer_hold`` → ``_take_hold``).

The module is located with ``importlib`` inside each test, never imported at load, so on a
tree without it every test fails an assertion instead of the file failing to import.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from pdca_harness import leaves

MODULE = "pdca_harness.do_safety"

#: Every top-level name that moves: the ones leaves.py:3379-5413 on origin/main defined, bar
#: the Stay list (93), and the 13 from earlier in leaves the cluster needs (``DO_OUTPUT_ENV``
#: to ``_refuse``, ``BUILD_ERROR_LOG`` and ``BUILD_MEMORY_LOG``).
MOVED = (
    "BUILD_ERROR_LOG", "BUILD_MEMORY_LOG", "DO_OUTPUT_ENV", "DO_OUTPUT_SUFFIX", "DoRefused",
    "_Audit", "_COMMONDIR", "_CONFIG_HEADER", "_CONFIG_KEY", "_CONFIG_PLAIN", "_CONFIG_READ_MAX",
    "_CONFIG_TRUE", "_COPY_IN_PREFIX", "_CopiedIn", "_GIT_LINKED", "_GIT_LINK_FILES",
    "_GIT_MOVED", "_GitLinks", "_HOLD_FILE_MAX", "_HOLD_TOTAL_MAX", "_HeldNode", "_Hold",
    "_LINK_READ_MAX", "_PAST_PLAN", "_PUT_BACK_PREFIX", "_REMOVING_PREFIX", "_SANDBOX_FAMILIES",
    "_SPARSE_KEYS", "_Seed", "_WRAPPER_WRITES", "_after_builder_line", "_audit_bundle",
    "_audit_known", "_audit_or_known", "_audited", "_backlink", "_bring_in", "_builder_left",
    "_bundle_listing", "_clean_after_builder", "_commondir_ok", "_config_lines", "_content",
    "_copy_in", "_copy_in_left_unsafe", "_delete_aside", "_dest_refusal", "_dir_id",
    "_do_owned_names", "_entry_nodes", "_fenced", "_fingerprint", "_git_hold_before_do",
    "_git_links", "_git_redirects", "_git_symlinks", "_gitdir_change", "_give_mode",
    "_in_place_target", "_inert", "_inside", "_is_link", "_is_snapshot", "_lane_expected",
    "_lane_git", "_left_to_do", "_link_state", "_lmode", "_lstat_id", "_make_parents", "_mine",
    "_moved", "_moves_work_tree", "_name_moved", "_new_copy", "_new_output_dir", "_not_git_line",
    "_odd_past_plan", "_output_base", "_output_entries", "_plain", "_plantable", "_planted_line",
    "_put_back", "_put_back_entry", "_put_back_file", "_put_back_said", "_put_back_tree",
    "_read_entries", "_read_held", "_read_max", "_refuse", "_refuse_unreadable", "_same",
    "_scan_git", "_scrub_planted", "_settings", "_static_common", "_steps", "_swap_in",
    "_take_hold", "_undo_copy_in", "_unlistable", "_unreadable", "_walk", "_worktree_entries",
)

#: The leaf / launch logic inside that range that stays in leaves: only ``do_build``,
#: ``_do_build_launch``, ``_builder_launch`` and ``_seed_claude_builder`` call them.
STAY = (
    "_seed_record", "_seed_changed", "_drop_output_dir", "_report_failed_do",
    "_target_checkout", "_builder_edit_root", "_unconfined_why",
)

#: Beside the range, and referenced by nothing in it: they stay too.
ALSO_STAY = ("_RetryHalt", "_hold_before_do")


def _defined(tree: ast.Module) -> set[str]:
    """The names a module DEFINES at top level (def, class, assignment), not the ones it
    imports; a top-level ``if``/``try``/``with`` block is still the top level."""
    names: set[str] = set()

    def bind(target: ast.AST) -> None:
        names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))

    def visit(body: list[ast.stmt]) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    bind(target)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                bind(node.target)
            elif isinstance(node, (ast.If, ast.Try, ast.With)):
                for block in ("body", "orelse", "finalbody"):
                    visit(getattr(node, block, []))
                for handler in getattr(node, "handlers", []):
                    visit(handler.body)

    visit(tree.body)
    return names


def _names_leaves(node: ast.AST) -> bool:
    """True iff an import statement (at any depth, a lazy one too) names ``leaves``."""
    if isinstance(node, ast.Import):
        return any("leaves" in alias.name.split(".") for alias in node.names)
    if isinstance(node, ast.ImportFrom):
        module = (node.module or "").split(".")
        return "leaves" in module or any(alias.name == "leaves" for alias in node.names)
    return False


class _Planted(Exception):
    """Raised by a patched seam, so a test sees which binding the call went through."""


class DoSafetyBoundary(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.d = self.tmp / "results" / "issue_7"
        self.d.mkdir(parents=True)
        (self.d / "brief.md").write_text("- **Test file:** tests/test_x.py\n", encoding="utf-8")

    def _source(self) -> str:
        spec = importlib.util.find_spec(MODULE)
        self.assertIsNotNone(spec, f"{MODULE} does not exist: the input safety is still in leaves")
        return Path(spec.origin).read_text(encoding="utf-8")

    def _module(self):
        self._source()
        return importlib.import_module(MODULE)

    def test_the_module_defines_every_moved_name(self) -> None:
        self.assertEqual((len(MOVED), len(set(MOVED))), (106, 106))
        defined = _defined(ast.parse(self._source()))
        self.assertEqual(sorted(set(MOVED) - defined), [], f"{MODULE} does not define these")
        self.assertEqual(sorted(defined & {*STAY, *ALSO_STAY}), [],
                         "the leaf / launch logic moved with the input safety")

    def test_leaves_defines_none_of_them_and_keeps_the_stay_list(self) -> None:
        defined = _defined(ast.parse(Path(leaves.__file__).read_text(encoding="utf-8")))
        self.assertEqual(sorted(defined & set(MOVED)), [],
                         "leaves.py still defines these: the input safety is no unit of its own")
        self.assertEqual(len(STAY), 7)
        self.assertEqual(sorted({*STAY, *ALSO_STAY} - defined), [],
                         "leaves.py no longer defines these, but they are leaf / launch logic")

    def test_the_module_never_imports_leaves(self) -> None:
        found = [f"line {node.lineno}" for node in ast.walk(ast.parse(self._source()))
                 if _names_leaves(node)]
        self.assertEqual(found, [], f"{MODULE} imports leaves: the dependency must run one way")

    def test_a_fresh_interpreter_imports_it_without_loading_leaves(self) -> None:
        src = str(Path(leaves.__file__).resolve().parents[1])
        probe = ("import sys; sys.path.insert(0, sys.argv[1]); import " + MODULE
                 + "; print('pdca_harness.leaves' in sys.modules)")
        done = subprocess.run([sys.executable, "-I", "-c", probe, src],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, f"{MODULE} does not import: {done.stderr}")
        self.assertEqual(done.stdout.strip(), "False", f"importing {MODULE} loads leaves")

    def test_every_leaves_name_still_resolves_to_the_moved_object(self) -> None:
        module = self._module()
        stale = [name for name in MOVED
                 if getattr(leaves, name, None) is not getattr(module, name, leaves)]
        self.assertEqual(stale, [], "leaves.<name> is missing or a second copy")

    def test_a_refusal_raised_there_is_leaves_do_refused(self) -> None:
        module = self._module()
        self.assertIs(leaves.DoRefused, module.DoRefused)
        err = io.StringIO()
        with redirect_stderr(err):
            refused = module._refuse(self.d, "a reason")
        self.assertIsInstance(refused, leaves.DoRefused)
        self.assertEqual(refused.output, "leaves: issue_7 — Do refused: a reason")
        self.assertEqual(err.getvalue(), "leaves: issue_7 — Do refused: a reason\n")

    def test_a_patch_on_the_module_reaches_a_caller_that_moved(self) -> None:
        # test_evidence_provenance.py patches `_copy_in` to act right after copy-in: its one
        # caller, `_bring_in`, moved, so the patch lives on the module now.
        module = self._module()
        staging = self.tmp / "out"
        staging.mkdir()
        (staging / "patch.diff").write_text("--- a\n+++ b\n", encoding="utf-8")
        owned = module._do_owned_names(self.d)
        before = module._bundle_listing(self.d, owned)
        hold = module._take_hold(self.d, before, owned)
        with mock.patch(f"{MODULE}._copy_in", side_effect=_Planted) as copy_in, \
                self.assertRaises(_Planted):
            module._bring_in(self.d, staging, before, owned, hold)
        copy_in.assert_called_once_with(self.d, staging, owned, [])
        self.assertFalse((self.d / "patch.diff").exists(), "the real copy-in ran")

    def test_a_patch_on_leaves_still_reaches_a_caller_that_stayed(self) -> None:
        # test_builder_sandbox_claude.py and test_gate_input_integrity.py patch
        # `leaves._take_hold`: its callers `_sizer_hold` and `_do_build_launch` stayed in
        # leaves and call it through the name leaves imports.
        self._module()
        held = object()
        with mock.patch.object(leaves, "_take_hold", return_value=held) as take_hold:
            got = leaves._sizer_hold(self.d, "sizer")
        got.window.close()     # no sizer is started here, so its record on disk goes (#1295)
        take_hold.assert_called_once_with(self.d, got.before, got.owned, who="sizer")
        self.assertIs(got.hold, held)


if __name__ == "__main__":
    unittest.main()
