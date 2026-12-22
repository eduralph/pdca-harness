#!/usr/bin/env python3
"""PreToolUse guard for the builder and publisher subagents — enforces the STOP discipline.

The Do beat MAY push to a feature/draft branch and open a DRAFT PR (useful for CI), but no
`gh` call a leaf makes may mark a PR ready, merge it, approve it, change the repository's
settings, secrets, releases or workflows, or print the token that would let it do any of
that another way: those are the human's Check sign-off (docs 01/03 §STOP discipline,
ADR-0004). This is enforced mechanically here rather than asked of the model: scoped to the
builder and publisher subagents via a PreToolUse hook, so the human and the driver's accept
step can still mark PRs ready. It is a backstop against a confused model, not a boundary
against an adversary.

The `gh` allow-list (issue #898). A command is `gh` whatever the path to it, its case or a
trailing ``.exe`` (``/usr/bin/gh``, ``GH``, ``gh.exe``). It passes only as one of these;
anything else that runs `gh` is blocked:

* ``gh pr create`` with ``--draft``, ``-d`` or ``--draft=true`` (a word taken as a flag's value
  does not count), no operand and no flag that ``_PR_CREATE`` below does not list: so not
  ``--recover``, ``--editor``, ``--web`` or ``--help`` (``gh help pr create`` passes);
* ``gh pr comment`` and ``gh issue comment`` with no flag but ``-b``/``--body``,
  ``-F``/``--body-file`` and ``-R``/``--repo``;
* the reads, with any literal flags: ``gh pr view|list|checks|diff|status``,
  ``gh issue view|list|status``, ``gh repo view``, ``gh run view|list|watch``, ``gh search …``,
  ``gh release view|list``, ``gh label list``, ``gh help …``;
* ``gh api`` with no method flag or a GET one, and no ``-f``, ``-F``, ``--field``,
  ``--raw-field``, ``--input`` or ``--verbose`` in any spelling;
* ``gh auth status`` with no flag but ``-h``/``--hostname`` and ``-a``/``--active``
  (``-t``/``--show-token`` prints the token);
* bare ``gh``, ``gh --version`` and ``gh --help``.

Before the verb only ``-R``/``--repo`` and ``--help`` may come. `git` is not judged: what a push
may reach is the host's to decide, through its protected branches.

An expansion (``$VAR``, ``${…}``, ``$(…)``, backticks, a leading ``~``, a glob, an unquoted
brace such as ``{a,b}``, gh's ``{owner}`` too until quoted) blocks a `gh` command, except in the
value of ``--title``/``-t``/``--body``/``-b`` of ``pr create``, ``pr comment`` and ``issue
comment``, a word of its own or after ``=``, when the whole value is one double-quoted string
made only of text, ``$NAME``, ``${NAME}``, ``$(…)`` and backticks: ``"Fixes ${N}, see $URL"``,
``"$(cat <<'EOF' … EOF)"``. That is a short fixed list, not a model of bash's word splitting:
``$MSG`` unquoted, ``a"$MSG"``, ``"${MSG:-hi}"``, ``"${A[0]}"``, ``"${!P}"``, ``"$1"``,
``"$*"``, ``"$@"`` and ``"$((1+2))"`` all block. The commands in ``$(…)`` and backticks are
judged on their own.

How a line is read: through bashwalker (``walk``). Every simple command it reports is judged,
those of a compound line, of a substitution and of a function body alike. The guard looks
through leading assignments and redirections, ``command`` and ``builtin`` (bashwalker's
``command_head``), the wrappers timeout, time, nice, nohup, stdbuf, env, setsid, ionice and
exec with their own options, and a command word given as a path; it walks again the ``-c``
string of sh, bash, dash, zsh and ksh, the words of ``eval`` and the code word of ``trap``.
What it cannot read is blocked when the line names `gh` (holds it as a word, in lower case): a
line bashwalker refuses, as it does one over 8 KiB, or does not trust; a command word or code
made at run time; an option of a wrapper, or a ``--long`` one of a shell, that it does not
know; and any ``alias``, which is never walked. bashwalker 0.2.1 distrusts harmless lines too:
one continued with a backslash, one with a command after ``source``, ``eval`` or ``trap``, one
with arithmetic such as ``((i++))``, and quoted text in which a ``[`` comes before a backtick or
``$(``, as in a Markdown checklist that quotes code. So run `gh` by itself, on one line, and give
such text with ``--body-file`` (``--body-file - <<'EOF'`` reads it from the call itself).

What it does not see (stated limits):

* `gh` started through ``find -exec``, ``xargs``, ``flock -c``, ``env -S``, ``source``/``.``,
  ``mapfile -C``, ``complete -C`` or ``bind -x``, by a shell that reads stdin or a script file,
  by a function or alias of an earlier call, by a script or any other program that runs its
  arguments (``python -c``, ``sudo``, ``watch``, …), by a command word made at run time on a
  line that does not name `gh`, or through a link to it by another name;
* `gh` spelled otherwise (``GH``, or with a backslash or quotes inside it) on a line it cannot
  read, as when a variable hides it, or run with no parser in reach: "names `gh`" is the plain
  lower-case word;
* for the `gh` PATH shim (``--argv``), which judges every `gh` call that finds it, those of the
  first point included: a call that skips its ``PATH`` entry, by an absolute path to the real
  `gh`, ``command -p gh``, ``env -i gh`` or ``PATH=… gh`` (on a claude leaf this hook judges
  those spellings);
* environment variables that change what an allowed call does: ``GH_DEBUG``, ``GH_BROWSER``,
  ``GH_EDITOR``, ``EDITOR``, ``GH_PAGER`` (#1246);
* what an allowed call sets off: a comment reaches a host that merges on a comment command, and
  ``gh api`` GET reads whatever the token can;
* a native crash while the launching Python itself imports bashwalker (#1244).

Protocols, one rule set:

* Claude Code's: the tool call as JSON on stdin; exit 0 to allow, 2 to block (stderr is
  shown to the model). Nothing is written to stdout, which Claude Code reads on an exit 0.
* ``builder_guard.py --command "<command line>"``: the same, the line an argument.
* ``builder_guard.py --argv gh <arg>…`` (vendor-neutral, used by pdca_harness.guard's `gh`
  PATH shim so non-claude leaves get the SAME rules): the words exactly as `gh` gets them,
  judged as they are, with no shell reading. An allow also prints ``pdca-guard: allow`` on
  stdout; the shim runs the real `gh` on that answer only, so a hook that knows no
  ``--argv`` keeps `gh` from running.

Its parser (issue #957, ADR-0024): the guard gives a verdict only in a Python
that imports bashwalker, its exactly pinned shell reader, with ``walk`` and
``ParseRefused``. Started by a Python without it (such as the system
``python3`` the hook registration names), the hook first reads its command, then
re-runs this file once, under the first of these that exists:
``$PDCA_GUARD_PYTHON`` (an absolute path; the driver sets it to its own Python,
and a set value is never passed over), else ``<root>/.venv/bin/python3`` or the
Windows ``<root>/.venv/Scripts/python.exe``, where ``<root>/.claude/hooks/``
holds this file, else the same two under ``$CLAUDE_PROJECT_DIR``. The re-run is
isolated (``-I``), gets the command (or the ``--argv`` words) as JSON on stdin and
has 30 s to answer; its exit code and stderr count only when it reports that it
loaded bashwalker. With no such Python in reach, a command whose text names ``gh``
is blocked, with how to install the parser (``make install``), and any other
command is allowed. No failure ends in an exit other than 0 or 2: Claude Code
reads any other exit as "allow".
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import warnings

_BLOCK_MSG = (
    "Blocked by the builder STOP discipline: the Do beat must not "
    "mark a PR ready or merge it. Push and open a DRAFT PR instead; "
    "the ready-mark happens at human Check sign-off (docs 03 §Do)."
)
_SUBST_MSG = (
    "Blocked by the builder STOP discipline: `gh pr` with command substitution "
    "cannot be statically verified — write the gh arguments literally."
)
_NOT_LISTED_MSG = (
    "Blocked by the builder STOP discipline: this gh command is not on the guard's "
    "allow-list. A leaf may read (gh pr view|list|checks|diff|status, gh issue "
    "view|list|status, gh api with GET and no -f, -F, --input or --verbose, gh auth status "
    "without the token, gh repo view, gh run view|list|watch, gh search, gh release view|list, "
    "gh label list, gh help), comment (gh pr comment, gh issue comment; no flag but -b/--body, "
    "-F/--body-file and -R/--repo) and open a DRAFT PR (gh pr create --draft, with the flags "
    "gh help pr create shows but --web, --editor, --recover and --help). Anything else is the "
    "human's (docs 03 §Do)."
)
_EXPANSION_MSG = (
    "Blocked by the builder STOP discipline: an expansion ($VAR, ${…}, $(…), backticks, ~, a "
    "glob, an unquoted {…}) in a gh command cannot be checked — write the gh arguments "
    "literally, and quote a {owner} placeholder. Only the --title/-t/--body/-b value of gh "
    "pr create, pr comment or issue comment may hold one: the whole value one double-quoted "
    "string, with no expansion but $NAME, ${NAME}, $(…) and backticks. Pass any other text "
    "in a file with --body-file."
)
_UNREADABLE_MSG = (
    "Blocked by the builder STOP discipline: the guard cannot read how this line runs gh "
    "(its parser refused the line, as it does one over 8 KiB; a command word, an option or "
    "the code of sh -c, eval or trap is made at run time; an option of a wrapper or a shell "
    "is not one it knows; or the line uses alias, or a loop or `if` after time or `!`). Run gh "
    "as a plain command, and pass a long text with --body-file."
)
_UNTRUSTED_MSG = (
    "Blocked by the builder STOP discipline: this line names gh, and the guard's parser "
    "does not trust its reading of it ({}). Run gh as a plain command; text that holds "
    "brackets and backticks or $(…), such as a Markdown body, goes in a file passed with "
    "--body-file."
)

# `--argv`'s flag, and the answer it prints on an allow: pdca_harness.guard's shim runs the
# real gh only on exactly this line, so the two must match.
_ARGV = "--argv"
_ALLOW = "pdca-guard: allow"

# The spellings of `gh pr create`'s draft flag that count; any other (`--draft=false`,
# `-d=true`, a bundle such as `-df`) blocks the command.
_DRAFT = ("--draft", "-d", "--draft=true")
# The flags whose value may hold expansions, written alone or with `=`.
_TEXT_FLAGS = ("--title", "-t", "--body", "-b")
# The parameter expansions such a value may hold, each matched whole: `$NAME` and `${NAME}`.
# A short fixed list, not a model of bash's word splitting: `${x:-…}` or `$1`, which bash
# makes one word of too, block. A `$` before a blank is text to bash; the grammar takes it
# and the word after it (`5 $ per run`) for an expansion.
_TEXT_EXPANSION = re.compile(
    rb"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\}|\s[^$]*)")
# For :func:`_unread_substitution`: what starts one, unless escaped, and the grammar's nodes
# that account for it (text bash expands nothing in, the opening of one the grammar read).
_SUBSTITUTION = re.compile(rb"(?<!\\)(?:\\\\)*(?:\$[(\[]|`)")
_ACCOUNTED = ("raw_string", "ansi_c_string", "comment", "$(", "$((", "$[", "`")
# The reads: `gh <verb> <sub-verb>` and any literal words after it.
_READS = {"pr": ("view", "list", "checks", "diff", "status"),
          "issue": ("view", "list", "status"), "repo": ("view",),
          "run": ("view", "list", "watch"), "release": ("view", "list"), "label": ("list",)}
# The `gh pr` sub-verbs whose block keeps its own text (_BLOCK_MSG).
_STOP = ("ready", "merge", "review")


def _flag_table(values: str, booleans: str) -> dict:
    """``name/x`` entries (a long flag, then its shorthand) as {spelling: (name, takes a
    value)}."""
    table = {}
    for entries, takes_value in ((values, True), (booleans, False)):
        for entry in entries.split():
            name, _, short = entry.partition("/")
            table["--" + name] = (name, takes_value)
            if short:
                table["-" + short] = (name, takes_value)
    return table


# The flags of the commands whose flags the allow-list reads: those taking a value, then the
# booleans. `gh api` has all that `gh api --help` lists (gh 2.108.0), the other commands only
# those they may take.
_PR_CREATE = _flag_table(
    "assignee/a attach base/B body/b body-file/F head/H label/l milestone/m project/p repo/R "
    "reviewer/r template/T title/t",
    "draft/d dry-run fill/f fill-first fill-verbose no-maintainer-edit")
_COMMENT = _flag_table("body/b body-file/F repo/R", "")
_API = _flag_table(
    "cache field/F header/H hostname input jq/q method/X preview/p raw-field/f template/t",
    "allow-escape-sequences help include/i paginate silent slurp verbose")
_AUTH_STATUS = _flag_table("hostname/h", "active/a")

# The wrappers looked through: {name: (options taking a value, options taking none, operands
# before the command)}, as coreutils, util-linux and bash spell them. `nice -5` is nice's own.
# bash's `!` is here for the lines whose `!` the grammar leaves a word: `time ! cmd`, `! ! cmd`.
_WRAPPERS = {
    "!": (set(), set(), 0),
    "timeout": ({"-k", "--kill-after", "-s", "--signal"},
                {"--foreground", "--preserve-status", "-v", "--verbose"}, 1),
    "time": ({"-f", "--format", "-o", "--output"},
             {"-a", "--append", "-p", "--portability", "-q", "--quiet", "-v", "--verbose"}, 0),
    "nice": ({"-n", "--adjustment"}, {"-" + digit for digit in "0123456789"}, 0),
    "nohup": (set(), set(), 0),
    "stdbuf": ({"-i", "--input", "-o", "--output", "-e", "--error"}, set(), 0),
    "env": ({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
            {"-", "-i", "--ignore-environment", "-0", "--null", "-v", "--debug"}, 0),
    "setsid": (set(), {"-c", "--ctty", "-f", "--fork", "-w", "--wait"}, 0),
    "ionice": ({"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u",
                "--uid"}, {"-t", "--ignore"}, 0),
    "exec": ({"-a"}, {"-c", "-l"}, 0),
}
_SHELLS = ("sh", "bash", "dash", "zsh", "ksh")
# bash's long options, as `bash --help` lists them: how many words each takes for its value.
_SHELL_LONG = {"--init-file": 1, "--rcfile": 1, **dict.fromkeys(
    ("--debug", "--debugger", "--dump-po-strings", "--dump-strings", "--help", "--login",
     "--noediting", "--noprofile", "--norc", "--posix", "--pretty-print", "--restricted",
     "--verbose", "--version"), 0)}
# The words that open a compound command. One that stands as a command word shows a misreading:
# after `time` and `!` the grammar takes `for i in …; do …; done` for simple commands.
_COMPOUND = ("if", "while", "until", "for", "select")
# How deep a `-c` string, `eval` or `trap` is read inside another; a deeper one is not read.
_MAX_DEPTH = 8

# With no Python in reach that has the parser, a command whose text names `gh` as a
# word is blocked with this message, and any other command is allowed.
_GH_WORD = re.compile(r"\bgh\b")
_NO_PARSER_MSG = (
    "Blocked by the builder STOP discipline: this `gh` command cannot be checked, because "
    "no Python the guard can reach has its parser, bashwalker. Install it into the "
    "instance's environment: run `make install` in the instance root (`scripts/install.ps1` "
    "on Windows). Or set PDCA_GUARD_PYTHON to the absolute path of a Python that has "
    "bashwalker==0.2.1 in its own site-packages: the guard runs that Python isolated (-I), "
    "so it reads no user site-packages and no PYTHONPATH."
)
# The re-run: its flag, its bound in seconds (below Claude Code's 60 s hook timeout), and
# the line it prints on stdout once bashwalker is loaded. A program that is not this file
# in a Python with bashwalker (say PDCA_GUARD_PYTHON=/bin/true) never prints that line,
# so its exit code is not a verdict.
_CHILD = "--child"
_CHILD_TIMEOUT = 30
_LOADED = b"pdca-guard: bashwalker loaded"
_HOOK = os.path.abspath(__file__)


def _pflag(args: list, table: dict) -> list:
    """How gh's flag library (pflag) reads ``args`` against ``table``: a list of
    (name, flag word, value, value word) per flag and (None, word, None, None) per operand,
    the value word being the flag word itself for an attached value. A flag that is not in
    ``table``, or lacks its value, has the name "" and no value; the words after it are read
    all the same."""
    out = []
    i = 0
    while i < len(args):
        word, text = args[i], args[i].text
        i += 1
        if text == "--":
            out.extend((None, rest, None, None) for rest in args[i:])
            break
        if text[:1] != "-" or text == "-":
            out.append((None, word, None, None))
            continue
        if text[:2] == "--":
            flag, eq, value = text.partition("=")
            name, takes_value = table.get(flag, ("", False))
            if eq:
                out.append((name, word, value, word))
            elif not takes_value:
                out.append((name, word, None, None))
            elif i == len(args):
                out.append(("", word, None, None))
            else:
                out.append((name, word, args[i].text, args[i]))
                i += 1
            continue
        for k in range(1, len(text)):   # a bundle of shorthands
            name, takes_value = table.get("-" + text[k], ("", False))
            rest = text[k + 1:]
            if len(rest) > 1 and rest[0] == "=":
                out.append((name, word, rest[1:], word))
                break
            if not takes_value:
                out.append((name, word, None, None))
                continue
            if rest:
                out.append((name, word, rest, word))
            elif i == len(args):
                out.append(("", word, None, None))
            else:
                out.append((name, word, args[i].text, args[i]))
                i += 1
            break
    return out


def _text_value(flag, holder) -> bool:
    """Whether ``holder``, the word that gives ``flag`` its --title or --body value, may hold
    expansions: the word after a --title/-t/--body/-b written alone, or the rest of the flag's
    own word after a literal ``<flag>=``, and as written one double-quoted string made only of
    text, `$NAME`, `${NAME}`, `$(…)` and backticks, so one word whatever they give. That is one
    trusted ``string`` node of bashwalker's grammar, holding nothing else. (A word's own parts
    cannot tell: they give up on a here-doc inside ``$(…)``.)"""
    import bashwalker
    name, source = flag.text, holder.source
    if holder is flag:
        name, _, source = source.partition("=")
    if name not in _TEXT_FLAGS:
        return False
    data = source.encode("utf-8", "surrogatepass")
    tree = bashwalker.parse_source(data)
    if bashwalker.untrusted_features(tree, data):
        return False
    node = tree.root_node
    for kind in ("command", "command_name", "string"):
        if node.named_child_count != 1 or node.named_children[0].type != kind:
            return False
        node = node.named_children[0]
    if node.start_byte != 0 or node.end_byte != len(data):
        return False
    for part in node.named_children:
        if part.type in ("simple_expansion", "expansion"):
            # From its `$` on: the opening token takes in the blanks before it (`"$A $B"`).
            opening = part.children[0]
            if not _TEXT_EXPANSION.fullmatch(data, opening.end_byte - len(opening.type),
                                             part.end_byte):
                return False
        elif part.type not in ("string_content", "command_substitution"):
            return False
    return True


def _expansions(command: str, args: list, read: list) -> str:
    """The block for an expansion in ``args``, a gh call's words, but for a title or body
    :func:`_text_value` passes. Which words give one is ``read``'s to say (how pflag reads a
    `pr create` or a comment). A refused one gets the general text, which names --body-file;
    #957's own text is for a command substitution elsewhere in a `gh pr` call."""
    values = {id(holder): flag for name, flag, _value, holder in read if name in ("title", "body")}
    elsewhere = []
    for word in args:
        if word.literal:
            continue
        flag = values.get(id(word))
        if flag is None:
            elsewhere.append(word.source)
        elif not _text_value(flag, word):
            return _EXPANSION_MSG
    if command.startswith("pr ") and re.search(r"`|\$\((?!\()", " ".join(elsewhere)):
        return _SUBST_MSG
    return _EXPANSION_MSG if elsewhere else ""


