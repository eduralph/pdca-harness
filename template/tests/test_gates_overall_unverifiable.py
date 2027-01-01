"""A gating ``unverifiable`` row is never rolled up as green (#1060).

``gates._finalize`` used to set ``overall = "fail" if any gating row failed else "pass"``,
so a gating row that reached no verdict (a timeout, a hang, a missing tool, a declared
``PDCA-UNVERIFIABLE``) read **Overall (gating): pass**. Per bundle §6 still caught it, but
three readers of ``overall`` have no §6 in their path, and each took it for green: ``pdca
gates`` exited 0, and so did every instance's ``check-gates.yml`` step; the flow's
between-waves re-gate did not stop; and ``pdca revalidate`` reported a frozen gating PASS
that can no longer be verified as an ordinary delta.

The rollup is now the conjunction over the gating rows of a three-valued verdict,
``fail`` > ``unverifiable`` > ``pass``, and each reader treats ``unverifiable`` as not
green. These cases pin:

- (a)–(d) the rollup itself, ``gates._finalize`` over hand-built rows;
- (e) the ``check-gates.md`` header that ``render_md`` writes;
- (f) ``cli._gates``' exit code, with ``gates.run_gates`` / ``gates.run_working_tree`` mocked;
- (g) ``flow._fold_lines``' ``red``, now ``(target, overall)``, with ``integrate.fold`` /
  ``integrate.pushed_tip`` / ``gates.run_integration`` mocked, including a fold of several
  targets, where a failure outranks a re-gate that reached no verdict; then the wave loop's
  stop message and the pre-wave carry's hold reason, driven through ``flow._drive_and_act``
  on the real-git ``StackFoldGit`` fixture of tests/test_integrate_stack_bases.py (loaded by
  path, as tests/test_flow_resume_stack_prereqs.py does). Only the build, the publish, the
  text pre-pass and ``gh`` are stubbed, and the re-gate answers the verdict under test;
- (h) ``revalidate.revalidate``'s ``lost_verification`` flag and its verdict line, with
  ``gates.run_gates_dry`` mocked, and end to end over real gate commands. The flag needs a
  row that gated when it passed and gates now: a row promoted since an advisory pass froze
  no gating PASS to lose.

Only symbols that exist before the fix are used, and the new ``lost_verification`` key is
read with ``.get``, so with the production change reverted every case loads and runs, and
the legs that pin the new behaviour fail on their assertions. Run:

    cd template && PYTHONPATH=src python3 -m unittest tests.test_gates_overall_unverifiable
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib.util
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import cli, flow, gates, integrate, publish, revalidate, state
from pdca_harness.config import Config, LeafConfig

_SPEC = importlib.util.spec_from_file_location(
    "stack_bases_fixture", Path(__file__).with_name("test_integrate_stack_bases.py"))
sb = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sb)

TODAY = "2026-12-10"
#: How the wave loop's stop line for a re-gate that reached no verdict opens (#1060). The line
#: these cases fold holds one fix, so it is not called a combination (#1251). What follows (the
#: target, the commit, the gates, the logs) is tests/test_regate_evidence.py's.
_WAVE_UNVERIFIABLE = ("flow: wave 0 integration re-gate UNVERIFIABLE — it reached no verdict: "
                      "org/repo @ main, line ")
#: How its stop line for a red re-gate opens, reworded the same way by #1251.
_WAVE_FAILED = ("flow: wave 0 integration re-gate FAILED — the integration line is red: "
                "org/repo @ main, line ")
#: How both end.
_WAVE_STOPS = "; STOPPING (later waves not run)."


#: A real bundle-scoped C4 gate (tests/test_revalidate.py's shape); ``gating`` and ``cmd``
#: are set per case, so a frozen row and its re-gate line up on the same key.
_C4_GATE = {"id": "C4", "tier": "C4", "label": "verify", "scope": "bundle"}


def _row(result: str, *, gating: bool = True, element: str = "C4") -> dict:
    """A gate row as ``gates._row`` builds it, keyed on ``element`` so two rows line up
    across a frozen record and a re-gate."""
    return {"check": f"{element} gate", "result": result, "oracle": "cmd",
            "rule_id": f"{element}-row", "path_line": "", "gating": gating,
            "element": element}


def _overall(*rows: dict) -> str:
    return gates._finalize(list(rows), name="issue_x", write_to=None)["overall"]


def _stub_config(root: Path) -> Config:
    return Config(
        root=root, bundle_root=root / "results", process_dir=root / "process",
        templates_dir=root / "templates", default_branch="main", tracker_system="github",
        tracker_url="", issue_id_example="#1",
        builder=LeafConfig(mode="stub", family="claude"),
        reviewer=LeafConfig(mode="stub", family="codex"),
        planner=LeafConfig(mode="stub", family="claude", interactive=True),
        signoff=LeafConfig(mode="stub", family="claude", interactive=True),
        publisher=LeafConfig(mode="stub", family="claude", interactive=True),
        act=LeafConfig(mode="stub", family="claude", interactive=True),
    )


class _Tmp(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = _stub_config(self.tmp)


# -- (a)–(e): the rollup and the record it writes ---------------------------------------------

class Rollup(_Tmp):

    def test_a_a_gating_unverifiable_row_with_no_failure_rolls_up_unverifiable(self) -> None:
        self.assertEqual(_overall(_row("unverifiable")), "unverifiable")
        self.assertEqual(_overall(_row("pass", element="T1"), _row("unverifiable")),
                         "unverifiable")
        self.assertEqual(_overall(_row("unverifiable"), _row("pass", element="T1")),
                         "unverifiable")

    def test_b_a_gating_failure_outranks_a_gating_unverifiable_row(self) -> None:
        self.assertEqual(_overall(_row("unverifiable"), _row("fail", element="T1")), "fail")
        self.assertEqual(_overall(_row("fail", element="T1"), _row("unverifiable")), "fail")

    def test_c_a_non_gating_unverifiable_row_leaves_pass(self) -> None:
        self.assertEqual(_overall(_row("pass", element="T1"),
                                  _row("unverifiable", gating=False)), "pass")
        # Nor does an advisory failure, as before.
        self.assertEqual(_overall(_row("unverifiable", gating=False),
                                  _row("fail", gating=False, element="T2")), "pass")

    def test_d_a_deferred_row_never_changes_the_outcome(self) -> None:
        self.assertEqual(_overall(_row("deferred")), "pass")
        self.assertEqual(_overall(_row("pass", element="T1"), _row("deferred", element="T4")),
                         "pass")
        for base in ("pass", "fail", "unverifiable"):
            with self.subTest(base=base):
                alone = _overall(_row(base))
                self.assertEqual(_overall(_row(base), _row("deferred", element="T4")), alone)
                self.assertEqual(_overall(_row("deferred", element="T4"), _row(base)), alone)

    def test_none_rows_and_an_empty_row_set_stay_pass(self) -> None:
        self.assertEqual(_overall(), "pass")
        self.assertEqual(_overall(_row("none", gating=False, element="C1")), "pass")

    def test_e_check_gates_md_opens_with_the_unverifiable_overall(self) -> None:
        result = gates._finalize([_row("pass", element="T1"), _row("unverifiable")],
                                 name="issue_x", write_to=self.tmp)
        md = (self.tmp / "check-gates.md").read_text(encoding="utf-8")
        self.assertEqual(md.splitlines()[:3],
                         ["# Check gates — issue_x", "", "**Overall (gating): unverifiable**"])
        self.assertEqual(gates.render_md(result), md)
        frozen = json.loads((self.tmp / "check-gates.json").read_text(encoding="utf-8"))
        self.assertEqual(frozen["overall"], "unverifiable")


# -- (f): `pdca gates` exits 77 on it ---------------------------------------------------------

class GatesExitCode(_Tmp):

    def _rc(self, overall: str, *, working_tree: bool) -> int:
        """``cli._gates`` over a gate run whose rolled-up ``overall`` is ``overall``."""
        d = self.cfg.bundle("7")
        d.mkdir(parents=True, exist_ok=True)
        result = {"issue_dir": d.name, "overall": overall, "rows": [_row("pass")]}
        args = argparse.Namespace(promotions=False, working_tree=working_tree,
                                  issue_id=None if working_tree else "7")
        runner = "run_working_tree" if working_tree else "run_gates"
        out = io.StringIO()
        with mock.patch.object(gates, runner, return_value=result) as ran, \
                redirect_stdout(out):
            rc = cli._gates(self.cfg, args)
        ran.assert_called_once()
        self.assertIn(f"**Overall (gating): {overall}**", out.getvalue())
        return rc

    def test_f_unverifiable_exits_the_unverifiable_code(self) -> None:
        for working_tree in (True, False):
            with self.subTest(working_tree=working_tree):
                self.assertEqual(self._rc("unverifiable", working_tree=working_tree),
                                 gates.UNVERIFIABLE_RC)
        self.assertEqual(gates.UNVERIFIABLE_RC, 77)

    def test_f_fail_still_exits_1_and_pass_0(self) -> None:
        for working_tree in (True, False):
            with self.subTest(working_tree=working_tree):
                self.assertEqual(self._rc("fail", working_tree=working_tree), 1)
                self.assertEqual(self._rc("pass", working_tree=working_tree), 0)

    def test_any_other_overall_fails_closed(self) -> None:
        self.assertEqual(self._rc("garbled", working_tree=True), 1)

    def test_f_the_ci_re_gate_of_a_gating_row_that_cannot_run_exits_77(self) -> None:
        """End to end, nothing mocked: the instance CI step, ``pdca gates --working-tree``,
        over one repo-scoped gating row that cannot run its check (exit 77)."""
        self.cfg.gates_checks = [
            {"id": "C4", "tier": "C4", "label": "verify", "scope": "repo", "gating": True,
             "cmd": "echo 'tool not installed on this runner'; exit 77"}]
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli._gates(self.cfg, argparse.Namespace(promotions=False, working_tree=True,
                                                         issue_id=None))
        self.assertEqual(rc, gates.UNVERIFIABLE_RC)
        self.assertIn("**Overall (gating): unverifiable**", out.getvalue())


# -- (g): the flow's re-gate stops on it ------------------------------------------------------

_TARGET = ("org/repo", "main")
_OTHER = ("org/other", "main")
_THIRD = ("org/third", "dev")


class FoldLinesRed(_Tmp):
    """``flow._fold_lines`` with the fold, the tip read and the re-gate mocked, as the flow
    tests patch ``flow.gates.run_integration`` (tests/test_stack_squash_merge.py). A fold of
    several targets re-gates each line it pushed, in fold order, so the verdicts rank across
    targets as rows do in ``gates._finalize``: fail > unverifiable > pass."""

    def setUp(self) -> None:
        super().setUp()
        self.cfg.regate_between_waves = True

    def _fold_lines(self, *verdicts: str | None, dry: bool = False):
        """One fold over ``len(verdicts)`` targets whose re-gates answer ``verdicts`` in
        order; returns ``(red, the re-gate mock)``."""
        targets = [_TARGET, _OTHER, _THIRD][:len(verdicts)]
        folded = {tgt: (f"pdca-integration/{tgt[0]}", self.tmp / f"wt{i}")
                  for i, tgt in enumerate(targets)}
        answers = {self.tmp / f"wt{i}": v for i, v in enumerate(verdicts)}
        with mock.patch.object(integrate, "fold", return_value=folded), \
                mock.patch.object(integrate, "pushed_tip", return_value="c0ffee"), \
                mock.patch.object(gates, "run_integration",
                                  side_effect=lambda _cfg, wt, **_kw:
                                  {"overall": answers[wt]}) as regate:
            out = flow._fold_lines(self.cfg, [], dry=dry, folded_this_run={}, batch=["A"])
        self.assertEqual(len(out), 3)          # (folded, tips, red): the arity is kept
        self.assertEqual(out[0], folded)
        return out[2], regate

    def _regated(self, regate: mock.Mock) -> list[Path]:
        """The trees re-gated, in order, each under the fold's own lock (hold_lock=False)."""
        for call in regate.call_args_list:
            self.assertEqual(call.kwargs, {"hold_lock": False})
        return [call.args[1] for call in regate.call_args_list]

    def test_g_an_unverifiable_regate_is_red_with_its_verdict(self) -> None:
        red, regate = self._fold_lines("unverifiable")
        self.assertEqual(red, (_TARGET, "unverifiable"))
        regate.assert_called_once_with(self.cfg, self.tmp / "wt0", hold_lock=False)

    def test_g_a_failed_regate_is_red_with_its_verdict(self) -> None:
        red, _regate = self._fold_lines("fail")
        self.assertEqual(red, (_TARGET, "fail"))

    def test_a_passing_regate_is_not_red(self) -> None:
        red, _regate = self._fold_lines("pass")
        self.assertIsNone(red)

    def test_g_a_later_failure_outranks_a_target_that_reached_no_verdict(self) -> None:
        """A red combination is never reported as one with no verdict: the scan goes on past
        a target that reached no verdict (as it did before #1060, when only a failure ended
        it) and names the one that failed."""
        red, regate = self._fold_lines("unverifiable", "fail")
        self.assertEqual(red, (_OTHER, "fail"))
        self.assertEqual(self._regated(regate), [self.tmp / "wt0", self.tmp / "wt1"])
        red, regate = self._fold_lines("unverifiable", "pass", "fail")
        self.assertEqual(red, (_THIRD, "fail"))
        self.assertEqual(regate.call_count, 3)

    def test_the_first_failure_still_ends_the_scan(self) -> None:
        """Nothing outranks a failure, so the trees after it are not re-gated, as before."""
        red, regate = self._fold_lines("fail", "unverifiable")
        self.assertEqual(red, (_TARGET, "fail"))
        self.assertEqual(self._regated(regate), [self.tmp / "wt0"])
        red, regate = self._fold_lines("unverifiable", "fail", "fail")
        self.assertEqual(red, (_OTHER, "fail"))
        self.assertEqual(self._regated(regate), [self.tmp / "wt0", self.tmp / "wt1"])

    def test_with_no_failure_the_first_target_that_reached_no_verdict_is_named(self) -> None:
        red, regate = self._fold_lines("pass", "unverifiable")
        self.assertEqual(red, (_OTHER, "unverifiable"))
        red, regate = self._fold_lines("unverifiable", "pass", "unverifiable")
        self.assertEqual(red, (_TARGET, "unverifiable"))
        self.assertEqual(regate.call_count, 3)   # each re-gated: a later one might have failed

    def test_a_verdict_it_cannot_read_fails_closed(self) -> None:
        """Not "pass", so not green; not "unverifiable", so it ranks as a failure (the
        callers then give it the red wording)."""
        red, regate = self._fold_lines(None)
        self.assertEqual(red, (_TARGET, None))
        red, regate = self._fold_lines("unverifiable", "garbled", "fail")
        self.assertEqual(red, (_OTHER, "garbled"))
        self.assertEqual(regate.call_count, 2)

    def test_no_regate_when_it_is_off_or_dry(self) -> None:
        self.cfg.regate_between_waves = False
        red, regate = self._fold_lines("unverifiable")
        self.assertIsNone(red)
        regate.assert_not_called()
        self.cfg.regate_between_waves = True
        red, regate = self._fold_lines("unverifiable", dry=True)
        self.assertIsNone(red)
        regate.assert_not_called()


