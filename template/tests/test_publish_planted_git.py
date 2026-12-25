"""Publish runs nothing that came into the target checkout's git while a publisher leaf was
at work (issue #933).

Every case drives the real thing: a real checkout with a bare `origin`, and the driver in a
process of its own, as each `pdca` command is. The driver starts the publisher leaf itself
(`[leaves.publisher]` in command mode); a script stands in for the model there. It writes the
two texts and does to the checkout what the case says. What it plants records when it runs. A
`git` wrapper first on PATH logs each git command the driver runs.

Nothing here loads the module the fix adds, so without the fix these cases still load, and
fail.
    cd template && PYTHONPATH=src python3 -m unittest tests.test_publish_planted_git
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import redirect_stderr, suppress
from pathlib import Path
from typing import NamedTuple
from unittest import mock

from pdca_harness import publish, revert, signoff, state, worktree
from pdca_harness.config import Config, LeafConfig

TESTS = Path(__file__).resolve().parent
TEMPLATES = TESTS.parent / "templates"
SRC = Path(publish.__file__).resolve().parents[1]
GIT = shutil.which("git") or "git"
ROOT = hasattr(os, "geteuid") and os.geteuid() == 0

#: The render's ignore rules, as the template ships them or as an instance has them.
IGNORE = next((p for p in (TEMPLATES.parent / n for n in (".gitignore.jinja", ".gitignore"))
               if p.is_file()), None)

TARGET = "example-org/example-repo"
OTHER = "example-org/other-repo"
#: The leaf's own git: it runs nothing of what the leaf plants.
ITS_GIT = [GIT, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
           "-c", "user.name=x", "-c", "user.email=x@example.com"]
#: The leaf's mark in the wrapper's log, once it has done what the case says.
_PLANTED = "=== the leaf is done ==="

#: The script in the publisher leaf's place. Its prompt names the bundle, as the real leaf's
#: does. It writes the two texts, does what `leaf-<id>.json` says if there is one (never with
#: the logging wrapper's git), marks the log, and can then kill the driver that started it.
_LEAF = textwrap.dedent("""\
    import json, os, re, signal, subprocess, sys
    from pathlib import Path
    home = Path(sys.argv[1])
    bundle, iid = re.search(r"(\\S+/issue_(\\w+))/brief\\.md", sys.argv[-1]).groups()
    told = home / f"leaf-{iid}.json"
    spec = json.loads(told.read_text(encoding="utf-8")) if told.exists() else {}
    files = spec.get("files", [])
    if spec.get("texts", True):
        files += [[f"{bundle}/commit-msg.txt", "Fix the thing\\n\\nBody.\\n", 0o644],
                  [f"{bundle}/pr-description.md", "## Summary\\n\\nFixes the thing.\\n", 0o644]]
    for path, body, mode in files:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(body, encoding="utf-8")
        os.chmod(path, mode)
    for argv in spec.get("commands", []):
        subprocess.run(argv, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    with open(home / "git-calls.log", "a", encoding="utf-8") as log:
        log.write(%r + "\\n")
    if spec.get("kills_driver"):
        os.kill(os.getppid(), signal.SIGKILL)
    """) % _PLANTED


class Ran(NamedTuple):
    """What one step of the driver came to."""
    rc: int
    err: str            # what the step itself said on stderr
    all: str            # all the process said, for a failure's message


def _cfg(home: Path) -> Config:
    """The instance at ``home``, its checkouts read from ``checkouts.json``."""
    root = home / "instance"
    return Config(
        root=root, bundle_root=root / "results", process_dir=root / "process",
        templates_dir=TEMPLATES, default_branch="main", tracker_system="github",
        tracker_url="https://example.org/issues", issue_id_example="1",
        builder=LeafConfig(mode="stub"), reviewer=LeafConfig(mode="stub"),
        planner=LeafConfig(mode="stub", interactive=True),
        signoff=LeafConfig(mode="stub", interactive=True),
        act=LeafConfig(mode="stub", interactive=True),
        publisher=LeafConfig(mode="command", family="generic", interactive=True,
                             argv=[sys.executable, str(home / "leaf.py"), str(home)]),
        gates_checks=[], base_remote="origin",
        host_ci_checks=[{"cmd": "true"}] if (home / "host-ci").exists() else [],
        repo_checkouts=json.loads((home / "checkouts.json").read_text(encoding="utf-8")))


def _drive(home: str, steps: str) -> None:
    """The driver, in a process of its own: each step in turn. ``draft``, ``publish`` and
    ``revert`` are the driver's own functions, called as the flow, `pdca publish` and `pdca
    revert` do; ``run`` is what the operator does meanwhile. The last line printed is what each
    step came to."""
    cfg = _cfg(Path(home))
    did = []
    for what, iid, options in json.loads(steps):
        said = io.StringIO()
        with redirect_stderr(said):
            if what == "run":
                rc = subprocess.run(options["argv"]).returncode
            elif what == "draft":
                rc = not publish.draft_texts(cfg, cfg.bundle(iid), run_t4=False)
            elif what == "revert":
                rc = revert.revert(cfg, iid, by="T", today="2026-06-05")
            else:
                rc = publish.publish(cfg, iid, by="T", today="2026-06-05",
                                     **{"open_pr": False, **options})
        did.append([int(rc), said.getvalue()])
    print(json.dumps(did))


@unittest.skipIf(os.name == "nt", "POSIX shell hooks, a /bin/sh git wrapper and SIGKILL")
class Fixture(unittest.TestCase):
    """An instance, a checkout with a bare `origin`, and an operator's home of its own."""

    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="pdca-933-")).resolve()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.root = self.home / "instance"
        (self.root / "results").mkdir(parents=True)
        self.records = self.root / "process" / ".publish-baselines"
        self.log = self.home / "git-calls.log"
        self.global_cfg = self.home / ".gitconfig"
        self.global_cfg.write_text("[user]\n\tname = Operator\n\temail = op@example.com\n"
                                   "[commit]\n\tgpgsign = false\n", encoding="utf-8")
        # What a case plants is here or names something here: a message that shows a
        # configuration value can be told by it.
        self.planted = self.home / "planted"
        self.ran = self.home / "planted-code-ran.log"
        self.rec = self.script(self.planted / "rec.sh", f"echo \"$0 $*\" >> '{self.ran}'")
        self.rec_filter = self.script(self.planted / "filter.sh",
                                      f"echo \"$0 $*\" >> '{self.ran}'\ncat")
        (self.home / "leaf.py").write_text(_LEAF, encoding="utf-8")
        self.script(self.home / "bin" / "git",
                    f"printf '%s\\n' \"$*\" >> '{self.log}'\nexec '{GIT}' \"$@\"")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "XDG_"))}
        self.env |= {"HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1",
                     "PATH": f"{self.home / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
                     "PYTHONPATH": f"{SRC}{os.pathsep}{TESTS}"}
        self.repo = self.checkout("checkout")
        self.targets({TARGET: self.repo})
        self.pushed = self.heads()

    @property
    def config(self) -> Path:
        """The checkout's own configuration file."""
        return self.repo / ".git" / "config"

    # -- building ----------------------------------------------------------------------
    @staticmethod
    def script(path: Path, body: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def git(self, where: Path, *args: object) -> str:
        """Git as the operator runs it, outside the log."""
        return subprocess.run([GIT, "-C", str(where), *map(str, args)], env=self.env,
                              check=True, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL).stdout

    def checkout(self, name: str) -> Path:
        repo, origin = self.home / name, self.home / f"{name}-origin.git"
        self.git(self.home, "init", "-q", "--bare", origin)
        self.git(self.home, "clone", "-q", origin, repo)
        for file in ("a.txt", "b.txt"):
            (repo / file).write_text("base\n", encoding="utf-8")
        self.commit(repo)
        self.git(repo, "branch", "-M", "main")
        self.git(repo, "push", "-q", "-u", "origin", "main")
        self.git(repo, "push", "-q", "origin", "main:feature/x")
        return repo

    def commit(self, repo: Path) -> None:
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "work")

    def exclude(self, *patterns: str) -> None:
        """Have git ignore ``patterns`` in the checkout, so publish's own stash does too."""
        (self.repo / ".git" / "info" / "exclude").write_text("\n".join(patterns) + "\n",
                                                             encoding="utf-8")

    def stage_and_delete(self, name: str) -> None:
        """Have the operator stage ``name``, new or changed, and delete it."""
        (self.repo / name).write_text("mine\n", encoding="utf-8")
        self.git(self.repo, "add", name)
        (self.repo / name).unlink()

    def library(self) -> Path:
        """A repository to have in the checkout as a submodule, with no hooks directory."""
        lib = self.home / "library"
        self.git(self.home, "init", "-q", "--template=", lib)
        (lib / "l.txt").write_text("l\n", encoding="utf-8")
        self.commit(lib)
        return lib

    def submodule(self) -> Path:
        """Give the checkout a submodule at ``self.sub``. Returns its git dir."""
        self.sub = self.repo / "libs" / "sub"
        self.git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                 self.library(), "libs/sub")
        self.commit(self.repo)
        self.git(self.repo, "push", "-q", "origin", "main")
        self.pushed = self.heads()
        return self.repo / ".git" / "modules" / "libs" / "sub"

    def targets(self, checkouts: dict[str, Path]) -> None:
        """What `[publisher.checkouts]` says."""
        (self.home / "checkouts.json").write_text(
            json.dumps({spec: str(path) for spec, path in checkouts.items()}),
            encoding="utf-8")

    def bundle(self, iid: str, *, target: str = TARGET, extra: str = "",
               patched: str = "a.txt") -> Path:
        """An accepted bundle with a patch and no texts yet."""
        d = self.root / "results" / f"issue_{iid}"
        d.mkdir()
        (d / "brief.md").write_text("- **Slug:** my-fix\n"
                                    f"- **Repo + branch target:** {target} @ main\n{extra}",
                                    encoding="utf-8")
        (d / "patch.diff").write_text(
            f"diff --git a/{patched} b/{patched}\n--- a/{patched}\n+++ b/{patched}\n"
            "@@ -1 +1,2 @@\n base\n+fix line\n", encoding="utf-8")
        (d / "check-gates.json").write_text("{}", encoding="utf-8")
        shutil.copyfile(TEMPLATES / "SUMMARY.md.tpl", d / "SUMMARY.md")
        signoff.record(d / "SUMMARY.md", action="accept", by="Tester", date="2026-06-05")
        return d

    @staticmethod
    def texts(d: Path) -> None:
        """Write bundle ``d``'s two texts, so that publish starts no leaf."""
        for text in ("commit-msg.txt", "pr-description.md"):
            (d / text).write_text("Fix it\n\nBody.\n", encoding="utf-8")

    def leaf(self, iid: str, *, files=(), commands=(), **spec: object) -> None:
        """What the leaf does in bundle ``iid``'s session beside the two texts."""
        spec |= {"files": [[str(path), body, mode] for path, body, mode in files],
                 "commands": [[str(word) for word in argv] for argv in commands]}
        (self.home / f"leaf-{iid}.json").write_text(json.dumps(spec), encoding="utf-8")

    def fsmonitor(self, config: Path | None = None) -> list:
        """The command that plants a `core.fsmonitor` in the file ``config``, else in the
        checkout's own."""
        return [GIT, "config", "--file", config or self.config, "core.fsmonitor", self.rec]

    # -- driving -----------------------------------------------------------------------
    def start(self, *steps: list) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-c",
             "import sys, test_publish_planted_git as t; t._drive(*sys.argv[1:])",
             str(self.home), json.dumps(steps)],
            env=self.env, cwd=self.home, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.kill)
        return proc

    def finish(self, proc: subprocess.Popen) -> list[Ran]:
        out, err = proc.communicate(timeout=300)
        if proc.returncode:
            return [Ran(proc.returncode, err, out + err)]
        return [Ran(rc, said, out + err + said)
                for rc, said in json.loads(out.splitlines()[-1])]

    def drive(self, *steps: list) -> list[Ran]:
        return self.finish(self.start(*steps))

    def publish(self, iid: str, **options: object) -> Ran:
        """`pdca publish <iid>`, in a process of its own."""
        return self.drive(["publish", iid, options])[-1]

    # -- judging -----------------------------------------------------------------------
    def heads(self, repo: Path | None = None) -> dict[str, str]:
        """What `origin` holds, by branch."""
        out = self.git(repo or self.repo, "ls-remote", "--heads",
                       "--upload-pack=git-upload-pack", "origin")
        return {line.split("\trefs/heads/")[1]: line.split("\t")[0]
                for line in out.splitlines()}

    def planted_ran(self) -> str:
        return self.ran.read_text(encoding="utf-8") if self.ran.exists() else ""

    def git_since_the_plant(self) -> list[str]:
        """Each git command the driver ran since the last leaf was done."""
        lines = self.log.read_text(encoding="utf-8").splitlines()
        self.assertIn(_PLANTED, lines, "the publisher leaf never ran")
        return lines[len(lines) - lines[::-1].index(_PLANTED):]

    def assert_refused(self, ran: Ran, *names: object, reads: str = "") -> None:
        """Publish refused: it ran nothing planted, pushed nothing, and said on stderr which
        checkout and what changed there, but no configuration value. Till then it ran no git
        but `config` reads and `rev-parse`, and what ``reads`` allows as well."""
        self.assertNotEqual(ran.rc, 0, ran.all)
        self.assertEqual(self.planted_ran(), "", f"planted code ran:\n{ran.all}")
        self.assertEqual(self.heads(), self.pushed, f"something was pushed:\n{ran.all}")
        for name in (self.repo, *names):
            self.assertIn(str(name), ran.err)
        self.assertNotIn(str(self.planted), ran.all, "a configuration value was printed")
        allowed = "|".join(filter(None, ("rev-parse", "config .*--(list|get-all)", reads)))
        for call in self.git_since_the_plant():
            self.assertRegex(call, rf"^-C \S+ ({allowed}) ", ran.all)

    def all_there_is(self) -> str:
        """The checkout's index, work tree, branch, stash and refs."""
        return "".join(self.git(self.repo, *args) for args in (
            ["ls-files", "-s", "-v"], ["status", "--porcelain", "-b", "-uall", "--ignored"],
            ["stash", "list"], ["show-ref", "--head"]))

    def refuses_what_is_only_staged(self, iid: str, name: object) -> None:
        """Publish refuses for ``name``, which is staged and not in the work tree, and leaves
        the checkout as it was. Finding that out takes one more read, after the others."""
        was = self.all_there_is()
        ran = self.publish(iid)
        self.assert_refused(ran, f"staged there, but not in its work tree:\n  - {name}\n",
                            reads="--no-optional-locks status")
        self.assertEqual(self.all_there_is(), was, ran.all)

    def refuses(self, *names: object, files=(), commands=()) -> Ran:
        """Bundle A's leaf leaves what is given, and publish refuses, with ``names`` said."""
        self.bundle("A")
        self.leaf("A", files=files, commands=commands)
        ran = self.publish("A")
        self.assert_refused(ran, *names)
        return ran

    def refuses_an_fsmonitor_in(self, config: Path, *first: list, files=()) -> None:
        """The same for a `core.fsmonitor` in ``config``, set after the commands ``first``."""
        self.refuses(config, "core.fsmonitor", files=files,
                     commands=[*first, self.fsmonitor(config)])

    def refuses_a_hook_at(self, path: Path, named: str = "") -> None:
        """The same for a hook at ``path``, which the message names so, or as ``named``."""
        self.refuses(named or path, files=[(path, self.rec.read_text(), 0o755)])

    def assert_published(self, ran: Ran, iid: str, repo: Path | None = None) -> None:
        self.assertEqual(ran.rc, 0, ran.all)
        self.assertIn(f"fix/{iid}-my-fix", self.heads(repo), ran.all)
        self.assertEqual(self.planted_ran(), "", f"planted code ran:\n{ran.all}")

    def named_record(self, ran: Ran) -> Path:
        """The record the message says to delete: it must be there, outside every bundle."""
        said = re.search(r"delete (\S+\.json)", ran.err)
        self.assertIsNotNone(said, ran.all)
        record = Path(said.group(1))
        self.assertTrue(record.is_file(), f"{record} is not there:\n{ran.all}")
        self.assertFalse(record.is_relative_to(self.root / "results"), record)
        return record


class EachPlantAlone(Fixture):
    """(a) Each plant on its own, made while the publisher leaf is at work."""

    def test_a_hooks_path_with_a_pre_commit(self) -> None:
        hooks = self.planted / "hooks"
        self.refuses(self.config, "core.hookspath",
                     files=[(hooks / "pre-commit", self.rec.read_text(), 0o755)],
                     commands=[[GIT, "-C", self.repo, "config", "core.hooksPath", hooks]])

    def test_an_fsmonitor(self) -> None:
        self.refuses_an_fsmonitor_in(self.config)

    def test_a_pre_commit_hook(self) -> None:
        self.refuses_a_hook_at(self.repo / ".git" / "hooks" / "pre-commit")

    def test_a_pre_push_hook(self) -> None:
        self.refuses_a_hook_at(self.repo / ".git" / "hooks" / "pre-push")

    def test_a_clean_filter_with_its_attributes(self) -> None:
        attributes = self.repo / ".git" / "info" / "attributes"
        self.refuses(attributes, self.config, "filter.planted.clean",
                     files=[(attributes, "* filter=planted\n", 0o644)],
                     commands=[[GIT, "-C", self.repo, "config", "filter.planted.clean",
                                self.rec_filter]])

    def test_an_fsmonitor_in_a_submodules_own_config(self) -> None:
        self.refuses_an_fsmonitor_in(self.submodule() / "config")

    def test_a_hook_in_an_ignored_hooks_directory_the_operator_set(self) -> None:
        self.exclude(".githooks/")
        self.git(self.repo, "config", "core.hooksPath", ".githooks")
        self.refuses_a_hook_at(self.repo / ".githooks" / "pre-commit")

    def test_a_login_in_a_key_is_not_printed(self) -> None:
        ran = self.refuses("url.https://***@example.com/.insteadof", commands=[
            [GIT, "-C", self.repo, "config", "url.https://me:hunter2@example.com/.insteadOf",
             "x"]])
        self.assertNotIn("hunter2", ran.all)
        self.assertNotIn("hunter2", self.named_record(ran).read_text(encoding="utf-8"))

    def test_a_file_name_cannot_hide_its_line(self) -> None:
        ran = self.refuses("pre-push\\r\\x1b[2K: new, an executable file", files=[
            (self.repo / ".git" / "hooks" / "pre-push\r\x1b[2K", "", 0o755)])
        self.assertNotRegex(ran.err, "[\r\x1b]")


class WhatElseCounts(Fixture):
    """(a) again, for what is harder to see: git would run each of these just the same."""

    def test_two_entries_of_one_key_put_the_other_way_round(self) -> None:
        # Git takes the last one: the operator's own config had the command switched off.
        was = self.config.read_text(encoding="utf-8") + "[core]\n"
        on, off = f"\tfsmonitor = {self.rec}\n", "\tfsmonitor = false\n"
        self.config.write_text(was + on + off, encoding="utf-8")
        self.refuses(self.config, "reordered core.fsmonitor",
                     files=[(self.config, was + off + on, 0o644)])

    def test_an_include_of_a_file_the_leaf_wrote(self) -> None:
        included = self.planted / "planted.inc"
        self.refuses(self.config, "include.path",
                     files=[(included, f"[core]\n\tfsmonitor = {self.rec}\n", 0o644)],
                     commands=[[GIT, "-C", self.repo, "config", "include.path", included]])

    def test_a_file_an_include_leads_to_while_its_condition_does_not_hold(self) -> None:
        # Publish's own `checkout -B fix/…` makes it hold, and the file includes another.
        self.git(self.repo, "config", "includeIf.onbranch:fix/**.path", "on-fix.inc")
        (self.repo / ".git" / "on-fix.inc").write_text("[include]\n\tpath = deeper.inc\n",
                                                       encoding="utf-8")
        self.refuses_an_fsmonitor_in(self.repo / ".git" / "deeper.inc")

    def test_when_the_operator_points_git_config_at_one_file(self) -> None:
        # GIT_CONFIG has `git config` read that file alone. Publish's other git reads them all.
        self.env["GIT_CONFIG"] = str(self.global_cfg)
        self.refuses_an_fsmonitor_in(self.config)

    def _refuses_attributes_in(self, file: Path) -> None:
        # They have a filter of the operator's run on whatever the leaf says.
        self.git(self.repo, "config", "filter.own.clean", self.rec_filter)
        self.refuses(file, files=[(file, "* filter=own\n", 0o644)])

    def test_the_operators_own_attributes_file(self) -> None:
        self._refuses_attributes_in(self.home / ".config" / "git" / "attributes")

    def test_an_attributes_file_the_operators_configuration_names(self) -> None:
        self.git(self.repo, "config", "core.attributesFile", "~/my-attributes")
        self._refuses_attributes_in(self.home / "my-attributes")

    def _hooks_path_on(self, branch: str, value: object) -> None:
        """Have the operator's `core.hooksPath` hold on ``branch`` only."""
        self.git(self.repo, "config", f"includeIf.onbranch:{branch}.path", "on-branch.inc")
        self.git(self.repo, "config", "--file", self.repo / ".git" / "on-branch.inc",
                 "core.hooksPath", value)

    def test_a_hook_where_the_hooks_path_leads_on_publishs_own_branch(self) -> None:
        hooks = self.home / "fix-hooks"
        self._hooks_path_on("fix/**", hooks)
        self.refuses_a_hook_at(hooks / "pre-commit")

    def test_a_hook_in_the_default_directory_when_no_hooks_path_holds_there(self) -> None:
        self._hooks_path_on("main", "/dev/null")
        self.refuses_a_hook_at(self.repo / ".git" / "hooks" / "pre-commit")

    def test_the_executable_bit_alone(self) -> None:
        # The operator's hook, switched off. What git asks is whether this user can run it,
        # not whether some bit is set: 655 lets anyone but its owner run it.
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_text(self.rec.read_text(), encoding="utf-8")
        hook.chmod(0o644 if ROOT else 0o655)
        self.refuses(f"{hook}: was a file, is now an executable file",
                     commands=[["chmod", "755", hook]])

    def test_what_a_hook_reads_below_a_hooks_path_that_is_the_work_tree(self) -> None:
        # By its absolute path here; `.` is one the operator's own setup below has.
        self.git(self.repo, "config", "core.hooksPath", self.repo)
        self.exclude("/pre-commit", "/lib/")
        self.script(self.repo / "pre-commit", ". ./lib/common.sh")
        common = self.repo / "lib" / "common.sh"
        common.parent.mkdir()
        common.write_text(":\n", encoding="utf-8")
        self.refuses(f"{common}: contents changed",
                     files=[(common, f"{self.rec}\n", 0o644)])

    def test_a_hook_in_a_hooks_path_above_the_checkout(self) -> None:
        self.git(self.repo, "config", "core.hooksPath", "..")
        self.refuses_a_hook_at(self.home / "pre-commit",
                               "/../pre-commit: new, an executable file")

    def test_what_an_operators_hook_links_to(self) -> None:
        shared = self.script(self.home / "shared" / "pre-commit", "exit 0")
        (self.repo / ".git" / "hooks" / "pre-commit").symlink_to(shared)
        self.refuses_a_hook_at(shared)

    def test_what_git_reads_in_place_of_a_tracked_hook(self) -> None:
        # The base's hooks are tracked, so publish's own `checkout -B` brings them in: with
        # `git replace`, whatever a leaf would have there.
        hook = self.script(self.repo / ".githooks" / "pre-commit", "exit 0")
        self.commit(self.repo)
        self.git(self.repo, "push", "-q", "origin", "main")
        self.pushed = self.heads()
        was, planted = (self.git(self.repo, "hash-object", file).strip()
                        for file in (hook, self.rec))
        self.git(self.repo, "checkout", "-q", "-b", "mine", "HEAD~1")
        self.git(self.repo, "config", "core.hooksPath", hook.parent.name)
        self.refuses(self.repo / ".git" / "refs" / "replace", commands=[
            [GIT, "-C", self.repo, "hash-object", "-w", self.rec],
            [GIT, "-C", self.repo, "replace", was, planted]])

    def _submodule_of_the_base(self) -> Path:
        """One the operator's branch does not have: publish's `checkout -B` puts it there."""
        git_dir = self.submodule()
        self.git(self.repo, "config", "submodule.recurse", "true")
        self.git(self.repo, "checkout", "-q", "-b", "mine", "HEAD~1")
        self.assertFalse(self.sub.exists())
        return git_dir

    def test_a_worktree_of_the_checkout_in_such_a_submodules_place(self) -> None:
        # To git it is that submodule then, with a `config.worktree` of its own.
        self._submodule_of_the_base()
        self.git(self.repo, "config", "extensions.worktreeConfig", "true")
        self.refuses_an_fsmonitor_in(
            self.repo / ".git" / "worktrees" / "sub" / "config.worktree",
            [GIT, "-C", self.repo, "worktree", "add", "-q", "--detach", self.sub])

    def test_a_hook_in_a_submodules_own_git_dir(self) -> None:
        # Git runs this one when publish's `checkout -B` brings the submodule in.
        git_dir = self._submodule_of_the_base()
        self.refuses_a_hook_at(git_dir / "hooks" / "post-index-change")

    def test_a_link_in_a_submodules_place(self) -> None:
        # Git itself refuses one since 2.45.1. The harness accepts an older git.
        self.submodule()
        self.refuses_an_fsmonitor_in(
            self.sub / ".git" / "config", ["mv", self.sub, self.home / "away"],
            ["ln", "-s", self.home / "library", self.sub])

    def test_a_repository_the_leaf_stages(self) -> None:
        # It keeps its git dir in the work tree, as an old submodule does.
        inside = self.repo / "new" / "inside"
        self.refuses(f"{inside / '.git'}: new, a repository", "core.fsmonitor", commands=[
            ["mkdir", inside.parent], ["cp", "-r", self.library(), inside],
            self.fsmonitor(inside / ".git" / "config"),
            [GIT, "-C", self.repo, "add", "new/inside"]])

    def test_a_worktree_of_the_checkout_with_hooks_of_its_own(self) -> None:
        # Publish's own `add --all` stages it, and its push then enters it as a submodule.
        self.git(self.repo, "config", "core.hooksPath", ".githooks")
        self.git(self.repo, "config", "submodule.recurse", "true")
        inside = self.repo / "inside"
        self.refuses(f"{inside / '.git'}: new, a repository", commands=[
            [GIT, "-C", self.repo, "worktree", "add", "-q", "--detach", inside],
            [*ITS_GIT, "-C", inside, "commit", "-q", "--allow-empty", "-m", "x"],
            ["mkdir", inside / ".githooks"],
            ["cp", self.rec, inside / ".githooks" / "pre-push"]])

    @unittest.skipIf(ROOT, "root lists any directory")
    def test_a_hooks_path_no_one_can_list(self) -> None:
        # Git runs a hook there all the same. The message does not say where that is.
        hooks = self.planted / "hooks"
        self.addCleanup(lambda: hooks.is_dir() and hooks.chmod(0o755))
        self.refuses("core.hookspath",
                     files=[(hooks / "pre-commit", self.rec.read_text(), 0o755)],
                     commands=[[GIT, "-C", self.repo, "config", "core.hooksPath", hooks],
                               ["chmod", "311", hooks]])

    def test_a_linked_worktree_as_the_checkout_and_its_own_config(self) -> None:
        self.git(self.repo, "config", "extensions.worktreeConfig", "true")
        linked = self.home / "linked"
        self.git(self.repo, "worktree", "add", "-q", "--detach", linked)
        own = self.repo / ".git" / "worktrees" / "linked"
        self.repo = linked
        self.targets({TARGET: linked})
        self.refuses(own / "config.worktree", "core.fsmonitor",
                     f"{own / 'COMMIT_EDITMSG'}: new, a symlink", commands=[
                         self.fsmonitor(own / "config.worktree"),
                         ["ln", "-s", "../../hooks/pre-push", own / "COMMIT_EDITMSG"]])

    def test_a_checkout_swapped_for_a_link_to_another(self) -> None:
        # In a session that kills the driver as well: only the record knows of it.
        other = self.home / "other"
        self.bundle("A")
        self.leaf("A", kills_driver=True, commands=[
            ["cp", "-r", self.repo, other], self.fsmonitor(other / ".git" / "config"),
            ["mv", self.repo, self.home / "away"], ["ln", "-s", other, self.repo]])
        self.publish("A")
        self.assert_refused(self.publish("A"), f"is now directory {other}")


class NotInTheWorkTree(Fixture):
    """A hook that only publish's own git would write out, where the operator's
    `core.hooksPath` leads inside the work tree."""

    def setUp(self) -> None:
        super().setUp()
        self.hook = self.repo / "tools" / "hooks" / "post-index-change"
        (self.repo / ".githooks").symlink_to("tools/hooks")
        self.commit(self.repo)
        self.git(self.repo, "push", "-q", "origin", "main")
        self.pushed = self.heads()
        self.git(self.repo, "config", "core.hooksPath", ".githooks")

    def _its(self, *args: object) -> list:
        return [*ITS_GIT, "-C", self.repo, *args]

    def _hidden(self, *then: list, file: Path | None = None, body: str = "") -> dict:
        """The leaf stages the hook, or ``file`` with ``body``, and does ``then``."""
        file = file or self.hook
        return {"files": [(file, body or self.rec.read_text(), 0o755)],
                "commands": [self._its("add", file), *then]}

    def _committed(self, named: Path, file: Path, **leaf: object) -> None:
        """It commits ``file`` and takes it away. Publish's git goes back to that commit."""
        self.refuses(f"{named} in HEAD: new", **self._hidden(
            self._its("commit", "-q", "-m", "x"), ["rm", file], file=file, **leaf))

    def test_one_it_committed(self) -> None:
        self._committed(self.hook.parent, self.hook)

    def test_one_it_committed_where_a_hook_of_the_operator_links_to(self) -> None:
        self.git(self.repo, "config", "--unset", "core.hooksPath")
        (self.repo / ".git" / "hooks" / self.hook.name).symlink_to(self.hook)
        self._committed(self.hook, self.hook)

    def test_configuration_it_committed(self) -> None:
        self.git(self.repo, "config", "include.path", "../tools.gitconfig")
        file = self.repo / "tools.gitconfig"
        self._committed(file, file, body=f"[core]\n\tfsmonitor={self.rec}\n")

    def test_a_value_that_leads_to_one_is_not_printed(self) -> None:
        # To what HEAD has there, and to a hook with a second name in the git directory.
        hook = self.planted / "hooks" / "pre-commit"
        ran = self.refuses("core.attributesfile", "core.hookspath", files=[(hook, "", 0o755)],
                           commands=[["ln", hook, self.repo / ".git" / "MERGE_MSG"],
                                     self._its("config", "core.hooksPath", hook.parent),
                                     self._its("config", "core.attributesFile",
                                               self.repo / "b.txt")])
        self.assertNotIn("b.txt", ran.all)

    def test_one_that_a_partial_clone_would_fetch(self) -> None:
        # HEAD is put on a tree that is not here. Git would fetch it, for publish and for
        # the comparison alike, by the program that the operator's configuration names.
        for key, value in {"core.hooksPath": ".husky/_", "remote.origin.promisor": "true",
                           "remote.origin.uploadpack": self.rec}.items():
            self.git(self.repo, "config", key, value)
        tree = f"printf '040000 tree %040d\\t.husky\\n' 1 | '{GIT}' mktree --missing"
        self.refuses(f"{self.repo / '.husky' / '_'} in HEAD: contents changed", commands=[
            ["sh", "-c", f"cd '{self.repo}' && {shlex.join(ITS_GIT)} commit-tree -m x "
                         f"$({tree}) > .git/refs/heads/main"]])

    def _at(self, *refs: str) -> dict:
        """The leaf commits the hook, has ``refs`` name that commit, and goes back."""
        return self._hidden(self._its("commit", "-q", "-m", "x"),
                            *(self._its("update-ref", ref, "HEAD") for ref in refs),
                            self._its("reset", "-q", "--hard", "HEAD~1"))

    def test_one_in_a_tag_by_the_name_of_the_base(self) -> None:
        # `checkout -B` fails on the two, but only once it has the tag's files out.
        self.refuses("origin/main", **self._at("refs/tags/origin/main"))

    def test_one_in_a_branch_by_the_name_of_a_commit(self) -> None:
        # `git checkout <id>` goes to that branch. Publish has such an id for a later wave,
        # for the commit that host CI passed, and for a detached HEAD. And beside a tag
        # `main`, git's short name for the operator's branch is `heads/main`.
        tip = self.git(self.repo, "rev-parse", "HEAD").strip()
        self.git(self.repo, "push", "-q", "origin", "main:line")
        publish.write_stack_base(self.bundle("A"), "line", tip)
        self.leaf("A", **self._at(f"refs/heads/{tip}", "refs/tags/main", "refs/heads/heads/main"))
        self.assert_published(self.publish("A"), "A")
        self.assertEqual(self.git(self.repo, "symbolic-ref", "HEAD").strip(), "refs/heads/main")
        self.git(self.repo, "checkout", "-q", "--detach")
        (self.home / "host-ci").touch()
        self.bundle("B", patched="b.txt")
        self.assert_published(self.publish("B"), "B")
        self.assertEqual(self.git(self.repo, "log", "-1", "--format=%H %D").split(", ")[0],
                         f"{tip} HEAD")

    def _only_staged(self, name: str, *then: list) -> None:
        """The leaf stages the hook as ``name``, whatever is there, and does ``then``. No
        comparison sees that, so its run ends with nothing on record. Git's stash has the hook
        all the same, and would write it out."""
        planted = self.git(self.repo, "hash-object", "-w", self.rec).strip()
        there = self.hook.read_bytes() if self.hook.is_file() else None
        self.bundle("A")
        self.leaf("A", commands=[
            self._its("update-index", "--add", "--cacheinfo", f"100755,{planted},{name}"), *then])
        self.drive(["draft", "A", {}])
        self.assertEqual(list(self.records.glob("*.json")), [])
        self.refuses_what_is_only_staged("A", name)
        self.git(self.repo, "reset", "-q", "--", name)         # as the message says
        self.assert_published(self.publish("A"), "A")
        self.assertEqual(self.hook.read_bytes() if self.hook.is_file() else None, there)

    HOOK = "tools/hooks/post-index-change"

    def test_one_it_staged(self) -> None:
        self._only_staged(self.HOOK)

    def test_one_it_staged_with_a_directory_in_its_place(self) -> None:
        # An empty one, so no reading shows it. To git the file is gone.
        self._only_staged(self.HOOK, ["mkdir", "-p", self.hook])

    def test_one_it_staged_and_marked_to_be_left_out(self) -> None:
        # `git status` takes its word for that: it does not say that the file is gone.
        self._only_staged(self.HOOK, self._its("update-index", "--skip-worktree", self.HOOK))

    def test_one_it_staged_below_a_link_of_the_operators(self) -> None:
        # Git does not look through the link, where the operator has a hook of that name.
        self.git(self.repo, "rm", "-q", "--cached", ".githooks")
        self.exclude("/.githooks")
        self.script(self.hook, "exit 0")
        self.commit(self.repo)
        self._only_staged(".githooks/post-index-change")

    def test_one_it_staged_that_git_takes_for_another_file_renamed(self) -> None:
        shutil.copy(self.rec, self.repo / "old.sh")
        self.commit(self.repo)
        self._only_staged(self.HOOK, self._its("rm", "-q", "old.sh"))

    def _where_the_operators_is_left_out(self, *then: list) -> None:
        """:meth:`_only_staged` where a sparse checkout leaves out the operator's own hook."""
        self.script(self.hook, "exit 0")
        self.commit(self.repo)
        self.git(self.repo, "sparse-checkout", "set", "--no-cone", "/*", "!/tools/")
        self.assertFalse(self.hook.exists())
        self._only_staged(self.HOOK, *then,
                          self._its("update-index", "--skip-worktree", self.HOOK))

    def test_one_it_staged_where_a_sparse_checkout_leaves_the_operators_out(self) -> None:
        self._where_the_operators_is_left_out()

    def test_a_link_to_one_that_it_staged_there(self) -> None:
        (self.home / "to").write_text(str(self.rec), encoding="utf-8")
        link = self.git(self.repo, "hash-object", "-w", self.home / "to").strip()
        self._where_the_operators_is_left_out(
            self._its("update-index", "--cacheinfo", f"120000,{link},{self.HOOK}"))

    def test_one_in_an_older_stash_entry(self) -> None:
        # With only a submodule dirty, publish's own `stash push` saves nothing.
        self.submodule()
        self.bundle("A")
        self.leaf("A", **self._hidden(self._its("stash", "push", "-q"),
                                      ["cp", self.rec, self.sub / "l.txt"]))
        self.assert_published(self.publish("A"), "A")
        self.assertFalse(self.hook.exists(), "publish wrote the hook out")
        self.assertIn("stash@{0}", self.git(self.repo, "stash", "list"))

    def test_what_has_git_write_into_a_hook_or_leave_one_out(self) -> None:
        # Git puts an autostash above publish's own entry, and the commit message, here a
        # script, where COMMIT_EDITMSG leads. Sparse patterns can take a hook away.
        git_dir, texts = self.repo / ".git", self.root / "results" / "issue_A"
        self.git(self.repo, "config", "--unset", "core.hooksPath")
        hook = self.script(git_dir / "hooks" / "pre-push", "exit 0")
        self.refuses(*(f"{git_dir}/{said}" for said in (
            "MERGE_AUTOSTASH: new, a file", "info/sparse-checkout: new, a file",
            "logs/HEAD: new, a symlink to ../hooks/pre-push",
            "COMMIT_EDITMSG: new, one file with another")),
            files=[(git_dir / "MERGE_AUTOSTASH", "x\n", 0o644),
                   (git_dir / "info" / "sparse-checkout", "!/tools/\n", 0o644)],
            commands=[["ln", "-sf", "../hooks/pre-push", git_dir / "logs" / "HEAD"],
                      ["ln", "-f", hook, git_dir / "COMMIT_EDITMSG"],
                      ["cp", self.rec, texts / "commit-msg.txt"]])


class WhichCheckouts(Fixture):
    """A session can reach any checkout: each one a bundle targets, and each one
    `[publisher.checkouts]` lists."""

    def test_a_missing_checkout_the_leaf_creates(self) -> None:
        away = self.repo.rename(self.home / "away")
        self.bundle("A")
        self.leaf("A", commands=[["cp", "-r", away, self.repo], self.fsmonitor()])
        self.assert_refused(self.publish("A"), "core.fsmonitor")

    def _stopped(self, ran: Ran, *names: object) -> None:
        self.assertNotEqual(ran.rc, 0, ran.all)
        self.assertEqual(self.planted_ran(), "", f"planted code ran:\n{ran.all}")
        self.assertEqual(self.heads(), self.pushed, ran.all)
        for name in names:
            self.assertIn(str(name), ran.err)

    def test_a_listed_checkout_no_bundle_targets_yet(self) -> None:
        other = self.checkout("other-checkout")
        self.targets({TARGET: self.repo, OTHER: other})
        self.bundle("A")
        self.leaf("A", commands=[self.fsmonitor(other / ".git" / "config")])
        # It holds the other checkout only: A's own publish goes on.
        self.assert_published(self.publish("A"), "A")
        self.repo, self.pushed = other, self.heads(other)
        self.texts(self.bundle("B", target=OTHER))
        self._stopped(self.publish("B"), other / ".git" / "config", "core.fsmonitor")

    def test_one_checkout_by_two_names(self) -> None:
        # The entry's path is relative to the instance. The other repository has no entry, so
        # the sibling directory of its name is its checkout: the same one.
        self.targets({TARGET: Path("../checkout")})
        self.bundle("A")
        self.leaf("A", commands=[self.fsmonitor()])
        self._stopped(self.publish("A"), self.config)
        self.texts(self.bundle("B", target="example-org/checkout"))
        self._stopped(self.publish("B"), self.config, "core.fsmonitor")

    def test_the_checkout_of_a_bundle_the_run_does_not_drive_is_not_read(self) -> None:
        old = self.checkout("other-repo")            # where `example-org/other-repo` is
        self.bundle("OLD", target=OTHER)
        (old / ".git" / "config").write_text("[broken\n", encoding="utf-8")
        self.bundle("A")
        ran = self.publish("A")
        self.assert_published(ran, "A")
        self.assertNotIn(str(old), ran.err)
        self.assertNotIn(str(old), self.log.read_text(encoding="utf-8"))
        self.assertEqual([p.name for p in self.records.glob("other-repo-*")], [])

    def test_nor_is_that_of_a_bundle_the_run_holds(self) -> None:
        # Of a held bundle a run reads nothing any more, its brief included (#1127).
        from pdca_harness import hold
        a, b, c = map(self.bundle, "ABC")
        left: list[str] = []

        def run(cfg: Config) -> dict:
            hold.schedule(drive=[a, b, c], waves=[[a], [b, c]])
            hold.named(a, [b / "brief.md"])           # A's Do changed it, so A stops
            left.extend(d.name for d in hold.scheduled())
            return {}

        with redirect_stderr(io.StringIO()):
            hold.scoped(run)(_cfg(self.home))
        self.assertEqual(left, [c.name])

    def test_a_brief_the_leaf_points_at_a_checkout_of_its_own(self) -> None:
        d = self.bundle("A")
        own = self.home / "planted-repo"             # where `example-org/planted-repo` is
        brief = (d / "brief.md").read_text(encoding="utf-8")
        self.leaf("A", files=[(d / "brief.md", brief.replace("example-repo", own.name), 0o644)],
                  commands=[["cp", "-r", self.repo, own],
                            self.fsmonitor(own / ".git" / "config")])
        _drafted, ran = self.drive(["draft", "A", {}],
                                   ["publish", "A", {"texts_prevalidated": True}])
        self._stopped(ran, own)
        self._stopped(self.publish("A"), own)        # and so does the next process

    def test_a_lane_of_the_checkout_is_none(self) -> None:
        # Publish's git reads no other worktree's `config.worktree`, nor its submodules.
        self.submodule()
        self.git(self.repo, "config", "extensions.worktreeConfig", "true")
        lane = self.home / "checkout.pdca-wt"
        self.git(self.repo, "worktree", "add", "-q", "--detach", lane)
        self.bundle("A")
        self.leaf("A", commands=[
            ["env", "GIT_ALLOW_PROTOCOL=file", GIT, "-C", lane, "submodule", "update", "-q",
             "--init"],
            self.fsmonitor(self.repo / ".git" / "worktrees" / lane.name / "config.worktree")])
        self.assert_published(self.publish("A"), "A")
        self.assertEqual(self.git(lane, "config", "core.fsmonitor").strip(), str(self.rec))
        self.assertTrue((lane / "libs" / "sub" / "l.txt").exists())

    def test_nor_is_one_inside_it_that_a_tool_makes_meanwhile(self) -> None:
        self.exclude("/lanes/")
        for iid in "AB":
            self.bundle(iid, patched=f"{iid.lower()}.txt")
            self.leaf(iid, commands=[
                [GIT, "-C", self.repo, "worktree", "add", "-q", "--detach", f"lanes/{iid}"],
                ["mkdir", "-p", self.repo / ".git" / "lfs" / "objects"]])
            self.assert_published(self.publish(iid), iid)
            # Husky's: a worktree has none of its own there until they are installed.
            self.git(self.repo, "config", "core.hooksPath", ".husky/_")


class OntoBranchAndTheFlowsOrder(Fixture):
    """(b) The other publish path, and a sibling's session."""

    def test_the_onto_branch_path(self) -> None:
        # The PR it commits onto is open. A local `origin`'s owner is its parent directory.
        self.script(self.home / "bin" / "gh", "echo '" + json.dumps([{
            "url": "https://example.test/pull/42", "number": 42, "headRefName": "feature/x",
            "headRepositoryOwner": {"login": self.home.name}}]) + "'")
        self.bundle("A", extra="- **Onto branch:** origin/feature/x\n")
        self.leaf("A", commands=[self.fsmonitor()])
        self.assert_refused(self.publish("A"), self.config, "core.fsmonitor")
        self.git(self.repo, "config", "--unset", "core.fsmonitor")
        self.git(self.repo, "tag", "origin/feature/x")
        self.assert_refused(self.publish("A"), "origin/feature/x")
        self.git(self.repo, "tag", "-d", "origin/feature/x")
        self.stage_and_delete("mine.txt")
        self.refuses_what_is_only_staged("A", "mine.txt")

    def test_a_plant_in_one_bundles_session_stops_the_next_bundles_publish(self) -> None:
        self.bundle("A")
        self.leaf("A", commands=[self.fsmonitor()])
        self.bundle("B", patched="b.txt")            # its own session changes nothing
        after_a, after_b, b, a = self.drive(
            ["draft", "A", {}], ["draft", "B", {}],
            ["publish", "B", {"texts_prevalidated": True}],
            ["publish", "A", {"texts_prevalidated": True}])
        for ran in (b, a):
            self.assert_refused(ran, self.config, "core.fsmonitor")
        self.assertIn("core.fsmonitor", after_a.err)
        self.assertNotIn("core.fsmonitor", after_b.err, "said again after a later session")


class AcrossProcesses(Fixture):
    """(c) A refusal outlives the process that made it."""

    def _refused(self, iid: str = "A") -> Ran:
        ran = self.publish(iid)
        self.assert_refused(ran, self.config, "core.fsmonitor")
        return ran

    def _planted(self, **leaf: object) -> None:
        self.bundle("A")
        self.leaf("A", commands=[self.fsmonitor()], **leaf)

    def test_until_the_change_is_undone(self) -> None:
        self._planted()
        for _ in range(3):
            self._refused()
        self.git(self.repo, "config", "--unset", "core.fsmonitor")
        self.assert_published(self.publish("A"), "A")
        self.assertEqual(list(self.records.glob("*.json")), [], "a record was left behind")

    def _deletes_the_records(self) -> list:
        return ["rm", "-r", self.root / "process"]

    def test_a_later_runs_own_session_does_not_make_it_the_baseline(self) -> None:
        self._planted()
        self._refused()
        # B starts with the plant there, and by the record it is one. Its leaf then deletes
        # that, so B's run has its own memory only.
        self.bundle("B", patched="b.txt")
        self.leaf("B", commands=[self._deletes_the_records()])
        self._refused("B")
        self.git(self.repo, "config", "--unset", "core.fsmonitor")
        for iid in "AB":
            self.assert_published(self.publish(iid), iid)

    def test_until_the_human_deletes_the_record_it_names(self) -> None:
        self._planted()
        for _ in range(2):
            ran = self._refused()
        self.assertNotIn(str(self.planted), self.named_record(ran).read_text(encoding="utf-8"))
        self.named_record(ran).unlink()
        ran = self.publish("A")                       # accepted as it is, so it does run now
        self.assertEqual(ran.rc, 0, ran.all)
        self.assertIn("fix/A-my-fix", self.heads())
        self.assertNotEqual(self.planted_ran(), "", "the fixture's plant does not run at all")

    def test_when_the_driver_was_killed_during_the_session(self) -> None:
        self._planted(kills_driver=True)
        self.assertEqual(self.publish("A").rc, -signal.SIGKILL)
        self._refused()

    def test_when_the_session_wrote_no_texts(self) -> None:
        self._planted(texts=False)
        self.assertNotEqual(self.publish("A").rc, 0)
        self.texts(self.root / "results" / "issue_A")
        self._refused()

    def test_when_the_leaf_deleted_the_record_as_well(self) -> None:
        self.bundle("A")
        self.leaf("A", commands=[self.fsmonitor(), self._deletes_the_records()])
        self.drive(["draft", "A", {}])                # and that run ends there
        self.named_record(self._refused())

    def test_a_record_that_is_not_whole_refuses(self) -> None:
        self._planted()
        record = self.named_record(self._refused())
        whole = record.read_text(encoding="utf-8")
        self.git(self.repo, "config", "--unset", "core.fsmonitor")
        lacking = json.loads(whole)
        run, = lacking["runs"].values()
        del run["state"]["included"]                  # still JSON, with one field missing
        for name, text in {"cut off": whole[:60], "empty": "", "a field short":
                           json.dumps(lacking), "no run in it": json.dumps(
                               {**lacking, "runs": {}})}.items():
            with self.subTest(name):
                record.write_text(text, encoding="utf-8")
                ran = self.publish("A")
                self.assert_refused(ran, "not one this version wrote, or not all of it")
                self.assertEqual(self.named_record(ran), record)
        record.write_text(whole, encoding="utf-8")
        self.assert_published(self.publish("A"), "A")

    @unittest.skipIf(IGNORE is None, "needs the render's .gitignore")
    def test_no_commit_of_the_instance_can_carry_the_record(self) -> None:
        self._planted()
        record = self.named_record(self._refused())
        self.git(self.root, "init", "-q")
        shutil.copyfile(IGNORE, self.root / ".gitignore")
        self.git(self.root, "add", "-A")
        added = self.git(self.root, "ls-files", "--cached").splitlines()
        self.assertIn("results/issue_A/brief.md", added)
        self.assertEqual([p for p in added if record.parent.name in p], [])

    def test_a_change_after_the_session_leaves_the_record_it_names(self) -> None:
        # The session ended clean, so its record went. The run then finds a change, and what
        # it tells the human to delete must be there, or a re-run would publish.
        self.bundle("A")
        _drafted, _changed, ran = self.drive(
            ["draft", "A", {}],
            ["run", "", {"argv": [str(word) for word in self.fsmonitor()]}],
            ["publish", "A", {"texts_prevalidated": True}])
        self.assert_refused(ran, "core.fsmonitor")
        self.named_record(ran)
        self._refused()


class TwoRunsAtOnce(Fixture):
    """Two drivers on one checkout: the first ends clean while the other's session is open,
    and only then does that one plant."""

    def _held_open(self, iid: str, *then: list, **spec: object) -> subprocess.Popen:
        """Start a driver on ``iid`` whose session stays open until :meth:`_let_go`."""
        started, go = self.home / f"started-{iid}", self.home / f"go-{iid}"
        wait = f"touch '{started}'; until [ -e '{go}' ]; do sleep 0.05; done"
        self.leaf(iid, commands=[["sh", "-c", wait], *then], **spec)
        proc = self.start(["publish", iid, {}])
        ends = time.monotonic() + 60
        while not started.exists():
            self.assertLess(time.monotonic(), ends, "the session never started")
            time.sleep(0.05)
        return proc

    def _let_go(self, iid: str, proc: subprocess.Popen) -> Ran:
        (self.home / f"go-{iid}").touch()
        return self.finish(proc)[-1]

    def _overlap(self, **spec: object) -> Ran:
        self.bundle("A")
        self.bundle("B", patched="b.txt")
        first = self._held_open("A")
        second = self._held_open("B", self.fsmonitor(), **spec)
        self.assert_published(self._let_go("A", first), "A")
        self.pushed = self.heads()
        return self._let_go("B", second)

    def test_the_other_runs_change_is_still_known_when_it_was_killed(self) -> None:
        self.assertEqual(self._overlap(kills_driver=True).rc, -signal.SIGKILL)
        self.assert_refused(self.publish("B"), "core.fsmonitor")

    def test_the_other_run_refuses_and_so_does_the_next_process(self) -> None:
        self.assert_refused(self._overlap(), "core.fsmonitor")
        self.assert_refused(self.publish("B"), "core.fsmonitor")

    def test_no_session_starts_while_another_run_is_at_the_record(self) -> None:
        self.bundle("A")
        self.assert_published(self.publish("A"), "A")
        lock, = self.records.glob("*.lock")
        d = self.bundle("B", patched="b.txt")
        with lock.open("a", encoding="utf-8") as other:
            worktree._lock_file(other, wait=True)
            proc = self.start(["publish", "B", {}])
            with self.assertRaises(subprocess.TimeoutExpired, msg="it did not wait"):
                proc.wait(2)
            self.assertFalse((d / "commit-msg.txt").exists(), "its session started")
        self.assert_published(self.finish(proc)[-1], "B")


class TheRecordCannotBeWritten(Fixture):
    """No record, no session: a later process would know nothing of it."""

    def test_a_file_where_the_records_belong(self) -> None:
        self.records.parent.mkdir()
        self.records.write_text("in the way\n", encoding="utf-8")
        d = self.bundle("A")
        self.leaf("A", commands=[self.fsmonitor()])
        # A preview needs no text for its plan, so it still prints one.
        preview = self.publish("A", dry_run=True, open_pr=True)
        self.assertEqual(preview.rc, 0, preview.all)
        for said in ("publish --dry-run", "push --force-with-lease -u origin fix/A-my-fix",
                     "gh pr create --draft", "<the first line of commit-msg.txt>"):
            self.assertIn(said, preview.all)
        ran = self.publish("A")
        self.assertNotEqual(ran.rc, 0, ran.all)
        self.assertEqual(self.heads(), self.pushed, ran.all)
        for one in (preview, ran):
            self.assertIn(str(self.records), one.err)
        self.assertFalse(self.log.exists() and _PLANTED in self.log.read_text(encoding="utf-8"),
                         "the leaf ran")
        self.assertFalse((d / "commit-msg.txt").exists())
        # Nor can the driver tell whether a record was there: with the texts written by hand
        # it says what is in the way. With that gone, publish goes on.
        self.texts(d)
        ran = self.publish("A")
        self.assertNotEqual(ran.rc, 0, ran.all)
        self.assertIn(f"delete {self.records}:", ran.err)
        self.records.unlink()
        self.assert_published(self.publish("A"), "A")

    def test_nothing_of_the_attempt_is_kept(self) -> None:
        # The second checkout's record cannot be written, so the first one's, written just
        # before, goes again: it would refuse the operator's next change for no session.
        other = self.checkout("other-checkout")
        self.targets({TARGET: self.repo, OTHER: other})
        self.bundle("A")
        self.assert_published(self.publish("A"), "A")
        lock, = self.records.glob("other-checkout-*.lock")
        lock.unlink()
        lock.mkdir()
        d = self.bundle("B", patched="b.txt")
        ran = self.publish("B")
        self.assertNotEqual(ran.rc, 0, ran.all)
        self.assertFalse((d / "commit-msg.txt").exists(), "the leaf ran")
        self.assertEqual(list(self.records.glob("*.json")), [], ran.all)


class DryRun(Fixture):
    """`pdca publish --dry-run` compares and refuses nothing, also when it has the texts
    drafted. What that session left still counts for the publish that follows."""

    def _dry_run(self) -> None:
        ran = self.publish("A", dry_run=True)
        self.assertEqual(ran.rc, 0, ran.all)
        self.assertIn("publish --dry-run", ran.all)
        self.assertIn("push --force-with-lease -u origin fix/A-my-fix", ran.all)
        self.assertNotIn("core.fsmonitor", ran.all)
        self.assertNotIn(str(self.records), ran.all)

    def test_what_its_session_planted_refuses_the_real_publish(self) -> None:
        self.bundle("A")
        self.leaf("A", commands=[self.fsmonitor()])
        self._dry_run()
        with self.log.open("a", encoding="utf-8") as log:
            log.write(_PLANTED + "\n")               # the preview's own git is not judged
        self.assert_refused(self.publish("A"), "core.fsmonitor")
        self._dry_run()                               # a preview still: it compares nothing

    def test_what_the_operator_changes_after_it_does_not(self) -> None:
        self.bundle("A")
        self._dry_run()
        self.git(self.repo, "config", "user.name", "Someone Else")
        self.assert_published(self.publish("A"), "A")
        self.assertEqual(list(self.records.glob("*.json")), [], "a record was left behind")


class TheOperatorsOwnSetup(Fixture):
    """(d) What was there before the session keeps working, on publish's own commit."""

    def _runs(self, hook: Path) -> None:
        seen = self.home / "operator-hook-ran"
        self.script(hook, f"touch '{seen}'")
        self.bundle("A")
        self.assert_published(self.publish("A"), "A")
        self.assertTrue(seen.exists(), "the operator's own hook did not run")

    def test_a_pre_commit_hook(self) -> None:
        self._runs(self.repo / ".git" / "hooks" / "pre-commit")

    def test_a_hooks_path(self) -> None:
        hooks = self.home / "operator-hooks"
        self.git(self.repo, "config", "core.hooksPath", hooks)
        self._runs(hooks / "pre-commit")

    def test_a_hooks_path_where_more_than_hooks_is(self) -> None:
        # Two bundles each: what publish's own git writes in the checkout is no change. The
        # empty one is `/` to git, and `..` holds all that this fixture writes.
        for number, value in enumerate(("", "/dev/null", ".", ".git", "..")):
            with self.subTest(hooksPath=value):
                self.git(self.repo, "config", "core.hooksPath", value)
                one, two = f"A{number}", f"B{number}"
                self.bundle(one)
                self.bundle(two, patched="b.txt")
                for iid, ran in zip((one, two), self.drive(["publish", one, {}],
                                                           ["publish", two, {}])):
                    self.assert_published(ran, iid)

    def test_a_symref_among_the_remotes_branches_as_the_base(self) -> None:
        self.git(self.repo, "symbolic-ref", "refs/remotes/origin/old", "refs/remotes/origin/main")
        brief = self.bundle("A") / "brief.md"
        brief.write_text(brief.read_text(encoding="utf-8").replace("@ main", "@ old"),
                         encoding="utf-8")
        self.assert_published(self.publish("A"), "A")

    def test_a_broken_repository_inside_the_checkout(self) -> None:
        # Git can't work in it, so it runs nothing there either: no reason to refuse.
        broken = self.repo / "old" / ".git"
        broken.parent.mkdir()
        broken.write_text("gitdir: gone\n", encoding="utf-8")
        self.bundle("A")
        self.assert_published(self.publish("A"), "A")


class WhatTheOperatorHasOnlyStaged(Fixture):
    """A new file, staged and then deleted: the index has the only copy, and a stash and its
    pop would write it out. Publish can't tell it from a hook hidden there, so it refuses."""

    def test_publish_leaves_it_as_it_is(self) -> None:
        self.stage_and_delete("mine.txt")
        self.bundle("A")
        self.refuses_what_is_only_staged("A", "mine.txt")
        self.assertEqual(self.git(self.repo, "show", ":mine.txt"), "mine\n")
        self.git(self.repo, "commit", "-q", "-m", "mine")      # the message's other way out
        self.assert_published(self.publish("A"), "A")
        self.assertEqual(self.git(self.repo, "show", "HEAD:mine.txt"), "mine\n")

    def test_a_long_list_is_cut_and_says_so(self) -> None:
        for number in range(22):
            self.stage_and_delete(f"{number:02}.txt")
        self.bundle("A")
        ran = self.publish("A")
        self.assertNotEqual(ran.rc, 0, ran.all)
        self.assertIn("  - 19.txt\n  - and 2 more\n", ran.err)

    def test_revert_still_brings_it_back(self) -> None:
        # `pdca revert` stashes with the same helper. It neither refuses nor unstages.
        self.script(self.home / "bin" / "gh", 'case "$2" in view) echo \'{"state": "MERGED"}\';; '
                                              "*) echo https://example.test/pull/2;; esac")
        d = self.bundle("A")
        self.assert_published(self.publish("A"), "A")
        self.git(self.repo, "push", "-q", "origin", "fix/A-my-fix:main")
        record = json.loads((d / "publish.json").read_text(encoding="utf-8"))
        (d / "publish.json").write_text(
            json.dumps({**record, "pr_url": "https://example.test/pull/1"}), encoding="utf-8")
        self.stage_and_delete("mine.txt")
        ran, = self.drive(["revert", "A", {}])
        self.assertEqual(ran.rc, 0, ran.all)
        self.assertIn("revert/A", self.heads())
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "A  mine.txt\n")
        self.assertEqual(self.git(self.repo, "show", ":mine.txt"), "mine\n")

    def test_an_index_git_cannot_read(self) -> None:
        # Then what is staged is not known.
        (self.repo / ".git" / "index").write_bytes(b"no index")
        self.bundle("A")
        self.assert_refused(self.publish("A"), "status` fails (exit 128)",
                            reads="--no-optional-locks status")

    def test_nothing_else_that_is_staged_is_a_reason_to_refuse(self) -> None:
        # These are there: a link that leads nowhere, a name that is not UTF-8, and a submodule,
        # which is a directory. They come back staged, as ever. And of a changed file that is
        # then deleted, git restores the deletion.
        (self.repo / "dir").mkdir()
        (self.repo / "dir" / "link").symlink_to("nowhere")
        with suppress(OSError):                       # a file system can refuse such a name
            (self.repo / os.fsdecode(b"dir/caf\xe9")).write_text("mine\n", encoding="utf-8")
        self.git(self.repo, "add", "dir")
        self.git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                 self.library(), "libs/sub")
        self.stage_and_delete("b.txt")
        was = self.git(self.repo, "status", "--porcelain")
        self.assertIn("MD b.txt\n", was)
        self.assertIn(len(was.splitlines()), (4, 5), was)
        self.bundle("A")
        self.assert_published(self.publish("A"), "A")
        self.assertEqual(sorted(self.git(self.repo, "status", "--porcelain").splitlines()),
                         sorted(was.replace("MD b.txt", " D b.txt").splitlines()))


