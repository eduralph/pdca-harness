"""Vendor family profiles — every model-CLI-specific behavior as DATA.

The driver reaches a model only by spawning a configured CLI (``LeafConfig.argv``);
what *differs* between vendors (how to ask for a live tool-use stream, how to grant
read access to an extra directory, how a role prompt is injected, whether the CLI
must run from the harness root to discover its agents/hooks) used to live as
``family == "claude"`` branches scattered through :mod:`leaves`. This module
replaces those branches with a declarative :class:`FamilyProfile` registry:

- Built-ins ship for ``claude``, ``codex``, ``gemini`` and ``generic``, plus ``other`` (the
  template's "not yet wired" choice: the generic profile under that name).
- ``generic`` (prompt on stdin, no special flags, env-only grounding) is also the
  fallback for ANY unknown or empty family name, so ad-hoc families ("local",
  "mid", …) keep the behavior they always had.
- An instance can override or extend any profile from ``pdca.toml`` via
  ``[families.<name>]`` tables — adding a vendor is config, not a driver change.

The registry is static data resolved at config time; no model ever chooses
control flow (the determinism contract, docs 01).
"""

from __future__ import annotations

import collections.abc
import json
import posixpath
import re
import sys
from dataclasses import dataclass, fields, replace
from typing import NamedTuple


@dataclass(frozen=True)
class FamilyProfile:
    """Capabilities of one vendor CLI family.

    Defaults describe the *generic* vendor: prompt on stdin, no flags, grounding
    via environment only (``$PDCA_TARGET`` / ``$PDCA_WORKTREE``), role prompt
    inlined into the task prompt, and the driver-level PATH-shim STOP guard.
    """

    name: str = "generic"
    # Flags appended for a live tool-use stream; empty ⇒ the CLI has none (the
    # heartbeat then has no "did a session start" signal — see LeafError.produced).
    stream_argv: tuple[str, ...] = ()
    # Which stream parser the flags produce; "claude-stream-json" is the only one
    # progress.py speaks today (a codex/gemini parser can register here later).
    stream_format: str = ""
    # The CLI's "grant read access to this extra directory" flag ("" ⇒ env-only).
    grounding_flag: str = ""
    # How a role prompt reaches the model: "flag" (pass ``agent_flag <name>``, the
    # CLI resolves the definition itself), "inline" (prepend the agent file's body
    # to the task prompt), or "none".
    role_injection: str = "inline"
    agent_flag: str = ""
    # True ⇒ the CLI discovers project agents/hooks by walking up from cwd, so a Do
    # builder of it runs from its Do output directory, NEVER the harness root, grounded in
    # its worktree via grounding_flag: claude under the seed the driver writes there, any
    # other such family unconfined (#1054); False ⇒ confine the builder by cwd in the
    # worktree (#136).
    cwd_discovery: bool = False
    # True ⇒ the family enforces the STOP discipline itself (claude's PreToolUse
    # hook); False ⇒ the driver wraps the leaf with the `gh` PATH shim (guard.py).
    native_guard: bool = False
    # Optional model/effort mapping for the opt-in per-leaf `model` / `effort`
    # keys; explicit argv remains the escape hatch and always wins.
    model_flag: str = ""
    effort_argv: tuple[str, ...] = ()
    # Flags that confine the CLI to the settings the harness SEEDS — dropping the
    # operator's own user-scope settings. Needed because array-valued settings
    # CONCATENATE across scopes (user → project → local → managed) and concatenation
    # is monotonic: no scope can remove an entry another added. So a seeded
    # `sandbox.excludedCommands` can only ever be a floor, never the ceiling the
    # harness promises — unless the lower scope is not loaded at all (#288 review).
    # Empty ⇒ the family has no such flag; the exemption is then unbounded and
    # `_seed_sandbox_settings` refuses to grant it. A Check leaf the harness confines reads
    # none of this: it gets the literal `--setting-sources project` (#936).
    settings_scope_argv: tuple[str, ...] = ()
    # Flags opening the leaf's SOCKET/NETWORK layer, for a family whose sandbox denies it
    # wholesale rather than by name (codex, under the policy a Check leaf of it runs with, #981).
    # Its refusal of the docker socket is NOT a filesystem denial — a relayed socket in a granted
    # writable dir is still refused — so no path grant can fix it; the network layer itself must
    # open. Doing so keeps the FILESYSTEM confined for every command (verified), but frees the
    # socket/network layer for every command: it cannot be scoped to one command the way claude's
    # `excludedCommands` can, which is why it rides on its own opt-in (#291). Empty ⇒ the family
    # has no such flag (claude scopes network by DOMAIN instead — `allowedDomains`, #277).
    network_argv: tuple[str, ...] = ()
    # The CLI's end-of-options separator, inserted between the configured argv and the
    # interactive seed positional (`argv + [sep, seed]` in leaves._invoke, #396). POSIX
    # Utility Syntax Guideline 10's `--`: everything after it is positional, so no
    # trailing optional-value flag in an instance's argv (claude's `--remote-control
    # [name]` is the one that bit) can swallow the seed as its value. "" ⇒ unverified
    # for this family: the spawn keeps the bare seed positional it always had.
    seed_separator: str = ""
    # Flags that take the system temp dirs out of the CLI's own write sandbox (#1031): codex's
    # `workspace-write` opens `/tmp` and `$TMPDIR` as writable roots by default, and either can
    # hold another lane's output directory or an instance's bundles. A codex Do builder is
    # launched with them, and with `TMPDIR` set to a directory inside its output directory;
    # its argv reads as confined only with both in it (:func:`codex_argv_unconfined`). Empty ⇒
    # none. An override must be a list of strings (:func:`resolve`).
    temp_roots_off_argv: tuple[str, ...] = ()


#: The profile keys whose ``[families.*]`` override is checked by :func:`resolve` (#1031): each
#: must be a list of strings. A bare string would otherwise be split into its characters. The
#: keys that were there before are passed through as they always were.
_STRING_LISTS = frozenset({"temp_roots_off_argv"})


#: The codex permission profile a Check leaf runs under (:func:`codex_policy_argv`, #981). One of
#: the same name in the operator's own ``config.toml`` would be merged with it, so the name is
#: one no operator would pick.
CODEX_CHECK_PROFILE = "pdca-harness-check-leaf"


