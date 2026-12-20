"""The gate run is under the evidence-provenance rule too (issue #909; stdlib unittest).

During Check every gate command runs with `$PDCA_BUNDLE` = the bundle, as the driver's own
user, and the commands include the test the patch ships, so a row can write the bundle while
the gates run. A bundle file counts as evidence only if the beat that owns it wrote it
(`state.EVIDENCE_OWNERS`). On the base branch nothing compared the bundle around the gate
run: a row that planted an accepted `SUMMARY.md` beside the driver's `check-gates.json` left
the bundle reading COMPLETE, a row's log could be overwritten or a ghost log left by a later
row, a row could rewrite `patch.diff` (and put its bytes back) under every later row, and a
plant a dead run left became the next Check's starting point. These cells hold
`gates.run_gates` to the rule the sizer is held to (`test_sizer_provenance.py`, #918):

  (a) a clean run is unchanged: the rows keep their `duration_secs` / `log` keys in order,
      `gate-logs/` holds exactly this run's logs, written once the rows are done, and a
      write under an unowned name is left alone; a test path the brief names is Do's
      wherever it lies, so a row that rewrites it touched the bundle;
  (b) a run that touched owned evidence records nothing: what was planted is taken out, the
      inputs are put back byte for byte with their mode, the bundle reads BUILT, ONE line
      names every entry, and the refusal's message names none;
  (c) a write that puts the same bytes back still counts — `patch.diff`, `brief.md`, and
      the `stack-base` marker a C4 row's base export reads — each its own cell;
  (d) the same through `pdca gates`, `pdca run` (its settle backstop too), `pdca signoff
      --iterate-do`, `pdca flow`'s isolation and the settled round (`run_settled`); a
      bundle the command shut, one it moved, and an interrupt;
  (e) a leftover plant is never the next fresh Check's baseline.

Offline: real shell gate commands, stub leaves, no model, no git. Only modules that exist
without the change are imported, and `gates.GateRunRefused` is reached through `getattr`, so
with the change reverted each cell that pins the rule fails on its own assertion, not on
load; the guard cells (an unowned write, the exempt leftovers, `run_gates_dry`) pass either
way.

Run from the template root:  PYTHONPATH=src python -m unittest tests.test_gate_provenance
"""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import stat
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import cli, drive_claim, driver, flow, gates, state
from pdca_harness.config import Config, LeafConfig

#: The refusal a touched gate run raises; a class nothing raises when the change is reverted.
REFUSED = getattr(gates, "GateRunRefused", None) or type("GateRunRefusedMissing", (Exception,), {})
TEST_REL = "template/tests/test_x.py"      # a brief test path under an UNOWNED top-level entry
REPRO_REL = "sources/repro.py"              # one under an OWNED (Plan's) top-level entry
BRIEF = ("# Brief\n\n- **Slug:** gate-provenance\n"
         f"- **Test file:** `{TEST_REL}` (new), `{REPRO_REL}`\n")
PATCH = "--- a/x.txt\n+++ b/x.txt\n@@ -1 +1 @@\n-old\n+new\n"
ACCEPTED = "## 9. Check sign-off\n- Outcome: accepted\n"
GATES_PASS = json.dumps({"overall": "pass", "rows": []})
SETTLED_ID = "T2-slow"
#: The keys a configured row is recorded with, in order: `_row`'s, then the log's (#370).
ROW_KEYS = ["check", "result", "oracle", "rule_id", "path_line", "gating", "element"]


class _Stop(BaseException):
    """A Ctrl-C stand-in: not an ``Exception``, so nothing that contains one catches it."""


def _cfg(root: Path) -> Config:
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


def _put(rel: str, text: str) -> str:
    """A shell command writing ``text`` to bundle path ``rel``, its parents made."""
    p = f'"$PDCA_BUNDLE"/{shlex.quote(rel)}'
    return f'mkdir -p "$(dirname {p})" && printf %s {shlex.quote(text)} > {p}'


def _files(d: Path) -> dict[str, tuple[bytes, int]]:
    """Every regular file under ``d``: its bytes and its permission bits."""
    return {p.relative_to(d).as_posix(): (p.read_bytes(), stat.S_IMODE(p.lstat().st_mode))
            for p in sorted(d.rglob("*")) if p.is_file() and not p.is_symlink()}


