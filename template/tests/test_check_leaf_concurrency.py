"""Concurrent Check leaves (issue #1043; stdlib unittest — no deps).

Run from the project root:  PYTHONPATH=src python -m unittest discover -s tests

`[driver] check_leaf_concurrency` lets the Check beat's model leaves — the reviewer and every
selected `[[leaves.advisory]]` leaf — start together, so a round costs the slowest leaf instead
of the sum of them all. The default `1` keeps today's sequential order. Every runner leg drives
the real beat, `driver.advance` from BUILT (and from CHECKED for the #369 resume), with only the
leaves' sandboxed runners (`leaves._run_review_sandboxed`, `leaves._run_advisory_sandboxed`)
patched.

`Cancellation` puts a leaf in each place a cancel can find it, through the real code that holds
it there: the wait loop of the real `progress.run_with_heartbeat`, reached through the real
retry loop (a stream-less `generic` sleeper; one that never reads its prompt; one whose
descendant ignores SIGTERM; one whose descendant left its process group), the drain after its
child exited (a process outside the group still holds its pipe), the retry loop's backoff (only
`leaves._invoke` stands in, for a transient death), the check before an attempt (a picked
vendor-complement leaf still on its way to its child, which must leave no selection record
behind), and the queue. A sibling that raises cancels the round from its worker; Ctrl-C —
SIGINT to the driver's own thread — cancels it through the runner's interrupt arm, which no
raising sibling reaches: once while the round is in flight, and once while the runner is still
starting its workers. A pipe thread that cannot start, once the child is spawned, stops that
child before the leaf's attempt settles.

`SharedState` checks that what the leaves share is settled before any of them starts: the
rubric snapshot, and the run's memory-bound decision, made through the real spawn path.
`PromptDelivery` checks that a pooled leaf's child reads its whole prompt and then its end,
and that a prompt write that fails stops the child and fails the attempt, at width 0 as at
width 1, even once the child has exited.

The knob is set with `setattr` on a constructed Config, or read by `Config.load`, and the cancel
scope's own API is looked up when a test runs: a test that imported or passed anything this
change adds would fail to LOAD without it, and a module that does not load proves nothing.
"""

from __future__ import annotations

import contextlib
import contextvars
import io
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from pdca_harness import doctor, driver, gates, lane, leaves, progress, rubric, state
from pdca_harness.config import Config, LeafConfig

TOY_BRIEF = Path(__file__).resolve().parents[1] / "examples" / "toy" / "brief.md"

#: How long a leaf waits at the rendezvous for its siblings. Run one at a time, the first leaf
#: waits this long, finds itself alone, and the leg fails naming it.
RENDEZVOUS_SECS = 5.0

#: How soon a cancelled round must re-raise — the sleepers below would take 30 s.
CANCEL_SECS = 5.0

#: The same bound where the cancel has to outlast a process that shrugs off the first kill
#: (SIGTERM, then the sweep's 2 s grace) or that holds a pipe from outside the group.
STUBBORN_SECS = 8.0

#: How long a raising sibling lets the sleeper run first: long enough that the sleeper is
#: blocked in its wait loop's `proc.wait` — the 15 s heartbeat interval, unless the wait
#: looks at the cancel event more often — as a leaf that has run for minutes is.
IN_FLIGHT_SECS = 0.5

#: The cancellation legs' real sibling: a stream-less (`generic`) leaf that would sleep 30 s.
SLEEPER_ARGV = ["sh", "-c", "sleep 30"]

#: A prompt far beyond a pipe's buffer (64 KiB on Linux): written to a child that never reads
#: its stdin, the write blocks until the child is gone.
BIG_PROMPT = "review the patch\n" * 65536


def _stub_config(root: Path) -> Config:
    return Config(
        root=root,
        bundle_root=root / "results",
        process_dir=root / "process",
        templates_dir=root / "templates",
        default_branch="main",
        tracker_system="github",
        tracker_url="",
        issue_id_example="#1",
        builder=LeafConfig(mode="stub", family="claude"),
        reviewer=LeafConfig(mode="stub", family="codex"),
    )


def _advisory(leaf_id: str | None, mode: str = "command", **extra) -> dict:
    spec = {"role": "x", "mode": mode, **extra}
    if leaf_id is not None:
        spec["id"] = leaf_id
    return spec


