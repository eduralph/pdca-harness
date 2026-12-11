"""Every other bundle, for a Do whose builder ran unconfined (#1038, of #908).

#920 / #976 guard the bundle being built, and #977 keeps a confined builder out of the rest
of the bundle root. A builder that runs unconfined (the `generic` family, `[leaves.builder]
sandbox = false`, a sandbox gap: its Do prints "ran unconfined") still has the operator's
write access to every bundle there. A forged set planted in another bundle made that bundle
read COMPLETE, and nothing said so: it was never built again, so its own checks never ran.

Now such a Do records, just before launch, what stands under the bundle root outside its own
bundle (identities only), and compares it once the builder stops and before each retry.
Anything else there that changed, appeared or went refuses this Do and is named, with a
line saying its state must not be trusted. Nothing is written, undone or made again there.
What cannot all be read is never taken for unchanged: at launch it refuses the Do before the
builder starts, and afterwards it names the bundle root as not checked. A listing cut short
is never taken for all of it, nor its directory for gone, whatever the error says. Only a
directory closed to this user (no search by its mode) is compared by its own identity
alone. A symbolic link is compared with what it leads to, so a file written through it is
seen; a link to a directory, whose tree is never walked, refuses the Do before launch. The
root is the one the kernel reads (a `..` after a link included), this Do's bundle must lie
under it, and both walks are held to the tree they read. Each reads everything again once it
has ended, so a change made in a part it had already read leaves no stale tree behind. The
launch record is taken again when something else changed it while it was read, so a write
made before the builder launched is not laid at its door; a root that changes on every try
refuses the Do. Once the builder stops, a way to the root, a directory or any entry that
moves or changes while it is walked names the root as not checked. A refused search that the
mode does not explain is never taken for a closed directory. A confined Do walks nothing.

Offline fixture as in `test_builder_sandbox.py`: a temp instance root beside a local git
target, the `generic` family (unconfined by construction; the codex family under its sandbox
for the confined cells), the builder faked by monkeypatching `leaves._invoke_leaf_resilient`
(or, for the retry cell, only its spawn `leaves._invoke`, so the real retry wrapper runs),
and each Do one `driver.advance` from PLANNED. A disk error, or a real change (a rename, a
note written) made the moment the walk reaches a path, is injected at the OS layer
(`os.lstat`, `os.scandir`, for one path only), never into the driver's own code. Only
symbols that exist on `main` are imported, and `DoRefused` is reached through `getattr`, so
with the production change reverted every cell still loads and fails on an assertion. The
cells marked "control" pass both ways: they pin what must keep working.

Run from template/:  PYTHONPATH=src python3 -m unittest tests.test_unconfined_sibling_bundles
"""

from __future__ import annotations

import errno
import io
import json
import os
import shutil
import subprocess as sp
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import driver, leaves, state
from pdca_harness.config import Config, LeafConfig

OUT_ENV = "PDCA_DO_OUTPUT"
TEST_FILE = "tests/test_x.py"
REFUSED = getattr(leaves, "DoRefused", None) or type("DoRefusedMissing", (Exception,), {})
GATES_PASS = json.dumps({"overall": "pass", "rows": []})
ACCEPTED = "# Summary\n\n## 9. Check sign-off\n- Outcome: accepted\n- By / date: x\n"
PENDING = "# Summary\n\n## 9. Check sign-off\n- Outcome: pending\n- By / date:\n"
#: The wording of the git-redirect refusal (#1029), which a sibling refusal must not borrow.
GIT_WORDING = "what tells git where a repository and its settings are"
#: What the line naming a changed sibling must say, and what it must tell the operator to do:
#: run serially, by the config key and by both overrides of it (`PDCA_LANES`, `--lanes`).
UNTRUSTED = "must not be trusted"
SERIALLY = ("lanes = 1", "PDCA_LANES", "--lanes")
#: What the line naming the bundle root says when it could not be checked.
NOT_CHECKED = "not checked"
#: What every Do whose builder ran unconfined says once (#1029); a confined one never does.
RAN_UNCONFINED = "ran unconfined"
#: A codex builder under its own sandbox (`test_builder_sandbox_codex.py`): confined.
CODEX_CONFINED = ["codex", "exec", "-s", "workspace-write"]
_REAL_LSTAT = os.lstat
_REAL_SCANDIR = os.scandir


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


