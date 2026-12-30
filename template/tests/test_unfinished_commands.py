"""Every command respects a bundle that an unfinished beat holds (issue #1297; stdlib unittest).

A driver that dies in the middle of a gate run leaves a record beside its bundle, and the bundle
reads HELD (#1294, `test_unfinished_gate_run`). Up to the accept each command asked that record;
the ones after it did not: `publish`, merge mode, `revert`, `cleanup`, `split`, `revalidate` and
`try` acted on what a row had planted, or wrote over the record. Here a gate run is really killed
(SIGKILL) again, and every command is a new process, a merge attempt too:

  (a) each refuses a held bundle in one line that names the files and the record, and changes
      neither the bundle nor anything on the host; `record` commits it under no circumstances;
  (b) `pdca flow` drives nothing when a bundle that it was named is held, and goes on without one
      that it only came across;
  (c) a dependent of a held bundle waits, and its line names the record;
  (d) in a run and outside one, the scans over the bundle root leave a held bundle out, and the
      base guards refuse while there is one;
  (e) a command that refuses, fails on the host or finds nothing to do leaves the record, which
      shows what a row that outlived its driver writes next;
  (f) one that goes on removes a record that holds nothing, right before its first write (before a
      push or a merge it only leaves out what it writes itself), and where that cannot be it stops
      before the host is touched;
  (g) `publish` and `revert` record a step on the host that is done, whatever became of the bundle
      meanwhile, and say so. Where that record cannot be written, the line holds it;
  (i) `pdca status` and `pdca waves` show a held bundle and read nothing of it;
  (j) the record of a gate run that is still going is left alone.

The host is a script named `gh`, and a local git origin. The instance, the scripts and the driver
are those of `test_unfinished_gate_run` (`_Case`). As there, only what exists without the change
is imported, so without it these fail on their own assertions.

Run from the template root:  PYTHONPATH=src python -m unittest tests.test_unfinished_commands
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import shlex
import shutil
import subprocess as sp
import unittest
from pathlib import Path
from unittest import mock

from pdca_harness import (act, cleanup, flow, hold, integrate, leaves, merged, publish, state,
                          waves)
from pdca_harness import record as recording
from pdca_harness.config import Config
from tests.test_unfinished_gate_run import (_ROOT, _Case, _plants, _tick, _tree, _write, FORGED,
                                            FORGED_PATCH, PATCH, RECORDS, SINGLE)

#: The texts `publish` wants, so that it drafts none and corrects none.
TEXTS = {"commit-msg.txt": "fix: f\n\nFixes #7\n", "pr-description.md": "## Summary\n\nFixes #7\n"}
#: One with a link after the closing keyword, which it corrects before it opens a PR.
LINKED = {**TEXTS, "pr-description.md": "## Summary\n\nFixes [#7](https://x.example/7)\n"}
PR = "https://github.com/org/repo/pull/1"
#: What `publish` leaves of a PR, and one that merge mode has marked as its own already.
PUBLISHED = {"pr_url": PR, "repo": "org/repo", "base": "main", "branch": "fix/7-hold"}
MARKED = {**PUBLISHED, "merge_eligible": True}
#: An instance whose tracker is on GitHub, so that `gh` is asked, and what `pdca try` launches.
TRACKER = '[tracker]\nsystem = "github"\nurl = "https://github.com/org/repo"'
TRY = '[manual_test]\ncmd = \': > "$TEST_MARKS/tried"\''
#: A brief whose fix goes onto the branch of a PR there is, and no PR of its own.
ONTO = "- **Onto branch:** origin/theirs\n"
#: What another bundle changes, so that nothing of it is in the way of :data:`PATCH`.
OTHER_PATCH = "--- /dev/null\n+++ b/g\n@@ -0,0 +1 @@\n+g\n"
#: A check of the host's own that fails, run before a push.
HOST_CI = '[[gates.host_ci]]\ncmd = "exit 1"'
#: The check of the texts, which keeps those that it read, and then does ``does``.
T4 = """[[gates.checks]]
id = "T4-texts"
tier = "T4"
label = "texts"
scope = "bundle"
gating = true
cmd = 'cd "$PDCA_BUNDLE"; cat commit-msg.txt > "$TEST_MARKS/message"; \
cat pr-description.md > "$TEST_MARKS/body"; echo >> "$TEST_MARKS/checks"; {does}'
"""
#: Merge mode, on the checks that the host itself requires.
MERGES = 'wave_mode = "merge"\nmerge_requires = "required"\n'
#: Each `gh` command that changes something on the host.
CHANGES = ("pr create", "pr edit", "pr ready", "pr merge", "pr close", "issue create",
           "issue close")

#: One attempt of a merge-mode run to merge the PR of the bundle named, or its plan of one.
MERGE = """
import sys
from pdca_harness import merge
from pdca_harness.config import Config
merge._sleep = lambda secs: None
cfg = Config.load()
sys.exit(merge.merge_wave(cfg, [cfg.bundle(sys.argv[1])], dry_run="--dry-run" in sys.argv))
"""

#: A gate run over the bundle at a path, with no drive claim: an archived one has none.
GATES = """
import sys
from pathlib import Path
from pdca_harness import gates
from pdca_harness.config import Config
gates.run_gates(Path(sys.argv[1]), Config.load())
"""

#: `pdca`, but the first time that it comes to the function ``at``, and ``when``, a gate run over
#: bundle 7 is killed (one on which the drive claim does not tell, as from another host). ``then``
#: is what happens next.
KILLED_MEANWHILE = """
import os, subprocess, sys, time
from pathlib import Path
from pdca_harness import cli, flow, publish
does, marks = {at}, Path(os.environ["TEST_MARKS"])

def _first(*args, **kw):
    if not ({when}):
        return does(*args, **kw)
    {at} = does
    other = subprocess.Popen([sys.executable, "-c", {gates!r}, "results/issue_7"])
    while not (marks / "ready").exists() and other.poll() is None:
        time.sleep(0.02)
    other.kill()
    other.wait()
    (marks / "go").touch()
    while (marks / "ready").exists() and not (marks / "done").exists():
        time.sleep(0.02)
    lock = next(Path("results/.unfinished-beats").glob("*.lock"))
    {then}
    return does(*args, **kw)

{at} = _first
sys.exit(cli.main(sys.argv[1:]))
"""

#: `pdca`, but the record of a held bundle goes right after the first look at it, as where the
#: operator releases that one just then. Each look at a bundle's record is noted.
SEEN_ONCE = """
import os, sys
from pathlib import Path
from pdca_harness import cli, unfinished
look, looks = unfinished.found, Path(os.environ["TEST_MARKS"], "looks")

def found(d):
    held = look(d)
    with looks.open("a") as log:
        print(Path(d).name, file=log)
    if held is not None:
        held.record.unlink()
    return held

unfinished.found = found
sys.exit(cli.main(sys.argv[1:]))
"""


#: `pdca`, but a row empties the patch of bundle 7 for the moment in which the run looks what texts
#: there are to check: it writes that file anew, say.
EMPTY_FOR_A_MOMENT = """
import sys
from pathlib import Path
from pdca_harness import cli, publish
look, patch = publish.draft_texts, Path("results/issue_7/patch.diff")

def draft_texts(*args, **kw):
    was = patch.read_bytes()
    patch.write_text("")
    try:
        return look(*args, **kw)
    finally:
        patch.write_bytes(was)

publish.draft_texts = draft_texts
sys.exit(cli.main(sys.argv[1:]))
"""


def _killed_meanwhile(at: str, *, when: str = "True", then: str = "pass") -> str:
    return KILLED_MEANWHILE.format(gates=GATES, at=at, when=when, then=then)


def _no_text(d: Path, name: str) -> str:
    """The shell command that leaves in file ``name`` of bundle ``d`` what is no text."""
    return f"printf '\\377\\n' > {shlex.quote(str(d / name))}\n"


def _published(**rec: object) -> dict[str, str]:
    return {"publish.json": json.dumps({**PUBLISHED, **rec})}


def _proposal() -> str:
    """What `split --accept` makes two children from."""
    child = "<!-- pdca:child child-{0} -->\n- **Slug:** s{0}\n<!-- pdca:end child-{0} -->\n"
    return "<!-- pdca:split-proposal v1 -->\n" + child.format(1) + child.format(2)


class _Commands(_Case):
    """The host, and what a command did there."""

    def _afresh(self) -> None:
        """The host too is as it was: its `gh` was asked nothing, and its repo is at the base."""
        super()._afresh()
        shutil.rmtree(self.tmp / "aside", ignore_errors=True)    # where a row moved the bundle to
        for name in ("gh", "moved", "tried", "judged", "sent", "message", "body", "checks"):
            (self.out / name).unlink(missing_ok=True)
        base = self._target("rev-list", "--max-parents=0", "main").strip()
        self._target("checkout", "-qfB", "main", base)
        self._target("push", "-qf", "origin", "main")
        for b in self._pushed():
            if b != "main":
                self._target("push", "-q", "origin", f":{b}")
        self._target("fetch", "-qp", "origin")

    def _target(self, *args: str) -> str:
        """The host's `git`, not the driver's, in the target's checkout."""
        return sp.run(["git", "-C", str(self.primary), *args], check=True, capture_output=True,
                      text=True).stdout

    def _merged(self) -> None:
        """What bundle 7 changed is in the base by now, so that a revert has something to undo."""
        (self.primary / "f").write_text("fixed\n", encoding="utf-8")
        self._target("commit", "-qam", "fix")
        self._target("push", "-q", "origin", "main")

    def _host(self, *, pr: str = "OPEN", issue: str = "OPEN", base: str = "main",
              at: dict[str, str] | None = None) -> None:
        """A `gh` for which the PR is in state ``pr``, on ``base`` until it is edited, a review
        keeps it from merging, and the issue is in state ``issue``. At a command, by its first two
        words, it first does the shell that ``at`` has for it. It notes them all."""
        out = shlex.quote(str(self.out))
        view = {"state": pr, "headRefOid": "1" * 40, "baseRefName": "BASE",
                "isCrossRepository": False, "mergeStateStatus": "BLOCKED",
                "reviewDecision": "CHANGES_REQUESTED", "latestReviews": [], "url": PR}
        arms = "".join(f'"{verb}") {does}\n;;\n' for verb, does in (at or {}).items())
        (self.bin / "gh").write_text(
            f'#!/bin/sh\necho "$*" >> {out}/gh\ncase "$1 $2" in\n{arms}esac\n'
            f'case "$1 $2" in\n"pr view") b={shlex.quote(base)}; [ -e {out}/moved ] && b=main\n'
            f'  echo {shlex.quote(json.dumps(view))} | sed "s|BASE|$b|";;\n'
            f'"pr edit") : > {out}/moved;;\n"pr create") echo {PR};;\n"pr merge") exit 1;;\n'
            f'"issue view") echo \'{{"state": "{issue}", "stateReason": "COMPLETED"}}\';;\n'
            f'"issue create") echo "https://github.com/org/repo/issues/$((70 + $(grep -c '
            f'"^issue create" {out}/gh)))";;\nesac\n', encoding="utf-8")
        (self.bin / "gh").chmod(0o755)

    def _their_pr(self) -> str:
        """The PR that :data:`ONTO` is about, on the host: what `gh` is to do when asked for it."""
        self._target("push", "-q", "origin", "main:theirs")
        self._target("fetch", "-q", "origin")
        pr = {"url": PR, "number": 1, "headRefName": "theirs",
              "headRepositoryOwner": {"login": self.origin.parent.name}}
        return f"echo {shlex.quote(json.dumps([pr]))}"

    def _git_at(self, verb: str, does: str) -> None:
        """A `git` that at its ``verb`` first does ``does``."""
        self._git(f'case " $* " in *" {verb} "*)\n{does}\n;; esac')

    def _noted(self, name: str) -> str:
        """What a script has written into its file ``name`` by now."""
        note = self.out / name
        return note.read_text(encoding="utf-8") if note.exists() else ""

    def _asked(self) -> list[str]:
        """Each `gh` command there was, by its arguments."""
        return self._noted("gh").splitlines()

    def _on_host(self) -> list[str]:
        """What changed there: each `gh` command that did, by its first two words, and each branch
        that was pushed."""
        return [*(v for line in self._asked() if (v := " ".join(line.split()[:2])) in CHANGES),
                *(b for b in self._pushed() if b != "main")]

    def _run(self, *args: str) -> sp.CompletedProcess:
        """``args`` as `pdca` takes them, or a merge attempt."""
        return self._pdca(*args[1:], code=MERGE) if args[0] == "merge" else self._pdca(*args)

    def _said(self, got: sp.CompletedProcess, d: Path) -> list[str]:
        """Each line that says ``d`` is held. (`cleanup` prints its own to stdout, as the row it
        has for that bundle.)"""
        return [ln for ln in (got.stdout + got.stderr).splitlines()
                if f"{d.name} is held — " in ln]

    def _names_it(self, line: str, *names: str) -> None:
        """``line`` names each of ``names`` and the one record there is."""
        for name in (*names, str(self._record())):
            self.assertIn(json.dumps(name), line)

    def _outlived(self, d: Path, plants: dict[str, str], *, driver: str = "",
                  extra: str = "") -> contextlib.AbstractContextManager[None]:
        """A gate run over ``d`` that is killed; its row goes on after the block, and then plants
        ``plants``."""
        self._configure(row=self._script(waits=True, after=_plants(d, plants)), driver=driver,
                        extra=extra)
        return self._orphaned("gates", d.name.removeprefix("issue_"))

    def _leftover(self, was: str, files: dict[str, str]) -> Path:
        """:meth:`_clean_leftover`, of a tracker item with no brief yet too."""
        if was not in (state.UNPLANNED, state.RESOLVED):
            return self._clean_leftover(was, files)
        d = self.results / "issue_7"
        d.mkdir()
        _write(d, files)
        self._configure(row=self._script(waits=True))
        self._killed("gates", "7")
        self.assertEqual((self._reads(), len(self._records())), (was, 1))
        return d


