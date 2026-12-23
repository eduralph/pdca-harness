"""A deferred gate row is left out of §6 while that gate passes cleanly (#1253; stdlib
unittest).

An auto-iterate round holds the human findings it rebuilds past in `deferred-findings.json`,
and every later §6 lists them. A gate's own row — `<check> FLAKY — …`, `<check> FAILED
(gating) — …`, or `<check> unverifiable — …` in a ledger from before #409 — is listed only while
it still holds: not while every row of exactly that `check` in this round's `check-gates.json`
is a `pass` that is not `flaky`. An entry is plain text, so it can read as the row of more than
one gate. Then it is left out only while all of them are clean, and a gate that is gone is not.
Leaving it out clears nothing: the entry stays in the ledger, and no tick at an iterate retires
a row §6 did not list.

All of it runs through production: §6 from `assemble.assemble_summary`, an iterate from
`driver.advance`, real gate commands and a real auto-iterate round in `RealRounds`. The ledger's
gate rows are the ones assembly itself writes, so a row that is ever reworded fails here.
"""

from __future__ import annotations

import io
import json
import shlex
import shutil
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from pdca_harness import assemble, autoiterate, driver, flow, gates, signoff, state
from pdca_harness.config import Config, LeafConfig

CHECK = "C4 verify"
# A second gate, whose name holds CHECK's and a form word: its rows open like rows of CHECK too.
LONGER = f"{CHECK} FLAKY — retry"
LEDGER = "deferred-findings.json"
ITERATES = ("iterate-do", "iterate-plan")
# A deferred finding that is no gate row, so every §6 lists it.
OTHER = "T5 Judgment — the retry loop swallows the first failure and reports the last one"
# §6 with nothing to clear.
NONE = "- (none — every model-attempted item came back PASS, no always-human item applied)\n"


def _row(result: str = "pass", **changes) -> dict:
    """A gate row as the recorder writes it, with ``changes`` laid over it."""
    return {**gates._row(CHECK, result, "./run-verify.sh", "C4", "evidence line", True, "C4"),
            **changes}


def _flaky(**changes) -> dict:
    return _row(flaky=True, attempts=["fail", "pass"], **changes)


NO_RESULT = {k: v for k, v in _row().items() if k != "result"}

# This round's gate rows, and whether §6 lists a deferred row of CHECK beside them.
ROUNDS = {
    "a clean pass": ([_row()], False),
    "two clean rows sharing the check": ([_row(), _row(rule_id="C4-2")], False),
    "clean, and a gate named alike but for case failed":
        ([_row(), _row("fail", check="C4 Verify")], False),
    "fail": ([_row("fail")], True),
    "unverifiable": ([_row("unverifiable")], True),
    "pending": ([_row("pending")], True),
    "deferred": ([_row("deferred")], True),
    "none": ([_row("none")], True),
    "a pass that needed its confirm re-run": ([_flaky()], True),
    "a row without a result": ([NO_RESULT], True),
    "the first of two rows failed": ([_row("fail"), _row()], True),
    "the second of two rows failed": ([_row(), _row("fail")], True),
    "one of two rows failed, and gates nothing": ([_row(), _row("fail", gating=False)], True),
    "one of two rows has no result": ([_row(), NO_RESULT], True),
    "the gate renamed": ([_row(check="C4 verify-all")], True),
    "the gate renamed in case only": ([_row(check="C4 Verify")], True),
    "the gate renamed in spacing only": ([_row(check="C4  verify")], True),
    "the gate removed": ([], True),
}

# Deferred rows of other gates that read much like a row of CHECK: the row as its gate recorded
# it, this round's gate rows, and whether §6 lists the entry beside them.
LOOKALIKES = {
    "named alike but for case, and gone": (_flaky(check="C4 Verify"), [_row()], True),
    "named alike but for its end, and gone": (_flaky(check=f"{CHECK}-all"), [_row()], True),
    "could be either gate's, both clean":
        (_flaky(check=LONGER), [_row(), _row(check=LONGER)], False),
    "could be either gate's, the one that wrote it is gone":
        (_flaky(check=LONGER), [_row()], True),
    "could be either gate's, the one that wrote it failed":
        (_flaky(check=LONGER), [_row(), _row("fail", check=LONGER)], True),
    "could be either gate's, the other one is gone":
        (_flaky(check=LONGER), [_row(check=LONGER)], True),
    "could be either gate's, the other one failed":
        (_flaky(check=LONGER), [_row("fail"), _row(check=LONGER)], True),
    "its name ends in a form word, and gone":
        (_flaky(check=f"{CHECK} FLAKY —"), [_row()], True),
    # The text alone cannot tell this one from the row of a gate that is gone: fail closed.
    "its evidence reads like a second gate's row":
        (_row("fail", path_line="2 cases unverifiable — no network"), [_row()], True),
}

