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

* (i)   each of the six admits the primary checkout the bundles of THAT session resolve
        to, deduped, existing-directories only;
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
import io
import itertools
import json
import os
import shutil
import socket
import struct
import subprocess as sp
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from pdca_harness import handoff, leaves, publish, worktree
from pdca_harness.config import Config, LeafConfig

# An interactive leaf on a family that HAS a grounding mechanism, and one that has none
# (an empty family resolves to the `generic` profile, whose grounding_flag is "" —
# families.py:44/:126). The second is criterion (v)'s subject.
_CLAUDE = LeafConfig(mode="command", family="claude", argv=["claude"], interactive=True)
_GENERIC = LeafConfig(mode="command", family="", argv=["true"], interactive=True)

_ALL_SIX = ("planner", "planner", "signoff", "signoff", "act", "publisher")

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
                                  "env": kw.get("env"), "prompt": prompt})

        leaves._invoke = fake_invoke

    def tearDown(self) -> None:
        leaves._invoke = self._orig_invoke
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- fixtures ---------------------------------------------------------------
    def _checkout(self, name: str) -> Path:
        p = self.tmp / name
        p.mkdir()
        sp.run(["git", "init", "-q", str(p)], check=True, capture_output=True)
        return p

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
        """A PLANNED bundle whose brief names ``target``."""
        d = cfg.bundle(iid)
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            f"- **Slug:** slug-{iid}\n- **Repo + branch target:** {target}\n",
            encoding="utf-8")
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

    def _admitted(self, index: int = -1) -> list[str]:
        """The directories the ``index``-th spawn admitted (flag/value pairs stripped)."""
        argv = self.captured[index]["extra_argv"]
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
        self.assertFalse(self.captured[index]["extra_argv"], why)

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
        cfg = self._cfg(publisher=_CLAUDE)
        d = self._bundle(cfg, "3")
        with self._quiet():
            leaves.run_publish(d, cfg)
        self.assertEqual(self._admitted(), [str(self.target)])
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
            self.assertTrue(admitted, f"spawn {i} admitted nothing at all")
            self.assertLessEqual(set(admitted), allowed,
                                 f"spawn {i} admitted more than the config and the briefs "
                                 f"name: {admitted}")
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
# Applies to the fixture checkout's x.txt at its base.
_PATCH = "--- a/x.txt\n+++ b/x.txt\n@@ -1 +1,2 @@\n base\n+fixed\n"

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
_REMOVED = tuple(k for k in _FORGE_ENV if k not in _SCRUB) + ("PDCA_TARGET", "PDCA_WORKTREE")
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
        script = self.tmp / f"leaf-{n}.sh"
        script.write_text(_LEAF_SCRIPT.replace("@DUMP@", str(dump))
                          .replace("@PY@", sys.executable) + extra_script, encoding="utf-8")
        script.chmod(0o755)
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
        self.assertFalse("PDCA_TARGET" in env, "this child sets no PDCA_TARGET")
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
        git by its environment then answers the check as it answers the leaf."""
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
                self.assertEqual(sorted(leaf.keys() - probe.keys() - shell_set), [],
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


if __name__ == "__main__":
    unittest.main()