class HeldIsRefused(_Commands):
    """(a), (i): what a held bundle, whose files read COMPLETE, is not given to."""

    #: Each command on bundle 7; every one of them does something where it is not held.
    COMMANDS = (("publish", "7"), ("publish", "7", "--dry-run"), ("revert", "7"),
                ("revalidate", "7"), ("split", "7"), ("split", "7", "--accept"),
                ("split", "7", "--accept", "--ids", "71,72"), ("try", "7"), ("cleanup", "7"),
                ("cleanup", "7", "--apply"), ("waves", "7"), ("merge", "7"))

    def _held_with(self, files: dict[str, str]) -> Path:
        """:meth:`_held_bundle` in which ``files`` were before the run."""
        d = self._bundle(built=True, brief="- **Depends on:** 99\n")
        _write(d, files)
        self._configure(row=self._script(_plants(d, FORGED), waits=True))
        self._killed("gates", "7")
        self._configure(driver=MERGES, extra=f"{TRACKER}\n\n{TRY}")
        return d

    def test_each_command_refuses_in_one_line_and_changes_nothing(self) -> None:
        d = self._held_with({**TEXTS, **_published(), "split-proposal.md": _proposal()})
        self._host()
        before = _tree(self.results)
        for args in self.COMMANDS:
            with self.subTest(command=" ".join(args)):
                got = self._run(*args)
                said = self._said(got, d)
                self.assertEqual((got.returncode, len(said)), (1, 1), got.stdout + got.stderr)
                self._names_it(said[0], *FORGED)
                self.assertEqual((_tree(self.results), self._on_host(), self._ran()),
                                 (before, [], False), got.stderr)
                self.assertFalse((self.out / "tried").exists())

    def test_the_same_commands_act_on_it_once_the_record_is_deleted(self) -> None:
        """So the test above would notice one that does not refuse."""
        d = self._held_with({**TEXTS, **_published(), "split-proposal.md": _proposal()})
        self._host()
        before = _tree(d)
        self._record().unlink()
        for args in (("publish", "7"), ("revert", "7"), ("revalidate", "7"), ("try", "7"),
                     ("cleanup", "7", "--apply"), ("merge", "7")):
            with self.subTest(command=" ".join(args)):
                self.assertEqual(self._reads(), state.COMPLETE)
                if args[0] == "cleanup":
                    self._host(pr="MERGED")
                self._run(*args)
                self.assertTrue(self._on_host() or (self.out / "tried").exists()
                                or _tree(d) != before, "it did nothing")
                self.assertEqual(self._on_host() == [], args[0] in ("revalidate", "try"))
                self._afresh()
                self._bundle(built=True, brief="- **Depends on:** 99\n")
                _write(d, {n: b.decode() for n, b in before.items() if b is not None})
                self._host()

    def test_a_cleanup_of_all_goes_on_without_it_and_does_not_fail(self) -> None:
        d = self._held_with(_published())
        other = self._bundle("8", built=True)
        _write(other, {**FORGED, **_published()})
        self._host(pr="MERGED")
        before = _tree(d)
        for args, closed in (((), []), (("--apply",), ["issue close"])):
            with self.subTest(args=args):
                got = self._pdca("cleanup", *args)
                said = self._said(got, d)
                self.assertEqual((got.returncode, len(said)), (0, 1), got.stdout + got.stderr)
                self._names_it(said[0], *FORGED)
                self.assertIn("issue_8 [COMPLETE", got.stdout)
                self.assertEqual((self._on_host(), _tree(d)), (closed, before))

    def test_nor_does_it_fail_for_one_that_is_held_since_its_row_was_planned(self) -> None:
        """Named, that one fails it; and what fails it otherwise still does."""
        closes = (state.COMPLETE, _published(), {"pr": "MERGED"}, state.COMPLETE)
        settles = (state.UNPLANNED, {"notes.json": '{"title": "t"}'}, {"issue": "CLOSED"},
                   state.RESOLVED)
        reopens = (state.RESOLVED, {"notes.json": '{"resolved": {}}'}, {}, state.UNPLANNED)
        ends = (state.AWAITING_SIGNOFF, {}, {"issue": "CLOSED"}, state.DISCONTINUED)
        comment, broken = {"tracker-comment.md": "planted\n"}, {"notes.json": "{"}
        planned, due = '*" 8 "*', "*comments*"   # once 7 has its row, or right before its close
        for (was, files, says, then), ids, plants, when, at, rc in (
                (closes, (), comment, planned, {}, 0),
                (closes, ("7", "8"), comment, planned, {}, 1),
                (closes, (), comment, planned, {"issue close": "exit 1"}, 1),
                (closes, (), comment, due, {}, 0),
                (settles, (), broken, planned, {}, 0), (settles, (), {}, "", {}, 1),
                (reopens, (), comment, planned, {}, 0), (reopens, (), {}, "", {}, 1),
                (ends, (), comment, planned, {}, 0)):
            with self.subTest(was=was, ids=ids, plants=[*plants], when=when, at=at):
                self._afresh()
                other = self.results / "issue_8"
                if was in (state.COMPLETE, state.AWAITING_SIGNOFF):
                    self._reach(was, "8")
                other.mkdir(exist_ok=True)
                _write(other, files)
                d = self._leftover(was, files)
                self._configure(extra=TRACKER)
                if plants:
                    at = {**at, "issue view": f'case "$*" in {when})\n{_plants(d, plants)};; esac'}
                else:
                    self._unlockable("7")            # its record cannot go
                self._host(at=at, **says)
                before = _tree(d)
                got = self._pdca("cleanup", *ids, "--apply")
                self.assertEqual((got.returncode, len(self._said(got, d))),
                                 (rc, int(bool(plants))), got.stdout + got.stderr)
                self.assertIn("cleanup: issue_7 ", got.stderr)
                self.assertEqual(_tree(d), {**before, **{n: t.encode()
                                                         for n, t in plants.items()}})
                self.assertEqual(self._reads("8"), then, got.stderr)
                self.assertEqual([ln.split()[2] for ln in self._asked()
                                  if ln.startswith("issue close")],
                                 ["8"] if was == state.COMPLETE else [])

    def test_no_record_of_results_takes_it_in(self) -> None:
        d = self._held_with(_published())
        _write(self._bundle("8", built=True), FORGED)
        self._configure(extra='[records]\nmode = "commit"')
        for a in (("init", "-q"), ("config", "user.email", "t@example.com"),
                  ("config", "user.name", "T")):
            sp.run(["git", "-C", str(self.root), *a], check=True)

        def committed() -> set[str]:
            got = sp.run(["git", "-C", str(self.root), "ls-files", "results"], check=True,
                         capture_output=True, text=True)
            return {Path(p).parts[1] for p in got.stdout.splitlines()}

        before = _tree(d)
        got = self._pdca("record", "7")
        self.assertEqual((got.returncode, committed()), (0, set()), got.stderr)
        line = next((ln for ln in got.stderr.splitlines() if "excluded" in ln), "")
        self.assertIn(f"issue_7 is {state.HELD}", line)
        self._names_it(line)
        got = self._pdca("record")
        self.assertEqual((got.returncode, committed()), (0, {"issue_8"}), got.stderr)
        self.assertNotIn("issue_7", got.stderr)
        self.assertEqual((self._reads(), _tree(d)), (state.HELD, before))

    def test_status_and_waves_show_it_and_read_nothing_of_it(self) -> None:
        d = self._held_with({**_published(), "gates-pending.json": "{}\n"})
        self.assertRegex(self._pdca("status").stdout, rf"(?m)^{state.HELD} +issue_7$")
        self._bundle("8", target="")
        before = _tree(d)
        got = self._pdca("waves", "7", "8")
        self.assertEqual((got.returncode, len(self._said(got, d))), (1, 1), got.stderr)
        self.assertEqual(got.stdout, "")
        record, looks = self._record(), self.out / "looks"
        kept = record.read_bytes()
        for ids, held in ((("7", "8"), 1), (("7", "7"), 1), (("8",), 0)):    # one look at each
            got = self._pdca("waves", *ids, code=SEEN_ONCE)
            self.assertEqual((got.returncode, len(self._said(got, d)), len(self._records())),
                             (held, held, 1 - held), got.stderr)
            self.assertEqual(looks.read_text(encoding="utf-8").split(),
                             [f"issue_{i}" for i in dict.fromkeys(ids)])
            looks.unlink()
            record.write_bytes(kept)
        got = self._pdca("waves")                        # else its edge to 99 would refuse this
        self.assertEqual((got.returncode, got.stderr), (0, ""))
        self.assertEqual(got.stdout.split("wave 0:")[1].split(), ["8"], got.stdout)
        shutil.move(d / "brief.md", self.out)            # nor is a brief what makes it listed
        self.assertEqual(self._pdca("waves", "7").returncode, 1)
        shutil.move(self.out / "brief.md", d)
        self.assertEqual(_tree(d), before)


