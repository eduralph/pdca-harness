"""The STOP guard gives a verdict only where its parser is loaded (issue #957).

``.claude/hooks/builder_guard.py`` must not give a verdict without bashwalker, the exactly
pinned shell reader ADR-0024 adds, and no failure inside it may turn into an allow: Claude
Code reads every PreToolUse exit other than 2 as "go ahead". The cells hold it to that:

* **Unchanged verdicts** (criterion 2). With the parser loaded, the exit code and stderr of
  every command in :data:`UNCHANGED` are main's (but for the three rows the #898 allow-list
  corrects), in ``--command`` mode and in JSON mode,
  judged by the launching Python or by a re-run; and the re-run judges the command the
  parent read, however the parent decoded it (:class:`SameCommandThroughTheReRun`).
* **No parser in reach** (criterion 3). A command whose text names ``gh`` is blocked, with
  the fix, and any other is allowed, whether the import raises ``ImportError`` or
  ``OSError`` or the module has no ``walk``.
* **Finding the parser** (criterion 4): ``PDCA_GUARD_PYTHON``, then the hook's instance
  root, then ``$CLAUDE_PROJECT_DIR``, each ``.venv`` in its POSIX and Windows layout; the
  first that exists is started once, never another after it; a run that does not say it
  loaded bashwalker, fails, or hangs past the bound gives no verdict.
* **Never 0-or-2-or-something-else** (criterion 6): JSON that parses but is not a tool call
  exits 0, a block that cannot be written still exits 2, and the hook file is Python 3.8
  syntax.
* **Driver-spawned leaves carry the interpreter** (criterion 5), each case in a fresh
  interpreter, so the probe's per-process cache starts empty; the probe is asked once, also
  when two launches on two threads are the first at once.
* **The shim** (criterion 7) blocks exactly when the hook does; the pin and ADR-0024 are
  where the brief says (supplementary).

Every hook cell runs the REAL hook file as a subprocess; the cells with no parser and the
search cells run a copy of it in a temporary instance root, so nothing depends on what the
host has installed. A launching Python lacks bashwalker through a ``PYTHONPATH`` entry whose
``bashwalker`` cannot be used (nothing is uninstalled). A candidate Python is a small script
that records each start and execs this interpreter, with its site-packages (:data:`HAS`) or
without them (:data:`LACKS_BODY`). The cells that need a real bashwalker skip, naming it,
under an interpreter that cannot import it (:func:`require_bashwalker`, shared with the
guard cells of test_guard_shim.py, test_driver_slice.py and
test_leaf_workspace_admission.py); every other cell runs anyway.

No symbol issue #957 adds is imported, so with the production change reverted the file
loads and fails on verdicts.

    cd template && PYTHONPATH=src python3 -m unittest tests.test_guard_parser
"""

from __future__ import annotations

import ast
import importlib.util
import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from pdca_harness import guard
from pdca_harness.config import Config, LeafConfig

TEMPLATE = Path(__file__).resolve().parents[1]
HOOK = TEMPLATE / ".claude" / "hooks" / "builder_guard.py"
PIN = "bashwalker==0.2.1"
#: Claude Code's default hook timeout, in seconds: a hook that answers later is not waited for.
HOOK_TIMEOUT = 60

#: main's two block texts (`_BLOCK_MSG`, `_SUBST_MSG`) as main's hook prints them.
BLOCK = ("Blocked by the builder STOP discipline: the Do beat must not mark a PR ready or "
         "merge it. Push and open a DRAFT PR instead; the ready-mark happens at human Check "
         "sign-off (docs 03 §Do).\n")
SUBST = ("Blocked by the builder STOP discipline: `gh pr` with command substitution cannot be "
         "statically verified — write the gh arguments literally.\n")
#: #898's block text for a line that names gh and that bashwalker does not trust.
UNTRUSTED = ("Blocked by the builder STOP discipline: this line names gh, and the guard's parser "
             "does not trust its reading of it (quoted text holding a subscript with a "
             "substitution bash may evaluate). Run gh as a plain command; text that holds "
             "brackets and backticks or $(…), such as a Markdown body, goes in a file passed "
             "with --body-file.\n")

#: (command, exit code, stderr) as main's hook gives them (recorded 2026-12-20 on b968224),
#: but for the three rows marked #898, which #898's allow-list, reading the line through
#: bashwalker, judges otherwise.
UNCHANGED = (
    ("gh pr merge 5", 2, BLOCK),
    ("gh pr ready 5", 2, BLOCK),
    ("gh pr review 5 --approve", 2, BLOCK),
    ("timeout 30 gh pr merge 123", 2, BLOCK),
    ("git push origin feat && gh pr ready 123", 2, BLOCK),
    ("gh pr view $(echo 5)", 2, SUBST),
    ("gh pr comment 5 --body 'x; gh pr merge 5'", 0, ""),      # #898: main's false block
    ("bash -c 'cd x && gh pr merge 5'", 2, BLOCK),
    ("gh pr create --draft --body 'see [x](`y`)'", 2, UNTRUSTED),   # #898: not trusted
    ("gh pr view 5", 0, ""),
    ("gh pr create --draft --fill", 0, ""),
    ("gh issue list", 0, ""),
    ("FOO=1 gh pr merge 5", 2, BLOCK),                          # #898: main's false allow
    ("ls -la", 0, ""),
    ("git status", 0, ""),
    ("git checkout gh-pages", 0, ""),
)

