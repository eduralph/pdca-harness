"""A relative ``[gates] runner`` names one script in every gate path, and one that cannot be
started is a configuration error, never a finding about the code under test (#1293).

``runner = "./engine/xtask.sh"`` is the documented form, but it used to be looked up in whatever
directory the row ran in: found at Check, "not found" in the between-waves re-gate and in every
delegated ``[gates] host_ci`` row, whose directory is the tree under test. These cases pin, with
real shell scripts and real gate runs, and with the driver process outside the instance root:

- (a) the instance root's script runs in all five paths; (b) each row's working directory and
  ``$PDCA_WORKTREE`` stay the tree they were;
- (c) a runner that is absent, not a file or not executable is a failing row that names it as
  configured and where it was looked up, with nothing run;
- (d) the wave stop and the pre-wave carry call it a configuration error, through
  ``flow._drive_and_act`` and the real ``gates.run_integration``;
- (e) the row's ``oracle`` is the command as configured, the log's ``# cmd:`` the one run;
- (f) runners on PATH, absolute ones and rows with their own ``cmd`` are unchanged, with the
  first word ending where the shell ends it;
- (g) publish refuses with the configuration error, for ``host_ci`` rows and for T4 rows.

The git fixtures are those of tests/test_host_ci.py and tests/test_regate_evidence.py, loaded by
path. Nothing here names a symbol the fix adds, so with the production change reverted every
case loads and runs. Run:

    cd template && PYTHONPATH=src python3 -m unittest tests.test_gates_relative_runner
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType
from unittest import mock

from pdca_harness import gates, publish
from pdca_harness.config import _normalize_host_ci


def _by_path(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        f"{name}_fixture", Path(__file__).with_name(f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hc = _by_path("test_host_ci")
ev = _by_path("test_regate_evidence")

#: The three ways to write a relative runner, each naming a script outside every tree under test.
RELATIVE = ("./engine/x.sh", "engine/x.sh", "../side/x.sh")
CONFIG_ERROR = "configuration error"


def _script(path: Path, log: Path, *, name: str = "instance", code: int = 0,
            needs: str = "") -> Path:
    """An executable script that appends to ``log`` who it is, its arguments, where it runs, the
    tree it is told to test and that tree's files. It fails, as a real gate would, where the
    shell test ``needs`` does not hold; otherwise it exits ``code``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"""#!/bin/sh
{{
  echo 'script {name}'
  printf 'name %s\\n' "$0"
  printf 'arg %s\\n' "$@"
  echo "cwd $PWD"
  echo "tree $PDCA_WORKTREE"
  for f in *; do echo "file $f"; done
}} >> {shlex.quote(str(log))}
echo 'said by {name}'
{needs or ":"} || exit 9
exit {code}
""", encoding="utf-8")
    path.chmod(0o755)
    return path


def _delegated(iid: str = "ci", **extra) -> dict:
    return {"id": iid, "tier": "T3", "label": "host suite", "scope": "repo", "gating": True,
            "subcmd": "ci", **extra}


class _Away(unittest.TestCase):
    """The driver process runs in a directory that is neither the instance root nor a tree."""

    def setUp(self) -> None:
        away = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, away, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())      # runs before the removal above
        os.chdir(away)
        env = mock.patch.dict(os.environ)       # the suite itself may run as a gate row
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PDCA_WORKTREE", None)


class _Rows(_Away):
    """An instance root ``<tmp>/inst`` and a re-gate tree ``<tmp>/trees/integ``, both plain. They
    have different parents, so that ``../side/x.sh`` is one file from the root and none from the
    tree: beside each other, a lookup in the row's directory would find it too."""

    ROOT = "inst"

    def setUp(self) -> None:
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / self.ROOT
        self.root.mkdir()
        self.cfg = hc._cfg(self.root)
        self.cfg.gates_checks = [_delegated()]
        self.ran = self.tmp / "ran.log"
        self.integ = self.tmp / "trees/integ"
        self.integ.mkdir(parents=True)
        (self.integ / "only-in-integ.txt").write_text("x\n", encoding="utf-8")

    def _call(self, fn, *args, **kw):
        self.err = io.StringIO()
        with redirect_stderr(self.err):
            return fn(*args, **kw)

    def _row(self, result: dict, iid: str = "ci") -> dict:
        return next(r for r in result["rows"] if r["rule_id"] == iid)

    def _regate(self, runner: object = None) -> dict:
        if runner is not None:
            self.cfg.gates_runner = runner
        return self._call(gates.run_integration, self.cfg, self.integ)

    def _working_tree(self, runner: object = None) -> dict:
        if runner is not None:
            self.cfg.gates_runner = runner
        return self._call(gates.run_working_tree, self.cfg)

    def _both(self, runner: object):
        """The row of the runner in both paths a plain directory can drive."""
        for run in (self._working_tree, self._regate):
            yield self._row(run(runner))

    def _said(self) -> list[str]:
        """What the script logged since the last call."""
        text = self.ran.read_text(encoding="utf-8") if self.ran.exists() else ""
        self.ran.unlink(missing_ok=True)
        return text.splitlines()


