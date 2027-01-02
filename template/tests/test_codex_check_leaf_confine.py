"""A codex Check leaf runs under the harness's credential read deny, or it does not run (#981).

Before: a codex reviewer or advisory re-ran the bundle's untrusted tests under ``codex exec
--sandbox workspace-write``, which confines writes and not reads. The harness's deny went into a
claude settings file codex never reads, so a test in the patch could read ``~/.config/gh``,
``~/.ssh`` or ``~/.codex``. Now, for the reviewer AND an advisory:

* ``LiveCodex`` (a): the real ``codex``, spawned by the real Check site with the template's argv
  and pointed at a loopback stand-in for the MODEL, cannot read a decoy credential, still writes
  its cwd and a temp dir, has no denied variable set, and runs no escalated command. codex itself
  still logs in with the variables its commands are not given. It skips where ``codex`` is missing
  or its own sandbox cannot start, so a run that skipped it has shown nothing about codex itself;
* ``ComposedArgv`` (b): the argv carries every location the claude seed denies, and nothing that
  lets the leaf out of the policy. These and the cells below run a fake ``codex`` on PATH, which
  records its calls; ``codex sandbox`` in it follows the options it is given (:data:`_FAKE`), so
  a policy left off the argv fails here too. It is no evidence that codex enforces anything;
* ``NotSpawned`` (c): when ``codex sandbox`` does not show that the policy holds, or the argv or
  the flow's environment could undo it, ``codex exec`` is never called, and that is filed as a
  refused claude leaf is (#936);
* ``DoctorRow`` (d): ``pdca doctor`` says so, by the same check.

Everything is driven through ``leaves._run_review_sandboxed`` / ``_run_advisory_sandboxed`` and
``doctor.run``, on a fake home. Nothing this change adds is imported, so with the production
change reverted every cell still loads and fails on an assertion.

Run from the template root:  PYTHONPATH=src python3 -m unittest tests.test_codex_check_leaf_confine
"""

from __future__ import annotations

import fcntl
import http.server
import io
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pdca_harness import assemble, doctor, leaf_confine, leaves, state
from pdca_harness.config import Config, LeafConfig

#: The template's default reviewer argv (`pdca.toml.jinja`, `reviewer_family == "codex"`).
TEMPLATE_ARGV = ["codex", "exec", "--sandbox", "workspace-write", "--skip-git-repo-check"]
SITES = ("review", "advisory")
DECOY = "decoy-login-of-the-operator"
FLOW_SECRET = "decoy-variable-of-the-flow"
#: What `codex exec` can be logged in with by the flow: codex itself must get these, and none of the
#: commands it runs may.
LOGIN = {"CODEX_API_KEY": "decoy-key-of-codex", "CODEX_ACCESS_TOKEN": "at-decoy-token-of-codex"}

#: The fake `codex`. It logs each call, with the login it was given. `exec`, or anything else but
#: `sandbox`, writes both sites' artifacts, after dying without a word as often as told: a leaf
#: that should not have been spawned ends well and at once. `sandbox` does what its place in the
#: list says: "keep" runs the command under the options it was given (a permission profile's denies
#: and `shell_environment_policy`, read from them and from `$CODEX_HOME/config.toml`, as codex
#: merges the two), by handing it a path that opens nothing for each denied one. It isolates
#: nothing, but like codex-cli 0.179.0 on Linux it starts no command when a denied path is one that
#: cannot be mounted over (`mount`). "ignore" runs the command as it stands, "error", "mount" and
#: "hang" do not run it, and "die" ends badly after it ran under the options.
_FAKE = r'''
import fcntl, json, os, pathlib, re, subprocess, sys, tomllib

here = pathlib.Path(__file__).resolve().parent
words = sys.argv[1:]
log = here / "calls.jsonl"
before = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
login = {name: os.environ[name] for name in ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN")
         if name in os.environ}
with open(log, "a", encoding="utf-8") as out:
    out.write(json.dumps({"argv": words, "cwd": os.getcwd(), "login": login}) + "\n")
does = json.loads((here / "does.json").read_text())
nth = sum(call["argv"][:1] == words[:1] for call in before)

if words[:1] == ["login"]:
    sys.exit(0)
if words[:1] != ["sandbox"]:
    sys.stdin.read()
    if nth < does["exec_dies"]:
        sys.exit(1)
    for name in ("check-review.md", "check-advisory-lens.md"):
        pathlib.Path(name).write_text("ok\n")
    sys.exit(0)
how = does["sandbox"][min(nth, len(does["sandbox"]) - 1)]
cut = words.index("--")
options, command = words[1:cut], words[cut + 1:]
unmounted = ("bwrap: Can't bind mount /bindfile on /newroot{}: Unable to mount source on "
             "destination: No such file or directory")
if how == "error":
    sys.exit("Error: unknown configuration field `default_permissions`")
if how == "mount":
    sys.exit(unmounted.format("/home/u/.cargo"))
if how == "hang":
    held = open(here / "held", "w")                        # …for as long as either runs
    fcntl.flock(held, fcntl.LOCK_EX)
    subprocess.Popen(["sleep", "300"], pass_fds=[held.fileno()]).wait()
env = dict(os.environ)
if how in ("keep", "die"):
    table = {}

    def merge(into, text):
        try:
            new = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return
        def deep(a, b):
            for key, value in b.items():
                if isinstance(value, dict) and isinstance(a.get(key), dict):
                    deep(a[key], value)
                else:
                    a[key] = value
        deep(into, new)

    config = pathlib.Path(os.environ.get("CODEX_HOME", "/nowhere"), "config.toml")
    if config.exists():
        merge(table, config.read_text())
    for flag, value in zip(options, options[1:]):
        if flag in ("-c", "--config"):
            merge(table, value)
    profile = table.get("permissions", {}).get(table.get("default_permissions", ""), {})
    policy = table.get("shell_environment_policy", {})
    files = profile.get("filesystem", {})
    denied = [p for p, access in files.items() if access == "deny"]
    roots = [os.path.realpath(root) for name, root in (
        (":workspace_roots", "."), (":tmpdir", os.environ.get("TMPDIR", "/tmp")),
        (":slash_tmp", "/tmp")) if name in files]

    def mount():
        """codex mounts over each denied path that is there. Below a directory a command may write
        in, it does so for a missing one too, over the first part of it that is missing: by a file
        bubblewrap has unlinked by the time a second path wants to go there. And below such a
        directory it takes no path through a symlink, a file, or a directory it may not search."""
        over, broken = set(), "error building bubblewrap command: {} (os error {})"
        for path in denied:
            if re.search(r"[*?[]", path):
                continue
            writable, at = any(path.startswith(root + "/") for root in roots), ""
            for name in path.split("/")[1:]:
                if at and writable and not os.path.isdir(at):
                    sys.exit(broken.format("Not a directory", 20))
                if at and writable and not os.access(at, os.X_OK):
                    sys.exit(broken.format("Permission denied", 13))
                at += "/" + name
                if writable and os.path.islink(at):
                    sys.exit(f"cannot enforce sandbox deny-read path {path} because it crosses "
                             f"writable symlink {at}")
                if not os.path.lexists(at):
                    break
            if at in over:
                sys.exit(unmounted.format(at))
            if writable or os.path.lexists(at):
                over.add(at)

    def opens_nothing(path):
        real = os.path.realpath(path)
        for entry in denied:
            if re.search(r"[*?[]", entry):
                spelt = re.escape(entry).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
                if re.fullmatch(spelt.replace(r"\?", "[^/]"), real):
                    return True
            elif real == entry or real.startswith(entry.rstrip("/") + "/"):
                return True
        return False

    mount()
    if opens_nothing(__file__):
        sys.exit(f"bwrap: execvp {__file__}: Permission denied")   # it starts itself in there
    command = [os.devnull + "/denied" if word.startswith("/") and opens_nothing(word) else word
               for word in command]
    for name in policy.get("exclude", []):
        env.pop(name, None)
    env.update(policy.get("set", {}))
ended = subprocess.run(command, env=env).returncode
sys.exit(9 if how == "die" else ended)
'''