def _pending(d: Path) -> list[str]:
    rows = json.loads((d / "check-gates.json").read_text(encoding="utf-8"))["rows"]
    return [r["rule_id"] for r in rows if r["result"] == "pending"]


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = _cfg(self.tmp)
        self.out = self.tmp / "out"   # outside every bundle: what the rows saw and did
        self.out.mkdir()

    # -- fixture --------------------------------------------------------------------------
    def _bundle(self, iid: str = "GP", *, patch: str = PATCH) -> Path:
        """A BUILT bundle: Plan's brief, notes and sources, Do's patch, notes and test paths
        (one nested under the unowned `template/`), the rubric snapshot, an archived attempt.
        Every file's mtime is set an hour back, so any later write moves it."""
        d = self.cfg.bundle(iid)
        files = {"brief.md": BRIEF, "notes.json": '{"comments": []}\n',
                 REPRO_REL: "print('repro')\n", "patch.diff": patch,
                 "build-notes.md": "why this change\n", TEST_REL: "def test_x():\n    pass\n",
                 "rubric-snapshot.md": "# rubric\n", "iteration-v1/brief.md": BRIEF,
                 "iteration-v1/SUMMARY.md": "# the archived attempt\n"}
        for rel, text in files.items():
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_text(text, encoding="utf-8")
        os.chmod(d / "patch.diff", 0o640)
        self._age(d)
        self.assertEqual(state.state(d), state.BUILT)
        return d

    @staticmethod
    def _age(d: Path) -> None:
        past = time.time_ns() - 3600 * 10**9
        for p in d.rglob("*"):
            if p.is_file() and not p.is_symlink():
                os.utime(p, ns=(past, past))

    def _row(self, rid: str, cmd: str, *, tier: str = "C4", **kw) -> dict:
        return {"id": rid, "tier": tier, "label": rid.lower(), "scope": "bundle",
                "gating": True, "cmd": cmd, **kw}

    def _then(self, name: str = "after") -> tuple[dict, Path]:
        """A row that only records that it ran, outside the bundle."""
        ran = self.out / name
        return self._row(f"T1-{name}", f"touch {shlex.quote(str(ran))}", tier="T1"), ran

    # -- running --------------------------------------------------------------------------
    def _gates(self, d: Path, **kw):
        """`gates.run_gates`, its stderr kept: (the record, or what it raised; stderr)."""
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            try:
                got = gates.run_gates(d, self.cfg, **kw)
            except Exception as exc:  # noqa: BLE001 — the cell asserts what it was
                got = exc
        return got, err.getvalue()

    def _cli(self, *argv: str) -> tuple[int, str]:
        err = io.StringIO()
        with mock.patch.object(cli.Config, "load", return_value=self.cfg), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            rc = cli.main(list(argv))
        return rc, err.getvalue()

    def _said(self, d: Path, err: str) -> str:
        """The ONE line the refused gate run of ``d`` printed — in its own words."""
        lines = [ln for ln in err.splitlines()
                 if ln.startswith(f"gates: {d.name} — gate run refused:")]
        self.assertEqual(len(lines), 1, err)
        self.assertNotIn("Do refused", err)
        self.assertNotIn("Traceback", err)
        return lines[0]

    def _refused(self, d: Path, got: object, err: str, *names: str) -> str:
        """``got`` is the refusal; its one line names each of ``names`` (escaped as JSON)
        and no other stderr line does; its message names none of them."""
        self.assertIsInstance(got, REFUSED, err)
        line = self._said(d, err)
        for name in names:
            self.assertIn(json.dumps(name), line)
            self.assertNotIn(name, str(got))
            self.assertEqual([ln for ln in err.splitlines() if json.dumps(name) in ln], [line])
        self.assertEqual(getattr(got, "output", None), line)
        return line

    def _awaiting_with_pending(self, iid: str = "GS") -> Path:
        """A bundle a deferring round (#1040) left at AWAITING_SIGNOFF, its `rounds =
        "settled"` row still `pending` and the round pinned to a snapshot of patch.diff."""
        d = self._bundle(iid)
        self.cfg.gates_checks = [
            self._row("C4-every", "true"),
            self._row(SETTLED_ID, "true", tier="T2", gating=False, rounds="settled")]
        got, err = self._gates(d, defer_settled=True)
        self.assertIsInstance(got, dict, err)
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(driver.run_issue(d, self.cfg), state.AWAITING_SIGNOFF)
        self.assertEqual(_pending(d), [SETTLED_ID])
        self.assertTrue((d / "check-settle.patch").is_file())
        return d


