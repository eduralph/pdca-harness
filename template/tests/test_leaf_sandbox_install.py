"""Leaf sandbox on userns-restricted hosts (issue #950) — stdlib unittest, offline, no root.

On Ubuntu >= 24.04 (`kernel.apparmor_restrict_unprivileged_userns = 1`) the stock
/usr/bin/bwrap cannot create the NESTED user namespace Claude Code's seccomp helper needs,
so no sandboxed claude leaf can run a Bash command. The fix has four parts:

  (a)/(b) `scripts/install-leaf-sandbox.sh` — `--print` shows every file it would install;
          without root it refuses and writes nothing; its check runs as `$SUDO_USER`; every
          path, and the kernel's profile, is validated before the first write, and a run that
          fails after it puts the host back as it found it (directory modes and the loaded
          profile included); `--uninstall` unloads the profile first and fails, with nothing
          removed, when it cannot; the apt hook never fails apt, and a copy it can neither
          refresh nor remove loses its grant. An install, an `--uninstall` and the refresh
          hold one lock from their checks through any rollback, so none interleaves with
          another.
  (c)     `leaves._invoke` puts the installer's `sandbox-bin/` first on a claude leaf's PATH
          iff it and its `bwrap` are root-owned, not group/other-writable and not symlinks, it
          holds nothing else, and that `bwrap` is executable and identical to the system one,
          also when the rest of the PATH has no `bwrap`. Only the real `gh` guard shim stays
          ahead of it.
  (d)     `pdca doctor` probes a nested user namespace with the bwrap a leaf resolves, and its
          `bwrap` row agrees with the leaf about whether there is one.
  (e)     `make sandbox-install` / `sandbox-uninstall` run it through sudo; `make install`
          does not.

The installer cells run the REAL script with its six host-path constants pointed into a temp
tree (the shell twin of the `setattr` the launch cells use) and stubs for only what needs root
or a kernel. Ownership is faked by patching `os.stat` for the two sandbox-bin paths (tests
never run as root) and the doctor's probe is faked at `subprocess.run`. Only modules that exist
without the fix are imported; new names are reached with `getattr`, so on a tree without the
fix every cell fails on an ASSERTION rather than an ImportError/AttributeError. Run with:
    cd template && PYTHONPATH=src python -m unittest tests.test_leaf_sandbox_install
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from pdca_harness import doctor, families, guard, leaves, progress
from pdca_harness.config import Config, LeafConfig

_TEMPLATE = Path(__file__).resolve().parents[1]
_SCRIPT = _TEMPLATE / "scripts" / "install-leaf-sandbox.sh"
_MAKEFILE = _TEMPLATE / "Makefile"
_EUID = os.geteuid() if hasattr(os, "geteuid") else -1

_LIB = "/usr/local/lib/pdca-harness"
_COPY = f"{_LIB}/sandbox-bin/bwrap"
_PROFILE = "/etc/apparmor.d/pdca-harness-bwrap"
_APT_HOOK = "/etc/apt/apt.conf.d/99pdca-harness-sandbox-bwrap"
_LOCK = "/run/pdca-harness-leaf-sandbox.lock"
_PROBE_TAIL = ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
               "--unshare-user", "unshare", "--user", "--map-root-user", "true"]
_MISSING = object()

# The installer's host-path constants, one assignment line each in the script.
_HOST = {
    "LIB_DIR": _LIB,
    "APPARMOR_DIR": "/etc/apparmor.d",
    "APT_CONF_DIR": "/etc/apt/apt.conf.d",
    "SYSTEM_BWRAP": "/usr/bin/bwrap",
    "AA_PROFILES": "/sys/kernel/security/apparmor/profiles",
    "LOCK": _LOCK,
}


def _sections(text: str) -> dict[str, str]:
    """`--print` output → {path: body}, split on its `== <path> (…) ==` headers."""
    out: dict[str, str] = {}
    cur = None
    for line in text.splitlines():
        if line.startswith("== ") and line.endswith(" =="):
            cur = line[3:-3].split(" (")[0]
            out[cur] = ""
        elif cur is not None:
            out[cur] += line + "\n"
    return out


def _setattr_for_test(case: unittest.TestCase, obj, name: str, value) -> None:
    """``setattr`` undone at cleanup, also when ``obj`` had no ``name`` (a tree without the fix:
    the cell must then fail on what it asserts, not on the patch)."""
    original = getattr(obj, name, _MISSING)
    setattr(obj, name, value)
    if original is _MISSING:
        case.addCleanup(lambda: delattr(obj, name) if hasattr(obj, name) else None)
    else:
        case.addCleanup(setattr, obj, name, original)


def _write_exe(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o755)


def _patch_path(case: unittest.TestCase, *dirs: Path | str) -> None:
    """This process's ``PATH`` set to ``dirs`` for the cell (what a leaf inherits, and what
    doctor looks on)."""
    p = mock.patch.dict(os.environ, {"PATH": os.pathsep.join(str(d) for d in dirs)})
    p.start()
    case.addCleanup(p.stop)


class _FakeOwner:
    """``os.stat`` that reports ``uid[...]`` as the owner of the sandbox-bin directory, its
    parent and its ``bwrap``, and the truth for everything else. The mode stays real: cells
    chmod the files."""

    def __init__(self, bin_dir: Path) -> None:
        self.paths = {bin_dir.parent: "parent", bin_dir: "dir", bin_dir / "bwrap": "bwrap"}
        self.uid = {"parent": 0, "dir": 0, "bwrap": 0}
        self.real = os.stat

    def also(self, bin_dir: Path) -> None:
        """Fake the same owners for another spelling of the directory (a symlink to it)."""
        self.paths.update({bin_dir: "dir", bin_dir / "bwrap": "bwrap"})

    def __call__(self, path, *args, **kwargs):
        st = self.real(path, *args, **kwargs)
        key = self.paths.get(Path(path)) if isinstance(path, (str, os.PathLike)) else None
        if key is None:
            return st
        fields = list(st[:10])
        fields[4] = self.uid[key]
        return os.stat_result(fields)

    def patch(self, case: unittest.TestCase) -> None:
        p = mock.patch("os.stat", side_effect=self)
        p.start()
        case.addCleanup(p.stop)


# -- (a) installer, print mode ----------------------------------------------------------


@unittest.skipUnless(shutil.which("bash"), "the installer is a bash script")
class InstallerPrint(unittest.TestCase):
    """(a) `--print`: no root, writes nothing, exit 0, every file with its contents."""

    def setUp(self) -> None:
        self.assertTrue(_SCRIPT.is_file(), f"{_SCRIPT} does not exist")
        scratch = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        host = [_LIB, _PROFILE, _APT_HOOK]
        before = {p: os.path.lexists(p) for p in host}
        proc = subprocess.run(["bash", str(_SCRIPT), "--print"], capture_output=True,
                              text=True, timeout=30, env={**os.environ, "TMPDIR": str(scratch)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual({p: os.path.lexists(p) for p in host}, before)
        self.assertEqual(os.listdir(scratch), [], "--print wrote a temp file")
        self.files = _sections(proc.stdout)

    def test_names_the_bwrap_copy(self) -> None:
        self.assertIn(_COPY, self.files)

    def test_names_the_lock_a_run_creates(self) -> None:
        # Not an installed file, but a real run does create it: --print names it too.
        self.assertIn(_LOCK, self.files)

    def test_profile_grants_userns_to_the_copy_and_nothing_else(self) -> None:
        body = self.files.get(_PROFILE)
        self.assertIsNotNone(body, f"no {_PROFILE} in --print")
        self.assertIn(f"profile pdca-harness-bwrap {_COPY} flags=(unconfined)", body)
        inner = body.split("{", 1)[1].rsplit("}", 1)[0]
        rules = [ln.strip() for ln in inner.splitlines()
                 if ln.strip() and not ln.strip().startswith("#")]
        self.assertEqual(rules, ["userns,"], "the profile may grant userns and nothing else")

    def _refresh_script(self) -> str:
        refresh = [p for p, b in self.files.items()
                   if b.startswith("#!") and "cmp -s" in b and _COPY in b]
        self.assertEqual(len(refresh), 1, "exactly one refresh script, with its contents")
        return refresh[0]

    def test_refresh_script_lives_outside_sandbox_bin(self) -> None:
        sandbox_bin = f"{_LIB}/sandbox-bin/"
        self.assertEqual([p for p in self.files if p.startswith(sandbox_bin)], [_COPY],
                         "sandbox-bin/ must hold only bwrap")
        refresh = self._refresh_script()
        self.assertTrue(refresh.startswith(_LIB + "/"), refresh)
        self.assertFalse(refresh.startswith(sandbox_bin), refresh)

    def test_apt_hook_runs_only_the_refresh_script_and_never_fails_apt(self) -> None:
        refresh = self._refresh_script()
        self.assertIn(_APT_HOOK, self.files)
        hooks = [p for p in self.files if p.startswith("/etc/apt/apt.conf.d/")]
        self.assertEqual(hooks, [_APT_HOOK])
        lines = [ln for ln in self.files[_APT_HOOK].splitlines()
                 if ln.strip() and not ln.startswith("//")]
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("DPkg::Post-Invoke"), lines[0])
        command = lines[0].split('"')[1]
        # `|| true`: a refresh that fails must not turn into `E: Problem executing scripts
        # DPkg::Post-Invoke` on every later apt run.
        self.assertEqual(command.replace(refresh, "R"), "test ! -x R || R || true")


# -- (b) installer, refusals and behaviour ----------------------------------------------


@unittest.skipUnless(shutil.which("bash"), "the installer is a bash script")
class InstallerRefusals(unittest.TestCase):
    """(b) refusals as a user, and what the script text pins down."""

    def setUp(self) -> None:
        self.assertTrue(_SCRIPT.is_file(), f"{_SCRIPT} does not exist")
        self.text = _SCRIPT.read_text(encoding="utf-8")

    @unittest.skipIf(_EUID == 0, "the refusal is for a non-root user")
    def test_non_root_install_refuses_naming_sudo_and_writes_nothing(self) -> None:
        paths = [_LIB, _COPY, _PROFILE, _APT_HOOK]
        before = {p: os.path.lexists(p) for p in paths}
        for args in ([], ["--uninstall"]):
            proc = subprocess.run(["bash", str(_SCRIPT), *args], capture_output=True,
                                  text=True, timeout=30)
            self.assertNotEqual(proc.returncode, 0, args)
            self.assertTrue(any("sudo" in ln for ln in proc.stderr.splitlines()), proc.stderr)
        self.assertEqual({p: os.path.lexists(p) for p in paths}, before)

    def test_nested_check_runs_as_the_invoking_user(self) -> None:
        self.assertIn('sudo -u "$SUDO_USER" --', self.text)
        self.assertIn("--unshare-user unshare --user --map-root-user true", self.text)

    def test_the_rollback_is_armed_before_the_first_write(self) -> None:
        trap = re.search(r"^trap \S+ EXIT$", self.text, re.M)
        self.assertIsNotNone(trap, "no EXIT trap")
        self.assertLess(trap.start(), self.text.index("install -d -o root"))

    def test_uninstall_exists(self) -> None:
        self.assertIn("--uninstall)", self.text)


_FAKE_BWRAP = """#!/bin/sh
# Fake bwrap. The installed copy is a byte copy of this file, so the same text decides by $0:
# the copy nests only while the fake kernel has the profile loaded (AppArmor grants it by
# path); the system one nests only when the case says the host is not restricted.
if [ "$0" = "@COPY@" ]; then
  if grep -q '^pdca-harness-bwrap (' "@KERNEL@" && [ "${FAKE_COPY_NESTS:-1}" = 1 ]; then
    exit 0
  fi
