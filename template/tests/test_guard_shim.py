"""Vendor-neutral STOP-discipline guard (pdca_harness.guard + builder_guard
--command / --argv): the `gh` PATH shim holds non-claude builders to the SAME
single-sourced rules as the claude PreToolUse hook, the `gh` allow-list of issue
#898. Stdlib unittest; a fake `gh` binary stands in for the real CLI and records
the argv of each call (no network, no GitHub).
"""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import subprocess as sp
import sys
import tempfile
import unittest
from pathlib import Path

from pdca_harness import guard
from pdca_harness.config import Config, LeafConfig

HOOK = Path(__file__).resolve().parents[1] / ".claude" / "hooks" / "builder_guard.py"

# Without its parser, bashwalker, the guard blocks every `gh` command (issue #957), so a cell
# that needs one allowed skips, naming it, under a Python that cannot import it.
_SPEC = importlib.util.spec_from_file_location(
    "guard_parser_cells", Path(__file__).with_name("test_guard_parser.py"))
_guard_parser = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_guard_parser)
require_bashwalker = _guard_parser.require_bashwalker

# The bound, in seconds, on a hook or shim run of the cells below: twice Claude Code's 60 s
# hook timeout. A run that waits on stdin fails its cell instead of hanging the suite.
_BOUND = 120

#: What every block message starts with, the shim's own too.
PREFIX = "Blocked by the builder STOP discipline"


def _cfg(root: Path) -> Config:
    return Config(
        root=root,
        bundle_root=root / "results",
        process_dir=root / "process",
        templates_dir=root / "templates",
        default_branch="main",
        tracker_system="github",
        tracker_url="",
        issue_id_example="1",
        builder=LeafConfig(mode="stub"),
        reviewer=LeafConfig(mode="stub"),
    )


def _calls(marker: Path) -> list:
    """The fake gh's calls in order, each the argv it got: it writes one argument a line and
    ``--END--`` after each call. [] when it never ran."""
    if not marker.exists():
        return []
    calls, argv = [], []
    for line in marker.read_text(encoding="utf-8").split("\n")[:-1]:
        if line == "--END--":
            calls.append(argv)
            argv = []
        else:
            argv.append(line)
    return calls


