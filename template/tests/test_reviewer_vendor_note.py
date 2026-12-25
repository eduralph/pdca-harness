"""A Check whose reviewer ran on the builder's own vendor leaves a §6 row saying so (#710).

ADR-0005: "a same-vendor fallback leaves a §6 note instead of passing silently". The advisory
pool had that note (#200); the main reviewer did not. Assembly now adds one open row about the
two leaves that RAN in this round:

  * the reviewer's family is the one of the builder that ran → "not independent", quoting
    ``[leaves.reviewer] same_family_reason`` when one is recorded;
  * the families cannot be told apart (one not recorded, or both a family naming no vendor),
    or no record of the two leaves goes with the review → a row saying that instead;
  * different families, a stub reviewer or builder, or no reviewer's review at all → no row.

The row never stops an auto-iterate rebuild and is never written to ``deferred-findings.json``.

Each bundle starts at BUILT with its Do attempt recorded by the production writer, and
``driver.run_issue`` then runs the real Check. Only the reviewer's spawn is faked, at
``leaves._invoke``: the harvest that files what it writes, the record of who ran and the §6 row
are production code.
    cd template && PYTHONPATH=src python3 -m unittest tests.test_reviewer_vendor_note
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import assemble, autoiterate, driver, flow, gates, leaves, signoff, state
from pdca_harness.config import Config, LeafConfig

NOT_INDEPENDENT = "not independent"
CANNOT_TELL = "cannot be told apart"
NO_RECORD = "no reviewer record goes with this review"
REASON = "one-vendor shop; the maintainer re-reads every review"
#: The record of who reviewed, spelled here: its name in the bundle is part of the contract.
RECORD = "check-reviewer.json"
IMPL_FINDING = "off-by-one at src/x.py:12"


def _review(*, impl: bool = False) -> str:
    """A complete verdict table, every row PASS, or with one builder-fixable finding."""
    rows = [f"| {label} | " + (f"NEEDS-HUMAN [impl] | {IMPL_FINDING} |"
                               if impl and elem == "T5" else "PASS | re-derived |")
            for elem, label, _kind, _oracle in gates.canonical_elements()]
    return "\n".join(["Task under review: x.", "", "| Item | Verdict | Basis |",
                      "|------|---------|-------|", *rows, ""])


class _Case(unittest.TestCase):
    auto_iterate = False
    #: ``[[gates.checks]]`` rows; one that declares ``rounds = "settled"`` is deferred by Check.
    gate_rows: tuple[dict, ...] = ()

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # A claude reviewer is not spawned where the flow's environment sets one of these (#936).
        env = mock.patch.dict(os.environ, {"CLAUDE_CODE_RESTRICTED": "", "NODE_OPTIONS": ""})
        env.start()
        self.addCleanup(env.stop)
        self.err = io.StringIO()
        self.spawned: list[str] = []
        self.n = 0

    def _cfg(self, *, reviewer: str = "claude", base_builder: str = "claude",
             reviewer_mode: str = "command", builder_mode: str = "command",
             reason: str = "", escalation: tuple[dict, ...] = ()) -> Config:
        # A codex reviewer is refused in an argv the harness cannot put its policy under (#981).
        argv = ["codex", "exec"] if reviewer == "codex" else ["claude", "-p"]
        cfg = Config(
            root=self.tmp, bundle_root=self.tmp / "results", process_dir=self.tmp / "process",
            templates_dir=self.tmp / "templates", default_branch="main",
            tracker_system="github", tracker_url="", issue_id_example="#1",
            builder=LeafConfig(mode=builder_mode, family=base_builder, argv=["builder-cli"]),
            builder_escalation=[dict(rung) for rung in escalation],
            reviewer=LeafConfig(mode=reviewer_mode, family=reviewer, argv=argv),
            auto_iterate=self.auto_iterate, gates_checks=[dict(r) for r in self.gate_rows])
        cfg.defer_settled_rows = bool(self.gate_rows)
        cfg.reviewer_same_family_reason = reason
        return cfg

    def _built(self, cfg: Config, d: Path | None = None, *, ran: str | None,
               hint: str = "likely-fix", notes: str = "# notes\n", n: int = 1) -> Path:
        """A bundle at BUILT whose attempt ``n`` was built by a builder of family ``ran``
        (None: Do recorded none)."""
        if d is None:
            self.n += 1
            d = cfg.bundle(f"7100{self.n}")
            d.mkdir(parents=True)
        (d / "brief.md").write_text(
            f"- **Slug:** x\n- **Defect:** x\n- **Disposition hint:** {hint}\n", encoding="utf-8")
        (d / "patch.diff").write_text("--- a\n+++ b\n", encoding="utf-8")
        (d / "build-notes.md").write_text(notes, encoding="utf-8")
        if ran is not None:
            leaves._record_loop_attempt(
                d, n, LeafConfig(mode="command", family=ran, argv=["ran-cli"]), cfg)
        self.assertEqual(state.state(d), state.BUILT)
        return d

    def _run(self, cfg: Config, d: Path, *, review: str | None = "") -> Path:
        """Drive ``d`` to sign-off. The faked reviewer writes ``review`` ("": a clean one; None:
        it exits 0 having written nothing)."""
        def invoke(leaf, workdir, prompt, **kw):
            self.spawned.append(leaf.family)
            if review is not None:
                (Path(workdir) / "check-review.md").write_text(review or _review(),
                                                               encoding="utf-8")
        with mock.patch.object(leaves, "_invoke", invoke), redirect_stderr(self.err), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(driver.run_issue(d, cfg), state.AWAITING_SIGNOFF,
                             self.err.getvalue())
        return d

    def _checked(self, *, ran: str | None, impl: bool = False, **cfg) -> tuple[Path, Config]:
        """A bundle through a Check whose reviewer ran, unless ``cfg`` says a stub."""
        conf = self._cfg(**cfg)
        before = len(self.spawned)
        d = self._run(conf, self._built(conf, ran=ran), review=_review(impl=impl))
        self.assertEqual(len(self.spawned) - before, conf.reviewer.mode == "command")
        return d, conf

    @staticmethod
    def _open(d: Path) -> list[str]:
        return signoff.open_needs_human(d / "SUMMARY.md")

    def _vendor_rows(self, d: Path) -> list[str]:
        """Every open §6 row about the reviewer's vendor, whichever it is."""
        return [r for r in self._open(d)
                if any(needle in r for needle in (NOT_INDEPENDENT, CANNOT_TELL, NO_RECORD))]

    def _one(self, d: Path, needle: str) -> str:
        rows = self._vendor_rows(d)
        self.assertEqual(len(rows), 1, (d / "SUMMARY.md").read_text(encoding="utf-8"))
        self.assertIn(needle, rows[0])
        return rows[0]


