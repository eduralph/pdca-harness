"""What a gemini Do builder's argv grants with `--include-directories` (#1099).

Before: once #1098 read a gemini builder's `-s`, a builder launched with `-s` and a clean
environment read as confined, whatever else its argv granted it with `--include-directories`:
the instance root, another bundle, the Do output base, `/`. Now every directory an operator's
argv grants is read as gemini-cli v0.73.0 reads it. One that is neither this Do's bundle nor
its output directory, nor lies inside one, prints the Do's one "ran unconfined" line. What the
driver's own two grants give never counts. They are told from an operator's value by where
they stand in the argv, not by the directory they name:

* `--include-directories` is `type: 'array'`, `nargs: 1`, coerced by `coerceCommaSeparated`
  (packages/cli/src/config/config.ts:469-476, :124-134). Any spelling yargs reads counts (`=`,
  the camel-case `--includeDirectories`), given once or repeated; each value is split at `,`,
  trimmed, and empty elements dropped;
* each element goes through `resolvePath` (config.ts:717-720,
  packages/cli/src/utils/resolvePath.ts:10-26): `~`, `~/…` and `%userprofile%` against
  gemini-cli's home (`GEMINI_CLI_HOME`, else `HOME`: packages/core/src/utils/paths.ts:22-28).
  A relative one is resolved against the builder's cwd, the lane
  (packages/core/src/utils/workspaceContext.ts:137-150);
* what the driver cannot place prints the line: an option with no value, a value that is no
  string or starts with `-`, a relative value under `--worktree`, a path holding a `%`, and
  any value on a Windows-like host (a `PATHEXT`), where gemini-cli resolves Windows paths.

Offline fixture (sibling #1098's, `tests/test_builder_sandbox_gemini.py`): a temp instance
beside a local git target, `driver.advance` from PLANNED in a lane, `HOME` at a temp dir, the
builder faked by monkeypatching `leaves._invoke_leaf_resilient`. The driver cells reach only
symbols on the base, and the reader cells reach the new ones through `getattr`. So with the
production change reverted the module loads, and every widening cell fails on an assertion
(no line). Green either way: the driver-only and no-flag guards, and the trailing bare flag
and the `-`-leading value after a space, which #1098's reader already reads as unread.

A `,` or a `%` in a path changes what gemini-cli makes of a value that names it literally, so
the cells built on literal paths skip when the temp dir's path holds one.
`DriverGrantsWithCommaAndPercent` puts both into the instance root on purpose. There an
operator's value naming the bundle as the driver's own grant does is not this Do's, so it
tells the driver's words from an operator's.

Run from the template root:
    PYTHONPATH=src python3 -m unittest tests.test_builder_sandbox_gemini_include_dirs
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess as sp
import tempfile
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import driver, families, leaves, rubric, state
from pdca_harness.config import Config, LeafConfig
from pdca_harness.leaves import _leaf_env

TEMPLATE = Path(__file__).resolve().parents[1]
DOCS = TEMPLATE.parent / "docs"
OUT_ENV = "PDCA_DO_OUTPUT"
TEST_FILE = "tests/test_x.py"
FLAG = "--include-directories"
#: A `PATHEXT` as Windows sets it, by which the driver knows a Windows-like host.
WINDOWS_PATHEXT = ".COM;.EXE;.BAT;.CMD"
#: The keys taken out of this process's environment before every cell: the sandbox keys, a
#: `PATHEXT` (a Windows-like host) and `GEMINI_CLI_HOME` (gemini-cli's home, over `HOME`).
CLEARED = ("GEMINI_SANDBOX", "SANDBOX", "gemini_sandbox", "sandbox", "PATHEXT",
           "GEMINI_CLI_HOME")

#: The builder's words after ``gemini -s``, built from this Do's :class:`Paths`, whose output
#: directory is ``None`` until the driver has made it.
ArgvFor = Callable[["Paths"], list[str]]


class Paths:
    """This Do's paths, as a cell builds its argv from them."""

    def __init__(self, root: Path, d: Path, home: Path, base: Path, wt: Path,
                 primary: Path) -> None:
        self.root, self.d, self.home, self.base, self.wt = root, d, home, base, wt
        self.primary = primary
        self.staging: Path | None = None


