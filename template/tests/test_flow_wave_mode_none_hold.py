"""Under `[driver].wave_mode = "none"` a dependent is held until its prerequisite merges (#844).

927 refused every dependency edge under "none". Here a dependent (`Depends on`, `Depends on
(merged)` and `Stacks on` alike, its prerequisite in the batch or out of it) is built only
once the prerequisite's accepted work has merged into the dependent's own target base, judged
once, before it is built (`flow._runnable`): the prerequisite is COMPLETE, its record passes
the no-PR check (#926), its PR reads MERGED, and `<base_remote>/<base>` as fetched has the
PR's merge commit or its head. Until then the dependent is held (`"unmerged"`, exit 3) and
the human merges, then re-runs. A cause that is not a wait for a merge fails the run (exit
1), and an edge that can never land on the dependent's base is refused up front (exit 2).

The flow cases drive the whole CLI route, `cli._flow` → `flow.flow_ids` (`flow.flow_batch`
for the sweep), on the `StackFoldGit` fixture of tests/test_integrate_stack_bases.py (a bare
`origin`, a primary checkout, and a clone where the maintainer merges), loaded by path. Only
the build and sign-off (`flow._drive_wave`) and the publish texts (`publish.draft_texts`) are
stubbed, and `gh` is answered by a stub in front of `subprocess.run` that keeps each PR's
state, head and merge commit. Publish and every git step are real. Only modules are
imported, so with the production change reverted these cases still load and run, and fail:
there every batch with an edge is refused under "none" (exit 2).
    cd template && PYTHONPATH=src python3 -m unittest tests.test_flow_wave_mode_none_hold
"""

from __future__ import annotations

import dataclasses
import importlib.util
import io
import json
import os
import shutil
import subprocess
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pdca_harness import (cli, drift, flow, gates, leaves, merged, publish, signoff, state,
                          waves, worktree)

_SPEC = importlib.util.spec_from_file_location(
    "stack_bases_fixture", Path(__file__).with_name("test_integrate_stack_bases.py"))
sb = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sb)

TODAY = "2026-12-03"
#: The base every bundle of these cases targets, as `<base_remote>/<base>`.
PLAIN = "origin/main"
#: The hold kind of a dependent waiting for a merge (#844), spelled here, never imported.
UNMERGED = "unmerged"
#: Why an edge to a prerequisite that targets `rel` can never land on `main`.
_OTHER_BASE = "its brief targets rel (org/repo), not main (org/repo)"
#: A per-fix verifier row that records the three bases it was given, as
#: tests/test_verify_base.py's `_ECHO_BASES` does.
_ECHO_BASES = {
    "id": "C4", "tier": "C4", "label": "record bases", "scope": "bundle", "gating": True,
    "cmd": ('printf "%s\\n%s\\n%s\\n" "${PDCA_BASE-UNSET}" "${PDCA_VERIFY_BASE-UNSET}" '
            '"${PDCA_BRIEF_BASE-UNSET}" > "$PDCA_BUNDLE/bases.txt"'),
}