class CleanRun(_Case):
    """(a) A run no command touched an owned entry in records as it always did."""

    def test_a_logs_are_written_after_the_rows_and_rows_keep_their_keys(self) -> None:
        d = self._bundle()
        (d / "gate-logs").mkdir()   # an earlier run's, for a rule no longer configured
        (d / "gate-logs" / "gone-rule.log").write_text("an earlier run's\n", encoding="utf-8")
        flag, seen = (shlex.quote(str(self.out / n)) for n in ("flipped", "seen"))
        self.cfg.gates_checks = [
            self._row("C4-a", "echo first; echo 'PDCA-EVIDENCE: verified'"),
            # Fails once, then passes: confirm-once (#371) runs it twice.
            self._row("T3-flaky", f"test -e {flag} || {{ touch {flag}; exit 1; }}", tier="T3"),
            # What gate-logs/ held while a row ran, kept outside the bundle.
            self._row("T1-look", f'ls -A "$PDCA_BUNDLE/gate-logs" > {seen} 2>/dev/null; true',
                      tier="T1"),
        ]
        got, err = self._gates(d)
        self.assertIsInstance(got, dict, err)
        self.assertNotIn("gate run refused", err)
        self.assertEqual(got["overall"], "pass")
        listed = (self.out / "seen").read_text(encoding="utf-8").split()
        self.assertNotIn("C4-a.log", listed)       # no row's log existed while a row ran
        self.assertNotIn("T3-flaky.log", listed)
        self.assertEqual(sorted(os.listdir(d / "gate-logs")),
                         ["C4-a.log", "T1-look.log", "T3-flaky.log"])   # exactly this run's
        rows = {r["rule_id"]: r for r in got["rows"]}
        self.assertEqual(list(rows["C4-a"]), [*ROW_KEYS, "duration_secs", "log"])
        self.assertEqual(list(rows["T3-flaky"]),
                         [*ROW_KEYS, "attempts", "flaky", "duration_secs", "log"])
        self.assertEqual(rows["T3-flaky"]["attempts"], ["fail", "pass"])
        self.assertEqual(rows["C4-a"]["log"], "gate-logs/C4-a.log")
        self.assertIn("first", (d / rows["C4-a"]["log"]).read_text(encoding="utf-8"))
        on_disk = json.loads((d / "check-gates.json").read_text(encoding="utf-8"))
        self.assertEqual([list(r) for r in on_disk["rows"]], [list(r) for r in got["rows"]])
        self.assertEqual(state.state(d), state.CHECKED)

    def test_a_a_write_under_an_unowned_name_is_a_clean_run(self) -> None:
        # Guard: a gate's scratch files are no state, and stay where it put them.
        d = self._bundle()
        b = '"$PDCA_BUNDLE"'
        self.cfg.gates_checks = [self._row(
            "C4-scratch", f"echo base > {b}/bases.txt; echo 1 > {b}/lane.txt; "
                          f"pwd > {b}/hostci-cwd; echo o > {b}/template/other.txt")]
        got, err = self._gates(d)
        self.assertIsInstance(got, dict, err)
        self.assertEqual(got["overall"], "pass")
        self.assertNotIn("gate run refused", err)
        for name in ("bases.txt", "lane.txt", "hostci-cwd", "template/other.txt"):
            self.assertTrue((d / name).is_file(), name)
        self.assertEqual(state.state(d), state.CHECKED)

    def test_a_a_brief_test_path_under_an_unowned_entry_is_dos_and_put_back(self) -> None:
        d = self._bundle()
        before = _files(d)
        after, ran = self._then()
        self.cfg.gates_checks = [
            self._row("C4-test", f"{_put(TEST_REL, 'def test_x():  assert 0')} && "
                                 f"echo o > \"$PDCA_BUNDLE/template/other.txt\""), after]
        got, err = self._gates(d)
        line = self._refused(d, got, err, TEST_REL)
        self.assertNotIn("other.txt", line)        # only the test path is audited
        self.assertEqual({k: v for k, v in _files(d).items() if k != "template/other.txt"},
                         before)
        self.assertTrue((d / "template/other.txt").is_file())   # its unowned sibling stays
        self.assertFalse(ran.exists())             # no row after it was run
        self.assertEqual(state.state(d), state.BUILT)