#: Input that is no tool call: it does not parse, or parses as something else. Each exits 0.
NOT_A_TOOL_CALL = {
    "unparseable": b"not json",
    "truncated": b'{"tool_input":{"command":"gh pr merge 5"',
    "empty command": b'{"tool_name":"Bash","tool_input":{"command":""}}',
    "a list": b"[]",
    "a string": b'"x"',
    "a number for command": b'{"tool_name":"Bash","tool_input":{"command":5}}',
    "a null tool_input": b'{"tool_input":null}',
    "a string tool_input": b'{"tool_input":"gh pr merge 5"}',
}

#: ``bashwalker/__init__.py`` bodies a launching Python cannot use: the three ways to lack it.
LACKS = {
    "ImportError": "raise ImportError('bashwalker made unimportable by the test')\n",
    "OSError": "raise OSError('a native extension that does not load')\n",
    "no walk": "class ParseRefused(Exception):\n    pass\n",
}
#: A candidate that is this Python: it has bashwalker exactly when this interpreter does.
HAS = f'exec {shlex.quote(sys.executable)} "$@"'
#: This Python without its site-packages (``-S``): no bashwalker, whatever is installed.
LACKS_BODY = f'exec {shlex.quote(sys.executable)} -S "$@"'
MODES = ("command", "json")
#: What a hook run must not inherit from whoever runs the suite: a set guard Python or project
#: dir is one more candidate, and PYTHONPATH or a Python setting another bashwalker.
_AMBIENT = ("PDCA_GUARD_PYTHON", "CLAUDE_PROJECT_DIR", "PYTHONPATH", "PYTHONHOME",
            "PYTHONSAFEPATH", "PYTHONNOUSERSITE", "PYTHONUSERBASE", "PYTHONSTARTUP",
            "PYTHONUTF8", "PYTHONIOENCODING", "PYTHONWARNINGS")

_PARSER_PROBLEM: list[str] = []


def _bashwalker_problem() -> str:
    """Why this interpreter cannot give the hook its parser, or "" when it can. Asked once:
    imported here, and in a child isolated as the hook's re-run is (``-I``)."""
    if not _PARSER_PROBLEM:
        try:
            import bashwalker
            problem = ("" if hasattr(bashwalker, "walk") and hasattr(bashwalker, "ParseRefused")
                       else "it has no walk or ParseRefused")
        except Exception as exc:  # noqa: BLE001 — any failure to import is a missing parser
            problem = f"{type(exc).__name__}: {exc}"
        if not problem:
            isolated = subprocess.run(
                [sys.executable, "-I", "-c",
                 "import bashwalker; bashwalker.walk; bashwalker.ParseRefused"],
                capture_output=True, text=True, timeout=120)
            if isolated.returncode:
                last = (isolated.stderr.strip().splitlines() or ["?"])[-1]
                problem = f"not importable isolated (-I): {last}"
        _PARSER_PROBLEM.append(problem)
    return _PARSER_PROBLEM[0]


def require_bashwalker(case: unittest.TestCase) -> None:
    """Skip ``case`` (or the subtest it runs in) unless this interpreter has bashwalker, the
    STOP guard's parser (issue #957). Without it the guard blocks every ``gh`` command, so a
    cell that needs one allowed cannot pass; the human decision of 2026-12-20 is that such a
    cell skips with a stated reason rather than goes red."""
    problem = _bashwalker_problem()
    if problem:
        case.skipTest(f"needs bashwalker, the STOP guard's parser, which {sys.executable} cannot "
                      f"import ({problem}); run the suite with the instance's "
                      f"`.venv/bin/python3` after `make install`, or with {PIN} installed")


def _env(**extra: str) -> dict[str, str]:
    """This process's environment without :data:`_AMBIENT`, stdio in UTF-8 so stderr compares
    as text on any host locale, and ``extra`` laid over it."""
    env = {k: v for k, v in os.environ.items() if k not in _AMBIENT}
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(extra)
    return env


def run_hook(hook: Path, mode: str, command: str, env: dict[str, str],
             timeout: float = 2 * HOOK_TIMEOUT) -> tuple[int, str]:
    """``hook`` judging ``command``, started by this Python: in ``mode`` "command" as the
    ``gh`` shim asks (``--command``), in "json" as Claude Code does (a tool call on stdin).
    Its exit code and stderr."""
    if mode == "command":
        argv, data = [sys.executable, str(hook), "--command", command], b""
    else:
        argv = [sys.executable, str(hook)]
        data = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}).encode()
    ran = subprocess.run(argv, input=data, capture_output=True, env=env, timeout=timeout)
    return ran.returncode, ran.stderr.decode("utf-8", "replace")


def feed_hook(hook: Path, data: bytes, env: dict[str, str]) -> tuple[int, bytes]:
    """``hook`` given ``data`` as its stdin, started by this Python: its exit code and stderr."""
    ran = subprocess.run([sys.executable, str(hook)], input=data, capture_output=True,
                         env=env, timeout=2 * HOOK_TIMEOUT)
    return ran.returncode, ran.stderr


def hook_in(root: Path) -> Path:
    return root / ".claude" / "hooks" / "builder_guard.py"


