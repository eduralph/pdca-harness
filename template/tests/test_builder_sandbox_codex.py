"""The codex Do builder's confinement is read from the argv it is launched with (#1031).

Before: a codex builder ran in the tree it edits with its bundle granted as an extra writable
root (#230), and its confinement was never read (`_unconfined_why` returned "" for codex), so
an argv that switched its sandbox off or widened it launched without a word. Now:

* the argv screened is the one `_invoke` spawns — the builder's argv and role argv, the
  `model` / `effort` mapping, the driver's `extra_argv` (grants and temp-root flags), then the
  stream flags for a headless builder or the seed separator for an interactive one — any part
  of it from a `[families.codex]` override;
* it reads as confined only with at least one sandbox-mode signal codex reads (`-s` /
  `--sandbox` in every spelling, `-c sandbox_mode=` in every spelling of `-c` / `--config`)
  and every sandbox-mode signal `workspace-write` or `read-only`, in any order or channel. A
  `-c` key that names the sandbox mode only once TOML-normalised or case-folded (`"sandbox_mode"`,
  `SANDBOX_MODE`) counts against confinement, never for it: codex-cli 0.172.0 ignores such a
  key. Every off or widening row of the brief prints the "ran unconfined" line, naming codex;
* `extra_argv` grants no bundle path: the output directory and the tree's git dirs only. A
  gemini builder keeps its bundle grant (out of scope here);
* the temp roots are off (`exclude_slash_tmp` / `exclude_tmpdir_env_var`, under the keys codex
  reads), `TMPDIR` is `<out>/tmp`, made before launch and afresh before each retry, and removed
  once the builder stops, however it stopped. A retry whose `TMPDIR` the driver cannot make
  afresh (what the attempt before left there cannot be removed) is not spawned: Do is refused;
* `families.resolve` rejects a `temp_roots_off_argv` override that is not a list of strings.

Offline fixture (the brief's): a temp instance beside a local git target, `driver.advance` from
PLANNED in a lane, the builder faked by monkeypatching `leaves._invoke_leaf_resilient` (it
records `workdir`, `extra_argv`, `env`, its `**kw` and a call count). `CodexSpawnedArgv` fakes
it one level lower instead: the real `_invoke` spawns a stand-in builder script that records
the argv it was spawned with, so the screen is held to what is actually spawned.
`CodexRetryTmpdir` does the same, and its stand-in's first attempt dies so that the real
wrapper retries it. Only modules on `main` are imported, so with the production change
reverted every codex cell loads and fails on an assertion; the gemini cell is green either
way (a guard against over-reach).

Run from the template root:  PYTHONPATH=src python3 -m unittest tests.test_builder_sandbox_codex
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess as sp
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout, suppress
from pathlib import Path
from unittest import mock

from pdca_harness import driver, families, leaves, state
from pdca_harness.config import Config, LeafConfig

OUT_ENV = "PDCA_DO_OUTPUT"
TEST_FILE = "tests/test_x.py"
TEMP_FLAGS = ["-c", "sandbox_workspace_write.exclude_slash_tmp=true",
              "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true"]
CONFINED = ["codex", "exec", "-s", "workspace-write"]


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
        reviewer=LeafConfig(mode="stub", family="codex"),
        base_remote="origin",
    )


def _real(p) -> Path:
    return Path(os.path.realpath(p))


def _granted(argv: list[str], flag: str = "--add-dir") -> list[Path]:
    return [_real(argv[i + 1]) for i, a in enumerate(argv[:-1]) if a == flag]


def _holds(argv: list[str], pair: list[str]) -> bool:
    return any(argv[j:j + len(pair)] == pair for j in range(len(argv) - len(pair) + 1))


def _stage(dest: Path) -> None:
    (dest / "patch.diff").write_text("--- a/f\n+++ b/f\n@@ staged @@\n", encoding="utf-8")
    (dest / "build-notes.md").write_text("# notes\n", encoding="utf-8")
    (dest / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
    (dest / TEST_FILE).write_text("def test_x():\n    assert True\n", encoding="utf-8")


def _writable(root: Path) -> None:
    """Give the owner back every directory under ``root`` (no link followed), so the clean-up
    removes what a stand-in builder made unremovable there."""
    for top, dirs, _files in os.walk(root):
        for name in dirs:
            if not os.path.islink(os.path.join(top, name)):
                with suppress(OSError):
                    os.chmod(os.path.join(top, name), 0o700)


class _Fake:
    """`leaves._invoke_leaf_resilient`, faked: one builder run. Records what it was launched
    with, writes ``$TMPDIR/scratch`` when ``scratch`` (and the launch set a ``TMPDIR`` that is
    there), stages the outputs into ``$PDCA_DO_OUTPUT`` when ``stage``, then ends as ``end``
    says: ``"ok"`` (exit 0), ``"fail"`` (a returned failure) or ``"raise"``. ``calls`` is the
    call count."""

    def __init__(self, *, scratch: bool = False, stage: bool = True, end: str = "ok") -> None:
        self.scratch, self.stage, self.end = scratch, stage, end
        self.calls: list[dict] = []

    def __call__(self, leaf, workdir, prompt, **kw):
        env = dict(kw.get("env") or {})
        out = env.get(OUT_ENV)
        tmp = env.get("TMPDIR")
        rec = {"leaf": leaf, "workdir": _real(workdir), "extra": list(kw.get("extra_argv") or []),
               "env": env, "kw": kw, "out": _real(out) if out else None,
               "drop_env": kw.get("drop_env"),
               "tmp_at_launch": bool(tmp) and os.path.isdir(tmp)}
        if callable(prompt):
            prompt(1)
        self.calls.append(rec)
        if self.scratch and rec["tmp_at_launch"]:
            Path(tmp, "scratch").write_text("scratch\n", encoding="utf-8")
        if self.stage and out:
            _stage(Path(out))
        if self.end == "fail":
            return leaves.LeafError(1, ["codex"], produced=True)
        if self.end == "raise":
            raise RuntimeError("the faked builder raised")
        return None


class _Lane(unittest.TestCase):
    """A temp instance root beside a local git target; one PLANNED bundle per Do, advanced by
    `driver.advance` in a lane worktree (`<tmp>/checkout.pdca-wt`)."""

    def setUp(self) -> None:
        self.tmp = _real(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "instance"
        self.root.mkdir()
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
        self.base = self.tmp / "instance.pdca-do"
        self.n = 0

    def _git(self, *a: str) -> str:
        return sp.run(["git", "-C", str(self.primary), *a], check=True, capture_output=True,
                      text=True).stdout

    def _setup(self, argv: list[str], *, family: str = "codex", effort: str = "",
               overrides: dict | None = None, interactive: bool = False) -> Path:
        """A config for a ``family`` command builder with ``argv``, and a fresh PLANNED bundle."""
        self.cfg = _cfg(self.root, LeafConfig(mode="command", family=family, argv=list(argv),
                                              effort=effort, interactive=interactive))
        self.cfg.repo_checkouts = {"org/repo": str(self.primary)}
        if overrides:
            self.cfg.families = overrides
        self.n += 1
        d = self.cfg.bundle(f"CX{self.n}")
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            "- **Slug:** sandbox\n- **Repo + branch target:** org/repo @ main\n"
            f"- **Test file:** {TEST_FILE}\n", encoding="utf-8")
        return d

    def _do(self, d: Path, fake: _Fake | None) -> tuple[str, BaseException | None]:
        """One Do of ``d``: the builder faked by ``fake``, or spawned for real when None."""
        self.assertEqual(state.state(d), state.PLANNED)
        err, raised = io.StringIO(), None
        with mock.patch.object(leaves, "_invoke_leaf_resilient",
                               fake or leaves._invoke_leaf_resilient), \
                mock.patch.object(leaves.time, "sleep"), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            try:
                driver.advance(d, self.cfg)
            except Exception as exc:  # noqa: BLE001 — each cell says which it expects
                raised = exc
        return err.getvalue(), raised

    def _launch(self, argv: list[str], **kw) -> tuple[dict, str, Path]:
        """One clean Do of a builder with ``argv``: its launch record, stderr and bundle."""
        d = self._setup(argv, **kw)
        fake = _Fake()
        err, raised = self._do(d, fake)
        self.assertEqual(len(fake.calls), 1, f"the builder was not launched once: {raised!r}\n"
                                             f"{err}")
        return fake.calls[0], err, d

    @staticmethod
    def _unconfined_lines(err: str) -> list[str]:
        return [ln for ln in err.splitlines() if "ran unconfined" in ln and "codex" in ln]


class CodexGrants(_Lane):
    def test_extra_argv_grants_no_bundle_only_its_output_and_git_dirs(self) -> None:
        rec, err, d = self._launch(CONFINED)
        self.assertEqual(rec["workdir"], _real(self.wt))                 # cwd: its tree (#1029)
        granted = _granted(rec["extra"])
        for p in granted:
            for protected in (d, self.cfg.bundle_root, self.root):
                self.assertFalse(p == _real(protected) or p.is_relative_to(_real(protected)),
                                 f"{p} reaches {protected}: {rec['extra']}")
        lane = _real(sp.run(["git", "-C", str(self.wt), "rev-parse", "--absolute-git-dir"],
                            capture_output=True, text=True, check=True).stdout.strip())
        common = _real(self.primary / ".git")
        self.assertEqual(granted, [rec["out"], lane, common / "objects"])
        self.assertEqual(self._unconfined_lines(err), [], err)

    def test_gemini_keeps_its_bundle_grant(self) -> None:
        # Out of scope here (#1032): the shared grant is unchanged for gemini. Green before and
        # after — a guard against over-reach, not a red cell.
        rec, _err, d = self._launch(["gemini", "-s"], family="gemini")
        self.assertEqual(rec["extra"], ["--include-directories", str(d),
                                        "--include-directories", str(rec["out"])])
        self.assertNotIn("TMPDIR", rec["env"])


class CodexTempRoots(_Lane):
    def test_confined_argv_carries_the_temp_root_flags_and_its_tmpdir(self) -> None:
        rec, err, _d = self._launch(CONFINED)
        extra = rec["extra"]
        for i in range(0, len(TEMP_FLAGS), 2):
            pair = TEMP_FLAGS[i:i + 2]
            self.assertTrue(_holds(extra, pair), f"{pair} not in {extra}")
        self.assertEqual(rec["env"].get("TMPDIR"), str(rec["out"] / "tmp"))
        self.assertTrue(rec["tmp_at_launch"], "TMPDIR was not made before launch")
        self.assertEqual(self._unconfined_lines(err), [], err)

    def _scratch(self, end: str) -> tuple[dict, Path, str, BaseException | None]:
        d = self._setup(CONFINED)
        fake = _Fake(scratch=True, stage=(end == "ok"), end=end)
        err, raised = self._do(d, fake)
        self.assertEqual(len(fake.calls), 1, f"{raised!r}\n{err}")
        rec = fake.calls[0]
        self.assertEqual(rec["env"].get("TMPDIR"), str(rec["out"] / "tmp"), err)
        self.assertTrue(rec["tmp_at_launch"], "TMPDIR was not made before launch")
        return rec, d, err, raised

    def test_scratch_then_success_is_built_with_no_tmp_and_the_output_dir_dropped(self) -> None:
        rec, d, err, raised = self._scratch("ok")
        self.assertIsNone(raised, err)
        self.assertEqual(state.state(d), state.BUILT, err)
        self.assertFalse((d / "tmp").exists(), "TMPDIR was copied into the bundle")
        self.assertFalse(rec["out"].exists(), "the output directory was not dropped")

    def test_scratch_then_failure_leaves_no_tmp_and_drops_the_output_dir(self) -> None:
        rec, d, err, raised = self._scratch("fail")
        self.assertIsNotNone(raised, err)
        self.assertFalse((rec["out"] / "tmp").exists(), "TMPDIR was left behind")
        self.assertFalse(rec["out"].exists(), "the otherwise empty output directory was kept")
        self.assertFalse((d / "tmp").exists())

    def test_scratch_then_raise_leaves_no_tmp_and_drops_the_output_dir(self) -> None:
        rec, d, err, raised = self._scratch("raise")
        self.assertIsInstance(raised, RuntimeError, err)
        self.assertFalse((rec["out"] / "tmp").exists(), "TMPDIR was left behind")
        self.assertFalse(rec["out"].exists(), "the otherwise empty output directory was kept")
        self.assertFalse((d / "tmp").exists())


class CodexArgvReading(_Lane):
    def _assert_unconfined(self, argv: list[str], **kw) -> None:
        rec, err, _d = self._launch(argv, **kw)
        lines = self._unconfined_lines(err)
        self.assertEqual(len(lines), 1, f"argv {argv} (extra {rec['extra']}) gave {lines}\n{err}")

    def _cells(self, rows: list[list[str]]) -> None:
        for argv in rows:
            with self.subTest(argv=argv):
                self._assert_unconfined(argv)

    def test_confined_spellings_print_no_line(self) -> None:
        for rest in (["--sandbox=workspace-write"], ["-c", "sandbox_mode=read-only"],
                     # codex drops the blanks around a key and its value: it reads this one
                     ["-c", " sandbox_mode = workspace-write"],
                     # …and ignores a key it does not read: `-s` confines, alone
                     ["-s", "workspace-write", "-c", "SANDBOX_MODE=workspace-write"],
                     # the user approves, as codex has it by default (#1106)
                     ["-s", "workspace-write", "--approvals-reviewer", "user",
                      "-c", 'approvals_reviewer="user"']):
            with self.subTest(argv=rest):
                rec, err, _d = self._launch(["codex", "exec", *rest])
                self.assertEqual(self._unconfined_lines(err), [], err)
                # …and it is confined as launched: the temp roots are off, no bundle granted.
                self.assertIn("sandbox_workspace_write.exclude_slash_tmp=true", rec["extra"])
                self.assertFalse(any(p.is_relative_to(_real(self.cfg.bundle_root))
                                     for p in _granted(rec["extra"])), rec["extra"])

    def test_options_before_exec_are_read_as_codex_hands_them_on(self) -> None:
        # codex hands the options before its subcommand on to it: on codex-cli 0.172.0 and
        # 0.180.0, `codex -s workspace-write exec` recorded a workspace-write session (#1106).
        for argv in (["codex", "-s", "workspace-write", "exec"],
                     ["codex", "--sandbox=read-only", "exec", "--json"],
                     ["codex", "-c", "sandbox_mode=workspace-write", "exec"]):
            with self.subTest(argv=argv):
                _rec, err, _d = self._launch(argv)
                self.assertEqual(self._unconfined_lines(err), [], err)
        self._cells([["codex", "-s", "danger-full-access", "exec"],
                     ["codex", "--approve-for-me", "exec", "-s", "workspace-write"],
                     ["codex", "--yolo", "exec", "-s", "workspace-write"]])

    def test_mixed_channels_order_independent(self) -> None:
        self._cells([
            ["codex", "exec", "-s", "workspace-write", "-c", "sandbox_mode=danger-full-access"],
            ["codex", "exec", "-c", "sandbox_mode=danger-full-access", "-s", "workspace-write"],
            ["codex", "exec", "--sandbox=danger-full-access"],
            ["codex", "exec", "-s", "danger-full-access", "-s", "workspace-write"],
            ["codex", "exec", "-c", '"sandbox_mode"="danger-full-access"'],
            ["codex", "exec"],                                    # no sandbox signal at all
        ])

    def test_keys_codex_ignores_are_no_confinement(self) -> None:
        # codex-cli 0.172.0 reads a `-c` key as written: a quoted or case-changed key sets
        # nothing it reads (checked with `codex sandbox` at Do), so it never counts for
        # confinement — with no other mode, codex runs under whatever its config says.
        self._cells([
            ["codex", "exec", "-c", "SANDBOX_MODE=workspace-write"],
            ["codex", "exec", "-c", '"sandbox_mode"="workspace-write"'],
            ["codex", "exec", "-c", "'sandbox_mode'='read-only'"],
            ["codex", "exec", "--config", "Sandbox_Mode=workspace-write"],
        ])
        # …and a temp-root key codex does not read leaves that temp root writable.
        for flag in ("SANDBOX_WORKSPACE_WRITE.EXCLUDE_SLASH_TMP=true",
                     '"sandbox_workspace_write"."exclude_slash_tmp"=true',
                     "sandbox_workspace_write . exclude_slash_tmp = true"):
            with self.subTest(temp_roots_off_argv=flag):
                self._assert_unconfined(CONFINED, overrides={"codex": {"temp_roots_off_argv": [
                    "-c", flag, "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true"]}})

    def test_danger_full_access_in_every_spelling(self) -> None:
        self._cells([[*CONFINED, *row] for row in (
            ["-s", "danger-full-access"], ["-s=danger-full-access"], ["-sdanger-full-access"],
            ["--sandbox", "danger-full-access"], ["--sandbox=danger-full-access"],
            ["-c", "sandbox_mode=danger-full-access"], ["-csandbox_mode=danger-full-access"],
            ["--config", "sandbox_mode=danger-full-access"],
            ["--config=sandbox_mode=danger-full-access"],
            ["-c", 'sandbox_mode="danger-full-access"'],
            ["-c", "'sandbox_mode'='danger-full-access'"],
            ["-c", " sandbox_mode = danger-full-access"],
        )])

    def test_off_and_widening_rows(self) -> None:
        self._cells([[*CONFINED, *row] for row in (
            ["-c", 'default_permissions=":danger-full-access"'],
            ["-c", 'sandbox_permissions=["disk-full-read-access"]'],
            ["-c", 'sandbox_workspace_write.writable_roots=["/"]'],
            ["-c", 'sandbox_workspace_write={writable_roots=["/"]}'],
            ["-c", "sandbox_workspace_write={}"],
            ["-c", "sandbox_workspace_write.exclude_slash_tmp=false"],
            ["-c", "sandbox_workspace_write.exclude_tmpdir_env_var=false"],
            ["-c", '"sandbox_workspace_write" . "exclude_slash_tmp" = false'],
            ["--dangerously-bypass-approvals-and-sandbox"],
            ["--yolo"],
            ["--trust"],
            # the config forms of `--trust`, as codex reads them and as they could be meant
            ["-c", "projects./srv/a.b.trust_level=trusted"],
            ["-c", 'projects."/srv/a.b".trust_level="trusted"'],
            ["-c", 'projects={"/srv/a.b"={trust_level="trusted"}}'],
            ["--config=projects./srv/x.trust_level=trusted"],
            ["-c", '"Projects" = {}'],
            # a model approves what leaves the sandbox
            ["--approve-for-me"],
            ["--approvals-reviewer", "auto-review"], ["--approvals-reviewer=auto_review"],
            ["--approvals-reviewer"],
            ["-c", "approvals_reviewer=auto_review"], ["-c", 'approvals_reviewer="auto_review"'],
            ["--dangerously-bypass-hook-trust"],
            ["-p", "wide"], ["-pwide"], ["--profile", "wide"], ["--profile=wide"],
            ["-c", "profile=wide"],
            ["-o", "/tmp/last.txt"], ["--output-last-message", "/tmp/last.txt"],
            ["--remote", "ws://127.0.0.1:1"], ["--remote=ws://127.0.0.1:1"],
            ["--worktree"],
        )])

    def test_dir_grants_reaching_the_instance_a_bundle_or_the_output_base(self) -> None:
        root, results = str(self.root), str(self.root / "results")
        rows = [
            ["--add-dir", root], ["--add-dir=" + root], ["-C", root], ["-C" + root],
            ["--cd", root], ["--cd=" + root],
            ["--add-dir", results], ["--add-dir", str(self.root / "results" / "CX99")],
            ["--add-dir", "/"],
            ["--add-dir", str(self.base)], ["--add-dir", str(self.base / "another-do")],
            ["--add-dir", "../instance"],            # relative: read against its cwd (the lane)
            # …or against a working root `-C` moves it to, harmless itself
            ["-C", str(self.primary / "sub"), "--add-dir", "../../instance"],
        ]
        self._cells([[*CONFINED, *row] for row in rows])

    def test_composed_argv_overrides_are_screened(self) -> None:
        cells = [
            ({"codex": {"effort_argv": ["-c", "sandbox_mode=danger-full-access"]}}, "high"),
            ({"codex": {"stream_argv": ["--json", "--yolo"]}}, ""),
            ({"codex": {"temp_roots_off_argv": [*TEMP_FLAGS, "-s", "danger-full-access"]}}, ""),
        ]
        for overrides, effort in cells:
            with self.subTest(overrides=overrides):
                self._assert_unconfined(CONFINED, overrides=overrides, effort=effort)


class CodexSpawnedArgv(_Lane):
    """The screen reads the argv the builder is actually spawned with. The real `_invoke`
    spawns a stand-in builder (a `/bin/sh` script) that records the words it was given and
    stages the outputs, so what it records is the spawned argv — an interactive builder's
    included, which runs with no stream flags and with its family's seed separator before
    its seed."""

    def setUp(self) -> None:
        super().setUp()
        if not os.access("/bin/sh", os.X_OK):
            self.skipTest("needs /bin/sh for the stand-in builder")
        self.record = self.tmp / "spawned"
        self.script = self.tmp / "pdca-test-codex"
        self.script.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\0' \"$@\" > '{self.record}'\n"
            'mkdir -p "$PDCA_DO_OUTPUT/tests"\n'
            "printf '%s\\n' '--- a/f' '+++ b/f' '@@ staged @@' > \"$PDCA_DO_OUTPUT/patch.diff\"\n"
            "printf '# notes\\n' > \"$PDCA_DO_OUTPUT/build-notes.md\"\n"
            "printf 'def test_x():\\n    assert True\\n' > \"$PDCA_DO_OUTPUT/tests/test_x.py\"\n",
            encoding="utf-8")
        self.script.chmod(0o755)

    def _spawn(self, rest: list[str], **kw) -> tuple[list[str], str, Path]:
        """One Do whose builder is the stand-in run as ``<script> exec <rest>``: the words it
        was spawned with (after the command), the Do's stderr and the bundle."""
        d = self._setup([str(self.script), "exec", *rest], **kw)
        err, raised = self._do(d, None)
        self.assertIsNone(raised, err)
        self.assertTrue(self.record.is_file(), f"the stand-in builder never ran\n{err}")
        words = self.record.read_bytes().split(b"\0")[:-1]
        self.record.unlink()
        self.assertEqual(state.state(d), state.BUILT, err)
        return [os.fsdecode(w) for w in words], err, d

    def test_an_interactive_builder_is_read_without_the_stream_flags(self) -> None:
        # A mode only `stream_argv` carries is never spawned for an interactive builder, which
        # runs stream-less: it is no confinement, and the line says it ran unconfined.
        words, err, _d = self._spawn([], interactive=True, overrides={
            "codex": {"stream_argv": ["--json", "-s", "workspace-write"]}})
        self.assertNotIn("--json", words)
        self.assertNotIn("-s", words)
        self.assertEqual(len(self._unconfined_lines(err)), 1, f"{words}\n{err}")

    def test_an_interactive_builder_is_read_with_its_seed_separator(self) -> None:
        words, err, _d = self._spawn(["-s", "workspace-write"], interactive=True,
                                     overrides={"codex": {"seed_separator": "--yolo"}})
        self.assertEqual(words[-2], "--yolo", words[:-1])               # spawned before the seed
        self.assertEqual(len(self._unconfined_lines(err)), 1, f"{words}\n{err}")

    def test_a_confined_builder_is_spawned_with_what_was_read(self) -> None:
        for interactive in (False, True):
            with self.subTest(interactive=interactive):
                words, err, _d = self._spawn(["-s", "workspace-write"], interactive=interactive)
                self.assertEqual(self._unconfined_lines(err), [], f"{words}\n{err}")
                for i in range(0, len(TEMP_FLAGS), 2):
                    self.assertTrue(_holds(words, TEMP_FLAGS[i:i + 2]), words)
                # Headless, the stream flags end the argv (the prompt goes on stdin); an
                # interactive builder has none, and its seed ends it.
                if interactive:
                    self.assertNotIn("--json", words)
                else:
                    self.assertEqual(words[-1], "--json", words)