class Rows(_Case):
    def test_same_family_leaves_one_open_row(self) -> None:
        d, _ = self._checked(ran="claude", reviewer=" Claude ")
        self._one(d, NOT_INDEPENDENT)

    def test_an_unset_reviewer_family_is_claude(self) -> None:
        d, _ = self._checked(ran="claude", reviewer="")
        self._one(d, NOT_INDEPENDENT)

    def test_the_row_quotes_a_recorded_reason(self) -> None:
        d, _ = self._checked(ran="codex", base_builder="codex", reviewer="codex", reason=REASON)
        self.assertIn(REASON, self._one(d, NOT_INDEPENDENT))

    def test_different_families_leave_no_row(self) -> None:
        for reason in ("", REASON):
            with self.subTest(reason=bool(reason)):
                d, _ = self._checked(ran="claude", reviewer="codex", reason=reason)
                self.assertEqual(self._vendor_rows(d), [])

    def test_the_builder_that_ran_decides_not_the_base_builder(self) -> None:
        # A routed variant / an escalation rung ran claude while [leaves.builder] is codex, or
        # a stub.
        d, _ = self._checked(ran="claude", base_builder="codex")
        self._one(d, NOT_INDEPENDENT)
        d, _ = self._checked(ran="claude", builder_mode="stub")
        self._one(d, NOT_INDEPENDENT)
        d, _ = self._checked(ran="codex", base_builder="claude")
        self.assertEqual(self._vendor_rows(d), [])

    def test_a_vendor_that_cannot_be_told_says_so(self) -> None:
        for ran, reviewer in ((None, "codex"), ("", "codex"), ("other", "other"),
                              ("generic", "Generic")):
            with self.subTest(ran=ran, reviewer=reviewer):
                d, _ = self._checked(ran=ran, reviewer=reviewer)
                self._one(d, CANNOT_TELL)

    def test_a_rung_whose_threshold_is_no_number_costs_no_check(self) -> None:
        # Do recorded no builder, and the ladder that would say which one it was cannot be read.
        d, _ = self._checked(ran=None, builder_mode="stub", escalation=({"min_iteration": "x"},))
        self._one(d, CANNOT_TELL)

    def test_an_attempts_ledger_that_cannot_be_read_costs_no_check(self) -> None:
        for text in ("{", "[]", '{"attempts": [3]}'):
            with self.subTest(text):
                cfg = self._cfg(reviewer="codex")
                d = self._built(cfg, ran="claude")
                (d / "loop-telemetry.json").write_text(text, encoding="utf-8")
                self._one(self._run(cfg, d), CANNOT_TELL)

    def test_a_stub_reviewer_or_builder_leaves_no_row(self) -> None:
        for ran, rm, bm in (("claude", "stub", "command"), (None, "command", "stub")):
            with self.subTest(reviewer=rm, builder=bm):
                d, _ = self._checked(ran=ran, reviewer_mode=rm, builder_mode=bm)
                self.assertEqual(self._vendor_rows(d), [])


