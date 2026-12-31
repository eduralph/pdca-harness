"""An integration re-gate that is not green keeps its evidence, and the line that reports it
says where it is (#1251).

The between-waves re-gate (``[driver].regate_between_waves``) used to throw its rows' output
away: the run stopped on a fixed sentence naming no gate, no path and no commit, and the
end-of-run sweep removed the tree. These cases pin, over the REAL ``gates.run_integration``
with real shell gate rows:

- (a) each repo-scoped row that ran a command has its full output on disk, headed as Check's;
- (b) under ``<process_dir>/regate-logs/``, a new directory per re-gate, there after the run;
- (c) the wave loop's STOPPING line names the gates, their evidence, the directory, the
  target, the line and the commit tested;
- (d) so does the pre-wave carry's line;
- (e) only a line holding two or more fixes is called a combination;
- (f) the verdicts, one run per row, and a green re-gate's silence are unchanged.

The flow cases drive ``flow._drive_and_act`` on the real-git ``StackFoldGit`` fixture, as
tests/test_gates_overall_unverifiable.py does; only the build, the publish, the text pre-pass
and ``gh`` are stubbed, plus, in the one case about results the real re-gate never returns, the
re-gate itself. Nothing here names a symbol the fix adds, so with the production change
reverted every case loads, runs and fails on its assertions (the (f) cases pass either way:
they guard against a regression). Run:

    cd template && PYTHONPATH=src python3 -m unittest tests.test_regate_evidence
"""

from __future__ import annotations

import dataclasses
import errno
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from pdca_harness import flow, gates, integrate, publish, state

_SPEC = importlib.util.spec_from_file_location(
    "stack_bases_fixture", Path(__file__).with_name("test_integrate_stack_bases.py"))
sb = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sb)

TODAY = "2026-12-30"
#: What the message says only of a line holding two or more fixes.
COMBINATION = ("combination", "each fix was green alone")


def _gate(iid: object, cmd: str, **extra) -> dict:
    return {"id": iid, "tier": "T3", "label": f"suite {iid}", "scope": "repo", "gating": True,
            "cmd": cmd, **extra}


def _files(root: Path) -> dict[str, bytes]:
    """Every file under ``root``, by relative path."""
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _dirs(root: Path) -> list[Path]:
    return sorted(root.iterdir()) if root.is_dir() else []


def _refused(owner: object, call: str, under: Path):
    """Patch ``owner.call`` to raise for any path under ``under``, whatever its arguments ask it
    to ignore, as a policy's audit hook does; elsewhere it stays the real one."""
    real = getattr(owner, call)

    def refuse(path, *a, **kw):
        if Path(path).is_relative_to(under):
            raise RuntimeError("refused")
        return real(path, *a, **kw)

    return mock.patch.object(owner, call, refuse)


# -- (a), (f) and the cells of the evidence step: the re-gate itself -------------------------