class NamedOrNot(_Commands):
    """(b), (c): a `flow` that is given a held bundle by name, and one that comes across it."""

    def test_a_flow_that_was_named_it_drives_nothing(self) -> None:
        d, other = self._held_bundle(), self._bundle("8", target="")
        briefs = self.tmp / "briefs"
        briefs.mkdir()
        shutil.copyfile(other / "brief.md", briefs / "9.md")
        before = _tree(self.results)
        for args in (("7", "8"), ("8", "7"), ("7",),
                     ("9", "7", "--from-briefs", str(briefs))):
            with self.subTest(flow=args):
                got = self._pdca("flow", *args)
                said = self._said(got, d)
                self.assertEqual((got.returncode, len(said)), (1, 1), got.stderr)
                self._names_it(said[0], *FORGED)
                self.assertIn("No bundle was driven", said[0])
                self.assertEqual((_tree(self.results), self._ran()), (before, False))
        with contextlib.redirect_stderr(io.StringIO()) as said:    # nor a caller of its own
            got = flow.flow_ids(Config.load(self.root), ["8", "7"])
        self.assertEqual(got, {"8": state.PLANNED, "7": state.HELD}, said.getvalue())
        self.assertEqual(_tree(self.results), before)
        got = self._pdca(code=SINGLE)
        self.assertEqual((got.stdout.strip(), len(self._said(got, d))), (state.HELD, 1),
                         got.stderr)

    def test_a_batch_goes_on_without_it_and_its_partners_are_driven(self) -> None:
        d = self._held_bundle()
        self._bundle("8", target="")
        self._bundle("10", target="", brief="- **Conflicts with:** 7\n")
        self._configure()
        before = _tree(d)
        got = self._pdca("flow", "--from-csv", "none.csv")
        said = self._said(got, d)
        self.assertEqual((got.returncode, len(said)), (0, 1), got.stderr)     # nor fails for it
        self._names_it(said[0], *FORGED)
        self.assertEqual([self._reads(i) for i in ("7", "8", "10")],
                         [state.HELD, state.COMPLETE, state.COMPLETE], got.stderr)
        self.assertEqual(_tree(d), before)

    def test_a_dependent_waits_and_its_line_names_the_record(self) -> None:
        d = self._held_bundle()
        dependent = self._bundle("9", target="", brief="- **Depends on:** 7\n")
        self._bundle("8", target="")
        before = _tree(d), _tree(dependent)
        for args, driver, rc in ((("9",), 'wave_mode = "none"\n', 1), (("9",), "", 2),
                                 (("--from-csv", "none.csv"), "", None)):
            with self.subTest(flow=args, driver=driver):
                self._configure(driver=driver)
                got = self._pdca("flow", *args)
                if rc is not None:
                    self.assertEqual(got.returncode, rc, got.stderr)
                self.assertEqual((_tree(d), _tree(dependent)), before, got.stderr)
                lines = [ln for ln in got.stderr.splitlines()
                         if "issue_9" in ln and "(held by the record" in ln]
                self.assertTrue(lines, got.stderr)
                self._names_it(lines[0])
                self.assertEqual("prerequisite(s) not ready" in lines[0], rc == 1, lines[0])
        self.assertEqual(self._reads("8"), state.COMPLETE)            # the rest of that batch

    def test_nor_is_a_branch_in_its_brief_believed_where_a_merge_is_waited_for(self) -> None:
        """In none mode, a dependent whose prerequisite can never land on its base is refused with
        the advice to change one of the two briefs. A held one's brief says nothing of that."""
        for planted in ("- **Repo + branch target:** org/repo @ elsewhere\n",
                        "- **Repo + branch target:** org/repo @ main\n" + ONTO):
            with self.subTest(planted=planted):
                self._afresh()
                d = self._bundle(built=True)
                self._configure(row=self._script(_plants(d, {"brief.md": planted}), waits=True))
                self._killed("gates", "7")
                other = self._bundle("8", brief="- **Depends on:** 7\n")
                self._configure(driver='wave_mode = "none"\n')
                self._host()
                before = _tree(d), _tree(other)
                for args in (("--from-csv", "none.csv"), ("8",)):
                    got = self._pdca("flow", *args, "--no-publish")
                    self.assertEqual((got.returncode, _tree(d), _tree(other)), (1, *before),
                                     got.stderr)
                    line = next((ln for ln in got.stderr.splitlines() if "issue_8" in ln), "")
                    self.assertIn("issue_8 skipped — prerequisite(s) not ready (7 (held by the "
                                  "record ", line, got.stderr)
                    self._names_it(line, "brief.md")
                    self.assertIn("Release issue_7 (", line)
                    for wrong in ("elsewhere", "theirs", "never", "drop the"):
                        self.assertNotIn(wrong, got.stderr)
                got = self._pdca("waves", "8")
                self.assertEqual((got.returncode, got.stderr), (0, ""))
                _write(other, {**FORGED, **TEXTS, "patch.diff": PATCH})
                got = self._pdca("publish", "8")
                self.assertEqual((got.returncode, self._on_host()), (1, []), got.stderr)
                self.assertIn("Release issue_7 (", got.stderr)
                self.assertNotIn("declares `Depends on: 7`", got.stderr)

    def test_a_split_parent_s_held_child_is_not_adopted(self) -> None:
        d = self._held_bundle()
        self._bundle("8", target="")
        _write(self._bundle("500", target=""), {
            "close-disposition": "split\n", **FORGED,
            "split-lineage.json": json.dumps({"version": 1, "children": ["7", "8"]})})
        self._configure()
        before = _tree(d)
        got = self._pdca("flow", "500")
        self.assertEqual(self._reads("8"), state.COMPLETE, got.stderr)
        said = self._said(got, d)
        self.assertEqual(len(said), 1, got.stderr)
        self._names_it(said[0], *FORGED)
        self.assertIn("As a child of issue_500 it was NOT adopted", said[0])
        end = next((ln for ln in got.stderr.splitlines() if "did not drive all" in ln), "")
        self.assertIn("— 7 (held by", end)               # in flight, and only that one
        self.assertIn("`pdca flow 7`", end)
        self._names_it(end)
        self.assertEqual((self._reads("7"), _tree(d)), (state.HELD, before))

    def _accepted(self, files: dict[str, str], iid: str = "7", **kw) -> Path:
        """Bundle ``iid``, for which the next `flow` records an accept, with ``files``."""
        d = self._reach(state.AWAITING_SIGNOFF, iid, **kw)
        _write(d, {**files, "signoff-decision": "accept\n"})
        _tick(d)
        return d

    def test_a_run_that_stops_at_one_for_its_record_fails(self) -> None:
        """One that is on no PR yet only makes a run exit 3 (`cli._RC_HELD`), and this one says
        more: nothing publishes it before it is released, or nothing says what it holds by now.
        What depends on it is not built, nor is a `Conflicts with` partner that comes after it."""
        planted, stuck = {"patch.diff": FORGED_PATCH}, "lock.unlink(); lock.mkdir()"
        for how, plants, at, then, pushed, reads in (
                ("held before the push", planted, "publish.publish", "pass", False, state.HELD),
                ("so it is in merge mode", planted, "publish.publish", "pass", False,
                 state.HELD),
                ("nor can its brief be read, which alone names that partner", "brief.md",
                 "publish.publish", "pass", False, state.HELD),
                ("held after it", {}, "publish.publish", "pass", True, state.HELD),
                ("its record cannot go", {}, "publish.publish", stuck, False, state.COMPLETE),
                ("so its texts are not drafted", {}, "publish.draft_texts", stuck, False,
                 state.COMPLETE),
                ("nor do they pass the check", {}, "publish._t4_passes", stuck, False,
                 state.COMPLETE)):
            with self.subTest(how=how):
                self._afresh()
                edge = "- **Conflicts with:** {}\n".format
                d = self._accepted({} if "draft" in at else TEXTS,
                                   brief=edge(9) if "alone" in how else "")
                self._bundle("8", brief="- **Depends on:** 7\n")
                self._bundle("9", brief="" if "alone" in how else edge(7))
                merges = "merge mode" in how
                does = _no_text(d, plants) if isinstance(plants, str) else _plants(d, plants)
                self._configure(row=self._script(waits=True, after=does),
                                publisher=self._script(), driver=MERGES if merges else "",
                                extra=T4.format(does="exit 1") if "t4" in at else "")
                self._host()
                if pushed:
                    self._git_at("push", _plants(d, planted))
                got = self._pdca("flow", "7", "8", "9", code=_killed_meanwhile(at, then=then))
                self.assertEqual((got.returncode, self._reads()), (1, reads), got.stderr)
                self.assertEqual((d / "publish.json").exists(), pushed, got.stderr)
                self.assertNotIn("run `pdca publish", got.stderr)      # which would refuse too
                self.assertRegex(got.stderr, r"(?m)^flow: issue_7.* the record of an unfinished "
                                 "beat is in the way of its publish, and its branch was "
                                 f"{'' if pushed else 'not '}pushed; see its `publish:` line")
                self.assertEqual((self._reads("8"), self._reads("9")),
                                 (state.PLANNED, state.PLANNED))
                line = next(ln for ln in got.stderr.splitlines()
                            if ("this wave boundary" if merges else "integration fold") in ln)
                self.assertIn("is held by now (held by the record" if reads == state.HELD else
                              "has no branch of this run on record", line)
                line = next(ln for ln in got.stderr.splitlines() if "issue_9 held — it `Con" in ln)
                self.assertEqual("Release issue_7 (" in line, reads == state.HELD, line)
                self.assertEqual("pushed no branch" in line, reads != state.HELD, line)

    def test_so_does_one_whose_push_has_no_record(self) -> None:
        """No line says that nothing was pushed, or sends the operator to `pdca publish` for it. It
        ends as any run does, too where the whole bundle is gone."""
        aside = self.tmp / "aside"
        for driver, ids in (("", ("7", "8")), (MERGES, ("7", "8")), ("", ("7",))):
            for how in ("a directory", "no bundle"):
                with self.subTest(driver=driver, flow=ids, there=how):
                    self._afresh()
                    d = self._accepted(TEXTS)
                    self._bundle("8", brief="- **Depends on:** 7\n")
                    self._configure(publisher=self._script(), driver=driver)
                    self._host()
                    self._git_at("push", f"mkdir -p {shlex.quote(str(d / 'publish.json'))}"
                                 if how == "a directory" else f"[ -e {aside} ] || mv {d} {aside}")
                    got = self._pdca("flow", *ids)
                    self.assertNotIn("Traceback", got.stderr)
                    self.assertEqual(d.exists(), how == "a directory")
                    aside.rename(d) if aside.exists() else None
                    self.assertEqual((got.returncode, self._reads(), self._reads("8")),
                                     (1, state.COMPLETE, state.PLANNED), got.stderr)
                    self.assertIn("fix/7-hold", self._pushed())
                    self.assertIn("issue_7 — its branch was pushed, but publish.json could not be "
                                  "written; see its `publish:` line above", got.stderr)
                    self.assertIn("publish: issue_7 — the push is done, but the driver's own "
                                  "record of it could not be written", got.stderr)
                    self.assertEqual("issue_7 has no branch of this run on record" in got.stderr,
                                     (how, len(ids)) == ("a directory", 2), got.stderr)
                    for wrong in ("run `pdca publish", "(`pdca publish", "pushed no branch",
                                  "NOT published", "is on no PR"):
                        self.assertNotIn(wrong, got.stderr)

    def test_one_on_no_pr_yet_is_held_by_what_a_row_writes_next(self) -> None:
        """Its branch is pushed, and the line says to open that PR or to run it again. Until the row
        writes, that is all there is to it: the run exits 3 (`cli._RC_HELD`)."""
        for writes, ends in ((True, (1, state.HELD)), (False, (3, state.COMPLETE))):
            with self.subTest(the_row_writes=writes):
                self._afresh()
                d = self._accepted(TEXTS)
                self._configure(row=self._script(waits=True), publisher=self._script())
                self._host(at={"pr create": "exit 1"})
                got = self._pdca("flow", "7", code=_killed_meanwhile("publish.publish", then=(
                    "flow._sweep_quietly = lambda *_: "
                    f"Path({str(d / 'patch.diff')!r}).write_text({FORGED_PATCH!r})")
                    if writes else "pass"))
                self.assertEqual((got.returncode, self._reads()), ends, got.stderr)
                self.assertEqual((self._on_host(), len(self._records())),
                                 (["pr create", "fix/7-hold"], 1), got.stderr)
                self.assertEqual("issue_7 reads HELD at the end of this run (held by the record "
                                 in got.stderr, writes, got.stderr)
                there = self._target("ls-remote", "origin")
                self._host()
                got = self._pdca("flow", "7")
                self.assertEqual((got.returncode, self._reads()), ends, got.stderr)
                self.assertEqual(self._target("ls-remote", "origin"), there)

    def test_what_builds_on_it_through_another_one_waits_too(self) -> None:
        """9 builds on 8, and 8 on 7, which is held only once 8 is accepted. What the files of 7
        say by then is no reason to build 9 without its work. Nor is that 9 names no target, and
        that is not what its line says then."""
        was = (self._bundle() / "brief.md").read_text(encoding="utf-8")
        for of_8, target in ((OTHER_PATCH, "org/repo @ main"), ("", "org/repo @ main"),
                             (OTHER_PATCH, "")):         # 8 needs no patch, or 9 no target
            for planted in ({"patch.diff": FORGED_PATCH}, {"patch.diff": ""},
                            {"brief.md": was.replace("@ main", "@ elsewhere")}):
                with self.subTest(patch_of_8=bool(of_8), target_of_9=target, planted=planted):
                    self._afresh()
                    d = self._accepted(TEXTS)
                    texts = {n: text.replace("#7", "#8") for n, text in TEXTS.items()}
                    self._accepted({**texts, "patch.diff": of_8}, "8",
                                   brief="- **Depends on:** 7\n")
                    self._bundle("9", brief="- **Depends on:** 8\n", target=target)
                    self._configure(row=self._script(waits=True, after=_plants(d, planted)),
                                    publisher=self._script())
                    self._host()
                    got = self._pdca("flow", "7", "8", "9", code=_killed_meanwhile(
                        "publish.publish", when="args[1] == '8'"))
                    self.assertEqual((got.returncode, *map(self._reads, "789")),
                                     (1, state.HELD, state.COMPLETE, state.PLANNED), got.stderr)
                    line = next((ln for ln in got.stderr.splitlines() if "issue_9 held" in ln), "")
                    self.assertIn("issue_7 is held by now (held by the record ", line, got.stderr)
                    self._names_it(line, *planted)
                    self.assertIn("Release issue_7 (", line)
                    self.assertNotIn("publish it", line)

    def test_so_it_does_where_the_files_of_that_one_cannot_be_read(self) -> None:
        """A row can leave there what is no text, and at any time: before the run looks at what 9
        builds on, or as it reads what those say."""
        reads = "sys._getframe(1).f_code.co_name == 'build_bundle_base' and args and " \
                "sys._getframe(1).f_locals['d'].name == 'issue_9'"
        for at, when in (("publish.publish", "args[1] == '8'"),
                         ("flow.integrate.build_bundle_base", "args[1].name == 'issue_9'"),
                         ("flow.integrate._fold_candidates", reads),       # right before it does
                         ("flow.integrate._prepare_worktree", reads),      # there is more to read
                         ("flow.integrate._member_cut_point",
                          "[p.name for p in args[2:4]] == ['issue_9', 'issue_7']")):
            for name, there in (("patch.diff", None), ("patch.diff", ""), ("brief.md", None),
                                ("stack-base", None)):
                with self.subTest(at=at, planted=name, there=there):
                    self._afresh()
                    d = self._accepted(TEXTS)
                    texts = {n: text.replace("#7", "#8") for n, text in TEXTS.items()}
                    self._accepted({**texts, "patch.diff": OTHER_PATCH}, "8",
                                   brief="- **Depends on:** 7\n")
                    self._bundle("9", brief="- **Depends on:** 8\n")
                    does = _no_text(d, name) if there is None else _plants(d, {name: there})
                    self._configure(row=self._script(waits=True, after=does),
                                    publisher=self._script())
                    self._host()
                    got = self._pdca("flow", "7", "8", "9", code=_killed_meanwhile(at, when=when))
                    self.assertNotIn("Traceback", got.stderr)
                    self.assertEqual((got.returncode, *map(self._reads, "789")),
                                     (1, state.HELD, state.COMPLETE, state.PLANNED), got.stderr)
                    line = next((ln for ln in got.stderr.splitlines() if "issue_9 held" in ln), "")
                    self.assertIn("issue_7 is held by now (held by the record ", line, got.stderr)
                    self._names_it(line, name)
                    self.assertIn("Release issue_7 (", line)
                    self.assertNotIn("Re-publish", line)

    def test_nor_is_a_patch_that_cannot_be_read_taken_for_none(self) -> None:
        """Nor once nothing holds its bundle, as where the operator has accepted it as it stands."""
        for ids in (("8",), ("7", "8")):
            with self.subTest(flow=ids):
                self._afresh()
                d = self._reach(state.COMPLETE)
                self._bundle("8", brief="- **Depends on:** 7\n")
                self._configure(publisher=self._script(), row=self._script(
                    _no_text(d, "patch.diff"), waits=True))
                self._killed("gates", "7")
                self.assertEqual(self._reads(), state.HELD)
                self._record().unlink()
                got = self._pdca("flow", *ids)
                self.assertNotIn("Traceback", got.stderr)
                self.assertEqual((got.returncode, self._reads(), self._reads("8")),
                                 (1, state.COMPLETE, state.PLANNED), got.stderr)
                self.assertRegex(got.stderr, "issue_8 (held|skipped) — prerequisite.*; not built on "
                                             "a base missing them")

    def test_one_that_is_held_as_the_run_ends_is_named_with_its_record_and_the_way_out(
            self) -> None:
        """Its last wave is over by then, so no other line says why the run fails."""
        for at, args in (("flow._sweep_quietly", ()), ("flow._maybe_run_act", ()),
                         ("flow._warn_stranded_split_children", ()),
                         ("flow._maybe_run_act", ("--no-publish",))):
            with self.subTest(at=at, args=args):
                self._afresh()
                d = self._accepted(TEXTS)
                self._configure(row=self._script(waits=True, after=_plants(
                    d, {"patch.diff": FORGED_PATCH})), publisher=self._script())
                self._host()
                got = self._pdca("flow", "7", *args, code=_killed_meanwhile(at))
                self.assertEqual((got.returncode, got.stdout.splitlines()[-1]),
                                 (1, f"{state.HELD}\t{d}"), got.stderr)
                lines = [ln for ln in got.stderr.splitlines() if RECORDS in ln]
                self.assertEqual(len(lines), 1, got.stderr)
                self.assertNotIn("on no PR", got.stderr)
                self.assertIn("flow: issue_7 reads HELD at the end of this run (held by the "
                              "record ", lines[0])
                self._names_it(lines[0], "patch.diff")
                self.assertRegex(lines[0], r"Release issue_7 \(.*\): first make sure that the row "
                                           r".* has ended.*; then put each entry named here right "
                                           r"by hand .*, or delete .*, then re-run\.$")
                self.assertEqual((d / "publish.json").exists(), not args)
                _write(d, {"patch.diff": PATCH})         # as that line says
                got = self._pdca("flow", "7", *args)
                self.assertEqual((got.returncode, self._reads()), (0, state.COMPLETE), got.stderr)
                self.assertNotIn(RECORDS, got.stderr)

    def test_one_that_was_released_by_then_does_not_fail_it(self) -> None:
        """Its operator put it right while the Act step ran, so no line would say why."""
        d = self._accepted(TEXTS)
        self._configure(row=self._script(waits=True, after=_plants(
            d, {"patch.diff": FORGED_PATCH})), publisher=self._script())
        self._host()
        got = self._pdca("flow", "7", code=_killed_meanwhile(
            "flow._sweep_quietly", then=f"""flow._maybe_run_act = lambda *_, **kw: (
        print("Act:", kw), Path({str(d / "patch.diff")!r}).write_text({PATCH!r}))"""))
        self.assertIn("Act: {'any_complete': False}", got.stdout)     # it read HELD until then
        self.assertEqual((got.returncode, got.stdout.splitlines()[-1]),
                         (0, f"{state.COMPLETE}\t{d}"), got.stderr)
        self.assertNotIn(RECORDS, got.stderr)

    def test_so_is_one_whose_children_nobody_drove(self) -> None:
        """What it says of them is no evidence: neither its marker nor the ids are read."""
        d = self._accepted(TEXTS)
        self._bundle("9")
        self._configure(row=self._script(waits=True, after=_plants(d, {
            "close-disposition": "split\n",
            "split-lineage.json": json.dumps({"version": 1, "children": ["9"]})})))
        got = self._pdca("flow", "7", "--no-publish",
                         code=_killed_meanwhile("flow._maybe_run_act"))
        self.assertEqual((got.returncode, self._reads()), (1, state.HELD), got.stderr)
        self.assertIn("issue_7 reads HELD at the end of this run", got.stderr)
        self.assertNotIn("pdca flow 9", got.stderr)

    def test_a_pr_that_is_merged_stops_no_wave_and_what_depends_on_it_waits(self) -> None:
        d = self._accepted(TEXTS)
        self._bundle("8", brief="- **Depends on:** 7\n")
        self._configure(row=self._script(waits=True), publisher=self._script(), driver=MERGES)
        self._host(at={"pr merge": f"{_plants(d, {'patch.diff': FORGED_PATCH})}exit 0"})
        got = self._pdca("flow", "7", "8", code=_killed_meanwhile("flow.merge.merge_wave"))
        self.assertEqual((got.returncode, self._reads(), self._reads("8")),
                         (1, state.HELD, state.PLANNED), got.stderr)
        self.assertIn("pr merge", self._on_host())
        self.assertIn("merge: issue_7 — the merge is done. But the bundle is held by now",
                      got.stderr)
        self.assertNotIn("did not merge", got.stderr)
        line = next((ln for ln in got.stderr.splitlines() if "issue_8 skipped" in ln), "")
        self.assertIn("prerequisite(s) not ready (7 (held by the record", line, got.stderr)
        self._names_it(line)

    def test_nor_does_a_record_fail_a_run_whose_publish_did_not_stop_at_it(self) -> None:
        """Here there was nothing to publish, so nobody had to take that record away."""
        d = self._reach(state.AWAITING_SIGNOFF, target="")
        _write(d, {"signoff-decision": "accept\n"})
        _tick(d)
        self._configure(row=self._script(waits=True), publisher=self._script())
        got = self._pdca("flow", "7", code=_killed_meanwhile(
            "publish.publish", then="lock.unlink(); lock.mkdir()"))
        self.assertEqual((got.returncode, self._reads(), len(self._records())),
                         (0, state.COMPLETE, 1), got.stderr)

    def test_a_run_whose_bundle_is_held_meanwhile_says_how_to_go_on(self) -> None:
        d = self._bundle(built=True)
        self._configure(row=self._script(waits=True, after=_plants(d, FORGED)))
        got = self._pdca("flow", "7", "--no-publish", code=_killed_meanwhile("flow._build_all"))
        self.assertEqual((got.returncode, self._reads()), (1, state.HELD), got.stderr)
        self.assertIn("issue_7 [HELD]", got.stderr)
        line = next(ln for ln in got.stderr.splitlines() if "issue_7 [HELD]" in ln)
        self.assertIn(json.dumps(str(self._record())), line)
        self.assertIn("release it, then resume with `pdca flow 7`", line)

    def test_no_other_caller_of_publish_says_that_nothing_was_published(self) -> None:
        """The library's flow, and a sign-off on its own: publish's own line says what to do."""
        library = ("from pdca_harness import flow\nfrom pdca_harness.config import Config\n"
                   "flow.flow(Config.load(), '7')")
        planted = {"patch.diff": FORGED_PATCH}
        for how, at_push in (("planted", _plants), ("no record of it", lambda d, _: (
                f"mkdir {shlex.quote(str(d / 'publish.json'))}"))):
            for by in ("the library", "a sign-off"):
                with self.subTest(how=how, by=by):
                    self._afresh()
                    if by == "the library":
                        d, args = self._clean_leftover(state.COMPLETE, TEXTS), ()
                    else:
                        d, args = self._reach(state.AWAITING_SIGNOFF), ("signoff", "7", "--accept")
                        _write(d, TEXTS)
                        _tick(d)
                    self._configure(row=self._script(waits=True), publisher=self._script())
                    self._host()
                    self._git_at("push", at_push(d, planted))
                    got = self._pdca(*args, code=_killed_meanwhile("publish.publish") if args
                                     else library)
                    self.assertIn("the push is done", got.stderr)
                    self.assertNotIn("NOT published", got.stderr)
                    self.assertEqual(got.returncode, int(bool(args)), got.stderr)


