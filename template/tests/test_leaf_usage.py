"""Token usage per leaf attempt lands in ``<bundle>/usage.jsonl`` (issue #1207; stdlib unittest).

`UsageTest` runs one leaf on a scripted stream. `BesideTheDriversComparisons` runs the real CLI:
the driver's own row must not read as a leaf's change to the bundle, and a leaf's must not stand.

Run from the template root:  PYTHONPATH=src python -m unittest tests.test_leaf_usage
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pdca_harness import driver, leaves, state, unfinished, usage  # noqa: E402
from pdca_harness.config import Config, LeafConfig  # noqa: E402
from tests.test_unfinished_do import RUN, SIZES, _DoCase  # noqa: E402
from tests.test_unfinished_gate_run import BUILDS, FORGED, _plants  # noqa: E402

CLAUDE_RESULT = {
    "type": "result",
    "usage": {"input_tokens": 1, "output_tokens": 2},
    "modelUsage": {
        "claude-a": {"inputTokens": 4, "cacheReadInputTokens": 100,
                     "cacheCreationInputTokens": 10, "outputTokens": 20},
        "claude-b": {"inputTokens": 1, "cacheReadInputTokens": 5,
                     "cacheCreationInputTokens": 0, "outputTokens": 2},
    },
}


def _leaf(events: list[dict], rc: int = 0) -> LeafConfig:
    """A claude-family leaf whose process prints ``events`` and exits ``rc``."""
    script = (f"import sys; sys.stdin.read(); print({chr(10).join(map(json.dumps, events))!r});"
              f" sys.exit({rc})")
    return LeafConfig(mode="command", family="claude", interactive=False,
                      argv=[sys.executable, "-c", script])


class UsageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)

    def rows(self) -> list[dict]:
        return [json.loads(line)
                for line in (self.d / usage.USAGE_LOG).read_text().splitlines()]

    def run_leaf(self, leaf: LeafConfig):
        return leaves._invoke_leaf_resilient(
            leaf, self.d, "task", error_log=self.d / "check-review.error.log",
            attempts=1, stream_json=True)

    def test_claude_result_is_summed_over_its_models(self):
        self.assertIsNone(self.run_leaf(_leaf([CLAUDE_RESULT])))
        [row] = self.rows()
        self.assertEqual(
            (row["leaf"], row["round"], row["attempt"], row["ok"], row["measured"]),
            ("check-review", 1, 1, True, True))
        self.assertEqual(
            [row[k] for k in usage._FIELDS], [5, 105, 10, 22])
        self.assertEqual(row["model"], "claude-a,claude-b")

    def test_rows_accumulate_across_rounds(self):
        self.run_leaf(_leaf([CLAUDE_RESULT]))
        (self.d / "iteration-v1").mkdir()
        self.run_leaf(_leaf([CLAUDE_RESULT]))
        self.assertEqual([r["round"] for r in self.rows()], [1, 2])

    def test_no_report_is_not_measured_never_zero(self):
        self.assertIsNotNone(self.run_leaf(_leaf([{"type": "assistant"}], rc=1)))
        [row] = self.rows()
        self.assertEqual((row["ok"], row["measured"]), (False, False))
        self.assertEqual([row[k] for k in usage._FIELDS], [None] * 4)

    def test_codex_turns_add_up_and_cached_input_is_split_out(self):
        c = usage.Collector()
        for _ in range(2):
            c({"type": "turn.completed", "usage": {
                "input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 7}})
        self.assertEqual(c.counts, {"input_tokens": 40, "cache_read_tokens": 160,
                                    "cache_write_tokens": None, "output_tokens": 14})

    def test_deferred_log_writes_only_on_flush(self):
        log = usage.Log(self.d, "build", deferred=True)
        leaves._invoke(_leaf([CLAUDE_RESULT]), self.d, "task", stream_json=True,
                       usage_log=log)
        self.assertFalse((self.d / usage.USAGE_LOG).exists())
        log.flush()
        self.assertEqual([r["leaf"] for r in self.rows()], ["build"])

    def test_a_linked_log_is_not_followed_and_does_not_fail_the_leaf(self):
        target = self.d / "elsewhere"
        target.write_text("")
        (self.d / usage.USAGE_LOG).symlink_to(target)
        self.assertIsNone(self.run_leaf(_leaf([CLAUDE_RESULT])))
        self.assertEqual(target.read_text(), "")

    def test_an_argv_pinned_model_is_the_one_recorded(self):
        # The spawn runs the argv's model, not the leaf's `model` key, so the row
        # must name it when the stream reports no per-model usage.
        leaf = _leaf([{"type": "result", "usage": {"input_tokens": 1, "output_tokens": 2}}])
        leaf.model = "configured-model"
        leaf.argv = [*leaf.argv, "--model", "argv-model"]
        self.assertIsNone(self.run_leaf(leaf))
        [row] = self.rows()
        self.assertEqual(row["model"], "argv-model")

    def test_a_joined_argv_pin_is_neither_overridden_nor_misnamed(self):
        # `--model=argv-model` pins the model as `--model argv-model` does: the configured
        # model is not appended after it, and the row names the one that ran.
        leaf = _leaf([{"type": "result", "usage": {"input_tokens": 1, "output_tokens": 2}}])
        leaf.model = "configured-model"
        leaf.argv = [*leaf.argv, "--model=argv-model"]
        profile = leaves.families.resolve("claude")
        self.assertNotIn("--model", leaves._mapped_argv(leaf, profile, leaf.argv))
        self.assertIsNone(self.run_leaf(leaf))
        [row] = self.rows()
        self.assertEqual(row["model"], "argv-model")

    def test_an_interrupted_attempt_keeps_its_row(self):
        # Ctrl-C during the run still records the usage reported so far.
        def interrupted(*_a, on_event=None, **_kw):
            on_event(CLAUDE_RESULT)
            raise KeyboardInterrupt
        with mock.patch.object(leaves.progress, "run_with_heartbeat", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.run_leaf(_leaf([]))
        [row] = self.rows()
        self.assertEqual((row["ok"], row["measured"]), (False, True))
        self.assertEqual([row[k] for k in usage._FIELDS], [5, 105, 10, 22])

    def test_an_interrupted_deferred_log_still_flushes_its_row(self):
        def interrupted(*_a, **_kw):
            raise KeyboardInterrupt
        log = usage.Log(self.d, "build", deferred=True)
        with mock.patch.object(leaves.progress, "run_with_heartbeat", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                leaves._invoke(_leaf([]), self.d, "task", stream_json=True, usage_log=log)
        log.flush()
        [row] = self.rows()
        self.assertEqual((row["leaf"], row["ok"], row["measured"]), ("build", False, False))

    def test_a_count_the_vendor_leaves_out_is_null_not_zero(self):
        c = usage.Collector()
        c({"type": "result", "usage": {"input_tokens": 3, "output_tokens": 2}})
        self.assertEqual([c.counts[k] for k in usage._FIELDS], [3, None, None, 2])
        c = usage.Collector()
        c({"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}})
        # Its input count includes the cached part, which it does not tell here.
        self.assertEqual([c.counts[k] for k in usage._FIELDS], [None, None, None, 2])

    def test_a_report_of_zeros_or_garbage_is_not_measured(self):
        for ev in ({"type": "result", "usage": {"input_tokens": 0, "output_tokens": 0}},
                   {"type": "result", "modelUsage": {"m": "x"}, "usage": None},
                   {"type": "result", "usage": {"input_tokens": "7", "output_tokens": True}},
                   {"type": "turn.completed", "usage": [1]}):
            with self.subTest(ev=ev):
                c = usage.Collector()
                c(ev)
                self.assertIsNone(c.counts)

    def test_every_attempt_has_its_row(self):
        # The first dies before any work (transient), the second delivers.
        mark = self.d / "once"
        script = (f"import os, sys; sys.stdin.read(); p = {str(mark)!r}\n"
                  "if not os.path.exists(p): open(p, 'w').close(); sys.exit(1)\n"
                  f"print({json.dumps(CLAUDE_RESULT)!r})")
        leaf = LeafConfig(mode="command", family="claude", interactive=False,
                          argv=[sys.executable, "-c", script])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(leaves._invoke_leaf_resilient(
                leaf, self.d, "task", error_log=self.d / "check-review.error.log",
                attempts=2, backoff=0, stream_json=True))
        self.assertEqual([(r["attempt"], r["ok"], r["measured"]) for r in self.rows()],
                         [(1, False, False), (2, True, True)])

    def test_a_family_with_no_stream_is_not_measured(self):
        leaf = _leaf([CLAUDE_RESULT])
        leaf.family = "generic"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(self.run_leaf(leaf))
        [row] = self.rows()
        self.assertEqual((row["ok"], row["measured"]), (True, False))

    def test_an_interactive_session_is_noted_as_not_measured(self):
        for does in ("pass", "raise SystemExit(5)"):      # leaving it so is not fatal
            leaf = LeafConfig(mode="command", family="generic", interactive=True,
                              argv=[sys.executable, "-c", does])
            leaves._invoke(leaf, self.d, "task", usage_log=usage.Log(self.d, "publisher"))
        rows = self.rows()
        self.assertEqual([(r["leaf"], r["ok"], r["measured"]) for r in rows],
                         [("publisher", True, False), ("publisher", False, False)])
        self.assertEqual([r[k] for r in rows for k in usage._FIELDS], [None] * 8)

    def test_a_command_that_could_not_be_started_is_a_failed_attempt(self):
        leaf = _leaf([])
        leaf.argv = [str(self.d / "missing")]
        self.assertIsInstance(self.run_leaf(leaf), FileNotFoundError)
        [row] = self.rows()
        self.assertEqual((row["ok"], row["measured"]), (False, False))

    def test_the_callers_observer_still_sees_every_event(self):
        seen = []
        leaves._invoke(_leaf([CLAUDE_RESULT]), self.d, "task", stream_json=True,
                       on_event=seen.append, usage_log=usage.Log(self.d, "x"))
        self.assertEqual(seen, [CLAUDE_RESULT])

    def test_what_stands_in_the_place_of_the_log_does_not_stop_the_leaf(self):
        def other_name(log):
            (self.d / "elsewhere").write_text("")
            os.link(self.d / "elsewhere", log)
        kinds = {"directory": Path.mkdir, "second name": other_name}
        if hasattr(os, "mkfifo"):
            kinds["fifo"] = os.mkfifo       # opened to write, it would wait for a reader
        for kind, make in kinds.items():
            with self.subTest(kind):
                log = self.d / usage.USAGE_LOG
                make(log)
                said, got = io.StringIO(), []
                with contextlib.redirect_stderr(said):
                    run = threading.Thread(daemon=True, target=lambda: got.append(
                        self.run_leaf(_leaf([CLAUDE_RESULT]))))
                    run.start()
                    run.join(30)
                self.assertEqual(got, [None])
                self.assertIn("1 check-review attempt(s) was not recorded", said.getvalue())
                log.rmdir() if log.is_dir() else log.unlink()
        self.assertEqual((self.d / "elsewhere").read_text(), "")

    def test_a_row_written_in_part_is_told_and_spoils_no_other(self):
        class Full(io.FileIO):                  # a disk with room for 20 bytes at a time
            def write(self, raw):
                return super().write(raw[:20])
        said = io.StringIO()
        with mock.patch.object(usage, "open", lambda fd, mode, buffering: Full(fd, mode),
                               create=True), contextlib.redirect_stderr(said):
            self.assertIsNone(self.run_leaf(_leaf([CLAUDE_RESULT])))
        self.assertIn("only part of it", said.getvalue())
        self.run_leaf(_leaf([CLAUDE_RESULT]))
        torn, row = (self.d / usage.USAGE_LOG).read_text().splitlines()
        self.assertEqual((len(torn), json.loads(row)["measured"]), (20, True))

    def test_stream_flags_the_argv_has_already_are_not_added_again(self):
        # Codex refuses a second `--json`, and a sizer or publisher may have had one before.
        for family, own, want in (
                ("codex", ["codex", "exec", "--json"], []),
                ("codex", ["codex", "exec"], ["--json"]),
                ("claude", ["claude", "-p", "--output-format", "json"],
                 ["--output-format", "stream-json", "--verbose"])):
            with self.subTest(own=own):
                leaf = LeafConfig(mode="command", family=family, interactive=False, argv=own)
                self.assertEqual(
                    leaves._spawn_argv(None, leaf, leaves.families.resolve(family),
                                       stream_json=True), own + want)

    def test_an_iterate_keeps_it_and_it_is_no_evidence_of_a_cycle(self):
        self.assertEqual(state.evidence_owners(usage.USAGE_LOG), {state.OWNER_DRIVER})
        (self.d / usage.USAGE_LOG).write_text("{}\n")
        (self.d / "patch.diff").write_text("x")
        self.assertEqual(state.later_beat_evidence(self.d), [])
        driver._archive_iteration(self.d, 1, include_brief=True)
        self.assertTrue((self.d / "iteration-v1" / "patch.diff").exists())
        self.assertTrue((self.d / usage.USAGE_LOG).exists())
        self.assertNotIn(usage.USAGE_LOG, state.CYCLE_EVIDENCE_ONLY)

    def test_a_headless_splitter_and_publisher_run_on_their_stream(self):
        script = ("import sys; sys.stdin.read(); open(%r, 'w').write('x'); print(%r)")
        done = json.dumps({"type": "turn.completed",
                           "usage": {"input_tokens": 9, "cached_input_tokens": 4,
                                     "output_tokens": 2}})
        d = self.d / "results" / "issue_7"
        d.mkdir(parents=True)
        (d / "brief.md").write_text("- **Slug:** s\n")

        def leaf(writes: str) -> LeafConfig:
            return LeafConfig(mode="command", family="codex", interactive=False,
                              argv=[sys.executable, "-c", script % (str(d / writes), done)])
        cfg = Config(root=self.d, bundle_root=self.d / "results", process_dir=self.d / "process",
                     templates_dir=self.d, default_branch="main", tracker_system="github",
                     tracker_url="", issue_id_example="#1",
                     builder=LeafConfig(mode="stub"), reviewer=LeafConfig(mode="stub"),
                     splitter=leaf(leaves.split.PROPOSAL), publisher=leaf("commit-msg.txt"))
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(leaves.do_split(d, cfg), 0)
            leaves.run_publish(d, cfg)
        self.d = d
        self.assertEqual(
            [(r["leaf"], r["ok"], *(r[k] for k in usage._FIELDS)) for r in self.rows()],
            [("splitter", True, 5, 4, None, 2), ("publisher", True, 5, 4, None, 2)])


class BesideUnfinishedBeats(unittest.TestCase):
    """What a row does to the record that a killed beat left of its bundle."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name) / "issue_7"
        self.d.mkdir()
        (self.d / usage.USAGE_LOG).write_text("")
        (self.d / "notes.json").write_text("{}")
        names = (usage.USAGE_LOG, "notes.json")
        self.window = unfinished.open_window(
            self.d, {n: leaves._fingerprint(self.d / n) for n in names})

    def flush(self, window=None) -> str:
        log = usage.Log(self.d, "check-review", deferred=True)
        log.add(usage.Collector(), family="claude", model="", ok=True)
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            log.flush(window)
        return said.getvalue()

    def test_a_leftover_that_holds_nothing_still_holds_nothing(self):
        self.window._release()                      # as the OS does for a dead driver
        self.assertEqual(self.flush(), "")
        self.assertNotEqual((self.d / usage.USAGE_LOG).read_text(), "")
        self.assertIsNone(unfinished.found(self.d))
        (self.d / "notes.json").write_text("[]")    # the record still covers all else
        self.assertIsNotNone(unfinished.found(self.d))

    def test_a_held_bundle_is_left_as_it_is(self):
        (self.d / "notes.json").write_text("[]")
        self.window._release()
        self.assertIn("stands in the way", self.flush())
        self.assertEqual((self.d / usage.USAGE_LOG).read_text(), "")
        (self.d / "notes.json").write_text("{}")
        self.assertIsNone(unfinished.found(self.d))

    def test_nothing_is_written_while_the_leafs_own_window_is_open(self):
        self.addCleanup(self.window._release)
        self.assertIn("was not judged", self.flush(self.window))
        self.assertEqual((self.d / usage.USAGE_LOG).read_text(), "")


