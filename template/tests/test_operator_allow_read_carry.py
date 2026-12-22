"""An operator's `allowRead` is carried into a confined claude Check leaf's seed only when it
gives back nothing the harness denies, by either channel the harness writes: the sandbox's
`denyRead`, or a `Read(...)` rule in `permissions.deny` (#1006). `/proc` is denied by such a rule
alone, and an allow of it was carried, since only `denyRead` was compared.

Every cell runs a real Check site, the reviewer and an advisory, on a fake host (the shape of
`test_a_confined_leaf_carries_the_operators_own_read_denies` in `test_driver_slice.py`). The one
stand-in is the vendor CLI, which keeps the policy it finds in its cwd: that policy is what is
asserted, so no sandbox, `claude` binary or network is needed.

Run from template/:  PYTHONPATH=src python -m unittest tests.test_operator_allow_read_carry
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from pdca_harness import leaf_confine, leaves
from pdca_harness.config import Config, LeafConfig

TOY_BRIEF = Path(__file__).resolve().parents[1] / "examples" / "toy" / "brief.md"
# The template's claude reviewer argv (template/pdca.toml.jinja), a shape the harness confines.
CLAUDE_ARGV = ["claude", "-p", "--agent", "reviewer", "--permission-mode", "acceptEdits",
               "--allowedTools", "Read,Bash,Grep,Glob"]
SITES = ("reviewer", "advisory")


class OperatorAllowReadCarry(unittest.TestCase):

    def setUp(self) -> None:
        """A host of the test's own: the environment holds `PATH`, `HOME` (a link to the real
        home) and `CLAUDE_CONFIG_DIR` alone, and the password database names the real home."""
        tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.leaf = LeafConfig(mode="command", family="claude", agent="reviewer",
                               argv=list(CLAUDE_ARGV))
        self.cfg = Config(
            root=tmp, bundle_root=tmp / "results", process_dir=tmp / "process",
            templates_dir=tmp / "templates", default_branch="main", tracker_system="github",
            tracker_url="", issue_id_example="#1",
            builder=LeafConfig(mode="stub", family="claude"), reviewer=self.leaf)
        self.host = tmp / "host"
        self.home = self.host / "home"
        (self.home / ".claude" / "projects" / "-tmp-old-session").mkdir(parents=True)
        (self.host / "home-link").symlink_to(self.home, target_is_directory=True)
        self.enterContext(mock.patch.dict(os.environ, {
            "PATH": os.environ.get("PATH", ""), "HOME": str(self.host / "home-link"),
            "CLAUDE_CONFIG_DIR": str(self.host / "claude-config")}, clear=True))
        self.enterContext(mock.patch("pwd.getpwuid",
                                     return_value=mock.Mock(pw_dir=str(self.home))))

    def _seed(self, site: str, deny_read: str, allow: str) -> tuple[dict, str]:
        """One Check leaf at ``site``, run for an operator whose user settings hold this one
        `denyRead` and this one `allowRead`: the policy the leaf finds in its cwd as it starts,
        and what the harness said on stderr."""
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"sandbox": {
            "filesystem": {"denyRead": [deny_read], "allowRead": [allow]}}}), encoding="utf-8")
        d = self.cfg.bundle("ROW")
        shutil.rmtree(d, ignore_errors=True)            # a fresh bundle each time
        d.mkdir(parents=True)
        shutil.copyfile(TOY_BRIEF, d / "brief.md")
        (d / "patch.diff").write_text("x\n", encoding="utf-8")
        (d / "check-gates.json").write_text("{}\n", encoding="utf-8")
        seeds: list[dict] = []

        def vendor_cli(argv, *, cwd, **_kw):
            seed = Path(cwd) / ".claude" / "settings.json"
            seeds.append(json.loads(seed.read_text(encoding="utf-8")))
            for artifact in ("check-review.md", "check-advisory-lens.md"):
                (Path(cwd) / artifact).write_text("ok\n", encoding="utf-8")
            return 0, "", True

        err = io.StringIO()
        with mock.patch.object(leaves.progress, "run_with_heartbeat", vendor_cli), \
                redirect_stderr(err):
            if site == "reviewer":
                leaves._run_review_sandboxed(d, self.cfg)
            else:
                leaves._run_advisory_sandboxed(d, self.cfg, self.leaf, {"id": "lens"}, "lens")
        self.assertEqual(len(seeds), 1, f"the leaf did not start once: {err.getvalue()}")
        return seeds[0], err.getvalue()

    def _assert_dropped(self, deny_read: str, allow: str) -> None:
        for site in SITES:
            with self.subTest(allow=allow, site=site):
                seed, said = self._seed(site, deny_read, allow)
                self.assertEqual(seed["sandbox"]["filesystem"].get("allowRead", []), [],
                                 "carried, though the harness denies it")
                self.assertTrue(any("NOT carried" in line and f"allowRead {allow!r}" in line
                                    for line in said.splitlines()), f"not named: {said}")

    @staticmethod
    def _harness_also_writes(*rules: str):
        """The harness writes ``rules`` as well, the way it denies `/proc`: in `permissions.deny`,
        with no `denyRead` entry beside them, before the operator's own entries are looked at."""
        real = leaf_confine._deny_credentials

        def with_rules(policy: dict) -> dict:
            real(policy)["permissions"]["deny"].extend(rules)
            return policy

        return mock.patch.object(leaf_confine, "_deny_credentials", with_rules)

    # ---- not carried: a `Read(...)` rule of the harness's is in the way -----------------------

    @unittest.skipUnless(sys.platform.startswith("linux") and os.path.isdir("/proc/self"),
                         "needs Linux's /proc")
    def test_an_allow_that_reaches_proc_is_dropped(self) -> None:
        # Each lies inside the operator's own deny and every link on it resolves, so only the
        # harness's `Read(//proc/**)` can keep it out.
        (self.home / "p").symlink_to("/proc", target_is_directory=True)
        for deny_read, allow in (("/proc", "/proc"), ("/proc", "/proc/self"),
                                 ("/proc", "/srv/ro/../../proc/1"), ("~", "~/p/self")):
            self._assert_dropped(deny_read, allow)

    def test_an_allow_that_meets_any_other_read_rule_is_dropped(self) -> None:
        # Not a `/proc` special case. At the rule's path, under it, and above it; a `*` inside
        # the path counts as the directory before it, and a `?` as any one character.
        for rule, allow in (("Read(//srv/harness-only/**)", "/srv/harness-only"),
                            ("Read(//srv/harness-only/**)", "/srv/harness-only/x"),
                            ("Read(//srv/harness-only)", "/srv"),
                            ("Read(//srv/harness-only/*/*.jsonl)", "/srv/harness-only/session"),
                            ("Read(//srv/harness-only/*/memory/**)", "/srv/harness-only"),
                            ("Read(//srv/harness?only/**)", "/srv/harness@only/x")):
            with self.subTest(rule=rule), self._harness_also_writes(rule):
                self._assert_dropped("/srv", allow)

    def test_a_rule_counts_whatever_characters_its_path_holds(self) -> None:
        # Written by the harness's own formatter, which keeps every character but a glob one. A
        # rule read back with a regex is lost at a line break, and the allow under it carried.
        for name in ("line\nbreak", "line\r\nbreak", "paren)", "space "):
            path = leaf_confine._rule_path(f"/srv/{name}")
            for is_dir, allow in ((True, f"{path}/x"), (False, path), (False, "/srv")):
                rule = leaf_confine._read_rule(path, is_dir)
                with self.subTest(rule=rule), self._harness_also_writes(rule):
                    self._assert_dropped("/srv", allow)

    def test_a_rule_counts_where_its_path_resolves_too(self) -> None:
        # The harness's own policy, nothing added: with `profiles/work` the active config dir,
        # `profiles` is denied entry by entry, so a sibling linked in from another disk gets a
        # `Read(...)` rule under the link's name and no `denyRead` entry where it lies. Claude
        # Code applies that rule to where the link leads as well, and that is another login.
        profiles, disk = self.home / ".claude" / "profiles", self.host / "disk"
        (profiles / "work").mkdir(parents=True)
        (disk / "other").mkdir(parents=True)
        (profiles / "other").symlink_to(disk / "other", target_is_directory=True)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(profiles / "work")}):
            seed, _ = self._seed("reviewer", str(disk), str(disk / "other"))
            self.assertIn(f"Read(/{profiles}/other/**)", seed["permissions"]["deny"])
            self.assertNotIn(str(disk / "other"), seed["sandbox"]["filesystem"]["denyRead"])
            self._assert_dropped(str(disk), str(disk / "other"))

    def test_a_read_rule_that_names_no_absolute_path_lets_no_allow_through(self) -> None:
        # What such a rule denies cannot be told, so no allow can be told clear of it.
        for rule in ("Read", "Read(secrets/**)", "Read(~/secrets/**)"):
            with self.subTest(rule=rule), self._harness_also_writes(rule):
                self._assert_dropped("/srv", "/srv/pub")

    # ---- carried: nothing the harness denies is in the way ------------------------------------

    def test_an_allow_clear_of_every_harness_deny_is_carried(self) -> None:
        # In a seed that holds the config dir's wildcard rules, as every one does: the harness's
        # own, then one with a rule that is not in the way. Another tool's denies no reading; one
        # for a longer name, or with a `?` that leaves it a character short, is for another path.
        for rules in ((), ("Edit(//srv/ro/**)",), ("Bash(cat /srv/ro/pub)",),
                      ("Read(//srv/ro/pub-not/**)",), ("Read(//srv/ro/p?/**)",)):
            for site in SITES:
                with self.subTest(rules=rules, site=site), self._harness_also_writes(*rules):
                    seed, said = self._seed(site, "/srv/ro", "/srv/ro/pub")
                    self.assertTrue(self._wildcard_rules(seed))
                    self.assertEqual(seed["sandbox"]["filesystem"].get("allowRead"),
                                     ["/srv/ro/pub"], said)
                    self.assertNotIn("NOT carried", said)

    @staticmethod
    def _wildcard_rules(seed: dict) -> list[str]:
        """The path of each `Read(...)` rule with a `*` before its closing `/**`."""
        paths = [rule[len("Read(/"):-1].removesuffix("/**")
                 for rule in seed["permissions"]["deny"] if rule.startswith("Read(//")]
        return [path for path in paths if "*" in path]

    def test_every_wildcard_rule_lies_under_a_deny_read_of_the_harness(self) -> None:
        # Why a rule with a `*` in its path can count as the whole directory before it and still
        # cost the operator nothing: that directory is in `denyRead` already. One that is not
        # would drop allows its pattern never meets, so it has to fail here first.
        for site in SITES:
            with self.subTest(site=site):
                seed, _ = self._seed(site, "/srv/ro", "/srv/ro/pub")
                harness = [p for p in seed["sandbox"]["filesystem"]["denyRead"] if p != "/srv/ro"]
                rules = self._wildcard_rules(seed)
                self.assertTrue(rules)
                for path in rules:
                    before = path[:path.index("*")].rpartition("/")[0]
                    self.assertTrue(any(f"{before}/".startswith(f"{p}/") for p in harness),
                                    f"{path}: {before} is under no denyRead of the harness's")


if __name__ == "__main__":
    unittest.main()