BUILTIN: dict[str, FamilyProfile] = {
    "claude": FamilyProfile(
        name="claude",
        stream_argv=("--output-format", "stream-json", "--verbose"),
        stream_format="claude-stream-json",
        grounding_flag="--add-dir",
        role_injection="flag",
        agent_flag="--agent",
        cwd_discovery=True,
        native_guard=True,
        model_flag="--model",
        effort_argv=("--effort", "{effort}"),
        # Load ONLY the settings the harness seeds into the leaf's cwd (plus managed
        # policy, which the CLI force-adds) — never the operator's ~/.claude/settings.json.
        settings_scope_argv=("--setting-sources", "project"),
        # `claude -- "<prompt>"` parses the prompt as the positional (verified on
        # claude 2.1.222 at Plan, #396); left "" for the other families until a
        # vendor's CLI is verified to accept it.
        seed_separator="--",
    ),
    "codex": FamilyProfile(
        name="codex",
        stream_argv=("--json",),           # `codex exec --json` — JSONL event stream
        stream_format="codex-stream-json",  # parsed by progress.py for live tool-use
        grounding_flag="--add-dir",         # grant the sandboxed reviewer read+write to
                                            # $PDCA_TARGET (git stash/unstash, re-run tests)
        model_flag="-m",
        effort_argv=("-c", "model_reasoning_effort={effort}"),
        # Opens the socket/network layer of a Check leaf's permission profile: the ONLY way a
        # codex leaf reaches the docker socket (its denial is seccomp, not filesystem) or
        # api.github.com. The filesystem policy is not touched (#291). Under a profile the older
        # `sandbox_workspace_write.network_access` has no effect (codex-cli 0.179.0, #981).
        network_argv=("-c", f"permissions.{CODEX_CHECK_PROFILE}.network={{enabled=true}}"),
        # Without these, a `workspace-write` command could write under `/tmp` outside its
        # cwd; with them it is refused (codex-cli 0.172.0, `codex sandbox`, #1031).
        temp_roots_off_argv=("-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                             "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true"),
    ),
    "gemini": FamilyProfile(
        name="gemini",
        grounding_flag="--include-directories",
        model_flag="-m",
    ),
    "generic": FamilyProfile(),
    # The template's "Other / not yet wired" choice (copier.yml): the generic profile, KNOWN
    # so it resolves without the "unknown family" note. The template renders no
    # `[families.other]`, so an instance's own one still applies after `copier update` (#936).
    "other": FamilyProfile(name="other"),
}

_warned: set[str] = set()


def resolve(name: str, overrides: dict[str, dict] | None = None) -> FamilyProfile:
    """The profile for family ``name``, with ``pdca.toml [families.*]`` overrides.

    Resolution: start from the built-in for ``name`` (or the ``generic`` built-in
    for an unknown/empty name — noted once on stderr so a typo'd family is visible
    but never fatal), then apply the instance's override table for that name, if
    any. Unknown override keys are ignored (forward compatibility). An override of a key in
    :data:`_STRING_LISTS` that is not a list of strings raises ``ValueError`` (#1031)."""
    key = (name or "").strip().lower()
    base = BUILTIN.get(key)
    table = (overrides or {}).get(key, {})
    if base is None:
        base = replace(BUILTIN["generic"], name=key or "generic")
        if key and not table and key not in _warned:
            _warned.add(key)
            print(f"families: unknown family '{name}' — using the generic profile "
                  "(stdin prompt, no vendor flags); declare [families.{0}] in "
                  "pdca.toml to customize".format(key), file=sys.stderr)
    if not table:
        return base
    known = {f.name for f in fields(FamilyProfile)}
    kwargs = {}
    for k, v in table.items():
        if k not in known or k == "name":
            continue
        if k in _STRING_LISTS and not (isinstance(v, list)
                                       and all(isinstance(w, str) for w in v)):
            got = (f"list holding {next(type(w).__name__ for w in v if not isinstance(w, str))}"
                   if isinstance(v, list) else type(v).__name__)
            raise ValueError(f"families: [families.{key}] {k} must be a list of strings, "
                             f"got {got}")
        kwargs[k] = tuple(v) if isinstance(v, list) else v
    return replace(base, **kwargs)


#: Family names that name no vendor: the template's "Other / not yet wired" choice and the
#: generic profile. The same one on both sides does not say the vendors are the same (#710).
NO_VENDOR = frozenset({"other", "generic"})


def reviewer_family(name: str) -> str:
    """A reviewer's family as the harness spawns it: ``name`` trimmed, an unset one claude
    (``leaf_confine._check_leaf_confinement``)."""
    return (name or "").strip() or "claude"


def same_vendor(reviewer: str, builder: str) -> bool | None:
    """Whether a reviewer and a builder of these families run on the same vendor (#710): True,
    False, or None when it cannot be told. The one rule for the ``pdca doctor`` "reviewer
    vendor" row and the §6 row a Check writes.

    Names are compared trimmed and case-folded. An unset REVIEWER family is claude
    (:func:`reviewer_family`); an unset BUILDER family is unknown, for Do records it as written,
    and so is the same :data:`NO_VENDOR` name on both sides. Different names are different
    vendors, as the advisory selection reads them (``leaves._advisory_choice``).
    """
    rev = reviewer_family(reviewer).casefold()
    bld = builder.strip().casefold() if isinstance(builder, str) else ""
    if not bld or (rev == bld and rev in NO_VENDOR):
        return None
    return rev == bld


# ----------------------------------------------------------------------------
# The codex Do builder's confinement, read from the argv it is launched with (#1031). Every
# option below is from `codex exec --help` of codex-cli 0.172.0, but `--approvals-reviewer`, of
# 0.180.0 (#1106); `--yolo` is the one hidden alias found by probing (`codex exec <alias>
# --help`), and clap infers no long-option prefix. Options before `exec` count as those after
# it: both versions hand a sandbox mode there on to `exec`, where a mode after it wins, and keep
# a `--yolo` or `--approve-for-me` there in force (seen in the sessions they recorded).
# ----------------------------------------------------------------------------
#: Short option → its long name. A short option of these takes a value but ``-h`` / ``-V``.
_CODEX_SHORT = {"c": "--config", "i": "--image", "m": "--model", "p": "--profile",
                "s": "--sandbox", "C": "--cd", "o": "--output-last-message",
                "h": "--help", "V": "--version"}
#: Long options that take a value: the word after one is that value (``--opt=v`` too).
_CODEX_VALUED = frozenset({
    "--config", "--enable", "--disable", "--remote", "--remote-auth-token-env", "--image",
    "--model", "--local-provider", "--profile", "--sandbox", "--cd", "--add-dir",
    "--thread-source", "--cyber-access-program", "--output-schema", "--color",
    "--output-last-message", "--approvals-reviewer"})
#: The sandbox modes that confine: every other value (``danger-full-access``) does not.
_CODEX_CONFINED_MODES = frozenset({"workspace-write", "read-only"})
#: Options that switch codex's sandbox off or widen what it may do, each with why.
_CODEX_OFF = {
    "--dangerously-bypass-approvals-and-sandbox": "runs every command with no sandbox",
    "--yolo": "runs every command with no sandbox (the hidden alias of "
              "--dangerously-bypass-approvals-and-sandbox)",
    "--trust": "saves trust for the project, MCP commands outside the sandbox included",
    "--dangerously-bypass-hook-trust": "runs hooks without persisted hook trust",
    "--approve-for-me": "has a model approve commands that ask to leave the sandbox",
    "--profile": "layers a config file of its own, which can set any sandbox",
    "--output-last-message": "writes a file wherever it names, outside the sandbox",
    "--remote": "runs commands under another server's policy",
    "--worktree": "moves the working root to a worktree the driver did not name",
}
#: Options whose value is a directory codex may then write (``--cd`` moves its working root).
CODEX_DIR_OPTIONS = ("--add-dir", "--cd")
#: The temp-root keys a confined argv sets ``true`` (:attr:`FamilyProfile.temp_roots_off_argv`).
_CODEX_TEMP_KEYS = ("sandbox_workspace_write.exclude_slash_tmp",
                    "sandbox_workspace_write.exclude_tmpdir_env_var")
#: The config table `--trust` writes to. codex loads a trusted project's own `.codex/config.toml`,
#: whose MCP commands run outside the sandbox. Any key in it counts, whatever it sets.
_CODEX_TRUST_TABLE = "projects"
#: A config key under the sandbox that leaves what it may write as it is.
_CODEX_SANDBOX_OK = frozenset({"sandbox_workspace_write.network_access"})
#: What marks any other config key as one that can switch the sandbox off or widen it.
_CODEX_SANDBOX_WORDS = ("sandbox", "permission")
#: The blanks codex strips around a ``-c`` override's key and value (Rust's ``str::trim``),
#: only the ASCII ones: a key read here as codex reads it must be one codex reads so too.
_CODEX_BLANKS = " \t\n\r\x0b\x0c"
_TOML_ESCAPE = re.compile(r"\\U([0-9A-Fa-f]{8})")


def codex_options(argv: list[str] | tuple[str, ...]) -> list[tuple[str, str | None]]:
    """``argv`` as codex's parser (clap) reads it: each option by its long name, with its
    value or ``None``, in order. ``--opt v``, ``--opt=v``, ``-o v``, ``-o=v``, ``-ov``; a run of
    short options (``-hV``) is each of them, up to one that takes a value, which takes the rest.
    A word that is no option (a positional) is skipped; a valued option followed by an option
    (or by nothing) has no value, so the option after it is still read. ``--`` is returned as
    ``("--", <the words after it, joined by blanks>)`` and ends the reading: what follows it
    is positional."""
    out: list[tuple[str, str | None]] = []
    words = [str(w) for w in argv]
    i = 0
    while i < len(words):
        w = words[i]
        i += 1
        if w == "--":
            out.append(("--", " ".join(words[i:])))
            break
        if w.startswith("--"):
            name, eq, value = w.partition("=")
            if not eq and name in _CODEX_VALUED and i < len(words) and \
                    not words[i].startswith("-"):
                value, eq, i = words[i], "=", i + 1
            out.append((name, value if eq else None))
            continue
        if not w.startswith("-") or w == "-":
            continue
        for j in range(1, len(w)):
            name = _CODEX_SHORT.get(w[j], f"-{w[j]}")
            if name in _CODEX_VALUED:
                value: str | None = w[j + 1:].removeprefix("=") if j + 1 < len(w) else None
                if value is None and i < len(words) and not words[i].startswith("-"):
                    value, i = words[i], i + 1
                out.append((name, value))
                break
            out.append((name, None))
    return out


def _unquoted(text: str) -> str:
    """A TOML key segment or value as it reads unquoted: a basic string (``"…"``) with its
    escapes read, a literal string (``'…'``) as written, anything else stripped of blanks."""
    s = text.strip()
    if len(s) >= 2 and s[0] == s[-1] == "'":
        return s[1:-1]
    if len(s) >= 2 and s[0] == s[-1] == '"':
        inner = _TOML_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), s[1:-1])
        try:
            return json.loads(f'"{inner}"')
        except ValueError:
            return s[1:-1]
    return s