class ScansAndGuards(_Commands):
    """(d): whoever reads the bundles under the root without a command that names one."""

    def _ways(self, asks):
        """What ``asks`` answers outside a run, and in one."""
        cfg, inside = Config.load(self.root), []
        yield "outside a run", asks(cfg)
        hold.scoped(lambda cfg: inside.append(asks(cfg)) or {})(cfg)
        yield "in a run", inside[0]

    def test_a_scan_over_the_root_leaves_it_out(self) -> None:
        d = self._held_bundle()
        other = self._bundle("8", built=True)
        _write(other, FORGED)

        def asks(cfg: Config) -> dict:
            row = cleanup._plan_bundle(cfg, d, issue_side=True, repo="org/repo", by="",
                                       today="2026-01-01")
            return {"unheld": [p.name for p in hold.unheld([d, other])],
                    "Act": [p.name for p in act.frozen_bundles(cfg)],
                    "records": [p.name for p in recording.select(cfg)],
                    "Plan": sorted(Path(p).name for p in leaves._brief_snapshot(cfg)),
                    "targets": [(d / "brief.md") in leaves._known_targets(cfg)],
                    "cleanup": (row.local, row.apply)}

        for where, got in self._ways(asks):
            with self.subTest(where=where):
                self.assertEqual(got.pop("targets"), [False])
                plan = got.pop("Plan")
                self.assertEqual(got, {"unheld": ["issue_8"], "Act": ["issue_8"],
                                       "records": ["issue_8"], "cleanup": (state.HELD, [])})
                self.assertNotIn("issue_7", plan)
                self.assertIn("issue_8", plan)

    def test_nor_is_what_depends_on_it_built_on_what_its_files_say(self) -> None:
        """A run plans the base of each bundle of a wave by the briefs and the patches of those it
        follows, which were built in that run or finished in an earlier one."""
        was = (self._bundle() / "brief.md").read_text(encoding="utf-8")
        line = "issue_8 depends on issue_7, finished in an earlier run"
        for planted, built, finished in (
                ({"brief.md": was + "- **Stacks on:** 9\n"}, "issue_7 declares `Stacks on`", line),
                ({"brief.md": was.replace("@ main", "@ elsewhere")}, [], line),
                ({"patch.diff": ""}, [], [])):
            with self.subTest(planted=planted):
                self._afresh()
                d = self._bundle(built=True)
                other = self._bundle("8", brief="- **Depends on:** 7\n")
                cfg = Config.load(self.root)

                def plan() -> list:
                    """What 8 is built on where 7 was built in this run, and in an earlier one."""
                    return [flow._base_plans(cfg, [other], built=here, finished=before,
                                             bundles=[d, other], seams=())[other.name][1]
                            for here, before in (({d.name: (d, 0)}, []), ({}, [d]))]

                self.assertEqual(plan(), [[d], line])
                kept = {name: (d / name).read_text(encoding="utf-8") for name in planted}
                _write(d, planted)
                self.assertEqual(plan(), [built, finished])
                _write(d, kept)
                self._configure(row=self._script(_plants(d, planted), waits=True))
                self._killed("gates", "7")
                self.assertEqual((self._reads(), plan()), (state.HELD, [[d], line]))

    def test_nor_is_a_file_of_it_read_for_the_base_of_another(self) -> None:
        """Where the run took it for one that is done: this asks before it reads."""
        d = self._held_bundle()
        other = self._bundle("8", brief="- **Depends on:** 7\n")

        def asks(cfg: Config) -> str:
            with (mock.patch.object(integrate, "_fold_candidates") as reads,
                  self.assertRaises(integrate.IntegrationError) as refused):
                integrate.build_bundle_base(cfg, other, [d], batch=["7", "8"], carried={},
                                            excluded={})
            reads.assert_not_called()
            return str(refused.exception)

        for where, line in self._ways(asks):
            self.assertIn("issue_7 is held by now (held by the record ", line, where)
            self._names_it(line, *FORGED)

    def test_the_schedule_of_a_run_is_the_run_s_own(self) -> None:
        both, said = [self._held_bundle(), self._bundle("8", built=True)], []

        def asks(cfg: Config) -> dict:
            hold.schedule(drive=both, waves=[both])
            said.append([p.name for p in hold.scheduled()])
            return {}

        hold.scoped(asks)(Config.load(self.root))
        self.assertEqual(said, [["issue_7", "issue_8"]])

    def test_no_brief_that_went_or_changed_takes_a_scheduled_conflict_away(self) -> None:
        """Only 7 says that it conflicts with 8, which would be built without its work."""
        for now in (None, "# another brief\n"):
            with self.subTest(brief=now):
                self._afresh()
                both = [self._bundle(built=True, brief="- **Conflicts with:** 8\n"),
                        self._bundle("8", built=True)]
                self._configure(row=self._script(waits=True))
                self._killed("gates", "7")
                said = []

                def asks(cfg: Config) -> dict:
                    hold.schedule(drive=both, waves=[both])
                    hold.capture(both)
                    (both[0] / "brief.md").unlink()
                    if now is not None:
                        _write(both[0], {"brief.md": now})
                    said.append(waves.conflict_map(cfg, both))
                    return {}

                hold.scoped(asks)(Config.load(self.root))
                self.assertEqual(self._reads(), state.HELD)
                self.assertEqual(said, [{"issue_7": {"issue_8"}, "issue_8": {"issue_7"}}])

    def test_the_base_guards_refuse_while_there_is_one(self) -> None:
        """Its record can say that it produced the branch, and is no evidence. An archived bundle
        counts, also under a root that has the archive's name itself."""
        for root, archived in (("results", False), ("results", True), ("completed", False),
                               ("completed", True)):
            at = f'[paths]\nbundle_root = "{root}"'
            for mode, guard in (("merge", publish.merge_base_refusal),
                                ("none", publish.none_base_refusal)):
                with self.subTest(root=root, archived=archived, mode=mode):
                    self._afresh()
                    self.results = self.root / root
                    self.results.mkdir(exist_ok=True)
                    d = self._bundle(built=True)
                    if archived:
                        (self.results / "completed").mkdir()
                        d = d.rename(self.results / "completed" / "issue_7")
                    self._configure(row=self._script(_plants(d, FORGED), waits=True), extra=at)
                    self._killed(str(d), code=GATES)
                    other = self._bundle("8", built=True, target="org/repo @ feature")
                    _write(other, FORGED)
                    self._configure(driver=f'wave_mode = "{mode}"\n', extra=at)
                    record = next(self.root.rglob(f"{RECORDS}/*.json"))
                    for where, refusal in self._ways(lambda cfg: guard(cfg, other)):
                        self.assertIn("issue_7", refusal, where)
                        self.assertIn(json.dumps(str(record)), refusal, where)
                        self.assertNotIn("this run holds", refusal.lower(), where)
                    if archived and not _ROOT:           # nor is one hidden by a shut archive
                        d.parent.chmod(0)
                        refusal = guard(Config.load(self.root), other)
                        d.parent.chmod(0o755)
                        self.assertIn("issue_7 (held by what is recorded in "
                                      f"{json.dumps(str(record.parent))}: ", refusal)
                    record.unlink()
                    for where, refusal in self._ways(lambda cfg: guard(cfg, other)):
                        self.assertEqual(refusal, "", where)

    def test_one_that_the_run_holds_too_is_named_once_for_the_run_s_own_cause(self) -> None:
        d = self._held_bundle()
        other = self._bundle("8", built=True, target="org/repo @ feature")
        self._configure(driver='wave_mode = "merge"\n')
        said = []

        def asks(cfg: Config) -> dict:
            hold.named(other, [d / "brief.md"])          # as a Do does that finds it changed
            said.append(publish.merge_base_refusal(cfg, other))
            return {}

        with contextlib.redirect_stderr(io.StringIO()):
            hold.scoped(asks)(Config.load(self.root))
        self.assertIn("this run holds", said[0])
        self.assertEqual((said[0].count("issue_7"), said[0].count(RECORDS)), (1, 0), said[0])