# Gate records that do not say which gates are clean.
UNREADABLE = {"not JSON": b"{ nope", "not UTF-8": b'{"rows": "\xff"}',
              "no rows": b'{"overall": "pass"}', "not an object": b"[]"}


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = Config(
            root=self.tmp, bundle_root=self.tmp / "results", process_dir=self.tmp / "process",
            templates_dir=self.tmp / "templates", default_branch="main",
            tracker_system="github", tracker_url="", issue_id_example="#1",
            builder=LeafConfig(mode="stub", family="claude"),
            reviewer=LeafConfig(mode="stub", family="codex"), auto_iterate=True)
        self.n = 0

    def _bundle(self, ledger: list[str] | None, rows: list[dict]) -> Path:
        """A bundle assembled over gate ``rows``, holding ``ledger``; its review found nothing."""
        self.n += 1
        d = self.cfg.bundle(f"G{self.n}")
        d.mkdir(parents=True)
        (d / "brief.md").write_text("- **Slug:** g\n", encoding="utf-8")
        (d / "patch.diff").write_text("--- a\n+++ b\n", encoding="utf-8")
        (d / "check-review.md").write_text("No findings.\n", encoding="utf-8")
        if ledger is not None:
            (d / LEDGER).write_text(json.dumps({"items": ledger}), encoding="utf-8")
        self._record(d, rows)
        assemble.assemble_summary(d, self.cfg)
        return d

    @staticmethod
    def _record(d: Path, rows: list[dict]) -> None:
        (d / "check-gates.json").write_text(
            json.dumps({"issue_dir": d.name, "overall": "pass", "rows": rows}), encoding="utf-8")

    @staticmethod
    def _ledger(d: Path) -> list[str]:
        return json.loads((d / LEDGER).read_text(encoding="utf-8"))["items"]

    @staticmethod
    def _listed(d: Path) -> list[str]:
        """The open rows of the assembled §6, their boxes taken off."""
        return [ln.removeprefix("- [ ] ") for ln in signoff.open_needs_human(d / "SUMMARY.md")]

    @staticmethod
    def _section6(d: Path) -> str:
        """The body of the assembled §6, byte for byte."""
        text = (d / "SUMMARY.md").read_text(encoding="utf-8")
        return text.split("\n## 6. NEEDS-HUMAN", 1)[1].split("\n", 1)[1].split("\n## 7.", 1)[0]

    def _deferred_text(self, row: dict) -> str:
        """The §6 row assembly writes for gate row ``row``: the text a round puts in the ledger."""
        [text] = self._listed(self._bundle(None, [row]))
        return text

    def _entries(self) -> list[str]:
        """A deferred row of CHECK in each form, and an advisory bullet that opens like one: the
        ledger holds plain text, so who wrote an entry is not told apart."""
        out = [self._deferred_text(r) for r in (_flaky(), _row("fail"), _row("unverifiable"))]
        for text, form in zip(out, ("FLAKY", "FAILED (gating)", "unverifiable"), strict=True):
            self.assertTrue(text.startswith(f"{CHECK} {form} — "), f"precondition: {text}")
        return [*out, f"{CHECK} FLAKY — the adversary saw it fail on CI as well"]

    def _cases(self) -> Iterator[tuple[str, str, list[dict], bool]]:
        """Every deferred gate row to try: a name for it, its text, this round's gate rows, and
        whether §6 lists it beside them."""
        for entry in self._entries():
            for name, (rows, listed) in ROUNDS.items():
                yield f"{entry[:30]}: {name}", entry, rows, listed
        for name, (wrote, rows, listed) in LOOKALIKES.items():
            yield name, self._deferred_text(wrote), rows, listed