class RegateLogs(unittest.TestCase):
    """``gates.run_integration`` on a plain directory: no checkout, so no commit to read."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = sb._cfg(self.tmp, self.tmp / "repo")
        self.tree = self.tmp / "tree"
        self.tree.mkdir()
        self.kept = self.cfg.process_dir / "regate-logs"

    def _regate(self, *checks: dict) -> dict:
        self.cfg.gates_checks = list(checks)
        with redirect_stderr(io.StringIO()):
            return gates.run_integration(self.cfg, self.tree)

    def _only_dir(self) -> Path:
        self.assertEqual(len(_dirs(self.kept)), 1)
        return _dirs(self.kept)[0]

    def test_a_every_row_that_ran_keeps_its_full_output_under_checks_header(self) -> None:
        result = self._regate(
            _gate("green", "echo fine"),
            _gate("red", "seq -f 'line %g' 5000; echo to-stderr >&2; exit 1"),
            _gate("none", "echo no tool here; exit 77"),
            _gate("advice", "echo advisory words; exit 3", gating=False))
        self.assertEqual(result["overall"], "fail")
        kept = self._only_dir()
        self.assertEqual(sorted(p.name for p in kept.iterdir()),
                         ["advice.log", "green.log", "none.log", "red.log"])
        head, _, body = (kept / "red.log").read_text(encoding="utf-8").partition(
            "# ---- combined stdout+stderr (verbatim) ----\n")
        for part in ("# gate: red — suite red\n", "# cmd: seq ", f"# cwd: {self.tree}\n",
                     f"# PDCA_WORKTREE: {self.tree}\n", "# start: ", "# duration_secs: ",
                     "# exit: 1\n", "# outcome: fail\n"):
            self.assertIn(part, head)
        self.assertEqual(body.splitlines(),
                         [f"line {n}" for n in range(1, 5001)] + ["to-stderr"])
        for name, said in (("green", "fine"), ("none", "no tool here"),
                           ("advice", "advisory words")):
            self.assertTrue((kept / f"{name}.log").read_text(encoding="utf-8")
                            .endswith(f"(verbatim) ----\n{said}\n"), name)
        # No checkout: the commit reads as unknown in the name, and nothing raised.
        self.assertIn("unknown", kept.name)
        for row in result["rows"]:      # a path that opens, as Check's rows have one
            if row["rule_id"]:
                self.assertEqual(Path(row["log"]), kept / f"{row['rule_id']}.log")

    def test_a_timed_out_row_keeps_its_partial_output(self) -> None:
        result = self._regate(_gate("slow", "echo got this far; sleep 30", timeout_secs=1))
        self.assertEqual(result["overall"], "unverifiable")
        text = (self._only_dir() / "slow.log").read_text(encoding="utf-8")
        self.assertIn("# exit: timeout", text)
        self.assertIn("got this far\n", text)

    def test_the_logs_are_written_only_after_the_last_row(self) -> None:
        result = self._regate(_gate("red", "echo why; exit 1"),
                              _gate("later", f"test ! -e '{self.kept}'"))
        self.assertEqual([r["result"] for r in result["rows"] if r["rule_id"]],
                         ["fail", "pass"])
        self._only_dir()

    def test_f_a_green_regate_writes_nothing_and_removes_nothing(self) -> None:
        ok = (_gate("green", "echo fine"), _gate("advice", "echo no; exit 1", gating=False))
        self.assertEqual(self._regate(*ok)["overall"], "pass")
        self.assertFalse(self.kept.exists())
        self.kept.mkdir(parents=True)
        (self.kept / "earlier.log").write_text("an earlier re-gate's\n", encoding="utf-8")
        before = _files(self.kept)
        self.assertEqual(self._regate(*ok)["overall"], "pass")
        self.assertEqual(_files(self.kept), before)

    def test_f_a_red_row_still_runs_once(self) -> None:
        runs = self.tmp / "runs"
        self.assertEqual(self._regate(_gate("red", f"echo x >> '{runs}'; exit 1"))["overall"],
                         "fail")
        self.assertEqual(runs.read_text(encoding="utf-8"), "x\n")

    def test_two_regates_in_the_same_second_get_two_directories(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        with mock.patch.object(gates, "datetime") as clock:
            clock.now.return_value = now
            self._regate(_gate("red", "echo first; exit 1"))
            first = _files(self.kept)
            self._regate(_gate("red", "echo second; exit 1"))
        self.assertEqual(len(_dirs(self.kept)), 2)
        after = _files(self.kept)
        self.assertEqual({k: after[k] for k in first}, first)
        self.assertEqual(sum(b"----\nsecond\n" in v for v in after.values()), 1)

    def test_a_row_that_never_ran_has_no_log_and_alone_makes_no_directory(self) -> None:
        undelegated = _gate("lost", "", subcmd="ci")     # no [gates] runner
        self.assertEqual(self._regate(undelegated)["overall"], "fail")
        self.assertEqual(_dirs(self.kept), [])
        self._regate(undelegated, _gate("red", "echo why; exit 1"))
        self.assertEqual([p.name for p in self._only_dir().iterdir()], ["red.log"])

    def test_f_a_blocked_log_directory_changes_no_verdict(self) -> None:
        self.cfg.process_dir.write_text("a file\n", encoding="utf-8")
        self.assertEqual(self._regate(_gate("red", "echo why; exit 1"))["overall"], "fail")
        self.assertEqual(self._regate(_gate("none", "exit 77"))["overall"], "unverifiable")
        self.assertEqual(self.cfg.process_dir.read_text(encoding="utf-8"), "a file\n")

    def _regate_on_a_full_disk(self, full: str, *checks: dict) -> tuple[dict, str]:
        """A re-gate during which the disk fills up part-way through each log holding
        ``full``: 20 characters land, then the write raises. Returns the result and stderr."""
        real = Path.write_text

        def write_text(path: Path, data: str, *a, **kw) -> int:
            if path.suffix == ".log" and full in data:
                real(path, data[:20], *a, **kw)
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            return real(path, data, *a, **kw)

        self.cfg.gates_checks = list(checks)
        err = io.StringIO()
        with mock.patch.object(Path, "write_text", write_text), redirect_stderr(err):
            return gates.run_integration(self.cfg, self.tree), err.getvalue()

    def test_a_log_cut_off_by_a_full_disk_is_not_left_behind(self) -> None:
        result, err = self._regate_on_a_full_disk("----\n", _gate("red", "echo why; exit 1"))
        self.assertEqual(result["overall"], "fail")
        self.assertIn("No space left", err)
        self.assertEqual(_dirs(self.kept), [])      # nothing kept, as the message says

    def test_a_cut_off_log_that_cannot_be_removed_is_not_denied(self) -> None:
        for beside in (False, True):        # alone, then beside a row's whole log
            with self.subTest(beside=beside), _refused(shutil, "rmtree", self.kept):
                before = _dirs(self.kept)
                result, _err = self._regate_on_a_full_disk(
                    "too much", _gate("big", "echo too much; exit 1"),
                    *([_gate("red", "echo why; exit 1")] if beside else []))
                self.assertEqual(result["overall"], "fail")
                made = [d for d in _dirs(self.kept) if d not in before]
                self.assertEqual(len(made), 1)
                kept, left = made[0], made[0] / ".part"
                self.assertEqual([p.name for p in left.iterdir()], ["big.log"])
                self.assertIn(f"what is left in {left if beside else kept} may be incomplete "
                              f"and could not be removed: refused", result.get("log_note", ""))
                self.assertEqual(result["log_dir"], str(kept) if beside else None)

    def test_no_exception_of_any_kind_leaves_the_evidence_step(self) -> None:
        """Each call the step makes on the log directory, refused in turn by an error that is no
        ``OSError``: the verdict stands, and the result says what could not be done."""
        for owner, call in ((Path, "mkdir"), (Path, "write_text"), (os, "replace"),
                            (shutil, "rmtree")):
            for code, overall in ((1, "fail"), (77, "unverifiable")):
                with self.subTest(call=call, overall=overall), \
                        _refused(owner, call, self.kept):
                    result = self._regate(_gate("red", f"echo why; exit {code}"))
                    self.assertEqual(result["overall"], overall)
                    row = next(r for r in result["rows"] if r["rule_id"] == "red")
                    self.assertIn("refused", f"{result.get('log_note')} {row.get('log_error')}")

    def test_a_commit_that_cannot_be_read_for_any_reason_is_unknown(self) -> None:
        real = subprocess.run

        def run(args, *a, **kw):
            if isinstance(args, list) and args[:1] == ["git"]:
                raise RuntimeError("refused")
            return real(args, *a, **kw)

        with mock.patch.object(subprocess, "run", run):
            result = self._regate(_gate("red", "echo why; exit 1"))
        self.assertEqual(result["overall"], "fail")
        self.assertIn("unknown", self._only_dir().name)

    def test_a_log_cut_off_by_a_full_disk_is_not_left_among_whole_ones(self) -> None:
        result, err = self._regate_on_a_full_disk(
            "too much", _gate("red", "echo why; exit 1"), _gate("big", "echo too much"))
        self.assertEqual(result["overall"], "fail")
        self.assertIn("No space left", err)
        kept = self._only_dir()
        self.assertEqual([p.name for p in kept.iterdir()], ["red.log"])
        self.assertIn("----\nwhy\n", (kept / "red.log").read_text(encoding="utf-8"))

    def test_a_cut_off_log_does_not_harm_an_earlier_row_of_the_same_name(self) -> None:
        self._regate_on_a_full_disk(
            "too much", _gate("same", "echo why; exit 1"), _gate("same", "echo too much"))
        kept = self._only_dir()
        self.assertEqual([p.name for p in kept.iterdir()], ["same.log"])
        self.assertIn("----\nwhy\n", (kept / "same.log").read_text(encoding="utf-8"))

    def test_a_tree_inside_another_checkout_does_not_borrow_its_commit(self) -> None:
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.tmp)], check=True)
        sb._identity(self.tmp)
        sb._git(self.tmp, "commit", "-q", "--allow-empty", "-m", "outer")
        self._regate(_gate("red", "exit 1"))
        self.assertIn("unknown", self._only_dir().name)


# -- (b)–(f): through the flow ----------------------------------------------------------------

class FlowRegateEvidence(unittest.TestCase):

    def setUp(self) -> None:
        self.fx = sb.StackFoldGit()          # the fixture's real-git setUp/tearDown and helpers
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.cfg = self.fx.cfg
        self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="command")
        self.cfg.regate_between_waves = True
        self.kept = self.cfg.process_dir / "regate-logs"
        self.changes: dict[str, dict[str, str]] = {}   # id → the files its fix writes
        self.built: list[str] = []
        self._real_run = subprocess.run

    # -- fixture ---------------------------------------------------------------------------

    def _planned(self, iid: str, depends_on: str = "", *, base: str = "main") -> Path:
        d = self.cfg.bundle(iid)
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            f"- **Slug:** {iid.lower()}\n- **Repo + branch target:** org/repo @ {base}\n"
            + (f"- **Depends on:** {depends_on}\n" if depends_on else ""), encoding="utf-8")
        return d

    def _finished(self, iid: str) -> Path:
        """``iid`` finished in an earlier run: accepted, then published with an OPEN PR."""
        d = self.cfg.bundle(iid)
        sb._brief(d)
        sb._accept(d)
        self.fx._publish(iid, {f"issue_{iid}.txt": f"{iid}\n"})
        self.assertEqual(state.state(d), state.COMPLETE)
        return d

    def _gh_stub(self, args, *a, **kw):
        """The host's view of a PR: OPEN, at its branch's tip on origin."""
        if not (isinstance(args, list) and args[:1] == ["gh"]):
            return self._real_run(args, *a, **kw)
        iid = str(args[3]).rsplit("/", 1)[-1] if len(args) > 3 else ""
        head = self.fx._tip(f"fix/{iid}") if iid and self.fx._has(f"fix/{iid}") else ""
        return subprocess.CompletedProcess(
            args, 0, json.dumps({"state": "OPEN", "headRefOid": head}), "")

    def _drive_wave(self, cfg, wave: list[Path], **_kw) -> int:
        """Build and accept each bundle."""
        for d in wave:
            self.built.append(d.name)
            (d / "patch.diff").write_text(sb._new_file_patch(f"{d.name}.txt", d.name),
                                          encoding="utf-8")
            sb._accept(d)
        return 1

    def _publish_bundle(self, cfg, d: Path, **_kw) -> bool:
        """What publish does: cut the PR branch from the recorded line tip (else the line,
        else the brief's base), push it, record it."""
        brief = (d / "brief.md").read_text(encoding="utf-8")
        base = "dev" if "@ dev" in brief else "main"
        tip, line = publish.read_stack_base_tip(d), publish.read_stack_base(d)
        iid = d.name.removeprefix("issue_")
        self.fx._publish(iid, self.changes.get(iid, {f"{d.name}.txt": f"{iid}\n"}),
                         cut_from=tip or f"origin/{line or base}")
        (d / "brief.md").write_text(brief, encoding="utf-8")    # the fixture wrote its own
        return True

    def _run(self, drive: list[Path], batch: list[str], *checks: dict) -> str:
        """One run of ``drive`` asked for ``batch``, its re-gates running ``checks`` for real;
        returns stderr."""
        self.cfg.gates_checks = list(checks)
        self.line = integrate.integration_branch(self.cfg, "main", batch)
        err = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(subprocess, "run", self._gh_stub))
            stack.enter_context(mock.patch.object(flow, "_drive_wave", self._drive_wave))
            stack.enter_context(mock.patch.object(flow, "_publish_bundle",
                                                  self._publish_bundle))
            stack.enter_context(mock.patch.object(publish, "draft_texts",
                                                  lambda *a, **k: True))
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(err))
            self.results = flow._drive_and_act(self.cfg, drive, do_publish=True, do_act=False,
                                               by="T", today=TODAY, batch=batch)
        self.assertNotIn("Traceback", err.getvalue())
        return err.getvalue()

    def _line_with(self, err: str, *parts: str) -> str:
        """The one stderr line holding every one of ``parts``."""
        found = [x for x in err.splitlines() if all(p in x for p in parts)]
        self.assertEqual(len(found), 1, f"{parts} in:\n{err}")
        return found[0]

    def _stops(self, *checks: dict) -> str:
        """U, then W (``Depends on: U``): the re-gate of U's fold runs ``checks``, and the run
        stops there. Returns the STOPPING line."""
        err = self._run([self._planned("U"), self._planned("W", "U")], ["U", "W"], *checks)
        self.assertEqual(self.built, ["issue_U"], err)
        self.assertEqual((self.results["U"], self.results["W"]),
                         (state.COMPLETE, state.PLANNED))
        return self._line_with(err, "integration re-gate", "STOPPING")

    def _only_dir(self) -> Path:
        self.assertEqual(len(_dirs(self.kept)), 1)
        return _dirs(self.kept)[0]

    def _claims_no_combination(self, said: str) -> None:
        for phrase in COMBINATION:
            self.assertNotIn(phrase, said)

    # -- (b), (c), (e): the wave loop ---------------------------------------------------------

    def test_b_a_red_regates_logs_outlive_the_run(self) -> None:
        self._stops(_gate("T3-ok", "echo fine"), _gate("T3-core", "echo the cause; exit 1"))
        kept = self._only_dir()         # there after the sweep
        self.assertEqual(sorted(p.name for p in kept.iterdir()), ["T3-core.log", "T3-ok.log"])
        self.assertIn("----\nthe cause\n", (kept / "T3-core.log").read_text(encoding="utf-8"))
        for part in (self.line.replace("/", "_"), self.fx._tip(self.line)[:12]):
            self.assertIn(part, kept.name)

    def test_c_a_red_regate_is_reported_with_its_cause(self) -> None:
        said = self._stops(_gate("T3-ok", "echo fine"),
                           _gate("T3-core", "echo the first cause; exit 1"),
                           _gate("T3-gone", "echo no tool; exit 77"),
                           _gate("T3-other", "echo the second cause; exit 2"))
        self.assertIn("re-gate FAILED", said)
        self.assertIn(f"org/repo @ main, line {self.line} at {self.fx._tip(self.line)}", said)
        self.assertIn("gate T3-core failed: the first cause", said)
        self.assertIn("gate T3-other failed: the second cause", said)
        self.assertIn("gate T3-gone reached no verdict: no tool", said)
        self.assertNotIn("T3-ok", said)
        kept = self._only_dir()
        self.assertTrue(kept.is_absolute())
        self.assertIn(str(kept), said)

    def test_c_a_regate_with_no_verdict_is_reported_the_same_way(self) -> None:
        said = self._stops(_gate("T3-core", "echo no tool; exit 77"))
        self.assertIn("re-gate UNVERIFIABLE", said)
        self.assertNotIn("FAILED", said)
        self.assertIn("gate T3-core reached no verdict: no tool", said)
        self.assertIn(f"org/repo @ main, line {self.line} at {self.fx._tip(self.line)}", said)
        self.assertIn(str(self._only_dir()), said)

    def test_c_the_commit_named_is_the_one_tested_not_one_a_row_left(self) -> None:
        said = self._stops(_gate("T3-core", "git -c user.name=x -c user.email=x@example.com "
                                            "commit -q --allow-empty -m moved; exit 1"))
        tip = self.fx._tip(self.line)
        self.assertIn(f"line {self.line} at {tip}", said)
        self.assertIn(tip[:12], self._only_dir().name)

    def test_c_a_blank_id_and_a_silent_failure_leave_no_gap(self) -> None:
        said = self._stops(_gate("", "exit 1", label="whole suite"))
        self.assertIn("gate T3 whole suite failed: no output", said)

    def test_c_when_no_row_ran_the_line_says_there_was_no_output(self) -> None:
        said = self._stops(_gate("T3-lost", "", subcmd="ci"))
        self.assertIn("gate T3-lost failed without running a command: check declares 'subcmd' "
                      "but [gates] runner is unset", said)
        self.assertIn("no output to keep", said)
        self.assertEqual(_dirs(self.kept), [])

    def test_c_an_advisory_row_that_never_ran_is_told_beside_the_cause(self) -> None:
        """It has no log, so the line is the only place that can say why it has none. An
        advisory row that did run is not in the line: its output is on disk."""
        said = self._stops(_gate("T3-core", "echo why; exit 1"),
                           _gate("T2-lost", "", subcmd="ci", tier="T2", gating=False),
                           _gate("T3-advice", "echo advisory words; exit 3", gating=False))
        self.assertIn("; gate T3-core failed: why; ", said)
        self.assertIn("; advisory gate T2-lost failed without running a command: check "
                      "declares 'subcmd' but [gates] runner is unset; ", said)
        self.assertNotIn("T3-advice", said)
        kept = self._only_dir()
        self.assertEqual(sorted(p.name for p in kept.iterdir()),
                         ["T3-advice.log", "T3-core.log"])
        self.assertIn(str(kept), said)

    def test_c_an_advisory_row_that_never_ran_is_told_when_no_log_could_be_kept(self) -> None:
        self.cfg.process_dir.mkdir(exist_ok=True)
        self.kept.write_text("in the way\n", encoding="utf-8")
        said = self._stops(_gate("T3-core", "echo why; exit 1"),
                           _gate("T2-lost", "", subcmd="ci", tier="T2", gating=False))
        self.assertIn("could not be kept", said)
        self.assertIn("advisory gate T2-lost failed without running a command: check declares "
                      "'subcmd' but [gates] runner is unset", said)

    def test_c_when_every_rows_log_fails_each_is_named_with_its_reason(self) -> None:
        long = "x" * 300        # a name the file system refuses; 7 is no string
        said = self._stops(_gate(long, "echo why; exit 1"), _gate(7, "echo seven; exit 1"))
        self.assertIn("no output kept: no row's log could be written; ", said)
        self.assertRegex(said, f"no log of gate {long}: .*too long")
        self.assertRegex(said, "no log of gate 7: .+")
        self.assertEqual(_dirs(self.kept), [])

    def test_c_logs_that_cannot_be_written_are_said_to_be_missing_and_why(self) -> None:
        self.cfg.process_dir.mkdir(exist_ok=True)
        self.kept.write_text("in the way\n", encoding="utf-8")
        said = self._stops(_gate("T3-core", "echo why; exit 1"))
        self.assertIn("gate T3-core failed: why", said)
        self.assertIn("could not be kept", said)
        self.assertIn("File exists", said)

    def test_c_a_row_whose_log_alone_is_missing_is_named_with_the_reason(self) -> None:
        # One name the file system refuses (an OSError), one id that is no string (a
        # TypeError where the log's name is made): neither may break the run's own stop.
        long = "x" * 300
        said = self._stops(_gate("T3-core", "echo why; exit 1"), _gate(long, "exit 0"),
                           _gate(7, "echo seven; exit 1"))
        kept = self._only_dir()
        self.assertEqual([p.name for p in kept.iterdir()], ["T3-core.log"])
        self.assertIn(str(kept), said)
        self.assertRegex(said, f"no log of gate {long}: .*too long")
        self.assertRegex(said, "no log of gate 7: .+")
        self.assertIn("gate 7 failed: seven", said)
        self.assertNotIn("no log of gate T3-core", said)

    def test_c_staging_that_cannot_be_removed_leaves_the_stop_and_the_sweep(self) -> None:
        with _refused(shutil, "rmtree", self.kept):
            said = self._stops(_gate("T3-core", "echo why; exit 1"))
        kept = self._only_dir()
        self.assertIn("gate T3-core failed: why", said)
        self.assertIn(f"output kept in {kept} (what is left in {kept / '.part'} may be "
                      f"incomplete and could not be removed: refused)", said)
        log = (kept / "T3-core.log").read_text(encoding="utf-8")
        self.assertIn("----\nwhy\n", log)
        tree = next(x for x in log.splitlines() if x.startswith("# PDCA_WORKTREE: /"))
        self.assertFalse(Path(tree.removeprefix("# PDCA_WORKTREE: ")).exists())     # swept

    def test_c_a_result_that_lacks_facts_is_reported_with_what_it_has(self) -> None:
        """A verdict that cannot be read stops the run as a failure, and each missing fact is
        said to be missing. The real re-gate returns no such result, so here it is stood in for:
        the code under test is the line the flow makes of it."""
        for n, (result, verdict, commit) in enumerate((
                ({"overall": "garbled"}, "its verdict could not be read ('garbled')", None),
                ({}, "its verdict could not be read (None)", None),
                ({"overall": "fail", "commit": None}, "", "an unknown commit"))):
            u, w = f"U{n}", f"W{n}"
            with self.subTest(result=result), \
                    mock.patch.object(gates, "run_integration", return_value=result):
                err = self._run([self._planned(u), self._planned(w, u)], [u, w])
                said = self._line_with(err, "re-gate FAILED", "STOPPING")
                self.assertNotIn(f"issue_{w}", self.built)
                # No ``commit`` key: the tip the fold read. A None one: the re-gate had none.
                self.assertIn(f"org/repo @ main, line {self.line} at "
                              f"{commit or self.fx._tip(self.line)}; ", said)
                self.assertIn(verdict, said)
                self.assertEqual("could not be read" in said, bool(verdict))
                self.assertIn("no gate is on record as the cause", said)
                self.assertIn("no output kept: the reason is not known", said)

    def test_e_one_fix_is_not_a_combination(self) -> None:
        for n, (code, word) in enumerate(((1, "FAILED"), (77, "UNVERIFIABLE"))):
            with self.subTest(word=word):
                err = self._run([self._planned(f"U{n}"), self._planned(f"W{n}", f"U{n}")],
                                [f"U{n}", f"W{n}"], _gate("T3-core", f"exit {code}"))
                self._claims_no_combination(
                    self._line_with(err, f"re-gate {word}", "STOPPING"))

    def test_e_two_fixes_on_the_line_are_a_combination(self) -> None:
        for n, (code, word) in enumerate(((1, "FAILED"), (77, "UNVERIFIABLE"))):
            a, b, w = (f"{x}{n}" for x in "ABW")
            with self.subTest(word=word):
                err = self._run([self._planned(a), self._planned(b),
                                 self._planned(w, f"{a}, {b}")], [a, b, w],
                                _gate("T3-core", f"exit {code}"))
                said = self._line_with(err, f"re-gate {word}", "STOPPING")
                self.assertIn("combination", said)
                self.assertEqual("each fix was green alone" in said, word == "FAILED")

    def test_e_a_fix_held_out_of_the_fold_does_not_count(self) -> None:
        self.changes = {"A": {"same.txt": "a\n"}, "B": {"same.txt": "b\n"}}
        err = self._run([self._planned("A"), self._planned("B"), self._planned("W", "A")],
                        ["A", "B", "W"], _gate("T3-core", "exit 1"))
        self.assertIn("issue_B held", err)
        self._claims_no_combination(self._line_with(err, "re-gate FAILED", "STOPPING"))

    def test_e_a_finished_id_the_carry_put_on_the_line_counts(self) -> None:
        self._finished("P")
        err = self._run([self._planned("U", "P"), self._planned("W", "U")], ["P", "U", "W"],
                        _gate("T3-core", "test ! -e issue_U.txt"))
        self.assertIn("flow: carried issue_P", err)
        self.assertIn("a combination is red though each fix was green alone",
                      self._line_with(err, "re-gate FAILED", "STOPPING"))

    def test_c_e_every_target_that_was_not_green_is_named_with_its_logs(self) -> None:
        """``dev`` (two fixes) reaches no verdict, then ``main`` (one fix) fails: the stop is
        main's, its wording counts main's fixes only, and dev gets a line of its own."""
        sb._git(self.fx.primary, "push", "-q", "origin", "main:dev")
        err = self._run([self._planned("A"), self._planned("B", base="dev"),
                         self._planned("C", base="dev"), self._planned("W", "A")],
                        ["A", "B", "C", "W"],
                        _gate("T3-core", "test -e issue_B.txt && { echo no tool; exit 77; }; "
                                         "echo boom; exit 1"))
        said = self._line_with(err, "re-gate FAILED", "STOPPING")
        self.assertIn("org/repo @ main, line", said)
        self._claims_no_combination(said)
        self.assertEqual(len(_dirs(self.kept)), 2)
        ended = {(d / "T3-core.log").read_text(encoding="utf-8").splitlines()[-1]: d
                 for d in _dirs(self.kept)}
        self.assertIn(str(ended["boom"]), said)
        other = self._line_with(err, "org/repo @ dev", "re-gate UNVERIFIABLE")
        self.assertIn("re-gate UNVERIFIABLE on another target: org/repo @ dev, line ", other)
        self.assertNotIn("STOPPING", other)
        self.assertIn(str(ended["no tool"]), other)
        self.assertNotIn(str(ended["boom"]), other)

    # -- (d), (b): the carry, which re-gates the same line at the same commit --------------------

    def test_d_the_carry_line_says_the_same(self) -> None:
        for n, (code, verdict, row) in enumerate((
                (1, "is red", "failed"), (77, "reached no verdict", "reached no verdict"))):
            p, dep = f"P{n}", f"D{n}"
            with self.subTest(verdict=verdict):
                self._finished(p)
                before = _dirs(self.kept)
                err = self._run([self._planned(dep, p)], [p, dep],
                                _gate("T3-core", f"echo why; exit {code}"))
                said = self._line_with(err, f"issue_{p}", "is not carried onto",
                                       f"holding issue_{dep}")
                self.assertIn(f"the re-gate of {self.line} carrying it {verdict}", said)
                self.assertIn(f"org/repo @ main, line {self.line} at {self.fx._tip(self.line)}",
                              said)
                self.assertIn(f"gate T3-core {row}: why", said)
                new = [d for d in _dirs(self.kept) if d not in before]
                self.assertEqual(len(new), 1)
                self.assertIn(str(new[0]), said)
                self._claims_no_combination(said)
                self.assertNotIn(f"issue_{dep}", self.built)

    def test_b_a_second_regate_of_the_same_commit_keeps_the_first_ones_files(self) -> None:
        for n, (cmd, more) in enumerate((("echo again; exit 1", 1), ("echo fine", 0))):
            u, w = f"U{n}", f"W{n}"
            with self.subTest(second=cmd):
                start = len(_dirs(self.kept))
                self._run([self._planned(u), self._planned(w, u)], [u, w],
                          _gate("T3-core", "echo first; exit 1"))
                tip, first = self.fx._tip(self.line), _files(self.kept)
                self.assertEqual(len(_dirs(self.kept)), start + 1)
                err = self._run([self.cfg.bundle(w)], [u, w], _gate("T3-core", cmd))
                self.assertEqual(self.fx._tip(self.line), tip)      # the same commit, again
                self.assertEqual("is not carried onto" in err, bool(more), err)
                after = _files(self.kept)
                self.assertEqual({k: after[k] for k in first}, first)
                self.assertEqual(len(_dirs(self.kept)), start + 1 + more)

    # -- (f): green ---------------------------------------------------------------------------

    def test_f_a_green_regate_says_and_keeps_nothing(self) -> None:
        err = self._run([self._planned("U"), self._planned("W", "U")], ["U", "W"],
                        _gate("T3-core", "echo fine"),
                        _gate("T3-advice", "echo no; exit 1", gating=False))
        self.assertEqual(self.built, ["issue_U", "issue_W"])
        self.assertNotIn("STOPPING", err)
        self.assertNotIn("integration re-gate", err)
        self.assertFalse(self.kept.exists())


if __name__ == "__main__":
    unittest.main()
