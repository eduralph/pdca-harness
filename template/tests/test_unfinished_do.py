"""A Do that dies half-way holds its bundle (issue #1295; stdlib unittest).

A Do's builder and each sizer pass before it can write the bundle, and the driver compares it
before and after them, in memory. Killed in between, it left a planted `patch.diff` to read
BUILT, and one with later evidence COMPLETE; and what a refused Do could not take out, or left in
place on purpose, was refused by that one command only. #1294 put such a comparison on disk for
the rows of a gate run. Here it is there for these two as well. The driver is the real CLI in a
process of its own, really killed (SIGKILL) while a builder or a sizer runs, and every question is
asked in a new process:

  (a) what a builder or a sizer planted is not believed;
  (b) with nothing planted the bundle reads PLANNED, the next run builds it, and leaves no record;
  (c) what a refused Do saw and could not put back holds the bundle for later processes too;
  (d) so does what it left in place on purpose, until that is moved out;
  (e) an unconfined builder's Do is refused when another bundle's record changes meanwhile, by a
      line that says that and not that the other bundle changed; its own record is no change, and
      one to the directory of the records alone is named as that, and holds no other bundle;
  (f) a Do that ends normally leaves no record, one still running is no hold, and a builder that
      outlives its driver does not pass for one that is;
  (h) putting right what is named, or deleting the record, releases the bundle.

The instance, the scripts and the driver are those of `test_unfinished_gate_run` (`_Case`). As
there, only what exists without the change is imported, so without it these fail on their own
assertions.

Run from the template root:  PYTHONPATH=src python -m unittest tests.test_unfinished_do
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import itertools
import json
import os
import shlex
import shutil
import signal
import subprocess as sp
import unittest
from pathlib import Path
from unittest import mock

from pdca_harness import leaves, state
from tests.test_unfinished_gate_run import (_ROOT, _Case, _plants, _tree, _write, BIG, BRIEF,
                                            BUILDS, FORGED, FORGED_PATCH, PATCH, PATIENCE,
                                            RECORDS, TEST_FILE)

RUN = ("run", "7")
#: What has the bundle read COMPLETE, and lies where a Do's own files go.
PLANTS = {"patch.diff": FORGED_PATCH, TEST_FILE: "def test_x():\n    pass\n", **FORGED}
#: What a sizer that does its work leaves in the bundle, which it runs in.
SIZES = """echo '{"band": "ok", "confidence": "high"}' > sizing.json\n"""
#: The one line of a refused Do.
REFUSED = "Do refused: "

#: `pdca`, but once a Do has copied what its builder left into the bundle it waits there, as the
#: scripts do, and has not read that back yet.
COPIES_IN_AND_WAITS = """
import os, sys, time
from pathlib import Path
from pdca_harness import cli, do_safety
marks, copy_in = Path(os.environ["TEST_MARKS"]), do_safety._copy_in

def _copy_in(*args):
    done = copy_in(*args)
    (marks / "ready").touch()
    while not (marks / "go").exists():
        time.sleep(0.02)
    return done

do_safety._copy_in = _copy_in
sys.exit(cli.main(sys.argv[1:]))
"""

#: `pdca`, but a leaf that failed is taken to have died of its host, as one of a family that
#: streams can be told to have, and is tried again with no wait.
RETRIES_AT_ONCE = """
import sys, types
from pdca_harness import cli, leaves
invoke = leaves._invoke

def _invoke(*args, **kw):
    try:
        return invoke(*args, **kw)
    except leaves.LeafError as exc:
        exc.produced = False
        raise

leaves._invoke = _invoke
leaves.time = types.SimpleNamespace(**{**vars(leaves.time), "sleep": lambda seconds: None})
sys.exit(cli.main(sys.argv[1:]))
"""

#: `pdca`, but its look at what a sizer pass left in the bundle has a fault of its own.
SIZER_AUDIT_FAILS = """
import sys
from pdca_harness import cli, leaves

def _sizer_audit(*args):
    raise OSError("a fault of its own")

leaves._sizer_audit = _sizer_audit
sys.exit(cli.main(sys.argv[1:]))
"""


class _DoCase(_Case):
    """:class:`_Case`, for a Do of bundle 7."""

    def _refused_do(self, *args: str, code: str = "") -> str:
        """Run a Do that is refused. Its one refusal line."""
        got = self._pdca(*(args or RUN), code=code)
        self.assertNotEqual(got.returncode, 0, got.stderr)
        said = [ln for ln in got.stderr.splitlines() if REFUSED in ln]
        self.assertEqual(len(said), 1, got.stderr)
        self.said = got.stderr
        return said[0]

    def _next(self) -> str:
        """What the Do that :meth:`_refused_do` ran says to do next."""
        said = [ln for ln in self.said.splitlines() if " — next: " in ln]
        self.assertEqual(len(said), 1, self.said)
        return said[0]

    def _builds(self) -> None:
        """The next `pdca run` builds the bundle, and leaves no record."""
        self._clear()
        self._configure(builder=self._script(BUILDS))
        got = self._pdca(*RUN)
        self.assertTrue(self._ran(), "no builder ran")
        self.assertEqual((got.returncode, self._reads(), self._records()),
                         (0, state.AWAITING_SIGNOFF, []), got.stderr)
        self.assertEqual((self.results / "issue_7" / "patch.diff").read_text("utf-8"), PATCH)

    @staticmethod
    def _take_out(d: Path, *names: str) -> None:
        """Take what appeared out of bundle ``d``, by hand."""
        for name in names:
            (d / name).unlink()

    @contextlib.contextmanager
    def _records_shut(self):
        """In here the records' directory stays as a leaf shuts it. After, it is open again."""
        try:
            yield
        finally:
            self._open_records()

    def _open_records(self) -> None:
        at = self.results / RECORDS
        # Nothing was ever recorded, or what stands there is no directory.
        with contextlib.suppress(FileNotFoundError, NotADirectoryError):
            at.chmod(0o755)
            for p in at.iterdir():
                p.chmod(0o755 if p.is_dir() else 0o600)

    def _builds_but_in_seven(self, does: str) -> str:
        """A builder that does its work in every bundle, and ``does`` too in that of bundle 7."""
        return self._script(f"{BUILDS}case $PDCA_DO_OUTPUT in */issue_7-*) {does};; esac")

    def _in_use(self) -> str:
        """As in any instance in use, a beat on another bundle has ended here: the records'
        directory is there, with the lock file which that left. The name of that file. Without the
        digests of that bundle's evidence (#1289), which only an older harness does not leave: a
        change to those is another bundle's business, not only the directory's."""
        self._bundle("9", built=True, target="")
        self._configure(row=self._script())
        got = self._pdca("gates", "9")
        self.assertEqual((got.returncode, self._records()), (0, []), got.stderr)
        self._clear()
        for seal in (self.results / RECORDS).glob("*.seal*"):
            seal.unlink()
        left, = (self.results / RECORDS).iterdir()
        return left.name

    def _assert_only_the_directory_changed(self, stderr: str, how: str) -> None:
        """One line of ``stderr`` says that the records' directory itself changed, ``how``, and
        what to do about it. None says that another bundle's record did, or that the bundle root
        was not checked."""
        at = json.dumps(str(self.results / RECORDS))
        said = [ln for ln in stderr.splitlines() if "itself changed: " in ln]
        self.assertEqual(len(said), 1, stderr)
        self.assertIn(f"{at}, the directory in which beats keep their records, itself changed: "
                      + how.format(was=f"{self.results.stat().st_mode & 0o7777:04o}"), said[0])
        self.assertIn(f" Make {at} a directory the driver can read and write, ", said[0])
        for untrue in ("the record of a beat on", "not checked", "could not check",
                       "could not be checked", "serially"):
            self.assertNotIn(untrue, stderr)


