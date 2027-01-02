"""Reading and writing the human sign-off in ``SUMMARY.md`` §9 (docs 02 §9).

``SUMMARY.md`` is the source of truth for the per-contribution verdict — there is
no separate sign-off database. This module parses §9 (the outcome) and §6
(NEEDS-HUMAN), and records the human's decision back into the file. The driver
reads the result via :mod:`pdca_harness.state`.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import NamedTuple

from . import evidence, unfinished

# Canonical §9 outcome tokens written into SUMMARY.md. The token → bundle-state
# mapping lives in :mod:`pdca_harness.state` (which owns the state names); this
# module knows only the tokens, so there is no import cycle between the two.
VALID_OUTCOMES = frozenset(
    {"merged-wider", "accepted", "iterated-to-Do", "iterated-to-Plan", "discontinued"})

# What `signoff --accept/--iterate-do/--iterate-plan/--discontinue` writes into the Outcome line.
ACTION_TO_OUTCOME = {
    "accept": "merged-wider",
    "iterate-do": "iterated-to-Do",
    "iterate-plan": "iterated-to-Plan",
    "discontinue": "discontinued",
}

# Both anchored with [ \t] (NOT \s) so an empty field stops at the line end instead of
# running past the newline into the next line. `\s` matches `\n`, so `- Outcome:` with no
# value captured the FOLLOWING line — `outcome_token` returned "- By / date:" for an
# unsigned bundle, and a bare valid token on that line would have signed it off (#328).
_OUTCOME_RE = re.compile(r"^- Outcome:[ \t]*(.*?)[ \t]*$", re.MULTILINE)
_DELTA_RE = re.compile(r"^- Iteration delta \(if iterating\):[ \t]*(.*?)[ \t]*$", re.MULTILINE)

#: A run of the characters ``str.splitlines`` treats as line boundaries — the split every
#: SUMMARY.md reader uses (:func:`_section`). Not just ``\n``: ``\r``, ``\v``, ``\f``,
#: ``\x1c``-``\x1e``, ``\x85``, ``\u2028`` and ``\u2029`` split a line there too. :func:`record`
#: replaces each run with one space, so no §9 value can start a line of its own — a
#: ``## 6. NEEDS-HUMAN`` line in a ``--delta`` would otherwise become the LAST §6 heading,
#: the one every §6 reader takes (#604).
_LINE_BREAKS_RE = re.compile("[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]+")

#: The §9 heading. Spelled once: every use is load-bearing (an outcome read outside this
#: section is not a sign-off, #327), so a typo in one copy would reopen the fail-open.
SIGNOFF_HEADING = "9. Check sign-off"

#: The §6 heading. Its ABSENCE is load-bearing too — see :func:`unrecordable`.
#: :func:`_needs_human_section` says which such heading is the real one.
NEEDS_HUMAN_HEADING = "6. NEEDS-HUMAN"

#: How a §6 row opens: open, or ticked.
_BOXES = ("- [ ]", "- [x]", "- [X]")

#: The headings ``assemble`` ends every SUMMARY.md with, one right after the other; no release
#: ever wrote others. A note or a review can quote a §9, but only a copy of the whole end has all
#: four in a row, so they help tell which §9 is the driver's own (:func:`_own_signoff`, #710).
END_HEADINGS = (
    "## 7. Proven / not proven",
    "## 8. Ready-to-ship attachments",
    f"## {SIGNOFF_HEADING}                     ← human completes Check here",
    "## 10. Act candidates (hints for the next Act review)",
)


def heading_is(heading_text: str, canonical: str) -> bool:
    """True iff a ``## `` heading's text names ``canonical`` — the section, not a lookalike.

    Prefix **plus a boundary**, which is neither of the two things tried before it:

    * containment matched ``## 19. Check sign-off`` and ``## Notes about 9. Check sign-off``;
    * a bare prefix still matched ``## 9. Check sign-off-not-authoritative``.

    Each let a leaf-written summary put ``- Outcome: accepted`` under a heading that is not
    §9 and reach COMPLETE, which releases publish (#330 review). Equality is not an option
    either: the shipped template writes ``## 9. Check sign-off   ← human completes Check
    here``. So the canonical text must be followed by whitespace or nothing at all.

    Shared with :func:`act._find`, which matched the same way and so could read a bundle's
    outcome out of a lookalike section. One implementation, because every time this rule has
    been fixed in one place and not the other it has come straight back.
    """
    if not heading_text.startswith(canonical):
        return False
    tail = heading_text[len(canonical):]
    return tail == "" or tail[0].isspace()


def names(line: str, canonical: str) -> bool:
    """Whether ``line`` is a ``## `` heading of the section ``canonical`` (:func:`heading_is`)."""
    return line.startswith("## ") and heading_is(line[3:].lstrip(), canonical)


# What opens a quoted block, at the start of a line or of a list item in it: a code fence (three
# or more backticks or tildes) or an HTML comment. Groups: what stands before the mark, the mark,
# the rest of the line.
_OPEN_RE = re.compile(r"([ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)?)(`{3,}|~{3,}|<!--)(.*)", re.DOTALL)
# An HTML comment can open further on in a line too, but only in one that starts an HTML block,
# with a block-level tag (CommonMark's list, and ``pre``). After plain text, as in a §6 row that
# names the mark, ``<!--`` opens nothing that reaches over the next heading or row. The groups are
# the same; the mark is the line's last.
_TAG_OPEN_RE = re.compile(
    r"([ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)?)</?(?:address|article|aside|base|basefont|blockquote|body"
    r"|caption|center|col|colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure"
    r"|footer|form|frame|frameset|h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu"
    r"|menuitem|nav|noframes|ol|optgroup|option|p|param|pre|search|section|summary|table|tbody|td"
    r"|tfoot|th|thead|title|tr|track|ul)(?=[\s/>]).*(<!--)(.*)", re.DOTALL | re.IGNORECASE)


def _opener(line: str) -> re.Match[str] | None:
    """The mark ``line`` opens a block with, if any. A backtick fence's info string holds no
    backtick, so a line of inline code opens nothing; nor does a comment that ends on its own line
    after a tag."""
    m = _TAG_OPEN_RE.match(line)
    if m and "-->" not in m[3]:
        return m
    m = _OPEN_RE.match(line)
    return None if m and m[2][0] == "`" and "`" in m[3] else m


def _closes(line: str, opener: re.Match[str]) -> bool:
    """Whether ``line`` ends what ``opener`` opened. A comment: ``-->`` anywhere in it. A fence:
    a run of the same character, at least as long, with nothing after it, indented at most three
    columns deeper (CommonMark)."""
    if opener[2] == "<!--":
        return "-->" in line
    m = _OPEN_RE.match(line)
    return bool(m and m[2].startswith(opener[2]) and not m[1].strip() and not m[3].strip()
                and len(m[1]) <= len(opener[1]) + 3)


def _blocks(lines: list[str]) -> tuple[list[bool], int]:
    """Which of ``lines`` stand in a fenced code block or an HTML comment that they also close,
    marks included; and the first line that opens one they never close (``len(lines)``: none).
    What a block left open quotes is for the caller to say."""
    quoted, left = [False] * len(lines), len(lines)
    i = 0
    while i < len(lines):
        opener = _opener(lines[i])
        if opener:
            # A comment that starts its line can end on it; one after a tag is known not to.
            first = i if opener[2] == "<!--" and opener.re is _OPEN_RE else i + 1
            end = next((j for j in range(first, len(lines)) if _closes(lines[j], opener)), None)
            if end is None:
                left = min(left, i)
            else:
                quoted[i:end + 1] = [True] * (end + 1 - i)
                i = end
        i += 1
    return quoted, left


class _Own(NamedTuple):
    """Where the driver's own §9 stands in SUMMARY.md, as line indices."""

    six: int     #: the first ``## 6.`` heading, or 0; above it stands what a leaf wrote
    top: int     #: the ``## 7.`` heading, which ends §6; §9's own when the file has no whole end
    start: int   #: the §9 heading
    end: int     #: the heading below §9, or the end of the file


def _own_signoff(lines: list[str]) -> _Own | None:
    """The §9 ``assemble`` wrote, the only one an outcome counts in (#710); ``None`` when there
    is none, or when it cannot be told which one it is.

    Read as Markdown from §6's heading on, since nothing a pasted review leaves open above may
    reach over it, it is the only §9 heading that no block quotes. When the file holds a whole
    end, the driver's four closing headings (:data:`END_HEADINGS`), it is the one in it, and a
    block that is never closed does not hide it.

    One fence too many turns the pairs around: the driver's §9 reads as quoted, and a quote as
    the only §9. So there is none either when it stands below an unquoted ``## 10.`` of the
    driver's; nor, in a file with a copy of the whole end, when anything above it is quoted or
    left open."""
    heads = [i for i, line in enumerate(lines) if line.startswith("## ")]
    six = next((i for i in heads if names(lines[i], NEEDS_HUMAN_HEADING)), 0)
    heads = [i for i in heads if i >= six]
    closing = [heading.split() for heading in END_HEADINGS]
    ends = [_Own(six, run[0], run[2], run[3])
            for run in zip(heads, heads[1:], heads[2:], heads[3:])
            if [lines[i].split() for i in run] == closing]
    nines = [_Own(six, i, i, end) for i, end in zip(heads, [*heads[1:], len(lines)])
             if names(lines[i], SIGNOFF_HEADING)]
    quoted, left = _blocks(lines[six:])
    shown = [nine.start for nine in nines if not quoted[nine.start - six]]
    shown = [i for i in shown if i - six < left] or (shown if ends else [])
    own = next((own for own in ends or nines if [own.start] == shown), None)
    if own is None or any(lines[i].split() == closing[3] and not quoted[i - six]
                          for i in heads if i < own.start):
        return None
    above = own.top - six
    if len(ends) > 1 and (any(quoted[:above]) or left < above or _blocks(lines[:six])[1] < six):
        return None
    return own


def quoted_lines(lines: list[str]) -> list[bool]:
    """Which of SUMMARY.md's ``lines`` are a quoted example and not structure: those in a code
    fence or an HTML comment (#710). What stands above §6, in it, and below the driver's own §9
    is read apart, so no block reaches over a heading of the driver's. Above §9, one that is not
    closed there quotes nothing; below, it runs to the end of the file, as Markdown has it."""
    own = _own_signoff(lines) or _Own(0, 0, 0, 0)
    above, _ = _blocks(lines[:own.six])
    six, _ = _blocks(lines[own.six:own.top])
    below, left = _blocks(lines[own.end:])
    below[left:] = [True] * (len(below) - left)
    return [*above, *six, *[False] * (own.end - own.top), *below]


def outcome_token(summary_path: Path) -> str:
    """The §9 Outcome value, or "" if unset or the summary is absent. Scoped to §9.

    An absent ``SUMMARY.md`` (a leaf deleted it, or it never assembled) is "no
    outcome", not a crash — :func:`state.state` and the batch sweep treat every
    bundle file as possibly-absent (testbed issue #3). A SUMMARY with no §9 section is the
    same answer for the same reason: malformed is "not signed off", never "signed off".
    """
    if not summary_path.exists():
        return ""
    # Restrict to §9 so a stray "Outcome:" elsewhere can't match — strictly, because falling
    # back to the whole document is what let any such line grant a sign-off (#327).
    m = _OUTCOME_RE.search(signoff_section(summary_path.read_text(encoding="utf-8")))
    return (m.group(1).strip() if m else "")


def signoff_section(text: str) -> str:
    """The driver's own §9 (:func:`_own_signoff`), heading included, or ``""``. Every reader of
    an outcome, a signer or a sign-off date takes it from here, so they cannot disagree."""
    return _section(text, SIGNOFF_HEADING, whole_on_missing=False)


def signed_section(text: str) -> str:
    """:func:`signoff_section` once it holds an outcome that :func:`is_set` recognizes, else "":
    what of SUMMARY.md's ``text`` only the driver may write (#1289, :mod:`evidence`)."""
    section = signoff_section(text)
    m = _OUTCOME_RE.search(section)
    return section if m and m.group(1).strip() in VALID_OUTCOMES else ""


def is_set(summary_path: Path) -> bool:
    """True once §9 Outcome holds a recognized token (placeholders don't count)."""
    return outcome_token(summary_path) in VALID_OUTCOMES


def iteration_delta(summary_path: Path) -> str:
    """The §9 'Iteration delta (if iterating)' value, or "" if unset/absent.

    The human's rationale for an iterate ("why rejected / what to change"), which the
    driver folds into the brief's carry-forward so the next iteration isn't blind."""
    if not summary_path.exists():
        return ""
    m = _DELTA_RE.search(signoff_section(summary_path.read_text(encoding="utf-8")))
    return (m.group(1).strip() if m else "")


def _needs_human_section(text: str, *, whole_on_missing: bool) -> str:
    """§6 as ``assemble`` wrote it: the section under the LAST ``## 6. NEEDS-HUMAN`` heading
    above the driver's own §7 (:func:`_section_span`).

    Every §6 reader goes through here — the C6 accept-guard (:func:`open_needs_human`), the
    tick reader (:func:`cleared_needs_human`), the row writer (:func:`ensure_needs_human_item`)
    — so they cannot disagree about which §6 is the real one. The first heading can belong to
    a leaf: an artifact can quote a whole ``## 6. NEEDS-HUMAN`` block, and ``assemble`` pastes
    review and advisory text into §5 verbatim, ABOVE the §6 it writes itself. Read there, a
    quoted block of ticked rows let C6 pass an accept while the real §6 still had open rows,
    and a row added for the human landed inside the quote. Assembly writes nothing of a leaf's
    below its §6 but one-line rows, and :func:`record` one-line values (#604), so the last §6
    heading is the one the human ticks, unless a note quotes one: a heading in a fence or a
    comment is not taken when there are several (#710).

    ``whole_on_missing`` is the caller's fail-safe direction, as for :func:`_section`.
    """
    return _section(text, NEEDS_HUMAN_HEADING, whole_on_missing=whole_on_missing)


def open_needs_human(summary_path: Path) -> list[str]:
    """Unchecked ``- [ ]`` items under §6 NEEDS-HUMAN (must be empty before accept).

    An absent ``SUMMARY.md`` is "no open items", not a crash — every bundle file
    is possibly-absent (testbed issue #3), same contract as :func:`outcome_token`.

    Deliberately the LENIENT side of :func:`_section`, unlike §9: with no §6 heading this
    scans the whole document, which can only find more ``- [ ]`` items and so blocks accept
    harder. Tightening it in sympathy with the §9 fix (#327) would turn a fail-safe into a
    fail-open — a malformed summary would report zero open items.

    The §6 it reads is the one ``assemble`` wrote, never a block a leaf quoted into §5
    (:func:`_needs_human_section`), and a box in an example there is no item (:func:`_rows`)."""
    if not summary_path.exists():
        return []
    return needs_human_rows(summary_path.read_text(encoding="utf-8"), ("- [ ]",),
                            whole_on_missing=True)


def needs_human_rows(text: str, boxes: tuple[str, ...] = _BOXES, *,
                     whole_on_missing: bool = False) -> list[str]:
    """§6's rows that open with one of ``boxes``, stripped. With no §6: none, or every such line
    of the file, quoted or not, when ``whole_on_missing`` (as for :func:`_section`)."""
    lines = text.splitlines()
    span = _section_span(lines, NEEDS_HUMAN_HEADING)
    at = _rows(lines, span) if span else range(len(lines) if whole_on_missing else 0)
    return [lines[i].strip() for i in at if lines[i].lstrip().startswith(boxes)]


def _rows(lines: list[str], span: tuple[int, int]) -> list[int]:
    """The lines of the §6 at ``span`` that can be one of its rows. A box in a fence or a comment
    that §6 opens and closes is a note's example, not something to clear (#710). While §6 leaves
    a block open, though, its marks may pair the wrong way round, so an open box counts wherever
    it stands: one stray fence must not take a row out of C6's sight."""
    start, end = span
    quoted, left = _blocks(lines[start:end])
    return [i for i in range(start + 1, end) if not quoted[i - start]
            or (left < end - start and lines[i].lstrip().startswith("- [ ]"))]


def cleared_needs_human(summary_path: Path) -> list[str]:
    """Ticked ``- [x]`` items under §6 NEEDS-HUMAN — what the human positively cleared.

    The STRICT side of :func:`_section`, the opposite of :func:`open_needs_human`, because
    the failure directions are opposite. A tick RETIRES a deferred finding
    (``autoiterate.retire_cleared``), so leniency here fails open: with no §6 heading a
    whole-document scan would read a ``- [x]`` quoted in §5's review text — which
    ``assemble`` pastes in verbatim — as the human's clearance. With no §6 there are no
    ticks. Absent ``SUMMARY.md`` is "no ticks" for the same reason. A §6 block a leaf quoted
    is not read either (:func:`_needs_human_section`): read there, a quoted tick emptied the
    ledger on an auto-iterate round nobody watched.
    """
    if not summary_path.exists():
        return []
    return needs_human_rows(summary_path.read_text(encoding="utf-8"), ("- [x]", "- [X]"))


def ensure_needs_human_item(summary_path: Path, item: str) -> bool:
    """Make sure §6 carries ``item`` as a checkbox row; add it UNTICKED if it is missing.

    Returns True iff a row was added. A row already there — open, or ticked by the human —
    is left alone: a tick is the human's clearance, and C6 honours it for every other row.
    The ``- (none — …)`` placeholder an empty §6 renders is dropped, since it would now be
    false. A summary with no §6 section is not touched (returns False); callers settle
    :func:`unrecordable` first, which refuses exactly that shape.

    It reads and writes the §6 C6 reads (:func:`_needs_human_section`): a row written
    anywhere else would be one C6 cannot see, and a copy ``assemble`` already rendered there
    would be missed and the row added twice. The new row is spliced in by line position,
    not by finding the section's text — a leaf can quote a §6 block that is byte-for-byte
    the real one, and the first match of that text is the quote.
    """
    if not summary_path.exists():
        return False
    lines = summary_path.read_text(encoding="utf-8").splitlines(keepends=True)
    span = _section_span(lines, NEEDS_HUMAN_HEADING)
    if span is None:
        return False
    start, end = span
    want = " ".join(item.split()).casefold()
    rows = lines[start + 1:end]
    for i in _rows(lines, span):
        body = lines[i].strip()
        for box in ("- [ ]", "- [x]", "- [X]"):
            if body.startswith(box) and " ".join(body[len(box):].split()).casefold() == want:
                return False
    body = [ln for ln in rows if not ln.strip().startswith("- (none")]
    cut = len(body)
    while cut and not body[cut - 1].strip():
        cut -= 1
    head = [lines[start]] + body[:cut]
    if not head[-1].endswith("\n"):
        head[-1] += "\n"
    lines[start:end] = head + [f"- [ ] {item}\n"] + body[cut:]
    unfinished.before_write(summary_path.parent)   # only for a row that is added (#1294)
    summary_path.write_text("".join(lines), encoding="utf-8")
    return True


def reopen_needs_human_item(summary_path: Path, item: str) -> bool:
    """Turn the ticked ``- [x] <item>`` row of §6 back into ``- [ ] <item>``; True iff it did.

    The ONE deliberate exception to "a tick is the human's final clearance", which C6 and
    :func:`ensure_needs_human_item` honour for every other row. It exists for a single row:
    the flow's "same-wave conflict check could not complete" row (#782,
    ``flow._same_wave_refused``). A tick there asks the next accept to run that check again;
    it never means "accept without the check". So when the retried check fails again, the
    flow re-opens the row, and the accept stays refused until a check completes. Nothing
    else calls this, and no other row is ever re-opened.

    Reads and writes the §6 C6 reads (:func:`_needs_human_section`: the last §6 block) and
    changes only that row's box, found by line position as :func:`ensure_needs_human_item`
    finds a row, matched on the same whitespace- and case-insensitive text. A summary with
    no §6, or no such ticked row (absent, or open already), is not touched: False.
    """
    if not summary_path.exists():
        return False
    lines = summary_path.read_text(encoding="utf-8").splitlines(keepends=True)
    span = _section_span(lines, NEEDS_HUMAN_HEADING)
    if span is None:
        return False
    want = " ".join(item.split()).casefold()
    for i in _rows(lines, span):
        line = lines[i]
        body = line.lstrip()
        for box in ("- [x]", "- [X]"):
            if (body.startswith(box)
                    and " ".join(body[len(box):].split()).casefold() == want):
                lines[i] = line[:len(line) - len(body)] + "- [ ]" + body[len(box):]
                unfinished.before_write(summary_path.parent)
                summary_path.write_text("".join(lines), encoding="utf-8")
                return True
    return False


def unrecordable(summary_path: Path) -> str:
    """Why a sign-off cannot be written into this summary, or ``""`` when it can.

    The single place that answers "is this artifact signable?". :func:`record` raises on it,
    and ``flow`` consults it BEFORE the C6 accept-guard: ``open_needs_human`` is deliberately
    lenient, so on a summary with no §6 heading it scans the whole document and can return
    "blocked" for an accept — stopping before the repair path and stranding the bundle
    exactly as an unrepaired malformed summary does (#330 review). Whether the artifact can
    be written to is a property of the artifact, not of the decision, so it is settled first.

    A §9 that exists but carries no ``- Outcome:`` line counts as unrecordable: ``set_field``
    would substitute nothing and return success, so ``pdca signoff --accept`` exited 0 while
    leaving the bundle at AWAITING_SIGNOFF — a silent no-op reported as a sign-off.

    **A missing §6 counts too, and that is the subtle one.** :func:`open_needs_human` falls
    back to scanning the whole document, which is safe only while the checkboxes survive
    SOMEWHERE — deleting the heading finds more items, deleting the *section* deletes its
    items with it. Then C6 sees an empty list and reads "the human cleared everything" from
    an artifact that merely lost the evidence, so an accept records and publish is released
    (#330 review). Section deletion is explicitly in the leaf-damage threat model
    (``flow._isolate``), so zero surviving checkboxes cannot be treated as proof C6 is clear.
    Reassembly rebuilds §6 from the review artifacts, which is where the real items live.
    """
    if not summary_path.exists():
        return "no SUMMARY.md"
    text = summary_path.read_text(encoding="utf-8")
    section = signoff_section(text)
    if not section:
        return f"no '## {SIGNOFF_HEADING}' section that is clearly the driver's own"
    if not _OUTCOME_RE.search(section):
        return f"'## {SIGNOFF_HEADING}' has no '- Outcome:' field to record into"
    if not _needs_human_section(text, whole_on_missing=False):
        return (f"no '## {NEEDS_HUMAN_HEADING}' section — C6 cannot be evaluated, and an "
                "empty scan is not evidence the human cleared it")
    return ""


def record(summary_path: Path, *, action: str, by: str, date: str, delta: str = "") -> None:
    """Write the human's §9 decision into ``SUMMARY.md`` in place.

    ``action`` is one of ``accept`` / ``iterate-do`` / ``iterate-plan`` / ``discontinue``.

    Raises ``ValueError`` rather than half-writing: see :func:`unrecordable` for what counts.
    The contract is that this function records or it raises — never "returns having changed
    nothing", which is what let a `--accept` exit 0 over a bundle it did not sign off. Callers
    all handle the raise (``cli._signoff`` reports and exits 1; ``flow._apply_decision``
    quarantines the summary so the bundle reassembles). Raises ``unfinished.Unsettled``, with
    nothing written either, when the record of an unfinished gate run stands in the way (#1294):
    asked last, so that a sign-off refused for anything else leaves that record.
    """
    outcome = ACTION_TO_OUTCOME[action]
    problem = unrecordable(summary_path)
    if problem:
        raise ValueError(
            f"{summary_path}: {problem} — refusing to record a sign-off into a malformed "
            "SUMMARY.md (the decision would be unreadable, so the bundle would never "
            "advance). Re-run Check to reassemble it.")
    text = summary_path.read_text(encoding="utf-8")

    def set_field(body: str, label: str, value: str) -> tuple[str, int]:
        """``(body, substitutions)`` — the count matters for ``Outcome``, see below.

        ``value`` is unsanitised human text (a sign-off rationale or a ``--by``), so
        it MUST NOT be passed to ``re.subn`` as the ``repl`` string — that argument
        is a replacement TEMPLATE and has its own backslash-escape syntax (``\\g<1>``,
        ``\\1``, ...), which `re.sub`'s documentation contrasts with a callable `repl`:
        a callable's return value is used as-is, with no escape processing. A string
        `repl` raised `re.error` on a value containing e.g. `\\W` and silently expanded
        a value that happened to spell a valid group reference (#529). A callable
        closes over `value` and returns it, so every byte the human wrote is recorded
        literally, whatever it contains — except line breaks, which become spaces.

        Each run of line-boundary characters (:data:`_LINE_BREAKS_RE`) is replaced by one
        space, so the value stays on its field's line (#604). A value with a line break in
        it could otherwise put a ``## 6. NEEDS-HUMAN`` heading into §9, where it would be
        the LAST such heading — the one :func:`_needs_human_section` takes as the real §6 —
        and its ticks would retire deferred findings the human never cleared. Done here,
        not at each caller, so the CLI, the flow and ``cleanup`` all get the same rule. A
        value with no line break is recorded byte-for-byte, as before.
        """
        value = _LINE_BREAKS_RE.sub(" ", value)
        pat = re.compile(rf"^(- {re.escape(label)}:).*?$", re.MULTILINE)
        def repl(m: re.Match[str]) -> str:
            return f"{m.group(1)} {value}" if value else m.group(1)
        new, n = pat.subn(repl, body, count=1)
        return (new, n) if n else (body, 0)

    lines = text.splitlines(keepends=True)
    start, end = _section_span(lines, SIGNOFF_HEADING) or (0, 0)
    updated, wrote_outcome = set_field("".join(lines[start:end]), "Outcome", outcome)
    # Asserted on the MATCH COUNT, not on the text changing: re-recording the same outcome
    # (the batch sweep defers an iterate-do, then the single-issue path applies it) is a
    # legitimate no-op whose text is identical, and treating that as a failure broke a real
    # flow. What must never pass silently is the field not being there at all.
    if not wrote_outcome:
        raise ValueError(
            f"{summary_path}: '- Outcome:' was not substituted in '## {SIGNOFF_HEADING}' — "
            "refusing to report a sign-off that did not take. Re-run Check to reassemble it.")
    # These counts are checked too, not discarded. A §9 missing `- By / date:` loses the
    # sign-off attribution; a §9 missing `- Iteration delta (if iterating):` loses the
    # human's stated reason for the iterate, which `driver._carry_forward_into_brief` folds
    # into the brief — so the next Do would rebuild knowing only that it was rejected, not
    # why, and the human's requested change would be silently dropped (#330 review). Both
    # raise BEFORE the write below, so a refusal never leaves a half-recorded §9.
    updated, wrote_by = set_field(updated, "By / date", f"{by} / {date}")
    if not wrote_by:
        raise ValueError(
            f"{summary_path}: '## {SIGNOFF_HEADING}' has no '- By / date:' field — refusing "
            "to record a sign-off with no attribution. Re-run Check to reassemble it.")
    if delta:
        updated, wrote_delta = set_field(updated, "Iteration delta (if iterating)", delta)
        if not wrote_delta:
            raise ValueError(
                f"{summary_path}: '## {SIGNOFF_HEADING}' has no "
                "'- Iteration delta (if iterating):' field — refusing to record an iterate "
                "whose reason would be dropped before the next Do reads it. Re-run Check to "
                "reassemble it.")
    # By line position, not by finding §9's text: a note above it can quote a §9 that is
    # byte-for-byte the real one, and the first match of that text is the quote (#710).
    lines[start:end] = [updated]
    unfinished.before_write(summary_path.parent)
    evidence.write(summary_path.parent, summary_path.name, "".join(lines))


def _around(lines: list[str]) -> tuple[list[str], list[str], int] | None:
    """What a sign-off session must leave as it was for §9 to be put back: the words of the
    heading above the driver's own §9 and of the one that ends it, and how many §9 headings stand
    above §6, where none belongs. ``None``: no §9 is the driver's own."""
    own = _own_signoff(lines)
    if own is None:
        return None
    above = next((line for line in reversed(lines[:own.start]) if line.startswith("## ")), "")
    return (above.split(), "".join(lines[own.end:own.end + 1]).split(),
            sum(names(line, SIGNOFF_HEADING) for line in lines[:own.six]))


def signoff_digest(text: str) -> str:
    """A digest of all that :func:`put_back_signoff` goes by in SUMMARY.md's ``text``: two texts
    have the same one exactly when it finds nothing to put back in the one from the other. So the
    record of a sign-off session (#1296, :mod:`unfinished`) can be compared by it later on."""
    lines = text.splitlines(keepends=True)
    span = _section_span(lines, SIGNOFF_HEADING)
    seen = [_around(lines), None if span is None else lines[slice(*span)]]
    return hashlib.sha256(json.dumps(seen).encode("ascii")).hexdigest()


def put_back_signoff(summary_path: Path, before: str | None) -> bool | None:
    """Make §9 read as in ``before``, SUMMARY.md's text before a sign-off session, again (#710).
    True when it had to be put back; False when it reads so already, or there is no SUMMARY.md to
    read an outcome from; ``None`` when it cannot be shown to read so.

    Only §9's own lines are replaced, so the §6 ticks and the §10 lines the session wrote are
    kept. ``None`` when the file was not there, or not readable, before; when §9 is gone, or a
    second one was added; and when it no longer stands between the two headings it stood between,
    since its lines may then be another section's. Raises when the file cannot be read or written.
    """
    if not summary_path.exists():
        return False
    if before is None:
        return None
    lines = summary_path.read_text(encoding="utf-8").splitlines(keepends=True)
    was = before.splitlines(keepends=True)
    if _around(lines) != _around(was):
        return None
    span, had = _section_span(lines, SIGNOFF_HEADING), _section_span(was, SIGNOFF_HEADING)
    if span is None or had is None or lines[slice(*span)] == was[slice(*had)]:
        return False
    lines[slice(*span)] = was[slice(*had)]
    evidence.write(summary_path.parent, summary_path.name, "".join(lines))
    now = signoff_section(summary_path.read_text(encoding="utf-8"))
    return True if now == signoff_section(before) else None


def hidden_rows(before: str, after: str) -> list[str]:
    """Each §6 row that was open in ``before``, SUMMARY.md's text before a sign-off session, and
    that C6 no longer sees although ``after``, its text as the session left it, still has it,
    open: in an example (:func:`_rows`), or outside §6, in §9 too (#710)."""
    lines = after.splitlines()
    span = _section_span(lines, NEEDS_HUMAN_HEADING)
    if span is None:
        return []   # C6 then reads the whole file, and nothing is recorded (:func:`unrecordable`)
    was = [row[5:] for row in needs_human_rows(before)]

    def row_of(line: str) -> str:
        """The row a box line is: the longest it opens with, since a note may follow its text."""
        return max((row for row in was if line.strip()[5:].startswith(row)), key=len, default="")
    rows = set(_rows(lines, span))
    seen = {row_of(lines[i]) for i in rows if lines[i].lstrip().startswith(_BOXES)}
    unseen = {row_of(line) for i, line in enumerate(lines)
              if i not in rows and line.lstrip().startswith("- [ ]")}
    return [row for row in needs_human_rows(before, ("- [ ]",)) if row[5:] in unseen - seen]


def reopen_hidden_rows(summary_path: Path, before: str, after: str) -> list[str]:
    """Add back, open, each of :func:`hidden_rows`, also one that the session moved into §9, which
    has been put back since (:func:`put_back_signoff`). Returns them. So an example's box can be
    left out of C6 without a stray fence, or one put around a row, clearing what nobody ticked
    (#710)."""
    hidden = hidden_rows(before, after)
    for row in hidden:
        ensure_needs_human_item(summary_path, row[5:].strip())
    return hidden


def only_signoff_differs(before: str, now: str) -> bool:
    """Whether SUMMARY.md, which reads ``now`` after a sign-off session, is right again as soon as
    §9's own lines read as in ``before``, its text before that session (#1296): §9 stands where it
    stood, and the session hid no §6 row (:func:`hidden_rows`)."""
    was, lines = (text.splitlines(keepends=True) for text in (before, now))
    return _around(lines) == _around(was) and not hidden_rows(before, now)


def _section(text: str, heading: str, *, whole_on_missing: bool) -> str:
    """Return the ``## ...`` section ``heading`` names, §6 or §9, its heading line included.

    ``whole_on_missing`` says what an ABSENT heading means. It has no default because the
    two callers need opposite answers — their failure directions are opposite:

    * ``True`` — fall back to the whole text. Correct for §6 NEEDS-HUMAN: scanning
      everything finds *more* ``- [ ]`` items, so a malformed summary blocks accept harder.
      Fails safe.
    * ``False`` — return ``""``. Required for §9, which is the AUTHORITY section. Falling
      back there let **any** ``- Outcome:`` line in the file grant a sign-off, so a summary
      whose §9 heading was lost or demoted to ``###`` read as COMPLETE — with §6 items still
      unticked — and COMPLETE releases publish (#327). The C6 accept-guard only covers the
      *write* path (:func:`record`); :mod:`state` trusts this read outright, so it is the
      one place leniency cannot be afforded.

    A leaf with Write/Bash can leave any bundle file malformed (``flow._isolate``), so this
    is a live input, not a theoretical one.

    Which headings count is :func:`heading_is` — a prefix plus a boundary, so a lookalike
    cannot pose as the section — and which of several is :func:`_section_span`.
    """
    lines = text.splitlines(keepends=True)
    span = _section_span(lines, heading)
    if span is None:
        return text if whole_on_missing else ""
    return "".join(lines[span[0]:span[1]])


def _section_span(lines: list[str], heading: str) -> tuple[int, int] | None:
    """``(start, end)`` line indices of the section :func:`_section` returns, or ``None`` when
    there is none — for a caller that must write back into that section, at that position.

    §9 is the driver's own (:func:`_own_signoff`). §6 is the last one above that which no block
    quotes; of several, none when a block is left open there. It runs to the driver's own
    closing sections (:class:`_Own`), or to the end of a file without them, so no heading in a
    note takes the rows below it out of C6's sight."""
    own = _own_signoff(lines)
    if heading == SIGNOFF_HEADING:
        return (own.start, own.end) if own else None
    top = own.top if own else len(lines)
    found = [i for i in range(top) if names(lines[i], heading)]
    if len(found) > 1:
        quoted, left = _blocks(lines[:top])
        found = [i for i in found if not quoted[i] and left == top]
    return (found[-1], top) if found else None