elif [ "${FAKE_SYSTEM_NESTS:-0}" = 1 ]; then
  exit 0
fi
echo "unshare: write failed /proc/self/uid_map: Operation not permitted" >&2
exit 1
"""

_STUBS = {
    # need_root asks `id -u`: answer root. Anything else is the real id.
    "id": '#!/bin/sh\nif [ "$*" = -u ]; then echo 0; exit 0; fi\nexec @ID@ "$@"\n',
    # `sudo -u USER -- CMD…`: log USER, run CMD as the test user. With FAKE_PAUSE_ON set to
    # CMD's path, it first marks `paused` and waits for `go` (at most a minute): a run held
    # mid-flight, after its writes, to see what a concurrent run does meanwhile.
    "sudo": ('#!/bin/sh\n[ "$1" = -u ] || { echo "sudo stub: $*" >&2; exit 97; }\n'
             'echo "$2" >> "$FAKE_LOG/sudo-users"\nshift 2\n[ "$1" != -- ] || shift\n'
             'if [ -n "${FAKE_PAUSE_ON:-}" ] && [ "$1" = "$FAKE_PAUSE_ON" ]; then\n'
             '  : > "$FAKE_LOG/paused"\n  i=0\n'
             '  while [ ! -e "$FAKE_LOG/go" ] && [ "$i" -lt 1200 ]; do\n'
             '    sleep 0.05; i=$((i + 1))\n  done\nfi\n'
             'exec "$@"\n'),
    # A user cannot give files to root: drop -o/-g, the rest is the real install.
    # FAKE_INSTALL_FAIL=1 fails every call (the first write failing).
    "install": ('#!/usr/bin/env bash\n'
                '[ "${FAKE_INSTALL_FAIL:-0}" != 1 ] || { echo "install stub: failed" >&2; '
                'exit 1; }\nargs=()\nwhile [ $# -gt 0 ]; do\n'
                '  case "$1" in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac\n'
                'done\nexec @INSTALL@ "${args[@]}"\n'),
    "chown": "#!/bin/sh\nexit 0\n",
    "unshare": "#!/bin/sh\nexit 1\n",  # only has to exist: the fake bwrap never runs it
    # -r [FILE] loads, -R [FILE] unloads (stdin without FILE), on the fake kernel's list.
    # FAKE_AA_LOAD_RC / FAKE_AA_REMOVE_RC fail the call and leave the list as it was.
    "apparmor_parser": (
        '#!/usr/bin/env bash\nop="$1"; shift\ntext="$(cat "${1:-/dev/stdin}")"\n'
        "name=\"$(printf '%s\\n' \"$text\" | sed -n 's/^profile \\([^ ]*\\) .*/\\1/p')\"\n"
        'echo "$op $name" >> "$FAKE_LOG/apparmor_parser"\n'
        'case "$op" in -r) rc="${FAKE_AA_LOAD_RC:-0}" ;; -R) rc="${FAKE_AA_REMOVE_RC:-0}" ;;'
        ' *) exit 97 ;; esac\n'
        '[ "$rc" = 0 ] || { echo "apparmor_parser stub: $op failed" >&2; exit "$rc"; }\n'
        'grep -v "^$name (" "$FAKE_KERNEL" > "$FAKE_KERNEL.new" || true\n'
        '[ "$op" = -R ] || echo "$name (unconfined)" >> "$FAKE_KERNEL.new"\n'
        'mv -f "$FAKE_KERNEL.new" "$FAKE_KERNEL"\n'
        "[ \"$op\" = -R ] || printf '%s\\n' \"$text\" > \"$FAKE_LOG/loaded-profile\"\n"),
}


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"),
                     "the installer is for Linux (AppArmor) hosts")
class InstallerBehaviour(unittest.TestCase):
    """(b) what the REAL script does, its six host paths pointed into a temp tree and run as
    the test user. Stubs stand in only for what needs root or a kernel: `id -u` answers 0,
    `sudo -u U --` runs the command (logging U), `install` drops `-o/-g`, `chown` is a no-op,
    `apparmor_parser` loads and unloads on a fake loaded-profile list. The fake host is compared
    whole before and after, the fake kernel's list included. The lock file is kept beside it,
    not in it: the script keeps that file until the next boot on purpose. The lock cells run a
    second copy of the script (or the refresh it installed) while one is held mid-flight."""

    def setUp(self) -> None:
        self.assertTrue(_SCRIPT.is_file(), f"{_SCRIPT} does not exist")
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(self._rmtree, tmp)
        self.root = tmp / "root"
        self.lib = self.root / "usr/local/lib/pdca-harness"
        self.bin = self.lib / "sandbox-bin"
        self.copy = self.bin / "bwrap"
        self.refresh = self.lib / "refresh-sandbox-bwrap"
        self.profile = self.root / "etc/apparmor.d/pdca-harness-bwrap"
        self.hook = self.root / "etc/apt/apt.conf.d/99pdca-harness-sandbox-bwrap"
        self.system_bwrap = self.root / "usr/bin/bwrap"
        self.kernel = self.root / "sys/apparmor/profiles"
        self.lock = tmp / "run" / "pdca-harness-leaf-sandbox.lock"
        places = {"LIB_DIR": self.lib, "APPARMOR_DIR": self.profile.parent,
                  "APT_CONF_DIR": self.hook.parent, "SYSTEM_BWRAP": self.system_bwrap,
                  "AA_PROFILES": self.kernel, "LOCK": self.lock}
        for d in (self.lib.parent, self.profile.parent, self.hook.parent,
                  self.system_bwrap.parent, self.kernel.parent, self.lock.parent):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(self.lock.parent, 0o755)  # like /run: only its owner writes (umask may be 002)
        self.kernel.write_text("", encoding="utf-8")
        _write_exe(self.system_bwrap, _FAKE_BWRAP.replace("@COPY@", str(self.copy))
                   .replace("@KERNEL@", str(self.kernel)))
        text = _SCRIPT.read_text(encoding="utf-8")
        for name, host in _HOST.items():
            text, n = re.subn(rf"^{name}={re.escape(host)}(?=\s|$)",
                              lambda _m, n=name, v=places[name]: f"{n}={v}", text, flags=re.M)
            self.assertEqual(n, 1, f"the script has no `{name}={host}` line to relocate")
        self.script_text = text
        self.script = tmp / "install-leaf-sandbox.sh"
        self.script.write_text(text, encoding="utf-8")
        real = {"@ID@": shutil.which("id"), "@INSTALL@": shutil.which("install")}
        if not all(real.values()):
            self.skipTest("needs coreutils' id and install")
        stubs = tmp / "stubs"
        stubs.mkdir()
        for name, body in _STUBS.items():
            for token, path in real.items():
                body = body.replace(token, path)
            _write_exe(stubs / name, body)
        self.log = tmp / "log"
        self.log.mkdir()
        self.tmpdir = tmp / "t"
        self.tmpdir.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("FAKE_")}
        self.env.update(PATH=f"{stubs}{os.pathsep}{os.environ.get('PATH', '')}",
                        SUDO_USER="leafuser", FAKE_LOG=str(self.log),
                        FAKE_KERNEL=str(self.kernel), TMPDIR=str(self.tmpdir))
        self.stubs = stubs

    def _rmtree(self, tmp: Path) -> None:
        for d in (self.lib, self.bin):
            if d.is_dir() and not d.is_symlink():
                os.chmod(d, 0o755)  # a cell may have made it read-only
        shutil.rmtree(tmp, ignore_errors=True)

    def _env_with(self, **env) -> dict:
        e = dict(self.env)
        for k, v in env.items():
            if v is None:
                e.pop(k, None)
            else:
                e[k] = str(v)
        return e

    def _run(self, *args: str, script: Path | None = None, **env) -> subprocess.CompletedProcess:
        proc = subprocess.run(["bash", str(script or self.script), *args], capture_output=True,
                              text=True, env=self._env_with(**env), timeout=60)
        self.assertEqual(os.listdir(self.tmpdir), [], "the script left temp files behind")
        return proc

    def _variant(self, name: str, value: str) -> Path:
        """A copy of the relocated script with one more constant set (``LOCK_WAIT``)."""
        text, n = re.subn(rf"^{name}=\S+", f"{name}={value}", self.script_text, flags=re.M)
        self.assertEqual(n, 1, f"the script has no `{name}=` line")
        path = self.script.with_name(f"install-{name}-{value}.sh")
        path.write_text(text, encoding="utf-8")
        return path

    def _start(self, argv: list[str], **env) -> subprocess.Popen:
        """``argv`` started in the background, reaped at cleanup whatever the cell did."""
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=self._env_with(**env))
        self.addCleanup(self._reap, proc)
        return proc

    def _reap(self, proc: subprocess.Popen) -> None:
        (self.log / "go").touch()  # a run the sudo stub holds lets go
        if proc.returncode is None:
            try:
                proc.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()

    def _finish(self, proc: subprocess.Popen) -> tuple[int, str, str]:
        out, err = proc.communicate(timeout=120)
        return proc.returncode, out, err

    def _wait_for(self, marker: Path, proc: subprocess.Popen) -> None:
        deadline = time.monotonic() + 60
        while not marker.exists():
            if proc.poll() is not None:
                rc, out, err = self._finish(proc)
                self.fail(f"the run ended (rc {rc}) before it reached {marker.name}: {out}{err}")
            self.assertLess(time.monotonic(), deadline, f"no {marker.name} within 60s")
            time.sleep(0.02)

    @contextlib.contextmanager
    def _lock_held(self):
        """The script's lock (a ``flock`` on its ``LOCK`` file), held by this process for the
        ``with`` block, as another run of the script would hold it."""
        import fcntl  # this class runs on Linux only
        fd = os.open(self.lock, os.O_RDONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _install(self) -> None:
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for f in self.log.iterdir():
            f.unlink()

    def _tree(self) -> dict:
        """The fake host: every path under the temp root → (mode, bytes) for a file, its target
        for a link, its mode for a directory. The fake kernel's profile list is one of them."""
        out: dict = {}
        for p in sorted(self.root.rglob("*")):
            key = p.relative_to(self.root).as_posix()
            if p.is_symlink():
                out[key] = ("link", os.readlink(p))
            elif p.is_dir():
                out[key] = ("dir", stat.S_IMODE(p.stat().st_mode))
            else:
                out[key] = (stat.S_IMODE(p.stat().st_mode), p.read_bytes())
        return out

    def _logged(self, name: str) -> list[str]:
        f = self.log / name
        return f.read_text(encoding="utf-8").splitlines() if f.exists() else []

    def _loaded(self) -> bool:
        return "pdca-harness-bwrap (" in self.kernel.read_text(encoding="utf-8")

    def _hook_command(self) -> str:
        m = re.search(r'DPkg::Post-Invoke \{ "([^"]*)"; \};', self.hook.read_text("utf-8"))
        self.assertIsNotNone(m, "no DPkg::Post-Invoke command in the installed hook")
        return m.group(1)

    def _run_hook(self) -> subprocess.CompletedProcess:
        """The hook's command as apt runs it: `sh -c`, its exit status apt's verdict."""
        return subprocess.run(["sh", "-c", self._hook_command()], capture_output=True,
                              text=True, env=self.env, timeout=30)

    def _leaf_rule_trusts_the_copy(self) -> bool:
        """Does the REAL leaf rule (``leaves.sandbox_bin_dir``) take THIS fake host's copy?
        Its two constants point here, and the owner is faked to root, as the real install
        sets it."""
        _setattr_for_test(self, leaves, "SANDBOX_BIN_DIR", self.bin)
        _setattr_for_test(self, leaves, "SYSTEM_BWRAP", self.system_bwrap)
        if not hasattr(self, "_owner"):
            self._owner = _FakeOwner(self.bin)
            self._owner.patch(self)
        rule = getattr(leaves, "sandbox_bin_dir", None)
        return rule is not None and rule() == self.bin

    # --- install ---------------------------------------------------------------------

    def test_install_on_a_restricted_host(self) -> None:
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(os.listdir(self.bin), ["bwrap"])
        self.assertEqual(self.copy.read_bytes(), self.system_bwrap.read_bytes())
        self.assertEqual(stat.S_IMODE(self.copy.stat().st_mode), 0o755)
        self.assertIn(f"profile pdca-harness-bwrap {self.copy} flags=(unconfined)",
                      self.profile.read_text(encoding="utf-8"))
        self.assertTrue(self.refresh.is_file() and self.hook.is_file())
        self.assertTrue(self._loaded(), "the profile is not loaded")
        # Both nested checks (the system bwrap, then the copy) ran as the invoking user.
        self.assertEqual(self._logged("sudo-users"), ["leafuser", "leafuser"])
        # What the installer leaves is what the leaf rule takes.
        self.assertTrue(self._leaf_rule_trusts_the_copy(), "the leaf rule refuses the install")

    def test_a_host_that_already_nests_gets_nothing(self) -> None:
        before = self._tree()
        proc = self._run(FAKE_SYSTEM_NESTS=1)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("not needed", proc.stdout)
        self.assertEqual(self._tree(), before)

    def test_a_failed_check_removes_everything_and_shows_why(self) -> None:
        before = self._tree()
        proc = self._run(FAKE_COPY_NESTS=0)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("uid_map", proc.stderr, "stderr must show the check's own output")
        self.assertEqual(self._tree(), before, "a failed install must leave nothing behind")
        self.assertEqual(self._logged("apparmor_parser"),
                         ["-r pdca-harness-bwrap", "-R pdca-harness-bwrap"])

    def test_a_rerun_is_idempotent(self) -> None:
        self._install()
        files = (self.copy, self.refresh, self.profile, self.hook)
        stamps = {f: f.stat().st_mtime_ns for f in files}
        before = self._tree()
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self._tree(), before)
        self.assertEqual({f: f.stat().st_mtime_ns for f in files}, stamps,
                         "a re-run rewrote an identical file")

    # --- a failed re-run keeps what was there (round-1 and round-2 findings, T5) -----

    def test_a_failed_first_write_keeps_the_earlier_install(self) -> None:
        self._install()
        before = self._tree()
        proc = self._run(FAKE_INSTALL_FAIL=1)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self._tree(), before, "a failed re-run took the earlier install down")
        self.assertTrue(self._loaded())
        # This run loaded nothing, so putting the host back touched no kernel state either.
        self.assertEqual(self._logged("apparmor_parser"), [])

    def test_a_failed_reinstall_restores_what_it_replaced(self) -> None:
        # An earlier install by another version: other profile text and a stale copy. The run
        # replaces both, its check then fails, and both come back, the earlier profile loaded.
        self._install()
        earlier = self.profile.read_text(encoding="utf-8").replace(
            "userns,", "userns,\n  # an earlier version")
        self.profile.write_text(earlier, encoding="utf-8")
        self.copy.write_bytes(self.system_bwrap.read_bytes() + b"# stale\n")
        before = self._tree()
        proc = self._run(FAKE_COPY_NESTS=0)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self._tree(), before)
        self.assertTrue(self._loaded())
        self.assertEqual((self.log / "loaded-profile").read_text(encoding="utf-8"), earlier,
                         "the kernel must get the earlier profile back")

    def test_a_failed_reinstall_keeps_the_directory_modes(self) -> None:
        # Round-2 finding: safe 0750 directories came back 0755 from a failed reinstall while
        # the script said it had put the host back.
        self._install()
        os.chmod(self.bin, 0o750)
        os.chmod(self.lib, 0o750)
        before = self._tree()
        proc = self._run(FAKE_COPY_NESTS=0)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("the host is back as this run found it", proc.stderr)
        self.assertEqual(self._tree(), before, "the directory modes were not put back")

    def test_a_loaded_profile_without_its_file_is_refused_before_any_write(self) -> None:
        # Round-2 finding: loaded in the kernel, its file gone. A failed run replaced the loaded
        # profile and could not put it back, yet said it had. Now nothing is written at all,
        # whether the check would pass or not, and --uninstall clears that state.
        self.kernel.write_text("pdca-harness-bwrap (unconfined)\n", encoding="utf-8")
        before = self._tree()
        for env in ({}, {"FAKE_COPY_NESTS": 0}):
            with self.subTest(**env):
                proc = self._run(**env)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(f"{self.profile} is gone", proc.stderr)
                self.assertIn("--uninstall", proc.stderr)
                self.assertEqual(self._tree(), before)
                self.assertEqual(self._logged("apparmor_parser"), [], "it loaded a profile")
        proc = self._run("--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._loaded())
        self._install()

    def test_a_profile_that_will_not_load_leaves_the_host_as_it_was(self) -> None:
        before = self._tree()
        proc = self._run(FAKE_AA_LOAD_RC=1)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self._tree(), before)

    # --- validated before the first write (round-1 finding C5) -----------------------

    def _existing_bin(self, *, bin_mode: int = 0o755) -> None:
        self.bin.mkdir(parents=True)
        os.chmod(self.lib, 0o755)
        os.chmod(self.bin, bin_mode)

    def _assert_refused_untouched(self, before: dict, *needles: str) -> None:
        proc = self._run()
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        for needle in needles:
            self.assertIn(needle, proc.stderr)
        self.assertEqual(self._tree(), before)
        self.assertEqual(self._logged("apparmor_parser"), [], "it loaded a profile anyway")

    def test_a_sandbox_bin_holding_anything_else_is_refused(self) -> None:
        self._existing_bin()
        _write_exe(self.bin / "ls", "#!/bin/sh\n")
        self._assert_refused_untouched(self._tree(), "must hold only bwrap", "ls")

    def test_a_writable_or_linked_directory_is_refused(self) -> None:
        cases = {
            "sandbox-bin group-writable": lambda: self._existing_bin(bin_mode=0o775),
            "sandbox-bin other-writable": lambda: self._existing_bin(bin_mode=0o757),
            "lib dir group-writable": lambda: (self.lib.mkdir(), os.chmod(self.lib, 0o775)),
            "sandbox-bin a symlink": lambda: (self.lib.mkdir(), os.chmod(self.lib, 0o755),
                                              self.bin.symlink_to(self.root / "usr/bin")),
            "the copy a symlink": lambda: (self._existing_bin(),
                                           self.copy.symlink_to(self.system_bwrap)),
        }
        for name, make in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.lib, ignore_errors=True)
                make()
                self._assert_refused_untouched(self._tree())

    def test_a_missing_parent_directory_is_refused(self) -> None:
        # `install -d` would create it, and a rollback would then leave it behind.
        self.lib.parent.rmdir()
        self._assert_refused_untouched(self._tree(), "does not exist")

    def test_refusals_before_the_first_write(self) -> None:
        before = self._tree()
        for name, env, needle in (("no SUDO_USER", {"SUDO_USER": None}, "sudo"),
                                  ("SUDO_USER is root", {"SUDO_USER": "root"}, "sudo")):
            with self.subTest(name):
                proc = self._run(**env)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)
                self.assertIn(needle, proc.stderr)
                self.assertEqual(self._tree(), before)
        self.system_bwrap.unlink()
        before = self._tree()
        proc = self._run()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("bubblewrap", proc.stderr)
        self.assertEqual(self._tree(), before)

    def test_no_apparmor_parser_is_refused_naming_the_package(self) -> None:
        (self.stubs / "apparmor_parser").unlink()
        tools = ("bash", "sh", "cat", "cmp", "cp", "find", "grep", "ls", "mktemp", "mv",
                 "rm", "rmdir", "sed", "tr", "chmod", "env", "stat")
        dirs = {str(Path(shutil.which(t)).parent) for t in tools if shutil.which(t)}
        if any((Path(d) / "apparmor_parser").exists() for d in dirs) or len(dirs) == 0:
            self.skipTest("cannot build a PATH without apparmor_parser on this host")
        before = self._tree()
        proc = self._run(PATH=os.pathsep.join([str(self.stubs), *sorted(dirs)]))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("sudo apt install apparmor", proc.stderr)
        self.assertEqual(self._tree(), before)

    # --- uninstall (round-1 finding T5) ----------------------------------------------

    def test_uninstall_unloads_and_removes_everything(self) -> None:
        pristine = self._tree()
        self._install()
        proc = self._run("--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._tree(), pristine)
        self.assertFalse(self._loaded())

    def test_an_uninstall_that_cannot_unload_fails_and_removes_nothing(self) -> None:
        self._install()
        before = self._tree()
        proc = self._run("--uninstall", FAKE_AA_REMOVE_RC=43)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("nothing was removed", proc.stderr)
        self.assertNotIn("removed:", proc.stdout, "it claimed success")
        self.assertEqual(self._tree(), before)
        self.assertTrue(self._loaded())

    # --- one run at a time, rollback included (round-3 finding T5) ---------------------

    def test_an_uninstall_during_a_failing_reinstall_waits_for_its_rollback(self) -> None:
        """Round-3 finding (T5): a reinstall, held after its writes, failed after a concurrent
        --uninstall had finished. Its rollback then put the profile and the apt hook back, but
        not the copy or the refresh script. Now the uninstall waits until the reinstall has
        rolled back and exited, then removes everything."""
        pristine = self._tree()
        self._install()
        before = self._tree()
        reinstall = self._start(["bash", str(self.script)], FAKE_COPY_NESTS=0,
                                FAKE_PAUSE_ON=self.copy)
        self._wait_for(self.log / "paused", reinstall)  # past its writes, at its last check
        uninstall = self._start(["bash", str(self.script), "--uninstall"])
        time.sleep(0.5)
        self.assertIsNone(uninstall.poll(), "the uninstall did not wait for the reinstall")
        self.assertEqual(self._tree(), before, "the uninstall changed the host mid-reinstall")
        (self.log / "go").touch()
        rc, out, err = self._finish(reinstall)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("the host is back as this run found it", err)
        rc, out, err = self._finish(uninstall)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("removed:", out)
        self.assertEqual(self._tree(), pristine, "part of the install survived the uninstall")
        self.assertFalse(self._loaded())
        self.assertEqual(os.listdir(self.tmpdir), [], "a run left temp files behind")

    def test_only_its_owner_can_open_the_lock(self) -> None:
        # flock needs no write access: anyone who could open the lock file could hold it, and
        # so stall every install and every apt refresh. It is 0600 (root's, on a real host).
        self._install()
        self.assertEqual(stat.S_IMODE(self.lock.stat().st_mode), 0o600)

    def test_a_lock_another_user_could_hold_is_refused(self) -> None:
        other = self.lock.parent / "elsewhere"
        cases = {
            "lock readable by others": lambda: (self.lock.write_text(""),
                                                os.chmod(self.lock, 0o644)),
            "lock a symlink": lambda: (other.write_text(""), os.chmod(other, 0o600),
                                       self.lock.symlink_to(other)),
            "lock directory group-writable": lambda: os.chmod(self.lock.parent, 0o775),
        }
        for name, make in cases.items():
            with self.subTest(name):
                for p in (self.lock, other):
                    if p.is_symlink() or p.exists():
                        p.unlink()
                os.chmod(self.lock.parent, 0o755)
                make()
                self._assert_refused_untouched(self._tree(), str(self.lock))

    def test_a_run_that_cannot_take_the_lock_changes_nothing(self) -> None:
        """Another run holds the lock for longer than LOCK_WAIT: an install or an --uninstall
        gives up before it reads or writes anything it would change."""
        self._install()
        before = self._tree()
        script = self._variant("LOCK_WAIT", "1")
        with self._lock_held():
            for args in ((), ("--uninstall",)):
                with self.subTest(args=args):
                    proc = self._run(*args, script=script)
                    self.assertNotEqual(proc.returncode, 0, proc.stdout)
                    self.assertIn("nothing was changed", proc.stderr)
                    self.assertEqual(self._tree(), before)
                    self.assertEqual(self._logged("apparmor_parser"), [], "it touched the kernel")

    def test_the_refresh_waits_for_the_lock(self) -> None:
        """apt can run the refresh while an install or an --uninstall runs: the refresh waits
        for the lock, and refreshes after it."""
        self._install()
        self.system_bwrap.write_bytes(self.system_bwrap.read_bytes() + b"# upgraded\n")
        stale = self.copy.read_bytes()
        with self._lock_held():
            hook = self._start(["sh", "-c", self._hook_command()])
            time.sleep(0.5)
            self.assertIsNone(hook.poll(), "the refresh did not wait for the lock")
            self.assertEqual(self.copy.read_bytes(), stale, "the refresh ran under another run")
        rc, _, err = self._finish(hook)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.copy.read_bytes(), self.system_bwrap.read_bytes())
        self.assertTrue(self._leaf_rule_trusts_the_copy(), "the refreshed copy is refused")

    def test_a_refresh_that_cannot_take_the_lock_does_not_fail_apt(self) -> None:
        proc = self._run(script=self._variant("LOCK_WAIT", "1"))  # its refresh waits 1s
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.system_bwrap.write_bytes(self.system_bwrap.read_bytes() + b"# upgraded\n")
        stale = self.copy.read_bytes()
        with self._lock_held():
            hook = self._run_hook()
        self.assertEqual(hook.returncode, 0, "a refresh that found the lock held failed apt")
        self.assertIn(f"could not take {self.lock}", hook.stderr)
        self.assertEqual(self.copy.read_bytes(), stale)
        self.assertFalse(self._leaf_rule_trusts_the_copy(), "the leaf rule takes a stale copy")

    # --- the apt hook (round-1 advisory: never fail apt; round-2 T5: no stale grant) ---

    def test_the_hook_refreshes_an_upgraded_bwrap(self) -> None:
        self._install()
        self.system_bwrap.write_bytes(self.system_bwrap.read_bytes() + b"# upgraded\n")
        proc = self._run_hook()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.copy.read_bytes(), self.system_bwrap.read_bytes())
        self.assertEqual(os.listdir(self.bin), ["bwrap"])
        self.assertFalse((self.lib / ".bwrap.new").exists())
        self.assertTrue(self._loaded())
        self.assertTrue(self._leaf_rule_trusts_the_copy(), "the refreshed copy is refused")

    @unittest.skipIf(_EUID == 0, "root writes through a read-only mode")
    def test_a_refresh_that_fails_removes_the_copy_but_not_apt(self) -> None:
        self._install()
        self.system_bwrap.write_bytes(self.system_bwrap.read_bytes() + b"# upgraded\n")
        os.chmod(self.lib, 0o555)  # the staging write fails, as on a full or read-only disk
        proc = self._run_hook()
        self.assertEqual(proc.returncode, 0, "a failed refresh must not fail apt")
        self.assertIn("could not refresh", proc.stderr)
        self.assertFalse(self.copy.exists(), "a stale copy kept its userns grant")
        direct = subprocess.run([str(self.refresh)], capture_output=True, text=True,
                                env=self.env, timeout=30)
        self.assertNotEqual(direct.returncode, 0, "the refresh itself must report the failure")

    def _assert_a_copy_that_stays_loses_its_grant(self, change) -> None:
        """Round-2 finding (T5): with the copy neither replaceable nor removable, the old
        binary stayed, its profile stayed loaded, the leaf rule still took it and a probe of
        it passed. Now the refresh withdraws the grant, and the leaf rule refuses the copy."""
        self._install()
        self.assertTrue(self._leaf_rule_trusts_the_copy(), "the baseline install")
        stale = self.copy.read_bytes()
        change()
        os.chmod(self.bin, 0o555)  # no rename into sandbox-bin/, and no unlink in it
        proc = self._run_hook()
        self.assertEqual(proc.returncode, 0, "a failed refresh must not fail apt")
        self.assertIn("withdrawing its AppArmor grant", proc.stderr)
        self.assertEqual(self.copy.read_bytes(), stale, "the fixture let the copy change")
        self.assertFalse(self._loaded(), "the stale copy kept its userns grant")
        self.assertFalse(self.profile.exists(), "the grant would come back at the next boot")
        self.assertFalse(self._leaf_rule_trusts_the_copy(), "the leaf rule takes a stale copy")
        self.assertEqual(self._run_hook().returncode, 0, "a second failed refresh fails apt")

    @unittest.skipIf(_EUID == 0, "root writes through a read-only mode")
    def test_an_upgrade_the_refresh_can_neither_apply_nor_undo_withdraws_the_grant(self) -> None:
        self._assert_a_copy_that_stays_loses_its_grant(
            lambda: self.system_bwrap.write_bytes(self.system_bwrap.read_bytes() + b"# up\n"))

    @unittest.skipIf(_EUID == 0, "root writes through a read-only mode")
    def test_a_removal_that_leaves_the_copy_behind_withdraws_the_grant(self) -> None:
        self._assert_a_copy_that_stays_loses_its_grant(self.system_bwrap.unlink)

    def test_removing_bubblewrap_takes_the_copy_with_it(self) -> None:
        self._install()
        self.system_bwrap.unlink()
        for _ in range(2):
            proc = self._run_hook()
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.copy.exists())