class WhatAKilledDoLeft(_DoCase):
    """(a), and its half of (h)."""

    def test_what_a_builder_or_a_sizer_planted_is_not_believed(self) -> None:
        for leaf in ("builder", "sizer"):
            with self.subTest(planted_by=leaf):
                self._afresh()
                d = self._bundle()
                self._configure(**{leaf: self._script(_plants(d, PLANTS), waits=True)})
                self._killed(*RUN)
                line = self._assert_held(d, *PLANTS)
                self.assertIn(f"a {leaf} ran on it", line)
                self.assertIn(f"make sure that the {leaf} the driver had started has ended", line)
                kept = self._record().read_bytes()
                self._record().unlink()                  # that accepts it as it stands
                self.assertEqual(self._reads(), state.COMPLETE)
                self._take_out(d, *PLANTS)
                self._record_again(kept)
                self.assertEqual(self._reads(), state.PLANNED)
                self._builds()

    def _record_again(self, raw: bytes) -> None:
        """The record that was deleted, there again."""
        lock = next((self.results / RECORDS).glob("*.lock"))
        lock.with_suffix(".json").write_bytes(raw)

    def test_a_planted_patch_alone_is_not_built(self) -> None:
        for leaf in ("builder", "sizer"):
            with self.subTest(planted_by=leaf):
                self._afresh()
                d = self._bundle()
                self._configure(**{leaf: self._script(
                    _plants(d, {"patch.diff": FORGED_PATCH}), waits=True)})
                self._killed(*RUN)
                self._assert_held(d, "patch.diff")

    def test_what_it_changed_or_removed_is_named_and_restoring_it_releases(self) -> None:
        for leaf in ("builder", "sizer"):
            with self.subTest(changed_by=leaf):
                self._afresh()
                d = self._bundle()
                _write(d, {"notes.json": "{}\n"})
                brief = (d / "brief.md").read_text(encoding="utf-8")
                self._configure(**{leaf: self._script(
                    f"echo '- **Surfaces:** ui' >> {shlex.quote(str(d / 'brief.md'))}\n"
                    f"rm {shlex.quote(str(d / 'notes.json'))}", waits=True)})
                self._killed(*RUN)
                line = self._assert_held(d, "brief.md", "notes.json")
                self.assertIn('["brief.md"] changed; ["notes.json"] went', line)
                _write(d, {"brief.md": brief, "notes.json": "{}\n"})
                self.assertEqual(self._reads(), state.PLANNED)
                self._builds()

    def test_a_builder_that_outlives_its_driver_is_no_proof_of_life(self) -> None:
        for leaf in ("builder", "sizer"):
            with self.subTest(left_running=leaf):
                self._afresh()
                d = self._bundle()
                self._configure(**{leaf: self._script(
                    _plants(d, {"patch.diff": FORGED_PATCH}), waits=True,
                    after=_plants(d, FORGED))})
                with self._orphaned(*RUN):
                    (self.out / "ran").unlink()
                    self._assert_held(d, "patch.diff")   # and there it still waits
                self._assert_held(d, "patch.diff", *FORGED)

    def test_what_it_writes_later_holds_a_bundle_that_was_asked_about_before(self) -> None:
        for leaf in ("builder", "sizer"):
            with self.subTest(left_running=leaf):
                self._afresh()
                d = self._bundle()
                self._configure(**{leaf: self._script(waits=True, after=_plants(d, FORGED))})
                with self._orphaned(*RUN):
                    kept = self._record().read_bytes()
                    self.assertEqual(self._reads(), state.PLANNED)
                    self.assertEqual(self._pdca("status").returncode, 0)
                    self.assertEqual(self._record().read_bytes(), kept)
                self._assert_held(d, *FORGED)

    def test_what_a_do_had_copied_in_but_not_read_back(self) -> None:
        d = self._bundle()
        self._configure(builder=self._script(BUILDS))
        run = self._start(*RUN, code=COPIES_IN_AND_WAITS)
        self._until("ready", run)
        run.send_signal(signal.SIGKILL)
        self.assertEqual(run.wait(PATIENCE), -signal.SIGKILL)
        self._clear()
        self._assert_held(d, "patch.diff", "build-notes.md")
        self._take_out(d, "patch.diff", "build-notes.md")
        self._builds()

    def test_a_link_in_place_of_a_directory_on_the_way_to_a_file_of_do_s(self) -> None:
        """It reads the same, but whoever can write the copy decides what is read next."""
        d = self._bundle()
        (d / TEST_FILE).parent.mkdir()
        _write(d, {TEST_FILE: "pass\n"})
        q, to = shlex.quote(str(d / "tests")), shlex.quote(str(self.out / "copy"))
        self._configure(builder=self._script(
            f"{BUILDS}cp -R {q} {to} && rm -r {q} && ln -s {to} {q}"))
        line = self._refused_do()
        self._clear()
        self._assert_held(d, TEST_FILE)
        self.assertIn(json.dumps(str(self._record())), line)
        self.assertIn('changed with "tests", which is a link to', line)


class NothingPlanted(_DoCase):
    """(b) A crash that planted nothing holds nothing."""

    def test_each_window_reads_planned_and_the_next_run_builds(self) -> None:
        for leaf in ("builder", "sizer"):
            with self.subTest(killed_in_the=leaf):
                self._afresh()
                d = self._bundle()
                before = _tree(d)
                # A verdict is the sizer's to write, and those logs the driver writes itself.
                does = SIZES if leaf == "sizer" else _plants(
                    d, {"build.error.log": "x\n", "build.memory.jsonl": "{}\n"})
                self._configure(**{leaf: self._script(does, waits=True)})
                self._killed(*RUN)
                kept = self._record().read_bytes()       # so a window was open
                self.assertEqual(self._reads(), state.PLANNED)
                self.assertEqual({n: b for n, b in _tree(d).items() if n in before}, before)
                self.assertEqual(self._record().read_bytes(), kept)
                self._builds()

    def test_a_do_killed_after_its_sizer_ended(self) -> None:
        d = self._bundle()
        self._configure(sizer=self._script(SIZES), builder=self._script(waits=True))
        # The second time the verdict is there, so no pass is run, and there is one window.
        for time, leaves_run in (("first", 2), ("second", 1)):
            with self.subTest(killed_for_the=time):
                with self._orphaned(*RUN):
                    self.assertEqual((self.out / "ran").read_text("utf-8").count("\n"), leaves_run)
                self.assertTrue((d / "sizing.json").exists(), "no sizer ran")
                self.assertEqual(json.loads(self._record().read_bytes())["window"], "do")
                self.assertEqual(self._reads(), state.PLANNED)
        self._builds()

    def test_do_s_own_files_and_the_rubric_snapshot_may_go(self) -> None:
        """Do makes them again, so the comparison that was owed would not miss them either."""
        for leaf in ("builder", "sizer"):
            with self.subTest(removed_by=leaf):
                self._afresh()
                d = self._bundle()
                (d / TEST_FILE).parent.mkdir()
                _write(d, {TEST_FILE: "pass\n", "rubric-snapshot.md": "x\n"})
                gone = " ".join(shlex.quote(str(d / n)) for n in ("tests", "rubric-snapshot.md"))
                self._configure(**{leaf: self._script(f"rm -r {gone}", waits=True)})
                self._killed(*RUN)
                self.assertFalse((d / TEST_FILE).exists() or (d / "rubric-snapshot.md").exists())
                self.assertEqual((self._reads(), len(self._records())), (state.PLANNED, 1))
                self._builds()

    def test_a_brief_the_human_edits_since_is_named_and_deleting_the_record_accepts_it(
            self) -> None:
        d = self._bundle()
        self._configure(builder=self._script(waits=True))
        self._killed(*RUN)
        with open(d / "brief.md", "a", encoding="utf-8") as fh:
            fh.write("- **Surfaces:** data\n")
        line = self._assert_held(d, "brief.md")
        self.assertIn("An edit of your own since then", line)
        self.assertIn("reads as the builder's change too", line)
        self._record().unlink()
        self.assertEqual(self._reads(), state.PLANNED)
        self._builds()