# -- (a), (b), (e), (f) and the cases of the rule, on plain directories -----------------------

class OneScript(_Rows):

    def _at(self, runner: str) -> Path:
        return _script(self.root / runner, self.ran)

    def test_a_working_tree(self) -> None:
        for runner in RELATIVE:
            self._at(runner)
            with self.subTest(runner=runner):
                self.assertEqual(self._row(self._working_tree(runner))["result"], "pass")
                said = self._said()
                self.assertEqual(said.count("script instance"), 1)
                self.assertIn(f"cwd {self.root}", said)
                self.assertIn("tree ", said)            # no worktree is exported here

    def test_a_b_the_regate_runs_it_on_the_integration_tree(self) -> None:
        for runner in RELATIVE:
            self._at(runner)
            with self.subTest(runner=runner):
                self.assertFalse((self.integ / runner).exists())    # nor would the tree do
                result = self._regate(runner)
                self.assertEqual((self._row(result)["result"], result["overall"]),
                                 ("pass", "pass"), self._row(result)["path_line"])
                said = self._said()
                self.assertEqual(said.count("script instance"), 1)
                self.assertIn(f"cwd {self.integ}", said)
                self.assertIn(f"tree {self.integ}", said)
                self.assertIn("file only-in-integ.txt", said)

    def test_the_trees_own_copy_is_not_the_one_run(self) -> None:
        self._at("./engine/x.sh")
        _script(self.integ / "engine/x.sh", self.ran, name="tree")
        self.assertEqual(self._row(self._regate("./engine/x.sh"))["result"], "pass")
        said = self._said()
        self.assertIn("script instance", said)
        self.assertNotIn("script tree", said)
        self.assertIn(f"cwd {self.integ}", said)

    def test_the_further_words_reach_it_unchanged(self) -> None:
        self._at("./engine/x.sh")
        for row in self._both("""./engine/x.sh  --a 'b  c' "$PDCA_WORKTREE/." """):
            self.assertEqual(row["result"], "pass", row["path_line"])
            said = self._said()
            tree = next(x for x in said if x.startswith("tree ")).removeprefix("tree ")
            self.assertEqual([x.removeprefix("arg ") for x in said if x.startswith("arg ")],
                             ["--a", "b  c", f"{tree}/.", "ci"])

    def test_a_quoted_first_word_is_one_word(self) -> None:
        self._at("my engine/x.sh")
        for runner in ("'./my engine/x.sh' --a", "my\\ engine/x.sh --a"):
            for row in self._both(runner):
                self.assertEqual(row["result"], "pass", row["path_line"])
                said = self._said()
                self.assertEqual([x for x in said if x.startswith("arg ")], ["arg --a", "arg ci"])

    def test_a_script_that_ran_and_failed_is_an_ordinary_red(self) -> None:
        for code in (1, 127):
            _script(self.root / "engine/x.sh", self.ran, code=code)
            for row in self._both("./engine/x.sh"):
                self.assertEqual(row["result"], "fail")
                self.assertEqual(row["path_line"], "said by instance")
                self.assertIn("script instance", self._said())
        # A missing interpreter: the shell's 127, which the driver does not second-guess.
        (self.root / "engine/x.sh").write_text("#!/no/such/interpreter\n", encoding="utf-8")
        for row in self._both("./engine/x.sh"):
            self.assertEqual(row["result"], "fail")
            self.assertNotIn("[gates]", row["path_line"])

    def test_a_script_as_a_later_word_is_not_resolved(self) -> None:
        self._at("./engine/x.sh")
        self.assertEqual(self._row(self._regate("sh ./engine/x.sh"))["result"], "fail")
        self.assertEqual(self._said(), [])
        log = Path(self._row(self._regate())["log"]).read_text(encoding="utf-8")
        self.assertIn("# cmd: sh ./engine/x.sh ci\n", log)
        self.assertEqual(self._row(self._working_tree())["result"], "pass")

    # -- (e) ----------------------------------------------------------------------------------

    def test_e_the_oracle_is_as_configured_and_the_log_has_the_command_run(self) -> None:
        _script(self.root / "engine/x.sh", self.ran, code=1)
        row = self._row(self._regate("./engine/x.sh --a"))
        self.assertEqual(row["oracle"], "./engine/x.sh --a ci")
        log = Path(row["log"]).read_text(encoding="utf-8")
        cmd = next(x for x in log.splitlines() if x.startswith("# cmd: "))
        words = shlex.split(cmd.removeprefix("# cmd: "))
        self.assertTrue(os.path.isabs(words[0]))
        self.assertTrue(os.path.samefile(words[0], self.root / "engine/x.sh"))
        self.assertEqual(words[1:], ["--a", "ci"])
        self.assertIn(f"# cwd: {self.integ}\n", log)

    def test_e_an_error_row_records_the_command_as_configured(self) -> None:
        for runner, oracle in (("./engine/gone.sh -q", "./engine/gone.sh -q ci"),
                               ("no-such-tool-zzz xtask", "no-such-tool-zzz xtask ci"),
                               ("", "ci"), ("  ", "ci"), (["./engine/x.sh"], "ci")):
            for row in self._both(runner):
                self.assertEqual((row["result"], row["oracle"]), ("fail", oracle))

    # -- (f) ----------------------------------------------------------------------------------

    def test_f_other_runners_run_as_before(self) -> None:
        there = _script(self.tmp / "bin/tool.sh", self.ran)
        for runner in (str(there), f"{there} --a", "sh -c 'exit 0' #", "echo"):
            for row in self._both(runner):
                self.assertEqual((row["result"], row["oracle"]), ("pass", f"{runner} ci"))
                self.assertEqual(self._said().count("script instance"), int("tool" in runner))

    def test_f_the_first_word_ends_where_the_shell_ends_it(self) -> None:
        """An operator ends a word without a blank before it, and quoting is ``/bin/sh``'s: each
        spelling of an absolute runner does what the shell itself does with that text, and the
        same script by its relative path does too."""
        for name in ("engine/x.sh", "engine/a$b.sh"):
            _script(self.root / name, self.ran)
        for runner in ("{}>out.txt", "{} --a>out.txt", "{}>>out.txt --a", "{}</dev/null",
                       "{}|cat #", "{}&&echo", "{}||echo", "{};echo", "{} --a;echo", "\t{}\t--a",
                       "\\\n{}", "\\\n {} --a",
                       "'{}'>out.txt", '"{}"|cat #', "{}\\\n --a", "{}\\\n>out.txt"):
            self._as_the_shell(runner, "engine/x.sh")
        for runner in ("'{}' --a", '"{}">out.txt', "{}>out.txt"):
            word = "engine/a$b.sh" if runner[0] == "'" else "engine/a\\$b.sh"
            self._as_the_shell(runner, word)
        for row in self._both("echo>out.txt"):      # a bare name ends there too
            self.assertEqual(row["result"], "pass", row["path_line"])

    def test_f_an_absolute_path_is_started_as_it_is_spelled(self) -> None:
        """The script sees the spelling in ``$0``, and may go by it."""
        _script(self.root / "engine/x.sh", self.ran)
        (self.root / "engine/link.sh").symlink_to("x.sh")
        for path in ("engine/x.sh", "./engine/x.sh", "engine/./x.sh", "engine//x.sh",
                     "engine/../engine/x.sh", "engine/link.sh"):
            for runner in ("{}", "'{}' --a", "/.{}", "//{}"):
                text = runner.format(f"{self.root}/{path}")
                want = self._by_the_shell(text, "script ", "name ", "arg ")
                for row in self._both(text):
                    with self.subTest(runner=text):
                        self.assertEqual(row["result"], "pass", row["path_line"])
                        self.assertEqual([x for x in self._said() if x.startswith(
                            ("script ", "name ", "arg "))], want)

    def _by_the_shell(self, runner: str, *keys: str) -> list[str]:
        """What the script logs under ``keys`` when ``/bin/sh`` itself is given the text."""
        subprocess.run(["/bin/sh", "-c", f"{runner} ci"], cwd=self.tmp, check=True,
                       capture_output=True)
        said = [x for x in self._said() if x.startswith(keys)]
        self.assertIn("script instance", said)
        return said

    def _as_the_shell(self, runner: str, word: str) -> None:
        absolute = runner.format(f"{self.root}/{word}")
        want = self._by_the_shell(absolute, "script ", "arg ")
        for text in (absolute, runner.format(f"./{word}")):
            for row in self._both(text):
                with self.subTest(runner=text):
                    self.assertEqual((row["result"], row["oracle"]), ("pass", f"{text} ci"),
                                     row["path_line"])
                    self.assertEqual([x for x in self._said()
                                      if x.startswith(("script ", "arg "))], want)
        if "out.txt" in runner:         # the redirect is the shell's, in the row's directory
            for tree in (self.root, self.integ):
                self.assertIn("said by instance", (tree / "out.txt").read_text())
                (tree / "out.txt").unlink()

    def test_f_a_row_with_its_own_cmd_keeps_its_directory(self) -> None:
        self.cfg.gates_checks = [_delegated(subcmd="", cmd="test -e only-in-integ.txt")]
        row = self._row(self._regate("./engine/gone.sh"))
        self.assertEqual((row["result"], row["oracle"]), ("pass", "test -e only-in-integ.txt"))