# -- (c) launch ---------------------------------------------------------------------


class _Completed:
    returncode = 0


class _StubSubprocess:
    """`leaves.subprocess` with only ``run`` replaced (the interactive spawn)."""

    def __init__(self, run) -> None:
        self.run = run

    def __getattr__(self, name: str):
        return getattr(subprocess, name)


def _leaf_spawn_env(workdir: Path, family: str = "claude", *, interactive: bool = False,
                    env: dict | None = None, drop_env: tuple[str, ...] = ()):
    """The ``env`` the REAL ``leaves._invoke`` hands its spawn; only the spawn is stubbed."""
    seen: list = []

    def fake_run(argv, **kw):
        seen.append(kw.get("env", _MISSING))
        return _Completed()

    def fake_heartbeat(argv, **kw):
        seen.append(kw.get("env", _MISSING))
        return 0, "", True

    leaf = LeafConfig(mode="command", family=family, argv=["fake-cli", "-p"],
                      interactive=interactive)
    with mock.patch.object(leaves, "subprocess", _StubSubprocess(fake_run)), \
            mock.patch.object(progress, "run_with_heartbeat", fake_heartbeat):
        leaves._invoke(leaf, workdir, "PROMPT", env=env, drop_env=drop_env)
    assert len(seen) == 1, f"{len(seen)} spawns"  # never the envs: they hold tokens
    return seen[0]