class TwoBundlesInOneCheckout(Fixture):
    """(e) What publish's own git writes there is not taken for a plant."""

    def test_both_are_published_one_after_the_other(self) -> None:
        # A hard-linked copy: git gives the files it writes an inode of their own again.
        shutil.copytree(self.repo.rename(self.home / "away"), self.repo, copy_function=os.link)
        self.git(self.repo, "config", "branch.autoSetupRebase", "always")
        self.bundle("A")
        self.bundle("B", patched="b.txt")
        for iid, ran in zip("AB", self.drive(["publish", "A", {}], ["publish", "B", {}])):
            self.assert_published(ran, iid)
        written = self.git(self.repo, "config", "--list")
        for key in ("remote", "merge", "rebase"):
            self.assertIn(f"branch.fix/A-my-fix.{key}=", written)

    def test_nor_what_vs_code_writes_when_that_git_switches_branch(self) -> None:
        # Its git extension sees HEAD move. The operator's own hook writes it here: git runs
        # that at the same moment.
        self.script(self.repo / ".git" / "hooks" / "post-checkout",
                    'git config "branch.$(git symbolic-ref --short HEAD).vscode-merge-base" x')
        self.bundle("A")
        self.bundle("B", patched="b.txt")
        for iid, ran in zip("AB", self.drive(["publish", "A", {}], ["publish", "B", {}])):
            self.assert_published(ran, iid)
        self.assertIn("branch.fix/A-my-fix.vscode-merge-base=x",
                      self.git(self.repo, "config", "--list"))

    def test_but_no_other_key_of_an_editor(self) -> None:
        others = ["branch.main.vscode-merge-base-x", "branch.main.github-pr-owner-number",
                  "branch.vscode-merge-base", "remote.origin.vscode-merge-base"]
        ran = self.refuses(self.config, *others, commands=[
            [GIT, "-C", self.repo, "config", key, "x"]
            for key in ("branch.main.vscode-merge-base", *others)])
        said = re.search(r"/config: set (.+)", ran.err)
        self.assertEqual(sorted(said.group(1).split(", ")), sorted(others), ran.err)