class SeenButNotUndone(_DoCase):
    """(c), (d) The driver lived and refused the Do, but not all of it is back."""

    @unittest.skipIf(_ROOT, "root writes a directory whatever its mode")
    def test_a_file_it_could_not_take_out(self) -> None:
        for leaf in ("builder", "sizer"):
            with self.subTest(planted_by=leaf):
                self._afresh()
                d = self._bundle()
                self.addCleanup(lambda d=d: d.is_dir() and d.chmod(0o755))
                # The driver opens a bundle that a sizer shut, but no directory in it.
                shut = d if leaf == "builder" else d / "tests"
                self._configure(**{leaf: self._script(
                    _plants(d, {"patch.diff": FORGED_PATCH, TEST_FILE: "pass\n"})
                    + f"chmod 500 {shlex.quote(str(shut))}")})
                line = self._refused_do()
                shut.chmod(0o755)
                self._clear()
                left = ["patch.diff", TEST_FILE] if leaf == "builder" else [TEST_FILE]
                self.assertTrue(all((d / n).exists() for n in left), "the fixture left nothing")
                self._assert_held(d, *left)
                self.assertIn(json.dumps(str(self._record())), line)
                self._take_out(d, *left)
                self.assertEqual(self._reads(), state.PLANNED)
                self._builds()

    def test_an_entry_over_the_hold_caps_that_it_changed(self) -> None:
        for leaf in ("builder", "sizer"):
            with self.subTest(changed_by=leaf):
                self._afresh()
                d = self._bundle()
                _write(d, {"notes.json": BIG})
                self._configure(**{leaf: self._script(
                    BUILDS * (leaf == "builder")
                    + f"echo >> {shlex.quote(str(d / 'notes.json'))}")})
                line = self._refused_do()
                self._clear()
                self._assert_held(d, "notes.json")
                self.assertIn('["notes.json"]', line)
                self.assertIn("could NOT be put back", line)
                self.assertNotIn("builds on them", line)
                self.assertNotIn("not refused for them", line)
                self.assertIn(json.dumps(str(self._record())), line)
                self.assertFalse((d / "patch.diff").exists())
                _write(d, {"notes.json": BIG})
                self.assertEqual(self._reads(), state.PLANNED)
                self._builds()

    def test_only_its_permission_bits_changed(self) -> None:
        d = self._bundle()
        _write(d, {"notes.json": BIG})
        (d / "notes.json").chmod(0o644)
        self._configure(builder=self._script(
            f"{BUILDS}chmod 600 {shlex.quote(str(d / 'notes.json'))}"))
        line = self._refused_do()
        self.assertIn("could NOT be put back", line)
        self.assertIn("a re-run is not refused for them", line)
        self.assertEqual((self._reads(), self._records()), (state.PLANNED, []))
        self._builds()

    def test_a_check_or_sign_off_file_it_leaves_in_place_on_purpose(self) -> None:
        for ends, builds in (("exited", BUILDS), ("failed", "exit 3")):
            with self.subTest(the_builder=ends):
                self._afresh()
                d = self._bundle()
                self._configure(builder=self._script(f"echo at work\n{_plants(d, PLANTS)}{builds}"))
                got = self._pdca(*RUN)
                self.assertNotEqual(got.returncode, 0)
                self.said = got.stderr
                line = next(ln for ln in got.stderr.splitlines()
                            if f"after the builder {ends}, " in ln)
                self._clear()
                self._assert_held(d, *FORGED)
                self.assertFalse((d / "patch.diff").exists(), "a planted patch was left in")
                for said in (line, self._next()):
                    self.assertIn(json.dumps(str(self._record())), said)
                self.assertIn("alone does not help", self._next())
                for n in FORGED:
                    (d / n).rename(self.out / n)         # what both lines ask for
                self.assertEqual(self._reads(), state.PLANNED)
                self._builds()

    def test_a_sizer_pass_whose_clean_up_failed_itself(self) -> None:
        """Nothing was undone then. What is left there holds the bundle at once: else that very
        run would read what was planted as evidence. Where nothing is, no record stays."""
        for plants in ({"patch.diff": FORGED_PATCH, **FORGED}, {}):
            with self.subTest(planted=list(plants)):
                self._afresh()
                d = self._bundle()
                self._configure(sizer=self._script(SIZES + _plants(d, plants)),
                                builder=self._script(BUILDS))
                got = self._pdca("flow", "7", "--no-publish", code=SIZER_AUDIT_FAILS)
                self.assertEqual(got.returncode, 1, got.stderr)
                self.assertIn("(OSError: a fault of its own); skipping this bundle (left "
                              f"{state.HELD if plants else state.PLANNED})", got.stderr)
                self.assertNotIn(state.COMPLETE, got.stdout)
                self._clear()
                if plants:
                    self.assertIn("a sizer ran on it", self._assert_held(d, *plants))
                else:
                    self.assertEqual((self._reads(), self._records()), (state.PLANNED, []))

    def test_deleting_the_record_accepts_what_it_left(self) -> None:
        d = self._bundle()
        self._configure(builder=self._script(BUILDS + _plants(d, FORGED)))
        self._refused_do()
        self._clear()
        self._assert_held(d, *FORGED)
        self._record().unlink()
        self.assertEqual(self._reads(), state.PLANNED)
        _write(d, {"patch.diff": PATCH})
        self.assertEqual(self._reads(), state.COMPLETE)

    def test_a_record_the_builder_took_away_is_written_again(self) -> None:
        d, at = self._bundle(), shlex.quote(str(self.results / RECORDS))
        self._configure(builder=self._script(f"{BUILDS}{_plants(d, FORGED)}rm {at}/*.json"))
        self._refused_do()
        self._clear()
        self._assert_held(d, *FORGED)

    def _assert_nothing_untrue(self, stderr: str) -> None:
        """No line of ``stderr`` calls a Do unfinished that was judged and left nothing wrong, or
        names what that Do copied in itself."""
        self.assertNotRegex(stderr, r"(?<!\.)unfinished")    # but in the records' directory's name
        for untrue in ("the driver died", "appeared", '"patch.diff"', '"build-notes.md"'):
            self.assertNotIn(untrue, stderr)

    @unittest.skipIf(_ROOT, "root writes a directory whatever its mode")
    def test_one_judged_clean_is_not_called_unfinished_when_only_its_record_stays(self) -> None:
        """Not in any line of that Do, and not by a later command while the record is there: each
        says that this file is to be deleted, and nothing else in the bundle is to be put right.
        Where the directory was there when a builder started, that Do is refused, as it changed,
        so nothing is copied in; no line lays that at another bundle's door."""
        at = shlex.quote(str(self.results / RECORDS))
        shut, all_of_it = f"chmod 500 {at}\n", f"chmod -R a-w {at}\n"
        fails, stopped = "echo at work; exit 3\n", "waits"
        cases = (("builder", BUILDS, state.BUILT, shut, True),
                 ("builder", BUILDS, state.BUILT, all_of_it, False),
                 ("builder", "", state.PLANNED, shut, True),
                 ("builder", fails, state.PLANNED, all_of_it, True),
                 ("builder", stopped, state.PLANNED, shut, False),
                 ("sizer", SIZES, state.PLANNED, shut, True),
                 ("sizer", SIZES, state.PLANNED, all_of_it, False))
        for there, (leaf, does, reads, shuts, by_hand) in itertools.product((False, True), cases):
            with self.subTest(there_at_launch=there, leaf=leaf, does=does, shuts=shuts), \
                    self._records_shut():
                self._afresh()
                lock = self._in_use() if there else ""
                if there:
                    reads = state.PLANNED
                d = self._bundle()
                if does == stopped:
                    self._configure(**{leaf: self._script(shuts, waits=True)})
                    stderr = self._interrupted(*RUN)
                else:
                    self._configure(**{leaf: self._script(shuts + does)})
                    got = self._pdca(*RUN)
                    self.assertEqual(got.returncode, 1, got.stderr)
                    stderr = got.stderr
                self.assertEqual((d / "patch.diff").exists(), reads == state.BUILT)
                record = json.dumps(str(self._record()))
                said = [ln for ln in stderr.splitlines() if record in ln]
                advises = leaf == "builder" and does != stopped
                self.assertEqual(len(said), 1 + advises, stderr)
                self.assertIn("was judged, and nothing there is wrong, but the record "
                              f"{record} could not be removed", said[0])
                self.assertTrue(said[0].endswith("Delete that file by hand."), said[0])
                if advises:
                    self.assertIn(f" — next: first delete {record} by hand: ", said[1])
                    self.assertIn("runs CHECK on its patch.diff" if reads == state.BUILT else
                                  "a plain re-run (`pdca run 7`)", said[1])
                self._assert_nothing_untrue(stderr)
                if there and leaf == "builder":
                    self._assert_only_the_directory_changed(stderr, (
                        "its mode was {was} and is 0500." if shuts == shut else
                        "its mode was {was} and is 0555; files there that are no record differ: "
                        f"{json.dumps(lock)} changed."))
                else:
                    self.assertNotIn("itself changed", stderr)

                self._clear()
                before = _tree(d)
                self.assertEqual(self._reads(), reads)
                for args in (RUN, ("gates", "7"), ("flow", "7", "--no-publish")):
                    later = self._pdca(*args)
                    self.assertNotEqual(later.returncode, 0, later.stderr)
                    said = [ln for ln in later.stderr.splitlines() if record in ln]
                    self.assertEqual(len(said), 1, later.stderr)
                    self.assertIn(f"a {'Do' if leaf == 'builder' else 'sizer pass'} that was "
                                  "judged, with nothing found wrong, left the record", said[0])
                    self.assertIn("Delete that file by hand, then re-run", said[0])
                    self._assert_nothing_untrue(later.stderr)
                self.assertEqual((_tree(d), self._ran(), self._reads()), (before, False, reads))

                self._open_records()
                if by_hand:
                    self._record().unlink()              # what each line asks for
                    self.assertEqual(self._reads(), reads)
                if reads == state.PLANNED:               # else the next run takes it away itself
                    self._builds()
                    continue
                self._configure(builder=self._script("exit 1"))
                got = self._pdca(*RUN)
                self.assertEqual((got.returncode, self._ran(), self._reads(), self._records()),
                                 (0, False, state.AWAITING_SIGNOFF, []), got.stderr)
                self.assertEqual((d / "patch.diff").read_text("utf-8"), PATCH)

    @unittest.skipIf(_ROOT, "root writes a directory whatever its mode")
    def test_what_changes_after_that_holds_the_bundle_and_is_all_that_is_named(self) -> None:
        d, at = self._bundle(), shlex.quote(str(self.results / RECORDS))
        self._configure(builder=self._script(f"{BUILDS}chmod 500 {at}"))
        with self._records_shut():
            self._refused_do()
            self._clear()
            self.assertEqual(self._reads(), state.BUILT)
            _write(d, FORGED)
            line = self._assert_held(d, *FORGED)
        self.assertIn("a builder ran on it, and the driver found nothing wrong in what that left, "
                      "but could not remove its record. Since then, ", line)
        self.assertNotIn("the driver died", line)
        self.assertNotIn("patch.diff", line)
        self._take_out(d, *FORGED)
        self.assertEqual(self._reads(), state.BUILT)

    @unittest.skipIf(_ROOT, "root writes a directory whatever its mode")
    def test_one_that_stays_for_a_reason_names_that_alone_and_not_what_do_copied_in(self) -> None:
        d, moved = self._bundle(), self.out / "moved"
        q, to = shlex.quote(str(d)), shlex.quote(str(moved))
        self._configure(builder=self._script(
            f"{BUILDS}mv {q} {to} && ln -s {to} {q}\n"
            f"chmod 500 {shlex.quote(str(self.results / RECORDS))}"))
        with self._records_shut():
            line = self._refused_do()
            self._clear()
            held = self._assert_held(d)
        self.assertEqual((d / "patch.diff").read_text("utf-8"), PATCH, "nothing was copied in")
        for said in (line, held):
            self.assertIn("the bundle itself is no longer the directory that stood there", said)
            self.assertIn(json.dumps(str(self._record())), said)
            self.assertNotIn("patch.diff", said)
        d.unlink()
        moved.rename(d)                                  # that puts right what is named
        self.assertEqual(self._reads(), state.BUILT)

    @unittest.skipIf(_ROOT, "root writes a directory whatever its mode")
    def test_what_a_re_run_does_is_said_after_that_the_record_has_to_go(self) -> None:
        d, at = self.results / "issue_7", shlex.quote(str(self.results / RECORDS))
        brief = shlex.quote(str(d / "brief.md"))
        for leaf, does, code, says in (
                ("builder", f"{BUILDS}echo x >> {brief}", "",
                 "a plain re-run builds on the bundle as it was before this Do, once the record "
                 "named here is gone."),
                ("builder", f'{BUILDS}ln -sf build-notes.md "$PDCA_DO_OUTPUT/patch.diff"', "",
                 "nothing was copied in. Every later command stops at the bundle: "),
                ("builder", BUILDS, COPIES_IN_AND_WAITS,
                 "Delete that file by hand. Move any Check or sign-off file out"),
                ("sizer", SIZES + _plants(d, {"patch.diff": FORGED_PATCH}), "",
                 "Delete that file by hand. A re-run spawns the sizer again")):
            with self.subTest(says=says), self._records_shut():
                self._afresh()
                before = _tree(self._bundle())
                self._configure(**{leaf: self._script(f"{does}\nchmod 500 {at}")})
                if code:
                    with self._live(*RUN, code=code):    # as what the builder left running can
                        _write(d, {"brief.md": "x\n"})
                    line = next(ln for ln in self._stderr().splitlines() if REFUSED in ln)
                else:
                    line = self._refused_do()
                self.assertIn("was judged, and nothing there is wrong", line)
                self.assertIn(says, line)
                self.assertEqual({n: b for n, b in _tree(d).items() if n in PLANTS or n in before},
                                 before)
                self.assertEqual(self._reads(), state.PLANNED)

    @unittest.skipIf(_ROOT, "root writes a directory whatever its mode")
    def test_both_records_of_a_bundle_that_is_a_link_to_another_are_named(self) -> None:
        d, at = self.results / "issue_7", shlex.quote(str(self.results / RECORDS))
        d.symlink_to(self._bundle("70").name)
        self._configure(sizer=self._script(f"{SIZES}chmod 500 {at}"))
        with self._records_shut():
            line = self._refused_do()
            self._clear()
            later = self._pdca(*RUN)
        both = [json.dumps(str(p)) for p in self._records()]
        self.assertEqual(len(both), 2)
        self.assertIn("nothing there is wrong, but the records ", line)
        self.assertIn("Delete those files by hand.", line)
        for record in both:
            self.assertIn(record, line)
            self.assertIn(record, later.stderr)
        self.assertEqual((self._ran(), self._reads()), (False, state.PLANNED))

    @unittest.skipIf(_ROOT, "root reads a directory whatever its mode")
    def test_a_do_knows_that_it_was_judged_where_its_record_cannot_be_read(self) -> None:
        d, at = self._bundle(), self.results / RECORDS
        self._configure(builder=self._script(f"{BUILDS}chmod 000 {shlex.quote(str(at))}"))
        with self._records_shut():
            line = self._refused_do()
            self._assert_only_the_directory_changed(self.said, (
                "its mode is 0000. No other bundle had a record there at launch. Every bundle "
                "reads HELD until the driver can look into it."))
            self.assertIn("What is there may not itself say that this was judged", line)
            self.assertIn(" — next: first delete ", self._next())
            self.assertIn(f"the bundle still reads {state.PLANNED}", self._next())
            self._clear()
            self.assertEqual(self._reads(), state.HELD)      # it cannot be told by which record
            at.chmod(0o500)
            self.assertEqual(self._reads(), state.PLANNED)
            later = self._pdca(*RUN)
            self.assertIn("a Do that was judged, with nothing found wrong, left", later.stderr)
        self.assertFalse((d / "patch.diff").exists())
        self._builds()

    def test_where_something_else_stands_in_its_place_its_line_says_that_too(self) -> None:
        d, at = self._bundle(), shlex.quote(str(self.results / RECORDS))
        self._configure(builder=self._script(
            f"{BUILDS}record=$(ls {at}/*.json); rm \"$record\"; mkdir \"$record\""))
        line = self._refused_do()
        self.assertIn(f"{json.dumps(str(self._record()))} could not be removed", line)
        self.assertIn("Delete that file by hand. What is there may not itself say that this was "
                      "judged", line)
        self._clear()
        self.assertNotIn("patch.diff", self._assert_held(d))
        self._record().rmdir()
        self.assertEqual(self._reads(), state.BUILT)

    @unittest.skipIf(_ROOT, "root writes a directory whatever its mode")
    def test_beside_the_record_of_a_killed_beat_neither_is_said_of_both(self) -> None:
        """A command for several bundles names all that are in its way on one line."""
        briefs, at = self.tmp / "briefs", shlex.quote(str(self.results / RECORDS))
        briefs.mkdir()
        _write(briefs, {"7.md": BRIEF, "8.md": BRIEF})
        both = [self._bundle(i, target=t) for i, t in (("7", "org/repo @ main"), ("8", ""))]
        self._configure(row=self._script(waits=True))
        self._killed("gates", "8")
        self._configure(builder=self._script(f"{BUILDS}chmod 500 {at}"))
        with self._records_shut():
            self._refused_do()
            for d in both:
                shutil.rmtree(d)                         # so the command is to make them again
            got = self._pdca("flow", "7", "8", "--from-briefs", str(briefs), "--no-publish")
            self.assertEqual((got.returncode, [d.exists() for d in both]), (1, [False] * 2),
                             got.stderr)
            said = [ln for ln in got.stderr.splitlines() if RECORDS in ln]
            self.assertEqual(len(said), 1, got.stderr)
            self.assertIn("issue_7, issue_8 — a beat left the record ", said[0])
            for record in self._records():
                self.assertIn(json.dumps(str(record)), said[0])

    def test_a_do_that_a_flow_stopped_too_goes_by_its_record(self) -> None:
        """The run's own hold ends with the run, and the record does not."""
        for planted in (FORGED, {}):
            with self.subTest(left_a_record=bool(planted)):
                self._afresh()
                d, other = self._bundle(), self._bundle("8", target="")
                self._configure(builder=self._script(
                    BUILDS + _plants(d, planted) + _plants(other, {"notes.json": "{}\n"})))
                self._refused_do("flow", "7", "--no-publish")
                self.assertIn("issue_7 is not driven again in this run", self.said)
                self.assertEqual("alone does not help" in self._next(), bool(planted))
                self.assertEqual("(#1127)" in self._next(), not planted)
                self._clear()
                if planted:
                    self.assertIn(json.dumps(str(self._record())), self._next())
                    self._assert_held(d, *planted)
                else:
                    self.assertEqual((self._reads(), self._records()), (state.PLANNED, []))
                self.assertEqual(self._reads("8"), state.PLANNED)    # it does not spread