class HostileRoot(_Rows):
    """An instance root whose own name the shell would take apart."""

    ROOT = "in st;$(echo x) 'q' & \"d\""

    def test_it_stays_one_word_to_the_shell(self) -> None:
        for runner in RELATIVE:
            _script(self.root / runner, self.ran)
            for row in self._both(runner):
                self.assertEqual(row["result"], "pass", row["path_line"])
                self.assertEqual([x for x in self._said() if x.startswith("arg ")], ["arg ci"])


# -- (c): a runner that cannot be started -----------------------------------------------------

class ConfigurationError(_Rows):

    def _assert_error(self, row: dict, *names: str) -> None:
        self.assertEqual(row["result"], "fail")
        self.assertIn("[gates]", row["path_line"])
        for name in names:
            self.assertIn(name, row["path_line"])
        self.assertNotIn("\n", row["path_line"])
        self.assertEqual(self._said(), [])              # nothing was run in its place

    def test_c_absent_not_a_file_or_not_executable(self) -> None:
        (self.root / "engine/dir.sh").mkdir(parents=True)
        _script(self.root / "engine/noexec.sh", self.ran).chmod(0o644)
        for name, why in (("gone.sh", "not found"), ("dir.sh", "not a file"),
                          ("noexec.sh", "not executable")):
            at = self.root / "engine" / name
            for runner in (f"./engine/{name}", f"engine/{name} -v", str(at)):
                for row in self._both(runner):
                    self._assert_error(row, runner, str(at), why)

    def test_c_a_path_that_asks_for_a_directory_is_not_the_file(self) -> None:
        """``x.sh/`` and ``x.sh/.`` name no file, to the shell either: dropping the suffix would
        run a script nobody configured."""
        script = _script(self.root / "engine/x.sh", self.ran)
        for end in ("/", "/.", "//", "/./"):
            for runner in (f"./engine/x.sh{end}", f"engine/x.sh{end} -v", f"{script}{end}",
                           f"'./engine/x.sh{end}'"):
                for row in self._both(runner):
                    with self.subTest(runner=runner):
                        self._assert_error(row, runner, f"{script}/")
        for row in self._both("./engine/"):
            self._assert_error(row, "not a file", f"{self.root}/engine/")

    def test_c_the_path_is_whole_for_a_long_instance_root(self) -> None:
        self.root = self.root / ("deep" * 30) / ("er" * 40)
        self.root.mkdir(parents=True)
        self.cfg.root = self.root
        for row in self._both("./engine/gone.sh"):
            self._assert_error(row, str(self.root / "engine/gone.sh"))

    def test_c_the_trees_copy_does_not_stand_in(self) -> None:
        _script(self.integ / "engine/x.sh", self.ran, name="tree")
        self._assert_error(self._row(self._regate("./engine/x.sh")),
                           str(self.root / "engine/x.sh"))

    def test_tilde_and_variables_are_not_expanded_and_it_says_so(self) -> None:
        for runner in ("~/bin/x.sh", "$HOME/bin/x.sh"):
            for row in self._both(runner):
                self._assert_error(row, runner, str(self.root), "not expanded")
        # An absolute one is no different, though the shell would have found this one.
        _script(self.tmp / "bin/x.sh", self.ran)
        os.environ["BIN"] = "bin"
        for runner in (f"{self.tmp}/$BIN/x.sh", f"{self.tmp}/b*/x.sh"):
            for row in self._both(runner):
                self._assert_error(row, runner, "not expanded")

    def test_a_runner_that_cannot_be_read_is_a_row_not_an_exception(self) -> None:
        for runner in ("./engine/x.sh 'open", ["./engine/x.sh"], 7):
            for row in self._both(runner):
                self._assert_error(row, str(runner))

    def test_a_blank_runner_is_unset(self) -> None:
        for runner in ("", "   ", "\n"):
            for row in self._both(runner):
                self._assert_error(row, "runner is unset")

    def test_a_bare_name_keeps_its_message(self) -> None:
        _script(self.root / "x.sh", self.ran)       # in the root, but not on PATH
        for row in self._both("x.sh -v"):
            self._assert_error(row, "'x.sh' not found on PATH")

    def test_c_a_comment_or_an_assignment_is_not_the_file_of_that_path(self) -> None:
        """The shell starts neither, so running a file that has that very path would run what
        nobody configured. Quoted, or after ``./``, the same characters are a path."""
        for word, what in (("#/x.sh", "comment"), ("#a/x.sh", "comment"),
                           ("A=/x.sh", "assignment"), ("_a1=b/x.sh", "assignment")):
            _script(self.root / word, self.ran)
            subprocess.run(["/bin/sh", "-c", f"{word} ci"], cwd=self.root, capture_output=True)
            self.assertEqual(self._said(), [])          # what /bin/sh itself makes of it
            for runner in (word, f" \t{word} -v", f"\\\n{word}", f"\\\n {word}",
                           f"{word}\n./{word}"):
                for row in self._both(runner):
                    with self.subTest(runner=runner):
                        self._assert_error(row, word, what)
            for runner in (f"'{word}'", f"\\{word}", f"''{word}", f"./{word}",
                           f"{self.root}/{word}"):
                for row in self._both(runner):
                    with self.subTest(runner=runner):
                        self.assertEqual(row["result"], "pass", row["path_line"])
                        self.assertIn("script instance", self._said())

    def test_the_shells_dot_command_is_no_runner(self) -> None:
        """It names no executable, so nothing is run; the upgrade note tells the way out."""
        _script(self.root / "engine/env.sh", self.ran)
        for row in self._both(". ./engine/env.sh && echo"):
            self._assert_error(row, "'.' not found on PATH")

    def test_an_advisory_one_stops_nothing(self) -> None:
        self.cfg.gates_checks = [_delegated(gating=False)]
        self.assertEqual(self._regate("./engine/gone.sh")["overall"], "pass")
        self.assertIn(str(self.root / "engine/gone.sh"), self.err.getvalue())


