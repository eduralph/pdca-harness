"""Interactive-leaf workspace admission (issue #494, stdlib unittest, no deps).

Every leaf the driver spawns runs with cwd ``cfg.root`` (a claude-family CLI walks up
from cwd to find ``.claude/agents`` + its hooks — ``leaves._do_build_command``), so
anything it is told to read outside that root has to be ADMITTED to its workspace by the
driver, via the family's grounding flag (``--add-dir`` for claude/codex,
``--include-directories`` for gemini — families.py:93/:112/:123). The headless half
already does that: the builder's worktree and bundle dir (``_do_build_command``), the
reviewer's resolved target (``_run_review_sandboxed``), both advisories. The six
INTERACTIVE spawns — ``do_plan``, ``do_plan_batch``, ``run_signoff``,
``run_signoff_batch``, ``run_act``, ``run_publish`` —
passed no ``extra_argv`` at all, while their prompts point straight at
the target checkout. So the human was asked to approve the same out-of-workspace read
every session, and could not make the approval stick: the grant would live in the
operator's untracked ``.claude/settings.local.json``, which a lane worktree never
materializes and ``--setting-sources project`` (families.py:100-102) drops by design.
A seventh interactive spawn — the plan-advisory revision pass inside
``run_plan_advisory_batch``, entered from ``do_plan``/``do_plan_batch`` when
``[[leaves.plan_advisory]]`` findings trigger it — had the same defect and is covered
below by the bundle-scoped rule (i), not Plan's known-target fallback (ii): the revision
already knows the bundles it is about (issue #550).

This module asserts the whole contract over the argv the driver produces — which is the
whole of what the harness controls:

* (i)   five of the six admit the primary checkout the bundles of THAT session resolve
        to, deduped, existing-directories only. The sixth, the publisher, admits a
        disposable no-remote clone of that checkout instead (``$PDCA_TARGET``,
        ``<checkout>.pdca-publish-<pid>-*/<checkout name>``), or nothing, and never the
        checkout itself (issue #932): the rule that picks the checkout is unchanged, what
        the leaf is handed is not. ``PublisherLeafCopy`` below drives that copy through
        real spawns;
* (ii)  with nothing to resolve, and ONLY for Plan (the beat that authors the first
        brief), it is the instance's known target set — ``[publisher.checkouts]`` ∪ what
        its existing briefs resolve to. A sign-off / Act / publish session already has a
        bundle to be about and NEVER widens to that set, even when its own bundle names
        a repo this host has no checkout of;
* (iii) never a lane worktree, even with one on disk that ``worktree.path()`` returns;
* (iv)  nothing wider — an existing sibling checkout named by neither the config nor any
        brief is never admitted, nor is the parent directory holding them;
* (v)   a family with no grounding mechanism (``generic``) is spawned byte-identically;
* (vi)  no other spawn property moves — cwd stays ``cfg.root``, the handoff env survives.

Run from template/:  PYTHONPATH=src python3 -m unittest tests.test_leaf_workspace_admission
"""

from __future__ import annotations

import contextlib
import http.server
import importlib.util
import io
import itertools
import json
import os
import pickle
import shutil
import signal
import socket
import stat
import struct
import subprocess as sp
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from pdca_harness import handoff, leaves, publish, sweep, worktree
from pdca_harness.config import Config, LeafConfig

# Without its parser, bashwalker, the guard blocks every `gh` command (issue #957), so a cell
# that needs one allowed skips, naming it, under a Python that cannot import it.
_SPEC = importlib.util.spec_from_file_location(
    "guard_parser_cells", Path(__file__).with_name("test_guard_parser.py"))
_guard_parser = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_guard_parser)
require_bashwalker = _guard_parser.require_bashwalker

# An interactive leaf on a family that HAS a grounding mechanism, and one that has none
# (an empty family resolves to the `generic` profile, whose grounding_flag is "" —
# families.py:44/:126). The second is criterion (v)'s subject.
_CLAUDE = LeafConfig(mode="command", family="claude", argv=["claude"], interactive=True)
_GENERIC = LeafConfig(mode="command", family="", argv=["true"], interactive=True)

_ALL_SIX = ("planner", "planner", "signoff", "signoff", "act", "publisher")

# The flags a claude publisher's sandbox policy adds after its grants (issue #929); the file
# the last one names follows. test_publisher_leaf_sandbox.py says what is in it.
_POLICY_FLAGS = ["--setting-sources", "project", "--strict-mcp-config", "--settings"]


def _sandbox_starts(case: unittest.TestCase) -> None:
    """For ``case``, Claude Code's sandbox can start on this host: publish starts no claude
    publisher where it cannot (issue #929), and a CI runner may have none."""
    patch = mock.patch.object(leaves, "_sandbox_host_problem", return_value="")
    patch.start()
    case.addCleanup(patch.stop)


def _claude_script(directory: Path, text: str) -> Path:
    """An executable ``text`` named ``claude``, alone in ``directory``: the driver confines a
    claude publisher only when its argv is Claude Code's own command (issue #929)."""
    directory.mkdir()
    script = directory / "claude"
    script.write_text(text, encoding="utf-8")
    script.chmod(0o755)
    return script

# A target checkout has a push-capable `origin`, as a real one does: here one nothing
# listens on (the discard port, refused at once), so a push that escaped stays offline.
_ORIGIN_URL = "https://127.0.0.1:9/org/repo.git"
# Applies to every fixture checkout's x.txt at its base (issue #932: the publisher gets a
# copy only for a patch that applies, so a bundle without one would prove nothing).
_PATCH = "--- a/x.txt\n+++ b/x.txt\n@@ -1 +1,2 @@\n base\n+fixed\n"
# A fix's usual shape: that edit plus a file the fix ADDS (its regression test). And a
# patch that renames x.txt. Each puts a path in the tree that the base does not track.
_ADD_PATCH = _PATCH + (
    "diff --git a/tests/test_new.py b/tests/test_new.py\n"
    "new file mode 100644\n"
    "--- /dev/null\n"
    "+++ b/tests/test_new.py\n"
    "@@ -0,0 +1,2 @@\n"
    "+def test_new():\n"
    "+    assert True\n")
_RENAME_PATCH = (
    "diff --git a/x.txt b/y.txt\n"
    "similarity index 50%\n"
    "rename from x.txt\n"
    "rename to y.txt\n"
    "--- a/x.txt\n"
    "+++ b/y.txt\n"
    "@@ -1 +1,2 @@\n"
    " base\n"
    "+renamed\n")
# The publisher's copy sits in `<checkout><this>-<pid>-<random>/`, beside the checkout.
_COPY_INFIX = ".pdca-publish-"
_SRC = Path(__file__).resolve().parents[1] / "src"


