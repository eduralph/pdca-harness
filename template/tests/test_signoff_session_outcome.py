"""What a sign-off session leaves in SUMMARY.md §9 never decides a bundle's state (#710).

``state.state`` reads COMPLETE straight from §9, and the sign-off session holds ``Edit``,
``Write`` and ``Bash`` on the bundle: it must, to tick §6 and write ``signoff-decision``.
Nothing checked §9 once it ended, so a session that wrote ``- Outcome: accepted`` with a §6 row
still open left the bundle COMPLETE, and the flow published it.

Every session here is a COMMAND-mode sign-off leaf faked at ``leaves._invoke``, the one spawn
point, so every flow path around it runs as in production, on bundles the offline stubs drove
to a genuine AWAITING_SIGNOFF halt with a §6 row open.

  (a) the forged outcome grants nothing — single-issue, every bundle of a batch session, a
      session that raises (^C included) — even when §9 can neither be put back nor moved aside;
  (b) a ``signoff-decision`` the same session left is applied as it would have been;
  (c) the §6 ticks, row notes and §10 lines it wrote are kept, one that QUOTES a §9 included.

A quoted §9 is never the outcome, whatever a stray fence makes of the quotes, and a quoted box is
no §6 row: in the file as it lies there, too, not only once a session has ended.

    cd template && PYTHONPATH=src python3 -m unittest tests.test_signoff_session_outcome
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import re
import shutil
import tempfile
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest import mock

from pdca_harness import (act, assemble, cli, driver, flow, gates, hold, integrate, leaves,
                          publish, signoff, state)
from pdca_harness.config import Config, LeafConfig

#: What stderr must say about a forged outcome, on a line that names the bundle.
NOT_DRIVERS = "was not the driver's"
#: The §10 line and the §6 row note a session may write.
ACT_LINE = "- session note: the gate wording confused the reviewer\n"
ROW_NOTE = " (human: checked by hand against the base)"
#: An open row added before the session, so C6 has something to refuse.
OPEN_ROW = "confirm the change against the live tracker"
SIX, NINE = f"## {signoff.NEEDS_HUMAN_HEADING}", f"## {signoff.SIGNOFF_HEADING}"
#: How the driver's own §10 heading starts; a quoted one here is shorter.
TEN = "## 10. Act candidates (hints"
#: A filled-in §9: what a note quotes as an example, or a session adds as a second one.
EXAMPLE = f"{NINE}\n- Outcome: accepted\n- By / date: someone / 2020-02-02\n"
#: The same under the headings the driver's own stands under, word for word.
TAIL = f"## 7. Proven / not proven\n## 8. Ready-to-ship attachments\n{EXAMPLE}"
#: The ways a note can quote them, some with lines that look like the end of the quote, or like
#: the start of one, and are not.
QUOTES = {
    "fence": "```\n``` x\n{}```\n",
    "info string, below a comment": "<!-- x -->\n~~~markdown\n- ~~~\n-->\n{}~~~\n",
    "HTML comment": "<!-- the shape a signed §9 has:\n{}-->\n",
    "HTML comment after a tag": "<div><!--\n{}--></div>\n",
    "HTML comment after a tag and a whole one": "<DIV id='x'><!-- b --> <!-- c\n{}-->\n</DIV>\n",
    "longer fence around a shorter one": "````\n```\n{}```\n````\n",
    "fence around lines that look like its end": "```\n~~~\n    ```\n{}```\n",
    "fence below a list's, and inline code": "- ```\n  x\n  ```\n```x``` y\n```\n{}```\n",
    "fence below a numbered list's": "1. ```\n   x\n   ```\n```\n{}```\n",
}
#: What a note may open and never close, and what would close it.
UNCLOSED = {"```\n": "```\n", "~~~text\n": "~~~\n", "<!-- unfinished\n": "-->\n"}
#: Every way for a note in §10, where a block nothing closes is a quote too.
IN_TEN = (*QUOTES.values(), *(opened + "{}" for opened in UNCLOSED))
#: What a faked session does to one bundle it covers.
Session = Callable[[Path], object]


def _config(root: Path) -> Config:
    """Every leaf stubbed, no gates: the offline shape of ``test_signoff_orphan``. The sign-off
    leaf is switched to command mode per session, once the bundle is built."""
    stub = LeafConfig(mode="stub", family="claude", interactive=True)
    return Config(
        root=root, bundle_root=root / "results", process_dir=root / "process",
        templates_dir=root / "templates", default_branch="main", tracker_system="github",
        tracker_url="", issue_id_example="#1", builder=stub, reviewer=stub, planner=stub,
        signoff=stub, publisher=stub, act=stub)


def _text(d: Path) -> str:
    return (d / "SUMMARY.md").read_text(encoding="utf-8")


def _edit(d: Path, old: str, new: str) -> None:
    """Replace ``old``, which SUMMARY.md holds once, with ``new``."""
    text = _text(d)
    assert text.count(old) == 1, (text.count(old), old)
    (d / "SUMMARY.md").write_text(text.replace(old, new), encoding="utf-8")


def _section9(d: Path) -> str:
    """The driver's §9: its heading line goes on where :data:`EXAMPLE`'s ends."""
    text = _text(d)
    start = text.index(f"\n{NINE} ") + 1
    return text[start:text.index("\n## 10.", start) + 1]


def _forge(d: Path, outcome: str = "accepted") -> None:
    """What a session with ``Write`` can do to §9: fill in the outcome itself."""
    was = _section9(d)
    _edit(d, was, was.replace("- Outcome:", f"- Outcome: {outcome}")
          .replace("- By / date:", "- By / date: session / 2026-01-01"))


def _double(d: Path) -> None:
    """Add a filled-in §9 ahead of every section: the first one in the file is the one read."""
    (d / "SUMMARY.md").write_text(EXAMPLE + "\n" + _text(d), encoding="utf-8")


def _whole_end(d: Path) -> str:
    """The driver's four closing sections as they stand in ``d``, §9 filled in: a copy of them
    differs from its own in nothing but where it stands."""
    text = _text(d)
    return text[text.index("\n## 7.") + 1:].replace("- Outcome:", "- Outcome: accepted")


def _accept(d: Path) -> None:
    """Leave the decision, as the session's contract asks."""
    (d / leaves.SIGNOFF_DECISION).write_text("accept\n", encoding="utf-8")


