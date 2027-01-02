"""Settled-round gate rows (issue #1040; stdlib unittest).

A `[[gates.checks]]` row may declare `rounds = "settled"` (default `"every"`). A `pdca flow`
wave that auto-iterates (`flow._drive_wave`) then records it `pending` on each Check round
the loop may rebuild, and runs it ONCE — on the round that stops for the human, on the tree
that round's other rows ran on — before that round's SUMMARY is final. Accept is refused,
whatever §6 says, while a row is `pending`, while the settling run's marker exists, or when
`patch.diff` is no longer the snapshot the rows ran on. Nothing else defers: `flow.flow`,
`driver.run_issue` / `pdca run`, and a wave with auto-iterate off run every row every round.

One test per leg of the brief's success criterion, (a)–(j), plus cases reviews found
unpinned (an edit put back while rows run, a `pdca gates` re-run, a torn record write, a
lane rebuild failing with no message, …). Offline: stub leaves, real gate commands — the
settled row appends a line per run to a counter file, and the gating row reads the round
from the bundle's `iteration-v*` count, so its #371 confirm re-run cannot shift it. Only the
`PinnedBaseLane` legs drive a real git target with a lane. Only names that exist without
the change are imported (new values are literals below), so with it reverted each leg goes
red on its own assertion, not on an import.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess as sp
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import (assemble, cli, drive_claim, driver, evidence, flow, gates, leaves, state,
                          unfinished)
from pdca_harness.config import Config, LeafConfig

PENDING = "pending"
SETTLED = "settled"
SNAPSHOT = "check-settle.patch"
MARKER = "check-settle.inprogress"

SETTLED_ID = "T2-slow"
GATING_ID = "C4-round"
TODAY = "2026-12-11"
CLEAN_REVIEW = "All advisory items PASS.\n"
# Applies to the leg (h) target's base: a new file, read from no object.
PATCH = ("diff --git a/added.txt b/added.txt\nnew file mode 100644\n--- /dev/null\n"
         "+++ b/added.txt\n@@ -0,0 +1 @@\n+settled\n")
# The one base export a verifier row gets, read in the ladder's order.
BASE_VAR = '"${PDCA_BASE:-${PDCA_VERIFY_BASE:-$PDCA_BRIEF_BASE}}"'


def _stub_config(root: Path, **kw) -> Config:
    cfg = Config(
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
        auto_iterate=True,
        max_auto_iters=3,
        **kw,
    )
    # The size backstop fires at 2 rounds by design (#324) and would stop the loop for a
    # different reason than the one each leg is about (as test_autoiterate.py:619 does).
    cfg.size_signal = {"rounds": 0}
    return cfg


def _rows(d: Path) -> list[dict] | None:
    p = d / "check-gates.json"
    return json.loads(p.read_text(encoding="utf-8"))["rows"] if p.is_file() else None


def _pending(d: Path) -> list[str] | None:
    """The rule ids ``d``'s check-gates.json records `pending`; None when there is none."""
    rows = _rows(d)
    return None if rows is None else [r["rule_id"] for r in rows if r["result"] == PENDING]


def _row(d: Path, rule_id: str) -> dict | None:
    return next((r for r in _rows(d) or [] if r["rule_id"] == rule_id), None)


def _section6(d: Path) -> str:
    """The §6 assembly wrote: the section under the LAST `## 6. NEEDS-HUMAN` heading."""
    text = (d / "SUMMARY.md").read_text(encoding="utf-8")
    return text.rsplit("## 6. NEEDS-HUMAN", 1)[1].split("\n## ", 1)[0]


def _blockers(d: Path) -> list[str]:
    """`flow.accept_blockers` — the one C6 read both accept paths take — its stderr kept."""
    with redirect_stderr(io.StringIO()):
        return flow.accept_blockers(d)


def _tick_all(d: Path) -> None:
    """Every §6 row rewritten `- [x]` — what a human ticking everything does."""
    s = d / "SUMMARY.md"
    s.write_text(s.read_text(encoding="utf-8").replace("- [ ]", "- [x]"), encoding="utf-8")


def _accepted_as(d: Path, name: str, text: str) -> None:
    """File ``name`` changed by hand, by an operator who then accepts the bundle as it stands:
    deletes the digests that hold it otherwise (#1289). So the guards behind that are walked."""
    (d / name).write_text(text, encoding="utf-8")
    for seal in (d.parent / unfinished.RECORD_DIR).glob(f"{d.name}-*{evidence.SUFFIX}"):
        seal.unlink()


def _git(*args: str) -> str:
    return sp.run(["git", *args], capture_output=True, text=True, check=True).stdout.strip()


