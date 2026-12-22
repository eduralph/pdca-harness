#!/usr/bin/env python3
"""PreToolUse guard for the builder subagent — enforces the STOP discipline.

The Do beat MAY push to a feature/draft branch and open a draft PR (useful for
CI), but MUST NOT mark a PR ready or merge it — that is the human's Check
sign-off step (docs 01/03 §STOP discipline). This is enforced mechanically here
rather than asked of the model: scoped to the builder subagent via a PreToolUse
hook, so the human and the driver's accept step can still mark PRs ready.

Protocol (Claude Code hooks): read the tool call as JSON on stdin; exit 0 to
allow, exit 2 to block (stderr is shown to the model). Compound commands are
split on shell operators and every segment must pass — matching how Claude Code
itself evaluates Bash permission rules.

Second protocol (vendor-neutral, used by pdca_harness.guard's `gh` PATH shim so
non-claude builders get the SAME single-sourced rules):
``builder_guard.py --command "<command line>"`` — exit 0 to allow, 2 to block.

Its parser (issue #957, ADR-0024): the guard gives a verdict only in a Python
that imports bashwalker, its exactly pinned shell reader, with ``walk`` and
``ParseRefused``. The rules below still decide; #898 switches them to read the
line through ``walk``. Started by a Python without it (such as the system
``python3`` the hook registration names), the hook first reads its command, then
re-runs this file once, under the first of these that exists:
``$PDCA_GUARD_PYTHON`` (an absolute path; the driver sets it to its own Python,
and a set value is never passed over), else ``<root>/.venv/bin/python3`` or the
Windows ``<root>/.venv/Scripts/python.exe``, where ``<root>/.claude/hooks/``
holds this file, else the same two under ``$CLAUDE_PROJECT_DIR``. The re-run is
isolated (``-I``), gets the command as JSON on stdin and has 30 s to answer; its
exit code and stderr count only when it reports that it loaded bashwalker. With
no such Python in reach, a command whose text names ``gh`` is blocked, with how
to install the parser (``make install``), and any other command is allowed. No
failure ends in an exit other than 0 or 2: Claude Code reads any other exit as
"allow".
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import warnings

# Segments matching these (after stripping leading wrappers) are blocked.
BLOCKED = [
    re.compile(r"^gh\s+pr\s+ready\b"),
    re.compile(r"^gh\s+pr\s+merge\b"),
    re.compile(r"^gh\s+pr\s+review\b.*--approve"),
]
_SEPARATORS = re.compile(r"&&|\|\||;|\|&|\||&|\n")
_WRAPPERS = ("timeout", "time", "nice", "nohup", "stdbuf", "env")
# A `gh pr` invocation carrying command substitution can't be statically verified —
# the substituted text could expand to `ready`/`merge` (e.g. `gh pr $(echo ready)`).
# Deny it outright rather than trying to evaluate shell.
_GH_PR = re.compile(r"\bgh\s+pr\b")
_SUBSTITUTION = re.compile(r"\$\(|`")

_BLOCK_MSG = (
    "Blocked by the builder STOP discipline: the Do beat must not "
    "mark a PR ready or merge it. Push and open a DRAFT PR instead; "
    "the ready-mark happens at human Check sign-off (docs 03 §Do)."
)
_SUBST_MSG = (
    "Blocked by the builder STOP discipline: `gh pr` with command substitution "
    "cannot be statically verified — write the gh arguments literally."
)

# With no Python in reach that has the parser, a command whose text names `gh` as a
# word is blocked with this message, and any other command is allowed.
_GH_WORD = re.compile(r"\bgh\b")
_NO_PARSER_MSG = (
    "Blocked by the builder STOP discipline: this `gh` command cannot be checked, because "
    "no Python the guard can reach has its parser, bashwalker. Install it into the "
    "instance's environment: run `make install` in the instance root (`scripts/install.ps1` "
    "on Windows). Or set PDCA_GUARD_PYTHON to the absolute path of a Python that has "
    "bashwalker==0.2.1 in its own site-packages: the guard runs that Python isolated (-I), "
    "so it reads no user site-packages and no PYTHONPATH."
)
# The re-run: its flag, its bound in seconds (below Claude Code's 60 s hook timeout), and
# the line it prints on stdout once bashwalker is loaded. A program that is not this file
# in a Python with bashwalker (say PDCA_GUARD_PYTHON=/bin/true) never prints that line,
# so its exit code is not a verdict.
_CHILD = "--child"
_CHILD_TIMEOUT = 30
_LOADED = b"pdca-guard: bashwalker loaded"
_HOOK = os.path.abspath(__file__)


def _segments(command: str) -> list[str]:
    return [s.strip() for s in _SEPARATORS.split(command) if s.strip()]


def _strip_wrappers(seg: str) -> str:
    parts = seg.split()
    while parts and parts[0] in _WRAPPERS:
        parts = parts[1:]
        # skip a trailing numeric arg to `timeout`/`nice` etc. if present
        while parts and parts[0].lstrip("-").replace(".", "").isdigit():
            parts = parts[1:]
    return " ".join(parts)


def block_reason(command: str) -> str:
    """The STOP-discipline violation in ``command``, or "" if it passes."""
    for seg in _segments(command):
        normalized = _strip_wrappers(seg)
        for pat in BLOCKED:
            if pat.search(normalized):
                return _BLOCK_MSG
        if _GH_PR.search(normalized) and _SUBSTITUTION.search(normalized):
            return _SUBST_MSG
    return ""


def _verdict(command: str, child: bool = False) -> int:
    reason = block_reason(command)
    if reason:
        if child:
            # UTF-8, with no newline translation: the parent decodes it and writes it to its
            # own stderr, so the text reads exactly as it would had the parent judged.
            sys.stderr.buffer.write(reason.encode("utf-8") + b"\n")
            sys.stderr.buffer.flush()
        else:
            print(reason, file=sys.stderr)
        return 2
    return 0


def _no_parser(command: str, why: str) -> int:
    """The verdict without the parser: 2 for a command whose text names ``gh``, else 0."""
    if not _GH_WORD.search(command):
        return 0
    try:
        print(f"{_NO_PARSER_MSG}\n{why}", file=sys.stderr)
    except Exception:
        pass  # the block stands even when it cannot be explained
    return 2


def _parser_problem() -> str:
    """Why this Python cannot use bashwalker, or "" when it can."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # no import warning on stderr, none raised
            import bashwalker
        missing = [name for name in ("walk", "ParseRefused") if not hasattr(bashwalker, name)]
    except BaseException as exc:  # an ImportError, an OSError from tree-sitter, anything
        return f"importing bashwalker raised {type(exc).__name__}: {exc}"
    return f"bashwalker has no {' or '.join(missing)}" if missing else ""