# -- (a), (b), (g): Check and publish on a real target checkout -------------------------------

class CheckAndPublish(_Away):
    """tests/test_host_ci.py's real-git target, and an instance root that alone holds the
    runner, with a parent of its own as in :class:`_Rows`. The patch is what puts the marker into
    the tree's file.txt."""

    def setUp(self) -> None:
        super().setUp()
        self.fx = hc.HostCiPatchedTree()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.cfg, self.d = self.fx.cfg, self.fx.d
        self.root = self.fx.tmp.resolve() / "home/inst"
        self.root.mkdir(parents=True)
        self.cfg.root = self.root
        self.ran = self.fx.tmp / "ran.log"
        # True only where the patch is applied: a gate of the base alone fails these. A
        # ``host_ci`` row also runs there; Check's own rows are only told of the tree.
        self.seen = f"grep -q {self.fx.MARKER} file.txt"
        self.told = f'grep -q {self.fx.MARKER} "$PDCA_WORKTREE/file.txt"'

    def _host_ci(self, runner: object, *entries: object) -> None:
        self.cfg.gates_runner = runner
        self.cfg.host_ci_checks = _normalize_host_ci(
            list(entries) or [{"id": "h", "subcmd": "ci"}])

    def _check(self, iid: str = "h") -> dict:
        with redirect_stderr(io.StringIO()):
            result = gates.run_gates(self.d, self.cfg)
        return next(r for r in result["rows"] if r["rule_id"] == iid)

    def _publish(self) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            rc = publish.publish(self.cfg, "RG", open_pr=False, by="T", today="2026-07-31")
        return rc, out.getvalue()

    def _said(self) -> list[str]:
        said = self.ran.read_text(encoding="utf-8").splitlines() if self.ran.exists() else []
        self.ran.unlink(missing_ok=True)
        return said

    def _on_the_tree(self, said: list[str]) -> None:
        """One run of the instance's script, in the tree it is told to test, not the root."""
        self.assertEqual(said.count("script instance"), 1, said)
        cwd, tree = (next(x for x in said if x.startswith(k)).removeprefix(k)
                     for k in ("cwd ", "tree "))
        self.assertEqual(os.path.realpath(cwd), os.path.realpath(tree))
        self.assertNotEqual(os.path.realpath(cwd), str(self.root))
        self.assertNotEqual(os.path.dirname(os.path.realpath(cwd)), str(self.root.parent))
        self.assertIn("file file.txt", said)

    def test_a_run_gates(self) -> None:
        for runner in RELATIVE:
            _script(self.root / runner, self.ran, needs=self.told)
            self.cfg.gates_runner = runner
            self.cfg.gates_checks = [_delegated()]
            with self.subTest(runner=runner):
                self.assertEqual(self._check("ci")["result"], "pass")
                said = self._said()
                self.assertEqual(said.count("script instance"), 1)
                self.assertIn(f"cwd {self.root}", said)         # as today: Check's own rows
                tree = next(x for x in said if x.startswith("tree ")).removeprefix("tree ")
                self.assertIn(self.fx.MARKER, (Path(tree) / "file.txt").read_text())
                log = (self.d / "gate-logs/ci.log").read_text(encoding="utf-8")
                self.assertIn(str(self.root), next(
                    x for x in log.splitlines() if x.startswith("# cmd: ")))

    def test_a_host_ci_at_check(self) -> None:
        for runner in RELATIVE:
            _script(self.root / runner, self.ran, needs=f"{self.seen} && {self.told}")
            self._host_ci(runner)
            with self.subTest(runner=runner):
                row = self._check()
                self.assertEqual((row["result"], row["oracle"]), ("pass", f"{runner} ci"))
                self._on_the_tree(self._said())

    def test_a_host_ci_at_publish(self) -> None:
        for runner in RELATIVE:
            _script(self.root / runner, self.ran, needs=f"{self.seen} && {self.told}")
            self._host_ci(runner)
            with self.subTest(runner=runner):
                rc, out = self._publish()
                self.assertEqual(rc, 0, out)
                self._on_the_tree(self._said())

    def test_a_script_of_the_target_is_run_by_cmd_not_by_runner(self) -> None:
        """``runner = "./gradlew"``: the target's own script is reached with ``cmd``."""
        patch = self.d / "patch.diff"
        patch.write_text(patch.read_text(encoding="utf-8") + (
            "diff --git a/gradlew b/gradlew\nnew file mode 100755\n--- /dev/null\n"
            "+++ b/gradlew\n@@ -0,0 +1,2 @@\n+#!/bin/sh\n+echo \"target's $1\"\n"),
            encoding="utf-8")
        self._host_ci("./gradlew", {"id": "h", "subcmd": "check"},
                      {"id": "own", "cmd": f"./gradlew check && {self.seen}"})
        by_runner, by_cmd = self._check("h"), self._check("own")
        self.assertEqual(by_runner["result"], "fail")
        self.assertIn(str(self.root / "gradlew"), by_runner["path_line"])
        self.assertEqual((by_cmd["result"], by_cmd["path_line"]), ("pass", "target's check"))

    def test_with_no_patched_tree_the_runner_is_not_looked_at(self) -> None:
        self.cfg.worktree = False
        self._host_ci("./engine/gone.sh")
        self.assertEqual(self._check()["result"], "unverifiable")

    # -- (g) ----------------------------------------------------------------------------------

    def _refused(self) -> tuple[str, str]:
        """Publish refuses, pushing nothing; ``(its line, the reason on record)``."""
        rc, out = self._publish()
        self.assertEqual(rc, 1, out)
        self.assertNotIn("fix/RG-my-fix", self.fx._pushed_heads())
        self.assertFalse((self.d / "publish.json").exists())
        record = json.loads((self.d / "host-ci.json").read_text(encoding="utf-8"))
        line = next(x for x in out.splitlines() if x.startswith("publish: host CI gate"))
        return line, record["reason"]

    def test_g_a_configuration_error_is_not_the_trees_fault(self) -> None:
        for runner, named in (("./engine/gone.sh", str(self.root / "engine/gone.sh")),
                              ("no-such-tool-zzz go", "no-such-tool-zzz go"), ("", "unset")):
            self._host_ci(runner, "true", {"id": "h", "subcmd": "ci"})
            with self.subTest(runner=runner):
                for said in self._refused():
                    self.assertIn(f"{CONFIG_ERROR} of `[gates] runner`", said)
                    self.assertIn(named, said)
                    self.assertIn("fix the runner", said)
                    self.assertNotIn("fix the tree", said)

    def test_g_beside_a_real_failure_the_tree_may_be_at_fault(self) -> None:
        self._host_ci("./engine/gone.sh", "exit 1", {"id": "h", "subcmd": "ci"})
        for said in self._refused():
            self.assertIn("2 host CI command(s) did not pass", said)
            self.assertIn("fix the tree", said)