def _pr_create(read: list) -> str:
    """`gh pr create` passes as a draft only: `--draft`, `-d` or `--draft=true` (and no other
    spelling of it), no operand, no flag off its list."""
    draft = False
    for name, flag, _value, _holder in read:
        if not name or (name == "draft" and flag.text not in _DRAFT):
            return _NOT_LISTED_MSG
        draft = draft or name == "draft"
    return "" if draft else _NOT_LISTED_MSG


def _api(args: list) -> str:
    """`gh api` passes as a GET only: no method but GET, no field, input or verbose flag."""
    for name, _flag, value, _holder in _pflag(args, _API):
        if name in ("", "field", "raw-field", "input", "verbose") or (
                name == "method" and value.upper() != "GET"):
            return _NOT_LISTED_MSG
    return ""


def _auth_status(args: list) -> str:
    """`gh auth status` passes with -h/--hostname and -a/--active only: no token shown."""
    for name, _flag, value, _holder in _pflag(args, _AUTH_STATUS):
        if not name or (name == "active" and value not in (None, "true", "false")):
            return _NOT_LISTED_MSG
    return ""


def _gh(args: list) -> str:
    """The block reason for a gh call given these arguments (bashwalker Words), or ""."""
    texts = [word.text for word in args]
    if texts in ([], ["--version"], ["--help"]) and all(word.literal for word in args):
        return ""
    i = 0
    while i < len(args) and texts[i][:1] == "-":   # gh reads these as the command's own flags
        if texts[i] in ("-R", "--repo") and i + 1 < len(args):
            i += 2
        elif texts[i] == "--help" or texts[i].startswith("--repo="):
            i += 1
        else:
            return _NOT_LISTED_MSG
    verb, sub = (texts[i:i + 2] + ["", ""])[:2]
    command, tail, read = f"{verb} {sub}", args[i + 2:], []
    if verb in ("help", "search") or sub in _READS.get(verb, ()):
        reason = ""
    elif verb == "api":
        command, reason = verb, _api(args[i + 1:])
    elif command == "auth status":
        reason = _auth_status(tail)
    elif command == "pr create":
        read = _pflag(tail, _PR_CREATE)
        reason = _pr_create(read)
    elif command in ("pr comment", "issue comment"):
        read = _pflag(tail, _COMMENT)
        reason = _NOT_LISTED_MSG if any(name == "" for name, *_ in read) else ""
    else:
        return _BLOCK_MSG if verb == "pr" and sub in _STOP else _NOT_LISTED_MSG
    return _expansions(command, args, read) or reason