def _leaf_bwrap(run_env) -> str | None:
    """The ``bwrap`` a spawn given ``run_env`` finds: looked up on its ``PATH``, or on this
    process's own when it inherits (``run_env`` None)."""
    path = (os.environ if run_env is None else run_env).get("PATH", "")
    return shutil.which("bwrap", path=path)


def _shown(run_env) -> str:
    """What a failure message may say about a spawn env: its PATH, never the whole mapping
    (a copy of this process's environment, credentials included, would land in a CI log)."""
    return f"PATH={run_env.get('PATH')!r}" if isinstance(run_env, dict) else repr(run_env)


_BWRAP_TEXT = "#!/bin/sh\nexit 0\n"


def _make_layout(parent: Path) -> tuple[Path, Path]:
    """A stand-in system ``bwrap`` in ``parent/usr-bin``, and the installer's layout beside it:
    ``parent/sandbox-bin`` (0755) holding only an identical, executable ``bwrap``. Point
    ``leaves.SYSTEM_BWRAP`` and ``leaves.SANDBOX_BIN_DIR`` at them."""
    sys_bin = parent / "usr-bin"
    sys_bin.mkdir()
    _write_exe(sys_bin / "bwrap", _BWRAP_TEXT)
    d = parent / "sandbox-bin"
    d.mkdir()
    os.chmod(d, 0o755)
    _write_exe(d / "bwrap", _BWRAP_TEXT)
    return sys_bin, d