class _Fixture(unittest.TestCase):
    """A temporary directory, and the instance roots, shadows and candidates built in it."""

    def setUp(self) -> None:
        if not HOOK.is_file():
            self.skipTest("no STOP guard hook: an instance rendered with ship_merge_guard = false")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()

    def root(self, name: str = "instance") -> Path:
        """An instance root that holds a copy of the real hook, and no ``.venv``."""
        root = self.tmp / name
        hook_in(root).parent.mkdir(parents=True)
        shutil.copy2(HOOK, hook_in(root))
        return root

    def shadow(self, kind: str = "ImportError") -> str:
        """A ``PYTHONPATH`` entry whose ``bashwalker`` the launching Python cannot use, as
        :data:`LACKS` ``[kind]`` says. An isolated re-run never reads it."""
        d = self.tmp / ("shadow-" + kind.replace(" ", "-"))
        (d / "bashwalker").mkdir(parents=True, exist_ok=True)
        (d / "bashwalker" / "__init__.py").write_text(LACKS[kind], encoding="utf-8")
        return str(d)

    def candidate(self, path: Path, body: str) -> Path:
        """An executable script at ``path`` that records each time it is started
        (:meth:`starts`), then runs the shell ``body``."""
        path.parent.mkdir(parents=True, exist_ok=True)
        record = shlex.quote(str(path) + ".starts")
        path.write_text(f"#!/bin/sh\necho started >> {record}\n{body}\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    @staticmethod
    def starts(candidate: Path) -> int:
        record = Path(str(candidate) + ".starts")
        return len(record.read_text(encoding="utf-8").splitlines()) if record.is_file() else 0

    def assert_no_parser_block(self, code: int, err: str, *also: str) -> None:
        """Criterion (3)'s block: exit 2, and stderr says why and how to install the parser."""
        self.assertEqual(code, 2, err)
        for text in ("STOP discipline", "bashwalker", "make install", "scripts/install.ps1",
                     "PDCA_GUARD_PYTHON", *also):
            self.assertIn(text, err)


class UnchangedVerdicts(_Fixture):
    """Criterion (2): with the parser, main's exit code and stderr, in both modes."""

    def test_judged_by_a_python_that_has_the_parser(self) -> None:
        require_bashwalker(self)
        env = _env()
        for command, code, err in UNCHANGED:
            for mode in MODES:
                with self.subTest(command=command, mode=mode):
                    self.assertEqual(run_hook(HOOK, mode, command, env), (code, err))

    def test_judged_through_a_re_run(self) -> None:
        """The launching Python lacks the parser; ``PDCA_GUARD_PYTHON`` has it. The parent
        passes on the re-run's exit code and stderr as they are."""
        require_bashwalker(self)
        hook = hook_in(self.root())
        python = self.candidate(self.tmp / "driver" / "python3", HAS)
        env = _env(PYTHONPATH=self.shadow(), PDCA_GUARD_PYTHON=str(python))
        runs = 0
        for command, code, err in UNCHANGED:
            for mode in MODES:
                with self.subTest(command=command, mode=mode):
                    self.assertEqual(run_hook(hook, mode, command, env), (code, err))
                    runs += 1
                    self.assertEqual(self.starts(python), runs, "not re-run, or re-run twice")


class SameCommandThroughTheReRun(_Fixture):
    """The re-run judges the command the parent read, so a verdict and its stderr are the same
    whether the launching Python or a re-run judged (iteration-5 finding: UTF-16 stdin was
    allowed directly and blocked through the retry). Each input once with the parser loaded
    in the launching Python, once through a re-run, under the stdio encoding named; the
    re-run is isolated, so it ignores PYTHONIOENCODING."""

    def test_the_same_verdict_and_stderr_as_a_direct_judgement(self) -> None:
        require_bashwalker(self)
        hook = hook_in(self.root())
        python = self.candidate(self.tmp / "driver" / "python3", HAS)

        def call(command: str) -> bytes:
            return json.dumps({"tool_input": {"command": command}}).encode("utf-16-le")

        # name: (stdin, the parent's stdio encoding, exit code, whether there is a command)
        cases = {
            "UTF-16-LE, read as UTF-16-LE": (call("gh pr merge 5"), "utf-16-le", 2, True),
            "UTF-16-LE, read as UTF-8": (call("gh pr view 5"), "utf-8", 0, False),
            "a NUL in the command": (b'{"tool_input":{"command":"gh pr merge 5\\u0000"}}',
                                     "utf-8", 2, True),
            "a lone surrogate": (b'{"tool_input":{"command":"gh pr view \\ud800"}}',
                                 "utf-8", 0, True),
            # Read as Latin-1, the UTF-8 no-break space is two characters, and `gh` is no
            # longer a word of its own: allowed. Read again as UTF-8, it would be blocked.
            "UTF-8 read as Latin-1": (
                '{"tool_input":{"command":"gh\u00a0pr merge 5"}}'.encode("utf-8"),
                "latin-1", 0, True),
            # SUBST's dash is not Latin-1: both write it as an escape.
            "a block text Latin-1 cannot write": (
                b'{"tool_input":{"command":"gh pr view $(echo 5)"}}', "latin-1", 2, True),
        }
        for name, (data, encoding, code, has_command) in cases.items():
            with self.subTest(name):
                direct = feed_hook(hook, data, _env(PYTHONIOENCODING=encoding))
                self.assertEqual(direct[0], code, direct[1])
                before = self.starts(python)
                rerun = feed_hook(hook, data, _env(PYTHONIOENCODING=encoding,
                                                   PYTHONPATH=self.shadow(),
                                                   PDCA_GUARD_PYTHON=str(python)))
                self.assertEqual(self.starts(python) - before, int(has_command))
                self.assertEqual(rerun, direct)


class ParserMissing(_Fixture):
    """Criterion (3): no Python in reach has the parser."""

    def test_a_gh_command_is_blocked_and_any_other_allowed(self) -> None:
        hook = hook_in(self.root())
        for kind in LACKS:
            env = _env(PYTHONPATH=self.shadow(kind))
            for mode in MODES:
                with self.subTest(kind=kind, mode=mode):
                    self.assert_no_parser_block(*run_hook(hook, mode, "gh pr view 5", env))
                    self.assertEqual(run_hook(hook, mode, "ls -la", env), (0, ""))
                    self.assertEqual(run_hook(hook, mode, "git status", env), (0, ""))
                    # `gh` as a word with no gh command in it: the accepted over-block, 0 with
                    # the parser (UNCHANGED).
                    self.assert_no_parser_block(
                        *run_hook(hook, mode, "git checkout gh-pages", env))

    def test_input_that_is_no_tool_call_starts_no_candidate(self) -> None:
        """The JSON is read before the search: what is no tool call exits 0 and starts
        nothing, while a tool call does start the candidate, once."""
        root = self.root()
        venv = self.candidate(root / ".venv" / "bin" / "python3", LACKS_BODY)
        env = _env(PYTHONPATH=self.shadow())
        for name in ("a list", "a string tool_input", "truncated"):
            with self.subTest(name):
                self.assertEqual(feed_hook(hook_in(root), NOT_A_TOOL_CALL[name], env), (0, b""))
                self.assertEqual(self.starts(venv), 0, "a candidate started for no tool call")
        code, err = run_hook(hook_in(root), "json", "gh pr view 5", env)
        self.assertEqual(self.starts(venv), 1, "fixture check: a tool call starts it")
        self.assert_no_parser_block(code, err)


class InterpreterFound(_Fixture):
    """Criterion (4): launched by a Python that lacks the parser, the hook is judged by the
    first candidate that exists, which has it."""

    def _assert_judged_by(self, hook: Path, env: dict[str, str], python: Path) -> None:
        for mode in MODES:
            with self.subTest(mode=mode):
                before = self.starts(python)
                self.assertEqual(run_hook(hook, mode, "gh pr view 5", env), (0, ""))
                self.assertEqual(run_hook(hook, mode, "gh pr merge 5", env), (2, BLOCK))
                self.assertEqual(self.starts(python) - before, 2, "one start per judgement")

    def test_the_instance_roots_venv(self) -> None:
        require_bashwalker(self)
        root = self.root()
        python = self.candidate(root / ".venv" / "bin" / "python3", HAS)
        self._assert_judged_by(hook_in(root), _env(PYTHONPATH=self.shadow()), python)

    def test_pdca_guard_python_for_a_hook_with_no_venv(self) -> None:
        """A hook copy where #919 seeds it: a directory with no ``.venv``."""
        require_bashwalker(self)
        hook = hook_in(self.root("do-output"))
        python = self.candidate(self.tmp / "driver" / "python3", HAS)
        self._assert_judged_by(
            hook, _env(PYTHONPATH=self.shadow(), PDCA_GUARD_PYTHON=str(python)), python)

    def test_the_venv_of_claude_project_dir(self) -> None:
        require_bashwalker(self)
        hook = hook_in(self.root("do-output"))
        project = self.tmp / "project"
        python = self.candidate(project / ".venv" / "bin" / "python3", HAS)
        self._assert_judged_by(
            hook, _env(PYTHONPATH=self.shadow(), CLAUDE_PROJECT_DIR=str(project)), python)

    def test_the_windows_layout(self) -> None:
        root = self.root()
        python = self.candidate(root / ".venv" / "Scripts" / "python.exe", HAS)
        self.assertFalse((root / ".venv" / "bin").exists(), "fixture check")
        code, err = run_hook(hook_in(root), "json", "gh pr view 5",
                             _env(PYTHONPATH=self.shadow()))
        self.assertEqual(self.starts(python), 1, ".venv/Scripts/python.exe was not started")
        with self.subTest("judged by it"):
            require_bashwalker(self)
            self.assertEqual((code, err), (0, ""))

    def test_the_order_and_only_the_first(self) -> None:
        """Each candidate in turn is the first that exists: it alone is started."""
        root, project = self.root(), self.tmp / "project"
        order = (("PDCA_GUARD_PYTHON", self.tmp / "driver" / "python3"),
                 ("<root>/.venv/bin", root / ".venv" / "bin" / "python3"),
                 ("<root>/.venv/Scripts", root / ".venv" / "Scripts" / "python.exe"),
                 ("$CLAUDE_PROJECT_DIR/.venv/bin", project / ".venv" / "bin" / "python3"),
                 ("$CLAUDE_PROJECT_DIR/.venv/Scripts",
                  project / ".venv" / "Scripts" / "python.exe"))
        for _name, path in order:
            self.candidate(path, LACKS_BODY)
        for i, (name, path) in enumerate(order):
            with self.subTest(first=name):
                env = _env(PYTHONPATH=self.shadow(), CLAUDE_PROJECT_DIR=str(project))
                if i == 0:
                    env["PDCA_GUARD_PYTHON"] = str(path)
                before = [self.starts(p) for _n, p in order]
                self.assert_no_parser_block(*run_hook(hook_in(root), "json", "gh pr view 5", env))
                started = [self.starts(p) - b for (_n, p), b in zip(order, before)]
                self.assertEqual(started, [int(j == i) for j in range(len(order))])
            if i:
                path.unlink()   # the next one is first now


class InterpreterUnusable(_Fixture):
    """Criterion (4): the first candidate that exists is the only one; when it gives no verdict,
    the result is criterion (3)'s."""

    def test_a_set_pdca_guard_python_without_the_parser_is_not_passed_over(self) -> None:
        root = self.root()
        venv = self.candidate(root / ".venv" / "bin" / "python3", HAS)
        python = self.candidate(self.tmp / "no-parser" / "python3", LACKS_BODY)
        env = _env(PYTHONPATH=self.shadow(), PDCA_GUARD_PYTHON=str(python))
        for mode in MODES:
            with self.subTest(mode=mode):
                before = self.starts(python)
                self.assert_no_parser_block(*run_hook(hook_in(root), mode, "gh pr view 5", env))
                self.assertEqual(self.starts(python) - before, 1)
                self.assertEqual(self.starts(venv), 0, "fell back to .venv")

    def test_a_root_venv_without_the_parser_is_not_passed_over(self) -> None:
        root, project = self.root(), self.tmp / "project"
        venv = self.candidate(root / ".venv" / "bin" / "python3", LACKS_BODY)
        other = self.candidate(project / ".venv" / "bin" / "python3", HAS)
        env = _env(PYTHONPATH=self.shadow(), CLAUDE_PROJECT_DIR=str(project))
        self.assert_no_parser_block(*run_hook(hook_in(root), "json", "gh pr view 5", env))
        self.assertEqual(self.starts(venv), 1)
        self.assertEqual(self.starts(other), 0, "fell through to $CLAUDE_PROJECT_DIR")

    def test_a_pdca_guard_python_that_cannot_be_started(self) -> None:
        root = self.root()
        venv = self.candidate(root / ".venv" / "bin" / "python3", HAS)
        not_executable = self.tmp / "not-executable" / "python3"
        not_executable.parent.mkdir()
        not_executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        not_executable.chmod(0o644)
        for name, python in (("not executable", not_executable),
                             ("not there", self.tmp / "no-such-dir" / "python3")):
            for mode in MODES:
                with self.subTest(name, mode=mode):
                    env = _env(PYTHONPATH=self.shadow(), PDCA_GUARD_PYTHON=str(python))
                    self.assert_no_parser_block(
                        *run_hook(hook_in(root), mode, "gh pr view 5", env))
                    self.assertEqual(self.starts(venv), 0, "fell back to .venv")

    def test_a_run_that_does_not_say_it_loaded_the_parser_gives_no_verdict(self) -> None:
        """Iteration-5 finding: only a run that loaded bashwalker gives the verdict. A program
        that exits 0 or 2 without having loaded it (`/bin/true` as PDCA_GUARD_PYTHON, say) is
        no judge: neither its 0 for a merge nor its 2 for `ls`, nor its stderr, count."""
        root = self.root()
        cases = {
            "exits 0": "cat > /dev/null; exit 0",
            "exits 2": "cat > /dev/null; echo the run's own words >&2; exit 2",
            "exits 1": "cat > /dev/null; exit 1",
            "is a Python without the parser": LACKS_BODY,
        }
        for name, body in cases.items():
            python = self.candidate(self.tmp / name.replace(" ", "-") / "python3", body)
            env = _env(PYTHONPATH=self.shadow(), PDCA_GUARD_PYTHON=str(python))
            for mode in MODES:
                with self.subTest(name, mode=mode):
                    before = self.starts(python)
                    code, err = run_hook(hook_in(root), mode, "gh pr merge 5", env)
                    self.assert_no_parser_block(code, err)
                    self.assertNotIn("own words", err)
                    self.assertEqual(run_hook(hook_in(root), mode, "ls -la", env), (0, ""))
                    self.assertEqual(self.starts(python) - before, 2)

    def test_a_run_that_hangs_is_cut_off_before_claude_codes_timeout(self) -> None:
        root = self.root()
        python = self.candidate(self.tmp / "hangs" / "python3", "exec sleep 600")
        env = _env(PYTHONPATH=self.shadow(), PDCA_GUARD_PYTHON=str(python))
        started = time.monotonic()
        code, err = run_hook(hook_in(root), "json", "gh pr view 5", env, timeout=3 * HOOK_TIMEOUT)
        elapsed = time.monotonic() - started
        self.assertEqual(self.starts(python), 1)
        self.assert_no_parser_block(code, err)
        self.assertLess(elapsed, HOOK_TIMEOUT, "the hook waited past Claude Code's hook timeout")


class GuardPythonValues(_Fixture):
    """Criterion (4): ``PDCA_GUARD_PYTHON`` empty, relative, and a dangling ``.venv`` link."""

    def test_empty_means_not_set(self) -> None:
        root = self.root()
        venv = self.candidate(root / ".venv" / "bin" / "python3", HAS)
        code, err = run_hook(hook_in(root), "json", "gh pr view 5",
                             _env(PYTHONPATH=self.shadow(), PDCA_GUARD_PYTHON=""))
        self.assertEqual(self.starts(venv), 1, "an empty PDCA_GUARD_PYTHON kept .venv untried")
        with self.subTest("judged by it"):
            require_bashwalker(self)
            self.assertEqual((code, err), (0, ""))

    def test_a_relative_value_fails_and_starts_nothing(self) -> None:
        root = self.root()
        venv = self.candidate(root / ".venv" / "bin" / "python3", HAS)
        env = _env(PYTHONPATH=self.shadow(), PDCA_GUARD_PYTHON="python3")
        for mode in MODES:
            with self.subTest(mode=mode):
                self.assert_no_parser_block(*run_hook(hook_in(root), mode, "gh pr view 5", env),
                                            "absolute")
        self.assertEqual(self.starts(venv), 0)

    def test_a_dangling_venv_link_is_passed_over(self) -> None:
        """The usual state of a ``.venv`` after the system Python it was built from is
        upgraded: the link does not exist, so the next candidate is first."""
        root, project = self.root(), self.tmp / "project"
        link = root / ".venv" / "bin" / "python3"
        link.parent.mkdir(parents=True)
        link.symlink_to(self.tmp / "python3.removed-by-an-upgrade")
        python = self.candidate(project / ".venv" / "bin" / "python3", HAS)
        code, err = run_hook(hook_in(root), "json", "gh pr view 5",
                             _env(PYTHONPATH=self.shadow(), CLAUDE_PROJECT_DIR=str(project)))
        self.assertEqual(self.starts(python), 1)
        with self.subTest("judged by it"):
            require_bashwalker(self)
            self.assertEqual((code, err), (0, ""))


class ExitCodes(_Fixture):
    """Criterion (6): nothing but 0 or 2."""

    def test_input_that_is_no_tool_call_exits_0(self) -> None:
        copy = hook_in(self.root())
        for where, hook, env in (("as installed", HOOK, _env()),
                                 ("no parser in reach", copy, _env(PYTHONPATH=self.shadow()))):
            for name, data in NOT_A_TOOL_CALL.items():
                with self.subTest(name, where=where):
                    self.assertEqual(feed_hook(hook, data, env), (0, b""))

    def test_a_block_that_cannot_be_written_still_exits_2(self) -> None:
        """stderr open for reading only: writing the reason fails, and the block stands."""
        copy = hook_in(self.root())
        with open(os.devnull, "rb") as unwritable:
            for where, hook, env in (("as installed", HOOK, _env()),
                                     ("no parser in reach", copy,
                                      _env(PYTHONPATH=self.shadow()))):
                for mode in MODES:
                    with self.subTest(where=where, mode=mode):
                        argv = [sys.executable, str(hook)]
                        data = json.dumps({"tool_input": {"command": "gh pr merge 5"}}).encode()
                        if mode == "command":
                            argv, data = argv + ["--command", "gh pr merge 5"], b""
                        ran = subprocess.run(argv, input=data, stdout=subprocess.DEVNULL,
                                             stderr=unwritable, env=env, timeout=2 * HOOK_TIMEOUT)
                        self.assertEqual(ran.returncode, 2)

    def test_the_hook_is_python_3_8_syntax(self) -> None:
        """An older system python3 reaches the search, not a SyntaxError."""
        ast.parse(HOOK.read_text(encoding="utf-8"), filename=str(HOOK), feature_version=(3, 8))


def _cfg(root: Path) -> Config:
    return Config(root=root, bundle_root=root / "results", process_dir=root / "process",
                  templates_dir=root / "templates", default_branch="main",
                  tracker_system="github", tracker_url="", issue_id_example="1",
                  builder=LeafConfig(mode="stub"), reviewer=LeafConfig(mode="stub"))


class Shim(_Fixture):
    """Criterion (7): a ``gh`` call through ``guard.shim_env`` is blocked exactly when the hook
    blocks it. A fake ``gh`` records each call it gets."""

    def setUp(self) -> None:
        super().setUp()
        self.instance = self.root()
        fake = self.tmp / "bin" / "gh"
        fake.parent.mkdir()
        self.ran = self.tmp / "gh-ran.txt"
        fake.write_text(f'#!/bin/sh\necho "$@" >> {shlex.quote(str(self.ran))}\n',
                        encoding="utf-8")
        fake.chmod(0o755)
        path = mock.patch.dict(os.environ,
                               {"PATH": f"{fake.parent}{os.pathsep}{os.environ.get('PATH', '')}"})
        path.start()
        self.addCleanup(path.stop)

    def _shimmed(self) -> dict[str, str]:
        env = guard.shim_env(_cfg(self.instance), {"PDCA_WORKTREE": "x"})
        shim_dir = env.get("PATH", "").split(os.pathsep)[0]
        self.assertIn(shim_dir, guard.shim_dirs(), "fixture check: no shim")
        self.addCleanup(shutil.rmtree, shim_dir, ignore_errors=True)   # only the shim's own
        return env

    def _gh(self, line: str, env: dict[str, str], **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", "-c", line], env={**_env(**extra), **env},
                              capture_output=True, text=True, timeout=2 * HOOK_TIMEOUT)

    def _calls(self) -> str:
        return self.ran.read_text(encoding="utf-8") if self.ran.is_file() else ""

    def test_with_the_parser(self) -> None:
        require_bashwalker(self)
        env = self._shimmed()
        allowed = self._gh("gh pr view 5", env)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn("pr view 5", self._calls())
        blocked = self._gh("gh pr merge 5", env)
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("STOP discipline", blocked.stderr)
        self.assertNotIn("pr merge", self._calls())

    def test_without_the_parser(self) -> None:
        """The shim's Python cannot import bashwalker and the instance root has no ``.venv``."""
        blocked = self._gh("gh pr view 5", self._shimmed(), PYTHONPATH=self.shadow())
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("bashwalker", blocked.stderr)
        self.assertEqual(self._calls(), "", "the blocked call reached gh")

    def test_a_missing_hook_leaves_the_env_unchanged(self) -> None:
        bare = self.tmp / "no-hook"
        bare.mkdir()
        self.assertEqual(guard.shim_env(_cfg(bare), {"A": "1"}), {"A": "1"})


#: How long, in seconds, the first launch to ask the probe is held inside it in the "race" runs
#: of :data:`_DRIVER`, waiting for the other launch to ask too. Both are released together, and
#: the other gets there in milliseconds, so only a probe that lets one launch wait for the
#: other's answer keeps it out for this long.
RACE_WINDOW = 3.0

#: Run in a fresh interpreter: the bashwalker probe answered as ``argv[1]`` says ("real" leaves
#: it alone), a stub leaf spawned twice through the real ``leaves._invoke`` with the env overlay
#: ``argv[2]`` and the drop set ``argv[3]``, and what that did printed as one JSON line. The two
#: spawns run one after the other, or with ``argv[5]`` "race" at once, from two threads, as two
#: lanes (flow.py) or two Check workers start leaves.
_DRIVER = r'''
import importlib.machinery, importlib.util, json, sys, threading
from pathlib import Path

how, given, drop, work = sys.argv[1], json.loads(sys.argv[2]), json.loads(sys.argv[3]), \
    Path(sys.argv[4])
race, window = sys.argv[5] == "race", float(sys.argv[6])
asked = []
second = threading.Event()
find_spec = importlib.util.find_spec


def probe(name, *args, **kwargs):
    if name != "bashwalker":
        return find_spec(name, *args, **kwargs)
    asked.append(name)
    if race:
        # The first launch in waits here for the other to come in too, which only a probe that
        # is not serialized lets it do.
        if len(asked) == 1:
            second.wait(window)
        else:
            second.set()
    if how == "raise":
        raise ValueError("the probe failed")
    return None if how == "miss" else importlib.machinery.ModuleSpec("bashwalker", None)


if how != "real":
    importlib.util.find_spec = probe

from pdca_harness import leaves, progress
from pdca_harness.config import LeafConfig

spawned = []
heartbeat = progress.run_with_heartbeat


def spawn(*args, **kwargs):
    spawned.append(kwargs.get("env", "no env argument"))
    return heartbeat(*args, **kwargs)


progress.run_with_heartbeat = spawn
stub = work / "leaf.sh"
stub.write_text("#!/bin/sh\ncat > /dev/null\n"
                "printf '%s' \"${PDCA_GUARD_PYTHON-<unset>}\" > seen\n", encoding="utf-8")
stub.chmod(0o755)
leaf = LeafConfig(mode="command", family="generic", argv=[str(stub)])
before = json.dumps(given, sort_keys=True)
seen = {}
together = threading.Barrier(2)


def launch(n):
    workdir = work / str(n)
    workdir.mkdir()
    if race:
        together.wait(timeout=60)
    leaves._invoke(leaf, workdir, "PROMPT", env=given, drop_env=tuple(drop))
    seen[n] = (workdir / "seen").read_text(encoding="utf-8")


if race:
    lanes = [threading.Thread(target=launch, args=(n,)) for n in range(2)]
    for t in lanes:
        t.start()
    for t in lanes:
        t.join()
else:
    for n in range(2):
        launch(n)
print(json.dumps({
    "seen": [seen[n] for n in range(2)],
    "inherits": [env is None for env in spawned],
    "asked": len(asked),
    "given unchanged": json.dumps(given, sort_keys=True) == before,
    "imported": sorted(m for m in ("bashwalker", "tree_sitter", "tree_sitter_bash")
                       if m in sys.modules),
    "executable": sys.executable,
}))
'''


class DriverEnv(unittest.TestCase):
    """Criterion (5): a leaf spawned through ``leaves._invoke`` gets ``PDCA_GUARD_PYTHON``
    naming the driver's Python when that Python finds bashwalker. Each case runs in a fresh
    interpreter (as tests/test_sweep_import_light.py checks ``sys.modules``), so the probe's
    per-process cache starts empty there and this suite's imports cannot hide one. The stub
    leaf is a generic-family command, which no PATH rule touches, writing what it sees."""

    def setUp(self) -> None:
        spec = importlib.util.find_spec("pdca_harness")   # found, not imported
        self.assertIsNotNone(spec)
        self.package = Path(next(iter(spec.submodule_search_locations))).resolve()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self._n = itertools.count()

    def _driver(self, how: str, given: dict[str, str] | None = None,
                drop: tuple[str, ...] = (), race: bool = False, **environ: str) -> dict:
        """What a driver whose own environment holds ``environ`` (and no other ``PDCA_*``
        key) spawned, with the probe answered as ``how`` says; with ``race``, from two
        threads at once."""
        work = self.tmp / f"work-{next(self._n)}"
        work.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("PDCA_")}
        env["PYTHONPATH"] = str(self.package.parent)
        env.update(environ)
        ran = subprocess.run([sys.executable, "-c", _DRIVER, how, json.dumps(given),
                              json.dumps(list(drop)), str(work),
                              "race" if race else "serial", str(RACE_WINDOW)],
                             cwd=self.package.parent, env=env, capture_output=True, text=True,
                             timeout=120)
        self.assertEqual(ran.returncode, 0, ran.stderr[-3000:])
        return json.loads(ran.stdout.strip().splitlines()[-1])

    def test_a_leaf_gets_the_drivers_python_and_the_driver_imports_no_parser(self) -> None:
        require_bashwalker(self)
        out = self._driver("real")
        self.assertEqual(out["seen"], [out["executable"]] * 2)
        self.assertEqual(out["imported"], [], "the driver imported the parser")

    def test_a_probe_that_finds_it_adds_the_key_once_asked(self) -> None:
        out = self._driver("hit")
        self.assertEqual(out["seen"], [out["executable"]] * 2)
        self.assertEqual(out["inherits"], [False, False])
        self.assertEqual(out["asked"], 1, "the probe is asked once per process")

    def test_two_launches_at_once_ask_the_probe_once(self) -> None:
        """Iteration-6 finding: lanes and Check workers start leaves on threads, so two
        launches can both be the first. The probe is still asked once, a hit or a miss: the
        second launch waits for the first's answer and gets the same one."""
        for how, expected in (("hit", None), ("miss", "<unset>")):
            with self.subTest(how=how):
                out = self._driver(how, race=True)
                self.assertEqual(out["asked"], 1,
                                 "two launches at once must ask the probe exactly once")
                self.assertEqual(out["seen"], [expected or out["executable"]] * 2)

    def test_a_probe_that_misses_or_raises_adds_nothing(self) -> None:
        """Iteration-5 finding: None stays None, and the miss is cached too."""
        for how in ("miss", "raise"):
            with self.subTest(how=how):
                out = self._driver(how)
                self.assertEqual(out["seen"], ["<unset>"] * 2)
                self.assertEqual(out["inherits"], [True, True], "None did not stay None")
                self.assertEqual(out["asked"], 1, "the probe is asked once per process")

    def test_a_value_the_leaf_would_get_is_kept(self) -> None:
        out = self._driver("hit", {"PDCA_GUARD_PYTHON": "/opt/given/python3"})
        self.assertEqual(out["seen"], ["/opt/given/python3"] * 2)
        out = self._driver("hit", PDCA_GUARD_PYTHON="/opt/inherited/python3")
        self.assertEqual(out["seen"], ["/opt/inherited/python3"] * 2)
        self.assertEqual(out["inherits"], [True, True])

    def test_an_empty_value_is_not_kept(self) -> None:
        """Empty means not set, to the hook too."""
        out = self._driver("hit", PDCA_GUARD_PYTHON="")
        self.assertEqual(out["seen"], [out["executable"]] * 2)

    def test_a_drop_env_that_names_the_key_wins(self) -> None:
        out = self._driver("hit", None, ("PDCA_GUARD_PYTHON",),
                           PDCA_GUARD_PYTHON="/opt/inherited/python3")
        self.assertEqual(out["seen"], ["<unset>"] * 2)
        out = self._driver("hit", {"FOO": "1"}, ("PDCA_GUARD_PYTHON",))
        self.assertEqual(out["seen"], ["<unset>"] * 2)

    def test_the_env_given_is_not_mutated(self) -> None:
        out = self._driver("hit", {"FOO": "1"})
        self.assertEqual(out["seen"], [out["executable"]] * 2)
        self.assertTrue(out["given unchanged"], "the env mapping passed in was changed")