class AnotherBundlesRecord(_DoCase):
    """(e) What an unconfined builder's Do makes of the records beside its bundle."""

    def _beside(self) -> tuple[Path, Path]:
        """Planned bundle 7, and the record of a killed gate run on bundle 8 beside it, which
        holds that one."""
        self._bundle()
        other = self._bundle("8", target="")
        self._configure(row=self._script(_plants(other, FORGED), waits=True))
        self._killed("gates", "8")
        self.assertEqual(self._reads("8"), state.HELD)
        return other, self._record()

    def test_a_do_is_refused_when_it_appears_changes_or_goes(self) -> None:
        for does, of, how in (("rm {at}", ".json", "is gone"),
                              ("echo >> {at}", ".json", "changed"),
                              ("mv {kept} {at}", ".json", "was made"),
                              ("rm {at}", ".lock", "is gone")):
            with self.subTest(its=of, which=how):
                self._afresh()
                other, record = self._beside()
                kept, at = self.out / "kept", record.with_suffix(of)
                if how == "was made":
                    record.rename(kept)
                self._configure(builder=self._script(BUILDS + does.format(
                    at=shlex.quote(str(at)), kept=shlex.quote(str(kept)))))
                line = self._refused_do()
                named = [ln for ln in self.said.splitlines()
                         if f"{json.dumps(str(at))} {how}" in ln]
                self.assertEqual(len(named), 1, self.said)
                self.assertIn("the record of a beat on issue_8 changed", named[0])
                self.assertIn(json.dumps(str(at)), line)
                self.assertIn("the record of a beat on another bundle", line)
                self.assertNotIn("itself changed", self.said)
                # The bundle itself did not change, and this Do's own record is no finding.
                self.assertNotIn(json.dumps(str(other)), self.said)
                self.assertNotIn(f"{RECORDS}/issue_7", self.said)
                self.assertFalse((self.results / "issue_7" / "patch.diff").exists())
                self.assertEqual(self._reads(), state.PLANNED)
                self.assertEqual([r for r in self._records() if r != record], [])

    def test_what_only_tells_of_one_refuses_it_too(self) -> None:
        """A lock made meanwhile: that beat has ended, or its record is still to come. And a
        record that is just being written, or is of a bundle with too long a name, does not say
        whose it is, so a flow holds every bundle."""
        untold = "another bundle, which its name does not tell,"
        for name, of in ((f"issue_8-{hashlib.sha256(b'issue_8').hexdigest()[:12]}.lock", "issue_8"),
                         (".writing-x", untold), (f"{'x' * 100}-{'0' * 12}.json", untold)):
            with self.subTest(appears=name):
                self._afresh()
                for iid in ("7", "8", "9"):
                    self._bundle(iid)
                self._configure(builder=self._builds_but_in_seven(
                    f"echo > {shlex.quote(str(self.results / RECORDS))}/{name}"))
                got = self._pdca("flow", "7", "8", "9", "--no-publish")
                self.assertIn(f"the record of a beat on {of} changed: ", got.stderr)
                self.assertIn(name, next(ln for ln in got.stderr.splitlines() if REFUSED in ln))
                self.assertNotIn("itself changed", got.stderr)
                self.assertIn("flow: issue_8 held — ", got.stderr)
                self.assertEqual("flow: issue_9 held — " in got.stderr, of == untold)
                self.assertEqual(self._reads(), state.PLANNED)

    def test_a_flow_holds_the_bundle_whose_record_went(self) -> None:
        """Its own files are no evidence, and nothing on disk says so any more. No third bundle
        is held with it, also where all that lies there went, or went out of sight."""
        at = shlex.quote(str(self.results / RECORDS))
        for does, how, ran in ((f"rm -f {at}/issue_8-*.json", "is gone", 2),
                               (f"rm -r {at}", "is gone", 2),
                               *([] if _ROOT else [         # root reads it whatever its mode
                                   (f"chmod {mode} {at}", "can no longer be seen there", 1)
                                   for mode in ("000", "300")])):
            with self.subTest(does=does), self._records_shut():
                self._afresh()
                other, record = self._beside()
                self._bundle("9")
                for n in FORGED:
                    (other / n).unlink()                 # so only the record is there of it
                self.assertEqual(self._reads("8"), state.PLANNED)
                self._configure(builder=self._builds_but_in_seven(does))
                got = self._pdca("flow", "7", "8", "9", "--no-publish")
                self.assertNotEqual(got.returncode, 0)
                self.assertIn("the record of a beat on issue_8 changed: "
                              f"{json.dumps(str(record))} {how}", got.stderr)
                self.assertIn("issue_8 held — named by issue_7's Do, as the record of a beat on it "
                              "changed while its builder ran unconfined", got.stderr)
                self.assertIn("named the record of a beat on issue_8 as changed", got.stderr)
                for untrue in ("issue_9 held", "not checked", "could not check",
                               "No other bundle"):
                    self.assertNotIn(untrue, got.stderr)
                # The third is built, but where the directory is closed, so none can be told.
                self.assertEqual((self.out / "ran").read_text("utf-8").count("\n"), ran,
                                 got.stderr)

    def test_its_own_is_no_finding(self) -> None:
        for leftover in (False, True):
            with self.subTest(it_takes_the_place_of_a_leftover=leftover):
                self._afresh()
                _, record = self._beside()               # which stays as it is
                kept = record.read_bytes()
                if leftover:
                    self._configure(builder=self._script(waits=True))
                    self._killed(*RUN)
                    self.assertEqual(len(self._records()), 2)
                self._configure(builder=self._script(BUILDS))
                got = self._pdca(*RUN)
                self.assertIn("ran unconfined", got.stderr)
                self.assertEqual((got.returncode, self._reads()), (0, state.AWAITING_SIGNOFF),
                                 got.stderr)
                self.assertNotIn(RECORDS, got.stderr)
                self.assertEqual((self._records(), record.read_bytes()), ([record], kept))