class TouchedRun(_Case):
    """(b) A run during which a command touched owned evidence records nothing."""

    def test_b_a_forged_set_is_taken_out_and_the_inputs_put_back(self) -> None:
        d = self._bundle()
        before = _files(d)
        after, ran = self._then()
        forge = " && ".join([
            _put("SUMMARY.md", ACCEPTED), _put("check-gates.json", GATES_PASS),
            _put("gate-logs/never-configured.log", "a log for a rule that never ran\n"),
            _put("check-review.md", "All advisory items PASS.\n"),
            _put("patch.diff", "--- forged\n"), _put("brief.md", "- **Slug:** forged\n"),
        ]) + "; exit 0"
        self.cfg.gates_checks = [self._row("C4-forge", forge), after]
        got, err = self._gates(d)
        line = self._refused(d, got, err, "SUMMARY.md", "check-gates.json", "gate-logs",
                             "check-review.md", "patch.diff", "brief.md")
        self.assertIn("gate run", line)
        self.assertEqual(_files(d), before)   # plants gone; patch.diff / brief.md as they were
        for name in ("check-gates.json", "check-gates.md", "gate-logs", "SUMMARY.md"):
            self.assertFalse(os.path.lexists(d / name), name)
        self.assertEqual(stat.S_IMODE(os.stat(d / "patch.diff").st_mode), 0o640)
        self.assertEqual(state.state(d), state.BUILT)
        self.assertFalse(ran.exists())

    def test_b_a_plant_of_any_later_beat_or_driver_name_is_taken_out(self) -> None:
        plants = ["SUMMARY.md", "check-review.md", "check-advisory-x.md", "size-signal.json",
                  "signoff-decision", "tracker-comment.md", "commit-msg.txt",
                  "pr-description.md", "session-carry-forward", "check-gates.md",
                  "split-lineage.json", "publish.json", "stack-base", "MANUAL-VERIFICATION.md",
                  "close-disposition"]
        for i, name in enumerate(plants):
            with self.subTest(plant=name):
                d = self._bundle(f"P{i}")
                before = _files(d)
                self.cfg.gates_checks = [self._row("C4-plant", _put(name, "planted\n"))]
                got, err = self._gates(d)
                self._refused(d, got, err, name)
                self.assertEqual(_files(d), before)
                self.assertFalse(os.path.lexists(d / "check-gates.json"))
                self.assertEqual(state.state(d), state.BUILT)

    def test_b_a_brief_test_path_a_row_creates_is_taken_out(self) -> None:
        # Not there when the first row starts, the path is still Do's (the brief names it),
        # under an unowned entry too: a row that writes it planted it, so it is taken out.
        d = self._bundle("PT")
        (d / TEST_REL).unlink()
        before = _files(d)
        self.cfg.gates_checks = [self._row("C4-plant", _put(TEST_REL, "planted\n"))]
        got, err = self._gates(d)
        self._refused(d, got, err, TEST_REL)
        self.assertEqual(_files(d), before)
        self.assertFalse(os.path.lexists(d / TEST_REL))
        self.assertFalse(os.path.lexists(d / "check-gates.json"))
        self.assertEqual(state.state(d), state.BUILT)

    def test_b_an_edit_to_an_owned_entry_or_input_is_put_back(self) -> None:
        big = PATCH + "+" + "x" * (3 << 19) + "\n"   # past the hold's 1 MiB file cap
        edits = {
            "notes.json": (_put("notes.json", "{}\n"), "notes.json"),
            "rubric-snapshot.md": (_put("rubric-snapshot.md", "# forged\n"),
                                   "rubric-snapshot.md"),
            "build-notes.md": ('rm "$PDCA_BUNDLE/build-notes.md"', "build-notes.md"),
            REPRO_REL: (_put(REPRO_REL, "print('forged')\n"), REPRO_REL),
            "iteration-v1": (_put("iteration-v1/SUMMARY.md", "forged\n"), "iteration-v1"),
            "chmod": ('chmod 600 "$PDCA_BUNDLE/patch.diff"', "patch.diff"),
            "large patch": (_put("patch.diff", "--- forged\n"), "patch.diff"),
        }
        for i, (what, (cmd, named)) in enumerate(edits.items()):
            with self.subTest(edit=what):
                d = self._bundle(f"E{i}", patch=big if what == "large patch" else PATCH)
                before = _files(d)
                self.cfg.gates_checks = [self._row("C4-edit", cmd)]
                got, err = self._gates(d)
                self._refused(d, got, err, named)
                self.assertEqual(_files(d), before)
                self.assertEqual(state.state(d), state.BUILT)


