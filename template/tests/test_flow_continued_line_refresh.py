"""A re-issued stack-mode run's carry brings a line it continues up to date with the base
(#893).

The pre-wave carry (#646) continues the line an earlier run of the batch left on origin, so
before #893 that line kept the base it was cut from: a dependent whose prerequisite merged
into the base after the cut was held (#655), and the only way out was to delete the line on
origin. Now the carry's fold merges ``origin/main`` into a line it continues, as its LAST
merge — after every bundle is merged and judged on the line as found, before the one push —
with one signed-off merge commit, so the push stays a fast-forward. It keeps that merge only
when it is clean and loses none of the work folded onto the line (#894). Otherwise
it undoes it, pushes what it pushed before #893, and, once that push succeeded, prints ONE
``integrate: refresh dropped — `` line with the cause and the step. The in-run wave folds,
a fresh line and a run with no carry never take the base in.

These cases drive ``flow._drive_and_act`` against real git: the ``StackFoldGit`` fixture of
tests/test_integrate_stack_bases.py (a bare ``origin``, a primary checkout and a scratch
clone that plays the maintainer), loaded by path, as tests/test_flow_merged_prereq_on_line.py
does. The build and sign-off leaves are stubbed, ``flow._publish_bundle`` is the fixture's
``_publish``, and ``gh`` is answered by a stub in front of ``subprocess.run``. The publisher
is NOT a stub (a stub turns every fold into a dry-run), except in the dry-run case.

Only modules are imported (never a symbol the fix adds), so with the production change
reverted these cases still load and run — and fail on their assertions.
    cd template && PYTHONPATH=src python3 -m unittest tests.test_flow_continued_line_refresh
"""

from __future__ import annotations

import dataclasses
import importlib.util
import io
import json
import subprocess
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import flow, gates, integrate, publish, state

_SPEC = importlib.util.spec_from_file_location(
    "stack_bases_fixture", Path(__file__).with_name("test_integrate_stack_bases.py"))
sb = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sb)

TODAY = "2026-12-08"
DROPPED = "integrate: refresh dropped — "
BASE = "origin/main"
# D builds on the run's line: `Stacks on: W` beside `Depends on: W` is a seam (#727).
MERGED_EDGE = "- **Depends on:** W\n- **Depends on (merged):** P\n- **Stacks on:** W\n"


