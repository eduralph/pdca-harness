"""The brief's ``Architecture`` field: where a change sits in the target's design (#1227).

``[plan].architecture`` in ``pdca.toml`` names the target's architecture documents once, as
paths inside the target checkout. With it set, every Plan session is told to read them and to
fill the field below, and a brief that leaves it empty is held before Do. Unset, nothing here
does anything: no prompt text, no check.

The field's text lives here and not in ``templates/brief.md.tpl``. The setting is read at run
time and the template is a static file, so a line there would reach every instance, the ones
that name no architecture document included.

A configured document that does not exist is REPORTED and holds nothing. The path is checked in
the checkout as it stands, which can be on another branch than the brief's, and an instance with
several targets may have the document in only one of them. What the brief says is the gate: the
planner is told to name a document it could not read in the field.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import brief, rubric, signoff

LABEL = "Architecture"

#: The field's parts, each with the placeholder the planner replaces. Nested bullets are read
#: by label like the brief's own fields, so no name here may be one of those.
PARTS = (
    ("Layers", "<the layer or component each touched module belongs to>"),
    ("Adds", "<`none`, or each new module and each new dependency across layers>"),
    ("Migration step", "<`none`, or the planned step this serves or works against, and which>"),
    ("Docs update", "<`none`, or the path of each architecture document this PR must update>"),
)
_DOCS_UPDATE = "Docs update"

_NONE_RE = re.compile(r"[`*_\s]*none\b", re.IGNORECASE)
# A file by its extension (two characters or more, so "i.e." names none), or a path in backticks.
_FILE_RE = re.compile(r"[\w/-]\.[A-Za-z]\w+\b|`(?![nN]/[aA]`)[\w.-]*/[\w./-]*\w`")


def _documents(cfg) -> list[str]:
    """The configured documents; none for a synthetic config that has no such setting."""
    return list(getattr(cfg, "plan_architecture", None) or [])


def template() -> str:
    """The unfilled field, as the planner is given it."""
    return "\n".join([f"- **{LABEL}:**"] + [f"  - **{name}:** {hint}" for name, hint in PARTS])


def prompt(cfg, *, each: str = "the brief") -> str:
    """What a session that authors briefs is told about the field, or ``""`` when unset."""
    if not _documents(cfg):
        return ""
    listing = "\n".join(f"- {p}" for p in _documents(cfg))
    return (
        "\n\nThis project names its target's architecture documents ([plan].architecture in "
        f"pdca.toml). Paths are relative to the target checkout:\n{listing}\n"
        f"Read them before you settle the scope, and place the change in them: {each} must "
        "carry this field, whichever template it follows, with every part filled and the part "
        f"names kept:\n\n{template()}\n\n"
        "When the documents need an update, `Docs update` names each file by its path; the "
        "update ships in the same PR, so it is in scope. If a document does not exist or cannot "
        "be read, say so in the field. A brief with a part missing, empty or still a `<…>` "
        "placeholder is held before Do."
    )


def _structure(text: str) -> str:
    """``text`` with fenced blocks and HTML comments blanked: a field quoted in one is an
    example or switched off, not the brief's. A block that is never closed runs to the end, as
    Markdown reads it."""
    lines = text.splitlines()
    quoted, left = signoff._blocks(lines)
    shown = "\n".join("" if quoted[i] or i >= left else line for i, line in enumerate(lines))
    # One that opens within a line. Unclosed there it is plain text, which a reader sees.
    return re.sub(r"<!--.*?-->", "", shown, flags=re.DOTALL)


def value(brief_path: Path) -> str:
    """The brief's ``Architecture`` field with all its parts, or ``""`` for none."""
    text = _structure(brief_path.read_text(encoding="utf-8"))
    return (brief._block_for(text, LABEL.lower()) or "").strip()


def _names_document(said: str, documents: list[str]) -> bool:
    return bool(_FILE_RE.search(said)) or any(
        token.rstrip(".") in documents for token in re.findall(r"[\w./-]+", said))


def _unfilled(said: str) -> bool:
    return (not said or said.startswith("<") or brief._is_placeholder(said.strip("`*_ ")))


def for_reviewer(brief_path: Path) -> str:
    """What Check's reviewer is told when the brief carries the field (#1228), else ``""``.

    The brief alone decides, not the setting, so a brief is judged by what it declares even
    when the setting changed after Plan. The row's Item is no 5/5/1 label, so
    :mod:`assemble` reads a NEEDS-HUMAN on it as the human's, which no rebuild answers."""
    field = value(brief_path) if brief_path.exists() else ""
    parts = [brief._block_for(field, name.lower()) for name, _hint in PARTS]
    declared = [p.strip() for p in parts if p is not None]
    if not declared or not field.startswith("-"):
        declared.append(field)      # prose, in place of the parts or in front of them
    if all(_unfilled(p) for p in declared):
        return ""
    return (
        "\n\n## One more row: Architecture\n\nThe brief carries an `Architecture` field: where "
        "Plan placed this change in the target's design. Add one row to the verdict table, "
        "below the last one, its Item cell exactly `Architecture`. Compare the field with what "
        "patch.diff really does: the modules it touches with `Layers`; the modules and the "
        "dependencies across layers it adds with `Adds`; the documents it changes with those "
        "`Docs update` promised. Write PASS when they agree. Any mismatch, or a part left "
        "unfilled, is NEEDS-HUMAN, never FAIL: the human decides whether the architecture or "
        "the patch is wrong, and the Basis names that decision, with path:line. Raise a "
        "mismatch on this row only and never tag it `[impl]`: a rebuild cannot settle it."
    )


def problems(brief_path: Path, cfg) -> list[str]:
    """What the brief's field still lacks. Empty when it is filled, or the setting is off."""
    if not _documents(cfg):
        return []
    field = value(brief_path)
    if not field:
        return [f"brief.md has no filled '{LABEL}' field — [plan].architecture is set, so every "
                "brief places its change in the target's architecture. Add:\n" + template()]
    out = []
    for name, _hint in PARTS:
        said = (brief._block_for(field, name.lower()) or "").strip()
        if _unfilled(said):
            out.append(f"brief.md field '{LABEL}': its '{name}' part is missing, empty or an "
                       "unfilled placeholder")
        elif (name == _DOCS_UPDATE and not _NONE_RE.match(said)
              and not _names_document(said, _documents(cfg))):
            out.append(f"brief.md field '{LABEL}': '{name}' names no file — write `none`, or "
                       "the path of each document to update")
    return out


def missing_documents(d: Path, cfg) -> list[str]:
    """One line for each configured document that is no file in bundle ``d``'s target."""
    if not _documents(cfg):
        return []
    target = rubric._target_root(d, cfg)
    if target is None:
        return ["[plan].architecture: the target checkout cannot be resolved, so whether its "
                "documents exist is not known"]
    found = ((p, rubric._resolve(target, p)) for p in _documents(cfg))
    return [f"[plan].architecture names {p!r}, which is not a file in the target checkout — the "
            "brief's Architecture field was written without it"
            for p, path in found if path is None or not path.is_file()]
