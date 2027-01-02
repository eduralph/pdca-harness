#!/usr/bin/env python3
"""The countable exit gates of the migration, held against a baseline that may only get better.

Each step of the migration (ADR-0016, architecture §9.4) is done when its exit gate is met.
This module measures, in the source of `template/src/pdca_harness/`, the gates that can be
counted, and compares them with `tests/exit_gate_baseline.json`, which holds for each measure
where it stands (`now`) and its gate (`at_most`), and for each step whether it is `met`:

* while a step is not met, each of its measures may not pass its `now`;
* once it is met, each may move, but not past its gate;
* a measure that got better passes, and asks for the baseline to follow.

    python3 -m tests.exit_gates              # report, exit 1 if a measure is worse
    python3 -m tests.exit_gates --update     # lower the baseline; mark the steps now met
    python3 -m tests.exit_gates --update --allow-growth   # also take over what is worse

`--allow-growth` is for a maintainer's decision. It never lifts a gate, nor reopens a step that
is met. What a gate says beyond these counts (a token row for every attempt, a schema for the
reviewer's verdict, ...) is not measured, so `met` here is about the counts alone.

What is measured is the code, not its text: a name in a comment or a docstring does not count.
"""

from __future__ import annotations

import ast
import json
import symtable
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "template" / "src" / "pdca_harness"
BASELINE = ROOT / "tests" / "exit_gate_baseline.json"

UPDATE = "python3 -m tests.exit_gates --update"
ABOUT = (f"Where the countable exit gates of the migration (architecture §9.4) stand. May only "
         f"get better; see tests/exit_gates.py. Lower it with: {UPDATE}")

Sources = Mapping[str, str]


class CannotMeasure(Exception):
    """What a measure reads is not where it was: moved or renamed, so its count means nothing."""


def read_sources(package: Path = PACKAGE) -> dict[str, str]:
    """path below the package (`leaves.py`) -> source text."""
    return {p.relative_to(package).as_posix(): p.read_text(encoding="utf-8")
            for p in sorted(package.rglob("*.py"))}


def _text(sources: Sources, name: str) -> str:
    if name not in sources:
        raise CannotMeasure(f"{name} is gone")
    return sources[name]