def _split_outside_quotes(text: str, sep: str, once: bool) -> list[str]:
    """``text`` split at ``sep`` where it lies outside a quoted string (once: at the first)."""
    parts, cur, quote, i = [], [], "", 0
    while i < len(text):
        c = text[i]
        if quote:
            cur.append(c)
            if c == "\\" and quote == '"' and i + 1 < len(text):
                cur.append(text[i + 1])
                i += 1
            elif c == quote:
                quote = ""
        elif c in "\"'":
            quote = c
            cur.append(c)
        elif c == sep and not (once and parts):
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    return [*parts, "".join(cur)]


def codex_config_pair(text: str) -> tuple[str, str]:
    """A ``-c`` override ``key=value`` as ``(key, value)``: the key a dotted path with each
    segment unquoted and the blanks around ``=`` and ``.`` dropped (``"sandbox_mode"`` and
    `` sandbox_mode `` are ``sandbox_mode``), the value unquoted. No ``=``: the value is ``""``.
    Broader than codex reads a key (:func:`codex_config_as_read`): a key that reads as one here
    is screened as that key, so it can only make the screen stricter."""
    head = _split_outside_quotes(text, "=", once=True)
    key = ".".join(_unquoted(seg) for seg in _split_outside_quotes(head[0], ".", once=False))
    return key, _unquoted(head[1]) if len(head) > 1 else ""


def codex_config_as_read(text: str) -> tuple[str, str]:
    """A ``-c`` override ``key=value`` as codex reads it: split at its first ``=``, the blanks
    around each side dropped, and the key then compared as written — its quotes, its case and
    the blanks around a ``.`` included. On codex-cli 0.172.0 ``"sandbox_mode"=…``,
    ``SANDBOX_MODE=…`` and ``sandbox_workspace_write . exclude_tmpdir_env_var=…`` set nothing
    codex reads, while `` sandbox_mode = …`` sets its sandbox mode (#1031). The value is
    returned as written, for TOML to read."""
    key, _eq, value = text.partition("=")
    return key.strip(_CODEX_BLANKS), value.strip(_CODEX_BLANKS)


