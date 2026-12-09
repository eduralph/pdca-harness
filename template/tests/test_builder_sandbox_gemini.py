"""The gemini Do builder's sandbox switch: read from its argv, held on in its environment (#1098).

Before: a gemini builder's argv was never read (`_unconfined_why` returned "" for gemini), so
an argv with no `-s` / `--sandbox`, or one that switched it off, launched without a word. Its
launch env was only an overlay on the driver's own, so an inherited `SANDBOX=1` or
`GEMINI_SANDBOX=false` switched gemini-cli's sandbox off under a `-s` argv, and so did a `.env`
gemini-cli loads, which fills any key the environment lacks. Now:

* the argv read is the one `_invoke` spawns, `[families.gemini]` overrides included, and it is
  read only when it starts as `gemini`: a launcher or wrapper in front (`timeout -s KILL`,
  `env SANDBOX=1`, `npx`) is not read. The words after it are read as gemini-cli v0.73.0's
  parser (yargs) reads them, in both its parses: the first picks a subcommand from the first
  positional word, and an option's value is never one (`-s --prompt models` runs no `models`);
  in the second, the last word that sets the sandbox decides. With no sandbox-on, with an off
  that wins, with a subcommand or another command of gemini-cli's own (`--isCommand`), or with
  a word the driver does not read (`---sandbox=false`), the Do prints its one "ran unconfined"
  line naming gemini, and the env is not forced on;
* under an argv that switches it on, the effective env holds `SANDBOX` present and empty and
  `GEMINI_SANDBOX` present and enabling (`docker` and the like kept), so neither the inherited
  environment nor a `.env` can switch the sandbox off. On a Windows-like host (a `PATHEXT`), a
  name in another case is the same variable and is handled too.

What gemini-cli reads is modelled, never run: a key's value in the effective env when the key
is present (even if empty), else the value a `.env` would supply. No `.env` is written or read.

Offline fixture (the brief's): a temp instance beside a local git target, `driver.advance`
from PLANNED in a lane, `HOME` at a temp dir, the builder faked by monkeypatching
`leaves._invoke_leaf_resilient` (it records `workdir`, `extra_argv`, `env`, `drop_env`,
`profile` and a call count). Only symbols on `main` are imported, so with the production change
reverted every red cell loads and fails on an assertion; the argv-on cells, the `docker` cell,
the grants and the no-`PATHEXT` lower-case control are green either way (guards).

Run from the template root:  PYTHONPATH=src python3 -m unittest tests.test_builder_sandbox_gemini
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess as sp
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import driver, leaves, state
from pdca_harness.config import Config, LeafConfig
from pdca_harness.leaves import _leaf_env

TEMPLATE = Path(__file__).resolve().parents[1]
DOCS = TEMPLATE.parent / "docs"
OUT_ENV = "PDCA_DO_OUTPUT"
TEST_FILE = "tests/test_x.py"
CONFINED = ["gemini", "-s"]
#: A `PATHEXT` as Windows sets it, by which the driver knows a Windows-like host, as
#: `_publisher_gits` does.
WINDOWS_PATHEXT = ".COM;.EXE;.BAT;.CMD"
#: The keys taken out of this process's environment before every cell.
CLEARED = ("GEMINI_SANDBOX", "SANDBOX", "gemini_sandbox", "sandbox", "PATHEXT")


def gemini_reads(effective: dict[str, str], dotenv: dict[str, str], key: str) -> str:
    """What gemini-cli v0.73.0 reads for ``key``: the effective env's value when the key is
    present, even empty, else what a `.env` supplies. Its loader sets a `.env` key only
    ``if (!Object.hasOwn(process.env, key))`` (packages/cli/src/config/settings.ts:789): a
    presence test, not a truth test."""
    return effective[key] if key in effective else dotenv.get(key, "")


def gemini_enabling(value: str) -> bool:
    """Whether gemini-cli reads ``GEMINI_SANDBOX=value`` as switching its sandbox on
    (`getSandboxCommand`, packages/cli/src/config/sandboxConfig.ts, v0.73.0): lower-cased and
    trimmed, ``1``, ``true`` or a backend."""
    return value.lower().strip() in {"1", "true", "docker", "podman", "sandbox-exec", "runsc",
                                     "lxc", "windows-native"}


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


def _stage(dest: Path) -> None:
    (dest / "patch.diff").write_text("--- a/f\n+++ b/f\n@@ staged @@\n", encoding="utf-8")
    (dest / "build-notes.md").write_text("# notes\n", encoding="utf-8")
    (dest / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
    (dest / TEST_FILE).write_text("def test_x():\n    assert True\n", encoding="utf-8")


class _Fake:
    """`leaves._invoke_leaf_resilient`, faked: one builder run. Records what it was launched
    with, and the effective env it would start the builder with (`_leaf_env` of the overlay
    and `drop_env`, under this process's environment at launch); asks for the first prompt,
    stages the outputs into ``$PDCA_DO_OUTPUT`` and exits 0. ``calls`` is the call count."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, leaf, workdir, prompt, **kw):
        env = dict(kw.get("env") or {})
        drop = tuple(kw.get("drop_env", ()) or ())
        self.calls.append({"workdir": _real(workdir), "extra": list(kw.get("extra_argv") or []),
                           "env": env, "drop_env": drop, "profile": kw.get("profile"),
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

    def setUp(self) -> None:
        self.tmp = _real(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "instance"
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
        self.n = 0

    def _git(self, *a: str) -> str:
        return sp.run(["git", "-C", str(self.primary), *a], check=True, capture_output=True,
                      text=True).stdout

    def _setup(self, argv: list[str], *, effort: str = "",
               overrides: dict | None = None) -> Path:
        """A config for a gemini command builder with ``argv``, and a fresh PLANNED bundle."""
        self.cfg = _cfg(self.root, LeafConfig(mode="command", family="gemini", argv=list(argv),
                                              effort=effort))
        self.cfg.repo_checkouts = {"org/repo": str(self.primary)}
        if overrides:
            self.cfg.families = overrides
        self.n += 1
        d = self.cfg.bundle(f"GM{self.n}")
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            "- **Slug:** sandbox\n- **Repo + branch target:** org/repo @ main\n"
            f"- **Test file:** {TEST_FILE}\n", encoding="utf-8")
        return d

    def _launch(self, argv: list[str], *, environ: dict | None = None,
                **kw) -> tuple[dict, str]:
        """One Do of a gemini builder with ``argv``, under ``environ`` laid over this process's
        environment (the sandbox keys, in either case, and ``PATHEXT`` taken out first; ``HOME``
        at the temp home): its launch record and its stderr."""
        d = self._setup(argv, **kw)
        fake = _Fake()
        err, raised = io.StringIO(), None
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            for key in CLEARED:
                os.environ.pop(key, None)
            os.environ.update(environ or {})
            with mock.patch.object(leaves, "_invoke_leaf_resilient", fake), \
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
        return rec, err.getvalue()

    @staticmethod
    def _unconfined_lines(err: str) -> list[str]:
        return [ln for ln in err.splitlines() if "ran unconfined" in ln and "gemini" in ln]

    def _assert_line(self, err: str) -> str:
        lines = self._unconfined_lines(err)
        self.assertEqual(len(lines), 1, err)
        return lines[0]

    def _assert_no_line(self, err: str) -> None:
        self.assertEqual(self._unconfined_lines(err), [], err)

    def _assert_line_and_env_as_is(self, argv: list[str], **kw) -> str:
        """The line prints, and the env is not forced on: no sandbox key appears that this
        process's environment (which holds none) did not hand on."""
        rec, err = self._launch(argv, **kw)
        line = self._assert_line(err)
        self.assertNotIn("GEMINI_SANDBOX", rec["effective"])
        self.assertNotIn("SANDBOX", rec["effective"])
        self.assertEqual(rec["drop_env"], ())
        return line


#: Argvs that switch gemini's sandbox on, as yargs reads them (config.ts:337-341). After a `--`
#: that follows a long option, a subcommand's name is positional: gemini-cli runs no `mcp`. A
#: `help` the first parse takes as a value ends only the second parse's words: yargs shows its
#: help there, and gemini-cli starts its sandbox all the same. An option that takes one value
#: takes a lone `-` too (`-p -`), so nothing is left unread.
ON = (CONFINED, ["gemini", "--sandbox"], ["gemini", "--sandbox=true"], ["gemini", "-s=true"],
      ["gemini", "--no-sandbox", "-s"], ["gemini", "--sandbox=false", "--sandbox"],
      ["gemini", "-ys"], ["gemini", "--s"], ["gemini", "-s", "true"],
      ["/usr/local/bin/gemini", "-s"], ["gemini", "-s", "--yolo", "--", "mcp"],
      ["gemini", "-s", "help"], ["gemini", "-s", "fix", "-y", "help"], ["gemini", "-s", "-p", "-"])
#: …and argvs in which an option's value names a subcommand. A value is no subcommand: in the
#: first parse, which picks one, even `-s` and `--sandbox` take the word after them as a value.
#: gemini-cli v0.73.0 starts its sandbox with each.
VALUES = (["gemini", "-s", "--prompt", "models"], ["gemini", "-s", "-p", "mcp"],
          ["gemini", "-s", "--model=hooks", "-o", "json"], ["gemini", "-sm", "gemma"],
          ["gemini", "-s", "--include-directories", "skills"], ["gemini", "-s", "models"],
          ["gemini", "--sandbox", "extensions", "list"])
#: Argvs that leave it off: no sandbox-on, an explicit off, or an off after an on. A one-letter
#: option that takes a value takes a `--` too, so the `--no-sandbox` after it is read.
OFF = (["gemini"], ["gemini", "--yolo"], ["gemini", "--no-sandbox"],
       ["gemini", "--sandbox=false"], ["gemini", "-s", "--no-sandbox"],
       ["gemini", "--sandbox", "--sandbox=false"], ["gemini", "-s", "false"],
       ["gemini", "--no-s"], ["gemini", "--", "-s"], ["gemini", "-s=false"],
       ["gemini", "--sandbox=0"], ["gemini", "-s", "-r", "--", "--no-sandbox"])
#: Words the driver does not read, wherever they stand: gemini-cli v0.73.0 reads
#: `---sandbox=false` and `--sandbox-=false` as off (its parser strips leading dashes and folds
#: a `-` out of a name), and `-s5` as off too. Nor are an option it does not declare, one given
#: no value where it needs one, or a `help` that ends the first parse's positional words, which
#: yargs takes for `--help`: gemini-cli then starts no sandbox, as `-s` takes `true` there.
UNREAD = (["gemini", "-s", "---sandbox=false"], ["gemini", "-s", "----sandbox=false"],
          ["gemini", "-s", "--sandbox-=false"], ["gemini", "-s", "-s5"],
          ["gemini", "-s", "--foo"], ["gemini", "-s", "-p"], ["gemini", "-s", "true", "help"])
#: Argvs with which gemini-cli runs a command of its own, which starts no sandbox, each with what
#: the line names: an option, or a subcommand that its first parse reads as the first positional
#: word (it takes no value for `-d`, and takes the `--` as `-s`'s or `-y`'s value). A last
#: positional `help` in the second parse leaves its first one, `mcp`, where gemini-cli's
#: middleware takes it for a subcommand (config.ts:226-229).
COMMANDS = ((["gemini", "-s", "--isCommand"], "--isCommand"),
            (["gemini", "-s", "--is-command"], "--is-command"),
            (["gemini", "-s", "--list-models"], "--list-models"), (["gemini", "-s", "-h"], "-h"),
            (["gemini", "models", "-s"], "models"), (["gemini", "-d", "models", "-s"], "models"),
            (["gemini", "mcp", "add", "-s", "user", "x", "y"], "mcp"),
            (["gemini", "-s", "--", "mcp"], "mcp"), (["gemini", "-s", "-y", "--", "mcp"], "mcp"),
            (["gemini", "-s", "mcp", "-y", "help"], "mcp"))
#: Argvs that do not start as `gemini`: a wrapper's own `-s` is not gemini-cli's.
LAUNCHERS = (["timeout", "-s", "KILL", "60", "gemini"],
             ["timeout", "-s", "KILL", "60", "gemini", "-s"],
             ["env", "SANDBOX=1", "gemini", "-s"], ["npx", "@google/gemini-cli", "-s"])


class GeminiArgv(_Lane):
    def test_an_argv_that_switches_the_sandbox_on_prints_no_line(self) -> None:
        # Guard: green before and after (a reverted `_unconfined_why` prints nothing for gemini).
        for argv in ON + VALUES:
            with self.subTest(argv=argv):
                _rec, err = self._launch(argv)
                self._assert_no_line(err)

    def test_an_argv_without_the_sandbox_or_switching_it_off_prints_the_line(self) -> None:
        # An explicit off is respected: the driver forces nothing on behind it.
        for argv in OFF:
            with self.subTest(argv=argv):
                self._assert_line_and_env_as_is(argv)

    def test_an_off_keeps_the_inherited_switch(self) -> None:
        rec, err = self._launch(["gemini", "--no-sandbox"], environ={"GEMINI_SANDBOX": "false"})
        self._assert_line(err)
        self.assertEqual(rec["effective"].get("GEMINI_SANDBOX"), "false")

    def test_a_word_the_driver_cannot_read_prints_the_line(self) -> None:
        # Fail-closed: a word the reader does not read counts against confinement wherever it
        # is, after a `-s` too, and the line names it.
        for argv in UNREAD:
            with self.subTest(argv=argv):
                line = self._assert_line_and_env_as_is(argv)
                self.assertIn(f"`{argv[-1]}`", line)

    def test_a_command_of_gemini_clis_own_prints_the_line(self) -> None:
        # `if (!process.env['SANDBOX'] && !argv.isCommand)` (gemini.tsx:706): a subcommand, or
        # another command of gemini-cli's own, starts no sandbox, whatever `-s` says.
        for argv, named in COMMANDS:
            with self.subTest(argv=argv):
                line = self._assert_line_and_env_as_is(argv)
                self.assertIn(f"`{named}`", line)

    def test_an_argv_not_started_as_gemini_prints_the_line(self) -> None:
        # The wrapper's `-s` (timeout's signal), or the env it sets, is not gemini-cli's: the
        # driver cannot read what gemini-cli is handed.
        for argv in LAUNCHERS:
            with self.subTest(argv=argv):
                line = self._assert_line_and_env_as_is(argv)
                self.assertIn(f"`{argv[0]}`", line)

    def test_a_families_override_is_read_in_the_composed_argv(self) -> None:
        # `[families.gemini]` adds `--no-sandbox` through the `effort` mapping, after the
        # builder's own `-s`: the argv as spawned switches the sandbox off.
        rec, err = self._launch(CONFINED, effort="high",
                                overrides={"gemini": {"effort_argv": ["--no-sandbox"]}})
        self._assert_line(err)
        self.assertNotIn("GEMINI_SANDBOX", rec["effective"])

    def test_a_families_override_that_switches_it_on_holds_it_on(self) -> None:
        # …and one that adds `-s` to a builder argv without it: read on, and held on.
        rec, err = self._launch(["gemini"], effort="high", environ={"SANDBOX": "1"},
                                overrides={"gemini": {"effort_argv": ["-s"]}})
        self._assert_no_line(err)
        self.assertFalse(gemini_reads(rec["effective"], {}, "SANDBOX"))

    def test_the_driver_grants_still_reach_the_builder(self) -> None:
        # Guard: the bundle and the output directory stay granted (#230).
        rec, _err = self._launch(CONFINED)
        self.assertEqual(rec["extra"][0], "--include-directories")
        self.assertEqual(rec["extra"].count("--include-directories"), 2)


class GeminiEnv(_Lane):
    """Under `-s`: what gemini-cli reads of each key, from the effective env or a `.env`."""

    def _reads(self, environ: dict, dotenv: dict, argv: list[str] = CONFINED) -> tuple[str, str]:
        rec, err = self._launch(argv, environ=environ)
        self._assert_no_line(err)
        eff = rec["effective"]
        return gemini_reads(eff, dotenv, "SANDBOX"), gemini_reads(eff, dotenv, "GEMINI_SANDBOX")

    def test_an_option_value_naming_a_subcommand_still_holds_it_on(self) -> None:
        # The value is no subcommand, so the argv switches the sandbox on and gets both holds:
        # neither the inherited values nor a `.env`'s switch it off.
        off = {"SANDBOX": "1", "GEMINI_SANDBOX": "false"}
        for argv in VALUES:
            with self.subTest(argv=argv):
                sandbox, switch = self._reads(off, off, argv)
                self.assertFalse(sandbox)
                self.assertTrue(gemini_enabling(switch), switch)

    def test_an_inherited_sandbox_cannot_switch_it_off(self) -> None:
        sandbox, _switch = self._reads({"SANDBOX": "1"}, {})
        self.assertFalse(sandbox)

    def test_an_inherited_gemini_sandbox_false_cannot_switch_it_off(self) -> None:
        _sandbox, switch = self._reads({"GEMINI_SANDBOX": "false"}, {})
        self.assertTrue(gemini_enabling(switch), switch)

    def test_a_dotenv_cannot_switch_it_off(self) -> None:
        # A drop alone would fail here: a dropped `SANDBOX` is filled from the `.env`.
        for dotenv in ({"SANDBOX": "1"}, {"GEMINI_SANDBOX": "false"},
                       {"SANDBOX": "1", "GEMINI_SANDBOX": "false"}):
            with self.subTest(dotenv=dotenv):
                sandbox, switch = self._reads({}, dotenv)
                self.assertFalse(sandbox)
                self.assertTrue(gemini_enabling(switch), switch)

    def test_both_inherited_and_dotenv(self) -> None:
        sandbox, switch = self._reads({"SANDBOX": "1", "GEMINI_SANDBOX": "0"},
                                      {"SANDBOX": "1", "GEMINI_SANDBOX": "false"})
        self.assertFalse(sandbox)
        self.assertTrue(gemini_enabling(switch), switch)

    def test_an_enabling_backend_is_kept(self) -> None:
        # Guard: green before and after.
        rec, err = self._launch(CONFINED, environ={"GEMINI_SANDBOX": "docker"})
        self._assert_no_line(err)
        self.assertEqual(rec["effective"].get("GEMINI_SANDBOX"), "docker")

    def test_other_case_names_on_a_case_insensitive_host(self) -> None:
        # A Windows-like host, faked as `_publisher_gits`' tests fake it: a Windows `PATHEXT`.
        rec, err = self._launch(CONFINED, environ={"PATHEXT": WINDOWS_PATHEXT, "sandbox": "1",
                                                   "gemini_sandbox": "false"})
        self._assert_no_line(err)
        eff = rec["effective"]
        self.assertEqual([k for k in eff if k.casefold() == "sandbox" and eff[k]], [], eff)
        switch = [k for k in eff if k.casefold() == "gemini_sandbox"]
        self.assertTrue(switch)
        for k in switch:
            self.assertTrue(gemini_enabling(eff[k]), (k, eff[k]))

    def test_an_enabling_backend_in_either_case_is_kept_on_a_case_insensitive_host(self) -> None:
        # One spelling enables (`docker`), another disables: the disabling one goes, and the
        # operator's backend stays, rather than a bare `true`.
        rec, err = self._launch(CONFINED, environ={"PATHEXT": WINDOWS_PATHEXT,
                                                   "GEMINI_SANDBOX": "docker",
                                                   "gemini_sandbox": "false"})
        self._assert_no_line(err)
        eff = rec["effective"]
        switch = {k: eff[k] for k in eff if k.casefold() == "gemini_sandbox"}
        self.assertEqual(switch, {"GEMINI_SANDBOX": "docker"})

    def test_other_case_names_without_pathext_are_left_alone(self) -> None:
        # Control, green both ways: on a POSIX host `sandbox` is another variable, which
        # gemini-cli does not read, so the case-insensitive handling is decided by the seam.
        rec, err = self._launch(CONFINED, environ={"sandbox": "1", "gemini_sandbox": "false"})
        self._assert_no_line(err)
        self.assertEqual(rec["effective"].get("sandbox"), "1")
        self.assertEqual(rec["effective"].get("gemini_sandbox"), "false")


class GeminiDocs(unittest.TestCase):
    HEADING = "### Where the gemini builder runs"

    @unittest.skipUnless((DOCS / "04-do.md").is_file(), "no docs here")
    def test_docs_04_says_where_the_gemini_builder_runs(self) -> None:
        lines = (DOCS / "04-do.md").read_text(encoding="utf-8").splitlines()
        # The heading is matched as a line that starts with it (a deeper `#### …` does not), and
        # the section runs to the next heading of its level or above.
        starts = [i for i, ln in enumerate(lines) if ln.startswith(self.HEADING)]
        self.assertEqual(len(starts), 1, f"one line starting {self.HEADING!r}: {starts}")
        end = next((j for j in range(starts[0] + 1, len(lines))
                    if lines[j].startswith(("# ", "## ", "### "))), len(lines))
        flat = " ".join(" ".join(lines[starts[0] + 1:end]).split())
        for said in ("ran unconfined", "`SANDBOX`", "`GEMINI_SANDBOX`", "`--no-sandbox`",
                     "v0.73.0"):
            self.assertIn(said, flat)


if __name__ == "__main__":
    unittest.main()