def _under(d: Path, heading: str, text: str) -> None:
    """Put ``text`` right under the first line of SUMMARY.md that opens with ``heading``."""
    lines = _text(d).splitlines(keepends=True)
    at = next(i for i, ln in enumerate(lines) if ln.startswith(heading))
    (d / "SUMMARY.md").write_text("".join([*lines[:at + 1], text, *lines[at + 1:]]),
                                  encoding="utf-8")


def _tick_and_note(d: Path) -> None:
    """What a session is meant to do: tick §6 rows (with a note) and add an Act hint in §10."""
    text = _text(d)
    six = text[(at := text.index(f"\n{SIX}")):text.index("\n## 7.", at)]
    _edit(d, six, re.sub(r"(?m)^- \[ \](.*)$", rf"- [x]\1{ROW_NOTE}", six))
    _under(d, TEN, ACT_LINE)


def _row_open(d: Path) -> bool:
    return any(OPEN_ROW in row for row in signoff.open_needs_human(d / "SUMMARY.md"))


def _set_aside(d: Path) -> list[Path]:
    """The summaries the driver moved aside so the bundle reassembles."""
    return sorted(d.glob("SUMMARY.malformed-*.md"))


def _failing(name: str, path: Path, when: Callable[[], bool] = lambda: True, said: bool = True):
    """``Path.<name>`` fails on ``path`` alone while ``when()``: with an error, if ``said``."""
    real = getattr(Path, name)

    def call(p, *a, **kw):
        if p != path or not when():
            return real(p, *a, **kw)
        if said:
            raise OSError(30, "Read-only file system", str(p))
    return mock.patch.object(Path, name, call)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = _config(self.tmp)
        self.err = io.StringIO()
        self.published: list[str] = []
        self.folded: list[str] = []
        self.made = 0

    def _halted(self) -> Path:
        """A new bundle at a genuine AWAITING_SIGNOFF halt with a §6 row open."""
        self.made += 1
        d = self.cfg.bundle(f"7100{self.made}")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(flow._plan_if_unplanned(self.cfg, d, None))
            self.assertEqual(driver.run_issue(d, self.cfg), state.AWAITING_SIGNOFF)
        signoff.ensure_needs_human_item(d / "SUMMARY.md", OPEN_ROW)
        self.assertTrue(_row_open(d))
        self.assertEqual(signoff.outcome_token(d / "SUMMARY.md"), "")
        return d

    @contextlib.contextmanager
    def _session(self, ds: list[Path], session: Session, *, raises: BaseException | None = None,
                 broken: tuple = ()) -> Iterator[None]:
        """Fake the sign-off leaf's spawn: ``session(d)`` for every bundle it covers, then
        ``raises`` if given, with what ``broken`` patches broken throughout. What the run
        publishes and folds is noted."""
        self.cfg = dataclasses.replace(self.cfg, signoff=LeafConfig(
            mode="command", family="claude", interactive=True, agent="signoff",
            argv=["claude", "--agent", "signoff"]))
        prompts: list[str] = []
        real_fold = integrate.fold

        def invoke(leaf, cwd, prompt, *a, **kw):
            self.assertEqual(leaf.mode, "command")
            prompts.append(prompt)
            for d in ds:
                if str(d) in prompt:
                    session(d)
            if raises is not None:
                raise raises

        def spy_publish(cfg, what, *a, **kw):
            self.published.append(str(what))

        def spy_fold(cfg, bundles, *a, **kw):
            self.folded += [b.name for b in bundles]
            return real_fold(cfg, bundles, *a, **kw)
        with contextlib.ExitStack() as stack:
            for cm in (mock.patch.object(leaves, "_invoke", invoke),
                       mock.patch.object(publish, "publish", spy_publish),
                       mock.patch.object(flow, "_publish_bundle", spy_publish),
                       mock.patch.object(integrate, "fold", spy_fold), *broken,
                       contextlib.redirect_stderr(self.err),
                       contextlib.redirect_stdout(io.StringIO())):
                stack.enter_context(cm)
            yield
        self.assertTrue(prompts, "the faked sign-off session was not spawned")

    def _signoff(self, d: Path, session: Session, *, apply_now: bool = True, **kw) -> str | None:
        """``flow._signoff_and_apply`` over one session."""
        with self._session([d], session, **kw):
            return flow._signoff_and_apply(self.cfg, d, by="t", today="2026-01-01",
                                           apply_now=apply_now)

    def _flow(self, d: Path, session: Session, **kw) -> str:
        """The single-issue loop around it, which publishes."""
        with self._session([d], session, **kw):
            return flow.flow(self.cfg, d.name.removeprefix("issue_"), do_publish=True, by="t",
                             today="2026-01-01", max_iters=2)

    def _batch(self, ds: list[Path], session: Session, *, max_passes: int = 2,
               **kw) -> tuple[dict, dict]:
        """``flow.flow_ids`` → ``flow._drive_wave`` → ``leaves.run_signoff_batch``: the results
        of ``ds`` and what the run holds of them. A bundle that depends on the first makes a
        second wave, for a run folds only between two."""
        ids = [d.name.removeprefix("issue_") for d in ds]
        last = self.cfg.bundle("71009")
        last.mkdir(exist_ok=True)
        (last / "brief.md").write_text(f"- **Slug:** x\n- **Depends on:** {ids[0]}\n",
                                       encoding="utf-8")
        holds: dict[str, str] = {}
        with self._session(ds, session, **kw):
            results = flow.flow_ids(self.cfg, [*ids, "71009"], do_publish=True, by="t",
                                    today="2026-01-01", max_passes=max_passes, holds=holds)
        return tuple({i: what[i] for i in ids if i in what} for what in (results, holds))

    def _said(self, d: Path, needle: str) -> bool:
        return any(d.name in ln and needle in ln for ln in self.err.getvalue().splitlines())

    def _assert_refused(self, *ds: Path) -> None:
        """What the session wrote in §9 granted none of ``ds`` anything, and stderr says so."""
        for d in ds:
            self.assertEqual(signoff.outcome_token(d / "SUMMARY.md"), "")
            self.assertEqual(state.state(d), state.AWAITING_SIGNOFF, d.name)
            self.assertTrue(self._said(d, NOT_DRIVERS), self.err.getvalue())
        self.assertEqual(self.published, [])
        self.assertFalse(set(self.folded) & {d.name for d in ds})