class WhatSection6Lists(_Base):
    """(a) and (d), through `assemble.assemble_summary`."""

    def test_a_gate_row_is_listed_unless_every_gate_it_could_name_is_clean(self) -> None:
        for name, entry, rows, listed in self._cases():
            with self.subTest(name):
                got = self._listed(self._bundle([entry, OTHER], rows))
                self.assertEqual(got.count(entry), int(listed))
                self.assertEqual(got.count(OTHER), 1, "only a gate row is ever left out")

    def test_with_every_entry_left_out_nothing_blocks_accept(self) -> None:
        d = self._bundle(self._entries(), [_row()])
        self.assertEqual(self._section6(d), NONE)
        self.assertEqual(flow.accept_blockers(d), [])

    def test_section6_is_unchanged_where_the_ledger_holds_no_gate_row(self) -> None:
        # Spelled out, not rebuilt from production, so it pins the text of before #1253.
        rows = [OTHER, f"The {CHECK} FLAKY — … row hides a real race",
                f"{CHECK} is slow, and its log does not say why"]   # none is a gate's own row
        for name, ledger, body in (
                ("no ledger", None, NONE),
                ("no gate row", rows, "".join(f"- [ ] {r}\n" for r in rows))):
            with self.subTest(ledger=name):
                self.assertEqual(self._section6(self._bundle(ledger, [_row()])), body)


class WhatATickRetires(_Base):
    """(c), through `driver.advance` on both iterates."""

    def _tick(self, d: Path, row: str, edited: str | None = None) -> None:
        """Tick ``row`` in §6, reworded to ``edited`` if given."""
        summary = d / "SUMMARY.md"
        text = summary.read_text(encoding="utf-8")
        self.assertIn(f"- [ ] {row}\n", text, "precondition: §6 lists the row")
        summary.write_text(text.replace(f"- [ ] {row}\n", f"- [x] {edited or row}\n"),
                           encoding="utf-8")

    def _iterate(self, d: Path, action: str) -> list[str]:
        """Iterate, and return what the ledger then holds."""
        signoff.record(d / "SUMMARY.md", action=action, by="human", date="2026-12-23")
        with redirect_stderr(io.StringIO()):
            driver.advance(d, self.cfg)
        self.assertTrue((d / "iteration-v1" / "SUMMARY.md").is_file(), "the iterate completed")
        return self._ledger(d)

    def test_a_tick_retires_an_entry_exactly_when_section6_would_list_it(self) -> None:
        """The two readings of "left out" agree on every case. The entry was listed and ticked
        word for word, then its gate was re-run: the record counts as it is at the iterate."""
        for action in ITERATES:
            for name, entry, rows, listed in self._cases():
                with self.subTest(name, action=action):
                    d = self._bundle([entry, OTHER], [_row("none")])
                    self._tick(d, entry)
                    self._record(d, rows)
                    self.assertEqual(self._iterate(d, action),
                                     [OTHER] if listed else [entry, OTHER])

    def test_an_edited_tick_that_could_mean_an_entry_left_out_retires_nothing(self) -> None:
        entry = self._entries()[0]
        twin = f"Adversary: {entry}"           # no gate's own row, so it is always listed
        noted, trimmed = f"{entry} (a full disk)", entry[:-10]
        for ledger, edited, could_be in (([entry, OTHER], noted, [entry]),
                                         ([entry, twin], trimmed, [entry, twin])):
            self.assertEqual([t for t in ledger if autoiterate._same_finding(t, edited)],
                             could_be, "precondition")
        for action in ITERATES:
            with self.subTest("only the one left out", action=action):
                d = self._bundle([entry, OTHER], [_row("none")])
                self._tick(d, entry, noted)
                self._record(d, [_row()])      # the gate was re-run after assembly
                self.assertEqual(self._iterate(d, action), [entry, OTHER])
            with self.subTest("that one or a listed one", action=action):
                d = self._bundle([entry, twin], [_row()])
                self._tick(d, twin, trimmed)
                self.assertEqual(self._iterate(d, action), [entry, twin])

    def test_a_tick_on_a_listed_entry_still_retires_that_one(self) -> None:
        entry = self._entries()[0]
        for action in ITERATES:
            for other in (OTHER, f"Adversary: {entry}"):   # the second reads like the one left out
                with self.subTest(action=action, ticked=other[:20]):
                    d = self._bundle([entry, other], [_row()])
                    self._tick(d, other)
                    self.assertEqual(self._iterate(d, action), [entry])

    def _all_ticked(self, record: bytes) -> tuple[Path, bytes]:
        """A bundle with both its deferred rows ticked and its gate record then replaced by
        ``record``, and its ledger's bytes."""
        entry = self._entries()[0]
        d = self._bundle([entry, OTHER], [_row("none")])
        self._tick(d, entry)
        self._tick(d, OTHER)
        (d / "check-gates.json").write_bytes(record)
        return d, (d / LEDGER).read_bytes()

    def test_a_gate_record_that_cannot_be_read_retires_nothing(self) -> None:
        """What §6 left out cannot be known then, so no tick counts, on a listed row either."""
        for action in ITERATES:
            for name, record in UNREADABLE.items():
                with self.subTest(action=action, record=name):
                    d, before = self._all_ticked(record)
                    self._iterate(d, action)
                    self.assertEqual((d / LEDGER).read_bytes(), before)

    def test_retire_cleared_refuses_a_gate_record_it_cannot_read(self) -> None:
        """The iterate fails on such a record before it asks about any tick. Asked by itself,
        `retire_cleared` must not take one for "nothing was left out" either."""
        for name, record in UNREADABLE.items():
            with self.subTest(record=name):
                d, before = self._all_ticked(record)
                with self.assertRaises((ValueError, KeyError, TypeError)):
                    autoiterate.retire_cleared(d, d / "SUMMARY.md", fresh=[])
                self.assertEqual((d / LEDGER).read_bytes(), before)