def _git(repo: Path, *args: str) -> str:
    """``git -C repo …`` with a fixed identity, for building fixtures; its stdout."""
    return sp.run(["git", "-C", str(repo), "-c", "user.name=t",
                   "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
                  check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, text: str, message: str, name: str = "x.txt") -> str:
    """Write ``text`` to ``name`` in ``repo`` and commit it; the new commit."""
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _seed_checkout(p: Path, object_format: str = "sha1") -> Path:
    """A target checkout at ``p`` as a real one looks: `main` with a commit and the
    history behind it, a push-capable `origin`, and `origin/main` where the last fetch
    left it. Without that, every publish spawn would take the no-copy path (issue #932)
    and prove nothing about the copy. ``object_format`` is git's hash for its ids."""
    p.mkdir()
    sp.run(["git", "init", "-q", f"--object-format={object_format}", str(p)], check=True,
           capture_output=True)
    _git(p, "symbolic-ref", "HEAD", "refs/heads/main")
    _commit(p, "ancestor\n", "the base's history")
    sha = _commit(p, "base\n", "the base")
    _git(p, "remote", "add", "origin", _ORIGIN_URL)
    _git(p, "update-ref", "refs/remotes/origin/main", sha)
    return p


def _is_a_copy_of(path: str, primary: Path) -> bool:
    """True iff ``path`` is ``<primary>.pdca-publish-<pid>-*/<primary name>``: a clone in
    a directory of its own whose parent is ``primary``'s (not the system temp dir), named
    after it and after the driver that made it (this process)."""
    copy = Path(path)
    return (copy != primary and copy.name == primary.name
            and copy.parent.parent == primary.parent
            and copy.parent.name.startswith(f"{primary.name}{_COPY_INFIX}{os.getpid()}-"))


# The stub plan-advisory leaf (the `_REVIEWER` shape, test_plan_advisory.py:26-30): its
# artifact always writes a NEEDS-HUMAN line (leaves._stub_plan_advisory), which counts as
# a finding and — with a command-mode planner — triggers the revision pass this module's
# seventh-spawn tests drive.
_PLAN_REVIEWER = {"id": "plan-reviewer", "mode": "stub",
                  "role": "refute the brief: wrong root cause, untestable criterion, "
                          "hidden scope"}


class LeafWorkspaceAdmission(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "instance"          # the pdca instance (cwd of every leaf)
        (self.root / "results").mkdir(parents=True)
        # Two real target checkouts, siblings of the instance root exactly as the
        # `<root>/../<repo>` convention resolves them (publish.py:579-587)...
        self.target = self._checkout("repo")
        self.other = self._checkout("other")
        # ...and a third that neither the config nor any brief in these fixtures names.
        # It exists, and it sits in the very directory the sibling convention searches —
        # criterion (iv)'s negative is only worth anything because it is reachable.
        self.unrelated = self._checkout("unrelated")

        self.captured: list[dict] = []
        self._orig_invoke = leaves._invoke

        def fake_invoke(leaf, workdir, prompt, **kw):
            self.captured.append({"workdir": workdir, "extra_argv": kw.get("extra_argv"),
                                  "env": kw.get("env"), "prompt": prompt,
                                  "family": leaf.family})

        leaves._invoke = fake_invoke
        _sandbox_starts(self)

    def tearDown(self) -> None:
        leaves._invoke = self._orig_invoke
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- fixtures ---------------------------------------------------------------
    def _checkout(self, name: str) -> Path:
        return _seed_checkout(self.tmp / name)

    def _cfg(self, *, checkouts: dict | None = None, **leaf_cfg) -> Config:
        cfg = Config(
            root=self.root,
            bundle_root=self.root / "results",
            process_dir=self.root / "process",
            templates_dir=self.root / "templates",
            default_branch="main",
            tracker_system="github",
            tracker_url="",
            issue_id_example="1",
            builder=LeafConfig(mode="stub"),
            reviewer=LeafConfig(mode="stub"),
            base_remote="origin",
            **leaf_cfg,
        )
        # Default: nothing configured, so a brief's target resolves by the sibling
        # convention — the shape of the instance this defect was found in
        # ([publisher.checkouts] empty, `../pdca-harness` next door).
        cfg.repo_checkouts = dict(checkouts or {})
        return cfg

    def _bundle(self, cfg: Config, iid: str, target: str = "org/repo @ main") -> Path:
        """A built bundle whose brief names ``target``, carrying a ``patch.diff`` that
        applies to that target's base: the publisher spawn gets a copy only for a patch
        that applies (issue #932). The other leaves see it too and ignore it."""
        d = cfg.bundle(iid)
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            f"- **Slug:** slug-{iid}\n- **Repo + branch target:** {target}\n",
            encoding="utf-8")
        (d / "patch.diff").write_text(_PATCH, encoding="utf-8")
        return d

    def _unplanned(self, cfg: Config, iid: str) -> Path:
        d = cfg.bundle(iid)
        d.mkdir(parents=True)
        return d

    def _frozen(self, cfg: Config, iid: str, target: str = "org/repo @ main") -> Path:
        """A COMPLETE (frozen) bundle — what Act reviews (act.py:87-94)."""
        d = self._bundle(cfg, iid, target)
        (d / "patch.diff").write_text("--- a/x\n+++ b/x\n", encoding="utf-8")
        (d / "check-gates.json").write_text("[]\n", encoding="utf-8")
        (d / "SUMMARY.md").write_text(
            "## 9. Check sign-off\n- Outcome: accepted\n", encoding="utf-8")
        return d

    # -- helpers ----------------------------------------------------------------
    @staticmethod
    @contextlib.contextmanager
    def _quiet():
        """Swallow whatever the driven production code prints — the suite's own report
        is the only thing this module's run should say (issue #402)."""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            yield buf

    def _extra(self, index: int) -> list[str] | None:
        """The ``index``-th spawn's ``extra_argv``. For a claude publisher's, and no other,
        without the flags of its sandbox policy (#929), which must be there, last and whole:
        whatever else it passes stays in, so the callers still see it."""
        spawn = self.captured[index]
        argv = spawn["extra_argv"]
        if ((spawn["env"] or {}).get(handoff.ENV_ROLE) != "publisher"
                or spawn["family"] != "claude"):
            return argv
        self.assertEqual(argv[-5:-1], _POLICY_FLAGS, f"the publisher's policy flags: {argv}")
        self.assertTrue(Path(argv[-1]).is_absolute(), argv)
        return argv[:-5]

    def _admitted(self, index: int = -1) -> list[str]:
        """The directories the ``index``-th spawn admitted (flag/value pairs stripped)."""
        argv = self._extra(index)
        self.assertIsNotNone(
            argv, "the spawn passed no extra_argv at all — nothing was admitted")
        self.assertEqual(argv[0::2], ["--add-dir"] * (len(argv) // 2),
                         f"every admitted dir must ride the family's grounding flag: {argv}")
        return argv[1::2]

    def _admits_nothing(self, index: int, why: str) -> None:
        """Assert the ``index``-th spawn admits no directory AND names no flag.

        Empty and absent are the same spawn: ``leaves._invoke`` folds ``extra_argv`` in
        with ``argv += list(extra_argv or [])``, so both produce a byte-identical command
        line. The contract is "no grant", not a representation.
        """
        self.assertFalse(self._extra(index), why)

    def _drive_all_six(self, cfg: Config) -> None:
        """Run each of the six interactive spawns once, in ``_ALL_SIX`` order."""
        cfg.act_cadence = 1
        self._frozen(cfg, "15")          # Act reviews frozen bundles, so give it one
        with self._quiet():
            leaves.do_plan(self._unplanned(cfg, "10"), cfg)
            leaves.do_plan_batch(cfg, ids=["11"])
            leaves.run_signoff(self._bundle(cfg, "12"), cfg)
            leaves.run_signoff_batch(cfg, [self._bundle(cfg, "13"),
                                           self._bundle(cfg, "14", "org/other @ main")])
            leaves.run_act(cfg, "2026-08-16")
            leaves.run_publish(self._bundle(cfg, "16"), cfg)
        self.assertEqual(len(self.captured), 6, "one spawn per interactive leaf")

    # -- (i) the bundles the session is about -----------------------------------
    def test_signoff_admits_the_bundles_own_checkout(self) -> None:
        cfg = self._cfg(signoff=_CLAUDE)
        self._bundle(cfg, "1", "org/other @ main")   # a NEIGHBOUR bundle, not this session's
        d = self._bundle(cfg, "2")
        with self._quiet():
            leaves.run_signoff(d, cfg)
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(self._admitted(), [str(self.target)])
        self.assertEqual(self.captured[0]["workdir"], cfg.root)          # (vi) cwd unmoved

    def test_publish_admits_the_bundles_own_checkout(self) -> None:
        # Its checkout is resolved by the same rule, but what is admitted is a no-remote
        # copy of it, the leaf's $PDCA_TARGET, and never the checkout itself (#932).
        cfg = self._cfg(publisher=_CLAUDE)
        d = self._bundle(cfg, "3")
        with self._quiet():
            leaves.run_publish(d, cfg)
        admitted = self._admitted()
        self.assertNotIn(str(self.target), admitted, "the publisher admitted the checkout")
        self.assertEqual(admitted, [(self.captured[-1]["env"] or {}).get("PDCA_TARGET")],
                         "the publisher must admit exactly its $PDCA_TARGET copy")
        self.assertTrue(_is_a_copy_of(admitted[0], self.target), admitted)
        self.assertFalse(Path(admitted[0]).parent.exists(), "the copy outlived the leaf")
        self.assertEqual(self.captured[-1]["workdir"], cfg.root)
        # (vi) the exit-contract env still rides along, unchanged by the grant.
        self.assertEqual((self.captured[-1]["env"] or {}).get(handoff.ENV_ROLE), "publisher")

    def test_signoff_batch_admits_each_targets_checkout_once(self) -> None:
        cfg = self._cfg(signoff=_CLAUDE)
        bundles = [self._bundle(cfg, "4"),
                   self._bundle(cfg, "5", "org/other @ main"),
                   self._bundle(cfg, "6")]                       # same target as issue_4
        with self._quiet():
            leaves.run_signoff_batch(cfg, bundles)
        self.assertEqual(len(self.captured), 1, "one seeded session over the whole batch")
        self.assertEqual(self._admitted(), [str(self.target), str(self.other)])

    def test_act_admits_the_reviewed_bundles_checkouts_once(self) -> None:
        cfg = self._cfg(act=_CLAUDE)
        cfg.act_cadence = 1
        self._frozen(cfg, "7")
        self._frozen(cfg, "8", "org/other @ main")
        self._frozen(cfg, "9")                                   # same target as issue_7
        with self._quiet():
            leaves.run_act(cfg, "2026-08-16")
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(self._admitted(), [str(self.target), str(self.other)])

    # -- (vii) the plan-advisory revision pass, a seventh bundle-scoped spawn (#550) ----
    def test_plan_revision_admits_the_bundles_checkouts(self) -> None:
        cfg = self._cfg(planner=_CLAUDE, plan_advisory_leaves=[_PLAN_REVIEWER])
        d = self._bundle(cfg, "50")                     # default target → self.target
        with self._quiet():
            leaves.run_plan_advisory_batch(cfg, [d])
        self.assertEqual(len(self.captured), 1, "one revision spawn over the reviewed bundle")
        self.assertEqual(self._admitted(), [str(self.target)])
        self.assertEqual(self.captured[0]["workdir"], cfg.root)          # (vi) cwd unmoved
        # (vi) the prompt itself must not move — only the admission argv is new.
        self.assertEqual(self.captured[0]["prompt"], leaves._plan_revision_prompt(cfg, [d]))

    def test_plan_revision_admits_nothing_when_its_bundles_checkout_is_absent(self) -> None:
        # Mirrors test_a_bundle_scoped_session_never_widens_to_the_known_targets: the
        # fixture's known-target set is proven non-empty first (through the one leaf that
        # may use it, Plan), so the revision's negative means something rather than passing
        # for the wrong reason — the revision session already has a bundle and must never
        # fall back to `[publisher.checkouts]` / other briefs' targets (leaves.py:830-841).
        cfg = self._cfg(planner=_CLAUDE, plan_advisory_leaves=[_PLAN_REVIEWER],
                        checkouts={"org/repo": str(self.target)})
        with self._quiet():
            leaves.do_plan(self._unplanned(cfg, "51"), cfg)
        self.assertEqual(self._admitted(0), [str(self.target)],
                         "fixture check: this instance HAS a known target, so a leaf "
                         "falling back would visibly admit it")
        d = self._bundle(cfg, "52", "org/absent @ main")   # named, but not checked out here
        with self._quiet():
            leaves.run_plan_advisory_batch(cfg, [d])
        self.assertEqual(len(self.captured), 2)
        self._admits_nothing(
            1, "the revision spawn admitted the instance's known targets for a bundle "
               "whose own checkout is absent — a session that already has a bundle must "
               "never widen to the instance's other targets")

    def test_plan_revision_generic_family_planner_spawns_with_no_admission(self) -> None:
        cfg = self._cfg(planner=_GENERIC, plan_advisory_leaves=[_PLAN_REVIEWER])
        d = self._bundle(cfg, "53")
        with self._quiet():
            leaves.run_plan_advisory_batch(cfg, [d])
        self._admits_nothing(
            0, "spawn faked a grant for a family that has no grounding flag")
        self.assertEqual(self.captured[0]["workdir"], cfg.root)

    # -- (ii) the pre-brief fallback: PLAN's, and only Plan's --------------------
    def test_plan_admits_the_instances_known_targets(self) -> None:
        # do_plan runs on an UNPLANNED bundle — there is no brief to resolve, which is
        # the whole point of the beat. The set is what the instance already names:
        # [publisher.checkouts] first, then what its existing briefs resolve to.
        cfg = self._cfg(planner=_CLAUDE, checkouts={"org/repo": str(self.target)})
        self._bundle(cfg, "20", "org/other @ main")
        with self._quiet():
            leaves.do_plan(self._unplanned(cfg, "21"), cfg)
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(self._admitted(), [str(self.target), str(self.other)])
        self.assertEqual(self.captured[0]["workdir"], cfg.root)

    def test_plan_batch_admits_the_instances_known_targets(self) -> None:
        # `do_plan_batch`'s CSV/default path picks its ids MID-session, so not even a
        # bundle list exists to resolve from; an id-seeded batch is UNPLANNED for the
        # same reason. Both land on the same known-target set.
        cfg = self._cfg(planner=_CLAUDE)
        self._bundle(cfg, "22", "org/other @ main")
        self._unplanned(cfg, "23")
        with self._quiet():
            leaves.do_plan_batch(cfg, ids=["23"])
            leaves.do_plan_batch(cfg, csv="issues.csv")
        self.assertEqual(len(self.captured), 2)
        self.assertEqual(self._admitted(0), [str(self.other)])
        self.assertEqual(self._admitted(1), [str(self.other)])

    def test_an_archived_brief_still_names_a_known_target(self) -> None:
        # `results/completed/issue_*` is the archive convention (config.py:496-512): a
        # brief there is an existing brief, so its checkout is a known target too.
        cfg = self._cfg(planner=_CLAUDE)
        archived = cfg.bundle_root / "completed" / "issue_24"
        archived.mkdir(parents=True)
        (archived / "brief.md").write_text(
            "- **Slug:** s\n- **Repo + branch target:** org/other @ main\n", encoding="utf-8")
        with self._quiet():
            leaves.do_plan(self._unplanned(cfg, "25"), cfg)
        self.assertEqual(self._admitted(), [str(self.other)])

    def test_nothing_known_admits_nothing(self) -> None:
        # No config, no briefs, nothing on disk to point at: the set is empty rather
        # than guessed — no tracker-URL derivation, no parent, no "probably next door".
        cfg = self._cfg(planner=_CLAUDE)
        with self._quiet():
            leaves.do_plan(self._unplanned(cfg, "26"), cfg)
        self._admits_nothing(0, "an instance that names no target must grant none")

    def test_a_replan_over_an_existing_brief_stays_at_that_bundles_target(self) -> None:
        # The fallback is for an EMPTY resolved set (criterion ii). A re-plan (an
        # iterate-to-Plan) has a brief, so it resolves like any other session and must
        # not pick up the instance's other targets on top.
        cfg = self._cfg(planner=_CLAUDE, checkouts={"org/other": str(self.other)})
        with self._quiet():
            leaves.do_plan(self._bundle(cfg, "27"), cfg)
        self.assertEqual(self._admitted(), [str(self.target)],
                         "a briefed Plan session resolved its own target, so the "
                         "known-target fallback must not fire on top of it")

    def test_a_bundle_scoped_session_never_widens_to_the_known_targets(self) -> None:
        """Sign-off / batch / Act / publish have a bundle to be about — when its brief
        names a repo this host has no checkout of, the honest grant is NOTHING.

        This is the regression the previous attempt shipped: one fallback for all six
        spawns silently handed a sign-off session the instance's OTHER checkouts. The
        fixture is built so that mistake is VISIBLE — the instance's known-target set is
        non-empty here, and the first assertion proves it through the one leaf that may
        use it (Plan). A fixture without that would pass while admitting nothing for the
        wrong reason.
        """
        cfg = self._cfg(planner=_CLAUDE, signoff=_CLAUDE, publisher=_CLAUDE, act=_CLAUDE,
                        checkouts={"org/repo": str(self.target)})
        cfg.act_cadence = 1
        self._bundle(cfg, "40")                                  # resolvable: → self.target
        absent = self._frozen(cfg, "41", "org/absent @ main")     # named, but not on disk
        with self._quiet():
            leaves.do_plan(self._unplanned(cfg, "42"), cfg)
        self.assertEqual(self._admitted(0), [str(self.target)],
                         "fixture check: this instance HAS a known target, so a leaf "
                         "falling back would visibly admit it")
        with self._quiet():
            leaves.run_signoff(absent, cfg)
            leaves.run_signoff_batch(cfg, [absent])
            leaves.run_act(cfg, "2026-08-16")       # covered == the frozen bundle only
            leaves.run_publish(absent, cfg)
        self.assertEqual(len(self.captured), 5)
        for i, leaf in ((1, "run_signoff"), (2, "run_signoff_batch"),
                        (3, "run_act"), (4, "run_publish")):
            self._admits_nothing(
                i, f"{leaf} admitted {self.captured[i]['extra_argv']} for a bundle whose "
                   "target is not checked out here — a session that already has a bundle "
                   "must never widen to the instance's other targets")

    # -- (iii) never a lane worktree --------------------------------------------
    def test_no_spawn_admits_a_lane_worktree(self) -> None:
        cfg = self._cfg(signoff=_CLAUDE, publisher=_CLAUDE, planner=_CLAUDE, act=_CLAUDE)
        wt = self.tmp / ("repo" + worktree.WT_SUFFIX)
        sp.run(["git", "init", "-q", str(wt)], check=True, capture_output=True)
        # The trap has to be live, or the negative proves nothing: run SERIALLY,
        # `lane.current()` is None (lane.py:26-28), so `worktree._wt_dir` names the
        # unsuffixed `<name>.pdca-wt` and `worktree.path()` hands it back — this is
        # exactly what a `_reviewer_target`-based resolver would have admitted.
        probe = self._bundle(cfg, "30")
        self.assertEqual(worktree.path(probe, cfg), wt)
        self._drive_all_six(cfg)
        for i in range(len(self.captured)):
            for admitted in self._admitted(i):
                self.assertNotIn(worktree.WT_SUFFIX, admitted,
                                 f"spawn {i} admitted a harness-owned worktree: {admitted}")

    # -- (iv) nothing wider ------------------------------------------------------
    def test_no_spawn_admits_a_directory_nobody_named(self) -> None:
        cfg = self._cfg(signoff=_CLAUDE, publisher=_CLAUDE, planner=_CLAUDE, act=_CLAUDE,
                        checkouts={"org/repo": str(self.target)})
        self._drive_all_six(cfg)
        allowed = {str(self.target), str(self.other)}
        for i in range(len(self.captured)):
            admitted = self._admitted(i)
            if _ALL_SIX[i] == "publisher":
                # Nothing, or one copy of a named checkout (#932): a
                # `<checkout>.pdca-publish-*` directory beside it, holding the clone.
                # Never the checkout itself, nor anything else.
                self.assertLessEqual(len(admitted), 1,
                                     f"the publisher spawn admitted {admitted}")
                for path in admitted:
                    self.assertTrue(any(_is_a_copy_of(path, Path(p)) for p in allowed),
                                    f"the publisher spawn admitted {path}, not a copy of "
                                    "a named checkout")
            else:
                self.assertTrue(admitted, f"spawn {i} admitted nothing at all")
                self.assertLessEqual(set(admitted), allowed,
                                     f"spawn {i} admitted more than the config and the "
                                     f"briefs name: {admitted}")
            # Named explicitly, because these two are the failure modes that matter: an
            # unrelated checkout next door, and the parent directory holding them all.
            self.assertNotIn(str(self.unrelated), admitted)
            self.assertNotIn(str(self.tmp), admitted)

    def test_a_target_that_is_not_on_disk_is_not_admitted(self) -> None:
        # Existence-restricted (criterion i): a brief may name a repo this machine has
        # no checkout of — admitting the path anyway would be a grant to nothing. Here
        # for Plan, the one leaf with a fallback: an unresolvable brief contributes
        # nothing to the known-target set either.
        cfg = self._cfg(planner=_CLAUDE)
        self._bundle(cfg, "31", "org/absent @ main")
        with self._quiet():
            leaves.do_plan(self._unplanned(cfg, "32"), cfg)
        self._admits_nothing(0, "a checkout that is not on this disk must not be granted")

    # -- (v) a family with no grounding mechanism --------------------------------
    def test_generic_family_spawns_are_byte_identical(self) -> None:
        cfg = self._cfg(signoff=_GENERIC, publisher=_GENERIC, planner=_GENERIC,
                        act=_GENERIC, checkouts={"org/repo": str(self.target)})
        self._drive_all_six(cfg)
        for i, spawn in enumerate(self.captured):
            self._admits_nothing(
                i, f"spawn {i} ({_ALL_SIX[i]}) faked a grant for a family that has no "
                   f"grounding flag — the argv must be what it was before #494")
            self.assertEqual(spawn["workdir"], cfg.root)
        # (vi) again, on the leaf that merges two env sources: the exit contract still
        # reaches a publisher whose family has no native STOP guard.
        self.assertEqual((self.captured[5]["env"] or {}).get(handoff.ENV_ROLE), "publisher")


# =====================================================================================
# What the publisher leaf's process actually holds (issue #931).
#
# The publisher runs after accept and reads tracker- and builder-authored text, so it must
# not be HANDED a forge credential, a git credential or a git transport: the driver, not a
# model, pushes and opens the draft PR. Every cell below is a REAL spawn through the real
# `leaves._invoke` (the class above swaps in a fake for every test, which never reaches
# the line that builds the child's environment). The publisher's argv is a shell script
# that records its own environment and what gh and git can reach with it; the cells assert
# on that record, on the filesystem and on exit codes.
# =====================================================================================
_GUARD_HOOK = Path(__file__).resolve().parents[1] / ".claude" / "hooks" / "builder_guard.py"

# The keys the publisher's scrub sets (criterion b), and the value where it is fixed.
# GIT_ALLOW_PROTOCOL is judged by what it does (no transport, not even `file`), and
# DBUS_SESSION_BUS_ADDRESS by where it leads (a bus that is not there), not by spelling.
_SCRUB = {"GH_CONFIG_DIR": None, "GLAB_CONFIG_DIR": None, "GIT_CONFIG_GLOBAL": None,
          "GIT_CONFIG_SYSTEM": None, "GIT_CONFIG_COUNT": "0", "GIT_SSH_COMMAND": None,
          "GIT_ASKPASS": None, "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": None,
          "DBUS_SESSION_BUS_ADDRESS": None}
# Every way the leaf's git could name a transport, as git's arguments, and the protocol git
# names when it refuses it. The built-in transports; `ext`, which runs a command as one; a
# remote helper under any name, reached by `<name>::<address>`, by a URL scheme git does
# not know, or by `remote.<name>.vcs` — and among those names `none`, which an allow-list
# that says "none" would let through. Each is refused at once or points nowhere, so a probe
# that escapes the scrub still stays offline. (The empty name, `::<address>`, is the one an
# empty allow-list cannot refuse: no probe here; leaves.py says why at GIT_ALLOW_PROTOCOL.)
_ANY_NAME = "pdca-made-up-931"
_TRANSPORTS = {
    "https": (("ls-remote", "https://127.0.0.1:9/o/r.git"), "https"),
    "http": (("ls-remote", "http://127.0.0.1:9/o/r.git"), "http"),
    "ssh": (("ls-remote", "ssh://127.0.0.1:9/o/r.git"), "ssh"),
    "git": (("ls-remote", "git://127.0.0.1:9/o/r.git"), "git"),
    "file-url": (("ls-remote", "file://$d/no-such-repo.git"), "file"),
    "path": (("ls-remote", "$d/no-such-repo.git"), "file"),
    "ext": (("ls-remote", "ext::true"), "ext"),
    "helper-none": (("ls-remote", "none::nowhere"), "none"),
    "helper-any": (("ls-remote", f"{_ANY_NAME}::nowhere"), _ANY_NAME),
    "scheme-any": (("ls-remote", f"{_ANY_NAME}://127.0.0.1:9/o/r.git"), _ANY_NAME),
    "vcs-none": (("-c", "remote.probe.vcs=none", "-c", "remote.probe.url=nowhere",
                  "ls-remote", "probe"), "none"),
    "vcs-any": (("-c", f"remote.probe.vcs={_ANY_NAME}", "-c", "remote.probe.url=nowhere",
                 "ls-remote", "probe"), _ANY_NAME),
}

# What a real leaf spawn records: its whole environment (as JSON), then what gh / glab /
# git find with it. `@DUMP@` is the record dir, `@PY@` this interpreter. `gh auth status`
# runs only once `gh auth token` found no token: with one in reach it would call the host.
# PROBE_* switch on the push / ls-remote probes of criterion (e).
_LEAF_SCRIPT = r"""#!/bin/sh
d='@DUMP@'
'@PY@' -c 'import json, os, sys
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump(dict(os.environ), f)' "$d/env.json"
test -d "$GH_CONFIG_DIR"; echo $? > "$d/gh-config-isdir"
ls -A "$GH_CONFIG_DIR" > "$d/gh-config" 2>&1
test -d "$GLAB_CONFIG_DIR"; echo $? > "$d/glab-config-isdir"
ls -A "$GLAB_CONFIG_DIR" > "$d/glab-config" 2>&1
test -f "$GIT_CONFIG_GLOBAL"; echo $? > "$d/gitconfig-global-isfile"
(wc -c < "$GIT_CONFIG_GLOBAL") > "$d/gitconfig-global-size" 2>&1
test -f "$GIT_CONFIG_SYSTEM"; echo $? > "$d/gitconfig-system-isfile"
(wc -c < "$GIT_CONFIG_SYSTEM") > "$d/gitconfig-system-size" 2>&1
sh -c "$GIT_SSH_COMMAND" > /dev/null 2>&1; echo $? > "$d/ssh-rc"
sh -c "$GIT_ASKPASS" > /dev/null 2>&1; echo $? > "$d/askpass-rc"
case "${DBUS_SESSION_BUS_ADDRESS:-}" in
  unix:path=*) if [ -e "${DBUS_SESSION_BUS_ADDRESS#unix:path=}" ]; then echo there
               else echo absent; fi ;;
  *) echo "not a unix path" ;;
esac > "$d/bus-path"
command -v gh > "$d/gh-path" 2>&1
if [ -n "${PROBE_GH:-}" ]; then
  gh auth token > "$d/gh-token" 2>&1; echo $? > "$d/gh-token-rc"
  if [ "$(cat "$d/gh-token-rc")" = 0 ]; then
    echo "not run: gh found a token, and checking it would call the host" > "$d/gh-status"
    echo 0 > "$d/gh-status-rc"
  else
    gh auth status > "$d/gh-status" 2>&1; echo $? > "$d/gh-status-rc"
  fi
fi
probe() {
  n=$1; shift
  git "$@" > "$d/transport-$n-out" 2>&1; echo $? > "$d/transport-$n-rc"
}
@PROBES@
if [ -n "${PROBE_CHECKOUT:-}" ]; then
  git -C "$PROBE_CHECKOUT" push origin HEAD:refs/heads/injected \
    > "$d/origin-push-out" 2>&1; echo $? > "$d/origin-push-rc"
  git -C "$PROBE_CHECKOUT" push "$PROBE_BARE" HEAD:refs/heads/injected-path \
    > "$d/path-push-out" 2>&1; echo $? > "$d/path-push-rc"
fi
if [ -n "${PROBE_URL:-}" ]; then
  git ls-remote "$PROBE_URL" > "$d/url-out" 2>&1; echo $? > "$d/url-rc"
fi
""".replace("@PROBES@", "\n".join(f"probe {name} " + " ".join(f'"{a}"' for a in args)
                                  for name, (args, _proto) in _TRANSPORTS.items()))

# The parent's forge and git variables, every one criterion (a) names, plus the operator's
# own gh / glab config dirs, session bus and prompt setting, which the scrub replaces, and
# the forge tokens a CI job carries under names outside the forge prefixes. Each value but
# the agent's pid and the count carries `forge-sekret`, so a leak shows wherever it lands.
# The session bus is a dead address in every cell: a leaf that kept it must never reach
# the bus (and keyring) of whoever runs the suite.
_FORGE_ENV = {
    "GH_TOKEN": "forge-sekret-gh", "GITHUB_TOKEN": "forge-sekret-github",
    "GH_ENTERPRISE_TOKEN": "forge-sekret-ghe", "GITLAB_TOKEN": "forge-sekret-gitlab",
    "GLAB_TOKEN": "forge-sekret-glab", "BITBUCKET_TOKEN": "forge-sekret-bitbucket",
    "GITEA_TOKEN": "forge-sekret-gitea", "FORGEJO_TOKEN": "forge-sekret-forgejo",
    "SSH_AUTH_SOCK": "/nonexistent/forge-sekret-agent", "SSH_AGENT_PID": "4242",
    "SSH_ASKPASS": "/nonexistent/forge-sekret-askpass",
    "GIT_CONFIG_PARAMETERS": "'credential.helper'='store --file=/operator/forge-sekret-p'",
    "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.helper",
    "GIT_CONFIG_VALUE_0": "store --file=/operator/forge-sekret-git-credentials",
    "GIT_DIR": "/operator/forge-sekret-gitdir", "GIT_TERMINAL_PROMPT": "1",
    "DBUS_STARTER_ADDRESS": "unix:path=/nonexistent/forge-sekret-starter-bus",
    "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent/forge-sekret-session-bus",
    "GH_CONFIG_DIR": "/operator/forge-sekret-gh",
    "GLAB_CONFIG_DIR": "/operator/forge-sekret-glab",
    "GL_TOKEN": "forge-sekret-gl", "CI_JOB_TOKEN": "forge-sekret-ci-job",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "forge-sekret-actions-oidc-request",
    "ACTIONS_RUNTIME_TOKEN": "forge-sekret-actions-runtime",
}
# Must be ABSENT from the leaf, not blanked: the inherited keys the scrub does not set back.
# PDCA_TARGET is not among them: the driver sets it to the publisher's copy, when there is
# one (issue #932), and never lets the inherited value through (_assert_holds_no_forge_key).
_REMOVED = tuple(k for k in _FORGE_ENV if k not in _SCRUB) + ("PDCA_WORKTREE",)
_FORGE_GROUPS = ("GIT_", "GH_", "GLAB_")
# What a model CLI logs in to its model with (criterion c). Values with spaces, `=` and
# `/` show nothing rewrote them on the way.
_MODEL_ENV = {
    "ANTHROPIC_API_KEY": "model sk-ant=api/key+1", "CLAUDE_CODE_USE_BEDROCK": "1",
    "AWS_ACCESS_KEY_ID": "model-aws-id", "AWS_SECRET_ACCESS_KEY": "model aws=secret/+",
    "AWS_SESSION_TOKEN": "model-aws-session=token",
    "GOOGLE_APPLICATION_CREDENTIALS": "/operator/model gcp/creds.json",
    "GOOGLE_API_KEY": "model-google-api-key", "GEMINI_API_KEY": "model-gemini=key",
    "OPENAI_API_KEY": "model sk-openai", "AZURE_OPENAI_API_KEY": "model-azure-openai",
}

# -- a fake session bus: the OS keyring gh reads its login from, with no real keyring ----
# The D-Bus wire format, little-endian out, either order in, for the few types the Secret
# Service lookup uses. Alignment is from the message start or the body start.
_ALIGN = {"y": 1, "b": 4, "n": 2, "q": 2, "i": 4, "u": 4, "x": 8, "t": 8, "d": 8, "s": 4,
          "o": 4, "g": 1, "a": 4, "(": 8, "{": 8, "v": 1, "h": 4}
_FIXED = {"y": "B", "b": "I", "n": "h", "q": "H", "i": "i", "u": "I", "x": "q", "t": "Q",
          "d": "d", "h": "I"}


def _dbus_types(sig: str) -> list[str]:
    """``sig`` split into its complete types: ``"aoo"`` → ``["ao", "o"]``."""
    out, i = [], 0
    while i < len(sig):
        j = i
        while sig[j] == "a":
            j += 1
        if sig[j] in "({":
            depth = 0
            for k in range(j, len(sig)):
                depth += sig[k] in "({"
                depth -= sig[k] in ")}"
                if depth == 0:
                    j = k
                    break
        out.append(sig[i:j + 1])
        i = j + 1
    return out


def _dbus_put(buf: bytearray, t: str, v) -> None:
    buf += b"\0" * (-len(buf) % _ALIGN[t[0]])
    if t[0] in _FIXED:
        buf += struct.pack("<" + _FIXED[t[0]], v)
    elif t[0] in "so":
        raw = v.encode()
        buf += struct.pack("<I", len(raw)) + raw + b"\0"
    elif t[0] == "g":
        buf += bytes([len(v)]) + v.encode() + b"\0"
    elif t[0] == "v":
        _dbus_put(buf, "g", v[0])
        _dbus_put(buf, v[0], v[1])
    elif t[0] == "a":
        at = len(buf)
        buf += b"\0\0\0\0"
        buf += b"\0" * (-len(buf) % _ALIGN[t[1]])
        start = len(buf)
        for item in (v.items() if t[1] == "{" else v):
            _dbus_put(buf, t[1:], item)
        struct.pack_into("<I", buf, at, len(buf) - start)
    else:                                                    # a struct or a dict entry
        for sub, value in zip(_dbus_types(t[1:-1]), v):
            _dbus_put(buf, sub, value)


def _dbus_get(data: bytes, pos: int, t: str, order: str):
    pos += -pos % _ALIGN[t[0]]
    if t[0] in _FIXED:
        fmt = order + _FIXED[t[0]]
        return struct.unpack_from(fmt, data, pos)[0], pos + struct.calcsize(fmt)
    if t[0] in "so":
        n = struct.unpack_from(order + "I", data, pos)[0]
        return data[pos + 4:pos + 4 + n].decode(), pos + 5 + n
    if t[0] == "g":
        n = data[pos]
        return data[pos + 1:pos + 1 + n].decode(), pos + 2 + n
    if t[0] == "v":
        sig, pos = _dbus_get(data, pos, "g", order)
        value, pos = _dbus_get(data, pos, sig, order)
        return (sig, value), pos
    if t[0] == "a":
        n = struct.unpack_from(order + "I", data, pos)[0]
        pos += 4
        pos += -pos % _ALIGN[t[1]]
        items, end = [], pos + n
        while pos < end:
            item, pos = _dbus_get(data, pos, t[1:], order)
            items.append(item)
        return (dict(items) if t[1] == "{" else items), pos
    values = []
    for sub in _dbus_types(t[1:-1]):
        value, pos = _dbus_get(data, pos, sub, order)
        values.append(value)
    return tuple(values), pos


class _FakeSessionBus:
    """A session bus on a unix socket, with a Secret Service on it holding one gh login —
    where `gh auth login` keeps the token on a Linux desktop, and where gh looks when its
    environment and config hold none. Stdlib only; it speaks just the part of D-Bus that
    lookup uses. ``connections`` counts the clients that connected, ``calls`` names what
    they asked."""

    LOGIN = "/org/freedesktop/secrets/collection/login"
    ITEM = LOGIN + "/1"
    SESSION = "/org/freedesktop/secrets/session/1"

    def __init__(self, path: Path, secret: str) -> None:
        self.address = f"unix:path={path}"
        self.secret = secret
        self.connections = 0
        self.calls: list[str] = []
        self._serial = itertools.count(1)
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(path))
        self._sock.listen()
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        self._sock.close()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with conn, conn.makefile("rb") as stream:
            try:
                if stream.read(1) != b"\0":
                    return
                while True:                         # the line-based authentication
                    line = stream.readline().rstrip(b"\r\n")
                    if not line:
                        return
                    if line.startswith((b"AUTH EXTERNAL", b"DATA")):
                        conn.sendall(b"OK " + b"0" * 32 + b"\r\n")
                    elif line == b"NEGOTIATE_UNIX_FD":
                        conn.sendall(b"ERROR\r\n")
                    elif line == b"BEGIN":
                        break
                    else:
                        conn.sendall(b"REJECTED EXTERNAL\r\n")
                while True:
                    head = stream.read(16)
                    if len(head) < 16:
                        return
                    order = ">" if head[:1] == b"B" else "<"
                    length, serial, fields = struct.unpack(order + "III", head[4:16])
                    body_at = 16 + fields + (-(16 + fields) % 8)
                    data = head + stream.read(body_at - 16 + length)
                    header = {code: value for code, (_sig, value)
                              in _dbus_get(data, 12, "a(yv)", order)[0]}
                    body, args, pos = data[body_at:], [], 0
                    for t in _dbus_types(header.get(8, "")):
                        value, pos = _dbus_get(body, pos, t, order)
                        args.append(value)
                    if head[1] == 1:                # a method call wants an answer
                        conn.sendall(self._answer(serial, header.get(2), header.get(3), args))
            except (OSError, ValueError, IndexError, struct.error):
                return

    def _answer(self, serial: int, interface: str | None, member: str | None,
                args: list) -> bytes:
        self.calls.append(f"{interface}.{member}")
        found = [self.ITEM] if (member == "SearchItems" and args
                                and args[0].get("service") == "gh:github.com") else []
        secret = (self.SESSION, b"", self.secret.encode(), "text/plain")
        replies = {
            "Hello": ("s", [":1.1"]),
            "AddMatch": ("", []), "RemoveMatch": ("", []), "Close": ("", []),
            "ReadAlias": ("o", [self.LOGIN]),
            "OpenSession": ("vo", [("s", ""), self.SESSION]),
            "Unlock": ("aoo", [args[0] if args else [], "/"]),
            "GetSecret": ("(oayays)", [secret]),
            "GetSecrets": ("a{o(oayays)}", [{self.ITEM: secret}]),
        }
        if member == "Get" and args[1:] == ["Collections"]:
            reply = ("v", [("ao", [self.LOGIN])])
        elif member == "Get" and args[1:] == ["Locked"]:
            reply = ("v", [("b", False)])
        elif member == "SearchItems":
            service = interface == "org.freedesktop.Secret.Service"
            reply = ("aoao", [found, []]) if service else ("ao", [found])
        else:
            reply = replies.get(member or "")
        sig, values = reply or ("s", [f"the fake bus has no {interface}.{member}"])
        body = bytearray()
        for t, value in zip(_dbus_types(sig), values):
            _dbus_put(body, t, value)
        fields = [(5, ("u", serial)), (6, ("s", ":1.1"))]
        if sig:
            fields.append((8, ("g", sig)))
        if reply is None:
            fields.append((4, ("s", "org.freedesktop.DBus.Error.UnknownMethod")))
        out = bytearray(b"l" + bytes([2 if reply else 3, 0, 1]))
        out += struct.pack("<II", len(body), next(self._serial))
        _dbus_put(out, "a(yv)", fields)
        out += b"\0" * (-len(out) % 8)
        return bytes(out + body)


@contextlib.contextmanager
def _fds_to(path: Path):
    """Point this process's fds 1 and 2 at ``path``: publish runs its git steps with the
    terminal inherited, and their output must not land in the suite's own (issue #402)."""
    sys.stdout.flush()
    sys.stderr.flush()
    saved = [os.dup(1), os.dup(2)]
    with open(path, "w", encoding="utf-8") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    try:
        yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        for fd, copy in zip((1, 2), saved):
            os.dup2(copy, fd)
            os.close(copy)


def _make_sandbox_layout(parent: Path) -> tuple[Path, Path]:
    """A stand-in system ``bwrap`` in ``parent/usr-bin`` and the installer's layout beside
    it: ``parent/sandbox-bin`` (0755) holding only an identical, executable ``bwrap``. As
    ``_make_layout`` in test_leaf_sandbox_install.py (tests/ is no package to import from)."""
    sys_bin = parent / "usr-bin"
    sys_bin.mkdir(parents=True)
    os.chmod(parent, 0o755)  # the trust check reads it too (#1079); umask may be 002
    d = parent / "sandbox-bin"
    d.mkdir()
    os.chmod(d, 0o755)
    for bwrap in (sys_bin / "bwrap", d / "bwrap"):
        bwrap.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(bwrap, 0o755)
    return sys_bin, d


class _FakeSandboxOwner:
    """``os.stat`` that reports uid 0 as the owner of the sandbox-bin directory, its parent and
    its ``bwrap`` and the truth for everything else, so the real trust check runs. As
    ``_FakeOwner`` in test_leaf_sandbox_install.py."""

    def __init__(self, bin_dir: Path) -> None:
        self.paths = {bin_dir.parent, bin_dir, bin_dir / "bwrap"}
        self.real = os.stat

    def __call__(self, path, *args, **kwargs):
        st = self.real(path, *args, **kwargs)
        if not (isinstance(path, (str, os.PathLike)) and Path(path) in self.paths):
            return st
        fields = list(st[:10])
        fields[4] = 0
        return os.stat_result(fields)

    def patch(self, case: unittest.TestCase) -> None:
        p = mock.patch("os.stat", side_effect=self)
        p.start()
        case.addCleanup(p.stop)


class PublisherLeafEnvironment(unittest.TestCase):
    """Real spawns: ``leaves._invoke`` is NEVER replaced in this class."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "instance"
        (self.root / "results").mkdir(parents=True)
        # The target checkout, a sibling of the instance root as `<root>/../<repo>`
        # resolves it, with a commit and a push-capable `origin`: a local bare repo.
        self.bare = self.tmp / "origin.git"
        sp.run(["git", "init", "-q", "--bare", str(self.bare)], check=True,
               capture_output=True)
        self.target = self.tmp / "repo"
        self.target.mkdir()
        sp.run(["git", "init", "-q", str(self.target)], check=True, capture_output=True)
        self._git(self.target, "symbolic-ref", "HEAD", "refs/heads/main")
        (self.target / "x.txt").write_text("base\n", encoding="utf-8")
        self._git(self.target, "add", "x.txt")
        self._git(self.target, "commit", "-q", "-m", "the base")
        self._git(self.target, "remote", "add", "origin", str(self.bare))
        self._git(self.target, "push", "-q", "origin", "main")
        self._git(self.target, "fetch", "-q", "origin")
        for key, value in (("user.name", "Driver"), ("user.email", "driver@example.com"),
                           ("commit.gpgsign", "false")):
            self._git(self.target, "config", key, value)
        # The parent's HOME: the operator's as far as the leaf can tell, nobody's real one.
        self.home = self.tmp / "operator-home"
        self.home.mkdir()
        self._n = itertools.count()
        _sandbox_starts(self)

    def tearDown(self) -> None:
        self.root.chmod(0o755)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- fixtures ---------------------------------------------------------------
    @staticmethod
    def _git(repo: Path, *args: str) -> str:
        return sp.run(["git", "-C", str(repo), "-c", "user.name=t",
                       "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
                      check=True, capture_output=True, text=True).stdout.strip()

    def _refs(self, repo: Path) -> str:
        return self._git(repo, "for-each-ref", "--format=%(refname) %(objectname)")

    def _cfg(self) -> Config:
        cfg = Config(
            root=self.root,
            bundle_root=self.root / "results",
            process_dir=self.root / "process",
            templates_dir=self.root / "templates",
            default_branch="main",
            tracker_system="github",
            tracker_url="",
            issue_id_example="1",
            builder=LeafConfig(mode="stub"),
            reviewer=LeafConfig(mode="stub"),
            base_remote="origin",
        )
        cfg.repo_checkouts = {}
        return cfg

    def _bundle(self, cfg: Config, iid: str) -> Path:
        d = cfg.bundle(iid)
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            f"- **Slug:** slug-{iid}\n- **Repo + branch target:** org/repo @ main\n",
            encoding="utf-8")
        return d

    def _frozen(self, cfg: Config, iid: str) -> Path:
        """An accepted (COMPLETE) bundle with a patch that applies to the checkout."""
        d = self._bundle(cfg, iid)
        (d / "patch.diff").write_text(_PATCH, encoding="utf-8")
        (d / "check-gates.json").write_text("[]\n", encoding="utf-8")
        (d / "SUMMARY.md").write_text(
            "## 9. Check sign-off\n- Outcome: accepted\n", encoding="utf-8")
        return d

    def _with_gh_shim(self) -> None:
        hooks = self.root / ".claude" / "hooks"       # a codex publisher gets the gh shim
        hooks.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_GUARD_HOOK, hooks / "builder_guard.py")

    def _leaf(self, family: str = "claude", *, interactive: bool = True,
              extra_script: str = "") -> tuple[LeafConfig, Path]:
        """A command-mode leaf whose argv is the recording script, and its record dir."""
        n = next(self._n)
        dump = self.tmp / f"dump-{n}"
        dump.mkdir()
        script = _claude_script(self.tmp / f"leaf-{n}",
                                _LEAF_SCRIPT.replace("@DUMP@", str(dump))
                                .replace("@PY@", sys.executable) + extra_script)
        return (LeafConfig(mode="command", family=family, argv=[str(script)],
                           interactive=interactive), dump)

    def _parent(self, environ: dict[str, str | None] | None = None) -> dict[str, str | None]:
        """The driver's environment for a real spawn: the forge/git set, the model logins,
        a fixture HOME, and an inherited PDCA_TARGET / PDCA_WORKTREE naming the real
        checkout. No handoff keys: the driver is not itself inside a leaf session, even
        when the suite's runner is. ``environ`` overrides it; a value of None unsets that
        key."""
        return {**_FORGE_ENV, **_MODEL_ENV,
                "PDCA_TARGET": str(self.target), "PDCA_WORKTREE": str(self.target),
                "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"),
                "AN_ORDINARY_SETTING": "ordinary",
                "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
                handoff.ENV_ROLE: None, handoff.ENV_STATE: None,
                **(environ or {})}

    @contextlib.contextmanager
    def _as_parent(self, parent: dict[str, str | None]):
        with mock.patch.dict(os.environ, {k: v for k, v in parent.items() if v is not None}), \
                LeafWorkspaceAdmission._quiet() as out:
            for key in (k for k, v in parent.items() if v is None):
                os.environ.pop(key, None)       # restored by patch.dict on exit
            yield out

    @staticmethod
    def _read(dump: Path) -> dict[str, str]:
        rec = {p.name: p.read_text(encoding="utf-8").strip() for p in dump.iterdir()
               if p.name != "env.json"}
        env = dump / "env.json"
        rec["env"] = json.loads(env.read_text(encoding="utf-8")) if env.is_file() else None
        return rec

    def _real_publish(self, family: str = "claude", *, interactive: bool = True,
                      environ: dict[str, str | None] | None = None, extra_script: str = "",
                      iid: str | None = None) -> tuple[dict, dict, str]:
        """Spawn a real command-mode publisher through the real ``run_publish``; returns
        (the record, the parent environment, what the driver printed)."""
        cfg = self._cfg()
        d = self._frozen(cfg, iid or f"9{next(self._n)}")
        cfg.publisher, dump = self._leaf(family, interactive=interactive,
                                         extra_script=extra_script)
        parent = self._parent(environ)
        with self._as_parent(parent) as out:
            leaves.run_publish(d, cfg)
        return self._read(dump), parent, out.getvalue()

    # Never assert over the leaf's whole environment: a failure would print all of it,
    # and it holds the real environment of whoever runs the suite. Messages name keys only.
    def _assert_holds_no_forge_key(self, rec: dict, parent: dict) -> dict:
        """Criterion (a)."""
        env = rec["env"]
        self.assertTrue(env, "the leaf recorded no environment at all")
        # Every key that got through, by name, in one failure.
        self.assertEqual([k for k in _REMOVED if parent.get(k) is not None and k in env], [],
                         "these reached the leaf (they must be removed, not blanked)")
        for key, value in parent.items():
            if value is not None and (key.startswith(_FORGE_GROUPS) or key in _REMOVED
                                      or key == "DBUS_SESSION_BUS_ADDRESS"):
                self.assertNotEqual(env.get(key), value,
                                    f"{key} arrived with its inherited value")
        for key, value in env.items():
            self.assertFalse("forge-sekret" in value,
                             f"{key} carries a forge/git value the parent exported")
        forge = sorted(k for k in env if k.startswith(_FORGE_GROUPS)
                       or k == "DBUS_SESSION_BUS_ADDRESS")
        self.assertEqual(forge, sorted(_SCRUB),
                         "GIT_/GH_/GLAB_/DBUS_SESSION_BUS_ADDRESS keys other than the "
                         "scrub's own reached the leaf")
        # Absent, or the driver's own copy of the target (#932): never what it inherited.
        if "PDCA_TARGET" in env:
            self.assertNotEqual(env["PDCA_TARGET"], parent.get("PDCA_TARGET"),
                                "PDCA_TARGET arrived with its inherited value")
            self.assertTrue(_is_a_copy_of(env["PDCA_TARGET"], self.target),
                            f"PDCA_TARGET is {env['PDCA_TARGET']}, not the publisher's copy")
        return env

    def _assert_scrub_in_force(self, rec: dict) -> None:
        """Criterion (b), by what each key does."""
        env = rec["env"]
        self.assertTrue(env, "the leaf recorded no environment at all")
        self.assertEqual(rec["gh-config-isdir"], "0", "GH_CONFIG_DIR names no directory")
        self.assertEqual(rec["gh-config"], "", "GH_CONFIG_DIR must name an empty directory")
        self.assertEqual(rec["glab-config-isdir"], "0", "GLAB_CONFIG_DIR names no directory")
        self.assertEqual(rec["glab-config"], "", "GLAB_CONFIG_DIR must name an empty directory")
        for which in ("global", "system"):
            self.assertEqual(rec[f"gitconfig-{which}-isfile"], "0",
                             f"GIT_CONFIG_{which.upper()} names no file")
            self.assertEqual(rec[f"gitconfig-{which}-size"], "0",
                             f"GIT_CONFIG_{which.upper()} must name an empty file")
        self.assertEqual(env.get("GIT_CONFIG_COUNT"), "0")
        self.assertNotEqual(rec["ssh-rc"], "0", "GIT_SSH_COMMAND must be a command that fails")
        self.assertNotEqual(rec["askpass-rc"], "0", "GIT_ASKPASS must be a command that fails")
        self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")
        for name, (_args, proto) in _TRANSPORTS.items():
            self.assertNotEqual(rec[f"transport-{name}-rc"], "0", f"{name}: git reached it")
            self.assertIn(f"transport '{proto}' not allowed", rec[f"transport-{name}-out"],
                          name)
        self.assertEqual(rec["bus-path"], "absent",
                         "DBUS_SESSION_BUS_ADDRESS must name a session bus that is not there")

    def _assert_gh_not_logged_in(self, rec: dict) -> None:
        # gh's own words are not printed: logged in, they name a token or an account.
        self.assertTrue(rec.get("gh-path"), "fixture check: the leaf found no gh to ask")
        self.assertNotEqual(rec["gh-token-rc"], "0", "`gh auth token` found a token")
        self.assertNotEqual(rec["gh-status-rc"], "0", "`gh auth status` reports a login")

    def _gh_outside(self, config: Path, bus: str) -> sp.CompletedProcess:
        """`gh auth token` as the operator's shell runs it: no scrub, no token in its
        environment, ``config`` as its config dir and ``bus`` as the session bus."""
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GH_", "GITHUB_"))}
        env.update({"GH_CONFIG_DIR": str(config), "DBUS_SESSION_BUS_ADDRESS": bus,
                    "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"),
                    "GH_NO_UPDATE_NOTIFIER": "1"})
        return sp.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=60,
                      env=env)

    def _require_gh(self) -> None:
        # Fails, never skips: `gh` is a registered doctor row on the gate host.
        self.assertTrue(shutil.which("gh"), "the real gh is not on PATH (doctor row `gh`)")

    # -- (a) forge/git keys are removed, not blanked ------------------------------------
    def test_publisher_holds_none_of_the_forge_or_git_keys_it_inherits(self) -> None:
        """Every key in ``_FORGE_ENV`` the scrub does not set back is absent, the CI
        tokens (``GL_TOKEN``, ``CI_JOB_TOKEN``, ``ACTIONS_*_TOKEN``) among them."""
        for family, interactive in (("claude", True), ("codex", True), ("generic", True),
                                    ("generic", False)):
            with self.subTest(family=family, interactive=interactive):
                if family == "codex":
                    self._with_gh_shim()
                rec, parent, _ = self._real_publish(family, interactive=interactive)
                env = self._assert_holds_no_forge_key(rec, parent)
                self.assertEqual(env.get("AN_ORDINARY_SETTING"), "ordinary")
                if interactive:
                    self.assertEqual(env.get(handoff.ENV_ROLE), "publisher")

    # -- (b) the scrub's own keys are set -----------------------------------------------
    def test_publisher_points_gh_glab_and_git_at_nothing(self) -> None:
        for family, interactive in (("claude", True), ("codex", True), ("generic", False)):
            with self.subTest(family=family, interactive=interactive):
                if family == "codex":
                    self._with_gh_shim()
                rec, _, _ = self._real_publish(family, interactive=interactive)
                self._assert_scrub_in_force(rec)

    # -- (c) model-provider keys and HOME arrive untouched ------------------------------
    def test_publisher_keeps_every_model_provider_key_and_home_byte_for_byte(self) -> None:
        for family, interactive in (("claude", True), ("generic", False)):
            with self.subTest(family=family, interactive=interactive):
                rec, _, _ = self._real_publish(family, interactive=interactive)
                self.assertTrue(rec["env"], "the leaf recorded no environment at all")
                for key, value in {**_MODEL_ENV, "HOME": str(self.home)}.items():
                    self.assertEqual(rec["env"].get(key), value, f"{key} did not arrive as is")

    # -- (d) no gh login: not from hosts.yml, not from the OS keyring --------------------
    def test_publisher_gh_finds_no_login_in_the_operators_hosts_yml(self) -> None:
        self._require_gh()
        self._with_gh_shim()
        token = "gho_pdca_fixture_hosts_yml_T931"
        config = self.tmp / "operator-gh-config"
        config.mkdir()
        (config / "config.yml").write_text('version: "1"\n', encoding="utf-8")
        (config / "hosts.yml").write_text(
            "github.com:\n    users:\n        operator:\n"
            f"            oauth_token: {token}\n    git_protocol: https\n"
            f"    oauth_token: {token}\n    user: operator\n", encoding="utf-8")
        dead_bus = f"unix:path={self.tmp / 'no-bus-here'}"
        outside = self._gh_outside(config, dead_bus)
        self.assertEqual(outside.stdout.strip(), token,
                         "fixture check: gh does not log in from the fixture hosts.yml")
        no_env_token = dict.fromkeys(k for k in _FORGE_ENV if k.startswith(("GH_", "GITHUB_")))
        for family in ("claude", "codex"):
            with self.subTest(family=family):
                if family == "codex":
                    # codex's gh goes through the guard's shim, which blocks it unread
                    # without the guard's parser: this subtest would pass with gh never run.
                    require_bashwalker(self)
                rec, parent, _ = self._real_publish(
                    family, environ={**no_env_token, "GH_CONFIG_DIR": str(config),
                                     "DBUS_SESSION_BUS_ADDRESS": dead_bus, "PROBE_GH": "1"})
                self.assertFalse(token in rec.get("gh-token", ""),
                                 "gh in the leaf read the login from hosts.yml")
                self._assert_gh_not_logged_in(rec)
                self._assert_holds_no_forge_key(rec, parent)

    def test_publisher_gh_finds_no_login_in_the_os_keyring_either(self) -> None:
        self._require_gh()
        self._with_gh_shim()
        token = "gho_pdca_fixture_keyring_login_T931"
        bus = _FakeSessionBus(self.tmp / "session-bus", token)
        self.addCleanup(bus.close)
        operator_config = self.tmp / "operator-gh-config"
        operator_config.mkdir()
        (operator_config / "config.yml").write_text('version: "1"\n', encoding="utf-8")
        (operator_config / "hosts.yml").write_text(
            "github.com:\n    git_protocol: https\n    users:\n        operator:\n"
            "    user: operator\n", encoding="utf-8")
        outside = self._gh_outside(operator_config, bus.address)
        self.assertEqual(outside.stdout.strip(), token,
                         "fixture check: gh does not log in from the fake keyring")
        no_env_token = dict.fromkeys(k for k in _FORGE_ENV if k.startswith(("GH_", "GITHUB_")))
        for family in ("claude", "codex"):
            with self.subTest(family=family):
                if family == "codex":
                    # As above: blocked by the shim, gh would never reach the bus.
                    require_bashwalker(self)
                before = bus.connections
                rec, parent, _ = self._real_publish(
                    family, environ={**no_env_token, "GH_CONFIG_DIR": str(operator_config),
                                     "DBUS_SESSION_BUS_ADDRESS": bus.address,
                                     "PROBE_GH": "1"})
                self.assertFalse(token in rec.get("gh-token", ""),
                                 "gh in the leaf read the login from the OS keyring")
                self._assert_gh_not_logged_in(rec)
                self.assertEqual(bus.connections, before,
                                 f"the leaf reached the session bus: {bus.calls}")
                self._assert_holds_no_forge_key(rec, parent)

    # -- (e) no transport: not to the checkout's origin, a path, or the network ---------
    def test_publisher_cannot_push_to_the_checkouts_origin_or_a_local_path(self) -> None:
        # No inherited GIT_DIR here: with one, an unfixed leaf's git would fail for that
        # reason alone, and this cell must go red for the push itself.
        before = self._refs(self.bare)
        # The fixture holds the fault: outside the leaf, both pushes land.
        self._git(self.target, "push", "-q", "origin", "HEAD:refs/heads/control")
        self._git(self.target, "push", "-q", str(self.bare), "HEAD:refs/heads/control-path")
        self.assertIn("refs/heads/control ", self._refs(self.bare))
        self.assertIn("refs/heads/control-path ", self._refs(self.bare))
        self._git(self.bare, "update-ref", "-d", "refs/heads/control")
        self._git(self.bare, "update-ref", "-d", "refs/heads/control-path")
        self.assertEqual(self._refs(self.bare), before)
        for family in ("claude", "codex"):
            with self.subTest(family=family):
                if family == "codex":
                    self._with_gh_shim()
                rec, _, _ = self._real_publish(
                    family, environ={"GIT_DIR": None, "PROBE_CHECKOUT": str(self.target),
                                     "PROBE_BARE": str(self.bare)})
                for leg in ("origin-push", "path-push"):
                    self.assertNotEqual(rec[f"{leg}-rc"], "0", f"{leg}: the leaf pushed")
                    self.assertIn("transport 'file' not allowed", rec[f"{leg}-out"], leg)
                self.assertEqual(self._refs(self.bare), before,
                                 "the leaf created a ref in the bare repo")

    def test_publisher_git_cannot_log_in_from_a_netrc_under_the_home_it_keeps(self) -> None:
        seen: list[str] = []

        class Recorder(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen.append(self.headers.get("Authorization", ""))
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="x"')
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/o/r.git"
        (self.home / ".netrc").write_text(
            "machine 127.0.0.1 login operator password forge-sekret-netrc\n", encoding="utf-8")
        (self.home / ".netrc").chmod(0o600)
        # The fixture holds the fault: this git, with no config at all, logs in from it.
        sp.run(["git", "ls-remote", url], capture_output=True, timeout=60,
               env={**os.environ, "HOME": str(self.home), "NO_PROXY": "127.0.0.1",
                    "no_proxy": "127.0.0.1", "GIT_TERMINAL_PROMPT": "0",
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull})
        self.assertTrue(any(h.startswith("Basic ") for h in seen),
                        "fixture check: this git sent no login from .netrc")
        seen.clear()
        rec, _, _ = self._real_publish(environ={"GIT_DIR": None, "PROBE_URL": url})
        self.assertEqual(seen, [], "the server received a request from the leaf's git")
        self.assertNotEqual(rec["url-rc"], "0")
        self.assertIn("transport 'http' not allowed", rec["url-out"])

    # -- (f) an old git: the leaf is not started ---------------------------------------
    def _fake_git(self, said: str | None, rc: int = 0, *, into: Path | None = None,
                  only_if: str | None = None, otherwise: str | None = None,
                  record: Path | None = None, name: str = "git") -> Path:
        """A bin dir (``into``, or a new one) whose `git --version` prints ``said`` and
        exits ``rc`` (``said`` None: prints nothing, exits 1); every other git call reaches
        the real git. With ``only_if``, a shell test, it answers ``said`` only when that
        test holds and ``otherwise`` (exit 0) when it does not, as a wrapper or a version
        manager's shim (asdf, mise) picks the git by its directory or its environment.
        With ``record``, each `--version` call first appends the environment it was asked
        with to that file, as one JSON object per line. ``name`` is the file's name in the
        bin dir (``git.exe``, as Windows has it)."""
        real_git = shutil.which("git")
        bin_dir = into or self.tmp / f"git-says-{next(self._n)}"
        bin_dir.mkdir(parents=True, exist_ok=True)

        def answer(text: str | None, code: int) -> str:
            return f'printf "%s\\n" "{text}"; exit {code}' if text is not None else "exit 1"

        version = answer(said, rc)
        if only_if is not None:
            version = f"if {only_if}; then {version}; else {answer(otherwise, 0)}; fi"
        asked = ""
        if record is not None:
            asked = (f"  '{sys.executable}' -c 'import json, os, sys\n"
                     'with open(sys.argv[1], "a", encoding="utf-8") as f:\n'
                     f"    f.write(json.dumps(dict(os.environ)) + chr(10))' '{record}'\n")
        (bin_dir / name).write_text(
            "#!/bin/sh\n"
            'if [ "$1" = --version ]; then\n'
            f"{asked}  {version}\n"
            "fi\n"
            f'exec "{real_git}" "$@"\n', encoding="utf-8")
        (bin_dir / name).chmod(0o755)
        return bin_dir

    def _at_the_instance_root(self) -> str:
        """The shell test for "run from the instance root", where the leaf starts."""
        return f'[ "$(pwd -P)" = "{self.root.resolve()}" ]'

    @contextlib.contextmanager
    def _driver_elsewhere(self):
        """Run the driver from an empty directory that is not the leaf's: a relative PATH
        entry read against the driver's cwd then finds nothing there."""
        cwd = self.tmp / f"driver-cwd-{next(self._n)}"
        cwd.mkdir()
        with contextlib.chdir(cwd):
            yield

    def _assert_not_started(self, rec: dict, out: str, git: Path) -> None:
        # Not assertIsNone: its failure message would print the whole env.
        self.assertTrue(rec["env"] is None,
                        "the leaf was started on a git that reads ~/.gitconfig")
        lines = [ln for ln in out.splitlines() if "not started" in ln]
        self.assertEqual(len(lines), 1, out)
        self.assertIn(str(git), lines[0], "the note does not name the git the leaf would run")
        self.assertIn("2.32", lines[0])
        self.assertIn("commit-msg.txt", lines[0])
        self.assertIn("pr-description.md", lines[0])

    def test_publisher_is_not_started_on_a_git_older_than_2_32(self) -> None:
        for said, rc, starts in (("git version 2.31.8", 0, False),
                                 ("git version 1.9.5", 0, False),
                                 ("git version unknown", 0, False), ("", 0, False),
                                 (None, 1, False),
                                 # a supported version on stdout, but the command failed
                                 ("git version 2.53.0", 1, False),
                                 # a supported-looking start, but not a line git prints
                                 ("git version 2.53garbage", 0, False),
                                 ("git version 2.53.0garbage", 0, False),
                                 ("git version 2.53", 0, False),
                                 ("git version 2.53.0 and then some", 0, False),
                                 ("git version 2.53.0\ngit version 2.31.8", 0, False),
                                 ("git version \u0662.\u0665\u0663.\u0660", 0, False),
                                 # what real gits print
                                 ("git version 2.32.0", 0, True),
                                 ("git version 2.39.5 (Apple Git-154)", 0, True),
                                 ("git version 2.47.1.windows.1", 0, True),
                                 ("git version 2.53.0.rc1.12.gabcdef0", 0, True)):
            for family in ("claude", "codex"):
                with self.subTest(said=said, rc=rc, family=family):
                    if family == "codex":
                        self._with_gh_shim()
                    bin_dir = self._fake_git(said, rc)
                    path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
                    rec, _, out = self._real_publish(family, environ={"PATH": path})
                    if starts:
                        self.assertTrue(rec["env"], "the leaf was not started on a new git")
                        continue
                    self._assert_not_started(rec, out, bin_dir / "git")

    def test_publisher_is_not_started_on_a_version_number_too_long_to_read(self) -> None:
        """A version number longer than any git prints is a version that can't be read: the
        leaf is not started, and the driver says how to publish by hand. 4,301 digits is
        one more than Python's int() converts by default. int() always converts ten
        digits, and no git prints that many either, so the refusal does not depend on
        Python's limit."""
        digits = "9" * 4301
        for number, said in (("major", f"git version {digits}.53.0"),
                             ("minor", f"git version 2.{digits}.0"),
                             ("patch", f"git version 2.53.{digits}"),
                             ("ten-digit major", "git version 1000000000.0.0")):
            for family in ("claude", "codex"):
                with self.subTest(number=number, family=family):
                    if family == "codex":
                        self._with_gh_shim()
                    bin_dir = self._fake_git(said)
                    path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
                    rec, _, out = self._real_publish(family, environ={"PATH": path})
                    self._assert_not_started(rec, out, bin_dir / "git")

    def test_publisher_git_check_asks_the_git_the_leaf_would_run(self) -> None:
        """The leaf starts in the instance root, so a relative or empty PATH entry finds
        its git there, and a shim that picks git by directory answers for that directory.
        The check must ask that git, there, whatever directory the driver runs from."""
        real_path = os.environ.get("PATH", "")
        shim = self.tmp / "version-manager-shims"
        layouts = {
            "relative entry only": ("rel-bin", self.root / "rel-bin", False),
            "relative entry first": (f"rel-bin{os.pathsep}{real_path}", self.root / "rel-bin",
                                     False),
            "empty entry first": (f"{os.pathsep}{real_path}", self.root, False),
            "shim that answers by directory": (f"{shim}{os.pathsep}{real_path}", shim, True),
        }
        old, new = "git version 2.31.8", "git version 2.53.0"
        for layout, (path, where, by_dir) in layouts.items():
            for said, starts in ((old, False), (new, True)):
                for family in ("claude", "codex"):
                    with self.subTest(layout=layout, said=said, family=family):
                        if family == "codex":
                            self._with_gh_shim()
                        # By directory, the driver's own cwd hears the other answer.
                        self._fake_git(said, into=where,
                                       only_if=self._at_the_instance_root() if by_dir
                                       else None,
                                       otherwise=new if said == old else old)
                        with self._driver_elsewhere():
                            rec, _, out = self._real_publish(family, environ={"PATH": path})
                        if starts:
                            self.assertTrue(rec["env"],
                                            "the leaf was not started on a new git")
                            continue
                        self._assert_not_started(rec, out, where / "git")

    def test_publisher_git_check_looks_git_up_as_windows_shells_do(self) -> None:
        """On Windows a bare `git` is not a file named `git`. cmd and PowerShell run the
        first `git` plus an extension from PATHEXT (`git.exe`, `git.cmd`), and Git Bash,
        Claude Code's shell there, the first `git` or `git.exe`. Given the PATHEXT every
        Windows environment carries, the check must ask the git each of those finds. With
        no PATHEXT (a POSIX host) no shell runs a `git.exe` for `git`, so the leaf starts."""
        windows = ".COM;.EXE;.BAT;.CMD"            # Windows' own, as PATHEXT spells it
        old, new = "git version 2.31.8", "git version 2.53.0"
        # (PATHEXT, the fake gits first on PATH in order, the index of the one refused).
        # The real, new git always comes after the fakes.
        cases = {
            "an old git.exe before a new git": (windows, [("git.exe", old)], 0),
            "an old git.cmd before a new git": (windows, [("git.cmd", old)], 0),
            # cmd and PowerShell find the new git.cmd; Git Bash skips it for the git.exe
            "a new git.cmd before an old git.exe": (windows,
                                                    [("git.cmd", new), ("git.exe", old)], 1),
            "a new git.exe before a new git": (windows, [("git.exe", new)], None),
            "no PATHEXT: an old git.exe before a new git": (None, [("git.exe", old)], None),
        }
        for case, (pathext, fakes, refused) in cases.items():
            for family in ("claude", "codex"):
                with self.subTest(case=case, family=family):
                    if family == "codex":
                        self._with_gh_shim()
                    dirs = [self._fake_git(said, name=name) for name, said in fakes]
                    path = os.pathsep.join([*map(str, dirs), os.environ.get("PATH", "")])
                    rec, _, out = self._real_publish(
                        family, environ={"PATH": path, "PATHEXT": pathext})
                    if refused is None:
                        self.assertTrue(rec["env"], "the leaf was not started on a new git")
                        continue
                    self._assert_not_started(rec, out, dirs[refused] / fakes[refused][0])

    def test_publisher_git_check_asks_with_the_environment_the_leaf_gets(self) -> None:
        """The check asks the leaf's git with the leaf's whole environment: the drop, the
        scrub's keys, the handoff keys and the gh shim's PATH. A wrapper that picks the
        git by its environment then answers the check as it answers the leaf. All but
        PDCA_TARGET, which names the leaf's copy (#932): the copy is built only once the
        check has passed, as an old git would build it with the operator's config."""
        # What sh itself sets in each of the two processes; nothing the driver hands over.
        shell_set = {"PWD", "OLDPWD", "SHLVL", "_"}
        for family, interactive in (("claude", True), ("codex", True), ("generic", False)):
            with self.subTest(family=family, interactive=interactive):
                if family == "codex":
                    self._with_gh_shim()
                asked = self.tmp / f"asked-{next(self._n)}.jsonl"
                bin_dir = self._fake_git("git version 2.53.0", record=asked)
                rec, _, _ = self._real_publish(
                    family, interactive=interactive,
                    environ={"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"})
                self.assertTrue(rec["env"], "the leaf was not started on a new git")
                calls = (asked.read_text(encoding="utf-8").splitlines()
                         if asked.is_file() else [])
                self.assertEqual(len(calls), 1, "the driver did not ask the leaf's git its "
                                                "version once before the spawn")
                # Key names only: the values are the real environment of the suite's runner.
                probe, leaf = json.loads(calls[0]), rec["env"]
                self.assertTrue(_is_a_copy_of(leaf.get("PDCA_TARGET", ""), self.target),
                                "the leaf was handed no copy")
                self.assertEqual(sorted(leaf.keys() - probe.keys() - shell_set),
                                 ["PDCA_TARGET"],
                                 "keys the leaf holds that git --version was not asked with")
                self.assertEqual(sorted(probe.keys() - leaf.keys() - shell_set), [],
                                 "keys git --version was asked with that the leaf lacks")
                self.assertEqual(sorted(k for k in (probe.keys() & leaf.keys()) - shell_set
                                        if probe[k] != leaf[k]), [],
                                 "keys git --version was asked with under another value")
        # Each of these is in the leaf's environment and not the driver's: one the scrub
        # sets, and the handoff role. Asked without them, the wrapper answers otherwise.
        only_the_leaf_has = {
            "GIT_CONFIG_GLOBAL": '[ -n "${GIT_CONFIG_GLOBAL+set}" ]',
            handoff.ENV_ROLE: f'[ "${{{handoff.ENV_ROLE}:-}}" = publisher ]',
        }
        old, new = "git version 2.31.8", "git version 2.53.0"
        for key, holds in only_the_leaf_has.items():
            for said, otherwise, starts in ((old, new, False), (new, old, True)):
                for family in ("claude", "codex"):
                    with self.subTest(key=key, said=said, family=family):
                        if family == "codex":
                            self._with_gh_shim()
                        bin_dir = self._fake_git(said, only_if=holds, otherwise=otherwise)
                        path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
                        rec, _, out = self._real_publish(family, environ={"PATH": path})
                        if starts:
                            self.assertTrue(rec["env"],
                                            "the leaf was not started on a new git")
                            continue
                        self._assert_not_started(rec, out, bin_dir / "git")

    def test_publisher_git_check_asks_with_the_sandbox_bin_path_the_leaf_gets(self) -> None:
        """#1066: a claude leaf is spawned with a trusted sandbox-bin directory first on its
        PATH (#950), so the git the check asks, and the copy's git, are looked up on that
        same PATH. On any host: the layout is faked here and only its uid-0 owner is
        faked, so the real trust check (``leaves.sandbox_bin_dir``) passes and decides. A
        codex leaf never gets that entry, so neither does its check."""
        sys_bin, sandbox = _make_sandbox_layout(self.tmp / "sandbox-layout")
        for name, value in (("SANDBOX_BIN_DIR", sandbox), ("SYSTEM_BWRAP", sys_bin / "bwrap")):
            p = mock.patch.object(leaves, name, value)
            p.start()
            self.addCleanup(p.stop)
        _FakeSandboxOwner(sandbox).patch(self)
        for family, prepended in (("claude", True), ("codex", False)):
            with self.subTest(family=family):
                if family == "codex":
                    self._with_gh_shim()
                asked = self.tmp / f"asked-{next(self._n)}.jsonl"
                bin_dir = self._fake_git("git version 2.53.0", record=asked)
                rec, _, _ = self._real_publish(
                    family,
                    environ={"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"})
                self.assertTrue(rec["env"], "the leaf was not started on a new git")
                calls = (asked.read_text(encoding="utf-8").splitlines()
                         if asked.is_file() else [])
                self.assertEqual(len(calls), 1, "the driver did not ask the leaf's git its "
                                                "version once before the spawn")
                # PATH entries only: never the whole environment of the suite's runner.
                probe = json.loads(calls[0]).get("PATH", "").split(os.pathsep)
                leaf = rec["env"].get("PATH", "").split(os.pathsep)
                self.assertEqual(probe, leaf,
                                 "git --version was asked on another PATH than the leaf's")
                for name, path in (("the check", probe), ("the leaf", leaf)):
                    self.assertEqual(str(sandbox) in path, prepended,
                                     f"sandbox-bin on {name}'s PATH: {str(sandbox) in path}")

    def test_publish_stops_with_the_texts_missing_on_an_old_git(self) -> None:
        cfg = self._cfg()
        d = self._frozen(cfg, "60")
        cfg.publisher, dump = self._leaf("claude")
        bin_dir = self._fake_git("git version 2.25.1")
        before = self._refs(self.bare)
        parent = self._parent({"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                               "GIT_DIR": None})
        with self._as_parent(parent) as out, _fds_to(self.tmp / "driver-output"):
            rc = publish.publish(cfg, "60", by="T", today="2026-11-24")
        self.assertTrue(self._read(dump)["env"] is None, "the leaf was started")
        self.assertEqual(rc, 1, out.getvalue())
        self.assertFalse((d / "commit-msg.txt").exists())
        self.assertEqual(self._refs(self.bare), before, "publish pushed without its texts")

    def test_publisher_starts_with_no_git_on_path(self) -> None:
        empty = self.tmp / "no-git-here"
        empty.mkdir()
        rec, parent, _ = self._real_publish(environ={"PATH": str(empty)})
        self.assertTrue(rec["env"], "the leaf was not started with no git on PATH")
        self._assert_holds_no_forge_key(rec, parent)

    # -- (g) the driver still publishes -------------------------------------------------
    def test_the_driver_still_pushes_and_opens_the_pr_after_a_scrubbed_leaf(self) -> None:
        """The leaf's process has no gh auth, and the draft PR is still opened — by the
        driver, with the driver's credential. The host (`gh`) is a recording stand-in on
        PATH; the push goes to the real local bare origin; everything between is
        production."""
        cfg = self._cfg()
        d = self._frozen(cfg, "99")
        bin_dir = self.tmp / "host-bin"
        bin_dir.mkdir()
        calls = self.tmp / "gh-calls"
        (bin_dir / "gh").write_text(
            "#!/bin/sh\n"
            f'printf \'%s|%s|%s\\n\' "${{{handoff.ENV_ROLE}:-driver}}" "${{GH_TOKEN:-}}" '
            f'"$*" >> "{calls}"\n'
            'if [ "$1 $2" = "pr create" ]; then\n'
            '  echo https://example.invalid/org/repo/pull/7; exit 0\nfi\n'
            "exit 1\n", encoding="utf-8")
        (bin_dir / "gh").chmod(0o755)
        texts = (f'printf \'Fix the thing\\n\\nBody.\\n\' > "{d}/commit-msg.txt"\n'
                 f'printf \'## Summary\\n**User impact:** x.\\n\' > "{d}/pr-description.md"\n')
        cfg.publisher, dump = self._leaf("claude", extra_script=texts)
        parent = self._parent({"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                               "GIT_DIR": None, "PROBE_GH": "1",
                               "PDCA_TARGET": None, "PDCA_WORKTREE": None})
        with self._as_parent(parent) as out:
            before = dict(os.environ)
            with _fds_to(self.tmp / "driver-output"):
                rc = publish.publish(cfg, "99", by="T", today="2026-11-24")
            changed = sorted(k for k in before.keys() | os.environ.keys()
                             if before.get(k) != os.environ.get(k))
        self.assertEqual(rc, 0, out.getvalue())
        rec = self._read(dump)
        self._assert_holds_no_forge_key(rec, parent)
        # The leaf was grounded on its no-remote copy (#932), gone before the driver
        # commits and pushes from the real checkout.
        copy = rec["env"].get("PDCA_TARGET", "")
        self.assertTrue(_is_a_copy_of(copy, self.target), "the leaf was handed no copy")
        self.assertFalse(Path(copy).parent.exists(), "the copy outlived the leaf")
        lines = calls.read_text(encoding="utf-8").splitlines()
        leaf_calls = [ln for ln in lines if ln.startswith("publisher|")]
        self.assertTrue(leaf_calls, "fixture check: the leaf never ran gh")
        for line in leaf_calls:
            self.assertTrue(line.startswith("publisher||"), "the leaf's gh held a token")
        creates = [ln for ln in lines if "|pr create --draft" in ln]
        self.assertEqual(len(creates), 1, lines)
        self.assertTrue(creates[0].startswith("driver|forge-sekret-gh|"),
                        "the draft PR was not opened by the driver with its own token")
        self.assertEqual(changed, [], "the publisher spawn changed the driver's environment")
        pushed = self._git(self.bare, "log", "-1", "--format=%s", "refs/heads/fix/99-slug-99")
        self.assertEqual(pushed, "Fix the thing", "the commit is not built from the texts")
        record = json.loads((d / "publish.json").read_text(encoding="utf-8"))
        self.assertEqual(record["pr_url"], "https://example.invalid/org/repo/pull/7")

    # -- (h) the other five leaves are unchanged ----------------------------------------
    def test_the_other_five_leaves_still_inherit_the_parents_environment(self) -> None:
        cfg = self._cfg()
        cfg.act_cadence = 1
        self._frozen(cfg, "15")                  # Act reviews frozen bundles
        unplanned = cfg.bundle("10")
        unplanned.mkdir(parents=True)
        cfg.bundle("11").mkdir(parents=True)
        parent = self._parent()
        dumps: dict[str, Path] = {}
        with self._as_parent(parent):
            held = dict(os.environ)             # exactly what each spawn's parent holds
            cfg.planner, dumps["do_plan"] = self._leaf()
            leaves.do_plan(unplanned, cfg)
            cfg.planner, dumps["do_plan_batch"] = self._leaf()
            leaves.do_plan_batch(cfg, ids=["11"])
            cfg.signoff, dumps["run_signoff"] = self._leaf()
            leaves.run_signoff(self._bundle(cfg, "12"), cfg)
            cfg.signoff, dumps["run_signoff_batch"] = self._leaf()
            leaves.run_signoff_batch(cfg, [self._bundle(cfg, "13"), self._bundle(cfg, "14")])
            cfg.act, dumps["run_act"] = self._leaf()
            leaves.run_act(cfg, "2026-11-24")
        for leaf, dump in dumps.items():
            with self.subTest(leaf=leaf):
                env = self._read(dump)["env"]
                self.assertTrue(env, f"{leaf}: the leaf recorded no environment")
                for key in ("GH_TOKEN", "SSH_AUTH_SOCK", "PDCA_TARGET"):
                    self.assertEqual(env.get(key), parent[key], f"{leaf}: {key} changed")
                for key in _SCRUB:
                    self.assertEqual(env.get(key), held.get(key),
                                     f"{leaf}: {key} is not the parent's value")

    # -- (i) handoff cannot register its state file: the drop still holds ----------------
    def test_publisher_is_scrubbed_when_handoff_registration_fails(self) -> None:
        """handoff.session yields {} when it cannot write its state file into cfg.root
        (handoff.py, the OSError branch). A claude publisher has no gh-shim env either, so
        the spawn's overlay is otherwise empty — and the drop must still take effect."""
        cfg = self._cfg()
        d = self._frozen(cfg, "70")
        cfg.publisher, dump = self._leaf("claude")
        parent = self._parent()
        self.root.chmod(0o555)                   # the state file cannot be created here
        try:
            with self._as_parent(parent) as out:
                leaves.run_publish(d, cfg)
        finally:
            self.root.chmod(0o755)
        self.assertIn("could not register the publisher session state", out.getvalue(),
                      "fixture check: handoff registered its state file after all")
        rec = self._read(dump)
        env = self._assert_holds_no_forge_key(rec, parent)
        self.assertFalse(handoff.ENV_ROLE in env)
        self._assert_scrub_in_force(rec)


# =====================================================================================
# What the publisher leaf is handed as its target (issue #932).
#
# Not the target checkout, whose `origin` the driver pushes to: a disposable local clone of
# it with no remote, at the commit publish builds the fix on as the checkout last fetched
# it, with patch.diff applied uncommitted. Or nothing, never the real checkout. Every cell
# is a REAL spawn through the real `run_publish` and `leaves._invoke` (this class never
# replaces it): the publisher's argv is a shell script that runs `git -C "$PDCA_TARGET"
# remote`, `log --oneline -3`, `diff --stat` and a few more, and records the results. The
# cells assert on that record, on the filesystem and on exit codes, and each first proves
# its fixture can produce the outcome it forbids.
# =====================================================================================
_COPY_SCRIPT = r"""#!/bin/sh
d='@DUMP@'
'@PY@' -c 'import json, sys
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump(sys.argv[2:], f)' "$d/argv.json" "$@"
if [ -n "${PDCA_TARGET+set}" ]; then printf '%s\n' "$PDCA_TARGET" > "$d/target"; fi
t=${PDCA_TARGET:-}
if [ -n "$t" ]; then
  git -C "$t" remote > "$d/remote" 2>&1; echo $? > "$d/remote-rc"
  git -C "$t" log --oneline -3 > "$d/log" 2>&1; echo $? > "$d/log-rc"
  git -C "$t" diff --stat > "$d/diff-stat" 2>&1; echo $? > "$d/diff-stat-rc"
  git -C "$t" diff > "$d/diff" 2>&1; echo $? > "$d/diff-rc"
  git -C "$t" diff HEAD > "$d/diff-head" 2>&1; echo $? > "$d/diff-head-rc"
  git -C "$t" rev-parse HEAD > "$d/head" 2>&1
  git -C "$t" symbolic-ref -q HEAD > /dev/null 2>&1; echo $? > "$d/symbolic-rc"
  git -C "$t" status --porcelain --no-renames > "$d/status" 2>&1; echo $? > "$d/status-rc"
  git -C "$t" diff --cached --name-only > "$d/staged" 2>&1
  git -C "$t" config --local user.name > "$d/user-name" 2>&1
  git -C "$t" config --local user.email > "$d/user-email" 2>&1
  git -C "$t" config --local commit.gpgsign > "$d/gpgsign" 2>&1
  ls -Ap "$(dirname "$t")" > "$d/holder" 2>&1
  if [ -n "${PROBE_BLOB:-}" ]; then
    git -C "$t" cat-file -e "$PROBE_BLOB" > /dev/null 2>&1; echo $? > "$d/blob-rc"
  fi
fi
"""

# A driver in a process of its own, so a test can kill it outright: the real `run_publish`
# on the bundle in argv[2], with the test's pickled Config from the file in argv[1]. As in
# this process (`_sandbox_starts`), Claude Code's sandbox can start there.
_DRIVER = (
    "import pickle, sys\n"
    "from pathlib import Path\n"
    "from pdca_harness import leaves\n"
    "leaves._sandbox_host_problem = lambda platform=None: ''\n"
    "with open(sys.argv[1], 'rb') as f:\n"
    "    cfg = pickle.load(f)\n"
    "leaves.run_publish(Path(sys.argv[2]), cfg)\n")
# The same driver, except that its unlink of a file named `held-open` is refused, as Windows
# refuses to delete a file another process holds open: an entry in the copy that will not
# go, which a POSIX host cannot otherwise produce among its own files. Nothing else in the
# driver changes; shutil is imported first, so its rmtree keeps its usual fd-based walk.
_HELD_OPEN = "held-open"
_DRIVER_HELD_OPEN = (
    "import os, shutil\n"
    "_unlink = os.unlink\n"
    "def unlink(path, *args, **kwargs):\n"
    f"    if os.path.basename(os.fsdecode(path)) == {_HELD_OPEN!r}:\n"
    "        raise PermissionError(13, 'The process cannot access the file because it is '\n"
    "                              'being used by another process', os.fsdecode(path))\n"
    "    return _unlink(path, *args, **kwargs)\n"
    "os.unlink = unlink\n") + _DRIVER
# For a `git` wrapper: the subcommand it was run with, as `$sub`, past a leading `-C <dir>`
# (the driver runs each step of the copy's build as `git -C <where> …`). And the same for a
# call such a wrapper logged as `"$*"`.
_SUBCOMMAND_SH = 'if [ "$1" = -C ]; then sub=$3; else sub=$1; fi\n'


def _subcommand(call: str) -> str:
    words = call.split()
    return words[2] if words[:1] == ["-C"] and len(words) > 2 else "".join(words[:1])


class PublisherLeafCopy(unittest.TestCase):
    """Real spawns: ``leaves._invoke`` is NEVER replaced in this class."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "instance"
        (self.root / "results").mkdir(parents=True)
        # The target, a sibling of the instance root as `<root>/../<repo>` resolves it.
        self.target = _seed_checkout(self.tmp / "repo")
        self.base = _git(self.target, "rev-parse", "HEAD")
        self._n = itertools.count()
        _sandbox_starts(self)

    def tearDown(self) -> None:
        # What a cell (or a copy its driver could not remove) left read-only goes too.
        sp.run(["chmod", "-R", "u+rwX", str(self.tmp)], capture_output=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- fixtures ---------------------------------------------------------------
    def _cfg(self) -> Config:
        cfg = Config(
            root=self.root,
            bundle_root=self.root / "results",
            process_dir=self.root / "process",
            templates_dir=self.root / "templates",
            default_branch="main",
            tracker_system="github",
            tracker_url="",
            issue_id_example="1",
            builder=LeafConfig(mode="stub"),
            reviewer=LeafConfig(mode="stub"),
            base_remote="origin",
        )
        cfg.repo_checkouts = {}
        return cfg

    def _bundle(self, cfg: Config, iid: str, target: str = "org/repo @ main",
                *brief_lines: str, patch: str | None = _PATCH) -> Path:
        """A built bundle whose brief names ``target`` (plus ``brief_lines``), carrying
        ``patch`` as its ``patch.diff`` (None: no patch.diff at all)."""
        d = cfg.bundle(iid)
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            f"- **Slug:** slug-{iid}\n- **Repo + branch target:** {target}\n"
            + "".join(line + "\n" for line in brief_lines), encoding="utf-8")
        if patch is not None:
            (d / "patch.diff").write_text(patch, encoding="utf-8")
        return d

    @staticmethod
    def _branch_off(repo: Path, branch: str, message: str) -> str:
        """A new branch in ``repo`` with two more commits, on which `_PATCH` still applies
        (x.txt back at "base"); returns its tip. The checkout is left on ``main``."""
        _git(repo, "checkout", "-q", "-b", branch)
        _commit(repo, "detour\n", f"{message} (detour)")
        head = _commit(repo, "base\n", message)
        _git(repo, "checkout", "-q", "main")
        return head

    def _copies_beside(self, primary: Path | None = None) -> list[str]:
        """Every ``<primary>.pdca-publish-*`` entry beside ``primary``."""
        prefix = (primary or self.target).name + _COPY_INFIX
        return sorted(p.name for p in (primary or self.target).parent.iterdir()
                      if p.name.startswith(prefix))

    def _with_gh_shim(self) -> None:
        hooks = self.root / ".claude" / "hooks"       # a codex publisher gets the gh shim
        hooks.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_GUARD_HOOK, hooks / "builder_guard.py")

    def _leaf(self, family: str = "claude", extra_script: str = "") -> tuple[LeafConfig, Path]:
        n = next(self._n)
        dump = self.tmp / f"dump-{n}"
        dump.mkdir()
        script = _claude_script(self.tmp / f"leaf-{n}",
                                _COPY_SCRIPT.replace("@DUMP@", str(dump))
                                .replace("@PY@", sys.executable) + extra_script)
        if family == "codex":
            self._with_gh_shim()
        return LeafConfig(mode="command", family=family, argv=[str(script)],
                          interactive=True), dump

    @contextlib.contextmanager
    def _as_parent(self, environ: dict[str, str | None] | None = None):
        """The driver's environment for a spawn: an inherited PDCA_TARGET / PDCA_WORKTREE
        naming the REAL checkout, which must never survive to the leaf, and no handoff
        keys (the driver is not itself inside a leaf session, even when the suite's
        runner is). ``environ`` overrides it; a value of None unsets that key."""
        parent = {"PDCA_TARGET": str(self.target), "PDCA_WORKTREE": str(self.target),
                  handoff.ENV_ROLE: None, handoff.ENV_STATE: None, **(environ or {})}
        with mock.patch.dict(os.environ, {k: v for k, v in parent.items() if v is not None}), \
                LeafWorkspaceAdmission._quiet() as out:
            for key in (k for k, v in parent.items() if v is None):
                os.environ.pop(key, None)       # restored by patch.dict on exit
            yield out

    @staticmethod
    def _read(dump: Path) -> dict:
        rec: dict = {p.name: p.read_text(encoding="utf-8").strip() for p in dump.iterdir()
                     if p.name != "argv.json"}
        argv = dump / "argv.json"
        rec["argv"] = json.loads(argv.read_text(encoding="utf-8")) if argv.is_file() else None
        return rec

    def _spawn(self, d: Path, cfg: Config, family: str = "claude", *,
               environ: dict[str, str | None] | None = None,
               extra_script: str = "") -> tuple[dict, str]:
        """Run the real ``run_publish`` on ``d`` with a recording leaf; returns (what the
        leaf recorded, what the driver printed)."""
        cfg.publisher, dump = self._leaf(family, extra_script)
        with self._as_parent(environ) as out:
            leaves.run_publish(d, cfg)
        return self._read(dump), out.getvalue()

    @staticmethod
    def _notes(out: str) -> list[str]:
        return [line for line in out.splitlines() if "no copy of" in line]

    def _sigint_is_ctrl_c(self) -> None:
        """For this test, SIGINT to this process raises KeyboardInterrupt, as Ctrl-C does
        in a terminal, whatever handler the runner installed (or ignored it with)."""
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)

    # -- assertions ---------------------------------------------------------------
    def _assert_copy(self, rec: dict, sha: str, primary: Path | None = None, *,
                     log: list[str] | None = None, status: str = "M x.txt") -> None:
        """What the leaf recorded is a no-remote copy of ``primary`` beside it, detached
        at ``sha`` with the patch uncommitted on top and nothing staged, and the copy is
        gone now. ``log``, when given, is the subjects `git log --oneline -3` must show, in
        order; ``status`` the lines `git status --porcelain` must show."""
        primary = primary or self.target
        target = rec.get("target", "")
        self.assertTrue(target, "the leaf was handed no $PDCA_TARGET")
        self.assertTrue(_is_a_copy_of(target, primary),
                        f"$PDCA_TARGET is {target}, not a copy in its own directory beside "
                        f"{primary}")
        holder = rec["holder"].splitlines()
        self.assertIn(f"{primary.name}/", holder, "the copy's directory holds no clone")
        self.assertEqual(len([e for e in holder if not e.endswith("/")]), 1,
                         f"the copy's directory holds no marker beside the clone: {holder}")
        self.assertEqual(rec["remote-rc"], "0", rec["remote"])
        self.assertEqual(rec["remote"], "", "`git remote` in the copy names a remote")
        self.assertEqual(rec["log-rc"], "0", rec["log"])
        oneline = [line.split(" ", 1) for line in rec["log"].splitlines()]
        self.assertTrue(sha.startswith(oneline[0][0]), rec["log"])
        if log is not None:
            self.assertEqual([subject for _abbrev, subject in oneline], log, rec["log"])
        self.assertEqual(rec["head"], sha)
        self.assertEqual(rec["symbolic-rc"], "1", "the copy's HEAD must be detached")
        for view, command in (("diff-stat", "diff --stat"), ("diff", "diff"),
                              ("diff-head", "diff HEAD"), ("status", "status")):
            self.assertEqual(rec[f"{view}-rc"], "0", f"`git {command}` failed: {rec[view]}")
        self.assertIn("x.txt", rec["diff-stat"], "`git diff --stat` does not show the patch")
        self.assertIn("x.txt", rec["diff-head"], "`git diff HEAD` does not show the patch")
        self.assertEqual({line.strip() for line in rec["status"].splitlines()},
                         {line.strip() for line in status.splitlines()},
                         "the patch must sit uncommitted")
        self.assertEqual(rec["staged"], "", "the patch must not be staged")
        self.assertFalse(Path(target).parent.exists(), "the copy's directory outlived the leaf")
        self.assertEqual(self._copies_beside(primary), [])

    def _assert_no_copy(self, rec: dict, out: str, *, ref: str | None) -> None:
        """No grant, no $PDCA_TARGET (an inherited one included), nothing left beside the
        checkout; with ``ref``, exactly one stderr note, naming it (else none)."""
        self.assertIsNotNone(rec["argv"], "fixture check: the leaf was not started")
        self.assertNotIn("--add-dir", rec["argv"], "the leaf was granted a directory")
        self.assertFalse("target" in rec, "the leaf holds a $PDCA_TARGET")
        self.assertEqual(self._copies_beside(), [], "a copy was left beside the checkout")
        notes = self._notes(out)
        if ref is None:
            self.assertEqual(notes, [], "a bundle with nothing to ground on is no failure")
        else:
            self.assertEqual(len(notes), 1, out)
            self.assertIn(ref, notes[0], "the note does not name the ref")

    def _assert_untouched(self, primary: Path, head: str) -> None:
        """The real checkout was only read: its remote, its HEAD and its tree as before."""
        self.assertEqual(_git(primary, "remote"), "origin")
        self.assertEqual(_git(primary, "rev-parse", "HEAD"), head)
        self.assertEqual(_git(primary, "status", "--porcelain"), "")

    @staticmethod
    def _objects(primary: Path) -> dict[str, tuple[int, bytes]]:
        """Each file in ``primary``'s object store, by its path there: its mode, its bytes."""
        store = primary / ".git" / "objects"
        return {p.relative_to(store).as_posix(): (p.lstat().st_mode, p.read_bytes())
                for p in sorted(store.rglob("*")) if p.is_file()}

    @staticmethod
    def _stat_paths(diff_stat: str) -> set[str]:
        """The paths `git diff --stat` lists: what is left of each line's ` | `."""
        return {line.split(" | ")[0].strip() for line in diff_stat.splitlines()
                if " | " in line}

    # -- (a) the copy -----------------------------------------------------------------
    def test_publisher_is_handed_a_no_remote_copy_never_the_checkout(self) -> None:
        # Fixture check: handing the leaf this checkout hands it a push-capable remote.
        self.assertEqual(_git(self.target, "remote", "get-url", "--push", "origin"),
                         _ORIGIN_URL)
        for family in ("claude", "codex", "generic"):
            with self.subTest(family=family):
                cfg = self._cfg()
                rec, out = self._spawn(self._bundle(cfg, f"1{next(self._n)}"), cfg, family)
                self._assert_copy(rec, self.base, log=["the base", "the base's history"])
                self.assertEqual(self._notes(out), [])
                argv = rec["argv"]
                self.assertNotIn(str(self.target), argv, "the real checkout was admitted")
                if family == "generic":       # no grounding flag: PDCA_TARGET alone
                    self.assertNotIn("--add-dir", argv)
                else:
                    self.assertEqual(argv.count("--add-dir"), 1, argv)
                    self.assertEqual(argv[argv.index("--add-dir") + 1], rec["target"])
                # Pinned as _reviewer_repo pins its copy: the leaf's global config is empty.
                self.assertEqual(rec["user-name"], "pdca-publisher")
                self.assertEqual(rec["user-email"], "pdca-publisher@localhost")
                self.assertEqual(rec["gpgsign"], "false")
                self._assert_untouched(self.target, self.base)

    def test_publisher_copy_diff_stat_shows_every_path_the_patch_adds(self) -> None:
        # `status --porcelain`: an intent-to-add path reads `A`, where untracked reads `??`.
        for n, (patch, paths, status) in enumerate((
                (_ADD_PATCH, ("x.txt", "tests/test_new.py"),
                 "M x.txt\nA tests/test_new.py"),
                (_RENAME_PATCH, ("x.txt", "y.txt"), "D x.txt\nA y.txt"))):
            with self.subTest(paths=paths):
                # Fixture check: applied to the work tree alone, the path the patch adds is
                # untracked, and `git diff --stat` leaves it out.
                plain = self.tmp / f"plain-apply-{n}"
                _git(self.tmp, "clone", "-q", str(self.target), str(plain))
                (self.tmp / f"plain-{n}.diff").write_text(patch, encoding="utf-8")
                _git(plain, "apply", str(self.tmp / f"plain-{n}.diff"))
                self.assertNotIn(paths[1], _git(plain, "diff", "--stat"))
                cfg = self._cfg()
                rec, _ = self._spawn(self._bundle(cfg, f"2{n}", patch=patch), cfg)
                self._assert_copy(rec, self.base, log=["the base", "the base's history"],
                                  status=status)
                for path in paths:
                    self.assertIn(path, rec["diff-stat"],
                                  f"the leaf's `git diff --stat` does not show {path}")

    def test_publisher_copy_diff_shows_a_submodule_the_patch_adds_or_bumps(self) -> None:
        """A submodule is a gitlink, a commit, which `git diff` reads off the work tree as
        the commit the repository at its path has checked out; the copy holds none of a
        submodule's objects. Plain `git diff` and `git diff --stat` must still show each
        submodule the patch adds or bumps, at the patch's commit as git wrote it, with
        nothing staged, and `git diff` and `git status` must still run. The bumped ones
        are a submodule `.gitmodules` names with `ignore = none`, which tells git to look
        inside it, and one that no `.gitmodules` names. One added submodule's path is
        one git would read as pathspec magic (`:sub`), and one is in a SHA-256 repository,
        whose commit ids are 64 digits long."""
        old, new = _git(self.target, "rev-parse", "HEAD~1"), self.base   # commit ids
        # The bumping case's base already has both submodules, at `old`.
        held = _seed_checkout(self.tmp / "with-subs")
        (held / ".gitmodules").write_text('[submodule "sub"]\n\tpath = sub\n\turl = ../sub\n'
                                          "\tignore = none\n", encoding="utf-8")
        _git(held, "add", ".gitmodules")
        for path in ("sub", "lone"):
            _git(held, "update-index", "--add", "--cacheinfo", f"160000,{old},{path}")
            (held / path).mkdir()                  # as a checkout leaves one not cloned
        _git(held, "commit", "-q", "-m", "the base, with submodules")
        held_base = _git(held, "rev-parse", "HEAD")
        _git(held, "update-ref", "refs/remotes/origin/main", held_base)
        wide = _seed_checkout(self.tmp / "sha256", object_format="sha256")
        wide_base = _git(wide, "rev-parse", "HEAD")
        for n, (case, primary, base, (gone, came), links, status) in enumerate((
                ("adds", self.target, self.base, (None, new), (":sub",),
                 "M x.txt\nA .gitmodules\nA :sub"),
                ("bumps", held, held_base, (old, new), ("sub", "lone"),
                 "M x.txt\nM sub\nM lone"),
                ("adds, SHA-256", wide, wide_base, (None, wide_base), ("sub",),
                 "M x.txt\nA .gitmodules\nA sub"))):
            with self.subTest(case=case):
                self.assertEqual(len(came), 64 if "SHA-256" in case else 40)
                # The patch as git writes it: in a clone of the base, each submodule staged
                # at `came` (with its .gitmodules entry when it is new), and x.txt edited.
                work = self.tmp / f"author-{n}"
                _git(self.tmp, "clone", "-q", str(primary), str(work))
                if gone is None:
                    (work / ".gitmodules").write_text(
                        f'[submodule "sub"]\n\tpath = {links[0]}\n\turl = ../sub\n',
                        encoding="utf-8")
                    _git(work, "add", ".gitmodules")
                for path in links:
                    _git(work, "update-index", "--add", "--cacheinfo",
                         f"160000,{came},{path}")
                (work / "x.txt").write_text("base\nfixed\n", encoding="utf-8")
                _git(work, "add", "x.txt")
                patch = _git(work, "diff", "--cached") + "\n"
                self.assertEqual(patch.count(f"+Subproject commit {came}"), len(links))
                # Fixture check: applied and reset to intent-to-add, the submodules drop out
                # of plain `git diff` (an added one shows deleted, a bumped one not at all).
                # Staged again at the patch's commit, as `git submodule add` leaves one,
                # they are still not in `git diff --stat`.
                plain = self.tmp / f"plain-{n}"
                _git(self.tmp, "clone", "-q", str(primary), str(plain))
                (self.tmp / f"submodule-{n}.diff").write_text(patch, encoding="utf-8")
                _git(plain, "apply", "--index", str(self.tmp / f"submodule-{n}.diff"))
                _git(plain, "reset", "-q", "--intent-to-add")
                self.assertNotIn(f"+Subproject commit {came}", _git(plain, "diff"))
                for path in links:
                    _git(plain, "update-index", "--add", "--cacheinfo",
                         f"160000,{came},{path}")
                self.assertEqual(self._stat_paths(_git(plain, "diff", "--stat")) & set(links),
                                 set())
                cfg = self._cfg()
                rec, out = self._spawn(
                    self._bundle(cfg, f"2{2 + n}", f"org/{primary.name} @ main", patch=patch),
                    cfg, extra_script=(
                        'git -C "$t" status --porcelain --ignore-submodules=none '
                        '> "$d/status-inside" 2>&1; echo $? > "$d/status-inside-rc"\n'))
                self.assertEqual(self._notes(out), [])
                self._assert_copy(rec, base, primary, status=status)
                if gone is not None:
                    # Fixture check, in the leaf's copy: git told to look inside a
                    # submodule there (as `ignore = none` alone tells it) fails outright.
                    self.assertNotEqual(rec["status-inside-rc"], "0", rec["status-inside"])
                self.assertEqual(self._stat_paths(rec["diff-stat"]) & set(links), set(links),
                                 "`git diff --stat` does not show the submodules")
                for view in ("diff", "diff-head"):
                    self.assertEqual(rec[view].count(f"+Subproject commit {came}"),
                                     len(links), f"`{view}` lost the patch's commit")
                    self.assertEqual(rec[view].count("-Subproject commit"),
                                     0 if gone is None else len(links), rec[view])
                    if gone is not None:
                        self.assertEqual(rec[view].count(f"-Subproject commit {gone}"),
                                         len(links), rec[view])
                self.assertNotIn("deleted file mode", rec["diff"],
                                 "`git diff` shows a submodule deleted")
                self._assert_untouched(primary, base)

    def test_ctrl_c_during_the_clone_leaves_no_copy_directory(self) -> None:
        """Ctrl-C while the driver clones: a real SIGINT to this process, sent by a `git`
        wrapper first on PATH once the clone has written to disk, which then keeps running
        as a slow clone does. The interrupt stops the publish, no leaf is spawned, and the
        copy's directory is gone; while the clone ran, it already held the marker."""
        self._sigint_is_ctrl_c()
        real_git = shutil.which("git")
        bin_dir = self.tmp / "git-interrupting-the-clone"
        bin_dir.mkdir()
        fired, seen = self.tmp / "interrupted", self.tmp / "holder-at-clone"
        (bin_dir / "git").write_text(
            "#!/bin/sh\n"
            f'{_SUBCOMMAND_SH}if [ "$sub" = clone ]; then\n'
            '  for last; do :; done\n'
            f'  ls -A "$(dirname "$last")" > "{seen}"\n'
            f'  "{real_git}" "$@"\n'
            f'  : > "{fired}"\n'
            '  kill -INT "$PPID"\n'
            "  exec sleep 30\n"
            "fi\n"
            f'exec "{real_git}" "$@"\n', encoding="utf-8")
        (bin_dir / "git").chmod(0o755)
        cfg = self._cfg()
        d = self._bundle(cfg, "30")
        cfg.publisher, dump = self._leaf()
        with self._as_parent({"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}), \
                self.assertRaises(KeyboardInterrupt, msg="Ctrl-C did not stop the publish"):
            leaves.run_publish(d, cfg)
        self.assertTrue(fired.exists(), "fixture check: the driver never cloned")
        self.assertEqual(len(seen.read_text(encoding="utf-8").split()), 1,
                         "the copy's directory held no marker when the clone started")
        self.assertEqual(self._copies_beside(), [], "Ctrl-C during the clone left a copy")
        self.assertIsNone(self._read(dump)["argv"], "a leaf was spawned after Ctrl-C")
        self._assert_untouched(self.target, self.base)

    def test_ctrl_c_during_the_session_still_removes_the_copy(self) -> None:
        self._sigint_is_ctrl_c()
        cfg = self._cfg()
        d = self._bundle(cfg, "31")
        cfg.publisher, dump = self._leaf(extra_script='kill -INT "$PPID"\nexec sleep 30\n')
        with self._as_parent(), self.assertRaises(KeyboardInterrupt):
            leaves.run_publish(d, cfg)
        self._assert_copy(self._read(dump), self.base)

    def test_a_copy_the_leaf_made_read_only_is_still_removed(self) -> None:
        """Git for Windows makes its object files read-only, and a leaf can make anything in
        its copy read-only: here all of it, the directory that holds the clone and its
        marker too. The driver still removes that whole directory once the leaf returns,
        and has nothing to report. And the checkout's own object files keep their modes
        and bytes. The copy shares none of them, though a local clone hardlinks them all,
        and so here the leaf's changes to the objects in its copy would land on the
        checkout's, and so would the driver's opening them up to remove them. Nor is a
        file the leaf hard-linked into the copy from the checkout opened up."""
        objects = self.target / ".git" / "objects"
        before = self._objects(self.target)
        # Fixture check: a local clone of the checkout shares its object files, so a mode
        # set on one in the clone is set on the checkout's.
        local = self.tmp / "local-clone"
        _git(self.tmp, "clone", "-q", "--no-checkout", str(self.target), str(local))
        some = next(iter(before))
        os.chmod(local / ".git" / "objects" / some, 0o600)
        self.assertEqual(stat.S_IMODE((objects / some).lstat().st_mode), 0o600,
                         "fixture check: a local clone holds objects of its own after all")
        os.chmod(local / ".git" / "objects" / some, stat.S_IMODE(before[some][0]))
        self.assertEqual(self._objects(self.target), before)
        # Fixture check: a plain rmtree leaves a tree made read-only so where it is.
        probe = self.tmp / "read-only"
        _git(self.tmp, "clone", "-q", str(self.target), str(probe / "repo"))
        (probe / "marker").write_text("a marker\n", encoding="utf-8")
        sp.run(["chmod", "-R", "a-w", str(probe)], check=True)
        shutil.rmtree(probe, ignore_errors=True)
        self.assertTrue((probe / "repo" / ".git").is_dir(),
                        "fixture check: a plain rmtree removed the read-only tree after all")
        cfg = self._cfg()
        rec, out = self._spawn(self._bundle(cfg, "33"), cfg, extra_script=(
            # The checkout, by its path beside the copy's directory, as any leaf can reach.
            'p="$(dirname "$(dirname "$t")")/$(basename "$t")"\n'
            'find "$t/.git/objects" -type f -links +1 > "$d/linked" 2>&1\n'
            f'ln "$p/.git/objects/{some}" "$t/linked-in" && : > "$d/linked-in"\n'
            'find "$t/.git/objects" -type f -exec chmod u+w {} +\n'
            "find \"$t/.git/objects\" -type f -exec sh -c 'printf x >> \"$1\"' sh {} \\;\n"
            'chmod -R a-w "$(dirname "$t")"\n'))
        self.assertIn("linked-in", rec, "fixture check: the leaf linked in no checkout file")
        self.assertEqual(rec["linked"], "", "the copy shares object files with the checkout")
        self._assert_copy(rec, self.base)
        self.assertEqual([line for line in out.splitlines() if "could not remove" in line],
                         [], out)
        self.assertEqual(self._objects(self.target), before,
                         "the checkout's object files changed")
        self._assert_untouched(self.target, self.base)

    def test_stub_publisher_makes_no_copy(self) -> None:
        cfg = self._cfg()
        cfg.publisher = LeafConfig(mode="stub")
        d = self._bundle(cfg, "32")
        with self._as_parent():
            leaves.run_publish(d, cfg)
        self.assertTrue((d / "commit-msg.txt").is_file())
        self.assertEqual(self._copies_beside(), [])

    # -- (b) the base: the ref publish cuts from, resolved in the primary --------------
    def test_copy_takes_the_remote_tracking_base_not_a_local_branch(self) -> None:
        # origin/main is past every local branch: a copy at HEAD or `main` would be wrong.
        ahead = self._branch_off(self.target, "ahead", "origin moved on")
        _git(self.target, "update-ref", "refs/remotes/origin/main", ahead)
        _git(self.target, "branch", "-q", "-D", "ahead")
        self.assertNotEqual(_git(self.target, "rev-parse", "main"), ahead)
        cfg = self._cfg()
        rec, _ = self._spawn(self._bundle(cfg, "40"), cfg)
        self._assert_copy(rec, ahead, log=["origin moved on", "origin moved on (detour)",
                                           "the base"])
        self._assert_untouched(self.target, self.base)

    def test_copy_is_the_base_as_last_fetched_without_a_fetch(self) -> None:
        # The checkout's real origin (a local bare repo, which the driver's build may
        # reach) has moved on, and the checkout has not fetched it. The copy is at what
        # origin/main says HERE, and the checkout's refs are as they were.
        upstream = self.tmp / "upstream.git"
        sp.run(["git", "init", "-q", "--bare", str(upstream)], check=True, capture_output=True)
        moved = self._branch_off(self.target, "moved", "upstream only")
        _git(self.target, "push", "-q", str(upstream), "moved:refs/heads/main")
        _git(self.target, "branch", "-q", "-D", "moved")
        _git(self.target, "remote", "set-url", "origin", str(upstream))
        # Fixture check: a fetch from this origin WOULD move the base.
        self.assertEqual(_git(upstream, "rev-parse", "main"), moved)
        self.assertNotEqual(moved, self.base)
        refs = _git(self.target, "for-each-ref")
        cfg = self._cfg()
        rec, _ = self._spawn(self._bundle(cfg, "48"), cfg)
        self._assert_copy(rec, self.base)
        self.assertEqual(_git(self.target, "for-each-ref"), refs,
                         "building the copy changed the checkout's refs")

    def test_copy_of_a_wave_bundle_is_at_the_recorded_line_tip(self) -> None:
        cfg = self._cfg()
        d = self._bundle(cfg, "41")
        tip = self._branch_off(self.target, "line", "wave 1")
        # The line has grown past the commit this bundle was built on (#593).
        _git(self.target, "checkout", "-q", "line")
        grown = _commit(self.target, "later wave\n", "later wave")
        _git(self.target, "checkout", "-q", "main")
        _git(self.target, "update-ref", "refs/remotes/origin/line", grown)
        publish.write_stack_base(d, "line", tip)
        rec, _ = self._spawn(d, cfg)
        self._assert_copy(rec, tip)

    def test_copy_of_a_wave_bundle_with_no_recorded_tip_is_at_the_line(self) -> None:
        cfg = self._cfg()
        d = self._bundle(cfg, "42")
        line = self._branch_off(self.target, "line", "the line")
        _git(self.target, "update-ref", "refs/remotes/origin/line", line)
        publish.write_stack_base(d, "line")
        rec, _ = self._spawn(d, cfg)
        self._assert_copy(rec, line)

    def test_copy_of_a_merge_mode_wave_bundle_is_at_the_line_not_the_tip(self) -> None:
        cfg = self._cfg()
        cfg.wave_mode = "merge"                 # merge mode never cuts from the tip
        d = self._bundle(cfg, "43")
        tip = self._branch_off(self.target, "line-tip", "the recorded tip")
        line = self._branch_off(self.target, "line", "the line now")
        _git(self.target, "update-ref", "refs/remotes/origin/line", line)
        publish.write_stack_base(d, "line", tip)
        rec, _ = self._spawn(d, cfg)
        self._assert_copy(rec, line)

    def test_copy_of_a_stacks_on_bundle_is_at_the_parents_branch(self) -> None:
        cfg = self._cfg()
        d = self._bundle(cfg, "44", "org/repo @ main", "- **Stacks on:** 45")
        parent = self._bundle(cfg, "45")
        (parent / "publish.json").write_text(json.dumps({"branch": "fix/45"}),
                                             encoding="utf-8")
        head = self._branch_off(self.target, "fix/45", "the parent's fix")
        _git(self.target, "update-ref", "refs/remotes/origin/fix/45", head)
        rec, _ = self._spawn(d, cfg)
        self._assert_copy(rec, head)

    def test_copy_of_an_onto_branch_bundle_is_at_that_branch(self) -> None:
        cfg = self._cfg()
        d = self._bundle(cfg, "46", "org/repo @ main", "- **Onto branch:** origin/pr-head")
        head = self._branch_off(self.target, "pr-head", "the PR's head")
        _git(self.target, "update-ref", "refs/remotes/origin/pr-head", head)
        rec, _ = self._spawn(d, cfg)
        self._assert_copy(rec, head)

    def test_copy_ignores_a_checked_out_branch_the_patch_does_not_apply_to(self) -> None:
        _git(self.target, "checkout", "-q", "-b", "unrelated")
        elsewhere = _commit(self.target, "something else entirely\n", "unrelated work")
        # Fixture check: the patch does not apply to what the checkout has checked out.
        (self.tmp / "check.diff").write_text(_PATCH, encoding="utf-8")
        self.assertNotEqual(sp.run(["git", "-C", str(self.target), "apply", "--check",
                                    str(self.tmp / "check.diff")],
                                   capture_output=True).returncode, 0)
        cfg = self._cfg()
        rec, _ = self._spawn(self._bundle(cfg, "47"), cfg)
        self._assert_copy(rec, self.base)
        self._assert_untouched(self.target, elsewhere)

    # -- (c) a shallow primary --------------------------------------------------------
    def test_copy_of_a_shallow_primary_is_at_the_resolved_commit(self) -> None:
        """`git clone --depth 1`, then upstream moved on and the checkout fetched it:
        origin/main is past the local `main`. The copy is at origin/main, grafted where
        the primary is, and the primary is not deepened."""
        upstream = _seed_checkout(self.tmp / "shallow-upstream")
        primary = self.tmp / "shallow"
        sp.run(["git", "clone", "-q", "--depth", "1", f"file://{upstream}", str(primary)],
               check=True, capture_output=True)
        moved = _commit(upstream, "moved\n", "upstream moved on", name="y.txt")
        _git(primary, "fetch", "-q", "origin")
        self.assertEqual(_git(primary, "rev-parse", "--is-shallow-repository"), "true")
        self.assertEqual(_git(primary, "rev-parse", "origin/main"), moved)
        head = _git(primary, "rev-parse", "HEAD")
        self.assertNotEqual(head, moved)
        graft = (primary / ".git" / "shallow").read_text(encoding="utf-8")
        # Fixture check: a plain clone of this checkout does not even hold that commit.
        plain = self.tmp / "plain-clone-of-shallow"
        _git(self.tmp, "clone", "-q", "--no-checkout", str(primary), str(plain))
        self.assertNotEqual(sp.run(["git", "-C", str(plain), "cat-file", "-e",
                                    f"{moved}^{{commit}}"], capture_output=True).returncode, 0)
        cfg = self._cfg()
        rec, out = self._spawn(self._bundle(cfg, "50", "org/shallow @ main"), cfg)
        self.assertEqual(self._notes(out), [])
        self._assert_copy(rec, moved, primary)
        self.assertEqual((primary / ".git" / "shallow").read_text(encoding="utf-8"), graft,
                         "the primary was deepened")
        self._assert_untouched(primary, head)

    # -- (d) fail closed: the copy or nothing, never the real checkout ----------------
    def test_no_base_to_cut_from_gets_no_copy(self) -> None:
        # `Stacks on` a prerequisite that has published no branch yet: publish cuts
        # nothing, so there is no base. Fixture check: the same bundle without that line
        # gets a copy, so the missing base is the only reason there is none.
        cfg = self._cfg()
        rec, _ = self._spawn(self._bundle(cfg, "60"), cfg)
        self._assert_copy(rec, self.base)
        self._bundle(cfg, "62")                              # no publish.json yet
        d = self._bundle(cfg, "61", "org/repo @ main", "- **Stacks on:** 62")
        rec, out = self._spawn(d, cfg)
        self._assert_no_copy(rec, out, ref=str(self.target))   # there is no ref to name

    def test_a_base_that_does_not_resolve_gets_no_copy(self) -> None:
        cfg = self._cfg()
        rec, _ = self._spawn(self._bundle(cfg, "63"), cfg)          # fixture check
        self._assert_copy(rec, self.base)
        rec, out = self._spawn(self._bundle(cfg, "64", "org/repo @ gone"), cfg)
        self._assert_no_copy(rec, out, ref="origin/gone")

    def test_a_checkout_git_cannot_read_gets_no_copy_and_a_note_in_gits_words(self) -> None:
        """git refuses the checkout itself, here over a repository format it does not know
        (another user's checkout it refuses as "dubious ownership"). There is no copy, and
        the note says what git said, not that the ref does not resolve, which would send
        the operator to fetch."""
        cfg = self._cfg()
        rec, _ = self._spawn(self._bundle(cfg, "78"), cfg)          # fixture check
        self._assert_copy(rec, self.base)
        _git(self.target, "config", "core.repositoryformatversion", "99")
        refused = sp.run(["git", "-C", str(self.target), "rev-parse", "HEAD"],
                         capture_output=True, text=True)
        self.assertNotEqual(refused.returncode, 0, "fixture check: git still reads it")
        words = refused.stderr.strip().splitlines()[0]
        self.assertTrue(words.startswith("fatal:"), refused.stderr)
        rec, out = self._spawn(self._bundle(cfg, "79"), cfg)
        self._assert_no_copy(rec, out, ref="origin/main")
        self.assertIn(words, self._notes(out)[0], "the note does not say what git said")
        self.assertNotIn("does not resolve", self._notes(out)[0])

    def test_a_patch_that_does_not_apply_at_the_base_gets_no_copy(self) -> None:
        moved = _commit(self.target, "moved on\n", "moved")
        _git(self.target, "update-ref", "refs/remotes/origin/main", moved)
        _git(self.target, "reset", "-q", "--hard", self.base)
        # Fixture check: the patch applies to what the checkout has checked out, so a copy
        # built from it would have gone through.
        (self.tmp / "check.diff").write_text(_PATCH, encoding="utf-8")
        _git(self.target, "apply", "--check", str(self.tmp / "check.diff"))
        cfg = self._cfg()
        rec, out = self._spawn(self._bundle(cfg, "65"), cfg)
        self._assert_no_copy(rec, out, ref="origin/main")

    def test_a_partial_clone_missing_a_blob_of_the_base_never_yields_that_copy(self) -> None:
        """`--filter=blob:none`, and origin/main moved past the checked-out commit: the
        primary never fetched a blob of that commit. The copy is complete and readable at
        the commit, or there is none and one note says so; never one with a blob missing."""
        upstream = _seed_checkout(self.tmp / "partial-upstream")
        _git(upstream, "config", "uploadpack.allowFilter", "true")
        primary = self.tmp / "partial"
        sp.run(["git", "clone", "-q", "--filter=blob:none", f"file://{upstream}",
                str(primary)], check=True, capture_output=True)
        moved = _commit(upstream, "moved\n", "upstream moved on", name="y.txt")
        _git(primary, "fetch", "-q", "origin")
        self.assertEqual(_git(primary, "rev-parse", "origin/main"), moved)
        head = _git(primary, "rev-parse", "HEAD")
        self.assertNotEqual(head, moved)
        blob = _git(primary, "rev-parse", f"{moved}:y.txt")
        # Fixture check: the same clone recipe, without a completeness check, hands over a
        # copy whose checkout "succeeds" and that still lacks that blob.
        recipe = self.tmp / "recipe" / "partial"
        offline = {**os.environ, "GIT_ALLOW_PROTOCOL": "file", "GIT_NO_LAZY_FETCH": "1"}
        for args in (("clone", "-q", "--no-checkout", str(primary), str(recipe)),
                     ("-C", str(recipe), "remote", "remove", "origin"),
                     ("-C", str(recipe), "checkout", "-q", "--detach", moved)):
            self.assertEqual(sp.run(["git", *args], capture_output=True,
                                    env=offline).returncode, 0, args)
        self.assertNotEqual(sp.run(["git", "-C", str(recipe), "cat-file", "-e", blob],
                                   capture_output=True, env=offline).returncode, 0,
                            "fixture check: the recipe's copy holds the blob after all")
        cfg = self._cfg()
        rec, out = self._spawn(self._bundle(cfg, "66", "org/partial @ main"), cfg,
                               environ={"PROBE_BLOB": blob})
        if "target" in rec:
            self._assert_copy(rec, moved, primary)
            self.assertEqual(rec["blob-rc"], "0", "the leaf was handed a copy missing a blob")
        else:
            self.assertNotIn("--add-dir", rec["argv"] or [])
            self.assertEqual(self._copies_beside(primary), [])
            notes = self._notes(out)
            self.assertEqual(len(notes), 1, out)
            self.assertIn("origin/main", notes[0])
        self._assert_untouched(primary, head)

    def test_a_target_not_on_disk_gets_no_copy(self) -> None:
        cfg = self._cfg()
        cfg.repo_checkouts = {"org/repo": str(self.target)}     # a known target exists
        rec, _ = self._spawn(self._bundle(cfg, "67"), cfg)          # fixture check
        self._assert_copy(rec, self.base)
        rec, out = self._spawn(self._bundle(cfg, "68", "org/absent @ main"), cfg)
        self._assert_no_copy(rec, out, ref=None)

    def test_an_empty_or_missing_patch_gets_no_copy(self) -> None:
        cfg = self._cfg()
        rec, _ = self._spawn(self._bundle(cfg, "69"), cfg)          # fixture check
        self._assert_copy(rec, self.base)
        for iid, patch in (("70", "  \n"), ("71", None)):
            with self.subTest(patch_file=patch is not None):
                rec, out = self._spawn(self._bundle(cfg, iid, patch=patch), cfg)
                self._assert_no_copy(rec, out, ref=None)

    def _logging_git(self, version: str) -> tuple[str, Path]:
        """A PATH whose first `git` logs each call's arguments, says it is ``version`` when
        asked, and runs the real git for everything else; and its log."""
        real_git = shutil.which("git")
        n = next(self._n)
        bin_dir, log = self.tmp / f"logging-git-{n}", self.tmp / f"git-calls-{n}"
        bin_dir.mkdir()
        (bin_dir / "git").write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{log}"\n'
            f'if [ "$1" = --version ]; then echo "git version {version}"; exit 0; fi\n'
            f'exec "{real_git}" "$@"\n', encoding="utf-8")
        (bin_dir / "git").chmod(0o755)
        return f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", log

    def test_an_old_git_is_refused_before_any_of_the_copy_is_built(self) -> None:
        """On a git older than 2.32 the leaf is not started (#931), and nothing of its copy
        is built: that git ignores the scrub's empty config files, so the driver's own
        clone, checkout and fetch for the copy would read the operator's config and run
        their hooks. On one, the version check is the only git the driver runs."""
        cfg = self._cfg()
        # Fixture check: on a new git, the same `git` logs the driver building the copy.
        path, log = self._logging_git("2.53.0")
        rec, _ = self._spawn(self._bundle(cfg, "72"), cfg, environ={"PATH": path})
        self._assert_copy(rec, self.base)
        calls = log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(any(_subcommand(call) == "clone" for call in calls), calls)
        path, log = self._logging_git("2.31.8")
        rec, out = self._spawn(self._bundle(cfg, "73"), cfg, environ={"PATH": path})
        self.assertIsNone(rec["argv"], "the leaf was started on a git that ignores the scrub")
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), ["--version"],
                         "the driver ran git for the copy on a git that ignores the scrub")
        self.assertEqual(self._copies_beside(), [], "a copy was left beside the checkout")
        self.assertEqual(self._notes(out), [])
        self.assertEqual(len([line for line in out.splitlines() if "not started" in line]),
                         1, out)

    def test_the_copy_is_built_by_the_git_the_version_check_asked(self) -> None:
        """The check asks the git the leaf's shell runs from the instance root, where the
        leaf starts, but the driver builds the copy in other directories: the checkout,
        beside it, and the copy. Each step must still run the git the check asked. Not
        another one that a relative PATH entry finds there: here one beside the checkout,
        and one in the checkout's tree, which the copy's work tree then holds too, as it
        would one the patch adds. Nor another one that a version manager's shim picks by
        the directory it runs in."""
        real_git = shutil.which("git")
        primary = _seed_checkout(self.tmp / "relpath")
        bins = {"instance": self.root / "bin", "beside": self.tmp / "bin",
                "checkout": primary / "bin", "shim": self.tmp / "version-manager-shims"}
        for n, (case, ran) in enumerate((("relative entry", self.tmp / "relative-ran"),
                                         ("shim", self.tmp / "shim-ran"))):
            with self.subTest(case=case):
                if case == "relative entry":
                    for who in ("instance", "beside", "checkout"):
                        bins[who].mkdir()
                        (bins[who] / "git").write_text(
                            "#!/bin/sh\n"
                            f'printf "{who} %s\\n" "$*" >> "{ran}"\n'
                            f'exec "{real_git}" "$@"\n', encoding="utf-8")
                        (bins[who] / "git").chmod(0o755)
                    _git(primary, "add", "bin/git")
                    _git(primary, "commit", "-q", "-m", "a git of its own")
                    path = f"bin{os.pathsep}{os.environ.get('PATH', '')}"
                    expected = ["instance --version", "beside --version",
                                "checkout --version"]
                else:
                    # Run from the instance root it is one git; from anywhere else another.
                    bins["shim"].mkdir()
                    (bins["shim"] / "git").write_text(
                        "#!/bin/sh\n"
                        f'if [ "$(pwd -P)" = "{self.root.resolve()}" ]; then who=instance; '
                        "else who=elsewhere; fi\n"
                        f'printf "%s %s\\n" "$who" "$*" >> "{ran}"\n'
                        f'exec "{real_git}" "$@"\n', encoding="utf-8")
                    (bins["shim"] / "git").chmod(0o755)
                    path = f"{bins['shim']}{os.pathsep}{os.environ.get('PATH', '')}"
                    expected = ["instance --version", "elsewhere --version",
                                "elsewhere --version"]
                base = _git(primary, "rev-parse", "HEAD")
                _git(primary, "update-ref", "refs/remotes/origin/main", base)
                # Fixture check: run from each of those directories, a bare `git` on this
                # PATH is a different program.
                for where in (self.root, self.tmp, primary):
                    sp.run(["git", "--version"], cwd=where, env={**os.environ, "PATH": path},
                           check=True, capture_output=True)
                self.assertEqual(ran.read_text(encoding="utf-8").splitlines(), expected)
                ran.unlink()
                cfg = self._cfg()
                rec, out = self._spawn(self._bundle(cfg, f"7{4 + n}", "org/relpath @ main"),
                                       cfg, environ={"PATH": path})
                self.assertEqual(self._notes(out), [])
                self._assert_copy(rec, base, primary)
                calls = [call.split(" ", 1) for call in
                         ran.read_text(encoding="utf-8").splitlines()]
                self.assertIn(["instance", "clone"],
                              [[who, _subcommand(args)] for who, args in calls], calls)
                self.assertEqual([who for who, _args in calls if who != "instance"], [],
                                 "the driver ran a git the version check never asked")
                self._assert_untouched(primary, base)

    # -- (e) the sweep: a killed driver's copy goes, nothing else ---------------------
    def _driver(self, d: Path, cfg: Config, path: str | None = None, *,
                script: str = _DRIVER, stderr: Path | None = None) -> sp.Popen:
        """The real ``run_publish`` on ``d`` in a process of its own (``script``), so it can
        be killed outright; its temp files stay inside the fixture, and what it prints on
        stderr goes to ``stderr`` (None: nowhere)."""
        pickled = self.tmp / f"driver-cfg-{next(self._n)}.pickle"
        pickled.write_bytes(pickle.dumps(cfg))
        scratch = self.tmp / f"driver-tmp-{next(self._n)}"
        scratch.mkdir()
        env = {**os.environ, "PYTHONPATH": str(_SRC), "TMPDIR": str(scratch)}
        if path is not None:
            env["PATH"] = path
        with contextlib.ExitStack() as stack:
            err = (stack.enter_context(stderr.open("w", encoding="utf-8"))
                   if stderr is not None else sp.DEVNULL)
            driver = sp.Popen([sys.executable, "-c", script, str(pickled), str(d)],
                              env=env, stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=err)
        self.addCleanup(driver.wait)
        self.addCleanup(driver.kill)
        return driver

    @staticmethod
    def _dead_pid() -> int:
        """A pid that provably no longer exists (a reaped child)."""
        p = sp.Popen(["true"])
        p.wait()
        return p.pid

    def _await(self, path: Path, driver: sp.Popen, what: str) -> None:
        deadline = time.monotonic() + 120
        while not path.exists():
            self.assertIsNone(driver.poll(), f"the driver ended before {what}")
            self.assertLess(time.monotonic(), deadline, f"the driver never got to {what}")
            time.sleep(0.05)

    def test_sweep_removes_only_a_dead_drivers_marked_copy(self) -> None:
        """A driver killed outright while its leaf runs (SIGKILL; a closed terminal ends it
        the same way) runs no cleanup, so its copy stays beside the checkout. The sweep
        removes it once that driver is gone, never while it lives, and never what it cannot
        prove is a copy."""
        ready = self.tmp / "leaf-ready"
        leaf = _claude_script(
            self.tmp / "waiting-leaf",
            "#!/bin/sh\n"
            f'printf \'%s\\n\' "${{PDCA_TARGET:-}}" > "{ready}.part"\n'
            f'mv "{ready}.part" "{ready}"\n'
            'while kill -0 "$PPID" 2> /dev/null; do sleep 0.1; done\n')
        cfg = self._cfg()
        cfg.publisher = LeafConfig(mode="command", family="claude", argv=[str(leaf)],
                                   interactive=True)
        d = self._bundle(cfg, "80")
        driver = self._driver(d, cfg)
        self._await(ready, driver, "its leaf")
        copy = Path(ready.read_text(encoding="utf-8").strip() or ".")
        holder = copy.parent
        self.assertEqual(copy.name, self.target.name, f"the leaf was handed no copy: {copy}")
        self.assertEqual(holder.parent, self.target.parent)
        self.assertTrue(holder.name.startswith(f"repo{_COPY_INFIX}{driver.pid}-"),
                        holder.name)
        self.assertTrue(copy.is_dir(), "the leaf's copy is not on disk while it runs")

        lines = sweep.sweep(cfg, [d])
        self.assertTrue(copy.is_dir(), "the sweep removed the copy of a live driver")
        self.assertTrue(any("owner process still alive" in ln for ln in lines), lines)

        driver.kill()
        driver.wait(timeout=60)
        self.assertTrue(copy.is_dir(), "fixture check: the killed driver left no copy")
        # Named like a dead driver's copy, but not provably one: a clone with no marker,
        # and a symlink to the real checkout.
        dead = self._dead_pid()
        stranger = self.tmp / f"repo{_COPY_INFIX}{dead}-someones"
        sp.run(["git", "init", "-q", str(stranger)], check=True, capture_output=True)
        (stranger / "precious.txt").write_text("someone's work\n", encoding="utf-8")
        alias = self.tmp / f"repo{_COPY_INFIX}{dead}-alias"
        alias.symlink_to(self.target, target_is_directory=True)
        # Empty, as a driver killed between creating the directory and marking it leaves
        # it: nothing in it to lose, so a dead driver's goes. A live one's is mid-build.
        emptied = self.tmp / f"repo{_COPY_INFIX}{dead}-empty"
        emptied.mkdir()
        building = self.tmp / f"repo{_COPY_INFIX}{os.getpid()}-building"
        building.mkdir()

        lines = sweep.sweep(cfg, [d], dry_run=True)
        self.assertTrue(copy.is_dir(), "a dry run removed the copy")
        self.assertTrue(any("would remove 2 orphaned publisher" in ln for ln in lines), lines)
        lines = sweep.sweep(cfg, [d])
        self.assertFalse(holder.exists(), "the sweep left the copy of a killed driver")
        self.assertFalse(emptied.exists(), "the sweep left a dead driver's empty directory")
        self.assertTrue(building.is_dir(), "the sweep removed a live driver's directory")
        self.assertTrue((stranger / "precious.txt").is_file(), "the sweep removed a stranger")
        self.assertTrue(alias.is_symlink(), "the sweep removed a symlink")
        self.assertTrue(self.target.is_dir(), "the sweep followed a symlink")
        self.assertEqual(sum("not ours to remove" in ln for ln in lines), 2, lines)
        self.assertTrue(any("left 1 publisher copy tree(s)" in ln for ln in lines), lines)
        self._assert_untouched(self.target, self.base)

    def test_sweep_removes_a_copy_whose_driver_was_killed_during_the_clone(self) -> None:
        """A driver killed outright while its `git clone` runs writes nothing after it.
        What it leaves must still be provably the harness's, so the sweep removes it. A
        `git` wrapper first on the driver's PATH runs the real clone, then holds the step
        open (a slow clone) until the driver is gone."""
        real_git = shutil.which("git")
        bin_dir = self.tmp / "git-slow-clone"
        bin_dir.mkdir()
        cloning, wrapper_done = self.tmp / "cloning", self.tmp / "clone-wrapper-done"
        (bin_dir / "git").write_text(
            "#!/bin/sh\n"
            f'{_SUBCOMMAND_SH}if [ "$sub" = clone ]; then\n'
            f'  "{real_git}" "$@"\n'
            f'  : > "{cloning}"\n'
            '  while kill -0 "$PPID" 2> /dev/null; do sleep 0.1; done\n'
            f'  : > "{wrapper_done}"\n'
            "  exit 1\n"
            "fi\n"
            f'exec "{real_git}" "$@"\n', encoding="utf-8")
        (bin_dir / "git").chmod(0o755)
        spawned = self.tmp / "leaf-spawned"
        leaf = _claude_script(self.tmp / "recording-leaf", f'#!/bin/sh\n: > "{spawned}"\n')
        cfg = self._cfg()
        cfg.publisher = LeafConfig(mode="command", family="claude", argv=[str(leaf)],
                                   interactive=True)
        d = self._bundle(cfg, "81")
        driver = self._driver(d, cfg, f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        self._await(cloning, driver, "its clone")
        driver.kill()
        driver.wait(timeout=60)
        deadline = time.monotonic() + 120
        while not wrapper_done.exists():                  # the clone step has let go too
            self.assertLess(time.monotonic(), deadline, "the clone step outlived its driver")
            time.sleep(0.05)
        left = self._copies_beside()
        self.assertEqual(len(left), 1, f"fixture check: the killed driver left {left}")
        self.assertTrue(any((self.tmp / left[0]).rglob("HEAD")),
                        "fixture check: the clone never wrote anything")
        self.assertFalse(spawned.exists(), "fixture check: the driver got as far as the leaf")

        lines = sweep.sweep(cfg, [d], dry_run=True)
        self.assertTrue(any("would remove 1 orphaned publisher" in ln for ln in lines), lines)
        lines = sweep.sweep(cfg, [d])
        self.assertEqual(self._copies_beside(), [],
                         f"the sweep left the copy of a driver killed mid-clone: {lines}")
        self.assertFalse(any("not ours to remove" in ln for ln in lines), lines)
        self._assert_untouched(self.target, self.base)

    def test_a_removal_that_stops_partway_keeps_the_marker_for_the_sweep(self) -> None:
        """An entry in the copy that will not go, as Windows will not delete a file another
        process holds open: the driver removes what it can, says on stderr what is left,
        and keeps the marker, which it removes last. Once that driver has exited, the
        sweep proves the directory the harness's and removes the rest."""
        given = self.tmp / "given-target"
        leaf = _claude_script(
            self.tmp / "holding-leaf",
            "#!/bin/sh\n"
            f'printf \'%s\\n\' "${{PDCA_TARGET:-}}" > "{given}"\n'
            f': > "$PDCA_TARGET/{_HELD_OPEN}"\n')
        cfg = self._cfg()
        cfg.publisher = LeafConfig(mode="command", family="claude", argv=[str(leaf)],
                                   interactive=True)
        d = self._bundle(cfg, "82")
        said = self.tmp / "driver-stderr"
        driver = self._driver(d, cfg, script=_DRIVER_HELD_OPEN, stderr=said)
        self.assertEqual(driver.wait(timeout=120), 0, said.read_text(encoding="utf-8"))
        copy = Path(given.read_text(encoding="utf-8").strip() or ".")
        holder = copy.parent
        self.assertEqual(copy.name, self.target.name, f"the leaf was handed no copy: {copy}")
        self.assertEqual(self._copies_beside(), [holder.name],
                         "fixture check: the driver removed the file held open after all")
        self.assertTrue((copy / _HELD_OPEN).is_file(), "fixture check: the file held open went")
        # Beside what is left of the clone, the one file is the marker.
        self.assertEqual(len([p for p in holder.iterdir() if p.is_file()]), 1,
                         f"the marker went before the rest: {sorted(holder.iterdir())}")
        notes = [line for line in said.read_text(encoding="utf-8").splitlines()
                 if "could not remove" in line]
        self.assertEqual(len(notes), 1, said.read_text(encoding="utf-8"))
        self.assertIn(str(holder), notes[0])
        self.assertIn("being used by another process", notes[0],
                      "the note does not say why it could not")
        self.assertIn("pdca sweep", notes[0])

        lines = sweep.sweep(cfg, [d], dry_run=True)
        self.assertTrue(any("would remove 1 orphaned publisher" in ln for ln in lines), lines)
        lines = sweep.sweep(cfg, [d])
        self.assertEqual(self._copies_beside(), [],
                         f"the sweep left what the driver could not remove: {lines}")
        self.assertFalse(any("not ours to remove" in ln for ln in lines), lines)
        self._assert_untouched(self.target, self.base)


if __name__ == "__main__":
    unittest.main()
