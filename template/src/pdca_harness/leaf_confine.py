"""The Check leaves' confinement: the sandbox policy the reviewer, advisory and
plan-advisory leaves run under (#505 §1; out of ``leaves`` since #1196).

Each of those leaves runs in a temp sandbox cwd that holds only its inputs. This module
decides what that sandbox is seeded with and how the leaf is spawned into it:

* what the leaf reads beside its inputs: the project's agent definitions
  (:func:`_seed_sandbox_agents`) and the round's gate logs (:func:`_seed_sandbox_gate_logs`);
* the read-denies on credentials (:func:`_deny_credentials`) and the operator's own denies
  carried over from their user settings (:func:`_carry_operator_denies`);
* whether the harness can confine the leaf at all (:func:`_check_leaf_confinement`,
  :func:`_unconfinable_argv`, :func:`_unconfinable_env`) and the argv it then runs with
  (:func:`_sandbox_argv`), or whether a recorded reason accepts running it without
  (:func:`_posture_reason`, #982);
* the policy a codex leaf runs under instead, on its argv, and the proof that codex puts it in
  force, taken before each spawn (:class:`_CodexPolicy`, #981);
* the seeded ``.claude/settings.json`` (:func:`_seed_sandbox_settings`,
  :func:`_seed_plan_sandbox_settings`).

The dependency runs one way: ``leaves`` imports every name defined here, so each
``leaves.<name>`` a caller read before the move still resolves, and this module never
imports ``leaves``. The runner-side glue that files a leaf the harness refused to spawn
(``leaves._confine_and_seed``) stays in ``leaves`` with the runners.

A test that patches a name a function here calls patches it on THIS module
(``mock.patch("pdca_harness.leaf_confine.<name>", …)``): the binding ``leaves`` imports is
a second reference that no call from this module reads.
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

from . import families
from . import progress
from . import state
from .config import Config, LeafConfig
from .do_safety import _link_state, _plain


def _seed_sandbox_agents(cfg: Config, sandbox: Path) -> None:
    """Copy the project's ``.claude/agents`` into the sandbox so a leaf running there can
    resolve ``--agent <name>`` (issue #161).

    Claude Code (>= 2.1.x) discovers project subagents by walking **up from the subprocess
    cwd**. The reviewer/advisory leaves run in a temp sandbox cwd (the independence
    contract below), which has no ``.claude/agents`` above it — so ``--agent reviewer``
    fails and the review degrades to a §6 placeholder. Seeding the agent *definitions* into
    the sandbox makes them resolvable while **preserving independence**: only the role
    prompts are copied (never ``build-notes.md``), and the sandbox cwd + each agent's own
    ``tools:`` still gate which files the leaf can read. **Best-effort**: a missing agents
    dir, or a copy error (a dangling symlink / unreadable file under ``.claude/agents``),
    degrades to a no-op — an unresolved ``--agent`` is then handled by the leaf's own
    failure path (a §6 placeholder), never an aborted Check (issue #161 review).
    """
    src = cfg.root / ".claude" / "agents"
    if not src.is_dir():
        return
    try:
        # ignore_dangling_symlinks: a broken link doesn't stop the good agents seeding; the
        # try/except: any other copy error degrades to a no-op rather than aborting Check.
        shutil.copytree(src, sandbox / ".claude" / "agents",
                        dirs_exist_ok=True, ignore_dangling_symlinks=True)
    except (shutil.Error, OSError) as exc:
        print(f"leaves: could not seed sandbox agents from {src} ({exc}); "
              "`--agent` may not resolve", file=sys.stderr)


def _seed_sandbox_gate_logs(d: Path, sandbox: Path) -> None:
    """Copy the round's ``gate-logs/`` into the sandbox so every path a frozen
    ``check-gates.json`` row references resolves from the leaf's cwd (issue #403).

    Since #370/#415 each gate row carries ``row["log"] = "gate-logs/<rule_id>.log"``
    (``gates.py:544``) — the full captured output plus a header naming ``cmd``, ``cwd``
    and ``PDCA_WORKTREE`` (``gates.py:576-593``) — and #370's promise is that "the
    verdict's whole basis … must be reconstructable from bundle files alone"
    (``gates.py:535-537``). The reviewer/advisory leaves run in a temp sandbox cwd
    seeded from :data:`REVIEWER_INPUTS`, a list of **file names**, so the directory was
    left behind and the one artifact that lets a leaf adjudicate a row it cannot re-run
    (the wrappers are instance-root/``$PDCA_WORKTREE``-scoped, not runnable from
    ``$PDCA_TARGET``) was referenced by a path that did not resolve.

    Independence is untouched: a gate log is the *gate's* own output, never the
    builder's rationale — ``build-notes.md`` stays out of the sandbox.

    **Best-effort**, mirroring :func:`_seed_sandbox_agents`: no ``gate-logs/`` (a stub
    gate run, an older bundle) or a copy error degrades to a no-op with a stderr note —
    the leaf then behaves exactly as it did before this seed existed. An OSError must
    never abort Check.
    """
    src = d / state.GATE_LOGS_DIR
    if not src.is_dir():
        return
    try:
        shutil.copytree(src, sandbox / state.GATE_LOGS_DIR,
                        dirs_exist_ok=True, ignore_dangling_symlinks=True)
    except (shutil.Error, OSError) as exc:
        print(f"leaves: could not seed sandbox gate evidence from {src} ({exc}); "
              f"`{state.GATE_LOGS_DIR}/` paths in check-gates.json will not resolve",
              file=sys.stderr)


# The ONLY `sandbox.network` keys the driver will carry into a leaf's temp cwd, each with the
# value shape that counts as a real grant (issues #261, #277). An allow-list, not a copy: a
# key absent from here — above all `sandbox.excludedCommands`, which makes a command bypass
# the sandbox entirely — is never seeded, however an instance configures it. A grant whose
# value fails its filter (an empty domain list, a non-boolean) seeds nothing, which is how a
# knob ships documented-but-OFF.
_SEEDED_NETWORK_KEYS = {
    "allowLocalBinding": lambda v: isinstance(v, bool),                    # #261 loopback bind
    "allowedDomains": lambda v: isinstance(v, list) and bool(v),           # #277 e.g. github
    "deniedDomains": lambda v: isinstance(v, list) and bool(v),            # its counterpart
}

# The operator's credential locations every seeded sandbox policy DENIES reading (#935). The
# Check reviewer re-runs the bundle's patch and tests on the workflow host, and the vendor
# sandbox confines WRITES, not reads: without these a test could read the host's tokens and
# send them to any host in `allowedDomains`. A NAMED MINIMUM, not the invariant — a credential
# location missing here is a hole in "the re-run holds no operator credential" (docs 05), and
# the fix is to add it. Each is (path under a home, is a directory); a directory is denied whole.
#
# `~/.gitconfig` is deliberately NOT listed: git treats an existing but unreadable global config
# as FATAL, which would break the re-run's own `git stash`. The tokens live in the credential
# files below, not there. Nor, for the same reason, are Maven's `~/.m2/settings.xml` and
# `settings-security.xml`, Gradle's `gradle.properties` and Composer's `auth.json`: each tool
# reads its file at every start and stops when it cannot, so denying one breaks every re-run
# that builds with that tool. Nor Hugging Face's `token` file (`~/.cache/huggingface/token`)
# and Vault's `~/.vault-token`: with the variable that would stand in for each unset below
# (`HF_TOKEN`, `VAULT_TOKEN`), the tool reads its file at every call, and an unreadable one is
# an error to it, not an absent token. A token kept in one of these files stays readable — a
# known gap (docs 05).
#
# The CLI's own config dir is not here either: it is denied its own way
# (:data:`_CLAUDE_CONFIG_ENTRIES`) — whole to the leaf's commands, entry by entry to its Read
# tool, which must still open the oversized outputs the CLI saves for it under that dir.
_CREDENTIAL_HOME_PATHS = (
    (".claude.json", False),
    (".codex", True),
    (".gemini", True),
    (".config/gh", True),
    (".config/glab-cli", True),
    (".ssh", True),
    (".git-credentials", False), (".config/git/credentials", False),
    (".netrc", False),
    (".aws", True),
    (".kube", True),
    (".docker/config.json", False), (".dockercfg", False),
    (".config/containers/auth.json", False),
    (".npmrc", False),
    (".cargo/credentials.toml", False), (".cargo/credentials", False),
    (".pypirc", False),
    (".gem/credentials", False), (".local/share/gem/credentials", False),
    (".cache/huggingface/stored_tokens", False),
    (".terraform.d/credentials.tfrc.json", False), (".terraformrc", False),
    (".config/gcloud", True),
    (".azure", True),
)
# Locations a variable NAMES, denied BESIDE the default one: (variable, path under it, is a
# directory). Only when the variable is set and non-empty — an unset one names nothing. Paths
# that do not exist are still denied: a file created later must not be readable either. A
# value holding `~` or a `$VAR` is denied as written AND as expanded (:func:`_as_named`). Two
# kinds belong here: a variable that MOVES a listed default (`$NETRC` for `~/.netrc`,
# `$AWS_CONFIG_FILE` for the other file in `~/.aws` — static keys are read from it too,
# `$XDG_DATA_HOME` / `$XDG_CACHE_HOME` for the `~/.local/share` / `~/.cache` ones), and one
# that names a credential file wherever it sits (`$GOOGLE_APPLICATION_CREDENTIALS`, a
# service-account key; `$AWS_WEB_IDENTITY_TOKEN_FILE`, a token; `$REGISTRY_AUTH_FILE`, a
# container-registry login; `$TF_CLI_CONFIG_FILE`, whose `credentials` blocks hold tokens).
# The containers tools (podman, buildah, skopeo) keep that login under `$XDG_RUNTIME_DIR` by
# default, and read `$XDG_CONFIG_HOME` / `~/.config` and the Docker files after it
# (containers-auth.json(5)).
_CREDENTIAL_ENV_PATHS = (
    ("CODEX_HOME", "", True),
    ("GH_CONFIG_DIR", "", True),
    ("XDG_CONFIG_HOME", "gh", True),
    ("GLAB_CONFIG_DIR", "", True),
    ("XDG_CONFIG_HOME", "glab-cli", True),
    ("XDG_CONFIG_HOME", "git/credentials", False),
    ("NETRC", "", False),
    ("AWS_SHARED_CREDENTIALS_FILE", "", False),
    ("AWS_CONFIG_FILE", "", False),
    ("AWS_WEB_IDENTITY_TOKEN_FILE", "", False),
    ("AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE", "", False),
    ("DOCKER_CONFIG", "config.json", False),
    ("REGISTRY_AUTH_FILE", "", False),
    ("XDG_RUNTIME_DIR", "containers/auth.json", False),
    ("XDG_CONFIG_HOME", "containers/auth.json", False),
    ("NPM_CONFIG_USERCONFIG", "", False),
    ("CARGO_HOME", "credentials.toml", False),
    ("CARGO_HOME", "credentials", False),
    ("XDG_DATA_HOME", "gem/credentials", False),
    ("HF_HOME", "stored_tokens", False),
    ("XDG_CACHE_HOME", "huggingface/stored_tokens", False),
    ("TF_CLI_CONFIG_FILE", "", False),
    ("XDG_CONFIG_HOME", "gcloud", True),
    ("CLOUDSDK_CONFIG", "", True),
    ("GOOGLE_APPLICATION_CREDENTIALS", "", False),
    ("AZURE_CONFIG_DIR", "", True),
    ("AZURE_CLIENT_CERTIFICATE_PATH", "", False),
    ("AZURE_FEDERATED_TOKEN_FILE", "", False),
)
# …and `$KUBECONFIG`, which is a LIST of files (`os.pathsep`-separated): each one is denied.
_KUBECONFIG_VAR = "KUBECONFIG"
# …and the containers tools' per-user logins under /run, named by uid, denied WHATEVER the
# harness's own environment says: `/run/user/<uid>` is where a desktop session's
# `$XDG_RUNTIME_DIR` points (`podman login` writes there), and a flow started from cron, a
# systemd service or a plain ssh session may have no `$XDG_RUNTIME_DIR` to name it by; and
# `/run/containers/<uid>` is the tools' default when it is unset — always so for root (a CI
# job running as root, say).
_CONTAINERS_UID_AUTH = ("/run/user/{uid}/containers/auth.json",
                        "/run/containers/{uid}/auth.json")
# Credential variables the leaf inherits from the operator (`_invoke` spawns with
# `{**os.environ, **env}`), UNSET for the leaf's sandboxed commands. The leaf PROCESS keeps
# them — its own auth is read there — so this moves nobody's auth. A named minimum too.
# A family of names (`CARGO_REGISTRIES_<NAME>_TOKEN`, `TF_TOKEN_<host>`) cannot be listed here.
_DENIED_ENV_VARS = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY",
    "CODEX_API_KEY", "CODEX_ACCESS_TOKEN",
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN", "AWS_CONTAINER_AUTHORIZATION_TOKEN", "NPM_TOKEN",
    "CARGO_REGISTRY_TOKEN", "DOCKER_AUTH_CONFIG", "SSH_AUTH_SOCK", "GH_TOKEN", "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "ACTIONS_RUNTIME_TOKEN", "GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN", "GL_TOKEN", "CI_JOB_TOKEN",
    "TWINE_PASSWORD", "GEM_HOST_API_KEY", "COMPOSER_AUTH", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN",
    "VAULT_TOKEN", "AZURE_CLIENT_SECRET", "AZURE_CLIENT_CERTIFICATE_PASSWORD", "AZURE_PASSWORD",
)
# The model's own Read tool must not read another process's environment either. Written to
# `permissions.deny` only, never to `denyRead`. That does not keep it from the leaf's commands:
# Claude Code merges `Read(...)` deny rules into the sandbox's own read deny (its `denyRead`
# schema, 2.1.322 to 2.1.325: "Merged with paths from Read(...) deny permission rules"), so
# the commands may be denied `/proc` too. Whether they still run then — a toolchain that finds
# itself through `/proc/self/exe` — is not settled offline.
_PROC_READ_DENY = "Read(//proc/**)"
# The Claude Code config dir — `~/.claude`, or `$CLAUDE_CONFIG_DIR`. It holds the CLI's login
# (`.credentials.json`), its settings and every session's transcript, and ALSO the oversized
# tool outputs the CLI saves for the leaf's own session
# (`projects/<project>/<session>/tool-results/`), which the model is meant to open with its
# Read tool. The Read tool checks the deny rules BEFORE its own "tool result files are allowed
# for reading" (Claude Code 2.1.322), so a deny of the whole dir refuses the leaf its own saved
# outputs (#916 round 5, seen live). Hence two denies of it:
# * to the leaf's COMMANDS — the re-run's untrusted code — the dir WHOLE (`denyRead`): they see
#   it empty, an entry made during the run included;
# * to its Read TOOL entry by entry: each one but `projects`; under `projects`, each folder
#   there when the policy is written, by name (#916 round 6), and the session history in any
#   folder by pattern — every transcript, the sub-agent transcripts, each project's memory.
#   Every folder there is ANOTHER session's: the CLI names a session's folder after its cwd
#   (each character but a letter or digit made `-`), and the leaf's cwd is a fresh temp dir,
#   so its own folder is made only once it runs. What stays readable, to that tool alone, is
#   the saved outputs in a folder made after the policy was written: the leaf's own (the
#   point), and another session's that started in a new cwd during the run. (A fixed
#   `CLAUDE_CODE_PROJECT_DIR_NAME`, which the CLI honours beside `$CLAUDE_CONFIG_DIR`, puts every
#   session in one folder; once that exists, it is denied, the leaf's own outputs with it.)
# The entries are those there when the policy is written plus these, the CLI's own, denied by
# name so that one created during the run is denied too. A config dir inside another (a
# `$CLAUDE_CONFIG_DIR` of `~/.claude/profiles/work`) keeps its own rules: the outer dir's
# entry that holds it — or any entry whose rule, as the CLI matches it, would reach its
# `projects` — is denied entry by entry in turn, and a link on the way back to a config dir, to
# a directory being opened up or to one above it, or to a directory holding a home, gets no
# rule of its own (:func:`_read_rules_around`).
_CLAUDE_CONFIG_ENTRIES = (
    (".credentials.json", False), ("settings.json", False), ("settings.local.json", False),
    ("history.jsonl", False), ("file-history", True), ("paste-cache", True),
    ("session-env", True), ("shell-snapshots", True), ("sessions", True), ("todos", True),
    ("plans", True), ("ide", True), ("debug", True), ("backups", True), ("jobs", True),
    ("daemon", True), ("daemon.json", False),
)
_CLAUDE_PROJECTS = "projects"
#: The longest name the CLI gives a folder there; it cuts a longer one
#: (:func:`_claude_project_folders`).
_CLAUDE_FOLDER_MAX = 200
#: The variable that, set and not empty, has the CLI put every session in one folder there.
_SHARED_FOLDER_VAR = "CLAUDE_CODE_PROJECT_DIR_NAME"
_CLAUDE_PROJECT_DENIES = ("*/*.jsonl", "*/*/subagents/**", "*/memory/**")
# A path as it goes into a rule — a `denyRead` entry or a `Read(...)` deny. A glob character
# makes the vendor read a path as a pattern (Claude Code 2.1.322): a `denyRead` entry, or a
# Read rule merged into that list, holding one of `* ? [ ]` goes down a separate glob branch;
# the Read tool matches its rules as gitignore patterns, where `\` escapes; and the glob
# matchers the CLI bundles expand `{a,b}`. So a `[1]` in a home or in a path a variable names
# would be a character class, and the rule for `home[1]` would match `home1`. Each of
# `* ? [ ] { } \` in a path is written `?` instead, the one-character wildcard, which matches
# the character it stands for. Every OTHER character is written as it is: a space, `@` or `+`
# in a home is common (`/home/jdoe@corp.example`), and a path with no glob character keeps the
# vendor's literal handling. The glob branch has rules of its own — it skips a link that does
# not resolve, and denies a directory it matches only where it finds files in it, so a file
# that appears while a command runs is not denied to that command (a known gap, docs 05) — so
# a path goes there only when a glob character in it leaves no choice.
_PATH_GLOB = re.compile(r"[][*?{}\\]")
# A NAME read off the disk — an entry of a config dir, a folder under its `projects`, an entry
# of a directory opened up around a nested config dir (:func:`_read_rules_around`) — is written
# stricter: each character outside `[A-Za-z0-9._-]` as `?`. Such a name exists when the policy
# is written, and it goes only into the Read tool's rules. Claude Code matches those rules as
# JavaScript strings, where `?` becomes `[^/]` with no `u` flag and so stands for ONE UTF-16
# code unit (2.1.322): a character above U+FFFF, an emoji say, is two units and is written
# `??`, or the rule for `🔑keys` would be a character short of the entry (:func:`_utf16`).
_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


def _rule_path(path: str) -> str:
    """``path`` as it goes into a rule (:data:`_PATH_GLOB`)."""
    return _PATH_GLOB.sub("?", path)


def _utf16(text: str) -> list[str]:
    """``text`` as Claude Code's matchers count it: one item per UTF-16 code unit, so a
    character above U+FFFF is two (its surrogates). A lone surrogate — an undecodable byte of
    a name read off the disk — stays one."""
    data = text.encode("utf-16-le", "surrogatepass")
    return [chr(int.from_bytes(data[i:i + 2], "little")) for i in range(0, len(data), 2)]


def _rule_name(name: str) -> str:
    """A name read off the disk as it goes into a rule (:data:`_NAME_UNSAFE`): each unsafe
    character as one ``?`` per UTF-16 code unit."""
    return _NAME_UNSAFE.sub(lambda unsafe: "?" * len(_utf16(unsafe.group())), name)


def _read_rule(written: str, is_dir: bool) -> str:
    """The Read-tool deny for one absolute path as it goes into a rule (:func:`_rule_path`):
    ``Read(//abs/**)`` for a directory, ``Read(//abs)`` for a file."""
    return f"Read(/{written}/**)" if is_dir else f"Read(/{written})"


def _spellings(p: Path) -> list[str]:
    """``p`` absolute, as given and as resolved — a symlinked home or config dir must not slip
    past a rule written for the other spelling (the reason the `Edit` rules carry both, #526).
    A relative ``p`` (a ``$VAR`` set to one) is made absolute against the HARNESS's cwd: that
    is where the operator's own process finds the file. A path whose resolution loops cannot
    be opened by either spelling, so the given one does."""
    given = str(p.absolute())
    try:
        resolved = str(p.resolve())
    except (OSError, RuntimeError):   # a symlink loop (RuntimeError before Python 3.13)
        resolved = given
    return list(dict.fromkeys((given, resolved)))


def _spellings_along(p: Path) -> list[str]:
    """``p`` absolute as given, again each time a symlink along it is resolved, left to right,
    and as resolved (:func:`_spellings`). Claude Code checks a Read against more than the
    path as given (2.1.322 walks it link by link and keeps more than one spelling from the
    walk), so a path kept clear of every rule is kept clear in each spelling met on the way:
    with ``~`` a link to ``/home/u`` and ``~/.claude/profiles`` a link to ``/data/profiles``,
    ``~/.claude/profiles/work`` is also ``/home/u/.claude/profiles/work`` and
    ``/data/profiles/work``."""
    parts = p.absolute().parts
    found = [str(Path(*parts))]
    prefix = Path(parts[0])
    for i, part in enumerate(parts[1:], start=2):
        prefix = prefix / part
        try:
            if not prefix.is_symlink():
                continue
            prefix = prefix.resolve()
        except (OSError, RuntimeError):   # unreadable, or a loop (RuntimeError before 3.13)
            break
        found.append(str(prefix.joinpath(*parts[i:])))
    return list(dict.fromkeys(found + _spellings(p)))


def _at_or_under(path: str, roots: list[str]) -> bool:
    """Whether ``path`` is one of ``roots`` or lies under one."""
    return any(path == root or path.startswith(root.rstrip("/") + "/") for root in roots)


def _holds(directory: str, paths) -> bool:
    """Whether ``directory`` is one of ``paths`` or holds one: ``/`` holds every path."""
    return any(_at_or_under(path, [directory]) for path in paths)


def _reaches(written: str, path: str) -> bool:
    """Whether a Read rule for ``written`` (a path as it goes into a rule) reaches ``path`` —
    names it, or a directory it lies under — as Claude Code's Read tool matches its rules
    (2.1.322: gitignore rules, matched case-insensitively): ``?``, the one wildcard
    :func:`_rule_path` and :func:`_rule_name` write, is any one UTF-16 code unit but ``/``
    (:func:`_utf16`), and case is not told apart. A rule for ``/`` reaches every path (its
    trailing ``/`` is dropped first: split whole, ``/`` would be two empty components, and the
    second matches no name)."""
    rule, parts = written.rstrip("/").split("/"), path.rstrip("/").split("/")
    return len(rule) <= len(parts) and all(
        len(r) == len(p) and all(a == "?" or a.casefold() == b.casefold() for a, b in zip(r, p))
        for r, p in ((_utf16(r), _utf16(p)) for r, p in zip(rule, parts)))


def _physical_twin(path: str, written: str) -> str | None:
    """The second spelling Claude Code applies a Read rule for ``path`` (``written`` as it goes
    into the rule) under, its "physical twin" (2.1.322): the part before the first component
    with a wildcard resolved through symlinks, the rest as written. With ``~`` a link to
    ``/home/u``, a rule for ``~/.claude/profiles`` is applied to ``/home/u/.claude/profiles``
    too. A part that resolves to ``/`` (a link to the root on the way) makes the twin ``/``
    followed by the rest, ``/`` alone when there is no rest — never ``//…``. None when that part
    is the root as written."""
    rule = written.split("/")
    cut = next((i for i, part in enumerate(rule) if "?" in part), len(rule))
    if cut < 2:
        return None
    head = os.path.realpath("/".join(path.split("/")[:cut]))
    return "/".join([_rule_path(head).rstrip("/"), *rule[cut:]]) or "/"


def _linked_out(directory: Path, homes: list[str]) -> list[tuple[str, str, bool]]:
    """Each entry of ``directory`` that is itself a symlink resolving OUTSIDE it, as ``(name,
    where it resolves, is a directory)``. Denying the directory covers the link, not what it
    points at: a key linked into ``~/.ssh`` from a secrets store, or a ``~/.claude/projects``
    moved to another disk and linked back, stays readable by its own path unless that path is
    denied too. One level — the entries of ``directory`` itself; a link further down is not
    followed. Empty when ``directory`` is absent or cannot be listed (no link in it can then
    be named).

    Except a link to ``/`` or to a directory holding a home (``homes``, each spelling):
    ``~/.ssh/r`` → ``/``, ``~/.ssh/h`` → ``~``. Denied where it points, it would take every
    file there from the leaf — its toolchain, the target, the inputs in its cwd — and the
    credential locations it holds are denied under their own names anyway. Such a link is left
    out, with a warning. (A config dir is matched only through its home: one that sits under no
    home — a ``$CLAUDE_CONFIG_DIR`` on another disk — is denied whole to the commands anyway,
    and denying a directory above it is what hides the profiles beside it, a link like
    ``~/.claude/p`` → ``/data/profiles`` with ``/data/profiles/work`` the active one.)"""
    names: list[str] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if entry.is_symlink():
                    names.append(entry.name)
    except OSError:
        pass
    roots = _spellings(directory)
    found: list[tuple[str, str, bool]] = []
    for name in names:
        for spelling in _spellings(directory / name):
            if _at_or_under(spelling, roots):
                continue
            if spelling == "/" or _holds(spelling, homes):
                print(f"leaves: {directory / name} links to {spelling}, which is / or holds a "
                      "home; it is NOT denied where it points, which would take every file "
                      "there from the leaf. The credential locations in it stay denied under "
                      "their own names", file=sys.stderr)
                continue
            found.append((name, spelling, os.path.isdir(directory / name)))
    return found


def _credential_homes() -> list[Path]:
    """Every home the operator's credentials can sit under: ``$HOME``, where the leaf's own
    tools resolve ``~``, AND this user's home as the system records it — the password
    database on POSIX (what OpenSSH reads, whatever ``$HOME`` says), ``Path.home()``
    elsewhere. The two differ when a wrapper points ``$HOME`` elsewhere (or empties it, or sets
    it to ``/``), and the real home's files must not stay readable by absolute path.

    Only an ABSOLUTE ``$HOME`` counts: an empty one is not ``/``, as ``Path.home()`` would have
    it, and a relative one names no fixed place. Empty when no home is found at all."""
    homes = [os.environ.get("HOME", "")]
    try:
        import pwd
    except ImportError:   # not POSIX
        homes.append(str(Path.home()))
    else:
        try:
            homes.append(pwd.getpwuid(os.getuid()).pw_dir)
        except KeyError:  # no entry for this uid (an arbitrary container uid)
            pass
    return list(dict.fromkeys(Path(h) for h in homes if os.path.isabs(h)))


def _as_named(value: str) -> list[Path]:
    """The path a credential variable's ``value`` names, as written AND with a ``~`` or a
    ``$VAR`` in it expanded against this process's environment (``$VAR`` first, then ``~``):
    the leaf inherits that environment, and a tool may read the value either way. Written
    ``~/work/aws-creds`` — common in a systemd ``Environment=`` line, a ``docker --env-file``
    or a quoted ``.env`` export, none of which expands it — the AWS tools read
    ``<home>/work/aws-creds`` (botocore runs ``expandvars`` then ``expanduser`` on its file
    paths) and npm expands a leading ``~/``, while a tool that takes the value literally reads
    ``<its cwd>/~/work/aws-creds``. Both are denied."""
    return list(dict.fromkeys(
        (Path(value), Path(os.path.expanduser(os.path.expandvars(value))))))


def _credential_locations(homes: list[Path]) -> list[tuple[Path, bool]]:
    """Every credential location to deny, as ``(path, is a directory)``: the named ones under
    each of ``homes``, those the variables of THIS process's environment name — the one the
    leaf inherits — each as written and as expanded (:func:`_as_named`), and the per-uid ones
    under ``/run``."""
    found = [(home / rel, is_dir) for home in homes for rel, is_dir in _CREDENTIAL_HOME_PATHS]
    for var, under, is_dir in _CREDENTIAL_ENV_PATHS:
        if value := os.environ.get(var, ""):
            found += [(named / under if under else named, is_dir) for named in _as_named(value)]
    found += [(named, False)
              for entry in os.environ.get(_KUBECONFIG_VAR, "").split(os.pathsep) if entry
              for named in _as_named(entry)]
    if hasattr(os, "getuid"):   # POSIX; denied whatever `$XDG_RUNTIME_DIR` says now
        found += [(Path(path.format(uid=os.getuid())), False) for path in _CONTAINERS_UID_AUTH]
    return found


def _claude_config_dirs(homes: list[Path]) -> list[Path]:
    """Every Claude Code config dir to deny: ``.claude`` under each of ``homes``, and
    ``$CLAUDE_CONFIG_DIR`` when it is set and non-empty."""
    found = [home / ".claude" for home in homes]
    if value := os.environ.get("CLAUDE_CONFIG_DIR", ""):
        found.append(Path(value))
    return list(dict.fromkeys(found))


def _entries(directory: Path | str) -> dict[str, bool] | None:
    """Each entry of ``directory`` now, as ``{name: is a directory}``: empty when there is no
    such directory, ``None`` when there is one that cannot be listed."""
    try:
        with os.scandir(directory) as it:
            return {entry.name: entry.is_dir() for entry in it}
    except FileNotFoundError:
        return {}
    except OSError:
        return None


def _claude_config_entries(config: Path) -> dict[str, bool]:
    """The entries of a config dir its Read-tool denies name, as ``{name: is a directory}``:
    the CLI's own (:data:`_CLAUDE_CONFIG_ENTRIES`) and every one there now — except
    ``projects``, denied folder by folder instead (:func:`_claude_project_entries`). An
    absent or unreadable dir has only the CLI's own."""
    entries = dict(_CLAUDE_CONFIG_ENTRIES)
    entries.update(_entries(config) or {})
    entries.pop(_CLAUDE_PROJECTS, None)
    return entries


def _claude_project_entries(config: Path) -> dict[str, bool] | None:
    """Each entry of a config dir's ``projects`` when the policy is written, as ``{name: is a
    directory}`` — every one ANOTHER session's, since the leaf's own folder is made only once
    it runs (:data:`_CLAUDE_CONFIG_ENTRIES`). Empty when there is no ``projects``; ``None``
    when there is one that cannot be listed: none of it can then be told from the leaf's own,
    so all of it is denied (:func:`_claude_projects_read_rules`)."""
    return _entries(config / _CLAUDE_PROJECTS)


class _Kept(NamedTuple):
    """What the Read-tool denies leave to each Claude Code config dir's own rules
    (:func:`_read_rules_around`), each path in every spelling Claude Code may check a path
    under (:func:`_spellings_along`) — the resolved one, where a link to it leads, included —
    and the homes no rule may take whole, each as given and as resolved."""
    configs: list[str]    # each config dir: no rule for it here, its own rules apply
    projects: list[str]   # each one's `projects`, where the leaf's outputs are saved, and
                          # the folder in it that is a fixed-cwd leaf's own (#929)
    homes: list[str]      # each home: an entry met on the way that holds one gets no rule


def _read_rules_around(path: str, written: str, is_dir: bool, kept: _Kept,
                       seen: frozenset[str] = frozenset()) -> list[str]:
    """The Read-tool denies for ``path`` (``written`` as it goes into a rule) that reach no
    config dir's ``projects`` in ``kept`` — where the CLI saves the leaf's own oversized
    outputs (:data:`_CLAUDE_CONFIG_ENTRIES`) — from outside that dir's own rules.

    What is tested is the rule as Claude Code applies it, not the path: ``written`` as a
    pattern, case aside (:func:`_reaches`), and again as its physical twin
    (:func:`_physical_twin`). So a ``$CLAUDE_CONFIG_DIR`` of ``~/.claude/profiles/prod-us`` is
    reached by the rule for ``~/.claude/profiles``, which holds it, and as surely by the rule
    for a sibling ``prod@us`` (a name read off the disk, written ``prod?us``), for a
    ``PROD-US``, and for ``<link>/.claude/profiles`` when the dir is given by its real path.

    A path whose rule reaches none is denied whole. A config dir in ``kept`` is not denied
    here at all: its own entry-by-entry rules apply. Any other path whose rule reaches one is
    opened up: each of its entries is denied the same way instead, so all of it stays denied
    but what that one rule would have taken from the leaf — the other profiles beside the
    active one, the sibling's login and sessions. An entry made in it during the run is not
    denied to the Read tool (the leaf's commands see none of it: ``denyRead`` holds every
    config dir whole). A path whose rule reaches one but that cannot be opened up — a file,
    a directory that cannot be listed, a path that does not exist — is denied whole: fail
    closed, the leaf's own saved outputs refused with it.

    A config dir is known by where it RESOLVES too, so a link to one found on the way
    (``~/.claude/alias`` → ``~/.claude``) is that dir again and gets no rule here. On the way
    down — ``seen`` holds the directories the walk is inside, each where it resolves — so does
    an entry that resolves to one of those or to a directory above one: a link back
    (``profiles/up`` → ``profiles``, ``~/.claude/r`` → ``/``). And so does one that resolves to
    a directory holding a home (``$CLAUDE_CONFIG_DIR/h`` → ``~``). What such an entry leads to
    is denied under its own names, and Claude Code checks a path it reads in its resolved
    spelling too (2.1.323: the Read tool tries every spelling of the path, links resolved), so
    nothing it holds becomes readable through it. Walked instead, a link back is entered again
    on every visit (two of them, and the policy is never written), and a link to a home gets a
    rule for each entry of the home, which Claude Code also applies where it resolves: the
    leaf would lose its toolchain and the target. A path named outright (``seen`` empty: a
    credential location, ``$GH_CONFIG_DIR`` set to the home say) is still opened up, holding a
    home or not: which of its files are the credential is not known, so all of them are
    denied."""
    twin = _physical_twin(path, written)
    if not any(_reaches(rule, projects) for rule in (written, twin) if rule
               for projects in kept.projects):
        return [_read_rule(written, is_dir)]
    physical = os.path.realpath(path)
    if (path in kept.configs or physical in kept.configs
            or seen and _holds(physical, [*seen, *kept.homes])):
        return []
    listing = _entries(path)
    if listing is None or not os.path.isdir(path):
        return [_read_rule(written, is_dir)]
    return _entry_read_rules(path, written, listing, kept, seen | {physical})


def _entry_read_rules(directory: str, written: str, entries: dict[str, bool],
                      kept: _Kept, seen: frozenset[str]) -> list[str]:
    """The Read-tool denies for each of ``entries`` — names in ``directory``, which goes into a
    rule as ``written`` — each around what ``kept`` holds, inside the directories ``seen``
    (:func:`_read_rules_around`)."""
    return [rule for name, is_dir in entries.items()
            for rule in _read_rules_around(f"{directory}/{name}", f"{written}/{_rule_name(name)}",
                                           is_dir, kept, seen)]


def _claude_projects_read_rules(under: str, written: str, projects: dict[str, bool] | None,
                                kept: _Kept, seen: frozenset[str] = frozenset()) -> list[str]:
    """The Read-tool denies for one spelling of a config dir's ``projects`` (``under``, which
    goes into a rule as ``written``; see :data:`_CLAUDE_CONFIG_ENTRIES`): the session history
    in any folder, by pattern, and each folder there now, by name
    (:func:`_claude_project_entries`) — or the whole of it, when it could not be listed."""
    rules = [f"Read(/{written}/{pattern})" for pattern in _CLAUDE_PROJECT_DENIES]
    if projects is None:
        return rules + [_read_rule(written, False), _read_rule(written, True)]
    return rules + _entry_read_rules(under, written, projects, kept,
                                     seen | {os.path.realpath(under)})


def _claude_config_read_rules(spelling: str, entries: dict[str, bool],
                              projects: dict[str, bool] | None, kept: _Kept) -> list[str]:
    """The Read-tool denies for one spelling of a config dir (see
    :data:`_CLAUDE_CONFIG_ENTRIES`): each entry, and its ``projects`` as
    :func:`_claude_projects_read_rules` says, around what ``kept`` holds."""
    written = _rule_path(spelling)
    seen = frozenset({os.path.realpath(spelling)})
    return (_entry_read_rules(spelling, written, entries, kept, seen)
            + _claude_projects_read_rules(f"{spelling}/{_CLAUDE_PROJECTS}",
                                          f"{written}/{_CLAUDE_PROJECTS}", projects, kept, seen))


def _claude_project_folders(config: Path, cwd: Path) -> list[Path]:
    """The folder under ``config``'s ``projects`` that Claude Code names after a session's
    ``cwd``: its real path, each UTF-16 code unit but an ASCII letter or digit made ``-``. A name
    past :data:`_CLAUDE_FOLDER_MAX` characters it cuts there and puts ``-`` and a hash after,
    which is not worked out here: each folder there now that begins so may be the one. A folder too
    many costs little, as each entry it holds now is denied by name all the same."""
    physical = unicodedata.normalize("NFC", os.path.realpath(cwd))
    name = "".join(unit if unit.isascii() and unit.isalnum() else "-" for unit in _utf16(physical))
    projects, cut = config / _CLAUDE_PROJECTS, f"{name[:_CLAUDE_FOLDER_MAX]}-"
    if len(name) <= _CLAUDE_FOLDER_MAX:
        return [projects / name]
    with contextlib.suppress(OSError):       # not there, or denied whole as it cannot be listed
        return [projects / there for there in sorted(os.listdir(projects))
                if there.startswith(cut)]
    return []


def _deny_credentials(policy: dict, *, own_cwd: Path | None = None) -> dict:
    """Add the credential deny to a seeded sandbox policy, in place (#935). Every seed the
    harness writes goes through here — the Check seed (:func:`_seed_sandbox_settings`) and the
    plan seed (:func:`_seed_plan_sandbox_settings`) — so no seeded policy hands a leaf's
    commands the operator's credentials.

    Three blocks, in the vendor's own shape (Claude Code 2.1.322 settings schema):
    ``sandbox.filesystem.denyRead`` (paths no sandboxed command can read — a denied file reads
    ``Permission denied``, a denied directory reads empty), ``sandbox.credentials.envVars``
    (``{name, mode: "deny"}`` unsets the variable for sandboxed commands), and a ``Read(...)``
    permission deny per location — ``Read(//abs/**)`` for a directory, ``Read(//abs)`` for a
    file — because the model's Read tool runs OUTSIDE the sandbox and answers to the permission
    rules, not to it. Every path absolute, in both spellings (:func:`_spellings`), a path a
    variable names also with its ``~`` and ``$VAR`` expanded (:func:`_as_named`); an entry of
    a denied directory that is a symlink out of it is denied where it points too, unless it
    points at ``/`` or at a directory holding a home (:func:`_linked_out`); every path is
    written as :func:`_rule_path` says, a name read off the disk as :func:`_rule_name` says.
    The CLI's own config dir is the one exception: whole to the commands, entry by entry to
    the Read tool (:data:`_CLAUDE_CONFIG_ENTRIES`). No Read rule from outside a config dir's
    own reaches its ``projects``, as Claude Code applies the rule — one inside another keeps
    its own rules, and the walk stops at a link back to a config dir, to a directory it is
    inside or above one, or to a directory holding a home, so it always ends and never takes a
    home whole (:func:`_read_rules_around`). The Read tool is denied ``/proc`` too
    (:data:`_PROC_READ_DENY`). Existing ``permissions.deny`` rules (the plan seed's ``Edit``
    denies) are kept.

    ``own_cwd`` is for a leaf that runs in a FIXED directory (the publisher, in the instance
    root, #929), whose folder under ``projects`` an earlier session there may have made already
    (:func:`_claude_project_folders`): the CLI saves this leaf's oversized outputs in it. That
    folder is opened up as one holding a config dir is: each entry it holds now is denied to the
    Read tool by name, the folder itself is not, and the transcript patterns still apply. Not to
    be given where every session shares one folder (:data:`_SHARED_FOLDER_VAR`): that is no
    leaf's own, whatever its name.

    Deny only: it grants nothing, so it never widens what a leaf may do. And nothing here is
    MASKED (a sentinel the vendor proxy swaps for the real value on egress), and no
    ``tlsTerminate`` is written: a masked credential still reaches the network with the leaf's
    traffic, which is exactly what this exists to stop. Returns ``policy``."""
    homes = _credential_homes()
    if not homes:
        print("leaves: no home directory found ($HOME is empty or relative, and the system "
              "records none for this user); the seeded sandbox policy denies only the "
              "credential locations a variable names and those under /run", file=sys.stderr)
    configs = _claude_config_dirs(homes)
    # Every spelling of every config dir and of its `projects`: no Read rule from outside a
    # config dir's own may reach that `projects`, or it would refuse the leaf the outputs it
    # saves there (:func:`_read_rules_around`). And every spelling of every home: no link is
    # followed out to one, or above it, and denied there (:func:`_linked_out`).
    own = [] if own_cwd is None else [
        folder for config in configs for folder in _claude_project_folders(config, own_cwd)]
    kept = _Kept([spelling for config in configs for spelling in _spellings_along(config)],
                 [spelling for path in [*(config / _CLAUDE_PROJECTS for config in configs), *own]
                  for spelling in _spellings_along(path)],
                 [spelling for home in homes for spelling in _spellings(home)])
    deny_read: list[str] = []
    reads: set[str] = {_PROC_READ_DENY}

    def deny(path: str, is_dir: bool) -> None:     # to the commands AND to the Read tool
        written = _rule_path(path)
        deny_read.append(written)
        reads.update(_read_rules_around(path, written, is_dir, kept))

    for path, is_dir in _credential_locations(homes):
        for spelling in _spellings(path):
            deny(spelling, is_dir)
        if is_dir:
            for _, target, target_is_dir in _linked_out(path, kept.homes):
                deny(target, target_is_dir)
    for config in configs:
        entries = _claude_config_entries(config)
        projects = _claude_project_entries(config)
        for spelling in _spellings(config):
            deny_read.append(_rule_path(spelling))
            reads.update(_claude_config_read_rules(spelling, entries, projects, kept))
        # An entry linked out of the dir is denied where it points, as the entry is. A linked
        # `projects` keeps its own treatment there: the leaf's session folder, made under it
        # during the run, must stay readable to the Read tool by either spelling.
        for name, target, is_dir in _linked_out(config, kept.homes):
            if name == _CLAUDE_PROJECTS:
                deny_read.append(_rule_path(target))
                reads.update(_claude_projects_read_rules(target, _rule_path(target), projects,
                                                         kept))
            else:
                deny(target, is_dir)
        for _, target, is_dir in _linked_out(config / _CLAUDE_PROJECTS, kept.homes):
            deny(target, is_dir)                    # another session's folder, linked in
    sandbox = policy.setdefault("sandbox", {})
    sandbox["filesystem"] = {"denyRead": list(dict.fromkeys(deny_read))}
    sandbox["credentials"] = {"envVars": [{"name": name, "mode": "deny"}
                                          for name in _DENIED_ENV_VARS]}
    permissions = policy.setdefault("permissions", {})
    permissions["deny"] = sorted(set(permissions.get("deny", [])) | reads)
    return policy


def _edit_rules(p: Path) -> list[str]:
    """An ``Edit`` deny rule for ``p`` in each spelling of :func:`_plain` (``..`` taken out,
    and as the kernel reads it): ``Edit(//abs/**)`` for a directory, ``Edit(//abs)`` for a
    file, both for a path that is not there (it could be made as either). Written by
    spelling: nothing is made to deny it. Claude Code applies an ``Edit`` deny to every
    file-editing tool, merges it into its Bash sandbox's write-deny list, and lets it win over
    any allow."""
    there, is_dir = os.path.lexists(p), os.path.isdir(p)
    out: list[str] = []
    for s in _plain(p):
        w = _rule_path(str(s)).rstrip("/")
        if is_dir:
            out.append(f"Edit(/{w}/**)")
        elif there:
            out.append(f"Edit(/{w})")
        else:
            out += [f"Edit(/{w})", f"Edit(/{w}/**)"]
    return out


def _settings_object(src: Path) -> dict | None:
    """The settings object in the instance's own ``src`` (``.claude/<name>``), or None when there
    is no such file: only a name with nothing at it, not even a link, means that. Raises
    ``ValueError`` (or ``OSError``) when something is there that cannot be read as settings: a
    ``.claude`` that is no directory, a link that leads nowhere, no regular file (a directory, a
    FIFO), a file the driver may not read, malformed JSON, no object."""
    if os.path.lexists(src.parent) and not src.parent.is_dir():
        raise ValueError(f"{src.parent} is there but is not a directory the settings can be "
                         "read in")
    try:
        mode = os.stat(src).st_mode  # through a link: one that leads nowhere raises
    except FileNotFoundError:
        if os.path.lexists(src):
            raise ValueError(f"{src} is a link that leads nowhere") from None
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"{src} is there but is not a file the settings can be read from")
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
    except ValueError as exc:  # UnicodeDecodeError and JSONDecodeError are ones
        raise ValueError(f"{src} is not valid JSON ({exc})") from None
    except RecursionError as exc:  # nested deeper than the decoder goes: on its line too
        raise ValueError(f"{src} nests deeper than the driver reads JSON ({exc})") from None
    if not isinstance(data, dict):
        raise ValueError(f"{src} is not a settings object")
    return data


def _user_scope_paths(entry: str, config: Path, homes: list[Path]) -> list[str]:
    """A ``sandbox.filesystem`` path from the user settings in ``config``, absolute, as the CLI
    reads it there: ``/x`` and ``//x`` absolute, ``~/x`` under each of ``homes``, anything else
    under ``config``. The operator's part stays as written, so a pattern stays one."""
    if entry.startswith("/"):
        return ["/" + entry.lstrip("/")]
    if entry == "~" or entry.startswith("~/"):
        bases, rest = [s for home in homes for s in _spellings(home)], entry[2:]
    else:
        bases, rest = _spellings(config), entry
    return list(dict.fromkeys((_rule_path(base).rstrip("/") + (f"/{rest}" if rest else ""))
                              or "/" for base in bases))


def _user_scope_read_rules(content: str, config: Path) -> list[str]:
    """A user ``Read(content)`` deny, written to mean the same in the project scope: only
    ``/x`` (relative to the settings file's own scope) is made absolute under ``config``."""
    if content.startswith("/") and not content.startswith("//"):
        return [f"Read(/{_rule_path(s).rstrip('/')}{content})" for s in _spellings(config)]
    return [f"Read({content})"]


def _meets(written: str, path: str) -> bool:
    """Whether ``path`` is at, under or above what a rule for ``written`` names."""
    rule, parts = written.rstrip("/").split("/"), path.rstrip("/").split("/")
    n = min(len(rule), len(parts))
    return _reaches("/".join(rule[:n]), "/".join(parts[:n]))


def _allow_spellings(path: str) -> list[str]:
    """Each spelling an ``allowRead`` path may apply under: as written, ``..`` folded, and
    through each link on the way (:func:`_spellings_along`), each folded again."""
    folded = os.path.normpath(path)
    found = [path, folded, *_spellings_along(Path(path)), *_spellings_along(Path(folded))]
    return list(dict.fromkeys([*found, *(os.path.normpath(s) for s in found)]))


def _resolves(path: str) -> bool:
    """Whether every link on ``path`` can be followed: no loop, no dir it cannot search (a
    part that does not exist ends the walk)."""
    try:
        os.path.realpath(path, strict=True)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return True


class _Repository(NamedTuple):
    """A git repository a directory may be in (:func:`_repositories`)."""
    top: Path       # the directory it is found from
    own: Path       # its git dir
    common: Path    # the common one: of a linked worktree, the main repository's


#: What the ``HEAD`` of a git dir opens with, by git's own test: a ref, or the name of a commit.
_GIT_HEAD = re.compile(rb"ref:[ \t\r\n]*refs/|[0-9a-fA-F]{40}")


def _repositories(directory: Path) -> list[_Repository]:
    """The repository git finds from ``directory`` upwards, or nothing when it is in none. Before
    it in the list, each ``.git`` directory on the way that git goes past, as it is no usable git
    dir (:func:`_usable_git_dir`): another program may stop at the nearest one. Worked out from the
    files alone, read as git reads them, with links followed. ``ValueError`` when one of them does
    not say where it leads."""
    def found_in(top: Path, own: Path) -> _Repository:
        return _Repository(top, own, _common_git_dir(own))

    found: list[_Repository] = []
    here = Path(os.path.realpath(directory))
    for top in (here, *here.parents):
        dotgit = top / ".git"
        if os.path.isfile(dotgit):       # a linked worktree, or a submodule: git goes past none
            return [*found, found_in(top, _git_link(dotgit, b"gitdir: "))]
        if os.path.isdir(dotgit):
            found.append(found_in(top, dotgit))
            if _usable_git_dir(dotgit):
                return found
        if _usable_git_dir(top):                        # a bare one
            return [*found, found_in(top, top)]
    return found


def _common_git_dir(own: Path) -> Path:
    """The common git dir of the git dir ``own``: the one its ``commondir`` names, or itself."""
    commondir = own / "commondir"
    return _git_link(commondir) if os.path.lexists(commondir) else own


def _usable_git_dir(own: Path) -> bool:
    """Whether git uses ``own`` as a git dir, and looks no further up (git 2.53,
    ``is_git_directory``): its ``HEAD`` holds a ref or a commit (:data:`_GIT_HEAD`), or is a link
    whose own text opens with ``refs/``, and ``objects`` and ``refs`` in its common dir can be
    entered. git does not read a ``HEAD`` that is another link, whatever it leads to. In doubt, no:
    the walk then goes on, and finds what git would find too."""
    head = own / "HEAD"
    held = _link_state(head)                                               # never through a link
    if not (isinstance(held, bytes) and _GIT_HEAD.match(held[:255])):      # as far as git reads
        try:
            if not os.readlink(head).startswith("refs/"):
                return False
        except OSError:                                                    # no link
            return False
    common = _common_git_dir(own)
    return all(os.access(common / name, os.X_OK) for name in ("objects", "refs"))


def _git_link(link: Path, opening: bytes = b"") -> Path:
    """The path the git file ``link`` holds after ``opening``, a relative one from its directory."""
    text = _link_state(Path(os.path.realpath(link)))
    line = text.rstrip(b"\r\n") if isinstance(text, bytes) else b""
    if not line.startswith(opening) or line == opening:
        raise ValueError(f"{link} does not say where the git directory is, so the harness cannot "
                         "tell what git reads there")
    return link.parent / os.fsdecode(line.removeprefix(opening))


#: Where an operator's settings file may keep something from being read, with the ``allowRead``
#: that gives some of it back, each with the type it has to have there (:func:`_misshapen`): a dict
#: is an object, a list is one of such items, and a tuple is the values it may have.
_OPERATOR_DENY_KEYS = {
    "permissions": {"deny": [str], "blockReadsOutsideWorkingDirectories": bool},
    "sandbox": {"filesystem": {"denyRead": [str], "allowRead": [str], "ask": [(str, dict)],
                               "deny": [(str, dict)]},
                "credentials": {"files": [dict], "envVars": [dict],
                                # `standard` hides the common credential stores, and is what a
                                # leaf without this file gets; `none` hides none
                                "preset": ("standard", "none")}}}
#: The other keys Claude Code (2.1.358) knows in those two objects. None keeps anything from being
#: read: they say what may be written, switch the filesystem isolation off, limit ``allowRead`` (in
#: managed settings only), do nothing any more (``default``), or say how a masked value is put back.
#: Claude Code says nothing about a key it does not know, so one in neither table refuses the leaf
#: (:func:`_unknown_key`): it may be a deny that is new, or one misspelt.
_OPERATOR_OTHER_KEYS = {
    "filesystem": {"allow", "allowWrite", "denyWrite", "disabled", "allowManagedReadPathsOnly",
                   "default"},
    "credentials": {"allowPlaintextInject", "awsPairs", "sigv4"}}
#: The modes of a ``sandbox.credentials`` entry. ``mask`` hands the commands a stand-in and needs
#: the proxy the operator's own settings set up, so a leaf without those gets a ``deny`` for it.
_CREDENTIAL_MODES = ("deny", "mask")
#: The tools that read files, as a rule names them but in lower case. Claude Code applies a
#: ``Read(<path>)`` deny to them all, and a path in a rule of another one to nothing.
_READING_TOOLS = ("read", "grep", "glob", "lsp")
_DENY_RULE = re.compile(r"(?s)[\w*?]+\s*(?:\((.*)\))?")


class _OwnSettings(NamedTuple):
    """The denies in one of the operator's settings files, read for a leaf that may not run without
    them (:func:`_read_own_settings`)."""
    src: Path
    base: Path        # what a relative path in it is read from
    settings: dict    # its denies in the keys and the form :func:`_operator_denies` reads
    closed: list[tuple[str, str]]   # the key and the path of each that no `allowRead` may reopen
    tools: list[str]  # its denies of the other tools in :data:`_READING_TOOLS`, as written
    block: bool       # whether it blocks all reading outside the working directories


def _misshapen(value, shape, name: str = "") -> str:
    """Why ``value``, the setting ``name``, does not have the ``shape``
    (:data:`_OPERATOR_DENY_KEYS`) it is read by, or ``""``. A key that is absent has no fault, nor
    has one the shape does not name."""
    if isinstance(shape, list):
        fits = isinstance(value, list) and all(isinstance(item, shape[0]) for item in value)
        what = {str: "strings", dict: "objects"}.get(shape[0], "strings and objects")
        return "" if fits else f"`{name}` is not a list of {what}"
    if isinstance(shape, tuple):
        return "" if value in shape else f"`{name}` is none of {', '.join(map(_quoted, shape))}"
    if shape is bool:
        return "" if isinstance(value, bool) else f"`{name}` is not a boolean"
    if not isinstance(value, dict):
        return f"`{name}` is not an object"
    faults = (_misshapen(value[key], inner, f"{name}.{key}" if name else key)
              for key, inner in shape.items() if key in value)
    return next(filter(None, faults), "")


def _empty(value) -> bool:
    """Whether a setting holds nothing: ``[]``, ``""``, or an object of only such values. Not
    null, which says nothing about what was meant, nor ``false``."""
    if isinstance(value, dict):
        return all(_empty(held) for held in value.values())
    return isinstance(value, (list, str)) and not value


def _unknown_key(settings: dict) -> str:
    """The first key of ``settings`` under ``sandbox.filesystem`` or ``sandbox.credentials`` that
    holds something and is in neither :data:`_OPERATOR_DENY_KEYS` nor
    :data:`_OPERATOR_OTHER_KEYS`, or ``""``."""
    box = settings.get("sandbox", {})
    return next((f"sandbox.{name}.{key}" for name, others in _OPERATOR_OTHER_KEYS.items()
                 for key, held in box.get(name, {}).items()
                 if not (key in others or key in _OPERATOR_DENY_KEYS["sandbox"][name]
                         or _empty(held))), "")


def _operator_settings(homes: list[Path], project: Path) -> list[tuple[Path, Path]]:
    """Each settings file of the operator's own that a session in ``project`` would load, with the
    directory a relative path in it is read from: each config dir's ``settings.json``, and
    ``.claude/settings.local.json``. That one Claude Code keeps at the root of the git repository
    ``project`` is in, for a linked worktree at the main checkout's, unless that is a home; it reads
    one in ``project`` too, where it was before 2.1.211. A path in it is relative to ``project``
    wherever the file is."""
    around: list[Path] = []
    for repository in _repositories(project):
        common = Path(os.path.realpath(repository.common))
        around += [repository.top, *([common.parent] if common.name == ".git" else [])]
    known = {os.path.realpath(path) for path in (project, *homes)}
    tops = [project, *(top for top in dict.fromkeys(around) if str(top) not in known)]
    return [*((config / "settings.json", config) for config in _claude_config_dirs(homes)),
            *((top / ".claude" / "settings.local.json", project) for top in tops)]


def _read_own_settings(homes: list[Path], project: Path) -> list[_OwnSettings]:
    """The operator's own settings files (:func:`_operator_settings`) for a leaf that may not run
    without the denies in them (the publisher, #929), where :func:`_operator_denies` alone is a best
    effort. Raises ``ValueError`` naming the file when one is there and cannot be read as settings
    (:func:`_settings_object`), when it holds its denies in another shape (:func:`_misshapen`) or a
    key the driver does not know (:func:`_unknown_key`), or, naming the entry too, when one of them
    cannot be carried over (:func:`_own_settings`) or an ``allowRead`` could take it back
    (:func:`_given_back`)."""
    found: list[_OwnSettings] = []
    for src, base in _operator_settings(homes, project):
        try:
            settings = _settings_object(src)
            if settings is None:
                continue
            if why := _misshapen(settings, _OPERATOR_DENY_KEYS):
                raise ValueError(f"{src}: {why}")
            if key := _unknown_key(settings):
                raise ValueError(f"{src}: it sets {_quoted(key)}, a key the driver does not know")
        except (OSError, ValueError) as exc:
            raise ValueError(f"{exc}, so the denies you may have in {src} cannot be carried "
                             "over to the leaf, which does not load that file") from exc
        found.append(_own_settings(src, base, settings, homes))
    if why := _given_back(found, homes):
        raise ValueError(why)
    return found


def _given_back(found: list[_OwnSettings], homes: list[Path]) -> str:
    """Why an ``allowRead`` in one of the operator's settings files could give the leaf's commands
    back what a deny in one of them (:attr:`_OwnSettings.closed`) keeps from them, naming both, or
    ``""``. Claude Code lets an ``allowRead`` win over the policy's ``denyRead``, which each of
    those becomes. So the two may not overlap: neither may be at, under or above the other, in any
    spelling (:func:`_stems`)."""
    for own in found:
        for entry in own.settings["sandbox"]["filesystem"]["allowRead"]:
            if "\0" in entry or not entry:          # names no path, and is not carried over
                continue
            opened = _stems(entry, own.base, homes)
            for other in found:
                for key, path in other.closed:
                    if any(_meets(a, b) or _meets(b, a)
                           for a in _stems(path, other.base, homes) for b in opened):
                        return (f"{own.src}: `sandbox.filesystem.allowRead` lists "
                                f"{_quoted(entry)}, which overlaps {_quoted(path)} in `{key}` of "
                                f"{other.src}. In the leaf's policy it could give that back to the "
                                "leaf's commands: narrow one of the two, or take one out")
    return ""


def _stems(entry: str, base: Path, homes: list[Path]) -> list[str]:
    """Where a ``sandbox.filesystem`` path of the operator's starts, in each spelling
    (:func:`_allow_spellings`): the path itself, or its part before the first pattern, which all
    that the pattern matches lies under, as written and with ``..`` folded. A ``?`` does not count
    as one, since :func:`_rule_path` writes it for a character of a home's own name."""
    found: list[str] = []
    for given in (spelled for path in _user_scope_paths(entry, base, homes)
                  for spelled in dict.fromkeys((path, os.path.normpath(path)))):
        parts = given.split("/")
        cut = next((i for i, part in enumerate(parts) if _PATH_GLOB.search(part.replace("?", ""))),
                   len(parts))
        found += _allow_spellings("/".join(parts[:cut]) or "/")
    return list(dict.fromkeys(found))


def _own_settings(src: Path, base: Path, settings: dict, homes: list[Path]) -> _OwnSettings:
    """Everything in ``settings`` (the file ``src``, of the shape :data:`_OPERATOR_DENY_KEYS`, with
    no key :func:`_unknown_key` finds) that keeps something from being read, or ``ValueError``
    naming an entry that cannot be carried:

    * a ``sandbox.filesystem.denyRead`` path, and a ``deny`` or an ``ask`` one unless it is for
      writing only: what it asks about, Claude Code blocks until the operator says yes, and a
      headless leaf has nobody to ask;
    * a ``sandbox.credentials.files`` path, for the Read tool too (:func:`_file_read_rules`), and an
      ``envVars`` name, each in either mode (:data:`_CREDENTIAL_MODES`);
    * a ``permissions.deny`` rule of a tool that reads files. One that takes the whole Read tool
      stops the leaf, which has to read the bundle. An exception (:data:`_EXCEPTION_RULE`:
      ``Read(!<path>)``) denies nothing: it takes a path out of the rules before it in the same
      file, and could take one out of another file's here. It is left out, so the leaf is denied
      more than the operator, and named on stderr;
    * ``permissions.blockReadsOutsideWorkingDirectories``.

    ``sandbox.credentials.preset`` is not carried: the leaf has its ``standard`` without being told.
    A rule of any other tool (``Bash(cat …)``) is about running something, not reading it, and is
    not looked at."""
    permissions, box = settings.get("permissions", {}), settings.get("sandbox", {})
    filesystem, credentials = box.get("filesystem", {}), box.get("credentials", {})
    paths: list[tuple[str, str]] = []       # each with the key it stands in
    rules: list[str] = []
    names: list[str] = []
    tools: list[str] = []
    exceptions: list[str] = []

    def check(fits: bool, key: str, entry, why: str) -> None:
        if not fits:
            shown = _quoted(entry) if isinstance(entry, str) else (
                json.dumps(entry, ensure_ascii=False).replace("<!--", "<! --"))
            raise ValueError(f"{src}: `{key}` lists {shown}, {why}")

    def add_path(key: str, entry, path) -> None:
        check(isinstance(path, str) and path != "" and not re.search(r"[\0\n]", path), key, entry,
              "whose path cannot be carried over to the leaf: it is missing, empty or no string, "
              "or holds a NUL or a line break")
        paths.append((key, path))

    for key in ("denyRead", "deny", "ask"):
        for entry in filesystem.get(key, []):
            held = {"path": entry} if isinstance(entry, str) else entry
            if held.get("access") != "write":
                add_path(f"sandbox.filesystem.{key}", entry, held.get("path"))
    for key in ("files", "envVars"):
        for entry in credentials.get(key, []):
            check(entry.get("mode") in _CREDENTIAL_MODES, f"sandbox.credentials.{key}", entry,
                  "whose `mode` is neither `deny` nor `mask`, so it cannot be carried over to the "
                  "leaf")
    for entry in credentials.get("files", []):
        add_path("sandbox.credentials.files", entry, entry.get("path"))
        rules += _file_read_rules(entry["path"], base, homes)
    for entry in credentials.get("envVars", []):
        name = entry.get("name")
        check(isinstance(name, str) and name != "", "sandbox.credentials.envVars", entry,
              "which names no variable, so it cannot be carried over to the leaf")
        names.append(name)
    for entry in permissions.get("deny", []):
        rule = entry.strip()
        tool = re.match(r"[\w*?]*", rule)[0].casefold()      # may be a pattern: `*`
        reading = [name for name in _READING_TOOLS if fnmatch.fnmatchcase(name, tool)]
        if not reading:
            continue
        parsed = _DENY_RULE.fullmatch(rule)
        check(parsed is not None and not re.search(r"[\0\n]", rule), "permissions.deny", entry,
              "which cannot be carried over to the leaf: it is no `Tool` or `Tool(…)`, or holds "
              "a NUL or a line break")
        if _EXCEPTION_RULE.match(rule):
            exceptions.append(rule)
            continue
        if "read" not in reading:
            tools.append(rule)
            continue
        path = parsed[1] or ""
        check(path.strip().strip("*") != "", "permissions.deny", entry,
              "which takes the whole Read tool from the leaf, and it has to read the bundle: "
              "narrow it to the paths you mean, or take it out")
        # As written, and without the blanks around the path.
        rules += [f"Read({spelled})" for spelled in dict.fromkeys((path, path.strip()))]
    if exceptions:
        print(f"leaves: from your own settings {src}, "
              f"{', '.join(map(_quoted, dict.fromkeys(exceptions)))} NOT carried into the leaf's "
              "policy (an exception to your denies: the leaf stays denied what it gives back)",
              file=sys.stderr)
    return _OwnSettings(src, base, {
        "permissions": {"deny": rules},
        "sandbox": {"filesystem": {"denyRead": [path for _, path in paths],
                                   "allowRead": filesystem.get("allowRead", [])},
                    "credentials": {"envVars": [{"name": n, "mode": "deny"} for n in names]}}},
        [(key, path) for key, path in paths if key != "sandbox.filesystem.denyRead"],
        tools, permissions.get("blockReadsOutsideWorkingDirectories", False))


def _file_read_rules(entry: str, base: Path, homes: list[Path]) -> list[str]:
    """The Read-tool denies for a ``sandbox.credentials.files`` path, which Claude Code itself keeps
    from the commands alone: for the path and for all under it, as it may name a file or a
    directory, now or later. Each as written (a pattern stays one), read literally (``[old]`` is
    then a name), and where links on it lead."""
    found: list[str] = []
    for given in _user_scope_paths(entry, base, homes):
        folded = os.path.normpath(given)
        found += [folded, _rule_path(folded)]
        if not _PATH_GLOB.search(given):
            found += [_rule_path(spelling) for spelling in _spellings(Path(given))]
    rules: list[str] = []
    for written in dict.fromkeys(path.rstrip("/") for path in found):
        if written and not written.endswith("/**"):
            rules.append(_read_rule(written, False))
        rules.append(_read_rule(written.removesuffix("/**"), True))
    return rules


def _operator_denies(homes: list[Path], harness: list[str],
                     read: list[_OwnSettings] | None = None) -> tuple[list[str], ...]:
    """The operator's OWN denies from each Claude Code config dir's ``settings.json`` (#936),
    as ``(denyRead paths, Read rules, allowRead paths, envVars names)``. ``--setting-sources
    project`` drops them, and they only take away, so a confined leaf's seed carries them.

    An ``allowRead`` gives reading back inside a denied region, so one is carried only when it
    is no pattern, lies under a ``denyRead`` of the same file with ``..`` folded, and in each
    spelling (:func:`_allow_spellings`) every link resolves and it meets nothing the harness
    denies (``harness``, from :func:`_harness_read_denies`). A NUL entry is dropped too; each
    drop is named on stderr. Best-effort: a file it cannot read costs these extras, never the
    harness's policy. With ``read``, the files are those instead, read before and with nothing in
    them to drop but an ``allowRead`` (:func:`_read_own_settings`)."""
    paths: list[str] = []
    rules: list[str] = []
    allows: list[str] = []
    names: list[str] = []
    dropped: list[str] = []
    sources = ([(config / "settings.json", config, None) for config in _claude_config_dirs(homes)]
               if read is None else [(own.src, own.base, own.settings) for own in read])
    for src, config, settings in sources:
        try:
            if settings is None:
                if not src.is_file():
                    continue
                settings = json.loads(src.read_text(encoding="utf-8"))
            box = settings.get("sandbox") or {}
            filesystem = box.get("filesystem") or {}
            deny_read, allow_read = filesystem.get("denyRead"), filesystem.get("allowRead")
            env_vars = (box.get("credentials") or {}).get("envVars")
            deny = (settings.get("permissions") or {}).get("deny")
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            print(f"leaves: could not read your own denies from {src} ({exc}); the leaf runs "
                  "under the harness's alone", file=sys.stderr)
            continue
        own: list[str] = []
        # Each entry AS WRITTEN, whitespace and all: `example ` is not `example` (round 9).
        for entry in deny_read if isinstance(deny_read, list) else []:
            if not isinstance(entry, str) or not entry:
                continue
            if "\0" in entry:
                dropped.append(f"denyRead {entry!r}")
                continue
            own += _user_scope_paths(entry, config, homes)
        paths += own
        anchors: list[str] = []
        for path in own:
            with contextlib.suppress(ValueError):   # a path no disk can hold anchors nothing
                if not _PATH_GLOB.search(path):
                    anchors += [os.path.normpath(s) for s in _spellings(Path(path))]
        for entry in allow_read if isinstance(allow_read, list) else []:
            if not isinstance(entry, str) or not entry:
                continue
            for given in _user_scope_paths(entry, config, homes):
                folded = os.path.normpath(given)
                try:   # every spelling, the folded one the seed is written with among them
                    spellings = _allow_spellings(given)
                    carried = (not _PATH_GLOB.search(given) and _at_or_under(folded, anchors)
                               and all(_resolves(spelling) for spelling in spellings)
                               and not any(_meets(denied, spelling) for denied in harness
                                           for spelling in spellings))
                except ValueError:   # a path no disk can hold: it gives nothing back to carry
                    carried = False
                if carried:
                    allows.append(folded)
                else:
                    dropped.append(f"allowRead {entry!r} ({given!r})")
        for rule in deny if isinstance(deny, list) else []:
            if not isinstance(rule, str) or not (m := re.fullmatch(r"Read\((.+)\)", rule.strip())):
                continue
            if "\0" in rule:
                dropped.append(f"deny {rule!r}")
                continue
            rules += _user_scope_read_rules(m.group(1), config)
        for var in env_vars if isinstance(env_vars, list) else []:   # unset for its commands
            if isinstance(var, dict) and var.get("mode") == "deny" and isinstance(
                    var.get("name"), str) and var["name"]:
                names.append(var["name"])
    if dropped:
        print("leaves: from your own settings, "
              f"{', '.join(dict.fromkeys(dropped))} NOT carried into the leaf's policy (a NUL, "
              "or an allowRead that is a pattern, lies outside your own denyRead, passes a link "
              "that cannot be followed or reaches a location the harness denies)",
              file=sys.stderr)
    return paths, rules, allows, names


def _harness_read_denies(policy: dict) -> list[str]:
    """Every path the harness denies reading in ``policy``, by either channel it writes
    (:func:`_deny_credentials`), each as it goes into a rule: what an operator's ``allowRead``
    must not meet (:func:`_meets`). That is the sandbox's ``denyRead`` and what each
    ``Read(...)`` rule in ``permissions.deny`` stands for. ``/proc`` is denied by such a rule
    alone (:data:`_PROC_READ_DENY`).

    A rule stands for its path up to the first component with a wildcard other than ``?``:
    ``/abs`` for ``Read(//abs/**)``, ``Read(//abs)`` and ``Read(//abs/*/*.jsonl)`` alike. It
    stands for that path's physical twin too, as Claude Code applies it there as well
    (:func:`_physical_twin`): a profile linked into ``~/.claude/profiles`` from another disk,
    beside the active one, is denied where it lies by nothing else. What a ``Read`` rule of any
    other shape denies cannot be told, so it stands for ``/``, which meets every path. Another
    tool's rule (``Edit(...)``, ``Bash(...)``) denies no reading and is not compared.

    A rule's path at or under a ``denyRead`` entry is left out: what meets it meets the entry.
    Nearly every one is, and a config dir has one for each past session, thousands on some hosts.
    """
    deny_read = policy["sandbox"]["filesystem"]["denyRead"]
    found: list[str] = []
    for rule in policy["permissions"]["deny"]:
        if rule.partition("(")[0].strip() != "Read":
            continue
        if not (rule.startswith("Read(//") and rule.endswith(")")):
            found.append("/")
            continue
        # Sliced, not matched by a regex: a path may hold a line break, where `.` stops.
        parts = rule[len("Read(/"):-1].split("/")
        cut = next((i for i, part in enumerate(parts) if _PATH_GLOB.search(part.replace("?", ""))),
                   len(parts))
        path = "/".join(parts[:cut]) or "/"
        # Only what comes before a `?` is resolved, so the path as written serves for both.
        found += [path, _physical_twin(path, path) or path]
    return [*deny_read, *(path for path in dict.fromkeys(found)
                          if not _at_or_under(path, deny_read))]


def _carry_operator_denies(policy: dict, project: Path | None = None) -> dict:
    """Add the operator's own denies (:func:`_operator_denies`) to a seeded policy beside the
    harness's (:func:`_deny_credentials`), in place. What the harness denies is read off
    ``policy`` first, while the rules in it are the harness's alone. With ``project``, the directory
    a leaf runs in that may not run without them (the publisher, #929), everything of theirs that
    keeps something from being read, or ``ValueError`` (:func:`_read_own_settings`)."""
    homes = _credential_homes()
    read = None if project is None else _read_own_settings(homes, project)
    box = policy["sandbox"]
    filesystem = box["filesystem"]
    paths, rules, allows, names = _operator_denies(homes, _harness_read_denies(policy), read)
    filesystem["denyRead"] = list(dict.fromkeys(filesystem["denyRead"] + paths))
    if allows:
        filesystem["allowRead"] = list(dict.fromkeys(allows))
    env = box["credentials"]["envVars"]
    have = {var["name"] for var in env}
    env += [{"name": name, "mode": "deny"} for name in dict.fromkeys(names) if name not in have]
    permissions = policy["permissions"]
    rules += [rule for own in read or () for rule in own.tools]
    permissions["deny"] = list(dict.fromkeys(permissions["deny"] + rules))   # the harness's first
    if any(own.block for own in read or ()):
        permissions["blockReadsOutsideWorkingDirectories"] = True
    return policy


# ---- #936: which Check leaves the harness confines -------------------------------------------
# A confined leaf's flag is LITERAL, never a profile's `settings_scope_argv`, which an override
# can empty or widen to `user,…` (the operator's settings would load beside the policy).
_CLAUDE_SCOPE_ARGV = ("--setting-sources", "project")
# Its argv is not read: the harness has no policy for gemini, so it runs only where a recorded
# reason accepts that (:func:`_posture_reason`, #982). codex is read by its own rules and runs
# under a policy of its own (:func:`_codex_confinement`, #981). A Check leaf with NO family is a
# claude one (round-9 sign-off).
_NOT_CLAUDE_FAMILIES = frozenset({"gemini"})
# The ALLOW-LIST (docs 05, "The leaf sandbox"). A Check leaf's CONFIGURED argv is confined
# only when it is, word by word, S1 `claude` or S2 `node` + Claude Code's `cli.js` (each a bare
# name or an absolute path: a relative one runs what the tree under review holds), or S3
# either behind a bare `env` (no option, no `NAME=value`), then only the options below.
# Anything else fails closed. The harness's own flags follow, each opening with an option.
_CLAUDE_CLI_JS = "/@anthropic-ai/claude-code/cli.js"
_CLAUDE_FLAGS = frozenset({"-p", "--print", "--verbose"})            # take no value
_CLAUDE_VALUE_OPTIONS = frozenset({                                   # `--opt V` / `--opt=V`
    "--agent", "--permission-mode", "--model", "--effort", "--output-format", "--max-turns",
    "--append-system-prompt"})
_CLAUDE_LIST_OPTIONS = frozenset({            # `--opt V…` (one or more), or `--opt=V` (one)
    "--allowedTools", "--allowed-tools", "--disallowedTools", "--disallowed-tools"})
# Leaf keys the harness appends as argv words of their own: a `-` value would be an option.
_LEAF_VALUE_KEYS = ("model", "effort", "agent")
# The flow environment a confined leaf is refused under. Only the NAME is ever reported.
_REFUSED_ENV = {
    "CLAUDE_CODE_RESTRICTED": "which stops Claude Code loading the seeded project settings",
    "NODE_OPTIONS": "which hands node options the harness does not read (any value: a list of "
                    "safe ones would be a denylist)",
}

#: The flow environment a claude builder or publisher is refused under, beside
#: :data:`_REFUSED_ENV`: each keeps Claude Code from running the leaf's hooks, the guard's
#: among them. Only the NAME is ever reported.
_UNHOOKED_ENV = {
    "CLAUDE_CODE_SIMPLE": "Claude Code's bare mode, which fires no settings or agent hook",
    "CLAUDE_CODE_SAFE_MODE": "Claude Code's safe mode, which runs only managed hooks and ignores "
                             "`--agents`",
}
#: The permission modes a claude builder or publisher may name: those that keep its policy in
#: force — the deny rules, the sandbox, the instance's ``ask`` rules and the guard hook. A mode
#: joins only on the evidence of the live probe runner
#: (``RealClaudeSandbox.test_a_permission_mode_keeps_the_seed``), run and judged as docs 04
#: "Checking a permission mode by hand" says; for ``auto`` that evidence is recorded on the PR
#: for #1138. ``bypassPermissions`` (what ``--dangerously-skip-permissions`` asks for too)
#: and any mode not listed refuse the leaf; a mode is matched exactly.
_BUILDER_PERMISSION_MODES = frozenset({"default", "acceptEdits", "plan", "dontAsk", "auto"})
#: How an MCP server's tools are named (``mcp__<server>`` / ``mcp__<server>__<tool>``), read
#: without regard to case: neither leaf's ``--allowedTools`` may allow any of them.
_MCP_TOOL = "mcp__"
#: An allow rule of a tool that edits files with something in its parentheses: a path. Read
#: without regard to case.
_EDIT_RULE = re.compile(r"(?is)\s*(?:Edit|Write|MultiEdit|NotebookEdit)\s*\((.*)")
#: Why such a rule refuses a leaf (:func:`_rule_writing_outside`), with the directory it runs in.
_WRITES_OUTSIDE = ("which may let the leaf's commands write outside {} (Claude Code adds the path "
                   "of an `Edit` rule to what its sandbox may write)")
#: A deny rule that is an exception: ``!`` opens its path, as written or after a ``./``, and takes
#: the path out of rules before it. Of any tool, as a deny may name its tool by a pattern (``*``),
#: but for the two whose rules hold a command. One that the leaf would load refuses it
#: (:func:`_exception_rule`), one in the operator's own settings is not carried over
#: (:func:`_own_settings`).
_EXCEPTION_RULE = re.compile(r"\s*(?!(?:Bash|PowerShell)\s*\()[^\s(]+\s*\(\s*(?:\./)*!")
#: Why such a rule refuses a leaf (:func:`_exception_rule`).
_TAKES_OUT = ("an exception that takes a path out of other deny rules, and the harness has not "
              "shown that it leaves those of the leaf's own policy alone")
#: One tool of an ``--allowedTools`` or ``--disallowedTools`` value: a comma or a blank ends it, but
#: not in parentheses, nor a blank before them (``Edit (~/bin/**)``), as :data:`_EDIT_RULE` allows
#: one there too.
_LISTED_TOOL = re.compile(r"(?:\s*\([^)]*\)?|[^\s,(])+")


class _LeafNotSpawned(Exception):
    """A Check leaf the harness will not spawn (#936); the message says why, and ``otherwise``
    what spawning it all the same would have led to."""

    def __init__(self, why: str, otherwise: str = (
            "it would have re-run the bundle's code outside the sandbox policy that keeps your "
            "credentials from it")) -> None:
        super().__init__(why)
        self.otherwise = otherwise


class _LeafUnaccepted(_LeafNotSpawned):
    """One the harness has no confinement for, and no recorded reason accepts running it without
    (#982). ``confinement`` is what it would have run with, for ``pdca doctor``'s row."""

    def __init__(self, why: str, confinement: _Confinement) -> None:
        super().__init__(why)
        self.confinement = confinement


# ---- #981: the policy a codex Check leaf runs under ------------------------------------------
# How long the proof of it may take (:meth:`_CodexPolicy.prove`): one that has not ended by then
# has not shown anything, and counts as failed.
_CODEX_PROOF_SECONDS = 60
# What the proof runs in codex's sandbox: `<shell> -c <this> sh <file> <file>… -- <variable>…`,
# in the shell the leaf's commands get (:func:`_codex_shell`). It prints each file it can read, on
# a line of its own, and the NAME of each variable that is set, never its value.
_CODEX_PROOF = ('while [ "$1" != -- ]; do command cat "$1"; echo; shift; done; shift\n'
                'for name; do eval "[ -z \\"\\${$name+set}\\" ]" || echo "still set: $name"; done')


def _cut_where_closed(path: str) -> str:
    """``path``, or the first part above it that is no directory this process can look into: one
    that is missing, a file, or a directory it may not search. Nothing below such a part can be
    read now, and a deny of it covers whatever appears there."""
    parts = path.split("/")
    for i in range(2, len(parts)):
        above = "/".join(parts[:i])
        if not (os.path.isdir(above) and os.access(above, os.X_OK)):
            return above
    return path


def _codex_denies(paths) -> list[str]:
    """``paths`` (``denyRead`` entries, :func:`_deny_credentials`) as codex's permission profile
    takes them, so that each is denied there where it is denied to a claude leaf. codex-cli
    0.179.0 has bubblewrap mount something unreadable over each one, in turn, and starts no
    command when one of them cannot be mounted. So:

    * a path through a symlink is mounted over as written. bubblewrap follows the link inside the
      root it is still building, where an absolute one leads nowhere. So each goes in where it
      resolves to (:func:`_physical_twin`), which denies it by either path;
    * one that is not there, under a directory the leaf may write (a home below ``/tmp``), is
      denied by an empty file mounted over its first missing part. Two that miss the same part
      (``~/.cargo/credentials.toml`` and ``~/.cargo/credentials``) would be mounted there twice,
      which bubblewrap refuses. And that file stands on the host until the command ends, or for
      good if codex is killed: codex then refuses, in every other command, a path below it, as
      it does one below any file or any directory it may not search. So each goes in as that
      part (:func:`_cut_where_closed`): once, and with nothing but directories above it;
    * one with a glob character is a pattern, matched against FILES only: a directory's own name
      denies nothing in it. So its contents go in too (``/**``);
    * one inside a directory that is itself denied has nowhere to be mounted: that directory is
      an empty read-only one by then. It is denied with the directory, and left out."""
    found: list[str] = []
    for path in paths:
        path = _physical_twin(path, path) or path
        found += ([path, path.rstrip("/") + "/**"] if "?" in path else [_cut_where_closed(path)])
    plain = [path.rstrip("/") + "/" for path in found if "?" not in path]
    return [path for path in dict.fromkeys(found)
            if not any(path != held and path.startswith(held) for held in plain)]


def _codex_shell(path: str | None) -> str:
    """The shell codex-cli 0.179.0 gives a leaf's commands to: this user's own, as the system
    records it and whatever ``$SHELL`` says; in place of one codex does not know, the ``bash`` on
    ``path`` (a ``$PATH``), else the ``zsh``."""
    try:
        import pwd
        own = pwd.getpwuid(os.getuid()).pw_shell
    except (ImportError, KeyError):   # not POSIX, or no entry for this uid
        own = ""
    for shell in (own, shutil.which("bash", path=path), shutil.which("zsh", path=path)):
        if shell and os.path.basename(shell) in ("bash", "zsh", "sh") and os.access(shell, os.X_OK):
            return shell
    return "/bin/sh"


class _CodexPolicy(NamedTuple):
    """The policy a codex Check leaf runs under (#981), and the proof that codex keeps to it.

    codex reads none of the seeded ``.claude/settings.json``, so the policy goes on its argv
    (:meth:`argv`), as a permission profile holding the same deny. A codex too old to know such
    a profile, or one that finds something in its config that overrides it, may run without it
    and say nothing. So the harness reads neither a version nor the argv as proof: before each
    spawn it has codex run a command under the policy, and sees what that command can read
    (:meth:`prove`)."""
    command: str                      # the codex the leaf's argv names
    config: tuple[str, ...]           # the configured argv's own `-c` / `--enable` / `--disable`
    write: bool                       # not under `read-only`
    denied: tuple[str, ...]           # the `denyRead` paths, through :func:`_codex_denies`
    network: tuple[str, ...] = ()     # `network_argv`, when `network_access` is set

    def argv(self, also: tuple[str, ...] = ()) -> list[str]:
        """The policy as codex's options; ``also`` are further paths to deny, for the proof."""
        return [*families.codex_policy_argv(write=self.write, unset=_DENIED_ENV_VARS,
                                            denied=[*self.denied, *also]), *self.network]

    def prove(self, workdir: Path, env: dict[str, str] | None) -> None:
        """Raise :class:`_LeafNotSpawned` unless codex, started as the leaf is (its command, its
        configuration, its cwd ``workdir`` and its environment ``env``, None for this process's),
        puts the policy in force: ``codex sandbox`` runs a command under it, with no model call,
        that must be able to read a file in ``workdir`` and must not be able to read one of the
        harness's own that the policy denies beside the credentials. When the policy holds a
        pattern, one that is denied by a pattern must be unreadable too. No variable of
        :data:`_DENIED_ENV_VARS` may be set for the command. Two things can put one back: an
        operator's own ``shell_environment_policy.set``, and a file the shell reads whenever it
        starts (``$BASH_ENV``, ``~/.zshenv``, and in codex's sandbox ``~/.bashrc``, where bash
        takes itself for a remote shell). So the command runs in the shell the leaf's own get.

        Refused first: a denied path that holds the leaf's cwd or its ``$PDCA_TARGET``. The leaf
        could not work there, and codex may let what grants the directory win over the deny."""
        flow = os.environ if env is None else env
        for what, where in (("working directory", str(workdir)),
                            ("target", flow.get("PDCA_TARGET", ""))):
            for spelling in _spellings(Path(where)) if where else ():
                for path in self.denied:
                    if _reaches(path, spelling):
                        raise _LeafNotSpawned(f"its {what} {where} is {path} or lies in it, which "
                                              "the policy denies reading")
        try:
            with tempfile.TemporaryDirectory(prefix="pdca-codex-proof-") as own, \
                    tempfile.NamedTemporaryFile("w", dir=workdir, prefix=".pdca-proof-",
                                                encoding="utf-8") as readable:
                readable.write(allowed := secrets.token_hex(16))
                readable.flush()
                secret = secrets.token_hex(16)
                denied = [Path(own) / "denied"]
                if any("?" in path for path in self.denied):
                    denied.append(Path(own) / "denied[1]")
                for directory in denied:
                    directory.mkdir()
                    (directory / "secret").write_text(secret, encoding="utf-8")
                rc, out, err = self._run([
                    self.command, "sandbox", *self.config,
                    *self.argv(tuple(_codex_denies(_rule_path(str(one)) for one in denied))), "--",
                    _codex_shell(flow.get("PATH")), "-c", _CODEX_PROOF, "sh",
                    *(str(directory / "secret") for directory in denied), readable.name, "--",
                    *_DENIED_ENV_VARS], workdir, env)
        except OSError as exc:
            raise _LeafNotSpawned("the harness could not run `codex sandbox` to show that codex "
                                  f"puts the leaf's policy in force ({exc})") from exc
        if secret in out + err:
            raise _LeafNotSpawned(
                "this codex does not put the leaf's policy in force: under it, `codex sandbox` "
                "could still read a file the policy denies. Either codex is too old for permission "
                "profiles, so update it, or a configuration of its own replaces the policy")
        if rc or allowed not in out:
            said = " / ".join(err.strip().splitlines()[-3:])[-600:] or "nothing"
            blind = "" if allowed in out else ", without reading a file in its cwd"
            raise _LeafNotSpawned(
                "codex could not run a command under the leaf's policy: `codex sandbox` ended "
                f"with exit {rc}{blind}. It said: {said}. {self._advice(flow.get('PATH'))}")
        if still := re.findall(r"^still set: (\w+)$", out, re.MULTILINE):
            raise _LeafNotSpawned(
                f"codex leaves {', '.join(f'`{name}`' for name in still)} set for the leaf's "
                "commands, although the policy unsets it: take it out of "
                "`shell_environment_policy` in your codex config, or out of a file your shell "
                "reads whenever it starts (`$BASH_ENV`, `~/.bashrc`, `~/.zshenv`)")

    def _advice(self, path: str | None) -> str:
        """What to do about a `codex sandbox` that failed. What it said is quoted beside this,
        and is not interpreted here: the causes differ, and so does what to do. One is looked up
        (``path`` is the leaf's ``$PATH``), since codex then names only a file it could not
        start: codex itself lies where the policy denies reading."""
        exe = os.path.realpath(shutil.which(self.command, path=path) or os.sep)
        for denied in self.denied:
            if _reaches(denied, exe):
                return (f"codex itself is installed in {denied}, which the policy denies reading, "
                        "and its sandbox has to start it from there: install codex elsewhere, as "
                        "npm does, and let the leaf's `argv` name that one")
        return ("If that is about a configuration key, such as `default_permissions`, this codex "
                "is too old for the policy: update it. If it is about a namespace, codex's sandbox "
                "cannot start on this host. If it is about a path, a file or a directory, codex "
                "cannot deny a location here as the policy asks: see docs 11")

    @staticmethod
    def _run(argv: list[str], cwd: Path, env: dict[str, str] | None) -> tuple[int, str, str]:
        """Run the proof's command: ``(exit code, stdout, stderr)``. In a session of its own, all
        of which is killed when it does not end in time or the run is interrupted: codex may be a
        launcher whose own child holds the pipes."""
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace",
                                start_new_session=os.name == "posix")
        deadline = time.monotonic() + _CODEX_PROOF_SECONDS
        try:
            while True:
                progress.raise_if_cancelled("codex sandbox")   # its Check round was (#1043)
                try:
                    out, err = proc.communicate(timeout=0.5)
                    return proc.returncode, out, err
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise _LeafNotSpawned(
                            "`codex sandbox`, run to show that codex puts the leaf's policy in "
                            f"force, did not end within {_CODEX_PROOF_SECONDS} seconds") from None
        except BaseException:
            with contextlib.suppress(OSError, AttributeError):   # no `killpg` off POSIX
                os.killpg(proc.pid, signal.SIGKILL)
            proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.communicate(timeout=5)
            raise


class _Confinement(NamedTuple):
    """The spawn's one reading of a Check leaf (:func:`_check_leaf_confinement`). One that is
    neither ``confined`` nor holds a ``codex`` policy is not confined by the harness: it runs
    because ``accepted`` says why, and §6 says that it did (#982)."""
    confined: bool                    # always seeded, `_CLAUDE_SCOPE_ARGV`, `profile` pinned
    profile: families.FamilyProfile   # what drives the spawn (`_invoke`'s ``profile``)
    deny_always: bool = False         # seeded #935's deny even when nothing is granted
    codex: _CodexPolicy | None = None   # a codex leaf's own policy, `profile` pinned (#981)
    leaf: LeafConfig | None = None      # …and the leaf to spawn, its sandbox mode off its argv
    accepted: str = ""                  # an unconfined leaf's `posture_reason` (#982)


def _quoted(word: str) -> str:
    """An argv word as a refusal names it: quoted, a control character escaped, and unable to
    pose as a status marker the harness reads back."""
    return json.dumps(word, ensure_ascii=False).replace("<!--", "<! --")


def _not_allowed(words: list[str], i: int) -> str:
    return (f"argv[{i}] {_quoted(words[i])} is not part of a command the harness can confine: "
            "it confines only `claude`, or `node` running Claude Code's `cli.js` (each a bare "
            "name or an absolute path), or either behind a bare `env`, then only the options "
            "docs 05 lists")


def _missing_value(option: str) -> str:
    return (f"the option {_quoted(option)} is missing its value: nothing follows it, or what "
            "does is empty or opens with `-`, which makes it an option, not a value")


def _value(word: str) -> bool:
    return bool(word) and not word.startswith("-")


def _unconfinable_argv(words: list[str], optional: frozenset[str] = frozenset()) -> str:
    """Why ``words``, a Check leaf's CONFIGURED argv, is none of the allowed shapes, or ``""``
    when it is one. Word by word, no shell parsing; the first word that does not fit is named,
    with its index. ``optional`` names further options this leaf may have, each taking one value
    or none (``--opt``, ``--opt V``, ``--opt=V``): none for a Check leaf."""
    if not words:
        return "its configured argv is empty, so it names no command the harness can confine"
    i = 0
    if words[0] == "env":                            # S3: a bare `env`, then S1 or S2
        if len(words) == 1 or words[1].startswith("-") or "=" in words[1]:
            return _not_allowed(words, min(1, len(words) - 1))
        i = 1
    entry, script = words[i], (words[i + 1] if i + 1 < len(words) else "")
    if "/" in entry and not entry.startswith("/"):   # relative: from the tree under review
        return _not_allowed(words, i)
    if os.path.basename(entry) == "claude":          # S1
        i += 1
    elif os.path.basename(entry) == "node":          # S2
        if not (script.startswith("/") and script.endswith(_CLAUDE_CLI_JS)):
            return _not_allowed(words, i + 1 if script else i)
        i += 2
    else:
        return _not_allowed(words, i)
    while i < len(words):
        word = words[i]
        name, eq, value = word.partition("=") if word.startswith("--") else (word, "", "")
        if word in _CLAUDE_FLAGS:
            i += 1
        elif word in optional:
            i += 2 if i + 1 < len(words) and _value(words[i + 1]) else 1
        elif name not in _CLAUDE_VALUE_OPTIONS | _CLAUDE_LIST_OPTIONS | optional:
            return _not_allowed(words, i)            # an unlisted option, `--`, a positional
        elif eq:                                     # `--opt=V`: one value, in the word itself
            if not _value(value):
                return _missing_value(name)
            i += 1
        elif i + 1 == len(words) or not _value(words[i + 1]):
            return _missing_value(word)
        else:
            i += 2
            while name in _CLAUDE_LIST_OPTIONS and i < len(words) and _value(words[i]):
                i += 1                               # a list option's further values
    return ""


def _option_values(words: list[str], option: str) -> list[str]:
    """Every value ``option`` takes in ``words``, an argv :func:`_unconfinable_argv` passed:
    ``--opt=V`` holds one, ``--opt V…`` one or more."""
    found: list[str] = []
    i = 0
    while i < len(words):
        if words[i].startswith(option + "="):
            found.append(words[i][len(option) + 1:])
        elif words[i] == option:
            while i + 1 < len(words) and _value(words[i + 1]):
                i += 1
                found.append(words[i])
        i += 1
    return found


def _leads_inside(path: str, root: Path) -> bool:
    """Whether the path of a permission rule leads into ``root``, the directory the rule is read
    from: ``//x`` is absolute, ``~/x`` under each home, anything else (``/x`` too) under ``root``.
    Its part before the first pattern is followed as the kernel does, and with ``..`` taken out
    first. False as well when that can't be told: another user's home, a variable, a ``..`` after
    a pattern, a path no disk can hold."""
    if path.startswith("//"):
        bases, rest = [Path("/")], path
    elif path == "~" or path.startswith("~/"):
        bases, rest = _credential_homes(), path[1:]
    elif path.startswith(("~", "$")):
        return False
    else:
        bases, rest = [root], path
    parts = rest.lstrip("/").split("/")
    cut = next((i for i, part in enumerate(parts) if _PATH_GLOB.search(part)), len(parts))
    if ".." in "/".join(parts[cut:]):
        return False
    inside = os.path.realpath(root)
    try:
        return bool(bases) and all(
            _at_or_under(os.path.realpath(spelled), [inside])
            for named in (os.path.join(base, *parts[:cut]) for base in bases)
            for spelled in (named, os.path.abspath(named)))
    except (OSError, ValueError):
        return False


def _rule_writing_outside(rules, root: Path) -> str:
    """The first of ``rules``, permission rules that allow something, that would let the commands
    of a leaf running in ``root`` write outside it, or ``""``: Claude Code adds the path of an
    ``Edit(<path>)`` allow rule to what its sandbox may write (2.1.358, the settings schema on
    ``sandbox.filesystem.allowWrite``). Any other tool that edits files is read the same way. A
    bare ``Edit`` names no path and adds none."""
    for rule in rules:
        if found := _EDIT_RULE.match(rule):
            path = re.sub(r"\)\s*\Z", "", found[1]).strip()
            # As written, and with the escapes of a rule (`\(`) taken out.
            if not all(_leads_inside(spelled, root) for spelled in (path, path.replace("\\", ""))):
                return rule
    return ""


def _exception_rule(rules) -> str:
    """The first of ``rules``, permission rules that deny something, that is an exception
    (:data:`_EXCEPTION_RULE`), or ``""``. Claude Code's documentation says that one reaches only the
    rules of its own source (a settings file, ``--disallowedTools``), and none whose path is
    absolute, as in the harness's own denies (code.claude.com/docs/en/permissions, "Special
    characters and `!` negation"). No run of the harness has shown that, so it is not relied on."""
    return next(filter(_EXCEPTION_RULE.match, rules), "")


def _seed_undoing_argv(leaf: LeafConfig, optional: frozenset[str] = frozenset(),
                       root: Path | None = None) -> str:
    """Why the CONFIGURED argv or keys of ``leaf``, a claude leaf the driver hands its policy by
    flag (the Do builder, #1054; the publisher, #929), could undo that policy, or ``""``.

    First the shapes a confined Check leaf may have (:func:`_unconfinable_argv`, docs 05 "The
    leaf sandbox"; ``optional`` as there): no ``--settings``, ``--setting-sources``,
    ``--agents``, ``--dangerously-skip-permissions`` or wrapper, since only the driver hands
    Claude Code settings. Then no MCP tool (:data:`_MCP_TOOL`) among what ``--allowedTools`` /
    ``--allowed-tools`` allow: the driver starts no MCP server and allows none. With ``root``,
    the directory the leaf runs in (given for the publisher alone), no rule there that lets its
    commands write outside it (:func:`_rule_writing_outside`) either, and no exception among what
    ``--disallowedTools`` / ``--disallowed-tools`` deny (:func:`_exception_rule`). Then a
    ``--permission-mode`` of :data:`_BUILDER_PERMISSION_MODES`, and no ``model`` / ``effort`` /
    ``agent`` key opening with ``-``. Word by word, no shell parsing."""
    words = [str(word) for word in leaf.argv]
    if why := _unconfinable_argv(words, optional):
        return why
    for option in ("--allowedTools", "--allowed-tools"):
        for listed in _option_values(words, option):
            # Split on every comma and blank, a rule's parentheses not spared: a piece that
            # merely could be read as an MCP tool refuses too (fail closed).
            for tool in re.split(r"[\s,]+", listed):
                if tool.lower().startswith(_MCP_TOOL):
                    return (f"its `{option}` allows the MCP tool {_quoted(tool)}: an MCP "
                            "server runs outside the leaf's sandbox and no `Edit` deny "
                            "covers its tools, so the driver starts none "
                            "(`--strict-mcp-config`) and allows none")
            if root is not None and (
                    rule := _rule_writing_outside(_LISTED_TOOL.findall(listed), root)):
                return (f"its `{option}` allows {_quoted(rule)}, {_WRITES_OUTSIDE.format(root)}: "
                        "take it out, or name the tool with no path")
    for option in ("--disallowedTools", "--disallowed-tools") if root is not None else ():
        for listed in _option_values(words, option):
            if rule := _exception_rule(_LISTED_TOOL.findall(listed)):
                return f"its `{option}` lists {_quoted(rule)}, {_TAKES_OUT}: take it out"
    for mode in _option_values(words, "--permission-mode"):
        if mode not in _BUILDER_PERMISSION_MODES:
            return (f"its `--permission-mode` {_quoted(mode)} is not one of "
                    f"{', '.join(sorted(_BUILDER_PERMISSION_MODES))}, which keep the seeded "
                    "deny rules in force")
    for name in _LEAF_VALUE_KEYS:
        if str(getattr(leaf, name, "") or "").startswith("-"):
            return (f"its `{name}` key opens with `-`, so the harness would hand Claude Code "
                    "an option where it passes that key's value")
    return ""


def _unconfinable_env(environ) -> str:
    """Why the flow's environment would keep a confined leaf from the seeded policy
    (:data:`_REFUSED_ENV`), or ``""``. Names the variable, never its value."""
    for name, why in _REFUSED_ENV.items():
        if environ.get(name):
            return f"the flow's environment sets `{name}`, {why}; unset it for the flow"
    return ""


def _names_claude_code(argv: list[str]) -> bool:
    """Whether a piece of ``argv`` (each word split on whitespace, no shell parsing) has
    basename ``claude`` or names Claude Code's npm package. It decides a warning, and that a
    publisher with no ``family`` is read as Claude Code (#929)."""
    return any(os.path.basename(piece) == "claude" or "@anthropic-ai/claude-code" in piece
               for word in argv for piece in str(word).split())


def _codex_elsewhere(environ) -> str:
    """What in the flow would run a codex leaf's commands somewhere the policy's proof does not
    look, or ``""`` (#981): a variable under :data:`families.CODEX_EXECUTOR_ENV_PREFIX`, named and
    never its value, or a :data:`families.CODEX_EXECUTOR_FILE` in codex's home. ``codex sandbox``
    runs here whatever they say. codex reads an empty variable as an unset one."""
    prefix = families.CODEX_EXECUTOR_ENV_PREFIX
    if names := sorted(name for name, value in environ.items()
                       if value and name.startswith(prefix)):
        return (f"the flow's environment sets {', '.join(f'`{name}`' for name in names)}, and "
                f"codex's `{prefix}*` variables can send the leaf's commands to an executor the "
                f"harness cannot check; unset {'it' if len(names) == 1 else 'them'} for the flow")
    named = environ.get("CODEX_HOME")
    for home in [Path(named)] if named else [h / ".codex" for h in _credential_homes()]:
        if os.path.lexists(home / families.CODEX_EXECUTOR_FILE):
            return (f"{home / families.CODEX_EXECUTOR_FILE} declares executors the harness cannot "
                    "check, and the leaf could send its commands to one; move it away for the flow")
    return ""


def _codex_confinement(cfg: Config, leaf: LeafConfig) -> _Confinement:
    """The reading of a codex Check leaf (#981): confined under :class:`_CodexPolicy`, on the
    built-in codex profile, or :class:`_LeafNotSpawned`. Its configured argv must be one the
    policy can be put on (:func:`families.codex_check_argv`), its commands must run here
    (:func:`_codex_elsewhere`), and the deny must be built. What this cannot tell, whether codex
    keeps to the policy, :meth:`_CodexPolicy.prove` does at the spawn."""
    read = families.codex_check_argv(leaf.argv)
    if read.why:
        raise _LeafNotSpawned(read.why)
    if str(leaf.model or "").startswith("-"):   # the one key codex is handed as a word of its own
        raise _LeafNotSpawned("its `model` key opens with `-`, so the harness would hand codex an "
                              "option where it passes that key's value")
    if why := _codex_elsewhere(os.environ):
        raise _LeafNotSpawned(why)
    try:
        denied = _codex_denies(_deny_credentials({})["sandbox"]["filesystem"]["denyRead"])
    except Exception as exc:  # noqa: BLE001 — as a failed seed: no deny, no leaf
        raise _LeafNotSpawned("the harness could not build the sandbox policy the leaf must run "
                              f"under ({type(exc).__name__}: {exc})") from exc
    pinned = families.BUILTIN["codex"]
    _note_ignored_overrides("codex", cfg.families.get("codex") or {}, pinned)
    if not read.write:   # `--add-dir` grants writing: such a leaf reads its target without it
        pinned = replace(pinned, grounding_flag="")
    return _Confinement(
        False, pinned, leaf=replace(leaf, argv=list(read.argv)),
        codex=_CodexPolicy(read.argv[0], read.config, read.write, tuple(denied),
                           tuple(_sandbox_argv(cfg, pinned, seeded=False))))


def _note_ignored_overrides(family: str, table: dict, pinned: families.FamilyProfile,
                            whose: str = "this Check leaf") -> None:
    """One stderr line naming each profile field ``[families.<family>]`` (``table``) sets, to
    the built-in's own value or not: a confined leaf ignores them all."""
    ignored = [key for key in table if key in vars(pinned) and key != "name"]
    if ignored:
        print(f"leaves: [families.{family}] {', '.join(ignored)} ignored for {whose}: "
              "the harness confines it to its seeded sandbox policy, so it runs on the "
              f"built-in {pinned.name} profile"
              + ("" if pinned.name != "generic" else ", with no Claude Code flags of its own (set "
                 "`family = \"claude\"` to run on claude's)") + " (#936)", file=sys.stderr)


def _posture_reason(cfg: Config) -> str:
    """The recorded ``[leaves.sandbox] posture_reason``, stripped; ``""`` for none, which anything
    but a string with text in it is (#917). ``pdca doctor`` and the spawn both ask here."""
    reason = getattr(cfg, "leaf_posture_reason", "")
    return reason.strip() if isinstance(reason, str) else ""


def _check_leaf_confinement(cfg: Config, leaf: LeafConfig) -> _Confinement:
    """Whether the harness confines this Check reviewer or advisory (#936): the ONE reading of
    the leaf that decides its seed, its scope flag and the profile it spawns with.

    * ``claude``, or no family: confined on the built-in claude profile when its configured
      argv is an allowed shape (:func:`_unconfinable_argv`); otherwise :class:`_LeafNotSpawned`
      names the word. An unlisted launcher or option is refused by design.
    * codex: confined under a policy of its own, or refused (:func:`_codex_confinement`, #981).
    * gemini (:data:`_NOT_CLAUDE_FAMILIES`): not confined, its argv not read.
    * any other family: confined in an allowed shape, on the built-in generic profile;
      otherwise not confined, but always seeded #935's deny (``deny_always``).

    A leaf that is not confined runs only where ``[leaves.sandbox] posture_reason`` accepts it
    (:func:`_posture_reason`), else :class:`_LeafUnaccepted` (#982). The reason accepts nothing
    else: a claude or codex leaf refused above stays refused. One whose argv names Claude Code
    gets one stderr warning either way.

    A confined leaf is still refused for a leaf value opening with ``-``
    (:data:`_LEAF_VALUE_KEYS`) or a refused flow variable (:func:`_unconfinable_env`). It spawns
    on the BUILT-IN profile: every profile field that adds argv can be overridden, and lands
    after the argv read here."""
    resolved = cfg.profile(leaf)
    key = (leaf.family or "").strip().lower() or "claude"   # none: a claude one, its table too
    if key == "codex":
        return _codex_confinement(cfg, leaf)
    argv = [str(word) for word in leaf.argv]
    at_its_word = key in _NOT_CLAUDE_FAMILIES
    why = "" if at_its_word else _unconfinable_argv(argv)
    if why and key == "claude":
        raise _LeafNotSpawned(why)
    if at_its_word or why:
        if _names_claude_code(argv):
            print("leaves: this Check leaf's command names Claude Code, but the harness does "
                  "not confine it to the seeded sandbox policy: set `family = \"claude\"` on it "
                  "(docs 05, the leaf sandbox)", file=sys.stderr)
        accepted = _posture_reason(cfg)
        unconfined = _Confinement(False, resolved, deny_always=not at_its_word, accepted=accepted)
        if not accepted:
            raise _LeafUnaccepted(
                f"the harness cannot confine a leaf of family {_quoted(leaf.family.strip())}"
                + (" with this command" if why else "")
                + ", and no `[leaves.sandbox] posture_reason` accepts running it without (run it "
                "as a claude or codex leaf, or record in that key why you accept it; docs 05, "
                "the leaf sandbox)", unconfined)
        return unconfined
    return _Confinement(True, _pinned_profile(cfg, leaf, key))


def _pinned_profile(cfg: Config, leaf: LeafConfig, key: str,
                    whose: str = "this Check leaf") -> families.FamilyProfile:
    """The BUILT-IN profile a leaf of family ``key``, its configured argv already read
    (:func:`_unconfinable_argv`), runs on under a seeded policy: a Check leaf (#936) and a plan
    advisory (:func:`_plan_leaf_profile`, #1069) alike. Raises :class:`_LeafNotSpawned` for a leaf
    value opening with ``-`` (:data:`_LEAF_VALUE_KEYS`) or a refused flow variable
    (:func:`_unconfinable_env`). ``whose`` names the leaf in the line on ignored overrides."""
    for name in _LEAF_VALUE_KEYS:
        if str(getattr(leaf, name, "") or "").startswith("-"):
            raise _LeafNotSpawned(f"its `{name}` key opens with `-`, so the harness would hand "
                                  "Claude Code an option where it passes that key's value")
    if why := _unconfinable_env(os.environ):
        raise _LeafNotSpawned(why)
    pinned = families.BUILTIN["claude" if key == "claude" else "generic"]
    _note_ignored_overrides(key, cfg.families.get(key) or {}, pinned, whose)
    return pinned


def _plan_leaf_seeded(cfg: Config, leaf: LeafConfig) -> bool:
    """Whether the plan runner seeds this plan advisory its policy
    (:func:`_seed_plan_sandbox_settings`): a claude one, whatever ``[families.claude]`` says, and
    one of any other family that declares a ``settings_scope_argv``."""
    return ((leaf.family or "").strip().lower() == "claude"
            or bool(cfg.profile(leaf).settings_scope_argv))


def _plan_leaf_profile(cfg: Config, leaf: LeafConfig) -> families.FamilyProfile:
    """The profile a plan advisory spawns with, or :class:`_LeafNotSpawned` (#1069): the ONE
    reading the plan runner and its ``pdca doctor`` row share.

    One the runner seeds (:func:`_plan_leaf_seeded`) is held to what a confined Check leaf is
    (#936), by the same code: its configured argv is an allowed shape
    (:func:`_unconfinable_argv`), then :func:`_pinned_profile`. So nothing in its command, its
    keys, its family table or the flow's environment can keep the seed from holding. Any other
    (codex, gemini, one with no ``family``) is seeded nothing that could be undone: it runs on its
    own profile, and its doctor row says that it is not confined."""
    if not _plan_leaf_seeded(cfg, leaf):
        return cfg.profile(leaf)
    key = (leaf.family or "").strip().lower()
    try:
        if why := _unconfinable_argv([str(word) for word in leaf.argv]):
            raise _LeafNotSpawned(why)
        pinned = _pinned_profile(cfg, leaf, key, "this plan advisory")
    except _LeafNotSpawned as exc:
        raise _LeafNotSpawned(str(exc), "it would have reviewed the brief outside the sandbox "
                              "policy that keeps your credentials from it") from None
    return replace(pinned, settings_scope_argv=_CLAUDE_SCOPE_ARGV)


def _sandbox_argv(cfg: Config, profile: families.FamilyProfile, *,
                  seeded: bool, confined: bool = False) -> list[str]:
    """Every sandbox flag this leaf's family needs, for the grants the instance opted into.

    ``seeded`` gates ONLY the claude confinement flag, never the codex network grant. The
    two depend on entirely different things, and conflating them breaks one of them:

    * the confinement flag (:func:`_settings_scope_argv`) is meaningless AND DANGEROUS
      without the seeded settings file on disk — it drops the operator's ambient sandbox in
      favour of a project scope that does not exist, leaving the leaf wholly unconfined
      (#290). A failed seed therefore withholds it: fail closed.
    * the codex network grant rides on ``argv``, and codex never reads that file at all, so
      a failed write says nothing about it. Gating it on ``seeded`` would silently kill a
      codex leaf's Docker access because of a claude-shaped failure it has no stake in.

    Two grants, two shapes, because the vendors' sandboxes differ and neither is strictly
    tighter (#291) — so they are separate opt-ins, each named for what it actually does:

    * ``[leaves.sandbox] unsandboxed_commands`` (claude) — a NAMED command leaves the sandbox
      entirely; every other command stays confined. Realized by the seeded ``excludedCommands``
      + the confinement flags from :func:`_settings_scope_argv`.
    * ``[leaves.sandbox] network_access`` (codex) — its sandbox has no
      per-command escape, and its docker-socket denial is **seccomp, not filesystem** (a relayed
      socket in a granted writable dir is still refused), so only opening the network layer
      works. That frees the socket/network layer for EVERY command in the leaf, while the
      filesystem stays confined for every command. It cannot be scoped to one command, which is
      exactly why it does not ride on ``unsandboxed_commands`` — that key promises "only these
      commands leave the sandbox", and this would not keep the promise.

    claude deliberately takes no ``network_argv``: it scopes network by DOMAIN instead
    (``allowedDomains``, #277), which is strictly better where it exists.
    """
    argv = _settings_scope_argv(cfg, profile, confined=confined) if seeded else []
    if cfg.leaf_network_access and profile.network_argv:
        argv += list(profile.network_argv)
    return argv


def _settings_scope_argv(cfg: Config, profile: families.FamilyProfile, *,
                         confined: bool = False) -> list[str]:
    """Flags confining the leaf to the settings the harness SEEDS — nothing of the operator's.

    A Check leaf the harness confines (#936) ALWAYS gets :data:`_CLAUDE_SCOPE_ARGV`; any other
    only when an exemption is granted, and only for a family that has such a flag (claude:
    ``--setting-sources project``). Without it the seeded ``sandbox.excludedCommands`` is a
    floor rather than a ceiling: array settings CONCATENATE across scopes and the union is
    monotonic, so the operator's own ``~/.claude/settings.json`` exemptions merge into the
    leaf and nothing can remove them (PR #288 review). Dropping the user scope also stops the
    operator's ``permissions`` and ``allowedDomains`` riding in the same way.

    The cost is that the leaf no longer sees user-scope settings at all, so an instance whose
    **auth** lives there (``apiKeyHelper``, ``env.ANTHROPIC_API_KEY``) must move it into the
    environment. That fails loudly at leaf start — and now lands in ``check-*.error.log``.
    """
    if confined:
        return list(_CLAUDE_SCOPE_ARGV)
    if cfg.leaf_unsandboxed_commands and profile.settings_scope_argv:
        return list(profile.settings_scope_argv)
    return []


def _seed_sandbox_settings(cfg: Config, sandbox: Path, profile: families.FamilyProfile, *,
                           confined: bool = False, deny_always: bool = False) -> bool:
    """Carry the sandbox capabilities a Check needs into the leaf sandbox (#261, #277).

    Claude Code loads **project** settings from ``.claude/settings.json`` relative to the
    subprocess cwd — the same walk-up that finds ``.claude/agents`` (#161). The reviewer /
    advisory leaves run in a temp cwd, so the rendered project's ``.claude/settings.json``
    is invisible to them and its ``sandbox`` policy silently does not apply. Two capabilities
    a Check legitimately needs are denied as a result:

    * ``network.allowLocalBinding`` (#261) — without it the leaf's Bash tool runs under
      Claude Code's bubblewrap+seccomp sandbox where ``TcpListener::bind("127.0.0.1:0")``
      fails ``Operation not permitted``, so every loopback-socket runtime test panics before
      its assertion and C2/C4/T3 can only ever be *provisional*.
    * ``network.allowedDomains`` (#277) — a red→green re-run that fetches packages needs its
      hosts. Blocked, that re-run cannot run in the leaf. (It was added for the reviewer's
      closed-PR search, which Plan does now, #575.)

    Separately, a **Docker-backed conformance gate** (a live etcd/TiKV/FDB cluster via
    ``docker compose``) is denied the docker socket inside the sandbox even on a Docker-capable
    host, so its runtime evidence can never be earned at Check and always defers to a
    human-run confirmer — the process gets burdensome exactly where it should be mechanical
    (#276). The fix is NOT a socket-wide grant (``allowAllUnixSockets`` would hand *every*
    Bash line the leaf writes access to *every* unix socket — and a root-owned docker daemon
    is root-adjacent). It is a **named-command exemption**: ``[leaves.sandbox]
    unsandboxed_commands`` in pdca.toml lists the conformance commands, and only those run
    outside the sandbox. Everything else the leaf does stays confined — which holds only
    because the exemption ships with ``allowUnsandboxedCommands: false`` beside it; the list
    is a *ceiling*, not a floor (see below).

    That list is **harness-owned on purpose**. This function never copies the project's own
    ``sandbox.excludedCommands`` — that is the operator's *gate* workaround, and inheriting it
    would let the leaf run whatever the operator exempted for CI (PR #268). A leaf's exemption
    is declared once, deliberately, in pdca.toml.

    **Seeded through an ALLOW-LIST of individual keys** (:data:`_SEEDED_NETWORK_KEYS`), never
    by copying the ``sandbox`` block, and never the project's ``permissions``. Each wider copy
    would hand the leaf a capability its ``tools:`` frontmatter does not grant:
    ``permissions.allow`` carries ``Edit``/``Write``, and ``sandbox.excludedCommands`` — which
    docs 05 recommends to a project as the workaround for its *gates* — makes the named command
    bypass the sandbox **entirely**, so a reviewer could run the test runner unconfined (PR #268
    review). Widening the seed means adding a key here, deliberately — not loosening the copy.

    **Every seed also carries the harness's credential deny** (#935, :func:`_deny_credentials`):
    ``sandbox.filesystem.denyRead``, ``sandbox.credentials.envVars`` and ``permissions.deny``
    ``Read(...)`` rules. Those ``Read`` rules are the only ``permissions`` the seed writes, and
    they are deny-only — they narrow the leaf, never widen it — so the allow-list rule above
    still holds for every grant. Its ``sandbox`` blocks bind wherever the sandbox runs: an
    exemption seed turns it on (below), while a network-only seed leaves ``enabled`` to the
    operator's own scope. The ``Read`` rules bind the model's Read tool either way.

    Each key is **value-filtered**, so a present-but-empty grant seeds nothing: that is how a
    grant stays OFF by default (the shipped ``allowedDomains: []`` documents the knob without
    enabling it). Nothing granted at all ⇒ no file written, unless the leaf is ``confined``
    (#936, :func:`_check_leaf_confinement`: ALWAYS seeded, the sandbox on and fail-closed, the
    operator's own denies carried, and NOT spawned when that fails) or ``deny_always`` (the
    deny alone; a network grant only for a family with a scope flag).

    The two sources are **independent**. The network grants are the project's, read from its
    ``.claude/settings.json`` best-effort; the command exemptions are the harness's, read from
    ``pdca.toml``. An absent or unparseable settings file costs the network grant and nothing
    else — it must never suppress a pdca.toml exemption (PR #288 review). Best-effort
    throughout, like the agent seeding: any read/parse/write error degrades to a no-op, never
    an aborted Check — and so does any failure while building the credential deny, of
    whatever kind: the seed is then not written, and the fallback at the end applies.

    Scope: this covers the reviewer / advisory **leaves**. Gate commands are plain
    subprocesses of ``pdca`` and inherit the operator's ambient sandbox instead (docs 05).
    The **codex** family sandbox is not configured by this file at all — it reads none of it. Its
    policy, the credential deny included, rides on ``argv`` instead (#981, :class:`_CodexPolicy`),
    and so does its grant: ``[leaves.sandbox] network_access`` opens its socket/network layer,
    which is the only thing that reaches the docker socket *or* api.github.com there (#291,
    :func:`_sandbox_argv`).
    """
    src = cfg.root / ".claude" / "settings.json"
    granted: dict = {}

    # The NETWORK grants are the project's (claude reads them from its own settings.json), so
    # they are read from there — best-effort. An absent or unparseable file means no network
    # grant, and nothing more: it must not suppress the harness-owned exemptions below. A
    # deny-only seed is granted none (#936).
    if src.is_file() and not (deny_always and not profile.settings_scope_argv):
        try:
            settings = json.loads(src.read_text(encoding="utf-8"))
            network = (settings.get("sandbox") or {}).get("network") or {}
            net_granted = {key: network[key] for key, valid in _SEEDED_NETWORK_KEYS.items()
                           if key in network and valid(network[key])}
            if net_granted:
                granted["network"] = net_granted
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            print(f"leaves: could not read sandbox settings from {src} ({exc}); the leaf gets "
                  "no network grant", file=sys.stderr)

    # A leaf's sandbox EXEMPTIONS are HARNESS-owned — `[leaves.sandbox] unsandboxed_commands`
    # in pdca.toml (#276) — and NEVER this settings file's own ``excludedCommands``, which is
    # the operator's *gate* workaround and must not be inherited by a leaf (#268). Because
    # they are the harness's, they must not depend on the project having (or being able to
    # parse) a `.claude/settings.json` AT ALL: gating them on that made the documented Docker
    # exemption silently do nothing for an instance without one (PR #288 review).
    #
    # An exemption LIST alone does not bound what escapes the sandbox. TWO holes, and BOTH
    # must be closed or "only these commands run outside the sandbox" — the promise made in
    # this docstring, in docs 05 and in pdca.toml — is not true (PR #288 review):
    #
    # 1. `allowUnsandboxedCommands` defaults to TRUE (settings schema, v2.1.207:
    #    `sandbox?.allowUnsandboxedCommands ?? true`), and while true the model may retry ANY
    #    sandbox-denied command with the `dangerouslyDisableSandbox` parameter and have it run
    #    unconfined. False makes that parameter "completely ignored" (the schema's own words).
    #    It is a SCALAR, so the seeded project scope genuinely overrides the operator's.
    # 2. Array-valued settings CONCATENATE across scopes (user → project → local → managed):
    #    the CLI folds each scope through a merge customizer that unions any two arrays, and
    #    that union is MONOTONIC — no scope, not even managed policy, can remove what a lower
    #    one added. So the operator's own `~/.claude/settings.json` `excludedCommands` (their
    #    INTERACTIVE exemptions — a broad `docker *`) merges straight into the leaf, and a
    #    seeded list can only ever be a FLOOR. The one way to bound it is to not load the lower
    #    scope at all: the family's `settings_scope_argv` (claude: `--setting-sources
    #    project`), applied by the callers. A family without that flag cannot be bounded, so the
    #    exemption is REFUSED rather than granted unbounded — fail closed, and say why.
    #
    # …and a THIRD hole, which swallows the other two whole (#289). When `sandbox.enabled` is
    # true but the sandbox's own dependencies are missing, Claude Code does NOT fail — it
    # DISABLES the sandbox, warns, and runs every command unconfined ("Sandbox disabled:
    # …dependencies are missing: socat not installed · Commands will run WITHOUT sandboxing").
    # A bounded exemption on top of no sandbox at all is not bounded; it is nothing. So seed
    # `failIfUnavailable` — "Exit with an error at startup if sandbox.enabled is true but the
    # sandbox cannot start" (its schema) — and let the leaf REFUSE rather than run unconfined
    # under a boundary this file, docs 05 and pdca.toml all claim it has. It fails loudly, and
    # the tail lands in the bundle's `*.error.log` (#280/#286) instead of scrollback. `pdca
    # doctor` catches the same gap BEFORE a run; this catches the operator who skipped it.
    #
    # A confined Check leaf gets them ALWAYS, exemption or not: it re-runs the same tests (#936).
    if confined:
        granted["enabled"] = True
        if cfg.leaf_unsandboxed_commands:
            granted["excludedCommands"] = list(cfg.leaf_unsandboxed_commands)
        granted["allowUnsandboxedCommands"] = False
        granted["failIfUnavailable"] = True
    elif cfg.leaf_unsandboxed_commands:
        if profile.settings_scope_argv:
            # `enabled` FIRST — without it none of the rest means anything, and this seed was
            # worse than useless (PR #290 review). `sandbox.enabled` defaults to FALSE
            # (`sandbox?.enabled ?? false`), and `failIfUnavailable` is gated on it
            # (`enabled && … && failIfUnavailable`). Worse: `--setting-sources project` drops
            # the user/local scope, which is exactly where an operator's `sandbox.enabled: true`
            # lives — so BOUNDING the exemption was REMOVING the sandbox it claims to bound. The
            # leaf ran fully unconfined and the fail-closed guard never fired. Verified: with
            # these keys but no `enabled`, a leaf starts silently on a socat-less host; with it,
            # it refuses — "sandbox required but unavailable … refusing to start without a
            # working sandbox".
            granted["enabled"] = True
            granted["excludedCommands"] = list(cfg.leaf_unsandboxed_commands)
            granted["allowUnsandboxedCommands"] = False
            granted["failIfUnavailable"] = True
        else:
            # The posture line must describe the posture the leaf ACTUALLY gets. With
            # `network_access` also set, this same run appends the network grant a few lines
            # later — so "the leaf stays fully sandboxed" was a lie whenever BOTH keys were
            # configured, and a warning that misstates the active security posture is worse than
            # no warning at all (PR #292 review, local pass).
            if cfg.leaf_network_access and profile.network_argv:
                posture = ("The leaf keeps its FILESYSTEM confinement — but `network_access = "
                           "true` is set, so its socket/network layer IS open, for every command "
                           "it runs and not just the named ones.")
            elif profile.network_argv:
                posture = ("The leaf stays fully sandboxed. For codex, use `[leaves.sandbox] "
                           "network_access = true` instead: its sandbox has no per-command "
                           "escape, and its docker-socket denial is the network layer, not the "
                           "filesystem (#291).")
            else:
                posture = "The leaf stays fully sandboxed."
            print("leaves: [leaves.sandbox] unsandboxed_commands is set, but the "
                  f"'{profile.name}' family cannot be confined to the harness's own settings, "
                  f"so a per-command exemption cannot be bounded — NOT granted. {posture}",
                  file=sys.stderr)

    if not (granted or deny_always):
        return True   # nothing promised, nothing to seed
    alone = not granted   # the deny alone (#936): no exemption to lose, nothing turned on
    policy: dict = {"sandbox": granted}
    stage = "build"
    try:
        # Whatever was granted, the seed denies the operator's credentials beside it (#935):
        # the leaf re-runs the bundle's untrusted tests, and a policy that confines writes
        # but not reads hands those tests every token on the host.
        _deny_credentials(policy)
        if confined:
            _carry_operator_denies(policy)   # theirs, which the scope flag would drop (#936)
        text = json.dumps(policy, indent=2)
        stage = "write"                      # serialised: what fails from here is the write
        dest = sandbox / ".claude"
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "settings.json").write_text(text, encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 — deliberately broad: any failure is a failed seed
        # Building the deny walks the operator's home and config dirs, so more than a write
        # can fail here, and not only with an OSError. Whatever it is, it is a seed that did
        # not land, and takes the one fallback below — never an aborted Check.
        if confined:
            # FAIL CLOSED (#936): the fallback below runs the leaf under the operator's
            # ambient settings, which may hold no sandbox at all and never hold this deny.
            raise _LeafNotSpawned(
                "the harness could not write the sandbox policy the leaf must run under to "
                f"{sandbox / '.claude' / 'settings.json'} ({type(exc).__name__}: {exc})"
                if stage == "write" else
                "the harness could not build the sandbox policy the leaf must run under "
                f"({type(exc).__name__}: {exc})") from exc
        if alone:
            print(f"leaves: could not seed sandbox settings into {sandbox} "
                  f"({type(exc).__name__}: {exc}); the credential deny did NOT take effect",
                  file=sys.stderr)
            return False
        #
        # FAIL CLOSED (PR #290 review). This used to warn "the leaf runs under the ambient
        # sandbox policy" and carry on — the exact OPPOSITE of what happened. The caller still
        # passed `--setting-sources project`, so the leaf loaded ONLY project scope … which is
        # this file, which does not exist. No `sandbox.enabled` (it defaults FALSE), and the
        # operator's own user-scope sandbox dropped along with it: the leaf ran COMPLETELY
        # unconfined, under a message asserting it was protected.
        #
        # False makes the caller WITHHOLD `--setting-sources`, so the leaf keeps the operator's
        # ambient sandbox. The exemption then simply does not happen and a Docker-backed leg
        # defers to a human, exactly as when none is configured. Degrade the FEATURE, never the
        # BOUNDARY.
        print(f"leaves: could not seed sandbox settings into {sandbox} "
              f"({type(exc).__name__}: {exc}); the exemption did NOT take effect — the leaf "
              "keeps the operator's ambient sandbox and a Docker-backed leg will defer to a "
              "human", file=sys.stderr)
        return False
    return True


def _seed_plan_sandbox_settings(sandbox: Path, profile: families.FamilyProfile, *,
                                read_only: tuple[Path, ...] = ()) -> bool:
    """A MINIMAL fail-closed sandbox policy for the plan reviewer (#301 review round 8).

    Withholding :func:`_seed_sandbox_settings` from plan reviews (round 6 — the Check
    opt-ins must not extend to them) left the temp cwd with NO settings file at all,
    and claude's ``sandbox.enabled`` defaults to FALSE — so a Bash-capable
    plan-reviewer agent ran with no sandbox and the claimed "brief/notes/sources +
    pinned target" boundary was prose, not policy. Seed the sandbox ON with NONE of
    the Check grants: no ``excludedCommands``, no network keys —
    ``allowUnsandboxedCommands: false`` (the retry escape hatch stays ignored) and
    ``failIfUnavailable: true`` (a socat-less host REFUSES rather than running
    unconfined under a claimed boundary, #289/#290).

    Returns whether the seed landed, so the caller passes the confinement flag
    (``--setting-sources project`` — dropping the operator's user scope, whose own
    ``excludedCommands`` would otherwise union in monotonically, #288) exactly iff
    the seeded file exists; on a failed write the flag is withheld and the leaf
    keeps the operator's ambient sandbox (degrade the feature, never the boundary).
    Families without a settings mechanism (codex: its default workspace-write
    sandbox is its own, argv-configured) need no seed: False.

    ``read_only`` (issue #526) names directories the leaf may read but must never
    write: the pinned target it grounds on and the bundle it reviews. Each becomes an
    ``Edit`` deny rule, which Claude Code applies to every file-editing tool. The
    plan-reviewer agent carries ``Write`` as the way to deliver its review when this
    very sandbox cannot start and Bash is dead — and ``acceptEdits`` approves a write
    anywhere in the leaf's working directories, the ``--add-dir`` target included
    (observed: without these rules Write overwrote a file in the pinned target). A deny
    rule only takes away; the three keys above are unchanged. Both the given and the
    resolved spelling are denied, so a symlinked temp dir cannot slip past.

    The same credential deny as every Check seed rides beside those rules
    (:func:`_deny_credentials`, #935): the operator's credential locations denied to the
    leaf's commands and its Read tool, their variables unset. Deny-only again, and the
    ``Edit`` rules are kept; a failure while building it — of any kind, not only an OS
    error — is a failed seed like any other, so it takes the fallback below."""
    if not profile.settings_scope_argv:
        return False
    policy: dict = {"sandbox": {"enabled": True,
                                "allowUnsandboxedCommands": False,
                                "failIfUnavailable": True}}
    # `Edit(//abs/**)` is the absolute-path form of a Claude Code path rule.
    deny = sorted({f"Edit(/{p}/**)" for d in read_only
                   for p in (str(d.absolute()), str(d.resolve()))})
    if deny:
        policy["permissions"] = {"deny": deny}
    try:
        _deny_credentials(policy)
        dest = sandbox / ".claude"
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "settings.json").write_text(json.dumps(policy, indent=2), encoding="utf-8")
        return True
    except Exception as exc:  # noqa: BLE001 — deliberately broad: any failure is a failed seed
        print(f"leaves: could not seed the plan-review sandbox into {sandbox} "
              f"({type(exc).__name__}: {exc}); the confinement flag is withheld — the leaf "
              "keeps the operator's ambient sandbox", file=sys.stderr)
        return False
