#!/usr/bin/env python3
"""The import graph of the driver package, held against a baseline that may only shrink (#1224).

Architecture §5 gives every module of `template/src/pdca_harness/` a layer, and the migration
(ADR-0016) is to leave one direction of import between the layers. This module reads the graph
from the source, and the layers from §5's component table, and compares two things with
`tests/import_baseline.json`:

* the imports that go **upward**: from a module to one in a higher layer (:data:`LAYERS`).
  An import of `config` is never one (§5: every layer may read the parsed `pdca.toml`);
* the import **cycles**: each set of modules that all reach one another.

An upward import that the baseline does not list fails `tests/test_import_direction.py`, and so
does a module that joins a cycle, or a new cycle. One that is gone passes, and asks for the
baseline to be lowered:

    python3 -m tests.import_ratchet              # report, exit 1 on growth
    python3 -m tests.import_ratchet --update     # take out of the baseline what is gone
    python3 -m tests.import_ratchet --update --allow-growth   # also add what is new

`--allow-growth` is for a maintainer's decision, never the way to a green check: the better
answer to a new entry is to move what both modules use into a lower layer, or to have the
caller hand the value in.

Every import statement counts, at module level and inside functions. An import by a string
(`importlib.import_module`) is not in the graph; :func:`reaches`, which also reads strings,
covers the modules that must never reach `leaves` (#1210).

The layers are this repository's, and a rendered instance carries no `docs/design/`, so the
check lives here and not in `template/tests/`.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "template" / "src" / "pdca_harness"
CHAPTER = ROOT / "docs" / "design" / "architecture" / "05-building-block-view.md"
BASELINE = ROOT / "tests" / "import_baseline.json"

#: §5's layers, lowest first. A module may import from its own layer and from any below it.
#: The order is that of proposal 0002's arrows (orchestration calls the machine, the machine
#: the policies, the effects the roles, all of them the records). The policies stand above the
#: effects, which must not know them; Act and the entry points, which 0002 does not draw, on top.
LAYERS = ("Records", "Roles", "Effects", "Policies", "Machine", "Orchestration",
          "Act and housekeeping", "Entry and config")
#: Importing it is never upward, whatever its layer.
CONFIG = "config"

#: The modules split out of `leaves` and `integrate` (#1059), which must not reach `leaves`
#: again, lazily or by a string (#1210). One line each: a further module is added here only.
NEVER_REACH_LEAVES = ("do_safety", "integ_tree", "leaf_confine", "publisher_confine", "targets")

UPDATE = "python3 -m tests.import_ratchet --update"
ABOUT = (f"The upward imports and the import cycles of template/src/pdca_harness/. May only "
         f"shrink; see tests/import_ratchet.py. Lower it with: {UPDATE}")

Graph = dict[str, set[str]]


class State(NamedTuple):
    """What the source holds now, or what the baseline allows."""
    upward: set[tuple[str, str]]
    cycles: list[set[str]]


def read_sources(package: Path = PACKAGE) -> dict[str, str]:
    """module name (`leaves`, `roles.reviewer`, `__init__`) -> source text."""
    return {".".join(p.relative_to(package).with_suffix("").parts): p.read_text(encoding="utf-8")
            for p in sorted(package.rglob("*.py"))}


# -- the graph ----------------------------------------------------------------------------

def _module(path: list[str], known: Iterable[str]) -> str | None:
    """The module of the package that the dotted `path` below it names, if it is one."""
    for name in (".".join(path), ".".join([*path, "__init__"])):
        if name in known:
            return name
    return None


def _targets(node: ast.AST, module: str, known: Iterable[str]) -> Iterator[str]:
    """The modules of the package that one import statement in `module` imports."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            first, *rest = alias.name.split(".")
            if first == PACKAGE.name:
                found = _module(rest, known)
                if found:
                    yield found
    elif isinstance(node, ast.ImportFrom):
        path = node.module.split(".") if node.module else []
        if node.level:
            package = module.split(".")[:-1]
            path = package[:len(package) - (node.level - 1)] + path
        elif path[:1] == [PACKAGE.name]:
            path = path[1:]
        else:
            return
        for alias in node.names:    # `from .x import y`: y is a module, or a name of x
            found = _module([*path, alias.name], known) or _module(path, known)
            if found:
                yield found


def graph(sources: dict[str, str]) -> Graph:
    """module -> the modules of the package it imports, anywhere in its source."""
    return {module: {t for node in ast.walk(ast.parse(text, module))
                     for t in _targets(node, module, sources)} - {module}
            for module, text in sources.items()}


def cycles(imports: Graph) -> list[set[str]]:
    """Each set of two or more modules that all reach one another, the largest first."""
    reach = {}
    for start in imports:
        seen: set[str] = set()
        todo = [start]
        while todo:
            for module in imports[todo.pop()] - seen:
                seen.add(module)
                todo.append(module)
        reach[start] = seen
    found = {frozenset(b for b in reach[a] if a in reach[b]) for a in imports if a in reach[a]}
    return sorted(map(set, found), key=lambda c: (-len(c), sorted(c)))