class Pin(unittest.TestCase):
    """Criterion (1), supplementary: the exact pin, in the template or in a rendered instance."""

    def test_the_only_dependency_is_bashwalker_pinned_exactly(self) -> None:
        path = TEMPLATE / "pyproject.toml.jinja"
        if not path.is_file():
            path = TEMPLATE / "pyproject.toml"   # a rendered instance
        found = re.findall(r"^dependencies = (.*)$", path.read_text(encoding="utf-8"), re.M)
        self.assertEqual(found, [f'["{PIN}"]'])


def _frontmatter(path: Path) -> dict[str, str]:
    """The ``key: value`` lines between an ADR's two ``---`` lines."""
    lines = path.read_text(encoding="utf-8").split("\n")
    pairs = (line.split(":", 1) for line in lines[1:lines.index("---", 1)]
             if re.match(r"^[\w-]+:", line))
    return {key.strip(): value.strip() for key, value in pairs}


class Adr0024(unittest.TestCase):
    """Criterion (1), supplementary: ADR-0024 supersedes ADR-0008, on both sides and in the
    index. A rendered instance has no docs/design/, so these skip there."""

    ADR = TEMPLATE.parent / "docs" / "design" / "adr"

    def setUp(self) -> None:
        if not ((TEMPLATE.parent / "copier.yml").is_file() and self.ADR.is_dir()):
            self.skipTest("not the template checkout: a rendered instance has no docs/design/adr")

    def test_0024_supersedes_0008_on_both_sides(self) -> None:
        new = sorted(self.ADR.glob("0024-*.md"))
        self.assertEqual(len(new), 1, new)
        self.assertEqual(_frontmatter(new[0]).get("supersedes"), "0008")
        self.assertEqual(_frontmatter(new[0]).get("status"), "Accepted")
        old = _frontmatter(self.ADR / "0008-stdlib-only-python.md")
        self.assertEqual((old.get("status"), old.get("superseded-by")), ("Superseded", "0024"))

    def test_the_index_lists_0024_and_shows_0008_superseded(self) -> None:
        rows = {m[1]: m[0] for m in re.finditer(r"^\| \[(\d{4})\]\(.*\|$",
                                                 (self.ADR / "README.md").read_text(
                                                     encoding="utf-8"), re.M)}
        self.assertIn("0024", rows)
        self.assertTrue(rows["0024"].endswith("| Accepted |"), rows["0024"])
        self.assertTrue(rows["0008"].endswith("| Superseded by 0024 |"), rows["0008"])


if __name__ == "__main__":
    unittest.main()