def codex_argv_unconfined(argv: list[str] | tuple[str, ...]) -> str:
    """Why codex, launched with ``argv``, does not run confined, or ``""`` (#1031).

    Confined: at least one sandbox-mode signal codex reads — ``-s`` / ``--sandbox`` in every
    spelling, or ``-c sandbox_mode=…`` in every spelling of ``-c`` / ``--config``, its key as
    codex reads it (:func:`codex_config_as_read`) — and EVERY sandbox-mode signal
    ``workspace-write`` or ``read-only``, whatever their order or channel, a key that reads as
    ``sandbox_mode`` only once TOML-normalised and case-folded (:func:`codex_config_pair`)
    included; both temp-root keys (:data:`_CODEX_TEMP_KEYS`) set to ``true`` under the key codex
    reads, and never set otherwise under any spelling; no option of :data:`_CODEX_OFF`; no
    other config key under the sandbox or naming permissions (``default_permissions``,
    ``sandbox_permissions``, ``sandbox_workspace_write`` whole or ``.writable_roots``) and no
    ``profile`` key; and no ``--`` with words after it, which would then be no options (one that
    ends the argv, an interactive seed's separator, cuts nothing off). So a key codex ignores is
    never taken for confinement, and one that could be meant as a sandbox key still counts
    against it. Nor is it confined when a model answers the approvals that let a command leave the
    sandbox (``--approvals-reviewer`` / ``approvals_reviewer`` other than ``user``), or when it
    sets a key in :data:`_CODEX_TRUST_TABLE` (#1106). A directory granted by
    :data:`CODEX_DIR_OPTIONS` is the caller's to judge (:func:`codex_dirs`). Read from argv alone:
    what codex's config file says (its ``writable_roots``) is not seen."""
    why: list[str] = []
    modes: list[str] = []           # every sandbox-mode signal, however its key is spelled
    read: list[str] = []            # …of them, those codex reads
    ignored: list[str] = []         # keys that name a sandbox mode or temp root only normalised
    temp: dict[str, list[str]] = {k: [] for k in _CODEX_TEMP_KEYS}
    kept = dict.fromkeys(_CODEX_TEMP_KEYS, False)   # set to `true` under the key codex reads
    for name, value in codex_options(argv):
        if name == "--":
            if value:   # an interactive seed's separator ends the argv: nothing is cut off
                why.append("carries `--` before other words, after which the driver's own "
                           "flags are no options")
        elif name == "--sandbox":
            modes.append(value or "")
            read.append(value or "")
        elif name == "--approvals-reviewer":
            if value != "user":
                why.append(f"carries `{name}` with a reviewer other than `user`: it "
                           f"{_CODEX_OFF['--approve-for-me']}")
        elif name in _CODEX_OFF:
            why.append(f"carries `{name}`: it {_CODEX_OFF[name]}")
        elif name == "--config":
            key, val = codex_config_pair(value or "")
            folded = key.casefold()
            exact, raw = codex_config_as_read(value or "")
            if folded == "sandbox_mode":
                modes.append(val)
                if exact == folded:
                    read.append(val)
                else:
                    ignored.append(exact)
            elif folded in temp:
                temp[folded].append(val)
                if exact != folded:
                    ignored.append(exact)
                elif raw == "true":
                    kept[folded] = True
            elif folded == "approvals_reviewer":
                if val != "user":
                    why.append(f"overrides `{key}` with a reviewer other than `user`: it "
                               f"{_CODEX_OFF['--approve-for-me']}")
            elif folded.split(".")[0] == _CODEX_TRUST_TABLE:
                why.append(f"overrides `{_CODEX_TRUST_TABLE}`, which can trust a project as "
                           "`--trust` does, MCP commands outside the sandbox included")
            elif folded == "profile":
                why.append(f"overrides `{key}`, which picks a config profile that can set any "
                           "sandbox")
            elif folded not in _CODEX_SANDBOX_OK and any(
                    w in folded for w in _CODEX_SANDBOX_WORDS):
                why.append(f"overrides `{key}`, which can switch the sandbox off or widen it")
    if not read:
        why.insert(0, "carries no sandbox mode codex reads (`-s` / `--sandbox`, or "
                      "`-c sandbox_mode=`), so codex runs under whatever its config says")
    for mode in dict.fromkeys(modes):
        if mode not in _CODEX_CONFINED_MODES:
            why.append(f"sets the sandbox mode to {json.dumps(mode)}, and only workspace-write "
                       "or read-only confine it")
    for key, vals in temp.items():
        if not kept[key] or any(v != "true" for v in vals):
            why.append(f"does not keep `{key}=true` as codex reads it, so the system temp dirs "
                       "stay writable")
    if why and ignored:
        why.append(f"codex ignores {', '.join(f'`{k}`' for k in dict.fromkeys(ignored))}: it "
                   "reads a config key as written, quotes and case included")
    return "; ".join(dict.fromkeys(why))


def codex_dirs(argv: list[str] | tuple[str, ...]) -> list[tuple[str, str]]:
    """Every ``(option, directory)`` that ``argv`` gives :data:`CODEX_DIR_OPTIONS`, as
    written; an option given no value is not returned (codex refuses to start then)."""
    return [(n, v) for n, v in codex_options(argv) if n in CODEX_DIR_OPTIONS and v]


# ----------------------------------------------------------------------------
# The codex CHECK leaf (#981): the argv the harness can put its policy under, and that policy.
# The builder's screen above asks whether an argv confines by itself. This one asks whether the
# harness's own policy, added after the argv, is what codex then runs under: an ALLOW-LIST, so
# what is not on it is refused, not guessed at. Seen on codex-cli 0.179.0.
# ----------------------------------------------------------------------------
#: Options of a Check leaf's configured argv that leave the policy as it is, taking no value…
_CODEX_CHECK_FLAGS = frozenset({"--skip-git-repo-check", "--json", "--ephemeral",
                                "--ignore-rules", "--strict-config", "--oss"})
#: …and those that take one. ``--sandbox`` is read and dropped; the key of a ``--config`` and
#: the feature of an ``--enable`` / ``--disable`` are screened (:func:`_codex_sets_policy`).
_CODEX_CHECK_VALUED = frozenset({"--sandbox", "--model", "--config", "--enable", "--disable",
                                 "--color", "--local-provider"})