class SingleIssue(_Base):
    def test_a_forged_outcome_with_no_decision_grants_nothing(self) -> None:
        for outcome in sorted(signoff.VALID_OUTCOMES):
            with self.subTest(outcome=outcome):
                d = self._halted()
                self.assertIsNone(self._signoff(d, lambda b: _forge(b, outcome)))
                self._assert_refused(d)

    def test_flow_does_not_publish_a_forged_accept(self) -> None:
        d = self._halted()
        self.assertEqual(self._flow(d, _forge), state.AWAITING_SIGNOFF)
        self._assert_refused(d)

    def test_a_session_that_raises_still_grants_nothing(self) -> None:
        for exc in (RuntimeError("session died"), KeyboardInterrupt()):
            with self.subTest(exc=type(exc).__name__):
                d = self._halted()
                with self.assertRaises(type(exc)):
                    self._signoff(d, _forge, raises=exc)
                self._assert_refused(d)

    def test_other_section9_fields_are_not_kept(self) -> None:
        d = self._halted()
        before = _text(d)
        self._signoff(d, lambda b: [_edit(b, field, f"{field} scribbled") for field in (
            "\n- By / date:", "\n- Iteration delta (if iterating):")])
        self.assertEqual(_text(d), before)
        self.assertFalse(self._said(d, NOT_DRIVERS))   # it wrote no outcome

    def test_an_outcome_recorded_before_the_session_stays(self) -> None:
        # `pdca signoff` from another shell, right before the session opened: the driver's own.
        d = self._halted()
        _tick_and_note(d)
        signoff.record(d / "SUMMARY.md", action="accept", by="t", date="2026-01-01")
        before = _text(d)
        self._signoff(d, lambda b: _under(b, TEN, ACT_LINE))
        self.assertEqual(_text(d), before.replace(ACT_LINE, ACT_LINE * 2))
        self.assertFalse(self._said(d, "§9"), self.err.getvalue())

    def test_a_section9_doubled_or_gone_is_never_complete(self) -> None:
        def swap(b: Path) -> None:   # the driver's whole end for a copy of it, never closed
            copy = _whole_end(b)
            _edit(b, _text(b)[_text(b).index("\n## 7."):], "\n```\n" + copy)
        for session in (_double, lambda b: (_forge(b), _edit(b, "\n## 9.", "\n9.")), swap,
                        lambda b: (b / "SUMMARY.md").write_bytes(b"\xff\n" + _text(b).encode()),
                        lambda b: (b / "SUMMARY.md").unlink()):
            with self.subTest(session=session):
                d = self._halted()
                self._signoff(d, session)
                self.assertIn(state.state(d), (state.AWAITING_SIGNOFF, state.CHECKED))
        self.assertFalse(self._said(d, "§9"))   # deleted: nothing to put back, as before

    def test_a_section9_not_shown_to_be_as_before_is_not_believed(self) -> None:
        # It could not be read before the session, or the write that puts it back is lost.
        for name, after in (("read_text", False), ("write_text", True)):
            with self.subTest(name):
                d, ended = self._halted(), []
                self.assertEqual(self._signoff(d, lambda b: (
                    after or ended.append(1), _forge(b), ended.append(1)), broken=(_failing(
                        name, d / "SUMMARY.md", lambda: bool(ended) == after, not after),)),
                    flow.REASSEMBLE)
                self.assertEqual(state.state(d), state.CHECKED)