def _venv_python() -> str:
    """The Python of the first instance environment that exists, or "". ``os.path.exists``
    follows links, so a dangling one (its system Python upgraded away) is passed over."""
    roots = [os.path.dirname(os.path.dirname(os.path.dirname(_HOOK)))]
    project = os.environ.get("CLAUDE_PROJECT_DIR", "")
    if project:
        roots.append(project)
    for root in roots:
        for python in (os.path.join(root, ".venv", "bin", "python3"),
                       os.path.join(root, ".venv", "Scripts", "python.exe")):
            if os.path.exists(python):
                return python
    return ""


def _rerun(command: str, problem: str) -> int:
    """``command`` judged by this file re-run once in a Python that has the parser (see the
    module docstring), or :func:`_no_parser`'s verdict when there is none."""
    tried = f"{sys.executable} cannot use bashwalker ({problem})"
    python = os.environ.get("PDCA_GUARD_PYTHON", "")
    if python and not os.path.isabs(python):
        return _no_parser(command, f"{tried}, and PDCA_GUARD_PYTHON must be an absolute path, "
                                   f"not {python!r}.")
    python = python or _venv_python()
    if not python:
        return _no_parser(command, f"{tried}, PDCA_GUARD_PYTHON is not set, and neither the "
                                   "instance root nor $CLAUDE_PROJECT_DIR has a .venv.")
    # The command as this process read it, as ASCII JSON: what the re-run judges does not
    # depend on how either Python decodes its stdin or its arguments.
    payload = json.dumps({"tool_input": {"command": command}}).encode("ascii")
    try:
        child = subprocess.Popen([python, "-I", _HOOK, _CHILD], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except Exception as exc:  # not there, not executable, …
        return _no_parser(command, f"{tried}, and {python} could not be started: {exc}.")
    try:
        out, err = child.communicate(payload, timeout=_CHILD_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            child.kill()  # not waited for: a process it started may keep its pipes open
        except Exception:
            pass
        return _no_parser(command, f"{tried}, and {python} gave no answer within "
                                   f"{_CHILD_TIMEOUT} s.")
    if child.returncode in (0, 2) and _LOADED in out.splitlines():
        if err:
            sys.stderr.write(err.decode("utf-8", "replace"))
        return child.returncode
    return _no_parser(command, f"{tried}, and neither can {python} "
                               f"(it exited {child.returncode}).")


def _command(argv: list[str], child: bool) -> str:
    """The command line to judge, or "" when there is none."""
    if argv[:1] == ["--command"]:
        # Vendor-neutral CLI mode (the guard.py PATH shim): the command line is
        # an argument, no JSON envelope.
        return argv[1] if len(argv) > 1 else ""
    try:
        # A re-run reads the ASCII JSON _rerun writes; Claude Code's call is read as ever.
        data = json.loads(sys.stdin.buffer.read().decode("ascii")) if child \
            else json.load(sys.stdin)
    except Exception:
        return ""  # not a parseable tool call — let other layers decide
    # Nor is JSON that parses but is not a tool call: not an object, a `tool_input`
    # that is not an object, a `command` that is not a string.
    if not isinstance(data, dict):
        return ""
    tool_input = data.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return ""
    command = tool_input.get("command", "")
    return command if isinstance(command, str) else ""


def main() -> int:
    """0 to allow, 2 to block; never anything else, whatever fails."""
    command = ""
    try:
        argv = sys.argv[1:]
        child = argv[:1] == [_CHILD]
        command = _command(argv, child)
        if not command:
            return 0
        problem = _parser_problem()
        if not problem:
            if child:
                sys.stdout.buffer.write(_LOADED + b"\n")
                sys.stdout.buffer.flush()
            return _verdict(command, child)
        if child:  # a re-run never re-runs
            return _no_parser(command, f"{sys.executable} cannot use bashwalker ({problem}).")
        return _rerun(command, problem)
    except BaseException as exc:
        # Judged as with no parser, so no failure turns a `gh` command into an allow. With
        # no command read yet there is nothing to judge, as for input that does not parse.
        return _no_parser(command, f"The guard failed: {type(exc).__name__}.")


def _exit(code: int) -> None:
    """Exit with ``code``. The streams are flushed here first, with any failure ignored:
    a flush that fails at interpreter shutdown would make the exit status 120."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except BaseException:
            pass
    os._exit(code)


if __name__ == "__main__":
    _exit(main())