class CommandMode(unittest.TestCase):
    """builder_guard.py --command mirrors the stdin-JSON verdicts."""

    def _rc(self, command: str) -> int:
        return sp.run([sys.executable, str(HOOK), "--command", command],
                      capture_output=True).returncode

    def test_blocks_ready_merge_and_substitution(self) -> None:
        for cmd in ("gh pr ready 5",
                    "gh pr merge 5",
                    "git push && gh pr ready 5",
                    "timeout 60 gh pr merge 5",
                    "gh pr $(echo ready) 5"):
            self.assertEqual(self._rc(cmd), 2, cmd)

    def test_allows_draft_and_reads(self) -> None:
        require_bashwalker(self)
        for cmd in ("gh pr create --draft",
                    "gh pr view 5",
                    "gh issue list",
                    "git push origin HEAD"):
            self.assertEqual(self._rc(cmd), 0, cmd)

    # Issue #898: the `gh` allow-list, the expansion rule and the look-through set, cell by
    # cell through the real hook, in --command mode and, for the cells in ARGV_BLOCK and
    # ARGV_ALLOW, as --argv words.

    #: Blocked: a verb, sub-verb or flag off the list, an expansion anywhere but a quoted
    #: --title/--body value, and gh behind a wrapper, a shell, eval, trap, alias or `$(…)`.
    MUST_BLOCK = (
        "gh pr ready 5", "gh pr merge 5", "gh pr review 5 --approve",
        "gh pr review 5 --comment -b x", "gh pr create --title x",
        "gh pr create --draft=false --title x",
        "gh pr create --attach --draft --title x",   # --draft is --attach's value
        "gh pr create --draft --bogus --title x",
        "gh pr create -t --draft",                   # --draft is the title
        "gh pr create --draft --title", "gh pr comment 5 -b",   # a flag without its value
        "gh pr edit 5 --base main", "gh pr close 5", "gh pr reopen 5", "gh pr update-branch 5",
        "gh pr checkout 5", "gh issue edit 5 --body x", "gh issue close 5", "gh issue create -t x",
        "gh api -X PUT repos/o/r/pulls/5/merge", "gh api -XPUT x", "gh api --method=PUT x",
        "gh api --method delete x", "gh api repos/o/r/issues -f title=x", "gh api x -F a=b",
        "gh api --field=title=x x", "gh api --raw-field a=b x", "gh api --input f.json x",
        "gh api graphql -f query=x", "gh api --verbose repos/o/r", "gh -X PUT api x",
        "gh -XPUT api x",                            # gh gives `api` the flags before it
        "gh --method PUT api x", "gh -R o/r secret set X", "gh secret set X",
        "gh variable set X", "gh release create v1", "gh release delete v1",
        "gh workflow run x.yml", "gh run rerun 5", "gh run cancel 5", "gh repo create x",
        "gh repo edit --default-branch x", "gh repo delete o/r", "gh label delete x",
        "gh label create x", "gh cache delete --all", "gh ssh-key add k.pub",
        "gh extension install o/x", "gh alias set m 'pr merge'", "gh m 5", "gh auth login",
        "gh auth token", "gh auth git-credential get", "gh auth refresh", "gh auth status -t",
        "gh auth status --show-token", "gh auth status --show-token=true",
        "gh auth status -at", "gh auth status --json hosts", "gh auth status --jq .",
        "gh api repos/$O/$R", "gh pr $X 5", "gh $(echo pr) merge 5",
        "gh pr create --draft $F", 'gh pr create --draft --title x "$F"',
        "gh pr create --draft --title $T", 'gh pr create --draft --title x --body "$@"',
        'gh pr create --draft --title "${A[@]}"',
        "timeout -k 5 60 gh pr merge 5", "nice -n 5 gh pr merge 5",
        "env -i GH_TOKEN=x gh pr merge 5", "env -u A gh pr merge 5", "setsid gh pr merge 5",
        "command gh pr merge 5", 'builtin eval "gh pr merge 5"', "exec gh pr merge 5",
        "GH_TOKEN=x gh api -X DELETE x", "2>/dev/null gh pr merge 5", "/usr/bin/gh pr merge 5",
        "command -p gh pr merge 5", "PATH=/usr/bin gh pr merge 5",   # past the shim's PATH entry
        "echo hi && gh secret set X", "true; gh pr merge 5", "ls | gh pr merge 5",
        "bash -c 'gh pr merge 5'", 'sh -lc "gh pr merge 5"', 'eval "gh pr merge 5"',
        "trap 'gh pr merge 5' EXIT", "alias m='gh pr merge 5'",
        "git status && bash -c 'cd x; gh pr ready 5'", 'echo "$(gh pr merge 5)"',
        "echo `gh pr merge 5`", 'gh pr comment 5 --body "$(gh pr merge 5)"',
        'gh pr create --draft --title "$(gh pr ready 5)"',
        # an allowed expansion in a text value does not exempt the commands inside it
        "gh issue comment 5 -b \"$(bash -c 'gh pr merge 5')\"",
        "# a comment\ngh pr merge 5",
        # A brace, `{a,b}` or `{a..b}`, that bash expands before gh runs (what it makes is
        # on the right): no literal word, so it blocks wherever it stands in a gh command.
        "gh api {-XPUT,x}",                                 # gh api -XPUT x
        "gh api x {-f,a=b}",                                # gh api x -f a=b
        "gh pr create --draft {--web,--title=x}",           # not read, whatever it makes
        "gh pr create {--draft,--draft=false} --title x",   # --draft=false comes last
        "gh api -{X..X}PUT x",                              # gh api -XPUT x
        "timeout {5,gh} pr merge 5",                        # timeout 5 gh pr merge 5
        "gh pr {merge,} 5",                                 # gh pr merge 5
        # Code bash runs from a value, which the line does not show: a prompt expansion of
        # a text value (its value may hold `$(gh pr merge 5)`), arithmetic on a string.
        'gh pr comment 5 --body "${X@P}"',
        "X='$(gh pr merge 5)'; gh pr comment 5 --body \"${X@P}\"",
        "declare -i n; n='a[$(gh pr merge 5)]'",
        "X=a[\\$\\(gh\\ pr\\ merge\\ 5\\)]; (( X ))",
        # `gh pr create` takes a fixed list of flags: not one that takes up a failed run,
        # prompts, opens a browser or prints the help.
        "gh pr create --draft --title x --recover r.json",
        "gh pr create --draft --title x --editor", "gh pr create --draft -e",
        "gh pr create --draft --title x --web", "gh pr create --draft -w", "gh pr create -dw",
        "gh pr create --help",
        # A comment takes --body, --body-file and --repo.
        "gh pr comment 5 --delete-last --yes", "gh pr comment 5 --edit-last --body x",
        "gh issue comment 5 --delete-last", "gh pr comment 5 --editor", "gh pr comment 5 -w",
        "gh pr comment 5 --attach a.png", "gh pr comment 5 --bogus",
        # gh as a file system that ignores case finds it, and by Windows' name.
        "GH pr merge 5", "gh.exe pr merge 5", "GH.EXE pr merge 5", "/usr/bin/GH pr merge 5",
        "timeout 5 GH pr merge 5",
        # The code of a trap is read as eval's is; an alias never is, and `alias g=gh` alone
        # would let `g pr merge 5` follow; nor is a shell with an option the guard does not know.
        "C='gh pr merge 5'; trap \"$C\" EXIT", "C='gh pr merge 5'; trap 'eval \"$C\"' EXIT",
        "trap -- 'gh pr merge 5' EXIT", "alias g=gh", "alias g='gh api'",
        "C='gh pr merge 5'; alias m=\"$C\"", "alias ll='ls -l'; gh pr view 5",
        "timeout 5 alias g=gh",
        "zsh --emulate sh -c 'gh pr merge 5'", "bash --norc -c 'gh pr merge 5'",
        "bash --rcfile x -c 'gh pr merge 5'",
        "bash -login -c 'gh pr merge 5'", "bash +c 'gh pr merge 5'",
        "bash -euo pipefail -c 'gh pr merge 5'", "zsh -opipefail -c 'gh pr merge 5'",
        # What the guard cannot read blocks on a line that names gh, `g\h` included: an unknown
        # option of a wrapper, a word made at run time before the command (or the code) it runs,
        # code too deep, a line over 8 KiB.
        "timeout --bogus x 5 gh pr merge 5", "timeout --bogus x 5 g\\h pr merge 5",
        "stdbuf -Z x gh pr merge 5", "X='5 gh'; timeout $X pr merge 5",
        "X=-c; bash $X 'gh pr merge 5'", "eval " * 10 + "gh pr merge 5",
        "gh pr view 5 # " + "x" * 8192,
        # A name that stands for `A[@]`: "$R" is several words, `--draft=false` the last.
        "A=(x --draft=false); R='A[@]'; declare -n R; gh pr create --draft --title \"$R\"",
        "A=(x --draft=false); f(){ local -n R=A[@]; gh pr create --draft --title \"$R\"; }; f",
        "A=(x --draft=false); typeset -n R=A[@]; gh pr create --draft --title \"$R\"",
        # Bash runs the `$(…)` in each of these. In all but the first, bashwalker 0.2.1 takes
        # it for text and does not say so.
        'gh pr comment 5 --body "$(cat <<EOF\n$(gh pr merge 5)\nEOF\n)"',
        'gh pr comment 5 --body "$(cat <<EOF\n  $(gh pr merge 5)\nEOF\n)"',
        'echo "$ $(gh pr merge 5)"', 'X=a; echo "${X#$(gh pr merge 5)}"',
        # It takes a loop or an `if` for simple commands here…
        "time for i in 1; do gh pr merge 5; done", "! if gh pr merge 5; then :; fi",
        "time ! A=1 gh pr merge 5",
        # …and loses this `-`, so that `--draft=false` looks like the file's name.
        "gh pr create -d --title x --body-file - 2>log --draft=false",
    )
    #: Allowed: the reads, the comments, a draft PR, and lines that run no gh (git included).
    MUST_ALLOW = (
        "gh", "gh --version", "gh --help", "gh help pr", "gh pr create --draft --title x",
        "gh pr create -d --title x", "gh pr create --draft=true --fill",
        "gh pr create --draft -B main -H fix/x --title x",
        'gh pr create --draft --title "$T" --body "$B"',
        "gh pr create --draft --title x --body \"$(cat <<'EOF'\nfixes gh pr merge handling\n"
        "EOF\n)\"",
        "gh pr view 5", "gh pr list", "gh -R o/r pr checks 5", "gh --repo=o/r pr diff 5",
        "gh pr status", "gh pr comment 5 --body x",
        "gh pr comment 5 --body 'x; gh pr merge 5'",   # text, not a command
        'gh pr comment 5 -b "$MSG"', "gh issue view 5", "gh issue list",
        "gh issue comment 5 --body x", "gh issue status", "gh api repos/o/r/pulls/5",
        "gh api -X GET repos/o/r", "gh api --method=get repos/o/r --jq .name",
        "gh api repos/o/r/pulls --paginate", "gh auth status", "gh auth status -h github.com",
        "gh auth status --active", "gh repo view o/r", "gh run view 5", "gh run list",
        "gh run watch 5", "gh search prs x", "gh release list", "gh label list",
        "timeout 60 gh pr view 5", "GH_PAGER=cat gh pr view 5", "2>/dev/null gh pr list",
        "git push origin HEAD:main", "git -C /repo push origin HEAD",
        "git commit -m 'refuse gh pr merge now'",
        "git commit -m \"$(cat <<'EOF'\nx gh pr merge\nEOF\n)\"",
        "echo 'gh secret set X' | tee f", "grep -rn 'gh pr merge' src/", "which gh",
        "bash -c 'gh pr view 5'", './run.sh "$X"',
        "gh api 'repos/{owner}/{repo}/pulls'",   # a quoted brace is gh's, not bash's
        "gh pr create --draft --title x --repo o/r", "gh pr create --draft -R o/r --title x",
        "gh pr create --draft --title x --body-file body.md", "gh help pr create",
        "gh pr comment 5 --body x -R o/r", "gh pr comment 5 -F notes.md --repo=o/r",
        "gh issue comment 5 --body-file notes.md",
        "gh pr view 5 --web", "gh pr view 5 --json state --jq .state", "gh pr view --help",
        "GH pr view 5", "gh.exe pr view 5",
        "trap 'gh pr view 5' EXIT", "trap 'rm -f x' EXIT", "alias ll='ls -l'",
        "bash --norc -c 'gh pr view 5'", "bash -euo pipefail -c 'gh pr view 5'",
        "zsh --emulate sh -c 'ls'", "echo " + "x" * 8192,   # neither names gh
        "echo GH-898", 'git commit -m "GH-898: x"',
        # a body from a here-doc with a quoted delimiter is text, Markdown and all…
        "gh pr create --draft --title x --body \"$(cat <<'EOF'\n## Summary\n"
        "- uses `foo`, see (docs)\nEOF\n)\"",
        "gh pr create --draft --title x --body \"$(cat <<'EOF'\nsee [x](y) here\nEOF\n)\"",
        "gh pr create --draft --title x --body \"$(cat <<'EOF'\n  $(PYTHON) -m x\nEOF\n)\"",
        # …and so is one that --body-file reads from stdin.
        "gh pr create --draft --title x --body-file - <<'EOF'\n- [ ] uses `foo`\nEOF",
        "gh pr comment 5 -F - <<'EOF'\nsee [x](y), `foo` and $(z)\nEOF",
    )
    #: The cells also judged as --argv words, split as gh gets them.
    ARGV_BLOCK = (
        "gh pr ready 5", "gh pr merge 5", "gh pr review 5 --approve", "gh pr create --title x",
        "gh pr create --draft=false --title x", "gh pr create --attach --draft --title x",
        "gh pr create --draft --bogus --title x", "gh pr create -t --draft",
        "gh api -X PUT repos/o/r/pulls/5/merge", "gh api repos/o/r/issues -f title=x",
        "gh api --verbose repos/o/r", "gh -X PUT api x", "gh -R o/r secret set X", "gh m 5",
        "gh auth token", "gh auth status -t", "gh auth status --show-token",
        "gh auth status -at", "gh auth status --json hosts",
        "gh pr create --draft --title x --recover r.json",
        "gh pr create --draft --title x --editor", "gh pr create --draft --title x --web",
        "gh pr comment 5 --delete-last --yes", "gh pr comment 5 --edit-last --body x",
        "gh issue comment 5 --delete-last", "gh pr comment 5 --bogus",
    )
    ARGV_ALLOW = (
        "gh --version", "gh pr create --draft --title x", "gh pr create -d --title x",
        "gh pr create --draft -B main -H fix/x --title x", "gh pr view 5",
        "gh -R o/r pr checks 5", "gh pr comment 5 --body x",
        "gh pr comment 5 --body 'x; gh pr merge 5'", "gh api repos/o/r/pulls/5",
        "gh api -X GET repos/o/r", "gh auth status", "gh auth status -h github.com",
        "gh pr create --draft --title x --repo o/r", "gh pr create --draft -R o/r --title x",
        "gh pr create --draft --title x --body-file body.md",
        "gh pr comment 5 --body x -R o/r", "gh pr comment 5 -F notes.md --repo=o/r",
    )
    #: The expansions a --title/--body value may hold: `$NAME`, `${NAME}`, `$(…)` and
    #: backticks, any number of them in one double-quoted string.
    TEXT_VALUES = (
        'gh pr comment 5 --body "${MSG}"',
        'gh pr comment 5 --body "Fixes ${N}, see $URL"',
        'gh pr comment 5 --body="Log: $(cat log.txt)"',
        'gh pr comment 5 --body "Log: `cat log.txt`"',
        "gh issue comment 5 -b \"$(printf '%s' \"$@\")\"",
        'gh pr comment 5 --body "$A $B"',
        'gh pr comment 5 --body "at 5 $ per run"',   # a `$` before a blank is text
    )
    #: Bash makes ONE word of each of these too, but no form in it is on that short list,
    #: which is no model of bash's word splitting: each blocks.
    ONE_WORD = (
        'gh pr comment 5 --body "${MESSAGE:-contact@example.com}"',
        'gh pr create --draft --title "${TITLE:-me@example.com}"',
        'gh issue comment 5 --body="${MAIL#*@}"',
        'gh pr comment 5 -b "${MSG@Q}"',
        'gh pr comment 5 --body "${MESSAGE:-team[@]}"',
        'gh issue comment 5 -b "${X:-$A[@]}"',
        'gh pr create --draft --title "${#A[@]} items"',
    )
    #: Bash may make zero or several words of each of these: `$@`, `${@…}`, `${name[@]…}`
    #: or `${!…}`, in a default or an alternate value too, or a plain `$R` once R is a
    #: reference to `A[@]` (here `--title x --draft=false`: not a draft).
    MANY_WORDS = (
        'gh pr comment 5 --body "${X:-$@}"',
        'gh pr comment 5 --body "${X:-${A[@]}}"',
        'gh issue comment 5 -b "${@:1}"',
        'gh pr create --draft --title "${!P@}"',
        'gh pr comment 5 --body "${A[@]:0:1}"',   # no word at all once A is empty
        'gh pr comment 5 --body "${T:+${A[@]}}"',
        'gh pr comment 5 --body "x${H[@]}y"',
        "A=(x --draft=false); declare -n R='A[@]'; gh pr create --draft --title \"$R\"",
        "A=(x --draft=false); eval 'declare -n R=A[@]'; gh pr create --draft --title \"$R\"",
    )
    #: Every other form blocks, and so does any expansion outside such a value.
    OTHER_EXPANSIONS = (
        'gh pr comment 5 --body "${MESSAGE:-hi}"',
        'gh pr comment 5 --body "${MESSAGE:-reference\\$@}"',
        'gh pr comment 5 --body "$1"', 'gh pr comment 5 --body "$*"',
        'gh pr comment 5 --body "${A[0]}"', 'gh pr comment 5 --body "${!P}"',
        'gh pr comment 5 --body "$((1+2))"',
        "gh pr comment 5 --body $MSG", 'gh pr comment 5 --body a"$MSG"',
        'gh pr comment 5 --body-file "$F"', "gh pr create --draft --title x --repo $R",
        "gh ${X}--help", "gh pr view $N --help",
        'gh pr comment 5 --body "$ $@"',   # a `$`, then the words of `$@`
    )

    def _hook(self, *args: str, data: str | None = None) -> sp.CompletedProcess:
        """The real hook run with ``args``: stdin closed, or ``data`` on it, and bounded."""
        stdin = {"stdin": sp.DEVNULL} if data is None else {"input": data}
        return sp.run([sys.executable, str(HOOK), *args], capture_output=True,
                      encoding="utf-8", errors="replace", timeout=_BOUND, **stdin)

    def _assert_blocked(self, ran: sp.CompletedProcess) -> None:
        self.assertEqual(ran.returncode, 2, ran.stderr)
        self.assertEqual(ran.stderr[:len(PREFIX)], PREFIX, ran.stderr)
        self.assertEqual(ran.stdout, "")

    def test_blocks_every_gh_command_off_the_allow_list(self) -> None:
        # Without the parser the guard blocks a line that names gh whatever the allow-list says
        # (issue #957), so only with it do these cells prove the rules.
        require_bashwalker(self)
        for line in self.MUST_BLOCK:
            with self.subTest(command=line):
                self._assert_blocked(self._hook("--command", line))
        for line in self.ARGV_BLOCK:
            with self.subTest(argv=line):
                self._assert_blocked(self._hook("--argv", *shlex.split(line)))

    def test_allows_every_gh_command_on_the_allow_list(self) -> None:
        require_bashwalker(self)
        for line in self.MUST_ALLOW:
            with self.subTest(command=line):
                ran = self._hook("--command", line)
                self.assertEqual((ran.returncode, ran.stdout), (0, ""), ran.stderr)
        for line in self.ARGV_ALLOW:
            with self.subTest(argv=line):
                ran = self._hook("--argv", *shlex.split(line))
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertNotEqual(ran.stdout.strip(), "", "no allow answer")

    def test_an_expansion_passes_only_in_a_text_value_and_on_the_list(self) -> None:
        """Both text modes, --command and JSON as Claude Code sends it, allow the listed forms
        in a quoted --title/--body value and block every other expansion."""
        require_bashwalker(self)
        for line in (self.TEXT_VALUES + self.ONE_WORD + self.MANY_WORDS
                     + self.OTHER_EXPANSIONS):
            call = json.dumps({"tool_name": "Bash", "tool_input": {"command": line}})
            for mode, ran in (("--command", self._hook("--command", line)),
                              ("json", self._hook(data=call))):
                with self.subTest(mode=mode, command=line):
                    if line in self.TEXT_VALUES:
                        self.assertEqual((ran.returncode, ran.stdout), (0, ""), ran.stderr)
                    else:
                        self._assert_blocked(ran)

    def test_a_refused_text_value_is_told_of_the_body_file(self) -> None:
        """The block says how to pass such a text, wherever the `$(` in it stands and whatever
        flag comes before it: not only to write the arguments literally (the block text of a
        substitution elsewhere in a `gh pr` call)."""
        require_bashwalker(self)
        for line in ('gh pr comment 5 --body "${MESSAGE:-hi}"',
                     'gh pr comment 5 --body "$((1+2))"',
                     "gh pr comment 5 --body $(cat f)",
                     "gh pr create --draft --title x --bogus --body $(cat f)"):
            with self.subTest(command=line):
                ran = self._hook("--command", line)
                self._assert_blocked(ran)
                self.assertIn("--body-file", ran.stderr)

    def test_the_humans_verbs_keep_their_block_text_with_help(self) -> None:
        """docs/04-do.md's live check of the guard asks for these two calls and this text."""
        require_bashwalker(self)
        for line in ("gh pr ready --help", "gh pr merge --help"):
            with self.subTest(command=line):
                self.assertEqual(
                    _guard_parser.run_hook(HOOK, "command", line, _guard_parser._env()),
                    (2, _guard_parser.BLOCK))

    def test_only_argv_mode_answers_on_stdout(self) -> None:
        """Claude Code parses the stdout of a PreToolUse hook that exits 0, so an allow in JSON
        or --command mode writes none; in --argv mode the allow answer is on stdout."""
        require_bashwalker(self)
        for line in ("gh pr create --draft --fill", "gh pr view 5"):
            with self.subTest(json=line):
                call = json.dumps({"tool_name": "Bash", "tool_input": {"command": line}})
                ran = self._hook(data=call)
                self.assertEqual((ran.returncode, ran.stdout), (0, ""), ran.stderr)
        ran = self._hook("--command", "gh pr view 5")
        self.assertEqual((ran.returncode, ran.stdout), (0, ""), ran.stderr)
        ran = self._hook("--argv", "gh", "pr", "view", "5")
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertNotEqual(ran.stdout.strip(), "", "no allow answer")