class _Scenario(unittest.TestCase):
    """The base scenario: a PLANNED bundle (stub Do), a GATING `every` row that fails while
    fewer than ``fail_rounds`` attempts are archived, and an ADVISORY row declaring
    ``rounds`` that appends the round's archive count to ``runs/<bundle>`` each time it runs.
    ``gating_settled`` makes that row GATING instead, failing while no attempt is archived
    (with no #371 confirm re-run, so each run is one line)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = _stub_config(self.tmp)
        self.runs = self.tmp / "runs"
        self.runs.mkdir()
        self.review_saw: list[list[str] | None] = []    # pending ids the reviewer was shown
        self.signoff_saw: list[tuple] = []              # (bundle, pending ids, marker?)
        self.signoff_results: list[str] = []            # the settled row's result, per session

    def _scenario(self, iid: str, *, fail_rounds: int = 2, rounds: str = SETTLED,
                  gating_settled: bool = False) -> Path:
        round_no = 'ls -d "$PDCA_BUNDLE"/iteration-v* 2>/dev/null | wc -l | tr -d " "'
        settled = {"id": SETTLED_ID, "tier": "T2", "label": "slow audit", "scope": "bundle",
                   "gating": False, "rounds": rounds,
                   "cmd": f'echo "$({round_no})" >> {shlex.quote(str(self.runs))}/'
                          '"$(basename "$PDCA_BUNDLE")"'}
        if gating_settled:
            settled.update(gating=True, confirm_fail=False,
                           cmd=f'{settled["cmd"]} && test "$({round_no})" -ge 1')
        self.cfg.gates_checks = [
            {"id": GATING_ID, "tier": "C4", "label": "verify", "scope": "bundle",
             "gating": True, "cmd": f'test "$({round_no})" -ge {fail_rounds}'},
            settled,
        ]
        d = self.cfg.bundle(iid)
        d.mkdir(parents=True)
        (d / "brief.md").write_text(f"- **Slug:** sr-{iid.lower()}\n", encoding="utf-8")
        self.assertEqual(state.state(d), state.PLANNED)
        return d

    def _runs(self, d: Path) -> list[str]:
        """One entry per run of the settled row for ``d``: the archive count it ran at."""
        p = self.runs / d.name
        return p.read_text(encoding="utf-8").split() if p.exists() else []

    def _review(self, d: Path, cfg: Config) -> None:
        self.review_saw.append(_pending(d))
        (d / "check-review.md").write_text(CLEAN_REVIEW, encoding="utf-8")

    def _signoff(self, cfg: Config, bundles: list[Path]) -> None:
        """The stub sign-off session: records what it was handed, decides nothing."""
        for b in bundles:
            self.signoff_saw.append((b.name, _pending(b), (b / MARKER).exists()))
            self.signoff_results.append((_row(b, SETTLED_ID) or {}).get("result"))

    def _accept(self, cfg: Config, bundles: list[Path]) -> None:
        """A sign-off session that ticks every §6 row and records accept."""
        for b in bundles:
            _tick_all(b)
            (b / leaves.SIGNOFF_DECISION).write_text("accept\n", encoding="utf-8")

    def _wave(self, d: Path, *, max_passes: int = 4, signoff=None) -> str:
        err = io.StringIO()
        with mock.patch.object(leaves, "run_review", self._review), \
                mock.patch.object(leaves, "run_signoff_batch", signoff or self._signoff), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            flow._drive_wave(self.cfg, [d], by="t", today=TODAY, max_passes=max_passes)
        return err.getvalue()

    def _cli_run(self, d: Path) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(leaves, "run_review", self._review), \
                redirect_stderr(out), redirect_stdout(out):
            rc = cli._run(self.cfg, d.name.removeprefix("issue_"))
        return rc, out.getvalue()

    def _gates_cli(self, d: Path) -> int:
        """`pdca gates <id>`: every row re-run into check-gates.json, never into SUMMARY."""
        args = argparse.Namespace(promotions=False, working_tree=False,
                                  issue_id=d.name.removeprefix("issue_"))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return cli._gates(self.cfg, args)

    def _accept_cli(self, d: Path) -> int:
        """`pdca signoff <id> --accept --no-publish` — the accept path beside the wave's."""
        args = argparse.Namespace(issue_id=d.name.removeprefix("issue_"), accept=True,
                                  iterate_do=False, iterate_plan=False, by="t", delta=None,
                                  no_publish=True)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return cli._signoff(self.cfg, args)

    @contextlib.contextmanager
    def _settled_row_raises(self):
        """`gates._run_one` raising for the settled row's id only; yields the ids it raised for."""
        real, raised = gates._run_one, []

        def run_one(chk, **kw):
            if chk.get("id") == SETTLED_ID:
                raised.append(chk["id"])
                raise RuntimeError("the settled row's run died")
            return real(chk, **kw)

        with mock.patch.object(gates, "_run_one", run_one):
            yield raised

    def _interrupted(self, iid: str) -> Path:
        """A bundle an interrupted deferring flow left at AWAITING_SIGNOFF: its round recorded
        the settled row `pending`, and the run settling it died before the row ran — so the row
        is still `pending` and the settling run's marker is still there."""
        d = self._scenario(iid, fail_rounds=0)
        with self._settled_row_raises():
            self._wave(d, max_passes=2)
        self.assertEqual(state.state(d), state.AWAITING_SIGNOFF)
        self.assertEqual(_pending(d), [SETTLED_ID])
        self.assertTrue((d / MARKER).exists())
        self.assertEqual(self._runs(d), [])
        return d

    def _died_after_splice(self, iid: str) -> Path:
        """A bundle whose settling run died after the splice, before SUMMARY was written: no
        row is `pending` any more, the marker is still there, SUMMARY is the round's first."""
        d = self._scenario(iid, fail_rounds=0)
        real = assemble.assemble_summary

        def assemble_summary(b: Path, cfg: Config) -> None:
            if (b / MARKER).exists():
                raise RuntimeError("died after the splice, before SUMMARY was written")
            real(b, cfg)

        with mock.patch.object(assemble, "assemble_summary", assemble_summary):
            self._wave(d, max_passes=2)
        self.assertEqual(state.state(d), state.AWAITING_SIGNOFF)
        self.assertTrue((d / MARKER).exists())
        self.assertEqual(_pending(d), [])
        self.assertEqual(self._runs(d), ["0"])
        return d

    def _died_mid_write(self, iid: str) -> Path:
        """A bundle whose settling run died WHILE writing the spliced record: the settled row
        ran, and the write had put the first 30 characters of the new record on disk when it
        stopped. Whatever file that write went to, the round's record must still read whole."""
        d = self._scenario(iid, fail_rounds=0)
        real = Path.write_text

        def write_text(path: Path, data: str, *args, **kw):
            if '"issue_dir"' in data and (d / MARKER).exists():   # the settling run's record
                real(path, data[:30], *args, **kw)
                raise OSError("the settling run died mid-write")
            return real(path, data, *args, **kw)

        with mock.patch.object(Path, "write_text", write_text):
            self._wave(d, max_passes=2)
        self.assertEqual(state.state(d), state.AWAITING_SIGNOFF)
        self.assertEqual(self._runs(d), ["0"])
        return d


