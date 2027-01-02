"""Evidence written after the driver's last comparison holds its bundle (issue #1289; stdlib
unittest).

The driver compares a bundle before and after each process that can write there. One that outlives
the last comparison was not seen any more: what it then wrote read as the bundle's state. The
driver now keeps digests of the evidence it wrote or took in, beside the bundle. Each route is
walked here by real processes: the driver is the real CLI, and what writes late is a process of
its own, which really outlives the run.

  (a) a gate row's process that escaped the sweep, by forking twice into a session of its own;
  (b) the same from a sign-off session, which writes §9;
  (c) an ordinary row whose driver was killed (SIGKILL), once a re-run has compared and gone on;
  (d) such a row that changes `patch.diff` after a `publish --no-pr` that worked;
  (e) what the operator does needs no extra step: §6 ticks and notes, a revised brief, a file
      taken away; nor does a bundle with no digests, or a driver killed in its own write;
  (f) the two ways out, and that nothing but the operator takes a planted file in.

The instance and the drivers are those of `test_unfinished_gate_run` (`_Case`) and
`test_unfinished_commands` (`_Commands`). Only what exists without the change is imported, so
without it these fail on their own assertions.

Run from the template root:  PYTHONPATH=src python -m unittest tests.test_late_evidence_writes
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import sys
import time
import unittest
from pathlib import Path

from pdca_harness import signoff, state
from tests.test_unfinished_commands import _Commands
from tests.test_unfinished_gate_run import (_plants, _tick, _tree, _write, ACCEPTED, FORGED_PATCH,
                                            GATES_PASS, PATIENCE, RECORDS)
from tests.test_unfinished_do import BUILDS

SUMMARY = "SUMMARY.md"
#: A process that leaves its parent's group and session, and is nobody's child any more. It says
#: that it runs, waits until the test lets it go (not for good), and runs the script it is given.
ESCAPES = """
import os, subprocess, sys, time
from pathlib import Path
marks = Path(sys.argv[1])
mine = marks / f"late-{os.getpid()}"       # a session can be started more than once
mine.touch()
if os.fork():
    os.wait()
    while not (marks / "ready").exists():
        time.sleep(0.02)
    os._exit(0)
os.setsid()
if os.fork():
    os._exit(0)
os.setpgid(0, 0)
null = os.open(os.devnull, os.O_RDWR)
for fd in (0, 1, 2):
    os.dup2(null, fd)
(marks / "ready").touch()
end = time.monotonic() + 180
while not (marks / "go").exists() and time.monotonic() < end:
    time.sleep(0.02)
subprocess.run(["sh", sys.argv[2]])
mine.unlink()
"""
#: `pdca`, killed in the middle of its own write of SUMMARY.md, or right after it.
DIES_IN_ITS_WRITE = """
import os, signal, sys
from pathlib import Path
from pdca_harness import cli
write = Path.write_text

def write_text(p, text, **kw):
    if p.name != "SUMMARY.md":
        return write(p, text, **kw)
    if {after}:
        write(p, text, **kw)
    os.kill(os.getpid(), signal.SIGKILL)

Path.write_text = write_text
sys.exit(cli.main(sys.argv[1:]))
"""

#: `pdca`, killed as it has written a window's record, before it has noted that window's digests.
DIES_BEFORE_ITS_DIGESTS = """
import os, signal, sys
from pdca_harness import cli, evidence
evidence.begin = lambda *args: os.kill(os.getpid(), signal.SIGKILL)
sys.exit(cli.main(sys.argv[1:]))
"""
#: `pdca`, but once it has read back what a builder made, before it notes the digest of that, a
#: process the builder left changes it.
CHANGED_AFTER_THE_READ_BACK = """
import sys
from pdca_harness import cli, evidence
accept = evidence.accept

def late(d, name, *args):
    (d / name).write_text("planted")
    accept(d, name, *args)

evidence.accept = late
sys.exit(cli.main(sys.argv[1:]))
"""

#: `pdca`, but as an iterate archives the patch, a process puts it back at once; and killed then,
#: or not.
PUT_BACK_AS_IT_IS_ARCHIVED = """
import os, signal, sys
from pathlib import Path
from pdca_harness import cli
rename = Path.rename

