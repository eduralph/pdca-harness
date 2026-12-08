"""`[driver].wave_mode = "none"` carries nothing from one wave to the next (#927).

`"stack"` folds a wave's accepted work onto a pushed integration line, and `"merge"` readies
and merges PRs nobody has looked at. `"none"` does neither: each accepted bundle gets a draft
PR against its own target base, as in a single-bundle run. No integration line is created or
pushed, nothing is folded, readied or merged, the carry of finished ids (#646) does not run,
and no bundle gets a base of its own (#727). Waves still set the build order — of a
`Conflicts with` pair the later one is built on the plain base, and is not held when its
partner pushes no branch. With `[records].mode = "pr"` the records branch and its draft PR
go to the instance repo, as in a single-bundle run.

Four rules close four families of cases by design:

- A dependency edge (`Depends on`, `Depends on (merged)`, `Stacks on`) holds its dependent
  until the prerequisite's PR has merged into the dependent's base (#844, its own suite,
  tests/test_flow_wave_mode_none_hold.py). Only an edge no merge could release, one that can
  never land on that base, is refused: `pdca flow <ids>` exits 2, the sweep and split
  adoption hold the bundle, `pdca waves` reports it unschedulable, each with that reason,
  before any edge is resolved. A named id the run does not build is not read. A field that
  parses to no id (`none`, `—`, a placeholder, a prose-led value) is no edge.
- Publish itself refuses a brief with such an edge, after its texts/T4 steps and before any
  git step or the `Onto branch` hand-off, through `pdca publish` and the flow alike: an edge
  the up-front check never saw (an iterate-plan applied mid-run, a hand publish) pushes
  nothing, and the flow holds the bundle on no PR with that refusal and its way out.
- The `stack-base` marker is read and judged in one place (`publish.applied_stack_base`, the
  marker a reader builds on; `publish.stack_base_recorded`, whether a marker path exists at
  all, the file never opened). Every reader of a base takes its answer from there; under
  "none" no marker, in any state, moves a base or raises, and none is written or removed.
  Under "none" no `Stacks on` chains either (#844): a PR a stack-mode run opened against the
  real base is on the bundle's own target, so it still counts after the switch; in stack and
  merge mode every reader, the no-PR check (#926) included, gets what it got before. The
  check parses the bundle's record once a call.
- A target base that is a branch another bundle's publish record names is refused at publish
  by the branch name alone, the repository never compared, through `pdca publish` and the
  flow alike; both flow lines then give the refusal itself and the way out.

Before the fix `Config.load` refused `"none"`, so these flow cases build the `Config`
directly (as the `StackFoldGit` fixture of tests/test_integrate_stack_bases.py does): with
the mode set there, every boundary check read `!= "merge"`, so the run folded and pushed a
line, as in stack mode.

The flow cases drive the WHOLE CLI route, ``cli._flow`` → ``flow.flow_ids`` (or
``flow.flow_batch`` for the sweep), on that fixture (a bare ``origin`` and a primary
checkout), loaded by path as tests/test_flow_same_wave_conflict.py does. Only the build and
sign-off are stubbed (``flow._drive_wave`` writes a ``patch.diff`` and the two publish texts,
then accepts, and records what the drive was handed and what each reader of the bundle's
base answers at that moment), as is the flow's text pre-pass (``publish.draft_texts``), and
``gh`` is answered by a stub in front of ``subprocess.run``. Publish itself is NOT stubbed:
the publisher is in ``command`` mode, so ``flow._publish_bundle`` runs the real
``publish.publish`` — the real ``git push`` to the bare ``origin``, then the stubbed
``gh pr create``.

Only modules are imported (never a symbol the fix adds), and the marker decision is replaced
with ``create=True`` where a case replaces it, so with the production change reverted these
cases still load and run — and fail.
    cd template && PYTHONPATH=src python3 -m unittest tests.test_flow_wave_mode_none
"""

from __future__ import annotations

import dataclasses
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pdca_harness import (cli, config, drift, flow, gates, integrate, leaves, merge, merged,
                          publish, record, split, state, waves, worktree)

_SPEC = importlib.util.spec_from_file_location(
    "stack_bases_fixture", Path(__file__).with_name("test_integrate_stack_bases.py"))
sb = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sb)

TODAY = "2026-11-29"
#: The words of #926's hold line.
_NO_PR = "is on no PR against its target"
#: The #593 hold line, printed at a stack-mode fold for an accepted bundle that pushed no
#: branch this run.
_UNPUSHED = "pushed no branch this run"
#: The words of `flow._publish_bundle`'s line for a publish that returned non-zero.
_NOT_DONE = "is COMPLETE but publish did not complete"
#: The first way out of an edge that can never land on its dependent's base (#844).
_NEVER_WAYS_OUT = "give the prerequisite's brief the dependent's `Repo + branch target`"
#: Why an edge to a prerequisite that targets `rel` can never land on `main` (#844).
_OTHER_BASE = "its brief targets rel (org/repo), not main (org/repo), so its PR never merges"
#: The `Onto branch` PR the `gh pr list` stub reports for `feature/x`.
ONTO_PR = "https://example.test/org/repo/pull/7"
#: The base every bundle of these cases targets, as `<base_remote>/<base>`.
PLAIN = "origin/main"
#: The line an earlier stack-mode run left a bundle's marker pointing at.
LINE = "pdca-integration/main-rold"
#: `gh pr <sub>` commands that change the host.
_GH_WRITES = {"create", "ready", "merge", "edit", "update-branch", "close", "reopen",
              "comment", "review"}
#: The three bases the driver exports to the per-fix verifier (tests/test_verify_base.py).
_BASE_VARS = ("PDCA_BASE", "PDCA_VERIFY_BASE", "PDCA_BRIEF_BASE")
#: A per-fix verifier row that records the three bases it was given, as
#: tests/test_verify_base.py's `_ECHO_BASES` does.
_ECHO_BASES = {
    "id": "C4", "tier": "C4", "label": "record bases", "scope": "bundle", "gating": True,
    "cmd": ('printf "%s\\n%s\\n%s\\n" "${PDCA_BASE-UNSET}" "${PDCA_VERIFY_BASE-UNSET}" '
            '"${PDCA_BRIEF_BASE-UNSET}" > "$PDCA_BUNDLE/bases.txt"'),
}
#: A real T4 row over the publish texts, run by publish's own spine (`publish._t4_passes`):
#: it passes on a PR body that carries the tracker trailer, and leaves a mark that it ran.
_T4_TEXTS = {
    "id": "T4", "tier": "T4", "label": "texts carry the trailer", "scope": "bundle",
    "gating": True,
    "cmd": 'grep -q "Fixes #1" "$PDCA_BUNDLE/pr-description.md" && touch "$PDCA_BUNDLE/t4.ran"',
}
#: Part (1) of the marker decision as "no marker" (what ``publish.applied_stack_base``
#: answers): a reader that reads the marker anywhere else still finds it.
_NO_MARKER = SimpleNamespace(branch=lambda: "", tip=lambda: "")
#: Production steps of a fold, a carry, a base of its own, a merge, or a marker write: none
#: runs under "none" (`_spy`).
_FOLD_STEPS = (("flow", "_base_plans"), ("flow", "_bundle_bases"), ("flow", "_carry_finished"),
               ("flow", "_fold_lines"), ("flow", "_point_at_integration"),
               ("merge", "merge_wave"), ("publish", "write_stack_base"),
               ("publish", "clear_stack_base"))