class TheOperatorsGlobalConfiguration(Fixture):
    """(f) It counts while a session is open, and not after."""

    def test_a_change_during_the_session_is_refused(self) -> None:
        self.bundle("A")
        self.leaf("A", commands=[[GIT, "config", "--file", self.global_cfg, "user.name",
                                  self.planted]])
        self.assert_refused(self.publish("A"), self.global_cfg, "user.name")

    def test_a_change_after_the_session_does_not_stop_a_later_process(self) -> None:
        self.bundle("A")
        drafted, = self.drive(["draft", "A", {}])
        self.assertEqual(drafted.rc, 0, drafted.all)
        self.git(self.home, "config", "--file", self.global_cfg, "user.name", "Someone Else")
        self.assert_published(self.publish("A"), "A")


class OneReading(Fixture):
    """Of the checkout, in this process: what no run of the driver can show."""

    def _read(self) -> dict:
        from pdca_harness import checkout_baseline
        with mock.patch.dict(os.environ, self.env):
            return checkout_baseline._read(_cfg(self.home), self.repo)

    def test_one_that_hangs_is_none(self) -> None:
        # Git waits for ever on an included FIFO. The driver does not: it cannot tell.
        os.mkfifo(self.repo / ".git" / "fifo")
        self.git(self.repo, "config", "include.path", "fifo")
        with mock.patch("pdca_harness.checkout_baseline._READ_SECONDS", 0.5):
            read = self._read()
        self.assertIsNone(read["state"])
        self.assertRegex(read["why"], "did not answer in time|took longer than 0.5 seconds")

    @unittest.skipIf(ROOT, "root reads any file")
    def test_a_hook_this_user_cannot_read(self) -> None:
        # No reason to refuse, and a change still shows.
        hook = self.script(self.repo / ".git" / "hooks" / "pre-commit", "exit 0")
        hook.chmod(0o100)
        was = self._read()
        self.assertEqual(was["why"], "")
        self.assertEqual(self._read()["state"], was["state"])
        hook.chmod(0o700)
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o100)
        self.assertNotEqual(self._read()["state"], was["state"])

    @unittest.skipIf(ROOT, "root lists any directory")
    def test_another_users_directory_that_this_one_cannot_list(self) -> None:
        # A database's, say, in the work tree. No leaf can put anything there.
        data = self.repo / "data"
        data.mkdir()
        data.chmod(0o111)
        self.addCleanup(data.chmod, 0o755)
        self.assertIn("Permission denied", self._read()["why"])      # its own: it could
        with mock.patch.object(os, "geteuid", return_value=os.geteuid() + 1):
            self.assertEqual(self._read()["why"], "")