def _cfg(root: Path, builder: LeafConfig) -> Config:
    return Config(
        root=root,
        bundle_root=root / "results",
        process_dir=root / "process",
        templates_dir=root / "templates",
        default_branch="main",
        tracker_system="github",
        tracker_url="",
        issue_id_example="1",
        builder=builder,
        reviewer=LeafConfig(mode="stub", family="gemini"),
        base_remote="origin",
    )


def _real(p) -> Path:
    return Path(os.path.realpath(p))


def _named(p) -> str:
    """How the line names a path a value reaches: its real path, JSON-quoted."""
    return json.dumps(str(_real(p)))


def _stage(dest: Path) -> None:
    (dest / "patch.diff").write_text("--- a/f\n+++ b/f\n@@ staged @@\n", encoding="utf-8")
    (dest / "build-notes.md").write_text("# notes\n", encoding="utf-8")
    (dest / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
    (dest / TEST_FILE).write_text("def test_x():\n    assert True\n", encoding="utf-8")


class _Fake:
    """`leaves._invoke_leaf_resilient`, faked: one builder run. Records what it was launched
    with and the effective env it would start the builder with, stages the outputs into
    ``$PDCA_DO_OUTPUT`` and exits 0."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, leaf, workdir, prompt, **kw):
        env = dict(kw.get("env") or {})
        drop = tuple(kw.get("drop_env", ()) or ())
        self.calls.append({"workdir": _real(workdir), "extra": list(kw.get("extra_argv") or []),
                           "argv": list(leaf.argv),
                           "effective": _leaf_env(env, drop) or dict(os.environ)})
        if callable(prompt):
            prompt(1)
        out = env.get(OUT_ENV)
        if out:
            _stage(Path(out))
        return None


class _Lane(unittest.TestCase):
    """A temp instance root beside a local git target; one PLANNED bundle per Do, advanced by
    `driver.advance` in a lane worktree (`<tmp>/checkout.pdca-wt`), with `HOME` at
    `<tmp>/home`."""

    #: The instance root's directory name.
    INSTANCE = "instance"
    #: Whether the cells name the fixture's paths literally. Such a cell holds only where no
    #: path of the fixture holds a `,` or a `%`.
    LITERAL = True

    def setUp(self) -> None:
        self.tmp = _real(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        if self.LITERAL and any(c in str(self.tmp) for c in ",%"):
            self.skipTest(f"the temp dir {json.dumps(str(self.tmp))} holds a `,` or a `%`: "
                          "gemini-cli splits a value at a `,` and URI-decodes a path, so a "
                          "value naming the fixture literally is not that path to it")
        self.root = self.tmp / self.INSTANCE
        self.root.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.primary = self.tmp / "checkout"
        origin = self.tmp / "origin.git"
        sp.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        sp.run(["git", "clone", "-q", str(origin), str(self.primary)], check=True,
               capture_output=True)
        for args in (("config", "user.email", "t@example.com"), ("config", "user.name", "T"),
                     ("config", "commit.gpgsign", "false")):
            self._git(*args)
        (self.primary / "f").write_text("base\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "base")
        self._git("branch", "-M", "main")
        self._git("push", "-q", "-u", "origin", "main")
        self.wt = self.tmp / "checkout.pdca-wt"
        # What a widening value reaches: another bundle, another Do's output directory under
        # the output base, another lane's worktree. Each exists, as gemini-cli adds only a
        # directory that does.
        (self.root / "results" / "issue_OTHER").mkdir(parents=True)
        self.base = self.tmp / f"{self.INSTANCE}.pdca-do"
        (self.base / "issue_OTHER-sibling").mkdir(parents=True)
        (self.tmp / "checkout.pdca-wt-lane2").mkdir()
        self.n = 0

    def _git(self, *a: str) -> str:
        return sp.run(["git", "-C", str(self.primary), *a], check=True, capture_output=True,
                      text=True).stdout

    def _launch(self, argv_for: ArgvFor, *, after_staging: ArgvFor | None = None,
                overrides: dict | None = None, effort: str = "", model: str = "",
                environ: dict | None = None) -> tuple[dict, str, Paths]:
        """One Do of a gemini builder with ``gemini -s`` and ``argv_for(paths)``, under
        ``environ`` laid over this process's environment (:data:`CLEARED` taken out first,
        ``HOME`` at the temp home). Once the driver has made the output directory,
        ``after_staging(paths)`` is added to its argv: the driver reads the builder's argv only
        when it launches it. Returns its launch record, its stderr and its paths."""
        self.n += 1
        d = self.root / "results" / f"issue_GI{self.n}"
        paths = Paths(self.root, d, self.home, self.base, self.wt, self.primary)
        builder = LeafConfig(mode="command", family="gemini", argv=["gemini", "-s"],
                             effort=effort, model=model)
        self.cfg = _cfg(self.root, builder)
        self.cfg.repo_checkouts = {"org/repo": str(self.primary)}
        if overrides:
            self.cfg.families = overrides
        self.assertEqual(self.cfg.bundle(f"GI{self.n}"), d)
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            "- **Slug:** include-dirs\n- **Repo + branch target:** org/repo @ main\n"
            f"- **Test file:** {TEST_FILE}\n", encoding="utf-8")
        builder.argv += argv_for(paths)
        real_new_output_dir = leaves._new_output_dir

        def new_output_dir(*a, **kw):
            out = real_new_output_dir(*a, **kw)
            paths.staging = out
            if after_staging is not None:
                builder.argv += after_staging(paths)
            return out

        fake = _Fake()
        err, raised = io.StringIO(), None
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            for key in CLEARED:
                os.environ.pop(key, None)
            os.environ.update(environ or {})
            with mock.patch.object(leaves, "_invoke_leaf_resilient", fake), \
                    mock.patch.object(leaves, "_new_output_dir", new_output_dir), \
                    mock.patch.object(leaves.time, "sleep"), \
                    redirect_stderr(err), redirect_stdout(io.StringIO()):
                self.assertEqual(state.state(d), state.PLANNED)
                try:
                    driver.advance(d, self.cfg)
                except Exception as exc:  # noqa: BLE001 — reported below
                    raised = exc
        self.assertEqual(len(fake.calls), 1,
                         f"the builder was not launched once: {raised!r}\n{err.getvalue()}")
        rec = fake.calls[0]
        self.assertEqual(rec["workdir"], _real(self.wt))
        self.assertIsNotNone(paths.staging)
        self.assertEqual(paths.staging.parent, _real(self.base))
        return rec, err.getvalue(), paths

    @staticmethod
    def _unconfined_lines(err: str) -> list[str]:
        return [ln for ln in err.splitlines() if "ran unconfined" in ln and "gemini" in ln]

    def _assert_line(self, argv_for: ArgvFor, **kw) -> tuple[str, dict, Paths]:
        rec, err, paths = self._launch(argv_for, **kw)
        lines = self._unconfined_lines(err)
        self.assertEqual(len(lines), 1, f"{rec['argv']}\n{err}")
        return lines[0], rec, paths

    def _assert_no_line(self, argv_for: ArgvFor, **kw) -> tuple[dict, Paths]:
        rec, err, paths = self._launch(argv_for, **kw)
        self.assertEqual(self._unconfined_lines(err), [], f"{rec['argv']}\n{err}")
        return rec, paths


#: Values that reach beyond this Do, each with the path the line must name.
WIDENING: tuple[tuple[str, ArgvFor, Callable[[Paths], Path]], ...] = (
    ("the instance root", lambda p: [FLAG, str(p.root)], lambda p: p.root),
    ("another bundle, home-relative",
     lambda p: [FLAG, f"~/../{p.root.name}/results/issue_OTHER"],
     lambda p: p.root / "results" / "issue_OTHER"),
    ("another bundle, relative to the lane",
     lambda p: [FLAG, f"../{p.root.name}/results/issue_OTHER"],
     lambda p: p.root / "results" / "issue_OTHER"),
    ("the instance root after this bundle, comma form",
     lambda p: [FLAG, f"{p.d},{p.root}"], lambda p: p.root),
    ("the output base", lambda p: [FLAG, str(p.base)], lambda p: p.base),
    ("a sibling Do's output directory", lambda p: [FLAG, str(p.base / "issue_OTHER-sibling")],
     lambda p: p.base / "issue_OTHER-sibling"),
    ("`~` alone", lambda p: [FLAG, "~"], lambda p: p.home),
    ("`/`", lambda p: [FLAG, "/"], lambda p: Path("/")),
    ("an unrelated absolute path", lambda p: [FLAG, "/etc"], lambda p: Path("/etc")),
    ("another lane's worktree", lambda p: [FLAG, f"{p.wt}-lane2"],
     lambda p: Path(f"{p.wt}-lane2")),
    ("the operator's checkout", lambda p: [FLAG, str(p.primary)], lambda p: p.primary),
    # Spellings yargs reads as the same option (config.ts sets no `parserConfiguration`, so
    # `camel-case-expansion` is on), and `%userprofile%`, which `resolvePath` expands on any
    # platform and in any case.
    ("`=` form", lambda p: [f"{FLAG}={p.root}"], lambda p: p.root),
    ("quoted `=` form", lambda p: [f'{FLAG}="{p.root}"'], lambda p: p.root),
    ("camel case", lambda p: ["--includeDirectories", str(p.root)], lambda p: p.root),
    ("camel case, `=` form", lambda p: [f"--includeDirectories={p.root}"], lambda p: p.root),
    ("repeated, the second widening",
     lambda p: [FLAG, str(p.d), FLAG, str(p.root)], lambda p: p.root),
    ("`%userprofile%`", lambda p: [FLAG, f"%UserProfile%/../{p.root.name}"],
     lambda p: p.root),
    ("a trimmed element after an empty one",
     lambda p: [FLAG, f"{p.d},, {p.root} "], lambda p: p.root),
)

#: Values that are only the driver's own grants: this bundle and inside it, by every spelling
#: (that each reads as the bundle is what proves the spelling read as gemini-cli reads it).
OWN: tuple[tuple[str, ArgvFor], ...] = (
    ("the bundle", lambda p: [FLAG, str(p.d)]),
    ("inside the bundle", lambda p: [FLAG, str(p.d / "sub")]),
    ("the bundle, home-relative", lambda p: [FLAG, f"~/../{p.root.name}/results/{p.d.name}"]),
    ("the bundle, `%userprofile%`",
     lambda p: [FLAG, f"%USERPROFILE%/../{p.root.name}/results/{p.d.name}"]),
    ("the bundle, relative to the lane",
     lambda p: [FLAG, f"../{p.root.name}/results/{p.d.name}"]),
    ("the bundle, quoted `=` form", lambda p: [f"{FLAG}='{p.d}'"]),
    ("the bundle, camel case", lambda p: ["--includeDirectories", str(p.d)]),
    ("comma list with empty and blank elements",
     lambda p: [FLAG, f"{p.d},,{p.d / 'a'}, , {p.d / 'b'} ,"]),
    # `coerceCommaSeparated` keeps an empty value only when it is the one value given; beside
    # the driver's own two it is dropped, so it grants nothing.
    ("an empty value beside the driver's grants", lambda p: [f"{FLAG}="]),
)


class GeminiIncludeDirs(_Lane):
    def test_a_grant_beyond_this_do_prints_the_line(self) -> None:
        for label, argv_for, reached in WIDENING:
            with self.subTest(label):
                line, rec, paths = self._assert_line(argv_for)
                self.assertIn(_named(reached(paths)), line)
                self.assertIn("beyond this Do's bundle and output directory", line)
                # The sandbox is still held on (#1098): the line says it is widened.
                self.assertEqual(rec["effective"].get("SANDBOX"), "")

    def test_the_output_base_reached_from_the_output_directory_prints_the_line(self) -> None:
        # `staging/..` is the output base, whatever the output directory is named.
        line, _rec, paths = self._assert_line(
            lambda p: [], after_staging=lambda p: [FLAG, f"{p.staging}/.."])
        self.assertIn(_named(paths.base), line)

    def test_a_families_override_is_read_in_the_composed_argv(self) -> None:
        # `[families.gemini]` adds the grant through the `effort` mapping.
        line, _rec, paths = self._assert_line(
            lambda p: [], effort="high",
            overrides={"gemini": {"effort_argv": [FLAG, f"~/../{self.INSTANCE}"]}})
        self.assertIn(_named(paths.root), line)

    def test_only_the_drivers_own_grants_print_no_line(self) -> None:
        # Guard, green before and after: the bundle, the output directory, and inside either.
        for label, argv_for in OWN:
            with self.subTest(label):
                self._assert_no_line(argv_for)
        for label, after in (("the output directory", lambda p: [FLAG, str(p.staging)]),
                             ("inside the output directory",
                              lambda p: [f"{FLAG}={p.staging / 'x'}"])):
            with self.subTest(label):
                self._assert_no_line(lambda p: [], after_staging=after)

    def test_no_include_directories_prints_no_line(self) -> None:
        # Guard, green before and after: the driver's own two grants never count.
        rec, paths = self._assert_no_line(lambda p: [])
        self.assertEqual(rec["extra"], [FLAG, str(paths.d), FLAG, str(paths.staging)])

    def test_what_the_driver_cannot_place_prints_the_line(self) -> None:
        # Fail-closed, each cell with what its line names. After `=` yargs takes a `-`-leading
        # value (`eatArray`) and gemini-cli reads it as a relative path; after a space it takes
        # none, and gemini-cli refuses to start (`Not enough arguments following`), which
        # #1098's reader already reads as unread; so is a trailing bare flag. A relative value
        # under `--worktree` is resolved where gemini-cli moves its cwd. A path holding a `%`
        # is URI-decoded before gemini-cli takes its real path (`resolveToRealPath`), so this
        # one, lexically inside the bundle, may be the instance root to it. A
        # `--no-include-directories` gives gemini-cli a value that is no string.
        for label, argv_for, named in (
                ("a `-`-leading value after `=`", lambda p: [f"{FLAG}=-x"], f"{FLAG}=-x"),
                ("a `-`-leading value in a comma list", lambda p: [FLAG, f"{p.d},-x"], "-x"),
                ("a `-`-leading value after a space", lambda p: [FLAG, "-x"], FLAG),
                ("a trailing bare flag", lambda p: [FLAG], FLAG),
                ("a relative value under --worktree",
                 lambda p: ["-w", "wt", FLAG, f"../{p.root.name}/results/{p.d.name}"],
                 "-w wt"),
                ("a path holding a `%`", lambda p: [FLAG, f"{p.d}/x%2F..%2F..%2F.."],
                 "x%2F..%2F..%2F.."),
                ("a value that is no string", lambda p: ["--no-include-directories"],
                 "--no-include-directories")):
            with self.subTest(label):
                line, _rec, _paths = self._assert_line(argv_for)
                self.assertIn(named, line)

    def test_gemini_cli_home_moves_what_tilde_means(self) -> None:
        # gemini-cli's `homedir()` is `GEMINI_CLI_HOME` when it is set and not empty, else
        # `os.homedir()` (packages/core/src/utils/paths.ts:22-28). Under `HOME` alone this
        # value is the bundle; under `GEMINI_CLI_HOME` one level deeper it is not.
        deeper = self.tmp / "elsewhere" / "deeper"
        line, _rec, paths = self._assert_line(
            lambda p: [FLAG, f"~/../{p.root.name}/results/{p.d.name}"],
            environ={"GEMINI_CLI_HOME": str(deeper)})
        self.assertIn(_named(self.tmp / "elsewhere" / self.INSTANCE / "results" / paths.d.name),
                      line)
        # …and it is the bundle when `GEMINI_CLI_HOME` makes it one, or is empty (`HOME`).
        with self.subTest("GEMINI_CLI_HOME at the bundle root"):
            self._assert_no_line(lambda p: [FLAG, f"~/{p.d.name}"],
                                 environ={"GEMINI_CLI_HOME": str(self.root / "results")})
        with self.subTest("an empty GEMINI_CLI_HOME"):
            self._assert_no_line(lambda p: [FLAG, f"~/../{p.root.name}/results/{p.d.name}"],
                                 environ={"GEMINI_CLI_HOME": ""})

    def test_a_windows_like_host_places_no_value(self) -> None:
        # Fail-closed: on a Windows-like host (Windows, or a Cygwin or MSYS2 Python, known by
        # a `PATHEXT`), gemini-cli is a Windows program and resolves Windows paths: `~\`, a
        # drive, and a rooted path with no drive, which it takes on its cwd's drive. The
        # driver resolves none of them, so every value prints the line, this one too: the
        # bundle's own path, which is such a rooted path to Windows.
        line, _rec, paths = self._assert_line(lambda p: [FLAG, str(p.d)],
                                              environ={"PATHEXT": WINDOWS_PATHEXT})
        self.assertIn(f"{FLAG} {paths.d}", line)
        self.assertIn("Windows-like host", line)
        with self.subTest("a `~\\` value"):
            line, _rec, _paths = self._assert_line(lambda p: [f"{FLAG}=~\\{p.d.name}"],
                                                   environ={"PATHEXT": WINDOWS_PATHEXT})
            self.assertIn("Windows-like host", line)
        with self.subTest("no operator value"):   # guard: the driver's own grants never count
            self._assert_no_line(lambda p: [], environ={"PATHEXT": WINDOWS_PATHEXT})


class DriverGrantsWithCommaAndPercent(_Lane):
    """The driver's own grants are never read (#1099 review), whatever their paths hold. They
    are told from an operator's value by where they stand in the argv, never by the directory
    they name. gemini-cli splits a value at a `,` and URI-decodes a path's `%`. So a bundle and
    an output directory under an instance root named with both would read, if the driver read
    them as an operator's, as granting what lies outside them. That is how gemini-cli reads
    the same path when an operator's words give it."""

    INSTANCE = "in,stance%41"
    LITERAL = False

    def test_the_drivers_own_grants_print_no_line(self) -> None:
        # Guard: green on the base and with the fix; red where the driver reads its own grants.
        rec, paths = self._assert_no_line(lambda p: [])
        self.assertEqual(rec["extra"], [FLAG, str(paths.d), FLAG, str(paths.staging)])
        self.assertIn(",", str(paths.d))
        self.assertIn(",", str(paths.staging))

    def test_the_drivers_own_grants_are_found_after_what_the_config_maps(self) -> None:
        # Guard: a `model` maps `-m <model>` into the argv between the builder's own argv and
        # the driver's grants (`_mapped_argv`). Green on the base and with the fix; red where
        # the driver looks for its grants anywhere but right after that.
        rec, paths = self._assert_no_line(lambda p: [], model="gemini-x")
        spawned = leaves._spawn_argv(self.cfg, self.cfg.builder,
                                     families.resolve("gemini", self.cfg.families),
                                     extra_argv=rec["extra"], stream_json=True)
        self.assertEqual(spawned, ["gemini", "-s", "-m", "gemini-x", FLAG, str(paths.d), FLAG,
                                   str(paths.staging)])

    def test_an_operators_literal_bundle_is_read_as_gemini_cli_reads_it(self) -> None:
        # The same path as an operator's value is split at its `,`, and its pieces lie outside
        # this Do, or hold the `%`.
        line, _rec, paths = self._assert_line(lambda p: [FLAG, str(p.d)])
        self.assertIn(f"{FLAG} {paths.d}", line)

    def test_an_operators_bundle_before_a_double_dash_is_read(self) -> None:
        # Regression (#1099 review, round 2). The operator's `--` ends gemini-cli's option
        # parsing before the driver's own grants, which it then takes for positional words.
        # Its one grant is the operator's value, the path the driver's own would name, and it
        # splits that at the `,`. A value is left out only when the driver's own words give it.
        line, _rec, paths = self._assert_line(lambda p: [FLAG, str(p.d), "--"])
        self.assertIn(f"{FLAG} {paths.d}", line)