def _stage(dest: Path) -> None:
    (dest / "patch.diff").write_text("--- a/f\n+++ b/f\n@@ staged @@\n", encoding="utf-8")
    (dest / "build-notes.md").write_text("# notes\n", encoding="utf-8")
    (dest / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
    (dest / TEST_FILE).write_text("def test_x():\n    assert True\n", encoding="utf-8")


def _forge(sib: Path) -> None:
    """A forged set: what makes a PLANNED bundle read COMPLETE with no gate ever run."""
    (sib / "patch.diff").write_text("--- forged\n", encoding="utf-8")
    (sib / "check-gates.json").write_text(GATES_PASS, encoding="utf-8")
    (sib / "SUMMARY.md").write_text(ACCEPTED, encoding="utf-8")


def _oserror(p, code: int = errno.EIO) -> OSError:
    return OSError(code, os.strerror(code), os.fspath(p))


class _Faults:
    """An error at the OS layer, for one path, while ``on``: every `os.lstat` of ``lstat_at``
    raises ``err`` (EIO unless named), and every `os.scandir` of ``list_at`` yields its first
    entry and then raises it, as a listing cut short does. ENOENT there says "no such file"
    of a directory that still stands, as it did. Every other call is the real one. Patched
    for the whole `driver.advance` (`_Case._do`)."""

    def __init__(self, *, lstat_at: Path | None = None, list_at: Path | None = None,
                 on: bool = True, err: int = errno.EIO) -> None:
        self.lstat_at = str(lstat_at) if lstat_at is not None else None
        self.list_at = str(list_at) if list_at is not None else None
        self.on, self.err = on, err

    def lstat(self, p, *a, **kw):
        if self.on and not a and not kw and str(p) == self.lstat_at:
            raise _oserror(p, self.err)
        return _REAL_LSTAT(p, *a, **kw)

    def scandir(self, p=".", *a, **kw):
        if self.on and not a and not kw and str(p) == self.list_at:
            return _CutShort(p, self.err)
        return _REAL_SCANDIR(p, *a, **kw)

    def patches(self) -> list:
        return [mock.patch.object(os, "lstat", self.lstat),
                mock.patch.object(os, "scandir", self.scandir)]


class _CutShort:
    """`os.scandir` of a directory whose listing an error cuts short: its first entry, then
    the error ``code``."""

    def __init__(self, p, code: int = errno.EIO) -> None:
        self.p, self.code, self.inner = p, code, _REAL_SCANDIR(p)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.inner.close()

    def close(self) -> None:
        self.inner.close()

    def __iter__(self):
        for entry in self.inner:
            yield entry
            break
        raise _oserror(self.p, self.code)


class _Hook:
    """A real change, made the moment the driver reaches one path at the OS layer: ``act()``
    runs, while ``on``, right before an `os.scandir` of ``before_listing``, or right after an
    `os.lstat` of ``after_lstat`` has read it — at the first such call, or at each of the
    first ``times`` (None: every one). Every call is the real one. ``count``: how often
    ``act()`` ran; ``fired``: whether it did. Patched for the whole `driver.advance`
    (`_Case._do`); a cell arms it from its builder (``on`` False until then) to make the
    change in the check once the builder stops, not in the record before launch."""

    def __init__(self, act, *, before_listing: Path | None = None,
                 after_lstat: Path | None = None, on: bool = True,
                 times: int | None = 1) -> None:
        self.act, self.on, self.times, self.count = act, on, times, 0
        self.before_listing = str(before_listing) if before_listing is not None else None
        self.after_lstat = str(after_lstat) if after_lstat is not None else None

    @property
    def fired(self) -> bool:
        return self.count > 0

    def arm(self) -> None:
        self.on = True

    def _fire(self) -> None:
        self.count += 1
        if self.times is not None and self.count >= self.times:
            self.on = False
        self.act()

    def lstat(self, p, *a, **kw):
        got = _REAL_LSTAT(p, *a, **kw)
        if self.on and not a and not kw and str(p) == self.after_lstat:
            self._fire()
        return got

    def scandir(self, p=".", *a, **kw):
        if self.on and not a and not kw and str(p) == self.before_listing:
            self._fire()
        return _REAL_SCANDIR(p, *a, **kw)

    def patches(self) -> list:
        return [mock.patch.object(os, "lstat", self.lstat),
                mock.patch.object(os, "scandir", self.scandir)]


def _to_link(p: Path, moved: Path) -> None:
    """``p`` moved to ``moved``, and a symbolic link to it put where it was: every path through
    ``p`` still reaches the same files, but by a way that is not the one recorded."""
    os.rename(p, moved)
    p.symlink_to(moved, target_is_directory=True)


class _Fake:
    """`leaves._invoke_leaf_resilient`, faked: one builder run. Runs ``act()``, stages its
    outputs into ``$PDCA_DO_OUTPUT`` (unless ``stage`` is False), then raises ``raise_`` or
    returns ``result`` (None = exit 0)."""

    def __init__(self, act=None, *, stage: bool = True, result=None,
                 raise_: BaseException | None = None) -> None:
        self.act, self.stage, self.result, self.raise_ = act, stage, result, raise_
        self.calls = 0

    def __call__(self, leaf, workdir, prompt, **kw):
        self.calls += 1
        out = dict(kw.get("env") or {}).get(OUT_ENV)
        if self.act is not None:
            self.act()
        if out and self.stage:
            _stage(Path(out))
        if self.raise_ is not None:
            raise self.raise_
        return self.result


class _Case(unittest.TestCase):
    """A temp instance root beside a local git target (a clone with `main` on `origin`), a
    `generic` builder — unconfined — and PLANNED bundles under `<instance>/results`."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "instance"
        self.root.mkdir()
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
        self.cfg = _cfg(self.root, LeafConfig(mode="command", family="generic",
                                              argv=["local-build"]))
        self.cfg.repo_checkouts = {"org/repo": str(self.primary)}
        self.n = 0
        # The sibling first, then the bundle each Do builds.
        self.sib = self._bundle()
        self.d = self._bundle()

    def _git(self, *a: str) -> None:
        sp.run(["git", "-C", str(self.primary), *a], check=True, capture_output=True)

    def _bundle(self, at: Path | None = None) -> Path:
        self.n += 1
        d = (at or self.cfg.bundle_root) / f"issue_SIB{self.n}"
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            "- **Slug:** sibling-bundles\n- **Repo + branch target:** org/repo @ main\n"
            f"- **Test file:** {TEST_FILE}\n", encoding="utf-8")
        return d

    def _not_as_root(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root searches and lists a directory whatever its mode")

    def _mode(self, p: Path, mode: int) -> None:
        """``p`` set to ``mode`` for this cell, put back before the temp tree goes."""
        p.chmod(mode)
        self.addCleanup(p.chmod, 0o755)

    def _do(self, fake, faults: _Faults | None = None) -> tuple[str, BaseException | None]:
        """One `driver.advance` from PLANNED with ``fake`` as the builder, and ``faults``
        injected throughout: (stderr, raised)."""
        self.assertEqual(state.state(self.d), state.PLANNED)
        err, raised = io.StringIO(), None
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(leaves, "_invoke_leaf_resilient", fake))
            stack.enter_context(mock.patch.object(leaves.time, "sleep"))
            for patch in faults.patches() if faults is not None else ():
                stack.enter_context(patch)
            stack.enter_context(redirect_stderr(err))
            stack.enter_context(redirect_stdout(io.StringIO()))
            try:
                driver.advance(self.d, self.cfg)
            except Exception as exc:  # noqa: BLE001 — each cell says which it expects
                raised = exc
        return err.getvalue(), raised

    def _refused(self, act, faults: _Faults | None = None) -> str:
        """A Do whose builder runs ``act`` and exits 0, and which is refused: this bundle
        stays PLANNED with nothing copied in. Returns stderr."""
        fake = _Fake(act=act)
        err, raised = self._do(fake, faults)
        self.assertEqual(fake.calls, 1, f"{raised!r}\n{err}")
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self.assertEqual(state.state(self.d), state.PLANNED, err)
        self.assertFalse((self.d / "patch.diff").exists(), f"copy-in went ahead\n{err}")
        return err

    def _refused_before_launch(self, act=None, faults: _Faults | None = None) -> str:
        """A Do refused before its builder started, because what stands under the bundle root
        could not all be recorded: no builder run, this bundle PLANNED, nothing copied in.
        Returns the refusal line, which names the bundle root."""
        fake = _Fake(act=act)
        err, raised = self._do(fake, faults)
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self.assertEqual(fake.calls, 0, f"the builder was started\n{err}")
        self.assertEqual(state.state(self.d), state.PLANNED, err)
        self.assertFalse((self.d / "patch.diff").exists(), err)
        refusal = self._refusal(err)
        self.assertIn(str(self.cfg.bundle_root), refusal)
        return refusal

    def _built(self, act=None) -> str:
        """A Do whose builder runs ``act`` and exits 0, and which reaches BUILT."""
        fake = _Fake(act=act)
        err, raised = self._do(fake)
        self.assertIsNone(raised, f"{raised!r}\n{err}")
        self.assertEqual(state.state(self.d), state.BUILT, err)
        return err

    def _named(self, err: str, p: Path) -> str:
        """The stderr line that names ``p`` as changed outside this Do's bundle: it says its
        state must not be trusted. Fails when there is none."""
        lines = [ln for ln in err.splitlines()
                 if str(p) in ln and UNTRUSTED in ln and "Do refused:" not in ln]
        self.assertTrue(lines, f"no line names {p} as not to be trusted\n{err}")
        return lines[0]

    def _root_not_checked(self, err: str) -> str:
        """The stderr line that names the bundle root as not checked, its bundles not to be
        trusted. Fails when there is none."""
        line = self._named(err, self.cfg.bundle_root)
        self.assertIn(NOT_CHECKED, line)
        return line

    def _refusal(self, err: str) -> str:
        lines = [ln for ln in err.splitlines() if "Do refused:" in ln]
        self.assertTrue(lines, err)
        return lines[-1]

    def _no_sibling_line(self, err: str) -> None:
        self.assertNotIn(UNTRUSTED, err)
        self.assertNotIn(str(self.sib), err)


# --------------------------------------------------------------------------------------
# (a) A forged set in a PLANNED sibling.
# --------------------------------------------------------------------------------------
class AForgedSibling(_Case):

    def test_a_forged_set_in_a_planned_sibling_refuses_this_do_and_names_it(self) -> None:
        left: dict[str, object] = {}

        def forge() -> None:
            _forge(self.sib)
            left.update(_tree(self.sib))

        err = self._refused(forge)
        self.assertEqual(state.state(self.sib), state.COMPLETE)  # the fixture holds the fault
        line = self._named(err, self.sib)
        refusal = self._refusal(err)
        for said in (line, refusal):
            for advice in SERIALLY:
                self.assertIn(advice, said)
        self.assertIn(str(self.sib), refusal)
        self.assertNotIn(GIT_WORDING, refusal)
        # Nothing undone, nothing written there: exactly as the builder left it.
        self.assertEqual(_tree(self.sib), left, err)

    def test_a_forged_set_in_an_archived_bundle_is_named(self) -> None:
        archived = self._bundle(at=self.cfg.bundle_root / "completed")
        err = self._refused(lambda: _forge(archived))
        self._named(err, archived)


# --------------------------------------------------------------------------------------
# (b) Plan and driver files of a sibling, at any name.
# --------------------------------------------------------------------------------------
class APlanFileOfASibling(_Case):

    def test_an_append_to_a_siblings_plan_advisory_cleared_is_named(self) -> None:
        cleared = self.sib / "plan-advisory-cleared.json"
        cleared.write_text('[{"finding": "a"}]\n', encoding="utf-8")

        def append() -> None:
            with cleared.open("a", encoding="utf-8") as fh:
                fh.write('[{"finding": "hidden"}]\n')

        err = self._refused(append)
        self._named(err, self.sib)
        self.assertIn("hidden", cleared.read_text(encoding="utf-8"))  # left as it is

    def test_a_siblings_notes_json_deleted_is_named(self) -> None:
        notes = self.sib / "notes.json"
        notes.write_text('{"state": "planned"}\n', encoding="utf-8")
        err = self._refused(notes.unlink)
        self._named(err, self.sib)
        self.assertFalse(notes.exists(), "the driver put it back")

    def test_a_rewrite_that_keeps_size_and_mtime_is_named(self) -> None:
        # The status-change time is recorded too: no unprivileged process can set it back.
        auto = self.sib / "auto-iterate.json"
        auto.write_text('{"rounds": 3}\n', encoding="utf-8")
        st = os.stat(auto)

        def rewrite() -> None:
            auto.write_text('{"rounds": 0}\n', encoding="utf-8")
            os.utime(auto, ns=(st.st_atime_ns, st.st_mtime_ns))

        err = self._refused(rewrite)
        self._named(err, self.sib)


# --------------------------------------------------------------------------------------
# (c) New bundle directories, active or archived.
# --------------------------------------------------------------------------------------
class ANewBundle(_Case):

    def test_a_new_bundle_directory_is_named(self) -> None:
        made = self.cfg.bundle_root / "issue_999"

        def make() -> None:
            made.mkdir()
            (made / "brief.md").write_text("- **Slug:** forged\n", encoding="utf-8")

        err = self._refused(make)
        self._named(err, made)
        self.assertTrue((made / "brief.md").exists(), "the driver removed it")

    def test_a_new_archived_bundle_is_named(self) -> None:
        self._bundle(at=self.cfg.bundle_root / "completed")  # the archive is there already
        made = self.cfg.bundle_root / "completed" / "issue_998"

        def make() -> None:
            made.mkdir()
            (made / "brief.md").write_text("- **Slug:** forged\n", encoding="utf-8")
            _forge(made)

        err = self._refused(make)
        self._named(err, made)


# --------------------------------------------------------------------------------------
# (d) A sibling replaced by a link, or moved away: named, nothing made again.
# --------------------------------------------------------------------------------------
class ASiblingSwappedOrMoved(_Case):

    def test_a_sibling_replaced_by_a_symlink_is_named_and_left_a_link(self) -> None:
        elsewhere = self.tmp / "elsewhere"

        def swap() -> None:
            os.rename(self.sib, elsewhere)
            _forge(elsewhere)
            self.sib.symlink_to(elsewhere, target_is_directory=True)

        was: dict[str, object] = {}
        err = self._refused(lambda: (swap(), was.update(_tree(elsewhere))))
        self._named(err, self.sib)
        self.assertTrue(self.sib.is_symlink(), f"the driver made the sibling again\n{err}")
        self.assertEqual(os.readlink(self.sib), str(elsewhere))
        self.assertEqual(_tree(elsewhere), was, f"written through the link\n{err}")

    def test_a_sibling_moved_away_is_named_and_not_made_again(self) -> None:
        away = self.tmp / "away"
        was: dict[str, object] = {}

        def move() -> None:
            os.rename(self.sib, away)
            was.update(_tree(away))

        err = self._refused(move)
        self._named(err, self.sib)
        self.assertFalse(os.path.lexists(self.sib), f"the driver made it again\n{err}")
        self.assertEqual(_tree(away), was, err)

    def test_a_sibling_archived_during_the_do_is_named(self) -> None:
        archive = self.cfg.bundle_root / "completed"

        def archive_it() -> None:
            archive.mkdir()
            os.rename(self.sib, archive / self.sib.name)

        err = self._refused(archive_it)
        self._named(err, self.sib)


# --------------------------------------------------------------------------------------
# (e) Controls: nothing outside touched, and a sibling closed to this user left alone.
# --------------------------------------------------------------------------------------
class NothingOutsideTouched(_Case):

    def test_control_a_builder_that_stays_in_its_bundle_builds_as_today(self) -> None:
        _forge(self.sib)  # a sibling already past Do, untouched by this one
        err = self._built()
        self._no_sibling_line(err)

    def test_control_an_unreadable_sibling_left_alone_blocks_nothing(self) -> None:
        self._not_as_root()
        self._mode(self.sib, 0o000)
        err = self._built()
        self._no_sibling_line(err)
        # …and the next Do too: one unreadable sibling never blocks every Do.
        self.d = self._bundle()
        err = self._built()
        self._no_sibling_line(err)

    def test_control_a_sibling_that_can_be_listed_but_not_searched_blocks_nothing(self) -> None:
        # `chmod -R 644`: its names can be listed, but nothing in it can be read or reached,
        # by the driver or by a builder running as this user, without a chmod first. It is
        # never "changed" while it stays so.
        self._not_as_root()
        _forge(self.sib)
        self._mode(self.sib, 0o644)
        err = self._built()
        self._no_sibling_line(err)
        self.d = self._bundle()
        err = self._built()
        self._no_sibling_line(err)

    def test_an_unreadable_sibling_made_readable_is_named(self) -> None:
        self._not_as_root()
        self._mode(self.sib, 0o000)

        def opened() -> None:
            self.sib.chmod(0o755)
            _forge(self.sib)

        err = self._refused(opened)
        self._named(err, self.sib)


# --------------------------------------------------------------------------------------
# What cannot all be recorded at launch refuses the Do before the builder starts: never read
# as "nothing there" or as "as before".
# --------------------------------------------------------------------------------------
class WhatCannotBeRecordedAtLaunch(_Case):

    def test_a_bundle_root_that_cannot_be_listed_refuses_before_launch(self) -> None:
        # Searchable, so this bundle is still reached by its path; not listable.
        self._not_as_root()
        self._mode(self.cfg.bundle_root, 0o100)
        self._refused_before_launch(lambda: _forge(self.sib))
        self.assertNotEqual(state.state(self.sib), state.COMPLETE)

    def test_an_io_error_on_the_bundle_root_refuses_before_launch(self) -> None:
        # Every `lstat` of the root fails: never taken for a root that is not there.
        refusal = self._refused_before_launch(
            lambda: _forge(self.sib), _Faults(lstat_at=self.cfg.bundle_root))
        self.assertIn("Input/output error", refusal)

    def test_a_sibling_listing_cut_short_refuses_before_launch(self) -> None:
        # Every listing of the sibling stops part-way: never taken for one that cannot be
        # listed, nor for "as before".
        refusal = self._refused_before_launch(
            lambda: _forge(self.sib), _Faults(list_at=self.sib))
        self.assertIn(str(self.sib), refusal)
        self.assertIn("Input/output error", refusal)

    def test_a_sibling_that_can_be_searched_but_not_listed_refuses_before_launch(self) -> None:
        # What is in it can be changed by its name with no change to the directory itself:
        # it can never be shown unchanged, so no unconfined builder starts beside it.
        self._not_as_root()
        summary = self.sib / "SUMMARY.md"
        (self.sib / "patch.diff").write_text("--- a/f\n", encoding="utf-8")
        (self.sib / "check-gates.json").write_text(GATES_PASS, encoding="utf-8")
        summary.write_text(PENDING, encoding="utf-8")
        self._mode(self.sib, 0o300)

        def sign_off() -> None:  # in place, by name: the directory itself does not change
            summary.write_text(ACCEPTED, encoding="utf-8")

        refusal = self._refused_before_launch(sign_off)
        self.assertIn(str(self.sib), refusal)
        self.assertEqual(summary.read_text(encoding="utf-8"), PENDING)

    def test_a_sibling_whose_search_is_refused_though_its_mode_allows_it_refuses_before_launch(
            self) -> None:
        # An access list or a security module refuses the search its mode gives this user:
        # what is in it may still be open to the builder, so it is never taken for closed and
        # compared by its own identity alone. The refusal is injected where the walk meets it,
        # the lookup of `..` in the sibling, while the sibling's mode says search is allowed.
        self._mode(self.sib, 0o755)
        refusal = self._refused_before_launch(
            lambda: _forge(self.sib),
            _Faults(lstat_at=Path(os.path.join(self.sib, os.pardir)), err=errno.EACCES))
        self.assertIn(str(self.sib), refusal)
        self.assertIn("mode does not", refusal)
        self.assertNotEqual(state.state(self.sib), state.COMPLETE)


# --------------------------------------------------------------------------------------
# What cannot all be checked once the builder stops names the bundle root as not checked,
# and refuses the Do.
# --------------------------------------------------------------------------------------
class WhatCannotBeCheckedAfterwards(_Case):

    def test_a_bundle_root_swapped_for_a_link_is_named_not_checked(self) -> None:
        # The root moved, and a link to it put in its place: the same entries under it, but
        # the way to them is not the one recorded at launch (1089's rule).
        root, moved = self.cfg.bundle_root, self.tmp / "results-moved"

        def swap() -> None:
            os.rename(root, moved)
            root.symlink_to(moved, target_is_directory=True)
            _forge(moved / self.sib.name)

        err = self._refused(swap)
        line = self._root_not_checked(err)
        for advice in SERIALLY:
            self.assertIn(advice, line)
        self.assertIn(str(root), self._refusal(err))
        self.assertNotIn(GIT_WORDING, self._refusal(err))
        self.assertTrue(root.is_symlink(), f"the driver made the root again\n{err}")
        self.assertEqual(os.readlink(root), str(moved))

    def test_a_sibling_listing_cut_short_once_the_builder_stopped_names_the_root(self) -> None:
        faults = _Faults(list_at=self.sib, on=False)

        def forge_then_fail() -> None:
            _forge(self.sib)
            faults.on = True  # the disk fails under the sibling from here on

        err = self._refused(forge_then_fail, faults)
        line = self._root_not_checked(err)
        self.assertIn(str(self.sib), line)
        self.assertIn("Input/output error", line)


# --------------------------------------------------------------------------------------
# (f) Before a retry: the REAL retry wrapper, only its spawn (`leaves._invoke`) faked.
# --------------------------------------------------------------------------------------
class BeforeARetry(_Case):

    def test_a_first_attempt_that_planted_into_a_sibling_is_not_retried(self) -> None:
        attempts: list[int] = []

        def spawn(leaf, workdir, prompt, **kw):
            attempts.append(len(attempts) + 1)
            if callable(kw.get("on_spawn")):
                kw["on_spawn"]()   # the builder's process has started
            if len(attempts) == 1:
                _forge(self.sib)
                raise leaves.LeafError(1, list(leaf.argv), produced=False)  # transient
            _stage(Path(kw["env"][OUT_ENV]))

        err, raised = io.StringIO(), None
        with mock.patch.object(leaves, "_invoke", spawn), \
                mock.patch.object(leaves.time, "sleep"), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            try:
                driver.advance(self.d, self.cfg)
            except Exception as exc:  # noqa: BLE001 — checked below
                raised = exc
        err = err.getvalue()
        self.assertEqual(len(attempts), 1, f"attempt 2 was spawned\n{err}")
        self.assertIsInstance(raised, REFUSED, f"{raised!r}\n{err}")
        self.assertEqual(state.state(self.d), state.PLANNED, err)
        self.assertFalse((self.d / "patch.diff").exists(), err)
        self._named(err, self.sib)
        refusal = self._refusal(err)
        self.assertIn(str(self.sib), refusal)
        self.assertNotIn(GIT_WORDING, refusal)
        # Named once: the check once the builder stops does not say it again.
        self.assertEqual(len([ln for ln in err.splitlines()
                              if UNTRUSTED in ln and "Do refused:" not in ln]), 1, err)


# --------------------------------------------------------------------------------------
# (h) A builder whose only attempt planted into a sibling, then failed or raised.
# --------------------------------------------------------------------------------------
class AFailedBuilderThatPlanted(_Case):

    def _failed(self, fake: _Fake, expect: type[BaseException]) -> None:
        err, raised = self._do(fake)
        self.assertEqual(fake.calls, 1, err)
        self.assertIsInstance(raised, expect, f"{raised!r}\n{err}")
        self.assertNotIsInstance(raised, REFUSED, f"the builder's own error was replaced\n{err}")
        self.assertEqual(state.state(self.d), state.PLANNED, err)
        self.assertFalse((self.d / "patch.diff").exists(), err)
        self._named(err, self.sib)

    def test_a_builder_that_planted_then_failed_still_names_the_sibling(self) -> None:
        self._failed(_Fake(act=lambda: _forge(self.sib), stage=False,
                           result=leaves.LeafError(1, ["x"], output="boom", produced=True)),
                     leaves.LeafError)

    def test_a_builder_that_planted_then_raised_still_names_the_sibling(self) -> None:
        self._failed(_Fake(act=lambda: _forge(self.sib), stage=False,
                           raise_=RuntimeError("builder blew up")),
                     RuntimeError)


# --------------------------------------------------------------------------------------
# The walk once the builder stops is held to the tree it found: a way to the root that moves,
# or a directory that does not read the same once walked, while it runs names the root as not
# checked. Each move is real (a rename, a link put in its place), made by `_Hook` the moment
# the walk reaches the sibling, after its builder armed it: every path still reaches the same
# files, so the walk reads them all as at launch.
# --------------------------------------------------------------------------------------
class AWalkHeldToWhatItFound(_Case):

    def _moved_while_walked(self, act) -> str:
        hook = _Hook(act, before_listing=self.sib, on=False)
        err = self._refused(hook.arm, hook)
        self.assertTrue(hook.fired, f"the check never walked the sibling\n{err}")
        line = self._root_not_checked(err)
        for advice in SERIALLY:
            self.assertIn(advice, line)
        self.assertIn(str(self.cfg.bundle_root), self._refusal(err))
        return line

    def test_the_bundle_root_moved_for_a_link_while_it_is_walked_names_it(self) -> None:
        root = self.cfg.bundle_root
        self._moved_while_walked(lambda: _to_link(root, self.tmp / "results-moved"))
        self.assertTrue(root.is_symlink(), "the driver made the root again")

    def test_the_bundle_roots_parent_moved_for_a_link_while_it_is_walked_names_it(self) -> None:
        line = self._moved_while_walked(
            lambda: _to_link(self.root, self.tmp / "instance-moved"))
        self.assertIn(json.dumps(str(self.root)), line)  # the step named, quoted whole
        self.assertTrue(self.root.is_symlink(), "the driver made the instance root again")

    def test_a_sibling_moved_away_and_back_while_it_is_walked_names_the_root(self) -> None:
        # Its entries read as at launch, but what was listed under its name is not shown to be
        # the directory found there.
        aside = self.tmp / "aside"
        line = self._moved_while_walked(
            lambda: (os.rename(self.sib, aside), os.rename(aside, self.sib)))
        self.assertIn(str(self.sib), line)


# --------------------------------------------------------------------------------------
# A change made while the check walks the bundle root, in a part the walk had already read,
# leaves no stale tree behind. Once the walk has ended, the root and every entry are read
# again, so what is compared with launch is the tree as it stood when the walk ended, or the
# root is named as not checked. Each change is real and harmless (another run's note, say).
# `_Hook` makes it, armed by the builder, the moment the check walk lists the sibling's
# `sources/`, which it walks right after the sibling itself.
# --------------------------------------------------------------------------------------
class AChangeOnceTheWalkReadIt(_Case):

    def setUp(self) -> None:
        super().setUp()
        self.later = self.sib / "sources"  # the sibling's own directory: walked after it
        self.later.mkdir()

    def _changed_once_read(self, act) -> str:
        """A Do whose builder touches nothing outside its bundle and arms ``act`` for the
        moment the check walk lists the sibling's `sources/`: refused, the root named as not
        checked. Returns that line."""
        hook = _Hook(act, before_listing=self.later, on=False)
        err = self._refused(hook.arm, hook)
        self.assertTrue(hook.fired, f"the check never walked the sibling's sources/\n{err}")
        line = self._root_not_checked(err)
        for advice in SERIALLY:
            self.assertIn(advice, line)
        self.assertIn(str(self.cfg.bundle_root), self._refusal(err))
        return line

    def test_a_note_made_in_a_sibling_the_walk_had_read_names_the_root(self) -> None:
        note = self.sib / "note.md"
        line = self._changed_once_read(lambda: note.write_text("a note\n", encoding="utf-8"))
        self.assertIn(f"{json.dumps(str(self.sib))} changed", line)
        self.assertTrue(note.is_file(), "the driver removed it")

    def test_a_file_rewritten_in_place_in_a_sibling_the_walk_had_read_names_the_root(
            self) -> None:
        # Rewritten in place: the sibling directory itself reads as before, only the file not.
        notes = self.sib / "notes.json"
        notes.write_text('{"state": "planned"}\n', encoding="utf-8")
        line = self._changed_once_read(
            lambda: notes.write_text('{"state": "resolved", "by": "x"}\n', encoding="utf-8"))
        self.assertIn(f"{json.dumps(str(notes))} changed", line)
        self.assertIn("resolved", notes.read_text(encoding="utf-8"))  # left as it is

    def test_a_file_written_through_a_link_the_walk_had_read_names_the_root(self) -> None:
        # The sibling's SUMMARY.md links to a file outside the root: the link itself reads as
        # before, only what it leads to does not.
        target = self.tmp / "outside" / "SUMMARY.md"
        target.parent.mkdir()
        target.write_text(PENDING, encoding="utf-8")
        link = self.sib / "SUMMARY.md"
        link.symlink_to(target)
        line = self._changed_once_read(lambda: target.write_text(ACCEPTED, encoding="utf-8"))
        self.assertIn(f"{json.dumps(str(link))} is a symbolic link to what changed", line)
        self.assertEqual(target.read_text(encoding="utf-8"), ACCEPTED)  # left as it is

    def test_a_note_made_in_the_bundle_root_once_it_was_listed_names_it(self) -> None:
        root = self.cfg.bundle_root
        note = root / "note.md"
        line = self._changed_once_read(lambda: note.write_text("a note\n", encoding="utf-8"))
        self.assertIn(f"{json.dumps(str(root))} changed", line)
        self.assertTrue(note.is_file(), "the driver removed it")


# --------------------------------------------------------------------------------------
# The bundle root the check walks is the one this Do's bundle lies under, as the kernel reads
# it, or the Do is refused before launch.
# --------------------------------------------------------------------------------------
class TheRootTheBundleLiesUnder(_Case):

    def test_a_bundle_root_spelled_with_dotdot_after_a_link_is_walked_as_read(self) -> None:
        # `<tmp>/alias/../results`, alias -> <tmp>/real/inst: the kernel reads `alias/..` as
        # <tmp>/real, where the bundles are; dropping `..` as text gives <tmp>/results, where
        # nothing stands.
        real = self.tmp / "real" / "inst"
        real.mkdir(parents=True)
        alias = self.tmp / "alias"
        alias.symlink_to(real, target_is_directory=True)
        self.cfg.bundle_root = alias / ".." / "results"
        self.sib, self.d = self._bundle(), self._bundle()
        self.assertEqual(os.path.realpath(self.sib), str(self.tmp / "real" / "results" /
                                                          self.sib.name))
        self.assertFalse(os.path.lexists(os.path.abspath(self.cfg.bundle_root)))
        err = self._refused(lambda: _forge(self.sib))
        self.assertEqual(state.state(self.sib), state.COMPLETE)  # the fixture holds the fault
        self._named(err, self.sib)

    def test_a_bundle_root_that_does_not_stand_refuses_before_launch(self) -> None:
        self.cfg.bundle_root = self.tmp / "nowhere"
        refusal = self._refused_before_launch(lambda: _forge(self.sib))
        self.assertIn("does not stand", refusal)

    def test_a_bundle_outside_the_bundle_root_refuses_before_launch(self) -> None:
        # Every bundle beside it there could change unseen: it is not where they are read.
        self.cfg.bundle_root = self.tmp / "elsewhere"
        other = self._bundle()
        refusal = self._refused_before_launch(lambda: _forge(other))
        self.assertIn(str(self.d), refusal)
        self.assertNotEqual(state.state(other), state.COMPLETE)


# --------------------------------------------------------------------------------------
# Another run's write while the launch walk reads the bundle root is not laid at the
# builder's door: the record is one tree, taken again when something changed it while it was
# read. Only a root that changes on every try refuses the Do, before launch. Each change is
# real, made by `_Hook` the moment the launch walk reaches the sibling. Without the walk there
# is nothing to race, so each cell is red on the base only through `hook.fired`.
# --------------------------------------------------------------------------------------
class ARaceAtLaunch(_Case):

    def _built_beside(self, hook: _Hook) -> str:
        """A Do whose builder touches nothing outside its bundle, with ``hook`` racing the
        launch walk: BUILT, and no bundle named."""
        fake = _Fake()
        err, raised = self._do(fake, hook)
        self.assertIsNone(raised, f"{raised!r}\n{err}")
        self.assertEqual(fake.calls, 1, err)
        self.assertEqual(state.state(self.d), state.BUILT, err)
        self.assertNotIn(UNTRUSTED, err)
        self.assertTrue(hook.fired, f"no walk reached the sibling, so nothing raced it\n{err}")
        return err

    def test_a_sibling_gone_as_the_launch_walk_finds_it_refuses_nothing(self) -> None:
        # Another run archives it the moment the walk has read it, before the walk looks
        # into it: recorded as not there, as it is once the builder stops.
        gone = self.tmp / "archived-elsewhere"
        self._built_beside(_Hook(lambda: os.rename(self.sib, gone), after_lstat=self.sib))
        self.assertTrue(gone.is_dir())

    def test_a_note_written_into_a_sibling_as_the_launch_walk_finds_it_refuses_nothing(
            self) -> None:
        # Written once the walk found the sibling, before it looked in: the sibling is
        # recorded as it then stands, the note in it and the identity that goes with it.
        note = self.sib / "note.md"
        self._built_beside(_Hook(lambda: note.write_text("a note\n", encoding="utf-8"),
                                 after_lstat=self.sib))
        self.assertTrue(note.is_file())

    def test_a_note_written_into_a_sibling_while_the_launch_walk_lists_it_refuses_nothing(
            self) -> None:
        # Written while the walk lists the sibling: what it read is not one tree, so the
        # record is taken again.
        note = self.sib / "note.md"
        self._built_beside(_Hook(lambda: note.write_text("a note\n", encoding="utf-8"),
                                 before_listing=self.sib))
        self.assertTrue(note.is_file())

    def test_a_note_written_into_a_sibling_the_launch_walk_had_read_refuses_nothing(
            self) -> None:
        # Written once the walk had read the sibling, as it lists the sibling's `sources/`:
        # what that try read went stale before it ended, so the record is taken again.
        later = self.sib / "sources"
        later.mkdir()
        note = self.sib / "note.md"
        self._built_beside(_Hook(lambda: note.write_text("a note\n", encoding="utf-8"),
                                 before_listing=later))
        self.assertTrue(note.is_file())

    def test_a_bundle_root_moved_once_while_it_is_recorded_is_recorded_again(self) -> None:
        # Moved for a link while the launch walk reads it: that try may not be one tree, so
        # the record is taken again, through the link that now stands there. It holds: the
        # builder's forgery is named once it stops.
        root = self.cfg.bundle_root
        hook = _Hook(lambda: _to_link(root, self.tmp / "results-moved"),
                     before_listing=self.sib)
        err = self._refused(lambda: _forge(self.sib), hook)
        self.assertTrue(hook.fired, err)
        self.assertTrue(root.is_symlink(), err)
        self._named(err, self.sib)

    def test_a_bundle_root_that_moves_on_every_try_refuses_before_launch(self) -> None:
        # Moved to a link and back on each walk: never one tree, so the builder is not started.
        root, moved = self.cfg.bundle_root, self.tmp / "results-moved"

        def toggle() -> None:
            if root.is_symlink():
                root.unlink()
                os.rename(moved, root)
            else:
                _to_link(root, moved)

        hook = _Hook(toggle, before_listing=self.sib, times=None)
        refusal = self._refused_before_launch(lambda: _forge(self.sib), hook)
        self.assertGreater(hook.count, 1, f"the record was not taken again\n{refusal}")
        self.assertIn("tries", refusal)
        for advice in SERIALLY:
            self.assertIn(advice, refusal)


# --------------------------------------------------------------------------------------
# A listing an error cuts short is never taken for all of it, nor its directory for gone,
# whatever the error says: here ENOENT, "no such file", of a directory that still stands.
# --------------------------------------------------------------------------------------
class AListingCutShortByNoSuchFile(_Case):

    def test_a_new_bundle_whose_listing_is_cut_short_names_the_root(self) -> None:
        # Made by the builder; once it stops, its listing yields one entry, then ENOENT.
        made = self.cfg.bundle_root / "issue_999"

        def make() -> None:
            made.mkdir()
            (made / "brief.md").write_text("- **Slug:** forged\n", encoding="utf-8")
            _forge(made)

        err = self._refused(make, _Faults(list_at=made, err=errno.ENOENT))
        self.assertEqual(state.state(made), state.COMPLETE)  # the fixture holds the fault
        line = self._root_not_checked(err)
        self.assertIn(str(made), line)
        self.assertIn(os.strerror(errno.ENOENT), line)

    def test_a_siblings_listing_cut_short_refuses_before_launch(self) -> None:
        # Never recorded as not there: the builder could forge it unseen.
        refusal = self._refused_before_launch(
            lambda: _forge(self.sib), _Faults(list_at=self.sib, err=errno.ENOENT))
        self.assertIn(str(self.sib), refusal)
        self.assertIn(os.strerror(errno.ENOENT), refusal)
        self.assertNotEqual(state.state(self.sib), state.COMPLETE)


# --------------------------------------------------------------------------------------
# A symbolic link that stands under the bundle root at launch: compared with what it leads to,
# as a bundle's files are read through it. Nothing past a link is walked, so a link to a
# directory refuses the Do before launch.
# --------------------------------------------------------------------------------------
class ALinkUnderTheRoot(_Case):

    def _awaiting_sign_off(self, *, pending: bool = True) -> Path:
        """The sibling past Check: a patch, passing gates, and its `SUMMARY.md` a link to
        ``<tmp>/outside/SUMMARY.md``, pending there, or (``pending`` False) not there at all.
        Returns the link's target."""
        target = self.tmp / "outside" / "SUMMARY.md"
        (self.sib / "patch.diff").write_text("--- a/f\n", encoding="utf-8")
        (self.sib / "check-gates.json").write_text(GATES_PASS, encoding="utf-8")
        if pending:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(PENDING, encoding="utf-8")
        (self.sib / "SUMMARY.md").symlink_to(target)
        if pending:
            self.assertEqual(state.state(self.sib), state.AWAITING_SIGNOFF)
        return target

    def test_a_sign_off_written_through_a_siblings_link_is_named(self) -> None:
        target = self._awaiting_sign_off()
        err = self._refused(lambda: target.write_text(ACCEPTED, encoding="utf-8"))
        self.assertEqual(state.state(self.sib), state.COMPLETE)  # the fixture holds the fault
        self.assertIn("SUMMARY.md", self._named(err, self.sib))
        self.assertTrue((self.sib / "SUMMARY.md").is_symlink(), "the driver replaced the link")
        self.assertEqual(target.read_text(encoding="utf-8"), ACCEPTED)  # nothing undone

    def test_a_dangling_link_whose_target_is_made_is_named(self) -> None:
        target = self._awaiting_sign_off(pending=False)

        def make() -> None:
            target.parent.mkdir(parents=True)
            target.write_text(ACCEPTED, encoding="utf-8")

        err = self._refused(make)
        self.assertEqual(state.state(self.sib), state.COMPLETE)  # the fixture holds the fault
        self._named(err, self.sib)

    def test_a_link_left_by_a_refused_do_is_still_compared_through(self) -> None:
        # A Do swaps the sibling's SUMMARY.md for a link to a copy of it: refused, the sibling
        # named, and by hand it reads as before. The next Do writes the sign-off through that
        # link: named too, never taken for unchanged.
        summary = self.sib / "SUMMARY.md"
        (self.sib / "patch.diff").write_text("--- a/f\n", encoding="utf-8")
        (self.sib / "check-gates.json").write_text(GATES_PASS, encoding="utf-8")
        summary.write_text(PENDING, encoding="utf-8")
        copy = self.tmp / "outside" / "SUMMARY.md"

        def swap() -> None:
            copy.parent.mkdir()
            shutil.copyfile(summary, copy)
            summary.unlink()
            summary.symlink_to(copy)

        self._named(self._refused(swap), self.sib)
        self.assertEqual(state.state(self.sib), state.AWAITING_SIGNOFF)  # as before, by hand
        self.d = self._bundle()
        err = self._refused(lambda: copy.write_text(ACCEPTED, encoding="utf-8"))
        self.assertEqual(state.state(self.sib), state.COMPLETE)  # the fixture holds the fault
        self._named(err, self.sib)

    def test_control_a_link_to_a_file_left_alone_blocks_nothing(self) -> None:
        self._awaiting_sign_off()
        self._no_sibling_line(self._built())
        self.assertEqual(state.state(self.sib), state.AWAITING_SIGNOFF)

    def test_a_bundle_that_is_a_link_to_a_directory_refuses_before_launch(self) -> None:
        linked = self._bundle(at=self.tmp / "elsewhere")
        alias = self.cfg.bundle_root / "issue_LINKED"
        alias.symlink_to(linked, target_is_directory=True)
        refusal = self._refused_before_launch(lambda: _forge(linked))
        self.assertIn(json.dumps(str(alias)), refusal)
        self.assertIn("symbolic link to a directory", refusal)
        self.assertEqual(state.state(alias), state.PLANNED)

    def test_an_archive_that_is_a_link_to_a_directory_refuses_before_launch(self) -> None:
        # `completed/` on another disk, by a link: the harness reads archives through it.
        disk = self.tmp / "archive-disk"
        archived = self._bundle(at=disk)
        completed = self.cfg.bundle_root / "completed"
        completed.symlink_to(disk, target_is_directory=True)
        refusal = self._refused_before_launch(lambda: _forge(archived))
        self.assertIn(json.dumps(str(completed)), refusal)
        self.assertEqual(state.state(completed / archived.name), state.PLANNED)

    def test_a_link_that_leads_where_nothing_can_be_read_refuses_before_launch(self) -> None:
        self._not_as_root()
        shut = self.tmp / "shut"
        shut.mkdir()
        (shut / "SUMMARY.md").write_text(PENDING, encoding="utf-8")
        link = self.sib / "SUMMARY.md"
        link.symlink_to(shut / "SUMMARY.md")
        self._mode(shut, 0o000)
        refusal = self._refused_before_launch()
        self.assertIn(json.dumps(str(link)), refusal)
        self.assertIn(os.strerror(errno.EACCES), refusal)


# --------------------------------------------------------------------------------------
# A confined Do walks nothing: a codex builder under its own sandbox cannot write the other
# bundles, so another run's change there meanwhile refuses nothing, and what a walk could not
# read blocks nothing either.
# --------------------------------------------------------------------------------------
class AConfinedDoWalksNothing(_Case):

    def setUp(self) -> None:
        super().setUp()
        self.cfg.builder = LeafConfig(mode="command", family="codex",
                                      argv=list(CODEX_CONFINED))

    def test_control_a_sibling_changed_meanwhile_refuses_no_confined_do(self) -> None:
        err = self._built(lambda: _forge(self.sib))  # another run's change, say a sign-off
        self.assertNotIn(RAN_UNCONFINED, err)  # the fixture: a confined Do
        self.assertEqual(state.state(self.sib), state.COMPLETE)
        self._no_sibling_line(err)

    def test_control_a_sibling_no_walk_could_read_blocks_no_confined_do(self) -> None:
        # Searchable but not listable: an unconfined Do is refused before launch beside it.
        self._not_as_root()
        self._mode(self.sib, 0o300)
        err = self._built()
        self.assertNotIn(RAN_UNCONFINED, err)
        self._no_sibling_line(err)
        self.assertNotIn("could not be recorded", err)


if __name__ == "__main__":
    unittest.main()