def _unreadable(names_gh: bool) -> str:
    """The block for what the guard cannot read: only on a line that names gh."""
    return _UNREADABLE_MSG if names_gh else ""


def _after_options(name: str, args: list):
    """The words from the command wrapper ``name`` runs on: its options, the operands before
    the command (timeout's duration) and the assignments after `env`, `time` and `!` passed
    over. None when an option cannot be read, or a word before the command is not literal (bash
    may make it an option, or several words)."""
    values, flags, operands = _WRAPPERS[name]
    i = 0
    while i < len(args):
        text = args[i].text
        if text[:1] != "-" or (text == "-" and text not in flags):
            break
        if text == "--":
            i += 1
            break
        if text in flags or text in values:
            i += 2 if text in values else 1
            continue
        if text[:2] == "--":
            if text.partition("=")[0] not in values | flags:
                return None
            i += 1
            continue
        for k in range(1, len(text)):   # a bundle: an option taking a value takes the rest
            if "-" + text[k] in values:
                i += 1 if k + 1 < len(text) else 2
                break
            if "-" + text[k] not in flags:
                return None
        else:
            i += 1
    i += operands
    if name in ("env", "time", "!"):
        while i < len(args) and "=" in args[i].text:
            i += 1
    return args[i:] if all(word.literal for word in args[:i]) else None