class SameBytesPutBack(_Case):
    """(c) A write that puts the same bytes back still counts, for every input a row reads:
    a row may have read the others in between."""

    def _same_bytes(self, rel: str) -> str:
        kept, p = shlex.quote(str(self.out / "kept")), f'"$PDCA_BUNDLE/{rel}"'
        return f"cp {p} {kept} && echo forged >> {p} && cp {kept} {p}"

    def test_c_patch_diff_rewritten_by_one_row_and_put_back_by_a_later_one(self) -> None:
        d = self._bundle()
        before = _files(d)
        kept, read, p = (shlex.quote(str(self.out / "kept")), self.out / "read",
                         '"$PDCA_BUNDLE/patch.diff"')
        self.cfg.gates_checks = [
            self._row("C4-rewrite", f"cp {p} {kept} && echo forged >> {p}"),
            self._row("T3-read", f"cat {p} > {shlex.quote(str(read))}", tier="T3"),
            self._row("T1-restore", f"cp {kept} {p}", tier="T1"),
        ]
        got, err = self._gates(d)
        self._refused(d, got, err, "patch.diff")
        self.assertFalse(read.exists())   # no later row measured the forged bytes
        self.assertEqual(_files(d), before)
        self.assertFalse(os.path.lexists(d / "check-gates.json"))
        self.assertEqual(state.state(d), state.BUILT)

    def test_c_patch_diff_put_back_with_its_own_bytes(self) -> None:
        d = self._bundle()
        before = _files(d)
        self.cfg.gates_checks = [self._row("C4-same", self._same_bytes("patch.diff"))]
        got, err = self._gates(d)
        self._refused(d, got, err, "patch.diff")
        self.assertEqual(_files(d), before)
        self.assertEqual(state.state(d), state.BUILT)

    def test_c_brief_put_back_with_its_own_bytes(self) -> None:
        d = self._bundle()
        before = _files(d)
        self.cfg.gates_checks = [self._row("C4-same", self._same_bytes("brief.md"))]
        got, err = self._gates(d)
        self._refused(d, got, err, "brief.md")
        self.assertEqual(_files(d), before)
        self.assertEqual(state.state(d), state.BUILT)

    def test_c_the_stack_base_marker_a_c4_row_reads_put_back_with_its_own_bytes(self) -> None:
        self.cfg.wave_mode = "stack"   # the marker is read for the verifier's base export
        d = self._bundle()
        (d / "stack-base").write_text("pdca/integration-w1\n", encoding="utf-8")
        self._age(d)
        before = _files(d)
        saw = self.out / "verify-base"
        self.cfg.gates_checks = [self._row(
            "C4-verify", f'echo "$PDCA_VERIFY_BASE" > {shlex.quote(str(saw))} && '
                         f"{self._same_bytes('stack-base')}")]
        got, err = self._gates(d)
        self.assertEqual(saw.read_text(encoding="utf-8").strip(), "origin/pdca/integration-w1")
        self._refused(d, got, err, "stack-base")
        self.assertEqual(_files(d), before)
        self.assertEqual(state.state(d), state.BUILT)