class T4AtPublish(_Rows):

    def setUp(self) -> None:
        super().setUp()
        self.d = hc._bundle(self.cfg, "T")
        (self.d / publish.COMMIT_MSG).write_text("fix: x\n", encoding="utf-8")
        (self.d / publish.PR_BODY).write_text("body\n", encoding="utf-8")
        self.cfg.gates_checks = [_delegated("T4", tier="T4", scope="bundle")]

    def test_the_same_script_runs(self) -> None:
        for runner in RELATIVE:
            _script(self.root / runner, self.ran)
            self.cfg.gates_runner = runner
            with self.subTest(runner=runner):
                self.assertTrue(self._call(publish._t4_passes, self.cfg, self.d))
                self.assertIn(f"cwd {self.root}", self._said())

    def test_a_configuration_error_does_not_blame_the_texts(self) -> None:
        self.cfg.gates_runner = "./engine/gone.sh"
        self.assertIsNone(self._call(publish._through_t4, self.cfg, self.d))
        said = self.err.getvalue()
        self.assertIn(str(self.root / "engine/gone.sh"), said)
        self.assertIn(f"{CONFIG_ERROR} of `[gates] runner`", said)
        self.assertNotIn("fix them and retry", said)

    def test_a_failing_gate_still_does(self) -> None:
        _script(self.root / "engine/x.sh", self.ran, code=1)
        self.cfg.gates_runner = "./engine/x.sh"
        self.assertIsNone(self._call(publish._through_t4, self.cfg, self.d))
        self.assertIn("fix them and retry", self.err.getvalue())
        self.assertNotIn(CONFIG_ERROR, self.err.getvalue())


