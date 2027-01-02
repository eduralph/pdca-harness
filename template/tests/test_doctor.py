"""`pdca doctor` (stdlib unittest, offline): config-derived checks, the
[[doctor.checks]] table, and the exit-code contract (0 iff required OK;
--strict escalates every non-OK row)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pdca_harness import doctor
from pdca_harness.config import Config

# The fake `codex` of test_codex_check_leaf_confine.py: doctor runs `codex sandbox` for a codex
# Check leaf (#981), and these cells must not answer for the codex, or the sandbox, of the host.
_SPEC = importlib.util.spec_from_file_location(
    "codex_check_leaf_cells", Path(__file__).with_name("test_codex_check_leaf_confine.py"))
_codex_cells = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_codex_cells)


def _load(tmp: Path, extra: str = "") -> Config:
    (tmp / "pdca.toml").write_text(
        '[project]\ndefault_branch = "main"\n'
        '[leaves.builder]\nmode = "stub"\n'
        '[leaves.reviewer]\nmode = "stub"\n' + extra,
        encoding="utf-8",
    )
    # The suite may run under PDCA_LEAVES_MODE=stub, which would force every leaf
    # to stub at load time — the doctor must see the config as WRITTEN here.
    saved = os.environ.pop("PDCA_LEAVES_MODE", None)
    try:
        return Config.load(tmp)
    finally:
        if saved is not None:
            os.environ["PDCA_LEAVES_MODE"] = saved


class _PlatformSys:
    """The real `sys` with `platform` overridden: what the doctor module reads as `sys` while a
    cell pins its platform (#1053). Every other attribute is the real one's."""

    def __init__(self, platform: str) -> None:
        self.platform = platform

    def __getattr__(self, name: str):
        return getattr(sys, name)


class Doctor(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _run(self, cfg: Config, **kw) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = doctor.run(cfg, **kw)
        return rc, out.getvalue()

    def test_all_stub_leaves_is_ok_and_exit_zero(self) -> None:
        rc, out = self._run(_load(self.tmp))
        self.assertEqual(rc, 0)
        self.assertIn("all leaves are stubs", out)

    def test_missing_leaf_cli_is_reported_not_fatal(self) -> None:
        cfg = _load(self.tmp,
                    '[leaves.planner]\nmode = "command"\n'
                    'argv = ["no-such-vendor-cli-xyz"]\n')
        rc, out = self._run(cfg)
        self.assertEqual(rc, 0)  # a missing model CLI is MISSING, not required-fatal
        self.assertIn("MISSING", out)
        self.assertIn("no-such-vendor-cli-xyz", out)
        self.assertEqual(self._run(cfg, strict=True)[0], 1)  # --strict escalates

    def test_project_checks_run_and_required_fails(self) -> None:
        cfg = _load(self.tmp,
                    '[[doctor.checks]]\nid = "always-ok"\ncmd = "true"\n'
                    '[[doctor.checks]]\nid = "broken"\ncmd = "false"\n'
                    'hint = "fix me"\nrequired = true\n')
        rc, out = self._run(cfg)
        self.assertEqual(rc, 1)  # the required row failed
        self.assertIn("always-ok", out)
        self.assertIn("fix me", out)

    def test_optional_level_and_group_header(self) -> None:
        cfg = _load(self.tmp,
                    '[[doctor.checks]]\ngroup = "engine"\nid = "opt"\n'
                    'cmd = "false"\nhint = "later"\nlevel = "WARN"\n')
        rc, out = self._run(cfg)
        self.assertEqual(rc, 0)  # WARN, not required → exit 0
        self.assertIn("== engine ==", out)
        self.assertIn("WARN", out)
        self.assertEqual(self._run(cfg, strict=True)[0], 1)  # --strict escalates the WARN

    def test_low_free_space_warns_and_strict_escalates(self) -> None:
        # #297: a 1 PiB threshold is always unmet, so the workspace row WARNs (preflight,
        # not required-fatal) and points at `pdca sweep`; --strict escalates as usual.
        cfg = _load(self.tmp, "[doctor]\nmin_free_gb = 1048576.0\n")
        rc, out = self._run(cfg)
        self.assertEqual(rc, 0)
        self.assertIn("== workspace ==", out)
        self.assertIn("free disk space", out)
        self.assertIn("pdca sweep", out)
        self.assertEqual(self._run(cfg, strict=True)[0], 1)

    def test_free_space_row_disabled_at_zero(self) -> None:
        cfg = _load(self.tmp, "[doctor]\nmin_free_gb = 0\n")
        _rc, out = self._run(cfg)
        self.assertNotIn("free disk space", out)

    def test_free_space_measures_each_target_filesystem(self) -> None:
        # #297 review round 7: a target checkout can sit on ANOTHER filesystem than
        # the harness root — lane worktrees and gate build output fill THAT fs, so
        # the preflight must measure it too, not only cfg.root.
        from types import SimpleNamespace
        cfg = _load(self.tmp, "[doctor]\nmin_free_gb = 10.0\n")
        other = self.tmp / "elsewhere-checkout"
        other.mkdir()
        big = SimpleNamespace(free=100 * 1024 ** 3, total=1, used=1)
        small = SimpleNamespace(free=1 * 1024 ** 3, total=1, used=1)
        with mock.patch.object(doctor, "_space_roots",
                               return_value=[cfg.root, other]), \
                mock.patch.object(doctor.shutil, "disk_usage",
                                  side_effect=lambda p: small if Path(p) == other
                                  else big):
            rc, out = self._run(cfg)
        self.assertEqual(rc, 0)                            # WARN, not fatal
        self.assertIn("free disk space (elsewhere-checkout)", out)
        self.assertIn("pdca sweep", out)

    def test_quota_headroom_bounds_the_free_space_row(self) -> None:
        # #297 review round 12: EDQUOT was the motivating incident — a shared volume
        # with hundreds of fs-level GiB free while THIS user's quota is nearly
        # exhausted. The row must report (and WARN on) the tighter bound.
        from types import SimpleNamespace
        cfg = _load(self.tmp, "[doctor]\nmin_free_gb = 10.0\n")
        big = SimpleNamespace(free=500 * 1024 ** 3, total=1, used=1)
        with mock.patch.object(doctor.shutil, "disk_usage", return_value=big), \
                mock.patch.object(doctor, "_quota_free_gb", return_value=1.5):
            rc, out = self._run(cfg)
        self.assertEqual(rc, 0)                            # WARN, not fatal
        self.assertIn("1.5 GiB user-quota headroom", out)
        self.assertIn("pdca sweep", out)

    def test_quota_probe_parses_the_matching_mountpoint(self) -> None:
        from types import SimpleNamespace
        text = (
            "Disk quotas for user eddie (uid 1000):\n"
            "     Filesystem  blocks   quota   limit   grace   files   quota   limit"
            "   grace\n"
            "      /          1000     0       0       0       1       0       0"
            "       0\n"
            "      /home      968000*  1000000 1048576 6days   12      0       0"
            "       0\n")
        fake = SimpleNamespace(returncode=1, stdout=text, stderr="")  # over-quota rc
        with mock.patch.object(doctor.shutil, "which", return_value="/usr/bin/quota"):
            gb = doctor._quota_free_gb(Path("/home/eddie/project"),
                                       runner=lambda *a, **k: fake)
            self.assertIsNotNone(gb)
            self.assertAlmostEqual(gb, (1048576 - 968000) / 1024 ** 2, places=4)
            # A path outside every quota'd mountpoint (the / row has limit 0 — no
            # quota) → None: the fs-level number stands.
            self.assertIsNone(doctor._quota_free_gb(Path("/srv/elsewhere"),
                                                    runner=lambda *a, **k: fake))

    def test_space_roots_measure_the_checkout_parent_filesystem(self) -> None:
        # #297 review round 9: lane/integ/overflow siblings are created under
        # checkout.PARENT — when the checkout is itself a mount point, statting the
        # checkout measures the mounted fs while the siblings fill the parent's.
        cfg = _load(self.tmp, "[doctor]\nmin_free_gb = 10.0\n")
        mount = self.tmp / "mnt" / "checkout"
        (mount / ".git").mkdir(parents=True)
        cfg.repo_checkouts = {"org/x": str(mount)}
        devs = {cfg.root: 1, mount.parent: 2, mount: 3}  # the mount differs from both
        roots = doctor._space_roots(cfg, dev=lambda p: devs[p])
        self.assertEqual(roots, [cfg.root, mount.parent])  # the parent, never the mount

    def test_space_roots_dedupe_by_filesystem(self) -> None:
        # Same-device targets collapse to one measurement (statvfs per FILESYSTEM,
        # not per checkout); the root always leads.
        cfg = _load(self.tmp, "[doctor]\nmin_free_gb = 10.0\n")
        checkout = self.tmp / "checkout"
        (checkout / ".git").mkdir(parents=True)            # same fs as cfg.root
        cfg.repo_checkouts = {"org/x": str(checkout)}
        self.assertEqual(doctor._space_roots(cfg), [cfg.root])

    @staticmethod
    def _dead_pid() -> int:
        """A pid that provably no longer exists (a reaped child) — the orphan case."""
        import subprocess
        p = subprocess.Popen(["true"])
        p.wait()
        return p.pid

    def test_orphaned_overflow_trees_warn(self) -> None:
        # #297 (+review): only an overflow dir whose creator pid is provably gone is an
        # orphan — WARN with the reclaim hint; a live-pid tree may be another process's
        # in-flight gate read and must not be counted (or reclaimed).
        repo = self.tmp / "repo"
        (repo / ".git").mkdir(parents=True)
        (self.tmp / f"repo.pdca-wt-ovf-{self._dead_pid()}-0").mkdir()
        (self.tmp / f"repo.pdca-wt-ovf-{os.getpid()}-0").mkdir()   # live: this process
        cfg = _load(self.tmp,
                    "[doctor]\nmin_free_gb = 0\n"
                    f'[publisher.checkouts]\n"org/repo" = "{repo}"\n')
        _rc, out = self._run(cfg)
        self.assertIn("harness worktree footprint", out)
        self.assertIn("1 orphaned overflow tree(s)", out)
        self.assertIn("pdca sweep", out)

    def test_footprint_counts_cover_sibling_convention_bundles(self) -> None:
        # #297 review: with no [publisher.checkouts] entries, targets must still be
        # derived from persisted bundles (the sibling convention, <root>/../checkout) —
        # the counts were permanently "0 lane / 0 integration" in those default setups.
        proj = self.tmp / "proj"
        proj.mkdir()
        repo = self.tmp / "checkout"
        (repo / ".git").mkdir(parents=True)
        (self.tmp / "checkout.pdca-wt").mkdir()
        d = proj / "results" / "issue_7"
        d.mkdir(parents=True)
        (d / "brief.md").write_text(
            "- **Slug:** s\n- **Repo + branch target:** org/checkout @ main\n",
            encoding="utf-8")
        cfg = _load(proj, "[doctor]\nmin_free_gb = 0\n")
        _rc, out = self._run(cfg)
        self.assertIn("1 lane / 0 integration worktree(s)", out)

    def test_per_lane_expands_over_driver_lanes(self) -> None:
        cfg = _load(self.tmp,
                    '[driver]\nlanes = 3\n'
                    '[[doctor.checks]]\nid = "lane{lane}"\n'
                    'cmd = "test {lane} -lt 2"\n'  # lane 0,1 pass; lane 2 fails
                    'hint = "make worktrees LANES={lanes}"\nper_lane = true\nlevel = "WARN"\n')
        rc, out = self._run(cfg)
        self.assertEqual(rc, 0)  # WARN level
        for lane in ("lane0", "lane1", "lane2"):
            self.assertIn(lane, out)              # one row per lane
        self.assertIn("make worktrees LANES=3", out)  # {lanes} substituted

    def test_inherited_command_variant_binary_is_checked(self) -> None:
        # A [[leaves.builder_variant]] that omits `mode` inherits the command
        # builder's mode but sets its OWN argv (a different binary). The doctor must
        # check that binary — else --strict passes and the routed Do attempt dies.
        (self.tmp / "pdca.toml").write_text(
            '[project]\ndefault_branch = "main"\n'
            '[leaves.builder]\nmode = "command"\nfamily = "claude"\nargv = ["claude", "-p"]\n'
            '[leaves.reviewer]\nmode = "stub"\n'
            '[[leaves.builder_variant]]\nmodel = "frontier"\n'
            'argv = ["no-such-variant-cli-xyz"]\n'
            'when = { field = "difficulty", substring = "high" }\n',
            encoding="utf-8")
        saved = os.environ.pop("PDCA_LEAVES_MODE", None)
        try:
            cfg = Config.load(self.tmp)
        finally:
            if saved is not None:
                os.environ["PDCA_LEAVES_MODE"] = saved
        _, out = self._run(cfg)
        self.assertIn("no-such-variant-cli-xyz", out)  # inherited-command variant checked

    def test_per_lane_yields_nothing_when_serial(self) -> None:
        cfg = _load(self.tmp,
                    '[driver]\nlanes = 1\n'
                    '[[doctor.checks]]\nid = "lane{lane}"\ncmd = "false"\nper_lane = true\n')
        _, out = self._run(cfg)
        self.assertNotIn("lane0", out)  # serial mode uses base worktrees, not lanes


class SandboxDeps(unittest.TestCase):
    """Issue #289. Claude Code's sandbox does NOT fail closed: with `sandbox.enabled` true and
    a dependency missing it DISABLES the sandbox, warns, and runs every command unconfined
    ("dependencies are missing: socat not installed · Commands will run WITHOUT sandboxing").

    A leaf would then run *everything* outside a sandbox that pdca.toml and docs 05 both say
    bounds it to the named commands. The harness also *mandates* (brief.md.tpl) that every
    human-installable dependency have a detecting doctor row — and shipped one of its own with
    none. These rows are REQUIRED because a miss is not a degraded feature, it is a false
    security claim.

    Issue #917 adds a `reviewer sandbox posture (<role>)` row per command-mode reviewer,
    advisory and plan advisory, judged as the run spawns the leaf: a sandbox weaker than the
    harness's own is a REQUIRED failure unless `[leaves.sandbox] posture_reason` records why.
    These tests assert on row NAMES (`bwrap (`, `socat (`, `reviewer sandbox posture (`), never
    on the bare words "leaf sandbox". The per-platform cells (#1053) also read the section under
    `== leaf sandbox ==`, found by that whole header line: on macOS it must hold no row at all.
    """

    # A confined claude leaf is REFUSED while either is set (`leaves._REFUSED_ENV`), so the
    # host's environment must not turn a row a test expects OK into a refusal (#917).
    _REFUSED_ENV = ("NODE_OPTIONS", "CLAUDE_CODE_RESTRICTED")

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = mock.patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                           if k not in self._REFUSED_ENV}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        # Every codex leaf here is tried on the fake `codex`, first on PATH, and neither the
        # host's codex home nor a variable that refuses such a leaf is seen (#981).
        fakes, codex_home = self.tmp / "bin", self.tmp / "codex-home"
        fakes.mkdir()
        codex_home.mkdir()
        _codex_cells.fake_codex(fakes)
        for name in [name for name in os.environ if name.startswith("CODEX_EXEC_SERVER_")]:
            del os.environ[name]
        os.environ.update(CODEX_HOME=str(codex_home),
                          PATH=f"{fakes}{os.pathsep}{os.environ.get('PATH', os.defpath)}")

    def _run(self, cfg: Config, **kw) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = doctor.run(cfg, **kw)
        return rc, out.getvalue()

    _EXEMPTION = ('[leaves.sandbox]\nunsandboxed_commands = ["cargo xtask fdb-conformance"]\n')

    def _settings(self, payload: str) -> None:
        cdir = self.tmp / ".claude"
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "settings.json").write_text(payload, encoding="utf-8")

    @staticmethod
    @contextlib.contextmanager
    def _deps(present: bool, platform: str = "linux"):
        """Control ONLY the sandbox probes; every other tool answers truthfully.

        A blanket `_have -> True` would tell the doctor that `gh` exists on a host without it,
        and the `gh` row then shells out to `gh auth status` → FileNotFoundError, so the test
        died before reaching its own assertions (PR #290 review — hit in a clean container).
        Patch what the test is about, and nothing else.

        `platform` pins `doctor.sys.platform`, "linux" unless a cell says otherwise: macOS gets
        no bwrap / socat rows (#1053), so a cell that asserts them must not depend on the host
        it runs on. Only the doctor's own `sys` is swapped, for a `_PlatformSys`: setting the
        real `sys.platform` to "win32" would send `shutil.which`, which the real `_have` still
        runs for every other tool, down its Windows branch, and that crashes on a POSIX host.
        """
        real = doctor._have
        with mock.patch.object(
                doctor, "_have",
                side_effect=lambda cmd: present if cmd in doctor._SANDBOX_DEPS else real(cmd)), \
                mock.patch.object(doctor, "sys", _PlatformSys(platform)):
            yield

    def _cfg(self, reviewer: str = 'mode = "stub"\n', extra: str = "") -> Config:
        """A config whose REVIEWER we control — it is the sandboxed leaf that decides whether a
        bounded sandbox is ever seeded, so these tests must be able to set its family/mode."""
        (self.tmp / "pdca.toml").write_text(
            '[project]\ndefault_branch = "main"\n'
            '[leaves.builder]\nmode = "stub"\n'
            '[leaves.reviewer]\n' + reviewer + extra, encoding="utf-8")
        saved = os.environ.pop("PDCA_LEAVES_MODE", None)
        try:
            return Config.load(self.tmp)
        finally:
            if saved is not None:
                os.environ["PDCA_LEAVES_MODE"] = saved

    # A CLAUDE reviewer in COMMAND mode — the only shape that actually receives a seeded,
    # bounded sandbox, and therefore the only shape whose deps the doctor may demand.
    _CLAUDE_REVIEWER = 'mode = "command"\nfamily = "claude"\nargv = ["claude", "-p"]\n'
    _CODEX_REVIEWER = 'mode = "command"\nfamily = "codex"\nargv = ["codex", "exec"]\n'
    _GEMINI_REVIEWER = 'mode = "command"\nfamily = "gemini"\nargv = ["gemini", "-p"]\n'

    # `[leaves.sandbox] posture_reason` (#917). `_WITH_REASON` is a bare key: it follows a
    # `[leaves.sandbox]` header (`_EXEMPTION`'s, or one written beside it).
    _REASON = "docker conformance gate, see ADR-x"
    _WITH_REASON = f'posture_reason = "{_REASON}"\n'

    @staticmethod
    def _posture(out: str, role: str = "reviewer") -> str:
        """The `reviewer sandbox posture (<role>)` row (#917), or "" when doctor printed none."""
        label = f"reviewer sandbox posture ({role})"
        return next((ln for ln in out.splitlines() if label in ln), "")

    def _status(self, out: str, role: str = "reviewer") -> str:
        """That row's status word (OK / MISSING / WARN), or "" when there is no such row."""
        row = self._posture(out, role)
        return row.split()[0] if row else ""

    def _ready(self):
        """The sandbox dependencies present, and a `bwrap` that nests a user namespace (#950):
        the real probe would answer for THIS host (MISSING on an AppArmor-restricted Ubuntu)."""
        stack = contextlib.ExitStack()
        stack.enter_context(self._deps(True))
        stack.enter_context(mock.patch.object(
            doctor, "_nested_userns_probe", return_value=(doctor.OK, "")))
        return stack

    @staticmethod
    def _quiet_host():
        """Every row these tests are NOT about reads OK, so `--strict` can fail only on the rows
        under test: each tool present (the sandbox's too, with a `bwrap` that nests), `git config`
        and `gh auth status` answering, claude credentials found, no secret guard to verify. Pair
        it with `[doctor] min_free_gb = 0`: the disk-space row reads the real disk."""
        stack = contextlib.ExitStack()
        for row in ("_temp_space", "_temp_grant"):   # the real $TMPDIR (#1261)
            stack.enter_context(mock.patch.object(doctor, row, return_value=None))
        stack.enter_context(mock.patch.object(doctor, "_have", return_value=True))
        stack.enter_context(mock.patch.object(
            doctor.subprocess, "run",
            return_value=doctor.subprocess.CompletedProcess([], 0, "t", "")))
        stack.enter_context(mock.patch.object(doctor, "_auth_probe", return_value=None))
        stack.enter_context(mock.patch.object(doctor, "secret_guard_status", return_value=None))
        stack.enter_context(mock.patch.object(
            doctor, "_nested_userns_probe", return_value=(doctor.OK, "")))
        return stack

    def test_an_exemption_on_a_bounded_leaf_makes_the_deps_required(self) -> None:
        # The exemption's own posture row is accepted by a recorded reason — a WARN, which is not
        # required — so the missing bwrap / socat rows are the only thing that can fail this run.
        cfg = self._cfg(self._CLAUDE_REVIEWER, self._EXEMPTION + self._WITH_REASON)
        with self._deps(False):
            rc, out = self._run(cfg)
        self.assertIn("bwrap (", out)
        self.assertIn("socat (", out)
        self.assertEqual(self._status(out), doctor.WARN, out)
        self.assertEqual(rc, 1, "a sandbox that cannot start is a REQUIRED failure")

    def test_the_install_hint_names_the_PACKAGE_not_the_binary(self) -> None:
        """PR #290 review (codex). The binary is `bwrap`; the package that provides it is
        `bubblewrap` (`dpkg -S /usr/bin/bwrap` → bubblewrap; `apt-cache show bwrap` finds
        nothing). The hint said `sudo apt install bwrap`, which simply FAILS — and on a REQUIRED
        row that is not cosmetic: an operator who follows the hint stays blocked forever."""
        cfg = self._cfg(self._CLAUDE_REVIEWER, self._EXEMPTION)
        with self._deps(False):
            _, out = self._run(cfg)
        self.assertIn("sudo apt install bubblewrap", out)
        self.assertNotIn("sudo apt install bwrap", out)
        self.assertIn("bwrap (", out)                    # …the ROW still names the binary probed
        self.assertIn("sudo apt install socat", out)     # socat: binary and package coincide

    def test_present_deps_pass(self) -> None:
        # claude + exemption is a REQUIRED posture failure of its own now (#917), so the reason
        # is recorded: the run passes on present deps with the posture row a WARN quoting it.
        cfg = self._cfg(self._CLAUDE_REVIEWER, self._EXEMPTION + self._WITH_REASON)
        # "Present" includes a bwrap that can nest a user namespace (#950): `_ready` fakes it.
        with self._ready():
            rc, out = self._run(cfg)
        self.assertIn("bwrap (", out)
        self.assertIn("socat (", out)
        self.assertEqual(self._status(out), doctor.WARN, out)
        self.assertIn(self._REASON, self._posture(out))
        self.assertEqual(rc, 0)

    def test_project_sandbox_enabled_alone_says_nothing_about_a_leaf(self) -> None:
        """PR #290 review (codex). The old predicate read the PROJECT's `.claude/settings.json`
        `sandbox.enabled` — which predicts NOTHING about a leaf. The reviewer/advisory leaves run
        from a **temp cwd**, so they never load the project's settings at all; only the file the
        harness seeds there. That row told the operator to install bwrap/socat as REQUIRED, for a
        leaf sandbox that was never going to exist. The rows come from a leaf a run spawns (#917),
        never from these settings."""
        self._settings('{"sandbox": {"enabled": true}}')
        with self._deps(False):
            rc, out = self._run(self._cfg())             # a stub reviewer: nothing is spawned
        self.assertNotIn("bwrap (", out)
        self.assertNotIn("socat (", out)
        self.assertNotIn("reviewer sandbox posture (", out)
        self.assertEqual(rc, 0)
        # A spawned codex reviewer: the settings still summon no claude deps.
        with self._deps(False):
            rc, out = self._run(self._cfg(self._CODEX_REVIEWER))
        self.assertNotIn("bwrap (", out)
        self.assertNotIn("socat (", out)
        self.assertEqual(rc, 0)

    def test_a_family_that_cannot_be_bounded_needs_none_of_this(self) -> None:
        """PR #290 review (codex). A codex reviewer's exemption is REFUSED by
        `_seed_sandbox_settings` (it cannot be confined to the harness's settings) and its
        sandbox is its own — so demanding claude's bwrap/socat as a REQUIRED failure blocks a
        run that never uses them. Its posture is its own policy's (#981), and the refused
        exemption is no widening of it."""
        cfg = self._cfg(self._CODEX_REVIEWER, self._EXEMPTION)
        with self._deps(False):
            rc, out = self._run(cfg)
        self.assertNotIn("bwrap (", out)
        self.assertNotIn("socat (", out)
        self.assertEqual(self._status(out), doctor.OK, out)
        self.assertNotIn("unsandboxed_commands", self._posture(out))
        self.assertEqual(rc, 0)

    def test_a_claude_plan_advisory_leaf_requires_the_sandbox_deps(self) -> None:
        """#301 review round 8. The plan-advisory runner seeds a MINIMAL fail-closed
        sandbox for every confinable family — with NO [leaves.sandbox] exemption
        involved — so a claude plan reviewer needs bwrap/socat even when no
        exemption is configured (the seeded failIfUnavailable makes it REFUSE
        without them)."""
        cfg = self._cfg('mode = "stub"\n',
                        '[[leaves.plan_advisory]]\nid = "pr"\nmode = "command"\n'
                        'family = "claude"\nargv = ["claude", "-p"]\n')
        with self._deps(False):
            rc, out = self._run(cfg)
        self.assertIn("leaf sandbox", out)
        self.assertEqual(rc, 1)                            # REQUIRED failure

    def test_a_codex_plan_advisory_leaf_needs_no_claude_deps(self) -> None:
        # codex's sandbox is its own (argv-configured); nothing is seeded for it — so no read
        # deny binds it either, a REQUIRED posture failure of its own (#917).
        cfg = self._cfg('mode = "stub"\n',
                        '[[leaves.plan_advisory]]\nid = "pr"\nmode = "command"\n'
                        'family = "codex"\nargv = ["codex", "exec"]\n')
        with self._deps(False):
            rc, out = self._run(cfg)
        self.assertNotIn("bwrap (", out)
        self.assertNotIn("socat (", out)
        self.assertEqual(self._status(out, "plan-advisory:pr"), doctor.MISSING, out)
        self.assertIn("no read deny", self._posture(out, "plan-advisory:pr"))
        self.assertEqual(rc, 1)

    def test_a_stub_leaf_spawns_nothing_to_sandbox(self) -> None:
        # An exemption configured, but every leaf is a stub: no leaf runs, so no sandbox is
        # seeded and no dependency is used.
        cfg = self._cfg(extra=self._EXEMPTION)   # reviewer stays a stub
        with self._deps(False):
            rc, out = self._run(cfg)
        self.assertNotIn("leaf sandbox", out)
        self.assertEqual(rc, 0)

    def test_a_confined_claude_reviewer_needs_the_deps_without_an_exemption(self) -> None:
        # Was `test_an_instance_with_no_sandbox_is_not_nagged`, when the rows rode WITH the
        # exemption. Since #936 every confined claude Check leaf IS seeded `enabled` +
        # `failIfUnavailable`, exemption or not, so it refuses to start without bwrap / socat:
        # the rows ride with the confined leaf (#917). Its posture is OK — nothing widened.
        cfg = self._cfg(self._CLAUDE_REVIEWER)
        with self._deps(False):
            rc, out = self._run(cfg)
        self.assertIn("bwrap (", out)
        self.assertIn("socat (", out)
        self.assertEqual(self._status(out), doctor.OK, out)
        self.assertEqual(rc, 1, "a confined leaf whose sandbox cannot start is a REQUIRED failure")

    # --- the posture rows (#917), one per case ------------------------------------------------

    def test_posture_a_confined_claude_reviewer_is_ok_on_the_named_minimum_deny(self) -> None:
        cfg = self._cfg(self._CLAUDE_REVIEWER)
        with self._ready(), mock.patch.object(doctor.sys, "platform", "linux"):
            rc, out = self._run(cfg)
        row = self._posture(out)
        self.assertEqual(self._status(out), doctor.OK, out)
        self.assertIn("named-minimum deny", row)          # a fixed list, not all of $HOME
        self.assertNotIn("read-denying", row)
        self.assertIn("bwrap (", out)
        self.assertIn("socat (", out)
        self.assertIn("nested user namespaces (bwrap)", out)   # #950's row: Linux, bwrap present
        self.assertEqual(rc, 0)

    def test_posture_a_failing_namespace_probe_is_required_for_a_confined_reviewer(self) -> None:
        # #950's row rides with every confined claude Check leaf now. The posture is OK here, so
        # that row is the only one that can fail the run — its REQUIRED status is what is shown.
        cfg = self._cfg(self._CLAUDE_REVIEWER)
        with self._deps(True), mock.patch.object(doctor.sys, "platform", "linux"), \
                mock.patch.object(doctor, "_nested_userns_probe",
                                  return_value=(doctor.MISSING, "cannot nest")):
            rc, out = self._run(cfg)
        self.assertEqual(self._status(out), doctor.OK, out)
        self.assertIn("nested user namespaces (bwrap)", out)
        self.assertEqual(rc, 1)

    def test_posture_an_exemption_without_a_reason_is_a_required_failure(self) -> None:
        cfg = self._cfg(self._CLAUDE_REVIEWER, self._EXEMPTION)
        with self._ready():
            rc, out = self._run(cfg)
        row = self._posture(out)
        self.assertEqual(self._status(out), doctor.MISSING, out)
        self.assertIn("unsandboxed_commands", row)                   # what is weaker…
        self.assertIn("drop `unsandboxed_commands`", row)            # …the fix…
        self.assertIn("record why in [leaves.sandbox] posture_reason", row)   # …or the reason
        self.assertEqual(rc, 1)

    def test_posture_a_recorded_reason_warns_and_is_not_required(self) -> None:
        cfg = self._cfg(self._CLAUDE_REVIEWER, self._EXEMPTION + self._WITH_REASON)
        with self._ready():
            rc, out = self._run(cfg)
        row = self._posture(out)
        self.assertEqual(self._status(out), doctor.WARN, out)
        self.assertIn(f'"{self._REASON}"', row)                      # quoted
        self.assertIn("unsandboxed_commands", row)
        self.assertEqual(rc, 0, "a WARN must not be required, or the reason could never unblock it")

    def test_posture_a_codex_reviewer_is_confined_by_its_own_policy(self) -> None:
        # It had no read deny, a REQUIRED failure, until #981 put one on its argv.
        for extra in ("", "[leaves.sandbox]\n" + self._WITH_REASON):   # no reason is needed
            with self.subTest(reason=bool(extra)), self._deps(False):
                rc, out = self._run(self._cfg(self._CODEX_REVIEWER, extra))
                self.assertEqual(self._status(out), doctor.OK, out)
                self.assertIn("confined (codex profile): named-minimum deny", self._posture(out))
                self.assertEqual(rc, 0)

    def test_posture_a_codex_reviewer_with_network_access_names_that_alone(self) -> None:
        grant = "[leaves.sandbox]\nnetwork_access = true\n"
        with self._deps(False):
            rc, out = self._run(self._cfg(self._CODEX_REVIEWER, grant))
        row = self._posture(out)
        self.assertEqual(self._status(out), doctor.MISSING, out)
        self.assertIn("`network_access` opens its socket/network layer", row)
        self.assertIn("drop `network_access`", row)                  # the fix it names
        self.assertNotIn("no read deny", row)                        # it keeps it (#981)
        self.assertNotIn("bwrap (", out)
        self.assertNotIn("socat (", out)
        self.assertEqual(rc, 1)
        with self._deps(False):
            rc, out = self._run(self._cfg(self._CODEX_REVIEWER, grant + self._WITH_REASON))
        self.assertEqual(self._status(out), doctor.WARN, out)
        self.assertIn("network_access", self._posture(out))
        self.assertEqual(rc, 0)

    def test_posture_a_gemini_reviewer_is_not_confined_either(self) -> None:
        # `_seed_sandbox_settings` refuses it the exemption, as codex: no widening, no deps.
        cfg = self._cfg(self._GEMINI_REVIEWER, self._EXEMPTION)
        with self._deps(False):
            rc, out = self._run(cfg)
        row = self._posture(out)
        self.assertEqual(self._status(out), doctor.MISSING, out)
        self.assertIn("no read deny", row)
        self.assertIn("confined claude or codex leaf", row)          # the fix it names
        self.assertNotIn("unsandboxed_commands", row)
        self.assertNotIn("bwrap (", out)
        self.assertNotIn("socat (", out)
        self.assertEqual(rc, 1)

    def test_posture_another_family_outside_an_allowed_shape_is_not_confined(self) -> None:
        cfg = self._cfg('mode = "command"\nfamily = "generic"\nargv = ["review-cli", "--json"]\n')
        with self._deps(False):
            rc, out = self._run(cfg)
        self.assertEqual(self._status(out), doctor.MISSING, out)
        self.assertIn("no read deny", self._posture(out))
        self.assertNotIn("bwrap (", out)
        self.assertEqual(rc, 1)

    def test_posture_another_family_in_an_allowed_claude_shape_is_confined(self) -> None:
        cfg = self._cfg('mode = "command"\nfamily = "other"\nargv = ["claude", "-p"]\n')
        with self._ready():
            rc, out = self._run(cfg)
        self.assertEqual(self._status(out), doctor.OK, out)
        self.assertIn("named-minimum deny", self._posture(out))
        self.assertIn("bwrap (", out)
        self.assertEqual(rc, 0)

    def test_posture_an_unconfined_family_with_its_own_scope_flag_keeps_the_deps(self) -> None:
        # docs 05: a family whose `[families.<name>]` sets a `settings_scope_argv` keeps its
        # grants and flag, so an exemption still turns its seeded sandbox on, fail-closed, though
        # the harness does not confine it — the rule the dependency rows had before, kept.
        cfg = self._cfg('mode = "command"\nfamily = "acme"\nargv = ["acme-review"]\n',
                        '[families.acme]\nsettings_scope_argv = ["--setting-sources", "project"]\n'
                        + self._EXEMPTION)
        with self._deps(False):
            rc, out = self._run(cfg)
        row = self._posture(out)
        self.assertEqual(self._status(out), doctor.MISSING, out)
        self.assertIn("no read deny", row)
        self.assertIn("unsandboxed_commands", row)
        self.assertIn("bwrap (", out)
        self.assertEqual(rc, 1)

    def test_posture_a_refused_claude_shape_is_required_even_with_a_reason(self) -> None:
        # The leaf is never spawned, so there is no posture to accept; doctor reports it rather
        # than crash, and a leaf with no sandbox to start adds no bwrap / socat rows.
        for extra in ("", "[leaves.sandbox]\n" + self._WITH_REASON):
            with self.subTest(reason=bool(extra)):
                cfg = self._cfg('mode = "command"\nfamily = "claude"\n'
                                'argv = ["npx", "claude", "-p"]\n', extra)
                with self._deps(False):
                    rc, out = self._run(cfg)
                row = self._posture(out)
                self.assertEqual(self._status(out), doctor.MISSING, out)
                self.assertIn("not spawned", row)
                self.assertIn('"npx"', row)                          # names the refused word
                self.assertNotIn("bwrap (", out)
                self.assertNotIn("socat (", out)
                self.assertEqual(rc, 1)

    def test_posture_a_refused_environment_is_required_even_with_a_reason(self) -> None:
        cfg = self._cfg(self._CLAUDE_REVIEWER, "[leaves.sandbox]\n" + self._WITH_REASON)
        for name in self._REFUSED_ENV:
            with self.subTest(name=name):
                with self._deps(False), mock.patch.dict(os.environ, {name: "--secret-value"}):
                    rc, out = self._run(cfg)
                row = self._posture(out)
                self.assertEqual(self._status(out), doctor.MISSING, out)
                self.assertIn(name, row)
                self.assertNotIn("--secret-value", out)              # named, never its value
                self.assertNotIn("bwrap (", out)
                self.assertNotIn("socat (", out)
                self.assertEqual(rc, 1)

    def test_strict_still_fails_on_a_recorded_reason(self) -> None:
        """`--strict` escalates EVERY non-OK row, WARN included (docs 01): a recorded reason
        ACCEPTS a weaker sandbox, it does not make it OK, so CI under `--strict` still sees it.
        Every other row reads OK here, so the posture WARN is the one `--strict` fails on."""
        cfg = self._cfg(self._CLAUDE_REVIEWER, self._EXEMPTION + self._WITH_REASON
                        + "[doctor]\nmin_free_gb = 0\n")
        with self._quiet_host():
            rc, out = self._run(cfg)
            strict_rc, _ = self._run(cfg, strict=True)
        non_ok = [ln.split()[0] for ln in out.splitlines()
                  if ln.split() and ln.split()[0] in (doctor.MISSING, doctor.UNAUTH, doctor.WARN)]
        self.assertEqual(non_ok, [doctor.WARN], out)                 # the posture row, alone
        self.assertEqual(self._status(out), doctor.WARN, out)
        self.assertEqual(rc, 0)
        self.assertEqual(strict_rc, 1)

    def test_posture_reads_each_check_leaf_once(self) -> None:
        # `leaves._check_leaf_confinement` prints operator warnings on stderr — here the line for
        # an ignored `[families.claude]` override. Doctor reads each Check leaf ONCE per run and
        # shares the reading between the posture row and the dependency rows.
        cfg = self._cfg(self._CLAUDE_REVIEWER, '[families.claude]\nmodel_flag = "--model"\n')
        err = io.StringIO()
        with self._ready(), contextlib.redirect_stderr(err):
            self._run(cfg)
        self.assertEqual(err.getvalue().count("leaves: [families.claude]"), 1, err.getvalue())

    def test_posture_a_seeded_domain_grant_is_not_a_widening(self) -> None:
        # The project's network grants are domain-scoped (docs 05: the better alternative to an
        # exemption), so a confined reviewer seeded them is still OK.
        self._settings('{"sandbox": {"network": {"allowedDomains": ["api.github.com"], '
                       '"allowLocalBinding": true}}}')
        cfg = self._cfg(self._CLAUDE_REVIEWER)
        with self._ready():
            rc, out = self._run(cfg)
        self.assertEqual(self._status(out), doctor.OK, out)
        self.assertEqual(rc, 0)

    def test_posture_each_check_advisory_gets_its_own_row(self) -> None:
        cfg = self._cfg('mode = "stub"\n',
                        '[[leaves.advisory]]\nid = "lens"\nmode = "command"\nfamily = "claude"\n'
                        'argv = ["claude", "-p"]\n'
                        '[[leaves.advisory]]\nid = "cross"\nmode = "command"\nfamily = "gemini"\n'
                        'argv = ["gemini", "-p"]\n'
                        '[[leaves.advisory]]\nid = "idle"\nmode = "stub"\nfamily = "codex"\n'
                        'argv = ["codex", "exec"]\n')
        with self._ready():
            rc, out = self._run(cfg)
        self.assertEqual(self._status(out, "advisory:lens"), doctor.OK, out)
        self.assertEqual(self._status(out, "advisory:cross"), doctor.MISSING, out)
        self.assertEqual(self._posture(out, "advisory:idle"), "")    # a stub: no row
        self.assertEqual(self._posture(out, "reviewer"), "")         # the stub reviewer: none
        self.assertIn("bwrap (", out)                                # from the confined advisory
        self.assertEqual(rc, 1)

    def test_posture_an_advisory_is_read_as_its_spawn_builds_it(self) -> None:
        # The spawn builds an advisory with `leaves._advisory_leaf`, which keeps its `model`; the
        # reading refuses one that opens with `-` (#936). Built from argv alone, as the model-leaf
        # rows build it, the same leaf would read as confined.
        cfg = self._cfg('mode = "stub"\n',
                        '[[leaves.advisory]]\nid = "lens"\nmode = "command"\nfamily = "claude"\n'
                        'argv = ["claude", "-p"]\nmodel = "--dangerously-skip-permissions"\n')
        with self._deps(False):
            rc, out = self._run(cfg)
        row = self._posture(out, "advisory:lens")
        self.assertEqual(self._status(out, "advisory:lens"), doctor.MISSING, out)
        self.assertIn("not spawned", row)
        self.assertIn("`model`", row)
        self.assertNotIn("bwrap (", out)
        self.assertEqual(rc, 1)

    def test_posture_a_claude_plan_advisory_is_ok_and_keeps_the_deps_rows(self) -> None:
        cfg = self._cfg('mode = "stub"\n',
                        '[[leaves.plan_advisory]]\nid = "pr"\nmode = "command"\n'
                        'family = "claude"\nargv = ["claude", "-p"]\n')
        with self._deps(False):
            rc, out = self._run(cfg)
        self.assertEqual(self._status(out, "plan-advisory:pr"), doctor.OK, out)
        self.assertIn("named-minimum deny", self._posture(out, "plan-advisory:pr"))
        self.assertIn("bwrap (", out)                     # the unconditional plan branch (#301)
        self.assertIn("socat (", out)
        self.assertEqual(rc, 1)                           # …whose missing deps fail the run

    def test_posture_a_plan_advisory_takes_no_sandbox_widening(self) -> None:
        cfg = self._cfg('mode = "stub"\n',
                        '[[leaves.plan_advisory]]\nid = "pr"\nmode = "command"\n'
                        'family = "claude"\nargv = ["claude", "-p"]\n'
                        + self._EXEMPTION + "network_access = true\n")
        with self._ready():
            rc, out = self._run(cfg)
        self.assertEqual(self._status(out, "plan-advisory:pr"), doctor.OK, out)
        self.assertEqual(rc, 0)

    def test_posture_a_codex_plan_advisory_warns_with_a_reason(self) -> None:
        cfg = self._cfg('mode = "stub"\n',
                        '[[leaves.plan_advisory]]\nid = "pr"\nmode = "command"\n'
                        'family = "codex"\nargv = ["codex", "exec"]\n'
                        '[leaves.sandbox]\n' + self._WITH_REASON)
        with self._deps(False):
            rc, out = self._run(cfg)
        self.assertEqual(self._status(out, "plan-advisory:pr"), doctor.WARN, out)
        self.assertIn(self._REASON, self._posture(out, "plan-advisory:pr"))
        self.assertNotIn("bwrap (", out)
        self.assertEqual(rc, 0)

    def test_posture_a_claude_plan_advisory_in_a_refused_environment_is_required(self) -> None:
        # The plan runner spawns its leaf in the flow's environment and, unlike a Check leaf,
        # refuses no variable there. `CLAUDE_CODE_RESTRICTED` stops Claude Code loading the
        # seeded project settings, so that leaf would run with no sandbox at all, and
        # `NODE_OPTIONS` is the other variable a Check leaf is refused for. Neither row is OK
        # and, as for the refused Check leaf, a recorded reason does not soften it.
        plan = ('[[leaves.plan_advisory]]\nid = "pr"\nmode = "command"\n'
                'family = "claude"\nargv = ["claude", "-p"]\n')
        for extra in ("", "[leaves.sandbox]\n" + self._WITH_REASON):
            cfg = self._cfg('mode = "stub"\n', plan + extra)
            # Control: in a clean environment the same leaf reads OK and the run passes, so the
            # rows below fail on the environment alone.
            with self._ready():
                rc, out = self._run(cfg)
            self.assertEqual(self._status(out, "plan-advisory:pr"), doctor.OK, out)
            self.assertEqual(rc, 0)
            for name in self._REFUSED_ENV:
                with self.subTest(name=name, reason=bool(extra)):
                    with self._ready(), mock.patch.dict(os.environ, {name: "--secret-value"}):
                        rc, out = self._run(cfg)
                    row = self._posture(out, "plan-advisory:pr")
                    self.assertEqual(self._status(out, "plan-advisory:pr"), doctor.MISSING, out)
                    self.assertIn(f"`{name}`", row)                      # named…
                    self.assertNotIn("--secret-value", out)              # …never its value
                    self.assertEqual(rc, 1)
        # Both variables bear on a claude SEED. A codex plan reviewer has none, so its row is
        # still the one a recorded reason accepts.
        cfg = self._cfg('mode = "stub"\n',
                        '[[leaves.plan_advisory]]\nid = "pr"\nmode = "command"\n'
                        'family = "codex"\nargv = ["codex", "exec"]\n'
                        '[leaves.sandbox]\n' + self._WITH_REASON)
        for name in self._REFUSED_ENV:
            with self.subTest(name=name, family="codex"):
                with self._deps(False), mock.patch.dict(os.environ, {name: "--secret-value"}):
                    rc, out = self._run(cfg)
                self.assertEqual(self._status(out, "plan-advisory:pr"), doctor.WARN, out)
                self.assertEqual(rc, 0)

    def test_posture_stub_leaves_get_no_rows(self) -> None:
        cfg = self._cfg('mode = "stub"\nfamily = "codex"\nargv = ["codex", "exec"]\n',
                        '[[leaves.advisory]]\nid = "a"\nmode = "stub"\nfamily = "codex"\n'
                        '[[leaves.plan_advisory]]\nid = "p"\nmode = "stub"\nfamily = "codex"\n'
                        '[leaves.sandbox]\nnetwork_access = true\n')
        with self._deps(False):
            rc, out = self._run(cfg)
        self.assertNotIn("reviewer sandbox posture (", out)
        self.assertNotIn("bwrap (", out)
        self.assertEqual(rc, 0)

    def test_posture_leaves_mode_stub_gives_no_rows(self) -> None:
        # PDCA_LEAVES_MODE=stub loads every leaf as a stub (Config.load), so nothing is judged.
        (self.tmp / "pdca.toml").write_text(
            '[project]\ndefault_branch = "main"\n[leaves.builder]\nmode = "stub"\n'
            '[leaves.reviewer]\n' + self._CODEX_REVIEWER
            + '[[leaves.advisory]]\nid = "a"\nmode = "command"\nfamily = "claude"\n'
              'argv = ["claude", "-p"]\n[leaves.sandbox]\nnetwork_access = true\n',
            encoding="utf-8")
        with mock.patch.dict(os.environ, {"PDCA_LEAVES_MODE": "stub"}):
            cfg = Config.load(self.tmp)
        with self._deps(False):
            rc, out = self._run(cfg)
        self.assertNotIn("reviewer sandbox posture (", out)
        self.assertNotIn("bwrap (", out)
        self.assertEqual(rc, 0)

    def test_posture_an_invalid_reason_keeps_the_row_required(self) -> None:
        # Fail closed (#917): a value that is not a string with text in it records no reason.
        for literal in ('""', '"   "', "5", "true"):
            with self.subTest(literal=literal):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    cfg = self._cfg(self._GEMINI_REVIEWER,
                                    f"[leaves.sandbox]\nposture_reason = {literal}\n")
                with self._deps(False):
                    rc, out = self._run(cfg)
                self.assertIn("config: [leaves.sandbox] posture_reason", err.getvalue())
                self.assertEqual(self._status(out), doctor.MISSING, out)
                self.assertEqual(rc, 1)

    # --- the bwrap / socat rows per platform (#1053) -----------------------------------------

    _CLAUDE_PLAN_ADVISORY = ('[[leaves.plan_advisory]]\nid = "pr"\nmode = "command"\n'
                             'family = "claude"\nargv = ["claude", "-p"]\n')
    _LEAF_SANDBOX = "== leaf sandbox =="
    _BWRAP = "bwrap (bubblewrap — the leaf sandbox's jail)"
    _SOCAT = "socat (the leaf sandbox's network proxy)"
    _USERNS = "nested user namespaces (bwrap)"

    @staticmethod
    def _is_header(line: str) -> bool:
        """A section header as `doctor.run` prints one, `== <name> ==`. A row line opens with
        its status word, never with `==`."""
        return line.startswith("== ") and line.endswith(" ==")

    def _plan_reviewer_run(self, platform: str, present: bool = False):
        """Run doctor on ``platform`` for a claude plan reviewer, which expects the sandbox, with
        `bwrap` and `socat` both ``present`` or both absent. Returns ``(rc, out, rows, probed)``:

        * ``rows`` is every `_Report.row` call of the run, as ``(header, status, check, hint,
          required)``, where ``header`` is the last `== … ==` line printed before it.
          `required` is never printed, so only the call shows it;
        * ``probed`` says whether the nested-userns probe ran. It is faked as passing, so it
          never reaches the host."""
        cfg = self._cfg('mode = "stub"\n', self._CLAUDE_PLAN_ADVISORY)
        out = io.StringIO()
        rows: list[tuple[str, str, str, str, bool]] = []
        real_row = doctor._Report.row

        def spy(report, status, check, hint="", *, required=False):
            headers = [ln for ln in out.getvalue().splitlines() if self._is_header(ln)]
            rows.append((headers[-1] if headers else "", status, check, hint, required))
            real_row(report, status, check, hint, required=required)

        with self._deps(present, platform=platform), \
                mock.patch.object(doctor._Report, "row", spy), \
                mock.patch.object(doctor, "_nested_userns_probe",
                                  return_value=(doctor.OK, "")) as probe, \
                contextlib.redirect_stdout(out):
            rc = doctor.run(cfg)
        return rc, out.getvalue(), rows, probe.called

    def _leaf_sandbox(self, out: str, rows) -> tuple[list[str], list]:
        """What a run put under `== leaf sandbox ==`, which it must print exactly once: every
        non-blank line printed up to the next header, and every row reported there, as
        ``(status, check, hint, required)``."""
        lines = out.splitlines()
        self.assertEqual(lines.count(self._LEAF_SANDBOX), 1, out)
        start = lines.index(self._LEAF_SANDBOX) + 1
        end = next((i for i in range(start, len(lines)) if self._is_header(lines[i])),
                   len(lines))
        return ([ln for ln in lines[start:end] if ln.strip()],
                [row[1:] for row in rows if row[0] == self._LEAF_SANDBOX])

    @staticmethod
    def _required_failures(rows) -> list[tuple[str, str, str]]:
        """``(header, status, check)`` for each REQUIRED row a run did not pass: what doctor's
        exit code is made of."""
        return [(header, status, check) for header, status, check, _, required in rows
                if required and status != doctor.OK]

    def test_darwin_prints_the_leaf_sandbox_header_alone(self) -> None:
        # Claude Code's macOS sandbox uses neither bwrap nor socat, so their rows were two false
        # REQUIRED failures there. The header is not gated (`_leaf_sandbox` requires it once),
        # and no row of any name or status takes their place: the section is empty.
        rc, out, rows, probed = self._plan_reviewer_run("darwin")
        body, reported = self._leaf_sandbox(out, rows)
        self.assertEqual(body, [], out)                   # nothing printed under the header…
        self.assertEqual(reported, [], out)               # …and no row reported there
        self.assertNotIn("bwrap (", out)
        self.assertNotIn("socat (", out)
        self.assertFalse(probed)
        # Doctor's verdict, isolated from the host: the rows this cell is not about (`make`,
        # `git`, …) answer for the host, so the run is held against the same run with both tools
        # installed, not against a fixed exit code. Their absence fails nothing on macOS: the
        # same REQUIRED rows fail, under any header, and doctor exits the same way.
        rc_installed, _, rows_installed, _ = self._plan_reviewer_run("darwin", present=True)
        self.assertEqual((rc, self._required_failures(rows)),
                         (rc_installed, self._required_failures(rows_installed)), out)

    def _assert_both_rows_required_missing(self, platform: str) -> None:
        """The section as it is before #1053, with neither tool installed: the two rows, each
        REQUIRED and MISSING with its apt hint, and nothing else. No `bwrap`, so no probe. The
        two rows fail the run on their own, whatever else the host has."""
        rc, out, rows, probed = self._plan_reviewer_run(platform)
        body, reported = self._leaf_sandbox(out, rows)
        self.assertEqual([(status, check, required) for status, check, _, required in reported],
                         [(doctor.MISSING, self._BWRAP, True),
                          (doctor.MISSING, self._SOCAT, True)], out)
        self.assertTrue(reported[0][2].startswith("sudo apt install bubblewrap — "), out)
        self.assertTrue(reported[1][2].startswith("sudo apt install socat — "), out)
        self.assertEqual(len(body), 2, out)
        self.assertFalse(probed)
        self.assertEqual(rc, 1, out)

    def test_linux_keeps_both_rows_required_missing(self) -> None:
        self._assert_both_rows_required_missing("linux")

    def test_native_windows_keeps_both_rows_required_missing(self) -> None:
        # No sandbox starts on native Windows (docs 05). Without the rows, doctor would pass while
        # every claude leaf refuses to start.
        self._assert_both_rows_required_missing("win32")

    def test_the_userns_row_stays_linux_only_with_a_bwrap_present(self) -> None:
        cases = (("linux", [self._BWRAP, self._SOCAT, self._USERNS]),
                 ("darwin", []),
                 ("win32", [self._BWRAP, self._SOCAT]))
        for platform, checks in cases:
            with self.subTest(platform=platform):
                _, out, rows, probed = self._plan_reviewer_run(platform, present=True)
                body, reported = self._leaf_sandbox(out, rows)
                self.assertEqual([check for _, check, _, _ in reported], checks, out)
                self.assertEqual(len(body), len(checks), out)
                self.assertEqual(probed, platform == "linux", out)


