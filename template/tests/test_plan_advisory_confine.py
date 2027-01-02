"""A seeded plan advisory is held to what a confined Check leaf is (issue #1069).

The plan runner seeds a claude plan reviewer a fail-closed sandbox policy, but spawned it with
whatever argv, leaf keys, ``[families.*]`` table and environment it was configured with, and any
of those can keep the policy from holding. A Check leaf is refused there (#936). These tests
drive the real runner, with only the spawn stubbed, and pin:

* an argv, key or flow variable a Check leaf is refused for refuses the plan leaf too, and the
  bundle says so as it does for a Check leaf: never spawned, a settled error log, ``startup``;
* a ``[families.*]`` table can neither add flags to a seeded leaf nor switch its seed off;
* a leaf the runner seeds nothing (codex) is not touched by any of it;
* ``pdca doctor``'s row is that same reading.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pdca_harness import assemble, doctor, leaves, state
from pdca_harness.config import Config, LeafConfig

_REFUSED_ENV = ("NODE_OPTIONS", "CLAUDE_CODE_RESTRICTED")
_SCOPE = ["--setting-sources", "project"]


class PlanAdvisoryConfinement(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        clean = {k: v for k, v in os.environ.items() if k not in _REFUSED_ENV}
        patched = mock.patch.dict(os.environ, clean, clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        self.n = 0

    def _cfg(self, spec: dict, families: dict | None = None) -> Config:
        root = self.tmp
        return Config(
            root=root, bundle_root=root / "results", process_dir=root / "process",
            templates_dir=root / "templates", default_branch="main", tracker_system="github",
            tracker_url="", issue_id_example="#1", builder=LeafConfig(mode="stub"),
            reviewer=LeafConfig(mode="stub"), planner=LeafConfig(mode="stub", interactive=True),
            plan_advisory_leaves=[{"id": "lens", "mode": "command", "family": "claude",
                                   "argv": ["claude", "-p"], **spec}],
            families=families or {})

    def _run(self, cfg: Config) -> tuple[Path, list[dict], str]:
        """The plan-advisory pass over a fresh bundle: the bundle, each spawn, and stderr."""
        self.n += 1
        d = cfg.bundle(f"B{self.n}")
        d.mkdir(parents=True)
        (d / "brief.md").write_text("- **Slug:** x\n- **Defect:** y.\n", encoding="utf-8")
        spawned: list[dict] = []

        def fake(leaf, cwd, prompt, **kw):
            settings = Path(cwd) / ".claude" / "settings.json"
            spawned.append({"argv": list(leaf.argv), "extra": list(kw.get("extra_argv") or []),
                            "profile": kw.get("profile") or cfg.profile(leaf),
                            "seed": json.loads(settings.read_text(encoding="utf-8"))
                            if settings.exists() else None})
            (Path(cwd) / "plan-advisory-lens.md").write_text("# fine\n", encoding="utf-8")

        err = io.StringIO()
        with mock.patch.object(leaves, "_invoke_leaf_resilient", side_effect=fake), \
                contextlib.redirect_stderr(err):
            leaves.run_plan_advisory(d, cfg)
        return d, spawned, err.getvalue()

    def _assert_refused(self, cfg: Config, *names: str) -> str:
        d, spawned, err = self._run(cfg)
        self.assertEqual(spawned, [], "the leaf was spawned")
        text = leaves.plan_advisory_artifact(d, "lens").read_text(encoding="utf-8")
        log_path = d / "plan-advisory-lens.error.log"
        log = log_path.read_text(encoding="utf-8")
        for name in names:
            self.assertIn(name, text)
            self.assertIn(name, log)
        self.assertIn("did NOT spawn the leaf", log)
        self.assertNotIn("re-run the bundle's code", log)      # that is a Check leaf's account
        self.assertTrue(state.leaf_ran_and_failed(log_path), "the error log is not settled")
        self.assertEqual(assemble.leaf_status(text), "startup-empty")
        benefit = json.loads((d / "plan-advisory-benefit.json").read_text(encoding="utf-8"))
        self.assertIs(benefit["completed"], False)
        # Doctor reads the leaf as the runner does.
        (role, leaf), = doctor._plan_review_leaves(cfg)
        with contextlib.redirect_stderr(io.StringIO()):
            status, hint, required = doctor._plan_leaf_posture(cfg, leaf)
        self.assertEqual((role, status, required), ("plan-advisory:lens", doctor.MISSING, True))
        self.assertIn("not spawned", hint)
        return text + log + err + hint

    def test_a_refused_flow_variable_refuses_the_leaf_and_is_named_without_its_value(self) -> None:
        for name in _REFUSED_ENV:
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: "--secret-value"}):
                said = self._assert_refused(self._cfg({}), f"`{name}`")
                self.assertNotIn("--secret-value", said)

    def test_an_argv_that_is_no_shape_the_harness_confines_refuses_the_leaf(self) -> None:
        for argv, word in ((["npx", "claude", "-p"], '"npx"'),
                           (["claude", "-p", "--settings", "x.json"], '"--settings"'),
                           (["claude", "-p", "--setting-sources=user"], '"--setting-sources=user"'),
                           (["claude", "-p", "--dangerously-skip-permissions"],
                            '"--dangerously-skip-permissions"'),
                           (["env", "HOME=/x", "claude", "-p"], '"HOME=/x"'),
                           ([], "argv is empty")):
            with self.subTest(argv=argv):
                self._assert_refused(self._cfg({"argv": argv}), word)

    def test_a_leaf_key_that_would_be_an_option_refuses_the_leaf(self) -> None:
        for key in ("model", "effort", "agent"):
            with self.subTest(key=key):
                self._assert_refused(self._cfg({key: "--settings=x.json"}), f"`{key}`")

    def test_a_shape_the_harness_confines_still_runs_under_the_seed(self) -> None:
        _, (ran,), _ = self._run(self._cfg({"argv": ["claude", "-p", "--agent", "plan-reviewer",
                                                     "--allowedTools", "Read,Bash"]}))
        self.assertIs(ran["seed"]["sandbox"]["enabled"], True)
        self.assertEqual(ran["extra"], _SCOPE)

    def test_a_family_table_cannot_loosen_a_seeded_leaf(self) -> None:
        for family, table in (
                ("claude", {"settings_scope_argv": []}),
                ("claude", {"settings_scope_argv": ["--setting-sources", "user,project"]}),
                ("claude", {"stream_argv": ["--settings", "x.json"]}),
                ("mine", {"settings_scope_argv": ["--setting-sources", "user,project"],
                          "stream_argv": ["--settings", "x.json"]})):
            with self.subTest(family=family, table=table):
                cfg = self._cfg({"family": family}, {family: table})
                _, (ran,), err = self._run(cfg)
                self.assertIs(ran["seed"]["sandbox"]["enabled"], True)
                self.assertEqual(ran["extra"], _SCOPE)
                self.assertNotIn("--settings", ran["profile"].stream_argv)
                self.assertIn("ignored for this plan advisory", err)
                self.assertTrue(doctor._sandbox_expected(cfg, []))

    def test_a_leaf_the_runner_seeds_nothing_runs_as_it_did(self) -> None:
        cfg = self._cfg({"family": "codex", "argv": ["codex", "exec"]},
                        {"codex": {"stream_argv": ["--json", "--color=never"]}})
        with mock.patch.dict(os.environ, {name: "1" for name in _REFUSED_ENV}):
            _, (ran,), _ = self._run(cfg)
        self.assertIsNone(ran["seed"])
        self.assertEqual(ran["extra"], [])
        self.assertEqual(ran["profile"].stream_argv, ("--json", "--color=never"))


if __name__ == "__main__":
    unittest.main()
