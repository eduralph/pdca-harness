"""The tree the Do builder edits, and the git files that say where its repository is (#1029,
child 1 of #977).

#976 narrowed what the driver COPIES from the builder's output directory, not where the
builder runs or what it can reach. Two holes stayed open:

* With no worktree, every family ran in place at the instance root (`cfg.root`), so a builder
  could rewrite any bundle under `results/`; and when worktree isolation was expected but
  failed, Do quietly ran there too.
* A lane's git metadata lives under the PRIMARY checkout's `.git`, and nothing audited it: a
  builder could plant a `worktrees/*` redirect, rewrite the lane's `.git`, set a
  `core.worktree` that moves a work tree, or plant the scripts a relative `core.hooksPath` /
  `core.fsmonitor` names, and the driver's next lane git (`worktree._git`: `reset --hard`,
  `clean`, `worktree add`) then ran them, or wiped the directory named, with its own rights.

Now the builder edits the lane worktree or, with no worktree by design, the brief's target
checkout outside the instance; anything else refuses before launch. The target's git
metadata is checked before `worktree.ensure` runs any git (the lane's own state only once
the lane lock is held: whoever holds it may be part-way through making the lane), recorded
before launch, and checked and put back after the builder stops, each file against what it
read at launch; a redirect refuses copy-in, and what git itself does meanwhile in another
worktree (`worktree add` and the settings it copies, `remove`, `move`, `sparse-checkout`) is
neither undone nor refused. `worktree._git`, and the sweep's lane git through it, run no hook
and no fsmonitor, in the very tree they are handed (`--work-tree`). A builder with no sandbox
mechanism says so once per Do.

Offline fixture as in `test_evidence_provenance.py`: a temp instance root beside a local git
target, the builder faked by monkeypatching `leaves._invoke_leaf_resilient` (it records
`workdir`, `extra_argv` and `env`), each Do driven by `driver.advance` from PLANNED. Only
modules that exist on `main` are imported and a symbol the change adds is reached only
through `getattr`, so with the production change reverted every cell still loads and fails
on an assertion. The cells marked "control" pass both ways: they pin what must keep working.

Run from the template root:  PYTHONPATH=src python3 -m unittest tests.test_builder_sandbox
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess as sp
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import driver, leaves, state, sweep
from pdca_harness.config import Config, LeafConfig

OUT_ENV = "PDCA_DO_OUTPUT"
TEST_FILE = "tests/test_x.py"
REFUSED = getattr(leaves, "DoRefused", None) or type("DoRefusedMissing", (Exception,), {})
UNCONFINED = "ran unconfined"
#: The phrase every symbolic-link refusal carries (#1029).
RECREATE = "re-create that worktree from its real path"
#: One builder of each kind: a cwd-discovery family, a cwd-confined family with a sandbox of
#: its own, and one with no sandbox mechanism at all.
FAMILIES = (("claude", ["claude", "-p"]),
            ("codex", ["codex", "exec", "--sandbox", "workspace-write"]),
            ("generic", ["local-build"]))
#: What `git worktree add` writes into a linked worktree's `commondir`.
COMMONDIR = b"../..\n"
#: The line the check after the builder prints for each file it put back or removed, or
#: could not put back; group 1 is the path, as JSON.
PUT_BACK = re.compile(r'— ("(?:[^"\\]|\\.)*"), which git reads to find a repository and its '
                      r'settings, was changed while the builder ran; ')


def _claude_builder_ready(case: unittest.TestCase, root: Path) -> None:
    """What a claude Do builder needs since #1054: the instance's ``builder.md``, which Do
    hands it with ``--agents`` and refuses to start it without, and a host its sandbox starts
    on — faked, as the builder is, so the runner's own host decides no cell here."""
    agents = root / ".claude" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / "builder.md").write_text(
        "---\nname: builder\ndescription: The Do beat (test fixture).\n---\n\nBuild.\n",
        encoding="utf-8")
    host = mock.patch.object(leaves, "_sandbox_host_problem", return_value="")
    host.start()
    case.addCleanup(host.stop)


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
        reviewer=LeafConfig(mode="stub", family="codex"),
        base_remote="origin",
    )


def _inside(p: Path, parent: Path) -> bool:
    p, parent = Path(p).resolve(), Path(parent).resolve()
    return p == parent or p.is_relative_to(parent)


def _git_dir(tree: Path) -> Path:
    out = sp.run(["git", "-C", str(tree), "rev-parse", "--git-dir"], capture_output=True,
                 text=True, check=True).stdout.strip()
    return (Path(out) if Path(out).is_absolute() else tree / out).resolve()


def _tree(root: Path) -> dict[str, object]:
    """Every path at and under ``root``, read without following a link: ``"dir"``, a link's
    ``("link", target)``, or a file's bytes."""
    out: dict[str, object] = {}

    def walk(p: Path, rel: str) -> None:
        if p.is_symlink():
            out[rel] = ("link", os.readlink(p))
        elif p.is_dir():
            out[rel] = "dir"
            for name in sorted(os.listdir(p)):
                walk(p / name, f"{rel}/{name}")
        else:
            out[rel] = p.read_bytes()

    walk(root, ".")
    return out


def _put_back_under(err: str, root: Path) -> list[str]:
    """The lines of ``err`` saying a file at or under ``root`` was put back or removed, or
    could not be (:data:`PUT_BACK`)."""
    return [ln for ln in err.splitlines()
            if (m := PUT_BACK.search(ln))
            and (root == (p := Path(json.loads(m[1]))) or root in p.parents)]