class ToldOfAnother(_Commands):
    """(c), (d): a line that stops at one bundle for another that is held says how that one is
    released, and it works. So it does for an archived one, which `pdca run` and `pdca publish`
    do not find by its id."""

    #: What the row leaves in that other one: a file that was not there, and one it wrote over.
    LEFT = {"tracker-comment.md": "planted\n", "build-notes.md": "planted\n"}

    def _another_is_held(self, *, archived: bool, files: dict[str, str] | None = None) -> None:
        d = self._reach(state.COMPLETE)
        _write(d, {"patch.diff": "", **(files or {})})   # its dependents wait for no PR of it
        if archived:
            (self.results / "completed").mkdir()
            d = d.rename(self.results / "completed" / "issue_7")
        self._configure(row=self._script(_plants(d, self.LEFT), waits=True))
        self._killed(str(d), code=GATES)

    def _do_as_told(self, said: str, *, accept: bool) -> None:
        """Release the bundle that ``said`` is of, by what it says alone: put right what it names,
        or ``accept`` it."""
        told = re.findall(r"Release (\S+) \((.*?)\): first make sure that the row the driver had "
                          r"started has ended.*?; then put each entry named here right by hand "
                          r'\(take out what appeared, restore what changed or went\), or delete '
                          r'("[^"]*") to accept the bundle', said)
        self.assertEqual(len(told), 1, said)
        name, left, record = told[0]
        named = {how: json.loads(names) for names, how in re.findall(r"(\[.*?\]) (\w+)", left)}
        self.assertEqual({n for names in named.values() for n in names}, {*self.LEFT}, said)
        if accept:
            Path(json.loads(record)).unlink()
            return
        for n in named["appeared"]:
            (self.results / name / n).unlink()
        _write(self.results / name, dict.fromkeys(named["changed"], "why\n"))    # as built

    def test_what_it_says_releases_that_one(self) -> None:
        dependent = "- **Depends on:** 7\n"
        commands = (("merge", ("publish", "8"), 1), ("none", ("publish", "8"), 1),
                    ("stack", ("flow", "8", "--no-publish"), 2),
                    ("none", ("flow", "8", "--no-publish"), 1),
                    ("stack", ("flow", "--from-csv", "none.csv", "--no-publish"), 0))
        for n, (mode, args, rc) in enumerate(commands):
            for archived in (True, False):
                accept = bool(n % 2) is archived         # each way for each of them, in turn
                with self.subTest(mode=mode, command=args, archived=archived, accept=accept):
                    self._afresh()
                    self._another_is_held(archived=archived)
                    publishes = args[0] == "publish"
                    d = self._bundle("8", built=publishes, **(
                        {} if publishes else {"target": "", "brief": dependent}))
                    _write(d, {**FORGED, **TEXTS} if publishes else {})
                    self._configure(driver=f'wave_mode = "{mode}"\n')
                    self._host()
                    before, got = _tree(d), self._pdca(*args)
                    self.assertEqual((got.returncode, self._on_host(), _tree(d)),
                                     (rc, [], before), got.stderr)
                    self._do_as_told(got.stderr, accept=accept)
                    got = self._pdca(*args)
                    self.assertEqual((got.returncode, self._reads("8")), (0, state.COMPLETE),
                                     got.stderr)
                    self.assertEqual(self._on_host(),
                                     ["pr create", "fix/8-hold"] if publishes else [])

    def _finished(self, edge: str) -> Path:
        """Bundle 8, accepted, whose brief has ``edge`` too."""
        d = self._reach(state.COMPLETE, "8")
        was = (d / "brief.md").read_text(encoding="utf-8")
        _write(d, {"brief.md": f"{was}- **{edge}:** 7\n",
                   **{n: text.replace("#7", "#8") for n, text in TEXTS.items()}})
        return d

    def test_so_does_what_it_says_of_one_that_stacks_on_it(self) -> None:
        """The PR of that one belongs on the branch that the held one published."""
        for args, rc in ((("publish", "8"), 1), (("flow", "8"), 3)):
            with self.subTest(command=args):
                self._afresh()
                d = self._finished("Stacks on")
                self._another_is_held(archived=False, files=_published())
                self._target("push", "-q", "origin", "main:fix/7-hold")
                self._configure(publisher=self._script())
                self._host()
                before, got = _tree(d), self._pdca(*args)
                self.assertEqual((got.returncode, self._on_host(), _tree(d)),
                                 (rc, ["fix/7-hold"], before), got.stderr)
                self._do_as_told(got.stderr, accept=args[0] == "flow")
                got = self._pdca("publish", "8")
                self.assertEqual((got.returncode, self._on_host()),
                                 (0, ["pr create", "fix/7-hold", "fix/8-hold"]), got.stderr)
                self.assertTrue([ln for ln in self._asked() if ln.startswith("pr create ")
                                 and " --base fix/7-hold " in ln], self._asked())

    def test_so_does_what_it_says_of_one_that_needs_it_through_another_one(self) -> None:
        """In merge mode 9 waits until the PR of 8 is merged, which waits for 7."""
        for archived in (True, False):
            with self.subTest(archived=archived):
                self._afresh()
                d = self._finished("Depends on")
                _write(d, {"publish.json": json.dumps({
                    **MARKED, "branch": "fix/8-hold", merged.MARKED_PATCH: merged.patch_hash(d)})})
                self._bundle("9", brief="- **Depends on:** 8\n")
                self._another_is_held(archived=archived)
                self._configure(driver=MERGES, publisher=self._script())
                self._host()
                got = self._pdca("flow", "9")
                self.assertEqual((got.returncode, self._on_host(), self._reads("9")),
                                 (1, [], state.PLANNED), got.stderr)
                self._do_as_told(got.stderr, accept=archived)
                got = self._pdca("flow", "9")
                self.assertIn("pr merge", self._on_host(), got.stderr)      # that of 8, by now

    @unittest.skipIf(_ROOT, "root reads what nobody may")
    def test_it_says_what_to_do_about_a_shut_archive_too(self) -> None:
        self._another_is_held(archived=True)
        d = self._bundle("8", built=True)
        _write(d, {**FORGED, **TEXTS})
        self._configure(driver=MERGES)
        self._host()
        archive = self.results / "completed"
        self.addCleanup(archive.chmod, 0o755)
        archive.chmod(0)
        said = self._pdca("publish", "8").stderr
        there = re.search(r"Release completed/issue_7 \(.*Permission denied: '([^']*)'.*"
                          "then make what this error names readable to the driver again", said)
        self.assertEqual(there and Path(there[1]).parent, archive, said)
        archive.chmod(0o755)
        self._do_as_told(self._pdca("publish", "8").stderr, accept=False)
        got = self._pdca("publish", "8")
        self.assertEqual((got.returncode, self._on_host()), (0, ["pr create", "fix/8-hold"]),
                         got.stderr)

    @unittest.skipIf(_ROOT, "root reads what nobody may")
    def test_where_no_record_can_be_read_it_says_so_once_for_all(self) -> None:
        self._another_is_held(archived=True)
        d = self._bundle("8", built=True)
        self._configure(driver=MERGES)
        records = self.results / RECORDS
        self.addCleanup(records.chmod, 0o755)
        records.chmod(0)
        said = publish.merge_base_refusal(Config.load(self.root), d)
        self.assertIn("Release completed/issue_7, issue_8 (", said)
        self.assertEqual((said.count("Release "), said.count("held by ")), (1, 1), said)
        self.assertIn(f"then make {json.dumps(str(records))} a directory the driver can read",
                      said)

    def test_an_active_one_of_its_name_that_the_run_holds_is_not_taken_for_it(self) -> None:
        self._another_is_held(archived=True)
        active, other = self._bundle(built=True), self._bundle("8", built=True)
        self._configure(driver=MERGES)
        said = []

        def asks(cfg: Config) -> dict:
            hold.named(other, [active / "brief.md"])     # as a Do does that finds it changed
            said.append(publish.merge_base_refusal(cfg, other))
            return {}

        with contextlib.redirect_stderr(io.StringIO()):
            hold.scoped(asks)(Config.load(self.root))
        self.assertIn("This run holds issue_7 too", said[0])
        self._do_as_told(said[0], accept=True)
        self.assertEqual(publish.merge_base_refusal(Config.load(self.root), other), "")