class BesideTheDriversComparisons(_DoCase):
    """The real CLI, over bundle 7."""

    def _rows(self) -> list[dict]:
        log = self.results / "issue_7" / usage.USAGE_LOG
        return [json.loads(ln) for ln in log.read_text("utf-8").splitlines()]

    def test_the_drivers_rows_trip_none_of_them(self):
        self._bundle()
        self._configure(sizer=self._script(SIZES), builder=self._script(BUILDS),
                        row=self._script("exit 0"))
        got = self._pdca(*RUN)
        self.assertEqual((got.returncode, self._reads(), self._records()),
                         (0, state.AWAITING_SIGNOFF, []), got.stderr)
        self.assertEqual([(r["leaf"], r["ok"], r["measured"]) for r in self._rows()],
                         [("sizer", True, False), ("build", True, False)])

    def test_a_row_a_leaf_wrote_does_not_stand(self):
        for leaf in ("builder", "sizer"):
            with self.subTest(leaf):
                self._afresh()
                d = self._bundle()
                (d / usage.USAGE_LOG).write_text('{"leaf": "before"}\n', "utf-8")
                self._configure(**{leaf: self._script(
                    BUILDS * (leaf == "builder") + SIZES * (leaf == "sizer")
                    + _plants(d, {usage.USAGE_LOG: '{"leaf": "forged"}'}))})
                self.assertIn(json.dumps([usage.USAGE_LOG]), self._refused_do())
                self.assertEqual([r["leaf"] for r in self._rows()],
                                 ["before", "build" if leaf == "builder" else "sizer"])
                self.assertEqual((self._reads(), self._records()), (state.PLANNED, []))
                self._builds()

    def test_a_gate_rows_change_to_it_refuses_the_gate_run(self):
        d = self._bundle()
        self._configure(builder=self._script(BUILDS), row=self._script(
            f"echo '{{}}' >> {shlex.quote(str(d / usage.USAGE_LOG))}"))
        got = self._pdca(*RUN)
        self.assertNotEqual(got.returncode, 0)
        self.assertIn("gate run refused", got.stderr)
        self.assertEqual([r["leaf"] for r in self._rows()], ["build"])

    def test_a_held_bundle_is_not_held_for_the_drivers_row_too(self):
        d = self._bundle()
        self._configure(builder=self._script(BUILDS + _plants(d, FORGED)))
        self._refused_do()
        self._clear()
        self._assert_held(d, *FORGED)
        self.assertFalse((d / usage.USAGE_LOG).exists())
        self._take_out(d, *FORGED)
        self.assertEqual(self._reads(), state.PLANNED)

    def test_an_interrupted_leaf_leaves_its_row_and_no_hold(self):
        for leaf, name in (("builder", "build"), ("sizer", "sizer")):
            with self.subTest(leaf):
                self._afresh()
                self._bundle()
                self._configure(**{leaf: self._script(waits=True)})
                said = self._interrupted(*RUN)
                self.assertEqual((self._reads(), self._records()), (state.PLANNED, []), said)
                self.assertEqual([(r["leaf"], r["ok"]) for r in self._rows()], [(name, False)])


if __name__ == "__main__":
    unittest.main()