class NoReviewNoRow(_Case):
    """No reviewer reviewed anything in this round, so there is no review to call dependent, and
    no box for the human to clear. The families are the same throughout: a row would show."""

    def test_a_close_runs_no_reviewer(self) -> None:
        cfg = self._cfg()
        for ran in (None, "claude"):   # never built, or closed by a hint added after the build
            with self.subTest(built_by=ran):
                d = self._built(cfg, ran=ran, hint="duplicate")
                if ran is None:
                    (d / "patch.diff").unlink()
                    self.assertEqual(state.state(d), state.PLANNED)
                self._run(cfg, d)
                self.assertEqual(self.spawned, [])
                self.assertEqual(self._vendor_rows(d), [])
                self.assertFalse((d / RECORD).exists())
                self.assertTrue(any("Confirm the close disposition" in r for r in self._open(d)))

    def test_a_confirmed_missing_dependency_runs_no_reviewer(self) -> None:
        cfg = self._cfg()
        cfg.dependency_halt = True
        cfg.doctor_checks = [{"id": "protoc", "cmd": "false", "hint": "install it"}]
        d = self._run(cfg, self._built(
            cfg, ran="claude", notes="NEEDS-HUMAN external dependency: protoc — not here\n"))
        self.assertEqual(self.spawned, [])
        self.assertEqual(self._vendor_rows(d), [])
        self.assertTrue(any("confirmed absent" in r for r in self._open(d)))

    def test_a_reviewer_that_filed_nothing_left_no_review(self) -> None:
        # It exited having written nothing, or the harness did not spawn it (#936).
        cfg = self._cfg()
        for env, spawned in (({}, ["claude"]), ({"NODE_OPTIONS": "--require=x.js"}, [])):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.spawned.clear()
                d = self._run(cfg, self._built(cfg, ran="claude"), review=None)
                self.assertEqual(self.spawned, spawned)
                self.assertEqual(self._vendor_rows(d), [])
                self.assertTrue(any("this bundle has no advisory review" in r
                                    for r in self._open(d)))

    def test_an_earlier_reviews_record_does_not_outlive_it(self) -> None:
        # The human deletes the review. This time the reviewer files nothing, or the brief now
        # closes the bundle and none runs: the first one's record is about neither placeholder.
        for hint in ("likely-fix", "duplicate"):
            with self.subTest(hint=hint):
                d, cfg = self._checked(ran="claude")
                self._one(d, NOT_INDEPENDENT)
                for name in ("check-review.md", "SUMMARY.md"):
                    (d / name).unlink()
                brief = (d / "brief.md").read_text(encoding="utf-8")
                (d / "brief.md").write_text(brief.replace("likely-fix", hint), encoding="utf-8")
                self._run(cfg, d, review=None)
                self.assertEqual(self._vendor_rows(d), [])