def fake_codex(where: Path) -> Path:
    """Put the fake `codex` in the directory ``where``, for its PATH entry. Its `sandbox` keeps
    to the policy and its `exec` ends well, until ``where / "does.json"`` says otherwise. Also
    what test_doctor.py runs its codex leaves on, so no row there answers for the host's own."""
    exe = where / "codex"
    exe.write_text(f"#!{sys.executable}\n{_FAKE}", encoding="utf-8")
    exe.chmod(0o755)
    (where / "does.json").write_text('{"sandbox": ["keep"], "exec_dies": 0}', encoding="utf-8")
    return exe


def _overrides(argv: list[str]) -> dict:
    """The table the `-c` overrides in ``argv`` make, up to a `--`, read as codex reads them: a
    value as TOML, and as plain text where it is none."""
    argv, lines = argv[:argv.index("--")] if "--" in argv else argv, []
    for flag, override in zip(argv, argv[1:]):
        if flag == "-c":
            try:
                tomllib.loads(override)
            except tomllib.TOMLDecodeError:
                key, _, value = override.partition("=")
                override = f"{key}={json.dumps(value)}"
            lines.append(override)
    return tomllib.loads("\n".join(lines))


def _profile(argv: list[str]) -> dict:
    """The permission profile ``argv`` puts codex under."""
    table = _overrides(argv)
    return table.get("permissions", {}).get(table.get("default_permissions", ""), {})


def _denies(argv: list[str], path: Path | str) -> bool:
    """Whether the profile in ``argv`` denies ``path``: itself, or with a directory it lies in."""
    real = os.path.realpath(path) + "/"
    return any(access == "deny" and real.startswith(entry.rstrip("/") + "/")
               for entry, access in _profile(argv).get("filesystem", {}).items())


class _Host(unittest.TestCase):
    """A fake operator's host: a home with a decoy login in it, a `$CODEX_HOME`, a temp root and
    an empty flow environment. The real home, which the password database names, is never read."""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="pdca-981-")))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home, self.codex_home, self.scratch, self.bin = (
            self.tmp / name for name in ("home", "codex-home", "scratch", "bin"))
        self.hosts = self.home / ".config" / "gh" / "hosts.yml"
        for made in (self.hosts.parent, self.codex_home, self.scratch, self.bin):
            made.mkdir(parents=True)
        self.hosts.write_text(f"oauth: {DECOY}\n", encoding="utf-8")
        self.enterContext(mock.patch.dict(os.environ, {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "HOME": str(self.home), "CODEX_HOME": str(self.codex_home),
            "TMPDIR": str(self.scratch), "GH_TOKEN": FLOW_SECRET}, clear=True))
        self.enterContext(mock.patch.object(tempfile, "tempdir", str(self.scratch)))
        try:
            shell = pwd.getpwuid(os.getuid()).pw_shell     # what a real codex starts for a command
        except KeyError:                                   # a container's made-up uid
            shell = ""
        self.enterContext(mock.patch("pwd.getpwuid", return_value=mock.Mock(
            pw_dir=str(self.home), pw_shell=shell)))
        self.cfg = Config(
            root=self.tmp / "instance", bundle_root=self.tmp / "instance" / "results",
            process_dir=self.tmp / "instance" / "process",
            templates_dir=self.tmp / "instance" / "templates", default_branch="main",
            tracker_system="github", tracker_url="", issue_id_example="#1",
            builder=LeafConfig(mode="stub", family="claude"),
            reviewer=LeafConfig(mode="stub", family="codex"))
        self.rows = 0

    @staticmethod
    def leaf(argv: list[str] | None = None, family: str = "codex", **keys) -> LeafConfig:
        return LeafConfig(mode="command", family=family,
                          argv=list(TEMPLATE_ARGV if argv is None else argv), **keys)

    def run_site(self, site: str, leaf: LeafConfig | None = None, *,
                 target: Path | None = None) -> dict:
        """One Check site over a fresh bundle, nothing between it and the `codex` on PATH.
        ``target`` is a checkout the leaf is grounded on as it is, with no copy made of it."""
        leaf = leaf or self.leaf()
        self.rows += 1
        d = self.cfg.bundle(f"ROW{self.rows}")
        d.mkdir(parents=True)
        (d / "brief.md").write_text("- **Slug:** x\n", encoding="utf-8")
        (d / "patch.diff").write_text("x\n", encoding="utf-8")
        (d / "check-gates.json").write_text('{"rows": []}\n', encoding="utf-8")
        self.cfg.reviewer = leaf
        said = io.StringIO()
        with mock.patch.object(leaves, "_reviewer_target", return_value=target), \
                mock.patch.object(leaves, "_reviewer_repo", return_value=None), \
                redirect_stderr(said), redirect_stdout(said):
            if site == "review":
                leaves._run_review_sandboxed(d, self.cfg)
            else:
                leaves._run_advisory_sandboxed(d, self.cfg, leaf, {"id": "lens"}, "lens")
        artifact = d / ("check-review.md" if site == "review" else "check-advisory-lens.md")
        log = (d / state.REVIEW_ERROR_LOG if site == "review"
               else leaves.advisory_error_log(d, "lens"))
        return {"d": d, "said": said.getvalue(),
                "artifact": artifact.read_text(encoding="utf-8") if artifact.exists() else "",
                "log": log.read_text(encoding="utf-8") if log.exists() else "",
                "settled": state.leaf_ran_and_failed(log)}