class FlowRegateStops(unittest.TestCase):
    """The two consumers of ``red``: the wave loop and the pre-wave carry, driven through
    ``flow._drive_and_act`` against real git. The publisher is NOT a stub (a stub turns every
    fold into a dry-run, which re-gates nothing)."""

    def setUp(self) -> None:
        self.fx = sb.StackFoldGit()          # the fixture's real-git setUp/tearDown and helpers
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.cfg = self.fx.cfg
        self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="command")
        self.cfg.regate_between_waves = True
        self.built: list[str] = []
        self.regated: list[Path] = []
        self._real_run = subprocess.run

    # -- fixture ---------------------------------------------------------------------------

    def _planned(self, iid: str, depends_on: str = "") -> Path:
        d = self.cfg.bundle(iid)
        sb._brief(d, extra=f"- **Depends on:** {depends_on}\n" if depends_on else "")
        return d

    def _finished(self, iid: str) -> Path:
        """``iid`` finished in an earlier run: accepted, then published with an OPEN PR."""
        d = self.cfg.bundle(iid)
        sb._brief(d)
        sb._accept(d)
        self.fx._publish(iid, {f"{iid.lower()}.txt": f"{iid}\n"})
        self.assertEqual(state.state(d), state.COMPLETE)
        return d

    # -- stubs -----------------------------------------------------------------------------

    def _gh_stub(self, args, *a, **kw):
        """``gh pr view <url> --json …`` answers OPEN at the branch's tip on origin;
        everything else runs for real."""
        if not (isinstance(args, list) and args[:1] == ["gh"]):
            return self._real_run(args, *a, **kw)
        iid = str(args[3]).rsplit("/", 1)[-1] if len(args) > 3 else ""
        head = self.fx._tip(f"fix/{iid}") if iid and self.fx._has(f"fix/{iid}") else ""
        out = json.dumps({"state": "OPEN", "headRefOid": head})
        return subprocess.CompletedProcess(args, 0, out, "")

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
        else the base), push it, record it."""
        tip, line = publish.read_stack_base_tip(d), publish.read_stack_base(d)
        self.fx._publish(d.name.removeprefix("issue_"), {f"{d.name}.txt": d.name + "\n"},
                         cut_from=tip or (f"origin/{line}" if line else "origin/main"))
        return True

    def _run(self, drive: list[Path], batch: list[str], *, overall: str) -> None:
        """One run of ``drive`` asked for ``batch``; every re-gate answers ``overall``."""
        self.line = integrate.integration_branch(self.cfg, "main", batch)

        def regate(cfg, wt, *, hold_lock=True):
            self.regated.append(wt)
            return {"overall": overall}

        err, out = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(subprocess, "run", self._gh_stub))
            stack.enter_context(mock.patch.object(flow, "_drive_wave", self._drive_wave))
            stack.enter_context(mock.patch.object(flow, "_publish_bundle",
                                                  self._publish_bundle))
            stack.enter_context(mock.patch.object(publish, "draft_texts",
                                                  lambda *a, **k: True))
            stack.enter_context(mock.patch.object(gates, "run_integration", regate))
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(err))
            self.results = flow._drive_and_act(self.cfg, drive, do_publish=True,
                                               do_act=False, by="T", today=TODAY,
                                               batch=batch)
        self.err, self.out = err.getvalue(), out.getvalue()
        self.assertNotIn("Traceback", self.err)

    # -- the wave loop -----------------------------------------------------------------------

    def _two_waves(self, overall: str) -> None:
        """U, then W (``Depends on: U``): the fold after wave 0 is re-gated."""
        self._run([self._planned("U"), self._planned("W", "U")], ["U", "W"], overall=overall)
        self.assertEqual(self.results["U"], state.COMPLETE)
        self.assertEqual(len(self.regated), 1, self.err)

    def test_g_the_wave_loop_stops_on_an_unverifiable_regate_under_its_own_message(self):
        self._two_waves("unverifiable")
        self.assertIn(_WAVE_UNVERIFIABLE, self.err)
        self.assertIn(_WAVE_STOPS, self.err)
        self.assertNotIn("re-gate FAILED", self.err)
        self.assertNotIn("a combination is red", self.err)
        self.assertNotIn("issue_W", self.built)   # no later wave builds on it
        self.assertEqual(self.results["W"], state.PLANNED)

    def test_g_the_wave_loop_stops_on_a_red_regate_under_its_failed_message(self):
        self._two_waves("fail")
        self.assertIn(_WAVE_FAILED, self.err)
        self.assertIn(_WAVE_STOPS, self.err)
        self.assertNotIn("UNVERIFIABLE", self.err)
        self.assertNotIn("issue_W", self.built)
        self.assertEqual(self.results["W"], state.PLANNED)

    def test_a_green_regate_lets_the_next_wave_build(self):
        self._two_waves("pass")
        self.assertNotIn("STOPPING", self.err)
        self.assertIn("issue_W", self.built)
        self.assertEqual(self.results["W"], state.COMPLETE)

    # -- the pre-wave carry ------------------------------------------------------------------

    def _carry(self, overall: str) -> str:
        """P finished in an earlier run; D ``Depends on: P``. The carry folds P onto the
        line and re-gates it. Returns the stderr line that holds D for P."""
        self._finished("P")
        self._run([self._planned("D", "P")], ["P", "D"], overall=overall)
        self.assertEqual(len(self.regated), 1, self.err)
        self.assertNotIn("issue_D", self.built)
        self.assertEqual(self.results["D"], state.PLANNED)
        lines = [x for x in self.err.splitlines() if "issue_P" in x and "issue_D" in x]
        self.assertEqual(len(lines), 1, self.err)
        return lines[0]

    def test_g_the_carry_holds_its_dependent_when_the_regate_reaches_no_verdict(self):
        said = self._carry("unverifiable")
        self.assertIn(f"the re-gate of {self.line} carrying it reached no verdict", said)
        self.assertNotIn("carrying it is red", self.err)

    def test_the_carry_keeps_its_red_reason_for_a_red_regate(self):
        said = self._carry("fail")
        self.assertIn(f"the re-gate of {self.line} carrying it is red", said)
        self.assertNotIn("reached no verdict", self.err)


# -- (h): revalidate calls a lost verdict a loss of verification ------------------------------

class RevalidateLostVerification(_Tmp):

    def _frozen(self, iid: str, *rows: dict) -> Path:
        """A bundle whose frozen check-gates.json / .md hold ``rows``."""
        d = self.cfg.bundle(iid)
        d.mkdir(parents=True)
        gates._finalize(list(rows), name=d.name, write_to=d)
        return d

    def _revalidate(self, d: Path, *rows: dict) -> dict:
        """``revalidate`` with the current engine's re-gate answering ``rows``."""
        fresh = gates._finalize(list(rows), name=d.name, write_to=None)
        before = {p.name: p.read_bytes() for p in d.iterdir()}
        with mock.patch.object(gates, "run_gates_dry", return_value=fresh) as dry:
            result = revalidate.revalidate(self.cfg, d, TODAY)
        dry.assert_called_once()
        stamp = f"revalidation-{TODAY}.json"
        # Writes its own dated stamp and nothing else: the frozen record is untouched.
        self.assertEqual(sorted(p.name for p in d.iterdir()), sorted([*before, stamp]))
        for name, blob in before.items():
            self.assertEqual((d / name).read_bytes(), blob, name)
        self.assertEqual(json.loads((d / stamp).read_text(encoding="utf-8")), result)
        return result

    def test_h_a_frozen_gating_pass_now_unverifiable_is_lost_verification(self) -> None:
        d = self._frozen("LV", _row("pass"))
        result = self._revalidate(d, _row("unverifiable"))
        self.assertIs(result.get("lost_verification"), True)
        self.assertIs(result["regression"], False)
        self.assertIs(result["changed"], True)
        md = revalidate.render_md(result)
        self.assertIn("**LOST VERIFICATION — a frozen gating PASS is now UNVERIFIABLE.**", md)
        self.assertNotIn("deltas found", md)
        self.assertNotIn("REGRESSION", md)

    def test_h_unverifiable_to_unverifiable_is_no_loss(self) -> None:
        d = self._frozen("UU", _row("unverifiable"))
        result = self._revalidate(d, _row("unverifiable"))
        self.assertIs(result.get("lost_verification"), False)
        self.assertIs(result["changed"], False)
        self.assertIn("no change", revalidate.render_md(result))

    def test_a_pass_to_fail_stays_a_regression_and_wins_the_verdict(self) -> None:
        d = self._frozen("PF", _row("pass"))
        result = self._revalidate(d, _row("fail"))
        self.assertIs(result["regression"], True)
        self.assertIs(result.get("lost_verification"), False)
        d = self._frozen("BOTH", _row("pass"), _row("pass", element="T1"))
        result = self._revalidate(d, _row("fail"), _row("unverifiable", element="T1"))
        self.assertIs(result["regression"], True)
        self.assertIs(result.get("lost_verification"), True)
        md = revalidate.render_md(result)
        self.assertIn("**REGRESSION — a frozen PASS is now FAIL.**", md)
        self.assertNotIn("LOST VERIFICATION", md)

    def test_a_non_gating_pass_to_unverifiable_is_only_a_delta(self) -> None:
        d = self._frozen("NG", _row("pass", gating=False))
        result = self._revalidate(d, _row("unverifiable", gating=False))
        self.assertIs(result.get("lost_verification"), False)
        self.assertIn("**deltas found.**", revalidate.render_md(result))

    def test_a_row_promoted_since_its_advisory_pass_lost_no_gating_pass(self) -> None:
        """The frozen row passed as ADVISORY and gates only since: no frozen gating PASS
        existed, so the banner that names one must not appear. The change is a delta, and
        the current rollup is what says the bundle no longer verifies."""
        d = self._frozen("PROMOTED", _row("pass", gating=False))
        result = self._revalidate(d, _row("unverifiable"))
        self.assertIs(result.get("lost_verification"), False)
        self.assertIs(result["regression"], False)
        self.assertIs(result["changed"], True)
        self.assertEqual((result["frozen_overall"], result["current_overall"]),
                         ("pass", "unverifiable"))
        md = revalidate.render_md(result)
        self.assertIn("**deltas found.**", md)
        self.assertNotIn("LOST VERIFICATION", md)

    def test_a_row_demoted_since_its_gating_pass_is_only_a_delta(self) -> None:
        """Gating when it passed, advisory now. The same row going PASS→FAIL is no
        `regression` (it reads today's gating bit), so PASS→UNVERIFIABLE, the weaker change,
        is no loss of verification either: a delta, as for any advisory row."""
        d = self._frozen("DEMOTED", _row("pass"))
        result = self._revalidate(d, _row("fail", gating=False))
        self.assertIs(result["regression"], False)
        d = self._frozen("DEMOTED_UNV", _row("pass"))
        result = self._revalidate(d, _row("unverifiable", gating=False))
        self.assertIs(result.get("lost_verification"), False)
        self.assertIn("**deltas found.**", revalidate.render_md(result))

    # -- the same, end to end: real gate commands, nothing mocked ------------------------------

    def _frozen_by_a_real_gate(self, iid: str, *, gating: bool) -> Path:
        """A bundle frozen by ``gates.run_gates`` over one real C4 row that passes (``true``),
        as tests/test_revalidate.py freezes one."""
        d = self.cfg.bundle(iid)
        d.mkdir(parents=True)
        (d / "brief.md").write_text("- **Slug:** reval\n", encoding="utf-8")
        (d / "patch.diff").write_text("--- a\n+++ b\n", encoding="utf-8")
        self.cfg.gates_checks = [{**_C4_GATE, "gating": gating, "cmd": "true"}]
        frozen = gates.run_gates(d, self.cfg)
        self.assertEqual(self._c4(frozen)["result"], "pass")
        return d

    @staticmethod
    def _c4(result: dict) -> dict:
        return next(r for r in result["rows"] if r.get("element") == "C4")

    def test_h_a_real_gating_pass_whose_gate_now_cannot_run_lost_verification(self) -> None:
        d = self._frozen_by_a_real_gate("REAL", gating=True)
        self.cfg.gates_checks = [{**_C4_GATE, "gating": True, "cmd": "exit 77"}]
        result = revalidate.revalidate(self.cfg, d, TODAY)
        self.assertEqual((self._c4(result)["old"], self._c4(result)["new"]),
                         ("pass", "unverifiable"))
        self.assertIs(result.get("lost_verification"), True)
        self.assertIn("**LOST VERIFICATION — a frozen gating PASS is now UNVERIFIABLE.**",
                      revalidate.render_md(result))

    def test_a_real_advisory_pass_promoted_then_exiting_77_is_no_lost_gating_pass(self) -> None:
        d = self._frozen_by_a_real_gate("REAL_PROMOTED", gating=False)
        self.cfg.gates_checks = [{**_C4_GATE, "gating": True, "cmd": "exit 77"}]
        result = revalidate.revalidate(self.cfg, d, TODAY)
        row = self._c4(result)
        self.assertEqual((row["old"], row["new"], row["gating"]), ("pass", "unverifiable", True))
        self.assertIs(result.get("lost_verification"), False)
        self.assertNotIn("LOST VERIFICATION", revalidate.render_md(result))


if __name__ == "__main__":
    unittest.main()
