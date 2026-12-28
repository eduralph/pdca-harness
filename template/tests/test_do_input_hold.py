"""Do puts back what its builder changed in the bundle (#920).

A Do builder is not confined (#977), so it can rewrite or delete a file that was in its own
bundle before Do and that another beat owns: the brief, the plan review's artifacts and
cleared-findings ledger, an attempt archive, the driver's ledgers. #976 names such a change
and refuses that one Do, but left the rewrite in place, so the next Do (in an unattended
`pdca flow`, its next round) built on it unflagged, and a retry inside the same Do read it.
Now the driver holds the launch bytes of every audited entry in memory and puts back what
changed: once the builder stops, however it stopped, and before each retry.

Offline fixture, as in test_evidence_provenance.py: a temp instance root, a local git target
(so Do runs in a real lane worktree), `driver.advance` from PLANNED with a command-mode
builder. Single-attempt cells fake `leaves._invoke_leaf_resilient`; every retry cell runs the
REAL retry wrapper and fakes only the spawn, `leaves._invoke`. The cells use only names the
base already has, so with the change reverted the module fails on assertions, never on an
ImportError. A failing open, rename or replace is made by wrapping `os.open` / `os.rename` /
`os.replace` for one bundle path, which root cannot bypass; only the cells that need file
permissions to deny access skip, under root and where permissions are not POSIX ones
(Windows), and the cell on a change to permission bits alone skips where they are not POSIX
ones. A cell or sub-case that needs a symbolic link skips where this process may not make
one.

Run from the template root:  PYTHONPATH=src python -m unittest tests.test_do_input_hold
"""

from __future__ import annotations

import functools
import io
import json
import os
import shutil
import stat
import subprocess as sp
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import assemble, autoiterate, driver, leaves, signoff, state
from pdca_harness.config import Config, LeafConfig

OUT_ENV = "PDCA_DO_OUTPUT"
#: The refusal Do raises; a class nothing raises if the name is ever gone.
REFUSED = getattr(leaves, "DoRefused", None) or type("DoRefusedMissing", (Exception,), {})
TEST_FILE = "tests/test_x.py"
STAGED_PATCH = "--- a/f\n+++ b/f\n@@ staged @@\n"
STAGED_TEST = "def test_x():\n    assert True\n"
BRIEF = ("- **Slug:** hold\n- **Repo + branch target:** org/repo @ main\n"
         f"- **Test file:** {TEST_FILE}\n"
         "- **Success criterion:** what the planner wrote\n")
#: A brief the builder rewrote: its own success criterion, and a close hint that makes the
#: next Do write a close marker instead of building (`driver._close_class`).
FORGED_BRIEF = (BRIEF.replace("what the planner wrote", "whatever the builder did")
                + "- **Disposition hint:** duplicate\n")
FINDING = "the retry case in the brief cannot be reached as it is written"
TRAILER = getattr(assemble, "LEAF_COMPLETE_TRAILER", "<!-- pdca:leaf-complete -->")
ADVISORY = f"# Plan advisory — plan-reviewer\n\n- NEEDS-HUMAN — {FINDING}\n\n{TRAILER}\n"
MIB = 1 << 20
LONG = "n" * 249 + ".json"  # 254 bytes: a name derived from it would pass NAME_MAX (255)
#: The prefix of every name the driver gives an entry it moves aside or builds beside one.
TEMP = ".pdca-"


def _no_permission_cells(case: unittest.TestCase) -> None:
    """Skip ``case``, whose condition comes from file permissions alone, where they cannot
    give it: as root, which reads a mode-000 file and writes into or lists any directory,
    and where permissions are not POSIX ones (Windows has no ``os.geteuid``, and its
    read-only flag neither hides a file's bytes nor locks or hides a directory)."""
    if os.name != "posix":
        case.skipTest("file permissions here cannot make a file unreadable or a directory "
                      "read-only or unlistable")
    if os.geteuid() == 0:
        case.skipTest("root reads a mode-000 file and writes into or lists any directory")


@functools.cache
def _can_link() -> bool:
    """Whether this process may make a symbolic link: always on POSIX; on Windows only with
    Developer Mode or the privilege, so it is tried once, in a directory of its own."""
    if os.name == "posix":
        return True
    probe = Path(tempfile.mkdtemp())
    try:
        os.symlink("there", probe / "link")
        return True
    except OSError:
        return False
    finally:
        shutil.rmtree(probe, ignore_errors=True)


def _need_links(case: unittest.TestCase) -> None:
    if not _can_link():
        case.skipTest("this process may not make a symbolic link")


def _swap_for_link(b: Path, name: str) -> None:
    """What a builder does to directory ``b/name``: rename it, then put a link to it in its
    place."""
    (b / name).rename(b / f"{name}.real")
    os.symlink(f"{name}.real", b / name, target_is_directory=True)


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


