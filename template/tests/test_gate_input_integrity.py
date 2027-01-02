"""Every git the driver runs in a lane is driven only by state it checked (#1052, of #1030).

A Do builder writes its lane: the tree, the lane's own git dir (`<common>/worktrees/<lane>`:
`HEAD`, `index`, `ORIG_HEAD`, `MERGE_*`, a rebase, bisect or sequencer state, `logs/`,
`info/sparse-checkout`, `commondir`, `gitdir`), the lane's `.git` file, and the object store
every lane shares. The driver then ran porcelain git there, outside every sandbox, and trusted
what it found:

* `reset --hard <base>` in the gate read, `pdca try` and Do's `ensure` moved (or made) the
  branch a builder pointed the lane's HEAD at, or the one an `ORIG_HEAD` it wrote names; a
  lane made off a local branch (the default-branch fallback) was attached to it while the
  builder ran, so the builder's commit moved that branch;
* a loose object swapped under a base blob's id was checked out as the base, and one swapped
  under the id a binary hunk of the patch names was applied as that hunk's result; a
  skip-worktree flag, a narrowed sparse pattern or a link at `index` / `logs/HEAD` had the
  reset leave out, or write through, what the builder chose; a `MERGE_AUTOSTASH` became a
  stash entry; a planted rebase survived for `git rebase --abort` to move `main`;
* a lane `.git` or `commondir` leading to a repository the builder made had the driver's git
  run that repository's smudge filter, and so did a filter the builder named in its lane's
  own `config.worktree` (with `extensions.worktreeConfig` on), once its driver was killed
  while it ran;
* a retry the wrapper spawned in a lane its failed attempt left on `main` committed there.

Now a reset, the sweep and a put-back detach the lane's HEAD first and check out by plumbing,
from no index or in-progress state the builder wrote — the in-progress names git keeps as
refs deleted as refs too, which in a reftable repository is the only way they go; a lane
whose `.git` and git dir do not lead to each other, whose `reftable` is a link (which had
the lane read, and the driver's `update-ref` write, the main checkout's HEAD), or whose
`config.worktree` sets more than sparse checkout's own keys (what `git worktree add` copied
there from the main checkout's own included), gets no git at all, a lane just made included,
and the refusal names the file; the lane is checked before a retry as once its builder
stops, and a retry is not spawned on what that finds; a sweep whose checkout fails part-way
says the lane changed and drops its owner stamp;
a tree a gate, `pdca try`, a publish or the sweep reads
is hashed against its commit — the commit, each tree object from the root down (a mode stored
as old git wrote it included), the index the checkout wrote and every file — a filtered match
counting only when checking it out again from a private object directory gives back the bytes
on disk, and a file no filtered match can vouch for (an `$Id$` committed expanded, under
`ident`) is refused for what it is, not as a swapped object; `patch.diff` is applied reading
no object from the shared store; a HEAD the builder attached, or left detached at an id that
names no commit git can read, is put back and copy-in refused, whatever else #1029's check
found there; a Do that stops before its builder process started — refused, failed,
interrupted, its command not found, a script whose `#!` interpreter is not there or whose
`#!/usr/bin/env` line names a command the PATH lacks, under a memory bound's wrapper too, or
that wrapper exiting before it runs the probe, interactive or not — puts a reused lane back on
its branch, whole, naming the branch last, so
a put-back that fails leaves the lane detached and says so; a branch found while a launch the
driver never saw end is recorded for the lane (its driver killed while the builder ran) is
never put back, the lane detached and named; a lane the driver never detached is left as
found, with nothing said; and the paths a reset removes are decided from the previous HEAD's
tree, never the lane's index.

Offline fixture (as in `test_builder_sandbox.py`): a temp instance root beside a local git
target, the builder faked by monkeypatching `leaves._invoke_leaf_resilient` (or, for a command
that cannot start and for a retry, only `leaves._invoke` under the real wrapper) with a fake
whose `act` tampers with the lane, each Do driven by `driver.advance` from PLANNED (a killed
driver's by a fork of the test, killed while its builder runs). Only modules on `main`
are imported, and every symbol the change adds is reached through `getattr`, so with the
production change reverted every cell loads and fails on an assertion. The cells marked
"guard" pass both ways: they pin what must keep working.

Run from the template root:  PYTHONPATH=src python3 -m unittest tests.test_gate_input_integrity
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import unittest
import zlib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import driver, evidence, leaves, state, sweep, worktree
from pdca_harness.config import Config, LeafConfig

OUT_ENV = "PDCA_DO_OUTPUT"
TEST_FILE = "tests/test_x.py"
REFUSED = getattr(leaves, "DoRefused", None) or type("DoRefusedMissing", (Exception,), {})
#: A patch that applies onto every base below: `f` is `base\n` in each.
PATCH = "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1 +1 @@\n-base\n+patched\n"


def _new(name: str, module=worktree):
    """A symbol the change adds; its absence fails the cell, not the import."""
    found = getattr(module, name, None)
    if found is None:
        raise AssertionError(f"{module.__name__}.{name} does not exist")
    return found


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


def _run(*cmd: str, cwd: Path | None = None, check: bool = True) -> sp.CompletedProcess:
    return sp.run(list(cmd), cwd=cwd, capture_output=True, text=True, check=check)


def _stage(dest: Path) -> None:
    (dest / "patch.diff").write_text("--- a/f\n+++ b/f\n@@ staged @@\n", encoding="utf-8")
    (dest / "build-notes.md").write_text("# notes\n", encoding="utf-8")
    (dest / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
    (dest / TEST_FILE).write_text("def test_x():\n    assert True\n", encoding="utf-8")


class _Fake:
    """`leaves._invoke_leaf_resilient`, faked: one builder run. Asks for attempt 1's prompt, as
    the wrapper does right before it spawns the builder, tells the caller the builder's
    process has started (`on_spawn`, which the real wrapper hands to `leaves._invoke`, where a
    successful spawn calls it), runs ``act(record)`` (the tampering), stages the outputs into
    ``$PDCA_DO_OUTPUT`` and returns None (exit 0)."""

    def __init__(self, act=None) -> None:
        self.act = act
        self.calls: list[dict] = []

    def __call__(self, leaf, workdir, prompt, **kw):
        if callable(prompt):
            prompt(1)
        if callable(kw.get("on_spawn")):
            kw["on_spawn"]()
        env = dict(kw.get("env") or {})
        rec = {"workdir": Path(workdir), "env": env}
        self.calls.append(rec)
        if self.act is not None:
            self.act(rec)
        if env.get(OUT_ENV):
            _stage(Path(env[OUT_ENV]))
        return None


class _Lane(unittest.TestCase):
    """A temp instance root beside a local git target (a clone with `main` on `origin`); one
    PLANNED bundle per Do, advanced by `driver.advance` in the lane `<tmp>/checkout.pdca-wt`."""

    family = "claude"
    argv: tuple[str, ...] = ("claude", "-p")
    #: The primary checkout's ref store (`git clone --ref-format`); "" is git's default.
    ref_format = ""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "instance"
        self.root.mkdir()
        _claude_builder_ready(self, self.root)
        self.primary = self.tmp / "checkout"
        origin = self.tmp / "origin.git"
        _run("git", "init", "-q", "--bare", str(origin))
        _run("git", "clone", "-q", *(("--ref-format", self.ref_format) if self.ref_format
                                     else ()), str(origin), str(self.primary))
        for args in (("config", "user.email", "t@example.com"), ("config", "user.name", "T"),
                     ("config", "commit.gpgsign", "false")):
            self._git(*args)
        (self.primary / "f").write_text("base\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "base")
        self._git("branch", "-M", "main")
        self._git("push", "-q", "-u", "origin", "main")
        # The driver fetches before Do; a git that makes `refs/remotes/origin/HEAD` on a fetch
        # (`remote.<name>.followRemoteHEAD`) makes it here, before any cell reads the refs.
        self._git("fetch", "-q", "origin")
        self.common = (self.primary / ".git").resolve()
        self.cfg = _cfg(self.root, LeafConfig(mode="command", family=self.family,
                                              argv=list(self.argv)))
        self.cfg.repo_checkouts = {"org/repo": str(self.primary)}
        self.wt = self.tmp / "checkout.pdca-wt"
        self.n = 0
        self.d = self._bundle()

    # ---- helpers ---------------------------------------------------------------------
    def _git(self, *a: str, cwd: Path | None = None) -> str:
        return _run("git", "-C", str(cwd or self.primary), *a).stdout

    def _commit(self, msg: str, cwd: Path | None = None) -> None:
        self._git("add", "-A", cwd=cwd)
        self._git("commit", "-q", "-m", msg, cwd=cwd)

    def _bundle(self, target: str = "org/repo @ main") -> Path:
        self.n += 1
        d = self.cfg.bundle(f"GI{self.n}")
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            f"- **Slug:** gate-input\n- **Repo + branch target:** {target}\n"
            f"- **Test file:** {TEST_FILE}\n", encoding="utf-8")
        return d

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

    def _built(self, act=None) -> str:
        """A Do whose builder runs ``act`` and is copied in (BUILT); then the bundle's patch is
        one that applies, for the gate read. Its stderr."""
        fake = _Fake(act=act)
        err, raised = self._do(fake)
        self.assertEqual(len(fake.calls), 1, f"{raised!r}\n{err}")
        self.assertIsNone(raised, f"{raised!r}\n{err}")
        self.assertEqual(state.state(self.d), state.BUILT, err)
        evidence.write(self.d, "patch.diff", PATCH)   # as if Do had brought it in (#1289)
        return err

    def _gitdir(self, tree: Path | None = None) -> Path:
        return Path(_run("git", "-C", str(tree or self.wt), "rev-parse",
                         "--absolute-git-dir").stdout.strip())

    def _refs(self) -> str:
        """Every ref the primary checkout has, as `for-each-ref` prints it."""
        return self._git("for-each-ref")

    def _put_refs_back(self, refs: str) -> None:
        """Undo what a leg did to the primary's refs — each ref back at its tip, a ref it made
        deleted — so the next leg is judged on its own. (Only the reverted fix moves one.)"""
        def tips(text: str) -> dict[str, str]:
            return {line.split("\t", 1)[1]: line.split(" ", 1)[0]
                    for line in text.splitlines() if "\t" in line}

        want, now = tips(refs), tips(self._refs())
        todo = [f"update {ref} {oid}" for ref, oid in want.items() if now.get(ref) != oid]
        todo += [f"delete {ref}" for ref in now if ref not in want]
        if todo:
            sp.run(["git", "-C", str(self.primary), "update-ref", "--no-deref", "--stdin"],
                   input="".join(f"{c}\n" for c in todo), text=True, check=True)

    def _lane_head(self, tree: Path | None = None) -> tuple[int, str]:
        """`symbolic-ref -q HEAD` in the lane: (exit code, the branch)."""
        got = _run("git", "-C", str(tree or self.wt), "symbolic-ref", "-q", "HEAD", check=False)
        return got.returncode, got.stdout.strip()

    def _tip(self, ref: str) -> str:
        return _run("git", "-C", str(self.primary), "rev-parse", "--verify", "--quiet", ref,
                    check=False).stdout.strip()

    def _primary_git(self) -> dict[str, tuple]:
        """The primary checkout's own `.git` — everything but the object store, the lanes'
        own git dirs and FETCH_HEAD — each file by its bytes, each link by its target."""
        found: dict[str, tuple] = {}
        for dirpath, dirnames, filenames in os.walk(self.common):
            if Path(dirpath) == self.common:
                dirnames[:] = [n for n in dirnames if n not in ("objects", "worktrees")]
                filenames = [n for n in filenames if n != "FETCH_HEAD"]
            for name in filenames + dirnames:
                p = Path(dirpath) / name
                rel = str(p.relative_to(self.common))
                if p.is_symlink():
                    found[rel] = ("link", os.readlink(p))
                elif p.is_file():
                    found[rel] = ("file", hashlib.sha256(p.read_bytes()).hexdigest())
        return found

    def _quiet(self, call):
        """``call()`` with its stderr kept: (result or the WorktreeError it raised, stderr)."""
        with redirect_stderr(io.StringIO()) as said:
            try:
                got = call()
            except worktree.WorktreeError as exc:
                got = exc
        return got, said.getvalue()

    def _later_resets(self) -> tuple:
        """Every reset the driver runs in the lane after the gate read: the next Do's, `pdca
        try`'s and the end-of-flow sweep's (`sweep_worktrees = "clean"`, the default)."""
        return (("the next Do's ensure", lambda: worktree.ensure(self.d, self.cfg)),
                ("pdca try", lambda: worktree.stage(self.d, self.cfg)),
                ("the end-of-flow sweep",
                 lambda: sweep.sweep(self.cfg, [self.d], mode="clean")))

    def _killed_mid_build(self, act) -> None:
        """The Do of ``self.d``, run by a driver of its own (a fork) whose builder runs ``act``
        and which is then killed (SIGKILL) while that builder runs: nothing the driver does
        once a builder stops runs. What a killed driver leaves, made for real."""
        pid = os.fork()
        if pid == 0:
            code = 3   # the builder never ran, or `act` failed
            try:
                quiet = os.open(os.devnull, os.O_WRONLY)
                os.dup2(quiet, 1)
                os.dup2(quiet, 2)

                def killed(rec: dict) -> None:
                    act(rec)
                    os.kill(os.getpid(), signal.SIGKILL)

                with mock.patch.object(leaves, "_invoke_leaf_resilient", _Fake(act=killed)), \
                        redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                    driver.advance(self.d, self.cfg)
                code = 4   # the builder ran, and the driver was not killed
            finally:
                os._exit(code)
        _pid, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL,
                        f"the Do's driver was not killed while its builder ran: {status}")


# --------------------------------------------------------------------------------------
# Refs: no lane git moves a ref but the lane's own HEAD.
# --------------------------------------------------------------------------------------
class NoRefMovesThroughTheLane(_Lane):
    """The builder writes its lane's HEAD and ORIG_HEAD. `reset --hard <base>` there moved or
    made the branch a planted HEAD names, and the next porcelain `reset` moved the one a
    planted `ORIG_HEAD` names. Now every lane git writes no ref but the lane's own HEAD."""

    VICTIMS = ("refs/heads/main", "refs/heads/pdca/lane-b", "refs/heads/made-by-a-reset")

    def setUp(self) -> None:
        super().setUp()
        # `main` a commit ahead of the base (origin/main); lane B on a branch of its own with a
        # commit of its own; `held` at the base, for the put-back. A reset to the base through
        # `main` or `pdca/lane-b` would move it; through a new name it would make one.
        (self.primary / "local").write_text("main's own\n", encoding="utf-8")
        self._commit("main's own")
        lane_b = self.tmp / "checkout.pdca-wt-l2"
        self._git("worktree", "add", "-q", "-b", "pdca/lane-b", str(lane_b), "origin/main")
        (lane_b / "b").write_text("lane B\n", encoding="utf-8")
        self._commit("lane B", cwd=lane_b)
        self._git("branch", "held", "origin/main")
        self.base = self._tip("origin/main")
        self.assertNotEqual(self._tip("main"), self.base)

    def _attach(self, ref: str) -> None:
        self._git("symbolic-ref", "HEAD", ref, cwd=self.wt)

    def _orig_head(self, ref: str = "refs/heads/main") -> None:
        """What a builder may write: a commit of its own on the lane's detached HEAD, and an
        ORIG_HEAD naming ``ref``, which a porcelain `git reset` writes the old HEAD through."""
        self._git("commit", "-q", "--allow-empty", "-m", "its own", cwd=self.wt)
        (self._gitdir() / "ORIG_HEAD").write_text(f"ref: {ref}\n", encoding="utf-8")

    def _legs(self) -> tuple:
        """The driver's lane git after a Do: the gate read, the next Do's ensure, the sweep
        and a put-back. The sweep leg is a guard (its `reset --hard` takes no commit)."""
        reattach = getattr(worktree, "reattach", None)
        return (("the gate read", lambda: worktree.for_gate(self.d, self.cfg)),
                ("the next Do's ensure", lambda: worktree.ensure(self.d, self.cfg)),
                ("the end-of-flow sweep", lambda: sweep.sweep(self.cfg, [self.d], mode="clean")),
                ("a put-back", lambda: _new("reattach")(self.wt, "refs/heads/held")
                 if reattach is None else reattach(self.wt, "refs/heads/held")))

    def test_a_head_the_builder_attached_is_put_back_and_copy_in_is_refused(self) -> None:
        for ref in self.VICTIMS:
            with self.subTest(victim=ref):
                self.d = self._bundle()
                refs = self._refs()
                fake = _Fake(act=lambda _rec, ref=ref: self._attach(ref))
                err, raised = self._do(fake)
                self.assertEqual(len(fake.calls), 1, f"{raised!r}\n{err}")
                self.assertIsInstance(raised, REFUSED, f"copy-in went ahead: {raised!r}\n{err}")
                self.assertEqual(state.state(self.d), state.PLANNED, err)
                refused = [ln for ln in err.splitlines() if "Do refused:" in ln]
                self.assertEqual(len(refused), 1, err)
                self.assertIn(str(self._gitdir() / "HEAD"), refused[0])
                self.assertIn(ref, err)
                # Put back detached at its launch commit.
                self.assertEqual(self._lane_head(), (1, ""), err)
                self.assertEqual(self._git("rev-parse", "HEAD", cwd=self.wt).strip(), self.base)
                self.assertEqual(self._refs(), refs, err)

    def test_a_head_git_cannot_read_is_put_back_and_copy_in_is_refused(self) -> None:
        def garble(_rec: dict) -> None:
            (self._gitdir() / "HEAD").write_text("not a ref\n", encoding="utf-8")

        refs = self._refs()
        fake = _Fake(act=garble)
        err, raised = self._do(fake)
        self.assertEqual(len(fake.calls), 1, f"{raised!r}\n{err}")
        self.assertIsInstance(raised, REFUSED, f"copy-in went ahead: {raised!r}\n{err}")
        self.assertIn("can no longer be read", err)
        self.assertEqual(self._lane_head(), (1, ""), err)
        self.assertEqual(self._git("rev-parse", "HEAD", cwd=self.wt).strip(), self.base)
        got, said = self._quiet(lambda: worktree.for_gate(self.d, self.cfg))
        self.assertNotIsInstance(got, Exception, said)
        self.assertEqual(self._refs(), refs)

    def test_a_head_naming_no_commit_is_put_back_and_copy_in_is_refused(self) -> None:
        # Detached, but at an id that names no commit git can read: `symbolic-ref` alone takes
        # it for detached. Before copy-in the HEAD must be detached AND name a commit that
        # resolves; else it is put back detached at its launch commit, and copy-in refused.
        def own_commit_gone(_rec: dict) -> None:   # its own commit, whose object it removes
            self._git("commit", "-q", "--allow-empty", "-m", "its own", cwd=self.wt)
            mine = self._git("rev-parse", "HEAD", cwd=self.wt).strip()
            (self.common / "objects" / mine[:2] / mine[2:]).unlink()

        def no_object(_rec: dict) -> None:   # a well-formed id that names nothing
            (self._gitdir() / "HEAD").write_text("0123456789abcdef" * 2 + "01234567\n",
                                                 encoding="utf-8")

        def a_blob(_rec: dict) -> None:   # an object that is no commit
            blob = self._git("rev-parse", "HEAD:f", cwd=self.wt).strip()
            (self._gitdir() / "HEAD").write_text(f"{blob}\n", encoding="utf-8")

        for what, act in (("its own commit, its object removed", own_commit_gone),
                          ("an id of no object", no_object), ("a blob's id", a_blob)):
            with self.subTest(what):
                self.d = self._bundle()
                refs = self._refs()
                fake = _Fake(act=act)
                err, raised = self._do(fake)
                self.assertEqual(len(fake.calls), 1, f"{raised!r}\n{err}")
                self.assertIsInstance(raised, REFUSED, f"copy-in went ahead: {raised!r}\n{err}")
                self.assertEqual(state.state(self.d), state.PLANNED, err)
                refused = [ln for ln in err.splitlines() if "Do refused:" in ln]
                self.assertEqual(len(refused), 1, err)
                self.assertIn(str(self._gitdir() / "HEAD"), refused[0])
                self.assertIn("no commit git can read", err)
                # Put back detached at its launch commit.
                self.assertEqual(self._lane_head(), (1, ""), err)
                self.assertEqual(self._git("rev-parse", "HEAD", cwd=self.wt).strip(), self.base)
                self.assertEqual(self._refs(), refs, err)

    def test_a_branch_head_planted_beside_a_git_redirect_is_taken_off_for_good(self) -> None:
        # The builder points its lane's HEAD at `main` AND appends a byte to the lane's `.git`,
        # which #1029's check finds and puts back: the HEAD is checked after that put-back as
        # well. Neither the end-of-flow sweep nor the next Do's put-back may then leave the
        # lane on `main`, where any porcelain git run there would move it.
        refs = self._refs()

        def plant(_rec: dict) -> None:
            self._attach("refs/heads/main")
            with open(self.wt / ".git", "ab") as dotgit:
                dotgit.write(b"x")

        fake = _Fake(act=plant)
        err, raised = self._do(fake)
        self.assertEqual(len(fake.calls), 1, f"{raised!r}\n{err}")
        self.assertIsInstance(raised, REFUSED, f"copy-in went ahead: {raised!r}\n{err}")
        refused = [ln for ln in err.splitlines() if "Do refused:" in ln]
        self.assertEqual(len(refused), 1, err)
        self.assertIn(str(self._gitdir() / "HEAD"), refused[0])
        self.assertEqual(self._lane_head(), (1, ""), f"after the Do the lane is on main\n{err}")
        self.assertEqual(self._git("rev-parse", "HEAD", cwd=self.wt).strip(), self.base)
        self.assertEqual(self._refs(), refs, err)
        # Planted again, where no check once a builder stops looks (another lane's builder, a
        # person), before the end-of-flow sweep: the sweep detaches it where it is.
        self._attach("refs/heads/main")
        with redirect_stderr(io.StringIO()):
            lines = sweep.sweep(self.cfg, [self.d], mode="clean")
        self.assertEqual(self._lane_head(), (1, ""),
                         "after the sweep the lane is on main:\n" + "\n".join(lines))
        self.assertTrue([ln for ln in lines if "refs/heads/main" in ln], "\n".join(lines))
        self.assertEqual(self._refs(), refs)
        # The next Do stops before its builder starts: nothing puts the lane on `main`.
        self.d = self._bundle()
        fake = _Fake()
        with mock.patch.object(leaves, "_new_output_dir", side_effect=OSError("disk full")):
            err, raised = self._do(fake)
        self.assertEqual(len(fake.calls), 0, err)
        self.assertIsNotNone(raised, err)
        self.assertEqual(self._lane_head(), (1, ""), f"the failed launch put the lane on main\n"
                                                     f"{err}")
        self.assertEqual(self._refs(), refs, err)

    @unittest.skipUnless(hasattr(os, "fork"), "killing a driver mid-build here needs fork")
    def test_a_branch_planted_while_a_killed_driver_ran_is_never_put_back(self) -> None:
        # The round-3 ruling's cell. Do #1 reaches BUILT. The state its "plant symbolic-ref
        # HEAD refs/heads/main" stands for — what a killed driver leaves — is made for real:
        # Do #2's builder points the lane's HEAD at `main`, and its driver is killed while that
        # builder runs (SIGKILL; a SIGTERM or SIGHUP no handler catches ends it the same way),
        # so no check of the lane's HEAD runs once the builder stops. The next Do stops before
        # its builder starts: it must not put the lane back on `main`, the branch it finds the
        # lane on. It detaches the lane, and a stderr line names the lane and `main`.
        refs = self._refs()
        self._built()   # Do #1
        self.d = self._bundle()   # Do #2, run by a driver of its own, killed mid-build
        pid = os.fork()
        if pid == 0:
            code = 3   # the builder never ran
            try:
                quiet = os.open(os.devnull, os.O_WRONLY)
                os.dup2(quiet, 1)
                os.dup2(quiet, 2)

                def plant(_rec: dict) -> None:
                    self._attach("refs/heads/main")
                    os.kill(os.getpid(), signal.SIGKILL)

                with mock.patch.object(leaves, "_invoke_leaf_resilient", _Fake(act=plant)), \
                        redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                    driver.advance(self.d, self.cfg)
                code = 4   # the builder ran, and the driver was not killed
            finally:
                os._exit(code)
        _pid, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL,
                        f"Do #2's driver was not killed while its builder ran: {status}")
        self.assertEqual(self._lane_head(), (0, "refs/heads/main"),
                         "the killed Do left no planted HEAD to test against")
        self.assertEqual(self._refs(), refs)
        self.d = self._bundle()   # Do #3 stops before its builder starts
        fake = _Fake()
        with mock.patch.object(leaves, "_new_output_dir", side_effect=OSError("disk full")):
            err, raised = self._do(fake)
        self.assertEqual(len(fake.calls), 0, err)
        self.assertIsNotNone(raised, err)
        self.assertEqual(self._lane_head(), (1, ""),
                         f"the refused launch put the lane back on main\n{err}")
        named = [ln for ln in err.splitlines() if "refs/heads/main" in ln and str(self.wt) in ln]
        self.assertTrue(named, f"no line names the lane and main\n{err}")
        self.assertEqual(self._refs(), refs, err)
        # No builder has stopped since, so the killed Do's launch is still unsettled. Found on
        # `main` again by a Do whose reset then cannot detach the lane (the tree of its HEAD
        # cannot be listed, so no worktree): the lane is detached all the same, before the
        # reset, and named.
        self._attach("refs/heads/main")
        self.d = self._bundle()   # Do #4
        fake = _Fake()
        with mock.patch.object(worktree, "_head_paths", return_value=None):
            err, raised = self._do(fake)
        self.assertEqual(len(fake.calls), 0, err)
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self.assertEqual(self._lane_head(), (1, ""), f"the refused Do left the lane on main\n{err}")
        named = [ln for ln in err.splitlines() if "refs/heads/main" in ln and str(self.wt) in ln]
        self.assertTrue(named, f"no line names the lane and main\n{err}")
        self.assertEqual(self._refs(), refs, err)

    def test_a_retry_is_not_spawned_in_a_lane_left_on_a_branch(self) -> None:
        # The round-4 ruling's cell. Attempt 1 of the builder points its lane's HEAD at `main`
        # and fails as transient infra does (exit 1 before any work), so the REAL retry wrapper
        # (only its spawn, `leaves._invoke`, faked) would spawn attempt 2 in that lane, whose
        # commit would move `main`. The lane is checked before a retry as once the builder
        # stops: its HEAD is put back detached at launch, attempt 2 is not spawned, and the one
        # refusal names the lane's HEAD. First, a guard: an attempt 1 that planted nothing is
        # retried, and that Do reaches BUILT.
        for plant in (False, True):
            with self.subTest(attempt_1_plants=plant):
                self.d = self._bundle()
                refs = self._refs()
                attempts: list[str] = []

                def spawn(leaf, workdir, prompt, *, plant=plant, attempts=attempts, **kw):
                    attempts.append(prompt)
                    if callable(kw.get("on_spawn")):
                        kw["on_spawn"]()   # the builder's process has started
                    if len(attempts) == 1:
                        if plant:
                            self._attach("refs/heads/main")
                        raise leaves.LeafError(1, list(leaf.argv), produced=False)
                    _run("git", "-C", str(self.wt), "commit", "-q", "--allow-empty", "-m",
                         f"attempt {len(attempts)}", check=False)
                    _stage(Path(kw["env"][OUT_ENV]))

                err, raised = io.StringIO(), None
                with mock.patch.object(leaves, "_invoke", spawn), \
                        mock.patch.object(leaves.time, "sleep"), \
                        redirect_stderr(err), redirect_stdout(io.StringIO()):
                    try:
                        driver.advance(self.d, self.cfg)
                    except Exception as exc:  # noqa: BLE001 — the refusal is expected
                        raised = exc
                err = err.getvalue()
                moved = self._refs()
                self._put_refs_back(refs)
                self.assertEqual(moved, refs, f"a branch moved through the lane\n{err}")
                self.assertEqual(self._lane_head(), (1, ""), err)
                if not plant:
                    self.assertEqual(len(attempts), 2, err)
                    self.assertIsNone(raised, f"{raised!r}\n{err}")
                    self.assertEqual(state.state(self.d), state.BUILT, err)
                    continue
                self.assertEqual(len(attempts), 1, f"attempt 2 was spawned in the lane\n{err}")
                self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
                self.assertEqual(state.state(self.d), state.PLANNED, err)
                refused = [ln for ln in err.splitlines() if "Do refused:" in ln]
                self.assertEqual(len(refused), 1, err)
                self.assertIn(str(self._gitdir() / "HEAD"), refused[0])
                self.assertEqual(self._git("rev-parse", "HEAD", cwd=self.wt).strip(), self.base)

    def test_no_lane_git_moves_a_ref_through_a_planted_head(self) -> None:
        # Planted where the check once the builder stops does not look (another lane's
        # builder, a person): each lane git after a Do still moves and makes no branch.
        self._built()
        for ref in self.VICTIMS:
            for what, leg in self._legs():
                with self.subTest(victim=ref, leg=what):
                    refs = self._refs()
                    self._attach(ref)
                    self._quiet(leg)
                    moved = self._refs()
                    self._put_refs_back(refs)
                    self.assertEqual(moved, refs,
                                     f"{what} moved or made a branch through the lane's HEAD")

    def test_no_lane_git_moves_a_ref_through_a_planted_orig_head(self) -> None:
        refs = self._refs()
        self._built(act=lambda _rec: self._orig_head())
        self.assertEqual(self._refs(), refs)
        # The put-back leg comes last of these: it leaves the lane on `held`, where a commit
        # of the test's own would move it.
        mine = ("your own `git reset --hard` in what pdca try staged",
                lambda: (worktree.stage(self.d, self.cfg),
                         self._git("reset", "-q", "--hard", cwd=self.wt)))
        legs = self._legs()
        for what, leg in (*legs[:-1], mine, legs[-1]):
            with self.subTest(leg=what):
                self._orig_head()
                refs = self._refs()
                self._quiet(leg)
                moved = self._refs()
                self._put_refs_back(refs)
                self.assertEqual(moved, refs, f"{what} moved main through ORIG_HEAD")

    #: What :meth:`_in_progress` plants in the lane's git dir.
    IN_PROGRESS = ("rebase-merge", "REBASE_HEAD", "BISECT_START", "sequencer")

    def _in_progress(self) -> None:
        """What a builder may write in its lane's git dir: a rebase of `main` under way whose
        `orig-head` is the base, so the `git rebase --abort` that `git status` suggests moves
        `main` there; a bisect started from `main`, so `git bisect reset` puts the lane on it;
        and a cherry-pick sequence."""
        gitdir = self._gitdir()
        rebase, seq = gitdir / "rebase-merge", gitdir / "sequencer"
        rebase.mkdir(exist_ok=True)
        seq.mkdir(exist_ok=True)
        for path, text in ((rebase / "head-name", "refs/heads/main\n"),
                           (rebase / "onto", f"{self.base}\n"),
                           (rebase / "orig-head", f"{self.base}\n"),
                           (rebase / "interactive", ""), (rebase / "git-rebase-todo", ""),
                           (rebase / "done", ""), (gitdir / "REBASE_HEAD", f"{self.base}\n"),
                           (gitdir / "BISECT_START", "main\n"),
                           (seq / "head", f"{self.base}\n"),
                           (seq / "todo", f"pick {self.base} base\n")):
            path.write_text(text, encoding="utf-8")

    def test_no_planted_rebase_bisect_or_sequence_survives_a_lane_git(self) -> None:
        self._built(act=lambda _rec: self._in_progress())
        for what, leg in self._legs():
            with self.subTest(leg=what):
                self._in_progress()
                refs = self._refs()
                self._quiet(leg)
                left = [n for n in self.IN_PROGRESS if os.path.lexists(self._gitdir() / n)]
                # What a person runs in the lane next, as `git status` suggests it.
                head = self._lane_head()
                _run("git", "-C", str(self.wt), "rebase", "--abort", check=False)
                _run("git", "-C", str(self.wt), "bisect", "reset", check=False)
                moved, now = self._refs(), self._lane_head()
                self._put_refs_back(refs)
                if now != head:
                    self._git("update-ref", "--no-deref", "HEAD", self.base, cwd=self.wt)
                self.assertEqual(left, [], f"{what} left what a builder planted")
                self.assertEqual(moved, refs, f"after {what}, `git rebase --abort` in the lane "
                                              "moved main")
                self.assertEqual(now, head, f"after {what}, `git bisect reset` in the lane "
                                            "put it on a branch")

    def test_the_lane_is_detached_while_the_builder_runs(self) -> None:
        # A lane that held a branch before Do (reused), and a lane made off a local branch
        # (the default-branch fallback, a brief that names no base): detached at the base
        # inside the builder's run, so its commit moves no branch.
        self._git("worktree", "add", "-q", "-b", "lane-own", str(self.wt), "origin/main")
        for what, target, branch in (("a reused lane that held a branch", "org/repo @ main",
                                      "refs/heads/lane-own"),
                                     ("a lane made off the default branch", "org/repo",
                                      "refs/heads/main")):
            with self.subTest(what):
                if branch == "refs/heads/main":
                    self._git("worktree", "remove", "--force", str(self.wt))
                self.d = self._bundle(target)
                tip = self._tip(branch)
                got: dict = {}

                def act(_rec: dict, got=got) -> None:
                    got["head"] = self._lane_head()
                    got["at"] = self._git("rev-parse", "HEAD", cwd=self.wt).strip()
                    got["commit"] = _run("git", "-C", str(self.wt), "commit", "-q",
                                         "--allow-empty", "-m", "the builder's", check=False)

                fake = _Fake(act=act)
                err, raised = self._do(fake)
                self.assertEqual(len(fake.calls), 1, f"{raised!r}\n{err}")
                self.assertEqual(got["head"][0], 1,
                                 f"inside the builder's run the lane held {got['head'][1]}")
                self.assertEqual(got["at"], tip, err)
                self.assertEqual(got["commit"].returncode, 0, got["commit"].stderr)
                self.assertEqual(self._tip(branch), tip, f"the builder's commit moved {branch}")


class NoPlantedInProgressRefSurvives(_Lane):
    """The in-progress names git keeps as refs — `ORIG_HEAD`, `CHERRY_PICK_HEAD`, `REBASE_HEAD`,
    `BISECT_HEAD` pointed at `main`, and a `MERGE_AUTOSTASH` naming a commit — planted with git
    itself, as a builder's own git writes them. With git's default ref store they are files in
    the lane's git dir. Every lane git takes them all out, so a person's `git reset --hard` in
    the lane next moves no branch through `ORIG_HEAD` and stores no stash entry."""

    PLANTED = ("ORIG_HEAD", "CHERRY_PICK_HEAD", "REBASE_HEAD", "BISECT_HEAD", "MERGE_AUTOSTASH")

    def setUp(self) -> None:
        super().setUp()
        # `main` a commit ahead of the base, so a `git reset` writing through ORIG_HEAD moves
        # it; `held` at the base, for the put-back.
        (self.primary / "local").write_text("main's own\n", encoding="utf-8")
        self._commit("main's own")
        self._git("branch", "held", "origin/main")

    def _plant(self, _rec: dict | None = None) -> None:
        for name in self.PLANTED[:-1]:
            self._git("symbolic-ref", name, "refs/heads/main", cwd=self.wt)
        (self.wt / "f").write_text("stashed\n", encoding="utf-8")
        stash = self._git("stash", "create", cwd=self.wt).strip()
        self._git("checkout", "-q", "--", "f", cwd=self.wt)
        self.assertTrue(stash, "git stash create made no commit")
        self._git("update-ref", "MERGE_AUTOSTASH", stash, cwd=self.wt)

    def _left(self) -> list[str]:
        """The planted names git still finds in the lane."""
        def found(*args: str) -> bool:
            return _run("git", "-C", str(self.wt), *args, check=False).returncode == 0

        return [name for name in self.PLANTED if found("rev-parse", "-q", "--verify", name)
                or found("symbolic-ref", "-q", name)]

    def test_every_lane_git_takes_them_out(self) -> None:
        self._built(act=self._plant)
        legs = (("the gate read", lambda: worktree.for_gate(self.d, self.cfg)),
                ("the next Do's ensure", lambda: worktree.ensure(self.d, self.cfg)),
                ("pdca try", lambda: worktree.stage(self.d, self.cfg)),
                ("the end-of-flow sweep", lambda: sweep.sweep(self.cfg, [self.d], mode="clean")),
                ("a put-back", lambda: _new("reattach")(self.wt, "refs/heads/held")))
        for what, leg in legs:
            with self.subTest(leg=what):
                self._plant()
                self.assertEqual(self._left(), list(self.PLANTED), "planted nothing")
                refs = self._refs()
                self._quiet(leg)
                left = self._left()
                # What a person runs in the lane next.
                _run("git", "-C", str(self.wt), "reset", "-q", "--hard", check=False)
                moved = self._refs()
                self._put_refs_back(refs)
                self.assertEqual(left, [], f"{what} left what a builder planted")
                self.assertEqual(moved, refs, f"after {what}, `git reset --hard` in the lane "
                                              "moved main or stored a stash entry")


def _skip_without_reftable() -> None:
    """Skip the class when this git cannot make a repository whose refs lie in a reftable."""
    with tempfile.TemporaryDirectory() as tmp:
        if _run("git", "init", "-q", "--ref-format=reftable", tmp, check=False).returncode != 0:
            raise unittest.SkipTest("this git cannot make a reftable repository")


class NoPlantedInProgressRefSurvivesAReftable(NoPlantedInProgressRefSurvives):
    """The same, in a repository whose refs lie in a reftable (`git clone --ref-format=
    reftable`): there each planted name is a ref in the lane's own `reftable/`, no file at all,
    so only deleting it as a ref takes it out."""

    ref_format = "reftable"

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        _skip_without_reftable()


class ALinkedReftableGetsNoGit(_Lane):
    """Where refs lie in a reftable, a lane's own refs — its HEAD among them — are what its git
    dir's `reftable/` holds, and git reads and writes them wherever that leads. A builder that
    swaps it for a link to the main checkout's `reftable/` has the lane read the main
    checkout's HEAD, on `main`: the HEAD check once the builder stops would then detach the main
    checkout's HEAD through it, and a reset (the fix reverted) move `main`. A lane whose
    `reftable` is no directory gets no git: copy-in is refused, naming the link, and no lane
    git after the Do writes the main checkout's refs."""

    ref_format = "reftable"

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        _skip_without_reftable()

    def _link(self, _rec: dict | None = None) -> None:
        reftable = self._gitdir() / "reftable"
        reftable.rename(reftable.with_name("reftable.was"))
        reftable.symlink_to(self.common / "reftable", target_is_directory=True)

    def test_no_lane_git_writes_through_it(self) -> None:
        self._built()   # Do #1: the lane, made and checked
        self.d = self._bundle()
        reftable = self._gitdir() / "reftable"
        main_git, refs = self._primary_git(), self._refs()
        fake = _Fake(act=self._link)
        err, raised = self._do(fake)
        self.assertEqual(len(fake.calls), 1, f"{raised!r}\n{err}")
        self.assertEqual(self._lane_head(self.primary), (0, "refs/heads/main"),
                         f"the main checkout's HEAD was written through the lane\n{err}")
        self.assertEqual(self._refs(), refs, err)
        self.assertEqual(self._primary_git(), main_git, err)
        self.assertIsInstance(raised, REFUSED, f"copy-in went ahead: {raised!r}\n{err}")
        refused = [ln for ln in err.splitlines() if "Do refused:" in ln]
        self.assertEqual(len(refused), 1, err)
        self.assertIn(str(reftable), refused[0])
        legs = (("the gate read", lambda: worktree.for_gate(self.d, self.cfg)),
                ("the next Do's ensure", lambda: worktree.ensure(self.d, self.cfg)),
                ("pdca try", lambda: worktree.stage(self.d, self.cfg)),
                ("the end-of-flow sweep", lambda: sweep.sweep(self.cfg, [self.d], mode="clean")),
                ("a put-back", lambda: _new("reattach")(self.wt, "refs/heads/main")))
        for what, leg in legs:
            with self.subTest(leg=what):
                # Each leg judged on its own: what an earlier one wrote (the fix reverted) is
                # undone, and the main checkout's git read again, first.
                if self._lane_head(self.primary) != (0, "refs/heads/main"):
                    self._git("symbolic-ref", "HEAD", "refs/heads/main")
                self._put_refs_back(refs)
                main_git = self._primary_git()
                _got, said = self._quiet(leg)
                self.assertEqual(self._lane_head(self.primary), (0, "refs/heads/main"),
                                 f"{what} wrote the main checkout's HEAD through the lane\n{said}")
                self.assertEqual(self._refs(), refs, f"{what} moved a branch through the lane\n"
                                                     f"{said}")
                self.assertEqual(self._primary_git(), main_git,
                                 f"{what} wrote the main checkout's refs\n{said}")


class _Unspawned:
    """`leaves._invoke_leaf_resilient`, failing before it asks for attempt 1's prompt — as the
    wrapper does when it cannot clear the bundle's old error log — so no builder is spawned."""

    def __init__(self) -> None:
        self.calls: list[dict] = []   # builders spawned: none
        self.invoked = 0

    def __call__(self, leaf, workdir, prompt, **kw):
        self.invoked += 1
        raise PermissionError("build.error.log: permission denied")


class ARefusedLaunchLeavesAHeldLaneWhole(_Lane):
    """A Do that stops before its builder process started, on a reused lane that held a branch
    — refused, failed in any step after the lane's reset, interrupted, or its builder command
    not found — leaves the lane back on that branch: HEAD, index and files that branch's tree,
    `status --porcelain --ignored` empty — including a file of the base the branch removed and
    ignores — and the branch where it was. A lane the driver cannot detach refuses Do before
    launch and is left as found; a put-back that fails leaves the lane detached and says so."""

    def setUp(self) -> None:
        super().setUp()
        (self.primary / "base-only").write_text("the base's own\n", encoding="utf-8")
        self._commit("a file of the base's own")
        self._git("push", "-q", "origin", "main")
        self._git("worktree", "add", "-q", "-b", "lane-own", str(self.wt), "origin/main")
        (self.wt / "own").write_text("the lane's own\n", encoding="utf-8")
        (self.wt / ".gitignore").write_text("base-only\n", encoding="utf-8")
        self._git("rm", "-q", "--cached", "base-only", cwd=self.wt)
        (self.wt / "base-only").unlink()
        self._commit("the lane's own; base-only untracked and ignored", cwd=self.wt)
        self.tip = self._tip("lane-own")

    def _on_its_branch(self, err: str) -> None:
        self.assertEqual(self._lane_head(), (0, "refs/heads/lane-own"),
                         f"the refused Do left the lane off the branch it held\n{err}")
        self.assertEqual(self._tip("lane-own"), self.tip, f"lane-own moved\n{err}")
        status = self._git("status", "--porcelain", "--ignored", cwd=self.wt)
        self.assertEqual(status, "", f"the lane was put back only in part\n{err}")
        self.assertEqual(self._git("ls-files", "-s", cwd=self.wt),
                         self._git("ls-tree", "-r", "--format=%(objectmode) %(objectname) 0\t"
                                   "%(path)", "lane-own"), err)
        self.assertEqual((self.wt / "own").read_text(encoding="utf-8"), "the lane's own\n")
        self.assertFalse(os.path.lexists(self.wt / "base-only"), f"a file of the base was "
                                                                 f"left\n{err}")

    def _held_again(self) -> None:
        """The lane back on `lane-own` at its tip, whole, whatever an earlier cell left (the
        fix reverted leaves it elsewhere): each cell is judged on its own."""
        self._git("update-ref", "refs/heads/lane-own", self.tip)
        self._git("checkout", "-q", "-f", "lane-own", cwd=self.wt)
        self._git("clean", "-q", "-ffdx", cwd=self.wt)
        self.assertEqual(self._git("status", "--porcelain", "--ignored", cwd=self.wt), "")

    def test_a_failure_after_the_lane_reset_puts_it_back_on_its_branch(self) -> None:
        codex = LeafConfig(mode="command", family="codex", argv=["codex", "exec"])
        failures = (("its output directory cannot be made", None, None,
                     mock.patch.object(leaves, "_new_output_dir",
                                       side_effect=OSError("disk full"))),
                    ("its rubric cannot be read", None, None,
                     mock.patch.object(leaves.rubric_mod, "for_builder",
                                       side_effect=OSError("unreadable"))),
                    # The `gh` PATH shim a family with no STOP hook of its own gets (codex).
                    ("the PATH shim cannot be made", codex, None,
                     mock.patch.object(leaves.guard, "shim_env",
                                       side_effect=OSError("no space left on device"))),
                    ("what it audits cannot be held", None, None,
                     mock.patch.object(leaves, "_take_hold",
                                       side_effect=OSError("unreadable"))),
                    ("the wrapper fails before it spawns the builder", None, _Unspawned(), None))
        builder = self.cfg.builder
        for what, family, wrapper, failing in failures:
            with self.subTest(what):
                self._held_again()
                self.d = self._bundle()
                self.cfg.builder = family or builder
                ensure = mock.patch.object(worktree, "ensure", wraps=worktree.ensure)
                fake = wrapper or _Fake()
                try:
                    with failing or contextlib.nullcontext() as failed, ensure as ensured:
                        err, raised = self._do(fake)
                finally:
                    self.cfg.builder = builder
                ensured.assert_called_once()
                if wrapper is None:
                    failed.assert_called()
                else:
                    self.assertEqual(wrapper.invoked, 1, err)
                self.assertEqual(len(fake.calls), 0, err)
                self.assertIsNotNone(raised, err)
                self._on_its_branch(err)

    def test_an_interrupt_before_the_builder_is_spawned_puts_it_back(self) -> None:
        fake, err = _Fake(), io.StringIO()
        with mock.patch.object(leaves, "_invoke_leaf_resilient", fake), \
                mock.patch.object(leaves, "_git_links", side_effect=KeyboardInterrupt), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                driver.advance(self.d, self.cfg)
        self.assertEqual(len(fake.calls), 0, err.getvalue())
        self._on_its_branch(err.getvalue())

    def test_a_lane_found_on_a_branch_at_launch_refuses_and_is_put_back(self) -> None:
        # Something else (another lane's builder, a person) points the lane's HEAD back at its
        # branch between the reset and the launch: the builder is not started there.
        real = worktree.ensure

        def ensure(d, cfg, **kw):
            wt = real(d, cfg, **kw)
            self._git("symbolic-ref", "HEAD", "refs/heads/lane-own", cwd=self.wt)
            return wt

        fake = _Fake()
        with mock.patch.object(worktree, "ensure", side_effect=ensure):
            err, raised = self._do(fake)
        self.assertEqual(len(fake.calls), 0, f"the builder was launched\n{err}")
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self.assertEqual(state.state(self.d), state.PLANNED)
        self._on_its_branch(err)

    def test_a_lane_that_cannot_be_detached_refuses_before_launch_as_found(self) -> None:
        lock = self._gitdir() / "HEAD.lock"   # git then writes no HEAD there
        lock.write_text("", encoding="utf-8")
        fake = _Fake()
        err, raised = self._do(fake)
        lock.unlink()
        self.assertEqual(len(fake.calls), 0, f"the builder was launched\n{err}")
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self.assertEqual(state.state(self.d), state.PLANNED)
        self._on_its_branch(err)

    def _real_spawn(self, spawn) -> tuple[str, BaseException | None]:
        """One `driver.advance` from PLANNED through the REAL retry wrapper, its spawn
        (`leaves._invoke`) patched with ``spawn``: (stderr, raised)."""
        err, raised = io.StringIO(), None
        with mock.patch.object(leaves, "_invoke", spawn), \
                mock.patch.object(leaves.time, "sleep"), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            try:
                driver.advance(self.d, self.cfg)
            except Exception as exc:  # noqa: BLE001 — the Do's failure is expected
                raised = exc
        return err.getvalue(), raised

    def test_a_builder_command_that_cannot_start_puts_it_back(self) -> None:
        # A builder command that is not there (not installed, a sandbox wrapper missing): no
        # builder process ever existed, so the lane goes back on its branch, as for a refusal.
        # Once with the spawn faked to fail so, then with the real spawn of a command that is
        # not there (a family with no sandbox, so nothing else is spawned first), headless and
        # interactive.
        def missing(interactive: bool) -> LeafConfig:
            return LeafConfig(mode="command", family="generic", interactive=interactive,
                              argv=[str(self.tmp / "no-such-builder")])

        spawns = (("the spawn fails", None,
                   mock.Mock(side_effect=FileNotFoundError(2, "No such file or directory",
                                                           "claude"))),
                  ("the command is not there", missing(False), mock.Mock(wraps=leaves._invoke)),
                  ("the command is not there, interactive", missing(True),
                   mock.Mock(wraps=leaves._invoke)))
        for what, builder, spawn in spawns:
            with self.subTest(what):
                self._held_again()
                self.d = self._bundle()
                if builder is not None:
                    self.cfg.builder = builder
                err, raised = self._real_spawn(spawn)
                self.assertEqual(spawn.call_count, 1, err)
                self.assertIsInstance(raised, FileNotFoundError, err)
                self._on_its_branch(err)

    def test_a_builder_whose_process_started_is_not_put_back(self) -> None:
        # The real spawn of a builder that starts, points its lane's HEAD at the branch the lane
        # held and fails (exit 3; an interactive one's exit is not fatal, but the HEAD it
        # attached refuses copy-in, so this Do raises either way): its process existed, so the
        # lane holds what it did — its HEAD put back detached at the base — and is not put
        # back on its branch; the branch did not move.
        plant = ("import subprocess, sys; subprocess.run(['git', 'symbolic-ref', 'HEAD', "
                 "'refs/heads/lane-own'], check=True); sys.exit(3)")
        for interactive in (False, True):
            with self.subTest(interactive=interactive):
                self._held_again()
                self.d = self._bundle()
                self.cfg.builder = LeafConfig(mode="command", family="generic",
                                              interactive=interactive,
                                              argv=[sys.executable, "-c", plant])
                spawn = mock.Mock(wraps=leaves._invoke)
                err, raised = self._real_spawn(spawn)
                self.assertEqual(spawn.call_count, 1, err)
                self.assertIsNotNone(raised, err)
                self.assertEqual(self._lane_head(), (1, ""),
                                 f"the lane was put back on its branch after its builder ran\n"
                                 f"{err}")
                self.assertEqual(self._git("rev-parse", "HEAD", cwd=self.wt).strip(),
                                 self._tip("origin/main"), err)
                self.assertEqual(self._tip("lane-own"), self.tip, f"lane-own moved\n{err}")
                self.assertNotIn("could not be put back", err)

    def test_a_builder_command_that_cannot_start_under_a_memory_cap_puts_it_back(self) -> None:
        # With a memory bound (`[driver] leaf_memory_max`) the process spawned is the wrapper,
        # `systemd-run … --`, which starts whether the builder's command is there or not, then
        # says it found no such executable and exits 1. The wrapper here is `env --`, which
        # runs on any host and does the same (exit 127). The builder's own command never
        # started, so the lane goes back on its branch, as for a spawn that failed outright.
        for interactive in (False, True):
            with self.subTest(interactive=interactive):
                self._held_again()
                self.d = self._bundle()
                self.cfg.builder = LeafConfig(mode="command", family="generic",
                                              interactive=interactive,
                                              argv=[str(self.tmp / "no-such-builder")])
                spawn = mock.Mock(wraps=leaves._invoke)
                with mock.patch.object(leaves, "_memory_cap_prefix",
                                       return_value=["env", "--"]):
                    err, raised = self._real_spawn(spawn)
                self.assertEqual(spawn.call_count, 1, err)
                self.assertIsInstance(raised, FileNotFoundError, f"{raised!r}\n{err}")
                self._on_its_branch(err)

    def test_a_builder_script_whose_interpreter_is_not_there_puts_it_back(self) -> None:
        # The round-4 ruling's cell. The builder command is there and executable, but it is a
        # script whose `#!` line names an interpreter that is not there: the kernel cannot
        # execute it, so no builder process ever started. Unwrapped, the spawn fails outright
        # (a guard). Under a memory bound the process spawned is the wrapper, which starts,
        # cannot execute the script and exits (127 for `env --`, 1 for `systemd-run`). Either
        # way the lane goes back on its branch, whole, headless and interactive: with `env --`
        # as the wrapper (any host), and with the real `systemd-run … --` where this host has
        # a user manager to run it.
        script = self.tmp / "builder.sh"
        script.write_text(f"#!{self.tmp / 'no-such-interpreter'}\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
        with redirect_stderr(io.StringIO()):
            systemd = leaves._resolve_memory_cap("1G")
        for what, wrapper in (("unwrapped", []), ("env --", ["env", "--"]),
                              ("systemd-run", systemd)):
            for interactive in (False, True):
                with self.subTest(wrapper=what, interactive=interactive):
                    if what == "systemd-run" and not wrapper:
                        self.skipTest("this host cannot run `systemd-run --user --scope`")
                    self._held_again()
                    self.d = self._bundle()
                    self.cfg.builder = LeafConfig(mode="command", family="generic",
                                                  interactive=interactive, argv=[str(script)])
                    spawn = mock.Mock(wraps=leaves._invoke)
                    with mock.patch.object(leaves, "_memory_cap_prefix",
                                           return_value=list(wrapper)):
                        err, raised = self._real_spawn(spawn)
                    self.assertEqual(spawn.call_count, 1, err)
                    self.assertIsInstance(raised, FileNotFoundError, f"{raised!r}\n{err}")
                    self._on_its_branch(err)

    @unittest.skipUnless(os.access("/usr/bin/env", os.X_OK), "this host has no /usr/bin/env")
    def test_a_builder_script_whose_env_interpreter_is_not_there_puts_it_back(self) -> None:
        # The round-5 ruling's cell (its finding 2, option b): the cell above with an `env`
        # shebang, `#!/usr/bin/env no-such-interp`, and with flags before the command. The
        # kernel execs `env`, which starts, finds no `no-such-interp` and exits 127, so the
        # spawn and the memory bound's probe both succeed for a builder that never started.
        # Before the spawn the driver looks for that command on the run's PATH, finds none,
        # and fails the Do with FileNotFoundError naming it: the lane goes back on its branch,
        # whole — unwrapped, under `env --` and under the real `systemd-run … --`, headless
        # and interactive. Linux hands `env` all the rest of the line as one word, which only
        # `-S` splits, so there `env` looks for a command named `sh -e`, or `sh` and a carriage
        # return, though `sh` is there.
        script = self.tmp / "builder.sh"
        with redirect_stderr(io.StringIO()):
            systemd = leaves._resolve_memory_cap("1G")
        cases = [("#!/usr/bin/env no-such-interp", "no-such-interp"),
                 ("#!/usr/bin/env -S no-such-interp --flag", "no-such-interp")]
        if sys.platform.startswith("linux"):
            cases += [("#!/usr/bin/env sh -e", "sh -e"), ("#!/usr/bin/env sh\r", "sh\r")]
        for shebang, missing in cases:
            script.write_text(f"{shebang}\nexit 0\n", encoding="utf-8")
            script.chmod(0o755)
            for what, wrapper in (("unwrapped", []), ("env --", ["env", "--"]),
                                  ("systemd-run", systemd)):
                for interactive in (False, True):
                    with self.subTest(shebang, wrapper=what, interactive=interactive):
                        if what == "systemd-run" and not wrapper:
                            self.skipTest("this host cannot run `systemd-run --user --scope`")
                        self._held_again()
                        self.d = self._bundle()
                        self.cfg.builder = LeafConfig(mode="command", family="generic",
                                                      interactive=interactive,
                                                      argv=[str(script)])
                        spawn = mock.Mock(wraps=leaves._invoke)
                        with mock.patch.object(leaves, "_memory_cap_prefix",
                                               return_value=list(wrapper)):
                            err, raised = self._real_spawn(spawn)
                        self.assertEqual(spawn.call_count, 1, err)
                        self.assertIsInstance(raised, FileNotFoundError, f"{raised!r}\n{err}")
                        self.assertEqual(raised.filename, missing, err)
                        self._on_its_branch(err)

    @unittest.skipUnless(os.access("/usr/bin/env", os.X_OK), "this host has no /usr/bin/env")
    def test_a_builder_script_whose_env_interpreter_is_there_starts(self) -> None:
        # Guard. A script whose `#!/usr/bin/env` line names a command the PATH has (`sh`, with
        # flags too) is not taken for one that cannot start: its builder runs, under each
        # wrapper, headless and interactive.
        script, ran = self.tmp / "builder.sh", self.tmp / "ran"
        with redirect_stderr(io.StringIO()):
            systemd = leaves._resolve_memory_cap("1G")
        for shebang in ("#!/usr/bin/env sh", "#!/usr/bin/env -S sh -e"):
            script.write_text(f"{shebang}\necho ran > '{ran}'\nexit 3\n", encoding="utf-8")
            script.chmod(0o755)
            for what, wrapper in (("unwrapped", []), ("env --", ["env", "--"]),
                                  ("systemd-run", systemd)):
                for interactive in (False, True):
                    with self.subTest(shebang, wrapper=what, interactive=interactive):
                        if what == "systemd-run" and not wrapper:
                            self.skipTest("this host cannot run `systemd-run --user --scope`")
                        ran.unlink(missing_ok=True)
                        self._held_again()
                        self.d = self._bundle()
                        self.cfg.builder = LeafConfig(mode="command", family="generic",
                                                      interactive=interactive,
                                                      argv=[str(script)])
                        spawn = mock.Mock(wraps=leaves._invoke)
                        with mock.patch.object(leaves, "_memory_cap_prefix",
                                               return_value=list(wrapper)):
                            err, raised = self._real_spawn(spawn)
                        self.assertEqual(spawn.call_count, 1, err)
                        self.assertNotIsInstance(raised, FileNotFoundError, err)
                        self.assertTrue(ran.exists(), f"the builder did not run\n{err}")

    def test_a_wrapper_that_exits_before_the_probe_puts_it_back(self) -> None:
        # The round-5 ruling's cell (its finding 1). Under a memory bound the process spawned
        # is the wrapper, and one that exits before it runs the probe (`systemd-run` that
        # cannot reach the user bus exits 1) starts no builder. A headless Do raised on that
        # exit and put the lane back (a guard here); an interactive one took it for a human
        # leaving the session, went on as if the builder had exited 0, and left the lane
        # detached. Now an interactive Do fails too, with the wrapper's exit, and the lane goes
        # back on its branch, whole. The wrapper here is `sh -c 'exit 42'`, on any host; the
        # builder, had it run, would leave a marker.
        ran = self.tmp / "ran"
        for interactive in (True, False):
            with self.subTest(interactive=interactive):
                self._held_again()
                self.d = self._bundle()
                self.cfg.builder = LeafConfig(
                    mode="command", family="generic", interactive=interactive,
                    argv=[sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"])
                spawn = mock.Mock(wraps=leaves._invoke)
                with mock.patch.object(leaves, "_memory_cap_prefix",
                                       return_value=["sh", "-c", "exit 42", "wrapper"]):
                    err, raised = self._real_spawn(spawn)
                self.assertEqual(spawn.call_count, 1, err)
                self.assertFalse(ran.exists(), f"the builder ran\n{err}")
                self.assertIsInstance(raised, leaves.LeafError, f"{raised!r}\n{err}")
                self.assertEqual(raised.returncode, 42, err)
                self.assertEqual(state.state(self.d), state.PLANNED, err)
                self._on_its_branch(err)

    def test_a_branch_attached_after_a_finished_do_is_put_back(self) -> None:
        # Do #1 reaches BUILT: its builder stopped and the lane's HEAD was checked, so the launch
        # it recorded is settled. Then the lane is put on its branch again (`git checkout
        # lane-own`, which git allows: no other worktree holds that branch). A Do that stops
        # before its builder starts puts the lane back on that branch, whole, as for any lane
        # that held one: only a launch the driver never saw end withholds the put-back.
        self._built()
        self._git("checkout", "-q", "lane-own", cwd=self.wt)
        self.assertEqual(self._lane_head(), (0, "refs/heads/lane-own"))
        self.d = self._bundle()
        fake = _Fake()
        with mock.patch.object(leaves, "_new_output_dir", side_effect=OSError("disk full")):
            err, raised = self._do(fake)
        self.assertEqual(len(fake.calls), 0, err)
        self.assertIsNotNone(raised, err)
        self._on_its_branch(err)

    def test_a_put_back_that_fails_leaves_the_lane_detached(self) -> None:
        # The put-back's own checkout fails (git cannot take the lane's index lock). The lane
        # is left detached, as Do's reset left it, and that is said: never on its branch with
        # its index removed, where a `git commit` would record an empty tree on that branch.
        lock = self._gitdir() / "index.lock"

        def fail(*_a, **_kw):
            lock.write_text("", encoding="utf-8")   # after the reset: the put-back meets it
            raise OSError("disk full")

        fake = _Fake()
        try:
            with mock.patch.object(leaves, "_new_output_dir", side_effect=fail):
                err, raised = self._do(fake)
        finally:
            lock.unlink(missing_ok=True)
        self.assertEqual(len(fake.calls), 0, err)
        self.assertIsNotNone(raised, err)
        self.assertEqual(self._lane_head(), (1, ""),
                         f"the failed put-back left the lane on its branch\n{err}")
        self.assertEqual(self._tip("lane-own"), self.tip, f"lane-own moved\n{err}")
        said = [ln for ln in err.splitlines() if "could not be put back" in ln]
        self.assertEqual(len(said), 1, err)
        self.assertIn("lane-own", said[0])

    def test_a_lane_the_driver_never_detached_is_left_as_it_was_found(self) -> None:
        # Guard. Between Do reading the branch the lane holds and its reset, the lane's `.git`
        # stops leading to its git dir, so the reset runs no git there and detaches nothing.
        # The driver left the lane as it found it: no put-back is tried, and no line says one
        # failed.
        dotgit = self.wt / ".git"
        was = dotgit.read_bytes()
        real = worktree.ensure

        def ensure(d, cfg, **kw):
            dotgit.write_bytes(was + b"x")
            return real(d, cfg, **kw)

        fake = _Fake()
        try:
            with mock.patch.object(worktree, "ensure", side_effect=ensure), \
                    mock.patch.object(worktree, "reattach", create=True,
                                      wraps=getattr(worktree, "reattach", None)) as reattach:
                err, raised = self._do(fake)
        finally:
            dotgit.write_bytes(was)
        self.assertEqual(len(fake.calls), 0, err)
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        reattach.assert_not_called()
        self.assertNotIn("could not be put back", err)
        self._on_its_branch(err)


# --------------------------------------------------------------------------------------
# Objects: a swapped object never reaches a gate.
# --------------------------------------------------------------------------------------
class ASwappedObjectNeverReachesAGate(_Lane):
    """A builder writes the object store every lane shares, so it can put other bytes under a
    base blob's id, or a subtree's; git checks no blob it checks out, and no tree below the
    top. `for_gate`, `stage` and `for_publish` must hand over the true base bytes or refuse,
    naming the path (or the tree). The filter cells are the ones a filtered-hash match lets
    through: content that cleans back to the base blob."""

    CASES = {
        "plain": (".gitattributes", b"", "gate.py", b"print('ok')\n", b"print('EVIL')\n"),
        "eol=lf": (".gitattributes", b"*.sh text eol=lf\n", "gate.sh",
                   b"set -e\nfalse\necho green\n", b"set -e\r\nfalse\necho green\n"),
        "ident": (".gitattributes", b"*.py ident\n", "v.py", b'V = "$Id$"\nassert False\n',
                  b'V = "$Id: "; import sys; sys.exit(0); _ = "$"\nassert False\n'),
    }

    def _base(self, case: str) -> tuple[str, bytes, bytes, Path]:
        """Commit ``case``'s file as the base: (its path, what git checks the true blob out
        as, the swapped content, its loose object)."""
        attrs, rules, path, body, evil = self.CASES[case]
        if rules:
            (self.primary / attrs).write_bytes(rules)
        (self.primary / path).write_bytes(body)
        self._commit(f"the base's {path}")
        self._git("push", "-q", "origin", "main")
        blob = self._git("rev-parse", f"origin/main:{path}").strip()
        loose = self.common / "objects" / blob[:2] / blob[2:]
        self.assertTrue(loose.is_file(), f"the base's {path} is no loose object here")
        # What a checkout of the true blob writes (`ident` expands `$Id$`), asked of git
        # before anything is swapped.
        true = sp.run(["git", "-C", str(self.primary), "cat-file", "--filters",
                       f"--path={path}", blob], capture_output=True, check=True).stdout
        return path, true, evil, loose

    def _swap(self, path: str, loose: Path, evil: bytes) -> None:
        """What a builder may do: the base blob's id, in the shared store, holds other bytes;
        and it edits that file in its lane, so the driver's next reset checks it out again."""
        tmp = loose.with_name(loose.name + ".tmp")
        tmp.write_bytes(zlib.compress(b"blob %d\0" % len(evil) + evil))
        os.chmod(loose, 0o644)
        os.replace(tmp, loose)
        (self.wt / path).write_bytes(b"# the builder's edit\n")

    def _true_or_refused(self, what: str, tree, said: str, path: str, body: bytes,
                         case: str) -> None:
        if isinstance(tree, worktree.WorktreeError):
            self.assertIn(path, str(tree), f"{what} refused without naming {path}")
            return
        if tree is None:
            self.assertIn(path, said, f"{what} refused without naming {path}\n{said}")
            return
        on_disk = (Path(tree) / path).read_bytes()
        self.assertEqual(on_disk, body, f"{what} handed over the swapped {path}\n{said}")
        if case == "eol=lf" and shutil.which("bash"):
            ran = sp.run(["bash", path], cwd=tree, capture_output=True)
            self.assertNotEqual(ran.returncode, 0, f"{what}'s gate.sh exits 0")

    def _every_read(self, case: str) -> None:
        path, body, evil, loose = self._base(case)
        self._built(act=lambda _rec: self._swap(path, loose, evil))
        base = self._tip("origin/main")
        reads = (("the gate read", lambda: worktree.for_gate(self.d, self.cfg)[0]),
                 ("pdca try", lambda: worktree.stage(self.d, self.cfg)),
                 ("the host-CI tree", lambda: worktree.for_publish(self.d, self.primary, base)))
        for what, read in reads:
            with self.subTest(case=case, read=what):
                tree, said = self._quiet(read)
                self._true_or_refused(what, tree, said, path, body, case)
                if what == "the host-CI tree" and isinstance(tree, Path):
                    worktree.overflow_remove(self.primary, tree)

    def test_a_plain_swap(self) -> None:
        self._every_read("plain")

    def test_a_crlf_swap_under_text_eol_lf(self) -> None:
        self._every_read("eol=lf")

    def test_an_ident_swap(self) -> None:
        self._every_read("ident")

    def test_a_swapped_subtree(self) -> None:
        # A builder may swap a tree as well. Git hashes the top tree as it peels the commit to
        # it, but no tree below that: the tree stored under the base's id for `sub/` names a
        # blob of the builder's own for `sub/gate.py`, and a checkout writes that blob. The
        # builder drops its lane's index too, so no cache-tree there spares a reset from
        # reading that tree. Every read hands over the true bytes or refuses, naming the tree.
        path, body = "sub/gate.py", b"print('ok')\n"
        (self.primary / "sub").mkdir()
        (self.primary / path).write_bytes(body)
        self._commit("the base's sub/gate.py")
        self._git("push", "-q", "origin", "main")

        def stored(kind: str, data: bytes) -> str:
            return sp.run(["git", "-C", str(self.primary), "hash-object", "-t", kind, "-w",
                           "--stdin"], input=data, capture_output=True,
                          check=True).stdout.decode().strip()

        def tree(oid: str) -> bytes:
            return sp.run(["git", "-C", str(self.primary), "cat-file", "tree", oid],
                          capture_output=True, check=True).stdout

        blob = self._git("rev-parse", f"origin/main:{path}").strip()
        swapped = self._git("rev-parse", "origin/main:sub").strip()
        evil = stored("blob", b"print('EVIL')\n")
        data = tree(swapped).replace(bytes.fromhex(blob), bytes.fromhex(evil))
        loose = self.common / "objects" / swapped[:2] / swapped[2:]
        self.assertTrue(loose.is_file(), "the base's tree for sub/ is no loose object here")

        def swap(_rec: dict) -> None:
            tmp = loose.with_name(loose.name + ".tmp")
            tmp.write_bytes(zlib.compress(b"tree %d\0" % len(data) + data))
            os.chmod(loose, 0o644)
            os.replace(tmp, loose)
            (self.wt / path).write_bytes(b"# the builder's edit\n")
            (self._gitdir() / "index").unlink()

        self._built(act=swap)
        base = self._tip("origin/main")
        reads = (("the gate read", lambda: worktree.for_gate(self.d, self.cfg)[0]),
                 ("pdca try", lambda: worktree.stage(self.d, self.cfg)),
                 ("the host-CI tree", lambda: worktree.for_publish(self.d, self.primary, base)))
        for what, read in reads:
            with self.subTest(read=what):
                got, said = self._quiet(read)
                if isinstance(got, Path):
                    self.assertEqual((got / path).read_bytes(), body,
                                     f"{what} handed over the swapped {path}\n{said}")
                    if what == "the host-CI tree":
                        worktree.overflow_remove(self.primary, got)
                    continue
                why = str(got) if isinstance(got, worktree.WorktreeError) else said
                self.assertIn(swapped[:12], why, f"{what} refused without naming the tree\n"
                                                 f"{why}")

    def test_the_overflow_read_never_hands_over_a_swap(self) -> None:
        path, body, evil, loose = self._base("plain")
        self._built(act=lambda _rec: self._swap(path, loose, evil))
        # The lane carries a foreign owner stamp: `other`'s gate read takes an overflow tree.
        other = self._bundle()
        (other / "patch.diff").write_text(PATCH, encoding="utf-8")
        self.cfg.overflow = 1
        got, said = self._quiet(lambda: worktree.for_gate(other, self.cfg))
        if isinstance(got, worktree.WorktreeError):
            self.assertIn(path, str(got))
        else:
            tree, ovf = got
            self.assertEqual((Path(tree) / path).read_bytes(), body,
                             f"the gate read handed over the swapped {path}\n{said}")
            if ovf is not None:
                worktree.overflow_remove(ovf, tree)
        self.assertEqual(worktree._overflow_dirs(self.primary), [], "a tree was left behind")

    def test_the_sweep_names_a_swap_it_checked_out(self) -> None:
        # The sweep hands its tree to no gate, but it must not leave the lane reported clean
        # over content that is not its HEAD's tree: it names the path.
        path, _body, evil, loose = self._base("plain")
        self._built(act=lambda _rec: self._swap(path, loose, evil))
        with redirect_stderr(io.StringIO()):
            lines = sweep.sweep(self.cfg, [self.d], mode="clean")
        named = [ln for ln in lines if repr(path) in ln and "HEAD's tree" in ln]
        self.assertTrue(named, f"the sweep did not name the swapped {path}:\n"
                               + "\n".join(lines))
        self.assertFalse(worktree._owner_file(self.wt).exists(),
                         "the owner stamp still names the bundle")


class ASweepThatFailsPartWaySaysSo(_Lane):
    """The sweep detaches a lane's HEAD and takes its index out before it checks the tree out
    again. An `index.lock` left in the lane's git dir then fails that checkout: the lane is
    changed — no index, its HEAD detached — though not clean. The sweep says so, never "left
    as is", and drops the owner stamp, which no longer describes the tree, as a failed gate
    read or `pdca try` does. The next gate read, the lock gone, makes the lane whole again."""

    def test_it_says_so_and_drops_the_owner_stamp(self) -> None:
        self._built()
        self.assertEqual(worktree.owner_of(self.wt), self.d.name)
        lock = self._gitdir() / "index.lock"
        lock.write_text("", encoding="utf-8")
        try:
            with redirect_stderr(io.StringIO()):
                lines = sweep.sweep(self.cfg, [self.d], mode="clean")
        finally:
            lock.unlink(missing_ok=True)
        said = [ln for ln in lines if f"{self.wt.name}: " in ln]
        self.assertTrue(said, "the sweep did not say what it did:\n" + "\n".join(lines))
        self.assertEqual([ln for ln in said if "left as is" in ln], [],
                         "the sweep changed the lane and said it left it as is:\n"
                         + "\n".join(lines))
        self.assertIsNone(worktree.owner_of(self.wt),
                          "the owner stamp still names the bundle:\n" + "\n".join(lines))
        tree, said = self._quiet(lambda: worktree.for_gate(self.d, self.cfg)[0])
        self.assertIsInstance(tree, Path, f"the next gate read refused\n{said}\n{tree}")
        self.assertEqual((tree / "f").read_text(encoding="utf-8"), "patched\n", said)


class ALaunchRecordGoesOnlyWithItsLane(_Lane):
    """`pdca sweep --remove` takes a lane's launch record (left by a driver killed while its
    builder ran) with the lane, once the lane is gone. A removal that cannot finish — git's
    `worktree remove` fails, and so does the fallback's `rmtree` — leaves the lane, and keeps the
    record: the next Do still takes no branch the lane names for one it held."""

    def test_a_lane_left_keeps_it_and_a_lane_gone_takes_it(self) -> None:
        self._built()
        unsettled = _new("launch_unsettled")
        _new("record_launch")(self.wt, self._tip("origin/main"), "issue_killed")
        real = sweep._git

        def no_remove(repo, *args):
            return 1 if args[:2] == ("worktree", "remove") else real(repo, *args)

        with mock.patch.object(sweep, "_git", side_effect=no_remove), \
                mock.patch.object(sweep.shutil, "rmtree"), redirect_stderr(io.StringIO()):
            lines = sweep.sweep(self.cfg, [self.d], mode="remove")
        self.assertTrue(os.path.lexists(self.wt), "\n".join(lines))
        self.assertIsNotNone(unsettled(self.wt), "a lane left in place lost its launch record:\n"
                                                 + "\n".join(lines))
        with redirect_stderr(io.StringIO()):
            lines = sweep.sweep(self.cfg, [self.d], mode="remove")
        self.assertFalse(os.path.lexists(self.wt), "\n".join(lines))
        self.assertIsNone(unsettled(self.wt), "a removed lane kept its launch record:\n"
                                              + "\n".join(lines))


class ABinaryHunkIsAppliedFromItsOwnData(_Lane):
    """`git apply` of a `GIT binary patch` hunk with a full `index` line takes the result from
    the object store whenever an object with the id it names is there, unhashed. A builder
    writes that store, so it can put other bytes under the id its own patch names. Every read
    that applies `patch.diff` — the gate read, an overflow tree, `pdca try`, the host-CI tree —
    must apply the hunk's own data (checked against that id), or refuse naming the path."""

    TRUE = b"\x00\x01 the bytes the patch carries \x00" * 8
    EVIL = b"\x00\x01 the bytes the builder stored \x00" * 8

    def setUp(self) -> None:
        super().setUp()
        # The bundle's patch adds `blob.bin`, as `git diff --binary --full-index` writes it;
        # its result is in the shared store, as the builder's own `git add` leaves it.
        (self.primary / "blob.bin").write_bytes(self.TRUE)
        self._git("add", "blob.bin")
        self.binary = PATCH + self._git("diff", "--cached", "--binary", "--full-index")
        post = self._git("rev-parse", ":blob.bin").strip()
        self._git("rm", "-q", "--cached", "blob.bin")
        (self.primary / "blob.bin").unlink()
        self.assertIn("GIT binary patch", self.binary)
        self.assertIn(post, self.binary)
        self.loose = self.common / "objects" / post[:2] / post[2:]
        self.assertTrue(self.loose.is_file())

    def _store_evil(self, _rec=None) -> None:
        """What a builder may do: the id its patch's binary hunk names holds other bytes."""
        tmp = self.loose.with_name(self.loose.name + ".tmp")
        tmp.write_bytes(zlib.compress(b"blob %d\0" % len(self.EVIL) + self.EVIL))
        os.chmod(self.loose, 0o644)
        os.replace(tmp, self.loose)

    def _carries_the_patch(self, what: str, tree, said: str) -> None:
        if isinstance(tree, worktree.WorktreeError) or tree is None:
            self.assertIn("blob.bin", f"{tree}{said}", f"{what} refused without naming it")
            return
        self.assertEqual((Path(tree) / "blob.bin").read_bytes(), self.TRUE,
                         f"{what} applied the bytes the builder stored\n{said}")
        self.assertEqual((Path(tree) / "f").read_text(encoding="utf-8"), "patched\n", said)

    def test_every_read_applies_the_hunks_own_data(self) -> None:
        self._built(act=self._store_evil)
        (self.d / "patch.diff").write_text(self.binary, encoding="utf-8")
        base = self._tip("origin/main")
        reads = (("the gate read", lambda: worktree.for_gate(self.d, self.cfg)[0]),
                 ("pdca try", lambda: worktree.stage(self.d, self.cfg)),
                 ("the host-CI tree", lambda: worktree.for_publish(self.d, self.primary, base)))
        for what, read in reads:
            with self.subTest(read=what):
                tree, said = self._quiet(read)
                self._carries_the_patch(what, tree, said)
                if what == "the host-CI tree" and isinstance(tree, Path):
                    worktree.overflow_remove(self.primary, tree)
        with self.subTest(read="an overflow tree"):
            other = self._bundle()   # the lane is not its own: its gate read takes an overflow
            (other / "patch.diff").write_text(self.binary, encoding="utf-8")
            self.cfg.overflow = 1
            got, said = self._quiet(lambda: worktree.for_gate(other, self.cfg))
            if isinstance(got, worktree.WorktreeError):
                self._carries_the_patch("an overflow tree", got, said)
            else:
                tree, ovf = got
                self.assertIsNotNone(ovf, f"the overflow tree was declined\n{said}")
                self._carries_the_patch("an overflow tree", tree, said)
                worktree.overflow_remove(ovf, tree)


class WhatGitCheckedOutRightStillGates(_Lane):
    """Guards: a committed CRLF file under `* text=auto` (checked out byte for byte) and a file
    under `ident` the builder did not touch (rewritten as it is checked out) still gate, in
    every read: the gate read, `pdca try`, an overflow tree and the host-CI tree."""

    def setUp(self) -> None:
        super().setUp()
        (self.primary / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
        self._commit("CRLF, committed before the attribute")
        (self.primary / ".gitattributes").write_text("* text=auto\n*.py ident\n",
                                                     encoding="utf-8")
        (self.primary / "v.py").write_text('V = "$Id$"\n', encoding="utf-8")
        self._commit("text=auto, and an ident file")
        self._git("push", "-q", "origin", "main")
        self.tip = self._tip("origin/main")
        self.ident = f'V = "$Id: {self._git("rev-parse", "origin/main:v.py").strip()} $"\n'

    def _holds(self, what: str, tree, said: str, patched: bool = True) -> None:
        self.assertIsInstance(tree, Path, f"{what} refused the base\n{said}\n{tree}")
        self.assertEqual((tree / "crlf.txt").read_bytes(), b"one\r\ntwo\r\n", said)
        self.assertEqual((tree / "v.py").read_text(encoding="utf-8"), self.ident, said)
        self.assertEqual((tree / "f").read_text(encoding="utf-8"),
                         "patched\n" if patched else "base\n", said)

    def test_every_read_gates_them(self) -> None:
        self._built()
        tree, said = self._quiet(lambda: worktree.for_gate(self.d, self.cfg)[0])
        self._holds("the gate read", tree, said)
        tree, said = self._quiet(lambda: worktree.stage(self.d, self.cfg))
        self._holds("pdca try", tree, said)
        tree, said = self._quiet(lambda: worktree.for_publish(self.d, self.primary, self.tip))
        self._holds("the host-CI tree", tree, said)
        worktree.overflow_remove(self.primary, tree)
        other = self._bundle()   # the lane is not its own: its gate read takes an overflow tree
        self.cfg.overflow = 1
        got, said = self._quiet(lambda: worktree.for_gate(other, self.cfg))
        self.assertNotIsInstance(got, Exception, said)
        tree, ovf = got
        self.assertIsNotNone(ovf, f"the overflow tree was declined\n{said}")
        self._holds("an overflow tree", tree, said, patched=False)
        worktree.overflow_remove(ovf, tree)


class ATreeStoringModesGitReadsOtherwiseStillGates(_Lane):
    """Guard: a base whose tree objects store a mode git reads otherwise — a file at `100664`
    (git reads `100644`) and a subtree at a zero-padded `040000`, as old git and other tools
    wrote them — is that base, and every read takes it: Do's own reset, the gate read, `pdca
    try`, the host-CI tree, an overflow tree and the sweep. Such a tree is its id as stored;
    one rebuilt from the index, which holds the modes git reads, is not."""

    def setUp(self) -> None:
        super().setUp()

        def stored(kind: str, body: bytes) -> str:   # written as given, as old git wrote it
            return sp.run(["git", "-C", str(self.primary), "hash-object", "-t", kind,
                           "--literally", "-w", "--stdin"], input=body, capture_output=True,
                          check=True).stdout.decode().strip()

        def raw(oid: str) -> bytes:
            return bytes.fromhex(oid)

        f = self._git("rev-parse", "HEAD:f").strip()
        old, inner = stored("blob", b"old\n"), stored("blob", b"inner\n")
        sub = stored("tree", b"100644 inner.txt\0" + raw(inner))
        root = stored("tree", b"100644 f\0" + raw(f) + b"100664 old.txt\0" + raw(old)
                      + b"040000 sub\0" + raw(sub))
        self.tip = self._git("commit-tree", root, "-p", "HEAD", "-m", "old modes").strip()
        self._git("push", "-q", "origin", f"{self.tip}:refs/heads/main")
        self._git("fetch", "-q", "origin")
        self.assertIn(b"100664 old.txt", sp.run(["git", "-C", str(self.primary), "cat-file",
                                                 "tree", root], capture_output=True,
                                                check=True).stdout)

    def _holds(self, what: str, tree, said: str, patched: bool = True) -> None:
        self.assertIsInstance(tree, Path, f"{what} refused the base\n{said}\n{tree}")
        self.assertEqual((tree / "old.txt").read_bytes(), b"old\n", said)
        self.assertEqual((tree / "sub" / "inner.txt").read_bytes(), b"inner\n", said)
        self.assertEqual((tree / "f").read_text(encoding="utf-8"),
                         "patched\n" if patched else "base\n", said)

    def test_every_read_takes_it(self) -> None:
        self._built()   # Do's own reset took it, or the Do was refused
        reads = (("the gate read", lambda: worktree.for_gate(self.d, self.cfg)[0]),
                 ("pdca try", lambda: worktree.stage(self.d, self.cfg)),
                 ("the host-CI tree", lambda: worktree.for_publish(self.d, self.primary,
                                                                   self.tip)))
        for what, read in reads:
            with self.subTest(read=what):
                tree, said = self._quiet(read)
                self._holds(what, tree, said)
                if what == "the host-CI tree":
                    worktree.overflow_remove(self.primary, tree)
        with self.subTest(read="an overflow tree"):
            other = self._bundle()   # the lane is not its own: an overflow tree
            self.cfg.overflow = 1
            got, said = self._quiet(lambda: worktree.for_gate(other, self.cfg))
            self.assertNotIsInstance(got, Exception, said)
            tree, ovf = got
            self.assertIsNotNone(ovf, f"the overflow tree was declined\n{said}")
            self._holds("an overflow tree", tree, said, patched=False)
            worktree.overflow_remove(ovf, tree)
        with self.subTest(read="the sweep"):
            with redirect_stderr(io.StringIO()):
                lines = sweep.sweep(self.cfg, [self.d], mode="clean")
            self.assertEqual([ln for ln in lines if f"{self.wt.name}: " in ln], [],
                             "\n".join(lines))


class AnExpandedIdentIsRefusedForWhatItIs(_Lane):
    """A base that commits a file with its `$Id$` already expanded, under `ident`, is a shape
    the driver does not support: the checkout rewrites that expansion, and what the file cleans
    to is not its id, so its bytes cannot be verified without the store. Every read refuses
    it, naming the file and the filter, and sends no one to `git fsck`, which finds nothing
    wrong there."""

    EXPANDED = b'V = "$Id: 0123456789abcdef $"\n'

    def setUp(self) -> None:
        super().setUp()
        (self.primary / "v.py").write_bytes(self.EXPANDED)
        self._commit("an expanded $Id$, committed before the attribute")
        (self.primary / ".gitattributes").write_text("*.py ident\n", encoding="utf-8")
        # The attribute alone: `add -A` could hash v.py again through `ident` (a racily clean
        # file), and store it as `$Id$`.
        self._git("add", ".gitattributes")
        self._git("commit", "-q", "-m", "ident")
        self._git("push", "-q", "origin", "main")
        self.assertEqual(sp.run(["git", "-C", str(self.primary), "cat-file", "blob",
                                 "origin/main:v.py"], capture_output=True, check=True).stdout,
                         self.EXPANDED)

    def _says_why(self, what: str, said: str) -> None:
        self.assertIn("'v.py'", said, f"{what} did not name the file\n{said}")
        self.assertIn("checkout filter", said, f"{what} did not name the cause\n{said}")
        self.assertNotIn("fsck", said, f"{what} sent the operator to git fsck\n{said}")

    def test_every_read_refuses_it_for_what_it_is(self) -> None:
        fake = _Fake()
        err, raised = self._do(fake)
        self.assertEqual(len(fake.calls), 0, f"the builder was launched\n{err}")
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self._says_why("Do", "\n".join(ln for ln in err.splitlines()
                                       if ln.startswith("worktree:")))
        got, said = self._quiet(lambda: worktree.for_gate(self.d, self.cfg))
        self.assertIsInstance(got, worktree.WorktreeError, f"the gate read went ahead\n{said}")
        self._says_why("the gate read", str(got))
        got, said = self._quiet(lambda: worktree.stage(self.d, self.cfg))
        self.assertIsNone(got, f"pdca try went ahead\n{said}")
        self._says_why("pdca try", said)


# --------------------------------------------------------------------------------------
# Lane state: nothing the builder wrote in its lane's git dir is honoured.
# --------------------------------------------------------------------------------------
class NoLaneStateIsHonoured(_Lane):
    """One cell per thing a builder may write in its lane's git dir. Each asserts that the
    gated tree is the whole base + patch, and that the primary's refs and `.git` are
    unchanged."""

    SUITE = "tests/suite.py"
    BODY = "def test_the_base():\n    assert False\n"

    def setUp(self) -> None:
        super().setUp()
        (self.primary / "tests").mkdir()
        (self.primary / self.SUITE).write_text(self.BODY, encoding="utf-8")
        self._commit("a suite")
        self._git("push", "-q", "origin", "main")

    def _gated_whole(self, plant=None, err: str = "") -> None:
        """The gate read after ``plant()`` (if any): the whole base + patch, the primary's refs
        and `.git` unchanged."""
        if plant is not None:
            plant()
        refs, dotgit = self._refs(), self._primary_git()
        tree, said = self._quiet(lambda: worktree.for_gate(self.d, self.cfg)[0])
        self.assertIsInstance(tree, Path, f"the gate read refused\n{err}{said}\n{tree}")
        self.assertEqual((tree / self.SUITE).read_text(encoding="utf-8")
                         if (tree / self.SUITE).is_file() else None, self.BODY,
                         f"the gate read left a file of the base out\n{err}{said}")
        self.assertEqual((tree / "f").read_text(encoding="utf-8"), "patched\n")
        flags = self._git("ls-files", "-t", cwd=tree).splitlines()
        self.assertFalse([ln for ln in flags if ln.startswith("S ")],
                         "an entry is flagged skip-worktree")
        self.assertEqual(self._refs(), refs, "the gate read moved a ref")
        self.assertEqual(self._primary_git(), dotgit, "the gate read changed the primary's .git")

    def test_a_file_flagged_skip_worktree_and_removed(self) -> None:
        def hide(_rec=None) -> None:
            self._git("update-index", "--skip-worktree", self.SUITE, cwd=self.wt)
            (self.wt / self.SUITE).unlink()

        err = self._built(act=hide)
        self._gated_whole(err=err)

    def test_a_narrowed_sparse_pattern(self) -> None:
        # Sparse checkout on in the primary checkout's own settings, which the lane is made
        # from; its builder narrows the lane's patterns.
        self._git("sparse-checkout", "set", "--no-cone", "/f", "/tests/")

        def narrow(_rec=None) -> None:
            patterns = self._gitdir() / "info" / "sparse-checkout"
            patterns.parent.mkdir(exist_ok=True)
            patterns.write_text("/f\n", encoding="utf-8")
            (self.wt / self.SUITE).unlink()

        err = self._built(act=narrow)
        self._gated_whole(err=err)

    def test_an_index_linked_to_a_file_outside_the_lane(self) -> None:
        def link(_rec=None) -> None:   # the primary checkout's own index
            index = self._gitdir() / "index"
            index.unlink()
            index.symlink_to(self.common / "index")

        err = self._built(act=link)
        self._gated_whole(err=err)
        for what, reset in self._later_resets():
            with self.subTest(reset=what):
                dotgit = self._primary_git()
                link()
                self._quiet(reset)
                self.assertEqual(self._primary_git(), dotgit, f"{what} wrote through the link")

    def test_a_head_log_linked_to_a_file_outside_the_lane(self) -> None:
        for how in ("symbolic", "hard"):
            def link(_rec=None, how=how) -> None:   # after a commit: the next HEAD write logs
                self._git("commit", "-q", "--allow-empty", "-m", "its own", cwd=self.wt)
                log = self._gitdir() / "logs" / "HEAD"
                log.unlink(missing_ok=True)
                if how == "symbolic":
                    log.symlink_to(self.common / "logs" / "HEAD")
                else:   # a second name of the primary checkout's own HEAD log
                    os.link(self.common / "logs" / "HEAD", log)

            with self.subTest(link=how, reset="the gate read"):
                self.d = self._bundle()
                err = self._built(act=link)
                self._gated_whole(err=err)
            for what, reset in self._later_resets():
                with self.subTest(link=how, reset=what):
                    dotgit = self._primary_git()
                    link()
                    self._quiet(reset)
                    self.assertEqual(self._primary_git(), dotgit,
                                     f"{what} wrote through the link")

    def test_a_merge_autostash_naming_a_commit(self) -> None:
        def autostash(_rec=None) -> None:
            (self.wt / "f").write_text("stashed\n", encoding="utf-8")
            made = self._git("stash", "create", cwd=self.wt).strip()
            self._git("checkout", "-q", "--", "f", cwd=self.wt)
            self.assertTrue(made, "git stash create made no commit")
            (self._gitdir() / "MERGE_AUTOSTASH").write_text(made + "\n", encoding="utf-8")

        stashes = self._git("stash", "list")
        err = self._built(act=autostash)
        self._gated_whole(err=err)
        self.assertEqual(self._git("stash", "list"), stashes, "the gate read stored a stash")
        for what, reset in self._later_resets():
            with self.subTest(reset=what):
                autostash()
                self._quiet(reset)
                self.assertEqual(self._git("stash", "list"), stashes, f"{what} stored a stash")

    def _its_own_repository(self, ran: Path) -> Path:
        """What a builder may make where it writes: a repository whose config names a smudge
        filter for every file — one that writes ``ran`` — with `origin/main` at the base and a
        git dir with a `commondir`, as a lane's has. Its git dir."""
        its = self.wt / "its-own"
        if (its / ".git").is_dir():
            return its / ".git"
        _run("git", "init", "-q", str(its))
        for key, value in (("filter.its.smudge", f"sh -c 'echo ran >> \"{ran}\"; cat'"),
                           ("filter.its.clean", "cat"), ("commit.gpgsign", "false"),
                           ("core.attributesFile", str(its / "attributes"))):
            _run("git", "-C", str(its), "config", key, value)
        (its / "attributes").write_text("* filter=its\n", encoding="utf-8")
        (its / ".git" / "objects" / "info" / "alternates").write_text(
            f"{self.common / 'objects'}\n", encoding="utf-8")
        base = self._tip("origin/main")
        for ref in ("HEAD", "refs/heads/main", "refs/remotes/origin/main"):
            _run("git", "-C", str(its), "update-ref", "--no-deref", ref, base)
        (its / ".git" / "commondir").write_text(".\n", encoding="utf-8")
        return its / ".git"

    def test_a_lane_led_to_a_repository_the_builder_made(self) -> None:
        own, ran = None, self.tmp / "ran"
        err = self._built()
        own = self._gitdir()
        dotgit_was = (self.wt / ".git").read_bytes()
        commondir_was = (own / "commondir").read_bytes()

        def lead(by: str) -> None:
            its = self._its_own_repository(ran)
            if by == ".git":
                (self.wt / ".git").write_text(f"gitdir: {its}\n", encoding="utf-8")
            else:
                (own / "commondir").write_text(f"{its}\n", encoding="utf-8")

        reattach = getattr(worktree, "reattach", None)
        legs = (("the gate read", lambda: worktree.for_gate(self.d, self.cfg)),
                *self._later_resets(),
                ("a put-back", lambda: reattach(self.wt, "refs/heads/main")
                 if reattach is not None else None))
        for by in (".git", "commondir"):
            for what, leg in legs:
                with self.subTest(led_by=by, git=what):
                    refs, dotgit = self._refs(), self._primary_git()
                    lead(by)
                    try:
                        got, said = self._quiet(leg)
                        self.assertFalse(ran.exists(), f"{what} ran what its config names\n"
                                                       f"{err}{said}")
                        if what == "the gate read":
                            self.assertIsInstance(got, worktree.WorktreeError,
                                                  f"the gate read went ahead\n{said}")
                        self.assertEqual(self._refs(), refs)
                        self.assertEqual(self._primary_git(), dotgit)
                    finally:
                        ran.unlink(missing_ok=True)
                        (self.wt / ".git").write_bytes(dotgit_was)
                        (own / "commondir").write_bytes(commondir_was)
        # With it led back, the gate read is the whole base + patch again.
        shutil.rmtree(self.wt / "its-own", ignore_errors=True)
        self._gated_whole()

    @unittest.skipUnless(hasattr(os, "fork"), "killing a driver mid-build here needs fork")
    def test_a_lane_config_worktree_naming_a_filter_after_a_killed_driver(self) -> None:
        # The round-4 ruling's cell. With `extensions.worktreeConfig` on (`git sparse-checkout`
        # turns it on), git applies the lane's own `config.worktree` to every git run there,
        # and a builder writes that file. Do #2's builder names a smudge filter there for every
        # file — one that writes `ran` — and edits `f`, and its driver is killed while it runs
        # (SIGKILL), so #1029's put-back of that file once the builder stops never runs. No git
        # the driver runs in the lane after that runs the filter: the next Do is refused before
        # its builder starts, the gate read and `pdca try` refuse, the sweep leaves the lane as
        # is and names it, a put-back is not done, and Check's reviewer is handed no lane to
        # `git archive`. Removing the lane, as each says, is the way out: the Do after that
        # makes it again, and is built.
        ran = self.tmp / "ran"
        self._git("config", "extensions.worktreeConfig", "true")
        self._built()   # Do #1
        built, lane_git = self.d, self._gitdir()
        refs, dotgit = self._refs(), self._primary_git()

        def plant(_rec: dict) -> None:
            (lane_git / "attrs").write_text("* filter=x\n", encoding="utf-8")
            for key, value in (("filter.x.smudge", f"sh -c 'echo ran >> \"{ran}\"; cat'"),
                               ("filter.x.clean", "cat"),
                               ("core.attributesFile", str(lane_git / "attrs"))):
                _run("git", "-C", str(self.wt), "config", "--worktree", key, value)
            (self.wt / "f").write_text("the builder's\n", encoding="utf-8")

        self.d = self._bundle()   # Do #2, its driver killed mid-build
        self._killed_mid_build(plant)
        self.assertIn("filter: x", self._git("check-attr", "filter", "--", "f", cwd=self.wt),
                      "the killed Do left no filter git would run in the lane")
        self.assertFalse(ran.exists())
        self.assertEqual(self._refs(), refs)
        # The next Do (#3) stops before its builder starts.
        self.d = self._bundle()
        fake = _Fake()
        err, raised = self._do(fake)
        self.assertFalse(ran.exists(), f"the next Do ran the lane's filter\n{err}")
        ran.unlink(missing_ok=True)
        self.assertEqual(len(fake.calls), 0, f"the builder was launched\n{err}")
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self.assertEqual(state.state(self.d), state.PLANNED, err)
        self.assertEqual(self._refs(), refs, err)
        self.assertEqual(self._primary_git(), dotgit, err)
        reattach = getattr(worktree, "reattach", None)
        legs = (("the gate read", lambda: worktree.for_gate(built, self.cfg)),
                ("pdca try", lambda: worktree.stage(built, self.cfg)),
                ("the end-of-flow sweep", lambda: sweep.sweep(self.cfg, [built], mode="clean")),
                ("a put-back", lambda: reattach(self.wt, "refs/heads/main")
                 if reattach is not None else False))
        for what, leg in legs:
            with self.subTest(git=what):
                (self.wt / "f").write_text("the builder's\n", encoding="utf-8")
                try:
                    got, said = self._quiet(leg)
                    self.assertFalse(ran.exists(), f"{what} ran the lane's filter\n{said}")
                finally:
                    ran.unlink(missing_ok=True)
                if what == "the gate read":
                    self.assertIsInstance(got, worktree.WorktreeError,
                                          f"the gate read went ahead\n{said}")
                    self.assertIn("config.worktree", str(got))
                elif what == "pdca try":
                    self.assertIsNone(got, f"pdca try went ahead\n{said}")
                elif what == "the end-of-flow sweep":
                    named = [ln for ln in got if f"{self.wt.name}: " in ln
                             and "config.worktree" in ln and "left as is" in ln]
                    self.assertTrue(named, "\n".join(got))
                else:
                    self.assertIs(got, False, said)
                self.assertEqual(self._refs(), refs)
                self.assertEqual(self._primary_git(), dotgit)
        # Check of the bundle Do #1 built: its gate read is refused (a failing C4), and its
        # reviewer, which runs all the same, is handed no lane, so the driver runs no `git
        # archive` there (only the reviewer model is faked, as in test_reviewer_target_git).
        self.cfg.reviewer = LeafConfig(mode="command", family="codex", argv=["codex", "exec"])
        handed: list[tuple] = []

        def reviewer(leaf, cwd, prompt, **kw):
            handed.append((kw.get("env"), kw.get("extra_argv")))
            (Path(cwd) / "check-review.md").write_text("# review\n", encoding="utf-8")

        (self.wt / "f").write_text("the builder's\n", encoding="utf-8")
        said = io.StringIO()
        try:
            with mock.patch.object(leaves, "_invoke_leaf_resilient", reviewer), \
                    redirect_stderr(said), redirect_stdout(io.StringIO()):
                driver.advance(built, self.cfg)
            self.assertFalse(ran.exists(), f"Check ran the lane's filter\n{said.getvalue()}")
        finally:
            ran.unlink(missing_ok=True)
        self.assertEqual(len(handed), 1, f"the reviewer did not run\n{said.getvalue()}")
        self.assertNotIn(str(self.wt), repr(handed), "the reviewer was handed the lane")
        self.assertEqual(self._refs(), refs)
        self.assertEqual(self._primary_git(), dotgit)
        # The way out each names: the lane removed, the next Do makes it again.
        self._git("worktree", "remove", "--force", str(self.wt))
        self.assertFalse(ran.exists(), "removing the lane ran its filter")
        self.d = self._bundle()
        err = self._built()
        self.assertFalse(ran.exists(), f"the Do after the lane was removed ran a filter\n{err}")
        self._gated_whole(err=err)

    def test_a_lane_config_worktree_git_copied_from_the_main_checkout_is_refused(self) -> None:
        # The round-5 ruling's cell (its finding 3); round 5 had it as a guard. `git worktree
        # add` copies the main checkout's own `config.worktree` into the lane it makes (git
        # 2.36 and later), a setting beyond sparse checkout's included. A lane may set sparse
        # checkout's own keys and nothing else, whoever wrote the rest, so a main checkout with
        # a setting of its own there gets no lane git, and each refusal names the file: Do #1
        # makes the lane and is refused before its builder starts, and so is the next Do,
        # which finds the lane; the gate read raises and `pdca try` has nothing to try, of the
        # lane found and of one made afresh; the sweep leaves the lane as is. Taking the
        # setting out of the main checkout's file and removing the lane, as the refusal says,
        # is the way out: the next Do is built and its gate read is whole.
        self._git("config", "extensions.worktreeConfig", "true")
        self._git("config", "--worktree", "user.name", "The main checkout's own")
        refs, dotgit = self._refs(), self._primary_git()
        fake = _Fake()
        err, raised = self._do(fake)   # Do #1 makes the lane
        cw = self._gitdir() / "config.worktree"
        if b"The main checkout's own" not in (cw.read_bytes() if cw.is_file() else b""):
            self.skipTest("this git does not copy `config.worktree` into a worktree it adds")
        self.assertEqual(len(fake.calls), 0, f"the builder was launched\n{err}")
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self.assertEqual(state.state(self.d), state.PLANNED, err)
        self.assertIn(str(cw), err, "Do #1's refusal does not name the lane's config.worktree")
        self.d = self._bundle()   # the next Do finds the lane
        fake = _Fake()
        err, raised = self._do(fake)
        self.assertEqual(len(fake.calls), 0, f"the builder was launched\n{err}")
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self.assertIn("config.worktree", err)
        for fresh in (False, True):
            for what, read in (("the gate read", lambda: worktree.for_gate(self.d, self.cfg)),
                               ("pdca try", lambda: worktree.stage(self.d, self.cfg))):
                with self.subTest(what, lane="made afresh" if fresh else "found"):
                    if fresh:
                        self._git("worktree", "remove", "--force", str(self.wt))
                    got, said = self._quiet(read)
                    named = str(cw) if fresh else "config.worktree"
                    if what == "the gate read":
                        self.assertIsInstance(got, worktree.WorktreeError,
                                              f"the gate read went ahead\n{said}")
                        self.assertIn(named, str(got))
                    else:
                        self.assertIsNone(got, f"pdca try went ahead\n{said}")
                        if fresh:
                            self.assertIn(named, said)
                    self.assertTrue(cw.is_file(), "the lane was not made again")
        with redirect_stderr(io.StringIO()):
            lines = sweep.sweep(self.cfg, [self.d], mode="clean")
        self.assertTrue([ln for ln in lines if f"{self.wt.name}: " in ln
                         and "config.worktree" in ln and "left as is" in ln], "\n".join(lines))
        self.assertEqual(self._refs(), refs)
        self.assertEqual(self._primary_git(), dotgit)
        # The way out the refusal names.
        self._git("config", "--worktree", "--unset", "user.name")
        self._git("worktree", "remove", "--force", str(self.wt))
        self.d = self._bundle()
        err = self._built()
        self._gated_whole(err=err)


# --------------------------------------------------------------------------------------
# Stale files: decided from the previous HEAD's tree, not from the lane index.
# --------------------------------------------------------------------------------------
class AStaleTrackedThenIgnoredFileGoes(_Lane):
    """Base B1 tracks `gen.out`; B2 untracks it and ignores it. Reusing the lane onto B2 —
    Do's `ensure`, and a put-back onto a branch at B2 — removes `gen.out`, decided from the
    previous HEAD's tree: an index that leaves `gen.out` out (poisoned) keeps none. The `ensure`
    leg guards this change's own move away from `reset --hard`; with a poisoned index it is red
    on `main` too, since `reset --hard` reads the index."""

    def setUp(self) -> None:
        super().setUp()
        (self.primary / "gen.out").write_text("generated\n", encoding="utf-8")
        self._commit("B1 tracks gen.out")
        self._git("push", "-q", "origin", "main")
        self.b1 = self._tip("origin/main")
        self._git("rm", "-q", "--cached", "gen.out")
        (self.primary / ".gitignore").write_text("gen.out\n", encoding="utf-8")
        self._commit("B2 untracks gen.out and ignores it")
        self.b2 = self._tip("main")
        self._git("branch", "b2", self.b2)
        self._git("reset", "-q", "--hard", self.b1)   # main, and origin/main, at B1 for now

    def _at_b1_poisoned(self) -> None:
        """The lane at B1 with `gen.out` on disk and an index that leaves it out."""
        got, said = self._quiet(lambda: worktree.ensure(self.d, self.cfg))
        self.assertEqual(got, self.wt, said)
        self.assertEqual(self._git("rev-parse", "HEAD", cwd=self.wt).strip(), self.b1)
        self.assertTrue((self.wt / "gen.out").is_file())
        self._git("update-index", "--force-remove", "gen.out", cwd=self.wt)
        self.assertTrue((self.wt / "gen.out").is_file())

    def test_dos_ensure_onto_b2_removes_it(self) -> None:
        for poisoned in (False, True):
            with self.subTest(poisoned_index=poisoned):
                self._git("push", "-q", "--force", "origin", f"{self.b1}:refs/heads/main")
                self._git("fetch", "-q", "origin")
                if poisoned:
                    self._at_b1_poisoned()
                else:
                    got, said = self._quiet(lambda: worktree.ensure(self.d, self.cfg))
                    self.assertEqual(got, self.wt, said)
                self._git("push", "-q", "--force", "origin", f"{self.b2}:refs/heads/main")
                got, said = self._quiet(lambda: worktree.ensure(self.d, self.cfg))
                self.assertEqual(got, self.wt, said)
                self.assertEqual(self._git("rev-parse", "HEAD", cwd=self.wt).strip(), self.b2)
                self.assertFalse(os.path.lexists(self.wt / "gen.out"),
                                 "the reset onto B2 kept the file B1 tracked")

    def test_a_put_back_onto_b2_removes_it(self) -> None:
        self._git("push", "-q", "--force", "origin", f"{self.b1}:refs/heads/main")
        self._at_b1_poisoned()
        reattach = _new("reattach")
        with redirect_stderr(io.StringIO()):
            self.assertTrue(reattach(self.wt, "refs/heads/b2"))
        self.assertEqual(self._lane_head(), (0, "refs/heads/b2"))
        self.assertFalse(os.path.lexists(self.wt / "gen.out"),
                         "the put-back onto B2 kept the file B1 tracked")
        self.assertEqual(self._git("status", "--porcelain", "--ignored", cwd=self.wt), "")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(unittest.main())