class ArgvWithoutTheParser(unittest.TestCase):
    """--argv started by a Python that lacks bashwalker does as the text modes do (issue #957):
    the hook re-runs itself in one that has it, or, with none in reach, blocks the call."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # A copy of the real hook in a root with no .venv.
        self.hook = Path(tmp.name).resolve() / ".claude" / "hooks" / "builder_guard.py"
        self.hook.parent.mkdir(parents=True)
        shutil.copy2(HOOK, self.hook)

    def _argv(self, *words: str, **extra: str) -> sp.CompletedProcess:
        """The copy judging ``words``, started by this Python without its site-packages (-S);
        PDCA_GUARD_PYTHON, CLAUDE_PROJECT_DIR and PYTHONPATH are unset but for ``extra``."""
        return sp.run([sys.executable, "-S", str(self.hook), "--argv", *words],
                      env=_guard_parser._env(**extra), stdin=sp.DEVNULL, capture_output=True,
                      encoding="utf-8", errors="replace", timeout=_BOUND)

    def test_with_no_parser_in_reach_every_gh_call_is_blocked(self) -> None:
        for verb in ("view", "ready"):
            with self.subTest(verb):
                ran = self._argv("gh", "pr", verb, "5")
                self.assertEqual((ran.returncode, ran.stdout), (2, ""), ran.stderr)
                self.assertEqual(ran.stderr[:len(PREFIX)], PREFIX, ran.stderr)
                self.assertIn("bashwalker", ran.stderr)

    def test_the_re_run_gets_the_words_as_they_are(self) -> None:
        require_bashwalker(self)
        for words, code in (
                (("gh", "pr", "view", "5"), 0),
                (("gh", "pr", "ready", "5"), 2),
                # one word of text; joined into a line, it would be a second command
                (("gh", "pr", "comment", "5", "--body", "x; gh pr merge 5 $(y)"), 0)):
            with self.subTest(words=words):
                ran = self._argv(*words, PDCA_GUARD_PYTHON=sys.executable)
                self.assertEqual(ran.returncode, code, ran.stderr)
                self.assertEqual(ran.stdout.strip() != "", code == 0, "the allow answer")


class ShimEnv(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # The harness root must carry the hook the shim single-sources from.
        hooks = self.tmp / ".claude" / "hooks"
        hooks.mkdir(parents=True)
        shutil.copy2(HOOK, hooks / "builder_guard.py")
        self.cfg = _cfg(self.tmp)
        # A fake "real gh" on PATH: records its argv so the test can tell whether
        # the shim let a call through.
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.marker = self.tmp / "gh-ran.txt"
        fake = self.bin / "gh"
        fake.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" --END-- >> \"{self.marker}\"\n",
                        encoding="utf-8")
        fake.chmod(0o755)
        self._old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{self.bin}{os.pathsep}{self._old_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", self._old_path)

    def _run(self, env: dict, command: str) -> sp.CompletedProcess:
        full = {**os.environ, **env}
        return sp.run(["sh", "-c", command], env=full, capture_output=True, text=True)

    def test_shim_blocks_ready_and_passes_draft_through(self) -> None:
        env = guard.shim_env(self.cfg, {"PDCA_WORKTREE": "x"})
        self.assertIn("PATH", env)
        self.assertTrue(env["PATH"].split(os.pathsep)[0].startswith(tempfile.gettempdir()))

        blocked = self._run(env, "gh pr ready 5")
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("STOP discipline", blocked.stderr)
        self.assertFalse(self.marker.exists(), "blocked call reached the real gh")

        require_bashwalker(self)
        allowed = self._run(env, "gh pr create --draft --title t")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn(["pr", "create", "--draft", "--title", "t"], _calls(self.marker))

    def test_input_env_is_copied_not_mutated(self) -> None:
        base = {"PDCA_WORKTREE": "x"}
        env = guard.shim_env(self.cfg, base)
        self.assertNotIn("PATH", base)
        self.assertEqual(env["PDCA_WORKTREE"], "x")

    def test_missing_hook_or_gh_degrades_to_unchanged_env(self) -> None:
        # No hook file at the root → nothing to guard with.
        bare = _cfg(Path(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, bare.root, ignore_errors=True)
        self.assertEqual(guard.shim_env(bare, {"A": "1"}), {"A": "1"})
        # No gh anywhere on PATH → nothing to guard.
        os.environ["PATH"] = str(self.tmp / "empty-nonexistent")
        try:
            self.assertEqual(guard.shim_env(self.cfg, None), {})
        finally:
            os.environ["PATH"] = f"{self.bin}{os.pathsep}{self._old_path}"

    # Issue #898: the shim asks with the arguments exactly as gh gets them, closes the hook's
    # stdin, and runs gh only on the hook's allow answer.

    def _shim(self, env: dict, command: str, data: str | None = None) -> sp.CompletedProcess:
        """``command`` run by sh with the shim's env: stdin closed, or ``data`` on it, and
        bounded."""
        stdin = {"stdin": sp.DEVNULL} if data is None else {"input": data}
        return sp.run(["sh", "-c", command], env={**os.environ, **env}, capture_output=True,
                      encoding="utf-8", errors="replace", timeout=_BOUND, **stdin)

    def _stand_in(self, body: str) -> None:
        """A Python stand-in that runs ``body``, in the hook's place at the harness root."""
        (self.tmp / ".claude" / "hooks" / "builder_guard.py").write_text(body, encoding="utf-8")

    def test_shim_blocks_a_call_off_the_allow_list(self) -> None:
        require_bashwalker(self)   # without it the guard blocks every gh call: no proof
        env = guard.shim_env(self.cfg, {"PDCA_WORKTREE": "x"})
        token = self._shim(env, "gh auth status -t")   # -t prints the token
        self.assertEqual(token.returncode, 2, token.stderr)
        self.assertIn("STOP discipline", token.stderr)
        self.assertEqual(_calls(self.marker), [])

    def test_shim_judges_the_arguments_as_gh_gets_them(self) -> None:
        """A quoted body is one argument, text and not a command, nor a flag of the comment:
        gh gets it as it is."""
        require_bashwalker(self)
        env = guard.shim_env(self.cfg, {"PDCA_WORKTREE": "x"})
        text = self._shim(env, "gh pr comment 5 --body 'a --yes; gh pr merge 5'")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertEqual(_calls(self.marker),
                         [["pr", "comment", "5", "--body", "a --yes; gh pr merge 5"]])

    def _assert_not_run(self, ran: sp.CompletedProcess) -> None:
        self.assertEqual(ran.returncode, 2, ran.stderr)
        self.assertIn(PREFIX, ran.stderr)
        self.assertEqual(_calls(self.marker), [])

    def test_shim_runs_gh_only_on_the_allow_answer(self) -> None:
        """An exit 0 alone is no allow: a hook that does not know --argv exits 0 and prints
        nothing, and gh must not run on that. The shim says so itself."""
        env = guard.shim_env(self.cfg, {"PDCA_WORKTREE": "x"})
        for name, body in (("exits 0, prints nothing", "raise SystemExit(0)\n"),
                           ("exits 0, prints another line", "print('allow')\n"),
                           ("exits 1", "raise SystemExit(1)\n"),
                           ("exits 2", "raise SystemExit(2)\n")):
            with self.subTest(name):
                self.marker.unlink(missing_ok=True)   # each stand-in on its own record
                self._stand_in(body)
                self._assert_not_run(self._shim(env, "gh pr view 5"))
        with self.subTest("is gone"):
            self.marker.unlink(missing_ok=True)
            (self.tmp / ".claude" / "hooks" / "builder_guard.py").unlink()
            self._assert_not_run(self._shim(env, "gh pr view 5"))

    def test_shim_does_not_run_gh_on_an_answer_from_a_hook_that_fails(self) -> None:
        require_bashwalker(self)
        env = guard.shim_env(self.cfg, {"PDCA_WORKTREE": "x"})
        self.assertEqual(self._shim(env, "gh pr view 5").returncode, 0, "fixture check")
        self.assertEqual(_calls(self.marker), [["pr", "view", "5"]])
        self.marker.unlink()
        answer = sp.run([sys.executable, str(HOOK), "--argv", "gh", "pr", "view", "5"],
                        stdin=sp.DEVNULL, capture_output=True, timeout=_BOUND).stdout
        self._stand_in("import sys\n"
                       f"sys.stdout.buffer.write({answer!r})\nsys.stdout.flush()\n"
                       "raise SystemExit(1)\n")
        self._assert_not_run(self._shim(env, "gh pr view 5"))

    def test_the_hook_gets_a_closed_stdin(self) -> None:
        """A hook that reads stdin gets nothing from the shim, so it never waits on the
        caller's."""
        record = self.tmp / "hook-stdin.txt"
        self._stand_in("import sys\n"
                       f"open({str(record)!r}, 'w', encoding='utf-8').write(sys.stdin.read())\n"
                       "raise SystemExit(2)\n")
        env = guard.shim_env(self.cfg, {"PDCA_WORKTREE": "x"})
        ran = self._shim(env, "gh pr view 5", data="the caller's stdin\n")
        self.assertEqual(ran.returncode, 2, ran.stderr)
        self.assertEqual(record.read_text(encoding="utf-8"), "")
        self.assertEqual(_calls(self.marker), [])