class TheReviewerThatRan(_Case):
    """The row is about the reviewer that filed this round's review, never about the one a
    later command happens to be configured with."""

    gate_rows = ({"id": "slow", "tier": "T2", "label": "slow audit", "scope": "bundle",
                  "gating": False, "rounds": "settled", "cmd": "true"},)

    def _reassembled(self, d: Path, cfg: Config) -> Path:
        """``pdca gates`` on a round with a settled row, then the run that settles it, which
        assembles SUMMARY.md again (``driver.settle``) — both under ``cfg``."""
        os.utime(d / "SUMMARY.md", (0, 0))   # any write after this shows
        with redirect_stderr(self.err), redirect_stdout(io.StringIO()):
            gates.run_gates(d, cfg)
            self.assertTrue(driver.settle(d, cfg), self.err.getvalue())
        self.assertNotEqual((d / "SUMMARY.md").stat().st_mtime, 0, "not re-assembled")
        return d

    def test_reassembly_under_another_configuration_keeps_the_row(self) -> None:
        d, _ = self._checked(ran="claude", reviewer="claude", reason=REASON)
        row = self._one(d, NOT_INDEPENDENT)
        for later in (self._cfg(reviewer="codex"), self._cfg(reviewer_mode="stub"),
                      self._cfg(builder_mode="stub")):
            self.assertEqual(self._vendor_rows(self._reassembled(d, later)), [row])

    def test_reassembly_adds_no_row_for_leaves_that_did_not_run(self) -> None:
        for ran, was in (("claude", {"reviewer": "codex"}), ("claude", {"reviewer_mode": "stub"}),
                         (None, {"builder_mode": "stub"})):
            with self.subTest(was):
                d, _ = self._checked(ran=ran, **was)
                self._reassembled(d, self._cfg())
                self.assertEqual(self._vendor_rows(d), [])

    def test_a_review_no_record_goes_with_says_so(self) -> None:
        for kind, name, old, new in (
                ("no record", RECORD, "", None), ("a torn one", RECORD, "}", ""),
                ("one naming no builder", RECORD, '"builder"', '"b"'),
                ("one whose builder is no name", RECORD, '"builder": "claude"', '"builder": 3'),
                ("another review's", "check-review.md", "PASS", "pass")):
            with self.subTest(kind):
                d, cfg = self._checked(ran="claude", reviewer="codex")
                self.assertEqual(self._vendor_rows(d), [])
                was = (d / name).read_text(encoding="utf-8")
                self.assertIn(old, was)
                if new is None:
                    (d / name).unlink()
                else:
                    (d / name).write_text(was.replace(old, new), encoding="utf-8")
                row = self._one(self._reassembled(d, cfg), NO_RECORD)
                # Both families are set, so that is no remedy: the row must not send one there.
                self.assertNotIn("`family`", row)

    def test_only_a_new_review_takes_that_row_away(self) -> None:
        # Not a later configuration under which one of the two leaves is a stub, nor a SUMMARY.md
        # moved aside as malformed, which leaves the next one nothing to replace.
        with self._failing(os, "replace"):
            d, _ = self._checked(ran="claude")
        row = self._one(d, NO_RECORD)
        stubs = self._cfg(builder_mode="stub"), self._cfg(reviewer_mode="stub")
        for later in stubs:
            self.assertEqual(self._vendor_rows(self._reassembled(d, later)), [row])
        aside = (d / "SUMMARY.md").rename(d / "SUMMARY.malformed-2026-01-01.md")
        aside.write_bytes(aside.read_bytes() + b"\xff\n")
        self.assertEqual(self._vendor_rows(self._run(stubs[1], d)), [row])
        for name in ("check-review.md", "SUMMARY.md"):
            (d / name).unlink()
        self.assertEqual(self._vendor_rows(self._run(stubs[1], d)), [])

    def test_a_stubs_round_with_no_record_gets_no_row(self) -> None:
        # As an older harness left it: the configuration is all there is to tell a stub by.
        for was in ({"reviewer_mode": "stub"}, {"builder_mode": "stub"}):
            with self.subTest(was):
                d, cfg = self._checked(ran=None, **was)
                (d / RECORD).unlink()
                self.assertEqual(self._vendor_rows(self._reassembled(d, cfg)), [])

    @staticmethod
    def _failing(owner: object, name: str) -> mock._patch:
        """``owner.name`` fails for the record, whichever argument names it, and only for it."""
        real = getattr(owner, name)

        def call(*a, **kw):
            if any(Path(p).name == RECORD for p in a):
                raise OSError(28, "No space left on device")
            return real(*a, **kw)
        return mock.patch.object(owner, name, call)

    def test_a_record_that_cannot_be_written_is_said_and_costs_no_review(self) -> None:
        with self._failing(os, "replace"):
            d, _ = self._checked(ran="claude", reviewer="codex")
        self.assertEqual((d / "check-review.md").read_text(encoding="utf-8"), _review())
        self.assertIn(RECORD, self.err.getvalue())
        self._one(d, NO_RECORD)

    def _reviewed_again(self, *broken) -> Path:
        """The human deletes the review a codex reviewer filed, to have Check run it again. One
        of the builder's family now writes the same text, byte for byte, with ``broken`` broken."""
        d, _ = self._checked(ran="claude", reviewer="codex")
        self.assertEqual(self._vendor_rows(d), [])
        for name in ("check-review.md", "SUMMARY.md"):
            (d / name).unlink()
        with contextlib.ExitStack() as stack:
            for cm in broken:
                stack.enter_context(cm)
            self._run(self._cfg(reviewer="claude"), d)
        return d

    def test_an_earlier_record_never_passes_for_one_that_was_not_written(self) -> None:
        # Its digest fits the new review too: they read the same.
        self._one(self._reviewed_again(), NOT_INDEPENDENT)
        self._one(self._reviewed_again(self._failing(os, "replace")), NO_RECORD)

    def test_an_earlier_record_that_cannot_be_removed_stops_the_review(self) -> None:
        with self.assertRaises(OSError):
            self._reviewed_again(self._failing(Path, "unlink"), self._failing(os, "replace"))
        self.assertEqual(self.spawned, ["codex"])