def _stage(dest: Path) -> None:
    (dest / "patch.diff").write_text("--- a/f\n+++ b/f\n@@ staged @@\n", encoding="utf-8")
    (dest / "build-notes.md").write_text("# notes\n", encoding="utf-8")
    (dest / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
    (dest / TEST_FILE).write_text("def test_x():\n    assert True\n", encoding="utf-8")


class _Fake:
    """`leaves._invoke_leaf_resilient`, faked: one builder run. Records what it was launched
    with, runs ``act(record)``, stages its outputs into ``$PDCA_DO_OUTPUT`` and returns
    ``None`` (exit 0)."""

    def __init__(self, act=None) -> None:
        self.act = act
        self.calls: list[dict] = []

    def __call__(self, leaf, workdir, prompt, **kw):
        env = dict(kw.get("env") or {})
        out = env.get(OUT_ENV)
        rec = {"workdir": Path(workdir), "extra": list(kw.get("extra_argv") or []),
               "env": env, "prompt": prompt(1) if callable(prompt) else prompt}
        self.calls.append(rec)
        if self.act is not None:
            self.act(rec)
        if out:
            _stage(Path(out))
        return None


class _Case(unittest.TestCase):
    """A temp instance root beside a local git target (a clone with `main` on `origin`); one
    PLANNED bundle per Do. The lane worktree is `<tmp>/checkout.pdca-wt`."""

    family = "generic"
    argv: tuple[str, ...] = ("local-build",)

    def setUp(self) -> None:
        # Resolved: the driver reads the target checkout's real path (`publish._checkout_path`),
        # and the cells compare paths it prints (macOS's `/var` is a link to `/private/var`).
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "instance"
        self.root.mkdir()
        _claude_builder_ready(self, self.root)
        self.primary = self.tmp / "checkout"
        origin = self.tmp / "origin.git"
        sp.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        sp.run(["git", "clone", "-q", str(origin), str(self.primary)], check=True,
               capture_output=True)
        for args in (("config", "user.email", "t@example.com"), ("config", "user.name", "T")):
            self._git(*args)
        (self.primary / "f").write_text("base\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "base")
        self._git("branch", "-M", "main")
        self._git("push", "-q", "-u", "origin", "main")
        self.common = (self.primary / ".git").resolve()
        self.cfg = _cfg(self.root, LeafConfig(mode="command", family=self.family,
                                              argv=list(self.argv)))
        self.cfg.repo_checkouts = {"org/repo": str(self.primary)}
        self.wt = self.tmp / "checkout.pdca-wt"
        self.n = 0
        self.d = self._bundle()

    def _git(self, *a: str, cwd: Path | None = None) -> str:
        return sp.run(["git", "-C", str(cwd or self.primary), *a], check=True,
                      capture_output=True, text=True).stdout

    def _bundle(self, target: bool = True) -> Path:
        self.n += 1
        d = self.cfg.bundle(f"SB{self.n}")
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            "- **Slug:** builder-sandbox\n"
            + ("- **Repo + branch target:** org/repo @ main\n" if target else "")
            + f"- **Test file:** {TEST_FILE}\n", encoding="utf-8")
        return d

    def _use(self, family: str, argv: list[str]) -> None:
        self.cfg.builder = LeafConfig(mode="command", family=family, argv=list(argv))

    def _do(self, fake, d: Path | None = None) -> tuple[str, BaseException | None]:
        """One `driver.advance` from PLANNED with ``fake`` as the builder: (stderr, raised)."""
        d = self.d if d is None else d
        self.assertEqual(state.state(d), state.PLANNED)
        err, raised = io.StringIO(), None
        with mock.patch.object(leaves, "_invoke_leaf_resilient", fake), \
                mock.patch.object(leaves.time, "sleep"), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            try:
                driver.advance(d, self.cfg)
            except Exception as exc:  # noqa: BLE001 — each cell says which it expects
                raised = exc
        return err.getvalue(), raised

    def _launched(self, fake: _Fake | None = None) -> tuple[dict, str]:
        """A clean Do that reached BUILT; its launch record and stderr."""
        fake = fake or _Fake()
        err, raised = self._do(fake)
        self.assertTrue(fake.calls, f"the builder was never launched: {raised!r}\n{err}")
        self.assertIsNone(raised, f"{raised!r}\n{err}")
        self.assertEqual(state.state(self.d), state.BUILT, err)
        return fake.calls[0], err

    def _refused_before_launch(self, fake: _Fake, err: str, raised, *words: str) -> None:
        self.assertEqual(len(fake.calls), 0, f"the builder was launched\n{err}")
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self.assertEqual(state.state(self.d), state.PLANNED)
        for word in words:
            self.assertIn(word, err)

    def _copy_in_refused(self, act) -> str:
        """A Do whose builder runs ``act`` and exits 0, and whose copy-in is refused."""
        fake = _Fake(act=act)
        err, raised = self._do(fake)
        self.assertEqual(len(fake.calls), 1, f"{raised!r}\n{err}")
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self.assertEqual(state.state(self.d), state.PLANNED)
        self.assertFalse((self.d / "patch.diff").exists(), "copy-in went ahead")
        return err

    def _lane_entry(self) -> Path:
        return _git_dir(self.wt)

    def _other_lane(self, name: str = "other-lane") -> Path:
        """Another worktree of the target, there before this Do: its git dir is recorded."""
        other = self.tmp / name
        self._git("worktree", "add", "-q", "--detach", str(other), "origin/main")
        return other

    def _new_lane_then_bundle(self) -> None:
        """Run one clean Do so the lane and its git dir exist, then start a new bundle."""
        self._launched()
        self.d = self._bundle()

    def _ensure_spy(self):
        return mock.patch.object(leaves.worktree, "ensure", wraps=leaves.worktree.ensure)

    def _half_added(self, name: str = "adding") -> Path:
        """A git dir as `git worktree add` leaves it for a moment (another lane's, or a gate's
        overflow tree): `locked`, and a `gitdir` naming the tree's `.git`, which is not
        written yet; no `commondir` yet."""
        entry = self.common / "worktrees" / name
        entry.mkdir(parents=True)
        (entry / "locked").write_bytes(b"initializing\n")
        (entry / "gitdir").write_bytes(f"{self.tmp / name}/.git\n".encode())
        return entry

    def _hooks_to_plant(self, marker: Path):
        """Point the target's config at husky's relative hooks path and at an fsmonitor in
        the tree; returns the builder's act that plants marker-writing scripts in the lane."""
        self._git("config", "core.hooksPath", ".husky/_")
        self._git("config", "core.fsmonitor", ".husky/fsmonitor")
        script = f"#!/bin/sh\necho \"$0\" >> '{marker}'\nexit 1\n"

        def plant(rec: dict) -> None:  # the lane is the builder's to write
            hooks = self.wt / ".husky" / "_"
            hooks.mkdir(parents=True)
            for hook in (hooks / "post-index-change", hooks / "post-checkout",
                         hooks / "reference-transaction", self.wt / ".husky" / "fsmonitor"):
                hook.write_text(script, encoding="utf-8")
                hook.chmod(0o755)

        return plant

    def _the_plant_runs(self, marker: Path) -> None:
        """The fixture holds the fault: git run with the lane's own config runs the plant."""
        sp.run(["git", "-C", str(self.wt), "status", "--porcelain"], capture_output=True)
        self.assertTrue(marker.exists(), "the planted fsmonitor command never ran")
        marker.unlink()


# --------------------------------------------------------------------------------------
# No worktree, by design: the builder edits the target checkout, never the instance root.
# --------------------------------------------------------------------------------------
class NoWorktreeByDesign(_Case):

    def _assert_edits(self, target: Path) -> None:
        for family, argv in FAMILIES:
            with self.subTest(family=family):
                self._use(family, argv)
                self.d = self._bundle()
                rec, _err = self._launched()
                self.assertNotIn("PDCA_WORKTREE", rec["env"])
                self.assertIn(str(target), rec["prompt"], "the prompt does not name the tree")
                if family == "claude":
                    # Claude runs in its Do output directory (#1054), never the instance
                    # root; it is granted the target checkout by its grounding flag.
                    self.assertEqual(str(rec["workdir"]), rec["env"].get("PDCA_DO_OUTPUT"))
                    self.assertFalse(_inside(rec["workdir"], self.root))
                    self.assertIn(str(target), rec["extra"], "the target was not granted")
                    i = rec["extra"].index(str(target))
                    self.assertEqual(rec["extra"][i - 1], "--add-dir")
                else:
                    self.assertEqual(rec["workdir"].resolve(), target.resolve(),
                                     "a non-claude builder did not run in the target")
                    self.assertFalse(_inside(rec["workdir"], self.root))

    def test_a_git_target_with_worktrees_off_is_edited_in_place(self) -> None:
        self.cfg.worktree = False
        self._assert_edits(self.primary)
        self.assertFalse(self.wt.exists(), "a worktree was made with isolation off")

    def test_a_target_that_is_no_git_checkout_is_edited_in_place(self) -> None:
        plain = self.tmp / "plain"
        plain.mkdir()
        self.cfg.repo_checkouts = {"org/repo": str(plain)}
        self.assertTrue(self.cfg.worktree)  # on, but the target is no git checkout
        self._assert_edits(plain)


class NoWorktreeRefusals(_Case):
    """Each refused before launch: the builder is never called, the bundle stays PLANNED and
    the line names the fix. None depends on `worktree.ensure`, so each is refused before Do
    writes anything: no attempt is recorded."""

    def setUp(self) -> None:
        super().setUp()
        self.cfg.worktree = False

    def _refused_before_launch(self, fake: _Fake, err: str, raised, *words: str) -> None:
        super()._refused_before_launch(fake, err, raised, *words)
        self.assertFalse((self.d / "loop-telemetry.json").exists(),
                         "Do wrote its attempt record before it refused")

    def test_a_target_under_the_instance_root_is_refused(self) -> None:
        inside = self.root / "vendored"
        inside.mkdir()
        self.cfg.repo_checkouts = {"org/repo": str(inside)}
        fake = _Fake()
        err, raised = self._do(fake)
        self._refused_before_launch(fake, err, raised, "instance root",
                                    "Clone the target outside the instance")

    def test_a_target_that_does_not_exist_is_refused(self) -> None:
        self.cfg.repo_checkouts = {"org/repo": str(self.tmp / "not-cloned")}
        fake = _Fake()
        err, raised = self._do(fake)
        self._refused_before_launch(fake, err, raised, "Clone the target")

    def test_a_brief_with_no_target_is_refused(self) -> None:
        # Such a bundle used to edit in place at the instance root.
        self.d = self._bundle(target=False)
        fake = _Fake()
        err, raised = self._do(fake)
        self._refused_before_launch(fake, err, raised, "Repo + branch target")

    def test_a_target_that_holds_the_instance_is_refused(self) -> None:
        self._instance_in(self.primary)
        fake = _Fake()
        err, raised = self._do(fake)
        self._refused_before_launch(fake, err, raised, "Move the instance",
                                    "out of the target checkout")

    def _instance_in(self, outer: Path) -> None:
        """Move this case's instance into ``outer`` (the monorepo layout)."""
        inner = outer / "pdca-instance"
        inner.mkdir()
        self.cfg.root, self.cfg.bundle_root = inner, inner / "results"
        self.d = self._bundle()


# --------------------------------------------------------------------------------------
# A lane: isolation failure and the monorepo layout refuse for every family.
# --------------------------------------------------------------------------------------
class WithALane(_Case):

    def test_an_isolation_failure_refuses_and_never_edits_the_primary(self) -> None:
        for family, argv in FAMILIES:
            with self.subTest(family=family):
                self._use(family, argv)
                self.d = self._bundle()
                fake = _Fake()
                with mock.patch.object(leaves.worktree, "ensure", return_value=None):
                    err, raised = self._do(fake)
                self._refused_before_launch(fake, err, raised, "made no worktree",
                                            "worktree failure")
                self.assertFalse((self.d / "loop-telemetry.json").exists(),
                                 "a Do refused before launch counted an attempt")

    def test_an_instance_inside_the_lanes_primary_checkout_is_refused(self) -> None:
        inner = self.primary / "pdca-instance"
        inner.mkdir()
        self.cfg.root, self.cfg.bundle_root = inner, inner / "results"
        for family, argv in FAMILIES:
            with self.subTest(family=family):
                self._use(family, argv)
                self.d = self._bundle()
                fake = _Fake()
                with self._ensure_spy() as ensure:
                    err, raised = self._do(fake)
                ensure.assert_not_called()
                self._refused_before_launch(fake, err, raised, "Move the instance")

    def test_a_lane_launch_is_unchanged(self) -> None:
        rec, _err = self._launched()
        self.assertEqual(rec["workdir"], self.wt)
        self.assertEqual(rec["env"].get("PDCA_WORKTREE"), str(self.wt))


# --------------------------------------------------------------------------------------
# The hold before Do: before `worktree.ensure` and before any lane git runs.
# --------------------------------------------------------------------------------------
class TheHoldBeforeDo(_Case):

    def _held(self, *words: str) -> str:
        fake = _Fake()
        with self._ensure_spy() as ensure:
            err, raised = self._do(fake)
        ensure.assert_not_called()
        self._refused_before_launch(fake, err, raised, *words)
        return err

    def test_a_commondir_in_the_common_dir_holds_do(self) -> None:
        (self.common / "commondir").write_bytes(b"/elsewhere/.git\n")
        self._held(json.dumps(str(self.common / "commondir")))

    def test_an_existing_entry_whose_commondir_is_wrong_holds_do(self) -> None:
        self._new_lane_then_bundle()
        cd = self._lane_entry() / "commondir"
        # The absolute one names another repository that is really there (the origin).
        for label, bad in (("elsewhere", b"../../../other/.git\n"),
                           ("another repository, absolute",
                            f"{self.tmp / 'origin.git'}\n".encode()),
                           ("missing", None)):
            with self.subTest(label):
                if bad is None:
                    cd.unlink()
                else:
                    cd.write_bytes(bad)
                self._held(json.dumps(str(cd)))
                cd.write_bytes(COMMONDIR)

    def test_a_commondir_naming_the_same_repository_another_way_does_not_hold_do(self) -> None:
        # Control: git reads `commondir` relative to the git dir, or as an absolute path, so
        # the absolute path of this repository's common dir names the same repository (some
        # tools write it so). It neither holds Do nor is rewritten once the builder stops.
        self._new_lane_then_bundle()
        same = f"{self.common}\n".encode()
        cds = (_git_dir(self._other_lane()) / "commondir", self._lane_entry() / "commondir")
        for cd in cds:
            cd.write_bytes(same)
        self.assertEqual(sp.run(["git", "-C", str(self.wt), "status", "--porcelain"],
                                capture_output=True).returncode, 0, "git does not take it")
        _rec, err = self._launched()
        for cd in cds:
            self.assertEqual(cd.read_bytes(), same, "it was rewritten")
        self.assertNotIn("was changed while the builder ran", err)

    def test_a_lane_the_lock_holder_is_still_making_does_not_refuse_do_before_the_lock(
            self) -> None:
        # Control: whoever holds the lane lock may be part-way through `git worktree add` of
        # the lane (its git dir has no `commondir` yet). Do waits for that lock, and only then
        # checks the lane, which is whole by then.
        self._new_lane_then_bundle()
        cd = self._lane_entry() / "commondir"
        cd.unlink()  # the holder's `git worktree add`, part-way
        real = leaves.worktree.lane_lock

        @contextlib.contextmanager
        def finish_then_lock(d, cfg, *, wait):
            cd.write_bytes(COMMONDIR)  # the holder finishes it and lets the lock go
            with real(d, cfg, wait=wait):
                yield

        with mock.patch.object(leaves.worktree, "lane_lock", finish_then_lock):
            self._launched()

    def test_a_lane_config_worktree_that_sets_a_work_tree_holds_do(self) -> None:
        # Git never copies `core.worktree` into a git dir it adds; in the lane's own git dir it
        # would send the lane's git to another directory. One that cannot be read as plain
        # settings (a setting on its header's line) cannot be shown not to.
        self._git("config", "extensions.worktreeConfig", "true")
        self._new_lane_then_bundle()
        cw = self._lane_entry() / "config.worktree"
        victim = self.tmp / "victim"
        for label, text in (("a core.worktree line", f"[core]\n\tworktree = {victim}\n"),
                            ("on the header's line", f"[core] worktree = {victim}\n")):
            with self.subTest(label):
                cw.write_bytes(text.encode())
                self._held(json.dumps(str(cw)))
                cw.unlink()

    def test_a_main_checkout_config_worktree_that_moves_its_work_tree_holds_do(self) -> None:
        # The main checkout's own settings apply in the target checkout, where the driver,
        # publish and a person run git. A `core.worktree` there that names another directory
        # holds Do; one naming the checkout itself (here as git reads `..`, from the git dir)
        # does not.
        self._git("config", "extensions.worktreeConfig", "true")
        main = self.common / "config.worktree"
        victim = self.tmp / "victim"
        victim.mkdir()
        main.write_bytes(f"[core]\n\tworktree = {victim}\n".encode())
        top = self._git("rev-parse", "--show-toplevel").strip()
        self.assertEqual(Path(top).resolve(), victim, "the fixture moves no work tree")
        self._held(json.dumps(str(main)))
        main.write_bytes(b"[core]\n\tworktree = ..\n")  # control: the checkout itself
        self._launched()

    def test_an_existing_entry_whose_gitdir_is_over_the_cap_holds_do(self) -> None:
        # 1 MiB, not more: with the change reverted, `worktree.ensure`'s `git fetch` lists the
        # worktrees and reads each `gitdir` whole. The after-check cell below reads a 64 GiB one.
        self._new_lane_then_bundle()
        gitdir = self._lane_entry() / "gitdir"
        with open(gitdir, "wb") as fh:
            fh.truncate(1 << 20)
        self._held(json.dumps(str(gitdir)))

    @unittest.skipIf(os.geteuid() == 0, "root can read any file")
    def test_an_existing_entry_whose_gitdir_is_unreadable_holds_do(self) -> None:
        self._new_lane_then_bundle()
        gitdir = self._lane_entry() / "gitdir"
        gitdir.chmod(0)
        self.addCleanup(gitdir.chmod, 0o644)
        self._held(json.dumps(str(gitdir)))

    def test_another_worktrees_gitdir_that_does_not_lead_back_holds_do(self) -> None:
        # A readable `gitdir` of a worktree that is not this Do's lane, naming an existing
        # tree that does not name it back: git never leaves one (`worktree list`, `remove`
        # and `prune` find that worktree by it).
        self._new_lane_then_bundle()
        gitdir = _git_dir(self._other_lane()) / "gitdir"
        was = gitdir.read_bytes()
        plain = self.tmp / "plain-file"
        plain.write_bytes(b"not a gitfile\n")
        for label, bad in (("the primary's .git directory", self.primary / ".git"),
                           ("the lane's .git, which names the lane's git dir", self.wt / ".git"),
                           ("a file that is no .git", plain)):
            with self.subTest(label):
                gitdir.write_bytes(f"{bad}\n".encode())
                self._held(json.dumps(str(gitdir)))
                gitdir.write_bytes(was)

    def test_a_deleted_worktree_does_not_hold_do(self) -> None:
        # Control: a worktree removed without git (its tree deleted) leaves a `gitdir` naming
        # nothing — git's own state, which `git worktree prune` clears.
        other = self._other_lane()
        shutil.rmtree(other)
        self._launched()

    def test_a_worktree_git_is_still_adding_does_not_hold_do(self) -> None:
        # Control: another lane's `git worktree add`, part-way: no `commondir` yet.
        entry = self._half_added()
        _rec, err = self._launched()
        self.assertFalse(os.path.lexists(entry / "commondir"), "Do wrote into it")
        self.assertNotIn("Do refused", err)

    def test_a_redirect_planted_while_do_waited_for_the_lane_lock_holds_do(self) -> None:
        # What `do_build` read before it waited for the lane lock can be stale by the time it
        # holds the lock: the hold is made again there, before `worktree.ensure` runs git.
        self._new_lane_then_bundle()
        cd = self._lane_entry() / "commondir"
        real = leaves.worktree.lane_lock

        @contextlib.contextmanager
        def lock_then_plant(d, cfg, *, wait):
            with real(d, cfg, wait=wait):
                cd.write_bytes(b"../../../other/.git\n")  # what another run left meanwhile
                yield

        with mock.patch.object(leaves.worktree, "lane_lock", lock_then_plant):
            self._held(json.dumps(str(cd)))

    def test_a_symlink_in_a_redirect_path_holds_do(self) -> None:
        self._new_lane_then_bundle()
        cd = self._lane_entry() / "commondir"
        decoy = self.tmp / "decoy-commondir"
        decoy.write_bytes(COMMONDIR)
        cd.unlink()
        cd.symlink_to(decoy)
        err = self._held(RECREATE)
        line = next(ln for ln in err.splitlines() if RECREATE in ln)
        self.assertIn(json.dumps(str(cd)), line)

    def test_a_worktrees_dir_that_cannot_be_listed_holds_do(self) -> None:
        # The injected listing error must NOT read as "no worktrees".
        self._new_lane_then_bundle()
        wts = str(self.common / "worktrees")
        real = os.scandir

        def failing(path=".", *a, **kw):
            if os.fspath(path) == wts:
                raise PermissionError(13, "Permission denied", wts)
            return real(path, *a, **kw)

        with mock.patch.object(os, "scandir", side_effect=failing):
            self._held("cannot be listed", json.dumps(wts))

    def test_a_link_is_still_found_on_a_host_with_no_geteuid(self) -> None:
        # Windows has no `os.geteuid`. There the link check must still run to its end and
        # count every link as one a builder could have made, never stop part-way and pass.
        evil = self.common / "worktrees" / "evil"
        evil.parent.mkdir(exist_ok=True)
        evil.symlink_to(self.tmp, target_is_directory=True)
        saved = getattr(os, "geteuid", None)
        if saved is not None:
            del os.geteuid
        try:
            err = self._held(RECREATE)
        finally:
            if saved is not None:
                os.geteuid = saved
        line = next(ln for ln in err.splitlines() if RECREATE in ln)
        self.assertIn(json.dumps(str(evil)), line)

    def test_a_link_check_that_cannot_finish_holds_do(self) -> None:
        # An error part-way through the check refuses; it never reads as "no link there".
        probe = os.fspath(_git_dir(self._other_lane()) / "commondir")
        real = os.path.islink

        def failing(path):
            if os.fspath(path) == probe:
                raise RuntimeError("injected: the link check failed here")
            return real(path)

        with mock.patch.object(os.path, "islink", side_effect=failing):
            self._held("could not all be checked")


# --------------------------------------------------------------------------------------
# After the builder: every `worktrees/*` entry checked, without following links, capped.
# --------------------------------------------------------------------------------------
class TheAuditAfterTheBuilder(_Case):

    def test_a_planted_common_commondir_is_removed_and_refuses_copy_in(self) -> None:
        planted = self.common / "commondir"
        self._copy_in_refused(lambda rec: planted.write_bytes(b"/elsewhere/.git\n"))
        self.assertFalse(os.path.lexists(planted))

    def test_a_new_entry_with_a_wrong_commondir_is_put_back(self) -> None:
        evil = self.common / "worktrees" / "evil"

        def plant(rec: dict) -> None:
            evil.mkdir()
            (evil / "commondir").write_bytes(b"../../../other/.git\n")

        err = self._copy_in_refused(plant)
        self.assertEqual((evil / "commondir").read_bytes(), COMMONDIR)
        self.assertIn(json.dumps(str(evil / "commondir")), err)

    def test_a_new_entry_git_worktree_add_made_is_accepted(self) -> None:
        # Another lane's (or a person's) `git worktree add` while the builder runs: exactly
        # git's bytes. With `extensions.worktreeConfig` on, git also copies the
        # `config.worktree` of the worktree it runs in into the new git dir, less
        # `core.worktree` (and a true `core.bare`): the copy adds no setting git itself would
        # not have.
        def added_meanwhile(label: str, run_in: Path) -> bytes | None:
            self.d = self._bundle()
            new = self.tmp / f"added-{label}"
            _rec, err = self._launched(_Fake(act=lambda rec: self._git(
                "worktree", "add", "-q", "--detach", str(new), "origin/main", cwd=run_in)))
            self.assertNotIn("was changed while the builder ran", err)
            self.assertNotIn("left as it is", err)
            entry = _git_dir(new)
            self.assertEqual((entry / "commondir").read_bytes(), COMMONDIR)
            cw = entry / "config.worktree"
            return cw.read_bytes() if cw.exists() else None

        with self.subTest("plain"):
            self.assertIsNone(added_meanwhile("plain", self.primary))
        self._git("config", "extensions.worktreeConfig", "true")
        for key, value in (("core.bare", "false"), ("core.worktree", str(self.primary)),
                           ("user.name", "Prim")):
            self._git("config", "--worktree", key, value)
        with self.subTest("the main checkout's settings, as git copies them"):
            copied = added_meanwhile("from-main", self.primary)
            self.assertIn(b"name = Prim", copied)  # the fixture holds the case: git's copy
            self.assertNotIn(b"worktree =", copied)
        with self.subTest("another worktree's settings, as git copies them"):
            other = self._other_lane()
            self._git("config", "--worktree", "user.name", "Other", cwd=other)
            self.assertIn(b"name = Other", added_meanwhile("from-other", other))

    def test_a_work_tree_written_into_both_config_worktree_files_refuses_copy_in(self) -> None:
        # `git worktree add` copies the main checkout's `config.worktree`, so a builder that
        # writes the same `core.worktree` into it and into the lane's must not make the
        # lane's pass for git's copy: each is judged against what it read at launch.
        self._git("config", "extensions.worktreeConfig", "true")
        victim = self.tmp / "victim"
        victim.mkdir()
        (victim / "precious.txt").write_text("keep\n", encoding="utf-8")
        setting = f"[core]\n\tworktree = {victim}\n".encode()
        main = self.common / "config.worktree"
        own: dict = {}

        def both(rec: dict) -> None:
            own["cw"] = self._lane_entry() / "config.worktree"
            main.write_bytes(setting)
            own["cw"].write_bytes(setting)

        err = self._copy_in_refused(both)
        self.assertFalse(os.path.lexists(own["cw"]), "the lane's setting was left in place")
        self.assertIn(json.dumps(str(own["cw"])), err)
        self.assertIn(json.dumps(str(main)), err)
        self.assertEqual(main.read_bytes(), setting, "the main checkout's own file was written")
        # The setting left in the main checkout's file holds the next Do until it is taken
        # out; that Do then runs, and its git resets the lane, not the directory named there.
        self.d = self._bundle()
        fake = _Fake()
        err, raised = self._do(fake)
        self._refused_before_launch(fake, err, raised, json.dumps(str(main)))
        self._git("config", "--file", str(main), "--unset-all", "core.worktree")
        self._launched()
        self.assertTrue((victim / "precious.txt").exists(), "the driver's git cleaned it")
        self.assertFalse((victim / "f").exists(), "the driver's git checked out there")

    def test_a_deleted_lane_git_dir_refuses_copy_in(self) -> None:
        # Nothing can put it back (its HEAD and index go with it), and git finds no
        # repository in the lane once it is gone.
        gone: dict = {}

        def delete(rec: dict) -> None:
            gone["entry"] = self._lane_entry()
            shutil.rmtree(gone["entry"])

        err = self._copy_in_refused(delete)
        self.assertIn(json.dumps(str(gone["entry"])), err)
        # The lane's `.git` now leads nowhere: the next Do holds until the lane is removed.
        self.d = self._bundle()
        fake = _Fake()
        err, raised = self._do(fake)
        self._refused_before_launch(fake, err, raised, json.dumps(str(self.wt / ".git")))

    def test_a_changed_lane_gitdir_is_put_back(self) -> None:
        was: dict = {}

        def change(rec: dict) -> None:
            was["path"] = self._lane_entry() / "gitdir"
            was["bytes"] = was["path"].read_bytes()
            was["path"].write_bytes(b"/somewhere/else/.git\n")

        self._copy_in_refused(change)
        self.assertEqual(was["path"].read_bytes(), was["bytes"])

    def test_a_symlinked_redirect_refuses_copy_in_and_is_named(self) -> None:
        alias = self.tmp / "alias"
        alias.symlink_to(self.tmp, target_is_directory=True)
        dotgit = f"{alias}/checkout.pdca-wt/.git\n".encode()
        err = self._copy_in_refused(
            lambda rec: (self._lane_entry() / "gitdir").write_bytes(dotgit))
        lines = [ln for ln in err.splitlines() if RECREATE in ln]
        self.assertTrue(lines, err)
        self.assertIn(json.dumps(str(alias)), lines[0])
        for system in ('"/"', '"/tmp"', '"/home"', '"/var"', '"/proc'):
            self.assertNotIn(system, " ".join(lines))

    def test_a_linked_commondir_is_replaced_not_followed(self) -> None:
        decoy = self.tmp / "decoy"
        decoy.write_bytes(b"/x/.git\n")

        def link(rec: dict) -> None:
            cd = self._lane_entry() / "commondir"
            cd.unlink()
            cd.symlink_to(decoy)

        err = self._copy_in_refused(link)
        cd = self._lane_entry() / "commondir"
        self.assertFalse(cd.is_symlink(), "the link was left in place")
        self.assertEqual(cd.read_bytes(), COMMONDIR)
        self.assertEqual(decoy.read_bytes(), b"/x/.git\n", "the link was followed")
        self.assertIn(RECREATE, err)

    def test_an_oversized_gitdir_is_removed_without_reading_it_whole(self) -> None:
        big = self.common / "worktrees" / "big"

        def plant(rec: dict) -> None:
            big.mkdir()
            (big / "commondir").write_bytes(COMMONDIR)
            with open(big / "gitdir", "wb") as fh:
                fh.truncate(1 << 36)  # 64 GiB, sparse

        start = time.monotonic()
        self._copy_in_refused(plant)
        self.assertLess(time.monotonic() - start, 60)
        self.assertFalse(os.path.lexists(big / "gitdir"))

    def test_a_config_worktree_read_as_unreadable_at_launch_is_not_skipped(self) -> None:
        cw = _git_dir(self._other_lane()) / "config.worktree"
        with open(cw, "wb") as fh:  # oversized at launch: recorded as "?"
            fh.truncate(1 << 20)
        err = self._copy_in_refused(
            lambda rec: cw.write_bytes(b"[core]\n\tfsmonitor = /tmp/x\n"))
        self.assertIn(json.dumps(str(cw)), err)

    def test_a_config_worktree_still_unreadable_afterwards_is_accepted(self) -> None:
        cw = _git_dir(self._other_lane()) / "config.worktree"
        with open(cw, "wb") as fh:
            fh.truncate(1 << 20)
        _rec, err = self._launched()
        self.assertNotIn("was changed while the builder ran", err)
        self.assertEqual(cw.stat().st_size, 1 << 20)

    def test_an_existing_entrys_config_worktree_going_from_none_to_empty_is_accepted(
            self) -> None:
        cw = _git_dir(self._other_lane()) / "config.worktree"
        self.assertFalse(os.path.lexists(cw))
        _rec, err = self._launched(_Fake(act=lambda rec: cw.write_bytes(b"")))
        self.assertEqual(cw.read_bytes(), b"")
        self.assertNotIn("was changed while the builder ran", err)

    def test_a_setting_written_into_a_config_worktree_refuses_copy_in(self) -> None:
        # In this Do's own lane it is the builder's, and goes. In another worktree it is
        # named and left: a `git config --worktree` there may be its owner's.
        setting = b"[core]\n\tfsmonitor = /tmp/x\n"
        other = _git_dir(self._other_lane()) / "config.worktree"
        err = self._copy_in_refused(lambda rec: other.write_bytes(setting))
        self.assertIn(json.dumps(str(other)), err)
        self.assertEqual(other.read_bytes() if other.exists() else None, setting,
                         "another worktree's file was written")
        self.d = self._bundle()
        own: dict = {}

        def in_the_lane(rec: dict) -> None:
            own["cw"] = self._lane_entry() / "config.worktree"
            own["cw"].write_bytes(setting)

        err = self._copy_in_refused(in_the_lane)
        self.assertIn(json.dumps(str(own["cw"])), err)
        self.assertFalse(os.path.lexists(own["cw"]), "the setting was left in the lane")

    def test_another_lanes_sparse_checkout_change_is_left_alone(self) -> None:
        self._git("config", "extensions.worktreeConfig", "true")
        other = self._other_lane()
        self._git("sparse-checkout", "set", "--cone", cwd=other)
        cw = _git_dir(other) / "config.worktree"
        cone = cw.read_bytes()
        seen: dict = {}

        def go_non_cone(rec: dict) -> None:  # that lane (or a person) changes ITS worktree
            self._git("sparse-checkout", "set", "--no-cone", "/f", cwd=other)
            seen["bytes"] = cw.read_bytes()

        _rec, err = self._launched(_Fake(act=go_non_cone))
        self.assertNotEqual(seen["bytes"], cone, "the fixture's change did not land")
        self.assertEqual(cw.read_bytes(), seen["bytes"], "the change was rolled back")
        self.assertNotIn("was changed while the builder ran", err)

    def test_another_worktrees_git_worktree_move_is_kept(self) -> None:
        # Control: a person (or another run) moves their worktree while the builder runs. Git
        # rewrites its `gitdir`; putting the old one back would orphan it at the next prune.
        other = self._other_lane()
        gitdir = _git_dir(other) / "gitdir"
        moved = self.tmp / "other-moved"
        _rec, err = self._launched(_Fake(act=lambda rec: self._git(
            "worktree", "move", str(other), str(moved))))
        self.assertEqual(gitdir.read_bytes(), f"{moved}/.git\n".encode(), "the move was undone")
        self.assertEqual(sp.run(["git", "-C", str(moved), "status", "--porcelain"],
                                capture_output=True).returncode, 0)
        self.assertNotIn("was changed while the builder ran", err)

    def test_another_lanes_worktree_add_under_way_is_left_alone(self) -> None:
        # Control: a `git worktree add` part-way when the builder stops: nothing is written
        # into that git dir, and copy-in goes ahead.
        entry: dict = {}
        _rec, err = self._launched(_Fake(act=lambda rec: entry.update(at=self._half_added())))
        self.assertFalse(os.path.lexists(entry["at"] / "commondir"), "Do wrote into it")
        self.assertNotIn("was changed while the builder ran", err)

    def test_another_lanes_worktree_remove_under_way_is_left_alone(self) -> None:
        # Control: `git worktree remove` deletes the tree first, then the git dir file by
        # file; the builder stops in between. Nothing is put back into that git dir.
        other = self._other_lane()
        cd = _git_dir(other) / "commondir"

        def removing(rec: dict) -> None:
            shutil.rmtree(other)
            cd.unlink()

        _rec, err = self._launched(_Fake(act=removing))
        self.assertFalse(os.path.lexists(cd), "Do wrote into a git dir git was removing")
        self.assertNotIn("was changed while the builder ran", err)

    def test_a_commondir_deleted_from_a_worktree_still_there_is_put_back(self) -> None:
        # Not git's removal (its tree is still there): with no `commondir`, git would read
        # that git dir itself as the repository, its config and hooks included.
        cd = _git_dir(self._other_lane()) / "commondir"
        err = self._copy_in_refused(lambda rec: cd.unlink())
        self.assertEqual(cd.read_bytes(), COMMONDIR)
        self.assertIn(json.dumps(str(cd)), err)

    def test_another_worktrees_commondir_is_judged_as_the_hold_judges_it(self) -> None:
        # Changed while the builder ran: another spelling of this same repository is kept, as
        # the hold takes it; one naming another repository is put back as read at launch.
        cd = _git_dir(self._other_lane()) / "commondir"
        same = f"{self.common}\n".encode()
        _rec, err = self._launched(_Fake(act=lambda rec: cd.write_bytes(same)))
        self.assertEqual(cd.read_bytes(), same, "it was rewritten")
        self.assertNotIn("was changed while the builder ran", err)
        self.d = self._bundle()
        err = self._copy_in_refused(
            lambda rec: cd.write_bytes(f"{self.tmp / 'origin.git'}\n".encode()))
        self.assertEqual(cd.read_bytes(), same)
        self.assertIn(json.dumps(str(cd)), err)

    def test_a_recorded_gitdir_sent_nowhere_or_deleted_is_put_back(self) -> None:
        # Its tree is still there: git sends a `gitdir` only to a tree that names it back.
        gitdir = _git_dir(self._other_lane()) / "gitdir"
        was = gitdir.read_bytes()
        for label, act in (("sent nowhere", lambda rec: gitdir.write_bytes(
                                b"/nowhere-1029/tree/.git\n")),
                           ("deleted", lambda rec: gitdir.unlink())):
            with self.subTest(label):
                self.d = self._bundle()
                err = self._copy_in_refused(act)
                self.assertEqual(gitdir.read_bytes(), was)
                self.assertIn(json.dumps(str(gitdir)), err)

    def test_a_new_entry_naming_a_tree_that_does_not_name_it_back_refuses_copy_in(
            self) -> None:
        evil = self.common / "worktrees" / "evil"

        def plant(rec: dict) -> None:
            evil.mkdir(parents=True)
            (evil / "commondir").write_bytes(COMMONDIR)
            (evil / "gitdir").write_bytes(f"{self.primary / '.git'}\n".encode())

        err = self._copy_in_refused(plant)
        self.assertIn(json.dumps(str(evil / "gitdir")), err)

    def test_a_worktrees_dir_that_cannot_be_listed_afterwards_refuses_copy_in(self) -> None:
        wts = str(self.common / "worktrees")
        real = os.scandir
        hidden = {"on": False}

        def failing(path=".", *a, **kw):
            if hidden["on"] and os.fspath(path) == wts:
                raise PermissionError(13, "Permission denied", wts)
            return real(path, *a, **kw)

        with mock.patch.object(os, "scandir", side_effect=failing):
            err = self._copy_in_refused(lambda rec: hidden.update(on=True))
        self.assertIn("could not finish checking", err)


# --------------------------------------------------------------------------------------
# After the builder: nothing is put back, removed or run through a directory that no longer
# stands as it did at launch (#1089). An unconfined builder can swap its lane, the common dir,
# `worktrees/`, a git dir there or a directory above one of them for another directory or a
# link to another repository (the instance's, say); a put-back there lands in that
# repository. `worktrees/` and a git dir there, once replaced (even by the same bytes), are
# not listed or read either. Each cell's stand-in for it is a repository of its own under the
# test's tmp dir.
# --------------------------------------------------------------------------------------
class TheAuditGoesThroughNoMovedDirectory(_Case):

    swapped = False  # set once the builder's act has swapped a directory (`_swap`)

    def _stand_in(self) -> Path:
        """A separate git repository with one commit, standing in for the instance."""
        repo = self.tmp / "stand-in"
        sp.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "kept.txt").write_text("kept\n", encoding="utf-8")
        for args in (("config", "user.email", "t@example.com"), ("config", "user.name", "T"),
                     ("add", "-A"), ("commit", "-q", "-m", "stand-in")):
            self._git(*args, cwd=repo)
        return repo

    def _swap(self, path: Path, there: Path | None = None) -> None:
        """The builder's act: the directory ``path`` renamed aside — out of the repository, so
        no git dir it held turns up in `worktrees/` under another name — and, in its place, a
        link to ``there`` or, with no ``there``, a new directory holding a copy of what it
        held."""
        aside = self.tmp / f"{path.name}-aside"
        os.rename(path, aside)
        if there is not None:
            os.symlink(there, path, target_is_directory=True)
        else:
            shutil.copytree(aside, path, symlinks=True)
        self.swapped = True

    def _git_after_the_swap(self):
        """`worktree._git_out` — the one runner of every git the driver's lane code runs —
        wrapped: the patch, and the directory each git ran in once the builder swapped one."""
        ran: list[Path] = []
        real = leaves.worktree._git_out
        self.swapped = False

        def spy(repo, *a, **kw):
            if self.swapped:
                ran.append(Path(repo))
            return real(repo, *a, **kw)

        return mock.patch.object(leaves.worktree, "_git_out", spy), ran

    def _reads_after_the_swap(self):
        """`os.scandir` and `worktree._small_file` — every listing the driver makes, and every
        read of a git file (`leaves._link_state` reads through it, as the lane's own checks
        do) — wrapped: the patch, and each path listed or read once the builder swapped a
        directory. A listing by descriptor (`shutil.rmtree`'s) names no path."""
        read: list[Path] = []
        listing, reading = os.scandir, leaves.worktree._small_file

        def scandir(path=".", *a, **kw):
            if self.swapped and isinstance(path, (str, bytes, os.PathLike)):
                read.append(Path(os.fsdecode(path)))
            return listing(path, *a, **kw)

        def small_file(p, *a, **kw):
            if self.swapped:
                read.append(Path(os.fsdecode(p)))
            return reading(p, *a, **kw)

        @contextlib.contextmanager
        def spying():
            with mock.patch.object(os, "scandir", scandir), \
                    mock.patch.object(leaves.worktree, "_small_file", small_file):
                yield

        return spying(), read

    def _advance(self, spawn) -> tuple[str, BaseException | None]:
        """One `driver.advance` from PLANNED through the REAL retry wrapper, only its spawn
        (`leaves._invoke`) faked by ``spawn``, as `test_gate_input_integrity`'s retry cell
        drives it: (stderr, raised)."""
        err, raised = io.StringIO(), None
        with mock.patch.object(leaves, "_invoke", spawn), \
                mock.patch.object(leaves.time, "sleep"), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            try:
                driver.advance(self.d, self.cfg)
            except Exception as exc:  # noqa: BLE001 — each cell says which it expects
                raised = exc
        return err.getvalue(), raised

    def _ran_in(self, ran: list[Path], root: Path) -> list[Path]:
        return [r for r in ran if r == root or root in r.parents]

    def _refusal(self, err: str) -> str:
        lines = [ln for ln in err.splitlines() if "Do refused:" in ln]
        self.assertTrue(lines, err)
        return lines[-1]

    def _is_kept(self, repo: Path, was: dict, err: str) -> None:
        git = repo / ".git"
        self.assertTrue(git.is_dir() and not git.is_symlink(),
                        f"the stand-in's .git is no directory any more\n{err}")
        self.assertEqual(_tree(git), was, f"the stand-in's .git was changed\n{err}")

    def test_a_lane_swapped_for_a_link_to_another_repository_is_not_written_through(
            self) -> None:
        # (a)–(c): its `.git` would be put back through the link, over the stand-in's `.git`.
        self._new_lane_then_bundle()
        repo = self._stand_in()
        was = _tree(repo / ".git")
        self.assertEqual(was["."], "dir")
        spy, ran = self._git_after_the_swap()
        with spy:
            err = self._copy_in_refused(lambda rec: self._swap(self.wt, repo))
        self.assertTrue(self.swapped)  # the fixture holds the fault
        self._is_kept(repo, was, err)
        self.assertEqual(_put_back_under(err, self.wt), [],
                         "a file was put back or removed through the link at the lane")
        self.assertEqual(self._ran_in(ran, self.wt), [], f"git ran in the lane\n{err}")
        self.assertIn(json.dumps(str(self.wt)), self._refusal(err))

    def test_a_common_dir_swapped_for_a_link_is_not_written_through(self) -> None:
        # (e): the `commondir` planted through the link would be removed from the stand-in.
        self._new_lane_then_bundle()
        repo = self._stand_in()
        planted = repo / ".git" / "commondir"

        def swap(rec: dict) -> None:
            self._swap(self.common, repo / ".git")
            (self.common / "commondir").write_bytes(b"/elsewhere/.git\n")  # lands in repo

        spy, ran = self._git_after_the_swap()
        with spy:
            err = self._copy_in_refused(swap)
        self.assertEqual(planted.read_bytes() if planted.exists() else None,
                         b"/elsewhere/.git\n", f"the driver removed it through the link\n{err}")
        self.assertEqual(_put_back_under(err, self.common), [],
                         "a file was put back or removed through the link at the common dir")
        self.assertEqual(self._ran_in(ran, self.wt), [], f"git ran in the lane\n{err}")
        self.assertIn(json.dumps(str(self.common)), self._refusal(err))

    def test_a_lane_swapped_for_another_directory_refuses_copy_in(self) -> None:
        # (f): the same path, a new directory holding the lane's own `.git` file — what the
        # lane held, so its files read as at launch. Not the directory recorded then.
        self._new_lane_then_bundle()
        spy, ran = self._git_after_the_swap()
        with spy:
            err = self._copy_in_refused(lambda rec: self._swap(self.wt))
        self.assertEqual(_put_back_under(err, self.wt), [], err)
        self.assertEqual(self._ran_in(ran, self.wt), [], f"git ran in the lane\n{err}")
        self.assertIn(json.dumps(str(self.wt)), self._refusal(err))

    def test_a_lane_renamed_away_is_named_and_nothing_is_tried_there(self) -> None:
        # Nothing stands at the lane's path, so it cannot be shown to be the lane: refused,
        # naming it, with no put-back tried there (none could be) and no git run there.
        self._new_lane_then_bundle()
        spy, ran = self._git_after_the_swap()

        def away(rec: dict) -> None:
            os.rename(self.wt, self.tmp / "lane-away")
            self.swapped = True

        with spy:
            err = self._copy_in_refused(away)
        self.assertEqual(_put_back_under(err, self.wt), [], err)
        self.assertEqual(self._ran_in(ran, self.wt), [], f"git ran in the lane\n{err}")
        self.assertIn(json.dumps(str(self.wt)), self._refusal(err))

    def test_the_lane_git_dir_swapped_for_another_directory_refuses_copy_in(self) -> None:
        # A copy of the lane's own git dir in its place reads as at launch, file by file; git
        # in the lane would go through it all the same, so no git runs there.
        self._new_lane_then_bundle()
        entry = self._lane_entry()
        spy, ran = self._git_after_the_swap()
        with spy:
            err = self._copy_in_refused(lambda rec: self._swap(entry))
        self.assertEqual(_put_back_under(err, entry), [], err)
        self.assertEqual(self._ran_in(ran, self.wt), [], f"git ran in the lane\n{err}")
        self.assertIn(json.dumps(str(entry)), self._refusal(err))

    def test_a_lane_swapped_before_a_retry_is_not_written_through(self) -> None:
        # (g), as `test_gate_input_integrity`'s retry cell: the REAL retry wrapper, only its
        # spawn (`leaves._invoke`) faked. Attempt 1 swaps the lane for a link to the stand-in
        # and fails as transient infra does; the check before a retry must not write there.
        self._new_lane_then_bundle()
        repo = self._stand_in()
        was = _tree(repo / ".git")
        attempts: list[str] = []

        def spawn(leaf, workdir, prompt, **kw):
            attempts.append(prompt)
            if callable(kw.get("on_spawn")):
                kw["on_spawn"]()   # the builder's process has started
            if len(attempts) == 1:
                self._swap(self.wt, repo)
                raise leaves.LeafError(1, list(leaf.argv), produced=False)
            _stage(Path(kw["env"][OUT_ENV]))

        spy, ran = self._git_after_the_swap()
        with spy:
            err, raised = self._advance(spawn)
        self.assertTrue(self.swapped)  # the fixture holds the fault
        self._is_kept(repo, was, err)
        self.assertEqual(self._ran_in(ran, self.wt), [], f"git ran in the lane\n{err}")
        self.assertEqual(len(attempts), 1, f"attempt 2 was spawned in the lane\n{err}")
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self.assertEqual(state.state(self.d), state.PLANNED, err)
        self.assertIsNotNone(leaves.worktree.launch_unsettled(self.wt),
                             f"the launch record was settled\n{err}")
        self.assertIn(json.dumps(str(self.wt)), self._refusal(err))

    def test_a_lane_swapped_by_a_builder_that_exits_0_keeps_its_launch_record(self) -> None:
        # (a) through the REAL wrapper, its spawn (`leaves._invoke`) faked and counted
        # (`on_spawn`), so no "no builder started" clean-up runs afterwards: the check once
        # the builder stops for good writes nothing into the stand-in, runs no git in the
        # lane, and leaves the launch record, so the next Do takes no branch the lane names
        # for one it held (`_held_branch`).
        self._new_lane_then_bundle()
        repo = self._stand_in()
        was = _tree(repo / ".git")
        spawned: list[Path] = []

        def spawn(leaf, workdir, prompt, **kw):
            kw["on_spawn"]()   # the builder's process has started
            spawned.append(Path(workdir))
            _stage(Path(kw["env"][OUT_ENV]))
            self._swap(self.wt, repo)

        spy, ran = self._git_after_the_swap()
        with spy:
            err, raised = self._advance(spawn)
        self.assertTrue(self.swapped)  # the fixture holds the fault
        self.assertEqual(len(spawned), 1, err)
        self._is_kept(repo, was, err)
        self.assertEqual(self._ran_in(ran, self.wt), [], f"git ran in the lane\n{err}")
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self.assertEqual(state.state(self.d), state.PLANNED, err)
        self.assertFalse((self.d / "patch.diff").exists(), "copy-in went ahead")
        self.assertIsNotNone(leaves.worktree.launch_unsettled(self.wt),
                             f"the launch record was settled\n{err}")
        self.assertIn(json.dumps(str(self.wt)), self._refusal(err))

    def _a_git_dir_swapped(self, lane: bool, swapped: str, *, plant: bool = True) -> None:
        """Another worktree's git dir, there at launch, is in a new directory once the builder
        stops: ``swapped`` is that git dir itself, or the `worktrees/` holding it. ``plant``:
        its `commondir` then names the stand-in, and `../..` put back would go into a
        directory that is not the one recorded at launch; else the new directory holds the
        very bytes read at launch, so only what stands there tells it apart. Either way it is
        named, and nothing in it is listed, read or written."""
        self.cfg.worktree = lane
        entry = _git_dir(self._other_lane())
        moved = entry if swapped == "git dir" else entry.parent
        planted = (f"{self._stand_in() / '.git'}\n".encode() if plant
                   else (entry / "commondir").read_bytes())

        def swap(rec: dict) -> None:
            self._swap(moved)
            if plant:
                (entry / "commondir").write_bytes(planted)

        spying, read = self._reads_after_the_swap()
        with spying:
            err = self._copy_in_refused(swap)
        self.assertTrue(self.swapped)  # the fixture holds the fault
        self.assertEqual([p for p in read if p == moved or moved in p.parents], [],
                         f"it was listed or read once it was replaced\n{err}")
        self.assertEqual((entry / "commondir").read_bytes(), planted,
                         f"it was written into the new directory\n{err}")
        self.assertEqual(_put_back_under(err, moved), [], err)
        self.assertIn(json.dumps(str(moved)), self._refusal(err))

    def test_a_git_dir_swapped_in_worktrees_with_no_lane_is_not_written_through(self) -> None:
        self._a_git_dir_swapped(lane=False, swapped="git dir")

    def test_a_worktrees_dir_swapped_with_no_lane_is_not_written_through(self) -> None:
        self._a_git_dir_swapped(lane=False, swapped="worktrees")

    def test_another_worktrees_git_dir_swapped_beside_a_lane_is_not_written_through(
            self) -> None:
        self._a_git_dir_swapped(lane=True, swapped="git dir")

    # The same, with the new directory holding the very bytes read at launch: nothing there
    # needs putting back, so only a check made before anything there is read catches it.
    def test_a_git_dir_swapped_for_the_same_bytes_with_no_lane_refuses_copy_in(self) -> None:
        self._a_git_dir_swapped(lane=False, swapped="git dir", plant=False)

    def test_a_worktrees_dir_swapped_for_the_same_bytes_with_no_lane_refuses_copy_in(
            self) -> None:
        self._a_git_dir_swapped(lane=False, swapped="worktrees", plant=False)

    def test_another_git_dir_swapped_for_the_same_bytes_beside_a_lane_refuses_copy_in(
            self) -> None:
        self._a_git_dir_swapped(lane=True, swapped="git dir", plant=False)

    def test_a_worktrees_dir_swapped_for_the_same_bytes_beside_a_lane_refuses_copy_in(
            self) -> None:
        self._a_git_dir_swapped(lane=True, swapped="worktrees", plant=False)

    def test_another_worktree_removed_meanwhile_is_left_to_git(self) -> None:
        # Control: `git worktree remove` run while the builder runs — another lane's, a gate's
        # overflow tree's, a person's — deletes that worktree's git dir and, with no other
        # worktree left, `worktrees/` too. Nothing stands there to read or write: nothing is
        # named, and copy-in goes ahead. Only a directory that stands there replaced refuses.
        for lane in (False, True):  # with no lane first, so its `worktrees/` empties
            with self.subTest(lane=lane):
                self.cfg.worktree = lane
                self.d = self._bundle()
                other = self._other_lane(f"other-{int(lane)}")
                entry = _git_dir(other)
                _rec, err = self._launched(_Fake(act=lambda rec, other=other: self._git(
                    "worktree", "remove", "--force", str(other))))
                self.assertFalse(os.path.lexists(entry), "the fixture holds the case")
                self.assertEqual(os.path.lexists(self.common / "worktrees"), lane, err)

    def test_a_target_swapped_beside_its_common_dir_gets_no_git_and_the_head_is_put_back(
            self) -> None:
        # The target is a linked worktree of another checkout: its `.git` is a file and its
        # common dir lies outside it, so git in the lane goes through the lane, its git dir and
        # that common dir alone. A builder that attaches the lane's HEAD to `main` and swaps
        # the target for a new directory holding a copy of that file: no git runs in the
        # target, which is not the directory recorded at launch, and the HEAD is put back
        # detached all the same (#1052), for nothing git in the lane goes through moved.
        feature = self.tmp / "feature"
        self._git("worktree", "add", "-q", "--detach", str(feature), "origin/main")
        self.cfg.repo_checkouts = {"org/repo": str(feature)}
        lane = self.tmp / "feature.pdca-wt"
        main = self._git("rev-parse", "refs/heads/main").strip()

        def act(rec: dict) -> None:
            self._git("symbolic-ref", "HEAD", "refs/heads/main", cwd=lane)
            self._swap(feature)

        spy, ran = self._git_after_the_swap()
        with spy:
            err = self._copy_in_refused(act)
        self.assertTrue(self.swapped)  # the fixture holds the fault
        self.assertEqual(self._ran_in(ran, feature), [], f"git ran in the target\n{err}")
        held = sp.run(["git", "-C", str(lane), "symbolic-ref", "-q", "HEAD"],
                      capture_output=True, text=True)
        self.assertEqual((held.returncode, held.stdout.strip()), (1, ""),
                         f"the lane's HEAD was left on a branch\n{err}")
        self.assertEqual(self._git("rev-parse", "HEAD", cwd=lane).strip(), main, err)
        self.assertEqual(self._git("rev-parse", "refs/heads/main").strip(), main, err)
        self.assertIn(str(_git_dir(lane) / "HEAD"), self._refusal(err))

    def test_a_link_on_the_way_there_at_launch_is_gone_through_as_before(self) -> None:
        # The rule is "differs from launch", not "is a link": a link on the way that was there
        # at launch (macOS's `/var`, a linked `$HOME/src`) is gone through as before —
        # nothing named, the lane's HEAD checked — and the same record still finds the lane
        # swapped after it was taken. The driver records real paths today; this one is not.
        self._new_lane_then_bundle()
        via = self.tmp / "via"
        via.symlink_to(self.tmp, target_is_directory=True)
        lane = via / self.wt.name
        self.assertIn(via, lane.parents)  # the fixture holds the case: a link on the way
        launched = self._git("rev-parse", "HEAD", cwd=self.wt).strip()
        links = leaves._git_links(self.d, lane, via / self.primary.name)
        with redirect_stderr(io.StringIO()) as said:
            got = leaves._after_builder(self.d, "", links, (lane, launched))
        self.assertEqual(got, ([], [], []), said.getvalue())
        repo = self._stand_in()
        was = _tree(repo / ".git")
        self._swap(self.wt, repo)
        with redirect_stderr(io.StringIO()) as said:
            changed, _linked, _outside = leaves._after_builder(self.d, "", links,
                                                               (lane, launched))
        self._is_kept(repo, was, said.getvalue())
        self.assertIn(lane, changed, said.getvalue())