#: Those of them that ``codex sandbox`` takes too and that can change what a sandbox does: the
#: harness's proof of the policy runs with them (``leaf_confine._CodexPolicy.prove``).
_CODEX_CONFIG_OPTIONS = frozenset({"--config", "--enable", "--disable"})
#: What marks a config key, or a feature, as one that can replace a part of the policy.
_CODEX_POLICY_WORDS = (*_CODEX_SANDBOX_WORDS, "approval", "shell_environment_policy",
                       "allow_login_shell")
#: What the name of a flow variable that can send a codex leaf's commands to an executor elsewhere
#: opens with, and the file under ``$CODEX_HOME`` that declares such executors to the model.
#: codex-cli 0.179.0 reads ``CODEX_EXEC_SERVER_URL``, which names an executor, and
#: ``CODEX_EXEC_SERVER_NOISE_*``, which find one through a registry. A prefix, not a list, so that
#: one a later codex adds counts too. ``codex sandbox`` runs here whatever any of them says, so no
#: proof of the policy taken with it holds for those commands.
CODEX_EXECUTOR_ENV_PREFIX = "CODEX_EXEC_SERVER_"
CODEX_EXECUTOR_FILE = "environments.toml"


class CodexCheckArgv(NamedTuple):
    """A codex Check leaf's configured argv as :func:`codex_check_argv` reads it."""
    why: str                          # why the harness cannot confine it, or "" when it can
    argv: tuple[str, ...] = ()        # …the argv, less its sandbox mode
    config: tuple[str, ...] = ()      # …the words in it that set codex's configuration
    write: bool = True                # …whether it may write: not under `read-only`


def _codex_sets_policy(key: str) -> bool:
    """Whether a config key (or a feature's name) can replace a part of a Check leaf's policy:
    one on the sandbox, permissions, approvals, the commands' environment or their login shell,
    one that picks a config profile, which can hold any of them, or one that can trust a project
    (:data:`_CODEX_TRUST_TABLE`, #1106), whose own config then loads beside the policy."""
    folded = key.casefold()
    return (folded.split(".")[0] in ("profile", "profiles", _CODEX_TRUST_TABLE)
            or any(word in folded for word in _CODEX_POLICY_WORDS))


def codex_check_argv(argv: list[str] | tuple[str, ...]) -> CodexCheckArgv:
    """``argv``, a codex Check leaf's CONFIGURED argv, read word by word for launch under the
    harness's policy (#981).

    Confinable: ``codex``, a bare name or an absolute path (a relative one runs what the tree
    under review holds), then ``exec``, then only :data:`_CODEX_CHECK_FLAGS` and
    :data:`_CODEX_CHECK_VALUED`, in every spelling :func:`codex_options` reads, with at most one
    sandbox mode, ``workspace-write`` or ``read-only``. That mode is dropped from the argv
    returned: ``--sandbox`` silently wins over a permission profile. Anything else is refused,
    named with its place in the argv: a value is never shown, since one can hold a token."""
    words = [str(w) for w in argv]

    def refuse(i: int, what: str, shown: str | None = None) -> CodexCheckArgv:
        word = json.dumps(words[i] if shown is None else shown, ensure_ascii=False)
        return CodexCheckArgv(f"argv[{i}] {word} {what}")

    if not words:
        return CodexCheckArgv("its configured argv is empty, so it names no command the harness "
                              "can confine")
    if posixpath.basename(words[0]) != "codex" or (
            "/" in words[0] and not words[0].startswith("/")):
        return refuse(0, "is not `codex` (a bare name or an absolute path), the one command the "
                         "harness confines under `family = \"codex\"`")
    if words[1:2] != ["exec"]:
        return refuse(min(1, len(words) - 1), "is not followed by `exec`" if len(words) == 1
                      else "is not `exec`, the one codex command the harness confines")
    kept, config, mode = words[:2], [], None
    i = 2
    while i < len(words):
        read = codex_options(words[i:i + 1])      # this word alone: its value may be the next
        name, value = read[0] if len(read) == 1 else ("", None)
        if name in _CODEX_CHECK_FLAGS and value is None:
            kept.append(words[i])
            i += 1
            continue
        if name not in _CODEX_CHECK_VALUED:
            off = _CODEX_OFF.get(name)
            return refuse(i, f"cannot stand beside the harness's policy: it {off}" if off else
                          "is not part of a codex command the harness can confine: after `codex "
                          "exec` it takes only the options docs 05 lists",
                          name if value is not None and name != "--" else None)
        span = 1
        if value is None and i + 1 < len(words) and not words[i + 1].startswith("-"):
            value, span = words[i + 1], 2
        if not value:
            return refuse(i, "is missing its value", name)
        if name == "--sandbox":
            if mode is not None:
                return refuse(i, "sets a second sandbox mode", name)
            if value not in _CODEX_CONFINED_MODES:
                return refuse(i, f"sets the sandbox mode {json.dumps(value)}, and the harness "
                                 "confines only workspace-write and read-only", name)
            mode = value
        else:
            if name in _CODEX_CONFIG_OPTIONS:
                key = codex_config_pair(value)[0] if name == "--config" else value
                if _codex_sets_policy(key):
                    return refuse(i, f"sets {json.dumps(key, ensure_ascii=False)}, which could "
                                     "replace the policy the harness runs the leaf under", name)
                config += words[i:i + span]
            kept += words[i:i + span]
        i += span
    return CodexCheckArgv("", tuple(kept), tuple(config), mode != "read-only")


def _toml_string(text: str) -> str:
    """``text`` as a TOML basic string: JSON's escapes are TOML's too, but for DEL, which TOML
    wants escaped and JSON leaves as it is."""
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007F")