class ContinuedLineRefresh(unittest.TestCase):

    def setUp(self) -> None:
        self.fx = sb.StackFoldGit()          # the fixture's real-git setUp/tearDown and helpers
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.cfg = self.fx.cfg
        self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="command")
        self.gh: dict[str, str] = {}          # PR state by id
        self.merge_oid: dict[str, str] = {}   # id → the commit its PR merge put on main
        self.gh_fail_merge_commit = False     # `gh … --json …mergeCommit` exits 1
        self.seen: dict[str, tuple[str, str]] = {}   # bundle → (stack base, recorded tip)
        self.after_first_fold = None          # run once, after the run's first fold
        self._real_run = subprocess.run

    # -- fixture ---------------------------------------------------------------------------

    def _finished(self, iid: str, files: dict[str, str]) -> Path:
        """``iid`` finished in an earlier run: accepted, published (``fix/<iid>`` cut from
        main and pushed), its PR OPEN."""
        d = self.cfg.bundle(iid)
        sb._brief(d)
        sb._accept(d)
        self.fx._publish(iid, files)
        self.assertEqual(state.state(d), state.COMPLETE)
        self.gh[iid] = "OPEN"
        return d

    def _planned(self, iid: str, extra: str = "") -> Path:
        d = self.cfg.bundle(iid)
        sb._brief(d, extra=extra)
        return d

    def _merge(self, iid: str) -> None:
        """The maintainer merges ``iid``'s PR into main with a merge commit."""
        self.fx._merge_pr(iid)
        self.gh[iid], self.merge_oid[iid] = "MERGED", self.fx._tip("main")

    def _earlier_fold(self, bundles: list[Path], batch: list[str]) -> str:
        """An earlier run of ``batch`` folded ``bundles`` onto its line; returns that tip."""
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            integrate.fold(self.cfg, bundles, folded_this_run={}, batch=batch)
        return self.fx._tip(integrate.integration_branch(self.cfg, "main", batch))

    def _base_conflicts(self) -> tuple[list[Path], list[str], str]:
        """(ii)'s history. An earlier run of [P, D, E] left P on its line (``old``). Q,
        finished out of the batch, then merges into main, and main adds P's file with
        other content, so origin/main does not merge onto the line. D (``Depends on: P``,
        ``Depends on (merged): Q``) is cut from the line, which must have Q's merge; E
        (``Depends on: P``) needs only P's head, which is on the line. Returns the drive
        set, the batch and ``old``."""
        batch = ["P", "D", "E"]
        p = self._finished("P", {"p.txt": "p\n"})
        self._finished("Q", {"q.txt": "q\n"})
        old = self._earlier_fold([p], batch)
        self._merge("Q")
        self.fx._push_from_human({"p.txt": "main\n"}, to="main")
        d = self._planned("D", "- **Depends on:** P\n- **Depends on (merged):** Q\n")
        e = self._planned("E", "- **Depends on:** P\n")
        return [d, e], batch, old

    def _w_reverted_on_main(self, *, fast_forward: bool) -> tuple[str, Path]:
        """An earlier run of [W, D] left W on its line (``old``). Main then takes W's work —
        with a merge commit, or (``fast_forward``) by moving main to W's own commit, which
        puts that commit on main's first-parent chain — and reverts it. Returns ``old`` and
        D (``Depends on: W``)."""
        w = self._finished("W", {"w.txt": "w\n"})
        old = self._earlier_fold([w], ["W", "D"])
        if fast_forward:
            head = self.fx._tip("fix/W")
            sb._git(self.fx.human, "fetch", "-q", "origin")
            sb._git(self.fx.human, "push", "-q", "origin",
                    "refs/remotes/origin/fix/W:refs/heads/main")
            self.assertEqual(self.fx._tip("main"), head)
            self.gh["W"], self.merge_oid["W"] = "MERGED", head
            self.fx._revert_on_main(head)
        else:
            self._merge("W")
            self.fx._revert_on_main("-m", "1", "HEAD")
        return old, self._planned("D", "- **Depends on:** W\n")

    # -- stubs -----------------------------------------------------------------------------

    def _gh_stub(self, args, *a, **kw):
        """``gh pr view <url> --json <fields>`` answered from ``self.gh`` / ``merge_oid``:
        the PR head is the branch's tip on origin. Everything else runs for real."""
        if not (isinstance(args, list) and args[:1] == ["gh"]):
            return self._real_run(args, *a, **kw)
        iid = str(args[3]).rsplit("/", 1)[-1]
        if "mergeCommit" in str(args[-1]) and self.gh_fail_merge_commit:
            return subprocess.CompletedProcess(args, 1, "", "gh: HTTP 502")
        head = self.fx._tip(f"fix/{iid}") if self.fx._has(f"fix/{iid}") else ""
        oid = self.merge_oid.get(iid)
        out = json.dumps({"state": self.gh.get(iid, "OPEN"), "headRefOid": head,
                          "mergeCommit": {"oid": oid} if oid else None})
        return subprocess.CompletedProcess(args, 0, out, "")

    def _drive_wave(self, cfg, wave: list[Path], **_kw) -> int:
        """Build and accept each bundle, recording what it was built on."""
        for d in wave:
            self.seen[d.name] = (publish.read_stack_base(d), publish.read_stack_base_tip(d))
            (d / "patch.diff").write_text(sb._new_file_patch(f"{d.name}.txt", d.name),
                                          encoding="utf-8")
            sb._accept(d)
        return 1

    def _publish_bundle(self, cfg, d: Path, **_kw) -> bool:
        """What publish does: cut the PR branch from the recorded line tip (else the base),
        push it, record it."""
        tip, line = publish.read_stack_base_tip(d), publish.read_stack_base(d)
        self.fx._publish(d.name.removeprefix("issue_"), {f"{d.name}.txt": d.name + "\n"},
                         cut_from=tip or (f"origin/{line}" if line else "origin/main"))
        return True

    def _run(self, drive: list[Path], batch: list[str], *, regate=None) -> None:
        """One run: drive ``drive`` with the run asked for ``batch``; ``regate`` stands in
        for ``gates.run_integration``."""
        self.line = integrate.integration_branch(self.cfg, "main", batch)
        self.seen = {}
        real_fold = integrate.fold

        def fold(*a, **kw):
            out = real_fold(*a, **kw)
            hook, self.after_first_fold = self.after_first_fold, None
            if hook is not None:
                hook()
            return out

        err, out = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(subprocess, "run", self._gh_stub))
            stack.enter_context(mock.patch.object(flow, "_drive_wave", self._drive_wave))
            stack.enter_context(mock.patch.object(flow, "_publish_bundle",
                                                  self._publish_bundle))
            stack.enter_context(mock.patch.object(publish, "draft_texts",
                                                  lambda *a, **k: True))
            stack.enter_context(mock.patch.object(integrate, "fold", fold))
            if regate is not None:
                stack.enter_context(mock.patch.object(gates, "run_integration", regate))
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(err))
            self.results = flow._drive_and_act(self.cfg, drive, do_publish=True,
                                               do_act=False, by="T", today=TODAY,
                                               batch=batch)
        self.err, self.out = err.getvalue(), out.getvalue()
        self.assertNotIn("Traceback", self.err)

    # -- assertions ------------------------------------------------------------------------

    def _kept(self, old: str, heads: list[str]) -> str:
        """The refresh was kept: no warning, and the line's tip on origin is a new commit
        with ``old`` (so the push was unforced) and origin/main's tip below it. Beyond those
        and the carried branches ``heads``, it adds only merge commits: ONE taking
        origin/main in, any other a bundle's. Returns the tip."""
        self.assertNotIn("refresh dropped", self.err)
        t = self.fx._tip(self.line)
        self.assertNotEqual(t, old, self.err)
        self.assertTrue(self.fx._ancestor(old, t))
        self.assertTrue(self.fx._ancestor(self.fx._tip("main"), t), self.err)
        subjects = []
        for c in sb._git(self.fx.origin, "rev-list", t, "--not", old, "main", *heads).split():
            parents = sb._git(self.fx.origin, "rev-list", "--parents", "-n", "1", c).split()
            self.assertGreater(len(parents), 2, c)        # the commit and 2+ parents
            subjects.append(sb._git(self.fx.origin, "log", "-1", "--format=%s", c).strip())
        base = [s for s in subjects if s.startswith(f"pdca-integrate: {BASE}")]
        self.assertEqual(len(base), 1, subjects)
        for s in subjects:
            if s not in base:
                self.assertRegex(s, r"^pdca-integrate: issue_\w+$")
        return t

    def _dropped(self, *parts: str) -> str:
        """The refresh was dropped: ONE stderr line says so, naming the line, origin/main
        and ``parts``, and origin/main's tip is not below the line's tip on origin. Returns
        that line."""
        lines = [x for x in self.err.splitlines() if x.startswith(DROPPED)]
        self.assertEqual(len(lines), 1, self.err)
        for part in (self.line, BASE, *parts):
            self.assertIn(part, lines[0])
        self.assertFalse(self.fx._ancestor(self.fx._tip("main"), self.line))
        return lines[0]

    def _removal_step(self) -> tuple[str, ...]:
        """The step a dropped removal gives, whether or not a bundle is named."""
        return ("The line keeps that work",
                f"put it back on {BASE} (revert the revert), then re-run",
                "If the removal was meant, re-issue without the bundle whose work it is",
                f"deleting {self.line} on origin builds on {BASE} without that work")

    def _built_on(self, iid: str) -> str:
        """``iid`` was built on the run's line and is COMPLETE; returns the tip it was cut
        from."""
        self.assertIn(f"issue_{iid}", self.seen, self.err)
        base, tip = self.seen[f"issue_{iid}"]
        self.assertEqual(base, self.line, self.err)
        self.assertEqual(self.results[iid], state.COMPLETE)
        return tip

    def _held(self, iid: str, prereq: str) -> str:
        """``iid`` was never built and is left PLANNED, and ONE stderr line holds it for
        ``prereq``. Returns that line."""
        self.assertNotIn(f"issue_{iid}", self.seen, self.err)
        self.assertEqual(self.results[iid], state.PLANNED)
        lines = [x for x in self.err.splitlines()
                 if x.startswith(f"flow: issue_{iid} held") and f"issue_{prereq}" in x]
        self.assertEqual(len(lines), 1, self.err)
        return lines[0]

    def _not_carried(self, iid: str) -> str:
        """The ONE stderr line saying finished ``iid`` is not carried."""
        lines = [x for x in self.err.splitlines() if x.startswith(
            f"flow: issue_{iid} (finished in an earlier run) is not carried")]
        self.assertEqual(len(lines), 1, self.err)
        return lines[0]

    # -- (i) and (viii): the main case, and the hold that points at it --------------------

    def test_the_re_run_brings_the_line_up_to_date_and_builds_the_dependent(self):
        # (i) An earlier run of [W, D] left its line on origin, cut before P's PR merged into
        # main; it held D (#655). Before #893 the re-run with the line still there continued
        # it as found, held D again and left the line at `old`.
        self._finished("P", {"p.txt": "p\n"})
        self.after_first_fold = lambda: self._merge("P")
        d = self._planned("D", MERGED_EDGE)
        self._run([self._planned("W"), d], ["W", "D"])
        self._held("D", "P")
        old = self.fx._tip(self.line)
        self._run([d], ["W", "D"])                   # the line still on origin, nothing deleted
        self.assertIn("carried issue_W", self.err)
        t = self._kept(old, ["fix/W"])
        self.assertEqual(self._built_on("D"), t)
        self.assertTrue(self.fx._ancestor(self.merge_oid["P"], t))
        self.assertNotIn("does not have that merge", self.err)

    def test_the_hold_for_a_line_without_the_merge_points_at_the_re_run(self):
        # (viii) The #655 hold, where the line is known to lack the merge.
        self._finished("P", {"p.txt": "p\n"})
        self.after_first_fold = lambda: self._merge("P")
        self._run([self._planned("W"), self._planned("D", MERGED_EDGE)], ["W", "D"])
        said = self._held("D", "P")
        self.assertIn("does not have that merge", said)
        self.assertIn(f"delete {self.line} on origin, then re-run", said)
        self.assertNotIn("may continue it", said)
        self.assertIn(f"re-run with the same ids once this run ends: that run brings "
                      f"{self.line} up to date with main before wave 0 and builds issue_D "
                      f"once the line has the merge", said)
        self.assertIn("If it reports the refresh dropped, its warning gives the step", said)

    def test_the_hold_for_a_line_not_known_to_lack_the_merge_is_unchanged(self):
        # (viii) The merge commit cannot be read, so a refreshed line may not count either.
        self._finished("P", {"p.txt": "p\n"})
        self._merge("P")
        self.gh_fail_merge_commit = True
        self._run([self._planned("W"), self._planned("D", MERGED_EDGE)], ["W", "D"])
        said = self._held("D", "P")
        self.assertIn("is not known to have that merge", said)
        self.assertIn(f"once this run ends delete {self.line} on origin, then re-run: a "
                      f"re-run that finds the line on origin may continue it and hold "
                      f"issue_D again", said)
        self.assertNotIn("refresh", said)

    # -- (ii)-(iv): dropped -----------------------------------------------------------------

    def test_a_base_that_conflicts_with_the_line_is_dropped(self):
        # (ii) The line is pushed as before #893, and says why once.
        drive, batch, old = self._base_conflicts()
        self._run(drive, batch)
        self._dropped("conflicts in p.txt", f"update the PR branch that changed p.txt from "
                      f"{BASE} (resolving the conflict), then re-run")
        self.assertEqual(self.fx._tip(self.line), old)
        self.assertIn("carried issue_P", self.err)
        self.assertEqual(self._built_on("E"), old)    # P's head is on the line: E builds
        said = self._held("D", "Q")                   # Q's merge is not: D is held (#655)
        self.assertIn("does not have that merge", said)
        self.assertIn(f"brings {self.line} up to date with main before wave 0", said)

    def test_a_base_that_would_remove_a_bundles_work_is_dropped(self):
        # (iii) Main merged W's PR, then reverted that merge: taking it in removes w.txt.
        old, d = self._w_reverted_on_main(fast_forward=False)
        self._run([d], ["W", "D"])
        self._dropped("would remove issue_W's work", "w.txt (issue_W)", *self._removal_step())
        self.assertEqual(self.fx._tip(self.line), old)
        self.assertIn("carried issue_W", self.err)
        self.assertEqual(self.fx._show(self._built_on("D"), "w.txt"), "w\n")

    def test_a_removal_of_a_fast_forwarded_bundles_work_names_it_and_gets_the_same_step(self):
        # (iii-b) Main moved to W's own commit, then reverted it: W's commit is on main's
        # first-parent chain, but W's own first-parent commits down to the point its branch
        # was recorded cut from are folded work (#894), so W is named. Deleting the line is
        # not called safe.
        old, d = self._w_reverted_on_main(fast_forward=True)
        self._run([d], ["W", "D"])
        said = self._dropped("would remove issue_W's work", "w.txt (issue_W)",
                             *self._removal_step())
        for wrong in ("loses no", "no bundle's work", "came onto the line from"):
            self.assertNotIn(wrong, said)
        self.assertEqual(self.fx._tip(self.line), old)
        self.assertEqual(self.fx._show(self._built_on("D"), "w.txt"), "w\n")

    def test_a_base_that_conflicts_with_a_bundle_this_fold_merged_is_dropped(self):
        # (iv) W merges onto the line; main then conflicts with W's file. The line gets
        # W's merge, as before #893, and no base.
        batch = ["X", "W", "D"]
        x = self._finished("X", {"x.txt": "x\n"})
        self._finished("W", {"w.txt": "w\n"})
        old = self._earlier_fold([x], batch)
        self.fx._push_from_human({"w.txt": "main\n"}, to="main")
        self._run([self._planned("D", "- **Depends on:** W, X\n")], batch)
        self._dropped("conflicts in w.txt", "update the PR branch that changed w.txt")
        self.assertIn("carried issue_X, issue_W", self.err)
        tip = self.fx._tip(self.line)
        parents = sb._git(self.fx.origin, "rev-list", "--parents", "-n", "1", tip).split()[1:]
        self.assertEqual(parents, [old, self.fx._tip("fix/W")])       # old plus W's merge
        self.assertEqual(self._built_on("D"), tip)

    # -- (iv-b), (vi): kept, or nothing to do -------------------------------------------------

    def test_a_skip_the_refresh_did_not_cause_keeps_it(self):
        # (iv-b) Y conflicts with X on the line as found: skipped and named (#694), as
        # before. The base merges cleanly onto what the fold kept.
        batch = ["X", "W", "Y", "D"]
        x = self._finished("X", {"x.txt": "x\n"})
        self._finished("W", {"w.txt": "w\n"})
        self._finished("Y", {"x.txt": "y\n"})
        old = self._earlier_fold([x], batch)
        self.fx._push_from_human({"m.txt": "m\n"}, to="main")
        self._run([self._planned("D", "- **Depends on:** W, X\n")], batch)
        said = self._not_carried("Y")
        self.assertIn("its change conflicts with issue_X's (x.txt), finished in this batch",
                      said)
        self.assertIn("declare `Conflicts with: X` in issue_Y's brief", said)
        self.assertIn("carried issue_X, issue_W (", self.err)
        t = self._kept(old, ["fix/X", "fix/W"])
        self.assertEqual(self._built_on("D"), t)

    def test_a_line_that_has_the_base_is_left_as_it_is(self):
        # (vi) No new commit, no warning.
        w = self._finished("W", {"w.txt": "w\n"})
        old = self._earlier_fold([w], ["W", "D"])
        self._run([self._planned("D", "- **Depends on:** W\n")], ["W", "D"])
        self.assertIn("carried issue_W", self.err)
        self.assertNotIn("refresh dropped", self.err)
        self.assertEqual(self.fx._tip(self.line), old)
        self.assertEqual(self._built_on("D"), old)

    # -- (v): a red re-gate ---------------------------------------------------------------------

    def _red_regate(self, *, main_moves: bool) -> str:
        """W finished on an earlier run's line, main moved (or not), and the re-gate of the
        carried line is red. Returns W's line."""
        self.cfg.regate_between_waves = True
        w = self._finished("W", {"w.txt": "w\n"})
        self._earlier_fold([w], ["W", "D"])
        if main_moves:
            self.fx._push_from_human({"m.txt": "m\n"}, to="main")
        self._run([self._planned("D", "- **Depends on:** W\n")], ["W", "D"],
                  regate=lambda _cfg, _wt, **_kw: {"overall": "fail"})
        self.assertEqual(self.results["D"], state.PLANNED)
        said = self._not_carried("W")
        self.assertIn(f"the re-gate of {self.line} carrying it is red", said)
        return said

    def test_a_red_regate_after_a_kept_refresh_names_the_base(self):
        said = self._red_regate(main_moves=True)
        self.assertIn(f"this run merged {BASE} into {self.line} before the re-gate — {BASE} "
                      f"itself may be red", said)
        self.assertIn(f"delete {self.line} on origin unless this run's own fold already "
                      f"replaced it, then re-issue", said)
        self.assertNotIn("get issue_W's PR open", said)

    def test_a_red_regate_with_no_refresh_keeps_todays_text(self):
        said = self._red_regate(main_moves=False)
        self.assertNotIn("this run merged", said)
        self.assertIn("get issue_W's PR open", said)

    # -- (vii): a dry-run ---------------------------------------------------------------------

    def test_a_dry_run_plans_the_merge_once_and_pushes_nothing(self):
        self._finished("P", {"p.txt": "p\n"})
        d = self._planned("D", "- **Depends on:** P\n")
        e = self._planned("E", "- **Depends on:** D\n")
        self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="stub")
        self._run([d, e], ["P", "D", "E"])
        self.assertEqual(self.out.count("integrate --dry-run — fold"), 2, self.out)  # + wave 0
        merges = [x for x in self.out.splitlines() if "merge" in x and BASE in x]
        self.assertEqual(len(merges), 1, self.out)
        self.assertIn(f"git merge --no-ff --signoff {BASE}", merges[0])
        self.assertIn(f"if origin has {self.line} and it lacks {BASE}", merges[0])
        self.assertFalse(self.fx._has(self.line))

    # -- (ix), (xi): a drop that cannot be made, a refused push -------------------------------

    def test_a_drop_that_cannot_put_the_line_back_stops_the_fold(self):
        # (ix) The line must go back before the push: one that will not stops the fold, and
        # the carry holds every clean id, as for any failed fold.
        drive, batch, old = self._base_conflicts()
        broken = integrate._LineBroken("could not reset the line (test)")
        with mock.patch.object(integrate, "_reset_line", side_effect=broken) as reset:
            self._run(drive, batch)
        reset.assert_called()
        self.assertEqual(self.fx._tip(self.line), old)
        self.assertNotIn("refresh dropped", self.err)
        self.assertNotIn("flow: carried", self.err)
        said = self._not_carried("P")
        self.assertIn("could not reset the line (test)", said)
        self.assertIn("get issue_P's PR open", said)
        self.assertEqual((self.results["D"], self.results["E"]), (state.PLANNED, state.PLANNED))

    def test_a_refused_push_prints_no_refresh_warning(self):
        # (xi) The #591 refusal, as before: the warning prints only once the push succeeded.
        drive, batch, old = self._base_conflicts()
        real = integrate._git

        def git(repo: Path, *args: str) -> int:
            return 1 if args[:1] == ("push",) else real(repo, *args)

        with mock.patch.object(integrate, "_git", git):
            self._run(drive, batch)
        self.assertNotIn("refresh dropped", self.err)
        said = self._not_carried("P")
        self.assertIn(f"could not push {self.line} to origin", said)
        self.assertIn("get issue_P's PR open", said)
        self.assertEqual(self.fx._tip(self.line), old)

    # -- (x): no carry, no refresh ----------------------------------------------------------

    def test_a_re_run_with_no_carry_starts_its_line_fresh(self):
        # D's only edges to finished work are `Depends on (merged): P` and a `Stacks on`
        # seam, so the re-run carries nothing: its first fold replaces the line from main.
        self._finished("P", {"p.txt": "p\n"})
        self.after_first_fold = lambda: self._merge("P")
        batch = ["W", "D", "E"]
        d = self._planned("D", "- **Depends on (merged):** P\n- **Stacks on:** W\n")
        e = self._planned("E", "- **Depends on:** D\n")
        self._run([self._planned("W"), d, e], batch)
        self._held("D", "P")
        old = self.fx._tip(self.line)
        self._run([d, e], batch)
        self.assertNotIn("flow: carried", self.err)
        self.assertNotIn("refresh dropped", self.err)
        self.assertEqual(self.seen["issue_D"], ("", ""))           # cut from the base
        self.assertEqual(self.results["D"], state.COMPLETE)
        tip = self.fx._tip(self.line)
        self.assertFalse(self.fx._ancestor(old, tip))             # replaced: force-pushed
        self.assertTrue(self.fx._ancestor(self.fx._tip("main"), tip))
        self.assertEqual(self.results["E"], state.COMPLETE)


if __name__ == "__main__":
    unittest.main()