# -- the layers ---------------------------------------------------------------------------

#: Text up to an HTML comment that opens outside a code span.
_BEFORE_COMMENT = re.compile(r"(?:(`+)(?!`).*?(?<!`)\1(?!`)|`+|(?!<!--)[^`])*")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


def _shown(text: str) -> Iterator[str]:
    """The lines of a Markdown text, without what is in an HTML comment or a fenced block."""
    fence, comment = "", False
    for line in text.split("\n"):
        mark = _FENCE.match(line)
        if fence:
            if mark and mark[1].startswith(fence) and not mark[2].strip():
                fence = ""
            continue
        if mark and not comment:
            fence = mark[1]
            continue
        out = ""
        while line:
            if comment:
                _, end, line = line.partition("-->")
                comment = not end
            else:
                before = _BEFORE_COMMENT.match(line)[0]
                out, line = out + before, line[len(before):]
                comment, line = bool(line), line[4:]
        yield out


def read_layers(chapter: str, modules: Iterable[str]) -> tuple[dict[str, str], list[str]]:
    """(module -> layer, problems) from §5's component table for each of `modules`."""
    where = f"the component table of {CHAPTER.relative_to(ROOT)} (§5.1)"
    rows: list[list[str]] = []
    inside = False
    for line in _shown(chapter):
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", line)[1:]] if line[:1] == "|" else []
        if inside and cells:
            rows.append(cells)
        inside = bool(cells) and (inside or cells[0] == "Target layer")
    if not rows:
        return {}, [f"{where} was not found: no table row starts with `| Target layer |`"]
    layers: dict[str, str] = {}
    problems = []
    for cells in rows[1:]:
        listed = re.findall(r"(?:^|[,;])\s*`([\w./-]+)\.py`", cells[1] if len(cells) > 1 else "")
        if listed and cells[0] not in LAYERS:
            problems.append(f"{where} has a layer `{cells[0]}` that LAYERS in "
                            "tests/import_ratchet.py does not order; add it there")
        for name in (n.replace("/", ".") for n in listed):
            if layers.setdefault(name, cells[0]) != cells[0]:
                problems.append(f"{where} lists `{name}.py` under both {layers[name]} and "
                                f"{cells[0]}; a module has one layer")
    for name in sorted(set(modules) - layers.keys()):
        problems.append(f"`{name.replace('.', '/')}.py` has no row in {where}, so the direction "
                        "of its imports is unknown; add it to the row of its target layer")
    return layers, problems


def upward(imports: Graph, layers: dict[str, str]) -> set[tuple[str, str]]:
    """The imports from a module to one in a higher layer, `config` aside."""
    return {(a, b) for a, targets in imports.items() for b in targets
            if b != CONFIG and LAYERS.index(layers[b]) > LAYERS.index(layers[a])}


# -- the comparison -----------------------------------------------------------------------

def edge(pair: tuple[str, str]) -> str:
    return f"{pair[0]} -> {pair[1]}"


def load(text: str) -> State:
    data = json.loads(text)
    return State({tuple(e.split(" -> ")) for e in data["upward"]},
                 [set(c) for c in data["cycles"]])


def dump(state: State) -> str:
    return json.dumps({"about": ABOUT, "upward": sorted(map(edge, state.upward)),
                       "cycles": [sorted(c) for c in state.cycles]}, indent=2) + "\n"


def _home(cycle: set[str], allowed: list[set[str]]) -> set[str]:
    """The cycle of the baseline that `cycle` shares most modules with; empty if none."""
    home = max(allowed, key=lambda c: len(c & cycle), default=set())
    return home if home & cycle else set()


def _closing(imports: Graph, cycle: set[str], joined: set[str]) -> list[tuple[str, str]]:
    """The imports of or by `joined` that hold `cycle` together: each alone, if taken out,
    breaks it. Where none does alone, every import between `joined` and the cycle."""
    touching = sorted((a, b) for a in cycle for b in imports[a] & cycle if {a, b} & joined)
    alone = [(a, b) for a, b in touching if cycle not in cycles({**imports, a: imports[a] - {b}})]
    return alone or touching


def grown(imports: Graph, now: State, allowed: State) -> list[str]:
    """One message for each way the source is worse than the baseline."""
    out = []
    for a, b in sorted(now.upward - allowed.upward):
        out.append(f"new upward import: {a} -> {b}")
    for cycle in now.cycles:
        home = _home(cycle, allowed.cycles)
        joined = cycle - home
        if joined:
            what = (f"{', '.join(sorted(joined))} joined the import cycle of {len(home)} modules"
                    if home else f"new import cycle: {', '.join(sorted(cycle))}")
            held = ", ".join(map(edge, _closing(imports, cycle, joined)))
            out.append(f"{what}; held in it by: {held}")
    return out