class RefusingDoesNotRelease(_Commands):
    """(e): the row outlives the driver, and only the record shows what it writes later."""

    def _leave_the_record(self, d: Path, *commands: tuple[str, ...]) -> None:
        """None of ``commands`` takes ``d`` for held, changes it, or takes its record away or
        writes it again."""
        record = self._record()
        before, kept = _tree(d), (record.read_bytes(), record.stat().st_mtime_ns)
        for args in commands:
            with self.subTest(command=" ".join(args)):
                got = self._run(*args)
                self.assertNotIn("Traceback", got.stderr)
                self.assertEqual(self._said(got, d), [])
                self.assertEqual(_tree(d), before, got.stderr)
                self.assertEqual([record], self._records(), got.stderr)
                self.assertEqual(record.read_bytes(), kept[0], got.stderr)

    def test_a_command_that_refuses_an_unfinished_bundle_leaves_it(self) -> None:
        d = self._bundle(built=True)
        self._host(issue="CLOSED")
        with self._outlived(d, FORGED, extra=TRACKER):
            self._leave_the_record(
                d, ("publish", "7"), ("publish", "7", "--dry-run"), ("revert", "7"),
                ("revalidate", "7"), ("split", "7", "--accept"),
                ("split", "7", "--accept", "--ids", "71,72"), ("try", "7"), ("cleanup", "7"),
                ("cleanup", "7", "--apply"), ("record", "7"), ("merge", "7"), ("waves", "7"),
                ("init-issue", "7", "--from-brief", str(d / "brief.md")))
        self._assert_held(d, *FORGED, by=("publish",))

    def test_so_does_one_that_the_host_refuses(self) -> None:
        for pr, commands, tried in (
                ("OPEN", (("publish", "7"), ("revert", "7"), ("split", "7", "--accept"),
                          ("cleanup", "7", "--apply"), ("merge", "7")),
                 ["pr close", "issue create", "pr ready"]),
                ("MERGED", (("revert", "7"), ("cleanup", "7", "--apply")), ["issue close"])):
            with self.subTest(the_pr_is=pr):
                self._afresh()
                d = self._reach(state.COMPLETE)
                _write(d, {**TEXTS, "publish.json": json.dumps(MARKED),
                           "split-proposal.md": _proposal()})
                self._host(pr=pr, at=dict.fromkeys(CHANGES, "exit 1"))
                with self._outlived(d, {"patch.diff": FORGED_PATCH}, driver=MERGES,
                                    extra=TRACKER):
                    if pr == "MERGED":
                        self._merged()
                    self._git_at("push", f": > {shlex.quote(str(self.out))}/pushes; exit 1")
                    self._leave_the_record(d, *commands)
                    self.assertEqual(self._on_host(), tried)
                    self.assertTrue((self.out / "pushes").exists(), "no push was tried")
                    (self.out / "pushes").unlink()
                self._assert_held(d, "patch.diff", by=("publish",))

    def test_so_does_one_that_finds_nothing_to_do(self) -> None:
        d = self._reach(state.COMPLETE)
        _write(d, {**TEXTS, **_published()})
        self._host(pr="MERGED", issue="CLOSED")
        with self._outlived(d, {"patch.diff": FORGED_PATCH}, driver=MERGES,
                            extra=f'{TRACKER}\n\n{TRY}\n\n[records]\nmode = "commit"'):
            self._leave_the_record(
                d, ("merge", "7"), ("cleanup", "7", "--apply"), ("cleanup",), ("try", "7"),
                ("publish", "7", "--dry-run"), ("revert", "7", "--dry-run"),
                ("record", "7", "--dry-run"))
            self.assertTrue((self.out / "tried").exists())
            for pr, args in (("CLOSED", ("revert", "7")), ("OPEN", ("merge", "7", "--dry-run"))):
                self._host(pr=pr)
                self._leave_the_record(d, args)
            self.assertEqual(self._on_host(), [])
        self._assert_held(d, "patch.diff", by=("publish",))

    def test_an_attempt_to_merge_leaves_it_until_the_merge_has_worked(self) -> None:
        """Whatever that wrote on its way: only this is left out of the record. The row is at work
        until the end, or writes as the PR is made ready."""
        q = shlex.quote(str(self.out))
        lets_go = f": > {q}/go\nwhile [ ! -e {q}/done ]; do sleep 0.02; done\n"
        for writes, files, base in (
                ("no remarks any more", {"publish.json": json.dumps(MARKED),
                                         "merge-remarks.json": "{}\n"}, "main"),
                ("its mark", _published(), "main"),
                ("the PR's base", {"publish.json": json.dumps({**MARKED, "base": "line"})},
                 "line")):
            for ends, says, tried in (
                    ("there is nothing to do", {"pr": "MERGED"}, None),
                    ("the host makes it not ready", {"at": {"pr ready": "exit 1"}}, ["pr ready"]),
                    ("the host does not merge it", {}, ["pr ready", "pr merge", "pr ready"]),
                    ("the row writes", {"at": {"pr ready": lets_go}}, ["pr ready", "pr ready"])):
                with self.subTest(writes=writes, ends=ends):
                    self._afresh()
                    d = self._reach(state.COMPLETE)
                    _write(d, {**TEXTS, **files})
                    self._host(base=base, **says)
                    before = _tree(d)
                    with self._outlived(d, {"patch.diff": FORGED_PATCH}, driver=MERGES):
                        record = self._record()
                        got = self._run("merge", "7")
                        self.assertEqual(got.returncode, int(tried is not None), got.stderr)
                        self.assertNotIn("Traceback", got.stderr)
                        self.assertEqual(self._on_host(), [] if tried is None else
                                         ["pr edit"] * (base == "line") + tried, got.stderr)
                        self.assertEqual(self._records(), [record], got.stderr)
                        self.assertEqual(self._reads(), state.HELD if ends == "the row writes"
                                         else state.COMPLETE, got.stderr)
                        wrote = {n for n, was in _tree(d).items() if was != before.get(n)}
                        self.assertEqual("publish.json" in wrote,
                                         tried is not None and "remarks" not in writes)
                        self.assertEqual((d / "merge-remarks.json").exists(),
                                         "pr merge" in (tried or []), got.stderr)
                    line = self._assert_held(d, "patch.diff", by=("publish",))
                    for name in ("publish.json", "merge-remarks.json"):
                        self.assertNotIn(name, line)

    def test_nor_does_it_go_by_what_a_row_writes_over_its_mark(self) -> None:
        """No record tells of that: the driver's own mark is left out of it. So where the PR's
        branch is was read before."""
        d = self._clean_leftover(state.COMPLETE, _published())
        self._configure(driver='wave_mode = "merge"\n')
        self._host(at={"pr ready": _plants(d, _published(branch="planted"))})
        got = self._run("merge", "7")
        self.assertEqual((got.returncode, self._on_host()), (1, ["pr ready"] * 2), got.stderr)
        self.assertIn("puts its branch at origin/fix/7-hold", got.stderr)
        self.assertNotIn("planted", got.stderr)

    def test_what_is_planted_meanwhile_is_seen_before_the_host_is_touched(self) -> None:
        """Each asked before it had begun; the row writes while it is at work."""
        late = {"tracker-comment.md": "planted\n"}
        for args, at, tried in (
                (("publish", "7"), "git commit", []), (("revert", "7"), "pr view", []),
                (("split", "7", "--accept"), "issue view", []),
                (("cleanup", "7", "--apply"), "issue view", []), (("merge", "7"), "pr view", []),
                (("merge", "7"), "pr edit", ["pr edit"]),
                (("merge", "7"), "pr ready", ["pr ready", "pr ready"])):
            with self.subTest(command=" ".join(args), at=at):
                self._afresh()
                base = "line" if at == "pr edit" else "main"
                d = self._clean_leftover(state.COMPLETE, {
                    **TEXTS, "publish.json": json.dumps({**MARKED, "base": base}),
                    "split-proposal.md": _proposal()})
                self._configure(driver=MERGES, extra=TRACKER)
                plants = _plants(d, late)
                self._host(pr="MERGED" if args[0] == "cleanup" else "OPEN", base=base,
                           at={at: plants})
                if at == "git commit":
                    self._git_at("commit", plants)
                got = self._run(*args)
                self.assertEqual((got.returncode, self._on_host()), (1, tried), got.stderr)
                self.assertTrue(self._said(got, d), got.stderr)
                self.assertEqual((self._reads(), len(self._records())), (state.HELD, 1))
                self.assertEqual(any("--undo" in a for a in self._asked()),
                                 at == "pr ready")       # which goes back to a draft
                if at == "pr edit":                      # and the next attempt records that base
                    (d / "tracker-comment.md").unlink()
                    self._host()
                    self._run(*args)
                    self.assertEqual(json.loads((d / "publish.json").read_bytes())["base"], "main")

    def test_so_is_what_is_planted_in_another_bundle_before_a_merge(self) -> None:
        """The base was found to be no bundle's branch before the PR was made ready."""
        other = self._clean_leftover(state.COMPLETE, _published(branch="other"))
        d = self._reach(state.COMPLETE, "8")
        _write(d, {**TEXTS, "publish.json": json.dumps(MARKED)})
        self._configure(driver=MERGES)
        self._host(at={"pr ready": _plants(other, {"tracker-comment.md": "planted\n"})})
        got = self._run("merge", "8")
        self.assertEqual((got.returncode, self._on_host()), (1, ["pr ready", "pr ready"]),
                         got.stderr)
        self.assertIn("--undo", self._asked()[-1])
        said, = (ln for ln in got.stderr.splitlines() if "was NOT merged" in ln)
        self.assertIn("issue_7", said)

    def test_and_before_a_push(self) -> None:
        """That is on a base which has to be shared, where nothing goes onto a bundle's branch."""
        for mode in ("merge", "none"):
            with self.subTest(mode=mode):
                self._afresh()
                other = self._clean_leftover(state.COMPLETE, _published(branch="other"))
                _write(self._reach(state.COMPLETE, "8"), TEXTS)
                self._configure(driver=f'wave_mode = "{mode}"\n')
                self._host()
                self._git_at("commit", _plants(other, {"tracker-comment.md": "planted\n"}))
                got = self._run("publish", "8")
                self.assertTrue((other / "tracker-comment.md").exists(), got.stderr)
                self.assertEqual((got.returncode, self._on_host()), (1, []), got.stderr)
                self.assertIn("may be a branch that a held bundle produced: issue_7", got.stderr)

    def test_so_is_what_is_planted_before_a_push_onto_the_branch_of_a_pr(self) -> None:
        theirs = self._their_pr()
        d = self._clean_leftover(state.COMPLETE, TEXTS, brief=ONTO)
        self._host(at={"pr list": theirs})
        there = self._target("ls-remote", "origin")
        self._git_at("commit", _plants(d, {"tracker-comment.md": "planted\n"}))
        got = self._pdca("publish", "7")
        self.assertEqual((got.returncode, len(self._said(got, d))), (1, 1), got.stderr)
        self.assertEqual(self._target("ls-remote", "origin"), there, got.stderr)
        self.assertEqual((self._reads(), (d / "publish.json").exists()), (state.HELD, False))
        (d / "tracker-comment.md").unlink()              # released, it is pushed there
        (self.bin / "git").unlink()
        got = self._pdca("publish", "7")
        self.assertEqual((got.returncode, self._records()), (0, []), got.stderr)
        self.assertNotEqual(self._target("ls-remote", "origin"), there)

    def test_the_gate_runs_of_the_host_leave_it_too(self) -> None:
        """What the checks of the host say is no evidence, so it is written beside the record."""
        d = self._reach(state.COMPLETE)
        _write(d, TEXTS)
        with self._outlived(d, {"patch.diff": FORGED_PATCH},
                            extra='[[gates.host_ci]]\ncmd = "exit 1"'):
            record = self._record()
            kept = record.read_bytes()
            got = self._pdca("publish", "7")
            self.assertEqual((got.returncode, self._pushed()), (1, ["main"]), got.stderr)
            self.assertTrue((d / "host-ci.json").exists(), got.stderr)
            self.assertEqual(record.read_bytes(), kept)
            self.assertEqual(self._reads(), state.COMPLETE)
        self._assert_held(d, "patch.diff", by=("publish",))

    def test_so_does_a_publish_that_first_had_to_write_its_texts(self) -> None:
        """Drafted, or the body corrected. What can fail comes after that, and what it wrote is
        not taken for the row's."""
        for texts in ({}, LINKED):
            for stops, args, extra in (("the push", (), ""), ("a check of the host", (), HOST_CI),
                                       ("a dry run", ("--dry-run",), "")):
                with self.subTest(texts=[*texts], stops=stops):
                    self._afresh()
                    d = self._reach(state.COMPLETE)
                    _write(d, texts)
                    with self._outlived(d, {"patch.diff": FORGED_PATCH}, extra=extra):
                        self._host()
                        self._git_at("push", "exit 1")
                        got = self._pdca("publish", "7", *args)
                        self.assertEqual((got.returncode, self._on_host()), (int(not args), []),
                                         got.stderr)
                        self.assertNotEqual({n: (d / n).read_text(encoding="utf-8")
                                             for n in TEXTS}, texts, "it wrote none")
                        self.assertEqual((self._reads(), len(self._records())),
                                         (state.COMPLETE, 1), got.stderr)
                    line = self._assert_held(d, "patch.diff", by=("publish",))
                    for name in TEXTS:
                        self.assertNotIn(name, line)

    def test_so_does_one_that_opens_no_pr_once_its_push_is_done(self) -> None:
        """It is to be run again, and pushes again then, whatever `patch.diff` is by then. So only
        what it wrote itself is left out of the record. Where nothing changed since, that next one
        opens the PR and takes the record away."""
        none, fails = 'wave_mode = "none"\n', {"pr create": "exit 1", "pr list": "exit 1"}
        for texts, wrote, driver in ((TEXTS, (), ""), (LINKED, ("pr-description.md",), ""),
                                     ({}, TEXTS, ""), (TEXTS, (), none)):
            for plants in ({"patch.diff": FORGED_PATCH}, {}):
                with self.subTest(texts=[*texts.values()], driver=driver, the_row_writes=[*plants]):
                    self._afresh()
                    d = self._reach(state.COMPLETE)
                    _write(d, texts)
                    self._host(at=fails)
                    with self._outlived(d, plants, driver=driver):
                        was = json.loads(self._record().read_bytes())
                        got = self._pdca("publish", "7")
                        self.assertEqual((got.returncode, self._on_host()),
                                         (1, ["pr create", "fix/7-hold"]), got.stderr)
                        rec = json.loads((d / "publish.json").read_bytes())
                        self.assertEqual((rec["branch"], rec["pr_url"]), ("fix/7-hold", ""))
                        self.assertEqual((self._reads(), len(self._records())),
                                         (state.COMPLETE, 1), got.stderr)
                        self.assertEqual(json.loads(self._record().read_bytes()), {
                            **was, "left_out": sorted({*was["left_out"], "publish.json", *wrote})})
                    self._host()
                    there = self._target("ls-remote", "origin")
                    if plants:
                        line = self._assert_held(d, *plants, by=("publish",))
                        for name in ("publish.json", *wrote):
                            self.assertNotIn(name, line)
                        self.assertEqual(self._target("ls-remote", "origin"), there)
                        self.assertEqual(self._on_host(), ["pr create", "fix/7-hold"])
                        continue
                    got = self._pdca("publish", "7")
                    self.assertEqual((got.returncode, self._reads(), self._records()),
                                     (0, state.COMPLETE, []), got.stderr)
                    self.assertEqual(json.loads((d / "publish.json").read_bytes())["pr_url"], PR)

    def test_nor_does_a_revert_whose_pr_is_not_opened_take_it_away(self) -> None:
        d = self._reach(state.COMPLETE)
        _write(d, {**TEXTS, **_published()})
        self._host(pr="MERGED", at={"pr create": "exit 1"})
        with self._outlived(d, {"patch.diff": FORGED_PATCH}):
            self._merged()
            self._leave_the_record(d, ("revert", "7"))
            self.assertEqual(self._on_host(), ["pr create", "revert/7"])
        self._assert_held(d, "patch.diff", by=("revert",))

    def test_one_that_finds_that_pr_open_is_done(self) -> None:
        """`publish` looks for it in none mode, and records it: nothing is to be run again."""
        d = self._clean_leftover(state.COMPLETE, TEXTS)
        self._configure(driver='wave_mode = "none"\n')
        pr = {"url": PR, "number": 1, "headRefName": "fix/7-hold", "baseRefName": "main",
              "headRepositoryOwner": {"login": self.origin.parent.name}}
        self._host(at={"pr create": "exit 1", "pr list": f"echo {shlex.quote(json.dumps([pr]))}"})
        got = self._pdca("publish", "7")
        self.assertEqual((got.returncode, self._records()), (0, []), got.stderr)
        self.assertEqual(json.loads((d / "publish.json").read_bytes())["pr_url"], PR)

    def test_nor_does_it_hold_one_whose_pr_the_operator_then_records(self) -> None:
        """As that line says to, where such a PR is open already: that file is the driver's own."""
        d = self._clean_leftover(state.COMPLETE, TEXTS)
        self._host(at={"pr create": "exit 1"})
        got = self._pdca("publish", "7")
        self.assertIn(f"put that PR's URL in {d / 'publish.json'}'s `pr_url`", got.stderr)
        rec = json.loads((d / "publish.json").read_bytes())
        _write(d, {"publish.json": json.dumps({**rec, "pr_url": PR})})
        got = self._pdca("flow", "7")
        self.assertEqual((got.returncode, self._reads(), len(self._records())),
                         (0, state.COMPLETE, 1), got.stderr)

    def test_what_is_planted_while_the_texts_are_drafted_is_not_pushed(self) -> None:
        d = self._reach(state.COMPLETE)
        self._host()
        q = shlex.quote(str(self.out))
        with self._outlived(d, {"patch.diff": FORGED_PATCH}):
            self._configure(publisher=self._script(      # which lets the row go on, and end
                f": > {q}/go\nwhile [ ! -e {q}/done ]; do sleep 0.02; done\n{_plants(d, TEXTS)}"))
            got = self._pdca("publish", "7")
            said = self._said(got, d)
            self.assertEqual((got.returncode, len(said), self._on_host()), (1, 1, []), got.stderr)
            self._names_it(said[0], "patch.diff")
            self.assertEqual([(d / n).read_text(encoding="utf-8") for n in TEXTS],
                             [*TEXTS.values()], got.stderr)
        self._assert_held(d, "patch.diff", by=("publish",))

    def test_nor_is_a_commit_message_that_is_planted_once_the_body_was_corrected(self) -> None:
        """The record leaves out what the driver wrote on the way, and nothing else."""
        d = self._clean_leftover(state.COMPLETE, LINKED)
        self._host()
        self._git_at("commit", _plants(d, {"commit-msg.txt": "planted\n"}))
        got = self._pdca("publish", "7")
        self.assertNotEqual((d / "pr-description.md").read_text(encoding="utf-8"),
                            LINKED["pr-description.md"])
        said = self._said(got, d)
        self.assertEqual((got.returncode, len(said), self._on_host()), (1, 1, []), got.stderr)
        self._names_it(said[0], "commit-msg.txt")