if __name__ == "__main__":
    unittest.main()


def _git(cwd: Path, *args: str) -> None:
    import subprocess
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main",
                    "-C", str(cwd), *args], check=True, capture_output=True)


GUARD_SCRIPT = Path(__file__).resolve().parents[1] / ".secret-guard" / "activate.sh"


class SecretGuard(unittest.TestCase):
    """The "secret guard" rows. Activation and the doctor's dry run both use the real
    template/.secret-guard/activate.sh; a fake pre-commit on PATH keeps it offline (activation
    only records where pre-commit is)."""

    CONFIG = "repos: []\n"

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "pre-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (bin_dir / "pre-commit").chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.up = self.tmp / "up"
        self.up.mkdir()
        _git(self.up, "init", "-q")
        (self.up / ".pre-commit-config.yaml").write_text(self.CONFIG, encoding="utf-8")
        (self.up / ".secret-guard").mkdir()
        shutil.copy(GUARD_SCRIPT, self.up / ".secret-guard" / "activate.sh")
        _git(self.up, "add", ".")
        _git(self.up, "commit", "-qm", "guard")
        self.clone = self.tmp / "clone"
        _git(self.tmp, "clone", "-q", str(self.up), str(self.clone))
        self.d = self.clone / ".git"

    def _activate(self, refused: bool = False) -> str:
        """Run activation in the clone: it must succeed, or fail when ``refused``. Returns what
        it printed, decoded as a path is (no newline translation), so a directory it names
        compares equal to ``str()`` of that path."""
        import subprocess
        script = (self.up / ".secret-guard" / "activate.sh").read_text(encoding="utf-8")
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}
        r = subprocess.run(["/bin/sh", "-c", script, "activate"], cwd=self.clone,
                           capture_output=True, env=env)
        out = os.fsdecode(r.stdout + r.stderr)
        if refused:
            self.assertNotEqual(r.returncode, 0, out)
        else:
            self.assertEqual(r.returncode, 0, out)
        return out

    def _status(self) -> tuple[str, str] | None:
        return doctor.secret_guard_status(self.clone)

    def test_a_repo_without_the_guard_gets_no_row(self) -> None:
        plain = self.tmp / "plain"
        plain.mkdir()
        _git(plain, "init", "-q")
        self.assertIsNone(doctor.secret_guard_status(plain))

    def test_shipped_but_not_activated_warns_with_the_command(self) -> None:
        status, hint = self._status()
        self.assertEqual(status, doctor.WARN)
        self.assertIn("not active", hint)
        self.assertIn(doctor.GUARD_ACTIVATE, hint)

    def test_activated_and_current_is_ok(self) -> None:
        self._activate()
        self.assertEqual(self._status(), (doctor.OK, ""))

    def test_a_runner_that_exits_early_is_reported_modified(self) -> None:
        self._activate()
        runner = self.d / "secret-guard-run"
        text = runner.read_text(encoding="utf-8").replace("#!/bin/sh\n", "#!/bin/sh\nexit 0\n", 1)
        runner.write_text(text, encoding="utf-8")
        status, hint = self._status()
        self.assertEqual(status, doctor.WARN)
        self.assertIn("secret-guard-run", hint)

    def test_a_hook_that_skips_the_runner_is_reported_modified(self) -> None:
        self._activate()
        hook = self.d / "hooks" / "pre-commit"
        hook.write_text(hook.read_text(encoding="utf-8").replace("#!/bin/sh\n", "#!/bin/sh\nexit 0\n", 1),
                        encoding="utf-8")
        self.assertIn("hooks/pre-commit", self._status()[1])

    def test_a_missing_or_weakened_gitleaks_policy_is_reported(self) -> None:
        self._activate()
        (self.d / "secret-guard-gitleaks.toml").write_text("[allowlist]\nregexes = ['.*']\n",
                                                           encoding="utf-8")
        self.assertIn("secret-guard-gitleaks.toml", self._status()[1])
        (self.d / "secret-guard-gitleaks.toml").unlink()
        self.assertEqual(self._status()[0], doctor.WARN)

    def test_a_changed_default_branch_makes_it_stale(self) -> None:
        self._activate()
        (self.up / ".pre-commit-config.yaml").write_text("repos: [newer]\n", encoding="utf-8")
        _git(self.up, "commit", "-qam", "newer config")
        _git(self.clone, "fetch", "-q", "origin")
        status, hint = self._status()
        self.assertEqual(status, doctor.WARN)
        self.assertIn("stale or modified", hint)
        self.assertIn("secret-guard.yaml", hint)

    def test_a_non_executable_hook_is_not_active(self) -> None:
        self._activate()
        (self.d / "hooks" / "pre-commit").chmod(0o644)
        self.assertIn("not active", self._status()[1])

    def test_a_symlinked_artifact_warns(self) -> None:
        self._activate()
        runner = self.d / "secret-guard-run"
        moved = self.tmp / "runner-copy"
        runner.rename(moved)
        runner.symlink_to(moved)
        self.assertIn("symlink", self._status()[1])

    def test_hooks_path_rules(self) -> None:
        self._activate()
        _git(self.clone, "config", "core.hooksPath", "")
        self.assertIn("set but empty", self._status()[1])
        _git(self.clone, "config", "core.hooksPath", ".githooks")
        self.assertIn("relative", self._status()[1])
        inside = self.clone / "hooks-in-tree"
        inside.mkdir()
        _git(self.clone, "config", "core.hooksPath", str(inside))
        self.assertIn("passes through a work tree", self._status()[1])
        ext = self.tmp / "ext-hooks"
        ext.mkdir()
        (ext / "pre-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (ext / "pre-commit").chmod(0o755)
        _git(self.clone, "config", "core.hooksPath", str(ext))
        self.assertIn("not active", self._status()[1])
        (ext / "pre-commit").write_text(f"#!/bin/sh\n{doctor._GUARD_REQ}\n", encoding="utf-8")
        self.assertEqual(self._status(), (doctor.OK, ""))

    def test_an_unreadable_default_branch_warns(self) -> None:
        _git(self.clone, "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
        self.assertIn("cannot read the default branch", self._status()[1])

    def test_without_pre_commit_it_cannot_verify(self) -> None:
        self._activate()
        with mock.patch.object(doctor.shutil, "which", return_value=None):
            self.assertIn("cannot verify", self._status()[1])

    def test_doctor_reports_each_target_checkout(self) -> None:
        root = self.tmp / "instance"
        root.mkdir()
        cfg = _load(root, f'[publisher.checkouts]\n"org/clone" = "{self.clone}"\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            doctor.run(cfg)
        self.assertIn("secret guard (clone)", out.getvalue())
        self.assertIn("not active", out.getvalue())

    def test_an_intermediate_checkout_symlink_in_hooks_path_warns(self) -> None:
        self._activate()
        ext = self.tmp / "ext-hooks"
        ext.mkdir()
        (ext / "pre-commit").write_text(f"#!/bin/sh\n{doctor._GUARD_REQ}\n", encoding="utf-8")
        (ext / "pre-commit").chmod(0o755)
        (self.clone / "link").symlink_to(ext)          # tracked-looking link in the checkout
        _git(self.clone, "config", "core.hooksPath", str(self.clone / "link"))
        self.assertIn("passes through a work tree", self._status()[1])

    def test_dot_dot_through_a_checkout_directory_warns(self) -> None:
        self._activate()
        ext = self.tmp / "ext-hooks"
        ext.mkdir()
        (ext / "pre-commit").write_text(f"#!/bin/sh\n{doctor._GUARD_REQ}\n", encoding="utf-8")
        (ext / "pre-commit").chmod(0o755)
        (self.clone / "pivot").mkdir()
        _git(self.clone, "config", "core.hooksPath", f"{self.clone}/pivot/../../ext-hooks")
        self.assertIn("passes through a work tree", self._status()[1])

    def test_a_worktree_hooks_path_override_warns(self) -> None:
        self._activate()
        _git(self.clone, "config", "extensions.worktreeConfig", "true")
        wt = self.tmp / "linked"
        _git(self.clone, "worktree", "add", "-q", str(wt), "-b", "linked")
        _git(wt, "config", "--worktree", "core.hooksPath", "")
        self._assert_names("linked")

    # Activation's worktree rule: each worktree's effective core.hooksPath, read through its own
    # git directory, must be written exactly as the one here. Each divergence is added after
    # activating, because activation refuses a clone that already has one.
    def _assert_names(self, name: str, shown: str = "") -> str:
        """Doctor warns and names the git directory worktrees/<name> (as ``shown``, if given)
        and no other, and activation refuses, naming it too. Returns doctor's hint."""
        gitdir = str(self.d.resolve() / "worktrees" / name)
        status, hint = self._status()
        self.assertEqual(status, doctor.WARN, hint)
        self.assertIn("resolve core.hooksPath differently from here", hint)
        self.assertIn(f"({shown or gitdir})", hint)
        self.assertIn(gitdir, self._activate(refused=True))
        return hint

    def _linked(self, name: str = "linked", branch: str = "linked") -> Path:
        wt = self.tmp.resolve() / name
        _git(self.clone, "worktree", "add", "-q", str(wt), "-b", branch)
        return wt

    def _include(self, condition: str, value: str | bytes | Path) -> None:
        """Set core.hooksPath to ``value``, byte for byte, where includeIf ``condition`` holds."""
        inc = self.tmp / "inc.cfg"
        inc.write_bytes(b"[core]\n\thooksPath = " + os.fsencode(value) + b"\n")
        _git(self.clone, "config", f"includeIf.{condition}.path", str(inc))

    def _ext_hooks(self) -> Path:
        """Point core.hooksPath here at an outside directory whose hook runs the guard."""
        ext = self.tmp.resolve() / "ext-hooks"
        ext.mkdir()
        (ext / "pre-commit").write_text(f"#!/bin/sh\n{doctor._GUARD_REQ}\n", encoding="utf-8")
        (ext / "pre-commit").chmod(0o755)
        _git(self.clone, "config", "core.hooksPath", str(ext))
        return ext

    def test_a_gitdir_include_in_a_worktree_warns(self) -> None:
        self._activate()
        wt = self._linked()
        self._include(f"gitdir:{self.d.resolve() / 'worktrees' / 'linked'}", self.tmp / "elsewhere")
        self._assert_names("linked")
        shutil.rmtree(wt)          # read through the git directory: a missing checkout still counts
        self._assert_names("linked")

    def test_an_onbranch_include_in_a_worktree_warns(self) -> None:
        self._activate()
        self._linked()
        self._include("onbranch:linked", self.tmp / "elsewhere")
        self._assert_names("linked")

    def test_a_dot_prefixed_worktree_git_dir_is_checked(self) -> None:
        self._activate()
        wt = self._linked(".topic", "topic")             # git names its git directory -topic
        worktrees = self.d.resolve() / "worktrees"
        (worktrees / "-topic").rename(worktrees / ".topic")
        (wt / ".git").write_text(f"gitdir: {worktrees / '.topic'}\n", encoding="utf-8")
        _git(wt, "status", "--short")                     # git still accepts the worktree
        self._include(f"gitdir:{worktrees / '.topic'}", self.tmp / "elsewhere")
        self._assert_names(".topic")

    def test_a_trailing_slash_difference_warns(self) -> None:
        self._activate()
        ext = self._ext_hooks()
        self._linked()
        (self.d / "worktrees" / "stray").mkdir()          # no gitdir file: not a worktree
        self.assertEqual(self._status(), (doctor.OK, ""))  # the worktree inherits the value
        self._include(f"gitdir:{self.d.resolve() / 'worktrees' / 'linked'}", f"{ext}/")
        self._assert_names("linked")

    def test_a_worktree_value_that_cannot_be_expanded_warns(self) -> None:
        self._activate()
        self._linked()
        self._include(f"gitdir:{self.d.resolve() / 'worktrees' / 'linked'}", "~nosuchuserzz/h")
        self._assert_names("linked")

    def test_a_carriage_return_ending_the_worktree_value_warns(self) -> None:
        # Git keeps a quoted trailing CR; a text-mode read (universal newlines) would drop it.
        self._activate()
        ext = self._ext_hooks()
        self._linked()
        self._include(f"gitdir:{self.d.resolve() / 'worktrees' / 'linked'}",
                      b'"' + os.fsencode(ext) + b'\r"')
        self._assert_names("linked")

    def test_a_worktree_value_that_is_not_utf8_warns(self) -> None:
        self._activate()
        ext = self._ext_hooks()
        self._linked()
        self._include(f"gitdir:{self.d.resolve() / 'worktrees' / 'linked'}",
                      os.fsencode(ext) + b"\xff")
        self._assert_names("linked")

    def test_a_git_directory_name_that_is_not_utf8_is_named_printably(self) -> None:
        # Git keeps such a byte in a worktree's name; the hint escapes it, so the row prints.
        self._activate()
        name = os.fsdecode(b"caf\xe9")
        try:
            (self.tmp / f"probe-{name}").mkdir()
        except OSError:
            self.skipTest("this file system refuses a name that is not UTF-8")
        self._linked(name, "cafe")
        self._include(f"gitdir:{self.d.resolve() / 'worktrees' / name}", self.tmp / "elsewhere")
        hint = self._assert_names(name, shown=f"{self.d.resolve()}/worktrees/caf\\xe9")
        hint.encode("utf-8")                             # no lone surrogate reaches print()

    def _bare(self, base: Path, name: str = "bare.git") -> Path:
        """Make ``base/name`` a bare clone with the linked worktrees ``base/wt`` (the clone under
        test, where activation runs) and ``base/wt2``; returns the bare directory."""
        base.mkdir(exist_ok=True)
        bare = base / name
        _git(base, "clone", "-q", "--bare", str(self.up), str(bare))
        _git(bare, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        _git(bare, "fetch", "-q", "origin")
        _git(bare, "remote", "set-head", "origin", "-a")
        for wt in ("wt", "wt2"):
            _git(bare, "worktree", "add", "-q", str(base / wt), "-b", wt, "origin/main")
        self.clone, self.d = base / "wt", bare
        return bare

    def test_a_bare_repository_directory_is_never_named(self) -> None:
        import subprocess
        bare = self._bare(self.tmp.resolve())
        self._activate()
        self.assertEqual(self._status(), (doctor.OK, ""))
        self._include(f"gitdir:{bare}", self.tmp / "elsewhere")
        read = [subprocess.run(["git", "--git-dir", str(g), "config", "--get", "core.hooksPath"],
                               capture_output=True, text=True).stdout
                for g in (bare, bare / "worktrees" / "wt", bare / "worktrees" / "wt2")]
        self.assertEqual(read, [f"{self.tmp / 'elsewhere'}\n", "", ""])  # only the bare dir has it
        self._activate()                                    # which activation accepts
        self.assertEqual(self._status(), (doctor.OK, ""))

    def test_the_linked_worktrees_of_a_bare_repository_are_compared(self) -> None:
        # Only its own directory is skipped. Read through the common git directory exactly as Git
        # prints it: trimmed or read as text, a name ending in a space or a CR is another
        # directory, or none, and no worktree of this one would be checked. The hint escapes
        # the CR, so it cannot overwrite the row.
        cases = (("bare.git", "bare.git"), ("bare.git ", "bare.git "),
                 ("bare.git\r", "bare.git\\r"))
        for i, (name, shown) in enumerate(cases):
            with self.subTest(name=name):
                bare = self._bare(self.tmp.resolve() / str(i), name)
                self._activate()
                self.assertEqual(self._status(), (doctor.OK, ""))
                self._include(f"gitdir:{bare / 'worktrees' / 'wt2'}", self.tmp / "elsewhere")
                self._assert_names("wt2", shown=f"{bare.parent}/{shown}/worktrees/wt2")

    def test_an_unused_default_hooks_symlink_is_ignored_with_external_hooks_path(self) -> None:
        self._activate()
        ext = self.tmp / "ext-hooks"
        ext.mkdir()
        (ext / "pre-commit").write_text(f"#!/bin/sh\n{doctor._GUARD_REQ}\n", encoding="utf-8")
        (ext / "pre-commit").chmod(0o755)
        _git(self.clone, "config", "core.hooksPath", str(ext))
        moved = self.tmp / "old-hooks"
        (self.d / "hooks").rename(moved)
        (self.d / "hooks").symlink_to(moved)
        self.assertEqual(self._status(), (doctor.OK, ""))

    def test_a_moved_remote_default_branch_warns(self) -> None:
        self._activate()
        (self.up / "other").write_text("x\n", encoding="utf-8")
        _git(self.up, "add", "other")
        _git(self.up, "commit", "-qm", "moved on")     # not fetched by the clone
        self.assertIn("moved since the last fetch", self._status()[1])

    def test_an_unreachable_remote_cannot_confirm(self) -> None:
        self._activate()
        _git(self.clone, "remote", "set-url", "origin", str(self.tmp / "gone"))
        self.assertIn("could not be asked", self._status()[1])

    def test_a_guard_added_after_the_last_fetch_is_reported(self) -> None:
        plain_up = self.tmp / "plain-up"
        plain_up.mkdir()
        _git(plain_up, "init", "-q")
        (plain_up / "x").write_text("x\n", encoding="utf-8")
        _git(plain_up, "add", "x")
        _git(plain_up, "commit", "-qm", "x")
        clone = self.tmp / "plain-clone"
        _git(self.tmp, "clone", "-q", str(plain_up), str(clone))
        self.assertIsNone(doctor.secret_guard_status(clone))
        (plain_up / ".secret-guard").mkdir()
        shutil.copy(GUARD_SCRIPT, plain_up / ".secret-guard" / "activate.sh")
        _git(plain_up, "add", ".")
        _git(plain_up, "commit", "-qm", "guard")
        self.assertIn("may ship the guard", doctor.secret_guard_status(clone)[1])

    def test_a_pre_commit_inside_the_clone_is_rejected(self) -> None:
        self._activate()
        inside = self.clone / ".venv" / "bin"
        inside.mkdir(parents=True)
        (inside / "pre-commit").symlink_to(self.tmp / "bin" / "pre-commit")
        with mock.patch.dict(os.environ, {"PATH": f"{inside}{os.pathsep}{os.environ['PATH']}"}):
            self.assertIn("in a checkout of this repository", self._status()[1])

    def test_an_unapproved_legacy_hook_warns(self) -> None:
        self._activate()
        legacy = self.d / "hooks" / "pre-commit.legacy"
        legacy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        legacy.chmod(0o755)
        self.assertIn("pre-commit.legacy is not approved", self._status()[1])

    def test_a_temp_dir_failure_is_a_warning_not_a_crash(self) -> None:
        self._activate()
        with mock.patch.object(doctor.tempfile, "mkdtemp", side_effect=OSError("disk full")):
            status, hint = self._status()
        self.assertEqual(status, doctor.WARN)
        self.assertIn("cannot verify", hint)

    def test_an_outside_link_through_a_checkout_link_back_outside_warns(self) -> None:
        self._activate()
        ext = self.tmp / "ext-hooks"
        ext.mkdir()
        (ext / "pre-commit").write_text(f"#!/bin/sh\n{doctor._GUARD_REQ}\n", encoding="utf-8")
        (ext / "pre-commit").chmod(0o755)
        (self.clone / "pivot").symlink_to(ext)            # checkout link, points back outside
        alias = self.tmp / "alias"
        alias.symlink_to(self.clone / "pivot")           # outside link to the checkout link
        _git(self.clone, "config", "core.hooksPath", str(alias))
        self.assertIn("passes through a work tree", self._status()[1])
        _git(self.clone, "config", "core.hooksPath", str(ext))
        self.assertEqual(self._status(), (doctor.OK, ""))   # the direct path stays fine

    def test_an_approved_legacy_hook_must_stay_executable(self) -> None:
        import subprocess
        legacy = self.d / "hooks" / "pre-commit.legacy"
        legacy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        legacy.chmod(0o755)
        script = (self.up / ".secret-guard" / "activate.sh").read_text(encoding="utf-8")
        r = subprocess.run(["/bin/sh", "-c", script, "activate", "--approve-legacy"], cwd=self.clone,
                           capture_output=True, text=True, env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self._status(), (doctor.OK, ""))
        legacy.chmod(0o644)
        self.assertIn("not executable", self._status()[1])

    # Every name a secret-guard hint inserts is escaped by _printable_path's rule, applied to the
    # value as doctor holds it, so a name cannot garble or forge a line of the report (#1181).
    # The names are written as escape sequences, so no raw control or bidi character sits in
    # this file, and each hint is checked printable before it is compared: a failure then
    # prints the hint escaped, through repr(), not raw into the test log.
    def _assert_printable(self, hint: str) -> None:
        self.assertTrue(hint.isprintable(), repr(hint))
        hint.encode("utf-8")                             # no lone surrogate reaches print()

    def _name_or_skip(self, raw: bytes) -> str:
        """``raw`` as a path component, or skip when this file system refuses it."""
        name = os.fsdecode(raw)
        try:
            (self.tmp / f"probe-{name}").mkdir(exist_ok=True)
        except OSError:
            self.skipTest(f"this file system refuses the name {raw!r}")
        return name

    def test_a_symlinked_artifact_names_the_git_directory_printably(self) -> None:
        cases = ((b"bare.git", "bare.git"), (b"bare.git\x1b[2K", "bare.git\\x1b[2K"),
                 (b"bare.git\r", "bare.git\\r"), (b"bare\xe9.git", "bare\\xe9.git"))
        for i, (raw, shown) in enumerate(cases):
            with self.subTest(name=raw):
                bare = self._bare(self.tmp.resolve() / str(i), self._name_or_skip(raw))
                self._activate()
                runner = self.d / "secret-guard-run"
                moved = self.tmp / f"runner-copy-{i}"
                runner.rename(moved)
                runner.symlink_to(moved)
                status, hint = self._status()
                self.assertEqual(status, doctor.WARN, repr(hint))
                self._assert_printable(hint)
                self.assertEqual(hint, f"secret-guard-run in {bare.parent}/{shown} is a symlink; "
                                       f"run there: {doctor.GUARD_ACTIVATE}")

    def test_a_relative_hooks_path_is_named_printably_and_as_written(self) -> None:
        self._activate()
        # ./hooks/ is printed as written, not normalized to hooks as Path("./hooks/") would be.
        # \u202e is RIGHT-TO-LEFT OVERRIDE, a format character.
        for value, shown in (("./hooks/", "./hooks/"), ("rel\x1b[2Khooks", "rel\\x1b[2Khooks"),
                             ("rel\u202ehooks", "rel\\u202ehooks")):
            with self.subTest(value=value):
                _git(self.clone, "config", "core.hooksPath", value)
                status, hint = self._status()
                self.assertEqual(status, doctor.WARN, repr(hint))
                self._assert_printable(hint)
                self.assertEqual(hint, f"core.hooksPath ({shown}) is relative or passes through a "
                                       "work tree, where a branch could replace the hook; run "
                                       f"there: {doctor.GUARD_ACTIVATE}")

    def _pre_commit_hint(self, which: str, shown: str) -> str:
        return (f"the pre-commit {which} ({shown}) is in a checkout of this repository, where a "
                "branch can replace it; put the pipx one first on PATH, then run there: "
                f"{doctor.GUARD_ACTIVATE}")

    def test_a_pre_commit_on_path_in_the_clone_is_named_printably(self) -> None:
        self._activate()
        cases = ((b".venv", ".venv"), (b".venv\x1b[2K", ".venv\\x1b[2K"),
                 (b".venv\xe9", ".venv\\xe9"))
        for raw, shown in cases:
            with self.subTest(name=raw):
                inside = self.clone / self._name_or_skip(raw) / "bin"
                inside.mkdir(parents=True)
                (inside / "pre-commit").symlink_to(self.tmp / "bin" / "pre-commit")
                with mock.patch.dict(os.environ,
                                     {"PATH": f"{inside}{os.pathsep}{os.environ['PATH']}"}):
                    status, hint = self._status()
                self.assertEqual(status, doctor.WARN, repr(hint))
                self._assert_printable(hint)
                self.assertEqual(hint, self._pre_commit_hint(
                    "on PATH", f"{self.clone}/{shown}/bin/pre-commit"))

    def test_a_recorded_pre_commit_in_the_clone_is_named_printably(self) -> None:
        # Recorded is read with errors="replace": a bad byte is already U+FFFD (written \ufffd
        # below), which is printable and is kept as it is.
        self._activate()
        recorded = self.d / "secret-guard-pre-commit"
        for raw, shown in ((b"tool", "tool"), (b"tool\x1b[2K", "tool\\x1b[2K"),
                           (b"tool\xe9", "tool\ufffd")):
            with self.subTest(name=raw):
                recorded.write_bytes(os.fsencode(self.clone) + b"/" + raw + b"/pre-commit\n")
                status, hint = self._status()
                self.assertEqual(status, doctor.WARN, repr(hint))
                self._assert_printable(hint)
                self.assertEqual(hint, self._pre_commit_hint(
                    "recorded", f"{self.clone}/{shown}/pre-commit"))

    # Activation's newline rule (#1182): it reads core.hooksPath as `config --path` bytes minus
    # one trailing newline and refuses any newline left, before its other core.hooksPath rules.
    def _set_hooks_path_raw(self, written: bytes) -> None:
        """Write core.hooksPath into the clone's config as ``"<written>"``, byte for byte, so a
        quoted escape such as ``\\n`` reaches Git as written."""
        _git(self.clone, "config", "--unset-all", "core.hooksPath")
        with (self.d / "config").open("ab") as f:
            f.write(b'[core]\n\thooksPath = "' + written + b'"\n')

    def _assert_newline(self, ext: Path) -> None:
        """Doctor warns with the guard's newline reason, on one line and naming no value, and
        activation refuses the same state for that reason."""
        status, hint = self._status()
        self.assertEqual(status, doctor.WARN, repr(hint))
        self.assertIn("core.hooksPath contains a newline", hint)
        self.assertIn("set a plain absolute path", hint)
        self.assertTrue(hint.endswith(doctor.GUARD_ACTIVATE), hint)
        self.assertNotIn("\n", hint)
        self.assertNotIn(str(ext), hint)
        self.assertIn("contains a newline", self._activate(refused=True))

    def test_a_trailing_newline_in_hooks_path_warns(self) -> None:
        self._activate()
        ext = self._ext_hooks()
        self.assertEqual(self._status(), (doctor.OK, ""))
        self._set_hooks_path_raw(os.fsencode(ext) + b"\\n")
        self._assert_newline(ext)

    def test_a_newline_inside_hooks_path_warns(self) -> None:
        self._activate()
        ext = self._ext_hooks()
        self._set_hooks_path_raw(os.fsencode(ext) + b"\\nx")
        self._assert_newline(ext)

    def test_a_hooks_path_of_only_a_newline_warns_as_a_newline(self) -> None:
        self._activate()
        ext = self._ext_hooks()
        self._set_hooks_path_raw(b"\\n")
        self._assert_newline(ext)

    def test_a_newline_in_hooks_path_comes_before_a_diverging_worktree(self) -> None:
        self._activate()
        ext = self._ext_hooks()
        self._linked()
        self._set_hooks_path_raw(os.fsencode(ext) + b"\\n")
        self._include(f"gitdir:{self.d.resolve() / 'worktrees' / 'linked'}", self.tmp / "elsewhere")
        self.assertEqual(doctor._worktree_divergence(self.clone, self.d.resolve()),
                         [self.d.resolve() / "worktrees" / "linked"])
        self._assert_newline(ext)

    def test_a_carriage_return_in_hooks_path_is_not_a_newline(self) -> None:
        # Git prints such a value as ...\r\n; a text-mode read turns that into ...\n.
        self._activate()
        ext = self._ext_hooks()
        for written in (os.fsencode(ext) + b"\r", os.fsencode(ext) + b"\rx"):
            with self.subTest(written=written):
                self._set_hooks_path_raw(written)
                self.assertNotIn("contains a newline", self._status()[1])


class ReviewerVendor(unittest.TestCase):
    """The "reviewer vendor" row (#710): `pdca doctor` fails a Check reviewer of the builder's
    own vendor family, REQUIRED, unless `[leaves.reviewer] same_family_reason` records why.

    The leaves' argv name CLIs that exist nowhere: plain, non-required MISSING rows. The posture
    rows (#917) and the sandbox dependency rows (#289, #950) are kept out: the host decides them.
    """

    _REASON = "single-vendor org; reviewed by hand, see ADR-x"

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for name, answer in (("_check_leaf_readings", []), ("_sandbox_expected", False)):
            patched = mock.patch.object(doctor, name, return_value=answer)
            patched.start()
            self.addCleanup(patched.stop)

    def _cfg(self, builder: str, reviewer: str, extra: str = "", builder_mode: str = "command",
             reviewer_mode: str = "command", err: io.StringIO | None = None) -> Config:
        (self.tmp / "pdca.toml").write_text(
            '[project]\ndefault_branch = "main"\n'
            f'[leaves.builder]\nmode = "{builder_mode}"\n{builder}'
            'argv = ["no-such-builder-cli-710"]\n'
            f'[leaves.reviewer]\nmode = "{reviewer_mode}"\n{reviewer}'
            'argv = ["no-such-reviewer-cli-710"]\n' + extra, encoding="utf-8")
        with mock.patch.dict(os.environ), contextlib.redirect_stderr(err or io.StringIO()):
            os.environ.pop("PDCA_LEAVES_MODE", None)
            return Config.load(self.tmp)

    def _row(self, cfg: Config) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = doctor.run(cfg)
        rows = [ln for ln in out.getvalue().splitlines() if "reviewer vendor" in ln]
        self.assertLessEqual(len(rows), 1, out.getvalue())
        return rc, rows[0] if rows else ""

    def test_same_family_is_a_required_failure(self) -> None:
        for fam, rev in (("codex", 'family = "codex"\n'), ("Claude", 'family = " claude "\n'),
                         ("claude", "")):   # an unset reviewer family is claude
            with self.subTest(builder=fam, reviewer=rev):
                rc, row = self._row(self._cfg(f'family = "{fam}"\n', rev))
                self.assertTrue(row.startswith(doctor.MISSING), row)
                self.assertIn("same_family_reason", row)
                self.assertEqual(rc, 1)

    def test_a_recorded_reason_makes_it_a_warn_quoting_it(self) -> None:
        rc, row = self._row(self._cfg('family = "codex"\n', 'family = "codex"\n'
                                      f'same_family_reason = "{self._REASON}"\n'))
        self.assertTrue(row.startswith(doctor.WARN), row)
        self.assertIn(self._REASON, row)
        self.assertEqual(rc, 0)

    def test_a_blank_or_non_string_reason_counts_as_absent(self) -> None:
        for literal in ('"   "', "true", "3"):
            with self.subTest(reason=literal):
                err = io.StringIO()
                rc, row = self._row(self._cfg(
                    'family = "codex"\n',
                    f'family = "codex"\nsame_family_reason = {literal}\n', err=err))
                self.assertIn("config: [leaves.reviewer] same_family_reason", err.getvalue())
                self.assertTrue(row.startswith(doctor.MISSING), row)
                self.assertEqual(rc, 1)

    def test_different_families_are_ok_with_or_without_a_reason(self) -> None:
        for builder, extra in (("claude", ""), ("other", ""),
                               ("claude", f'same_family_reason = "{self._REASON}"\n')):
            with self.subTest(builder=builder, reason=bool(extra)):
                err = io.StringIO()
                rc, row = self._row(self._cfg(f'family = "{builder}"\n',
                                              'family = "codex"\n' + extra, err=err))
                self.assertTrue(row.startswith(doctor.OK), row)
                self.assertEqual(rc, 0)
                self.assertNotIn("same_family_reason", err.getvalue())

    def test_a_vendor_that_cannot_be_told_is_a_warn_not_required(self) -> None:
        for builder, reviewer in (("", 'family = "codex"\n'),          # builder family unset
                                  ('family = "other"\n', 'family = "other"\n'),
                                  ('family = "generic"\n', 'family = " Generic"\n')):
            with self.subTest(builder=builder, reviewer=reviewer):
                rc, row = self._row(self._cfg(builder, reviewer))
                self.assertTrue(row.startswith(doctor.WARN), row)
                self.assertIn("cannot tell", row)
                self.assertEqual(rc, 0)

    def test_a_stub_on_either_side_gives_no_row(self) -> None:
        for bm, rm in (("stub", "command"), ("command", "stub")):
            with self.subTest(builder=bm, reviewer=rm):
                _, row = self._row(self._cfg('family = "codex"\n', 'family = "codex"\n',
                                             builder_mode=bm, reviewer_mode=rm))
                self.assertEqual(row, "")

    def test_a_builder_rung_not_known_to_be_another_vendor_is_a_warn_naming_it(self) -> None:
        # Each rung read as Do builds it: an empty `family`, or one that is no string, is unknown,
        # not the base builder's; only an absent one is inherited.
        for spec, verdict in (('family = "codex"\n', doctor.WARN), ('family = ""\n', doctor.WARN),
                              ('family = "  "\n', doctor.WARN), ("family = 3\n", doctor.WARN),
                              ("", doctor.OK),
                              ('family = "codex"\nmode = "stub"\n', doctor.OK)):
            for kind in ("builder_variant", "builder_escalation"):
                with self.subTest(spec=spec, kind=kind):
                    rc, row = self._row(self._cfg(
                        'family = "claude"\n', 'family = "codex"\n',
                        f'[[leaves.{kind}]]\nmodel = "rung"\n{spec}'
                        'argv = ["no-such-rung-cli-710"]\n'))
                    self.assertTrue(row.startswith(verdict), row)
                    self.assertEqual(f"[[leaves.{kind}]] rung" in row, verdict == doctor.WARN)
                    self.assertEqual(rc, 0)