class WaveModeNoneHold(unittest.TestCase):

    def setUp(self) -> None:
        # The outer driver may export a base to the gate that runs this suite.
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for var in ("PDCA_BASE", "PDCA_VERIFY_BASE", "PDCA_BRIEF_BASE"):
            os.environ.pop(var, None)
        self.fx = sb.StackFoldGit()          # the fixture's real-git setUp/tearDown and helpers
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.cfg = self.fx.cfg
        self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="command")
        self.cfg.wave_mode = "none"
        self.files: dict[str, dict[str, str]] = {}   # id → the files its build adds
        self.prs: dict[str, dict] = {}               # PR url → what `gh pr view` reads
        self.fail_fields: set[str] = set()           # `gh pr view --json` field sets that fail
        self.merged_at_create: set[str] = set()      # ids whose PR reads MERGED once opened
        self.open_heads: dict[str, tuple[str, str]] = {}   # branch → its open PR, head owner
        self.fail_build: set[str] = set()            # ids the build leaves unaccepted
        self.gh_calls: list[list[str]] = []
        self.git_calls: list[list[str]] = []
        self.waves: list[list[str]] = []             # the bundles of each wave driven
        self.built_on: dict[str, str] = {}           # bundle → its Do worktree base, at build
        self._real_run = subprocess.run

    # -- fixture ---------------------------------------------------------------------------

    def _plan(self, iid: str, *, target: str = "org/repo @ main", extra: str = "",
              files: dict[str, str] | None = None) -> Path:
        """A briefed bundle (PLANNED) whose build adds ``files`` (default: one file; ``{}``: a
        close/no-fix, an empty ``patch.diff``)."""
        d = self.cfg.bundle(iid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "brief.md").write_text(
            f"- **Slug:** fix\n- **Repo + branch target:** {target}\n{extra}", encoding="utf-8")
        self.files[iid] = {f"{iid.lower()}.txt": iid} if files is None else files
        return d

    def _patch(self, d: Path) -> None:
        iid = d.name.removeprefix("issue_")
        (d / "patch.diff").write_text("".join(sb._new_file_patch(name, text)
                                              for name, text in self.files[iid].items()),
                                      encoding="utf-8")

    def _build(self, d: Path) -> Path:
        """What Do and sign-off leave for an accepted bundle: its patch, its two publish
        texts, the accept."""
        iid = d.name.removeprefix("issue_")
        self._patch(d)
        (d / publish.COMMIT_MSG).write_text(f"Fix {iid}\n\nFixes #1\n", encoding="utf-8")
        (d / publish.PR_BODY).write_text(f"Fixes {iid}.\n\nFixes #1\n", encoding="utf-8")
        sb._accept(d)
        return d

    def _awaiting(self, d: Path) -> Path:
        """``d`` built and checked, its sign-off not recorded: AWAITING_SIGNOFF."""
        self._patch(d)
        (d / "check-gates.json").write_text("{}", encoding="utf-8")
        shutil.copyfile(sb.TEMPLATES / "SUMMARY.md.tpl", d / "SUMMARY.md")
        return d

    def _published(self, iid: str, **kw) -> Path:
        """``iid`` built, accepted and published by a real ``pdca publish``: its PR open."""
        d = self._build(self._plan(iid, **kw))
        self.assertEqual(self._publish(iid), 0, self.publish_err)
        return d

    def _record(self, iid: str) -> dict:
        return json.loads((self.cfg.find_bundle(iid) / "publish.json").read_text(
            encoding="utf-8"))

    def _write_record(self, d: Path, rec: dict) -> None:
        (d / "publish.json").write_text(json.dumps(rec), encoding="utf-8")

    def _state(self, iid: str) -> str:
        return state.state(self.cfg.find_bundle(iid))

    def _origin(self) -> list[str]:
        """Every branch on the target's origin."""
        return sb._git(self.fx.origin, "for-each-ref", "--format=%(refname:short)",
                       "refs/heads/").split()

    def _archive(self, iid: str) -> None:
        (self.cfg.bundle_root / "completed").mkdir(exist_ok=True)
        shutil.move(str(self.cfg.bundle(iid)), str(self.cfg.bundle_root / "completed"))

    def _set_pr(self, url: str, st: str, *, head: str = "", merge: str = "") -> None:
        self.prs[url] = {"state": st, "headRefOid": head,
                         "mergeCommit": {"oid": merge} if merge else None}

    def _merge(self, iid: str, *, into: str = "main", squash: bool = False,
               push: bool = True) -> tuple[str, str]:
        """The maintainer merges ``iid``'s PR into ``into``, with a merge commit or squashed
        into one commit, and pushes it unless ``push`` is False; the stub then reads the PR
        MERGED with its head and that merge commit. Returns ``(head, merge commit)``."""
        rec, h = self._record(iid), self.fx.human
        sb._git(h, "fetch", "-q", "origin")
        sb._git(h, "checkout", "-q", "-B", into, f"origin/{into}")
        head = sb._git(h, "rev-parse", f"origin/{rec['branch']}").strip()
        sb._git(h, "merge", "-q", *(["--squash"] if squash else ["--no-ff", "--no-edit"]), head)
        if squash:
            sb._git(h, "commit", "-q", "-m", f"{iid} (squashed)")
        oid = sb._git(h, "rev-parse", "HEAD").strip()
        if push:
            sb._git(h, "push", "-q", "origin", into)
        self._set_pr(rec["pr_url"], "MERGED", head=head, merge=oid)
        return head, oid

    def _verify_bases(self, d: Path) -> tuple[str, ...]:
        """The three bases the per-fix verifier row is given for ``d``, off a real gate run."""
        keep, self.cfg.gates_checks = self.cfg.gates_checks, [_ECHO_BASES]
        try:
            with redirect_stderr(io.StringIO()):
                gates.run_gates_dry(d, self.cfg)
        finally:
            self.cfg.gates_checks = keep
        return tuple((d / "bases.txt").read_text(encoding="utf-8").splitlines()[:3])

    # -- stubs -----------------------------------------------------------------------------

    def _gh(self, args, *a, **kw):
        """``gh pr create`` opens a PR (OPEN, or MERGED for an id in ``merged_at_create``);
        ``gh pr view <url> --json <fields>`` reads ``self.prs``, and fails for a PR it does
        not know or a field set in ``fail_fields``; ``gh pr list --head <branch>`` finds the
        open PR ``open_heads`` names for that branch, else none. Every ``git`` call is
        recorded and run; everything that is not ``gh`` runs for real."""
        if isinstance(args, list) and args[:1] == ["git"]:
            self.git_calls.append(list(args))
        if not (isinstance(args, list) and args[:1] == ["gh"]):
            return self._real_run(args, *a, **kw)
        self.gh_calls.append(list(args))

        def done(out: str, rc: int = 0) -> subprocess.CompletedProcess:
            return subprocess.CompletedProcess(args, rc, out, "" if rc == 0 else "gh: stub")

        if args[1:3] == ["pr", "create"]:
            label = args[args.index("--head") + 1]
            head = label.partition(":")[2] or label
            url = f"https://example.test/org/repo/pull/{100 + len(self.prs)}"
            now = any(head.startswith(f"fix/{iid}-") for iid in self.merged_at_create)
            self._set_pr(url, "MERGED" if now else "OPEN", merge=sb.ABSENT if now else "")
            return done(url + "\n")
        if args[1:3] == ["pr", "list"]:
            head = args[args.index("--head") + 1]
            url, owner = self.open_heads.get(head, ("", ""))
            return done(json.dumps([{"url": url, "number": 7, "headRefName": head,
                                     "headRepositoryOwner": {"login": owner},
                                     "baseRefName": "main"}] if url else []))
        if args[1:3] == ["pr", "view"]:
            pr = self.prs.get(args[3])
            fields = args[args.index("--json") + 1]
            return done("", 1) if pr is None or fields in self.fail_fields else done(
                json.dumps(pr))
        return done(json.dumps({"state": "OPEN", "headRefOid": ""}))

    def _drive_wave(self, cfg, wave: list[Path], **kw) -> int:
        """Build and accept each bundle (one in ``fail_build`` is left unaccepted), recording
        each wave and the Do worktree base each bundle is built on."""
        self.waves.append([d.name.removeprefix("issue_") for d in wave])
        for d in wave:
            target = worktree._target(d, cfg)
            self.built_on[d.name] = target[1] if target else ""
            if d.name.removeprefix("issue_") not in self.fail_build:
                self._build(d)
            elif not (d / "patch.diff").exists():
                self._patch(d)                   # built, never accepted
        return 1

    def _stubs(self, stack: ExitStack) -> None:
        stack.enter_context(mock.patch.object(subprocess, "run", self._gh))
        stack.enter_context(mock.patch.object(publish, "_warn_if_squash_only",
                                              lambda *a, **k: None))

    def _flow(self, ids: list[str], *, csv: str | None = None,
              no_publish: bool = False) -> int:
        """One ``pdca flow <ids…>`` (no ids: ``--from-csv``), Act off, through ``cli._flow``;
        returns its exit code. ``self.holds`` is the ``holds`` map it collected, ``self.err``
        its stderr."""
        args = SimpleNamespace(issue_ids=list(ids), from_csv=csv, from_briefs=None,
                               no_publish=no_publish, no_act=True, by="T", lanes=None)
        seen: list[dict[str, str]] = []

        def spy(real):
            def run(*a, **k):
                seen.append(k["holds"])
                return real(*a, **k)
            return run

        self.gh_calls.clear()
        self.waves.clear()
        self.built_on.clear()
        err = io.StringIO()
        with ExitStack() as stack:
            self._stubs(stack)
            stack.enter_context(mock.patch.object(leaves, "do_plan_batch",
                                                  lambda *a, **k: None))
            stack.enter_context(mock.patch.object(flow, "_drive_wave", self._drive_wave))
            stack.enter_context(mock.patch.object(publish, "draft_texts", lambda *a, **k: True))
            stack.enter_context(mock.patch.object(flow, "flow_ids", spy(flow.flow_ids)))
            stack.enter_context(mock.patch.object(flow, "flow_batch", spy(flow.flow_batch)))
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(err))
            rc = cli._flow(self.cfg, args)
        self.err = err.getvalue()
        self.holds = dict(seen[-1]) if seen else {}
        self.assertNotIn("Traceback", self.err)
        return rc

    def _publish(self, iid: str) -> int:
        """A real ``pdca publish <iid>``, ``gh`` stubbed and the publisher leaf refused."""
        self.gh_calls.clear()
        self.git_calls.clear()
        err = io.StringIO()
        with ExitStack() as stack:
            self._stubs(stack)
            stack.enter_context(mock.patch.object(
                leaves, "run_publish", side_effect=AssertionError("publisher leaf started")))
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(err))
            rc = publish.publish(self.cfg, iid, by="T", today=TODAY)
        self.publish_err = err.getvalue()
        return rc

    # -- assertions ------------------------------------------------------------------------

    def _pr_bases(self, iid: str) -> list[str]:
        """The ``--base`` of each ``gh pr create`` for ``iid``'s branch, in call order."""
        return [c[c.index("--base") + 1] for c in self.gh_calls
                if c[1:3] == ["pr", "create"]
                and c[c.index("--head") + 1].partition(":")[2].startswith(f"fix/{iid}-")]

    def _views(self) -> list[list[str]]:
        return [c for c in self.gh_calls if c[1:3] == ["pr", "view"]]

    def _assert_published(self, *ids: str) -> None:
        """Each of ``ids`` is COMPLETE with a draft PR opened against ``main`` from a branch
        cut from origin's ``main`` as it is now."""
        for iid in ids:
            self.assertEqual(self._state(iid), state.COMPLETE, (iid, self.err))
            rec = self._record(iid)
            self.assertTrue(rec.get("pr_url"), (iid, rec, self.err))
            self.assertEqual((rec["mode"], rec["base"]), ("new-pr", "main"), (iid, rec))
            self.assertEqual(self._pr_bases(iid), ["main"], (iid, self.gh_calls))
            self.assertEqual(rec["cut_from"], self.fx._tip("main"), (iid, rec))

    def _line(self, iid: str, on: str) -> str:
        """``iid``'s one stderr line of the run about prerequisite ``on``."""
        lines = [x for x in self.err.splitlines() if x.startswith(f"flow: issue_{iid} ")
                 and f"prerequisite issue_{on}" in x]
        self.assertEqual(len(lines), 1, (iid, on, self.err))
        return lines[0]

    # -- (a) (b) (d): held until the merge, then built on the base, for each edge kind --------

    def _held_then_built(self, edge: str, *, squash: bool) -> None:
        self._plan("A")
        self._plan("B", extra=f"- **{edge}:** A\n")
        self._plan("C")
        for iid in ("B2", "B3"):          # the same edge, for (b)'s two other commands
            self._plan(iid, extra=f"- **{edge}:** A\n")
        # (a) A and C publish; B is held on A's open PR, never built.
        rc = self._flow(["A", "B", "C"])
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, {"B": UNMERGED}, self.err)
        self.assertEqual(self.waves, [["A", "C"]], self.err)
        self._assert_published("A", "C")
        self.assertEqual(self._state("B"), state.PLANNED)
        url = self._record("A")["pr_url"]
        line = self._line("B", "A")
        for part in (f"is not merged into main (org/repo): its PR ({url}) is open",
                     "To build it, merge that PR into main, then re-run."):
            self.assertIn(part, line)
        for part in ("line of this run", "carries them"):
            self.assertNotIn(part, self.err)
        # Nothing stack-shaped: no line on origin, no marker in any bundle.
        self.assertEqual([b for b in self._origin() if b.startswith("pdca-integration/")], [])
        for iid in ("A", "B", "C"):
            self.assertFalse((self.cfg.bundle(iid) / publish.STACK_BASE_FILE).exists(), iid)
        # (b) A's PR merges, with a merge commit or squashed (then only its merge commit is
        # on main): each command builds its dependent on origin/main and opens its PR there.
        head, oid = self._merge("A", squash=squash)
        self.assertEqual(self.fx._ancestor(head, "main"), not squash)
        for ids in (["A", "B", "C"], ["B2"], ["B3"]):     # A terminal; out of batch; archived
            if ids == ["B3"]:
                self._archive("A")
            built = ids[1] if len(ids) > 1 else ids[0]
            with self.subTest(ids=ids):
                rc = self._flow(ids)
                self.assertEqual(rc, 0, self.err)
                self.assertEqual(self.holds, {}, self.err)      # no "no-pr" hold either (d)
                self.assertEqual(self.waves, [[built]], self.err)
                self.assertEqual(self.built_on[f"issue_{built}"], PLAIN, self.err)
                self._assert_published(built)
                self.assertTrue(self.fx._ancestor(oid, self._record(built)["cut_from"]))
                self.assertEqual(publish.pr_target(self.cfg, self.cfg.bundle(built)),
                                 ("new-pr", "org/repo", "main"))

    def test_a_b_depends_on_is_held_until_merged_then_built_on_the_base(self):
        self._held_then_built("Depends on", squash=False)

    def test_b_a_squash_merge_releases_its_dependent_by_its_merge_commit(self):
        self._held_then_built("Depends on", squash=True)

    def test_d_stacks_on_behaves_as_depends_on(self):
        self._held_then_built("Stacks on", squash=False)

    def test_d_stacks_on_behaves_as_depends_on_after_a_squash_merge(self):
        self._held_then_built("Stacks on", squash=True)

    def test_d_depends_on_merged_behaves_as_depends_on(self):
        self._held_then_built("Depends on (merged)", squash=False)

    def test_d_depends_on_merged_behaves_as_depends_on_after_a_squash_merge(self):
        self._held_then_built("Depends on (merged)", squash=True)

    def test_a2_a_closed_pr_holds_its_dependent_with_both_ways_out(self):
        self._published("A")
        self._plan("B", extra="- **Depends on:** A\n")
        url = self._record("A")["pr_url"]
        self._set_pr(url, "CLOSED")
        rc = self._flow(["B"])
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, {"B": UNMERGED}, self.err)
        line = self._line("B", "A")
        for part in (f"its PR ({url}) is closed", "reopen it and merge it by hand",
                     "get its work onto main and remove the edge to A from issue_B's brief"):
            self.assertIn(part, line)

    # -- (c) merged, but not on the fetched base; (c2) (c3) a base that cannot be checked ----

    def test_c_a_merge_the_fetched_base_does_not_have_holds_the_dependent(self):
        self._published("A")
        self._plan("B", extra="- **Depends on:** A\n")
        _head, oid = self._merge("A", push=False)    # MERGED on the host, not on origin/main
        rc = self._flow(["B"])
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, {"B": UNMERGED}, self.err)
        self.assertEqual(self.waves, [], self.err)
        self.assertIn("origin/main as fetched here, which issue_B would be built from, does not "
                      f"have that merge (merge commit {oid[:12]})", self._line("B", "A"))

    def _unchecked(self, cause: str) -> tuple[Path, str, str]:
        """A's PR reads MERGED, but whether the base B is built from has it cannot be checked
        (``cause``). Returns B, its base, and the reason as the check reads it."""
        base = "rel" if cause == "unresolved" else "main"
        if base == "rel":
            self.fx._push_from_human({"rel.txt": "rel\n"}, to="rel")
        self._published("A", target=f"org/repo @ {base}")
        self._merge("A", into=base)
        b = self._plan("B", target=f"org/repo @ {base}", extra="- **Depends on:** A\n")
        if cause == "fetch":
            sb._git(self.fx.primary, "remote", "set-url", "origin", str(self.fx.tmp / "gone"))
            return b, base, "its checkout could not be fetched to check"
        if cause == "unresolved":
            self.fx._delete("rel")
            return b, base, "origin/rel does not resolve in its checkout"
        self.fail_fields.add("state,headRefOid,mergeCommit")
        return b, base, "its PR's merge commit could not be read"

    def _unchecked_fails(self, cause: str) -> None:
        """(c2): under "none" B is not held, exit 1, the reason on stderr."""
        _b, _base, why = self._unchecked(cause)
        rc = self._flow(["B"])
        self.assertEqual(rc, 1, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertEqual(self.waves, [], self.err)
        line = self._line("B", "A")
        self.assertIn(why, line)
        self.assertIn("this is not a hold", line)

    def _unchecked_holds_under_stack(self, cause: str) -> None:
        """(c3) GUARD: under "stack" the same cause is still an off-base hold (#729)."""
        b, base, why = self._unchecked(cause)
        self.cfg.wave_mode = "stack"
        err = io.StringIO()
        with ExitStack() as stack:
            self._stubs(stack)
            stack.enter_context(redirect_stderr(err))
            out = flow._runnable(self.cfg, [b], {b.name}, requested=[b.name],
                                 hold_unmerged=True, on_line=set(), lines={
                                     ("org/repo", base): ("pdca-integration/x",
                                                          self.fx._tip("main"))})
        self.assertEqual(out, [])
        self.assertIn(f"flow: issue_B held — prerequisite(s) issue_A ({why}", err.getvalue())
        self.assertIn(f"but origin/{base} as fetched here, which issue_B would be built from, "
                      f"is not known to have that merge", err.getvalue())

    def test_c2_a_base_whose_fetch_fails_fails_the_dependent(self):
        self._unchecked_fails("fetch")

    def test_c2_a_base_that_does_not_resolve_after_the_fetch_fails_the_dependent(self):
        self._unchecked_fails("unresolved")

    def test_c2_a_merge_commit_gh_cannot_read_fails_the_dependent(self):
        self._unchecked_fails("merge commit")

    def test_c3_under_stack_a_base_whose_fetch_fails_is_still_an_off_base_hold(self):
        self._unchecked_holds_under_stack("fetch")

    def test_c3_under_stack_a_base_that_does_not_resolve_is_still_an_off_base_hold(self):
        self._unchecked_holds_under_stack("unresolved")

    def test_c3_under_stack_an_unread_merge_commit_is_still_an_off_base_hold(self):
        self._unchecked_holds_under_stack("merge commit")

    # -- (d) `Stacks on` outside the flow; (d2) stack-mode pins; (d3) (e) chains ------------

    def test_d_a_stacks_on_bundle_outside_the_flow_is_on_its_own_base_everywhere(self):
        self._published("A")                     # A's record names its branch
        s = self._build(self._plan("S", extra="- **Stacks on:** A\n"))
        self.assertEqual((worktree._target(s, self.cfg)[1], self._verify_bases(s),
                          drift._resolve_base(self.cfg, s, "main")[2],
                          publish.cut_base(self.cfg, s)),
                         (PLAIN, ("UNSET", "UNSET", PLAIN), PLAIN, ("origin", PLAIN)))
        self.assertEqual(self._publish("S"), 0, self.publish_err)
        self.assertEqual(self._pr_bases("S"), ["main"], self.gh_calls)
        self.assertEqual(self._record("S")["cut_from"], self.fx._tip("main"))

    def test_d_a_pr_stack_mode_chained_onto_its_parent_is_held_with_a_warning(self):
        # Sign-off ruling (round 4, the adversary's probe): K2 `Stacks on: K1`, both published
        # under "stack", so K2's PR is chained onto K1's branch; then the switch to "none". That
        # PR is on no target there, so K2 is held "no-pr". Its line, and `pdca publish K2`,
        # warn from the record alone what the publish does to that PR while it is open.
        self.cfg.wave_mode = "stack"
        self._published("K1")
        self._published("K2", extra="- **Stacks on:** K1\n")
        old = self._record("K2")
        self.assertEqual((old["mode"], old["base"]), ("stacked-pr", self._record("K1")["branch"]))
        k1_tip = self.fx._tip(old["base"])           # K2's branch is cut from it
        self.cfg.wave_mode = "none"
        rc = self._flow(["K2"])
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, {"K2": "no-pr"}, self.err)
        warning = (f"If {old['pr_url']} (the PR from {old['branch']} into {old['base']} that its "
                   f"publish record names) is still open, `pdca publish K2` moves that PR's "
                   f"branch: it force-pushes {old['branch']}, cut from main")
        lines = [x for x in self.err.splitlines() if x.startswith("flow: issue_K2 held")]
        self.assertEqual(len(lines), 1, self.err)
        for part in (f"its PR ({old['pr_url']}) is for org/repo @ {old['base']}", warning,
                     "and it opens a second PR, into main. Close that PR first, or retarget it "
                     f"to main (`gh pr edit {old['pr_url']} --base main`)"):
            self.assertIn(part, lines[0])
        # `pdca publish K2` gives the same warning, and goes on: K2's branch moves off K1's
        # work and a second PR opens into main, as the warning says.
        self.assertEqual(self._publish("K2"), 0, self.publish_err)
        self.assertIn(f"publish: warning — {warning}", self.publish_err)
        self.assertEqual(self._pr_bases("K2"), ["main"], self.gh_calls)
        self.assertNotEqual(self._record("K2")["pr_url"], old["pr_url"])
        self.assertFalse(self.fx._ancestor(k1_tip, old["branch"]))

    def test_d2_under_stack_a_stacks_on_parent_still_chains(self):
        # GUARD: an active parent's branch is still the `--base` of its `Stacks on` child's
        # PR, and an archived-only parent is still refused.
        self.cfg.wave_mode = "stack"
        self._published("P")
        self._build(self._plan("S", extra="- **Stacks on:** P\n"))
        self.assertEqual(self._publish("S"), 0, self.publish_err)
        self.assertEqual(self._pr_bases("S"), [self._record("P")["branch"]], self.gh_calls)
        self._archive("P")
        with self.assertRaises(waves.DependencyGraphError):
            waves.check_dep_graph(self.cfg, [self._plan("T", extra="- **Stacks on:** P\n")])

    def _chain(self, edge: str) -> None:
        """A → B (``edge``) → C: each waiting link is held; once A merges, B is built and C
        waits on B's open PR."""
        self._plan("A")
        self._plan("B", extra=f"- **{edge}:** A\n")
        self._plan("C", extra="- **Depends on:** B\n")
        rc = self._flow(["A", "B", "C"])
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, {"B": UNMERGED, "C": UNMERGED}, self.err)
        self.assertEqual(self.waves, [["A"]], self.err)
        self.assertIn("this run held it until issue_A merges into its base", self._line("C", "B"))
        self._merge("A")
        rc = self._flow(["A", "B", "C"])
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, {"C": UNMERGED}, self.err)
        self._assert_published("B")
        self.assertIn(f"its PR ({self._record('B')['pr_url']}) is open", self._line("C", "B"))
        self.assertNotIn("publish it first", self.err)

    def test_e_a_chain_is_held_link_by_link(self):
        self._chain("Depends on")

    def test_d3_a_chain_through_a_stacks_on_link_is_held_link_by_link(self):
        self._chain("Stacks on")

    # -- (e2) (e3) (e4): a prerequisite not COMPLETE for another reason fails the dependent --

    def test_e2_a_prerequisite_whose_build_fails_fails_its_dependent(self):
        self._published("A")
        self._merge("A")
        self._plan("B", extra="- **Depends on:** A\n")
        self._plan("C", extra="- **Depends on:** B\n")
        self.fail_build.add("B")
        rc = self._flow(["B", "C"])
        self.assertEqual(rc, 1, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertEqual(self.waves, [["B"]], self.err)
        self.assertIn("flow: issue_C skipped — prerequisite(s) not ready (B)", self.err)

    def test_e3_an_unready_prerequisite_outside_the_batch_is_not_refused(self):
        self._plan("XP")                                          # PLANNED
        self._awaiting(self._plan("XA"))                          # AWAITING_SIGNOFF
        xd = self._awaiting(self._plan("XD"))
        signoff.record(xd / "SUMMARY.md", action="discontinue", by="T", date=TODAY)
        self.assertEqual(self._state("XD"), state.DISCONTINUED)
        for dep in ("XP", "XA", "XD", "9999"):                    # 9999: no bundle at all
            self._plan(f"B{dep}", extra=f"- **Depends on:** {dep}\n")
            self._plan(f"C{dep}")
            with self.subTest(dep=dep):
                rc = self._flow([f"B{dep}", f"C{dep}"])
                self.assertEqual(rc, 1, self.err)
                self.assertEqual(self.holds, {}, self.err)
                self.assertIn(f"flow: issue_B{dep} skipped — prerequisite(s) not ready ({dep})",
                              self.err)
                self._assert_published(f"C{dep}")
        # A cycle inside the batch is refused before anything is built, as in every mode.
        self._plan("Y1", extra="- **Depends on:** Y2\n")
        self._plan("Y2", extra="- **Stacks on:** Y1\n")
        self.assertEqual(self._flow(["Y1", "Y2"]), 2, self.err)
        self.assertIn("dependency cycle", self.err)
        self.assertEqual(self.waves, [], self.err)

    def test_e4_a_prerequisite_left_unbuilt_by_a_failure_fails_its_dependent(self):
        self._build(self._plan("D"))                   # accepted, no record: B fails on it
        self._plan("A")
        self._plan("B", extra="- **Depends on:** A, D\n")
        self._plan("C", extra="- **Depends on:** B\n")
        rc = self._flow(["A", "B", "C"])
        self.assertEqual(rc, 1, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertEqual(self.waves, [["A"]], self.err)
        self.assertIn("flow: issue_C skipped — prerequisite(s) not ready (B)", self.err)
        # A prerequisite AWAITING_SIGNOFF at the start of the run, and not accepted in it.
        self._awaiting(self._plan("B2"))
        self._plan("C2", extra="- **Depends on:** B2\n")
        self.fail_build.add("B2")
        rc = self._flow(["B2", "C2"])
        self.assertEqual(rc, 1, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertEqual(self._state("B2"), state.AWAITING_SIGNOFF)
        self.assertIn("flow: issue_C2 skipped — prerequisite(s) not ready (B2)", self.err)

    # -- (f): an edge that can never land is refused, in real and dry runs ---------------------

    def test_f_an_edge_that_can_never_land_refuses_the_run_in_real_and_dry_runs(self):
        self._build(self._plan("P1", target="other/repo @ main"))
        self._plan("A2", target="org/repo @ rel")                # (f3): in the batch, PLANNED
        self._build(self._plan("P3", extra="- **Onto branch:** origin/feature/x\n"))
        self._build(self._plan("P4"))
        self._build(self._plan("P5", target=""))
        (self._build(self._plan("P6")) / "brief.md").write_bytes(b"\xff\xfe not text\n")
        (self._build(self._plan("P7")) / "brief.md").unlink()
        unread = "it has a patch.diff, but its brief.md cannot be read"
        cases = (
            (["B1"], "", "Depends on: P1",
             "its brief targets main (other/repo), not main (org/repo)"),
            (["A2", "B2"], "", "Depends on: A2", _OTHER_BASE),
            (["B3"], "", "Stacks on: P3", "its brief declares `Onto branch: origin/feature/x`"),
            (["B4"], "- **Onto branch:** origin/feature/x\n", "Depends on: P4",
             "the dependent declares `Onto branch: origin/feature/x` itself"),
            (["B5"], "", "Depends on (merged): P5",
             "its brief names no usable `Repo + branch target`"),
            (["B6"], "", "Depends on: P6", unread),
            (["B7"], "", "Stacks on: P7", unread),
        )
        for ids, extra, edge, why in cases:
            field, _, dep = edge.partition(": ")
            self._plan(ids[-1], extra=f"{extra}- **{field}:** {dep}\n")
            for shape in ("real", "--no-publish", "stub publisher"):
                self.cfg.publisher = dataclasses.replace(
                    self.cfg.publisher, mode="stub" if shape == "stub publisher" else "command")
                with self.subTest(ids=ids, shape=shape):
                    rc = self._flow(ids, no_publish=shape == "--no-publish")
                    self.assertEqual(rc, 2, self.err)
                    self.assertIn(f"flow: issue_{ids[-1]} declares `{edge}`: {why}", self.err)
                    self.assertIn("refusing to start — no bundle was built", self.err)
                    self.assertEqual((self.waves, self.gh_calls), ([], []), self.err)
                    self.assertEqual(self._state(ids[-1]), state.PLANNED)

    def test_f_a_plain_prerequisite_with_no_target_is_ready(self):
        self._plan("A", target="")
        self._plan("B", extra="- **Depends on:** A\n")
        rc = self._flow(["A", "B"])
        self.assertEqual(rc, 0, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertEqual(self.waves, [["A"], ["B"]], self.err)
        self.assertEqual(self._state("A"), state.COMPLETE)
        self._assert_published("B")

    def test_f_an_onto_branch_dependent_is_not_refused_for_a_prerequisite_with_nothing_to_land(
            self):
        # Sign-off ruling (round 4): a dependent's own `Onto branch` refuses only an edge to a
        # prerequisite with work to land on its base. A plain `Depends on` / `Stacks on`
        # prerequisite with no usable target, or a finished close/no-fix, has none: the run
        # builds the dependent and publish adds its commit to the open PR on that branch.
        url = "https://example.test/org/repo/pull/7"
        self.fx._push_from_human({"x.txt": "x\n"}, to="feature/x")
        self.open_heads["feature/x"] = (url, publish._fork_owner(self.fx.primary))
        self._build(self._plan("P", target=""))      # ships a patch, names no usable target
        self._build(self._plan("Q", files={}))       # a finished close/no-fix
        self._build(self._plan("R"))                 # work to land on main
        onto = "- **Onto branch:** origin/feature/x\n"
        for iid, field, dep in (("B1", "Depends on", "P"), ("B2", "Stacks on", "P"),
                                ("B3", "Depends on", "Q"), ("B4", "Depends on", "R")):
            self._plan(iid, extra=f"{onto}- **{field}:** {dep}\n")
        rc = self._flow(["B1", "B2", "B3"])
        self.assertEqual(rc, 0, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertEqual(self.waves, [["B1", "B2", "B3"]], self.err)
        for iid in ("B1", "B2", "B3"):
            rec = self._record(iid)
            self.assertEqual((rec["mode"], rec["base"], rec["pr_url"]),
                             ("stacked", "origin/feature/x", url), (iid, self.err))
        self.assertEqual(self._views(), [], self.gh_calls)     # neither P nor Q read on the host
        # The same `Onto branch` beside a prerequisite with work to land is refused, as in (f).
        self.assertEqual(self._flow(["B4"]), 2, self.err)
        self.assertIn("flow: issue_B4 declares `Depends on: R`: the dependent declares `Onto "
                      "branch: origin/feature/x` itself", self.err)

    def test_f2_a_finished_close_elsewhere_or_with_no_brief_releases_its_dependent(self):
        self._build(self._plan("Q1", target="other/repo @ main", files={}))
        (self._build(self._plan("Q2", files={})) / "brief.md").unlink()
        self._plan("B", extra="- **Depends on:** Q1, Q2\n")
        rc = self._flow(["B"])
        self.assertEqual(rc, 0, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self._assert_published("B")
        self.assertEqual(self._views(), [], self.gh_calls)

    def _sweep_past_an_edge_that_can_never_land(self) -> int:
        """The ``--from-csv`` sweep over A and B, B's edge to R never landing on B's base: B
        is held with one line, A is driven and published. Returns the exit code."""
        self._build(self._plan("R", target="org/repo @ rel"))   # COMPLETE: not swept
        self._plan("A")
        self._plan("B", extra="- **Depends on:** R\n")
        rc = self._flow([], csv="tracker.csv")
        held = [x for x in self.err.splitlines() if x.startswith("flow: issue_B held this run")]
        self.assertEqual(len(held), 1, self.err)
        self.assertEqual(self.waves, [["A"]], self.err)
        self._assert_published("A")
        return rc

    def test_f4_the_sweep_holds_an_edge_that_can_never_land_and_drives_the_rest(self):
        rc = self._sweep_past_an_edge_that_can_never_land()
        self.assertIn(f"flow: issue_B held this run — declares `Depends on: R`: {_OTHER_BASE}",
                      self.err)
        self.assertEqual(rc, 0, self.err)

    def test_f4_a_held_bundle_leaves_the_sweep_s_exit_as_it_was(self):
        # GUARD: the sweep's exit for a run that held a bundle is not changed (927 c2).
        self.assertEqual(self._sweep_past_an_edge_that_can_never_land(), 0, self.err)

    def test_f5_pdca_publish_refuses_only_an_edge_that_can_never_land(self):
        self._build(self._plan("R", target="org/repo @ rel"))
        self._build(self._plan("B", extra="- **Depends on:** R\n"))
        self.assertEqual(self._publish("B"), 1, self.publish_err)
        self.assertIn(f"publish: issue_B declares `Depends on: R`: {_OTHER_BASE}",
                      self.publish_err)
        self.assertEqual((self.git_calls, self.gh_calls), ([], []), self.publish_err)
        self.assertFalse((self.cfg.bundle("B") / "publish.json").exists())
        # A prerequisite that could land, its PR open: publish asks no host, and publishes.
        self._published("A")
        self._build(self._plan("D", extra="- **Depends on:** A\n"))
        self.assertEqual(self._publish("D"), 0, self.publish_err)
        self.assertEqual(self._pr_bases("D"), ["main"], self.gh_calls)
        self.assertEqual(self._views(), [], self.gh_calls)

    # -- (g) no record of the accepted work for the base; (h) a PR state that cannot be read --

    def test_g_a_prerequisite_with_no_record_for_the_base_fails_its_dependent(self):
        url = "https://example.test/org/repo/pull/50"
        self._set_pr(url, "MERGED", merge=sb.ABSENT)
        cases = {
            "absent": (None, "it has no publish record (publish.json)"),
            "no url": ({"pr_url": ""}, "names no PR"),
            "another patch": ({merged.PATCH_DIGEST: "0" * 64},
                              f"its PR ({url}) was published from another patch.diff"),
            "retargeted": ({"base": "rel"}, f"its PR ({url}) is for org/repo @ rel, but its "
                                            f"brief now targets org/repo @ main"),
            "onto branch": ({"mode": "stacked", "base": "origin/feature/x"},
                            "is for org/repo @ origin/feature/x"),
            "stacked on a parent": ({"mode": "stacked-pr", "base": "fix/P-fix"},
                                    "is for org/repo @ fix/P-fix"),
        }
        for n, (name, (change, why)) in enumerate(cases.items()):
            a, b = f"A{n}", f"B{n}"
            d = self._build(self._plan(a))
            if change is not None:
                self._write_record(d, {"mode": "new-pr", "branch": f"fix/{a}-fix",
                                       "base": "main", "repo": "org/repo", "pr_url": url,
                                       merged.PATCH_DIGEST: merged.patch_hash(d), **change})
            self._plan(b, extra=f"- **Depends on:** {a}\n")
            with self.subTest(record=name):
                rc = self._flow([b])
                self.assertEqual(rc, 1, self.err)
                self.assertEqual(self.holds, {}, self.err)
                self.assertEqual(self.waves, [], self.err)
                line = self._line(b, a)
                for part in ("has no PR on record that holds its accepted work for main "
                             "(org/repo), so publish it first", why, f"`pdca publish {a}`",
                             f"put that PR's URL in {d / 'publish.json'}'s `pr_url`, with "
                             f"`base` main", f"drop the edge to {a} from issue_{b}'s brief"):
                    self.assertIn(part, line)
        # A stack-mode wave-stacked record (#593: "stacked-pr" on the real base) is a record.
        d = self._build(self._plan("A9"))
        self._set_pr(url + "9", "OPEN")
        self._write_record(d, {"mode": "stacked-pr", "branch": "fix/A9-fix", "base": "main",
                               "repo": "org/repo", "pr_url": url + "9",
                               merged.PATCH_DIGEST: merged.patch_hash(d)})
        self._plan("B9", extra="- **Depends on:** A9\n")
        self.assertEqual(self._flow(["B9"]), 3, self.err)
        self.assertEqual(self.holds, {"B9": UNMERGED}, self.err)

    def test_g2_a_record_with_no_digest_is_trusted_with_one_note(self):
        d = self._published("A")
        rec = self._record("A")
        del rec[merged.PATCH_DIGEST]
        self._write_record(d, rec)
        self._plan("B", extra="- **Depends on:** A\n")
        rc = self._flow(["B"])
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, {"B": UNMERGED}, self.err)
        self.assertIn("is open", self._line("B", "A"))
        notes = [x for x in self.err.splitlines()
                 if x.startswith("flow: note — issue_A's publish record") and "digest" in x]
        self.assertEqual(len(notes), 1, self.err)

    def test_g3_a_prerequisite_whose_patch_cannot_be_read_fails_its_dependent(self):
        d = self._published("A")
        (d / "patch.diff").write_bytes(b"\xff\xfe not text\n")
        self._plan("B", extra="- **Depends on:** A\n")
        rc = self._flow(["B"])
        self.assertEqual(rc, 1, self.err)
        self.assertEqual(self.holds, {}, self.err)
        line = self._line("B", "A")
        self.assertIn("'s patch.diff cannot be read", line)
        self.assertIn("not taken as a close/no-fix", line)

    def _hand_merge(self) -> str:
        """The maintainer lands A's accepted work through a PR of their own, with a merge
        commit, and the stub reads that PR MERGED. Returns its URL."""
        head = self.fx._push_from_human(self.files["A"], to="hand/A")
        h = self.fx.human
        sb._git(h, "checkout", "-q", "-B", "main", "origin/main")
        sb._git(h, "merge", "-q", "--no-ff", "--no-edit", head)
        sb._git(h, "push", "-q", "origin", "main")
        url = "https://example.test/org/repo/pull/hand-A"
        self._set_pr(url, "MERGED", head=head, merge=sb._git(h, "rev-parse", "HEAD").strip())
        return url

    def _assert_ways_out(self, line: str) -> None:
        """B's "no record" line about A gives both ways out, the record edit in full."""
        for part in ("`pdca publish A`", "through a PR its record does not name, put that PR's "
                     "URL in", "`pr_url`, with `base` main, and delete any `patch_digest` or "
                     "`merge_eligible_patch` it has", "drop the edge to A"):
            self.assertIn(part, line)

    def _released_by_the_record(self) -> None:
        """``pdca flow B`` builds and publishes B, with 926's no-digest note on A once."""
        rc = self._flow(["B"])
        self.assertEqual(rc, 0, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self._assert_published("B")
        notes = [x for x in self.err.splitlines()
                 if x.startswith("flow: note — issue_A's publish record") and "digest" in x]
        self.assertEqual(len(notes), 1, self.err)

    def test_g4_a_hand_merged_pr_releases_once_its_url_is_on_record(self):
        self._build(self._plan("A"))                 # accepted, never published
        self._plan("B", extra="- **Depends on:** A\n")
        url = self._hand_merge()
        rc = self._flow(["B"])
        self.assertEqual(rc, 1, self.err)
        self._assert_ways_out(self._line("B", "A"))
        self._write_record(self.cfg.bundle("A"), {"pr_url": url, "base": "main"})
        self._released_by_the_record()

    def test_g4_a_record_with_a_stale_digest_releases_once_edited_as_its_line_says(self):
        # Sign-off ruling (round 4): the record A keeps from an earlier publish has that
        # patch's digest, so the edit the line gives deletes it as well as setting the URL.
        a = self._published("A")                     # an earlier attempt's PR, open
        self.files["A"] = {"a.txt": "A, rebuilt"}    # rebuilt and accepted, never published
        self._patch(a)
        self._plan("B", extra="- **Depends on:** A\n")
        url = self._hand_merge()                     # the rebuild lands through a hand PR
        rc = self._flow(["B"])
        self.assertEqual(rc, 1, self.err)
        self.assertIn("was published from another patch.diff", self._line("B", "A"))
        self._assert_ways_out(self._line("B", "A"))
        # The URL and base alone: the earlier publish's digest still fails the record.
        rec = {**self._record("A"), "pr_url": url, "base": "main"}
        self._write_record(a, rec)
        self.assertEqual(self._flow(["B"]), 1, self.err)
        self.assertIn(f"its PR ({url}) was published from another patch.diff",
                      self._line("B", "A"))
        # With that digest deleted as well, as the line says, the record releases B.
        del rec[merged.PATCH_DIGEST]
        self._write_record(a, rec)
        self._released_by_the_record()

    def test_h_a_pr_state_that_cannot_be_read_fails_its_dependent(self):
        self._published("A")
        self._plan("B", extra="- **Depends on:** A\n")
        self.fail_fields.add("state,headRefOid")
        rc = self._flow(["B"])
        self.assertEqual(rc, 1, self.err)
        self.assertEqual(self.holds, {}, self.err)
        line = self._line("B", "A")
        self.assertIn("state could not be read", line)
        self.assertIn("this is not a hold", line)

    def test_h2_a_failure_beside_a_wait_fails_the_dependent_with_a_line_each(self):
        self._published("A")                         # its PR open
        self._build(self._plan("D"))                 # accepted, never published
        self._plan("B", extra="- **Depends on:** A, D\n")
        rc = self._flow(["B"])
        self.assertEqual(rc, 1, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertIn("is open", self._line("B", "A"))
        self.assertIn("so publish it first", self._line("B", "D"))

    # -- (i) dry runs; (k) a dependent with no target of its own -----------------------------

    def test_i_a_dry_run_asks_no_host_and_holds_nothing(self):
        for shape in ("--no-publish", "stub publisher"):
            a, b = f"A{len(shape)}", f"B{len(shape)}"
            self._plan(a)
            self._plan(b, extra=f"- **Depends on:** {a}\n")
            self.cfg.publisher = dataclasses.replace(
                self.cfg.publisher, mode="stub" if shape == "stub publisher" else "command")
            with self.subTest(shape=shape):
                self._flow([a, b], no_publish=shape == "--no-publish")
                self.assertEqual(self.gh_calls, [], self.err)
                self.assertEqual(self.waves, [[a], [b]], self.err)
                self.assertNotIn(UNMERGED, self.holds.values(), self.err)
                self.assertEqual(self._state(b), state.COMPLETE)

    def test_i2_a_dependent_a_dry_run_built_is_held_on_no_pr_later(self):
        self._plan("A")
        self._plan("B", extra="- **Depends on:** A\n")
        self._flow(["A", "B"], no_publish=True)
        self.assertEqual((self._state("A"), self._state("B")), (state.COMPLETE,) * 2)
        self.assertEqual(self._publish("A"), 0, self.publish_err)    # its PR open
        rc = self._flow(["B"])
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, {"B": "no-pr"}, self.err)
        self.assertIn("`pdca publish B`", self.err)

    def test_k_a_dependent_with_no_target_of_its_own(self):
        # A plain edge: built once A is COMPLETE, A's PR never read.
        self._plan("A")
        self._plan("B", target="", extra="- **Depends on:** A\n")
        self.assertEqual(self._flow(["A", "B"]), 0, self.err)
        self.assertEqual(self.waves, [["A"], ["B"]], self.err)
        self.assertEqual(self._views(), [], self.gh_calls)
        # `Depends on (merged)`: built once A's PR reads MERGED, into any branch: no base check.
        self.merged_at_create.add("A2")
        self._plan("A2")
        self._plan("B2", target="", extra="- **Depends on (merged):** A2\n")
        self.assertEqual(self._flow(["A2", "B2"]), 0, self.err)
        self.assertEqual(self.waves, [["A2"], ["B2"]], self.err)
        # … and with A's PR open it is not ready: exit 1, not a hold.
        self._plan("A3")
        self._plan("B3", target="", extra="- **Depends on (merged):** A3\n")
        self.assertEqual(self._flow(["A3", "B3"]), 1, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertIn("flow: issue_B3 skipped — prerequisite(s) not ready (A3)", self.err)


if __name__ == "__main__":
    unittest.main()
