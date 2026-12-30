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
worktree (`worktree add` and the settings it copies, `remove`, an `add` after a `remove`,
`move`, `sparse-checkout`) is neither undone nor refused. `worktree._git`, and the sweep's
lane git through it, run no hook and no fsmonitor, in the very tree they are handed
(`--work-tree`). A builder with no sandbox mechanism says so once per Do.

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
import errno
import io
import itertools
import json
import os
import re
import shutil
import stat
import subprocess as sp
import tempfile
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import do_safety, driver, leaves, state, sweep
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
        # No background maintenance: a git whose default strategy prunes worktrees after a fetch
        # deletes a plain file a cell puts in `worktrees/`, at a moment of its own.
        for args in (("config", "user.email", "t@example.com"), ("config", "user.name", "T"),
                     ("config", "maintenance.auto", "false")):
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

    def _is_worktrees(self, path) -> bool:
        """Whether ``path``, as `os.scandir` was handed it, is the target's `worktrees/`: its
        path, as before launch, or a descriptor of it, as in the check after (#1129)."""
        wts = self.common / "worktrees"
        if isinstance(path, int):
            return wts.exists() and os.path.samestat(os.fstat(path), os.stat(wts))
        return os.fspath(path) == str(wts)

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

    def test_a_file_in_worktrees_is_left_there_only_when_it_was_there_at_launch(self) -> None:
        # Control: git makes none there, but one that was there then is not the builder's.
        wts = _git_dir(self._other_lane()).parent
        (wts / "before").write_bytes(b"")
        self._launched()
        self.d = self._bundle()
        err = self._copy_in_refused(lambda rec: (wts / "since").write_bytes(b""))
        self.assertEqual([(wts / n).exists() for n in ("before", "since")], [True, False], err)
        self.assertIn(json.dumps(str(wts / "since")), err)

    def test_a_directory_where_a_git_file_belongs_is_replaced_whole(self) -> None:
        # Control: a put-back leaves the file git wrote there or, where git writes none, nothing.
        self._new_lane_then_bundle()
        for at, want in ((self._lane_entry(), COMMONDIR), (self.common, None)):
            with self.subTest(at.name):
                self.d = self._bundle()
                cd = at / "commondir"

                def plant(rec: dict, cd: Path = cd) -> None:
                    cd.unlink(missing_ok=True)
                    (cd / "deep").mkdir(parents=True)
                    (cd / "deep" / "x").write_bytes(b"x")

                err = self._copy_in_refused(plant)
                self.assertIn(json.dumps(str(cd)), err)
                self.assertEqual(cd.read_bytes() if os.path.lexists(cd) else None, want, err)
                self.assertEqual([n for n in os.listdir(at) if n.startswith(".pdca-")], [], err)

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
        real = os.scandir
        hidden = {"on": False}

        def failing(path=".", *a, **kw):
            if hidden["on"] and self._is_worktrees(path):
                raise PermissionError(13, "Permission denied")
            return real(path, *a, **kw)

        with mock.patch.object(os, "scandir", side_effect=failing):
            err = self._copy_in_refused(lambda rec: hidden.update(on=True))
        self.assertIn("could not finish checking", err)
        self.assertIn("PermissionError(13", err)  # that error, and no other