class WaveModeNone(unittest.TestCase):

    def setUp(self) -> None:
        # The outer driver may export a base to the gate that runs this suite; the verifier
        # row below must see only what the driver under test exports.
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for var in _BASE_VARS:
            os.environ.pop(var, None)
        self.fx = sb.StackFoldGit()          # the fixture's real-git setUp/tearDown and helpers
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.cfg = self.fx.cfg
        self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="command")
        self.cfg.wave_mode = "none"
        self.files: dict[str, dict[str, str]] = {}   # id → the files its build adds
        self.fail_create: set[str] = set()           # ids whose `gh pr create` fails
        self.fail_texts: set[str] = set()            # ids whose publish texts fail (draft/T4)
        self.fail_apply: set[str] = set()            # ids whose patch does not apply at publish
        self.vanish: set[str] = set()                # ids whose PR body is gone by publish time
        self.on_build: dict[str, Callable[[Path], None]] = {}   # id → what happens as it builds
        self.gh_calls: list[list[str]] = []
        self.git_calls: list[list[str]] = []         # every `git …` run
        self.pushes: list[list[str]] = []            # every `git … push` run
        self.opened: list[str] = []
        self.prs: dict[tuple[str, str], str] = {}    # (head branch, base) → its open PR's url
        self.onto_prs = {"feature/x": ONTO_PR}
        self.waves: list[list[str]] = []             # the bundles of each wave driven
        self.same_wave: list[object] = []            # what each wave's drive was handed (#782)
        # bundle → (Do worktree base, the verifier's three bases, drift base) when built
        self.built_on: dict[str, tuple[str, tuple[str, ...], str]] = {}
        self.calls: dict[str, int] = {}              # spied production step → its call count
        self._real_run = subprocess.run
        self.owner = publish._fork_owner(self.fx.primary, "origin")

    # -- fixture ---------------------------------------------------------------------------

    def _plan(self, iid: str, files: dict[str, str] | None = None, *,
              target: str = "org/repo @ main", extra: str = "") -> Path:
        """A briefed bundle (PLANNED) whose build adds ``files`` (default: one file; none is
        a close / no-fix outcome, an empty ``patch.diff``)."""
        d = self.cfg.bundle(iid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "brief.md").write_text(
            f"- **Slug:** fix\n- **Repo + branch target:** {target}\n{extra}",
            encoding="utf-8")
        self.files[iid] = files if files is not None else {f"{iid.lower()}.txt": iid}
        return d

    def _patch(self, iid: str) -> str:
        if iid in self.fail_apply:   # edits a file the base does not have: `git apply` fails
            return ("diff --git a/missing.txt b/missing.txt\n--- a/missing.txt\n"
                    "+++ b/missing.txt\n@@ -1 +1 @@\n-old\n+new\n")
        return "".join(sb._new_file_patch(name, text)
                       for name, text in self.files[iid].items())

    def _build(self, d: Path) -> Path:
        """What Do and sign-off leave for an accepted bundle: its patch, its two publish
        texts (drafted and T4-gated by the stubbed pre-pass), the accept."""
        iid = d.name.removeprefix("issue_")
        (d / "patch.diff").write_text(self._patch(iid), encoding="utf-8")
        (d / publish.COMMIT_MSG).write_text(f"Fix {iid}\n\nFixes #1\n", encoding="utf-8")
        (d / publish.PR_BODY).write_text(f"Fixes {iid}.\n\nFixes #1\n", encoding="utf-8")
        sb._accept(d)
        return d

    def _verify_bases(self, d: Path) -> tuple[str, ...]:
        """The three bases the per-fix verifier row is given for ``d``, read off a real gate
        run (``gates.run_gates_dry``)."""
        keep = self.cfg.gates_checks
        self.cfg.gates_checks = [_ECHO_BASES]
        try:
            with redirect_stderr(io.StringIO()):
                gates.run_gates_dry(d, self.cfg)
        finally:
            self.cfg.gates_checks = keep
        return tuple((d / "bases.txt").read_text(encoding="utf-8").splitlines()[:3])

    def _readers(self, d: Path) -> tuple[str, tuple[str, ...], str]:
        """What each reader of ``d``'s base answers now: the Do worktree's base ref
        (``worktree._target``), the verifier's bases, and drift's base ref."""
        target = worktree._target(d, self.cfg)
        self.assertIsNotNone(target, d)
        base = publish._resolve_target(d)[1]
        return (target[1], self._verify_bases(d), drift._resolve_base(self.cfg, d, base)[2])

    def _record(self, iid: str) -> dict:
        return json.loads((self.cfg.bundle(iid) / "publish.json").read_text(encoding="utf-8"))

    def _state(self, iid: str) -> str:
        return state.state(self.cfg.bundle(iid))

    def _branches(self, repo: Path) -> dict[str, str]:
        """Every branch of bare repo ``repo`` → its tip."""
        out = sb._git(repo, "for-each-ref", "--format=%(refname:short) %(objectname)",
                      "refs/heads/")
        return dict(line.split() for line in out.splitlines())

    def _origin(self) -> dict[str, str]:
        """Every branch on the target's origin → its tip."""
        return self._branches(self.fx.origin)

    def _marker_files(self, d: Path) -> dict[str, bytes | str | None]:
        """``stack-base`` and ``stack-base-tip`` as they are on disk: bytes, "<dir>", or None."""
        out: dict[str, bytes | str | None] = {}
        for name in (publish.STACK_BASE_FILE, publish.STACK_BASE_TIP_FILE):
            p = d / name
            out[name] = "<dir>" if p.is_dir() else p.read_bytes() if p.exists() else None
        return out

    def _set_marker(self, d: Path, marker: bytes | str | None, tip: bytes | str | None = None,
                    name: str = publish.STACK_BASE_FILE) -> None:
        """Put ``d``'s marker file ``name`` in a state: bytes, "<dir>", "<dangling>" (a
        symlink to nothing), or None (absent); then its tip file, the same way, unless
        ``name`` is the tip file itself."""
        p = d / name
        if p.is_symlink() or p.is_file():
            p.unlink()
        elif p.is_dir():
            p.rmdir()
        if marker == "<dir>":
            p.mkdir()
        elif marker == "<dangling>":
            p.symlink_to(d / "no-such-file")
        elif marker is not None:
            p.write_bytes(marker)
        if name == publish.STACK_BASE_FILE:
            self._set_marker(d, tip, name=publish.STACK_BASE_TIP_FILE)

    def _split_parent(self, children: dict[str, str]) -> None:
        """Split parent SP, accepted, with ``children`` (id → extra brief lines, which may name
        a sibling as ``child-<n>``) on disk, PLANNED — through the PRODUCTION
        ``split.accept``: the next ``pdca flow SP`` adopts them, and offers them to the
        named batch (#590)."""
        parent = self.cfg.bundle("SP")
        sb._brief(parent)
        proposal = "<!-- pdca:split-proposal v1 -->\n\n"
        for n, (cid, extra) in enumerate(children.items(), 1):
            proposal += (f"<!-- pdca:child child-{n} -->\n- **Slug:** fix\n"
                         f"- **Repo + branch target:** org/repo @ main\n{extra}"
                         f"<!-- pdca:end child-{n} -->\n\n")
            self.files[cid] = {f"{cid.lower()}.txt": cid}
        (parent / split.PROPOSAL).write_text(proposal, encoding="utf-8")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            split.accept(parent, list(children), self.cfg)
        sb._accept(parent)
        for cid in children:
            self.assertEqual(self._state(cid), state.PLANNED, cid)

    def _stacked_children(self) -> dict:
        """SP's split children K1 and K2, K2 `Stacks on` K1 (`split.accept` rewrites no
        `Stacks on`, so the child names K1 itself), driven by a STACK-mode run: K2 is built on
        its wave's marker and opens its PR against the real base. Leaves the mode "stack";
        returns K2's publish record."""
        self._split_parent({"K1": "", "K2": "- **Stacks on:** K1\n"})
        self.cfg.wave_mode = "stack"
        self.assertEqual(self._flow(["SP"]), 0, self.err)
        self.assertEqual(self.waves, [["K1"], ["K2"]], self.err)
        self.assertTrue((self.cfg.bundle("K2") / publish.STACK_BASE_FILE).is_file())
        rec = self._record("K2")
        self.assertEqual((rec["mode"], rec["base"]), ("stacked-pr", "main"), rec)
        self.assertEqual(self._pr_bases("K2"), ["main"], self.gh_calls)
        return rec

    def _instance_repo(self) -> Path:
        """Make the instance root (``cfg.root``, which holds ``results/``) a git repo with a
        bare ``origin`` of its own, as `[records].mode = "pr"` needs (#317); return that
        origin. The target's checkout and origin stay where they are."""
        root = self.cfg.root
        origin = self.fx.tmp / "instance-origin.git"
        subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
        sb._identity(root)
        sb._git(root, "remote", "add", "origin", str(origin))
        return origin

    # -- stubs -----------------------------------------------------------------------------

    def _gh(self, args, *a, **kw):
        """``gh pr create`` opens a PR (stdout: its url), unless one from the same head into
        the same base is open, or the head is the branch of an id in ``fail_create``; ``gh pr
        list`` reports the `Onto branch` PR; any other ``gh`` call reads OPEN. Every ``git``
        call is recorded and run; everything that is not ``gh`` runs for real."""
        if isinstance(args, list) and args[:1] == ["git"]:
            self.git_calls.append(list(args))
            if "push" in args:
                self.pushes.append(list(args))
        if not (isinstance(args, list) and args[:1] == ["gh"]):
            return self._real_run(args, *a, **kw)
        self.gh_calls.append(list(args))
        if args[1:3] == ["pr", "create"]:
            label = args[args.index("--head") + 1]
            head, base = label.partition(":")[2] or label, args[args.index("--base") + 1]
            if (head, base) in self.prs:
                return subprocess.CompletedProcess(
                    args, 1, "", f'a pull request for branch "{label}" into branch "{base}" '
                                 f'already exists:\n{self.prs[head, base]}\n')
            if any(head.startswith(f"fix/{iid}-") for iid in self.fail_create):
                return subprocess.CompletedProcess(
                    args, 1, "", "GraphQL: something went wrong (createPullRequest)")
            url = f"https://example.test/org/repo/pull/{100 + len(self.opened)}"
            self.prs[head, base] = url
            self.opened.append(url)
            return subprocess.CompletedProcess(args, 0, url + "\n", "")
        if args[1:3] == ["pr", "list"]:
            head = args[args.index("--head") + 1]
            prs = ([{"url": self.onto_prs[head], "number": 7, "headRefName": head,
                     "headRepositoryOwner": {"login": self.owner}}]
                   if head in self.onto_prs else [])
            return subprocess.CompletedProcess(args, 0, json.dumps(prs), "")
        return subprocess.CompletedProcess(
            args, 0, json.dumps({"state": "OPEN", "headRefOid": ""}), "")

    def _drive_wave(self, cfg, wave: list[Path], **kw) -> int:
        """Build and accept each bundle, recording what the drive was handed and what every
        reader of its base answers at build time."""
        self.waves.append([d.name.removeprefix("issue_") for d in wave])
        self.same_wave.append(kw.get("same_wave"))
        for d in wave:
            self.built_on[d.name] = self._readers(d)
            hook = self.on_build.get(d.name.removeprefix("issue_"))
            if hook is not None:
                hook(d)
            self._build(d)
        return 1

    def _texts(self, cfg, d: Path, **kw) -> bool:
        """The flow's draft + T4 pre-pass: fails for the ids in ``fail_texts``. For an id in
        ``vanish`` its validation passes, and the PR body is gone by the time publish runs."""
        iid = d.name.removeprefix("issue_")
        if iid in self.vanish and not kw.get("draft", True):
            (d / publish.PR_BODY).unlink(missing_ok=True)
        return iid not in self.fail_texts

    def _stubs(self, stack: ExitStack) -> None:
        stack.enter_context(mock.patch.object(subprocess, "run", self._gh))
        stack.enter_context(mock.patch.object(publish, "_warn_if_squash_only",
                                              lambda *a, **k: None))

    def _spy(self, stack: ExitStack, module, name: str) -> None:
        """Count the calls of production step ``module.name``, which still runs."""
        real = getattr(module, name)

        def spy(*a, **k):
            self.calls[name] = self.calls.get(name, 0) + 1
            return real(*a, **k)

        stack.enter_context(mock.patch.object(module, name, spy))

    def _flow(self, ids: list[str], *, csv: str | None = None,
              no_publish: bool = False) -> int:
        """One ``pdca flow <ids…>`` (or, with no ids, ``pdca flow --from-csv <csv>``), Act
        off, through ``cli._flow``; returns its exit code. ``self.holds`` is the ``holds``
        map ``cli._flow`` collected, ``self.err`` the run's stderr, ``self.calls`` what it
        called of :data:`_FOLD_STEPS`."""
        args = SimpleNamespace(issue_ids=list(ids), from_csv=csv, from_briefs=None,
                               no_publish=no_publish, no_act=True, by="T", lanes=None)
        seen: list[dict[str, str]] = []
        real_ids, real_batch = flow.flow_ids, flow.flow_batch

        def ids_spy(*a, **k):
            seen.append(k["holds"])
            return real_ids(*a, **k)

        def batch_spy(*a, **k):
            seen.append(k["holds"])
            return real_batch(*a, **k)

        self.gh_calls.clear()
        self.git_calls.clear()
        self.pushes.clear()
        self.calls.clear()
        modules = {"flow": flow, "merge": merge, "publish": publish}
        err, out = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            self._stubs(stack)
            stack.enter_context(mock.patch.object(leaves, "do_plan_batch",
                                                  lambda *a, **k: None))
            stack.enter_context(mock.patch.object(flow, "_drive_wave", self._drive_wave))
            stack.enter_context(mock.patch.object(publish, "draft_texts", self._texts))
            stack.enter_context(mock.patch.object(flow, "flow_ids", ids_spy))
            stack.enter_context(mock.patch.object(flow, "flow_batch", batch_spy))
            for module, name in _FOLD_STEPS:
                self._spy(stack, modules[module], name)
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(err))
            rc = cli._flow(self.cfg, args)
        self.err, self.out = err.getvalue(), out.getvalue()
        self.holds = dict(seen[-1]) if seen else {}
        self.assertNotIn("Traceback", self.err)
        return rc

    def _publish(self, iid: str) -> int:
        """A real ``pdca publish <iid>`` of an accepted bundle (``cli.py``'s ``publish``
        command calls exactly this), ``gh`` stubbed and the publisher leaf refused (a case
        that reaches it fails); its stderr is kept in ``self.publish_err``."""
        self.gh_calls.clear()
        self.git_calls.clear()
        self.pushes.clear()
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

    def _waves(self, ids: list[str]) -> tuple[int, str, str]:
        """``pdca waves <ids…>``: its exit code, stdout and stderr."""
        err, out = io.StringIO(), io.StringIO()
        with redirect_stderr(err), redirect_stdout(out):
            rc = cli._waves(self.cfg, ids)
        return rc, out.getvalue(), err.getvalue()

    # -- assertions ------------------------------------------------------------------------

    def _pr_bases(self, iid: str) -> list[str]:
        """The ``--base`` of each ``gh pr create`` for ``iid``'s branch, in call order."""
        return [c[c.index("--base") + 1] for c in self.gh_calls
                if c[1:3] == ["pr", "create"]
                and c[c.index("--head") + 1].partition(":")[2].startswith(f"fix/{iid}-")]

    def _gh_writes(self) -> list[list[str]]:
        return [c for c in self.gh_calls if c[1:2] == ["pr"] and c[2:3]
                and c[2] in _GH_WRITES]

    def _assert_on_plain_base(self, iid: str) -> None:
        """Every reader of ``iid``'s base resolved ``<base_remote>/<base>`` when it was built:
        its Do worktree, the verifier (the brief's base, no stack base) and drift."""
        self.assertEqual(self.built_on.get(f"issue_{iid}"),
                         (PLAIN, ("UNSET", "UNSET", PLAIN), PLAIN), (iid, self.err))

    def _assert_nothing_folded(self) -> None:
        """No step of a fold, a carry, a base of its own or a merge ran (#646, #727), and no
        marker was written or removed."""
        for _module, name in _FOLD_STEPS:
            self.assertEqual(self.calls.get(name, 0), 0, (name, self.err))

    def _assert_no_markers(self, *ids: str) -> None:
        for iid in ids:
            self.assertFalse((self.cfg.bundle(iid) / publish.STACK_BASE_FILE).exists(), iid)

    def _assert_published(self, *ids: str) -> dict[str, str]:
        """Each of ``ids`` is COMPLETE with a draft PR opened against ``main`` from a branch
        cut from origin's ``main``; returns their branches."""
        branches = {}
        for iid in ids:
            self.assertEqual(self._state(iid), state.COMPLETE, (iid, self.err))
            rec = self._record(iid)
            self.assertTrue(rec["pr_url"], (iid, rec, self.err))
            self.assertEqual((rec["mode"], rec["base"]), ("new-pr", "main"), (iid, rec))
            self.assertEqual(self._pr_bases(iid), ["main"], (iid, self.gh_calls))
            self.assertEqual(rec["cut_from"], self._origin()["main"], (iid, rec))
            branches[iid] = rec["branch"]
        return branches

    def _refusal_line(self, prefix: str) -> str:
        """The one stderr line of the run that starts with ``prefix`` and names an edge."""
        lines = [x for x in self.err.splitlines() if x.startswith(prefix) and " declares `" in x]
        self.assertEqual(len(lines), 1, self.err)
        return lines[0]

    def _hold_line(self, iid: str) -> str:
        """``iid``'s one no-PR hold line of the run (#926)."""
        lines = [x for x in self.err.splitlines()
                 if x.startswith(f"flow: issue_{iid} held") and _NO_PR in x]
        self.assertEqual(len(lines), 1, (iid, self.err))
        return lines[0]

    def _assert_edge_refusal(self, text: str, iid: str, field: str, dep: str) -> None:
        """``text`` gives publish's refusal of ``iid`` for an edge that can never land on its
        base (#844): the bundle, the field and the edge, and the ways out."""
        self.assertIn(f"issue_{iid} declares `{field}: {dep}`: ", text)
        self.assertIn(_NEVER_WAYS_OUT, text)
        self.assertIn(f"`pdca signoff {iid} --iterate-do`", text)

    # -- (a) independent bundles: a draft PR each against the base, nothing else on origin --

    def test_a_each_bundle_publishes_against_its_base_and_nothing_else_reaches_origin(self):
        # A and C are independent; B `Conflicts with` A, so the batch has a wave boundary
        # (B builds in the wave after A), where stack mode would fold and push a line.
        self._plan("A")
        self._plan("B", extra="- **Conflicts with:** A\n")
        self._plan("C")
        rc = self._flow(["A", "B", "C"])

        self.assertEqual(rc, 0, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertEqual(self.waves, [["A", "C"], ["B"]], self.err)
        branches = self._assert_published("A", "B", "C")
        # Nothing reaches origin but each bundle's own branch: no line, no base of its own.
        self.assertEqual(set(self._origin()), {"main", *branches.values()}, self.err)
        self.assertEqual(sorted(p[-1] for p in self.pushes), sorted(branches.values()))
        self._assert_no_markers("A", "B", "C")
        self._assert_nothing_folded()
        # No line exists, so no line-derived hold, advice or end-of-run line check prints.
        self.assertNotIn("pdca-integration/", self.err)
        # Each PR opened as a draft, and nothing readied or merged.
        self.assertEqual([c[2] for c in self._gh_writes()], ["create"] * 3, self.gh_calls)
        self.assertTrue(all("--draft" in c for c in self._gh_writes()), self.gh_calls)
        # #782's same-wave accept check is for a fold that never runs: every wave's drive
        # is handed None, the boundary wave included.
        self.assertEqual(self.same_wave, [None, None], self.err)
        for iid in ("A", "B", "C"):
            self._assert_on_plain_base(iid)

    # -- (b) the loader takes "none" ------------------------------------------------------

    def test_b_config_load_accepts_none_and_still_refuses_an_unknown_value(self):
        for value, ok in (("none", True), ("bogus", False)):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "pdca.toml").write_text(
                    f'[paths]\nbundle_root = "results"\n\n[driver]\nwave_mode = "{value}"\n',
                    encoding="utf-8")
                err = io.StringIO()
                with redirect_stderr(err):
                    if ok:
                        self.assertEqual(config.Config.load(Path(tmp)).wave_mode, "none")
                    else:
                        with self.assertRaises(ValueError) as cm:
                            config.Config.load(Path(tmp))
                        for mode in ("stack", "merge", "none", "'bogus'"):
                            self.assertIn(mode, str(cm.exception))
                self.assertEqual(err.getvalue(), "")

    # -- (c) an edge that can never land on its base refuses the run (#844) -----------------

    def test_c_an_edge_that_can_never_land_refuses_the_run_before_any_build(self):
        # The prerequisite is a bundle of the batch, one outside it COMPLETE, active or
        # archived to completed/, or a child the named split parent SP offers the run (#590).
        self._build(self._plan("P1", target="org/repo @ rel"))
        self._build(self._plan("P2", extra="- **Onto branch:** origin/feature/x\n"))
        (self.cfg.bundle_root / "completed").mkdir()
        shutil.move(str(self.cfg.bundle("P2")), str(self.cfg.bundle_root / "completed"))
        self.assertEqual(state.state(self.cfg.find_bundle("P2")), state.COMPLETE)
        self._split_parent({"K": "- **Onto branch:** origin/feature/x\n"})
        self._plan("Q", target="")                            # no usable target
        onto = "its brief declares `Onto branch: origin/feature/x`"
        # The ids named, the bundle each declares its edge on, its extra brief lines, the
        # edge, and why it can never land. Each is refused with that reason and the ways
        # out, never with another check's (finish the prerequisite, add it to the ids).
        cases = (
            (["A1", "B1"], "B1", "", "Depends on: A1", _OTHER_BASE),
            (["B2"], "B2", "", "Depends on (merged): P1", _OTHER_BASE),
            (["S2"], "S2", "", "Stacks on: P2", onto),             # archived, `Onto branch`
            (["SP", "B3"], "B3", "", "Depends on: K", onto),       # an offered seed child
            (["B4"], "B4", "", "Depends on (merged): Q",
             "its brief names no usable `Repo + branch target`"),
            (["B5"], "B5", "- **Onto branch:** origin/feature/x\n", "Stacks on: P0",
             "the dependent declares `Onto branch: origin/feature/x` itself"),
        )
        self._build(self._plan("P0"))
        for ids, holder, extra, edge, why in cases:
            field, _, dep = edge.partition(": ")
            for iid in ids:
                if iid != "SP":
                    self._plan(iid, target=f"org/repo @ {'rel' if iid == 'A1' else 'main'}",
                               extra=f"{extra}- **{field}:** {dep}\n" if iid == holder else "")
            with self.subTest(ids=ids):
                before = self._origin()
                self.waves.clear()
                rc = self._flow(ids)
                self.assertEqual(rc, 2, self.err)
                line = self._refusal_line("flow: ")
                self.assertIn(f"issue_{holder} declares `{edge}`: {why}", line)
                self.assertIn("refusing to start — no bundle was built", self.err)
                self.assertIn(f"Ways out: {_NEVER_WAYS_OUT}", self.err)
                for other in ("neither in this batch", "to this run's ids", "dependency cycle"):
                    self.assertNotIn(other, self.err)
                self.assertEqual(self.waves, [], self.err)            # nothing built
                self.assertEqual(self.gh_calls, [])
                self.assertEqual(self._origin(), before)
                for iid in ids:
                    if iid != "SP":
                        self.assertEqual(self._state(iid), state.PLANNED, (iid, self.err))
                self.assertEqual(self._state("K"), state.PLANNED, self.err)

    def test_c_an_edge_field_that_parses_to_no_id_is_no_edge(self):
        # GUARD: the edge is what the brief parser yields, the reading the scheduler uses in
        # every mode. A field whose value names no id declares none, here and at publish.
        cases = {"N1": "none", "N2": "—", "N3": "after 926", "N4": "<id of the prerequisite>"}
        for iid, value in cases.items():
            self._plan(iid, extra=f"- **Depends on:** {value}\n")
        rc = self._flow(list(cases))
        self.assertEqual(rc, 0, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertNotIn(" declares `", self.err)
        self.assertEqual(self.waves, [sorted(cases)], self.err)
        self._assert_published(*cases)

    def test_c_a_named_finished_bundle_with_an_edge_is_not_read_and_the_run_goes_ahead(self):
        # GUARD: B is COMPLETE, on its PR, and declares an edge; C is independent. The run
        # skips B as terminal, as before: nothing is built or published for it, so its edge
        # puts no base under any PR this run makes, and C is built.
        self.cfg.wave_mode = "stack"       # B was published before the switch to "none"
        self._build(self._plan("P"))
        self._build(self._plan("B", extra="- **Depends on:** P\n"))
        self.assertEqual(self._publish("B"), 0, self.publish_err)
        self.cfg.wave_mode = "none"
        self._plan("C")
        # `pdca waves` agrees: B is left out of the plan, and C is scheduled.
        rc, out, err = self._waves(["B", "C"])
        self.assertEqual(rc, 0, err)
        self.assertIn("issue_B — already terminal", err)
        self.assertIn("wave 0: C", out)
        rc = self._flow(["B", "C"])
        self.assertEqual(rc, 0, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertIn("issue_B — already terminal", self.err)
        self.assertNotIn(" declares `", self.err)
        self.assertEqual(self.waves, [["C"]], self.err)
        self._assert_published("C")

    def test_c2_the_sweep_holds_an_edge_that_can_never_land_and_drives_the_rest(self):
        self._build(self._plan("R", target="org/repo @ rel"))   # COMPLETE: not swept
        self._plan("A")
        self._plan("B", extra="- **Depends on:** R\n")
        # A cycle is held as in every mode, with its own reason.
        self._plan("E", extra="- **Depends on:** F\n")
        self._plan("F", extra="- **Stacks on:** E\n")
        rc = self._flow([], csv="tracker.csv")
        for iid, why in (("B", f"— declares `Depends on: R`: {_OTHER_BASE}"),
                         ("E", "— dependency cycle"), ("F", "— dependency cycle")):
            held = [x for x in self.err.splitlines()
                    if x.startswith(f"flow: issue_{iid} held this run")]
            self.assertEqual(len(held), 1, (iid, self.err))
            self.assertIn(why, held[0])
            self.assertEqual(_NEVER_WAYS_OUT in held[0], iid == "B", held[0])
            self.assertNotIn("unresolved dependency", held[0])
            self.assertEqual(self._state(iid), state.PLANNED, iid)
        self.assertEqual(self.waves, [["A"]], self.err)                 # only A built
        self._assert_published("A")
        # A held bundle of the sweep is left out of its results map, as for any hold there:
        # the run exits on what it drove.
        self.assertEqual(rc, 0, self.err)

    def test_c2_a_sweep_that_holds_every_bundle_names_none_mode_s_cause(self):
        self._build(self._plan("R", target="org/repo @ rel"))
        self._plan("D", extra="- **Depends on:** R\n")
        self._flow([], csv="tracker.csv")
        self.assertIn("flow: issue_D held this run", self.err)
        self.assertIn("flow: nothing schedulable — every in-flight bundle is held on an edge "
                      "that can never land on its base, or a cycle.", self.err)
        self.assertNotIn("unresolved dependency or a cycle", self.err)
        self.assertEqual(self.waves, [], self.err)

    def test_c2_split_adoption_holds_a_child_whose_edge_can_never_land(self):
        # An adopted child is a bundle the run builds: held, with that reason.
        self._split_parent({"K1": "",
                            "K2": "- **Onto branch:** origin/feature/x\n"
                                  "- **Depends on:** child-1\n"})
        rc = self._flow(["SP"])
        held = [x for x in self.err.splitlines() if x.startswith("flow: issue_K2 held this run")]
        self.assertEqual(len(held), 1, self.err)
        self.assertIn("declares `Depends on: K1`: the dependent declares `Onto branch", held[0])
        self.assertIn(_NEVER_WAYS_OUT, held[0])
        self.assertEqual(self.waves, [["K1"]], self.err)                # K2 never built
        self.assertEqual(self._state("K2"), state.PLANNED)
        self._assert_published("K1")
        self._assert_nothing_folded()
        self.assertEqual(rc, 0, self.err)

    def test_c3_pdca_waves_reports_an_edge_that_can_never_land_unschedulable(self):
        self._plan("A", target="org/repo @ rel")
        self._plan("B", extra="- **Stacks on:** A\n")
        self._plan("C1", extra="- **Depends on:** C2\n")        # a cycle, as in every mode
        self._plan("C2", extra="- **Depends on:** C1\n")
        for ids, why in ((["A", "B"], f"issue_B declares `Stacks on: A`: {_OTHER_BASE}"),
                         (["C1", "C2"], "dependency cycle"),
                         ([], f"issue_B declares `Stacks on: A`: {_OTHER_BASE}")):   # every one
            with self.subTest(ids=ids):
                rc, out, err = self._waves(ids)
                self.assertEqual(rc, 1, err)
                self.assertTrue(err.startswith("unschedulable: "), err)
                # The reason is in the message `pdca waves` prints, not only in the remedy.
                self.assertIn(why, err)
                self.assertNotIn("neither in this batch", err)
                self.assertEqual(out, "")
        # An edge that can land, or to no bundle at all, is scheduled: the run judges it at
        # its wave (#844).
        self._plan("A2")
        self._plan("B2", extra="- **Stacks on:** A2\n")
        self._plan("D", extra="- **Depends on (merged):** 9999\n")
        rc, out, err = self._waves(["A2", "B2", "D"])
        self.assertEqual(rc, 0, err)
        self.assertIn("wave 0: A2, D", out)
        self.assertIn("wave 1: B2", out)

    # -- (c4) publish itself refuses an edge that can never land ----------------------------

    def test_c4_pdca_publish_refuses_an_edge_that_can_never_land_before_any_git_step(self):
        # (i) The texts are written and pass a real T4 row, so publish's texts/T4 steps run
        # (no publisher leaf) and the refusal comes after them, before any git or gh step.
        self._build(self._plan("P", target="org/repo @ rel"))
        self.cfg.gates_checks = [_T4_TEXTS]
        for n, field in enumerate(("Depends on", "Depends on (merged)", "Stacks on")):
            iid = f"E{n}"
            d = self._build(self._plan(iid, extra=f"- **{field}:** P\n"))
            with self.subTest(field=field):
                self.assertEqual(self._publish(iid), 1, self.publish_err)
                self.assertTrue((d / "t4.ran").exists(), self.publish_err)    # T4 ran first
                self._assert_edge_refusal(self.publish_err, iid, field, "P")
                self.assertEqual((self.git_calls, self.gh_calls), ([], []), self.publish_err)
                self.assertFalse((d / "publish.json").exists())
                # The `Stacks on` refusal it would have reached later is not what prints.
                self.assertNotIn("no published branch yet", self.publish_err)

    def test_c4_an_onto_branch_brief_with_an_edge_is_refused_and_its_pr_left_alone(self):
        # (ii) An edge on an `Onto branch` brief can never land: its work goes onto that PR's
        # branch. The refusal comes before the `Onto branch` hand-off: no commit onto the
        # PR's branch, not even the `gh pr list` that looks the PR up.
        old = self.fx._push_from_human({"feature.txt": "feature"}, to="feature/x")
        self._build(self._plan("P"))
        d = self._build(self._plan("OD", extra="- **Onto branch:** origin/feature/x\n"
                                               "- **Depends on:** P\n"))
        self.assertEqual(self._publish("OD"), 1, self.publish_err)
        self._assert_edge_refusal(self.publish_err, "OD", "Depends on", "P")
        self.assertEqual((self.git_calls, self.gh_calls), ([], []), self.publish_err)
        self.assertEqual(self._origin()["feature/x"], old)
        self.assertFalse((d / "publish.json").exists())
        # The flow's hold for it names that refusal, not the `Onto branch` step.
        why = flow._no_pr(self.cfg, d)
        self._assert_edge_refusal(why, "OD", "Depends on", "P")
        self.assertNotIn("it adds a commit to the open PR", why)

    def test_c4_a_stacks_on_bundle_whose_parent_has_no_branch_is_on_its_own_base(self):
        # In stack mode the base a `Stacks on` bundle's PR belongs on is not known while no
        # record of its parent names a branch. Under "none" no `Stacks on` chains (#844): its
        # base is its own target, so the hold's step is to publish it, and publish opens its
        # PR against that base.
        self._plan("Q")
        d = self._build(self._plan("S", extra="- **Stacks on:** Q\n"))
        why = flow._no_pr(self.cfg, d)
        self.assertIn("`pdca publish S`", why)
        for other in ("names a branch", " declares `", "`Stacks on`"):
            self.assertNotIn(other, why)
        # In stack mode the hold keeps its own step, as before: publish the parent first.
        self.cfg.wave_mode = "stack"
        why = flow._no_pr(self.cfg, d)
        self.assertIn("Publish Q (or restore its publish.json), or drop that `Stacks on`", why)
        self.assertNotIn(" declares `", why)
        self.cfg.wave_mode = "none"
        self.assertEqual(self._publish("S"), 0, self.publish_err)
        self.assertNotIn("no published branch yet", self.publish_err)
        self.assertEqual(self._pr_bases("S"), ["main"], self.gh_calls)
        self.assertEqual(flow._no_pr(self.cfg, d), "")

    def test_c4_an_edge_added_mid_run_that_can_never_land_is_refused_at_publish(self):
        # (iii) B `Conflicts with` A. While B is driven its brief gains an edge to R, whose
        # brief targets another branch (an iterate-plan the sweep applies at once, then a
        # rebuild in the same wave), which the check before the run never saw. Publish
        # refuses B, nothing of B reaches the host, and B is held on no PR with the refusal
        # and its way out. An edge to a prerequisite that could land is not refused at
        # publish (#1026).
        self._build(self._plan("R", target="org/repo @ rel"))
        self._plan("A")
        self._plan("B", extra="- **Conflicts with:** A\n")

        def gains_an_edge(d: Path) -> None:
            bp = d / "brief.md"
            bp.write_text(bp.read_text(encoding="utf-8") + "- **Depends on:** R\n",
                          encoding="utf-8")

        self.on_build["B"] = gains_an_edge
        rc = self._flow(["A", "B"])
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, {"B": "no-pr"}, self.err)
        self.assertEqual(self.waves, [["A"], ["B"]], self.err)
        branches = self._assert_published("A")
        self.assertEqual(self._pr_bases("B"), [], self.gh_calls)
        self.assertEqual([p[-1] for p in self.pushes], [branches["A"]], self.pushes)
        self.assertEqual(set(self._origin()), {"main", branches["A"]}, self.err)
        first = self._hold_line("B")
        self._assert_edge_refusal(first, "B", "Depends on", "R")
        self.assertNotIn("Publish it with `pdca publish B`, then re-run", first)
        # The flow's own line for the publish that did not complete gives it too.
        self.assertIn(f"issue_B {_NOT_DONE} (rc 1) — NOT published; `pdca publish B` refuses "
                      f"it as it stands: issue_B declares `Depends on: R`: {_OTHER_BASE}",
                      self.err)
        refusal = first[first.index("issue_B declares"):]
        # (iv) The same command again: still held, with the same refusal, nothing written.
        rc = self._flow(["A", "B"])
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, {"B": "no-pr"}, self.err)
        again = self._hold_line("B")
        self.assertEqual(again[again.index("issue_B declares"):], refusal)
        self.assertEqual((self.pushes, self.gh_calls), ([], []), self.err)
        self.assertEqual(set(self._origin()), {"main", branches["A"]}, self.err)

    # -- (d) the stack-base marker is read and judged in one place --------------------------

    def test_d_every_reader_of_a_base_follows_the_one_marker_decision(self):
        # (i) Part (1) of the decision replaced with "no marker" in stack mode, where it
        # applies the marker: every reader of a base then builds on the target base, or the
        # `Stacks on` parent's branch. So none of them reads the marker anywhere else.
        self.cfg.wave_mode = "stack"
        tip = self.fx._push_from_human({"line.txt": "earlier wave"}, to=LINE)
        self._build(self._plan("P"))
        self.assertEqual(self._publish("P"), 0, self.publish_err)
        parent = self._record("P")["branch"]
        dl = self._build(self._plan("L"))
        ds = self._build(self._plan("S", extra="- **Stacks on:** P\n"))
        dq = self._plan("SQ", extra="- **Stacks on:** Q\n")   # Q: no record names a branch
        for d in (dl, ds, dq):
            publish.write_stack_base(d, LINE, tip)
        stacked = ("stacked-pr", "org/repo", None)
        # As its files hold it, the marker moves each of them.
        self.assertEqual(self._readers(dl), (f"origin/{LINE}", ("UNSET", f"origin/{LINE}",
                                                                 "UNSET"), f"origin/{LINE}"))
        self.assertEqual(publish.cut_base(self.cfg, dl), ("origin", tip))
        self.assertEqual(publish.pr_target(self.cfg, ds), ("new-pr", "org/repo", "main"))
        self.assertNotIn("names a branch", flow._publish_cmd(self.cfg, dq, stacked))
        with mock.patch.object(publish, "applied_stack_base", lambda cfg, d: _NO_MARKER,
                               create=True):
            # The Do worktree, the verifier and drift (`_stack_base_branch` serves two).
            self.assertEqual(self._readers(dl), (PLAIN, ("UNSET", "UNSET", PLAIN), PLAIN))
            self.assertEqual(self._readers(ds)[0], f"origin/{parent}")
            # The flow's no-PR step, the third reader `_stack_base_branch` serves.
            self.assertIn("no publish record of its `Stacks on` parent Q names a branch",
                          flow._publish_cmd(self.cfg, dq, stacked))
            # The cut the flow's accept-time check builds on, and the no-PR check's target.
            self.assertEqual(publish.cut_base(self.cfg, dl), ("origin", PLAIN))
            self.assertEqual(publish.pr_target(self.cfg, ds), ("stacked-pr", "org/repo", parent))
            # Merge mode's base guard: no marker's branch to refuse.
            self.cfg.wave_mode = "merge"
            self.assertEqual(publish.merge_base_refusal(self.cfg, dl), "")
            self.cfg.wave_mode = "stack"
            # Publish: cut from and opened against the target base, the marker's tip unused.
            self.assertEqual(self._publish("L"), 0, self.publish_err)
            self.assertEqual(self._pr_bases("L"), ["main"], self.gh_calls)
            rec = self._record("L")
            self.assertEqual((rec["mode"], rec["base"]), ("new-pr", "main"), rec)
            self.assertEqual(rec["cut_from"], self._origin()["main"], rec)
            # A member's cut point, the tip reader's third caller: its record's, not the tip.
            published = integrate._published_ref(dl)
            head = self._origin()[rec["branch"]]
            self.assertEqual(integrate._member_cut_point(self.cfg, self.fx.primary, dl, dl,
                                                         published, head), rec["cut_from"])
        # Unreplaced, both read the marker: merge mode refuses its branch as L's base, and a
        # cut point at its tip is refused, the tip not being in L's branch.
        self.cfg.wave_mode = "merge"
        self.assertIn(f"against `{LINE}`", publish.merge_base_refusal(self.cfg, dl))
        self.cfg.wave_mode = "stack"
        with self.assertRaises(integrate.IntegrationError):
            integrate._member_cut_point(self.cfg, self.fx.primary, dl, dl, published, head)

    def test_d_the_no_pr_check_judges_a_stacks_on_bundle_on_its_own_base_under_none(self):
        # (ii) A stack-mode run opened K2's PR against the real base. Under "none" no `Stacks
        # on` chains (#844), so that base is K2's own target: the PR counts, and still counts
        # with part (2) of the marker decision replaced with "no" (no marker path).
        self._stacked_children()
        self.cfg.wave_mode = "none"
        d = self.cfg.bundle("K2")
        self.assertEqual(flow._no_pr(self.cfg, d), "")
        with mock.patch.object(publish, "stack_base_recorded", lambda d: False, create=True):
            self.assertEqual(flow._no_pr(self.cfg, d), "")

    def test_d_the_marker_decision_over_every_mode_and_marker_state(self):
        # (iii) The decision itself, and the readers that take it, over every mode and every
        # state a marker can be in.
        applied = getattr(publish, "applied_stack_base", None)
        recorded = getattr(publish, "stack_base_recorded", None)
        self.assertTrue(callable(applied) and callable(recorded), "no one marker decision")
        tip = "0123456789abcdef0123456789abcdef01234567"
        # Per state: the files, then part (1)'s branch under stack and merge (an exception
        # type: the one the read raises there), its tip, and part (2). Part (2) is whether a
        # marker path exists at all, the file never opened: every marker there counts.
        line, tipb = f"{LINE}\n".encode(), f"{tip}\n".encode()
        states = {
            "absent": ((None, None), ("", "", False)),
            "readable": ((line, tipb), (LINE, tip, True)),
            "no tip": ((line, None), (LINE, "", True)),
            "empty": ((b"", tipb), ("", tip, True)),
            "whitespace": ((b" \n", tipb), ("", tip, True)),
            "undecodable": ((b"\xff" + line, tipb), (UnicodeDecodeError, tip, True)),
            "directory": (("<dir>", tipb), (IsADirectoryError, tip, True)),
            "dangling": (("<dangling>", tipb), ("", "", True)),   # a symlink to nothing
        }
        pa = self._plan("PA")
        (pa / "publish.json").write_text(json.dumps(
            {"mode": "new-pr", "branch": "fix/PA-fix", "base": "main", "repo": "org/repo"}),
            encoding="utf-8")
        onto = ("stacked", "org/repo", "origin/feature/x")
        for n, (name, ((marker, tipfile), cells)) in enumerate(states.items()):
            plain = self._plan(f"G{n}")
            stacks = self._plan(f"GS{n}", extra="- **Stacks on:** PA\n")
            ontob = self._plan(f"GO{n}", extra="- **Onto branch:** origin/feature/x\n")
            for d in (plain, stacks, ontob):
                self._set_marker(d, marker, tipfile)
            for mode in ("stack", "merge", "none"):
                with self.subTest(state=name, mode=mode):
                    self.cfg.wave_mode = mode
                    branch, tip_cell, rec_cell = ("", "", cells[2]) if mode == "none" else cells
                    raises = isinstance(branch, type)
                    # The decision. Part (2) is the same in every mode, and never raises.
                    if raises:
                        with self.assertRaises(branch):
                            applied(self.cfg, plain).branch()
                    else:
                        self.assertEqual(applied(self.cfg, plain).branch(), branch)
                    self.assertEqual(applied(self.cfg, plain).tip(), tip_cell)
                    self.assertIs(recorded(plain), rec_cell)
                    # The one-argument accessors read the files mode aside, as on the fold.
                    if isinstance(cells[0], type):
                        with self.assertRaises(cells[0]):
                            publish.read_stack_base(plain)
                    else:
                        self.assertEqual(publish.read_stack_base(plain), cells[0])
                    self.assertEqual(publish.read_stack_base_tip(plain), cells[1])
                    # The readers that read the marker on the fold.
                    want_plain = ("origin", PLAIN)
                    if branch and not raises:
                        want_plain = ("origin", tip_cell if mode == "stack" and tip_cell
                                      else f"origin/{branch}")
                    # Under "none" no `Stacks on` chains (#844): its own base.
                    want_stacks = (("new-pr", "org/repo", "main")
                                   if mode == "none" or (branch and not raises)
                                   else ("stacked-pr", "org/repo", "fix/PA-fix"))
                    if raises:
                        for reader in (lambda: publish._stack_base_branch(self.cfg, plain),
                                       lambda: publish.cut_base(self.cfg, plain),
                                       lambda: publish.pr_target(self.cfg, stacks)):
                            with self.assertRaises(branch):
                                reader()
                    else:
                        self.assertEqual(publish._stack_base_branch(self.cfg, plain),
                                         branch or None)
                        self.assertEqual(publish.cut_base(self.cfg, plain), want_plain)
                        self.assertEqual(publish.pr_target(self.cfg, stacks), want_stacks)
                    if mode == "none":     # no `Stacks on` fallback either (#844)
                        self.assertIsNone(publish._stack_base_branch(self.cfg, stacks))
                        for d in (plain, stacks):
                            self.assertEqual(self._readers(d),
                                             (PLAIN, ("UNSET", "UNSET", PLAIN), PLAIN))
                        self.assertEqual(self._verify_bases(ontob),
                                         ("origin/feature/x", "UNSET", "UNSET"))
                    # The no-PR check's second target, which never raises on the marker.
                    self.assertEqual(publish.pr_target(self.cfg, stacks, recorded=True),
                                     ("new-pr", "org/repo", "main") if rec_cell or mode == "none"
                                     else ("stacked-pr", "org/repo", "fix/PA-fix"))
                    # A reader the fold leaves unread is still unread: no raise in any cell.
                    self.assertEqual(publish.pr_target(self.cfg, plain),
                                     ("new-pr", "org/repo", "main"))
                    self.assertEqual(publish.pr_target(self.cfg, ontob), onto)
                    self.assertEqual(publish.cut_base(self.cfg, ontob),
                                     ("origin", "origin/feature/x"))
                    self.assertEqual(publish.merge_base_refusal(self.cfg, ontob), "")
                    if mode != "merge":
                        self.assertEqual(publish.merge_base_refusal(self.cfg, plain), "")

    def test_d_the_tip_reader_over_every_mode_and_tip_state(self):
        # (iii) With a readable `stack-base`, the tip file in every state: stack and merge
        # mode read it as on the fold, raising only where it is read; "none" never reads it.
        # The line is on origin, so the verifier can be given it.
        self.fx._push_from_human({"line.txt": "earlier wave"}, to=LINE)
        tip = "0123456789abcdef0123456789abcdef01234567"
        states = {
            "absent": (None, ""),
            "readable": (f" {tip}\n".encode(), tip),
            "empty": (b"", ""),
            "undecodable": (b"\xff" + tip.encode(), UnicodeDecodeError),
            "directory": ("<dir>", IsADirectoryError),
        }
        for n, (name, (tipfile, cell)) in enumerate(states.items()):
            d = self._plan(f"T{n}")
            self._set_marker(d, f"{LINE}\n".encode(), tipfile)
            for mode in ("stack", "merge", "none"):
                with self.subTest(tip=name, mode=mode):
                    self.cfg.wave_mode = mode
                    want = "" if mode == "none" else cell
                    marker = publish.applied_stack_base(self.cfg, d)
                    # The tip, and the cut that reads it beside the branch (publish's rule).
                    if isinstance(want, type):
                        with self.assertRaises(want):
                            marker.tip()
                        with self.assertRaises(want):
                            publish.cut_base(self.cfg, d)
                    else:
                        self.assertEqual(marker.tip(), want)
                        self.assertEqual(publish.cut_base(self.cfg, d), (
                            ("origin", PLAIN) if mode == "none" else
                            ("origin", want) if mode == "stack" and want else
                            ("origin", f"origin/{LINE}")))
                    # The one-argument accessor reads it mode aside, as on the fold.
                    if isinstance(cell, type):
                        with self.assertRaises(cell):
                            publish.read_stack_base_tip(d)
                    else:
                        self.assertEqual(publish.read_stack_base_tip(d), cell)
                    # Readers of the branch alone never read the tip, so never raise on it.
                    self.assertEqual(marker.branch(), "" if mode == "none" else LINE)
                    self.assertEqual(publish._stack_base_branch(self.cfg, d),
                                     None if mode == "none" else LINE)
                    self.assertEqual(self._verify_bases(d),
                                     ("UNSET", "UNSET", PLAIN) if mode == "none"
                                     else ("UNSET", f"origin/{LINE}", "UNSET"))

    def test_d_under_stack_the_no_pr_check_keeps_the_fold_s_one_target(self):
        # GUARD: in stack mode `_no_pr` judges a `Stacks on` bundle against the one target the
        # marker gives as publish applies it, as on the fold. With an empty marker that is the
        # parent's branch, so a record on the real base is held as on another target; with an
        # undecodable one the target cannot be read, so the bundle cannot be checked. Under
        # "none" that record counts whatever the marker: no `Stacks on` chains there (#844).
        self.cfg.wave_mode = "stack"
        self._build(self._plan("P"))
        self.assertEqual(self._publish("P"), 0, self.publish_err)
        parent = self._record("P")["branch"]
        d = self._build(self._plan("S", extra="- **Stacks on:** P\n"))
        (d / "publish.json").write_text(json.dumps(
            {"mode": "stacked-pr", "branch": "fix/S-fix", "base": "main", "repo": "org/repo",
             "pr_url": "https://example.test/org/repo/pull/50",
             merged.PATCH_DIGEST: merged.patch_hash(d)}), encoding="utf-8")
        for marker, held in ((b"", f"is for org/repo @ main, but its brief now targets "
                                   f"org/repo @ {parent}"),
                             (b"\xff" + LINE.encode(), "could not be checked "
                                                       "(UnicodeDecodeError")):
            self._set_marker(d, marker)
            for mode in ("stack", "merge", "none"):
                with self.subTest(marker=marker, mode=mode):
                    self.cfg.wave_mode = mode
                    why = flow._no_pr(self.cfg, d)
                    if mode == "none":
                        self.assertEqual(why, "")
                    else:
                        self.assertIn(held, why)

    def test_d_a_driven_bundle_s_leftover_marker_moves_no_base_and_stays_as_it_was(self):
        # (iv) An earlier stack-mode run left L built on its line, with a commit of its own
        # there. Driven under "none", L is built and published on the target base, and the
        # two marker files are left byte for byte: nothing writes or removes them.
        tip = self.fx._push_from_human({"line.txt": "earlier wave"}, to=LINE)
        d = self._plan("L")
        publish.write_stack_base(d, LINE, tip)
        files = self._marker_files(d)
        self.assertEqual(self._flow(["L"]), 0, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self._assert_on_plain_base("L")
        branch = self._assert_published("L")["L"]
        self.assertFalse(self.fx._ancestor(tip, self._origin()[branch]))
        self.assertEqual(self._marker_files(d), files)
        self._assert_nothing_folded()

    def test_d_a_driven_bundle_with_a_directory_for_its_marker_runs_to_exit_0(self):
        d = self._plan("D")
        (d / publish.STACK_BASE_FILE).mkdir()
        (d / publish.STACK_BASE_TIP_FILE).write_text("not a commit\n", encoding="utf-8")
        files = self._marker_files(d)
        self.assertEqual(self._flow(["D"]), 0, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self._assert_on_plain_base("D")
        self._assert_published("D")
        self.assertEqual(self._marker_files(d), files)
        self._assert_nothing_folded()

    def test_d_a_pr_a_stack_mode_run_opened_is_not_held_under_none_whatever_the_marker(self):
        # (iv) Re-run under "none", the run checks both finished children (#926). K2's PR
        # holds its accepted patch and is on the base an existing marker gives, so neither
        # is held, whatever that marker holds, and nothing is written to the host: a hold
        # there would send the operator to a publish that moves that PR's branch.
        rec = self._stacked_children()
        before = self._origin()
        d = self.cfg.bundle("K2")
        tip = d / publish.STACK_BASE_TIP_FILE
        tipb = tip.read_bytes() if tip.is_file() else None
        self.cfg.wave_mode = "none"
        for name, marker in (("readable", None), ("empty", b""),
                             ("undecodable", b"\xff" + LINE.encode() + b"\n"),
                             ("directory", "<dir>")):
            with self.subTest(marker=name):
                if marker is not None:
                    self._set_marker(d, marker, tipb)
                files = self._marker_files(d)
                rc = self._flow(["SP"])
                self.assertEqual(rc, 0, self.err)
                self.assertEqual(self.holds, {}, self.err)
                self.assertNotIn(_NO_PR, self.err)
                self.assertNotIn("could not be checked", self.err)
                self.assertEqual((self.pushes, self._gh_writes()), ([], []), self.err)
                self.assertEqual(self._origin(), before)
                self.assertEqual(self._record("K2"), rec)
                self.assertEqual(self._marker_files(d), files)

    # -- (e) `gh pr create` fails: #926's hold, and advice that names `pdca publish` --------

    def test_e_a_failed_pr_create_is_held_on_no_pr_and_told_to_re_run_publish(self):
        self._plan("A")
        self._plan("B", extra="- **Conflicts with:** A\n")
        self.fail_create.add("A")
        rc = self._flow(["A", "B"])
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, {"A": "no-pr"}, self.err)
        self.assertIn("Re-run `pdca publish A`", self.err)
        self.assertNotIn("Open the draft PR by hand", self.err)
        self.assertNotIn("If you open it by hand", self.err)
        self.assertNotIn(_UNPUSHED, self.err)
        self._assert_nothing_folded()
        self._assert_published("B")
        self._assert_on_plain_base("B")
        # The same command again: held again, read off the files only.
        rc = self._flow(["A", "B"])
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, {"A": "no-pr"}, self.err)
        self.assertEqual(len([x for x in self.err.splitlines()
                              if "issue_A " in x and _NO_PR in x]), 1, self.err)
        self.assertEqual(self.gh_calls, [])

    # -- (f) `pdca waves` says what the waves are for -------------------------------------

    def test_f_pdca_waves_says_none_mode_and_not_that_a_wave_builds_on_the_prior(self):
        self._plan("A")
        self._plan("B", extra="- **Conflicts with:** A\n")
        rc, out, _err = self._waves(["A", "B"])
        self.assertEqual(rc, 0)
        self.assertIn("2 wave(s) (none mode", out)
        self.assertNotIn("each wave builds on the prior's accepted work", out)
        self.assertIn("wave 1: B", out)

    # -- (f2) a `Conflicts with` partner: a later wave, the plain base, never held ----------

    def test_f2_a_conflicts_with_partner_is_built_later_on_the_plain_base(self):
        self._plan("A", {"shared.txt": "a\n"})
        self._plan("B", {"b.txt": "b\n"}, extra="- **Conflicts with:** A\n")
        rc = self._flow(["A", "B"])
        self.assertEqual(rc, 0, self.err)
        self.assertEqual(self.waves, [["A"], ["B"]], self.err)
        self._assert_on_plain_base("B")
        branches = self._assert_published("A", "B")
        tips = self._origin()
        self.assertFalse(self.fx._ancestor(tips[branches["A"]], tips[branches["B"]]))
        self.assertEqual(set(tips), {"main", *branches.values()}, self.err)

    def test_f2_a_partner_that_pushed_no_branch_is_held_on_no_pr_and_holds_nobody(self):
        for fail, n in (("texts", 7), ("apply", 8)):   # its texts fail, or its publish
            a, b = f"A{n}", f"B{n}"                         # fails before the push
            with self.subTest(fail=fail):
                self._plan(a)
                self._plan(b, extra=f"- **Conflicts with:** {a}\n")
                (self.fail_texts if fail == "texts" else self.fail_apply).add(a)
                rc = self._flow([a, b])
                self.assertEqual(rc, 3, self.err)
                self.assertEqual(self.holds, {a: "no-pr"}, self.err)
                self.assertNotIn(_UNPUSHED, self.err)
                self.assertNotIn(f"issue_{b} held", self.err)
                self.assertEqual(self.waves[-1], [b], self.err)        # B built all the same
                self._assert_on_plain_base(b)
                self._assert_published(b)
                self.assertFalse(any(x.startswith(f"fix/{a}-") for x in self._origin()))
                self._assert_nothing_folded()

    # -- (f3) GUARD: an `Onto branch` bundle publishes as today -----------------------------

    def test_f3_an_onto_branch_bundle_adds_its_one_commit_and_nothing_else(self):
        old = self.fx._push_from_human({"feature.txt": "feature"}, to="feature/x")
        self._plan("O", extra="- **Onto branch:** origin/feature/x\n")
        self._plan("C")
        rc = self._flow(["O", "C"])
        self.assertEqual(rc, 0, self.err)
        rec = self._record("O")
        self.assertEqual((rec["mode"], rec["pr_url"]), ("stacked", ONTO_PR), rec)
        tips = self._origin()
        self.assertEqual(sb._git(self.fx.origin, "rev-parse", f"{tips['feature/x']}^").strip(),
                         old)                                      # one commit, on the PR
        self.assertEqual(self._pr_bases("O"), [])
        branches = self._assert_published("C")
        self.assertEqual(set(tips), {"main", "feature/x", branches["C"]}, self.err)
        self._assert_no_markers("O", "C")

    # -- (f4) a target base that is a sibling's branch is refused at publish, by name -------

    def _assert_f4_refusal(self, text: str, iid: str, base: str, owner: str) -> None:
        """``text`` gives the (f4) refusal of ``iid``: the sibling, its branch and the way
        out (`Depends on` that sibling, with "stack"), never merge mode's."""
        self.assertIn(f"issue_{iid} targets `{base}`, the branch {owner} published", text)
        self.assertIn(f"`Depends on: {owner.removeprefix('issue_')}`", text)
        self.assertIn('[driver].wave_mode = "stack"', text)
        self.assertNotIn(publish.MERGE_BASE_FIX, text)

    def _assert_f4_hold(self, iid: str, base: str, owner: str) -> None:
        """``iid``'s one no-PR hold line says publish refuses it as it stands, naming the
        sibling, its branch and the way out, never the bare ``pdca publish`` step."""
        line = self._hold_line(iid)
        self.assertIn(f"`pdca publish {iid}` (publish refuses it as it stands: issue_{iid} "
                      f"targets `{base}`", line)
        self._assert_f4_refusal(line, iid, base, owner)
        self.assertNotIn(f"`pdca publish {iid}`, then re-run", line)

    def test_f4_a_target_base_that_is_a_sibling_s_branch_is_refused_by_name(self):
        self._plan("A")
        self.assertEqual(self._flow(["A"]), 0, self.err)
        sibling = self._record("A")["branch"]
        # R's record names a branch but no repository (written before publish recorded one).
        self.fx._push_from_human({"r.txt": "R"}, to="fix/R-old")
        sb._git(self.fx.primary, "fetch", "-q", "origin")
        (self._plan("R") / "publish.json").write_text(json.dumps(
            {"mode": "new-pr", "branch": "fix/R-old", "base": "main",
             "pr_url": "https://example.test/org/repo/pull/9"}), encoding="utf-8")
        for spec in ("Org/Repo", "other/repo"):     # one checkout, so each bundle can build
            self.cfg.repo_checkouts[spec] = str(self.fx.primary)
        # The sibling's branch as the base, with the same repo spec, the spec in another
        # case, another repo spec, and a record with no `repo`: the repository is never
        # compared.
        cases = {"X1": ("org/repo", sibling, "issue_A"), "X2": ("Org/Repo", sibling, "issue_A"),
                 "X3": ("other/repo", sibling, "issue_A"), "X4": ("org/repo", "fix/R-old",
                                                                  "issue_R")}
        for iid, (spec, base, _owner) in cases.items():
            self._plan(iid, target=f"{spec} @ {base}")
        before = self._origin()
        # (v) Through the flow: built, its publish refused, held on no PR — first run…
        rc = self._flow(list(cases))
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, dict.fromkeys(cases, "no-pr"), self.err)
        self.assertEqual((self.pushes, self._gh_writes()), ([], []), self.err)
        self.assertEqual(self._origin(), before)
        for iid, (_spec, base, owner) in cases.items():
            self._assert_f4_hold(iid, base, owner)
            # The flow's own line for the failed publish gives the refusal itself too.
            lines = [x for x in self.err.splitlines() if f"issue_{iid} {_NOT_DONE}" in x]
            self.assertEqual(len(lines), 1, self.err)
            self.assertIn(f"(rc 1) — NOT published; `pdca publish {iid}` refuses it as it "
                          f"stands: issue_{iid} targets `{base}`", lines[0])
            self._assert_f4_refusal(lines[0], iid, base, owner)
            self.assertNotIn("take the way out above", lines[0])
            self.assertNotIn(f"run `pdca publish {iid}`", self.err)
            # …through `pdca publish <id>`: refused before any git step, nothing pushed…
            self.assertEqual(self._publish(iid), 1, self.publish_err)
            self.assertIn(f"publish: issue_{iid} targets `{base}`", self.publish_err)
            self._assert_f4_refusal(self.publish_err, iid, base, owner)
            self.assertEqual((self.git_calls, self.gh_calls), ([], []), self.publish_err)
            self.assertFalse((self.cfg.bundle(iid) / "publish.json").exists())
        # …and the same command again: held again, with the same way out.
        rc = self._flow(list(cases))
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, dict.fromkeys(cases, "no-pr"), self.err)
        for iid, (_spec, base, owner) in cases.items():
            self._assert_f4_hold(iid, base, owner)
        self.assertEqual((self.pushes, self.gh_calls), ([], []))
        self.assertEqual(self._origin(), before)

    def test_f4_the_publish_line_gives_the_refusal_when_an_earlier_publish_step_stops(self):
        # (vi) Publish's texts/T4 steps run before its refusal, so when one of them stops the
        # publish, it prints nothing of the refusal: the flow's line gives the refusal itself.
        self._plan("A")
        self.assertEqual(self._flow(["A"]), 0, self.err)
        sibling = self._record("A")["branch"]
        # Through the flow: X's texts were validated, but its PR body is gone at publish.
        self._plan("X", target=f"org/repo @ {sibling}")
        self.vanish.add("X")
        rc = self._flow(["X"])
        self.assertEqual(rc, 3, self.err)
        self.assertEqual(self.holds, {"X": "no-pr"}, self.err)
        self.assertIn("missing despite prevalidation", self.err)
        lines = [x for x in self.err.splitlines() if f"issue_X {_NOT_DONE}" in x]
        self.assertEqual(len(lines), 1, self.err)
        self._assert_f4_refusal(lines[0], "X", sibling, "issue_A")
        self.assertNotIn("take the way out above", self.err)
        self.assertEqual(len([x for x in self.err.splitlines()
                              if "issue_X targets `" in x]), 2, self.err)   # that line + hold
        self.assertEqual((self.pushes, self._gh_writes()), ([], []), self.err)
        # The flow's publish of a bundle whose PR body fails a real T4 row: the gate stops
        # it, and the line gives the refusal publish never reached.
        d = self.cfg.bundle("X")
        (d / publish.PR_BODY).write_text("No trailer.\n", encoding="utf-8")
        self.cfg.gates_checks = [_T4_TEXTS]
        err = io.StringIO()
        with ExitStack() as stack:
            self._stubs(stack)
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(err))
            self.pushes.clear()
            pushed = flow._publish_bundle(self.cfg, d, by="T", today=TODAY)
        self.assertFalse(pushed)
        out = err.getvalue()
        self.assertIn("T4 contribution gate FAILED", out)
        lines = [x for x in out.splitlines() if f"issue_X {_NOT_DONE}" in x]
        self.assertEqual(len(lines), 1, out)
        self._assert_f4_refusal(lines[0], "X", sibling, "issue_A")
        self.assertEqual(len([x for x in out.splitlines() if "issue_X targets `" in x]), 1, out)
        self.assertEqual(self.pushes, [], out)

    def test_f4_a_base_no_counted_record_names_is_not_refused(self):
        # A base no record names; one the bundle's own record names; one an `Onto branch`
        # record (mode "stacked") names, the head of a PR the human chose; one a sibling
        # record that cannot be read names; and bases beside sibling records that parse but
        # are no JSON object (a list, a string), or are one with no `branch`, or a `branch`
        # that is not a string. Each publishes against that base, and nothing raises.
        for branch in ("feature/z", "feature/own", "feature/u", "feature/l", "feature/s",
                       "feature/nb", "feature/ns"):
            self.fx._push_from_human({f"{branch.replace('/', '-')}.txt": branch}, to=branch)
        self.fx._push_from_human({"feature.txt": "feature"}, to="feature/x")
        self._build(self._plan("O", extra="- **Onto branch:** origin/feature/x\n"))
        self.assertEqual(self._publish("O"), 0, self.publish_err)
        self.assertEqual((self._record("O")["mode"], self._record("O")["branch"]),
                         ("stacked", "feature/x"))
        siblings = {"U": '{"mode": "new-pr", "branch": "feature/u", ',
                    "UL": json.dumps(["feature/l"]), "US": json.dumps("feature/s"),
                    "UN": json.dumps({"mode": "new-pr", "base": "feature/nb"}),
                    "UT": json.dumps({"mode": "new-pr", "branch": ["feature/ns"]})}
        for iid, text in siblings.items():
            (self._plan(iid) / "publish.json").write_text(text, encoding="utf-8")
        cases = {"Z": "feature/z", "W": "feature/own", "Y": "feature/x", "V": "feature/u",
                 "VL": "feature/l", "VS": "feature/s", "VN": "feature/nb", "VT": "feature/ns"}
        for iid, base in cases.items():
            self._build(self._plan(iid, target=f"org/repo @ {base}"))
        (self.cfg.bundle("W") / "publish.json").write_text(json.dumps(
            {"mode": "new-pr", "branch": "feature/own", "base": "main", "repo": "org/repo",
             "pr_url": ""}), encoding="utf-8")
        for iid, base in cases.items():
            with self.subTest(iid=iid):
                self.assertEqual(self._publish(iid), 0, self.publish_err)
                self.assertNotIn("Traceback", self.publish_err)
                self.assertEqual(self._pr_bases(iid), [base], self.gh_calls)
                self.assertEqual(self._record(iid)["base"], base)

    # -- (f5) GUARD: a dry run and a --no-publish run write nothing to the host -------------

    def test_f5_a_dry_run_and_a_no_publish_run_write_nothing_to_the_host(self):
        for how, n in (("no-publish", 5), ("dry-run", 6)):
            a, b = f"A{n}", f"B{n}"
            with self.subTest(how=how):
                self._plan(a)
                self._plan(b, extra=f"- **Conflicts with:** {a}\n")
                if how == "dry-run":
                    self.cfg.publisher = dataclasses.replace(self.cfg.publisher, mode="stub")
                rc = self._flow([a, b], no_publish=how == "no-publish")
                self.assertEqual(rc, 0, self.err)
                self.assertEqual(self.waves[-2:], [[a], [b]], self.err)
                self.assertEqual(self.pushes, [], self.err)
                self.assertEqual(self._gh_writes(), [], self.gh_calls)
                self.assertEqual(set(self._origin()), {"main"}, self.err)
                self._assert_no_markers(a, b)
                self._assert_on_plain_base(b)

    # -- (f6) `[records].mode = "pr"`: the records PR goes to the instance repo -------------

    def test_f6_records_mode_pr_records_to_the_instance_repo_and_nothing_else_to_the_target(self):
        # A publishes; B, its `Conflicts with` partner in the next wave, closes with no patch,
        # so the run has a wave boundary (where stack mode would push a line) and one publish.
        instance = self._instance_repo()
        self.cfg.records_mode = "pr"
        self._plan("A")
        self._plan("B", {}, extra="- **Conflicts with:** A\n")
        after: list[object] = []
        real_after = record.after_publish

        def after_publish(cfg):
            after.append(cfg)
            return real_after(cfg)

        with mock.patch.object(record, "after_publish", after_publish):
            rc = self._flow(["A", "B"])
        self.assertEqual(rc, 0, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertEqual(self.waves, [["A"], ["B"]], self.err)
        branch = self._assert_published("A")["A"]
        self.assertEqual(self._state("B"), state.COMPLETE)
        self.assertFalse((self.cfg.bundle("B") / "publish.json").exists())
        # The target gets A's branch and draft PR and nothing else.
        self.assertEqual(set(self._origin()), {"main", branch}, self.err)
        self.assertNotIn("pdca-integration/", self.err)
        # The recording call-in ran once, after A's publish: one commit of A's bundle on a
        # `records/…` branch, pushed to the instance repo's own origin, and one draft PR.
        self.assertEqual(len(after), 1, self.err)
        recorded = self._branches(instance)
        self.assertEqual(len(recorded), 1, recorded)
        (records_branch,) = recorded
        self.assertTrue(records_branch.startswith("records/"), recorded)
        self.assertIn('"pr_url"', sb._git(instance, "show",
                                         f"{records_branch}:results/issue_A/publish.json"))
        pushed_to = sorted((str(Path(p[2]).resolve()), p[-1]) for p in self.pushes)
        self.assertEqual(pushed_to, sorted([(str(self.fx.primary.resolve()), branch),
                                            (str(self.cfg.root.resolve()), records_branch)]),
                         self.pushes)
        creates = self._gh_writes()
        self.assertEqual([c[2] for c in creates], ["create", "create"], self.gh_calls)
        self.assertTrue(all("--draft" in c for c in creates), self.gh_calls)
        heads = sorted(c[c.index("--head") + 1].partition(":")[2] or c[c.index("--head") + 1]
                       for c in creates)
        self.assertEqual(heads, sorted([branch, records_branch]), self.gh_calls)

    # -- (g) GUARD: the other modes as before, and a `Merges with` group ignored ------------

    def test_g_an_unreadable_marker_on_a_standalone_finished_bundle_holds_no_re_run(self):
        # The no-PR check reads a bundle's marker only for a `Stacks on` brief, the one kind
        # it changes the target of, so a finished bundle with no edge, whose marker and tip
        # cannot even be decoded, is re-run clean in every mode, as before #927.
        self._plan("A")
        self.assertEqual(self._flow(["A"]), 0, self.err)
        d = self.cfg.bundle("A")
        (d / publish.STACK_BASE_FILE).write_bytes(b"\xff " + LINE.encode() + b"\n")
        (d / publish.STACK_BASE_TIP_FILE).write_bytes(b"\xff not a commit\n")
        for mode in ("stack", "merge", "none"):
            with self.subTest(mode=mode):
                self.cfg.wave_mode = mode
                self.assertEqual(self._flow(["A"]), 0, self.err)
                self.assertEqual(self.holds, {}, self.err)
                self.assertNotIn(_NO_PR, self.err)
                self.assertEqual((self.pushes, self._gh_writes()), ([], []), self.err)

    def test_g_outside_none_mode_publish_does_not_refuse_an_edge(self):
        # Publish's edge refusal is none mode's alone: in stack and merge mode a bundle that
        # declares an edge publishes as before.
        self._build(self._plan("P"))
        for mode in ("stack", "merge"):
            with self.subTest(mode=mode):
                self.cfg.wave_mode = mode
                iid = f"D{mode[0].upper()}"
                self._build(self._plan(iid, extra="- **Depends on:** P\n"))
                self.assertEqual(self._publish(iid), 0, self.publish_err)
                self.assertNotIn(" declares `", self.publish_err)
                self.assertEqual(self._pr_bases(iid), ["main"], self.gh_calls)

    def test_g_a_merges_with_group_is_ignored(self):
        da = self._plan("A", extra="- **Merges with:** C\n")
        dc = self._plan("C")
        waves.check_dep_graph(self.cfg, [da, dc])                       # no refusal
        self.assertEqual(waves.partition_schedulable(self.cfg, [da, dc])[1], {})   # no hold
        rc = self._flow(["A", "C"])
        self.assertEqual(rc, 0, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self._assert_published("A", "C")

    # -- (h) one record snapshot per no-PR check -------------------------------------------

    def test_h_the_no_pr_check_judges_one_snapshot_of_the_bundle_s_record(self):
        # K2's record is replaced while a check of it runs: the first read gives its
        # stack-mode record on `main`, any later read of the same check one on K1's branch
        # with the same patch digest. Each check reads it once, and judges that one record,
        # so the re-run of (d)(iv) holds nothing.
        rec = self._stacked_children()
        d = self.cfg.bundle("K2")
        moved = {**rec, "base": self._record("K1")["branch"]}
        self.assertEqual(moved["base"], "fix/K1-fix")
        self.cfg.wave_mode = "none"
        reads: list[int] = []        # K2's record reads, one entry per `_no_pr` call for K2
        active = [False]
        real_no_pr, real_record = flow._no_pr, publish._publish_record

        def no_pr(cfg, b, **kw):
            if b.name != d.name:
                return real_no_pr(cfg, b, **kw)
            reads.append(0)
            active[0] = True
            try:
                return real_no_pr(cfg, b, **kw)
            finally:
                active[0] = False

        def publish_record(b):
            if not (active[0] and b.name == d.name):
                return real_record(b)
            reads[-1] += 1
            return dict(rec) if reads[-1] == 1 else dict(moved)

        with mock.patch.object(flow, "_no_pr", no_pr), \
                mock.patch.object(publish, "_publish_record", publish_record):
            rc = self._flow(["SP"])
        self.assertEqual(rc, 0, self.err)
        self.assertEqual(self.holds, {}, self.err)
        self.assertNotIn(_NO_PR, self.err)
        self.assertTrue(reads, self.err)
        self.assertEqual(reads, [1] * len(reads), self.err)


if __name__ == "__main__":
    unittest.main()
