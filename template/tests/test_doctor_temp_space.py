"""`pdca doctor` looks at the filesystem a run's temporary files go to (issue #1261).

A full temp filesystem fails pip, a gate's `mktemp` and a leaf's own files, each with an error
that reads like the patch's. What is held here: the row measures `$TMPDIR`, else `/tmp`, in
bytes and in inodes; a low value is a WARN, never a failed run; each floor can be turned off;
and a `TMPDIR` the interactive claude leaves have no grant for is named. `make setup` writes
that grant. Offline, stdlib only; the host's real numbers are never read.

Run from the project root: PYTHONPATH=src python -m unittest discover -s tests
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pdca_harness import doctor
from pdca_harness.config import Config

ROOT = Path(__file__).resolve().parents[1]
GIB = 1024 ** 3
SPACE, GRANT = "free temp space", "TMPDIR granted to claude leaves"
_CLAUDE = '[leaves.planner]\nmode = "command"\nfamily = "claude"\nargv = ["claude"]\n'


def _stat(gb: float = 50, inodes: int = 500_000, files: int = 1_000_000) -> SimpleNamespace:
    return SimpleNamespace(f_bavail=int(gb * GIB) // 4096, f_frsize=4096, f_favail=inodes,
                           f_files=files)


@unittest.skipIf(os.name == "nt", "os.statvfs and /tmp are POSIX")
class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "instance"
        (self.root / ".claude").mkdir(parents=True)
        self.temp = self.tmp / "scratch"
        self.temp.mkdir()
        env = {k: v for k, v in os.environ.items()
               if k not in ("TMPDIR", "CLAUDE_CODE_TMPDIR", "PDCA_LEAVES_MODE")}
        env["CLAUDE_CONFIG_DIR"] = str(self.tmp / "user")
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def cfg(self, extra: str = "") -> Config:
        (self.root / "pdca.toml").write_text(
            '[project]\ndefault_branch = "main"\n' + extra, encoding="utf-8")
        return Config.load(self.root)

    def space(self, stat, extra: str = "") -> tuple[str, str] | None:
        with mock.patch.object(doctor.os, "statvfs", return_value=stat):
            return doctor._temp_space(self.cfg(extra))


class TheRowMeasuresWhereTempFilesGo(_Case):

    def test_enough_of_both_is_ok(self) -> None:
        status, hint = self.space(_stat())
        self.assertEqual(status, doctor.OK, hint)
        self.assertIn("50.0 GiB, 500000 inodes free at /tmp", hint)

    def test_few_inodes_warn_though_the_bytes_are_free(self) -> None:
        status, hint = self.space(_stat(inodes=99_999))
        self.assertEqual(status, doctor.WARN)
        self.assertIn("99999 inodes free < 100000", hint)
        self.assertNotIn("GiB free", hint)   # the bytes are not what is low

    def test_few_bytes_warn(self) -> None:
        status, hint = self.space(_stat(gb=1))
        self.assertEqual(status, doctor.WARN)
        self.assertIn("1.0 GiB free < 2 GiB", hint)

    def test_a_filesystem_with_no_inode_limit_is_not_low_on_them(self) -> None:
        status, hint = self.space(_stat(inodes=0, files=0))   # btrfs reports both as 0
        self.assertEqual(status, doctor.OK, hint)
        self.assertIn("no inode limit", hint)

    def test_each_floor_turns_off_alone_and_both_take_the_row(self) -> None:
        no_gb = "[doctor]\nmin_free_tmp_gb = 0\n"
        no_inodes = "[doctor]\nmin_free_tmp_inodes = 0\n"
        self.assertEqual(self.space(_stat(gb=0), no_gb)[0], doctor.OK)
        self.assertEqual(self.space(_stat(gb=0, inodes=5), no_gb)[0], doctor.WARN)
        self.assertEqual(self.space(_stat(inodes=0), no_inodes)[0], doctor.OK)
        self.assertEqual(self.space(_stat(gb=0), no_inodes)[0], doctor.WARN)
        self.assertIsNone(self.space(_stat(gb=0, inodes=0), no_gb + "min_free_tmp_inodes = 0\n"))

    def test_a_floor_that_is_no_number_keeps_its_default(self) -> None:
        cfg = self.cfg('[doctor]\nmin_free_tmp_gb = "lots"\nmin_free_tmp_inodes = inf\n')
        self.assertEqual((cfg.doctor_min_free_tmp_gb, cfg.doctor_min_free_tmp_inodes),
                         (2.0, 100_000))

    def test_tmpdir_is_what_is_measured_and_named(self) -> None:
        os.environ["TMPDIR"] = str(self.temp)
        os.environ["CLAUDE_CODE_TMPDIR"] = "/elsewhere"
        with mock.patch.object(doctor.os, "statvfs", return_value=_stat()) as statvfs:
            _status, hint = doctor._temp_space(self.cfg())
        statvfs.assert_called_once_with(self.temp)
        self.assertIn(f"TMPDIR={self.temp}, CLAUDE_CODE_TMPDIR=/elsewhere", hint)

    def test_a_full_tmp_is_measured_not_the_next_place_python_would_try(self) -> None:
        # With /tmp full, `tempfile.gettempdir()` answers /var/tmp, which has room.
        with mock.patch.object(tempfile, "gettempdir", return_value="/var/tmp"):
            self.assertEqual(doctor._temp_dir(), Path("/tmp"))

    def test_a_tmpdir_that_cannot_be_used_warns(self) -> None:
        os.environ["TMPDIR"] = str(self.tmp / "never-made")
        self.assertEqual(doctor._temp_space(self.cfg())[0], doctor.WARN)
        a_file = self.tmp / "file"
        a_file.write_text("", encoding="utf-8")
        os.environ["TMPDIR"] = str(a_file)
        status, hint = self.space(_stat())
        self.assertEqual(status, doctor.WARN)
        self.assertIn("not a directory this user can write", hint)

    def test_a_relative_tmpdir_warns_even_where_it_exists(self) -> None:
        os.environ["TMPDIR"] = "."
        status, hint = self.space(_stat())
        self.assertEqual(status, doctor.WARN)
        self.assertIn("set an absolute path", hint)

    def test_no_usable_temp_directory_at_all_is_a_row_not_a_crash(self) -> None:
        with mock.patch.object(doctor, "_temp_dir", side_effect=FileNotFoundError("none")):
            status, hint = doctor._temp_space(self.cfg())
        self.assertEqual((status, hint), (doctor.WARN, "could not stat the temp directory: none"))

    def test_tmpfs_is_read_from_the_nearest_mount(self) -> None:
        mounts = self.tmp / "mounts"
        spaced = str(self.temp / "a b")
        (self.temp / "a b").mkdir()
        def at(path: str) -> str:   # as the kernel writes a path there
            return path.replace(" ", "\\040")

        mounts.write_text("/dev/x / ext4 rw 0 0\n"
                          f"tmpfs {at(str(self.temp))} tmpfs rw 0 0\n"
                          f"/dev/y {at(spaced)} ext4 rw 0 0\n"
                          f"tmpfs {at(str(self.temp))}-other tmpfs rw 0 0\n", encoding="utf-8")
        self.assertTrue(doctor._on_tmpfs(self.temp, mounts=mounts))
        self.assertFalse(doctor._on_tmpfs(Path(spaced), mounts=mounts))
        self.assertFalse(doctor._on_tmpfs(self.tmp, mounts=mounts))
        self.assertFalse(doctor._on_tmpfs(self.temp, mounts=self.tmp / "absent"))

    def test_a_low_value_warns_and_does_not_fail_the_run(self) -> None:
        cfg = self.cfg()
        out = io.StringIO()
        with mock.patch.object(doctor, "_temp_space", return_value=(doctor.WARN, "low")), \
                contextlib.redirect_stdout(out):
            rc = doctor.run(cfg)
        row = next(ln for ln in out.getvalue().splitlines() if SPACE in ln)
        self.assertTrue(row.startswith(doctor.WARN), row)
        self.assertNotIn(GRANT, out.getvalue())   # TMPDIR is unset here
        self.assertEqual(rc, 0, out.getvalue())


class ATmpdirNoLeafWasGrantedIsNamed(_Case):

    def settings(self, name: str, *dirs: str, at: Path | None = None) -> None:
        path = (at or self.root / ".claude") / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"permissions": {"additionalDirectories": list(dirs)}}),
                        encoding="utf-8")

    def status(self, extra: str = _CLAUDE) -> str | None:
        found = doctor._temp_grant(self.cfg(extra))
        return found and found[0]

    def test_no_row_without_tmpdir_or_without_a_leaf_that_reads_the_grant(self) -> None:
        self.assertIsNone(self.status())
        os.environ["TMPDIR"] = str(self.temp)
        self.assertIsNone(self.status(""))
        for other in (_CLAUDE.replace("claude", "codex"),
                      _CLAUDE.replace('family = "claude"\n', ""),      # a generic CLI
                      _CLAUDE.replace("planner", "reviewer"),          # has its own policy
                      _CLAUDE.replace("planner", "publisher")):
            with self.subTest(other=other):
                self.assertIsNone(self.status(other))
        for role in ("signoff", "act"):
            with self.subTest(role=role):
                self.assertEqual(self.status(_CLAUDE.replace("planner", role)), doctor.WARN)

    def test_an_ungranted_tmpdir_warns(self) -> None:
        os.environ["TMPDIR"] = str(self.temp)
        self.assertEqual(self.status(), doctor.WARN)
        self.settings("settings.local.json", "/tmp-other", str(self.temp) + "-other")
        self.assertEqual(self.status(), doctor.WARN)

    def test_any_file_the_leaves_read_grants_it(self) -> None:
        os.environ["TMPDIR"] = str(self.temp / "deeper")
        for name, at in (("settings.json", None), ("settings.local.json", None),
                         ("settings.json", self.tmp / "user")):
            with self.subTest(name=name, at=at):
                self.settings(name, str(self.temp), at=at)
                self.assertEqual(self.status(), doctor.OK)
                self.settings(name, at=at)
                self.assertEqual(self.status(), doctor.WARN)

    def test_a_tmpdir_under_the_project_root_needs_no_grant(self) -> None:
        os.environ["TMPDIR"] = str(self.root / "tmp")
        self.assertEqual(self.status(), doctor.OK)

    def test_settings_of_another_shape_grant_nothing(self) -> None:
        os.environ["TMPDIR"] = str(self.temp)
        for text in ("{,}", "[]", '{"permissions": []}', "{}",
                     json.dumps({"permissions": {"additionalDirectories": str(self.temp)}}),
                     json.dumps({"additionalDirectories": [str(self.temp)]})):
            with self.subTest(text=text):
                (self.root / ".claude" / "settings.local.json").write_text(text, encoding="utf-8")
                self.assertEqual(self.status(), doctor.WARN)


@unittest.skipUnless(shutil.which("make") and (ROOT / "Makefile").is_file(), "needs make")
class MakeSetupGrantsTmpdir(_Case):

    def granted(self) -> list[str]:
        # Its last step, the secret guard, fails here (no git): the file is written before it.
        subprocess.run(["make", "-f", str(ROOT / "Makefile"), "setup", f"PYTHON={sys.executable}"],
                       cwd=self.root, capture_output=True, timeout=60, check=False)
        text = (self.root / ".claude" / "settings.local.json").read_text(encoding="utf-8")
        return json.loads(text)["permissions"]["additionalDirectories"]

    def test_with_and_without_tmpdir(self) -> None:
        self.assertEqual(self.granted(), [str(self.tmp), "/tmp"])
        os.environ["TMPDIR"] = str(self.temp)
        self.assertEqual(self.granted(), [str(self.tmp), "/tmp", str(self.temp)])
        self.assertEqual(doctor._temp_grant(self.cfg(_CLAUDE))[0], doctor.OK)


if __name__ == "__main__":
    unittest.main()