class OnlyTheirDirectory(_DoCase):
    """(e) What such a builder does to the directory of the records, and to no record of another
    bundle's: the Do is refused, but for that, and it is laid at no other bundle's door."""

    def test_the_line_says_what_became_of_it_and_once_put_right_the_next_do_builds(self) -> None:
        at, aside = self.results / RECORDS, self.out / "aside"
        q, to = shlex.quote(str(at)), shlex.quote(str(aside))
        no_record = "files there that are no record differ: "
        for does, how, reads, right in (
                (f"chmod 700 {q}", "its mode was {was} and is 0700.", state.PLANNED, None),
                *([] if _ROOT else [                     # root reads it whatever its mode
                    (f"chmod {mode} {q}", f"its mode was {{was}} and is 0{mode}. No other bundle "
                     "had a record there at launch. Every bundle reads HELD until the driver can "
                     "look into it.", state.HELD, self._open_records)
                    for mode in ("600", "300")]),
                (f"rm -r {q}", "it is gone. No other bundle had a record there at launch.",
                 state.PLANNED, None),
                (f"mv {q} {to}; mkdir {q}", "another directory stands in its place; "
                 f'{no_record}"LOCK" is gone.', state.PLANNED, None),
                (f"mv {q} {to}; ln -s {to} {q}", "a symbolic link stands in its place. No other "
                 "bundle had a record there at launch. Make ", state.PLANNED, at.unlink),
                (f"rm -r {q}; echo > {q}", "what stands in its place is no directory. No other "
                 "bundle had a record there at launch. Every bundle reads HELD until",
                 state.HELD, at.unlink),
                (f"rm {q}/*.lock", f'{no_record}"LOCK" is gone. No other bundle\'s record there '
                 "differs from launch.", state.PLANNED, None),
                (f"echo > {q}/x.json", f'{no_record}"x.json" was made. No other bundle\'s record '
                 "there differs from launch.", state.PLANNED, (at / "x.json").unlink),
                (f"mkdir {q}/x; mv {q}/issue_9-* {q}/x", f'{no_record}"LOCK" is gone, "x" was '
                 'made, "x/LOCK" was made. No other', state.PLANNED, None),
                (f"for n in 1 2 3 4 5 6 7; do echo > {q}/$n; done", f'{no_record}"1" was made, '
                 '"2" was made, "3" was made, "4" was made, "5" was made and 2 more. ',
                 state.PLANNED, None)):
            with self.subTest(does=does), self._records_shut():
                self._afresh()
                shutil.rmtree(aside, ignore_errors=True)
                lock = self._in_use()
                d = self._bundle()
                self._configure(builder=self._script(BUILDS + does))
                line = self._refused_do()
                self._assert_only_the_directory_changed(self.said, how.replace("LOCK", lock))
                self.assertIn(f"{REFUSED}{json.dumps(str(at))} — the directory in which beats keep "
                              "their records — itself changed ", line)
                self.assertIn("the driver has to be able to read and write there before a re-run",
                              line)
                self.assertFalse((d / "patch.diff").exists())
                self.assertEqual(self._reads(), reads)
                if right:
                    right()
                self._builds()

    @unittest.skipIf(_ROOT, "root writes a directory whatever its mode")
    def test_so_it_is_where_the_do_s_own_sizer_pass_made_it(self) -> None:
        """There was none when the command began, so this is any first Do with a sizer."""
        d, at = self._bundle(), shlex.quote(str(self.results / RECORDS))
        self._configure(sizer=self._script(SIZES),
                        builder=self._script(f"{BUILDS}chmod 500 {at}"))
        with self._records_shut():
            line = self._refused_do()
            self.assertTrue((d / "sizing.json").exists(), "no sizer ran")
            self._assert_only_the_directory_changed(self.said, "its mode was {was} and is 0500.")
            self.assertIn(f"but the record {json.dumps(str(self._record()))} could not be removed",
                          line)
            self.assertFalse((d / "patch.diff").exists())
            self.assertEqual(self._reads(), state.PLANNED)
        self._record().unlink()                          # as that line says
        self._builds()

    def test_the_digests_of_another_bundle_are_that_bundle_s(self) -> None:
        """Without them that bundle reads as its files say, so taking them away is named (#1289)."""
        self._bundle("9", built=True, target="")
        self._configure(row=self._script())
        self.assertEqual(self._pdca("gates", "9").returncode, 0)
        self._clear()
        d = self._bundle()
        at = shlex.quote(str(self.results / RECORDS))
        self._configure(builder=self._script(f"{BUILDS}rm {at}/issue_9-*.seal"))
        line = self._refused_do()
        self.assertIn("issue_9", line)
        self.assertNotIn("itself changed", self.said)
        self.assertFalse((d / "patch.diff").exists())

    def test_no_retry_is_started_in_it(self) -> None:
        self._in_use()
        self._bundle()
        at = shlex.quote(str(self.results / RECORDS))
        self._configure(builder=self._script(f"echo at work; chmod 700 {at}; exit 3"))
        line = self._refused_do(code=RETRIES_AT_ONCE)
        self._assert_only_the_directory_changed(self.said, "its mode was {was} and is 0700.")
        self.assertIn("so attempt 2 was not started and nothing was copied in", line)
        self.assertEqual((self.out / "ran").read_text("utf-8").count("\n"), 1, self.said)
        self._builds()

    def test_a_flow_holds_no_other_bundle_for_it(self) -> None:
        """It drives the others on. Where nothing can be written there any more, their own Do is
        refused for that, and says so."""
        at = self.results / RECORDS
        q = shlex.quote(str(at))
        for does, how, reads in (
                *([] if _ROOT else [                     # root writes there whatever its mode
                    (f"chmod 500 {q}", "its mode was {was} and is 0500.", state.PLANNED)]),
                (f"chmod 700 {q}", "its mode was {was} and is 0700.", state.COMPLETE),
                (f"rm -r {q}", "it is gone.", state.COMPLETE),
                (f"echo > {q}/stray", "files there that are no record differ: ", state.COMPLETE)):
            with self.subTest(does=does), self._records_shut():
                self._afresh()
                self._in_use()
                for iid in ("7", "8"):
                    self._bundle(iid)
                self._configure(builder=self._builds_but_in_seven(does))
                got = self._pdca("flow", "7", "8", "--no-publish")
                self.assertEqual(got.returncode, 1, got.stderr)
                self._assert_only_the_directory_changed(got.stderr, how)
                self.assertNotIn("issue_8 held", got.stderr)
                stops = [ln for ln in got.stderr.splitlines() if "is not driven again" in ln]
                self.assertEqual(len(stops), 1, got.stderr)
                self.assertIn(f"flow: issue_7 is not driven again in this run — its Do, whose "
                              f"builder ran unconfined, named {at}, the directory in which beats "
                              "keep their records, as changed, and was refused", stops[0])
                # The builder of 7 ran once, and that of 8 where its record could be written.
                built = reads == state.COMPLETE
                self.assertEqual((self.out / "ran").read_text("utf-8").count("\n"), 1 + built,
                                 got.stderr)
                self.assertEqual((self._reads(), self._reads("8")), (state.PLANNED, reads))
                self.assertEqual("issue_8 — Do refused: the builder was not started: what the "
                                 "bundle held before it could not be recorded" in got.stderr,
                                 not built)

    def test_what_else_keeps_the_driver_from_looking_into_it_is_no_change_to_it(self) -> None:
        """An error that says nothing of its mode: then the bundle root was not checked. And one
        that cannot be listed before the builder starts, as another Do's can leave it: what is in
        it could change unseen, so none is started."""
        d, at = self._bundle(), self.results / RECORDS
        at.mkdir()
        watch, scandir, said = leaves._sibling_take(self.results, d), os.scandir, io.StringIO()

        def fails(p):
            if Path(p) == at:
                raise OSError(errno.EIO, os.strerror(errno.EIO), str(p))
            return scandir(p)

        with mock.patch.object(os, "scandir", fails), contextlib.redirect_stderr(said):
            self.assertEqual(leaves._siblings_changed(d, watch), [self.results])
        self.assertIn("was not checked for what this unconfined builder changed", said.getvalue())
        if not _ROOT:                                    # root lists it whatever its mode
            with self._records_shut():
                at.chmod(0o300)
                with self.assertRaisesRegex(leaves._Unwalked, "make it listable"):
                    leaves._sibling_take(self.results, d)