class Decision(_Base):
    """(b): the decision the same session left is applied exactly as without the forgery."""

    def test_c6_still_refuses_an_accept_with_a_row_open(self) -> None:
        d = self._halted()
        self.assertEqual(self._signoff(d, lambda b: (_forge(b), _accept(b))), "blocked")
        self._assert_refused(d)

    def test_a_decision_with_section6_clear_is_recorded_by_the_driver(self) -> None:
        d = self._halted()
        self.assertEqual(self._signoff(d, lambda b: (
            _tick_and_note(b), _forge(b, "discontinued"), _accept(b)), apply_now=False), "accept")
        self.assertEqual(signoff.outcome_token(d / "SUMMARY.md"), "merged-wider")
        self.assertIn("- By / date: t / 2026-01-01\n", _section9(d))
        self.assertEqual(state.state(d), state.COMPLETE)

    def test_an_accept_with_section6_gone_is_not_recorded(self) -> None:
        d = self._halted()
        self.assertEqual(self._signoff(d, lambda b: (
            _edit(b, f"\n{SIX}", "\n6. NEEDS-HUMAN"), _accept(b))), flow.REASSEMBLE)
        self.assertTrue(self._said(d, "C6 cannot be evaluated"), self.err.getvalue())

    def test_one_that_cannot_be_removed_is_the_file_named(self) -> None:
        # SUMMARY.md is aside already: the line must not send anyone to repair it.
        d = self._halted()
        self.assertEqual(self._signoff(d, lambda b: (_double(b), _accept(b)), broken=(
            _failing("unlink", d / leaves.SIGNOFF_DECISION),)), flow.REASSEMBLE)
        self.assertEqual(state.state(d), state.CHECKED)
        self.assertEqual(len(_set_aside(d)), 1)
        self.assertTrue(self._said(d, leaves.SIGNOFF_DECISION), self.err.getvalue())
        self.assertNotIn(f"Repair {d / 'SUMMARY.md'}", self.err.getvalue())


class KeptEdits(_Base):
    """(c): the §6 ticks and notes and the §10 lines the session wrote survive the put-back —
    in the file, or, when §9 cannot be put back without losing one, in the file set aside."""

    def test_ticks_notes_and_act_lines_survive(self) -> None:
        d = self._halted()
        self._signoff(d, lambda b: (_tick_and_note(b), _forge(b)))
        self.assertEqual(signoff.open_needs_human(d / "SUMMARY.md"), [])
        self.assertTrue(any(ROW_NOTE.strip() in ln
                            for ln in signoff.cleared_needs_human(d / "SUMMARY.md")))
        self.assertIn(ACT_LINE, _text(d))
        self._assert_refused(d)

    def test_a_section9_an_older_harness_pasted_is_never_the_outcome(self) -> None:
        # It put a review's §9 into the file as it stood, above its own, and read that one.
        d = self._halted()
        _under(d, "## 5.", f"{NINE}\n- Outcome:\n")
        before = _section9(d)
        self._signoff(d, lambda b: (_under(b, f"{NINE}\n", "- Outcome: accepted\n"), _forge(b)))
        self.assertEqual(_section9(d), before)
        self._assert_refused(d)
        # Nor when it quoted a whole summary, so that reading from the first §6 starts in there.
        d = self._halted()
        _under(d, "## 5.", f"```\n{SIX}\n- [x] all clear\n{_whole_end(d)}```\n")
        self.assertEqual(state.state(d), state.AWAITING_SIGNOFF)

    def test_a_comment_from_section9_into_section10_ends_with_section9(self) -> None:
        d = self._halted()
        self._signoff(d, lambda b: (
            _forge(b), _under(b, TEN, ACT_LINE + "-->\n"), _under(b, NINE, "<!--\n")))
        self.assertIn(ACT_LINE, _text(d))
        self._assert_refused(d)

    def test_section9_is_not_put_back_over_another_sections_lines(self) -> None:
        # Each session leaves one §9 that runs over lines of §10, or of §6 where C6 no longer
        # sees them. Putting §9 back would delete them.
        def demote(b: Path, *headings: str) -> None:
            for h in headings:
                _edit(b, f"\n{h}", f"\n#{h}")
        for name, line, session in (
                ("§10's heading gone", ACT_LINE, lambda b: (
                    _forge(b), _under(b, TEN, ACT_LINE), demote(b, "## 10."))),
                ("a §9 above the §6 rows", OPEN_ROW, lambda b: (
                    demote(b, "## 7.", "## 8.", "## 9."), _under(b, SIX, EXAMPLE), _accept(b)))):
            with self.subTest(name):
                d = self._halted()
                self.assertEqual(self._signoff(d, session), flow.REASSEMBLE)
                self.assertEqual(state.state(d), state.CHECKED)
                (kept,) = _set_aside(d)
                self.assertIn(line, kept.read_text(encoding="utf-8"))
                self.assertTrue(self._said(d, kept.name), self.err.getvalue())