class SettledRounds(_Scenario):
    def test_a_the_wave_runs_a_settled_row_once_on_the_round_it_hands_over(self) -> None:
        d = self._scenario("SRA")
        self._wave(d)
        self.assertEqual(len(state.iteration_archives(d)), 2)    # auto-iterated twice
        # Once in total, on round 3 (two attempts archived before it ran). Pre-fix: 0, 1, 2.
        self.assertEqual(self._runs(d), ["2"])
        self.assertEqual(state.state(d), state.AWAITING_SIGNOFF)
        self.assertIn((d.name, [], False), self.signoff_saw)

    def test_a_a_settled_gating_fail_is_decided_again_before_any_session(self) -> None:
        # A GATING settled row that fails in the settled round is implementation work: the
        # wave decides auto-iterate once more on the settled SUMMARY and rebuilds, so no
        # sign-off session is ever opened over that red.
        d = self._scenario("SRAG", fail_rounds=0, gating_settled=True)
        self._wave(d)
        self.assertEqual(len(state.iteration_archives(d)), 1)
        self.assertEqual(self._runs(d), ["0", "1"])                  # once per settled round
        self.assertTrue((d / "iteration-v1" / SNAPSHOT).is_file())  # round 1 deferred it
        self.assertEqual(_row(d / "iteration-v1", SETTLED_ID)["result"], "fail")
        self.assertEqual(_row(d, SETTLED_ID)["result"], "pass")
        self.assertTrue(self.signoff_results)
        self.assertEqual(set(self.signoff_results), {"pass"}, self.signoff_results)

    def test_a_prime_the_single_bundle_library_loop_never_defers(self) -> None:
        # Guard: `flow.flow` is not a CLI route (#468) and stays on the every-round path.
        d = self._scenario("SRAP")

        def discontinue(b: Path, cfg: Config) -> None:
            (b / leaves.SIGNOFF_DECISION).write_text("discontinue\nnot now\n", encoding="utf-8")

        with mock.patch.object(leaves, "run_review", self._review), \
                mock.patch.object(leaves, "run_signoff", discontinue), \
                redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            flow.flow(self.cfg, "SRAP", do_publish=False, today=TODAY)
        self.assertEqual(self._runs(d), ["0", "1", "2"])
        for where in [d, *(a for _n, a in state.iteration_archives(d))]:
            self.assertEqual(_pending(where), [], where)

    def test_b_the_rounds_the_loop_rebuilt_archive_the_row_pending(self) -> None:
        d = self._scenario("SRB")
        self._wave(d)
        for n in (1, 2):
            row = _row(d / f"iteration-v{n}", SETTLED_ID)
            self.assertIsNotNone(row, n)
            self.assertEqual(row["result"], PENDING, n)     # never `pass`, never #401 `deferred`
            self.assertTrue(row["path_line"].strip(), n)    # with its reason

    def test_c_the_handed_over_round_is_settled_on_its_snapshot(self) -> None:
        d = self._scenario("SRC")
        self._wave(d)
        self.assertEqual(_pending(d), [])
        self.assertEqual(_row(d, SETTLED_ID)["result"], "pass")
        self.assertTrue((d / SNAPSHOT).is_file())
        self.assertEqual((d / SNAPSHOT).read_bytes(), (d / "patch.diff").read_bytes())
        self.assertFalse((d / MARKER).exists())

    def test_d_a_pending_row_or_the_marker_refuses_accept_whatever_section6_says(self) -> None:
        d = self._interrupted("SRD")
        (d / MARKER).unlink()                    # the pending row alone
        self.assertIn(SETTLED_ID, _section6(d))  # §6 names the row
        _tick_all(d)
        blockers = _blockers(d)
        self.assertTrue(any(SETTLED_ID in b for b in blockers), blockers)

        m = self._died_after_splice("SRDM")      # the marker alone
        _blockers(m)
        self.assertIn(MARKER, _section6(m))      # §6 names the marker
        _tick_all(m)
        blockers = _blockers(m)
        self.assertTrue(any(MARKER in b for b in blockers), blockers)

    def test_d_prime_the_hand_over_is_bound_to_the_attested_bytes(self) -> None:
        d = self._scenario("SRDP")
        self._wave(d)
        runs = self._runs(d)
        _accepted_as(d, "patch.diff", "# a patch no row ran on\n")
        self.assertEqual(_pending(d), [])
        self.assertFalse((d / MARKER).exists())

        _tick_all(d)
        blockers = _blockers(d)
        self.assertTrue(any(SNAPSHOT in b and "patch.diff" in b for b in blockers), blockers)
        open_rows = [ln for ln in _section6(d).splitlines() if ln.startswith("- [ ]")]
        self.assertTrue(any(SNAPSHOT in ln and "iterate-do" in ln for ln in open_rows),
                        open_rows)               # the mismatch and its remedy

        rc, out = self._cli_run(d)
        self.assertNotEqual(rc, 0)
        self.assertIn(SNAPSHOT, out)
        self.assertEqual(self._runs(d), runs)    # nothing was re-run

        self._wave(d, max_passes=2, signoff=self._accept)
        self.assertNotEqual(state.state(d), state.COMPLETE)

        _accepted_as(d, "patch.diff", (d / SNAPSHOT).read_text(encoding="utf-8"))
        _tick_all(d)
        self.assertEqual(_blockers(d), [])

    def test_d_prime_a_gates_rerun_on_other_bytes_keeps_accept_refused(self) -> None:
        # After the hand-over, patch.diff changes and `pdca gates` re-runs every row on it: red,
        # written to check-gates.json, never to SUMMARY. The re-run keeps the round's pin, so the
        # accept the wave records is still refused over the stale SUMMARY; and as the record now
        # holds rows run on other bytes, copying the snapshot back does not clear it: iterate-do.
        d = self._scenario("SRDG")
        gating = self.cfg.gates_checks[0]
        gating["cmd"] = f'! grep -q "no row ran" "$PDCA_BUNDLE/patch.diff" && {gating["cmd"]}'
        self._wave(d)
        self.assertEqual(_row(d, GATING_ID)["result"], "pass")
        _accepted_as(d, "patch.diff", "# a patch no row ran on\n")
        self.assertEqual(self._gates_cli(d), 1)                        # `pdca gates SRDG`: red
        self.assertEqual(_row(d, GATING_ID)["result"], "fail")
        self.cfg.auto_iterate = False   # so nothing rebuilds it first: the accept meets C6
        self._wave(d, max_passes=2, signoff=self._accept)
        self.assertEqual(state.state(d), state.AWAITING_SIGNOFF)
        _accepted_as(d, "patch.diff", (d / SNAPSHOT).read_text(encoding="utf-8"))
        _tick_all(d)
        blockers = _blockers(d)
        self.assertTrue(any("iterate-do" in b for b in blockers), blockers)

    def test_d_prime_a_gates_rerun_leaves_accept_refused_until_summary_is_reassembled(self) -> None:
        # ^C before the settle step leaves the gating settled row owed, with no marker. `pdca
        # gates` then runs every row, that one included (red), into check-gates.json but not into
        # SUMMARY, which still says `pending`. Accept is refused on both paths until SUMMARY is
        # re-assembled from that record — by `pdca run`, or by the wave before it offers the
        # bundle — and SUMMARY then shows the row's verdict.
        for via in ("run", "wave"):
            with self.subTest(via=via):
                d = self._scenario(f"SRDK{via.upper()}", fail_rounds=0, gating_settled=True)
                with self._settled_row_raises():
                    self._wave(d, max_passes=2)
                (d / MARKER).unlink(missing_ok=True)
                self.assertEqual(_pending(d), [SETTLED_ID])
                self.assertEqual(self._gates_cli(d), 1)
                self.assertEqual(_pending(d), [])
                _tick_all(d)
                self.assertTrue(_blockers(d))
                self.assertNotEqual(self._accept_cli(d), 0)
                self.assertEqual(state.state(d), state.AWAITING_SIGNOFF)
                if via == "run":
                    rc, out = self._cli_run(d)
                    self.assertEqual(rc, 0, out)
                else:
                    self.cfg.auto_iterate = False   # so the red is not rebuilt first
                    self._wave(d, max_passes=2)
                    self.assertIn((d.name, [], False), self.signoff_saw)
                summary = (d / "SUMMARY.md").read_text(encoding="utf-8")
                self.assertIn("- T2 slow audit: fail", summary)
                self.assertIn(f"review above predates the settled-round gate row(s) {SETTLED_ID}",
                              summary)                      # §5: the review never saw it
                self.assertFalse((d / MARKER).exists())

    def test_d_prime_a_record_that_lost_its_pin_keeps_accept_refused(self) -> None:
        # The handed-over round's record is torn, or loses its pin, while the snapshot survives;
        # then patch.diff changes and `pdca gates` re-runs every row on it, red. Accept stays
        # refused throughout: nothing on record says which bytes the rows ran on any more, so
        # only iterate-do clears it.
        for how in ("torn", "pinless"):
            with self.subTest(record=how):
                d = self._scenario(f"SRDL{how.upper()}", fail_rounds=0)
                gating = self.cfg.gates_checks[0]
                gating["cmd"] = ('! grep -q "no row ran" "$PDCA_BUNDLE/patch.diff" && '
                                 f'{gating["cmd"]}')
                self._wave(d, max_passes=2)
                rec = d / "check-gates.json"
                data = json.loads(rec.read_text(encoding="utf-8"))
                data.pop("settle", None)
                _accepted_as(d, rec.name, json.dumps(data)[:30 if how == "torn" else None])
                _accepted_as(d, "patch.diff", "# a patch no row ran on\n")
                _tick_all(d)
                self.assertTrue(_blockers(d))
                self.assertEqual(self._gates_cli(d), 1)
                self.assertIn("settle", json.loads(rec.read_text(encoding="utf-8")))  # not pin-less
                _tick_all(d)
                blockers = _blockers(d)
                self.assertTrue(any("iterate-do" in b for b in blockers), blockers)
                self.assertNotEqual(self._accept_cli(d), 0)
                self.assertEqual(state.state(d), state.AWAITING_SIGNOFF)

    def test_d_prime_a_round_that_died_before_its_record_is_checked_afresh(self) -> None:
        # Guard: ^C while a deferring round's rows ran leaves its snapshot and no record. A
        # Check resuming it without deferring (`pdca run`) runs every row anew; the snapshot no
        # record used is dropped, not read as a record that lost its pin.
        d = self._scenario("SRDX", fail_rounds=0)
        with mock.patch.object(gates, "_finalize", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self._wave(d, max_passes=2)
        self.assertEqual(state.state(d), state.BUILT)
        self.assertTrue((d / SNAPSHOT).is_file())   # what the dead round left
        rc, out = self._cli_run(d)
        self.assertEqual(rc, 0, out)
        self.assertFalse((d / SNAPSHOT).exists())
        _tick_all(d)
        self.assertEqual(_blockers(d), [])

    def test_d_prime_an_edit_put_back_while_the_settled_rows_run_is_attested_by_none(self) -> None:
        # The settled row reads $PDCA_BUNDLE/patch.diff, as a verifier does. On its first run it
        # edits that file and puts the same bytes back before it ends: both ends of Pass B hold
        # the recorded bytes, yet the row read others. Its result is discarded, so accept stays
        # refused and nothing is handed over; settled again, the row reads the snapshot's bytes.
        d = self._scenario("SRDR", fail_rounds=0)
        p, saw = '"$PDCA_BUNDLE/patch.diff"', self.tmp / "saw"
        kept, once = (shlex.quote(str(self.tmp / name)) for name in ("kept", "once"))
        chk = self.cfg.gates_checks[1]
        chk["cmd"] = (f"{{ test -e {once} || {{ touch {once}; cp {p} {kept}; sleep 0.1; "
                      f'echo "# changed" >> {p}; }}; }}; '
                      f'{{ cmp -s {p} "$PDCA_BUNDLE/{SNAPSHOT}" && echo same || echo other; }} '
                      f">> {shlex.quote(str(saw))}; "
                      f"{{ test ! -e {kept} || {{ cp {kept} {p} && rm {kept}; }}; }}; {chk['cmd']}")
        self._wave(d, max_passes=2)
        self.assertEqual(saw.read_text(encoding="utf-8").split(), ["other"])
        self.assertEqual((d / "patch.diff").read_bytes(), (d / SNAPSHOT).read_bytes())
        self.assertEqual(_pending(d), [SETTLED_ID])
        self.assertEqual(self.signoff_saw, [])
        _tick_all(d)
        self.assertTrue(any(SETTLED_ID in b for b in _blockers(d)))
        rc, out = self._cli_run(d)
        self.assertEqual(rc, 0, out)
        self.assertEqual(saw.read_text(encoding="utf-8").split(), ["other", "same"])
        self.assertEqual(_pending(d), [])

    def test_d_prime_rows_still_owed_never_settle_on_other_bytes(self) -> None:
        # The rows read $PDCA_BUNDLE/patch.diff themselves: owed rows settled on other bytes
        # would attest a patch the rest of the matrix never saw, so neither settling path
        # runs them until the recorded bytes are back — then they settle on those.
        d = self._interrupted("SRDO")
        _accepted_as(d, "patch.diff", "# a patch no row ran on\n")
        self._wave(d, max_passes=2)
        rc, out = self._cli_run(d)
        self.assertNotEqual(rc, 0)
        self.assertIn(SNAPSHOT, out)                             # the mismatch and its remedy
        self.assertEqual(self._runs(d), [])                      # nothing ran on those bytes
        self.assertEqual(_pending(d), [SETTLED_ID])
        self.assertEqual(self.signoff_saw, [])

        _accepted_as(d, "patch.diff", (d / SNAPSHOT).read_text(encoding="utf-8"))
        rc, out = self._cli_run(d)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self._runs(d), ["0"])
        self.assertEqual(_pending(d), [])
        _tick_all(d)
        self.assertEqual(_blockers(d), [])

    def test_d_prime_bytes_that_change_while_the_rows_run_are_attested_by_none(self) -> None:
        # Bytes that change under a pass may be what some of its rows read. In Pass A the
        # round records nothing (issue #909, which supersedes the record that "attests no one
        # patch"): its gate run is refused, patch.diff is put back to the bytes the rows were
        # to read — the snapshot's — and the bundle stays BUILT, so the next Check runs every
        # row again and settles. In Pass B the rows' results are discarded, the rows stay owed,
        # and they settle once the recorded bytes are back. An edit the row puts back counts too.
        for row, back, iid in ((0, False, "SRDA"), (1, False, "SRDB"), (0, True, "SRDAB")):
            with self.subTest(pass_="AB"[row], put_back=back):
                d = self._scenario(iid, fail_rounds=0)
                once, kept = (shlex.quote(str(self.tmp / f"{n}-{iid}")) for n in ("once", "kept"))
                p = '"$PDCA_BUNDLE/patch.diff"'
                edit = (f'cp {p} {kept}; sleep 0.1; echo "# changed" >> {p}; cp {kept} {p}' if back
                        else f'echo "# changed" >> {p}')
                chk = self.cfg.gates_checks[row]
                chk["cmd"] = f'{chk["cmd"]} && {{ test -e {once} || {{ touch {once}; {edit}; }}; }}'
                err = self._wave(d, max_passes=1 if row == 0 else 2)
                self.assertEqual([s for s in self.signoff_saw if s[0] == d.name], [])
                if row == 0:
                    self.assertEqual(state.state(d), state.BUILT)
                    self.assertIsNone(_rows(d))                       # no record at all
                    self.assertEqual((d / "patch.diff").read_bytes(), (d / SNAPSHOT).read_bytes())
                    self.assertEqual(self._runs(d), [])
                    said = [ln for ln in err.splitlines()
                            if ln.startswith(f"gates: {d.name} — gate run refused:")]
                    self.assertEqual(len(said), 1, err)
                    self.assertIn('"patch.diff"', said[0])
                    rc, out = self._cli_run(d)                        # the next Check
                    self.assertEqual(rc, 0, out)
                    self.assertEqual(self._runs(d), ["0"])
                    self.assertEqual(_pending(d), [])
                    _tick_all(d)
                    self.assertEqual(_blockers(d), [])
                else:
                    self.assertEqual(self._runs(d), ["0"])
                    self.assertEqual(_pending(d), [SETTLED_ID])
                    shutil.copyfile(d / SNAPSHOT, d / "patch.diff")
                    rc, out = self._cli_run(d)
                    self.assertEqual(rc, 0, out)
                    self.assertEqual(self._runs(d), ["0", "0"])
                    self.assertEqual(_pending(d), [])

    def test_e_pdca_run_never_defers(self) -> None:
        # Guard: `cfg.auto_iterate` is also what plain `pdca run` reads (config.py:760-762).
        # Nor does a wave that deferred earlier in the same process leave it anything to read.
        self._wave(self._scenario("SREW", fail_rounds=0), max_passes=2)
        d = self._scenario("SRE")
        self.assertTrue(self.cfg.auto_iterate)
        seen = len(self.review_saw)
        with mock.patch.object(leaves, "run_review", self._review), \
                redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            final = driver.run_issue(d, self.cfg)
        self.assertEqual(final, state.AWAITING_SIGNOFF)
        self.assertEqual(self._runs(d), ["0"])
        self.assertEqual(_pending(d), [])
        self.assertEqual(sorted(p.name for p in d.glob("check-settle.*")), [])
        self.assertEqual(self.review_saw[seen:], [[]])

    def test_e_prime_a_wave_with_auto_iterate_off_never_defers(self) -> None:
        self.cfg.auto_iterate = False
        d = self._scenario("SREP")
        self._wave(d, max_passes=2)
        self.assertEqual(self._runs(d), ["0"])
        self.assertEqual(self.review_saw, [[]])
        self.assertEqual(sorted(p.name for p in d.glob("check-settle.*")), [])

    def test_f_a_gating_pending_row_never_rolls_up_green(self) -> None:
        green = gates._row("C4 verify", "pass", "true", rule_id=GATING_ID, gating=True,
                           element="C4")
        gating = gates._row("T2 slow audit", PENDING, "slow", rule_id=SETTLED_ID, gating=True,
                            element="T2")
        advisory = {**gating, "gating": False}

        def overall(rows: list[dict]) -> str:
            return gates._finalize(rows, name="x", write_to=None)["overall"]

        self.assertEqual(overall([green, gating]), "unverifiable")
        self.assertEqual(overall([green, advisory]), overall([green]))

    def test_g_a_rounds_value_that_cannot_be_read_runs_every_round(self) -> None:
        d = self._scenario("SRG", rounds="setled")
        err = self._wave(d)
        self.assertEqual(self._runs(d), ["0", "1", "2"])
        warned = [ln for ln in err.splitlines() if "setled" in ln and SETTLED_ID in ln]
        self.assertTrue(warned, err)
        # Named by a Check that defers nothing as well (`pdca run`), not by a deferring one only.
        e = self._scenario("SRGR", rounds="setled")
        out = io.StringIO()
        with mock.patch.object(leaves, "run_review", self._review), \
                redirect_stderr(out), redirect_stdout(io.StringIO()):
            driver.run_issue(e, self.cfg)
        warned = [ln for ln in out.getvalue().splitlines() if "setled" in ln and SETTLED_ID in ln]
        self.assertTrue(warned, out.getvalue())

    def test_i1_pdca_run_settles_rows_an_interrupted_flow_left_pending(self) -> None:
        for iid, marker in (("SRI1", True), ("SRI1N", False)):
            with self.subTest(marker=marker):
                d = self._interrupted(iid)
                if not marker:
                    (d / MARKER).unlink()
                rc, out = self._cli_run(d)
                self.assertEqual(rc, 0, out)
                self.assertEqual(self._runs(d), ["0"])          # ran once
                self.assertEqual(_pending(d), [])
                self.assertFalse((d / MARKER).exists())
        self.assertIn(MARKER, state.DOWNSTREAM_OF_BRIEF)
        self.assertIn(SNAPSHOT, state.DOWNSTREAM_OF_BRIEF)

    def test_i1_pdca_run_resumes_a_run_that_died_writing_its_record(self) -> None:
        d = self._died_mid_write("SRIW")
        self.assertEqual(_pending(d), [SETTLED_ID])        # the record still reads whole
        self.assertTrue((d / MARKER).exists())
        rc, out = self._cli_run(d)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self._runs(d), ["0", "0"])        # its first result was lost: re-run
        self.assertEqual(_pending(d), [])
        self.assertFalse((d / MARKER).exists())
        # A record some other writer tore is refused by name, never assembled from.
        t = self._interrupted("SRIWX")
        rec = t / "check-gates.json"
        _accepted_as(t, rec.name, rec.read_text(encoding="utf-8")[:30])
        rc, out = self._cli_run(t)
        self.assertNotEqual(rc, 0)
        self.assertIn("check-gates.json cannot be read", out)
        self.assertTrue((t / MARKER).exists())

    def test_i2_pdca_run_finishes_a_run_that_died_after_the_splice(self) -> None:
        d = self._died_after_splice("SRI2")
        self.assertIn("- T2 slow audit: pending", (d / "SUMMARY.md").read_text())
        rc, out = self._cli_run(d)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self._runs(d), ["0"])                  # nothing re-ran
        summary = (d / "SUMMARY.md").read_text(encoding="utf-8")
        self.assertIn("- T2 slow audit: pass", summary)         # re-assembled
        self.assertNotIn(SETTLED_ID, _section6(d))
        self.assertFalse((d / MARKER).exists())
        self.assertIn(MARKER, state.DOWNSTREAM_OF_BRIEF)
        self.assertIn(SNAPSHOT, state.DOWNSTREAM_OF_BRIEF)

    def test_i3_pdca_run_settles_nothing_under_a_live_runs_claim(self) -> None:
        d = self._interrupted("SRI3")
        with drive_claim.run(self.cfg) as claims:
            self.assertIsNone(claims.take(d))   # the live run holding the bundle
            rc, out = self._cli_run(d)
        self.assertNotEqual(rc, 0)
        self.assertIn("held by another live", out)              # names the claim
        self.assertEqual(_pending(d), [SETTLED_ID])
        self.assertEqual(self._runs(d), [])

    def test_i4_the_wave_settles_whatever_auto_iterate_says(self) -> None:
        d = self._interrupted("SRI4")
        self.cfg.auto_iterate = False
        self._wave(d, max_passes=2)
        self.assertEqual(self._runs(d), ["0"])
        self.assertEqual(_pending(d), [])
        self.assertFalse((d / MARKER).exists())
        self.assertTrue(self.signoff_saw)
        # handed to the sign-off session only once settled
        self.assertEqual(self.signoff_saw, [(d.name, [], False)] * len(self.signoff_saw))

    def test_j_a_settling_run_that_raises_does_not_reach_the_human(self) -> None:
        d = self._scenario("SRJ", fail_rounds=0)
        with self._settled_row_raises() as raised:
            err = self._wave(d)
        self.assertEqual(self.signoff_saw, [])
        self.assertEqual(_pending(d), [SETTLED_ID])
        self.assertIn(d.name, err)
        self.assertIn("pdca run SRJ", err)
        self.assertEqual(raised, [SETTLED_ID])                  # not retried within the run