def _code(name: str, args: list):
    """The words ``name`` runs as shell code: the arguments of `eval`, the first one of `trap`,
    the -c string of a shell ([] for one that reads a script file or stdin). None when an
    option cannot be read, or a word up to the string is not literal."""
    if name in ("eval", "trap"):
        code = args[1:] if args[:1] and args[0].text == "--" else args
        return code if name == "eval" else code[:1]
    i, string = 0, False
    while i < len(args):
        text = args[i].text
        if text[:1] not in ("-", "+"):
            break
        i += 1
        if text in ("-", "--"):
            break
        if text[:2] == "--":
            if text not in _SHELL_LONG:
                return None
            i += _SHELL_LONG[text]
            continue
        if "-" + text in _SHELL_LONG or (name in ("zsh", "ksh") and re.search("O|o.", text)):
            return None   # bash's `-login`, zsh's `-opipefail` and `-O`: not the letters below
        string = string or "c" in text   # bash and dash take `+c` for `-c`
        i += text.count("o") + text.count("O")   # -o, +o, -O and +O take a word each
    if not all(word.literal for word in args[:i + 1]):
        return None
    return args[i:i + 1] if string else []


def _head(words: list, reserved: bool):
    """Where the word that runs is in ``words``, ``command`` and ``builtin`` (and bash's
    reserved ``time``, when ``reserved``) looked through by bashwalker's command_head; None
    when nothing runs."""
    import bashwalker
    head = bashwalker.command_head(bashwalker.Invocation(
        kind="command", words=tuple(words), assignments=(), redirects=(),
        stdin=bashwalker.Stdin("unknown"), in_function=False, time_reserved=reserved))
    return None if head is None else next(k for k, word in enumerate(words) if word is head)