def shrunk(now: State, allowed: State) -> list[str]:
    """One message for each entry of the baseline that the source no longer needs."""
    out = [f"upward import gone: {edge(e)}" for e in sorted(allowed.upward - now.upward)]
    left = {m for c in allowed.cycles for m in c} - {m for c in now.cycles for m in c}
    if left:
        out.append(f"out of every import cycle: {', '.join(sorted(left))}")
    elif lowered(now, allowed).cycles != allowed.cycles:
        out.append("an import cycle fell apart into smaller ones")
    return out


def lowered(now: State, allowed: State) -> State:
    """The baseline without what is gone, and without anything new."""
    kept = [cycle & old for cycle in now.cycles for old in allowed.cycles]
    return State(now.upward & allowed.upward,
                 sorted((c for c in kept if len(c) > 1), key=lambda c: (-len(c), sorted(c))))


HOW_TO_FIX = (
    "Move what both modules use into a lower layer, or have the caller hand the value in.\n"
    "If a maintainer decides that the new import stays, or that §5 gives the module another\n"
    f"layer, record it with:  {UPDATE} --allow-growth\n"
    "and say why in the pull request.")
HOW_TO_LOWER = f"The import graph got better. Lower the baseline in this change:  {UPDATE}"


def current(sources: dict[str, str] | None = None) -> tuple[Graph, State, list[str]]:
    """(graph, state, problems with §5) of the checkout, or of `sources`."""
    imports = graph(read_sources() if sources is None else sources)
    chapter = CHAPTER.read_text(encoding="utf-8") if CHAPTER.is_file() else ""
    layers, problems = read_layers(chapter, imports)
    return imports, State(set() if problems else upward(imports, layers), cycles(imports)), problems


def main(argv: list[str]) -> int:
    if set(argv) - {"--update", "--allow-growth"} or argv == ["--allow-growth"]:
        print("usage: python3 -m tests.import_ratchet [--update [--allow-growth]]", file=sys.stderr)
        return 2
    imports, now, problems = current()
    if problems:
        print("\n".join(problems))
        return 1
    allowed = load(BASELINE.read_text(encoding="utf-8")) if BASELINE.is_file() else State(set(), [])
    worse, better = grown(imports, now, allowed), shrunk(now, allowed)
    print("\n".join([*worse, *better]) or "The import graph matches the baseline.")
    if "--update" in argv:
        new = now if "--allow-growth" in argv else lowered(now, allowed)
        BASELINE.write_text(dump(new), encoding="utf-8")
        print(f"wrote tests/{BASELINE.name}: {len(new.upward)} upward imports, "
              f"cycles of {[len(c) for c in new.cycles]} modules")
        worse = [] if "--allow-growth" in argv else worse
    elif better:
        print(HOW_TO_LOWER)
    if worse:
        print(HOW_TO_FIX)
    return 1 if worse else 0


# -- the modules that must never reach `leaves` (#1210) -----------------------------------

#: A string that is a module's name, a relative one included, perhaps with an object in it
#: after a colon: ``pdca_harness.leaves``, ``.leaves``, ``leaves``,
#: ``pdca_harness.leaves:run_publish``. Text with anything else in it (a message that
#: starts ``leaves:``) is not one.
_MODULE_NAME = re.compile(r"\.*[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?::[A-Za-z_]\w*(?:\.\w+)*)?")

#: The built-ins that run source text: an import in that text is the module's own.
_RUNS_SOURCE = ("exec", "eval", "compile")


def reaches(nodes: Iterable[ast.AST], module: str) -> list[str]:
    """Where ``nodes`` reach the harness's module ``module`` (``"leaves"``), one entry
    each: an import statement that names it in the module it reads from OR in a name it
    takes (``from pdca_harness import leaves`` names it only in the latter); a string that
    is its name as a module (``importlib.import_module("pdca_harness.leaves")``,
    ``sys.modules[".leaves"]``); a name or an attribute that is it (``leaves``,
    ``pdca_harness.leaves``); or source text run by ``exec`` / ``eval`` / ``compile`` that
    does one of these."""
    found: list[str] = []
    for node in nodes:
        if isinstance(node, ast.Import):
            named = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            named = [node.module or "", *(alias.name for alias in node.names)]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            named = [node.value] if _MODULE_NAME.fullmatch(node.value) else []
        elif isinstance(node, ast.Name):
            named = [node.id]
        elif isinstance(node, ast.Attribute):
            named = [node.attr]
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id in _RUNS_SOURCE and node.args
              and isinstance(node.args[0], ast.Constant)
              and isinstance(node.args[0].value, str)):
            try:
                ran = ast.parse(node.args[0].value)
            except (SyntaxError, ValueError):       # not source (ValueError: a NUL byte)
                continue
            named = [module] if reaches(ast.walk(ran), module) else []
        else:
            continue
        if any(module in re.split(r"[.:]", name) for name in named):
            found.append(f"line {node.lineno}: {ast.unparse(node)}")
    return found


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