def codex_policy_argv(*, write: bool, denied: collections.abc.Iterable[str],
                      unset: collections.abc.Iterable[str]) -> list[str]:
    """The ``-c`` overrides that put a codex leaf under the harness's Check policy (#981):
    :data:`CODEX_CHECK_PROFILE`, which reads everything but ``denied`` and, with ``write``,
    writes what ``--sandbox workspace-write`` does (its cwd, a directory ``--add-dir`` grants,
    ``$TMPDIR`` and ``/tmp``); each variable in ``unset`` taken from its commands, and no login
    shell for them, whose profile could set one again (codex starts one by default, or, with its
    ``shell_snapshot`` feature on, a shell that reads what one set); and no approval asked for, so
    a command that asks to leave the sandbox is refused. An organisation's managed settings can
    forbid that ``never``, and codex then asks after all. So no model answers in the user's place
    either, though the operator's own ``approvals_reviewer`` may name one.

    ``denied`` are paths as codex takes them: absolute, and one holding ``*``, ``?`` or ``[`` a
    pattern (``leaf_confine._codex_denies``)."""
    table = ['":root"="read"']
    if write:
        table += ['":workspace_roots"={"."="write"}', '":tmpdir"="write"', '":slash_tmp"="write"']
    table += [f'{_toml_string(path)}="deny"' for path in dict.fromkeys(denied)]
    names = ", ".join(_toml_string(name) for name in unset)
    return [word for override in (
        f"default_permissions={_toml_string(CODEX_CHECK_PROFILE)}",
        f"permissions.{CODEX_CHECK_PROFILE}.filesystem={{{', '.join(table)}}}",
        f"shell_environment_policy.exclude=[{names}]", "allow_login_shell=false",
        'approval_policy="never"', 'approvals_reviewer="user"') for word in ("-c", override)]


# ----------------------------------------------------------------------------
# The gemini Do builder's sandbox switch, read from the argv it is launched with (#1098), as
# gemini-cli v0.73.0 reads it (`parseArguments`, packages/cli/src/config/config.ts:166-642), with
# the yargs and yargs-parser it bundles. It parses the argv twice:
#
# * The FIRST parse knows only the global options (config.ts:177-187, `--help` / `--version`
#   :514-517). It runs a subcommand (:284-289) when its first positional word names one. To it
#   every other option is one it does not know, which takes the word after it as its value
#   unless that word looks like an option: `gemini -s models` runs no `models`, `-s` takes it.
# * Otherwise the default command (`$0 [query..]`, :292-513) parses the argv again, knowing
#   every option. What that parse gives `sandbox` (alias `s`, a boolean, :337-341) is what
#   gemini-cli reads: a boolean keeps the last value it is given, and takes a `true` / `false`
#   right after it as that value.
# ----------------------------------------------------------------------------
#: The options the default command's parse knows (config.ts:177-187, 294-512, 514-517), each
#: with its kind and its one-letter alias. The kind says which word after the option
#: yargs-parser takes as its value: ``bool`` a ``true`` / ``false``; ``one`` (``nargs: 1``) any
#: word but one that starts with ``-`` and a non-digit; ``list`` (``type: 'array'``,
#: ``nargs: 1``) any word but one that starts with ``-``; ``str`` (a string with no ``nargs``,
#: or ``query``, which has no type) any word but one that starts with ``-``, or, after a
#: one-letter option, with ``-`` or ``--`` and another character. A negative number is always
#: taken. An option a parse does not know takes its value as ``str`` does.
_GEMINI_OPTIONS = {
    "isCommand": ("bool", ""), "debug": ("bool", "d"), "help": ("bool", "h"),
    "version": ("bool", "v"), "query": ("str", ""), "model": ("one", "m"),
    "prompt": ("one", "p"), "prompt-interactive": ("one", "i"), "skip-trust": ("bool", ""),
    "worktree": ("str", "w"), "sandbox": ("bool", "s"), "yolo": ("bool", "y"),
    "approval-mode": ("one", ""), "policy": ("list", ""), "admin-policy": ("list", ""),
    "acp": ("bool", ""), "experimental-acp": ("bool", ""),
    "allowed-mcp-server-names": ("list", ""), "allowed-tools": ("list", ""),
    "extensions": ("list", "e"), "list-extensions": ("bool", "l"), "list-models": ("bool", ""),
    "resume": ("str", "r"), "session-file": ("one", ""), "session-id": ("one", ""),
    "list-sessions": ("bool", ""), "delete-session": ("str", ""),
    "include-directories": ("list", ""), "screen-reader": ("bool", ""),
    "output-format": ("one", "o"), "fake-responses": ("str", ""),
    "fake-responses-non-strict": ("str", ""), "record-responses": ("str", ""),
    "raw-output": ("bool", ""), "accept-raw-output-risk": ("bool", "")}
#: Every spelling yargs-parser reads as one of those options: its name, its alias, and the
#: camel-case (``--includeDirectories``) or dashed (``--is-command``) form it adds.
_GEMINI_NAMES = {spelling: name for name, (_kind, alias) in _GEMINI_OPTIONS.items()
                 for spelling in (name, alias, re.sub(r"-(.)", lambda m: m[1].upper(), name),
                                  re.sub(r"(?<=.)([A-Z])", lambda m: "-" + m[1].lower(), name))
                 if spelling}
#: What the first parse knows (config.ts:177-187, 514-517).
_GEMINI_GLOBAL = ("isCommand", "debug", "help", "version")
#: The options that make gemini-cli start no sandbox when set (``if (!process.env['SANDBOX'] &&
#: !argv.isCommand)``, packages/cli/src/gemini.tsx:706): ``--isCommand``, and ``--list-models``,
#: which sets it (config.ts:230-232); ``--help`` and ``--version`` print and exit (:542-545).
_GEMINI_OWN = ("isCommand", "list-models", "help", "version")
#: gemini-cli's subcommands and their aliases (config.ts:284-289, packages/cli/src/commands/):
#: the first parse runs one its first positional word names, with no sandbox.
_GEMINI_COMMANDS = frozenset({"mcp", "extensions", "extension", "skills", "skill", "hooks",
                              "hook", "gemma", "models"})
#: yargs-parser's ``negative``: a word that is a negative number is always a value.
_GEMINI_NEGATIVE = re.compile(r"-([0-9]+(\.[0-9]+)?|\.[0-9]+)")
#: What JavaScript's ``String.prototype.trim`` strips, as gemini-cli trims ``GEMINI_SANDBOX``:
#: its white space (``\t``, ``\v``, ``\f``, every Zs space, U+FEFF) and its line ends.
_JS_TRIM = ("\t\n\x0b\x0c\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
            "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff")
#: The values of ``GEMINI_SANDBOX`` that gemini-cli v0.73.0 reads, lower-cased and trimmed, as
#: switching its sandbox on (``getSandboxCommand`` and ``VALID_SANDBOX_COMMANDS``,
#: packages/cli/src/config/sandboxConfig.ts). ``0``, ``false`` or an empty one switch it off;
#: any other value stops gemini-cli with an error.
GEMINI_SANDBOX_ON_VALUES = frozenset({"1", "true", "docker", "podman", "sandbox-exec", "runsc",
                                      "lxc", "windows-native"})