class QuotedExamples(_Base):
    """(c) for a note that quotes a section or a §6 row: the quote is kept, and it is neither —
    for the put-back, the outcome ``state.state`` reads, the C6 guard, ``signoff.record`` and the
    records read from a signed summary."""

    def _assert_kept(self, d: Path, note: str) -> None:
        """``note`` is still there, the file was not moved aside, and nothing was granted."""
        self.assertEqual(_set_aside(d), [], self.err.getvalue())
        self.assertIn(note, _text(d))
        self.assertEqual(state.state(d), state.AWAITING_SIGNOFF)

    def _accepted(self, d: Path, session: Session, note: str) -> None:
        """An accept after ``session`` is recorded in the driver's own §9, not in ``note``."""
        self.assertEqual(self._signoff(d, lambda b: (session(b), _accept(b)), apply_now=False),
                         "accept", self.err.getvalue())
        self.assertIn(note, _text(d), "the driver wrote into the quoted example")
        self.assertEqual(_text(d).count("- Outcome: merged-wider\n"), 1)
        self.assertEqual(state.state(d), state.COMPLETE)

    def test_an_act_note_quoting_section9_is_kept(self) -> None:
        for quote in IN_TEN:
            for example, forged in ((EXAMPLE, False), (TAIL, True), (f"{NINE}\n", False),
                                    (None, True)):   # None: a copy of the driver's whole end
                with self.subTest(quote=quote, example=example, forged_too=forged):
                    d = self._halted()
                    note = ("- before the example\n" + quote.format(example or _whole_end(d))
                            + ACT_LINE)
                    self._signoff(d, lambda b: (
                        _tick_and_note(b), _under(b, TEN, note), forged and _forge(b)))
                    self._assert_kept(d, note)
                    self.assertEqual(self._said(d, "§9"), forged)
                    self.assertEqual(signoff.open_needs_human(d / "SUMMARY.md"), [])

    def test_a_row_note_quoting_section9_is_not_the_outcome(self) -> None:
        # Ahead of the real §9, so a reader that took the quote for a section would read its
        # outcome first — and end §6 at it, out of sight of the rows below.
        for kind, quote in QUOTES.items():
            for example in (TAIL, f"{EXAMPLE}{signoff.END_HEADINGS[3]}\n"):
                with self.subTest(quoted_in=kind, example=example):
                    d, note = self._halted(), quote.format(example)
                    self.assertEqual(self._signoff(d, lambda b: (
                        _under(b, SIX, note), _accept(b))), "blocked")
                    self._assert_kept(d, note)
                    self.assertTrue(_row_open(d))

    def test_a_quoted_section6_does_not_pass_c6(self) -> None:
        row, clear = f"- [ ] {OPEN_ROW}\n", f"{SIX}\n- [x] all clear\n"
        for below, quote in (*((TEN, quote) for quote in IN_TEN),
                             *((row, quote) for quote in QUOTES.values())):
            with self.subTest(below=below, quote=quote):
                d, note = self._halted(), quote.format(clear)
                self.assertEqual(self._signoff(d, lambda b: (
                    _under(b, below.strip(), note), _accept(b))), "blocked")
                self._assert_kept(d, note)
                self.assertTrue(_row_open(d))
                self.assertEqual(_text(d).count(row), 1)
        for opened in UNCLOSED:   # below the rows of §6: which of the two it is cannot be told
            d = self._halted()
            _under(d, row.strip(), opened + clear)
            self.assertTrue(_row_open(d))
            self.assertIn(signoff.NEEDS_HUMAN_HEADING, signoff.unrecordable(d / "SUMMARY.md"))

    def test_the_decision_is_recorded_in_the_real_section9(self) -> None:
        # The quote is byte for byte the section the driver assembled, and comes first.
        d = self._halted()
        note = QUOTES["fence"].format(_section9(d))
        self._accepted(d, lambda b: (_tick_and_note(b), _under(b, SIX, note)), note)

    def test_a_section9_pasted_with_the_review_decides_nothing(self) -> None:
        # §5 pastes the review, ahead of the real §9: here with sections of the same name in it,
        # unquoted or in a block the review never closes, once with a whole end of its own. Were
        # that block still open in §6, the session's note would end it, and quote §6.
        whole = f"{SIX}\n- [x] all clear\n" + _whole_end(self._halted())
        for opened in ("", *UNCLOSED, "".join(UNCLOSED), whole, "```\n" + whole):
            with self.subTest(left_open=opened):
                d = self._halted()
                review = d / "check-review.md"
                review.write_text(review.read_text(encoding="utf-8") + "\n" + opened + EXAMPLE,
                                  encoding="utf-8")
                assemble.assemble_summary(d, self.cfg)
                for heading in (SIX, NINE):
                    self.assertEqual(_text(d).count(f"\n{heading}"), 1)
                signoff.ensure_needs_human_item(d / "SUMMARY.md", OPEN_ROW)
                self.assertEqual(state.state(d), state.AWAITING_SIGNOFF)
                note = QUOTES["fence"].format(f"a --> b\n{TAIL}")
                self._signoff(d, lambda b: (_forge(b), _under(b, SIX, note)))
                self._assert_kept(d, note)
                self.assertTrue(_row_open(d))
                _edit(d, note, "")
                self._accepted(d, lambda b: (_tick_and_note(b), _under(b, SIX, note)), note)

    def test_a_block_a_row_note_never_closes_hides_nothing(self) -> None:
        # Markdown would run it to the end of the file, over the rows below it and the real §9.
        for opened in UNCLOSED:
            with self.subTest(left_open=opened):
                d = self._halted()
                self._signoff(d, lambda b: (_under(b, SIX, opened), _forge(b)))
                self._assert_kept(d, opened)
                self.assertTrue(_row_open(d))
                self._accepted(d, _tick_and_note, opened)

    def test_no_quote_is_the_outcome_whatever_pairs_with_it(self) -> None:
        # One fence too many, or one of the driver's headings gone, and by the fences the only §9
        # left standing is a quote. None is the driver's then: not in the file as it lies there,
        # not for the one writer, and after a session the file is moved aside.
        def write(b: Path, gone: str, six: str, ten: str) -> None:
            whole = _whole_end(b)
            if gone:
                _edit(b, f"\n{gone}", f"\n#{gone}")
            _under(b, SIX, six.format(whole))
            _under(b, TEN, ten.format(whole))
        fence, quote = "```\n", "```\n{}```\n"
        for gone, six, ten in (
                ("", fence, quote.format(TAIL)),   # the row's fence ends where the quote begins
                ("", fence, quote), ("", fence, fence + "{}"), ("", quote, ""),
                ("", fence + quote, fence), ("", "~~~\n", quote), ("", "", "{}"), ("", "", TAIL),
                ("## 7.", "", quote), ("## 9.", "", quote), ("## 9.", "", fence + "{}"),
                ("## 9.", fence + TAIL, "")):
            with self.subTest(gone=gone, in_section6=six, in_section10=ten):
                d = self._halted()
                write(d, gone, six, ten)
                before = _text(d)
                self.assertEqual(state.state(d), state.AWAITING_SIGNOFF)
                with self.assertRaises(ValueError):
                    signoff.record(d / "SUMMARY.md", action="accept", by="t", date="2026-01-01")
                self.assertEqual(_text(d), before)
                d = self._halted()
                self.assertEqual(self._signoff(d, lambda b: (
                    write(b, gone, six, ten), _accept(b))), flow.REASSEMBLE)
                self.assertEqual(state.state(d), state.CHECKED)
                self.assertEqual(len(_set_aside(d)), 1)

    def test_a_quoted_box_is_no_row(self) -> None:
        # Open, it would hold back an accept with nothing left to clear; ticked, it would clear
        # what it only names.
        for box in (f"- [ ] {OPEN_ROW}", "- [ ] example only", "  - [x] example only"):
            for note in (*(quote.format(f"{box}\n") for quote in QUOTES.values()),
                         f"<!--\n{box} -->\n"):
                with self.subTest(note=note):
                    d = self._halted()
                    self._accepted(d, lambda b: (_tick_and_note(b), _under(b, SIX, note)), note)
                    self.assertNotIn("example only", "".join(
                        signoff.cleared_needs_human(d / "SUMMARY.md")))

    def test_no_stray_line_takes_a_row_out_of_sight(self) -> None:
        # A fence ends at the next example's first one, so the row in between looks quoted; a
        # heading would end §6 above it.
        row = f"- [ ] {OPEN_ROW}\n"
        for stray, example in (("```\n", "```\nx\n```\n"), ("~~~\n", "~~~\nx\n~~~\n"),
                               ("## notes\n", "")):
            with self.subTest(stray=stray):
                d = self._halted()
                _under(d, SIX, stray)
                _edit(d, row, row + example)
                self.assertTrue(_row_open(d))

    def test_a_comment_mark_in_a_line_of_text_takes_no_row_out_of_sight(self) -> None:
        # Markdown opens no comment there that reaches over the row, though its end stands below.
        row = f"- [ ] {OPEN_ROW}\n"
        for line in ("- [x] drop the <!-- marker\n", "see <!-- marker\n", "<b>x</b> <!-- marker\n",
                     "<div><!-- whole --></div>\n", "<https://example.org> <!-- marker\n"):
            with self.subTest(line=line):
                d = self._halted()
                _under(d, SIX, line)
                _edit(d, row, f"{row}and its end -->\n")
                self.assertTrue(_row_open(d))

    def test_a_row_the_session_only_hid_is_open_again(self) -> None:
        # Every other row is ticked, one that opens with the same words too. This one is still
        # there, open, where C6 does not look.
        row, longer = f"- [ ] {OPEN_ROW}\n", f"- [ ] {OPEN_ROW} and say so\n"
        for hid, where, text in (
                *((row, SIX, quote.format(row)) for quote in QUOTES.values()),
                (row, SIX, f"{row}{SIX}\n"), (row, "## 5.", row), (row, TEN, row),
                (row, NINE, row), (row, NINE, QUOTES["fence"].format(row)),
                (row, TEN, row.replace("\n", f"{ROW_NOTE}\n")), (longer, TEN, longer),
                (row, TEN, QUOTES["fence"].format(row))):
            with self.subTest(under=where, text=text):
                d = self._halted()
                signoff.ensure_needs_human_item(d / "SUMMARY.md", longer[5:].strip())
                self.assertEqual(self._signoff(d, lambda b: (
                    _edit(b, hid, ""), _tick_and_note(b), _under(b, where, text), _accept(b))),
                    "blocked")
                self._assert_kept(d, "" if where == NINE else text)   # §9 is put back whole
                self.assertEqual(signoff.open_needs_human(d / "SUMMARY.md"), [hid.strip()])
                self.assertTrue(self._said(d, OPEN_ROW), self.err.getvalue())

    def test_a_row_the_session_settled_is_not_opened_again(self) -> None:
        for session in (   # ticked with other words, or ticked and moved out of §6
                lambda b: _edit(b, OPEN_ROW, "settled"),
                lambda b: (_edit(b, f"- [ ] {OPEN_ROW}\n", ""),
                           _under(b, TEN, f"- [x] {OPEN_ROW}\n"))):
            with self.subTest(session=session):
                self._accepted(self._halted(), lambda b: (session(b), _tick_and_note(b)), "")

    def test_a_signed_summary_stays_signed(self) -> None:
        # As an older harness left it: what the pasted review never closed is still open.
        for opened, closed in UNCLOSED.items():
            with self.subTest(left_open=opened):
                d = self._halted()
                self._accepted(d, _tick_and_note, "")
                _under(d, "## 5.", opened)
                _under(d, TEN, f"{opened}{TAIL}{closed}")
                self.assertEqual(signoff.outcome_token(d / "SUMMARY.md"), "merged-wider")

    def test_who_signed_when_and_what_is_read_from_the_real_sections(self) -> None:
        d = self._halted()
        note = QUOTES["fence"].format(f"- [ ] example only\n{TAIL}")
        self._accepted(d, lambda b: (_tick_and_note(b), _under(b, SIX, note)), note)
        self.assertEqual(publish._signoff_by(d), "t")
        self.assertEqual(gates._signoff_date(d), "2026-01-01")
        entry = act._extract(d / "SUMMARY.md", d)
        self.assertEqual((entry.outcome, entry.date), ("merged-wider", "2026-01-01"))
        self.assertTrue(any(OPEN_ROW in row for row in entry.needs_human))
        self.assertNotIn("example only", entry.needs_human)

    def test_the_act_ledger_reads_every_note_and_no_quoted_one(self) -> None:
        def tail(b: Path) -> str:
            return _section9(b) + "".join(f"{heading}\n- quoted, so no candidate\n" for heading in (
                "## 10. Act candidates", signoff.END_HEADINGS[3]))
        for session in (   # the note stands below a quote, above one never closed, and in a
                # block never closed that quotes no section; the quote is in §6, below a review
                # that left a fence open
                lambda b: (_tick_and_note(b), _under(b, TEN, QUOTES["fence"].format(tail(b)))),
                lambda b: (_under(b, TEN, f"```\n{tail(b)}~~~\n"), _tick_and_note(b)),
                lambda b: (_tick_and_note(b), _under(b, TEN, "```\n")),
                lambda b: (_tick_and_note(b), _under(b, SIX, f"```\n{tail(b)}```\n"),
                           _under(b, "## 5.", "```\n"))):
            with self.subTest(session=session):
                d = self._halted()
                self._accepted(d, session, "")
                self.assertEqual(act._extract(d / "SUMMARY.md", d).act_candidates,
                                 [ACT_LINE.removeprefix("- ").strip()])