class GoingOnSettlesFirst(_Commands):
    """(f): one that writes takes a record that holds nothing away first, or it does not begin.
    An attempt to merge takes it away once the PR has merged, and until then leaves out of it what
    it writes itself."""

    def _each(self):
        """Each command that goes on to write, and what for: the state it starts from, files, what
        the host says, the state it leaves, and whether it touches the host."""
        notes = json.dumps({"title": "t"})
        resolved = json.dumps({"title": "t", "resolved": {"github_state": "CLOSED"}})
        done, base = state.COMPLETE, {**PUBLISHED, "merge_eligible": True, "base": "line"}
        return (
            ("a push", done, TEXTS, ("publish", "7"), {}, done, True),
            ("its texts first", done, {}, ("publish", "7"), {}, done, True),
            ("a corrected text first", done, LINKED, ("publish", "7"), {}, done, True),
            ("a PR withdrawn", done, _published(), ("revert", "7"), {}, done, True),
            ("a stamp", done, {}, ("revalidate", "7"), {}, done, False),
            ("a proposal", state.AWAITING_SIGNOFF, {}, ("split", "7"), {},
             state.AWAITING_SIGNOFF, False),
            ("issues and children", state.PLANNED, {"split-proposal.md": _proposal()},
             ("split", "7", "--accept"), {}, state.BUILT, True),
            ("a discontinue", state.AWAITING_SIGNOFF, {}, ("cleanup", "7", "--apply"),
             {"issue": "CLOSED"}, state.DISCONTINUED, False),
            ("a tracker's word", state.UNPLANNED, {"notes.json": notes},
             ("cleanup", "7", "--apply"), {"issue": "CLOSED"}, state.RESOLVED, False),
            ("that word taken back", state.RESOLVED, {"notes.json": resolved},
             ("cleanup", "7", "--apply"), {}, state.UNPLANNED, False),
            ("the mark of a merge", done, _published(), ("merge", "7"), {}, done, True),
            ("its base", done, {"publish.json": json.dumps(base)}, ("merge", "7"),
             {"base": "line"}, done, True),
            ("its remarks", done, {"publish.json": json.dumps(MARKED)}, ("merge", "7"), {}, done,
             True),
            ("no remarks any more", done, {"publish.json": json.dumps(MARKED),
                                           "merge-remarks.json": "{}\n"}, ("merge", "7"), {},
             done, True),
            ("a mark, and it is merged", done, _published(), ("merge", "7"),
             {"at": {"pr merge": "exit 0"}}, done, True))

    def test_the_record_goes_before_what_a_command_writes(self) -> None:
        for writes, was, files, args, says, reads, there in self._each():
            with self.subTest(writes=writes, command=" ".join(args)):
                self._afresh()
                d = self._leftover(was, files)
                self._configure(driver=MERGES, extra=TRACKER)
                self._host(**says)
                before, got = _tree(d), self._run(*args)
                self.assertNotIn("Traceback", got.stderr)
                self.assertEqual(self._said(got, d), [])
                self.assertNotEqual(_tree(d), before, f"it wrote nothing: {got.stderr}")
                stays = args[0] == "merge" and got.returncode != 0
                self.assertEqual((self._reads(), len(self._records())), (reads, int(stays)),
                                 got.stderr)
                self.assertEqual(stays, args[0] == "merge" and "at" not in says, got.stderr)
                self.assertEqual(bool(self._on_host()), there, got.stderr)

    def test_one_whose_record_cannot_go_stops_before_the_host_is_touched(self) -> None:
        for writes, was, files, args, says, _, _ in self._each():
            with self.subTest(writes=writes, command=" ".join(args)):
                self._afresh()
                d = self._leftover(was, files)
                self._configure(driver=MERGES, extra=TRACKER)
                self._host(**says)
                self._unlockable("7")
                before, record = _tree(d), self._record()
                kept, got = record.read_bytes(), self._run(*args)
                self.assertEqual(got.returncode, 1, got.stderr)
                self.assertNotIn("Traceback", got.stderr)
                self.assertEqual(self._on_host(), [], got.stderr)
                self.assertEqual((_tree(d), self._reads(), record.read_bytes()),
                                 (before, was, kept), got.stderr)
                self.assertIn(json.dumps(str(record)), got.stderr)

    def test_a_revert_pr_is_opened_and_recorded(self) -> None:
        for stuck in (False, True):
            with self.subTest(the_record_cannot_go=stuck):
                self._afresh()
                d = self._clean_leftover(state.COMPLETE, _published())
                self._merged()
                self._host(pr="MERGED")
                if stuck:
                    self._unlockable("7")
                got = self._pdca("revert", "7")
                self.assertEqual((got.returncode, (d / "revert.json").exists()),
                                 (int(stuck), not stuck), got.stderr)
                self.assertEqual(self._on_host(), [] if stuck else ["pr create", "revert/7"])
                self.assertEqual((self._reads(), len(self._records())),
                                 (state.COMPLETE, int(stuck)))

    def test_a_bundle_the_driver_makes_where_one_was_starts_fresh(self) -> None:
        briefs = self.tmp / "briefs"
        briefs.mkdir()
        _write(briefs, {"7.md": "- **Slug:** again\n- **Test file:** x\n"})
        for iid, args, reads in (
                ("7", ("init-issue", "7", "--from-brief", str(briefs / "7.md")), state.PLANNED),
                ("7", ("flow", "7", "--from-briefs", str(briefs), "--no-publish"),
                 state.COMPLETE),
                ("BATCH1", ("flow", "--from-csv", "none.csv", "--no-publish"),
                 state.COMPLETE)):                       # an id the stub of a batch Plan picks
            for stuck in (False, True):
                with self.subTest(command=" ".join(args), the_record_cannot_go=stuck):
                    self._afresh()
                    d = self._held_bundle(iid)
                    self._configure()
                    self.assertEqual(self._reads(iid), state.HELD)
                    shutil.rmtree(d)
                    self.assertEqual(self._reads(iid), state.UNPLANNED)     # it holds nothing now
                    if stuck:
                        self._unlockable(iid)
                    got = self._pdca(*args)
                    if stuck:
                        self.assertEqual((got.returncode, d.exists()), (1, False), got.stderr)
                        self.assertIn(json.dumps(str(self._record())), got.stderr)
                        continue
                    self.assertEqual((got.returncode, self._reads(iid), self._records()),
                                     (0, reads, []), got.stderr)

    def test_so_do_the_children_that_a_split_makes(self) -> None:
        for how in ("whole", "torn", "cannot go"):
            with self.subTest(the_record_left_there=how):
                self._afresh()
                d = self._held_bundle()
                self.assertEqual(self._reads(), state.HELD)
                shutil.rmtree(d)
                if how == "torn":
                    self._record().write_text("not one that can be read", encoding="utf-8")
                parent = self._bundle("500")
                _write(parent, {"split-proposal.md": _proposal()})
                if how == "cannot go":
                    self._unlockable("7")
                before = _tree(parent)
                got = self._pdca("split", "500", "--accept", "--ids", "7,8")
                if how == "cannot go":
                    self.assertEqual((got.returncode, _tree(parent)), (1, before), got.stderr)
                    self.assertEqual((d.exists(), (self.results / "issue_8").exists()),
                                     (False, False))
                    self.assertIn(json.dumps(str(self._record())), got.stderr)
                    continue
                self.assertEqual((got.returncode, self._reads(), self._reads("8")),
                                 (0, state.PLANNED, state.PLANNED), got.stderr)
                self.assertEqual(self._records(), [])

    def test_a_held_one_moved_away_holds_nothing_and_one_made_there_by_hand_is_held(self) -> None:
        d = self._held_bundle()
        d.rename(self.tmp / "elsewhere")
        self.assertEqual((self._reads(), len(self._records())), (state.UNPLANNED, 1))
        self._bundle(target="")
        self._assert_held(d, "brief.md", by=("publish",))
        self._record().unlink()
        self.assertEqual(self._reads(), state.PLANNED)


class AfterTheStep(_Commands):
    """(g), and a split whose first issue is filed: what is done on the host is not lost."""

    def test_publish_and_revert_record_a_step_that_is_done_and_say_so(self) -> None:
        for args, name, at, pr, done in (
                (("publish", "7"), "publish.json", "pr create", "OPEN", "the push is done"),
                (("publish", "7"), "publish.json", "git push", "OPEN", "the push is done"),
                (("revert", "7"), "revert.json", "pr close", "OPEN",
                 "the withdrawal of the PR is done"),
                (("revert", "7"), "revert.json", "pr create", "MERGED",
                 "the revert PR is done")):
            for how in ("planted", "its record cannot go"):
                for brief in ("", ONTO) if at == "git push" else ("",):
                    with self.subTest(command=args[0], at=at, how=how, onto=bool(brief)):
                        self._afresh()
                        self._step(args, name, at, pr, done, how, brief)

    def _step(self, args: tuple[str, ...], name: str, at: str, pr: str, done: str, how: str,
              brief: str) -> None:
        theirs = self._their_pr() if brief else ""
        d = self._clean_leftover(state.COMPLETE, {**TEXTS, **(
            _published() if args[0] == "revert" else {})}, brief=brief)
        if pr == "MERGED":
            self._merged()
        record = self._record()
        lock = shlex.quote(str(record.with_suffix(".lock")))
        does = (_plants(d, {"patch.diff": FORGED_PATCH}) if how == "planted" else
                f"rm {lock}\nmkdir {lock}\n")
        self._host(pr=pr, at={at: does, "pr list": theirs or ":"})
        if at == "git push":
            self._git_at("push", does)
        got = self._pdca(*args)
        self.assertEqual(got.returncode, 1, got.stderr)
        self.assertTrue(self._on_host(), got.stderr)
        self.assertTrue((d / name).exists(), got.stdout + got.stderr)
        self.assertEqual(json.loads((d / name).read_bytes()).get(
            "reverts" if args[0] == "revert" else "pr_url"), PR, got.stderr)
        line = next((ln for ln in got.stderr.splitlines() if done in ln), "")
        self.assertIn(f'"{name}" is the driver\'s own record of it', line, got.stderr)
        self.assertIn(json.dumps(str(record)), line)
        self.assertNotIn("goes no further", got.stderr)
        self.assertEqual((self._reads(), self._records()),
                         (state.HELD if how == "planted" or name == "publish.json" else
                          state.COMPLETE, [record]))
        if how == "planted":                             # and it stays on the way out
            self.assertIn('"patch.diff"', line)
            _write(d, {"patch.diff": PATCH})
            record.unlink()
            self.assertEqual((self._reads(), (d / name).exists()), (state.COMPLETE, True))

    def test_so_it_is_where_the_row_writes_beside_that_record(self) -> None:
        """Whether a PR could be opened or not: the bundle is held by the time it is written."""
        for opens in (True, False):
            with self.subTest(opens_a_pr=opens):
                self._afresh()
                d = self._reach(state.COMPLETE)
                _write(d, TEXTS)
                self._configure(row=self._script(waits=True, after=_plants(
                    d, {"patch.diff": FORGED_PATCH})))
                self._host(at={} if opens else {"pr create": "exit 1"})
                got = self._pdca("publish", "7", code=_killed_meanwhile(
                    "publish.unfinished._replace_entry"))
                self.assertEqual((got.returncode, self._reads()), (1, state.HELD), got.stderr)
                line = next((ln for ln in got.stderr.splitlines() if "the push is done" in ln), "")
                self.assertIn('"publish.json" is the driver\'s own record of it', line, got.stderr)
                self._names_it(line, "patch.diff")
                self.assertEqual(json.loads((d / "publish.json").read_bytes())["pr_url"],
                                 PR if opens else "")

    def test_a_merge_that_is_done_says_so(self) -> None:
        for how in ("planted", "its record cannot go"):
            with self.subTest(how=how):
                self._afresh()
                d = self._clean_leftover(state.COMPLETE, {"publish.json": json.dumps(MARKED)})
                self._configure(driver=MERGES)
                record = self._record()
                lock = shlex.quote(str(record.with_suffix(".lock")))
                does = (_plants(d, {"patch.diff": FORGED_PATCH}) if how == "planted" else
                        f"rm {lock}\nmkdir {lock}\n")
                self._host(at={"pr merge": f"{does}exit 0"})
                got = self._run("merge", "7")
                self.assertEqual((got.returncode, self._on_host(), self._records()),
                                 (0, ["pr ready", "pr merge"], [record]), got.stderr)
                line = next((ln for ln in got.stderr.splitlines() if "is done" in ln), "")
                self.assertIn("merge: issue_7 — the merge is done. But ", line, got.stderr)
                self._names_it(line, *["patch.diff"] * (how == "planted"))
                self.assertNotIn("goes no further", got.stderr)

    def test_a_base_that_cannot_be_recorded_stops_the_attempt_in_one_line(self) -> None:
        d = self._reach(state.COMPLETE)
        _write(d, {"publish.json": json.dumps({**MARKED, "base": "line"})})
        self._configure(driver=MERGES)
        there = shlex.quote(str(d / "publish.json"))
        self._host(base="line", at={"pr edit": f"rm {there}\nmkdir {there}\n"})
        got = self._run("merge", "7")
        self.assertEqual((got.returncode, self._on_host()), (1, ["pr edit"]), got.stderr)
        self.assertIn("its target base `main` could not be written to publish.json", got.stderr)
        self.assertNotIn("Traceback", got.stderr)

    def test_where_its_own_record_cannot_be_written_the_line_holds_it(self) -> None:
        """Nothing else says what was done on the host. As the line says, it is put there by hand,
        and with no leftover record beside it, as it would read as the row's there."""
        aside = self.tmp / "aside"
        for args, name, at, pr, done, brief in (
                (("publish", "7"), "publish.json", "git push", "OPEN", "the push", ""),
                (("publish", "7"), "publish.json", "git push", "OPEN", "the push", ONTO),
                (("revert", "7"), "revert.json", "pr close", "OPEN", "the withdrawal of the PR",
                 ""),
                (("revert", "7"), "revert.json", "pr create", "MERGED", "the revert PR", "")):
            for how in ("a directory", "no bundle", "another bundle"):
                for left in (True, False):
                    if how == "another bundle" and not left:
                        continue                         # nothing tells that one from this then
                    with self.subTest(command=args[0], at=at, onto=bool(brief), there=how,
                                      a_record_was_left=left):
                        self._afresh()
                        files = {**TEXTS, **(_published() if args[0] == "revert" else {})}
                        theirs = self._their_pr() if brief else ":"
                        d = (self._clean_leftover if left else self._reach)(
                            state.COMPLETE, *[files] * left, brief=brief)
                        _write(d, files)
                        other = self._bundle("8", built=True)
                        _write(other, _published(pr_url="https://x.example/8"))
                        there, moves = shlex.quote(str(d / name)), f"mv {d} {aside}\n"
                        does = {"a directory": f"mkdir {there}\n", "no bundle": moves,
                                "another bundle": f"{moves}ln -s {other} {d}\n"}[how]
                        self._merged() if pr == "MERGED" else None
                        self._host(pr=pr, at={at: does, "pr list": theirs})
                        if at == "git push":
                            self._git_at("push", does)
                        kept, got = _tree(other), self._pdca(*args)
                        self.assertEqual((got.returncode, _tree(other)), (1, kept), got.stderr)
                        self.assertTrue(self._on_host(), got.stderr)
                        self.assertNotIn("Traceback", got.stderr)
                        self.assertEqual([*self.tmp.rglob(".writing-*")], [])
                        self.assertNotIn("goes no further", got.stderr)
                        lines = [ln for ln in got.stderr.splitlines() if f"{done} is done" in ln]
                        self.assertEqual(len(lines), 1, got.stderr)
                        self.assertIn(f"{args[0]}: issue_7 — {done} is done, but the driver's own "
                                      "record of it could not be written to "
                                      f"{json.dumps(str(d / name))} (", lines[0])
                        rec = json.loads(lines[0][lines[0].index(": {") + 2:])
                        self.assertEqual(rec["pr_url" if args[0] == "publish" else "reverts"], PR)
                        for link in (p for p in (d,) if p.is_symlink()):
                            link.unlink()
                        aside.rename(d) if aside.exists() else (d / name).rmdir()
                        gone = re.search(r'put this there by hand, once ("[^"]*") is gone: ',
                                         lines[0])
                        self.assertEqual(bool(gone), how == "another bundle" or
                                         (how, left, name) == ("a directory", True, "publish.json"),
                                         lines[0])
                        if gone:
                            Path(json.loads(gone[1])).unlink()
                        _write(d, {name: json.dumps(rec)})
                        self.assertEqual(self._reads(), state.COMPLETE)
                        got = self._pdca("revert", "7", "--dry-run")
                        self.assertIn(PR, got.stdout + got.stderr)

    def test_nor_is_the_record_of_another_bundle_written_through_a_link(self) -> None:
        for args, name, at in ((("publish", "7"), "publish.json", "git push"),
                               (("revert", "7"), "revert.json", "pr close")):
            for left in (True, False):
                with self.subTest(command=args[0], a_record_was_left=left):
                    self._afresh()
                    files = {**TEXTS, **(_published() if args[0] == "revert" else {})}
                    d = (self._clean_leftover if left else self._reach)(
                        state.COMPLETE, *[files] * left)
                    _write(d, files)
                    other = self._bundle("8", built=True)
                    _write(other, _published(pr_url="https://x.example/8"))
                    links = (f"ln -s {shlex.quote(str(other / 'publish.json'))} "
                             f"{shlex.quote(str(d / name))}\n")
                    self._host(at={at: links})
                    if at == "git push":
                        self._git_at("push", links)
                    kept, got = _tree(other), self._pdca(*args)
                    self.assertEqual(_tree(other), kept, got.stderr)
                    self.assertFalse((d / name).is_symlink(), got.stderr)
                    self.assertEqual(json.loads((d / name).read_bytes())[
                        "pr_url" if args[0] == "publish" else "reverts"], PR)
                    held = left and args[0] == "publish"     # no state is read off a revert.json
                    self.assertEqual((got.returncode, self._reads(), len(self._records())),
                                     (int(held), state.HELD if held else state.COMPLETE,
                                      int(held)), got.stderr)

    def test_publish_writes_its_own_record_over_one_that_was_planted(self) -> None:
        d = self._clean_leftover(state.COMPLETE, TEXTS)
        self._host()
        self._git_at("push", _plants(d, {"publish.json": '{"pr_url": "https://x.example/9"}\n'}))
        got = self._pdca("publish", "7")
        self.assertEqual(json.loads((d / "publish.json").read_bytes())["pr_url"], PR, got.stderr)
        self.assertEqual((got.returncode, self._reads(), got.stderr.count("the push is done")),
                         (1, state.HELD, 1), got.stderr)
        line = next(ln for ln in got.stderr.splitlines() if "the push is done" in ln)
        self.assertIn('"publish.json" had changed before this was written', line)
        self.assertIn(f"Delete {json.dumps(str(self._record()))}", line)     # the only way out

    def test_a_body_that_changes_during_the_push_is_not_sent(self) -> None:
        """The PR gets the one that was there when the bundle was judged for the last time,
        whether the record is of it (a text there was before) or leaves it out."""
        for texts in (TEXTS, LINKED, {}):
            with self.subTest(texts=[*texts.values()]):
                self._afresh()
                d = self._clean_leftover(state.COMPLETE, texts)
                body, q = shlex.quote(str(d / "pr-description.md")), shlex.quote(str(self.out))
                self._git_at("push", f"cp {body} {q}/judged\n"
                                     + _plants(d, {"pr-description.md": "planted\n"}))
                self._host(at={"pr create": '(while [ "$1" != --body-file ]; do shift; done\n'
                                            f'cp "$2" {q}/sent)'})
                got = self._pdca("publish", "7")
                sent = self._noted("sent")
                self.assertEqual(sent, self._noted("judged"), got.stderr)
                self.assertIn("## Summary", sent)
                self.assertEqual(self._on_host(), ["pr create", "fix/7-hold"], got.stderr)
                self.assertEqual(json.loads((d / "publish.json").read_bytes())["pr_url"], PR)
                known = texts is TEXTS
                self.assertEqual((got.returncode, self._reads()),
                                 (1, state.HELD) if known else (0, state.COMPLETE), got.stderr)
                done = [ln for ln in got.stderr.splitlines() if "the push is done" in ln]
                self.assertEqual(['"pr-description.md"' in ln for ln in done], [True] * known,
                                 got.stderr)

    def test_nor_does_a_push_go_unrecorded_for_what_the_record_of_it_says(self) -> None:
        """Who signed off, for one: SUMMARY.md may be no text any more once the push is done."""
        for brief in ("", ONTO):
            with self.subTest(onto=bool(brief)):
                self._afresh()
                theirs = self._their_pr() if brief else ":"
                d = self._clean_leftover(state.COMPLETE, TEXTS, brief=brief)
                self._host(at={"pr list": theirs})
                signed = publish._signoff_by(d)
                self.assertTrue(signed, "the fixture names nobody")
                self._git_at("push", f"printf '\\377' > {shlex.quote(str(d / 'SUMMARY.md'))}")
                got = self._pdca("publish", "7")
                self.assertTrue((d / "publish.json").exists(), got.stderr)
                rec = json.loads((d / "publish.json").read_bytes())
                self.assertEqual((rec["pr_url"], rec["by"]), (PR, signed))
                self.assertEqual((got.returncode, self._reads()), (1, state.HELD), got.stderr)
                line = next((ln for ln in got.stderr.splitlines() if "the push is done" in ln), "")
                self.assertIn('"SUMMARY.md"', line, got.stderr)

    def test_a_split_whose_parent_is_held_once_an_issue_is_filed(self) -> None:
        d = self._clean_leftover(state.PLANNED, {"split-proposal.md": _proposal()})
        self._configure(extra=TRACKER)
        self._host(at={"issue create": _plants(d, {"SUMMARY.md": "planted\n"})})
        got = self._pdca("split", "7", "--accept")
        self.assertEqual((got.returncode, self._on_host()), (1, ["issue create"] * 2),
                         got.stderr)
        self.assertEqual(len(self._said(got, d)), 1, got.stderr)
        self.assertIn("#71, #72", got.stderr)
        self.assertIn("split 7 --accept --ids 71,72", got.stderr)
        self.assertEqual(sorted(p.name for p in self.results.glob("issue_*")), ["issue_7"])
        self.assertFalse((d / "close-disposition").exists())
        self.assertEqual((self._reads(), len(self._records())), (state.HELD, 1))
        (d / "SUMMARY.md").unlink()                      # released, that command goes on
        got = self._pdca("split", "7", "--accept", "--ids", "71,72")
        self.assertEqual((got.returncode, self._reads("71"), self._reads("72"), self._records()),
                         (0, state.PLANNED, state.PLANNED, []), got.stderr)