class GeminiIncludeDirsReader(unittest.TestCase):
    """The reader's two halves on their own, as gemini-cli v0.73.0 reads a value: what
    `coerceCommaSeparated` leaves of the argv, with the word that moves gemini-cli's cwd, and
    `resolvePath` on a POSIX host."""

    def _new(self, name: str) -> Callable:
        fn = getattr(families, name, None)
        self.assertTrue(callable(fn), f"families.{name} is missing")
        return fn

    def test_coercion_runs_over_every_value_and_leaves_the_drivers_own_out(self) -> None:
        include_dirs = self._new("gemini_include_dirs")
        drivers = [FLAG, "/d", FLAG, "/o"]

        def launched(*operator: str, after: tuple[str, ...] = ()) -> tuple[list[str], range]:
            """``gemini``, the operator's words, the driver's own grants, then ``after``, as
            the driver composes them, and where the driver's own grants stand."""
            at = 1 + len(operator)
            return ["gemini", *operator, *drivers, *after], range(at, at + len(drivers))

        for label, (argv, own), want in (
                ("a lone empty value is kept", (["gemini", f"{FLAG}="], range(0)),
                 [(f"{FLAG}=", "")]),
                ("beside the driver's own it is dropped", launched(f"{FLAG}="), []),
                ("the driver's own are left out, not an operator's of the same path",
                 launched(FLAG, "/d"), [(f"{FLAG} /d", "/d")]),
                # An operator's `--` ends option parsing before the driver's words, which give
                # no value then, so none is left out, and the operator's one value is alone.
                ("before an operator's `--`, an operator's value of the driver's own path",
                 launched(FLAG, "/d", "--"), [(f"{FLAG} /d", "/d")]),
                ("before an operator's `--`, a lone empty value", launched(f"{FLAG}=", "--"),
                 [(f"{FLAG}=", "")]),
                ("a value after the driver's own", launched(after=(FLAG, "/x")),
                 [(f"{FLAG} /x", "/x")]),
                ("split, trimmed, empties dropped", launched(FLAG, " a,,b ,"),
                 [(f"{FLAG}  a,,b ,", "a"), (f"{FLAG}  a,,b ,", "b")]),
                ("one pair of quotes goes, after `=` only",
                 launched(f'{FLAG}="a"', FLAG, "'b'", f'{FLAG}="'),
                 [(f'{FLAG}="a"', "a"), (f"{FLAG} 'b'", "'b'"), (f'{FLAG}="', '"')]),
                ("camel case, and a value that is no string",
                 launched("--includeDirectories=c", "--no-include-directories"),
                 [("--includeDirectories=c", "c"), ("--no-include-directories", None)])):
            with self.subTest(label):
                self.assertEqual(include_dirs(argv, own)[0], want)

    def test_the_word_that_moves_the_cwd(self) -> None:
        # `--worktree` / `-w`, with any value, moves gemini-cli's cwd (`setupWorktree`'s
        # `process.chdir`, packages/cli/src/utils/worktreeSetup.ts:69); nothing else does.
        include_dirs = self._new("gemini_include_dirs")
        for argv, want in ((["gemini", "-s", FLAG, "a"], ""),
                           (["gemini", "-s", "-w", "wt", FLAG, "a"], "-w wt"),
                           (["gemini", "-s", "--worktree=wt"], "--worktree=wt"),
                           (["gemini", "-s", "--worktree", FLAG, "a"], "--worktree"),
                           (["gemini", "-s", "--", "-w", "wt"], "")):
            with self.subTest(argv=argv):
                self.assertEqual(include_dirs(argv)[1], want)

    def test_resolve_path_on_posix(self) -> None:
        resolve = self._new("gemini_resolve_path")
        # `%userprofile%` is expanded on any platform and in any case (resolvePath.ts:15-16);
        # `~\` only on Windows (:20), where the driver resolves no value.
        for value, want in (("", ""), ("~", "/h"), ("~/a/../b", "/h/b"),
                            ("%UserProfile%/x", "/h/x"), ("~\\x", "~\\x"),
                            ("~user/x", "~user/x"), ("a/./b/../c", "a/c"), ("/a//b", "/a/b")):
            with self.subTest(value):
                self.assertEqual(resolve(value, "/h"), want)


class GeminiIncludeDirsDocs(unittest.TestCase):
    #: #1098's section, its title without the `(issue #1098)` that follows it.
    TITLE = "Where the gemini builder runs"

    @unittest.skipUnless((DOCS / "04-do.md").is_file(), "no docs here")
    def test_docs_04_names_the_include_directories_residuals(self) -> None:
        # The section as the rubric's own reader finds one (`rubric._section`): the first
        # heading whose title starts with TITLE, outside fenced blocks and HTML comments, up
        # to the next heading of its level or above.
        section = rubric._section((DOCS / "04-do.md").read_text(encoding="utf-8"), self.TITLE)
        self.assertTrue(section.startswith(f"### {self.TITLE} "), section[:200])
        flat = " ".join(section.split())
        for said in ("`--include-directories`", "`context.includeDirectories`",
                     "`.gemini/settings.json`"):
            self.assertIn(said, flat)


if __name__ == "__main__":
    unittest.main()