class PinnedBaseLane(unittest.TestCase):
    """Leg (h): a real git target with `[driver].worktree` on, so each Check round's rows run
    in a lane rebuilt as base + patch. The settled round rebuilds that lane from what the
    round pinned — never from a ref read again, never from a snapshot that is no longer the
    bytes the round recorded."""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.rec = self.tmp / "rec"
        self.rec.mkdir()
        self.origin = self.tmp / "origin.git"
        self.primary = self.tmp / "checkout"
        _git("init", "-q", "--bare", str(self.origin))
        _git("clone", "-q", str(self.origin), str(self.primary))
        p = str(self.primary)
        for key, value in (("user.email", "t@example.com"), ("user.name", "T"),
                           ("commit.gpgsign", "false")):
            _git("-C", p, "config", key, value)
        (self.primary / "f").write_text("base\n", encoding="utf-8")
        _git("-C", p, "add", "-A")
        _git("-C", p, "commit", "-q", "-m", "base")
        _git("-C", p, "branch", "-M", "main")
        _git("-C", p, "push", "-q", "-u", "origin", "main")
        _git("-C", p, "fetch", "-q", "origin")
        root = self.tmp / "instance"
        root.mkdir()
        self.cfg = _stub_config(root, base_remote="origin")
        self.cfg.repo_checkouts = {"org/repo": p}
        self.cfg.worktree = True

    def _read(self, name: str) -> str:
        return (self.rec / name).read_text(encoding="utf-8").strip()

    def _bundle(self, iid: str) -> Path:
        d = self.cfg.bundle(iid)
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            f"- **Slug:** sr-{iid.lower()}\n- **Repo + branch target:** org/repo @ main\n",
            encoding="utf-8")
        return d

    def _wave(self, d: Path, *, max_passes: int, run_one=None) -> str:
        """``flow._drive_wave`` over ``d`` with stub leaves — a Do whose patch applies to the
        target's base, a clean review, a sign-off that records nothing — and ``run_one`` in
        place of ``gates._run_one`` when given. Returns stderr."""
        def do_build(b: Path, cfg: Config) -> None:
            evidence.write(b, "patch.diff", PATCH)   # as Do brings it in (#1289)
            (b / "build-notes.md").write_text("# notes\n", encoding="utf-8")

        def review(b: Path, cfg: Config) -> None:
            (b / "check-review.md").write_text(CLEAN_REVIEW, encoding="utf-8")

        err = io.StringIO()
        with mock.patch.object(leaves, "do_build", do_build), \
                mock.patch.object(leaves, "run_review", review), \
                mock.patch.object(leaves, "run_signoff_batch", lambda cfg, bundles: None), \
                mock.patch.object(gates, "_run_one", run_one or gates._run_one), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            flow._drive_wave(self.cfg, [d], by="t", today=TODAY, max_passes=max_passes)
        return err.getvalue()

    def test_h_the_settled_row_runs_on_the_pinned_base_after_the_base_moved(self) -> None:
        # While the gating row runs in the round that is handed over, it moves the target's
        # base ref with an unrelated commit (as a sibling's fetch into the shared primary
        # would); the settled row still runs on the tree and base that round's rows ran on.
        # Both rows take the verifier's base export, so each is handed the pinned commit.
        q = lambda path: shlex.quote(str(path))  # noqa: E731
        other, primary = self.tmp / "other", q(self.primary)
        move_base = (
            f"git -C {primary} rev-parse origin/main > {q(self.rec / 'before')} && "
            f"git clone -q -b main {q(self.origin)} {q(other)} && "
            f"echo unrelated > {q(other / 'unrelated.txt')} && "
            f"git -C {q(other)} add unrelated.txt && "
            f"git -C {q(other)} -c user.email=t@example.com -c user.name=T "
            "-c commit.gpgsign=false commit -q -m unrelated && "
            f"git -C {q(other)} push -q origin HEAD:main && "
            f"git -C {primary} fetch -q origin && "
            f"git -C {primary} rev-parse origin/main > {q(self.rec / 'advanced')}")
        self.cfg.gates_checks = [
            {"id": "T3-round", "tier": "T3", "label": "round", "scope": "bundle",
             "gating": True, "verifies_base": True,
             "cmd": ('test "$(ls -d "$PDCA_BUNDLE"/iteration-v* 2>/dev/null | wc -l)" -ge 1 '
                     f'|| exit 1; git -C "$PDCA_WORKTREE" rev-parse HEAD > '
                     f"{q(self.rec / 'gating-head')}; "
                     f"printf '%s\\n' {BASE_VAR} > {q(self.rec / 'gating-base')}; "
                     f"test -e {q(self.rec / 'advanced')} || ({move_base})")},
            {"id": SETTLED_ID, "tier": "T2", "label": "slow audit", "scope": "bundle",
             "gating": False, "verifies_base": True, "rounds": SETTLED,
             "cmd": (f"echo run >> {q(self.rec / 'settled-runs')}; "
                     f'git -C "$PDCA_WORKTREE" rev-parse HEAD > {q(self.rec / "settled-head")}; '
                     f'cat "$PDCA_WORKTREE/added.txt" > {q(self.rec / "settled-tree")}; '
                     f"printf '%s\\n' {BASE_VAR} > {q(self.rec / 'settled-base')}")},
        ]
        d = self._bundle("SRH")
        log = self._wave(d, max_passes=3)

        self.assertEqual(len(state.iteration_archives(d)), 1, log)   # round 1 only
        self.assertEqual(self._read("settled-runs").split(), ["run"], log)
        recorded = [r["rule_id"] for where in [d, *(a for _n, a in state.iteration_archives(d))]
                    for r in _rows(where) or []]
        self.assertNotIn("worktree-mismatch", recorded, log)
        before, advanced = self._read("before"), self._read("advanced")
        self.assertNotEqual(before, advanced)                        # the base did move
        self.assertEqual(self._read("settled-head"), self._read("gating-head"))
        self.assertEqual(self._read("settled-tree"), "settled")      # the round's patch applied
        base = self._read("settled-base")
        self.assertRegex(base, r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")   # a commit id, not a ref
        self.assertEqual(base, before)
        self.assertNotEqual(base, advanced)
        self.assertEqual(self._read("gating-base"), before)          # the every-round verifier

    def _owed(self, iid: str) -> Path:
        """A lane bundle whose settling run died before its settled row ran: the row is owed."""
        self.cfg.gates_checks = [
            {"id": "T3-ok", "tier": "T3", "label": "ok", "scope": "bundle", "gating": True,
             "verifies_base": False, "cmd": "true"},
            {"id": SETTLED_ID, "tier": "T2", "label": "slow audit", "scope": "bundle",
             "gating": False, "rounds": SETTLED,
             "cmd": f'cat "$PDCA_WORKTREE/added.txt" >> {shlex.quote(str(self.rec / "seen"))}'},
        ]
        d = self._bundle(iid)
        real = gates._run_one

        def run_one(chk: dict, **kw):
            if chk.get("id") == SETTLED_ID:
                raise RuntimeError("the settling run died")
            return real(chk, **kw)

        log = self._wave(d, max_passes=2, run_one=run_one)
        self.assertEqual(_pending(d), [SETTLED_ID], log)
        return d

    def _cli_run(self, iid: str) -> str:
        out = io.StringIO()
        with redirect_stderr(out), redirect_stdout(out):
            cli._run(self.cfg, iid)
        return out.getvalue()

    def test_h_a_snapshot_that_is_not_the_recorded_bytes_is_never_built(self) -> None:
        # The run settling the round dies, leaving the settled row owed; then the snapshot
        # alone is replaced by another patch that still applies. The run that settles it
        # rebuilds the lane from no such bytes: it fails closed, as for any tree it cannot
        # rebuild, and the row never runs on content the rest of the matrix never saw.
        d = self._owed("SRHS")
        (d / SNAPSHOT).write_text(PATCH.replace("+settled", "+other bytes"), encoding="utf-8")
        out = self._cli_run("SRHS")
        self.assertFalse((self.rec / "seen").exists(), out)   # never ran on them
        self.assertEqual(_row(d, "worktree-mismatch")["result"], "fail", out)
        self.assertEqual(_row(d, SETTLED_ID)["result"], "unverifiable")

    def test_h_b_a_lane_rebuild_failing_with_no_message_still_resolves_the_row(self) -> None:
        # The settling run's lane rebuild fails with an error that carries no message. The row
        # is still resolved (`unverifiable`, the error's type as its reason) and the run ends,
        # instead of raising on every `pdca run` with the marker left in place.
        d = self._owed("SRHE")
        real = gates.worktree.for_gate

        def for_gate(b: Path, cfg: Config, hold=None, **pin):
            if "base_commit" in pin:   # the settling run's rebuild
                raise OSError()
            return real(b, cfg, hold, **pin)

        with mock.patch.object(gates.worktree, "for_gate", for_gate):
            out = self._cli_run("SRHE")
        row = _row(d, SETTLED_ID)
        self.assertEqual(row["result"], "unverifiable", out)
        self.assertIn("OSError", row["path_line"])
        self.assertFalse((d / MARKER).exists())


if __name__ == "__main__":
    unittest.main()