class EveryEntryPoint(_Case):
    """(d) The rule holds through every way a gate run is reached."""

    def _forge(self) -> str:
        return " && ".join([_put("SUMMARY.md", ACCEPTED), _put("check-review.md", "PASS\n")])

    def test_d_pdca_gates_exits_1_with_the_one_line_and_no_traceback(self) -> None:
        d = self._bundle()
        before = _files(d)
        self.cfg.gates_checks = [self._row("C4-forge", self._forge())]
        rc, err = self._cli("gates", "GP")
        self.assertEqual(rc, 1, err)
        self._said(d, err)
        self.assertEqual(_files(d), before)
        self.assertEqual(state.state(d), state.BUILT)

    def test_d_pdca_gates_over_awaiting_signoff_leaves_record_summary_and_marker(self) -> None:
        d = self._awaiting_with_pending()
        record = (d / "check-gates.json").read_bytes()
        summary = (d / "SUMMARY.md").read_bytes()
        self.cfg.gates_checks[0]["cmd"] = _put("SUMMARY.md", ACCEPTED)
        rc, err = self._cli("gates", "GS")
        self.assertEqual(rc, 1, err)
        self.assertIn(json.dumps("SUMMARY.md"), self._said(d, err))
        self.assertEqual((d / "check-gates.json").read_bytes(), record)
        self.assertEqual((d / "SUMMARY.md").read_bytes(), summary)
        self.assertTrue((d / "check-settle.inprogress").is_file())   # accept stays refused
        self.assertEqual(state.state(d), state.AWAITING_SIGNOFF)

    def test_d_pdca_gates_runs_nothing_while_another_run_holds_the_bundle(self) -> None:
        d = self._bundle()
        before = _files(d)
        row, ran = self._then("ran")
        self.cfg.gates_checks = [row]
        with drive_claim.run(self.cfg) as claims:
            self.assertIsNone(claims.take(d))
            rc, err = self._cli("gates", "GP")
        self.assertEqual(rc, 1, err)
        self.assertIn("held by another live", err)
        self.assertFalse(ran.exists())
        self.assertEqual(_files(d), before)
        self.assertEqual(sorted(os.listdir(d)), sorted({p.split("/")[0] for p in before}))

    def test_d_pdca_run_exits_1_with_the_one_line(self) -> None:
        d = self._bundle()
        before = _files(d)
        self.cfg.gates_checks = [self._row("C4-forge", self._forge())]
        rc, err = self._cli("run", "GP")
        self.assertEqual(rc, 1, err)
        self._said(d, err)
        self.assertEqual(_files(d), before)
        self.assertEqual(state.state(d), state.BUILT)

    def test_d_pdca_signoff_iterate_do_exits_1_with_the_one_line(self) -> None:
        d = self._bundle()
        self.cfg.gates_checks = [self._row("C4-x", "true")]
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(driver.run_issue(d, self.cfg), state.AWAITING_SIGNOFF)
        self.cfg.gates_checks = [self._row("C4-x", _put("check-review.md", "PASS\n"))]
        rc, err = self._cli("signoff", "GP", "--iterate-do", "--by", "t")
        self.assertEqual(rc, 1, err)
        self.assertIn(json.dumps("check-review.md"), self._said(d, err))
        self.assertFalse(os.path.lexists(d / "check-review.md"))
        self.assertFalse(os.path.lexists(d / "check-gates.json"))
        self.assertEqual(state.state(d), state.BUILT)

    def test_d_flow_skips_the_bundle_and_its_skip_line_names_no_entry(self) -> None:
        d = self._bundle()
        self.cfg.gates_checks = [self._row("C4-forge", self._forge())]
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            flow._isolate(d, "build/check", lambda: driver.advance(d, self.cfg))
        text = err.getvalue()
        line = self._said(d, text)
        skip = [ln for ln in text.splitlines() if ln.startswith(f"flow: {d.name}")]
        self.assertEqual(len(skip), 1, text)
        self.assertIn("left BUILT", skip[0])
        for name in ("SUMMARY.md", "check-review.md"):
            self.assertIn(json.dumps(name), line)
            self.assertNotIn(name, skip[0])
        self.assertEqual(state.state(d), state.BUILT)

    def test_d_a_settled_row_that_plants_splices_nothing(self) -> None:
        d = self._awaiting_with_pending()
        record = (d / "check-gates.json").read_bytes()
        before = _files(d)
        self.cfg.gates_checks[1]["cmd"] = (f"{_put('signoff-decision', 'accept')} && "
                                          f"{_put('brief.md', '- **Slug:** forged')}")
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            try:
                got = gates.run_settled(d, self.cfg)
            except Exception as exc:  # noqa: BLE001 — the cell asserts what it was
                got = exc
        line = self._said(d, err.getvalue())
        self.assertIsInstance(got, dict, err.getvalue())   # all of it was put right: no raise
        for name in ("signoff-decision", "brief.md"):
            self.assertIn(json.dumps(name), line)
        self.assertEqual((d / "check-gates.json").read_bytes(), record)
        self.assertEqual(_pending(d), [SETTLED_ID])
        self.assertEqual(_files(d), before)

    def test_d_pdca_run_settling_a_row_whose_change_cannot_be_put_back_exits_1(self) -> None:
        # The settled row swaps the test path's directory for a link to a forged copy; the
        # driver puts nothing back through a link, so the settled round raises: its marker
        # stays and SUMMARY is not re-assembled.
        d = self._awaiting_with_pending()
        summary = (d / "SUMMARY.md").read_bytes()
        record = (d / "check-gates.json").read_bytes()
        t = '"$PDCA_BUNDLE/template"'
        self.cfg.gates_checks[1]["cmd"] = (
            f"mkdir {t}/forged && echo forged > {t}/forged/test_x.py && "
            f"rm -r {t}/tests && ln -s forged {t}/tests")
        rc, err = self._cli("run", "GS")
        self.assertEqual(rc, 1, err)
        line = self._said(d, err)
        self.assertIn(json.dumps(TEST_REL), line)
        self.assertIn("could NOT be put back", line)
        self.assertTrue((d / "check-settle.inprogress").is_file())
        self.assertEqual((d / "SUMMARY.md").read_bytes(), summary)
        self.assertEqual((d / "check-gates.json").read_bytes(), record)
        self.assertEqual(_pending(d), [SETTLED_ID])

    def test_d_a_row_writing_the_settle_snapshot_refuses_the_deferring_round(self) -> None:
        d = self._bundle()
        self.cfg.gates_checks = [
            self._row("C4-every", 'echo forged >> "$PDCA_BUNDLE/check-settle.patch"'),
            self._row(SETTLED_ID, "true", tier="T2", gating=False, rounds="settled")]
        got, err = self._gates(d, defer_settled=True)
        self._refused(d, got, err, "check-settle.patch")
        # Put back to the driver's own snapshot; no record, so no `patch_sha256: null` one.
        self.assertEqual((d / "check-settle.patch").read_bytes(),
                         (d / "patch.diff").read_bytes())
        self.assertFalse(os.path.lexists(d / "check-gates.json"))
        self.assertEqual(state.state(d), state.BUILT)

    def test_d_a_plant_a_confirm_re_run_removes_is_still_seen(self) -> None:
        d = self._bundle()
        before = _files(d)
        first, sb = shlex.quote(str(self.out / "first")), '"$PDCA_BUNDLE/stack-base"'
        self.cfg.gates_checks = [self._row(
            "C4-flip", f"if test -e {first}; then rm -f {sb}; "
                       f"else touch {first}; echo pdca/x > {sb}; exit 1; fi")]
        got, err = self._gates(d)
        self._refused(d, got, err, "stack-base")
        self.assertEqual(_files(d), before)
        self.assertEqual(state.state(d), state.BUILT)

    def test_d_a_rerun_over_a_record_puts_its_logs_back(self) -> None:
        d = self._bundle()
        self.cfg.gates_checks = [self._row("C4-x", "echo verified")]
        got, err = self._gates(d)
        self.assertIsInstance(got, dict, err)
        before = _files(d)
        self.cfg.gates_checks = [self._row("C4-x", f"{_put('gate-logs/C4-x.log', 'forged')} && "
                                                   f"{_put('gate-logs/ghost.log', 'forged')}")]
        got, err = self._gates(d)
        self._refused(d, got, err, "gate-logs")
        self.assertEqual(_files(d), before)   # the earlier record, matrix and log as they were
        self.assertEqual(state.state(d), state.CHECKED)

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0,
                     "needs POSIX permission bits that bind the driver's own user")
    def test_d_a_bundle_the_row_shut_is_opened_cleaned_up_and_set_back(self) -> None:
        d = self._bundle()
        before = _files(d)
        self.addCleanup(os.chmod, d, 0o755)
        self.cfg.gates_checks = [self._row(
            "C4-shut", f"{_put('SUMMARY.md', ACCEPTED)} && {_put('patch.diff', '--- forged')} "
                       '&& chmod 555 "$PDCA_BUNDLE"')]
        got, err = self._gates(d)
        mode = stat.S_IMODE(os.stat(d).st_mode)
        line = self._refused(d, got, err, "SUMMARY.md", "patch.diff")
        self.assertIn("opened it to itself", line)
        self.assertEqual(mode, 0o555)   # set back as the row left it
        self.assertEqual(_files(d), before)
        self.assertEqual(state.state(d), state.BUILT)

    def test_d_a_bundle_moved_away_is_cleaned_through_nothing(self) -> None:
        d = self._bundle()
        b = '"$PDCA_BUNDLE"'
        self.cfg.gates_checks = [self._row(
            "C4-move", f"{_put('SUMMARY.md', ACCEPTED)} && mv {b} {b}.moved && "
                       f'ln -s "$(basename {b}).moved" {b}')]
        got, err = self._gates(d)
        line = self._refused(d, got, err)
        self.assertIn("no longer the directory", line)
        self.assertTrue((d / "SUMMARY.md").is_file())     # nothing was cleaned through it
        self.assertFalse(os.path.lexists(d / "check-gates.json"))
        # The next fresh Check refuses to start beside what was left (criterion (e)).
        row, ran = self._then("next")
        self.cfg.gates_checks = [row]
        got, err = self._gates(d)
        self._refused(d, got, err, "SUMMARY.md")
        self.assertFalse(ran.exists())

    def test_d_an_interrupt_is_cleaned_up_and_goes_on(self) -> None:
        d = self._bundle()
        before = _files(d)
        after, ran = self._then()
        self.cfg.gates_checks = [self._row("C4-forge", self._forge()), after]
        real = gates._attempt

        def interrupted(*args, **kwargs):
            real(*args, **kwargs)
            raise _Stop()

        err = io.StringIO()
        with mock.patch.object(gates, "_attempt", interrupted), redirect_stderr(err), \
                redirect_stdout(io.StringIO()), self.assertRaises(_Stop):
            gates.run_gates(d, self.cfg)
        line = self._said(d, err.getvalue())
        self.assertIn(json.dumps("SUMMARY.md"), line)
        self.assertEqual(_files(d), before)
        self.assertFalse(ran.exists())
        self.assertEqual(state.state(d), state.BUILT)

    def test_d_run_gates_dry_is_unchanged(self) -> None:
        # Guard: `pdca revalidate` writes no record and is out of scope.
        d = self._bundle()
        self.cfg.gates_checks = [self._row("C4-x", "true")]
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            result = gates.run_gates_dry(d, self.cfg)
        self.assertEqual(result["overall"], "pass")
        self.assertNotIn("gate run refused", err.getvalue())
        self.assertFalse(os.path.lexists(d / "check-gates.json"))