# --------------------------------------------------------------------------------------
# After the builder: nothing is put back, removed or run through a directory that no longer
# stands as it did at launch (#1089). An unconfined builder can swap its lane, the common dir,
# `worktrees/`, a git dir there or a directory above one of them for another directory or a
# link to another repository (the instance's, say); a put-back there lands in that
# repository. What the driver's own git goes through, once replaced (even by the same bytes),
# is not listed or read either. Another worktree's git dir, and a `worktrees/` holding only
# such, is read, for its owner's git may have made it anew: it is judged by what it holds, and
# never written into (#1129). Each cell's stand-in for another repository is one of its own
# under the test's tmp dir.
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
        directory. A listing by descriptor names no path: only `worktrees/` is told by one."""
        read: list[Path] = []
        listing, reading = os.scandir, leaves.worktree._small_file

        def scandir(path=".", *a, **kw):
            if self.swapped and self._is_worktrees(path):
                read.append(self.common / "worktrees")
            elif self.swapped and not isinstance(path, int):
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
        directory that is not the one recorded at launch; that file is read, for what it holds
        is what refuses it (#1129), and it or its directory is named. Else the new directory
        holds the very bytes read at launch, so only what stands there tells it apart: it is
        named, and nothing in it is listed or read. Either way nothing in it is written."""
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
        self.assertEqual((entry / "commondir").read_bytes(), planted,
                         f"it was written into the new directory\n{err}")
        self.assertEqual(_put_back_under(err, moved), [], err)
        named = [json.dumps(str(p)) in self._refusal(err)
                 for p in (moved, *((entry, entry / "commondir") if plant else ()))]
        self.assertTrue(any(named), err)
        if not plant:
            self.assertEqual([p for p in read if p == moved or moved in p.parents], [],
                             f"it was listed or read once it was replaced\n{err}")

    def test_a_git_dir_swapped_in_worktrees_with_no_lane_is_not_written_through(self) -> None:
        self._a_git_dir_swapped(lane=False, swapped="git dir")

    def test_a_worktrees_dir_swapped_with_no_lane_is_not_written_through(self) -> None:
        self._a_git_dir_swapped(lane=False, swapped="worktrees")

    def test_another_worktrees_git_dir_swapped_beside_a_lane_is_not_written_through(
            self) -> None:
        self._a_git_dir_swapped(lane=True, swapped="git dir")

    def _judged(self, act, moved: Path, named: Path | None = None) -> str:
        """A Do whose builder's act is ``act()``, which leaves another directory at ``moved``:
        another worktree's git dir, or a `worktrees/` holding only such. It is judged by what
        it holds (#1129): accepted, with no line naming anything there, or, with ``named``,
        refused, naming that path. Either way nothing in it is written. Returns the stderr."""
        left: dict[str, object] = {}

        def then_look(rec: dict) -> None:
            act()
            left.update(_tree(moved))

        if named is None:
            _rec, err = self._launched(_Fake(act=then_look))
            self.assertNotIn(str(moved), err)
        else:
            err = self._copy_in_refused(then_look)
            self.assertIn(json.dumps(str(named)), self._refusal(err))
        self.assertEqual(_tree(moved), left, f"it was written into\n{err}")
        self.assertEqual(_put_back_under(err, moved), [], err)
        return err

    # The same, with the new directory holding the very bytes read at launch. They read as
    # git's, as after its owner's `git worktree remove` and `add`, so it is accepted (#1129).
    # That lets a builder's own copy by, which gains it nothing: a git dir it makes there under
    # a new name is accepted too.
    def _a_copy_is_accepted(self, lane: bool, swapped: str) -> None:
        self.cfg.worktree = lane
        entry = _git_dir(self._other_lane())
        moved = entry if swapped == "git dir" else entry.parent
        self._judged(lambda: self._swap(moved), moved)
        self.assertTrue(self.swapped)  # the fixture holds the case

    def test_a_git_dir_swapped_for_the_same_bytes_with_no_lane_is_accepted(self) -> None:
        self._a_copy_is_accepted(lane=False, swapped="git dir")

    def test_a_worktrees_dir_swapped_for_the_same_bytes_with_no_lane_is_accepted(self) -> None:
        self._a_copy_is_accepted(lane=False, swapped="worktrees")

    def test_another_git_dir_swapped_for_the_same_bytes_beside_a_lane_is_accepted(self) -> None:
        self._a_copy_is_accepted(lane=True, swapped="git dir")

    # But not a `worktrees/` the lane's git dir is in: the driver's git goes through it, and git
    # never empties it meanwhile. Nothing there needs putting back, so only a check made before
    # anything there is read catches it.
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

    def test_a_lane_git_dir_that_git_spells_another_way_is_still_the_lanes(self) -> None:
        # Control: there `worktrees/` is listed through that link, and the lane's `.git` names
        # its git dir without it. A setting the builder left there is still this Do's to take
        # out, not one to leave to another worktree's owner.
        self._new_lane_then_bundle()
        via, settings = self.tmp / "via", self._lane_entry() / "config.worktree"
        via.symlink_to(self.tmp, target_is_directory=True)
        links = leaves._git_links(self.d, via / self.wt.name, via / self.primary.name)
        self.assertNotIn(via, links.lane.parents)  # the fixture holds the case
        settings.write_bytes(b"[core]\n\tfsmonitor = /tmp/x\n")
        with redirect_stderr(io.StringIO()) as said:
            leaves._git_redirects(self.d, links)
        self.assertFalse(settings.exists(), said.getvalue())

    def test_a_lane_that_was_a_link_at_launch_is_put_back_through_it(self) -> None:
        # Control: so is a link at the last step, the lane itself (kept on another disk, say).
        self._new_lane_then_bundle()
        lane, dotgit = self.tmp / "linked-lane", self.wt / ".git"
        lane.symlink_to(self.wt, target_is_directory=True)
        links, was = leaves._git_links(self.d, lane, self.primary), dotgit.read_bytes()
        dotgit.write_bytes(f"gitdir: {self.tmp / 'evil'}\n".encode())
        with redirect_stderr(io.StringIO()) as said:
            changed, linked = leaves._git_redirects(self.d, links)
        self.assertEqual((changed, linked), ([lane / ".git"], []), said.getvalue())
        self.assertEqual(dotgit.read_bytes(), was, said.getvalue())

    def test_a_lane_git_dir_gone_meanwhile_is_named(self) -> None:
        # Control: no owner's git deletes this one. Gone with its `worktrees/`, that is named.
        self._new_lane_then_bundle()
        own, aside = self._lane_entry(), self.tmp / "gone"
        for gone in (own, own.parent):
            with self.subTest(gone.name), redirect_stderr(io.StringIO()) as said:
                links = leaves._git_links(self.d, self.wt, self.primary)
                os.rename(gone, aside)
                self.assertEqual(leaves._git_redirects(self.d, links), ([gone], []),
                                 said.getvalue())
                os.rename(aside, gone)

    def test_a_lane_swapped_right_before_its_dotgit_is_read_has_its_own_put_back(self) -> None:
        # Control: the `.git` git wrote, in the directory now at that path, says nothing of the
        # one the builder left in the lane.
        self._new_lane_then_bundle()
        dotgit, reading = self.wt / ".git", leaves.worktree._small_file
        links, was = leaves._git_links(self.d, self.wt, self.primary), dotgit.read_bytes()
        dotgit.write_bytes(f"gitdir: {self.tmp / 'evil'}\n".encode())

        def swapped_first(p, *a, **kw):
            if p == dotgit and not self.swapped:
                self._swap(self.wt)
                dotgit.write_bytes(was)
            return reading(p, *a, **kw)

        with mock.patch.object(leaves.worktree, "_small_file", swapped_first), \
                redirect_stderr(io.StringIO()) as said:
            changed, _linked = leaves._git_redirects(self.d, links)
        self.assertEqual((self.tmp / f"{self.wt.name}-aside" / ".git").read_bytes(), was,
                         said.getvalue())
        self.assertIn(self.wt, changed, said.getvalue())

    # ---- #1129. Another worktree's owner (a person, a second `pdca`, a gate's overflow tree)
    # runs `git worktree remove`, then `add` of the same name, while the builder runs. Git then
    # makes its git dir anew and, when it was the only worktree there, `worktrees/` too. What
    # stands there is judged by what it holds, as a git dir made since launch is, whatever the
    # one before it read as at launch, and nothing is written there.

    def _another(self) -> tuple[Path, Path]:
        """Another worktree of the target, there before this Do, and its git dir. Each Do of a
        cell gets one made afresh, whatever the last left of its own."""
        tree = self.tmp / "other-lane"
        entry = self.common / "worktrees" / tree.name
        for p in (entry, tree):
            if p.is_file():
                p.unlink()
            shutil.rmtree(p, ignore_errors=True)
        self._other_lane(tree.name)
        return tree, entry

    def _re_add(self, tree: Path) -> list[Path]:
        """``tree``'s owner: `git worktree remove`, then `add` at the same path. Returns which of
        its git dir and `worktrees/` is another directory since. Both are held open meanwhile:
        an open directory's inode is not handed out again. With nothing open, ext4 gives it to
        the directory made next, and the driver would find the very one it recorded."""
        entry = self.common / "worktrees" / tree.name
        held = {p: os.open(p, os.O_RDONLY) for p in (entry, entry.parent)}
        try:
            self._git("worktree", "remove", "--force", str(tree))
            self._git("worktree", "add", "-q", "--detach", str(tree), "origin/main")
            return [p for p, fd in held.items()
                    if not os.path.samestat(os.fstat(fd), os.lstat(p))]
        finally:
            for fd in held.values():
                os.close(fd)

    def _made_anew(self, lane: bool, named: str = "", *, at_launch=None, then=None) -> None:
        """A Do with another worktree re-added (:meth:`_re_add`) while its builder runs: beside a
        lane or, with none, as the only worktree there. ``at_launch(tree, entry)`` sets up what
        its git dir holds before; ``then(tree, entry)`` is what is done there after. It is
        accepted or, with ``named``, refused naming that file of the git dir (:meth:`_judged`).
        A cell that does both does those with no lane first: a lane stays in `worktrees/`."""
        self.cfg.worktree = lane
        self.d = self._bundle()
        tree, entry = self._another()
        dirs = [entry] if lane else [entry, entry.parent]
        if at_launch is not None:
            at_launch(tree, entry)
        anew: list[Path] = []

        def act() -> None:
            anew.extend(self._re_add(tree))
            if then is not None:
                then(tree, entry)

        err = self._judged(act, dirs[-1], entry / named if named else None)
        self.assertEqual(anew, dirs, f"the fixture lost the fault: no new directory\n{err}")

    def test_another_worktree_re_added_beside_a_lane_is_accepted(self) -> None:
        self._made_anew(lane=True)  # (a)

    def test_the_only_other_worktree_re_added_with_no_lane_is_accepted(self) -> None:
        self._made_anew(lane=False)  # (b): `worktrees/` goes with it, and is made again

    def test_a_new_worktree_beside_the_re_added_one_is_accepted_too(self) -> None:
        self._made_anew(lane=False, then=lambda tree, entry: self._other_lane("new"))

    def test_a_re_add_caught_part_way_is_accepted(self) -> None:
        # `git worktree add` writes `locked`, `gitdir`, the tree's `.git`, then `commondir`: cut
        # back to each state on that way. In the last the old tree still stands, its git dir
        # deleted by hand: a `gitdir` not written yet is not one deleted from that worktree.
        def cut_to(*written: str, dotgit: bool):
            def then(tree: Path, entry: Path) -> None:
                for p in [p for p in entry.iterdir() if p.name not in written]:
                    shutil.rmtree(p) if p.is_dir() else p.unlink()
                (entry / "locked").write_bytes(b"initializing\n")
                if not dotgit:
                    (tree / ".git").unlink()
            return then

        for lane in (False, True):
            for label, then in (("`locked`", cut_to(dotgit=False)),
                                ("`gitdir`", cut_to("gitdir", dotgit=False)),
                                ("the tree's `.git`", cut_to("gitdir", dotgit=True)),
                                ("`locked`, beside the old tree", cut_to(dotgit=True))):
                with self.subTest(label, lane=lane):
                    self._made_anew(lane, then=then)

    def test_a_re_added_git_dir_that_does_not_read_as_gits_is_named_and_left(self) -> None:
        # (c), each judged as in a git dir made since launch, but with no put-back, no `../..`.
        # Another spelling of this repository passes in the git dir it was read in at launch
        # (`test_a_commondir_naming_the_same_repository_another_way_does_not_hold_do`), not here.
        def write(name: str, data: bytes):
            return lambda tree, entry: (entry / name).write_bytes(data)

        def link(tree: Path, entry: Path) -> None:
            (entry / "commondir").rename(self.tmp / "moved-commondir")
            (entry / "commondir").symlink_to(self.tmp / "moved-commondir")

        same = write("commondir", f"{self.common}\n".encode())
        for lane in (False, True):
            for label, named, at_launch, then in (
                    ("another repository", "commondir", None,
                     write("commondir", f"{self.tmp / 'origin.git'}\n".encode())),
                    ("this one, spelled as at launch", "commondir", same, same),
                    ("a link", "commondir", None, link),
                    ("a tree that does not name it back", "gitdir", None,
                     write("gitdir", f"{self.primary / '.git'}\n".encode())),
                    ("a gitdir over the cap", "gitdir", None, write("gitdir", b"x" * (1 << 13))),
                    ("a setting that is not git's", "config.worktree", None,
                     write("config.worktree", b"[core]\n\tfsmonitor = /tmp/x\n"))):
                with self.subTest(label, lane=lane):
                    self._made_anew(lane, named, at_launch=at_launch, then=then)

    def test_a_config_worktree_over_the_cap_at_launch_counts_for_nothing_in_a_re_added_git_dir(
            self) -> None:
        # Such a file is recorded by which file it is, and must stay that one in the git dir it
        # was read in. In a git dir made anew it was not deleted when there is none, and that
        # very file, moved there, gets no pass.
        kept = self.tmp / "kept"

        def over_the_cap(tree: Path, entry: Path) -> None:
            with open(entry / "config.worktree", "wb") as fh:
                fh.truncate(1 << 20)
            kept.unlink(missing_ok=True)
            os.link(entry / "config.worktree", kept)  # the same file, once git deleted this name

        for lane in (False, True):
            with self.subTest("none now", lane=lane):
                self._made_anew(lane, at_launch=over_the_cap,
                                then=lambda tree, entry: kept.unlink())
            with self.subTest("that very file now", lane=lane):
                self._made_anew(lane, "config.worktree", at_launch=over_the_cap,
                                then=lambda tree, entry: kept.rename(entry / "config.worktree"))

    def test_gits_copy_of_the_settings_in_a_re_added_git_dir_is_accepted(self) -> None:
        # With no lane: git would copy them into the lane too, which then gets no git (#1052).
        self._git("config", "extensions.worktreeConfig", "true")
        self._git("config", "--worktree", "user.name", "Prim")
        copied: list[bytes] = []
        self._made_anew(False, then=lambda tree, entry: copied.append(
            (entry / "config.worktree").read_bytes()))
        self.assertIn(b"name = Prim", copied[0])  # the fixture holds the case: git's copy

    def test_what_is_not_gits_in_a_worktrees_dir_made_anew_is_named_and_left(self) -> None:
        # In the `worktrees/` recorded at launch a link is removed, a new git dir's `commondir`
        # made `../..`, and a file that was there then left alone. In another one all three are
        # named, and nothing is written.
        self.cfg.worktree = False
        wts = _git_dir(self._other_lane()).parent
        (wts / "file").write_bytes(b"")

        def act() -> None:
            self._swap(wts)
            (wts / "link").symlink_to(self.common, target_is_directory=True)
            (wts / "new").mkdir()
            (wts / "new" / "commondir").write_bytes(b"/elsewhere/.git\n")

        err = self._judged(act, wts, wts / "file")
        for p in (wts / "link", wts / "new" / "commondir"):
            self.assertIn(json.dumps(str(p)), self._refusal(err))

    def test_a_worktrees_dir_made_anew_that_cannot_be_listed_refuses_copy_in(self) -> None:
        self.cfg.worktree = False
        tree = self._other_lane()
        wts = _git_dir(tree).parent
        real, anew = os.scandir, []

        def failing(path=".", *a, **kw):
            if anew and self._is_worktrees(path):
                raise PermissionError(13, "Permission denied")
            return real(path, *a, **kw)

        with mock.patch.object(os, "scandir", side_effect=failing):
            err = self._copy_in_refused(lambda rec: anew.extend(self._re_add(tree)))
        self.assertIn(wts, anew)  # the fixture holds the fault
        self.assertIn("could not finish checking", err)
        self.assertIn("PermissionError(13", err)  # that error, and no other

    def test_a_worktrees_dir_not_to_be_told_from_another_at_the_end_refuses_copy_in(
            self) -> None:
        # Once its entries are read, whether it is still the one that stands there is asked last.
        # One that is gone by then is git's own doing; one that cannot be looked at is not.
        self.cfg.worktree = False
        self._other_lane()
        wts, real = self.common / "worktrees", os.lstat
        for error, refused in ((PermissionError(13, "Permission denied"), True),
                               (FileNotFoundError(2, "No such file or directory"), False)):
            with self.subTest(error=error):
                self.d = self._bundle()
                ran, hit = [], []

                def failing(path, *a, **kw):
                    if ran and (os.fspath(path) == str(wts)
                                or (os.fspath(path) == wts.name and kw.get("dir_fd"))):
                        hit.append(path)
                        raise error
                    return real(path, *a, **kw)

                with mock.patch.object(os, "lstat", side_effect=failing):
                    if refused:
                        err = self._copy_in_refused(ran.append)
                        self.assertIn("could not finish checking", err)
                        self.assertIn("PermissionError(13", err)
                    else:
                        self._launched(_Fake(act=ran.append))
                self.assertTrue(hit)  # the fixture holds the fault

    def _added_where_none_was_recorded(self, lane: bool, bad: bool, tree: Path, act) -> None:
        """A Do with ``act()``, then a `git worktree add` of ``tree``, while its builder runs; the
        launch record holds no directory where its git dir is made. It is accepted or, with
        ``bad`` — its `commondir` then names another repository — refused naming that file
        (:meth:`_judged`)."""
        entry = self.common / "worktrees" / tree.name

        def add() -> None:
            act()
            self._git("worktree", "add", "-q", "--detach", str(tree), "origin/main")
            self.assertEqual(_git_dir(tree), entry)
            if bad:
                (entry / "commondir").write_bytes(f"{self.tmp / 'origin.git'}\n".encode())

        self._judged(add, entry if lane else entry.parent, entry / "commondir" if bad else None)

    @contextlib.contextmanager
    def _while_recorded(self, name: str, act, *, before: bool = False):
        """``act()`` run while the launch record is made, and in no check before it: right after
        each call the record makes of `do_safety.<name>`, or right ``before`` it. Yields the
        list the record goes into."""
        record, real = leaves._git_links, getattr(do_safety, name)
        recorded: list = []

        def beside(*a):
            if before:
                act()
            found = real(*a)
            if not before:
                act()
            return found

        def recording(*a):
            with mock.patch.object(do_safety, name, beside):
                recorded.append(record(*a))
            return recorded[-1]

        with mock.patch.object(leaves, "_git_links", recording):
            yield recorded

    def test_a_re_added_git_dir_is_told_from_the_old_one_with_only_the_driver_holding_that(
            self) -> None:
        # The cells above hold the old git dir open themselves. Nobody else does: ext4 then gives
        # its inode to the next one, which passed for it, so one caught part-way through the
        # `add`, its `commondir` not written yet, was held to what the old one read as. (Where
        # a filesystem gives it to none, this passes whoever holds it; the next cell does not.)
        for lane in (False, True):
            with self.subTest(lane=lane):
                self.cfg.worktree = lane
                self.d = self._bundle()
                tree, entry = self._another()

                def act() -> None:
                    self._removed(tree)
                    self._git("worktree", "add", "-q", "--detach", str(tree), "origin/main")
                    (entry / "commondir").unlink()

                with self._while_recorded("_read_entries", lambda: None) as recorded:
                    self._judged(act, entry if lane else entry.parent)
                now = os.lstat(entry)
                self.assertNotEqual(recorded[0].dirs[entry][:2], (now.st_dev, now.st_ino))
                shutil.rmtree(entry)  # with no `commondir` it would hold the next Do

    def test_the_directories_held_open_for_that_are_let_go_however_the_do_ends(self) -> None:
        entry = self._another()[1]

        def held_open() -> int:
            """How many descriptors of this process are open on that git dir."""
            found = 0
            for fd in os.listdir("/dev/fd"):
                with contextlib.suppress(OSError):  # the listing's own, closed by now
                    found += os.path.samestat(os.fstat(int(fd)), os.stat(entry))
            return found

        def astray() -> None:
            (entry / "commondir").write_bytes(b"/elsewhere/.git\n")

        def none_left() -> None:  # for the directory after that git dir
            if held_open():
                raise OSError(errno.EMFILE, "Too many open files")

        class Fails(_Fake):
            def __call__(self, *a, **kw):
                super().__call__(*a, **kw)
                return RuntimeError("the builder failed")

        nothing = contextlib.nullcontext()
        for end, fake, during, meanwhile in (
                ("built", _Fake, [1], nothing),
                ("built with no descriptor left", _Fake, [0],  # none is held then
                 self._while_recorded("_open_dir", none_left, before=True)),
                ("failed", Fails, [1], nothing),
                ("stopped before launch", _Fake, [],
                 mock.patch.object(leaves, "_build_prompt", side_effect=RuntimeError("none"))),
                ("refused by the record itself", _Fake, [],
                 self._while_recorded("_read_entries", astray, before=True))):
            with self.subTest(end):
                self.d = self._bundle()
                found: list[int] = []
                with meanwhile:
                    err, raised = self._do(fake(act=lambda rec: found.append(held_open())))
                # `raised` still holds every frame it went through, and the record with them.
                self.assertEqual(raised is None, end.startswith("built"), err)
                self.assertEqual(held_open(), 0, err)
                if hasattr(os, "O_PATH"):  # the fixture holds the case: they were open
                    self.assertEqual(found, during, err)

    @unittest.skipUnless(hasattr(os, "O_PATH"), "no directory is held open here")
    def test_directories_held_open_leave_descriptors_for_the_builder_and_the_check(
            self) -> None:
        # Every one could be opened, with a single descriptor to spare: too few to start a
        # program or to finish the check, so they are let go before the builder starts.
        import resource
        for i in range(12):
            self._other_lane(f"other-{i}")
        limits = resource.getrlimit(resource.RLIMIT_NOFILE)
        self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, limits)
        wts = self.common / "worktrees"

        def one_to_spare() -> None:  # beside the common dir, `worktrees/`, each in it, the lane
            fds = [os.open(os.devnull, os.O_RDONLY) for _ in range(len(os.listdir(wts)) + 4)]
            for fd in fds:
                os.close(fd)
            resource.setrlimit(resource.RLIMIT_NOFILE, (max(fds) + 1, limits[1]))

        ran: list[str] = []
        with self._while_recorded("_worktree_entries", one_to_spare):
            self._launched(_Fake(act=lambda rec: ran.append(self._git("rev-parse", "HEAD"))))
        self.assertEqual(len(ran), 1)
        self.assertLess(resource.getrlimit(resource.RLIMIT_NOFILE)[0], limits[0])

    @unittest.skipUnless(hasattr(os, "O_PATH"), "no directory is held open here")
    def test_another_worktrees_git_dir_not_held_open_is_not_written_into(self) -> None:
        # With no descriptor left to hold it open, one its owner made anew may have its inode, so
        # what the old one read as is not written there: it is named.
        def none_left() -> None:
            raise OSError(errno.EMFILE, "Too many open files")

        for lane in (False, True):
            with self.subTest(lane=lane):
                self.cfg.worktree = lane
                self.d = self._bundle()
                entry = self._another()[1]
                with self._while_recorded("_open_dir", none_left, before=True):
                    self._judged(
                        lambda: (entry / "commondir").write_bytes(b"/elsewhere/.git\n"),
                        entry, entry / "commondir")

    def _removed_while_recorded(self, tree: Path, *, listed: bool = True):
        """``tree``'s owner runs `git worktree remove` between the launch record's listing of
        `worktrees/` and its look at each git dir there, so the identity of that one — and of
        `worktrees/`, when it was the only one — is recorded as unreadable. Without ``listed``,
        right before that listing."""
        return self._while_recorded("_worktree_entries", lambda: self._removed(tree),
                                    before=not listed)

    def test_a_re_add_while_the_launch_is_recorded_is_accepted(self) -> None:
        # Which directory it is and what it holds are read one after the other, so a re-add in
        # between leaves them of two different ones. The old one's `config.worktree` over the
        # cap must not be asked of the new one, however that fell.
        for lane, before in itertools.product((False, True), (True, False)):
            with self.subTest(lane=lane, before=before):
                self.cfg.worktree = lane
                self.d = self._bundle()
                tree, entry = self._another()
                with open(entry / "config.worktree", "wb") as fh:
                    fh.truncate(1 << 20)
                with self._while_recorded("_read_entries", lambda: self._re_added(tree),
                                          before=before) as recorded:
                    _rec, err = self._launched()
                self.assertEqual(recorded[0].seen[entry / "config.worktree"],
                                 None if before else "?")  # the fixture holds the case
                self.assertNotIn("other-lane", err)

    def test_a_git_dir_removed_while_it_was_recorded_is_judged_once_re_added(self) -> None:
        for lane, bad in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(lane=lane, bad=bad):
                self.cfg.worktree = lane
                self.d = self._bundle()
                tree, entry = self._another()
                with self._removed_while_recorded(tree) as recorded:
                    self._added_where_none_was_recorded(lane, bad, tree, lambda: None)
                self.assertEqual([p for p, was in recorded[0].dirs.items() if was is None],
                                 [entry] if lane else [entry.parent, entry])

    def test_a_git_dir_added_where_a_file_stood_at_launch_is_judged_by_what_it_holds(
            self) -> None:
        for lane, bad in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(lane=lane, bad=bad):
                self.cfg.worktree = lane
                self.d = self._bundle()
                tree, stood = self._another()
                for p in (tree, stood):
                    shutil.rmtree(p)
                stood.write_bytes(b"")
                self._added_where_none_was_recorded(lane, bad, tree, stood.unlink)

    # The same owner's git at any point of the check itself, not only while the builder runs.
    # These cells run that check, `leaves._git_redirects`, on a launch record of
    # `leaves._git_links`, once for every call it makes to the file system.

    @contextlib.contextmanager
    def _file_system(self, nth: int = 0, act=None, *, opens: bool = True):
        """The file system as the check meets it, each call counted, with ``act()`` run right
        before the ``nth``. Without ``opens``, that of a host that opens no directory: `os.open`
        refuses one, no call takes a descriptor for one, and `os.supports_dir_fd` is empty. So
        it is on Windows, but this is not Windows: no gate or CI job runs there. Yields the
        count (``calls``), and the device and inode of each file opened and directory listed
        since the act (``read``)."""
        met = types.SimpleNamespace(calls=0, read=set(), acting=False, failed=[])
        real_open, real_stat = open, os.stat

        def count() -> None:
            met.calls += 1
            if met.calls == nth:
                met.acting = True
                try:
                    act()
                except Exception as exc:  # noqa: BLE001 — the check would take it for its own
                    met.failed.append(exc)
                met.acting = False

        def counted(name: str):
            real = getattr(os, name)

            def call(path, *a, **kw):
                if met.acting:  # not a call of the check's
                    return real(path, *a, **kw)
                count()
                if not opens and (isinstance(path, int) or any(
                        kw.get(k) is not None for k in ("dir_fd", "src_dir_fd", "dst_dir_fd"))):
                    raise NotImplementedError(f"{name}: no directory descriptor here")
                got = real(path, *a, **kw)
                if name == "open" and not opens and stat.S_ISDIR(os.fstat(got).st_mode):
                    os.close(got)
                    raise PermissionError(13, "Permission denied", path)
                if 0 < nth <= met.calls and name in ("open", "scandir"):
                    st = os.fstat(got) if name == "open" else real_stat(path)
                    if name == "scandir" or stat.S_ISREG(st.st_mode):
                        met.read.add((st.st_dev, st.st_ino))
                return got
            return call

        def opened(*a, **kw):  # with an opener, `os.open` is what is counted
            if not met.acting and kw.get("opener") is None:
                count()
            return real_open(*a, **kw)

        with contextlib.ExitStack() as patches:
            patches.enter_context(mock.patch("builtins.open", opened))
            patches.enter_context(mock.patch.multiple(os, **{name: counted(name) for name in (
                "access", "listdir", "lstat", "open", "readlink", "rename", "replace", "rmdir",
                "scandir", "stat", "unlink")}))
            if not opens:
                patches.enter_context(mock.patch.object(os, "supports_dir_fd", set()))
                for flag in ("O_DIRECTORY", "O_NOFOLLOW", "O_PATH"):
                    if hasattr(os, flag):
                        patches.enter_context(mock.patch.object(os, flag))
                        delattr(os, flag)
            yield met
        if met.failed:
            raise met.failed[0]

    def _owner_at_each_call(self, owner, *, lane: bool, opens: bool, builder=None,
                            target: bool = False):
        """That check, once for every call it makes, with ``owner(tree)`` — another worktree's
        owner's git — run right before that call, and ``builder(entry)``, what the builder did to
        its git dir, before the check. ``target``: that worktree is the target checkout itself.
        What stands there after must be as ``owner`` left it. Yields, for each call, its number,
        the paths refused, the stderr, and whether anything in a directory made anew was opened
        or listed."""
        self.cfg.worktree = lane
        aim = self._another()[0]
        if not target:
            aim = self.primary
        self.cfg.repo_checkouts = {"org/repo": str(aim)}
        lane_wt = aim.with_name(f"{aim.name}.pdca-wt") if lane else None
        if lane:  # a Do makes it
            self.d = self._bundle()
            self._launched()
        for nth in itertools.count(1):
            tree, entry = self._another()
            # What is read in one directory and judged, or written, in the other must show. So
            # the `commondir` read at launch is another spelling of this repository, which passes
            # in no git dir made anew and is what a put-back writes; and the `config.worktree`
            # there is over the cap, so it may not be missing while that git dir stays.
            (entry / "commondir").write_bytes(f"{self.common}\n".encode())
            if not target:
                with open(entry / "config.worktree", "wb") as fh:
                    fh.truncate(1 << 20)
            links = leaves._git_links(self.d, lane_wt, aim)
            if builder is not None:
                builder(entry)
            left: list[dict | None] = []

            def stands() -> dict | None:
                return _tree(entry) if os.path.lexists(entry) else None

            def act() -> None:
                owner(tree)
                left.append(stands())

            with self._file_system(nth, act, opens=opens) as met, \
                    redirect_stderr(io.StringIO()) as said:
                changed, linked = leaves._git_redirects(self.d, links)
            if met.calls < nth:
                self.assertGreater(nth, 20)  # the fixture holds the case: they were counted
                return
            err = f"call {nth}\n{said.getvalue()}"
            self.assertEqual(stands(), left[0], f"it was written into: {err}")
            anew = [entry, *entry.rglob("*")] if left[0] is not None else []
            if anew and not lane:  # the only one there, so `worktrees/` was made anew with it
                anew.append(entry.parent)
            seen = {(st.st_dev, st.st_ino) for st in map(os.lstat, anew)} & met.read
            yield nth, [*changed, *linked], said.getvalue(), bool(seen)

    def _re_added(self, tree: Path) -> None:
        self.assertIn(self.common / "worktrees" / tree.name, self._re_add(tree),
                      "the fixture lost the fault: no new directory")

    def _removed(self, tree: Path) -> None:
        self._git("worktree", "remove", "--force", str(tree))

    def test_another_worktrees_owner_may_run_git_at_any_point_of_the_check(self) -> None:
        # What was read in the old git dir is never held against the new one, nor the reverse,
        # and one that is gone by then is left to git.
        for lane, (owner, opens) in itertools.product((False, True), (
                (self._re_added, True), (self._re_added, False), (self._removed, True))):
            with self.subTest(owner.__name__, lane=lane, opens=opens):
                for nth, refused, err, _seen in self._owner_at_each_call(
                        owner, lane=lane, opens=opens):
                    self.assertEqual((refused, err), ([], ""), f"call {nth}")

    def test_what_is_put_back_goes_into_the_git_dir_it_was_read_in_or_nowhere(self) -> None:
        # Re-added before the check read what the builder wrote, there is nothing left to
        # refuse; after, copy-in is refused. The last calls are the put-back's own.
        def pointed_elsewhere(entry: Path) -> None:
            (entry / "commondir").write_bytes(f"{self.tmp / 'origin.git'}\n".encode())

        for opens, lane in itertools.product((True, False), (False, True)):
            with self.subTest(lane=lane, opens=opens):
                ends = list(self._owner_at_each_call(self._re_added, lane=lane, opens=opens,
                                                     builder=pointed_elsewhere))
                self.assertEqual([bool(ends[0][1]), bool(ends[-1][1])], [False, True])
                file = self.common / "worktrees" / "other-lane" / "commondir"
                for nth, refused, err, _seen in ends:
                    self.assertIn(refused, ([], [file]), f"call {nth}\n{err}")
                self.assertTrue(any("so nothing was put back" in end[2] for end in ends))

    def test_a_git_dir_made_where_a_file_or_a_link_was_found_is_not_removed_for_it(self) -> None:
        # The builder left one in that git dir's place, or in that of the `worktrees/` holding it.
        # Its owner takes it out, as `git worktree prune` would, and may add the worktree again.
        # Gone before the check looked, there is nothing to refuse; after, copy-in is refused.
        entry, empty = self.common / "worktrees" / "other-lane", self.tmp / "empty"
        wts, removed = entry.parent, ["removed"]
        named = (["it could NOT be put back; move it out by hand before the next Do"],
                 ["its directory was removed or replaced since, so nothing was put back"])
        empty.mkdir()

        def taken_out(tree: Path) -> None:
            for p in (wts, entry):
                if p.is_symlink() or p.is_file():
                    p.unlink()

        def made_again(tree: Path) -> None:
            taken_out(tree)
            shutil.rmtree(tree)
            self._git("worktree", "add", "-q", "--detach", str(tree), "origin/main")

        for opens, lane, at, link, owner, *said in (
                (True, False, entry, False, made_again, removed),
                (False, False, entry, False, made_again, *named),
                (True, False, wts, True, made_again, removed, []),  # found by the link check too
                (True, True, entry, False, made_again, removed),
                (False, True, entry, False, made_again, removed),
                (True, True, entry, True, made_again, removed),
                (True, True, entry, False, taken_out, removed)):

            def left_there(_entry: Path, at: Path = at, link: bool = link) -> None:
                shutil.rmtree(at)
                if link:
                    at.symlink_to(empty, target_is_directory=True)
                else:
                    at.write_bytes(b"")

            with self.subTest(at=at.name, link=link, lane=lane, opens=opens, by=owner.__name__):
                ends = [(set(refused), re.findall(r"while the builder ran; (.*)\.", err))
                        for _nth, refused, err, _seen in self._owner_at_each_call(
                            owner, lane=lane, opens=opens, builder=left_there)]
                self.assertEqual((ends[0], ends[-1][0]), ((set(), []), {at}))
                self.assertEqual([end for end in ends if end != (set(), [])
                                  and (end[0] != {at} or end[1] not in said)], [])

    def test_a_linked_target_re_added_at_any_point_of_the_check_is_refused_unread(self) -> None:
        # The same worktree, now the target checkout itself: the driver's git goes through its
        # git dir, so another one there is refused, and read by nobody. A host that opens no
        # directory cannot tell that before it reads, only after.
        own = self.common / "worktrees" / "other-lane"

        def re_added(tree: Path) -> None:
            self._re_added(tree)
            (own / "config.worktree").write_bytes(b"[core]\n\tsparseCheckout = true\n")

        for opens, lane in itertools.product((True, False), (False, True)):
            with self.subTest(lane=lane, opens=opens):
                for nth, refused, err, seen in self._owner_at_each_call(
                        re_added, lane=lane, opens=opens, target=True):
                    self.assertTrue({own, own.parent} & set(refused), f"call {nth}\n{err}")
                    self.assertFalse(opens and seen, f"call {nth}: it was read\n{err}")

    def test_a_directory_of_the_drivers_own_swapped_at_any_point_of_the_check_is_refused_unread(
            self) -> None:
        # No git makes one of these anew. Whatever swaps one, what the builder changed is put
        # back in the directory recorded at launch or nowhere, and the one in its place is
        # named, with nothing in it opened, listed or written.
        self._launched()  # makes the lane
        own, said_moved = self._lane_entry(), re.compile(r"— (\[.*\]): each no longer the dir")
        ours = {f: f.read_bytes() for f in (self.wt / ".git", own / "commondir", own / "gitdir")}
        for lane, moved in ((None, self.common), (self.wt, self.common), (self.wt, own.parent),
                            (self.wt, own)):
            for nth in itertools.count(1):
                links = leaves._git_links(self.d, lane, self.primary)
                for f in (*ours, self.common / "commondir"):
                    f.write_bytes(b"/elsewhere/.git\n")
                left: dict[str, object] = {}

                def act() -> None:
                    self._swap(moved)
                    left.update(_tree(moved))

                with self._file_system(nth, act) as met, \
                        redirect_stderr(io.StringIO()) as said:
                    leaves._git_redirects(self.d, links)
                err = f"{moved.name}, lane {lane}, call {nth}\n{said.getvalue()}"
                if met.calls >= nth:
                    self.assertEqual(_tree(moved), left, f"it was written into: {err}")
                    there = {(st.st_dev, st.st_ino) for st in
                             map(os.lstat, (moved, *moved.rglob("*")))}
                    self.assertFalse(there & met.read, f"it was read: {err}")
                    named = [Path(p) for p in json.loads(said_moved.search(err)[1])]
                    self.assertTrue([p for p in named if p == moved or moved in p.parents], err)
                    shutil.rmtree(moved)
                    os.rename(self.tmp / f"{moved.name}-aside", moved)
                for f, was in ours.items():
                    f.write_bytes(was)
                (self.common / "commondir").unlink(missing_ok=True)
                if met.calls < nth:
                    self.assertGreater(nth, 40)  # the fixture holds the case: they were counted
                    break

    def test_a_directory_opened_while_another_stood_there_is_not_gone_through(self) -> None:
        # The one recorded at launch, back by the time its path is asked, would answer for the
        # other that was opened there. It is the open one that is held to the record.
        self._new_lane_then_bundle()
        real, copy = os.open, self.tmp / "copy"
        for moved in (self.common, self._lane_entry()):  # opened by its path, and by its name
            with self.subTest(moved=moved.name), redirect_stderr(io.StringIO()) as said:
                links = leaves._git_links(self.d, self.wt, self.primary)
                planted = moved / "commondir"
                planted.write_bytes(b"/elsewhere/.git\n")
                left: list[dict] = []

                def opening(path, flags, *a, **kw):
                    if left or path not in (moved, moved.name):
                        return real(path, flags, *a, **kw)
                    self._swap(moved)
                    left.append(_tree(moved))
                    fd = real(path, flags, *a, **kw)
                    os.rename(moved, copy)
                    os.rename(self.tmp / f"{moved.name}-aside", moved)
                    return fd

                with mock.patch.object(os, "open", opening):
                    changed, _linked = leaves._git_redirects(self.d, links)
                self.assertEqual([_tree(copy)], left, f"written into\n{said.getvalue()}")
                self.assertIn(moved, changed, said.getvalue())
                shutil.rmtree(copy)
                planted.unlink()  # left as the builder wrote it: the common dir has none

    def test_a_link_put_above_the_common_dir_gets_nothing_put_back_beyond_it(self) -> None:
        # Control: the very common dir recorded at launch, but no longer reached the same way.
        planted = self.common / "commondir"

        def act(rec: dict) -> None:
            planted.write_bytes(b"/elsewhere/.git\n")
            self._swap(self.primary, self.tmp / f"{self.primary.name}-aside")

        err = self._copy_in_refused(act)
        self.assertTrue(planted.exists(), err)
        self.assertIn(json.dumps(str(self.primary)), self._refusal(err))

    def test_a_linked_targets_own_git_dir_gone_meanwhile_is_left_to_git(self) -> None:
        # Control: only a directory standing in its place is refused, as for any other there.
        self.cfg.worktree = False
        feature = self._other_lane("feature")
        self.cfg.repo_checkouts = {"org/repo": str(feature)}
        own = _git_dir(feature)
        _rec, err = self._launched(_Fake(act=lambda rec: shutil.rmtree(own)))
        self.assertNotIn(str(own), err)

    def test_a_directory_replaced_under_every_look_is_named_and_left(self) -> None:
        # The check looks again, but not for ever, and never passes over what it could not tell.
        astray = f"{self.tmp / 'origin.git'}\n".encode()
        reading = leaves.worktree._small_file
        for lane, swapped in ((True, "git dir"), (False, "git dir"), (False, "worktrees")):
            with self.subTest(lane=lane, swapped=swapped):
                self.cfg.worktree = lane
                self.d = self._bundle()
                entry = self._another()[1]
                moved = entry if swapped == "git dir" else entry.parent
                asides: list[Path] = []

                def then_replaced(p, *a, **kw):
                    got = reading(p, *a, **kw)
                    if got == astray:
                        asides.append(self.tmp / f"aside-{self.n}-{len(asides)}")
                        os.rename(moved, asides[-1])
                        shutil.copytree(asides[-1], moved)
                    return got

                with mock.patch.object(leaves.worktree, "_small_file", then_replaced):
                    err = self._copy_in_refused(
                        lambda rec: (entry / "commondir").write_bytes(astray))
                self.assertGreater(len(asides), 2)  # the fixture holds the case: each time
                self.assertEqual((entry / "commondir").read_bytes(), astray, "written into")
                self.assertIn(f"{json.dumps(str(moved))} was replaced by another directory each "
                              "time it was looked at", err)
                self.assertIn(json.dumps(str(moved)), self._refusal(err))

    def test_a_host_that_opens_no_directory_puts_back_by_path_but_in_no_other_worktree(
            self) -> None:
        # There the same is accepted. What the builder changed is put back in the common dir,
        # the lane and its git dir, which no other git makes anew while the driver writes.
        check = leaves._git_redirects

        def there(*a):
            with self._file_system(opens=False):
                return check(*a)

        with mock.patch.object(leaves, "_git_redirects", there):
            for lane in (False, True):
                with self.subTest("re-added", lane=lane):
                    self._made_anew(lane)
            self.d = self._bundle()
            astray, other = b"/elsewhere/.git\n", _git_dir(self._other_lane("another"))
            ours = (self.common / "commondir", self.wt / ".git", self._lane_entry() / "commondir")

            def held() -> list[bytes | None]:
                return [f.read_bytes() if f.exists() else None for f in ours]

            was = held()
            err = self._copy_in_refused(lambda rec: [
                f.write_bytes(astray) for f in (*ours, other / "commondir")])
        self.assertEqual(held(), was, err)
        self.assertEqual((other / "commondir").read_bytes(), astray, err)
        self.assertIn("could NOT be put back", _put_back_under(err, other)[0])
        for f in (*ours, other / "commondir"):
            self.assertIn(json.dumps(str(f)), self._refusal(err))

    def test_a_host_that_opens_no_directory_asks_once_more_before_it_puts_back(self) -> None:
        # There the path may lead elsewhere since it was read: here, once the check has found
        # what the builder left in the common dir.
        planted, asking = self.common / "commondir", do_safety._lstat_id
        links = leaves._git_links(self.d, None, self.primary)
        planted.write_bytes(b"/elsewhere/.git\n")

        def then_swapped(p, *a, **kw):
            found = asking(p, *a, **kw)
            if p == planted and not self.swapped:
                self._swap(self.common)
            return found

        with self._file_system(opens=False), redirect_stderr(io.StringIO()) as said, \
                mock.patch.object(do_safety, "_lstat_id", then_swapped):
            changed, _linked = leaves._git_redirects(self.d, links)
        self.assertTrue(self.swapped)  # the fixture holds the fault
        self.assertTrue(planted.exists(), f"removed from the new directory\n{said.getvalue()}")
        self.assertIn(self.common, changed, said.getvalue())

    def test_a_link_where_another_worktrees_directory_stood_is_removed_not_followed(
            self) -> None:
        # Control, with no lane so that `worktrees/` can go too: no git makes a link there.
        self.cfg.worktree = False
        repo = self._stand_in()
        was = _tree(repo / ".git")
        for swapped in ("git dir", "worktrees"):
            with self.subTest(swapped):
                self.d = self._bundle()
                entry = _git_dir(self._other_lane(f"linked-{swapped.replace(' ', '-')}"))
                at = entry if swapped == "git dir" else entry.parent
                err = self._copy_in_refused(lambda rec, at=at: self._swap(at, repo / ".git"))
                self.assertFalse(os.path.lexists(at), "the link was left in place")
                self._is_kept(repo, was, err)
                self.assertIn(json.dumps(str(at)), self._refusal(err))
                self.assertIn(RECREATE, err)

    def test_a_file_where_another_worktrees_directory_stood_is_removed_or_named(self) -> None:
        # Control, with no lane as above: git makes no file there either. One in place of
        # `worktrees/` itself is named and left.
        self.cfg.worktree = False
        for swapped in ("git dir", "worktrees"):
            with self.subTest(swapped):
                self.d = self._bundle()
                entry = _git_dir(self._other_lane(f"filed-{swapped.replace(' ', '-')}"))
                at = entry if swapped == "git dir" else entry.parent

                def file_there(rec: dict, at: Path = at) -> None:
                    shutil.rmtree(at)
                    at.write_bytes(b"x")

                err = self._copy_in_refused(file_there)
                self.assertEqual(os.path.lexists(at), swapped == "worktrees", err)
                self.assertIn(json.dumps(str(at)), self._refusal(err))

    # (d): what the driver's own git goes through is refused once it is another directory, one
    # holding the same bytes included, before anything in it is read. The lane worktree, its git
    # dir and the `worktrees/` that is in have their cells above.

    def _refused_unread(self, moved: Path, tree: Path) -> None:
        """A Do whose builder swaps directory ``moved`` for a copy of itself: refused, naming it,
        with nothing in it listed, read or written, and no git run in ``tree``."""
        spying, read = self._reads_after_the_swap()
        spy, ran = self._git_after_the_swap()
        left: dict[str, object] = {}

        def swap(rec: dict) -> None:
            self._swap(moved)
            left.update(_tree(moved))

        with spy, spying:
            err = self._copy_in_refused(swap)
        self.assertTrue(self.swapped)  # the fixture holds the fault
        self.assertEqual([p for p in read if p == moved or moved in p.parents], [],
                         f"it was listed or read once it was replaced\n{err}")
        self.assertEqual(_tree(moved), left, f"it was written into\n{err}")
        self.assertEqual(_put_back_under(err, moved), [], err)
        self.assertEqual(self._ran_in(ran, tree), [], f"git ran in {tree}\n{err}")
        self.assertIn(json.dumps(str(moved)), self._refusal(err))

    def test_the_common_dir_or_one_above_it_swapped_for_a_copy_refuses_copy_in(self) -> None:
        self._launched()  # makes the lane
        for moved in (self.common, self.primary):
            with self.subTest(moved.name):
                self.d = self._bundle()
                self._refused_unread(moved, self.wt)

    def test_a_linked_targets_own_git_dir_swapped_for_a_copy_refuses_copy_in(self) -> None:
        # The target is itself a linked worktree, so its own git dir lies in `worktrees/` as
        # another worktree's does — but the driver's git runs in the target, and with a lane the
        # next Do adds or resets it from there. Git never empties `worktrees/` around it either.
        for n, (lane, swapped) in enumerate(((False, "git dir"), (False, "worktrees"),
                                             (True, "git dir"))):
            with self.subTest(lane=lane, swapped=swapped):
                self.cfg.worktree = lane
                self.d = self._bundle()
                feature = self._other_lane(f"feature-{n}")
                self.cfg.repo_checkouts = {"org/repo": str(feature)}
                own = _git_dir(feature)
                self._refused_unread(own if swapped == "git dir" else own.parent, feature)

    def test_a_linked_targets_own_git_dir_removed_while_it_was_recorded_refuses_copy_in(
            self) -> None:
        # Its identity could not be read either, as another worktree's above, but it is still
        # the target's: whatever stands there since is not what the launch record holds, and is
        # not read.
        self.cfg.worktree = False
        self._other_lane()  # so `worktrees/` itself stays
        for listed in (True, False):
            with self.subTest(listed=listed):
                self.d = self._bundle()
                self.swapped = False
                feature = self._other_lane(f"feature-{int(listed)}")
                own = _git_dir(feature)
                self.cfg.repo_checkouts = {"org/repo": str(feature)}
                spying, read = self._reads_after_the_swap()

                def add(rec: dict) -> None:
                    self._git("worktree", "add", "-q", "--detach", str(feature), "origin/main")
                    self.swapped = True

                with self._removed_while_recorded(feature, listed=listed) as recorded, spying:
                    err = self._copy_in_refused(add)
                self.assertIsNone(recorded[0].dirs.get(own, "not recorded"))
                self.assertEqual([p for p in read if own in p.parents], [], err)
                self.assertIn(json.dumps(str(own)), self._refusal(err))

    def test_another_worktree_re_added_beside_a_linked_target_is_accepted(self) -> None:
        # Only the target's own git dir there is the driver's git's: any other is its owner's.
        self.cfg.worktree = False
        self.cfg.repo_checkouts = {"org/repo": str(self._other_lane("feature"))}
        tree, entry = self._another()
        anew: list[Path] = []
        self._judged(lambda: anew.extend(self._re_add(tree)), entry)
        self.assertEqual(anew, [entry], "the fixture lost the fault: no new directory")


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