def _judge(words: list, reserved: bool, names_gh: bool, depth: int) -> str:
    """The block reason for one simple command, given its words (bashwalker Words), or ""."""
    at = _head(words, reserved)
    if at is None:
        return ""
    if not words[at].literal:
        return _unreadable(names_gh)
    # Lower-cased and without `.exe`: how macOS and Windows find a program.
    name, args = os.path.basename(words[at].text).lower(), words[at + 1:]
    name = name[:-len(".exe")] if name.endswith(".exe") else name
    if name == "gh":
        return _gh(args)
    if name in _WRAPPERS:
        rest = _after_options(name, args)
        return _unreadable(names_gh) if rest is None else _judge(rest, False, names_gh, depth)
    if name in ("eval", "trap") or name in _SHELLS:
        code = _code(name, args)
        if code is None or not all(word.literal for word in code):
            return _unreadable(names_gh)
        return _read(" ".join(word.text for word in code), names_gh, depth + 1)
    # `alias` is never walked: `alias g=gh` would read as bare `gh`, which passes, and
    # `g pr merge 5` could follow.
    return _unreadable(names_gh) if name == "alias" or name in _COMPOUND else ""


def _with_dashes(line: str) -> str:
    """``line`` with `'-'`, the same word to bash, for each `-` that bashwalker 0.2.1 leaves out
    of a command's words: one before a here-doc or a numbered redirect, as in
    `--body-file - <<'EOF'`. Its tree has no node for it but the statement around it."""
    import bashwalker
    data = line.encode("utf-8", "surrogatepass")
    root = bashwalker.parse_source(data).root_node
    for dash in reversed(list(re.finditer(rb"(?<!\S)-", data))):
        if root.descendant_for_byte_range(*dash.span()).type in (
                "redirected_statement", "heredoc_redirect", "<<"):
            data = data[:dash.start()] + b"'-'" + data[dash.end():]
    return data.decode("utf-8", "surrogatepass")