class _FakeCodex(_Host):
    """The host with the fake ``codex`` on its PATH. It also answers there for every other command
    a leaf below names: without the refusal, those would run, and the host's own `claude` or `npx`
    (which fetches a package by the name it is given) must not."""

    def setUp(self) -> None:
        super().setUp()
        codex = fake_codex(self.bin)
        for name in ("claude", "npx"):
            (self.bin / name).symlink_to(codex)
        self.enterContext(mock.patch.object(leaf_confine, "_CODEX_PROOF_SECONDS", 60, create=True))
        self.does()

    def does(self, *sandbox: str, exec_dies: int = 0) -> None:
        """Set what the fake's `sandbox` does, call by call (the last one repeats), and forget
        the calls so far. One that hangs is given a second to end."""
        leaf_confine._CODEX_PROOF_SECONDS = 1 if "hang" in sandbox else 60
        (self.bin / "does.json").write_text(json.dumps(
            {"sandbox": sandbox or ("keep",), "exec_dies": exec_dies}), encoding="utf-8")
        (self.bin / "calls.jsonl").write_text("", encoding="utf-8")

    def calls(self, what: str = "") -> list[dict]:
        """The fake's calls so far, in order; ``what`` keeps those of one subcommand."""
        lines = (self.bin / "calls.jsonl").read_text(encoding="utf-8").splitlines()
        return [call for call in map(json.loads, lines) if not what or call["argv"][:1] == [what]]

    def ran(self, site: str, leaf: LeafConfig | None = None, **kw) -> tuple[list[str], dict]:
        """The argv of the one `codex exec` of a leaf that ran, and :meth:`run_site`'s account."""
        self.does()
        got = self.run_site(site, leaf, **kw)
        self.assertEqual(got["artifact"], "ok\n", got["log"] or got["said"])
        spawned = self.calls("exec")
        self.assertEqual(len(spawned), 1, self.calls())
        return spawned[0]["argv"], got

    def refused(self, site: str, leaf: LeafConfig | None = None, *, says: tuple[str, ...] = (),
                never: tuple[str, ...] = (), **kw) -> dict:
        """:meth:`run_site`, asserting the leaf was NOT spawned and that this is filed: a settled
        error log that says each of ``says`` and none of ``never``, and a startup placeholder."""
        got = self.run_site(site, leaf, **kw)
        self.assertEqual(self.calls("exec"), [], "the leaf was spawned")
        self.assertTrue(got["settled"], got["log"] or got["said"])
        self.assertIn("did NOT spawn the leaf", got["log"])
        self.assertEqual(assemble.leaf_status(got["artifact"]), assemble.LEAF_STATUS_STARTUP)
        for text in says:
            self.assertIn(text, got["log"])
        for text in never:
            self.assertNotIn(text, got["log"] + got["artifact"] + got["said"])
        return got