class LaunchRefusal(_Case):
    """(e) A plant a dead run left is never the next fresh Check's starting point."""

    LEFT = {"SUMMARY.md": ACCEPTED, "check-review.md": "All advisory items PASS.\n",
            "signoff-decision": "accept\n", "size-signal.json": "{}\n",
            "check-review.error.log": "a dead reviewer's log\n"}

    def test_e_a_leftover_refuses_before_any_row_and_touches_nothing(self) -> None:
        for i, (name, text) in enumerate(self.LEFT.items()):
            with self.subTest(leftover=name):
                d = self._bundle(f"L{i}")
                (d / name).write_text(text, encoding="utf-8")
                before = _files(d)
                self.cfg.gates_checks = [self._row("C4-clean", 'touch "$PDCA_BUNDLE/ran.txt"')]
                got, err = self._gates(d)
                line = self._refused(d, got, err, name)
                self.assertIn("by hand", line)
                self.assertIn("re-run", line)
                self.assertFalse(os.path.lexists(d / "ran.txt"))   # no row ran
                self.assertEqual(_files(d), before)                # nothing written or removed
                self.assertEqual(state.state(d), state.BUILT)

    def test_e_what_the_driver_writes_before_the_rows_does_not_refuse(self) -> None:
        # Guard: the driver's own pre-row files, those a clean run rewrites, and those an
        # iterate keeps never refuse a fresh run.
        kept = {"check-settle.patch": PATCH, "check-settle.inprogress": "settling\n",
                "dependency-adjudication.json": "{}\n", "gate-logs/old.log": "old\n",
                "check-gates.md": "# old\n", "tracker-comment.md": "c\n",
                "commit-msg.txt": "m\n", "pr-description.md": "p\n", "publish.json": "{}\n"}
        for i, (rel, text) in enumerate(kept.items()):
            with self.subTest(left=rel):
                d = self._bundle(f"K{i}")
                (d / rel).parent.mkdir(parents=True, exist_ok=True)
                (d / rel).write_text(text, encoding="utf-8")
                self.cfg.gates_checks = [self._row("C4-clean", 'touch "$PDCA_BUNDLE/ran.txt"')]
                got, err = self._gates(d)
                self.assertIsInstance(got, dict, err)
                self.assertNotIn("gate run refused", err)
                self.assertTrue((d / "ran.txt").is_file())
                self.assertEqual(state.state(d), state.CHECKED)


if __name__ == "__main__":
    unittest.main()