def late(src, to):
    text = src.read_bytes() if src.name == "patch.diff" else None
    done = rename(src, to)
    if text is not None:
        src.write_bytes(text)
        if {killed}:
            os.kill(os.getpid(), signal.SIGKILL)
    return done

Path.rename = late
sys.exit(cli.main(sys.argv[1:]))
"""
#: `pdca`, but no gate result can be put in its place.
NO_GATE_RESULT = """
import os, sys
from pdca_harness import cli
replace = os.replace

def fails(src, to, **kw):
    if str(to).endswith("check-gates.json"):
        raise OSError(28, "No space left on device")
    return replace(src, to, **kw)

os.replace = fails
sys.exit(cli.main(sys.argv[1:]))
"""


def _signed(d: Path) -> str:
    """Bundle ``d``'s own SUMMARY.md with an accept in §9 and §6 ticked, as a forger would."""
    text = (d / SUMMARY).read_text(encoding="utf-8")
    return text.replace("- Outcome:", "- Outcome: accepted").replace("- [ ]", "- [x]")


class _Late(_Commands):
    def _escaping(self, does: str) -> str:
        """The body of a script that leaves a process behind, which does ``does`` once let go."""
        late, runs = self.out / "late.sh", self.out / "escapes.py"
        late.write_text(does, encoding="utf-8")
        runs.write_text(ESCAPES, encoding="utf-8")
        return " ".join(map(shlex.quote, (sys.executable, str(runs), str(self.out), str(late))))

    def _writes_now(self) -> None:
        """Let what was left behind write, and wait until all of it has."""
        self.assertTrue(list(self.out.glob("late-*")), "the fixture left nothing running")
        (self.out / "go").touch()
        end = time.monotonic() + PATIENCE
        while left := list(self.out.glob("late-*")):
            self.assertLess(time.monotonic(), end, left)
            time.sleep(0.02)
        self._clear()

    def _assert_refused(self, d: Path, *names: str, by: tuple[str, ...] = ("run",)) -> Path:
        """In new processes ``d`` reads HELD, and each command of ``by`` refuses it in one line that
        names ``names`` and the one file to delete, which is returned; nothing in it changes."""
        before = _tree(d)
        self.assertEqual(self._reads(), state.HELD)
        for command in by:
            got = self._pdca(command, "7", *(("--accept",) if command == "signoff" else ()))
            self.assertNotEqual(got.returncode, 0, got.stderr)
            said = [ln for ln in got.stderr.splitlines() if "issue_7 is held" in ln]
            self.assertEqual(len(said), 1, got.stderr)
            for name in names:
                self.assertIn(json.dumps(name), said[0])
        self.assertEqual(_tree(d), before)
        seal = self._seal()
        self.assertIn(json.dumps(str(seal)), said[0])
        return seal

    def _seal(self) -> Path:
        found, = (self.results / RECORDS).glob("issue_7-*.seal")
        return found