class LaterRounds(_Case):
    auto_iterate = True

    def _iterated(self) -> Path:
        """A bundle auto-iterated once: its first Check found implementation work and had a
        reviewer of the builder's family."""
        d, cfg = self._checked(ran="claude", impl=True)
        self._one(d, NOT_INDEPENDENT)
        self.assertTrue(autoiterate.eligible(assemble.collect_needs_human(d, cfg)))
        with redirect_stdout(io.StringIO()), redirect_stderr(self.err):
            fired = flow._maybe_auto_iterate(cfg, d, by="t", today="2026-01-01",
                                             apply_now=False)
        self.assertTrue(fired, "a round with an IMPL finding and this row must still rebuild")
        self.assertEqual(state.state(d), state.ITERATE_DO)
        with redirect_stdout(io.StringIO()), redirect_stderr(self.err):
            driver.advance(d, cfg)
        self.assertEqual(state.state(d), state.PLANNED)
        return d

    def test_the_row_stops_no_rebuild_and_is_not_deferred(self) -> None:
        ledger = self._iterated() / autoiterate.DEFERRED_FILE
        text = ledger.read_text(encoding="utf-8") if ledger.exists() else ""
        self.assertNotIn(NOT_INDEPENDENT, text)
        d, cfg = self._checked(ran="claude")   # nor does it ask for one: the row stands alone
        self.assertFalse(autoiterate.eligible(assemble.collect_needs_human(d, cfg)))

    def test_the_record_goes_with_its_round(self) -> None:
        d = self._iterated()
        self.assertFalse((d / RECORD).exists())
        self.assertTrue((d / "iteration-v1" / RECORD).is_file())

    def test_the_next_round_is_decided_on_its_own_leaves(self) -> None:
        # Reviewed by another vendor: nothing of round 1 is left in §6. Or its builder recorded
        # nothing: round 1's entry, still in the ledger, is not taken for it.
        for ran, reviewer in (("claude", "codex"), (None, "claude")):
            with self.subTest(built_by=ran, reviewer=reviewer):
                d = self._iterated()
                cfg = dataclasses.replace(self._cfg(reviewer=reviewer), auto_iterate=False)
                self._run(cfg, self._built(cfg, d, ran=ran, n=2))
                if ran is None:
                    self._one(d, CANNOT_TELL)
                else:
                    self.assertEqual(self._vendor_rows(d), [])


if __name__ == "__main__":
    unittest.main()