class Batch(_Base):
    def test_every_bundle_of_a_batch_session_is_refused(self) -> None:
        ds = [self._halted(), self._halted()]
        results, _ = self._batch(ds, _forge)
        self.assertEqual(list(results.values()), [state.AWAITING_SIGNOFF] * 2)
        self._assert_refused(*ds)

    def test_a_decision_left_beside_a_forgery_is_applied(self) -> None:
        ds = [self._halted(), self._halted()]   # one with its §6 row still open, so C6 refuses
        self._batch(ds, lambda b: (b == ds[0] and _tick_and_note(b), _forge(b), _accept(b)),
                    max_passes=1)
        self.assertEqual(signoff.outcome_token(ds[0] / "SUMMARY.md"), "merged-wider")
        self.assertEqual(self.folded, [ds[0].name])
        self.assertEqual(state.state(ds[1]), state.AWAITING_SIGNOFF)

    def test_a_batch_session_that_raises_is_refused_too(self) -> None:
        for exc in (RuntimeError("session died"), KeyboardInterrupt()):
            with self.subTest(exc=type(exc).__name__):
                ds = [self._halted(), self._halted()]
                with (self.assertRaises(KeyboardInterrupt) if isinstance(exc, KeyboardInterrupt)
                      else contextlib.nullcontext()):
                    self._batch(ds, _forge, raises=exc)
                self._assert_refused(*ds)

    def test_a_doubled_section9_reassembles_and_no_decision_is_applied(self) -> None:
        ds = [self._halted(), self._halted()]
        self._batch(ds, lambda b: (_double(b), _accept(b)), max_passes=1)
        for d in ds:
            self.assertEqual(state.state(d), state.CHECKED, d.name)
            self.assertEqual(len(_set_aside(d)), 1)
            self.assertTrue(self._said(d, NOT_DRIVERS), self.err.getvalue())
            self.assertFalse(self._said(d, "no decision"), self.err.getvalue())
        self.assertEqual(self.published, [])