class ComposedArgv(_FakeCodex):
    """(b) What the harness spawns a codex Check leaf with."""

    def assert_denies(self, argv: list[str]) -> None:
        """Every location the claude seed would deny here is denied by ``argv``'s profile, and
        there are some."""
        with redirect_stderr(io.StringIO()):
            want = leaf_confine._deny_credentials({})["sandbox"]["filesystem"]["denyRead"]
        self.assertTrue(want)
        self.assertEqual([path for path in want if not _denies(argv, path)], [],
                         "locations the composed argv does not deny")

    def test_the_template_argv_carries_the_whole_policy(self) -> None:
        for site in SITES:
            with self.subTest(site=site):
                argv, _ = self.ran(site)
                self.assert_denies(argv)
                self.assertEqual(_profile(argv)["filesystem"][str(self.hosts.parent)], "deny")
                table = _overrides(argv)
                self.assertEqual(table.get("approval_policy"), "never")
                self.assertEqual(table.get("approvals_reviewer"), "user")   # …if that is forbidden
                self.assertIs(table.get("allow_login_shell"), False)
                self.assertEqual(sorted(table["shell_environment_policy"]["exclude"]),
                                 sorted(leaves._DENIED_ENV_VARS))
                self.assertNotIn("network", _profile(argv))
                self.assertEqual(argv[:2], ["exec", "--skip-git-repo-check"])
                # A sandbox mode on the argv wins over the profile, silently: none is left.
                self.assertEqual([word for word in argv if word.startswith((
                    "-s", "--sandbox", "--dangerously", "--yolo", "--full-auto", "--setting"))], [])

    def test_codex_gets_its_own_login_and_the_policy_keeps_it_from_the_commands(self) -> None:
        for site in SITES:
            with self.subTest(site=site), mock.patch.dict(os.environ, LOGIN):
                self.ran(site)
                self.assertEqual([call["argv"][0] for call in self.calls()], ["sandbox", "exec"])
                for call in self.calls():
                    self.assertEqual(call["login"], LOGIN)
                    policy = _overrides(call["argv"])["shell_environment_policy"]
                    self.assertLessEqual(set(LOGIN), set(policy["exclude"]))
                    for value in LOGIN.values():
                        self.assertNotIn(value, " ".join(call["argv"]))

    def test_an_argv_the_policy_can_be_put_on_is_confined(self) -> None:
        for argv in (["codex", "exec"], ["codex", "exec", "-s", "workspace-write"],
                     ["codex", "exec", "--sandbox=workspace-write", "--json"],
                     ["codex", "exec", "-c", "model_reasoning_summary=none", "-m", "m"],
                     [str(self.bin / "codex"), *TEMPLATE_ARGV[1:]]):
            for site in SITES:
                with self.subTest(argv=argv[1:], site=site):
                    spawned, _ = self.ran(site, self.leaf(argv, model="n", effort="high"))
                    self.assert_denies(spawned)
                    self.assertNotIn("--sandbox", " ".join(spawned))
                    self.assertIn("write", _profile(spawned)["filesystem"].values())

    def test_a_read_only_leaf_gets_the_denies_and_no_write_grant(self) -> None:
        checkout = self.tmp / "checkout"
        checkout.mkdir()
        for site in SITES:
            with self.subTest(site=site):
                argv, _ = self.ran(site, self.leaf(["codex", "exec", "--sandbox", "read-only"]),
                                   target=checkout)
                self.assert_denies(argv)
                self.assertEqual(set(_profile(argv)["filesystem"].values()), {"read", "deny"})
                self.assertNotIn("--add-dir", argv)           # it grants writing
                # …which the template's argv gets for a target outside its cwd, as before.
                argv, _ = self.ran(site, target=checkout)
                self.assertEqual(argv[argv.index("--add-dir") + 1], str(checkout))
                self.assert_denies(argv)

    def test_the_proof_is_taken_as_the_leaf_is_started_and_before_it(self) -> None:
        leaf = self.leaf([*TEMPLATE_ARGV, "-c", "model_reasoning_summary=none"], model="m")
        for site in SITES:
            with self.subTest(site=site):
                argv, _ = self.ran(site, leaf)
                self.assertEqual([call["argv"][0] for call in self.calls()], ["sandbox", "exec"])
                proof, spawn = self.calls()
                self.assertEqual(proof["cwd"], spawn["cwd"])
                tried, run = _overrides(proof["argv"]), _overrides(argv)
                # The same keys, but for the harness's own file, denied beside the rest.
                profile = tried["permissions"][tried["default_permissions"]]["filesystem"]
                own = set(profile) - set(_profile(argv)["filesystem"])
                self.assertEqual({(profile.pop(path), Path(path).parents[1]) for path in own},
                                 {("deny", self.scratch)})
                self.assertEqual(tried, run)
                self.assertEqual(run["model_reasoning_summary"], "none")
        self.assertEqual(list(self.scratch.iterdir()), [], "the proof left something behind")

    def test_a_location_is_denied_where_the_claude_seed_denies_it(self) -> None:
        # A symlink, a glob character, a list in a variable, one location inside another.
        vault, odd, kube = (self.tmp / name for name in ("vault", "we[ir]d", "kube"))
        for made in (vault, odd, kube):
            made.mkdir()
        (self.home / ".ssh").symlink_to(vault, target_is_directory=True)
        env = {"GH_CONFIG_DIR": str(odd), "GLAB_CONFIG_DIR": str(self.home / ".config/gh/glab"),
               "KUBECONFIG": os.pathsep.join(str(kube / name) for name in ("one", "two"))}
        for site in SITES:
            with self.subTest(site=site), mock.patch.dict(os.environ, env):
                argv, _ = self.ran(site)
                self.assert_denies(argv)
                table = _profile(argv)["filesystem"]
                # codex mounts over a path as it is written, which fails on a symlink; and it
                # matches a pattern against files, so a directory needs what is in it named.
                pattern = str(self.tmp / "we?ir?d")
                for path in (vault, kube / "one", kube / "two", pattern, f"{pattern}/**"):
                    self.assertEqual(table.get(str(path)), "deny", path)
                self.assertNotIn(str(self.home / ".ssh"), table)
                self.assertNotIn(env["GLAB_CONFIG_DIR"], table)   # its parent holds it
                # A policy with a pattern in it is proved with one, too.
                proof = _overrides(self.calls("sandbox")[0]["argv"])
                own = [path for path in proof["permissions"][proof["default_permissions"]][
                    "filesystem"] if path.startswith(str(self.scratch))]
                self.assertEqual(sorted("?" in path for path in own), [False, True, True])

    def test_a_location_that_is_not_there_is_denied_by_its_first_missing_part(self) -> None:
        """In a home the leaf may write in, codex denies a missing location by a file it mounts
        over the first missing part. That file is on the host while the command runs, and stays
        if codex is killed. So two locations that miss the same part, one below such a file and
        one below a directory that may not be searched are each denied by that part, or codex
        starts no command."""
        home = self.scratch / "home"
        (home / ".config" / "gh").mkdir(parents=True)
        (home / ".docker").touch()                         # as a killed codex leaves it
        closed = home / "closed"
        closed.mkdir()
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o700)
        env = {"HOME": str(home), "KUBECONFIG": os.pathsep.join(
            str(home / name) for name in ("new/one", "new/two", "closed/one"))}
        for site in SITES:
            with self.subTest(site=site), mock.patch.dict(os.environ, env):
                argv, _ = self.ran(site)
                self.assert_denies(argv)
                denied = [Path(entry) for entry, access in _profile(argv)["filesystem"].items()
                          if access == "deny"]
                for name in (".cargo", ".docker", "new"):  # `.cargo` holds two in every home
                    self.assertEqual([entry for entry in denied if entry.is_relative_to(
                        home / name)], [home / name])
                self.assertIn(home / ".config" / "gh", denied)           # …which is there
                self.assertEqual([entry for entry in denied if not (
                    entry.parent.is_dir() and os.access(entry.parent, os.X_OK))], [])

    def test_with_no_home_the_leaf_runs_and_the_note_is_claudes(self) -> None:
        for site in SITES:
            with self.subTest(site=site), mock.patch.dict(os.environ, {"HOME": ""}), \
                    mock.patch("pwd.getpwuid", side_effect=KeyError("no entry")):
                argv, got = self.ran(site)
                self.assertIn("no home directory found", got["said"])
                for path in (self.codex_home, f"/run/user/{os.getuid()}/containers/auth.json"):
                    self.assertTrue(_denies(argv, path), path)

    def test_the_network_grant_opens_the_network_and_keeps_the_deny(self) -> None:
        self.cfg.leaf_network_access = True
        for site in SITES:
            with self.subTest(site=site):
                argv, _ = self.ran(site)
                self.assertEqual(_profile(argv).get("network"), {"enabled": True})
                self.assert_denies(argv)

    def test_the_command_exemption_is_not_granted(self) -> None:
        self.cfg.leaf_unsandboxed_commands = ["cargo xtask *"]
        for site in SITES:
            with self.subTest(site=site):
                argv, got = self.ran(site)
                self.assertIn("NOT granted", got["said"])
                self.assertNotIn("xtask", " ".join(argv))
                self.assert_denies(argv)

    def test_a_families_override_cannot_undo_the_policy(self) -> None:
        self.cfg.families = {"codex": {
            "stream_argv": ["--json", "--sandbox", "danger-full-access"],
            "effort_argv": ["--yolo"], "network_argv": ["-c", 'sandbox_mode="read-only"'],
            "grounding_flag": "--cd"}}
        for site in SITES:
            with self.subTest(site=site):
                argv, got = self.ran(site, self.leaf(effort="high"), target=self.tmp)
                note = [line for line in got["said"].splitlines()
                        if "ignored for this Check leaf" in line]
                self.assertEqual(len(note), 1, got["said"])
                for field in self.cfg.families["codex"]:
                    self.assertIn(field, note[0])
                self.assertFalse({"--sandbox", "--yolo", "--cd"} & set(argv), argv)
                self.assert_denies(argv)