class CodexRetryTmpdir(_Lane):
    """Each retry of the builder gets its `TMPDIR` afresh, or is not spawned. The real
    `_invoke_leaf_resilient` and `_invoke` run a stand-in builder (a `/bin/sh` script): its
    attempt 1 does something to its `$TMPDIR` and dies before emitting any work, a transient
    death the wrapper retries; its attempt 2, if spawned, records what it finds at `$TMPDIR`,
    then stages the outputs."""

    def setUp(self) -> None:
        super().setUp()
        if not os.access("/bin/sh", os.X_OK):
            self.skipTest("needs /bin/sh for the stand-in builder")

    def _retried(self, dead: str) -> tuple[list[str], str, Path]:
        """One Do whose attempt 1 runs ``dead`` and dies (:meth:`_standin`), retried: what
        attempt 2 found, the Do's stderr and the bundle."""
        seen, d, err, raised = self._standin(dead)
        self.assertIsNone(raised, err)
        self.assertTrue(seen.is_file(), f"its attempt 1 was not retried\n{err}")
        return seen.read_text(encoding="utf-8").splitlines(), err, d

    def _standin(self, dead: str) -> tuple[Path, Path, str, BaseException | None]:
        """One Do whose attempt 1 runs ``dead`` on its own `$TMPDIR` (only when that is
        `<out>/tmp`) and dies. Attempt 2, if spawned, writes what it found to the file
        returned first (``ours`` when its `TMPDIR` is `<out>/tmp`, then that directory's
        entries, or ``missing`` when it is no directory). Then the bundle, the Do's stderr and
        what the Do raised."""
        run = self.tmp / f"standin-{self.n + 1}"
        run.mkdir()
        died, seen, script = run / "died", run / "seen", run / "pdca-test-codex"
        script.write_text(
            "#!/bin/sh\n"
            f"if [ ! -e '{died}' ]; then\n"
            f"  : > '{died}'\n"
            f'  if [ "$TMPDIR" = "$PDCA_DO_OUTPUT/tmp" ]; then {dead}; fi\n'
            "  exit 1\n"
            "fi\n"
            '{ if [ "$TMPDIR" = "$PDCA_DO_OUTPUT/tmp" ]; then echo ours; '
            'else echo "other:$TMPDIR"; fi\n'
            '  if [ -d "$TMPDIR" ] && [ ! -L "$TMPDIR" ]; then ls -A "$TMPDIR"; '
            "else echo missing; fi\n"
            f"}} > '{seen}'\n"
            'mkdir -p "$PDCA_DO_OUTPUT/tests"\n'
            "printf '%s\\n' '--- a/f' '+++ b/f' '@@ staged @@' > \"$PDCA_DO_OUTPUT/patch.diff\"\n"
            "printf '# notes\\n' > \"$PDCA_DO_OUTPUT/build-notes.md\"\n"
            "printf 'def test_x():\\n    assert True\\n' > \"$PDCA_DO_OUTPUT/tests/test_x.py\"\n",
            encoding="utf-8")
        script.chmod(0o755)
        d = self._setup([str(script), "exec", "-s", "workspace-write"])
        err, raised = self._do(d, None)
        self.assertTrue(died.is_file(), f"the stand-in builder never ran\n{err}")
        return seen, d, err, raised

    def test_a_retry_gets_its_tmpdir_afresh(self) -> None:
        for dead in ('printf x > "$TMPDIR/left"',                  # left a file of its own
                     'rmdir "$TMPDIR"',                             # removed it
                     'rmdir "$TMPDIR" && printf x > "$TMPDIR"',     # replaced it with a file
                     # …or with a link to the output directory, which is never followed
                     'rmdir "$TMPDIR" && ln -s "$PDCA_DO_OUTPUT" "$TMPDIR"'):
            with self.subTest(dead=dead):
                seen, err, d = self._retried(dead)
                self.assertEqual(seen, ["ours"], f"the retry found {seen} at its TMPDIR\n{err}")
                self.assertEqual(state.state(d), state.BUILT, err)
                self.assertFalse((d / "tmp").exists(), "TMPDIR was copied into the bundle")
                self.assertEqual(self._unconfined_lines(err), [], err)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0,
                     "root removes an entry whatever its directory's mode")
    def test_no_retry_on_scratch_the_driver_cannot_remove(self) -> None:
        # Attempt 1 leaves in its TMPDIR what the driver, removing it, cannot take out (EACCES).
        # A retry spawned on it would take that attempt's scratch for its own, so none is: Do
        # is refused, with one line naming the TMPDIR and what holds it there. Nothing is
        # copied in, and the output directory that holds the scratch is kept for the report.
        self.addCleanup(_writable, self.tmp)        # runs before setUp's rmtree (LIFO)
        for dead, held in (
                # a file in a directory it took the write bit off: `sub` stays, holding it
                ('mkdir "$TMPDIR/sub" && printf x > "$TMPDIR/sub/left" && chmod 500 '
                 '"$TMPDIR/sub"', '["sub"]'),
                # its TMPDIR itself made unreadable: what it holds cannot even be listed
                ('printf x > "$TMPDIR/left" && chmod 000 "$TMPDIR"', "Permission denied")):
            with self.subTest(dead=dead):
                seen, d, err, raised = self._standin(dead)
                found = seen.read_text(encoding="utf-8").split() if seen.exists() else []
                self.assertFalse(seen.exists(),
                                 f"attempt 2 was spawned, and found {found} there\n{err}")
                self.assertIsInstance(raised, leaves.DoRefused, err)
                outs = sorted(self.base.glob(f"{d.name}-*"))
                self.assertEqual(len(outs), 1, f"no output directory kept for the report\n{err}")
                tmp = outs[0] / "tmp"
                refused = [ln for ln in err.splitlines() if "— Do refused:" in ln]
                self.assertEqual(len(refused), 1, err)
                self.assertIn("TMPDIR", refused[0])
                self.assertIn(f'"{tmp}"', refused[0])
                self.assertIn(held, refused[0])
                self.assertEqual(state.state(d), state.PLANNED, err)
                self.assertFalse((d / "patch.diff").exists(), err)
                self.assertTrue(os.path.lexists(tmp), "the scratch was not kept for the report")


class CodexProfileValidation(unittest.TestCase):
    def test_a_temp_root_override_that_is_no_list_of_strings_is_refused(self) -> None:
        for bad, got in (("-c x=1", "str"), (["-c", 1], "int")):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as ctx:
                    families.resolve("codex", {"codex": {"temp_roots_off_argv": bad}})
                msg = str(ctx.exception)
                self.assertIn("families: [families.codex] temp_roots_off_argv must be a list "
                              "of strings, got", msg)
                self.assertIn(got, msg)

    def test_a_list_of_strings_is_taken(self) -> None:
        prof = families.resolve("codex", {"codex": {"temp_roots_off_argv": ["-c", "a=b"]}})
        self.assertEqual(getattr(prof, "temp_roots_off_argv", None), ("-c", "a=b"))


if __name__ == "__main__":
    unittest.main()