class RealRounds(_Base):
    """(b), and the defect as it happened: real gate commands through the driver's own beats, and
    a real auto-iterate round writing the ledger."""

    def _round(self, d: Path, commands: dict[str, str]) -> None:
        """Drive the bundle to its next hand-over, its gates running ``commands``."""
        self.cfg.gates_checks = [
            {"id": f"gate-{n}", "tier": check[:2], "label": check[3:], "scope": "bundle",
             "gating": True, "cmd": cmd} for n, (check, cmd) in enumerate(commands.items())]
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(driver.run_issue(d, self.cfg), state.AWAITING_SIGNOFF)

    def _red_once(self, name: str) -> str:
        """A gate command that fails on its first run only, so its confirm re-run passes."""
        ran = shlex.quote(str(self.tmp / name))
        return f"test -e {ran} || {{ touch {ran}; exit 1; }}"

    def test_a_red_that_is_gone_is_left_out_until_its_gate_is_red_again(self) -> None:
        d = self.cfg.bundle("REAL")
        d.mkdir(parents=True)
        (d / "brief.md").write_text("- **Slug:** g\n- **Test file:** test_g.py\n",
                                    encoding="utf-8")
        # Round 1. Both C4 gates are red once and green on their confirm re-run. C5 is red: no
        # build cell, so that row is the human's. C2 is red: work for a rebuild, so the round
        # defers the other three.
        self._round(d, {"C2 repro": "false", CHECK: self._red_once("check"),
                        LONGER: self._red_once("longer"), "C5 lint": "false"})
        with redirect_stderr(io.StringIO()):
            self.assertTrue(flow._maybe_auto_iterate(self.cfg, d, by="", today="2026-12-23",
                                                     apply_now=False))
        held = self._ledger(d)
        for text, opening in zip(held, (f"{CHECK} FLAKY — first run", f"{LONGER} FLAKY — first run",
                                        "C5 lint FAILED (gating) — "), strict=True):
            self.assertTrue(text.startswith(opening), f"precondition: {text}")
        before = (d / LEDGER).read_bytes()
        green = {"C2 repro": "true", CHECK: "true", "C5 lint": "true"}
        # Round 2. LONGER was removed, and every other gate passes at once. Only the red of the
        # gate that no longer runs is still there to be cleared.
        self._round(d, green)
        self.assertEqual([t for t in held if t in self._listed(d)], [held[1]])
        self.assertEqual((d / LEDGER).read_bytes(), before)
        # Round 3, after a human's iterate. C4 is red, so its earlier red is in §6 again.
        signoff.record(d / "SUMMARY.md", action="iterate-do", by="human", date="2026-12-23")
        self._round(d, {**green, CHECK: "false"})
        self.assertEqual([t for t in held if t in self._listed(d)], held[:2])
        self.assertEqual((d / LEDGER).read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