def _function(tree: ast.Module, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    return next((n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.name == name), None)


def _uses(tree: ast.AST, names: set[str]) -> int:
    """How often code reads or imports one of `names`, bare or as an attribute."""
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
            count += (node.id if isinstance(node, ast.Name) else node.attr) in names
        elif isinstance(node, ast.ImportFrom):
            count += sum(alias.name in names for alias in node.names)
    return count


def markdown_parser_uses(sources: Sources) -> int:
    """Step 1. In the whole package, which holds the accept path: a use cannot leave the count
    by moving to another module."""
    names = {"_section_span", "_OUTCOME_RE", "_needs_human_rows", "_FIELD_RE"}
    return sum(_uses(ast.parse(text, name), names) for name, text in sources.items())


def leaves_subprocess_uses(sources: Sources) -> int:
    """Step 2. Each import of `subprocess` in leaves.py, and each use of a name it binds."""
    tree = ast.parse(_text(sources, "leaves.py"))
    imports, bound = 0, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            got = [a.asname or "subprocess" for a in node.names if a.name == "subprocess"]
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess" and not node.level:
            got = [a.asname or a.name for a in node.names]
        else:
            continue
        imports += bool(got)
        bound.update(got)
    return imports + sum(isinstance(n, ast.Name) and n.id in bound for n in ast.walk(tree))


def leaves_lines(sources: Sources) -> int:
    """Step 3."""
    return len(_text(sources, "leaves.py").splitlines())


def flow_flow_defined(sources: Sources) -> int:
    """Step 4. 1 while flow.py has a `flow` of its own or takes one from elsewhere, else 0."""
    table = symtable.symtable(_text(sources, "flow.py"), "flow.py", "exec")
    return int(any(s.get_name() == "flow" and (s.is_assigned() or s.is_imported())
                   for s in table.get_symbols()))


def drive_and_act_lines(sources: Sources) -> int:
    """Step 4. From the `def` line (decorators aside) to the end of the function."""
    found = _function(ast.parse(_text(sources, "flow.py")), "_drive_and_act")
    if found is None:
        raise CannotMeasure("flow.py has no function _drive_and_act")
    return found.end_lineno - found.lineno + 1


def isolate_calls(sources: Sources) -> int:
    """Step 5. Calls of `_isolate` in flow.py."""
    return sum(isinstance(n, ast.Call)
               and getattr(n.func, "id", getattr(n.func, "attr", None)) == "_isolate"
               for n in ast.walk(ast.parse(_text(sources, "flow.py"))))


#: measure -> (the step it belongs to, how it is read). Its gate and value are in the baseline.
MEASURES: dict[str, tuple[str, Callable[[Sources], int]]] = {
    "uses of _section_span, _OUTCOME_RE, _needs_human_rows and _FIELD_RE": (
        "1 (#712)", markdown_parser_uses),
    "uses of subprocess in leaves.py": ("2 (#711)", leaves_subprocess_uses),
    "lines of leaves.py": ("3 (#716)", leaves_lines),
    "flow.flow is defined": ("4 (#713)", flow_flow_defined),
    "lines of flow._drive_and_act": ("4 (#713)", drive_and_act_lines),
    "calls of _isolate in flow.py": ("5 (#714)", isolate_calls),
}


def measure(sources: Sources) -> tuple[dict[str, int], list[str]]:
    """(measure -> value, one problem for each that cannot be read)."""
    values, problems = {}, []
    for name, (step, read) in MEASURES.items():
        try:
            values[name] = read(sources)
        except CannotMeasure as exc:
            problems.append(f"step {step}: `{name}` cannot be measured: {exc}. If the code moved, "
                            "point the measure in tests/exit_gates.py at where it is now")
    return values, problems


def check_shape(baseline: dict) -> list[str]:
    """Each measure stands in the baseline once, under its step, and nothing else does."""
    there = {(step, name) for step, entry in baseline["steps"].items() for name in entry["measures"]}
    ours = {(step, name) for name, (step, _) in MEASURES.items()}
    return [f"step {step}: `{name}` is in {'the baseline' if (step, name) in there else 'MEASURES'}"
            f" only" for step, name in sorted(there ^ ours)]


def worse(values: dict[str, int], baseline: dict) -> list[str]:
    """One message for each measure past what the baseline allows."""
    out = []
    for step, entry in baseline["steps"].items():
        for name, held in entry["measures"].items():
            limit = held["at_most"] if entry["met"] else held["now"]
            if name in values and values[name] > limit:
                was = "the step is met, so the gate holds" if entry["met"] else f"was {held['now']}"
                out.append(f"step {step}: `{name}` got worse: {values[name]}, {was}; "
                           f"its gate is at most {held['at_most']}")
    return out


def updated(values: dict[str, int], baseline: dict, growth: bool = False) -> dict:
    """The baseline with each better value taken over (each worse one too, with `growth`) and
    each step marked met whose measures are all within their gates."""
    steps = {}
    for step, entry in baseline["steps"].items():
        measures = {name: {"now": values[name] if growth or values[name] < held["now"]
                           else held["now"], "at_most": held["at_most"]}
                    for name, held in entry["measures"].items()}
        met = entry["met"] or all(values[n] <= m["at_most"] for n, m in measures.items())
        steps[step] = {"met": met, "measures": measures}
    return {"about": ABOUT, "steps": steps}


def better(values: dict[str, int], baseline: dict) -> list[str]:
    """One message for each thing the baseline does not say yet. In a step that is met a
    measure may move within its gate, so nothing is asked for it."""
    out = []
    new = updated(values, baseline)
    for step, entry in baseline["steps"].items():
        if entry["met"]:
            continue
        for name, held in entry["measures"].items():
            if values[name] < held["now"]:
                out.append(f"step {step}: `{name}` got better: {values[name]}, was {held['now']}")
        if new["steps"][step]["met"]:
            out.append(f"step {step}: every counted gate is met")
    return out


HOW_TO_FIX = (
    "Put the new code where the step wants it (architecture §9.4), or take as much out.\n"
    "If a maintainer decides that the measure may get worse, record it with:\n"
    f"    {UPDATE} --allow-growth\n"
    "and say why in the pull request. A step that is met stays met: its gate is not lifted.")
HOW_TO_LOWER = f"Lower the baseline in this change:  {UPDATE}"


def dump(baseline: dict) -> str:
    return json.dumps(baseline, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    if set(argv) - {"--update", "--allow-growth"} or argv == ["--allow-growth"]:
        print("usage: python3 -m tests.exit_gates [--update [--allow-growth]]", file=sys.stderr)
        return 2
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    values, problems = measure(read_sources())
    problems += check_shape(baseline)
    if problems:
        print("\n".join(problems))
        return 1
    for step, entry in baseline["steps"].items():
        for name, held in entry["measures"].items():
            print(f"step {step}: {name}: {values[name]} (baseline {held['now']}, gate at most "
                  f"{held['at_most']}{', met' if entry['met'] else ''})")
    if "--update" in argv:
        baseline = updated(values, baseline, growth="--allow-growth" in argv)
        BASELINE.write_text(dump(baseline), encoding="utf-8")
        print(f"wrote tests/{BASELINE.name}")
    bad, good = worse(values, baseline), better(values, baseline)
    if good:
        print("\n".join([*good, HOW_TO_LOWER]))
    if bad:
        print("\n".join([*bad, HOW_TO_FIX]))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