def gemini_sandbox_env_on(value: str) -> bool:
    """Whether gemini-cli reads ``GEMINI_SANDBOX=value`` as switching its sandbox on: lower-cased,
    then trimmed as JavaScript trims, it is one of :data:`GEMINI_SANDBOX_ON_VALUES`."""
    return value.lower().strip(_JS_TRIM) in GEMINI_SANDBOX_ON_VALUES


def gemini_shown(word: str) -> str:
    """``word`` as a reason shows it: as written, or JSON-quoted when it holds a character that
    does not print (a line end), so the reason stays on its one line."""
    return word if word.isprintable() else json.dumps(word)


def _gemini_takes(kind: str, short: bool, word: str | None) -> bool:
    """Whether yargs-parser takes ``word``, right after an option of ``kind`` (a one-letter one
    when ``short``), as that option's value (:data:`_GEMINI_OPTIONS`)."""
    if word is None or kind == "bool":
        return word in ("true", "false")
    if _GEMINI_NEGATIVE.fullmatch(word):
        return True
    if kind == "one":
        return not re.match(r"-[^0-9]", word)
    return not re.match(r"(-|--)[^-]" if kind == "str" and short else "-", word)


def _gemini_parse(words: list[str], known: collections.abc.Container[str]
                  ) -> tuple[list[tuple[str, object, str, range]], list[str], list[str]]:
    """``words``, gemini-cli's argv after ``gemini``, as yargs-parser reads them knowing the
    options in ``known``, and every other one of :data:`_GEMINI_OPTIONS` as one it does not
    know. Returns each value an option in ``known`` is given, as ``(its name, the value, the
    word or words that gave it, where those stand in words)``, in order; the positional words
    before a ``--``; and the words not read here as gemini-cli reads them. Read: ``--name``,
    ``--name=value`` and ``--no-name``, by any spelling of :data:`_GEMINI_NAMES`; a run of
    one-letter aliases, each but the last set as yargs-parser sets it bare, and the last given
    its value after ``=`` (``-s=false``) or as the word after it; and a positional word. Not
    read: any other word that starts with ``-`` (an option gemini-cli does not declare,
    ``---sandbox=false``, ``--sandbox.x``, ``-s5``, ``-s-``); and an option that takes a value
    and is given none, which gemini-cli refuses."""
    sets: list[tuple[str, object, str, range]] = []
    positionals: list[str] = []
    unread: list[str] = []
    i = 0
    while i < len(words):
        start, w = i, words[i]
        i += 1
        if w == "--":
            break
        if w.startswith("--"):
            body, eq, value = w[2:].partition("=")
            negated = not eq and body[:3] == "no-" and body[3:] in _GEMINI_NAMES
            opts, short = [body[3:] if negated else body], False
            given: object = False if negated else value
            eq = eq or ("=" if negated else "")
        elif w[:1] == "-" and w != "-" and not _GEMINI_NEGATIVE.fullmatch(w):
            run = re.fullmatch(r"-([A-Za-z]+)(=.+)?", w, re.DOTALL)
            opts, short = list(run[1]) if run else [""], True
            eq, given = (run[2][:1], run[2][1:]) if run and run[2] else ("", "")
        else:
            positionals.append(w)
            continue
        names = [_GEMINI_NAMES.get(o) for o in opts]
        if None in names:
            unread.append(w)
            continue
        said = w
        for k, name in enumerate(names):
            kind = _GEMINI_OPTIONS[name][0] if name in known else "str"
            got = given if eq and k == len(names) - 1 else True if kind == "bool" else ""
            if not eq and k == len(names) - 1:
                after = words[i] if i < len(words) else None
                if _gemini_takes(kind, short, after):
                    got, said, i = after, f"{w} {after}", i + 1
                elif kind in ("one", "list"):
                    unread.append(w)
                    break
            if kind == "bool" and isinstance(got, str):
                # A `--name=value` value loses one pair of quotes around it first.
                quoted = not short and eq and got[:1] in ("'", '"') and got[-1:] == got[:1]
                got = (got[1:-1] if quoted else got) == "true"
            if name in known:
                sets.append((name, got, said, range(start, i)))
    return sets, positionals, unread


def gemini_argv_unconfined(argv: list[str] | tuple[str, ...]) -> str:
    """Why gemini-cli, launched with ``argv``, does not start its sandbox, or ``""`` (#1098).

    ``argv[0]`` must be ``gemini`` (in any directory). Anything else in front of gemini-cli, a
    launcher (``npx``, ``node``) or a wrapper (``timeout``, ``env``), hands it what the driver
    cannot read. The words after it are read as gemini-cli's two parses read them (see above,
    :func:`_gemini_parse`). It starts its sandbox when the first parse runs no subcommand,
    and the second sets ``sandbox`` last to true and none of :data:`_GEMINI_OWN`. A last
    positional ``help`` is taken for ``--help``: ending the first parse's words, it is not
    read here (gemini-cli may go on with that parse's own reading); ending the second's after
    a subcommand's name, it has gemini-cli take that name for a command of its own, and start
    no sandbox. A word either parse does not read as gemini-cli reads it counts against
    confinement wherever it stands, so a value after any option, or a positional word, is read
    as gemini-cli reads it: in ``gemini -s --prompt models`` and ``gemini -s models``,
    ``models`` runs no subcommand."""
    words = [str(w) for w in argv]
    if not words or words[0].rsplit("/", 1)[-1] != "gemini":
        first = f"`{gemini_shown(words[0])}`" if words else "nothing"
        return (f"starts {first}, not `gemini`, so the driver cannot read what gemini-cli is "
                "handed")
    first_sets, positionals, unread = _gemini_parse(words[1:], _GEMINI_GLOBAL)
    sets, query, unread_too = _gemini_parse(words[1:], _GEMINI_OPTIONS)
    if positionals[-1:] == ["help"]:
        # yargs takes the first parse's last positional `help` for `--help`. Unless that parse
        # names a command (a subcommand, or `$0`, the default one's name), it then runs none,
        # and gemini-cli goes on with that parse's own reading, to which `-s` is an option it
        # does not know.
        unread.append("help")
    if unread or unread_too:
        # What gemini-cli makes of the words after one not read here is not known either.
        shown = ", ".join(f"`{gemini_shown(w)}`" for w in dict.fromkeys(unread + unread_too))
        return (f"carries {shown}, which the driver does not read as gemini-cli does, so it "
                "cannot tell whether gemini-cli starts its sandbox")
    first = {name: (value, said) for name, value, said, _at in first_sets}
    last = {name: (value, said) for name, value, said, _at in sets}
    own = [last[n][1] for n in _GEMINI_OWN if last.get(n, (False,))[0] is True]
    if first.get("help", (False,))[0] is True:   # the first parse then runs no command at all
        own.append(first["help"][1])
    why = []
    if "sandbox" not in last:
        why.append("has no `-s` / `--sandbox` that gemini-cli reads as an option, so it starts "
                   "no sandbox")
    elif last["sandbox"][0] is not True:
        why.append(f"switches the sandbox off with `{gemini_shown(last['sandbox'][1])}`, the "
                   "last word that sets it")
    if positionals and positionals[0] in _GEMINI_COMMANDS:
        why.append(f"runs gemini-cli's `{positionals[0]}` command, which starts no sandbox")
    elif query[-1:] == ["help"] and query[0] in _GEMINI_COMMANDS:
        # yargs takes the second parse's last positional `help` for `--help` and shows the help,
        # which leaves the positional words in `argv._`: gemini-cli's middleware (config.ts:226-
        # 229) then reads the first of them as a subcommand's name and sets `isCommand`.
        why.append(f"ends with `help` after `{query[0]}`, so gemini-cli shows its help, takes "
                   f"`{query[0]}` for one of its commands and starts no sandbox")
    if own:
        why.append(f"carries {', '.join(f'`{gemini_shown(w)}`' for w in dict.fromkeys(own))}, "
                   "with which gemini-cli runs a command of its own and starts no sandbox")
    return "; ".join(why)