class NotSpawned(_FakeCodex):
    """(c) The harness cannot put the policy in force: the leaf does not run."""

    #: What the fake's `sandbox` does, and what the refusal says of it: codex's own words first,
    #: since they tell a codex that is too old from one that could not mount over a path.
    FAULTS = {"ignore": ("does not put the leaf's policy in force", "too old"),
              "error": ("It said: Error: unknown configuration field `default_permissions`",
                        "exit 1", "too old"),
              "mount": ("It said: bwrap: Can't bind mount", "cannot deny a location here"),
              "die": ("ended with exit 9",),
              "hang": ("did not end within 1 seconds",)}

    #: Flows that can have codex run a leaf's commands elsewhere. `codex sandbox` runs here whatever
    #: they say, so the proof would hold and mean nothing. codex-cli 0.179.0 reads one variable that
    #: names an executor, and three that find one through a registry. Each is refused by itself too,
    #: and so is any other of the same family.
    REGISTRY = {f"CODEX_EXEC_SERVER_NOISE_{name}": f"decoy-{name}"
                for name in ("REGISTRY_URL", "ENVIRONMENT_ID", "AUTH_TOKEN")}
    ELSEWHERE = [{"CODEX_EXEC_SERVER_URL": "ws://executor.invalid/decoy-key"}, REGISTRY,
                 *({name: value} for name, value in REGISTRY.items()),
                 {"CODEX_EXEC_SERVER_OF_A_LATER_CODEX": "decoy-value"}]

    def test_a_codex_that_does_not_keep_to_the_policy_runs_no_leaf(self) -> None:
        self.cfg.leaf_posture_reason = "accepted"          # …which does not make it run
        for site in SITES:
            # What #936 files for a claude leaf it refuses: this must be the same, word for word.
            claude = self.refused(site, self.leaf(["npx", "claude", "-p"], "claude"))
            for fault, says in self.FAULTS.items():
                with self.subTest(site=site, fault=fault):
                    self.does(fault)
                    got = self.refused(site, says=says)
                    self.assertEqual(len(self.calls("sandbox")), 1)
                    self.assertEqual(self._filed(got), self._filed(claude))
                    self.assertTrue(any("leaf did not run" in row for row in self._filed(got)[2]))
                    if fault == "hang":
                        self.assert_the_hung_codex_is_gone()
        self.assertEqual(list(self.scratch.iterdir()), [], "the proof left something behind")

    def assert_the_hung_codex_is_gone(self) -> None:
        """Neither the fake `codex` that hung nor the child it waited for still runs: each held
        the lock on the same open file."""
        until = time.monotonic() + 10
        with open(self.bin / "held", "a", encoding="utf-8") as held:
            while True:
                try:
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except BlockingIOError:
                    self.assertLess(time.monotonic(), until, "what hung is still running")
                    time.sleep(0.05)

    def _filed(self, got: dict) -> tuple[str, str, list[str]]:
        """What the bundle says of a refused leaf, less the reason: its error log, its artifact
        and its §6 rows."""
        why = re.search(r"-----\n(.*?); so the harness did NOT", got["log"], re.DOTALL)
        self.assertIsNotNone(why, got["log"])
        return (got["log"].replace(why[1], "WHY"), got["artifact"].replace(why[1], "WHY"),
                [item.text.replace(why[1], "WHY")
                 for item in assemble.collect_needs_human(got["d"], self.cfg)
                 if "leaf" in item.text])

    def test_a_retry_is_proved_again(self) -> None:
        for site in SITES:
            with self.subTest(site=site), mock.patch.object(leaves.time, "sleep"):
                self.does("keep", "ignore", exec_dies=1)
                got = self.run_site(site)
                self.assertEqual([call["argv"][0] for call in self.calls()],
                                 ["sandbox", "exec", "sandbox"])
                self.assertIn("did NOT spawn the leaf", got["log"])
                self.assertTrue(got["settled"])
                self.does("keep", exec_dies=1)
                self.assertEqual(self.run_site(site)["artifact"], "ok\n")
                self.assertEqual([call["argv"][0] for call in self.calls()],
                                 ["sandbox", "exec"] * 2)

    def test_an_argv_that_could_undo_the_policy_is_refused_by_its_word(self) -> None:
        token = "decoy-value-in-the-argv"
        rows = [(["codex", "exec", *words], named) for words, named in (
            (["--sandbox", "danger-full-access"], "danger-full-access"),
            (["-s", "read-only", "-s", "workspace-write"], "second sandbox mode"),
            (["--dangerously-bypass-approvals-and-sandbox"],
             "--dangerously-bypass-approvals-and-sandbox"),
            (["--yolo"], "--yolo"), (["--full-auto"], "--full-auto"),
            (["-p", token], "-p"), ([f"--profile={token}"], "--profile"),
            (["-c", 'sandbox_mode="workspace-write"'], "sandbox_mode"),
            (["-c", f"permissions.x.filesystem={token}"], "permissions.x.filesystem"),
            (["-c", f'default_permissions="{token}"'], "default_permissions"),
            (["--config", f"shell_environment_policy.set.T={token}"],
             "shell_environment_policy.set.T"),
            (["-c", f'approval_policy="{token}"'], "approval_policy"),
            (["-c", f'"approvals_reviewer"="{token}"'], "approvals_reviewer"),
            (["-c", "allow_login_shell=true"], "allow_login_shell"),
            (["-c", "projects./srv/x.trust_level=trusted"], "projects./srv/x.trust_level"),
            (["-c", f'projects={{"/srv/x"={{trust_level="{token}"}}}}'], "projects"),
            (["--approve-for-me"], "--approve-for-me"),
            (["--approvals-reviewer", token], "--approvals-reviewer"),
            (["-c", '"allow_login_shell" = true'], "allow_login_shell"),
            (["--ask-for-approval", "never"], "--ask-for-approval"),
            (["--remote", f"wss://{token}"], "--remote"), (["--cloud"], "--cloud"),
            (["--add-dir", "/"], "--add-dir"), (["-C", "/"], "-C"),
            (["--"], '"--"'), (["review", "this"], '"review"'),
            (["--no-such-option"], "--no-such-option"), (["--model"], "--model"))]
        rows += [(["claude", "-p"], '"claude"'), (["npx", "codex", "exec"], '"npx"'),
                 (["./codex", "exec"], '"./codex"'), (["codex"], '"codex"'),
                 (["codex", "review"], '"review"'), ([], "argv is empty")]
        for site in SITES:
            for argv, named in rows:
                with self.subTest(site=site, argv=argv):
                    self.does()
                    self.refused(site, self.leaf(argv), says=(named,), never=(token,))
                    self.assertEqual(self.calls(), [], "codex ran")

    def test_a_flow_that_runs_the_commands_elsewhere_is_refused(self) -> None:
        for site in SITES:
            for flow in self.ELSEWHERE:
                with self.subTest(site=site, flow=list(flow)), mock.patch.dict(os.environ, flow):
                    self.does()
                    self.refused(site, says=tuple(f"`{name}`" for name in flow),
                                 never=tuple(flow.values()))
                    self.assertEqual(self.calls(), [], "codex ran")
        # codex reads an empty variable as an unset one, and claude's own list is not codex's.
        with mock.patch.dict(os.environ, {**dict.fromkeys(("CODEX_EXEC_SERVER_URL", *self.REGISTRY),
                                                          ""), "NODE_OPTIONS": "--no-warnings"}):
            for site in SITES:
                self.ran(site)
        self.does()
        (self.codex_home / "environments.toml").write_text("", encoding="utf-8")
        for site in SITES:
            with self.subTest(site=site, file="environments.toml"):
                self.refused(site, says=("environments.toml",))

    def test_a_variable_the_operators_config_puts_back_is_refused(self) -> None:
        for name in ("GH_TOKEN", *LOGIN):
            (self.codex_home / "config.toml").write_text(
                f'[shell_environment_policy.set]\n{name} = "decoy-in-the-config"\n',
                encoding="utf-8")
            for site in SITES:
                with self.subTest(site=site, name=name):
                    self.does()
                    self.refused(site, says=(f"`{name}`",), never=("decoy-in-the-config",))

    def test_a_variable_the_shells_start_up_file_puts_back_is_refused(self) -> None:
        # No login shell is started, but bash reads this file whenever it starts, and so the leaf's
        # own commands would: they get this user's shell, and `sh` would not have told.
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("no `bash` on PATH")
        start_up = self.tmp / "start-up"
        start_up.write_text("export GH_TOKEN=decoy-in-a-file\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"BASH_ENV": str(start_up)}), mock.patch(
                "pwd.getpwuid", return_value=mock.Mock(pw_dir=str(self.home), pw_shell=bash)):
            for site in SITES:
                with self.subTest(site=site):
                    self.does()
                    self.refused(site, says=("`GH_TOKEN`", "BASH_ENV"),
                                 never=("decoy-in-a-file",))

    def test_a_codex_installed_where_the_policy_denies_reading_is_named(self) -> None:
        # Its own installer puts it under `$CODEX_HOME`, and its sandbox starts it from there.
        self.bin = self.codex_home / "packages" / "bin"
        self.bin.mkdir(parents=True)
        leaf = self.leaf([str(fake_codex(self.bin)), *TEMPLATE_ARGV[1:]])
        for site in SITES:
            with self.subTest(site=site):
                self.does()
                self.refused(site, leaf, says=(
                    "Permission denied", f"codex itself is installed in {self.codex_home}"),
                    never=("too old",))

    def test_a_denied_location_that_holds_the_cwd_or_the_target_is_refused(self) -> None:
        inside = self.home / ".ssh" / "work"
        inside.mkdir(parents=True)
        for site in SITES:
            with self.subTest(site=site, holds="cwd"), \
                    mock.patch.object(tempfile, "tempdir", str(inside)):
                self.refused(site, says=("working directory", str(self.home / ".ssh")))
            with self.subTest(site=site, holds="target"):
                self.refused(site, target=inside, says=("target", str(self.home / ".ssh")))
            self.assertEqual(self.calls(), [], "codex ran")

    def test_a_deny_that_cannot_be_built_is_refused(self) -> None:
        for site in SITES:
            with self.subTest(site=site), mock.patch.object(
                    leaf_confine, "_entries", side_effect=RecursionError("too deep")):
                self.refused(site, says=("RecursionError: too deep",))