class ADoThatEnds(_DoCase):
    """(f), and the windows a Do has."""

    def test_normally_leaves_no_record(self) -> None:
        self._bundle()
        self._configure(sizer=self._script(SIZES), builder=self._script(BUILDS))
        got = self._pdca(*RUN)
        self.assertEqual((got.returncode, self._reads()), (0, state.AWAITING_SIGNOFF), got.stderr)
        self.assertTrue((self.results / RECORDS).is_dir(), "no window was ever recorded")
        self.assertEqual(self._records(), [])

    def test_one_that_still_runs_is_no_hold(self) -> None:
        for leaf in ("builder", "sizer"):
            with self.subTest(runs=leaf):
                self._afresh()
                d = self._bundle()
                self._configure(**{"builder": self._script(BUILDS), leaf: self._script(
                    BUILDS * (leaf == "builder") + _plants(d, {TEST_FILE: "pass\n"}),
                    waits=True)})
                with self._live(*RUN):
                    self._record()
                    self.assertTrue((d / TEST_FILE).exists())
                    self.assertEqual(self._reads(), state.PLANNED)
                self.assertEqual(self._records(), [], self._stderr())

    def test_an_interrupted_one_that_is_undone_leaves_none(self) -> None:
        d = self.results / "issue_7"
        for leaf in ("builder", "sizer"):
            for plants in ({"brief.md": "x\n", "patch.diff": FORGED_PATCH}, {}):
                with self.subTest(interrupted_in_the=leaf, planted=bool(plants)):
                    self._afresh()
                    before = _tree(self._bundle())
                    self._configure(**{leaf: self._script(_plants(d, plants), waits=True)})
                    said = self._interrupted(*RUN)
                    self.assertEqual((self._reads(), self._records()), (state.PLANNED, []), said)
                    self.assertEqual({n: b for n, b in _tree(d).items() if n in PLANTS
                                      or n in before}, before)

    def test_an_interrupted_one_that_is_not_all_undone_keeps_it(self) -> None:
        d = self._bundle()
        self._configure(builder=self._script(_plants(d, FORGED), waits=True))
        self._interrupted(*RUN)
        self._assert_held(d, *FORGED)

    def test_a_retry_runs_in_the_window_of_the_first_attempt(self) -> None:
        self._bundle()
        q = shlex.quote
        records = f"{q(str(self.results / RECORDS))}/*.json"
        self._configure(builder=self._script(
            f"cp {records} {q(str(self.out))}/attempt-$$\n"
            f"if mkdir {q(str(self.out / 'once'))} 2>/dev/null; then exit 1; fi\n{BUILDS}"))
        got = self._pdca(*RUN, code=RETRIES_AT_ONCE)
        self.assertEqual((got.returncode, self._reads(), self._records()),
                         (0, state.AWAITING_SIGNOFF, []), got.stderr)
        seen = [p.read_bytes() for p in self.out.glob("attempt-*")]
        self.assertEqual(len(seen), 2, "want what stood there for each of two attempts")
        self.assertEqual(seen[0], seen[1])

    def _fails_once(self, first: str, then: str, **kw) -> str:
        """A builder whose first attempt does ``first`` and fails, and whose retry does ``then``."""
        return self._script(f"if mkdir {shlex.quote(str(self.out / 'once'))} 2>/dev/null; then\n"
                            f"{first}\nexit 1\nfi\n{then}", **kw)

    def test_a_record_the_first_attempt_took_away_stands_again_for_the_retry(self) -> None:
        """So a driver killed while the retry runs leaves a bundle that is held."""
        records = f"{shlex.quote(str(self.results / RECORDS))}/*.json"
        for does in (f"rm {records}", f"for r in {records}; do echo '{{}}' > $r; done"):
            with self.subTest(first_attempt=does.split()[0]):
                self._afresh()
                d = self._bundle()
                self._configure(builder=self._fails_once(does, _plants(d, PLANTS), waits=True))
                self._killed(*RUN, code=RETRIES_AT_ONCE)
                self.assertTrue((d / "SUMMARY.md").exists(), "the retry did not run")
                self._assert_held(d, *FORGED)

    @unittest.skipIf(_ROOT, "root writes a directory whatever its mode")
    def test_no_retry_is_started_where_it_cannot_be_written_again(self) -> None:
        self._bundle()
        at = shlex.quote(str(self.results / RECORDS))
        self._configure(builder=self._fails_once(f"rm {at}/*.json; chmod 500 {at}", BUILDS))
        with self._records_shut():
            line = self._refused_do(code=RETRIES_AT_ONCE)
        self.assertIn("was changed or taken away while", line)
        self.assertEqual((self.out / "ran").read_text("utf-8").count("\n"), 1, self.said)
        self.assertFalse((self.results / "issue_7" / "patch.diff").exists(), self.said)

    def test_each_sizer_pass_has_a_window_and_then_the_builder(self) -> None:
        d = self._bundle()

        def notes(name: str) -> str:
            return (f"cp {shlex.quote(str(self.results / RECORDS))}/*.json "
                    f"{shlex.quote(str(self.out / name))}\n")

        self._configure(
            sizer=self._script(notes("1") + SIZES.replace("high", "low")),
            builder=self._script(notes("3") + BUILDS),
            extra='[[leaves.sizer_escalation]]\non_confidence = ["low"]\nargv = ["sh", '
                  + json.dumps(self._script(notes("2") + SIZES)) + "]")
        got = self._pdca(*RUN)
        self.assertEqual((got.returncode, self._reads(), self._records()),
                         (0, state.AWAITING_SIGNOFF, []), got.stderr)
        self.assertEqual([n for n in "123" if (self.out / n).exists()], ["1", "2", "3"])
        seen = [json.loads((self.out / n).read_text("utf-8")) for n in "123"]
        self.assertEqual([r["window"] for r in seen], ["sizer", "sizer", "do"])
        self.assertEqual(len({r["token"] for r in seen}), 3)
        self.assertEqual(json.loads((d / "sizing.json").read_text("utf-8"))["confidence"], "high")

    def test_a_clean_sizer_leaves_none_when_no_builder_follows(self) -> None:
        self._bundle()
        self.primary.rename(self.tmp / "aside")          # no tree to edit
        self._configure(sizer=self._script(SIZES), builder=self._script(BUILDS))
        self._refused_do()
        self.assertEqual((self.out / "ran").read_text("utf-8").count("\n"), 1, "one leaf ran")
        self.assertTrue((self.results / RECORDS).is_dir(), "no window was ever recorded")
        self.assertEqual((self._reads(), self._records()), (state.PLANNED, []))

    def test_a_stub_has_no_window(self) -> None:
        self._bundle(target="")
        self._configure(driver='size_guard = "warn"\n')
        self.assertEqual(self._pdca(*RUN).returncode, 0)
        self.assertTrue((self.results / "issue_7" / "sizing.json").exists(), "no sizer ran")
        self.assertFalse((self.results / RECORDS).exists())
        self.assertEqual(self._reads(), state.AWAITING_SIGNOFF)

    def test_one_that_cannot_be_recorded_starts_nothing(self) -> None:
        self._bundle()
        for leaf, says in (("builder", "the builder was not started"),
                           ("sizer", "neither the sizer nor the builder was started")):
            with self.subTest(leaf=leaf):
                self._clear()
                records = self.results / RECORDS
                self._configure(**{leaf: self._script("exit 1")})
                records.mkdir(exist_ok=True)
                # A lock that is no file: no window can be opened.
                stem = f"issue_7-{hashlib.sha256(b'issue_7').hexdigest()[:12]}"
                (records / f"{stem}.lock").mkdir(exist_ok=True)
                line = self._refused_do()
                self.assertFalse(self._ran(), f"the {leaf} was started unrecorded")
                self.assertIn(says, line)
                self.assertIn("could not be recorded", line)
                self.assertIn(RECORDS, line)
                self.assertEqual((self._reads(), self._records()), (state.PLANNED, []))


