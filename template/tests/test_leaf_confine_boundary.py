"""The Check leaves' confinement is a module of its own (#1196, #505 §1).

The sandbox policy the reviewer, advisory and plan-advisory leaves run under (credential
read-denies, the operator's denies carried over, the Claude CLI argv/env confinement and the
settings seed) lived inside ``leaves.py``, so a change to a credential deny landed in the
same file as a prompt change and could not be reviewed or tested as a unit. These tests pin
the boundary:

* ``pdca_harness.leaf_confine`` defines every name of the cluster, and ``leaves.py`` defines
  none of them; the runner-side glue ``_confine_and_seed`` stays in ``leaves``;
* the module never imports ``leaves``, and a fresh interpreter importing it does not load it;
* every ``leaves.<name>`` a caller read before the move still resolves, to the same object;
* a patch on a moved name intercepts the call it intercepted before: on ``leaf_confine`` for
  a caller that moved, on ``leaves`` for the glue that stayed.

The module is located with ``importlib`` inside each test, never imported at load, so on a
tree without it every test fails an assertion instead of the file failing to import.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from pdca_harness import leaves

MODULE = "pdca_harness.leaf_confine"

#: Every top-level name the cluster defined in leaves.py (8066-9402 on origin/main).
MOVED = (
    "_CLAUDE_CLI_JS", "_CLAUDE_CONFIG_ENTRIES", "_CLAUDE_FLAGS", "_CLAUDE_LIST_OPTIONS",
    "_CLAUDE_PROJECTS", "_CLAUDE_PROJECT_DENIES", "_CLAUDE_SCOPE_ARGV", "_CLAUDE_VALUE_OPTIONS",
    "_CONTAINERS_UID_AUTH", "_CREDENTIAL_ENV_PATHS", "_CREDENTIAL_HOME_PATHS", "_Confinement",
    "_DENIED_ENV_VARS", "_KUBECONFIG_VAR", "_Kept", "_LEAF_VALUE_KEYS", "_LeafNotSpawned",
    "_NAME_UNSAFE", "_NOT_CLAUDE_FAMILIES", "_PATH_GLOB", "_PROC_READ_DENY", "_REFUSED_ENV",
    "_SEEDED_NETWORK_KEYS", "_allow_spellings", "_as_named", "_at_or_under",
    "_carry_operator_denies", "_check_leaf_confinement", "_claude_config_dirs",
    "_claude_config_entries", "_claude_config_read_rules", "_claude_project_entries",
    "_claude_projects_read_rules", "_credential_homes", "_credential_locations",
    "_deny_credentials", "_entries", "_entry_read_rules", "_holds", "_linked_out", "_meets",
    "_missing_value", "_names_claude_code", "_not_allowed", "_note_ignored_overrides",
    "_operator_denies", "_physical_twin", "_quoted", "_reaches", "_read_rule",
    "_read_rules_around", "_resolves", "_rule_name", "_rule_path", "_sandbox_argv",
    "_seed_plan_sandbox_settings", "_seed_sandbox_agents", "_seed_sandbox_gate_logs",
    "_seed_sandbox_settings", "_settings_scope_argv", "_spellings", "_spellings_along",
    "_unconfinable_argv", "_unconfinable_env", "_user_scope_paths", "_user_scope_read_rules",
    "_utf16", "_value",
)

#: Stays in leaves: it files a startup failure through `_FAIL_STARTUP`, `_memory_log_for` and
#: `_replace_record`, the only names the cluster used from the rest of leaves.
GLUE = "_confine_and_seed"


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


class LeafConfineBoundary(unittest.TestCase):
    def _source(self) -> str:
        spec = importlib.util.find_spec(MODULE)
        self.assertIsNotNone(spec, f"{MODULE} does not exist: the confinement is still in leaves")
        return Path(spec.origin).read_text(encoding="utf-8")

    def _module(self):
        self._source()
        return importlib.import_module(MODULE)

    def test_the_module_defines_every_moved_name(self) -> None:
        self.assertEqual(len(MOVED), 68)
        defined = _defined(ast.parse(self._source()))
        self.assertEqual(sorted(set(MOVED) - defined), [], f"{MODULE} does not define these")
        self.assertNotIn(GLUE, defined, "the runner-side glue moved with the policy")

    def test_leaves_defines_none_of_them_and_keeps_the_glue(self) -> None:
        defined = _defined(ast.parse(Path(leaves.__file__).read_text(encoding="utf-8")))
        self.assertEqual(sorted(defined & set(MOVED)), [],
                         "leaves.py still defines these: the policy is not a unit of its own")
        self.assertIn(GLUE, defined)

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

    def test_a_patch_on_the_module_reaches_a_caller_that_moved(self) -> None:
        # The seam test_driver_slice.py and test_plan_advisory.py patch `_entries` and
        # `_operator_denies` through: every caller moved, so the patch lives here now.
        module = self._module()
        policy = {"sandbox": {"filesystem": {"denyRead": []}, "credentials": {"envVars": []}},
                  "permissions": {"deny": []}}
        theirs = (["/operator/secret"], ["Read(//operator/secret)"], [], ["OPERATOR_TOKEN"])
        with mock.patch(f"{MODULE}._credential_homes", return_value=[]), \
                mock.patch(f"{MODULE}._operator_denies", return_value=theirs) as carried:
            module._carry_operator_denies(policy)
        carried.assert_called_once()
        self.assertEqual(policy["sandbox"]["filesystem"]["denyRead"], ["/operator/secret"])
        self.assertEqual(policy["permissions"]["deny"], ["Read(//operator/secret)"])
        self.assertEqual(policy["sandbox"]["credentials"]["envVars"],
                         [{"name": "OPERATOR_TOKEN", "mode": "deny"}])

    def test_a_patch_on_leaves_still_reaches_the_glue_left_there(self) -> None:
        # test_plan_advisory.py patches `leaves._seed_sandbox_settings`: both its callers
        # (`_seed_builder_settings`, `_confine_and_seed`) stayed in leaves and call it there.
        self._module()
        cfg, leaf, sandbox = object(), object(), Path("sandbox")
        confine = mock.Mock(profile="profile", confined=True, deny_always=False, codex=None)
        with mock.patch.object(leaves, "_check_leaf_confinement", return_value=confine), \
                mock.patch.object(leaves, "_seed_sandbox_settings", return_value=True) as seed, \
                mock.patch.object(leaves, "_sandbox_argv", return_value=["--flag"]) as argv:
            got = leaves._confine_and_seed(cfg, leaf, sandbox, Path("error.log"),
                                           mock.Mock(side_effect=AssertionError("refused")))
        seed.assert_called_once_with(cfg, sandbox, "profile", confined=True, deny_always=False)
        argv.assert_called_once_with(cfg, "profile", seeded=True, confined=True)
        self.assertEqual(got, (leaf, "profile", ["--flag"], None))   # no codex policy to prove


if __name__ == "__main__":
    unittest.main()