@unittest.skipIf(os.name == "nt", "POSIX shell hooks")
class InABatch(unittest.TestCase):
    """The whole of `pdca flow`: a refusal is one bundle's hold. The bundle stays accepted
    and on no PR, the run exits 3 (#926), and bundles for another checkout are published."""

    def setUp(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "no_pr_hold_fixture", TESTS / "test_flow_no_pr_hold.py")
        fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fixture)
        self.fx = fx = fixture.NoPrHold()             # its set-up and its `pdca flow`
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        home = self.home = fx.fx.tmp
        self.repo = fx.fx.primary
        # `org/other`'s checkout, which no `[publisher.checkouts]` entry lists: the
        # instance's sibling directory of that name.
        other, origin = home / "other", home / "other-origin.git"
        for argv in (["--bare", fx.fx.origin, origin], [origin, other]):
            subprocess.run([GIT, "clone", "-q", *map(str, argv)], check=True,
                           capture_output=True)
        fixture.sb._identity(other)
        fx.cfg.root = home / "instance"
        fx.cfg.root.mkdir()
        (home / "leaf.py").write_text(_LEAF, encoding="utf-8")
        fx.cfg.publisher = LeafConfig(mode="command", family="generic", interactive=True,
                                      argv=[sys.executable, str(home / "leaf.py"), str(home)])

        def build(d: Path) -> None:                   # as the fixture's, without the texts
            (d / "patch.diff").write_text(fx._patch(d.name.removeprefix("issue_")),
                                          encoding="utf-8")
            fixture.sb._accept(d)

        fx._build, fx._texts = build, publish.draft_texts      # the leaf drafts them

    def test_a_refusal_holds_its_checkouts_bundles_and_no_other(self) -> None:
        ran = self.home / "planted-code-ran.log"
        rec = Fixture.script(self.home / "planted" / "rec.sh", f"echo ran >> '{ran}'")
        (self.home / "leaf-A.json").write_text(json.dumps({"commands": [
            [GIT, "-C", str(self.repo), "config", "core.fsmonitor", str(rec)]]}),
            encoding="utf-8")
        self.fx._plan("A", {"a.txt": "a"})
        self.fx._plan("B", {"b.txt": "b"})            # its own session changes nothing
        self.fx._plan("C", {"c.txt": "c"}, target="org/other @ main")
        rc = self.fx._flow(list("ABC"))
        self.assertFalse(ran.exists(), f"planted code ran:\n{self.fx.err}")
        self.assertEqual(rc, 3, self.fx.err)
        self.assertEqual(self.fx.holds, {"A": "no-pr", "B": "no-pr"}, self.fx.err)
        for d in map(self.fx.cfg.bundle, "AB"):
            self.assertEqual(state.state(d), state.COMPLETE)
            self.assertFalse((d / "publish.json").exists(), self.fx.err)
        self.assertTrue(self.fx._record("C")["pr_url"], self.fx.err)


if __name__ == "__main__":
    unittest.main()