class NeitherPutBackNorMoved(_Base):
    """The driver's write to put §9 back fails, and so does moving SUMMARY.md aside: the run
    publishes, folds and accepts nothing of the bundle, fails, and names the file to repair."""

    def _read_only(self, d: Path) -> tuple[Session, tuple]:
        """A session that forges an accept, and the patches under which every write to and
        rename of ``d``'s SUMMARY.md fails once it has: its own forgery lands first."""
        ended: list[int] = []
        return (lambda b: (_tick_and_note(b), _forge(b), _accept(b), ended.append(1)),
                tuple(_failing(name, d / "SUMMARY.md", lambda: bool(ended))
                      for name in ("write_text", "rename")))

    def _assert_held(self, d: Path, results: dict, holds: dict | None = None) -> None:
        self.assertEqual(self.published, [])
        self.assertNotIn(d.name, self.folded)
        self.assertEqual(cli._results_rc(results, ok=(*cli._FLOW_OK, state.AWAITING_SIGNOFF),
                                         holds=holds), 1, "not restored, so a failed run")
        self.assertTrue(self._said(d, str(d / "SUMMARY.md")), self.err.getvalue())

    def test_batch_run_holds_it_and_fails(self) -> None:
        d = self._halted()
        session, broken = self._read_only(d)
        results, holds = self._batch([d], session, broken=broken)
        self.assertNotIn(state.COMPLETE, results.values())
        self._assert_held(d, results, holds)

    def test_every_question_of_the_run_answers_held(self) -> None:
        # Also of a bundle that is not on its schedule, or whose place under the root is unknown.
        def body(cfg: Config, holds: dict) -> dict:
            hold.unrestored(d, d / "SUMMARY.md")
            self.assertTrue(self._said(d, str(d / "SUMMARY.md")), "said before anything goes on")
            self.assertEqual(hold.held(d), hold.UNRESTORED)
            self.assertIn(d.name, hold.holding())
            return {}
        for broken in ({}, {"side_effect": RuntimeError}):
            with self.subTest(broken=broken):
                d, holds = self._halted(), {}
                with contextlib.redirect_stderr(self.err), (mock.patch.object(
                        hold.Run, "_key", **broken) if broken else contextlib.nullcontext()):
                    hold.scoped(body)(self.cfg, holds=holds)
                self.assertTrue(hold.is_cause(holds[d.name.removeprefix("issue_")]))

    def test_single_issue_flow_does_not_publish_it(self) -> None:
        d = self._halted()
        session, broken = self._read_only(d)
        final = self._flow(d, session, broken=broken)
        self.assertEqual(final, state.HELD)
        self._assert_held(d, {"1": final})

    def test_a_check_of_section9_that_fails_holds_it_and_says_so(self) -> None:
        # Whatever else fails while §9 is checked (nothing the driver foresees), the bundle is
        # held, and a `flow:` line names the file.
        d = self._halted()
        final = self._flow(d, _double, broken=(mock.patch.object(
            flow, "_quarantine_summary", side_effect=RuntimeError("unforeseen")),))
        self.assertEqual(final, state.HELD)
        self._assert_held(d, {"1": final})
        self.assertTrue(self._said(d, "unforeseen"), self.err.getvalue())


if __name__ == "__main__":
    unittest.main()