class OnlyWhatPassedIsSent(_Commands):
    """What `publish` commits and sends are the texts that its check of them passed, whatever the
    bundle's files hold by then: a row can write there at any time, and a record leaves out the
    texts that the driver wrote itself."""

    OTHERS = {"commit-msg.txt": "planted\n", "pr-description.md": "planted\n"}

    def _once_checked(self, does: str) -> None:
        """A `git` that first does ``does``, once the texts were checked, each time."""
        self._git(f"if [ -e {shlex.quote(str(self.out))}/checks ]; then {does}\nfi")

    def _sent(self) -> tuple[str, str, str]:
        """The message of the commit that was pushed, and the title and the body of the PR."""
        log = sp.run(["git", "-C", str(self.origin), "log", "-1", "--format=%B", "fix/7-hold"],
                     check=True, capture_output=True, text=True).stdout
        create = next(ln for ln in self._asked() if ln.startswith("pr create"))
        return (log, create.split(" --title ")[1].split(" --body-file ")[0], self._noted("sent"))

    def _host_keeps_the_body(self) -> None:
        self._host(at={"pr create": '(while [ "$1" != --body-file ]; do shift; done\n'
                                    f'cp "$2" {shlex.quote(str(self.out))}/sent)'})

    def _published_with(self, by: str, was: dict[str, str], *, left: bool,
                        does: str = "", brief: str = "") -> sp.CompletedProcess:
        """`pdca publish`, or a `flow` that records the accept and publishes, over a bundle that
        has the texts ``was``, with a check of the texts that then does ``does``. ``left``: with
        the record of a killed gate run beside it, from before what is not there was drafted."""
        d = self.results / "issue_7"
        if by == "publish":
            (self._clean_leftover if left else self._reach)(state.COMPLETE, *[was] * left,
                                                            brief=brief)
        else:
            self._reach(state.AWAITING_SIGNOFF, brief=brief)
            _tick(d)
        _write(d, was)
        meanwhile = by == "flow" and left
        self._configure(row=self._script(waits=True) if meanwhile else None,
                        publisher=self._script(_plants(d, TEXTS)),
                        extra=T4.format(does=does or ":"))
        if by == "publish":
            return self._pdca("publish", "7")
        _write(d, {"signoff-decision": "accept\n"})
        return self._pdca("flow", "7", code=_killed_meanwhile("publish.draft_texts")
                          if meanwhile else "")

    def test_what_stands_there_after_the_check_is_not_sent(self) -> None:
        d = self.results / "issue_7"
        for by in ("publish", "flow"):
            for was in ({}, TEXTS, LINKED):
                for left in (True, False):
                    for how, does in (("others", _plants(d, self.OTHERS)),
                                      ("none", "".join(f"rm -f {shlex.quote(str(d / n))}\n"
                                                       for n in TEXTS))):
                        with self.subTest(by=by, was=[*was.values()], a_record_was_left=left,
                                          there_are=how):
                            self._afresh()
                            self._host_keeps_the_body()
                            self._once_checked(does)
                            got = self._published_with(by, was, left=left)
                            self.assertNotIn("Traceback", got.stderr)
                            self.assertEqual(self._noted("checks").count("\n"), 1, got.stderr)
                            if left and was:         # the record is of them, so that tells
                                self.assertEqual((got.returncode, self._on_host(), self._reads()),
                                                 (1, [], state.HELD), got.stderr)
                                continue
                            self.assertEqual((got.returncode, self._on_host(), self._reads()),
                                             (0, ["pr create", "fix/7-hold"], state.COMPLETE),
                                             got.stderr)
                            message, title, body = self._sent()
                            passed = self._noted("message")
                            self.assertEqual(passed, TEXTS["commit-msg.txt"])
                            self.assertEqual(message.split("Signed-off-by:")[0].split(),
                                             passed.split(), got.stderr)
                            self.assertEqual(title, passed.splitlines()[0])
                            self.assertEqual(body, TEXTS["pr-description.md"])

    def test_nor_is_it_committed_onto_the_branch_of_another_pr(self) -> None:
        d = self.results / "issue_7"
        self._host(at={"pr list": self._their_pr()})
        self._once_checked(_plants(d, self.OTHERS))
        got = self._published_with("publish", {}, left=True, brief=ONTO)
        self.assertEqual((got.returncode, self._records()), (0, []), got.stderr)
        message = sp.run(["git", "-C", str(self.origin), "log", "-1", "--format=%B", "theirs"],
                         check=True, capture_output=True, text=True).stdout
        self.assertEqual(message.split("Signed-off-by:")[0].split(),
                         TEXTS["commit-msg.txt"].split())

    def test_a_text_that_changes_while_it_is_checked_is_checked_once_more(self) -> None:
        """Nobody can tell which one that check passed. One that puts a text right itself leaves it
        alone the second time; what goes on changing is not sent."""
        rights = 'grep -q right commit-msg.txt || echo right >> commit-msg.txt'
        for by in ("publish", "flow"):
            for how, does, left, runs in (("the check puts it right", rights, False, 2),
                                          ("it goes on changing", "date +%N >> pr-description.md",
                                           False, 2),
                                          ("a row does that", rights, True, 1)):
                with self.subTest(by=by, how=how):
                    self._afresh()
                    self._host_keeps_the_body()
                    got = self._published_with(by, TEXTS, left=left, does=does)
                    self.assertEqual(self._noted("checks").count("\n"), runs, got.stderr)
                    if how == "the check puts it right":
                        self.assertEqual((got.returncode, self._on_host()),
                                         (0, ["pr create", "fix/7-hold"]), got.stderr)
                        self.assertEqual(self._sent()[0].count("right"), 1)
                        continue
                    self.assertNotEqual(got.returncode, 0)
                    self.assertEqual(self._on_host(), [], got.stderr)
                    self.assertEqual(got.stderr.count("of issue_7 changed while the T4 gate ran"),
                                     0 if left else 2, got.stderr)
                    self.assertEqual(len(self._said(got, self.results / "issue_7")), int(left),
                                     got.stderr)

    def test_a_text_that_no_check_has_seen_is_not_sent(self) -> None:
        """The run found nothing to publish when it had the texts of its bundles checked, and there
        is something once it publishes them."""
        d = self._reach(state.AWAITING_SIGNOFF)
        _tick(d)
        _write(d, {**TEXTS, "signoff-decision": "accept\n"})
        self._configure(publisher=self._script(), extra=T4.format(does=":"))
        self._host()
        got = self._pdca("flow", "7", code=EMPTY_FOR_A_MOMENT)
        self.assertEqual(((self.out / "checks").exists(), self._on_host(), self._reads()),
                         (False, [], state.COMPLETE), got.stderr)
        self.assertNotEqual(got.returncode, 0, got.stderr)
        self.assertIn("no commit message of issue_7 passed the T4 gate", got.stderr)
        self.assertNotIn("Traceback", got.stderr)

    def test_a_body_to_send_by_hand_is_named_as_another_one_where_it_is(self) -> None:
        """In none mode a PR there is already is not edited: the command for that is printed, and
        takes the bundle's file."""
        theirs = {"url": PR, "number": 1, "headRefName": "fix/7-hold", "baseRefName": "main",
                  "headRepositoryOwner": {"login": self.origin.parent.name}}
        for changes in (True, False):
            with self.subTest(changes=changes):
                self._afresh()
                d = self._reach(state.COMPLETE)
                _write(d, TEXTS)
                self._configure(driver='wave_mode = "none"\n', extra=T4.format(does=":"))
                self._host(at={"pr create": "exit 1",
                               "pr list": f"echo {shlex.quote(json.dumps([theirs]))}"})
                if changes:
                    self._once_checked(_plants(d, self.OTHERS))
                got = self._pdca("publish", "7")
                self.assertEqual(got.returncode, 0, got.stderr)
                line = next(ln for ln in got.stderr.splitlines() if "gh pr edit" in ln)
                self.assertEqual("check pr-description.md first" in line, changes, line)


class ALiveRunIsLeftAlone(_Commands):
    """(j): what is still going holds nothing, and its record is its own."""

    def test_no_command_removes_or_rewrites_the_record_of_a_live_run(self) -> None:
        d = self._reach(state.COMPLETE)
        files = {**TEXTS, **_published(), "split-proposal.md": _proposal()}
        _write(d, files)
        self._configure(row=self._script(waits=True), driver=MERGES,
                        extra=f'{TRACKER}\n\n{TRY}\n\n[records]\nmode = "commit"')
        self._host()
        with self._live("gates", "7") as run:
            record = self._record()
            was = record.stat()
            kept = record.read_bytes(), was.st_ino, was.st_mtime_ns
            for args, acts in (
                    (("publish", "7"), True), (("revert", "7"), True), (("merge", "7"), True),
                    (("revalidate", "7"), True), (("cleanup", "7", "--apply"), True),
                    (("cleanup",), False), (("record", "7", "--dry-run"), False),
                    (("split", "7"), False), (("split", "7", "--accept"), True),
                    (("try", "7"), False), (("waves", "7"), False), (("status", "7"), False),
                    (("flow", "7", "--no-publish"), False)):
                with self.subTest(command=" ".join(args)):
                    (self.out / "gh").unlink(missing_ok=True)
                    self._host(pr="MERGED" if args[0] == "cleanup" else "OPEN")
                    before, got = _tree(d), self._run(*args)
                    self.assertEqual(self._said(got, d), [])
                    now = record.stat()
                    self.assertEqual((record.read_bytes(), now.st_ino, now.st_mtime_ns), kept,
                                     got.stderr)
                    self.assertEqual(_tree(d) != before or "issue close" in self._on_host(),
                                     acts, got.stderr)   # as with no gate run beside it
            self.assertIsNone(run.poll(), "that run was over before the commands were")