@unittest.skipUnless(hasattr(os, "fork"), "needs a host with fork")
class WhatOutlivesTheRun(_Late):
    """(a), (b)"""

    def test_an_accept_by_a_process_that_escaped_the_sweep_is_refused(self) -> None:
        for command, reads in (("gates", state.CHECKED), ("run", state.AWAITING_SIGNOFF)):
            with self.subTest(after=command):
                self._afresh()
                d = self._bundle(built=True)
                self._configure(row=self._script(self._escaping(_plants(d, {SUMMARY: ACCEPTED}))))
                got = self._pdca(command, "7")
                self.assertEqual((got.returncode, self._reads()), (0, reads), got.stderr)
                self._configure(row=self._script())
                self._writes_now()
                self._assert_refused(d, SUMMARY, by=("run", "gates", "flow", "signoff", "publish"))

    def test_so_is_a_change_to_what_was_checked_or_to_the_result(self) -> None:
        for name, text in (("patch.diff", FORGED_PATCH), ("check-gates.json", GATES_PASS),
                           ("close-disposition", "wontfix\n")):
            with self.subTest(name=name):
                self._afresh()
                d = self._bundle(built=True)
                self._configure(row=self._script(self._escaping(_plants(d, {name: text}))))
                self.assertEqual(self._pdca("run", "7").returncode, 0)
                self._configure()
                self._writes_now()
                self._assert_refused(d, name)

    def test_an_accept_by_a_process_a_sign_off_session_left_is_refused(self) -> None:
        d = self._reach(state.AWAITING_SIGNOFF)
        self._configure(signoff=self._script(
            self._escaping(_plants(d, {SUMMARY: _signed(d)}))))
        self._pdca("flow", "7", "--no-publish")          # the session decided nothing
        self.assertEqual(self._reads(), state.AWAITING_SIGNOFF)
        self._configure()
        self._writes_now()
        self._assert_refused(d, SUMMARY, by=("run", "flow", "signoff", "publish"))

    def test_nor_does_one_undo_what_the_operator_decided(self) -> None:
        """An iterate that was recorded, written over by an accept."""
        d = self._reach(state.AWAITING_SIGNOFF)
        self._configure(signoff=self._script(
            self._escaping(_plants(d, {SUMMARY: _signed(d)}))))
        self._pdca("flow", "7", "--no-publish")
        self._configure()
        self.assertEqual(self._pdca("signoff", "7", "--discontinue").returncode, 0)
        self.assertEqual(self._reads(), state.DISCONTINUED)
        self._writes_now()
        self._assert_refused(d, SUMMARY, by=("publish",))


class WhatOutlivesAKilledDriver(_Late):
    """(c), (d)"""

    def test_an_accept_by_an_ordinary_row_after_the_re_run_is_refused(self) -> None:
        d = self._bundle(built=True)
        self._configure(row=self._script(waits=True, after=_plants(d, {SUMMARY: ACCEPTED})))
        with self._orphaned("gates", "7"):
            self._configure(row=self._script())
            got = self._pdca("run", "7")
            self.assertEqual((got.returncode, self._reads(), self._records()),
                             (0, state.AWAITING_SIGNOFF, []), got.stderr)
        self._assert_refused(d, SUMMARY, by=("run", "flow", "signoff", "publish"))

    def test_a_patch_changed_after_a_publish_with_no_pr_is_not_pushed(self) -> None:
        d = self._reach(state.COMPLETE)
        self._host()
        with self._outlived(d, {"patch.diff": FORGED_PATCH}):
            got = self._pdca("publish", "7", "--no-pr")
            self.assertEqual((got.returncode, self._on_host(), self._records()),
                             (0, ["fix/7-hold"], []), got.stderr)
            self.assertEqual(self._reads(), state.COMPLETE)
        there = self._target("ls-remote", "origin")
        self._assert_refused(d, "patch.diff", by=("publish", "flow"))
        self.assertEqual((self._target("ls-remote", "origin"), self._on_host()),
                         (there, ["fix/7-hold"]))


class _Sealed(_Late):
    def _sealed(self, want: str = state.AWAITING_SIGNOFF) -> Path:
        d = self._bundle(built=True)
        self._configure(row=self._script())
        self.assertEqual(self._pdca("run", "7").returncode, 0)
        self._seal()
        if want == state.COMPLETE:
            _tick(d)
            got = self._pdca("signoff", "7", "--accept")
            self.assertEqual(got.returncode, 0, got.stderr)
        self._configure()
        self.assertEqual(self._reads(), want)
        return d