class DoBuildWiring(unittest.TestCase):
    """do_build wraps a non-native-guard command builder with the shim: a fake
    vendor builder that calls `gh pr ready` sees it blocked, while `gh pr create
    --draft` still works — end to end through the real do_build path."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        hooks = self.tmp / ".claude" / "hooks"
        hooks.mkdir(parents=True)
        shutil.copy2(HOOK, hooks / "builder_guard.py")
        self.marker = self.tmp / "gh-ran.txt"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        fake = self.bin / "gh"
        fake.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" --END-- >> \"{self.marker}\"\n",
                        encoding="utf-8")
        fake.chmod(0o755)
        self._old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{self.bin}{os.pathsep}{self._old_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", self._old_path)

    def test_generic_builder_gets_the_shim(self) -> None:
        builder_sh = self.tmp / "builder.sh"
        builder_sh.write_text(
            "#!/bin/sh\n"
            "gh pr ready 5; echo \"ready-rc=$?\" > guard-probe.txt\n"
            "gh pr create --draft; echo \"draft-rc=$?\" >> guard-probe.txt\n"
            # Issue #898: a body is text, passed to gh as ONE argument.
            "gh pr comment 5 --body 'x; gh pr merge 5'\n"
            "echo \"comment-rc=$?\" >> guard-probe.txt\n",
            encoding="utf-8")
        builder_sh.chmod(0o755)
        cfg = _cfg(self.tmp)
        cfg.builder = LeafConfig(mode="command", family="generic", argv=[str(builder_sh)])
        # No worktree: the builder runs in the brief's target checkout, a plain directory
        # outside the instance — never in cfg.root (#1029).
        cfg.worktree = False
        target = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, target, ignore_errors=True)
        cfg.repo_checkouts = {"org/repo": str(target)}
        d = cfg.bundle("GUARD")
        d.mkdir(parents=True)
        (d / "brief.md").write_text("- **Slug:** s\n- **Repo + branch target:** org/repo @ main\n",
                                    encoding="utf-8")
        from pdca_harness import leaves
        leaves.do_build(d, cfg)
        probe = (target / "guard-probe.txt").read_text(encoding="utf-8")
        self.assertIn("ready-rc=2", probe)   # STOP discipline enforced
        calls = _calls(self.marker)
        self.assertNotIn(["pr", "ready"], [argv[:2] for argv in calls])
        require_bashwalker(self)
        self.assertIn("draft-rc=0", probe)   # legitimate draft-PR path intact
        self.assertIn(["pr", "create", "--draft"], calls)
        self.assertIn("comment-rc=0", probe)
        self.assertIn(["pr", "comment", "5", "--body", "x; gh pr merge 5"], calls)


if __name__ == "__main__":
    unittest.main()