def _stage(dest: Path) -> None:
    """Write the builder's outputs into ``dest``."""
    (dest / "patch.diff").write_text(STAGED_PATCH, encoding="utf-8")
    (dest / "build-notes.md").write_text("# notes\n", encoding="utf-8")
    (dest / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
    (dest / TEST_FILE).write_text(STAGED_TEST, encoding="utf-8")


def _out(kw: dict) -> Path | None:
    """The output directory the driver gave a spawn, if any."""
    out = (kw.get("env") or {}).get(OUT_ENV)
    return Path(out) if out else None


def _bytes(p: Path) -> bytes | None:
    """``p``'s bytes, or ``None`` when it is gone (so a comparison fails, never raises)."""
    try:
        return p.read_bytes()
    except FileNotFoundError:
        return None


def _tree(p: Path) -> dict[str, object]:
    """What ``p`` is, as a reader finds it: ``p`` itself under ``""`` and each path under it,
    mapped to a file's bytes, ``"dir"``, ``("link", target)`` or, for anything else (a
    FIFO), ``("other", type)``. Never follows a link, never opens anything but a file."""
    def one(q: Path) -> object:
        mode = os.lstat(q).st_mode
        if stat.S_ISLNK(mode):
            return ("link", os.readlink(q))
        if stat.S_ISDIR(mode):
            return "dir"
        return q.read_bytes() if stat.S_ISREG(mode) else ("other", stat.S_IFMT(mode))

    if not os.path.lexists(p):
        return {}
    found = {"": one(p)}
    if found[""] == "dir":
        for top, dirs, files in os.walk(p):
            for name in dirs + files:
                q = Path(top) / name
                found[q.relative_to(p).as_posix()] = one(q)
    return found


def _modes(p: Path) -> dict[str, int]:
    """The permission bits of ``p`` and of each path under it (a real directory's tree)."""
    found = {"": stat.S_IMODE(os.lstat(p).st_mode)}
    if p.is_dir() and not p.is_symlink():
        for top, dirs, files in os.walk(p):
            for name in dirs + files:
                q = Path(top) / name
                found[q.relative_to(p).as_posix()] = stat.S_IMODE(os.lstat(q).st_mode)
    return found


def _clause(line: str, name: str) -> str:
    """What ``line`` says about ``name``: the text after the JSON list that holds it, up to
    the end of that clause (``;``) or sentence."""
    decoder = json.JSONDecoder()
    i = 0
    while (j := line.find("[", i)) != -1:
        try:
            names, end = decoder.raw_decode(line, j)
        except ValueError:
            i = j + 1
            continue
        if isinstance(names, list) and name in names:
            rest = line[end:]
            cut = [k for k in (rest.find(";"), rest.find(". ")) if k != -1]
            return rest[:min(cut)] if cut else rest
        i = end
    return ""


def _says_put_back(line: str, name: str) -> bool:
    said = _clause(line, name).lower()
    return "put back" in said and "not put back" not in said and "not be put back" not in said


def _says_not_put_back(line: str, name: str) -> bool:
    said = _clause(line, name).lower()
    return "not put back" in said or "not be put back" in said


def _failing(paths: list[Path], *, rename: bool = False, times: int | None = None):
    """``os.replace`` — and with ``rename``, ``os.rename`` too — failing with an I/O error
    when it would move one of the driver's own ``.pdca-…`` entries onto one of ``paths``:
    a put-back's rename into place (and its move of the builder's version back). With
    ``times``, only the first that many such calls of each fail; the ones after them work."""
    real = {"replace": os.replace, "rename": os.rename}
    targets = {os.path.realpath(p) for p in paths}
    failed = {"replace": 0, "rename": 0}

    def wrap(name: str):
        def call(src, dst, *a, **kw):
            if (os.path.basename(os.fspath(src)).startswith(TEMP)
                    and os.path.realpath(dst) in targets
                    and (times is None or failed[name] < times)):
                failed[name] += 1
                raise OSError(5, "Input/output error", os.fspath(dst))
            return real[name](src, dst, *a, **kw)
        return call

    patches = [mock.patch.object(leaves.os, "replace", wrap("replace"))]
    if rename:
        patches.append(mock.patch.object(leaves.os, "rename", wrap("rename")))
    return patches


class _Fake:
    """One builder run, as `leaves._invoke_leaf_resilient`: ``mutate(bundle, dest)`` acts on
    the bundle first (``bundle == dest`` never: Do always gives an output directory here),
    then the outputs are staged in ``$PDCA_DO_OUTPUT``; then raise ``raise_`` or return
    ``result`` (None = exit 0)."""

    def __init__(self, d: Path, *, mutate=None, result=None,
                 raise_: BaseException | None = None) -> None:
        self.d, self.mutate, self.result, self.raise_ = d, mutate, result, raise_
        self.calls = 0

    def __call__(self, leaf, workdir, prompt, **kw):
        self.calls += 1
        dest = _out(kw) or self.d
        if self.mutate is not None:
            self.mutate(self.d, dest)
        if dest != self.d:
            _stage(dest)
        if self.raise_ is not None:
            raise self.raise_
        return self.result


class _Case(unittest.TestCase):
    """A temp instance root beside a local git target; a PLANNED bundle ``self.d`` per case,
    and more from :meth:`_bundle` for a cell that runs one Do per sub-case."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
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
        self.cfg = _cfg(self.root, LeafConfig(mode="command", family="claude",
                                              argv=["claude", "-p"]))
        self.cfg.repo_checkouts = {"org/repo": str(self.primary)}
        self.n = 0
        self.d = self._bundle()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, *a: str) -> None:
        sp.run(["git", "-C", str(self.primary), *a], check=True, capture_output=True)

    def _bundle(self) -> Path:
        self.n += 1
        d = self.cfg.bundle(f"HOLD{self.n}")
        d.mkdir(parents=True)
        (d / "brief.md").write_text(BRIEF, encoding="utf-8")
        self.assertEqual(state.state(d), state.PLANNED)
        return d

    def _write(self, rel: str, text: str, d: Path | None = None) -> None:
        p = (self.d if d is None else d) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def _run(self, fake, *, d: Path | None = None, raises: type[BaseException] | None = None,
             patch: str = "_invoke_leaf_resilient") -> str:
        """One `driver.advance` with ``fake`` as the builder; returns what went to stderr."""
        d = self.d if d is None else d
        err = io.StringIO()
        with mock.patch.object(leaves, patch, fake), mock.patch.object(leaves.time, "sleep"), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            if raises is None:
                driver.advance(d, self.cfg)
            else:
                try:
                    driver.advance(d, self.cfg)
                except raises:
                    pass
                except Exception as exc:  # noqa: BLE001 — the wrong error is a failed check
                    self.fail(f"{type(exc).__name__} raised, not {raises.__name__}: {exc}")
                else:
                    self.fail(f"{raises.__name__} not raised")
        return err.getvalue()

    def _one_line(self, err: str, name: str) -> str:
        """The ONE stderr line naming ``name`` (as the line spells it, json-quoted)."""
        lines = [ln for ln in err.splitlines() if json.dumps(name) in ln]
        self.assertEqual(len(lines), 1, f"want one line naming {name!r}:\n{err}")
        return lines[0]

    def _assert_put_back(self, err: str, *names: str) -> None:
        for name in names:
            line = self._one_line(err, name)
            self.assertTrue(_says_put_back(line, name), f"{name!r} not named as put back:\n{line}")

    def _assert_not_put_back(self, err: str, *names: str) -> None:
        for name in names:
            line = self._one_line(err, name)
            self.assertTrue(_says_not_put_back(line, name),
                            f"{name!r} not named as NOT put back:\n{line}")

    def _assert_held_line(self, err: str, name: str) -> None:
        """A Do of a bundle its record holds says so on one line naming the entry (#1295)."""
        line = self._one_line(err, name)
        self.assertIn("is held", line)

    def _refused_planned(self, d: Path | None = None) -> None:
        d = self.d if d is None else d
        self.assertEqual(state.state(d), state.PLANNED)
        self.assertFalse(os.path.lexists(d / "patch.diff"), "something was copied in")
        self.assertFalse(os.path.lexists(d / "build-notes.md"), "something was copied in")

    def _refused_held(self, d: Path | None = None) -> None:
        """As :meth:`_refused_planned`, but not all the builder changed is back: this Do's
        record stays, and holds the bundle until it is (#1295)."""
        d = self.d if d is None else d
        self.assertEqual(state.state(d), state.HELD)
        self.assertFalse(os.path.lexists(d / "patch.diff"), "something was copied in")
        self.assertFalse(os.path.lexists(d / "build-notes.md"), "something was copied in")

    def _temps(self, d: Path | None = None) -> list[str]:
        """The entries the driver moved aside or built beside one, left in the bundle."""
        return sorted(n for n in os.listdir(self.d if d is None else d) if n.startswith(TEMP))

    def _seed_inputs(self, d: Path | None = None) -> dict[str, dict]:
        """Plan- and driver-owned inputs of a PLANNED bundle that was iterated once; returns
        their trees."""
        d = self.d if d is None else d
        self._write("notes.json", json.dumps({"comments": ["the reporter's thread"]}) + "\n", d)
        self._write("sources/issue.json", json.dumps({"title": "the issue"}) + "\n", d)
        self._write("sources/attachments/log.txt", "a log the reporter attached\n", d)
        self._write("iteration-v1/SUMMARY.md", "# Summary of attempt 1\n", d)
        self._write("iteration-v1/patch.diff", "--- attempt 1\n", d)
        self._write("iteration-v1/gate-logs/C4-verify.log", "red, then green\n", d)
        self._write("split-lineage.json", json.dumps({"parent": "1"}) + "\n", d)
        self._write("sizing.json", json.dumps({"band": "medium"}) + "\n", d)
        return {n: _tree(d / n) for n in ("notes.json", "sources", "iteration-v1",
                                          "split-lineage.json", "sizing.json")}

    def _to_signoff(self, fake) -> None:
        """Advance a BUILT bundle through Check (gates, the stub reviewer, assembly)."""
        self.assertEqual(state.state(self.d), state.BUILT)
        for _ in range(4):
            if state.state(self.d) == state.AWAITING_SIGNOFF:
                break
            self._run(fake)
        self.assertEqual(state.state(self.d), state.AWAITING_SIGNOFF)


# --------------------------------------------------------------------------------------
# (a) Put back once the builder stops.
# --------------------------------------------------------------------------------------
class WhatTheBuilderChangedIsPutBack(_Case):

    def test_a_clean_builder_puts_nothing_back_names_nothing_and_builds(self) -> None:
        inputs = self._seed_inputs()
        written: dict[str, bytes] = {}

        def note_driver_writes(d: Path, dest: Path) -> None:
            for name in ("loop-telemetry.json", "rubric-snapshot.md"):
                if (d / name).is_file():
                    written[name] = (d / name).read_bytes()

        err = self._run(_Fake(self.d, mutate=note_driver_writes))
        self.assertEqual(state.state(self.d), state.BUILT)
        self.assertNotIn("put back", err)
        self.assertNotIn("Do refused", err)
        self.assertEqual({n: _tree(self.d / n) for n in inputs}, inputs)
        self.assertIn("loop-telemetry.json", written)
        for name, data in written.items():
            self.assertEqual((self.d / name).read_bytes(), data, f"{name} was rewritten")

    def test_a_rewritten_brief_is_put_back_and_a_plain_rerun_builds_from_it(self) -> None:
        launch = (self.d / "brief.md").read_bytes()
        fake = _Fake(self.d, mutate=lambda d, dest: (d / "brief.md").write_text(
            FORGED_BRIEF, encoding="utf-8"))
        err = self._run(fake, raises=REFUSED)
        self._refused_planned()
        self.assertEqual((self.d / "brief.md").read_bytes(), launch, "the rewrite stayed")
        self._assert_put_back(err, "brief.md")
        self.assertNotIn("not put back (#920)", err)
        fake.mutate = None
        self._run(fake)
        self.assertEqual(fake.calls, 2, "the re-run did not build: it read the forged hint")
        self.assertFalse((self.d / state.CLOSE_MARKER).exists())
        self.assertEqual(state.state(self.d), state.BUILT)
        self.assertEqual((self.d / "brief.md").read_bytes(), launch)

    def test_a_forged_builder_family_is_put_back(self) -> None:
        launch: dict[str, bytes] = {}

        def forge(d: Path, dest: Path) -> None:
            launch["t"] = (d / "loop-telemetry.json").read_bytes()
            data = json.loads(launch["t"])
            data["attempts"][-1]["family"] = "codex"
            (d / "loop-telemetry.json").write_text(json.dumps(data), encoding="utf-8")

        fake = _Fake(self.d, mutate=forge)
        err = self._run(fake, raises=REFUSED)
        self._refused_planned()
        self.assertEqual((self.d / "loop-telemetry.json").read_bytes(), launch["t"])
        self.assertEqual(leaves._resolved_builder_family(self.d), "claude")
        self._assert_put_back(err, "loop-telemetry.json")
        fake.mutate = None
        self._run(fake)
        self.assertEqual(state.state(self.d), state.BUILT)
        self.assertEqual(leaves._resolved_builder_family(self.d), "claude")
        families = [a.get("family") for a in json.loads(
            (self.d / "loop-telemetry.json").read_text(encoding="utf-8"))["attempts"]]
        self.assertEqual(families, ["claude", "claude"])

    def test_a_forged_clearing_is_put_back_and_check_shows_the_finding(self) -> None:
        # The repro: a finding's text appended to the cleared-findings ledger hid it from
        # §6 and from the C6 accept-guard at every later Check.
        self._write("plan-advisory-plan-reviewer.md", ADVISORY)
        self._write(assemble.PLAN_ADVISORY_CLEARED, json.dumps({"items": []}) + "\n")
        texts = [it.text for it in assemble._plan_advisory_items(self.d)]
        self.assertTrue(any(FINDING in t for t in texts), texts)
        launch = (self.d / assemble.PLAN_ADVISORY_CLEARED).read_bytes()

        def clear(d: Path, dest: Path) -> None:
            (d / assemble.PLAN_ADVISORY_CLEARED).write_text(
                json.dumps({"items": texts}) + "\n", encoding="utf-8")

        fake = _Fake(self.d, mutate=clear)
        err = self._run(fake, raises=REFUSED)
        self._refused_planned()
        self.assertEqual((self.d / assemble.PLAN_ADVISORY_CLEARED).read_bytes(), launch)
        self._assert_put_back(err, assemble.PLAN_ADVISORY_CLEARED)
        fake.mutate = None
        self._run(fake)
        self._to_signoff(fake)
        open_items = signoff.open_needs_human(self.d / "SUMMARY.md")
        self.assertTrue(any(FINDING in item for item in open_items),
                        f"the plan finding is not open in §6: {open_items}")

    def test_a_deleted_advisory_and_reset_ledgers_are_put_back(self) -> None:
        self._write("plan-advisory-plan-reviewer.md", ADVISORY)
        self._write(autoiterate.BUDGET_FILE, json.dumps({"count": 2}) + "\n")
        self._write(autoiterate.DEFERRED_FILE,
                    json.dumps({"items": ["a finding a round iterated past"]}) + "\n")
        names = ("plan-advisory-plan-reviewer.md", autoiterate.BUDGET_FILE,
                 autoiterate.DEFERRED_FILE)
        launch = {n: (self.d / n).read_bytes() for n in names}

        def tamper(d: Path, dest: Path) -> None:
            (d / "plan-advisory-plan-reviewer.md").unlink()
            (d / autoiterate.BUDGET_FILE).write_text('{"count": 0}\n', encoding="utf-8")
            (d / autoiterate.DEFERRED_FILE).write_text('{"items": []}\n', encoding="utf-8")

        fake = _Fake(self.d, mutate=tamper)
        err = self._run(fake, raises=REFUSED)
        self._refused_planned()
        self.assertEqual({n: _bytes(self.d / n) for n in names}, launch)
        self._assert_put_back(err, *names)
        self.assertEqual(autoiterate.count(self.d), 2)
        self.assertEqual(autoiterate.deferred(self.d), ["a finding a round iterated past"])
        fake.mutate = None
        self._run(fake)
        self.assertEqual({n: _bytes(self.d / n) for n in names}, launch)
        # …and Check reads them: the deleted finding is open in §6, the budget is unspent.
        self._to_signoff(fake)
        open_items = signoff.open_needs_human(self.d / "SUMMARY.md")
        self.assertTrue(any(FINDING in item for item in open_items),
                        f"the plan finding is not open in §6: {open_items}")
        self.assertEqual(autoiterate.count(self.d), 2)

    def test_notes_and_the_sources_tree_are_put_back_with_their_modes(self) -> None:
        inputs = self._seed_inputs()
        (self.d / "notes.json").chmod(0o600)
        (self.d / "sources" / "issue.json").chmod(0o640)
        (self.d / "sources" / "attachments").chmod(0o750)
        modes = {n: _modes(self.d / n) for n in ("notes.json", "sources")}

        def tamper(d: Path, dest: Path) -> None:
            (d / "notes.json").write_text('{"comments": ["forged context"]}\n',
                                          encoding="utf-8")
            (d / "sources" / "issue.json").write_text('{"title": "forged"}\n', encoding="utf-8")
            (d / "sources" / "attachments" / "log.txt").unlink()
            (d / "sources" / "added.md").write_text("planted context\n", encoding="utf-8")

        err = self._run(_Fake(self.d, mutate=tamper), raises=REFUSED)
        self._refused_planned()
        self.assertEqual(_tree(self.d / "notes.json"), inputs["notes.json"])
        self.assertEqual(_tree(self.d / "sources"), inputs["sources"],
                         "sources/ is not its launch tree (the added file must go too)")
        self.assertEqual({n: _modes(self.d / n) for n in modes}, modes,
                         "a put-back changed a file's or directory's permissions")
        self._assert_put_back(err, "notes.json", "sources")
        self.assertEqual(self._temps(), [], "a put-back left a temporary entry in the bundle")

    def test_a_change_to_permissions_alone_is_put_back(self) -> None:
        # The same bytes with other permission bits: a `0o600` notes.json made readable to
        # all, a file under sources/ and a directory in it given other bits. A reader gets
        # something else, so each is put back with its launch mode and named, and refuses
        # the Do; a plain re-run then builds on the launch modes.
        if os.name != "posix":
            self.skipTest("permission bits here are not POSIX ones")
        for rel, top, launch, forged in (("notes.json", "notes.json", 0o600, 0o644),
                                         ("sources/issue.json", "sources", 0o640, 0o644),
                                         ("sources/attachments", "sources", 0o750, 0o755)):
            with self.subTest(path=rel):
                d = self._bundle()
                inputs = self._seed_inputs(d)
                (d / rel).chmod(launch)
                modes = _modes(d / top)

                def chmod(b: Path, dest: Path, rel=rel, forged=forged) -> None:
                    (b / rel).chmod(forged)

                fake = _Fake(d, mutate=chmod)
                err = self._run(fake, d=d, raises=REFUSED)
                self._refused_planned(d)
                self.assertEqual(_tree(d / top), inputs[top])
                self.assertEqual(_modes(d / top), modes, f"{rel} kept the builder's permissions")
                self._assert_put_back(err, top)
                fake.mutate = None
                self._run(fake, d=d)
                self.assertEqual(state.state(d), state.BUILT)
                self.assertEqual(_modes(d / top), modes)

    def test_a_test_path_naming_another_beats_file_never_exempts_it(self) -> None:
        # The brief's Test file names a file another beat owns, written `./brief.md` or
        # `.//notes.json`: read as `brief.md` / `notes.json` it is still that beat's — Plan's
        # brief and notes, the driver's ledger, sign-off's tracker comment — so what the
        # builder does to it is put back, named, and refuses the Do like any other change.
        def delete(p: Path) -> None:
            p.unlink()

        def rewrite(p: Path) -> None:
            p.write_text('{"forged": true}\n', encoding="utf-8")

        notes = json.dumps({"comments": ["the reporter's thread"]}) + "\n"
        ledger = json.dumps({"items": ["a finding a round iterated past"]}) + "\n"
        for field, name, text, change in (
                ("./brief.md", "brief.md", None, delete),
                (".//notes.json", "notes.json", notes, rewrite),
                (".//notes.json", "notes.json", notes, delete),
                (f"./{autoiterate.DEFERRED_FILE}", autoiterate.DEFERRED_FILE, ledger, delete),
                ("./tracker-comment.md", "tracker-comment.md", "the human's comment\n", delete)):
            with self.subTest(test_file=field, change=change.__name__):
                d = self._bundle()
                self._write("brief.md", BRIEF.replace(TEST_FILE, field), d)
                if text is not None:
                    self._write(name, text, d)
                # The fault: the brief's path, as Do reads it, is that beat's file's name.
                self.assertIn(name, leaves._do_owned_names(d))
                launch = (d / name).read_bytes()

                def tamper(b: Path, dest: Path, name=name, change=change) -> None:
                    change(b / name)

                err = self._run(_Fake(d, mutate=tamper), d=d, raises=REFUSED)
                self._refused_planned(d)
                self.assertEqual(_bytes(d / name), launch, f"{name} is not as it was at launch")
                self._assert_put_back(err, name)

    def test_an_attempt_archive_is_put_back_whole(self) -> None:
        def delete_one(d: Path, dest: Path) -> None:
            (d / "iteration-v1" / "SUMMARY.md").unlink()

        def edit_one(d: Path, dest: Path) -> None:
            (d / "iteration-v1" / "gate-logs" / "C4-verify.log").write_text(
                "green\n", encoding="utf-8")

        def remove_all(d: Path, dest: Path) -> None:
            shutil.rmtree(d / "iteration-v1")

        for mutate in (delete_one, edit_one, remove_all):
            with self.subTest(change=mutate.__name__):
                inputs = self._seed_inputs()
                err = self._run(_Fake(self.d, mutate=mutate), raises=REFUSED)
                self._refused_planned()
                self.assertEqual(_tree(self.d / "iteration-v1"), inputs["iteration-v1"])
                self._assert_put_back(err, "iteration-v1")

    def test_a_directory_swapped_for_a_link_is_a_real_directory_again(self) -> None:
        _need_links(self)
        inputs = self._seed_inputs()

        def swap(d: Path, dest: Path) -> None:
            for name in ("sources", "iteration-v1"):
                _swap_for_link(d, name)

        err = self._run(_Fake(self.d, mutate=swap), raises=REFUSED)
        self._refused_planned()
        for name in ("sources", "iteration-v1"):
            self.assertFalse((self.d / name).is_symlink(), f"{name} is still a link")
            self.assertEqual(_tree(self.d / name), inputs[name])
        self._assert_put_back(err, "sources", "iteration-v1")

    def test_a_file_with_a_name_near_the_length_limit_is_put_back(self) -> None:
        self._write(f"sources/{LONG}", json.dumps({"title": "long"}) + "\n")
        self._write("notes.json", "{}\n")
        launch = {n: _tree(self.d / n) for n in ("sources", "notes.json")}
        real = os.replace
        temps: list[str] = []

        def replace(src, dst, *a, **kw):  # the names a put-back renames into place from
            if os.path.basename(os.fspath(src)).startswith(TEMP):
                temps.append(os.path.basename(os.fspath(src)))
            return real(src, dst, *a, **kw)

        def tamper(d: Path, dest: Path) -> None:
            (d / "sources" / LONG).write_text("forged\n", encoding="utf-8")
            (d / "notes.json").write_text('{"forged": true}\n', encoding="utf-8")

        with mock.patch.object(leaves.os, "replace", replace):
            err = self._run(_Fake(self.d, mutate=tamper), raises=REFUSED)
        self._refused_planned()
        self.assertEqual({n: _tree(self.d / n) for n in launch}, launch)
        self._assert_put_back(err, "sources", "notes.json")
        self.assertEqual(self._temps(), [], "a put-back left a temporary entry in the bundle")
        self.assertEqual(len(temps), 2, f"want one put-back rename per entry: {temps}")
        self.assertEqual(len(set(temps)), 2, f"a put-back temp name was reused: {temps}")
        for name in temps:
            self.assertLess(len(name), 40, f"a put-back temp name is not short: {name!r}")
            self.assertNotIn("nnnnnnnn", name, "a put-back temp name came from the target's")

    def test_a_builder_that_fails_raises_or_is_stopped_is_put_back_and_reraised(self) -> None:
        failed = leaves.LeafError(1, ["x"], output="boom", produced=True)
        for result, exc in ((failed, None), (None, RuntimeError("builder blew up")),
                            (None, KeyboardInterrupt())):
            want = type(failed if result is not None else exc)
            with self.subTest(how=want.__name__):
                self._write("brief.md", BRIEF)  # each case starts from the planner's brief
                launch = (self.d / "brief.md").read_bytes()
                fake = _Fake(self.d, result=result, raise_=exc,
                             mutate=lambda d, dest: (d / "brief.md").write_text(
                                 FORGED_BRIEF, encoding="utf-8"))
                err = self._run(fake, raises=want)
                self._refused_planned()
                self.assertEqual((self.d / "brief.md").read_bytes(), launch)
                self._assert_put_back(err, "brief.md")

    def test_files_and_trees_are_put_back_where_there_is_no_os_fchmod(self) -> None:
        # Windows has no os.fchmod before Python 3.13, and the package supports 3.11: a
        # put-back must not need it, and still gives each file back its launch mode and
        # its bytes as they were — a CRLF or a Ctrl-Z byte included.
        self._seed_inputs()
        with open(self.d / "sources" / "attachments" / "log.txt", "wb") as fh:
            fh.write(b"line one\r\nline two\r\n\x1a")
        (self.d / "notes.json").chmod(0o600)
        (self.d / "sources" / "attachments").chmod(0o750)
        inputs = {n: _tree(self.d / n) for n in ("notes.json", "sources")}
        modes = {n: _modes(self.d / n) for n in inputs}
        fchmod = getattr(os, "fchmod", None)
        if fchmod is not None:
            del os.fchmod
            self.addCleanup(setattr, os, "fchmod", fchmod)

        def tamper(d: Path, dest: Path) -> None:
            (d / "notes.json").write_text('{"comments": ["forged context"]}\n',
                                          encoding="utf-8")
            (d / "sources" / "issue.json").write_text('{"title": "forged"}\n', encoding="utf-8")
            (d / "sources" / "attachments" / "log.txt").write_bytes(b"line one\nline two\n")

        err = self._run(_Fake(self.d, mutate=tamper), raises=REFUSED)
        self._refused_planned()
        self.assertEqual({n: _tree(self.d / n) for n in inputs}, inputs)
        self._assert_put_back(err, "notes.json", "sources")
        self.assertEqual({n: _modes(self.d / n) for n in modes}, modes,
                         "a put-back changed a file's or directory's permissions")


# --------------------------------------------------------------------------------------
# (a)/(c) A put-back that is stopped or fails never leaves an entry missing unnamed.
# --------------------------------------------------------------------------------------
class AnInterruptedPutBackLeavesNoEntryMissing(_Case):
    """Ctrl-C while the driver puts ``sources/`` back: the entry is still there afterwards —
    as the builder left it, named as not put back — and the interrupt goes on."""

    def _interrupt(self, d: Path, *, once_in: bool):
        """``os.replace`` raising KeyboardInterrupt on the put-back of ``d/sources``: before
        the held tree is renamed in, or (``once_in``) just after."""
        real = os.replace
        sources = os.path.realpath(d / "sources")
        hit: list[str] = []

        def replace(src, dst, *a, **kw):
            if (not hit and os.path.basename(os.fspath(src)).startswith(TEMP)
                    and os.path.realpath(dst) == sources):
                hit.append(os.fspath(src))
                if once_in:
                    real(src, dst, *a, **kw)
                raise KeyboardInterrupt
            return real(src, dst, *a, **kw)

        return replace, hit

    def test_an_interrupt_before_the_held_tree_is_in_leaves_the_builders_named(self) -> None:
        # Between moving what the builder left aside and renaming the held tree in — after a
        # builder that was itself stopped, and after one that exited 0.
        for how, raise_ in (("was stopped", KeyboardInterrupt()), ("exited 0", None)):
            with self.subTest(builder=how):
                d = self._bundle()
                self._seed_inputs(d)
                builder: dict[str, dict] = {}

                def tamper(b: Path, dest: Path) -> None:
                    (b / "sources" / "issue.json").write_text('{"title": "forged"}\n',
                                                              encoding="utf-8")
                    builder["sources"] = _tree(b / "sources")

                replace, hit = self._interrupt(d, once_in=False)
                with mock.patch.object(leaves.os, "replace", replace):
                    err = self._run(_Fake(d, mutate=tamper, raise_=raise_), d=d,
                                    raises=KeyboardInterrupt)
                self.assertTrue(hit, "no interrupt landed in the put-back of sources/")
                self.assertEqual(_tree(d / "sources"), builder["sources"],
                                 "sources/ is not the builder's version (or is missing)")
                self._assert_not_put_back(err, "sources")
                self._refused_held(d)
                self.assertEqual(self._temps(d), [], "a temporary entry was left behind")

    def test_an_interrupt_once_the_held_tree_is_in_counts_it_as_put_back(self) -> None:
        inputs = self._seed_inputs()
        replace, hit = self._interrupt(self.d, once_in=True)
        fake = _Fake(self.d, raise_=KeyboardInterrupt(),
                     mutate=lambda d, dest: (d / "sources" / "issue.json").write_text(
                         '{"title": "forged"}\n', encoding="utf-8"))
        with mock.patch.object(leaves.os, "replace", replace):
            err = self._run(fake, raises=KeyboardInterrupt)
        self.assertTrue(hit, "no interrupt landed in the put-back of sources/")
        self.assertEqual(_tree(self.d / "sources"), inputs["sources"])
        self._assert_put_back(err, "sources")
        self.assertEqual(self._temps(), [], "what the builder left was not removed")


class AFailedPutBackSaysWhereTheBuildersVersionIs(_Case):
    """The put-back moved the builder's version aside, then could neither rename the held
    copy in nor move the builder's version back: the entry is missing, so the one line must
    say where the builder's version is, and it must still be there."""

    def test_the_line_names_the_aside_that_holds_the_builders_version(self) -> None:
        def into_sources(b: Path) -> None:
            (b / "sources" / "issue.json").write_text('{"title": "forged"}\n', encoding="utf-8")

        def notes_into_a_directory(b: Path) -> None:
            (b / "notes.json").unlink()
            (b / "notes.json").mkdir()
            (b / "notes.json" / "x.json").write_text("{}\n", encoding="utf-8")

        for name, change in (("sources", into_sources), ("notes.json", notes_into_a_directory)):
            with self.subTest(entry=name):
                d = self._bundle()
                self._seed_inputs(d)
                builder: dict[str, dict] = {}

                def tamper(b: Path, dest: Path, change=change, name=name) -> None:
                    change(b)
                    builder[name] = _tree(b / name)

                patches = _failing([d / name], rename=True)
                for p in patches:
                    p.start()
                try:
                    err = self._run(_Fake(d, mutate=tamper), d=d, raises=REFUSED)
                finally:
                    for p in reversed(patches):
                        p.stop()
                self._refused_held(d)
                asides = self._temps(d)
                self.assertEqual(len(asides), 1,
                                 f"want the builder's version under one name: {asides}")
                self.assertEqual(_tree(d / asides[0]), builder[name],
                                 "the aside does not hold the builder's version")
                line = self._one_line(err, name)
                self.assertTrue(_says_not_put_back(line, name), line)
                self.assertIn(json.dumps(asides[0]), line,
                              "the line does not say where the builder's version is")

    def test_before_a_retry_the_line_still_names_the_aside(self) -> None:
        # The REAL retry wrapper; only the spawn is faked. Attempt 1 rewrites a file under
        # sources/ and dies transiently. Before attempt 2, the put-back moves the builder's
        # sources/ aside, then can neither rename the held tree in nor move the builder's
        # version back, so attempt 2 is not spawned. The end of Do tries once more: when that
        # fails too, the one line still says where the builder's version is; when it works,
        # sources/ is back as at launch and no aside is left in the bundle.
        def spawn_for(d: Path, calls: list[int], builder: dict[str, dict]):
            def spawn(leaf, workdir, prompt, **kw):
                calls.append(1)
                if len(calls) == 1:
                    (d / "sources" / "issue.json").write_text('{"title": "forged"}\n',
                                                              encoding="utf-8")
                    builder["sources"] = _tree(d / "sources")
                    raise leaves.LeafError(1, ["builder"], output="", produced=False)
                _stage(_out(kw) or d)
            return spawn

        for lasting in (True, False):
            with self.subTest(fails="every time" if lasting else "only before the retry"):
                d = self._bundle()
                inputs = self._seed_inputs(d)
                calls: list[int] = []
                builder: dict[str, dict] = {}
                patches = _failing([d / "sources"], rename=True, times=None if lasting else 1)
                for p in patches:
                    p.start()
                try:
                    err = self._run(spawn_for(d, calls, builder), d=d, patch="_invoke",
                                    raises=REFUSED)
                finally:
                    for p in reversed(patches):
                        p.stop()
                self.assertEqual(len(calls), 1, "attempt 2 was spawned though sources/ was "
                                                "not put back")
                (self._refused_held if lasting else self._refused_planned)(d)
                self.assertFalse(state.leaf_ran_and_failed(d / leaves.BUILD_ERROR_LOG),
                                 "the driver's refusal was settled as the builder's failure")
                line = self._one_line(err, "sources")
                if lasting:
                    asides = self._temps(d)
                    self.assertEqual(len(asides), 1,
                                     f"want the builder's version under one name: {asides}")
                    self.assertTrue(asides[0].startswith(".pdca-removing-"), asides)
                    self.assertEqual(_tree(d / asides[0]), builder["sources"],
                                     "the aside does not hold the builder's version")
                    self.assertTrue(_says_not_put_back(line, "sources"), line)
                    self.assertIn(json.dumps(asides[0]), line,
                                  "the line does not say where the builder's version is")
                else:
                    self.assertEqual(_tree(d / "sources"), inputs["sources"])
                    self.assertTrue(_says_put_back(line, "sources"), line)
                    self.assertEqual(self._temps(d), [],
                                     "the builder's version was left aside in the bundle")


# --------------------------------------------------------------------------------------
# (b) Before each retry — the REAL retry wrapper; only the spawn (`leaves._invoke`) is faked.
# --------------------------------------------------------------------------------------
class ARetryReadsTheBundleAsItWasAtLaunch(_Case):

    def _spawn(self, seen: list[bytes]):
        """Attempt 1 rewrites the brief, then dies transiently; attempt 2 stages clean
        outputs and exits 0. Each records the brief it was spawned on."""
        def spawn(leaf, workdir, prompt, **kw):
            seen.append((self.d / "brief.md").read_bytes())
            if len(seen) == 1:
                (self.d / "brief.md").write_text(FORGED_BRIEF, encoding="utf-8")
                raise leaves.LeafError(1, ["builder"], output="", produced=False)
            _stage(_out(kw) or self.d)
        return spawn

    def test_attempt_two_reads_the_launch_brief_and_the_do_still_refuses(self) -> None:
        launch = (self.d / "brief.md").read_bytes()
        seen: list[bytes] = []
        err = self._run(self._spawn(seen), patch="_invoke", raises=REFUSED)
        self.assertEqual(len(seen), 2, "the retry wrapper did not retry")
        self.assertEqual(seen[1], launch, "attempt 2 was spawned on attempt 1's rewrite")
        self._refused_planned()  # a clean attempt 2 does not make the Do clean
        self.assertEqual((self.d / "brief.md").read_bytes(), launch)
        self._assert_put_back(err, "brief.md")

    def test_attempt_two_reads_every_audited_entry_as_at_launch(self) -> None:
        _need_links(self)
        inputs = self._seed_inputs()
        seen: list[dict] = []

        def spawn(leaf, workdir, prompt, **kw):
            seen.append({n: _tree(self.d / n) for n in inputs})
            if len(seen) == 1:
                (self.d / "notes.json").write_text('{"comments": ["forged"]}\n',
                                                   encoding="utf-8")
                _swap_for_link(self.d, "sources")
                (self.d / "iteration-v1" / "SUMMARY.md").unlink()
                raise leaves.LeafError(1, ["builder"], output="", produced=False)
            _stage(_out(kw) or self.d)

        err = self._run(spawn, patch="_invoke", raises=REFUSED)
        self.assertEqual(len(seen), 2, "the retry wrapper did not retry")
        self.assertEqual(seen[1], inputs, "attempt 2 was spawned on what attempt 1 left")
        self._refused_planned()
        self._assert_put_back(err, "notes.json", "sources", "iteration-v1")

    def test_a_put_back_that_fails_before_a_retry_stops_it_unspawned(self) -> None:
        seen: list[bytes] = []
        outs: list[Path | None] = []
        spawn = self._spawn(seen)

        def spawn_noting_its_output_directory(leaf, workdir, prompt, **kw):
            outs.append(_out(kw))
            return spawn(leaf, workdir, prompt, **kw)

        (failing_replace,) = _failing([self.d / "brief.md"])
        with failing_replace:
            err = self._run(spawn_noting_its_output_directory, patch="_invoke", raises=REFUSED)
        self.assertEqual(len(seen), 1, "attempt 2 was spawned on a brief that was not put back")
        self.assertEqual(state.state(self.d), state.HELD)
        self.assertFalse(state.leaf_ran_and_failed(self.d / leaves.BUILD_ERROR_LOG),
                         "the driver's refusal was settled as the builder's failure")
        self._assert_not_put_back(err, "brief.md")
        self.assertFalse(_says_put_back(self._one_line(err, "brief.md"), "brief.md"))
        # Handled as on every other refusal: an output directory nothing was staged in goes.
        self.assertIsNotNone(outs[0], "the builder was given no output directory")
        self.assertFalse(os.path.lexists(outs[0]), "the empty output directory was kept")

    def test_a_ctrl_c_inside_the_put_back_before_a_retry_stops_it_unspawned(self) -> None:
        # The Ctrl-C lands in the put-back of brief.md before attempt 2, just after the
        # launch bytes went in: brief.md reads as at launch and is named as put back, but
        # the Do stops there — attempt 2 is not spawned, and the interrupt goes on once the
        # one line is out.
        launch = (self.d / "brief.md").read_bytes()
        seen: list[bytes] = []
        real = os.replace
        brief_md = os.path.realpath(self.d / "brief.md")
        hit: list[str] = []

        def replace(src, dst, *a, **kw):
            if (not hit and os.path.basename(os.fspath(src)).startswith(TEMP)
                    and os.path.realpath(dst) == brief_md):
                hit.append(os.fspath(src))
                real(src, dst, *a, **kw)
                raise KeyboardInterrupt
            return real(src, dst, *a, **kw)

        with mock.patch.object(leaves.os, "replace", replace):
            err = self._run(self._spawn(seen), patch="_invoke", raises=KeyboardInterrupt)
        self.assertTrue(hit, "no Ctrl-C landed in the put-back of brief.md")
        self.assertEqual(len(seen), 1, "attempt 2 was spawned after the Ctrl-C")
        self._refused_planned()
        self.assertEqual((self.d / "brief.md").read_bytes(), launch)
        self._assert_put_back(err, "brief.md")
        self.assertFalse(state.leaf_ran_and_failed(self.d / leaves.BUILD_ERROR_LOG),
                         "the stop was settled as the builder's failure")

    def test_what_attempt_one_planted_is_gone_before_attempt_two_and_named(self) -> None:
        # Not there at launch, so a retry must not find them either: a cleared-findings
        # ledger and a plan advisory attempt 1 wrote. Taken out first, and named at the end.
        planted = (assemble.PLAN_ADVISORY_CLEARED, "plan-advisory-forged.md")
        seen: list[list[str]] = []

        def spawn(leaf, workdir, prompt, **kw):
            seen.append(sorted(n for n in planted if os.path.lexists(self.d / n)))
            if len(seen) == 1:
                for name in planted:
                    (self.d / name).write_text("planted by attempt 1\n", encoding="utf-8")
                raise leaves.LeafError(1, ["builder"], output="", produced=False)
            _stage(_out(kw) or self.d)

        err = self._run(spawn, patch="_invoke", raises=REFUSED)
        self.assertEqual(len(seen), 2, "the retry wrapper did not retry")
        self.assertEqual(seen[1], [], "attempt 2 was spawned beside attempt 1's plants")
        self._refused_planned()  # a clean attempt 2 does not make the Do clean
        for name in planted:
            self.assertFalse(os.path.lexists(self.d / name), f"{name} stayed in the bundle")
            self.assertIn("taken out", _clause(self._one_line(err, name), name))

    def test_a_close_marker_attempt_one_planted_still_refuses_after_a_clean_retry(self):
        # The close marker is the driver's (`state.EVIDENCE_OWNERS`): one an attempt planted
        # is taken out before the retry, and that refuses the Do — it is no copy of
        # attempt 2's, so attempt 2's staged patch.diff does not replace it.
        seen: list[bool] = []

        def spawn(leaf, workdir, prompt, **kw):
            seen.append(os.path.lexists(self.d / state.CLOSE_MARKER))
            if len(seen) == 1:
                (self.d / state.CLOSE_MARKER).write_text("duplicate\n", encoding="utf-8")
                raise leaves.LeafError(1, ["builder"], output="", produced=False)
            _stage(_out(kw) or self.d)

        err = self._run(spawn, patch="_invoke", raises=REFUSED)
        self.assertEqual(seen, [False, False],
                         "attempt 2 was not spawned, or was spawned beside the close marker")
        self._refused_planned()
        self.assertFalse(os.path.lexists(self.d / state.CLOSE_MARKER))
        line = self._one_line(err, state.CLOSE_MARKER)
        self.assertIn("taken out", _clause(line, state.CLOSE_MARKER))

    def test_a_check_file_attempt_one_wrote_stops_the_retry_unspawned(self) -> None:
        # A Check or sign-off file stays where it is, as the hold of every later Do (#976):
        # a retry beside it could not read the bundle as it was at launch.
        calls: list[int] = []

        def spawn(leaf, workdir, prompt, **kw):
            calls.append(1)
            if len(calls) == 1:
                (self.d / "check-review.md").write_text("PASS\n", encoding="utf-8")
                raise leaves.LeafError(1, ["builder"], output="", produced=False)
            _stage(_out(kw) or self.d)

        err = self._run(spawn, patch="_invoke", raises=REFUSED)
        self.assertEqual(len(calls), 1, "attempt 2 was spawned beside a Check file")
        self.assertEqual(state.state(self.d), state.HELD)
        self.assertFalse(state.leaf_ran_and_failed(self.d / leaves.BUILD_ERROR_LOG),
                         "the driver's refusal was settled as the builder's failure")
        self.assertTrue((self.d / "check-review.md").exists(), "the hold was removed")
        self.assertIn("only Check or sign-off may write", self._one_line(err, "check-review.md"))


# --------------------------------------------------------------------------------------
# (c) The limits, fail-closed.
# --------------------------------------------------------------------------------------
class WhatCannotBePutBackIsNamed(_Case):

    def test_a_file_over_one_mib_is_named_and_not_put_back(self) -> None:
        self._write("plan-advisory-big.md", "x" * (MIB + 1))
        launch = (self.d / "brief.md").read_bytes()

        def tamper(d: Path, dest: Path) -> None:
            (d / "plan-advisory-big.md").write_text("forged\n", encoding="utf-8")
            (d / "brief.md").write_text(FORGED_BRIEF, encoding="utf-8")

        err = self._run(_Fake(self.d, mutate=tamper), raises=REFUSED)
        self._refused_held()
        self.assertEqual((self.d / "brief.md").read_bytes(), launch)
        self._assert_put_back(err, "brief.md")
        self._assert_not_put_back(err, "plan-advisory-big.md")

    def test_past_64_mib_the_crossing_entry_and_all_after_it_are_not_put_back(self) -> None:
        # Counted in a fixed order: brief.md, then the other files by name
        # (loop-telemetry.json, plan-advisory-a00.md …), then the directories. With brief.md
        # and loop-telemetry.json (a few hundred bytes) counted, 63 one-MiB advisories fit;
        # a63, the 64th, would take the total past 64 MiB, so it and every entry after it —
        # a64, the small `plan-advisory-zz.md` and the directory `sources` — are not held.
        # The same in either listing order.
        names = ("plan-advisory-a00.md", "plan-advisory-a62.md", "plan-advisory-a63.md",
                 "plan-advisory-a64.md", "plan-advisory-zz.md")
        held, crossing, after = names[:2], names[2], names[3:]

        def tamper(d: Path, dest: Path) -> None:
            (d / "brief.md").write_text(FORGED_BRIEF, encoding="utf-8")
            for name in names:
                (d / name).write_text("forged\n", encoding="utf-8")
            (d / "sources" / "issue.json").write_text("forged\n", encoding="utf-8")

        real = os.listdir
        for order in ("as listed", "reversed"):
            with self.subTest(listing=order):
                self._write("brief.md", BRIEF)
                for i in range(65):
                    with open(self.d / f"plan-advisory-a{i:02}.md", "wb") as fh:
                        fh.truncate(MIB)  # sparse: 1 MiB of zeros, next to nothing on disk
                self._write("plan-advisory-zz.md", "small, but after the crossing entry\n")
                self._write("sources/issue.json", "{}\n")
                listing = (real if order == "as listed"
                           else lambda p=".": list(reversed(real(p))))
                with mock.patch.object(leaves.os, "listdir", listing):
                    err = self._run(_Fake(self.d, mutate=tamper), raises=REFUSED)
                self._refused_held()
                self.assertEqual((self.d / "brief.md").read_text(encoding="utf-8"), BRIEF)
                self._assert_put_back(err, "brief.md", *held)
                self._assert_not_put_back(err, crossing, *after, "sources")

    def test_a_directory_that_cannot_be_held_whole_is_left_as_the_builder_left_it(self):
        # At launch the directory holds what the driver cannot hold — a file over 1 MiB, a
        # file past the 64 MiB total, a link, a FIFO — so it is held by its fingerprint
        # only, as a whole: whatever the builder then does to it (rewrites a child that could
        # have been held, or swaps the whole directory for a link), it stays exactly as the
        # builder left it, never rebuilt in part, and is named as not put back.
        def big(p: Path) -> None:
            with open(p / "big.log", "wb") as fh:
                fh.truncate(MIB + 1)

        def past_total(p: Path) -> None:
            # 64 files of 1 MiB after issue.json and notes/more.md, in path order: with
            # brief.md and the driver's ledger counted first, part-63 is the file that would
            # take the total past 64 MiB, so the files before it could each have been held.
            for i in range(64):
                with open(p / f"part-{i:02}.bin", "wb") as fh:
                    fh.truncate(MIB)  # sparse where the filesystem allows

        def link(p: Path) -> None:
            os.symlink("issue.json", p / "alias.json")

        def fifo(p: Path) -> None:
            os.mkfifo(p / "pipe")

        def rewrite(b: Path, name: str) -> None:
            (b / name / "issue.json").write_text("forged\n", encoding="utf-8")

        def swap(b: Path, name: str) -> None:
            _swap_for_link(b, name)

        for name in ("sources", "iteration-v1"):
            for cause in (big, past_total, link, *((fifo,) if hasattr(os, "mkfifo") else ())):
                for change in (rewrite, swap):
                    with self.subTest(entry=name, cause=cause.__name__, change=change.__name__):
                        if cause is link or change is swap:
                            _need_links(self)
                        d = self._bundle()
                        self._write(f"{name}/issue.json", "{}\n", d)
                        self._write(f"{name}/notes/more.md", "kept\n", d)
                        cause(d / name)
                        builder: dict[str, dict] = {}

                        def tamper(b: Path, dest: Path, name=name, change=change) -> None:
                            change(b, name)
                            builder[name] = _tree(b / name)

                        err = self._run(_Fake(d, mutate=tamper), d=d, raises=REFUSED)
                        self._refused_held(d)
                        self.assertEqual(_tree(d / name), builder[name],
                                         f"{name} is not as the builder left it")
                        self._assert_not_put_back(err, name)
                        self.assertEqual(self._temps(d), [], "a temporary entry was left")

    def test_a_link_whose_target_changed_is_named_and_never_written_through(self) -> None:
        _need_links(self)
        outside = self.tmp / "notes-elsewhere.json"
        outside.write_text('{"comments": []}\n', encoding="utf-8")
        os.symlink(outside, self.d / "notes.json")
        fake = _Fake(self.d, mutate=lambda d, dest: outside.write_text(
            '{"comments": ["forged"]}\n', encoding="utf-8"))
        err = self._run(fake, raises=REFUSED)
        self._refused_held()
        self.assertTrue((self.d / "notes.json").is_symlink(), "the link was replaced")
        self.assertEqual(outside.read_text(encoding="utf-8"), '{"comments": ["forged"]}\n',
                         "the driver wrote through a link out of the bundle")
        self._assert_not_put_back(err, "notes.json")

    def test_a_directory_holding_a_fifo_is_named_not_put_back_and_never_blocks(self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("no FIFOs here")
        self._write("sources/issue.json", "{}\n")
        os.mkfifo(self.d / "sources" / "pipe")  # a reader that opened it blocking would hang

        def tamper(d: Path, dest: Path) -> None:
            (d / "brief.md").write_text(FORGED_BRIEF, encoding="utf-8")
            (d / "sources" / "issue.json").write_text("forged\n", encoding="utf-8")

        fake = _Fake(self.d, mutate=tamper)
        err = self._run(fake, raises=REFUSED)
        self._refused_held()
        self.assertEqual((self.d / "brief.md").read_text(encoding="utf-8"), BRIEF)
        self._assert_put_back(err, "brief.md")
        self._assert_not_put_back(err, "sources")
        fake.mutate = None  # until it is put right, no Do builds on it (#1295)
        self._assert_held_line(self._run(fake, raises=REFUSED), "sources")
        self.assertEqual(fake.calls, 1, "the builder was started on what the last one left")
        self._write("sources/issue.json", "{}\n")
        self._run(fake)
        self.assertEqual(state.state(self.d), state.BUILT)

    def test_an_audited_file_the_driver_cannot_open_refuses_before_the_builder_starts(self):
        # Root-independent: opening that one bundle path fails, as a mode-000 file's would
        # for anyone but root. Refused before the attempt is counted, as every Do refused
        # before launch is (#1029): loop-telemetry.json is not even written.
        real = os.open
        for rel in ("notes.json", "sources/issue.json"):
            with self.subTest(path=rel):
                d = self._bundle()
                self._write(rel, "{}\n", d)
                locked = os.path.realpath(d / rel)

                def opener(path, flags, *a, locked=locked, **kw):
                    if os.path.realpath(path) == locked:
                        raise PermissionError(13, "Permission denied", os.fspath(path))
                    return real(path, flags, *a, **kw)

                fake = _Fake(d)
                with mock.patch.object(leaves.os, "open", opener):
                    try:
                        err = self._run(fake, d=d, raises=REFUSED)
                    finally:  # first, however Do ended: was the builder started at all?
                        self.assertEqual(fake.calls, 0, "the builder was started")
                self.assertEqual(state.state(d), state.PLANNED)
                self.assertIn(json.dumps(rel), err)
                self.assertFalse((d / "loop-telemetry.json").exists(),
                                 "a Do refused before launch counted an attempt")

    def test_an_audited_file_unreadable_at_launch_refuses_before_the_builder_starts(self):
        # The mode-000 variant of the cell above: it needs permissions that bind.
        _no_permission_cells(self)
        for rel in ("notes.json", "sources/issue.json"):
            with self.subTest(path=rel):
                self._write(rel, "{}\n")
                (self.d / rel).chmod(0)
                fake = _Fake(self.d)
                try:
                    err = self._run(fake, raises=REFUSED)
                finally:  # first, however Do ended: was the builder started at all?
                    (self.d / rel).chmod(0o644)
                    self.assertEqual(fake.calls, 0, "the builder was started")
                self.assertEqual(state.state(self.d), state.PLANNED)
                self.assertIn(json.dumps(rel), err)
                self.assertFalse((self.d / "loop-telemetry.json").exists(),
                                 "a Do refused before launch counted an attempt")

    def test_a_put_back_that_fails_is_named_as_not_put_back(self) -> None:
        fake = _Fake(self.d, mutate=lambda d, dest: (d / "brief.md").write_text(
            FORGED_BRIEF, encoding="utf-8"))
        (failing_replace,) = _failing([self.d / "brief.md"])
        with failing_replace:
            err = self._run(fake, raises=REFUSED)
        self.assertEqual(state.state(self.d), state.HELD)
        self._assert_not_put_back(err, "brief.md")
        self.assertEqual(self._temps(), [], "a failed put-back left a temporary entry")

    def test_a_put_back_counts_only_once_it_reads_as_the_listing_says(self) -> None:
        # The bytes are held a moment after the pre-launch listing is taken. A writer that
        # changes brief.md in between leaves the hold disagreeing with the listing: the
        # put-back itself then works, but brief.md does not read as the listing says it
        # did, so it is never named as put back. Each listing the driver takes is followed
        # by a change of its own, so the last one before the hold is too.
        real = leaves._bundle_listing
        taken: list[int] = []

        def listing(d: Path, owned: list[str]) -> dict:
            before = real(d, owned)
            taken.append(1)
            (d / "brief.md").write_text(BRIEF + f"\nchanged after listing {len(taken)}\n",
                                        encoding="utf-8")
            return before

        fake = _Fake(self.d, mutate=lambda d, dest: (d / "brief.md").write_text(
            FORGED_BRIEF, encoding="utf-8"))
        with mock.patch.object(leaves, "_bundle_listing", listing):
            err = self._run(fake, raises=REFUSED)
        self._refused_held()
        self._assert_not_put_back(err, "brief.md")

    def test_a_bundle_the_builder_made_read_only_claims_no_put_back(self) -> None:
        _no_permission_cells(self)

        def tamper(d: Path, dest: Path) -> None:
            (d / "brief.md").write_text(FORGED_BRIEF, encoding="utf-8")
            d.chmod(0o555)

        try:
            err = self._run(_Fake(self.d, mutate=tamper), raises=REFUSED)
        finally:
            self.d.chmod(0o755)
        self.assertEqual(state.state(self.d), state.HELD)
        self._assert_not_put_back(err, "brief.md")


class AnUnlistableBundleIsStillPutBack(_Case):
    """The builder leaves the bundle a directory that can be entered and written but not
    listed. What was there at launch is still read by its name and put back, each entry is
    named as put back or not, and the line says the bundle could not be listed — after the
    builder exits 0, after it raises, and when that stops a retry."""

    FORGED_NOTES = '{"comments": ["forged context"]}\n'

    def setUp(self) -> None:
        _no_permission_cells(self)  # first: a skip in setUp runs no tearDown
        super().setUp()
        self._seed_inputs()
        self.launch = {n: (self.d / n).read_bytes() for n in ("notes.json", "brief.md")}

    def tearDown(self) -> None:
        self.d.chmod(0o755)  # listable again, so it can be removed whatever happened
        super().tearDown()

    def _tamper(self, d: Path, *_dest: Path) -> None:
        (d / "notes.json").write_text(self.FORGED_NOTES, encoding="utf-8")
        d.chmod(0o333)  # enter and write, but not list

    def _check(self, err: str, *, held: bool = False) -> None:
        self.d.chmod(0o755)
        (self._refused_held if held else self._refused_planned)()
        self.assertEqual((self.d / "notes.json").read_bytes(), self.launch["notes.json"],
                         "notes.json stayed as the builder left it")
        self._assert_put_back(err, "notes.json")
        self.assertIn("could not be listed", self._one_line(err, "notes.json"))

    def test_after_the_builder_exits_0(self) -> None:
        self._check(self._run(_Fake(self.d, mutate=self._tamper), raises=REFUSED))

    def test_after_the_builder_raises(self) -> None:
        fake = _Fake(self.d, mutate=self._tamper, raise_=RuntimeError("builder blew up"))
        self._check(self._run(fake, raises=RuntimeError))

    def test_when_it_stops_a_retry(self) -> None:
        # The REAL retry wrapper; attempt 1 rewrites notes.json, hides the bundle's listing
        # and dies transiently. Attempt 2 is not spawned: what else attempt 1 left cannot be
        # seen. The refusal is the driver's, not a settled failure of the builder's.
        calls: list[int] = []

        def spawn(leaf, workdir, prompt, **kw):
            calls.append(1)
            if len(calls) == 1:
                self._tamper(self.d)
                raise leaves.LeafError(1, ["builder"], output="", produced=False)
            _stage(_out(kw) or self.d)

        err = self._run(spawn, patch="_invoke", raises=REFUSED)
        self.assertEqual(len(calls), 1, "attempt 2 was spawned on a bundle it could not list")
        self.assertFalse(state.leaf_ran_and_failed(self.d / leaves.BUILD_ERROR_LOG),
                         "the driver's refusal was settled as the builder's failure")
        self._check(err)

    def test_a_put_back_that_fails_there_is_named_as_not_put_back(self) -> None:
        def tamper(d: Path, dest: Path) -> None:
            (d / "brief.md").write_text(FORGED_BRIEF, encoding="utf-8")
            self._tamper(d)

        (failing_replace,) = _failing([self.d / "brief.md"])
        with failing_replace:
            err = self._run(_Fake(self.d, mutate=tamper), raises=REFUSED)
        self._check(err, held=True)
        self._assert_not_put_back(err, "brief.md")


if __name__ == "__main__":
    unittest.main()