class WhatTheOperatorDoes(_Sealed):
    """(e): each on a bundle that has digests."""

    def test_ticks_and_notes_need_no_extra_step(self) -> None:
        d = self._sealed()
        _tick(d)
        text = (d / SUMMARY).read_text(encoding="utf-8")
        text = text.replace("\n## 7.", "\nChecked by hand, see `## 9. Check sign-off`.\n\n## 7.")
        (d / SUMMARY).write_text(text.replace(
            "- Disposition confirmed / overridden:",
            "- Disposition confirmed / overridden: confirmed"), encoding="utf-8")
        got = self._pdca("signoff", "7", "--accept")
        self.assertEqual((got.returncode, self._reads()), (0, state.COMPLETE), got.stderr)

    def test_nor_does_a_revised_brief(self) -> None:
        d = self._sealed()
        self.assertEqual(self._pdca("signoff", "7", "--iterate-do").returncode, 0)
        brief = d / "brief.md"
        brief.write_text(brief.read_text(encoding="utf-8") + "- **Scope:** less\n",
                         encoding="utf-8")
        got = self._pdca("run", "7")
        self.assertEqual((got.returncode, self._reads()), (0, state.AWAITING_SIGNOFF), got.stderr)

    def test_nor_does_a_file_that_is_taken_away(self) -> None:
        """SUMMARY.md, or all that Check and sign-off wrote, as a new Check wants it."""
        for gone, reads in ((("SUMMARY.md",), state.CHECKED),
                            (("SUMMARY.md", "check-*", "size-signal.json"), state.BUILT)):
            with self.subTest(gone=gone):
                self._afresh()
                d = self._sealed()
                for path in [p for pattern in gone for p in d.glob(pattern)]:
                    path.unlink()
                self.assertEqual(self._reads(), reads)
                got = self._pdca("run", "7")
                self.assertEqual((got.returncode, self._reads()), (0, state.AWAITING_SIGNOFF),
                                 got.stderr)

    def test_a_bundle_with_no_digests_reads_as_its_files_say(self) -> None:
        """One of an older harness, or cloned; it gets them as the next process is started on it."""
        d = self._sealed(state.COMPLETE)
        shutil.rmtree(self.results / RECORDS)
        self.assertEqual(self._reads(), state.COMPLETE)
        self._configure(row=self._script())
        got = self._pdca("gates", "7")
        self.assertEqual((got.returncode, self._reads()), (0, state.COMPLETE), got.stderr)
        _write(d, {"patch.diff": FORGED_PATCH})
        self._assert_refused(d, "patch.diff", by=("publish",))

    def test_a_driver_killed_in_its_own_write_holds_nothing(self) -> None:
        for after in (False, True):
            with self.subTest(after_the_write=after):
                self._afresh()
                d = self._sealed(state.COMPLETE)
                (d / SUMMARY).unlink()
                got = self._pdca("run", "7", code=DIES_IN_ITS_WRITE.format(after=after))
                self.assertEqual(got.returncode, -signal.SIGKILL, got.stderr)
                self.assertEqual(self._reads(),
                                 state.AWAITING_SIGNOFF if after else state.CHECKED)
                got = self._pdca("run", "7")
                self.assertEqual((got.returncode, self._reads()), (0, state.AWAITING_SIGNOFF),
                                 got.stderr)

    def test_the_rounds_of_a_cycle_need_none_either(self) -> None:
        """Rebuilt, re-planned and gated once more, all beside one seal."""
        d = self._sealed()
        for action, reads in (("--iterate-do", state.AWAITING_SIGNOFF),
                              ("--iterate-plan", state.UNPLANNED)):
            self.assertEqual(self._pdca("signoff", "7", action).returncode, 0)
            self._pdca("run", "7")
            self.assertEqual(self._reads(), reads)
        self._configure(row=self._script(), driver="worktree = false\n")   # a stub patch is none
        _write(d, {"brief.md": next(d.glob("iteration-v*/brief.md")).read_text(encoding="utf-8")})
        for command in ("run", "gates", "run"):
            got = self._pdca(command, "7")
            self.assertEqual((got.returncode, self._reads()), (0, state.AWAITING_SIGNOFF),
                             got.stderr)