def _unread_substitution(line: str) -> tuple:
    """A reason not to trust ``line`` that bashwalker 0.2.1 does not give, or (): bash runs a
    substitution its grammar takes for text, so that no command is reported for it. Seen in
    `"$ $(cmd)"`, in `${X#$(cmd)}` and for one that starts an indented line of a here-doc; so
    each `$(`, `$[` and backtick bash acts on has to be the opening of one the grammar read."""
    import bashwalker
    data = line.encode("utf-8", "surrogatepass")
    rest, nodes = bytearray(data), [bashwalker.parse_source(data).root_node]
    for node in nodes:   # grows as it is read
        nodes.extend(node.children)
        if node.type in _ACCOUNTED or (node.type == "heredoc_body" and any(
                child.type == "heredoc_start" and child.text[:1] in (b"'", b'"')
                for child in node.parent.children)):
            rest[node.start_byte:node.end_byte] = bytes(node.end_byte - node.start_byte)
    return ("a substitution read as text",) if _SUBSTITUTION.search(rest) else ()


def _read(line: str, names_gh: bool, depth: int) -> str:
    """The block reason for a command line, read by bashwalker, or ""."""
    import bashwalker
    names_gh = names_gh or bool(_GH_WORD.search(line))
    if depth > _MAX_DEPTH:
        return _unreadable(names_gh)
    try:
        walked = bashwalker.walk(line)   # before any other parse: it refuses a line over 8 KiB
        whole = _with_dashes(line)
        if whole != line:
            line, walked = whole, bashwalker.walk(whole)
        # Its words as bash reads them count too: `g\h`.
        names_gh = names_gh or any(_GH_WORD.search(word.text) for invocation in walked.invocations
                                   for word in invocation.words)
        untrusted = names_gh and (walked.untrusted or _unread_substitution(line))
    except bashwalker.ParseRefused:
        return _unreadable(names_gh)
    if untrusted:
        return _UNTRUSTED_MSG.format("; ".join(untrusted))
    for invocation in walked.invocations:
        reason = _judge(list(invocation.words), invocation.time_reserved, names_gh, depth)
        if reason:
            return reason
    return ""