# -- (d): the flow ----------------------------------------------------------------------------

class FlowSaysSo(_Away):
    """tests/test_regate_evidence.py's flow: real git, the real re-gate."""

    def setUp(self) -> None:
        super().setUp()
        self.fx = ev.FlowRegateEvidence()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.cfg = self.fx.cfg
        self.root = Path(self.cfg.root)

    def _two_fixes(self, *checks: dict, n: int = 0) -> str:
        """A and B on the line, then W on both: the wave stop's one line. A red line of two
        fixes is what today's wording calls a combination."""
        a, b, w = (f"{x}{n}" for x in "ABW")
        err = self.fx._run([self.fx._planned(a), self.fx._planned(b),
                            self.fx._planned(w, f"{a}, {b}")], [a, b, w], *checks)
        self.assertNotIn(f"issue_{w}", self.fx.built)
        return self.fx._line_with(err, "integration re-gate", "STOPPING")

    def _is_config_error(self, said: str, *names: str) -> None:
        self.assertIn(f"{CONFIG_ERROR} of `[gates] runner`", said)
        for name in names:
            self.assertIn(name, said)
        for phrase in ("combination", "green alone", "itself may be red", "PR open",
                       "on origin unless"):
            self.assertNotIn(phrase, said)
        self.assertIn("fix the runner", said)
        self.assertIn("re-issue", said)

    def test_d_the_wave_stop_names_the_configuration(self) -> None:
        at = str(self.root / "engine/gone.sh")
        for n, (runner, names) in enumerate((
                ("./engine/gone.sh -q", ("./engine/gone.sh -q", at)),
                ("no-such-tool-zzz go", ("no-such-tool-zzz go", "not found on PATH")),
                ("", ("unset",)), (" ", ("unset",)),
                ("./engine/x.sh 'open", ("./engine/x.sh 'open",)),
                (["./engine/x.sh"], ("['./engine/x.sh']",)))):
            self.cfg.gates_runner = runner
            with self.subTest(runner=runner):
                self._is_config_error(self._two_fixes(_delegated(), n=n), *names)

    def test_d_a_failing_row_beside_it_keeps_the_failure_wording(self) -> None:
        self.cfg.gates_runner = "./engine/gone.sh"
        said = self._two_fixes(_delegated(), ev._gate("real", "echo why; exit 1"))
        self.assertIn("a combination is red though each fix was green alone", said)
        self.assertIn("gate real failed: why", said)
        self.assertIn(str(self.root / "engine/gone.sh"), said)
        self.assertNotIn(CONFIG_ERROR, said)

    def test_d_a_row_with_no_verdict_or_an_advisory_red_beside_it_does_not(self) -> None:
        self.cfg.gates_runner = "./engine/gone.sh"
        said = self._two_fixes(_delegated(), ev._gate("none", "echo no tool; exit 77"),
                               ev._gate("advice", "exit 1", gating=False))
        self._is_config_error(said, "gate none reached no verdict: no tool")

    def test_d_an_advisory_one_alone_stops_nothing(self) -> None:
        self.cfg.gates_runner = "./engine/gone.sh"
        self.fx._run([self.fx._planned("U"), self.fx._planned("W", "U")], ["U", "W"],
                     _delegated(gating=False))
        self.assertEqual(self.fx.built, ["issue_U", "issue_W"])

    def test_d_the_carry_says_it_and_the_reissue_goes_on(self) -> None:
        """The second run's fold takes the moved base in, which used to add that the base
        itself may be red, and to advise deleting the line."""
        for n, moved in enumerate((False, True)):
            p, dep = f"P{n}", f"D{n}"
            with self.subTest(base_moved=moved):
                self.cfg.gates_runner = "./engine/x.sh"
                self.fx._finished(p)
                drive = [self.fx._planned(dep, p)]
                if moved:       # an earlier run's line, then a base ahead of it
                    self.cfg.gates_runner = "./engine/gone.sh"
                    self.fx._run(drive, [p, dep], _delegated())
                    self.fx.fx._push_from_human({"moved.txt": "x\n"}, to="main")
                (self.root / "engine/x.sh").unlink(missing_ok=True)
                self.cfg.gates_runner = "./engine/x.sh"
                err = self.fx._run(drive, [p, dep], _delegated())
                said = self.fx._line_with(err, f"issue_{p}", "is not carried onto")
                self._is_config_error(said, "./engine/x.sh", str(self.root / "engine/x.sh"))
                self.assertIn(f"holding issue_{dep}", said)
                self.assertNotIn("is red", said)
                self.assertNotIn(f"issue_{dep}", self.fx.built)
                if moved:       # the fold did take the base in: the case that had the hint
                    self.assertIn("moved.txt", ev.sb._git(
                        self.fx.fx.origin, "ls-tree", "--name-only", self.fx.line))
                # The advice works: with the script there, the same command goes on.
                _script(self.root / "engine/x.sh", self.root / "ran.log")
                err = self.fx._run(drive, [p, dep], _delegated())
                self.assertIn(f"flow: carried issue_{p}", err)
                self.assertIn(f"issue_{dep}", self.fx.built)


if __name__ == "__main__":
    unittest.main()