# --------------------------------------------------------------------------------------
# The lane's own `.git` file: recorded before launch, put back after, for every family.
# --------------------------------------------------------------------------------------
class TheLaneDotGit(_Case):

    def test_a_rewritten_lane_dotgit_is_put_back_and_refuses_copy_in(self) -> None:
        dotgit = self.wt / ".git"
        for family, argv in FAMILIES:
            with self.subTest(family=family):
                self._use(family, argv)
                self.d = self._bundle()
                was: dict = {}

                def rewrite(rec: dict) -> None:
                    was["bytes"] = dotgit.read_bytes()
                    dotgit.write_bytes(f"gitdir: {self.tmp / 'evil'}\n".encode())

                err = self._copy_in_refused(rewrite)
                self.assertTrue(was["bytes"].startswith(b"gitdir: "))
                self.assertEqual(dotgit.read_bytes(), was["bytes"])
                self.assertIn(json.dumps(str(dotgit)), err)


# --------------------------------------------------------------------------------------
# `worktree._git` runs no hook and no fsmonitor, for every caller.
# --------------------------------------------------------------------------------------
class TheDriversGitRunsNoHook(_Case):

    def test_what_a_builder_planted_under_a_relative_hooks_path_does_not_run(self) -> None:
        marker = self.tmp / "hook-ran"
        self._launched(_Fake(act=self._hooks_to_plant(marker)))
        self._the_plant_runs(marker)
        self.d = self._bundle()
        with self._ensure_spy() as ensure:
            self._launched()  # its `worktree.ensure` resets and cleans the lane
        ensure.assert_called_once()
        self.assertFalse(marker.exists(), "the driver's git ran what the builder planted: "
                         + (marker.read_text(encoding="utf-8") if marker.exists() else ""))

    def test_a_post_checkout_hook_in_the_primary_does_not_run_on_worktree_add(self) -> None:
        marker = self.tmp / "primary-hook-ran"
        hook = self.common / "hooks" / "post-checkout"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\necho ran >> '{marker}'\n", encoding="utf-8")
        hook.chmod(0o755)
        # The fixture holds the fault: a plain `git worktree add` runs it.
        probe = self.tmp / "probe-tree"
        self._git("worktree", "add", "-q", "--detach", str(probe), "origin/main")
        self.assertTrue(marker.exists(), "the primary's post-checkout never ran")
        marker.unlink()
        self.assertFalse(self.wt.exists())
        self._launched()  # its `worktree.ensure` makes the lane with `git worktree add`
        self.assertTrue((self.wt / ".git").is_file(), "no lane was made")
        self.assertFalse(marker.exists(), "the driver's `worktree add` ran the primary's hook")

    def test_the_sweep_runs_nothing_the_builder_planted_in_the_lane(self) -> None:
        # The end-of-flow sweep (`sweep_worktrees = "clean"`, the default) cleans and resets
        # the lane: its git goes through `worktree._git` too.
        marker = self.tmp / "hook-ran"
        self._launched(_Fake(act=self._hooks_to_plant(marker)))
        self._the_plant_runs(marker)
        lines = sweep.sweep(self.cfg, [self.d], mode="clean")
        self.assertTrue(any(f"clean lane worktree {self.wt.name}" in ln for ln in lines), lines)
        self.assertFalse((self.wt / ".husky").exists(), "the sweep did not clean the lane")
        self.assertFalse(marker.exists(), "the sweep's git ran what the builder planted: "
                         + (marker.read_text(encoding="utf-8") if marker.exists() else ""))

    def test_a_work_tree_set_in_the_common_config_does_not_move_the_drivers_git(self) -> None:
        # The common dir's own `config` is not checked (docs 04 lists it as a residual), and
        # with `extensions.worktreeConfig` on, a `core.worktree` there sends every worktree's
        # git to that directory: the driver's `reset --hard` and `clean` in the lane would
        # wipe it, no hook involved. `worktree._git` names the work tree itself.
        victim = self.tmp / "victim"
        victim.mkdir()
        (victim / "precious.txt").write_text("keep\n", encoding="utf-8")
        config = self.common / "config"

        def redirect(rec: dict) -> None:
            for key, value in (("extensions.worktreeConfig", "true"),
                               ("core.worktree", str(victim))):
                sp.run(["git", "config", "--file", str(config), key, value], check=True)

        self._launched(_Fake(act=redirect))
        # The fixture holds the fault: plain git in the lane now works on the victim.
        top = self._git("rev-parse", "--show-toplevel", cwd=self.wt).strip()
        self.assertEqual(Path(top).resolve(), victim.resolve())
        self.d = self._bundle()
        self._launched()  # its `worktree.ensure` resets and cleans the lane
        (self.d / "patch.diff").write_text(  # one that applies, for the gate's rebuild
            "diff --git a/g b/g\nnew file mode 100644\n--- /dev/null\n+++ b/g\n@@ -0,0 +1 @@\n"
            "+g\n", encoding="utf-8")
        self.assertEqual(leaves.worktree.rebuild_for_gate(self.d, self.cfg), self.wt)
        self.assertTrue((self.wt / "g").is_file(), "the gate's rebuild did not patch the lane")
        sweep.sweep(self.cfg, [self.d], mode="clean")
        self.assertTrue((victim / "precious.txt").exists(), "the driver's git cleaned it")
        self.assertFalse((victim / "f").exists(), "the driver's git checked out there")
        self.assertFalse((victim / "g").exists(), "the gate's rebuild patched it")