def _group_gone(pgid: int, within: float = 1.0) -> bool:
    """No live member left in process group ``pgid`` (``progress._group_alive``, the harness's
    own zombie-aware probe), allowing ``within`` seconds for a just-killed one to die."""
    deadline = time.monotonic() + within
    while progress._group_alive(pgid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def _kill_pid_in(pidfile: Path) -> None:
    """SIGKILL the process whose pid ``pidfile`` holds — one a test started outside every
    group the harness kills — if it is still there."""
    with contextlib.suppress(OSError, ValueError):
        os.kill(int(pidfile.read_text(encoding="utf-8")), signal.SIGKILL)


class _Leaves:
    """Stand-ins for the two sandboxed runners, recording what each leaf saw.

    ``body(leaf_id)`` runs where the real runner would spawn the model; afterwards the leaf
    files its artifact, as a real one does. Each call is recorded as it starts and ends, so a
    leg can read the order, the threads, the lane slots and the most leaves ever in flight."""

    def __init__(self, d: Path, body=None) -> None:
        self.d = d
        self.body = body or (lambda leaf_id: None)
        self.lock = threading.Lock()
        self.started: list[str] = []
        self.threads: dict[str, threading.Thread] = {}
        self.lanes: dict[str, int | None] = {}
        self.context: dict[str, object] = {}
        self.inflight = 0
        self.max_inflight = 0
        self.var: contextvars.ContextVar | None = None

    def _run(self, leaf_id: str, artifact: Path) -> None:
        with self.lock:
            self.started.append(leaf_id)
            self.threads[leaf_id] = threading.current_thread()
            self.lanes[leaf_id] = lane.current()
            if self.var is not None:
                self.context[leaf_id] = self.var.get("<unset>")
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            self.body(leaf_id)
        finally:
            with self.lock:
                self.inflight -= 1
        artifact.write_text(f"# {leaf_id}\n", encoding="utf-8")

    def review(self, d: Path, cfg: Config) -> None:
        self._run("reviewer", d / "check-review.md")

    def advisory(self, d: Path, cfg: Config, leaf: LeafConfig, spec: dict, leaf_id: str) -> None:
        self._run(leaf_id, leaves.advisory_artifact(d, leaf_id))

    @contextlib.contextmanager
    def patched(self):
        with mock.patch.object(leaves, "_run_review_sandboxed", self.review), \
                mock.patch.object(leaves, "_run_advisory_sandboxed", self.advisory):
            yield


class _Rendezvous:
    """An N-party meeting point with a short timeout. A leaf that times out — its siblings
    never arrived while it waited — is recorded as never having overlapped."""

    def __init__(self, parties: int) -> None:
        self.barrier = threading.Barrier(parties, timeout=RENDEZVOUS_SECS)
        self.alone: list[str] = []

    def __call__(self, leaf_id: str) -> None:
        try:
            self.barrier.wait()
        except threading.BrokenBarrierError:
            self.alone.append(leaf_id)


class _Spawns:
    """Watches ``subprocess.Popen`` for one argv — the real child a leaf's real
    ``progress.run_with_heartbeat`` spawns — recording each such child and the session it
    runs in, calling ``then()`` once it is up, and killing any the test leaves behind."""

    def __init__(self, test: unittest.TestCase, argv: list[str], then=None) -> None:
        self.argv = list(argv)
        self.then = then
        self.procs: list[subprocess.Popen] = []
        self.sessions: dict[int, int | None] = {}
        self.up = threading.Event()
        test.addCleanup(self._kill)

    def _kill(self) -> None:
        for proc in self.procs:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(OSError):
                proc.kill()
            proc.wait()

    @contextlib.contextmanager
    def watching(self):
        real = subprocess.Popen

        def popen(*args, **kw):
            proc = real(*args, **kw)
            if list(args[0] if args else kw.get("args", [])) == self.argv:
                self.procs.append(proc)
                try:
                    self.sessions[proc.pid] = os.getsid(proc.pid)
                except OSError:
                    self.sessions[proc.pid] = None
                self.up.set()
                if self.then is not None:
                    self.then()
            return proc

        with mock.patch.object(progress.subprocess, "Popen", popen):
            yield self


class CheckLeavesBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = _stub_config(self.tmp)
        self.d = self._bundle("CONC")
        self.addCleanup(lane.set_current, None)

    def _bundle(self, name: str) -> Path:
        """A BUILT bundle: the toy brief and a patch, no gate record yet."""
        d = self.cfg.bundle(name)
        d.mkdir(parents=True)
        shutil.copyfile(TOY_BRIEF, d / "brief.md")
        (d / "patch.diff").write_text("--- a/f\n+++ b/f\n", encoding="utf-8")
        self.assertEqual(state.state(d), state.BUILT)
        return d

    def _command_leaves(self, *advisory_ids, reviewer: LeafConfig | None = None) -> None:
        self.cfg.reviewer = reviewer or LeafConfig(mode="command", family="codex")
        self.cfg.advisory_leaves = [_advisory(i) for i in advisory_ids]

    def _advance(self, d: Path | None = None) -> str:
        """`driver.advance` once, its stderr captured and returned."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            driver.advance(d or self.d, self.cfg)
        return err.getvalue()

    def _real_leaf(self, d: Path, leaf_id: str, argv: list[str], prompt: str) -> None:
        """The way a command leaf reaches its child: the real retry loop
        (`leaves._invoke_leaf_resilient`, its #540 error log) and, through `leaves._invoke`,
        the real `progress.run_with_heartbeat` — for a stream-less `generic` leaf, whose prompt
        goes to the child on stdin. The `reviewer` files the reviewer's artifact and error log;
        any other id an advisory's."""
        sandbox = self.tmp / f"{d.name}-{leaf_id}-sandbox"
        sandbox.mkdir(exist_ok=True)
        if leaf_id == "reviewer":
            error_log, artifact = d / state.REVIEW_ERROR_LOG, d / "check-review.md"
        else:
            error_log = leaves.advisory_error_log(d, leaf_id)
            artifact = leaves.advisory_artifact(d, leaf_id)
        failed = leaves._invoke_leaf_resilient(
            LeafConfig(mode="command", family="generic", argv=list(argv)), sandbox, prompt,
            error_log=error_log, label=f"Check {leaf_id} {d.name}")
        if failed is None:
            artifact.write_text(f"# {leaf_id}\n", encoding="utf-8")

    def _review_at_once(self, done: threading.Event):
        def review(d: Path, cfg: Config) -> None:
            (d / "check-review.md").write_text("# reviewer\n", encoding="utf-8")
            done.set()
        return review


class Concurrency(CheckLeavesBase):
    """(a) At width 0 every leaf reaches one shared rendezvous, so they overlapped; at width 1
    they run one at a time, reviewer first, in today's order, on the driver's own thread. At
    width 0, `advance` returns only once every leaf has run, however late its worker takes it."""

    def test_width_zero_starts_every_leaf_together(self) -> None:
        self._command_leaves("code-review", "security")
        setattr(self.cfg, "check_leaf_concurrency", 0)
        meet = _Rendezvous(3)
        rec = _Leaves(self.d, meet)
        with rec.patched():
            self._advance()
        for leaf_id in meet.alone:
            self.fail(f"leaf {leaf_id!r} waited {RENDEZVOUS_SECS:g}s at the rendezvous alone: "
                      "the Check leaves never overlapped (run one at a time)")
        self.assertEqual(sorted(rec.started), ["code-review", "reviewer", "security"])
        self.assertEqual(state.state(self.d), state.CHECKED)

    def test_width_one_runs_them_in_todays_order(self) -> None:
        self._command_leaves("code-review", "security")
        setattr(self.cfg, "check_leaf_concurrency", 1)
        rec = _Leaves(self.d, lambda _id: time.sleep(0.05))
        with rec.patched():
            self._advance()
        self.assertEqual(rec.started, ["reviewer", "code-review", "security"])
        self.assertEqual(rec.max_inflight, 1)
        main = threading.main_thread()
        self.assertTrue(all(t is main for t in rec.threads.values()),
                        "width 1 must run on the driver's own thread, no pool")

    def test_advance_returns_only_once_every_leaf_has_run(self) -> None:
        # Each worker pins the caller's lane slot before it takes a leaf, and here that takes
        # 0.5 s: for that long no leaf is taken, and none has run. The round is over only once
        # its queue is empty too, not merely when no leaf is in flight; else `advance` returns
        # with no leaf run, and the round goes on behind it.
        self._command_leaves("a", "b")
        setattr(self.cfg, "check_leaf_concurrency", 0)
        caller = threading.current_thread()
        real_set_current = lane.set_current
        slow: list[threading.Thread] = []

        def set_current(slot: int | None) -> None:
            if threading.current_thread() is not caller:
                slow.append(threading.current_thread())
                time.sleep(0.5)
            real_set_current(slot)

        rec = _Leaves(self.d)
        artifacts = {"reviewer": self.d / "check-review.md",
                     "a": leaves.advisory_artifact(self.d, "a"),
                     "b": leaves.advisory_artifact(self.d, "b")}
        before = set(threading.enumerate())
        with rec.patched(), mock.patch.object(lane, "set_current", set_current):
            self._advance()
            with rec.lock:
                started = sorted(rec.started)
            filed = sorted(leaf_id for leaf_id, path in artifacts.items() if path.exists())
            # A round that returned early still runs on behind `advance`: let it end here,
            # under the stand-ins, not under the real runners once they are restored.
            for thread in set(threading.enumerate()) - before:
                thread.join(RENDEZVOUS_SECS)
        self.assertTrue(all(rec.threads.get(i) in slow for i in artifacts),
                        "width 0 must run each leaf on a worker that pinned the lane slot first")
        self.assertEqual(started, ["a", "b", "reviewer"],
                         "advance returned before every leaf of its round had started")
        self.assertEqual(filed, ["a", "b", "reviewer"],
                         "advance returned before every leaf of its round had filed its artifact")


class Width(CheckLeavesBase):
    """(b) Width k with n > k leaves: never more than k in flight, and k reached. Width 0
    collapses to one at a time for an interactive reviewer and for colliding advisory ids —
    in the round that selects them both: a resumed round that is no longer due them fans out."""

    def test_at_most_k_in_flight(self) -> None:
        self._command_leaves("a", "b", "c")   # n = 4
        setattr(self.cfg, "check_leaf_concurrency", 2)
        meet = _Rendezvous(2)  # reusable: each pair in flight meets, then the next pair
        rec = _Leaves(self.d, meet)
        with rec.patched():
            self._advance()
        for leaf_id in meet.alone:
            self.fail(f"leaf {leaf_id!r} found no sibling in flight at width 2: the Check "
                      "leaves ran one at a time")
        self.assertEqual(rec.max_inflight, 2, "width 2 must bound the leaves in flight at 2")
        self.assertEqual(sorted(rec.started), ["a", "b", "c", "reviewer"])

    def _assert_sequential(self, rec: _Leaves, order: list[str]) -> None:
        self.assertEqual(rec.started, order)
        self.assertEqual(rec.max_inflight, 1)

    def test_interactive_reviewer_runs_the_round_one_at_a_time(self) -> None:
        self._command_leaves("a", "b", reviewer=LeafConfig(mode="command", family="codex",
                                                           interactive=True))
        setattr(self.cfg, "check_leaf_concurrency", 0)
        rec = _Leaves(self.d, lambda _id: time.sleep(0.05))
        with rec.patched():
            err = self._advance()
        self._assert_sequential(rec, ["reviewer", "a", "b"])
        notes = [line for line in err.splitlines() if "one at a time" in line]
        self.assertEqual(len(notes), 1, f"want one stderr note saying why:\n{err}")
        self.assertIn("interactive", notes[0])
        # Config alone decides it, so a resumed round that does not run the reviewer stays
        # one at a time too — the round `pdca doctor` budgets no fan-out for.
        for leaf_id in ("a", "b"):
            leaves.advisory_artifact(self.d, leaf_id).unlink()
        rec = _Leaves(self.d, lambda _id: time.sleep(0.05))
        with rec.patched():
            self._advance()
        self._assert_sequential(rec, ["a", "b"])

    def test_two_advisory_leaves_with_one_id_run_one_at_a_time(self) -> None:
        for ids, shared in ((["dup", "dup", "other"], "dup"),
                            ([None, None, "other"], "advisory")):
            with self.subTest(ids=ids):
                d = self._bundle(f"DUP-{shared}")
                self.cfg.reviewer = LeafConfig(mode="command", family="codex")
                self.cfg.advisory_leaves = [_advisory(i) for i in ids]
                setattr(self.cfg, "check_leaf_concurrency", 0)
                rec = _Leaves(d, lambda _id: time.sleep(0.05))
                with rec.patched():
                    err = self._advance(d)
                self._assert_sequential(rec, ["reviewer", shared, shared, "other"])
                notes = [line for line in err.splitlines() if repr(shared) in line]
                self.assertEqual(len(notes), 1, f"want one stderr note naming {shared!r}:\n{err}")

    def test_a_resumed_round_the_shared_id_is_done_in_runs_the_rest_together(self) -> None:
        # Ids dup, dup, x, y: a round due `dup` runs one leaf at a time. The CHECKED resume of
        # a round that got past the reviewer and `dup` is due x and y alone, and runs them
        # together: the fan-out `pdca doctor` has to budget for this setup.
        self.cfg.reviewer = LeafConfig(mode="command", family="codex")
        self.cfg.advisory_leaves = [_advisory(i) for i in ("dup", "dup", "x", "y")]
        setattr(self.cfg, "check_leaf_concurrency", 0)
        gates.run_gates(self.d, self.cfg)  # the paid gate record: the bundle reads CHECKED
        (self.d / "check-review.md").write_text("# reviewer\n", encoding="utf-8")
        leaves.advisory_artifact(self.d, "dup").write_text("# dup\n", encoding="utf-8")
        self.assertEqual(state.state(self.d), state.CHECKED)
        meet = _Rendezvous(2)
        rec = _Leaves(self.d, meet)
        with rec.patched():
            self._advance()
        for leaf_id in meet.alone:
            self.fail(f"leaf {leaf_id!r} waited {RENDEZVOUS_SECS:g}s at the rendezvous alone: "
                      "the resumed round ran x and y one at a time")
        self.assertEqual(sorted(rec.started), ["x", "y"])


class SameArtifacts(CheckLeavesBase):
    """(c) A concurrent round leaves the same artifact paths as a sequential one — selection
    (vendor-complement's decorrelation note included), placeholders and error logs."""

    @staticmethod
    def _artifacts(d: Path) -> list[str]:
        return sorted(p.name for p in d.iterdir()
                      if p.name == "check-review.md" or p.name.startswith("check-advisory-")
                      or p.name.endswith(".error.log"))

    def _round(self, name: str, width: int) -> list[str]:
        d = self._bundle(name)
        setattr(self.cfg, "check_leaf_concurrency", width)

        def body(leaf_id: str) -> None:
            if leaf_id == "flaky":  # a leaf that degraded: settled log + §6 placeholder
                leaves.advisory_error_log(d, leaf_id).write_text(
                    state.settled_record("----- attempt 1 — exit 1 -----\nboom\n"),
                    encoding="utf-8")

        with _Leaves(d, body).patched():
            self._advance(d)
        self.assertEqual(state.state(d), state.CHECKED)
        return self._artifacts(d)

    def test_concurrent_round_files_what_a_sequential_one_does(self) -> None:
        self.cfg.reviewer = LeafConfig(mode="command", family="codex")
        self.cfg.advisory_leaves = [_advisory("code-review"), _advisory("flaky"),
                                    _advisory("lens", mode="stub")]
        sequential = self._round("SEQ", 1)
        self.assertIn("check-advisory-flaky.error.log", sequential)
        self.assertEqual(self._round("ALL", 0), sequential)

    def test_stub_leaves(self) -> None:
        self.cfg.advisory_leaves = [_advisory("a", mode="stub"), _advisory("b", mode="stub")]
        self.assertEqual(self._round("ALL", 0), self._round("SEQ", 1))

    def test_vendor_complement_selects_what_a_sequential_round_does(self) -> None:
        # No loop-telemetry.json: the builder family is unknown, so selection falls back to
        # the first leaf and files the decorrelation note.
        self.cfg.reviewer = LeafConfig(mode="command", family="codex")
        self.cfg.advisory_selection = {"mode": "vendor-complement"}
        self.cfg.advisory_leaves = [_advisory("claude-lens", family="claude"),
                                    _advisory("codex-lens", family="codex")]
        sequential = self._round("SEQ", 1)
        self.assertIn("check-advisory-decorrelation.md", sequential)
        self.assertEqual(self._round("ALL", 0), sequential)


class LaneIdentity(CheckLeavesBase):
    """(d) A leaf on a worker thread resolves the caller's lane slot (worktree.path reads it)
    and runs in a copy of the caller's contextvars context."""

    def test_workers_carry_the_callers_slot_and_context(self) -> None:
        self._command_leaves("a", "b")
        setattr(self.cfg, "check_leaf_concurrency", 0)
        var: contextvars.ContextVar[str] = contextvars.ContextVar("pdca-test-run")
        for slot in (1, None):
            with self.subTest(slot=slot):
                d = self._bundle(f"LANE-{slot}")
                rec = _Leaves(d, _Rendezvous(3))
                rec.var = var
                token = var.set(f"run-{slot}")
                lane.set_current(slot)
                try:
                    with rec.patched():
                        self._advance(d)
                finally:
                    lane.set_current(None)
                    var.reset(token)
                main = threading.main_thread()
                self.assertTrue(all(t is not main for t in rec.threads.values()),
                                "width 0 must run the leaves on worker threads")
                self.assertEqual(rec.lanes, {"reviewer": slot, "a": slot, "b": slot})
                self.assertEqual(rec.context, dict.fromkeys(("reviewer", "a", "b"),
                                                            f"run-{slot}"))


class SharedState(CheckLeavesBase):
    """What a round's leaves share is settled on the driver's thread before any of them starts,
    so a leaf on a worker only reads it: the rubric snapshot every reviewer prompt reads
    (`rubric.load` checks for it, then writes it, with nothing between), and the run's
    memory-bound decision (`leaves._MEMORY_CAP_DECISION`, which a spawn checks and then
    fills)."""

    def test_every_leaf_finds_the_rubric_snapshot_already_filed(self) -> None:
        self._command_leaves("a", "b")
        setattr(self.cfg, "check_leaf_concurrency", 0)
        snapshot = self.d / rubric.SNAPSHOT
        self.assertFalse(snapshot.exists())
        found: dict[str, bool] = {}
        rec = _Leaves(self.d, lambda leaf_id: found.__setitem__(leaf_id, snapshot.exists()))
        with rec.patched():
            self._advance()
        main = threading.main_thread()
        self.assertTrue(all(t is not main for t in rec.threads.values()),
                        "width 0 must run the leaves on worker threads")
        self.assertEqual(found, dict.fromkeys(("reviewer", "a", "b"), True),
                         "a leaf started before the round's rubric snapshot was filed, so it "
                         "and its siblings could each read it while another wrote it")

    def test_the_memory_bound_is_decided_once_on_the_drivers_thread(self) -> None:
        argv = ["true"]
        self.cfg.reviewer = LeafConfig(mode="command", family="generic", argv=argv)
        self.cfg.advisory_leaves = [_advisory(i, family="generic", argv=argv)
                                    for i in ("a", "b")]
        self.cfg.leaf_memory_max = "1G"
        setattr(self.cfg, "check_leaf_concurrency", 0)
        leaves._MEMORY_CAP_DECISION.clear()
        self.addCleanup(leaves._MEMORY_CAP_DECISION.clear)
        probes: list[threading.Thread] = []
        ran_on: dict[str, threading.Thread] = {}

        def probe(bound: str) -> list[str]:  # stands in for the host probe (systemd-run)
            probes.append(threading.current_thread())
            return []  # this host cannot enforce the bound: every leaf spawns as it is

        def spawn(d: Path, leaf_id: str, leaf: LeafConfig, error_log: Path,
                  artifact: Path) -> None:
            """The real way a leaf reaches its child: the retry loop, then `_invoke`, which
            asks `_memory_cap_prefix` for the leaf's bound before it spawns."""
            ran_on[leaf_id] = threading.current_thread()
            sandbox = self.tmp / f"{d.name}-{leaf_id}-sandbox"
            sandbox.mkdir()
            if leaves._invoke_leaf_resilient(leaf, sandbox, "review the patch",
                                             error_log=error_log, cfg=self.cfg,
                                             label=f"Check {leaf_id}") is None:
                artifact.write_text(f"# {leaf_id}\n", encoding="utf-8")

        def review(d: Path, cfg: Config) -> None:
            spawn(d, "reviewer", cfg.reviewer, d / state.REVIEW_ERROR_LOG, d / "check-review.md")

        def advisory(d: Path, cfg: Config, leaf: LeafConfig, spec: dict, leaf_id: str) -> None:
            spawn(d, leaf_id, leaf, leaves.advisory_error_log(d, leaf_id),
                  leaves.advisory_artifact(d, leaf_id))

        with mock.patch.object(leaves, "_resolve_memory_cap", probe), \
                mock.patch.object(leaves, "_run_review_sandboxed", review), \
                mock.patch.object(leaves, "_run_advisory_sandboxed", advisory):
            self._advance()
        main = threading.main_thread()
        self.assertEqual(sorted(ran_on), ["a", "b", "reviewer"])
        self.assertTrue(all(t is not main for t in ran_on.values()),
                        "width 0 must run the leaves on worker threads")
        self.assertEqual(probes, [main], "the run's memory bound must be decided once, on the "
                         "driver's thread, before any leaf spawns — not by leaves racing to "
                         "decide it, where two probes can bound one leaf and not its sibling")
        for leaf_id in ("a", "b"):
            self.assertTrue(leaves.advisory_artifact(self.d, leaf_id).exists())
        self.assertTrue((self.d / "check-review.md").exists())


class Cancellation(CheckLeavesBase):
    """(e) A cancelled round: a leaf still running kills its whole process group and unwinds
    unsettled, a leaf still queued never starts, a leaf that finished keeps its artifact, the
    first exception propagates within seconds — and the next advance re-runs exactly the
    leaves that did not finish (#369).

    The legs where a sibling raises cancel the round from that sibling's worker. The Ctrl-C legs
    (SIGINT to the driver's own thread, as a terminal delivers it with `lanes = 1`) take the
    runner's interrupt arm on the waiting thread: once with the round in flight, and once while
    the runner is still starting its workers."""

    def _cancelled_by_a_raise(self, argv: list[str], prompt: str = "review the patch", *,
                              ready: Path | None = None,
                              exited: bool = False) -> tuple[_Spawns, float, str]:
        """`advance` from BUILT at width 0 with three leaves: the reviewer, which files its
        artifact at once; `boom`, which raises once `sleeper` is up (and its child has made
        ``ready``, when given, and has exited, when ``exited``), the reviewer is done and
        :data:`IN_FLIGHT_SECS` have passed; and `sleeper`, on the real path to its child
        (``argv``, fed ``prompt``). Returns the child's watcher, the seconds from boom's raise
        to advance's, and advance's stderr."""
        self._command_leaves("boom", "sleeper")  # boom first: run in order, it waits in vain
        setattr(self.cfg, "check_leaf_concurrency", 0)
        spawns = _Spawns(self, argv)
        reviewer_done = threading.Event()
        raised_at: list[float] = []

        def advisory(d: Path, cfg: Config, leaf: LeafConfig, spec: dict, leaf_id: str) -> None:
            if leaf_id == "sleeper":
                self._real_leaf(d, leaf_id, argv, prompt)
                return
            if not spawns.up.wait(RENDEZVOUS_SECS):
                raise RuntimeError("boom — but leaf 'sleeper' never started beside it")
            deadline = time.monotonic() + RENDEZVOUS_SECS
            while ready is not None and not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            # `returncode` is set once the sleeper's own wait has reaped its child: the leaf
            # is past its wait loop then, draining the child's pipes.
            while (exited and spawns.procs[0].returncode is None
                   and time.monotonic() < deadline):
                time.sleep(0.02)
            reviewer_done.wait(RENDEZVOUS_SECS)
            time.sleep(IN_FLIGHT_SECS)
            raised_at.append(time.monotonic())
            raise RuntimeError("boom")

        err = io.StringIO()
        with spawns.watching(), \
                mock.patch.object(leaves, "_run_review_sandboxed",
                                  self._review_at_once(reviewer_done)), \
                mock.patch.object(leaves, "_run_advisory_sandboxed", advisory), \
                contextlib.redirect_stderr(err), \
                self.assertRaises(RuntimeError) as raised:
            driver.advance(self.d, self.cfg)
        returned_at = time.monotonic()
        self.assertTrue(spawns.up.is_set(),
                        "leaf 'sleeper' never started beside 'boom': the Check leaves ran one "
                        "at a time")
        self.assertEqual(str(raised.exception), "boom", "the ORIGINAL exception must propagate")
        return spawns, returned_at - raised_at[0], err.getvalue()

    def _assert_cancelled(self, spawns: _Spawns, *advisory_ids: str,
                          holder: Path | None = None) -> None:
        """The sleeper's child is gone, and so is every member of its process group; it ran
        in a session of its own (a terminal's Ctrl-C reaches only the driver); no leaf's
        error log reads as SETTLED — a cancelled leaf is unfinished, not ran-and-failed; and
        the child's stderr pipe is closed. A pipe held by a process outside the group (its
        pid in ``holder``) is closed once that process is gone, so it is killed here first."""
        sleeper = spawns.procs[0]
        self.assertIsNotNone(sleeper.poll(), "the sleeper's process outlived the cancel")
        self.assertTrue(_group_gone(sleeper.pid),
                        "a member of the sleeper's process group outlived the cancel")
        self.assertEqual(spawns.sessions[sleeper.pid], sleeper.pid,
                         "the pooled `generic` child ran in the driver's session, where the "
                         "terminal's Ctrl-C would kill it into a settled failure")
        for log in [self.d / state.REVIEW_ERROR_LOG,
                    *(leaves.advisory_error_log(self.d, i) for i in advisory_ids)]:
            self.assertFalse(state.leaf_ran_and_failed(log),
                             f"{log.name} is SETTLED: a cancelled leaf read as ran-and-failed")
        pipe = sleeper.stderr
        self.assertIsNotNone(pipe, "the sleeper's stderr was not piped: nothing was tee'd")
        if holder is None:
            self.assertTrue(pipe.closed, "the cancelled leaf left its child's stderr pipe open")
            return
        _kill_pid_in(holder)
        deadline = time.monotonic() + 2.0
        while not pipe.closed and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(pipe.closed, "the cancelled leaf's stderr pipe stayed open after the "
                        "process outside its group let go of it")

    def _assert_resume_reruns(self, *unfinished: str) -> None:
        """The bundle is CHECKED; the next advance re-runs exactly ``unfinished``."""
        self.assertEqual(state.state(self.d), state.CHECKED)
        rec = _Leaves(self.d)
        with rec.patched():
            self._advance()
        self.assertEqual(sorted(rec.started), sorted(unfinished))
        for leaf_id in unfinished:
            if leaf_id != "reviewer":
                self.assertTrue(leaves.advisory_artifact(self.d, leaf_id).exists())

    def test_raise_cancels_the_real_sleeper_and_resume_reruns_only_the_unfinished(self):
        spawns, took, _err = self._cancelled_by_a_raise(SLEEPER_ARGV)
        self.assertLess(took, CANCEL_SECS,
                        "advance must re-raise within seconds, not wait out the 30 s sleeper")
        self._assert_cancelled(spawns, "boom", "sleeper")
        self._assert_resume_reruns("boom", "sleeper")

    def test_a_child_that_never_reads_its_prompt_cannot_hold_the_cancel(self) -> None:
        spawns, took, _err = self._cancelled_by_a_raise(SLEEPER_ARGV, BIG_PROMPT)
        self.assertLess(took, CANCEL_SECS,
                        "the prompt write to a child that never reads it held the cancel")
        self._assert_cancelled(spawns, "boom", "sleeper")

    def test_a_descendant_that_ignores_sigterm_is_swept(self) -> None:
        # The descendant ignores SIGTERM, then says so (`ready`), and holds the leaf's stderr
        # pipe for 30 s: killing the group's leader alone leaves that pipe — and the leaf's
        # reader on it — open.
        ready = self.tmp / "stubborn.ready"
        argv = ["sh", "-c", f"(trap '' TERM; : > '{ready}'; exec sleep 30) & exec sleep 30"]
        spawns, took, err = self._cancelled_by_a_raise(argv, ready=ready)
        self.assertTrue(ready.exists(), "the SIGTERM-proof descendant never got ready")
        self.assertLess(took, STUBBORN_SECS,
                        "a descendant that ignored SIGTERM held the leaf's pipe, and the round")
        self._assert_cancelled(spawns, "boom", "sleeper")
        swept = [line for line in err.splitlines() if "swept surviving processes" in line]
        self.assertEqual(len(swept), 1, err)
        self.assertTrue(swept[0].startswith("[sleeper] "), swept[0])

    def test_a_process_outside_the_group_cannot_hold_the_round(self) -> None:
        if shutil.which("setsid") is None:
            self.skipTest("needs setsid(1) for a descendant that leaves its process group")
        pidfile = self.tmp / "escapee.pid"
        self.addCleanup(_kill_pid_in, pidfile)
        # In a session of its own (it writes `pidfile` once there), so the group kill never
        # reaches it; it holds the leaf's stderr pipe for 30 s, the reader blocked on it — and
        # a pipe cannot be closed under a reader blocked in it. The leaf unwinds without that
        # reader, and the pipe is closed once the escapee lets the reader go.
        argv = ["sh", "-c", "setsid sh -c 'echo $$ > \"$0\"; exec sleep 30' "
                f"'{pidfile}' & exec sleep 30"]
        spawns, took, _err = self._cancelled_by_a_raise(argv, ready=pidfile)
        self.assertTrue(pidfile.exists(), "the descendant never left the leaf's group")
        self.assertLess(took, STUBBORN_SECS,
                        "a process outside the leaf's group held its pipe, and the round")
        self._assert_cancelled(spawns, "boom", "sleeper", holder=pidfile)

    def test_a_pipe_held_after_the_child_exited_cannot_hold_the_round(self) -> None:
        if shutil.which("setsid") is None:
            self.skipTest("needs setsid(1) for a descendant that leaves its process group")
        pidfile = self.tmp / "holder.pid"
        self.addCleanup(_kill_pid_in, pidfile)
        # The child starts a process in a session of its own, which holds the leaf's stderr
        # pipe for 30 s, and exits 0 once that process is up. The cancel then finds the leaf
        # past its wait loop, draining a pipe that no member of its group holds.
        argv = ["sh", "-c", "setsid sh -c 'echo $$ > \"$0\"; exec sleep 30' "
                f"'{pidfile}' & while [ ! -s '{pidfile}' ]; do sleep 0.02; done; exit 0"]
        spawns, took, _err = self._cancelled_by_a_raise(argv, ready=pidfile, exited=True)
        self.assertEqual(spawns.procs[0].returncode, 0,
                         "the sleeper's child had not exited when its round was cancelled")
        self.assertLess(took, STUBBORN_SECS,
                        "a process holding the exited child's pipe held the round")
        self._assert_cancelled(spawns, "boom", "sleeper", holder=pidfile)
        self._assert_resume_reruns("boom", "sleeper")

    def test_a_leaf_in_its_retry_backoff_unwinds_without_another_attempt(self) -> None:
        self._command_leaves("boom", "flaky")  # boom first: run in order, it waits in vain
        setattr(self.cfg, "check_leaf_concurrency", 0)
        attempts: list[float] = []
        failed_once = threading.Event()
        reviewer_done = threading.Event()
        raised_at: list[float] = []

        def transient_death(leaf: LeafConfig, workdir: Path, prompt: str, **kw) -> None:
            attempts.append(time.monotonic())
            failed_once.set()
            # Died before emitting any work: transient, so the loop backs off 4 s, then 8 s.
            raise leaves.LeafError(1, list(leaf.argv), produced=False)

        def advisory(d: Path, cfg: Config, leaf: LeafConfig, spec: dict, leaf_id: str) -> None:
            if leaf_id == "flaky":
                self._real_leaf(d, leaf_id, ["true"], "review the patch")
                return
            if not failed_once.wait(RENDEZVOUS_SECS):
                raise RuntimeError("boom — but leaf 'flaky' never started beside it")
            reviewer_done.wait(RENDEZVOUS_SECS)
            time.sleep(0.2)  # flaky is in its 4 s backoff now
            raised_at.append(time.monotonic())
            raise RuntimeError("boom")

        err = io.StringIO()
        with mock.patch.object(leaves, "_invoke", transient_death), \
                mock.patch.object(leaves, "_run_review_sandboxed",
                                  self._review_at_once(reviewer_done)), \
                mock.patch.object(leaves, "_run_advisory_sandboxed", advisory), \
                contextlib.redirect_stderr(err), \
                self.assertRaises(RuntimeError) as raised:
            driver.advance(self.d, self.cfg)
        returned_at = time.monotonic()
        self.assertTrue(failed_once.is_set(), "leaf 'flaky' never started beside 'boom': the "
                        "Check leaves ran one at a time")
        self.assertEqual(str(raised.exception), "boom")
        self.assertLess(returned_at - raised_at[0], 2.0,
                        "a leaf in its 4 s retry backoff must unwind on the cancel, not sleep "
                        "the backoff out")
        self.assertEqual(len(attempts), 1, "a cancelled leaf started another attempt")
        log = leaves.advisory_error_log(self.d, "flaky")
        self.assertIn("attempt 1", log.read_text(encoding="utf-8"),
                      "attempt 1's record (#540) must stay on disk for the post-mortem")
        self.assertFalse(state.leaf_ran_and_failed(log),
                         "flaky's error log is SETTLED: a cancelled leaf read as ran-and-failed")
        retries = [line for line in err.getvalue().splitlines() if "transient infra" in line]
        self.assertEqual(len(retries), 1, err.getvalue())
        self.assertTrue(retries[0].startswith("[flaky] leaves: "), retries[0])
        self._assert_resume_reruns("boom", "flaky")

    def test_a_leaf_still_queued_never_starts(self) -> None:
        # Width 2, three leaves: `b` (a stub, which would file its artifact at once) waits for
        # a free worker. The reviewer raises while `a` still runs, its own worker free first.
        self.cfg.reviewer = LeafConfig(mode="command", family="codex")
        self.cfg.advisory_leaves = [_advisory("a"), _advisory("b", mode="stub")]
        setattr(self.cfg, "check_leaf_concurrency", 2)
        a_running = threading.Event()
        reviewer_raised = threading.Event()

        def body(leaf_id: str) -> None:
            if leaf_id == "reviewer":
                if not a_running.wait(RENDEZVOUS_SECS):
                    raise RuntimeError("reviewer — but leaf 'a' never started beside it")
                reviewer_raised.set()
                raise RuntimeError("reviewer")
            a_running.set()
            reviewer_raised.wait(RENDEZVOUS_SECS)
            time.sleep(0.3)  # still running while the reviewer's worker looks for more work

        rec = _Leaves(self.d, body)
        with rec.patched(), self.assertRaises(RuntimeError) as raised:
            self._advance()
        self.assertTrue(a_running.is_set(), "leaf 'a' never started beside the reviewer: the "
                        "Check leaves ran one at a time")
        self.assertEqual(str(raised.exception), "reviewer")
        self.assertEqual(sorted(rec.started), ["a", "reviewer"])
        self.assertTrue(leaves.advisory_artifact(self.d, "a").exists(),
                        "leaf 'a' finished: its artifact stands")
        self.assertFalse(leaves.advisory_artifact(self.d, "b").exists(),
                         "leaf 'b' started after its round was cancelled")
        self._assert_resume_reruns("reviewer")  # and the stub `b`, which files its artifact
        self.assertTrue(leaves.advisory_artifact(self.d, "b").exists())

    def test_an_interrupted_round_files_no_selection_record_ahead_of_its_leaves(self) -> None:
        # vendor-complement's decorrelation note says the advisory leaf "ran same-vendor". A
        # round interrupted before that leaf started must not have filed it — at width 1, as
        # today, and at width 0 kept to one at a time by an interactive reviewer.
        for width in (1, 0):
            with self.subTest(width=width):
                d = self._bundle(f"NOTE-{width}")
                self.cfg.reviewer = LeafConfig(mode="command", family="codex", interactive=True)
                self.cfg.advisory_selection = {"mode": "vendor-complement"}
                self.cfg.advisory_leaves = [_advisory("claude-lens", family="claude"),
                                            _advisory("codex-lens", family="codex")]
                setattr(self.cfg, "check_leaf_concurrency", width)

                def body(leaf_id: str) -> None:
                    if leaf_id == "reviewer":
                        raise RuntimeError("interrupted")

                rec = _Leaves(d, body)
                with rec.patched(), self.assertRaises(RuntimeError):
                    self._advance(d)
                self.assertEqual(rec.started, ["reviewer"])
                self.assertFalse(leaves.advisory_artifact(d, "decorrelation").exists(),
                                 "the round claims an advisory review that never started")

    def test_a_round_cancelled_before_its_advisory_ran_files_no_selection_record(self) -> None:
        # vendor-complement falls back to a same-vendor leaf (no loop-telemetry.json: the
        # builder family is unknown), and its record says that leaf's review "ran same-vendor".
        # Here the picked leaf has started beside the reviewer, but is still on its way to its
        # child (a real one would be resolving its target) when the reviewer raises; it then
        # unwinds at the retry loop's check, before it spawns. It ran no review, so the round
        # must claim none — as a round run one at a time, whose reviewer raised first, claims
        # none — and a record an earlier round left (one Ctrl-C cut short at width 1, say)
        # goes as the leaf starts. The resumed round runs it, and files the record then.
        self.cfg.reviewer = LeafConfig(mode="command", family="codex")
        self.cfg.advisory_selection = {"mode": "vendor-complement"}
        self.cfg.advisory_leaves = [_advisory("claude-lens", family="claude"),
                                    _advisory("codex-lens", family="codex")]
        setattr(self.cfg, "check_leaf_concurrency", 0)
        note = leaves.advisory_artifact(self.d, "decorrelation")
        real_gates = gates.run_gates
        planted: list[bool] = []

        def gates_then_an_earlier_record(d: Path, cfg: Config, **kw: object) -> dict:
            # The earlier round's record is in the bundle as this round's leaves start. It
            # is put there once the gates have run: a gate run refuses a bundle that holds a
            # Check leaf's output but no check-gates.json (issue #909).
            rec = real_gates(d, cfg, **kw)
            note.write_text("# Advisory review — decorrelation\n\n- NEEDS-HUMAN — an "
                            "earlier round's: it ran same-vendor\n", encoding="utf-8")
            planted.append(True)
            return rec

        spawns = _Spawns(self, SLEEPER_ARGV)
        picked = threading.Event()
        ran_on: list[threading.Thread] = []

        def review(d: Path, cfg: Config) -> None:
            if not picked.wait(RENDEZVOUS_SECS):
                raise RuntimeError("boom — but the picked advisory leaf never started beside it")
            raise RuntimeError("boom")

        def advisory(d: Path, cfg: Config, leaf: LeafConfig, spec: dict, leaf_id: str) -> None:
            ran_on.append(threading.current_thread())
            current = getattr(progress, "current_cancel", None)  # looked up here: see above
            cancel = current() if current is not None else None
            picked.set()
            if cancel is not None:
                cancel.wait(RENDEZVOUS_SECS)  # the reviewer's raise cancels the round
            self._real_leaf(d, leaf_id, SLEEPER_ARGV, "review the patch")

        with spawns.watching(), \
                mock.patch.object(gates, "run_gates", gates_then_an_earlier_record), \
                mock.patch.object(leaves, "_run_review_sandboxed", review), \
                mock.patch.object(leaves, "_run_advisory_sandboxed", advisory), \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(RuntimeError) as raised:
            driver.advance(self.d, self.cfg)
        self.assertTrue(planted, "precondition: the gates ran and the earlier record was in")
        self.assertTrue(ran_on, "the picked leaf never started beside the reviewer: the Check "
                        "leaves ran one at a time")
        self.assertIsNot(ran_on[0], threading.main_thread())
        self.assertEqual(str(raised.exception), "boom")
        self.assertFalse(spawns.up.is_set(), "the cancelled leaf spawned its child")
        self.assertFalse(leaves.advisory_artifact(self.d, "claude-lens").exists())
        self.assertFalse(state.leaf_ran_and_failed(leaves.advisory_error_log(self.d,
                                                                             "claude-lens")))
        self.assertFalse(note.exists(), "the round claims a same-vendor review that never ran")
        self._assert_resume_reruns("claude-lens", "reviewer")
        self.assertIn("advisory reviewer 'claude-lens' could not be decorrelated",
                      note.read_text(encoding="utf-8"),
                      "the resumed round ran the review, so it files the selection's record")

    def test_a_pipe_thread_that_cannot_start_stops_the_child_before_its_attempt_settles(self):
        # Once the sleeper's child is spawned, its leaf starts a thread on each of the child's
        # pipes: the stderr reader, then the prompt writer. One that cannot start (the process
        # is out of threads, say) is a failure after the spawn like any other. The child — its
        # whole group, in a session of its own — is stopped and its pipes closed before the
        # failure goes on; only then does the retry loop settle the attempt, as it settles the
        # same failure at width 1. The leaf degrades; its siblings are untouched.
        real_start = threading.Thread.start
        for nth, pipe in ((1, "the stderr reader"), (2, "the prompt writer")):
            with self.subTest(pipe=pipe):
                d = self._bundle(f"PIPE-{nth}")
                self._command_leaves("sleeper")
                setattr(self.cfg, "check_leaf_concurrency", 0)
                spawner: list[threading.Thread] = []
                starts: list[threading.Thread] = []
                refused: list[threading.Thread] = []
                at_settle: list[tuple[int | None, bool]] = []

                def armed() -> None:  # on the thread that spawned the sleeper, right after
                    child = spawns.procs[0]

                    def kill() -> None:  # never needed once the child is stopped: a red leg's
                        with contextlib.suppress(OSError):  # bound
                            os.killpg(child.pid, signal.SIGKILL)

                    watchdog = threading.Timer(RENDEZVOUS_SECS, kill)
                    real_start(watchdog)
                    self.addCleanup(watchdog.cancel)
                    spawner.append(threading.current_thread())

                spawns = _Spawns(self, SLEEPER_ARGV, then=armed)

                def start(thread: threading.Thread, nth=nth, pipe=pipe) -> None:
                    if spawner and threading.current_thread() is spawner[0]:
                        starts.append(thread)
                        if len(starts) == nth:
                            refused.append(thread)
                            raise RuntimeError(f"can't start new thread ({pipe}, injected)")
                    real_start(thread)

                real_settled = state.settled_record

                def settled_record(records: str) -> str:
                    if spawns.procs and threading.current_thread() in spawner:
                        child = spawns.procs[0]
                        at_settle.append((child.poll(), progress._group_alive(child.pid)))
                    return real_settled(records)

                def advisory(d: Path, cfg: Config, leaf: LeafConfig, spec: dict,
                             leaf_id: str) -> None:
                    self._real_leaf(d, leaf_id, SLEEPER_ARGV, "review the patch")

                with spawns.watching(), mock.patch.object(threading.Thread, "start", start), \
                        mock.patch.object(state, "settled_record", settled_record), \
                        mock.patch.object(leaves, "_run_review_sandboxed",
                                          self._review_at_once(threading.Event())), \
                        mock.patch.object(leaves, "_run_advisory_sandboxed", advisory), \
                        contextlib.redirect_stderr(io.StringIO()):
                    driver.advance(d, self.cfg)
                self.assertTrue(spawns.up.is_set(), "the sleeper's child never spawned")
                self.assertIsNot(spawner[0], threading.main_thread(),
                                 "the sleeper ran on the driver's own thread: the Check leaves "
                                 "ran one at a time")
                self.assertTrue(refused, f"{pipe} of the sleeper's child was never started")
                self.assertEqual(len(at_settle), 1, "the sleeper's failed attempt never settled")
                returncode, group_alive = at_settle[0]
                self.assertIsNotNone(returncode, "the attempt settled with the sleeper's child "
                                     f"still running: {pipe} failed to start outside the "
                                     "handler that stops it")
                self.assertFalse(group_alive, "the attempt settled with a member of the "
                                 "sleeper's process group still running")
                log = leaves.advisory_error_log(d, "sleeper")
                self.assertTrue(state.leaf_ran_and_failed(log))
                self.assertIn(f"RuntimeError: can't start new thread ({pipe}, injected)",
                              log.read_text(encoding="utf-8"),
                              "the settled record must name the failure itself")
                child = spawns.procs[0]
                self.assertTrue(child.stdin.closed and child.stderr.closed,
                                "the stopped child's pipes were left open")
                self.assertEqual(state.state(d), state.CHECKED)
                self.assertTrue((d / "check-review.md").exists(), "the reviewer must run on")

    def test_ctrl_c_on_the_drivers_thread_cancels_the_round(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("SIGINT is taken on the main thread")
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        self._command_leaves("sleeper")
        setattr(self.cfg, "check_leaf_concurrency", 0)
        reviewer_done = threading.Event()
        pressed_at: list[float] = []

        def ctrl_c() -> None:  # in the thread that spawned the sleeper, once it is up
            reviewer_done.wait(RENDEZVOUS_SECS)
            pressed_at.append(time.monotonic())
            signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)

        spawns = _Spawns(self, SLEEPER_ARGV, then=ctrl_c)

        def advisory(d: Path, cfg: Config, leaf: LeafConfig, spec: dict, leaf_id: str) -> None:
            self._real_leaf(d, leaf_id, SLEEPER_ARGV, "review the patch")

        with spawns.watching(), \
                mock.patch.object(leaves, "_run_review_sandboxed",
                                  self._review_at_once(reviewer_done)), \
                mock.patch.object(leaves, "_run_advisory_sandboxed", advisory), \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(KeyboardInterrupt):
            driver.advance(self.d, self.cfg)
        returned_at = time.monotonic()
        self.assertTrue(spawns.up.is_set(), "leaf 'sleeper' never started")
        self.assertLess(returned_at - pressed_at[0], CANCEL_SECS,
                        "advance must re-raise Ctrl-C within seconds, not wait out the sleeper")
        self._assert_cancelled(spawns, "sleeper")
        self._assert_resume_reruns("sleeper")

    def test_ctrl_c_while_the_runner_starts_its_workers_waits_for_their_leaves(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("SIGINT is taken on the main thread")
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        # The reviewer is the round's first leaf, so the first worker takes it: a real sleeper.
        self._command_leaves("later")
        setattr(self.cfg, "check_leaf_concurrency", 0)
        spawns = _Spawns(self, SLEEPER_ARGV)
        real_start = threading.Thread.start
        pressed_at: list[float] = []
        on_drivers_thread = threading.Event()

        def start(thread: threading.Thread) -> None:
            real_start(thread)
            if (pressed_at or not thread.name.startswith("pdca-check-")
                    or threading.current_thread() is not threading.main_thread()):
                return
            # The runner's first worker is up, and its leaf's child spawned. Ctrl-C lands on
            # the driver's thread now: inside the runner's start of that worker, before it
            # starts the next one or does anything else.
            spawns.up.wait(RENDEZVOUS_SECS)
            pressed_at.append(time.monotonic())
            signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
            deadline = time.monotonic() + RENDEZVOUS_SECS
            while time.monotonic() < deadline:
                time.sleep(0.01)  # the handler raises KeyboardInterrupt in here

        def review(d: Path, cfg: Config) -> None:
            if threading.current_thread() is threading.main_thread():
                on_drivers_thread.set()  # no worker: one leaf after another, nothing to start
                (d / "check-review.md").write_text("# reviewer\n", encoding="utf-8")
                return
            self._real_leaf(d, "reviewer", SLEEPER_ARGV, "review the patch")

        interrupted = False
        try:
            with spawns.watching(), mock.patch.object(threading.Thread, "start", start), \
                    mock.patch.object(leaves, "_run_review_sandboxed", review), \
                    mock.patch.object(leaves, "_run_advisory_sandboxed",
                                      _Leaves(self.d).advisory), \
                    contextlib.redirect_stderr(io.StringIO()):
                driver.advance(self.d, self.cfg)
        except KeyboardInterrupt:
            interrupted = True
        returned_at = time.monotonic()
        self.assertFalse(on_drivers_thread.is_set(), "the reviewer ran on the driver's own "
                         "thread: the Check leaves ran one at a time, with no worker to start")
        self.assertTrue(interrupted, "Ctrl-C never reached advance")
        self.assertTrue(spawns.up.is_set(), "the reviewer's sleeper never started")
        self.assertLess(returned_at - pressed_at[0], CANCEL_SECS,
                        "advance must re-raise Ctrl-C within seconds, not wait out the sleeper")
        self._assert_cancelled(spawns, "later")
        self.assertFalse(leaves.advisory_artifact(self.d, "later").exists(),
                         "leaf 'later' started after its round was cancelled")
        self._assert_resume_reruns("reviewer", "later")


class CancelScope(unittest.TestCase):
    """The cancel point `progress.run_with_heartbeat` keeps before it spawns: a leaf whose
    round is already cancelled spawns nothing. Its API is looked up here, when the test runs
    (see the module docstring)."""

    def _api(self, name: str):
        found = getattr(progress, name, None)
        if found is None:
            self.fail(f"progress.{name} is missing: no cancel scope for a pooled Check leaf")
        return found

    def test_a_cancelled_leaf_spawns_nothing(self) -> None:
        cancel_scope, cancelled = self._api("cancel_scope"), self._api("Cancelled")
        event = threading.Event()
        event.set()
        with mock.patch.object(progress.subprocess, "Popen",
                               side_effect=AssertionError("spawned after the cancel")), \
                cancel_scope(event, prefix="[x] "), self.assertRaises(cancelled):
            progress.run_with_heartbeat(["sh", "-c", "exit 0"], input_text="prompt",
                                        tee_stderr=True, label="x")


class PromptDelivery(CheckLeavesBase):
    """A pooled leaf hands its prompt to its child from a thread of its own, so a child that
    never reads it cannot hold a cancel (`Cancellation`). Through the real path, the child
    still reads the whole prompt and then its end; and a write that fails fails the attempt,
    at width 0 as at width 1, rather than leave the child with part of its prompt, or none —
    whether the child still waits for the rest or has exited by then."""

    def _round(self, d: Path, argv: list[str], prompt: str, width: int, *,
               held_writer: list[tuple[subprocess.Popen, int | None]] | None = None,
               ) -> tuple[list[threading.Thread], bool, list[int | None]]:
        """`advance` from BUILT with the reviewer, filed at once, and `reader`, on the real path
        to its child ``argv``, fed ``prompt``. Returns the threads `reader` ran on; whether its
        child was still running after :data:`RENDEZVOUS_SECS` — waiting for the rest of a
        prompt that never came — and so was killed, which ends the leg instead of hanging it;
        and, for each attempt that settled, the child's return code as it settled (``None``:
        still running).

        With ``held_writer``, a pooled leaf's prompt writer (`progress._feed_stdin`, looked up
        when the test runs) starts writing only once the leaf's own wait has reaped the child,
        so a write that fails fails after the wait is over. The child, with its return code
        as the writer went on, is appended to ``held_writer``."""
        self._command_leaves("reader")
        setattr(self.cfg, "check_leaf_concurrency", width)
        ran_on: list[threading.Thread] = []
        killed: list[int] = []
        at_settle: list[int | None] = []
        real_settled = state.settled_record
        real_start = threading.Thread.start

        def settled_record(records: str) -> str:
            at_settle.append(spawns.procs[-1].poll() if spawns.procs else None)
            return real_settled(records)

        def start(thread: threading.Thread) -> None:
            writer = getattr(progress, "_feed_stdin", None)
            if (held_writer is not None and writer is not None and spawns.procs
                    and getattr(thread, "_target", None) is writer):
                child, write = spawns.procs[-1], thread.run

                def write_once_reaped() -> None:
                    deadline = time.monotonic() + RENDEZVOUS_SECS
                    while child.returncode is None and time.monotonic() < deadline:
                        time.sleep(0.01)
                    held_writer.append((child, child.returncode))
                    write()

                thread.run = write_once_reaped
            real_start(thread)

        def armed() -> None:
            child = spawns.procs[-1]

            def kill() -> None:
                if child.poll() is None:
                    killed.append(child.pid)
                    child.kill()

            watchdog = threading.Timer(RENDEZVOUS_SECS, kill)
            watchdog.start()
            self.addCleanup(watchdog.cancel)

        spawns = _Spawns(self, argv, then=armed)

        def advisory(d: Path, cfg: Config, leaf: LeafConfig, spec: dict, leaf_id: str) -> None:
            ran_on.append(threading.current_thread())
            self._real_leaf(d, leaf_id, argv, prompt)

        with spawns.watching(), mock.patch.object(state, "settled_record", settled_record), \
                mock.patch.object(threading.Thread, "start", start), \
                mock.patch.object(leaves, "_run_review_sandboxed",
                                  self._review_at_once(threading.Event())), \
                mock.patch.object(leaves, "_run_advisory_sandboxed", advisory), \
                contextlib.redirect_stderr(io.StringIO()):
            driver.advance(d, self.cfg)
        self.assertTrue(spawns.up.is_set(), "the reader's child never spawned")
        self.assertEqual(len(ran_on), 1)
        return ran_on, bool(killed), at_settle

    def test_the_child_reads_the_whole_prompt_and_then_its_end(self) -> None:
        out = self.tmp / "prompt.read"
        # `cat` reads to EOF: it ends only once the writer has written all of the prompt (far
        # beyond a pipe's buffer) and closed the pipe.
        ran_on, killed, _settled = self._round(self.d, ["sh", "-c", 'exec cat > "$0"', str(out)],
                                               BIG_PROMPT, 0)
        self.assertIsNot(ran_on[0], threading.main_thread(),
                         "the reader ran on the driver's own thread: the Check leaves ran one "
                         "at a time, and its prompt never went through the pooled writer")
        self.assertFalse(killed, "the reader's child never saw the end of its prompt")
        self.assertTrue(leaves.advisory_artifact(self.d, "reader").exists())
        got = out.read_text(encoding="utf-8")
        self.assertTrue(got == BIG_PROMPT,
                        f"the child read {len(got)} of its prompt's {len(BIG_PROMPT)} characters")

    def test_a_prompt_the_pipe_cannot_carry_fails_the_attempt_at_either_width(self) -> None:
        # At width 1 the reader's `generic` child has no session of its own and the prompt is
        # written inline; at width 0 its own thread writes it. Either way the failed write
        # stops the child before the attempt settles — the same outcome, however scheduled.
        prompt = "review the patch \ud800\n"  # a lone surrogate: no encoding carries it
        for width in (1, 0):
            with self.subTest(width=width):
                d = self._bundle(f"UNFED-{width}")
                out = self.tmp / f"unfed-{width}.read"
                ran_on, killed, at_settle = self._round(
                    d, ["sh", "-c", 'exec cat > "$0"', str(out)], prompt, width)
                self.assertEqual(ran_on[0] is threading.main_thread(), width == 1,
                                 "width 1 runs the reader on the driver's own thread, width 0 "
                                 "on a worker")
                self.assertFalse(killed, "the leaf waited on a child that was waiting for the "
                                 "rest of a prompt its writer had given up on")
                self.assertEqual(len(at_settle), 1, "the reader's failed attempt never settled")
                self.assertIsNotNone(at_settle[0], "the attempt settled with the reader's child "
                                     "still running, waiting for a prompt that never came")
                log = leaves.advisory_error_log(d, "reader")
                self.assertTrue(state.leaf_ran_and_failed(log), "the prompt was never written, "
                                "yet the leaf did not fail")
                self.assertIn("UnicodeEncodeError", log.read_text(encoding="utf-8"))
                self.assertFalse(leaves.advisory_artifact(d, "reader").exists(),
                                 "the leaf filed the work of a child that never got its prompt")
                self.assertEqual(out.read_text(encoding="utf-8") if out.exists() else "", "",
                                 "the child read part of a prompt that was never written")

    def test_a_prompt_write_that_fails_once_the_child_exited_still_fails_the_attempt(self):
        # The child exits 0 without reading its stdin. At width 0 its leaf's prompt writer gets
        # going only once the leaf's own wait has reaped that child, so the write fails after
        # the wait is over; at width 1 the inline write fails before the wait begins. Either
        # way the child never got its prompt, so its exit 0 is no work of its own: the attempt
        # fails, as it does for a child still waiting on the rest.
        prompt = "review the patch \ud800\n"  # a lone surrogate: no encoding carries it
        for width in (1, 0):
            with self.subTest(width=width):
                d = self._bundle(f"EXITED-{width}")
                held: list[tuple[subprocess.Popen, int | None]] = []
                ran_on, killed, at_settle = self._round(d, ["sh", "-c", "exit 0"], prompt,
                                                        width, held_writer=held)
                self.assertEqual(ran_on[0] is threading.main_thread(), width == 1,
                                 "width 1 runs the reader on the driver's own thread, width 0 "
                                 "on a worker")
                self.assertEqual([code for _child, code in held], [0] if width == 0 else [],
                                 "width 0's prompt writer must go on only once the child has "
                                 "exited 0, unread; width 1 writes the prompt inline")
                self.assertFalse(killed, "the reader's child, which reads nothing, was killed")
                self.assertEqual(len(at_settle), 1, "the reader's attempt never settled: a "
                                 "prompt that was never written read as a success")
                self.assertIsNotNone(at_settle[0])
                log = leaves.advisory_error_log(d, "reader")
                self.assertTrue(state.leaf_ran_and_failed(log), "the prompt was never written, "
                                "yet the leaf did not fail")
                self.assertIn("UnicodeEncodeError", log.read_text(encoding="utf-8"))
                self.assertFalse(leaves.advisory_artifact(d, "reader").exists(),
                                 "the leaf filed the work of a child that never got its prompt")
                for child, _code in held:
                    self.assertTrue(child.stdin.closed,
                                    "the leaf left the exited child's stdin open")


class OutputPrefix(CheckLeavesBase):
    """(f) At width > 1 a leaf's tee'd stderr and heartbeat lines start with `[<leaf-id>] `;
    at width 1 they are what they were. The heartbeat keeps its `interval` at width > 1 too,
    though the wait there wakes every second to look for a cancel."""

    def _reviewer_output(self, width: int, sleep: str = "1.5",
                         interval: int = 1) -> tuple[str, list[str], tuple]:
        self._command_leaves("quiet")
        setattr(self.cfg, "check_leaf_concurrency", width)
        seen: dict[str, object] = {}

        def review(d: Path, cfg: Config) -> None:
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                seen["result"] = progress.run_with_heartbeat(
                    ["sh", "-c", f"echo x >&2; sleep {sleep}"], tee_stderr=True,
                    interval=interval, label="Check review")
            seen["stderr"] = buf.getvalue()
            (d / "check-review.md").write_text("# reviewer\n", encoding="utf-8")

        rec = _Leaves(self.d)
        with mock.patch.object(leaves, "_run_review_sandboxed", review), \
                mock.patch.object(leaves, "_run_advisory_sandboxed", rec.advisory):
            self._advance()
        lines = str(seen["stderr"]).splitlines(keepends=True)
        tee = "".join(line for line in lines if "still working" not in line)
        beats = [line for line in lines if "still working" in line]
        self.assertTrue(beats, f"no heartbeat line in {seen['stderr']!r}")
        return tee, beats, seen["result"]

    def test_width_above_one_prefixes_each_line_with_the_leaf_id(self) -> None:
        tee, beats, result = self._reviewer_output(0)
        self.assertEqual(tee, "[reviewer] x\n")
        for beat in beats:
            self.assertTrue(beat.startswith("[reviewer] "), beat)
        self.assertEqual(result[:2], (0, "x\n"), "the error-log tail stays unprefixed")

    def test_width_one_output_is_unchanged(self) -> None:
        tee, beats, result = self._reviewer_output(1)
        self.assertEqual(tee, "x\n")
        for beat in beats:
            self.assertFalse(beat.startswith("["), beat)
        self.assertEqual(result[:2], (0, "x\n"))

    def test_width_above_one_keeps_the_heartbeat_at_its_interval(self) -> None:
        # A 3 s child at a 2 s interval beats once, at 2 s. A beat on every 1 s wake would
        # beat at 1 s and 2 s — and run the status probe and the memory sampler with it.
        _tee, beats, result = self._reviewer_output(0, sleep="3", interval=2)
        self.assertEqual(result[0], 0)
        self.assertEqual(len(beats), 1, f"want one heartbeat in 3 s at a 2 s interval: {beats}")


class MemoryBudget(unittest.TestCase):
    """(g) `pdca doctor` budgets the concurrent leaves' memory bounds against host RAM, for the
    widest round the setup can run (a resumed one included) — and prints no such row at all
    for a setup whose every round runs one leaf at a time, by the runner's own rule.
    Host-independent: the bounds are absurdly large or tiny, or shares of RAM, and the host
    probe is the patched `leaves._resolve_memory_cap` seam (non-empty: enforceable; `[]`: this
    host cannot enforce it). A `%` bound, `infinity` and an unreadable /proc/meminfo each
    have a leg of their own."""

    WRAPPER = ["systemd-run", "--user", "--scope", "--"]

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        leaves._MEMORY_CAP_DECISION.clear()
        self.addCleanup(leaves._MEMORY_CAP_DECISION.clear)

    @staticmethod
    def _leaf(leaf_id: str | None, **extra) -> dict:
        return _advisory(leaf_id, family="generic", argv=["true"], **extra)

    def _cfg(self, width, bound: str, *, advisory: list[dict] | None = None,
             reviewer: LeafConfig | None = None) -> Config:
        cfg = _stub_config(self.tmp)
        cfg.reviewer = reviewer or LeafConfig(mode="command", family="generic", argv=["true"])
        cfg.advisory_leaves = (advisory if advisory is not None
                               else [self._leaf("a"), self._leaf("b")])
        cfg.leaf_memory_max = bound
        setattr(cfg, "check_leaf_concurrency", width)
        return cfg

    def _rows(self, cfg: Config, wrapper: list[str] = WRAPPER) -> list[str]:
        leaves._MEMORY_CAP_DECISION.clear()
        out = io.StringIO()
        with mock.patch.object(leaves, "_resolve_memory_cap", return_value=list(wrapper)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            doctor.run(cfg)
        return [line for line in out.getvalue().splitlines()
                if "check_leaf_concurrency" in line]

    def _one(self, rows: list[str], status: str) -> str:
        self.assertEqual(len(rows), 1, f"want one check_leaf_concurrency row, got {rows}")
        self.assertTrue(rows[0].startswith(status), rows[0])
        return rows[0]

    def test_bounds_above_ram_warn(self) -> None:
        row = self._one(self._rows(self._cfg(0, "1000T")), doctor.WARN)
        self.assertIn("3 at once", row)
        self.assertIn("lanes", row)
        self.assertIn("memory_max", row)

    @unittest.skipUnless(Path("/proc/meminfo").is_file(), "host RAM is read from /proc/meminfo")
    def test_bounds_that_fit_are_ok(self) -> None:
        self._one(self._rows(self._cfg(0, "1K")), doctor.OK)

    def test_a_concurrent_leaf_without_a_bound_warns(self) -> None:
        cfg = self._cfg(0, "1K", advisory=[self._leaf("a"), self._leaf("b", memory_max="off")])
        row = self._one(self._rows(cfg), doctor.WARN)
        self.assertIn("nothing bounds the concurrent total", row)

    def test_a_bound_the_host_cannot_enforce_warns(self) -> None:
        row = self._one(self._rows(self._cfg(0, "1K"), []), doctor.WARN)
        self.assertIn("systemd-run --user --scope", row)

    def test_one_leaf_at_a_time_prints_no_row(self) -> None:
        for why, cfg in (
                ("width 1", self._cfg(1, "1000T")),
                ("the reviewer alone", self._cfg(0, "1000T", advisory=[])),
                ("an interactive reviewer", self._cfg(0, "1000T", reviewer=LeafConfig(
                    mode="command", family="generic", argv=["true"], interactive=True))),
                ("two leaves every round runs with one id",
                 self._cfg(0, "1000T", advisory=[self._leaf("dup"), self._leaf("dup")])),
                ("two leaves every round runs with no id",
                 self._cfg(0, "1000T", advisory=[self._leaf(None), self._leaf(None)]))):
            with self.subTest(why=why):
                self.assertEqual(self._rows(cfg), [])

    def test_conditional_leaves_with_one_id_count_once(self) -> None:
        # No bundle, so no `when` applied: a round may select either one alone, which then runs
        # beside the reviewer, or both, which run one at a time — never together, so the pair
        # counts as one leaf beside the reviewer. One of them unconditional is the same.
        bug, feature = ({"field": "Kind", "substring": "bug"},
                        {"field": "Kind", "substring": "feature"})
        for second in (self._leaf("dup", when=feature), self._leaf("dup")):
            with self.subTest(second=second):
                cfg = self._cfg(0, "1000T", advisory=[self._leaf("dup", when=bug), second])
                self.assertIn("2 at once", self._one(self._rows(cfg), doctor.WARN))

    @unittest.skipUnless(Path("/proc/meminfo").is_file(), "host RAM is read from /proc/meminfo")
    def test_a_leaf_never_selected_without_another_of_its_id_is_not_budgeted(self) -> None:
        # The leaf with no bound never runs beside another leaf: every brief its `when` matches
        # also selects the bounded leaf with its id — one with no `when`, or one looking in
        # the same field (named in any case) for part of what it looks for — and that round
        # runs one leaf at a time (`Width`). So the reviewer and the bounded leaf are the
        # widest round there is, and they fit.
        off = {"memory_max": "off"}
        for why, bounded, unbounded in (
                ("an unconditional leaf with its id", self._leaf("x"),
                 self._leaf("x", when={"field": "Kind", "substring": "bug"}, **off)),
                ("a leaf with its id looking for part of what it looks for",
                 self._leaf("x", when={"field": "Kind", "substring": "bug"}),
                 self._leaf("x", when={"field": "kind", "substring": "bugfix"}, **off))):
            with self.subTest(why=why):
                cfg = self._cfg(0, "1K", advisory=[bounded, unbounded])
                self.assertIn("2 at once", self._one(self._rows(cfg), doctor.OK))
        # Two leaves with one id and one `when` are always selected together: neither ever
        # runs beside the reviewer, so no round fans out at all.
        same = {"field": "Kind", "substring": "bug"}
        cfg = self._cfg(0, "1000T", advisory=[self._leaf("x", when=same),
                                              self._leaf("x", when=dict(same), **off)])
        self.assertEqual(self._rows(cfg), [])

    def test_a_shared_id_does_not_hide_what_a_resumed_round_runs_together(self) -> None:
        # Ids dup, dup, x, y: every round that is due `dup` runs one leaf at a time, but a
        # resumed one that finds it done runs x and y together (Width, above). So the budget
        # counts the reviewer, x and y; it leaves out only `dup`, which never runs beside them.
        cfg = self._cfg(0, "1000T", advisory=[self._leaf("dup"), self._leaf("dup"),
                                              self._leaf("x"), self._leaf("y")])
        self.assertIn("3 at once", self._one(self._rows(cfg), doctor.WARN))

    @unittest.skipUnless(Path("/proc/meminfo").is_file(), "host RAM is read from /proc/meminfo")
    def test_percent_bounds_are_shares_of_host_ram(self) -> None:
        # Three leaves at once: 3 × 60% of RAM always exceeds RAM, and 3 × 1% never does.
        row = self._one(self._rows(self._cfg(0, "60%")), doctor.WARN)
        self.assertIn("3 at once", row)
        self.assertIn("GiB RAM", row)
        self._one(self._rows(self._cfg(0, "1%")), doctor.OK)

    def test_an_infinity_bound_is_no_bound(self) -> None:
        cfg = self._cfg(0, "1K", advisory=[self._leaf("a"),
                                           self._leaf("b", memory_max="infinity")])
        row = self._one(self._rows(cfg), doctor.WARN)
        self.assertIn("nothing bounds the concurrent total", row)

    def test_unknown_host_ram_warns(self) -> None:
        # No /proc/meminfo (`create`: the red leg has no such attribute, and no row either).
        with mock.patch.object(doctor, "_MEMINFO", self.tmp / "no-meminfo", create=True):
            row = self._one(self._rows(self._cfg(0, "1K")), doctor.WARN)
        self.assertIn("host RAM is unknown", row)

    def test_vendor_complement_counts_one_advisory_leaf(self) -> None:
        cfg = self._cfg(0, "1000T", advisory=[self._leaf("a"), self._leaf("b"),
                                              self._leaf("c")])
        cfg.advisory_selection = {"mode": "vendor-complement"}
        self.assertIn("2 at once", self._one(self._rows(cfg), doctor.WARN))


class KnobParsing(unittest.TestCase):
    """`Config.load`: exactly a TOML integer >= 0 that is not a boolean, or "all" (= 0).
    Anything else is one stderr note and 1; absent is 1 and says nothing."""

    def _load(self, line: str) -> tuple[object, str]:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "pdca.toml").write_text(
            '[project]\ndefault_branch = "main"\n[driver]\n' + line, encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cfg = Config.load(tmp)
        return getattr(cfg, "check_leaf_concurrency", None), err.getvalue()

    def test_accepted_values(self) -> None:
        for line, want in (("", 1), ("check_leaf_concurrency = 1\n", 1),
                           ("check_leaf_concurrency = 0\n", 0),
                           ("check_leaf_concurrency = 3\n", 3),
                           ('check_leaf_concurrency = "all"\n', 0)):
            with self.subTest(line=line):
                got, err = self._load(line)
                self.assertEqual(got, want)
                self.assertNotIn("check_leaf_concurrency", err)

    def test_refused_values_read_as_one_with_a_note(self) -> None:
        for raw in ("-1", "1.5", "true", "false", '"2"', '"ALL"'):
            with self.subTest(raw=raw):
                got, err = self._load(f"check_leaf_concurrency = {raw}\n")
                self.assertEqual(got, 1)
                self.assertEqual(err.count("check_leaf_concurrency"), 1, err)


if __name__ == "__main__":
    unittest.main()