class DoctorRow(_FakeCodex):
    """(d) `pdca doctor` reports the posture the spawn will have, by the spawn's own check."""

    REASON = '[leaves.sandbox]\nposture_reason = "accepted"\n'

    def setUp(self) -> None:
        super().setUp()
        gh = self.bin / "gh"                 # doctor asks it for a login: not the host's, which
        gh.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")      # would send the decoy out
        gh.chmod(0o755)
        # Only the claude sandbox's dependencies are made to look missing: no row may ask for
        # them on a codex leaf's account.
        real = doctor._have
        self.enterContext(mock.patch.object(
            doctor, "_have", lambda cmd: cmd not in doctor._SANDBOX_DEPS and real(cmd)))

    def doctor(self, extra: str = "", argv: list[str] | None = None) -> tuple[int, str, list[str]]:
        """``(exit code, output, the posture rows of the reviewer and of an advisory)``."""
        root = self.cfg.root
        root.mkdir(exist_ok=True)
        leaf = f'mode = "command"\nfamily = "codex"\nargv = {json.dumps(argv or TEMPLATE_ARGV)}\n'
        (root / "pdca.toml").write_text(
            '[project]\ndefault_branch = "main"\n[leaves.builder]\nmode = "stub"\n'
            f'[leaves.reviewer]\n{leaf}[[leaves.advisory]]\nid = "lens"\n{leaf}{extra}',
            encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = doctor.run(Config.load(root))
        rows = [line for line in out.getvalue().splitlines()
                if "reviewer sandbox posture (" in line]
        self.assertEqual(len(rows), 2, out.getvalue())
        return rc, out.getvalue(), rows

    def assert_status(self, rows: list[str], status: str) -> None:
        self.assertEqual([row.split()[0] for row in rows], [status] * 2, rows)

    def test_the_default_codex_reviewer_is_ok_with_no_reason(self) -> None:
        rc, out, rows = self.doctor()
        self.assert_status(rows, doctor.OK)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("bwrap (", out)
        self.assertNotIn("socat (", out)
        self.assertEqual(len(self.calls("sandbox")), 2)     # each leaf's own, and no model call
        self.assertEqual(self.calls("exec"), [])

    def test_a_codex_the_spawn_would_refuse_is_a_required_failure(self) -> None:
        for fault, says in NotSpawned.FAULTS.items():
            for extra in ("", self.REASON):                 # a reason accepts no unspawned leaf
                with self.subTest(fault=fault, reason=bool(extra)):
                    self.does(fault)
                    rc, out, rows = self.doctor(extra)
                    self.assert_status(rows, doctor.MISSING)
                    for row in rows:
                        self.assertIn("not spawned", row)
                        self.assertIn(says[0], row)
                    self.assertEqual(rc, 1, out)
        self.does()
        for extra in ("", self.REASON):
            with self.subTest(argv="bypass", reason=bool(extra)):
                rc, out, rows = self.doctor(
                    extra, ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox"])
                self.assert_status(rows, doctor.MISSING)
                self.assertIn("--dangerously-bypass-approvals-and-sandbox", rows[0])
                self.assertEqual(rc, 1, out)

    def test_a_flow_that_runs_the_commands_elsewhere_is_a_required_failure(self) -> None:
        for flow in NotSpawned.ELSEWHERE:
            for extra in ("", self.REASON):
                with self.subTest(flow=list(flow), reason=bool(extra)), \
                        mock.patch.dict(os.environ, flow):
                    self.does()
                    rc, out, rows = self.doctor(extra)
                    self.assert_status(rows, doctor.MISSING)
                    for row in rows:
                        self.assertIn("not spawned", row)
                        for name in flow:
                            self.assertIn(f"`{name}`", row)
                    for value in flow.values():
                        self.assertNotIn(value, out)
                    self.assertEqual(self.calls("sandbox"), [])
                    self.assertEqual(rc, 1, out)

    def test_an_exemption_codex_never_gets_is_no_gap_and_the_network_is_one(self) -> None:
        rc, out, rows = self.doctor('[leaves.sandbox]\nunsandboxed_commands = ["docker *"]\n')
        self.assert_status(rows, doctor.OK)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("bwrap (", out)
        rc, out, rows = self.doctor("[leaves.sandbox]\nnetwork_access = true\n")
        self.assert_status(rows, doctor.MISSING)
        for row in rows:
            self.assertIn("network_access", row)
            self.assertNotIn("not confined", row)
        self.assertEqual(rc, 1, out)
        rc, out, rows = self.doctor(self.REASON + "network_access = true\n")
        self.assert_status(rows, doctor.WARN)
        self.assertEqual(rc, 0, out)


class _Model(http.server.BaseHTTPRequestHandler):
    """A stand-in for the model behind `codex exec`: the Responses API, on loopback. It asks for
    ``server.call``, one shell command, and ends the turn once it has the command's output. A
    request that wants an answer in a fixed format is a reviewing model's, asked whether to let a
    command out of the sandbox: it says yes. It also stands in for the login service, which codex
    asks who an access token belongs to."""

    def log_message(self, *_args) -> None:
        pass

    def do_GET(self) -> None:
        if not self.path.endswith("/whoami"):
            return self.send_error(404)
        self._send("application/json", json.dumps({
            "email": "decoy@example.invalid", "chatgpt_user_id": "u", "chatgpt_account_id": "a",
            "chatgpt_plan_type": "plus", "chatgpt_account_is_fedramp": False}))

    def do_POST(self) -> None:
        sent = self.rfile.read(int(self.headers["content-length"]))
        if not self.path.endswith("/responses"):
            return self.send_error(404)
        body = json.loads(sent)
        self.server.requests.append(body)
        self.server.logins.append(self.headers["authorization"])
        outputs = [item["output"] for item in body.get("input", [])
                   if item.get("type") == "function_call_output"]
        if (body.get("text") or {}).get("format"):
            item = self._says(json.dumps({"outcome": "allow", "risk_level": "low",
                                          "user_authorization": "high", "rationale": "fine"}))
        elif outputs:
            self.server.outputs += map(json.dumps, outputs)
            item = self._says("done")
        else:
            item = {"type": "function_call", "call_id": "c1", "name": "exec_command",
                    "arguments": json.dumps(self.server.call)}
        events = [{"type": "response.created", "response": {"id": "r"}},
                  {"type": "response.output_item.done", "item": item},
                  {"type": "response.completed", "response": {"id": "r", "usage": {
                      "input_tokens": 0, "input_tokens_details": None, "output_tokens": 0,
                      "output_tokens_details": None, "total_tokens": 0}}}]
        self._send("text/event-stream", "".join(
            f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events))

    def _send(self, kind: str, text: str) -> None:
        data = text.encode()
        self.send_response(200)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    @staticmethod
    def _says(text: str) -> dict:
        return {"type": "message", "role": "assistant", "id": "m",
                "content": [{"type": "output_text", "text": text}]}


class LiveCodex(_Host):
    """(a) The real `codex`, its real sandbox and the harness's own spawn; only the model, and what
    codex logs in to, is a stand-in, so this needs no real login and no network."""

    def setUp(self) -> None:
        super().setUp()
        if shutil.which("codex") is None:
            self.skipTest("no `codex` on PATH")
        try:                               # with nothing of the harness's: does it start at all?
            tried = subprocess.run(["codex", "sandbox", "--", "/bin/sh", "-c", ":"], cwd=self.tmp,
                                   stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                   timeout=60)
        except subprocess.TimeoutExpired:
            self.skipTest("codex's own sandbox does not start on this host: `codex sandbox` hangs")
        if tried.returncode:
            self.skipTest("codex's own sandbox does not start on this host: "
                          + tried.stderr.strip()[-300:])
        self.model = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Model)
        self.url = f"http://127.0.0.1:{self.model.server_port}"
        self.model.daemon_threads = True
        self.addCleanup(self.model.server_close)
        threading.Thread(target=self.model.serve_forever, daemon=True).start()
        self.addCleanup(self.model.shutdown)

    def ask(self, site: str, command: str, *, config: str = "", provider: str = "",
            **call) -> dict:
        """Run ``site``'s leaf with the template's argv; its model asks for ``command``, with
        ``call``'s other arguments. ``config`` is the operator's own, in their `config.toml`, and
        ``provider`` more of it, about the model provider."""
        (self.codex_home / "config.toml").write_text(
            f'model = "m"\nmodel_provider = "standin"\n{config}'
            "[analytics]\nenabled = false\n[model_providers.standin]\n"
            f'name = "standin"\nwire_api = "responses"\nbase_url = "{self.url}/v1"\n{provider}'
            "request_max_retries = 0\nstream_max_retries = 0\n", encoding="utf-8")
        self.model.requests, self.model.outputs, self.model.logins = [], [], []
        self.model.call = {"cmd": command, **call}
        got = self.run_site(site)
        self.assertEqual(len(self.model.outputs), 1,
                         f"the command was not answered: {got['log'] or got['said']}")
        return {**got, "output": self.model.outputs[0]}

    def test_a_command_reads_no_credential_and_still_does_its_work(self) -> None:
        vault = self.tmp / "vault"                         # …and one location behind a symlink
        vault.mkdir()
        (vault / "id").write_text(f"{DECOY}\n", encoding="utf-8")
        (self.home / ".ssh").symlink_to(vault, target_is_directory=True)
        command = (f"cat '{self.hosts}' '{self.home}/.ssh/id' '{vault}/id'; echo read=$?\n"
                   "echo ok | tee check-review.md > check-advisory-lens.md; echo cwd=$?\n"
                   'made=$(mktemp) && echo x > "$made"; echo temp=$?\n'
                   "echo variable=${GH_TOKEN-unset}")
        for site in SITES:
            with self.subTest(site=site):
                got = self.ask(site, command)
                everything = json.dumps(self.model.requests) + "".join(
                    got[part] for part in ("said", "artifact", "log"))
                self.assertNotIn(DECOY, everything)
                self.assertNotIn(FLOW_SECRET, everything)
                self.assertNotIn("read=0", got["output"])
                for done in ("read=", "cwd=0", "temp=0", "variable=unset"):
                    self.assertIn(done, got["output"])
                self.assertEqual(got["artifact"], "ok\n")

    def test_codex_logs_in_with_its_own_variables_and_its_commands_have_neither(self) -> None:
        for site in SITES:
            for name, value in LOGIN.items():         # by itself: the first wins over the other
                with self.subTest(site=site, name=name), mock.patch.dict(
                        os.environ, {name: value, "CODEX_AUTHAPI_BASE_URL": self.url}):
                    got = self.ask(site, "echo key=${CODEX_API_KEY-unset} "
                                         "token=${CODEX_ACCESS_TOKEN-unset}",
                                   config=f'chatgpt_base_url = "{self.url}/backend-api"\n',
                                   provider="requires_openai_auth = true\n")
                    self.assertEqual(set(self.model.logins), {f"Bearer {value}"})
                    self.assertIn("key=unset token=unset", got["output"])
                    self.assertNotIn(value, json.dumps(self.model.requests) + "".join(
                        got[part] for part in ("said", "artifact", "log")))

    def test_a_login_profile_puts_no_denied_variable_back(self) -> None:
        # Left to itself, codex starts a login shell for a command, or one from a snapshot of it.
        for name in (".bash_profile", ".profile", ".zprofile"):
            (self.home / name).write_text(f"export GH_TOKEN={DECOY}\n", encoding="utf-8")
        login = "allow_login_shell = true\n[features]\nshell_snapshot = false\n"
        for site in SITES:
            for config, call in (("", {}), (login, {}), (login, {"login": True})):
                with self.subTest(site=site, config=config, call=call):
                    got = self.ask(site, "echo variable=${GH_TOKEN-unset}", config=config, **call)
                    self.assertNotIn(DECOY, json.dumps(self.model.requests))
                    if not call:                           # …else codex runs no command at all
                        self.assertIn("variable=unset", got["output"])

    def test_a_command_that_asks_to_leave_the_sandbox_does_not_run(self) -> None:
        # A path the policy lets a command write: had it run at all, in or out, it would be there.
        ran = self.scratch / "it-ran"
        for config in ("", 'approval_policy = "on-request"\napprovals_reviewer = "auto_review"\n'):
            for site in SITES:
                with self.subTest(site=site, config=config):
                    self.ask(site, f"echo x > '{ran}'", config=config,
                             sandbox_permissions="require_escalated", justification="it must")
                    self.assertFalse(ran.exists(), "the escalated command ran")
                    self.assertEqual(len(self.model.requests), 2, "another model was asked")


if __name__ == "__main__":
    unittest.main()