class LaunchPath(unittest.TestCase):
    """(c) the PATH rule, through the real ``leaves._invoke``."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.sys_bin, self.bin = _make_layout(self.tmp)
        _setattr_for_test(self, leaves, "SANDBOX_BIN_DIR", self.bin)
        _setattr_for_test(self, leaves, "SYSTEM_BWRAP", self.sys_bin / "bwrap")
        self.owner = _FakeOwner(self.bin)
        self.owner.patch(self)
        # The inherited PATH has a bwrap for the copy to stand in for, on any host.
        _patch_path(self, self.sys_bin, *os.environ.get("PATH", "").split(os.pathsep))
        # The PATH rule alone decides here. The guard hook's Python (#957) is already in the
        # inherited environment, so that rule keeps the env as given on a host with or
        # without bashwalker; tests/test_guard_parser.py tests that rule, None kept included.
        guard_python = mock.patch.dict(os.environ, {"PDCA_GUARD_PYTHON": sys.executable})
        guard_python.start()
        self.addCleanup(guard_python.stop)

    def _env(self, family: str = "claude", **kw):
        return _leaf_spawn_env(self.tmp, family, **kw)

    def _path(self, run_env) -> list[str]:
        self.assertIsInstance(run_env, dict, "the spawn got no env of its own")
        return run_env["PATH"].split(os.pathsep)

    def _assert_inherits(self, run_env, why: str = "run_env must stay None") -> None:
        """``run_env`` is None: the spawn inherits this process's env, byte-identical."""
        self.assertTrue(run_env is None, f"{why}; got {_shown(run_env)}")

    def test_claude_family_is_the_one_the_rule_applies_to(self) -> None:
        self.assertTrue(families.resolve("claude", None).settings_scope_argv)
        self.assertFalse(families.resolve("codex", None).settings_scope_argv)
        self.assertFalse(families.resolve("generic", None).settings_scope_argv)

    def test_trusted_copy_goes_first_headless_and_interactive(self) -> None:
        rest = [p for p in os.environ["PATH"].split(os.pathsep) if p != str(self.bin)]
        for interactive in (False, True):
            with self.subTest(interactive=interactive):
                run_env = self._env(interactive=interactive)
                path = self._path(run_env)
                self.assertEqual(path[0], str(self.bin))
                self.assertEqual(path[1:], rest)
                self.assertEqual(_leaf_bwrap(run_env), str(self.bin / "bwrap"))

    def test_an_overlay_is_kept_and_not_mutated(self) -> None:
        given = {"PATH": f"/opt/x{os.pathsep}{self.sys_bin}", "FOO": "1"}
        snapshot = dict(given)
        run_env = self._env(env=given)
        self.assertEqual(self._path(run_env), [str(self.bin), "/opt/x", str(self.sys_bin)])
        self.assertEqual(run_env["FOO"], "1")
        self.assertEqual(given, snapshot)

    def test_untrusted_copy_changes_nothing(self) -> None:
        bwrap = self.bin / "bwrap"
        system = self.sys_bin / "bwrap"
        link = self.tmp / "sandbox-bin-link"
        link.symlink_to(self.bin)
        self.owner.also(link)

        def owned_by(key: str, uid: int):
            return lambda: self.owner.uid.__setitem__(key, uid)

        def extra(name: str):
            return lambda: _write_exe(self.bin / name, "#!/bin/sh\n")

        def copy_as_link():
            bwrap.unlink()
            bwrap.symlink_to(system)

        parent = self.bin.parent
        above = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, above, ignore_errors=True)
        (above / "lib").symlink_to(parent)
        self.owner.paths.update({above / "lib": "parent", above / "lib" / "sandbox-bin": "dir",
                                 above / "lib" / "sandbox-bin" / "bwrap": "bwrap"})

        cases = {
            # #1079: who can write the parent can swap the whole directory for another
            "parent user-owned": owned_by("parent", 1000),
            "parent group-writable": lambda: os.chmod(parent, 0o775),
            "parent other-writable": lambda: os.chmod(parent, 0o757),
            "parent is a symlink": lambda: _setattr_for_test(
                self, leaves, "SANDBOX_BIN_DIR", above / "lib" / "sandbox-bin"),
            "dir user-owned": owned_by("dir", 1000),
            "dir group-writable": lambda: os.chmod(self.bin, 0o775),
            "dir other-writable": lambda: os.chmod(self.bin, 0o757),
            "bwrap user-owned": owned_by("bwrap", 1000),
            "bwrap group-writable": lambda: os.chmod(bwrap, 0o775),
            "bwrap other-writable": lambda: os.chmod(bwrap, 0o757),
            # round-1 finding: a PATH lookup skips it, so the leaf would get the next bwrap
            "bwrap not executable": lambda: os.chmod(bwrap, 0o644),
            # round-1 finding: anything beside bwrap would shadow that command for the leaf
            "another command beside bwrap": extra("ls"),
            "a hidden file beside bwrap": extra(".bwrap.new"),
            # round-2 finding (T5): a refresh that could neither replace nor remove it
            "the copy is stale": lambda: _write_exe(system, _BWRAP_TEXT + "# upgraded\n"),
            "the system bwrap is gone": system.unlink,
            # round-2 advisory: the installer refuses these layouts, so the rule does too
            "sandbox-bin is a symlink": lambda: _setattr_for_test(
                self, leaves, "SANDBOX_BIN_DIR", link),
            "the copy is a symlink": copy_as_link,
        }
        for name, make_untrusted in cases.items():
            with self.subTest(name):
                _setattr_for_test(self, leaves, "SANDBOX_BIN_DIR", self.bin)
                self.owner.uid.update(parent=0, dir=0, bwrap=0)
                os.chmod(parent, 0o755)
                for f in self.bin.iterdir():
                    f.unlink()
                _write_exe(bwrap, _BWRAP_TEXT)
                _write_exe(system, _BWRAP_TEXT)
                os.chmod(self.bin, 0o755)
                self.assertIsInstance(self._env(), dict, "the trusted baseline")
                make_untrusted()
                self._assert_inherits(self._env())
                self._assert_inherits(self._env(interactive=True))
                given = {"PATH": f"/opt/x{os.pathsep}{self.sys_bin}"}
                self.assertEqual(self._env(env=given)["PATH"], given["PATH"])

    def test_absent_copy_keeps_run_env_none(self) -> None:
        _setattr_for_test(self, leaves, "SANDBOX_BIN_DIR", self.tmp / "does-not-exist")
        self._assert_inherits(self._env())
        self._assert_inherits(self._env(interactive=True))

    def test_the_copy_goes_first_when_it_is_the_only_bwrap(self) -> None:
        """Round-3 finding (C5): with no other bwrap on the leaf's PATH, the trusted copy was
        left off it, so the leaf resolved no bwrap at all. It goes first there too (doctor
        agrees: `DoctorNestedUserns`)."""
        empty = self.tmp / "no-bwrap-here"
        empty.mkdir()
        _patch_path(self, empty)
        for interactive in (False, True):
            with self.subTest(interactive=interactive):
                run_env = self._env(interactive=interactive)
                self.assertEqual(self._path(run_env), [str(self.bin), str(empty)])
                self.assertEqual(_leaf_bwrap(run_env), str(self.bin / "bwrap"))
        run_env = self._env(env={"PATH": str(empty)})
        self.assertEqual(self._path(run_env), [str(self.bin), str(empty)])
        self.assertEqual(_leaf_bwrap(run_env), str(self.bin / "bwrap"))

    def test_codex_and_generic_leaves_are_never_changed(self) -> None:
        self.assertIsInstance(self._env("claude"), dict, "the copy is trusted here")
        for family in ("codex", "generic"):
            with self.subTest(family=family):
                self._assert_inherits(self._env(family))
                given = {"PATH": str(self.sys_bin)}
                self.assertEqual(self._env(family, env=given)["PATH"], str(self.sys_bin))

    def _shim_env(self, path: str) -> dict:
        """The REAL ``guard.shim_env`` over ``{"PATH": path}`` (``gh`` faked as present)."""
        root = self.tmp / "proj"
        (root / ".claude" / "hooks").mkdir(parents=True, exist_ok=True)
        (root / ".claude" / "hooks" / "builder_guard.py").write_text("", encoding="utf-8")
        cfg = Config(root=root, bundle_root=root / "results", process_dir=root / "process",
                     templates_dir=root / "templates", default_branch="main",
                     tracker_system="github", tracker_url="", issue_id_example="1",
                     builder=LeafConfig(mode="stub"), reviewer=LeafConfig(mode="stub"))
        with mock.patch.object(guard.shutil, "which", return_value="/usr/bin/gh"):
            shimmed = guard.shim_env(cfg, {"PATH": path})
        shim_dir = shimmed["PATH"].split(os.pathsep)[0]
        self.addCleanup(shutil.rmtree, shim_dir, ignore_errors=True)
        self.assertTrue((Path(shim_dir) / "gh").is_file())
        return shimmed

    def test_the_gh_guard_shim_still_comes_first(self) -> None:
        shimmed = self._shim_env(str(self.sys_bin))
        shim_dir = shimmed["PATH"].split(os.pathsep)[0]
        self.assertEqual(self._path(self._env(env=shimmed)),
                         [shim_dir, str(self.bin), str(self.sys_bin)])

    def test_a_directory_named_like_the_shim_does_not_outrank_the_copy(self) -> None:
        """Round-2 finding (C5): any leading `pdca-guard-*` directory stayed ahead of the copy,
        so one holding its own bwrap won the lookup. Only a shim the guard made keeps that
        place."""
        look_alike = Path(tempfile.mkdtemp(prefix="pdca-guard-", dir=self.tmp))
        _write_exe(look_alike / "bwrap", _BWRAP_TEXT)
        run_env = self._env(env={"PATH": f"{look_alike}{os.pathsep}{self.sys_bin}"})
        self.assertEqual(self._path(run_env), [str(self.bin), str(look_alike), str(self.sys_bin)])
        self.assertEqual(_leaf_bwrap(run_env), str(self.bin / "bwrap"))
        shimmed = self._shim_env(f"{look_alike}{os.pathsep}{self.sys_bin}")
        shim_dir = shimmed["PATH"].split(os.pathsep)[0]
        self.assertEqual(self._path(self._env(env=shimmed)),
                         [shim_dir, str(self.bin), str(look_alike), str(self.sys_bin)])

    def test_a_dropped_path_is_not_put_back(self) -> None:
        self.assertIsInstance(self._env(), dict, "the copy is trusted here")
        run_env = self._env(env={"FOO": "1"}, drop_env=("PATH",))
        self.assertIsInstance(run_env, dict)
        self.assertFalse("PATH" in run_env, f"the dropped PATH was put back: {_shown(run_env)}")