class WhatTheNextDoDoes(_DoCase):
    """A leftover record that holds nothing stays until the new Do's own takes its place."""

    def test_what_is_planted_while_it_builds_its_tree_is_seen(self) -> None:
        for leaf, args in (("builder", RUN), ("row", ("gates", "7"))):
            with self.subTest(left_running=leaf):
                self._afresh()
                d = self._bundle()
                self._configure(**{leaf: self._script(waits=True, after=_plants(d, FORGED))})
                with self._orphaned(*args):
                    (self.out / "ran").unlink()
                    self._configure(builder=self._script(BUILDS))
                    self._git_lets_go()                  # so once the re-run builds its tree
                    line = self._refused_do()
                    self.assertFalse(self._ran(), "a builder was started over what was planted")
                self.assertIn("the builder was not started: issue_7 is held", line)
                self._assert_held(d, *FORGED)

    def test_one_refused_before_its_builder_starts_leaves_it(self) -> None:
        tool = '[[doctor.checks]]\nid = "sometool"\ncmd = "true"\nhint = "x"\nlevel = "WARN"'
        d = self._bundle(brief="- **External dependencies:** `sometool`\n")
        self._configure(builder=self._script(waits=True, after=_plants(d, FORGED)), extra=tool)
        with self._orphaned(*RUN):
            (self.out / "ran").unlink()
            self._configure(builder=self._script(BUILDS))    # that tool is on no row now
            self.assertEqual(self._pdca(*RUN).returncode, 1)
            self.assertEqual((self._reads(), len(self._records())), (state.PLANNED, 1))
            self._configure(builder=self._script(BUILDS), extra=tool)
            self.primary.rename(self.tmp / "aside")          # and now no tree to edit
            self.assertNotEqual(self._pdca(*RUN).returncode, 0)
            self.assertEqual((self._reads(), len(self._records())), (state.PLANNED, 1))
            self.assertFalse(self._ran(), "the fixture let the builder start")
        self._assert_held(d, *FORGED)

    def test_what_it_writes_itself_on_the_way_is_not_held_against_it(self) -> None:
        for leaf, args in (("builder", RUN), ("sizer", RUN), ("row", ("gates", "7"))):
            with self.subTest(killed_in_the=leaf):
                self._afresh()
                d = self._bundle()
                self._configure(**{leaf: self._script(waits=True)})
                self._killed(*args)
                # The verdict of a stub: it has no window either, and is written all the same.
                self._configure(builder=self._script(BUILDS), driver='size_guard = "warn"\n')
                with self._no_tree():
                    self.assertNotEqual(self._pdca(*RUN).returncode, 0)
                self.assertFalse(self._ran(), "the fixture let the builder start")
                self.assertTrue((d / "build.error.log").exists() and (d / "sizing.json").exists(),
                                "the driver wrote nothing")
                self.assertEqual((self._reads(), len(self._records())), (state.PLANNED, 1))
                self._builds()

    @contextlib.contextmanager
    def _no_tree(self):
        """In here a Do can build no tree: the base is neither at the origin nor known."""
        git, main = ["git", "-C", str(self.primary)], "refs/remotes/origin/main"
        at = sp.run([*git, "rev-parse", main], check=True, capture_output=True,
                    text=True).stdout.strip()
        gone = self.origin.rename(self.tmp / "gone.git")
        sp.run([*git, "update-ref", "-d", main], check=True)
        try:
            yield
        finally:
            gone.rename(self.origin)
            sp.run([*git, "update-ref", main, at], check=True)

    def test_a_stub_that_follows_leaves_none(self) -> None:
        self._bundle(target="org/repo @ main")
        self._configure(builder=self._script(waits=True))
        self._killed(*RUN)
        self._record()
        self._configure(driver='size_guard = "warn"\n')
        got = self._pdca(*RUN)
        self.assertEqual((got.returncode, self._reads(), self._records()),
                         (0, state.AWAITING_SIGNOFF, []), got.stderr)

    def test_a_gate_run_s_of_the_version_before_is_read_too(self) -> None:
        """It says neither what may go nor whether it was judged."""
        d = self._bundle()
        self._configure(row=self._script(waits=True))
        self._killed("gates", "7")
        said = json.loads(self._record().read_bytes())
        self._record().write_text(json.dumps(
            {k: v for k, v in said.items() if k not in ("may_go", "judged")}), encoding="utf-8")
        self.assertEqual(self._reads(), state.PLANNED)
        _write(d, FORGED)
        self.assertIn("gate rows ran on it, and the driver died", self._assert_held(d, *FORGED))
        self._take_out(d, *FORGED)
        self._builds()

    def test_a_gate_run_that_follows_replaces_it(self) -> None:
        self._bundle()
        self._configure(builder=self._script(waits=True))
        self._killed(*RUN)
        self._record()
        self._configure(row=self._script())
        self.assertEqual(self._pdca("gates", "7").returncode, 0)
        self.assertEqual(self._records(), [])


if __name__ == "__main__":
    unittest.main()
