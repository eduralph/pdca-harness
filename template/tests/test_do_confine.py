"""Do builder worktree-confinement (issue #136, stdlib unittest).

Worktree isolation (#94) kept a cycle off the *target's* primary checkout, but
do_build ran the builder with cwd = the harness root and only *exposed*
$PDCA_WORKTREE — nothing confined a non-claude command builder's edits to the
worktree. #136 runs every command builder *in* the worktree (cwd), a contract
independent of family, so the produced patch.diff is confined to the worktree and
the host checkout is provably untouched. The real-git test uses a bare origin +
clone; no Claude, no network.
"""

from __future__ import annotations

import io
import shutil
import subprocess as sp
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from pdca_harness import leaves
from pdca_harness.config import Config, LeafConfig


def _cfg(root: Path, builder: LeafConfig) -> Config:
    return Config(
        root=root,
        bundle_root=root / "results",
        process_dir=root / "process",
        templates_dir=root / "templates",
        default_branch="main",
        tracker_system="github",
        tracker_url="",
        issue_id_example="1",
        builder=builder,
        reviewer=LeafConfig(mode="stub"),
        base_remote="origin",
    )


class DoBuildConfinement(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.primary = self.tmp / "checkout"
        origin = self.tmp / "origin.git"
        sp.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        sp.run(["git", "clone", "-q", str(origin), str(self.primary)], check=True)
        self._git("config", "user.email", "t@example.com")
        self._git("config", "user.name", "T")
        (self.primary / "file.txt").write_text("base\n", encoding="utf-8")
        self._git("add", "-A"); self._git("commit", "-q", "-m", "base")
        self._git("branch", "-M", "main"); self._git("push", "-q", "-u", "origin", "main")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, *a: str) -> None:
        sp.run(["git", "-C", str(self.primary), *a], check=True, capture_output=True)

    def _bundle(self, cfg: Config, iid: str = "WT") -> Path:
        d = cfg.bundle(iid)
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            "- **Slug:** s\n- **Repo + branch target:** org/repo @ main\n", encoding="utf-8")
        return d

    def test_command_builder_runs_in_the_worktree(self) -> None:
        # A non-claude command builder that writes a RELATIVE-path file lands it in the
        # worktree (its cwd), NOT the harness root — proving cwd-confinement (#136).
        builder = LeafConfig(
            mode="command", family="",
            argv=[sys.executable, "-c",
                  "import os; open('cwd-probe.txt', 'w').write(os.getcwd())"])
        cfg = _cfg(self.tmp, builder)
        cfg.repo_checkouts = {"org/repo": str(self.primary)}
        d = self._bundle(cfg)
        leaves.do_build(d, cfg)
        wt = self.tmp / "checkout.pdca-wt"
        probe = wt / "cwd-probe.txt"
        self.assertTrue(probe.exists(), "builder did not run in the worktree")
        self.assertEqual(probe.read_text(encoding="utf-8"), str(wt))  # cwd WAS the worktree
        self.assertFalse((cfg.root / "cwd-probe.txt").exists())       # not the harness root

    def test_claude_family_runs_in_its_output_directory_handed_its_seed(self) -> None:
        # #1054 supersedes #143's "the claude builder runs from the harness root so it can
        # discover its `builder` subagent + builder_guard hook under .claude/": it runs in its
        # Do output directory, every setting source and every MCP server off, and the driver
        # hands it its seed — the settings and the `builder` agent, the guard seeded beside
        # them — by flag. It is granted the worktree and, of its git dirs, what a commit writes.
        # Its argv names no agent and it has no `agent` key, so the driver selects the one it
        # hands over (`--agent builder`): otherwise that agent, with any guard hook on it, would
        # be only a subagent the session may never call.
        captured: dict = {}

        def fake_invoke(leaf, workdir, prompt, **kw):
            captured["workdir"] = workdir
            captured["extra_argv"] = kw.get("extra_argv")
            captured["env"] = dict(kw.get("env") or {})

        root = self.tmp / "instance"   # beside the checkout: the seed denies the instance root
        (root / ".claude" / "agents").mkdir(parents=True)
        (root / ".claude" / "agents" / "builder.md").write_text(
            "---\nname: builder\ndescription: The Do beat (test fixture).\n---\n\nBuild.\n",
            encoding="utf-8")
        builder = LeafConfig(mode="command", family="claude", argv=["claude", "-p"])
        cfg = _cfg(root, builder)
        cfg.repo_checkouts = {"org/repo": str(self.primary)}
        d = self._bundle(cfg)
        orig = leaves._invoke
        leaves._invoke = fake_invoke
        try:
            with redirect_stderr(io.StringIO()), \
                    mock.patch.object(leaves, "_sandbox_host_problem", return_value=""):
                leaves.do_build(d, cfg)        # "exited 0 but left no patch.diff"
        finally:
            leaves._invoke = orig
        wt = self.tmp / "checkout.pdca-wt"
        out = captured["env"].get("PDCA_DO_OUTPUT", "")
        self.assertTrue(out, "the claude builder was given no output directory")
        self.assertEqual(captured["workdir"], Path(out))                 # never the root
        lane, common = sp.run(["git", "-C", str(wt), "rev-parse", "--absolute-git-dir",
                               "--git-common-dir"], capture_output=True, text=True,
                              check=True).stdout.split()
        common = str((wt / common).resolve())
        self.assertEqual(captured["extra_argv"],
                         ["--add-dir", str(wt), "--add-dir", str(Path(lane).resolve()),
                          "--add-dir", f"{common}/objects", "--setting-sources", "",
                          "--strict-mcp-config", "--settings", f"{out}/.claude/settings.json",
                          "--agents", f"{out}/.claude/agents.json", "--agent", "builder"])

    def test_codex_family_gets_its_output_dir_not_the_bundle_as_a_writable_root(self) -> None:
        # #1031 supersedes #230 for codex: a sandboxing builder (codex `--sandbox
        # workspace-write`) runs *in* the worktree (cwd) and writes its outputs into an output
        # directory of its own (#976), granted via the family's grounding flag. The bundle dir
        # is no longer granted: `workspace-write` restricts writes, not reads, so codex still
        # reads brief.md there. Beside the output dir it is granted what a commit writes of the
        # lane's git dirs, and the temp roots are taken out of its sandbox.
        captured: dict = {}

        def fake_invoke(leaf, workdir, prompt, **kw):
            captured["workdir"] = workdir
            captured["extra_argv"] = kw.get("extra_argv")
            captured["env"] = dict(kw.get("env") or {})

        builder = LeafConfig(mode="command", family="codex",
                             argv=["codex", "exec", "--sandbox", "workspace-write"])
        cfg = _cfg(self.tmp, builder)
        cfg.repo_checkouts = {"org/repo": str(self.primary)}
        d = self._bundle(cfg)
        orig = leaves._invoke
        leaves._invoke = fake_invoke
        try:
            with redirect_stderr(io.StringIO()):  # "exited 0 but left no patch.diff"
                leaves.do_build(d, cfg)
        finally:
            leaves._invoke = orig
        wt = self.tmp / "checkout.pdca-wt"
        self.assertEqual(captured["workdir"], wt)                        # cwd confined (#136)
        extra = captured["extra_argv"]
        out = captured["env"].get("PDCA_DO_OUTPUT", "")                  # its output dir
        self.assertTrue(out, "the codex builder was given no output directory")
        self.assertEqual(extra[:2], ["--add-dir", out])
        self.assertNotIn(str(d), extra)                                  # no bundle grant
        lane = sp.run(["git", "-C", str(wt), "rev-parse", "--absolute-git-dir"],
                      capture_output=True, text=True, check=True).stdout.strip()
        common = (self.primary / ".git").resolve()
        self.assertEqual(extra[2:], ["--add-dir", str(Path(lane).resolve()),
                                     "--add-dir", str(common / "objects"),
                                     "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                                     "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true"])
        self.assertEqual(captured["env"].get("TMPDIR"), str(Path(out) / "tmp"))
        self.assertFalse(Path(out).resolve().is_relative_to(d.resolve()))
        self.assertFalse(Path(out).resolve().is_relative_to(wt.resolve()))


if __name__ == "__main__":
    unittest.main()