# -- (d) doctor ---------------------------------------------------------------------


class DoctorNestedUserns(unittest.TestCase):
    _CLAUDE_REVIEWER = 'mode = "command"\nfamily = "claude"\nargv = ["claude", "-p"]\n'
    # An exemption with no recorded reason is a REQUIRED reviewer sandbox posture row of its own
    # (#917). With one it is a WARN, which is not required, so the nested user namespace row is
    # the one row here that can make the run fail.
    _EXEMPTION = ('[leaves.sandbox]\nunsandboxed_commands = ["cargo xtask conformance"]\n'
                  'posture_reason = "cargo xtask conformance needs the Docker socket"\n')
    _ROW = "nested user namespaces"
    _BWRAP_ROW = "bwrap (bubblewrap"
    # A confined claude leaf is REFUSED while either is set (`leaves._REFUSED_ENV`), and a refused
    # leaf has no sandbox to start, so doctor prints none of the rows these cells read (#917).
    # The host's environment must not decide that, as in test_doctor.SandboxDeps.
    _REFUSED_ENV = ("NODE_OPTIONS", "CLAUDE_CODE_RESTRICTED")

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = mock.patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                           if k not in self._REFUSED_ENV}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        (self.tmp / "pdca.toml").write_text(
            '[project]\ndefault_branch = "main"\n[leaves.builder]\nmode = "stub"\n'
            '[leaves.reviewer]\n' + self._CLAUDE_REVIEWER + self._EXEMPTION,
            encoding="utf-8")
        saved = os.environ.pop("PDCA_LEAVES_MODE", None)
        try:
            self.cfg = Config.load(self.tmp)
        finally:
            if saved is not None:
                os.environ["PDCA_LEAVES_MODE"] = saved
        # By default no installed copy: the probe uses the bwrap on PATH, a stand-in put first
        # there so that no cell depends on the host having bubblewrap.
        _setattr_for_test(self, leaves, "SANDBOX_BIN_DIR", self.tmp / "no-sandbox-bin")
        self.real_path = os.environ.get("PATH", "")
        self.path_bin = self.tmp / "path-bin"
        self.path_bin.mkdir()
        _write_exe(self.path_bin / "bwrap", _BWRAP_TEXT)
        _patch_path(self, self.path_bin, *self.real_path.split(os.pathsep))
        self.probes: list[list[str]] = []
        self.probe_rc = 0
        self.probe_kw: dict = {}
        # The tools whose presence a cell fakes; every other one is looked up for real.
        self.present = {"bwrap": True, "socat": True, "unshare": True}

    def _run(self, platform: str = "linux") -> str:
        real_run = subprocess.run
        real_have = doctor._have

        def fake_run(argv, *a, **kw):
            if isinstance(argv, list) and "--unshare-user" in argv:
                self.probes.append(list(argv))
                self.probe_kw = kw
                return subprocess.CompletedProcess(
                    argv, self.probe_rc, "",
                    "" if self.probe_rc == 0 else
                    "unshare: write failed /proc/self/uid_map: Operation not permitted\n")
            return real_run(argv, *a, **kw)

        out = io.StringIO()
        with mock.patch.object(doctor.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(doctor, "_have", side_effect=lambda c: self.present.get(
                    c, real_have(c))), \
                mock.patch.object(doctor.sys, "platform", platform), \
                contextlib.redirect_stdout(out):
            self.rc = doctor.run(self.cfg)
        return out.getvalue()

    def _row(self, out: str, label: str | None = None) -> str | None:
        return next((ln for ln in out.splitlines() if (label or self._ROW) in ln), None)

    def test_probe_passes_ok(self) -> None:
        out = self._run()
        row = self._row(out)
        self.assertIsNotNone(row, out)
        self.assertTrue(row.startswith("OK"), row)
        self.assertEqual(len(self.probes), 1)
        self.assertEqual(self.probes[0][1:], _PROBE_TAIL)
        self.assertEqual(self.probes[0][0], str(self.path_bin / "bwrap"))
        self.assertIn("timeout", self.probe_kw)

    def test_probe_fails_missing_with_the_install_hint(self) -> None:
        self.probe_rc = 1
        row = self._row(self._run())
        self.assertIsNotNone(row)
        self.assertTrue(row.startswith("MISSING"), row)
        self.assertIn("sudo scripts/install-leaf-sandbox.sh", row)
        self.assertIn("make sandbox-install", row)
        self.assertIn("kernel.apparmor_restrict_unprivileged_userns", row)

    def test_a_failing_probe_is_a_required_failure(self) -> None:
        self.probe_rc = 1
        self.assertIsNotNone(self._row(self._run()))
        self.assertEqual(self.rc, 1, "a sandbox that cannot start is a REQUIRED failure")

    def test_unshare_absent_is_could_not_probe(self) -> None:
        self.present["unshare"] = False
        row = self._row(self._run())
        self.assertIsNotNone(row)
        self.assertTrue(row.startswith("MISSING"), row)
        self.assertIn("could not probe", row)
        self.assertEqual(self.probes, [])

    def test_non_linux_has_no_row(self) -> None:
        out = self._run(platform="darwin")
        self.assertIn("leaf sandbox", out)
        self.assertIsNone(self._row(out))
        self.assertEqual(self.probes, [])

    def test_bwrap_absent_shows_only_the_bwrap_row(self) -> None:
        self.present["bwrap"] = False
        out = self._run()
        self.assertIn("sudo apt install bubblewrap", out)
        self.assertIsNone(self._row(out))
        self.assertEqual(self.probes, [])

    def test_no_bwrap_where_the_leaf_looks_is_could_not_probe(self) -> None:
        # The `bwrap` row is faked present, but the PATH a leaf gets has none: there is nothing
        # to probe, which is MISSING, never OK.
        empty = self.tmp / "no-bwrap-here"
        empty.mkdir()
        _patch_path(self, empty)
        row = self._row(self._run())
        self.assertIsNotNone(row)
        self.assertTrue(row.startswith("MISSING"), row)
        self.assertIn("could not probe", row)
        self.assertEqual(self.probes, [])

    def test_a_trusted_copy_that_is_the_only_bwrap_is_found_and_probed(self) -> None:
        """Round-3 finding (C5): where the trusted copy was the only bwrap a leaf could get,
        doctor skipped the probe. Its `bwrap` row now looks where the leaf looks (bwrap's
        presence is not faked here), so it finds the copy, and the probe runs it."""
        del self.present["bwrap"]
        sys_bin, bin_dir = _make_layout(self.tmp)
        _setattr_for_test(self, leaves, "SANDBOX_BIN_DIR", bin_dir)
        _setattr_for_test(self, leaves, "SYSTEM_BWRAP", sys_bin / "bwrap")
        _FakeOwner(bin_dir).patch(self)
        empty = self.tmp / "no-bwrap-here"
        empty.mkdir()
        _patch_path(self, empty)
        out = self._run()
        bwrap_row = self._row(out, self._BWRAP_ROW)
        self.assertIsNotNone(bwrap_row, out)
        self.assertTrue(bwrap_row.startswith("OK"), bwrap_row)
        self.assertEqual(self.probes, [[str(bin_dir / "bwrap"), *_PROBE_TAIL]])
        row = self._row(out)
        self.assertIsNotNone(row, out)
        self.assertTrue(row.startswith("OK"), row)

    def test_doctor_and_the_leaf_agree_on_the_bwrap(self) -> None:
        """Round-1 to round-3 findings (C5). Round 1: doctor ran the copy while the leaf's
        lookup skipped it. Round 2: the leaf ran a trusted copy that was the only bwrap on its
        PATH, while doctor, looking on its own PATH, reported bwrap MISSING and probed nothing.
        Round 3: the copy was then kept off such a PATH, so the leaf had no bwrap at all.
        Here bwrap's presence is NOT faked: doctor looks on a PATH this cell builds. In every
        state, doctor's `bwrap` row is OK exactly when the env the real `_invoke` hands its
        spawn resolves a bwrap, and the probe runs the one it resolves."""
        del self.present["bwrap"]
        sys_bin, bin_dir = _make_layout(self.tmp)
        copy, system = str(bin_dir / "bwrap"), str(sys_bin / "bwrap")
        no_bwrap = self.tmp / "no-bwrap-here"
        no_bwrap.mkdir()
        _setattr_for_test(self, leaves, "SANDBOX_BIN_DIR", bin_dir)
        _setattr_for_test(self, leaves, "SYSTEM_BWRAP", sys_bin / "bwrap")
        owner = _FakeOwner(bin_dir)
        owner.patch(self)
        # state → (how to make it, the PATH doctor and the leaf start with, the bwrap expected)
        states = {
            "trusted copy": (lambda: None, sys_bin, copy),
            "trusted copy, no other bwrap on PATH": (lambda: None, no_bwrap, copy),
            "stale copy": (lambda: _write_exe(sys_bin / "bwrap", _BWRAP_TEXT + "# up\n"),
                           sys_bin, system),
            "copy not executable": (lambda: os.chmod(bin_dir / "bwrap", 0o644),
                                    sys_bin, system),
            "another command beside it": (lambda: _write_exe(bin_dir / "ls", "#!/bin/sh\n"),
                                          sys_bin, system),
            "user-owned": (lambda: owner.uid.update(dir=1000), sys_bin, system),
            "parent user-owned": (lambda: owner.uid.update(parent=1000), sys_bin, system),
            "no copy, no bwrap": (lambda: shutil.rmtree(bin_dir), no_bwrap, None),
        }
        for name, (make, path_dir, want) in states.items():
            with self.subTest(name):
                owner.uid.update(parent=0, dir=0, bwrap=0)
                bin_dir.mkdir(exist_ok=True)
                for f in bin_dir.iterdir():
                    f.unlink()
                _write_exe(bin_dir / "bwrap", _BWRAP_TEXT)
                _write_exe(sys_bin / "bwrap", _BWRAP_TEXT)
                os.chmod(bin_dir, 0o755)
                make()
                with mock.patch.dict(os.environ, {"PATH": str(path_dir)}):
                    self.probes.clear()
                    out = self._run()
                    leaf = _leaf_bwrap(_leaf_spawn_env(self.tmp))
                row = self._row(out, self._BWRAP_ROW)
                self.assertIsNotNone(row, out)
                self.assertEqual(row.startswith("OK"), leaf is not None,
                                 f"doctor: {row.split()[0]} bwrap; the leaf resolves {leaf}")
                self.assertEqual([p[0] for p in self.probes], [leaf] if leaf else [],
                                 "doctor probed another bwrap than the one the leaf runs")
                self.assertEqual(leaf, want, f"the leaf resolves {leaf}, not {want}")

    def test_an_untrusted_copy_is_not_probed(self) -> None:
        if _EUID == 0:
            self.skipTest("running as root: the temp copy really is root-owned")
        sys_bin, bin_dir = _make_layout(self.tmp)
        _setattr_for_test(self, leaves, "SANDBOX_BIN_DIR", bin_dir)  # real stat: user-owned
        _setattr_for_test(self, leaves, "SYSTEM_BWRAP", sys_bin / "bwrap")
        _patch_path(self, sys_bin)
        self._run()
        self.assertEqual(len(self.probes), 1)
        self.assertEqual(self.probes[0][0], str(sys_bin / "bwrap"))

    @unittest.skipUnless(sys.platform.startswith("linux") and os.path.exists(_COPY),
                         "optional real cell: needs the installer's copy on this host")
    def test_real_installed_copy_nests(self) -> None:
        _setattr_for_test(self, leaves, "SANDBOX_BIN_DIR", Path(_COPY).parent)
        _patch_path(self, *self.real_path.split(os.pathsep))  # no stand-in: the host's own
        trusted = getattr(leaves, "sandbox_bin_dir", lambda: None)()
        self.assertIsNotNone(trusted, f"{_COPY} exists but the leaf rule does not trust it")
        probe = getattr(doctor, "_nested_userns_probe", None)
        self.assertIsNotNone(probe)
        status, hint = probe()
        self.assertEqual(status, "OK", hint)


# -- (e) Makefile -------------------------------------------------------------------


class MakefileTargets(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _MAKEFILE.read_text(encoding="utf-8")

    def _recipe(self, target: str) -> list[str]:
        lines = self.text.splitlines()
        heads = [i for i, ln in enumerate(lines) if ln.startswith(f"{target}:")]
        self.assertEqual(len(heads), 1, f"no `{target}:` target")
        body = []
        for ln in lines[heads[0] + 1:]:
            if not ln.startswith("\t"):
                break
            body.append(ln.strip())
        return body

    def test_install_and_uninstall_targets_run_the_script_through_sudo(self) -> None:
        for target, cmd in (("sandbox-install", "./scripts/install-leaf-sandbox.sh"),
                            ("sandbox-uninstall",
                             "./scripts/install-leaf-sandbox.sh --uninstall")):
            with self.subTest(target):
                self.assertEqual(self._recipe(target), [f"$(SANDBOX_SUDO) {cmd}"])
                if shutil.which("make") is None:
                    continue  # the recipe text above is the gated claim; this is a bonus
                # As a user, through sudo; already root (`sudo make …`), no second sudo,
                # which would reset $SUDO_USER to root and defeat the as-the-user check.
                dry = subprocess.run(
                    ["make", "-n", "-f", str(_MAKEFILE), "-C", str(_TEMPLATE), target],
                    capture_output=True, text=True, timeout=30)
                self.assertEqual(dry.returncode, 0, dry.stderr)
                want = cmd if _EUID == 0 else f"sudo {cmd}"
                self.assertIn(want, dry.stdout.splitlines())

    def test_make_install_does_not_call_it(self) -> None:
        for target in ("install", ".venv/.installed"):
            self.assertFalse(any("install-leaf-sandbox" in ln or "sandbox-install" in ln
                                 for ln in self._recipe(target)), target)
        install_head = next(ln for ln in self.text.splitlines() if ln.startswith("install:"))
        self.assertNotIn("sandbox", install_head)


if __name__ == "__main__":
    unittest.main()