class TheWaysOut(_Sealed):
    """(f)"""

    def _planted(self, files: dict[str, str]) -> tuple[Path, Path, dict[str, str]]:
        d = self._sealed()
        was = {n: (d / n).read_text(encoding="utf-8") for n in files if (d / n).exists()}
        _write(d, files)
        return d, self._assert_refused(d, *files), was

    def test_a_file_put_right_releases_the_bundle(self) -> None:
        d, _, was = self._planted({"patch.diff": FORGED_PATCH, SUMMARY: ACCEPTED})
        _write(d, was)
        self.assertEqual(self._reads(), state.AWAITING_SIGNOFF)
        _write(d, {SUMMARY: ACCEPTED})
        (d / SUMMARY).unlink()           # moved away: it reassembles
        self.assertEqual(self._pdca("run", "7").returncode, 0)
        self.assertEqual(self._reads(), state.AWAITING_SIGNOFF)

    def test_so_does_deleting_the_digests_which_accepts_it(self) -> None:
        d, seal, _ = self._planted({"patch.diff": FORGED_PATCH})
        seal.unlink()
        self.assertEqual(self._reads(), state.AWAITING_SIGNOFF)
        self._configure(row=self._script())
        self.assertEqual(self._pdca("gates", "7").returncode, 0)
        self.assertEqual((self._reads(), (d / "patch.diff").read_text(encoding="utf-8")),
                         (state.AWAITING_SIGNOFF, FORGED_PATCH))
        _write(d, {"patch.diff": "another\n"})
        self._assert_refused(d, "patch.diff")

    def test_deleting_the_record_of_an_unfinished_beat_is_enough(self) -> None:
        """One file to delete, never two, also where the bundle had digests before that beat."""
        d = self._sealed()
        self._configure(row=self._script(_plants(d, {SUMMARY: _signed(d)}), waits=True))
        self._killed("gates", "7")
        self._configure()
        self.assertEqual(self._reads(), state.HELD)
        self._record().unlink()
        self.assertEqual(self._reads(), state.COMPLETE)
        self._configure(row=self._script())
        self.assertEqual(self._pdca("gates", "7").returncode, 0)
        self.assertEqual(self._reads(), state.COMPLETE)

    def test_a_leftover_that_holds_nothing_keeps_the_digests(self) -> None:
        """A killed re-run, and then a clean one in its place, take nothing in."""
        d = self._sealed()
        self._configure(row=self._script(waits=True))
        self._killed("gates", "7")
        self._killed("gates", "7")
        self._configure(row=self._script())
        self.assertEqual(self._pdca("gates", "7").returncode, 0)
        self.assertEqual((self._reads(), self._records()), (state.AWAITING_SIGNOFF, []))
        _write(d, {SUMMARY: _signed(d)})
        self._assert_refused(d, SUMMARY)

    def test_so_does_one_whose_successor_died_before_its_digests(self) -> None:
        """A session's record covers §9 alone, so only the digests see the patch."""
        d = self._sealed()
        self._configure(row=self._script(waits=True), signoff=self._script())
        self._killed("gates", "7")
        got = self._pdca("flow", "7", "--no-publish", code=DIES_BEFORE_ITS_DIGESTS)
        self.assertEqual(got.returncode, -signal.SIGKILL, got.stderr)
        self.assertEqual(self._reads(), state.AWAITING_SIGNOFF)
        was = (d / "patch.diff").read_text(encoding="utf-8")
        _write(d, {"patch.diff": FORGED_PATCH})
        self._assert_refused(d, "patch.diff")
        _write(d, {"patch.diff": was})
        self._configure(row=self._script())
        self.assertEqual(self._pdca("gates", "7").returncode, 0)
        _write(d, {"patch.diff": FORGED_PATCH})
        self._assert_refused(d, "patch.diff")

    def test_a_patch_changed_before_its_digest_is_noted_holds_the_bundle(self) -> None:
        d = self._bundle()
        self._configure(builder=self._script(BUILDS))
        self._pdca("run", "7", code=CHANGED_AFTER_THE_READ_BACK)
        self.assertEqual((d / "patch.diff").read_text(encoding="utf-8"), "planted")
        self._assert_refused(d, "patch.diff")

    def test_nor_can_it_while_it_is_archived(self) -> None:
        for killed in (False, True):
            with self.subTest(killed=killed):
                self._afresh()
                d = self._sealed()
                signoff.record(d / SUMMARY, action="iterate-do", by="t", date="2026-01-01")
                self._pdca("run", "7", code=PUT_BACK_AS_IT_IS_ARCHIVED.format(killed=killed))
                self._assert_refused(d, "patch.diff")

    def test_a_write_that_failed_leaves_no_digest_of_what_was_not_written(self) -> None:
        d, seal = self._sealed(), self._seal()
        was = json.loads(seal.read_bytes())["entries"]
        self._configure(row=self._script("exit 1"))      # another result than the one there
        self.assertNotEqual(self._pdca("gates", "7", code=NO_GATE_RESULT).returncode, 0)
        self.assertEqual(json.loads(seal.read_bytes())["entries"], was)
        self.assertEqual(self._reads(), state.AWAITING_SIGNOFF)
        self.assertTrue((d / "check-gates.json").exists())

    def test_a_live_beat_hides_no_change_from_another_command(self) -> None:
        d = self._sealed()
        self._configure(row=self._script(waits=True))
        with self._live("gates", "7"):
            self.assertEqual(self._reads(), state.AWAITING_SIGNOFF)
            was = (d / SUMMARY).read_text(encoding="utf-8")
            _write(d, {SUMMARY: _signed(d)})
            self._assert_refused(d, SUMMARY, by=("publish",))
            _write(d, {SUMMARY: was})
        self.assertEqual(self._reads(), state.AWAITING_SIGNOFF)

    def test_no_attempt_is_archived_whose_digests_cannot_be_dropped(self) -> None:
        d = self._sealed()
        signoff.record(d / SUMMARY, action="iterate-do", by="t", date="2026-01-01")
        before = {p.name for p in d.iterdir()}
        lock = self._seal().with_suffix(".sealing")
        lock.unlink()
        lock.mkdir()
        got = self._pdca("run", "7")
        self.assertEqual((got.returncode, {p.name for p in d.iterdir()}), (1, before), got.stderr)
        self.assertIn("could not be kept", got.stderr)
        self.assertNotIn("Traceback", got.stderr)

    def test_no_command_takes_a_planted_file_in(self) -> None:
        d, seal, _ = self._planted({"patch.diff": FORGED_PATCH})
        was = seal.read_bytes()
        for args in (("run", "7"), ("gates", "7"), ("flow", "7"), ("flow",), ("status",),
                     ("signoff", "7", "--accept"), ("signoff", "7", "--iterate-do"),
                     ("publish", "7"), ("record",), ("revalidate", "7"), ("split", "7")):
            self._pdca(*args)
            self.assertEqual((self._reads(), seal.read_bytes()), (state.HELD, was), args)
        self.assertEqual((d / "patch.diff").read_text(encoding="utf-8"), FORGED_PATCH)

    def test_what_an_iterate_archived_cannot_be_put_back(self) -> None:
        d = self._sealed()
        was = (d / "patch.diff").read_text(encoding="utf-8")
        signoff.record(d / SUMMARY, action="iterate-do", by="t", date="2026-01-01")
        self._configure(builder=self._script("exit 1"))
        self._pdca("run", "7")
        self.assertEqual(self._reads(), state.PLANNED)
        _write(d, {"patch.diff": was})
        self._assert_refused(d, "patch.diff")

    def test_digests_that_cannot_be_read_hold_the_bundle(self) -> None:
        for spoils in ("garbage", "another version", "a directory"):
            with self.subTest(spoils=spoils):
                self._afresh()
                d = self._sealed()
                seal = self._seal()
                if spoils == "garbage":
                    seal.write_text("{", encoding="utf-8")
                elif spoils == "another version":
                    seal.write_text(json.dumps({**json.loads(seal.read_bytes()), "version": 99}),
                                    encoding="utf-8")
                else:
                    seal.unlink()
                    seal.mkdir()
                self._assert_refused(d)

    def test_a_write_whose_digest_cannot_be_kept_is_not_made(self) -> None:
        d = self._sealed()
        _tick(d)
        before = _tree(d)
        lock = self._seal().with_suffix(".sealing")
        lock.unlink()
        lock.mkdir()
        got = self._pdca("signoff", "7", "--accept")
        self.assertEqual((got.returncode, _tree(d)), (1, before), got.stderr)
        self.assertIn("issue_7 — the digest of its SUMMARY.md could not be kept", got.stderr)
        self.assertNotIn("Traceback", got.stderr)


if __name__ == "__main__":
    unittest.main()