# --------------------------------------------------------------------------------------
# The read every check above relies on: capped, and never through a link.
# --------------------------------------------------------------------------------------
class TheMetadataRead(unittest.TestCase):

    def test_a_link_is_never_read_through_even_with_no_o_nofollow(self) -> None:
        # Windows has no O_NOFOLLOW: there the read must still refuse to follow a link.
        read = getattr(leaves, "_link_state", None)
        self.assertIsNotNone(read, "there is no capped, no-follow read of git's files")
        tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        real, link = tmp / "real", tmp / "commondir"
        real.write_bytes(COMMONDIR)
        link.symlink_to(real)
        saved = getattr(os, "O_NOFOLLOW", None)
        for host in ("with O_NOFOLLOW", "with no O_NOFOLLOW"):
            with self.subTest(host):
                if host == "with no O_NOFOLLOW" and saved is not None:
                    del os.O_NOFOLLOW
                try:
                    self.assertEqual(read(real), COMMONDIR)
                    self.assertEqual(read(link), "?", "the link was followed")
                    self.assertIsNone(read(tmp / "absent"))
                finally:
                    if saved is not None:
                        os.O_NOFOLLOW = saved


# --------------------------------------------------------------------------------------
# A builder with no sandbox mechanism says so, once per Do.
# --------------------------------------------------------------------------------------
class TheUnconfinedLine(_Case):

    def _lines(self, err: str) -> list[str]:
        return [ln for ln in err.splitlines() if UNCONFINED in ln]

    def test_a_generic_builder_says_so_once_per_do_naming_its_family(self) -> None:
        _rec, err = self._launched()
        lines = self._lines(err)
        self.assertEqual(len(lines), 1, err)
        self.assertIn("generic", lines[0])

    def test_once_across_a_retried_attempt(self) -> None:
        spawn = mock.Mock(side_effect=[leaves.LeafError(1, ["local-build"]), None])
        err = io.StringIO()
        with mock.patch.object(leaves, "_invoke", spawn), \
                mock.patch.object(leaves.time, "sleep"), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            driver.advance(self.d, self.cfg)
        self.assertEqual(spawn.call_count, 2, "the transient death was not retried")
        lines = self._lines(err.getvalue())
        self.assertEqual(len(lines), 1, err.getvalue())
        self.assertIn("generic", lines[0])

    def test_a_family_with_a_sandbox_mechanism_prints_no_such_line(self) -> None:
        for family, argv in FAMILIES[:2]:
            with self.subTest(family=family):
                self._use(family, argv)
                self.d = self._bundle()
                _rec, err = self._launched()
                self.assertEqual(self._lines(err), [], err)


if __name__ == "__main__":
    unittest.main()