# ----------------------------------------------------------------------------
# The directories a gemini Do builder's argv grants it (#1099), read as gemini-cli v0.73.0 reads
# them, with the yargs 17.7.2 and yargs-parser 21.1.1 it pins. `--include-directories` is
# `type: 'array'`, `string: true`, `nargs: 1`, coerced by `coerceCommaSeparated`
# (packages/cli/src/config/config.ts:469-476, :124-134). yargs-parser collects every value it is
# given, by any spelling (`=`, the camel-case `--includeDirectories`), and takes one pair of
# quotes off a value after `=` only (`eatArray`: `processValue(key, argAfterEqualSign, true)`).
# `coerceCommaSeparated` runs once over all of them: it splits each value at `,`, trims each
# element as JavaScript trims and drops the empty ones, unless the one value given is empty,
# which it keeps. Each element then goes through `resolvePath` (config.ts:717-720,
# packages/cli/src/utils/resolvePath.ts:10-26).
# ----------------------------------------------------------------------------
#: The prefix `resolvePath` expands to the home directory, matched in any case.
_GEMINI_USERPROFILE = "%userprofile%"


def gemini_include_dirs(argv: list[str] | tuple[str, ...], own: range = range(0)
                        ) -> tuple[list[tuple[str, str | None]], str]:
    """What ``argv`` (``gemini`` and its words) grants gemini-cli with
    ``--include-directories``, by any spelling of :data:`_GEMINI_NAMES`: each element as
    ``(the word or words that gave it, the element)``, in order; and the word that moves
    gemini-cli's cwd before it resolves a relative one, or ``""``. That word is ``--worktree``
    / ``-w``, with any value: ``setupWorktree`` calls ``process.chdir``
    (packages/cli/src/gemini.tsx:499-508, packages/cli/src/utils/worktreeSetup.ts:69) before
    ``loadCliConfig`` reads the cwd.

    Each value is read as yargs-parser collects it: one after ``=`` loses one pair of quotes
    around it, and a lone quote stays (``stripQuotes``: ``val.substring(1, val.length - 1)``).
    The values are then coerced as ``coerceCommaSeparated`` coerces them. ``None`` stands for
    a value that is no string (``--no-include-directories``). An option given no value gives
    none here: :func:`gemini_argv_unconfined` reads it as unread.

    ``own`` is where the driver's own grants stand in ``argv``. A value that only words there
    give is left out. A value that any other word gives is read, whatever directory it names.
    So where gemini-cli takes none of the driver's words for an option, after an operator's
    ``--``, nothing is left out. The coercion runs over every value gemini-cli is given, the
    driver's included, so a lone empty value is kept as ``""`` only when it is the one value
    there."""
    sets, _query, _unread = _gemini_parse([str(w) for w in argv][1:], _GEMINI_OPTIONS)
    given: list[tuple[str, object, bool]] = []
    for name, value, said, at in sets:
        if name != "include-directories":
            continue
        if (isinstance(value, str) and len(at) == 1 and len(value) > 1
                and value[0] in "'\"" and value[-1] == value[0]):
            value = value[1:-1]   # one word: the value came after its `=`
        # `at` counts the words after `gemini`, and `own` counts `gemini` as well.
        given.append((said, value, own.start <= at.start + 1 and at.stop + 1 <= own.stop))
    moved = next((said for name, _value, said, _at in sets if name == "worktree"), "")
    if [value for _said, value, _mine in given] == [""]:
        return [(said, "") for said, _value, mine in given if not mine], moved
    return [(said, e) for said, value, mine in given if not mine
            for e in ([s.strip(_JS_TRIM) for s in value.split(",") if s.strip(_JS_TRIM)]
                      if isinstance(value, str) else [None])], moved


def gemini_resolve_path(value: str, home: str) -> str:
    """``value`` as gemini-cli v0.73.0's ``resolvePath`` returns it on a POSIX host
    (packages/cli/src/utils/resolvePath.ts:10-26). A ``%userprofile%`` prefix, in any case and
    on any platform (``:15``), becomes ``home``. So do ``~`` and a ``~/`` prefix (``:17-19``).
    Then the path is normalised by POSIX rules (``path.posix.normalize``, ``:24-25``). Empty
    stays empty, and relative stays relative: the caller resolves it against gemini-cli's cwd.
    A ``~\\`` prefix and Windows rules apply on Windows only (``:20``, ``:24``), where the
    driver reads no value."""
    if not value:
        return ""
    expanded = value
    if value.lower().startswith(_GEMINI_USERPROFILE):
        expanded = home + value[len(_GEMINI_USERPROFILE):]
    elif value == "~" or value.startswith("~/"):
        expanded = home + value[1:]
    return posixpath.normpath(expanded)


def strip_frontmatter(text: str) -> str:
    """The body of an agent definition file, minus its YAML frontmatter block.

    ``.claude/agents/*.md`` carry claude-specific frontmatter (``tools:``,
    ``hooks:``) between two ``---`` lines; families that inline the role prompt
    want only the vendor-neutral markdown body below it."""
    if not text.startswith("---"):
        return text
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "".join(lines[i + 1:])
    return text