def block_reason(command) -> str:
    """The STOP-discipline violation in ``command``, or "" if it passes: a command line (a
    str), read by bashwalker, or the words of ``--argv`` (a list), judged as they are."""
    if isinstance(command, str):
        return _read(command, False, 0)
    import bashwalker
    return _judge([bashwalker.Word(text=t, literal=True, source=t) for t in command], False,
                  True, 0)


def _verdict(command, child: bool = False) -> int:
    reason = block_reason(command)
    if reason:
        if child:
            # UTF-8, with no newline translation: the parent decodes it and writes it to its
            # own stderr, so the text reads exactly as it would had the parent judged.
            sys.stderr.buffer.write(reason.encode("utf-8") + b"\n")
            sys.stderr.buffer.flush()
        else:
            print(reason, file=sys.stderr)
        return 2
    return 0


def _no_parser(command, why: str) -> int:
    """The verdict without the parser: 2 for a command whose text names ``gh``, else 0."""
    if not _GH_WORD.search(command if isinstance(command, str) else " ".join(command)):
        return 0
    try:
        print(f"{_NO_PARSER_MSG}\n{why}", file=sys.stderr)
    except Exception:
        pass  # the block stands even when it cannot be explained
    return 2


def _parser_problem() -> str:
    """Why this Python cannot use bashwalker, or "" when it can."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # no import warning on stderr, none raised
            import bashwalker
        missing = [name for name in ("walk", "ParseRefused") if not hasattr(bashwalker, name)]
    except BaseException as exc:  # an ImportError, an OSError from tree-sitter, anything
        return f"importing bashwalker raised {type(exc).__name__}: {exc}"
    return f"bashwalker has no {' or '.join(missing)}" if missing else ""


def _venv_python() -> str:
    """The Python of the first instance environment that exists, or "". ``os.path.exists``
    follows links, so a dangling one (its system Python upgraded away) is passed over."""
    roots = [os.path.dirname(os.path.dirname(os.path.dirname(_HOOK)))]
    project = os.environ.get("CLAUDE_PROJECT_DIR", "")
    if project:
        roots.append(project)
    for root in roots:
        for python in (os.path.join(root, ".venv", "bin", "python3"),
                       os.path.join(root, ".venv", "Scripts", "python.exe")):
            if os.path.exists(python):
                return python
    return ""


def _rerun(command, problem: str) -> int:
    """``command`` judged by this file re-run once in a Python that has the parser (see the
    module docstring), or :func:`_no_parser`'s verdict when there is none."""
    tried = f"{sys.executable} cannot use bashwalker ({problem})"
    python = os.environ.get("PDCA_GUARD_PYTHON", "")
    if python and not os.path.isabs(python):
        return _no_parser(command, f"{tried}, and PDCA_GUARD_PYTHON must be an absolute path, "
                                   f"not {python!r}.")
    python = python or _venv_python()
    if not python:
        return _no_parser(command, f"{tried}, PDCA_GUARD_PYTHON is not set, and neither the "
                                   "instance root nor $CLAUDE_PROJECT_DIR has a .venv.")
    # The command as this process read it, as ASCII JSON: what the re-run judges does not
    # depend on how either Python decodes its stdin or its arguments.
    request = ({"tool_input": {"command": command}} if isinstance(command, str)
               else {"argv": command})
    payload = json.dumps(request).encode("ascii")
    try:
        child = subprocess.Popen([python, "-I", _HOOK, _CHILD], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except Exception as exc:  # not there, not executable, …
        return _no_parser(command, f"{tried}, and {python} could not be started: {exc}.")
    try:
        out, err = child.communicate(payload, timeout=_CHILD_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            child.kill()  # not waited for: a process it started may keep its pipes open
        except Exception:
            pass
        return _no_parser(command, f"{tried}, and {python} gave no answer within "
                                   f"{_CHILD_TIMEOUT} s.")
    if child.returncode in (0, 2) and _LOADED in out.splitlines():
        if err:
            sys.stderr.write(err.decode("utf-8", "replace"))
        return child.returncode
    return _no_parser(command, f"{tried}, and neither can {python} "
                               f"(it exited {child.returncode}).")


def _command(argv: list[str], child: bool):
    """What to judge: the command line (a str), the words after ``--argv`` (a list), or ""
    when there is none."""
    if argv[:1] == ["--command"]:
        # Vendor-neutral CLI mode: the command line is an argument, no JSON envelope.
        return argv[1] if len(argv) > 1 else ""
    if argv[:1] == [_ARGV]:
        # The gh PATH shim's mode (pdca_harness.guard): the words as gh gets them.
        return argv[1:]
    try:
        # A re-run reads the ASCII JSON _rerun writes; Claude Code's call is read as ever.
        data = json.loads(sys.stdin.buffer.read().decode("ascii")) if child \
            else json.load(sys.stdin)
    except Exception:
        return ""  # not a parseable tool call — let other layers decide
    # Nor is JSON that parses but is not a tool call: not an object, a `tool_input`
    # that is not an object, a `command` that is not a string.
    if not isinstance(data, dict):
        return ""
    if child and "argv" in data:   # an --argv judgement _rerun hands on
        words = data["argv"]
        return words if isinstance(words, list) and all(isinstance(w, str) for w in words) \
            else ""
    tool_input = data.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return ""
    command = tool_input.get("command", "")
    return command if isinstance(command, str) else ""


def main() -> int:
    """0 to allow, 2 to block; never anything else, whatever fails."""
    command = ""
    try:
        argv = sys.argv[1:]
        child = argv[:1] == [_CHILD]
        command = _command(argv, child)
        if not command:
            return 0
        problem = _parser_problem()
        if not problem:
            if child:
                sys.stdout.buffer.write(_LOADED + b"\n")
                sys.stdout.buffer.flush()
            code = _verdict(command, child)
        elif child:  # a re-run never re-runs
            return _no_parser(command, f"{sys.executable} cannot use bashwalker ({problem}).")
        else:
            code = _rerun(command, problem)
        if code == 0 and argv[:1] == [_ARGV]:
            # The allow answer, in --argv mode only: Claude Code reads a hook's stdout.
            sys.stdout.write(_ALLOW + "\n")
        return code
    except BaseException as exc:
        # Judged as with no parser, so no failure turns a `gh` command into an allow. With
        # no command read yet there is nothing to judge, as for input that does not parse.
        return _no_parser(command, f"The guard failed: {type(exc).__name__}.")


def _exit(code: int) -> None:
    """Exit with ``code``. The streams are flushed here first, with any failure ignored:
    a flush that fails at interpreter shutdown would make the exit status 120."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except BaseException:
            pass
    os._exit(code)


if __name__ == "__main__":
    _exit(main())
